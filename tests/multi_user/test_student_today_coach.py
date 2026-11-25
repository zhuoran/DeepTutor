"""Z15 RED→GREEN：教练为本人负责的模拟学生录入校内原答并确认草稿下发。

全部走真实模块挂载（module_routes + learning 面）与真实认证。
覆盖：授权教练正常路径、旧任务回看回链、B（另一教练/学生）越权 403/404、
目标或版本错配 409、同编号重复确认幂等、中途失败无半条记录。
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from deeptutor.student_today import ledger_core
from tests.api.test_student_today import _task_created, _write_registry, write_binding
from tests.api.test_student_today import auth_on as auth_on
from tests.api.test_student_today import env as env

COACH_ITEM = {
    "stem": "一本故事书 6.8 元，买 3 本要多少元？（校内卷第 4 题）",
    "answer": "20.4",
    "grading_note": "按 6.8×3 列式即可；末位对齐错误按 2.04/68 判错。",
}


def module_app(monkeypatch):
    from deeptutor.api import module_routes
    from deeptutor.api.router_loader import RouterLoader

    manifest = json.loads(
        (Path(__file__).parents[2] / "deeptutor/modules/manifests/mastery.json").read_text()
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
def coach_case(env, mu_isolated_root, auth_on, monkeypatch):
    """真实多用户库：教练 g1 负责学生 A（u_a→stu_A），教练 g2 无授权；含一条 A 的草稿任务。"""
    from deeptutor.multi_user.guardians import authorize_guardian
    from deeptutor.multi_user.identity import save_user

    save_user("anchor-admin", "fixture-unused-hash", role="admin")  # 占位首用户，避免后续用户被误判为 admin
    save_user("g1", "fixture-unused-hash", role="user")
    save_user("g2", "fixture-unused-hash", role="user")
    save_user("learner-a", "fixture-unused-hash", preset="learner")
    save_user("learner-b", "fixture-unused-hash", preset="learner")
    authorize_guardian(
        _uid_of(mu_isolated_root, "g1"),
        _uid_of(mu_isolated_root, "learner-a"),
        ["assign_materials"],
    )
    write_binding(env, [
        (_uid_of(mu_isolated_root, "learner-a"), "stu_A"),
        (_uid_of(mu_isolated_root, "learner-b"), "stu_B"),
    ])
    # A 的草稿任务（v1，未下发）
    ledger_core.append_event(
        str(env["db"]),
        _task_created("stu_A", "asg_coach", [{"id": "pep_g5u_p8_ex2", "version": 1}]),
    )
    _write_registry(env, [])
    client = TestClient(module_app(monkeypatch))
    return {
        "client": client,
        "g1": {"Authorization": "Bearer " + auth_on("g1", _uid_of(mu_isolated_root, "g1"))},
        "g1_id": _uid_of(mu_isolated_root, "g1"),
        "g2": {"Authorization": "Bearer " + auth_on("g2", _uid_of(mu_isolated_root, "g2"))},
        "a": {"Authorization": "Bearer " + auth_on("a", _uid_of(mu_isolated_root, "learner-a"))},
        "b": {"Authorization": "Bearer " + auth_on("b", _uid_of(mu_isolated_root, "learner-b"))},
    }


def _uid_of(mu_isolated_root, username: str) -> str:
    from deeptutor.multi_user.identity import load_users

    return str(load_users()[username]["id"])


def _record_payload(ref="asg_coach", version=1, **over):
    body = {
        "student_ref": {"id": "stu_A", "version": 0},
        "assignment_ref": {"id": ref, "version": version},
        "objective_ref": {"id": "obj_demo", "version": 1},
        "stem": COACH_ITEM["stem"],
        "answer": COACH_ITEM["answer"],
        "grading_note": COACH_ITEM["grading_note"],
    }
    body.update(over)
    return body


def _record(client, headers, **over):
    return client.post(
        "/api/student-today/coach/answers", json=_record_payload(**over), headers=headers
    )


def _coach_review(client, headers, ref="asg_coach", version=1):
    return client.get(
        "/api/student-today/coach/answers",
        params={"assignment_id": ref, "assignment_version": version},
        headers=headers,
    )


# ---------- 授权正常路径 ----------

def test_authorized_coach_records_and_confirms_in_one_call(coach_case, env):
    c = coach_case
    r = _record(c["client"], c["g1"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["answer_ref"].startswith("coachans_")
    assert body["answer_sha256"]
    assert body["confirmed"] is True
    # 草稿在同一事务内被下发
    task = ledger_core.read_tasks(str(env["db"]))[("stu_A", "asg_coach", 1)]
    assert task["status"] == "issued"
    assert all(event["actor"]["id"] == c["g1_id"] for event in task["events"][-2:])
    # 回看：从任务能追溯到被确认的原答版本
    rr = _coach_review(c["client"], c["g1"])
    assert rr.status_code == 200
    entry = rr.json()["answers"][0]
    assert entry["answer_ref"] == body["answer_ref"]
    assert entry["answer_sha256"] == body["answer_sha256"]
    assert entry["stem"] == COACH_ITEM["stem"]
    assert entry["assignment_ref"]["id"] == "asg_coach"
    # 学生现在能看到该任务（issued 可见）
    sr = c["client"].get("/api/student-today/tasks", headers=c["a"])
    assert "asg_coach" in json.dumps(sr.json())


def test_coach_review_old_task_links_back(coach_case, env):
    c = coach_case
    first = _record(c["client"], c["g1"]).json()
    # 第二次读（模拟“旧任务回看”）：仍能按任务拿回原答，且内容未被改
    rr = _coach_review(c["client"], c["g1"])
    assert rr.json()["answers"][0]["answer_ref"] == first["answer_ref"]
    assert rr.json()["answers"][0]["answer"] == COACH_ITEM["answer"]


# ---------- 越权 ----------

def test_second_coach_cannot_read_or_write(coach_case):
    c = coach_case
    assert _record(c["client"], c["g2"]).status_code == 403
    assert _coach_review(c["client"], c["g2"]).status_code == 403


def test_learner_cannot_use_coach_endpoint(coach_case):
    c = coach_case
    assert _record(c["client"], c["a"]).status_code == 403
    assert _coach_review(c["client"], c["a"]).status_code == 403


def test_coach_cannot_record_or_review_other_student(coach_case, env):
    c = coach_case
    ledger_core.append_event(
        str(env["db"]), _task_created("stu_B", "asg_coach_b", [{"id": "pep_g5u_p8_ex2", "version": 1}]),
    )
    r = _record(c["client"], c["g1"], ref="asg_coach_b", student_ref={"id": "stu_B", "version": 0})
    assert r.status_code == 403
    assert _coach_review(c["client"], c["g1"], "asg_coach_b").status_code == 403


@pytest.mark.parametrize("next_id,next_version", [("asg_next", 1), ("asg_coach", 2)])
def test_same_objective_keeps_distinct_task_evidence(coach_case, env, next_id, next_version):
    c = coach_case
    first = _record(c["client"], c["g1"]).json()
    task = _task_created("stu_A", next_id, [{"id": "pep_g5u_p8_ex2", "version": 1}])
    task["event_id"] += f"_v{next_version}"
    task["assignment_ref"]["version"] = next_version
    ledger_core.append_event(str(env["db"]), task)
    assert _coach_review(c["client"], c["g1"], next_id, next_version).json()["answers"] == []
    second = _record(c["client"], c["g1"], ref=next_id, version=next_version).json()
    assert second["answer_ref"] != first["answer_ref"]
    assert [a["answer_ref"] for a in _coach_review(c["client"], c["g1"]).json()["answers"]] == [first["answer_ref"]]
    review = _coach_review(c["client"], c["g1"], next_id, next_version).json()
    assert [a["answer_ref"] for a in review["answers"]] == [second["answer_ref"]]


# ---------- 校验与错配 ----------

def test_wrong_objective_rejected(coach_case):
    c = coach_case
    r = _record(c["client"], c["g1"], objective_ref={"id": "obj_other", "version": 1})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "objective_mismatch"


def test_wrong_task_version_rejected(coach_case):
    c = coach_case
    r = _record(c["client"], c["g1"], version=2)
    assert r.status_code == 404


def test_missing_task_rejected(coach_case):
    c = coach_case
    r = _record(c["client"], c["g1"], ref="asg_ghost")
    assert r.status_code == 404


def test_issued_task_rejects_new_content_but_repeats_idempotently(coach_case):
    c = coach_case
    assert _record(c["client"], c["g1"]).status_code == 200
    # 已下发：同内容重复 → 幂等返回原记录（不产生第二条）
    repeat = _record(c["client"], c["g1"])
    assert repeat.status_code == 200 and repeat.json()["duplicate"] is True
    # 已下发：不同内容 → 拒绝
    changed = _record(c["client"], c["g1"], answer="2.04", grading_note="另一份原答")
    assert changed.status_code == 409
    assert changed.json()["detail"]["code"] == "task_not_draft"


# ---------- 幂等与原子性 ----------

def test_duplicate_submission_idempotent(coach_case):
    c = coach_case
    r1 = _record(c["client"], c["g1"])
    assert r1.status_code == 200
    r2 = _record(c["client"], c["g1"])
    assert r2.status_code == 200
    assert r2.json()["answer_ref"] == r1.json()["answer_ref"]
    assert r2.json()["duplicate"] is True


def test_midway_failure_leaves_no_half_record(coach_case, env, monkeypatch):
    """写入中途失败（下发校验抛错）→ 台账与原答表都不留半条记录。"""
    c = coach_case
    from deeptutor.api.routers import student_today_coach as mod

    def boom(*a, **k):
        raise RuntimeError("simulated midway failure")

    monkeypatch.setattr(mod, "_issue_draft_task", boom)
    r = _record(c["client"], c["g1"])
    assert r.status_code == 500
    # 台账无新事件（只有原 task_created）
    import sqlite3

    con = sqlite3.connect(str(env["db"]))
    events = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    con.close()
    assert events == 1
    rr = _coach_review(c["client"], c["g1"])
    assert rr.json()["answers"] == []


# ---------- 教练任务列表（Z16） ----------

def test_coach_tasks_returns_only_target_learner_draft_and_confirmed(coach_case, env, mu_isolated_root):
    c = coach_case
    # B 的任务不应出现在 A 的列表中
    ledger_core.append_event(
        str(env["db"]),
        _task_created("stu_B", "asg_coach_b", [{"id": "pep_g5u_p8_ex2", "version": 1}]),
    )
    # A 的第二条任务：直接下发但无 coach_answer，不应返回
    no_ans = _task_created("stu_A", "asg_no_ans", [{"id": "pep_g5u_p8_ex2", "version": 1}])
    ledger_core.append_event(str(env["db"]), no_ans)
    tasks = ledger_core.read_tasks(str(env["db"]))
    ledger_core.append_event(
        str(env["db"]),
        {
            "schema_version": 1,
            "event_id": "ev_issue_no_ans",
            "student_id": "stu_A",
            "assignment_ref": {"id": "asg_no_ans", "version": 1},
            "at": "2026-11-25T10:00:00+00:00",
            "actor": {"kind": "human", "id": c["g1_id"]},
            "event_type": "state_changed",
            "payload": {
                "from_status": "draft",
                "to_status": "issued",
                "reason": "issued without coach answer",
                "approved_task_digest": tasks[("stu_A", "asg_no_ans", 1)]["task_digest"],
            },
        },
    )
    # A 的第三条任务：有已确认原答，应返回
    third = _task_created("stu_A", "asg_done", [{"id": "pep_g5u_p8_ex2", "version": 1}])
    ledger_core.append_event(str(env["db"]), third)
    assert _record(c["client"], c["g1"], ref="asg_done").status_code == 200

    uid_a = _uid_of(mu_isolated_root, "learner-a")
    r = c["client"].get(
        "/api/student-today/coach/tasks",
        params={"learner_user_id": uid_a},
        headers=c["g1"],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "ready"
    assert body["engineering_simulation"] is True
    assert body["student_ref"] == {"id": "stu_A", "version": 0}
    ids = [(t["assignment_ref"]["id"], t["status"], t["has_coach_answer"], t["display_index"]) for t in body["tasks"]]
    assert ids == [
        ("asg_coach", "draft", False, 1),
        ("asg_done", "issued", True, 2),
    ]
    for item in body["tasks"]:
        assert item["student_ref"] == {"id": "stu_A", "version": 0}
        assert item["objective_ref"] == {"id": "obj_demo", "version": 1}


def test_coach_tasks_permission_boundaries(coach_case, mu_isolated_root):
    from deeptutor.multi_user.guardians import authorize_guardian

    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    uid_b = _uid_of(mu_isolated_root, "learner-b")
    # 仅 view_reports 无 assign_materials
    authorize_guardian(c["g1_id"], uid_b, ["view_reports"])

    assert c["client"].get("/api/student-today/coach/tasks", params={"learner_user_id": uid_a}).status_code == 401
    assert c["client"].get("/api/student-today/coach/tasks", params={"learner_user_id": uid_a}, headers=c["g2"]).status_code == 403
    assert c["client"].get("/api/student-today/coach/tasks", params={"learner_user_id": uid_a}, headers=c["a"]).status_code == 403
    assert c["client"].get("/api/student-today/coach/tasks", params={"learner_user_id": uid_b}, headers=c["g1"]).status_code == 403
    response = c["client"].get(
        "/api/student-today/coach/tasks",
        params={"learner_user_id": c["g1_id"]},
        headers=c["g1"],
    )
    assert response.status_code == 403


def test_coach_tasks_empty_for_bound_learner_without_tasks(coach_case, mu_isolated_root):
    from deeptutor.multi_user.guardians import authorize_guardian

    c = coach_case
    uid_b = _uid_of(mu_isolated_root, "learner-b")
    authorize_guardian(c["g1_id"], uid_b, ["assign_materials"])

    r = c["client"].get(
        "/api/student-today/coach/tasks",
        params={"learner_user_id": uid_b},
        headers=c["g1"],
    )
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "empty"
    assert body["student_ref"] == {"id": "stu_B", "version": 0}
    assert body["tasks"] == []


def test_coach_tasks_unbound_learner(coach_case, mu_isolated_root):
    from deeptutor.multi_user.guardians import authorize_guardian
    from deeptutor.multi_user.identity import save_user

    c = coach_case
    save_user("learner-c", "fixture-unused-hash", preset="learner")
    uid_c = _uid_of(mu_isolated_root, "learner-c")
    authorize_guardian(c["g1_id"], uid_c, ["assign_materials"])

    r = c["client"].get(
        "/api/student-today/coach/tasks",
        params={"learner_user_id": uid_c},
        headers=c["g1"],
    )
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "unbound"
    assert body["student_ref"] is None
    assert body["tasks"] == []
