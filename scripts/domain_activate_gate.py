#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""domain_activate_gate.py — прогон кейсов domain_activate.py.

Гейт проверяет поведение инструмента в изолированном контуре: набор не зависит от
состава domain-packs (используется пак-фикстура) и не трогает реальный контур.

Использование:
    python scripts/domain_activate_gate.py              # кейсы из evals/domain_activate_cases.json
    python scripts/domain_activate_gate.py --cases path/to/cases.json
    python scripts/domain_activate_gate.py --json

Коды выхода:
    0 — все кейсы прошли;
    1 — есть упавший кейс;
    2 — набор кейсов не найден или невалиден.

Зависимости: только stdlib.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

__version__ = "1.1.0"

HERE = Path(__file__).resolve().parent
KIT_ROOT = HERE.parent
TOOL = HERE / "domain_activate.py"
DEFAULT_CASES = KIT_ROOT / "evals" / "domain_activate_cases.json"


# --------------------------------------------------------------------------- #
# Фикстуры                                                                      #
# --------------------------------------------------------------------------- #

# Контур-фикстура повторяет установленный плагин: манифест + объявленный скил.
# Раньше кейсы шли без манифеста, и объявление доменных скилов не проверялось.
BASELINE_MANIFEST = {
    "schemaVersion": 1,
    "name": "its-harness",
    "version": "0.6.8",
    "skills": ["skills/agent-dispatch/SKILL.md"],
}


def build_baseline_contour(contour: Path) -> None:
    """Манифест установленного плагина + один объявленный скил."""
    mdir = contour / ".minimax-plugin"
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "plugin.json").write_text(
        json.dumps(BASELINE_MANIFEST, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8", newline="\n")
    skill = contour / "skills" / "agent-dispatch" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(
        "---\nname: agent-dispatch\ndescription: фикстурный навык контура\n"
        "metadata:\n  triggers: \"делегируй\"\ncontract:\n  produce: [brief]\n"
        "  consume: [task]\ndepends_on: []\n---\n\n# Agent-Dispatch\n",
        encoding="utf-8", newline="\n")


def build_tool_copy(root: Path, kit_like: bool) -> Path:
    """Копия инструмента со своим KIT_ROOT — имитация запуска «из кита»/«из контура».

    KIT_ROOT копии = корень, куда мы её положили. Маркер кита (`domain-packs/`)
    добавляется опционально: без него копия — обычный контур.
    """
    scripts = root / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    tool = scripts / "domain_activate.py"
    shutil.copy2(TOOL, tool)
    build_baseline_contour(root)
    if kit_like:
        (root / "domain-packs" / "demo").mkdir(parents=True, exist_ok=True)
    return tool


def build_kit_fixture(root: Path) -> Path:
    """Кит-фикстура: копия инструмента с маркером кита + подкаталог кита."""
    tool = build_tool_copy(root, kit_like=True)
    build_baseline_contour(root / "sub")
    return tool


def sub_case(raw: str, case_dir: Path) -> str:
    """Подстановка <CASE_DIR> в аргумент шага."""
    if "<CASE_DIR>" in raw:
        return str(case_dir) + raw[len("<CASE_DIR>"):]
    return raw


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def build_fixture_pack(root: Path, spec: dict) -> Path:
    """Пак-фикстура: свой набор скилов и тем, не зависящий от состава domain-packs."""
    name = spec.get("name", "demo")
    pack_dir = root / name
    (pack_dir / "skills").mkdir(parents=True, exist_ok=True)
    (pack_dir / "memory-topics").mkdir(parents=True, exist_ok=True)
    (pack_dir / "pack.md").write_text(
        "# %s\n\nПак-фикстура для кейсов domain_activate_gate.\n" % name,
        encoding="utf-8", newline="\n")
    for skill in spec.get("skills", []):
        skill_dir = pack_dir / "skills" / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: %s\ndescription: фикстурный навык пака %s\n---\n\n# %s\n"
            % (skill, name, skill),
            encoding="utf-8", newline="\n")
    for topic in spec.get("topics", []):
        (pack_dir / "memory-topics" / topic).write_text(
            "# %s\n\nФикстурная тема памяти.\n" % topic, encoding="utf-8", newline="\n")
    return root


def build_snapshot(names: list[str], fresh: bool) -> dict:
    """Минимальный снимок каталога в каноне skill-catalog-snapshot/v1."""
    return {
        "canon": "skill-catalog-snapshot/v1",
        "contour": "case",
        "captured_at": "2026-11-29T00:00:00+00:00",
        "loader_probe": {
            "method": "case",
            "count": len(names),
            "names": names,
            "bodies": {},
            "error": None,
        },
        "diff": {"declared_not_loaded": [], "loaded_not_declared": [], "stale": []},
        "canon_violations": [],
        "verdict": "PASS",
        "freshness": {
            "session_log": "case",
            "fresh": fresh,
            "rule": "снимок валиден только на свежей сессии",
        },
    }


# --------------------------------------------------------------------------- #
# Прогон                                                                        #
# --------------------------------------------------------------------------- #

class CaseFailure(Exception):
    pass


def run_step(step: dict, ctx: dict) -> None:
    contour = ctx["contour"]
    packs = ctx["packs"]
    case_dir = ctx["case_dir"]
    snapshot_path = case_dir / "snapshot.json"

    if "write_file" in step:
        path = contour / step["write_file"]["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(step["write_file"].get("content", "fixture"),
                        encoding="utf-8", newline="\n")
        return

    if "tool_copy" in step:
        # Фикстура копии инструмента со своим KIT_ROOT: «из кита» (с маркером
        # кита) или «из контура» (без маркера). Нужна для матрицы single-writer.
        spec = step["tool_copy"]
        root = Path(sub_case(spec["root"], case_dir))
        if spec.get("kit_like"):
            build_kit_fixture(root)
        else:
            build_tool_copy(root, kit_like=False)
        return

    if "make_dir" in step:
        path = contour / step["make_dir"]["path"]
        path.mkdir(parents=True, exist_ok=True)
        return

    if "capture_sha256" in step:
        spec = step["capture_sha256"]
        path = contour / spec["path"]
        if not path.is_file():
            raise CaseFailure("нет файла для снятия sha256: %s" % path)
        ctx["sha256"][spec.get("as", "sha_before")] = sha256_file(path)
        return

    if "expect_sha256" in step:
        spec = step["expect_sha256"]
        path = contour / spec["path"]
        if not path.is_file():
            raise CaseFailure("нет файла: %s" % path)
        got = sha256_file(path)
        want = spec.get("equals")
        if isinstance(want, str) and want.startswith("$"):
            key = want[1:]
            if key not in ctx["sha256"]:
                raise CaseFailure("не снят sha256 '%s'" % key)
            want = ctx["sha256"][key]
        if want is not None and got != want:
            raise CaseFailure("sha256 %s = %s, ожидался %s"
                              % (path, got[:12], str(want)[:12]))
        nowant = spec.get("not_equals")
        if isinstance(nowant, str) and nowant.startswith("$"):
            nowant = ctx["sha256"].get(nowant[1:])
        if nowant is not None and got == nowant:
            raise CaseFailure("sha256 %s не должен совпадать с %s" % (path, str(nowant)[:12]))
        return

    if "expect_manifest" in step:
        spec = step["expect_manifest"]
        root = contour
        if "root" in spec:
            root = Path(sub_case(spec["root"], case_dir))
        path = root / ".minimax-plugin" / "plugin.json"
        if not path.is_file():
            raise CaseFailure("нет манифеста: %s" % path)
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            raise CaseFailure("манифест невалиден: %s" % exc)
        declared = data.get("skills") if isinstance(data.get("skills"), list) else []
        for rel in spec.get("skills_contain", []):
            if rel not in declared:
                raise CaseFailure("в манифесте нет '%s' (есть: %s)"
                                  % (rel, ", ".join(declared)))
        for rel in spec.get("skills_not_contain", []):
            if rel in declared:
                raise CaseFailure("в манифесте есть '%s', а не должно быть" % rel)
        if "skills_count" in spec and len(declared) != spec["skills_count"]:
            raise CaseFailure("в манифесте %d объявлений, ожидалось %d"
                              % (len(declared), spec["skills_count"]))
        return

    if "write_snapshot" in step:
        spec = step["write_snapshot"]
        snapshot_path.write_text(
            json.dumps(build_snapshot(spec.get("names", []), spec.get("fresh", True)),
                       ensure_ascii=False, indent=2),
            encoding="utf-8", newline="\n")
        return

    if "cmd" in step:
        tool = TOOL
        if "tool" in step:
            tool = Path(sub_case(step["tool"], case_dir))
        target_contour = contour
        if "contour" in step:
            target_contour = Path(sub_case(step["contour"], case_dir))
        args = [sys.executable, str(tool)]
        for raw in step["cmd"]:
            args.append(sub_case(raw, case_dir))
        args += ["--contour", str(target_contour), "--packs-root", str(packs)]
        if snapshot_path.is_file():
            args += ["--snapshot", str(snapshot_path)]
        if step.get("allow_kit_manifest"):
            args += ["--allow-kit-manifest"]
        proc = subprocess.run(args, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        ctx["last_stdout"] = proc.stdout or ""
        ctx["last_stderr"] = proc.stderr or ""
        ctx["last_exit"] = proc.returncode

        if "expect_exit" in step and proc.returncode != step["expect_exit"]:
            raise CaseFailure("код возврата %d, ожидался %d\n--- stdout ---\n%s\n--- stderr ---\n%s"
                              % (proc.returncode, step["expect_exit"], ctx["last_stdout"],
                                 ctx["last_stderr"]))
        for needle in step.get("expect_stdout", []):
            if needle not in ctx["last_stdout"]:
                raise CaseFailure("в stdout нет %r\n--- stdout ---\n%s"
                                  % (needle, ctx["last_stdout"]))
        for needle in step.get("expect_not_stdout", []):
            if needle in ctx["last_stdout"]:
                raise CaseFailure("в stdout есть %r, а не должно быть\n--- stdout ---\n%s"
                                  % (needle, ctx["last_stdout"]))
        for needle in step.get("expect_stderr", []):
            if needle not in ctx["last_stderr"]:
                raise CaseFailure("в stderr нет %r\n--- stderr ---\n%s"
                                  % (needle, ctx["last_stderr"]))
        return

    if "expect_exists" in step:
        for rel in step["expect_exists"]:
            path = contour / rel
            if not path.exists():
                raise CaseFailure("нет ожидаемого файла: %s" % path)
        return

    if "expect_absent" in step:
        for rel in step["expect_absent"]:
            path = contour / rel
            if path.exists():
                raise CaseFailure("файл не должен существовать: %s" % path)
        return

    if "expect_registry" in step:
        reg_path = contour / "memory" / "active-domain.json"
        if not reg_path.is_file():
            raise CaseFailure("нет реестра: %s" % reg_path)
        registry = json.loads(reg_path.read_text(encoding="utf-8-sig"))
        for key, want in step["expect_registry"].items():
            got = registry.get(key)
            if got != want:
                raise CaseFailure("в реестре %s = %r, ожидалось %r" % (key, got, want))
        return

    if "expect_registry_has" in step:
        reg_path = contour / "memory" / "active-domain.json"
        if not reg_path.is_file():
            raise CaseFailure("нет реестра: %s" % reg_path)
        registry = json.loads(reg_path.read_text(encoding="utf-8-sig"))
        for key in step["expect_registry_has"]:
            if key not in registry:
                raise CaseFailure("в реестре нет поля '%s'" % key)
            if registry[key] in (None, "", [], {}):
                raise CaseFailure("поле '%s' пустое" % key)
        return


def run_case(case: dict, packs: Path) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="domain-activate-case-") as tmp:
        case_dir = Path(tmp)
        contour = case_dir / "contour"
        contour.mkdir(parents=True, exist_ok=True)
        build_baseline_contour(contour)
        ctx = {"contour": contour, "packs": packs, "case_dir": case_dir,
               "last_stdout": "", "last_exit": None, "sha256": {}}
        try:
            for step in case.get("steps", []):
                run_step(step, ctx)
        except CaseFailure as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001 — кейс не должен ронять гейт
            return False, "непредвиденная ошибка: %s: %s" % (type(exc).__name__, exc)
    return True, ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Прогон кейсов domain_activate.py.")
    parser.add_argument("--cases", default=None, help="файл кейсов (по умолчанию <кит>/evals/domain_activate_cases.json)")
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    args = parser.parse_args()

    cases_path = Path(args.cases) if args.cases else DEFAULT_CASES
    if not cases_path.is_file():
        print("ERR: набор кейсов не найден: %s" % cases_path, file=sys.stderr)
        print("     Набор кейсов принадлежит владельцу установки и в кит не входит.",
              file=sys.stderr)
        print("     Что сделать: (1) передать --cases <путь>; "
              "(2) положить набор в %s." % DEFAULT_CASES, file=sys.stderr)
        return 2
    try:
        spec = json.loads(cases_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print("ERR: набор кейсов не читается: %s" % exc, file=sys.stderr)
        return 2

    cases = spec.get("cases") or []
    if not cases:
        print("ERR: в наборе кейсов нет ни одного кейса: %s" % cases_path, file=sys.stderr)
        return 2

    results = []
    with tempfile.TemporaryDirectory(prefix="domain-activate-fixture-") as tmp:
        packs = build_fixture_pack(Path(tmp) / "domain-packs", spec.get("fixture_pack", {}))
        for case in cases:
            ok, reason = run_case(case, packs)
            results.append({"id": case.get("id", "?"), "ok": ok, "reason": reason})

    passed = sum(1 for r in results if r["ok"])
    if args.json:
        print(json.dumps({"canon": spec.get("canon"), "passed": passed,
                          "total": len(results), "cases": results},
                         ensure_ascii=False, indent=2))
    else:
        print("=== кейсы domain_activate (%s) ===" % spec.get("canon", "?"))
        for r in results:
            print("  %-22s %s" % (r["id"], "PASS" if r["ok"] else "FAIL"))
            if not r["ok"]:
                print("      %s" % r["reason"].replace("\n", "\n      "))
        print("")
        print("кейсы: %d/%d PASS" % (passed, len(results)))

    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
