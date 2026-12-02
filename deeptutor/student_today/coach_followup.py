"""Z23：教练待办投影、教练间交接与家长摘要（附属表，不新增台账事件类型）。

边界（派单 · 产品阶段4）：
- 待办只投影真实事实：待复核＝在途复测已有独立作答待教练判定；逾期＝复测到期未作答，
  或判定后约定的下次检查时间已到。未到期、未作答、受助、草稿一律不冒充失败或达标；
  连续卡点只显示真实次数（提示/作答记录），不发明教学诊断阈值。
- 交接为 append-only 链（parent_handover_id）：当前态＝最新行；写入前校验 base 即
  compare-and-set，并发接手/迟到请求 409，不静默覆盖他人已保存的交接；同内容重试幂等。
  负责人只是标签，不改变任何数据权限（授权仍只由真实 guardians 关系决定）。
- 家长摘要由教练显式确认后 append-only 保存版本（确认人/时间/证据引用/事实指纹）；
  不自动发送、不外发、不调用 LLM；事实指纹变化后旧快照标记 stale（不冒充涵盖新证据），
  旧版本始终可回查，不覆写。文本预填自可回查事实，工程模拟环境整体明确标识。
- 表与 retests 相同落在 ledger DB；读取方在无表时视为空（PRAGMA 探测，读取不建 DDL）。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from typing import Any
from uuid import uuid4

from deeptutor.student_today import ledger_core
from deeptutor.student_today.service import (
    coach_answer_row,
    coach_retest_list,
    objective_next_step,
    objective_retest_state,
    objective_task_evidence,
    retest_is_due,
)

HANDOVERS_TABLE = "coach_handovers"
SUMMARIES_TABLE = "coach_parent_summaries"

# 存储契约（never break userspace）：交接链与摘要版本均为 append-only 行，不改既有列。
_HANDOVER_COLUMNS = (
    "handover_id", "student_id", "parent_handover_id", "owner_user_id",
    "next_step", "next_check_at", "note", "operator_user_id", "created_at",
)
_SUMMARY_COLUMNS = (
    "summary_id", "student_id", "objective_ref", "content",
    "evidence_refs", "evidence_sha256", "confirmed_by", "confirmed_at",
)

MAX_SUMMARY_CONTENT = 2000


class FollowupBlocked(Exception):
    """交接/摘要业务拒绝（路由层映射 _err）；status/code/message 一次给出。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


def ensure_followup_tables(db) -> None:
    """交接/摘要表 DDL（写入方=交接与摘要确认端点；与台账读取同库）。"""
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {HANDOVERS_TABLE} ("
        "handover_id TEXT PRIMARY KEY, student_id TEXT NOT NULL, "
        "parent_handover_id TEXT, owner_user_id TEXT, "
        "next_step TEXT NOT NULL, next_check_at TEXT, note TEXT, "
        "operator_user_id TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS coach_handovers_student "
        f"ON {HANDOVERS_TABLE}(student_id, created_at)"
    )
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {SUMMARIES_TABLE} ("
        "summary_id TEXT PRIMARY KEY, student_id TEXT NOT NULL, "
        "objective_ref TEXT NOT NULL, content TEXT NOT NULL, "
        "evidence_refs TEXT NOT NULL, evidence_sha256 TEXT NOT NULL, "
        "confirmed_by TEXT NOT NULL, confirmed_at TEXT NOT NULL)"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS coach_parent_summaries_obj "
        f"ON {SUMMARIES_TABLE}(student_id, objective_ref, confirmed_at)"
    )


def _table_present(db, table: str) -> set[str]:
    return {column[1] for column in db.execute(f"PRAGMA table_info({table})")}


def _handover_view(row: dict) -> dict:
    return {key: row[key] for key in _HANDOVER_COLUMNS}


def _summary_view(row: dict) -> dict:
    view = {key: row[key] for key in _SUMMARY_COLUMNS}
    view["objective_ref"] = ledger_core.load_json(row["objective_ref"])
    view["evidence_refs"] = ledger_core.load_json(row["evidence_refs"])
    return view


def latest_handover(db, student_id: str) -> dict | None:
    """该学生当前交接态＝最新一行（rowid=插入序，同秒多行也稳定取真正最新）。"""
    if not _table_present(db, HANDOVERS_TABLE):
        return None
    row = db.execute(
        f"SELECT {', '.join(_HANDOVER_COLUMNS)} FROM {HANDOVERS_TABLE} "
        "WHERE student_id=? ORDER BY rowid DESC LIMIT 1",
        (student_id,),
    ).fetchone()
    return _handover_view(dict(zip(_HANDOVER_COLUMNS, row, strict=True))) if row else None


def handover_history(db, student_id: str) -> list[dict]:
    if not _table_present(db, HANDOVERS_TABLE):
        return []
    rows = db.execute(
        f"SELECT {', '.join(_HANDOVER_COLUMNS)} FROM {HANDOVERS_TABLE} "
        "WHERE student_id=? ORDER BY created_at, handover_id",
        (student_id,),
    ).fetchall()
    return [_handover_view(dict(zip(_HANDOVER_COLUMNS, row, strict=True))) for row in rows]


def save_handover(
    db, *, student_id: str, base_handover_id: str | None, owner_user_id: str | None,
    next_step: str, next_check_at: str | None, note: str | None,
    operator_user_id: str, now: str,
) -> dict:
    """写入一条交接记录（compare-and-set；调用方已在同一写事务内）。

    - base 必须等于当前最新行 id（无记录时必须为 null），否则 409 不静默覆盖；
    - 网络重试幂等：最新行即本次提交的同内容记录（含操作者一致）→ duplicate；
    - 旧记录只追加不修改；负责人 owner_user_id 允许为 null（诚实显示“未指定”）。
    """
    current = latest_handover(db, student_id)
    if current is None:
        if base_handover_id is not None:
            raise FollowupBlocked(409, "handover_outdated", "交接记录已被他人更新，请刷新后重试。")
    elif current["handover_id"] == base_handover_id:
        pass
    else:
        same_content = (
            current["parent_handover_id"] == base_handover_id
            and current["operator_user_id"] == operator_user_id
            and current["owner_user_id"] == (owner_user_id or None)
            and current["next_step"] == next_step
            and (current["next_check_at"] or None) == (next_check_at or None)
            and (current["note"] or None) == (note or None)
        )
        if same_content:
            return {"handover": current, "duplicate": True}
        raise FollowupBlocked(409, "handover_outdated", "交接记录已被他人更新，请刷新后重试。")
    handover_id = "hand_" + uuid4().hex[:16]
    db.execute(
        f"INSERT INTO {HANDOVERS_TABLE}({', '.join(_HANDOVER_COLUMNS)}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (handover_id, student_id, base_handover_id, owner_user_id or None,
         next_step, next_check_at or None, note or None, operator_user_id, now),
    )
    row = db.execute(
        f"SELECT {', '.join(_HANDOVER_COLUMNS)} FROM {HANDOVERS_TABLE} WHERE handover_id=?",
        (handover_id,),
    ).fetchone()
    return {"handover": _handover_view(dict(zip(_HANDOVER_COLUMNS, row, strict=True))), "duplicate": False}


# ---------- 待办投影 ----------

def _attempt_effective_result(attempt: dict) -> str:
    return attempt.get("effective_result") or attempt["original"]["result"]


def _delayed_attempts(task: dict | None) -> list[dict]:
    """任务上的延迟独立作答，按开始时间稳定序；结果取订正后生效值（同复测判定口径）。"""
    if not task:
        return []
    entries = [
        {"attempt_id": attempt["original"]["attempt_id"],
         "result": _attempt_effective_result(attempt),
         "started_at": attempt["original"]["started_at"],
         "ended_at": attempt["original"]["ended_at"]}
        for attempt in task.get("attempts", {}).values()
        if attempt["original"].get("phase") == "delayed"
    ]
    return sorted(entries, key=lambda entry: (ledger_core.timestamp(entry["started_at"]), entry["attempt_id"]))


def _handover_state(handover: dict | None) -> dict | None:
    if handover is None:
        return None
    return {
        "handover_id": handover["handover_id"],
        "owner_user_id": handover["owner_user_id"],
        "next_step": handover["next_step"],
        "next_check_at": handover["next_check_at"],
        "updated_at": handover["created_at"],
        "operator_user_id": handover["operator_user_id"],
    }


def coach_todo_items(
    db, tasks: dict, student_id: str, handover: dict | None,
    now: datetime | None = None,
) -> list[dict]:
    """教练待办（只读投影）：按目标去重，最新一轮复测覆盖旧结项，未到期不列。

    每目标至多一条：在途复测已有独立作答→待复核；在途复测到期未作答→逾期未复测；
    无在途且最近判定约定的下次检查时间已到→跟进到期。学生级另有一条：交接约定的
    下次检查时间已到→交接跟进到期（漏跟检查；每学生至多一条，无复测记录也照实投影）。
    无复测记录不产生目标级待办（不发明卡点阈值；needs_support 等状态由真实事件
    驱动，当前无写入者）。
    """
    moment = now or datetime.now(timezone.utc)
    retests = {view["retest_id"]: view for view in coach_retest_list(db, tasks, student_id)}
    objectives: dict[str, dict] = {}
    for view in retests.values():
        objectives.setdefault(ledger_core.canonical(view["objective_ref"]), view["objective_ref"])
    handover_state = _handover_state(handover)
    items: list[dict] = []
    for objective_ref in objectives.values():
        state = objective_retest_state(db, student_id, objective_ref)
        active = state["active_retest"]
        category = None
        retest_id = None
        triggered_at = None
        if active is not None:
            view = retests[active["retest_id"]]
            retest_id = view["retest_id"]
            delayed = _delayed_attempts(
                tasks.get(ledger_core.task_key(student_id, view["assignment_ref"]))
            )
            if delayed:
                category = "retest_review"
                triggered_at = delayed[-1]["ended_at"]
            elif retest_is_due(view, moment):
                category = "retest_due"
                triggered_at = view["due_at"]
        else:
            latest = state["latest_retest"]
            if latest["decided"] and latest["next_check_at"]:
                try:
                    due = ledger_core.timestamp(latest["next_check_at"]) <= moment
                except ledger_core.LedgerError:
                    due = False
                if due:
                    category = "check_due"
                    retest_id = latest["retest_id"]
                    triggered_at = latest["next_check_at"]
        if category is None:
            continue
        view = retests[retest_id]
        anchor_task = tasks.get(ledger_core.task_key(student_id, view["anchor_ref"]))
        school_answer = None
        if anchor_task is not None:
            evidence = anchor_task.get("coach_answer")
            if evidence is not None:
                stem, answer, grading_note, _, created_at = coach_answer_row(db, student_id, evidence)
                school_answer = {
                    "answer_ref": evidence["answer_ref"], "stem": stem, "answer": answer,
                    "grading_note": grading_note, "created_at": created_at,
                    "assignment_ref": dict(anchor_task["assignment_ref"]),
                }
        # 提示统计＝同目标全部任务（与家长摘要预填同口径）；时间保持 ISO 字符串可回查。
        hint_times = [
            hint["at"]
            for entry in objective_task_evidence(db, tasks, student_id, objective_ref)
            for hint in entry["hints"]
        ]
        hints = {
            "count": len(hint_times),
            "first_at": min(hint_times) if hint_times else None,
            "last_at": max(hint_times) if hint_times else None,
        }
        latest_independent = None
        if category in ("retest_review", "check_due"):
            # Z23 修复 B4：读"该轮"复测任务上的真实独立作答；新轮未作答不借旧轮结果冒充。
            if category == "check_due":
                delayed = _delayed_attempts(
                    tasks.get(ledger_core.task_key(student_id, view["assignment_ref"]))
                )
            if delayed:
                latest_independent = {
                    "attempt_id": delayed[-1]["attempt_id"],
                    "result": delayed[-1]["result"],
                    "at": delayed[-1]["ended_at"],
                }
        if category == "retest_review" and latest_independent is not None:
            suggested_next_step = "已有独立复测作答，请核对算理并给出判定。"
        else:
            suggested_next_step = objective_next_step(state)
        items.append({
            "category": category,
            "student_id": student_id,
            "objective_ref": dict(objective_ref),
            "anchor_assignment_ref": dict(view["anchor_ref"]),
            "retest_id": retest_id,
            "retest_assignment_ref": dict(view["assignment_ref"]),
            "retest_due_at": view["due_at"],
            "retest_next_check_at": view["next_check_at"],
            "retest_decision": view["decision"],
            "triggered_at": triggered_at,
            "school_answer": school_answer,
            "hints": hints,
            "latest_independent": latest_independent,
            "handover": dict(handover_state) if handover_state else None,
            "suggested_next_step": suggested_next_step,
        })
    # 学生级：交接约定的下次检查时间已到→交接跟进到期（漏跟检查，学生级至多一条）。
    if handover is not None and handover.get("next_check_at"):
        try:
            due = ledger_core.timestamp(handover["next_check_at"]) <= moment
        except ledger_core.LedgerError:
            due = False
        if due:
            items.append({
                "category": "handover_check_due",
                "student_id": student_id,
                "objective_ref": None,
                "anchor_assignment_ref": None,
                "retest_id": None,
                "retest_assignment_ref": None,
                "retest_due_at": None,
                "retest_next_check_at": handover["next_check_at"],
                "retest_decision": None,
                "triggered_at": handover["next_check_at"],
                "school_answer": None,
                "hints": {"count": 0, "first_at": None, "last_at": None},
                "latest_independent": None,
                "handover": dict(handover_state) if handover_state else None,
                "suggested_next_step": handover["next_step"],
            })
    items.sort(key=lambda item: (ledger_core.timestamp(item["triggered_at"]), item["retest_id"] or ""))
    return items


# ---------- 家长摘要 ----------

def objective_fingerprint(
    db, tasks: dict, student_id: str, objective_ref: dict, handover_id: str | None,
) -> str:
    """目标事实指纹：确认时点可回查事实的 canonical 摘要（原答/作答/提示/复测/当前交接）。

    只读派生，无第二存储；指纹变化即代表摘要依据的事实已更新，旧快照标 stale。
    作答取订正后生效值（与复测判定/待办口径一致），避免订正后旧摘要仍冒充最新事实。
    """
    facts = []
    for entry in objective_task_evidence(db, tasks, student_id, objective_ref):
        task = tasks.get(ledger_core.task_key(student_id, entry["assignment_ref"]))
        records = task.get("attempts", {}) if task else {}
        facts.append({
            "assignment_ref": entry["assignment_ref"],
            "status": entry["status"],
            "school_answers": [
                {"answer_ref": answer["answer_ref"], "answer_sha256": answer["answer_sha256"]}
                for answer in entry["school_answers"]
            ],
            "attempts": [{
                "attempt_id": attempt["attempt_id"],
                "phase": attempt["phase"],
                "result": records.get(attempt["attempt_id"], {}).get("effective_result") or attempt["result"],
                "at": attempt["at"],
            } for attempt in entry["attempts"]],
            "hints": [{"intervention_id": hint["intervention_id"], "at": hint["at"]} for hint in entry["hints"]],
        })
    retests = []
    for view in coach_retest_list(db, tasks, student_id):
        if ledger_core.canonical(view["objective_ref"]) != ledger_core.canonical(objective_ref):
            continue
        retests.append({
            "retest_id": view["retest_id"], "due_at": view["due_at"], "decision": view["decision"],
            "assisted": view["assisted"], "next_check_at": view["next_check_at"],
            "decided_at": view["decided_at"], "created_at": view["created_at"],
            "engineering_fixture": view["engineering_fixture"],
        })
    payload = ledger_core.canonical({"tasks": facts, "retests": retests, "handover_id": handover_id})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parent_summaries(db, student_id: str, objective_ref: dict, current_sha: str) -> list[dict]:
    """该目标的全部已确认摘要（升序），逐行标 stale＝事实指纹与当前不一致。"""
    if not _table_present(db, SUMMARIES_TABLE):
        return []
    rows = db.execute(
        f"SELECT {', '.join(_SUMMARY_COLUMNS)} FROM {SUMMARIES_TABLE} "
        "WHERE student_id=? AND objective_ref=? ORDER BY confirmed_at, summary_id",
        (student_id, ledger_core.canonical(objective_ref)),
    ).fetchall()
    summaries = []
    for row in rows:
        view = _summary_view(dict(zip(_SUMMARY_COLUMNS, row, strict=True)))
        view["stale"] = view["evidence_sha256"] != current_sha
        summaries.append(view)
    return summaries


def save_parent_summary(
    db, *, student_id: str, objective_ref: dict, content: str,
    evidence_refs: dict, evidence_sha256: str, confirmed_by: str, now: str,
) -> dict:
    """确认并保存一版家长摘要（append-only 不覆写；同内容同指纹同确认人重复确认幂等）。"""
    row = db.execute(
        f"SELECT {', '.join(_SUMMARY_COLUMNS)} FROM {SUMMARIES_TABLE} "
        "WHERE student_id=? AND objective_ref=? AND content=? AND evidence_sha256=? AND confirmed_by=? "
        "ORDER BY confirmed_at, summary_id LIMIT 1",
        (student_id, ledger_core.canonical(objective_ref), content, evidence_sha256, confirmed_by),
    ).fetchone()
    if row is not None:
        return {"summary": _summary_view(dict(zip(_SUMMARY_COLUMNS, row, strict=True))), "duplicate": True}
    summary_id = "psum_" + uuid4().hex[:16]
    db.execute(
        f"INSERT INTO {SUMMARIES_TABLE}({', '.join(_SUMMARY_COLUMNS)}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (summary_id, student_id, ledger_core.canonical(objective_ref), content,
         ledger_core.canonical(evidence_refs), evidence_sha256, confirmed_by, now),
    )
    row = db.execute(
        f"SELECT {', '.join(_SUMMARY_COLUMNS)} FROM {SUMMARIES_TABLE} WHERE summary_id=?",
        (summary_id,),
    ).fetchone()
    return {"summary": _summary_view(dict(zip(_SUMMARY_COLUMNS, row, strict=True))), "duplicate": False}


def _fmt(moment: Any) -> str:
    return str(moment)[:19].replace("T", " ")


def _result_label(result: str | None) -> str:
    if result == "correct":
        return "答对"
    if result == "incorrect":
        return "答错"
    return "未知结果"


def parent_summary_prefill(
    db, tasks: dict, student_id: str, objective_ref: dict, anchor_ref: dict,
    handover: dict | None,
) -> str:
    """从可回查事实预填摘要草稿（无 LLM、只述事实、不宣称提分/独立掌握）。

    结构最少含：起点（原答）、帮助与独立表现的区别、最近独立复测结果、未解决项、下一步；
    无独立结果时明确写“待验证”；工程模拟环境整体在文首标识。
    """
    state = objective_retest_state(db, student_id, objective_ref)
    entries = objective_task_evidence(db, tasks, student_id, objective_ref)
    anchor_answer = None
    for entry in entries:
        if entry["assignment_ref"] == anchor_ref and entry["school_answers"]:
            anchor_answer = entry["school_answers"][0]
            break
    learning_attempts = 0
    delayed: list[tuple[str, str, str]] = []  # (attempt_id, effective_result, ended_at)
    hint_times: list[str] = []
    for entry in entries:
        task = tasks.get(ledger_core.task_key(student_id, entry["assignment_ref"]))
        records = task.get("attempts", {}) if task else {}
        for attempt in entry["attempts"]:
            if attempt["phase"] == "learning":
                learning_attempts += 1
            elif attempt["phase"] == "delayed":
                effective = records.get(attempt["attempt_id"], {}).get("effective_result") or attempt["result"]
                delayed.append((attempt["attempt_id"], effective, attempt["at"]))
        hint_times.extend(hint["at"] for hint in entry["hints"])
    hint_count = len(hint_times)
    first_hint_at = min(hint_times) if hint_times else None
    delayed.sort(key=lambda row: (ledger_core.timestamp(row[2]), row[0]))
    lines: list[str] = [
        "【工程模拟演练】本摘要由工程模拟环境中的记录生成，仅供演练与确认流程验证，不代表任何真实学生的表现。",
        "",
        "一、起点（校内原答）",
    ]
    if anchor_answer is not None:
        entry = f"- 任务 {anchor_ref['id']}（{_fmt(anchor_answer['created_at'])}）：题面「{anchor_answer['stem']}」；"
        entry += f"校内原答「{anchor_answer['answer']}」"
        if anchor_answer["grading_note"]:
            entry += f"；批阅「{anchor_answer['grading_note']}」"
        lines.append(entry + "。")
    else:
        lines.append("- 暂无校内原答记录。")
    lines += ["", "二、帮助与独立表现的区别"]
    if hint_count:
        hint_line = f"- 已给帮助：{hint_count} 次提示"
        if first_hint_at is not None:
            hint_line += f"（首次 {_fmt(first_hint_at)}）"
        lines.append(hint_line + "。受助后答对不等于独立掌握，独立结论以延迟复测为准。")
    else:
        lines.append("- 本目标暂无提示记录；独立结论以延迟复测为准。")
    lines.append(f"- 学习阶段作答 {learning_attempts} 次；延迟独立复测作答 {len(delayed)} 次。")
    if delayed:
        lines.append(f"- 最近一次独立复测结果：{_result_label(delayed[-1][1])}（{_fmt(delayed[-1][2])}）。")
    else:
        lines.append("- 暂无独立复测作答，独立表现待验证。")
    lines += ["", "三、最近独立复测状态"]
    active = state["active_retest"]
    latest = state["latest_retest"]
    if active is not None:
        lines.append(f"- 复测 {active['retest_id']} 在途，到期时间 {_fmt(active['due_at'])}，尚未判定。")
    elif latest is not None and latest["decided"]:
        label = {"close": "独立达标结项", "remediate": "需补练", "diagnose": "需补诊断", "absent": "缺席"}.get(latest["decision"] or "", latest["decision"] or "未知")
        line = f"- 最近一轮复测判定：{label}（{_fmt(latest['decided_at'])}）。"
        if latest["next_check_at"]:
            line += f"约定下次检查时间 {_fmt(latest['next_check_at'])}。"
        lines.append(line)
    else:
        lines.append("- 暂无复测记录，独立掌握状态待验证。")
    lines += ["", "四、未解决项", f"- {objective_next_step(state)}"]
    lines += ["", "五、下一步"]
    if handover is not None and handover["next_step"]:
        lines.append(f"- {handover['next_step']}")
    else:
        lines.append("- 暂未约定下一步。")
    lines.append("")
    lines.append("请教练核对以上内容、按实际沟通需要修改后显式确认。摘要仅保存供教练端回看，不会自动发送给家长。")
    return "\n".join(lines)
