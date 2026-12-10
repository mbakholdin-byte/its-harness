#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""domain_activate.py — активация/деактивация доменных паков its-harness по команде.

Что делает:
  * `list`    — показывает доступные пак�� и активный домен;
  * `enable`  — копирует скилы пака в <контур>/skills/, темы — в <контур>/memory/topics/,
                объявляет доменные скилы в манифесте контура (.minimax-plugin/plugin.json),
                пишет реестр <контур>/memory/active-domain.json;
  * `disable` — удаляет РОВНО файлы из реестра (чужое не трогает), восстанавливает манифест
                контура байт-в-байт из реестра и снимает реестр;
  * `verify`  — гейт инварианта: после enable доменные скилы должны появиться в каталоге
                навыков рантайма. Снимок каталога валиден только на свежей сессии
                (канон skill-catalog-snapshot/v1), поэтому проверка — отдельной командой,
                а не шагом внутри enable.

Механика манифеста (canon domain-manifest/v1):
  * рантайм грузит ровно skills[] из манифеста, поэтому доменные скилы должны быть
    объявлены — иначе они лежат на диске, но в каталог не попадают;
  * запись атомарная: tmp + replace, сверка sha256, откат при любом сбое
    (файлы пака удаляются, манифест возвращается в исходное состояние);
  * дубль объявления — отказ (активация отменена целиком);
  * манифест КИТА — зона владельца кита (single-writer): инструмент правит только
    манифест КОНТУРА (--contour) и отказывается трогать манифест кита;
  * реестр хранит manifest_backup (исходные байты, base64) и sha256 до/после —
    по ним disable восстанавливает манифест байт-в-байт.

Пути (в ките не должно быть контурных путей):
  * корень паков разрешается ЦЕПОЧКОЙ: --packs-root → $DOMAIN_PACKS_ROOT →
    <кит>/../domain-packs → <контур>/../domain-packs → packs_root из PROFILES.json;
  * контур по умолчанию — <рантайм>/plugins/its-harness (рантайм = домашний
    каталог рантайма, каталог `.minimax` в домашней папке; можно
    переопределить --home или $MINIMAX_HOME). Если контур не найден — явная ошибка
    с подсказкой (fail-loud, молчаливого дефолта нет).

Использование:
    python scripts/domain_activate.py list
    python scripts/domain_activate.py enable <domain> [--contour DIR] [--dry-run]
    python scripts/domain_activate.py disable [--contour DIR] [--dry-run]
    python scripts/domain_activate.py verify [--contour DIR] [--snapshot FILE]

Коды выхода:
    0 — успех (для verify: PASS);
    1 — отказ (для verify: FAIL — доменный скил не загружен рантаймом);
    2 — ошибка запуска (для verify: NOT_MEASURED — снимка нет или он несвежий;
        PASS по неизмеренному состоянию не выставляется никогда).

Зависимости: только stdlib.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

__version__ = "1.1.0"

HERE = Path(__file__).resolve().parent
KIT_ROOT = HERE.parent                       # корень кита (its-harness/)
PLUGIN_NAME = "its-harness"
ACTIVE_REL = ("memory", "active-domain.json")
SNAPSHOT_REL = ("memory", "catalog-snapshot.json")
MANIFEST_REL = (".minimax-plugin", "plugin.json")
PACK_MARKER = "pack.md"
ENV_PACKS = "DOMAIN_PACKS_ROOT"
ENV_HOME = "MINIMAX_HOME"
# Маркеры кита: каталог с доменными паками или реестр профилей партнёров.
# По ним китоподобная цель отличается от обычного контура (решение 0.7.0).
KIT_MARKER_DIRS = ("domain-packs",)
KIT_MARKER_FILES = ("for_partners/PROFILES.json",)
# Под-формат манифеста: поля manifest_* в реестре активации (canon реестра прежний).
MANIFEST_CANON = "domain-manifest/v1"


# --------------------------------------------------------------------------- #
# Разрешение путей                                                             #
# --------------------------------------------------------------------------- #

def runtime_home(explicit: str | None) -> Path:
    """Корень рантайма MiniMax Code (по умолчанию — домашний каталог рантайма)."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get(ENV_HOME)
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".minimax").resolve()


def resolve_contour(explicit: str | None, home: Path, required: bool = True) -> Path | None:
    """Контур — установленная копия плагина. Молчаливого дефолта нет."""
    if explicit:
        contour = Path(explicit).expanduser().resolve()
        if not contour.is_dir():
            raise SystemExit(
                "ERR: контур не найден: %s\n"
                "     Укажи существующий каталог через --contour." % contour)
        return contour
    candidate = home / "plugins" / PLUGIN_NAME
    if candidate.is_dir():
        return candidate
    if not required:
        return None
    raise SystemExit(
        "ERR: контур по умолчанию не найден: %s\n"
        "     Что сделать: (1) передать --contour <каталог плагина>;\n"
        "     (2) задать %s=<корень рантайма>;\n"
        "     (3) запустить инструмент из установленного плагина, где <рантайм>/plugins/%s существует."
        % (candidate, ENV_HOME, PLUGIN_NAME))


def _profiles_packs_root() -> Path | None:
    """packs_root из реестра профилей (for_partners/PROFILES.json) — источник истины."""
    profiles = KIT_ROOT.parent.parent / "for_partners" / "PROFILES.json"
    if not profiles.is_file():
        return None
    try:
        data = json.loads(profiles.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    root = data.get("packs_root")
    return Path(root) if root else None


def resolve_packs_root(explicit: str | None, contour: Path | None) -> tuple[Path, str]:
    """Корень паков — цепочкой разрешения. Возвращает (путь, откуда взят)."""
    chain: list[tuple[Path, str]] = []

    if explicit:
        chain.append((Path(explicit).expanduser(), "--packs-root"))
    env = os.environ.get(ENV_PACKS)
    if env:
        chain.append((Path(env).expanduser(), "$" + ENV_PACKS))
    chain.append((KIT_ROOT.parent / "domain-packs", "<кит>/../domain-packs"))
    if contour is not None:
        chain.append((contour.parent / "domain-packs", "<контур>/../domain-packs"))
    profiles = _profiles_packs_root()
    if profiles is not None:
        chain.append((profiles, "PROFILES.json:packs_root"))

    for path, source in chain:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.is_dir():
            return resolved, source

    tried = "\n".join("     %-28s <- %s" % (str(p), s) for p, s in chain)
    raise SystemExit(
        "ERR: корень доменных паков не найден. Проверенные источники:\n%s\n"
        "     Что сделать: (1) передать --packs-root <каталог паков>;\n"
        "     (2) задать %s=<каталог паков>;\n"
        "     (3) положить пакеты в <кит>/../domain-packs." % (tried, ENV_PACKS))


def resolve_packs_root_for_verify(explicit: str | None, contour: Path | None) -> tuple[Path, str]:
    """Для `verify` источник истины — реестр активации: корень паков из записи enable.

    Реестр помнит, откуда пакет был взят (`pack_dir`), поэтому проверка не зависит
    ни от env, ни от флагов. Цепочка разрешения остаётся fallback'ом
    (решение Alex alex-2026-11-30-001, п.2).
    """
    if contour is not None:
        registry = active_registry(contour)
        recorded = (registry or {}).get("pack_dir")
        if recorded:
            pack_dir = Path(recorded)
            if pack_dir.is_dir():
                return pack_dir.parent, "реестр:active-domain.json"
    return resolve_packs_root(explicit, contour)


# --------------------------------------------------------------------------- #
# Пакы                                                                          #
# --------------------------------------------------------------------------- #

def list_packs(packs_root: Path) -> list[dict]:
    packs = []
    if not packs_root.is_dir():
        return packs
    for name in sorted(os.listdir(packs_root)):
        pack_dir = packs_root / name
        if not pack_dir.is_dir() or name.startswith("_"):
            continue
        if not (pack_dir / PACK_MARKER).is_file():
            continue
        skills = []
        sk = pack_dir / "skills"
        if sk.is_dir():
            skills = sorted(d.name for d in sk.iterdir()
                            if d.is_dir() and (d / "SKILL.md").is_file())
        topics = []
        mt = pack_dir / "memory-topics"
        if mt.is_dir():
            topics = sorted(d.name for d in mt.iterdir() if d.is_file())
        packs.append({"name": name, "skills": skills, "topics": topics})
    return packs


def active_registry(contour: Path) -> dict | None:
    path = contour.joinpath(*ACTIVE_REL)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Манифест контура                                                              #
# --------------------------------------------------------------------------- #

def manifest_path(contour: Path) -> Path:
    """Манифест установленного плагина (.minimax-plugin/plugin.json)."""
    return contour.joinpath(*MANIFEST_REL)


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def read_manifest(contour: Path) -> tuple[dict | None, bytes | None, str | None]:
    """(данные, исходные байты, ошибка) — манифест читается целиком, без потерь."""
    path = manifest_path(contour)
    if not path.is_file():
        return None, None, "манифест контура не найден: %s" % path
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, None, "манифест контура не читается (%s): %s" % (path, exc)
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, raw, "манифест контура невалиден (%s): %s" % (path, exc)
    if not isinstance(data, dict):
        return None, raw, "манифест контура: ожидался объект"
    return data, raw, None


def manifest_skill_paths(data: dict) -> list[str]:
    """Объявленные пути skills[] (только строки)."""
    skills = data.get("skills")
    if not isinstance(skills, list):
        return []
    return [s for s in skills if isinstance(s, str)]


def kit_like_root(target: Path) -> Path | None:
    """Ближайший китоподобный корень: сама цель или её предок с маркером кита.

    Маркеры кита: каталог `domain-packs/` или файл `for_partners/PROFILES.json`.
    Ищем и в самой цели, и в её предках — корень проекта кита несёт маркер
    внутри себя, а не в предках (решение Alex alex-2026-11-30-001, п.1).
    """
    try:
        current = target.resolve()
    except OSError:
        return None
    for candidate in (current, *current.parents):
        for marker in KIT_MARKER_DIRS:
            if (candidate / marker).is_dir():
                return candidate
        for marker in KIT_MARKER_FILES:
            if (candidate / marker).is_file():
                return candidate
    return None


def assert_manifest_writable(contour: Path, allow_kit_manifest: bool = False) -> None:
    """Манифест КИТА — зона владельца кита (single-writer), инструмент его не правит.

    Инструмент правит манифест КОНТУРА (--contour): это установленная копия
    плагина, которой владеет оператор контура.

    Правило v0.7.0 (решение Alex alex-2026-11-29-012):
      * свой KIT_ROOT — корень кита, из которого запущен инструмент, — можно;
      * строгий подкаталог KIT_ROOT — нельзя (это может быть чужой пакет,
        а не свой дом) — даже из китовой копии;
      * китоподобная цель вне своего KIT_ROOT — нельзя: это дыра
        «контур → манифест кита», закрытая в 0.7.0;
      * `--allow-kit-manifest` снимает блокировку во всех случаях —
        режим владельца кита, осознанный и явный.
    """
    if allow_kit_manifest:
        return

    kit_root = KIT_ROOT.resolve()
    try:
        target_dir = contour.resolve()
    except OSError:
        target_dir = contour
    target = manifest_path(contour).resolve()

    # Свой кит: инструмент запущен из кита и правит манифест своего кита.
    if target_dir == kit_root:
        return

    # Строгий подкаталог кита — нельзя (сохраняем поведение 0.6.x).
    if kit_root in target_dir.parents:
        raise SystemExit(
            "ERR: контур внутри кита — манифест кита не правится: %s\n"
            "     Что сделать: (1) --contour <каталог установленного плагина>;\n"
            "     (2) если правка манифеста кита осознанная — --allow-kit-manifest."
            % target)

    # Китоподобная цель вне своего KIT_ROOT — нельзя (дыра «контур → манифест кита»).
    kit_like = kit_like_root(target_dir)
    if kit_like is not None:
        raise SystemExit(
            "ERR: цель похожа на кит (%s) и не является домом этой копии инструмента: %s\n"
            "     Что сделать: (1) --contour <каталог установленного плагина>;\n"
            "     (2) если правка манифеста кита осознанная — --allow-kit-manifest."
            % (kit_like, target))


def atomic_write_bytes(path: Path, payload: bytes) -> str:
    """Атомарная запись: tmp + replace. Возвращает sha256 фактически записанного."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    return sha256_bytes(path.read_bytes())


def rollback_enable(copied: list[Path], contour: Path,
                    manifest_raw: bytes | None, manifest_changed: bool) -> None:
    """Откат активации: удалить скопированное, вернуть манифет как было."""
    for dst in reversed(copied):
        try:
            if dst.is_dir():
                shutil.rmtree(dst)
            elif dst.exists():
                dst.unlink()
        except OSError:
            pass
    if manifest_changed and manifest_raw is not None:
        try:
            atomic_write_bytes(manifest_path(contour), manifest_raw)
        except OSError:
            pass


def plan_manifest_restore(contour: Path, active: dict) -> dict:
    """План восстановления манифеста: байт-в-байт из реестра или срезка объявлений.

    Обычный путь — байт-в-байт (манифест после активации не менялся).
    Если манифест правили ПОСЛЕ активации, байт-в-байт вернул бы и чужие правки:
    тогда снимаем ровно объявления домена, остальное сохраняем.
    """
    added = list(active.get("manifest_skills_added") or [])
    backup_b64 = active.get("manifest_backup")
    sha_before = active.get("manifest_sha256_before")
    if not backup_b64:
        return {"mode": "none", "added": added,
                "plan": "в реестре нет manifest_backup — манифест не трогаем"}
    try:
        backup = base64.b64decode(backup_b64, validate=True)
    except Exception:  # noqa: BLE001 — битый backup = не трогаем манифест
        return {"mode": "none", "added": added,
                "plan": "manifest_backup не декодируется — манифест не трогаем"}
    if sha256_bytes(backup) != sha_before:
        return {"mode": "none", "added": added,
                "plan": "manifest_backup не совпадает с sha256 до — манифест не трогаем"}

    path = manifest_path(contour)
    current = path.read_bytes() if path.is_file() else b""
    sha_after = active.get("manifest_sha256_after")
    if sha_after and sha256_bytes(current) == sha_after:
        return {"mode": "byte-exact", "backup": backup, "added": added,
                "plan": "восстановление байт-в-байт из реестра (sha256 %s)"
                        % str(sha_before)[:12]}
    return {"mode": "surgical", "backup": backup, "added": added,
            "plan": "манифест менялся после активации — снимаю только объявления домена"}


def apply_manifest_restore(contour: Path, active: dict, restore: dict) -> bool:
    """Восстановление манифеста по плану. False — отказ, манифест не тронут."""
    mode = restore["mode"]
    if mode == "none":
        return True
    path = manifest_path(contour)
    if mode == "byte-exact":
        try:
            atomic_write_bytes(path, restore["backup"])
        except OSError as exc:
            print("FAIL: манифест не восстановлен (%s)" % exc)
            return False
        got = sha256_bytes(path.read_bytes())
        if got != active.get("manifest_sha256_before"):
            print("FAIL: sha256 манифеста после восстановления не совпал")
            return False
        print("  манифест: восстановлен байт-в-байт (sha256 %s)" % got[:12])
        return True

    data, _raw, err = read_manifest(contour)
    if err:
        print("FAIL: %s" % err)
        return False
    added = set(restore["added"])
    if not added:
        return True
    declared = manifest_skill_paths(data)
    new_data = dict(data)
    new_data["skills"] = [s for s in declared if s not in added]
    payload = (json.dumps(new_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        atomic_write_bytes(path, payload)
    except OSError as exc:
        print("FAIL: манифест не восстановлен (%s)" % exc)
        return False
    print("  манифест: сняты объявления домена (остальное сохранено)")
    return True


def plan_enable(pack_dir: Path, contour: Path) -> list[tuple[str, Path, Path]]:
    """План копирования. Возвращает список (вид, источник, приёмник)."""
    files: list[tuple[str, Path, Path]] = []
    skills_dir = pack_dir / "skills"
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir()):
            if not child.is_dir():
                continue
            files.append(("copydir", child, contour / "skills" / child.name))
    topics_dir = pack_dir / "memory-topics"
    if topics_dir.is_dir():
        for child in sorted(topics_dir.iterdir()):
            if not child.is_file():
                continue
            files.append(("copy", child, contour / "memory" / "topics" / child.name))
    return files


def cmd_list(args, packs_root: Path, contour: Path | None) -> int:
    print("корень паков: %s" % packs_root)
    if contour is not None:
        print("контур:       %s" % contour)
        active = active_registry(contour)
        print("активный домен: %s" % (active["domain"] if active else "нет"))
    for pack in list_packs(packs_root):
        print("  %s: скиллы %s" % (pack["name"], pack["skills"]))
        if pack["topics"]:
            print("      темы %s" % pack["topics"])
    return 0


def cmd_enable(args, packs_root: Path, contour: Path) -> int:
    pack_dir = packs_root / args.domain
    if not (pack_dir / PACK_MARKER).is_file():
        print("FAIL: пакет '%s' не найден в %s" % (args.domain, packs_root))
        return 1

    active = active_registry(contour)
    if active:
        print("FAIL: уже активен домен '%s' — сначала disable" % active["domain"])
        return 1

    files = plan_enable(pack_dir, contour)
    if not files:
        print("FAIL: пакет '%s' пуст — нет ни скилов, ни тем" % args.domain)
        return 1

    # Конфликт имён — до любой записи: активация атомарна (либо всё, либо ничего).
    conflicts = [dst for _kind, _src, dst in files if dst.exists()]
    if conflicts:
        for dst in conflicts:
            print("FAIL: %s уже существует — конфликт имён, активация отменена" % dst)
        return 1

    # Манифест контура: рантайм грузит ровно skills[] из манифеста, поэтому доменные
    # скилы должны быть объявлены. Дубль объявления — отказ (активация целиком).
    manifest_data, manifest_raw, manifest_err = read_manifest(contour)
    if manifest_err:
        print("FAIL: %s" % manifest_err)
        print("      Активация отменена: манифест контура обязателен.")
        return 1
    declared = manifest_skill_paths(manifest_data)
    skill_paths = ["skills/%s/SKILL.md" % dst.name
                   for kind, _src, dst in files if kind == "copydir"]
    dupes = [p for p in skill_paths if p in declared]
    if dupes:
        for p in dupes:
            print("FAIL: манифест уже объявляет '%s' — дубль, активация отменена" % p)
        return 1

    for kind, src, dst in files:
        prefix = "[dry] " if args.dry_run else ""
        print("  %s%s: %s -> %s" % (prefix, kind, src, dst))
    print("  %sманифест: объявлено +%s" % ("[dry] " if args.dry_run else "",
                                            ", ".join(skill_paths) or "(без скилов)"))
    if args.dry_run:
        print("[dry] записал бы %s" % str(contour.joinpath(*ACTIVE_REL)))
        print("[dry] ничего не изменено")
        return 0

    if args.allow_kit_manifest:
        print("ВНИМАНИЕ: --allow-kit-manifest — правка манифеста кита разрешена явно "
              "(режим владельца кита).")
    assert_manifest_writable(contour, allow_kit_manifest=args.allow_kit_manifest)

    # Активация атомарна целиком: файлы → манифест → реестр. Любой сбой — откат,
    # тихой частичной активации не бывает.
    copied: list[Path] = []
    manifest_changed = False
    try:
        for kind, src, dst in files:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if kind == "copydir":
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
            copied.append(dst)

        if skill_paths:
            new_data = dict(manifest_data)
            new_data["skills"] = list(declared) + skill_paths
            payload = (json.dumps(new_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            sha_after = atomic_write_bytes(manifest_path(contour), payload)
            if sha_after != sha256_bytes(payload):
                raise RuntimeError("контрольная сумма манифеста не совпала после записи")
            manifest_changed = True

        registry = {
            "domain": args.domain,
            "enabled_at": datetime.now(timezone.utc).isoformat(),
            "pack_dir": str(pack_dir),
            "files": [str(dst) for _kind, _src, dst in files],
            "skills": [dst.name for kind, _src, dst in files if kind == "copydir"],
            "topics": [dst.name for kind, _src, dst in files if kind == "copy"],
            "canon": "domain-activate/v1",
            "manifest_canon": MANIFEST_CANON,
            "manifest_changed": manifest_changed,
            "manifest_skills_added": skill_paths,
            "manifest_backup": base64.b64encode(manifest_raw).decode("ascii"),
            "manifest_sha256_before": sha256_bytes(manifest_raw),
            "manifest_sha256_after": sha256_bytes(manifest_path(contour).read_bytes()),
        }
        registry_path = contour.joinpath(*ACTIVE_REL)
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        registry_path.write_text(
            json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8", newline="\n")
    except Exception as exc:  # noqa: BLE001 — любой сбой = откат
        print("FAIL: сбой активации домена '%s': %s" % (args.domain, exc))
        print("      ОТКАТ: файлы пака удалены, манифест возвращён в исходное состояние.")
        rollback_enable(copied, contour, manifest_raw, manifest_changed)
        return 1

    print("OK: домен '%s' активирован (%d файлов), реестр %s"
          % (args.domain, len(files), registry_path))
    if manifest_changed:
        print("     манифест: +%d объявлений, sha256 %s"
              % (len(skill_paths), registry["manifest_sha256_after"][:12]))
    print("ВНИМАНИЕ: для рантайма MiniMax нужна СВЕЖАЯ сессия, чтобы скилы вошли "
          "в каталог (канон skill-catalog-snapshot/v1).")
    print("         После рестарта клиента: python scripts/domain_activate.py verify")
    return 0


def cmd_disable(args, packs_root: Path, contour: Path) -> int:
    active = active_registry(contour)
    if not active:
        print("FAIL: активного домена нет (нет %s)" % str(contour.joinpath(*ACTIVE_REL)))
        return 1
    files = active.get("files") or []
    restore = plan_manifest_restore(contour, active)

    for dst in files:
        print("  %sremove: %s" % ("[dry] " if args.dry_run else "", dst))
    print("  %sманифест: %s" % ("[dry] " if args.dry_run else "", restore["plan"]))
    if args.dry_run:
        print("[dry] удалил бы %s" % str(contour.joinpath(*ACTIVE_REL)))
        print("[dry] ничего не изменено")
        return 0

    if args.allow_kit_manifest:
        print("ВНИМАНИЕ: --allow-kit-manifest — правка манифеста кита разрешена явно "
              "(режим владельца кита).")
    assert_manifest_writable(contour, allow_kit_manifest=args.allow_kit_manifest)

    # 1. Манифест — сначала: лоадер перестаёт видеть доменные скилы.
    if not apply_manifest_restore(contour, active, restore):
        print("FAIL: манифест не восстановлен — домен остаётся активным, откат не трогал файлы.")
        return 1

    # 2. Файлы пака — ровно те, что в реестре.
    for dst in files:
        path = Path(dst)
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()

    # 3. Реестр.
    registry_path = contour.joinpath(*ACTIVE_REL)
    if registry_path.is_file():
        registry_path.unlink()
    print("OK: домен '%s' деактивирован" % active.get("domain", "?"))
    return 0


def cmd_verify(args, packs_root: Path, packs_source: str, contour: Path) -> int:
    """Гейт инварианта: доменные скилы должны быть в каталоге рантайма."""
    active = active_registry(contour)
    if not active:
        print("NOT_MEASURED: активного домена нет (нет %s) — проверять нечего"
              % str(contour.joinpath(*ACTIVE_REL)))
        return 2

    skills = active.get("skills")
    if not skills:
        # Реестр старого формата — состав скилов берём из пака.
        pack_dir = Path(active.get("pack_dir", ""))
        skills = [dst.name for kind, _src, dst in plan_enable(pack_dir, contour)
                  if kind == "copydir"] if pack_dir.is_dir() else []
    if not skills:
        print("NOT_MEASURED: в реестре нет списка скилов домена '%s'" % active.get("domain"))
        return 2

    # Манифест контура: доменные скилы должны быть объявлены — иначе лоадер их не возьмёт.
    added = list(active.get("manifest_skills_added") or [])
    if added:
        manifest_data, _raw, manifest_err = read_manifest(contour)
        if manifest_err:
            print("FAIL: %s" % manifest_err)
            return 1
        declared = set(manifest_skill_paths(manifest_data))
        undeclared = [p for p in added if p not in declared]
        if undeclared:
            print("НЕ ОБЪЯВЛЕНЫ В МАНИФЕСТЕ: %s" % ", ".join(undeclared))
            print("FAIL: доменные скилы не объявлены в манифесте — лоадер их не грузит.")
            return 1
        print("манифест: объявлены %d из %d доменных скилов" % (len(added), len(added)))

    snapshot_path = (Path(args.snapshot).resolve() if args.snapshot
                     else KIT_ROOT.joinpath(*SNAPSHOT_REL))
    if not snapshot_path.is_file():
        print("NOT_MEASURED: снимок каталога не найден: %s" % snapshot_path)
        print("            Сними снимок на свежей сессии: "
              "python scripts/catalog_snapshot_minimax.py")
        return 2
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print("NOT_MEASURED: снимок не читается (%s): %s" % (snapshot_path, exc))
        return 2

    freshness = snapshot.get("freshness") or {}
    if not freshness.get("fresh"):
        print("NOT_MEASURED: снимок НЕСВЕЖИЙ — навык на диске новее журнала сессии.")
        print("            Перезапусти клиент и сними снимок заново: %s" % snapshot_path)
        return 2

    probe = snapshot.get("loader_probe") or {}
    loaded = set(probe.get("names") or [])
    missing = [s for s in skills
               if s not in loaded and ("%s:%s" % (PLUGIN_NAME, s)) not in loaded]

    print("домен:        %s" % active.get("domain"))
    print("корень паков: %s (%s)" % (packs_root, packs_source))
    print("скилов пака:  %s" % ", ".join(skills))
    print("снимок:       %s" % snapshot_path)
    print("загружено в рантайме: %d из %d" % (len(skills) - len(missing), len(skills)))
    if missing:
        print("НЕ ЗАГРУЖЕНЫ: %s" % ", ".join(missing))
        print("FAIL: доменные скилы не появились в каталоге — перезапусти клиент "
              "и сними снимок заново.")
        return 1
    print("PASS: все доменные скилы в каталоге рантайма")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Активация/деактивация доменных паков its-harness по команде.")
    parser.add_argument("command", choices=["list", "enable", "disable", "verify"])
    parser.add_argument("domain", nargs="?")
    parser.add_argument("--packs-root", default=None, help="корень доменных паков")
    parser.add_argument("--contour", default=None, help="контур (установленный плагин)")
    parser.add_argument("--home", default=None, help="корень рантайма (по умолчанию — домашний каталог рантайма)")
    parser.add_argument("--snapshot", default=None, help="файл снимка каталога для verify")
    parser.add_argument("--allow-kit-manifest", action="store_true",
                        help="разрешить правку манифеста кита (режим владельца кита)")
    parser.add_argument("--dry-run", action="store_true", help="показать план, ничего не менять")
    args = parser.parse_args()

    if args.command == "enable" and not args.domain:
        print("FAIL: укажите домен: enable <domain>")
        return 1

    home = runtime_home(args.home)
    contour = resolve_contour(args.contour, home, required=(args.command != "list"))
    if args.command == "verify":
        packs_root, packs_source = resolve_packs_root_for_verify(args.packs_root, contour)
    else:
        packs_root, packs_source = resolve_packs_root(args.packs_root, contour)

    if args.command == "list":
        return cmd_list(args, packs_root, contour)
    if args.command == "enable":
        return cmd_enable(args, packs_root, contour)
    if args.command == "disable":
        return cmd_disable(args, packs_root, contour)
    return cmd_verify(args, packs_root, packs_source, contour)


if __name__ == "__main__":
    sys.exit(main())
