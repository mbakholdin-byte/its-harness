"""SessionStart-hook пакета its-harness (MiniMax Code plugin V1).

Печатает одно JSON-сообщение systemMessage в stdout (уведомление в TUI,
в контекст модели не попадает) и завершается кодом 0.

Сообщение несёт два факта:
  * активный домен — по РЕЕСТРУ (memory/active-domain.json), а не по манифесту:
    реестр переживает апдейт плагина, поэтому активный домен известен без
    повторного enable;
  * состояние памяти: bootstrap -> INDEX -> topics/journal.
"""
import json
import os
import sys

import compact_preflight

plugin_root = os.environ.get("PLUGIN_ROOT", "")
memory_index = os.path.join(plugin_root, "memory", "INDEX.md")
registry_path = os.path.join(plugin_root, "memory", "active-domain.json")


def read_active_domain(path):
    """(домен, [скилы]) по реестру активации; (None, []) если домена нет."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None, []
    if not isinstance(data, dict):
        return None, []
    domain = data.get("domain")
    if not isinstance(domain, str) or not domain:
        return None, []
    skills = data.get("skills")
    if not isinstance(skills, list):
        skills = []
    return domain, [s for s in skills if isinstance(s, str)]


domain, skills = read_active_domain(registry_path)

parts = []
if domain:
    if skills:
        parts.append("активный домен '%s' (скилы: %s)" % (domain, ", ".join(skills)))
    else:
        parts.append("активный домен '%s'" % domain)

if os.path.exists(memory_index):
    parts.append("память: agent.md -> INDEX -> topics -> journal")
else:
    parts.append("память не инициализирована — запустите bootstrap-опросник для настройки memory/")

try:
    payload = json.load(sys.stdin)
except (ValueError, TypeError):
    payload = {}
warning = compact_preflight.warning(payload)
if warning:
    parts.append(warning)

msg = "ITS Harness: " + "; ".join(parts) + "."

sys.stdout.write(json.dumps({"systemMessage": msg}, ensure_ascii=True) + "\n")
sys.exit(0)
