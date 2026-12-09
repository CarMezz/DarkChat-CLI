"""Учёт расхода токенов: по дням, провайдерам, моделям и диалогам (файл usage.json)."""
import json
import os
import threading
import time

KEEP_DAYS = 90
KEEP_CHATS = 200


def short(n):
    n = int(n or 0)
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return f"{n / 1_000_000:.2f}M"


def parse_amount(s):
    """'200k' -> 200000, '1.5m' -> 1500000, '150000' -> 150000; None, если не число."""
    s = str(s).strip().lower().replace(" ", "").replace("_", "")
    mult = 1
    if s.endswith("k"):
        mult, s = 1000, s[:-1]
    elif s.endswith("m"):
        mult, s = 1_000_000, s[:-1]
    try:
        v = float(s.replace(",", "."))
    except ValueError:
        return None
    return int(v * mult) if v >= 0 else None


def estimate(msgs):
    """Грубая оценка токенов по длине текста (когда сервер не прислал usage)."""
    chars = 0
    for m in msgs:
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict):
                    chars += len(p.get("text", "")) if p.get("type") == "text" else 3000
    return chars // 3


def _bucket():
    return {"p": 0, "c": 0, "n": 0, "est": 0}


class TokenLog:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"daily": {}, "chats": {}}
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k in ("daily", "chats"):
                    if isinstance(saved.get(k), dict):
                        self.data[k] = saved[k]
        except Exception:
            pass

    @staticmethod
    def today():
        return time.strftime("%Y-%m-%d")

    def _save(self):
        days = sorted(self.data["daily"])
        for d in days[:-KEEP_DAYS]:
            del self.data["daily"][d]
        chats = self.data["chats"]
        if len(chats) > KEEP_CHATS:
            old = sorted(chats, key=lambda k: chats[k].get("last", 0))[:len(chats) - KEEP_CHATS]
            for k in old:
                del chats[k]
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def add(self, provider, model, chat_id, title, prompt, completion, estimated=False):
        with self.lock:
            day = self.data["daily"].setdefault(self.today(), {})
            b = day.setdefault(provider, {}).setdefault(model, _bucket())
            ch = self.data["chats"].setdefault(chat_id, _bucket())
            for x in (b, ch):
                x["p"] += int(prompt)
                x["c"] += int(completion)
                x["n"] += 1
                x["est"] += 1 if estimated else 0
            ch["title"], ch["provider"], ch["last"] = title, provider, time.time()
            self._save()

    def today_total(self):
        with self.lock:
            return sum(b["p"] + b["c"] for models in self.data["daily"].get(self.today(), {}).values()
                       for b in models.values())

    def reset(self):
        with self.lock:
            self.data = {"daily": {}, "chats": {}}
            self._save()

    def report(self, limit=0):
        with self.lock:
            daily, chats = self.data["daily"], self.data["chats"]
            today = daily.get(self.today(), {})
            p = sum(b["p"] for m in today.values() for b in m.values())
            c = sum(b["c"] for m in today.values() for b in m.values())
            n = sum(b["n"] for m in today.values() for b in m.values())
            any_est = False
            out = [f"Сегодня: {short(p + c)} токенов (вход {short(p)}, выход {short(c)}), запросов: {n}"]
            if limit and int(limit) > 0:
                left = max(0, int(limit) - p - c)
                out.append(f"Лимит в сутки: {short(limit)}, осталось {short(left)}")
            else:
                out.append("Лимит в сутки не задан (задать: /usage limit 200k)")
            if today:
                out.append("\nСегодня по провайдерам и моделям:")
                for prov, models in sorted(today.items()):
                    for model, b in sorted(models.items()):
                        mark = "~" if b["est"] else ""
                        any_est = any_est or bool(b["est"])
                        out.append(f"  {prov} / {model}: вход {mark}{short(b['p'])}, "
                                   f"выход {mark}{short(b['c'])}, запросов {b['n']}")
            days = sorted(daily)[-7:]
            if days:
                out.append("\nПоследние дни:")
                for d in reversed(days):
                    tot = sum(b["p"] + b["c"] for m in daily[d].values() for b in m.values())
                    out.append(f"  {d}: {short(tot)}")
            top = sorted(chats.items(), key=lambda kv: kv[1]["p"] + kv[1]["c"], reverse=True)[:5]
            if top:
                out.append("\nСамые затратные диалоги:")
                for i, (_cid, ch) in enumerate(top, 1):
                    any_est = any_est or bool(ch["est"])
                    out.append(f"  {i}. {ch.get('title', '?')[:40]}: {short(ch['p'] + ch['c'])} "
                               f"({ch.get('provider', '?')})")
            if any_est:
                out.append("\n~ часть значений оценена по длине текста: сервер не прислал точный расход.")
            return "\n".join(out)
