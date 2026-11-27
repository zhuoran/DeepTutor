"""Z21 回归：教练照片识别与人工确认。

真实模块挂载 + 真实 SQLite + 真实认证 + 真实 Pillow 裁剪；视觉调用仅在
_call_vision_model 边界注入（真实网关调用在 3783 隔离部署验收），其余全走真实代码。

覆盖：上传→识别→人工纠错→确认→回看闭环、失败行保资料/可重试/手录兜底、
学生与越权教练隔离、伪图/超限/坏选区服务端拒绝、识别不动台账、
回链失败无半条原答、重登后回看、重复确认幂等。
"""
from __future__ import annotations

import base64
import io
import json

import pytest

from deeptutor.student_today import ledger_core, photo_intake
from tests.api.test_student_today import _task_created
from tests.api.test_student_today import auth_on as auth_on
from tests.api.test_student_today import env as env
from tests.multi_user.test_student_today_coach import (
    COACH_ITEM,
    _record,
    _record_payload,
    _uid_of,
    coach_case,
    module_app,
)

# 全框选：整图一道题
RECT_FULL = [0.0, 0.0, 1.0, 1.0]

_TRANSCRIPTION = json.dumps({
    "stem": "4. 一本故事书 6.8 元，买 3 本要多少元？",
    "answer": "6.8×3=20.4（元）",
    "grading_note": "√",
    "flags": {"low_confidence": False, "answer_unclear": False,
              "missing_student_work": False, "notes": ""},
}, ensure_ascii=False)


def _assignment_png() -> bytes:
    """工程模拟作业图：印刷题面 + 手写计算 + 教师批阅（真实 PNG，非 mock 声明）。"""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (320, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.text((10, 12), "4. 一本故事书 6.8 元，买 3 本要多少元？", fill="black")
    draw.text((40, 70), "6.8×3=20.4（元）", fill="blue")
    draw.line([(30, 120), (55, 140), (95, 95)], fill="red", width=3)  # 批阅对勾
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _upload(client, headers, learner_uid, image_b64):
    return client.post(
        "/api/student-today/coach/photo-intake/photos",
        json={"learner_user_id": learner_uid, "image_b64": image_b64},
        headers=headers,
    )


def _recognize(client, headers, learner_uid, photo_id, rect=RECT_FULL):
    return client.post(
        "/api/student-today/coach/photo-intake/recognitions",
        json={"learner_user_id": learner_uid, "photo_id": photo_id, "rect": rect},
        headers=headers,
    )


def _photos(client, headers, learner_uid):
    return client.get(
        "/api/student-today/coach/photo-intake/photos",
        params={"learner_user_id": learner_uid},
        headers=headers,
    )


def _vision_ok(monkeypatch, response=_TRANSCRIPTION):
    """边界注入：模拟一次可用的视觉调用（真实网关调用在 3783 验收）。"""
    async def fake(crop_b64: str, crop_mime: str) -> str:
        data = base64.b64decode(crop_b64)
        assert data.startswith(b"\x89PNG"), "送识别的必须是服务端裁剪出的真实 PNG"
        return response

    monkeypatch.setattr(photo_intake, "_call_vision_model", fake)


def _event_count(db_path) -> int:
    with ledger_core.connection(db_path) as db:
        return int(db.execute("SELECT COUNT(*) FROM events").fetchone()[0])


def _coach_answer_count(env) -> int:
    with ledger_core.connection(env["db"]) as db:
        present = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coach_answers'"
        ).fetchone()
        return 0 if present is None else int(
            db.execute("SELECT COUNT(*) FROM coach_answers").fetchone()[0]
        )


# ---------- 验收①：清晰工程模拟图 → 识别草稿 → 人工纠错 → 明确确认 → 回看 ----------

def test_upload_recognize_confirm_review_loop(coach_case, env, monkeypatch, mu_isolated_root):
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    _vision_ok(monkeypatch)
    png = _assignment_png()
    image_b64 = base64.b64encode(png).decode("ascii")

    r = _upload(c["client"], c["g1"], uid_a, image_b64)
    assert r.status_code == 200, r.text
    photo = r.json()["photo"]
    assert photo["mime"] == "image/png"
    assert photo["size_bytes"] == len(png)
    assert photo["photo_id"].startswith("photo_")

    r = _recognize(c["client"], c["g1"], uid_a, photo["photo_id"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "draft"
    recog = body["recognition"]
    assert recog["status"] == "draft"
    assert recog["stem_draft"] == "4. 一本故事书 6.8 元，买 3 本要多少元？"
    assert recog["answer_draft"] == "6.8×3=20.4（元）"
    assert recog["rect"] == RECT_FULL
    assert "raw_response" not in recog  # 识别原稿留档库内，不外发

    # 人工纠错（answer 归一）后明确确认：沿既有 /coach/answers 事务
    r = _record(c["client"], c["g1"], answer="20.4",
                recognition_id=recog["recognition_id"])
    assert r.status_code == 200, r.text
    answer_ref = r.json()["answer_ref"]
    assert r.json()["confirmed"] is True

    # 工作台回看：照片 + confirmed 识别行，链到原答
    r = _photos(c["client"], c["g1"], uid_a)
    assert r.status_code == 200
    page = r.json()
    assert page["state"] == "ready"
    assert page["photos"][0]["photo_id"] == photo["photo_id"]
    rows = page["photos"][0]["recognitions"]
    assert [row["status"] for row in rows] == ["confirmed"]
    assert rows[0]["linked_answer_ref"] == answer_ref

    # 既有回看端点携带识别链
    r = c["client"].get(
        "/api/student-today/coach/answers",
        params={"assignment_id": "asg_coach", "assignment_version": 1},
        headers=c["g1"],
    )
    assert r.status_code == 200, r.text
    linked = r.json()["answers"][0]["recognition"]
    assert linked["recognition_id"] == recog["recognition_id"]

    # 原图与选区像素可回看对照
    r = c["client"].get(
        f"/api/student-today/coach/photo-intake/photos/{photo['photo_id']}/file",
        headers=c["g1"],
    )
    assert r.status_code == 200
    assert r.content == png
    assert r.headers["content-type"].startswith("image/png")
    r = c["client"].get(
        f"/api/student-today/coach/photo-intake/recognitions/{recog['recognition_id']}/crop",
        headers=c["g1"],
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")


def test_recognition_stage_leaves_ledger_untouched(coach_case, env, monkeypatch, mu_isolated_root):
    """识别阶段台账无已下发新增：events 不增、任务仍 draft、coach_answers 无行。"""
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    _vision_ok(monkeypatch)
    before_events = _event_count(env["db"])

    r = _upload(c["client"], c["g1"], uid_a, base64.b64encode(_assignment_png()).decode("ascii"))
    photo_id = r.json()["photo"]["photo_id"]
    r = _recognize(c["client"], c["g1"], uid_a, photo_id)
    assert r.json()["status"] == "draft"

    assert _event_count(env["db"]) == before_events
    task = ledger_core.read_tasks(str(env["db"]))[("stu_A", "asg_coach", 1)]
    assert task["status"] == "draft"
    assert _coach_answer_count(env) == 0


# ---------- 验收②：失败可重试/手录，已有资料保留 ----------

def test_vision_unavailable_failed_row_keeps_materials_and_manual_fallback(
    coach_case, env, monkeypatch, mu_isolated_root
):
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")

    async def unavailable(crop_b64, crop_mime):
        raise photo_intake.VisionUnavailable("no-vision-model")

    monkeypatch.setattr(photo_intake, "_call_vision_model", unavailable)

    r = _upload(c["client"], c["g1"], uid_a, base64.b64encode(_assignment_png()).decode("ascii"))
    photo_id = r.json()["photo"]["photo_id"]

    r = _recognize(c["client"], c["g1"], uid_a, photo_id)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "vision_unavailable"
    assert "手录" in body["message"]
    failed_id = body["recognition"]["recognition_id"]

    # 已有资料保留：照片与 failed 行仍在工作台
    r = _photos(c["client"], c["g1"], uid_a)
    page = r.json()
    assert page["state"] == "ready"
    rows = page["photos"][0]["recognitions"]
    assert [row["status"] for row in rows] == ["failed"]

    # failed 行不得确认（服务端强制，409 而非静默放过）
    r = _record(c["client"], c["g1"], recognition_id=failed_id)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "recognition_failed"
    # 失败确认不落半条原答
    assert _coach_answer_count(env) == 0
    task = ledger_core.read_tasks(str(env["db"]))[("stu_A", "asg_coach", 1)]
    assert task["status"] == "draft"

    # 手录兜底：不带识别链，沿既有路径确认成功
    r = _record(c["client"], c["g1"])
    assert r.status_code == 200, r.text

    # 识别服务恢复后重试：新识别成功，不影响已确认任务
    _vision_ok(monkeypatch)
    r = _recognize(c["client"], c["g1"], uid_a, photo_id)
    assert r.json()["status"] == "draft"
    rows = _photos(c["client"], c["g1"], uid_a).json()["photos"][0]["recognitions"]
    assert sorted(row["status"] for row in rows) == ["draft", "failed"]


# ---------- 验收③：隔离与服务端校验 ----------

def test_isolation_blocks_student_and_unauthorized_coach(coach_case, monkeypatch, mu_isolated_root):
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    _vision_ok(monkeypatch)
    image_b64 = base64.b64encode(_assignment_png()).decode("ascii")

    # 无负责权限教练：不能为学生 A 上传/识别
    assert _upload(c["client"], c["g2"], uid_a, image_b64).status_code == 403
    # 学生本人也不能当教练
    assert _upload(c["client"], c["a"], uid_a, image_b64).status_code == 403
    # 未登录 401
    assert c["client"].post(
        "/api/student-today/coach/photo-intake/photos",
        json={"learner_user_id": uid_a, "image_b64": image_b64},
    ).status_code == 401

    # 授权教练上传后，越权者读不到图/列表/识别（存在但无授权→403，与既有路由惯例一致）
    photo_id = _upload(c["client"], c["g1"], uid_a, image_b64).json()["photo"]["photo_id"]
    assert _photos(c["client"], c["g2"], uid_a).status_code == 403
    assert c["client"].get(
        f"/api/student-today/coach/photo-intake/photos/{photo_id}/file",
        headers=c["g2"],
    ).status_code == 403
    assert _recognize(c["client"], c["g2"], uid_a, photo_id).status_code == 403

    # 越权教练不能把 A 的识别确认到任务上（任务确认先过 _guard_student 403）
    rid = _recognize(c["client"], c["g1"], uid_a, photo_id).json()["recognition"]["recognition_id"]
    assert _record(c["client"], c["g2"], recognition_id=rid).status_code == 403
    # 无授权教练取 A 的识别行 crop：行属 A，_guard_student 403
    assert c["client"].get(
        f"/api/student-today/coach/photo-intake/recognitions/{rid}/crop",
        headers=c["g2"],
    ).status_code == 403


def test_upload_rejects_fake_type_oversize_and_bad_rect(coach_case, monkeypatch, mu_isolated_root):
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    _vision_ok(monkeypatch)

    # 伪造类型：文本冒充图片、SVG（内联脚本面天然被拒）
    for raw in (b"not an image at all", b"<svg onload=alert(1)><rect/></svg>"):
        r = _upload(c["client"], c["g1"], uid_a, base64.b64encode(raw).decode("ascii"))
        assert r.status_code == 400, raw
        assert r.json()["detail"]["code"] == "photo_invalid"

    # 真图头 + 超限体积（magic 过、大小拒）
    oversize = b"\x89PNG\r\n\x1a\n" + b"\x00" * (photo_intake.MAX_ORIGINAL_BYTES + 1)
    r = _upload(c["client"], c["g1"], uid_a, base64.b64encode(oversize).decode("ascii"))
    assert r.status_code == 400

    png = _assignment_png()
    photo_id = _upload(
        c["client"], c["g1"], uid_a, base64.b64encode(png).decode("ascii")
    ).json()["photo"]["photo_id"]

    # 选区：长度、数字、越界、方向、过小，全部 400
    for rect in ([0.0, 0.0, 1.0], [0.0, 0.0, 1.5, 1.0], [1.0, 0.0, 0.0, 1.0],
                 [0.0, 0.0, 0.01, 1.0], ["a", 0.0, 1.0, 1.0]):
        r = _recognize(c["client"], c["g1"], uid_a, photo_id, rect=rect)
        assert r.status_code == 400, rect
        assert r.json()["detail"]["code"] == "rect_invalid"

    # 不存在的照片：404，不给越权者存在性信号以外的口子
    assert _recognize(c["client"], c["g1"], uid_a, "photo_nope").status_code == 404


def test_link_failure_rolls_back_no_half_answer(coach_case, env, monkeypatch, mu_isolated_root):
    """确认事务失败无半条原答：回链拒绝时原答行/事件/下发整体回滚。"""
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    _vision_ok(monkeypatch)
    png_b64 = base64.b64encode(_assignment_png()).decode("ascii")
    photo_id = _upload(c["client"], c["g1"], uid_a, png_b64).json()["photo"]["photo_id"]
    rid = _recognize(c["client"], c["g1"], uid_a, photo_id).json()["recognition"]["recognition_id"]

    before_events = _event_count(env["db"])

    # 回链行不存在 → 404，且无半条原答
    r = _record(c["client"], c["g1"], recognition_id="recog_missing")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "recognition_not_found"
    assert _coach_answer_count(env) == 0
    assert _event_count(env["db"]) == before_events
    task = ledger_core.read_tasks(str(env["db"]))[("stu_A", "asg_coach", 1)]
    assert task["status"] == "draft"

    # 正常确认该识别行
    r = _record(c["client"], c["g1"], recognition_id=rid)
    assert r.status_code == 200, r.text
    first_ref = r.json()["answer_ref"]

    # 第二个草稿任务：同一识别行已链到第一条原答，再确认 → 409，第二个任务无半条记录
    ledger_core.append_event(
        str(env["db"]), _task_created("stu_A", "asg_two", [{"id": "pep_g5u_p8_ex2", "version": 1}])
    )
    r = _record(c["client"], c["g1"], ref="asg_two", recognition_id=rid)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "recognition_confirmed"
    task = ledger_core.read_tasks(str(env["db"]))[("stu_A", "asg_two", 1)]
    assert task["status"] == "draft"
    with ledger_core.connection(env["db"]) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM coach_answers WHERE answer_ref != ?", (first_ref,)
        ).fetchone()[0] == 0


# ---------- 验收④：重登回看与重复确认幂等 ----------

def test_relogin_sees_photos_and_recognitions(coach_case, monkeypatch, mu_isolated_root):
    """退出后新上下文重登：照片/选区/识别链/原答回看仍可用。"""
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    _vision_ok(monkeypatch)
    png = _assignment_png()
    photo_id = _upload(
        c["client"], c["g1"], uid_a, base64.b64encode(png).decode("ascii")
    ).json()["photo"]["photo_id"]
    rid = _recognize(c["client"], c["g1"], uid_a, photo_id).json()["recognition"]["recognition_id"]
    assert _record(c["client"], c["g1"], recognition_id=rid).status_code == 200

    # 新上下文：新 app、新 client、新 token（重登）
    from deeptutor.api.routers import auth as auth_router
    from deeptutor.services import auth as sa
    from fastapi.testclient import TestClient

    monkeypatch.setattr(auth_router, "AUTH_ENABLED", True)
    monkeypatch.setattr(sa, "AUTH_ENABLED", True)
    monkeypatch.setattr(sa, "AUTH_SECRET", "z08b-test-secret")
    fresh_headers = {"Authorization": "Bearer " + sa.create_token(
        username="g1", role="user", user_id=c["g1_id"])}
    fresh = TestClient(module_app(monkeypatch))

    page = _photos(fresh, fresh_headers, uid_a).json()
    assert page["state"] == "ready"
    row = page["photos"][0]["recognitions"][0]
    assert row["status"] == "confirmed"
    assert fresh.get(
        f"/api/student-today/coach/photo-intake/photos/{photo_id}/file",
        headers=fresh_headers,
    ).content == png
    assert fresh.get(
        f"/api/student-today/coach/photo-intake/recognitions/{rid}/crop",
        headers=fresh_headers,
    ).status_code == 200
    review = fresh.get(
        "/api/student-today/coach/answers",
        params={"assignment_id": "asg_coach", "assignment_version": 1},
        headers=fresh_headers,
    )
    assert review.status_code == 200
    assert review.json()["answers"][0]["recognition"]["recognition_id"] == rid


def test_duplicate_confirm_with_same_recognition_is_idempotent(
    coach_case, env, monkeypatch, mu_isolated_root
):
    c = coach_case
    uid_a = _uid_of(mu_isolated_root, "learner-a")
    _vision_ok(monkeypatch)
    png_b64 = base64.b64encode(_assignment_png()).decode("ascii")
    photo_id = _upload(c["client"], c["g1"], uid_a, png_b64).json()["photo"]["photo_id"]
    rid = _recognize(c["client"], c["g1"], uid_a, photo_id).json()["recognition"]["recognition_id"]

    first = _record(c["client"], c["g1"], recognition_id=rid)
    assert first.status_code == 200
    events_once = _event_count(env["db"])

    # 网络重试同内容同识别链：幂等命中 duplicate，不再下发、不再落事件
    again = _record(c["client"], c["g1"], recognition_id=rid)
    assert again.status_code == 200, again.text
    assert again.json()["duplicate"] is True
    assert again.json()["answer_ref"] == first.json()["answer_ref"]
    assert _event_count(env["db"]) == events_once
    rows = _photos(c["client"], c["g1"], uid_a).json()["photos"][0]["recognitions"]
    assert [row["status"] for row in rows] == ["confirmed"]
