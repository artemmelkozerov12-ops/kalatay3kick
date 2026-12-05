"""Подборки из копилки коротких моментов (state.beats), которые Gemini отмечает в каждом просмотренном куске:
- «ТОП-5 МОМЕНТОВ С КАЛАТАЕМ» — самые яркие моменты, каждый с другого стрима, лучший — последним (#1);
- «ГАМОС CORE:» — 4–6 моментов с одним человеком с разных стримов.
Момент идёт в ролик один раз: всё, что уже было в историях или подборках, не берём."""
from __future__ import annotations

import html
from pathlib import Path

from . import edit, kick, transcribe
from .brain import fix_spelling
from .state import State
from .util import ROOT, log

WORK, OUT = ROOT / "work", ROOT / "out"
SELF = {"КОЛОТАЙ", "КАЛАТАЙ", "ОЛЕГ", "СТРИМЕР", "СТРІМЕР"}


def _who(b: dict) -> str:
    w = b["who"].strip().upper().replace("Ё", "Е")
    return "КАЛАТАЙ" if w in SELF else w


def pick(state: State, vods: dict, cfg: dict, kind: str) -> tuple[str, list[dict]] | None:
    """kind: 'top' или 'core' → (заголовок, моменты от слабого к сильному) или None, если копить ещё рано."""
    f = cfg["formats"]
    sp, need = float(cfg["edit"]["speed"]), float(cfg["edit"]["min_video"]) + 0.5
    free = [b for b in state.beats if b["vod"] in vods and b["power"] >= int(f["comp_min_power"])
            and not state.taken(b["vod"], b["wa"] + b["s"], b["wa"] + b["e"])]
    day = lambda b: vods[b["vod"]]["start"].date()
    free.sort(key=lambda b: -b["power"])

    def take(pool: list[dict], per_day: int, lo: int, hi: int) -> list[dict]:
        out, cnt = [], {}
        for b in pool:
            if cnt.get(day(b), 0) < per_day:
                out.append(b)
                cnt[day(b)] = cnt.get(day(b), 0) + 1
            if len(out) >= lo and sum(x["e"] - x["s"] + 0.4 for x in out) / sp >= need or len(out) >= hi:
                break
        return out if len(out) >= lo and sum(x["e"] - x["s"] + 0.4 for x in out) / sp >= need - 0.5 else []

    if kind == "core":
        people: dict[str, list[dict]] = {}
        for b in free:
            if _who(b):
                people.setdefault(_who(b), []).append(b)
        for who, pool in sorted(people.items(), key=lambda kv: -sum(x["power"] for x in kv[1][:5])):
            if len({day(b) for b in pool}) >= 2:
                sel = take(pool, 3, int(f["core_min"]), 5)
                if sel:
                    return f"{who} CORE:", sel[::-1]
        return None
    if kind == "top3":  # три самых мощных (9+), можно с одного-двух стримов
        sel = take([b for b in free if b["power"] >= 9], 2, 3, 3)
        return (f"ТОП-3 САМЫХ ЖЁСТКИХ МОМЕНТА КАЛАТАЯ", sel[::-1]) if len(sel) == 3 else None
    sel = take(free, 1, int(f["top_n"]), int(f["top_n"]))
    if not sel or len({day(b) for b in sel}) < 3:
        return None
    return f"ТОП-{len(sel)} МОМЕНТОВ С КАЛАТАЕМ", sel[::-1]


def build(title: str, sel: list[dict], vods: dict, cfg: dict) -> dict:
    """Скачать куски (те же окна, что смотрела Gemini, — время совпадает), смонтировать, 3 версии с баннером."""
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    parts, srcs, words = [], [], []
    for b in sel:
        src = WORK / f"{b['vod']}_{int(b['wa'])}.mp4"
        if not src.exists():
            kick.cut(vods[b["vod"]], b["wa"], b["wb"], src)
        dur = edit.duration(src)
        # суть: момент начинается с фразы-повода и кончается, когда фразу договорили (2–3 с «огрызки» были непонятны)
        lo, hi = max(0.0, b["s"] - 6), min(dur, b["e"] + 4)
        ws = transcribe.words(src, cfg, "exact", a=lo, b=hi)
        s = edit.phrase_start(max(0.0, b["s"] - 0.15), ws)
        if b["e"] - s < 5:  # слишком коротко — берём повод раньше
            s = max(lo, edit.phrase_start(max(0.0, b["e"] - 6.5), ws))
        e = min(dur, edit.phrase_end(b["e"] + 0.25, ws, fwd=3.0), s + 12)
        b["cs"], b["ce"] = round(s, 2), round(e, 2)
        parts.append((src, s, e))
        srcs.append(src)
        words.append((s, e, [w for w in ws if s <= w[1] < e]))
    base = f"comp_{sel[-1]['vod']}_{int(sel[-1]['wa'] + sel[-1]['s'])}"
    whats = [fix_spelling(b["what"].upper(), cfg) for b in sel]
    main = edit.compilation(parts, title, WORK / f"{base}_main.mp4", cfg, whats)
    beeps = edit.bleeps_parts(words, cfg)
    bn = cfg["banners"]
    files = edit.versions(main, beeps, cfg, base, bool(cfg["formats"].get("banner", True)))
    main.unlink(missing_ok=True)
    for x in set(srcs):
        x.unlink(missing_ok=True)
    log(f"   🎞 подборка «{title}»: {len(sel)} моментов, {edit.duration(files['tiktok']):.1f} с")
    return {"files": files, "beeps": beeps}


def build_main(title: str, sel: list[dict], vods: dict, cfg: dict) -> tuple[Path, list, list]:
    """Только монтаж (для проверки комиссией до баннеров). → (файл, пики мата, исходники)."""
    WORK.mkdir(exist_ok=True)
    parts, srcs, words = [], [], []
    for b in sel:
        src = WORK / f"{b['vod']}_{int(b['wa'])}.mp4"
        if not src.exists():
            kick.cut(vods[b["vod"]], b["wa"], b["wb"], src)
        dur = edit.duration(src)
        lo, hi = max(0.0, b["s"] - 6), min(dur, b["e"] + 4)
        ws = transcribe.words(src, cfg, "exact", a=lo, b=hi)
        s = edit.phrase_start(max(0.0, b["s"] - 0.15), ws)
        if b["e"] - s < 5:
            s = max(lo, edit.phrase_start(max(0.0, b["e"] - 6.5), ws))
        e = min(dur, edit.phrase_end(b["e"] + 0.25, ws, fwd=3.0), s + 12)
        b["cs"], b["ce"] = round(s, 2), round(e, 2)
        parts.append((src, s, e))
        srcs.append(src)
        words.append((s, e, [w for w in ws if s <= w[1] < e]))
    base = f"comp_{sel[-1]['vod']}_{int(sel[-1]['wa'] + sel[-1]['s'])}"
    whats = [fix_spelling(b["what"].upper(), cfg) for b in sel]
    main = edit.compilation(parts, title, WORK / f"{base}_main.mp4", cfg, whats)
    tl = (parts[-1][1], parts[-1][2])  # тизер в начале: пики мата — сдвинуть на его длину
    tpk, _ = edit.loud_peak(parts[-1][0], *tl)
    ta = min(max(tl[0], tpk - 0.5), max(tl[0], tl[1] - 1.6))
    tw = [(ta, min(tl[1], ta + 1.6), [w for w in words[-1][2] if ta <= w[1] < ta + 1.6])]
    beeps = edit.bleeps_parts(tw + words, cfg)
    return main, beeps, srcs


def captions(title: str, sel: list[dict], vods: dict, beeps: list, cfg: dict) -> list[str]:
    e = html.escape
    tags = []
    for b in sel[::-1]:
        t = "#" + _who(b).lower().replace(" ", "")
        if len(t) > 2 and t not in tags and t not in ("#калатай",):
            tags.append(t)
    desc = f"Kick: kalatay3 {title.lower().rstrip(':')} #калатай #kalatay {' '.join(tags[:3])}".strip()
    lst = "\n".join(f"#{len(sel) - i} {e(b['who'])} — {e(fix_spelling(b['what'], cfg))} ({vods[b['vod']]['start']:%d.%m}, "
                    f"сила {b['power']})" for i, b in enumerate(sel))
    tiktok = f"🎵 <b>TikTok</b> · подборка\n<code>{e(desc)}</code>\n\n🎞 <b>{e(title)}</b>\n{lst}"
    insta = f"📸 <b>Instagram Reels</b>\n<code>{e(desc)}</code>"
    pik = ", ".join(f"{int(a) // 60}:{int(a) % 60:02d} «{e(w)}»" for a, _, w in beeps[:12]) or "мата не нашёл"
    yt_title = f"{title.rstrip(':').capitalize()} | Калатай #shorts"
    yt = (f"▶️ <b>YouTube Shorts</b> (запикано)\n<code>{e(yt_title)}</code>\n\n"
          f"🔇 Пик (проверь на слух): {pik}")
    return [tiktok, insta, yt]
