"""«🔇 Пик» под роликом (решение пользователя 07.12.2026): точная правка пика мата в YouTube-версии.

Кнопка → список пиков во времени готового YouTube-ролика, с миллисекундами («0:12.350 – 0:12.910 «сука»»).
Пользователь отвечает на список:
  «2 12.300-12.950»   — поменять границы пика №2 (можно «0:12.300-0:12.950»);
  «-2» или «-2 -5»    — убрать пики;
  «+ 14.200-14.700»   — добавить пик;
  «все шире 0.05» / «все уже 0.05» — расширить / сузить все пики с каждой стороны;
  «+0.1» / «-0.1» после номера («2 +0.1») — сдвинуть пик №2.
Бот берёт уже отправленную чистую версию (TikTok — та же лента без пика), накладывает пики заново
(картинка копируется, ~10 секунд), присылает новую YouTube-версию, старую удаляет, список обновляет."""
from __future__ import annotations

import html
import re
from pathlib import Path

from . import edit, telegram
from .util import ROOT, log, utcnow

WORK = ROOT / "work"
_T = r"(?:(\d+):)?(\d+(?:[.,]\d+)?)"


def _sec(m, i: int) -> float:
    mm, ss = m.group(i), m.group(i + 1)
    return (int(mm) * 60 if mm else 0) + float(ss.replace(",", "."))


def fmt(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:06.3f}"


def can(rec: dict) -> bool:
    return bool(rec and rec.get("src_file") and rec.get("yt_msg") and isinstance(rec.get("yt_beeps"), list))


def listing(rec: dict) -> str:
    b = rec.get("yt_beeps") or []
    rows = "\n".join(f"{i}. <code>{fmt(x)} – {fmt(y)}</code> «{html.escape(str(w))}»"
                     for i, (x, y, w) in enumerate(b, 1)) or "<i>пиков нет</i>"
    return ("🔇 <b>Пик в YouTube-версии</b> (время — в самом YouTube-ролике, с миллисекундами):\n" + rows +
            "\n\nПоправить — <b>ответь на это сообщение</b>:\n"
            "• «2 12.300-12.950» — новые границы пика №2\n"
            "• «-2» — убрать пик (можно «-2 -5»)\n"
            "• «+ 14.200-14.700» — добавить пик\n"
            "• «2 +0.1» — сдвинуть пик №2 на 0,1 с позже («2 -0.1» — раньше)\n"
            "• «все шире 0.05» / «все уже 0.05» — каждый пик длиннее / короче с обеих сторон\n"
            "Можно несколько строк сразу.")


def apply(beeps: list, text: str) -> tuple[list, int, list[str]]:
    """Правки из текста → (новые пики, сколько правок, непонятые строки)."""
    b = [list(x) for x in beeps]
    drop, n, bad = set(), 0, []
    for ln in [x.strip() for x in text.replace(";", "\n").splitlines() if x.strip()]:
        low = ln.lower().replace("—", "-").replace("–", "-")
        m = re.match(r"^вс[её]\s+(шире|уже)\s+(\d+(?:[.,]\d+)?)", low)
        if m:
            k = float(m.group(2).replace(",", ".")) * (1 if m.group(1) == "шире" else -1)
            for x in b:
                x[0], x[1] = max(0.0, x[0] - k), x[1] + k
            n += 1
            continue
        if re.fullmatch(r"(-\s*\d+\s*)+", low):  # «-2 -5»
            drop |= {int(x) - 1 for x in re.findall(r"\d+", low)}
            n += 1
            continue
        m = re.match(rf"^\+\s*{_T}\s*-\s*{_T}$", low)
        if m:
            b.append([_sec(m, 1), _sec(m, 3), "+"])
            n += 1
            continue
        m = re.match(rf"^(\d+)[.)]?\s+([+-]\d+(?:[.,]\d+)?)$", low)
        if m and 0 <= int(m.group(1)) - 1 < len(b):
            k = float(m.group(2).replace(",", "."))
            x = b[int(m.group(1)) - 1]
            x[0], x[1] = max(0.0, x[0] + k), x[1] + k
            n += 1
            continue
        m = re.match(rf"^(\d+)[.)]?\s+{_T}\s*-\s*{_T}$", low)
        if m and 0 <= int(m.group(1)) - 1 < len(b):
            x = b[int(m.group(1)) - 1]
            x[0], x[1] = _sec(m, 2), _sec(m, 4)
            n += 1
            continue
        bad.append(ln)
    out = [[round(x, 3), round(y, 3), w] for i, (x, y, w) in enumerate(b) if i not in drop and y - x >= 0.03]
    return sorted(out, key=lambda x: x[0]), n, bad


def rebuild(rec: dict, beeps: list, to: int = 0) -> tuple[int, str]:
    """Новая YouTube-версия с пиками beeps → отправить. → (id нового сообщения, ошибка)."""
    WORK.mkdir(exist_ok=True)
    tag = f"bp{int(utcnow().timestamp() * 1000)}"
    src, out = WORK / f"{tag}_src.mp4", WORK / f"{tag}_yt.mp4"
    try:
        telegram.download(rec["src_file"], src)
        edit.rebleep(src, beeps, out)
        cap = (f"▶️ <b>YouTube Shorts</b> (запикано, правка пика)\n<code>{html.escape(rec.get('yt_title', ''))}</code>"
               if rec.get("yt_title") else "▶️ <b>YouTube Shorts</b> — запикано заново по твоей правке")
        mid, _ = telegram.video(out, cap, to)
        return (mid, "") if mid else (0, "Telegram не принял видео")
    except Exception as e:
        log(f"   ⚠️ перепик не вышел: {type(e).__name__}: {e}")
        return 0, f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        src.unlink(missing_ok=True)
        out.unlink(missing_ok=True)
