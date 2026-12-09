#!/usr/bin/env python3
"""DarkChat CLI: тот же чат с OpenAI-совместимыми API, но в терминале (VS Code).

Запуск:  python cli.py
Ctrl+C во время ответа - остановить ответ. Ctrl+C / Ctrl+D на пустой строке - выход.
Конфиг, диалоги и учёт токенов общие с десктопной версией (%APPDATA%\\DarkChat).
"""
import json
import os
import sys
import time
from pathlib import Path

import requests

import core
import mcp_client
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
  /tools on|off      MCP-инструменты (файлы, браузер)
  /mcp               подключённые серверы и инструменты
  /approve ask|smart|auto   когда спрашивать разрешение на вызов инструмента
  /retry             ответить заново на последнее сообщение
  /edit [текст]      исправить последнее сообщение и отправить заново
  /usage             расход токенов; /usage limit 200k|off; /usage reset
  /vault             как хранятся ключи
  /clear             очистить экран (диалог остаётся)
  /help              эта справка
  /exit              выход (также Ctrl+D)

Ctrl+C во время ответа останавливает его.
"""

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
        self.mcp = mcp_client.McpManager()
        self.tokens = tokens.TokenLog(core.USAGE_PATH)

    # ---------- служебное ----------
    def header(self):
        lim = self.daily_limit()
        used = tokens.short(self.tokens.today_total())
        lim_s = f" | токены сегодня: {used}" + (f"/{tokens.short(lim)}" if lim else "")
        tools = " | tools" if self.cfg["tools"] else ""
        out(f"[{self.cfg['provider']} | {self.cfg['model'] or 'модель не выбрана'}{tools}{lim_s}]", "dim")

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
        try:
            ans = input(f"Разрешить вызов {name}? [y/N] ").strip().lower()
        except EOFError:
            return False
        return ans in ("y", "yes", "д", "да")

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
                self.mcp.shutdown()
            except Exception:
                pass
            out("\nПока!", "dim")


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
