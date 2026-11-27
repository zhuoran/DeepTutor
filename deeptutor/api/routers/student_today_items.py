"""Open, answer and review one numeric item in an isolated student task.

Z17：在订正流程上点一层提示。提示由服务端固定版本生成（学生不得自报内容/时间），
先落盘为 intervention_recorded 事件、成功后才返回展示；重登后开题/回看可读回。
受助任务独立掌握始终待验——受助答对不等于独立掌握。
Z20：延迟独立复测任务（reserved_check 池）在本入口的约束——未到期不能开题/作答；
复测禁用提示（独立条件）；作答须写算理（reasoning），落账 phase="delayed"；
讲解与教师答案永不进学生侧（判分只在服务端）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from deeptutor.api.routers.auth import require_auth
from deeptutor.api.routers.student_today import PrivateTaskRoute, _err
from deeptutor.multi_user.context import get_current_user
from deeptutor.student_today import ledger_core
from deeptutor.student_today.binding import BindingConfigError, binding_path_from_env, load_binding
from deeptutor.student_today.service import (
    HINT_ID_PREFIX,
    NOTE_FIELDS,
    RegistryConfigError,
    RESPONSE_PREFIX,
    objective_retest_state,
    load_registry,
    project_attempts,
    project_hints,
    retest_entry,
    retest_for_task,
    retest_is_due,
    retest_student_view,
    resolve_content_snapshot,
)

router = APIRouter(route_class=PrivateTaskRoute)
_ACTIVE = {"issued", "in_progress", "awaiting_check", "needs_support"}
_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
# Z19：responses 表契约单一事实源在 service；本文件保留私有别名供既有用点（提交/幂等比对）。
_RESPONSE_PREFIX = RESPONSE_PREFIX
_MAX_ANSWER_LENGTH = 32
_MAX_NOTE_LENGTH = 500
_NOTE_FIELDS = NOTE_FIELDS

# Z17 固定 v1 工程数值策略提示：仅此一版，不含答案或数值。
# 版本变更须新增 hint_version 并改投影；真实教学提示接入另批验收。
HINT_VERSION = 1
HINT_TRIGGER = "student_requested_hint_v1"
HINT_TEXT = (
    "先估计积的大致范围，再按整数乘法计算。想一想两个因数各缩放了多少倍，"
    "积应怎样缩放？最后用估算检查小数点的位置。"
)


class AssignmentRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=_ID)
    version: int = Field(gt=0, strict=True)


class OpenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assignment_ref: AssignmentRef


class HintRequest(OpenRequest):
    """学生只能声明要提示的题；内容、层级、时间一律服务端生成。"""
    item: AssignmentRef
    content_manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _note(value: str | None) -> str | None:
    return (value or "").strip() or None


class SubmitRequest(OpenRequest):
    item: AssignmentRef
    answer: str = Field(min_length=1, max_length=_MAX_ANSWER_LENGTH)
    attempt_id: str = Field(pattern=_ID)
    content_manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    correction_reason: str | None = Field(default=None, max_length=_MAX_NOTE_LENGTH)
    self_check: str | None = Field(default=None, max_length=_MAX_NOTE_LENGTH)
    # Z20：复测作答的算理说明（如何确定结果）；学习任务不填（提交侧按任务类型强制）。
    reasoning: str | None = Field(default=None, max_length=_MAX_NOTE_LENGTH)


def _student(payload) -> str:
    user = get_current_user()
    if payload is None or not user or not user.id or user.id == "local-admin":
        raise _err(403, "auth_disabled", "学生任务需要有效登录。")
    try:
        student = load_binding(binding_path_from_env()).get(user.id)
    except BindingConfigError:
        raise _err(503, "binding_config_error", "绑定配置异常。") from None
    if student is None:
        raise _err(403, "unbound", "当前账号未绑定学生身份。")
    return student


def _db_path() -> Path:
    path = os.environ.get("STUDENT_TODAY_LEDGER_DB")
    if not path or not Path(path).is_file():
        raise _err(503, "ledger_error", "学习台账暂不可用。")
    return Path(path)


def _task(tasks: dict, student: str, ref: dict) -> dict:
    task = tasks.get(ledger_core.task_key(student, ref))
    if task is None or task["status"] == "draft":
        raise _err(404, "task_not_found", "任务不存在或尚未下发。")
    return task


def _numeric(text: str) -> Decimal:
    value = text.strip()
    if len(value) > _MAX_ANSWER_LENGTH or not _NUMBER.fullmatch(value):
        raise ValueError("invalid numeric answer")
    return Decimal(value)


def _open_numeric_item(db, student: str, task: dict) -> tuple[dict, str, Decimal, dict | None]:
    """开题校验（open/hint/submit 共用）：返回题面、manifest SHA、判分值、复测行|None。

    Z20：复测任务未到期拒绝开题（due_at 由教练明确给出，无系统阈值）；复测内容绑定
    走 retests 行钉死的包（reserved_check 用途批准），不依赖注册表当前内容。
    """
    if task["status"] not in _ACTIVE:
        raise _err(409, "task_not_active", "任务当前不可作答。")
    retest = retest_for_task(db, student, task)
    if retest is not None and retest.get("decided"):
        raise _err(409, "retest_decided", "复测已判定，不再接受作答。")
    if retest is not None and not retest_is_due(retest):
        raise _err(409, "retest_not_due", f"复测未到期：到期时间 {retest['due_at']}。")
    if retest is None:
        try:
            registry = load_registry(os.environ.get("STUDENT_TODAY_REGISTRY") or None)
        except RegistryConfigError:
            raise _err(503, "registry_config_error", "内容注册异常。") from None
        entry, required_use = registry.get((task["assignment_ref"]["id"], task["task_digest"])), "learning"
    else:
        entry, required_use = retest_entry(retest), "reserved_check"
    if entry is None or entry.get("engineering_fixture") is not True:
        raise _err(409, "pending_content", "内容尚未备好或暂无工程样板。")
    definition = task["definition"]
    refs = definition["learning_content_refs"]
    if len(refs) != 1:
        raise _err(409, "pending_content", "此入口只提供一道数值题。")
    state, _, snapshot = resolve_content_snapshot(entry, refs, definition["objective_ref"], required_use)
    if state != "ready" or snapshot is None:
        raise _err(409, "pending_content", "内容校验未通过，请联系教练。")
    ref = refs[0]
    items, files = snapshot
    row = items[(ref["id"], ref["version"])]
    try:
        teacher = ledger_core.load_json(files["teacher_answers.json"].decode("utf-8"))
        expected = _numeric(teacher[row["answer_key"]]["answer"])
    except (KeyError, ValueError, AttributeError, TypeError):
        raise _err(409, "pending_content", "此任务暂不具备数值判分条件。") from None
    if ledger_core.load_json(row["options"]) or ledger_core.load_json(row["figures"]):
        raise _err(409, "pending_content", "此任务暂不具备数值作答条件。")
    return {**ref, "stem": row["stem"]}, entry["package_manifest_sha256"], expected, retest


def _record(db, tasks: dict, student: str, ref: dict, now: str, kind: str, payload: dict) -> None:
    event = {
        "schema_version": 1, "event_id": "ev_today_" + uuid4().hex,
        "student_id": student, "assignment_ref": ref, "at": now,
        "actor": {"kind": "student", "id": student}, "event_type": kind, "payload": payload,
    }
    ledger_core.apply(tasks, event)
    db.execute("INSERT INTO events(event_id, payload) VALUES (?, ?)",
               (event["event_id"], ledger_core.canonical(event)))


def _submission_result(attempt_id: str, original: dict, duplicate: bool, count: int) -> dict:
    return {
        "attempt_id": attempt_id, "result": original["result"],
        "response_ref": original["response_ref"], "duplicate": duplicate, "attempt_count": count,
        "engineering_simulation": True,
    }


def _mastery_fields(db, student: str, task: dict) -> dict:
    """目标级独立掌握状态（Z20：教练复测 close 判定 = 结项；受助答对≠独立掌握）。"""
    state = objective_retest_state(db, student, task["definition"]["objective_ref"])
    if state["closed_retest"] is not None:
        note = "该目标已按延迟独立复测达标结项。"
    elif state["active_retest"] is not None:
        note = f"复测已安排：到期时间 {state['active_retest']['due_at']}，到期后独立作答。"
    else:
        note = None
    return {
        "independent_mastery_pending": state["independent_mastery_pending"],
        "independent_mastery_note": note,
    }


@router.post("/student-today/items")
def open_item(body: OpenRequest, payload=Depends(require_auth)) -> dict:
    student = _student(payload)
    ref = body.assignment_ref.model_dump()
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            task = _task(tasks, student, ref)
            item, content_sha, _, retest = _open_numeric_item(db, student, task)
            mastery = _mastery_fields(db, student, task)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "学习台账暂不可用。") from None
    response = {
        "item": item,
        # 开题即读回该任务的持久提示：重登后可继续订正，不依赖客户端缓存。
        "hints": project_hints(task),
        **mastery,
        "binding": {
            "student_id": student, "assignment_ref": ref,
            "item_ref": {"id": item["id"], "version": item["version"]},
            "content_manifest_sha256": content_sha,
        },
        "answer_format": {"kind": "numeric", "max_length": _MAX_ANSWER_LENGTH},
        "engineering_simulation": True,
    }
    if retest is not None:
        response["retest"] = retest_student_view(retest)
    return response


def _hint_content_ref(item_ref: dict, content_sha: str) -> str:
    return ledger_core.canonical({
        "item_ref": item_ref, "content_manifest_sha256": content_sha, "hint_version": HINT_VERSION,
    })


@router.post("/student-today/hint")
def request_hint(body: HintRequest, payload=Depends(require_auth)) -> dict:
    """先落盘、后展示：提示未持久保存成功前不向学生返回任何文本。"""
    student = _student(payload)
    ref = body.assignment_ref.model_dump()
    item_ref = body.item.model_dump()
    try:
        # 与提交同一写锁：重放→任务/内容/绑定校验→幂等→落事件，任一步失败整体回滚。
        with ledger_core.connection(_db_path(), write=True) as db:
            tasks, _ = ledger_core.replay(db)
            task = _task(tasks, student, ref)
            # Z20：复测任务禁用学生自点提示——独立条件一旦受助，达标判定即被拒。
            if retest_for_task(db, student, task) is not None:
                raise _err(409, "retest_hint_disabled", "复测须独立完成，不提供提示。")
            item, content_sha, _, _ = _open_numeric_item(db, student, task)
            if item_ref != {"id": item["id"], "version": item["version"]} \
                    or body.content_manifest_sha256 != content_sha:
                raise _err(409, "stale_item", "题目版本已变化，请重新打开任务。")
            if not task["attempts"]:
                raise _err(409, "hint_requires_attempt", "请先提交一次自己的作答，再使用提示。")
            content_ref = _hint_content_ref(item_ref, content_sha)
            existing = next(
                (iid for iid, p in task["interventions"].items()
                 if iid.startswith(HINT_ID_PREFIX) and p["content_ref"] == content_ref),
                None,
            )
            if existing is not None:
                saved = next(p for p in task["interventions"].values() if p["intervention_id"] == existing)
                return {
                    "hint": _hint_projection(saved),
                    "duplicate": True,
                    "independent_mastery_pending": True,
                    "engineering_simulation": True,
                }
            now = datetime.now(timezone.utc).isoformat()
            intervention_id = "hint_today_" + uuid4().hex
            event = {
                "schema_version": 1, "event_id": "ev_today_" + uuid4().hex,
                "student_id": student, "assignment_ref": ref, "at": now,
                "actor": {"kind": "student", "id": student},
                "event_type": "intervention_recorded",
                "payload": {
                    "started_at": now, "ended_at": now,
                    "intervention_id": intervention_id, "attempt_id": None,
                    "kind": "strategy", "trigger": HINT_TRIGGER,
                    "content_ref": content_ref, "next_action": HINT_TEXT,
                },
            }
            ledger_core.apply(tasks, event)
            db.execute("INSERT INTO events(event_id, payload) VALUES (?, ?)",
                       (event["event_id"], ledger_core.canonical(event)))
            return {
                "hint": _hint_projection(task["interventions"][intervention_id]),
                "duplicate": False,
                "independent_mastery_pending": True,
                "engineering_simulation": True,
            }
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "提示未能保存，请重试。") from None


def _hint_projection(payload: dict) -> dict:
    content = ledger_core.load_json(payload["content_ref"])
    return {
        "intervention_id": payload["intervention_id"],
        "item_ref": content["item_ref"],
        "content_manifest_sha256": content["content_manifest_sha256"],
        "hint_version": content["hint_version"],
        "level": content["hint_version"],  # 一层提示：level 与版本同为 1，勿把 kind 当层级
        "text": payload["next_action"],
        "trigger": payload["trigger"],
        "at": payload["ended_at"],
    }


@router.post("/student-today/submit")
def submit_answer(body: SubmitRequest, payload=Depends(require_auth)) -> dict:
    student = _student(payload)
    ref = body.assignment_ref.model_dump()
    item_ref = body.item.model_dump()
    try:
        answer = _numeric(body.answer)
    except ValueError:
        raise _err(422, "invalid_answer", "请输入有限的十进制数值。") from None

    try:
        # Recheck the latest task and validated content under the same lock as both writes.
        with ledger_core.connection(_db_path(), write=True) as db:
            tasks, _ = ledger_core.replay(db)
            task = _task(tasks, student, ref)
            item, content_sha, expected, retest = _open_numeric_item(db, student, task)
            if item_ref != {"id": item["id"], "version": item["version"]} or body.content_manifest_sha256 != content_sha:
                raise _err(409, "stale_item", "题目版本已变化，请重新打开任务。")
            db.execute(
                "CREATE TABLE IF NOT EXISTS responses ("
                "response_ref TEXT PRIMARY KEY, answer TEXT NOT NULL, manifest_sha TEXT NOT NULL)"
            )
            # Additive columns: databases written before notes existed keep their rows and stay readable.
            # Add only what is missing so repeat submissions on a migrated database do not fail.
            present = {row[1] for row in db.execute("PRAGMA table_info(responses)")}
            for column in _NOTE_FIELDS:
                if column not in present:
                    db.execute(f"ALTER TABLE responses ADD COLUMN {column} TEXT")
            notes = {name: _note(getattr(body, name)) for name in _NOTE_FIELDS}
            if retest is not None:
                # Z20 复测：独立作答，算理必填；订正原因/自检是受助订正流程的字段，复测不适用。
                if notes["reasoning"] is None:
                    raise _err(422, "reasoning_required", "复测作答请写出算理：你是怎样确定结果的？")
                notes["correction_reason"] = notes["self_check"] = None
            prior = task["attempts"].get(body.attempt_id)
            if prior is not None:
                original = prior["original"]
                row = db.execute(
                    f"SELECT answer, manifest_sha, {', '.join(_NOTE_FIELDS)} FROM responses"
                    " WHERE response_ref=?",
                    (original["response_ref"],),
                ).fetchone()
                if (row != (body.answer, content_sha, *(notes[name] for name in _NOTE_FIELDS))
                        or original["item_ref"] != item_ref):
                    raise _err(409, "attempt_conflict", "同一提交编号已有不同内容。")
                return _submission_result(body.attempt_id, original, True, len(task["attempts"]))

            now = datetime.now(timezone.utc).isoformat()
            if task["status"] == "issued":
                _record(db, tasks, student, ref, now, "state_changed", {
                    "from_status": "issued", "to_status": "in_progress", "reason": "first submission",
                })
            original = {
                "started_at": now, "ended_at": now, "attempt_id": body.attempt_id, "item_ref": item_ref,
                "phase": "delayed" if retest is not None else "learning",
                "result": "correct" if answer == expected else "incorrect",
                "response_ref": _RESPONSE_PREFIX + uuid4().hex,
            }
            _record(db, tasks, student, ref, now, "attempt_recorded", original)
            # Same transaction as the attempt event above: a note never lands without its answer, or vice versa.
            db.execute(
                f"INSERT INTO responses(response_ref, answer, manifest_sha, {', '.join(_NOTE_FIELDS)})"
                f" VALUES (?, ?, ?, {', '.join('?' for _ in _NOTE_FIELDS)})",
                (original["response_ref"], body.answer, content_sha,
                 *(notes[name] for name in _NOTE_FIELDS)),
            )
            return _submission_result(body.attempt_id, original, False, len(task["attempts"]))
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "作答未能保存，请重试。") from None


@router.get("/student-today/review")
def review(
    assignment_id: str = Query(pattern=_ID), assignment_version: int = Query(1, gt=0),
    payload=Depends(require_auth),
) -> dict:
    student = _student(payload)
    ref = {"id": assignment_id, "version": assignment_version}
    try:
        with ledger_core.connection(_db_path()) as db:
            tasks, _ = ledger_core.replay(db)
            task = _task(tasks, student, ref)
            # Z19：作答投影下沉 service（与教练跨会话证据共用）；回看只读，不写任何记录。
            attempts = project_attempts(db, task)
            mastery = _mastery_fields(db, student, task)
            retest = retest_for_task(db, student, task)
    except ledger_core.LedgerError:
        raise _err(503, "ledger_error", "作答记录暂不可用。") from None
    response = {
        "assignment_ref": ref, "status": task["status"], "attempts": attempts,
        "hints": project_hints(task),
        # 无提示记录不构成独立证据：受助答对≠独立掌握；目标级状态由复测判定给出（Z20）。
        **mastery,
        "engineering_simulation": True,
    }
    if retest is not None:
        response["retest"] = retest_student_view(retest)
    return response
