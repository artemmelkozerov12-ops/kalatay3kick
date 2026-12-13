"""Вкус автора канала: бот учится на оценках.

- «✅ Выложено» — ролик понравился (его выложили);
- «👎 Плохо» + комментарий «почему» — не понравился (ролик удаляется из чата, но остаётся в базе).

Каждая оценка — запись в state.feedback (что за ролик: хук, о чём, кадр, длина, оценка Gemini + комментарий).
После новых оценок Gemini перечитывает базу и пишет короткие правила вкуса (state.taste). Эти правила
добавляются в подсказки выбора момента (judge) и проверки готового ролика (review) — бот делает больше того,
что нравится, и не повторяет ошибок."""
from __future__ import annotations

import json
import time

from .brain import Brain
from .state import State
from .users import OWNER
from .util import log, utcnow

TASTE = {"type": "object", "properties": {"rules": {"type": "string"}}, "required": ["rules"]}
_last_update = 0.0


def card(rec: dict) -> dict:
    """Короткое описание ролика для базы вкуса (без лишнего — state.json не должен пухнуть)."""
    if rec.get("type") == "comp":
        return {"type": "подборка", "title": rec.get("title", ""),
                "moments": [f"{b.get('who', '')}: {b.get('what', '')}" for b in rec.get("sel", [])][:7]}
    d = rec.get("d") or {}
    out = {"type": "история", "hook": d.get("caption", ""), "about": d.get("why", ""), "score": d.get("score")}
    if d.get("framing"):  # у старых роликов кадр не записан — не выдумываем
        out["framing"] = d["framing"].get("mode")
    return out


def add(state: State, pid: str, verdict: str, comment: str = "") -> None:
    """verdict: "good" (выложил) или "bad" (плохо). Одна запись на ролик — новая оценка заменяет старую."""
    rec = state.recipes.get(pid)
    if not rec or rec.get("type") in ("idea", "vebka"):  # «своя идея» — не про вкус нарезок стрима
        return
    state.feedback = [f for f in state.feedback if f.get("pid") != pid]
    who = rec.get("to", OWNER)
    state.feedback.append({"pid": pid, "verdict": verdict, "comment": comment[:300], "clip": card(rec),
                           "to": who, "ts": utcnow().isoformat()})
    state.feedback = state.feedback[-300:]
    state.flags["taste_dirty"] = True
    state.flags.setdefault("taste_dirty_users", [])
    if who not in state.flags["taste_dirty_users"]:
        state.flags["taste_dirty_users"].append(who)
    state.flags["taste_fresh"] = True  # свежая жалоба — в подсказки сразу, не дожидаясь пересборки правил
    log(f"🧠 оценка: {'👍' if verdict == 'good' else '👎'} «{card(rec).get('hook') or card(rec).get('title')}»"
        + (f" — {comment[:80]}" if comment else ""))


def _mine(state: State, user: str) -> list[dict]:
    return [f for f in state.feedback if f.get("to", OWNER) == user]


def rules(state: State, user: str) -> str:
    return state.taste if user == OWNER else state.members.get(user, {}).get("taste", "")


def _set_rules(state: State, user: str, text: str) -> None:
    if user == OWNER:
        state.taste = text
    elif user in state.members:
        state.members[user]["taste"] = text


def prompt(state: State, user: str = OWNER) -> str:
    """Что добавить в подсказки Gemini: правила вкуса этого человека + его последние «плохо» с комментариями
    дословно (сжатые правила теряют детали — живые жалобы бот должен видеть сам)."""
    fb = _mine(state, user)
    bad = [f for f in fb if f["verdict"] == "bad" and f.get("comment")][-12:]
    good = [f for f in fb if f["verdict"] == "good"][-8:]
    parts = [rules(state, user)] if rules(state, user) else []
    from . import learn
    lp = learn.prompt(state, user)  # у каждого свои примеры и свои зрители
    if lp:
        parts.append(lp)
    if bad:
        parts.append("Свежие ролики, которые автор назвал ПЛОХИМИ (не повторяй эти ошибки!):\n" + "\n".join(
            f"- «{f['clip'].get('hook') or f['clip'].get('title', '')}» — {f['comment']}" for f in bad))
    if good:
        parts.append("Ролики, которые автор ВЫЛОЖИЛ (делай больше такого):\n" + "\n".join(
            f"- «{f['clip'].get('hook') or f['clip'].get('title', '')}» — {f['clip'].get('about', '')[:120]}"
            for f in good))
    return "\n".join(parts)


def remove(state: State, pid: str, verdict: str) -> None:
    """Сняли отметку «Выложено» — оценку убираем."""
    before = len(state.feedback)
    state.feedback = [f for f in state.feedback if not (f.get("pid") == pid and f.get("verdict") == verdict)]
    if len(state.feedback) != before:
        state.flags["taste_dirty"] = True


def update(state: State, cfg: dict, brain: Brain, force: bool = False) -> bool:
    """Пересобрать правила вкуса тех, у кого были новые оценки (не чаще раза в 15 минут)."""
    global _last_update
    if not state.flags.get("taste_dirty") or (not force and time.monotonic() - _last_update < 900):
        return False
    _last_update = time.monotonic()
    done = False
    for user in list(state.flags.get("taste_dirty_users") or [OWNER]):
        if _update_one(state, cfg, brain, user):
            state.flags["taste_dirty_users"] = [u for u in state.flags.get("taste_dirty_users", []) if u != user]
            done = True
    if not state.flags.get("taste_dirty_users"):
        state.flags["taste_dirty"] = False
    return done


def _update_one(state: State, cfg: dict, brain: Brain, who: str) -> bool:
    fb = _mine(state, who)
    good = [f for f in fb if f["verdict"] == "good"][-40:]
    bad = [f for f in fb if f["verdict"] == "bad"][-40:]
    if not good and not bad:
        return True
    user = ("ПОНРАВИЛИСЬ (автор выложил; views — просмотры у зрителей, главный сигнал):\n" +
            json.dumps([dict(f["clip"], views=f.get("views")) for f in good], ensure_ascii=False) +
            "\n\nНЕ ПОНРАВИЛИСЬ (автор нажал «плохо», в comment — почему):\n" +
            json.dumps([dict(f["clip"], comment=f["comment"]) for f in bad], ensure_ascii=False) +
            f"\n\nПрошлые правила (уточни, не теряй важное):\n{rules(state, who) or '(пока нет)'}")
    r = brain.ask_text(cfg["taste_prompt"], user, TASTE)
    if not r or not str(r.get("rules", "")).strip():
        return False
    _set_rules(state, who, str(r["rules"]).strip()[:1500])
    log(f"🧠 вкус «{who}» обновлён ({len(good)} 👍 / {len(bad)} 👎):\n{rules(state, who)}")
    return True
