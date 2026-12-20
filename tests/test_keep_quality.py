"""Tests for keep-quality mode: presets, encoder choice, HDR10 passthrough, low-bitrate skip, and quality gate."""
import json
import subprocess
from pathlib import Path

import pytest

import db
import media
import presets
import settings
import worker
from conftest import FFMPEG, FFPROBE, digest, ff


# ---- Local fixtures & sample ffprobe JSON builders ----

def _make_info(
    *,
    codec: str = "h264",
    width: int = 1920,
    height: int = 1080,
    duration_s: float = 120.0,
    video_bitrate: int | None = 12_000_000,
    format_bitrate: int | None = 12_500_000,
    pix_fmt: str = "yuv420p",
    color_transfer: str | None = None,
    color_primaries: str | None = None,
    color_space: str | None = None,
    codec_tag_string: str = "avc1",
    stream_side_data: list[dict] | None = None,
    frame_side_data: list[dict] | None = None,
    video_tags: dict | None = None,
    audio_bitrate: int = 384_000,
    fps: str = "24000/1001",
) -> dict:
    video = {
        "index": 0,
        "codec_type": "video",
        "codec_name": codec,
        "codec_tag_string": codec_tag_string,
        "width": width,
        "height": height,
        "pix_fmt": pix_fmt,
        "avg_frame_rate": fps,
        "r_frame_rate": fps,
        "disposition": {"attached_pic": 0},
    }
    if video_bitrate is not None:
        video["bit_rate"] = str(video_bitrate)
    if color_transfer is not None:
        video["color_transfer"] = color_transfer
    if color_primaries is not None:
        video["color_primaries"] = color_primaries
    if color_space is not None:
        video["color_space"] = color_space
    if stream_side_data is not None:
        video["side_data_list"] = stream_side_data
    if video_tags is not None:
        video["tags"] = video_tags

    audio = {
        "index": 1,
        "codec_type": "audio",
        "codec_name": "aac",
        "channels": 2,
        "bit_rate": str(audio_bitrate),
    }
    fmt = {"format_name": "matroska,webm", "duration": str(duration_s)}
    if format_bitrate is not None:
        fmt["bit_rate"] = str(format_bitrate)

    info = {"format": fmt, "streams": [video, audio]}
    if frame_side_data is not None:
        info["first_frame"] = {"media_type": "video", "side_data_list": frame_side_data}
    return info


SAMPLE_HDR10_FRAME_SIDE_DATA = [
    {"side_data_type": "H.26[45] User Data Unregistered SEI message"},
    {
        "side_data_type": "Mastering display metadata",
        "red_x": "34000/50000",
        "red_y": "16000/50000",
        "green_x": "13250/50000",
        "green_y": "34500/50000",
        "blue_x": "7500/50000",
        "blue_y": "3000/50000",
        "white_point_x": "15635/50000",
        "white_point_y": "16450/50000",
        "min_luminance": "50/10000",
        "max_luminance": "10000000/10000",
    },
    {
        "side_data_type": "Content light level metadata",
        "max_content": 1000,
        "max_average": 400,
    },
]

VAAPI_X265 = {"api": "vaapi", "encoder": "hevc_vaapi", "device": "/dev/dri/renderD128",
              "pix": "p010", "bits": 10, "name": "Intel graphics"}
NVENC_AV1 = {"api": "nvenc", "encoder": "av1_nvenc", "device": "",
             "pix": "p010le", "bits": 10, "name": "NVIDIA graphics"}


# ---- 1. Built-in Keep quality preset & preset validation ----

def test_keep_quality_builtin_preset(potato):
    p = presets.find("x265-keep-quality")
    assert p is not None
    assert p["name"] == "x265 · Keep quality"
    assert p["builtin"] is True
    assert p["codec"] == "x265"
    assert p["crf"] == 18
    assert p["speed"] == "slow"
    assert p["height"] == 0
    assert p["audio"] == "keep"
    assert p["encoder"] == "cpu"
    assert p["tune"] == ""
    assert p["check_quality"] is True
    assert p["skip_low_bitrate"] is True
    assert p["keep_hdr10"] is True
    desc = presets.describe(p)
    assert "CPU only" in desc
    assert "quality check" in desc
    assert "keeps HDR10" in desc
    assert "skips low bitrate" in desc
    assert "slow" in desc

    # Every other built-in preset keeps low-bitrate skip and HDR10 passthrough off by default.
    for other in presets.BUILTIN:
        if other["id"] != "x265-keep-quality":
            assert other["skip_low_bitrate"] is False
            assert other["keep_hdr10"] is False
            assert "skips low bitrate" not in presets.describe(other)
            assert "keeps HDR10" not in presets.describe(other)


def test_preset_validate_new_fields_and_backwards_compat():
    # Legacy preset dict (without encoder/tune/check_quality/skip_low_bitrate) still validates cleanly.
    legacy = {"name": "Legacy", "codec": "x265", "crf": 24, "speed": "medium", "height": 0, "audio": "keep"}
    clean = presets.validate(legacy)
    assert clean["encoder"] == "auto"
    assert clean["tune"] == ""
    assert clean["check_quality"] is False
    assert clean["skip_low_bitrate"] is False

    # Full keep-quality custom preset with film grain and low-bitrate skip.
    grain = presets.validate({
        "name": "Film archival",
        "codec": "x265",
        "crf": "18",
        "speed": "slow",
        "height": "0",
        "audio": "keep",
        "encoder": "cpu",
        "tune": "grain",
        "check_quality": "1",
        "skip_low_bitrate": "1",
        "skip_same": "1",
    })
    assert grain["encoder"] == "cpu"
    assert grain["tune"] == "grain"
    assert grain["check_quality"] is True
    assert grain["skip_low_bitrate"] is True
    assert "film grain" in presets.describe(grain)
    assert "skips low bitrate" in presets.describe(grain)

    # Grain is silently cleared for AV1.
    av1 = presets.validate({"name": "AV1 test", "codec": "av1", "crf": 32, "speed": "7",
                            "encoder": "cpu", "tune": "grain"})
    assert av1["tune"] == ""

    # Grain + GPU only is rejected.
    with pytest.raises(ValueError, match="CPU"):
        presets.validate({"name": "Bad grain", "codec": "x265", "crf": 22, "speed": "medium",
                          "encoder": "gpu", "tune": "grain"})

    # Unknown encoder is rejected.
    with pytest.raises(ValueError, match="encoder"):
        presets.validate({"name": "Bad enc", "codec": "x265", "crf": 22, "encoder": "tpu"})


# ---- 2. Per-preset encoder resolution ----

def test_resolve_encoder_choices_and_quality_sensitivity(potato):
    caps = {"x265": VAAPI_X265, "av1": NVENC_AV1}

    # Built-in balanced (auto, CRF 26, medium) uses GPU when auto + chip available.
    balanced = presets.find("x265-balanced")
    hw, label = presets.resolve_encoder(balanced, "auto", caps)
    assert hw == VAAPI_X265
    assert "Intel graphics" in label

    # Global hardware off keeps balanced on CPU.
    hw, _ = presets.resolve_encoder(balanced, "off", caps)
    assert hw is None

    # Built-in keep quality (encoder="cpu") always uses CPU even when GPU exists.
    keepq = presets.find("x265-keep-quality")
    hw, label = presets.resolve_encoder(keepq, "auto", caps)
    assert hw is None
    assert "CPU only" in label

    # Pre-branch saved presets (no encoder, no check_quality, no tune) keep main's behaviour
    # and stay on the graphics chip with both VAAPI and NVENC.
    nvenc_x265 = {"api": "nvenc", "encoder": "hevc_nvenc", "device": "",
                  "pix": "p010le", "bits": 10, "name": "NVIDIA graphics"}
    qsv_x265 = {"api": "qsv", "encoder": "hevc_qsv", "device": "/dev/dri/renderD128",
                "pix": "p010le", "bits": 10, "name": "Intel QSV"}
    for legacy_raw in (
        {"name": "Saved CRF 20", "codec": "x265", "crf": 20, "speed": "medium"},
        {"name": "Saved Slow", "codec": "x265", "crf": 24, "speed": "slow"},
    ):
        legacy_p = presets.validate(legacy_raw)
        hw_vaapi, _ = presets.resolve_encoder(legacy_p, "auto", {"x265": VAAPI_X265})
        assert hw_vaapi == VAAPI_X265
        hw_nvenc, _ = presets.resolve_encoder(legacy_p, "auto", {"x265": nvenc_x265})
        assert hw_nvenc == nvenc_x265

    # Under auto, only check_quality or tune avoid VAAPI; NVENC and QSV are unaffected.
    for overrides in (
        {"crf": 24, "speed": "medium", "tune": "grain"},
        {"crf": 24, "speed": "medium", "check_quality": True},
    ):
        p = presets.validate({"name": "Sensitive", "codec": "x265", "encoder": "auto", **overrides})
        hw_vaapi, label = presets.resolve_encoder(p, "auto", {"x265": VAAPI_X265})
        assert hw_vaapi is None
        assert "VAAPI" in label
        hw_nvenc, _ = presets.resolve_encoder(p, "auto", {"x265": nvenc_x265})
        assert hw_nvenc == nvenc_x265
        hw_qsv, _ = presets.resolve_encoder(p, "auto", {"x265": qsv_x265})
        assert hw_qsv == qsv_x265

    # Explicit GPU only overrides VAAPI avoidance when GPU is available.
    forced_gpu = presets.validate({"name": "Force GPU", "codec": "x265", "crf": 18, "speed": "slow",
                                   "encoder": "gpu", "check_quality": True})
    hw, label = presets.resolve_encoder(forced_gpu, "auto", caps)
    assert hw == VAAPI_X265
    assert "GPU only" in label

    # GPU only fails clearly when global hardware is off or no chip supports the codec.
    with pytest.raises(ValueError, match="turned off"):
        presets.resolve_encoder(forced_gpu, "off", caps)
    with pytest.raises(ValueError, match="none can encode"):
        presets.resolve_encoder(forced_gpu, "auto", {"x265": None, "av1": NVENC_AV1})


# ---- 3. x265 param building & HDR10 passthrough / DV & HDR10+ skip ----

def test_x265_params_hdr10_from_frame_side_data():
    info = _make_info(
        width=3840, height=2160, pix_fmt="yuv420p10le",
        color_transfer="smpte2084", color_primaries="bt2020", color_space="bt2020nc",
        frame_side_data=SAMPLE_HDR10_FRAME_SIDE_DATA,
    )
    params = media.x265_params(info)
    assert "log-level=error" in params
    assert "colorprim=bt2020" in params
    assert "transfer=smpte2084" in params
    assert "colormatrix=bt2020nc" in params
    assert "hdr10=1" in params
    assert "hdr10-opt=1" in params
    assert "repeat-headers=1" in params
    assert "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)" in params
    assert "max-cll=1000,400" in params


def test_x265_params_unit_conversion_reduced_rationals_and_stream_side_data():
    # Reduced fractions like 17/25 (=34000/50000), 1000/1 (=10000000/10000), 1/200 (=50/10000)
    # stored in stream side_data_list instead of frame side_data_list.
    stream_sd = [
        {
            "side_data_type": "Mastering display metadata",
            "red_x": "17/25",
            "red_y": "8/25",
            "green_x": "53/200",
            "green_y": "69/100",
            "blue_x": "3/20",
            "blue_y": "3/50",
            "white_point_x": "3127/10000",
            "white_point_y": "329/1000",
            "min_luminance": "1/200",
            "max_luminance": "1000/1",
        },
        {
            "side_data_type": "Content light level metadata",
            "max_content": 4000,
            "max_average": 250,
        },
    ]
    info = _make_info(
        width=3840, height=2160, pix_fmt="yuv420p10le",
        color_transfer="smpte2084", color_primaries="bt2020", color_space="bt2020nc",
        stream_side_data=stream_sd,
    )
    params = media.x265_params(info)
    assert "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)" in params
    assert "max-cll=4000,250" in params


def test_command_keep_quality_hdr10_and_grain():
    info = _make_info(
        width=3840, height=2160, pix_fmt="yuv420p10le",
        color_transfer="smpte2084", color_primaries="bt2020", color_space="bt2020nc",
        frame_side_data=SAMPLE_HDR10_FRAME_SIDE_DATA,
    )
    opts = presets.validate({
        "name": "KeepQ Grain", "codec": "x265", "crf": 18, "speed": "slow",
        "encoder": "cpu", "tune": "grain", "check_quality": True, "keep_hdr10": True,
    })
    cmd = media.command(info, Path("/work/src.mkv"), Path("/work/out.mkv"), opts, hw=None)
    assert "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "libx265"
    assert cmd[cmd.index("-preset") + 1] == "slow"
    assert cmd[cmd.index("-crf") + 1] == "18"
    assert cmd[cmd.index("-tune") + 1] == "grain"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert cmd[cmd.index("-color_primaries") + 1] == "bt2020"
    assert cmd[cmd.index("-color_trc") + 1] == "smpte2084"
    assert cmd[cmd.index("-colorspace") + 1] == "bt2020nc"
    x265_arg = cmd[cmd.index("-x265-params") + 1]
    assert "hdr10=1" in x265_arg
    assert "master-display=G(13250,34500)" in x265_arg
    assert "max-cll=1000,400" in x265_arg


def test_hdr_skip_reasons(potato):
    keepq = presets.find("x265-keep-quality")
    balanced = presets.find("x265-balanced")
    av1 = presets.find("av1-balanced")

    # Plain HDR10 allowed on CPU x265 when keep_hdr10 is on (built-in Keep quality).
    hdr10 = _make_info(width=3840, height=2160, codec="hevc", color_transfer="smpte2084",
                       color_primaries="bt2020", color_space="bt2020nc",
                       frame_side_data=SAMPLE_HDR10_FRAME_SIDE_DATA)
    hdr10_h264 = _make_info(width=3840, height=2160, codec="h264", color_transfer="smpte2084",
                            color_primaries="bt2020", color_space="bt2020nc",
                            frame_side_data=SAMPLE_HDR10_FRAME_SIDE_DATA)
    assert keepq["keep_hdr10"] is True
    assert media.skip_reason(hdr10_h264, keepq, hw=None) is None

    # Existing presets (keep_hdr10=False, e.g. Balanced and 720p) skip HDR10 with main's exact
    # wording on machines both with and without a graphics chip.
    p720 = presets.find("x265-720p")
    legacy = presets.validate({"name": "Legacy", "codec": "x265", "crf": 24, "speed": "medium"})
    assert balanced["keep_hdr10"] is False
    assert p720["keep_hdr10"] is False
    assert legacy["keep_hdr10"] is False
    for existing in (balanced, p720, legacy):
        assert media.skip_reason(hdr10, existing, hw=None) == "It's HDR, which this would lose."
        assert media.skip_reason(hdr10, existing, hw=VAAPI_X265) == "It's HDR, which this would lose."
        assert media.skip_reason(hdr10_h264, existing, hw=None) == "It's HDR, which this would lose."
        assert media.skip_reason(hdr10_h264, existing, hw=VAAPI_X265) == "It's HDR, which this would lose."

    # HDR10 with keep_hdr10=True is still skipped on GPU path or AV1.
    keepq_gpu = {**keepq, "encoder": "gpu"}
    gpu_reason = media.skip_reason(hdr10_h264, keepq_gpu, hw=VAAPI_X265)
    assert gpu_reason and "HDR10" in gpu_reason and "graphics chip" in gpu_reason
    av1_hdr = {**av1, "keep_hdr10": True}
    av1_reason = media.skip_reason(hdr10_h264, av1_hdr, hw=None)
    assert av1_reason and "HDR10" in av1_reason

    # PQ (smpte2084) when first-frame probe fails must not be treated as plain HDR10.
    pq_no_frame = _make_info(width=3840, height=2160, color_transfer="smpte2084",
                             color_primaries="bt2020", color_space="bt2020nc")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(media, "probe_first_frame", lambda *a, **kw: None)
        probed = media.probe_hdr(Path("/work/pq.mkv"), pq_no_frame)
    assert media.skip_reason(probed, keepq, hw=None) == "Couldn't check whether it's HDR10+."

    # Dolby Vision skipped via side data (even with HDR10 base layer).
    dovi_sd = _make_info(
        color_transfer="smpte2084", color_primaries="bt2020", color_space="bt2020nc",
        stream_side_data=[{"side_data_type": "DOVI configuration record"}],
        frame_side_data=SAMPLE_HDR10_FRAME_SIDE_DATA,
    )
    reason = media.skip_reason(dovi_sd, keepq, hw=None)
    assert reason and "Dolby Vision" in reason

    # Dolby Vision skipped via codec tag (dvhe/dvh1).
    dovi_tag = _make_info(codec="hevc", codec_tag_string="dvh1", color_transfer="smpte2084")
    reason = media.skip_reason(dovi_tag, keepq, hw=None)
    assert reason and "Dolby Vision" in reason

    # HDR10+ skipped via frame dynamic metadata side data.
    hdr10plus = _make_info(
        color_transfer="smpte2084", color_primaries="bt2020", color_space="bt2020nc",
        frame_side_data=[
            *SAMPLE_HDR10_FRAME_SIDE_DATA,
            {"side_data_type": "HDR Dynamic Metadata SMPTE2094-40 (HDR10+)"},
        ],
    )
    reason = media.skip_reason(hdr10plus, keepq, hw=None)
    assert reason and "HDR10+" in reason

    # HLG HDR skipped.
    hlg = _make_info(color_transfer="arib-std-b67", color_primaries="bt2020", color_space="bt2020nc")
    reason = media.skip_reason(hlg, keepq, hw=None)
    assert reason and "HLG" in reason


# ---- 4. Low-bitrate skip & settings ----

def test_resolution_tiers_and_low_bitrate_skip(potato):
    assert media.resolution_tier({"width": 3840, "height": 2160}) == "2160p"
    assert media.resolution_tier({"width": 3840, "height": 1600}) == "2160p"  # CinemaScope 4K
    assert media.resolution_tier({"width": 1920, "height": 1080}) == "1080p"
    assert media.resolution_tier({"width": 1920, "height": 800}) == "1080p"   # CinemaScope 1080p
    assert media.resolution_tier({"width": 1280, "height": 720}) == "720p"
    assert media.resolution_tier({"width": 1280, "height": 536}) == "720p"    # CinemaScope 720p
    assert media.resolution_tier({"width": 640, "height": 360}) == "sd"

    floors = {"2160p": 8_000_000, "1080p": 3_000_000, "720p": 1_500_000, "sd": 500_000}
    keepq = presets.find("x265-keep-quality")

    # 1080p at 2.0 Mb/s -> skipped with clear reason.
    low_1080 = _make_info(width=1920, height=1080, video_bitrate=2_000_000)
    reason = media.skip_reason(low_1080, keepq, min_bitrates=floors)
    assert reason and "2.0 Mb/s" in reason and "1080p" in reason and "3.0 Mb/s" in reason

    # 1080p at 6.0 Mb/s -> not skipped.
    high_1080 = _make_info(width=1920, height=1080, video_bitrate=6_000_000)
    assert media.skip_reason(high_1080, keepq, min_bitrates=floors) is None

    # MKV without stream bit_rate reads tags.BPS.
    mkv_bps = _make_info(width=1920, height=800, video_bitrate=None, format_bitrate=5_000_000,
                         video_tags={"BPS-eng": "2200000"})
    reason = media.skip_reason(mkv_bps, keepq, min_bitrates=floors)
    assert reason and "2.2 Mb/s" in reason and "1080p" in reason

    # MKV without stream bit_rate or BPS falls back to format bitrate minus audio.
    mkv_fallback = _make_info(width=1280, height=720, video_bitrate=None,
                              format_bitrate=1_400_000, audio_bitrate=384_000)
    assert media.video_bitrate(mkv_fallback) == pytest.approx(1_016_000)
    reason = media.skip_reason(mkv_fallback, keepq, min_bitrates=floors)
    assert reason and "720p" in reason

    # Threshold 0 disables low-bitrate skip for that tier.
    assert media.skip_reason(low_1080, keepq, min_bitrates={**floors, "1080p": 0}) is None

    # Downscaling preset with skip_low_bitrate on (720p on a 1080p video) is not skipped for low bitrate.
    p720 = {**presets.find("x265-720p"), "skip_low_bitrate": True}
    assert media.skip_reason(low_1080, p720, min_bitrates=floors) is None

    # Existing built-in potato presets (skip_low_bitrate=False) are NOT skipped at low bitrate.
    balanced = presets.find("x265-balanced")
    assert media.skip_reason(low_1080, balanced, min_bitrates=floors) is None

    # An old saved user preset stored in DB without the skip_low_bitrate key defaults off and is NOT skipped.
    db.write_settings({
        presets.KEY: json.dumps([{
            "id": "c12345678", "name": "Old Custom", "codec": "x265", "crf": 24,
            "speed": "medium", "height": 0, "audio": "keep", "skip_same": True,
        }])
    })
    old_saved = presets.find("c12345678")
    assert old_saved is not None
    assert old_saved["skip_low_bitrate"] is False
    assert media.skip_reason(low_1080, old_saved, min_bitrates=floors) is None


def test_worker_low_bitrate_skip_per_preset(potato, monkeypatch):
    """End-to-end check: Keep quality skips low-bitrate clips, while Balanced and legacy saved presets do not."""
    src_file = potato.root / "low.mkv"
    src_bytes = b"0" * 100_000
    src_file.write_bytes(src_bytes)
    before = digest(src_file)

    low_info = _make_info(width=1920, height=1080, duration_s=10.0, video_bitrate=1_800_000)
    monkeypatch.setattr(media, "probe", lambda path, timeout=120: low_info)
    monkeypatch.setattr(media, "probe_hdr", lambda path, info, timeout=30: info)
    monkeypatch.setattr(media, "check_output", lambda s, o: None)
    monkeypatch.setattr(worker, "encode", lambda cmd, seconds, progress: Path(cmd[-1]).write_bytes(b"1" * 50_000))

    # Keep quality (skip_low_bitrate=True) skips before encoding.
    row_kq = potato.shrink("low.mkv", presets.find("x265-keep-quality"), min_saving=5)
    assert row_kq["status"] == "skipped"
    assert "bitrate" in row_kq["note"].lower()
    assert digest(src_file) == before

    # Legacy saved preset without skip_low_bitrate key is NOT skipped for low bitrate.
    db.write_settings({
        presets.KEY: json.dumps([{
            "id": "clegacy01", "name": "Legacy Saved", "codec": "x265", "crf": 26,
            "speed": "medium", "height": 0, "audio": "keep", "skip_same": True,
        }])
    })
    row_legacy = potato.shrink("low.mkv", presets.find("clegacy01"), min_saving=5)
    assert row_legacy["status"] == "done", row_legacy["note"]

    # Existing built-in x265-balanced is NOT skipped for low bitrate either.
    src_file2 = potato.root / "low2.mkv"
    src_file2.write_bytes(src_bytes)
    row_bal = potato.shrink("low2.mkv", presets.find("x265-balanced"), min_saving=5)
    assert row_bal["status"] == "done", row_bal["note"]


def test_settings_env_override_for_keep_quality_options(potato, monkeypatch):
    db.write_settings({"shrink_min_vmaf": "92", "shrink_min_bitrate_1080p": "4"})
    assert settings.get("shrink_min_vmaf") == 92
    assert settings.get("shrink_min_bitrate_1080p") == 4

    monkeypatch.setenv("POTATO_SHRINK_MIN_VMAF", "96")
    monkeypatch.setenv("POTATO_SHRINK_MIN_BITRATE_1080P", "2.5")
    entries = {e["option"].key: e for e in settings.current()}
    assert entries["shrink_min_vmaf"]["value"] == 96
    assert entries["shrink_min_vmaf"]["source"] == "env"
    assert entries["shrink_min_bitrate_1080p"]["value"] == 2.5
    assert entries["shrink_min_bitrate_1080p"]["source"] == "env"


# ---- 5. VMAF filtergraph, score parsing, and worker quality gate (mocked) ----

def test_vmaf_filtergraph_handles_resolution_and_fps_differences():
    ref = _make_info(width=1920, height=1080, fps="24000/1001")
    same = _make_info(width=1920, height=1080, fps="24000/1001")
    g_same = media.vmaf_filtergraph(ref, same, log_path=Path("/work/vmaf.json"), threads=4)
    assert "scale=" not in g_same
    assert "fps=" not in g_same
    assert "[0:v]setpts=PTS-STARTPTS[dist]" in g_same
    assert "[1:v]setpts=PTS-STARTPTS[ref]" in g_same
    assert "libvmaf=log_fmt=json:log_path=/work/vmaf.json:n_threads=4" in g_same

    downscaled_diff_fps = _make_info(width=1280, height=720, fps="30/1")
    g_diff = media.vmaf_filtergraph(ref, downscaled_diff_fps, log_path=Path("/work/vmaf.json"))
    assert "scale=1920:1080:flags=bicubic" in g_diff
    assert "fps=24000/1001" in g_diff


def test_parse_vmaf_score():
    payload = json.dumps({
        "pooled_metrics": {"vmaf": {"mean": 96.42, "min": 91.0, "max": 99.1}},
        "frames": [],
    })
    assert media.parse_vmaf_score(payload) == pytest.approx(96.42)

    frames_only = json.dumps({
        "frames": [{"metrics": {"vmaf": 94.0}}, {"metrics": {"vmaf": 96.0}}]
    })
    assert media.parse_vmaf_score(frames_only) == pytest.approx(95.0)

    stderr = "[Parsed_libvmaf_2 @ 0x1] VMAF score: 97.318421\n"
    assert media.parse_vmaf_score(stderr) == pytest.approx(97.318421)

    with pytest.raises(ValueError, match="VMAF"):
        media.parse_vmaf_score("no score here")

    # Non-finite and out-of-range scores are rejected.
    for bad in (
        '{"pooled_metrics": {"vmaf": {"mean": NaN}}}',
        '{"pooled_metrics": {"vmaf": {"mean": Infinity}}}',
        '{"pooled_metrics": {"vmaf": {"mean": -0.5}}}',
        '{"pooled_metrics": {"vmaf": {"mean": 100.5}}}',
        "VMAF score: 150.0\n",
    ):
        with pytest.raises(ValueError):
            media.parse_vmaf_score(bad)


def test_worker_nan_vmaf_score_keeps_original(potato, monkeypatch):
    src_file = potato.root / "nan_movie.mkv"
    src_bytes = b"0" * 100_000
    src_file.write_bytes(src_bytes)
    before = digest(src_file)

    fake_info = _make_info(width=1920, height=1080, duration_s=10.0, video_bitrate=10_000_000)
    monkeypatch.setattr(media, "probe", lambda path, timeout=120: fake_info)
    monkeypatch.setattr(media, "probe_hdr", lambda path, info, timeout=30: info)
    monkeypatch.setattr(media, "check_output", lambda s, o: None)
    monkeypatch.setattr(worker, "encode", lambda cmd, seconds, progress: Path(cmd[-1]).write_bytes(b"1" * 50_000))
    monkeypatch.setattr(media, "has_libvmaf", lambda: True)
    monkeypatch.setattr(worker, "_run_ffmpeg", lambda *a, **kw: '{"pooled_metrics": {"vmaf": {"mean": NaN}}}')

    row = potato.shrink("nan_movie.mkv", presets.find("x265-keep-quality"), min_saving=5)
    assert row["status"] == "failed"
    assert digest(src_file) == before
    assert not (potato.root / "nan_movie.mkv.old").exists()
    assert potato.leftovers() == []


def test_worker_vmaf_gate_keeps_original_below_threshold_and_replaces_above(potato, monkeypatch):
    src_file = potato.root / "movie.mkv"
    src_bytes = b"0" * 100_000
    src_file.write_bytes(src_bytes)
    before = digest(src_file)

    fake_info = _make_info(width=1920, height=1080, duration_s=10.0, video_bitrate=10_000_000)
    monkeypatch.setattr(media, "probe", lambda path, timeout=120: fake_info)
    monkeypatch.setattr(media, "probe_hdr", lambda path, info, timeout=30: info)
    monkeypatch.setattr(media, "check_output", lambda s, o: None)

    def fake_encode(cmd, seconds, progress):
        Path(cmd[-1]).write_bytes(b"1" * 50_000)

    monkeypatch.setattr(worker, "encode", fake_encode)

    keepq = presets.find("x265-keep-quality")
    real_check_quality = worker.check_quality

    # Case 1: VMAF 91.3 < 95 -> skipped, original preserved intact.
    monkeypatch.setattr(worker, "check_quality", lambda *a, **kw: (91.3, "VMAF", None))
    row = potato.shrink("movie.mkv", keepq, min_saving=5)
    assert row["status"] == "skipped"
    assert "91.3" in row["note"] and "95" in row["note"]
    assert digest(src_file) == before
    assert not (potato.root / "movie.mkv.old").exists()
    assert potato.leftovers() == []

    # Case 2: Neither libvmaf nor vmaf CLI available -> skipped, original preserved intact.
    monkeypatch.setattr(worker, "check_quality", real_check_quality)
    monkeypatch.setattr(media, "has_libvmaf", lambda: False)
    monkeypatch.setattr(media, "has_vmaf_cli", lambda: False)
    row_missing = potato.shrink("movie.mkv", keepq, min_saving=5)
    assert row_missing["status"] == "skipped"
    assert "neither" in row_missing["note"].lower()
    assert digest(src_file) == before
    assert not (potato.root / "movie.mkv.old").exists()
    assert potato.leftovers() == []

    # Case 3: VMAF 97.6 >= 95 -> replaced, original moved to movie.mkv.old.
    monkeypatch.setattr(worker, "check_quality", lambda *a, **kw: (97.6, "VMAF", None))
    row2 = potato.shrink("movie.mkv", keepq, min_saving=5)
    assert row2["status"] == "done"
    assert "VMAF 97.6" in row2["note"]
    assert src_file.read_bytes() == b"1" * 50_000
    assert digest(potato.root / "movie.mkv.old") == before
    assert potato.leftovers() == []


def test_vmaf_y4m_commands_and_fifo_cleanup_on_failure_and_timeout(tmp_path, monkeypatch):
    ref_info = _make_info(width=1920, height=1080, pix_fmt="yuv420p10le", fps="24000/1001")
    dist_info = _make_info(width=1280, height=720, pix_fmt="yuv420p10le", fps="30/1")
    ref_cmd, dist_cmd, vmaf_cmd = media.vmaf_y4m_commands(
        tmp_path / "src.mkv", tmp_path / "out.mkv", ref_info, dist_info,
        tmp_path / "ref.y4m", tmp_path / "dist.y4m", tmp_path / "vmaf.json", threads=4,
    )
    assert "yuv420p10le" in ref_cmd
    assert "yuv420p10le" in dist_cmd
    assert any("scale=1920:1080:flags=bicubic" in arg for arg in dist_cmd)
    assert any("fps=24000/1001" in arg for arg in dist_cmd)
    assert vmaf_cmd[:5] == ["vmaf", "--reference", str(tmp_path / "ref.y4m"),
                            "--distorted", str(tmp_path / "dist.y4m")]
    assert "--model" in vmaf_cmd and "version=vmaf_v0.6.1" in vmaf_cmd
    assert "--threads" in vmaf_cmd and "4" in vmaf_cmd

    # Simulate failure and timeout in _run_vmaf_cli and confirm FIFOs + temp log are removed.
    jobdir = tmp_path / "job"
    jobdir.mkdir()
    progress = worker.ShrinkProgress(1)
    monkeypatch.setattr(progress, "update", lambda *a, **kw: None)

    class DummyProc:
        def __init__(self, rc, hang=False):
            self._rc = rc
            self._hang = hang
            self.returncode = None if hang else rc
            self.stdout = iter(())
            self.stderr = iter(("boom\n",)) if rc else iter(())
            self.killed = False

        def poll(self):
            return None if self._hang and not self.killed else self._rc

        def terminate(self):
            self.killed = True
            self.returncode = -15

        def kill(self):
            self.killed = True
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    # Failure cleans up FIFOs
    procs = [DummyProc(0), DummyProc(0), DummyProc(1)]
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: procs.pop(0))
    with pytest.raises(ValueError, match="vmaf stopped: boom"):
        worker._run_vmaf_cli(tmp_path / "src.mkv", tmp_path / "out.mkv", ref_info, dist_info,
                             jobdir, 10.0, progress, threads=2)
    assert list(jobdir.iterdir()) == []

    # Timeout terminates processes and cleans up FIFOs
    hanging = [DummyProc(0, hang=True), DummyProc(0, hang=True), DummyProc(0, hang=True)]
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: hanging.pop(0))
    with pytest.raises(ValueError, match="timed out"):
        worker._run_vmaf_cli(tmp_path / "src.mkv", tmp_path / "out.mkv", ref_info, dist_info,
                             jobdir, 10.0, progress, threads=2, timeout=-1.0)
    assert list(jobdir.iterdir()) == []

    # When ref/dist ffmpeg fails and we stop vmaf (-15), report the ffmpeg error, not -15.
    class FfmpegFailsProc(DummyProc):
        def __init__(self, rc, err_line="", hang=False):
            super().__init__(rc, hang=hang)
            self.stderr = iter((err_line + "\n",)) if err_line else iter(())

    ref_fails = [
        FfmpegFailsProc(1, "invalid reference stream"),
        FfmpegFailsProc(0, hang=True),
        FfmpegFailsProc(0, hang=True),
    ]
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **kw: ref_fails.pop(0))
    with pytest.raises(ValueError, match="ffmpeg \\(reference\\) stopped: invalid reference stream"):
        worker._run_vmaf_cli(tmp_path / "src.mkv", tmp_path / "out.mkv", ref_info, dist_info,
                             jobdir, 10.0, progress, threads=2)
    assert list(jobdir.iterdir()) == []


def test_is_jobdir_protects_user_files_without_marker(potato):
    # Without potato's marker, a folder holding ref/dist/vmaf files is NOT treated as potato's.
    user_dir = potato.work / "potato-99-user"
    user_dir.mkdir()
    (user_dir / "ref.y4m").write_bytes(b"user data")
    (user_dir / "vmaf.json").write_bytes(b"{}")
    assert worker.is_jobdir(user_dir) is False

    # With potato's marker, potato's own VMAF temp files are recognised and cleaned on recovery.
    job_dir = potato.work / "potato-100-abc"
    job_dir.mkdir()
    (job_dir / ".potato-job").write_bytes(b"")
    (job_dir / "source.mkv").write_bytes(b"src")
    (job_dir / "new.mkv").write_bytes(b"new")
    (job_dir / "ref.y4m").write_bytes(b"")
    (job_dir / "dist.y4m").write_bytes(b"")
    (job_dir / "vmaf.json").write_bytes(b"{}")
    assert worker.is_jobdir(job_dir) is True

    worker.recover_shrinks()
    assert user_dir.exists()
    assert (user_dir / "ref.y4m").read_bytes() == b"user data"
    assert not job_dir.exists()


def test_libvmaf_path_enforces_timeout(tmp_path, monkeypatch):
    progress = worker.ShrinkProgress(1)
    monkeypatch.setattr(progress, "update", lambda *a, **kw: None)
    with pytest.raises(ValueError, match="timed out"):
        worker._run_ffmpeg(["python3", "-c", "import time; time.sleep(5)"], 10.0, progress,
                           "verifying", timeout=0.1)


def test_worker_gpu_only_does_not_fallback_to_cpu(potato, monkeypatch):
    monkeypatch.setenv("POTATO_SHRINK_HARDWARE", "auto")
    monkeypatch.setattr(worker.hardware, "load", lambda: {"x265": VAAPI_X265, "av1": None})

    src_file = potato.root / "clip.mkv"
    src_file.write_bytes(b"0" * 100_000)
    fake_info = _make_info(width=1920, height=1080, duration_s=10.0, video_bitrate=10_000_000)
    monkeypatch.setattr(media, "probe", lambda path, timeout=120: fake_info)
    monkeypatch.setattr(media, "probe_hdr", lambda path, info, timeout=30: info)

    calls = []

    def fail_encode(cmd, seconds, progress):
        calls.append(cmd)
        raise ValueError("vaapi failed")

    monkeypatch.setattr(worker, "encode", fail_encode)

    gpu_preset = presets.validate({"name": "GPU test", "codec": "x265", "crf": 24,
                                   "speed": "medium", "encoder": "gpu"})
    row = potato.shrink("clip.mkv", gpu_preset, min_saving=5)

    assert len(calls) == 1  # no silent CPU retry
    assert row["status"] == "failed"
    assert "vaapi failed" in row["note"]
    assert potato.leftovers() == []


# ---- 6. Real ffmpeg tiny-clip integration tests ----

@pytest.mark.skipif(not FFMPEG or not FFPROBE, reason="ffmpeg/ffprobe not installed")
def test_real_hdr10_clip_roundtrip_preserves_side_data(potato, tmp_path):
    src = tmp_path / "hdr10_src.mkv"
    out = tmp_path / "hdr10_out.mkv"

    # Generate a tiny 10-bit HDR10-tagged clip with mastering-display and MaxCLL side data.
    ff(
        "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24:duration=1",
        "-c:v", "libx265", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p10le",
        "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
        "-x265-params", (
            "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
            "hdr10=1:hdr10-opt=1:repeat-headers=1:"
            "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):"
            "max-cll=1000,400"
        ),
        str(src),
    )

    # Probe via media.probe_hdr and re-encode with our keep-quality command builder (ultrafast for test speed).
    info = media.probe_hdr(src, media.probe(src))
    assert media.hdr_kind(media.main_video(info), info) == "HDR10"

    opts = {**presets.find("x265-keep-quality"), "speed": "ultrafast", "skip_same": False}
    assert media.skip_reason(info, opts, hw=None) is None

    enc_cmd = media.command(info, src, out, opts, hw=None)
    subprocess.run(enc_cmd, check=True, stdout=subprocess.DEVNULL)

    # Verify the re-encoded output kept 10-bit HDR10 colour tags, mastering-display and MaxCLL.
    out_info = media.probe_hdr(out, media.probe(out))
    out_v = media.main_video(out_info)
    assert out_v["pix_fmt"] == "yuv420p10le"
    assert out_v["color_primaries"] == "bt2020"
    assert out_v["color_transfer"] == "smpte2084"
    assert out_v["color_space"] == "bt2020nc"

    meta = media.hdr10_metadata(out_info)
    assert meta is not None
    assert meta["master_display"] == "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)"
    assert meta["max_cll"] == "1000,400"


@pytest.mark.skipif(not media.has_libvmaf(), reason="local ffmpeg lacks libvmaf")
def test_real_libvmaf_tiny_clip_gate(tmp_path):
    ref = tmp_path / "ref.mkv"
    good = tmp_path / "good.mkv"
    bad = tmp_path / "bad.mkv"

    ff("-f", "lavfi", "-i", "mandelbrot=size=320x180:rate=24", "-t", "1",
       "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-pix_fmt", "yuv420p", str(ref))
    ff("-i", str(ref), "-c:v", "libx265", "-preset", "medium", "-crf", "16",
       "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error", str(good))
    ff("-i", str(ref), "-c:v", "libx265", "-preset", "ultrafast", "-crf", "48",
       "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error", str(bad))

    ref_info = media.probe(ref)
    good_log = tmp_path / "good_vmaf.json"
    bad_log = tmp_path / "bad_vmaf.json"

    subprocess.run(media.vmaf_command(ref, good, ref_info, media.probe(good), good_log, threads=2),
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(media.vmaf_command(ref, bad, ref_info, media.probe(bad), bad_log, threads=2),
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    good_score = media.parse_vmaf_score(good_log.read_text(encoding="utf-8"))
    bad_score = media.parse_vmaf_score(bad_log.read_text(encoding="utf-8"))
    assert good_score >= 95.0
    assert bad_score < 85.0
    assert good_score > bad_score


def test_flask_preset_editor_and_options_endpoints(potato, monkeypatch):
    monkeypatch.setenv("POTATO_DEV", "1")
    import app as potato_app
    monkeypatch.setattr(potato_app, "DEV", True)
    monkeypatch.setattr(potato_app, "ROOT", potato.root)
    monkeypatch.setattr(potato_app.volumes, "mounts", lambda: set())
    monkeypatch.setattr(potato_app, "on_read_only_mount", lambda p: False)

    client = potato_app.app.test_client()
    hdrs = {"X-Requested-With": "XMLHttpRequest"}

    # Index renders preset editor controls and keep-quality options cleanly.
    res = client.get("/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "x265 · Keep quality" in html
    assert 'name="encoder"' in html
    assert 'name="tune"' in html
    assert 'name="keep_hdr10"' in html
    assert 'name="check_quality"' in html
    assert 'name="skip_low_bitrate"' in html
    assert 'name="shrink_min_vmaf"' in html
    assert 'name="shrink_min_bitrate_1080p"' in html

    # Saving a custom keep-quality preset via /presets succeeds and persists fields.
    res = client.post("/presets", headers=hdrs, data={
        "name": "My Grain KeepQ",
        "codec": "x265",
        "crf": "18",
        "speed": "slow",
        "height": "0",
        "audio": "keep",
        "encoder": "cpu",
        "tune": "grain",
        "keep_hdr10": "1",
        "check_quality": "1",
        "skip_low_bitrate": "1",
        "skip_same": "1",
    })
    assert res.status_code == 200
    body = res.get_json()
    assert body["ok"] is True
    saved = next(p for p in body["presets"] if p["name"] == "My Grain KeepQ")
    assert saved["encoder"] == "cpu"
    assert saved["tune"] == "grain"
    assert saved["keep_hdr10"] is True
    assert saved["check_quality"] is True
    assert saved["skip_low_bitrate"] is True

    # Saving invalid grain + GPU combination returns 400.
    bad = client.post("/presets", headers=hdrs, data={
        "name": "Bad Grain GPU",
        "codec": "x265",
        "crf": "20",
        "speed": "medium",
        "height": "0",
        "audio": "keep",
        "encoder": "gpu",
        "tune": "grain",
        "check_quality": "0",
        "skip_same": "1",
    })
    assert bad.status_code == 400
    assert bad.get_json()["ok"] is False

    # Saving VMAF and bitrate options works, and env-locked option is ignored.
    monkeypatch.setenv("POTATO_SHRINK_MIN_VMAF", "97")
    opt_res = client.post("/options", headers=hdrs, data={
        "shrink_min_vmaf": "80",
        "shrink_min_bitrate_1080p": "4.5",
    })
    assert opt_res.status_code == 200
    assert settings.get("shrink_min_vmaf") == 97
    assert settings.get("shrink_min_bitrate_1080p") == 4.5

