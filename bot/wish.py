"""Любая просьба автора в чате (09.12.2026): «что бы я ни написал — бот делает или учится».

Gemini разбирает сообщение, которое не правка ролика и не известная команда:
- rule    — правило на будущее («заголовки без ПОВ», «больше Вамоса», «не бери игру»): запоминается в
            state.flags["user_rules"], идёт в подсказки ОТБОРА, ПРАВКИ и ПРОВЕРКИ готового ролика (review) —
            ролик, который нарушает правило, не проходит проверку;
- setting — настройка из белого списка SETTINGS (роликов в день, субтитры, цвет, скорость, длина…):
            state.flags["cfg_over"], применяется сразу и после перезапуска;
- action  — сделать сейчас: прислать N, найти момент, отчёт;
- rules   — показать / удалить правила;
- dev     — новая функция, которой в коде нет: честно говорим и пишем в state.flags["wishes"] (доработает Claude).
"""
from __future__ import annotations

import html
from pathlib import Path

from . import sfx
from .state import State
from .util import log, utcnow

# путь в config.yaml → (тип, мин, макс или список, что это по-русски)
SETTINGS = {
    "schedule.clips_per_day": (int, 1, 40, "роликов в день"),
    "edit.subtitles": (bool, None, None, "субтитры во всех роликах"),
    "edit.sub_color": (str, ["classic", "pink", "purple", "yellow", "blue", "green"], None, "цвет субтитров"),
    "edit.sub_mode": (str, ["phrase", "word"], None, "субтитры фразами или по слову"),
    "edit.speed": (float, 1.0, 1.15, "скорость ролика"),
    "edit.min_video": (int, 10, 40, "минимальная длина видео, с"),
    "edit.max_video": (int, 15, 60, "максимальная длина видео, с"),
    "edit.hook_zoom": (float, 0.0, 0.3, "наезд камеры на хуке"),
    "edit.loud_hook": (bool, None, None, "первая секунда — самый громкий момент"),
    "edit.zoom": (float, 0.0, 0.4, "сила зума на панчлайне"),
    "edit.cut_pauses": (float, 0.3, 2.0, "вырезать паузы длиннее, с"),
    "edit.watermark": (str, None, None, "водяной знак"),
    "formats.comp_per_day": (int, 0, 5, "подборок ТОП в день"),
    # 09.12: звуки и эффекты во ВСЕХ следующих роликах (образцы — «предложи звуки запикивания»)
    "edit.bleep_sound": (str, list(sfx.BLEEPS), None, "звук пика мата в YouTube"),
    "edit.punch_sound": (str, list(sfx.SOUNDS), None, "звук на панчлайне"),
    "edit.start_fx": (str, list(sfx.EFFECTS) + ["none"], None, "эффект в самом начале каждого ролика"),
}

# что можно «предложить» образцами: настройка → (каталог, вид образца, заголовок)
OFFERS = {"edit.bleep_sound": (sfx.BLEEPS, "bleep", "🔇 Звуки запикивания для YouTube"),
          "edit.punch_sound": (sfx.SOUNDS, "sound", "💥 Звуки на панчлайне (самый смешной момент)"),
          "edit.start_fx": ({k: (v[0],) for k, v in sfx.SOUNDS.items() if k in sfx.EFFECTS}, "sound",
                            "🎬 Эффект в начале каждого ролика")}

SCHEMA = {"type": "object", "properties": {
    "kind": {"type": "string", "enum": ["rule", "setting", "offer", "clip", "action", "rules", "dev", "chat"]},
    "offer": {"type": "string", "enum": list(OFFERS)},
    "rule": {"type": "string"},
    "setting": {"type": "string"}, "value": {"type": "string"},
    "action": {"type": "string", "enum": ["send_now", "find", "report", "week", "none"]},
    "n": {"type": "integer"}, "query": {"type": "string"},
    "remove": {"type": "array", "items": {"type": "integer"}},
    "check": {"type": "string"},
    "answer": {"type": "string"}}, "required": ["kind", "answer"]}

PROMPT = """Ты — «мозг» Telegram-бота, который сам делает вертикальные нарезки стримов Колотая (Kick) для TikTok и
YouTube Shorts (Instagram не ведём). Автор канала пишет боту просьбу. Бот ОБЯЗАН выполнить любую просьбу или научиться.
Определи, что это:
- "rule": правило для БУДУЩИХ роликов (какие моменты брать/не брать, каких людей, какие заголовки и хуки, как вести
  камеру, длина, стиль, субтитры по смыслу). rule — правило одной-двумя чёткими фразами в повелительном наклонении,
  с примером, если автор его дал («Заголовок — суть без „ПОВ“: не „ПОВ: БОИШЬСЯ ДОМОЙ К МАМЕ“, а „СЫН ОЛЕГА БОИТСЯ
  ВАМОСА“»). check — как бот проверит каждый готовый ролик на это правило (одной фразой).
- "setting": изменить настройку из списка (setting — ключ ТОЧНО из списка, value — новое значение строкой):
{settings}
- "offer": автор просит ПРЕДЛОЖИТЬ / скинуть варианты / дать послушать звуки, из которых он выберет
  (offer — какая настройка: edit.bleep_sound — звук пика мата, edit.punch_sound — звук на панчлайне,
  edit.start_fx — эффект в начале ролика). Бот пришлёт образцы голосовыми с кнопкой «выбрать».
  Если автор сразу называет звук («пикай кряканьем», «во все ролики взрыв в начале») — это "setting".
  Звуки пика: {bleeps}. Звуки панчлайна: {sounds}. Эффекты: {effects}.
- "clip": правка ОДНОГО ролика, а не правило на будущее («на 5-й секунде взрыв», «тут поменяй хук», «начни
  раньше», «запикай ещё», «в конце дзынь») — бот применит её к ПОСЛЕДНЕМУ присланному ролику.
- "action": сделать сейчас — "send_now" (прислать n готовых), "find" (найти момент: query — что искать),
  "report" (отчёт обучения), "week" (отчёт за неделю).
- "rules": показать правила автора или удалить (remove — номера из списка ниже).
- "dev": нужна НОВАЯ функция, которой у бота нет и которую не выразить правилом или настройкой (новая кнопка,
  новая площадка, загрузка файлов, другой формат видео, новый вид монтажа…).
- "chat": вопрос/болтовня — просто ответь.
answer — ответ автору по-русски, коротко и по делу: что понял и что сделаешь (для dev — честно: «сам пока не умею,
записал в доработки»). Не обещай того, чего бот не сделает.
Текущие правила автора (номер: правило):
{rules}"""


def rules(state: State) -> list[dict]:
    return state.flags.setdefault("user_rules", [])


def prompt_text(state: State, user: str = "owner") -> str:
    """Правила этого человека — в подсказки Gemini (отбор, правка, проверка готового ролика)."""
    rs = [r for r in rules(state) if r.get("by", "owner") == user]
    if not rs:
        return ""
    return ("\nПРАВИЛА АВТОРА (он сам написал — выполнять ВСЕГДА, ролик с нарушением = плохой):\n" +
            "\n".join(f"- {r['text']}" + (f" (проверка: {r['check']})" if r.get("check") else "") for r in rs))


def _cast(key: str, value: str):
    typ, lo, hi, _ = SETTINGS[key]
    v = str(value).strip().lower()
    if typ is bool:
        if v in ("true", "1", "да", "вкл", "on", "yes"):
            return True
        if v in ("false", "0", "нет", "выкл", "off", "no"):
            return False
        raise ValueError(value)
    if typ is str:
        if isinstance(lo, list) and v not in lo:
            raise ValueError(value)
        return str(value).strip() if not isinstance(lo, list) else v
    x = typ(float(v.replace(",", ".")))
    if lo is not None and not (lo <= x <= hi):
        raise ValueError(f"{x} вне {lo}–{hi}")
    return x


def apply_overrides(state: State, cfg: dict) -> None:
    """Настройки, которые автор менял словами, — поверх config.yaml (после перезапуска тоже)."""
    for key, val in (state.flags.get("cfg_over") or {}).items():
        sec, name = key.split(".", 1)
        cfg.setdefault(sec, {})[name] = val
    from . import edit
    edit.BLEEP = str(cfg.get("edit", {}).get("bleep_sound") or "classic")
    edit.PUNCH = str(cfg.get("edit", {}).get("punch_sound") or "boom")


def pick(arg: str, state: State, cfg: dict) -> str:
    """Кнопка «✅ Выбрать» под образцом: «edit.bleep_sound=duck» → настройка во все следующие ролики."""
    key, _, val = arg.partition("=")
    if key not in SETTINGS:
        return "⚠️ Такой настройки нет."
    try:
        v = _cast(key, val)
    except ValueError:
        return "⚠️ Такого варианта нет."
    state.flags.setdefault("cfg_over", {})[key] = v
    apply_overrides(state, cfg)
    name = (OFFERS.get(key, ({},))[0].get(v) or (v,))[0]
    log(f"🎚 выбор автора: {key} = {v}")
    return f"✅ <b>Выбрано: {html.escape(str(name))}</b>\nСтавлю во все следующие ролики ({SETTINGS[key][3]})."


def offer(key: str, cfg: dict, tmp: Path) -> int:
    """Прислать образцы звуков голосовыми, под каждым — кнопка «✅ Этот». → сколько прислал."""
    from . import telegram
    cat, kind, title = OFFERS[key]
    cur = cfg.get("edit", {}).get(key.split(".")[1])
    telegram.message(f"<b>{title}</b>\nПослушай и нажми «✅ Этот» под понравившимся — поставлю во все следующие "
                     f"ролики. Сейчас стоит: <b>{html.escape(str((cat.get(cur) or (cur or 'по умолчанию',))[0]))}</b>")
    tmp.mkdir(parents=True, exist_ok=True)
    n = 0
    for name, v in cat.items():
        if name == "none":
            continue
        f = tmp / f"sample_{kind}_{name}.ogg"
        try:
            sfx.sample(kind, name, f)
        except Exception as e:
            log(f"   образец {name}: {e}")
            continue
        kb = {"inline_keyboard": [[{"text": "✅ Этот", "callback_data": f"pick:{key}={name}"}]]}
        n += bool(telegram.voice(f, f"{v[0]}" + (" — <i>сейчас</i>" if name == cur else ""), kb))
        f.unlink(missing_ok=True)
    if "mute" in cat or "none" in cat:
        nm = "mute" if "mute" in cat else "none"
        telegram.reply_kb("Или без звука:", {"inline_keyboard": [[{"text": cat[nm][0], "callback_data": f"pick:{key}={nm}"}]]})
    return n


def handle(text: str, state: State, cfg: dict, brain, user: str) -> tuple[str, dict]:
    """Просьба → (ответ автору, что сделать вызывающему: {"send_now": n} / {"find": q} / {"report": 1} / {})."""
    rs = rules(state)
    st = "\n".join(f"{k} — {v[3]}" + (f" ({'/'.join(v[1])})" if isinstance(v[1], list) else
                                      f" ({v[1]}–{v[2]})" if v[1] is not None else "") +
                   f", сейчас: {cfg.get(k.split('.')[0], {}).get(k.split('.')[1])}" for k, v in SETTINGS.items())
    d = brain.ask_text(PROMPT.format(settings=st, rules="\n".join(f"{i}: {r['text']}" for i, r in enumerate(rs, 1))
                                     or "(пока нет)",
                                     bleeps=", ".join(f"{k} {v[0]}" for k, v in sfx.BLEEPS.items()),
                                     sounds=", ".join(f"{k} {v[0]}" for k, v in sfx.SOUNDS.items()),
                                     effects=", ".join(sfx.EFFECTS)), f"Сообщение автора: {text}", SCHEMA)
    if not d:
        return "⛔ Gemini сейчас упёрлась в лимиты — напиши это ещё раз через пару минут, сделаю.", {}
    kind, ans = d.get("kind"), html.escape(str(d.get("answer") or "").strip())
    log(f"💬 просьба ({kind}): «{text[:80]}»")
    if kind == "rule" and str(d.get("rule") or "").strip():
        rs.append({"text": str(d["rule"]).strip()[:400], "check": str(d.get("check") or "").strip()[:200],
                   "ts": utcnow().isoformat(), "by": user, "src": text[:300]})
        del rs[:-20]  # не больше 20 правил — старые уходят
        return (f"🧠 Запомнил правило №{len(rs)}:\n<b>{html.escape(rs[-1]['text'])}</b>\n\n"
                f"Беру его при выборе моментов и при правках, а каждый готовый ролик проверяю на него "
                f"({html.escape(rs[-1]['check'] or 'смотрю, выполнено ли')}) — нарушил, значит не пришлю.\n"
                f"Список правил — напиши «мои правила».", {})
    if kind == "setting" and d.get("setting") in SETTINGS:
        key = d["setting"]
        try:
            val = _cast(key, d.get("value", ""))
        except (ValueError, TypeError) as e:
            return f"⚠️ Не могу поставить «{SETTINGS[key][3]}» = {html.escape(str(d.get('value')))} ({e}).", {}
        state.flags.setdefault("cfg_over", {})[key] = val
        apply_overrides(state, cfg)
        return f"⚙️ Готово: {SETTINGS[key][3]} → <b>{html.escape(str(val))}</b>. {ans}", {}
    if kind == "offer" and d.get("offer") in OFFERS:
        return ans or "Сейчас пришлю варианты 🎧", {"offer": d["offer"]}
    if kind == "clip":
        return ans, {"clip": text}
    if kind == "rules":
        rm = sorted({int(i) for i in d.get("remove") or [] if 1 <= int(i) <= len(rs)}, reverse=True)
        for i in rm:
            rs.pop(i - 1)
        lst = "\n".join(f"{i}. {html.escape(r['text'])}" for i, r in enumerate(rs, 1)) or "пока нет"
        return (f"🗑 Удалил: {', '.join(map(str, sorted(rm)))}.\n\n" if rm else "") + \
            f"🧠 <b>Твои правила</b>:\n{lst}\n\nУдалить — «удали правило 2».", {}
    if kind == "action":
        act = d.get("action")
        if act == "send_now":
            return ans, {"send_now": max(1, min(15, int(d.get("n") or 3)))}
        if act == "find" and str(d.get("query") or "").strip():
            return ans, {"find": str(d["query"]).strip()[:120]}
        if act in ("report", "week"):
            return ans, {act: 1}
    if kind == "dev":
        state.flags.setdefault("wishes", []).append({"text": text[:500], "ts": utcnow().isoformat()})
        del state.flags["wishes"][:-30]
        return (f"🛠 {ans}\n\nЭто новая функция — записал в список доработок "
                f"({len(state.flags['wishes'])} шт.). Скажи Claude «доработай бота по списку» — сделает."), {}
    return ans or "Понял.", {}
