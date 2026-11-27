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
- 跨会话证据（Z19）：授权教练以已下发任务锚定同目标，跨任务只读聚合
  原答/作答/提示（service 层聚合）；无自动掌握判定。
- 延迟独立复测（Z20）：候选扫描（锚定条件/保留验收池/曝光排除）与安排、判定、
  回看全部下沉 service；安排与判定各为单事务（台账事件 + retests 行同生共死）。
  受助/缺席不能结项、仅数值对不自动结项由服务端规则强制，不依赖前端。
"""
from __future__ import annotations

from datetime import datetime, timezone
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
from deeptutor.student_today.service import (
    COACH_ANSWERS_TABLE as _TABLE,
    RegistryConfigError,
    RetestBlocked,
    active_retest_for_anchor,
    arrange_retest,
    coach_answer_content_sha as _content_sha,
    coach_answer_row as _confirmed_row,
    coach_retest_list,
    load_registry,
    objective_retest_state,
    objective_task_evidence,
    project_hints,
    record_retest_outcome,
    retest_anchor_blockers,
    retest_anchor_view,
    retest_candidates,
    retest_coach_view,
    resolve_content_snapshot,
    was_issued,
)

router = APIRouter(route_class=PrivateTaskRoute)

_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
_MAX_TEXT = 500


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


class RetestArrangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    learner_user_id: str = Field(min_length=1, max_length=128)
    anchor_ref: _Ref
    item_ref: _Ref
    due_at: str = Field(min_length=10, max_length=64)  # 教练明确给出；格式由 service 校验
    note: str = Field(default="", max_length=_MAX_TEXT)


class RetestDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    learner_user_id: str = Field(min_length=1, max_length=128)
    retest_id: str = Field(pattern=_ID)
    decision: str = Field(pattern=r"^(close|remediate|diagnose|absent)$")
    assisted: bool
    assistance_note: str = Field(default="", max_length=_MAX_TEXT)
    reasoning_confirmed: bool
    reasoning_note: str = Field(default="", max_length=_MAX_TEXT)
    next_check_at: str | None = Field(default=None, max_length=64)


def _learner_student(coach_id: str, learner_user_id: str) -> str:
    """Z20 共用授权：guardians 真实关系 + learner 的 student_today 绑定。"""
    if not guardian_can_access(coach_id, learner_user_id, "assign_materials"):
        raise _err(403, "not_authorized", "当前教练未负责该学生。")
    try:
        binding = load_binding(binding_path_from_env())
    except BindingConfigError:
        raise _err(503, "binding_config_error", "绑定配置异常。") from None
    student_id = binding.get(learner_user_id)
    if student_id is None:
        raise _err(404, "learner_unbound", "该学员未绑定模拟学生。")
    return student_id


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


# 原答内容摘要与已确认行校验已下沉 service（录入落账与各回看共用同一契约）；
# 本文件经导入别名继续引用，不重写既有录入与回看事务。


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
    payload=Depends(require_auth),
) -> dict:
    coach_id = _coach(payload)
    ref = {"id": assignment_id, "version": assignment_version}
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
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
            # Z19 锚定与聚合用同一"已下发"规则（service.was_issued）：
            # 排除草稿与从草稿暂停的任务，保留已下发后暂停的任务。
            anchor = tasks.get(ledger_core.task_key(student_id, ref))
            if anchor is None or not was_issued(anchor):
                raise _err(404, "task_not_found", "锚定任务不存在或尚未下发。")
            objective_ref = (anchor.get("definition") or {}).get("objective_ref")
            if objective_ref is None:
                raise _err(404, "objective_missing", "锚定任务缺少学习目标，无法跨会话回查。")
            # 跨任务聚合（筛选/排序/原答行）下沉 service.objective_task_evidence。
            task_evidence = objective_task_evidence(db, tasks, student_id, objective_ref)
            # Z20：目标级独立掌握状态由复测判定驱动（close=结项；受助答对/无提示仍非独立证据）。
            retest_state = objective_retest_state(db, student_id, objective_ref)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "跨会话证据暂不可用。") from None
    pending = retest_state["independent_mastery_pending"]
    if not pending:
        next_step = "已按延迟独立复测达标结项；按下次检查时间跟踪保持。"
    elif retest_state["active_retest"] is not None:
        active = retest_state["active_retest"]
        next_step = f"复测在途（{active['retest_id']}，到期 {active['due_at']}），到期后独立作答再判定。"
    else:
        next_step = "核对算理与自检，再安排独立复测。"
    return {
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "objective_ref": dict(objective_ref),
        "tasks": task_evidence,
        "independent_mastery_pending": pending,
        "next_step": next_step,
        "retest_state": {
            "active_retest": retest_state["active_retest"],
            "closed_retest": retest_state["closed_retest"],
        },
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/retests/candidates")
def coach_retest_candidates(
    learner_user_id: str = Query(min_length=1, max_length=128),
    assignment_id: str = Query(pattern=_ID), assignment_version: int = Query(1, gt=0),
    payload=Depends(require_auth),
) -> dict:
    """Z20 候选扫描（只读）：锚定独立条件 → 保留验收池中同目标、未曝光、已批准的题。

    缺依据（待人工批准）以 pending_count 呈现，不替人工批准；在途复计入 blockers。
    """
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, learner_user_id)
    ref = {"id": assignment_id, "version": assignment_version}
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            anchor = tasks.get(ledger_core.task_key(student_id, ref))
            if anchor is None:
                raise _err(404, "anchor_not_found", "锚定任务不存在或不属于该学生。")
            blockers = retest_anchor_blockers(anchor)
            active = active_retest_for_anchor(db, student_id, ref)
            if active is not None:
                blockers.append({
                    "code": "retest_in_progress",
                    "message": f"该锚定已有在途复测（{active['retest_id']}，到期 {active['due_at']}），请先判定其结果。",
                })
            if blockers:
                return {
                    "state": "blocked",
                    "learner_user_id": learner_user_id,
                    "student_ref": {"id": student_id, "version": 0},
                    "anchor": {
                        "assignment_ref": dict(anchor["assignment_ref"]),
                        "objective_ref": dict((anchor.get("definition") or {}).get("objective_ref") or {}),
                        "status": anchor["status"],
                        "school_answer_present": anchor.get("coach_answer") is not None,
                        "hint_count": len(anchor.get("interventions") or {}),
                    },
                    "blockers": blockers,
                    "candidates": [],
                    "pending_count": 0,
                    "engineering_simulation": True,
                }
            try:
                registry = load_registry(os.environ.get("STUDENT_TODAY_REGISTRY") or None)
            except RegistryConfigError:
                raise _err(503, "registry_config_error", "内容注册异常。") from None
            entry = registry.get((ref["id"], anchor["task_digest"]))
            if entry is None or entry.get("engineering_fixture") is not True:
                raise _err(409, "anchor_content_not_registered", "锚定内容未注册为工程模拟。")
            state, code, snapshot = resolve_content_snapshot(
                entry, anchor["definition"]["learning_content_refs"],
                anchor["definition"]["objective_ref"], "learning",
            )
            if state != "ready":
                raise _err(409, "anchor_content_not_ready", f"锚定内容未就绪（{code}）。")
            candidates, pending = retest_candidates(db, tasks, student_id, anchor, snapshot)
            anchor_view = retest_anchor_view(anchor, snapshot)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "候选扫描暂不可用。") from None
    return {
        "state": "ready",
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "anchor": anchor_view,
        "blockers": [],
        "candidates": candidates,
        "pending_count": pending,
        "engineering_simulation": True,
    }


@router.post("/student-today/coach/retests")
def arrange_retest_route(body: RetestArrangeRequest, payload=Depends(require_auth)) -> dict:
    """Z20 安排：台账事件（建任务+下发）与 retests 行同事务；任一步失败整体回滚。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, body.learner_user_id)
    try:
        registry = load_registry(os.environ.get("STUDENT_TODAY_REGISTRY") or None)
    except RegistryConfigError:
        raise _err(503, "registry_config_error", "内容注册异常。") from None
    try:
        with ledger_core.connection(_db_path(), write=True) as db:
            tasks, _ = ledger_core.replay(db)
            result = arrange_retest(
                db, tasks, student_id, coach_id, body.anchor_ref.model_dump(),
                body.item_ref.model_dump(), body.due_at, body.note or "", registry,
            )
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "复测安排未能保存，请重试。") from None
    except RetestBlocked as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    except HTTPException:
        raise  # 业务拒绝原样放行
    except Exception:  # 中途失败：事务已由连接上下文回滚，无半条记录
        raise _err(500, "internal_error", "复测安排未完成，请重试。") from None
    return {
        "retest": retest_coach_view(result["retest"]),
        "assignment_ref": dict(result["retest"]["assignment_ref"]),
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/retests")
def coach_retests(
    learner_user_id: str = Query(min_length=1, max_length=128),
    payload=Depends(require_auth),
) -> dict:
    """Z20 教练复测列表（只读）：含在途/已判定、作答史、评分要点与下次检查时间。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, learner_user_id)
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            retests = coach_retest_list(db, tasks, student_id)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "复测列表暂不可用。") from None
    return {
        "state": "ready" if retests else "empty",
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "retests": retests,
        "engineering_simulation": True,
    }


@router.post("/student-today/coach/retests/decision")
def decide_retest(body: RetestDecisionRequest, payload=Depends(require_auth)) -> dict:
    """Z20 判定：close 须独立答对+算理确认；回流须约下次检查；幂等=同内容重复提交。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, body.learner_user_id)
    try:
        with ledger_core.connection(_db_path(), write=True) as db:
            tasks, _ = ledger_core.replay(db)
            result = record_retest_outcome(
                db, tasks, student_id, coach_id, body.retest_id, body.decision,
                body.assisted, body.assistance_note or "", body.reasoning_confirmed,
                body.reasoning_note or "", body.next_check_at,
            )
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "判定未能保存，请重试。") from None
    except RetestBlocked as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    except HTTPException:
        raise
    except Exception:
        raise _err(500, "internal_error", "判定未完成，请重试。") from None
    return {
        "retest": retest_coach_view(result["retest"]),
        "duplicate": result["duplicate"],
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/retests/evidence")
def coach_retest_evidence(
    learner_user_id: str = Query(min_length=1, max_length=128),
    retest_id: str = Query(pattern=_ID),
    payload=Depends(require_auth),
) -> dict:
    """Z20 单次复测回看（只读）：题面/评分要点/作答史/提示（复测应为空）/判定与下次检查。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, learner_user_id)
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            retests = coach_retest_list(db, tasks, student_id)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "复测回看暂不可用。") from None
    found = next((row for row in retests if row["retest_id"] == retest_id), None)
    if found is None:
        raise _err(404, "retest_not_found", "复测记录不存在或不属于该学生。")
    return {**found, "engineering_simulation": True}
