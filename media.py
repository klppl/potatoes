"""Potato: what shrinking a video means. Reads files and builds commands; changes nothing.

worker.py runs the commands and is the only code that replaces files.
"""
from fractions import Fraction
import json
import math
import os
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".webm", ".mpg", ".mpeg", ".ts", ".m2ts", ".flv", ".ogv"}
MP4_EXTS = {".mp4", ".m4v"}
WORK = Path(os.environ.get("POTATO_WORK", "/work"))

CODECS = {"x265": "x265 (HEVC)", "av1": "AV1"}
MP4_AUDIO = {"aac", "mp3", "ac3", "eac3", "opus", "alac", "flac"}
TEXT_SUBS = {"mov_text", "subrip", "srt", "ass", "ssa", "webvtt", "text"}


# Only real video files are opened, and only from disk. ffmpeg also understands playlists, which can
# point at other files, so a text file named .mkv could otherwise pull those in.
SAFE_INPUT = ["-protocol_whitelist", "file", "-format_whitelist",
              "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,avi,asf,asf_o,mpeg,mpegts,mpegvideo,m4v,h264,hevc,flv,ogg,srt,ass"]


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS


def work_ready() -> str | None:
    """None if the work folder can be used, or why not."""
    if not os.path.ismount(WORK):
        return f"Map a work folder to {WORK} (on the cache drive) in the container settings first."
    if not os.access(WORK, os.W_OK):
        return f"The work folder {WORK} isn't writable."
    return None


def output_name(name: str) -> str:
    """The new file's name: the same, except formats x265 and AV1 can't go in become .mkv."""
    stem, ext = os.path.splitext(name)
    return name if ext.lower() in MP4_EXTS | {".mkv"} else stem + ".mkv"


def probe(path: Path, timeout: int = 120) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", *SAFE_INPUT, "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise ValueError("ffprobe couldn't read it: " + (out.stderr.strip().splitlines() or ["unknown error"])[-1])
    return json.loads(out.stdout)


def probe_first_frame(path: Path, stream_index: int | None = None, timeout: int = 30) -> dict | None:
    """Read the first video frame's metadata (including HDR10/HDR10+/Dolby Vision SEI side data)."""
    select = str(stream_index) if stream_index is not None else "v:0"
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", *SAFE_INPUT, "-print_format", "json",
             "-select_streams", select, "-show_frames", "-read_intervals", "%+#1", str(path)],
            capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        frames = json.loads(out.stdout).get("frames") or []
    except ValueError:
        return None
    return frames[0] if frames else None


def _maybe_hdr(video: dict) -> bool:
    if video.get("color_transfer") in ("smpte2084", "arib-std-b67"):
        return True
    if video.get("color_primaries") == "bt2020":
        return True
    if (video.get("codec_tag_string") or "").lower() in DOVI_TAGS:
        return True
    if video.get("side_data_list"):
        return True
    pix = video.get("pix_fmt") or ""
    return "p10" in pix or "p12" in pix or "p010" in pix or "p012" in pix


def probe_hdr(path: Path, info: dict, timeout: int = 30) -> dict:
    """Attach the first video frame's side data when the stream may be HDR."""
    if info.get("first_frame") is not None or info.get("hdr_frame_probe_failed"):
        return info
    video = main_video(info)
    if video is not None and _maybe_hdr(video):
        frame = probe_first_frame(path, video.get("index"), timeout=timeout)
        if frame:
            info = {**info, "first_frame": frame}
        elif video.get("color_transfer") == "smpte2084":
            info = {**info, "hdr_frame_probe_failed": True}
    return info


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


DOVI_TAGS = {"dvhe", "dvh1", "dvav", "dva1", "dav1"}
TIER_LABELS = {"2160p": "4K", "1080p": "1080p", "720p": "720p", "sd": "SD"}
HDR10_PRIMARIES = {"bt2020", "smpte432", "smpte431", "bt709"}
HDR10_MATRICES = {"bt2020nc", "bt2020c", "bt709"}


def _side_data(video: dict, info: dict | None = None) -> list[dict]:
    """Combined frame and stream side_data_list entries (frame SEI first)."""
    items: list[dict] = []
    if info:
        first = info.get("first_frame")
        if not first and info.get("frames"):
            first = info["frames"][0]
        if isinstance(first, dict):
            items.extend(first.get("side_data_list") or [])
    items.extend(video.get("side_data_list") or [])
    return items


def hdr_kind(video: dict, info: dict | None = None) -> str | None:
    """"Dolby Vision", "HDR10+", "HLG HDR", "HDR10", or None for a normal (SDR) video track."""
    tag = (video.get("codec_tag_string") or "").lower()
    if tag in DOVI_TAGS:
        return "Dolby Vision"
    side = _side_data(video, info)
    types = [(sd.get("side_data_type") or "").lower() for sd in side]
    if any("dovi" in t or "dolby vision" in t for t in types):
        return "Dolby Vision"
    if any("hdr10+" in t or "2094-40" in t or "hdr dynamic metadata" in t for t in types):
        return "HDR10+"
    transfer = video.get("color_transfer")
    if transfer == "arib-std-b67":
        return "HLG HDR"
    if transfer == "smpte2084":
        return "HDR10"
    return None


def _scale_rational(value, factor: int) -> int | None:
    """Convert an ffprobe rational like '34000/50000' into integer units of 1/factor."""
    if value is None or value == "":
        return None
    try:
        return round(Fraction(str(value).strip()) * factor)
    except (ValueError, ZeroDivisionError):
        return None


def _master_display_str(sd: dict) -> str | None:
    """Format Mastering display metadata as x265's G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min)."""
    gx = _scale_rational(sd.get("green_x"), 50000)
    gy = _scale_rational(sd.get("green_y"), 50000)
    bx = _scale_rational(sd.get("blue_x"), 50000)
    by = _scale_rational(sd.get("blue_y"), 50000)
    rx = _scale_rational(sd.get("red_x"), 50000)
    ry = _scale_rational(sd.get("red_y"), 50000)
    wpx = _scale_rational(sd.get("white_point_x"), 50000)
    wpy = _scale_rational(sd.get("white_point_y"), 50000)
    lmax = _scale_rational(sd.get("max_luminance"), 10000)
    lmin = _scale_rational(sd.get("min_luminance"), 10000)
    vals = (gx, gy, bx, by, rx, ry, wpx, wpy, lmax, lmin)
    if any(v is None or v < 0 for v in vals) or lmax <= 0:
        return None
    return f"G({gx},{gy})B({bx},{by})R({rx},{ry})WP({wpx},{wpy})L({lmax},{lmin})"


def _max_cll_str(sd: dict) -> str | None:
    """Format Content light level metadata as x265's 'cll,fall'."""
    try:
        cll = int(sd["max_content"])
        fall = int(sd["max_average"])
    except (KeyError, TypeError, ValueError):
        return None
    if cll < 0 or fall < 0 or (cll == 0 and fall == 0):
        return None
    return f"{cll},{fall}"


def hdr10_metadata(info: dict) -> dict | None:
    """HDR10 colour tags and SEI metadata for CPU x265 passthrough, or None if not HDR10."""
    video = main_video(info)
    if video is None or hdr_kind(video, info) != "HDR10":
        return None
    primaries = video.get("color_primaries")
    if primaries not in HDR10_PRIMARIES:
        primaries = "bt2020"
    matrix = video.get("color_space")
    if matrix not in HDR10_MATRICES:
        matrix = "bt2020nc"
    master_display = None
    max_cll = None
    for sd in _side_data(video, info):
        kind = (sd.get("side_data_type") or "").lower()
        if master_display is None and "mastering display" in kind:
            master_display = _master_display_str(sd)
        elif max_cll is None and "content light level" in kind:
            max_cll = _max_cll_str(sd)
    return {
        "color_primaries": primaries,
        "color_trc": "smpte2084",
        "colorspace": matrix,
        "master_display": master_display,
        "max_cll": max_cll,
    }


def x265_params(info: dict) -> str:
    """Build the -x265-params string, including HDR10 SEI/VUI params when the source is HDR10."""
    params = ["log-level=error"]
    hdr10 = hdr10_metadata(info)
    if hdr10:
        params += [
            f"colorprim={hdr10['color_primaries']}",
            f"transfer={hdr10['color_trc']}",
            f"colormatrix={hdr10['colorspace']}",
            "hdr10=1",
            "hdr10-opt=1",
            "repeat-headers=1",
        ]
        if hdr10["master_display"]:
            params.append(f"master-display={hdr10['master_display']}")
        if hdr10["max_cll"]:
            params.append(f"max-cll={hdr10['max_cll']}")
    return ":".join(params)


def resolution_tier(video: dict) -> str:
    """Classify a video track into 2160p, 1080p, 720p or sd (handles wide CinemaScope crops)."""
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    if w >= 3200 or h >= 1600:
        return "2160p"
    if w >= 1600 or h >= 900:
        return "1080p"
    if w >= 1000 or h >= 600:
        return "720p"
    return "sd"


def _tag_bps(stream: dict) -> float:
    for k, v in (stream.get("tags") or {}).items():
        ku = k.upper()
        if ku == "BPS" or ku.startswith("BPS-"):
            br = _number(v)
            if br > 0:
                return br
    return 0.0


def video_bitrate(info: dict) -> float:
    """Estimated video stream bitrate in bits/sec, or 0 if it cannot be read."""
    video = main_video(info)
    if video is None:
        return 0.0
    br = _number(video.get("bit_rate")) or _tag_bps(video)
    if br > 0:
        return br
    total = _number(info.get("format", {}).get("bit_rate"))
    if total <= 0:
        size = _number(info.get("format", {}).get("size"))
        dur = duration(info)
        if size > 0 and dur > 0:
            total = size * 8 / dur
    if total <= 0:
        return 0.0
    audio_br = sum((_number(s.get("bit_rate")) or _tag_bps(s))
                   for s in info.get("streams", []) if s.get("codec_type") == "audio")
    return total - audio_br if total > audio_br else total


CODEC_NAMES = {"h264": "H.264", "hevc": "HEVC (x265)", "av1": "AV1", "vp9": "VP9", "vp8": "VP8", "mpeg4": "MPEG-4",
               "msmpeg4v3": "DivX 3", "mpeg2video": "MPEG-2", "mpeg1video": "MPEG-1", "vc1": "VC-1", "wmv3": "WMV 9",
               "aac": "AAC", "ac3": "Dolby Digital", "eac3": "Dolby Digital Plus", "truehd": "Dolby TrueHD",
               "dts": "DTS", "mp3": "MP3", "mp2": "MP2", "flac": "FLAC", "opus": "Opus", "vorbis": "Vorbis",
               "wmav2": "WMA", "alac": "ALAC"}
CONTAINERS = {"matroska": "MKV", "mov": "MP4", "avi": "AVI", "asf": "WMV", "mpegts": "MPEG-TS", "mpeg": "MPEG",
              "flv": "FLV", "ogg": "OGG"}
CHANNELS = {1: "mono", 2: "stereo", 6: "5.1", 7: "6.1", 8: "7.1"}
LANGUAGES = {"eng": "English", "fre": "French", "fra": "French", "spa": "Spanish", "ger": "German", "deu": "German",
             "ita": "Italian", "por": "Portuguese", "jpn": "Japanese", "chi": "Chinese", "zho": "Chinese",
             "kor": "Korean", "rus": "Russian", "dut": "Dutch", "nld": "Dutch", "swe": "Swedish", "nor": "Norwegian",
             "dan": "Danish", "fin": "Finnish", "pol": "Polish", "ara": "Arabic", "hin": "Hindi", "tur": "Turkish"}


def _number(value) -> float:
    """A number from ffprobe, which writes them as text, "24000/1001" included. 0 if there is none."""
    try:
        top, _, bottom = str(value).partition("/")
        return float(top) / float(bottom or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _rate(bits: float) -> str:
    return f"{bits / 1e6:.1f} Mb/s" if bits >= 1e6 else f"{bits / 1e3:.0f} kb/s"


def _length(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min {secs:02d} s" if minutes else f"{secs} s"


def _codec(stream: dict) -> str:
    name = stream.get("codec_name") or "unknown"
    return CODEC_NAMES.get(name, name.upper())


def _language(stream: dict) -> str:
    code = (stream.get("tags", {}).get("language") or "").lower()
    return "" if code in ("", "und") else LANGUAGES.get(code, code)


def _some(items: list[str], most: int) -> str:
    """The first few different items, and how many more there are."""
    items = list(dict.fromkeys(items))
    return ", ".join(items[:most]) + (f" and {len(items) - most} more" if len(items) > most else "")


def specs(info: dict, path: Path) -> list[dict]:
    """A video's format and technical details, as short labelled lines for people."""
    form, streams = info.get("format", {}), info.get("streams", [])
    kind = (form.get("format_name") or "").split(",")[0]
    container = {".webm": "WebM", ".mov": "MOV"}.get(path.suffix.lower()) or CONTAINERS.get(kind, kind.upper())
    total = _number(form.get("bit_rate"))
    lines = [("File", [container, _length(duration(info)) if duration(info) else "", _rate(total) if total else ""])]
    video = main_video(info)
    if video:
        fps = _number(video.get("avg_frame_rate")) or _number(video.get("r_frame_rate"))
        deep = next((f"{bits}-bit" for bits in (10, 12) if f"p{bits}" in (video.get("pix_fmt") or "")
                     or f"p0{bits}" in (video.get("pix_fmt") or "")), "")
        size = f"{video['width']}×{video['height']}" if video.get("width") and video.get("height") else ""
        lines.append(("Video", [_codec(video), size, f"{fps:.2f}".rstrip("0").rstrip(".") + " fps" if fps else "",
                                deep, hdr_kind(video, info) or ""]))
    audio = [" ".join(filter(None, [_language(s), _codec(s), CHANNELS.get(s.get("channels"), "")]))
             for s in streams if s.get("codec_type") == "audio"]
    lines.append(("Audio", [_some(audio, 3) or "none"]))
    subs = [_language(s) or "unknown language" for s in streams if s.get("codec_type") == "subtitle"]
    if subs:
        lines.append(("Subtitles", [_some(subs, 4)]))
    return [{"label": label, "text": " · ".join(filter(None, parts))} for label, parts in lines]


def skip_reason(info: dict, opts: dict, hw: dict | None = None,
                min_bitrates: dict[str, float] | None = None) -> str | None:
    """Why this video should be left alone with this preset, or None."""
    video = main_video(info)
    if video is None:
        return "It has no video track."
    if duration(info) <= 0:
        return "Its length can't be read."
    kind = hdr_kind(video, info)
    if not opts.get("keep_hdr10"):
        if kind == "Dolby Vision":
            return "It's Dolby Vision, which this would lose."
        if kind is not None:
            return "It's HDR, which this would lose."
    else:
        if kind in ("Dolby Vision", "HDR10+", "HLG HDR"):
            return f"It's {kind}, which potato can't keep."
        if kind == "HDR10":
            if info.get("hdr_frame_probe_failed"):
                return "Couldn't check whether it's HDR10+."
            if opts["codec"] != "x265":
                return "It's HDR10, which only x265 on the CPU can keep."
            if hw is not None or opts.get("encoder") == "gpu":
                return "It's HDR10, which isn't supported on a graphics chip (use a CPU-only preset)."
    target = "hevc" if opts["codec"] == "x265" else "av1"
    smaller = bool(opts["height"] and int(video.get("height") or 0) > opts["height"])
    if opts["skip_same"] and video.get("codec_name") == target and not smaller:
        return f"It's already {CODECS[opts['codec']]}."
    if opts.get("skip_low_bitrate") and min_bitrates and not smaller:
        tier = resolution_tier(video)
        floor = float(min_bitrates.get(tier) or 0)
        br = video_bitrate(info)
        if floor > 0 and 0 < br < floor:
            return f"Its video bitrate ({_rate(br)}) is already low for {TIER_LABELS[tier]} (under {_rate(floor)})."
    return None


def command(info: dict, src: Path, out: Path, opts: dict, hw: dict | None = None) -> list[str]:
    """The ffmpeg command that shrinks src into out with a preset (see presets.py), reporting
    progress on stdout. hw: a graphics chip's encoder found by hardware.py, or None for the CPU."""
    mp4 = out.suffix.lower() in MP4_EXTS
    video = main_video(info)
    crf = str(opts["crf"])
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    if hw and hw["api"] == "vaapi":
        cmd += ["-vaapi_device", hw["device"]]
    cmd += [*SAFE_INPUT, "-i", str(src), "-map", f"0:{video['index']}", "-map", "0:a?"]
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
    filters = []
    if opts["height"] and int(video.get("height") or 0) > opts["height"]:
        filters.append(f"scale=-2:{opts['height']}")
    if hw and hw["api"] == "vaapi":
        filters += [f"format={hw['pix']}", "hwupload"]   # decoded on the CPU, encoded on the chip
    if filters:
        cmd += ["-vf", ",".join(filters)]
    if hw and hw["api"] == "vaapi":
        # Same quality number as the CPU encoders; AV1's scale on the chip is 0-255 instead of 0-63.
        qp = min(opts["crf"] * 4, 255) if opts["codec"] == "av1" else opts["crf"]
        cmd += ["-c:v", hw["encoder"], "-rc_mode", "CQP", "-qp", str(qp)]
    elif hw and hw["api"] == "nvenc":
        cmd += ["-c:v", hw["encoder"], "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", crf, "-b:v", "0",
                "-pix_fmt", hw["pix"]]
    elif opts["codec"] == "x265":
        cmd += ["-c:v", "libx265", "-preset", opts["speed"], "-crf", crf]
        if opts.get("tune") == "grain":
            cmd += ["-tune", "grain"]
        cmd += ["-pix_fmt", "yuv420p10le"]
        hdr10 = hdr10_metadata(info) if opts.get("keep_hdr10") else None
        if hdr10:
            cmd += ["-color_primaries", hdr10["color_primaries"],
                    "-color_trc", hdr10["color_trc"],
                    "-colorspace", hdr10["colorspace"]]
        cmd += ["-x265-params", x265_params(info) if hdr10 else "log-level=error"]
    else:
        cmd += ["-c:v", "libsvtav1", "-preset", opts["speed"], "-crf", crf, "-pix_fmt", "yuv420p10le"]
    if opts["codec"] == "x265" and mp4:
        cmd += ["-tag:v", "hvc1"]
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
        cmd += ["-f", "mp4", "-movflags", "+faststart"]   # .m4v would get a format that can't hold x265
    cmd += ["-progress", "pipe:1", "-nostats", str(out)]
    return cmd


def check_output(src_info: dict, out_info: dict) -> None:
    """ValueError unless the new file looks complete: a video track and the same length."""
    if main_video(out_info) is None:
        raise ValueError("the new file has no video track")
    a, b = duration(src_info), duration(out_info)
    if abs(a - b) > max(2.0, a * 0.01):
        raise ValueError(f"the new file is {b:.0f} s long instead of {a:.0f} s")


def writable_folder(directory: Path, root: Path) -> bool:
    if not os.access(directory, os.W_OK):
        return False
    path = directory
    while True:
        if os.path.ismount(path):
            return True
        if path == root:
            return False
        path = path.parent


def _filter_escape(value: str) -> str:
    """Escape a file path for use inside an ffmpeg filter option value."""
    return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _fps_expr(video: dict) -> tuple[float, str]:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = video.get(key) or ""
        val = _number(raw)
        if val > 0:
            return val, raw
    return 0.0, ""


@lru_cache(maxsize=1)
def has_libvmaf() -> bool:
    """Whether the installed ffmpeg includes the libvmaf filter."""
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                             capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and re.search(r"\blibvmaf\b", out.stdout) is not None


@lru_cache(maxsize=1)
def has_vmaf_cli() -> bool:
    """Whether Netflix's standalone vmaf CLI binary is installed."""
    return shutil.which("vmaf") is not None


def _vmaf_alignment(ref_info: dict, dist_info: dict) -> tuple[list[str], list[str], str]:
    """Filter steps for (dist, ref) and shared Y4M pix_fmt so dimensions, PTS, fps and bit depth match."""
    ref_v, dist_v = main_video(ref_info) or {}, main_video(dist_info) or {}
    rw, rh = int(ref_v.get("width") or 0), int(ref_v.get("height") or 0)
    dw, dh = int(dist_v.get("width") or 0), int(dist_v.get("height") or 0)
    rfps, rfps_expr = _fps_expr(ref_v)
    dfps, _ = _fps_expr(dist_v)

    dist_steps = []
    if rw > 0 and rh > 0 and (dw, dh) != (rw, rh):
        dist_steps.append(f"scale={rw}:{rh}:flags=bicubic")
    dist_steps.append("setpts=PTS-STARTPTS")
    ref_steps = ["setpts=PTS-STARTPTS"]
    if rfps > 0 and dfps > 0 and abs(rfps - dfps) > 0.05:
        dist_steps.append(f"fps={rfps_expr}")
        ref_steps.append(f"fps={rfps_expr}")

    ref_pix = ref_v.get("pix_fmt") or ""
    pix_fmt = "yuv420p10le" if ("p10" in ref_pix or "p010" in ref_pix or "p12" in ref_pix) else "yuv420p"
    return dist_steps, ref_steps, pix_fmt


def vmaf_filtergraph(ref_info: dict, dist_info: dict, log_path: Path | None = None,
                     threads: int = 0) -> str:
    """Build the ffmpeg libvmaf filtergraph ([0:v] distorted, [1:v] reference).

    Scales the distorted video to the reference dimensions when they differ, resets PTS,
    and aligns framerates when they differ so libvmaf compares matching frames.
    """
    dist_steps, ref_steps, _ = _vmaf_alignment(ref_info, dist_info)
    vmaf_opts = []
    if log_path is not None:
        vmaf_opts += ["log_fmt=json", f"log_path={_filter_escape(str(log_path))}"]
    if threads > 0:
        vmaf_opts.append(f"n_threads={threads}")
    vmaf_node = "libvmaf" + ("=" + ":".join(vmaf_opts) if vmaf_opts else "")
    return f"[0:v]{','.join(dist_steps)}[dist];[1:v]{','.join(ref_steps)}[ref];[dist][ref]{vmaf_node}"


def vmaf_command(ref: Path, dist: Path, ref_info: dict, dist_info: dict,
                 log_path: Path, threads: int = 0) -> list[str]:
    """The ffmpeg command that measures VMAF of dist against ref, reporting progress on stdout."""
    graph = vmaf_filtergraph(ref_info, dist_info, log_path=log_path, threads=threads)
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info",
        *SAFE_INPUT, "-i", str(dist),
        *SAFE_INPUT, "-i", str(ref),
        "-lavfi", graph,
        "-f", "null", "-progress", "pipe:1", "-nostats", "-",
    ]


def vmaf_y4m_commands(ref: Path, dist: Path, ref_info: dict, dist_info: dict,
                      ref_fifo: Path, dist_fifo: Path, log_path: Path,
                      threads: int = 0) -> tuple[list[str], list[str], list[str]]:
    """Commands (ref_decode, dist_decode, vmaf_cli) for scoring via Y4M FIFOs + standalone vmaf CLI."""
    dist_steps, ref_steps, pix_fmt = _vmaf_alignment(ref_info, dist_info)
    ref_v, dist_v = main_video(ref_info), main_video(dist_info)
    ref_map = f"0:{ref_v['index']}" if ref_v and "index" in ref_v else "0:v:0"
    dist_map = f"0:{dist_v['index']}" if dist_v and "index" in dist_v else "0:v:0"

    ref_cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        *SAFE_INPUT, "-i", str(ref), "-map", ref_map, "-an", "-sn", "-dn",
        "-vf", ",".join(ref_steps), "-pix_fmt", pix_fmt, "-strict", "-1",
        "-f", "yuv4mpegpipe", str(ref_fifo),
    ]
    dist_cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        *SAFE_INPUT, "-i", str(dist), "-map", dist_map, "-an", "-sn", "-dn",
        "-vf", ",".join(dist_steps), "-pix_fmt", pix_fmt, "-strict", "-1",
        "-f", "yuv4mpegpipe", "-progress", "pipe:1", "-nostats", str(dist_fifo),
    ]
    vmaf_cmd = [
        "vmaf", "--reference", str(ref_fifo), "--distorted", str(dist_fifo),
        "--model", "version=vmaf_v0.6.1", "--json", "--output", str(log_path),
    ]
    if threads > 0:
        vmaf_cmd += ["--threads", str(threads)]
    return ref_cmd, dist_cmd, vmaf_cmd


def _valid_vmaf(value) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        raise ValueError("couldn't read the VMAF score") from None
    if not math.isfinite(score) or not 0.0 <= score <= 100.0:
        raise ValueError(f"VMAF score out of range: {score}")
    return score


def parse_vmaf_score(text: str) -> float:
    """Extract the mean VMAF score from libvmaf JSON log output or ffmpeg stderr."""
    stripped = (text or "").strip()
    if stripped.startswith("{"):
        data = json.loads(stripped)
        pooled = data.get("pooled_metrics") or {}
        vmaf = pooled.get("vmaf") or {}
        if "mean" in vmaf:
            return _valid_vmaf(vmaf["mean"])
        frames = [f["metrics"]["vmaf"] for f in data.get("frames") or []
                  if isinstance(f.get("metrics"), dict) and "vmaf" in f["metrics"]]
        if frames:
            scores = [_valid_vmaf(v) for v in frames]
            return _valid_vmaf(sum(scores) / len(scores))
    match = re.search(r"VMAF score:\s*([0-9]+(?:\.[0-9]+)?)", text or "")
    if match:
        return _valid_vmaf(match.group(1))
    raise ValueError("couldn't read the VMAF score")
