"""Whisper (faster-whisper): слова с таймкодами.
- fast: модель для отбора кандидатов (быстрая — их много), слова нужны Gemini и для резов по паузам;
- exact: точная модель только для готового ролика — от неё зависит пик мата в версии для YouTube."""
from __future__ import annotations

import re
from pathlib import Path

from .media import audio16k
from .util import log

PROMPT = ("Стрім, розмовна українська і російська, суржик, багато мату: бля, блять, блядь, нахуй, нахуя, похуй, "
          "хуйня, охуеть, ахуеть, нихуя, пиздець, пизда, спиздил, заебал, ебать, ёбаный, долбоёб, сука, сучара, мудак, "
          "гандон, підар, їбать, хуйло, Рево.")
_models: dict = {}


def model(cfg: dict, kind: str):
    w = cfg["whisper"]
    name = w["fast_model"] if kind == "fast" else w["exact_model"]
    if name not in _models:
        from faster_whisper import WhisperModel

        log(f"Whisper: загружаю модель {name}")
        _models[name] = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=int(w["threads"]))
    return _models[name]


def _groq(au, cfg: dict) -> list[tuple[str, float, float]] | None:
    """Распознавание в облаке Groq (whisper-large-v3: точнее и в десятки раз быстрее локального). Бесплатный ключ
    GROQ_API_KEY. Нет ключа или ошибка — None (тогда локальный Whisper)."""
    import io
    import os
    import wave

    import httpx
    import numpy as np

    key = os.getenv("GROQ_API_KEY")
    if not key:
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes((np.clip(au, -1, 1) * 32767).astype("<i2").tobytes())
    try:
        r = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions",
                       headers={"Authorization": f"Bearer {key}"},
                       data={"model": cfg["whisper"].get("groq_model", "whisper-large-v3"),
                             "response_format": "verbose_json", "timestamp_granularities[]": "word",
                             "prompt": PROMPT[:220], "temperature": "0"},
                       files={"file": ("a.wav", buf.getvalue(), "audio/wav")}, timeout=120)
        if r.status_code != 200:
            log(f"   Groq: HTTP {r.status_code} — беру локальный Whisper")
            return None
        j = r.json()
        if j.get("language") and str(j["language"]).lower()[:2] not in ("uk", "ru", "ук", "ру") and \
                str(j["language"]).lower() not in ("ukrainian", "russian"):
            log(f"   Groq: язык «{j['language']}» — беру локальный Whisper")
            return None
        return [(str(x["word"]).strip(), float(x["start"]), float(x["end"])) for x in j.get("words") or []
                if str(x.get("word", "")).strip()]
    except Exception as e:
        log(f"   Groq: {type(e).__name__} — беру локальный Whisper")
        return None


def words(path: Path, cfg: dict, kind: str = "fast", a: float | None = None,
          b: float | None = None) -> list[tuple[str, float, float]]:
    """[(слово, начало, конец)] от начала файла (или от a, если задан кусок a..b — тогда время сдвигается на a)."""
    au = audio16k(path, a, b)
    if not len(au):
        return []
    if kind == "exact":
        g = _groq(au, cfg)
        if g is not None:
            off = a or 0.0
            return drop_hallucinations([(w, round(s + off, 2), round(e + off, 2)) for w, s, e in g])
    beam = int(cfg["whisper"]["fast_beam"] if kind == "fast" else 5)
    m = model(cfg, kind)
    seg, info = m.transcribe(au, word_timestamps=True, beam_size=beam, initial_prompt=PROMPT,
                             vad_filter=kind == "fast", condition_on_previous_text=False)
    if info.language not in ("uk", "ru"):  # 30.11: язык определился как иврит → расшифровка-мусор
        probs = dict(info.all_language_probs or [])
        lang = "ru" if probs.get("ru", 0) > probs.get("uk", 0) else "uk"
        log(f"   Whisper: язык «{info.language}» — расшифровываю как {lang}")
        seg, _ = m.transcribe(au, word_timestamps=True, beam_size=beam, initial_prompt=PROMPT, language=lang,
                              vad_filter=kind == "fast", condition_on_previous_text=False)
    off = a or 0.0
    return drop_hallucinations([(w.word.strip(), round(w.start + off, 2), round(w.end + off, 2))
                                for s in seg for w in s.words if w.word.strip()])


# известные выдумки Whisper на шуме/музыке (титры из фильмов, на которых его учили) — в субтитры не пускаем
_HALLU = re.compile(r"редактор субтитров|корректор|субтитры (сделал|создавал|подготовил)|продолжение следует|"
                    r"dimatorzok|amara\.org|спасибо за просмотр|подписывайтесь на канал|дякую за перегляд", re.I)


def drop_hallucinations(ws: list[tuple[str, float, float]]) -> list[tuple[str, float, float]]:
    """Вырезать фразы-выдумки Whisper: ищем их в тексте и убираем слова, попавшие в найденный кусок."""
    text, spans = "", []
    for w, a, b in ws:
        spans.append((len(text), len(text) + len(w)))
        text += w + " "
    bad = [(m.start(), m.end()) for m in _HALLU.finditer(text)]
    if not bad:
        return ws
    # фраза-выдумка обычно занимает всю «реплику» — убираем слова от найденного места до конца этой реплики (до паузы 1 с)
    drop = set()
    for s0, e0 in bad:
        idx = [i for i, (x0, x1) in enumerate(spans) if x1 > s0 and x0 < e0]
        if not idx:
            continue
        i0, i1 = idx[0], idx[-1]
        while i0 > 0 and ws[i0][1] - ws[i0 - 1][2] < 1.0 and i0 > idx[0] - 3:
            i0 -= 1
        while i1 + 1 < len(ws) and ws[i1 + 1][1] - ws[i1][2] < 1.0 and i1 < idx[-1] + 4:
            i1 += 1
        drop |= set(range(i0, i1 + 1))
    return [w for i, w in enumerate(ws) if i not in drop]


def as_text(ws: list[tuple[str, float, float]]) -> str:
    return " ".join(f"{w}@{a:.1f}" for w, a, _ in ws)
