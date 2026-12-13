"""Отправка в Telegram: альбом из 3 видео — TikTok, Instagram Reels, YouTube Shorts (запикано), у каждого своя
подпись (описание — в <code>, копируется тапом). Под альбомом — сообщение с кнопками «куда выложено»: нажал —
кнопка становится ✅. Отметки живут прямо в кнопках сообщения, в state.json их хранить не нужно."""
from __future__ import annotations

import html
import json
import os
import queue
import re
import threading
import time
from pathlib import Path

import httpx

from .util import log

LIMIT = 49 * 1024 * 1024  # Bot API принимает файлы до 50 МБ


def _api(method: str) -> str:
    return f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"


_loc = threading.local()  # чат, в который шлёт ЭТОТ поток сейчас (пусто — хозяину); у каждого потока свой
allowed: dict[str, str] = {}  # id чата → ключ пользователя (owner, m1…) — кому бот отвечает


def use(chat_id: str) -> None:
    """Дальше главный поток шлёт в этот чат (хозяину или приглашённому)."""
    _loc.to = str(chat_id or "")


def _chat() -> str:
    return getattr(_loc, "to", "") or os.environ["TELEGRAM_ADMIN_ID"]


def message(text: str) -> None:
    """Сообщение-уведомление. Никогда не роняет бота: не отправилось — только запись в журнал."""
    try:
        r = httpx.post(_api("sendMessage"), data={"chat_id": _chat(), "text": text, "parse_mode": "HTML",
                                                   "disable_web_page_preview": "true"}, timeout=60)
    except Exception as e:
        log(f"Telegram sendMessage: {type(e).__name__}: {e}")
        return
    if r.status_code != 200:
        log(f"Telegram sendMessage: HTTP {r.status_code} {r.text[:200]}")


def send_choice(p: Path, cap: str) -> list[int]:
    """Вариант ролика с кнопкой «✅ Выложил этот вариант» (бот запоминает, какие хуки автор выбирает)."""
    global last_error
    try:
        with p.open("rb") as fh:
            r = httpx.post(_api("sendVideo"), data={
                "chat_id": _chat(), "caption": cap[:1024], "parse_mode": "HTML", "supports_streaming": "true",
                "width": 1080, "height": 1920,
                "reply_markup": json.dumps({"inline_keyboard": [[{"text": "✅ Выложил этот вариант",
                                                                  "callback_data": "altpick"}]]})},
                files={"video": (p.name, fh, "video/mp4")}, timeout=600)
        return [r.json()["result"]["message_id"]] if r.status_code == 200 else []
    except Exception as e:
        last_error = f"{type(e).__name__}: {e}"[:200]
        return []


def _send_video(p: Path, cap: str) -> list[int]:
    """Одно видео отдельным сообщением (запасной путь, если альбом всё-таки тяжелее лимита)."""
    global last_error
    try:
        with p.open("rb") as fh:
            r = httpx.post(_api("sendVideo"), data={"chat_id": _chat(), "caption": cap[:1024], "parse_mode": "HTML",
                                                    "supports_streaming": "true", "width": 1080, "height": 1920},
                           files={"video": (p.name, fh, "video/mp4")}, timeout=600)
    except Exception as e:
        last_error = f"{type(e).__name__}: {e}"[:200]
        log(f"Telegram sendVideo: {last_error}")
        return []
    if r.status_code != 200:
        last_error = f"HTTP {r.status_code} {r.text[:200]}"
        log(f"Telegram sendVideo: {last_error}")
        return []
    return [r.json().get("result", {}).get("message_id", 0)]


def video(p: Path, cap: str, to: int = 0) -> tuple[int, str]:
    """Одно видео (ответом на сообщение to). → (id сообщения, file_id) или (0, "")."""
    data = {"chat_id": _chat(), "caption": cap[:1024], "parse_mode": "HTML", "supports_streaming": "true",
            "width": 1080, "height": 1920}
    if to:
        data["reply_parameters"] = json.dumps({"message_id": to, "allow_sending_without_reply": True})
    try:
        with p.open("rb") as fh:
            r = httpx.post(_api("sendVideo"), data=data, files={"video": (p.name, fh, "video/mp4")}, timeout=600)
        if r.status_code == 200:
            res = r.json()["result"]
            return res["message_id"], (res.get("video") or {}).get("file_id", "")
        log(f"Telegram sendVideo: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        log(f"Telegram sendVideo: {type(e).__name__}: {e}")
    return 0, ""


def download(file_id: str, dest: Path) -> Path:
    """Скачать файл, который уже есть в Telegram (Bot API отдаёт до 20 МБ)."""
    r = httpx.get(_api("getFile"), params={"file_id": file_id}, timeout=60)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"Telegram не отдал файл: {j.get('description', r.status_code)}")
    url = f"https://api.telegram.org/file/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{j['result']['file_path']}"
    with httpx.stream("GET", url, timeout=300) as resp, dest.open("wb") as fh:
        resp.raise_for_status()
        for chunk in resp.iter_bytes(1 << 20):
            fh.write(chunk)
    return dest


def edit_text(mid: int, text: str, kb: dict | None = None) -> bool:
    data = {"chat_id": _chat(), "message_id": mid, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": "true"}
    if kb:
        data["reply_markup"] = json.dumps(kb)
    try:
        return httpx.post(_api("editMessageText"), data=data, timeout=30).status_code == 200
    except Exception as e:
        log(f"Telegram editMessageText: {type(e).__name__}: {e}")
        return False


def voice(p: Path, cap: str, kb: dict | None = None) -> int:
    """Голосовое (образец звука для «предложи звуки…») с кнопкой выбора. → id сообщения или 0."""
    data = {"chat_id": _chat(), "caption": cap[:1024], "parse_mode": "HTML"}
    if kb:
        data["reply_markup"] = json.dumps(kb)
    try:
        with p.open("rb") as fh:
            r = httpx.post(_api("sendVoice"), data=data, files={"voice": (p.name, fh, "audio/ogg")}, timeout=120)
        if r.status_code == 200:
            return r.json()["result"]["message_id"]
        log(f"Telegram sendVoice: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        log(f"Telegram sendVoice: {type(e).__name__}: {e}")
    return 0


def edit_caption(mid: int, text: str) -> bool:
    """Поменять подпись (голосового/видео) и убрать кнопки."""
    try:
        return httpx.post(_api("editMessageCaption"), data={"chat_id": _chat(), "message_id": mid, "caption": text,
                                                            "parse_mode": "HTML"}, timeout=30).status_code == 200
    except Exception as e:
        log(f"Telegram editMessageCaption: {type(e).__name__}: {e}")
        return False


def album(items: list[tuple[Path, str]]) -> list[int]:
    """items: [(видео, подпись HTML)] — одним сообщением-альбомом. → id сообщений ([] — не отправилось).
    Файлы ужимаются до ~14 МБ (edit.max_mb), так что 3 версии всегда влезают в один альбом; если вдруг нет —
    тремя видео подряд, чтобы ролик не потерялся."""
    global last_error, last_id, last_files
    for p, _ in items:
        if p.stat().st_size > LIMIT:
            last_error = f"{p.name} больше 50 МБ"
            log(f"   {p.name} больше 50 МБ — Telegram не примет")
            return []
    if sum(p.stat().st_size for p, _ in items) > 47 * 1024 * 1024:
        ids = [i for p, cap in items for i in _send_video(p, cap)]
        last_id = ids[-1] if ids else 0
        last_files = []
        return ids if len(ids) == len(items) else []
    files, media = {}, []
    for i, (p, cap) in enumerate(items):
        files[f"f{i}"] = (p.name, p.open("rb"), "video/mp4")
        media.append({"type": "video", "media": f"attach://f{i}", "caption": cap[:1024], "parse_mode": "HTML",
                      "supports_streaming": True, "width": 1080, "height": 1920})
    try:
        r = httpx.post(_api("sendMediaGroup"), data={"chat_id": _chat(), "media": json.dumps(media)}, files=files,
                       timeout=600)
    except Exception as e:  # обрыв/таймаут/кривой адрес — не роняем весь цикл
        last_error = f"{type(e).__name__}: {e}"[:200]
        log(f"Telegram sendMediaGroup: {last_error}")
        return []
    finally:
        for f in files.values():
            f[1].close()
    if r.status_code != 200:
        last_error = f"HTTP {r.status_code} {r.text[:200]}"
        log(f"Telegram sendMediaGroup: {last_error}")
        return []
    res = r.json().get("result") or []
    ids = [m.get("message_id", 0) for m in res]
    last_files = [(m.get("video") or {}).get("file_id", "") for m in res]
    last_id = ids[-1] if ids else 0
    return ids


last_error = ""
last_files: list[str] = []  # file_id видео последнего альбома (по ним перепикиваем YouTube без перемонтажа)
last_id = 0  # id последнего отправленного видео — под ним кнопки «выложено»

# ---------- кнопки «Выложено» и «Исправить» ----------
OFF, ON = "⬜", "✅"


def _kb(done: bool) -> dict:
    return {"inline_keyboard": [[{"text": f"{ON if done else OFF} Выложено", "callback_data": "posted"},
                                 {"text": "✏️ Исправить", "callback_data": "fix"},
                                 {"text": "👎 Плохо", "callback_data": "bad"}],
                                [{"text": "🔤 Субтитры", "callback_data": "subs"},
                                 {"text": "🔁 Другой хук", "callback_data": "alt"},
                                 {"text": "🔇 Пик", "callback_data": "beep"}]]}


# быстрые правки кнопкой «✏️ Исправить» (код → просьба, как если бы пользователь написал её сам)
QUICK = {
    "early": ("⏪ Начать раньше", "начни на 3 секунды раньше — нужна завязка"),
    "late": ("⏩ Закончить позже", "закончи на 3 секунды позже — покажи реакцию до конца"),
    "short": ("✂️ Короче", "сделай короче: убери лишнее и паузы, оставь только суть"),
    "hook": ("🪝 Другой хук", "придумай другой, более цепляющий хук"),
    "wide": ("🔭 Шире кадр", "кадр шире — чтобы было видно всех"),
    "close": ("🔍 Крупнее", "камера крупнее на того, кто говорит"),
    "punch": ("💥 Удар зума", "стиль punch: удар зума и тряска на панчлайне"),
    "freeze": ("🧊 Стоп-кадр", "стиль freeze: стоп-кадр с наездом на панчлайне"),
    "replay": ("🔁 Повтор", "стиль replay: панчлайн ещё раз медленно и крупно"),
    "clean": ("🎞 Без эффектов", "стиль clean: без эффектов на панчлайне, чистый монтаж"),
}


def _quick_kb() -> dict:
    b = [{"text": t, "callback_data": f"fx:{k}"} for k, (t, _) in QUICK.items()]
    return {"inline_keyboard": [b[i:i + 3] for i in range(0, len(b), 3)]}


def _status(title: str, done: bool) -> str:
    if done:
        return f"✅ <b>Выложено</b> · {title}"  # (сообщения ролика бот сразу удаляет — чат не засоряется)
    return (f"📌 {title}\nВыложил — «Выложено». Поправить — «✏️ Исправить». Не нравится — «👎 Плохо» "
            f"(напишешь почему — удалю ролик и учту).")


def delete(ids: list[int], chat: str = "") -> int:
    """Удалить сообщения из чата (Telegram разрешает боту в личке в течение 48 ч). → сколько удалилось."""
    n = 0
    for i in ids:
        if not i:
            continue
        try:
            r = httpx.post(_api("deleteMessage"), data={"chat_id": chat or _chat(), "message_id": i}, timeout=30)
            n += int(r.status_code == 200 and bool(r.json().get("ok")))
        except Exception as e:
            log(f"Telegram deleteMessage: {type(e).__name__}: {e}")
    return n


def clean_choice(days: list[tuple[str, str, int]]) -> int:
    """Кнопки выбора дня для «Удалить невыложенные»: [(дата 2026-12-05, подпись, сколько роликов)]."""
    kb = [[{"text": f"{label} — {n} шт.", "callback_data": f"clean:{d}"}] for d, label, n in days]
    try:
        r = httpx.post(_api("sendMessage"), data={
            "chat_id": _chat(), "parse_mode": "HTML", "reply_markup": json.dumps({"inline_keyboard": kb}),
            "text": "🗑 За какой день удалить <b>невыложенные</b> ролики? Выложенные (✅) не трогаю, в базе вкуса всё "
                    "остаётся. Можно и текстом: «удали 03.12».\n<i>Telegram даёт боту удалять сообщения только "
                    "за последние 48 часов — старше удалить не выйдет.</i>"}, timeout=30)
        return r.json()["result"]["message_id"] if r.status_code == 200 else 0
    except Exception as e:
        log(f"Telegram clean_choice: {type(e).__name__}: {e}")
        return 0


_bad_asked: set[int] = set()  # id вопросов «почему плохо?» (чтобы ответить пользователю правильными словами)


def posted_buttons(title: str) -> int:
    """Под только что отправленным альбомом — сообщение с кнопками TikTok / Instagram / YouTube. → его id."""
    data = {"chat_id": _chat(), "text": _status(html.escape(title[:70]), False), "parse_mode": "HTML",
            "reply_markup": json.dumps(_kb(False))}
    if last_id:
        data["reply_parameters"] = json.dumps({"message_id": last_id, "allow_sending_without_reply": True})
    try:
        r = httpx.post(_api("sendMessage"), data=data, timeout=60)
        if r.status_code == 200:
            return r.json()["result"]["message_id"]
        log(f"Telegram кнопки: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        log(f"Telegram кнопки: {type(e).__name__}: {e}")
    return 0


def color_kb() -> dict:
    from .edit import SUB_COLORS
    b = [{"text": label, "callback_data": f"subc:{k}"} for k, (_, label) in SUB_COLORS.items()]
    return {"inline_keyboard": [b[:3], b[3:]]}


def reply_kb(text: str, kb: dict) -> int:
    """Сообщение с кнопками (например, цвета субтитров). → id."""
    try:
        r = httpx.post(_api("sendMessage"), data={"chat_id": _chat(), "text": text, "parse_mode": "HTML",
                                                  "reply_markup": json.dumps(kb)}, timeout=60)
        return r.json()["result"]["message_id"] if r.status_code == 200 else 0
    except Exception as e:
        log(f"Telegram reply_kb: {type(e).__name__}: {e}")
        return 0


def reply(text: str, to: int = 0, chat: str = "") -> int:
    """Короткий ответ на сообщение пользователя (никогда не роняет бота). → id ответа (0 — не ушёл)."""
    data = {"chat_id": chat or _chat(), "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if to:
        data["reply_parameters"] = json.dumps({"message_id": to, "allow_sending_without_reply": True})
    try:
        r = httpx.post(_api("sendMessage"), data=data, timeout=60)
        return r.json().get("result", {}).get("message_id", 0) if r.status_code == 200 else 0
    except Exception as e:
        log(f"Telegram reply: {type(e).__name__}: {e}")
        return 0


def _title_of(msg: dict) -> str:
    t = msg.get("text", "").split("\n")[0]
    for pre in ("✅ Выложено · ", "📌 ", "📌 Куда выложено? · ", "✅ Выложено везде · "):
        if t.startswith(pre):
            t = t[len(pre):]
    return t.strip()


def _on_press(q: dict) -> None:
    """«Выложено» — переключить ⬜/✅ (повторное нажатие снимает). «Исправить» — спросить, что поправить
    (ответ пользователя на этот вопрос главный поток сделает правкой этого ролика)."""
    msg, key = q.get("message") or {}, str(q.get("data", ""))
    note = "Это не твой бот 🙂"
    user = allowed.get(str((q.get("from") or {}).get("id")))
    cid = str((msg.get("chat") or {}).get("id", ""))
    if user and msg:
        if key.startswith("subc:"):
            inbox.put({"subc": key[5:], "mid": msg["message_id"], "user": user})
            note = "Перекрашиваю субтитры — пару минут"
        elif key.startswith("clean:"):
            _route({"clean": key[6:], "mid": msg["message_id"], "user": user})
            note = "Удаляю невыложенные…"
        elif key == "subs":
            inbox.put({"subs": msg["message_id"], "user": user})
            note = "Делаю версию с субтитрами — пару минут"
        elif key == "alt":
            inbox.put({"alt": msg["message_id"], "user": user})
            note = "Делаю вариант с другим хуком — пару минут"
        elif key == "altpick":
            _route({"altpick": msg["message_id"], "user": user})
            note = "Учёл: этот хук лучше ✅"
        elif key == "bad":
            r = httpx.post(_api("sendMessage"), data={
                "chat_id": cid, "parse_mode": "HTML",
                "text": "👎 Почему не нравится? Напиши <b>ответом на это сообщение</b> — например: «скучно, ни о чём», "
                        "«камера не туда», «хук не цепляет», «слишком длинно». Ролик удалю, а бот учтёт.",
                "reply_parameters": json.dumps({"message_id": msg["message_id"], "allow_sending_without_reply": True}),
                "reply_markup": json.dumps({"force_reply": True, "input_field_placeholder": "Почему плохо?"})},
                timeout=30)
            if r.status_code == 200:
                _bad_asked.add(r.json()["result"]["message_id"])
                _route({"bad": r.json()["result"]["message_id"], "to": msg["message_id"], "user": user})
            note = "Напиши, почему плохо"
        elif key == "fix":
            r = httpx.post(_api("sendMessage"), data={
                "chat_id": cid, "parse_mode": "HTML",
                "text": "✏️ <b>Что исправить?</b> Нажми готовый вариант или напиши <b>ответом на это сообщение</b> "
                        "(свайп влево) своими словами. Например: «фокус на монитор», «поменяй хук на …», "
                        "«убери первые 2 секунды», «запикай ещё …», «субтитры не нужны в начале».",
                "reply_parameters": json.dumps({"message_id": msg["message_id"], "allow_sending_without_reply": True}),
                "reply_markup": json.dumps(_quick_kb())}, timeout=30)
            if r.status_code == 200:  # вопрос → тот же ролик, что и сообщение с кнопками
                _route({"link": r.json()["result"]["message_id"], "to": msg["message_id"], "user": user})
            note = "Выбери вариант или напиши, что исправить"
        elif key.startswith("fx:") and key[3:] in QUICK:  # быстрая правка = как будто написал её ответом
            t, instr = QUICK[key[3:]]
            ack = reply(f"✏️ {t} — переделываю, пришлю новую версию минут через 5–15. Старую потом уберу.",
                        msg["message_id"], cid)
            inbox.put({"text": instr, "id": 0, "reply_to": msg["message_id"], "ack": ack, "user": user})
            note = "Переделываю…"
        elif key.startswith("pick:"):  # выбор из «предложи звуки…» (wish.offer)
            _route({"pick": key[5:], "mid": msg["message_id"], "user": user})
            note = "Ставлю во все следующие ролики ✅"
        elif key == "beep":
            _route({"beep": msg["message_id"], "user": user})
            note = "Список пиков — сейчас пришлю"
        else:
            done = not any(b.get("text", "").startswith(ON)
                           for row in (msg.get("reply_markup") or {}).get("inline_keyboard") or [] for b in row)
            httpx.post(_api("editMessageText"), data={
                "chat_id": msg["chat"]["id"], "message_id": msg["message_id"], "parse_mode": "HTML",
                "text": _status(html.escape(_title_of(msg)), done), "reply_markup": json.dumps(_kb(done))}, timeout=30)
            note = "Выложено ✅" if done else "Отметку снял"
            _route({"liked": msg["message_id"], "on": done, "user": user})  # «выложил» = понравилось → в базу вкуса
    httpx.post(_api("answerCallbackQuery"), data={"callback_query_id": q["id"], "text": note}, timeout=30)


# Текстовые сообщения пользователя (правки роликов) — главный поток забирает их отсюда между делами.
inbox: "queue.Queue[dict]" = queue.Queue()
# Быстрые дела (Выложено, Плохо, удалить, пик) — отдельный поток делает СРАЗУ, не дожидаясь конца монтажа
# (раньше «Выложено» ждало до 10 минут, пока главный поток домонтирует ролик).
fastq: "queue.Queue[dict]" = queue.Queue()
fast = None  # main.fast_handle(m) — делает быстрое дело; fast_wants(m) — его ли это сообщение
fast_wants = None


def _route(m: dict) -> None:
    try:
        if fast and fast_wants and fast_wants(m):
            fastq.put(m)
            return
    except Exception as e:
        log(f"Telegram быстрый поток: {type(e).__name__}: {e}")
    inbox.put(m)


def _fast_loop() -> None:
    while True:
        m = fastq.get()
        try:
            fast(m)
        except Exception as e:  # быстрое дело не удалось — пусть главный поток попробует по-старому
            log(f"⚡ быстрое дело не вышло: {type(e).__name__}: {e}")
            if "beep" not in m and "beeplist" not in m:
                inbox.put(m)


_groups: set = set()  # альбомы из нескольких видео — «принял» один раз на альбом


def _on_message(m: dict) -> None:
    from .idea import media_of
    med = media_of(m)
    if not m.get("text") and not med:
        return
    uid, cid = str((m.get("from") or {}).get("id")), str((m.get("chat") or {}).get("id"))
    user = allowed.get(uid)
    if user and med:  # «💡 Своя идея»: свой материал (видео / кружок / файл), подпись = задание
        g = m.get("media_group_id")
        if not g or g not in _groups:
            _groups.add(g)
            reply("📥 Видео получил — разбираю.", m["message_id"], cid)
        inbox.put({"media": med, "text": (m.get("caption") or "").strip(), "id": m["message_id"], "user": user,
                   "reply_to": (m.get("reply_to_message") or {}).get("message_id", 0)})
        return
    if not m.get("text"):
        return
    if not user:  # чужой: единственное, что можно, — подключиться по ссылке-приглашению хозяина
        if uid == cid and re.fullmatch(r"[A-Za-z0-9]{6,12}", m["text"].strip()):  # код приглашения вручную
            log("Telegram: кто-то прислал код приглашения")
            inbox.put({"join": cid, "code": m["text"].strip(),
                       "name": str((m.get("from") or {}).get("first_name", ""))[:30]})
        elif m["text"].startswith("/start") and uid == cid:
            parts = m["text"].split(" ", 1)
            log(f"Telegram: кто-то нажал Start ({'с кодом' if len(parts) > 1 else 'без кода'})")
            inbox.put({"join": cid, "code": parts[1].strip()[:40] if len(parts) > 1 else "",
                       "name": str((m.get("from") or {}).get("first_name", ""))[:30]})
        return
    to = (m.get("reply_to_message") or {}).get("message_id", 0)
    mm = {"text": m["text"].strip(), "id": m["message_id"], "reply_to": to, "ack": 0, "user": user}
    try:
        if fast and fast_wants and fast_wants(mm):  # список пиков / «почему плохо» / «⏸ Пауза» — сразу
            if to and to not in _bad_asked:
                mm["ack"] = reply("🔇 Принял — перепикиваю YouTube-версию, это секунд 20.", m["message_id"], cid)
            fastq.put(mm)
            return
    except Exception as e:
        log(f"Telegram быстрый поток: {type(e).__name__}: {e}")
    ack = 0
    if to in _bad_asked:
        ack = reply("👎 Понял. Удаляю ролик и учту это в следующих.", m["message_id"], cid)
    elif to:  # сразу отвечаем, что услышали: сама правка — когда главный поток освободится
        ack = reply("✏️ Принял, переделываю — пришлю новую версию минут через 5–15. Старую потом уберу.",
                    m["message_id"], cid)
    inbox.put(dict(mm, ack=ack))


def _poll() -> None:
    offset, warned = 0, False
    while True:
        try:
            r = httpx.post(_api("getUpdates"), data={"offset": offset, "timeout": 50,
                                                     "allowed_updates": json.dumps(["callback_query", "message"])},
                           timeout=70)
            if r.status_code == 409:  # стоит вебхук или токен слушает кто-то ещё
                if not warned:
                    log("Telegram: кнопки не слушаю — токен уже слушает другой процесс или вебхук (409)")
                    warned = True
                time.sleep(120)
                continue
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                try:
                    if u.get("callback_query"):
                        _on_press(u["callback_query"])
                    elif u.get("message"):
                        _on_message(u["message"])
                except Exception as e:
                    log(f"Telegram обновление: {type(e).__name__}: {e}")
        except Exception as e:
            log(f"Telegram getUpdates: {type(e).__name__}: {e}")
            time.sleep(15)


MENU = {"keyboard": [[{"text": "📊 Обучение"}, {"text": "🔎 Найти момент"}, {"text": "⚡ Пришли 3"}],
                     [{"text": "💡 Своя идея"}, {"text": "🗑 Удалить невыложенные"}]],
        "resize_keyboard": True, "is_persistent": True}


PAUSED: set = set()  # чаты на паузе: у них внизу «▶️ Продолжить» вместо «⏸ Пауза» (ведёт main)


def keyboard() -> dict:
    """Кнопки внизу чата; последняя — по состоянию паузы этого чата."""
    b = {"text": "▶️ Продолжить" if str(_chat()) in PAUSED else "⏸ Пауза"}
    return dict(MENU, keyboard=MENU["keyboard"] + [[b]])


def menu(text: str) -> None:
    """Сообщение с постоянными кнопками внизу чата (Обучение / Найти момент / Пришли 3)."""
    try:
        httpx.post(_api("sendMessage"), data={"chat_id": _chat(), "text": text, "parse_mode": "HTML",
                                              "disable_web_page_preview": "true", "reply_markup": json.dumps(keyboard())},
                   timeout=60)
    except Exception as e:
        log(f"Telegram menu: {type(e).__name__}: {e}")


def ask(text: str, to: int = 0, placeholder: str = "") -> int:
    """Вопрос с полем ответа (ответ пользователя придёт ответом на этот вопрос). → id вопроса."""
    data = {"chat_id": _chat(), "text": text, "parse_mode": "HTML",
            "reply_markup": json.dumps({"force_reply": True, "input_field_placeholder": placeholder[:60]})}
    if to:
        data["reply_parameters"] = json.dumps({"message_id": to, "allow_sending_without_reply": True})
    try:
        r = httpx.post(_api("sendMessage"), data=data, timeout=60)
        return r.json()["result"]["message_id"] if r.status_code == 200 else 0
    except Exception as e:
        log(f"Telegram ask: {type(e).__name__}: {e}")
        return 0


def me() -> str:
    """Имя бота (для ссылки-приглашения)."""
    try:
        return httpx.get(_api("getMe"), timeout=30).json()["result"]["username"]
    except Exception:
        return ""


def listen_buttons() -> None:
    """Слушать кнопки и сообщения в фоне, пока бот работает (между запусками Telegram копит их до 24 ч)."""
    threading.Thread(target=_poll, daemon=True, name="buttons").start()
    threading.Thread(target=_fast_loop, daemon=True, name="fast").start()


def hms(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


def captions(d: dict, cand: dict, vod: dict, beeps: list, start_abs: float, cfg: dict) -> list[str]:
    e = html.escape
    alt = "\n".join(f"{i}) {e(h)}" for i, h in enumerate(d.get("hooks_alt", [])[:3], 1))
    pn = d.get("_panel") or []
    panel = ("🧑‍🤝‍🧑 " + " · ".join(f"{e(str(x.get('who', ''))[:12])}: " + (
        "досмотрел" if float(x.get("swipe_at", 0) or 0) < 0 else f"ушёл на {x.get('swipe_at')} с") +
        (" 👍" if x.get("like") else "") for x in pn) + "\n") if pn else ""
    info = (f"⭐ {d['score']}/10 · {e(d.get('why', ''))}\n{panel}"
            f"🎯 {e(cand['source'])}: {e(cand['signal'])}\n"
            f"🕒 в записи {hms(start_abs)} · «{e(vod['title'][:60])}»")
    tiktok = (f"🎵 <b>TikTok</b>\n<code>{e(d['tiktok_desc'])}</code>\n\n"
              f"🪝 Хук: <b>{e(d['caption'].replace('*', ''))}</b>\nДругие варианты хука:\n{alt}\n\n{info}")
    insta = f"📸 <b>Instagram Reels</b>\n<code>{e(d['tiktok_desc'])}</code>"
    pik = ", ".join(f"{hms(a)[2:]} «{e(w)}»" for a, _, w in beeps[:12]) or "мата не нашёл"
    yt = (f"▶️ <b>YouTube Shorts</b> (запикано)\n<code>{e(d['youtube_title'])}</code>\n\n"
          f"🔇 Пик (проверь на слух, Whisper иногда ошибается): {pik}")
    return [tiktok, insta, yt]
