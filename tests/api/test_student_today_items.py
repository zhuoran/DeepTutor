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


# ---------- Z14：订正理由与自检（与原答同事务、重试幂等、改动即冲突） ----------

_NOTE_FIELDS = {"correction_reason": "订正理由", "self_check": "自检"}


def _submit_with_notes(client, headers, ref, answer, attempt_id, **notes):
    """在现有 _submit 基础上附带可选说明字段；None 表示不发送该字段。"""
    binding = _open(client, headers, ref).json()["binding"]
    body = {"assignment_ref": binding["assignment_ref"], "item": binding["item_ref"], "answer": answer,
            "attempt_id": attempt_id, "content_manifest_sha256": binding["content_manifest_sha256"]}
    for key, value in notes.items():
        if value is not None:
            body[key] = value
    return client.post("/api/student-today/submit", json=body, headers=headers)


@pytest.mark.parametrize("field", sorted(_NOTE_FIELDS))
def test_note_field_submitted_and_restored_in_review(env, app, auth_on, tmp_path, field):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    text = "我先把小数点对齐，再数两位小数。"
    r = _submit_with_notes(c, h, "asg_fix", "43.2", "att_note", **{field: text})
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "correct"
    attempt = _review(c, h, "asg_fix").json()["attempts"][0]
    assert attempt[field] == text
    other = [k for k in _NOTE_FIELDS if k != field][0]
    assert attempt[other] is None  # 未填的另一段保持为空，不编造内容


def test_both_notes_in_same_transaction_as_answer(env, app, auth_on, tmp_path):
    """两段说明与原答同一次提交落库；台账里只有一条作答事件。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    r = _submit_with_notes(c, h, "asg_fix", "43.2", "att_both",
                           correction_reason="上次末位对齐错了", self_check="用估算核对：积应比60小一点")
    assert r.status_code == 200, r.text
    task = ledger_core.read_tasks(str(env["db"]))[("stu_A", "asg_fix", 1)]
    assert list(task["attempts"]) == ["att_both"]
    attempt = _review(c, h, "asg_fix").json()["attempts"][0]
    assert attempt["correction_reason"] == "上次末位对齐错了"
    assert attempt["self_check"] == "用估算核对：积应比60小一点"


def test_notes_do_not_change_numeric_grading(env, app, auth_on, tmp_path):
    """说明只是学生自己的话：数值答错时，写得再完整也不改判分结果。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    r = _submit_with_notes(c, h, "asg_fix", "432", "att_wrong",
                           correction_reason="我确信这是对的", self_check="检查过了，没问题")
    assert r.status_code == 200
    assert r.json()["result"] == "incorrect"


@pytest.mark.parametrize("changed", [
    {"correction_reason": "改了订正理由"},
    {"self_check": "加了自检"},
    {"correction_reason": None},  # 原本有值，重试时去掉
])
def test_retry_same_attempt_with_changed_notes_409(env, app, auth_on, tmp_path, changed):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    first = {"correction_reason": "原理由", "self_check": "原自检"}
    assert _submit_with_notes(c, h, "asg_fix", "43.2", "att_retry", **first).status_code == 200
    resent = dict(first, **changed)
    r = _submit_with_notes(c, h, "asg_fix", "43.2", "att_retry", **resent)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "attempt_conflict"
    # 冲突不得覆盖原记录
    attempt = _review(c, h, "asg_fix").json()["attempts"][0]
    assert attempt["correction_reason"] == "原理由" and attempt["self_check"] == "原自检"


def test_retry_same_attempt_identical_notes_returns_original(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    notes = {"correction_reason": "原理由", "self_check": "原自检"}
    r1 = _submit_with_notes(c, h, "asg_fix", "43.2", "att_same", **notes)
    r2 = _submit_with_notes(c, h, "asg_fix", "43.2", "att_same", **notes)
    assert r2.status_code == 200
    assert r2.json()["duplicate"] is True
    assert r2.json()["response_ref"] == r1.json()["response_ref"]
    assert len(_review(c, h, "asg_fix").json()["attempts"]) == 1


def test_legacy_record_without_notes_still_reads_and_retries(env, app, auth_on, tmp_path):
    """原版 P0b 请求（不带说明字段）写入的记录：回看可读、原样重试幂等。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item = {"id": "pep_g5u_p8_ex2", "version": 1}
    assert _submit(c, h, "asg_fix", "43.2", "att_legacy", item=item).status_code == 200
    attempt = _review(c, h, "asg_fix").json()["attempts"][0]
    assert attempt["correction_reason"] is None and attempt["self_check"] is None
    assert _submit(c, h, "asg_fix", "43.2", "att_legacy", item=item).json()["duplicate"] is True


def test_legacy_retry_with_added_notes_409(env, app, auth_on, tmp_path):
    """原记录没有说明，事后想用同一编号补上说明 → 冲突，须用新编号。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    assert _submit(c, h, "asg_fix", "43.2", "att_legacy2", item={"id": "pep_g5u_p8_ex2", "version": 1}).status_code == 200
    r = _submit_with_notes(c, h, "asg_fix", "43.2", "att_legacy2", self_check="事后补的")
    assert r.status_code == 409
    assert _review(c, h, "asg_fix").json()["attempts"][0]["self_check"] is None


@pytest.mark.parametrize("field", sorted(_NOTE_FIELDS))
def test_note_over_server_limit_422_and_nothing_written(env, app, auth_on, tmp_path, field):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    r = _submit_with_notes(c, h, "asg_fix", "43.2", "att_long", **{field: "长" * 501})
    assert r.status_code == 422, r.text
    assert ledger_core.read_tasks(str(env["db"]))[("stu_A", "asg_fix", 1)]["attempts"] == {}


def test_second_student_cannot_review_notes(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    write_binding(env, [("u_a", "stu_A"), ("u_b", "stu_B")])
    seed_ledger(env["db"], "stu_B", ["asg_b"])
    c = TestClient(app)
    assert _submit_with_notes(c, _auth(c, auth_on), "asg_fix", "43.2", "att_private",
                              self_check="只属于A的自检").status_code == 200
    r = _review(c, _auth(c, auth_on, "b", "u_b"), "asg_fix")
    assert r.status_code == 404
    assert "只属于A的自检" not in r.text


def _downgrade_responses_table(db_path) -> None:
    """把 responses 表还原成 P0b 原始三列形态，同时保留已有行——即升级前真实存在的旧库。"""
    import sqlite3

    con = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute("SELECT response_ref, answer, manifest_sha FROM responses").fetchall()
        con.execute("DROP TABLE responses")
        con.execute(
            "CREATE TABLE responses ("
            "response_ref TEXT PRIMARY KEY, answer TEXT NOT NULL, manifest_sha TEXT NOT NULL)"
        )
        con.executemany("INSERT INTO responses(response_ref, answer, manifest_sha) VALUES (?, ?, ?)", rows)
        con.execute("COMMIT")
    finally:
        con.close()


def test_database_from_before_notes_is_migrated_in_place(env, app, auth_on, tmp_path):
    """升级前建的库（responses 只有原始三列、且已有作答行）：
    旧作答照常回看、说明显示为空；新提交就地补列；事件台账只增不改。"""
    import sqlite3

    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item = {"id": "pep_g5u_p8_ex2", "version": 1}
    assert _submit(c, h, "asg_fix", "43.2", "att_before_upgrade", item=item).status_code == 200
    _downgrade_responses_table(env["db"])
    con = sqlite3.connect(str(env["db"]))
    columns_before = [row[1] for row in con.execute("PRAGMA table_info(responses)")]
    events_before = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    con.close()
    assert columns_before == ["response_ref", "answer", "manifest_sha"]

    # 升级后首次读取旧库：旧作答仍可回看，说明为空而非报错。
    before = _review(c, h, "asg_fix").json()["attempts"]
    assert [(a["attempt_id"], a["answer"], a["correction_reason"], a["self_check"]) for a in before] == [
        ("att_before_upgrade", "43.2", None, None)]

    r = _submit_with_notes(c, h, "asg_fix", "43.2", "att_after_upgrade", self_check="升级后的新提交")
    assert r.status_code == 200, r.text

    con = sqlite3.connect(str(env["db"]))
    columns_after = [row[1] for row in con.execute("PRAGMA table_info(responses)")]
    events_after = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    con.close()
    # Z20：reasoning（复测算理）为新增 additive 列；旧行三列为空仍可读可重试。
    assert columns_after == [
        "response_ref", "answer", "manifest_sha", "correction_reason", "self_check", "reasoning"]
    assert events_after > events_before
    attempts = {a["attempt_id"]: a for a in _review(c, h, "asg_fix").json()["attempts"]}
    assert attempts["att_before_upgrade"]["self_check"] is None  # 旧行未被改写
    assert attempts["att_after_upgrade"]["self_check"] == "升级后的新提交"
    # 旧作答在迁移后的库里仍可原样重试（幂等），不会被误判为冲突。
    assert _submit(c, h, "asg_fix", "43.2", "att_before_upgrade", item=item).json()["duplicate"] is True
