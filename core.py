"""Ядро DarkChat CLI: конфиг, диалоги, модели, раздумья (без GUI)."""
import base64
import copy
import json
import os
import time
import uuid
from pathlib import Path

import vault

APP_NAME = "DarkChat"
DATA_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / APP_NAME
CHATS_DIR = DATA_DIR / "chats"
CFG_PATH = DATA_DIR / "config.json"
IMAGES_DIR = DATA_DIR / "images"   # картинки из Telegram
USAGE_PATH = DATA_DIR / "usage.json"
LOAD_WARN = []                    # предупреждения при чтении config.json
MAX_IMAGE_MSGS = 3                # картинки каких последних сообщений уходят в API
SECRET_KEYS = ("api_key", "tg_token")

# Названия из каталога сайта. Это НЕ id для API, поэтому в выбор они не попадают:
# используются только для очистки старого config.json. Настоящие id берутся с сервера.
BUILTIN_MODELS = [
    "Claude Fable 5.2",
    "Claude Haiku 5.5",
    "Claude Opus 5.5",
    "Claude Sonnet 5.5",
    "DeepSeek V4.1 Flash 1017",
    "DeepSeek V4.1 Flash 1017 Uncensored",
    "DeepSeek V4 Pro",
    "Gemini 4 Hydrogen",
    "GLM 5.3",
    "GLM 5.3 Flash",
    "GLM 5.3 Flash Uncensored",
    "GPT-6.1 Terra",
    "GPT-6.2 Astra",
    "GPT-6.2 Sol",
    "GPT-6 Luna",
    "GPT Image 2.5 Sunburst",
    "Kimi K3.1 Pro",
    "MiniMax M3.1 Flash Preview",
    "Qwen 3.8 Flash",
]

DEFAULT_CFG = {
    "api_base": "https://darkapi.shop/v1",
    "api_key": "",
    "model": "gpt-5.5",
    "models": ["gpt-5.5", "claude-opus-5", "gemini-4"],
    "think": {},           # уровень раздумий по моделям: {id модели: уровень}
    "extra_models": [],    # свои id, добавленные вручную (/model !id)
    "provider": "darkapi", # активный провайдер (профили лежат в providers)
    "providers": {},
    "stream": False,       # как в твоём aichat; можно включить командой /stream on
    "max_context": 20,     # сколько последних сообщений уходит в API (экономит лимит)
    "system": "",
    "tools": False,        # включается командой /tools on
    "approve": "smart",    # ask - спрашивать всегда, smart - только про изменяющие, auto - не спрашивать
    "daily_limit": 0,      # лимит токенов в сутки, 0 = без лимита (/usage limit)
    "max_steps": 8,        # максимум раундов вызова инструментов за один вопрос
    "ssh_host": "",        # активный SSH-сервер по умолчанию (/ssh)
    "ssh_hosts": {},       # сохранённые SSH-профили (/ssh add)
    "mcp_servers": {
        "files": {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-filesystem",
                     str(Path.home() / "DarkChat-workspace")],
            "mkdir": [str(Path.home() / "DarkChat-workspace")],
        },
        "browser": {
            "command": "npx",
            "args": ["-y", "@playwright/mcp@latest"],
        },
    },
}

def load_cfg():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CHATS_DIR.mkdir(parents=True, exist_ok=True)
    cfg = dict(DEFAULT_CFG)
    if CFG_PATH.exists():
        try:
            saved = json.loads(CFG_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception:
            pass
    plain_secrets = reveal_secrets(cfg)

    # Старые версии записывали в список названия из каталога (не id) - убираем их.
    saved_models = cfg.get("models", [])
    if not isinstance(saved_models, list):
        saved_models = []
    cfg["models"] = list(dict.fromkeys(
        m for m in saved_models if isinstance(m, str) and m not in BUILTIN_MODELS
    )) or list(DEFAULT_CFG["models"])
    if not isinstance(cfg.get("think"), dict):
        cfg["think"] = {}
    provs = cfg.get("providers")
    if not isinstance(provs, dict) or not provs:
        provs = {"darkapi": {k: cfg.get(k) for k in PROV_KEYS}}
    jaxis_models = ["deepseek-v4.1-flash", "GLM-5.3-flash"]
    provs.setdefault("jaxis", {"api_base": "https://31.77.197.234.sslip.io/v1",
                               "api_key": "", "model": jaxis_models[0],
                               "models": list(jaxis_models), "extra_models": list(jaxis_models)})
    cfg["providers"] = provs
    if cfg.get("provider") not in provs:
        cfg["provider"] = next(iter(provs))
    if not isinstance(cfg.get("ssh_hosts"), dict):
        cfg["ssh_hosts"] = {}
    if cfg.get("ssh_host") not in cfg["ssh_hosts"]:
        cfg["ssh_host"] = next(iter(cfg["ssh_hosts"]), "")
    ms = cfg.get("mcp_servers")
    if isinstance(ms, dict):
        ms.setdefault("apps", {"builtin": "apps"})
        ms.setdefault("ssh", {"builtin": "ssh"})
    if plain_secrets and vault.available():
        try:
            save_cfg(cfg)  # старый config.json с открытыми ключами -> перезаписываем зашифрованным
        except Exception:
            pass
    return cfg


# Базовые провайдеры (OpenAI-совместимые адреса). Адреса могут меняться - проверяй в документации.
PRESETS = {
    "openai": ("https://api.openai.com/v1", "OpenAI"),
    "openrouter": ("https://openrouter.ai/api/v1", "OpenRouter - модели разных компаний"),
    "deepseek": ("https://api.deepseek.com/v1", "DeepSeek"),
    "anthropic": ("https://api.anthropic.com/v1", "Claude, OpenAI-совместимый режим"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "Google Gemini"),
    "groq": ("https://api.groq.com/openai/v1", "Groq"),
    "mistral": ("https://api.mistral.ai/v1", "Mistral"),
    "xai": ("https://api.x.ai/v1", "xAI Grok"),
    "ollama": ("http://localhost:11434/v1", "Ollama на этом ПК, ключ не нужен"),
    "lmstudio": ("http://localhost:1234/v1", "LM Studio на этом ПК, ключ не нужен"),
}


def is_local(base):
    b = str(base).lower()
    return "://localhost" in b or "://127.0.0.1" in b or "://[::1]" in b


def key_ok(cfg):
    # ключ нужен всем, кроме локальных серверов (Ollama, LM Studio)
    return bool(cfg.get("api_key")) or is_local(cfg.get("api_base", ""))


PROV_KEYS = ("api_base", "api_key", "model", "models", "extra_models")


def secret_slots(cfg):
    # (словарь, ключ) для каждого непустого секрета: ключи API, токен бота и пароли SSH
    slots = [(cfg, k) for k in SECRET_KEYS]
    for pr in (cfg.get("providers") or {}).values():
        if isinstance(pr, dict):
            slots.append((pr, "api_key"))
    for host in (cfg.get("ssh_hosts") or {}).values():
        if isinstance(host, dict):
            slots.append((host, "password"))
            slots.append((host, "passphrase"))
    return [(d, k) for d, k in slots if isinstance(d.get(k), str) and d[k]]


def reveal_secrets(cfg):
    # Расшифровывает секреты после чтения config.json. True - если нашлись открытые (старый формат)
    plain, failed = False, False
    for d, k in secret_slots(cfg):
        if vault.is_protected(d[k]):
            val = vault.unprotect(d[k])
            if val is None:
                d[k], failed = "", True
            else:
                d[k] = val
        else:
            plain = True
    if failed:
        LOAD_WARN.append("Не удалось расшифровать ключи в config.json: файл создан на другом ПК "
                         "или в другой учётной записи Windows. Введи их заново: /key, /tg token.")
    return plain


def save_cfg(cfg):
    prov, name = cfg.get("providers"), cfg.get("provider")
    if isinstance(prov, dict) and name in prov:
        prov[name] = {k: cfg.get(k) for k in PROV_KEYS}
    out = copy.deepcopy(cfg)
    for d, k in secret_slots(out):
        d[k] = vault.protect(d[k])
    tmp = CFG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, CFG_PATH)


def new_chat(model):
    return {"id": uuid.uuid4().hex[:8], "title": "Новый диалог",
            "model": model, "created": time.time(), "messages": []}


def save_chat(chat):
    if not chat["messages"]:
        return
    (CHATS_DIR / f"{chat['id']}.json").write_text(
        json.dumps(chat, ensure_ascii=False, indent=2), encoding="utf-8")


def list_chats():
    out = []
    for p in CHATS_DIR.glob("*.json"):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    out.sort(key=lambda c: c.get("created", 0), reverse=True)
    return out


def norm(x):
    return "".join(ch for ch in str(x).lower() if ch.isalnum())


def resolve_model(name, ids, names=None):
    # Подбирает настоящий id по id или по названию («Claude Opus 5.5» -> claude-opus-5.5)
    names = names or {}
    if name in ids:
        return name
    n = norm(name)
    if not n:
        return None
    for i in ids:
        if norm(i) == n or norm(names.get(i, "")) == n:
            return i
    part = [i for i in ids if n in norm(i) or n in norm(names.get(i, ""))]
    if not part:
        return None
    part.sort(key=lambda i: len(norm(i)))
    if len(part) > 1 and len(norm(part[0])) == len(norm(part[1])):
        return None
    return part[0]


THINK_FAMILIES = (
    ("claude", ("claude",)), ("gpt", ("gpt",)), ("gemini", ("gemini",)),
    ("deepseek", ("deepseek",)), ("glm", ("glm",)), ("qwen", ("qwen",)),
    ("kimi", ("kimi",)), ("minimax", ("minimax",)),
)
EFFORT_LEVELS = ["off", "low", "medium", "high"]
THINK_LEVELS = {
    "claude": ["off", "low", "medium", "high", "max"],
    "deepseek": ["off", "on"],
    "glm": ["off", "on"],
    "qwen": ["off", "on"],
}
CLAUDE_BUDGET = {"low": 2048, "medium": 8192, "high": 24000, "max": 48000}


def model_family(mid):
    m = str(mid).lower()
    for fam, keys in THINK_FAMILIES:
        if any(k in m for k in keys):
            return fam
    return "other"


def think_levels(mid):
    return THINK_LEVELS.get(model_family(mid), EFFORT_LEVELS)


def think_params(mid, level):
    # Доп. поля запроса для выбранного уровня раздумий (зависят от семейства модели)
    if not level:
        return {}
    fam = model_family(mid)
    if fam == "claude":
        b = CLAUDE_BUDGET.get(level)
        if not b:
            return {}
        return {"thinking": {"type": "enabled", "budget_tokens": b},
                "max_tokens": b + 4096}
    if fam in ("deepseek", "glm"):
        return {"thinking": {"type": "enabled" if level == "on" else "disabled"}}
    if fam == "qwen":
        return {"enable_thinking": level == "on"}
    if level in ("low", "medium", "high"):
        return {"reasoning_effort": level}
    return {}


IMG_MIME_BY_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                   ".webp": "image/webp", ".gif": "image/gif"}


def image_data_url(name):
    p = IMAGES_DIR / Path(name).name
    mime = IMG_MIME_BY_EXT.get(p.suffix.lower())
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    if not mime:
        return None
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def msg_to_api(m, with_images=True):
    # Сообщение диалога -> формат API (без служебных полей; картинки как image_url)
    imgs = m.get("images") or []
    if not imgs:
        return {"role": m["role"], "content": m["content"]}
    parts = [{"type": "text", "text": m["content"]}]
    for name in imgs:
        url = image_data_url(name) if with_images else None
        if url:
            parts.append({"type": "image_url", "image_url": {"url": url}})
        else:
            parts.append({"type": "text", "text": "[изображение не отправлено]"})
    return {"role": m["role"], "content": parts}
