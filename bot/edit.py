"""Монтаж нарезки 1080x1920.
1) plan()   — отрезки от Gemini → резы по паузам между словами, длина видео 15–25 с.
2) render() — хук → вспышка + whoosh → история; кроп по лицам (плавно следит за людьми), один пуш-зум,
              цвет/резкость/виньетка/зерно, скорость 1.02, мем-подпись сверху только на время хука, громкость −14 LUFS.
3) banner() — стоп-кадр ровно посередине + баннер (зелёный фон вырезается, играет звук баннера), потом видео дальше;
              для YouTube — с пиком мата."""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import numpy as np

from .media import FF, duration
from .util import ROOT, log

W, H = 1080, 1920
SRC_W, SRC_H = 1920, 1080


# ---------- 1. план ----------
def _snap(t: float, words: list, start: bool) -> float:
    """Граница не должна резать слово: внутри слова → к его началу (для начала) или концу (для конца)."""
    for w, a, b in words:
        if a - 0.05 < t < b + 0.05:
            return max(0.0, a - 0.08) if start else b + 0.12
    return t


def phrase_start(t: float, words: list, back: float = 4.0, gap: float = 0.45) -> float:
    """Сдвинуть начало назад к началу фразы (пауза ≥ gap перед словом), не дальше back секунд."""
    ws = [w for w in words if w[1] < t + 0.05]
    i = len(ws) - 1
    while i > 0 and ws[i][1] - ws[i - 1][2] < gap and t - ws[i - 1][1] <= back:
        i -= 1
    return max(0.0, ws[i][1] - 0.08) if ws and t - ws[i][1] <= back else t


def phrase_end(t: float, words: list, fwd: float = 4.0, gap: float = 0.45) -> float:
    """Продлить конец до конца фразы: пока следующее слово идёт без паузы — люди договаривают."""
    end = t
    for w, a, b in words:
        if b <= end - 0.05:
            continue
        if a - end > gap or b - t > fwd:
            break
        end = max(end, b + 0.12)
    return end


def _tighten(merged: list, words: list, gap: float, hook: tuple, sp: float, min_video: float) -> list:
    """Темп без пустоты: паузы в речи длиннее gap внутри истории вырезаются (жёсткая склейка). Хвост после последнего
    слова (реакция, смех) не трогаем. Если ролик станет короче минимума — оставляем как было."""
    if gap <= 0:
        return merged
    out = []
    for a, b in merged:
        ws = [w for w in words if a - 0.05 <= w[1] and w[2] <= b + 0.05]
        if len(ws) < 2:
            out.append([a, b])
            continue
        cur = [a, None]
        for p, q in zip(ws, ws[1:]):
            if q[1] - p[2] > gap:
                cur[1] = min(b, p[2] + 0.22)
                out.append(cur)
                cur = [max(a, q[1] - 0.12), None]
        cur[1] = b
        out.append(cur)
    total = ((hook[1] - hook[0]) + sum(y - x for x, y in out)) / sp
    return [o for o in out if o[1] - o[0] > 0.25] if total >= min_video - 0.5 else merged


def plan(d: dict, words: list, cfg: dict, win_dur: float) -> dict | None:
    e = cfg["edit"]
    sp = float(e["speed"])
    # слабая модель иногда ставит время за пределами куска — такие отрезки выкидываем, остальные обрезаем по куску
    story = sorted([(max(0.0, float(s["start"])), min(win_dur, float(s["end"]))) for s in d.get("story", [])
                    if float(s["start"]) < win_dur - 1 and float(s["end"]) > 1])
    story = [(a, b) for a, b in story if b - a > 0.8]
    if not story:
        return None
    story = [(max(0.0, _snap(a, words, True)), min(win_dur, _snap(b, words, False))) for a, b in story]
    merged: list[list[float]] = []
    for a, b in story:  # слить перекрытия и стыки < 0.4 с
        if merged and a <= merged[-1][1] + 0.4:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    # завязка и развязка обязаны попасть в ролик: от setup_at до punch_at + реакция
    su, pu = d.get("setup_at"), d.get("punch_at")
    if isinstance(su, (int, float)) and 0 <= su < win_dur and su < merged[0][0]:
        merged[0][0] = _snap(float(su), words, True)
    if isinstance(pu, (int, float)) and 0 < pu < win_dur and pu + 0.8 > merged[-1][1]:
        merged[-1][1] = min(win_dur, _snap(float(pu) + 1.0, words, False))
    hs, he = float(d["hook"]["start"]), float(d["hook"]["end"])
    lo, hi = merged[0][0], merged[-1][1]
    outside = d.get("hook_outside") and 1.0 <= he - hs <= 4.0  # часть 2 серии: хук — конец части 1
    if not outside and (he - hs < 1.0 or he - hs > 4.0 or he < lo or hs > hi):  # хук 1–4 с внутри истории
        z = float(d.get("zoom_at") or hi - 1.5)
        z = min(max(z, lo + 1.2), hi - 1.0)
        hs, he = z - 1.2, z + 1.0
    hs, he = max(0.0, _snap(hs, words, True)), min(win_dur, _snap(he, words, False))

    def total() -> float:
        return ((he - hs) + sum(b - a for a, b in merged)) / sp

    # люди должны договорить: начало — с начала фразы, конец — когда фраза закончилась
    merged[0][0] = phrase_start(merged[0][0], words)
    merged[-1][1] = min(win_dur, phrase_end(merged[-1][1], words))
    # короче минимума — добираем ЗАВЯЗКУ (до момента): после панчлайна — немного реакции, иначе смысл теряется
    react = 0.3 if d.get("loop") else float(e.get("reaction", 2.0))  # зацикленный — без хвоста
    end0, guard = merged[-1][1], 0
    while total() < e["min_video"] and guard < 80:
        guard += 1
        if merged[-1][1] < min(win_dur, end0 + react) - 0.05:
            merged[-1][1] = min(win_dur, end0 + react, merged[-1][1] + 0.5)
        elif merged[0][0] > 0.3:
            merged[0][0] = max(0.0, merged[0][0] - 0.5)
        else:
            break
    merged[0][0] = _snap(merged[0][0], words, True)
    merged[-1][1] = min(win_dur, _snap(merged[-1][1], words, False))
    if total() < e["min_video"] - 0.3:
        return None
    # сильно длиннее максимума — не годится: обрезка с начала выкидывала лучший момент (30.11: плойка)
    if total() > float(d.get("_max") or e["max_video"] * float(e.get("max_over", 1.5))):
        log(f"   ⏭ история {total():.0f} с — слишком длинная, обрезать без потери смысла нельзя")
        return None
    # чуть длиннее — режем с начала истории (концовку не трогаем)
    while total() > float(d.get("_max") or e["max_video"]) and merged:
        over = (total() - e["max_video"]) * sp + 0.05
        a, b = merged[0]
        if b - a - over > 2.0:
            cut = _snap(a + over, words, True)  # лучше начать с начала следующей фразы, чем с середины
            nxt = [w[1] - 0.08 for i, w in enumerate(words) if cut <= w[1] <= cut + 3 and w[1] < b - 2
                   and (i == 0 or w[1] - words[i - 1][2] >= 0.45)]
            merged[0][0] = nxt[0] if nxt else cut
            break
        merged.pop(0)
    if not merged:
        return None
    merged = _tighten(merged, words, float(e.get("cut_pauses", 0) or 0), (hs, he), sp, float(e["min_video"]))
    zoom = float(d.get("zoom_at") or 0)
    names = [(str(n.get("name", "")).upper()[:18], float(n.get("at", -1))) for n in d.get("names") or []
             if str(n.get("name", "")).strip()]
    return {"hook": (hs, he), "story": [tuple(x) for x in merged], "zoom_src": zoom, "total": total(),
            "names": names}


# ---------- 2. кроп по лицам ----------
_det = []


def _detectors():
    if not _det:
        import cv2

        tmp = Path(tempfile.gettempdir())  # OpenCV не открывает пути с кириллицей — модели во временную папку
        for name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
            dst = tmp / f"kcb_{name}"
            if not dst.exists():
                shutil.copy(Path(cv2.__file__).parent / "data" / name, dst)
            _det.append(cv2.CascadeClassifier(str(dst)))
    return _det


def track_x(src: Path, a: float, b: float, cw: int, target=None) -> list[tuple[float, float]]:
    """Ключевые точки (время от начала отрезка, x кропа). Без target: кроп ширины cw покрывает как можно больше лиц.
    С target(t) → x центра того, кто сейчас говорит (от Gemini): кадр ведёт лицо говорящего, как оператор, —
    плавно, без рывков и без «мёртвой зоны» дрожания; при смене говорящего плавно переезжает к нему."""
    if target is not None:
        return _follow(src, a, b, cw, target)
    import cv2

    fps = 4
    raw = subprocess.run([FF, "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(src), "-vf",
                          f"fps={fps},scale=960:540,format=gray", "-f", "rawvideo", "-"], capture_output=True).stdout
    frames = np.frombuffer(raw, dtype=np.uint8)
    frames = frames[: len(frames) // (960 * 540) * 960 * 540].reshape(-1, 540, 960)
    sx = SRC_W / 960
    xs = []
    last = (SRC_W - cw) / 2
    front, profile = _detectors()
    for g in frames:
        faces = []  # (центр X в кадре 1920, ширина лица)
        for (x, y, w, h) in front.detectMultiScale(g, 1.1, 5, minSize=(40, 40)):
            faces.append(((x + w / 2) * sx, w * sx))
        for (x, y, w, h) in profile.detectMultiScale(g, 1.1, 5, minSize=(40, 40)):  # профиль влево
            faces.append(((x + w / 2) * sx, w * sx))
        for (x, y, w, h) in profile.detectMultiScale(cv2.flip(g, 1), 1.1, 5, minSize=(40, 40)):  # профиль вправо
            faces.append(((960 - x - w / 2) * sx, w * sx))
        if faces:
            best, best_x = -1.0, last
            for x0 in np.arange(0, SRC_W - cw + 1, 20):
                inside = sum(fw for cx, fw in faces if x0 + fw * 0.3 <= cx <= x0 + cw - fw * 0.3)
                # при равенстве — ближе к прошлому положению (меньше движения)
                val = inside - abs(x0 - last) * 0.02
                if val > best:
                    best, best_x = val, float(x0)
            last = best_x
        xs.append(last)
    if not xs:
        return [(0.0, (SRC_W - cw) / 2)]
    xs = np.array(xs)
    k = 5  # медиана убирает случайные срабатывания
    pad = np.pad(xs, (k // 2, k // 2), mode="edge")
    xs = np.array([np.median(pad[i:i + k]) for i in range(len(xs))])
    out, cur = [], xs[0]
    for i, x in enumerate(xs):  # не быстрее 260 px/с
        step = 260 / fps
        cur = cur + max(-step, min(step, x - cur))
        out.append((i / fps, float(cur)))
    return out[::2] if len(out) > 2 else out


_yn = []


def _yunet():
    """Детектор лиц YuNet (OpenCV, модель assets/models — проверена по хешу 04.12): точнее Haar, видит профиль,
    даёт точку носа. Нет модели — None (тогда старый Haar)."""
    if not _yn:
        import cv2

        src = ROOT / "assets" / "models" / "face_detection_yunet_2023mar.onnx"
        try:
            dst = Path(tempfile.gettempdir()) / "kcb_yunet.onnx"  # OpenCV не открывает пути с кириллицей
            if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                shutil.copy(src, dst)
            _yn.append(cv2.FaceDetectorYN.create(str(dst), "", (960, 540), 0.6, 0.3, 50))
        except Exception as e:
            log(f"   YuNet не загрузился ({type(e).__name__}) — Haar")
            _yn.append(None)
    return _yn[0]


def _faces(g, sx: float) -> list[tuple[float, float]]:
    """Лица на кадре → [(x носа, ширина лица)] в координатах исходного кадра (× sx). g — BGR (YuNet) или серый (Haar)."""
    import cv2

    if g.ndim == 3:
        yn = _yunet()
        if yn is not None:
            yn.setInputSize((g.shape[1], g.shape[0]))
            _, f = yn.detect(g)
            return [] if f is None else [(float(r[8]) * sx, float(r[2]) * sx) for r in f]
        g = cv2.cvtColor(g, cv2.COLOR_BGR2GRAY)
    front, profile = _detectors()
    out = []
    for (x, y, w, h) in front.detectMultiScale(g, 1.1, 5, minSize=(40, 40)):
        out.append(((x + w / 2) * sx, w * sx))
    for (x, y, w, h) in profile.detectMultiScale(g, 1.1, 5, minSize=(40, 40)):
        out.append(((x + w / 2) * sx, w * sx))
    for (x, y, w, h) in profile.detectMultiScale(cv2.flip(g, 1), 1.1, 5, minSize=(40, 40)):
        out.append(((g.shape[1] - x - w / 2) * sx, w * sx))
    return out


def _keyframes(path: Path, a: float, b: float, w: int, h: int):
    cmd = [FF, "-v", "error", "-skip_frame", "nokey", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(path),
           "-vf", f"scale={w}:{h}", "-fps_mode", "passthrough", "-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    fr = np.frombuffer(raw, dtype=np.uint8)
    return fr[: len(fr) // (w * h * 3) * w * h * 3].reshape(-1, h, w, 3)


def _frames(path: Path, a: float | None, b: float | None, fps: float, w: int, h: int):
    if fps <= 1.0 and a is not None:  # редкие кадры (раскладка, где люди в вебке): только ключевые кадры —
        fr = _keyframes(path, a, b, w, h)  # не декодировать весь кусок 1080p60 ради 3–16 кадров (в разы быстрее)
        want = max(1, int(round((b - a) * fps)))
        if len(fr) >= min(want, 3):
            idx = np.linspace(0, len(fr) - 1, min(want, len(fr))).round().astype(int)
            return fr[idx]
    cmd = [FF, "-v", "error"] + (["-ss", f"{a:.2f}", "-t", f"{b - a:.2f}"] if a is not None else []) + \
        ["-i", str(path), "-vf", f"fps={fps},scale={w}:{h}", "-pix_fmt", "bgr24", "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    fr = np.frombuffer(raw, dtype=np.uint8)
    return fr[: len(fr) // (w * h * 3) * w * h * 3].reshape(-1, h, w, 3)


def face_ratio(path: Path, fps: float = 1.0) -> float:
    """Доля кадров готового ролика, где видно хотя бы одно лицо (камера не показывает пустоту)."""
    fr = _frames(path, None, None, fps, 540, 960)
    if not len(fr):
        return 1.0
    return sum(1 for g in fr if any(w >= 40 for _, w in _faces(g, 1.0))) / len(fr)


def _follow(src: Path, a: float, b: float, cw: int, target) -> list[tuple[float, float]]:
    """Камера-оператор: «невидимая точка» на носу того, кто говорит; кадр плавно ведёт её. Мелкие движения — не
    дёргаемся (мёртвая зона), разгон и торможение плавные, а лицо ВСЕГДА целиком в кадре (у края — догоняем)."""
    fps = 6
    frames = _frames(src, a, b, fps, 960, 540)
    sx = SRC_W / 960
    # кто говорит (рот в такт звуку) или кто ДЕЙСТВУЕТ (залез на стол, прыгает) — точнее, чем примерный x от Gemini
    act: list = []
    talk = _talker(frames, sx, fps, _env(src, a, b, fps, len(frames)), act)
    in_act = {j for i0, i1, _ in act for j in range(i0, i1 + 1)}
    want, widths = [], []
    last_face = None
    for i, g in enumerate(frames):
        # кто главный: ДЕЙСТВИЕ (залез на стол) → на нём; иначе Gemini (слышит и видит, кто говорит), а детектор рта
        # только уточняет лицо, если согласен с ней; без подсказки Gemini — детектор рта
        gx = target(a + i / fps)
        if i in in_act or gx is None:
            tx = talk[i] if talk[i] is not None else gx
        else:
            tx = talk[i] if talk[i] is not None and abs(talk[i] - gx) < 300 else gx
        faces = [f for f in _faces(g, sx) if f[1] >= 60]  # совсем мелкие — далёкий фон или ложные
        if tx is None:
            tx = last_face if last_face is not None else SRC_W / 2
        near = [f for f in faces if abs(f[0] - tx) < 420]  # говорящий — ближайший к его месту
        if near:
            f = min(near, key=lambda f: abs(f[0] - tx) + (0.6 * abs(f[0] - last_face) if last_face else 0))
            cx, fw = f
            last_face = cx
        elif last_face is not None:  # говорящего не видно — остаёмся на человеке, а не уезжаем в пустоту
            cx, fw = last_face, widths[-1] if widths else 200
        elif faces:
            cx, fw = min(faces, key=lambda f: abs(f[0] - tx))
            last_face = cx
        else:
            cx, fw = tx, 200
        want.append(cx)
        widths.append(fw)
    if not want:
        return [(0.0, (SRC_W - cw) / 2)]
    w = np.array(want, dtype=float)
    k = 5  # медиана — убрать одиночные промахи детектора
    pad = np.pad(w, (k // 2, k // 2), mode="edge")
    w = np.array([np.median(pad[i:i + k]) for i in range(len(w))])
    out, cur, vel = [], w[0], 0.0
    for i, x in enumerate(w):
        err = x - cur
        if abs(err) > cw * 0.55:  # заговорил другой человек далеко — быстрый перевод камеры (как сделал бы монтажёр)
            cur, vel = x, 0.0
            err = 0.0
        if abs(err) < 25:  # мёртвая зона: голова чуть качнулась — камера стоит
            err = 0.0
        vel = 0.6 * vel + 0.4 * max(-420 / fps, min(420 / fps, err * 0.45))  # плотно ведём нос, до 420 px/с
        cur += vel
        room = cw / 2 - widths[i] * 0.75  # лицо целиком в кадре: нос не ближе 0,75 ширины лица к краю
        if room > 0 and abs(x - cur) > room:
            cur = x - room if x > cur else x + room
            vel = 0.0
        out.append((i / fps, float(min(max(0.0, cur - cw / 2), SRC_W - cw))))
    return out[::2] if len(out) > 2 else out


def _faces_lm(g) -> list[tuple]:
    """YuNet: [(x носа, ширина лица, x0, y0, x1, y1 рта, fx, fy, fw, fh лица)] в пикселях кадра g (BGR)."""
    yn = _yunet()
    if yn is None or g.ndim != 3:
        return []
    yn.setInputSize((g.shape[1], g.shape[0]))
    _, f = yn.detect(g)
    out = []
    for r in f if f is not None else []:
        mx0, mx1 = min(r[10], r[12]), max(r[10], r[12])
        my = (r[11] + r[13]) / 2
        pw = max(6.0, (mx1 - mx0) * 0.35)
        out.append((float(r[8]), float(r[2]), mx0 - pw, my - r[3] * 0.12, mx1 + pw, my + r[3] * 0.18,
                    float(r[0]), float(r[1]), float(r[2]), float(r[3])))
    return out


def _env(src: Path, a: float, b: float, fps: float, n: int) -> np.ndarray:
    """Громкость речи по кадрам (RMS полосы голоса 300–3000 Гц) — сверять, чей рот двигается в такт звуку."""
    from .media import audio16k
    try:
        au = audio16k(src, a, b)
    except Exception:
        return np.zeros(n)
    if not len(au):
        return np.zeros(n)
    sp = np.fft.rfft(au)
    fr = np.fft.rfftfreq(len(au), 1 / 16000)
    sp[(fr < 300) | (fr > 3000)] = 0
    v = np.fft.irfft(sp, len(au))
    hop = 16000 / fps
    return np.array([float(np.sqrt(np.mean(v[int(k * hop):int((k + 1) * hop)] ** 2) + 1e-12)) if int(k * hop) < len(v)
                     else 0.0 for k in range(n)])


def _talker(frames, sx: float, fps: float, env=None, action: list | None = None) -> list[float | None]:
    """Кто сейчас главный в кадре (07.12 — точнее):
    1) ГОВОРИТ тот, у кого рот двигается сильнее, чем голова целиком (смех/кивки/жевание не путают), и В ТАКТ звуку
       речи (корреляция с громкостью голоса env);
    2) ДЕЙСТВИЕ важнее разговора: если кто-то двигается всем телом намного сильнее остальных (залез на стол, прыгает,
       танцует, ломает) — камера на нём, даже если говорят другие. Такие отрезки пишутся в action [(i0, i1, x)].
    → x носа (1920) на каждый кадр или None (непонятно)."""
    import cv2

    tracks: list[dict] = []  # {x, last, mouth: {кадр: e}, body: {кадр: e}, prev, prevh}
    n = len(frames)
    grays = [cv2.cvtColor(g, cv2.COLOR_BGR2GRAY) for g in frames]
    small = [cv2.resize(x, (x.shape[1] // 2, x.shape[0] // 2)).astype(np.int16) for x in grays]
    for i, g in enumerate(frames):
        gray = grays[i]
        diff = np.abs(small[i] - small[i - 1]) if i else None  # движение всего кадра (для «действия»)
        for x, w, x0, y0, x1, y1, fx, fy, fw, fh in _faces_lm(g):
            if w < 28:
                continue
            x0, y0 = int(max(0, x0)), int(max(0, y0))
            x1, y1 = int(min(gray.shape[1], x1)), int(min(gray.shape[0], y1))
            if x1 - x0 < 4 or y1 - y0 < 3:
                continue
            patch = cv2.resize(gray[y0:y1, x0:x1], (24, 12)).astype(np.float32)
            patch = (patch - patch.mean()) / (patch.std() + 6)
            hx0, hy0 = int(max(0, fx)), int(max(0, fy))
            hx1, hy1 = int(min(gray.shape[1], fx + fw)), int(min(gray.shape[0], fy + fh * 0.45))
            head = cv2.resize(gray[hy0:max(hy0 + 2, hy1), hx0:max(hx0 + 2, hx1)], (24, 12)).astype(np.float32)
            head = (head - head.mean()) / (head.std() + 6)
            # щёки слева и справа от рта: двигаются вместе со ртом — это рука у лица/жевание, а не речь
            cx0, cx1 = int(max(0, fx)), int(min(gray.shape[1], fx + fw))
            ck = [gray[y0:y1, cx0:x0], gray[y0:y1, x1:cx1]]
            ck = [cv2.resize(c, (8, 12)) for c in ck if c.shape[0] >= 3 and c.shape[1] >= 3]
            cheek = np.hstack(ck).astype(np.float32) if ck else None
            if cheek is not None:
                cheek = (cheek - cheek.mean()) / (cheek.std() + 6)
            tr = min((t for t in tracks if abs(t["x"] - x) < max(40, w * 0.8) and i - t["last"] <= 3),
                     key=lambda t: abs(t["x"] - x), default=None)
            if tr is None:
                tr = {"x": x, "last": i, "mouth": {}, "body": {}, "prev": None, "prevh": None, "prevc": None}
                tracks.append(tr)
            if tr["prev"] is not None and i - tr["last"] == 1:
                em = float(np.abs(patch - tr["prev"]).mean())
                eh = float(np.abs(head - tr["prevh"]).mean())
                pc = tr.get("prevc")
                ec = float(np.abs(cheek - pc).mean()) if cheek is not None and pc is not None and pc.shape == cheek.shape else 0.0
                tr["mouth"][i] = max(0.0, em - 0.7 * max(eh, ec))  # рот минус движение головы/руки у лица
            if diff is not None:  # тело: от макушки до ~4 лиц вниз, шириной ~2.6 лица
                bx0, bx1 = int(max(0, (x - 1.3 * w) / 2)), int(min(diff.shape[1], (x + 1.3 * w) / 2))
                by0, by1 = int(max(0, (fy - 0.3 * fh) / 2)), int(min(diff.shape[0], (fy + 4 * fh) / 2))
                if bx1 > bx0 and by1 > by0:
                    tr["body"][i] = float(diff[by0:by1, bx0:bx1].mean())
            tr["x"], tr["last"], tr["prev"], tr["prevh"], tr["prevc"] = x, i, patch, head, cheek
    out: list[float | None] = [None] * n
    k = max(3, int(fps))  # окно ~1 с
    env = np.asarray(env if env is not None and len(env) >= n else np.zeros(n), dtype=float)
    cur, act = None, None
    speech = float(np.percentile(env, 90)) * 0.25 if env.any() else 0.0  # «кто-то говорит» — громче этого
    since = 10 ** 6  # кадров с последней смены говорящего
    for i in range(n):
        since += 1
        lo, hi = max(0, i - k), min(n, i + k + 1)
        sc, bd = [], []
        for t in tracks:
            js = [j for j in range(lo, hi) if j in t["mouth"]]
            if len(js) >= k // 2:
                e = np.array([t["mouth"][j] for j in js])
                a_ = env[js]
                c = float(np.corrcoef(e, a_)[0, 1]) if len(js) >= 4 and e.std() > 1e-6 and a_.std() > 1e-9 else 0.0
                sc.append((float(e.mean()) * (1 + 1.5 * max(0.0, c)), t))
            jb = [t["body"][j] for j in range(lo, hi) if j in t["body"]]
            if len(jb) >= k // 2:
                bd.append((float(np.mean(jb)), t))
        # действие: тело одного намного подвижнее остальных (и само по себе заметно)
        act_now = None
        if bd:
            bd.sort(key=lambda z: -z[0])
            sec = bd[1][0] if len(bd) > 1 else 2.0
            if bd[0][0] >= 15.0 and bd[0][0] > 2.0 * max(sec, 3.0):  # жесты рукой ~10, прыжок на стол 18–33
                act_now = bd[0][1]
        if act_now is not None:
            act = act_now
        elif act is not None:  # действие кончилось — держим ещё ~1 с, чтобы не дёргаться
            jb = [act["body"][j] for j in range(lo, hi) if j in act["body"]]
            if not jb or np.mean(jb) < 8.0:
                act = None
        if act is not None:
            out[i] = act["x"] * sx
            if action is not None:
                if action and action[-1][1] == i - 1 and abs(action[-1][2] - act["x"] * sx) < 300:
                    action[-1] = (action[-1][0], i, act["x"] * sx)
                else:
                    action.append((i, i, act["x"] * sx))
            continue
        if not sc:
            continue
        sc.sort(key=lambda z: -z[0])
        best = sc[0]
        second = sc[1][0] if len(sc) > 1 else 0.0
        talking = float(env[lo:hi].mean()) > speech  # в тишине (смех, паузы) говорящего не меняем
        if cur is None or (best[1] is not cur and talking and (len(sc) == 1 or best[0] > second * 1.35)
                           and (since >= 1.5 * fps or best[0] > second * 2.2)):  # явно он, и не чаще раза в 1,5 с
            if best[1] is not cur:
                since = 0
            cur = best[1]
        if cur is not None:
            near = [f for f in range(lo, hi) if f in cur["mouth"]]
            out[i] = cur["x"] * sx if near else None
    return out


def _x_expr(keys: list[tuple[float, float]], sp: float) -> str:
    """Кусочно-линейное x(t) для фильтра crop (t — время уже ускоренного отрезка)."""
    keys = [(t / sp, x) for t, x in keys]
    if len(keys) == 1:
        return f"{keys[0][1]:.0f}"
    expr = f"{keys[-1][1]:.0f}"
    for (t0, x0), (t1, x1) in reversed(list(zip(keys, keys[1:]))):
        expr = f"if(lt(t,{t1:.2f}),{x0:.1f}+({x1 - x0:.1f})*(t-{t0:.2f})/{max(t1 - t0, 0.01):.2f},{expr})"
    return expr


# ---------- общее ----------
def _run(args: list[str], what: str) -> None:
    r = subprocess.run([FF, "-nostdin", "-v", "error", "-y"] + args, capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise RuntimeError(f"ffmpeg ({what}): {r.stderr[-1500:]}")


def _esc(p: Path) -> str:
    return str(p).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


POP = "{\\fad(100,0)\\t(0,220,\\fscx110\\fscy110)\\t(220,450,\\fscx100\\fscy100)}"  # надпись «выпрыгивает»


SUBPOP = r"{\fscx118\fscy118\t(0,90,\fscx100\fscy100)}"  # слово чуть «выпрыгивает» в момент, когда его говорят


def subtitle_index(p: dict, words: list, cfg: dict) -> list[tuple[int, float, str]]:
    """Для правки автором: [(номер слова в списке words, секунда в готовом ролике, слово)] в порядке показа."""
    sp = float(cfg["edit"]["speed"])
    out, off, seen = [], 0.0, set()
    for a, b in _segments(p):
        for i, wd in enumerate(words):
            if a - 0.05 <= wd[1] < b and i not in seen:
                seen.add(i)
                out.append((i, off + (wd[1] - a) / sp, str(wd[0])))
        off += (b - a) / sp
    return out


def subtitle_events(p: dict, words: list, cfg: dict) -> list[tuple[str, str, float, float]]:
    """Слова (Whisper, время куска) → субтитры по одному слову на таймлайне готового ролика. Мат — со звёздочками."""
    sp = float(cfg["edit"]["speed"])
    rx = re.compile(cfg["profanity"])
    anywhere = re.compile(cfg["profanity_any"]) if cfg.get("profanity_any") else None
    out, off = [], 0.0
    for a, b in _segments(p):
        seg = []
        for wd in words:
            w, ws, we = wd[0], wd[1], wd[2]
            key = len(wd) > 3 and wd[3]
            if a - 0.05 <= ws < b:
                clean = re.sub(r"[^\w* -]", "", w).upper().strip()
                if not clean:
                    continue
                low = clean.lower()
                if rx.match(low) or (anywhere and anywhere.search(low)) or "*" in low:
                    clean = clean[0] + "*" * max(2, len(clean) - 2) + clean[-1] if len(clean) > 2 else clean[0] + "*"
                seg.append((clean, off + (ws - a) / sp, off + (min(we, b) - a) / sp, key))
        col = SUB_COLORS.get(str(cfg["edit"].get("_sub_color") or cfg["edit"].get("sub_color") or "classic"),
                             ("", ""))[0]
        if str(cfg["edit"].get("sub_mode", "phrase")) == "word":  # по одному слову (как было до 07.12)
            for i, (txt, s, e, key) in enumerate(seg):
                if col:  # цветная тема: все слова цветом, ключевые — белым и крупнее
                    txt = ("{\\c&H00FFFFFF&\\fscx118\\fscy118}" + txt if key else "{\\c" + col + "}" + txt)
                elif key:  # ключевое слово — жёлтым (как в топовых нарезках)
                    txt = "{\\c&H0000E6FF&}" + txt + "{\\c&H00FFFFFF&}"
                nxt = seg[i + 1][1] if i + 1 < len(seg) else e + 0.35
                out.append(("Sub", txt, s, max(s + 0.18, min(nxt, e + 0.45))))
        else:  # 07.12: фраза 2–4 слова, звучащее СЕЙЧАС слово подсвечено (караоке, как в топовых нарезках)
            out += _phrase_events(seg, col, off + (b - a) / sp - 0.02)
        off += (b - a) / sp
    return out


def _phrase_events(seg: list, col: str, stop: float = 1e9) -> list[tuple[str, str, float, float]]:
    """[(слово, с, по, ключевое)] → фразы ≤ 4 слов / ≤ 18 букв (новая фраза и на паузе ≥ 0,4 с); на каждое слово —
    своё событие: вся фраза, звучащее слово — жёлтым (в цветной теме — белым) и крупнее, ключевое — чуть крупнее."""
    on = "{\\c&H00FFFFFF&\\fscx114\\fscy114}" if col else "{\\c&H0000E6FF&\\fscx114\\fscy114}"
    base = "{\\c" + col + "\\fscx100\\fscy100}" if col else "{\\c&H00FFFFFF&\\fscx100\\fscy100}"
    keyst = "{\\fscx106\\fscy106}"
    groups, cur = [], []
    for w in seg:
        if cur and (len(cur) >= 4 or sum(len(x[0]) for x in cur) + len(w[0]) > 18 or w[1] - cur[-1][2] >= 0.4):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    out, last = [], -1e9
    for gi, g in enumerate(groups):
        g_end = min(g[-1][2] + 0.35, groups[gi + 1][0][1]) if gi + 1 < len(groups) else g[-1][2] + 0.45
        for i, (_, s, e, _) in enumerate(g):
            nxt = g[i + 1][1] if i + 1 < len(g) else g_end
            txt = " ".join((on if j == i else (base + keyst if k else base)) + t + base
                           for j, (t, _, _, k) in enumerate(g))
            s = max(s, last)  # строго по очереди: одно событие на экране
            e2 = min(stop, max(nxt, s + 0.04))  # не заходить в следующий кусок
            if e2 > s:
                out.append(("Sub", txt, s, e2))
                last = e2
    return out


def _ass(path: Path, events: list[tuple[str, str, float, float]], cfg: dict, low: int = 230) -> None:
    """events: [(стиль, текст, с, по)]. Стили: Hook — мем-подпись сверху; Num — номер в подборке; Name — имя
    человека (плашка внизу картинки); End — «продолжение» внизу. low — отступ снизу до низа картинки с людьми."""
    e = cfg["edit"]
    ts = lambda x: f"{int(x // 3600)}:{int(x % 3600 // 60):02d}:{x % 60:05.2f}"
    f = e["hook_font"]
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,"
        "StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
        f"Style: Hook,{f},{e['hook_size']},&H0000F0FF,&H0000F0FF,&H00000000,&H90000000,0,0,0,0,"
        "100,100,0,0,1,9,4,8,60,60,70,1",
        f"Style: Num,{f},150,&H0000F0FF,&H0000F0FF,&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,10,5,2,60,60,30,1",
        f"Style: Name,{f},76,&H00FFFFFF,&H00FFFFFF,&H000000E6,&H000000E6,0,0,0,0,100,100,3,0,3,16,0,1,50,50,"
        f"{low + 20},1",
        f"Style: What,{f},62,&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,7,3,2,70,70,215,1",
        f"Style: End,{f},64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,7,3,2,60,60,70,1",
        # субтитры под голос (стиль @spengh3): слово капсом, белое, толстая чёрная обводка + тень, ниже середины
        f"Style: Sub,{f},{e.get('sub_size', 76)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,1,0,1,"
        f"8,4,2,40,40,{e.get('sub_margin', 690)},1",
        # водяной знак канала — маленький, полупрозрачный, в углу
        f"Style: Mark,{f},{e.get('watermark_size', 34)},&H50FFFFFF,&H50FFFFFF,&H70000000,&H00000000,0,0,0,0,"
        f"100,100,1,0,1,2,0,9,0,40,{e.get('watermark_y', 40)},1",
        # заголовок-суть: белый, ключевые слова (*так*) — жёлтые
        f"Style: Title,{f},{e.get('title_size', 70)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,0,0,0,0,100,100,0,0,"
        f"1,8,4,8,50,50,90,1",
        "[Events]", "Format: Layer,Start,End,Style,Effect,Text"]
    for style, text, a, b in events:
        text = text.replace("\n", "\\N")
        if style == "Title":  # *ключевые слова* → жёлтым
            text = re.sub(r"\*([^*]+)\*", lambda m: "{\\c&H0000E6FF&}" + m.group(1) + "{\\c&H00FFFFFF&}", text)
        pop = SUBPOP if style == "Sub" else POP
        lines.append(f"Dialogue: 0,{ts(a)},{ts(b)},{style},,{pop}{text}")
    path.write_text("\n".join(lines), encoding="utf-8")


def _segments(p: dict) -> list[tuple[float, float]]:
    return [p["hook"]] + list(p["story"])


def timeline_map(p: dict, sp: float):
    """Время в исходном куске → время в готовом видео (для пика и зума). None — момент не попал в видео."""
    offs, t = [], 0.0
    for a, b in _segments(p):
        offs.append((a, b, t))
        t += (b - a) / sp

    def f(x: float, prefer_story: bool = True):
        hits = [(off + (x - a) / sp) for a, b, off in offs if a - 0.02 <= x <= b + 0.02]
        if not hits:
            return None
        return hits[-1] if prefer_story else hits[0]
    return f


# ---------- 2. основной монтаж ----------
def frame_crop(frame: dict | None, cfg: dict) -> tuple[int, float | None]:
    """Что показывать (решает Gemini, может поправить пользователь): faces — следить за лицами (кроп crop_w);
    point — неподвижно на месте действия x (0 — левый край кадра, 1 — правый: монитор, руки, телефон);
    wide — шире (wide_w), чтобы было видно всё действие. → (ширина кропа, x кропа или None = следить за лицами)."""
    e = cfg["edit"]
    mode = (frame or {}).get("mode") or e.get("default_mode", "faces")
    # close — крупно на человека в момент действия/угара (вертикаль 9:16 целиком на него)
    cw = {"wide": int(e.get("wide_w", 1440)), "close": int(e.get("close_w", 608))}.get(mode, int(e["crop_w"]))
    if mode == "follow":  # плавно за говорящим (x — из camera по времени)
        return cw, None
    if mode in ("wide", "point", "close"):
        try:
            fx = min(1.0, max(0.0, float((frame or {}).get("x", 0.5))))
        except (TypeError, ValueError):
            fx = 0.5
        return cw, min(max(0.0, fx * SRC_W - cw / 2), SRC_W - cw)
    return cw, None


def shots_of(d: dict, dur: float) -> list[dict]:
    """Камера по ходу ролика от Gemini → проверенные куски [{start, end, mode, x}] (время куска стрима)."""
    out = []
    for x in d.get("camera") or []:
        try:
            a, b, mode = float(x["start"]), float(x["end"]), str(x["mode"])
        except (KeyError, TypeError, ValueError):
            continue
        if mode in ("faces", "point", "wide", "close", "follow") and 0 <= a < b <= dur + 0.5 and b - a >= 0.8:
            out.append({"start": a, "end": b, "mode": mode, "x": x.get("x", 0.5)})
    return sorted(out, key=lambda s: s["start"])


def _pieces(segs: list[tuple[Path, float, float]], shots: list[dict] | None, frame: dict | None):
    """Разрезать отрезки по сменам камеры → [(файл, с, по, кадр, первый кусок отрезка, последний)]."""
    out = []
    for src, s, t in segs:
        pts = sorted({s, t} | {x for sh in shots or [] for x in (sh["start"], sh["end"]) if s + 0.8 < x < t - 0.8})
        parts = []
        for a, b in zip(pts, pts[1:]):
            mid = (a + b) / 2
            fr = next((sh for sh in shots or [] if sh["start"] <= mid < sh["end"]), None) or frame
            if parts and (b - a < 0.8 or parts[-1][3] == fr):  # крошки и одинаковые кадры — склеить
                parts[-1] = (src, parts[-1][1], b, parts[-1][3])
            else:
                parts.append((src, a, b, fr))
        out += [(p[0], p[1], p[2], p[3], i == 0, i == len(parts) - 1) for i, p in enumerate(parts)]
    return out


def split_geom(cfg: dict) -> tuple[int, int, int]:
    """«Вебка + игра» (образец автора 04.12): две половины на весь кадр, без размытых полос и пятен —
    сверху вебка крупно, снизу центр экрана (прицел/рулетка). → (y верха, высота вебки, высота игры)."""
    th = int(cfg["edit"].get("split_cam_h", 900))
    return 0, th, H - th


def _cam_x(src: Path, s: float, t: float, cfg: dict, cw: int, box: list | None = None) -> int:
    """x кропа внутри окошка вебки: чтобы люди были в центре половинки с вебкой."""
    bx, by, bw, bh = box or cfg["edit"].get("cam_box", [0, 0, 625, 351])
    xs = []
    try:
        for g in _frames(src, s, t, max(0.3, 3 / max(t - s, 1.0)), 960, 540):
            xs += [x for x, w in _faces(g, 2.0) if bx <= x <= bx + bw and w >= 20]
    except Exception:
        pass
    cx = float(np.median(xs)) if xs else bx + bw / 2
    return int(min(max(bx, cx - cw / 2), bx + bw - cw))


_layouts: dict[tuple, dict | None] = {}


def _line_v(st, x: int, y0: int, y1: int) -> float:
    """Доля строк y0..y1, где в столбце x (±1) есть неподвижная граница."""
    y0, y1 = max(0, y0), min(st.shape[0], y1)
    if y1 - y0 < 5 or not 1 <= x < st.shape[1] - 1:
        return 0.0
    return float(st[y0:y1, x - 1:x + 2].max(axis=1).mean())


def _line_h(st, y: int, x0: int, x1: int) -> float:
    x0, x1 = max(0, x0), min(st.shape[1], x1)
    if x1 - x0 < 5 or not 1 <= y < st.shape[0] - 1:
        return 0.0
    return float(st[y - 1:y + 2, x0:x1].max(axis=0).mean())


def _pane(st, cx: int, cy: int, need: float = 0.6) -> list[int]:
    """Окно (панель) раскладки стрима вокруг точки: ищем ближайшие неподвижные рамки во все 4 стороны.
    Граница засчитывается, только если тянется ≥ need длины стороны (край стола/телевизора в камере — нет).
    → [x0, y0, x1, y1] в пикселях карты st (960x540)."""
    h, w = st.shape
    box = [cx - 50, cy - 50, cx + 50, cy + 50]  # сначала — рамки, проходящие рядом с точкой
    for _ in range(4):  # уточняем: длина сторон зависит от найденного окна
        x0, y0, x1, y1 = box
        nx0 = next((x for x in range(cx - 20, 0, -1) if _line_v(st, x, y0, y1) >= need), 0)
        nx1 = next((x for x in range(cx + 20, w - 1) if _line_v(st, x, y0, y1) >= need), w - 1)
        ny0 = next((y for y in range(cy - 20, 0, -1) if _line_h(st, y, nx0, nx1) >= need), 0)
        ny1 = next((y for y in range(cy + 20, h - 1) if _line_h(st, y, nx0, nx1) >= need), h - 1)
        nb = [nx0, ny0, nx1, ny1]
        if nb == box:
            break
        box = nb
    return box


def layout(src: Path, a: float, b: float) -> dict | None:
    """Где на стриме окошко вебки и где игра (раскладки у стримов разные: вебка слева сверху, справа снизу в рамке…).
    Ищем лица (YuNet) → окно вокруг них по неподвижным рамкам; игра — самое «живое» окно вне вебки.
    → {"cam": [x, y, w, h], "game": [x, y, w, h]} в пикселях 1920x1080, или None (обычная камера на комнату)."""
    key = (str(src), round(a), round(b))
    if key in _layouts:
        return _layouts[key]
    import cv2

    res = None
    try:
        fr = _frames(src, a, b, max(0.5, 12 / max(b - a, 1.0)), 960, 540)[:16]
        if len(fr) >= 4:
            gray = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) for f in fr]
            ed = np.mean([cv2.Canny(g, 40, 120) > 0 for g in gray], axis=0)
            st = ed >= 0.5  # границы, которые стоят на месте почти во всех кадрах (рамки окон раскладки)
            mot = np.mean([cv2.absdiff(gray[i], gray[i - 1]) for i in range(1, len(gray))], axis=0)
            yn = _yunet()
            pts = []
            if yn is not None:
                yn.setInputSize((960, 540))
                for f in fr:
                    _, ff = yn.detect(f)
                    pts += [(float(r[0] + r[2] / 2), float(r[1] + r[3] / 2)) for r in (ff if ff is not None else [])
                            if r[2] >= 14]
            cams: dict[tuple, int] = {}  # окно вебки → сколько раз в нём нашлось лицо (вебок бывает две)
            for fx, fy in pts:
                bx = tuple(_pane(st, int(fx), int(fy)))
                x0, y0, x1, y1 = bx
                area = (x1 - x0) * (y1 - y0) / (960 * 540)
                if 0.04 <= area <= 0.45 and x1 - x0 >= 120 and y1 - y0 >= 90:
                    def inter(k):
                        iw = min(k[2], bx[2]) - max(k[0], bx[0])
                        ih = min(k[3], bx[3]) - max(k[1], bx[1])
                        small = min((k[2] - k[0]) * (k[3] - k[1]), (x1 - x0) * (y1 - y0))
                        return max(0, iw) * max(0, ih) / max(1, small)
                    same = next((k for k in cams if inter(k) >= 0.5), None)  # то же окно (внутренняя линия сбила)
                    if same is None:
                        cams[bx] = 1
                    else:
                        big = max(same, bx, key=lambda k: (k[2] - k[0]) * (k[3] - k[1]))
                        cams[big] = cams.pop(same) + 1
            cams = {k: v for k, v in cams.items() if v >= max(2, len(fr) // 4)}
            if cams:
                order = sorted(cams, key=lambda k: -cams[k])
                m = mot.copy()
                for x0, y0, x1, y1 in order:
                    m[max(0, y0 - 4):y1 + 4, max(0, x0 - 4):x1 + 4] = -1
                best = None  # окно игры: самое большое «живое» окно раскладки вне вебок
                for sy in range(40, 540, 60):
                    for sx in range(40, 960, 60):
                        if m[sy, sx] < 0:
                            continue
                        g = _pane(st, sx, sy)
                        ga = (g[2] - g[0]) * (g[3] - g[1]) / (960 * 540)
                        if not 0.12 <= ga <= 0.9:
                            continue
                        sub = m[g[1]:g[3], g[0]:g[2]]
                        mv = float(sub[sub >= 0].mean()) if (sub >= 0).any() else 0.0
                        if best is None or ga * min(1.0, mv / 3) > best[0]:
                            best = (ga * min(1.0, mv / 3), g)
                g0, g1, g2, g3 = best[1] if best else (0, 0, 959, 539)  # нет отдельного окна — игра на весь экран
                # внутрь на 6 px (×2): без цветной рамки окна
                cl = [[x0 * 2 + 12, y0 * 2 + 12, (x1 - x0) * 2 - 24, (y1 - y0) * 2 - 24] for x0, y0, x1, y1 in order]
                res = {"cam": cl[0], "cams": cl, "game": [g0 * 2, g1 * 2, (g2 - g0) * 2, (g3 - g1) * 2]}
    except Exception as e:
        log(f"   раскладка стрима: {type(e).__name__}: {e}")
    _layouts[key] = res
    return res


def game_crop(lay: dict | None, cfg: dict, gw_ratio: float) -> tuple[int, int, int, int]:
    """Кроп игры для нижней половины (пропорция gw_ratio = ширина/высота): в окне игры, мимо вебки."""
    bx, by, bw, bh = (lay or {}).get("cam") or cfg["edit"].get("cam_box", [0, 0, 625, 351])
    gx, gy, gw, gh = (lay or {}).get("game") or [0, 0, SRC_W, SRC_H]
    ch = gh
    cw = int(round(ch * gw_ratio / 2) * 2)
    if cw > gw:  # окно игры узкое — по ширине
        cw = gw - gw % 2
        ch = int(round(cw / gw_ratio / 2) * 2)
    x = gx + (gw - cw) / 2
    y = gy + (gh - ch) / 2
    for bx, by, bw, bh in (lay or {}).get("cams") or [[bx, by, bw, bh]]:  # все вебки (их бывает две)
        bx, by, bw, bh = bx - 14, by - 14, bw + 28, bh + 28  # с рамкой окна
        if x < bx + bw and x + cw > bx and y < by + bh and y + ch > by:  # вебка поверх кропа — сдвигаем вбок
            right, left = bx + bw, bx - cw
            x = right if right + cw <= max(gx + gw, SRC_W) else max(0, left)
    x = int(min(max(0, x), SRC_W - cw))
    y = int(min(max(0, y), SRC_H - ch))
    return cw, ch, x, y


def loud_spans(src: Path, segs: list[tuple[float, float]], sp: float) -> list[tuple[float, float]]:
    """Крик/взрыв эмоций по звуку → отрезки на таймлайне ролика (0,7–4 с). Нужны, чтобы в «вебка + игра»
    в момент ора камера переключалась на вебку целиком, даже если Gemini это не отметила."""
    out, off = [], 0.0
    vals = []
    for s, t in segs:
        raw = subprocess.run([FF, "-v", "error", "-ss", f"{s:.2f}", "-t", f"{t - s:.2f}", "-i", str(src), "-vn",
                              "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], capture_output=True).stdout
        x = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
        n = len(x) // 800
        rms = np.sqrt((x[: n * 800].reshape(n, 800) ** 2).mean(axis=1) + 1) if n else np.zeros(0)
        vals.append((off, rms))
        off += (t - s) / sp
    allr = np.concatenate([r for _, r in vals]) if vals else np.zeros(0)
    if len(allr) < 20:
        return []
    thr = max(float(np.median(allr)) * 2.5, float(np.percentile(allr, 90)))
    for o, r in vals:
        hot = r >= thr
        i = 0
        while i < len(hot):
            if not hot[i]:
                i += 1
                continue
            j = i
            while j < len(hot) and (hot[j] or hot[j:j + 4].any()):  # дырки < 0,4 с не рвут крик
                j += 1
            a, b = o + i * 0.1 / sp, o + j * 0.1 / sp
            if b - a >= 0.7:
                out.append((max(0.0, a - 0.25), b + 0.5 if b - a < 3.5 else a + 4.0))
            i = j
    return out


def _active_cam(src: Path, a: float, b: float, cams: list) -> tuple[list, float | None]:
    """Кто орёт: из нескольких вебок — та, где в этот момент больше движения, и x (1920) самого «живого» места
    в ней (орущий машет руками/дёргается сильнее того, кто сидит у камеры). → (окно вебки, x или None)."""
    import cv2

    try:
        fr = _frames(src, a, b, 6, 960, 540)
        g = [cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.int16) for f in fr]
        if len(g) < 2:
            return cams[0], None
        mv = np.mean([np.abs(g[i] - g[i - 1]) for i in range(1, len(g))], axis=0)
        cut = lambda c: mv[c[1] // 2:(c[1] + c[3]) // 2, c[0] // 2:(c[0] + c[2]) // 2]
        cam = max(cams, key=lambda c: float(cut(c).mean()))
        xs = [x for f in fr[::2] for x, w in _faces(f, 2.0) if cam[0] <= x <= cam[0] + cam[2] and w >= 30]
        if xs:  # середина между крайними лицами — в кадр попадают все, кто в вебке (и тот, кто орёт сзади)
            return cam, (float(np.percentile(xs, 10)) + float(np.percentile(xs, 90))) / 2
        col = np.convolve(cut(cam).sum(axis=0), np.ones(25) / 25, mode="same")
        return cam, cam[0] + float(np.argmax(col)) * 2
    except Exception:
        return cams[0], None


def loud_peak(src: Path, a: float, b: float) -> tuple[float, float]:
    """Самое громкое место (окно 0,5 с) в a..b. → (секунда, дБ)."""
    raw = subprocess.run([FF, "-v", "error", "-ss", f"{max(0.0, a):.2f}", "-t", f"{max(0.5, b - a):.2f}", "-i", str(src),
                          "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], capture_output=True).stdout
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    n = len(x) // 400
    if n < 2:
        return a, -99.0
    rms = np.sqrt((x[: n * 400].reshape(n, 400) ** 2).mean(axis=1) + 1)
    win = np.convolve(rms, np.ones(10) / 10, mode="same")  # 0,5 с
    i = int(np.argmax(win))
    return max(0.0, a) + i * 0.05, float(20 * np.log10(win[i] + 1))


SUB_COLORS = {  # ASS: &H00BBGGRR
    "pink": ("&H00C86BFF&", "🩷 Розовые"), "purple": ("&H00FF6CB4&", "💜 Фиолетовые"),
    "yellow": ("&H0000E6FF&", "💛 Жёлтые"), "blue": ("&H00FFD24F&", "🩵 Голубые"),
    "green": ("&H004FFF7C&", "💚 Зелёные"), "classic": ("", "🤍 Белые + жёлтые"),
}


def split_top(cfg: dict) -> int:
    """y стыка вебки и игры (там надпись-заголовок)."""
    y0, th, _ = split_geom(cfg)
    return y0 + th


def _geom(cfg: dict, cw: int | None = None) -> tuple[int, int]:
    fh = round(SRC_H * W / int(cw or cfg["edit"]["crop_w"]) / 2) * 2  # высота картинки после кропа (810 → 1440)
    if fh >= H - 80:  # крупно (9:16) — картинка на весь кадр, без полос
        return fh, max(0, (H - fh) // 2)
    top = max(0, (H - fh) // 2 + 40)                            # чуть ниже центра: сверху место под мем-подпись
    return fh, top


def render(src: Path, p: dict, caption: str, out: Path, cfg: dict, end_text: str = "",
           names: bool = False, frame: dict | None = None, shots: list[dict] | None = None,
           words: list | None = None, dark: list | None = None, react: list | None = None) -> Path:
    """История: хук (с мем-подписью) → вспышка + whoosh → история; на панчлайне зум + «бум» + тряска.
    end_text — надпись в последние 2 с («ПРОДОЛЖЕНИЕ — ЧАСТЬ 2»); names — плашки с именами (проба)."""
    sp = float(cfg["edit"]["speed"])
    segs = _segments(p)
    hd = (segs[0][1] - segs[0][0]) / sp
    total = sum(t - s for s, t in segs) / sp
    tm = timeline_map(p, sp)
    # зум + «бум» — только туда, где Gemini видит панчлайн; не знает — без зума (наугад зумило не туда)
    z0 = tm(p["zoom_src"]) if p.get("zoom_src") else None
    if z0 is not None and not (hd + 0.3 <= z0 <= total - 0.8):
        z0 = None
    split = (frame or {}).get("mode") == "split"
    if cfg["edit"].get("title_style"):  # заголовок-суть: белый, ключевые слова жёлтым (*так*); при «камера+экран» — на стыке
        cap = caption if "*" in caption else caption
        pos = "{\\an5\\pos(%d,%d)}" % (W // 2, split_top(cfg)) if split else ""
        events = [("Title", pos + cap, 0.0, max(hd, float(cfg["edit"].get("title_secs", 2.5))))]
    else:
        events = [("Hook", caption.replace("*", ""), 0.0, hd)]
    mark = cfg["edit"].get("_mark", cfg["edit"].get("watermark"))  # у каждого получателя свой знак
    if mark:  # водяной знак — весь ролик
        events.append(("Mark", str(mark), 0.0, total))
    if words and cfg["edit"].get("subtitles"):
        subs = subtitle_events(p, words, cfg)
        if split:  # в «камера+экран» субтитры чуть ниже стыка
            subs = [(s, "{\\an5\\pos(%d,%d)}" % (W // 2, split_top(cfg) + 150) + t, a, b) for s, t, a, b in subs]
        events += subs
    if names:
        seen = set()
        for name, at in p.get("names", []):
            t = tm(at)
            if t is None:  # Gemini часто промахивается на пару секунд — ближайшая точка истории, если ≤ 6 с
                near = min(((abs(at - x), x) for a, b in p["story"] for x in (a + 0.3, b - 2.0)), default=(99, 0))
                t = tm(near[1]) if near[0] <= 6 else None
            if t is not None and t <= hd + 0.3 and tm(at, False) is not None:
                t = hd + 0.3  # сразу после хука, если человек говорит в самом начале истории
            if t is not None and t > hd + 0.2 and name not in seen and t < total - 1.0:
                seen.add(name)
                events.append(("Name", name, t, min(total, t + 1.8)))
    if end_text:
        events.append(("End", end_text, max(hd, total - 2.0), total))
    rz = []  # реакции/угар — плавный зум, пока длится (Gemini: react)
    for x in react or []:
        try:
            ta, tb = tm(float(x["start"]), False), tm(float(x["end"]), False)
        except (KeyError, TypeError, ValueError):
            continue
        if ta is not None and tb is not None and 0.8 <= tb - ta <= 5.0:
            rz.append((ta, tb))
    if split:  # ор по звуку (Gemini не всегда отмечает) — тоже реакция; не на хуке с заголовком
        for a, b in loud_spans(src, segs, sp):
            if a >= hd and not any(a < y and b > x for x, y in rz):
                rz.append((a, min(b, total)))
        rz = sorted(rz, key=lambda r: r[0])[:4]
    spans = []  # мрачные моменты (злость, наезд, напряжение) на таймлайне ролика
    for x in dark or []:
        try:
            ta, tb = tm(float(x["start"]), False), tm(float(x["end"]), False)
        except (KeyError, TypeError, ValueError):
            continue
        if ta is not None and tb is not None and 1.0 <= tb - ta <= 8.0:
            spans.append((ta, tb))
    return _compose([(src, s, t) for s, t in segs], out, cfg, events, [hd], z0, frame, shots, spans[:2], rz[:4])


def _compose(segs: list[tuple[Path, float, float]], out: Path, cfg: dict, events: list, cuts: list[float],
             z0: float | None, frame: dict | None = None, shots: list[dict] | None = None,
             dark: list | None = None, react: list | None = None, flashes: bool = True) -> Path:
    """Общий монтаж из кусков (файл, с, по): кроп по лицам на размытом фоне, вспышка + whoosh на стыках cuts,
    на z0 — пуш-зум, тряска и «бум», надписи events, цвет, громкость."""
    e = cfg["edit"]
    sp = float(e["speed"])
    cw, fixed_x = frame_crop(frame, cfg)
    fh, top = _geom(cfg, cw)
    ins, fc = [], []
    follow = ((frame or {}).get("mode") or cfg["edit"].get("default_mode")) == "follow"
    if follow:  # одна плавная камера на весь отрезок; кто говорит когда — цель для слежения
        talk = sorted(shots or [], key=lambda s: s["start"])

        def target(t: float):
            sh = next((s for s in talk if s["start"] <= t < s["end"]), None)
            try:
                return float(sh["x"]) * SRC_W if sh else None
            except (TypeError, ValueError):
                return None
        pieces = _pieces(segs, None, frame)
    else:
        target = None
        pieces = _pieces(segs, shots, frame)  # камера может меняться внутри отрезка (говорящий, эмоция, действие)
    for src, s, t, _, _, _ in pieces:
        ins += ["-ss", f"{s:.3f}", "-t", f"{t - s:.3f}", "-i", str(src)]
    react_cam = list(react or []) if any((x[3] or {}).get("mode") == "split" for x in pieces) else []
    if react_cam is not None and any((x[3] or {}).get("mode") == "split" for x in pieces):
        react_cam += [tuple(x) for x in dark or []]  # злость/ор в игре — тоже вебка целиком (серым)
    if react_cam:
        react = []  # в «вебка + игра» реакция = переход на вебку целиком, а не зум
    off = 0.0
    for i, (src, s, t, fr, first, last) in enumerate(pieces):
        if i:
            off += (pieces[i - 1][2] - pieces[i - 1][1]) / sp
        d = (t - s) / sp
        if (fr or {}).get("mode") == "split":  # «камера + экран»: сверху окошко камеры стрима, снизу сам экран
            # где вебка и игра — ищем на самом стриме (раскладки разные; 05.12 вебка была справа снизу, а резали слева сверху)
            lay = layout(src, min(x[1] for x in pieces if x[0] == src), max(x[2] for x in pieces if x[0] == src))
            box = (lay or {}).get("cam") or cfg["edit"].get("cam_box", [0, 0, 625, 351])
            bx, by, bw, bh = box
            y0, th, gh = split_geom(cfg)
            ccw = int(round(min(bw, bh * W / th) / 2) * 2)  # кусок вебки с пропорцией половинки — люди крупно
            cch = int(round(ccw * th / W / 2) * 2)
            ccx = _cam_x(src, s, t, cfg, ccw, box)
            ccy = int(by + max(0, (bh - cch) / 2))
            gcw, gch, gx, gy = game_crop(lay, cfg, W / gh)
            # момент ора/угара → кадр целиком на вебку (на ту, где больше движения — кто орёт)
            rs = [(max(0.0, a - off), min(d, b - off)) for a, b in react_cam if a < off + d and b > off]
            rs = [(a, b) for a, b in rs if b - a >= 0.6]
            fc.append(f"[{i}:v]setpts=(PTS-STARTPTS)/{sp},fps=30,split={2 + len(rs)}[c{i}][s{i}]"
                      + "".join(f"[r{i}_{k}]" for k in range(len(rs))))
            fc.append(f"[c{i}]crop={ccw}:{cch}:{ccx}:{ccy},scale={W}:{th}:flags=lanczos[ct{i}]")
            fc.append(f"[s{i}]crop={gcw}:{gch}:{gx}:{gy},scale={W}:{gh}:flags=lanczos[sb{i}]")
            fc.append(f"[ct{i}][sb{i}]vstack,setsar=1[q{i}_0]")
            for k, (ra, rb) in enumerate(rs):
                rb_, hot = _active_cam(src, s + ra * sp, s + rb * sp, (lay or {}).get("cams") or [box])
                fw = int(round(min(rb_[2], rb_[3]) / 2) * 2)  # квадрат — крупно и все люди вебки; сверху/снизу размытый фон
                fh2 = fw
                fx = int(min(max(rb_[0], hot - fw / 2), rb_[0] + rb_[2] - fw)) if hot is not None                     else _cam_x(src, s + ra * sp, s + rb * sp, cfg, fw, rb_)
                fy = int(rb_[1] + max(0, (rb_[3] - fh2) / 2))
                ph = W
                fc.append(f"[r{i}_{k}]crop={fw}:{min(fh2, rb_[3])}:{fx}:{fy},split=2[rf{i}_{k}][rg{i}_{k}]")
                fc.append(f"[rg{i}_{k}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=28:6,"
                          f"eq=brightness=-0.18[rbg{i}_{k}]")
                fc.append(f"[rf{i}_{k}]scale={W}:{ph}:flags=lanczos,unsharp=5:5:0.6[rfg{i}_{k}]")
                fc.append(f"[rbg{i}_{k}][rfg{i}_{k}]overlay=0:{(H - ph) // 2}[rc{i}_{k}]")
                fc.append(f"[q{i}_{k}][rc{i}_{k}]overlay=0:0:enable='between(t,{ra:.3f},{rb:.3f})'[q{i}_{k + 1}]")
            fc.append(f"[q{i}_{len(rs)}]null[v{i}]")
        else:
            pcw, px = frame_crop(fr, cfg)
            pfh, ptop = _geom(cfg, pcw)
            if (fr or {}).get("mode") == "close" and px is not None:
                # 10.12: «крупно» больше не стоит на месте — ведёт лицо человека у x (иначе он отходил, и пол-лица
                # уезжало за край кадра); лицо всегда целиком в кадре (_follow)
                cx0 = px + pcw / 2
                px, x = None, _x_expr(track_x(src, s, t, pcw, lambda _t, c=cx0: c), sp)
            else:
                x = f"{px:.0f}" if px is not None else _x_expr(track_x(src, s, t, pcw, target), sp)
            fc.append(f"[{i}:v]setpts=(PTS-STARTPTS)/{sp},fps=30,crop={pcw}:{SRC_H}:x='{x}':y=0,split=2[a{i}][b{i}]")
            fc.append(f"[a{i}]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=28:6,"
                      f"eq=brightness=-0.18[bg{i}]")
            fc.append(f"[b{i}]scale={W}:{pfh}:flags=lanczos[fg{i}]")
            fc.append(f"[bg{i}][fg{i}]overlay=0:{ptop},setsar=1[v{i}]")
        fades = (f",afade=t=in:d=0.03" if first else "") + \
                (f",afade=t=out:st={max(d - 0.04, 0):.3f}:d=0.04" if last else "")
        fc.append(f"[{i}:a]atempo={sp},asetpts=PTS-STARTPTS,aformat=sample_rates=44100:channel_layouts=stereo"
                  f"{fades}[au{i}]")
    n = len(pieces)
    fc.append("".join(f"[v{i}][au{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vc][ac]")
    flash = "+".join(f"max(0,1-abs(t-{c:.3f})/0.12)" for c in cuts if flashes) or "0"
    dk = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in dark or []) or "0"
    # мрачный момент: цвет уходит в серый, темнее и контрастнее, сильнее виньетка и зерно (как в эдитах «злой Вамос»)
    fc.append(f"[vc]eq=brightness='min(1,({flash})*1.1)-0.07*({dk})':eval=frame,"
              f"hue=s='1-0.97*({dk})',"
              f"eq=contrast=1.07:saturation=1.15:gamma=0.97,unsharp=5:5:0.55,"
              f"vignette=angle='PI/6+0.5*({dk})':eval=frame,eq=contrast='1+0.25*({dk})':eval=frame,"
              f"noise=alls=3:allf=t[vg]" if dark else
              f"[vc]eq=brightness='min(1,({flash})*1.1)':eval=frame,"
              f"eq=contrast=1.07:saturation=1.15:gamma=0.97,unsharp=5:5:0.55,vignette=PI/6,noise=alls=3:allf=t[vg]")
    fy = top + fh / 2  # зумим в центр картинки с людьми
    rr = "+".join(f"min(clip((t-{a:.2f})/0.4,0,1),clip(({b:.2f}-t)/0.4,0,1))" for a, b in react or []) or "0"
    split_any = any((x[3] or {}).get("mode") == "split" for x in pieces)
    # мрачный момент: медленный наезд на лицо всё время, пока длится (как в эдитах «злой Вамос»), отъезд — быстро
    dz = "+".join(f"clip((t-{a:.2f})/{max(b - a, 0.5):.2f},0,1)*clip(({b:.2f}-t)/0.25,0,1)" for a, b in dark or []) \
        if dark and not split_any else ""
    if dz:
        rr = f"({rr})+{float(e.get('dark_zoom', 0.3)) / float(e.get('react_zoom', 0.18)):.3f}*({dz})"
    # 07.12: хук — плавный наезд с первой секунды (движение держит взгляд), на склейке в историю — обратно
    hz = float(e.get("hook_zoom", 0) or 0)
    hk = f"+{hz}*clip(t/{cuts[0]:.2f},0,1)*lt(t,{cuts[0]:.2f})" if hz and flashes and cuts and cuts[0] > 0.5         and not split_any else ""
    if z0 is not None or react or dz or hk:
        pul = f"min(clip((t-{z0:.2f})/0.22,0,1),clip(({z0 + 1.6:.2f}-t)/0.35,0,1))" if z0 is not None else "0"
        # удар зума на панчлайне + плавное приближение на реакцию (кончилась реакция — камера отъезжает)
        Z = f"(1+{float(e['zoom'])}*{pul}+{float(e.get('react_zoom', 0.18))}*min({3 if dz else 1},{rr}){hk})"
        z0 = z0 if z0 is not None else -10.0
        # тряска 0,35 с сразу после удара зума (кадр уже увеличен — есть запас по краям)
        sh = f"between(t,{z0 + 0.12:.2f},{z0 + 0.47:.2f})*{int(e.get('shake', 14))}"
        cx = f"clip((iw-{W})/2+{sh}*sin(t*97),0,iw-{W})"
        cy = f"clip({fy:.0f}*{Z}-{fy:.0f}+{sh}*cos(t*83),0,ih-{H})"
    else:
        Z, cx, cy = "1", f"(iw-{W})/2", "0"
    ass = out.with_suffix(".ass")
    _ass(ass, events, cfg, low=H - top - fh)
    fc.append(f"[vg]scale=w='trunc({W}*{Z}/2)*2':h='trunc({H}*{Z}/2)*2':eval=frame,"
              f"crop={W}:{H}:x='{cx}':y='{cy}',"
              f"ass='{_esc(ass)}':fontsdir='{_esc(ROOT / 'assets' / 'fonts')}',format=yuv420p[vf]")
    fx = []
    for k, c in enumerate(cuts[:1]):  # whoosh — только в начале (хук → история), решение автора 04.12
        ms = int(max(c - 0.3, 0) * 1000)
        fc.append(f"anoisesrc=d=0.6:c=pink:a=0.45,highpass=f=400,afade=t=in:d=0.3,afade=t=out:st=0.3:d=0.3,"
                  f"adelay={ms}|{ms},aformat=sample_rates=44100:channel_layouts=stereo[wh{k}]")
        fx.append(f"[wh{k}]")
    for k, (a, b) in enumerate(dark if e.get("dark_sound") else []):  # тревожный гул (выключен: автору не нужен)
        d, ms = b - a + 0.6, int(a * 1000)
        fc.append(f"aevalsrc='(0.22*sin(2*PI*55*t)+0.16*sin(2*PI*58.3*t)+0.10*sin(2*PI*82.4*t)"
                  f"+0.6*sin(2*PI*(40+70*exp(-t*9))*t)*exp(-t*4))*(0.65+0.35*sin(2*PI*1.6*t))"
                  f"*min(1,t/0.25)*min(1,({d:.2f}-t)/0.5)':d={d:.2f}:s=44100,"
                  f"aformat=sample_rates=44100:channel_layouts=stereo,adelay={ms}|{ms}[dk{k}]")
        fx.append(f"[dk{k}]")
    if z0 is not None and e.get("boom", True) and PUNCH != "none":  # «бум» на панчлайне (звук выбирает автор)
        from . import sfx
        ms = int(max(z0, 0) * 1000)
        fc.append(f"{sfx.sound_src(PUNCH)},"
                  f"aformat=sample_rates=44100:channel_layouts=stereo,adelay={ms}|{ms}[bm]")
        fx.append("[bm]")
    fc.append(f"[ac]{''.join(fx)}amix=inputs={1 + len(fx)}:duration=first:normalize=0,"
              f"loudnorm=I={e['loudness']}:TP=-1.5[ao]")
    _run(ins + ["-filter_complex", ";".join(fc), "-map", "[vf]", "-map", "[ao]", "-c:v", "libx264", "-preset",
                "medium", "-crf", str(e["crf"]), "-r", "30", "-c:a", "aac", "-b:a", "160k", "-ar", "44100",
                "-movflags", "+faststart", "-map_metadata", "-1", str(out)], "монтаж")
    ass.unlink(missing_ok=True)
    return out


def stylize(main: Path, style: str, tp: float | None, cfg: dict) -> dict | None:
    """Каждый ролик — по-своему (решение автора 05.12: «не шаблонно»). На панчлайне tp (секунда готового ролика):
    freeze — чистый стоп-кадр 0,8 с (13.12: без серого и наезда; сам бот его не ставит); replay — тот же момент ещё раз медленнее
    и крупнее («ещё раз, но медленно»). → {cut, add, r0, sl}: в секунду cut вставлено add секунд (для replay —
    кусок r0..cut, замедленный в sl раз) — чтобы сдвинуть пики мата; None — без стиля."""
    if style not in ("freeze", "replay") or tp is None:
        return None
    total = duration(main)
    if not 2.5 <= tp <= total - 0.6:
        return None
    out = main.with_name(main.stem + "_st.mp4")
    if style == "freeze":
        fd, cut = 0.8, tp
        fc = (f"[0:v]trim=0:{cut:.3f},setpts=PTS-STARTPTS[a];"
              f"[0:v]trim=start={cut:.3f},setpts=PTS-STARTPTS,split=2[f0][b];"
              f"[f0]trim=end_frame=1,loop=loop={int(fd * 30)}:size=1:start=0,setpts=N/30/TB,"
              f"format=yuv420p[fz];"  # 13.12: без серого и без наезда (решение автора)
              f"[a][fz][b]concat=n=3:v=1:a=0[v];"
              f"[0:a]atrim=0:{cut:.3f},asetpts=PTS-STARTPTS[aa];"
              f"anullsrc=r=44100:cl=stereo,atrim=0:{fd},aformat=sample_rates=44100:channel_layouts=stereo[sil];"
              f"[0:a]atrim=start={cut:.3f},asetpts=PTS-STARTPTS[ab];"
              f"[aa][sil][ab]concat=n=3:v=0:a=1[ao]")
        add, r0, sl = fd, tp, 1.0
    else:
        r0, r1 = max(0.0, tp - 1.4), min(total, tp + 1.6)
        sl = 0.7
        cut = r1
        fc = (f"[0:v]trim=0:{cut:.3f},setpts=PTS-STARTPTS[a];"
              f"[0:v]trim={r0:.3f}:{r1:.3f},setpts=(PTS-STARTPTS)/{sl},"
              f"scale={int(W * 1.3) // 2 * 2}:{int(H * 1.3) // 2 * 2},crop={W}:{H},"
              f"eq=brightness='0.8*max(0,1-t/0.1)':eval=frame,fps=30,format=yuv420p[r];"
              f"[0:v]trim=start={cut:.3f},setpts=PTS-STARTPTS[b];"
              f"[a][r][b]concat=n=3:v=1:a=0[v];"
              f"[0:a]atrim=0:{cut:.3f},asetpts=PTS-STARTPTS[aa];"
              f"[0:a]atrim={r0:.3f}:{r1:.3f},asetpts=PTS-STARTPTS,atempo={sl}[ar];"
              f"[0:a]atrim=start={cut:.3f},asetpts=PTS-STARTPTS[ab];"
              f"[aa][ar][ab]concat=n=3:v=0:a=1[ao]")
        add = (r1 - r0) / sl
    try:
        _run(["-i", str(main), "-filter_complex", fc, "-map", "[v]", "-map", "[ao]", "-c:v", "libx264",
              "-preset", "medium", "-crf", str(cfg["edit"]["crf"]), "-r", "30", "-c:a", "aac", "-b:a", "160k",
              "-ar", "44100", "-movflags", "+faststart", str(out)], "стиль")
    except Exception as ex:
        log(f"   стиль {style} не вышел: {ex}")
        return None
    main.unlink(missing_ok=True)
    out.rename(main)
    return {"cut": cut, "add": add, "r0": r0, "sl": sl, "style": style}


def shift_beeps(beeps: list, st: dict | None) -> list:
    """Пики мата после вставки стиля: всё после cut — позже на add; в повторе (replay) — пики ещё раз, медленнее."""
    if not st:
        return beeps
    out = []
    for b in beeps:
        a, e = float(b[0]), float(b[1])
        if a >= st["cut"]:
            out.append((a + st["add"], e + st["add"]) + tuple(b[2:]))
        else:
            out.append(tuple(b))
        if st["style"] == "replay" and a >= st["r0"] and a < st["cut"]:
            k = st["cut"]
            out.append((k + (a - st["r0"]) / st["sl"], k + (min(e, st["cut"]) - st["r0"]) / st["sl"]) + tuple(b[2:]))
    return sorted(out, key=lambda x: x[0])


def curse_words(d: dict) -> list[tuple[str, float, float]]:
    """Мат, который Gemini услышала сама (Whisper пропускает многое), → «слова» со звёздочкой — их тоже пикаем."""
    out = []
    for x in d.get("curses") or []:
        try:
            a, b = float(x["start"]), float(x["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= a < b and b - a <= 2.5:
            out.append(("*", round(a - 0.1, 2), round(b + 0.1, 2)))
    return out


def bleeps(p: dict, words: list, cfg: dict) -> list[tuple[float, float, str]]:
    """Где пикать мат в готовом видео (до баннера): [(начало, конец, слово)]."""
    return bleeps_parts([(a, b, words) for a, b in _segments(p)], cfg)


def bleeps_parts(parts: list[tuple[float, float, list]], cfg: dict) -> list[tuple[float, float, str]]:
    """parts: куски видео по порядку (с, по, слова этого куска со временем его файла) → где пикать."""
    rx = re.compile(cfg["profanity"])
    anywhere = re.compile(cfg["profanity_any"]) if cfg.get("profanity_any") else None  # «нихуя», «заебал»
    sp, pad = float(cfg["edit"]["speed"]), float(cfg["edit"]["bleep_pad"])
    out, off = [], 0.0
    for a, b, words in parts:
        for w, ws, we in words:  # слово может попасть и в хук, и в историю — пикаем везде
            clean = re.sub(r"[^\w*]", "", w.lower())
            if clean and (rx.match(clean) or (anywhere and anywhere.search(clean)) or "*" in clean)                     and a - 0.05 <= ws and we <= b + 0.05:
                s = off + (ws - a) / sp - pad
                out.append((max(0.0, s), s + max((we - ws) / sp, 0.45) + 2 * pad, w))
        off += (b - a) / sp
    return out


def compilation(beats: list[tuple[Path, float, float]], title: str, out: Path, cfg: dict,
                whats: list[str] | None = None) -> Path:
    """Подборка «ТОП-5» / «… core:»: короткие моменты подряд, мем-заголовок сверху всё время, номера внизу
    (5 → 1, самый сильный последним), whoosh на стыках (без вспышки), «бум» на последнем."""
    sp = float(cfg["edit"]["speed"])
    # тизер: первые ~1,5 с — самый громкий кусок момента #1 (как в топах на 1,8 млн: финал показан сразу)
    src1, s1, e1 = beats[-1]
    tpk, _ = loud_peak(src1, s1, e1)
    ta = min(max(s1, tpk - 0.5), max(s1, e1 - 1.6))
    teaser = (src1, ta, min(e1, ta + 1.6))
    beats = [teaser] + list(beats)
    lens = [(t - s) / sp for _, s, t in beats]
    starts = [sum(lens[:i]) for i in range(len(lens))]
    total = sum(lens)
    events = [("Hook", title, 0.0, total)]
    for i, st in enumerate(starts[1:], 1):
        events.append(("Num", f"#{len(beats) - i}", st, st + lens[i]))
        if whats and whats[i - 1]:  # что происходит — чтобы суть была понятна и без стрима
            events.append(("What", whats[i - 1], st, st + lens[i]))
    # без белой вспышки на стыках (решение пользователя 05.12): только whoosh
    return _compose(beats, out, cfg, events, starts[1:], starts[-1] + min(0.8, lens[-1] / 3), flashes=False)


# ---------- 3. баннер посередине ----------
def versions(main: Path, beeps: list, cfg: dict, base: str, with_banner: bool = True,
             fx: list | None = None) -> dict[str, Path]:
    """Готовые версии ролика: с баннером — TikTok / YouTube (запикано) (+ Instagram, если задан banners.instagram);
    без баннера — чистая для TikTok + YouTube (запикано).
    fx — эффекты по просьбе автора [{at: секунда main, effect}] + edit.start_fx (во все ролики) — до баннера."""
    from concurrent.futures import ThreadPoolExecutor

    from . import sfx
    ev = list(fx or [])
    if str(cfg["edit"].get("start_fx") or "none") in sfx.EFFECTS:
        ev.append({"at": 0.05, "effect": str(cfg["edit"]["start_fx"])})
    if ev:
        try:
            main = sfx.add_fx(main, ev, main.with_name(main.stem + "_fx.mp4"))
        except Exception as ex:
            log(f"   эффекты не вышли: {ex}")
    b, out = cfg["banners"], ROOT / "out"
    if with_banner:
        keyed_banner(ROOT / b["youtube"])  # один раз, до параллельных кодирований
        jobs = {"tiktok": (banner, main, ROOT / b["tiktok"], out / f"{base}_tiktok.mp4", cfg)}
        if b.get("instagram"):  # 09.12: Instagram не ведём (instagram: "") — версии нет
            jobs["instagram"] = (banner, main, ROOT / b["instagram"], out / f"{base}_instagram.mp4", cfg)
        jobs["youtube"] = (banner, main, ROOT / b["youtube"], out / f"{base}_youtube.mp4", cfg, beeps)
    else:
        jobs = {"tiktok": (plain, main, out / f"{base}_clean.mp4", cfg),
                "youtube": (plain, main, out / f"{base}_clean_youtube.mp4", cfg, beeps)}
    # пики во времени ГОТОВОГО YouTube-ролика (с баннером посередине) — для правки пика кнопкой «🔇 Пик»
    global LAST_YT
    if with_banner:
        d, bd = duration(main), duration(ROOT / b["youtube"])
        mid = round(min((d + bd) / 2, d - 1.0), 3)
        LAST_YT = [[round(x if x < mid else x + bd, 3), round(y if x < mid else y + bd, 3), str(w)]
                   for x, y, w in beeps]
    else:
        LAST_YT = [[round(x, 3), round(y, 3), str(w)] for x, y, w in beeps]
    with ThreadPoolExecutor(max_workers=3) as ex:  # три кодирования одновременно — втрое быстрее
        fut = {k: ex.submit(j[0], *j[1:]) for k, j in jobs.items()}
        res = {k: f.result() for k, f in fut.items()}
    if main.stem.endswith("_fx"):
        main.unlink(missing_ok=True)
    return res


LAST_YT: list | None = None  # пики последнего versions() во времени готового YouTube-ролика
# 09.12: звук пика и «бум» на панчлайне выбирает автор («предложи звуки запикивания» → кнопка) — wish.apply_overrides
BLEEP, PUNCH = "classic", "boom"


def _bleep(d: float) -> str:
    from . import sfx
    return sfx.bleep_src(BLEEP, d)


def rebleep(src: Path, beeps: list, out: Path) -> Path:
    """Готовое видео без пика (версия TikTok — та же лента, что у YouTube) → то же видео с пиками beeps
    [(с, по, слово)] в его собственном времени. Картинка копируется как есть — секунды, а не минуты."""
    d = duration(src)
    af = "aformat=sample_rates=44100:channel_layouts=stereo"
    fc = f"[0:a]{af}[aout]"
    if beeps:
        en = "+".join(f"between(t,{float(x):.3f},{float(y):.3f})" for x, y, *_ in beeps)
        fc = (f"[0:a]{af},volume='if({en},0,1)':eval=frame[am0];{_bleep(d + 1)},{af},"
              f"volume='if({en},1,0)':eval=frame[sn];[am0][sn]amix=inputs=2:duration=first:normalize=0[aout]")
    _run(["-i", str(src), "-filter_complex", fc, "-map", "0:v", "-map", "[aout]", "-c:v", "copy",
          "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-map_metadata", "-1", str(out)], "пик")
    return out


def raw_clip(src: Path, a: float, b: float, out: Path, cfg: dict) -> Path:
    """Исходник без монтажа: кусок стрима как есть (горизонтально 16:9), ужатый, чтобы влез в альбом Telegram."""
    d = max(1.0, b - a)
    vk = max(1500, int(float(cfg["edit"].get("raw_mb", 16)) * 8 * 1024 / d - 170))
    _run(["-ss", f"{max(0.0, a):.3f}", "-t", f"{d:.3f}", "-i", str(src), "-vf", "scale=1920:-2,fps=30",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-maxrate", f"{vk}k", "-bufsize", f"{vk}k",
          "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-map_metadata", "-1",
          str(out)], "исходник")
    log(f"   {out.name}: исходник {duration(out):.1f} с")
    return out


def plain(main: Path, out: Path, cfg: dict, beeps: list | None = None) -> Path:
    """Без баннера: то же видео (для YouTube — с пиком мата), ужатое под лимит Telegram."""
    d = duration(main)
    vk = max(1200, int(float(cfg["edit"].get("max_mb", 14)) * 8 * 1024 / d - 170))
    af = "aformat=sample_rates=44100:channel_layouts=stereo"
    fc = f"[0:a]{af}[aout]"
    if beeps:
        en = "+".join(f"between(t,{x:.3f},{y:.3f})" for x, y, _ in beeps)
        fc = (f"[0:a]{af},volume='if({en},0,1)':eval=frame[am0];{_bleep(d + 1)},{af},"
              f"volume='if({en},1,0)':eval=frame[sn];[am0][sn]amix=inputs=2:duration=first:normalize=0[aout]")
    _run(["-i", str(main), "-filter_complex", fc, "-map", "0:v", "-map", "[aout]", "-c:v", "libx264", "-preset",
          "fast", "-crf", str(cfg["edit"]["crf"]), "-maxrate", f"{vk}k", "-bufsize", f"{vk}k", "-r", "30",
          "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-map_metadata", "-1",
          str(out)], "без баннера")
    log(f"   {out.name}: без баннера, {duration(out):.1f} с")
    return out


def keyed_banner(src: Path) -> Path:
    """Баннер на зелёном фоне → тот же баннер с прозрачным фоном, а сам — непрозрачный на 100% (13.12).
    Раньше chromakey делал полупрозрачным и белое/серое/чёрное ВНУТРИ баннера (по цветности они недалеко от зелёного).
    Теперь прозрачным становится только зелёное, СОЕДИНЁННОЕ с краем кадра; зелёные детали внутри (лампа кейса,
    нож) остаются. Результат — .mov с альфой, один раз на файл баннера."""
    import cv2
    from .idea import probe

    out = ROOT / "work" / f"key_{src.stem}_{src.stat().st_size}.mov"
    if out.exists() and out.stat().st_size > 10_000:
        return out
    out.parent.mkdir(exist_ok=True)
    w, h, _ = probe(src)
    tmp = out.with_name(out.stem + f"_{threading.get_ident()}.mov")
    rd = subprocess.Popen([FF, "-v", "error", "-i", str(src), "-vf", "fps=30", "-pix_fmt", "bgr24", "-f", "rawvideo", "-"],
                          stdout=subprocess.PIPE)
    wr = subprocess.Popen([FF, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{w}x{h}", "-r", "30",
                           "-i", "-", "-i", str(src), "-map", "0:v", "-map", "1:a?", "-c:v", "png", "-c:a", "pcm_s16le",
                           str(tmp)], stdin=subprocess.PIPE)
    ker = np.ones((3, 3), np.uint8)
    while True:
        raw = rd.stdout.read(w * h * 3)
        if len(raw) < w * h * 3:
            break
        f = np.frombuffer(raw, np.uint8).reshape(h, w, 3).copy()
        b, g, r = (f[..., i].astype(np.int16) for i in range(3))
        rest = np.maximum(b, r)
        green = ((g - rest) > 70).astype(np.uint8)
        n, lab = cv2.connectedComponents(green, connectivity=4)
        edge = np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))
        bg = (np.isin(lab, edge[edge > 0])).astype(np.uint8)
        bg = cv2.dilate(bg, ker, iterations=1)  # 1 px каймы — смесь с зелёным
        near = cv2.dilate(bg, ker, iterations=3).astype(bool)  # у самого края убираем зелёный отлив
        f[..., 1] = np.where(near, np.minimum(g, rest), g).astype(np.uint8)
        alpha = cv2.GaussianBlur((1 - bg) * 255, (3, 3), 0)  # гладкий край в 1 px, внутри — ровно 255
        wr.stdin.write(np.dstack([f, alpha]).tobytes())
    wr.stdin.close()
    if wr.wait() or rd.wait():
        raise RuntimeError("не вырезал фон баннера")
    tmp.replace(out)
    return out


def banner(main: Path, banner_file: Path, out: Path, cfg: dict, beeps: list | None = None) -> Path:
    b = cfg["banners"]
    d = duration(main)
    bd = duration(banner_file)
    # баннер начинается ровно на половине ИТОГОВОЙ длины ролика (видео + баннер): ролик 20 с → баннер с 10-й секунды
    mid = round(min((d + bd) / 2, d - 1.0), 3)
    bw = int(W * float(b["scale"])) // 2 * 2
    # потолок битрейта: 3 версии должны влезть в ОДИН альбом Telegram (≤ 45 МБ на запрос) → ~14 МБ на файл
    mb = float(cfg["edit"].get("max_mb", 14))
    vk = max(1200, int(mb * 8 * 1024 / (d + bd) - 170))
    ain = "[0:a]aformat=sample_rates=44100:channel_layouts=stereo"
    if beeps:
        en = "+".join(f"between(t,{x:.3f},{y:.3f})" for x, y, _ in beeps)
        ain += f",volume='if({en},0,1)':eval=frame[am0];" \
               f"{_bleep(d + 1)},aformat=sample_rates=44100:channel_layouts=stereo," \
               f"volume='if({en},1,0)':eval=frame[sn];[am0][sn]amix=inputs=2:duration=first:normalize=0"
    fc = (f"[0:v]split=2[v1][v2];"
          f"[v1]trim=0:{mid},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={bd:.3f}[va];"
          f"[v2]trim=start={mid},setpts=PTS-STARTPTS[vb];"
          f"[1:v]scale={bw}:-2,format=rgba,setpts=PTS-STARTPTS+{mid}/TB[bn];"
          f"[va][bn]overlay=(W-w)/2:(H-h)/2:enable='between(t,{mid},{mid + bd:.3f})':eof_action=pass[vab];"
          f"[vab][vb]concat=n=2:v=1:a=0,format=yuv420p[vout];"
          f"{ain},asplit=2[x1][x2];"
          f"[x1]atrim=0:{mid},asetpts=PTS-STARTPTS[aa];"
          f"[1:a]aformat=sample_rates=44100:channel_layouts=stereo,asetpts=PTS-STARTPTS[ba];"
          f"[x2]atrim=start={mid},asetpts=PTS-STARTPTS[ab];"
          f"[aa][ba][ab]concat=n=3:v=0:a=1[aout]")
    _run(["-i", str(main), "-i", str(keyed_banner(banner_file)), "-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
          "-c:v", "libx264", "-preset", "fast", "-crf", str(cfg["edit"]["crf"]), "-maxrate", f"{vk}k",
          "-bufsize", f"{vk}k", "-r", "30", "-c:a", "aac",
          "-b:a", "160k", "-movflags", "+faststart", "-map_metadata", "-1", str(out)], "баннер")
    log(f"   {out.name}: видео {d:.1f} с + баннер {bd:.1f} с с {mid:.1f} по {mid + bd:.1f} с → итог {duration(out):.1f} с")
    return out


def proxy(src: Path, out: Path) -> Path:
    """Лёгкая копия куска для Gemini (360p, ~3 МБ на минуту)."""
    _run(["-i", str(src), "-vf", "scale=-2:360,fps=15", "-c:v", "libx264", "-preset", "veryfast", "-crf", "32",
          "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(out)], "превью для Gemini")
    return out
