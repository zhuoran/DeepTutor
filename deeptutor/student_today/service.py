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
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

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
RESPONSE_PREFIX = "resp_today_"
NOTE_FIELDS = ("correction_reason", "self_check")


def project_attempts(db, task: dict) -> list[dict]:
    """从台账任务投影作答史（学生/教练回看共用；只读派生，无第二存储）。

    旧行兼容：responses 缺列时只 SELECT 存在列；response_ref 无 resp_today_
    前缀（旧记录）时 answer=None；行缺失视为台账不自洽（missing_response）。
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
        attempts.append({
            "attempt_id": attempt_id, "answer": answer, "result": original["result"],
            "item_ref": original["item_ref"], "at": original["ended_at"],
            "correction_reason": notes.get("correction_reason"),
            "self_check": notes.get("self_check"),
        })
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


def _learning_approved(item_row: dict, status_events: list[dict]) -> bool:
    try:
        uses = json.loads(item_row.get("uses") or "[]")
    except ValueError:
        return False
    if not isinstance(uses, list) or "learning" not in uses:
        return False
    ref = {"id": item_row["id"], "version": int(item_row["version"])}
    status = _current_status(status_events, ref)
    if not status or status.get("event_type") != "approved":
        return False
    scope_uses = status.get("scope_uses")
    return isinstance(scope_uses, list) and "learning" in scope_uses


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
    entry: dict | None, content_refs: list[dict], objective_ref: dict,
) -> tuple[str, str, tuple[dict, dict] | None]:
    """获取校验通过的服务端快照。题面和判分均使用同一份已校验字节。"""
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
        if not _learning_approved(row, status_events):
            return "pending_content", "content_ref_not_approved", None
        if objective_ref not in ledger_core.load_json(row["objective_refs"]):
            return "pending_content", "objective_ref_mismatch", None
    return "ready", "ok", (items, buffers)


def resolve_content(entry: dict | None, content_refs: list[dict], objective_ref: dict) -> tuple[str, str]:
    """列表只返回内容状态。"""
    state, code, _ = resolve_content_snapshot(entry, content_refs, objective_ref)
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


def project_response(visible: list[dict], registry: dict) -> dict:
    tasks = []
    for item in visible:
        entry = registry.get((item["assignment_ref"]["id"], item["_task_digest"]))
        content_state, code = resolve_content(entry, item["_content_refs"], item["_objective_ref"])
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
        if content_state == "ready" and entry and entry.get("engineering_fixture") is True:
            task["can_answer"] = item["status"] in {"issued", "in_progress", "awaiting_check", "needs_support"}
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
