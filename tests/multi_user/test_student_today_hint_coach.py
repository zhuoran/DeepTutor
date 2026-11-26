"""Z17 RED→GREEN：授权教练回看学生提示（文本/层级/时间/独立掌握待验）。

真实模块挂载（learning 面）+ 真实认证 + guardians 关系。
覆盖：授权教练见何时给了什么帮助；未授权教练/学生本人调教练回看/未登录全部拒绝。
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.api.test_student_today import (
    approved_fixture,
    write_binding,
)
from tests.api.test_student_today import auth_on as auth_on
from tests.api.test_student_today import env as env

HINT_TEXT = (
    "先估计积的大致范围，再按整数乘法计算。想一想两个因数各缩放了多少倍，"
    "积应怎样缩放？最后用估算检查小数点的位置。"
)


def module_app(monkeypatch):
    from deeptutor.api import module_routes
    from deeptutor.api.router_loader import RouterLoader

    manifest = json.loads(
        (Path(__file__).parents[2] / "deeptutor" / "modules" / "manifests" / "mastery.json").read_text(encoding="utf-8")
    )
    references = {
        "deeptutor.api.routers.student_today:router",
        "deeptutor.api.routers.student_today_items:router",
        "deeptutor.api.routers.student_today_coach:router",
    }
    routes = [row for row in manifest["routes"] if row["reference"] in references]
    assert {row["reference"] for row in routes} == references
    monkeypatch.setattr(module_routes, "manifests", lambda: {"mastery": {"routes": routes}})
    monkeypatch.setattr(module_routes, "module_enabled", lambda _: True)
    application = FastAPI()
    module_routes.mount_module_routes(application, RouterLoader(application))
    return application


@pytest.fixture()
def coach_hint_case(env, mu_isolated_root, auth_on, monkeypatch, tmp_path):
    """学生 A 已错答并点过提示；g1 为授权教练，g2 无授权。"""
    from deeptutor.api.routers import student_today_items
    from deeptutor.multi_user.guardians import authorize_guardian
    from deeptutor.multi_user.identity import load_users, save_user

    approved_fixture(env, None, auth_on, tmp_path)
    save_user("anchor-admin", "fixture-unused-hash", role="admin")
    save_user("g1", "fixture-unused-hash", role="user")
    save_user("g2", "fixture-unused-hash", role="user")
    save_user("learner-a", "fixture-unused-hash", preset="learner")

    def uid_of(username: str) -> str:
        return str(load_users()[username]["id"])

    authorize_guardian(uid_of("g1"), uid_of("learner-a"), ["assign_materials"])
    # approved_fixture 内部固定绑定 u_a→stu_A；替换为 learner 账号（绑定双向唯一）
    write_binding(env, [(uid_of("learner-a"), "stu_A")])

    # 学生（learner 身份）错答 + 点提示：走真实 items 路由（不经模块挂载，专注教练侧行为）
    student_app = FastAPI()
    student_app.include_router(student_today_items.router, prefix="/api")
    sc = TestClient(student_app)
    h = {"Authorization": "Bearer " + auth_on("a", uid_of("learner-a"))}
    opened = sc.post("/api/student-today/items", json={"assignment_ref": {"id": "asg_fix", "version": 1}}, headers=h)
    assert opened.status_code == 200, opened.text
    binding = opened.json()["binding"]
    item = {"id": binding["item_ref"]["id"], "version": binding["item_ref"]["version"]}
    sha = binding["content_manifest_sha256"]
    sub = sc.post("/api/student-today/submit", json={
        "assignment_ref": {"id": "asg_fix", "version": 1}, "answer": "1.23",
        "attempt_id": "att_hint_1", "content_manifest_sha256": sha, "item": item}, headers=h)
    assert sub.status_code == 200, sub.text
    created = sc.post("/api/student-today/hint", json={
        "assignment_ref": {"id": "asg_fix", "version": 1}, "item": item,
        "content_manifest_sha256": sha}, headers=h).json()["hint"]

    client = TestClient(module_app(monkeypatch))
    return {
        "client": client,
        "params": {"assignment_id": "asg_fix", "assignment_version": 1},
        "created": created, "item": item, "sha": sha,
        "g1": {"Authorization": "Bearer " + auth_on("g1", uid_of("g1"))},
        "g2": {"Authorization": "Bearer " + auth_on("g2", uid_of("g2"))},
        "learner": {"Authorization": "Bearer " + auth_on("a", uid_of("learner-a"))},
    }


def test_coach_review_shows_hint_text_level_time_and_pending(coach_hint_case):
    case = coach_hint_case
    r = case["client"].get("/api/student-today/coach/answers", params=case["params"], headers=case["g1"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["independent_mastery_pending"] is True
    assert len(body["hints"]) == 1
    hint = body["hints"][0]
    assert hint["intervention_id"] == case["created"]["intervention_id"]
    assert hint["text"] == HINT_TEXT
    assert hint["level"] == 1 and hint["hint_version"] == 1
    assert hint["at"] == case["created"]["at"]
    assert hint["item_ref"] == case["item"]
    assert hint["content_manifest_sha256"] == case["sha"]
    assert hint["trigger"] == "student_requested_hint_v1"


def test_coach_review_keeps_school_original_answer(coach_hint_case):
    """教练回看同时保留校内原答区（answers 键仍在），不把原答泄到学生端。"""
    case = coach_hint_case
    r = case["client"].get("/api/student-today/coach/answers", params=case["params"], headers=case["g1"])
    assert r.status_code == 200
    assert "answers" in r.json() and r.json()["answers"] == []


def test_unauthorized_coach_student_and_anonymous_rejected(coach_hint_case):
    case = coach_hint_case
    client, params = case["client"], case["params"]
    assert client.get("/api/student-today/coach/answers", params=params, headers=case["g2"]).status_code == 403
    assert client.get("/api/student-today/coach/answers", params=params, headers=case["learner"]).status_code == 403
    assert client.get("/api/student-today/coach/answers", params=params).status_code == 401
