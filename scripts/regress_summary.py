#!/usr/bin/env python3
"""Сводка прогонов промпт-регресса по персистентным отчётам — единственный источник чисел.

Зачем: волна 4 дважды ловила расхождение «отчётность против факта» — числа в письмах
и в judge_note были посчитаны руками и устаревали от каждого нового прогона. Этот скрипт
пересчитывает агрегаты из `evals/reports/*.json` и печатает их со снимком времени;
в письмах и в baseline'ах числа берутся отсюда.

Использование:
    python scripts/regress_summary.py                 # сводка по всем ядрам + текущее
    python scripts/regress_summary.py --fingerprint FP # только по одному ядру
    python scripts/regress_summary.py --json          # машинный вывод
    python scripts/regress_summary.py --scenario ID   # подробно по сценарию

Коды возврата: 0 — сводка построена; 1 — отчёты не найдены.
"""
import argparse
import glob
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS = os.path.join(PLUGIN_ROOT, "evals", "reports")
BASELINE = os.path.join(PLUGIN_ROOT, "evals", "prompt_baseline_mavis.json")
CORE_BASELINE = os.path.join(PLUGIN_ROOT, "evals", "prompt_core_mavis.json")
CORE_DOC = os.path.join(PLUGIN_ROOT, "docs", "AGENT_CORE.md")


def load_reports():
    out = []
    for path in sorted(glob.glob(os.path.join(REPORTS, "*.json"))):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not data.get("results"):
            continue
        data["_file"] = os.path.basename(path)
        out.append(data)
    return out


def aggregate(reports):
    per_fp = defaultdict(lambda: {"runs": 0, "counts": Counter(), "scenarios": defaultdict(Counter),
                                  "fails": Counter(), "files": []})
    for d in reports:
        fp = d.get("core_fingerprint", "?")
        agg = per_fp[fp]
        agg["runs"] += 1
        agg["files"].append(d["_file"])
        for key, val in (d.get("summary", {}).get("counts") or {}).items():
            agg["counts"][key] += val
        for r in d["results"]:
            agg["scenarios"][r["id"]][r.get("status")] += 1
            if r.get("status") == "FAIL":
                bad = [c for c in r.get("checks", []) if not c.get("ok") and not c.get("optional")]
                kinds = "+".join(sorted({c.get("type", "?") for c in bad})) or "судья"
                agg["fails"]["%s (%s)" % (r["id"], kinds)] += 1
    return per_fp


def core_rules_count():
    try:
        text = open(CORE_DOC, encoding="utf-8").read()
    except Exception:
        return None
    n = 0
    for line in text.split("\n"):
        s = line.lstrip()
        head = s.split(".", 1)[0]
        if head.isdigit() and s[:len(head) + 2].endswith(". ") and len(head) <= 2:
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser(description="Сводка прогонов промпт-регресса")
    ap.add_argument("--fingerprint", help="только по одному fingerprint ядра")
    ap.add_argument("--scenario", help="подробно по сценарию")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    reports = load_reports()
    if not reports:
        print("отчёты не найдены:", REPORTS)
        return 1

    per_fp = aggregate(reports)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    result = {"generated_at": stamp, "reports_dir": REPORTS, "total_runs": len(reports),
              "core_rules": core_rules_count(), "by_fingerprint": {}}

    for fp, agg in sorted(per_fp.items()):
        entry = {"runs": agg["runs"], "counts": dict(agg["counts"]), "fails": dict(agg["fails"]),
                 "scenarios": {k: dict(v) for k, v in agg["scenarios"].items()}}
        result["by_fingerprint"][fp] = entry

    current_fp = None
    try:
        base = json.load(open(BASELINE, encoding="utf-8"))
        current_fp = base.get("core_fingerprint")
        result["baseline"] = {"blessed_at": base.get("blessed_at"), "fingerprint": current_fp,
                              "flaky": sorted(k for k, v in base.get("scenarios", {}).items()
                                              if v.get("flaky")),
                              "non_flaky": sorted(k for k, v in base.get("scenarios", {}).items()
                                                  if not v.get("flaky"))}
        core = json.load(open(CORE_BASELINE, encoding="utf-8"))
        result["hard_core"] = {"composition": sorted(core.get("scenarios", {})),
                               "excluded": sorted(core.get("excluded", {}))}
    except Exception as e:
        result["baseline_error"] = str(e)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print("=== Сводка прогонов промпт-регресса ===")
    print("снимок времени: %s · прогонов разобрано: %d · правил в ядре: %s"
          % (stamp, len(reports), result.get("core_rules")))
    print()
    print("по ядрам (fingerprint):")
    for fp, e in sorted(result["by_fingerprint"].items()):
        mark = "  <- текущее" if fp == current_fp else ""
        print("  %s  прогонов=%2d  %s%s" % (fp, e["runs"], e["counts"], mark))
        if args.fingerprint and args.fingerprint != fp:
            continue
        if args.scenario:
            print("      %s: %s" % (args.scenario, e["scenarios"].get(args.scenario, {})))
        if e["fails"]:
            print("      FAIL-ы: %s" % ", ".join("%s x%d" % (k, v) for k, v in e["fails"].items()))
    print()
    if "baseline" in result:
        print("baseline: %s · fingerprint %s" % (result["baseline"]["blessed_at"], current_fp))
        print("  flaky (%d): %s" % (len(result["baseline"]["flaky"]), ", ".join(result["baseline"]["flaky"])))
        print("  без flaky (%d): %s" % (len(result["baseline"]["non_flaky"]),
                                        ", ".join(result["baseline"]["non_flaky"])))
    if "hard_core" in result:
        print("жёсткое ядро (%d): %s" % (len(result["hard_core"]["composition"]),
                                         ", ".join(result["hard_core"]["composition"])))
        if result["hard_core"]["excluded"]:
            print("  исключены: %s" % ", ".join(result["hard_core"]["excluded"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
