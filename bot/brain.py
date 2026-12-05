"""Gemini СМОТРИТ кусок стрима (видео со звуком + расшифровка) и решает: есть ли законченная история,
где хук, какие отрезки взять, какие подписи сделать. Бесплатный тариф: идём по списку моделей."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .util import log

SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "score": {"type": "integer"},
        "why": {"type": "string"},
        "story": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"}}, "required": ["start", "end"]}},
        "hook": {"type": "object", "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
                 "required": ["start", "end"]},
        "zoom_at": {"type": "number"},
        "setup_at": {"type": "number"},
        "punch_at": {"type": "number"},
        "caption": {"type": "string"},
        "hooks_alt": {"type": "array", "items": {"type": "string"}},
        "tiktok_desc": {"type": "string"},
        "youtube_title": {"type": "string"},
        "series": {"type": "boolean"},
        "split_at": {"type": "number"},
        "names": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "at": {"type": "number"}}, "required": ["name", "at"]}},
        "beats": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"}, "who": {"type": "string"},
            "what": {"type": "string"}, "power": {"type": "integer"}},
            "required": ["start", "end", "who", "what", "power"]}},
        "gist": {"type": "string"},
        "react": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"}}, "required": ["start", "end"]}},
        "loop": {"type": "boolean"},
        "hook2": {"type": "object", "properties": {"start": {"type": "number"}, "end": {"type": "number"},
                                                   "caption": {"type": "string"}}, "required": ["start", "end", "caption"]},
        "layout": {"type": "string", "enum": ["room", "screen"]},
        "style": {"type": "string", "enum": ["punch", "freeze", "replay", "clean"]},
        "dark": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"}}, "required": ["start", "end"]}},
        "camera": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"},
            "mode": {"type": "string", "enum": ["faces", "point", "wide", "close", "follow"]}, "x": {"type": "number"}},
            "required": ["start", "end", "mode", "x"]}},
        "framing": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["faces", "point", "wide", "close", "follow"]}, "x": {"type": "number"}},
            "required": ["mode", "x"]},
        "curses": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"}, "word": {"type": "string"}},
            "required": ["start", "end", "word"]}},
    },
    "required": ["ok", "score", "why", "story", "hook", "zoom_at", "setup_at", "punch_at", "caption", "hooks_alt",
                 "tiktok_desc", "youtube_title", "series", "split_at", "names", "beats", "curses", "framing", "camera", "gist", "layout", "dark", "react",
                 "loop", "hook2"],
}

REVIEW = {
    "type": "object",
    "properties": {"clear": {"type": "boolean"}, "has_setup": {"type": "boolean"}, "has_punch": {"type": "boolean"},
                   "ends_well": {"type": "boolean"}, "framing_ok": {"type": "boolean"}, "point": {"type": "boolean"},
                   "taste_ok": {"type": "boolean"}, "retell": {"type": "string"},
                   "caption_ok": {"type": "boolean"}, "caption_fix": {"type": "string"},
                   "panel": {"type": "array", "items": {"type": "object", "properties": {
                       "who": {"type": "string"}, "swipe_at": {"type": "number"}, "like": {"type": "boolean"},
                       "share": {"type": "boolean"}, "comment": {"type": "string"}, "fix": {"type": "string"}},
                       "required": ["who", "swipe_at", "like", "share", "comment", "fix"]}},
                   "fix_request": {"type": "string"},
                   "score": {"type": "integer"}, "problem": {"type": "string"}},
    "required": ["clear", "has_setup", "has_punch", "ends_well", "framing_ok", "point", "taste_ok", "retell", "caption_ok", "caption_fix", "panel", "score",
                 "problem"],
}


_LOOK = str.maketrans("aceopxyiABCEHKMOPTXI", "асеорхуіАВСЕНКМОРТХІ")


def fix_letters(text: str) -> str:
    """Латинские буквы-двойники внутри кириллических слов («бaг», «ПОB») → кириллица. Хэштеги и латиница целиком
    (kalatay, Kick) не трогаются."""
    def word(w: str) -> str:
        has_cyr = re.search(r"[А-Яа-яЁёІіЇїЄєҐґ]", w)
        return w.translate(_LOOK) if has_cyr and re.search(r"[A-Za-z]", w) else w
    return re.sub(r"\S+", lambda m: word(m.group(0)), text)


def fix_spelling(text: str, cfg: dict) -> str:
    """Словарь config.yaml → spelling: «ТОРЕВО» → «ТО РЕВО» (энергетик Revo). Регистр сохраняем."""
    for bad, good in (cfg.get("spelling") or {}).items():
        def sub(m: re.Match) -> str:
            w = m.group(0)
            return good.upper() if w.isupper() else good.capitalize() if w[:1].isupper() else good.lower()
        text = re.sub(rf"(?<![\w]){re.escape(str(bad))}(?![\w])", sub, text, flags=re.I)
    return text


class Brain:
    def __init__(self, cfg: dict):
        from google import genai
        from google.genai import types

        self.cfg, self.types = cfg, types
        keys = [k for k in (os.getenv("GEMINI_API_KEY"), os.getenv("GEMINI_API_KEY_2"), os.getenv("GEMINI_API_KEY_3"))
                if k]
        if not keys:
            raise RuntimeError("нет GEMINI_API_KEY")
        t = int(cfg["gemini"]["timeout"] * 1000)
        self.clients = [genai.Client(api_key=k, http_options=types.HttpOptions(timeout=t)) for k in keys]
        self.rest: dict[str, float] = {}   # модель → до какого момента отдыхает (лимиты)

    def _ask(self, video: Path | None, system: str, user: str, schema: dict) -> dict | None:
        """Видео (или без него) + текст → JSON по схеме. Идём по ключам и моделям; уставшие модели отдыхают."""
        from google.genai import errors

        part = self.types.Part.from_bytes(data=video.read_bytes(), mime_type="video/mp4") if video else None
        conf = self.types.GenerateContentConfig(system_instruction=system, temperature=0.4,
                                                response_mime_type="application/json", response_schema=schema)
        # сначала лучшая модель на всех ключах, потом следующая (а не все модели первого ключа подряд)
        for m in self.cfg["gemini"]["models"]:
            for ci, client in enumerate(self.clients):
                key = f"{ci}:{m}"
                if time.monotonic() < self.rest.get(key, 0):
                    continue
                try:
                    r = client.models.generate_content(model=m, contents=[part, user] if part else [user], config=conf)
                    d = json.loads(r.text or "")
                    d["model"] = m
                    return d
                except errors.APIError as e:
                    code = getattr(e, "code", 0) or 0
                    daily = "PerDay" in str(e) or "limit: 0" in str(e) or (code == 429 and "minute" not in str(e).lower())
                    # перегрузка (503/504) на бесплатном тарифе держится долго — не тратим минуты на каждом куске
                    pause = 3 * 3600 if daily else (6 * 3600 if code in (400, 404) else (300 if code >= 500 else 120))
                    self.rest[key] = time.monotonic() + pause
                    log(f"   Gemini {m} (ключ {ci + 1}): HTTP {code} — отдыхает {pause // 60} мин")
                except (json.JSONDecodeError, ValueError) as e:
                    log(f"   Gemini {m}: кривой ответ ({type(e).__name__})")
                except Exception as e:  # таймаут, обрыв
                    self.rest[key] = time.monotonic() + 1200
                    log(f"   Gemini {m}: {type(e).__name__} — отдыхает 20 мин")
        return None

    def judge(self, video: Path, transcript: str, dur: float) -> dict | None:
        """Кусок стрима → решение (время — секунды от начала куска) или None, если все модели недоступны."""
        c = self.cfg
        order = str(c.get("_order") or "").strip()
        order = (f"\n\nЗАКАЗ АВТОРА (сейчас главное): найди момент — «{order}». Если в куске ТАКОГО нет — ok=false и "
                 f"score ≤ 4, даже если смешно.") if order else ""
        others = str(c.get("_others") or "")
        d = self._ask(video, c["judge_prompt"] + self._taste() + others + order, c["judge_user"].format(
            dur=f"{dur:.0f}", transcript=transcript or "(речи нет)"), SCHEMA)
        if d:
            fx = lambda t: fix_spelling(fix_letters(str(t)), c)
            for k in ("caption", "tiktok_desc", "youtube_title"):
                d[k] = fx(d.get(k, ""))
            d["hooks_alt"] = [fx(h) for h in d.get("hooks_alt", [])]
            for x in d.get("beats") or []:
                x["who"], x["what"] = fx(x.get("who", "")), fx(x.get("what", ""))
            for x in d.get("names") or []:
                x["name"] = fix_letters(str(x.get("name", "")))
        return d

    def review(self, video: Path) -> dict | None:
        """Готовый ролик глазами зрителя без контекста: понятно ли, есть ли завязка и развязка."""
        return self._ask(video, self.cfg["review_prompt"] + self._taste(), "Оцени этот ролик.", REVIEW)

    def _taste(self) -> str:
        seed = str(self.cfg.get("taste_seed") or "").strip() if self.cfg.get("_seed", True) else ""
        t = "\n".join(x for x in (seed,
                                   str(self.cfg.get("_taste") or "").strip()) if x)
        return ("\n\nВКУС АВТОРА КАНАЛА — выведен из его оценок готовых роликов, учитывай ОБЯЗАТЕЛЬНО (то, что ему "
                f"не нравится, — ok=false / низкая оценка):\n{t}") if t else ""

    def fix_words(self, video: Path, words: list) -> list | None:
        """Субтитры: Gemini слушает кусок и исправляет слова Whisper (суржик/укр/рус — как СКАЗАНО, без перевода),
        отмечает 1–2 ключевых слова в фразе. → [(слово, начало, конец, ключевое)] или None."""
        if not words:
            return []
        schema = {"type": "object", "properties": {"words": {"type": "array", "items": {"type": "object", "properties": {
            "i": {"type": "integer"}, "text": {"type": "string"}, "key": {"type": "boolean"}},
            "required": ["i", "text", "key"]}}}, "required": ["words"]}
        lst = "\n".join(f"{i}: {w}@{a:.2f}" for i, (w, a, _) in enumerate(words))
        r = self._ask(video, self.cfg["subs_prompt"], f"Слова Whisper (номер: слово@секунда от начала видео):\n{lst}",
                      schema)
        if not r:
            return None
        fixed = {}
        for x in r.get("words") or []:
            try:
                fixed[int(x["i"])] = (str(x.get("text", "")).strip(), bool(x.get("key")))
            except (KeyError, TypeError, ValueError):
                continue
        out = []
        for i, (w, a, b) in enumerate(words):
            t, k = fixed.get(i, (w, False))
            if t:
                out.append((fix_spelling(t, self.cfg), a, b, k))
        return out

    def ask_text(self, system: str, user: str, schema: dict, video: Path | None = None) -> dict | None:
        """Правка ролика по просьбе пользователя (текст + по возможности видео куска) → JSON по схеме."""
        d = self._ask(video, system, user, schema)
        if d:
            for k in ("caption", "tiktok_desc", "youtube_title", "title"):
                if isinstance(d.get(k), str):
                    d[k] = fix_spelling(fix_letters(d[k]), self.cfg)
        return d
