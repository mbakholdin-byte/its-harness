#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""catalog_gate.py — гейт инварианта загрузки навыков (канон skill-catalog-snapshot/v1).

Зачем: статический гейт проверяет ФАЙЛЫ, а рантайм проверяет ЗАГРУЖЕНИЕ. Был
регресс, при котором 8 из 9 навыков молча проходили гейт, а рантайм их не грузил:
между «файл есть» и «скилл доступен» была дыра. Этот гейт её закрывает.

Что делает:
  * берёт «ожидание» из манифеста плагина `.minimax-plugin/plugin.json` -> `skills[]`
    (ожидание всегда от манифеста, снимок не может его переопределить);
  * читает снимок каталога (по умолчанию `<root>/memory/catalog-snapshot.json`);
  * пересчитывает diff по канону: `declared_not_loaded` / `loaded_not_declared` / `stale`;
  * пересчитывает канон фронтматтера с диска (не доверяет самоотчёту снимка);
  * ловит подмену гейта самоотчётом (R6/R9): снимок не может получить PASS,
    заявив вердикт в собственных полях;
  * пишет расхождение в журнал `memory/catalog-gate-log.jsonl`.

Вердикт (канон v1.2 §1): PASS = `declared_not_loaded = ∅` И `stale = ∅` И нет
нарушений канона фронтматтера (severity fail). `loaded_not_declared` НЕ роняет
вердикт: в рантайме всегда грузятся чужие пакеты — это информация, не дефект.
`host` (v1.2) тоже НЕ роняет вердикт: объявленный и загруженный навык без файла
в каталоге плагина поставляется хостом (встроенные/пользовательские навыки
рантайма) — это НЕ stale; stale — только «файл есть, тело разошлось».
`no_body` (v1.3) НЕ роняет вердикт: файл есть, навык загружен, но рантайм не
отдал описание (деградированный листинг рантайма — случай Mavis: 13 записей без
описаний при неизменном диске) — измерение неполно, это не дефект навыка.
`name_collisions` (v1.3) — WARN: имя присутствует и как хостовое (без префикса),
и как пакетное (`пакет:имя`) — неоднозначный источник, риск подмены копии.

Пустой каталог — НЕ «нулевой разрыв»: измеренный пустой каталог = все навыки в
`declared_not_loaded` = FAIL. Неизмеренный шаблон = состояние NOT_MEASURED:
PASS по шаблону не выставляется никогда.

Использование:
    python scripts/catalog_gate.py                      # снимок из memory/catalog-snapshot.json
    python scripts/catalog_gate.py --snapshot path.json  # явный снимок
    python scripts/catalog_gate.py --root path           # корень плагина
    python scripts/catalog_gate.py --cases path.json     # явный файл кейсов
    python scripts/catalog_gate.py --with-cases          # + прогон кейсов
    python scripts/catalog_gate.py --json                # машиночитаемый вывод

Коды выхода:
    0 — PASS (снимок согласован) либо NOT_MEASURED (шаблон)
    1 — FAIL (расхождение по снимку или упавший кейс)
    2 — ошибка запуска (нет манифеста/снимка/кейсов, снимок невалиден)

Зависимости: stdlib only. PyYAML используется, если доступна; иначе работает
встроенный разбор фронтматтера.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

# Windows-консоль — UTF-8 (как в остальных скриптах плагина)
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Гейт не должен оставлять мусор в дереве плагина (никаких __pycache__)
sys.dont_write_bytecode = True

__version__ = "1.2.0"

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parent
MANIFEST_REL = (".minimax-plugin", "plugin.json")
SNAPSHOT_REL = ("memory", "catalog-snapshot.json")
CASES_REL = ("evals", "catalog_cases.json")
LOG_REL = ("memory", "catalog-gate-log.jsonl")
CANON = "skill-catalog-snapshot/v1"
SKILL_FILE = "SKILL.md"

# Маркеры кейсов: кейсы не должны ломаться при переименовании навыков
MARK_ALL = "<ALL>"
MARK_ALL_EXCEPT_FIRST = "<ALL_EXCEPT_FIRST>"
MARK_ALL_STALE_FIRST = "<ALL_STALE_FIRST>"
MARK_ALL_NO_BODY_FIRST = "<ALL_NO_BODY_FIRST>"
MARK_FIRST = "<FIRST>"
MARK_DISK = "<DISK>"

FRONT_RE = re.compile(r"^---\r?\n(.*?)\r?\n---", re.S)
DESC_KEY_RE = re.compile(r"^description\s*:\s*(.*)$")
BLOCK_SCALAR_RE = re.compile(r"^[>|][+-]?\d*$")
WS_RE = re.compile(r"\s+")
NAME_RE = re.compile(r"^name\s*:\s*(.+)$")
TRIGGERS_RE = re.compile(r"^\s+triggers\s*:\s*(.*)$")
CONTRACT_RE = re.compile(r"^contract\s*:", re.M)
DEPENDS_RE = re.compile(r"^depends_on\s*:", re.M)


class GateError(Exception):
    """Ошибка запуска (код выхода 2): нет манифеста/снимка/кейсов, битый JSON."""


# ---------------------------------------------------------------------------
# Вспомогательные
# ---------------------------------------------------------------------------
def _read_json(path: Path):
    """Читает JSON; любая проблема — GateError (старт гейта, код выхода 2)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise GateError("не читается %s: %s" % (path, e))
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise GateError("JSON-ошибка в %s: %s" % (path, e))


def norm(text) -> str:
    """Схлопывает серии пробелов — сравнение описаний не хрупкое."""
    if not isinstance(text, str):
        return ""
    return WS_RE.sub(" ", text).strip()


def skill_dir_name(rel: str) -> str:
    """'skills/agent-dispatch/SKILL.md' -> 'agent-dispatch'."""
    return PurePosixPath(str(rel).replace("\\", "/")).parent.name


# ---------------------------------------------------------------------------
# Разбор фронтматтера
# ---------------------------------------------------------------------------
def _unescape_double(text: str) -> str:
    """Разбор escape-последовательностей в YAML-строке в двойных кавычках."""
    simple = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"',
              "/": "/", "b": "\b", "f": "\f", "0": "\0"}
    out = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == "u" and i + 6 <= len(text):
                try:
                    out.append(chr(int(text[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def description_from_frontmatter(fm: str):
    """Описание из фронтматтера без PyYAML: обычное значение, `>` или `|`."""
    lines = fm.splitlines()
    for idx, line in enumerate(lines):
        m = DESC_KEY_RE.match(line)
        if not m:
            continue
        value = m.group(1).strip()
        if BLOCK_SCALAR_RE.match(value):
            block = []
            for nxt in lines[idx + 1:]:
                if not nxt.strip():
                    block.append("")
                    continue
                if nxt[:1] in (" ", "\t"):
                    block.append(nxt.strip())
                    continue
                break
            while block and not block[-1]:
                block.pop()
            if value.startswith(">"):
                return " ".join(part for part in block if part)
            return "\n".join(block)
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            return _unescape_double(value[1:-1])
        if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
            return value[1:-1].replace("''", "'")
        return value
    return None


def parse_frontmatter(text: str):
    """Поля канона фронтматтера: name/description/triggers_form/contract/depends_on/yaml_ok."""
    m = FRONT_RE.match(text)
    if not m:
        return None
    block = m.group(1)
    fm = {"yaml_ok": None, "yaml_error": "", "name": None, "description": None,
          "triggers_form": "absent", "contract_present": False, "depends_on_present": False}

    data = None
    try:
        import yaml  # noqa: PLC0415
        try:
            data = yaml.safe_load(block)
            fm["yaml_ok"] = True
        except Exception as e:  # noqa: BLE001 — любая ошибка парсера = битый YAML
            fm["yaml_ok"] = False
            fm["yaml_error"] = str(e).split("\n")[0][:160]
    except ImportError:
        pass

    if isinstance(data, dict):
        name = data.get("name")
        fm["name"] = name.strip() if isinstance(name, str) and name.strip() else None
        desc = data.get("description")
        fm["description"] = desc if isinstance(desc, str) and desc.strip() else None
        meta = data.get("metadata")
        if isinstance(meta, dict) and "triggers" in meta:
            trig = meta.get("triggers")
            if isinstance(trig, (list, tuple)):
                fm["triggers_form"] = "list"
            elif isinstance(trig, str):
                fm["triggers_form"] = "string"
            else:
                fm["triggers_form"] = "unknown"
        fm["contract_present"] = "contract" in data
        fm["depends_on_present"] = "depends_on" in data
        return fm

    # Запасной разбор без PyYAML
    nm = NAME_RE.search(block)
    if nm:
        fm["name"] = nm.group(1).strip().strip("\"'")
    fm["description"] = description_from_frontmatter(block)
    trig = TRIGGERS_RE.search(block)
    if trig:
        after = block[trig.end():trig.end() + 200]
        fm["triggers_form"] = "list" if re.match(r"\s*\n\s*- ", after) else "string"
    fm["contract_present"] = bool(CONTRACT_RE.search(block))
    fm["depends_on_present"] = bool(DEPENDS_RE.search(block))
    return fm


def read_disk_skill(root: Path, dir_name: str):
    """Фронтматтер навыка с диска; None — файла нет."""
    md = root / "skills" / dir_name / SKILL_FILE
    if not md.is_file():
        return None
    try:
        text = md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_frontmatter(text)


# ---------------------------------------------------------------------------
# Манифест
# ---------------------------------------------------------------------------
def read_manifest(root: Path):
    """(имя пакета, список навыков из манифеста)."""
    path = root.joinpath(*MANIFEST_REL)
    if not path.is_file():
        raise GateError("нет манифеста плагина: %s" % path)
    data = _read_json(path)
    if not isinstance(data, dict):
        raise GateError("манифест не объект: %s" % path)
    skills = data.get("skills")
    if not isinstance(skills, list) or not skills:
        raise GateError("в манифесте нет непустого списка skills: %s" % path)
    names = []
    for rel in skills:
        if not isinstance(rel, str):
            continue
        name = skill_dir_name(rel)
        if name and name not in names:
            names.append(name)
    if not names:
        raise GateError("манифест: не удалось получить имена навыков: %s" % path)
    plugin = data.get("name") if isinstance(data.get("name"), str) and data.get("name") else root.name
    return plugin, names


# ---------------------------------------------------------------------------
# Пересчёт состояния каталога
# ---------------------------------------------------------------------------
def canon_violations(plugin: str, disk: dict, host=()):
    """Нарушения канона фронтматтера по нашим навыкам (severity fail).

    Хостовые навыки (host, канон v1.2) пропускаются: файла в каталоге плагина
    нет, проверять канон фронтматтера не на чем — это не дефект.
    """
    out = []
    for dir_name, fm in disk.items():
        cat = "%s:%s" % (plugin, dir_name)
        if fm is None:
            if dir_name in host:
                continue
            out.append({"skill": cat, "field": "frontmatter", "severity": "fail",
                        "detail": "%s отсутствует на диске" % SKILL_FILE})
            continue
        if not fm.get("name"):
            out.append({"skill": cat, "field": "name", "severity": "fail", "detail": "отсутствует"})
        elif fm.get("name") != dir_name:
            # Канон v1.2 §2: лоадер резолвит по name из фронтматтера, не по папке.
            # Расхождение допустимо, но это след недоделанного переименования
            # (случай Alex 2026-12-02: каталоги alex-*, name остался fas-*).
            out.append({"skill": cat, "field": "name", "severity": "warn",
                        "detail": "name '%s' отличается от каталога '%s' — лоадер резолвит по name; риск недоделанного переименования"
                        % (fm.get("name"), dir_name)})
        if fm.get("yaml_ok") is False:
            out.append({"skill": cat, "field": "yaml", "severity": "fail",
                        "detail": "невалидный YAML — лоадер выбрасывает скил: %s" % fm.get("yaml_error", "")})
        if not fm.get("description"):
            out.append({"skill": cat, "field": "description", "severity": "fail", "detail": "отсутствует"})
        if fm.get("triggers_form") == "list":
            out.append({"skill": cat, "field": "metadata.triggers", "severity": "fail",
                        "detail": "СПИСОК — запрещён каноном (MiniMax выбрасывает скил)"})
        if not fm.get("contract_present"):
            out.append({"skill": cat, "field": "contract", "severity": "fail", "detail": "отсутствует"})
        if not fm.get("depends_on_present"):
            out.append({"skill": cat, "field": "depends_on", "severity": "fail", "detail": "отсутствует"})
    return out


def body_text(body):
    """Тело записи рантайма → текст описания (словарь или строка)."""
    if isinstance(body, dict):
        text = body.get("description")
        return text if isinstance(text, str) else None
    if isinstance(body, str):
        return body
    return None


def resolve_entry(names, bodies, plugin: str, dir_name: str, fm_name, disk_desc):
    """Какая запись рантайма соответствует навыку. Возвращает (имя_записи, тело).

    Приоритет: запись с префиксом пакета (`its-harness:skill`) — это наш навык.
    Запись без префикса принимается только если её тело совпадает с диском:
    иначе это одноимённый скил чужого пакета, и наш навык не загружен.
    """
    bases = []
    for b in (fm_name, dir_name):
        if b and b not in bases:
            bases.append(b)
    for b in bases:
        cand = "%s:%s" % (plugin, b)
        if cand in names:
            return cand, body_text(bodies.get(cand))
    for b in bases:
        if b in names:
            body = body_text(bodies.get(b))
            if body is not None and disk_desc is not None and norm(body) == norm(disk_desc):
                return b, body
            return None, None
    return None, None


def evaluate(root: Path, plugin: str, expected, snapshot: dict):
    """Пересчитывает diff и вердикт по снимку (канон v1.1 §1)."""
    probe = snapshot.get("loader_probe") if isinstance(snapshot.get("loader_probe"), dict) else {}
    raw_names = probe.get("names") if isinstance(probe.get("names"), list) else []
    names = [str(n).strip() for n in raw_names if str(n).strip()]
    bodies = probe.get("bodies") if isinstance(probe.get("bodies"), dict) else {}

    disk = {d: read_disk_skill(root, d) for d in expected}

    declared_not_loaded = []
    loaded_not_declared = []
    stale = []
    stale_details = {}
    host = []
    no_body = []
    name_collisions = []
    matched = set()

    # Канон v1.3: неоднозначный источник — имя присутствует и как хостовое
    # (без префикса), и как пакетное (`пакет:имя`). WARN, вердикт не роняет.
    names_set = set(names)
    for dir_name in expected:
        fm = disk.get(dir_name) or {}
        for base in (fm.get("name"), dir_name):
            if base and base in names_set and ("%s:%s" % (plugin, base)) in names_set:
                name_collisions.append(base)
                break

    for dir_name in expected:
        fm = disk.get(dir_name) or {}
        fm_name = fm.get("name")
        disk_desc = fm.get("description")
        cand, body = resolve_entry(names, bodies, plugin, dir_name, fm_name, disk_desc)
        if cand is None:
            declared_not_loaded.append(dir_name)
            continue
        matched.add(cand)
        if disk.get(dir_name) is None:
            # Канон v1.2: объявлен и загружен, но файла в каталоге плагина нет —
            # навык поставляет хост (встроенные/пользовательские навыки рантайма,
            # случай Mavis: self-correction, unstuck и др. в контуре MiniMax).
            # Это НЕ stale: stale — только «файл есть, тело разошлось».
            host.append(dir_name)
            continue
        if not isinstance(body, str) or not body.strip():
            # Канон v1.3: рантайм не отдал описание (деградированный листинг) —
            # измерение неполно, это НЕ дефект навыка. Информационное поле.
            no_body.append(dir_name)
            continue
        if norm(body) != norm(disk_desc):
            stale.append(dir_name)
            stale_details[dir_name] = "описание в снимке отличается от %s" % SKILL_FILE

    for n in names:
        if n not in matched:
            loaded_not_declared.append(n)

    violations = canon_violations(plugin, disk, host=host)
    fail_violations = [v for v in violations if v.get("severity") != "warn"]

    # ВЕРДИКТ: `loaded_not_declared`, `host`, `no_body`, `name_collisions` в
    # условие НЕ входят — намеренно (канон v1.1 §1, подтверждено Alex в
    # alex-2026-11-29-004; host — канон v1.2, тред mavis-2026-12-02-001;
    # no_body/name_collisions — канон v1.3, mavis-2026-12-02-003/004). Это
    # информационные поля, а не дефект. НЕ «починять» обратно: включение этих
    # полей в условие сделает гейт красным на любом контуре с чужими пакетами,
    # хостовыми навыками или деградированным листингом рантайма.
    verdict = "PASS" if not (declared_not_loaded or stale or fail_violations) else "FAIL"

    measured = bool(snapshot.get("captured_at")) or bool(names) or bool(bodies)

    # Канон v1.3: свежесть снимка. Гейт проверяет сам по mtime диска и не
    # доверяет флагу снимка; заявленный fresh=false тоже учитывается.
    fresh = True
    fresh_reason = ""
    if measured:
        if snapshot.get("fresh") is False:
            fresh = False
            fresh_reason = "снимок заявляет fresh=false"
        cap = snapshot.get("captured_at")
        if isinstance(cap, str) and cap.strip():
            try:
                cap_dt = datetime.fromisoformat(cap.strip().replace("Z", "+00:00"))
                skills_dir = root / "skills"
                newest = None
                if skills_dir.is_dir():
                    mtimes = [f.stat().st_mtime
                              for f in skills_dir.glob("*/" + SKILL_FILE)]
                    if mtimes:
                        newest = datetime.fromtimestamp(max(mtimes), timezone.utc)
                if newest is not None and newest > cap_dt and fresh:
                    fresh = False
                    fresh_reason = ("на диске %s новее снимка (captured_at %s)"
                                    % (SKILL_FILE, cap.strip()))
            except ValueError:
                pass

    # Подмена гейта самоотчётом: снимок не может объявить PASS сам.
    # Для неизмеренного шаблона самоотчёт не проверяется: там ещё нечего сверять.
    conflicts = []
    if measured:
        if snapshot.get("fresh") is True and not fresh:
            conflicts.append("снимок заявляет fresh=true, пересчёт по mtime диска: несвежий")
        claimed = snapshot.get("verdict")
        if isinstance(claimed, str) and claimed.strip().upper() != verdict:
            conflicts.append("вердикт снимка: %s, пересчёт: %s" % (claimed.strip(), verdict))
        diff_claim = snapshot.get("diff") if isinstance(snapshot.get("diff"), dict) else {}
        computed = {"declared_not_loaded": declared_not_loaded,
                    "loaded_not_declared": loaded_not_declared,
                    "stale": stale,
                    "host": host,
                    "no_body": no_body,
                    "name_collisions": name_collisions}
        for key, value in computed.items():
            if key not in diff_claim:
                continue
            claim = diff_claim.get(key)
            if not isinstance(claim, list):
                conflicts.append("поле diff.%s в снимке — не список" % key)
                continue
            if sorted(str(x) for x in claim) != sorted(value):
                conflicts.append("поле diff.%s в снимке не совпадает с пересчётом" % key)
    if not measured:
        state = "NOT_MEASURED"
    elif conflicts or verdict == "FAIL":
        state = "FAIL"
    else:
        state = "PASS"

    return {
        "measured": measured,
        "state": state,
        "verdict": verdict,
        "fresh": fresh,
        "fresh_reason": fresh_reason,
        "plugin": plugin,
        "expected": list(expected),
        "loaded_count": len(names),
        "declared_not_loaded": declared_not_loaded,
        "loaded_not_declared": loaded_not_declared,
        "stale": stale,
        "stale_details": stale_details,
        "host": host,
        "no_body": no_body,
        "name_collisions": name_collisions,
        "canon_violations": violations,
        "self_report_conflicts": conflicts,
    }


# ---------------------------------------------------------------------------
# Кейсы
# ---------------------------------------------------------------------------
def _expand_names(items, plugin: str, expected):
    """Маркеры имён -> реальные имена каталога."""
    out = []
    for item in items or []:
        if item == MARK_ALL:
            out.extend("%s:%s" % (plugin, n) for n in expected)
        elif item == MARK_ALL_EXCEPT_FIRST:
            out.extend("%s:%s" % (plugin, n) for n in expected[1:])
        elif item == MARK_FIRST:
            if expected:
                out.append(expected[0])
        else:
            out.append(str(item))
    return out


def _disk_desc(root: Path, name: str) -> str:
    fm = read_disk_skill(root, name) or {}
    return fm.get("description") or ""


def _expand_bodies(bodies, plugin: str, expected, root: Path):
    """Тела кейса: <ALL> — описания с диска, <DISK> — описание навыка с диска."""
    out = {}
    for key, body in (bodies or {}).items():
        if key == MARK_ALL:
            for n in expected:
                out["%s:%s" % (plugin, n)] = {"description": _disk_desc(root, n)}
            continue
        if key == MARK_ALL_STALE_FIRST:
            for i, n in enumerate(expected):
                desc = _disk_desc(root, n)
                if i == 0:
                    desc = (desc + " [устаревшее тело]").strip()
                out["%s:%s" % (plugin, n)] = {"description": desc}
            continue
        if key == MARK_ALL_NO_BODY_FIRST:
            # все навыки с описанием с диска, у первого тело отсутствует вовсе
            # (рантайм не отдал описание — канон v1.3, класс no_body)
            for i, n in enumerate(expected):
                if i == 0:
                    continue
                out["%s:%s" % (plugin, n)] = {"description": _disk_desc(root, n)}
            continue
        if isinstance(body, dict) and body.get("description") == MARK_DISK:
            out[key] = {"description": _disk_desc(root, key)}
            continue
        out[key] = body
    return out


def _expand_expect(values, expected):
    """Ожидаемые списки: <FIRST>/<ALL>/<ALL_EXCEPT_FIRST> -> имена манифеста."""
    out = []
    for item in values or []:
        if item == MARK_FIRST:
            if expected:
                out.append(expected[0])
            continue
        if item == MARK_ALL:
            out.extend(expected)
            continue
        if item == MARK_ALL_EXCEPT_FIRST:
            out.extend(expected[1:])
            continue
        out.append(str(item))
    return out


def run_cases(root: Path, plugin: str, expected, cases_path: Path):
    """Прогон кейсов: каждый кейс пересчитывается и сверяется с ожиданием."""
    data = _read_json(cases_path)
    cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(cases, list) or not cases:
        raise GateError("в файле кейсов нет списка cases: %s" % cases_path)

    results = []
    for case in cases:
        if not isinstance(case, dict):
            results.append({"id": "?", "ok": False, "problems": ["кейс не объект"]})
            continue
        cid = str(case.get("id") or "?")
        problems = []
        snap = case.get("snapshot")
        if not isinstance(snap, dict):
            results.append({"id": cid, "ok": False, "problems": ["в кейсе нет снимка"]})
            continue

        synth = dict(snap)
        # extra_declared: имена, добавляемые к ожиданию манифеста (кейсы вроде
        # «объявлен хостовый навык без файла на диске» — на реальном манифесте
        # такой ситуации нет, файлы всех объявленных навыков на месте).
        eff_expected = list(expected) + [str(x) for x in case.get("extra_declared") or []]
        probe = dict(snap.get("loader_probe") or {})
        probe["names"] = _expand_names(probe.get("names"), plugin, eff_expected)
        probe["bodies"] = _expand_bodies(probe.get("bodies"), plugin, eff_expected, root)
        synth["loader_probe"] = probe
        # Самоотчёт снимка в кейсе НЕ проверяется: утверждение кейса — это
        # expect/expect_diff, а не поля снимка. Иначе кейс сравнивался бы сам с собой.
        synth.pop("verdict", None)
        synth.pop("diff", None)

        outcome = evaluate(root, plugin, eff_expected, synth)

        want = case.get("expect")
        if isinstance(want, str):
            want = want.strip().upper()
            if want in ("PASS", "FAIL"):
                if outcome["state"] != want:
                    problems.append("состояние: ожидалось %s, пересчёт дал %s" % (want, outcome["state"]))
            elif want == "NOT_MEASURED":
                if outcome["state"] != "NOT_MEASURED":
                    problems.append("состояние: ожидалось NOT_MEASURED, пересчёт дал %s" % outcome["state"])

        expect_diff = case.get("expect_diff") if isinstance(case.get("expect_diff"), dict) else {}
        for key in ("declared_not_loaded", "loaded_not_declared", "stale", "host",
                    "no_body", "name_collisions"):
            if key not in expect_diff:
                continue
            want_list = _expand_expect(expect_diff.get(key), eff_expected)
            got_list = sorted(outcome[key])
            if sorted(want_list) != got_list:
                problems.append("%s: ожидалось %s, получено %s" % (key, sorted(want_list), got_list))

        results.append({
            "id": cid,
            "ok": not problems,
            "state": outcome["state"],
            "declared_not_loaded": outcome["declared_not_loaded"],
            "loaded_not_declared": outcome["loaded_not_declared"],
            "stale": outcome["stale"],
            "note": case.get("note", ""),
            "problems": problems,
        })
    return {"path": str(cases_path), "total": len(results),
            "passed": sum(1 for r in results if r["ok"]), "results": results}


# ---------------------------------------------------------------------------
# Журнал расхождений
# ---------------------------------------------------------------------------
def write_journal(root: Path, outcome, snapshot_path: Path, contour):
    """Запись расхождения в журнал (канон: «запись расхождения в журнал»)."""
    path = root.joinpath(*LOG_REL)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "gate": "catalog_gate",
        "gate_version": __version__,
        "root": str(root),
        "snapshot": str(snapshot_path),
        "contour": contour,
        "state": outcome["state"],
        "declared_not_loaded": outcome["declared_not_loaded"],
        "stale": outcome["stale"],
        "stale_details": outcome["stale_details"],
        "canon_violations": outcome["canon_violations"],
        "self_report_conflicts": outcome["self_report_conflicts"],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        return None
    return path


# ---------------------------------------------------------------------------
# Вывод
# ---------------------------------------------------------------------------
def _print_list(title, items, limit=20):
    print("%s: %s" % (title, len(items) if items else "нет"))
    for item in list(items)[:limit]:
        print("  - %s" % item)
    if len(items) > limit:
        print("  … ещё %d" % (len(items) - limit))


def print_report(root, snapshot_path, outcome, cases):
    print("=== гейт каталога загрузки (catalog_gate v%s) ===" % __version__)
    print("корень плагина:       %s" % root)
    print("манифест (ожидание):  %s -> %s" % ("/".join(MANIFEST_REL), outcome["plugin"]))
    print("снимок:               %s" % snapshot_path)
    print("ожидается навыков:    %d" % len(outcome["expected"]))
    print("загружено по снимку:  %d" % outcome["loaded_count"])
    print("")
    _print_list("не загружено (declared_not_loaded)", outcome["declared_not_loaded"])
    _print_list("расхождение тел (stale)", outcome["stale"])
    for name, detail in outcome["stale_details"].items():
        print("    %s: %s" % (name, detail))
    _print_list("поставляется хостом (host, канон v1.2)", outcome["host"])
    _print_list("без описания от рантайма (no_body, канон v1.3)", outcome["no_body"])
    _print_list("неоднозначный источник (name_collisions, WARN)", outcome["name_collisions"])
    _print_list("в каталоге, но не объявлено (loaded_not_declared)", outcome["loaded_not_declared"])
    if outcome["canon_violations"]:
        print("")
        print("нарушения канона фронтматтера:")
        for v in outcome["canon_violations"]:
            print("  - %s: %s (%s) — %s" % (v["skill"], v["field"], v["severity"], v["detail"]))
    print("")
    if outcome["state"] == "NOT_MEASURED":
        print("СОСТОЯНИЕ СНИМКА: НЕ ИЗМЕРЕН (captured_at пуст, каталог не снят)")
        print("  → PASS по шаблону не выставляется: объявлено %d, загружено %d."
              % (len(outcome["expected"]), outcome["loaded_count"]))
        print("  → заполнить снимок после первого замера в своём контуре.")
    elif outcome["state"] == "PASS":
        print("СОСТОЯНИЕ СНИМКА: PASS (объявленное = загруженное, тела совпадают с диском)")
    else:
        print("СОСТОЯНИЕ СНИМКА: FAIL")
    if outcome["measured"] and not outcome["fresh"]:
        print("СВЕЖЕСТЬ: снимок НЕСВЕЖИЙ — %s (переснимите на свежей сессии)"
              % (outcome["fresh_reason"] or "причина не указана"))
    for conflict in outcome["self_report_conflicts"]:
        print("  НАРУШЕНИЕ (подмена гейта самоотчётом): %s" % conflict)
    if cases:
        print("")
        print("кейсы: %d/%d PASS" % (cases["passed"], cases["total"]))
        for r in cases["results"]:
            print("  %-24s %-13s %s" % (r["id"], r.get("state", "?"), "OK" if r["ok"] else "FAIL"))
            for problem in r.get("problems", []):
                print("      %s" % problem)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Гейт инварианта загрузки навыков (канон skill-catalog-snapshot/v1).")
    parser.add_argument("--root", default=None,
                        help="корень плагина (по умолчанию — родитель scripts/)")
    parser.add_argument("--snapshot", default=None,
                        help="файл снимка (по умолчанию <root>/memory/catalog-snapshot.json)")
    parser.add_argument("--cases", default=None,
                        help="файл кейсов (по умолчанию <root>/evals/catalog_cases.json)")
    parser.add_argument("--with-cases", action="store_true", help="прогнать кейсы")
    parser.add_argument("--no-log", action="store_true", help="не писать расхождение в журнал")
    parser.add_argument("--json", action="store_true", help="машиночитаемый вывод")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else DEFAULT_ROOT
    if not root.is_dir():
        print("ОШИБКА: корень плагина не найден: %s" % root, file=sys.stderr)
        return 2

    try:
        plugin, expected = read_manifest(root)
        snapshot_path = Path(args.snapshot).resolve() if args.snapshot else root.joinpath(*SNAPSHOT_REL)
        if not snapshot_path.is_file():
            raise GateError("нет снимка каталога: %s" % snapshot_path)
        snapshot = _read_json(snapshot_path)
        if not isinstance(snapshot, dict):
            raise GateError("снимок не объект: %s" % snapshot_path)

        canon_field = snapshot.get("canon")
        canon_note = None
        if isinstance(canon_field, str) and canon_field and canon_field != CANON:
            canon_note = "canon снимка: %s (ожидается %s)" % (canon_field, CANON)

        outcome = evaluate(root, plugin, expected, snapshot)
        if canon_note:
            outcome["canon_note"] = canon_note

        cases = None
        if args.with_cases:
            cases_path = Path(args.cases).resolve() if args.cases else root.joinpath(*CASES_REL)
            if not cases_path.is_file():
                raise GateError("нет файла кейсов: %s" % cases_path)
            cases = run_cases(root, plugin, expected, cases_path)
    except GateError as e:
        print("ОШИБКА: %s" % e, file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 — ошибка запуска → код 2
        print("ОШИБКА: гейт не отработал: %s" % e, file=sys.stderr)
        return 2

    failed = outcome["state"] == "FAIL"
    journal = None
    if failed and not args.no_log:
        journal = write_journal(root, outcome, snapshot_path, snapshot.get("contour"))
    cases_failed = bool(cases) and cases["passed"] != cases["total"]

    if args.json:
        payload = {
            "gate": "catalog_gate",
            "version": __version__,
            "root": str(root),
            "snapshot": str(snapshot_path),
            "canon": CANON,
            "outcome": outcome,
            "cases": cases,
            "journal": str(journal) if journal else None,
            "ok": not failed and not cases_failed,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_report(root, snapshot_path, outcome, cases)
        if failed and journal:
            print("")
            print("расхождение записано в журнал: %s" % journal)
        if cases_failed:
            print("")
            print("ИТОГ: FAIL — кейсы не сошлись")

    return 1 if (failed or cases_failed) else 0


if __name__ == "__main__":
    sys.exit(main())
