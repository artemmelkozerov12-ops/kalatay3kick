"""Доставка роликов: сразу или утренней пачкой.

Утренний режим (schedule.deliver_at: "07:00"): бот работает ночью и днём, готовые ролики складывает в очередь,
а в 7:00 по Киеву присылает всю пачку на день. Машина GitHub Actions перезапускается каждые ~5,5 ч и всё на ней
стирается, поэтому видео лежат в релизе `queue` этого же репозитория (вкладка Releases), а список — в
state.json → queue. После отправки файлы из релиза удаляются.

Каждое отправленное сообщение запоминается (state.posts → state.recipes): ответив на ролик текстом, пользователь
может попросить правку — см. bot/fix.py."""
from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import telegram, users
from .state import State
from .util import ROOT, log, push_state, utcnow

TAG = "queue"
FOR = users.OWNER  # кому делается текущий ролик (выбирает main.process)
QDIR = ROOT / "work" / "queue"


def _now(cfg: dict) -> datetime:
    return datetime.now(ZoneInfo(cfg["schedule"]["tz"]))


def morning(cfg: dict) -> bool:
    """Утренний режим включён и есть где хранить очередь (gh + токен в GitHub Actions)."""
    return bool(cfg["schedule"].get("deliver_at")) and os.getenv("GITHUB_ACTIONS") == "true" \
        and bool(os.getenv("GH_TOKEN")) and shutil.which("gh") is not None


def _gh(*args: str, timeout: int = 900) -> subprocess.CompletedProcess:
    repo = os.getenv("GITHUB_REPOSITORY", "")
    return subprocess.run(["gh", *args, "--repo", repo], capture_output=True, text=True, timeout=timeout)


def _ensure_release() -> bool:
    if _gh("release", "view", TAG).returncode == 0:
        return True
    r = _gh("release", "create", TAG, "--prerelease", "--title", "Очередь роликов на утро",
            "--notes", "Служебный релиз бота: готовые ролики ждут здесь утренней отправки. Не удалять.")
    if r.returncode:
        log(f"   очередь: не смог создать релиз: {r.stderr.strip()[:200]}")
    return r.returncode == 0


def register(state: State, ids: list[int], recipe: dict) -> None:
    """Запомнить, какие сообщения относятся к ролику (ответ на любое из них = правка этого ролика)."""
    pid = f"p{int(utcnow().timestamp() * 1000)}"
    who = recipe.get("to", users.OWNER)
    state.recipes[pid] = dict(recipe, ts=utcnow().isoformat(), ids=[i for i in ids if i])
    for i in ids:
        if i:
            state.posts[users.pk(who, i)] = pid


def day_of(rec: dict, cfg: dict) -> str:
    """Дата отправки ролика по Киеву (YYYY-MM-DD)."""
    try:
        return datetime.fromisoformat(rec["ts"]).astimezone(ZoneInfo(cfg["schedule"]["tz"])).strftime("%Y-%m-%d")
    except (KeyError, ValueError):
        return ""


def unposted(state: State, cfg: dict, user: str, day: str) -> list[str]:
    """Ролики пользователя за день, которые он не выложил и которые ещё в чате."""
    rated = {f.get("pid") for f in state.feedback}  # «Выложено»/«Плохо» — эти уже убраны из чата
    return [pid for pid, r in state.recipes.items() if r.get("to", users.OWNER) == user and day_of(r, cfg) == day
            and not r.get("posted") and not r.get("deleted") and r.get("ids") and pid not in rated
            and r.get("type") in ("story", "comp")]


def clean(state: State, cfg: dict, user: str, day: str) -> tuple[int, int]:
    """Удалить из чата невыложенные ролики за день (в базе вкуса и рецептах всё остаётся). → (роликов, сообщений)."""
    chat = users.chats(state).get(user, "")
    n_rec, n_msg = 0, 0
    for pid in unposted(state, cfg, user, day):
        r = state.recipes[pid]
        k = telegram.delete(r.get("ids", []), chat)
        if k:
            n_rec += 1
            n_msg += k
            r["deleted"] = True
    return n_rec, n_msg


def pairs(files: dict, caps: list[str]) -> list:
    """Видео + подписи: TikTok и YouTube (запикано); Instagram — только если версия есть (с 09.12 не делаем)."""
    if "instagram" in files:
        out = [(files["tiktok"], caps[0]), (files["instagram"], caps[1]), (files["youtube"], caps[-1])]
    else:
        tt = caps[0].replace("🎵 <b>TikTok</b>", "🎵 <b>TikTok</b> (без баннера)") if "_clean" in str(files["tiktok"]) \
            else caps[0]
        out = [(files["tiktok"], tt), (files["youtube"], caps[-1])]
    if files.get("raw"):  # исходник без монтажа — для своего монтажа
        out.append((files["raw"], "🎞 <b>Исходник без монтажа</b> — кусок стрима как есть (16:9). Монтируй по-своему."))
    return out


def _yt(recipe: dict) -> dict:
    """Пики последнего монтажа (время готового YouTube-ролика) → в рецепт: по ним кнопка «🔇 Пик»."""
    from . import edit
    if "yt_beeps" not in recipe and edit.LAST_YT is not None:
        recipe = dict(recipe, yt_beeps=edit.LAST_YT)
    edit.LAST_YT = None
    return recipe


def send_now(state: State, files: dict, caps: list[str], title: str, recipe: dict, label: str = "") -> bool:
    recipe = _yt(recipe)
    telegram.use(users.chats(state).get(recipe.get("to", users.OWNER), ""))
    ids = telegram.album(pairs(files, caps))
    if not ids:
        telegram.message(f"⚠️ не смог отправить «{title[:60]}»: {telegram.last_error}")
        return False
    vids = list(telegram.last_files)
    yi = 2 if "instagram" in files else 1  # порядок как в pairs(): TikTok, [Instagram], YouTube, [исходник]
    if len(vids) > yi and len(ids) > yi:  # чистая версия (TikTok — та же лента без пика) и сообщение YouTube
        recipe = dict(recipe, src_file=vids[0], yt_msg=ids[yi])
    ids.append(telegram.posted_buttons(f"{title} {label}".replace("*", "").strip()))
    register(state, ids, recipe)
    return True


def ship(state: State, cfg: dict, files: dict, caps: list[str], title: str, recipe: dict, send: bool,
         label: str = "") -> bool:
    """Готовый ролик (3 версии) → в утреннюю очередь или сразу в Telegram. True — ролик не потерян."""
    recipe = _yt(recipe)
    if not send:
        return True
    if state.flags.get("order") and recipe.get("to", users.OWNER) == users.OWNER:  # заказ «найди …» — сразу
        return send_now(state, files, caps, "🔎 " + title, recipe, label)
    owe = "owe" if recipe.get("to", users.OWNER) == users.OWNER else f"owe_{recipe['to']}"
    if state.flags.get(owe, 0) > 0:  # просили «пришли N», а готовых не хватило — шлём сразу
        state.flags[owe] -= 1
        return send_now(state, files, caps, title, recipe, label)
    if users.paused(state, recipe.get("to", users.OWNER)):  # паузу нажали, пока ролик монтировался → в запас
        if morning(cfg) and _ensure_release() and _store(state, files, caps, title, recipe, label):
            return True
        log("   ⏸ пауза: отложить ролик не вышло — не шлю")
        return False
    if recipe.get("live"):  # с идущего эфира — сразу, хоть ночью: кто первым выложил, тот и собрал просмотры
        return send_now(state, files, caps, title, recipe, label)
    if morning(cfg) and daytime(cfg):  # днём (7:00–23:00) — сразу: автор оценивает и бот учится быстрее
        return send_now(state, files, caps, title, recipe, label)
    if morning(cfg) and _ensure_release():
        if _store(state, files, caps, title, recipe, label):
            return True
        log("   шлю сразу")
    return send_now(state, files, caps, title, recipe, label)


def _store(state: State, files: dict, caps: list[str], title: str, recipe: dict, label: str) -> bool:
    """Ролик — в очередь (файлы в релиз, запись в state.queue)."""
    names = [f.name for f in files.values()]
    r = _gh("release", "upload", TAG, *[str(f) for f in files.values()], "--clobber")
    if r.returncode != 0:
        log(f"   очередь: не загрузил ({r.stderr.strip()[:200]})")
        return False
    state.queue.append({"title": title, "label": label, "caps": caps, "files": names,
                        "keys": list(files), "to": recipe.get("to", users.OWNER),
                        "recipe": recipe, "ts": utcnow().isoformat()})
    log(f"   📥 в очередь ({len(state.queue)} шт.)")
    return True


def daytime(cfg: dict) -> bool:
    """Сейчас «день» (schedule.day_from…day_to по Киеву): ролики шлём сразу, а не копим к утру."""
    s = cfg["schedule"]
    if not s.get("day_to"):
        return False
    now = _now(cfg)
    f = tuple(int(x) for x in str(s.get("day_from", s.get("deliver_at", "07:00"))).split(":"))
    t = tuple(int(x) for x in str(s["day_to"]).split(":"))
    return f <= (now.hour, now.minute) < t


def queue_mode(cfg: dict) -> bool:
    """Лимит считать по очереди на утро (старый режим), а не по сделанному за сегодня."""
    return morning(cfg) and not cfg["schedule"].get("day_to")


def due(state: State, cfg: dict) -> bool:
    """Пора присылать утреннюю пачку? (сегодня ещё не присылали и уже после deliver_at)"""
    at = cfg["schedule"].get("deliver_at")
    if not at or not morning(cfg):
        return False
    now = _now(cfg)
    if not state.delivered:  # первый запуск в утреннем режиме: сегодняшнее утро уже прошло
        state.delivered = now.strftime("%Y-%m-%d")
    h, m = (int(x) for x in str(at).split(":"))
    return now.strftime("%Y-%m-%d") != state.delivered and (now.hour, now.minute) >= (h, m)


def _drop(state: State, it: dict) -> None:
    """Убрать ролик из очереди без отправки: файлы из релиза — прочь, момент снова свободен (переделается лучше)."""
    for name in it["files"]:
        _gh("release", "delete-asset", TAG, name, "--yes")
    vod = it["recipe"].get("vod")
    state.used = [u for u in state.used if not (u["title"] == it["title"] and (vod is None or u["vod"] == vod))]
    state.queue.remove(it)


def now_batch(state: State, cfg: dict, n: int, rest: str = "keep", user: str = users.OWNER) -> int:
    """Прислать n лучших роликов из очереди этого пользователя прямо сейчас (не дожидаясь утра).
    rest="drop" — остальные его ролики выкинуть, чтобы бот сделал их заново по новым правилам."""
    score = lambda it: (it["recipe"].get("d") or {}).get("score", 6)
    mine = [x for x in state.queue if x.get("to", users.OWNER) == user]
    best = sorted(mine, key=score, reverse=True)[:n]
    if rest == "drop":
        for it in [x for x in mine if x not in best]:
            _drop(state, it)
        log(f"   очередь: старые ролики выкинуты, переделаю к утру (осталось {len(state.queue)})")
    state.queue = best + [x for x in state.queue if x not in best]
    return deliver(state, cfg, limit=len(best), header=f"⚡ <b>Ещё {len(best)} нарезки на сегодня</b> — лучшие из "
                   f"готовых.", mark=False, only=user)


def deliver(state: State, cfg: dict, limit: int = 0, header: str = "", mark: bool = True, only: str = "") -> int:
    """Прислать очередь каждому (или одному only; первые limit). mark — утренняя пачка на сегодня прислана.
    → сколько роликов отправлено."""
    day = _now(cfg).strftime("%Y-%m-%d")
    sent = 0
    for user in ([only] if only else [users.OWNER] + list(state.members)):
        if not only and users.paused(state, user):
            continue  # ⏸ пауза: его ролики подождут в очереди
        q = [it for it in state.queue if it.get("to", users.OWNER) == user]
        q = q[:limit] if limit else q
        telegram.use(users.chats(state).get(user, ""))
        sent += _deliver_user(state, cfg, q, header, mark, user, auto=not limit)
    if mark and not [x for x in state.queue if not users.paused(state, x.get("to", users.OWNER))]:
        state.delivered = day
    telegram.use("")
    state.save()
    push_state()
    return sent


def _deliver_user(state: State, cfg: dict, q: list, header: str, mark: bool, user: str, auto: bool = False) -> int:
    log(f"☀️ отправляю пачку ({users.profile(state, cfg, user)['name']}): {len(q)} роликов")
    if not q:
        if mark:
            telegram.message("☀️ Доброе утро! За ночь ни одного годного ролика не набралось — "
                             "пришлю, как только сделаю.")
        return 0
    kinds = "2 версии: TikTok и YouTube (запикано)" if users.profile(state, cfg, user)["banner"] else \
        "2 версии: для TikTok и запиканная для YouTube"
    telegram.message(header or f"☀️ <b>Доброе утро!</b> Ролики на сегодня: <b>{len(q)}</b> "
                     f"(каждый — {kinds}). Выкладывай в течение дня и отмечай кнопками.")
    QDIR.mkdir(parents=True, exist_ok=True)
    sent = 0
    for i, it in enumerate(q, 1):
        if auto and users.paused(state, user):  # паузу нажали посреди пачки — остальное подождёт
            break
        for name in it["files"]:
            _gh("release", "download", TAG, "--pattern", name, "--dir", str(QDIR), "--clobber")
        paths = [QDIR / n for n in it["files"]]
        if all(p.exists() for p in paths):
            files = dict(zip(it.get("keys") or ("tiktok", "instagram", "youtube"), paths))
            caps = [f"🗓 <b>{i}/{len(q)}</b>\n{c}" for c in it["caps"]]
            if not send_now(state, files, caps, it["title"], dict({"yt_beeps": None}, **it["recipe"]), it.get("label", "")):
                break  # Telegram не принял — оставим в очереди и попробуем позже
            sent += 1
        else:
            log(f"   очередь: нет файлов «{it['title'][:40]}» — пропускаю")
        for name in it["files"]:
            _gh("release", "delete-asset", TAG, name, "--yes")
        for p in paths:
            p.unlink(missing_ok=True)
        state.queue.remove(it)
        state.save()
        push_state()
    return sent


DOING = ""  # чем бот занят прямо сейчас (main пишет) — чтобы на «пришли N» было видно, почему готовых нет


def status(state: State, cfg: dict, user: str = users.OWNER) -> str:
    at = cfg["schedule"].get("deliver_at")
    now = f"\nСейчас: {DOING}" if DOING else ""
    if users.paused(state, user):
        return "⏸ Сейчас пауза: новые ролики сам не присылаю. Вернуть — кнопка «▶️ Продолжить»." + now
    if not at or not morning(cfg):
        return "Ролики присылаю сразу, как сделаю." + now
    n = sum(1 for it in state.queue if it.get("to", users.OWNER) == user)
    return f"В очереди на утро ({at}): <b>{n}</b> из {users.profile(state, cfg, user)['per_day']}." + now


def prune(state: State, days: int = 10) -> None:
    """Рецепты для правок храним 10 дней (state.json не должен разрастаться)."""
    old = (utcnow() - timedelta(days=days)).isoformat()
    state.recipes = {k: v for k, v in state.recipes.items() if v.get("ts", "") >= old}
    state.posts = {k: v for k, v in state.posts.items() if v in state.recipes}
    state.bad_prompts = {k: v for k, v in state.bad_prompts.items() if v in state.recipes}
