"""服务端绑定配置：平台 user_id ↔ 台账 student_id。

G09-1：独立服务端配置；严格校验（重复JSON键/未知字段/空值/双向唯一）；
任何配置缺陷 fail closed → 503，不冒充 unbound。
"""
from __future__ import annotations

import json
import os
from pathlib import Path


class BindingConfigError(Exception):
    """绑定配置缺失/非法/冲突 —— 一律 503。"""


def _strict_json_loads(raw: str) -> dict:
    def unique(pairs):
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise BindingConfigError("duplicate_json_key")
            result[key] = value
        return result

    try:
        data = json.loads(raw, object_pairs_hook=unique)
    except BindingConfigError:
        raise
    except (ValueError, RecursionError) as exc:
        raise BindingConfigError("invalid_json") from exc
    if not isinstance(data, dict):
        raise BindingConfigError("invalid_json")
    return data


def _identifier(value) -> bool:
    return (
        isinstance(value, str)
        and 3 <= len(value) <= 64
        and all(c.isalnum() or c in "-_" for c in value)
    )


def load_binding(config_path: str | None) -> dict[str, str]:
    """返回 user_id -> student_id 映射；任何缺陷抛 BindingConfigError。"""
    if not config_path:
        raise BindingConfigError("config_missing")
    path = Path(config_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise BindingConfigError("config_read_error") from exc
    data = _strict_json_loads(raw)
    if set(data) != {"schema_version", "bindings"}:
        raise BindingConfigError("unknown_fields")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1 or not isinstance(data["bindings"], list):
        raise BindingConfigError("invalid_schema")
    by_user: dict[str, str] = {}
    by_student: dict[str, str] = {}
    for item in data["bindings"]:
        if not isinstance(item, dict) or set(item) != {"user_id", "student_id"}:
            raise BindingConfigError("unknown_fields")
        user_id, student_id = item["user_id"], item["student_id"]
        if not _identifier(user_id) or not _identifier(student_id):
            raise BindingConfigError("invalid_identity")
        if user_id in by_user or student_id in by_student:
            raise BindingConfigError("duplicate_binding")
        by_user[user_id] = student_id
        by_student[student_id] = user_id
    return by_user


def binding_path_from_env() -> str | None:
    return os.environ.get("STUDENT_TODAY_BINDING_CONFIG") or None
