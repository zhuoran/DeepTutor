"""Z21：教练作业照片的存储、框选识别草稿与确认回链（service 层）。

边界（派单）：
- 一图一题：照片按学生隔离落盘（独立目录，不复用 /files/attachments 的
  chat 会话 ACL），识别只针对教练框选的一道题。裁剪由服务端从已保存原图
  按 rect 实际计算（Pillow：解码校验、EXIF 转正与界面预览一致、像素裁剪、
  PNG 落盘），客户端 canvas 只做预览，不提交裁剪图——回看时原图/选区与
  识别像素逐级可核对应，杜绝错图/旧裁剪绑到新原图。
- 识别只产草稿：不判错因、不发任务、不写台账 events；人工明确确认后
  才沿既有 record_answer 事务落原答并下发——识别草稿与最终确认分离。
- 原图、选区、识别原稿全部保留（raw_response 落库不删），可重登回看；
  授权一律由路由层 _guard_student 按行内 student_id 反查，学生互相不可见。
- 识别调用复用现有多模态基础设施（prepare_multimodal_messages）与 LLM
  gateway（services.llm.stream）；只读能力元数据 supports_vision，
  无视觉能力时落 failed 行并给明确错误码，不把 mock 当真实识别。
- 识别 LLM 调用在任何 sqlite 事务之外（长调用不得持台账写锁），
  落行用短写事务；服务端只认请求体 bytes，从不按路径/URL 读文件。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from deeptutor.services.llm import (
    get_llm_config,
    prepare_multimodal_messages,
    stream as llm_stream,
)
from deeptutor.services.llm.capabilities import supports_vision

from deeptutor.student_today import ledger_core

PHOTOS_TABLE = "coach_photos"
RECOGNITIONS_TABLE = "coach_photo_recognitions"

MAX_ORIGINAL_BYTES = 8 * 1024 * 1024
MAX_CROP_BYTES = 4 * 1024 * 1024
# 框选必须非退化：宽高各至少占原图 5%，避免空选区/细线误当一题。
_MIN_RECT_SPAN = 0.05

# 教练照片识别超时：与 vision_solver 工具同界的 240s 有界调用一致。
VISION_CALL_TIMEOUT_S = 240

PHOTO_COLUMNS = ("photo_id", "student_id", "mime", "size_bytes", "created_at")
RECOGNITION_COLUMNS = (
    "recognition_id", "photo_id", "student_id", "crop_mime", "rect", "status",
    "stem_draft", "answer_draft", "grading_note_draft", "flags", "raw_response",
    "created_at", "confirmed_at", "confirmed_by", "linked_answer_ref",
)


class PhotoIntakeError(Exception):
    """业务拒绝（校验/越权/状态错配），status/code/message 由路由映射。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


class VisionUnavailable(Exception):
    """当前全局 LLM 配置无视觉能力（缺项路径，明确报缺不假装识别）。"""


# ---------------------------------------------------------------------------
# 存储布局与校验
# ---------------------------------------------------------------------------

def photo_root(db_path: Path | str) -> Path:
    """教练照片目录：env 覆盖，缺省与台账同库同级（不进 chat attachments）。"""
    override = os.environ.get("STUDENT_TODAY_PHOTO_DIR")
    root = Path(override) if override else Path(db_path).parent / "coach_photos"
    root.mkdir(parents=True, exist_ok=True)
    return root


def ensure_photo_tables(db) -> None:
    """照片两张表的 DDL（写入方=上传/识别落行；与台账 events 同库不同表）。"""
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {PHOTOS_TABLE} ("
        "photo_id TEXT PRIMARY KEY, student_id TEXT NOT NULL, mime TEXT NOT NULL, "
        "size_bytes INTEGER NOT NULL, created_at TEXT NOT NULL)"
    )
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {RECOGNITIONS_TABLE} ("
        "recognition_id TEXT PRIMARY KEY, photo_id TEXT NOT NULL, "
        "student_id TEXT NOT NULL, crop_mime TEXT NOT NULL, rect TEXT NOT NULL, "
        "status TEXT NOT NULL, stem_draft TEXT NOT NULL, answer_draft TEXT NOT NULL, "
        "grading_note_draft TEXT NOT NULL, flags TEXT NOT NULL, raw_response TEXT NOT NULL, "
        "created_at TEXT NOT NULL, confirmed_at TEXT, confirmed_by TEXT, linked_answer_ref TEXT)"
    )


def _table_present(db, table: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


_MAGIC_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
# WebP：RIFF####WEBP（RIFF 头 4 字节 + 长度 4 字节 + 格式标记 4 字节）。


def _sniff_mime(data: bytes) -> str | None:
    for magic, mime in _MAGIC_SIGNATURES:
        if data.startswith(magic):
            return mime
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_image_b64(value: str, max_bytes: int, field: str) -> tuple[bytes, str]:
    """解码 base64（容忍 data URL 前缀）并按 magic bytes 验真实图片类型。

    解码前先按 base64 文本长度有界拒绝（超限文本不进 b64decode，防无界
    内存放大）；超限/解码失败/非 PNG/JPEG/WebP → 400 photo_invalid；
    svg 等文本格式天然被拒（inline 展示面无脚本注入）。
    """
    raw = value.strip()
    if raw.startswith("data:"):
        _, _, raw = raw.partition(",")
    # base64 文本长度上界：4 字符编 3 字节，容忍少量填充与换行余量。
    if len(raw) > (max_bytes // 3 + 2) * 4 + 16:
        raise PhotoIntakeError(400, "photo_invalid", f"{field} 大小超出限制（≤{max_bytes // 1024}KB）。")
    try:
        data = base64.b64decode(raw, validate=True)
    except Exception:
        raise PhotoIntakeError(400, "photo_invalid", f"{field} 不是有效的 base64 图片。") from None
    if not data or len(data) > max_bytes:
        raise PhotoIntakeError(400, "photo_invalid", f"{field} 大小超出限制（≤{max_bytes // 1024}KB）。")
    mime = _sniff_mime(data)
    if mime is None:
        raise PhotoIntakeError(400, "photo_invalid", f"{field} 不是 PNG/JPEG/WebP 图片。")
    return data, mime


def validate_rect(rect: Any) -> list[float]:
    """框选区归一化分数校验：[x0,y0,x1,y1]，非退化且落在图内。"""
    if not isinstance(rect, list) or len(rect) != 4:
        raise PhotoIntakeError(400, "rect_invalid", "选区必须是 [x0,y0,x1,y1] 四个分数。")
    try:
        x0, y0, x1, y1 = (float(value) for value in rect)
    except (TypeError, ValueError):
        raise PhotoIntakeError(400, "rect_invalid", "选区坐标必须是数字。") from None
    for name, value in (("x0", x0), ("y0", y0), ("x1", x1), ("y1", y1)):
        if not 0.0 <= value <= 1.0:
            raise PhotoIntakeError(400, "rect_invalid", f"选区坐标 {name} 超出原图范围。")
    if x1 - x0 < _MIN_RECT_SPAN or y1 - y0 < _MIN_RECT_SPAN:
        raise PhotoIntakeError(400, "rect_invalid", "选区太小，请框住完整的一道题。")
    return [x0, y0, x1, y1]


# 裁剪像素盒的绝对下限：低于它的选区放大后无有效信息，等同无效选区。
_MIN_CROP_PX = 8


def _load_image(data: bytes):
    """Pillow 解码 + verify 校验（可解码、有尺寸）；失败按无效图片拒绝。

    压缩炸弹（像素数超 Pillow 安全上限的恶意小文件）同样按 400 拒绝，
    不让 Pillow 异常穿透成 500。Pillow 是上游可选模块依赖
    （requirements/modules/parsing.txt），缺库时报明确错误码，不把半成品伪装成功。
    """
    try:
        from PIL import Image
    except Exception:
        raise PhotoIntakeError(503, "crop_unavailable", "服务端图像处理库不可用，请联系管理员。") from None
    try:
        image = Image.open(io.BytesIO(data))
        image.verify()  # 只探格式/完整性，此后需重新 open 才能取像素
        image = Image.open(io.BytesIO(data))
        image.load()
    except Image.DecompressionBombError:
        raise PhotoIntakeError(
            400, "photo_invalid", "图片像素数过大（疑似压缩炸弹），已拒绝，请换一张正常照片。"
        ) from None
    except Exception:
        # Pillow 各格式插件对损坏文件的异常类型不统一
        # （UnidentifiedImageError/OSError/SyntaxError/EOFError/struct.error…），
        # 统一按无效图片拒绝，绝不穿透成 500。
        raise PhotoIntakeError(400, "photo_undecodable", "原图无法解码，请重新拍照或换一张。") from None
    if image.width <= 0 or image.height <= 0:
        raise PhotoIntakeError(400, "photo_undecodable", "原图尺寸异常，请重新拍照。")
    return image


def server_crop(photo_data: bytes, rect: list[float]) -> bytes:
    """服务端按 rect 从原图实际裁剪，返回 PNG 字节（识别与存档同一像素）。

    EXIF 转正后再取尺寸/裁剪，方向与界面预览一致（浏览器按 EXIF 渲染）；
    PNG 无 EXIF 时为恒等操作。
    """
    from PIL import ImageOps

    image = _load_image(photo_data)
    image = ImageOps.exif_transpose(image)
    width, height = image.size
    box = (
        max(0, min(width - 1, round(rect[0] * width))),
        max(0, min(height - 1, round(rect[1] * height))),
        max(0, min(width, round(rect[2] * width))),
        max(0, min(height, round(rect[3] * height))),
    )
    if box[2] - box[0] < _MIN_CROP_PX or box[3] - box[1] < _MIN_CROP_PX:
        raise PhotoIntakeError(400, "rect_invalid", "选区太小，请框住完整的一道题。")
    cropped = image.crop(box)
    if cropped.mode == "CMYK":  # JPEG CMYK 无法直存 PNG
        cropped = cropped.convert("RGB")
    buf = io.BytesIO()
    cropped.save(buf, format="PNG")
    return buf.getvalue()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_file(root: Path, filename: str, data: bytes) -> Path:
    """原子写盘（tempfile + os.replace，同 attachment_store 的写法）。"""
    import tempfile

    root.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=root, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        target = root / filename
        os.replace(tmp, target)
        return target
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _content_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def save_photo(db_path: Path, student_id: str, data: bytes, mime: str) -> dict:
    """原图落盘 + 行落库（短写事务）；行失败回滚并清孤儿文件。

    落盘前先过完整解码校验（magic 对但内容损坏的图在这里拒绝，
    零文件零行副作用），避免把打不开的裂图留给后续识别才暴雷。
    """
    _load_image(data)
    photo_id = "photo_" + uuid4().hex
    created_at = _utc_now()
    path = _write_file(photo_root(db_path), f"{photo_id}.bin", data)
    try:
        with ledger_core.connection(db_path, write=True) as db:
            ensure_photo_tables(db)
            db.execute(
                f"INSERT INTO {PHOTOS_TABLE}(photo_id, student_id, mime, size_bytes, created_at) "
                "VALUES (?,?,?,?,?)",
                (photo_id, student_id, mime, len(data), created_at),
            )
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return {
        "photo_id": photo_id,
        "student_id": student_id,
        "mime": mime,
        "size_bytes": len(data),
        "created_at": created_at,
        "content_sha256": _content_digest(data),
    }


def save_recognition(
    db_path: Path,
    student_id: str,
    photo_id: str,
    rect: list[float],
    crop_data: bytes,
    crop_mime: str,
    *,
    status: str,
    stem_draft: str = "",
    answer_draft: str = "",
    grading_note_draft: str = "",
    flags: dict | None = None,
    raw_response: str = "",
) -> dict:
    """识别结果（草稿或失败）落盘 + 落行；不写 events，台账状态不变。"""
    recognition_id = "recog_" + uuid4().hex
    created_at = _utc_now()
    path = _write_file(photo_root(db_path), f"{recognition_id}_crop.bin", crop_data)
    try:
        with ledger_core.connection(db_path, write=True) as db:
            ensure_photo_tables(db)
            db.execute(
                f"INSERT INTO {RECOGNITIONS_TABLE}({', '.join(RECOGNITION_COLUMNS)}) "
                f"VALUES ({','.join('?' for _ in RECOGNITION_COLUMNS)})",
                (
                    recognition_id, photo_id, student_id, crop_mime,
                    ledger_core.canonical(rect), status,
                    stem_draft, answer_draft, grading_note_draft,
                    ledger_core.canonical(flags or {}), raw_response,
                    created_at, None, None, None,
                ),
            )
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return recognition_view(get_recognition_row(db_path, recognition_id))


# ---------------------------------------------------------------------------
# 行读取与投影
# ---------------------------------------------------------------------------

def _photo_row(db, photo_id: str) -> dict | None:
    if not _table_present(db, PHOTOS_TABLE):
        return None
    row = db.execute(
        f"SELECT {', '.join(PHOTO_COLUMNS)} FROM {PHOTOS_TABLE} WHERE photo_id=?",
        (photo_id,),
    ).fetchone()
    return dict(zip(PHOTO_COLUMNS, row, strict=True)) if row is not None else None


def _recognition_row(db, recognition_id: str) -> dict | None:
    if not _table_present(db, RECOGNITIONS_TABLE):
        return None
    row = db.execute(
        f"SELECT {', '.join(RECOGNITION_COLUMNS)} FROM {RECOGNITIONS_TABLE} WHERE recognition_id=?",
        (recognition_id,),
    ).fetchone()
    return dict(zip(RECOGNITION_COLUMNS, row, strict=True)) if row is not None else None


def recognition_view(row: dict) -> dict:
    """识别行对外投影：rect/flags 还原为对象，raw_response 不外发（仅库内留档）。"""
    view = {key: row[key] for key in RECOGNITION_COLUMNS if key != "raw_response"}
    view["rect"] = ledger_core.load_json(row["rect"])
    view["flags"] = ledger_core.load_json(row["flags"]) if row["flags"] else {}
    return view


def get_photo_row(db_path: Path, photo_id: str) -> dict | None:
    with ledger_core.connection(db_path) as db:
        return _photo_row(db, photo_id)


def get_recognition_row(db_path: Path, recognition_id: str) -> dict | None:
    with ledger_core.connection(db_path) as db:
        return _recognition_row(db, recognition_id)


def list_student_photos(db_path: Path, student_id: str) -> list[dict]:
    """教练工作台回看：该学生全部照片与全部识别记录（含失败，资料不丢）。"""
    with ledger_core.connection(db_path) as db:
        if not _table_present(db, PHOTOS_TABLE):
            return []
        photos = [
            dict(zip(PHOTO_COLUMNS, row, strict=True))
            for row in db.execute(
                f"SELECT {', '.join(PHOTO_COLUMNS)} FROM {PHOTOS_TABLE} "
                "WHERE student_id=? ORDER BY created_at, photo_id",
                (student_id,),
            ).fetchall()
        ]
        recognitions: dict[str, list[dict]] = {photo["photo_id"]: [] for photo in photos}
        if _table_present(db, RECOGNITIONS_TABLE):
            for row in db.execute(
                f"SELECT {', '.join(RECOGNITION_COLUMNS)} FROM {RECOGNITIONS_TABLE} "
                "WHERE student_id=? ORDER BY created_at, recognition_id",
                (student_id,),
            ).fetchall():
                entry = dict(zip(RECOGNITION_COLUMNS, row, strict=True))
                bucket = recognitions.get(entry["photo_id"])
                if bucket is not None:
                    bucket.append(recognition_view(entry))
        for photo in photos:
            photo["recognitions"] = recognitions[photo["photo_id"]]
        return photos


def recognition_for_answer(db, student_id: str, answer_ref: str) -> dict | None:
    """已确认原答的识别回链（coach_review 在既有只读连接内复用）。"""
    if not _table_present(db, RECOGNITIONS_TABLE):
        return None
    row = db.execute(
        f"SELECT {', '.join(RECOGNITION_COLUMNS)} FROM {RECOGNITIONS_TABLE} "
        "WHERE student_id=? AND linked_answer_ref=? ORDER BY created_at DESC LIMIT 1",
        (student_id, answer_ref),
    ).fetchone()
    return recognition_view(dict(zip(RECOGNITION_COLUMNS, row, strict=True))) if row is not None else None


# ---------------------------------------------------------------------------
# 确认回链（record_answer 同事务调用）
# ---------------------------------------------------------------------------

def link_recognition(db, student_id: str, recognition_id: str, answer_ref: str,
                     coach_id: str, now: str) -> None:
    """首次确认：把识别草稿链到新原答行——必须与原答落账同一事务。

    行缺失 404、跨学生 403、已链到别的原答 409、重试命中同一原答幂等放行。
    仅处理 draft 行：failed 行不得确认（先重试识别或手录）。
    一条原答只能回链一条识别行：已有其他行链到该原答时拒绝（409），
    人工更正后的来源以首次确认为准，事后不可追加或替换。
    """
    ensure_photo_tables(db)
    row = _recognition_row(db, recognition_id)
    if row is None:
        raise PhotoIntakeError(404, "recognition_not_found", "识别草稿不存在。")
    if row["student_id"] != student_id:
        raise PhotoIntakeError(403, "not_authorized", "该识别草稿不属于此学生。")
    linked = row["linked_answer_ref"]
    if linked == answer_ref:
        return  # 重试路径：同一原答的重复确认幂等放行
    if linked is not None:
        raise PhotoIntakeError(409, "recognition_confirmed", "该识别草稿已确认到另一条原答。")
    if row["status"] == "failed":
        raise PhotoIntakeError(409, "recognition_failed", "识别失败，请重试识别或手录后再确认。")
    clash = db.execute(
        f"SELECT recognition_id FROM {RECOGNITIONS_TABLE} "
        "WHERE student_id=? AND linked_answer_ref=? AND recognition_id<>?",
        (student_id, answer_ref, recognition_id),
    ).fetchone()
    if clash is not None:
        raise PhotoIntakeError(409, "recognition_confirmed", "该原答已关联另一条识别记录。")
    db.execute(
        f"UPDATE {RECOGNITIONS_TABLE} SET status='confirmed', confirmed_at=?, "
        "confirmed_by=?, linked_answer_ref=? WHERE recognition_id=?",
        (now, coach_id, answer_ref, recognition_id),
    )


def verify_recognition_linked(db, student_id: str, recognition_id: str,
                              answer_ref: str) -> None:
    """已下发原答的重复确认（同内容重试）：只校验既有回链，绝不改写。

    已确认原答的识别来源在首次确认时已定格；事后携带任何其他识别行
    （未链接草稿/他人行/不存在行）重提都必须拒绝且零副作用——
    只允许核对「确实链在这一条原答上」的幂等重试。
    """
    ensure_photo_tables(db)
    row = _recognition_row(db, recognition_id)
    if row is None:
        raise PhotoIntakeError(404, "recognition_not_found", "识别草稿不存在。")
    if row["student_id"] != student_id:
        raise PhotoIntakeError(403, "not_authorized", "该识别草稿不属于此学生。")
    if row["linked_answer_ref"] != answer_ref:
        raise PhotoIntakeError(
            409, "recognition_link_mismatch",
            "该原答已确认，不能追加或替换照片识别来源。",
        )


# ---------------------------------------------------------------------------
# 识别调用（多模态基础设施 + LLM gateway；事务外执行）
# ---------------------------------------------------------------------------

RECOGNITION_PROMPT = """你是教学助理。图中是一张学生作业照片里被框选出来的一道题（工程模拟），
包含印刷体题面、学生手写计算过程，可能有教师批阅标记。请只做转写，不做解题、不判对错、不推测题意。

要求：
- stem：逐字转写印刷题面（含题号）；看不清的部分用"□"占位，绝不编造。
- answer：学生在本题写下的最终作答，原样转写（可含未完成算式）；辨认不出时给空字符串，并把 flags.answer_unclear 置 true。
- grading_note：仅当图中可见教师批阅（对勾、叉、圈划、评语等）时转写批阅内容，否则空字符串。
- flags.low_confidence：题面或原答存在任何不确定转写时为 true。
- flags.missing_student_work：图中看不到学生计算过程时为 true。
- flags.notes：一句话说明不确定之处，没有则空字符串。

只输出一个 JSON 对象，不要输出任何其他文字：
{"stem": "…", "answer": "…", "grading_note": "…", "flags": {"low_confidence": false, "answer_unclear": false, "missing_student_work": false, "notes": ""}}"""


@dataclass
class _ImageAttachment:
    """prepare_multimodal_messages 认的最小附件形态（type/base64/mime_type）。"""

    type: str
    base64: str
    mime_type: str


async def _call_vision_model(crop_b64: str, crop_mime: str) -> str:
    """一次有界视觉调用，返回模型原始全文（识别原稿；失败码由调用方落行）。"""
    config = get_llm_config()
    if not supports_vision(getattr(config, "binding", "openai"), config.model):
        raise VisionUnavailable(config.model or "")
    messages = [{"role": "user", "content": RECOGNITION_PROMPT}]
    mm = prepare_multimodal_messages(
        messages,
        [_ImageAttachment(type="image", base64=crop_b64, mime_type=crop_mime)],
        binding=getattr(config, "binding", "openai"),
        model=config.model,
    )
    parts: list[str] = []
    async for chunk in llm_stream(
        prompt="",
        system_prompt="",
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url,
        api_version=getattr(config, "api_version", None),
        binding=getattr(config, "binding", "openai"),
        messages=mm.messages,
        temperature=0.1,
        # 交互式识别：服务故障应尽快返回 failed 交由前端引导重试/手录，
        # 不沿用全局 8 次指数退避（那是给后台批量任务用的）。
        max_retries=1,
    ):
        parts.append(chunk)
    return "".join(parts)


def _extract_json(response: str) -> dict:
    """容错抽取模型输出中的 JSON 对象（与 vision_solver 同套规则）。"""
    text = re.sub(r"<think[\s\S]*?</think\s*>", "", response or "", flags=re.IGNORECASE)
    fenced = re.findall(r"```(?:json)?([\s\S]*?)```", text)
    if fenced:
        text = fenced[-1]
    text = re.sub(r"//[^\n]*", "", text)
    text = re.sub(r"/\*[\s\S]*?\*/", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no_json_object")
    candidate = text[start:end + 1]
    candidate = re.sub(r",\s*([}\]])", r"\1", candidate)
    data = json.loads(candidate)
    if not isinstance(data, dict):
        raise ValueError("not_an_object")
    return data


def _coerce_draft(data: dict) -> dict:
    """模型输出 → 草稿三字段 + flags（只裁剪形态，不改内容、不截断文本）。"""
    def _text(key: str) -> str:
        value = data.get(key)
        return value if isinstance(value, str) else ""
    flags_raw = data.get("flags")
    flags: dict[str, Any] = dict(flags_raw) if isinstance(flags_raw, dict) else {}
    for key in ("low_confidence", "answer_unclear", "missing_student_work"):
        flags[key] = bool(flags.get(key, False))
    flags["notes"] = flags.get("notes") if isinstance(flags.get("notes"), str) else ""
    return {
        "stem_draft": _text("stem"),
        "answer_draft": _text("answer"),
        "grading_note_draft": _text("grading_note"),
        "flags": flags,
    }


async def recognize_crop(crop_b64: str, crop_mime: str) -> dict:
    """框选裁剪图 → 识别草稿（raw 全文 + 结构化草稿）。

    抛 VisionUnavailable（配置缺视觉能力）或 ValueError（模型输出不可解析）；
    两者都由路由层落 failed 行后明示重试/手录，不向上伪装成功。
    模型输出可解析但 stem/answer 全空是合法草稿（prompt 明确指示辨认不出
    给空串并置 flags）：照常落 draft 行并保留 flags 与 raw_response，
    供教练对照原图补录/补拍——不丢识别原稿。
    """
    raw = await asyncio.wait_for(_call_vision_model(crop_b64, crop_mime), VISION_CALL_TIMEOUT_S)
    draft = _coerce_draft(_extract_json(raw))
    return {**draft, "raw_response": raw}


def _read_photo_bytes(db_path: Path, photo_id: str) -> bytes:
    path = photo_root(db_path) / f"{photo_id}.bin"
    try:
        return path.read_bytes()
    except OSError:
        raise PhotoIntakeError(503, "photo_storage_error", "照片文件暂不可读。") from None


async def run_recognition(db_path: Path, student_id: str, photo_id: str, rect: Any) -> dict:
    """识别请求端到端编排（路由调用；登录与授权由路由先行完成）。

    服务端从已保存原图按 rect 实际裁剪（decode 校验/EXIF 转正/像素盒），
    视觉调用在 sqlite 事务之外。视觉/解析失败也落 failed 行并保留裁剪图，
    返回 error_code 供 UI 明示补录/补拍/重试——已有资料不丢；
    rect/解码失败属 4xx 业务拒绝，不落行直接抛 PhotoIntakeError。
    """
    rect = validate_rect(rect)
    photo = get_photo_row(db_path, photo_id)
    if photo is None or photo["student_id"] != student_id:
        raise PhotoIntakeError(404, "photo_not_found", "照片不存在。")
    crop_data = server_crop(_read_photo_bytes(db_path, photo_id), rect)
    try:
        draft = await recognize_crop(base64.b64encode(crop_data).decode("ascii"), "image/png")
        error_code = None
    except VisionUnavailable:
        draft, error_code = {}, "vision_unavailable"
    except asyncio.TimeoutError:
        draft, error_code = {}, "vision_timeout"
    except ValueError:
        draft, error_code = {}, "vision_bad_output"
    except Exception:  # 网关/网络等其他失败：落 failed 行，可重试或手录
        draft, error_code = {}, "vision_error"
    status = "draft" if error_code is None else "failed"
    view = save_recognition(
        db_path, student_id, photo_id, rect, crop_data, "image/png",
        status=status,
        stem_draft=draft.get("stem_draft", ""),
        answer_draft=draft.get("answer_draft", ""),
        grading_note_draft=draft.get("grading_note_draft", ""),
        flags=draft.get("flags"),
        raw_response=draft.get("raw_response", ""),
    )
    return {"status": status, "error_code": error_code, "recognition": view}
