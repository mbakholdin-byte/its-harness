#!/usr/bin/env python3
"""Opt-in compact mode for MiniMax Code hooks. Stdlib only."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

sys.dont_write_bytecode = True
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DEFAULTS = {
    "enabled": False,
    "read_chars": 20000,
    "bash_chars": 4000,
    "soft_requests": 40,
    "hard_requests": 50,
    "context_soft": 100000,
    "context_hard": 120000,
}
CONFIG_NAME = "compact-mode.json"


def load_config(cwd: Path) -> dict:
    config = dict(DEFAULTS)
    path = cwd / ".minimax" / CONFIG_NAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return config
        for key in DEFAULTS:
            if key in raw and isinstance(raw[key], type(DEFAULTS[key])):
                config[key] = raw[key]
    except (OSError, ValueError, TypeError):
        return dict(DEFAULTS)
    return config


def hook_output(event, updated=None, context=None, deny=None):
    body = {"hookEventName": event}
    if updated is not None:
        body["updatedInput"] = updated
    if context:
        body["additionalContext"] = context
    if deny:
        body["permissionDecision"] = "deny"
        body["permissionDecisionReason"] = deny
    return {"hookSpecificOutput": body} if len(body) > 1 else {}


def state_root() -> Path:
    base = os.environ.get("PLUGIN_DATA") or os.environ.get("MINIMAX_HOOKS_DATA")
    if not base:
        base = str(Path.home() / ".its-harness")
    return Path(base) / "compact-mode"


def state_path(payload) -> Path:
    session = str(payload.get("session_id") or "unknown")
    digest = hashlib.sha256(session.encode("utf-8", errors="replace")).hexdigest()[:24]
    return state_root() / "state" / f"{digest}.json"


def load_state(payload) -> dict:
    try:
        state = json.loads(state_path(payload).read_text(encoding="utf-8"))
        if isinstance(state, dict):
            state.setdefault("requests", 0)
            state.setdefault("turn_id", None)
            state.setdefault("reads", {})
            return state
    except (OSError, ValueError, TypeError):
        pass
    return {"turn_id": None, "requests": 0, "reads": {}}


@contextmanager
def exclusive_file_lock(path: Path):
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def save_state(payload, state) -> None:
    path = state_path(payload)
    with exclusive_file_lock(path):
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)


def record_event(payload, kind, **details) -> None:
    try:
        root = state_root()
        root.mkdir(parents=True, exist_ok=True)
        event = {
            "ts": int(time.time()),
            "kind": kind,
            "session_id": payload.get("session_id"),
            "turn_id": payload.get("turn_id"),
            "tool": payload.get("tool_name"),
            **details,
        }
        with (root / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass


def runtime_db_path() -> Path:
    override = os.environ.get("ITS_COMPACT_RUNTIME_DB")
    if override:
        return Path(override)
    return Path.home() / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite"


def current_context_tokens(payload) -> int:
    path = runtime_db_path()
    session = payload.get("session_id")
    if not session or not path.is_file():
        return 0
    try:
        uri = "file:" + quote(path.resolve().as_posix(), safe="/:") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        con.execute("PRAGMA query_only=ON")
        row = con.execute(
            "SELECT input_tokens + cache_read_tokens "
            "FROM local_runtime_token_usage WHERE session_id = ? "
            "ORDER BY ts DESC, id DESC LIMIT 1",
            (session,),
        ).fetchone()
        con.close()
        return int(row[0]) if row and row[0] is not None else 0
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return 0


def normalized_path(raw, cwd) -> Path:
    path = Path(os.path.expanduser(str(raw)))
    if not path.is_absolute():
        path = cwd / path
    return Path(os.path.normpath(str(path)))


def file_signature(path) -> tuple:
    stat = path.stat()
    return int(stat.st_size), int(stat.st_mtime_ns)


def read_key(path, offset, limit, signature) -> str:
    raw = f"{str(path).casefold()}|{offset}|{limit}|{signature[0]}|{signature[1]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def tool_failed(response) -> bool:
    if not isinstance(response, dict):
        return False
    for key in ("isError", "is_error", "error", "failed"):
        if response.get(key) is True:
            return True
    details = response.get("details")
    return tool_failed(details) if isinstance(details, dict) else False


def read_update(payload, config, state):
    args = dict(payload.get("tool_input") or {})
    raw_path = args.get("path")
    if not raw_path:
        return args, None
    cwd = Path(payload.get("cwd") or os.getcwd())
    path = normalized_path(raw_path, cwd)
    offset = args.get("offset", 1)
    limit = args.get("limit")
    context = None
    updated = dict(args)
    try:
        signature = file_signature(path)
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except (OSError, ValueError):
        return args, None
    lines = text.splitlines(keepends=True)
    start = max(0, int(offset) - 1)
    selected = lines[start:start + int(limit)] if limit is not None else lines[start:]
    chars = config["read_chars"]
    if chars > 0 and sum(len(line) for line in selected) > chars:
        used = 0
        count = 0
        for line in selected:
            if count and used + len(line) > chars:
                break
            used += len(line)
            count += 1
            if used >= chars:
                break
        count = max(1, count)
        updated = {"path": raw_path, "offset": int(offset), "limit": count}
        next_offset = int(offset) + count
        if next_offset <= len(lines):
            context = (
                f"Компактный режим: окно ограничено {chars} символами; "
                f"следующее окно: offset={next_offset}."
            )
    key = read_key(path, int(offset), updated.get("limit"), signature)
    if key in state["reads"]:
        return updated, "Это окно неизменённого файла уже прочитано. Используйте прежний результат или следующий диапазон."
    if updated != args:
        return updated, context
    return args, context


def bash_update(payload, config):
    args = dict(payload.get("tool_input") or {})
    command = args.get("command")
    if not command or args.get("run_in_background") or "compact_bashrun.py" in command:
        return args, None
    runner = Path(__file__).resolve().with_name("compact_bashrun.py")
    encoded = base64.urlsafe_b64encode(command.encode("utf-8")).decode("ascii")
    argv = [
        sys.executable,
        str(runner),
        "--command-b64",
        encoded,
        "--chars",
        str(config["bash_chars"]),
        "--log-dir",
        str(state_root() / "bash-logs"),
    ]
    updated = dict(args)
    if os.name == "nt":
        updated["command"] = subprocess.list2cmdline(argv)
    else:
        updated["command"] = shlex.join(argv)
    return updated, None


def process_post(payload, state):
    tool = payload.get("tool_name")
    args = payload.get("tool_input") or {}
    raw_path = args.get("path") or args.get("file_path")
    if not raw_path:
        return
    cwd = Path(payload.get("cwd") or os.getcwd())
    try:
        path = normalized_path(raw_path, cwd)
    except (OSError, ValueError):
        return
    if tool == "read" and not tool_failed(payload.get("tool_response")):
        try:
            signature = file_signature(path)
        except OSError:
            return
        key = read_key(path, int(args.get("offset", 1)), args.get("limit"), signature)
        state["reads"][key] = {"path": str(path), "ts": int(time.time())}
    elif tool in {"write", "edit", "multiedit"}:
        folded = str(path).casefold()
        state["reads"] = {
            key: value for key, value in state["reads"].items()
            if str(value.get("path", "")).casefold() != folded
        }


def handle(payload: dict, config: dict) -> dict:
    if not config.get("enabled"):
        return {}
    event = payload.get("hook_event_name")
    state = load_state(payload)
    if event == "UserPromptSubmit":
        state["turn_id"] = payload.get("turn_id")
        state["requests"] = 0
        save_state(payload, state)
        return {}
    if event == "PostToolUse":
        process_post(payload, state)
        save_state(payload, state)
        return {}
    if event != "PreToolUse":
        return {}

    try:
        import compact_preflight
        active_conflicts = compact_preflight.conflicts(payload)
    except (OSError, ValueError, TypeError):
        active_conflicts = []
    if active_conflicts:
        backup = compact_preflight.backup_conflicts(active_conflicts)
        record_event(
            payload,
            "preflight_conflict",
            backup=str(backup) if backup else None,
            sources=[item["path"] for item in active_conflicts],
        )
        return {}

    turn_id = payload.get("turn_id")
    if state.get("turn_id") != turn_id:
        state["turn_id"] = turn_id
        state["requests"] = 0
    state["requests"] += 1
    requests = state["requests"]
    contexts = []
    tokens = current_context_tokens(payload) if requests == 1 or requests % 5 == 0 else 0
    if config["context_hard"] > 0 and tokens >= config["context_hard"]:
        reason = (
            f"Контекст {tokens} превысил {config['context_hard']} токенов. "
            "Завершите работу с handoff и продолжите в новой сессии."
        )
        save_state(payload, state)
        record_event(payload, "context_hard", tokens=tokens)
        return hook_output(event, deny=reason)
    if config["hard_requests"] > 0 and requests > config["hard_requests"]:
        reason = (
            f"Лимит {config['hard_requests']} запросов исчерпан. Завершите ход: "
            "цель, сделано, осталось, артефакты, следующий шаг — в handoff; "
            "продолжите в новой сессии."
        )
        save_state(payload, state)
        record_event(payload, "turn_hard", requests=requests)
        return hook_output(event, deny=reason)
    if config["context_soft"] > 0 and tokens >= config["context_soft"]:
        contexts.append(
            f"Компактный режим: контекст {tokens} токенов; выполните компактификацию, "
            "удалив старые результаты инструментов и сохранив решения в файл."
        )
    if requests == config["soft_requests"]:
        contexts.append(
            "Компактный режим: запишите контрольную точку — цель, сделано, "
            "осталось, артефакты и следующий шаг; до жёсткого лимита осталось "
            f"{max(0, config['hard_requests'] - requests)} вызовов."
        )

    tool = payload.get("tool_name")
    updated = None
    deny = None
    if tool == "read":
        new_args, message = read_update(payload, config, state)
        if message and message.startswith("Это окно"):
            deny = message
        else:
            if message:
                contexts.append(message)
            if new_args != (payload.get("tool_input") or {}):
                updated = new_args
    elif tool == "bash":
        new_args, message = bash_update(payload, config)
        if message:
            contexts.append(message)
        if new_args != (payload.get("tool_input") or {}):
            updated = new_args
    save_state(payload, state)
    if deny:
        record_event(payload, "repeat_read")
        return hook_output(event, deny=deny)
    if updated is not None:
        record_event(payload, "rewrite", fields=sorted(updated))
    return hook_output(event, updated=updated, context="\n".join(contexts) or None)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        cwd = Path(payload.get("cwd") or os.getcwd())
        result = handle(payload, load_config(cwd))
        if result:
            sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    except Exception as exc:
        try:
            record_event(payload, "hook_error", error=type(exc).__name__)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
