#!/usr/bin/env python3
"""Run a shell command, retain its full log, and return bounded output."""
from __future__ import annotations

import argparse
import base64
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True


def bounded_output(text: str, limit: int, log_path: Path) -> str:
    if len(text) <= limit:
        return text
    head = 0
    tail = 0
    for _ in range(3):
        omitted = max(0, len(text) - head - tail)
        marker = (
            f"\n...[compact-mode: пропущено {omitted} символов; "
            f"полный лог: {log_path}]\n"
        )
        available = max(0, limit - len(marker))
        head = available * 3 // 5
        tail = available - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def run_command(command: str, chars: int, log_dir: Path) -> int:
    if os.name == "nt":
        argv = ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        argv = ["/bin/bash", "-lc", command]
    completed = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    raw = completed.stdout or b""
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    log_path = log_dir / f"{stamp}-{uuid.uuid4().hex[:12]}.log"
    log_path.write_bytes(raw)
    text = raw.decode("utf-8", errors="replace")
    output = bounded_output(text, chars, log_path)
    sys.stdout.buffer.write(output.encode("utf-8", errors="replace"))
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--command-b64", required=True)
    parser.add_argument("--chars", type=int, default=4000)
    parser.add_argument("--log-dir", required=True, type=Path)
    args = parser.parse_args()
    if args.chars < 200:
        parser.error("--chars must be >= 200")
    try:
        command = base64.urlsafe_b64decode(args.command_b64.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeError):
        parser.error("invalid --command-b64")
    return run_command(command, args.chars, args.log_dir)


if __name__ == "__main__":
    raise SystemExit(main())
