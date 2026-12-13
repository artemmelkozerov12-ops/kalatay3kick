"""«🎰 Вебка» (13.12.2026) — рекламный формат кампании Колотая: сверху Upgrader, снизу вебка с его реакцией, БЕЗ баннера.

Автор присылает боту запись экрана Upgrader (ЧИСТУЮ, без чужой вебки) → бот:
1. Gemini находит в записи апгрейды: сумма ставки, цель, секунда результата, выигрыш/проигрыш;
2. ПРАВИЛО КАМПАНИИ: любой апгрейд дороже `vebka.max_sum` (40 000) — ролик не делаем. Суммы читаются дважды
   (видео и отдельно крупные стоп-кадры), берётся большее; сумма не прочиталась — тоже не делаем;
3. берёт из записей Колотая куски, где он крутит кейсы/апгрейды (копилка `state.beats`), вырезает вебку,
   Gemini отмечает радость/досаду по секундам — реакции совмещаются с результатами апгрейдов;
4. монтаж 1080×1920 → версии TikTok и YouTube (с пиком мата).
Записи других стримеров бот сам не качает: это чужой контент (решение при разработке 13.12)."""
from __future__ import annotations

import html
import re
from pathlib import Path

from . import deliver, edit, idea, kick, telegram, transcribe, users
from .media import duration
from .util import ROOT, log, utcnow

WORK = ROOT / "work"
W, H = edit.W, edit.H
GAMBLE = re.compile(r"апгр[еэ]й|upgrad|кейс|рулет|скин", re.I)

HELP = ("🎰 <b>Вебка</b> — сверху Upgrader, снизу реакция Колотая, без баннера.\n\n"
        "Скинь сюда запись экрана Upgrader (до 20 МБ, 15–90 секунд, 2–5 апгрейдов). Нужна <b>чистая</b> запись — "
        "только сайт, без чужой вебки.\n\n"
        "Я сам:\n• проверю правило: ни одного апгрейда дороже 40 000 (есть хоть один — ролик не сделаю);\n"
        "• подберу реакции Колотая под выигрыши и проигрыши;\n• пришлю версии для TikTok и YouTube.\n\n"
        "Потом можно написать «ещё вебку» — сделаю из той же записи с другими реакциями.")

SCAN = {"type": "object", "properties": {
    "is_upgrader": {"type": "boolean"}, "has_webcam": {"type": "boolean"},
    "box": {"type": "array", "items": {"type": "integer"}},
    "upgrades": {"type": "array", "items": {"type": "object", "properties": {
        "start": {"type": "number"}, "result": {"type": "number"}, "win": {"type": "boolean"},
        "stake": {"type": "number"}, "target": {"type": "number"}, "readable": {"type": "boolean"}},
        "required": ["start", "result", "win", "stake", "target", "readable"]}},
    "caption": {"type": "string"}, "desc": {"type": "string"}, "yt": {"type": "string"}},
    "required": ["is_upgrader", "has_webcam", "box", "upgrades", "caption", "desc", "yt"]}
SUMS = {"type": "object", "properties": {"stakes": {"type": "array", "items": {"type": "object", "properties": {
    "n": {"type": "integer"}, "stake": {"type": "number"}, "readable": {"type": "boolean"}},
    "required": ["n", "stake", "readable"]}}}, "required": ["stakes"]}
REACT = {"type": "object", "properties": {
    "ok": {"type": "boolean"}, "why": {"type": "string"}, "names_site": {"type": "boolean"},
    "events": {"type": "array", "items": {"type": "object", "properties": {
        "t": {"type": "number"}, "kind": {"type": "string", "enum": ["win", "lose"]}, "power": {"type": "integer"}},
        "required": ["t", "kind", "power"]}}}, "required": ["ok", "why", "names_site", "events"]}


def num(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ")


# ---------- разговор ----------
def wants(text: str) -> bool:
    """«вебка», «🎰 Вебка», «сделай вебку», «ещё вебку» — но не длинная просьба, где слово просто встретилось."""
    return bool(re.search(r"вебк", text, re.I)) and len(text) < 30


def start(state, user: str) -> None:
    state.flags[f"vebka_{user}"] = utcnow().timestamp()


def waiting(state, user: str) -> bool:
    return utcnow().timestamp() - float(state.flags.get(f"vebka_{user}") or 0) < 3600


def on_text(state, user: str, text: str) -> str:
    """Сообщение «вебка»/«ещё вебку» → ответ. «Ещё» ставит в работу прошлую запись."""
    last = (state.flags.get("vebka_last") or {}).get(user)
    if re.search(r"ещ[её]", text, re.I) and last:
        state.flags.setdefault("vebka_todo", []).append({"user": user, "file": last})
        return "🎰 Делаю ещё одну вебку из прошлой записи, с другими реакциями. Минут 5–15."
    start(state, user)
    return HELP


def on_media(state, user: str, med: dict) -> str:
    if med["size"] > idea.MAX_MB * 1024 * 1024:
        return (f"⚠️ Запись {med['size'] / 1048576:.0f} МБ, а Telegram даёт ботам скачивать только до {idea.MAX_MB} МБ. "
                f"Скинь покороче или сожми.")
    state.flags.pop(f"vebka_{user}", None)
    state.flags.setdefault("vebka_todo", []).append({"user": user, "file": med})
    return "🎰 Запись Upgrader получил. Проверяю суммы и подбираю реакции — минут 5–15."


# ---------- запись Upgrader ----------
def scan(brain, up: Path, cfg: dict) -> dict | None:
    """Что на записи: апгрейды с секундами и суммами."""
    prx = up.with_name(up.stem + "_hd.mp4")
    edit._run(["-i", str(up), "-vf", "scale='min(1280,iw)':-2,fps=10", "-c:v", "libx264", "-preset", "veryfast",
               "-crf", "27", "-maxrate", "1200k", "-bufsize", "1200k", "-c:a", "aac", "-b:a", "48k", "-ac", "1",
               str(prx)], "превью Upgrader")
    try:
        return brain.ask_text(cfg["vebka_prompt"], f"Длина записи {duration(up):.1f} с. Разбери её.", SCAN, prx)
    finally:
        prx.unlink(missing_ok=True)


def reread(brain, up: Path, ups: list[dict], at: float = 0.5) -> dict[int, float | None]:
    """Второе, независимое чтение сумм ставок: крупный стоп-кадр каждого апгрейда по 2 с. → {номер: сумма или None}."""
    out, ins, fc = up.with_name(up.stem + "_sum.mp4"), [], []
    for i, u in enumerate(ups):
        t = max(0.0, u["start"] + (u["result"] - u["start"]) * at)
        ins += ["-ss", f"{t:.2f}", "-t", "0.2", "-i", str(up)]
        fc.append(f"[{i}:v]trim=end_frame=1,setpts=0,loop=loop=19:size=1:start=0,setpts=N/10/TB,fps=10,setsar=1,"
                  f"format=yuv420p[v{i}]")
    fc.append("".join(f"[v{i}]" for i in range(len(ups))) + f"concat=n={len(ups)}:v=1:a=0[v]")
    edit._run(ins + ["-filter_complex", ";".join(fc), "-map", "[v]", "-c:v", "libx264", "-crf", "18", str(out)],
              "кадры с суммами")
    d = brain.ask_text(
        "Ты проверяешь суммы на сайте апгрейда скинов. В видео подряд стоп-кадры по 2 секунды, каждый — отдельный "
        "апгрейд. На кадре слева предмет(ы), которые ставят, в центре шанс, справа желаемый предмет. Для каждого кадра "
        "n (с 1) прочитай stake — сумму СЛЕВА под ставкой (если предметов несколько — ОБЩУЮ: крупная цифра в самом низу левой карточки, а не мелкие цены предметов), цифра в цифру. Пробел — "
        "разделитель тысяч, запятая — копейки: «25 052,39» = 25052.39. Не уверен хоть в одной цифре — readable=false.",
        f"Кадров: {len(ups)}.", SUMS, out)
    out.unlink(missing_ok=True)
    res: dict[int, float | None] = {i: None for i in range(len(ups))}
    for x in (d or {}).get("stakes") or []:
        if x.get("readable") and 1 <= int(x["n"]) <= len(ups) and float(x["stake"]) > 0:
            res[int(x["n"]) - 1] = float(x["stake"])
    return res


def grid(brain, up: Path, a: float, b: float) -> list[float] | None:
    """Последний рубеж: кадр каждые 3 с из куска a..b → все увиденные ставки. Ловит апгрейд, который scan пропустил."""
    out = up.with_name(up.stem + "_grid.mp4")
    n = max(2, int((b - a) / 3))
    edit._run(["-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(up), "-an", "-vf",
               f"fps=1/3,setpts=N/TB,fps=1,scale='min(1280,iw)':-2", "-c:v", "libx264", "-crf", "18", str(out)], "кадры для лимита")
    d = brain.ask_text(
        "Сайт апгрейда скинов, в видео каждую секунду новый стоп-кадр. Для каждого кадра n (с 1) прочитай stake — сумму "
        "в самом низу ЛЕВОЙ карточки (ставка), цифра в цифру; пробел — разделитель тысяч, запятая — копейки: "
        "«25 052,39» = 25052.39. Ставки на кадре нет (анимация, пусто) — stake=0 и readable=true. Видно, но не "
        "разобрать — readable=false.", f"Кадров около {n}.", SUMS, out)
    out.unlink(missing_ok=True)
    return [float(x["stake"]) for x in d.get("stakes") or [] if x.get("readable")] if d else None


def check_sums(ups: list[dict], reads: list[dict[int, float | None]], limit: float) -> str:
    """Правило кампании. reads — независимые чтения ставок. Хоть одно чтение больше лимита — отказ; иначе должны
    совпасть хотя бы два. → пусто, если всё в порядке, или причина отказа."""
    for i, u in enumerate(ups):
        xs = [float(u["stake"])] if u.get("readable") and float(u["stake"]) > 0 else []
        xs += [x[i] for x in reads if x.get(i)]
        at = telegram.hms(u["start"])[2:].lstrip(":")
        if xs and max(xs) > limit:
            return f"апгрейд на {at} — {num(max(xs))}, это больше {num(limit)}"
        good = [x for k, x in enumerate(xs) if any(abs(x - y) <= 0.01 * max(x, y) for n, y in enumerate(xs) if n != k)]
        if not good:
            return f"не смог точно прочитать сумму апгрейда на {at}"
        u["stake"] = max(good)
    return ""


def clean_ups(d: dict, dur: float) -> list[dict]:
    out = [u for u in d.get("upgrades") or [] if 0 <= float(u["start"]) < float(u["result"]) <= dur + 0.5]
    return sorted(out, key=lambda u: u["result"])


def windows(ups: list[dict], dur: float, longest: float) -> list[tuple[float, float, int]]:
    """Возможные куски записи [(с, по, апгрейдов)]: сначала где апгрейдов больше (выигрыш ценнее); конец — через 3 с
    после результата. Какой взять — решает то, под какой нашлись реакции."""
    opts = []
    for i, f in enumerate(ups):
        a = max(0.0, min(f["start"], f["result"] - 2) - 0.7, ups[i - 1]["result"] + 0.5 if i else 0.0)
        for j in range(i, len(ups)):
            b = min(dur, ups[j]["result"] + 3.0, ups[j + 1]["start"] if j + 1 < len(ups) else dur)
            b = max(b, min(dur, ups[j]["result"] + 2.0))
            if 12 <= b - a <= longest:
                opts.append((sum(1.6 if u["win"] else 1.0 for u in ups[i:j + 1]), a, b, j - i + 1))
    return [o[1:] for o in sorted(opts, key=lambda o: -o[0])]


# ---------- реакция ----------
def spots(state, vods: dict[int, dict], used: list) -> list[tuple[dict, float]]:
    """Где Колотай крутит кейсы/апгрейды: [(запись, секунда)], свежие и ещё не взятые — первыми."""
    out = []
    for b in sorted(state.beats, key=lambda b: (-int(b.get("power", 0)), -b["vod"])):
        t = b["wa"] + b["s"]
        if b["vod"] in vods and GAMBLE.search(str(b.get("what", ""))) and \
                not any(v == b["vod"] and abs(x - t) < 60 for v, x in used) and \
                not any(v["id"] == b["vod"] and abs(x - t) < 60 for v, x in out):
            out.append((vods[b["vod"]], t))
    return out


def corner(src: Path, a: float, b: float) -> tuple[list[int], float] | None:
    """Окошко вебки Колотая: всегда в левом верхнем углу и 16:9, размер меняется. Ищем размер, при котором нижняя и
    правая границы — чёткие неподвижные линии. → ([x, y, w, h] в 1920×1080, уверенность) или None."""
    import cv2
    import numpy as np
    fr = edit._frames(src, a, b, 1.5, 960, 540)
    if len(fr) < 4:
        return None
    g = np.array([cv2.GaussianBlur(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (3, 3), 0) for f in fr]).astype(np.int16)
    dy = (np.abs(g[:, 3:] - g[:, :-3]) > 14).mean(axis=0)  # доля кадров, где тут граница по вертикали
    dx = (np.abs(g[:, :, 3:] - g[:, :, :-3]) > 14).mean(axis=0)
    best = (0.0, 0)
    for h in range(130, 260):
        w = round(h * 16 / 9)
        sc = max(min((dy[h - 2 + o, 10:w - 6] > 0.6).mean(), (dx[10:h - 6, w - 2 + q] > 0.6).mean())
                 for o in (-1, 0, 1) for q in (-2, -1, 0, 1, 2) if w - 2 + q < dx.shape[1])
        if sc > best[0]:
            best = (float(sc), h)
    if best[0] < 0.5:
        return None
    h = best[1]
    return [4, 4, round(h * 16 / 9) * 2 - 12, h * 2 - 12], best[0]


def look(brain, src: Path, box: list[int], cfg: dict) -> dict | None:
    """Gemini смотрит ТОЛЬКО вебку: годится ли кусок и где радость/досада."""
    prx = src.with_name(src.stem + "_cam.mp4")
    x, y, w, h = box
    edit._run(["-i", str(src), "-vf", f"crop={w // 2 * 2}:{h // 2 * 2}:{x}:{y},scale=-2:360,fps=12", "-c:v", "libx264",
               "-preset", "veryfast", "-crf", "30", "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(prx)], "вебка для Gemini")
    try:
        return brain.ask_text(cfg["vebka_react_prompt"], f"Длина куска {duration(src):.1f} с.", REACT, prx)
    finally:
        prx.unlink(missing_ok=True)


def match(ups: list[dict], a: float, b: float, ev: list[dict], src_dur: float) -> tuple[float, list[tuple]]:
    """Совместить реакции с результатами. → (оценка 0–1, куски [(с, по, с реакции)] во времени записи a..b).
    Сначала один непрерывный кусок реакции; не совпало — реакция режется между апгрейдами."""
    res = [u for u in ups if a <= u["result"] <= b]
    if not res or not ev:
        return 0.0, []

    def near(off, u):  # реакция начинается через 0–1,2 с после результата
        return next((e for e in ev if e["kind"] == ("win" if u["win"] else "lose")
                     and -0.2 <= e["t"] - (u["result"] + off) <= 1.4), None)
    best = (0.0, [])
    for u in res:
        for e in ev:
            off = e["t"] - 0.5 - u["result"]
            if a + off < 0 or b + off > src_dur:
                continue
            hit = sum(1 for x in res if near(off, x)) / len(res)
            if hit > best[0]:
                best = (hit, [(a, b, a + off)])
    if best[0] >= 0.99:
        return best
    cuts, parts, hit, taken = a, [], 0, set()
    for i, u in enumerate(res):
        end = b if i == len(res) - 1 else min(u["result"] + 2.6, res[i + 1]["result"] - 1.5)
        cand = sorted(((-int(e["power"]), k) for k, e in enumerate(ev) if k not in taken and
                       e["kind"] == ("win" if u["win"] else "lose")
                       and cuts - u["result"] + e["t"] - 0.5 >= 0 and end - u["result"] + e["t"] - 0.5 <= src_dur))
        if not cand:
            return best
        taken.add(cand[0][1])
        hit += 1
        parts.append((cuts, end, cuts - u["result"] + ev[cand[0][1]]["t"] - 0.5))
        cuts = end
    return (hit / len(res) * 0.9, parts) if hit / len(res) * 0.9 > best[0] else best


# ---------- монтаж ----------
def render(up: Path, box: list[int], src: Path, cam: list[int], parts: list[tuple], caption: str, out: Path,
           cfg: dict) -> Path:
    """Сверху полоса с заголовком и Upgrader, снизу вебка. parts — [(с, по записи Upgrader, с реакции)]."""
    uw, uh, _ = idea.probe(up)
    x0, y0, x1, y1 = box
    bx, by = int(uw * x0 / 1000) // 2 * 2, int(uh * y0 / 1000) // 2 * 2
    bw, bh = int(uw * (x1 - x0) / 1000) // 2 * 2, int(uh * (y1 - y0) / 1000) // 2 * 2
    top = 190  # полоса под заголовок
    ph = min(1060, int(W * bh / bw)) // 2 * 2  # высота Upgrader на экране
    pw = min(W, int(ph * bw / bh)) // 2 * 2
    ch = min(960, H - top - ph) // 2 * 2  # вебка — остальное, но не больше половины экрана
    top = (H - ph - ch) // 2 * 2 if H - ph - ch > top else top
    cx, cy, cw0, ch0 = cam
    ccw = min(cw0, int(ch0 * W / ch)) // 2 * 2
    cch = min(ch0, int(ccw * ch / W)) // 2 * 2
    ccx = cx  # Колотай всегда сидит слева — кадр от левого края, чтобы он был целиком (по центру лиц его резало)
    a, b = parts[0][0], parts[-1][1]
    ins, fc = ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(up)], []
    for s, t, r in parts:
        ins += ["-ss", f"{r:.3f}", "-t", f"{t - s:.3f}", "-i", str(src)]
    n = len(parts)
    for i in range(1, n + 1):
        d = parts[i - 1][1] - parts[i - 1][0]
        fc.append(f"[{i}:v]fps=30,setpts=PTS-STARTPTS,crop={ccw}:{cch}:{ccx}:{int(cy + (ch0 - cch) / 2)},"
                  f"scale={W}:{ch}:flags=lanczos,unsharp=5:5:0.6,setsar=1[c{i}]")
        fc.append(f"[{i}:a]asetpts=PTS-STARTPTS,aformat=sample_rates=44100:channel_layouts=stereo,"
                  f"afade=t=in:d=0.04,afade=t=out:st={max(0, d - 0.05):.3f}:d=0.05[r{i}]")
    fc.append("".join(f"[c{i}][r{i}]" for i in range(1, n + 1)) + f"concat=n={n}:v=1:a=1[cam][rea]")
    ass = out.with_suffix(".ass")
    edit._ass(ass, [("Title", caption, 0.0, 3.5)] +
              ([("Mark", str(cfg["edit"]["_mark"]), 0.0, b - a)] if cfg["edit"].get("_mark") else []), cfg)
    fc.append(f"[0:v]fps=30,setpts=PTS-STARTPTS,crop={bw}:{bh}:{bx}:{by},split=2[u0][u1];"
              f"[u0]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=30:6,"
              f"eq=brightness=-0.15,setsar=1[bg];[u1]scale={pw}:{ph}:flags=lanczos,setsar=1[up];"
              f"[bg][up]overlay={(W - pw) // 2}:{top}[x];[x][cam]overlay=0:{top + ph}:eof_action=repeat,"
              f"ass='{edit._esc(ass)}':fontsdir='{edit._esc(ROOT / 'assets' / 'fonts')}',format=yuv420p[v]")
    fc.append("[0:a]asetpts=PTS-STARTPTS,aformat=sample_rates=44100:channel_layouts=stereo,volume=0.35[ua];"
              f"[rea][ua]amix=inputs=2:duration=first:normalize=0,loudnorm=I={cfg['edit']['loudness']}:TP=-1.5[ao]")
    edit._run(ins + ["-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[ao]", "-t", f"{b - a:.3f}", "-c:v",
                     "libx264", "-preset", "medium", "-crf", str(cfg["edit"]["crf"]), "-r", "30", "-c:a", "aac", "-b:a",
                     "160k", "-ar", "44100", "-movflags", "+faststart", "-map_metadata", "-1", str(out)], "вебка")
    ass.unlink(missing_ok=True)
    return out


def captions(d: dict, ups: list[dict], a: float, b: float, beeps: list) -> list[str]:
    e = html.escape
    sums = "\n".join(f"• {telegram.hms(max(0, u['start'] - a))[2:]} — {num(u['stake'])} → {num(u['target'])} "
                     f"({'выигрыш' if u['win'] else 'проигрыш'})"
                     for u in ups if a <= u["result"] <= b)
    tag = " #реклама 18+"
    note = (f"🎰 <b>Вебка</b> · без баннера\nСтавки (лимит 40 000 соблюдён, но сверь глазами перед подачей):\n{sums}\n"
            f"⚠️ Это реклама: включи в TikTok отметку «рекламный контент».\n\n")
    pik = ", ".join(f"{telegram.hms(x)[2:]} «{e(w)}»" for x, _, w in beeps[:12]) or "мата не нашёл"
    return [note + f"🎵 <b>TikTok</b>\n<code>{e(str(d.get('desc', '')) + tag)}</code>",
            f"▶️ <b>YouTube Shorts</b> (запикано)\n<code>{e(str(d.get('yt', ''))[:80] + tag)}</code>\n\n🔇 Пик: {pik}"]


def build(up: Path, state, cfg: dict, brain, http, used: list, skip: int = 0, strict: bool = True):
    """Запись → (файл, описание d, ups, a, b, пики, (vod, секунда)) или текст, почему не вышло."""
    v = cfg.get("vebka") or {}
    limit = float(v.get("max_sum", 40000))
    dur = duration(up)
    d = scan(brain, up, cfg)
    if not d:
        return "⛔ Gemini сейчас упёрлась в лимиты — напиши «ещё вебку» чуть позже, запись я сохранил."
    ups = clean_ups(d, dur)
    log(f"🎰 вебка: апгрейдов {len(ups)}: " + ", ".join(f"{u['result']:.0f}с {u['stake']:.0f}"
                                                      f"{'+' if u['win'] else '-'}" for u in ups))
    if not d.get("is_upgrader") or not ups:
        return "⚠️ На записи не вижу Upgrader с апгрейдами. Нужна запись экрана сайта, где видно ставку и результат."
    if strict and d.get("has_webcam"):
        return ("⚠️ На записи уже есть чья-то вебка — это чужой готовый ролик. Нужна чистая запись экрана Upgrader "
                "(только сайт): чужие ролики выплату не пройдут и ловят жалобы на авторские права.")
    reads = [reread(brain, up, ups)]
    bad = check_sums(ups, reads, limit)
    if bad.startswith("не смог"):  # одно чтение могло ошибиться — третье, с другого кадра
        reads.append(reread(brain, up, ups, 0.85))
        bad = check_sums(ups, reads, limit)
    if bad:
        return f"🚫 Ролик не делаю: {bad}. По правилам кампании такое видео подавать нельзя. Скинь другую запись."
    box = [int(x) for x in d.get("box") or []]
    if len(box) != 4 or box[2] - box[0] < 250 or box[3] - box[1] < 200 or min(box) < 0 or max(box) > 1000:
        box = [0, 0, 1000, 1000]
    if box[0] < 40 and box[2] > 960:  # почти вся ширина — берём всю, чтобы не срезать карточки предметов
        box[0], box[2] = 0, 1000
    wins = windows(ups, dur, float(v.get("max_video", 45)))
    if not wins:
        return "⚠️ Запись слишком короткая: нужен хотя бы один апгрейд целиком и не меньше 12 секунд."
    wins = wins[skip % len(wins):] + wins[:skip % len(wins)]  # «ещё вебку» — начинаем с другого куска
    vods = {x["id"]: x for x in kick.vods(http, cfg["channel"]["slug"]) if not x.get("live")}
    best, n = None, 0
    for vod, t in spots(state, vods, used)[:int(v.get("tries", 6))]:
        src = WORK / f"vebka_{vod['id']}_{int(t)}.mp4"
        try:
            kick.cut(vod, max(0, t - 55), t + 55, src)
            sd = duration(src)
            # окошко могли двигать — проверяем у момента и по краям; берём только часть, где оно на месте
            mid = min(55.0, sd / 2)
            c0 = corner(src, max(0, mid - 5), min(sd, mid + 5))
            lay = {"cam": c0[0]} if c0 else None
            cam = [int(x) // 2 * 2 for x in (lay or {}).get("cam") or []]
            rv = look(brain, src, cam, cfg) if cam else None
            n += 1
            ok = bool(rv and rv["ok"] and not rv["names_site"])
            sc, parts, rank = 0.0, [], 0.0
            for a, b, k in wins if ok else []:  # самый длинный кусок, где реакция есть на КАЖДЫЙ результат
                m, ps = match(ups, a, b, rv["events"], sd)
                if m >= 0.89 and k + m > rank:
                    sc, parts, rank = m, ps, k + m
            log(f"   реакция {vod['id']} {telegram.hms(t)}: "
                + (f"событий {len(rv['events'])}, подошло под {int(rank)} апгр." if ok else
                   f"не подходит ({(rv or {}).get('why', 'вебка не найдена')[:70]})"))
            if parts and (not best or rank > best[0]):
                if best:
                    best[1].unlink(missing_ok=True)
                best = (rank, src, cam, parts, vod["id"], t)
            if rank >= 3.8:  # реакции на 3+ апгрейда — лучше не ищем
                break
        except Exception as ex:
            log(f"   реакция {vod['id']}: {type(ex).__name__}: {ex}")
        if not best or best[1] != src:
            src.unlink(missing_ok=True)
    if not best:
        return (f"⚠️ Посмотрел {n} моментов, где Колотай крутит кейсы, — подходящих реакций под эти результаты нет. "
                f"Напиши «ещё вебку» после следующих стримов или скинь другую запись.")
    _, src, cam, parts, vid, t = best
    a, b = parts[0][0], parts[-1][1]
    seen = grid(brain, up, a, b)
    if not seen or max(seen) > limit:
        src.unlink(missing_ok=True)
        return (f"🚫 Ролик не делаю: на кадрах видна ставка {num(max(seen))} — больше {num(limit)}. Скинь другую запись."
                if seen else "⛔ Не смог перепроверить суммы (Gemini занята) — напиши «ещё вебку» чуть позже.")
    out = WORK / f"vebka_{int(utcnow().timestamp())}_main.mp4"
    cap = str(d.get("caption") or "КОЛОТАЙ И *АПГРЕЙД*").upper()
    render(up, box, src, cam, parts, cap, out, cfg)
    words = [w[:3] for w in transcribe.words(src, cfg, "exact")]
    cfg1 = dict(cfg, edit=dict(cfg["edit"], speed=1.0))
    beeps = edit.bleeps_parts([(r, r + e - s, words) for s, e, r in parts], cfg1)
    src.unlink(missing_ok=True)
    return out, d, ups, a, b, beeps, (vid, round(t))


def run(state, cfg: dict, brain, http) -> None:
    """Сделать одну вебку из очереди flags.vebka_todo и прислать."""
    todo = state.flags.get("vebka_todo") or []
    if not todo:
        return
    job = todo.pop(0)
    user, f = job["user"], job["file"]
    telegram.use(users.chats(state).get(user, ""))
    tag = f"v{int(utcnow().timestamp())}"
    raw, up = WORK / f"{tag}_raw.mp4", WORK / f"{tag}_up.mp4"
    WORK.mkdir(exist_ok=True)
    state.flags.setdefault("vebka_last", {})[user] = f
    used = state.flags.setdefault("vebka_used", [])
    try:
        telegram.download(f["file_id"], raw)
        idea.normalize(raw, up)
        r = build(up, state, cfg, brain, http, used, skip=int(f.get("done", 0)))
        if isinstance(r, str):
            telegram.message(r)
            return
        main, d, ups, a, b, beeps, spot = r
        files = edit.versions(main, beeps, cfg, tag, with_banner=False)
        main.unlink(missing_ok=True)
        title = str(d.get("caption") or "Вебка")
        if deliver.send_now(state, files, captions(d, ups, a, b, beeps), "🎰 " + title,
                            {"type": "vebka", "to": user, "file": f, "caption": title}):
            used.append(list(spot))
            del used[:-100]
            f["done"] = int(f.get("done", 0)) + 1
        for x in files.values():
            x.unlink(missing_ok=True)
    except Exception as e:
        log(f"   ⚠️ вебка не удалась: {type(e).__name__}: {e}")
        telegram.message(f"⚠️ Вебка не получилась ({type(e).__name__}): {html.escape(str(e)[:250])}")
    finally:
        raw.unlink(missing_ok=True)
        up.unlink(missing_ok=True)
