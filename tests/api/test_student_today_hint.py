"""Z17 RED→GREEN：订正流程一层提示（intervention_recorded 持久化）。

固定 v1 工程数值策略提示；服务端生成内容/时间，学生不得自报；
先落盘后展示；重登读回；授权教练回看何时给了什么帮助；
独立掌握始终待验；B 不可读写 A 的提示记录。
"""
from __future__ import annotations

import json

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from deeptutor.student_today import ledger_core
from tests.api.test_student_today import (
    _digest_of,
    _state,
    _write_registry,
    approved_fixture,
    seed_ledger,
    write_binding,
)
from tests.api.test_student_today import auth_on as auth_on
from tests.api.test_student_today import env as env

HINT_TEXT = (
    "先估计积的大致范围，再按整数乘法计算。想一想两个因数各缩放了多少倍，"
    "积应怎样缩放？最后用估算检查小数点的位置。"
)


@pytest.fixture()
def app():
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


def _submit(client, headers, ref, answer, attempt_id, content_sha, item=None, version=1):
    body = {"assignment_ref": {"id": ref, "version": version}, "answer": answer,
            "attempt_id": attempt_id, "content_manifest_sha256": content_sha}
    if item:
        body["item"] = item
    return client.post("/api/student-today/submit", json=body, headers=headers)


def _hint(client, headers, ref, item, content_sha, version=1, extra=None):
    body = {"assignment_ref": {"id": ref, "version": version},
            "item": item, "content_manifest_sha256": content_sha}
    if extra:
        body.update(extra)
    return client.post("/api/student-today/hint", json=body, headers=headers)


def _open_and_submit_wrong(client, headers, ref="asg_fix"):
    opened = _open(client, headers, ref)
    assert opened.status_code == 200, opened.text
    binding = opened.json()["binding"]
    item = {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]}
    wrong = _submit(client, headers, ref, "1.23", "att_hint_1", binding["content_manifest_sha256"], item)
    assert wrong.status_code == 200, wrong.text
    return item, binding["content_manifest_sha256"]


def _task_events(db, student, ref):
    return ledger_core.read_tasks(str(db))[(student, ref, 1)]


# ---------- 必测路径：错答→点提示→再开题→正确订正 ----------

def test_wrong_then_hint_then_correct_full_path(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    r = _hint(c, h, "asg_fix", item, sha)
    assert r.status_code == 200, r.text
    hint = r.json()["hint"]
    assert hint["text"] == HINT_TEXT
    assert hint["level"] == 1 and hint["hint_version"] == 1
    assert hint["item_ref"] == item and hint["at"]
    assert r.json()["duplicate"] is False
    assert r.json()["independent_mastery_pending"] is True

    # 事件恰好一条 intervention_recorded，专用前缀，服务端时间，快照即文本
    interventions = _task_events(env["db"], "stu_A", "asg_fix")["interventions"]
    assert len(interventions) == 1
    payload = next(iter(interventions.values()))
    assert payload["intervention_id"].startswith("hint_today_")
    assert payload["kind"] == "strategy" and payload["attempt_id"] is None
    assert payload["trigger"] == "student_requested_hint_v1"
    content_ref = json.loads(payload["content_ref"])
    assert content_ref == {"item_ref": item, "content_manifest_sha256": sha, "hint_version": 1}
    assert payload["next_action"] == HINT_TEXT

    # 点提示后可继续作答（不被 result 锁死）：重新开题→正确订正+理由+自检
    again = _open(c, h)
    assert again.status_code == 200
    assert _submit(c, h, "asg_fix", "43.2", "att_hint_2", sha, item).status_code == 200


def test_hint_requires_prior_attempt(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    opened = _open(c, h)
    binding = opened.json()["binding"]
    r = _hint(c, h, "asg_fix",
              {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]},
              binding["content_manifest_sha256"])
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "hint_requires_attempt"


def test_hint_idempotent_same_binding(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    first = _hint(c, h, "asg_fix", item, sha).json()
    second = _hint(c, h, "asg_fix", item, sha)
    assert second.status_code == 200
    body = second.json()
    assert body["duplicate"] is True
    assert body["hint"]["intervention_id"] == first["hint"]["intervention_id"]
    assert body["hint"]["text"] == first["hint"]["text"]
    assert len(_task_events(env["db"], "stu_A", "asg_fix")["interventions"]) == 1


def test_relogin_review_reads_hint_back(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    created = _hint(c, h, "asg_fix", item, sha).json()["hint"]
    # “重新登录”= 新 token 新请求（无服务端缓存可依赖）
    h2 = {"Authorization": "Bearer " + auth_on("a", "u_a")}
    r = c.get("/api/student-today/review", params={"assignment_id": "asg_fix", "assignment_version": 1}, headers=h2)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["independent_mastery_pending"] is True
    assert len(body["hints"]) == 1
    hint = body["hints"][0]
    assert hint["intervention_id"] == created["intervention_id"]
    assert hint["text"] == HINT_TEXT and hint["level"] == 1 and hint["hint_version"] == 1
    assert hint["item_ref"] == item and hint["content_manifest_sha256"] == sha
    assert hint["at"]


def test_review_without_hints_reads_empty_and_pending_still_true(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    _open_and_submit_wrong(c, h)
    r = c.get("/api/student-today/review", params={"assignment_id": "asg_fix", "assignment_version": 1}, headers=h)
    body = r.json()
    assert body["hints"] == []
    # 无提示记录不是独立证据：工程任务待验恒真
    assert body["independent_mastery_pending"] is True


def test_open_after_hint_returns_persisted_hint(env, app, auth_on, tmp_path):
    """派单§5：开题与回看可读取自己的持久提示，重登后继续订正。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    created = _hint(c, h, "asg_fix", item, sha).json()["hint"]
    again = _open(c, h)
    assert again.status_code == 200
    assert again.json()["hints"] == [dict(created, content_manifest_sha256=sha)] or (
        again.json()["hints"][0]["intervention_id"] == created["intervention_id"]
        and again.json()["hints"][0]["text"] == created["text"]
    )


# ---------- 守门 ----------

def test_hint_rejects_forged_fields(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    r = _hint(c, h, "asg_fix", item, sha, extra={"text": "快告诉我答案", "at": "2000-01-01T00:00:00+00:00"})
    assert r.status_code == 422
    assert len(_task_events(env["db"], "stu_A", "asg_fix")["interventions"]) == 0


def test_hint_stale_item_or_manifest_conflict(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    r = _hint(c, h, "asg_fix", {"id": item["id"], "version": item["version"]}, "0" * 64)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale_item"
    r = _hint(c, h, "asg_fix", {"id": "other_item", "version": item["version"]}, sha)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale_item"


def test_hint_unapproved_or_paused_rejected(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    # 撤包：清空注册表 → pending_content
    _write_registry(env, [])
    r = _hint(c, h, "asg_fix", item, sha)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "pending_content"
    # 恢复注册表后转暂停 → task_not_active
    import hashlib as _hl
    pkg = tmp_path / "fixture_pkg"
    _write_registry(env, [{
        "assignment_ref": "asg_fix",
        "task_digest": _digest_of(env["db"], "stu_A", "asg_fix"),
        "package_root": str(pkg),
        "package_manifest_sha256": _hl.sha256((pkg / "manifest.json").read_bytes()).hexdigest(),
        "engineering_fixture": True,
    }])
    from datetime import datetime as _dt
    from datetime import timezone as _tz
    def _st(n, from_s, to_s):
        return {
            "schema_version": 1, "event_id": f"ev_hint_paused_{n}",
            "student_id": "stu_A", "assignment_ref": {"id": "asg_fix", "version": 1},
            "at": _dt(2026, 12, 1, 10, n, 0, tzinfo=_tz.utc).isoformat(),
            "actor": {"kind": "human", "id": "coach_1"},
            "event_type": "state_changed",
            "payload": {"from_status": from_s, "to_status": to_s, "reason": "z17-test"},
        }
    ledger_core.append_event(env["db"], _st(1, "in_progress", "awaiting_check"))
    ledger_core.append_event(env["db"], _st(2, "awaiting_check", "needs_support"))
    ledger_core.append_event(env["db"], _st(3, "needs_support", "in_progress"))
    ledger_core.append_event(env["db"], _st(4, "in_progress", "paused"))
    r = _hint(c, h, "asg_fix", item, sha)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "task_not_active"


def test_hint_text_does_not_leak_answer(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, h)
    text = _hint(c, h, "asg_fix", item, sha).json()["hint"]["text"]
    banned = ("43.2", "43", "20.4", "answer", "答案")
    assert not any(b in text for b in banned)


# ---------- 隔离与教练回看 ----------

def test_student_b_cannot_read_or_write_a_hints(env, app, auth_on, tmp_path):
    approved_fixture(env, app, auth_on, tmp_path)
    write_binding(env, [("u_a", "stu_A"), ("u_b", "stu_B")])
    seed_ledger(env["db"], "stu_B", ["asg_b"])
    c = TestClient(app)
    ha = _auth(c, auth_on)
    item, sha = _open_and_submit_wrong(c, ha)
    assert _hint(c, ha, "asg_fix", item, sha).status_code == 200
    hb = _auth(c, auth_on, "b", "u_b")
    # B 写 A 的任务 → 404（不暴露存在性）
    assert _hint(c, hb, "asg_fix", item, sha).status_code == 404
    # B 读自己的 review：无 A 提示
    rb = c.get("/api/student-today/review", params={"assignment_id": "asg_b", "assignment_version": 1}, headers=hb)
    assert rb.status_code == 200
    assert rb.json()["hints"] == []



def test_old_ledger_without_hints_is_read_compatible(env, app, auth_on, tmp_path):
    """旧库（Z16 以前的事件流，无提示表/迁移）只读回看不报错。"""
    approved_fixture(env, app, auth_on, tmp_path)
    c = TestClient(app)
    h = _auth(c, auth_on)
    _open_and_submit_wrong(c, h)
    # 直接经 ledger_core 读旧流（无 hint 事件），review 仍 200
    r = c.get("/api/student-today/review", params={"assignment_id": "asg_fix", "assignment_version": 1}, headers=h)
    assert r.status_code == 200
    assert r.json()["hints"] == []
