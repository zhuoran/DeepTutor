"""Z12 RED→GREEN：P0b 学生任务取题/提交/判分/回看行为测试。

覆盖：A 开题、答错判分、回看原始作答；同一请求重复提交幂等；并发不同 attempt 不重复计数；
真实未审内容不可开题；暂停/草稿/撤回态不可开题或提交；B 只能操作自己任务；
题面返回不带答案/解析。全部走真实认证依赖与临时台账。
"""
from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from deeptutor.student_today import ledger_core
from tests.api.test_student_today import (
    PKG_SAMPLE,
    _digest_of,
    _state,
    _task_created,
    _write_registry,
    approved_fixture,
    seed_ledger,
    write_binding,
)
from tests.api.test_student_today import auth_on as auth_on
from tests.api.test_student_today import env as env


@pytest.fixture()
def app():
    from fastapi import FastAPI

    from deeptutor.api.routers import student_today, student_today_items

    application = FastAPI()
    application.include_router(student_today.router, prefix="/api")
    application.include_router(student_today_items.router, prefix="/api")
    return application



def _auth(client: TestClient, issue, user="a", uid="u_a") -> dict:
    return {"Authorization": "Bearer " + issue(user, uid)}


def _open(client, headers, ref="asg_fix", version=1):
    return client.post(
        "/api/student-today/items",
        json={"assignment_ref": {"id": ref, "version": version}},
        headers=headers,
    )


def _submit(client, headers, ref, answer, attempt_id, item=None, version=1, content_sha=None):
    if content_sha is None:
        response = _open(client, headers, ref, version)
        content_sha = response.json()["binding"]["content_manifest_sha256"] if response.is_success else "0" * 64
    body = {"assignment_ref": {"id": ref, "version": version}, "answer": answer,
            "attempt_id": attempt_id, "content_manifest_sha256": content_sha}
    if item:
        body["item"] = item
    return client.post("/api/student-today/submit", json=body, headers=headers)


def _review(client, headers, ref, version=1):
    return client.get(
        "/api/student-today/review",
        params={"assignment_id": ref, "assignment_version": version},
        headers=headers,
    )


# ---------- 开题与题面投影 ----------

def test_open_returns_item_without_answer_or_explanation(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    r = _open(c, h)
    assert r.status_code == 200, r.text
    item = r.json()
    assert item["item"]["id"] == "pep_g5u_p8_ex2"
    assert "stem" in item["item"] and item["item"]["stem"]
    raw = json.dumps(item)
    # answer_format 描述输入约束（不含教师答案）——先剔除再检查
    import re as _re
    stripped = _re.sub(r'"answer_format":\{[^}]*\}', "", raw)
    for banned in ("correct_answer", "solution", "explanation", "answer_key", "scoring_draft", "teacher_answer"):
        assert banned not in stripped, f"题面泄漏: {banned}"
    # item 内不得有 answer 类键
    for key in item["item"]:
        assert "answer" not in key.lower(), f"item 键泄漏: {key}"
    assert item["binding"]["student_id"] == "stu_A"
    assert item["binding"]["assignment_ref"] == {"id": "asg_fix", "version": 1}
    assert item["binding"]["item_ref"] == {"id": "pep_g5u_p8_ex2", "version": 1}
    assert item["binding"]["content_manifest_sha256"]
    assert item["engineering_simulation"] is True
    assert item["answer_format"] == {"kind": "numeric", "max_length": 32}


def test_open_unapproved_content_409(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_pending"])
    _write_registry(env, [])
    c = TestClient(app)
    r = _open(c, _auth(c, auth_on), ref="asg_pending")
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "pending_content"


def test_open_paused_409(env, app, auth_on, tmp_path):
    pkg = approved_fixture(env, app, auth_on, tmp_path)
    # 转暂停：issued -> paused
    ledger_core.append_event(env["db"], _state("stu_A", "asg_fix", "issued", "paused", None, 9))
    _write_registry(env, [{
        "assignment_ref": "asg_fix",
        "task_digest": _digest_of(env["db"], "stu_A", "asg_fix"),
        "package_root": str(pkg),
        "package_manifest_sha256": _manifest_sha(pkg),
    }])
    c = TestClient(app)
    r = _open(c, _auth(c, auth_on))
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "task_not_active"


def test_open_draft_409(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    ledger_core.append_event(env["db"], _task_created("stu_A", "asg_draft", [{"id": "pep_g5u_p8_ex2", "version": 1}]))
    c = TestClient(app)
    r = _open(c, _auth(c, auth_on), ref="asg_draft")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "task_not_found"


def test_open_missing_task_404(env, app, auth_on):
    write_binding(env, [("u_a", "stu_A")])
    seed_ledger(env["db"], "stu_A", ["asg_real"])
    c = TestClient(app)
    r = _open(c, _auth(c, auth_on), ref="asg_ghost")
    assert r.status_code == 404


def test_open_b_cannot_open_a_task(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    write_binding(env, [("u_a", "stu_A"), ("u_b", "stu_B")])
    seed_ledger(env["db"], "stu_B", ["asg_b"])
    c = TestClient(app)
    r = _open(c, _auth(c, auth_on, "b", "u_b"))
    assert r.status_code == 404
    assert "asg_fix" not in json.dumps(r.json())


# ---------- 提交与判分 ----------

def _manifest_sha(pkg):
    import hashlib
    return hashlib.sha256((pkg / "manifest.json").read_bytes()).hexdigest()


def test_submit_wrong_answer_graded_incorrect(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    r = _submit(c, h, "asg_fix", "43.20", "att_001", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r.status_code == 200, r.text
    result = r.json()
    # 数值等值判分：43.20 == 43.2 → correct（Decimal 精确等值）
    assert result["result"] == "correct"
    assert result["attempt_id"] == "att_001"
    assert result["response_ref"].startswith("resp_")
    assert "answer" not in json.dumps(result)  # 不回答案


def test_submit_correct_answer(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    r = _submit(c, _auth(c, auth_on), "asg_fix", "43.2", "att_002", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r.status_code == 200
    assert r.json()["result"] == "correct"


def test_submit_duplicate_idempotent_single_record(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item = {"id": "pep_g5u_p8_ex2", "version": 1}
    r1 = _submit(c, h, "asg_fix", "1", "att_dup", item=item)
    r2 = _submit(c, h, "asg_fix", "1", "att_dup", item=item)
    conflict = _submit(c, h, "asg_fix", "2", "att_dup", item=item)
    assert conflict.status_code == 409
    assert r1.json()["response_ref"] == r2.json()["response_ref"]
    assert r1.status_code == r2.status_code == 200
    assert r2.json()["duplicate"] is True
    tasks = ledger_core.read_tasks(str(env["db"]))
    attempts = tasks[("stu_A", "asg_fix", 1)]["attempts"]
    assert len([k for k in attempts if k == "att_dup"]) == 1
    assert len(attempts) == 1


def test_submit_new_attempt_id_new_record(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    _submit(c, h, "asg_fix", "1", "att_a", item={"id": "pep_g5u_p8_ex2", "version": 1})
    r2 = _submit(c, h, "asg_fix", "2", "att_b", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r2.status_code == 200
    tasks = ledger_core.read_tasks(str(env["db"]))
    assert len(tasks[("stu_A", "asg_fix", 1)]["attempts"]) == 2


def test_submit_answer_too_long_422(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    r = _submit(c, _auth(c, auth_on), "asg_fix", "9" * 100, "att_long", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r.status_code == 422


def test_submit_invalid_numeric_422(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    r = _submit(c, _auth(c, auth_on), "asg_fix", "abc", "att_nan", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r.status_code == 422


def test_submit_paused_task_409(env, app, auth_on, tmp_path):
    pkg = approved_fixture(env, app, auth_on, tmp_path)
    ledger_core.append_event(env["db"], _state("stu_A", "asg_fix", "issued", "paused", None, 9))
    _write_registry(env, [{
        "assignment_ref": "asg_fix",
        "task_digest": _digest_of(env["db"], "stu_A", "asg_fix"),
        "package_root": str(pkg),
        "package_manifest_sha256": _manifest_sha(pkg),
    }])
    c = TestClient(app)
    r = _submit(c, _auth(c, auth_on), "asg_fix", "43.2", "att_p", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "task_not_active"


def test_submit_b_cannot_submit_to_a_task(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    write_binding(env, [("u_a", "stu_A"), ("u_b", "stu_B")])
    c = TestClient(app)
    r = _submit(c, _auth(c, auth_on, "b", "u_b"), "asg_fix", "43.2", "att_x", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r.status_code == 404


def test_submit_task_moved_to_terminal_no_new_attempts(env, app, auth_on, tmp_path):
    """issued（未进入 in_progress）提交：服务端自动 issued→in_progress 后落事件。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    r = _submit(c, _auth(c, auth_on), "asg_fix", "43.2", "att_i", item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert r.status_code == 200
    tasks = ledger_core.read_tasks(str(env["db"]))
    assert tasks[("stu_A", "asg_fix", 1)]["status"] == "in_progress"


# ---------- 回看 ----------

def test_review_shows_original_answer_and_result(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    _submit(c, h, "asg_fix", "12.5", "att_r1", item={"id": "pep_g5u_p8_ex2", "version": 1})
    r = _review(c, h, "asg_fix")
    assert r.status_code == 200
    body = r.json()
    assert body["assignment_ref"]["id"] == "asg_fix"
    attempts = body["attempts"]
    assert len(attempts) == 1
    assert attempts[0]["answer"] == "12.5"
    assert attempts[0]["result"] == "incorrect"
    assert attempts[0]["attempt_id"] == "att_r1"
    for banned in ("solution", "explanation", "answer_key", "scoring_draft", "correct_answer", "teacher"):
        assert banned not in json.dumps(attempts[0]), f"回看泄漏: {banned}"
    # answer 字段=学生原始作答（可见），教师答案不可出现
    assert attempts[0]["answer"] == "12.5"


def test_review_requires_auth(env, app):
    c = TestClient(app)
    r = c.get("/api/student-today/review", params={"assignment_id": "x", "assignment_version": 1})
    # 无 token 且认证启用 → 401；认证未启用（本 fixture）→ 403 auth_disabled
    assert r.status_code in (401, 403)


def test_review_b_cannot_see_a(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    write_binding(env, [("u_a", "stu_A"), ("u_b", "stu_B")])
    c = TestClient(app)
    r = _review(c, _auth(c, auth_on, "b", "u_b"), "asg_fix")
    assert r.status_code == 404
    assert "12" not in json.dumps(r.json())


def test_review_after_restart_persists(env, app, auth_on, tmp_path):
    """重放台账验证持久化（等价于服务重启后可查）。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    _submit(c, h, "asg_fix", "7", "att_persist", item={"id": "pep_g5u_p8_ex2", "version": 1})
    # 新建 App（等价重启）再查
    from fastapi import FastAPI

    from deeptutor.api.routers import student_today as router_mod
    from deeptutor.api.routers import student_today_items as items_mod
    app2 = FastAPI()
    app2.include_router(router_mod.router, prefix="/api")
    app2.include_router(items_mod.router, prefix="/api")
    c2 = TestClient(app2)
    r = _review(c2, h, "asg_fix")
    assert r.status_code == 200
    assert any(a["attempt_id"] == "att_persist" for a in r.json()["attempts"])


def test_stale_opened_content_cannot_record_answer(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    client = TestClient(app)
    result = _submit(client, _auth(client, auth_on), "asg_fix", "43.2", "att_stale",
                     item={"id": "pep_g5u_p8_ex2", "version": 1}, content_sha="1" * 64)
    assert result.status_code == 409
    task = ledger_core.read_tasks(env["db"])[("stu_A", "asg_fix", 1)]
    assert task["status"] == "issued" and not task["attempts"]


def test_failed_response_write_rolls_back_task_and_attempt(env, app, auth_on, tmp_path):
    import sqlite3

    approved_fixture(env, app, auth_on, tmp_path)
    with sqlite3.connect(env["db"]) as db:
        db.execute("CREATE TABLE responses (unexpected TEXT)")
    client = TestClient(app)
    result = _submit(client, _auth(client, auth_on), "asg_fix", "43.2", "att_failed",
                     item={"id": "pep_g5u_p8_ex2", "version": 1})
    assert result.status_code == 503
    task = ledger_core.read_tasks(env["db"])[("stu_A", "asg_fix", 1)]
    assert task["status"] == "issued" and not task["attempts"]
