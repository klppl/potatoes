"""Potato presets: how to shrink a video. Built-in ones are fixed; the user's own are kept in the
database (settings table, as JSON) and can be added, duplicated, edited and removed.

A queued video keeps a copy of its preset, so editing a preset later doesn't change it.
"""
import json
import secrets

import db
from media import CODECS

KEY = "shrink_presets"
# Encoder speed: slower makes smaller files at the same quality.
SPEEDS = {
    "x265": ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"),
    "av1": tuple(str(n) for n in range(0, 14)),   # SVT-AV1 presets: 0 slowest, 13 fastest
}
DEFAULT_SPEED = {"x265": "medium", "av1": "7"}
# Constant quality (CRF): lower looks better and makes bigger files.
CRF_RANGE = {"x265": (0, 51), "av1": (0, 63)}
HEIGHTS = (0, 2160, 1440, 1080, 720, 480)   # 0: keep the resolution
AUDIO = {"keep": "Keep as is", "aac": "AAC stereo"}
ENCODERS = {"auto": "Automatic", "cpu": "CPU only", "gpu": "GPU only"}
TUNES = {"": "None", "grain": "Film grain"}
MAX_CUSTOM = 50


def _builtin(pid, name, codec, crf, height=0, audio="keep", speed=None,
             encoder="auto", tune="", check_quality=False, skip_low_bitrate=False,
             keep_hdr10=False):
    return {"id": pid, "name": name, "builtin": True, "codec": codec, "crf": crf,
            "speed": speed or DEFAULT_SPEED[codec], "height": height, "audio": audio,
            "skip_same": True, "encoder": encoder, "tune": tune, "check_quality": check_quality,
            "skip_low_bitrate": skip_low_bitrate, "keep_hdr10": keep_hdr10}


BUILTIN = [
    _builtin("x265-balanced", "x265 · Balanced", "x265", 26),
    _builtin("x265-high", "x265 · Higher quality", "x265", 22),
    _builtin("x265-keep-quality", "x265 · Keep quality", "x265", 18,
             speed="slow", encoder="cpu", check_quality=True, skip_low_bitrate=True, keep_hdr10=True),
    _builtin("x265-small", "x265 · Smaller files", "x265", 30),
    _builtin("x265-720p", "x265 · 720p for phones and tablets", "x265", 28, 720, "aac"),
    _builtin("av1-balanced", "AV1 · Balanced", "av1", 35),
    _builtin("av1-high", "AV1 · Higher quality", "av1", 30),
    _builtin("av1-small", "AV1 · Smaller files", "av1", 40),
]
DEFAULT_ID = "x265-balanced"


def _bool(raw, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw is True or str(raw).strip().lower() in ("1", "true", "on", "yes")


def validate(raw: dict) -> dict:
    """A clean preset (without id) from form or saved values, or ValueError."""
    name = " ".join(str(raw.get("name", "")).split())
    if not name:
        raise ValueError("Give the preset a name.")
    if len(name) > 60:
        raise ValueError("Use a shorter name (60 characters at most).")
    codec = raw.get("codec")
    if codec not in CODECS:
        raise ValueError("Pick x265 or AV1.")
    low, high = CRF_RANGE[codec]
    try:
        crf = int(str(raw.get("crf", "")).strip())
    except ValueError:
        raise ValueError("Quality must be a whole number.") from None
    if not low <= crf <= high:
        raise ValueError(f"Quality for {CODECS[codec]}: use {low} to {high}.")
    speed = str(raw.get("speed") or DEFAULT_SPEED[codec])
    if speed not in SPEEDS[codec]:
        raise ValueError("Unknown speed for this codec.")
    try:
        height = int(raw.get("height") or 0)
    except ValueError:
        raise ValueError("Unknown resolution.") from None
    if height not in HEIGHTS:
        raise ValueError("Unknown resolution.")
    audio = raw.get("audio") or "keep"
    if audio not in AUDIO:
        raise ValueError("Unknown audio choice.")
    skip_same = _bool(raw.get("skip_same"), True)
    encoder = str(raw.get("encoder") or "auto").strip().lower()
    if encoder not in ENCODERS:
        raise ValueError("Unknown encoder choice.")
    tune = str(raw.get("tune") or "").strip().lower()
    if tune not in TUNES:
        raise ValueError("Unknown film grain choice.")
    if codec != "x265":
        tune = ""
    if tune and encoder == "gpu":
        raise ValueError("Film grain only works on the CPU.")
    check_quality = _bool(raw.get("check_quality"), False)
    skip_low_bitrate = _bool(raw.get("skip_low_bitrate"), False)
    keep_hdr10 = _bool(raw.get("keep_hdr10"), False) if codec == "x265" else False
    return {"name": name, "codec": codec, "crf": crf, "speed": speed, "height": height, "audio": audio,
            "skip_same": skip_same, "encoder": encoder, "tune": tune, "check_quality": check_quality,
            "skip_low_bitrate": skip_low_bitrate, "keep_hdr10": keep_hdr10}


def is_quality_sensitive(preset: dict) -> bool:
    """Whether 'auto' should avoid VAAPI CQP because the preset checks picture quality or keeps film grain.

    Saved presets without these flags keep main's behaviour on VAAPI, NVENC and QSV.
    NVENC and QSV are unaffected under 'auto'; choose 'GPU only' to explicitly force VAAPI.
    """
    return bool(preset.get("check_quality") or preset.get("tune"))


def resolve_encoder(preset: dict, hw_setting: str, hw_caps: dict | None) -> tuple[dict | None, str]:
    """Choose the hardware encoder dict (or None for CPU) and a short log label.

    Raises ValueError if the preset requires GPU encoding but none can be used.
    """
    choice = preset.get("encoder", "auto")
    chip = (hw_caps or {}).get(preset["codec"])
    if choice == "cpu":
        return None, "the CPU (CPU only)"
    if choice == "gpu":
        if hw_setting == "off":
            raise ValueError("this preset needs a graphics chip, but hardware encoding is turned off in Options")
        if not chip:
            raise ValueError(f"this preset needs a graphics chip, but none can encode {CODECS[preset['codec']]}")
        return chip, f"{chip['name']} ({chip['encoder']}, GPU only)"
    if hw_setting != "auto":
        return None, "the CPU"
    if not chip:
        return None, "the CPU"
    if chip.get("api") == "vaapi" and is_quality_sensitive(preset):
        return None, "the CPU (preset avoids VAAPI CQP; pick GPU only to force a graphics chip)"
    return chip, f"{chip['name']} ({chip['encoder']})"


def custom() -> list[dict]:
    """The user's own presets, in the order they were made."""
    try:
        saved = json.loads(db.read_settings().get(KEY) or "[]")
    except ValueError:
        return []
    found = []
    for item in saved if isinstance(saved, list) else []:
        try:
            found.append({"id": str(item["id"]), **validate(item), "builtin": False})
        except (KeyError, TypeError, ValueError):
            continue
    return found


def all_presets() -> list[dict]:
    return BUILTIN + custom()


def find(ref: str) -> dict | None:
    """A preset by id, or by name (any case), as an environment variable may give it."""
    ref = str(ref or "").strip()
    everything = all_presets()
    for p in everything:
        if p["id"] == ref:
            return p
    for p in everything:
        if p["name"].casefold() == ref.casefold():
            return p
    return None


def _write(items: list[dict]) -> None:
    keep = [{k: v for k, v in p.items() if k != "builtin"} for p in items]
    db.write_settings({KEY: json.dumps(keep, ensure_ascii=False)})


def store(raw: dict, preset_id: str | None = None) -> dict:
    """Add a preset (no id) or change one of the user's own. Returns it; ValueError if not valid."""
    clean = validate(raw)
    items = custom()
    if preset_id:
        for i, p in enumerate(items):
            if p["id"] == preset_id:
                items[i] = {"id": preset_id, **clean, "builtin": False}
                _write(items)
                return items[i]
        raise ValueError("Built-in presets can't be changed: duplicate one instead.")
    if len(items) >= MAX_CUSTOM:
        raise ValueError(f"That's {MAX_CUSTOM} presets already: remove one first.")
    preset = {"id": "c" + secrets.token_hex(4), **clean, "builtin": False}
    _write(items + [preset])
    return preset


def remove(preset_id: str) -> dict | None:
    """Remove one of the user's own presets; returns it, or None if there's no such custom preset."""
    items = custom()
    gone = next((p for p in items if p["id"] == preset_id), None)
    if gone:
        _write([p for p in items if p["id"] != preset_id])
    return gone




def describe(p: dict) -> str:
    """What a preset does, in a few words."""
    speed = p["speed"] if p["codec"] == "x265" else f"preset {p['speed']}"
    parts = [CODECS[p["codec"]], f"quality {p['crf']}", speed]
    if p.get("tune") == "grain":
        parts.append("film grain")
    if p["height"]:
        parts.append(f"{p['height']}p at most")
    parts.append("AAC stereo audio" if p["audio"] == "aac" else "audio kept")
    if p.get("encoder") == "cpu":
        parts.append("CPU only")
    elif p.get("encoder") == "gpu":
        parts.append("GPU only")
    if p.get("keep_hdr10"):
        parts.append("keeps HDR10")
    if p.get("check_quality"):
        parts.append("quality check")
    if p.get("skip_low_bitrate"):
        parts.append("skips low bitrate")
    if not p["skip_same"]:
        parts.append("re-encodes videos already in this codec")
    return ", ".join(parts)


def job_options(preset: dict, min_saving: float) -> str:
    """What a queued video keeps: a copy of its preset and its minimum saving (percent)."""
    clean = validate(preset)
    return json.dumps({"preset": clean, "min_saving": min_saving}, ensure_ascii=False)


def from_job(text: str) -> tuple[dict, float]:
    """A queued video's preset and minimum saving, or ValueError."""
    try:
        data = json.loads(text)
        preset, min_saving = validate(data["preset"]), float(data["min_saving"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("its settings are from an earlier version of potato; queue it again") from None
    if not 0 <= min_saving <= 90:
        raise ValueError("its minimum saving isn't valid; queue it again")
    return preset, min_saving


def job_label(text: str) -> str:
    try:
        preset, min_saving = from_job(text)
    except ValueError:
        return "Settings from an earlier version"
    return f"{preset['name']} · at least {min_saving:g}% smaller"
