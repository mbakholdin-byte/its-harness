#!/usr/bin/env python3
"""Offline acceptance tests for the opt-in compact mode. Stdlib only."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE / "compact_mode.py"
RUNNER_PATH = HERE / "compact_bashrun.py"
PREFLIGHT_PATH = HERE / "compact_preflight.py"
SESSION_START_PATH = HERE / "session_start.py"


def load_named_module(path, name):
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_module():
    return load_named_module(MODULE_PATH, "compact_mode")


def load_preflight():
    return load_named_module(PREFLIGHT_PATH, "compact_preflight")


compact = load_module()
preflight = load_preflight()


class CompactModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.plugin_data = self.root / "plugin-data"
        self.plugin_data.mkdir()
        self.old_plugin_data = os.environ.get("PLUGIN_DATA")
        self.old_db = os.environ.get("ITS_COMPACT_RUNTIME_DB")
        self.old_home = os.environ.get("ITS_COMPACT_MINIMAX_HOME")
        self.old_mcpil = os.environ.get("MCPIL_DISABLED")
        os.environ["PLUGIN_DATA"] = str(self.plugin_data)
        os.environ.pop("ITS_COMPACT_RUNTIME_DB", None)
        os.environ.pop("ITS_COMPACT_MINIMAX_HOME", None)
        os.environ.pop("MCPIL_DISABLED", None)
        self.file = self.cwd / "large.txt"
        self.file.write_text(
            "".join(f"line-{i:03d}-" + "x" * 90 + "\n" for i in range(200)),
            encoding="utf-8",
        )
        self.config = {
            "enabled": True,
            "read_chars": 8000,
            "bash_chars": 4000,
            "soft_requests": 40,
            "hard_requests": 50,
            "context_soft": 100000,
            "context_hard": 120000,
        }

    def tearDown(self):
        if self.old_plugin_data is None:
            os.environ.pop("PLUGIN_DATA", None)
        else:
            os.environ["PLUGIN_DATA"] = self.old_plugin_data
        if self.old_db is None:
            os.environ.pop("ITS_COMPACT_RUNTIME_DB", None)
        else:
            os.environ["ITS_COMPACT_RUNTIME_DB"] = self.old_db
        if self.old_home is None:
            os.environ.pop("ITS_COMPACT_MINIMAX_HOME", None)
        else:
            os.environ["ITS_COMPACT_MINIMAX_HOME"] = self.old_home
        if self.old_mcpil is None:
            os.environ.pop("MCPIL_DISABLED", None)
        else:
            os.environ["MCPIL_DISABLED"] = self.old_mcpil
        self.temp.cleanup()

    def payload(self, event="PreToolUse", tool="glob", path=None, command=None,
                timeout=None, background=False, turn="turn-1", session="session-1",
                tool_input=None, response=None):
        args = dict(tool_input or {})
        if path is not None:
            args["path"] = path
        if command is not None:
            args["command"] = command
        if timeout is not None:
            args["timeout"] = timeout
        if background:
            args["run_in_background"] = True
        return {
            "hook_event_name": event,
            "session_id": session,
            "turn_id": turn,
            "cwd": str(self.cwd),
            "tool_name": tool,
            "tool_input": args,
            "tool_response": response or {"isError": False},
            "tool_use_id": "call-1",
        }

    def handle(self, payload, config=None):
        return compact.handle(payload, config or self.config)

    def make_context_db(self, tokens):
        db = self.root / "runtime.sqlite"
        con = sqlite3.connect(db)
        con.execute(
            "CREATE TABLE local_runtime_token_usage ("
            "id INTEGER, session_id TEXT, ts INTEGER, input_tokens INTEGER, "
            "cache_read_tokens INTEGER)"
        )
        con.execute(
            "INSERT INTO local_runtime_token_usage VALUES (1, 'session-1', 1, ?, ?)",
            (tokens // 2, tokens - tokens // 2),
        )
        con.commit()
        con.close()
        os.environ["ITS_COMPACT_RUNTIME_DB"] = str(db)
        return db

    def make_payload_guard(self, disabled=False, malformed=False):
        home = self.root / "minimax-home"
        guard_dir = home / "v2" / "hook-data" / "projects" / "demo" / "tool-payload-limits"
        guard_dir.mkdir(parents=True)
        config = guard_dir / "config.json"
        if malformed:
            config.write_text("{broken", encoding="utf-8")
        else:
            config.write_text(json.dumps({"disabled": disabled}), encoding="utf-8")
        (guard_dir / "payload_guard.py").write_text("# test guard\n", encoding="utf-8")
        os.environ["ITS_COMPACT_MINIMAX_HOME"] = str(home)
        return config

    def test_implementation_exists(self):
        self.assertIsNotNone(compact, "compact_mode.py is not implemented")

    @unittest.skipIf(compact is None, "implementation missing")
    def test_disabled_is_silent_and_does_not_write(self):
        result = self.handle(self.payload(tool="read", path=str(self.file)), {"enabled": False})
        self.assertEqual(result, {})
        self.assertFalse((self.plugin_data / "compact-mode").exists())

    @unittest.skipIf(compact is None, "implementation missing")
    def test_load_config_opt_in(self):
        self.assertFalse(compact.load_config(self.cwd)["enabled"])
        config_dir = self.cwd / ".minimax"
        config_dir.mkdir()
        (config_dir / "compact-mode.json").write_text(
            json.dumps({"enabled": True, "read_chars": 1234}), encoding="utf-8"
        )
        loaded = compact.load_config(self.cwd)
        self.assertTrue(loaded["enabled"])
        self.assertEqual(loaded["read_chars"], 1234)

    @unittest.skipIf(compact is None, "implementation missing")
    def test_invalid_config_fails_open_disabled(self):
        config_dir = self.cwd / ".minimax"
        config_dir.mkdir()
        (config_dir / "compact-mode.json").write_text("{broken", encoding="utf-8")
        self.assertFalse(compact.load_config(self.cwd)["enabled"])

    @unittest.skipIf(compact is None, "implementation missing")
    def test_large_read_is_rewritten_before_execution(self):
        result = self.handle(self.payload(tool="read", path=str(self.file)))
        updated = result["hookSpecificOutput"]["updatedInput"]
        self.assertEqual(updated["path"], str(self.file))
        self.assertEqual(updated["offset"], 1)
        self.assertGreaterEqual(updated["limit"], 1)
        self.assertLess(updated["limit"], 200)
        self.assertIn("следующее окно", result["hookSpecificOutput"]["additionalContext"])

    @unittest.skipIf(compact is None, "implementation missing")
    def test_small_read_is_unchanged(self):
        small = self.cwd / "small.txt"
        small.write_text("short", encoding="utf-8")
        self.assertEqual(self.handle(self.payload(tool="read", path=str(small))), {})

    @unittest.skipIf(compact is None, "implementation missing")
    def test_explicit_read_range_is_reduced_to_char_budget(self):
        result = self.handle(self.payload(
            tool="read", path=str(self.file), tool_input={"path": str(self.file), "offset": 5, "limit": 150}
        ))
        updated = result["hookSpecificOutput"]["updatedInput"]
        self.assertEqual(updated["offset"], 5)
        self.assertLess(updated["limit"], 150)

    @unittest.skipIf(compact is None, "implementation missing")
    def test_read_char_limit_zero_disables_rewrite(self):
        self.config["read_chars"] = 0
        self.assertEqual(self.handle(self.payload(tool="read", path=str(self.file))), {})

    @unittest.skipIf(compact is None, "implementation missing")
    def test_unchanged_successful_window_is_denied_on_repeat(self):
        first = self.handle(self.payload(tool="read", path=str(self.file)))
        updated = first["hookSpecificOutput"]["updatedInput"]
        self.handle(self.payload(
            event="PostToolUse", tool="read", tool_input=updated, response={"isError": False}
        ))
        second = self.handle(self.payload(tool="read", path=str(self.file)))
        self.assertEqual(second["hookSpecificOutput"]["permissionDecision"], "deny")

    @unittest.skipIf(compact is None, "implementation missing")
    def test_failed_read_can_be_retried(self):
        first = self.handle(self.payload(tool="read", path=str(self.file)))
        updated = first["hookSpecificOutput"]["updatedInput"]
        self.handle(self.payload(
            event="PostToolUse", tool="read", tool_input=updated, response={"isError": True}
        ))
        second = self.handle(self.payload(tool="read", path=str(self.file)))
        self.assertNotIn("permissionDecision", second.get("hookSpecificOutput", {}))

    @unittest.skipIf(compact is None, "implementation missing")
    def test_changed_file_can_be_read_again(self):
        first = self.handle(self.payload(tool="read", path=str(self.file)))
        updated = first["hookSpecificOutput"]["updatedInput"]
        self.handle(self.payload(event="PostToolUse", tool="read", tool_input=updated))
        with self.file.open("a", encoding="utf-8") as stream:
            stream.write("changed\n")
        second = self.handle(self.payload(tool="read", path=str(self.file)))
        self.assertNotIn("permissionDecision", second.get("hookSpecificOutput", {}))

    @unittest.skipIf(compact is None, "implementation missing")
    def test_soft_turn_budget_adds_checkpoint_instruction(self):
        self.config["soft_requests"] = 2
        self.handle(self.payload(tool="glob"))
        result = self.handle(self.payload(tool="glob"))
        self.assertIn("контрольную точку", result["hookSpecificOutput"]["additionalContext"])

    @unittest.skipIf(compact is None, "implementation missing")
    def test_hard_turn_budget_denies_next_tool_call(self):
        self.config["hard_requests"] = 2
        self.handle(self.payload(tool="glob"))
        self.handle(self.payload(tool="glob"))
        result = self.handle(self.payload(tool="glob"))
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("handoff", result["hookSpecificOutput"]["permissionDecisionReason"])

    @unittest.skipIf(compact is None, "implementation missing")
    def test_new_turn_resets_request_budget(self):
        self.config["hard_requests"] = 2
        self.handle(self.payload(tool="glob", turn="turn-1"))
        self.handle(self.payload(tool="glob", turn="turn-1"))
        result = self.handle(self.payload(tool="glob", turn="turn-2"))
        self.assertNotIn("permissionDecision", result.get("hookSpecificOutput", {}))

    @unittest.skipIf(compact is None, "implementation missing")
    def test_bash_is_rewritten_with_base64_and_timeout_preserved(self):
        result = self.handle(self.payload(tool="bash", command="Write-Output 1", timeout=30))
        updated = result["hookSpecificOutput"]["updatedInput"]
        self.assertIn("compact_bashrun.py", updated["command"])
        self.assertIn("--command-b64", updated["command"])
        self.assertEqual(updated["timeout"], 30)
        self.assertNotIn("permissionDecision", result["hookSpecificOutput"])
        encoded = updated["command"].split("--command-b64", 1)[1].strip().split()[0].strip('"')
        self.assertEqual(base64.urlsafe_b64decode(encoded).decode("utf-8"), "Write-Output 1")

    @unittest.skipIf(compact is None, "implementation missing")
    def test_background_bash_is_unchanged(self):
        result = self.handle(self.payload(tool="bash", command="long-job", background=True))
        self.assertEqual(result, {})

    @unittest.skipIf(compact is None or not RUNNER_PATH.exists(), "runner missing")
    def test_runner_preserves_full_log_output_limit_and_exit_code(self):
        log_dir = self.plugin_data / "logs"
        command = "1..300 | ForEach-Object { Write-Output ('line-' + $_ + '-' + ('x' * 80)) }; exit 7"
        completed = subprocess.run(
            [sys.executable, str(RUNNER_PATH), "--command-b64",
             base64.urlsafe_b64encode(command.encode("utf-8")).decode("ascii"),
             "--chars", "1000", "--log-dir", str(log_dir)],
            capture_output=True, timeout=30,
        )
        stdout = completed.stdout.decode("utf-8", errors="replace")
        self.assertEqual(completed.returncode, 7, completed.stderr.decode("utf-8", errors="replace"))
        self.assertLessEqual(len(stdout), 1000)
        self.assertIn("line-1", stdout)
        self.assertIn("line-300", stdout)
        logs = list(log_dir.glob("*.log"))
        self.assertEqual(len(logs), 1)
        full = logs[0].read_text(encoding="utf-8", errors="replace")
        self.assertIn("line-150", full)

    @unittest.skipIf(compact is None, "implementation missing")
    def test_context_soft_threshold_warns(self):
        self.make_context_db(100000)
        result = self.handle(self.payload(tool="glob"))
        self.assertIn("компактификац", result["hookSpecificOutput"]["additionalContext"].lower())

    @unittest.skipIf(compact is None, "implementation missing")
    def test_context_hard_threshold_denies(self):
        self.make_context_db(120001)
        result = self.handle(self.payload(tool="glob"))
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("120000", result["hookSpecificOutput"]["permissionDecisionReason"])

    @unittest.skipIf(compact is None, "implementation missing")
    def test_missing_context_db_fails_open(self):
        os.environ["ITS_COMPACT_RUNTIME_DB"] = str(self.root / "missing.sqlite")
        result = self.handle(self.payload(tool="glob"))
        self.assertNotIn("permissionDecision", result.get("hookSpecificOutput", {}))

    @unittest.skipIf(compact is None, "implementation missing")
    def test_default_read_limit_does_not_multiply_runtime_calls(self):
        self.assertEqual(compact.DEFAULTS["read_chars"], 20000)

    @unittest.skipIf(compact is None, "implementation missing")
    def test_parallel_state_writes_do_not_fail(self):
        from concurrent.futures import ThreadPoolExecutor
        payload = self.payload(tool="glob")
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: compact.save_state(payload, {"turn_id": "turn-1", "requests": 1, "reads": {}}), range(24)))
        state = json.loads(compact.state_path(payload).read_text(encoding="utf-8"))
        self.assertEqual(state["requests"], 1)

    @unittest.skipIf(compact is None, "implementation missing")
    def test_cli_emits_utf8_context_without_unicode_error(self):
        config_dir = self.cwd / ".minimax"
        config_dir.mkdir()
        (config_dir / "compact-mode.json").write_text(
            json.dumps({"enabled": True, "read_chars": 8000}), encoding="utf-8"
        )
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        completed = subprocess.run(
            [sys.executable, str(MODULE_PATH)],
            input=json.dumps(self.payload(tool="read", path=str(self.file))),
            text=True, encoding="utf-8", errors="replace",
            capture_output=True, env=env, timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("следующее окно", context)

    def test_preflight_exists(self):
        self.assertIsNotNone(preflight, "compact_preflight.py is not implemented")

    @unittest.skipIf(preflight is None, "preflight missing")
    def test_active_payload_guard_blocks_compact_and_preserves_original(self):
        config = self.make_payload_guard(disabled=False)
        original = config.read_bytes()
        result = self.handle(self.payload(tool="glob"))
        self.assertEqual(result, {})
        manifests = list((self.plugin_data / "compact-mode" / "backups").glob("*/manifest.json"))
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
        self.assertEqual(manifest["original_path"], str(config))
        self.assertEqual(manifest["sha256"], hashlib.sha256(original).hexdigest())
        backup = manifests[0].parent / config.name
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(config.read_bytes(), original)

    @unittest.skipIf(preflight is None, "preflight missing")
    def test_disabled_payload_guard_allows_compact(self):
        self.make_payload_guard(disabled=True)
        self.assertEqual(preflight.conflicts(self.payload()), [])
        result = self.handle(self.payload(tool="glob"))
        self.assertNotIn("permissionDecision", result.get("hookSpecificOutput", {}))

    @unittest.skipIf(preflight is None, "preflight missing")
    def test_minimax_data_dir_is_used_as_runtime_home(self):
        home = self.root / "runtime-home"
        os.environ["MINIMAX_DATA_DIR"] = str(home)
        self.assertEqual(preflight.runtime_home(), home)
        os.environ.pop("MINIMAX_DATA_DIR", None)

    @unittest.skipIf(preflight is None, "preflight missing")
    def test_mcpil_disabled_env_allows_compact(self):
        self.make_payload_guard(disabled=False)
        os.environ["MCPIL_DISABLED"] = "1"
        self.assertEqual(preflight.conflicts(self.payload()), [])

    @unittest.skipIf(preflight is None, "preflight missing")
    def test_malformed_payload_guard_config_still_blocks(self):
        config = self.make_payload_guard(malformed=True)
        original = config.read_bytes()
        self.assertNotEqual(preflight.conflicts(self.payload()), [])
        self.assertEqual(config.read_bytes(), original)

    @unittest.skipIf(preflight is None, "preflight missing")
    def test_conflict_backup_is_idempotent(self):
        self.make_payload_guard(disabled=False)
        conflicts = preflight.conflicts(self.payload())
        first = preflight.backup_conflicts(conflicts)
        second = preflight.backup_conflicts(conflicts)
        self.assertEqual(first, second)
        self.assertEqual(len(list((self.plugin_data / "compact-mode" / "backups").glob("*/manifest.json"))), 1)

    @unittest.skipIf(preflight is None, "preflight missing")
    def test_session_start_warns_with_disable_instruction(self):
        self.make_payload_guard(disabled=False)
        completed = subprocess.run(
            [sys.executable, str(SESSION_START_PATH)],
            input=json.dumps(self.payload(event="SessionStart", tool="")),
            text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        message = json.loads(completed.stdout)["systemMessage"]
        self.assertIn("payload-guard", message)
        self.assertIn("MCPIL_DISABLED=1", message)
        self.assertIn("disabled", message)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    unittest.main(verbosity=2)
