"""Правка готового ролика по просьбе пользователя.

Пользователь отвечает (свайп влево → «Ответить») на ролик или на сообщение с кнопками и пишет, что поменять:
«поменяй хук на ...», «начни на 3 секунды раньше», «запикай ещё слово ...», «убери #2» (подборка) и т.д.
Бот находит, как ролик был собран (state.recipes), Gemini переводит просьбу в новые параметры, ролик монтируется
заново и приходит новым альбомом с пометкой «✏️ Исправлено»."""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

from . import compile, deliver, edit, idea, kick, learn, sfx, telegram, transcribe, users, vebka, wish
from .brain import Brain
from .state import State
from .util import ROOT, Http, log

WORK, OUT = ROOT / "work", ROOT / "out"

_SPAN = {"type": "object", "properties": {"start": {"type": "number"}, "end": {"type": "number"}},
         "required": ["start", "end"]}
EDIT = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"}, "hooks_alt": {"type": "array", "items": {"type": "string"}},
        "hook": _SPAN, "story": {"type": "array", "items": _SPAN}, "zoom_at": {"type": "number"},
        "tiktok_desc": {"type": "string"}, "youtube_title": {"type": "string"},
        "framing": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["faces", "point", "wide", "close", "follow"]}, "x": {"type": "number"}},
            "required": ["mode", "x"]},
        "camera": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "number"}, "end": {"type": "number"},
            "mode": {"type": "string", "enum": ["faces", "point", "wide", "close", "follow"]}, "x": {"type": "number"}},
            "required": ["start", "end", "mode", "x"]}},
        "extra_bleeps": {"type": "array", "items": _SPAN}, "no_bleeps": {"type": "array", "items": {"type": "string"}},
        "title": {"type": "string"}, "drop": {"type": "array", "items": {"type": "integer"}},
        "whats": {"type": "array", "items": {"type": "string"}},
        "style": {"type": "string", "enum": ["punch", "freeze", "replay", "clean"]},
        # 09.12: «на 5-й секунде взрыв» — at = секунда ГОТОВОГО ролика (как видит автор, баннер посередине)
        "fx": {"type": "array", "items": {"type": "object", "properties": {
            "at": {"type": "number"}, "effect": {"type": "string", "enum": list(sfx.EFFECTS)}},
            "required": ["at", "effect"]}},
        "fx_clear": {"type": "boolean"},
        "answer": {"type": "string"},
    },
    "required": ["answer"],
}

HELP = ("✏️ Чтобы поправить ролик, нажми под ним «✏️ Исправить» (или ответь на него свайпом влево) и напиши, "
        "что изменить. Например:\n• «фокус на монитор, не видно, что крутят»\n• «поменяй хук на ТУАЛЕТНЫЙ ЭТИКЕТ ОТ КОЛОТАЯ»\n• «начни на 3 секунды раньше»\n"
        "• «запикай ещё, где пацан в шубе матерится»\n• «убери #2» (в подборке)\n\n"
        "⚡ Нужны ролики прямо сейчас — напиши «пришли 5».")


def handle(msg: dict, state: State, cfg: dict, brain: Brain, http: Http) -> None:
    """Одно сообщение пользователя из Telegram."""
    user = msg.get("user", users.OWNER)
    pid = state.posts.get(users.pk(user, msg.get("reply_to") or 0))
    low = msg["text"].strip().lower()
    url = learn.URL.search(msg["text"])
    rec0 = state.recipes.get(pid) if pid else None
    if vebka.wants(low) and (not pid or (rec0 or {}).get("type") == "vebka"):
        telegram.use(users.chats(state).get(user, ""))
        telegram.reply(vebka.on_text(state, user, low), msg["id"])
        return
    if rec0 and rec0.get("type") == "vebka" and not url:  # правка вебки = та же запись, другие реакции/кусок
        telegram.use(users.chats(state).get(user, ""))
        state.flags.setdefault("vebka_todo", []).append({"user": user, "file": rec0["file"]})
        telegram.reply("🎰 В вебке умею менять реакцию и кусок записи — делаю другой вариант. Точечные правки "
                       "(текст, эффекты) в этом формате пока не умею.", msg["id"])
        return
    if "своя идея" in low and len(low) < 20:
        telegram.use(users.chats(state).get(user, ""))
        idea.start(state, user)
        telegram.reply(idea.HELP, msg["id"])
        return
    menu = ("обучение", "найти момент", "пришли 3", "удалить невыложен", "найди", "пригласить")
    if not pid and idea.session(state, user) is not None and not any(x in low for x in menu):
        telegram.use(users.chats(state).get(user, ""))  # задание к своему материалу
        telegram.reply(idea.add_text(state, user, msg["text"].strip()), msg["id"])
        return
    if "удалить невыложен" in low or (low.startswith("удали") and not pid and re.search(r"\d{1,2}[./]\d{1,2}", low)):
        telegram.use(users.chats(state).get(user, ""))
        now = deliver._now(cfg)
        m = re.search(r"(\d{1,2})[./](\d{1,2})", low)
        if m:  # «удали 03.12» — сразу
            day = f"{now.year}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
            n, k = deliver.clean(state, cfg, user, day)
            telegram.delete([msg["id"], msg.get("ack", 0)])
            telegram.reply(f"🗑 За {m.group(1)}.{m.group(2)}: удалил невыложенных роликов — {n}"
                           + ("" if n else " (нечего удалять или старше 48 ч — Telegram не даёт)"))
            return
        from datetime import timedelta
        days = []
        for back, label in ((0, "Сегодня"), (1, "Вчера"), (2, "Позавчера")):
            d = now - timedelta(days=back)
            days.append((d.strftime("%Y-%m-%d"), f"{label} ({d:%d.%m})",
                         len(deliver.unposted(state, cfg, user, d.strftime("%Y-%m-%d")))))
        telegram.delete([msg["id"], msg.get("ack", 0)])
        telegram.clean_choice(days)
        return
    if "обучение" in low and len(low) < 20 or low in ("/learn", "/stats"):
        telegram.use(users.chats(state).get(user, ""))
        telegram.menu(learn.report(state, cfg, deliver._now(cfg).strftime("%Y-%m-%d"), user))
        return
    if user == users.OWNER and "найти момент" in low and len(low) < 20:
        telegram.ask("🔎 Что найти? Например: «найди, где Вамос злится», «где бабушка ругается», «где кто-то падает».",
                     msg["id"], "найди, где …")
        return
    if user == users.OWNER and low.startswith(("найди", "найти", "/find")):
        q = re.sub(r"^(/find|найди|найти)[\s,:—-]*", "", msg["text"].strip(), flags=re.I)
        state.flags["order"] = {"text": q[:120], "tried": 0}
        telegram.reply(f"🔎 Ищу: «{q[:120]}». Пришлю, как найду (обычно 15–60 минут). Пока ищу — обычные ролики ждут.",
                       msg["id"])
        return
    if url and pid:  # ссылка на выложенный ролик → слежу за просмотрами
        learn.track(url.group(0), pid, state)
        # чистый чат: вопрос «кинь ссылку», ссылка и «принял» — прочь; через час придёт отчёт по просмотрам
        telegram.delete([msg.get("reply_to", 0), msg["id"], msg.get("ack", 0)])
        return
    if url and not msg.get("reply_to"):  # пример идеального ролика
        telegram.reply("🎓 Разбираю пример — минута-две…", msg["id"])
        note = learn.URL.sub("", msg["text"]).strip()
        telegram.reply(learn.add_reference(url.group(0), note, state, cfg, brain, user), msg["id"])
        return
    if user == users.OWNER and not msg.get("reply_to") and re.match(r"^/?(пригласить|invite)", msg["text"].lower()):
        code, bot = users.invite(state), telegram.me()
        telegram.reply(f"🔗 Ссылка-приглашение (одноразовая): https://t.me/{bot}?start={code}\n\nПерешли её девушке: "
                       f"она открывает, жмёт Start — и бот начнёт присылать ей "
                       f"{cfg['formats'].get('guest_per_day', 5)} роликов в день "
                       f"{'с баннером, как у тебя' if cfg['formats'].get('guest_banner') else 'без баннера'} "
                       f"(свои моменты, не как у тебя).\n\n"
                       f"Если ссылка не сработает (например, она уже открывала бота) — пусть просто отправит боту "
                       f"сообщением код: <code>{code}</code>",
                       msg["id"])
        return
    want = re.search(r"(?:пришли|скинь|давай|ещ[её]|сейчас|кинь|⚡)\D{0,12}(\d{1,2})|^/now\s*(\d{1,2})", msg["text"].lower())
    if not msg.get("reply_to") and want:
        n = min(15, int(want.group(1) or want.group(2)))
        sent = deliver.now_batch(state, cfg, n, user=user)
        owe = n - sent
        state.flags["owe" if user == users.OWNER else f"owe_{user}"] = owe
        telegram.use(users.chats(state).get(user, ""))
        telegram.reply(f"⚡ Отправил {sent} из готовых." + (f" Ещё {owe} доделаю и пришлю сразу, как будут готовы."
                                                           if owe > 0 else "") +
                       (f"\n\n{deliver.status(state, cfg, user)}" if sent == 0 else ""), msg["id"])  # почему 0 — видно
        return
    if not pid and not msg.get("reply_to"):  # 09.12: любая просьба — делаю, меняю настройку или запоминаю правило
        telegram.use(users.chats(state).get(user, ""))
        ans, todo = wish.handle(msg["text"].strip(), state, cfg, brain, user)
        last = _last(state, user) if todo.get("clip") else None
        if last:  # «на 5-й секунде взрыв» без ответа на ролик → последний присланный ролик
            state.posts[users.pk(user, msg["id"])] = last
            rec = state.recipes[last]
            telegram.reply(f"✏️ Делаю в последнем ролике «{html.escape(str(rec.get('caption', ''))[:60])}» — пришлю "
                           f"новую версию минут через 5–15. Другой ролик — нажми «✏️ Исправить» под ним.", msg["id"])
            return handle(dict(msg, reply_to=msg["id"]), state, cfg, brain, http)
        telegram.reply(ans if not todo.get("clip") else "Не нашёл присланных роликов, которые можно поправить.",
                       msg["id"])
        if todo.get("send_now"):
            n = todo["send_now"]
            sent = deliver.now_batch(state, cfg, n, user=user)
            state.flags["owe" if user == users.OWNER else f"owe_{user}"] = n - sent
            telegram.use(users.chats(state).get(user, ""))
            if sent < n:
                telegram.message(f"⚡ Готовых было {sent}, ещё {n - sent} доделаю и пришлю.\n\n"
                                 f"{deliver.status(state, cfg, user)}")
        elif todo.get("offer"):  # «предложи звуки запикивания» → образцы голосовыми + кнопка выбора
            wish.offer(todo["offer"], cfg, WORK / "samples")
        elif todo.get("find") and user == users.OWNER:
            state.flags["order"] = {"text": todo["find"], "tried": 0}
        elif todo.get("report"):
            telegram.menu(learn.report(state, cfg, deliver._now(cfg).strftime("%Y-%m-%d"), user))
        elif todo.get("week"):
            telegram.message(learn.weekly(state, cfg, brain, user))
        state.save()
        return
    if not pid or pid not in state.recipes:
        why = "Не нашёл, к какому ролику это. " if msg.get("reply_to") else ""
        telegram.reply(f"{why}{HELP}\n\n{deliver.status(state, cfg, user)}", msg["id"])
        return
    rec = state.recipes[pid]
    log(f"✏️ правка: «{msg['text'][:80]}»")
    try:
        answer = idea.fix(rec, msg["text"], state, cfg, brain) if rec["type"] == "idea" else             (story if rec["type"] == "story" else comp)(rec, msg["text"], state, cfg, brain, http)
    except Exception as e:
        log(f"   ⚠️ правка не удалась: {type(e).__name__}: {e}")
        answer = f"⚠️ не получилось ({type(e).__name__}): {html.escape(str(e)[:200])}"
    if answer is None:
        answer = "⛔ Gemini сейчас упёрлась в лимиты — напиши эту просьбу ещё раз чуть позже."
    if answer.startswith("✅"):  # новая версия пришла (что сделано — в её подписи): старую и переписку убираем
        telegram.use(users.chats(state).get(user, ""))
        telegram.delete(rec.get("ids", []) + [msg.get("reply_to", 0), msg["id"], msg.get("ack", 0)])
    else:
        telegram.reply(answer, msg["id"])
    state.save()


def _last(state: State, user: str) -> str | None:
    """Последний присланный этому человеку ролик, который можно переделать."""
    for pid in reversed(list(state.recipes)):
        r = state.recipes[pid]
        if r.get("to", users.OWNER) == user and not r.get("deleted") and r.get("type") in ("story", "comp", "idea"):
            return pid
    return None


def _ask(brain: Brain, cfg: dict, instr: str, current: dict, transcript: str = "", dur: float = 0,
         video=None) -> dict | None:
    user = f"Просьба пользователя: {instr}\n\nСейчас у ролика:\n{json.dumps(current, ensure_ascii=False)}"
    if transcript:
        user += f"\n\nДлина куска: {dur:.0f} с. Расшифровка (слово@секунда):\n{transcript}"
    if video:
        user += "\n\nПриложено видео всего куска стрима (время в нём = время в расшифровке) — смотри, где что происходит."
    user += ("\n\nЭФФЕКТЫ (fx): если автор просит звук/вспышку/взрыв/тряску в какой-то момент — fx: [{at, effect}], "
             "at — секунда ГОТОВОГО ролика, как назвал автор («на 5-й секунде» → 5; «в конце» → 999; «на "
             "панчлайне / в самый смешной момент» → -1; НЕ время из расшифровки). effect: " + ", ".join(f"{k} ({sfx.SOUNDS.get(v[0], ('',))[0] or ''} "
                                                               f"{' '.join(v[1])})" for k, v in sfx.EFFECTS.items()) +
             ". Убрать все эффекты — fx_clear: true. Звук не из списка — возьми ближайший и скажи об этом в answer.")
    user += str(cfg.get("_rules") or "")  # правила автора (wish) — и в правках
    return brain.ask_text(cfg["edit_prompt"], user, EDIT, video)


def _span(x, dur: float) -> dict | None:
    try:
        a, b = float(x["start"]), float(x["end"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"start": a, "end": b} if 0 <= a < b <= dur + 0.5 else None


def apply(d: dict, e: dict, dur: float) -> dict:
    """Ответ монтажёра (Gemini) → новые параметры ролика d (что не меняли — как было)."""
    d = dict(d)
    for k in ("caption", "tiktok_desc", "youtube_title"):
        if str(e.get(k) or "").strip():
            d[k] = e[k].strip()
    if e.get("hooks_alt"):
        d["hooks_alt"] = e["hooks_alt"][:3]
    hook = _span(e.get("hook"), dur)
    if hook:
        d["hook"] = hook
    st = [x for x in (_span(y, dur) for y in e.get("story") or []) if x]
    if st and st != d.get("story"):
        d["story"], d["setup_at"], d["punch_at"] = st, None, None  # границы задал пользователь
    if e.get("style") in ("punch", "freeze", "replay", "clean"):
        d["style"] = e["style"]
    if isinstance(e.get("zoom_at"), (int, float)) and 0 <= e["zoom_at"] < dur:
        d["zoom_at"] = float(e["zoom_at"])
    old_mode = (d.get("framing") or {}).get("mode")
    if isinstance(e.get("framing"), dict) and e["framing"].get("mode") in ("faces", "point", "wide", "close", "follow"):
        d["framing"] = e["framing"]
    cam_new = isinstance(e.get("camera"), list) and e["camera"] and e["camera"] != d.get("camera")
    if cam_new:
        d["camera"] = e["camera"]
    elif (d.get("framing") or {}).get("mode") != old_mode and d.get("camera"):
        # 10.12: «шире»/«лицо обрезано» — Gemini сменила общий кадр, а план камеры оставила старым (он главнее) →
        # ролик выходил тем же. Новый кадр — на весь план камеры (время и x остаются).
        m = d["framing"]["mode"]
        d["camera"] = [dict(c, mode=m) for c in d["camera"]]
    return d


def story(rec: dict, instr: str | None, state: State, cfg: dict, brain: Brain, http: Http,
          preset: dict | None = None) -> str | None:
    """Перемонтаж ролика по просьбе instr (Gemini переводит в параметры). instr=None — тот же монтаж без Gemini
    (например, заменить баннер)."""
    vod = kick.find(http, cfg["channel"]["slug"], rec["vod"])
    if not vod:
        return "⚠️ Эта запись уже удалена с Kick — переделать не могу."
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    src = WORK / f"fix_{vod['id']}_{int(rec['a'])}.mp4"
    kick.cut(vod, rec["a"], rec["b"], src)
    try:
        dur = edit.duration(src)
        words = transcribe.words(src, cfg)
        d = dict(rec["d"])
        cur = {k: d.get(k) for k in ("caption", "hooks_alt", "hook", "story", "zoom_at", "framing", "tiktok_desc",
                                     "youtube_title", "style")}
        cur["framing"] = cur["framing"] or {"mode": "faces", "x": 0.5}
        cur["camera"] = d.get("camera") or []
        if instr is None:  # без изменений: тот же рецепт (новый баннер / набор версий)
            e = dict(preset or {"answer": "новый баннер"})  # preset — правка, заданная заранее (без Gemini)
        else:
            prx = edit.proxy(src, WORK / f"{src.stem}_360.mp4")  # Gemini видит, где что происходит (удар, монитор)
            e = _ask(brain, cfg, instr, cur, transcribe.as_text(words), dur, prx)
            prx.unlink(missing_ok=True)
            if not e:
                return None
        d = apply(d, e, dur)
        p = edit.plan(d, words, cfg, dur)
        if not p:
            return "⚠️ С такими границами ролик не собрать (слишком коротко) — попробуй по-другому."
        caption = rec["caption"]
        if d["caption"] != rec["d"].get("caption"):
            caption = rec.get("prefix", "") + d["caption"].upper()
        base = f"fix_{vod['start']:%m%d}_{int(rec['a'])}"
        segs = edit._segments(p)
        frame = d.get("framing")
        lay = edit.layout(src, max(0.0, min(x for x, _ in segs)), max(y for _, y in segs)) \
            if cfg["edit"].get("split") else None  # «вебка + игра» и в правке (раньше правка теряла раскладку)
        if cfg["edit"].get("split") and (d.get("layout") == "screen" or lay) and \
                (frame or {}).get("mode") not in ("wide", "close", "point"):
            frame = {"mode": "split", "x": 0.5}
        style = str(d.get("style") or "punch")
        pr = p if style == "punch" else dict(p, zoom_src=None)  # удар зума — только в «punch», как в main
        main = edit.render(src, pr, caption, WORK / f"{base}_main.mp4", cfg, end_text=rec.get("end_text", ""),
                           names=bool(cfg["formats"].get("names")), frame=frame,
                           shots=None if (frame or {}).get("mode") == "split" else edit.shots_of(d, dur),
                           dark=d.get("dark") if cfg["edit"].get("dark", True) else None, react=d.get("react"))
        exact = transcribe.words(src, cfg, "exact", a=max(0.0, min(x for x, _ in segs) - 0.5),
                                 b=max(y for _, y in segs) + 0.5)
        keep = {re.sub(r"[^\w]", "", w.lower()) for w in e.get("no_bleeps") or []}
        exact = [w for w in exact if re.sub(r"[^\w]", "", w[0].lower()) not in keep]
        extra = [("*", x["start"] - 0.1, x["end"] + 0.1) for x in (_span(y, dur) for y in e.get("extra_bleeps") or [])
                 if x]
        tp = edit.timeline_map(p, float(cfg["edit"]["speed"]))(p["zoom_src"]) if p.get("zoom_src") else None
        sty = edit.stylize(main, style, tp, cfg)  # стоп-кадр / повтор на панчлайне — по просьбе
        beeps = edit.shift_beeps(edit.bleeps(p, exact + edit.curse_words(d) + extra, cfg), sty)
        with_b = users.profile(state, cfg, rec.get("to", users.OWNER))["banner"]
        fx = [] if e.get("fx_clear") else list(d.get("fx") or [])
        if e.get("fx"):  # время автора (готовый ролик с баннером) → время ролика без баннера
            md, bd = edit.duration(main), edit.duration(ROOT / cfg["banners"]["tiktok"]) if with_b else 0.0
            for x in e["fx"]:
                if x.get("effect") not in sfx.EFFECTS or not isinstance(x.get("at"), (int, float)):
                    continue
                t = float(x["at"])  # -1 — панчлайн, 999 — конец, иначе секунда ролика, как видит автор
                t = (tp if tp is not None else md * 0.6) if t < 0 else                     md - 1.6 if t >= 900 else sfx.user_time_to_main(t, md, bd)
                fx.append({"at": round(max(0.0, min(t, md - 0.3)), 2), "effect": x["effect"]})
        d["fx"] = fx[-12:]
        files = edit.versions(main, beeps, cfg, base, with_b, fx=d["fx"])
        main.unlink(missing_ok=True)
        a_abs = rec["a"] + p["story"][0][0]
        note = html.escape(e.get("answer") or "")
        caps = [f"✏️ <b>Исправлено:</b> {note}\n\n{c}" for c in telegram.captions(d, rec["cand"], vod, beeps, a_abs, cfg)]
        ok = deliver.send_now(state, files, caps, d["caption"], dict(rec, d=d, caption=caption), "✏️")
        for f in files.values():
            f.unlink(missing_ok=True)
    finally:
        src.unlink(missing_ok=True)
    return f"✅ {html.escape(e.get('answer') or 'Готово')}" if ok else "⚠️ Переделал, но Telegram не принял видео."


def subs(rec: dict, state: State, cfg: dict, brain: Brain, http: Http, alt: bool = False):
    """Тот же ролик, но с субтитрами под голос (слова Whisper/Groq правит Gemini) — или (alt) со ВТОРЫМ хуком.
    → файл для TikTok или None."""
    import copy

    vod = kick.find(http, cfg["channel"]["slug"], rec["vod"])
    if not vod or rec.get("type") != "story":
        return None
    WORK.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    src = WORK / f"subs_{vod['id']}_{int(rec['a'])}.mp4"
    kick.cut(vod, rec["a"], rec["b"], src)
    try:
        dur = edit.duration(src)
        d = dict(rec["d"])
        if alt:
            h2 = d.get("hook2") or {}
            if not (h2.get("start") is not None and 1.0 <= float(h2["end"]) - float(h2["start"]) <= 4.0):
                return None
            d["hook"] = {"start": float(h2["start"]), "end": float(h2["end"])}
        st = [x for x in d.get("story") or []] + ([d["hook"]] if d.get("hook") else [])
        a = max(0.0, min(float(x["start"]) for x in st) - 2) if st else 0.0
        b = max(float(x["end"]) for x in st) + 2 if st else dur
        if not alt and rec.get("subs_words"):  # правка автора по номерам — его слова, без нового распознавания
            fixed = [tuple(w[:4]) for w in rec["subs_words"]]
            words = [tuple(w[:3]) for w in rec["subs_words"] if len(w) < 5]  # вставленные автором — не для резов
        else:
            words = transcribe.words(src, cfg, "exact", a=a, b=b)
            prx = edit.proxy(src, WORK / f"{src.stem}_360.mp4")
            fixed = None if alt else brain.fix_words(prx, words, str(d.get("gist") or d.get("why") or ""))
            prx.unlink(missing_ok=True)
        p = edit.plan(d, words, cfg, dur)
        if not p:
            return None
        c2 = copy.deepcopy(cfg)
        c2["edit"]["subtitles"] = not alt
        base = f"{'alt' if alt else 'subs'}_{vod['start']:%m%d}_{int(rec['a'])}"
        cap = (d.get("hook2") or {}).get("caption", "").upper() if alt else (rec.get("caption") or d.get("caption", ""))
        main = edit.render(src, p, cap, WORK / f"{base}_main.mp4", c2,
                           end_text=rec.get("end_text", ""), frame=d.get("framing"), shots=edit.shots_of(d, dur),
                           words=fixed or words, dark=d.get("dark") if cfg["edit"].get("dark", True) else None,
                           react=d.get("react"))
        beeps = edit.bleeps(p, [w[:3] for w in (fixed or words)] + edit.curse_words(d), cfg)
        out = edit.versions(main, beeps, cfg, base, users.profile(state, cfg, rec.get("to", users.OWNER))["banner"])
        main.unlink(missing_ok=True)
        if alt:
            edit.LAST_YT = None
            for k, f in out.items():
                if k != "tiktok":
                    f.unlink(missing_ok=True)
            return out["tiktok"]
        used = [tuple(w) if len(w) > 3 else (w[0], w[1], w[2], False) for w in (fixed or words)]
        if rec.get("subs_words"):  # пометку «вставлено автором» сохраняем
            ins = {(str(w[0]), float(w[1])) for w in rec["subs_words"] if len(w) > 4}
            rec["subs_words"] = [list(w) + (["ins"] if (str(w[0]), float(w[1])) in ins else []) for w in used]
        else:
            rec["subs_words"] = [list(w) for w in used]
        edit.LAST_YT = None  # версия с субтитрами идёт мимо send_now — её пики не должны прилипнуть к другому ролику
        return out, edit.subtitle_index(p, used, c2)  # все версии + (номер слова, время в ролике, слово)
    finally:
        src.unlink(missing_ok=True)


def comp(rec: dict, instr: str, state: State, cfg: dict, brain: Brain, http: Http) -> str | None:
    vods = {v["id"]: v for v in kick.vods(http, cfg["channel"]["slug"])}
    sel = [dict(b) for b in rec["sel"] if b["vod"] in vods]
    if len(sel) < len(rec["sel"]):
        return "⚠️ Часть записей уже удалена с Kick — переделать подборку не могу."
    cur = {"title": rec["title"], "moments": [{"#": len(sel) - i, "who": b["who"], "what": b["what"]}
                                              for i, b in enumerate(sel)]}
    e = _ask(brain, cfg, instr, cur)
    if not e:
        return None
    title = (e.get("title") or rec["title"]).strip().upper()
    drop = set(e.get("drop") or [])
    sel = [b for i, b in enumerate(sel) if len(sel) - i not in drop]
    if len(sel) < 2:
        return "⚠️ После этого в подборке почти ничего не останется — не стал."
    whats = e.get("whats") or []
    if len(whats) == len(sel):
        for b, w in zip(sel, whats):
            b["what"] = str(w)[:60]
    if title.startswith("ТОП-"):
        title = re.sub(r"^ТОП-\d+", f"ТОП-{len(sel)}", title)
    res = compile.build(title, sel, vods, cfg)
    note = html.escape(e.get("answer") or "")
    caps = [f"✏️ <b>Исправлено:</b> {note}\n\n{c}" for c in compile.captions(title, sel, vods, res["beeps"], cfg)]
    ok = deliver.send_now(state, res["files"], caps, title, dict(rec, title=title, sel=sel), "✏️")
    for f in res["files"].values():
        f.unlink(missing_ok=True)
    return f"✅ {html.escape(e.get('answer') or 'Готово')}" if ok else "⚠️ Переделал, но Telegram не принял видео."
