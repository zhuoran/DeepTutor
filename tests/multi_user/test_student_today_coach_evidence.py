"""Z19 GREEN：教练跨会话学习证据（同目标多任务聚合、排除对照、鉴权边界、诚实空记录）。

真实模块挂载（learning 面）+ 真实认证 + guardians 关系 + 真实学生作答/提示流。
覆盖：同学生同目标两笔任务（其一含校内原答）跨会话聚合；另一目标与另一学生被排除；
草稿锚定诚实 404；未授权教练/学生本人/未登录拒绝；跨应用实例（等价跨登录）持久；
coach_review 双键（学生+任务）防同 assignment_ref 跨学生碰撞。
"""
from __future__ import annotations

import csv
import hashlib
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.api.test_student_today import (
    PKG_SAMPLE,
    _digest_of,
    _write_registry,
    approved_fixture,
    seed_ledger,
    write_binding,
)
from tests.api.test_student_today import auth_on as auth_on
from tests.api.test_student_today import env as env
from tests.multi_user.test_student_today_hint_coach import module_app

HINT_TEXT = (
    "先估计积的大致范围，再按整数乘法计算。想一想两个因数各缩放了多少倍，"
    "积应怎样缩放？最后用估算检查小数点的位置。"
)


@pytest.fixture()
def evidence_case(env, mu_isolated_root, auth_on, monkeypatch, tmp_path):
    """同学生同目标两笔任务（asg_school 含校内原答，asg_fix 无原答）；
    asg_other=另一目标、stu_B/asg_b=另一学生、asg_draft=草稿锚定，全部为排除/拒绝对照。"""
    from deeptutor.api.routers import student_today_items
    from deeptutor.multi_user.guardians import authorize_guardian
    from deeptutor.multi_user.identity import load_users, save_user

    with (PKG_SAMPLE / "items.csv").open() as f:
        objective = json.loads(next(csv.DictReader(f))["objective_refs"])[0]
    approved_fixture(env, None, auth_on, tmp_path, objective=objective)
    # 第二笔同目标任务：保持草稿，走真实 record_answer 确认原答并下发
    seed_ledger(env["db"], "stu_A", ["asg_school"], objective=objective, issue=False)
    # 对照：同学生另一目标 / 另一学生同目标 / 同目标但未下发的草稿
    seed_ledger(env["db"], "stu_A", ["asg_other"], objective={"id": "obj_fixture_other", "version": 1})
    seed_ledger(env["db"], "stu_B", ["asg_b"], objective=objective)
    seed_ledger(env["db"], "stu_A", ["asg_draft"], objective=objective, issue=False)
    # 学生真实作答需要注册表里有可打开的内容包（两任务共用同一工程夹具包）
    pkg = tmp_path / "fixture_pkg"
    manifest_sha = hashlib.sha256((pkg / "manifest.json").read_bytes()).hexdigest()
    _write_registry(env, [
        {"assignment_ref": "asg_fix", "task_digest": _digest_of(env["db"], "stu_A", "asg_fix"),
         "package_root": str(pkg), "package_manifest_sha256": manifest_sha, "engineering_fixture": True},
        {"assignment_ref": "asg_school", "task_digest": _digest_of(env["db"], "stu_A", "asg_school"),
         "package_root": str(pkg), "package_manifest_sha256": manifest_sha, "engineering_fixture": True},
    ])

    save_user("anchor-admin", "fixture-unused-hash", role="admin")
    save_user("g1", "fixture-unused-hash", role="user")
    save_user("g2", "fixture-unused-hash", role="user")
    save_user("learner-a", "fixture-unused-hash", preset="learner")
    save_user("learner-b", "fixture-unused-hash", preset="learner")
    save_user("learner-c", "fixture-unused-hash", preset="learner")

    def uid_of(username: str) -> str:
        return str(load_users()[username]["id"])

    authorize_guardian(uid_of("g1"), uid_of("learner-a"), ["assign_materials"])
    # learner-b 绑定另一学生但 g1 未授权：跨学生对照 + 未授权对照共用
    write_binding(env, [(uid_of("learner-a"), "stu_A"), (uid_of("learner-b"), "stu_B")])

    client = TestClient(module_app(monkeypatch))

    # 教练在草稿任务上确认校内原答（真实 record_answer：落表+事件+下发同一事务）
    record = client.post(
        "/api/student-today/coach/answers",
        json={
            "student_ref": {"id": "stu_A", "version": 0},
            "assignment_ref": {"id": "asg_school", "version": 1},
            "objective_ref": objective,
            "stem": "0.72×60=____（校内卷）",
            "answer": "43.2",
            "grading_note": "先按 72×60 算，再点两位小数",
        },
        headers={"Authorization": "Bearer " + auth_on("g1", uid_of("g1"))},
    )
    assert record.status_code == 200, record.text
    answer_ref = record.json()["answer_ref"]

    # 学生真实流（learner 身份）：asg_school 错答→提示→订正自检；asg_fix 错答→提示
    student_app = FastAPI()
    student_app.include_router(student_today_items.router, prefix="/api")
    sc = TestClient(student_app)
    h = {"Authorization": "Bearer " + auth_on("a", uid_of("learner-a"))}

    def flow(ref_id: str, answers: list[dict], with_hint: bool):
        opened = sc.post("/api/student-today/items",
                         json={"assignment_ref": {"id": ref_id, "version": 1}}, headers=h)
        assert opened.status_code == 200, opened.text
        binding = opened.json()["binding"]
        item = {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]}
        sha = binding["content_manifest_sha256"]
        for i, spec in enumerate(answers, start=1):
            sub = sc.post("/api/student-today/submit", json={
                "assignment_ref": {"id": ref_id, "version": 1},
                "attempt_id": f"att_{ref_id}_{i}",
                "content_manifest_sha256": sha,
                "item": item,
                **spec,
            }, headers=h)
            assert sub.status_code == 200, sub.text
        hint = None
        if with_hint:
            created = sc.post("/api/student-today/hint", json={
                "assignment_ref": {"id": ref_id, "version": 1}, "item": item,
                "content_manifest_sha256": sha}, headers=h)
            assert created.status_code == 200, created.text
            hint = created.json()["hint"]
        return item, sha, hint

    school_item, _, school_hint = flow("asg_school", [
        {"answer": "1.23"},
        {"answer": "43.2", "correction_reason": "积的小数点位置点错了", "self_check": "用估算 0.7×60≈42 复核过"},
    ], with_hint=True)
    fix_item, _, fix_hint = flow("asg_fix", [{"answer": "9.99"}], with_hint=True)

    return {
        "client": client,
        "student_client": sc,
        "objective": objective,
        "uid_of": uid_of,
        "answer_ref": answer_ref,
        "school_item": school_item,
        "school_hint": school_hint,
        "fix_item": fix_item,
        "fix_hint": fix_hint,
        "params": {"learner_user_id": uid_of("learner-a"),
                   "assignment_id": "asg_school", "assignment_version": 1},
        "g1": {"Authorization": "Bearer " + auth_on("g1", uid_of("g1"))},
        "g2": {"Authorization": "Bearer " + auth_on("g2", uid_of("g2"))},
        "learner": {"Authorization": "Bearer " + auth_on("a", uid_of("learner-a"))},
    }


def test_evidence_aggregates_same_student_same_objective_tasks(evidence_case):
    case = evidence_case
    r = case["client"].get("/api/student-today/coach/evidence", params=case["params"], headers=case["g1"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["learner_user_id"] == case["uid_of"]("learner-a")
    assert body["student_ref"] == {"id": "stu_A", "version": 0}
    assert body["objective_ref"] == case["objective"]
    assert body["independent_mastery_pending"] is True
    assert body["next_step"] == "核对算理与自检，再安排独立复测。"
    assert body["engineering_simulation"] is True
    ids = [t["assignment_ref"]["id"] for t in body["tasks"]]
    # 同学生同目标两笔任务都在，按创建时间（并列时按任务键）稳定排序
    assert ids == ["asg_fix", "asg_school"]
    by_id = {t["assignment_ref"]["id"]: t for t in body["tasks"]}
    assert all(t["created_at"] == by_id["asg_fix"]["created_at"] for t in body["tasks"])
    # 校内原答 + 作答 + 提示 + 订正/自检，来源与归属任务可分辨
    school = by_id["asg_school"]
    assert school["status"] == "in_progress"  # 学生提交后 issued→in_progress（首次作答）
    assert len(school["school_answers"]) == 1
    recorded = school["school_answers"][0]
    assert recorded["answer_ref"] == case["answer_ref"]
    assert recorded["stem"] == "0.72×60=____（校内卷）"
    assert recorded["answer"] == "43.2"
    assert recorded["grading_note"] == "先按 72×60 算，再点两位小数"
    assert recorded["objective_ref"] == case["objective"]
    assert recorded["assignment_ref"] == {"id": "asg_school", "version": 1}
    assert recorded["created_at"]
    assert [a["answer"] for a in school["attempts"]] == ["1.23", "43.2"]
    assert school["attempts"][0]["correction_reason"] is None
    assert school["attempts"][1]["correction_reason"] == "积的小数点位置点错了"
    assert school["attempts"][1]["self_check"] == "用估算 0.7×60≈42 复核过"
    assert school["attempts"][0]["at"] <= school["attempts"][1]["at"]
    assert [hint["intervention_id"] for hint in school["hints"]] == [case["school_hint"]["intervention_id"]]
    assert school["hints"][0]["text"] == HINT_TEXT
    assert school["hints"][0]["level"] == 1 and school["hints"][0]["trigger"] == "student_requested_hint_v1"
    # 第二笔任务：无原答时诚实显示空，作答与提示仍可见（无提示的正确≠独立证据，待验恒真）
    fix = by_id["asg_fix"]
    assert fix["school_answers"] == []
    assert [a["answer"] for a in fix["attempts"]] == ["9.99"]
    assert [hint["intervention_id"] for hint in fix["hints"]] == [case["fix_hint"]["intervention_id"]]


def test_evidence_excludes_other_objective_and_other_student(evidence_case):
    case = evidence_case
    body = case["client"].get("/api/student-today/coach/evidence", params=case["params"], headers=case["g1"]).json()
    ids = [t["assignment_ref"]["id"] for t in body["tasks"]]
    assert "asg_other" not in ids  # 另一目标不混入
    assert "asg_b" not in ids      # 另一学生不混入
    assert "asg_draft" not in ids  # 未下发的草稿不算学习证据
    # 锚定另一目标任务时，仅返回该目标下的任务
    other = case["client"].get("/api/student-today/coach/evidence", params={
        "learner_user_id": case["uid_of"]("learner-a"),
        "assignment_id": "asg_other", "assignment_version": 1}, headers=case["g1"])
    assert other.status_code == 200, other.text
    assert [t["assignment_ref"]["id"] for t in other.json()["tasks"]] == ["asg_other"]
    assert other.json()["objective_ref"] == {"id": "obj_fixture_other", "version": 1}


def test_evidence_rejects_unauthorized_callers(evidence_case):
    case = evidence_case
    client, params = case["client"], case["params"]
    assert client.get("/api/student-today/coach/evidence", params=params, headers=case["g2"]).status_code == 403
    assert client.get("/api/student-today/coach/evidence", params=params, headers=case["learner"]).status_code == 403
    assert client.get("/api/student-today/coach/evidence", params=params).status_code == 401
    # 授权教练查未负责的学员：鉴权先行拒绝
    not_mine = dict(params, learner_user_id=case["uid_of"]("learner-b"))
    assert client.get("/api/student-today/coach/evidence", params=not_mine, headers=case["g1"]).status_code == 403
    # 已授权但未绑定学生的学员：诚实 404，不编造空证据
    from deeptutor.multi_user.guardians import authorize_guardian
    authorize_guardian(case["uid_of"]("g1"), case["uid_of"]("learner-c"), ["assign_materials"])
    unbound = dict(params, learner_user_id=case["uid_of"]("learner-c"))
    resp = client.get("/api/student-today/coach/evidence", params=unbound, headers=case["g1"])
    assert resp.status_code == 404
    assert resp.json()["detail"]["code"] == "learner_unbound"


def test_evidence_anchor_draft_or_missing_404(evidence_case):
    case = evidence_case
    client, g1 = case["client"], case["g1"]
    base = {"learner_user_id": case["uid_of"]("learner-a"), "assignment_version": 1}
    missing = client.get("/api/student-today/coach/evidence",
                         params=dict(base, assignment_id="asg_missing"), headers=g1)
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "task_not_found"
    draft = client.get("/api/student-today/coach/evidence",
                       params=dict(base, assignment_id="asg_draft"), headers=g1)
    assert draft.status_code == 404 and draft.json()["detail"]["code"] == "task_not_found"


def test_evidence_persists_across_app_instance_and_logins(evidence_case, auth_on, monkeypatch):
    """台账即事实源：换应用实例、换新签发的登录令牌，证据一致可回看（跨登录持久）。"""
    case = evidence_case
    first = case["client"].get("/api/student-today/coach/evidence", params=case["params"], headers=case["g1"])
    assert first.status_code == 200
    fresh_client = TestClient(module_app(monkeypatch))
    fresh_g1 = {"Authorization": "Bearer " + auth_on("g1", case["uid_of"]("g1"))}
    second = fresh_client.get("/api/student-today/coach/evidence", params=case["params"], headers=fresh_g1)
    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    # 学生侧重新登录后，原任务回看不受教练证据端点影响
    from deeptutor.api.routers import student_today_items
    student_app = FastAPI()
    student_app.include_router(student_today_items.router, prefix="/api")
    fresh_learner = {"Authorization": "Bearer " + auth_on("a", case["uid_of"]("learner-a"))}
    review = TestClient(student_app).get("/api/student-today/review",
        params={"assignment_id": "asg_school", "assignment_version": 1}, headers=fresh_learner)
    assert review.status_code == 200, review.text
    body = review.json()
    assert body["independent_mastery_pending"] is True
    assert [a["answer"] for a in body["attempts"]] == ["1.23", "43.2"]
    assert body["attempts"][1]["correction_reason"] == "积的小数点位置点错了"
    assert [hint["text"] for hint in body["hints"]] == [HINT_TEXT]


def test_coach_review_double_keyed_by_student(evidence_case):
    """页面显式传学生：同 assignment_ref 只锚定该学生的任务；老调用不传仍兼容。"""
    case = evidence_case
    client, g1, g2 = case["client"], case["g1"], case["g2"]
    base = {"assignment_id": "asg_school", "assignment_version": 1}
    legacy = client.get("/api/student-today/coach/answers", params=base, headers=g1)
    assert legacy.status_code == 200 and legacy.json()["answers"]  # 老调用兼容
    scoped = client.get("/api/student-today/coach/answers",
                        params=dict(base, student_ref_id="stu_A"), headers=g1)
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["answers"][0]["answer_ref"] == case["answer_ref"]
    assert [hint["intervention_id"] for hint in scoped.json()["hints"]] == [case["school_hint"]["intervention_id"]]
    # 学生键指向没有该任务的学生：按双键找不到 → 404（而非张冠李戴）
    wrong_student = client.get("/api/student-today/coach/answers",
                               params=dict(base, student_ref_id="stu_B"), headers=g1)
    assert wrong_student.status_code == 404
    # 学生键指向另一学生的真实任务：授权范围未覆盖 → 403
    other = client.get("/api/student-today/coach/answers",
                       params={"assignment_id": "asg_b", "assignment_version": 1, "student_ref_id": "stu_B"},
                       headers=g1)
    assert other.status_code == 403
    assert client.get("/api/student-today/coach/answers",
                      params=dict(base, student_ref_id="stu_A"), headers=g2).status_code == 403
