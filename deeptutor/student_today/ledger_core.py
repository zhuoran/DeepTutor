"""Vendored read-only from ai-edu study_ledger.py
Source SHA256: 3d438c706367663fb4d9ac746e58011be5ed4e8f45a0006d1bd80e5158b31cb8
Sync: 原逻辑保留；唯一存储适配为只读BEGIN覆盖schema及重放。同步时保留此补丁。"""
"""隔离工程学习台账；只记本地模拟事件，不发卡、不认定独立通过。"""
import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3


APPLICATION_ID = 0x41494544
SCHEMA_VERSION = 1
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
RESULTS = ("correct", "incorrect", "skipped", "timeout", "unreadable")


class LedgerError(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise LedgerError(code)


def text(value):
    return isinstance(value, str) and 0 < len(value.strip()) <= 4096


def identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def reference(value):
    return (isinstance(value, dict) and set(value) == {"id", "version"}
            and identifier(value["id"]) and type(value["version"]) is int and value["version"] > 0)


def timestamp(value):
    try:
        require(isinstance(value, str), "invalid_timestamp")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(parsed.tzinfo is not None, "invalid_timestamp")
        return parsed
    except (TypeError, ValueError):
        raise LedgerError("invalid_timestamp") from None


def canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise LedgerError("invalid_json") from None


def load_json(value):
    def unique(pairs):
        result = {}
        for key, item in pairs:
            require(key not in result, "duplicate_json_key")
            result[key] = item
        return result
    try:
        return json.loads(value, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise LedgerError("invalid_json") from None


def validate(event):
    fields = {"schema_version", "event_id", "student_id", "assignment_ref", "at", "actor", "event_type", "payload"}
    require(isinstance(event, dict) and set(event) == fields, "invalid_event")
    require(type(event["schema_version"]) is int and event["schema_version"] == 1, "invalid_schema")
    require(identifier(event["event_id"]) and identifier(event["student_id"]) and reference(event["assignment_ref"]), "invalid_identity")
    timestamp(event["at"])
    actor = event["actor"]
    require(isinstance(actor, dict) and set(actor) == {"kind", "id"} and identifier(actor["id"])
            and actor["kind"] in ("human", "student", "ai", "system"), "invalid_actor")
    if actor["kind"] == "student":
        require(actor["id"] == event["student_id"], "cross_student_actor")
    kind, payload = event["event_type"], event["payload"]
    require(isinstance(payload, dict), "invalid_payload")
    if kind == "task_created":
        needed = {"mode", "objective_ref", "diagnostic_ref", "source_digest", "self_study_action", "plan", "help_method", "completion_condition", "learning_content_refs"}
        require(set(payload) == needed and payload["mode"] == "engineering_simulation", "simulation_only")
        require(actor["kind"] in ("human", "ai"), "creation_actor")
        require(reference(payload["objective_ref"]) and reference(payload["diagnostic_ref"]), "invalid_reference")
        require(isinstance(payload["source_digest"], str) and re.fullmatch(r"[0-9a-f]{64}", payload["source_digest"]), "invalid_digest")
        require(all(text(payload[k]) for k in ("self_study_action", "plan", "help_method", "completion_condition")), "invalid_text")
        refs = payload["learning_content_refs"]
        require(isinstance(refs, list) and bool(refs) and all(reference(r) for r in refs), "invalid_reference")
    elif kind == "state_changed":
        require({"from_status", "to_status", "reason"} <= set(payload) <= {"from_status", "to_status", "reason", "approved_task_digest"}, "invalid_state_payload")
        require(text(payload["from_status"]) and text(payload["to_status"]) and text(payload["reason"]), "invalid_state_payload")
        require(actor["kind"] in ("human", "student"), "state_actor")
    elif kind in ("attempt_recorded", "intervention_recorded"):
        common = {"started_at", "ended_at"}
        if kind == "attempt_recorded":
            require(set(payload) == common | {"attempt_id", "item_ref", "phase", "result", "response_ref"}, "invalid_attempt")
            require(identifier(payload["attempt_id"]) and reference(payload["item_ref"]), "invalid_reference")
            require(payload["phase"] in ("learning", "immediate", "delayed") and payload["result"] in RESULTS and text(payload["response_ref"]), "invalid_attempt")
        else:
            require(set(payload) == common | {"intervention_id", "attempt_id", "kind", "trigger", "content_ref", "next_action"}, "invalid_intervention")
            require(identifier(payload["intervention_id"]) and (payload["attempt_id"] is None or identifier(payload["attempt_id"])), "invalid_reference")
            require(payload["kind"] in ("interface", "strategy", "subject") and all(text(payload[k]) for k in ("trigger", "content_ref", "next_action")), "invalid_intervention")
        require(timestamp(payload["started_at"]) <= timestamp(payload["ended_at"]) <= timestamp(event["at"]), "invalid_time_range")
    elif kind == "coach_answer_recorded":
        require(set(payload) == {"answer_ref", "answer_sha256", "objective_ref"}, "invalid_coach_answer")
        require(identifier(payload["answer_ref"]) and reference(payload["objective_ref"]), "invalid_reference")
        require(re.fullmatch(r"[0-9a-f]{64}", str(payload["answer_sha256"])), "invalid_digest")
        require(actor["kind"] == "human", "coach_answer_actor")
    elif kind == "attempt_corrected":
        require(set(payload) == {"attempt_id", "result", "reason", "supersedes_event_id"}, "invalid_correction")
        require(actor["kind"] == "human" and identifier(payload["attempt_id"]) and payload["result"] in RESULTS and text(payload["reason"]), "invalid_correction")
        require(payload["supersedes_event_id"] is None or identifier(payload["supersedes_event_id"]), "invalid_reference")
    else:
        raise LedgerError("unknown_event_type")


def task_key(student, ref):
    return student, ref["id"], ref["version"]


def apply(tasks, event):
    validate(event)
    student, ref, payload = event["student_id"], event["assignment_ref"], event["payload"]
    key = task_key(student, ref)
    if event["event_type"] == "task_created":
        versions = [k[2] for k in tasks if k[1] == ref["id"]]
        require(all(k[0] == student for k in tasks if k[1] == ref["id"]), "task_owner_conflict")
        require(ref["version"] == max(versions, default=0) + 1, "task_version_conflict")
        digest = hashlib.sha256(canonical({"student_id": student, "assignment_ref": ref, "definition": payload}).encode()).hexdigest()
        tasks[key] = {"student_id": student, "assignment_ref": ref, "definition": payload, "task_digest": digest,
                      "status": "draft", "paused_from": None, "active_intervals": [], "attempts": {}, "interventions": {}, "events": [],
                      "needs_coach_review": False, "release_ready": False}
    require(key in tasks, "task_not_found")
    task = tasks[key]
    if task["events"]:
        require(timestamp(event["at"]) >= timestamp(task["events"][-1]["at"]), "event_time_reversed")
    kind = event["event_type"]
    if kind == "state_changed":
        before, after = payload["from_status"], payload["to_status"]
        require(after not in ("passed_pending_review", "completed"), "dependency_not_ready")
        require(before == task["status"], "stale_state")
        if after == "paused":
            require(before != "paused", "invalid_transition")
            task["paused_from"] = before
        elif before == "paused":
            require(after == task["paused_from"], "invalid_resume")
            task["paused_from"] = None
        else:
            allowed = {"draft": ("issued",), "issued": ("in_progress",), "in_progress": ("awaiting_check",), "awaiting_check": ("needs_support",), "needs_support": ("in_progress",)}
            require(after in allowed.get(before, ()), "invalid_transition")
        if before == "draft" and after == "issued":
            require(event["actor"]["kind"] == "human" and payload.get("approved_task_digest") == task["task_digest"], "approval_required")
        if before == "awaiting_check" and after == "needs_support":
            require(event["actor"]["kind"] == "human", "coach_required")
        active = ("in_progress", "awaiting_check", "needs_support")
        if before not in active and after in active:
            task["active_intervals"].append({"start": event["at"], "end": None})
        elif before in active and after not in active:
            task["active_intervals"][-1]["end"] = event["at"]
        task["status"] = after
    elif kind in ("attempt_recorded", "intervention_recorded"):
        require(task["status"] in ("in_progress", "awaiting_check", "needs_support"), "task_not_active")
        require(any(timestamp(interval["start"]) <= timestamp(payload["started_at"])
                    and (interval["end"] is None or timestamp(payload["ended_at"]) <= timestamp(interval["end"]))
                    for interval in task["active_intervals"]), "observation_outside_active_interval")
        if kind == "attempt_recorded":
            aid = payload["attempt_id"]
            require(aid not in task["attempts"], "duplicate_attempt")
            task["attempts"][aid] = {"original": payload, "effective_result": payload["result"], "corrections": []}
        else:
            iid, aid = payload["intervention_id"], payload["attempt_id"]
            require(iid not in task["interventions"], "duplicate_intervention")
            require(aid is None or aid in task["attempts"], "unknown_attempt")
            task["interventions"][iid] = payload
    elif kind == "coach_answer_recorded":
        require(task["status"] == "draft", "task_not_draft")
        require("coach_answer" not in task, "duplicate_coach_answer")
        require(payload["objective_ref"] == task["definition"]["objective_ref"], "objective_mismatch")
        task["coach_answer"] = payload
    elif kind == "attempt_corrected":
        require(payload["attempt_id"] in task["attempts"], "unknown_attempt")
        attempt = task["attempts"][payload["attempt_id"]]
        previous = attempt["corrections"][-1]["event_id"] if attempt["corrections"] else None
        require(payload["supersedes_event_id"] == previous, "correction_chain")
        attempt["corrections"].append({"event_id": event["event_id"], "result": payload["result"], "reason": payload["reason"], "at": event["at"]})
        attempt["effective_result"] = payload["result"]
        task["needs_coach_review"] = True
    task["events"].append(event)


@contextmanager
def connection(path, write=False):
    path = Path(path).absolute()
    db = None
    try:
        if write:
            fresh = not path.exists()
            path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(str(path), timeout=10, isolation_level=None)
            db.execute("BEGIN IMMEDIATE")
        else:
            fresh = False
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            db.execute("BEGIN")
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if write and fresh and not app_id and not version and not tables:
            db.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL)")
            db.execute("PRAGMA application_id=" + str(APPLICATION_ID))
            db.execute("PRAGMA user_version=1")
        else:
            require(app_id == APPLICATION_ID and version == SCHEMA_VERSION, "unknown_database")
        columns = [(r[1], r[2].upper(), r[3], r[5]) for r in db.execute("PRAGMA table_info(events)")]
        require(columns == [("seq", "INTEGER", 0, 1), ("event_id", "TEXT", 1, 0), ("payload", "TEXT", 1, 0)], "invalid_database_schema")
        indexes = db.execute("PRAGMA index_list(events)").fetchall()
        require(any(row[2] and not row[4] and db.execute("SELECT name FROM pragma_index_info(?)", (row[1],)).fetchall() == [("event_id",)] for row in indexes), "invalid_database_schema")
        yield db
        if write:
            db.commit()
    except (sqlite3.Error, OSError):
        raise LedgerError("storage_error") from None
    finally:
        if db is not None:
            db.close()


def replay(db):
    # shortcut: 单库每次重放全部事件；记录量导致查询变慢时再加持久投影。
    tasks, identities = {}, {}
    for seq, eid, raw in db.execute("SELECT seq,event_id,payload FROM events ORDER BY seq"):
        event = load_json(raw)
        require(isinstance(event, dict) and event.get("event_id") == eid and eid not in identities, "corrupt_history")
        apply(tasks, event)
        identities[eid] = (seq, canonical(event))
    return tasks, identities


def append_event(db_path, event):
    raw = canonical(event)
    event = load_json(raw)
    validate(event)
    path = Path(db_path)
    if not path.exists():
        require(event["event_type"] == "task_created" and event["assignment_ref"]["version"] == 1, "task_not_found")
    with connection(path, write=True) as db:
        tasks, identities = replay(db)
        prior = identities.get(event["event_id"])
        if prior:
            require(prior[1] == raw, "event_id_conflict")
            return {"seq": prior[0], "duplicate": True, "release_ready": False}
        apply(tasks, event)
        cursor = db.execute("INSERT INTO events(event_id,payload) VALUES (?,?)", (event["event_id"], raw))
        return {"seq": cursor.lastrowid, "duplicate": False, "release_ready": False}


def read_tasks(db_path):
    if not Path(db_path).exists():
        return {}
    with connection(db_path) as db:
        tasks, _ = replay(db)
        return tasks


def get_task(db_path, student_id, assignment_ref, view="coach"):
    require(identifier(student_id) and reference(assignment_ref), "invalid_identity")
    require(view in ("coach", "student"), "invalid_view")
    task = read_tasks(db_path).get(task_key(student_id, assignment_ref))
    require(task is not None, "task_not_found")
    if view == "student":
        return {"student_id": student_id, "assignment_ref": assignment_ref, "objective_ref": task["definition"]["objective_ref"], "status": task["status"], "attempt_count": len(task["attempts"]), "intervention_count": len(task["interventions"]), "release_ready": False}
    return task


def list_tasks(db_path, student_id):
    require(identifier(student_id), "invalid_identity")
    return [{"student_id": student_id, "assignment_ref": t["assignment_ref"], "status": t["status"], "needs_coach_review": t["needs_coach_review"], "release_ready": False}
            for key, t in sorted(read_tasks(db_path).items()) if key[0] == student_id]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("append")
    add.add_argument("event", type=Path)
    show = commands.add_parser("show")
    show.add_argument("--student", required=True)
    show.add_argument("--task", required=True)
    show.add_argument("--version", type=int, required=True)
    show.add_argument("--view", choices=("coach", "student"), default="coach")
    listing = commands.add_parser("list")
    listing.add_argument("--student", required=True)
    args = parser.parse_args()
    try:
        if args.command == "append":
            result = append_event(args.db, load_json(args.event.read_text(encoding="utf-8-sig")))
        elif args.command == "show":
            result = get_task(args.db, args.student, {"id": args.task, "version": args.version}, args.view)
        else:
            result = list_tasks(args.db, args.student)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (LedgerError, OSError, UnicodeError):
        import sys
        error = sys.exc_info()[1]
        print(json.dumps({"status": "error", "code": str(error) if isinstance(error, LedgerError) else "input_error", "release_ready": False}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
