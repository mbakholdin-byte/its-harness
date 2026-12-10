r"""
quality-log.py — T-0104: лёгкий сбор метрик качества harness (ETALON #4).

Метрики:
  verification gap   — внешний гейт (verify_task/check-harness/review-loop)
                       поймал ошибку, которую агент собирался отдать как «готово»
  success@1          — доля задач, решённых с первой попытки (attempts == 1)
  cost-of-recovery   — среднее число попыток до успеха, когда первая не удалась

Журнал: <MAVIS_STATE_DIR>/quality-metrics.jsonl (append-only).
MAVIS_STATE_DIR — переменная окружения, ОБЯЗАТЕЛЬНА: дефолта нет (молчаливый
пустой каталог даёт ложные метрики, красная линия R10).

Формат записи (JSONL):
  {"ts": ISO, "task_id": "T-0104", "attempts": 2,
   "gate_caught": "yes|no|na", "verdict": "done|partial|failed",
   "note": "...", "test": false}

  attempts    — попыток до успеха (циклов «сделал → гейт/проверка → правка» + 1)
  gate_caught — yes: гейт поймал ошибку перед сдачей; no: не поймал / не было
                ошибок; na: гейт не применялся
  test        — служебная тестовая запись (в сводку не входит)

Команды:
  add     — записать результат задачи (см. пример в docstring bottom);
            дедупликация: повторный task_id отклоняется, перезапись — с --force;
            при --attempts > 1 --note обязательна (причина повторных попыток)
  summary — сводка за период [--days N, default 30] + baseline из tasks.json
  list    — построчный вывод журнала за период [--days N, default 30]
  verdicts — агрегация verdict-файлов по канону VERDICT_FILE.md
             (*.verdict.md, REVIEW.md под _output/_tasks): доля FAIL,
             ортогональные проходы [--days N, default 30] (T-0163)

Пример (протокол завершения задачи):
  set MAVIS_STATE_DIR=<каталог состояния установки>
  py -3.12 -X utf8 scripts/quality_log.py add ^
      --task-id T-0104 --attempts 2 --gate-caught yes --verdict done ^
      --note "verify_task поймал отсутствие text_contains в манифесте"

Исторический факт об источниках: до 2026-09-22 verify_task.py писал в
state\tasks.json ТОЛЬКО passing-прогоны — gap того периода задним числом не
восстановить, сбор метрик начат 2026-08-28 с нуля. С 2026-09-22 записывается
каждый прогон с полем verdict ("passing"|"failed").
"""

import argparse
import json
import re
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATE_DIR_ENV = "MAVIS_STATE_DIR"
_STATE_DIR = None
COLLECTION_START = "2026-11-11"


def state_dir() -> Path:
    """Каталог состояния установки.

    Дефолта нет намеренно: молчаливый расчёт по пустому каталогу даёт ложные
    метрики качества (красная линия R10). Если переменная окружения не задана —
    скрипт падает громко, а не считает по умолчанию.
    """
    global _STATE_DIR
    if _STATE_DIR is None:
        raw = (os.environ.get(STATE_DIR_ENV) or "").strip()
        if not raw:
            raise SystemExit(
                "ERR: state-каталог не сконфигурирован.\n"
                "     Задайте переменную окружения %s=<путь к каталогу состояния>.\n"
                "     Молчаливый дефолт запрещён: расчёт по пустому каталогу даёт "
                "ложные метрики (красная линия R10)." % STATE_DIR_ENV
            )
        _STATE_DIR = Path(raw).expanduser()
    return _STATE_DIR


def state_file(name: str) -> Path:
    return state_dir() / name

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

VALID_GATE = ("yes", "no", "na")
VALID_VERDICT = ("done", "partial", "failed")


def log(msg):
    print(msg, flush=True)


def read_journal() -> list:
    journal = state_file("quality-metrics.jsonl")
    if not journal.exists():
        return []
    records = []
    with open(journal, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def cmd_add(args):
    if args.gate_caught not in VALID_GATE:
        log(f"FAIL: --gate-caught ∈ {VALID_GATE}")
        sys.exit(1)
    if args.verdict not in VALID_VERDICT:
        log(f"FAIL: --verdict ∈ {VALID_VERDICT}")
        sys.exit(1)
    if args.attempts < 1:
        log("FAIL: --attempts >= 1")
        sys.exit(1)
    if args.attempts > 1 and not (args.note or "").strip():
        log("FAIL: при --attempts > 1 обязательна --note "
            "(причина повторных попыток) — иначе аудит не восстановит причины")
        sys.exit(2)
    # T-0153: na без обоснования запрещён — корзина na 33% (2026-11-01)
    # показала, что пропуск гейта без причины размывает валидационный контракт.
    if args.gate_caught == "na" and not (args.note or "").strip():
        log("FAIL: при --gate-caught na обязательна --note "
            "(обоснование пропуска гейта: класс задачи и почему гейт не применялся "
            "— напр. 'правка ядра, покрыто run_prompt_regress')")
        sys.exit(2)

    # Дедупликация: task_id уже есть среди не-test записей — отказ,
    # осознанная перезапись только через --force (инцидент: дубль T-0108,
    # 2026-08-28). Тестовые записи (--test) дедупликацией не покрываются.
    if not args.test and not args.force:
        existing = {r.get("task_id"): r for r in read_journal() if not r.get("test")}
        prev = existing.get(args.task_id)
        if prev is not None:
            log(f"FAIL: {args.task_id} уже записан в журнал "
                f"(ts={prev.get('ts')}, verdict={prev.get('verdict')}, "
                f"note={prev.get('note', '')!r}) — перезапись только с --force")
            sys.exit(1)

    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "task_id": args.task_id,
        "attempts": args.attempts,
        "gate_caught": args.gate_caught,
        "verdict": args.verdict,
        "note": args.note or "",
        "test": bool(args.test),
    }
    journal = state_file("quality-metrics.jsonl")
    journal.parent.mkdir(parents=True, exist_ok=True)
    with open(journal, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    log(f"записано: {rec['task_id']} attempts={rec['attempts']} "
        f"gate_caught={rec['gate_caught']} verdict={rec['verdict']}"
        f"{' [TEST]' if rec['test'] else ''}")


def compute_metrics(records: list) -> dict:
    """Метрики по списку записей (без test-записей)."""
    prod = [r for r in records if not r.get("test")]
    if not prod:
        return {"n_tasks": 0}

    n = len(prod)
    first_try = sum(1 for r in prod if r.get("attempts", 1) == 1)
    multi = [r.get("attempts", 1) for r in prod if r.get("attempts", 1) > 1]
    gate_yes = sum(1 for r in prod if r.get("gate_caught") == "yes")
    gate_known = sum(1 for r in prod if r.get("gate_caught") in ("yes", "no"))

    return {
        "n_tasks": n,
        "success_at_1": round(first_try / n, 4),
        "first_try": first_try,
        "recovery_avg": round(sum(multi) / len(multi), 2) if multi else None,
        "recovery_n": len(multi),
        "gap_rate": round(gate_yes / gate_known, 4) if gate_known else None,
        "gate_caught_yes": gate_yes,
        "gate_known": gate_known,
    }


def weekly_trend(records: list) -> list:
    prod = [r for r in records if not r.get("test")]
    weeks = defaultdict(list)
    for r in prod:
        try:
            dt = datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))
        except Exception:
            continue
        monday = dt - timedelta(days=dt.weekday())
        weeks[monday.strftime("%Y-%m-%d")].append(r)
    trend = []
    for wk in sorted(weeks):
        m = compute_metrics(weeks[wk])
        m["week_start"] = wk
        trend.append(m)
    return trend


def tasks_json_baseline() -> dict:
    """Baseline из tasks.json: раздельный подсчёт по verdict.

    Записи без поля verdict (до 2026-09-22) считаются passing — verify_task
    тогда записывал только успешные прогоны.
    """
    tasks_json = state_file("tasks.json")
    if not tasks_json.exists():
        return {"available": False}
    try:
        data = json.loads(tasks_json.read_text(encoding="utf-8"))
        tasks = data.get("tasks", [])
    except Exception:
        return {"available": False}
    passing = sum(1 for t in tasks if t.get("verdict", "passing") == "passing")
    return {
        "available": True,
        "records": len(tasks),
        "passing": passing,
        "failed": len(tasks) - passing,
        "note": "записи без verdict (до 2026-09-22) учтены как passing — "
                "verify_task тогда сохранял только успешные прогоны",
    }


def cmd_summary(args):
    records = read_journal()
    if args.days:
        cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
        records = [r for r in records
                   if _ts(r) and _ts(r) >= cutoff]

    m = compute_metrics(records)
    baseline = tasks_json_baseline()

    log(f"=== Quality Metrics (T-0104), период: {args.days or 'всё'} дн. ===")
    if m["n_tasks"] == 0:
        log(f"записей нет — сбор начат {COLLECTION_START}, метрики накопятся")
    else:
        log(f"задач: {m['n_tasks']}")
        log(f"success@1: {m['success_at_1']:.1%} "
            f"({m['first_try']}/{m['n_tasks']} с первой попытки)")
        if m["recovery_avg"] is not None:
            log(f"cost-of-recovery: {m['recovery_avg']:.1f} попыток "
                f"(у {m['recovery_n']} задач с >1 попытки)")
        else:
            log("cost-of-recovery: нет задач с >1 попытки")
        if m["gap_rate"] is not None:
            log(f"verification gap rate: {m['gap_rate']:.1%} "
                f"(гейт поймал в {m['gate_caught_yes']} из {m['gate_known']})")
        else:
            log("verification gap rate: недостаточно данных (gate_caught=na)")

        trend = weekly_trend(records)
        if len(trend) >= 2:
            log("\nтренд по неделям:")
            log(f"  {'неделя':>10} {'задач':>6} {'succ@1':>7} {'recovery':>9}")
            for w in trend:
                rec = f"{w['recovery_avg']:.1f}" if w.get("recovery_avg") else "-"
                log(f"  {w['week_start']:>10} {w['n_tasks']:>6} "
                    f"{w['success_at_1']:>6.0%} {rec:>9}")

    if baseline.get("available"):
        log(f"\nbaseline tasks.json: {baseline['records']} записей, "
            f"passing={baseline['passing']}, failed={baseline['failed']}")
        log(f"  ({baseline['note']})")


def cmd_list(args):
    records = read_journal()
    if args.days:
        cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
        records = [r for r in records if _ts(r) and _ts(r) >= cutoff]
    if not records:
        log(f"записей за {args.days or 'весь период'} дн. нет")
        return
    log(f"=== quality-metrics, последние {args.days or 'все'} дн.: "
        f"{len(records)} записей ===")
    for r in records:
        ts = (r.get("ts") or "")[:16].replace("T", " ")
        note = (r.get("note") or "").strip()
        line = (f"{ts}  {r.get('task_id','?'):<42} "
                f"att={r.get('attempts','?')} gate={r.get('gate_caught','?')} "
                f"{r.get('verdict','?')}")
        if r.get("test"):
            line += " [TEST]"
        if note:
            line += f"  — {note[:120]}"
        log(line)


def _ts(rec):
    try:
        return datetime.fromisoformat(rec["ts"].replace("Z", "+00:00"))
    except Exception:
        return None


VERDICT_RE = re.compile(r"^verdict:\s*(PASS|FAIL|ESCALATE)\s*$")
# Корень плагина Mavis: там живут *.verdict.md (волны 1 и 3).
# Дополнительные корни переопределяются env MAVIS_VERDICT_ROOTS (через ;).
_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_extra = [Path(p) for p in os.environ.get("MAVIS_VERDICT_ROOTS", "").split(";") if p.strip()]
VERDICT_ROOTS = [_PLUGIN_ROOT] + _extra


def scan_verdict_files(days):
    """Verdict-файлы по канону VERDICT_FILE.md (первая строка
    'verdict: PASS|FAIL|ESCALATE'): *.verdict.md и REVIEW.md под
    _output и _tasks, не старше days дней (по mtime)."""
    cutoff = datetime.now().timestamp() - days * 86400
    rows = []
    for root in VERDICT_ROOTS:
        if not root.is_dir():
            continue
        for pat in ("*.verdict.md", "REVIEW.md"):
            for p in root.rglob(pat):
                try:
                    if p.stat().st_mtime < cutoff:
                        continue
                    text = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                lines = text.splitlines()
                if not lines:
                    continue
                m = VERDICT_RE.match(lines[0].strip())
                if not m:
                    continue
                head = "\n".join(lines[:10])
                rows.append({"path": str(p), "verdict": m.group(1),
                             "orthogonal": "orthogonal: true" in head,
                             "mtime": datetime.fromtimestamp(
                                 p.stat().st_mtime).isoformat(
                                     timespec="seconds")})
    rows.sort(key=lambda r: r["mtime"])
    return rows


def cmd_verdicts(args):
    """Агрегация по verdict-файлам (T-0163): охват гейтов review-loop /
    ортогональных проходов, доля FAIL."""
    rows = scan_verdict_files(args.days)
    if not rows:
        log(f"verdict-файлов за {args.days} дн. не найдено "
            f"(корни: {', '.join(str(r) for r in VERDICT_ROOTS)})")
        return
    total = len(rows)
    by_verdict = defaultdict(int)
    ortho = [r for r in rows if r["orthogonal"]]
    for r in rows:
        by_verdict[r["verdict"]] += 1
    log(f"=== verdict-файлы за {args.days} дн.: {total} ===")
    log(f"PASS: {by_verdict['PASS']} · FAIL: {by_verdict['FAIL']} · "
        f"ESCALATE: {by_verdict['ESCALATE']} "
        f"(доля FAIL {by_verdict['FAIL'] / total * 100:.0f}%)")
    log(f"ортогональных проходов: {len(ortho)} "
        f"(FAIL среди них: {sum(1 for r in ortho if r['verdict'] == 'FAIL')})")
    for r in rows:
        tag = " [orthogonal]" if r["orthogonal"] else ""
        log(f"  {r['mtime'][:16]}  {r['verdict']:<8}{tag} {r['path']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="записать результат задачи")
    p_add.add_argument("--task-id", required=True)
    p_add.add_argument("--attempts", type=int, required=True)
    p_add.add_argument("--gate-caught", required=True,
                       choices=list(VALID_GATE))
    p_add.add_argument("--verdict", default="done", choices=list(VALID_VERDICT))
    p_add.add_argument("--note", default="")
    p_add.add_argument("--test", action="store_true",
                       help="служебная тестовая запись (в сводку не входит)")
    p_add.add_argument("--force", action="store_true",
                       help="разрешить перезапись task_id, уже есть в журнале")

    p_sum = sub.add_parser("summary", help="сводка метрик")
    p_sum.add_argument("--days", type=int, default=30)

    p_list = sub.add_parser("list", help="построчный вывод журнала")
    p_list.add_argument("--days", type=int, default=30)

    p_verd = sub.add_parser("verdicts",
                            help="агрегация verdict-файлов (VERDICT_FILE.md): "
                                 "*.verdict.md и REVIEW.md под _output/_tasks")
    p_verd.add_argument("--days", type=int, default=30)

    args = ap.parse_args()

    # State-каталог обязателен: без него метрики считались бы по пустому каталогу (R10).
    state_dir()

    if args.cmd == "add":
        cmd_add(args)
    elif args.cmd == "list":
        cmd_list(args)
    elif args.cmd == "verdicts":
        cmd_verdicts(args)
    else:
        cmd_summary(args)


if __name__ == "__main__":
    main()
