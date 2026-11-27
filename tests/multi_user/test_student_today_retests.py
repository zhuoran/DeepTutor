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
from pathlib import Path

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


def test_retest_self_check_scoring_contract_and_latest_round_state(retest_case):
    """Z20 终审修正回归：
    - POST 安排/判定与 GET 列表的 scoring 统一为对象或 null；
    - 复测作答保留 self_check（仅清空 correction_reason）且重查可读；
    - /coach/answers 与 /coach/evidence 共用最新一轮目标状态：close 消除待验，
      回流呈现 latest_retest，旧 close 不掩盖新一轮在途或回流；
    - 混用时区偏移（+08:00 早于 +00:00）下，按真实时间戳判最近一次答错拒 close；
    - 复测任务本身记录干预时拒 close。
    """
    case = retest_case
    client, h = case["client"], case["h"]
    learner, coach = h("learner-a"), h("g1")

    # 1. 安排响应 scoring 为对象（非 JSON 字符串）
    arranged = _arrange(case, "learner-a", "asg_school", _future(1))
    assert arranged.status_code == 200, arranged.text
    arr_body = arranged.json()
    assert isinstance(arr_body["retest"]["scoring"], dict)
    assert arr_body["retest"]["scoring"]["criteria"]
    ref = arr_body["assignment_ref"]
    rt1_id = arr_body["retest"]["retest_id"]

    # 2. 复测作答保留 self_check，清空 correction_reason
    time.sleep(1.2)
    opened = client.post("/api/student-today/items", json={"assignment_ref": ref}, headers=learner).json()
    sha = opened["binding"]["content_manifest_sha256"]
    sub = client.post("/api/student-today/submit", json={
        "assignment_ref": ref, "attempt_id": "att_sc_1",
        "content_manifest_sha256": sha, "item": RC_ITEM, "answer": "60",
        "reasoning": "先算15×40=600再缩小10倍得60",
        "self_check": "用1.5×40≈60估算复核一致",
        "correction_reason": "复测应忽略此字段",
    }, headers=learner)
    assert sub.status_code == 200, sub.text
    rev = client.get("/api/student-today/review", params={
        "assignment_id": ref["id"], "assignment_version": ref["version"]}, headers=learner).json()
    assert rev["attempts"][-1]["self_check"] == "用1.5×40≈60估算复核一致"
    assert rev["attempts"][-1]["correction_reason"] is None

    # 3. 结项后 /coach/answers 与 /coach/evidence 同步 pending=False，且判定响应 scoring 为对象
    closed = client.post("/api/student-today/coach/retests/decision", json={
        "learner_user_id": case["uid_of"]("learner-a"), "retest_id": rt1_id,
        "decision": "close", "assisted": False, "reasoning_confirmed": True,
        "reasoning_note": "按评分要点确认",
    }, headers=coach)
    assert closed.status_code == 200, closed.text
    assert isinstance(closed.json()["retest"]["scoring"], dict)
    ans = client.get("/api/student-today/coach/answers", params={
        "assignment_id": "asg_school", "assignment_version": 1}, headers=coach).json()
    ev = client.get("/api/student-today/coach/evidence", params={
        "learner_user_id": case["uid_of"]("learner-a"),
        "assignment_id": "asg_school", "assignment_version": 1}, headers=coach).json()
    assert ans["independent_mastery_pending"] is False
    assert ev["independent_mastery_pending"] is False
    assert ev["retest_state"]["latest_retest"]["decision"] == "close"

    # 4. 混用时区 + 历史 close 不掩盖新一轮 + 台账干预阻 close
    #    直接对同一目标模拟第二轮复测（新任务 + 新复测行）验证最新轮覆盖旧 close 与时区排序
    t_base = datetime.now(timezone.utc) + timedelta(seconds=2)
    t_early_plus8 = (t_base + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    t_late_utc = (t_base + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    ref2 = {"id": "asg_retest_tz_probe", "version": 1}
    seed_ledger(case["db"], "stu_A", ["asg_retest_tz_probe"], objective=case["objective"], issue=True)
    with ledger_core.connection(str(case["db"]), write=True) as db:
        db.execute(
            "INSERT INTO retests (retest_id, student_id, anchor_ref, objective_ref, assignment_ref, "
            "item_ref, family_id, stem, scoring, package_root, package_manifest_sha256, "
            "engineering_fixture, due_at, note, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, '', 'coach', ?)",
            ("rt_tz_2", "stu_A", ledger_core.canonical({"id": "asg_school", "version": 1}),
             ledger_core.canonical(case["objective"]), ledger_core.canonical(ref2),
             ledger_core.canonical({"id": "rc_tz", "version": 1}), "fam_tz_hist", "1.2×50=____",
             "null", "/tmp/none", "0" * 64, t_base.isoformat(),
             (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()),
        )
    # 新一轮在途：旧 close 不再掩盖，/coach/answers 与 /coach/evidence 均恢复 pending=True
    assert client.get("/api/student-today/coach/answers", params={
        "assignment_id": "asg_school", "assignment_version": 1}, headers=coach).json()["independent_mastery_pending"] is True
    ev_active = client.get("/api/student-today/coach/evidence", params={
        "learner_user_id": case["uid_of"]("learner-a"),
        "assignment_id": "asg_school", "assignment_version": 1}, headers=coach).json()
    assert ev_active["independent_mastery_pending"] is True
    assert ev_active["retest_state"]["active_retest"]["retest_id"] == "rt_tz_2"
    assert ev_active["retest_state"]["closed_retest"] is None

    # 较早 +08:00 答对，较晚 +00:00 答错 -> 按真实时间应拒 close
    ledger_core.append_event(str(case["db"]), {
        "schema_version": 1, "event_id": "ev_tz_ip", "student_id": "stu_A",
        "assignment_ref": ref2, "at": t_early_plus8,
        "actor": {"kind": "student", "id": "stu_A"}, "event_type": "state_changed",
        "payload": {"from_status": "issued", "to_status": "in_progress", "reason": "tz"},
    })
    ledger_core.append_event(str(case["db"]), {
        "schema_version": 1, "event_id": "ev_tz_a1", "student_id": "stu_A",
        "assignment_ref": ref2, "at": t_early_plus8,
        "actor": {"kind": "student", "id": "stu_A"}, "event_type": "attempt_recorded",
        "payload": {
            "started_at": t_early_plus8, "ended_at": t_early_plus8,
            "attempt_id": "att_tz_early_ok", "item_ref": {"id": "rc_tz", "version": 1},
            "phase": "delayed", "result": "correct", "response_ref": "legacy_tz_1",
        },
    })
    ledger_core.append_event(str(case["db"]), {
        "schema_version": 1, "event_id": "ev_tz_a2", "student_id": "stu_A",
        "assignment_ref": ref2, "at": t_late_utc,
        "actor": {"kind": "student", "id": "stu_A"}, "event_type": "attempt_recorded",
        "payload": {
            "started_at": t_late_utc, "ended_at": t_late_utc,
            "attempt_id": "att_tz_late_bad", "item_ref": {"id": "rc_tz", "version": 1},
            "phase": "delayed", "result": "incorrect", "response_ref": "legacy_tz_2",
        },
    })
    bad_close = client.post("/api/student-today/coach/retests/decision", json={
        "learner_user_id": case["uid_of"]("learner-a"), "retest_id": "rt_tz_2",
        "decision": "close", "assisted": False, "reasoning_confirmed": True,
    }, headers=coach)
    assert bad_close.status_code == 409
    assert bad_close.json()["detail"]["code"] == "retest_attempt_incorrect"

    # 即使之后再答对，但任务记录过干预，仍阻 close
    t_latest_utc = (t_base + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    ledger_core.append_event(str(case["db"]), {
        "schema_version": 1, "event_id": "ev_tz_int", "student_id": "stu_A",
        "assignment_ref": ref2, "at": t_latest_utc,
        "actor": {"kind": "human", "id": "coach_1"}, "event_type": "intervention_recorded",
        "payload": {
            "started_at": t_latest_utc, "ended_at": t_latest_utc,
            "intervention_id": "int_retest_help", "attempt_id": None,
            "kind": "strategy", "trigger": "coach_help", "content_ref": "note", "next_action": "guided",
        },
    })
    ledger_core.append_event(str(case["db"]), {
        "schema_version": 1, "event_id": "ev_tz_a3", "student_id": "stu_A",
        "assignment_ref": ref2, "at": t_latest_utc,
        "actor": {"kind": "student", "id": "stu_A"}, "event_type": "attempt_recorded",
        "payload": {
            "started_at": t_latest_utc, "ended_at": t_latest_utc,
            "attempt_id": "att_tz_latest_ok", "item_ref": {"id": "rc_tz", "version": 1},
            "phase": "delayed", "result": "correct", "response_ref": "legacy_tz_3",
        },
    })
    assisted_close = client.post("/api/student-today/coach/retests/decision", json={
        "learner_user_id": case["uid_of"]("learner-a"), "retest_id": "rt_tz_2",
        "decision": "close", "assisted": False, "reasoning_confirmed": True,
    }, headers=coach)
    assert assisted_close.status_code == 409
    assert assisted_close.json()["detail"]["code"] == "assisted_not_independent"

    # 改判 remediate 后 latest_retest 准确呈现回流与下次检查时间，不再说未安排
    next_chk = _future(86400)
    rem = client.post("/api/student-today/coach/retests/decision", json={
        "learner_user_id": case["uid_of"]("learner-a"), "retest_id": "rt_tz_2",
        "decision": "remediate", "assisted": True, "assistance_note": "教练口头提示估算",
        "reasoning_confirmed": False, "next_check_at": next_chk,
    }, headers=coach)
    assert rem.status_code == 200, rem.text
    ev_rem = client.get("/api/student-today/coach/evidence", params={
        "learner_user_id": case["uid_of"]("learner-a"),
        "assignment_id": "asg_school", "assignment_version": 1}, headers=coach).json()
    assert ev_rem["independent_mastery_pending"] is True
    assert ev_rem["retest_state"]["latest_retest"]["decision"] == "remediate"
    assert ev_rem["retest_state"]["latest_retest"]["next_check_at"] == next_chk


def test_retest_candidates_exclude_history_family_cross_version_and_non_numeric(
    retest_case, env, tmp_path
):
    """候选扫描与安排：
    - 合并历史 retests.family_id（旧题不在当前包时仍排除同题族）；
    - 已曝光题号跨版本（v2）也排除；
    - 过滤非数值题（有 options/figures 或非十进制答案），安排直连同步拒 409。
    """
    case = retest_case
    client, coach = case["client"], case["h"]("g1")
    reg = json.loads(env["registry"].read_text(encoding="utf-8"))
    pkg = Path(reg["entries"][0]["package_root"])

    # 先让 stu_A 用掉 RC_ITEM（v1, fam_fixture_rc）并判 absent 释放锚定
    arr = _arrange(case, "learner-a", "asg_school", _future(3600))
    assert arr.status_code == 200, arr.text
    dec = client.post("/api/student-today/coach/retests/decision", json={
        "learner_user_id": case["uid_of"]("learner-a"),
        "retest_id": arr.json()["retest"]["retest_id"],
        "decision": "absent", "assisted": False, "reasoning_confirmed": False,
        "next_check_at": _future(7200),
    }, headers=coach)
    assert dec.status_code == 200, dec.text

    # 替换新包：移除原 RC_ITEM v1，放入：
    # 1) 同题号 v2（换题族）-> 应被跨版本题号排除
    # 2) 新题号但复用历史 family_id="fam_fixture_rc" -> 应被历史 retests.family_id 排除
    # 3) 选择题（含 options，非数值）-> 应被数值入口过滤
    # 4) 合格数值新题 rc_valid -> 唯一可选
    item_path = pkg / "items.csv"
    rows = list(csv.DictReader(item_path.open(newline="", encoding="utf-8")))
    base = dict(rows[0])
    extra = [
        {"id": RC_ITEM["id"], "version": "2", "family_id": "fam_other_v2",
         "stem": "1.6×40=____", "options": "{}", "answer": "64"},
        {"id": "rc_same_hist_fam", "version": "1", "family_id": "fam_fixture_rc",
         "stem": "1.7×40=____", "options": "{}", "answer": "68"},
        {"id": "rc_mcq", "version": "1", "family_id": "fam_mcq",
         "stem": "选出1.5×40的积", "options": json.dumps({"A": "6", "B": "60"}), "answer": "B"},
        {"id": "rc_valid", "version": "1", "family_id": "fam_valid",
         "stem": "1.8×40=____", "options": "{}", "answer": "72"},
    ]
    kept = [rows[0]]
    teacher = json.loads((pkg / "teacher_answers.json").read_text(encoding="utf-8"))
    reviews = [r for r in json.loads((pkg / "reviews.json").read_text(encoding="utf-8"))
               if r["item_ref"] != RC_ITEM]
    status = [s for s in json.loads((pkg / "status_events.json").read_text(encoding="utf-8"))
              if s["subject_ref"] != RC_ITEM]
    teacher.pop(RC_KEY, None)
    for idx, spec in enumerate(extra, start=1):
        row = dict(base)
        ak = f"{spec['id']}_v{spec['version']}"
        row.update({
            "id": spec["id"], "version": spec["version"], "family_id": spec["family_id"],
            "source_locator": f"extra {idx}", "stem": spec["stem"],
            "options": spec["options"], "figures": "[]",
            "uses": json.dumps(["reserved_check"]), "answer_key": ak,
        })
        kept.append(row)
        teacher[ak] = {"answer": spec["answer"], "solution": "算理说明"}
        ref_obj = {"id": spec["id"], "version": int(spec["version"])}
        rev_id = f"rev_extra_{idx}"
        reviews.append({
            "id": rev_id, "item_ref": ref_obj,
            "actor": {"kind": "human", "id": "reviewer_fixture"},
            "at": "2026-11-21T17:00:00+08:00",
            "checks": {"source": "pass", "edition": "pass", "completeness": "pass", "answer_method": "pass"},
            "findings": ["extra fixture"],
        })
        status.append({
            "event_id": f"sev_extra_{idx}", "subject_ref": ref_obj, "event_type": "approved",
            "actor": {"kind": "human", "id": "reviewer_fixture"},
            "at": "2026-11-21T18:00:00+08:00", "reason": "extra fixture approve",
            "supersedes_event_id": None, "evidence_refs": [rev_id], "scope_uses": ["reserved_check"],
        })
    _rewrite_csv(item_path, kept)
    (pkg / "teacher_answers.json").write_text(json.dumps(teacher, ensure_ascii=False), encoding="utf-8")
    (pkg / "reviews.json").write_text(json.dumps(reviews, ensure_ascii=False), encoding="utf-8")
    (pkg / "status_events.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    for name in list(manifest["files"]):
        manifest["files"][name] = hashlib.sha256((pkg / name).read_bytes()).hexdigest()
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    new_sha = hashlib.sha256((pkg / "manifest.json").read_bytes()).hexdigest()
    for entry in reg["entries"]:
        entry["package_manifest_sha256"] = new_sha
    _write_registry(env, reg["entries"])

    scan = client.get("/api/student-today/coach/retests/candidates", params={
        "learner_user_id": case["uid_of"]("learner-a"),
        "assignment_id": "asg_school", "assignment_version": 1}, headers=coach)
    assert scan.status_code == 200, scan.text
    assert [c["item_ref"] for c in scan.json()["candidates"]] == [{"id": "rc_valid", "version": 1}]
    # 直连安排被过滤项均拒 409
    for rejected in (
        {"id": RC_ITEM["id"], "version": 2},
        {"id": "rc_same_hist_fam", "version": 1},
        {"id": "rc_mcq", "version": 1},
    ):
        resp = _arrange(case, "learner-a", "asg_school", _future(3600), item=rejected)
        assert resp.status_code == 409 and resp.json()["detail"]["code"] == "retest_candidate_not_available"
    # 学生 B 未曝光 RC_ITEM v2 与 fam_fixture_rc，仅排除非数值题 rc_mcq
    scan_b = client.get("/api/student-today/coach/retests/candidates", params={
        "learner_user_id": case["uid_of"]("learner-b"),
        "assignment_id": "asg_b", "assignment_version": 1}, headers=coach).json()
    b_ids = {c["item_ref"]["id"] for c in scan_b["candidates"]}
    assert b_ids == {RC_ITEM["id"], "rc_same_hist_fam", "rc_valid"}
    assert "rc_mcq" not in b_ids
