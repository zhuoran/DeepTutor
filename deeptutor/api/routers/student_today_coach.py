"""Z15：教练为本人负责的模拟学生录入校内原答，并与草稿下发同事务回链。

边界（派单 + G19N 采纳）：
- 授权：真实 guardians 关系（guardian_user_id→learner_user_id，assign_materials 权限），
  且请求的 student_ref 必须等于该 learner 的 student_today 绑定。默认/local-admin/无授权 → 403。
- 原答源：coach_answers 表独立于 responses（学生作答）与内容包注册键 task_digest；
  source_digest（源草案报告摘要）语义不变，本表不占用该字段。
- 绑定校验：学生、目标 objective_ref、任务 assignment_ref 版本全部由服务端核对；
  目标错配 409、任务缺失/版本错 404、已下发任务拒绝再确认 409。
- 同事务：原答行、coach_answer_recorded 事件、draft→issued 确认（回链 answer_ref）
  在同一个 BEGIN IMMEDIATE 事务内；任一步失败全部回滚，无半条记录。
- 幂等：同 (student, assignment, objective, stem, answer, grading) 重复提交返回原记录 duplicate。
- 回看：授权教练按任务回看已确认原答（含版本与摘要）；学生/其他教练不可见。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from deeptutor.api.routers.auth import require_auth
from deeptutor.api.routers.student_today import PrivateTaskRoute, _err
from deeptutor.multi_user.context import get_current_user
from deeptutor.multi_user.guardians import guardian_can_access
from deeptutor.student_today import ledger_core
from deeptutor.student_today.binding import BindingConfigError, binding_path_from_env, load_binding
from deeptutor.student_today.service import project_attempts, project_hints

router = APIRouter(route_class=PrivateTaskRoute)

_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
_MAX_TEXT = 500
_TABLE = "coach_answers"


class _Ref(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=_ID)
    version: int = Field(ge=0)


class AnswerRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    student_ref: _Ref
    assignment_ref: _Ref
    objective_ref: _Ref
    stem: str = Field(min_length=1, max_length=_MAX_TEXT)
    answer: str = Field(min_length=1, max_length=128)
    grading_note: str = Field(default="", max_length=_MAX_TEXT)


def _coach(payload) -> str:
    """当前登录用户必须是普通用户且担任该学生的教练（ guardians 真实关系）。"""
    user = get_current_user()
    if payload is None or user is None or not user.id or user.id == "local-admin":
        raise _err(403, "auth_disabled", "教练录入需要有效登录。")
    return user.id


def _guard_student(coach_id: str, student_ref_id: str) -> None:
    """student_ref 必须是教练被授权 learner 的 student_today 绑定，否则 403。"""
    try:
        binding = load_binding(binding_path_from_env())
    except BindingConfigError:
        raise _err(503, "binding_config_error", "绑定配置异常。") from None
    for learner_id, student_id in binding.items():
        if student_id == student_ref_id:
            if guardian_can_access(coach_id, learner_id, "assign_materials"):
                return
            break
    raise _err(403, "not_authorized", "当前教练未负责该学生。")


def _db_path() -> Path:
    path = os.environ.get("STUDENT_TODAY_LEDGER_DB")
    if not path or not Path(path).is_file():
        raise _err(503, "ledger_error", "学习台账暂不可用。")
    return Path(path)


def _ensure_table(db) -> None:
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
        "answer_ref TEXT PRIMARY KEY, student_id TEXT NOT NULL, "
        "objective_ref TEXT NOT NULL, stem TEXT NOT NULL, answer TEXT NOT NULL, "
        "grading_note TEXT NOT NULL, answer_sha256 TEXT NOT NULL, created_at TEXT NOT NULL)"
    )


def _content_sha(stem: str, answer: str, grading_note: str) -> str:
    return hashlib.sha256(ledger_core.canonical([stem, answer, grading_note]).encode("utf-8")).hexdigest()


def _confirmed_row(db, student: str, evidence: dict):
    row = db.execute(
        f"SELECT stem, answer, grading_note, answer_sha256, created_at FROM {_TABLE} "
        "WHERE answer_ref=? AND student_id=? AND objective_ref=?",
        (evidence["answer_ref"], student, ledger_core.canonical(evidence["objective_ref"])),
    ).fetchone()
    ledger_core.require(row is not None, "missing_coach_answer")
    ledger_core.require(row[3] == evidence["answer_sha256"] == _content_sha(*row[:3]), "corrupt_coach_answer")
    return row


def _issue_draft_task(db, tasks: dict, student: str, ref: dict, now: str, coach_id: str) -> None:
    """按台账现有 draft→issued 规则确认下发（人工教练 actor）。"""
    event = {
        "schema_version": 1,
        "event_id": "ev_coach_confirm_" + uuid4().hex[:12],
        "student_id": student,
        "assignment_ref": ref,
        "at": now,
        "actor": {"kind": "human", "id": coach_id},
        "event_type": "state_changed",
        "payload": {
            "from_status": "draft", "to_status": "issued",
            "reason": "coach confirmed recorded answer",
            "approved_task_digest": tasks[ledger_core.task_key(student, ref)]["task_digest"],
        },
    }
    ledger_core.apply(tasks, event)
    db.execute("INSERT INTO events(event_id, payload) VALUES (?, ?)",
               (event["event_id"], ledger_core.canonical(event)))


@router.get("/student-today/coach/tasks")
def coach_tasks(
    learner_user_id: str = Query(min_length=1, max_length=128),
    payload=Depends(require_auth),
) -> dict:
    coach_id = _coach(payload)
    if not guardian_can_access(coach_id, learner_user_id, "assign_materials"):
        raise _err(403, "not_authorized", "当前教练未负责该学生。")
    try:
        binding = load_binding(binding_path_from_env())
    except BindingConfigError:
        raise _err(503, "binding_config_error", "绑定配置异常。") from None
    student_id = binding.get(learner_user_id)
    if student_id is None:
        return {
            "state": "unbound",
            "learner_user_id": learner_user_id,
            "student_ref": None,
            "tasks": [],
            "engineering_simulation": True,
        }
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "学习台账暂不可用。") from None
    selected = []
    for key, task in sorted(tasks.items()):
        if key[0] != student_id:
            continue
        has_answer = task.get("coach_answer") is not None
        if task["status"] != "draft" and not has_answer:
            continue
        definition = task.get("definition") or {}
        selected.append({
            "display_index": len(selected) + 1,
            "student_ref": {"id": student_id, "version": 0},
            "assignment_ref": dict(task["assignment_ref"]),
            "objective_ref": dict(definition["objective_ref"]),
            "status": task["status"],
            "has_coach_answer": has_answer,
        })
    return {
        "state": "ready" if selected else "empty",
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "tasks": selected,
        "engineering_simulation": True,
    }


@router.post("/student-today/coach/answers")
def record_answer(body: AnswerRecord, payload=Depends(require_auth)) -> dict:
    coach_id = _coach(payload)
    _guard_student(coach_id, body.student_ref.id)
    student = body.student_ref.id
    ref = body.assignment_ref.model_dump()

    try:
        with ledger_core.connection(_db_path(), write=True) as db:
            tasks, _ = ledger_core.replay(db)
            key = ledger_core.task_key(student, ref)
            task = tasks.get(key)
            if task is None:
                raise _err(404, "task_not_found", "任务不存在或不属于该学生。")
            if (task.get("definition") or {}).get("objective_ref") != body.objective_ref.model_dump():
                raise _err(409, "objective_mismatch", "原答目标与任务目标不一致。")
            original = task.get("coach_answer")
            content = (body.stem, body.answer, body.grading_note)
            if task["status"] != "draft":
                if original is None or _confirmed_row(db, student, original)[:3] != content:
                    raise _err(409, "task_not_draft", "任务已下发，不能再次确认。")
                answer_ref = original["answer_ref"]
                sha = original["answer_sha256"]
                duplicate = True
            else:
                _ensure_table(db)
                now = datetime.now(timezone.utc).isoformat()
                answer_ref = "coachans_" + uuid4().hex
                sha = _content_sha(*content)
                db.execute(
                    f"INSERT INTO {_TABLE}(answer_ref, student_id, objective_ref, stem, answer, "
                    "grading_note, answer_sha256, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (answer_ref, student, ledger_core.canonical(body.objective_ref.model_dump()),
                     body.stem, body.answer, body.grading_note, sha, now),
                )
                # 原答绑定事件与下发同事务落账（任一步失败即整体回滚）
                event = {
                    "schema_version": 1,
                    "event_id": "ev_coach_ans_" + uuid4().hex,
                    "student_id": student,
                    "assignment_ref": ref,
                    "at": now,
                    "actor": {"kind": "human", "id": coach_id},
                    "event_type": "coach_answer_recorded",
                    "payload": {
                        "answer_ref": answer_ref,
                        "answer_sha256": sha,
                        "objective_ref": body.objective_ref.model_dump(),
                    },
                }
                ledger_core.apply(tasks, event)
                db.execute("INSERT INTO events(event_id, payload) VALUES (?, ?)",
                           (event["event_id"], ledger_core.canonical(event)))
                _issue_draft_task(db, tasks, student, ref, now, coach_id)
                duplicate = False
            return {
                "answer_ref": answer_ref, "answer_sha256": sha,
                "confirmed": True, "duplicate": duplicate,
                "engineering_simulation": True,
            }
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "原答未能保存，请重试。") from None
    except HTTPException:
        raise  # 业务拒绝（403/404/409）原样放行
    except Exception:  # 中途失败：事务已由连接上下文回滚，无半条记录
        raise _err(500, "internal_error", "录入未完成，请重试。") from None


@router.get("/student-today/coach/answers")
def coach_review(
    assignment_id: str = Query(pattern=_ID), assignment_version: int = Query(1, gt=0),
    student_ref_id: str | None = Query(None, pattern=_ID),
    payload=Depends(require_auth),
) -> dict:
    coach_id = _coach(payload)
    ref = {"id": assignment_id, "version": assignment_version}
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            # Z19：同 assignment_ref 可跨学生存在；页面显式传当前学生时按双键锚定，
            # 老调用不传 student_ref_id 则保持旧行为（取首个匹配）。
            if student_ref_id is not None:
                task = tasks.get(ledger_core.task_key(student_ref_id, ref))
            else:
                task = next((t for t in tasks.values() if t["assignment_ref"] == ref), None)
            if task is None:
                raise _err(404, "task_not_found", "任务不存在。")
            student = task["student_id"]
            _guard_student(coach_id, student)
            evidence = task.get("coach_answer")
            answers = []
            if evidence is not None and task["status"] != "draft":
                stem, answer, grading_note, _, created_at = _confirmed_row(db, student, evidence)
                answers.append({**evidence, "stem": stem, "answer": answer, "grading_note": grading_note,
                                "created_at": created_at, "assignment_ref": ref})
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "回看暂不可用。") from None
    # Z17：授权教练回看学生何时用了什么帮助（文本/层级/时间）；原答与提示同页共存。
    return {
        "assignment_ref": ref, "answers": answers,
        "hints": project_hints(task),
        # 受助答对不等于独立掌握；无提示记录也不是独立证据：待验恒真。
        "independent_mastery_pending": True,
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/evidence")
def coach_evidence(
    learner_user_id: str = Query(min_length=1, max_length=128),
    assignment_id: str = Query(pattern=_ID), assignment_version: int = Query(1, gt=0),
    payload=Depends(require_auth),
) -> dict:
    coach_id = _coach(payload)
    if not guardian_can_access(coach_id, learner_user_id, "assign_materials"):
        raise _err(403, "not_authorized", "当前教练未负责该学生。")
    try:
        binding = load_binding(binding_path_from_env())
    except BindingConfigError:
        raise _err(503, "binding_config_error", "绑定配置异常。") from None
    student_id = binding.get(learner_user_id)
    if student_id is None:
        raise _err(404, "learner_unbound", "该学员未绑定模拟学生。")
    ref = {"id": assignment_id, "version": assignment_version}
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            task = tasks.get(ledger_core.task_key(student_id, ref))
            if task is None or task["status"] == "draft":
                raise _err(404, "task_not_found", "锚定任务不存在或尚未下发。")
            objective_ref = (task.get("definition") or {}).get("objective_ref")
            if objective_ref is None:
                raise _err(404, "objective_missing", "锚定任务缺少学习目标，无法跨会话回查。")
            # Z19 跨会话回查：同学生+同 objective_ref（精确相等，含版本）+已下发的任务；
            # 排除草稿与无关目标；按创建时间升序、task_key 兜底，输出稳定。
            related = [
                (evidence_task["events"][0]["at"], key, evidence_task)
                for key, evidence_task in tasks.items()
                if key[0] == student_id
                and evidence_task["status"] != "draft"
                and (evidence_task.get("definition") or {}).get("objective_ref") == objective_ref
            ]
            related.sort(key=lambda entry: (entry[0], entry[1]))
            task_evidence = []
            for _, _, evidence_task in related:
                school_answers = []
                evidence = evidence_task.get("coach_answer")
                if evidence is not None:
                    stem, answer, grading_note, _, created_at = _confirmed_row(db, student_id, evidence)
                    school_answers.append({**evidence, "stem": stem, "answer": answer,
                                           "grading_note": grading_note, "created_at": created_at,
                                           "assignment_ref": dict(evidence_task["assignment_ref"])})
                task_evidence.append({
                    "assignment_ref": dict(evidence_task["assignment_ref"]),
                    "status": evidence_task["status"],
                    "created_at": evidence_task["events"][0]["at"],
                    "school_answers": school_answers,
                    "attempts": project_attempts(db, evidence_task),
                    "hints": project_hints(evidence_task),
                })
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "跨会话证据暂不可用。") from None
    # Z19：台账原始事实跨会话只读聚合；受助答对/无提示的正确均非独立证据，待验恒真。
    return {
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "objective_ref": dict(objective_ref),
        "tasks": task_evidence,
        "independent_mastery_pending": True,
        "next_step": "核对算理与自检，再安排独立复测。",
        "engineering_simulation": True,
    }
