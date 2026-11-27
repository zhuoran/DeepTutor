"""P0a 学生今日任务：注册表 + 内容门 + 学生安全投影（全部只读）。

规则（Z08B §4）：
- 注册表只做服务端定位；每次请求重读当前包、核 manifest SHA 与 content_check 现状；
  不缓存批准结论（撤回即时生效）。
- assignment_ref + task_digest 绑定 package_manifest_sha256；definition.source_digest
  是源草案报告SHA，与包 manifest SHA 无关，不参与绑定比较。
- learning_content_refs 逐项精确存在且 learning 用途获批才 ready；
  任何缺口 → pending_content（待备课），不暴露内部路径/题面/答案。
- 所有任务 release_ready 恒 False；engineering_simulation 台账只作内部模拟。
"""
from __future__ import annotations

import csv
from decimal import Decimal
import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import ledger_core
from .content_check_core import check_package


class RegistryConfigError(Exception):
    """注册表配置缺失/非法 —— 503。"""


class LedgerReadError(Exception):
    """台账缺失/损坏/校验失败 —— 503。"""


# Z17 学生自点提示的干预 ID 专用前缀：与教练跟进（intervention_count）区分，
# 页面上的“教练跟进次数”不把学生自点提示计入。
HINT_ID_PREFIX = "hint_today_"


def project_hints(task: dict) -> list[dict]:
    """从台账任务投影已持久保存的提示（学生/教练回看共用；只读派生，无第二存储）。"""
    hints = []
    for intervention_id, payload in task.get("interventions", {}).items():
        if not intervention_id.startswith(HINT_ID_PREFIX):
            continue
        content = ledger_core.load_json(payload["content_ref"])
        hints.append({
            "intervention_id": intervention_id,
            "item_ref": content["item_ref"],
            "content_manifest_sha256": content["content_manifest_sha256"],
            "hint_version": content["hint_version"],
            "level": content["hint_version"],  # 一层提示：level 与版本同为 1，勿把 kind 当层级
            "text": payload["next_action"],
            "trigger": payload["trigger"],
            "at": payload["ended_at"],
        })
    hints.sort(key=lambda hint: hint["at"])
    return hints


# Z19：responses 表存储契约（写入方=student_today_items.submit_answer）。
# 前缀与订正/自检列清单属存储格式（never break userspace）：单一事实源在此，路由层引用。
# Z20 追加 reasoning 列（复测作答的算理说明）：旧行为 NULL，additive 迁移不破坏既有读写。
RESPONSE_PREFIX = "resp_today_"
NOTE_FIELDS = ("correction_reason", "self_check", "reasoning")


def project_attempts(db, task: dict) -> list[dict]:
    """从台账任务投影作答史（学生/教练回看共用；只读派生，无第二存储）。

    旧行兼容：responses 缺列时只 SELECT 存在列；response_ref 无 resp_today_
    前缀（旧记录）时 answer=None；行缺失视为台账不自洽（missing_response）。
    Z20 起附 phase（learning/delayed，区分原学练与延迟独立复测）与全部作答附注；
    缺列（旧库）时附注键仍在、值为 None，消费方无需按 presence 分支。
    """
    present = {column[1] for column in db.execute("PRAGMA table_info(responses)")}
    selected = [name for name in NOTE_FIELDS if name in present]
    columns = ", ".join(["answer", *selected])
    attempts = []
    for attempt_id, attempt in task["attempts"].items():
        original = attempt["original"]
        response_ref = original["response_ref"]
        answer = None
        notes = {}
        if response_ref.startswith(RESPONSE_PREFIX):
            row = db.execute(
                f"SELECT {columns} FROM responses WHERE response_ref=?",
                (response_ref,),
            ).fetchone()
            ledger_core.require(row is not None, "missing_response")
            answer = row[0]
            notes = dict(zip(selected, row[1:], strict=True))
        entry = {
            "attempt_id": attempt_id, "answer": answer, "result": original["result"],
            "item_ref": original["item_ref"], "at": original["ended_at"],
            "phase": original["phase"],
        }
        for name in NOTE_FIELDS:
            entry[name] = notes.get(name)
        attempts.append(entry)
    return attempts


# Z19：coach_answers 表存储契约（写入方=student_today_coach.record_answer）。
# 表名与原答行校验在此单一事实源：录入落账、单任务回看、跨会话聚合共用，不复制 SQL。
COACH_ANSWERS_TABLE = "coach_answers"


def coach_answer_content_sha(stem: str, answer: str, grading_note: str) -> str:
    """已确认原答的内容摘要：录入落账与回看校验共用（防行内容被改写）。"""
    return hashlib.sha256(ledger_core.canonical([stem, answer, grading_note]).encode("utf-8")).hexdigest()


def coach_answer_row(db, student: str, evidence: dict) -> tuple:
    """已确认校内原答行：按台账 evidence 事件查表并校验摘要（各回看入口共用）。

    行缺失=台账不自洽（missing_coach_answer）；行内容与录入摘要不符=corrupt_coach_answer。
    """
    row = db.execute(
        f"SELECT stem, answer, grading_note, answer_sha256, created_at FROM {COACH_ANSWERS_TABLE} "
        "WHERE answer_ref=? AND student_id=? AND objective_ref=?",
        (evidence["answer_ref"], student, ledger_core.canonical(evidence["objective_ref"])),
    ).fetchone()
    ledger_core.require(row is not None, "missing_coach_answer")
    ledger_core.require(
        row[3] == evidence["answer_sha256"] == coach_answer_content_sha(*row[:3]),
        "corrupt_coach_answer",
    )
    return row


def was_issued(task: dict) -> bool:
    """已下发 = 台账发生过 draft→issued（其后暂停/恢复不影响）；从草稿暂停的从未下发。

    台账允许 draft→paused（paused_from="draft"）：只看 status 会把从未下发的暂停
    草稿误当学习证据。跨会话证据的锚定与聚合一律用本规则（现有事件字段，不改状态机）。
    """
    return any(
        event["event_type"] == "state_changed" and event["payload"]["to_status"] == "issued"
        for event in task["events"]
    )


def objective_task_evidence(db, tasks: dict, student_id: str, objective_ref: dict) -> list[dict]:
    """Z19 跨会话证据聚合（只读）：同学生 + 精确同 objective_ref（含版本）+ 已下发的全部任务。

    按创建时间升序（ledger_core.timestamp 时区感知），任务键作稳定次键；
    原答/作答/提示全部复用既有投影，无第二存储、不复制评分逻辑；
    排除草稿与从草稿暂停的任务（was_issued）。
    """
    related = []
    for key, task in tasks.items():
        if key[0] != student_id or not was_issued(task):
            continue
        if (task.get("definition") or {}).get("objective_ref") != objective_ref:
            continue
        related.append((ledger_core.timestamp(task["events"][0]["at"]), key, task))
    related.sort(key=lambda entry: (entry[0], entry[1]))
    collected = []
    for _, _, task in related:
        school_answers = []
        evidence = task.get("coach_answer")
        if evidence is not None:
            stem, answer, grading_note, _, created_at = coach_answer_row(db, student_id, evidence)
            school_answers.append({
                **evidence,
                "stem": stem,
                "answer": answer,
                "grading_note": grading_note,
                "created_at": created_at,
                "assignment_ref": dict(task["assignment_ref"]),
            })
        collected.append({
            "assignment_ref": dict(task["assignment_ref"]),
            "status": task["status"],
            "created_at": task["events"][0]["at"],
            "school_answers": school_answers,
            "attempts": project_attempts(db, task),
            "hints": project_hints(task),
        })
    return collected


_VISIBLE_STATUSES = ("issued", "in_progress", "awaiting_check", "needs_support", "paused")

_NO_STORE_HEADERS = {
    "Cache-Control": "no-store, private",
    "Pragma": "no-cache",
    "Vary": "Authorization, Cookie",
}


def no_store_headers() -> dict:
    return dict(_NO_STORE_HEADERS)


# ---------- 注册表 ----------

def _strict_json_loads(raw: str) -> dict:
    def unique(pairs):
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise RegistryConfigError("duplicate_json_key")
            result[key] = value
        return result

    try:
        data = json.loads(raw, object_pairs_hook=unique)
    except RegistryConfigError:
        raise
    except (ValueError, RecursionError) as exc:
        raise RegistryConfigError("invalid_json") from exc
    if not isinstance(data, dict):
        raise RegistryConfigError("invalid_json")
    return data


def _hex64(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def load_registry(path_str: str | None) -> dict[tuple[str, str], dict]:
    """返回 (assignment_ref.id, task_digest) -> entry；严格校验。"""
    if not path_str:
        raise RegistryConfigError("config_missing")
    try:
        raw = Path(path_str).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RegistryConfigError("config_read_error") from exc
    data = _strict_json_loads(raw)
    if set(data) != {"schema_version", "entries"} or type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise RegistryConfigError("invalid_schema")
    if not isinstance(data["entries"], list):
        raise RegistryConfigError("invalid_schema")
    entries: dict[tuple[str, str], dict] = {}
    for item in data["entries"]:
        base = {"assignment_ref", "task_digest", "package_root", "package_manifest_sha256"}
        allowed = base | {"engineering_fixture"}
        if not isinstance(item, dict) or not base <= set(item) <= allowed:
            raise RegistryConfigError("unknown_fields")
        if not ledger_core.identifier(item["assignment_ref"]):
            raise RegistryConfigError("invalid_assignment_ref")
        if not _hex64(item["task_digest"]) or not _hex64(item["package_manifest_sha256"]):
            raise RegistryConfigError("invalid_digest")
        if not isinstance(item["package_root"], str) or not item["package_root"]:
            raise RegistryConfigError("invalid_package_root")
        if not isinstance(item.get("engineering_fixture", False), bool):
            raise RegistryConfigError("invalid_fixture_flag")
        key = (item["assignment_ref"], item["task_digest"])
        if key in entries:
            raise RegistryConfigError("duplicate_entry")
        entries[key] = item
    return entries


# ---------- 内容门 ----------

def _read_items(raw: bytes) -> dict[tuple[str, int], dict]:
    items: dict[tuple[str, int], dict] = {}
    with io.StringIO(raw.decode("utf-8"), newline="") as fh:
        for row in csv.DictReader(fh):
            items[(row["id"], int(row["version"]))] = row
    return items


def _current_status(status_events: list[dict], ref: dict) -> dict | None:
    current = None
    for row in status_events:
        if row.get("subject_ref") != ref:
            continue
        current = row
    return current


def _use_approved(item_row: dict, status_events: list[dict], use: str) -> bool:
    """题目按指定用途（learning / Z20 复测的 reserved_check）当前获批。"""
    try:
        uses = json.loads(item_row.get("uses") or "[]")
    except ValueError:
        return False
    if not isinstance(uses, list) or use not in uses:
        return False
    ref = {"id": item_row["id"], "version": int(item_row["version"])}
    status = _current_status(status_events, ref)
    if not status or status.get("event_type") != "approved":
        return False
    scope_uses = status.get("scope_uses")
    return isinstance(scope_uses, list) and use in scope_uses


def _package_path(root: Path, name: str) -> Path:
    # 必须在复制前校验路径；快照检查器无法识别原包中的符号链接。
    if (not isinstance(name, str) or not name.strip() or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or PurePosixPath(name).is_absolute() or PurePosixPath(name).as_posix() != name
            or any(part in ("", ".", "..") for part in name.split("/"))):
        raise ValueError("unsafe package path")
    path = root
    for part in PurePosixPath(name).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("package symlink")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("outside package")
    return path


def resolve_content_snapshot(
    entry: dict | None, content_refs: list[dict], objective_ref: dict, required_use: str = "learning",
) -> tuple[str, str, tuple[dict, dict] | None]:
    """获取校验通过的服务端快照。题面和判分均使用同一份已校验字节。

    required_use：学习任务核 learning 批准；Z20 复测任务核 reserved_check 批准。
    """
    if entry is None:
        return "pending_content", "not_registered", None
    package_root = Path(entry["package_root"]).absolute()
    try:
        if package_root.is_symlink() or not package_root.is_dir():
            raise ValueError("unsafe package root")
        manifest_path = _package_path(package_root, "manifest.json")
        manifest_bytes = manifest_path.read_bytes()
        current_sha = hashlib.sha256(manifest_bytes).hexdigest()
    except (OSError, ValueError, RuntimeError):
        return "pending_content", "package_unreadable", None
    if current_sha != entry["package_manifest_sha256"]:
        return "pending_content", "manifest_mismatch", None
    try:
        manifest = ledger_core.load_json(manifest_bytes.decode("utf-8"))
        files = manifest["files"]
        if not isinstance(files, dict):
            raise ValueError("invalid files")
        buffers = {}
        for name, digest in files.items():
            if name == "manifest.json" or not _hex64(digest):
                raise ValueError("invalid file digest")
            raw = _package_path(package_root, name).read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                return "pending_content", "manifest_mismatch", None
            buffers[name] = raw
        # shortcut: 小包每次复制校验；容量验收前换成不可变版本目录，不能缓存审批结论。
        with TemporaryDirectory(prefix="student-content-") as directory:
            snapshot = Path(directory)
            (snapshot / "manifest.json").write_bytes(manifest_bytes)
            for name, raw in buffers.items():
                target = snapshot / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
            result = check_package(snapshot)
        if result.get("errors") or result.get("gaps") or result.get("publishable") is not True:
            return "pending_content", "check_not_approved", None
        if (manifest_path.read_bytes() != manifest_bytes
                or any(hashlib.sha256(_package_path(package_root, name).read_bytes()).hexdigest() != digest
                       for name, digest in files.items())):
            return "pending_content", "manifest_mismatch", None
        items = _read_items(buffers["items.csv"])
        status_events = ledger_core.load_json(buffers["status_events.json"].decode("utf-8"))
        if not isinstance(status_events, list):
            raise ValueError("status_events not a list")
    except (OSError, ValueError, KeyError, UnicodeError, TypeError, RuntimeError):
        return "pending_content", "package_unreadable", None
    for ref in content_refs:
        row = items.get((ref["id"], ref["version"]))
        if row is None:
            return "pending_content", "content_ref_missing", None
        if not _use_approved(row, status_events, required_use):
            return "pending_content", "content_ref_not_approved", None
        if objective_ref not in ledger_core.load_json(row["objective_refs"]):
            return "pending_content", "objective_ref_mismatch", None
    return "ready", "ok", (items, buffers)


def resolve_content(
    entry: dict | None, content_refs: list[dict], objective_ref: dict, required_use: str = "learning",
) -> tuple[str, str]:
    """列表只返回内容状态。"""
    state, code, _ = resolve_content_snapshot(entry, content_refs, objective_ref, required_use)
    return state, code


# ---------- 台账读取与投影 ----------

def read_student_tasks(db_path: str | None, student_id: str) -> list[dict]:
    """只读重放台账并返回学生安全投影；库缺失/损坏 → LedgerReadError。"""
    if not db_path:
        raise LedgerReadError("db_not_configured")
    from pathlib import Path as _P
    if not _P(db_path).exists():
        raise LedgerReadError("db_missing")
    try:
        tasks = ledger_core.read_tasks(db_path)
    except ledger_core.LedgerError as exc:
        raise LedgerReadError(str(exc)) from exc
    visible = []
    for key, task in sorted(tasks.items()):
        if key[0] != student_id or task["status"] not in _VISIBLE_STATUSES:
            continue
        definition = task.get("definition") or {}
        visible.append({
            "assignment_ref": dict(task["assignment_ref"]),
            "status": task["status"],
            "paused": task["status"] == "paused",
            "attempt_count": len(task.get("attempts", {})),
            # 教练跟进语义：学生自点提示（hint_today_ 前缀）不计入。
            "intervention_count": len([
                iid for iid in task.get("interventions", {}) if not iid.startswith(HINT_ID_PREFIX)
            ]),
            "_task_digest": task["task_digest"],
            "_content_refs": list(definition.get("learning_content_refs", [])),
            "_objective_ref": dict(definition["objective_ref"]),
        })
    return visible


def project_response(visible: list[dict], registry: dict, retests: dict[str, dict] | None = None) -> dict:
    """学生任务列表投影（只读）。retests：assignment_ref.id → 复测行投影（Z20）。"""
    retests = retests or {}
    now = datetime.now(timezone.utc)
    tasks = []
    for item in visible:
        retest = retests.get(item["assignment_ref"]["id"])
        if retest is not None:
            entry, required_use = retest_entry(retest), "reserved_check"
        else:
            entry = registry.get((item["assignment_ref"]["id"], item["_task_digest"]))
            required_use = "learning"
        content_state, code = resolve_content(entry, item["_content_refs"], item["_objective_ref"], required_use)
        task = {
            "assignment_ref": {"id": item["assignment_ref"]["id"], "version": item["assignment_ref"]["version"]},
            "status": item["status"],
            "paused": item["paused"],
            "attempt_count": item["attempt_count"],
            "intervention_count": item["intervention_count"],
            "content_state": content_state,
            "content_state_code": code,
            "release_ready": False,
        }
        if retest is not None:
            # 未到期不能作答：列表即给真实到期时间，学生可见“何时可以开始”。
            is_due = retest_is_due(retest, now)
            task["retest"] = {**retest_student_view(retest), "is_due": is_due}
        if content_state == "ready" and entry and entry.get("engineering_fixture") is True:
            can_answer = item["status"] in {"issued", "in_progress", "awaiting_check", "needs_support"}
            # Z20：已判定的复测不再接受作答，证据就此定档。
            task["can_answer"] = can_answer and (
                retest is None or (is_due and not task["retest"]["decided"])
            )
        tasks.append(task)
    state = "ready" if tasks else "empty"
    return {
        "state": state,
        "student_view": {
            "title": "学习任务",
            "note": "显示待完成任务，暂未按日期筛选；内部模拟记录（engineering_simulation）。",
            "engineering_simulation": True,
        },
        "tasks": tasks,
    }


# ---------- Z20 延迟独立复测与失败回流 ----------
#
# 派单约束的实现位置：
# - 复测候选来自内容包 reserved_check 保留验收池（content_check 已内建该用途与
#   family_pool_conflict 题族隔离规则），同目标、已人工批准、对该学生未曝光。
# - 台账只承载任务生命周期（task_created / draft→issued / delayed attempt）；
#   安排时间与教练判定是台账事件词汇表之外的教练工作记录（task_created/state_changed
#   payload 键集由 validate() 严格锁定、状态机无终态），仿 coach_answers 先例存
#   同库 side table retests：引用指回 assignment_ref，append-only 证据不动旧行。
# - 教练明确安排时间（不自定 24h 阈值）；缺依据（候选待批准）保留待核，不替人工批准。
# - 独立条件：复测任务禁提示（学生自点提示入口关死）、判定时核受助与缺席，
#   受助/缺席均不能结项；仅数值对不自动结项（须按评分要点确认算理）。

RETESTS_TABLE = "retests"
# 判定值（存行 decision 列）：close=独立达标结项；remediate=回流补练；
# diagnose=回流补诊断；absent=缺席（无 delayed 作答）。均须人工教练给出。
RETEST_DECISIONS = ("close", "remediate", "diagnose", "absent")

# 数值题准入规则单一事实源（学生作答入口 _open_numeric_item 与复测候选扫描共用）：
# 当前仅支持无选项、无图示且教师答案为有限十进制数值的题目。
MAX_NUMERIC_ANSWER_LENGTH = 32
_NUMERIC_ANSWER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def parse_numeric_answer(text: str) -> Decimal:
    """解析学生/教师数值答案；非有限十进制数或超长抛 ValueError。"""
    if not isinstance(text, str):
        raise ValueError("invalid numeric answer")
    value = text.strip()
    if len(value) > MAX_NUMERIC_ANSWER_LENGTH or not _NUMERIC_ANSWER_RE.fullmatch(value):
        raise ValueError("invalid numeric answer")
    return Decimal(value)


def numeric_item_expected(row: dict, teacher_answers: dict) -> tuple[Decimal | None, str | None]:
    """校验题目是否满足当前学生数值入口作答与判分条件；返回 (expected, reason)。"""
    try:
        expected = parse_numeric_answer(teacher_answers[row["answer_key"]]["answer"])
    except (KeyError, ValueError, AttributeError, TypeError):
        return None, "此任务暂不具备数值判分条件。"
    try:
        has_options = bool(ledger_core.load_json(row["options"]))
        has_figures = bool(ledger_core.load_json(row["figures"]))
    except (KeyError, TypeError, ledger_core.LedgerError):
        return None, "此任务暂不具备数值作答条件。"
    if has_options or has_figures:
        return None, "此任务暂不具备数值作答条件。"
    return expected, None


class RetestBlocked(Exception):
    """复测业务拒绝（路由层映射 _err）；status/code/message 一次给出。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


_RETEST_COLUMNS = (
    "retest_id", "student_id", "anchor_ref", "objective_ref", "assignment_ref",
    "item_ref", "family_id", "stem", "scoring", "package_root",
    "package_manifest_sha256", "engineering_fixture", "due_at", "note",
    "created_by", "created_at", "decision", "assisted", "assistance_note",
    "reasoning_confirmed", "reasoning_note", "next_check_at", "decided_by", "decided_at",
)


def ensure_retests(db) -> None:
    """复测表 DDL（写入方=教练安排/判定端点；与台账事件同一事务）。"""
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {RETESTS_TABLE} ("
        "retest_id TEXT PRIMARY KEY, student_id TEXT NOT NULL, "
        "anchor_ref TEXT NOT NULL, objective_ref TEXT NOT NULL, "
        "assignment_ref TEXT NOT NULL UNIQUE, item_ref TEXT NOT NULL, "
        "family_id TEXT NOT NULL, stem TEXT NOT NULL, scoring TEXT NOT NULL, "
        "package_root TEXT NOT NULL, package_manifest_sha256 TEXT NOT NULL, "
        "engineering_fixture INTEGER NOT NULL, due_at TEXT NOT NULL, note TEXT NOT NULL, "
        "created_by TEXT NOT NULL, created_at TEXT NOT NULL, "
        "decision TEXT, assisted INTEGER, assistance_note TEXT, "
        "reasoning_confirmed INTEGER, reasoning_note TEXT, next_check_at TEXT, "
        "decided_by TEXT, decided_at TEXT)"
    )
    # 每个锚定任务同时最多一个在途复测（按学生隔离：anchor_ref 只含引用 id/version，
    # 不同学生可同名任务）；判定落定（decision 非 NULL）后锚定可再安排。
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS retests_one_active "
        f"ON {RETESTS_TABLE}(student_id, anchor_ref) WHERE decision IS NULL"
    )


def _retest_present(db) -> set[str]:
    return {column[1] for column in db.execute(f"PRAGMA table_info({RETESTS_TABLE})")}


def _retest_rows(db, student_id: str) -> list[dict]:
    """该学生全部复测行（旧库无表 → 空列表；缺列只 SELECT 存在列）。"""
    present = _retest_present(db)
    if not present:
        return []
    columns = [name for name in _RETEST_COLUMNS if name in present]
    rows = db.execute(
        f"SELECT {', '.join(columns)} FROM {RETESTS_TABLE} "
        "WHERE student_id=? ORDER BY created_at, retest_id",
        (student_id,),
    ).fetchall()
    return [dict(zip(columns, row, strict=True)) for row in rows]


def _retest_view(row: dict) -> dict:
    """复测行对外投影：JSON 引用列与 scoring 还原为对象，布尔列还原为布尔。"""
    view = dict(row)
    for key in ("anchor_ref", "objective_ref", "assignment_ref", "item_ref"):
        view[key] = ledger_core.load_json(row[key])
    view["scoring"] = ledger_core.load_json(row["scoring"]) if row.get("scoring") else None
    view["engineering_fixture"] = bool(row["engineering_fixture"])
    for key in ("assisted", "reasoning_confirmed"):
        view[key] = None if row[key] is None else bool(row[key])
    view["decided"] = row["decision"] is not None
    return view


def retest_for_task(db, student_id: str, task: dict) -> dict | None:
    """任务是否为复测任务：assignment_ref 精确命中该学生的一行复测记录。"""
    if not _retest_present(db):
        return None
    columns = _RETEST_COLUMNS
    row = db.execute(
        f"SELECT {', '.join(columns)} FROM {RETESTS_TABLE} WHERE student_id=? AND assignment_ref=?",
        (student_id, ledger_core.canonical(dict(task["assignment_ref"]))),
    ).fetchone()
    return _retest_view(dict(zip(columns, row, strict=True))) if row is not None else None


def active_retest_for_anchor(db, student_id: str, anchor_ref: dict) -> dict | None:
    """锚定任务当前在途复测（未判定）：候选扫描提示与安排拒绝共用。"""
    if not _retest_present(db):
        return None
    row = db.execute(
        f"SELECT {', '.join(_RETEST_COLUMNS)} FROM {RETESTS_TABLE} "
        "WHERE student_id=? AND anchor_ref=? AND decision IS NULL",
        (student_id, ledger_core.canonical(anchor_ref)),
    ).fetchone()
    return _retest_view(dict(zip(_RETEST_COLUMNS, row, strict=True))) if row is not None else None


def load_student_retests(db_path: str | None, student_id: str) -> dict[str, dict]:
    """学生任务列表用：assignment_ref.id → 复测投影；库缺失/损坏 → LedgerReadError。"""
    if not db_path:
        raise LedgerReadError("db_not_configured")
    if not Path(db_path).is_file():
        raise LedgerReadError("db_missing")
    try:
        with ledger_core.connection(db_path) as db:
            return {
                view["assignment_ref"]["id"]: view
                for view in map(_retest_view, _retest_rows(db, student_id))
            }
    except ledger_core.LedgerError as exc:
        raise LedgerReadError(str(exc)) from exc


def retest_entry(view: dict) -> dict:
    """复测行的内容绑定（等价注册表 entry）：包根与 manifest SHA 在安排时钉死。"""
    return {
        "package_root": view["package_root"],
        "package_manifest_sha256": view["package_manifest_sha256"],
        "engineering_fixture": view["engineering_fixture"],
    }


def retest_student_view(view: dict) -> dict:
    """学生侧复测投影：只暴露到期时间与锚定/判定状态，不泄露题族与包路径。"""
    return {
        "retest_id": view["retest_id"],
        "due_at": view["due_at"],
        "anchor_assignment_ref": view["anchor_ref"],
        "objective_ref": view["objective_ref"],
        "decision": view["decision"],
        "decided": view["decided"],
    }


def retest_is_due(view: dict, now: datetime | None = None) -> bool:
    """到期判断：due_at 由教练明确给出，无系统默认阈值。"""
    moment = now or datetime.now(timezone.utc)
    try:
        return ledger_core.timestamp(view["due_at"]) <= moment
    except ledger_core.LedgerError:
        return False


def retest_anchor_blockers(anchor_task: dict) -> list[dict]:
    """锚定任务的关键独立条件（缺一不可安排）：已下发、有原答、有受助、受助后订正答对。

    订正答对须发生在首条帮助结束之后（帮助在前、答对在后才算受助订正）。
    """
    blockers = []
    if not was_issued(anchor_task):
        blockers.append(("anchor_not_issued", "锚定任务尚未下发。"))
    if anchor_task.get("coach_answer") is None:
        blockers.append(("anchor_no_school_answer", "锚定任务缺校内原答。"))
    interventions = anchor_task.get("interventions") or {}
    first_help_end = None
    corrected_after_help = False
    if interventions:
        first_help_end = min(
            ledger_core.timestamp(payload["ended_at"]) for payload in interventions.values()
        )
        corrected_after_help = any(
            attempt["effective_result"] == "correct"
            and ledger_core.timestamp(attempt["original"]["started_at"]) >= first_help_end
            for attempt in anchor_task.get("attempts", {}).values()
        )
    if not interventions:
        blockers.append(("anchor_no_help", "锚定任务无受助记录，不构成受助订正证据。"))
    elif not corrected_after_help:
        blockers.append(("anchor_no_corrected_attempt", "锚定任务缺受助后的订正答对。"))
    return [{"code": code, "message": message} for code, message in blockers]


def retest_candidates(db, tasks: dict, student_id: str, anchor_task: dict, snapshot) -> tuple[list[dict], int]:
    """候选扫描：保留验收池中同目标、已批准、对该学生未曝光且满足数值入口条件的题。

    曝光以“已下发”与历史复测行计（无法证明学生没看过已下发任务的题面），同题号跨版本
    一律排除；题族排除同时合并当前包内已曝光题与历史 retests 行保存的 family_id
    （跨包更新后不复发已曝光题族）。非数值题（含选项/图示或非十进制答案）直接过滤。
    """
    items, buffers = snapshot
    status_events = ledger_core.load_json(buffers["status_events.json"].decode("utf-8"))
    teacher = ledger_core.load_json(buffers["teacher_answers.json"].decode("utf-8"))
    objective_ref = anchor_task["definition"]["objective_ref"]
    exposed = set()
    for key, task in tasks.items():
        if key[0] != student_id or not was_issued(task):
            continue
        for ref in (task.get("definition") or {}).get("learning_content_refs", []):
            exposed.add((ref["id"], ref["version"]))
    retest_rows = _retest_rows(db, student_id)
    for row in retest_rows:
        ref = ledger_core.load_json(row["item_ref"])
        exposed.add((ref["id"], ref["version"]))
    exposed_item_ids = {ref[0] for ref in exposed}
    exposed_families = {items[ref]["family_id"] for ref in exposed if ref in items and items[ref].get("family_id")}
    exposed_families.update(row["family_id"] for row in retest_rows if row.get("family_id"))
    candidates = []
    pending = 0
    for (item_id, version), row in sorted(items.items()):
        try:
            uses = json.loads(row.get("uses") or "[]")
            if not isinstance(uses, list) or "reserved_check" not in uses:
                continue
            if objective_ref not in ledger_core.load_json(row["objective_refs"]):
                continue
        except (ValueError, ledger_core.LedgerError):
            continue
        family_id = row.get("family_id") or ""
        if (item_id, version) in exposed or item_id in exposed_item_ids or (family_id and family_id in exposed_families):
            continue
        if not _use_approved(row, status_events, "reserved_check"):
            pending += 1
            continue
        expected, _ = numeric_item_expected(row, teacher)
        if expected is None:
            continue
        candidates.append({
            "item_ref": {"id": item_id, "version": version},
            "family_id": family_id,
            "stem": row["stem"],
        })
    return candidates, pending


def retest_anchor_view(anchor_task: dict, snapshot) -> dict:
    """候选接口的锚定摘要：题面/帮助数/订正情况供教练核对可比性（只读投影）。"""
    items, _ = snapshot
    stem = None
    for ref in anchor_task["definition"]["learning_content_refs"]:
        row = items.get((ref["id"], ref["version"]))
        if row is not None:
            stem = row["stem"]
            break
    return {
        "assignment_ref": dict(anchor_task["assignment_ref"]),
        "objective_ref": dict(anchor_task["definition"]["objective_ref"]),
        "status": anchor_task["status"],
        "stem": stem,
        "school_answer_present": anchor_task.get("coach_answer") is not None,
        "hint_count": len(anchor_task.get("interventions") or {}),
        "corrected_after_help": not retest_anchor_blockers(anchor_task),
    }


def _anchor_blockers_with_active(db, student_id: str, anchor_ref: dict, anchor: dict) -> list[dict]:
    blockers = retest_anchor_blockers(anchor)
    active = active_retest_for_anchor(db, student_id, anchor_ref)
    if active is not None:
        blockers.append({
            "code": "retest_in_progress",
            "message": f"该锚定已有在途复测（{active['retest_id']}，到期 {active['due_at']}），请先判定其结果。",
        })
    return blockers


def _resolve_anchor_snapshot(anchor: dict, anchor_ref: dict, registry: dict) -> tuple[dict, tuple[dict, dict]]:
    """校验锚定内容注册为工程夹具且整包通过 check_package（不放宽整包人审门）。"""
    entry = registry.get((anchor_ref["id"], anchor["task_digest"]))
    if entry is None or entry.get("engineering_fixture") is not True:
        raise RetestBlocked(409, "anchor_content_not_registered", "锚定内容未注册为工程模拟，不能安排复测。")
    state, code, snapshot = resolve_content_snapshot(
        entry, anchor["definition"]["learning_content_refs"],
        anchor["definition"]["objective_ref"], "learning",
    )
    if state != "ready" or snapshot is None:
        raise RetestBlocked(
            409, "anchor_content_not_ready",
            f"锚定内容包未就绪（{code}）：内容包须整包通过审核批准后方可安排复测。",
        )
    return entry, snapshot


def scan_retest_candidates(
    db, tasks: dict, student_id: str, anchor_ref: dict, load_registry_fn,
) -> dict:
    """复测候选扫描（只读业务编排下沉 service，与 arrange_retest 共用锚定与快照校验）。"""
    anchor = tasks.get(ledger_core.task_key(student_id, anchor_ref))
    if anchor is None:
        raise RetestBlocked(404, "anchor_not_found", "锚定任务不存在或不属于该学生。")
    blockers = _anchor_blockers_with_active(db, student_id, anchor_ref, anchor)
    if blockers:
        return {
            "state": "blocked",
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
        }
    registry = load_registry_fn()
    _, snapshot = _resolve_anchor_snapshot(anchor, anchor_ref, registry)
    candidates, pending = retest_candidates(db, tasks, student_id, anchor, snapshot)
    return {
        "state": "ready",
        "anchor": retest_anchor_view(anchor, snapshot),
        "blockers": [],
        "candidates": candidates,
        "pending_count": pending,
    }


def arrange_retest(
    db, tasks: dict, student_id: str, coach_id: str, anchor_ref: dict, item_ref: dict,
    due_at: str, note: str, registry: dict,
) -> dict:
    """教练安排延迟独立复测（写事务内调用）：校验锚定与候选 → 建任务+下发+落 retests 行。

    服务端重算全部规则（候选必须在当前扫描结果中、到期须晚于现在），不信任客户端。
    """
    anchor = tasks.get(ledger_core.task_key(student_id, anchor_ref))
    if anchor is None:
        raise RetestBlocked(404, "anchor_not_found", "锚定任务不存在或不属于该学生。")
    blockers = _anchor_blockers_with_active(db, student_id, anchor_ref, anchor)
    if blockers:
        raise RetestBlocked(409, blockers[0]["code"], "；".join(entry["message"] for entry in blockers))
    entry, snapshot = _resolve_anchor_snapshot(anchor, anchor_ref, registry)
    candidates, pending = retest_candidates(db, tasks, student_id, anchor, snapshot)
    if not any(row["item_ref"] == item_ref for row in candidates):
        detail = f"另有 {pending} 题待人工批准。" if pending else "请核对内容批准与数值题入口条件。"
        raise RetestBlocked(
            409, "retest_candidate_not_available",
            "候选题不可用：须为已批准、同目标、未曝光、不同题族且符合数值入口的保留验收题。" + detail,
        )
    try:
        due_moment = ledger_core.timestamp(due_at)
    except ledger_core.LedgerError:
        raise RetestBlocked(422, "invalid_due_at", "到期时间须为带时区的 ISO 时间。") from None
    if due_moment <= datetime.now(timezone.utc):
        raise RetestBlocked(422, "retest_due_in_past", "到期时间必须晚于当前时间。")
    candidate = next(row for row in candidates if row["item_ref"] == item_ref)
    items, buffers = snapshot
    candidate_row = items[(item_ref["id"], item_ref["version"])]
    teacher = ledger_core.load_json(buffers["teacher_answers.json"].decode("utf-8"))
    try:
        scoring = teacher[candidate_row["answer_key"]].get("scoring_draft")
    except (KeyError, AttributeError, TypeError):
        scoring = None
    now = datetime.now(timezone.utc).isoformat()
    new_ref = {"id": "asg_retest_" + uuid4().hex[:12], "version": 1}
    anchor_definition = anchor["definition"]
    basis = {
        "kind": "z20_delayed_retest",
        "anchor_ref": anchor_ref,
        "objective_ref": anchor_definition["objective_ref"],
        "candidate": item_ref,
        "due_at": due_at,
        "anchor_task_digest": anchor["task_digest"],
    }
    plan = (
        f"延迟独立复测（教练安排）：到期时间 {due_at}；"
        f"依据锚定任务 {anchor_ref['id']} v{anchor_ref['version']} 的受助订正证据；"
        f"候选题 {item_ref['id']} v{item_ref['version']}（题族 {candidate['family_id']}）。"
    )
    if note.strip():
        plan += f"安排备注：{note.strip()}"
    created = {
        "schema_version": 1, "event_id": "ev_retest_" + uuid4().hex,
        "student_id": student_id, "assignment_ref": new_ref, "at": now,
        "actor": {"kind": "human", "id": coach_id}, "event_type": "task_created",
        "payload": {
            "mode": "engineering_simulation",
            "objective_ref": anchor_definition["objective_ref"],
            "diagnostic_ref": anchor_definition["diagnostic_ref"],
            "source_digest": hashlib.sha256(ledger_core.canonical(basis).encode("utf-8")).hexdigest(),
            "self_study_action": "独立复测：到期后不看提示独立完成，并写明算理。",
            "plan": plan,
            "help_method": "无提示：复测任务禁用提示入口；独立完成后由教练按评分要点判定。",
            "completion_condition": "独立答对且教练确认算理后结项；未达标或缺席则回流补练/补诊断并约下次检查。",
            "learning_content_refs": [item_ref],
        },
    }
    ledger_core.apply(tasks, created)
    db.execute("INSERT INTO events(event_id, payload) VALUES (?, ?)",
               (created["event_id"], ledger_core.canonical(created)))
    issued = {
        "schema_version": 1, "event_id": "ev_retest_" + uuid4().hex,
        "student_id": student_id, "assignment_ref": new_ref, "at": now,
        "actor": {"kind": "human", "id": coach_id}, "event_type": "state_changed",
        "payload": {
            "from_status": "draft", "to_status": "issued",
            "reason": "coach arranged delayed retest",
            "approved_task_digest": tasks[ledger_core.task_key(student_id, new_ref)]["task_digest"],
        },
    }
    ledger_core.apply(tasks, issued)
    db.execute("INSERT INTO events(event_id, payload) VALUES (?, ?)",
               (issued["event_id"], ledger_core.canonical(issued)))
    retest_id = "rt_today_" + uuid4().hex
    ensure_retests(db)
    db.execute(
        f"INSERT INTO {RETESTS_TABLE} (retest_id, student_id, anchor_ref, objective_ref, "
        "assignment_ref, item_ref, family_id, stem, scoring, package_root, "
        "package_manifest_sha256, engineering_fixture, due_at, note, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (retest_id, student_id, ledger_core.canonical(anchor_ref),
         ledger_core.canonical(anchor_definition["objective_ref"]),
         ledger_core.canonical(new_ref), ledger_core.canonical(item_ref),
         candidate["family_id"], candidate_row["stem"],
         ledger_core.canonical(scoring), entry["package_root"],
         entry["package_manifest_sha256"], 1, due_at, note.strip(), coach_id, now),
    )
    row = db.execute(
        f"SELECT {', '.join(_RETEST_COLUMNS)} FROM {RETESTS_TABLE} WHERE retest_id=?",
        (retest_id,),
    ).fetchone()
    return {
        "retest": _retest_view(dict(zip(_RETEST_COLUMNS, row, strict=True))),
        "task_digest": tasks[ledger_core.task_key(student_id, new_ref)]["task_digest"],
    }


def record_retest_outcome(
    db, tasks: dict, student_id: str, coach_id: str, retest_id: str, decision: str,
    assisted: bool, assistance_note: str, reasoning_confirmed: bool, reasoning_note: str,
    next_check_at: str | None,
) -> dict:
    """教练判定复测结果（写事务内调用）。幂等=同内容重复提交；判定后不可改判。

    close 仅当：有 delayed 作答、最近一次答对、无受助、算理已按评分要点确认
    ——仅数值对不自动结项。缺席须无 delayed 作答；回流（remediate/diagnose/absent）
    均须约定下次检查时间。原证据（台账事件/作答行）append-only，永不改写。
    """
    if decision not in RETEST_DECISIONS:
        raise RetestBlocked(422, "invalid_decision", "判定值须为 close/remediate/diagnose/absent。")
    row = db.execute(
        f"SELECT {', '.join(_RETEST_COLUMNS)} FROM {RETESTS_TABLE} WHERE retest_id=? AND student_id=?",
        (retest_id, student_id),
    ).fetchone() if _retest_present(db) else None
    if row is None:
        raise RetestBlocked(404, "retest_not_found", "复测记录不存在或不属于该学生。")
    view = _retest_view(dict(zip(_RETEST_COLUMNS, row, strict=True)))
    assistance_note = (assistance_note or "").strip()
    reasoning_note = (reasoning_note or "").strip()
    if view["decided"]:
        same = (
            decision, int(assisted), assistance_note or None,
            int(reasoning_confirmed), reasoning_note or None,
            (next_check_at or "").strip() or None,
        ) == (
            row[_RETEST_COLUMNS.index("decision")], row[_RETEST_COLUMNS.index("assisted")],
            row[_RETEST_COLUMNS.index("assistance_note")], row[_RETEST_COLUMNS.index("reasoning_confirmed")],
            row[_RETEST_COLUMNS.index("reasoning_note")], row[_RETEST_COLUMNS.index("next_check_at")],
        )
        if same:
            return {"retest": view, "duplicate": True}
        raise RetestBlocked(409, "retest_already_decided", f"该复测已判定（{view['decision']}），不能重复判定。")
    task = tasks.get(ledger_core.task_key(student_id, view["assignment_ref"]))
    if task is None:
        raise RetestBlocked(503, "ledger_inconsistent", "复测任务在台账中缺失。")
    delayed = sorted(
        (attempt for attempt in task.get("attempts", {}).values()
         if attempt["original"]["phase"] == "delayed"),
        key=lambda attempt: (ledger_core.timestamp(attempt["original"]["ended_at"]), attempt["original"]["attempt_id"]),
    )
    if assisted and not assistance_note:
        raise RetestBlocked(422, "assistance_note_required", "受助判定须记录可辨认的实际帮助。")
    if decision == "close":
        if assisted or task.get("interventions"):
            raise RetestBlocked(409, "assisted_not_independent", "受助作答不能作为独立达标。")
        if not delayed:
            raise RetestBlocked(409, "retest_attempt_missing", "无复测作答（缺席），不能结项。")
        if delayed[-1]["effective_result"] != "correct":
            raise RetestBlocked(409, "retest_attempt_incorrect", "最近一次复测作答未答对，不能结项。")
        if not reasoning_confirmed:
            raise RetestBlocked(409, "reasoning_unconfirmed", "仅算对数值不自动结项：须按评分要点确认算理。")
    else:
        if decision == "absent" and delayed:
            raise RetestBlocked(409, "retest_attempt_present", "已有复测作答，不能记为缺席。")
        if not (next_check_at or "").strip():
            raise RetestBlocked(422, "next_check_required", "回流判定须约定下次检查时间。")
    if (next_check_at or "").strip():
        try:
            next_moment = ledger_core.timestamp(next_check_at)
        except ledger_core.LedgerError:
            raise RetestBlocked(422, "invalid_next_check", "下次检查时间须为带时区的 ISO 时间。") from None
        if next_moment <= datetime.now(timezone.utc):
            raise RetestBlocked(422, "next_check_in_past", "下次检查时间必须晚于当前时间。")
    now = datetime.now(timezone.utc).isoformat()
    updated = db.execute(
        f"UPDATE {RETESTS_TABLE} SET decision=?, assisted=?, assistance_note=?, "
        "reasoning_confirmed=?, reasoning_note=?, next_check_at=?, decided_by=?, decided_at=? "
        "WHERE retest_id=? AND decision IS NULL",
        (decision, int(assisted), assistance_note or None,
         int(reasoning_confirmed), reasoning_note or None,
         (next_check_at or "").strip() or None, coach_id, now, retest_id),
    )
    if updated.rowcount != 1:
        raise RetestBlocked(409, "retest_already_decided", "该复测已被判定。")
    row = db.execute(
        f"SELECT {', '.join(_RETEST_COLUMNS)} FROM {RETESTS_TABLE} WHERE retest_id=?",
        (retest_id,),
    ).fetchone()
    return {"retest": _retest_view(dict(zip(_RETEST_COLUMNS, row, strict=True))), "duplicate": False}


def objective_retest_state(db, student_id: str, objective_ref: dict) -> dict:
    """目标的独立掌握状态（按真实时间序反映最近一轮，保留历史；旧 close 不掩盖新一轮）。"""
    empty = {
        "independent_mastery_pending": True,
        "active_retest": None,
        "closed_retest": None,
        "latest_retest": None,
    }
    if not _retest_present(db):
        return empty
    rows = db.execute(
        f"SELECT retest_id, due_at, created_at, decision, decided_at, next_check_at FROM {RETESTS_TABLE} "
        "WHERE student_id=? AND objective_ref=?",
        (student_id, ledger_core.canonical(objective_ref)),
    ).fetchall()
    if not rows:
        return empty
    records = [
        {
            "retest_id": row[0],
            "due_at": row[1],
            "created_at": row[2],
            "decision": row[3],
            "decided": row[3] is not None,
            "decided_at": row[4],
            "next_check_at": row[5],
        }
        for row in rows
    ]
    active_rows = [item for item in records if not item["decided"]]
    active = (
        max(active_rows, key=lambda item: (ledger_core.timestamp(item["created_at"]), item["retest_id"]))
        if active_rows else None
    )
    ordered = sorted(
        records,
        key=lambda item: (
            ledger_core.timestamp(item["decided_at"] or item["created_at"]),
            ledger_core.timestamp(item["created_at"]),
            item["retest_id"],
        ),
    )
    latest = ordered[-1]
    is_closed = active is None and latest["decision"] == "close"
    return {
        "independent_mastery_pending": not is_closed,
        "active_retest": {"retest_id": active["retest_id"], "due_at": active["due_at"]} if active else None,
        "closed_retest": (
            {
                "retest_id": latest["retest_id"],
                "decided_at": latest["decided_at"],
                "next_check_at": latest["next_check_at"],
            }
            if is_closed else None
        ),
        "latest_retest": {
            "retest_id": latest["retest_id"],
            "decision": latest["decision"],
            "decided": latest["decided"],
            "due_at": latest["due_at"],
            "decided_at": latest["decided_at"],
            "next_check_at": latest["next_check_at"],
        },
    }


def objective_next_step(retest_state: dict) -> str:
    """基于目标复测状态的下一步说明（/coach/evidence 与学生回看共享语义）。"""
    if not retest_state["independent_mastery_pending"]:
        return "已按延迟独立复测达标结项；按下次检查时间跟踪保持。"
    active = retest_state.get("active_retest")
    if active is not None:
        return f"复测在途（{active['retest_id']}，到期 {active['due_at']}），到期后独立作答再判定。"
    latest = retest_state.get("latest_retest")
    if latest is not None and latest.get("decided"):
        labels = {"remediate": "需补练", "diagnose": "需补诊断", "absent": "缺席"}
        label = labels.get(latest.get("decision") or "", latest.get("decision") or "已判定")
        next_at = latest.get("next_check_at")
        suffix = f"，下次检查 {next_at}" if next_at else ""
        return f"最近一次复测判定为{label}（{latest['retest_id']}{suffix}），请按回流安排跟进。"
    return "核对算理与自检，再安排独立复测。"


def retest_evidence(db, tasks: dict, view: dict) -> dict:
    """教练回看单次复测：候选题快照（题面+评分要点）、作答史、提示（复测应为空）、判定。"""
    task = tasks.get(ledger_core.task_key(view["student_id"], view["assignment_ref"]))
    attempts = project_attempts(db, task) if task else []
    hints = project_hints(task) if task else []
    return {
        **view,
        "status": task["status"] if task else None,
        "attempts": attempts,
        "hints": hints,
        "delayed_attempt_count": sum(1 for attempt in attempts if attempt["phase"] == "delayed"),
    }


def retest_coach_view(view: dict) -> dict:
    """教练侧复测投影：去掉包根路径等内部字段（manifest SHA 与题族保留供核对）。"""
    return {key: value for key, value in view.items() if key != "package_root"}


def coach_retest_list(db, tasks: dict, student_id: str) -> list[dict]:
    """教练复测列表（只读）：旧库无表 → 空列表；每行附作答史/评分要点/判定。

    排序用 ledger 时间戳：created_at 历史上可能带/不带时区混写，字符串序不可靠；
    平手按 retest_id 保持稳定。
    """
    if not _retest_present(db):
        return []
    rows = sorted(
        _retest_rows(db, student_id),
        key=lambda row: (ledger_core.timestamp(row["created_at"]), row["retest_id"]),
    )
    return [retest_coach_view(retest_evidence(db, tasks, _retest_view(row))) for row in rows]
