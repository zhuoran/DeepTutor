"""Z23 RED→GREEN：两人交接与家长反馈的关键事务与隔离回归（UI 难覆盖项）。

复用既有 retest_case 真实链路（原答→错答→提示→订正答对）；本文件只补真实 UI
无法可靠触达的：
- 交接链 CAS 并发：过期 base 409 不静默覆盖他人已保存的交接；同内容重试幂等；
  append-only：新交接不覆写旧记录，回看历史完整；
- 待办只投影真实事实：在途未到期不列；到期未作答/有独立作答待复核/判定后检查
  到期/交接约定检查到期四类真实触发；结项后待办消失（最新轮覆盖旧状态）；
- 家长摘要事实指纹：新事实（交接变化）到来后旧快照标 stale，新确认追加版本
  不覆写；objective 由服务端派生，锚定任务不存在即拒；
- 写入原子性：附属表写失败→整事务回滚，无半条记录，重试可成功；
- 权限与隔离：未授权教练/学员本人/未登录拒绝；跨学生不可见；负责人标签不改权限。

多人同时待办/一人缺席/中断重登等业务场景由 3783 真实 UI + 真实后端验收覆盖。
"""
from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import time
from pathlib import Path

import pytest

from deeptutor.student_today import coach_followup, ledger_core
from tests.api.test_student_today import _rewrite_csv, _write_registry
from tests.api.test_student_today import auth_on as auth_on  # noqa: F401（pytest fixture）
from tests.api.test_student_today import env as env  # noqa: F401（pytest fixture）
from tests.multi_user.test_student_today_retests import (
    RC_KEY,
    _arrange,
    _future,
    retest_case,
)


@pytest.fixture()
def followup_case(retest_case):
    """retest_case 之上补两名教练：g2 只负责 learner-a（第二教练），
    g3 存在但无任何授权（越权探针）；g1 负责两名学员（隔离对照）。"""
    from deeptutor.multi_user.guardians import authorize_guardian
    from deeptutor.multi_user.identity import save_user

    case = retest_case
    uid_of = case["uid_of"]
    save_user("g3", "fixture-unused-hash", role="user")
    authorize_guardian(uid_of("g2"), uid_of("learner-a"), ["assign_materials"])
    return case


def _todos(case, learner, coach="g1"):
    return case["client"].get("/api/student-today/coach/todos", params={
        "learner_user_id": case["uid_of"](learner)}, headers=case["h"](coach))


def _handover(case, learner, *, base=None, owner=None, next_step="按计划跟进",
              next_check_at=None, note="", coach="g1"):
    body = {"learner_user_id": case["uid_of"](learner), "base_handover_id": base,
            "next_step": next_step, "note": note}
    if owner is not None:
        body["owner_user_id"] = owner
    if next_check_at is not None:
        body["next_check_at"] = next_check_at
    return case["client"].post("/api/student-today/coach/handovers", json=body,
                               headers=case["h"](coach))


def _handovers(case, learner, coach="g1"):
    return case["client"].get("/api/student-today/coach/handovers", params={
        "learner_user_id": case["uid_of"](learner)}, headers=case["h"](coach))


def _summaries(case, learner, anchor="asg_school", coach="g1"):
    return case["client"].get("/api/student-today/coach/parent-summaries", params={
        "learner_user_id": case["uid_of"](learner),
        "assignment_id": anchor, "assignment_version": 1}, headers=case["h"](coach))


def _confirm(case, learner, content, anchor="asg_school", coach="g1", expected=None):
    body = {
        "learner_user_id": case["uid_of"](learner),
        "assignment_ref": {"id": anchor, "version": 1},
        "content": content}
    if expected is not None:
        body["expected_evidence_sha256"] = expected
    return case["client"].post("/api/student-today/coach/parent-summaries", json=body,
                               headers=case["h"](coach))


ROUND2_REF = {"id": "pep_g5u_p8_rc_round2", "version": 1}


def _swap_in_round2_item(env):
    """为题池追加一道未曝光的合格复测题（新题族，供同一学生安排第二轮）。

    纯追加：不动 RC_ITEM v1 及其审批链；逐文件重算 manifest 并刷新 registry。"""
    reg = json.loads(env["registry"].read_text(encoding="utf-8"))
    pkg = Path(reg["entries"][0]["package_root"])
    item_path = pkg / "items.csv"
    rows = list(csv.DictReader(item_path.open(newline="", encoding="utf-8")))
    base = dict(rows[0])
    row = dict(base)
    row.update({
        "id": ROUND2_REF["id"], "version": "1", "family_id": "fam_fixture_rc_round2",
        "source_locator": "z23 review-fix 复测题（虚构，仅测试）",
        "stem": "2.5×40=____", "options": "{}",
        "uses": json.dumps(["reserved_check"]),
        "answer_key": "pep_g5u_p8_rc_round2_v1",
    })
    rows.append(row)
    _rewrite_csv(item_path, rows)
    teacher = json.loads((pkg / "teacher_answers.json").read_text(encoding="utf-8"))
    teacher["pep_g5u_p8_rc_round2_v1"] = {
        "answer": "100",
        "solution": "先算 25×40=1000，再把积缩小10倍得 100。",
        "scoring_draft": teacher[RC_KEY]["scoring_draft"],
    }
    (pkg / "teacher_answers.json").write_text(json.dumps(teacher, ensure_ascii=False), encoding="utf-8")
    reviews = json.loads((pkg / "reviews.json").read_text(encoding="utf-8"))
    reviews.append({
        "id": "ai_review_rc_round2_v1", "item_ref": ROUND2_REF,
        "actor": {"kind": "human", "id": "reviewer_fixture"},
        "at": "2026-11-21T17:00:00+08:00",
        "checks": {"source": "pass", "edition": "pass", "completeness": "pass", "answer_method": "pass"},
        "findings": ["z23 review-fix 复测题人审（仅测试）。"],
    })
    (pkg / "reviews.json").write_text(json.dumps(reviews, ensure_ascii=False), encoding="utf-8")
    status = json.loads((pkg / "status_events.json").read_text(encoding="utf-8"))
    status.append({
        "event_id": "sev_fixture_rc_round2", "subject_ref": ROUND2_REF, "event_type": "approved",
        "actor": {"kind": "human", "id": "reviewer_fixture"},
        "at": "2026-11-21T18:00:00+08:00",
        "reason": "z23 review-fix 复测题批准（仅测试）",
        "supersedes_event_id": None, "evidence_refs": ["ai_review_rc_round2_v1"],
        "scope_uses": ["reserved_check"],
    })
    (pkg / "status_events.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    for name in list(manifest["files"]):
        manifest["files"][name] = hashlib.sha256((pkg / name).read_bytes()).hexdigest()
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    new_sha = hashlib.sha256((pkg / "manifest.json").read_bytes()).hexdigest()
    for entry in reg["entries"]:
        entry["package_manifest_sha256"] = new_sha
    _write_registry(env, reg["entries"])


def _row_count(db_path, table):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def test_todo_lifecycle_from_due_to_review_to_resolved(followup_case):
    """到期未作答→retest_due；独立作答后→retest_review（带原答/提示/最近独立结果）；
    判定结项后→待办消失。在途未到期不冒充逾期；无记录不发明待办。"""
    case = followup_case
    client, h = case["client"], case["h"]
    # 尚无复测与交接：不发明待办，且读取路径不建附属表 DDL
    r = _todos(case, "learner-a")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "empty" and r.json()["todos"] == []
    tables = sqlite3.connect(f"file:{case['db']}?mode=ro", uri=True).execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('coach_handovers','coach_parent_summaries')").fetchall()
    assert tables == []
    # 安排复测（3 秒后到期）：在途未到期不列
    a = _arrange(case, "learner-a", "asg_school", _future(3))
    assert a.status_code == 200, a.text
    retest_id = a.json()["retest"]["retest_id"]
    retest_ref = {"id": a.json()["assignment_ref"]["id"], "version": a.json()["assignment_ref"]["version"]}
    assert _todos(case, "learner-a").json()["state"] == "empty"
    time.sleep(3.2)
    # 到期未作答：retest_due，事实字段可辨认
    todos = _todos(case, "learner-a").json()["todos"]
    assert [t["category"] for t in todos] == ["retest_due"]
    due = todos[0]
    assert due["retest_id"] == retest_id and due["retest_decision"] is None
    assert due["objective_ref"] == case["objective"]
    assert due["anchor_assignment_ref"]["id"] == "asg_school"
    assert due["school_answer"]["answer"] == "43.2"
    assert due["hints"]["count"] == 1  # 锚定链真实提示次数
    assert due["latest_independent"] is None  # 未独立作答不冒充有独立结果
    # 学员到期独立作答（复测任务为同目标不同题族）
    learner = h("learner-a")
    opened = client.post("/api/student-today/items", json={"assignment_ref": retest_ref}, headers=learner)
    assert opened.status_code == 200, opened.text
    binding = opened.json()["binding"]
    item = {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]}
    sha = binding["content_manifest_sha256"]
    sub = client.post("/api/student-today/submit", json={
        "assignment_ref": retest_ref, "attempt_id": "att_z23_rt_1",
        "content_manifest_sha256": sha, "item": item, "answer": "60",
        "reasoning": "先算15×40=600，积再缩小10倍得60。"}, headers=learner)
    assert sub.status_code == 200 and sub.json()["result"] == "correct"
    # 最新一轮覆盖旧状态：retest_review + 最近独立结果
    todos = _todos(case, "learner-a").json()["todos"]
    assert [t["category"] for t in todos] == ["retest_review"]
    review = todos[0]
    assert review["latest_independent"] == {
        "attempt_id": "att_z23_rt_1", "result": "correct", "at": review["latest_independent"]["at"]}
    # 有独立复测作答在等判定：建议下一步固定为「先核对算理」，不套用通用文案
    assert review["suggested_next_step"] == "已有独立复测作答，请核对算理并给出判定。"
    # 教练判定结项后：待办消失
    decide = client.post("/api/student-today/coach/retests/decision", json={
        "learner_user_id": case["uid_of"]("learner-a"), "retest_id": retest_id,
        "decision": "close", "assisted": False, "reasoning_confirmed": True,
        "reasoning_note": "按0.1计数算理核对通过", "next_check_at": None}, headers=h("g1"))
    assert decide.status_code == 200, decide.text
    assert _todos(case, "learner-a").json()["state"] == "empty"


def test_todo_check_due_after_followup_decision(followup_case, env):
    """回流判定（remediate）约定的下次检查时间未到不列；到期后→check_due，
    带判定标签与约定时间。"""
    case = followup_case
    client, h = case["client"], case["h"]
    a = _arrange(case, "learner-a", "asg_school", _future(3))
    assert a.status_code == 200, a.text
    retest_id = a.json()["retest"]["retest_id"]
    retest_ref = {"id": a.json()["assignment_ref"]["id"], "version": a.json()["assignment_ref"]["version"]}
    time.sleep(3.2)
    learner = h("learner-a")
    opened = client.post("/api/student-today/items", json={"assignment_ref": retest_ref}, headers=learner)
    binding = opened.json()["binding"]
    item = {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]}
    sha = binding["content_manifest_sha256"]
    sub = client.post("/api/student-today/submit", json={
        "assignment_ref": retest_ref, "attempt_id": "att_z23_rt_1",
        "content_manifest_sha256": sha, "item": item, "answer": "60",
        "reasoning": "先算15×40=600，积再缩小10倍得60。"}, headers=learner)
    assert sub.status_code == 200, sub.text
    next_check = _future(3)
    decide = client.post("/api/student-today/coach/retests/decision", json={
        "learner_user_id": case["uid_of"]("learner-a"), "retest_id": retest_id,
        "decision": "remediate", "assisted": False, "reasoning_confirmed": False,
        "reasoning_note": "", "next_check_at": next_check}, headers=h("g1"))
    assert decide.status_code == 200, decide.text
    assert _todos(case, "learner-a").json()["state"] == "empty"  # 检查时间未到不列
    time.sleep(3.2)
    todos = _todos(case, "learner-a").json()["todos"]
    assert [t["category"] for t in todos] == ["check_due"]
    assert todos[0]["retest_decision"] == "remediate"
    assert todos[0]["retest_next_check_at"] == next_check
    assert "需补练" in todos[0]["suggested_next_step"]
    # B4：check_due 显示该轮真实独立作答，而不是「待验证」
    assert todos[0]["latest_independent"] == {
        "attempt_id": "att_z23_rt_1", "result": "correct",
        "at": todos[0]["latest_independent"]["at"]}
    # B4：判定后安排新一轮复测（到期未作答）→最新一轮覆盖旧状态，回到
    # retest_due，且不借上一轮的独立结果冒充本轮结果。
    # 题池追加一道未曝光复测题（fixture 原池已被第一轮曝光消耗）
    _swap_in_round2_item(env)
    again = _arrange(case, "learner-a", "asg_school", _future(3), item=ROUND2_REF)
    assert again.status_code == 200, again.text
    time.sleep(3.2)
    todos = _todos(case, "learner-a").json()["todos"]
    assert [t["category"] for t in todos] == ["retest_due"]
    assert todos[0]["latest_independent"] is None


def test_todo_handover_check_due(followup_case):
    """交接约定的下次检查时间未到不列；到期后→交接跟进到期（学生级至多一条），
    建议下一步＝交接里写明的计划。"""
    case = followup_case
    uid = case["uid_of"]
    r = _handover(case, "learner-a", next_step="下周一检查订正本上的小数乘法",
                  next_check_at=_future(3), owner=uid("g1"))
    assert r.status_code == 200, r.text
    assert _todos(case, "learner-a").json()["state"] == "empty"
    time.sleep(3.2)
    todos = _todos(case, "learner-a").json()["todos"]
    assert [t["category"] for t in todos] == ["handover_check_due"]
    item = todos[0]
    assert item["objective_ref"] is None  # 学生级事项，不绑定目标
    assert item["handover"]["handover_id"] == r.json()["handover"]["handover_id"]
    assert item["suggested_next_step"] == "下周一检查订正本上的小数乘法"


def test_handover_cas_prevents_silent_overwrite(followup_case):
    """并发接手核心：过期 base 409 不静默覆盖；同内容重试幂等；迟到请求不覆盖
    他人已保存的交接；append-only 回看完整。"""
    case = followup_case
    uid = case["uid_of"]
    # 空链上伪造 base：拒绝（不能凭空宣称基于某条交接）
    ghost = _handover(case, "learner-a", base="hand_nope", next_step="x")
    assert ghost.status_code == 409 and ghost.json()["detail"]["code"] == "handover_outdated"
    # g1 写第一版（未指定负责人＝诚实显示“未指定”，操作者可辨认）
    check_at = _future(86400)  # 重试会重发同一字符串：幂等按精确内容判定
    first = _handover(case, "learner-a", next_step="明天课前复述积的缩放算理",
                      next_check_at=check_at)
    assert first.status_code == 200, first.text
    h1 = first.json()["handover"]
    assert first.json()["duplicate"] is False
    assert h1["owner_user_id"] is None and h1["owner_username"] is None
    assert h1["operator_username"] == "g1"
    # 网络重试（g1 重发同一内容，含同一时间字符串）：幂等 duplicate，不加行
    retry = _handover(case, "learner-a", next_step="明天课前复述积的缩放算理",
                      next_check_at=check_at)
    assert retry.status_code == 200 and retry.json()["duplicate"] is True
    assert retry.json()["handover"]["handover_id"] == h1["handover_id"]
    # g2 基于过期视图（base=null）接手：409，g1 的交接完好
    stale = _handover(case, "learner-a", base=None, owner=uid("g2"),
                      next_step="我来接手：先约独立复测", coach="g2")
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "handover_outdated"
    assert _row_count(case["db"], "coach_handovers") == 1
    # g2 刷新后按正确 base 接手：成功，链指向 g1 的版本
    took = _handover(case, "learner-a", base=h1["handover_id"], owner=uid("g2"),
                     next_step="我来接手：先约独立复测", coach="g2")
    assert took.status_code == 200, took.text
    h2 = took.json()["handover"]
    assert took.json()["duplicate"] is False
    assert h2["parent_handover_id"] == h1["handover_id"]
    assert h2["owner_username"] == "g2" and h2["operator_username"] == "g2"
    # g2 同内容重试：幂等
    again = _handover(case, "learner-a", base=h1["handover_id"], owner=uid("g2"),
                     next_step="我来接手：先约独立复测", coach="g2")
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert again.json()["handover"]["handover_id"] == h2["handover_id"]
    # g1 迟到提交（base 已过期且内容/操作者不同）：409，不覆盖 g2 的交接
    late = _handover(case, "learner-a", base=h1["handover_id"], owner=uid("g1"),
                     next_step="g1 的迟到更新", coach="g1")
    assert late.status_code == 409 and late.json()["detail"]["code"] == "handover_outdated"
    # 回看：当前=g2 版本；历史 append-only 完整
    view = _handovers(case, "learner-a").json()
    assert view["current"]["handover_id"] == h2["handover_id"]
    assert [row["handover_id"] for row in view["history"]] == [h1["handover_id"], h2["handover_id"]]
    assert _row_count(case["db"], "coach_handovers") == 2


def test_handover_owner_and_time_validation(followup_case):
    """负责人必须是已获授权跟进该学生的真实教练（标签语义，不改权限）；
    下次检查时间必须是可解析的带时区时间；校验失败零写入。"""
    case = followup_case
    uid = case["uid_of"]
    bad_owner = _handover(case, "learner-a", owner=uid("g3"), next_step="x")
    assert bad_owner.status_code == 400
    assert bad_owner.json()["detail"]["code"] == "owner_not_authorized"
    ok = _handover(case, "learner-a", owner=uid("g2"), next_step="g2 负责跟进")
    assert ok.status_code == 200, ok.text
    bad_time = _handover(case, "learner-a", base=ok.json()["handover"]["handover_id"],
                         owner=uid("g2"), next_step="下次再查",
                         next_check_at="后天上午")
    assert bad_time.status_code == 400
    assert bad_time.json()["detail"]["code"] == "invalid_time"
    # 过去时间拒绝（沿复测 next_check 同语义：约定必须晚于当前）
    past = _handover(case, "learner-a", base=ok.json()["handover"]["handover_id"],
                     owner=uid("g2"), next_step="下次再查",
                     next_check_at="2020-01-01T00:00:00+00:00")
    assert past.status_code == 400 and past.json()["detail"]["code"] == "invalid_time"
    assert _row_count(case["db"], "coach_handovers") == 1  # 两次校验失败零写入


def test_parent_summary_confirm_stale_and_versioning(followup_case):
    """摘要确认：预填只述可回查事实；确认后可回看；新事实（交接变化）到来后
    旧快照标 stale；新确认追加版本不覆写旧版本；锚定任务不存在即拒。"""
    case = followup_case
    uid = case["uid_of"]
    # 预填：五段结构 + 工程模拟标识 + 真实事实（原答 43.2、1 次提示、无独立结果待验证）
    r = _summaries(case, "learner-a")
    assert r.status_code == 200, r.text
    body = r.json()
    prefill = body["prefill"]
    assert "【工程模拟演练】" in prefill
    assert "一、起点（校内原答）" in prefill and "43.2" in prefill and "0.72×60" in prefill
    assert "二、帮助与独立表现的区别" in prefill and "1 次提示" in prefill
    assert "三、最近独立复测状态" in prefill and "待验证" in prefill
    assert "四、未解决项" in prefill and "五、下一步" in prefill
    assert "暂未约定下一步" in prefill  # 尚无交接
    assert "仅保存供教练端回看" in prefill
    assert body["summaries"] == []
    sha0 = body["current_sha"]
    # 显式确认第一版
    confirm = _confirm(case, "learner-a", prefill)
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["duplicate"] is False
    first = confirm.json()["summary"]
    assert first["confirmed_by"] == uid("g1")
    assert first["evidence_sha256"] == sha0
    assert first["evidence_refs"]["anchor_assignment_ref"]["id"] == "asg_school"
    assert first["evidence_refs"]["handover_id"] is None
    # 网络重试：同内容同指纹同确认人→幂等
    again = _confirm(case, "learner-a", prefill)
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert _row_count(case["db"], "coach_parent_summaries") == 1
    view = _summaries(case, "learner-a").json()
    assert [s["summary_id"] for s in view["summaries"]] == [first["summary_id"]]
    assert view["summaries"][0]["stale"] is False  # 事实未变：旧确认仍然有效
    # 新事实到来：教练写入交接（下一步计划），指纹变化
    handover = _handover(case, "learner-a", next_step="家长沟通：下周固定口算练习")
    assert handover.status_code == 200, handover.text
    hid = handover.json()["handover"]["handover_id"]
    view = _summaries(case, "learner-a").json()
    assert view["current_sha"] != sha0
    assert view["summaries"][0]["stale"] is True  # 旧快照不再冒充涵盖新事实
    assert "家长沟通：下周固定口算练习" in view["prefill"]  # 预填反映最新交接
    # 确认第二版（编辑后）：追加版本，旧版本仍可回查
    second = _confirm(case, "learner-a", view["prefill"] + "\n（教练补充：口算练习每天 5 题。）")
    assert second.status_code == 200 and second.json()["duplicate"] is False
    assert second.json()["summary"]["evidence_refs"]["handover_id"] == hid
    view = _summaries(case, "learner-a").json()
    assert [s["stale"] for s in view["summaries"]] == [True, False]
    assert len({s["summary_id"] for s in view["summaries"]}) == 2
    # 锚定任务不存在：服务端派生目标直接拒（客户端不可指定 objective）
    missing = _confirm(case, "learner-a", "x", anchor="asg_nope")
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "task_not_found"
    missing_get = _summaries(case, "learner-a", anchor="asg_nope")
    assert missing_get.status_code == 404


def test_handover_and_summary_write_failure_leave_no_half_rows(followup_case):
    """附属表写失败→整事务回滚：无半条交接/摘要，台账不污染（同 Z20 retest 语义，
    sqlite 写失败由 ledger_core 包装为可重试的 503 ledger_error）；失败后重试可成功。"""
    case = followup_case
    with ledger_core.connection(str(case["db"]), write=True) as db:
        coach_followup.ensure_followup_tables(db)
        db.execute("CREATE TRIGGER handover_block BEFORE INSERT ON coach_handovers "
                   "BEGIN SELECT RAISE(ABORT, 'z23 probe'); END")
        db.execute("CREATE TRIGGER summary_block BEFORE INSERT ON coach_parent_summaries "
                   "BEGIN SELECT RAISE(ABORT, 'z23 probe'); END")
    r = _handover(case, "learner-a", next_step="x")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "ledger_error"
    s = _confirm(case, "learner-a", "模拟摘要内容")
    assert s.status_code == 503 and s.json()["detail"]["code"] == "ledger_error"
    assert _row_count(case["db"], "coach_handovers") == 0
    assert _row_count(case["db"], "coach_parent_summaries") == 0
    with ledger_core.connection(str(case["db"])) as db:
        tasks, _ = ledger_core.replay(db)
    assert not any(t["assignment_ref"]["id"].startswith("asg_retest_") for t in tasks.values())
    # 清除故障后同一请求可成功：事务已干净回滚，无残留锁或半态
    with ledger_core.connection(str(case["db"]), write=True) as db:
        db.execute("DROP TRIGGER handover_block")
    ok = _handover(case, "learner-a", next_step="失败后重试成功")
    assert ok.status_code == 200, ok.text
    assert _row_count(case["db"], "coach_handovers") == 1


def test_followup_permission_boundaries(followup_case):
    """未授权教练/学员本人/未登录拒绝；教练只见自己负责的学生；交接按学生隔离。"""
    case = followup_case
    uid = case["uid_of"]
    client, h = case["client"], case["h"]
    la, lb = uid("learner-a"), uid("learner-b")
    # g3 存在但无任何授权关系：全部拒绝
    for coach in ("g3",):
        assert client.get("/api/student-today/coach/todos", params={
            "learner_user_id": la}, headers=h(coach)).status_code == 403
        assert client.get("/api/student-today/coach/handovers", params={
            "learner_user_id": la}, headers=h(coach)).status_code == 403
        assert client.get("/api/student-today/coach/parent-summaries", params={
            "learner_user_id": la, "assignment_id": "asg_school",
            "assignment_version": 1}, headers=h(coach)).status_code == 403
        assert _handover(case, "learner-a", coach=coach).status_code == 403
        assert _confirm(case, "learner-a", "x", coach=coach).status_code == 403
    # g2 只负责 learner-a：对 learner-b 的待办/交接/摘要读写全部拒绝
    assert _todos(case, "learner-b", coach="g2").status_code == 403
    assert _handovers(case, "learner-b", coach="g2").status_code == 403
    assert _handover(case, "learner-b", coach="g2").status_code == 403
    assert _summaries(case, "learner-b", coach="g2").status_code == 403
    assert _confirm(case, "learner-b", "x", coach="g2").status_code == 403
    # 学员本人不能当教练使用这些端点
    assert _todos(case, "learner-a", coach="learner-a").status_code == 403
    assert _handover(case, "learner-a", coach="learner-a").status_code == 403
    # 未登录：401
    assert client.get("/api/student-today/coach/todos",
                      params={"learner_user_id": la}).status_code == 401
    # g1 两名学员都负责：交接按学生隔离，互不可见
    rb = _handover(case, "learner-b", next_step="B 的交接计划")
    assert rb.status_code == 200, rb.text
    ra = _handover(case, "learner-a", next_step="A 的交接计划")
    assert ra.status_code == 200, ra.text
    view_a = _handovers(case, "learner-a").json()
    view_b = _handovers(case, "learner-b").json()
    assert view_a["current"]["next_step"] == "A 的交接计划"
    assert view_b["current"]["next_step"] == "B 的交接计划"
    assert [row["handover_id"] for row in view_a["history"]] == [ra.json()["handover"]["handover_id"]]
    assert [row["handover_id"] for row in view_b["history"]] == [rb.json()["handover"]["handover_id"]]
    # 负责人标签不授予数据权限：g2 即使被指定为 learner-b 交接的负责人也被拒
    g2_as_owner = _handover(case, "learner-b", owner=uid("g2"), next_step="B 的新计划")
    assert g2_as_owner.status_code == 400
    assert g2_as_owner.json()["detail"]["code"] == "owner_not_authorized"


def test_todo_aggregate_across_students(followup_case):
    """B1：不传 learner_user_id=跨学生待办汇总。

    只有真实授权且已绑定的学员进入汇总（未绑定授权静默跳过）；条目携带
    learner_user_id/learner_username 供跨学生列表展示；授权范围决定可见性；
    既有单学生入口行为不变（含未绑定 404）。"""
    from deeptutor.multi_user.guardians import authorize_guardian
    from deeptutor.multi_user.identity import save_user

    case = followup_case
    client, h, uid = case["client"], case["h"], case["uid_of"]
    a = _arrange(case, "learner-a", "asg_school", _future(3))
    b = _arrange(case, "learner-b", "asg_b", _future(3))
    assert a.status_code == 200 and b.status_code == 200
    time.sleep(3.2)
    agg = client.get("/api/student-today/coach/todos", headers=h("g1"))
    assert agg.status_code == 200, agg.text
    body = agg.json()
    assert body["state"] == "ready"
    assert body["learner_user_id"] is None and body["student_ref"] is None
    assert len(body["todos"]) == 2
    by_learner = {item["learner_user_id"]: item for item in body["todos"]}
    assert set(by_learner) == {uid("learner-a"), uid("learner-b")}
    for item in body["todos"]:
        assert item["category"] == "retest_due"
        assert item["learner_username"] in ("learner-a", "learner-b")
    # g2 只负责 learner-a：汇总只见 learner-a 的条目
    g2 = client.get("/api/student-today/coach/todos", headers=h("g2")).json()
    assert [item["learner_username"] for item in g2["todos"]] == ["learner-a"]
    # g3 无任何授权：空汇总而非报错
    g3 = client.get("/api/student-today/coach/todos", headers=h("g3")).json()
    assert g3["state"] == "empty" and g3["todos"] == []
    # 授权但未绑定的学员静默跳过，不影响汇总
    save_user("learner-c", "fixture-unused-hash", preset="learner")
    authorize_guardian(uid("g1"), uid("learner-c"), ["assign_materials"])
    after = client.get("/api/student-today/coach/todos", headers=h("g1")).json()
    assert {item["learner_username"] for item in after["todos"]} == {"learner-a", "learner-b"}
    # 单学生入口不变：learner-c 未绑定 → 404（而非进入汇总报错路径）
    single = client.get("/api/student-today/coach/todos",
                       params={"learner_user_id": uid("learner-c")}, headers=h("g1"))
    assert single.status_code == 404
    assert single.json()["detail"]["code"] == "learner_unbound"


def test_handover_authorized_coaches_dropdown(followup_case):
    """B2：交接接口按学员反查并返回全部授权教练（authorized_coaches）。

    A（g1）能在数据源里看到 B（g2），无授权的 g3 不在列；GET 与保存响应一致。"""
    case = followup_case
    client, h, uid = case["client"], case["h"], case["uid_of"]
    r = _handovers(case, "learner-a", coach="g1")
    assert r.status_code == 200, r.text
    coaches = r.json()["authorized_coaches"]
    assert {(c["user_id"], c["username"]) for c in coaches} == {
        (uid("g1"), "g1"), (uid("g2"), "g2")}
    # 保存交接的响应同样携带（供保存后仍能渲染下拉）
    saved = _handover(case, "learner-a", next_step="交接给 g2 跟进",
                      owner=uid("g2"), coach="g1")
    assert saved.status_code == 200, saved.text
    assert {c["username"] for c in saved.json()["authorized_coaches"]} == {"g1", "g2"}
    # B 视角同数据源：g2 也能看到 g1（用于把负责人指回 A）
    r2 = _handovers(case, "learner-a", coach="g2")
    assert {c["username"] for c in r2.json()["authorized_coaches"]} == {"g1", "g2"}
    # learner-b 只有 g1 负责：下拉不含 g2/g3
    rb = _handovers(case, "learner-b", coach="g1")
    assert {c["username"] for c in rb.json()["authorized_coaches"]} == {"g1"}


def test_parent_summary_confirm_binds_expected_fingerprint(followup_case):
    """B3：确认绑定编辑时事实指纹，不把确认瞬间的新指纹盖到旧草稿上。

    期间有新事实→409 summary_facts_changed 且零写入；不传指纹=向后兼容；
    指纹匹配后确认成功并落盘该指纹；纯空白内容 400。"""
    case = followup_case
    sha0 = _summaries(case, "learner-a").json()["current_sha"]
    # 新事实：保存一条交接（指纹含 handover_id）
    saved = _handover(case, "learner-a", next_step="先补练乘法算理")
    assert saved.status_code == 200, saved.text
    sha1 = _summaries(case, "learner-a").json()["current_sha"]
    assert sha1 != sha0
    before = _row_count(case["db"], "coach_parent_summaries")
    # 用旧指纹确认：明确冲突，不静默重绑
    stale = _confirm(case, "learner-a", "旧指纹草稿", expected=sha0)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "summary_facts_changed"
    assert _row_count(case["db"], "coach_parent_summaries") == before
    # 向后兼容：不传指纹仍可确认（落盘用当前指纹）
    legacy = _confirm(case, "learner-a", "无指纹兼容确认")
    assert legacy.status_code == 200, legacy.text
    # 匹配指纹的确认成功且证据指纹即所见指纹
    ok = _confirm(case, "learner-a", "新指纹草稿", expected=sha1)
    assert ok.status_code == 200, ok.text
    assert ok.json()["summary"]["evidence_sha256"] == sha1
    # 纯空白内容拒绝
    blank = _confirm(case, "learner-a", "   ")
    assert blank.status_code == 400
    assert blank.json()["detail"]["code"] == "invalid_content"


def test_handover_and_next_step_blank_validation(followup_case):
    """空白校验：next_step/交接备注只有空白时拒绝，零写入。"""
    case = followup_case
    ok = _handover(case, "learner-a", next_step="正常交接先落一行")
    assert ok.status_code == 200, ok.text  # 首次成功写入惰性建表
    before = _row_count(case["db"], "coach_handovers")
    r = _handover(case, "learner-a", next_step="   ")
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "invalid_next_step"
    r = _handover(case, "learner-a", next_step="补练乘法算理", note="  ")
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "invalid_note"
    assert _row_count(case["db"], "coach_handovers") == before

