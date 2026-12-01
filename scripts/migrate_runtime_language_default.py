#!/usr/bin/env python3
"""Migrate a runtime data pack to the D050 Simplified-Chinese default.

Flips the *language fields only* of every ``interface.json`` and ``main.yaml``
found under a runtime's ``data/`` tree from "en" to "zh". Accounts whose stored
preference already says something else — a deliberate "fr", an explicit "zh" —
are left alone, so the script is idempotent and does not erase user choice.

Introduced with the Z22 default-language slice (D050): releases before it
defaulted to English and auto-wrote "en" into per-account settings, so a runtime
inherited from those releases needs its legacy "en" values flipped to match the
new product default.

Usage:
    python3 scripts/migrate_runtime_language_default.py /var/tmp/<runtime>

Audit log: ``<runtime>/migration_language_zh.json``. Every run appends one
entry (even a no-op one), so re-running cannot erase the first run's record.

Known-fixed here (kept as notes so the bugs don't come back):
  * the first version matched ``en\\s*$`` and replaced with ``...zh\\n`` while
    the original newline was not part of the match — injecting a blank line
    into main.yaml on every flip. Now only horizontal trailing whitespace is
    consumed and no newline is added.
  * the first version overwrote the whole log on each run; runs are now
    appended, and a pre-append log is converted to the first entry.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone

RUNTIME = sys.argv[1] if len(sys.argv) > 1 else "/var/tmp/ai-edu-runtime"
DATA = os.path.join(RUNTIME, "data")
LOG = os.path.join(RUNTIME, "migration_language_zh.json")

# Only the system.language line — "response_language:" or "system_language:"
# do not start with the literal "language:" after leading whitespace. The
# newline ending the line is NOT part of the match ($ is zero-width), so the
# replacement must not add one.
_MAIN_YAML_LANGUAGE = re.compile(r"^(\s*language:\s*)en[ \t]*$", re.M)


def flip_interface_json(path: str, changes: list) -> None:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"skip {path}: {exc}")
        return
    before = {k: doc.get(k) for k in ("language", "response_language")}
    if any(doc.get(k) == "en" for k in ("language", "response_language")):
        for key in ("language", "response_language"):
            if doc.get(key) == "en":
                doc[key] = "zh"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        changes.append(
            {
                "file": path,
                "fields": before,
                "after": {k: doc.get(k) for k in ("language", "response_language")},
            }
        )
        print(f"migrated {path}: {before} -> zh")
    else:
        print(f"unchanged {path}: {before}")


def flip_main_yaml(path: str, changes: list) -> None:
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        print(f"skip {path}: {exc}")
        return
    new_text, n = _MAIN_YAML_LANGUAGE.subn(r"\g<1>zh", text)
    if n:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(new_text)
        changes.append(
            {"file": path, "fields": "system.language", "before": "en", "after": "zh"}
        )
        print(f"migrated {path}: system.language en->zh (x{n})")
    else:
        print(f"unchanged {path}")


def append_audit(changes: list) -> str:
    """One log entry per run; a pre-append log becomes the first entry."""
    runs: list = []
    if os.path.exists(LOG):
        try:
            with open(LOG, encoding="utf-8") as fh:
                old = json.load(fh)
            if isinstance(old.get("runs"), list):
                runs = old["runs"]
            elif isinstance(old.get("changes"), list):
                # Log from the first version: keep its record as run zero.
                runs = [{"at": "unknown (pre-append format)", "changes": old["changes"]}]
        except (OSError, ValueError) as exc:
            print(f"keep going despite unreadable log: {exc}")
    runs.append(
        {
            "at": datetime.now(timezone.utc).isoformat(),
            "changed_files": len(changes),
            "changes": changes,
        }
    )
    with open(LOG, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "migration": "D050 zh default; language fields only; en->zh",
                "runs": runs,
            },
            fh,
            ensure_ascii=False,
            indent=2,
        )
        fh.write("\n")
    return LOG


def main() -> None:
    if not os.path.isdir(DATA):
        sys.exit(f"no data/ directory under {RUNTIME!r}")
    changes: list = []
    for root, _dirs, files in os.walk(DATA):
        for name in files:
            path = os.path.join(root, name)
            if name == "interface.json":
                flip_interface_json(path, changes)
            elif name == "main.yaml":
                flip_main_yaml(path, changes)
    log = append_audit(changes)
    print(json.dumps({"changed_files": len(changes), "log": log}))


if __name__ == "__main__":
    main()
