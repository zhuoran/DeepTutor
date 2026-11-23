"""Vendored read-only from ai-edu content_check.py
Source SHA256: e8d2b33516b715a011e81a5409d402e33911d5646df0f5e6f68d96827b635e7d
Sync: 重新 vendor 时整文件替换并更新本头；不得就地修改逻辑。"""
"""只读内容包检查；publishable只表示记录条件齐备，不执行教学放行。"""
import argparse
import csv
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit


COLUMNS = {
    "sources.csv": "id version title publisher url original_ref locator checked_at status".split(),
    "objectives.csv": "id version name grade semester edition_id unit role source_ref source_locator prerequisite_refs mapping_status".split(),
    "items.csv": "id version origin source_ref source_locator objective_refs edition_id stem options figures family_id uses answer_key".split(),
}
JSON_FILES = {"teacher_answers.json": dict, "reviews.json": list, "status_events.json": list}
USES = {"diagnostic", "learning", "reserved_check"}
CHECKS = {"source", "edition", "completeness", "answer_method"}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _integer(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
        return int(value)
    return None


def _json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("重复JSON键")
            result[key] = value
        return result
    try:
        return json.loads(data, object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("JSON嵌套过深") from exc


def check_package(root: Path) -> dict:
    result = {"schema_version": 1, "package_id": None, "errors": [], "gaps": [], "summary": {}, "publishable": False}

    def issue(code, location, message, kind="errors"):
        result[kind].append({"code": code, "location": location, "message": message})

    def gap(code, location, message):
        issue(code, location, message, "gaps")

    root = Path(root).absolute()

    def safe_path(name):
        if not _text(name) or any(ord(c) < 32 or ord(c) == 127 for c in name) or "\\" in name or PurePosixPath(name).is_absolute() or PurePosixPath(name).as_posix() != name or any(p in ("", ".", "..") for p in name.split("/")):
            issue("unsafe_path", "manifest.files", "文件路径必须是规范包内相对路径")
            return None
        path = root
        for part in PurePosixPath(name).parts:
            path = path / part
            if path.is_symlink():
                issue("unsafe_path", name, "内容包内不允许符号链接")
                return None
        if not path.resolve().is_relative_to(root.resolve()):
            issue("unsafe_path", name, "文件不能超出内容包根目录")
            return None
        return path

    if root.is_symlink() or not root.is_dir():
        issue("unsafe_path", "package", "内容包必须是实际目录")
        return result
    manifest_path = safe_path("manifest.json")
    if manifest_path is None:
        return result
    try:
        manifest = _json(manifest_path.read_bytes())
    except (OSError, ValueError, UnicodeError):
        issue("invalid_manifest", "manifest.json", "清单缺失、不可读或JSON不合法")
        return result
    if not isinstance(manifest, dict):
        issue("invalid_manifest", "manifest.json", "清单必须是对象")
        return result
    result["package_id"] = manifest.get("package_id") if _text(manifest.get("package_id")) else None
    scope = manifest.get("scope")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1 or result["package_id"] is None or manifest.get("kind") not in ("content", "engineering_fixture"):
        issue("invalid_manifest", "manifest.json", "schema_version/package_id/kind不合法")
    if not isinstance(scope, dict):
        scope = {}
    if scope.get("subject") != "数学" or type(scope.get("grade")) is not int or not 1 <= scope["grade"] <= 6 or scope.get("semester") not in ("上", "下") or not isinstance(scope.get("edition_id"), str) or not _text(scope.get("unit")):
        issue("invalid_scope", "manifest.scope", "需提供数学年级/册次/版本字段及单元")
        scope = {}
    files = manifest.get("files")
    if not isinstance(files, dict):
        issue("invalid_manifest", "manifest.files", "files必须为路径到SHA-256的对象")
        return result
    buffers = {}
    for name, digest in files.items():
        path = safe_path(name)
        if path is None:
            continue
        if name == "manifest.json" or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            issue("invalid_hash", name, "清单不能自引用，文件哈希须为小写SHA-256")
            continue
        try:
            data = path.read_bytes()
        except OSError:
            issue("missing_file", name, "声明文件缺失或不可读")
            continue
        if hashlib.sha256(data).hexdigest() != digest:
            issue("hash_mismatch", name, "文件字节与清单哈希不一致")
        buffers[name] = data
    for name in (*COLUMNS, *JSON_FILES):
        if name not in files:
            issue("missing_file", name, "缺少必需文件及哈希声明")

    def records(name):
        if name not in buffers:
            return []
        try:
            reader = csv.DictReader(io.StringIO(buffers[name].decode("utf-8-sig")), strict=True)
            header = reader.fieldnames or []
            if len(header) != len(set(header)):
                issue("duplicate_header", name, "CSV表头重复")
            if not set(COLUMNS[name]).issubset(header):
                issue("missing_column", name, "CSV缺少协议列")
                return []
            rows = []
            for number, row in enumerate(reader, 2):
                if None in row or any(v is None for v in row.values()):
                    issue("invalid_csv", f"{name}:{number}", "行列数与表头不一致")
                    continue
                rows.append((f"{name}:{number}", row))
            return rows
        except (UnicodeError, csv.Error):
            issue("invalid_csv", name, "CSV编码或格式不合法")
            return []

    tables = {}
    locations = {}
    for name in COLUMNS:
        table = {}
        for loc, row in records(name):
            version = _integer(row.get("version"))
            if not _text(row.get("id")) or version is None:
                issue("invalid_record", loc, "id须非空，version须为正整数")
                continue
            key = (row["id"], version)
            if key in table:
                issue("duplicate_id_version", loc, "同类对象id/version重复")
                continue
            row["version"] = version
            table[key] = row
            locations[(name, key)] = loc
        tables[name] = table
    documents = {}
    for name, shape in JSON_FILES.items():
        try:
            value = _json(buffers[name]) if name in buffers else shape()
            if not isinstance(value, shape):
                raise ValueError("类型不符")
            documents[name] = value
        except (ValueError, UnicodeError):
            issue("invalid_json", name, "JSON格式、重复键或顶层类型不合法")
            documents[name] = shape()

    def cell(row, name, shape, loc):
        try:
            value = _json(row[name])
            if not isinstance(value, shape):
                raise ValueError("类型不符")
            return value
        except (ValueError, UnicodeError):
            issue("invalid_field", f"{loc}.{name}", "JSON单元格格式或类型不合法")
            return shape()

    def reference(value, table, loc, optional=False):
        if value is None and optional:
            return None
        if not isinstance(value, dict) or set(value) != {"id", "version"} or not _text(value.get("id")) or type(value.get("version")) is not int or value["version"] < 1:
            issue("invalid_reference", loc, "引用须为id和整数version对象")
            return None
        key = (value["id"], value["version"])
        if key not in table:
            issue("unknown_reference", loc, "引用对象版本不存在")
            return None
        return key

    def source_ref(row, loc):
        try:
            value = _json(row["source_ref"])
        except (ValueError, UnicodeError):
            issue("invalid_reference", loc, "source_ref须为JSON引用或null")
            return None
        key = reference(value, sources, loc, optional=True)
        if key is None:
            gap("source_pending", loc, "缺少已核实来源引用")
        return key

    def timestamp(value, loc, optional=False):
        if optional and not value:
            return None
        try:
            if not isinstance(value, str):
                raise ValueError()
            at = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if at.tzinfo is None:
                raise ValueError()
            return at
        except ValueError:
            issue("invalid_timestamp", loc, "时间须为带时区ISO 8601")
            return None

    def actor(value, loc):
        if not isinstance(value, dict) or value.get("kind") not in ("ai", "human") or not _text(value.get("id")):
            issue("invalid_actor", loc, "操作者须有kind和非空id")
            return None
        return value["kind"]

    sources, objectives, items = (tables[n] for n in COLUMNS)
    for key, row in sources.items():
        loc = locations[("sources.csv", key)]
        if not all(_text(row[k]) for k in ("title", "publisher")) or row["status"] not in ("pending", "checked", "unavailable"):
            issue("invalid_source", loc, "来源名称/发布方/状态不合法")
        if row["url"]:
            try:
                url = urlsplit(row["url"])
                if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
                    raise ValueError()
            except ValueError:
                issue("invalid_url", loc, "来源URL只接受不含账号密码的http/https地址")
        timestamp(row["checked_at"], loc, optional=True)
        if row["status"] != "checked" or not (_text(row["url"]) or _text(row["original_ref"])) or not _text(row["locator"]) or not _text(row["checked_at"]):
            gap("source_pending", loc, "来源身份、定位或核验尚不完整")
    prereqs = {}
    for key, row in objectives.items():
        loc = locations[("objectives.csv", key)]
        grade = _integer(row["grade"])
        if not _text(row["name"]) or grade is None or grade > 6 or row["semester"] not in ("上", "下") or row["role"] not in ("target", "prerequisite") or row["mapping_status"] not in ("pending", "checked"):
            issue("invalid_objective", loc, "目标字段或枚举不合法")
        if row["role"] == "target" and any((grade != scope.get("grade"), row["semester"] != scope.get("semester"), row["unit"] != scope.get("unit"))):
            issue("scope_mismatch", loc, "目标年级/册次/单元不符合包范围")
        if row["role"] == "target" and row["edition_id"] and scope.get("edition_id") and row["edition_id"] != scope["edition_id"]:
            issue("edition_mismatch", loc, "目标与包的教材版本冲突")
        source_ref(row, loc)
        if row["mapping_status"] != "checked" or not _text(row["edition_id"]) or not _text(row["source_locator"]):
            gap("mapping_pending", loc, "教材/目标定位尚未核对")
        prereqs[key] = [r for v in cell(row, "prerequisite_refs", list, loc) if (r := reference(v, objectives, loc)) is not None]
    # Kahn消边检测环，避免深链递归耗尽栈。
    pending = {k: set(v) for k, v in prereqs.items()}
    while pending:
        ready = {k for k, deps in pending.items() if not deps}
        if not ready:
            issue("prerequisite_cycle", "objectives.csv", "先修目标存在循环")
            break
        pending = {k: deps - ready for k, deps in pending.items() if k not in ready}

    item_uses, family_uses, answer_owners = {}, {}, {}
    for key, row in items.items():
        loc = locations[("items.csv", key)]
        if row["origin"] not in ("real_exam", "authoritative", "ai_generated", "legacy_unknown") or not _text(row["stem"]):
            issue("invalid_item", loc, "题目来源类型或题面不合法")
        if row["origin"] not in ("real_exam", "authoritative"):
            gap("origin_not_eligible", loc, "不能进入真实/权威教学主源")
        source_ref(row, loc)
        refs = [r for v in cell(row, "objective_refs", list, loc) if (r := reference(v, objectives, loc)) is not None]
        if not any(objectives[r]["role"] == "target" for r in refs):
            issue("target_required", loc, "题目至少关联一个当前范围目标")
        if any(objectives[r]["mapping_status"] != "checked" for r in refs) or not _text(row["edition_id"]) or not _text(scope.get("edition_id")):
            gap("mapping_pending", loc, "题目或关联目标的教材映射待核")
        editions = {v for v in [row["edition_id"], scope.get("edition_id"), *(objectives[r]["edition_id"] for r in refs if objectives[r]["role"] == "target")] if v}
        if len(editions) > 1:
            issue("edition_mismatch", loc, "题目/目标/包的教材版本冲突")
        if not _text(row["source_locator"]) or not _text(row["family_id"]):
            gap("item_provenance_pending", loc, "题目定位或同源家族待核")
        options = cell(row, "options", dict, loc)
        if not all(_text(k) and isinstance(v, str) for k, v in options.items()):
            issue("invalid_field", loc, "选项必须是文本值对象")
        uses = cell(row, "uses", list, loc)
        if not uses or not all(isinstance(v, str) and v in USES for v in uses) or len(uses) != len(set(v for v in uses if isinstance(v, str))) or ("reserved_check" in uses and len(uses) > 1):
            issue("invalid_uses", loc, "用途须去重，保留验收不可与其它用途混用")
        item_uses[key] = {v for v in uses if isinstance(v, str) and v in USES}
        if row["family_id"]:
            family_uses.setdefault(row["family_id"], set()).update(item_uses[key])
        for figure in cell(row, "figures", list, loc):
            if not isinstance(figure, str) or not figure.startswith("figures/") or PurePosixPath(figure).suffix.lower() not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
                issue("unsafe_figure", loc, "图示仅允许figures/下白名单图像，不能引用教师文件")
                continue
            path = safe_path(figure)
            if path is not None and figure not in buffers:
                issue("missing_figure", loc, "图示缺少文件或哈希声明")
            elif path is not None:
                data = buffers[figure]
                ext = path.suffix.lower()
                ok = (ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or (ext in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8\xff")) or (ext == ".gif" and data[:6] in (b"GIF87a", b"GIF89a")) or (ext == ".webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
                if not ok:
                    issue("invalid_figure", loc, "图示文件头与后缀不符")
        answer = documents["teacher_answers.json"].get(row["answer_key"])
        if not isinstance(answer, dict) or not all(isinstance(answer.get(k), str) for k in ("answer", "solution")):
            issue("unknown_answer", loc, "缺少合法教师答案键引用")
        elif not answer["answer"].strip() or not answer["solution"].strip():
            gap("answer_pending", loc, "答案或解析尚不完整")
        if row["answer_key"] in answer_owners:
            issue("shared_answer_key", loc, "每个题目版本须独占答案键")
        answer_owners[row["answer_key"]] = key
    for family, uses in family_uses.items():
        if "reserved_check" in uses and len(uses) > 1:
            gap("family_pool_conflict", "items.csv", "同一题目家族跨保留与学习/诊断池")

    reviews = {}
    for number, row in enumerate(documents["reviews.json"]):
        loc = f"reviews.json:{number}"
        if not isinstance(row, dict) or not _text(row.get("id")):
            issue("invalid_review", loc, "审核须是含非空id的对象")
            continue
        if row["id"] in reviews:
            issue("duplicate_review_id", loc, "审核id重复")
            continue
        key = reference(row.get("item_ref"), items, loc)
        actor(row.get("actor"), loc)
        at = timestamp(row.get("at"), loc)
        checks = row.get("checks")
        if not isinstance(checks, dict) or not CHECKS.issubset(checks) or not all(checks[k] in ("pending", "pass", "fail") for k in CHECKS):
            issue("invalid_review", loc, "四项审核状态不合法")
            checks = {k: "pending" for k in CHECKS}
        reviews[row["id"]] = {"key": key, "at": at, "checks": checks}
    current, seen_events, revoked_at = {}, set(), {}
    for number, row in enumerate(documents["status_events.json"]):
        loc = f"status_events.json:{number}"
        if not isinstance(row, dict) or not _text(row.get("event_id")):
            issue("invalid_event", loc, "状态事件须有event_id")
            continue
        if row["event_id"] in seen_events:
            issue("duplicate_event_id", loc, "状态事件id重复")
        seen_events.add(row["event_id"])
        key = reference(row.get("subject_ref"), items, loc)
        kind = row.get("event_type")
        who = actor(row.get("actor"), loc)
        at = timestamp(row.get("at"), loc)
        if kind not in ("approved", "revoked", "retired") or not _text(row.get("reason")):
            issue("invalid_event", loc, "事件类型或理由不合法")
        if key is None:
            continue
        previous = current.get(key)
        if "supersedes_event_id" not in row or row["supersedes_event_id"] != (previous["event_id"] if previous else None) or (previous and at and previous["at"] and at < previous["at"]):
            issue("event_chain", loc, "追加事件须接续当前事件且时间不能倒退")
        if previous and previous["kind"] == "retired":
            issue("retired_terminal", loc, "已退役题目版本不能再次改变状态")
        refs = row.get("evidence_refs")
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            issue("invalid_event", loc, "evidence_refs须为审核ID数组")
            refs = []
        passed = []
        for rid in refs:
            review = reviews.get(rid)
            if review is None or review["key"] != key:
                issue("unknown_reference", loc, "事件引用的审核不存在或题目版本不符")
                continue
            if at and review["at"] and review["at"] > at:
                issue("review_after_approval", loc, "不能引用晚于事件的审核")
            if all(review["checks"][k] == "pass" for k in CHECKS) and review["at"]:
                passed.append(review["at"])
            elif kind == "approved":
                gap("review_incomplete", loc, "批准引用的审核未全部通过")
        approved_uses = row.get("scope_uses")
        if not isinstance(approved_uses, list) or not all(isinstance(v, str) and v in USES for v in approved_uses) or len(approved_uses) != len(set(v for v in approved_uses if isinstance(v, str))):
            issue("approval_scope", loc, "scope_uses必须为去重用途数组")
            approved_uses = []
        if kind == "approved":
            if who != "human":
                issue("approval_actor", loc, "内容批准操作者必须声明为人工")
            if not approved_uses or not set(approved_uses).issubset(item_uses.get(key, set())):
                issue("approval_scope", loc, "批准范围必须是题目已声明用途的非空子集")
            if not passed:
                gap("review_incomplete", loc, "缺少先于批准的完整通过审核")
            if key in revoked_at and (not passed or min(passed) <= revoked_at[key]):
                issue("stale_review_after_revocation", loc, "撤回后再批需晚于撤回的通过审核")
        if kind == "revoked" and at:
            revoked_at[key] = at
        current[key] = {"event_id": row["event_id"], "at": at, "kind": kind, "uses": set(approved_uses), "passed": passed}
    approved_versions = {}
    for key in items:
        loc = locations[("items.csv", key)]
        item_reviews = [r for r in reviews.values() if r["key"] == key and r["at"]]
        if not item_reviews:
            gap("review_incomplete", loc, "尚无可定位的内容审核记录")
        else:
            latest_at = max(r["at"] for r in item_reviews)
            unresolved = {k for r in item_reviews if r["at"] == latest_at for k in CHECKS if r["checks"][k] != "pass"}
            if unresolved:
                gap("review_incomplete", loc, "最新审核尚未通过：" + "、".join(sorted(unresolved)))
        event = current.get(key)
        if not event or event["kind"] != "approved":
            gap("not_approved", loc, "题目版本尚未获有效批准或已撤回/退役")
            continue
        approved_versions.setdefault(key[0], []).append(key[1])
        if not item_uses.get(key, set()).issubset(event["uses"]):
            gap("use_not_approved", loc, "题目声明用途未全部获得批准")
        if event["passed"]:
            latest_pass = max(event["passed"])
            if any(r["key"] == key and r["at"] and r["at"] >= latest_pass and "fail" in r["checks"].values() for r in reviews.values()):
                gap("later_failed_review", loc, "引用通过审核后存在未解决的失败审核")
    if any(len(v) > 1 for v in approved_versions.values()):
        gap("multiple_approved_versions", "items.csv", "同一题目不能同时放行多个版本")
    if not items:
        gap("empty_item_pool", "items.csv", "尚无题目实体，不能发布")
    if manifest.get("kind") == "engineering_fixture":
        gap("engineering_fixture", "manifest.kind", "工程夹具不能发布为教学内容")
    result["summary"] = {"sources": len(sources), "objectives": len(objectives), "items": len(items), "errors": len(result["errors"]), "gaps": len(result["gaps"])}
    result["publishable"] = bool(items) and not result["errors"] and not result["gaps"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    parser.add_argument("--publish-check", action="store_true", help="有任何备审缺口也非零退出；不发布")
    args = parser.parse_args()
    report = check_package(args.package)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(bool(report["errors"]) or (args.publish_check and not report["publishable"]))


if __name__ == "__main__":
    raise SystemExit(main())
