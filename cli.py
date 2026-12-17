#!/usr/bin/env python3
"""DarkChat CLI: тот же чат с OpenAI-совместимыми API, но в терминале (VS Code).

Запуск:  python cli.py
Ctrl+C во время ответа - остановить ответ. Ctrl+C / Ctrl+D на пустой строке - выход.
Конфиг, диалоги и учёт токенов общие с десктопной версией (%APPDATA%\\DarkChat).
"""
import getpass
import json
import os
import posixpath
import shlex
import sys
import time
from pathlib import Path

import requests

import core
import mcp_client
import ssh_tools
import tokens

try:
    import readline  # noqa: F401  (стрелки и история ввода на Linux/macOS)
except ImportError:
    pass

HELP = """Команды:
  /new               новый диалог
  /history           список сохранённых диалогов
  /load N            открыть диалог N из списка
  /del N             удалить диалог N
  /models            получить список моделей с сервера
  /model [имя|N]     показать / сменить модель (/model !id - добавить своё id)
  /system [текст]    системный промпт (без текста - сбросить)
  /stream on|off     потоковый вывод
  /ctx N             сколько последних сообщений слать в API
  /steps N           максимум раундов MCP-инструментов за запрос (0 = без лимита)
  /think [уровень]   уровень раздумий для текущей модели
  /key КЛЮЧ          сохранить API-ключ (для активного провайдера)
  /provider          список; /provider имя - переключить;
                     /provider add пресет [ключ]; /provider add имя адрес [ключ];
                     /provider del имя
  /tools on|off      MCP-инструменты (файлы, браузер, SSH)
  /mcp               подключённые серверы и инструменты
  /approve ask|smart|auto   когда спрашивать разрешение на вызов инструмента
  /ssh               SSH-серверы и просмотр/работа с файлами (/ssh help)
  /retry             ответить заново на последнее сообщение
  /edit [текст]      исправить последнее сообщение и отправить заново
  /usage             расход токенов; /usage limit 200k|off; /usage reset
  /vault             как хранятся ключи
  /clear             очистить экран (диалог остаётся)
  /help              эта справка
  /exit              выход (также Ctrl+D)

Ctrl+C во время ответа останавливает его.
"""

SSH_HELP = """Команды SSH:
  /ssh                          список сохранённых серверов
  /ssh add имя [user@host[:port]] [-i ключ] [-d папка] [--password] [--ro]
                                добавить сервер (без адреса — пошаговый ввод)
  /ssh import [имя|all]         импортировать хосты из ~/.ssh/config
  /ssh имя  |  /ssh use имя     переключить активный сервер
  /ssh del имя                  удалить профиль
  /ssh ro имя on|off            режим только чтения для сервера
  /ssh test [имя]               проверить подключение
  /ssh disconnect [имя|all]     закрыть SSH-соединение(я)

Файлы и команды на сервере (путь можно писать как имя_сервера:путь):
  /ssh pwd                      текущий сервер и рабочий каталог
  /ssh cd <путь>                сменить рабочий каталог на сервере
  /ssh ls [-a] [путь]           список файлов и папок
  /ssh tree [-a] [путь] [глуб]  дерево каталогов
  /ssh cat <путь> [от-до]       просмотр файла (например /ssh cat app.py 1-80)
  /ssh head <путь> [строк]      первые N строк файла (по умолчанию 40)
  /ssh tail <путь> [строк]      последние N строк файла (по умолчанию 40)
  /ssh info <путь>              информация о файле/папке (права, размер, дата)
  /ssh find <шаблон> [путь]     поиск файлов по маске (например *.log)
  /ssh grep [-i] <текст> [путь] поиск текста внутри файлов
  /ssh mkdir <путь>             создать каталог на сервере
  /ssh mv <откуда> <куда>       переместить или переименовать на сервере
  /ssh rm [-r] <путь>           удалить файл или каталог (с подтверждением)
  /ssh get <сервер> [локально]  скачать файл с сервера
  /ssh put <локально> [сервер]  загрузить локальный файл на сервер
  /ssh exec [-h имя] <команда>  выполнить команду на сервере
  /ssh ask <путь> [вопрос]      прочитать файл/папку с сервера и отправить в чат ИИ

Чтобы ИИ сам просматривал и правил файлы по SSH, включи: /tools on
"""

_EXT_LANG = {
    ".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "tsx",
    ".jsx": "jsx", ".json": "json", ".yml": "yaml", ".yaml": "yaml",
    ".toml": "toml", ".ini": "ini", ".cfg": "ini", ".conf": "conf",
    ".sh": "bash", ".bash": "bash", ".zsh": "zsh", ".ps1": "powershell",
    ".sql": "sql", ".html": "html", ".css": "css", ".xml": "xml",
    ".md": "markdown", ".rs": "rust", ".go": "go", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp", ".java": "java", ".rb": "ruby",
    ".php": "php", ".dockerfile": "dockerfile", ".env": "dotenv",
}

# ---------- вывод ----------
if os.name == "nt":
    os.system("")  # включает ANSI-цвета в консоли Windows
USE_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
STYLES = {"dim": "90", "err": "91", "accent": "96", "user": "92", "code": "93", "fence": "90"}


def out(text="", tag=None, end="\n"):
    if tag and USE_COLOR and tag in STYLES:
        text = f"\033[{STYLES[tag]}m{text}\033[0m"
    print(text, end=end, flush=True)


class Renderer:
    """Выводит ответ построчно, подсвечивая блоки кода ```...```"""

    def __init__(self):
        self.buf = ""
        self.in_code = False

    def feed(self, text):
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self._line(line)

    def finish(self):
        if self.buf:
            self._line(self.buf)
            self.buf = ""
        self.in_code = False

    def _line(self, line):
        if line.strip().startswith("```"):
            self.in_code = not self.in_code
            out(line, "fence")
        else:
            out(line, "code" if self.in_code else None)


class Stopped(Exception):
    pass


class CLI:
    def __init__(self):
        self.cfg = core.load_cfg()
        self.chat = core.new_chat(self.cfg["model"])
        self.known_models = list(dict.fromkeys(
            self.cfg["models"] + self.cfg.get("extra_models", [])))
        self.model_names = {}
        self.models_loaded = False
        self.no_think = set()
        self.no_stream_opts = set()
        self.list_cache = []
        self.ssh = ssh_tools.SshManager(
            self.cfg,
            save_cfg=core.save_cfg,
            known_hosts_path=core.DATA_DIR / "ssh_known_hosts",
            confirm_host_key=self.confirm_host_key,
            prompt_password=self.prompt_ssh_password,
        )
        self.mcp = mcp_client.McpManager(
            builtins={"ssh": lambda scfg: ssh_tools.Builtin(self.ssh, scfg)}
        )
        self.tokens = tokens.TokenLog(core.USAGE_PATH)

    # ---------- служебное ----------
    def header(self):
        lim = self.daily_limit()
        used = tokens.short(self.tokens.today_total())
        lim_s = f" | токены сегодня: {used}" + (f"/{tokens.short(lim)}" if lim else "")
        tools = " | tools" if self.cfg["tools"] else ""
        ssh_s = f" | ssh:{self.ssh.active_name()}" if self.ssh.active_name() else ""
        out(f"[{self.cfg['provider']} | {self.cfg['model'] or 'модель не выбрана'}{tools}{ssh_s}{lim_s}]", "dim")

    def welcome(self):
        out("DarkChat CLI. /help - команды, Ctrl+C - остановить ответ, /exit - выход.", "accent")
        for w in core.LOAD_WARN:
            out(w, "err")
        if not core.key_ok(self.cfg):
            out("Ключа нет. Введи: /key твой_ключ", "err")
        else:
            self.fetch_models(silent=True)
        self.header()
        out()

    def daily_limit(self):
        try:
            return max(0, int(self.cfg.get("daily_limit") or 0))
        except (TypeError, ValueError):
            return 0

    def over_limit(self):
        lim = self.daily_limit()
        return lim > 0 and self.tokens.today_total() >= lim

    def check_ready(self):
        refusal = ""
        if not core.key_ok(self.cfg):
            refusal = "Сначала задай ключ: /key твой_ключ"
        elif not self.cfg["model"]:
            refusal = "Сначала выбери модель: /model номер"
        elif self.over_limit():
            refusal = (f"Дневной лимит токенов исчерпан ({tokens.short(self.tokens.today_total())} "
                       f"из {tokens.short(self.daily_limit())}). "
                       "Изменить: /usage limit N или /usage limit off")
        if refusal:
            out(refusal + "\n", "err")
            return False
        return True

    def name_suffix(self, m):
        n = self.model_names.get(m)
        return f"  ({n})" if n and n != m else ""

    # ---------- модели ----------
    def fetch_models(self, silent=False):
        try:
            r = requests.get(self.cfg["api_base"].rstrip("/") + "/models",
                             headers={"Authorization": f"Bearer {self.cfg['api_key'] or 'none'}"},
                             timeout=20)
            r.raise_for_status()
            ids, names = [], {}
            for m in r.json().get("data", []):
                if isinstance(m, dict) and m.get("id"):
                    ids.append(m["id"])
                    nm = m.get("name") or m.get("display_name")
                    if nm:
                        names[m["id"]] = nm
            ids = sorted(dict.fromkeys(ids))
        except Exception as ex:
            if not silent:
                out(f"Не удалось получить список: {ex}\n", "err")
            return
        if ids:
            self.known_models = ids + [m for m in self.cfg.get("extra_models", []) if m not in ids]
            self.cfg["models"] = ids
            self.model_names = names
            self.models_loaded = True
            fixed = core.resolve_model(self.cfg["model"], self.known_models, names)
            if fixed and fixed != self.cfg["model"]:
                self.cfg["model"] = fixed
                self.chat["model"] = fixed
                out(f"Модель заменена на id сервера: {fixed}", "dim")
            elif not fixed:
                out("Выбери модель: /model номер" if not self.cfg["model"] else
                    f"Модели «{self.cfg['model']}» нет на сервере. Выбери: /model", "err")
            core.save_cfg(self.cfg)
        if not silent:
            self.print_models()

    def print_models(self):
        for i, m in enumerate(self.known_models, 1):
            mark = "*" if m == self.cfg["model"] else " "
            out(f" {mark}{i:>2}. {m}{self.name_suffix(m)}", "dim")
        out("Сменить: /model номер\n", "dim")

    # ---------- запрос к API ----------
    def api_messages(self):
        window = self.chat["messages"][-self.cfg["max_context"]:]
        keep, seen = set(), 0
        for i in range(len(window) - 1, -1, -1):
            if window[i].get("images"):
                if seen < core.MAX_IMAGE_MSGS:
                    keep.add(i)
                seen += 1
        msgs = [core.msg_to_api(m, i in keep) for i, m in enumerate(window)]
        if self.cfg["system"]:
            msgs = [{"role": "system", "content": self.cfg["system"]}] + msgs
        return msgs

    def http_error(self, r):
        hint = ""
        if r.status_code in (400, 404, 422) and "model" in r.text.lower():
            hint = "\nПохоже, неверный id модели. Выполни /models и выбери: /model номер"
        return f"HTTP {r.status_code}: {r.text[:300]}{hint}"

    def _post(self, msgs, stream, tools=None):
        model = self.cfg["model"]
        extra = {} if model in self.no_think else \
            core.think_params(model, self.cfg["think"].get(model))
        base = self.cfg["api_base"].rstrip("/")
        url = base + "/chat/completions"
        headers = {"Authorization": f"Bearer {self.cfg['api_key'] or 'none'}",
                   "Content-Type": "application/json"}

        def send(ex, with_usage):
            body = {"model": model, "messages": msgs, "stream": stream}
            if stream and with_usage:
                body["stream_options"] = {"include_usage": True}
            if tools:
                body["tools"] = tools
            body.update(ex)
            return requests.post(url, headers=headers, json=body,
                                 stream=stream, timeout=(15, 300))

        use_so = stream and base not in self.no_stream_opts
        r = send(extra, use_so)
        if r.status_code not in (400, 422):
            return r
        tries = []
        if use_so:
            tries.append(("so", extra))
        if extra:
            tries.append(("think", {}))
        for kind, ex in tries:
            r2 = send(ex, False)
            if r2.status_code == 200:
                r.close()
                if kind == "so":
                    self.no_stream_opts.add(base)
                else:
                    self.no_think.add(model)
                    out("Эта модель не приняла параметры раздумий, отправляю без них. "
                        "(/think уровень - попробовать снова)", "dim")
                return r2
            r2.close()
        return r

    def record_usage(self, ctx, usage, msgs, reply):
        p = c = 0
        est = False
        if isinstance(usage, dict):
            try:
                p = int(usage.get("prompt_tokens") or 0)
                c = int(usage.get("completion_tokens") or 0)
                if not (p or c):
                    p = int(usage.get("total_tokens") or 0)
            except (TypeError, ValueError):
                p = c = 0
        if not (p or c):
            p, c, est = tokens.estimate(msgs), tokens.estimate([{"content": reply}]), True
        self.tokens.add(ctx["provider"], ctx["model"], ctx["chat_id"], ctx["title"], p, c, est)

    def confirm(self, name, args):
        mode = self.cfg["approve"]
        if mode == "auto" or (mode == "smart" and self.mcp.readonly.get(name)):
            return True
        out(json.dumps(args, ensure_ascii=False, indent=1)[:1200], "dim")
        extra = ""
        if name.startswith("ssh__"):
            h = (args or {}).get("host") or self.ssh.active_name()
            if h:
                extra = f" [сервер: {h}]"
        try:
            ans = input(f"Разрешить вызов {name}{extra}? [y/N] ").strip().lower()
        except EOFError:
            return False
        return ans in ("y", "yes", "д", "да")

    def confirm_host_key(self, hostname, key_type, fingerprint):
        out(f"Неизвестный SSH-хост: {hostname}", "accent")
        out(f"  Ключ: {key_type}  {fingerprint}", "dim")
        try:
            ans = input("Принять и сохранить ключ хоста? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return ans in ("y", "yes", "д", "да")

    def prompt_ssh_password(self, alias, target):
        try:
            return getpass.getpass(f"Пароль SSH для {alias} ({target}): ")
        except (EOFError, KeyboardInterrupt):
            return ""

    def reply_plain(self, msgs, ctx):
        """Один запрос без инструментов (stream или нет). Возвращает текст ответа."""
        stream = self.cfg["stream"]
        text, usage, r = "", None, None
        rend = Renderer()
        try:
            r = self._post(msgs, stream)
            if r.status_code != 200:
                raise RuntimeError(self.http_error(r))
            if stream:
                r.encoding = "utf-8"
                for line in r.iter_lines(decode_unicode=True):
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get("usage"):
                        usage = obj["usage"]
                    try:
                        delta = obj["choices"][0].get("delta", {})
                    except Exception:
                        continue
                    if delta.get("content"):
                        text += delta["content"]
                        rend.feed(delta["content"])
            else:
                j = r.json()
                text = j["choices"][0]["message"].get("content") or ""
                usage = j.get("usage")
                rend.feed(text)
        except KeyboardInterrupt:
            rend.finish()
            if r is not None:
                r.close()
            self.record_usage(ctx, usage, msgs, text) if text else None
            raise Stopped(text)
        rend.finish()
        self.record_usage(ctx, usage, msgs, text)
        return text

    def reply_tools(self, msgs, ctx):
        """Цикл с вызовом MCP-инструментов (без потока, как в десктопной версии)."""
        if not self.mcp.ready:
            out("Подключаю MCP-серверы...", "dim")
            self.mcp.start(self.cfg["mcp_servers"])
        tools = self.mcp.tools or None
        if not tools:
            out("MCP-инструменты недоступны (см. /mcp), отвечаю без них.", "dim")
        msgs = list(msgs)
        shown, step = "", 0
        while self.cfg["max_steps"] == 0 or step < self.cfg["max_steps"]:
            if self.over_limit():
                out("\n[дневной лимит токенов исчерпан, /usage]", "err")
                return shown
            step += 1
            r = self._post(msgs, False, tools)
            if r.status_code != 200:
                raise RuntimeError(self.http_error(r))
            j = r.json()
            msg = j["choices"][0]["message"]
            text = msg.get("content") or ""
            calls = msg.get("tool_calls") or []
            self.record_usage(ctx, j.get("usage"), msgs, text)
            if text:
                rend = Renderer()
                rend.feed(text + "\n")
                rend.finish()
                shown += text + ("\n" if calls else "")
            if not calls:
                return shown
            msgs.append({"role": "assistant", "content": text, "tool_calls": calls})
            for c in calls:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"].get("arguments") or "{}")
                except Exception:
                    args = {}
                out(f"[tool] {name} {json.dumps(args, ensure_ascii=False)[:200]}", "accent")
                if not self.confirm(name, args):
                    result = "Пользователь отклонил этот вызов."
                else:
                    try:
                        result = self.mcp.call(name, args)
                    except Exception as ex:
                        result = f"Ошибка вызова: {ex}"
                msgs.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            imgs = self.mcp.pop_images()
            if imgs:
                parts = [{"type": "text", "text": "Изображение из результата инструмента."}]
                parts += [{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                          for mime, b64 in imgs[:core.MAX_IMAGE_MSGS]]
                msgs.append({"role": "user", "content": parts})
        out("\n[достигнут лимит шагов, /steps]", "dim")
        return shown

    def ask(self, text, images=None):
        if not self.check_ready():
            return
        msg = {"role": "user", "content": text}
        if images:
            msg["images"] = list(images)
        self.chat["messages"].append(msg)
        if self.chat["title"] == "Новый диалог":
            self.chat["title"] = text[:40]
        ctx = {"chat_id": self.chat["id"], "title": self.chat["title"],
               "provider": self.cfg["provider"], "model": self.cfg["model"]}
        out()
        try:
            msgs = self.api_messages()
            reply = (self.reply_tools if self.cfg["tools"] else self.reply_plain)(msgs, ctx)
        except Stopped as st:
            partial = st.args[0] if st.args else ""
            out("\n[остановлено]\n", "dim")
            if partial:
                self.chat["messages"].append({"role": "assistant", "content": partial})
                core.save_chat(self.chat)
            else:
                self.chat["messages"].pop()  # неотвеченный вопрос убираем, можно ввести заново
            return
        except KeyboardInterrupt:
            out("\n[остановлено]\n", "dim")
            self.chat["messages"].pop()
            return
        except Exception as ex:
            out(f"[ошибка] {ex}\n", "err")
            if self.chat["messages"] and self.chat["messages"][-1]["role"] == "user":
                self.chat["messages"].pop()
            return
        self.chat["messages"].append({"role": "assistant", "content": reply})
        core.save_chat(self.chat)
        out()
        self.header()
        out()

    def retry(self, new_text=None):
        msgs = self.chat["messages"]
        idx = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i]["role"] == "user"), None)
        if idx is None:
            out("Нечего повторять: в диалоге нет сообщений.\n", "err")
            return
        if not self.check_ready():
            return
        last = msgs[idx]
        text = new_text or last["content"]
        images = last.get("images")
        del msgs[idx:]
        if idx == 0:
            self.chat["title"] = "Новый диалог"
        self.ask(text, images)

    def replay_chat(self):
        os.system("cls" if os.name == "nt" else "clear")
        for m in self.chat["messages"]:
            if m["role"] == "user":
                out(f"> {m['content']}\n", "user")
            else:
                rend = Renderer()
                rend.feed(m["content"] + "\n")
                rend.finish()
                out()

    # ---------- провайдеры ----------
    def provider_cmd(self, arg):
        provs = self.cfg["providers"]
        parts = arg.split()
        if not parts:
            out("Подключённые:", "dim")
            for n, pr in provs.items():
                mark = "*" if n == self.cfg["provider"] else " "
                if pr.get("api_key"):
                    key = "ключ есть"
                elif core.is_local(pr.get("api_base", "")):
                    key = "ключ не нужен"
                else:
                    key = "нет ключа"
                out(f" {mark} {n:<12} {pr.get('api_base', '')}  ({key})", "dim")
            free = [n for n in core.PRESETS if n not in provs]
            if free:
                out("Пресеты: " + ", ".join(free), "dim")
            out("Сменить: /provider имя | добавить: /provider add пресет [ключ] | удалить: /provider del имя\n", "dim")
            return
        sub = parts[0].lower()
        if sub == "add":
            args = parts[1:]
            first = args[0].lower() if args else ""
            if first in core.PRESETS:
                self.add_provider(first, core.PRESETS[first][0], args[1] if len(args) > 1 else "")
            elif len(args) >= 2 and args[1].lower().startswith(("http://", "https://")):
                self.add_provider(args[0], args[1], args[2] if len(args) > 2 else "")
            else:
                out("Формат: /provider add пресет [ключ]  или  /provider add имя адрес [ключ]\n"
                    "Пресеты: " + ", ".join(core.PRESETS) + "\n", "err")
        elif sub == "del" and len(parts) >= 2:
            name = parts[1]
            if name not in provs or name == self.cfg["provider"]:
                out("Удалить можно только существующий неактивный профиль.\n", "err")
                return
            del provs[name]
            core.save_cfg(self.cfg)
            out(f"Профиль {name} удалён.\n", "dim")
        else:
            name = next((n for n in provs if n.lower() == arg.strip().lower()), None)
            if name:
                self.switch_provider(name)
            else:
                out("Нет такого профиля. Список: /provider\n", "err")

    def add_provider(self, name, base, key=""):
        provs = self.cfg["providers"]
        base = base.strip().rstrip("/")
        if name in provs:
            out(f"Провайдер «{name}» уже есть. Переключись: /provider {name}\n", "err")
            return
        if not base.lower().startswith(("http://", "https://")):
            out("Адрес должен начинаться с http:// или https://\n", "err")
            return
        provs[name] = {"api_base": base, "api_key": key, "model": "",
                       "models": [], "extra_models": []}
        core.save_cfg(self.cfg)
        out(f"Добавлен {name} ({base}).", "dim")
        self.switch_provider(name)

    def switch_provider(self, name):
        core.save_chat(self.chat)
        core.save_cfg(self.cfg)
        pr = self.cfg["providers"][name]
        self.cfg["provider"] = name
        self.cfg["api_base"] = pr.get("api_base") or ""
        self.cfg["api_key"] = pr.get("api_key") or ""
        self.cfg["model"] = pr.get("model") or ""
        self.cfg["models"] = list(pr.get("models") or [])
        self.cfg["extra_models"] = list(pr.get("extra_models") or [])
        core.save_cfg(self.cfg)
        self.known_models = list(dict.fromkeys(self.cfg["models"] + self.cfg["extra_models"]))
        self.model_names = {}
        self.models_loaded = False
        self.chat = core.new_chat(self.cfg["model"])
        out(f"Провайдер: {name} ({self.cfg['api_base']})", "dim")
        if core.key_ok(self.cfg):
            out("Загружаю модели...", "dim")
            self.fetch_models(silent=False)
        else:
            out("Ключа нет. Введи: /key твой_ключ\n", "err")

    # ---------- SSH ----------
    def _split_args(self, text):
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()

    def _split_host_path(self, spec):
        return ssh_tools.parse_host_path(spec, self.ssh.hosts())

    def _ssh_add_interactive(self, name=""):
        try:
            if not name:
                name = input("Имя профиля (например prod): ").strip()
            if not name:
                out("Отменено.\n", "dim")
                return
            target = input("Адрес (host или user@host[:port]): ").strip()
            if not target:
                out("Отменено.\n", "dim")
                return
            user, host, port = ssh_tools.parse_target(target)
            scfg = ssh_tools.lookup_ssh_config(host)
            def_port = port or (int(scfg["port"]) if str(scfg.get("port", "")).isdigit() else 22)
            def_user = user or scfg.get("user") or getpass.getuser() or "root"
            def_key = scfg["identityfile"][0] if scfg.get("identityfile") else ""

            p_in = input(f"Порт [{def_port}]: ").strip()
            if p_in:
                if not p_in.isdigit():
                    out("Порт должен быть числом.\n", "err")
                    return
                port = int(p_in)
            else:
                port = def_port
            u_in = input(f"Пользователь [{def_user}]: ").strip()
            user = u_in or def_user
            k_prompt = f"Путь к ключу [{def_key or 'авто/пароль'}]: "
            k_in = input(k_prompt).strip()
            key = k_in or def_key
            passphrase = ""
            if key:
                ask_pp = input("У ключа есть пароль (passphrase)? [y/N] ").strip().lower()
                if ask_pp in ("y", "yes", "д", "да"):
                    passphrase = getpass.getpass("Passphrase ключа: ")
            password = ""
            ask_pw = input("Сохранить SSH-пароль в конфиге? [y/N] ").strip().lower()
            if ask_pw in ("y", "yes", "д", "да"):
                password = getpass.getpass("Пароль SSH: ")
            root = input("Рабочий каталог на сервере [~]: ").strip()
            ro_in = input("Режим только чтения (запретить запись и exec)? [y/N] ").strip().lower()
            readonly = ro_in in ("y", "yes", "д", "да")
        except (EOFError, KeyboardInterrupt):
            out("\nОтменено.\n", "dim")
            return
        self.ssh.add_host(
            name=name, host=host, port=port, user=user, key=key,
            password=password, passphrase=passphrase, root=root, readonly=readonly,
        )
        out(f"SSH-профиль «{name}» сохранён ({user}@{host}:{port}). Проверь: /ssh test {name}\n", "dim")

    def _ssh_add(self, tokens_list):
        if len(tokens_list) <= 1:
            self._ssh_add_interactive(tokens_list[0] if tokens_list else "")
            return
        name = tokens_list[0]
        target = tokens_list[1]
        user, host, port = ssh_tools.parse_target(target)
        scfg = ssh_tools.lookup_ssh_config(host)
        key = scfg["identityfile"][0] if scfg.get("identityfile") else ""
        root = ""
        readonly = False
        ask_pw = False
        ask_pp = False
        i = 2
        while i < len(tokens_list):
            tok = tokens_list[i]
            if tok in ("-p", "--port") and i + 1 < len(tokens_list):
                if not tokens_list[i + 1].isdigit():
                    raise ssh_tools.SshError("Порт должен быть числом.")
                port = int(tokens_list[i + 1])
                i += 2
            elif tok in ("-u", "--user") and i + 1 < len(tokens_list):
                user = tokens_list[i + 1]
                i += 2
            elif tok in ("-i", "--key") and i + 1 < len(tokens_list):
                key = tokens_list[i + 1]
                i += 2
            elif tok in ("-d", "--dir", "--root") and i + 1 < len(tokens_list):
                root = tokens_list[i + 1]
                i += 2
            elif tok in ("--ro", "--readonly"):
                readonly = True
                i += 1
            elif tok in ("--password", "--pw"):
                ask_pw = True
                i += 1
            elif tok in ("--passphrase", "--pp"):
                ask_pp = True
                i += 1
            else:
                raise ssh_tools.SshError(f"Неизвестный параметр: {tok}. Справка: /ssh help")
        if port is None:
            port = int(scfg["port"]) if str(scfg.get("port", "")).isdigit() else 22
        if not user:
            user = scfg.get("user") or ""
        password = ""
        passphrase = ""
        try:
            if ask_pw:
                password = getpass.getpass(f"Пароль SSH для {name}: ")
            if ask_pp:
                passphrase = getpass.getpass(f"Passphrase ключа для {name}: ")
        except (EOFError, KeyboardInterrupt):
            out("\nОтменено.\n", "dim")
            return
        self.ssh.add_host(
            name=name, host=host, port=port, user=user, key=key,
            password=password, passphrase=passphrase, root=root, readonly=readonly,
        )
        u_s = f"{user}@" if user else ""
        out(f"SSH-профиль «{name}» сохранён ({u_s}{host}:{port}). Проверь: /ssh test {name}\n", "dim")

    def _ssh_import(self, arg_tokens):
        found = ssh_tools.list_ssh_config_hosts()
        if not found:
            out("В ~/.ssh/config не найдено подходящих хостов.\n", "dim")
            return
        existing = self.ssh.hosts()
        if not arg_tokens:
            out("Хосты в ~/.ssh/config:", "dim")
            for n, info in found.items():
                mark = " (уже добавлен)" if n in existing else ""
                u_s = f"{info['user']}@" if info["user"] else ""
                out(f"  {n:<14} {u_s}{info['host']}:{info['port']}{mark}", "dim")
            out("Импортировать: /ssh import имя  или  /ssh import all\n", "dim")
            return
        target = arg_tokens[0]
        to_import = list(found) if target.lower() == "all" else [target]
        added = 0
        for alias in to_import:
            if alias not in found:
                out(f"Хост «{alias}» не найден в ~/.ssh/config.", "err")
                continue
            info = found[alias]
            self.ssh.add_host(
                name=alias, host=alias, port=info["port"],
                user=info["user"], key=info["key"],
            )
            added += 1
        if added:
            out(f"Импортировано хостов: {added}. Проверь: /ssh\n", "dim")

    def _ssh_ask(self, rest_text):
        spec, question = _split_first_arg(rest_text)
        if not spec:
            out("Использование: /ssh ask <путь> [вопрос]\n", "err")
            return
        host, path = self._split_host_path(spec)
        try:
            info = self.ssh.read_file_raw(path, host=host)
            content = "\n".join(info["lines"])
            max_ctx_chars = 60_000
            clipped = ""
            if len(content) > max_ctx_chars:
                content = content[:max_ctx_chars]
                clipped = "\n...[файл обрезан до 60 КБ для отправки в модель]"
            elif info["truncated_bytes"]:
                clipped = f"\n...[файл больше {ssh_tools.fmt_size(ssh_tools.MAX_READ_BYTES)}]"
            ext = posixpath.splitext(info["path"])[1].lower()
            lang = _EXT_LANG.get(ext, "")
            prompt_q = question or "Проанализируй этот файл и кратко объясни его содержимое."
            payload = (
                f"{prompt_q}\n\n"
                f"Файл с SSH-сервера `{info['host']}:{info['path']}` "
                f"({ssh_tools.fmt_size(info['size'])}, строк: {info['total_lines']}):\n"
                f"```{lang}\n{content}{clipped}\n```"
            )
        except ssh_tools.SshError as ex:
            if "это каталог" not in str(ex):
                raise
            listing = self.ssh.list_dir(path, host=host)
            prompt_q = question or "Проанализируй содержимое этого каталога."
            payload = f"{prompt_q}\n\nСписок файлов по SSH:\n```\n{listing}\n```"
        self.ask(payload)

    def ssh_cmd(self, arg):
        arg = arg.strip()
        if not arg:
            out(self.ssh.list_hosts_text(), "dim")
            out("Справка: /ssh help\n", "dim")
            return
        parts = self._split_args(arg)
        sub = parts[0].lower()
        rest = parts[1:]

        try:
            if sub in ("help", "?"):
                out(SSH_HELP, "dim")
            elif sub == "add":
                self._ssh_add(rest)
            elif sub == "import":
                self._ssh_import(rest)
            elif sub == "use":
                if not rest:
                    out("Использование: /ssh use имя\n", "err")
                else:
                    k = self.ssh.set_active(rest[0])
                    out(f"Активный SSH-сервер: {k}\n", "dim")
            elif sub in ("del", "remove"):
                if not rest:
                    out("Использование: /ssh del имя\n", "err")
                else:
                    k = self.ssh.del_host(rest[0])
                    out(f"SSH-профиль «{k}» удалён.\n", "dim")
            elif sub in ("ro", "readonly"):
                if len(rest) < 2:
                    out("Использование: /ssh ro имя on|off\n", "err")
                else:
                    val = rest[1].lower() in ("on", "1", "true", "да")
                    k = self.ssh.set_readonly(rest[0], val)
                    out(f"SSH «{k}» readonly: {'on' if val else 'off'}\n", "dim")
            elif sub == "test":
                out(self.ssh.test_connection(rest[0] if rest else None) + "\n", "dim")
            elif sub in ("disconnect", "close"):
                target = rest[0] if rest else "all"
                self.ssh.disconnect(target)
                out("SSH-соединение закрыто.\n", "dim")
            elif sub == "pwd":
                name, cwd = self.ssh.get_cwd(rest[0] if rest else None)
                out(f"[{name}] {cwd}\n", "dim")
            elif sub in ("cd", "dir"):
                if not rest:
                    out("Использование: /ssh cd <путь>\n", "err")
                else:
                    host, path = self._split_host_path(rest[0])
                    out(self.ssh.cd(path, host=host) + "\n", "dim")
            elif sub == "ls":
                show_hidden = False
                p_args = []
                for t in rest:
                    if t in ("-a", "--all", "-la", "-al"):
                        show_hidden = True
                    else:
                        p_args.append(t)
                host, path = self._split_host_path(p_args[0]) if p_args else (None, "")
                out(self.ssh.list_dir(path, host=host, show_hidden=show_hidden) + "\n")
            elif sub == "tree":
                show_hidden = False
                p_args = []
                for t in rest:
                    if t in ("-a", "--all"):
                        show_hidden = True
                    else:
                        p_args.append(t)
                depth = 2
                spec = ""
                if len(p_args) >= 2 and p_args[-1].isdigit():
                    depth = int(p_args[-1])
                    spec = p_args[0]
                elif len(p_args) == 1:
                    if p_args[0].isdigit():
                        depth = int(p_args[0])
                    else:
                        spec = p_args[0]
                host, path = self._split_host_path(spec) if spec else (None, "")
                out(self.ssh.tree(path, host=host, max_depth=depth, show_hidden=show_hidden) + "\n")
            elif sub in ("cat", "view", "read"):
                if not rest:
                    out("Использование: /ssh cat <путь> [от-до]\n", "err")
                else:
                    host, path = self._split_host_path(rest[0])
                    s_line, e_line = ssh_tools.parse_line_range(rest[1]) if len(rest) > 1 else (None, None)
                    out(self.ssh.read_file(path, host=host, start_line=s_line, end_line=e_line) + "\n")
            elif sub == "head":
                if not rest:
                    out("Использование: /ssh head <путь> [строк]\n", "err")
                else:
                    host, path = self._split_host_path(rest[0])
                    n = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else 40
                    out(self.ssh.read_file(path, host=host, start_line=1, end_line=n) + "\n")
            elif sub == "tail":
                if not rest:
                    out("Использование: /ssh tail <путь> [строк]\n", "err")
                else:
                    host, path = self._split_host_path(rest[0])
                    n = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else 40
                    out(self.ssh.read_file(path, host=host, tail_lines=n) + "\n")
            elif sub in ("info", "stat"):
                if not rest:
                    out("Использование: /ssh info <путь>\n", "err")
                else:
                    host, path = self._split_host_path(rest[0])
                    out(self.ssh.file_info(path, host=host) + "\n")
            elif sub == "find":
                if not rest:
                    out("Использование: /ssh find <шаблон> [путь]\n", "err")
                else:
                    pat = rest[0]
                    host, path = self._split_host_path(rest[1]) if len(rest) > 1 else (None, "")
                    out(self.ssh.find_files(pat, path=path, host=host) + "\n")
            elif sub == "grep":
                ignore_case = False
                g_args = []
                for t in rest:
                    if t in ("-i", "--ignore-case"):
                        ignore_case = True
                    else:
                        g_args.append(t)
                if not g_args:
                    out("Использование: /ssh grep [-i] <текст> [путь]\n", "err")
                else:
                    pat = g_args[0]
                    host, path = self._split_host_path(g_args[1]) if len(g_args) > 1 else (None, "")
                    out(self.ssh.grep(pat, path=path, host=host, ignore_case=ignore_case) + "\n")
            elif sub == "mkdir":
                if not rest:
                    out("Использование: /ssh mkdir <путь>\n", "err")
                else:
                    host, path = self._split_host_path(rest[0])
                    out(self.ssh.mkdir(path, host=host) + "\n", "dim")
            elif sub in ("mv", "move", "rename"):
                if len(rest) < 2:
                    out("Использование: /ssh mv <откуда> <куда>\n", "err")
                else:
                    host, src = self._split_host_path(rest[0])
                    host2, dst = self._split_host_path(rest[1])
                    out(self.ssh.move_path(src, dst, host=host or host2) + "\n", "dim")
            elif sub in ("rm", "delete"):
                recursive = False
                r_args = []
                for t in rest:
                    if t in ("-r", "-rf", "--recursive"):
                        recursive = True
                    else:
                        r_args.append(t)
                if not r_args:
                    out("Использование: /ssh rm [-r] <путь>\n", "err")
                else:
                    host, path = self._split_host_path(r_args[0])
                    hname, _ = self.ssh.resolve_host(host)
                    flag_s = " рекурсивно" if recursive else ""
                    try:
                        ans = input(f"Удалить{flag_s} [{hname}:{path}]? [y/N] ").strip().lower()
                    except (EOFError, KeyboardInterrupt):
                        ans = ""
                    if ans in ("y", "yes", "д", "да"):
                        out(self.ssh.delete_path(path, host=hname, recursive=recursive) + "\n", "dim")
                    else:
                        out("Отменено.\n", "dim")
            elif sub in ("get", "download"):
                if not rest:
                    out("Использование: /ssh get <путь_на_сервере> [локальный_путь]\n", "err")
                else:
                    host, rpath = self._split_host_path(rest[0])
                    lpath = rest[1] if len(rest) > 1 else ""
                    out(self.ssh.download_file(rpath, lpath, host=host) + "\n", "dim")
            elif sub in ("put", "upload"):
                if not rest:
                    out("Использование: /ssh put <локальный_путь> [путь_на_сервере]\n", "err")
                else:
                    lpath = rest[0]
                    host, rpath = self._split_host_path(rest[1]) if len(rest) > 1 else (None, "")
                    out(self.ssh.upload_file(lpath, rpath, host=host) + "\n", "dim")
            elif sub in ("exec", "run"):
                after = arg.split(None, 1)[1].strip() if len(arg.split(None, 1)) > 1 else ""
                host = None
                if after.startswith(("-h ", "--host ")):
                    hp = after.split(None, 2)
                    if len(hp) < 3:
                        out("Использование: /ssh exec [-h имя] <команда>\n", "err")
                        return
                    host, after = hp[1], hp[2]
                if not after:
                    out("Использование: /ssh exec [-h имя] <команда>\n", "err")
                else:
                    out(self.ssh.exec_cmd(after, host=host) + "\n")
            elif sub in ("ask", "send"):
                after = arg.split(None, 1)[1].strip() if len(arg.split(None, 1)) > 1 else ""
                self._ssh_ask(after)
            else:
                # Как в /provider имя: если имя совпадает с профилем — переключаем его
                found = next((n for n in self.ssh.hosts() if n.lower() == arg.lower()), None)
                if found:
                    self.ssh.set_active(found)
                    out(f"Активный SSH-сервер: {found}\n", "dim")
                else:
                    out(f"Неизвестная подкоманда SSH «{sub}». Справка: /ssh help\n", "err")
        except ssh_tools.SshError as ex:
            out(f"{ex}\n", "err")
        except Exception as ex:
            out(f"Ошибка SSH: {ex}\n", "err")

    # ---------- команды ----------
    def command(self, text):
        parts = text[1:].split(maxsplit=1)
        cmd = parts[0].lower() if parts else ""
        arg = parts[1].strip() if len(parts) > 1 else ""
        cfg = self.cfg

        if cmd == "help":
            out(HELP, "dim")
        elif cmd == "new":
            core.save_chat(self.chat)
            self.chat = core.new_chat(cfg["model"])
            out("Новый диалог.\n", "dim")
        elif cmd == "clear":
            os.system("cls" if os.name == "nt" else "clear")
        elif cmd == "retry":
            self.retry()
        elif cmd == "edit":
            if arg:
                self.retry(arg)
            else:
                last = next((m for m in reversed(self.chat["messages"]) if m["role"] == "user"), None)
                if not last:
                    out("Нечего править: в диалоге нет сообщений.\n", "err")
                else:
                    new = prefilled_input("Исправь текст: ", last["content"])
                    if new.strip():
                        self.retry(new.strip())
        elif cmd == "usage":
            sub = arg.split(maxsplit=1)
            word = sub[0].lower() if sub else ""
            if word == "limit":
                v = sub[1].strip().lower() if len(sub) > 1 else ""
                lim = 0 if v in ("off", "0", "нет") else tokens.parse_amount(v)
                if lim is None:
                    out("Пример: /usage limit 200k  или  /usage limit off\n", "err")
                else:
                    cfg["daily_limit"] = lim
                    core.save_cfg(cfg)
                    out(f"Дневной лимит: {tokens.short(lim) if lim else 'выключен'}\n", "dim")
            elif word == "reset":
                self.tokens.reset()
                out("Статистика расхода очищена.\n", "dim")
            else:
                out(self.tokens.report(self.daily_limit()) + "\n", "dim")
        elif cmd == "vault":
            out(core.vault.status() + "\n", "dim")
        elif cmd == "history":
            self.list_cache = core.list_chats()
            if not self.list_cache:
                out("Сохранённых диалогов нет.", "dim")
            for i, c in enumerate(self.list_cache, 1):
                d = time.strftime("%d.%m %H:%M", time.localtime(c.get("created", 0)))
                out(f"  {i:>2}. {d}  {c.get('model', '?'):<16} {c['title']}", "dim")
            out()
        elif cmd in ("load", "del"):
            if not arg.isdigit() or not (1 <= int(arg) <= len(self.list_cache)):
                out("Сначала /history, потом укажи номер.\n", "err")
            else:
                c = self.list_cache[int(arg) - 1]
                if cmd == "load":
                    core.save_chat(self.chat)
                    self.chat = c
                    cfg["model"] = c.get("model", cfg["model"])
                    self.replay_chat()
                else:
                    (core.CHATS_DIR / f"{c['id']}.json").unlink(missing_ok=True)
                    for m in c.get("messages", []):
                        for img in m.get("images") or []:
                            (core.IMAGES_DIR / Path(img).name).unlink(missing_ok=True)
                    self.list_cache.pop(int(arg) - 1)
                    out("Удалено. Номера в списке сдвинулись, вызови /history.\n", "dim")
        elif cmd == "models":
            out("Запрашиваю список моделей...", "dim")
            self.fetch_models(silent=False)
        elif cmd == "model":
            if not arg:
                self.print_models()
            else:
                if arg.isdigit() and 1 <= int(arg) <= len(self.known_models):
                    arg = self.known_models[int(arg) - 1]
                elif arg.startswith("!"):
                    arg = arg[1:].strip()
                    if not arg:
                        out("Использование: /model !id-модели\n", "err")
                        return
                    extra = cfg.setdefault("extra_models", [])
                    if arg not in extra:
                        extra.append(arg)
                    if arg not in self.known_models:
                        self.known_models.append(arg)
                else:
                    found = core.resolve_model(arg, self.known_models, self.model_names)
                    if found:
                        arg = found
                    elif self.models_loaded:
                        out(f"Модели «{arg}» нет в списке сервера. Смотри /model или /models.\n", "err")
                        return
                cfg["model"] = arg
                self.chat["model"] = arg
                core.save_cfg(cfg)
                out(f"Модель: {arg}\n", "dim")
        elif cmd == "system":
            cfg["system"] = arg
            core.save_cfg(cfg)
            out("Системный промпт " + ("задан.\n" if arg else "сброшен.\n"), "dim")
        elif cmd == "stream":
            cfg["stream"] = arg.lower() in ("on", "1", "true", "да")
            core.save_cfg(cfg)
            out(f"stream: {'on' if cfg['stream'] else 'off'}\n", "dim")
        elif cmd == "ctx":
            if arg.isdigit() and int(arg) > 0:
                cfg["max_context"] = int(arg)
                core.save_cfg(cfg)
                out(f"В API уходит последних сообщений: {arg}\n", "dim")
            else:
                out("Нужно число, например /ctx 10\n", "err")
        elif cmd == "steps":
            if arg.isdigit() and 0 <= int(arg) <= 1000:
                cfg["max_steps"] = int(arg)
                core.save_cfg(cfg)
                if int(arg) == 0:
                    out("Раундов инструментов без лимита (0). Следи за расходом токенов!\n", "err")
                else:
                    out(f"Максимум раундов инструментов: {arg}\n", "dim")
            else:
                out("Нужно число от 0 до 1000 (0 = без лимита), например /steps 8\n", "err")
        elif cmd == "think":
            model = cfg["model"]
            levels = core.think_levels(model)
            lv = arg.lower()
            if not arg:
                cur = cfg["think"].get(model, "default")
                out(f"{model} ({core.model_family(model)}): сейчас {cur}\n"
                    f"Уровни: {', '.join(levels)}, default (не отправлять параметр)\n"
                    "Сменить: /think уровень\n", "dim")
            elif lv == "default":
                cfg["think"].pop(model, None)
                core.save_cfg(cfg)
                out("Уровень раздумий: default.\n", "dim")
            elif lv in levels:
                cfg["think"][model] = lv
                self.no_think.discard(model)
                core.save_cfg(cfg)
                out(f"Раздумья для {model}: {lv}\n", "dim")
            else:
                out(f"Для этой модели доступно: {', '.join(levels)}, default\n", "err")
        elif cmd == "provider":
            self.provider_cmd(arg)
        elif cmd == "key":
            if arg:
                cfg["api_key"] = arg
                core.save_cfg(cfg)
                out("Ключ сохранён. Загружаю модели этого ключа...", "dim")
                self.fetch_models(silent=False)
            else:
                out("Использование: /key твой_ключ\n", "err")
        elif cmd == "tools":
            if not arg:
                out(f"tools: {'on' if cfg['tools'] else 'off'}  (/tools on|off)\n", "dim")
            elif arg.lower() in ("on", "1", "true", "да"):
                cfg["tools"] = True
                core.save_cfg(cfg)
                out("Подключаю MCP-серверы (первый запуск может занять до минуты)...", "dim")
                try:
                    self.mcp.start(cfg["mcp_servers"])
                    out(self.mcp.describe() + "\n", "dim")
                except KeyboardInterrupt:
                    out("Прервано. Подключится при первом запросе.\n", "dim")
                except Exception as ex:
                    out(f"MCP: {ex}\n", "err")
            else:
                cfg["tools"] = False
                core.save_cfg(cfg)
                out("Инструменты выключены.\n", "dim")
        elif cmd == "mcp":
            out(self.mcp.describe() + "\n", "dim")
        elif cmd == "approve":
            if arg in ("ask", "smart", "auto"):
                cfg["approve"] = arg
                core.save_cfg(cfg)
                out(f"Режим разрешений: {arg}\n", "dim")
            else:
                out(f"Сейчас: {cfg['approve']}. Варианты: ask, smart, auto\n", "dim")
        elif cmd == "ssh":
            self.ssh_cmd(arg)
        elif cmd in ("exit", "quit"):
            raise EOFError
        else:
            out("Неизвестная команда. /help\n", "err")

    # ---------- главный цикл ----------
    def run(self):
        self.welcome()
        try:
            while True:
                try:
                    text = input("> " if not USE_COLOR else "\033[92m> \033[0m").strip()
                except KeyboardInterrupt:
                    out()
                    raise EOFError
                if not text:
                    continue
                if text.startswith("/"):
                    self.command(text)
                else:
                    self.ask(text)
        except EOFError:
            pass
        finally:
            core.save_chat(self.chat)
            try:
                self.ssh.close_all()
            except Exception:
                pass
            try:
                self.mcp.shutdown()
            except Exception:
                pass
            out("\nПока!", "dim")


def _split_first_arg(text):
    """Отделяет первый аргумент (с учётом кавычек) и возвращает (arg, остаток_как_есть)."""
    s = text.lstrip()
    if not s:
        return "", ""
    if s[0] in ("'", '"'):
        q = s[0]
        buf, i, esc = [], 1, False
        while i < len(s):
            ch = s[i]
            if esc:
                buf.append(ch)
                esc = False
            elif ch == "\\" and q == '"':
                esc = True
            elif ch == q:
                return "".join(buf), s[i + 1:].strip()
            else:
                buf.append(ch)
            i += 1
        return "".join(buf), ""
    parts = s.split(None, 1)
    return parts[0], (parts[1].strip() if len(parts) > 1 else "")


def prefilled_input(prompt, default):
    """input() с подставленным текстом (где есть readline); иначе показывает текст для копирования."""
    try:
        import readline
        readline.set_startup_hook(lambda: readline.insert_text(default))
        try:
            return input(prompt)
        finally:
            readline.set_startup_hook()
    except (ImportError, AttributeError):
        out(f"Прежний текст: {default}", "dim")
        return input(prompt)


def main():
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    CLI().run()


if __name__ == "__main__":
    main()
