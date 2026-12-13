"""Kalatay Clips Bot: записи стримов на Kick → лучшие моменты → готовые нарезки в Telegram. Постоянный поток:
10 нарезок в день, сначала из новых записей, потом из старых (Kick отдаёт записи за ~месяц), с одной — не больше 5.

Запуск:
  python -m bot.main                  — как в GitHub Actions: работает ~5,5 ч, потом перезапуск
  python -m bot.main --vod ID --max 3 --no-send   — проверка на одной записи: ролики в out/, в Telegram не шлёт
Переменные: TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_ID, GEMINI_API_KEY (+GEMINI_API_KEY_2), LISTEN_MINUTES."""
from __future__ import annotations

import argparse
import re
from datetime import timedelta
import html
import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from . import bleep, compile, deliver, edit, fix, idea, kick, learn, moments, taste, telegram, transcribe, users, wish
from .brain import Brain, fix_letters, fix_spelling
from .media import loudness_track
from .state import LOCK, State
from .util import ROOT, Http, load_config, load_dotenv, log, push_state, utcnow

WORK, OUT = ROOT / "work", ROOT / "out"


def today(cfg: dict) -> str:
    return datetime.now(ZoneInfo(cfg["schedule"]["tz"])).strftime("%Y-%m-%d")


def signals(vod: dict, http: Http, cfg: dict) -> list[dict]:
    """Карта горячих моментов записи → кандидаты (запоминаются в state.json — следующий запуск не пересчитывает)."""
    t0 = time.monotonic()
    clips = kick.live_clips(http, cfg["channel"]["slug"], vod)
    log(f"   клипов зрителей во время эфира: {len(clips)}")
    db = loudness_track(kick.playlist(vod, "160p30"))
    log(f"   громкость: {len(db) / 3600:.1f} ч")
    msgs, laugh = kick.chat_track(vod, cfg["moments"]["chat_step"])
    log(f"   чат: {int(msgs.sum())} сообщений, «смех»: {int(laugh.sum())} ({(time.monotonic() - t0) / 60:.1f} мин на сигналы)")
    return moments.candidates(vod, clips, db, msgs, laugh, cfg)


def judge(vod: dict, c: dict, brain: Brain, cfg: dict) -> tuple[dict | None, list, Path | None]:
    """Отбор. Быстрый режим (moments.fast_select): лёгкий кусок 360p, Gemini сама слушает звук (без Whisper) —
    1080p и точные слова качаются потом, только для принятых (большинство кусков отбраковывается).
    → (решение, слова, файл куска). Решение кэшируется."""
    if cfg["moments"].get("fast_select"):
        lo = WORK / f"{vod['id']}_{int(c['a'])}_lo.mp4"
        kick.cut(vod, c["a"], c["b"], lo, "360p30")
        cache = lo.with_suffix(".judge.json")
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))["d"], [], lo
        t0 = time.monotonic()
        prx = edit.proxy(lo, WORK / f"{lo.stem}_360.mp4")
        d = brain.judge(prx, "(расшифровки нет — слушай звук сам; время — по видео)", edit.duration(lo))
        prx.unlink(missing_ok=True)
        log(f"   (Gemini {time.monotonic() - t0:.0f} с, без Whisper)")
        if d is not None:
            cache.write_text(json.dumps({"words": [], "d": d}, ensure_ascii=False), encoding="utf-8")
        return d, [], lo
    src = WORK / f"{vod['id']}_{int(c['a'])}.mp4"
    kick.cut(vod, c["a"], c["b"], src)
    cache = src.with_suffix(".judge.json")
    if cache.exists():
        saved = json.loads(cache.read_text(encoding="utf-8"))
        return saved["d"], [tuple(w) for w in saved["words"]], src
    t0 = time.monotonic()
    words = transcribe.words(src, cfg)
    t1 = time.monotonic()
    prx = edit.proxy(src, WORK / f"{src.stem}_360.mp4")
    d = brain.judge(prx, transcribe.as_text(words), edit.duration(src))
    prx.unlink(missing_ok=True)
    log(f"   (Whisper {t1 - t0:.0f} с, Gemini {time.monotonic() - t1:.0f} с)")
    if d is not None:
        cache.write_text(json.dumps({"words": words, "d": d}, ensure_ascii=False), encoding="utf-8")
    return d, words, src


def _lag(lo: Path, hi: Path) -> float:
    """На сколько секунд кусок 1080p сдвинут относительно 360p (HLS режется по ключевым кадрам, у качеств они
    разные — бывает до 10 с). По огибающей громкости: t_hi = t_lo + lag."""
    from .media import audio16k

    def env(p: Path) -> np.ndarray:
        a = audio16k(p)
        n = len(a) // 160
        e = np.sqrt((a[: n * 160].reshape(n, 160) ** 2).mean(axis=1) + 1e-9)  # 10 мс
        return (np.log(e) - np.log(e).mean()) / (np.log(e).std() + 1e-6)
    x, y = env(lo), env(hi)
    best, lag = -1e9, 0
    for k in range(-2000, 2001, 2):  # ±20 с
        if k >= 0:
            m = min(len(x), len(y) - k)
            v = float(np.dot(x[:m], y[k:k + m])) / max(m, 1) if m > 300 else -1e9
        else:
            m = min(len(x) + k, len(y))
            v = float(np.dot(x[-k:-k + m], y[:m])) / max(m, 1) if m > 300 else -1e9
        if v > best:
            best, lag = v, k
    return lag / 100.0


def shift_d(d: dict, s: float) -> dict:
    """Все времена решения Gemini сдвинуть на s секунд (переход с куска 360p на кусок 1080p)."""
    d = json.loads(json.dumps(d))
    span = lambda x: dict(x, start=float(x["start"]) + s, end=float(x["end"]) + s)
    for k in ("story", "camera", "dark", "curses", "beats", "react"):
        d[k] = [span(x) for x in d.get(k) or [] if "start" in x and "end" in x]
    if d.get("hook"):
        d["hook"] = span(d["hook"])
    if isinstance(d.get("hook2"), dict) and "start" in d["hook2"]:
        d["hook2"] = span(d["hook2"])
    for k in ("zoom_at", "setup_at", "punch_at", "split_at"):
        if isinstance(d.get(k), (int, float)) and d[k]:
            d[k] = float(d[k]) + s
    d["names"] = [dict(x, at=float(x.get("at", 0)) + s) for x in d.get("names") or []]
    return d


def upgrade(vod: dict, c: dict, d: dict, lo: Path, cfg: dict):
    """Принятый кусок: скачать 1080p чуть шире, совместить время с 360p, точные слова. → (c, d, слова, файл)."""
    pad = 12.0
    c2 = dict(c, a=max(0.0, c["a"] - pad), b=c["b"] + pad)
    if not lo.exists() or lo.stat().st_size < 10_000:  # 360p успели удалить — скачать снова
        kick.cut(vod, c["a"], c["b"], lo, "360p30")
    hi = WORK / f"{vod['id']}_{int(c2['a'])}_hi.mp4"
    kick.cut(vod, c2["a"], c2["b"], hi)
    lag = _lag(lo, hi)
    d2 = shift_d(d, lag)
    st = [x for x in d2.get("story") or []] + ([d2["hook"]] if d2.get("hook") else [])
    a = max(0.0, min(float(x["start"]) for x in st) - 3) if st else 0.0
    b = max(float(x["end"]) for x in st) + 3 if st else edit.duration(hi)
    words = transcribe.words(hi, cfg, "exact", a=a, b=b)
    log(f"   1080p: сдвиг {lag:+.2f} с, точных слов {len(words)}")
    return c2, d2, words, hi


def split_series(d: dict, win_dur: float) -> tuple[dict, dict] | None:
    """Длинная история (45–80 с) → часть 1 (завязка до клиффхэнгера) и часть 2 (хук = конец части 1, потом
    развязка). None — не серия."""
    st = sorted((float(x["start"]), float(x["end"])) for x in d.get("story", []))
    if not d.get("series") or not st:
        return None
    s0, e0, sp = max(0.0, st[0][0]), min(win_dur, st[-1][1]), float(d.get("split_at") or 0)
    if not (40 <= e0 - s0 <= 82 and s0 + 18 <= sp <= e0 - 18):
        return None
    d1 = dict(d, story=[{"start": s0, "end": sp}], punch_at=None, zoom_at=None)
    d2 = dict(d, story=[{"start": sp, "end": e0}], setup_at=None, hook={"start": max(s0, sp - 2.4), "end": sp},
              hook_outside=True)
    return d1, d2


def make(vod: dict, c: dict, d: dict, words: list, src: Path, brain: Brain, state: State, cfg: dict,
         n: int) -> list[dict]:
    """Обычная история → 1 ролик; длинная (series) → 2 ролика «часть 1 / часть 2». [] — не годится."""
    dur = edit.duration(src)
    parts = split_series(d, dur)
    if parts:
        log(f"   📺 серия из 2 частей (клиффхэнгер на {d['split_at']:.0f} с)")
        p1 = make_one(vod, c, parts[0], words, src, brain, state, cfg, "1", d["caption"].upper(),
                      "ПРОДОЛЖЕНИЕ — ЧАСТЬ 2", "part1")
        if p1:
            p2 = make_one(vod, c, parts[1], words, src, brain, state, cfg, "2", "ЧАСТЬ 2: " + d["caption"].upper(),
                          "", "none")
            if p2:
                p1["label"], p2["label"] = "Часть 1/2", "Часть 2/2"
                return [p1, p2]
            for f in p1["files"].values():
                f.unlink(missing_ok=True)
        log("   серия не собралась — пробую как обычную историю")
        d = dict(d, series=False)
    r = make_one(vod, c, d, words, src, brain, state, cfg, "", d["caption"].upper(), "", "full")
    return [r] if r else []


def make_one(vod: dict, c: dict, d: dict, words: list, src: Path, brain: Brain, state: State, cfg: dict,
             tag: str, caption: str, end_text: str, check: str) -> dict | None:
    """План → монтаж → проверка готового ролика глазами зрителя → 3 версии с баннерами. None — не годится.
    check: full — всё (понятно, завязка, развязка, концовка); part1 — понятно и есть завязка; none — без проверки."""
    s = cfg["schedule"]
    if cfg["edit"].get("loud_hook") and d.get("hook") and d.get("story") and tag != "2":
        try:  # первая секунда — самый громкий момент (крик/взрыв), если хук Gemini заметно тише
            sa = min(float(x["start"]) for x in d["story"])
            sb = max(float(x["end"]) for x in d["story"])
            tpk, dbk = edit.loud_peak(src, sa, sb)
            _, dbh = edit.loud_peak(src, float(d["hook"]["start"]), float(d["hook"]["end"]))
            if dbk - dbh >= 4 and sa + 1 <= tpk:
                log(f"   📢 хук → самый громкий момент ({tpk - sa:.1f} с истории, +{dbk - dbh:.0f} дБ к хуку Gemini)")
                d = dict(d, hook={"start": max(sa, tpk - 0.5), "end": min(sb, tpk + 2.0)})
        except Exception as e:
            log(f"   громкий хук: {type(e).__name__}")
    p = edit.plan(d, words, cfg, edit.duration(src))
    if not p:
        log("   ⏭ не собрать 15–25 с из выбранных отрезков")
        return None
    segs = edit._segments(p)
    a_abs, b_abs = c["a"] + p["story"][0][0], c["a"] + p["story"][-1][1]
    text = " ".join(w for w, ws, _ in words if any(a - 0.1 <= ws <= b for a, b in segs))
    why = state.repeat(vod["id"], a_abs, b_abs, text)
    if why and tag != "2":  # часть 2 — продолжение той же сцены, это не повтор
        log(f"   ⏭ повтор: {why}")
        return None
    base = f"{vod['start']:%m%d}_{int(c['a'])}{'_p' + tag if tag else ''}"
    # точные слова (Whisper medium) — и для субтитров под голос, и для пика мата
    exact = words if c.get("_exact") else transcribe.words(src, cfg, "exact", a=max(0.0, min(x for x, _ in segs) - 0.5),
                                                           b=max(y for _, y in segs) + 0.5)
    if cfg["edit"].get("subtitles") and exact:  # субтитры: слова Whisper правит Gemini, которая слышит звук
        prx = edit.proxy(src, WORK / f"{base}_subs_360.mp4")
        fixed = brain.fix_words(prx, exact, str(d.get("gist") or d.get("why") or ""))
        prx.unlink(missing_ok=True)
        if fixed:
            exact = fixed
            log(f"   🔤 субтитры: Gemini поправила {len(fixed)} слов")
    frame = d.get("framing")
    lay = edit.layout(src, max(0.0, min(x for x, _ in segs)), max(y for _, y in segs)) \
        if cfg["edit"].get("split") else None  # окно вебки на стриме нашлось само — значит, показан экран/игра
    if cfg["edit"].get("split") and (d.get("layout") == "screen" or lay):  # экран + окошко камеры → «камера + экран»
        frame = {"mode": "split", "x": (frame or {}).get("x", 0.66)}
        log(f"   🎮 «вебка + игра»: вебка {lay['cam'] if lay else 'по умолчанию'}, "
            f"игра {lay['game'] if lay else 'весь экран'}{', вебок: ' + str(len(lay['cams'])) if lay else ''}")
    # стиль панчлайна — каждый ролик по-своему; два одинаковых подряд не делаем
    style = str(d.get("style") or "punch")
    if style == "freeze":  # 13.12: стоп-кадр (серый + наезд) автору не нужен — только по его просьбе в правке
        style = "punch"
    last = state.flags.get("styles", [])[-2:]
    if len(last) == 2 and last[0] == last[1] == style:
        style = next(x for x in ("replay", "punch", "clean") if x != style)
    dur = edit.duration(src)

    def rend(p, caption, frame):
        """Монтаж со всем: камера, вебка+игра, мрачные моменты, реакции, стиль панчлайна."""
        pr = p if style == "punch" or check == "part1" else dict(p, zoom_src=None)  # удар зума — только в «punch»
        out = edit.render(src, pr, caption, WORK / f"{base}_main.mp4", cfg, end_text=end_text,
                          names=bool(cfg["formats"].get("names")), frame=frame,
                          shots=None if (frame or {}).get("mode") == "split" else edit.shots_of(d, dur),
                          words=exact, dark=d.get("dark") if cfg["edit"].get("dark", True) else None,
                          react=d.get("react"))
        if (frame or {}).get("mode") != "split" and (cfg["edit"].get("default_mode") == "follow" or
                                                     (frame or {}).get("mode") in ("follow", "close", "faces")):
            fr = edit.face_ratio(out)  # камера ведёт лицо или «висит» на пустоте?
            if fr < float(cfg["edit"].get("face_min", 0.6)):
                log(f"   🎥 лицо в кадре только {fr:.0%} — переделываю общим планом")
                frame = {"mode": "wide", "x": 0.5}
                out = edit.render(src, pr, caption, WORK / f"{base}_main.mp4", cfg, end_text=end_text,
                                  names=bool(cfg["formats"].get("names")), frame=frame, shots=None,
                                  words=exact, dark=d.get("dark") if cfg["edit"].get("dark", True) else None,
                                  react=d.get("react"))
            else:
                log(f"   🎥 лицо в кадре {fr:.0%}")
        tp = edit.timeline_map(p, float(cfg["edit"]["speed"]))(p["zoom_src"]) if p.get("zoom_src") else None
        sty = edit.stylize(out, style if check != "part1" else "punch", tp, cfg)
        if sty:
            log(f"   🎞 стиль панчлайна: {style} (+{sty['add']:.1f} с)")
        return out, sty, frame

    main, sty, frame = rend(p, caption, frame)
    rv = None
    for attempt in range(2 if cfg["schedule"].get("improve", True) and check == "full" else 1):
        if check == "none":
            break
        prx = edit.proxy(main, WORK / f"{base}_main_360.mp4")
        rv = brain.review(prx)
        for _ in range(3):  # Gemini перегружена — ролик уже смонтирован, жалко выбрасывать: ещё пара попыток
            if rv is not None:
                break
            log("   ⏳ проверка зрителем не ответила — повторю через 2 мин")
            time.sleep(120)
            brain.rest = {k: v for k, v in brain.rest.items() if v - time.monotonic() > 3600}  # короткие паузы — сброс
            rv = brain.review(prx)
        prx.unlink(missing_ok=True)
        if rv is None:
            break
        if check == "part1":
            ok = rv["clear"] and rv["has_setup"] and rv["score"] >= s["min_review"] - 1
        elif cfg.get("_live"):  # эфир: свежесть важнее — понятно, есть развязка, оценка от 6
            ok = rv["clear"] and rv["has_punch"] and rv["score"] >= s["min_review"] - 1
        else:
            ok = rv["clear"] and rv["has_setup"] and rv["has_punch"] and rv["ends_well"] and \
                rv.get("framing_ok", True) and rv.get("point", True) and rv.get("taste_ok", True) and \
                rv["score"] >= s["min_review"]
        pn = rv.get("panel") or []
        stay = sum(1 for x in pn if float(x.get("swipe_at", 0) or 0) < 0)
        need = max(1, min(len(pn), int(s.get("panel_min", 3)))) if len(pn) >= 3 else 0
        if cfg.get("_live"):
            need = min(need, 2)
        if check != "part1" and need:
            ok = ok and stay >= need
            log(f"   🧑‍🤝‍🧑 комиссия ({stay}/{len(pn)} досмотрели): " + "; ".join(
                f"{x.get('who', '')[:10]}: " + ("досмотрел" if float(x.get('swipe_at', 0) or 0) < 0
                                                 else f"ушёл на {x.get('swipe_at')} с") +
                (" 👍" if x.get("like") else "") + (" ↗" if x.get("share") else "") +
                (f" ({str(x.get('fix'))[:50]})" if x.get("fix") else "") for x in pn))
        log(f"   👀 проверка зрителем: {rv['score']}/10, понятно={rv['clear']}, завязка={rv['has_setup']}, "
            f"развязка={rv['has_punch']}, концовка={rv['ends_well']}, кадр={rv.get('framing_ok')}, суть={rv.get('point')}, вкус={rv.get('taste_ok')} | «{str(rv.get('retell', ''))[:80]}» — {rv['problem'][:90]}")
        if ok:
            break
        req = str(rv.get("fix_request") or "").strip()
        if attempt == 0 and req and rv["score"] >= s["min_review"] - 3 and rv.get("point", True):
            # зрители сказали, что поправить, — монтажёр (Gemini) переделывает из того же куска, комиссия смотрит снова
            log(f"   🔧 комиссия просит: «{req[:120]}» — переделываю")
            try:
                prx = edit.proxy(src, WORK / f"{base}_src_360.mp4")
                cur = {k: d.get(k) for k in ("caption", "hooks_alt", "hook", "story", "zoom_at", "framing",
                                              "tiktok_desc", "youtube_title")}
                cur["camera"] = d.get("camera") or []
                e = fix._ask(brain, cfg, req, cur, transcribe.as_text([w[:3] for w in exact]), dur, prx)
                prx.unlink(missing_ok=True)
                if e:
                    d2 = fix.apply(d, e, dur)
                    p2 = edit.plan(d2, [w[:3] for w in exact], cfg, dur)
                    if p2:
                        d.update(d2)
                        p, segs = p2, edit._segments(p2)
                        a_abs, b_abs = c["a"] + p["story"][0][0], c["a"] + p["story"][-1][1]
                        text = " ".join(w for w, ws, _ in words if any(a - 0.1 <= ws <= b for a, b in segs))
                        if d2.get("caption") and d2["caption"] != cur["caption"]:
                            caption = fix_spelling(fix_letters(d2["caption"]), cfg).upper()
                        main.unlink(missing_ok=True)
                        main, sty, frame = rend(p, caption, frame)
                        continue
            except Exception as ex:
                log(f"   переделка не вышла: {type(ex).__name__}: {ex}")
        break
    if check != "none" and rv is None:  # все модели заняты: без проверки не отправляем (раньше уходило как есть)
        log("   ⏭ проверка зрителем не ответила — ролик не шлю непроверенным")
        main.unlink(missing_ok=True)
        return None
    if rv:
        if not ok:
            main.unlink(missing_ok=True)
            return None
        fixcap = str(rv.get("caption_fix") or "").strip()
        if rv.get("caption_ok") is False and 2 <= len(fixcap.split()) <= 9:  # надпись врёт — перемонтировать с честной
            log(f"   ✍️ надпись не про ролик — меняю на «{fixcap}»")
            caption = fix_spelling(fix_letters(fixcap), cfg).upper()
            d["caption"] = caption
            main.unlink(missing_ok=True)
            main, sty, frame = rend(p, caption, frame)
        d["_panel"] = rv.get("panel") or []  # комиссию — в подпись ролика (видно, что оценка работает)
    state.flags["styles"] = (state.flags.get("styles", []) + [style])[-6:]
    d["style"] = style
    # пик мата — точным Whisper и только по кускам, что вошли в ролик
    beeps = edit.shift_beeps(edit.bleeps(p, [w[:3] for w in exact] + edit.curse_words(d), cfg), sty)
    prof = users.profile(state, cfg, deliver.FOR)
    files = edit.versions(main, beeps, cfg, base, prof["banner"])
    if prof.get("raw"):  # исходник без монтажа: от начала истории до конца (с запасом), как было на стриме
        try:
            ra, rb = min(min(x for x, _ in segs), p["story"][0][0]) - 0.5, max(y for _, y in segs) + 0.5
            files["raw"] = edit.raw_clip(src, ra, rb, OUT / f"{base}_raw.mp4", cfg)
        except Exception as e:
            log(f"   исходник не вышел: {e}")
    main.unlink(missing_ok=True)
    recipe = {"type": "story", "to": deliver.FOR, "vod": vod["id"], "a": c["a"], "b": c["b"], "caption": caption,
              "live": bool(vod.get("live")),
              "end_text": end_text,
              "prefix": "ЧАСТЬ 2: " if tag == "2" else "", "cand": {"source": c["source"], "signal": c["signal"]},
              "d": {k: v for k, v in d.items() if k != "beats"}}
    return {"files": files, "beeps": beeps, "a_abs": a_abs, "b_abs": b_abs, "text": text, "review": rv,
            "recipe": recipe}


def process(vod: dict, http: Http, brain: Brain, state: State, cfg: dict, quota: int, send: bool) -> tuple[int, bool]:
    """Разобрать запись (с того места, где остановились), сделать до quota нарезок.
    → (сколько сделано, все модели Gemini устали)."""
    if send and users.paused(state, users.OWNER) and idle(state, cfg):
        return 0, True  # ⏸ пауза: ролики сейчас никому не нужны
    key = str(vod["id"])
    st = state.vods.setdefault(key, {"title": vod["title"][:80], "next": 0, "sent": 0, "done": False})
    per_vod = int(cfg["schedule"]["per_vod"]) + (4 if st.get("pass2") else 0)
    mo = cfg["moments"]
    boost = bool(vod.get("live")) and st["sent"] < int(mo.get("live_min", 5))  # эфир идёт, нарезок с него мало
    if vod.get("live"):
        per_vod = max(per_vod, int(mo.get("live_max", 10)))
    ms = int(mo.get("live_min_score", 7)) if boost else int(cfg["schedule"]["min_score"])
    cfg["_live"] = boost
    log(f"🎬 «{vod['title'][:70]}» ({vod['start']:%d.%m}, {vod['duration'] / 3600:.1f} ч) — уже сделано {st['sent']}")
    deliver.DOING = f"ищу моменты в «{vod['title'][:60]}» ({vod['start']:%d.%m})"
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    if "cands" not in st and vod.get("clip"):  # клип зрителей — сам по себе один момент
        st["cands"] = [{"a": 0.0, "b": float(vod["duration"]), "peak": float(vod["duration"]) / 2,
                        "score": float(vod.get("views", 0)), "source": "клип зрителей",
                        "signal": f"{vod.get('views', 0)} просмотров у клипа"}]
        state.save()
    if "cands" not in st:
        st["cands"] = signals(vod, http, cfg)
        st["scanned"] = time.time()
        state.save()
    elif vod.get("live") and time.time() - st.get("scanned", 0) > 60 * float(mo.get("live_rescan_min", 10)):
        gap = float(mo.get("live_gap", cfg["moments"]["min_gap"]))  # эфир идёт: новые моменты каждые 10 мин
        new = [c for c in signals(vod, http, cfg) if all(abs(c["peak"] - o["peak"]) >= gap for o in st["cands"])]
        st["cands"] += new
        st["scanned"] = time.time()
        log(f"   🔴 эфир идёт: +{len(new)} новых моментов")
        state.save()
    if st.get("more"):  # второй проход: ещё моменты поглубже (кроме уже просмотренных)
        st.pop("more")
        more = signals(vod, http, dict(cfg, moments=dict(cfg["moments"], max_candidates=25)))
        gap = float(cfg["moments"]["min_gap"])
        new = [c for c in more if all(abs(c["peak"] - o["peak"]) >= gap for o in st["cands"])]
        st["cands"] = st["cands"] + new
        log(f"   второй проход: +{len(new)} моментов")
        state.save()
    cands = st["cands"]
    made = 0
    while st["next"] < len(cands) and made < quota and st["sent"] < per_vod:
        tick()  # между кусками: не пора ли утреннюю пачку, нет ли просьб о правке
        if send and idle(state, cfg):
            log("   ⏸ пауза — останавливаю поиск моментов")
            cfg["_live"] = False
            state.save()
            return made, True
        if send:  # кому достанется ролик из этого куска: у кого больше не хватает (у каждого свой вкус)
            deliver.FOR = users.target(state, cfg, deliver.queue_mode(cfg), today(cfg)) or users.OWNER
            cfg["_taste"], cfg["_seed"] = taste.prompt(state, deliver.FOR), deliver.FOR == users.OWNER
            cfg["edit"]["_mark"] = cfg["edit"].get("watermark", "") if deliver.FOR == users.OWNER else                 state.members.get(deliver.FOR, {}).get("watermark", "")  # знак — у каждого свой
            od = state.flags.get("order") or {}
            cfg["_order"] = od.get("text", "") if deliver.FOR == users.OWNER else ""
            if od:
                od["tried"] = od.get("tried", 0) + 1
                if od["tried"] > int(cfg["schedule"].get("order_tries", 40)):
                    telegram.message(f"🔎 Не нашёл «{od['text']}» за {od['tried'] - 1} кусков. Попробуй описать иначе.")
                    state.flags.pop("order", None)
                    cfg["_order"] = ""
        c = cands[st["next"]]
        log(f"🔎 [{st['next'] + 1}/{len(cands)}] {telegram.hms(c['a'])}–{telegram.hms(c['b'])} ({c['signal']})")
        try:
            ahead = int(cfg["moments"].get("parallel", 1))
            for k in range(st["next"], min(len(cands), st["next"] + ahead)):  # пока ждём Gemini — следующие куски
                if (vod["id"], k) not in _FUT:
                    _FUT[(vod["id"], k)] = _POOL.submit(judge, vod, cands[k], brain, cfg)
            d, words, src = _FUT.pop((vod["id"], st["next"])).result()
        except PermissionError as e:
            telegram.message(f"⚠️ {e}: «{vod['title'][:60]}»") if send else None
            st["done"] = True
            break
        except Exception as e:
            log(f"   ⏭ не скачал/не разобрал: {e}")
            st["next"] += 1
            continue
        if d is None:
            log("   ⛔ все модели Gemini отдыхают — продолжу позже")
            deliver.DOING = "Gemini (бесплатный лимит) устала — продолжу через несколько минут"
            if send and not getattr(brain, "warned", False):
                brain.warned = True
                telegram.message("⛔ все модели Gemini упёрлись в лимиты — продолжу, когда отдохнут")
            state.save()
            return made, True
        st["next"] += 1
        log(f"   → {d['score']}/10 [{d['model']}] «{d['caption']}» кадр={(d.get('framing') or {}).get('mode')} "
            f"— {d['why'][:110]}")
        nb = state.add_beats(vod["id"], c["a"], c["b"], d.get("beats") or [])
        if nb:
            log(f"   🧺 в копилку подборок: +{nb} (всего {len(state.beats)})")
        if d["ok"] and d["score"] >= ms and cfg["moments"].get("fast_select"):
            stt = [(float(x["start"]), float(x["end"])) for x in d.get("story") or []]
            why = state.repeat(vod["id"], c["a"] + min(x for x, _ in stt), c["a"] + max(y for _, y in stt),
                               d.get("gist", "")) if stt else ""
            if why:  # повтор видно сразу — не качаем 1080p и не гоняем Whisper зря
                log(f"   ⏭ повтор (до скачивания): {why}")
                d = dict(d, ok=False)
            e_ = cfg["edit"]
            length = sum(y - x for x, y in stt) / float(e_["speed"])
            if d.get("score", 0) >= 9 and length > float(e_["max_video"]):  # очень сильный момент — можно до минуты
                d["_max"] = float(e_.get("max_strong", 60))
            if not why and stt and not d.get("series") and \
                    length > float(d.get("_max") or float(e_["max_video"]) * float(e_.get("max_over", 1.5))):
                log(f"   ⏭ история {length:.0f} с — слишком длинная (до скачивания)")
                d = dict(d, ok=False)
        if d["ok"] and d["score"] >= ms and cfg["moments"].get("fast_select"):
            try:  # принят → 1080p, совместить время, точные слова
                lo = src
                c, d, words, src = upgrade(vod, c, d, lo, cfg)
                c["_exact"] = True
                lo.unlink(missing_ok=True)
            except Exception as e:
                log(f"   ⏭ не скачал 1080p: {e}")
                d = dict(d, ok=False)
        if d["ok"] and d["score"] >= ms:
            try:
                pieces = make(vod, c, d, words, src, brain, state, cfg, st["sent"] + 1)
            except Exception as e:
                log(f"   ⚠️ монтаж не удался: {e}")
                if send:
                    telegram.message(f"⚠️ монтаж не удался ({type(e).__name__}): {html.escape(str(e)[:300])}")
                pieces = []
            for r in pieces:
                caps = telegram.captions(d, c, vod, r["beeps"], r["a_abs"], cfg)
                rv_ = r.get("review") or {}
                stay_ = sum(1 for x in rv_.get("panel") or [] if float(x.get("swipe_at", 0) or 0) < 0)
                if rv_ and (rv_.get("score", 0) >= 8 or stay_ >= 4):  # сильный — в прайм-тайм
                    caps = [f"⭐ <b>Сильный ролик</b> — выложи в прайм-тайм 18:00–21:00\n{x}" for x in caps]
                if vod.get("live"):  # свежак: стрим ещё не закончился — выкладывать первым
                    caps = [f"🔴 <b>Стрим ещё идёт</b> — момент из эфира, выкладывай первым\n{x}" for x in caps]
                if r.get("label"):
                    caps = [f"📺 <b>{r['label']}</b>\n{x}" for x in caps]
                f = r["files"]
                if not deliver.ship(state, cfg, f, caps, d["caption"], r["recipe"], send, r.get("label", "")):
                    log("   ⚠️ Telegram не принял альбом")
                    break
                if state.flags.get("order") and cfg.get("_order"):
                    log(f"   🔎 заказ выполнен: «{state.flags['order']['text']}»")
                    state.flags.pop("order", None)
                    cfg["_order"] = ""
                made += 1
                st["sent"] += 1
                if not deliver.daytime(cfg) and deliver.morning(cfg):
                    pass  # ночной ролик — в утреннюю пачку, дневной лимит не трогает
                elif deliver.FOR == users.OWNER:
                    state.daily[today(cfg)] = state.daily.get(today(cfg), 0) + 1
                else:
                    dd = state.members[deliver.FOR].setdefault("daily", {})
                    dd[today(cfg)] = dd.get(today(cfg), 0) + 1
                state.remember(vod["id"], r["a_abs"], r["b_abs"], r["text"], d["caption"],
                               "series" if r.get("label") else "story")
                log(f"   ✅ {'отправлено' if send else 'готово (в Telegram не шлю)'}: «{d['caption']}» "
                    f"{r.get('label', '')}")
                if send:
                    for x in f.values():
                        x.unlink(missing_ok=True)
        src.unlink(missing_ok=True)
        state.save()
    cfg["_live"] = False
    if (st["next"] >= len(cands) or st["sent"] >= per_vod) and not vod.get("live"):
        st["done"] = True
        log(f"   запись разобрана: нарезок {st['sent']}")
    state.save()
    return made, False


def comp(http: Http, state: State, cfg: dict, send: bool, force: bool = False) -> int:
    """Подборка «ТОП-5» или «… CORE:» (чередуем), когда пора: не больше comp_per_day в день и после comp_every
    историй. → 1, если отправлена."""
    f, day = cfg["formats"], today(cfg)
    if send and not force and users.paused(state, users.OWNER):
        return 0
    c = state.comp
    if c.get("day") != day:
        c.update(day=day, n=0)
    if not force and (c["n"] >= int(f["comp_per_day"]) or c.get("since", 0) < int(f["comp_every"])):
        return 0
    if send and not force and users.need(state, cfg, users.OWNER, deliver.queue_mode(cfg), day) <= 0:
        return 0  # подборки (с баннером) — хозяину; ему уже хватает
    deliver.FOR = users.OWNER
    vods = {v["id"]: v for v in kick.vods(http, cfg["channel"]["slug"])}
    order = {"top": ["top3", "core", "top"], "top3": ["core", "top", "top3"]}.get(c.get("last_kind"), ["top", "top3", "core"])
    for kind in order:
        r = compile.pick(state, vods, cfg, kind)
        if r:
            break
    else:
        log(f"🧺 для подборки пока мало моментов в копилке ({len(state.beats)}) — коплю дальше")
        return 0
    title, sel = r
    log(f"🎞 подборка «{title}»: " + ", ".join(f"{vods[b['vod']]['start']:%d.%m} {b['who']}" for b in sel))
    try:  # сначала монтаж — комиссия смотрит, только потом баннеры
        main, beeps, srcs = compile.build_main(title, sel, vods, cfg)
        prx = edit.proxy(main, WORK / "comp_review_360.mp4")
        rv = CTX["brain"].review(prx) if CTX.get("brain") else None
        prx.unlink(missing_ok=True)
        stay = sum(1 for x in (rv or {}).get("panel") or [] if float(x.get("swipe_at", 0) or 0) < 0)
        if rv:
            log(f"   🧑‍🤝‍🧑 комиссия подборки: {stay}/{len(rv.get('panel') or [])} досмотрели, {rv['score']}/10 — "
                f"{rv['problem'][:90]}")
        if not rv or rv["score"] < int(cfg["schedule"]["min_review"]) or stay < int(cfg["schedule"].get("panel_min", 3)):
            for b in sel:  # слабые/непонятные моменты — реже в следующие подборки
                b["power"] = int(b["power"]) - 2
            main.unlink(missing_ok=True)
            c["since"] = 0
            log("   ⏭ подборка не прошла комиссию — соберу другую позже")
            return 0
        files = edit.versions(main, beeps, cfg, f"comp_{sel[-1]['vod']}_{int(sel[-1]['wa'] + sel[-1]['s'])}",
                              bool(cfg["formats"].get("banner", True)))
        main.unlink(missing_ok=True)
        for x in set(srcs):
            x.unlink(missing_ok=True)
        res = {"files": files, "beeps": beeps}
    except Exception as e:
        log(f"   ⚠️ подборка не собралась: {e}")
        if send:
            telegram.message(f"⚠️ подборка не собралась ({type(e).__name__}): {html.escape(str(e)[:300])}")
        c["since"] = 0  # не долбить ту же подборку каждый раз
        return 0
    caps = compile.captions(title, sel, vods, res["beeps"], cfg)
    fl = res["files"]
    recipe = {"type": "comp", "to": users.OWNER, "title": title, "sel": [dict(b) for b in sel]}
    if not deliver.ship(state, cfg, fl, caps, title, recipe, send):
        return 0
    for b in sel:
        state.remember(b["vod"], b["wa"] + b.get("cs", b["s"]), b["wa"] + b.get("ce", b["e"]), "", title, "beat")
    c.update(n=c["n"] + 1, since=0, last_kind=kind)
    state.daily[day] = state.daily.get(day, 0) + 1
    log(f"   ✅ {'отправлено' if send else 'готово (в Telegram не шлю)'}: подборка «{title}»")
    if send:
        for x in fl.values():
            x.unlink(missing_ok=True)
    state.save()
    return 1


def rotation(todo: list[dict], state: State, cfg: dict) -> list[dict]:
    """Порядок записей для СЛЕДУЮЩЕЙ нарезки. Чередуем: новый стрим → другой → новый → ещё старее → новый → ...
    (подряд с одного стрима TikTok считает неуникальным). Один день = один стрим, даже если запись из кусков.
    Старые идём от свежих к старым; дни последних N нарезок — в конец очереди."""
    if not todo:
        return []
    s = cfg["schedule"]
    day = {v["id"]: v["start"].date() for v in todo}
    newest = max(day.values())
    new = [v for v in todo if day[v["id"]] == newest]
    recent = [u["vod"] for u in state.used[-int(s.get("rotate", 6)):]]
    busy = {day[i] for i in recent if i in day} | {newest}
    first, last = [], []
    for v in sorted((v for v in todo if day[v["id"]] != newest), key=lambda v: v["start"], reverse=True):
        (last if day[v["id"]] in busy else first).append(v)
        busy.add(day[v["id"]])
    last_was_new = bool(state.used) and day.get(state.used[-1]["vod"]) == newest
    fresh = max(v["start"] for v in todo) > utcnow() - timedelta(hours=36)
    if fresh:  # свежесть важнее всего: кто первым выложил момент со стрима — тот и собрал просмотры
        return new + first + last
    return first + new + last if last_was_new else new + first + last


from concurrent.futures import ThreadPoolExecutor  # noqa: E402

_POOL = ThreadPoolExecutor(max_workers=3)  # параллельный отбор кусков (большую часть времени ждём Gemini)
_FUT: dict = {}

CTX: dict = {}  # state, cfg, brain, http, send — для tick()

_upd = {"base": None, "at": 0.0, "new": False}


def code_updated() -> bool:
    """В репозиторий залит новый код (не state.json/журнал/заметки)? Тогда бот доделывает ролик, сохраняет память
    и выходит — последний шаг workflow сам запускает бота заново уже с новым кодом (перезапускать руками не нужно).
    Проверка раз в 3 минуты через GitHub API (токен Actions из env)."""
    if _upd["new"]:
        return True
    repo, tok = os.getenv("GITHUB_REPOSITORY"), os.getenv("GH_TOKEN")
    if not repo or not tok or time.time() - _upd["at"] < 180:
        return False
    _upd["at"] = time.time()
    import subprocess
    import httpx
    try:
        if _upd["base"] is None:
            _upd["base"] = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                                          cwd=ROOT).stdout.strip() or "-"
        if _upd["base"] == "-":
            return False
        r = httpx.get(f"https://api.github.com/repos/{repo}/compare/{_upd['base']}...HEAD", timeout=20,
                      headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"})
        if r.status_code != 200:
            return False
        files = [f.get("filename", "") for f in r.json().get("files") or []]
        code = [f for f in files if f != "state.json" and not f.startswith("logs/") and not f.endswith(".md")]
        if code:
            _upd["new"] = True
            log(f"🔄 в репозитории новый код ({', '.join(code[:5])}) — доделываю ролик и перезапускаюсь")
    except Exception as e:
        log(f"⚠️ проверка обновления: {type(e).__name__}")
    return _upd["new"]


def alive(deadline: float) -> bool:
    """Работаем дальше: до конца запуска > 30 мин и код не обновился."""
    return time.monotonic() < deadline - 30 * 60 and not code_updated()


# «⏸ Пауза» / «▶️ Продолжить» — кнопкой или словами, только когда это всё сообщение
PAUSE = re.compile(r"^(⏸\ufe0f?\s*)?(/pause|пауза|(поставь |встань |бот )*(на )?паузу|стоп|"
                   r"останови(сь)?( бота| ролики)?|(пока )?не (присылай|скидывай|шли)( пока)?( мне)?( пока)?( ролики)?)[.!]*$")
RESUME = re.compile(r"^(▶\ufe0f?\s*)?(/resume|продолжи(ть|м)?|продолжай|возобнови(ть)?|сними (с )?паузу?ы?|"
                    r"(снова )?присылай( снова)?( ролики)?)[.!]*$")


def pause_word(m: dict) -> str:
    """Сообщение — команда паузы? → "pause" / "resume" / ""."""
    if not m.get("text") or m.get("reply_to"):
        return ""
    t = m["text"].strip().lower()
    return "pause" if PAUSE.match(t) else "resume" if RESUME.match(t) else ""


def sync_paused(state: State) -> None:
    """Кому показывать кнопку «▶️ Продолжить»."""
    telegram.PAUSED = {str(c) for u, c in users.chats(state).items() if users.paused(state, u)}


def set_pause(state: State, cfg: dict, user: str, on: bool) -> str:
    """Поставить/снять паузу этому человеку. → ответ в чат. Отложенные ролики пришлёт tick() (flags.resumed)."""
    was = users.paused(state, user)
    lst = [u for u in state.flags.get("paused") or [] if u != user]
    state.flags["paused"] = lst + [user] if on else lst
    wait = sum(1 for x in state.queue if x.get("to", users.OWNER) == user)
    if on:
        state.flags["owe" if user == users.OWNER else f"owe_{user}"] = 0  # старые «пришли N» и «найди» — отменяем
        if user == users.OWNER:
            state.flags.pop("order", None)
        state.flags["resumed"] = [u for u in state.flags.get("resumed") or [] if u != user]
        sync_paused(state)
        return ("⏸ <b>Пауза.</b> Новые ролики не делаю и не присылаю, пока не нажмёшь «▶️ Продолжить».\n\n"
                "Остальное работает: правки роликов, «Своя идея», «Пришли 3» (пришлю ровно столько и снова замолчу)."
                + (f"\n\nГотовых в запасе: {wait} — пришлю после паузы." if wait else ""))
    sync_paused(state)
    if not was:
        return "▶️ Я и так не на паузе — ролики делаю и присылаю как обычно."
    state.flags["resumed"] = [u for u in state.flags.get("resumed") or [] if u != user] + [user]
    CTX["wake"] = True
    return "▶️ <b>Продолжаю.</b> " + (
        (f"Отложенных роликов: {wait} — сейчас пришлю и начну делать новые." if wait else "Начинаю делать новые ролики, пришлю "
         "по мере готовности.") if deliver.daytime(cfg) else "Сейчас ночь: ролики коплю и пришлю в 7:00.")


def fast_wants(m: dict) -> bool:
    """Это быстрое дело (сделать сразу, в отдельном потоке, не дожидаясь конца монтажа)?"""
    if any(k in m for k in ("liked", "altpick", "link", "bad", "clean", "beep", "pick")):
        return True
    state = CTX.get("state")
    if state and pause_word(m):
        return True
    if state and m.get("text") and m.get("reply_to"):  # ответ на список пиков или на «почему плохо?»
        k = users.pk(m.get("user", users.OWNER), m["reply_to"])
        return k in state.flags.get("beep_lists", {}) or k in state.bad_prompts
    return False


def fast_handle(m: dict) -> None:
    """Быстрые кнопки: «Выложено», «Плохо», «Исправить» (связка вопроса), «Удалить невыложенные», «🔇 Пик»."""
    state, cfg = CTX["state"], CTX["cfg"]
    user = m.get("user", users.OWNER)
    chat = users.chats(state).get(user, "")
    telegram.use(chat)
    pk = lambda mid: users.pk(user, mid)
    if pause_word(m):  # 13.12: «⏸ Пауза» / «▶️ Продолжить»
        with LOCK:
            txt = set_pause(state, cfg, user, pause_word(m) == "pause")
            state.save()
        log(f"⏸ пауза ({user}): {pause_word(m)}")
        telegram.menu(txt)
        push_state()
        return
    if "pick" in m:  # 09.12: автор выбрал звук/цвет из «предложи…» → во все следующие ролики
        with LOCK:
            txt = wish.pick(m["pick"], state, cfg)
            state.save()
        telegram.edit_caption(m["mid"], txt) or telegram.edit_text(m["mid"], txt)
        push_state()
        return
    if "link" in m:
        with LOCK:
            if pk(m["to"]) in state.posts:
                state.posts[pk(m["link"])] = state.posts[pk(m["to"])]
                state.save()
        return
    if "bad" in m:
        with LOCK:
            pid = state.posts.get(pk(m["to"]))
            if pid:
                state.bad_prompts[pk(m["bad"])] = pid
                taste.add(state, pid, "bad")
                state.save()
        return
    if "altpick" in m:
        with LOCK:
            pid = state.posts.get(pk(m["altpick"]))
            if pid:
                taste.add(state, pid, "good", "автор выбрал ВТОРОЙ вариант хука: «" +
                          str((state.recipes[pid]["d"].get("hook2") or {}).get("caption", "")) + "» вместо «" +
                          str(state.recipes[pid]["d"].get("caption", "")) + "»")
                ids = state.recipes.get(pid, {}).get("ids", [])
                state.save()
        if pid:
            telegram.delete(ids, chat)
        return
    if "liked" in m:
        with LOCK:
            pid = state.posts.get(pk(m["liked"]))
            if not pid:
                return
            if pid in state.recipes:
                state.recipes[pid]["posted"] = bool(m["on"])
            taste.add(state, pid, "good") if m["on"] else taste.remove(state, pid, "good")
            ids = state.recipes.get(pid, {}).get("ids", []) or [m["liked"]]
            state.save()
        if m["on"]:  # выложил — ролик из чата убираем сразу (в базе вкуса он остаётся)
            telegram.delete(ids, chat)
            if user == users.OWNER:
                q = telegram.ask("👍 Учёл. Кинь ссылку на выложенный ролик (ответом) — буду следить за "
                                 "просмотрами и учиться на зрителях. Не хочешь — просто пропусти.", 0, "ссылка на TikTok")
                if q:
                    with LOCK:
                        state.posts[pk(q)] = pid
                        state.save()
        return
    if "clean" in m:
        with LOCK:
            n, k = deliver.clean(state, cfg, user, m["clean"])
            state.save()
        telegram.delete([m["mid"]], chat)
        d = m["clean"]
        telegram.reply(f"🗑 За {d[8:10]}.{d[5:7]}: удалил невыложенных роликов — {n}"
                       + ("" if n else " (нечего удалять или старше 48 ч — Telegram не даёт)"))
        log(f"🗑 чистка за {d} ({user}): роликов {n}, сообщений {k}")
        return
    if "beep" in m:  # «🔇 Пик» → список пиков с миллисекундами
        pid = state.posts.get(pk(m["beep"]))
        rec = state.recipes.get(pid) if pid else None
        if not bleep.can(rec):
            telegram.reply("🔇 Для этого ролика правка пика недоступна (он сделан до 07.12). У новых роликов — работает.",
                           m["beep"])
            return
        lid = telegram.reply(bleep.listing(rec), m["beep"])
        if lid:
            with LOCK:
                state.flags.setdefault("beep_lists", {})[pk(lid)] = pid
                rec.setdefault("ids", []).append(lid)
                state.posts[pk(lid)] = pid
                state.save()
        return
    if pk(m["reply_to"]) in state.bad_prompts:  # «почему плохо?» → комментарий в базу, ролик — из чата сразу
        with LOCK:
            pid = state.bad_prompts.pop(pk(m["reply_to"]), None)
            if pid:
                taste.add(state, pid, "bad", m["text"])
            ids = state.recipes.get(pid, {}).get("ids", []) if pid else []
            state.save()
        telegram.delete(ids + [m["reply_to"], m["id"], m.get("ack", 0)], chat)
        return
    # ответ на список пиков → перепикать YouTube-версию
    lid = m["reply_to"]
    pid = state.flags.get("beep_lists", {}).get(pk(lid))
    rec = state.recipes.get(pid) if pid else None
    if not bleep.can(rec):
        telegram.reply("⚠️ Не нашёл этот ролик — правка пика недоступна.", m["id"])
        return
    new, n, bad = bleep.apply(rec["yt_beeps"], m["text"])
    if not n:
        telegram.reply("Не понял правку пика. Примеры: «2 12.300-12.950», «-2», «+ 14.200-14.700», «2 +0.1», "
                       "«все шире 0.05».", m["id"])
        return
    rec["yt_title"] = rec.get("yt_title") or (rec.get("d") or {}).get("youtube_title", "")
    mid, err = bleep.rebuild(rec, new, lid)
    if not mid:
        telegram.reply(f"⚠️ Не получилось перепикать: {html.escape(err)}", m["id"])
        return
    telegram.delete([rec["yt_msg"], m["id"], m.get("ack", 0)], chat)
    with LOCK:
        rec.update(yt_beeps=new, yt_msg=mid)
        rec.setdefault("ids", []).append(mid)
        state.posts[pk(mid)] = pid
        state.save()
    telegram.edit_text(lid, bleep.listing(rec) + ("\n\n⚠️ Не понял: " + html.escape("; ".join(bad)) if bad else ""))
    log(f"🔇 перепик ({user}): правок {n}, пиков {len(new)}")


def tick() -> None:
    """Дела, которые не ждут конца монтажа: утренняя пачка в 7:00 и правки роликов по просьбе пользователя."""
    if not CTX.get("send"):
        return
    state, cfg = CTX["state"], CTX["cfg"]
    cur = deliver.FOR
    try:
        if deliver.due(state, cfg):
            deliver.deliver(state, cfg)
        if state.flags.get("resumed"):  # сняли паузу: отложенные ролики — сразу (ночью — со всеми в 7:00)
            for u in state.flags.pop("resumed"):
                if deliver.daytime(cfg) and not users.paused(state, u):
                    deliver.deliver(state, cfg, header="▶️ <b>Отложенные за время паузы ролики</b>", mark=False, only=u)
            state.save()
        while not telegram.inbox.empty():
            m = telegram.inbox.get()
            if "join" in m:  # кто-то открыл ссылку-приглашение
                k = users.join(state, m["code"], m["join"], m["name"], cfg) if m["code"] else None
                log(f"👋 подключение «{m['name']}»: " + (f"готово ({k})" if k else "неверная/старая ссылка или без неё"))
                if not k:
                    telegram.reply("Чтобы получать нарезки, нужна ссылка-приглашение от владельца бота. Попроси его "
                                   "написать боту «пригласить» и прислать тебе новую ссылку — открой её и нажми Start.",
                                   chat=m["join"])
                    telegram.use(users.chats(state)[users.OWNER])
                    telegram.message(f"🔔 <b>{m['name'] or 'Кто-то'}</b> нажал(а) Start, но не по действующей ссылке. "
                                     f"Если это твоя девушка — напиши мне «пригласить» и перешли ей новую ссылку "
                                     f"(именно ссылку: открыть и нажать Start).")
                if k:
                    telegram.allowed = {v: u for u, v in users.chats(state).items() if v}
                    p = users.profile(state, cfg, k)
                    state.flags[f"owe_{k}"] = int(cfg["formats"].get("guest_first", p["per_day"]))  # сразу, не ждать утра
                    kinds = ("2 версии с баннером: TikTok и запиканная для YouTube" if p["banner"] else
                             "смонтированное для TikTok (без баннера) и запиканное для YouTube")
                    if p.get("raw"):
                        kinds += ", плюс исходник без монтажа"
                    first = int(cfg["formats"].get("guest_first", p["per_day"]))
                    telegram.reply(f"👋 Привет! Я делаю нарезки со стримов Колотая. Первые {first} роликов "
                                   f"начну присылать прямо сейчас — по одному, как будут готовы. Дальше — каждый день "
                                   f"по {p['per_day']}: днём сразу, как готовы, ночные — в 7:00. К каждому ролику "
                                   f"{kinds}. Если стрим ещё идёт — будет пометка 🔴. Под каждым — кнопки «Выложено», "
                                   f"«✏️ Исправить», «👎 Плохо»: я учусь на твоих оценках.", chat=m["join"])
                    telegram.use(users.chats(state)[users.OWNER])
                    telegram.message(f"✅ Подключил: <b>{m['name'] or k}</b> — {p['per_day']} роликов в день "
                                     f"{'с баннером, как у тебя' if p['banner'] else 'без баннера'}, ролики у вас "
                                     f"разные. Первые {first} делаю ей прямо сейчас.")
                    state.save()  # сразу в файл: перезапуск не потеряет подключение
                    push_state()
                continue
            user = m.get("user", users.OWNER)
            telegram.use(users.chats(state).get(user, ""))
            cfg["edit"]["_mark"] = cfg["edit"].get("watermark", "") if user == users.OWNER else \
                state.members.get(user, {}).get("watermark", "")  # правки — со знаком владельца ролика
            pk = lambda mid: users.pk(user, mid)
            if "media" in m:  # «💡 Своя идея»: пришло видео (подпись — задание)
                telegram.reply(idea.add_media(state, user, m["media"], m.get("text", "")), m["id"])
                state.save()
                continue
            if "subc" in m:  # цвет субтитров
                spid = state.flags.get("subs_lists", {}).get(pk(m["mid"]))
                rec = state.recipes.get(spid) if spid else None
                if rec and rec.get("subs_words"):
                    rec["subs_color"] = m["subc"]
                    send_subs(rec, spid, state, cfg, pk)
                    state.save()
                    push_state()
                continue
            if "clean" in m:  # «🗑 Удалить невыложенные» → выбран день
                n, k = deliver.clean(state, cfg, user, m["clean"])
                telegram.delete([m["mid"]])
                d = m["clean"]
                telegram.reply(f"🗑 За {d[8:10]}.{d[5:7]}: удалил невыложенных роликов — {n}"
                               + ("" if n else " (нечего удалять или старше 48 ч — Telegram не даёт)"))
                log(f"🗑 чистка за {d} ({user}): роликов {n}, сообщений {k}")
                state.save()
                push_state()
                continue
            if "link" in m:  # «✏️ Исправить»: ответ на вопрос бота = правка того же ролика
                if pk(m["to"]) in state.posts:
                    state.posts[pk(m["link"])] = state.posts[pk(m["to"])]
                continue
            if "bad" in m:  # «👎 Плохо»: ответ на вопрос «почему?» = отзыв об этом ролике
                pid = state.posts.get(pk(m["to"]))
                if pid:
                    state.bad_prompts[pk(m["bad"])] = pid
                    taste.add(state, pid, "bad")  # даже если не напишет почему
                continue
            if "subs" in m:  # «🔤 С субтитрами»: та же нарезка с субтитрами — отдельным видео под роликом
                pid = state.posts.get(pk(m["subs"]))
                rec = state.recipes.get(pid) if pid else None
                send_subs(rec, pid, state, cfg, pk)
                continue
            if "alt" in m:  # «🔁 Другой хук»: тот же ролик со вторым хуком — автор выберет
                pid = state.posts.get(pk(m["alt"]))
                rec = state.recipes.get(pid) if pid else None
                out = fix.subs(rec, state, cfg, CTX["brain"], CTX["http"], alt=True) if rec else None
                if out:
                    h2 = (rec["d"].get("hook2") or {}).get("caption", "").replace("*", "")
                    ids = telegram.send_choice(out, f"🔁 <b>Вариант с другим хуком</b>: «{html.escape(h2)}». "
                                                    f"Выложишь этот — нажми кнопку под ним, я запомню, какие хуки лучше.")
                    out.unlink(missing_ok=True)
                    rec.setdefault("ids", []).extend(i for i in ids if i)
                    for i in ids:
                        state.posts[pk(i)] = pid
                else:
                    telegram.reply("⚠️ Для этого ролика второго хука нет (старый ролик или Gemini его не нашла).")
                continue
            if "altpick" in m:  # выбран второй хук → в базу вкуса: какие хуки автор выбирает
                pid = state.posts.get(pk(m["altpick"]))
                if pid:
                    taste.add(state, pid, "good", "автор выбрал ВТОРОЙ вариант хука: «" +
                              str((state.recipes[pid]["d"].get("hook2") or {}).get("caption", "")) + "» вместо «" +
                              str(state.recipes[pid]["d"].get("caption", "")) + "»")
                    telegram.delete(state.recipes.get(pid, {}).get("ids", []))
                continue
            if "liked" in m:  # «✅ Выложено» = понравилось
                pid = state.posts.get(pk(m["liked"]))
                if pid:
                    if pid in state.recipes:
                        state.recipes[pid]["posted"] = bool(m["on"])  # для «🗑 Удалить невыложенные»
                    taste.add(state, pid, "good") if m["on"] else taste.remove(state, pid, "good")
                    if m["on"]:  # выложил — ролик из чата убираем (в базе вкуса он остаётся)
                        telegram.delete(state.recipes.get(pid, {}).get("ids", []) or [m["liked"]])
                        if user == users.OWNER:  # ссылка на выложенный ролик — чтобы учиться на зрителях
                            q = telegram.ask("👍 Учёл. Кинь ссылку на выложенный ролик (ответом) — буду следить за "
                                             "просмотрами и учиться на зрителях. Не хочешь — просто пропусти.",
                                             0, "ссылка на TikTok")
                            if q:
                                state.posts[pk(q)] = pid
                continue
            spid = state.flags.get("subs_lists", {}).get(pk(m.get("reply_to") or 0))
            if spid and state.recipes.get(spid, {}).get("subs_words"):  # «12 правильное слово» — правка субтитров
                rec = state.recipes[spid]
                ch = 0
                times = rec.get("subs_times") or []
                ch = subs_edit(rec, m["text"])
                if ch:
                    telegram.delete([m["id"], m.get("ack", 0)])
                    send_subs(rec, spid, state, cfg, pk)
                else:
                    telegram.reply("Не понял правку. Примеры: «0:13 козел» или «12 козел» — заменить слово; "
                                   "«-12» или «-0:13» — убрать слово; «+0:13.5 козел» — вставить слово.", m["id"])
                state.save()
                push_state()
                continue
            pid = state.bad_prompts.pop(pk(m.get("reply_to") or 0), None)
            if pid:  # комментарий к «плохо»: в базу, ролик (и вопрос с ответом) — из чата
                taste.add(state, pid, "bad", m["text"])
                telegram.delete(state.recipes.get(pid, {}).get("ids", []) + [m["reply_to"], m["id"], m.get("ack", 0)])
            else:
                fix.handle(m, state, cfg, CTX["brain"], CTX["http"])
            state.save()
            push_state()
        for u in [users.OWNER] + list(state.members):  # своя идея: есть и материал, и задание → монтаж
            if idea.ready(state, u):
                idea.run(state, cfg, CTX["brain"], u)
                state.save()
                push_state()
        if deliver.morning(cfg):
            now = deliver._now(cfg)
            day_s = now.strftime("%Y-%m-%d")
            if state.flags.get("views_check", "") < (utcnow() - timedelta(minutes=30)).isoformat():
                state.flags["views_check"] = utcnow().isoformat()
                upd = learn.check_views(state)
                for vpid, vs, hrs in upd:  # отчёт: что набрал ролик и что бот из этого берёт
                    who = state.recipes.get(vpid, {}).get("to", users.OWNER)
                    telegram.use(users.chats(state).get(who, ""))
                    telegram.message(learn.views_note(state, vpid, vs, hrs))
                    telegram.use("")
                if upd:
                    state.save()
                    push_state()
            if cfg.get("learn", {}).get("own") and state.flags.get("own_check", "") < \
                    (utcnow() - timedelta(hours=3)).isoformat():
                state.flags["own_check"] = utcnow().isoformat()
                try:
                    n = learn.own_views(state, cfg)
                    if n:
                        log(f"📈 свой TikTok: обновил просмотры у {n} роликов — учусь на них")
                        state.save()
                        push_state()
                except Exception as e:
                    log(f"   свой TikTok: {type(e).__name__}: {e}")
            to = str(cfg["schedule"].get("day_to") or "")
            if cfg.get("learn", {}).get("competitors") and state.flags.get("comp_day") != day_s and now.hour >= 9:
                state.flags["comp_day"] = day_s  # раз в день: разбор свежих топов конкурентов
                try:
                    if learn.competitors(state, cfg, CTX["brain"]):
                        cfg["_others"] = learn.taken_by_others(state)
                        state.save()
                        push_state()
                except Exception as e:
                    log(f"   конкуренты: {type(e).__name__}: {e}")
            if to and now.strftime("%H:%M") >= to and state.flags.get("report_day") != day_s \
                    and not users.paused(state, users.OWNER):
                state.flags["report_day"] = day_s  # вечерний отчёт «чему научился»
                telegram.use(users.chats(state)[users.OWNER])
                telegram.menu("🌙 <b>Итоги дня</b>\n" + learn.report(state, cfg, day_s) +
                              "\n\nДо 7:00 ролики копятся, утром пришлю.")
                state.save()
                push_state()
            wk = now.strftime("%G-W%V")
            if to and now.weekday() == 6 and now.strftime("%H:%M") >= to and state.flags.get("week_report") != wk \
                    and not users.paused(state, users.OWNER):
                state.flags["week_report"] = wk  # воскресенье вечером — отчёт за неделю (07.12)
                try:
                    telegram.use(users.chats(state)[users.OWNER])
                    telegram.message(learn.weekly(state, cfg, CTX["brain"]))
                except Exception as e:
                    log(f"   недельный отчёт: {type(e).__name__}: {e}")
                finally:
                    telegram.use("")
                state.save()
                push_state()
        if taste.update(state, cfg, CTX["brain"]) or state.flags.pop("taste_fresh", False):
            state.save()
            push_state()
    except Exception as e:
        log(f"⚠️ tick: {type(e).__name__}: {e}")
    finally:
        deliver.FOR = cur
        cfg["_taste"], cfg["_seed"] = taste.prompt(state, cur), cur == users.OWNER
        if cur == users.OWNER and state.flags.get("week_lessons"):  # выводы недельного отчёта — в отбор и хуки
            cfg["_taste"] += "\nВЫВОДЫ ПО ПРОСМОТРАМ ЗА НЕДЕЛЮ:\n" + "\n".join(f"- {x}" for x in state.flags["week_lessons"])
        cfg["_rules"] = wish.prompt_text(state, cur)  # правила, которые автор написал словами (09.12)
        cfg["_taste"] += cfg["_rules"]  # → отбор (judge) и проверка готового ролика (review)
        cfg["edit"]["_mark"] = cfg["edit"].get("watermark", "") if cur == users.OWNER else \
            state.members.get(cur, {}).get("watermark", "")
        telegram.use("")


def _tc(tok: str, last: float) -> float | None:
    """Тайм-код из правки субтитров: «0:13», «0:13.5», «13.2», «13:15» (= 13,15 с, если ролик короче 13 минут)."""
    m = re.fullmatch(r"(\d{1,2}):(\d{1,2}(?:[.,]\d+)?)", tok)
    if m:
        t = int(m.group(1)) * 60 + float(m.group(2).replace(",", "."))
        return t if t <= last + 2 else float(f"{m.group(1)}.{m.group(2).replace(',', '').replace('.', '')}")
    m = re.fullmatch(r"\d{1,3}[.,]\d+", tok)
    return float(tok.replace(",", ".")) if m else None


def subs_edit(rec: dict, text: str) -> int:
    """Правка субтитров ответом на список слов. → сколько правок.
    «12 слово» / «0:13 слово» — заменить; «-12» / «-0:13» — убрать; «+0:13.5 слово» — вставить новое слово."""
    words, times, smap = rec["subs_words"], rec.get("subs_times") or [], rec.get("subs_map") or []
    last = times[-1] if times else 0.0
    near = lambda t: min(range(len(times)), key=lambda k: abs(times[k] - t) + (0.15 if times[k] > t + 0.05 else 0))
    ch = 0
    for ln in [x.strip() for x in text.splitlines() if x.strip()]:
        ins = ln.startswith("+")
        rm = ln.startswith("-") and not ins
        body = ln.lstrip("+-").strip()
        tok, _, rest = body.partition(" ")
        rest = rest.strip()
        n = None
        t = _tc(tok, last)
        if t is not None and times:
            n = near(t)
        elif tok.rstrip(".)").isdigit() and 0 <= int(tok.rstrip(".)")) - 1 < len(smap):
            n = int(tok.rstrip(".)")) - 1
        if n is None or not (0 <= smap[n] < len(words)):
            continue
        wi = smap[n]
        if rm:
            words[wi][0] = ""  # пустое слово в субтитрах не показывается (время остаётся — монтаж не меняется)
            ch += 1
        elif ins and rest and t is not None:  # время ролика → время куска (через ближайшее слово)
            s0 = float(words[wi][1]) + (t - times[n])
            words.append([rest, round(s0, 2), round(s0 + 0.4, 2), False, "ins"])
            ch += 1
        elif rest and not ins:
            words[wi][0] = rest
            ch += 1
    words.sort(key=lambda w: float(w[1]))
    return ch


def send_subs(rec: dict | None, pid: str | None, state: State, cfg: dict, pk) -> bool:
    """Версия ролика с субтитрами: все 3 платформы одним альбомом + сообщение со словами (номер · время · слово).
    Ответ на него «12 правильное слово» → бот перемонтирует с исправлением. Старая версия с субтитрами убирается."""
    cfg["edit"]["_sub_color"] = (rec or {}).get("subs_color", "")
    try:
        res = fix.subs(rec, state, cfg, CTX["brain"], CTX["http"]) if rec else None
    finally:
        cfg["edit"]["_sub_color"] = ""
    if not res:
        telegram.reply("⚠️ Не получилось сделать версию с субтитрами (запись удалена или Gemini занята).")
        return False
    files, idx = res
    telegram.delete(rec.get("subs_ids", []))  # прошлая версия с субтитрами (если правили) — прочь
    caps = ["🔤 <b>С субтитрами</b> · TikTok", "🔤 С субтитрами · Instagram", "🔤 С субтитрами · YouTube (запикано)"]
    ids = telegram.album(deliver.pairs(files, caps))
    for f in files.values():
        f.unlink(missing_ok=True)
    lines = [f"{n}. <code>{int(t // 60)}:{t % 60:04.1f}</code> {html.escape(w) or '<i>(убрано)</i>'}" for n, (_, t, w) in enumerate(idx, 1)]
    head = ("🔤 <b>Слова субтитров</b> (номер · тайм-код · слово). Есть ошибка — <b>ответь на это сообщение</b>:\n"
            "• по тайм-коду: «0:13 козел» (или «13.2 козел»)\n• или по номеру: «12 козел»\n"
            "Можно несколько строк. Цвет — кнопками внизу. Переделаю.\n\n")
    body, msgs = head, []
    for ln in lines:
        if len(body) + len(ln) > 3800:
            msgs.append(body)
            body = ""
        body += ln + "\n"
    msgs.append(body)
    lid = [telegram.reply(x) for x in msgs[:-1]] + [telegram.reply_kb(msgs[-1], telegram.color_kb())]
    rec["subs_map"] = [i for i, _, _ in idx]  # номер в сообщении → номер слова
    rec["subs_times"] = [round(t, 2) for _, t, _ in idx]  # тайм-код в ролике → для правки «0:13 слово»
    rec["subs_ids"] = [i for i in ids + lid if i]
    rec.setdefault("ids", []).extend(rec["subs_ids"])
    for i in rec["subs_ids"]:
        state.posts[pk(i)] = pid
    state.flags.setdefault("subs_lists", {})[pk(lid[-1] if lid else 0)] = pid
    for x in lid:
        state.flags["subs_lists"][pk(x)] = pid
    return True


def live_todo(http: Http, state: State, cfg: dict) -> list[dict]:
    """Идущий эфир, с которого ещё нет live_min нарезок (их делаем сверх дневного лимита)."""
    if users.paused(state, users.OWNER):
        return []  # сверх лимита — это всегда хозяину, а у него пауза
    try:
        return [v for v in kick.vods(http, cfg["channel"]["slug"]) if v.get("live") and
                state.vods.get(str(v["id"]), {}).get("sent", 0) < int(cfg["moments"].get("live_min", 5))]
    except Exception:
        return []


def idle(state: State, cfg: dict) -> bool:
    """Кто-то на паузе, а остальным роликов хватает — работать не для кого (эфир сверх лимита — для хозяина)."""
    return bool(state.flags.get("paused")) and left_today(state, cfg) <= 0 and \
        (users.paused(state, users.OWNER) or not cfg.get("_live"))


def left_today(state: State, cfg: dict) -> int:
    """Сколько ещё роликов делать: в утреннем режиме — до полной очереди на утро, иначе — до дневного лимита."""
    return sum(max(0, users.need(state, cfg, u, deliver.queue_mode(cfg), today(cfg)))
               for u in [users.OWNER] + list(state.members))


def run() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vod", type=int, help="разобрать конкретную запись (id)")
    ap.add_argument("--max", type=int, help="сколько нарезок сделать")
    ap.add_argument("--no-send", action="store_true", help="не слать в Telegram, только файлы в out/")
    ap.add_argument("--comp", action="store_true", help="собрать подборку из копилки прямо сейчас")
    args = ap.parse_args()
    load_dotenv()
    cfg = load_config()
    http = Http(cfg)
    state = State.load()
    wish.apply_overrides(state, cfg)  # настройки, которые автор менял словами в чате
    brain = Brain(cfg)
    s = cfg["schedule"]
    send = not args.no_send

    if args.comp:
        comp(http, state, cfg, send, force=True)
        state.save()
        return 0

    if args.vod:
        kick.LIVE = bool(cfg["moments"].get("live"))  # чтобы проверять и на идущем эфире
        vod = next(v for v in kick.vods(http, cfg["channel"]["slug"]) if v["id"] == args.vod)
        state.vods.pop(str(vod["id"]), None)
        process(vod, http, brain, state, cfg, args.max or int(s["per_vod"]), send)
        return 0

    # 28–29.11 токен Telegram с переносом строки ронял каждую отправку: записи «разобраны» без единого ролика.
    # Один раз даём таким записям второй шанс.
    for st in state.vods.values():
        if st.get("done") and not st.get("sent") and not st.get("retry1"):
            st.update(next=0, done=False, retry1=True)

    CTX.update(state=state, cfg=cfg, brain=brain, http=http, send=send)
    if not state.flags.get("rule_pov_0912"):  # первое правило автора словами (09.12) — как если бы он его написал
        state.flags["rule_pov_0912"] = True
        wish.rules(state).append({
            "text": "Заголовок — прямо суть: КТО и ЧТО, без «ПОВ» по привычке. Пример: не «ПОВ: БОИШЬСЯ ДОМОЙ К МАМЕ», "
                    "а «СЫН ОЛЕГА БОИТСЯ ВАМОСА»; камера — на том, о ком заголовок.",
            "check": "в заголовке нет лишнего «ПОВ», он называет, кто и что сделал",
            "ts": utcnow().isoformat(), "by": users.OWNER, "src": "автор 09.12"})
    if send and not state.flags.get("rebanner_0912"):  # 09.12: 4 ролика эфира 09.12 — с новым баннером, без Instagram
        state.flags["rebanner_0912"] = True
        kick.LIVE = bool(cfg["moments"].get("live"))  # ролики с ИДУЩЕГО эфира — запись должна находиться
        state.save()
        push_state()
        todo = {"p1796845039450": None, "p1796846063726": None, "p1796847837494": None,
                "p1796847060230": "заголовок без «ПОВ»: «СЫН ОЛЕГА *БОИТСЯ ВАМОСА*» — суть в том, что сын Олега боится "
                                  "Вамоса; камера — на сыне Олега, его эмоции крупно"}
        for pid, instr in todo.items():
            rec = state.recipes.get(pid)
            if not rec or rec.get("deleted"):
                continue
            try:
                log(f"🔁 новый баннер: «{rec.get('caption', '')[:50]}»")
                ans = fix.story(rec, instr, state, cfg, brain, http)
                if ans is None and instr:  # Gemini устала — хотя бы баннер
                    ans = fix.story(rec, None, state, cfg, brain, http)
                if ans and ans.startswith("✅"):
                    telegram.use(users.chats(state).get(rec.get("to", users.OWNER), ""))
                    telegram.delete(rec.get("ids", []))  # старая версия (Instagram, старый баннер) — из чата
                    telegram.use("")
                    rec["deleted"] = True
                state.save()
                push_state()
            except Exception as e:
                log(f"   новый баннер: {type(e).__name__}: {e}")
    rec = state.recipes.get("p1796847060230")
    if send and rec and not rec.get("deleted") and not state.flags.get("rebanner2_0912"):  # «мама» не дошла 09.12
        state.flags["rebanner2_0912"] = True
        kick.LIVE = bool(cfg["moments"].get("live"))
        state.save()
        push_state()
        try:
            log("🔁 новый баннер, заголовок без ПОВ: «СЫН ОЛЕГА БОИТСЯ ВАМОСА»")
            ans = fix.story(rec, "заголовок без «ПОВ»: «СЫН ОЛЕГА *БОИТСЯ ВАМОСА*»; камера — на сыне Олега, его "
                                 "эмоции крупно", state, cfg, brain, http)
            if not (ans or "").startswith(("✅", "⚠️ Переделал")):  # Gemini не ответила — заголовок ставлю сам
                log(f"   через Gemini не вышло ({(ans or 'None')[:60]}) — ставлю заголовок сам")
                ans = fix.story(rec, None, state, cfg, brain, http, preset={
                    "caption": "СЫН ОЛЕГА *БОИТСЯ ВАМОСА*", "answer": "заголовок без «ПОВ», новый баннер"})
            if ans and ans.startswith("✅"):
                telegram.use(users.chats(state).get(rec.get("to", users.OWNER), ""))
                telegram.delete(rec.get("ids", []))
                telegram.use("")
                rec["deleted"] = True
        except Exception as e:
            log(f"   «мама»: {type(e).__name__}: {e}")
        state.save()
        push_state()
    if send and not state.flags.get("menu_clean"):  # новая кнопка «🗑 Удалить невыложенные» — показать всем
        for u, chat in users.chats(state).items():
            if chat:
                telegram.use(chat)
                telegram.menu("🗑 Новая кнопка внизу — <b>«Удалить невыложенные»</b>: выбираешь день (сегодня / вчера / "
                              "позавчера), и я убираю из чата ролики, которые ты не отметил «Выложено». "
                              "Выложенные не трогаю. Текстом тоже можно: «удали 03.12».")
        telegram.use(users.chats(state)[users.OWNER])
        state.flags["menu_clean"] = True
    if send and not state.flags.get("menu_1312"):  # 13.12: «Вебку» отменили — вернуть кнопки внизу чата без неё
        telegram.use(users.chats(state)[users.OWNER])
        telegram.menu("✅ Формат «Вебка» убрал, кнопки внизу — как раньше.\n\nОсталось новое: баннер полностью "
                      "непрозрачный, серый стоп-кадр с зумом убран, в комиссии шестой судья, картинка чётче.")
        state.flags["menu_1312"] = True
        for k in [k for k in state.flags if "vebka" in k]:
            del state.flags[k]
        state.flags["wishes"] = [w for w in state.flags.get("wishes") or [] if "банер" not in w.get("text", "")]
    sync_paused(state)
    if send and not state.flags.get("menu_pause"):  # 13.12: новая кнопка «⏸ Пауза» — показать всем
        for u, chat in users.chats(state).items():
            if chat:
                telegram.use(chat)
                telegram.menu("⏸ Новая кнопка внизу — <b>«Пауза»</b>: нажал — новые ролики не делаю и не присылаю, пока "
                              "не нажмёшь «▶️ Продолжить». Правки и «Своя идея» на паузе работают.")
        telegram.use(users.chats(state)[users.OWNER])
        state.flags["menu_pause"] = True
    if send and not state.flags.get("menu_idea"):  # новая кнопка «💡 Своя идея» — показать всем
        for u, chat in users.chats(state).items():
            if chat:
                telegram.use(chat)
                telegram.menu("💡 Новая кнопка внизу — <b>«Своя идея»</b>: скидываешь своё видео (или 2–3, можно "
                              "кружочки) и пишешь, как смонтировать, — я делаю ролик точно по заданию и присылаю "
                              "версии для TikTok и YouTube.")
        telegram.use(users.chats(state)[users.OWNER])
        state.flags["menu_idea"] = True
    if send and not state.flags.get("new5"):  # 05.12: по 5 роликов с новым монтажом всем — сразу, сверх лимита
        for u, chat in users.chats(state).items():
            if chat:
                state.flags["owe" if u == users.OWNER else f"owe_{u}"] = 5
                telegram.use(chat)
                telegram.message("🎬 Обновил монтаж — сейчас сделаю и пришлю 5 свежих роликов по-новому.")
        telegram.use(users.chats(state)[users.OWNER])
        state.flags["new5"] = True
    kick.LIVE = bool(cfg["moments"].get("live"))
    cfg["_others"] = learn.taken_by_others(state)  # чужие моменты — не повторять
    if cfg["channel"].get("avoid_state_urls"):
        log(f"чужие боты: {state.load_extern(cfg['channel']['avoid_state_urls'])} их моментов не беру")
    cfg["_taste"] = taste.prompt(state, users.OWNER)  # правила вкуса + свежие «плохо» дословно → в подсказки Gemini
    telegram.allowed = {v: u for u, v in users.chats(state).items() if v}  # кому бот отвечает
    deliver.prune(state)
    if send:
        telegram.fast, telegram.fast_wants = fast_handle, fast_wants  # быстрые кнопки — сразу, отдельным потоком
        telegram.listen_buttons()  # кнопки «куда выложено» и правки ответом на ролик
    log("режим: " + (f"утренняя пачка в {s['deliver_at']} (в очереди {len(state.queue)})" if deliver.morning(cfg)
                     else "присылаю сразу"))
    if send and state.members and not state.flags.get("drop_members_0312"):
        # 03.12: бот снова только для хозяина — приглашённых убрать, их неотправленные ролики выкинуть (моменты
        # освобождаются — достанутся хозяину)
        state.flags["drop_members_0312"] = True
        for it in [x for x in state.queue if x.get("to", users.OWNER) != users.OWNER]:
            deliver._drop(state, it)
        for k in list(state.members):
            state.flags.pop(f"owe_{k}", None)
        log(f"👋 убрал приглашённых: {', '.join(m.get('name', k) for k, m in state.members.items())}")
        state.members.clear()
        state.flags.pop("invite_hash", None)
        telegram.allowed = {v: u for u, v in users.chats(state).items() if v}
        state.save()
        push_state()
    if send and deliver.morning(cfg):
        try:
            # 30.11: из утренней пачки годными оказались 3 из 15 (камера не туда) → 3 лучших из очереди — сразу,
            # остальные переделать с новым кадром к утру. Один раз.
            if not state.flags.get("now3_3011"):
                state.flags["now3_3011"] = True
                deliver.now_batch(state, cfg, 3, rest="drop")
            elif int(os.getenv("NOW_CLIPS") or 0) > 0:  # кнопка Run workflow → «прислать сейчас N»
                deliver.now_batch(state, cfg, int(os.environ["NOW_CLIPS"]))
        except Exception as e:
            log(f"⚠️ отправка сейчас: {type(e).__name__}: {e}")
        state.save()
        push_state()
    listen = float(os.getenv("LISTEN_MINUTES") or 330)
    deadline = time.monotonic() + listen * 60
    while alive(deadline):
        tick()
        left = left_today(state, cfg)
        live_need = live_todo(http, state, cfg)
        if left <= 0 and not live_need:
            deliver.DOING = ""
            log("⏸ пауза — жду «▶️ Продолжить»" if idle(state, cfg) else f"{s['clips_per_day']} нарезок готово — жду " +
                ("утренней отправки" if deliver.morning(cfg) else "следующего дня"))
        else:
            try:
                todo = [v for v in kick.vods(http, cfg["channel"]["slug"])
                        if not state.vods.get(str(v["id"]), {}).get("done")]
                if left <= 0:  # дневной лимит выбран, но идёт эфир — с него всё равно минимум live_min
                    todo = live_need
                if not todo:  # все записи разобраны — второй проход: в каждой ещё моменты поглубже
                    for v in kick.vods(http, cfg["channel"]["slug"]):
                        st = state.vods.get(str(v["id"]))
                        if st and st.get("done") and not st.get("pass2"):
                            st.update(done=False, pass2=True, more=True)
                            todo.append(v)
                    if not todo:  # записи выжаты — клипы зрителей со старых стримов (самые просматриваемые)
                        known = {v["id"] for v in kick.vods(http, cfg["channel"]["slug"])}
                        known |= {int(k) for k in state.vods if k.isdigit() and int(k) < 10 ** 10}
                        todo = [v for v in kick.clip_vods(http, cfg["channel"]["slug"], known,
                                                          float(cfg["moments"].get("clip_min_dur", 20)),
                                                          int(cfg["moments"].get("clip_pages", 60)))
                                if not state.vods.get(str(v["id"]), {}).get("done")][:30]
                        if todo:
                            log(f"записи выжаты — беру клипы зрителей со старых стримов: {len(todo)}")
                    log(f"в работе: {len(todo)}" if todo else "все записи и клипы разобраны — жду новый стрим")
                    if not todo:
                        deliver.DOING = "все записи и клипы зрителей разобраны — жду новый стрим"
                tired = False
                while (left > 0 or live_todo(http, state, cfg)) and not tired and \
                        alive(deadline):
                    made = 0
                    for vod in rotation(todo, state, cfg):  # после каждой нарезки — порядок заново
                        made, tired = process(vod, http, brain, state, cfg, 1, send)
                        push_state()
                        for f in WORK.glob(f"{vod['id']}_*.mp4"):
                            if "_lo" not in f.name:  # куски 360p ещё нужны параллельному отбору
                                f.unlink(missing_ok=True)
                        if made or tired or not alive(deadline):
                            break
                    if not made:
                        break  # прошли все записи — ничего годного; ждём новый стрим
                    left -= made
                    state.comp["since"] = state.comp.get("since", 0) + made
                    if left > 0:
                        left -= comp(http, state, cfg, send)  # пора ли подборку «ТОП-5» / «… CORE:»
                        push_state()
                    todo = [v for v in todo if not state.vods.get(str(v["id"]), {}).get("done")]
            except Exception as e:
                log(f"⚠️ ошибка цикла: {type(e).__name__}: {e}")
                if send:
                    telegram.message(f"⚠️ ошибка бота ({type(e).__name__}): {html.escape(str(e)[:300])}")
        state.save()
        push_state()
        if time.monotonic() + s["check_minutes"] * 60 > deadline - 30 * 60 or code_updated():
            break
        wait = int(s["check_minutes"])
        try:
            if any(v.get("live") for v in kick.vods(http, cfg["channel"]["slug"])):
                wait = min(wait, 5)  # идёт эфир — новые моменты появляются постоянно
        except Exception:
            pass
        for _ in range(wait):  # ждём, но каждую минуту — кнопки, правки, 7:00
            time.sleep(60)
            tick()
            if code_updated() or CTX.pop("wake", None):  # обновление или сняли паузу — сразу за работу
                break
        if code_updated():
            break
    state.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
