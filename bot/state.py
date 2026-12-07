"""Память бота (state.json, коммитится из GitHub Actions): какие записи разобраны, какие моменты уже отправлены.
Антиповтор: окно не пересекается с отправленным больше чем на 20%, не та же сцена (≤ 8 мин рядом), текст не похож.
beats — копилка коротких ярких моментов (2–5 с) для подборок «ТОП-5» и «… core:»; каждый идёт в ролик один раз."""
from __future__ import annotations

import json
import re
import threading
from datetime import timedelta
from pathlib import Path

from .util import ROOT, utcnow

LOCK = threading.RLock()  # быстрый поток кнопок и главный поток пишут состояние по очереди

PATH = ROOT / "state.json"


class State:
    def __init__(self, d: dict | None = None):
        d = d or {}
        self.vods: dict = d.get("vods", {})        # id записи → {"next", "sent", "done", "cands"}
        self.used: list[dict] = d.get("used", [])  # [{vod, a, b, words, ts, title, kind}]
        self.daily: dict = d.get("daily", {})      # "2026-11-28" (по Киеву) → сколько роликов отправлено
        self.beats: list[dict] = d.get("beats", [])  # [{vod, wa, wb, s, e, who, what, power, ts}]
        self.comp: dict = d.get("comp", {})        # {"day", "n", "last_kind", "since"} — подборки
        self.queue: list[dict] = d.get("queue", [])  # утренняя очередь: [{title, label, caps, files, recipe, ts}]
        self.delivered: str = d.get("delivered", "")  # день, когда утренняя пачка уже прислана
        self.posts: dict = d.get("posts", {})      # id сообщения в Telegram → id рецепта (для правок ответом)
        self.flags: dict = d.get("flags", {})      # разовые действия, которые уже сделаны
        self.refs: list[dict] = d.get("refs", [])   # идеальные ролики автора (ссылка + карточка стиля от Gemini)
        self.views: dict = d.get("views", {})       # id рецепта → {url выложенного ролика, проверки просмотров}
        self.members: dict = d.get("members", {})  # приглашённые: {m1: {cid (зашифрован), name, per_day, banner, taste}}
        self.feedback: list[dict] = d.get("feedback", [])  # оценки автора: [{pid, verdict good|bad, comment, clip}]
        self.taste: str = d.get("taste", "")       # правила вкуса автора (пишет Gemini по оценкам) → в подсказки
        self.bad_prompts: dict = d.get("bad_prompts", {})  # id вопроса «почему плохо?» → id рецепта
        self.recipes: dict = d.get("recipes", {})  # id рецепта → как ролик собран (запись, окно, решение Gemini)

    @classmethod
    def load(cls) -> "State":
        return cls(json.loads(PATH.read_text(encoding="utf-8"))) if PATH.exists() and PATH.stat().st_size else cls()

    def save(self) -> None:
        with LOCK:
            self._save()

    def _save(self) -> None:
        month = (utcnow() - timedelta(days=60)).isoformat()
        self.used = [u for u in self.used if u["ts"] >= month]
        self.beats = [b for b in self.beats if b["ts"] >= month]
        self.daily = dict(sorted(self.daily.items())[-14:])
        PATH.write_text(json.dumps({"vods": self.vods, "used": self.used, "daily": self.daily, "beats": self.beats,
                                    "comp": self.comp, "queue": self.queue, "delivered": self.delivered,
                                    "posts": self.posts, "recipes": self.recipes, "flags": self.flags,
                                    "feedback": self.feedback, "taste": self.taste, "bad_prompts": self.bad_prompts,
                                    "members": self.members, "refs": self.refs, "views": self.views}, ensure_ascii=False, indent=1),
                        encoding="utf-8")

    @staticmethod
    def _bag(text: str) -> set[str]:
        return {w for w in re.findall(r"\w+", text.lower()) if len(w) > 2}

    extern: list[dict] = []  # моменты, уже взятые ДРУГИМИ ботами на тех же стримах (channel.avoid_state_urls)

    def load_extern(self, urls: list[str]) -> int:
        """Подтянуть «уже использованные» моменты других ботов (их публичные state.json) — чтобы ролики не совпадали."""
        import httpx
        out = []
        for url in urls or []:
            try:
                out += httpx.get(url, timeout=30, follow_redirects=True).json().get("used", [])
            except Exception:
                pass
        State.extern = out
        return len(out)

    def repeat(self, vod: int, a: float, b: float, text: str) -> str:
        """Почему это повтор ('' — не повтор)."""
        bag = self._bag(text)
        for u in self.used + self.extern:
            if u["vod"] == vod:
                inter = max(0.0, min(b, u["b"]) - max(a, u["a"]))
                if inter > 0.2 * min(b - a, u["b"] - u["a"]):
                    return f"пересекается с «{u['title'][:40]}»"
                # та же сцена обычно тянется несколько минут: рядом (≤ 8 мин) — повтор
                if u.get("kind") != "beat" and abs((a + b) / 2 - (u["a"] + u["b"]) / 2) < 480:
                    return f"та же сцена, что «{u['title'][:40]}» (рядом по времени)"
            ub = self._bag(u.get("words", ""))
            if bag and ub and len(bag & ub) / len(bag | ub) > 0.35:
                return f"текст похож на «{u['title'][:40]}»"
        return ""

    def taken(self, vod: int, a: float, b: float) -> bool:
        """Этот кусок уже был в каком-то ролике (история, серия или подборка)?"""
        return any(u["vod"] == vod and min(b, u["b"]) - max(a, u["a"]) > 0 for u in self.used + self.extern)

    def remember(self, vod: int, a: float, b: float, text: str, title: str, kind: str = "story") -> None:
        self.used.append({"vod": vod, "a": round(a, 1), "b": round(b, 1), "words": text[:600], "title": title,
                          "kind": kind, "ts": utcnow().isoformat()})

    def add_beats(self, vod: int, wa: float, wb: float, beats: list[dict]) -> int:
        """Положить короткие моменты из куска в копилку (без пересечений с уже лежащими). → сколько добавлено."""
        n = 0
        for x in beats:
            s, e = float(x.get("start", 0)), float(x.get("end", 0))
            if not (1.5 <= e - s <= 12.5 and 0 <= s and e <= wb - wa + 0.5):
                continue
            a, b = wa + s, wa + e
            if any(y["vod"] == vod and min(b, y["wa"] + y["e"]) - max(a, y["wa"] + y["s"]) > 0 for y in self.beats):
                continue
            self.beats.append({"vod": vod, "wa": wa, "wb": wb, "s": round(s, 2), "e": round(e, 2),
                               "who": str(x.get("who", ""))[:20], "what": str(x.get("what", ""))[:60],
                               "power": int(x.get("power", 0) or 0), "ts": utcnow().isoformat()})
            n += 1
        return n
