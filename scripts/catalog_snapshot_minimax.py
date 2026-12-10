#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""catalog_snapshot_minimax.py — снимок каталога навыков контура MiniMax Code.

Источник загрузки: рантайм MiniMax Code пишет фактически внедрённый каталог в
запись сессии — файл `llm-call.json` в каталоге сессий рантайма (подкаталог
`sessions` внутри `v2` домашнего каталога рантайма, структура
`<YYYY>/<MM>/<DD>/<session>/llm-call.json`)
→ поле `systemPrompt` → блок `<available_skills>`. Читается скриптом, без участия
агента. Имена пакетных навыков имеют вид `<plugin>:<skill>`.

Свежесть: реестр рантайма держит разобранный фронтматтер в памяти с момента
загрузки и отстаёт от диска. Поэтому снимок валиден только на свежей сессии
(после перезапуска клиента). Скрипт проверяет это сам: если навык на диске
новее журнала сессии — в снимок попадает `freshness.fresh = false` и печатается
предупреждение (вердикт при этом не выставляется вручную).

Расчёт diff и вердикта делает `scripts/catalog_gate.py` (тот же канон
skill-catalog-snapshot/v1), поэтому поля снимка и пересчёт гейта не расходятся.

Использование:
    python scripts/catalog_snapshot_minimax.py                 # последняя сессия
    python scripts/catalog_snapshot_minimax.py --session-log PATH
    python scripts/catalog_snapshot_minimax.py --out PATH      # другой снимок
    python scripts/catalog_snapshot_minimax.py --json

Коды выхода:
    0 — снимок записан, свежий, вердикт PASS
    1 — снимок записан, но он несвежий (диск новее журнала сессии) либо вердикт FAIL
    2 — ошибка запуска (нет журнала сессии, нет блока available_skills)

Зависимости: stdlib only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.dont_write_bytecode = True

__version__ = "1.0.0"

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parent
SNAPSHOT_REL = ("memory", "catalog-snapshot.json")
SKILL_FILE = "SKILL.md"
AVAILABLE_RE = re.compile(r"<available_skills>(.*?)</available_skills>", re.S)
LINE_RE = re.compile(r"^\s*-\s+(.+?)\s*$")


def load_gate(root: Path):
    """Загружает catalog_gate.py рядом (без sys.path pollution)."""
    import importlib.util

    path = root / "scripts" / "catalog_gate.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("catalog_gate", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def find_latest_session_log(home: Path):
    """Последний llm-call.json по датам сессий."""
    base = home / "v2" / "sessions"
    if not base.is_dir():
        return None
    candidates = sorted(base.glob("*/*/*/*/llm-call.json"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def parse_available_skills(system_prompt: str):
    """Имена и описания из блока <available_skills>."""
    m = AVAILABLE_RE.search(system_prompt)
    if not m:
        return None
    entries = []
    for line in m.group(1).splitlines():
        lm = LINE_RE.match(line)
        if not lm:
            continue
        body = lm.group(1)
        name, sep, desc = body.partition(": ")
        entries.append((name.strip(), desc.strip() if sep else ""))
    return entries


def build_file_side(root: Path, plugin: str, gate):
    """Файловая сторона: навыки плагина с каноном фронтматтера."""
    skills = []
    skills_dir = root / "skills"
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir()):
            if not child.is_dir():
                continue
            md = child / SKILL_FILE
            if not md.is_file():
                continue
            fm = gate.read_disk_skill(root, child.name) or {}
            skills.append({
                "name": fm.get("name") or child.name,
                "catalog_name": "%s:%s" % (plugin, fm.get("name") or child.name),
                "scope": "plugin:%s" % plugin,
                "frontmatter": {
                    "name": fm.get("name"),
                    "description_present": bool(fm.get("description")),
                    "yaml_ok": fm.get("yaml_ok"),
                    "triggers_form": fm.get("triggers_form"),
                    "contract_present": fm.get("contract_present"),
                    "depends_on_present": fm.get("depends_on_present"),
                },
            })
    return {"count": len(skills), "skills": skills}


def newest_skill_mtime(root: Path):
    newest = 0.0
    skills_dir = root / "skills"
    if not skills_dir.is_dir():
        return newest
    for md in skills_dir.glob("*/" + SKILL_FILE):
        try:
            newest = max(newest, md.stat().st_mtime)
        except OSError:
            continue
    return newest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Снимок каталога навыков контура MiniMax Code (канон skill-catalog-snapshot/v1).")
    parser.add_argument("--root", default=None, help="корень плагина (по умолчанию — родитель scripts/)")
    parser.add_argument("--home", default=None, help="корень рантайма (по умолчанию — домашний каталог рантайма)")
    parser.add_argument("--session-log", default=None, help="журнал сессии llm-call.json")
    parser.add_argument("--out", default=None, help="куда записать снимок")
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else DEFAULT_ROOT
    home = Path(args.home).resolve() if args.home else (Path.home() / ".minimax")

    gate = load_gate(root)
    if gate is None:
        print("ОШИБКА: не найден scripts/catalog_gate.py в %s" % root, file=sys.stderr)
        return 2

    session_log = Path(args.session_log).resolve() if args.session_log else find_latest_session_log(home)
    if session_log is None or not session_log.is_file():
        print("ОШИБКА: не найден журнал сессии (llm-call.json) под %s" % home, file=sys.stderr)
        return 2

    try:
        data = json.loads(session_log.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print("ОШИБКА: не читается %s: %s" % (session_log, e), file=sys.stderr)
        return 2

    system_prompt = data.get("systemPrompt")
    if not isinstance(system_prompt, str):
        print("ОШИБКА: в журнале сессии нет поля systemPrompt: %s" % session_log, file=sys.stderr)
        return 2

    entries = parse_available_skills(system_prompt)
    if entries is None:
        print("ОШИБКА: в журнале сессии нет блока <available_skills>: %s" % session_log, file=sys.stderr)
        return 2

    names = [n for n, _ in entries]
    bodies = {}
    for n, d in entries:
        if n not in bodies:
            bodies[n] = {"description": d}

    plugin, expected = gate.read_manifest(root)

    snapshot = {
        "canon": gate.CANON,
        "contour": "minimax-code",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "roots": [str(root)],
        "file_side": build_file_side(root, plugin, gate),
        "loader_probe": {
            "method": "session_log:%s#systemPrompt.<available_skills>" % session_log.parent.name,
            "count": len(names),
            "names": names,
            "bodies": bodies,
            "error": None,
        },
        "diff": {"declared_not_loaded": [], "loaded_not_declared": [], "stale": []},
        "canon_violations": [],
        "verdict": None,
    }

    outcome = gate.evaluate(root, plugin, expected, snapshot)
    snapshot["diff"] = {
        "declared_not_loaded": outcome["declared_not_loaded"],
        "loaded_not_declared": outcome["loaded_not_declared"],
        "stale": outcome["stale"],
    }
    snapshot["canon_violations"] = outcome["canon_violations"]
    snapshot["verdict"] = outcome["verdict"]
    # Второй проход: теперь поля снимка согласованы с пересчётом, и гейт не видит
    # расхождения «снимок против себя». Итоговый вердикт и состояние — из него.
    outcome = gate.evaluate(root, plugin, expected, snapshot)

    log_mtime = session_log.stat().st_mtime
    skill_mtime = newest_skill_mtime(root)
    fresh = skill_mtime <= log_mtime
    snapshot["freshness"] = {
        "session_log": str(session_log),
        "session_log_mtime": datetime.fromtimestamp(log_mtime, timezone.utc).isoformat(),
        "newest_skill_mtime": datetime.fromtimestamp(skill_mtime, timezone.utc).isoformat() if skill_mtime else None,
        "fresh": fresh,
        "rule": "снимок валиден только на свежей сессии: реестр рантайма отстаёт от диска",
    }

    out_path = Path(args.out).resolve() if args.out else root.joinpath(*SNAPSHOT_REL)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8", newline="\n")

    if args.json:
        print(json.dumps({
            "out": str(out_path),
            "state": outcome["state"],
            "verdict": outcome["verdict"],
            "expected": len(expected),
            "loaded": len(names),
            "declared_not_loaded": outcome["declared_not_loaded"],
            "stale": outcome["stale"],
            "loaded_not_declared_count": len(outcome["loaded_not_declared"]),
            "fresh": fresh,
            "session_log": str(session_log),
        }, ensure_ascii=False, indent=2))
    else:
        print("снимок записан: %s" % out_path)
        print("сессия:    %s" % session_log.parent.name)
        print("ожидается: %d навыков, загружено по каталогу: %d" % (len(expected), len(names)))
        print("не загружено: %s" % (outcome["declared_not_loaded"] or "нет"))
        print("stale:      %s" % (outcome["stale"] or "нет"))
        print("лишних в каталоге (loaded_not_declared): %d — по канону вердикт не роняет"
              % len(outcome["loaded_not_declared"]))
        print("состояние:  %s (вердикт %s)" % (outcome["state"], outcome["verdict"]))
        if not fresh:
            print("ВНИМАНИЕ: снимок НЕСВЕЖИЙ — навык на диске новее журнала сессии. "
                  "Перезапусти клиент и сними снимок заново.")

    return 0 if (fresh and outcome["state"] == "PASS") else 1


if __name__ == "__main__":
    sys.exit(main())
