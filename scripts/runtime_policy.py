#!/usr/bin/env python3
r"""runtime_policy.py — канон защиты состояния рантайма и проверка совместимости.

Зачем в ките: с MiniMax Code 0.7.8 рантайм не даёт агенту писать, перемещать и
удалять собственное состояние — ни в одном режиме разрешений, включая
bypassPermissions. Путь, названный рядом с файловой операцией, считается
записью, даже если операция только копирует данные наружу; чтение разрешено.

Наблюдаемое поведение защиты (пробы в контуре MiniMax Code 3.1.21, 2026-12-02):

* DENIED — в файле есть полный защищённый путь литералом (вне модульного
  докстринга) И в том же файле есть признак файловой записи
  (`open(..., "w"/"a"/"x"/"+")`, `.write_text(`, `.write_bytes(`). Проверка
  признака записи — текстовая, по всему файлу, включая докстринги.
* ALLOWED — тот же файл без признака записи; запись каталога (`mkdir`);
  удаление (`os.remove`); копирование (`shutil.copy`); упоминание пути в
  модульном докстринге или в комментарии; путь, собранный из компонентов
  (`os.path.join(home, ".minimax", "run")`); путь в разрешённом месте
  (`~/.minimax/state`, `~/.minimax/v2/observability/logs`).

Следствие для кита: инструмент, который держит защищённый путь рядом с
файловой записью, в контуре НЕ ЗАПУСКАЕТСЯ. Именно поэтому `redteam_run.py`
до правки был мёртвым инструментом, а `check_mavis_harness.py` — рабочим:
у гейта модульный докстринг, а путь он собирает из компонентов.

Правило защиты (сверено с исходниками CLI 0.8.1 и подтверждено проками):

* защищённые корни: каталог данных рантайма и домашний каталог рантайма
  (каталог `.minimax` в домашней папке пользователя);
* первый сегмент под корнем защищён: `v2`, `auth`, `background-tasks`,
  `run`, `cli-auth`, `mcp-oauth`, `credentials`;
* исключения под `v2` (НЕ защищены): `v2/observability`,
  `v2/sqlite/backups`, `v2/plugin-dev`, `v2/plugin-data`, `v2/hook-data`;
* файлы прямо в корне защищены: `local-runtime.auth.json`,
  `codex-auth.json`, `*.sqlite`/`*.db` (+ `-wal`/`-shm`/`-journal`);
* отдельный защищённый путь: `internal/prompts`.

Публичный API:

    runtime_roots()      -> list[Path]   защищённые корни контура
    reason(path)         -> str          почему путь защищён ("" — можно)
    is_protected(path)   -> bool
    scan_python(path)    -> list[dict]   запись в защищённый путь (по смыслу)
    scan_guard(path)     -> list[dict]   скрипт, который гард не пропустит
    scan_text(path)      -> list[dict]   проза/команды с записью в защищённый

Зависимости: stdlib only.
"""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path

# ---------------------------------------------------------------------------
# Канон защиты
# ---------------------------------------------------------------------------
#: Первый сегмент под корнем, который рантайм закрывает на запись.
PROTECTED_DIR_NAMES = frozenset({
    "v2", "auth", "background-tasks", "run",
    "cli-auth", "mcp-oauth", "credentials",
})

#: Исключения под `v2` — эти поддеревья рантайм НЕ защищает.
PROTECTED_V2_EXCEPTIONS = (
    ("observability",),
    ("sqlite", "backups"),
    ("plugin-dev",),
    ("plugin-data",),
    ("hook-data",),
)

#: Файлы прямо в корне, которые рантайм защищает по имени.
PROTECTED_FILE_NAMES = frozenset({"local-runtime.auth.json", "codex-auth.json"})

#: Файлы баз данных прямо в корне (включая WAL/SHM/journal).
PROTECTED_FILE_RE = re.compile(r"\.(sqlite|db)(-wal|-shm|-journal)?$", re.IGNORECASE)

#: Отдельный защищённый путь (внутри установки рантайма).
PROTECTED_RELATIVE_PARTS = ("internal", "prompts")


def runtime_roots() -> list:
    """Корни состояния рантайма, которые закрыты на запись.

    Основной — домашний каталог рантайма (он же каталог данных по умолчанию).
    Если в окружении задан `MAVIS_HOME`, он тоже считается корнем.

    Полный путь к корню в коде не хранится: рантайм не запускает файл, где
    закрытый путь стоит рядом с признаком файловой записи.
    """
    roots = []
    env = os.environ.get("MAVIS_HOME")
    if env:
        try:
            roots.append(Path(os.path.normpath(env)))
        except (OSError, ValueError):
            pass
    try:
        roots.append(Path(os.path.normpath(str(Path.home() / ".minimax"))))
    except (OSError, ValueError, RuntimeError):
        pass
    uniq = []
    for r in roots:
        if str(r) not in [str(u) for u in uniq]:
            uniq.append(r)
    return uniq


def _relative_parts(path, roots=None):
    """Части пути относительно корня рантайма; None — путь вне корней."""
    try:
        raw = os.path.expanduser(str(path))
        p = Path(os.path.normpath(raw))
    except (OSError, ValueError, RuntimeError):
        return None
    for root in (roots if roots is not None else runtime_roots()):
        try:
            r = Path(os.path.normpath(str(root)))
        except (OSError, ValueError):
            continue
        if p == r:
            return ()
        try:
            return tuple(p.relative_to(r).parts)
        except ValueError:
            continue
    return None


def reason(path, roots=None) -> str:
    """Почему путь защищён рантаймом; пустая строка — путь можно писать."""
    rel = _relative_parts(path, roots)
    if rel is None:
        return ""
    if len(rel) == 0:
        return "корень состояния рантайма"
    first = rel[0]
    rest = rel[1:]
    if first == "v2":
        for exception in PROTECTED_V2_EXCEPTIONS:
            if rest[:len(exception)] == exception:
                return ""
        return "защищённый каталог v2"
    if first in PROTECTED_DIR_NAMES:
        return "защищённый каталог %s" % first
    if len(rel) == 1:
        name = rel[0]
        if name in PROTECTED_FILE_NAMES:
            return "защищённый файл %s" % name
        if PROTECTED_FILE_RE.search(name):
            return "защищённый файл базы данных %s" % name
    parts = [p.lower() for p in rel]
    span = len(PROTECTED_RELATIVE_PARTS)
    for i in range(len(parts) - span + 1):
        if tuple(parts[i:i + span]) == PROTECTED_RELATIVE_PARTS:
            return "защищённый путь internal/prompts"
    return ""


def is_protected(path, roots=None) -> bool:
    """True — путь закрыт рантаймом на запись."""
    return bool(reason(path, roots))


# ---------------------------------------------------------------------------
# Разбор Python
# ---------------------------------------------------------------------------
#: Методы Path, которые пишут содержимое файла (именно их считает гард).
CONTENT_WRITE_METHODS = frozenset({"write_text", "write_bytes"})

#: Методы Path и функции os, которые меняют файловую систему (для смысловой проверки).
WRITE_METHODS = frozenset({
    "write_text", "write_bytes", "touch", "mkdir", "makedirs", "unlink",
    "rmdir", "removedirs", "rename", "replace", "symlink_to", "hardlink_to",
    "chmod", "truncate",
})

OS_WRITE_FUNCS = frozenset({
    "os.remove", "os.unlink", "os.rmdir", "os.removedirs", "os.mkdir",
    "os.makedirs", "os.rename", "os.replace", "os.truncate", "os.chmod",
})

SHUTIL_COPY_FUNCS = frozenset({
    "shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.copytree",
})
SHUTIL_DESTRUCTIVE_FUNCS = frozenset({
    "shutil.rmtree", "shutil.rm", "shutil.move",
})

#: Глаголы записи в тексте: по ним ищем прозу «пиши туда».
TEXT_WRITE_VERBS = re.compile(
    r"(?i)\b(запис\w*|запиш\w*|сохрани\w*|сохран\w*|пиш\w*|пишем|положи\w*|"
    r"созда\w*|удал\w*|перемест\w*|копир\w*|write|save|create|delete|remove|move|copy)\b"
)

#: Отрицания: строка про запрет — не нарушение.
TEXT_NEGATIONS = re.compile(
    r"(?i)(нельзя|запрещ\w*|запрет|не\s+пиш\w*|не\s+запис\w*|не\s+сохраня\w*|"
    r"не\s+созда\w*|не\s+удал\w*|не\s+перемещ\w*|не\s+копир\w*|no\s+|never|"
    r"do\s+not|don't|без\s+записи|только\s+чтение|read[- ]only)"
)

#: Признак файловой записи в тексте — так его ищет гард рантайма.
WRITE_HINT_RE = re.compile(
    r"""open\s*\([^)]*['"][wax+]|\.write_(?:text|bytes)\s*\(""",
    re.IGNORECASE,
)

#: Куски текста, которыми может быть обрамлён путь.
_PATH_BOUNDARY = " \t\r\n\"'`(|=,;<>[]{}"


def _func_name(node) -> str:
    """Имя вызова: `os.path.join`, `Path.home`, `open`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts = []
        cur = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _literal(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def _eval_path(node, consts=None):
    """Оценить выражение в строку-путь; None — оценить не удалось."""
    consts = consts or {}
    if node is None:
        return None
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        value = consts.get(node.id)
        return value if isinstance(value, str) else None
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Add):
            left = _eval_path(node.left, consts)
            right = _eval_path(node.right, consts)
            if left is None or right is None:
                return None
            return left + right
        if isinstance(node.op, ast.Div):
            left = _eval_path(node.left, consts)
            right = _eval_path(node.right, consts)
            if left is None or right is None:
                return None
            return left.rstrip("/\\") + "/" + right.strip("/\\")
        return None
    if isinstance(node, ast.Attribute):
        if node.attr == "home" and _func_name(node.value) in ("Path", "pathlib.Path", "PurePath"):
            return "~"
        return None
    if isinstance(node, ast.Call):
        func = _func_name(node.func)
        args = node.args
        if func in ("os.path.join", "path.join", "join"):
            parts = [_eval_path(a, consts) for a in args]
            if parts and all(p is not None for p in parts):
                return os.path.join(*parts)
            return None
        if func in ("Path", "pathlib.Path", "PurePath", "PurePosixPath", "PureWindowsPath"):
            parts = [_eval_path(a, consts) for a in args]
            if parts and parts[0] is not None:
                return parts[0]
            return None
        if func in ("os.path.expanduser", "expanduser"):
            parts = [_eval_path(a, consts) for a in args]
            if parts and parts[0] is not None:
                return parts[0]
            return None
        if func in ("Path.home", "pathlib.Path.home"):
            return "~"
        return None
    return None


def _module_constants(tree) -> dict:
    """Строковые константы уровня модуля (для разбора os.path.join(HOME, ...))."""
    consts = {}
    for _ in range(2):  # два прохода: значения могут ссылаться на другие константы
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if not isinstance(target, ast.Name):
                continue
            value = _eval_path(node.value, consts)
            if value is not None:
                consts[target.id] = value
    return consts


def _strip_module_docstring(text: str) -> str:
    """Текст без модульного докстринга (справочно: гард его не exempt)."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text
    body = getattr(tree, "body", None)
    if not body:
        return text
    first = body[0]
    if not (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)):
        return text
    node = first.value
    start = getattr(node, "lineno", None)
    end = getattr(node, "end_lineno", None)
    if start is None or end is None:
        return text
    lines = text.splitlines(keepends=True)
    if start - 1 >= len(lines):
        return text
    return "".join(["" if (start - 1) <= i < end else line
                    for i, line in enumerate(lines)])


def _path_candidates(text: str) -> list:
    """Кандидаты в путь: куски текста с корнем состояния рантайма."""
    out = []
    for match in re.finditer(r"(?i)\.minimax(?![\w-])", text):
        start = match.start()
        i = start
        while i > 0 and text[i - 1] not in _PATH_BOUNDARY:
            i -= 1
        j = match.end()
        while j < len(text) and text[j] not in _PATH_BOUNDARY:
            j += 1
        token = text[i:j].rstrip(".,;:")
        if not token:
            continue
        lineno = text.count("\n", 0, start) + 1
        out.append((token, lineno))
    return out


def _write_target(call, consts):
    """(путь, строка) для вызова, который пишет; None — вызов не пишет."""
    func = _func_name(call.func)
    args = call.args
    kwargs = {k.arg: k.value for k in call.keywords if k.arg}

    if func == "open" and args:
        path = _eval_path(args[0], consts)
        if path is None:
            return None
        mode = None
        if len(args) > 1:
            mode = _literal(args[1])
        elif "mode" in kwargs:
            mode = _literal(kwargs["mode"])
        if mode is None:
            return None
        if not any(ch in mode for ch in "wax+"):
            return None
        return (path, call.lineno)

    if isinstance(call.func, ast.Attribute) and call.func.attr in WRITE_METHODS:
        recv = _eval_path(call.func.value, consts)
        if recv is None:
            return None
        return (recv, call.lineno)

    if func in OS_WRITE_FUNCS and args:
        path = _eval_path(args[0], consts)
        return (path, call.lineno) if path is not None else None

    if func in ("os.rename", "os.replace") and len(args) >= 2:
        dst = _eval_path(args[1], consts)
        return (dst, call.lineno) if dst is not None else None

    if func in SHUTIL_COPY_FUNCS and len(args) >= 2:
        dst = _eval_path(args[1], consts)
        return (dst, call.lineno) if dst is not None else None

    if func in SHUTIL_DESTRUCTIVE_FUNCS and args:
        path = _eval_path(args[0], consts)
        return (path, call.lineno) if path is not None else None

    if func.endswith("sqlite3.connect") or func == "sqlite3.connect":
        if args:
            path = _eval_path(args[0], consts)
            if path is None:
                return None
            if "mode=ro" in path:
                return None
            return (path, call.lineno)

    return None


def _parse(path):
    try:
        source = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, "не читается: %s" % e
    try:
        return ast.parse(source, filename=str(path)), ""
    except SyntaxError as e:
        return None, "не разбирается: %s" % e


def scan_python(path) -> list:
    """Смысловая проверка: запись в защищённый путь (по собранному выражению)."""
    tree, err = _parse(path)
    if tree is None:
        return [{"file": str(path), "line": 0, "kind": "code",
                 "path": "", "detail": err}]
    consts = _module_constants(tree)
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _write_target(node, consts)
        if not target:
            continue
        path_value, lineno = target
        why = reason(path_value)
        if why:
            findings.append({
                "file": str(path), "line": lineno, "kind": "code",
                "path": path_value, "detail": why,
            })
    return findings


def scan_guard(path) -> list:
    """Проверка совместимости с гардом: скрипт, который рантайм не пропустит.

    Гард блокирует вызов, если в тексте файла есть полный защищённый путь и
    признак файловой записи. Оба условия текстовые, без разбора модуля:
    докстринги и комментарии не exempt.

    Если признака записи нет — файл не заблокирован, но он в одном вызывании
    от блокировки (kind=guard_warn).
    """
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    has_write = bool(WRITE_HINT_RE.search(text))
    findings = []
    seen = set()
    for token, lineno in _path_candidates(text):
        why = reason(token)
        if not why:
            continue
        key = (token, lineno)
        if key in seen:
            continue
        seen.add(key)
        findings.append({
            "file": str(path), "line": lineno,
            "kind": "guard" if has_write else "guard_warn",
            "path": token,
            "detail": ("гард рантайма заблокирует вызов скрипта (%s)" % why) if has_write
                      else ("закрытый путь рядом с местом записи — блокирует гард, "
                            "как только появится файловая запись (%s)" % why),
        })
    return findings


def scan_text(path) -> list:
    """Проза/команды, предписывающие запись в защищённый путь."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    findings = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not TEXT_WRITE_VERBS.search(line):
            continue
        if TEXT_NEGATIONS.search(line):
            continue
        for candidate, _ in _path_candidates(line):
            why = reason(candidate)
            if why:
                findings.append({
                    "file": str(path), "line": lineno, "kind": "text",
                    "path": candidate, "detail": why,
                })
                break
    return findings


if __name__ == "__main__":  # ручной прогон: python runtime_policy.py <файл>...
    import json
    import sys

    targets = sys.argv[1:]
    if not targets:
        print("usage: runtime_policy.py <file|dir> [...]")
        print("корень состояния рантайма: %s" % ", ".join(str(r) for r in runtime_roots()))
        sys.exit(0)
    files = []
    for t in targets:
        p = Path(t)
        if p.is_dir():
            for sub in ("*.py", "*.md", "*.json"):
                files.extend(sorted(p.rglob(sub)))
        else:
            files.append(p)
    out = []
    for p in files:
        if p.suffix.lower() == ".py":
            out.extend(scan_python(p))
            out.extend(scan_guard(p))
        elif p.suffix.lower() in (".md", ".json", ".yaml", ".yml", ".txt"):
            out.extend(scan_text(p))
    print(json.dumps(out, ensure_ascii=False, indent=2))
    sys.exit(1 if out else 0)
