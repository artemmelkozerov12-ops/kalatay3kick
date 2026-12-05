"""«💡 Своя идея» (решение пользователя 05.12.2026): свой материал + своё задание → готовый монтаж.

Пользователь присылает боту 1–3 своих видео (кружок, видео или файл) и пишет, как смонтировать (подписью к видео
или отдельным сообщением). Бот:
1. качает видео из Telegram (Bot API отдаёт файлы до 20 МБ) и приводит их к одному виду (30 к/с, звук стерео);
2. Whisper расшифровывает речь; превью всех кусков подряд (360p) + расшифровка + задание → Gemini;
3. Gemini возвращает ТОЧНЫЙ план монтажа (`SCHEMA`): какие куски в каком порядке, скорость, кадр, стоп-кадры,
   надписи, эффекты (удар зума, тряска, серый, вспышка), субтитры, описания;
4. бот собирает вертикальное видео 1080×1920 и присылает версии TikTok / Instagram / YouTube (с пиком мата) —
   как обычные ролики. Ответ на ролик = правка: тот же материал (заново из Telegram по file_id), новый план.

Время в плане — секунды ОБЩЕЙ ленты материалов (материал 1 с нуля, материал 2 — сразу за ним и т.д.)."""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
from pathlib import Path

import httpx

from . import deliver, edit, telegram, transcribe, users
from .media import FF, duration
from .util import ROOT, log, utcnow

WORK = ROOT / "work" / "idea"
MAX_FILES = 3
MAX_MB = 20  # Bot API: getFile — только файлы до 20 МБ
W, H = 1080, 1920

_SPAN = {"type": "object", "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
         "required": ["start", "end"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "segments": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"},
            "speed": {"type": "number"},  # 1 — обычно, 0.5 — замедление, 1.5 — ускорение
            "frame": {"type": "string", "enum": ["fill", "fit"]},  # fill — на весь экран, fit — целиком на размытом фоне
            "x": {"type": "number"}, "y": {"type": "number"},  # куда смотреть (0..1 от ширины/высоты кадра)
            "zoom": {"type": "number"},  # 1 — без приближения, 1.5 — крупнее
            "hold": {"type": "number"}},  # стоп-кадр в конце куска, секунд (0 — нет)
            "required": ["start", "end", "speed", "frame", "x", "y", "zoom", "hold"]}},
        "texts": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "start": {"type": "number"}, "end": {"type": "number"},
            "pos": {"type": "string", "enum": ["top", "middle", "bottom"]}, "whole": {"type": "boolean"}},
            "required": ["text", "start", "end", "pos", "whole"]}},
        "effects": {"type": "array", "items": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["punch", "shake", "gray", "flash"]},
            "at": {"type": "number"}, "dur": {"type": "number"}},
            "required": ["type", "at", "dur"]}},
        "subtitles": {"type": "boolean"},
        "sub_color": {"type": "string", "enum": ["classic", "pink", "purple", "yellow", "blue", "green"]},
        "tiktok_desc": {"type": "string"}, "youtube_title": {"type": "string"},
        "answer": {"type": "string"},
    },
    "required": ["segments", "texts", "effects", "subtitles", "tiktok_desc", "youtube_title", "answer"],
}


# ---------- приём материала ----------
def media_of(m: dict) -> dict | None:
    """Видео из сообщения Telegram (видео, кружок, гифка, файл-видео) → {file_id, size, kind} или None."""
    for kind in ("video", "video_note", "animation"):
        if m.get(kind):
            v = m[kind]
            return {"file_id": v["file_id"], "size": int(v.get("file_size") or 0), "kind": kind}
    doc = m.get("document") or {}
    if str(doc.get("mime_type", "")).startswith("video/"):
        return {"file_id": doc["file_id"], "size": int(doc.get("file_size") or 0), "kind": "document"}
    return None


def _key(user: str) -> str:
    return f"idea_{user}"


def session(state, user: str) -> dict | None:
    """Текущая «своя идея» пользователя (материал и задание копятся, пока не будет и то и другое). 3 ч живёт."""
    s = state.flags.get(_key(user))
    if s and float(s.get("ts") or 0) < (utcnow().timestamp() - 3 * 3600):
        state.flags.pop(_key(user), None)
        return None
    return s


def start(state, user: str) -> None:
    state.flags[_key(user)] = {"files": [], "text": "", "ts": utcnow().timestamp()}


def add_media(state, user: str, med: dict, caption: str) -> str:
    """Пришло видео. → текст ответа пользователю."""
    s = session(state, user)
    if s is None:
        start(state, user)
        s = state.flags[_key(user)]
    if med["size"] > MAX_MB * 1024 * 1024:
        return (f"⚠️ Это видео {med['size'] / 1048576:.0f} МБ — Telegram даёт ботам скачивать только до {MAX_MB} МБ. "
                f"Скинь покороче или сожми (например, кружком или в 720p).")
    if len(s["files"]) >= MAX_FILES:
        return f"⚠️ Уже {MAX_FILES} видео — больше не беру. Напиши, как смонтировать."
    s["files"].append(med)
    s["ts"] = utcnow().timestamp()
    if caption:
        s["text"] = (s["text"] + "\n" + caption).strip()
    n = len(s["files"])
    if s["text"]:
        return f"💡 Материал {n} и задание принял — монтирую, пришлю минут через 5–10."
    return (f"📥 Видео {n} получил. Скинь ещё (всего до {MAX_FILES}) или напиши, как смонтировать: что оставить, "
            f"в каком порядке, какие надписи, где зум/замедление/серый экран, нужны ли субтитры.")


def add_text(state, user: str, text: str) -> str:
    s = session(state, user)
    s["text"] = (s["text"] + "\n" + text).strip()
    s["ts"] = utcnow().timestamp()
    if not s["files"]:
        return "📝 Задание записал. Теперь скинь видео (до 3: кружок, видео или файл)."
    return "💡 Принял — монтирую по твоему заданию, пришлю минут через 5–10."


def ready(state, user: str) -> bool:
    s = session(state, user)
    return bool(s and s["files"] and s["text"] and utcnow().timestamp() - s["ts"] > 3)


HELP = ("💡 <b>Своя идея</b> — монтирую из твоего материала, как скажешь.\n\n"
        "1. Скинь 1–3 видео: кружок, видео или файл (до 20 МБ каждое).\n"
        "2. Напиши, как смонтировать — подписью к видео или отдельным сообщением. Например:\n"
        "• «сначала второй кружок, потом первый с 0:03; сверху надпись КОГДА ДРУГ ОБЕЩАЛ ВЕРНУТЬ ДОЛГ»\n"
        "• «на словах „ну всё“ — стоп-кадр и серый экран, в конце зум на лицо, субтитры розовые»\n\n"
        "Пришлю версии для TikTok, Instagram и YouTube. Не так — ответь на ролик, что поправить.")


# ---------- скачивание и подготовка ----------
def _download(file_id: str, dest: Path) -> Path:
    tok = os.environ["TELEGRAM_BOT_TOKEN"]
    r = httpx.get(f"https://api.telegram.org/bot{tok}/getFile", params={"file_id": file_id}, timeout=60)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"Telegram не отдал файл: {j.get('description', r.status_code)}")
    url = f"https://api.telegram.org/file/bot{tok}/{j['result']['file_path']}"
    with httpx.stream("GET", url, timeout=300) as resp, dest.open("wb") as fh:
        resp.raise_for_status()
        for chunk in resp.iter_bytes(1 << 20):
            fh.write(chunk)
    return dest


def probe(path: Path) -> tuple[int, int, bool]:
    """(ширина, высота с учётом поворота телефона, есть ли звук)."""
    r = subprocess.run([FF, "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace")
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", r.stderr)
    w, h = (int(m.group(1)), int(m.group(2))) if m else (W, H)
    rot = re.search(r"rotat\w*\D*(-?\d+)", r.stderr)
    if rot and abs(int(rot.group(1))) % 180 == 90:
        w, h = h, w
    return w, h, " Audio:" in r.stderr


def normalize(src: Path, out: Path) -> Path:
    """Любое видео → 30 к/с, длинная сторона ≤ 1920, звук стерео 44,1 кГц (нет звука — тишина)."""
    w, h, aud = probe(src)
    s = min(1.0, 1920 / max(w, h))
    vw, vh = int(w * s) // 2 * 2, int(h * s) // 2 * 2
    args = ["-i", str(src)]
    if not aud:
        args += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
    args += ["-map", "0:v:0", "-map", "0:a:0" if aud else "1:a:0", "-shortest" if not aud else "-sn",
             "-vf", f"scale={vw}:{vh},fps=30,setsar=1", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", str(out)]
    edit._run(args, "подготовка материала")
    return out


def _gemini_proxy(mats: list[Path], out: Path) -> Path:
    """Все материалы подряд одним лёгким видео 640×360 (разные пропорции — с полями) — для Gemini."""
    ins, fc = [], []
    for i, p in enumerate(mats):
        ins += ["-i", str(p)]
        fc.append(f"[{i}:v]scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2,"
                  f"fps=15,setsar=1[v{i}];[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo[a{i}]")
    fc.append("".join(f"[v{i}][a{i}]" for i in range(len(mats))) + f"concat=n={len(mats)}:v=1:a=1[v][a]")
    edit._run(ins + ["-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset",
                     "veryfast", "-crf", "32", "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(out)], "превью для Gemini")
    return out


def prepare(files: list[dict], cfg: dict, tag: str) -> dict:
    """Скачать, подготовить, расшифровать. → {mats, offs, durs, dims, words (общая лента), proxy}."""
    WORK.mkdir(parents=True, exist_ok=True)
    mats, durs, dims, words, offs, t = [], [], [], [], [], 0.0
    for i, f in enumerate(files):
        raw = _download(f["file_id"], WORK / f"{tag}_raw{i}.mp4")
        m = normalize(raw, WORK / f"{tag}_m{i}.mp4")
        raw.unlink(missing_ok=True)
        d = duration(m)
        mats.append(m), durs.append(d), dims.append(probe(m)[:2]), offs.append(t)
        try:
            words += [(w, round(a + t, 2), round(b + t, 2)) for w, a, b in transcribe.words(m, cfg, "exact")]
        except Exception as e:
            log(f"   своя идея: расшифровка материала {i + 1} не вышла: {type(e).__name__}: {e}")
        t += d
    return {"mats": mats, "offs": offs, "durs": durs, "dims": dims, "words": words,
            "proxy": _gemini_proxy(mats, WORK / f"{tag}_proxy.mp4")}


# ---------- план ----------
def _describe(mat: dict, files: list[dict]) -> str:
    kinds = {"video_note": "кружок", "video": "видео", "animation": "гифка", "document": "видео-файл"}
    out = []
    for i, (o, d, (w, h)) in enumerate(zip(mat["offs"], mat["durs"], mat["dims"])):
        shape = "вертикальное" if h > w * 1.2 else "горизонтальное" if w > h * 1.2 else "квадратное"
        out.append(f"Материал {i + 1} ({kinds.get(files[i]['kind'], 'видео')}, {shape} {w}×{h}): "
                   f"на общей ленте {o:.2f}–{o + d:.2f} с (своё время 0:00 = {o:.2f} с ленты)")
    return "\n".join(out)


def ask_plan(brain, cfg: dict, mat: dict, files: list[dict], text: str, prev: dict | None = None) -> dict | None:
    tr = " ".join(f"{w}@{a:.1f}" for w, a, _ in mat["words"]) or "(речи нет)"
    user = (f"ЗАДАНИЕ АВТОРА:\n{text}\n\nМАТЕРИАЛ (в приложенном видео — все материалы подряд, это и есть общая "
            f"лента):\n{_describe(mat, files)}\nВсего {sum(mat['durs']):.2f} с.\n\nРасшифровка (слово@секунда ленты):\n{tr}")
    if prev:
        user += ("\n\nЭТО ПРАВКА уже готового ролика. Прошлый план:\n" + json.dumps(prev, ensure_ascii=False) +
                 "\nИзмени ТОЛЬКО то, что просит автор в задании выше, остальное оставь как было.")
    return brain.ask_text(cfg["idea_prompt"], user, SCHEMA, mat["proxy"])


def clean_plan(p: dict, mat: dict) -> dict:
    """Проверить план Gemini: куски — внутри одного материала, числа — в разумных пределах."""
    total = sum(mat["durs"])
    segs = []
    for s in p.get("segments") or []:
        try:
            a, b = max(0.0, float(s["start"])), min(total, float(s["end"]))
        except (KeyError, TypeError, ValueError):
            continue
        k = max(i for i, o in enumerate(mat["offs"]) if o <= a + 1e-6)
        b = min(b, mat["offs"][k] + mat["durs"][k])
        if b - a < 0.2:
            continue
        segs.append({"start": a, "end": b, "k": k, "speed": min(3.0, max(0.25, float(s.get("speed") or 1))),
                     "frame": s.get("frame") if s.get("frame") in ("fill", "fit") else "fill",
                     "x": min(1.0, max(0.0, float(s.get("x", 0.5)))), "y": min(1.0, max(0.0, float(s.get("y", 0.4)))),
                     "zoom": min(3.0, max(1.0, float(s.get("zoom") or 1))), "hold": min(3.0, max(0.0, float(s.get("hold") or 0)))})
    if not segs:  # Gemini ничего толком не выбрала — весь материал подряд
        segs = [{"start": o, "end": o + d, "k": i, "speed": 1.0, "frame": "fill", "x": 0.5, "y": 0.4, "zoom": 1.0,
                 "hold": 0.0} for i, (o, d) in enumerate(zip(mat["offs"], mat["durs"]))]
    return dict(p, segments=segs)


# ---------- монтаж ----------
def _atempo(sp: float) -> str:
    out, x = [], sp
    while x > 2.0:
        out.append("atempo=2.0")
        x /= 2.0
    while x < 0.5:
        out.append("atempo=0.5")
        x /= 0.5
    out.append(f"atempo={x:.4f}")
    return ",".join(out)


def timeline(segs: list[dict]):
    """→ (функция «секунда ленты → секунда ролика» (первое попадание) или None, длина ролика)."""
    offs, t = [], 0.0
    for s in segs:
        offs.append((s["start"], s["end"], s["speed"], t))
        t += (s["end"] - s["start"]) / s["speed"] + s["hold"]

    def f(x: float):
        for a, b, sp, o in offs:
            if a - 0.05 <= x <= b + 0.05:
                return o + (min(max(x, a), b) - a) / sp
        return None
    return f, t


def out_words(segs: list[dict], words: list) -> list[tuple[str, float, float]]:
    """Слова ленты → слова на времени готового ролика (для субтитров и пика)."""
    out, t = [], 0.0
    for s in segs:
        a, b, sp = s["start"], s["end"], s["speed"]
        for wd in words:
            w, ws, we = wd[0], wd[1], wd[2]
            if a - 0.05 <= ws < b:
                out.append((w, t + (ws - a) / sp, t + (min(we, b) - a) / sp) + tuple(wd[3:]))
        t += (b - a) / sp + s["hold"]
    return out


def render(mat: dict, p: dict, cfg: dict, out: Path) -> tuple[Path, list]:
    """План → вертикальное видео. → (файл, пики мата для YouTube)."""
    segs = p["segments"]
    ins, fc = [], []
    for i, s in enumerate(segs):
        m, o = mat["mats"][s["k"]], mat["offs"][s["k"]]
        iw, ih = mat["dims"][s["k"]]
        ins += ["-ss", f"{s['start'] - o:.3f}", "-t", f"{s['end'] - s['start']:.3f}", "-i", str(m)]
        z, cx, cy = s["zoom"], s["x"] * iw, s["y"] * ih
        if s["frame"] == "fill":  # на весь экран 9:16
            cw = min(iw, ih * W / H) / z
            ch = cw * H / W
        else:  # целиком (или приближенно) на размытом фоне
            cw, ch = iw / z, ih / z
        cw, ch = int(cw) // 2 * 2, int(ch) // 2 * 2
        x0 = int(min(max(cx - cw / 2, 0), iw - cw))
        y0 = int(min(max(cy - ch / 2, 0), ih - ch))
        hold = f",tpad=stop_mode=clone:stop_duration={s['hold']:.2f}" if s["hold"] > 0 else ""
        base = f"[{i}:v]setpts=(PTS-STARTPTS)/{s['speed']:.4f},fps=30"
        if s["frame"] == "fill":
            fc.append(f"{base},crop={cw}:{ch}:{x0}:{y0},scale={W}:{H}:flags=lanczos,setsar=1{hold}[v{i}]")
        else:
            fw, fh = (W, int(W * ch / cw) // 2 * 2) if ch / cw <= H / W else (int(H * cw / ch) // 2 * 2, H)
            fc.append(f"{base},crop={cw}:{ch}:{x0}:{y0},split=2[a{i}][b{i}]")
            fc.append(f"[a{i}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=28:6,"
                      f"eq=brightness=-0.18[bg{i}]")
            fc.append(f"[b{i}]scale={fw}:{fh}:flags=lanczos[fg{i}]")
            fc.append(f"[bg{i}][fg{i}]overlay=(W-w)/2:(H-h)/2,setsar=1{hold}[v{i}]")
        pad = f",apad=pad_dur={s['hold']:.2f}" if s["hold"] > 0 else ""
        fc.append(f"[{i}:a]asetpts=PTS-STARTPTS,{_atempo(s['speed'])},"
                  f"aformat=sample_rates=44100:channel_layouts=stereo,afade=t=in:d=0.02{pad}[au{i}]")
    n = len(segs)
    fc.append("".join(f"[v{i}][au{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vc][ac]")

    tmap, total = timeline(segs)
    fx = []
    for e in p.get("effects") or []:
        t = tmap(float(e.get("at", -1)))
        if t is not None:
            fx.append((e.get("type"), t, max(0.2, min(8.0, float(e.get("dur") or 0.6)))))
    flash = "+".join(f"max(0,1-abs(t-{t:.3f})/0.12)" for k, t, _ in fx if k == "flash") or "0"
    gray = "+".join(f"between(t,{t:.3f},{t + d:.3f})" for k, t, d in fx if k == "gray") or "0"
    punch = [t for k, t, _ in fx if k == "punch"]
    shake = [(t, d) for k, t, d in fx if k == "shake"] + [(t + 0.12, 0.35) for t in punch]
    pul = "+".join(f"min(clip((t-{t:.2f})/0.22,0,1),clip(({t + 1.6:.2f}-t)/0.35,0,1))" for t in punch) or "0"
    Z = f"(1+{float(cfg['edit']['zoom'])}*min(1,{pul}))" if punch else "1.0"
    sh = "+".join(f"between(t,{a:.2f},{a + d:.2f})" for a, d in shake)
    amp = int(cfg["edit"].get("shake", 14))
    cx = f"clip((iw-{W})/2+({sh})*{amp}*sin(t*97),0,iw-{W})" if sh else f"(iw-{W})/2"
    cy = f"clip((ih-{H})/2+({sh})*{amp}*cos(t*83),0,ih-{H})" if sh else f"(ih-{H})/2"
    if sh and not punch:
        Z = "1.04"  # для тряски нужен запас по краям

    cfg1 = dict(cfg, edit=dict(cfg["edit"], speed=1.0, _sub_color=p.get("sub_color") or "classic"))
    wo = out_words(segs, mat["words"])
    so = out_words(segs, mat.get("subs") or mat["words"])  # для субтитров — слова, проверенные Gemini
    events = []
    for x in p.get("texts") or []:
        txt = str(x.get("text") or "").strip()
        if not txt:
            continue
        if x.get("whole"):
            a, b = 0.0, total
        else:
            a, b = tmap(float(x.get("start", 0))), tmap(float(x.get("end", 0)))
            if a is None:
                continue
            b = b if b is not None and b > a + 0.3 else min(total, a + 2.5)
        style = {"top": "Hook", "middle": "Mid", "bottom": "What"}.get(x.get("pos"), "Hook")
        events.append((style, txt.upper() if style == "Hook" else txt, a, b))
    if p.get("subtitles") and so:
        events += edit.subtitle_events({"hook": (0.0, total + 1), "story": []}, so, cfg1)
    ass = out.with_suffix(".ass")
    edit._ass(ass, events, cfg, low=300)
    txt = ass.read_text(encoding="utf-8").replace(
        "[Events]", f"Style: Mid,{cfg['edit']['hook_font']},80,&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,0,0,0,0,"
                    f"100,100,0,0,1,8,4,5,60,60,0,1\n[Events]")
    ass.write_text(txt, encoding="utf-8")
    fc.append(f"[vc]eq=brightness='min(1,({flash})*1.1)':eval=frame,hue=s='1-0.97*min(1,{gray})',"
              f"eq=contrast=1.05:saturation=1.1,"
              f"scale=w='trunc({W}*{Z}/2)*2':h='trunc({H}*{Z}/2)*2':eval=frame,crop={W}:{H}:x='{cx}':y='{cy}',"
              f"ass='{edit._esc(ass)}':fontsdir='{edit._esc(ROOT / 'assets' / 'fonts')}',format=yuv420p[vf]")
    au = []
    for k, t in enumerate(punch if cfg["edit"].get("boom", True) else []):
        ms = int(max(t, 0) * 1000)
        fc.append(f"aevalsrc='0.9*sin(2*PI*(48+90*exp(-t*14))*t)*exp(-t*3.5)':d=1.3:s=44100,"
                  f"aformat=sample_rates=44100:channel_layouts=stereo,adelay={ms}|{ms}[bm{k}]")
        au.append(f"[bm{k}]")
    fc.append(f"[ac]{''.join(au)}amix=inputs={1 + len(au)}:duration=first:normalize=0,"
              f"loudnorm=I={cfg['edit']['loudness']}:TP=-1.5[ao]")
    edit._run(ins + ["-filter_complex", ";".join(fc), "-map", "[vf]", "-map", "[ao]", "-c:v", "libx264",
                     "-preset", "medium", "-crf", str(cfg["edit"]["crf"]), "-r", "30", "-c:a", "aac", "-b:a", "160k",
                     "-ar", "44100", "-movflags", "+faststart", "-map_metadata", "-1", str(out)], "своя идея")
    ass.unlink(missing_ok=True)
    return out, edit.bleeps_parts([(0.0, total + 1, [x[:3] for x in so])], cfg1)


def captions(p: dict, beeps: list) -> list[str]:
    e = html.escape
    note = f"💡 <b>Своя идея</b> · {e(str(p.get('answer', ''))[:300])}\n\n"
    pik = ", ".join(f"{telegram.hms(a)[2:]} «{e(w)}»" for a, _, w in beeps[:12]) or "мата не нашёл"
    return [note + f"🎵 <b>TikTok</b>\n<code>{e(p.get('tiktok_desc', ''))}</code>",
            f"📸 <b>Instagram Reels</b>\n<code>{e(p.get('tiktok_desc', ''))}</code>",
            f"▶️ <b>YouTube Shorts</b> (запикано)\n<code>{e(p.get('youtube_title', ''))}</code>\n\n🔇 Пик: {pik}"]


def make(files: list[dict], text: str, cfg: dict, brain, tag: str, prev: dict | None = None):
    """Материал + задание → (план, файлы версий, пики) или (None, текст ошибки, None)."""
    mat = prepare(files, cfg, tag)
    try:
        p = ask_plan(brain, cfg, mat, files, text, prev)
        if not p:
            return None, "⛔ Gemini сейчас упёрлась в лимиты — пришли задание ещё раз чуть позже.", None
        p = clean_plan(p, mat)
        if p.get("subtitles") and mat["words"]:  # Whisper путает суржик — Gemini слушает и правит слова
            try:
                fw = brain.fix_words(mat["proxy"], mat["words"])
                if fw:
                    mat["subs"] = fw
            except Exception as e:
                log(f"   своя идея: проверка субтитров не вышла: {type(e).__name__}: {e}")
        log(f"💡 своя идея: кусков {len(p['segments'])}, надписей {len(p.get('texts') or [])}, "
            f"эффектов {len(p.get('effects') or [])} — {str(p.get('answer', ''))[:120]}")
        main, beeps = render(mat, p, cfg, WORK / f"{tag}_main.mp4")
        return p, main, beeps
    finally:
        for f in mat["mats"] + [mat["proxy"]]:
            f.unlink(missing_ok=True)


def run(state, cfg: dict, brain, user: str) -> None:
    """Собрать и прислать ролик по готовой «своей идее» пользователя."""
    s = state.flags.pop(_key(user), None)
    if not s:
        return
    telegram.use(users.chats(state).get(user, ""))
    tag = f"i{int(utcnow().timestamp())}"
    try:
        p, main, beeps = make(s["files"], s["text"], cfg, brain, tag)
    except Exception as e:
        log(f"   ⚠️ своя идея не удалась: {type(e).__name__}: {e}")
        telegram.message(f"⚠️ Не получилось смонтировать ({type(e).__name__}): {html.escape(str(e)[:300])}")
        return
    if p is None:
        telegram.message(main)
        state.flags[_key(user)] = s  # задание не теряем — можно просто повторить
        return
    send(state, cfg, user, p, main, beeps, s["files"], s["text"], tag)


def send(state, cfg: dict, user: str, p: dict, main: Path, beeps: list, files: list, text: str, tag: str,
         label: str = "💡") -> bool:
    banner = users.profile(state, cfg, user).get("banner", True)
    vs = edit.versions(main, beeps, cfg, tag, with_banner=banner)
    main.unlink(missing_ok=True)
    ok = deliver.send_now(state, vs, captions(p, beeps), "💡 " + str(p.get("youtube_title") or "Своя идея")[:60],
                          {"type": "idea", "to": user, "files": files, "text": text, "plan": p}, label)
    for f in vs.values():
        f.unlink(missing_ok=True)
    return ok


def fix(rec: dict, instr: str, state, cfg: dict, brain) -> str:
    """Правка своего ролика: тот же материал, прошлый план + новая просьба."""
    tag = f"i{int(utcnow().timestamp())}"
    prev = {k: v for k, v in (rec.get("plan") or {}).items() if k != "segments"}
    prev["segments"] = [{k: v for k, v in s.items() if k != "k"} for s in (rec.get("plan") or {}).get("segments", [])]
    p, main, beeps = make(rec["files"], rec["text"] + "\n\nПРАВКА: " + instr, cfg, brain, tag, prev)
    if p is None:
        return main
    user = rec.get("to", users.OWNER)
    telegram.use(users.chats(state).get(user, ""))
    if not send(state, cfg, user, p, main, beeps, rec["files"], rec["text"] + "\n\nПРАВКА: " + instr, tag, "✏️"):
        return "⚠️ Смонтировал, но не смог отправить."
    return "✅ " + str(p.get("answer", ""))
