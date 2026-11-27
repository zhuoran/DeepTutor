"""Z20 RED→GREEN：延迟独立复测的关键事务与隔离回归（UI 难覆盖项）。

复用既有 119 项检查；本文件只补真实 UI 无法可靠触达的：
- 安排复测的事务原子性：retests 写入失败 → 台账事件同生共死，不留半条记录；
- 已判定复测的作答门：decided 后学生不能再追加作答（本切片自查发现的回归）；
- 服务端候选重扫与到期校验：客户端只能提交扫描到的候选，绕过 UI 的请求不可造；
- 复测按学生隔离：同锚定引用、同候选题在不同学生互不阻塞、互不可见。

达标/未到期/缺席/受助/重登等业务场景由 3783 真实 UI + 真实后端验收覆盖。
"""
from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest

from deeptutor.student_today import ledger_core
from tests.api.test_student_today import (
    PKG_SAMPLE,
    _digest_of,
    _rewrite_csv,
    _write_registry,
    approved_fixture,
    seed_ledger,
    write_binding,
)
from tests.api.test_student_today import auth_on as auth_on
from tests.api.test_student_today import env as env
from tests.multi_user.test_student_today_hint_coach import module_app

RC_ITEM = {"id": "pep_g5u_p8_rc_1", "version": 1}
RC_KEY = "pep_g5u_p8_rc_1_v1"


def _future(seconds: int = 3600) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


@pytest.fixture()
def retest_case(env, mu_isolated_root, auth_on, monkeypatch, tmp_path):
    """两学生各有一条完整受助订正锚定链（原答→错答→提示→订正答对）；
    包内含同目标、不同题族、人工批准链齐全的 reserved_check 复测题。"""
    from deeptutor.multi_user.guardians import authorize_guardian
    from deeptutor.multi_user.identity import load_users, save_user

    with (PKG_SAMPLE / "items.csv").open() as f:
        objective = json.loads(next(csv.DictReader(f))["objective_refs"])[0]
    pkg = approved_fixture(env, None, auth_on, tmp_path, objective=objective)

    # 扩包：reserved_check 复测题（同目标、不同题族、人工批准链齐全）
    item_path = pkg / "items.csv"
    rows = list(csv.DictReader(item_path.open(newline="", encoding="utf-8")))
    rc_row = dict(rows[0])
    rc_row.update({
        "id": RC_ITEM["id"], "family_id": "fam_fixture_rc",
        "source_locator": "z20 工程夹具复测题（虚构，仅测试）",
        "stem": "1.5×40=____",
        "uses": json.dumps(["reserved_check"]),
        "answer_key": RC_KEY,
    })
    rows.append(rc_row)
    _rewrite_csv(item_path, rows)

    teacher = json.loads((pkg / "teacher_answers.json").read_text(encoding="utf-8"))
    teacher[RC_KEY] = {
        "answer": "60",
        "solution": "先算 15×40=600，再把积缩小10倍得 60。",
        "scoring_draft": {
            **teacher["pep_g5u_p8_ex2_v1"]["scoring_draft"],
            "criteria": ["正确得到60（60.0数值等价）；",
                         "说明把1.5扩大10倍后，积也扩大10倍，需还原；或说明按0.01计数的算理。"],
        },
    }
    (pkg / "teacher_answers.json").write_text(json.dumps(teacher, ensure_ascii=False), encoding="utf-8")

    reviews = json.loads((pkg / "reviews.json").read_text(encoding="utf-8"))
    reviews.append({
        "id": "ai_review_pep_p8_rc_1_v1", "item_ref": RC_ITEM,
        "actor": {"kind": "human", "id": "reviewer_fixture"},
        "at": "2026-11-21T17:00:00+08:00",
        "checks": {"source": "pass", "edition": "pass", "completeness": "pass", "answer_method": "pass"},
        "findings": ["z20 工程夹具复测题人审（仅测试）。"],
    })
    (pkg / "reviews.json").write_text(json.dumps(reviews, ensure_ascii=False), encoding="utf-8")

    status = json.loads((pkg / "status_events.json").read_text(encoding="utf-8"))
    status.append({
        "event_id": "sev_fixture_rc_1", "subject_ref": RC_ITEM, "event_type": "approved",
        "actor": {"kind": "human", "id": "reviewer_fixture"},
        "at": "2026-11-21T18:00:00+08:00",
        "reason": "z20 工程夹具复测题批准（仅测试）",
        "supersedes_event_id": None, "evidence_refs": ["ai_review_pep_p8_rc_1_v1"],
        "scope_uses": ["reserved_check"],
    })
    (pkg / "status_events.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")

    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    for name in list(manifest["files"]):
        manifest["files"][name] = hashlib.sha256((pkg / name).read_bytes()).hexdigest()
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    manifest_sha = hashlib.sha256((pkg / "manifest.json").read_bytes()).hexdigest()

    seed_ledger(env["db"], "stu_A", ["asg_school"], objective=objective, issue=False)
    seed_ledger(env["db"], "stu_B", ["asg_b"], objective=objective, issue=False)
    _write_registry(env, [
        {"assignment_ref": ref, "task_digest": _digest_of(env["db"], student, ref),
         "package_root": str(pkg), "package_manifest_sha256": manifest_sha,
         "engineering_fixture": True}
        for student, ref in (("stu_A", "asg_fix"), ("stu_A", "asg_school"), ("stu_B", "asg_b"))
    ])

    save_user("anchor-admin", "fixture-unused-hash", role="admin")
    save_user("g1", "fixture-unused-hash", role="user")
    save_user("g2", "fixture-unused-hash", role="user")
    save_user("learner-a", "fixture-unused-hash", preset="learner")
    save_user("learner-b", "fixture-unused-hash", preset="learner")

    def uid_of(username: str) -> str:
        return str(load_users()[username]["id"])

    authorize_guardian(uid_of("g1"), uid_of("learner-a"), ["assign_materials"])
    authorize_guardian(uid_of("g1"), uid_of("learner-b"), ["assign_materials"])
    write_binding(env, [(uid_of("learner-a"), "stu_A"), (uid_of("learner-b"), "stu_B")])

    client = TestClient(module_app(monkeypatch))

    def h(user: str) -> dict:
        return {"Authorization": "Bearer " + auth_on(user, uid_of(user))}

    def anchor_chain(ref_id: str, stem: str, learner: str, student_id: str) -> None:
        """真实教练+学生流：录原答并下发 → 错答 → 提示 → 订正答对（复测锚定的独立条件）。"""
        record = client.post("/api/student-today/coach/answers", json={
            "student_ref": {"id": student_id, "version": 0},
            "assignment_ref": {"id": ref_id, "version": 1},
            "objective_ref": objective, "stem": stem, "answer": "43.2",
            "grading_note": "先按整数乘法算，再按因数缩放还原",
        }, headers=h("g1"))
        assert record.status_code == 200, record.text
        hh = h(learner)
        opened = client.post("/api/student-today/items",
                             json={"assignment_ref": {"id": ref_id, "version": 1}}, headers=hh)
        assert opened.status_code == 200, opened.text
        binding = opened.json()["binding"]
        item = {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]}
        sha = binding["content_manifest_sha256"]
        wrong = client.post("/api/student-today/submit", json={
            "assignment_ref": {"id": ref_id, "version": 1}, "attempt_id": f"att_{ref_id}_1",
            "content_manifest_sha256": sha, "item": item, "answer": "1.23"}, headers=hh)
        assert wrong.status_code == 200, wrong.text
        hint = client.post("/api/student-today/hint", json={
            "assignment_ref": {"id": ref_id, "version": 1}, "item": item,
            "content_manifest_sha256": sha}, headers=hh)
        assert hint.status_code == 200, hint.text
        corrected = client.post("/api/student-today/submit", json={
            "assignment_ref": {"id": ref_id, "version": 1}, "attempt_id": f"att_{ref_id}_2",
            "content_manifest_sha256": sha, "item": item, "answer": "43.2",
            "correction_reason": "积的小数点位置点错了",
            "self_check": "用估算 0.7×60≈42 复核过"}, headers=hh)
        assert corrected.status_code == 200, corrected.text

    anchor_chain("asg_school", "0.72×60=____（校内卷）", "learner-a", "stu_A")
    anchor_chain("asg_b", "0.72×60=____（校内卷B）", "learner-b", "stu_B")

    return {"client": client, "db": env["db"], "objective": objective, "uid_of": uid_of, "h": h}


def _arrange(case, learner: str, anchor_id: str, due_at: str, item=None, coach: str = "g1"):
    return case["client"].post("/api/student-today/coach/retests", json={
        "learner_user_id": case["uid_of"](learner),
        "anchor_ref": {"id": anchor_id, "version": 1},
        "item_ref": item or RC_ITEM, "due_at": due_at, "note": "",
    }, headers=case["h"](coach))


def test_arrange_rejects_unscanned_candidates_and_bad_due(retest_case):
    case = retest_case
    client, g1 = case["client"], case["h"]("g1")
    scan = client.get("/api/student-today/coach/retests/candidates", params={
        "learner_user_id": case["uid_of"]("learner-a"),
        "assignment_id": "asg_school", "assignment_version": 1}, headers=g1)
    assert scan.status_code == 200, scan.text
    body = scan.json()
    assert body["state"] == "ready"
    assert body["anchor"]["corrected_after_help"] is True
    assert [c["item_ref"] for c in body["candidates"]] == [RC_ITEM]  # 学习池题不混入候选
    assert body["pending_count"] == 0
    # 客户端不可伪造候选：服务端重扫，锚定包内 learning 题与不存在的题都拒
    for bogus in ({"id": "pep_g5u_p8_ex2", "version": 1}, {"id": "pep_g5u_p8_rc_9", "version": 1}):
        stale = _arrange(case, "learner-a", "asg_school", _future(), item=bogus)
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"]["code"] == "retest_candidate_not_available"
    past = _arrange(case, "learner-a", "asg_school", "2020-01-01T00:00:00+00:00")
    assert past.status_code == 422 and past.json()["detail"]["code"] == "retest_due_in_past"
    naive = _arrange(case, "learner-a", "asg_school", "2026-11-21T10:00:00")
    assert naive.status_code == 422 and naive.json()["detail"]["code"] == "invalid_due_at"
    # 拒绝不落记录
    with ledger_core.connection(str(case["db"])) as db:
        tasks, _ = ledger_core.replay(db)
    assert not any(t["assignment_ref"]["id"].startswith("asg_retest_") for t in tasks.values())


def test_arrange_retest_is_atomic_when_side_table_write_fails(retest_case):
    """台账事件与 retests 行同一事务：retests 写入失败 → 已插入的 task_created/
    state_changed 事件一并回滚，学生看不到半条复测任务；路由映射为可重试的 503 ledger_error。"""
    case = retest_case
    from deeptutor.student_today import service as today_service

    with ledger_core.connection(str(case["db"]), write=True) as db:
        today_service.ensure_retests(db)
        db.execute(
            "CREATE TRIGGER retests_block_insert BEFORE INSERT ON retests "
            "BEGIN SELECT RAISE(ABORT, 'z20 rollback probe'); END"
        )
    before = sqlite3.connect(f"file:{case['db']}?mode=ro", uri=True).execute(
        "SELECT COUNT(*) FROM events").fetchone()[0]
    r = _arrange(case, "learner-a", "asg_school", _future())
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "ledger_error"
    conn = sqlite3.connect(f"file:{case['db']}?mode=ro", uri=True)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM retests").fetchone()[0] == 0
    with ledger_core.connection(str(case["db"])) as db:
        tasks, _ = ledger_core.replay(db)
    assert not any(t["assignment_ref"]["id"].startswith("asg_retest_") for t in tasks.values())


def test_retest_submission_flow_and_decided_gate(retest_case):
    """复测作答全流：未到期拒 → 到期独立作答（禁提示、算理必填、phase=delayed）→
    仅数值对不自动结项 → close 后学生不能再追加作答（decided 门）。"""
    case = retest_case
    client, h = case["client"], case["h"]
    learner = h("learner-a")
    arranged = _arrange(case, "learner-a", "asg_school", _future(2))
    assert arranged.status_code == 200, arranged.text
    retest = arranged.json()["retest"]
    retest_id = retest["retest_id"]
    ref = arranged.json()["assignment_ref"]
    task_ref = {"id": ref["id"], "version": ref["version"]}
    # 未到期：开题即拒，并给出真实到期时间
    early = client.post("/api/student-today/items", json={"assignment_ref": task_ref}, headers=learner)
    assert early.status_code == 409
    assert early.json()["detail"]["code"] == "retest_not_due"
    assert retest["due_at"] in early.json()["detail"]["message"]
    time.sleep(2.2)
    opened = client.post("/api/student-today/items", json={"assignment_ref": task_ref}, headers=learner)
    assert opened.status_code == 200, opened.text
    binding = opened.json()["binding"]
    item = {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]}
    assert item == RC_ITEM
    assert opened.json()["item"]["stem"] == "1.5×40=____"
    assert opened.json()["retest"]["retest_id"] == retest_id
    sha = binding["content_manifest_sha256"]
    # 独立条件：复测禁提示
    hint = client.post("/api/student-today/hint", json={
        "assignment_ref": task_ref, "item": item, "content_manifest_sha256": sha}, headers=learner)
    assert hint.status_code == 409 and hint.json()["detail"]["code"] == "retest_hint_disabled"
    # 算理必填
    bare = client.post("/api/student-today/submit", json={
        "assignment_ref": task_ref, "attempt_id": "att_rt_1",
        "content_manifest_sha256": sha, "item": item, "answer": "60"}, headers=learner)
    assert bare.status_code == 422 and bare.json()["detail"]["code"] == "reasoning_required"
    sub = client.post("/api/student-today/submit", json={
        "assignment_ref": task_ref, "attempt_id": "att_rt_1",
        "content_manifest_sha256": sha, "item": item, "answer": "60",
        "reasoning": "先算15×40=600，再把积缩小10倍得60。"}, headers=learner)
    assert sub.status_code == 200 and sub.json()["result"] == "correct"
    # 回看：作答可辨认为复测独立作答，算理留存
    review = client.get("/api/student-today/review", params={
        "assignment_id": task_ref["id"], "assignment_version": task_ref["version"]},
        headers=learner).json()
    assert review["attempts"][-1]["phase"] == "delayed"
    assert review["attempts"][-1]["reasoning"].startswith("先算15×40")

    def decide(**over):
        body = {
            "learner_user_id": case["uid_of"]("learner-a"), "retest_id": retest_id,
            "decision": "close", "assisted": False, "reasoning_confirmed": False,
            "reasoning_note": "", "next_check_at": None,
        }
        body.update(over)
        return client.post("/api/student-today/coach/retests/decision", json=body, headers=h("g1"))

    # 仅数值对不自动结项：算理未确认 → 拒
    unconfirmed = decide()
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["detail"]["code"] == "reasoning_unconfirmed"
    closed = decide(reasoning_confirmed=True, reasoning_note="按0.1计数算理核对通过")
    assert closed.status_code == 200, closed.text
    assert closed.json()["duplicate"] is False
    assert closed.json()["retest"]["decision"] == "close"
    # decided 门（本切片自查修复的回归）：学生不能再追加作答
    late = client.post("/api/student-today/submit", json={
        "assignment_ref": task_ref, "attempt_id": "att_rt_2",
        "content_manifest_sha256": sha, "item": item, "answer": "60",
        "reasoning": "再来一次"}, headers=learner)
    assert late.status_code == 409 and late.json()["detail"]["code"] == "retest_decided"
    tasks = client.get("/api/student-today/tasks", headers=learner).json()["tasks"]
    row = next(t for t in tasks if t["assignment_ref"]["id"] == task_ref["id"])
    assert row["can_answer"] is False and row["retest"]["decided"] is True
    # 教练证据：目标级结项状态可回查
    evidence = client.get("/api/student-today/coach/evidence", params={
        "learner_user_id": case["uid_of"]("learner-a"),
        "assignment_id": "asg_school", "assignment_version": 1}, headers=h("g1")).json()
    assert evidence["independent_mastery_pending"] is False
    assert evidence["retest_state"]["closed_retest"]["retest_id"] == retest_id


def test_retests_are_isolated_between_students(retest_case):
    """曝光、在途复测、列表全部按学生隔离：同一候选题两个学生都能安排各自复测，
    互不阻塞、互不可见；未授权教练与学员本人调教练端点拒绝。"""
    case = retest_case
    client, h = case["client"], case["h"]
    a = _arrange(case, "learner-a", "asg_school", _future())
    assert a.status_code == 200, a.text
    b = _arrange(case, "learner-b", "asg_b", _future())
    assert b.status_code == 200, b.text
    assert a.json()["assignment_ref"]["id"] != b.json()["assignment_ref"]["id"]
    assert b.json()["retest"]["item_ref"] == RC_ITEM
    la = client.get("/api/student-today/tasks", headers=h("learner-a")).json()["tasks"]
    lb = client.get("/api/student-today/tasks", headers=h("learner-b")).json()["tasks"]
    a_ids = {t["assignment_ref"]["id"] for t in la if t["assignment_ref"]["id"].startswith("asg_retest_")}
    b_ids = {t["assignment_ref"]["id"] for t in lb if t["assignment_ref"]["id"].startswith("asg_retest_")}
    assert a_ids == {a.json()["assignment_ref"]["id"]}
    assert b_ids == {b.json()["assignment_ref"]["id"]}
    ra = client.get("/api/student-today/coach/retests",
                    params={"learner_user_id": case["uid_of"]("learner-a")}, headers=h("g1")).json()
    rb = client.get("/api/student-today/coach/retests",
                    params={"learner_user_id": case["uid_of"]("learner-b")}, headers=h("g1")).json()
    assert [r["retest_id"] for r in ra["retests"]] == [a.json()["retest"]["retest_id"]]
    assert [r["retest_id"] for r in rb["retests"]] == [b.json()["retest"]["retest_id"]]
    assert _arrange(case, "learner-a", "asg_school", _future(), coach="g2").status_code == 403
    assert _arrange(case, "learner-a", "asg_school", _future(), coach="learner-a").status_code == 403
