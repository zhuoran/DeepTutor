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
- 两人交接与家长反馈（Z23）：待办只投影 retests 与交接链的真实事实（在途复测待
  判定/复测到期未作答/判定后检查到期/交接约定检查到期），不发明诊断阈值；交接为
  append-only 链，写入前 base 校验（CAS）防并发覆盖，负责人只是标签不改权限；
  家长摘要教练显式确认后保存版本与事实指纹，事实更新后旧快照标 stale，仅教练端
  保存回看，不自动发送、不调 LLM。
- Z23 review 修复：待办不传 learner_user_id=跨学生聚合（仅真实授权+已绑定学员）；
  交接接口返回该学员全部授权教练（负责人下拉可指派第二教练）；摘要确认携带
  expected_evidence_sha256（编辑时指纹），写事务内比对，期间有新事实→409 冲突
  不自动盖章；跟进检查到期显示该轮真实独立作答（新轮无答不借旧轮）。
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path as _PathParam, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from deeptutor.api.routers.auth import require_auth
from deeptutor.api.routers.student_today import PrivateTaskRoute, _err
from deeptutor.multi_user.context import get_current_user
from deeptutor.multi_user.guardians import guardian_can_access, list_relationships
from deeptutor.multi_user.identity import get_user_by_id
from deeptutor.student_today import coach_followup, ledger_core, photo_intake
from deeptutor.student_today.binding import BindingConfigError, binding_path_from_env, load_binding
from deeptutor.student_today.photo_intake import PhotoIntakeError
from deeptutor.student_today.service import (
    COACH_ANSWERS_TABLE as _TABLE,
    RegistryConfigError,
    RetestBlocked,
    arrange_retest,
    coach_answer_content_sha as _content_sha,
    coach_answer_row as _confirmed_row,
    coach_retest_list,
    load_registry,
    no_store_headers,
    objective_next_step,
    objective_retest_state,
    objective_task_evidence,
    project_hints,
    record_retest_outcome,
    retest_coach_view,
    scan_retest_candidates,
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
    # Z21：教练从照片识别草稿确认录入时回链（手录路径不带，保持既有行为）。
    recognition_id: str | None = Field(default=None, pattern=_ID)


class PhotoUploadRequest(BaseModel):
    """Z21 上传：只收请求体 base64（服务端从不按路径/URL 读本机或远程文件）。"""
    model_config = ConfigDict(extra="forbid")
    learner_user_id: str = Field(min_length=1, max_length=128)
    image_b64: str = Field(min_length=1)


class RecognitionRequest(BaseModel):
    """Z21 框选识别：只带已上传照片的 photo_id 与归一化选区，裁剪由服务端计算。"""
    model_config = ConfigDict(extra="forbid")
    learner_user_id: str = Field(min_length=1, max_length=128)
    photo_id: str = Field(pattern=_ID)
    # 选区形态宽松放行，统一由 photo_intake.validate_rect 校验（400 rect_invalid）
    rect: list[Any] = Field(min_length=1, max_length=16)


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


class HandoverSaveRequest(BaseModel):
    """Z23 交接写入：base=当前最新行 id（CAS）；负责人只是标签，不改任何数据权限。"""
    model_config = ConfigDict(extra="forbid")
    learner_user_id: str = Field(min_length=1, max_length=128)
    base_handover_id: str | None = Field(default=None, pattern=_ID)
    owner_user_id: str | None = Field(default=None, min_length=1, max_length=128)
    next_step: str = Field(min_length=1, max_length=_MAX_TEXT)
    next_check_at: str | None = Field(default=None, max_length=64)
    note: str = Field(default="", max_length=_MAX_TEXT)


class ParentSummarySaveRequest(BaseModel):
    """Z23 摘要确认：objective_ref 由服务端按 assignment_ref 从台账派生，不接受客户端指定。

    expected_evidence_sha256=教练看到草稿时的事实指纹（GET 返回的 current_sha）；
    服务端在写事务内重算比对，期间有新事实→409，不把确认瞬间的指纹盖到旧草稿上。
    不传=向后兼容（旧客户端），不推荐。
    """
    model_config = ConfigDict(extra="forbid")
    learner_user_id: str = Field(min_length=1, max_length=128)
    assignment_ref: _Ref
    content: str = Field(min_length=1, max_length=coach_followup.MAX_SUMMARY_CONTENT)
    expected_evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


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
                # 重试同内容确认：只核对既有回链（同一原答幂等放行），不追加
                # 或替换识别来源——已确认原答的来源在首次确认时已定格（B1）。
                if body.recognition_id:
                    photo_intake.verify_recognition_linked(
                        db, student, body.recognition_id, answer_ref
                    )
                duplicate = True
            else:
                _ensure_table(db)
                now = now_iso()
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
                # Z21 确认回链与原答行/事件/下发同一事务：失败整体回滚，无半条记录。
                if body.recognition_id:
                    photo_intake.link_recognition(
                        db, student, body.recognition_id, answer_ref, coach_id, now
                    )
                duplicate = False
            return {
                "answer_ref": answer_ref, "answer_sha256": sha,
                "confirmed": True, "duplicate": duplicate,
                "engineering_simulation": True,
            }
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "原答未能保存，请重试。") from None
    except PhotoIntakeError as exc:
        raise _err(exc.status, exc.code, exc.message) from None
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
                                "created_at": created_at, "assignment_ref": ref,
                                # Z21：已确认原答回看时一并回看照片识别链（无链=None）。
                                "recognition": photo_intake.recognition_for_answer(
                                    db, student, evidence["answer_ref"]
                                )})
            objective_ref = (task.get("definition") or {}).get("objective_ref")
            retest_state = (
                objective_retest_state(db, student, objective_ref)
                if objective_ref is not None else None
            )
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "回看暂不可用。") from None
    # Z17/Z20：原答与提示同页共存；独立掌握待验与 /coach/evidence 共用 service 状态投影（不再硬编码 True）。
    return {
        "assignment_ref": ref, "answers": answers,
        "hints": project_hints(task),
        "independent_mastery_pending": (
            retest_state["independent_mastery_pending"] if retest_state is not None else True
        ),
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
    next_step = objective_next_step(retest_state)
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
            "latest_retest": retest_state["latest_retest"],
        },
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/retests/candidates")
def coach_retest_candidates(
    learner_user_id: str = Query(min_length=1, max_length=128),
    assignment_id: str = Query(pattern=_ID), assignment_version: int = Query(1, gt=0),
    payload=Depends(require_auth),
) -> dict:
    """Z20 候选扫描（只读）：锚定/快照/数值题候选筛选全部下沉 service，路由只鉴权与映射。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, learner_user_id)
    ref = {"id": assignment_id, "version": assignment_version}
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            scan = scan_retest_candidates(
                db, tasks, student_id, ref,
                lambda: load_registry(os.environ.get("STUDENT_TODAY_REGISTRY") or None),
            )
    except RegistryConfigError:
        raise _err(503, "registry_config_error", "内容注册异常。") from None
    except RetestBlocked as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "候选扫描暂不可用。") from None
    return {
        **scan,
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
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


# ---------------------------------------------------------------------------
# Z21 教练照片识别与人工确认：识别只产草稿，确认沿既有 /coach/answers 事务。
# 照片/选区/识别原稿按学生隔离；客户端 canvas 只做预览，裁剪由服务端计算。
# ---------------------------------------------------------------------------


@router.post("/student-today/coach/photo-intake/photos")
def upload_photo(body: PhotoUploadRequest, payload=Depends(require_auth)) -> dict:
    """上传作业照片原图：magic bytes 验真实类型、≤8MB；只收请求体 base64。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, body.learner_user_id)
    try:
        data, mime = photo_intake.decode_image_b64(
            body.image_b64, photo_intake.MAX_ORIGINAL_BYTES, "原图"
        )
    except PhotoIntakeError as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    try:
        photo = photo_intake.save_photo(_db_path(), student_id, data, mime)
    except PhotoIntakeError as exc:
        # 落盘前的解码校验拒绝（损坏图/压缩炸弹）：零文件零行副作用。
        raise _err(exc.status, exc.code, exc.message) from None
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "照片未能保存，请重试。") from None
    except Exception:
        raise _err(500, "internal_error", "照片未能保存，请重试。") from None
    return {
        "photo": photo,
        "learner_user_id": body.learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "engineering_simulation": True,
    }


@router.post("/student-today/coach/photo-intake/recognitions")
async def recognize_photo(body: RecognitionRequest, payload=Depends(require_auth)) -> dict:
    """框选一道题并识别：服务端从已保存原图按 rect 实际裁剪后送视觉调用。

    识别失败也返回 200 + status=failed + error_code（failed 行与裁剪图已
    落库，照片资料保留），供前端明示补录/补拍/重试/手录。
    """
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, body.learner_user_id)
    try:
        result = await photo_intake.run_recognition(
            _db_path(), student_id, body.photo_id, body.rect
        )
    except PhotoIntakeError as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "识别结果未能保存，请重试。") from None
    except Exception:
        raise _err(500, "internal_error", "识别未完成，请重试。") from None
    error_code = result["error_code"]
    return {
        "status": result["status"],
        "error_code": error_code,
        "message": {
            "vision_unavailable": "当前未配置支持视觉的模型：可直接手录，或在设置里配置视觉模型后重试。",
            "vision_timeout": "识别超时：请重试，或直接手录。",
            "vision_bad_output": "识别结果无法解析：请重试（可框得更大些），或直接手录。",
            "vision_error": "识别服务暂时不可用：请重试，或直接手录。",
        }.get(error_code, "识别完成，请核对草稿后确认。"),
        "recognition": result["recognition"],
        "learner_user_id": body.learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/photo-intake/photos")
def coach_photos(
    learner_user_id: str = Query(min_length=1, max_length=128),
    payload=Depends(require_auth),
) -> dict:
    """照片工作台回看：该学生全部照片与识别记录（draft/failed/confirmed），重登后续看。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, learner_user_id)
    try:
        photos = photo_intake.list_student_photos(_db_path(), student_id)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "照片列表暂不可用。") from None
    return {
        "state": "ready" if photos else "empty",
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "photos": photos,
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/photo-intake/photos/{photo_id}/file")
def coach_photo_file(
    photo_id: str = _PathParam(pattern=_ID),
    payload=Depends(require_auth),
) -> FileResponse:
    """原图私读：仅负责该学生的授权教练可取；inline 展示，no-store 不留共享缓存。"""
    coach_id = _coach(payload)
    db_path = _db_path()
    try:
        photo = photo_intake.get_photo_row(db_path, photo_id)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "照片暂不可用。") from None
    if photo is None:
        raise _err(404, "photo_not_found", "照片不存在。")
    _guard_student(coach_id, photo["student_id"])
    path = photo_intake.photo_root(db_path) / f"{photo_id}.bin"
    if not path.is_file():
        raise _err(503, "photo_storage_error", "照片文件暂不可读。") from None
    return FileResponse(
        path,
        media_type=photo["mime"],
        # nosniff：私有文件内容按声明的图片类型渲染，杜绝内容嗅探。
        headers={**no_store_headers(), "X-Content-Type-Options": "nosniff"},
    )


@router.get("/student-today/coach/photo-intake/recognitions/{recognition_id}/crop")
def coach_recognition_crop(
    recognition_id: str = _PathParam(pattern=_ID),
    payload=Depends(require_auth),
) -> FileResponse:
    """服务端裁剪图回看：与送视觉调用的像素一致，供人工对照核验。"""
    coach_id = _coach(payload)
    db_path = _db_path()
    try:
        row = photo_intake.get_recognition_row(db_path, recognition_id)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "选区暂不可用。") from None
    if row is None:
        raise _err(404, "recognition_not_found", "识别记录不存在。")
    _guard_student(coach_id, row["student_id"])
    path = photo_intake.photo_root(db_path) / f"{recognition_id}_crop.bin"
    if not path.is_file():
        raise _err(503, "photo_storage_error", "选区文件暂不可读。") from None
    return FileResponse(
        path,
        media_type=row["crop_mime"],
        headers={**no_store_headers(), "X-Content-Type-Options": "nosniff"},
    )


# ---------------------------------------------------------------------------
# Z23 两人交接与家长反馈：待办只投影 retests/交接链真实事实；交接 append-only 链
# CAS 防并发覆盖；家长摘要显式确认后保存版本与事实指纹（旧快照在新事实下标 stale）。
# ---------------------------------------------------------------------------


def _username_of(user_id: str | None) -> str | None:
    """user id → username；不存在时返回 None，不虚构显示名。"""
    found = get_user_by_id(user_id) if user_id else None
    return found[0] if found else None


def _with_usernames(row: dict | None, extra_fields: tuple[str, ...] = ()) -> dict | None:
    """user id → username 显示名组装（交接 owner/operator、摘要 confirmed_by）；
    用户不存在时显示 None 不虚构。"""
    if row is None:
        return None
    enriched = dict(row)
    for field in ("owner_user_id", "operator_user_id", *extra_fields):
        enriched[field.removesuffix("_user_id") + "_username"] = _username_of(row.get(field))
    return enriched


def _coach_students(coach_id: str) -> list[tuple[str, str]]:
    """教练已授权 assign_materials 且已绑定 student_today 的 (learner_user_id, student_id)。

    Z23 修复 B1：跨学生待办聚合范围只取真实授权+真实绑定，未绑定的学员跳过
    （单学生入口仍按 _learner_student 404 如实提示）。
    """
    try:
        binding = load_binding(binding_path_from_env())
    except BindingConfigError:
        raise _err(503, "binding_config_error", "绑定配置异常。") from None
    pairs: list[tuple[str, str]] = []
    for rel in list_relationships(guardian_user_id=coach_id):
        if "assign_materials" not in rel.get("permissions", []):
            continue
        student_id = binding.get(rel.get("learner_user_id"))
        if student_id is None:
            continue
        pairs.append((rel["learner_user_id"], student_id))
    return pairs


def _authorized_coaches(learner_user_id: str) -> list[dict]:
    """该学员全部已授权 assign_materials 的教练（含本人），按用户名稳定序。

    Z23 修复 B2：负责人下拉的数据源从"当前教练自己的关系"改为服务端按学员反查，
    A 才能指派同样已授权的 B；列表只是显示辅助，不授予任何数据权限。
    """
    coaches = [
        {
            "user_id": rel["guardian_user_id"],
            "username": _username_of(rel["guardian_user_id"]) or rel["guardian_user_id"],
        }
        for rel in list_relationships(learner_user_id=learner_user_id)
        if "assign_materials" in rel.get("permissions", [])
    ]
    coaches.sort(key=lambda coach: (coach["username"], coach["user_id"]))
    return coaches


@router.get("/student-today/coach/todos")
def coach_todos(
    learner_user_id: str | None = Query(default=None, min_length=1, max_length=128),
    payload=Depends(require_auth),
) -> dict:
    """教练待办（只读投影）：在途复测待判定/复测到期未作答/判定后检查到期/交接约定检查到期。

    Z23 修复 B1：不传 learner_user_id=聚合该教练全部已授权且已绑定学生（跨学生汇总），
    每条待办附 learner_user_id/learner_username；传=单学生（既有行为不变）。
    """
    coach_id = _coach(payload)
    if learner_user_id is not None:
        student_id = _learner_student(coach_id, learner_user_id)
        targets = [(learner_user_id, student_id)]
    else:
        targets = _coach_students(coach_id)
        student_id = None
    todos: list[dict] = []
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            for target_learner, target_student in targets:
                handover = coach_followup.latest_handover(db, target_student)
                for item in coach_followup.coach_todo_items(db, tasks, target_student, handover):
                    if item.get("handover"):
                        item["handover"] = _with_usernames(item["handover"])
                    item["learner_user_id"] = target_learner
                    item["learner_username"] = _username_of(target_learner)
                    todos.append(item)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "待办暂不可用。") from None
    todos.sort(key=lambda item: (ledger_core.timestamp(item["triggered_at"]), item["retest_id"] or ""))
    return {
        "state": "ready" if todos else "empty",
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0} if learner_user_id is not None else None,
        "todos": todos,
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/handovers")
def coach_handovers(
    learner_user_id: str = Query(min_length=1, max_length=128),
    payload=Depends(require_auth),
) -> dict:
    """交接回看（只读）：当前态=最新行；历史 append-only 全量，重登/第二人接手后仍可查。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, learner_user_id)
    try:
        with ledger_core.connection(_db_path()) as db:
            current = coach_followup.latest_handover(db, student_id)
            history = coach_followup.handover_history(db, student_id)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "交接记录暂不可用。") from None
    return {
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "current": _with_usernames(current),
        "history": [_with_usernames(row) for row in history],
        "authorized_coaches": _authorized_coaches(learner_user_id),
        "engineering_simulation": True,
    }


@router.post("/student-today/coach/handovers")
def save_handover_route(body: HandoverSaveRequest, payload=Depends(require_auth)) -> dict:
    """写入一条交接：base 必须等于当前最新行（CAS），过期 409 不静默覆盖；同内容重试幂等。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, body.learner_user_id)
    # 负责人必须是真实可接手的人（已获授权跟进该学生的教练）；负责人本身不改变权限。
    if body.owner_user_id and not guardian_can_access(
        body.owner_user_id, body.learner_user_id, "assign_materials"
    ):
        raise _err(400, "owner_not_authorized", "负责人必须是已获授权跟进该学生的教练。")
    if body.next_check_at:
        try:
            moment = ledger_core.timestamp(body.next_check_at)
        except ledger_core.LedgerError:
            raise _err(400, "invalid_time", "下次检查时间格式不正确。") from None
        if moment <= datetime.now(timezone.utc):
            raise _err(400, "invalid_time", "下次检查时间必须晚于当前时间。")
    if not body.next_step.strip():
        raise _err(400, "invalid_next_step", "下一步不能只有空白。")
    if body.note and not body.note.strip():
        raise _err(400, "invalid_note", "交接备注不能只有空白。")
    now = now_iso()
    try:
        with ledger_core.connection(_db_path(), write=True) as db:
            coach_followup.ensure_followup_tables(db)
            result = coach_followup.save_handover(
                db, student_id=student_id, base_handover_id=body.base_handover_id,
                owner_user_id=body.owner_user_id, next_step=body.next_step,
                next_check_at=body.next_check_at, note=body.note or "",
                operator_user_id=coach_id, now=now,
            )
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "交接记录未能保存，请重试。") from None
    except coach_followup.FollowupBlocked as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    except HTTPException:
        raise  # 业务拒绝原样放行
    except Exception:  # 中途失败：事务已由连接上下文回滚，无半条记录
        raise _err(500, "internal_error", "交接记录未完成，请重试。") from None
    return {
        "handover": _with_usernames(result["handover"]),
        "duplicate": result["duplicate"],
        "learner_user_id": body.learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "authorized_coaches": _authorized_coaches(body.learner_user_id),
        "engineering_simulation": True,
    }


@router.get("/student-today/coach/parent-summaries")
def coach_parent_summaries(
    learner_user_id: str = Query(min_length=1, max_length=128),
    assignment_id: str = Query(pattern=_ID), assignment_version: int = Query(1, gt=0),
    payload=Depends(require_auth),
) -> dict:
    """家长摘要准备（只读）：按锚定任务派生目标，返回事实指纹、可回查摘要版本与预填草稿。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, learner_user_id)
    ref = {"id": assignment_id, "version": assignment_version}
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            anchor = tasks.get(ledger_core.task_key(student_id, ref))
            if anchor is None or not was_issued(anchor):
                raise _err(404, "task_not_found", "锚定任务不存在或尚未下发。")
            objective_ref = (anchor.get("definition") or {}).get("objective_ref")
            if objective_ref is None:
                raise _err(404, "objective_missing", "锚定任务缺少学习目标。")
            handover = coach_followup.latest_handover(db, student_id)
            handover_id = handover["handover_id"] if handover else None
            current_sha = coach_followup.objective_fingerprint(
                db, tasks, student_id, objective_ref, handover_id
            )
            summaries = coach_followup.parent_summaries(db, student_id, objective_ref, current_sha)
            prefill = coach_followup.parent_summary_prefill(
                db, tasks, student_id, objective_ref, ref, handover
            )
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "家长摘要暂不可用。") from None
    return {
        "learner_user_id": learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "anchor_assignment_ref": ref,
        "objective_ref": dict(objective_ref),
        "current_sha": current_sha,
        "prefill": prefill,
        "summaries": [
            _with_usernames(summary, extra_fields=("confirmed_by",))
            for summary in summaries
        ],
        "engineering_simulation": True,
    }


@router.post("/student-today/coach/parent-summaries")
def confirm_parent_summary(body: ParentSummarySaveRequest, payload=Depends(require_auth)) -> dict:
    """显式确认并保存一版家长摘要：objective 服务端派生、指纹定格、append-only 不覆写。"""
    coach_id = _coach(payload)
    student_id = _learner_student(coach_id, body.learner_user_id)
    ref = body.assignment_ref.model_dump()
    if not body.content.strip():
        raise _err(400, "invalid_content", "摘要内容不能只有空白。")
    now = now_iso()
    try:
        with ledger_core.connection(_db_path(), write=True) as db:
            tasks, _ = ledger_core.replay(db)
            anchor = tasks.get(ledger_core.task_key(student_id, ref))
            if anchor is None or not was_issued(anchor):
                raise _err(404, "task_not_found", "锚定任务不存在或尚未下发。")
            objective_ref = (anchor.get("definition") or {}).get("objective_ref")
            if objective_ref is None:
                raise _err(404, "objective_missing", "锚定任务缺少学习目标。")
            coach_followup.ensure_followup_tables(db)
            handover = coach_followup.latest_handover(db, student_id)
            handover_id = handover["handover_id"] if handover else None
            current_sha = coach_followup.objective_fingerprint(
                db, tasks, student_id, objective_ref, handover_id
            )
            # Z23 修复 B3：确认绑定"教练看到草稿时"的指纹；期间有新事实→明确冲突，
            # 不把确认瞬间的最新指纹盖到旧草稿上（保留人工编辑，由前端引导核对后重确认）。
            if body.expected_evidence_sha256 is not None and body.expected_evidence_sha256 != current_sha:
                raise _err(
                    409, "summary_facts_changed",
                    "确认期间有新事实写入，该草稿已不涵盖；请按最新事实核对后重新确认。",
                )
            retest_state = objective_retest_state(db, student_id, objective_ref)
            latest_retest = retest_state.get("latest_retest") or {}
            result = coach_followup.save_parent_summary(
                db, student_id=student_id, objective_ref=objective_ref,
                content=body.content,
                evidence_refs={
                    "anchor_assignment_ref": ref,
                    "objective_ref": dict(objective_ref),
                    "handover_id": handover_id,
                    "retest_id": latest_retest.get("retest_id"),
                },
                evidence_sha256=current_sha, confirmed_by=coach_id, now=now,
            )
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "摘要确认未能保存，请重试。") from None
    except coach_followup.FollowupBlocked as exc:
        raise _err(exc.status, exc.code, exc.message) from None
    except HTTPException:
        raise  # 业务拒绝原样放行
    except Exception:  # 中途失败：事务已由连接上下文回滚，无半条记录
        raise _err(500, "internal_error", "摘要确认未完成，请重试。") from None
    return {
        "summary": _with_usernames(result["summary"], extra_fields=("confirmed_by",)),
        "duplicate": result["duplicate"],
        "current_sha": current_sha,
        "learner_user_id": body.learner_user_id,
        "student_ref": {"id": student_id, "version": 0},
        "engineering_simulation": True,
    }
