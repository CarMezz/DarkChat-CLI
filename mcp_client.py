"""MCP-клиент для DarkChat. Подключает stdio-серверы из config.json и
отдаёт их инструменты в формате OpenAI function calling."""
import asyncio
import concurrent.futures
import os
import re
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

MAX_RESULT = 8000  # символов результата инструмента, которые уходят обратно в модель
MAX_IMAGE_B64 = 7_000_000  # ~5 МБ картинки в base64


def _msg(ex):
    while getattr(ex, "exceptions", None):
        ex = ex.exceptions[0]
    return f"{type(ex).__name__}: {ex}"


def _run_loop(loop):
    asyncio.set_event_loop(loop)
    loop.run_forever()


def _attr(obj, *names):
    for n in names:
        v = getattr(obj, n, None)
        if v is not None:
            return v
    return None


class McpManager:
    def __init__(self, builtins=None):
        self.loop = None
        self.sessions = {}   # server -> ClientSession
        self.stops = {}      # server -> asyncio.Event
        self.tools = []      # описания в формате OpenAI
        self.map = {}        # имя для модели -> (server, имя инструмента)
        self.readonly = {}   # имя для модели -> bool
        self.errors = {}
        self.counts = {}
        self.names = {}
        self.lock = threading.Lock()
        self.local = {}      # встроенные серверы (без процесса и без пакета mcp)
        self.builtin_factories = dict(builtins or {})
        self._imgs = []      # картинки из результатов инструментов: (mime, base64)

    @property
    def ready(self):
        return bool(self.sessions or self.local)

    def start(self, servers):
        with self.lock:
            for name, cfg in servers.items():
                if cfg.get("builtin"):
                    if name not in self.local:
                        self._add_builtin(name, cfg)
                    continue
                if name in self.sessions:
                    continue
                try:
                    import mcp  # noqa: F401
                except ImportError:
                    self.errors[name] = "не установлен пакет mcp: pip install mcp"
                    continue
                if self.loop is None:
                    self.loop = asyncio.new_event_loop()
                    threading.Thread(target=_run_loop, args=(self.loop,), daemon=True).start()
                for d in cfg.get("mkdir", []):
                    Path(d).mkdir(parents=True, exist_ok=True)
                fut = concurrent.futures.Future()
                asyncio.run_coroutine_threadsafe(self._serve(name, cfg, fut), self.loop)
                try:
                    self.counts[name] = fut.result(timeout=120)
                    self.errors.pop(name, None)
                except Exception as ex:
                    self.errors[name] = _msg(ex)

    def _add_builtin(self, name, cfg):
        try:
            kind = cfg.get("builtin")
            if kind in self.builtin_factories:
                mod = self.builtin_factories[kind](cfg)
            elif kind == "ssh":
                import ssh_tools
                mod = ssh_tools.make(cfg)
            else:
                import local_tools
                mod = local_tools.make(cfg)
            self.local[name] = mod
            specs = [SimpleNamespace(
                name=t["name"], description=t["description"], inputSchema=t["schema"],
                annotations=SimpleNamespace(readOnlyHint=t.get("readonly", False)))
                for t in mod.tools]
            self._register(name, specs)
            self.counts[name] = len(specs)
            self.errors.pop(name, None)
        except Exception as ex:
            self.errors[name] = _msg(ex)

    async def _serve(self, name, cfg, fut):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        try:
            cmd = cfg["command"]
            params = StdioServerParameters(
                command=shutil.which(cmd) or cmd,
                args=cfg.get("args", []),
                env={**os.environ, **cfg.get("env", {})})
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = (await session.list_tools()).tools
                    stop = asyncio.Event()
                    self.sessions[name] = session
                    self.stops[name] = stop
                    self._register(name, listed)
                    if not fut.done():
                        fut.set_result(len(listed))
                    await stop.wait()
        except Exception as ex:
            if not fut.done():
                fut.set_exception(ex)
        finally:
            self.sessions.pop(name, None)

    def _register(self, server, tools):
        prefix = server + "__"
        self.tools = [t for t in self.tools if not t["function"]["name"].startswith(prefix)]
        self.names[server] = []
        for t in tools:
            oname = re.sub(r"[^a-zA-Z0-9_-]", "_", prefix + t.name)[:64]
            self.map[oname] = (server, t.name)
            ann = getattr(t, "annotations", None)
            self.readonly[oname] = bool(_attr(ann, "readOnlyHint", "read_only_hint"))
            self.names[server].append(t.name)
            self.tools.append({"type": "function", "function": {
                "name": oname,
                "description": (t.description or "")[:1000],
                "parameters": _attr(t, "inputSchema", "input_schema") or {"type": "object", "properties": {}}}})

    def call(self, oname, args):
        server, tname = self.map[oname]
        if server in self.local:
            text = str(self.local[server].call(tname, args))
            if len(text) > MAX_RESULT:
                text = text[:MAX_RESULT] + "\n...[обрезано]"
            return text

        async def _c():
            return await self.sessions[server].call_tool(tname, args)

        res = asyncio.run_coroutine_threadsafe(_c(), self.loop).result(timeout=180)
        parts = []
        for c in res.content:
            t = getattr(c, "text", None)
            if t is None and getattr(c, "type", "") == "image" and getattr(c, "data", None):
                if len(c.data) <= MAX_IMAGE_B64:
                    self._imgs.append((getattr(c, "mimeType", None) or "image/png", c.data))
                    parts.append("[изображение передано модели отдельным сообщением]")
                else:
                    parts.append("[изображение слишком большое, больше 5 МБ]")
                continue
            parts.append(t if t is not None else f"[{c.type}]")
        text = "\n".join(parts)
        if _attr(res, "isError", "is_error"):
            text = "ERROR: " + text
        if len(text) > MAX_RESULT:
            text = text[:MAX_RESULT] + "\n...[обрезано]"
        return text

    def pop_images(self):
        imgs, self._imgs = self._imgs, []
        return imgs

    def describe(self):
        if not self.sessions and not self.local and not self.errors:
            return "MCP не подключён. Включи: /tools on"
        lines = ["MCP-серверы:"]
        for n in list(self.sessions) + list(self.local):
            lines.append(f"  {n}: {self.counts.get(n, 0)} инструментов")
            lines.append("    " + ", ".join(self.names.get(n, [])))
        for n, e in self.errors.items():
            lines.append(f"  {n}: ОШИБКА {e}")
        return "\n".join(lines)

    def shutdown(self):
        if self.loop:
            for ev in list(self.stops.values()):
                self.loop.call_soon_threadsafe(ev.set)
