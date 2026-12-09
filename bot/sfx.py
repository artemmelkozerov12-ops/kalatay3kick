"""Звуки и эффекты (09.12.2026) — всё СИНТЕЗ ffmpeg (aevalsrc), без чужих файлов и музыки.

- BLEEPS — звук пика мата в YouTube-версии (непрерывная волна, включается на время слова);
- SOUNDS — разовые звуки: взрыв, «вайн-бум», гудок, дзынь, грустный тромбон, скретч, «ба-дум-тсс», …;
- VISUALS — видео-эффекты: вспышка, оранжевая вспышка, тряска, наезд;
- EFFECTS — что автор может попросить словами («на 5-й секунде взрыв»): звук + картинка;
- add_fx() — наложить эффекты на готовый ролик; sample() — образец звука для «предложи мне».
"""
from __future__ import annotations

from pathlib import Path

from .util import log

# пик мата: (название для автора, выражение волны от t)
BLEEPS = {
    "classic": ("📟 Классический пик (1000 Гц)", "sin(2*PI*1000*t)"),
    "low": ("🔈 Низкий пик", "sin(2*PI*520*t)"),
    "double": ("📳 Двойной пик-пик", "sin(2*PI*1100*t)*lt(mod(t,0.16),0.09)"),
    "duck": ("🦆 Кря", "(2*mod(t*380,1)-1)*0.7*(0.55+0.45*sin(2*PI*11*t))"),
    "honk": ("🤡 Клоунский гудок", "0.45*(sgn(sin(2*PI*349*t))+sgn(sin(2*PI*440*t)))"),
    "retro": ("👾 8-бит", "0.6*sgn(sin(2*PI*880*t))*lt(mod(t,0.1),0.07)"),
    "ufo": ("🛸 НЛО", "sin(2*PI*1400*t+30*sin(2*PI*7*t))"),
    "dolphin": ("🐬 Дельфин", "0.8*sin(2*PI*2600*t+25*sin(2*PI*16*t))"),
    "whistle": ("😗 Свисток", "sin(2*PI*2300*t+4*sin(2*PI*6*t))"),
    "mute": ("🤐 Тишина (просто глушить)", "0"),
}

# разовые звуки: (название, выражение, длина с, доп. фильтр после aevalsrc)
SOUNDS = {
    "boom": ("💥 Бум (как сейчас на панчлайне)", "0.9*sin(2*PI*(48+90*exp(-t*14))*t)*exp(-t*3.5)", 1.3, ""),
    "explosion": ("🧨 Взрыв", "0.9*(random(0)*2-1)*exp(-t*2.4)+0.9*sin(2*PI*(38+70*exp(-t*7))*t)*exp(-t*1.8)", 2.2,
                  "lowpass=f=1100,"),
    "vine": ("🗿 Вайн-бум", "0.95*sin(2*PI*(52+160*exp(-t*22))*t)*exp(-t*1.7)", 1.8, "aecho=0.8:0.5:70:0.35,"),
    "airhorn": ("📯 Гудок-сирена", "0.22*(sgn(sin(2*PI*466*t))+sgn(sin(2*PI*587*t))+sgn(sin(2*PI*698*t)))"
                                  "*(lt(t,0.22)+between(t,0.3,1.2))*min(1,t*40)", 1.25, "lowpass=f=3500,"),
    "ding": ("🔔 Дзынь", "0.6*sin(2*PI*1568*t)*exp(-t*3)+0.3*sin(2*PI*3136*t)*exp(-t*5)", 1.6, ""),
    "fail": ("🎺 Грустный тромбон", "0.35*(2*mod(t*if(lt(t,0.45),392,if(lt(t,0.9),370,if(lt(t,1.35),349,"
                                   "330+8*sin(2*PI*6*t)))),1)-1)*min(1,(2.4-t)*2)", 2.4, "lowpass=f=1800,"),
    "scratch": ("💿 Скретч пластинки", "(random(0)*2-1)*0.7*abs(sin(2*PI*4.5*t))", 0.6,
                "bandpass=f=1600:width_type=h:w=1400,"),
    "drum": ("🥁 Ба-дум-тсс", "0.8*sin(2*PI*140*t)*exp(-t*18)*lt(t,0.25)+0.8*sin(2*PI*105*(t-0.25))*exp(-(t-0.25)*16)"
                             "*between(t,0.25,0.6)+0.45*(random(0)*2-1)*exp(-(t-0.6)*4)*gte(t,0.6)", 1.6, ""),
    "whoosh": ("💨 Вжух", "(random(0)*2-1)*0.5*sin(PI*t/0.6)", 0.6, "highpass=f=500,"),
    "glitch": ("📺 Помехи", "(random(0)*2-1)*0.55*lt(mod(t,0.12),0.06)", 0.7, "highpass=f=900,"),
    "fart": ("🍑 Пук", "(2*mod(t*(68+18*sin(2*PI*7*t)),1)-1)*0.8*min(1,t*25)*min(1,(0.9-t)*4)", 0.9,
             "lowpass=f=700,"),
    "boing": ("🪀 Боинг", "0.7*sin(2*PI*(220+180*sin(2*PI*14*t)*exp(-t*3))*t)*exp(-t*2.5)", 1.0, ""),
    "none": ("🔇 Без звука", "0", 0.1, ""),
}

VISUALS = {"flash": "⚪ Белая вспышка", "orange": "🟠 Оранжевая вспышка", "red": "🔴 Красная вспышка",
           "shake": "📳 Тряска", "zoom": "🔍 Резкий наезд"}

# что можно попросить словами: эффект → (звук, [картинка])
EFFECTS = {
    "explosion": ("explosion", ["orange", "shake", "zoom"]), "boom": ("boom", ["zoom", "shake"]),
    "vine": ("vine", ["zoom"]), "airhorn": ("airhorn", ["shake"]), "ding": ("ding", []),
    "fail": ("fail", []), "scratch": ("scratch", []), "drum": ("drum", []), "whoosh": ("whoosh", []),
    "glitch": ("glitch", ["shake"]), "fart": ("fart", ["shake"]), "boing": ("boing", ["zoom"]), "flash": ("none", ["flash"]), "red": ("none", ["red"]),
    "shake": ("none", ["shake"]), "zoom": ("none", ["zoom"]),
}


def bleep_src(name: str | None, d: float, vol: float = 0.25) -> str:
    """Источник звука пика для filter_complex (длина d с), моно 44,1 кГц."""
    expr = BLEEPS.get(str(name or "classic"), BLEEPS["classic"])[1]
    return f"aevalsrc='{expr}':d={d:.2f}:s=44100,volume={vol}"


def sound_src(name: str, vol: float = 1.0) -> str:
    """Разовый звук для filter_complex (без метки)."""
    _, expr, dur, post = SOUNDS.get(name, SOUNDS["boom"])
    return f"aevalsrc='{expr}':d={dur}:s=44100,{post}volume={vol}"


def sample(kind: str, name: str, out: Path) -> Path:
    """Образец звука (голосовое Telegram, ogg/opus): пик — «слово-пик-слово» гудком, разовый — как есть."""
    from .edit import _run
    if kind == "bleep":
        src = (f"aevalsrc='0.25*sin(2*PI*180*t)*(1+0.5*sin(2*PI*5*t))':d=0.45:s=44100[a];{bleep_src(name, 0.7, 0.5)}[b];"
               f"aevalsrc='0.25*sin(2*PI*160*t)*(1+0.5*sin(2*PI*4*t))':d=0.45:s=44100[c];[a][b][c]concat=n=3:v=0:a=1")
    else:
        src = sound_src(name)
    _run(["-filter_complex", src + ",aformat=sample_rates=48000:channel_layouts=mono[o]", "-map", "[o]",
          "-c:a", "libopus", "-b:a", "48k", str(out)], "образец звука")
    return out


def add_fx(main: Path, events: list[dict], out: Path) -> Path:
    """events [{at: секунда ролика, effect: из EFFECTS}] → тот же ролик со звуками и вспышками/тряской/наездом."""
    from .edit import FF, _run, duration  # noqa: F401
    d = duration(main)
    ev = [(max(0.0, min(float(e["at"]), d - 0.2)), str(e["effect"])) for e in events
          if str(e.get("effect")) in EFFECTS and isinstance(e.get("at"), (int, float))]
    if not ev:
        return main
    fc, mix = [], []
    zoom, shake, boxes = [], [], []
    for k, (t, name) in enumerate(ev):
        snd, vis = EFFECTS[name]
        if snd != "none":
            ms = int(t * 1000)
            fc.append(f"{sound_src(snd)},aformat=sample_rates=44100:channel_layouts=stereo,adelay={ms}|{ms}[s{k}]")
            mix.append(f"[s{k}]")
        if "zoom" in vis:
            zoom.append(f"0.22*clip((t-{t:.2f})/0.08,0,1)*clip(({t + 0.9:.2f}-t)/0.5,0,1)")
        if "shake" in vis:
            shake.append(f"between(t,{t:.2f},{t + 0.5:.2f})")
        for col, c in (("flash", "white"), ("orange", "orange"), ("red", "red")):
            if col in vis:
                boxes += [f"drawbox=x=0:y=0:w=iw:h=ih:color={c}@0.75:t=fill:enable='between(t,{t:.2f},{t + 0.08:.2f})'",
                          f"drawbox=x=0:y=0:w=iw:h=ih:color={c}@0.4:t=fill:enable='between(t,{t + 0.08:.2f},{t + 0.2:.2f})'"]
    Z = "(1+" + ("+".join(zoom) if zoom else "0") + "+0.04*(" + ("+".join(shake) if shake else "0") + "))"
    sh = "(" + ("+".join(shake) if shake else "0") + ")*18"
    vf = (f"[0:v]scale=w='trunc(iw*{Z}/2)*2':h='trunc(ih*{Z}/2)*2':eval=frame,"
          f"crop=1080:1920:x='(iw-1080)/2+{sh}*sin(t*91)':y='(ih-1920)/2+{sh}*cos(t*77)'"
          + ("," + ",".join(boxes) if boxes else "") + ",format=yuv420p[v]")
    af = f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo[a0];[a0]{''.join(mix)}amix=inputs={1 + len(mix)}:" \
         f"duration=first:normalize=0,alimiter=limit=0.95[a]"
    _run(["-i", str(main), "-filter_complex", ";".join([vf] + fc + [af]), "-map", "[v]", "-map", "[a]",
          "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-r", "30", "-c:a", "aac", "-b:a", "160k", str(out)],
         "эффекты")
    log(f"   ✨ эффекты: {', '.join(f'{n}@{t:.1f}' for t, n in ev)}")
    return out


def user_time_to_main(t: float, main_dur: float, banner_dur: float) -> float:
    """Секунда в ГОТОВОМ ролике (с баннером посередине, как видит автор) → секунда в ролике без баннера."""
    mid = min((main_dur + banner_dur) / 2, main_dur - 1.0)
    if t < mid:
        return t
    return mid + 0.1 if t < mid + banner_dur else t - banner_dur
