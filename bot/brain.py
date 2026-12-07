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


def _norm(w: str) -> str:
    """Для сравнения слов Whisper и Gemini: без регистра и знаков, укр/рус буквы сведены (і/и/ї → и, є/е/э → е)."""
    w = re.sub(r"[^\w]", "", w.lower())
    return w.translate(str.maketrans({"і": "и", "ї": "и", "ы": "и", "й": "и", "є": "е", "э": "е", "ё": "е", "ґ": "г",
                                      "ь": "", "ъ": ""}))


def align_words(lines: list, words: list, cfg: dict) -> list:
    """Фразы Gemini [{start, end, text, key}] + слова Whisper [(слово, с, по)] → [(слово, с, по, ключевое)].
    Слово Gemini берёт время похожего слова Whisper рядом (якорь); остальные — между якорями / по фразе."""
    from difflib import SequenceMatcher

    wn = [(_norm(w), a, b) for w, a, b in words]
    out = []
    used = -1
    for ln in sorted((x for x in lines if isinstance(x, dict)), key=lambda x: float(x.get("start") or 0)):
        try:
            s, e = float(ln["start"]), float(ln["end"])
        except (KeyError, TypeError, ValueError):
            continue
        toks = re.sub(r"[^\w*' -]", " ", str(ln.get("text", ""))).split()
        if not toks:
            continue
        e = max(e, s + 0.25 * len(toks))
        key = _norm(str(ln.get("key") or ""))
        tm: list = [None] * len(toks)
        wi: list = [None] * len(toks)  # номер слова Whisper-якоря
        first = used + 1  # слова Whisper этой фразы — не раньше, чем после якорей прошлой
        for i, t in enumerate(toks):  # якоря: похожее слово Whisper в окне фразы ±1,5 с, по порядку
            nt = _norm(t)
            best, bi = 0.0, None
            for j in range(used + 1, len(wn)):
                n, a, b = wn[j]
                if a > e + 1.5:
                    break
                if a < s - 1.5:
                    continue
                q = SequenceMatcher(None, nt, n).ratio() if nt and n else 0.0
                if q > best:
                    best, bi = q, j
            if bi is not None and (best >= 0.6 if min(len(nt), len(wn[bi][0])) > 3 else best == 1.0):  # короткие — точно
                tm[i], wi[i] = (wn[bi][1], wn[bi][2]), bi
                used = bi
        # повтор слова без своего якоря («як як») — заикание модели, а не речь: убираем
        keep = [i for i in range(len(toks)) if not (i and tm[i] is None and _norm(toks[i]) == _norm(toks[i - 1]))]
        toks, tm, wi = [toks[i] for i in keep], [tm[i] for i in keep], [wi[i] for i in keep]
        # фраза в основном совпала с Whisper (≥60% слов) — значит, он её расслышал: спорные слова МЕЖДУ совпадениями
        # берём у него (на чистой речи он точнее), а где Whisper провалил фразу (крик, хор) — слова Gemini
        if sum(x is not None for x in wi) >= 0.6 * len(toks):
            nt, ntm, nwi, i = [], [], [], 0
            while i < len(toks):
                if wi[i] is not None:
                    nt.append(toks[i]); ntm.append(tm[i]); nwi.append(wi[i]); i += 1
                    continue
                k = i
                while k < len(toks) and wi[k] is None:
                    k += 1
                j0 = wi[i - 1] if i > 0 else None
                j1 = wi[k] if k < len(toks) else None
                if j0 is None:  # начало фразы: слова Whisper до первого якоря, но в пределах фразы
                    gap = [j for j in range(first, j1) if wn[j][1] >= s - 0.5]
                elif j1 is None:  # конец фразы
                    gap = [j for j in range(j0 + 1, len(wn)) if wn[j][1] <= e + 0.3 and
                           (j == j0 + 1 or wn[j][1] - wn[j - 1][2] < 1.0)]
                    gap = gap[:2 * (k - i) + 1]
                else:
                    gap = list(range(j0 + 1, j1))
                if gap and len(gap) <= 2 * (k - i) + 1:
                    for j in gap:
                        nt.append(words[j][0]); ntm.append((words[j][1], words[j][2])); nwi.append(j)
                else:
                    nt += toks[i:k]; ntm += tm[i:k]; nwi += wi[i:k]
                i = k
            toks, tm, wi = nt, ntm, nwi
            toks = [x for x in (re.sub(r"[^\w*' -]", "", t) for t in toks)]
            keep = [i for i, t in enumerate(toks) if t.strip()]
            toks, tm, wi = [toks[i] for i in keep], [tm[i] for i in keep], [wi[i] for i in keep]
        # без якорей: время делим между соседними якорями (или по фразе) пропорционально длине слов
        i = 0
        while i < len(toks):
            if tm[i] is not None:
                i += 1
                continue
            k = i
            while k < len(toks) and tm[k] is None:
                k += 1
            lo = tm[i - 1][1] if i > 0 else (s if k == len(toks) or s < tm[k][0] - 0.1 else
                                             max(0.0, tm[k][0] - 0.25 * (k - i)))
            hi = tm[k][0] if k < len(toks) else max(lo + 0.2 * (k - i), e)
            tot = sum(len(x) for x in toks[i:k]) or 1
            cur = lo
            for q in range(i, k):
                d = (hi - lo) * len(toks[q]) / tot
                tm[q] = (cur, cur + d)
                cur += d
            i = k
        marked = False
        for t, (a, b) in zip(toks, tm):
            k = bool(key) and not marked and _norm(t) == key
            marked = marked or k
            out.append((fix_spelling(t, cfg), round(a, 2), round(max(b, a + 0.08), 2), k))
    return out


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
        # сначала лучшая модель на всех ключах, потом следующая (а не все модели первого ключа подряд).
        # 07.12: перегрузка (503) проходит за десятки секунд — раньше модель «отдыхала» 5 мин и бот простаивал
        # (14 раз за запуск); теперь отдых 45 с, и если все заняты ненадолго — ждём и пробуем ещё (до 3 кругов).
        for rnd in range(3):
            for m in self.cfg["gemini"]["models"]:
                for ci, client in enumerate(self.clients):
                    key = f"{ci}:{m}"
                    if time.monotonic() < self.rest.get(key, 0):
                        continue
                    try:
                        r = client.models.generate_content(model=m, contents=[part, user] if part else [user],
                                                           config=conf)
                        d = json.loads(r.text or "")
                        d["model"] = m
                        return d
                    except errors.APIError as e:
                        code = getattr(e, "code", 0) or 0
                        daily = "PerDay" in str(e) or "limit: 0" in str(e) or \
                            (code == 429 and "minute" not in str(e).lower())
                        # 400/401/403/404 — модель недоступна этому ключу: не стучимся часами
                        pause = 3 * 3600 if daily else (6 * 3600 if code in (400, 401, 403, 404) else
                                                        (45 if code >= 500 else 120))
                        self.rest[key] = time.monotonic() + pause
                        log(f"   Gemini {m} (ключ {ci + 1}): HTTP {code} — отдыхает "
                            f"{pause // 60} мин" if pause >= 120 else f"   Gemini {m} (ключ {ci + 1}): HTTP {code} — "
                            f"повторю через {pause} с")
                    except (json.JSONDecodeError, ValueError) as e:
                        log(f"   Gemini {m}: кривой ответ ({type(e).__name__})")
                    except Exception as e:  # таймаут, обрыв
                        self.rest[key] = time.monotonic() + 300
                        log(f"   Gemini {m}: {type(e).__name__} — отдыхает 5 мин")
            soon = [t for t in self.rest.values() if 0 < t - time.monotonic() <= 90]
            if not soon or rnd == 2:
                break
            time.sleep(max(1.0, min(soon) - time.monotonic() + 1))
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

    def fix_words(self, video: Path, words: list, context: str = "") -> list | None:
        """Субтитры (07.12): Gemini САМА слушает и записывает фразы с временем (как сказано: суржик/укр/рус, без
        перевода); слова Whisper — только «якоря» точного времени. Где Whisper ошибся или ничего не услышал (крик,
        хор), слово всё равно будет — время из фразы Gemini. → [(слово, начало, конец, ключевое)] или None."""
        schema = {"type": "object", "properties": {"lines": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"}, "text": {"type": "string"},
            "key": {"type": "string"}}, "required": ["start", "end", "text", "key"]}}}, "required": ["lines"]}
        lst = "\n".join(f"{w}@{a:.2f}" for w, a, _ in words) or "(Whisper ничего не услышал)"
        ctx = f"О чём кусок: {context}\n" if context else ""
        r = self._ask(video, self.cfg["subs_prompt"],
                      f"{ctx}Слова Whisper (слово@секунда от начала видео, могут быть с ошибками):\n{lst}", schema)
        if not r or not isinstance(r.get("lines"), list):
            return None
        return align_words(r["lines"], words, self.cfg)

    def ask_text(self, system: str, user: str, schema: dict, video: Path | None = None) -> dict | None:
        """Правка ролика по просьбе пользователя (текст + по возможности видео куска) → JSON по схеме."""
        d = self._ask(video, system, user, schema)
        if d:
            for k in ("caption", "tiktok_desc", "youtube_title", "title"):
                if isinstance(d.get(k), str):
                    d[k] = fix_spelling(fix_letters(d[k]), self.cfg)
        return d
