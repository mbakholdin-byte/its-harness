#!/usr/bin/env python3
"""Non-destructive conflict detection and backup for compact mode."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

DISABLE_INSTRUCTION = (
    "Отключите payload-guard через MCPIL_DISABLED=1 или "
    "{\"disabled\": true} в его config.json."
)


def runtime_home() -> Path:
    override = os.environ.get("ITS_COMPACT_MINIMAX_HOME") or os.environ.get("MINIMAX_DATA_DIR")
    return Path(override) if override else Path.home() / ".minimax"


def backup_root() -> Path:
    base = os.environ.get("PLUGIN_DATA") or os.environ.get("MINIMAX_HOOKS_DATA")
    if not base:
        base = str(Path.home() / ".its-harness")
    return Path(base) / "compact-mode" / "backups"


def disabled_environment() -> bool:
    return os.environ.get("MCPIL_DISABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def config_disabled(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("disabled") is True
    except (OSError, ValueError, TypeError):
        return False


def conflict(path: Path) -> dict:
    return {"path": str(path), "instruction": DISABLE_INSTRUCTION}


def conflicts(payload: dict) -> list[dict]:
    if disabled_environment():
        return []
    found = []
    home = runtime_home()
    configs = sorted((home / "v2" / "hook-data" / "projects").glob("*/tool-payload-limits/config.json"))
    for config in configs:
        if not config_disabled(config):
            found.append(conflict(config))

    candidates = [home / "hooks.json"]
    cwd = payload.get("cwd")
    if cwd:
        candidates.append(Path(cwd) / ".minimax" / "hooks.json")
    for path in candidates:
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(data, dict) and data.get("enabled") is False:
            continue
        if "payload_guard.py" in raw or "tool-payload-limits" in raw:
            found.append(conflict(path))

    packaged = home / "plugins" / "tool-payload-limits" / "scripts" / "payload_guard.py"
    if packaged.exists():
        found.append(conflict(packaged))

    unique = []
    seen = set()
    for item in found:
        if item["path"] not in seen:
            seen.add(item["path"])
            unique.append(item)
    return unique


def backup_conflicts(items: list[dict]) -> Path | None:
    for item in items:
        source = Path(item["path"])
        try:
            original = source.read_bytes()
        except OSError:
            continue
        digest = hashlib.sha256(original).hexdigest()[:24]
        destination = backup_root() / digest
        manifest = destination / "manifest.json"
        if manifest.exists():
            return destination
        destination.mkdir(parents=True, exist_ok=True)
        (destination / source.name).write_bytes(original)
        manifest.write_text(
            json.dumps({
                "original_path": str(source),
                "sha256": hashlib.sha256(original).hexdigest(),
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return destination
    return None


def warning(payload: dict) -> str:
    items = conflicts(payload)
    if not items:
        return ""
    backup = backup_conflicts(items)
    return (
        "Обнаружен активный payload-guard. Компактный режим заблокирован, "
        "чтобы два ограничителя не срабатывали вместе. "
        + DISABLE_INSTRUCTION
        + " После этого начните новую сессию. Резервная копия: "
        + (str(backup) if backup else "не создана")
    )
