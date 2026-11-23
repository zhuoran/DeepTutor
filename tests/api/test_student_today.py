"""Z08B RED→GREEN：P0a 学生今日任务只读入口的行为测试。

身份：真实认证依赖 + 临时签发 token；绑定/台账/注册表/备审包全部用临时目录或真实只读包。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from deeptutor.api.routers import student_today as router_mod
from deeptutor.student_today import ledger_core


PKG_SAMPLE = Path(__file__).parents[1] / 'fixtures' / 'student_today_unapproved'

NO_STORE_HEADERS = {
    "cache-control": "no-store, private",
    "pragma": "no-cache",
}


def _task_created(student: str, ref_id: str, content_refs: list[dict]):
    return {
        "schema_version": 1,
        "event_id": "ev_" + ref_id + "_create",
        "student_id": student,
        "assignment_ref": {"id": ref_id, "version": 1},
        "at": "2026-11-21T10:00:00+00:00",
        "actor": {"kind": "human", "id": "coach_1"},
        "event_type": "task_created",
        "payload": {
            "mode": "engineering_simulation",
            "objective_ref": {"id": "obj_demo", "version": 1},
            "diagnostic_ref": {"id": "diag_demo", "version": 1},
            "source_digest": "a" * 64,
            "self_study_action": "对照例题完成练习",
            "plan": "先学后练",
            "help_method": "先自查再求助",
            "completion_condition": "独立通过复测",
            "learning_content_refs": content_refs,
        },
    }


def _state(student, ref_id, from_status, to_status, digest=None, n=2):
    payload = {"from_status": from_status, "to_status": to_status, "reason": "z08b-test"}
    if digest is not None:
        payload["approved_task_digest"] = digest
    return {
        "schema_version": 1,
        "event_id": f"ev_{ref_id}_s{n}",
        "student_id": student,
        "assignment_ref": {"id": ref_id, "version": 1},
        "at": f"2026-11-21T10:0{n}:00+00:00",
        "actor": {"kind": "human", "id": "coach_1"},
        "event_type": "state_changed",
        "payload": payload,
    }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时环境：台账库 + 绑定 + 注册表，全部走环境变量。"""
    cfg = {
        "db": tmp_path / "ledger.sqlite3",
        "binding": tmp_path / "binding.json",
        "registry": tmp_path / "registry.json",
    }
    monkeypatch.setenv("STUDENT_TODAY_LEDGER_DB", str(cfg["db"]))
    monkeypatch.setenv("STUDENT_TODAY_BINDING_CONFIG", str(cfg["binding"]))
    monkeypatch.setenv("STUDENT_TODAY_REGISTRY", str(cfg["registry"]))
    return cfg


def write_binding(cfg, pairs):
    cfg["binding"].write_text(
        json.dumps(
            {"schema_version": 1, "bindings": [{"user_id": u, "student_id": s} for u, s in pairs]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def seed_ledger(db: Path, student: str, ref_ids: list[str], issue: bool = True, objective=None):
    for ref in ref_ids:
        created = _task_created(student, ref, [{"id": "pep_g5u_p8_ex2", "version": 1}])
        if objective is not None: created["payload"]["objective_ref"] = objective
        ledger_core.append_event(str(db), created)
        if issue:
            tasks = ledger_core.read_tasks(str(db))
            digest = tasks[(student, ref, 1)]["task_digest"]
            ledger_core.append_event(str(db), _state(student, ref, "draft", "issued", digest=digest))


@pytest.fixture()
def app():
    application = FastAPI()
    application.include_router(router_mod.router, prefix="/api")
    return application


@pytest.fixture()
def auth_on(monkeypatch):
    """真实认证链：启用 AUTH_ENABLED + 测试密钥，返回签发 token 的工厂。"""
    from deeptutor.api.routers import auth as auth_router
    from deeptutor.services import auth as sa

    monkeypatch.setattr(auth_router, "AUTH_ENABLED", True)
    monkeypatch.setattr(sa, "AUTH_ENABLED", True)
    monkeypatch.setattr(sa, "AUTH_SECRET", "z08b-test-secret")
    def issue(username: str, user_id: str) -> str:
        return sa.create_token(username=username, role="user", user_id=user_id)
    return issue


def _client(app) -> TestClient:
    return TestClient(app)


# ---------- 认证 ----------

def test_no_token_401_with_no_store(env, app, auth_on):
    write_binding(env, [])
    r = _client(app).get("/api/student-today/tasks")
    assert r.status_code == 401
    assert r.headers["cache-control"] == "no-store, private"
    assert "authorization" in r.headers.get("vary", "").lower()


def test_invalid_token_401(env, app, auth_on):
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer bad.token"})
    assert r.status_code == 401


def test_auth_disabled_local_admin_403(env, app, monkeypatch):
    from deeptutor.api.routers import auth as auth_router
    monkeypatch.setattr(auth_router, "AUTH_ENABLED", False)
    write_binding(env, [])
    r = _client(app).get("/api/student-today/tasks")
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "auth_disabled"


# ---------- 绑定与隔离 ----------

def test_unbound_returns_unbound_state(env, app, auth_on):
    write_binding(env, [("u_teacher", "stu_T")])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "unbound"
    assert body["tasks"] == []


def test_ab_isolation_real_tokens(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A"), ("u_b", "stu_B")])
    seed_ledger(env["db"], "stu_A", ["asg_a1", "asg_a2"])
    seed_ledger(env["db"], "stu_B", ["asg_b1"])
    c = _client(app)
    ra = c.get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    rb = c.get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("b", "u_b")})
    assert ra.status_code == rb.status_code == 200
    a_refs = {t["assignment_ref"]["id"] for t in ra.json()["tasks"]}
    b_refs = {t["assignment_ref"]["id"] for t in rb.json()["tasks"]}
    assert a_refs == {"asg_a1", "asg_a2"} and b_refs == {"asg_b1"}
    raw_a = json.dumps(ra.json(), ensure_ascii=False)
    assert "stu_B" not in raw_a and "asg_b1" not in raw_a and "u_b" not in raw_a


def test_request_identity_params_rejected(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_B", ["asg_b1"])
    c = _client(app)
    for params in ({"student_id": "stu_B"}, {"account_id": "u_b"}, {"user_id": "u_b"}):
        r = c.get("/api/student-today/tasks", params=params, headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
        refs = {t["assignment_ref"]["id"] for t in r.json().get("tasks", [])}
        assert refs == set(), "身份参数不得改变可见数据"


@pytest.mark.parametrize(
    "raw",
    [
        '{"schema_version":1,"bindings":[{"user_id":"u1","student_id":"s1"},{"user_id":"u1","student_id":"s2"}]}',
        '{"schema_version":1,"bindings":[{"user_id":"u1","student_id":"s1"},{"user_id":"u2","student_id":"s1"}]}',
        '{"schema_version":1,"bindings":[{"user_id":"u1","student_id":"s1","extra":1}]}',
        '{"schema_version":1,"bindings":[{"user_id":"u1","student_id":""}]}',
        '{"schema_version":1,"bindings":[{"user_id":"u1","student_id":"s1"},{"user_id":"u1","student_id":"s1"}]}',
    ],
)
def test_binding_duplicates_fail_closed_503(env, app, auth_on, raw):
    env["binding"].write_text(raw, encoding="utf-8")
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "binding_config_error"


def test_binding_duplicate_json_key_503(env, app, auth_on):
    env["binding"].write_text(
        '{"schema_version":1,"schema_version":1,"bindings":[]}', encoding="utf-8"
    )
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 503


def test_binding_missing_file_503(env, app, auth_on):
    write_binding(env, [])
    env["binding"].unlink()
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 503


# ---------- 台账读取 ----------

def test_ledger_missing_db_503(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "ledger_error"


def test_ledger_foreign_db_503_not_rewritten(env, app, auth_on, tmp_path):
    write_binding(env, [("u_a", "stu_A")])
    env["db"].parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(env["db"]))
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    before = hashlib.sha256(env["db"].read_bytes()).hexdigest()
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 503
    assert hashlib.sha256(env["db"].read_bytes()).hexdigest() == before


def test_ledger_readonly_no_sidecars(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_a1"])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 200
    assert not list(env["db"].parent.glob("ledger.sqlite3-*")), "不得产生 journal/wal 副作用"


def test_bad_event_in_db_503(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_seed"])
    con = sqlite3.connect(str(env["db"]))
    con.execute("INSERT INTO events(event_id,payload) VALUES(?,?)", ("ev_bad", json.dumps({"no": "schema"})))
    con.commit()
    con.close()
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "ledger_error"


# ---------- 任务语义 ----------

def test_draft_invisible_issued_visible(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_issued"], issue=True)
    ledger_core.append_event(str(env["db"]), _task_created("stu_A", "asg_draft", [{"id": "x", "version": 1}]))
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    refs = {t["assignment_ref"]["id"]: t for t in r.json()["tasks"]}
    assert "asg_draft" not in refs
    assert "asg_issued" in refs
    assert refs["asg_issued"]["status"] == "issued"


def test_paused_visible_but_not_startable(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_p"])
    tasks = ledger_core.read_tasks(str(env["db"]))
    d = tasks[("stu_A", "asg_p", 1)]["task_digest"]
    ledger_core.append_event(str(env["db"], ), ) if False else None
    ledger_core.append_event(str(env["db"]), _state("stu_A", "asg_p", "issued", "in_progress", n=3))
    ledger_core.append_event(str(env["db"]), _state("stu_A", "asg_p", "in_progress", "paused", n=4))
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    task = {t["assignment_ref"]["id"]: t for t in r.json()["tasks"]}["asg_p"]
    assert task["status"] == "paused" and task["paused"] is True


def test_output_whitelist_and_release_ready_false(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_w"])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    body = r.json()
    task_keys = set(body["tasks"][0])
    assert task_keys == {
        "assignment_ref", "status", "paused", "attempt_count",
        "intervention_count", "content_state", "content_state_code", "release_ready",
    }
    assert all(t["release_ready"] is False for t in body["tasks"])
    raw = json.dumps(body, ensure_ascii=False)
    for banned in ("definition", "stem", "answer", "source_digest", "learning_content_refs", "coach", ".csv", str(env["db"])):
        assert banned not in raw, f"输出泄漏: {banned}"
    assert body["student_view"]["engineering_simulation"] is True


# ---------- 内容门 ----------

def _rewrite_csv(path, rows):
    import csv as _csv
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = _csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _write_registry(cfg, entries):
    cfg["registry"].write_text(
        json.dumps({"schema_version": 1, "entries": entries}, ensure_ascii=False), encoding="utf-8"
    )


def _digest_of(db, student, ref):
    return ledger_core.read_tasks(str(db))[(student, ref, 1)]["task_digest"]


def test_bundled_unapproved_sample_blocks(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_real"])
    manifest_sha = hashlib.sha256((PKG_SAMPLE / "manifest.json").read_bytes()).hexdigest()
    _write_registry(env, [{
        "assignment_ref": "asg_real",
        "task_digest": _digest_of(env["db"], "stu_A", "asg_real"),
        "package_root": str(PKG_SAMPLE),
        "package_manifest_sha256": manifest_sha,
    }])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    task = {t["assignment_ref"]["id"]: t for t in r.json()["tasks"]}["asg_real"]
    assert task["content_state"] == "pending_content"
    assert task["release_ready"] is False


def test_manifest_drift_blocks(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_drift"])
    _write_registry(env, [{
        "assignment_ref": "asg_drift",
        "task_digest": _digest_of(env["db"], "stu_A", "asg_drift"),
        "package_root": str(PKG_SAMPLE),
        "package_manifest_sha256": "0" * 64,
    }])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    task = {t["assignment_ref"]["id"]: t for t in r.json()["tasks"]}["asg_drift"]
    assert task["content_state"] == "pending_content"
    assert task["content_state_code"] == "manifest_mismatch"


def test_unregistered_task_pending(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_unreg"])
    _write_registry(env, [])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    task = {t["assignment_ref"]["id"]: t for t in r.json()["tasks"]}["asg_unreg"]
    assert task["content_state"] == "pending_content"
    assert task["content_state_code"] == "not_registered"


def approved_fixture(env, app, auth_on, tmp_path, objective=None):
    """临时工程夹具（虚构审批声明，仅测试）走通 ready 路径；仍是工程模拟，release_ready 恒 False。"""
    import csv
    write_binding(env, [("u_a", "stu_A")])
    if objective is None:
        with (PKG_SAMPLE / "items.csv").open() as f:
            objective = json.loads(next(csv.DictReader(f))["objective_refs"])[0]
    seed_ledger(env["db"], "stu_A", ["asg_fix"], objective=objective)
    pkg = tmp_path / "fixture_pkg"
    shutil.copytree(PKG_SAMPLE, pkg)
    # 工程夹具：补齐批准链（objectives/items 映射核毕 + 人工全过审 + approved 状态事件）
    import csv as _csv

    obj_path = pkg / "objectives.csv"
    rows = list(_csv.DictReader(obj_path.open(newline="", encoding="utf-8")))
    for row in rows:
        row["mapping_status"] = "checked"
    _rewrite_csv(obj_path, rows)
    item_path = pkg / "items.csv"
    rows = list(_csv.DictReader(item_path.open(newline="", encoding="utf-8")))
    item_ref = {"id": rows[0]["id"], "version": int(rows[0]["version"])}
    for row in rows:
        if not row.get("family_id"):
            row["family_id"] = "fam_fixture_1"
    _rewrite_csv(item_path, rows)
    reviews = json.loads((pkg / "reviews.json").read_text(encoding="utf-8"))
    for review in reviews:
        review["actor"] = {"kind": "human", "id": "reviewer_fixture"}
        review["checks"] = {k: "pass" for k in review["checks"]}
    (pkg / "reviews.json").write_text(json.dumps(reviews, ensure_ascii=False), encoding="utf-8")
    status = [{
        "event_id": "sev_fixture_1",
        "subject_ref": item_ref,
        "event_type": "approved",
        "actor": {"kind": "human", "id": "reviewer_fixture"},
        "at": "2026-11-21T18:00:00+08:00",
        "reason": "z08b工程夹具批准（仅测试）",
        "supersedes_event_id": None,
        "evidence_refs": [r["id"] for r in reviews],
        "scope_uses": ["learning"],
    }]
    (pkg / "status_events.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    for name in list(manifest["files"]):
        manifest["files"][name] = hashlib.sha256((pkg / name).read_bytes()).hexdigest()
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    manifest_sha = hashlib.sha256((pkg / "manifest.json").read_bytes()).hexdigest()
    _write_registry(env, [{
        "assignment_ref": "asg_fix",
        "task_digest": _digest_of(env["db"], "stu_A", "asg_fix"),
        "package_root": str(pkg),
        "package_manifest_sha256": manifest_sha,
        "engineering_fixture": True,
    }])
    return pkg


def test_fixture_approved_package_ready_but_release_false(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    task = {t["assignment_ref"]["id"]: t for t in r.json()["tasks"]}["asg_fix"]
    assert task["content_state"] == "ready", json.dumps(task, ensure_ascii=False)
    assert task["release_ready"] is False


def test_mixed_tasks_each_own_content_state(env, app, auth_on, tmp_path):
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_m1", "asg_m2"])
    manifest_sha = hashlib.sha256((PKG_SAMPLE / "manifest.json").read_bytes()).hexdigest()
    _write_registry(env, [{
        "assignment_ref": "asg_m1",
        "task_digest": _digest_of(env["db"], "stu_A", "asg_m1"),
        "package_root": str(PKG_SAMPLE),
        "package_manifest_sha256": manifest_sha,
    }])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    by_ref = {t["assignment_ref"]["id"]: t for t in r.json()["tasks"]}
    assert by_ref["asg_m1"]["content_state"] == "pending_content"
    assert by_ref["asg_m2"]["content_state"] == "pending_content"
    assert by_ref["asg_m2"]["content_state_code"] == "not_registered"


def test_registry_bad_config_503(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_x"])
    env["registry"].write_text('{"schema_version":1,"entries":[{"assignment_ref":"a"}]}', encoding="utf-8")
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "registry_config_error"


# ---------- 缓存头与状态 ----------

def test_success_no_store_and_vary(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_c"])
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store, private"
    assert r.headers["pragma"] == "no-cache"
    assert "authorization" in r.headers.get("vary", "").lower()
    assert "cookie" in r.headers.get("vary", "").lower()


def test_empty_state_when_no_tasks(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    ledger_core.append_event(
        str(env["db"]),
        _task_created("stu_A", "asg_none", [{"id": "x", "version": 1}]),
    )
    r = _client(app).get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r.status_code == 200
    assert r.json()["state"] == "empty"


def test_workspace_header_validated(env, app, auth_on):
    _write_registry(env, [])
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_ws"])
    c = _client(app)
    r = c.get(
        "/api/student-today/tasks",
        headers={"Authorization": "Bearer " + auth_on("a", "u_a"), "x-deeptutor-workspace": "ws_z08b_missing"},
    )
    assert r.status_code == 404
    r2 = c.get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    assert r2.status_code == 200


def test_workspace_switch_same_identity_same_data(env, app, auth_on, monkeypatch):
    _write_registry(env, [])
    """切工作区不改变可见数据：数据只随身份，不随工作区。"""
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_ws2"])
    c = _client(app)
    r1 = c.get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    monkeypatch.setenv("DT_WORKSPACE", "")
    r2 = c.get("/api/student-today/tasks", headers={"Authorization": "Bearer " + auth_on("a", "u_a")})
    a = {t["assignment_ref"]["id"] for t in r1.json()["tasks"]}
    b = {t["assignment_ref"]["id"] for t in r2.json()["tasks"]}
    assert a == b == {"asg_ws2"}
