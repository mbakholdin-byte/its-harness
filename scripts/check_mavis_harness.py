#!/usr/bin/env python3
r"""check_mavis_harness.py — статический гейт харнеса агента Mavis (MiniMax Code).

Назначение: проверяет целостность плагина its-harness (skills, hooks, манифест,
docs, scripts, вердикт-файлы) и конфиг рантайма Mavis. Ничего не чинит и не
меняет — только читает (кроме кэша внешних ссылок в MAVIS_STATE_DIR).

Канон: скрипт владеет проверками плагина; общие инварианты берутся из
scripts/harness_checks_lib.py (read-only копия из контура-источника, версия 0.1.2).

Использование:
    python check_mavis_harness.py                 # текстовый отчёт
    python check_mavis_harness.py --json          # машиночитаемый отчёт
    python check_mavis_harness.py --strict        # WARN считается провалом
    python check_mavis_harness.py --links         # + внешняя живость ссылок
    python check_mavis_harness.py --root PATH     # другой корень плагина

Переменные окружения:
    MAVIS_PLUGIN_ROOT  корень плагина (дефолт — каталог уровнем выше scripts/)
    MAVIS_HOME         корень рантайма (дефолт — домашний каталог рантайма) — ищется config.yaml
    MAVIS_STATE_DIR    каталог состояния (дефолт MAVIS_HOME/state)

Коды выхода:
    0 — все проверки PASS/WARN (без --strict)
    1 — есть FAIL (или есть WARN при --strict)
    2 — ошибка запуска (плохие пути, нечитаемый скрипт/библиотека)

Зависимости: stdlib only.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path

# Windows-консоль — UTF-8 (как в остальных скриптах плагина)
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

__version__ = "0.1.0"

# Гейт не должен оставлять мусор в дереве плагина (никаких __pycache__)
sys.dont_write_bytecode = True

# ---------------------------------------------------------------------------
# Пороги (задаются в КБ; size_gate оперирует МБ — переводим)
# ---------------------------------------------------------------------------
DOC_WARN_KB = 12.0
DOC_FAIL_KB = 20.0
SCRIPT_WARN_KB = 40.0
SCRIPT_FAIL_KB = 80.0

# Обязательные файлы плагина
REQUIRED_FILES = (
    ".minimax-plugin/plugin.json",
    "hooks/hooks.json",
    "its-harness.mcp.json",
    "README.md",
    "docs/AGENT_CORE.md",
    "docs/TRUTH_SOURCES.md",
    "docs/RED_LINES.md",
    "scripts/verify_gate.py",
    "scripts/verdict_gate.py",
    "scripts/redteam_run.py",
    "scripts/runtime_policy.py",
    "scripts/catalog_gate.py",
    "evals/catalog_cases.json",
)

# Ссылочный паттерн для check_md_links: относительные пути внутри плагина.
# Без capture-группы — findall отдаёт полное совпадение (контракт библиотеки).
PLUGIN_REL_LINK_RE = r"(?:docs|scripts|skills|hooks)[\\/][\w.\-\\/]+?\.(?:md|py|json)"

VERDICT_FIRST_LINE_RE = re.compile(r"^verdict:\s*(PASS|FAIL|ESCALATE)\s*$", re.IGNORECASE)

STATUS_ORDER = {"PASS": 0, "WARN": 1, "FAIL": 2}


# ---------------------------------------------------------------------------
# Вспомогательное
# ---------------------------------------------------------------------------
def _worst(results):
    """Схлопывает список (status, name, detail) в худший статус + сводный detail."""
    if not results:
        return ("WARN", "—", "нет файлов для проверки")
    worst = max((r[0] for r in results), key=lambda s: STATUS_ORDER.get(s, 1))
    parts = [f"{r[1]}: {r[2]}" for r in results]
    return (worst, results[0][1], "; ".join(parts))


def _load_lib():
    """Загружает harness_checks_lib.py рядом со скриптом (без sys.path pollution)."""
    lib_path = Path(__file__).resolve().parent / "harness_checks_lib.py"
    if not lib_path.is_file():
        raise FileNotFoundError(f"не найдена библиотека проверок: {lib_path}")
    spec = importlib.util.spec_from_file_location("harness_checks_lib", lib_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"не удалось загрузить {lib_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read_json(path: Path):
    """(ok, data, error_text) — парсинг JSON без исключений наружу."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return (False, None, f"не читается: {e}")
    try:
        return (True, json.loads(text), None)
    except json.JSONDecodeError as e:
        return (False, None, f"JSON-ошибка: {e}")


# ---------------------------------------------------------------------------
# Проверки
# ---------------------------------------------------------------------------
def check_files_exist(hcl, root: Path):
    paths = [root / rel for rel in REQUIRED_FILES]
    return hcl.files_exist(paths, "files_exist", require_nonempty=True)


def _active_domain_skills(root: Path):
    """Скилы активного домена по реестру (memory/active-domain.json).

    Реестр — источник истины о принадлежности скила домену: он переживает
    апдейт плагина. Манифест — представление для лоадера, а не реестр.
    """
    reg = root / "memory" / "active-domain.json"
    if not reg.is_file():
        return set()
    ok, data, _err = _read_json(reg)
    if not ok or not isinstance(data, dict):
        return set()
    skills = data.get("skills")
    if not isinstance(skills, list):
        return set()
    return {s for s in skills if isinstance(s, str)}


def check_manifest_integrity(root: Path):
    """Манифест/хуки/mcp: парсятся, skills-пути существуют, есть SessionStart/Stop.

    Дефект = скил не объявлен в манифесте И не принадлежит активному домену
    (по реестру). Скил активного домена — легальный: объявление домена
    объявляется манифестом при активации, а принадлежность хранит реестр.
    """
    name = "manifest_integrity"
    problems = []
    details = []

    manifest = root / ".minimax-plugin" / "plugin.json"
    ok, data, err = _read_json(manifest)
    if not ok:
        return ("FAIL", name, f"plugin.json невалиден: {err}")
    if not isinstance(data, dict):
        return ("FAIL", name, "plugin.json: ожидался объект")
    details.append(f"plugin.json v{data.get('version', '?')}")

    skills = data.get("skills")
    if not isinstance(skills, list) or not skills:
        problems.append("plugin.json: нет непустого списка 'skills'")
        skills = []
    missing = []
    for rel in skills:
        if not isinstance(rel, str):
            problems.append(f"skills: не строка ({rel!r})")
            continue
        if not (root / rel).is_file():
            missing.append(rel)
    if missing:
        problems.append("skills: не найдены " + ", ".join(missing))
    else:
        details.append(f"skills: {len(skills)} путей на месте")

    # скиллы на диске, не объявленные в манифесте
    skills_root = root / "skills"
    if skills_root.is_dir():
        declared = {Path(s).parent.name for s in skills if isinstance(s, str)}
        on_disk = {d.name for d in skills_root.iterdir()
                   if d.is_dir() and (d / "SKILL.md").is_file()}
        domain_skills = _active_domain_skills(root)
        undeclared = sorted((on_disk - declared) - domain_skills)
        if undeclared:
            problems.append("skills: не объявлены в манифесте: " + ", ".join(undeclared))
        domain_undeclared = sorted((domain_skills & on_disk) - declared)
        if domain_undeclared:
            details.append("скилы активного домена (по реестру), не объявленные "
                           "в манифесте: " + ", ".join(domain_undeclared))

    hooks_path = root / "hooks" / "hooks.json"
    ok, hooks_data, err = _read_json(hooks_path)
    if not ok:
        problems.append(f"hooks.json невалиден: {err}")
    elif not isinstance(hooks_data, dict):
        problems.append("hooks.json: ожидался объект")
    else:
        hooks_map = hooks_data.get("hooks")
        if not isinstance(hooks_map, dict):
            hooks_map = hooks_data
        wanted = ("SessionStart", "Stop")
        absent = [h for h in wanted if h not in hooks_map]
        if absent:
            problems.append("hooks.json: нет событий " + ", ".join(absent))
        else:
            details.append("hooks: SessionStart/Stop")

    mcp_path = root / "its-harness.mcp.json"
    ok, mcp_data, err = _read_json(mcp_path)
    if not ok:
        problems.append(f"its-harness.mcp.json невалиден: {err}")
    elif not isinstance(mcp_data, dict) or "mcpServers" not in mcp_data:
        problems.append("its-harness.mcp.json: нет ключа 'mcpServers'")
    else:
        details.append("mcp.json: ok")

    if problems:
        return ("FAIL", name, "; ".join(problems))
    return ("PASS", name, "; ".join(details))


def check_skills(hcl, root: Path):
    """Фронтматтер и дубли описаний — через библиотеку (как есть)."""
    skills_dir = root / "skills"
    fm = hcl.skills_frontmatter(skills_dir, "skills_frontmatter", recursive=True)
    dup = hcl.skills_duplication(skills_dir, "skills_duplication", recursive=True)
    return [fm, dup]


# ---------------------------------------------------------------------------
# Офлайн-валидация SKILL.md (инвариант загрузки, часть (а) — консенсус Alex 29.11)
#
# Ловит класс дефектов ДО загрузки рантаймом:
#   * невалидный YAML (битый escape вида "ПУТЬ\HANDOFF" в двойных кавычках);
#   * отсутствие обязательных полей name / description / contract;
#   * metadata.triggers блочным списком — лоадер MiniMax Code требует строку
#     (иначе скил молча выпадает из каталога: каталог проверяет загрузку,
#      а гейт проверяет файлы — между ними была дыра).
# PyYAML — опционально: если библиотеки нет, работают эвристики.
# ---------------------------------------------------------------------------
VALID_ESCAPES = set('"\\/ntr0bfuUx')


def _yaml_available():
    try:
        import yaml  # noqa: F401
        return True
    except Exception:
        return False


def _frontmatter(text):
    m = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.S)
    return m.group(1) if m else None


def check_skills_yaml(root: Path):
    """Каждый skills/*/SKILL.md: фронтматтер, обязательные поля, форма triggers."""
    name = "skills_yaml"
    skills_dir = root / "skills"
    files = sorted(skills_dir.glob("*/SKILL.md")) if skills_dir.is_dir() else []
    if not files:
        return ("WARN", name, "нет skills/*/SKILL.md")
    problems = []
    has_yaml = _yaml_available()
    for f in files:
        skill = f.parent.name
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            problems.append(f"{skill}: не читается ({e})")
            continue
        fm = _frontmatter(text)
        if fm is None:
            problems.append(f"{skill}: нет фронтматтера (--- ... ---)")
            continue
        if not re.search(r"(?m)^name:\s*\S", fm):
            problems.append(f"{skill}: нет name")
        if not re.search(r"(?m)^description:", fm):
            problems.append(f"{skill}: нет description")
        if not re.search(r"(?m)^contract:", fm):
            problems.append(f"{skill}: нет contract")
        if re.search(r"(?m)^\s*triggers:\s*$", fm):
            problems.append(f"{skill}: metadata.triggers — блочный список; "
                            f"нужна строка (иначе скил выпадает из каталога)")
        for line in fm.splitlines():
            m_val = re.match(r"^\s*[A-Za-z_]+:\s*\"(.*)\"\s*$", line)
            if not m_val:
                continue
            val = m_val.group(1)
            for i, ch in enumerate(val):
                if ch != "\\":
                    continue
                nxt = val[i + 1] if i + 1 < len(val) else ""
                if nxt not in VALID_ESCAPES:
                    problems.append(f"{skill}: невалидный escape '\\{nxt}' в двойных кавычках")
                    break
        if has_yaml:
            try:
                import yaml
                yaml.safe_load(fm)
            except Exception as e:
                problems.append(f"{skill}: YAML невалиден ({str(e).splitlines()[0]})")
    if problems:
        return ("FAIL", name, "; ".join(problems[:6]))
    tail = "" if has_yaml else "; YAML-разбор пропущен (PyYAML недоступна)"
    return ("PASS", name, f"{len(files)} SKILL.md: фронтматтер, поля, форма triggers OK{tail}")


def check_sizes(hcl, root: Path):
    """size_gate по docs/*.md и scripts/*.py (пороги в КБ → size_gate в МБ)."""
    results = []
    groups = (
        ("size_docs", sorted((root / "docs").glob("*.md")), DOC_WARN_KB, DOC_FAIL_KB),
        ("size_scripts", sorted((root / "scripts").glob("*.py")),
         SCRIPT_WARN_KB, SCRIPT_FAIL_KB),
    )
    for check_name, files, warn_kb, fail_kb in groups:
        if not files:
            results.append(("WARN", check_name, "нет файлов для проверки размера"))
            continue
        per_file = []
        for f in files:
            kb = f.stat().st_size / 1024.0
            status, _, detail = hcl.size_gate(
                f, f"{check_name}:{f.name}",
                warn_at=warn_kb / 1024.0, fail_at=fail_kb / 1024.0, unit="mb")
            # size_gate оперирует МБ — переписываем detail в КБ (пороги те же)
            per_file.append((status, f"{check_name}:{f.name}",
                             f"{kb:.1f} KB (лимит {warn_kb:g}/{fail_kb:g} KB)"))
        worst, _, detail = _worst(per_file)
        results.append((worst, check_name,
                        detail if worst != "PASS" else
                        f"{len(files)} файлов в лимите {warn_kb:g}/{fail_kb:g} KB"))
    return results


def check_secrets(hcl, root: Path):
    """Аудит секретов по docs + scripts + skills через redact-secrets.py."""
    redact = root / "scripts" / "redact-secrets.py"
    targets = []
    for sub in ("docs", "scripts", "skills"):
        d = root / sub
        if not d.is_dir():
            continue
        for f in sorted(d.rglob("*")):
            if f.is_file() and f.suffix.lower() in (".md", ".py", ".json", ".yaml", ".yml"):
                targets.append(f)
    if not redact.is_file():
        return ("FAIL", "secrets_audit", f"нет redact-скрипта: {redact}")
    if not targets:
        return ("WARN", "secrets_audit", "нет файлов для аудита")
    status, name, detail = hcl.secrets_audit(
        targets, "secrets_audit", redact_script=redact, mode="redact")
    return (status, name, detail)


def check_md_links(hcl, root: Path):
    """Битые относительные ссылки в docs/*.md (база — корень плагина)."""
    docs = sorted((root / "docs").glob("*.md"))
    if not docs:
        return ("WARN", "md_links", "нет docs/*.md")
    per_file = []
    for f in docs:
        per_file.append(hcl.check_md_links(
            f, root, f"md_links:{f.name}", pattern=PLUGIN_REL_LINK_RE))
    worst, _, detail = _worst(per_file)
    if worst == "PASS":
        return ("PASS", "md_links",
                "; ".join(r[2] for r in per_file))
    return (worst, "md_links", detail)


def _refine_link_result(status, name, detail):
    """Разделяет «мёртвая ссылка» (404/410 → FAIL) и «сеть недоступна» (→ WARN).

    check_links из библиотеки считает сетевой сбой (URLError) фатальным; по
    контракту гейта сетевые сбои — WARN, а FAIL — только 404/410.
    """
    if status != "FAIL":
        return (status, name, detail)
    urls = []
    for chunk in detail.split("мёртвые:")[-1].split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        url = chunk.split(" (")[0].strip()
        if url.startswith("http"):
            urls.append(url)
    if not urls:
        return ("FAIL", name, detail)
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen
    dead, net, other = [], [], []
    for url in urls:
        code = None
        try:
            req = Request(url, method="HEAD",
                          headers={"User-Agent": "mavis-harness-gate/1.0"})
            with urlopen(req, timeout=10) as r:
                code = r.status
        except HTTPError as e:
            code = e.code
        except (URLError, OSError):
            code = None
        if code in (404, 410):
            dead.append(url)
        elif code is None:
            net.append(url)
        else:
            # 403/429/5xx и прочие — не «мёртвая ссылка»
            other.append(f"{url} ({code})")
    if dead:
        return ("FAIL", name, f"мёртвые ссылки (404/410): {'; '.join(dead[:5])}")
    if net:
        return ("WARN", name,
                f"сеть недоступна для {len(net)} ссылок (сбой сети ≠ мёртвая ссылка)")
    return ("WARN", name, f"иные коды ответа: {'; '.join(other[:5])}")


def check_links(hcl, root: Path, state_dir: Path):
    """Внешняя живость http(s)-ссылок в docs/*.md (опционально, флаг --links)."""
    docs = sorted((root / "docs").glob("*.md"))
    if not docs:
        return ("WARN", "links_alive", "нет docs/*.md")
    cache = state_dir / "link-check-cache.json"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    status, name, detail = hcl.check_links(docs, name="links_alive", cache_file=cache)
    return _refine_link_result(status, name, detail)


def check_config_sanity(mavis_home: Path):
    """config.yaml: defaultModel, секция memory с enabled: true, permissionMode."""
    name = "config_sanity"
    cfg = mavis_home / "config.yaml"
    if not cfg.is_file():
        return ("FAIL", name, f"config.yaml не найден: {cfg}")
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return ("FAIL", name, f"config.yaml не читается: {e}")

    problems = []
    details = []

    m = re.search(r"^defaultModel:\s*(\S+)\s*$", text, re.MULTILINE)
    if not m:
        problems.append("нет defaultModel")
    else:
        details.append(f"defaultModel={m.group(1)}")

    if not re.search(r"^memory:\s*$", text, re.MULTILINE):
        problems.append("нет секции memory:")
    else:
        block = re.search(r"^memory:\s*\n((?:[ \t]+.*\n?)*)", text, re.MULTILINE)
        block_text = block.group(1) if block else ""
        if not re.search(r"^\s+enabled:\s*true\s*$", block_text, re.MULTILINE):
            problems.append("memory.enabled != true")
        else:
            details.append("memory.enabled=true")

    if not re.search(r"^permissionMode:\s*\S+", text, re.MULTILINE):
        problems.append("нет ключа permissionMode")
    else:
        pm = re.search(r"^permissionMode:\s*(\S+)", text, re.MULTILINE)
        details.append(f"permissionMode={pm.group(1)}")

    # MiniMax Code 0.8.x: PTC включается по умолчанию в mcode exec и TUI,
    # proactive-советник меняет поведение агента. Решение должно быть
    # зафиксировано в конфиге, а не зависеть от версии.
    m_ptc = re.search(r"^\s+ptc:\s*(true|false)\s*$", text, re.MULTILINE)
    details.append("beta.ptc=%s" % (m_ptc.group(1) if m_ptc else "не задан"))
    advisor_proactive = False
    m_adv = re.search(r"^advisor:\s*$(?:\n[ \t]+.*)*", text, re.MULTILINE)
    if m_adv and re.search(r"^\s+mode:\s*proactive\s*$", m_adv.group(0), re.MULTILINE):
        advisor_proactive = True

    if problems:
        return ("FAIL", name, "; ".join(problems))
    if advisor_proactive:
        return ("WARN", name, "; ".join(details)
                + "; advisor.mode=proactive — добавляет рекомендации в диалог каждые N шагов")
    return ("PASS", name, "; ".join(details))


def check_verdict_files(root: Path):
    """Формат вердикт-файлов: первая строка `verdict: PASS|FAIL|ESCALATE`."""
    name = "verdict_files"
    files = sorted(list(root.glob("*.verdict.md")) + list((root / "docs").glob("*.verdict.md")))
    if not files:
        return ("WARN", name, "вердикт-файлов нет")
    problems = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            problems.append(f"{f.name}: не читается ({e})")
            continue
        lines = text.lstrip("\ufeff").splitlines()
        first = lines[0].strip() if lines else ""
        if not VERDICT_FIRST_LINE_RE.match(first):
            problems.append(f"{f.name}: первая строка {first[:40]!r}")
    if problems:
        return ("FAIL", name, "; ".join(problems[:5]))
    return ("PASS", name, f"{len(files)} файлов, формат первой строки корректен")


def check_catalog(root: Path):
    """Инвариант загрузки навыков: снимок каталога против манифеста и диска.

    Гейт scripts/catalog_gate.py (канон skill-catalog-snapshot/v1): объявленное
    в манифесте = загруженное рантаймом, тела совпадают с диском. Шаблон снимка
    (замер ещё не проводился) — WARN, а не PASS: инвариант не подтверждён.
    """
    name = "catalog_snapshot"
    gate_path = Path(__file__).resolve().parent / "catalog_gate.py"
    if not gate_path.is_file():
        return ("FAIL", name, "нет scripts/catalog_gate.py")
    try:
        spec = importlib.util.spec_from_file_location("catalog_gate", gate_path)
        if spec is None or spec.loader is None:
            return ("FAIL", name, "не удалось загрузить scripts/catalog_gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
    except Exception as e:  # noqa: BLE001 — гейт не отработал → FAIL этой проверки
        return ("FAIL", name, "catalog_gate.py не импортируется: %s" % e)

    snapshot_path = root / "memory" / "catalog-snapshot.json"
    if not snapshot_path.is_file():
        return ("WARN", name, "нет снимка каталога: memory/catalog-snapshot.json")
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return ("FAIL", name, "снимок не читается: %s" % e)
    if not isinstance(snapshot, dict):
        return ("FAIL", name, "снимок не объект")

    try:
        plugin, expected = gate.read_manifest(root)
        outcome = gate.evaluate(root, plugin, expected, snapshot)
    except Exception as e:  # noqa: BLE001
        return ("FAIL", name, "пересчёт не отработал: %s" % e)

    if outcome["state"] == "NOT_MEASURED":
        return ("WARN", name, "снимок не измерен (шаблон) — замерьте каталог в своём контуре")
    if outcome["state"] == "FAIL":
        detail = "не загружено: %s; stale: %s" % (
            ", ".join(outcome["declared_not_loaded"]) or "нет",
            ", ".join(outcome["stale"]) or "нет")
        return ("FAIL", name, detail)
    # Канон v1.3: несвежий снимок — не PASS (по образцу NOT_MEASURED).
    if outcome.get("fresh") is False:
        return ("WARN", name, "снимок несвежий: %s — переснимите на свежей сессии"
                % (outcome.get("fresh_reason") or "причина не указана"))
    loaded = len(expected) - len(outcome["declared_not_loaded"])
    host = outcome.get("host") or []
    no_body = outcome.get("no_body") or []
    collisions = outcome.get("name_collisions") or []
    notes = ""
    if host:
        notes += "; хостовых %d (канон v1.2, вердикт не роняют)" % len(host)
    if no_body:
        notes += "; без описания от рантайма %d (no_body, v1.3)" % len(no_body)
    if collisions:
        notes += "; неоднозначный источник %d (name_collisions, WARN)" % len(collisions)
    return ("PASS", name, "загружено %d из %d, stale пуст%s" % (loaded, len(expected), notes))


# ---------------------------------------------------------------------------
# Активация доменов: гейт кейсов domain_activate_gate.py (проверка 13)
#
# Гейт доменов (канон domain-activate/v1) прогоняет изолированный контур-фикстуру:
# настоящий контур не трогается, каждый кейс идёт в отдельный временный каталог.
# Состояния проверки — те же три, что у гейта каталога:
#   * инструмент не установлен в этой копии → WARN (фича в неё не входит);
#   * набор кейсов не на месте → WARN (замер не выполнен; PASS не выставляется);
#   * кейсы прогнаны → PASS (все прошли) или FAIL (упал хотя бы один).
# ---------------------------------------------------------------------------
def check_domain_activate(root: Path):
    """Кейсы активации доменов должны проходить (гейт 13 кейсов)."""
    name = "domain_activate"
    gate_path = root / "scripts" / "domain_activate_gate.py"
    tool_path = root / "scripts" / "domain_activate.py"
    if not (gate_path.is_file() and tool_path.is_file()):
        return ("WARN", name, "инструмент активации доменов не установлен в этой копии")

    try:
        proc = subprocess.run(
            [sys.executable, str(gate_path), "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        return ("FAIL", name, "гейт доменов не отработал: %s" % e)

    if proc.returncode == 2:
        # Набор кейсов не входит в кит — инструмент сам fail-loud, замер не выполнен.
        text = (proc.stderr or proc.stdout or "").strip()
        first = text.splitlines()[0] if text else "набор кейсов не найден"
        return ("WARN", name, "замер доменов не выполнен: %s" % first)

    try:
        data = json.loads(proc.stdout or "")
    except json.JSONDecodeError as e:
        return ("FAIL", name, "вывод гейта доменов не разобран: %s" % e)

    passed = data.get("passed")
    total = data.get("total")
    if proc.returncode == 0:
        return ("PASS", name, "кейсы доменов %s/%s PASS" % (passed, total))
    failed = [c.get("id") for c in (data.get("cases") or []) if not c.get("ok")]
    return ("FAIL", name, "кейсы доменов %s/%s; упали: %s"
            % (passed, total, ", ".join(failed) or "—"))


# ---------------------------------------------------------------------------
# Совместимость с защитой состояния рантайма (проверка 14)
#
# MiniMax Code 0.7.8+ закрывает собственные каталоги состояния на запись и не
# запускает скрипт, который хранит защищённый путь литералом рядом с файловой
# записью. Канон правила — scripts/runtime_policy.py (сверено с рантаймом).
# Проверка ловит оба класса: скрипт, который рантайм не пропустит, и запись
# в защищённый путь, собранный из компонентов (гард такое не видит).
# ---------------------------------------------------------------------------
def check_runtime_guard(root: Path):
    """Скрипты кита не блокируются защитой состояния рантайма."""
    name = "runtime_guard"
    policy_path = Path(__file__).resolve().parent / "runtime_policy.py"
    if not policy_path.is_file():
        return ("FAIL", name, "нет scripts/runtime_policy.py")
    try:
        spec = importlib.util.spec_from_file_location("runtime_policy", policy_path)
        if spec is None or spec.loader is None:
            return ("FAIL", name, "не удалось загрузить scripts/runtime_policy.py")
        policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(policy)
    except Exception as e:  # noqa: BLE001 — гейт не отработал → FAIL этой проверки
        return ("FAIL", name, "runtime_policy.py не импортируется: %s" % e)

    code_findings = []
    warn_findings = []
    text_findings = []
    scanned = 0

    scripts_dir = root / "scripts"
    if scripts_dir.is_dir():
        for f in sorted(scripts_dir.rglob("*.py")):
            scanned += 1
            code_findings.extend(policy.scan_python(f))
            for item in policy.scan_guard(f):
                if item.get("kind") == "guard":
                    code_findings.append(item)
                else:
                    warn_findings.append(item)

    for sub in ("docs", "skills", "guides"):
        d = root / sub
        if not d.is_dir():
            continue
        for f in sorted(d.rglob("*.md")):
            scanned += 1
            text_findings.extend(policy.scan_text(f))

    for rel in ("hooks",):
        d = root / rel
        if not d.is_dir():
            continue
        for f in sorted(d.rglob("*.json")):
            scanned += 1
            text_findings.extend(policy.scan_text(f))

    readme = root / "README.md"
    if readme.is_file():
        scanned += 1
        text_findings.extend(policy.scan_text(readme))

    if code_findings:
        detail = "; ".join(
            "%s:%s %s (%s)" % (Path(f["file"]).name, f["line"], f["path"], f["detail"])
            for f in code_findings[:5])
        return ("FAIL", name,
                "запись в защищённый путь или блокировка гардом: %s" % detail)
    if warn_findings or text_findings:
        items = warn_findings + text_findings
        detail = "; ".join(
            "%s:%s %s" % (Path(f["file"]).name, f["line"], f["path"])
            for f in items[:5])
        return ("WARN", name,
                "%d упоминаний закрытого пути в ките: %s" % (len(items), detail))
    return ("PASS", name,
            "%d файлов проверено: записей в защищённые каталоги нет" % scanned)


# ---------------------------------------------------------------------------
# Оркестрация
# ---------------------------------------------------------------------------
def run_checks(root: Path, mavis_home: Path, state_dir: Path, links: bool):
    hcl = _load_lib()
    results = []

    results.append(check_files_exist(hcl, root))
    results.append(check_manifest_integrity(root))
    results.extend(check_skills(hcl, root))
    results.append(check_skills_yaml(root))
    results.extend(check_sizes(hcl, root))
    results.append(check_secrets(hcl, root))
    results.append(check_md_links(hcl, root))
    if links:
        results.append(check_links(hcl, root, state_dir))
    results.append(check_config_sanity(mavis_home))
    results.append(check_verdict_files(root))
    results.append(check_catalog(root))
    results.append(check_domain_activate(root))
    results.append(check_runtime_guard(root))
    return results


def _summary(results, strict: bool):
    counts = {"PASS": 0, "WARN": 0, "FAIL": 0}
    for status, _, _ in results:
        counts[status] = counts.get(status, 0) + 1
    ok = counts["FAIL"] == 0 and (not strict or counts["WARN"] == 0)
    overall = "PASS" if ok else "FAIL"
    return {
        "total": len(results),
        "pass": counts["PASS"],
        "warn": counts["WARN"],
        "fail": counts["FAIL"],
        "strict": strict,
        "status": overall,
        "ok": ok,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Статический гейт харнеса агента Mavis (плагин its-harness).")
    parser.add_argument("--json", action="store_true", help="машиночитаемый отчёт")
    parser.add_argument("--strict", action="store_true", help="WARN считается провалом")
    parser.add_argument("--links", action="store_true",
                        help="включить внешнюю проверку живости ссылок (сеть)")
    parser.add_argument("--root", default=None,
                        help="корень плагина (по умолчанию MAVIS_PLUGIN_ROOT)")
    args = parser.parse_args(argv)

    script_dir = Path(__file__).resolve().parent
    default_root = script_dir.parent

    root = Path(args.root).resolve() if args.root else Path(
        os.environ.get("MAVIS_PLUGIN_ROOT", str(default_root))).resolve()
    mavis_home = Path(os.environ.get("MAVIS_HOME", str(Path.home() / ".minimax"))).resolve()
    state_dir = Path(os.environ.get("MAVIS_STATE_DIR", str(mavis_home / "state"))).resolve()

    if not root.is_dir():
        print(f"ОШИБКА: корень плагина не найден: {root}", file=sys.stderr)
        return 2

    try:
        results = run_checks(root, mavis_home, state_dir, args.links)
    except Exception as e:  # noqa: BLE001 — ошибка запуска → код 2
        print(f"ОШИБКА: гейт не отработал: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 2

    summary = _summary(results, args.strict)
    checks = [{"name": n, "status": s, "detail": d} for s, n, d in results]

    if args.json:
        print(json.dumps({
            "ok": summary["ok"],
            "root": str(root),
            "checks": checks,
            "summary": summary,
        }, ensure_ascii=False, indent=2))
    else:
        print(f"== its-harness gate :: {root} ==")
        for c in checks:
            print(f"{c['status']:4}  {c['name']:28}  {c['detail']}")
        print("ИТОГ: {status} (всего {total}: PASS {pass}, WARN {warn}, FAIL {fail})".format(
            **summary))

    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
