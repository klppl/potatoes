"""Potato: what shrinking a video means. Reads files and builds commands; changes nothing.

worker.py runs the commands and is the only code that replaces files.
"""
import json
import os
import subprocess
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".webm", ".mpg", ".mpeg", ".ts", ".m2ts", ".flv", ".ogv"}
MP4_EXTS = {".mp4", ".m4v"}
WORK = Path(os.environ.get("POTATO_WORK", "/work"))

CODECS = {"x265": "x265 (HEVC)", "av1": "AV1"}
QUALITIES = {"high": "Higher quality", "balanced": "Balanced", "small": "Smaller files"}
# Constant quality (CRF) for each codec and quality: lower is better looking and bigger.
CRF = {"x265": {"high": 22, "balanced": 26, "small": 30}, "av1": {"high": 30, "balanced": 35, "small": 40}}
HEIGHTS = (0, 1080, 720, 480)   # 0: keep the resolution
AUDIO = {"keep": "Keep as is", "aac": "AAC stereo (smaller)"}
DEFAULTS = {"codec": "x265", "quality": "balanced", "height": 0, "audio": "keep", "skip_same": True}
MIN_SAVING = 0.05                 # keep the original unless the new file is at least 5% smaller
MP4_AUDIO = {"aac", "mp3", "ac3", "eac3", "opus", "alac", "flac"}
TEXT_SUBS = {"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"}


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS


def work_ready() -> str | None:
    """None if the work folder can be used, or why not."""
    if not os.path.ismount(WORK):
        return f"Map a work folder to {WORK} (on the cache drive) in the container settings first."
    if not os.access(WORK, os.W_OK):
        return f"The work folder {WORK} isn't writable."
    return None


def parse_options(raw: dict) -> dict:
    """Validated shrink options from the dialog, or ValueError."""
    opts = dict(DEFAULTS)
    if raw.get("codec") in CODECS:
        opts["codec"] = raw["codec"]
    elif raw.get("codec"):
        raise ValueError("Unknown codec.")
    if raw.get("quality") in QUALITIES:
        opts["quality"] = raw["quality"]
    elif raw.get("quality"):
        raise ValueError("Unknown quality.")
    if str(raw.get("height", "")).isdigit():
        if int(raw["height"]) not in HEIGHTS:
            raise ValueError("Unknown resolution.")
        opts["height"] = int(raw["height"])
    if raw.get("audio") in AUDIO:
        opts["audio"] = raw["audio"]
    if "skip_same" in raw:
        opts["skip_same"] = str(raw["skip_same"]) in ("1", "true", "on", "True")
    return opts


def describe(opts: dict) -> str:
    size = f", {opts['height']}p at most" if opts["height"] else ""
    audio = ", AAC stereo audio" if opts["audio"] == "aac" else ""
    return f"{CODECS[opts['codec']]}, {QUALITIES[opts['quality']].lower()}{size}{audio}"


def output_name(name: str) -> str:
    """The new file's name: the same, except formats x265 and AV1 can't go in become .mkv."""
    stem, ext = os.path.splitext(name)
    return name if ext.lower() in MP4_EXTS | {".mkv"} else stem + ".mkv"


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise ValueError("ffprobe couldn't read it: " + (out.stderr.strip().splitlines() or ["unknown error"])[-1])
    return json.loads(out.stdout)


def main_video(info: dict) -> dict | None:
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic"):
            return s
    return None


def duration(info: dict) -> float:
    try:
        return float(info.get("format", {}).get("duration") or 0)
    except ValueError:
        return 0.0


def skip_reason(info: dict, opts: dict) -> str | None:
    """Why this video should be left alone, or None."""
    video = main_video(info)
    if video is None:
        return "It has no video track."
    if duration(info) <= 0:
        return "Its length can't be read."
    if video.get("color_transfer") in ("smpte2084", "arib-std-b67"):
        return "It's HDR, which this would lose."
    if any("DOVI" in (sd.get("side_data_type") or "") or "Dolby Vision" in (sd.get("side_data_type") or "")
           for sd in video.get("side_data_list", [])):
        return "It's Dolby Vision, which this would lose."
    target = "hevc" if opts["codec"] == "x265" else "av1"
    smaller = opts["height"] and int(video.get("height") or 0) > opts["height"]
    if opts["skip_same"] and video.get("codec_name") == target and not smaller:
        return f"It's already {CODECS[opts['codec']]}."
    return None


def command(info: dict, src: Path, out: Path, opts: dict) -> list[str]:
    """The ffmpeg command that shrinks src into out, reporting progress on stdout."""
    mp4 = out.suffix.lower() in MP4_EXTS
    video = main_video(info)
    crf = str(CRF[opts["codec"]][opts["quality"]])
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
           "-map", f"0:{video['index']}", "-map", "0:a?"]
    streams = info.get("streams", [])
    # Subtitles: MP4 only takes text ones (as mov_text); MKV takes everything but mov_text (as SRT).
    subs = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        name = s.get("codec_name")
        if mp4:
            if name in TEXT_SUBS:
                subs.append((s["index"], "copy" if name == "mov_text" else "mov_text"))
        else:
            subs.append((s["index"], "srt" if name == "mov_text" else "copy"))
    for index, _ in subs:
        cmd += ["-map", f"0:{index}"]
    if not mp4:
        cmd += ["-map", "0:t?"]
    if opts["height"] and int(video.get("height") or 0) > opts["height"]:
        cmd += ["-vf", f"scale=-2:{opts['height']}"]
    if opts["codec"] == "x265":
        cmd += ["-c:v", "libx265", "-preset", "medium", "-crf", crf, "-pix_fmt", "yuv420p10le",
                "-x265-params", "log-level=error"]
        if mp4:
            cmd += ["-tag:v", "hvc1"]
    else:
        cmd += ["-c:v", "libsvtav1", "-preset", "7", "-crf", crf, "-pix_fmt", "yuv420p10le"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    for i, s in enumerate(audio):
        if opts["audio"] == "aac":
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "160k", f"-ac:a:{i}", "2"]
        elif mp4 and s.get("codec_name") not in MP4_AUDIO:
            cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "256k"]
        else:
            cmd += [f"-c:a:{i}", "copy"]
    for i, (_, codec) in enumerate(subs):
        cmd += [f"-c:s:{i}", codec]
    if not mp4:
        cmd += ["-c:t", "copy"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-max_muxing_queue_size", "4096"]
    if mp4:
        cmd += ["-movflags", "+faststart"]
    cmd += ["-progress", "pipe:1", "-nostats", str(out)]
    return cmd


def check_output(src_info: dict, out_info: dict) -> None:
    """ValueError unless the new file looks complete: a video track and the same length."""
    if main_video(out_info) is None:
        raise ValueError("the new file has no video track")
    a, b = duration(src_info), duration(out_info)
    if abs(a - b) > max(2.0, a * 0.01):
        raise ValueError(f"the new file is {b:.0f} s long instead of {a:.0f} s")
