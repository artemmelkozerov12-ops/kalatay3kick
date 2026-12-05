"""Kick: записи стримов (VOD), клипы зрителей и вырезание кусков из записи.
Официальный API Kick записи не отдаёт — берём открытые эндпоинты сайта (kick.com/api/v2/...).
Загрузчик вынесен сюда целиком: при необходимости его можно заменить на «файлы от организаторов»."""
from __future__ import annotations

import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .media import FF
from .util import Http, log

API = "https://kick.com/api/v2/channels"
WEB = "https://web.kick.com/api/v1/channels"
_bases: dict[int, str] = {}  # id записи → адрес HLS (со страницы записи; запоминаем на весь запуск)
_http: Http | None = None


def _ts(s: str) -> datetime:
    s = s.replace("Z", "").replace(" ", "T")[:19]
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


LIVE = False  # брать ли идущий эфир (config: moments.live) — main выставляет при старте


def vods(http: Http, slug: str) -> list[dict]:
    """Записи стримов, новые первыми: {id, title, start (datetime), duration (с), base (адрес HLS без файла)}."""
    global _http
    _http = http
    r = http.get(f"{API}/{slug}/videos", headers={"Accept": "application/json"})
    r.raise_for_status()
    items = r.json()
    # 01.12.2026 Kick перестал отдавать адрес видео в списке (source = ""). Он есть на странице записи
    # kick.com/<канал>/videos/<id> (og:video), а этот id — из нового списка web.kick.com (сверяем по началу эфира).
    web: dict[str, str] = {}
    if items and any(not v.get("source") for v in items):
        try:
            cid = next(int(v.get("channel_id") or 0) for v in items)
            w = http.get(f"{WEB}/{cid}/videos", headers={"Accept": "application/json"})
            for x in w.json().get("data") or []:
                web[str(x.get("start_time", "")).replace("Z", "").replace("T", " ")[:19]] = x.get("id", "")
        except Exception as e:
            log(f"Kick: новый список записей не открылся: {type(e).__name__}: {e}")
    out = []
    for v in items:
        live = bool(v.get("is_live"))
        if live and not LIVE:
            continue  # идёт эфир — в обычном режиме ждём готовую запись
        video = v.get("video") or {}
        if video.get("is_private") or video.get("status", "public") != "public":
            continue  # запись только для подписчиков — не трогаем
        web_id = web.get(str(v.get("start_time", ""))[:19], "")
        if not v.get("source") and not web_id and int(v["id"]) not in _bases:
            continue  # адреса видео не найти
        out.append({"id": int(v["id"]), "channel_id": int(v.get("channel_id") or 0),
                    "title": v.get("session_title") or "", "start": _ts(v["start_time"]),
                    # у идущего эфира длина растёт: сколько уже прошло (минус 2 мин — хвост ещё пишется)
                    "duration": ((datetime.now(timezone.utc) - _ts(v["start_time"])).total_seconds() - 120 if live
                                 else (v.get("duration") or 0) / 1000), "live": live, "slug": slug, "web_id": web_id,
                    "base": v["source"].rsplit("/", 1)[0] if v.get("source") else _bases.get(int(v["id"]), ""),
                    "uuid": video.get("uuid", ""), "views": video.get("views", 0)})
    out.sort(key=lambda x: x["start"], reverse=True)
    return out


_clipvods: dict[int, dict] = {}


def clip_vods(http: Http, slug: str, skip_live_ids: set[int], min_dur: float = 20, pages: int = 15) -> list[dict]:
    """Клипы зрителей как отдельные «записи» (момент, который зрители сами сочли смешным). Берём со стримов, записей
    которых у бота нет (старые), — там нет повторов с уже разобранным. Самые просматриваемые первыми."""
    import hashlib

    out, cursor = [], None
    for _ in range(pages):
        params = {"sort": "view", "time": "all"}
        if cursor:
            params["cursor"] = cursor
        try:
            j = http.get(f"{API}/{slug}/clips", params=params, headers={"Accept": "application/json"}).json()
        except Exception as e:
            log(f"   клипы Kick: {type(e).__name__}")
            break
        for c in j.get("clips") or []:
            dur = float(c.get("duration") or 0)
            if dur < min_dur or int(c.get("livestream_id") or 0) in skip_live_ids or not c.get("video_url"):
                continue
            vid = int(hashlib.sha1(c["id"].encode()).hexdigest()[:12], 16)
            v = {"id": vid, "clip": True, "clip_id": c["id"], "clip_url": c["video_url"], "slug": slug,
                 "title": f"клип зрителей: {c.get('title') or ''}"[:80], "start": _ts(c["created_at"]),
                 "duration": dur, "views": int(c.get("views") or 0), "live": False, "base": "x", "web_id": ""}
            _clipvods[vid] = v
            out.append(v)
        cursor = j.get("nextCursor")
        if isinstance(cursor, dict):
            cursor = cursor.get("id")
        if not cursor:
            break
    return out


def find(http: Http, slug: str, vid: int) -> dict | None:
    """Запись или клип зрителей по id (для правок старых роликов)."""
    v = next((x for x in vods(http, slug) if x["id"] == vid), None)
    return v or _clipvods.get(vid)


def live_clips(http: Http, slug: str, vod: dict) -> list[dict]:
    """Клипы зрителей, сделанные ВО ВРЕМЯ эфира этой записи → где в записи был момент.
    Клип из записи (после эфира) по времени не привязать — пропускаем."""
    seen, out = set(), []
    pages: list[list[dict]] = []
    cursor = None
    for _ in range(40):  # новые клипы, страницами, пока не дойдём до начала этого эфира
        params = {"sort": "date", "time": "all"}
        if cursor:
            params["cursor"] = cursor
        try:
            j = http.get(f"{API}/{slug}/clips", params=params, headers={"Accept": "application/json"}).json()
        except Exception as e:
            log(f"   клипы Kick: {type(e).__name__}")
            break
        pages.append(j.get("clips", []))
        cursor = j.get("nextCursor")
        if isinstance(cursor, dict):  # Kick ждёт в cursor id последнего клипа (проверено 28.11.2026)
            cursor = cursor.get("id")
        if not cursor or not pages[-1] or _ts(pages[-1][-1]["created_at"]) < vod["start"]:
            break
    for params in ({"sort": "view", "time": "day"}, {"sort": "view", "time": "week"}, {"sort": "view", "time": "month"}):
        try:
            pages.append(http.get(f"{API}/{slug}/clips", params=params, headers={"Accept": "application/json"})
                         .json().get("clips", []))
        except Exception:
            pass
    for clips in pages:
        for c in clips:
            if c["id"] in seen or int(c.get("livestream_id") or 0) != vod["id"]:
                continue
            seen.add(c["id"])
            end = (_ts(c["created_at"]) - vod["start"]).total_seconds()
            if c["duration"] <= end <= vod["duration"]:
                out.append({"id": c["id"], "title": c.get("title") or "", "views": c.get("views") or 0,
                            "start": end - c["duration"], "end": end})
    return out


LAUGH = re.compile(r"(ха){2,}|(xa){2,}|(ах){2,}|(ах){1,}а|лол|lol|кек|ор+|ржу|пхах|хд|xd|😂|🤣|💀|kekw|lul|омг|жесть|капец|"
                   r"пиздец|піздец|ахуе|ахує|ебать|бля+|wtf|\?\?\?|!!!", re.I)


def chat_track(vod: dict, step: float = 15.0, workers: int = 8) -> tuple["np.ndarray", "np.ndarray"]:
    """Чат записи по 10-секундным корзинам: (сколько сообщений, сколько «смешных» — ахах/😂/лол/ор…).
    Kick отдаёт историю выборками (~5 с сообщений на запрос), поэтому спрашиваем каждые step секунд."""
    import httpx
    import numpy as np
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta

    n = int(vod["duration"] // 10) + 1
    msgs, laugh = np.zeros(n, np.float32), np.zeros(n, np.float32)
    if not vod.get("channel_id"):
        return msgs, laugh
    url = f"{API}/{vod['channel_id']}/messages"
    head = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/130 Safari/537.36", "Accept": "application/json"}
    client = httpx.Client(timeout=20, headers=head)

    def one(t: float) -> list[tuple[float, str]]:
        st = (vod["start"] + timedelta(seconds=t)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for _ in range(3):
            try:
                r = client.get(url, params={"start_time": st})
                if r.status_code == 200:
                    return [((_ts(m["created_at"]) - vod["start"]).total_seconds(), m.get("content") or "")
                            for m in r.json()["data"]["messages"]]
            except Exception:
                pass
        return []

    with ThreadPoolExecutor(workers) as ex:
        for batch in ex.map(one, [t * step for t in range(int(vod["duration"] // step))]):
            for sec, text in batch:
                i = int(sec // 10)
                if 0 <= i < n:
                    msgs[i] += 1
                    if LAUGH.search(text):
                        laugh[i] += 1
    client.close()
    return msgs, laugh


def base(vod: dict) -> str:
    """Адрес HLS записи. Если в списке его не было — со страницы записи (метатег og:video, как для превью ссылок)."""
    if vod.get("base"):
        return vod["base"]
    if vod["id"] not in _bases:
        if not vod.get("web_id") or _http is None:
            raise PermissionError("Kick не отдал адрес записи")
        r = _http.get(f"https://kick.com/{vod.get('slug', 'kalatay3')}/videos/{vod['web_id']}")
        m = re.search(r'og:video" content="([^"]+?)/master\.m3u8', r.text) or \
            re.search(r'recording_url\\*":\\*"([^"\\]+?)/master\.m3u8', r.text)
        if not m:
            raise PermissionError("на странице записи Kick нет адреса видео")
        _bases[vod["id"]] = m.group(1)
    vod["base"] = _bases[vod["id"]]
    return vod["base"]


def playlist(vod: dict, quality: str) -> str:
    """quality: 1080p60 / 720p60 / 480p30 / 360p30 / 160p30. У клипа зрителей — его собственный плейлист."""
    if vod.get("clip_url"):
        return vod["clip_url"]
    return f"{base(vod)}/{quality}/playlist.m3u8"


def _cut_clip(url: str, a: float, b: float, out: Path) -> Path:
    """Клип зрителей Kick: плейлист из кусков #EXT-X-BYTERANGE (несколько кусков в одном .ts). ffmpeg на таких
    плейлистах пропускает куски — в видео дыры, картинка стоит, а звук идёт (фризы 05.12). Качаем куски сами
    (HTTP Range), склеиваем .ts подряд и перепаковываем."""
    import httpx

    head = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/130 Safari/537.36"}
    with httpx.Client(timeout=60, headers=head, follow_redirects=True) as c:
        text = c.get(url).text
        segs, t, dur, rng, last_end = [], 0.0, 0.0, None, {}
        for ln in text.splitlines():
            ln = ln.strip()
            if ln.startswith("#EXTINF:"):
                dur = float(ln[8:].split(",")[0])
            elif ln.startswith("#EXT-X-BYTERANGE:"):
                n, _, o = ln[17:].partition("@")
                rng = (int(n), int(o) if o else None)
            elif ln and not ln.startswith("#"):
                su = httpx.URL(url).join(ln)
                if rng:
                    o = rng[1] if rng[1] is not None else last_end.get(str(su), 0)
                    last_end[str(su)] = o + rng[0]
                    rng = (rng[0], o)
                if t + dur > a - 0.5 and t < b + 0.5:
                    segs.append((su, rng, t))
                t += dur
                rng = None
        if not segs:
            raise RuntimeError("в плейлисте клипа нет нужных кусков")
        tmp = out.with_suffix(".ts")
        with open(tmp, "wb") as f:
            for su, rng, _ in segs:
                h = {"Range": f"bytes={rng[1]}-{rng[1] + rng[0] - 1}"} if rng else {}
                for k in range(3):
                    try:
                        r = c.get(su, headers=h)
                        r.raise_for_status()
                        break
                    except Exception:
                        if k == 2:
                            raise
                f.write(r.content)
    t0 = segs[0][2]
    r = subprocess.run([FF, "-nostdin", "-v", "error", "-y", "-ss", f"{max(0.0, a - t0):.2f}", "-i", str(tmp),
                        "-t", f"{b - a:.2f}", "-c", "copy", "-avoid_negative_ts", "make_zero", str(out)],
                       capture_output=True, text=True, timeout=600)
    tmp.unlink(missing_ok=True)
    if r.returncode or not out.exists():
        raise RuntimeError(f"не склеил клип: {r.stderr[-300:]}")
    return out


def cut(vod: dict, a: float, b: float, out: Path, quality: str = "1080p60") -> Path:
    """Скачать кусок записи a..b (секунды от начала) без перекодирования: только нужные HLS-сегменты."""
    if out.exists() and out.stat().st_size > 10_000:
        return out
    if vod.get("clip_url"):  # клип зрителей: куски-диапазоны байт — ffmpeg их теряет (фриз 2–4 с каждые 10 с)
        return _cut_clip(vod["clip_url"], a, b, out)
    r = subprocess.run([FF, "-nostdin", "-v", "error", "-y", "-ss", f"{max(0, a):.2f}", "-i", playlist(vod, quality),
                        "-t", f"{b - a:.2f}", "-c", "copy", "-avoid_negative_ts", "make_zero", str(out)],
                       capture_output=True, text=True, timeout=900)
    if r.returncode or not out.exists():
        if "403" in r.stderr:
            raise PermissionError("Kick: 403 — запись закрыта (только для подписчиков?)")
        raise RuntimeError(f"не скачал кусок записи: {r.stderr[-300:]}")
    return out
