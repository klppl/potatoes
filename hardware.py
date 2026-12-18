"""Potato: finding a graphics chip that can encode, so videos shrink much faster.

The worker tries a tiny test encode on every graphics device the container can see (Intel and AMD
through VAAPI, NVIDIA through NVENC), for each codec, 10-bit first. What works is saved in the
database for the Options dialog and the worker. Nothing here changes files.
"""
import glob
import json
import os
import subprocess
import time

import db

KEY = "hardware"
CODECS = ("x265", "av1")
VAAPI = {"x265": "hevc_vaapi", "av1": "av1_vaapi"}
NVENC = {"x265": "hevc_nvenc", "av1": "av1_nvenc"}
TEST_INPUT = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24", "-t", "0.5"]


def _run(cmd: list[str]) -> tuple[bool, str]:
    """Run a test encode; it works if it writes a real file."""
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    log = out.stderr.decode(errors="replace")
    return out.returncode == 0 and len(out.stdout) > 1000, log


def _vaapi_name(log: str, device: str) -> str:
    for line in log.splitlines():
        if "VAAPI driver:" in line:
            driver = line.split("VAAPI driver:", 1)[1]
            if "Intel" in driver:
                return "Intel graphics"
            if "AMD" in driver or "Radeon" in driver or "radeonsi" in driver:
                return "AMD graphics"
            return driver.strip().split(" - ")[0]
    return f"graphics ({os.path.basename(device)})"


def _try_vaapi(device: str, codec: str) -> dict | None:
    for pix, bits in (("p010", 10), ("nv12", 8)):
        ok, log = _run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "verbose", "-vaapi_device", device, *TEST_INPUT,
                        "-vf", f"format={pix},hwupload", "-c:v", VAAPI[codec], "-rc_mode", "CQP",
                        "-qp", "100" if codec == "av1" else "28", "-f", "matroska", "pipe:1"])
        if ok:
            return {"api": "vaapi", "encoder": VAAPI[codec], "device": device, "pix": pix, "bits": bits,
                    "name": _vaapi_name(log, device)}
    return None


def _try_nvenc(codec: str) -> dict | None:
    for pix, bits in (("p010le", 10), ("yuv420p", 8)):
        ok, _ = _run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", *TEST_INPUT, "-pix_fmt", pix,
                      "-c:v", NVENC[codec], "-cq", "30", "-f", "matroska", "pipe:1"])
        if ok:
            return {"api": "nvenc", "encoder": NVENC[codec], "device": "", "pix": pix, "bits": bits,
                    "name": "NVIDIA graphics"}
    return None


def detect() -> dict:
    """What the container's graphics devices can encode: {codec: encoder or None, ...}."""
    renders = sorted(glob.glob("/dev/dri/renderD*"))
    nvidia = os.path.exists("/dev/nvidiactl")
    found = {"checked_at": int(time.time()), "devices": renders + (["NVIDIA"] if nvidia else [])}
    for codec in CODECS:
        choice = None
        if nvidia:
            choice = _try_nvenc(codec)
        for device in renders:
            if choice:
                break
            choice = _try_vaapi(device, codec)
        found[codec] = choice
    return found


def detect_and_save() -> dict:
    found = detect()
    db.write_settings({KEY: json.dumps(found)})
    return found


def load() -> dict | None:
    """The last detection, or None if the worker hasn't checked yet."""
    try:
        return json.loads(db.read_settings().get(KEY) or "null")
    except ValueError:
        return None


def describe(found: dict | None) -> str:
    """What was found, in plain words, for the Options dialog."""
    if found is None:
        return "Checking for a graphics chip… (reopen Options in a moment)"
    if not found.get("devices"):
        return ("No graphics chip is available to potato, so videos are shrunk on the CPU. "
                "To use one, give the container your graphics device: see Hardware encoding in the README.")
    hevc, av1 = found.get("x265"), found.get("av1")
    if not hevc and not av1:
        return "A graphics device is there, but it can't encode x265 or AV1, so videos are shrunk on the CPU."
    names = {c["name"] for c in (hevc, av1) if c}
    parts = []
    for codec, label in (("x265", "x265"), ("av1", "AV1")):
        c = found.get(codec)
        parts.append(f"{label} on the graphics chip" if c else f"{label} on the CPU (this chip can't do {label})")
    return f"Found {' and '.join(sorted(names))}: " + "; ".join(parts) + "."
