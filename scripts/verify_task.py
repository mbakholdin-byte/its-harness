#!/usr/bin/env python3
r"""verify_task.py — гейт passing для задач/артефактов Alex.

Только этот скрипт пишет статус "passing" в state — не агент.
Manifest (JSON):
{
  "checks": [
    {"type": "file_exists", "path": "..."},
    {"type": "file_min_size", "path": "...", "min_bytes": 10000},
    {"type": "file_extension", "path": "...", "extensions": ["docx"]},
    {"type": "docx_valid", "path": "...", "min_paragraphs": 10},
    {"type": "xlsx_valid", "path": "...", "min_sheets": 1},
    {"type": "text_contains", "path": "...", "pattern": "regex", "min_count": 1},
    {"type": "http_ok", "url": "http://127.0.0.1:8010/health", "expect_status": 200, "timeout": 5},
    {"type": "tcp_open", "host": "127.0.0.1", "port": 6333, "timeout": 3}
  ]
}

Использование:
  py -3.12 verify_task.py --manifest m.json --task-id T-0081-handoff
  py -3.12 verify_task.py --manifest m.json --task-id X --dry-run   # проверка без записи state
  py -3.12 verify_task.py --register --manifest m.json --task-id X  # фиксация контракта ДО работы (T-0152)
  py -3.12 verify_task.py --report [--days N]                       # объективный verification gap (T-0151)

State: каталог из переменной окружения MAVIS_STATE_DIR (ОБЯЗАТЕЛЬНА, дефолта нет):
  <MAVIS_STATE_DIR>/tasks.json (rolling, last 100).
Записывается КАЖДЫЙ прогон (кроме --dry-run): поле verdict = "passing"|"failed",
status дублирует verdict (обратная совместимость); последняя запись по task_id
вытесняет предыдущую.

Append-only журнал прогонов: <MAVIS_STATE_DIR>/verify-runs.jsonl (T-0151) —
неудачные прогоны НЕ затираются, по ним --report считает verification gap
объективно, без самоотчёта агента.

Реестр контрактов: <MAVIS_STATE_DIR>/manifest-registry.json (T-0152) —
--register фиксирует sha256 манифеста при старте задачи; прогон без регистрации
или с изменённым после регистрации манифестом даёт WARN (риск подгонки
проверки под результат). Перерегистрация с другим хэшем — только с --force.

Manifest читается как utf-8-sig (BOM-устойчиво, см. gotcha PowerShell Out-File).
Паттерн заимствован у Mavis (verify_task.py, 2026-08-16), адаптирован под Alex.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

STATE_DIR_ENV = "MAVIS_STATE_DIR"
_STATE_DIR = None


def state_dir() -> Path:
    """Каталог состояния установки.

    Дефолта нет намеренно: молчаливый расчёт по пустому каталогу даёт ложный
    «нулевой verification gap» (красная линия R10). Если переменная окружения
    не задана — скрипт падает громко, а не считает по умолчанию.
    """
    global _STATE_DIR
    if _STATE_DIR is None:
        raw = (os.environ.get(STATE_DIR_ENV) or "").strip()
        if not raw:
            raise SystemExit(
                "ERR: state-каталог не сконфигурирован.\n"
                "     Задайте переменную окружения %s=<путь к каталогу состояния>.\n"
                "     Молчаливый дефолт запрещён: расчёт по пустому каталогу даёт "
                "ложный «нулевой gap» (красная линия R10)." % STATE_DIR_ENV
            )
        _STATE_DIR = Path(raw).expanduser()
    return _STATE_DIR


def state_file(name: str) -> Path:
    return state_dir() / name


MAX_STATE = 100


def _path(c):
    return Path(c["path"]).expanduser()


def check_file_exists(c):
    return _path(c).exists()


def check_file_min_size(c):
    p = _path(c)
    return p.exists() and p.stat().st_size >= c.get("min_bytes", 1)


def check_file_extension(c):
    return _path(c).suffix.lstrip(".").lower() in [e.lower() for e in c.get("extensions", [])]


def check_docx_valid(c):
    p = _path(c)
    if not p.exists() or not zipfile.is_zipfile(p):
        return False
    with zipfile.ZipFile(p) as z:
        if "word/document.xml" not in z.namelist():
            return False
        xml = z.read("word/document.xml").decode("utf-8", errors="ignore")
    paragraphs = xml.count("<w:p ") + xml.count("<w:p>")
    return paragraphs >= c.get("min_paragraphs", 1)


def check_xlsx_valid(c):
    p = _path(c)
    if not p.exists() or not zipfile.is_zipfile(p):
        return False
    with zipfile.ZipFile(p) as z:
        names = z.namelist()
        if "xl/workbook.xml" not in names:
            return False
        wb = z.read("xl/workbook.xml").decode("utf-8", errors="ignore")
        sheets = wb.count("<sheet ")
        # битые shared strings / отсутствие листов = невалидно
        return sheets >= c.get("min_sheets", 1)


def check_text_contains(c):
    p = _path(c)
    if not p.exists():
        return False
    text = p.read_text(encoding="utf-8", errors="ignore")
    return len(re.findall(c["pattern"], text)) >= c.get("min_count", 1)


def check_http_ok(c):
    # T-0153: гейт для infra-задач (класс D) — сервис отвечает на health
    import urllib.request
    try:
        req = urllib.request.Request(c["url"], method="GET")
        with urllib.request.urlopen(req, timeout=c.get("timeout", 5)) as resp:
            return resp.status == c.get("expect_status", 200)
    except Exception:
        return False


def check_tcp_open(c):
    # T-0153: гейт для infra-задач (класс D) — порт слушается
    import socket
    try:
        with socket.create_connection((c["host"], int(c["port"])), timeout=c.get("timeout", 3)):
            return True
    except Exception:
        return False


CHECKS = {
    "file_exists": check_file_exists,
    "file_min_size": check_file_min_size,
    "file_extension": check_file_extension,
    "docx_valid": check_docx_valid,
    "xlsx_valid": check_xlsx_valid,
    "text_contains": check_text_contains,
    "http_ok": check_http_ok,
    "tcp_open": check_tcp_open,
}


def manifest_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _load_registry():
    reg_file = state_file("manifest-registry.json")
    if reg_file.exists():
        return json.loads(reg_file.read_text(encoding="utf-8"))
    return {}


def register_manifest(manifest_path, task_id, force):
    h = manifest_hash(manifest_path)
    reg = _load_registry()
    old = reg.get(task_id)
    if old and old["manifest_hash"] != h and not force:
        print(f"✗ {task_id}: уже зарегистрирован другой манифест "
              f"({old['registered_at']}); перерегистрация — только с --force")
        return 2
    entry = {
        "manifest_hash": h,
        "manifest_path": str(Path(manifest_path).resolve()),
        "registered_at": datetime.now(timezone.utc).isoformat(),
    }
    if old and old["manifest_hash"] != h:
        entry["replaces_hash"] = old["manifest_hash"]
    reg[task_id] = entry
    reg_file = state_file("manifest-registry.json")
    reg_file.parent.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✓ {task_id}: манифест зарегистрирован (sha256 {h[:12]}…)")
    return 0


def registry_warnings(manifest_path, task_id):
    reg = _load_registry()
    entry = reg.get(task_id)
    if not entry:
        return ["манифест не зарегистрирован: контракт не зафиксирован до начала работы "
                "(--register при старте задачи)"]
    if entry["manifest_hash"] != manifest_hash(manifest_path):
        return ["манифест изменён после регистрации при старте — "
                "риск подгонки проверки под результат"]
    return []


def append_run(entry):
    runs_file = state_file("verify-runs.jsonl")
    runs_file.parent.mkdir(parents=True, exist_ok=True)
    with runs_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def report(days):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    runs, skipped_test = [], 0
    runs_file = state_file("verify-runs.jsonl")
    if runs_file.exists():
        for line in runs_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if r["task_id"].startswith("test-"):
                skipped_test += 1
                continue
            if datetime.fromisoformat(r["ts"]) >= cutoff:
                runs.append(r)
    if not runs:
        print(f"verify-runs за {days} дн.: прогонов нет"
              + (f" (тестовых пропущено: {skipped_test})" if skipped_test else ""))
        return 0
    by_task = {}
    for r in runs:
        by_task.setdefault(r["task_id"], []).append(r)
    first_pass, gap, unresolved = [], [], []
    for tid, trs in by_task.items():
        if trs[0]["verdict"] == "failed":
            if any(t["verdict"] == "passing" for t in trs[1:]):
                gap.append(tid)
            else:
                unresolved.append(tid)
        else:
            first_pass.append(tid)
    warned = sum(1 for r in runs if r.get("warnings"))
    print(f"verify-runs за {days} дн.: прогонов {len(runs)}, задач {len(by_task)}"
          + (f" (тестовых пропущено: {skipped_test})" if skipped_test else ""))
    print(f"  первый прогон passing:           {len(first_pass)}")
    print(f"  verification gap (fail→passing): {len(gap)}")
    print(f"  fail без последующего passing:   {len(unresolved)}")
    print(f"  прогонов с WARN реестра:         {warned}")
    if gap:
        print("  поймано гейтом: " + ", ".join(sorted(gap)))
    if unresolved:
        print("  висят в fail: " + ", ".join(sorted(unresolved)))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest")
    ap.add_argument("--task-id")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--register", action="store_true",
                    help="зафиксировать манифест как контракт при старте задачи")
    ap.add_argument("--force", action="store_true",
                    help="перерегистрировать манифест с другим хэшем")
    ap.add_argument("--report", action="store_true",
                    help="сводка по журналу verify-runs.jsonl (объективный verification gap)")
    ap.add_argument("--days", type=int, default=30)
    args = ap.parse_args()

    # State-каталог обязателен: без него расчёт «нулевого gap» был бы ложным (R10).
    state_dir()

    if args.report:
        return report(args.days)

    if not args.manifest or not args.task_id:
        print("✗ нужны --manifest и --task-id (кроме режима --report)")
        return 1

    if args.register:
        return register_manifest(args.manifest, args.task_id, args.force)

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8-sig"))
    checks = manifest.get("checks", [])
    if not checks:
        print("✗ manifest без checks — отказ")
        return 1

    passed, failed = 0, 0
    failed_specs = []
    for spec in checks:
        fn = CHECKS.get(spec.get("type"))
        ok = bool(fn and fn(spec))
        if ok:
            passed += 1
            target = spec.get("path") or spec.get("pattern") or spec.get("url") or f"{spec.get('host', '')}:{spec.get('port', '')}"
            print(f"  [PASS] {spec['type']}: {target}")
        else:
            failed += 1
            failed_specs.append(spec)
            print(f"  [FAIL] {spec}")

    if args.dry_run:
        verdict = "DRY-RUN OK" if not failed else "FAIL"
        print(f"{'✓' if not failed else '✗'} {args.task_id}: {verdict} ({passed} pass, {failed} fail)")
        return 0 if not failed else 1

    warnings = registry_warnings(args.manifest, args.task_id)
    for w in warnings:
        print(f"  [WARN] {w}")

    verdict = "failed" if failed else "passing"
    state = {"tasks": []}
    state_file_path = state_file("tasks.json")
    if state_file_path.exists():
        state = json.loads(state_file_path.read_text(encoding="utf-8"))
    state["tasks"] = [t for t in state["tasks"] if t.get("task_id") != args.task_id]
    state["tasks"].append({
        "task_id": args.task_id,
        "status": verdict,
        "verdict": verdict,
        "checks_passed": passed,
        "checks_total": len(checks),
        "verified_at": datetime.now(timezone.utc).isoformat(),
    })
    state["tasks"] = state["tasks"][-MAX_STATE:]
    state_file_path.parent.mkdir(parents=True, exist_ok=True)
    state_file_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    append_run({
        "ts": datetime.now(timezone.utc).isoformat(),
        "task_id": args.task_id,
        "verdict": verdict,
        "checks_passed": passed,
        "checks_total": len(checks),
        "failed_checks": failed_specs,
        "manifest": str(Path(args.manifest).resolve()),
        "manifest_hash": manifest_hash(args.manifest),
        "warnings": warnings,
    })
    if failed:
        print(f"✗ {args.task_id}: FAIL ({passed} pass, {failed} fail), state записан")
        return 1
    print(f"✓ {args.task_id}: PASSING ({passed}/{len(checks)} checks), state записан")
    return 0


if __name__ == "__main__":
    sys.exit(main())
