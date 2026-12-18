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
MAX_CUSTOM = 50


def _builtin(pid, name, codec, crf, height=0, audio="keep"):
    return {"id": pid, "name": name, "builtin": True, "codec": codec, "crf": crf,
            "speed": DEFAULT_SPEED[codec], "height": height, "audio": audio, "skip_same": True}


BUILTIN = [
    _builtin("x265-balanced", "x265 · Balanced", "x265", 26),
    _builtin("x265-high", "x265 · Higher quality", "x265", 22),
    _builtin("x265-small", "x265 · Smaller files", "x265", 30),
    _builtin("x265-720p", "x265 · 720p for phones and tablets", "x265", 28, 720, "aac"),
    _builtin("av1-balanced", "AV1 · Balanced", "av1", 35),
    _builtin("av1-high", "AV1 · Higher quality", "av1", 30),
    _builtin("av1-small", "AV1 · Smaller files", "av1", 40),
]
DEFAULT_ID = "x265-balanced"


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
    skip = raw.get("skip_same", True)
    skip_same = skip is True or str(skip).lower() in ("1", "true", "on", "yes")
    return {"name": name, "codec": codec, "crf": crf, "speed": speed, "height": height, "audio": audio,
            "skip_same": skip_same}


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
    if p["height"]:
        parts.append(f"{p['height']}p at most")
    parts.append("AAC stereo audio" if p["audio"] == "aac" else "audio kept")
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
