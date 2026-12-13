"""Кому бот делает ролики. Хозяин (TELEGRAM_ADMIN_ID) — 15 в день с баннерами. Приглашённые (state.members) —
свой профиль: сколько в день, с баннером или без, свой вкус. Моменты у всех из одной копилки, но каждый момент
достаётся только одному (антиповтор state.used общий) — ролики у всех разные.

Подключение: хозяин пишет боту «пригласить» → одноразовая ссылка t.me/<бот>?start=<код>; человек открывает её и
жмёт Start — бот запоминает его чат. state.json лежит в ПУБЛИЧНОМ репозитории, поэтому Telegram ID приглашённых
хранится зашифрованным (ключ — из токена бота, он только в секретах), а код приглашения — только его хеш."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from .state import State

OWNER = "owner"


def _key() -> bytes:
    return hashlib.sha256(("kcb-members:" + os.environ.get("TELEGRAM_BOT_TOKEN", "")).encode()).digest()


def _stream(n: int, nonce: bytes) -> bytes:
    out, i = b"", 0
    while len(out) < n:
        out += hmac.new(_key(), nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def enc(chat_id: str) -> str:
    nonce = secrets.token_bytes(8)
    raw = str(chat_id).encode()
    return (nonce + bytes(a ^ b for a, b in zip(raw, _stream(len(raw), nonce)))).hex()


def dec(blob: str) -> str:
    b = bytes.fromhex(blob)
    nonce, raw = b[:8], b[8:]
    return bytes(a ^ b for a, b in zip(raw, _stream(len(raw), nonce))).decode()


def chats(state: State) -> dict[str, str]:
    """ключ пользователя → id чата."""
    out = {OWNER: os.environ.get("TELEGRAM_ADMIN_ID", "")}
    for k, m in state.members.items():
        try:
            out[k] = dec(m["cid"])
        except Exception:
            pass
    return out


def profile(state: State, cfg: dict, user: str) -> dict:
    """{per_day, banner, name}."""
    if user == OWNER:
        return {"per_day": int(cfg["schedule"]["clips_per_day"]), "banner": bool(cfg["formats"].get("banner", True)),
                "name": "ты", "raw": bool(cfg["formats"].get("owner_raw", False))}
    m = state.members.get(user, {})
    return {"per_day": int(cfg["formats"].get("guest_per_day", m.get("per_day", 5))), "banner": bool(m.get("banner", False)), "name": m.get("name", user),
            "raw": bool(m.get("raw", cfg["formats"].get("guest_raw", True)))}


def pk(user: str, mid: int | str) -> str:
    """Ключ сообщения в state.posts: у хозяина — просто id (как раньше), у остальных — «m1:id» (id в разных чатах
    могут совпадать)."""
    return str(mid) if user == OWNER else f"{user}:{mid}"


def invite(state: State) -> str:
    code = secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")
    state.flags["invite_hash"] = hashlib.sha256(code.encode()).hexdigest()
    return code


def join(state: State, code: str, chat_id: str, name: str, cfg: dict) -> str | None:
    """Код верный → новый пользователь (без баннера, formats.guest_per_day в день). → его ключ или None."""
    h = state.flags.get("invite_hash")
    if not h or not hmac.compare_digest(h, hashlib.sha256(code.encode()).hexdigest()):
        return None
    state.flags.pop("invite_hash", None)  # ссылка одноразовая
    for k, m in state.members.items():  # уже подключён — не дублируем
        try:
            if dec(m["cid"]) == str(chat_id):
                return k
        except Exception:
            pass
    k = f"m{len(state.members) + 1}"
    state.members[k] = {"cid": enc(chat_id), "name": name[:30], "per_day": int(cfg["formats"].get("guest_per_day", 5)),
                        "banner": bool(cfg["formats"].get("guest_banner", False)), "taste": "", "delivered": ""}
    return k


def _daytime(cfg: dict) -> bool:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    s = cfg["schedule"]
    if not s.get("day_to"):
        return True
    now = datetime.now(ZoneInfo(s["tz"]))
    f = tuple(int(x) for x in str(s.get("day_from", "07:00")).split(":"))
    t = tuple(int(x) for x in str(s["day_to"]).split(":"))
    return f <= (now.hour, now.minute) < t


def paused(state: State, user: str) -> bool:
    """«⏸ Пауза» (13.12): этому человеку новые ролики не делаем и не шлём, пока не нажмёт «▶️ Продолжить»."""
    return user in (state.flags.get("paused") or [])


def need(state: State, cfg: dict, user: str, morning: bool, today: str) -> int:
    """Сколько ещё роликов сделать этому пользователю. Днём (7–23) — до дневного лимита (ролики сразу уходят);
    ночью — до утренней пачки в очереди (ночные ролики НЕ съедают дневной лимит — 04.12 из-за этого днём было пусто)."""
    p = profile(state, cfg, user)
    owe = state.flags.get("owe" if user == OWNER else f"owe_{user}", 0)
    if owe > 0:  # попросили «пришли N» — делаем сверх лимита и шлём сразу
        return owe
    if paused(state, user):  # на паузе делаем только то, что попросили прямо: «пришли N» (выше) и «найди …»
        return 1 if user == OWNER and state.flags.get("order") else 0
    if not morning and cfg["schedule"].get("day_to") and not _daytime(cfg):
        batch = min(p["per_day"], int(cfg["schedule"].get("morning_batch", 8)))
        return batch - sum(1 for it in state.queue if it.get("to", OWNER) == user)
    if morning:
        return p["per_day"] - sum(1 for it in state.queue if it.get("to", OWNER) == user)
    daily = state.daily.get(today, 0) if user == OWNER else state.members[user].get("daily", {}).get(today, 0)
    return p["per_day"] - daily


def target(state: State, cfg: dict, morning: bool, today: str) -> str | None:
    """Кому следующий ролик: у кого больше доля недостающих (у хозяина приоритет при равенстве). None — всем хватит."""
    # кто ждёт ролики «сразу» (новый участник, «пришли N») — вне очереди; у кого долг больше — первым
    owes = {u: state.flags.get("owe" if u == OWNER else f"owe_{u}", 0) for u in [OWNER] + list(state.members)}
    u = max(owes, key=lambda k: owes[k])
    if owes[u] > 0:
        return u
    best, best_r = None, 0.0
    for u in [OWNER] + list(state.members):
        n = need(state, cfg, u, morning, today)
        r = n / max(1, profile(state, cfg, u)["per_day"])
        if n > 0 and r > best_r + 1e-9:
            best, best_r = u, r
    return best
