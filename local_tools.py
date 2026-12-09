"""Встроенные MCP-инструменты DarkChat (работают без Node и без пакета mcp):
запуск установленных программ и открытие ссылок в браузере по умолчанию.

Безопасность: запускаются ТОЛЬКО программы из меню «Пуск» (ярлыки .lnk) и из
списка "apps" в config.json. Произвольные команды и пути модель запускать не может."""
import os
import webbrowser
from pathlib import Path

_SKIP = ("uninstall", "удал", "readme", "help", "справк")


def _scan():
    apps = {}
    for env in ("ProgramData", "APPDATA"):
        root = os.environ.get(env)
        if not root:
            continue
        base = Path(root) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if not base.exists():
            continue
        for lnk in base.rglob("*.lnk"):
            name = lnk.stem.lower()
            if any(w in name for w in _SKIP):
                continue
            apps.setdefault(name, str(lnk))
    return apps


class Builtin:
    def __init__(self, cfg):
        self.custom = {str(k).lower(): v for k, v in (cfg.get("apps") or {}).items()}
        self._apps = None
        self.tools = [
            {"name": "list_apps", "readonly": True,
             "description": "Список установленных программ, которые можно запустить. "
                            "query - часть названия (необязательно).",
             "schema": {"type": "object",
                        "properties": {"query": {"type": "string"}}}},
            {"name": "launch_app", "readonly": False,
             "description": "Запустить установленную программу по названию (см. list_apps).",
             "schema": {"type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"]}},
            {"name": "open_url", "readonly": False,
             "description": "Открыть http/https ссылку в браузере пользователя по умолчанию "
                            "(там его аккаунты, в отличие от автоматизированного браузера).",
             "schema": {"type": "object",
                        "properties": {"url": {"type": "string"}},
                        "required": ["url"]}},
        ]

    def apps(self):
        if self._apps is None:
            self._apps = _scan()
            self._apps.update(self.custom)
        return self._apps

    def call(self, name, args):
        try:
            if name == "list_apps":
                return self._list(str(args.get("query", "")))
            if name == "launch_app":
                return self._launch(str(args.get("name", "")))
            if name == "open_url":
                return self._open(str(args.get("url", "")))
            return f"Неизвестный инструмент: {name}"
        except Exception as ex:
            return f"Ошибка: {ex}"

    def _list(self, query):
        apps = self.apps()
        if not apps:
            return "Список пуст: работает только в Windows, либо нет ярлыков в меню «Пуск»."
        q = query.strip().lower()
        names = sorted(n for n in apps if q in n)[:80]
        return "\n".join(names) if names else "Ничего не найдено."

    def _launch(self, name):
        key = name.strip().lower()
        apps = self.apps()
        if key in apps:
            target = key
        else:
            cands = [n for n in apps if key and key in n]
            if not cands:
                return f"Программа «{name}» не найдена. Вызови list_apps."
            if len(cands) > 1:
                return "Подходит несколько: " + ", ".join(sorted(cands)[:15]) + ". Уточни название."
            target = cands[0]
        if not hasattr(os, "startfile"):
            return "Запуск программ работает только в Windows."
        os.startfile(apps[target])
        return f"Запущено: {target}"

    def _open(self, url):
        if not url.lower().startswith(("http://", "https://")):
            return "Разрешены только http/https ссылки."
        webbrowser.open(url)
        return f"Открыто в браузере по умолчанию: {url}"


def make(cfg):
    return Builtin(cfg)
