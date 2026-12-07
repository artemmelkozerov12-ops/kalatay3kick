"""Обучение бота — не только на кнопках автора, но и на живых примерах и на зрителях.

1. Примеры: автор присылает боту ссылку на ролик, который считает идеальным (TikTok/YouTube/Instagram, можно с
   фразой «чем крут»). Бот скачивает его, Gemini смотрит и пишет карточку стиля (хук, темп, камера, текст, звук,
   уроки) → state.refs. Уроки идут в подсказки выбора момента и проверки.
2. Зрители: после «Выложено» бот просит ссылку на выложенный ролик. Через ~1 ч и ~24 ч смотрит его просмотры,
   лайки, репосты → это самый сильный сигнал: ролики, которые залетели у зрителей, — образец (taste).
3. Отчёт «📊 Обучение» и вечерний отчёт в 23:00: что сделано за день, что бот понял, что залетело."""
from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

from .state import State
from .util import ROOT, log, utcnow

WORK = ROOT / "work"
URL = re.compile(r"https?://\S*(?:tiktok|youtu|instagram)\S*", re.I)
CARD = {
    "type": "object",
    "properties": {
        "about": {"type": "string"}, "hook": {"type": "string"}, "pace": {"type": "string"},
        "camera": {"type": "string"}, "text": {"type": "string"}, "sound": {"type": "string"},
        "why_works": {"type": "string"}, "lessons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["about", "hook", "pace", "camera", "text", "sound", "why_works", "lessons"],
}


def _download(url: str, out: Path) -> Path | None:
    import yt_dlp

    out.parent.mkdir(exist_ok=True)
    opts = {"quiet": True, "no_warnings": True, "outtmpl": str(out.with_suffix(".%(ext)s")),
            "format": "mp4/best", "max_filesize": 80 * 1024 * 1024}
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=True)
            p = Path(y.prepare_filename(info))
        return p if p.exists() else None
    except Exception as e:
        log(f"   пример: не скачал ({type(e).__name__}: {str(e)[:120]})")
        return None


def stats(url: str) -> dict | None:
    """Публичные цифры ролика (без скачивания видео)."""
    import yt_dlp

    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as y:
            i = y.extract_info(url, download=False)
        return {"views": i.get("view_count") or 0, "likes": i.get("like_count") or 0,
                "comments": i.get("comment_count") or 0, "shares": i.get("repost_count") or 0}
    except Exception as e:
        log(f"   просмотры: не открылось ({type(e).__name__})")
        return None


def add_reference(url: str, note: str, state: State, cfg: dict, brain, user: str = "owner") -> str:
    """Идеальный ролик автора → карточка стиля. → ответ пользователю."""
    from . import edit

    src = _download(url, WORK / "ref")
    if not src:
        return "⚠️ Не смог скачать ролик по ссылке (закрытый аккаунт или ссылка не та). Пришли другую."
    prx = edit.proxy(src, WORK / "ref_360.mp4")
    st = stats(url) or {}
    user = (f"Автор канала нарезок прислал этот ролик как ИДЕАЛЬНЫЙ пример. Его слова: «{note or '—'}». "
            f"Цифры ролика: {json.dumps(st, ensure_ascii=False)}.")
    card = brain._ask(prx, cfg["ref_prompt"], user, CARD)
    for p in (src, prx):
        p.unlink(missing_ok=True)
    if not card:
        return "⛔ Gemini сейчас занята — пришли ссылку ещё раз чуть позже."
    card.pop("model", None)
    state.refs = [r for r in state.refs if r.get("url") != url][-19:] + [
        {"url": url, "note": note[:200], "card": card, "stats": st, "to": user, "ts": utcnow().isoformat()}]
    state.flags["taste_dirty"] = True
    state.flags["taste_fresh"] = True
    les = "\n".join(f"• {x}" for x in card.get("lessons", [])[:6])
    return (f"🎓 <b>Разобрал пример</b> ({len(state.refs)} в базе)\n<i>{card.get('about', '')}</i>\n\n"
            f"🪝 Хук: {card.get('hook', '')}\n✂️ Темп: {card.get('pace', '')}\n🎥 Камера: {card.get('camera', '')}\n"
            f"🔊 Звук: {card.get('sound', '')}\n\n<b>Чему учусь:</b>\n{les}")


def competitors(state: State, cfg: dict, brain) -> int:
    """Раз в день: свежие топовые ролики других нарезчиков Колотая → разбор (приёмы, почему залетело) и список
    их моментов (чтобы не повторять их, а делать лучше). → сколько разобрано."""
    import yt_dlp

    lc = cfg.get("learn", {})
    seen = {r["url"] for r in state.refs}
    found = []
    for ch in lc.get("competitors", []):
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                                   "playlistend": 20}) as y:
                info = y.extract_info(f"https://www.tiktok.com/@{ch}", download=False)
        except Exception as e:
            log(f"   конкуренты: @{ch} не открылся ({type(e).__name__})")
            continue
        es = [e for e in info.get("entries") or [] if (e.get("view_count") or 0) >= int(lc.get("min_views", 20000))]
        es.sort(key=lambda e: -(e.get("view_count") or 0))
        for e in es[:2]:
            url = f"https://www.tiktok.com/@{ch}/video/{e['id']}"
            if url not in seen:
                found.append((e.get("view_count") or 0, ch, url))
    found.sort(reverse=True)
    n = 0
    for views, ch, url in found[: int(lc.get("per_day", 3))]:
        msg = add_reference(url, f"конкурент @{ch}, {views} просмотров — разбери, почему залетело, и как сделать ЛУЧШЕ",
                            state, cfg, brain)
        if state.refs and state.refs[-1]["url"] == url:
            state.refs[-1]["comp"] = ch
            n += 1
        log(f"   конкурент @{ch}: {views} просм. — {msg.splitlines()[0][:80]}")
    return n


def own_views(state: State, cfg: dict) -> int:
    """Свой TikTok (learn.own): последние ролики и их просмотры → находим, какой это рецепт (по описанию/заголовку,
    которые автор копирует из бота), и пишем просмотры в базу вкуса. Ссылки кидать не нужно. → сколько обновлено."""
    import re as _re

    import yt_dlp

    def toks(s: str) -> set[str]:
        return {w for w in _re.findall(r"[\wа-яёіїє]+", (s or "").lower()) if len(w) > 3 and w not in
                ("kalatay3", "калатай", "kalatay", "колотай", "kick")}

    n = 0
    for ch in cfg.get("learn", {}).get("own", []):
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True, "playlistend": 40}) as y:
                info = y.extract_info(f"https://www.tiktok.com/@{ch}", download=False)
        except Exception as e:
            log(f"   свой TikTok @{ch}: не открылся ({type(e).__name__})")
            continue
        for e in info.get("entries") or []:
            t = toks(e.get("description") or e.get("title") or "")
            if len(t) < 2:
                continue
            best, bs = None, 0.0
            for pid, r in state.recipes.items():
                d = r.get("d") or {}
                rt = toks(str(d.get("tiktok_desc") or "")) or toks(" ".join(str(x) for x in (
                    d.get("caption"), r.get("title"), r.get("caption"))))  # автор копирует описание из бота
                if rt:
                    sc = len(t & rt) / max(1, len(t | rt)) * 2  # ≈ доля общих слов с обеих сторон
                    if sc > bs:
                        best, bs = pid, sc
            if not best or bs < 0.9:
                continue
            views = int(e.get("view_count") or 0)
            url = f"https://www.tiktok.com/@{ch}/video/{e['id']}"
            v = state.views.setdefault(best, {"url": url, "added": utcnow().isoformat(), "checks": []})
            v["checks"] = (v["checks"] + [{"views": views, "likes": int(e.get("like_count") or 0),
                                           "shares": int(e.get("repost_count") or 0),
                                           "comments": int(e.get("comment_count") or 0), "at": utcnow().isoformat()}])[-4:]
            hit = next((f for f in state.feedback if f.get("pid") == best), None)
            if hit is None:  # выложил, но кнопку не нажал — всё равно «выложено» и учимся
                from .taste import add
                add(state, best, "good")
                hit = next((f for f in state.feedback if f.get("pid") == best), None)
            if hit is not None and hit.get("views") != views:
                hit["views"] = views
                n += 1
        state.flags["taste_dirty"] = True if n else state.flags.get("taste_dirty", False)
    return n


def taken_by_others(state: State) -> str:
    """Для подсказки Gemini: какие моменты уже выложили другие нарезчики (не повторять — делать своё и лучше)."""
    c = [r for r in state.refs if r.get("comp")][-15:]
    if not c:
        return ""
    return ("\n\nЭТИ МОМЕНТЫ УЖЕ ВЫЛОЖИЛИ ДРУГИЕ НАРЕЗЧИКИ — если в куске ТОТ ЖЕ момент, ok=false (нужны уникальные "
            "ролики); их приёмы можно брать, но делай лучше:\n" +
            "\n".join(f"- @{r['comp']}: {r['card'].get('about', '')[:120]}" for r in c))


def track(url: str, pid: str, state: State) -> None:
    """Следить за просмотрами выложенного ролика (проверки через ~1 ч и ~24 ч)."""
    state.views[pid] = {"url": url, "added": utcnow().isoformat(), "checks": []}


def check_views(state: State) -> list[tuple[str, dict, int]]:
    """Обновить цифры роликов, которым пора (1 ч, 24 ч после ссылки). → [(id рецепта, цифры, через сколько ч)]."""
    now, n = utcnow(), []
    for pid, v in list(state.views.items()):
        added = v["added"]
        due = [h for h in (1, 24) if (now - _dt(added)) >= timedelta(hours=h)]
        if len(v["checks"]) >= len(due) or len(v["checks"]) >= 2:
            continue
        s = stats(v["url"])
        if s:
            v["checks"].append(dict(s, at=now.isoformat()))
            for f in state.feedback:  # цифры — к оценке этого ролика (вкус учится на зрителях)
                if f.get("pid") == pid:
                    f["views"] = s["views"]
            state.flags["taste_dirty"] = True
            n.append((pid, s, 1 if len(v["checks"]) == 1 else 24))
    old = (now - timedelta(days=14)).isoformat()
    state.views = {k: v for k, v in state.views.items() if v["added"] >= old}
    return n


def views_note(state: State, pid: str, s: dict, hours: int) -> str:
    """Сообщение автору: сколько набрал ролик и как это по сравнению с остальными — и что бот из этого берёт."""
    rec = state.recipes.get(pid, {})
    title = ((rec.get("d") or {}).get("caption") or rec.get("title") or "ролик").replace("*", "")
    same = [v["checks"][-1]["views"] for k, v in state.views.items() if k != pid and v.get("checks")]
    avg = sum(same) / len(same) if same else 0
    cmp = ""
    if avg:
        r = s["views"] / max(avg, 1)
        cmp = (f" — это в {r:.1f}× больше среднего твоих 🔥 Бот возьмёт этот ролик за образец." if r >= 1.5 else
               f" — это в {1 / max(r, 0.01):.1f}× меньше среднего. Бот учтёт: такие моменты брать реже." if r <= 0.67
               else " — на уровне среднего.")
    er = (s["likes"] + s["shares"] * 2 + s["comments"] * 3) / max(s["views"], 1) * 100
    return (f"📈 <b>«{title[:60]}»</b> через {hours} ч: 👁 {s['views']:,} · ❤️ {s['likes']:,} · 🔁 {s['shares']:,} · "
            f"💬 {s['comments']:,} (вовлечённость {er:.1f}%){cmp}").replace(",", " ")


def _dt(s: str):
    from datetime import datetime
    return datetime.fromisoformat(s)


FILE = ROOT / "data" / "refs.json"  # примеры, разобранные вне бота (коммитятся в репозиторий, бот их не перезаписывает)


def all_refs(state: State) -> list[dict]:
    """Примеры из чата с ботом (state.refs) + из файла data/refs.json."""
    try:
        extra = json.loads(FILE.read_text(encoding="utf-8")) if FILE.exists() else []
    except Exception:
        extra = []
    seen = {r["url"] for r in state.refs}
    return [r for r in extra if r.get("url") not in seen] + state.refs


def prompt(state: State, user: str = "owner") -> str:
    """Для подсказок Gemini: уроки из примеров ЭТОГО человека + что залетело у его зрителей (у каждого своё)."""
    parts = []
    refs = [r for r in all_refs(state) if r.get("to", "owner") == user or r.get("comp")]
    les = [x for r in refs[-12:] for x in r["card"].get("lessons", [])[:3]]
    if les:
        parts.append("Уроки из ИДЕАЛЬНЫХ роликов, которые прислал автор (делай так же):\n" +
                     "\n".join(f"- {x}" for x in les[-18:]))
    hits = sorted((f for f in state.feedback if f.get("views") and f.get("to", "owner") == user),
                  key=lambda f: -f["views"])
    if hits:
        parts.append("Что реально залетело у ЗРИТЕЛЕЙ (просмотры — главный сигнал):\n" + "\n".join(
            f"- {f['views']} просм.: «{f['clip'].get('hook') or f['clip'].get('title', '')}» — "
            f"{f['clip'].get('about', '')[:90]}" for f in hits[:5] + hits[-3:]))
    return "\n".join(parts)


def report(state: State, cfg: dict, today: str, user: str = "owner") -> str:
    """«📊 Обучение»: что сделано, чему научился, что залетело (у каждого — своё)."""
    from .taste import rules
    fb = [f for f in state.feedback if f.get("to", "owner") == user]
    my_taste = rules(state, user)
    day = [f for f in fb if f.get("ts", "")[:10] >= (utcnow() - timedelta(days=1)).isoformat()[:10]]
    good, bad = sum(f["verdict"] == "good" for f in day), sum(f["verdict"] == "bad" for f in day)
    hits = sorted((f for f in fb if f.get("views")), key=lambda f: -f["views"])[:3]
    lines = [f"📊 <b>Обучение</b>",
             f"Сегодня роликов: <b>{state.daily.get(today, 0)}</b> · твоих оценок за сутки: 👍 {good} / 👎 {bad} · "
             f"всего оценок: {len(fb)} · примеров: {len(all_refs(state))} · слежу за просмотрами: {len(state.views)}"]
    if my_taste:
        lines += ["", "<b>Что я понял о твоём вкусе:</b>", my_taste[:1200]]
    if hits:
        lines += ["", "<b>Залетело у зрителей:</b>"] + [
            f"• {f['views']} просм. — «{f['clip'].get('hook') or f['clip'].get('title', '')}»" for f in hits]
    lines += ["", "Чтобы я учился быстрее: жми «Выложено» и кидай ссылку на ролик, «👎 Плохо» — с причиной; "
                  "присылай ссылки на идеальные ролики (разберу и буду делать так же)."]
    return "\n".join(lines)


WEEK = {"type": "object", "properties": {
    "works": {"type": "string"}, "fails": {"type": "string"}, "hook": {"type": "string"},
    "next": {"type": "array", "items": {"type": "string"}}}, "required": ["works", "fails", "hook", "next"]}


def weekly(state: State, cfg: dict, brain, user: str = "owner") -> str:
    """📅 Отчёт за неделю (07.12): сколько выложено, просмотры, лучшие и худшие ролики и — от Gemini — что общего у
    залетевших, что у провальных, что с хуками и что поменять на следующей неделе."""
    import html as _h

    since = (utcnow() - timedelta(days=7)).isoformat()
    fb = [f for f in state.feedback if f.get("to", "owner") == user and f.get("ts", "") >= since]
    posted = [f for f in fb if f.get("verdict") == "good"]
    bad = [f for f in fb if f.get("verdict") == "bad"]
    seen = [f for f in posted if f.get("views")]
    title = lambda f: str((f.get("clip") or {}).get("hook") or (f.get("clip") or {}).get("title") or "?").replace("*", "")
    lines = ["📅 <b>Отчёт за неделю</b>",
             f"Выложено: <b>{len(posted)}</b> · 👎 плохих: {len(bad)} · нашёл в твоём TikTok: {len(seen)}"]
    if seen:
        vs = sorted(seen, key=lambda f: -int(f["views"]))
        tot = sum(int(f["views"]) for f in vs)
        lines.append(f"Просмотров: <b>{tot:,}</b> · в среднем {tot // len(vs):,} на ролик".replace(",", " "))
        lines += ["", "🔥 <b>Лучшие:</b>"] + [f"• {f['views']} — «{_h.escape(title(f)[:70])}»" for f in vs[:3]]
        if len(vs) > 3:
            lines += ["", "🧊 <b>Слабые:</b>"] + [f"• {f['views']} — «{_h.escape(title(f)[:70])}»" for f in vs[-3:]]
        rows = "\n".join(f"{f['views']} просм. | хук: {title(f)} | о чём: {(f.get('clip') or {}).get('about', '')[:160]} | "
                         f"оценка бота {(f.get('clip') or {}).get('score', '?')} | кадр {(f.get('clip') or {}).get('framing', '?')}"
                         for f in vs[:25])
        badrows = "\n".join(f"👎 {title(f)} — причина: {f.get('comment', '')}" for f in bad[:10])
        d = brain.ask_text(
            "Ты аналитик TikTok-канала нарезок стримов Колотая. Автор жалуется: ролики плохо досматривают (досмотр < 50%), "
            "значит, проблема в первых 1–2 с (хук и заголовок сверху). По просмотрам роликов за неделю найди закономерности. "
            "works — что общего у лучших (тема, люди, тип хука, заголовок); fails — что общего у слабых; hook — какие хуки и "
            "заголовки держат, а какие нет, на примерах из списка; next — 3 конкретных изменения на следующую неделю "
            "(для бота: какие моменты брать/не брать, какой хук ставить). По-русски, коротко, без воды.",
            f"Ролики (просмотры | хук-заголовок | о чём | оценка бота | кадр):\n{rows}\n\nОценки автора:\n{badrows or '—'}",
            WEEK)
        if d:
            lines += ["", f"✅ <b>Что залетает:</b> {_h.escape(str(d.get('works', '')))}",
                      f"❌ <b>Что не заходит:</b> {_h.escape(str(d.get('fails', '')))}",
                      f"🪝 <b>Хуки:</b> {_h.escape(str(d.get('hook', '')))}",
                      "", "🎯 <b>На следующую неделю:</b>"] + [f"• {_h.escape(str(x))}" for x in d.get("next") or []][:4]
            state.flags["week_lessons"] = [str(x) for x in d.get("next") or []][:4]  # уроки — в подсказку отбора
    else:
        lines += ["", "Пока не нашёл твоих роликов в TikTok за неделю: копируй описание из бота как есть — "
                      "по нему я узнаю ролик и смотрю просмотры."]
    return "\n".join(lines)
