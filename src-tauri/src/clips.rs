use std::{
    collections::HashMap,
    fs,
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    process::Stdio,
    sync::atomic::{AtomicU64, Ordering},
    sync::{Arc, Mutex as StdMutex, OnceLock},
    thread,
};

use serde::Deserialize;
use serde_json::{json, Value};
use tauri::{Emitter, Manager};
use tauri::async_runtime::Mutex as AsyncMutex;
use tokio::process::{Child as AsyncChild, Command as AsyncCommand};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader as AsyncBufReader};

use crate::{
    app_root, apply_python_env, apply_python_env_async, canonical_input_path, clear_child_pid,
    clip_cli_path, cmd, content_fingerprint, emit_conversion_progress, ensure_tool, ffmpeg_listing,
    find_tool, kill_child_pid, log_error, log_info, log_warn, probe_duration,
    probe_has_audio_stream, probe_media_summary, python_exe_checked, run_ffmpeg_with_progress,
    sanitize_path_segment,
    serialize_clip_preview_done, short_stable_id, store_child_pid, truncate_log_text,
    append_app_log, MediaSummary, CLIP_CANCEL_REQUESTED, CLIP_CHILD_PID, CLIP_SERVER,
    PREVIEW_MERGE_CHILD_PID, PROXY_BUILD_LOCK, PROXY_CHILD_PID, ConversionDone,
    H264_NVENC_AVAILABLE,
};

#[derive(Deserialize)]
pub(crate) struct ExportClip {
    pub source: String,
    pub start: f64,
    pub end: f64,
    pub fps: Option<f64>,
}

fn preset_extension(preset: &str) -> &'static str {
    match preset {
        "prores-lt" | "prores-hq" | "gpu-intra" => "mov",
        "h264-cpu" | "h264-10bit-cpu" | "hevc-cpu" | "h264-nvenc" | "h264-10bit-nvenc" | "av1-nvenc" => "mp4",
        // Stream-copy presets: container must tolerate arbitrary source codecs
        // (10-bit HEVC, AV1, exotic profiles) without re-muxing limits. MKV is
        // the robust choice - MP4/MOV reject several codecs on -c copy.
        // Smart cut narrows this per-source, see smart_cut_extension().
        "lossless-cut" | "smart-cut" => "mkv",
        _ => "mov",
    }
}

// Containers whose audio is, by definition, already legal in MP4: it is sitting
// in an MP4-family file right now, so it can be copied straight back into one.
fn is_mp4_family(path: &Path) -> bool {
    matches!(
        lowercase_extension(path).as_deref(),
        Some("mp4" | "m4v" | "mov")
    )
}

// Smart cut keeps the source's container instead of always writing MKV.
//
// It can, where lossless-cut cannot, because smart cut already refuses anything
// that is not H.264/HEVC at 8 or 10 bit - both native to MP4. The decision is
// made from the file NAME rather than a probe on purpose: the output path is
// chosen before the source is opened, and the UI predicts the same name in
// advance, so both need an answer without touching the file. An MP4/MOV source
// is safe by construction (its audio already lives in an MP4). Anything else -
// MKV with FLAC/DTS/PCM, WebM, unknown - keeps today's MKV behavior, because
// ffmpeg's MP4 muxer accepts those audio codecs WITHOUT error and produces
// files players then refuse; there is no failure to fall back on.
fn smart_cut_extension(sources: &[PathBuf]) -> &'static str {
    if !sources.is_empty() && sources.iter().all(|path| is_mp4_family(path)) {
        "mp4"
    } else {
        "mkv"
    }
}

// Extension for an export, given the sources it is built from. Only smart cut
// varies by source; every other preset is fixed by the preset alone.
fn preset_extension_for(preset: &str, sources: &[PathBuf]) -> &'static str {
    if preset == "smart-cut" {
        smart_cut_extension(sources)
    } else {
        preset_extension(preset)
    }
}

// HEVC in MP4 defaults to the `hev1` brand, which QuickTime/Final Cut (and some
// Premiere builds) refuse to open - same bitstream, unacceptable label. `hvc1`
// is the tag they accept; it is metadata only, applied on a stream copy, and
// meaningless outside MP4. H.264 needs nothing (it gets `avc1` already).
fn mp4_codec_tag_args(target: &Path, codec: &str) -> Vec<String> {
    if is_mp4_family(target) && codec.trim() == "hevc" {
        vec!["-tag:v".to_string(), "hvc1".to_string()]
    } else {
        Vec::new()
    }
}

// Timescale used when the source's own cannot be read.
const SMART_CUT_FALLBACK_TIMESCALE: u32 = 90_000;

// The MP4 video timescale (ticks per second) a source's video uses, from its
// ffprobe time_base ("1/24000" -> 24000). Raised the way the MP4 muxer raises
// a coarse one (doubled until at least 10000), so a plain copy would have
// picked the same value. None when the time base is not 1/N.
fn mp4_video_timescale(time_base: &str) -> Option<u32> {
    let (num, den) = time_base.trim().split_once('/')?;
    let (num, mut den): (u64, u64) = (num.trim().parse().ok()?, den.trim().parse().ok()?);
    if num != 1 || den == 0 {
        return None;
    }
    while den < 10_000 {
        den *= 2;
    }
    u32::try_from(den).ok()
}

// Every MP4 smart cut writes (each piece, each merge segment, the joined file)
// is given the same video timescale. The join step reads every piece's
// timestamps as if they were counted in the FIRST piece's units, so a piece
// copied from the source (counted in, say, 1/24000 s) followed by one built
// from re-encoded parts (1/90000 s) played 3.75 times too slowly: a 12 s merge
// came out at 40 s and more. MKV always counts in milliseconds, so it needs
// nothing.
fn mp4_timescale_args(target: &Path, timescale: u32) -> Vec<String> {
    if is_mp4_family(target) {
        vec!["-video_track_timescale".to_string(), timescale.to_string()]
    } else {
        Vec::new()
    }
}

const VIDEO_PRESETS: &[&str] = &[
    "gpu-intra",
    "prores-lt",
    "prores-hq",
    "h264-nvenc",
    "h264-10bit-nvenc",
    "av1-nvenc",
    "h264-cpu",
    "h264-10bit-cpu",
    "hevc-cpu",
    "lossless-cut",
    "smart-cut",
];

const VIDEO_PRESET_ERROR: &str = "Video preset must be gpu-intra, prores-lt, prores-hq, h264-nvenc, h264-10bit-nvenc, av1-nvenc, h264-cpu, h264-10bit-cpu, hevc-cpu, lossless-cut, or smart-cut";

// Source color metadata read off the input stream with ffprobe. We TAG these
// onto every re-encode output (no pixel conversion) so downstream players /
// NLEs stop guessing range + matrix and crushing or washing the blacks.
#[derive(Clone, Default)]
struct ColorMetadata {
    primaries: Option<String>,
    transfer: Option<String>,
    matrix: Option<String>,
    range: Option<String>,
}

fn ffprobe_color_field(value: Option<&str>) -> Option<String> {
    let trimmed = value?.trim();
    if trimmed.is_empty() || trimmed == "unknown" || trimmed == "N/A" || trimmed == "reserved" {
        return None;
    }
    Some(trimmed.to_string())
}

// Probe color_primaries / color_transfer / color_space (matrix) / color_range
// off the first video stream. Anything missing falls back to the BT.709
// limited-range default (the anime Blu-ray standard) so the output is always
// fully tagged rather than left unlabeled.
fn probe_color_metadata(ffprobe: &Path, input: &Path) -> ColorMetadata {
    let output = cmd(ffprobe)
        .arg("-v").arg("error")
        .arg("-select_streams").arg("v:0")
        .arg("-show_entries")
        .arg("stream=color_primaries,color_transfer,color_space,color_range")
        .arg("-of").arg("default=noprint_wrappers=1:nokey=0")
        .arg(input)
        .output();

    let mut meta = ColorMetadata::default();
    if let Ok(out) = output {
        if out.status.success() {
            let text = String::from_utf8_lossy(&out.stdout);
            for line in text.lines() {
                let Some((key, value)) = line.split_once('=') else { continue };
                match key.trim() {
                    "color_primaries" => meta.primaries = ffprobe_color_field(Some(value)),
                    "color_transfer" => meta.transfer = ffprobe_color_field(Some(value)),
                    "color_space" => meta.matrix = ffprobe_color_field(Some(value)),
                    "color_range" => meta.range = ffprobe_color_field(Some(value)),
                    _ => {}
                }
            }
        }
    }
    meta
}

// Resolve the four color fields to concrete values, defaulting untagged
// sources to BT.709 limited (tv) - the anime BD standard. Returned as
// (primaries, transfer, matrix, range) where range is normalized to tv/pc.
fn resolved_color(meta: &ColorMetadata) -> (String, String, String, &'static str) {
    let primaries = meta.primaries.clone().unwrap_or_else(|| "bt709".to_string());
    let transfer = meta.transfer.clone().unwrap_or_else(|| "bt709".to_string());
    let matrix = meta.matrix.clone().unwrap_or_else(|| "bt709".to_string());
    let range = match meta.range.as_deref() {
        Some("pc") | Some("full") | Some("jpeg") => "pc",
        // tv / limited / mpeg / unknown all map to limited range.
        _ => "tv",
    };
    (primaries, transfer, matrix, range)
}

// Build the output-side color TAG flags. These label the bitstream; they do
// not run any zscale/colorspace pixel conversion. NOTE: on their own these
// flags are not enough - ffmpeg only writes color_primaries / color_trc into
// the encoder VUI when the *frames* carry those properties, so a matching
// setparams filter (see setparams_filter) must run on the video too. We emit
// both: the filter stamps the frame metadata, these flags stamp the muxer.
fn color_tag_args(meta: &ColorMetadata) -> Vec<String> {
    let (primaries, transfer, matrix, range) = resolved_color(meta);
    vec![
        "-color_primaries".to_string(),
        primaries,
        "-color_trc".to_string(),
        transfer,
        "-colorspace".to_string(),
        matrix,
        "-color_range".to_string(),
        range.to_string(),
    ]
}

// The setparams filter that stamps the resolved color metadata onto the
// frames. Required alongside color_tag_args so color_primaries / color_trc
// actually reach the encoder VUI (passing the -color_* output flags alone
// leaves primaries + transfer "unknown" in the bitstream). Pixel data is
// untouched - setparams only labels.
fn setparams_filter(meta: &ColorMetadata) -> String {
    let (primaries, transfer, matrix, range) = resolved_color(meta);
    format!(
        "setparams=color_primaries={primaries}:color_trc={transfer}:colorspace={matrix}:range={range}"
    )
}

static SOURCE_PROXY_REQUEST_SEQUENCE: AtomicU64 = AtomicU64::new(0);

fn generated_source_proxy_request_id() -> String {
    format!(
        "proxy-{}-{}",
        std::process::id(),
        SOURCE_PROXY_REQUEST_SEQUENCE.fetch_add(1, Ordering::Relaxed) + 1,
    )
}

// Clip outputs must carry only the streams the editor selected. Chapter
// metadata is independent of stream mapping, so it needs its own explicit
// opt-out or a MOV/MP4 muxer can recreate an episode-length data track.
fn append_clip_stream_maps(args: &mut Vec<String>, streams: &[&str]) {
    for stream in streams {
        args.push("-map".to_string());
        args.push((*stream).to_string());
    }
    args.extend(["-map_chapters".to_string(), "-1".to_string()]);
}

#[tauri::command]
pub(crate) async fn clip_export(
    window: tauri::Window,
    clips: Vec<ExportClip>,
    output_dir: String,
    preset: String,
    quality_value: Option<i32>,
    rate_mode: Option<String>,
    bitrate_mbps: Option<f64>,
) -> Result<String, String> {
    if !VIDEO_PRESETS.contains(&preset.as_str()) {
        return Err(VIDEO_PRESET_ERROR.to_string());
    }
    log_info(
        "clip.export.start",
        "Starting clip export",
        json!({ "clipCount": clips.len(), "outputDir": &output_dir, "preset": &preset, "qualityValue": quality_value, "rateMode": &rate_mode, "bitrateMbps": bitrate_mbps }),
    );
    let log_clip_count = clips.len();
    let log_output_dir = output_dir.clone();
    let log_preset = preset.clone();
    let log_rate_mode = rate_mode.clone();
    let result = tauri::async_runtime::spawn_blocking(move || {
        run_clip_export(window, clips, output_dir, preset, quality_value, rate_mode, bitrate_mbps)
    })
    .await
    .map_err(|error| error.to_string())?;
    match &result {
        Ok(payload) => log_info(
            "clip.export.complete",
            "Clip export completed",
            json!({ "clipCount": log_clip_count, "outputDir": log_output_dir, "preset": log_preset, "qualityValue": quality_value, "rateMode": log_rate_mode, "bitrateMbps": bitrate_mbps, "result": payload }),
        ),
        Err(error) => log_error(
            "clip.export.error",
            "Clip export failed",
            json!({ "clipCount": log_clip_count, "outputDir": log_output_dir, "preset": log_preset, "qualityValue": quality_value, "rateMode": log_rate_mode, "bitrateMbps": bitrate_mbps, "error": error }),
        ),
    }
    result
}

fn clamp_quality(quality: Option<i32>, min: i32, max: i32, default: i32) -> i32 {
    match quality {
        Some(value) => value.clamp(min, max),
        None => default,
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RateMode {
    Quality,
    Vbr,
    Cbr,
}

fn parse_rate_mode(value: Option<&str>) -> Result<RateMode, String> {
    match value.unwrap_or("quality") {
        "quality" => Ok(RateMode::Quality),
        "vbr" | "bitrate" => Ok(RateMode::Vbr),
        "cbr" => Ok(RateMode::Cbr),
        _ => Err("Rate control must be quality, vbr, or cbr.".to_string()),
    }
}

fn bitrate_arg(value: Option<f64>) -> Result<String, String> {
    let bitrate = value.unwrap_or(20.0);
    if !bitrate.is_finite() || bitrate <= 0.0 {
        return Err("Target bitrate must be greater than 0 Mbps.".to_string());
    }
    Ok(format!("{bitrate}M"))
}

fn buffer_arg(value: Option<f64>) -> Result<String, String> {
    let bitrate = value.unwrap_or(20.0);
    if !bitrate.is_finite() || bitrate <= 0.0 {
        return Err("Target bitrate must be greater than 0 Mbps.".to_string());
    }
    Ok(format!("{}M", bitrate * 2.0))
}

/// NVENC family rate-control block.
fn nvenc_rate_args(
    rate_mode: Option<&str>,
    quality: i32,
    quality_flag: &str,
    bitrate_mbps: Option<f64>,
    cbr_padding: bool,
) -> Result<Vec<String>, String> {
    match parse_rate_mode(rate_mode)? {
        RateMode::Quality => Ok(vec![
            "-rc".to_string(), "constqp".to_string(),
            quality_flag.to_string(), quality.to_string(),
        ]),
        RateMode::Vbr => Ok(vec![
            "-rc".to_string(), "vbr".to_string(),
            "-b:v".to_string(), bitrate_arg(bitrate_mbps)?,
        ]),
        RateMode::Cbr => {
            let bitrate = bitrate_arg(bitrate_mbps)?;
            let mut args = vec![
                "-rc".to_string(), "cbr".to_string(),
                "-b:v".to_string(), bitrate.clone(),
                "-minrate".to_string(), bitrate.clone(),
                "-maxrate".to_string(), bitrate,
                "-bufsize".to_string(), buffer_arg(bitrate_mbps)?,
            ];
            if cbr_padding {
                args.extend(["-cbr_padding".to_string(), "1".to_string()]);
            }
            Ok(args)
        }
    }
}

/// libx264 / libx265 rate-control block.
fn x26x_rate_args(
    rate_mode: Option<&str>,
    quality: i32,
    bitrate_mbps: Option<f64>,
    cbr_params: Option<(&str, &str)>,
) -> Result<Vec<String>, String> {
    match parse_rate_mode(rate_mode)? {
        RateMode::Quality => Ok(vec!["-crf".to_string(), quality.to_string()]),
        RateMode::Vbr => Ok(vec![
            "-b:v".to_string(), bitrate_arg(bitrate_mbps)?,
        ]),
        RateMode::Cbr => {
            let bitrate = bitrate_arg(bitrate_mbps)?;
            let mut args = vec![
                "-b:v".to_string(), bitrate.clone(),
                "-minrate".to_string(), bitrate.clone(),
                "-maxrate".to_string(), bitrate,
                "-bufsize".to_string(), buffer_arg(bitrate_mbps)?,
            ];
            if let Some((flag, value)) = cbr_params {
                args.extend([flag.to_string(), value.to_string()]);
            }
            Ok(args)
        }
    }
}

// Direct High 10 H.264 presets. Quality 0 is deliberately accepted. VBR and
// CBR accept any positive Mbps target and add no hidden maximum ceiling.
fn h264_10bit_nvenc_video_args(
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    let qp = clamp_quality(quality, 0, 28, 18);
    let mut args = vec![
        "-c:v".to_string(), "h264_nvenc".to_string(),
        "-preset".to_string(), "p7".to_string(),
    ];
    args.extend(nvenc_rate_args(rate_mode, qp, "-qp", bitrate_mbps, true)?);
    args.extend([
        "-profile:v".to_string(), "high10".to_string(),
        "-highbitdepth".to_string(), "1".to_string(),
        "-pix_fmt".to_string(), "p010le".to_string(),
        "-spatial-aq".to_string(), "1".to_string(),
        "-temporal-aq".to_string(), "1".to_string(),
        "-movflags".to_string(), "+faststart".to_string(),
    ]);
    Ok(args)
}

fn h264_10bit_cpu_video_args(
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    let crf = clamp_quality(quality, 0, 28, 18);
    let mut args = vec![
        "-c:v".to_string(), "libx264".to_string(),
        "-preset".to_string(), "slow".to_string(),
    ];
    args.extend(x26x_rate_args(
        rate_mode,
        crf,
        bitrate_mbps,
        Some(("-x264-params", "nal-hrd=cbr")),
    )?);
    args.extend([
        "-profile:v".to_string(), "high10".to_string(),
        "-pix_fmt".to_string(), "yuv420p10le".to_string(),
        "-movflags".to_string(), "+faststart".to_string(),
    ]);
    Ok(args)
}

fn gpu_intra_video_args(
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    let qp = clamp_quality(quality, 10, 28, 16);
    let mut args = vec![
        "-c:v".to_string(), "hevc_nvenc".to_string(),
        "-preset".to_string(), "p1".to_string(),
    ];
    args.extend(nvenc_rate_args(rate_mode, qp, "-qp", bitrate_mbps, true)?);
    args.extend([
        "-g".to_string(), "1".to_string(),
        "-bf".to_string(), "0".to_string(),
        "-profile:v".to_string(), "main10".to_string(),
        "-highbitdepth".to_string(), "1".to_string(),
    ]);
    Ok(args)
}

fn h264_nvenc_video_args(
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    let cq = clamp_quality(quality, 14, 28, 18);
    let mut args = vec![
        "-c:v".to_string(), "h264_nvenc".to_string(),
        "-preset".to_string(), "p4".to_string(),
    ];
    args.extend(nvenc_rate_args(rate_mode, cq, "-cq", bitrate_mbps, true)?);
    args.extend([
        "-spatial-aq".to_string(), "1".to_string(),
        "-temporal-aq".to_string(), "1".to_string(),
        "-movflags".to_string(), "+faststart".to_string(),
    ]);
    Ok(args)
}

fn av1_nvenc_video_args(
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    let cq = clamp_quality(quality, 18, 34, 24);
    let mut args = vec![
        "-c:v".to_string(), "av1_nvenc".to_string(),
        "-preset".to_string(), "p4".to_string(),
    ];
    args.extend(nvenc_rate_args(rate_mode, cq, "-cq", bitrate_mbps, true)?);
    args.extend([
        "-spatial-aq".to_string(), "1".to_string(),
        "-temporal-aq".to_string(), "1".to_string(),
        "-movflags".to_string(), "+faststart".to_string(),
    ]);
    Ok(args)
}

fn h264_cpu_video_args(
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    let crf = clamp_quality(quality, 14, 28, 18);
    let mut args = vec![
        "-c:v".to_string(), "libx264".to_string(),
        "-preset".to_string(), "slow".to_string(),
    ];
    args.extend(x26x_rate_args(
        rate_mode,
        crf,
        bitrate_mbps,
        Some(("-x264-params", "nal-hrd=cbr")),
    )?);
    args.extend(["-movflags".to_string(), "+faststart".to_string()]);
    Ok(args)
}

fn hevc_cpu_video_args(
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    let crf = clamp_quality(quality, 14, 28, 18);
    let mut args = vec![
        "-c:v".to_string(), "libx265".to_string(),
        "-tag:v".to_string(), "hvc1".to_string(),
        "-preset".to_string(), "slow".to_string(),
    ];
    args.extend(x26x_rate_args(rate_mode, crf, bitrate_mbps, None)?);
    args.extend(["-movflags".to_string(), "+faststart".to_string()]);
    Ok(args)
}

fn gpu_cpu_fallback_video_args(
    preset: &str,
    quality: Option<i32>,
    rate_mode: Option<&str>,
    bitrate_mbps: Option<f64>,
) -> Result<Vec<String>, String> {
    if preset == "h264-10bit-nvenc" {
        return h264_10bit_cpu_video_args(quality, rate_mode, bitrate_mbps);
    }

    let crf = if preset == "gpu-intra" {
        clamp_quality(quality, 10, 28, 16)
    } else if preset == "av1-nvenc" {
        clamp_quality(quality, 18, 34, 24)
    } else {
        clamp_quality(quality, 14, 28, 18)
    };
    let mut args = vec![
        "-c:v".to_string(), "libx264".to_string(),
        "-preset".to_string(), "slow".to_string(),
    ];
    args.extend(x26x_rate_args(
        rate_mode,
        crf,
        bitrate_mbps,
        Some(("-x264-params", "nal-hrd=cbr")),
    )?);
    if preset == "gpu-intra" {
        args.extend(["-pix_fmt".to_string(), "yuv420p".to_string()]);
    }
    Ok(args)
}

fn preset_supports_rate_control(preset: &str) -> bool {
    !matches!(preset, "prores-lt" | "prores-hq" | "lossless-cut" | "smart-cut")
}

// Video stream properties smart cut needs before it can splice: the codec and
// pixel format pick the head encoder, the two frame rates decide whether the
// source is constant-rate enough to splice at all, width/height and the rest
// decide whether two sources can be joined without re-encoding.
//
// `start_offset` is the container's first timestamp. Most files start at 0, but
// a stream ripped from broadcast or remuxed with an offset starts later, and
// ffprobe then reports packet timestamps on THAT timeline while every clip
// range (and every ffmpeg -ss) is counted from the first visible frame. The
// offset is what converts between the two.
//
// `time_base` is the unit the video timestamps are counted in ("1/24000"); in
// an MP4 it is the track's timescale. See mp4_video_timescale().
#[derive(Clone, Debug, Default, PartialEq)]
struct SourceVideoParams {
    codec: String,
    pix_fmt: String,
    width: i64,
    height: i64,
    avg_frame_rate: String,
    r_frame_rate: String,
    start_offset: f64,
    time_base: String,
}

// Audio stream properties that have to line up before two cuts can be joined
// with a stream copy. `None` (no audio stream at all) is itself a mismatch when
// another source has sound.
#[derive(Clone, Debug, Default, PartialEq)]
struct SourceAudioParams {
    codec: String,
    sample_rate: String,
    channels: i64,
}

// Every smart-cut refusal reads the same: name what we could not splice, then
// point at the two presets that always work.
fn smart_cut_refusal(reason: &str) -> String {
    format!(
        "Smart cut can't splice this source's video format ({reason}). Use \"Lossless cut\" for a byte-exact export (cuts snap to keyframes) or any re-encode preset for frame-accurate output."
    )
}

// ffprobe reports frame rates as a rational ("24000/1001"); a plain decimal is
// accepted too. "0/0" (what a VFR stream reports) yields None.
fn parse_fps_rational(value: &str) -> Option<f64> {
    let trimmed = value.trim();
    let fps = match trimmed.split_once('/') {
        Some((num, den)) => {
            let den: f64 = den.trim().parse().ok()?;
            if den == 0.0 {
                return None;
            }
            num.trim().parse::<f64>().ok()? / den
        }
        None => trimmed.parse::<f64>().ok()?,
    };
    (fps.is_finite() && fps > 0.0).then_some(fps)
}

// Frame rate used for the half-frame cut tolerance, plus the VFR guard: when
// the average and nominal rates disagree by more than 1% the stream's timing is
// not predictable across a splice, so refuse instead of emitting a cut that
// drifts. Tolerances are computed from the average rate.
fn smart_cut_fps(params: &SourceVideoParams) -> Result<f64, String> {
    let (Some(avg), Some(nominal)) = (
        parse_fps_rational(&params.avg_frame_rate),
        parse_fps_rational(&params.r_frame_rate),
    ) else {
        return Err(smart_cut_refusal("variable frame rate"));
    };
    if (avg - nominal).abs() / avg.max(nominal) > 0.01 {
        return Err(smart_cut_refusal("variable frame rate"));
    }
    Ok(avg)
}

// Bit depth carried by an ffprobe pix_fmt name. The depth is the digit run
// after the last plane marker ("yuv420p10le" -> 10, "p010le" -> 10); names with
// no such run are 8-bit ("yuv420p", "nv12", "rgb24"). Note "yuv410p" is 8-bit -
// which is why this reads the suffix rather than searching for "10" anywhere.
fn pix_fmt_bit_depth(pix_fmt: &str) -> Option<u8> {
    if pix_fmt.trim().is_empty() {
        return None;
    }
    let trimmed = pix_fmt.trim().trim_end_matches("le").trim_end_matches("be");
    let tail = trimmed.rsplit('p').next().unwrap_or("");
    if tail.is_empty() {
        return Some(8);
    }
    match tail.parse::<u8>() {
        Ok(depth) if (8..=16).contains(&depth) => Some(depth),
        Ok(_) => None,
        Err(_) => Some(8),
    }
}

// Head-encoder matrix. CPU encoders only, deliberately: the head has to splice
// onto the source's own bitstream, libx264/libx265 reproduce the source profile
// far more reliably than NVENC, and it keeps CPU and GPU clip mode byte-for-byte
// identical. CRF 12/14 over a sub-second head is visually transparent. Anything
// outside the matrix is refused rather than silently re-encoded at a depth or
// codec the body copy cannot be joined to.
fn smart_cut_head_encoder_args(codec: &str, pix_fmt: &str) -> Result<Vec<String>, String> {
    let codec = codec.trim();
    let pix_fmt = pix_fmt.trim();
    match (codec, pix_fmt_bit_depth(pix_fmt)) {
        ("h264", Some(8)) => Ok(vec![
            "-c:v".to_string(), "libx264".to_string(),
            "-preset".to_string(), "medium".to_string(),
            "-crf".to_string(), "12".to_string(),
            "-pix_fmt".to_string(), pix_fmt.to_string(),
        ]),
        ("h264", Some(10)) => Ok(vec![
            "-c:v".to_string(), "libx264".to_string(),
            "-preset".to_string(), "medium".to_string(),
            "-crf".to_string(), "12".to_string(),
            "-profile:v".to_string(), "high10".to_string(),
            "-pix_fmt".to_string(), "yuv420p10le".to_string(),
        ]),
        ("hevc", Some(8)) => Ok(vec![
            "-c:v".to_string(), "libx265".to_string(),
            "-preset".to_string(), "medium".to_string(),
            "-crf".to_string(), "14".to_string(),
            "-pix_fmt".to_string(), pix_fmt.to_string(),
        ]),
        ("hevc", Some(10)) => Ok(vec![
            "-c:v".to_string(), "libx265".to_string(),
            "-preset".to_string(), "medium".to_string(),
            "-crf".to_string(), "14".to_string(),
            "-pix_fmt".to_string(), "yuv420p10le".to_string(),
        ]),
        ("h264" | "hevc", _) => Err(smart_cut_refusal(&format!("{codec} {pix_fmt}"))),
        ("", _) => Err(smart_cut_refusal("unknown")),
        _ => Err(smart_cut_refusal(codec)),
    }
}

// One source file as the merge preflight sees it.
#[derive(Clone, Debug)]
struct SourceMergeProfile {
    name: String,
    video: SourceVideoParams,
    audio: Option<SourceAudioParams>,
}

// Smart cut cuts each clip on its own and then joins the pieces with a stream
// copy. The join takes its stream layout from the FIRST piece and copies
// everything after it under that description, so anything that disagrees comes
// out broken rather than rejected: a different codec plays as garbage, a
// different size shows as a torn picture, and a first clip with no sound throws
// away the sound of every later clip. None of that surfaces as an error - the
// export reports success. So every source is compared up front and the whole
// merge is refused before a single file is written.
//
// Returns the message to show the user, or None when the sources can be joined.
fn smart_cut_merge_mismatch(profiles: &[SourceMergeProfile]) -> Option<String> {
    let refuse = |what: &str, first: &SourceMergeProfile, other: &SourceMergeProfile,
                  first_value: String, other_value: String| {
        Some(format!(
            "Smart cut can't merge clips whose {what} differ: \"{}\" is {first_value} and \"{}\" is {other_value}. \
             Joining them without re-encoding would produce a file that breaks partway through. \
             Merge these with a re-encode preset, or export the clips separately.",
            first.name, other.name
        ))
    };

    let first = profiles.first()?;
    for other in profiles.iter().skip(1) {
        if !first.video.codec.eq_ignore_ascii_case(&other.video.codec) {
            return refuse("video formats", first, other,
                first.video.codec.clone(), other.video.codec.clone());
        }
        if first.video.pix_fmt != other.video.pix_fmt {
            return refuse("colour formats", first, other,
                first.video.pix_fmt.clone(), other.video.pix_fmt.clone());
        }
        if (first.video.width, first.video.height) != (other.video.width, other.video.height) {
            return refuse("frame sizes", first, other,
                format!("{}x{}", first.video.width, first.video.height),
                format!("{}x{}", other.video.width, other.video.height));
        }
        // Frame rates get the same 1% tolerance the single-clip guard uses:
        // 23.976 and 24 splice cleanly, 24 and 30 do not.
        let rates = (
            parse_fps_rational(&first.video.avg_frame_rate),
            parse_fps_rational(&other.video.avg_frame_rate),
        );
        if let (Some(a), Some(b)) = rates {
            if (a - b).abs() / a.max(b) > 0.01 {
                return refuse("frame rates", first, other,
                    format!("{a:.3} fps"), format!("{b:.3} fps"));
            }
        }

        match (&first.audio, &other.audio) {
            (None, Some(_)) | (Some(_), None) => {
                let (silent, sounded) = if first.audio.is_none() {
                    (&first.name, &other.name)
                } else {
                    (&other.name, &first.name)
                };
                return Some(format!(
                    "Smart cut can't merge these clips: \"{silent}\" has no sound and \"{sounded}\" does. \
                     The joined file would come out silent all the way through. \
                     Merge these with a re-encode preset, or export the clips separately."
                ));
            }
            (Some(a), Some(b)) => {
                if !a.codec.eq_ignore_ascii_case(&b.codec) {
                    return refuse("sound formats", first, other, a.codec.clone(), b.codec.clone());
                }
                if a.sample_rate != b.sample_rate || a.channels != b.channels {
                    return refuse("sound layouts", first, other,
                        format!("{} Hz, {} channel(s)", a.sample_rate, a.channels),
                        format!("{} Hz, {} channel(s)", b.sample_rate, b.channels));
                }
            }
            (None, None) => {}
        }
    }
    None
}

// Earliest keyframe at or after `start` in ffprobe's `packet=pts_time,flags`
// CSV. Packets are listed in decode order, so a stream with B-frames can print
// a later pts before an earlier one - every line is scanned for the minimum
// rather than trusting the first `K`. A keyframe up to half a frame before
// `start` still counts as landing on the cut.
//
// `start_offset` is the container's first timestamp. ffprobe prints packet
// timestamps on the container's own timeline while `start` (and every ffmpeg
// -ss the caller builds from the result) is counted from the first visible
// frame, so the offset is subtracted here and the returned time is always
// counted from the start of the picture.
fn first_keyframe_at_or_after(
    csv: &str,
    start: f64,
    tolerance: f64,
    start_offset: f64,
) -> Option<f64> {
    let mut earliest: Option<f64> = None;
    for line in csv.lines() {
        let mut fields = line.split(',');
        let Some(pts) = fields.next().and_then(|field| field.trim().parse::<f64>().ok()) else {
            continue;
        };
        let Some(flags) = fields.next() else { continue };
        let pts = pts - start_offset;
        if !flags.contains('K') || pts < start - tolerance {
            continue;
        }
        if earliest.map_or(true, |current| pts < current) {
            earliest = Some(pts);
        }
    }
    earliest
}

fn parse_source_video_params(json_text: &str) -> Result<SourceVideoParams, String> {
    let value: Value = serde_json::from_str(json_text)
        .map_err(|error| format!("Could not read this file's video format: {error}"))?;
    let stream = value
        .get("streams")
        .and_then(|streams| streams.get(0))
        .ok_or_else(|| "This file has no video stream to cut.".to_string())?;
    let field = |key: &str| {
        stream
            .get(key)
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string()
    };
    let number = |key: &str| stream.get(key).and_then(Value::as_i64).unwrap_or_default();
    // ffmpeg's -ss is measured from the container's start_time (it adds
    // format.start_time to the seek target), so that is the value that turns a
    // probed packet timestamp into a seek position. A file with no reported
    // start (or a negative one, which ffmpeg does not add either) is treated as
    // starting at zero.
    let start_offset = value
        .get("format")
        .and_then(|format| format.get("start_time"))
        .and_then(Value::as_str)
        .and_then(|text| text.trim().parse::<f64>().ok())
        .filter(|offset| offset.is_finite() && *offset > 0.0)
        .unwrap_or(0.0);
    Ok(SourceVideoParams {
        codec: field("codec_name"),
        pix_fmt: field("pix_fmt"),
        width: number("width"),
        height: number("height"),
        avg_frame_rate: field("avg_frame_rate"),
        r_frame_rate: field("r_frame_rate"),
        start_offset,
        time_base: field("time_base"),
    })
}

fn probe_source_video_params(ffprobe: &Path, input: &Path) -> Result<SourceVideoParams, String> {
    let output = cmd(ffprobe)
        .arg("-v").arg("error")
        .arg("-select_streams").arg("v:0")
        .arg("-show_entries")
        .arg("stream=codec_name,pix_fmt,width,height,avg_frame_rate,r_frame_rate,time_base:format=start_time")
        .arg("-of").arg("json")
        .arg(input)
        .output()
        .map_err(|error| format!("Could not read this file's video format: {error}"))?;
    if !output.status.success() {
        return Err("Could not read this file's video format.".to_string());
    }
    parse_source_video_params(&String::from_utf8_lossy(&output.stdout))
}

fn parse_source_audio_params(json_text: &str) -> Option<SourceAudioParams> {
    let value: Value = serde_json::from_str(json_text).ok()?;
    let stream = value.get("streams").and_then(|streams| streams.get(0))?;
    let field = |key: &str| {
        stream
            .get(key)
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string()
    };
    Some(SourceAudioParams {
        codec: field("codec_name"),
        sample_rate: field("sample_rate"),
        channels: stream.get("channels").and_then(Value::as_i64).unwrap_or_default(),
    })
}

// `None` means the file has no audio stream (or could not be read), which the
// merge preflight treats as "silent" rather than as an error.
fn probe_source_audio_params(ffprobe: &Path, input: &Path) -> Option<SourceAudioParams> {
    let output = cmd(ffprobe)
        .arg("-v").arg("error")
        .arg("-select_streams").arg("a:0")
        .arg("-show_entries")
        .arg("stream=codec_name,sample_rate,channels")
        .arg("-of").arg("json")
        .arg(input)
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    parse_source_audio_params(&String::from_utf8_lossy(&output.stdout))
}

// Video frames in an ffprobe `packet=pts_time,flags` CSV dump, in the order the
// file stores them (decode order): (display time, is a keyframe). `offset` is
// taken off every time, so a source's frames come back counted from its first
// visible frame like every clip range.
//
// Only the first field is read as the time. ffprobe prints a trailing comma on
// every line for some containers (transport streams among them) and none for
// others; a whole-line parse silently drops every frame of a good segment.
fn parse_packet_list(csv: &str, offset: f64) -> Vec<(f64, bool)> {
    csv.lines()
        .filter_map(|line| {
            let mut fields = line.split(',');
            let pts = fields.next()?.trim().parse::<f64>().ok()?;
            let key = fields.next().is_some_and(|flags| flags.contains('K'));
            Some((pts - offset, key))
        })
        .collect()
}

// The `packet=pts_time,flags` dump of a file's first video stream, either whole
// (`interval` None, for the short temp pieces smart cut writes) or over an
// ffprobe -read_intervals window on the container's own timeline.
fn probe_packet_listing(ffprobe: &Path, input: &Path, interval: Option<String>) -> Option<String> {
    let mut command = cmd(ffprobe);
    command
        .arg("-v").arg("error")
        .arg("-select_streams").arg("v:0")
        .arg("-show_entries").arg("packet=pts_time,flags");
    if let Some(interval) = interval {
        command.arg("-read_intervals").arg(interval);
    }
    let output = command.arg("-of").arg("csv=p=0").arg(input).output().ok()?;
    if !output.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&output.stdout).into_owned())
}

// How far past a clip's end its frame listing reads, so smart cut's body plan
// can see where the frame reordering around the end settles.
const CLIP_LISTING_LOOKAHEAD: f64 = 2.0;

// A source's frame listing around a clip (`start` to `end`, counted from the
// first visible frame like every clip range), in stored order. Read on the
// container's own timeline, so the source's start timestamp is added here; the
// caller takes it back off with parse_packet_list. ffprobe starts the window at
// the last keyframe at or before `start`, so it holds every frame the clip
// needs. Smart cut and the re-encodes both count a clip's frames on this.
fn probe_clip_listing(
    ffprobe: &Path,
    input: &Path,
    start: f64,
    end: f64,
    start_offset: f64,
) -> Option<String> {
    probe_packet_listing(
        ffprobe,
        input,
        Some(format!(
            "{:.3}%{:.3}",
            start + start_offset,
            end + CLIP_LISTING_LOOKAHEAD + start_offset
        )),
    )
}

// Frames that start at or after `from` and before `to`.
fn frames_between(packets: &[(f64, bool)], from: f64, to: f64) -> usize {
    packets.iter().filter(|(pts, _)| *pts >= from && *pts < to).count()
}

// What ffmpeg actually seeks to for a `-ss` written to the millisecond: a
// re-encode keeps frames from the first one at or after this.
fn millisecond_seek(seconds: f64) -> f64 {
    format!("{seconds:.3}").parse().unwrap_or(seconds)
}

// How the copied middle of a smart cut (the "body") is cut. Frames in a file
// are stored in decode order, which with B-frames is not display order: a
// frame shown later is often stored before frames shown earlier. A stream copy
// can only keep a run of frames from the start of the body in stored order, so
// it ends cleanly only where every frame stored so far is also every frame
// shown so far. Stopping anywhere else either drags in frames from past the
// requested end or leaves holes that freeze the picture (measured: a 2 s copy
// showed frame 240 for four frame-times, then frame 244 from past the end).
//
// The plan takes the longest such clean run that ends before `end`; the frames
// from there to the end are re-encoded as a short tail, like the head. Frames
// stored after the keyframe that display before it (an "open GOP") depend on
// footage before the keyframe, which in the finished clip is the re-encoded
// head, so they are left out of the copy (the head already shows them).
#[derive(Debug, PartialEq)]
struct SmartCutBodyPlan {
    // Frames the copy keeps, counted in stored order.
    frames: usize,
    // Display times of those frames in stored order, to check the copy against.
    expected: Vec<f64>,
    // First frame after the copy that is still before the end, if any: the
    // tail re-encode starts there.
    tail_from: Option<f64>,
    // The next keyframe after the body's, if the listing reached one.
    next_keyframe: Option<f64>,
}

// `packets` is the source's listing in stored order, counted from the first
// visible frame; it has to reach past `end` by more than the frame reordering
// (any GOP structure in practice reorders well under the lookahead read).
// None when the keyframe is not in the listing.
fn plan_smart_cut_body(
    packets: &[(f64, bool)],
    keyframe: f64,
    end: f64,
    half_frame: f64,
) -> Option<SmartCutBodyPlan> {
    let first = packets
        .iter()
        .position(|(pts, key)| *key && (pts - keyframe).abs() < half_frame)?;
    let key_pts = packets[first].0;
    let stored: Vec<f64> = std::iter::once(key_pts)
        .chain(packets[first + 1..].iter().map(|(pts, _)| *pts).filter(|pts| *pts >= key_pts))
        .collect();

    // Earliest display time among the frames stored at or after each position.
    let mut later_min = vec![f64::INFINITY; stored.len() + 1];
    for i in (0..stored.len()).rev() {
        later_min[i] = stored[i].min(later_min[i + 1]);
    }
    let mut shown_max = f64::NEG_INFINITY;
    let mut frames = 0;
    for (i, pts) in stored.iter().enumerate() {
        shown_max = shown_max.max(*pts);
        if shown_max >= end {
            break;
        }
        if shown_max < later_min[i + 1] {
            frames = i + 1;
        }
    }
    if frames == 0 {
        return None;
    }
    let next_keyframe = packets[first + 1..]
        .iter()
        .find(|(pts, key)| *key && *pts > key_pts + half_frame)
        .map(|(pts, _)| *pts);
    Some(SmartCutBodyPlan {
        frames,
        expected: stored[..frames].to_vec(),
        tail_from: Some(later_min[frames]).filter(|next| *next < end),
        next_keyframe,
    })
}

// How far past the body's keyframe the copy seeks. The copy keeps footage from
// the last keyframe at or before the seek point, so seeking exactly onto the
// keyframe should land on it, but for MKV (and other containers ffmpeg does not
// seek by display time) ffmpeg pulls the seek point back by 3/23 s when the
// video has B-frames, and the copy landed one whole keyframe interval early:
// 4 s of wrong footage on the old keyframe shortcut, a full re-encode
// everywhere else. Seeking a little past the keyframe fixes that, but never as
// far as halfway to the next keyframe, which would land on that one instead.
// The copy is checked frame by frame afterwards either way.
const SMART_CUT_BODY_SEEK_NUDGE: f64 = 0.2;

fn smart_cut_body_seek(keyframe: f64, next_keyframe: Option<f64>) -> f64 {
    let room = next_keyframe.map_or(f64::INFINITY, |next| (next - keyframe) / 2.0);
    keyframe + SMART_CUT_BODY_SEEK_NUDGE.min(room)
}

// Bitstream filters for the body copy. Nothing here re-encodes.
// - Converts to the start-code layout transport streams use (ffmpeg would add
//   this one on its own; it is named so the next filters run after it).
// - H.264 only: repeats the stream's parameter sets (picture size, profile and
//   so on) before every keyframe. The conversion above only writes them before
//   fresh-start (IDR) keyframes; an open-GOP keyframe is not one, so the copy
//   carried none and decoded with the head's, as garbage. HEVC's conversion
//   already writes them before every keyframe kind.
// - Drops frames that display before the body's first frame (see
//   SmartCutBodyPlan); the frame cap on the copy counts what is left.
fn smart_cut_body_filters(codec: &str) -> String {
    let drop_leading = "noise=drop=lt(pts\\,startpts)";
    match codec.trim() {
        "hevc" => format!("hevc_mp4toannexb,{drop_leading}"),
        _ => format!("h264_mp4toannexb,dump_extra=freq=keyframe,{drop_leading}"),
    }
}

// The body copy keeps the source's own timestamps, shifted by this much so none
// goes negative (a transport stream cannot hold negative times, and ffmpeg
// would otherwise shift the copy by an amount it picks itself). That is what
// lets every copied frame be checked against the source's listing.
const SMART_CUT_BODY_TS_OFFSET: f64 = 100.0;

// Whether the copy holds exactly the planned frames: same count, same display
// times in the same stored order (within a millisecond: MKV stores whole
// milliseconds, transport streams 1/90000 s). A copy that landed on another
// keyframe, or anywhere else, fails.
fn smart_cut_body_matches(expected: &[f64], copied: &[(f64, bool)]) -> bool {
    expected.len() == copied.len()
        && expected
            .iter()
            .zip(copied)
            .all(|(want, (got, _))| (want - got).abs() < 0.001)
}

// Whether a run of H.264 in start-code layout holds a fresh-start (IDR)
// picture: NAL unit type 5. The byte after every 00 00 01 start code is a NAL
// header, and the payloads never contain 00 00 01 (the format escapes it).
fn h264_has_idr_picture(annexb: &[u8]) -> bool {
    annexb
        .windows(4)
        .any(|bytes| bytes[..3] == [0, 0, 1] && bytes[3] & 0x1F == 5)
}

// Whether the copied body of a smart cut can follow other footage in one
// stream: the re-encoded head of the same clip, or the end of the clip before
// it in a merge.
//
// An H.264 keyframe is only a clean place to start if it is a fresh start
// (IDR). Sources encoded with open GOPs mark ordinary I-frames as keyframes,
// and a decoder that reaches one of those in the middle of a stream keeps
// counting frame order and reference frames on from the footage before it, so
// at the join it drops frames, shows them out of order or paints corrupted
// pictures (measured: half of the clips cut from an open-GOP H.264 source lost
// 1 to 12 frames, some with damaged pictures). The copy itself checks out
// frame by frame, so nothing else catches it. HEVC keyframes splice cleanly
// either way (every measured clip was exact).
//
// Copies the keyframe's first packet only, from the same seek as the body.
// Anything that cannot be read counts as not clean.
fn smart_cut_keyframe_is_clean_start(ffmpeg: &Path, input: &Path, codec: &str, seek: f64) -> bool {
    if codec.trim() != "h264" {
        return true;
    }
    let output = cmd(ffmpeg)
        .args(["-v", "error", "-nostdin", "-ss"])
        .arg(format!("{seek:.6}"))
        .arg("-i")
        .arg(input)
        .args([
            "-map", "0:v:0", "-frames:v", "1", "-c", "copy",
            "-bsf:v", "h264_mp4toannexb", "-f", "h264", "pipe:1",
        ])
        .stdin(Stdio::null())
        .output();
    match output {
        Ok(out) if out.status.success() => h264_has_idr_picture(&out.stdout),
        _ => false,
    }
}

// How far into the copied body the join check decodes. A decoder that loses
// its place at a join does so within the first GOP's reordering (measured: the
// frames lost were the 2 to 12 right after it), so a second of footage is
// plenty.
const SMART_CUT_JOIN_CHECK_BODY_FRAMES: usize = 48;

// Encoder arguments for every re-encoded piece of a smart cut: frames keep the
// source's own times (on the demuxer's clock) and pass through one for one,
// instead of being snapped onto a 1/fps grid (see run_smart_cut_clip).
const SMART_CUT_SOURCE_TIMING_ARGS: [&str; 4] = ["-fps_mode", "passthrough", "-enc_time_base:v", "demux"];

// Whether the first `frames` stored frames of a joined smart cut decode into
// exactly that many pictures, each at least half a frame after the one before.
// The frame-by-frame check of the body copy only reads timestamps; this one
// runs the decoder over the join itself, so a join the decoder cannot follow
// (frames dropped or shown out of order) is caught, and so is a frame that
// would flash by in a millisecond because the next one lands almost on top of
// it. Decodes the head plus about a second of the body, never the whole clip.
// ffprobe decodes on one thread unless told otherwise (6.5 s against 0.9 s for
// 119 frames of 1080p).
fn smart_cut_join_decodes(ffprobe: &Path, video: &Path, frames: usize, fps: f64) -> bool {
    let output = cmd(ffprobe)
        .args(["-v", "error", "-threads", "0", "-select_streams", "v:0", "-show_entries", "frame=pts_time"])
        .arg("-read_intervals")
        .arg(format!("%+#{frames}"))
        .args(["-of", "csv=p=0"])
        .arg(video)
        .output();
    let Ok(out) = output else { return false };
    if !out.status.success() {
        return false;
    }
    let times: Vec<Option<f64>> = String::from_utf8_lossy(&out.stdout)
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(|line| line.split(',').next().and_then(|field| field.trim().parse::<f64>().ok()))
        .collect();
    decoded_times_follow_on(&times, frames, fps)
}

// `frames` pictures, every one timed, each at least half a frame (at `fps`)
// after the one before.
fn decoded_times_follow_on(times: &[Option<f64>], frames: usize, fps: f64) -> bool {
    let min_gap = 0.5 / fps;
    times.len() == frames
        && times.iter().all(Option::is_some)
        && times.windows(2).all(|pair| match (pair[0], pair[1]) {
            (Some(earlier), Some(later)) => later - earlier >= min_gap,
            _ => false,
        })
}

#[cfg(test)]
mod rate_control_tests {
    use super::{
        av1_nvenc_video_args, gpu_cpu_fallback_video_args, gpu_intra_video_args,
        h264_10bit_cpu_video_args, h264_10bit_nvenc_video_args, h264_cpu_video_args,
        h264_nvenc_video_args, hevc_cpu_video_args, preset_extension,
    };

    fn value_after<'a>(args: &'a [String], flag: &str) -> &'a str {
        let index = args.iter().position(|arg| arg == flag).expect("flag should exist");
        args.get(index + 1).expect("flag should have a value")
    }

    #[test]
    fn quality_zero_reaches_both_encoders() {
        let nvenc = h264_10bit_nvenc_video_args(Some(0), Some("quality"), None).unwrap();
        let cpu = h264_10bit_cpu_video_args(Some(0), Some("quality"), None).unwrap();
        assert_eq!(value_after(&nvenc, "-qp"), "0");
        assert_eq!(value_after(&cpu, "-crf"), "0");
    }

    #[test]
    fn quality_is_clamped_to_the_supported_range() {
        let nvenc = h264_10bit_nvenc_video_args(Some(-5), None, None).unwrap();
        let cpu = h264_10bit_cpu_video_args(Some(99), None, None).unwrap();
        assert_eq!(value_after(&nvenc, "-qp"), "0");
        assert_eq!(value_after(&cpu, "-crf"), "28");
    }

    #[test]
    fn vbr_mode_reaches_both_encoders_without_quality_flags() {
        let nvenc = h264_10bit_nvenc_video_args(None, Some("vbr"), Some(20.5)).unwrap();
        let cpu = h264_10bit_cpu_video_args(None, Some("vbr"), Some(20.5)).unwrap();
        assert_eq!(value_after(&nvenc, "-rc"), "vbr");
        assert_eq!(value_after(&nvenc, "-b:v"), "20.5M");
        assert_eq!(value_after(&cpu, "-b:v"), "20.5M");
        assert!(!nvenc.iter().any(|arg| arg == "-qp"));
        assert!(!cpu.iter().any(|arg| arg == "-crf"));
    }

    #[test]
    fn cbr_mode_enforces_the_rate_for_both_encoders() {
        let nvenc = h264_10bit_nvenc_video_args(None, Some("cbr"), Some(20.5)).unwrap();
        let cpu = h264_10bit_cpu_video_args(None, Some("cbr"), Some(20.5)).unwrap();

        assert_eq!(value_after(&nvenc, "-rc"), "cbr");
        assert_eq!(value_after(&nvenc, "-b:v"), "20.5M");
        assert_eq!(value_after(&nvenc, "-minrate"), "20.5M");
        assert_eq!(value_after(&nvenc, "-maxrate"), "20.5M");
        assert_eq!(value_after(&nvenc, "-bufsize"), "41M");
        assert_eq!(value_after(&nvenc, "-cbr_padding"), "1");

        assert_eq!(value_after(&cpu, "-b:v"), "20.5M");
        assert_eq!(value_after(&cpu, "-minrate"), "20.5M");
        assert_eq!(value_after(&cpu, "-maxrate"), "20.5M");
        assert_eq!(value_after(&cpu, "-bufsize"), "41M");
        assert_eq!(value_after(&cpu, "-x264-params"), "nal-hrd=cbr");
    }

    #[test]
    fn bitrate_has_no_upper_cap_but_rejects_zero() {
        let cpu = h264_10bit_cpu_video_args(None, Some("vbr"), Some(350.5)).unwrap();
        assert_eq!(value_after(&cpu, "-b:v"), "350.5M");
        assert!(h264_10bit_nvenc_video_args(None, Some("cbr"), Some(0.0)).is_err());
    }

    #[test]
    fn both_presets_force_high_10_four_twenty_output() {
        let nvenc = h264_10bit_nvenc_video_args(None, None, None).unwrap();
        let cpu = h264_10bit_cpu_video_args(None, None, None).unwrap();
        assert_eq!(value_after(&nvenc, "-profile:v"), "high10");
        assert_eq!(value_after(&nvenc, "-pix_fmt"), "p010le");
        assert_eq!(value_after(&cpu, "-profile:v"), "high10");
        assert_eq!(value_after(&cpu, "-pix_fmt"), "yuv420p10le");
        assert_eq!(preset_extension("h264-10bit-nvenc"), "mp4");
        assert_eq!(preset_extension("h264-10bit-cpu"), "mp4");
    }

    type VideoArgsFn = fn(Option<i32>, Option<&str>, Option<f64>) -> Result<Vec<String>, String>;

    fn assert_all_rate_modes(build: VideoArgsFn, quality_flag: &str, expected_quality: &str) {
        let quality = build(None, Some("quality"), None).unwrap();
        assert_eq!(value_after(&quality, quality_flag), expected_quality);
        assert!(!quality.iter().any(|arg| arg == "-b:v"));

        let vbr = build(None, Some("vbr"), Some(12.5)).unwrap();
        assert_eq!(value_after(&vbr, "-b:v"), "12.5M");
        assert!(!vbr.iter().any(|arg| matches!(arg.as_str(), "-crf" | "-qp" | "-cq")));

        let cbr = build(None, Some("cbr"), Some(12.5)).unwrap();
        assert_eq!(value_after(&cbr, "-b:v"), "12.5M");
        assert_eq!(value_after(&cbr, "-minrate"), "12.5M");
        assert_eq!(value_after(&cbr, "-maxrate"), "12.5M");
        assert_eq!(value_after(&cbr, "-bufsize"), "25M");
    }

    #[test]
    fn newly_enabled_presets_emit_all_three_rate_modes() {
        assert_all_rate_modes(gpu_intra_video_args, "-qp", "16");
        assert_all_rate_modes(h264_nvenc_video_args, "-cq", "18");
        assert_all_rate_modes(av1_nvenc_video_args, "-cq", "24");
        assert_all_rate_modes(h264_cpu_video_args, "-crf", "18");
        assert_all_rate_modes(hevc_cpu_video_args, "-crf", "18");
    }

    #[test]
    fn bundled_nvenc_encoders_enable_cbr_padding() {
        let h264 = h264_nvenc_video_args(None, Some("cbr"), Some(20.0)).unwrap();
        let h264_10bit = h264_10bit_nvenc_video_args(None, Some("cbr"), Some(20.0)).unwrap();
        let av1 = av1_nvenc_video_args(None, Some("cbr"), Some(20.0)).unwrap();
        let hevc = gpu_intra_video_args(None, Some("cbr"), Some(20.0)).unwrap();

        assert_eq!(value_after(&h264, "-cbr_padding"), "1");
        assert_eq!(value_after(&h264_10bit, "-cbr_padding"), "1");
        assert_eq!(value_after(&av1, "-cbr_padding"), "1");
        assert_eq!(value_after(&hevc, "-cbr_padding"), "1");
    }

    #[test]
    fn gpu_fallbacks_preserve_cbr_bitrate() {
        for preset in ["gpu-intra", "h264-nvenc", "h264-10bit-nvenc", "av1-nvenc"] {
            let args = gpu_cpu_fallback_video_args(preset, None, Some("cbr"), Some(37.5)).unwrap();
            assert_eq!(value_after(&args, "-b:v"), "37.5M", "{preset}");
            assert_eq!(value_after(&args, "-minrate"), "37.5M", "{preset}");
            assert_eq!(value_after(&args, "-maxrate"), "37.5M", "{preset}");
            assert_eq!(value_after(&args, "-bufsize"), "75M", "{preset}");
            assert!(!args.iter().any(|arg| arg == "-crf"), "{preset}");
        }
    }

    #[test]
    fn fixed_profile_and_stream_copy_presets_do_not_support_rate_control() {
        assert!(!super::preset_supports_rate_control("prores-lt"));
        assert!(!super::preset_supports_rate_control("prores-hq"));
        assert!(!super::preset_supports_rate_control("lossless-cut"));
        assert!(!super::preset_supports_rate_control("smart-cut"));
        assert!(super::preset_supports_rate_control("h264-cpu"));
    }
}

#[cfg(test)]
mod clip_output_mapping_tests {
    use super::append_clip_stream_maps;

    #[test]
    fn exported_clips_keep_optional_audio_and_discard_source_chapters() {
        let mut args = Vec::new();

        append_clip_stream_maps(&mut args, &["0:v:0", "0:a:0?"]);

        assert_eq!(
            args,
            [
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-map_chapters",
                "-1",
            ]
        );
    }
}

#[cfg(test)]
mod numbered_output_tests {
    use super::next_free_numbered_path;
    use std::fs;
    use std::path::PathBuf;

    fn temp_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "amv_numbered_output_{tag}_{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn empty_folder_starts_at_one() {
        let dir = temp_dir("empty");
        let (path, number) = next_free_numbered_path(&dir, "mp4", 1);
        assert_eq!(number, 1);
        assert_eq!(path, dir.join("1.mp4"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn continues_after_the_highest_consecutive_number() {
        let dir = temp_dir("consecutive");
        for n in 1..=3 {
            fs::write(dir.join(format!("{n}.mp4")), b"").unwrap();
        }
        let (path, number) = next_free_numbered_path(&dir, "mp4", 1);
        assert_eq!(number, 4);
        assert_eq!(path, dir.join("4.mp4"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn fills_a_gap() {
        let dir = temp_dir("gap");
        for n in [1, 3] {
            fs::write(dir.join(format!("{n}.mp4")), b"").unwrap();
        }
        let (path, number) = next_free_numbered_path(&dir, "mp4", 1);
        assert_eq!(number, 2);
        assert_eq!(path, dir.join("2.mp4"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn only_the_same_extension_counts_as_taken() {
        let dir = temp_dir("ext");
        fs::write(dir.join("1.mkv"), b"").unwrap();
        let (path, _) = next_free_numbered_path(&dir, "mp4", 1);
        assert_eq!(path, dir.join("1.mp4"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn merged_and_single_exports_do_not_collide() {
        let dir = temp_dir("mixed");
        // Both export kinds ask the same helper, one after the other, with each
        // finished file written before the next export is named.
        let mut seen = Vec::new();
        for _ in 0..4 {
            let (path, _) = next_free_numbered_path(&dir, "mp4", 1);
            assert!(!seen.contains(&path), "name handed out twice: {path:?}");
            fs::write(&path, b"").unwrap();
            seen.push(path);
        }
        assert_eq!(seen[3], dir.join("4.mp4"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn start_hint_skips_numbers_already_handed_out_in_a_batch() {
        let dir = temp_dir("batch");
        let (first, used) = next_free_numbered_path(&dir, "mp4", 1);
        // The batch has not written the first file yet; the hint keeps the
        // second name distinct from it.
        let (second, _) = next_free_numbered_path(&dir, "mp4", used + 1);
        assert_ne!(first, second);
        let _ = fs::remove_dir_all(&dir);
    }
}

#[cfg(test)]
mod smart_cut_tests {
    use super::{
        first_keyframe_at_or_after, frames_between, millisecond_seek, mp4_codec_tag_args,
        mp4_timescale_args, mp4_video_timescale, parse_fps_rational, parse_packet_list,
        plan_smart_cut_body, smart_cut_body_filters, smart_cut_body_matches, smart_cut_body_seek,
        parse_source_audio_params, parse_source_video_params, pix_fmt_bit_depth, preset_extension,
        preset_extension_for, smart_cut_extension, smart_cut_fps, smart_cut_head_encoder_args,
        smart_cut_merge_mismatch, SourceAudioParams, SourceMergeProfile, SourceVideoParams,
        VIDEO_PRESETS,
    };
    use std::path::PathBuf;

    fn params(codec: &str, pix_fmt: &str, avg: &str, r: &str) -> SourceVideoParams {
        SourceVideoParams {
            codec: codec.to_string(),
            pix_fmt: pix_fmt.to_string(),
            width: 1920,
            height: 1080,
            avg_frame_rate: avg.to_string(),
            r_frame_rate: r.to_string(),
            start_offset: 0.0,
            time_base: "1/24000".to_string(),
        }
    }

    fn audio(codec: &str, sample_rate: &str, channels: i64) -> SourceAudioParams {
        SourceAudioParams {
            codec: codec.to_string(),
            sample_rate: sample_rate.to_string(),
            channels,
        }
    }

    fn profile(name: &str, video: SourceVideoParams, audio: Option<SourceAudioParams>) -> SourceMergeProfile {
        SourceMergeProfile { name: name.to_string(), video, audio }
    }

    #[test]
    fn only_an_idr_picture_counts_as_a_fresh_h264_start() {
        use super::h264_has_idr_picture;
        // What x264 writes for a closed-GOP keyframe: parameter sets, then an
        // IDR slice (NAL header 0x65), behind 4- and 3-byte start codes.
        let idr = [0, 0, 0, 1, 0x67, 0x64, 0, 0x1F, 0, 0, 1, 0x68, 0xEE, 0, 0, 1, 0x65, 0x88, 0x84];
        assert!(h264_has_idr_picture(&idr));
        // An open-GOP keyframe: a recovery-point SEI, then an ordinary I slice
        // (NAL header 0x41). A 0x65 byte inside a payload is not a header.
        let open = [0, 0, 0, 1, 0x06, 0x06, 0x01, 0x65, 0, 0, 1, 0x41, 0x9A, 0x65, 0x65];
        assert!(!h264_has_idr_picture(&open));
        assert!(!h264_has_idr_picture(&[]));
    }

    #[test]
    fn a_join_decodes_cleanly_only_with_every_frame_in_rising_order() {
        use super::decoded_times_follow_on;
        let times = |list: &[f64]| list.iter().map(|t| Some(*t)).collect::<Vec<_>>();
        let fps = 24000.0 / 1001.0;
        assert!(decoded_times_follow_on(&times(&[0.0, 0.042, 0.083, 0.125]), 4, fps));
        // A frame lost at the join.
        assert!(!decoded_times_follow_on(&times(&[0.0, 0.042, 0.125]), 4, fps));
        // Two frames shown out of order, or one shown twice.
        assert!(!decoded_times_follow_on(&times(&[0.0, 0.083, 0.042, 0.125]), 4, fps));
        assert!(!decoded_times_follow_on(&times(&[0.0, 0.042, 0.042, 0.125]), 4, fps));
        // A frame that would flash by in a millisecond: the opening's last
        // frame landing just before the copied part's first.
        assert!(!decoded_times_follow_on(&times(&[0.0, 0.042, 0.124, 0.125]), 4, fps));
        // MKV's millisecond rounding is not mistaken for a squeezed frame.
        assert!(decoded_times_follow_on(&times(&[0.0, 0.041, 0.084, 0.125]), 4, fps));
        // A picture the decoder could not time.
        assert!(!decoded_times_follow_on(&[Some(0.0), None, Some(0.083), Some(0.125)], 4, fps));
    }

    #[test]
    fn smart_cut_is_a_registered_preset_defaulting_to_mkv() {
        assert!(VIDEO_PRESETS.contains(&"smart-cut"));
        // Preset alone, with no source to judge by, stays on the safe container.
        assert_eq!(preset_extension("smart-cut"), "mkv");
        assert_eq!(preset_extension_for("smart-cut", &[]), "mkv");
    }

    #[test]
    fn smart_cut_keeps_an_mp4_family_source_in_mp4() {
        for name in ["ep01.mp4", "ep01.MP4", "ep01.m4v", "ep01.mov"] {
            assert_eq!(
                smart_cut_extension(&[PathBuf::from(name)]),
                "mp4",
                "{name} should stay in mp4"
            );
        }
    }

    #[test]
    fn smart_cut_falls_back_to_mkv_for_every_other_source() {
        // MKV/WebM can hold audio (FLAC, DTS, PCM) that ffmpeg will happily
        // write into an mp4 and players then refuse, so they keep today's
        // container. A source with no extension is unknown, so also mkv.
        for name in ["ep01.mkv", "ep01.webm", "ep01.avi", "ep01.ts", "noext"] {
            assert_eq!(
                smart_cut_extension(&[PathBuf::from(name)]),
                "mkv",
                "{name} should stay in mkv"
            );
        }
    }

    #[test]
    fn a_merge_needs_every_source_in_the_mp4_family() {
        let mp4 = PathBuf::from("ep01.mp4");
        let mov = PathBuf::from("ep02.mov");
        let mkv = PathBuf::from("ep03.mkv");
        assert_eq!(smart_cut_extension(&[mp4.clone(), mov.clone()]), "mp4");
        // One mkv in the selection drags the whole merge back to mkv.
        assert_eq!(smart_cut_extension(&[mp4.clone(), mkv.clone()]), "mkv");
        assert_eq!(smart_cut_extension(&[mkv, mp4]), "mkv");
    }

    #[test]
    fn only_smart_cut_reads_the_source_when_picking_a_container() {
        let mp4 = [PathBuf::from("ep01.mp4")];
        assert_eq!(preset_extension_for("smart-cut", &mp4), "mp4");
        // Lossless cut must keep MKV whatever it is handed: it accepts any
        // source codec, including ones mp4 cannot hold.
        assert_eq!(preset_extension_for("lossless-cut", &mp4), "mkv");
        assert_eq!(preset_extension_for("prores-hq", &mp4), "mov");
        assert_eq!(preset_extension_for("h264-cpu", &[PathBuf::from("a.mkv")]), "mp4");
    }

    #[test]
    fn hevc_gets_the_quicktime_tag_only_in_mp4() {
        let mp4 = PathBuf::from("clip.mp4");
        let mkv = PathBuf::from("clip.mkv");
        assert_eq!(
            mp4_codec_tag_args(&mp4, "hevc"),
            vec!["-tag:v".to_string(), "hvc1".to_string()]
        );
        // H.264 already lands as avc1, and MKV has no such tag at all.
        assert!(mp4_codec_tag_args(&mp4, "h264").is_empty());
        assert!(mp4_codec_tag_args(&mkv, "hevc").is_empty());
    }

    #[test]
    fn the_mp4_timescale_is_the_sources_own() {
        assert_eq!(mp4_video_timescale("1/24000"), Some(24_000));
        assert_eq!(mp4_video_timescale("1/15360"), Some(15_360));
        assert_eq!(mp4_video_timescale(" 1/90000 "), Some(90_000));
        // A coarse one is raised the way the MP4 muxer raises it.
        assert_eq!(mp4_video_timescale("1/1000"), Some(16_000));
        assert_eq!(mp4_video_timescale("1/30"), Some(15_360));
        for unreadable in ["", "N/A", "0/0", "1/0", "1001/24000", "x/24000"] {
            assert_eq!(mp4_video_timescale(unreadable), None, "{unreadable}");
        }
    }

    #[test]
    fn only_mp4_pieces_get_the_shared_timescale() {
        assert_eq!(
            mp4_timescale_args(&PathBuf::from("seg.mp4"), 24_000),
            vec!["-video_track_timescale".to_string(), "24000".to_string()]
        );
        assert!(mp4_timescale_args(&PathBuf::from("seg.mkv"), 24_000).is_empty());
    }

    #[test]
    fn keyframe_lines_are_read_flags_first_field_second() {
        let csv = "12.000000,K__\n12.041667,__\n";
        assert_eq!(first_keyframe_at_or_after(csv, 12.0, 0.02, 0.0), Some(12.0));
        // A non-keyframe packet at the requested time is never picked.
        assert_eq!(first_keyframe_at_or_after("12.000000,__\n", 12.0, 0.02, 0.0), None);
    }

    #[test]
    fn out_of_order_packets_still_yield_the_earliest_keyframe() {
        // Decode order: the later keyframe is listed first.
        let csv = "18.500000,K__\n12.250000,K__\n9.000000,K__\n";
        assert_eq!(first_keyframe_at_or_after(csv, 12.0, 0.02, 0.0), Some(12.25));
    }

    #[test]
    fn keyframes_within_half_a_frame_before_the_cut_still_count() {
        let csv = "11.990000,K__\n";
        assert_eq!(first_keyframe_at_or_after(csv, 12.0, 0.02, 0.0), Some(11.99));
        assert_eq!(first_keyframe_at_or_after(csv, 12.0, 0.005, 0.0), None);
    }

    #[test]
    fn an_empty_or_garbled_probe_yields_no_keyframe() {
        assert_eq!(first_keyframe_at_or_after("", 12.0, 0.02, 0.0), None);
        assert_eq!(first_keyframe_at_or_after("N/A,K__\nK__\n\n", 12.0, 0.02, 0.0), None);
    }

    #[test]
    fn a_source_that_starts_late_is_measured_from_its_first_frame() {
        // The file's timestamps begin at 1.000, so its keyframes at 1/3/5/7 are
        // 0/2/4/6 counted from the first visible frame. A cut asked for at 3.0
        // must NOT be told it landed on the keyframe printed as 3.000000 -
        // that one is two seconds into the picture.
        let csv = "1.000000,K__\n3.000000,K__\n5.000000,K__\n7.000000,K__\n";
        assert_eq!(first_keyframe_at_or_after(csv, 3.0, 0.02, 1.0), Some(4.0));
        // And the keyframe that IS at 3 seconds of picture is found there.
        assert_eq!(first_keyframe_at_or_after(csv, 2.0, 0.02, 1.0), Some(2.0));
        // With no offset the same probe output means something different.
        assert_eq!(first_keyframe_at_or_after(csv, 3.0, 0.02, 0.0), Some(3.0));
    }

    #[test]
    fn the_probe_keeps_the_containers_start_timestamp() {
        let json = r#"{"streams":[{"codec_name":"h264","width":1920,"height":1080,
            "pix_fmt":"yuv420p","r_frame_rate":"24/1","avg_frame_rate":"24/1"}],
            "format":{"start_time":"1.000000"}}"#;
        assert_eq!(parse_source_video_params(json).unwrap().start_offset, 1.0);
        // Missing, unreadable and negative starts all mean "starts at zero":
        // ffmpeg does not shift a seek for any of them either.
        for start in ["\"N/A\"", "\"-0.500000\"", "null"] {
            let json = format!(
                r#"{{"streams":[{{"codec_name":"h264","pix_fmt":"yuv420p"}}],
                   "format":{{"start_time":{start}}}}}"#
            );
            assert_eq!(parse_source_video_params(&json).unwrap().start_offset, 0.0, "{start}");
        }
        assert_eq!(
            parse_source_video_params(r#"{"streams":[{"codec_name":"h264"}]}"#)
                .unwrap()
                .start_offset,
            0.0
        );
    }

    #[test]
    fn the_audio_probe_reads_the_first_audio_stream() {
        let json = r#"{"streams":[{"codec_name":"aac","sample_rate":"48000","channels":2}]}"#;
        assert_eq!(parse_source_audio_params(json), Some(audio("aac", "48000", 2)));
        assert_eq!(parse_source_audio_params(r#"{"streams":[]}"#), None);
        assert_eq!(parse_source_audio_params("not json"), None);
    }

    #[test]
    fn merges_of_matching_sources_are_allowed() {
        let video = params("h264", "yuv420p", "24000/1001", "24000/1001");
        let sources = vec![
            profile("ep01.mkv", video.clone(), Some(audio("aac", "48000", 2))),
            profile("ep02.mkv", video.clone(), Some(audio("aac", "48000", 2))),
        ];
        assert_eq!(smart_cut_merge_mismatch(&sources), None);
        // 23.976 and 24 are the same rate for splicing purposes.
        let near = params("h264", "yuv420p", "24/1", "24/1");
        assert_eq!(
            smart_cut_merge_mismatch(&[
                profile("a.mkv", video.clone(), None),
                profile("b.mkv", near, None),
            ]),
            None
        );
        // One source, and no sources, have nothing to disagree with.
        assert_eq!(smart_cut_merge_mismatch(&[profile("a.mkv", video, None)]), None);
        assert_eq!(smart_cut_merge_mismatch(&[]), None);
    }

    #[test]
    fn merges_of_mismatched_sources_are_refused_by_name() {
        let h264 = params("h264", "yuv420p", "24/1", "24/1");
        let hevc = params("hevc", "yuv420p", "24/1", "24/1");
        let message = smart_cut_merge_mismatch(&[
            profile("a.mkv", h264.clone(), None),
            profile("b.mkv", hevc, None),
        ])
        .expect("mixed codecs must be refused");
        assert!(message.contains("video formats"), "{message}");
        assert!(message.contains("\"a.mkv\"") && message.contains("\"b.mkv\""), "{message}");

        let mut wide = h264.clone();
        wide.width = 1280;
        wide.height = 720;
        assert!(smart_cut_merge_mismatch(&[
            profile("a.mkv", h264.clone(), None),
            profile("b.mkv", wide, None),
        ])
        .is_some_and(|message| message.contains("frame sizes")));

        let ten_bit = params("h264", "yuv420p10le", "24/1", "24/1");
        assert!(smart_cut_merge_mismatch(&[
            profile("a.mkv", h264.clone(), None),
            profile("b.mkv", ten_bit, None),
        ])
        .is_some_and(|message| message.contains("colour formats")));

        let thirty = params("h264", "yuv420p", "30/1", "30/1");
        assert!(smart_cut_merge_mismatch(&[
            profile("a.mkv", h264.clone(), None),
            profile("b.mkv", thirty, None),
        ])
        .is_some_and(|message| message.contains("frame rates")));
    }

    #[test]
    fn a_silent_source_beside_a_sounded_one_is_refused_either_way_round() {
        let video = params("h264", "yuv420p", "24/1", "24/1");
        let silent_first = smart_cut_merge_mismatch(&[
            profile("silent.mkv", video.clone(), None),
            profile("sound.mkv", video.clone(), Some(audio("aac", "48000", 2))),
        ])
        .expect("a silent first clip must be refused");
        assert!(silent_first.contains("\"silent.mkv\" has no sound"), "{silent_first}");

        let silent_last = smart_cut_merge_mismatch(&[
            profile("sound.mkv", video.clone(), Some(audio("aac", "48000", 2))),
            profile("silent.mkv", video.clone(), None),
        ])
        .expect("a silent later clip must be refused too");
        assert!(silent_last.contains("\"silent.mkv\" has no sound"), "{silent_last}");

        // Different sound formats cannot be joined either.
        assert!(smart_cut_merge_mismatch(&[
            profile("a.mkv", video.clone(), Some(audio("aac", "48000", 2))),
            profile("b.mkv", video.clone(), Some(audio("ac3", "48000", 2))),
        ])
        .is_some_and(|message| message.contains("sound formats")));
        assert!(smart_cut_merge_mismatch(&[
            profile("a.mkv", video.clone(), Some(audio("aac", "48000", 2))),
            profile("b.mkv", video, Some(audio("aac", "44100", 2))),
        ])
        .is_some_and(|message| message.contains("sound layouts")));
    }

    #[test]
    fn packet_lists_read_with_or_without_ffprobes_trailing_comma() {
        // Transport streams (what the body copy is written as) come back with a
        // trailing comma on every line; MKV does not. Both are real frames.
        // The offset (the body copy's, or a source's start time) comes off.
        assert_eq!(
            parse_packet_list("101.500000,K__,\n101.750000,___,\n", 100.0),
            vec![(1.5, true), (1.75, false)]
        );
        assert_eq!(parse_packet_list("0.000000,K__\n0.167000\n", 0.0), vec![(0.0, true), (0.167, false)]);
        assert!(parse_packet_list("N/A,K__\n\nnot-a-time\n", 0.0).is_empty());
    }

    // Stored-order frame numbers of a closed-GOP x264 stream with 3 B-frames
    // and B-pyramid, a keyframe every `gop` frames: I0 P4 B2 b1 b3 P8 B6 b5 b7
    // ... and a short run before the next keyframe.
    fn pyramid_order(frames: usize, gop: usize) -> Vec<usize> {
        let mut order = Vec::with_capacity(frames);
        let mut key = 0;
        while key < frames {
            let gop_end = (key + gop).min(frames);
            order.push(key);
            let mut anchor = key;
            while anchor + 4 < gop_end {
                order.extend([anchor + 4, anchor + 2, anchor + 1, anchor + 3]);
                anchor += 4;
            }
            if anchor + 1 < gop_end {
                order.push(gop_end - 1);
                order.extend(anchor + 1..gop_end - 1);
            }
            key = gop_end;
        }
        order
    }

    fn listing(order: &[usize], fps: f64, keyframe_every: usize) -> Vec<(f64, bool)> {
        order
            .iter()
            .map(|n| (*n as f64 / fps, n % keyframe_every == 0))
            .collect()
    }

    #[test]
    fn the_body_stops_where_stored_and_shown_frames_agree() {
        let fps = 24.0;
        let packets = listing(&pyramid_order(200, 96), fps, 96);
        let half = 0.5 / fps;
        // Keyframe at 96; the clip ends just before frame 155 (154 is the last
        // frame wanted). The last clean stop at or before 154 is right after
        // anchor 152, so frames 96..=152 are copied (57) and 153..=154 re-encoded.
        let plan = plan_smart_cut_body(&packets, 96.0 / fps, 154.6 / fps, half).unwrap();
        assert_eq!(plan.frames, 57);
        assert_eq!(plan.expected.len(), 57);
        assert_eq!(plan.expected[0], 96.0 / fps);
        let mut shown: Vec<f64> = plan.expected.clone();
        shown.sort_by(f64::total_cmp);
        assert_eq!(shown.last().copied(), Some(152.0 / fps));
        assert_eq!(plan.tail_from, Some(153.0 / fps));
        assert_eq!(plan.next_keyframe, Some(192.0 / fps));
        assert_eq!(frames_between(&packets, 153.0 / fps, 154.6 / fps), 2);
    }

    #[test]
    fn a_body_ending_on_a_clean_stop_needs_no_tail() {
        let fps = 24.0;
        let packets = listing(&pyramid_order(200, 96), fps, 96);
        // Frames up to 152 wanted: the copy covers them all.
        let plan = plan_smart_cut_body(&packets, 96.0 / fps, 152.6 / fps, 0.5 / fps).unwrap();
        assert_eq!(plan.frames, 57);
        assert_eq!(plan.tail_from, None);
    }

    #[test]
    fn the_copy_never_reaches_past_the_end_even_by_stored_order() {
        let fps = 24.0;
        let packets = listing(&pyramid_order(200, 96), fps, 96);
        // Ending inside a B-frame run: every planned frame is before the end.
        for last in 97..150 {
            let end = (last as f64 + 0.6) / fps;
            let plan = plan_smart_cut_body(&packets, 96.0 / fps, end, 0.5 / fps).unwrap();
            assert!(plan.expected.iter().all(|pts| *pts < end), "{last}");
            // Copy plus tail hold exactly the frames from the keyframe to the end.
            let tail = plan.tail_from.map_or(0, |from| frames_between(&packets, from, end));
            assert_eq!(plan.frames + tail, last - 96 + 1, "{last}");
        }
    }

    #[test]
    fn open_gop_frames_before_the_keyframe_are_left_out_of_the_copy() {
        // x264 open GOP: the keyframe at 96 is stored before 93, 94, 95.
        let fps = 24.0;
        let order = [88, 92, 90, 89, 91, 96, 94, 93, 95, 100, 98, 97, 99, 104, 102, 101, 103];
        let packets = listing(&order, fps, 96);
        let plan = plan_smart_cut_body(&packets, 96.0 / fps, 101.6 / fps, 0.5 / fps).unwrap();
        // 96, 100, 98, 97, 99 copied; 101 re-encoded.
        assert_eq!(plan.frames, 5);
        assert!(plan.expected.iter().all(|pts| *pts >= 96.0 / fps));
        assert_eq!(plan.tail_from, Some(101.0 / fps));
    }

    #[test]
    fn a_listing_that_runs_out_copies_to_its_last_frame() {
        let fps = 24.0;
        let packets = listing(&pyramid_order(105, 96), fps, 96);
        // The source ends (after frame 104) before the requested end.
        let plan = plan_smart_cut_body(&packets, 96.0 / fps, 200.0 / fps, 0.5 / fps).unwrap();
        assert_eq!(plan.frames, 9);
        assert_eq!(plan.tail_from, None);
        assert_eq!(plan.next_keyframe, None);
    }

    #[test]
    fn no_plan_without_the_keyframe_in_the_listing() {
        let packets = listing(&pyramid_order(90, 96), 24.0, 96);
        assert_eq!(plan_smart_cut_body(&packets, 4.0, 5.0, 0.02), None);
        assert_eq!(plan_smart_cut_body(&[], 4.0, 5.0, 0.02), None);
    }

    #[test]
    fn the_body_seek_lands_past_the_keyframe_but_short_of_the_next() {
        assert!((smart_cut_body_seek(12.0, Some(16.0)) - 12.2).abs() < 1e-9);
        assert!((smart_cut_body_seek(12.0, None) - 12.2).abs() < 1e-9);
        // Keyframes 0.25 s apart: never past halfway.
        assert!((smart_cut_body_seek(12.0, Some(12.25)) - 12.125).abs() < 1e-9);
    }

    #[test]
    fn the_copy_check_needs_every_frame_in_place() {
        let expected = vec![4.004, 4.171, 4.087];
        let copy = |times: &[f64]| times.iter().map(|t| (*t, false)).collect::<Vec<_>>();
        assert!(smart_cut_body_matches(&expected, &copy(&[4.0040002, 4.171, 4.0869998])));
        // One keyframe interval early, one frame missing, one extra, reordered.
        assert!(!smart_cut_body_matches(&expected, &copy(&[0.0, 0.167, 0.083])));
        assert!(!smart_cut_body_matches(&expected, &copy(&[4.004, 4.171])));
        assert!(!smart_cut_body_matches(&expected, &copy(&[4.004, 4.171, 4.087, 4.046])));
        assert!(!smart_cut_body_matches(&expected, &copy(&[4.004, 4.087, 4.171])));
    }

    #[test]
    fn body_filters_match_the_codec() {
        let h264 = smart_cut_body_filters("h264");
        assert!(h264.starts_with("h264_mp4toannexb,dump_extra=freq=keyframe,"));
        assert!(h264.ends_with("noise=drop=lt(pts\\,startpts)"));
        assert_eq!(smart_cut_body_filters("hevc"), "hevc_mp4toannexb,noise=drop=lt(pts\\,startpts)");
    }

    #[test]
    fn re_encodes_start_from_the_millisecond_seek() {
        assert_eq!(millisecond_seek(4.441875), 4.442);
        assert_eq!(millisecond_seek(4.35), 4.35);
        let packets = vec![(4.333, false), (4.35, false), (4.367, false)];
        // A frame exactly on the seek point is kept, as ffmpeg keeps it.
        assert_eq!(frames_between(&packets, millisecond_seek(4.35), 4.36), 1);
    }

    #[test]
    fn frame_rates_parse_as_rationals_and_decimals() {
        assert_eq!(parse_fps_rational("24000/1001"), Some(24000.0 / 1001.0));
        assert_eq!(parse_fps_rational("25/1"), Some(25.0));
        assert_eq!(parse_fps_rational("23.976"), Some(23.976));
        assert_eq!(parse_fps_rational("0/0"), None);
        assert_eq!(parse_fps_rational(""), None);
    }

    #[test]
    fn pixel_format_depth_reads_the_suffix_not_any_digit() {
        assert_eq!(pix_fmt_bit_depth("yuv420p"), Some(8));
        assert_eq!(pix_fmt_bit_depth("nv12"), Some(8));
        // 4:1:0 chroma - "10" in the name, still 8-bit.
        assert_eq!(pix_fmt_bit_depth("yuv410p"), Some(8));
        assert_eq!(pix_fmt_bit_depth("yuv420p10le"), Some(10));
        assert_eq!(pix_fmt_bit_depth("p010le"), Some(10));
        assert_eq!(pix_fmt_bit_depth("yuv444p12le"), Some(12));
        assert_eq!(pix_fmt_bit_depth(""), None);
    }

    #[test]
    fn the_head_encoder_matrix_matches_the_source_family() {
        let h264_8bit = smart_cut_head_encoder_args("h264", "yuv420p").unwrap();
        assert_eq!(
            h264_8bit,
            vec!["-c:v", "libx264", "-preset", "medium", "-crf", "12", "-pix_fmt", "yuv420p"]
        );

        let h264_10bit = smart_cut_head_encoder_args("h264", "yuv420p10le").unwrap();
        assert_eq!(
            h264_10bit,
            vec![
                "-c:v", "libx264", "-preset", "medium", "-crf", "12", "-profile:v", "high10",
                "-pix_fmt", "yuv420p10le"
            ]
        );

        let hevc_8bit = smart_cut_head_encoder_args("hevc", "yuv420p").unwrap();
        assert_eq!(
            hevc_8bit,
            vec!["-c:v", "libx265", "-preset", "medium", "-crf", "14", "-pix_fmt", "yuv420p"]
        );

        for pix_fmt in ["yuv420p10le", "p010le"] {
            let hevc_10bit = smart_cut_head_encoder_args("hevc", pix_fmt).unwrap();
            assert_eq!(
                hevc_10bit,
                vec![
                    "-c:v", "libx265", "-preset", "medium", "-crf", "14", "-pix_fmt",
                    "yuv420p10le"
                ],
                "{pix_fmt}"
            );
        }
    }

    #[test]
    fn unsupported_codecs_and_depths_refuse_with_the_alternatives() {
        let av1 = smart_cut_head_encoder_args("av1", "yuv420p10le").unwrap_err();
        assert!(av1.starts_with("Smart cut can't splice this source's video format (av1)."), "{av1}");
        assert!(av1.contains("Lossless cut"), "{av1}");
        assert!(av1.contains("frame-accurate"), "{av1}");

        for codec in ["vp9", "mpeg4", "prores"] {
            assert!(smart_cut_head_encoder_args(codec, "yuv420p").is_err(), "{codec}");
        }

        // Right codec family, depth we will not re-encode blind.
        let deep = smart_cut_head_encoder_args("hevc", "yuv444p12le").unwrap_err();
        assert!(deep.contains("(hevc yuv444p12le)"), "{deep}");
        assert!(smart_cut_head_encoder_args("", "").is_err());
    }

    #[test]
    fn constant_frame_rate_sources_pass_and_variable_ones_refuse() {
        let ntsc = params("h264", "yuv420p", "24000/1001", "24000/1001");
        assert_eq!(smart_cut_fps(&ntsc).unwrap(), 24000.0 / 1001.0);

        // Under 1% apart (23.976 vs 24) is still treated as constant.
        let close = params("h264", "yuv420p", "24000/1001", "24/1");
        assert!(smart_cut_fps(&close).is_ok());

        for (avg, r) in [("24000/1001", "30000/1001"), ("0/0", "24/1"), ("", "")] {
            let vfr = params("h264", "yuv420p", avg, r);
            let error = smart_cut_fps(&vfr).unwrap_err();
            assert!(error.contains("(variable frame rate)"), "{avg}/{r}: {error}");
        }
    }

    #[test]
    fn the_stream_probe_reads_the_first_video_stream() {
        let json = r#"{"streams":[{"codec_name":"hevc","width":1920,"height":1080,
            "pix_fmt":"yuv420p10le","r_frame_rate":"24000/1001","avg_frame_rate":"24000/1001",
            "time_base":"1/24000"}],
            "format":{"start_time":"0.000000"}}"#;
        assert_eq!(
            parse_source_video_params(json).unwrap(),
            params("hevc", "yuv420p10le", "24000/1001", "24000/1001")
        );
        assert!(parse_source_video_params(r#"{"streams":[]}"#).is_err());
        assert!(parse_source_video_params("not json").is_err());
    }
}

// Corrected (start, duration) for a clip cut. The 1.5/fps offset guarantees we
// skip the last frame of the previous clip, which is often included due to
// exact-boundary floating-point rounding; non-trivial durations are trimmed by
// 15ms for the same reason at the tail.
fn padded_clip_range(clip: &ExportClip) -> (f64, f64) {
    let fps = clip.fps.filter(|f| *f > 0.0).unwrap_or(24.0);
    let offset = 1.5 / fps;
    let start = clip.start + offset;
    let raw_duration = (clip.end - start).max(0.0);
    let duration = if raw_duration > 0.05 {
        raw_duration - 0.015
    } else {
        raw_duration
    };
    (start, duration)
}

// Which source frames a clip export keeps. One rule for every mode (smart cut,
// re-encoded single clips, re-encoded merges and the merged preview): every
// frame that starts at or after the millisecond seek point and before
// `start + duration`, with (start, duration) from padded_clip_range. Returned
// as (from, to), counted from the source's first visible frame.
//
// Re-encodes used to end on a time limit instead, measured from wherever the
// first kept frame landed: about half a frame after `start`, because of the
// 1.5-frame start offset. That moved the end half a frame late, and the frame
// that opens the next scene (only 15 ms past the end) came along in most
// merged clips and in a third to half of single clips; ffmpeg's rounding of
// the first frame onto the output frame grid also dropped a clip's own last
// frame now and then. Every re-encode now stops on this frame count instead,
// counted from where ffmpeg's seek really lands (seek_on_source_clock: the
// same point except on a coarse source clock).
fn clip_frame_bounds(start: f64, duration: f64) -> (f64, f64) {
    (millisecond_seek(start), start + duration)
}

// How many frames of a frame listing (see parse_packet_list) a clip keeps.
// The tests check every other count against this.
#[cfg(test)]
fn clip_frame_count(packets: &[(f64, bool)], start: f64, duration: f64) -> usize {
    let (from, to) = clip_frame_bounds(start, duration);
    frames_between(packets, from, to)
}

// The same count from a listing read around the clip, or None when it cannot
// be trusted: it does not reach back to the clip's first frame (unreadable, or
// an index that lies) or holds none of the clip.
#[cfg(test)]
fn listed_clip_frame_count(packets: &[(f64, bool)], start: f64, duration: f64) -> Option<usize> {
    let (from, to) = clip_frame_bounds(start, duration);
    listed_frames_between(packets, from, to)
}

fn listed_frames_between(packets: &[(f64, bool)], from: f64, to: f64) -> Option<usize> {
    let covers_start = packets.iter().any(|(pts, _)| *pts <= from);
    Some(frames_between(packets, from, to)).filter(|count| covers_start && *count > 0)
}

// The length of one step of a source's clock (its video time base, "1/600"
// -> 1/600 s), if it reads as one.
fn source_clock_tick(params: &SourceVideoParams) -> Option<f64> {
    let (num, den) = params.time_base.trim().split_once('/')?;
    let (num, den): (f64, f64) = (num.trim().parse().ok()?, den.trim().parse().ok()?);
    (num > 0.0 && den > 0.0).then(|| num / den)
}

// Where a re-encode's seek really starts: ffmpeg rounds the millisecond start
// to the nearest step of the source's clock. On the usual clocks (MKV's
// milliseconds, MP4's 1/24000 s or finer) that moves nothing. On a coarse
// clock (1/600 s, common in phone recordings) it can take in a frame up to
// 0.8 ms before the millisecond start, and the frame count has to start there
// too or the clip ends one frame early (measured). The microsecond allowance
// covers ffprobe printing times to the microsecond.
fn seek_on_source_clock(from: f64, tick: Option<f64>) -> f64 {
    match tick.filter(|tick| tick.is_finite() && *tick > 0.0) {
        Some(tick) => (from / tick).round() * tick - 1e-6,
        None => from,
    }
}

// The same count worked out from the frame rate alone, for when the listing
// cannot be read: frame k starts at k / fps. Exact on a constant-rate source.
// The tiny allowance keeps a frame that sits exactly on a bound on the side the
// rule puts it (kept at `from`, left out at `to`) despite floating-point error.
// Never below one frame.
fn clip_frame_count_at_rate(start: f64, duration: f64, fps: f64) -> usize {
    let (from, to) = clip_frame_bounds(start, duration);
    let first = (from.max(0.0) * fps - 1e-6).ceil();
    let end = (to * fps - 1e-6).ceil();
    (end - first).max(1.0) as usize
}

// The frame rate a source's picture really runs at. The source's own rate wins
// over the one the UI sent, which can be rounded (24 for a 23.976 source). The
// nominal rate is exact on a constant-rate source; when it and the average
// disagree by more than 1% the source is variable-rate and the average is the
// better guess.
fn source_frame_rate(params: &SourceVideoParams) -> Option<f64> {
    let nominal = parse_fps_rational(&params.r_frame_rate);
    let average = parse_fps_rational(&params.avg_frame_rate);
    match (nominal, average) {
        (Some(n), Some(a)) if (n - a).abs() / n.max(a) > 0.01 => Some(a),
        (Some(n), _) => Some(n),
        (None, a) => a,
    }
}

// The rate a clip's frames are timed at: the source's own, else the UI's, else
// 24.
fn clip_fps(params: Option<&SourceVideoParams>, ui_fps: Option<f64>) -> f64 {
    params
        .and_then(source_frame_rate)
        .or(ui_fps)
        .filter(|fps| fps.is_finite() && *fps > 0.0)
        .unwrap_or(24.0)
}

// The frames a re-encoded clip keeps (clip_frame_bounds): how many, and how
// long they play for.
#[derive(Clone, Copy, Debug, PartialEq)]
struct ClipFrames {
    count: usize,
    length: f64,
}

impl ClipFrames {
    // `count` frames on a constant-rate grid.
    fn at_rate(count: usize, fps: f64) -> ClipFrames {
        ClipFrames { count, length: count as f64 / fps }
    }

    // How long the clip's picture runs.
    fn length(&self) -> f64 {
        self.length
    }

    // The time limit that goes with the frame cap: it ends the sound, and
    // stays clear of the picture. ffmpeg puts a re-encoded clip's first frame
    // at 0 or one frame in (rounding the half-frame start offset onto the
    // frame grid), so the last frame starts at most `count` frames in; half a
    // frame more never cuts it. The sound ends within half a frame of the
    // picture either way (plus up to one AAC packet).
    fn time_limit(&self) -> f64 {
        self.length * (self.count as f64 + 0.5) / self.count.max(1) as f64
    }
}

// A clip's frames in a listing that can be trusted (listed_clip_frame_count),
// timed the way ffmpeg's concat filter times a piece of picture: the span from
// its first frame to its last, stretched by one average frame. On a
// constant-rate source that is exactly count / fps. On a variable-rate source
// it follows the stretch the clip sits in rather than the file's average rate;
// timed at the average, a clip from a fast stretch got sound far longer than
// its picture, and one from a slow stretch far shorter. A single frame is
// timed at `fps`. `tick` is the source's clock step (seek_on_source_clock).
fn listed_clip_frames(
    packets: &[(f64, bool)],
    start: f64,
    duration: f64,
    fps: f64,
    tick: Option<f64>,
) -> Option<ClipFrames> {
    let (from, to) = clip_frame_bounds(start, duration);
    let from = seek_on_source_clock(from, tick);
    let count = listed_frames_between(packets, from, to)?;
    let kept = packets.iter().map(|(pts, _)| *pts).filter(|pts| *pts >= from && *pts < to);
    let (first, last) = kept.fold((f64::INFINITY, f64::NEG_INFINITY), |(lo, hi), pts| {
        (lo.min(pts), hi.max(pts))
    });
    if count < 2 || last <= first {
        return Some(ClipFrames::at_rate(count, fps));
    }
    Some(ClipFrames { count, length: (last - first) * count as f64 / (count - 1) as f64 })
}

// The time limit of a re-encoded single clip (see ClipFrames::time_limit). An
// output option, so it goes after `-i`.
fn reencode_clip_time_args(frames: &ClipFrames) -> Vec<String> {
    vec!["-t".to_string(), format!("{:.6}", frames.time_limit())]
}

// The video filter of a re-encoded single clip: the frame cap, then the color
// tags (setparams_filter). The cap sits in the filter rather than in
// `-frames:v` because ffmpeg ends the whole file when `-frames:v` is reached,
// cutting the sound at the start of the last frame (up to 59 ms short of the
// picture, measured); a filter ends only the picture, and the time limit ends
// the sound. The filter sees the frames from the seek point on, so the cap
// counts from the clip's first frame.
fn reencode_clip_video_filter(frames: &ClipFrames, color: &ColorMetadata) -> String {
    format!("trim=end_frame={},{}", frames.count, setparams_filter(color))
}

// The frames a re-encoded clip of `input` keeps, counted on the source's own
// frame listing exactly as smart cut counts them, so every export mode ends on
// the same frame, and every real frame is kept on a variable-rate source too.
// `params` is the source's stream probe (None if it could not be read). Falls
// back to counting at the frame rate when the listing cannot be used.
fn probe_clip_frames(
    ffprobe: &Path,
    input: &Path,
    params: Option<&SourceVideoParams>,
    ui_fps: Option<f64>,
    start: f64,
    duration: f64,
) -> ClipFrames {
    let fps = clip_fps(params, ui_fps);
    let start_offset = params.map_or(0.0, |params| params.start_offset);
    let packets = probe_clip_listing(ffprobe, input, start, start + duration, start_offset)
        .map(|csv| parse_packet_list(&csv, start_offset))
        .unwrap_or_default();
    let tick = params.and_then(source_clock_tick);
    listed_clip_frames(&packets, start, duration, fps, tick)
        .unwrap_or_else(|| ClipFrames::at_rate(clip_frame_count_at_rate(start, duration, fps), fps))
}

// Every merged clip's frames, in merge order. One stream probe per distinct
// source, one frame listing per clip.
fn probe_merge_clip_frames(
    ffprobe: &Path,
    clips: &[ExportClip],
    input_paths: &[PathBuf],
    input_index_for_clip: &[usize],
) -> Vec<ClipFrames> {
    let params: Vec<Option<SourceVideoParams>> = input_paths
        .iter()
        .map(|path| probe_source_video_params(ffprobe, path).ok())
        .collect();
    clips
        .iter()
        .zip(input_index_for_clip)
        .map(|(clip, &source)| {
            let (start, duration) = padded_clip_range(clip);
            probe_clip_frames(
                ffprobe,
                &input_paths[source],
                params[source].as_ref(),
                clip.fps,
                start,
                duration,
            )
        })
        .collect()
}

// How far before a merged clip its coarse keyframe seek lands (2 to 3 s, see
// merge_clip_seek). Long enough that the decoder has settled (open-GOP leading
// frames, AAC overlap after a seek) well before the first kept frame.
const MERGE_SEEK_PREROLL_SECS: u64 = 2;

// Neighbouring clips in a merge (same source, in playback order) share one
// opened input when the stretch between them is at most this long: decoding
// through a few seconds costs less than opening the source again and decoding
// another preroll.
const MERGE_SHARED_INPUT_MAX_GAP_SECS: f64 = 4.0;

// Every opened input keeps its own decoder and buffers alive for the whole
// merge: measured at roughly 10 to 15 MB each for a 1080p H.264 source (a
// 30-clip libx264 merge peaked at 1.5 GB against 1.1 GB for 2 clips, 80 clips
// at 2.3 GB). Past this many inputs the closest neighbouring clips are folded
// onto shared inputs, so a huge merge stays near 2 GB; the price is decoding
// the stretch between folded clips (80 clips a minute apart, folded to 64
// inputs: 84 s and 1.9 GB instead of 69 s and 2.3 GB, against 207 s for the
// old unseeked graph).
const MERGE_MAX_INPUTS: usize = 64;

// A clip start as whole milliseconds, rounded exactly as the `{start:.3}` the
// old single-input graph trimmed at.
fn merge_start_millis(start: f64) -> u64 {
    format!("{:.3}", start.max(0.0))
        .parse::<f64>()
        .map(|value| (value * 1000.0).round() as u64)
        .unwrap_or(0)
}

// The coarse keyframe seek placed before `-i` for an input whose first clip
// starts at `start`: whole seconds, 2 to 3 s ahead of the cut. 0 = no seek.
fn merge_coarse_seek_secs(start: f64) -> u64 {
    (merge_start_millis(start) / 1000).saturating_sub(MERGE_SEEK_PREROLL_SECS)
}

// Where the trim filter cuts a clip starting at `start` on an input opened
// with a `coarse_secs` seek: the exact millisecond remainder.
fn merge_fine_offset(start: f64, coarse_secs: u64) -> String {
    let fine_ms = merge_start_millis(start).saturating_sub(coarse_secs * 1000);
    format!("{}.{:03}", fine_ms / 1000, fine_ms % 1000)
}

// Splits a merged clip's start into the dual seek: a coarse keyframe seek
// placed before `-i`, in whole seconds 2 to 3 s ahead of the cut, and the
// precise remainder that the trim filter decodes forward to. Both parts are
// exact millisecond decimals that add up to the same `{start:.3}` the old
// single-input graph trimmed at, so the kept frames are the same. Whole seconds
// convert exactly into every stream timebase and sample rate, so the split
// never moves the cut by a rounding step. Returns (coarse seconds, precise
// remainder); coarse 0 means "no input seek". The graph builder applies the
// same two steps per input; this one-clip form pins the arithmetic in tests.
#[cfg(test)]
fn merge_clip_seek(start: f64) -> (u64, String) {
    let coarse_secs = merge_coarse_seek_secs(start);
    (coarse_secs, merge_fine_offset(start, coarse_secs))
}

// The gap between the end of one run of clips and the start of the next, if
// the two could be read from one input: same source, and the second starts at
// or after the end of the first. A clip that starts earlier would need the
// source to run backwards, so it always gets its own input.
fn merge_run_gap(
    runs: &[Vec<usize>],
    run: usize,
    ranges: &[(f64, f64)],
    input_index_for_clip: &[usize],
) -> Option<f64> {
    let last = *runs[run].last()?;
    let next = *runs.get(run + 1)?.first()?;
    if input_index_for_clip[last] != input_index_for_clip[next] {
        return None;
    }
    let gap = ranges[next].0 - ranges[last].1;
    (gap >= 0.0).then_some(gap)
}

// Groups the merge, in its own order, into runs of clips that are read from
// one opened input. Returns the clip indices of each run.
fn merge_input_runs(clips: &[ExportClip], input_index_for_clip: &[usize]) -> Vec<Vec<usize>> {
    let ranges: Vec<(f64, f64)> = clips
        .iter()
        .map(|clip| {
            let (start, duration) = padded_clip_range(clip);
            (start, start + duration)
        })
        .collect();
    let mut runs: Vec<Vec<usize>> = (0..clips.len()).map(|i| vec![i]).collect();

    let mut run = 0;
    while run + 1 < runs.len() {
        match merge_run_gap(&runs, run, &ranges, input_index_for_clip) {
            Some(gap) if gap <= MERGE_SHARED_INPUT_MAX_GAP_SECS => {
                let next = runs.remove(run + 1);
                runs[run].extend(next);
            }
            _ => run += 1,
        }
    }

    while runs.len() > MERGE_MAX_INPUTS {
        let closest = (0..runs.len() - 1)
            .filter_map(|run| {
                merge_run_gap(&runs, run, &ranges, input_index_for_clip).map(|gap| (run, gap))
            })
            .min_by(|a, b| a.1.total_cmp(&b.1));
        let Some((run, _)) = closest else { break };
        let next = runs.remove(run + 1);
        runs[run].extend(next);
    }
    runs
}

// Inputs and per-clip filter chains shared by the merged export and the merged
// preview. Each caller appends its own concat node and encoder settings.
struct MergeGraph {
    input_args: Vec<String>,
    filter_parts: Vec<String>,
    concat_inputs: String,
    total_duration: f64,
    any_has_audio: bool,
}

// Each run of merged clips (see merge_input_runs; usually one clip) gets its
// OWN ffmpeg input, opened with a coarse `-ss` before `-i` (dual seek, see
// docs/agent/CLAUDE-NOTES.md). A single shared input with trim filters has no
// seek at all, so ffmpeg decoded the source from t=0 up to the last clip:
// minutes of dead decoding for a clip deep in a movie, with the progress bar
// frozen the whole time. The trim filter still does the precise,
// frame-accurate part, from the same raw source times (padded_clip_range), and
// decoding stays in software.
//
// Each clip's picture is cut to exactly its frames (clip_frame_bounds, the same
// frames smart cut keeps): from the trim start, `clip_frames` of them. Its
// sound (or the silence standing in for a source without sound) is cut to
// exactly that many frames' length, so every clip hands over to the next with
// no gap in the sound: cut shorter, the join played the shortfall as silence
// (13 to 40 ms per join). `clip_frames` comes from probe_merge_clip_frames; a
// clip without an entry is counted at the rate the UI sent. All of this happens
// in the filter graph, before any encoder, so every preset and the GPU and CPU
// paths get the same frames.
fn build_merge_graph(
    clips: &[ExportClip],
    input_paths: &[PathBuf],
    input_index_for_clip: &[usize],
    input_has_audio: &[bool],
    clip_frames: &[ClipFrames],
) -> MergeGraph {
    let any_has_audio = input_has_audio.iter().any(|&h| h);
    let runs = merge_input_runs(clips, input_index_for_clip);
    let mut input_args: Vec<String> = Vec::with_capacity(runs.len() * 4);
    // Per clip: the ffmpeg input it is read from and its trim start there.
    let mut clip_input: Vec<(usize, String)> = vec![(0, String::new()); clips.len()];
    for (input_no, run) in runs.iter().enumerate() {
        let (first_start, _) = padded_clip_range(&clips[run[0]]);
        let coarse_secs = merge_coarse_seek_secs(first_start);
        if coarse_secs > 0 {
            input_args.push("-ss".to_string());
            input_args.push(coarse_secs.to_string());
        }
        input_args.push("-i".to_string());
        input_args.push(input_paths[input_index_for_clip[run[0]]].to_string_lossy().to_string());
        for &i in run {
            let (start, _) = padded_clip_range(&clips[i]);
            clip_input[i] = (input_no, merge_fine_offset(start, coarse_secs));
        }
    }

    let mut filter_parts: Vec<String> = Vec::new();
    let mut concat_inputs = String::new();
    let mut total_duration = 0.0_f64;
    for (i, clip) in clips.iter().enumerate() {
        let source_idx = input_index_for_clip[i];
        let frames = clip_frames.get(i).copied().unwrap_or_else(|| {
            let (start, duration) = padded_clip_range(clip);
            let fps = clip_fps(None, clip.fps);
            ClipFrames::at_rate(clip_frame_count_at_rate(start, duration, fps), fps)
        });
        let (count, length) = (frames.count, frames.length());
        total_duration += length;
        let (input_no, fine) = &clip_input[i];
        // No time limit on the picture: a trim duration counts from the first
        // frame kept, which sits up to a frame after the start, so it ran half
        // a frame long and let the next scene's first frame in.
        filter_parts.push(format!(
            "[{input_no}:v]trim=start={fine},setpts=PTS-STARTPTS,trim=end_frame={count}[v{i}]"
        ));
        if any_has_audio {
            if input_has_audio[source_idx] {
                filter_parts.push(format!(
                    "[{input_no}:a]atrim=start={fine}:duration={length:.6},asetpts=PTS-STARTPTS[a{i}]"
                ));
            } else {
                filter_parts.push(format!(
                    "anullsrc=channel_layout=stereo:sample_rate=44100,atrim=duration={length:.6},asetpts=PTS-STARTPTS[a{i}]"
                ));
            }
            concat_inputs.push_str(&format!("[v{i}][a{i}]"));
        } else {
            concat_inputs.push_str(&format!("[v{i}]"));
        }
    }
    MergeGraph {
        input_args,
        filter_parts,
        concat_inputs,
        total_duration,
        any_has_audio,
    }
}

#[cfg(test)]
mod merge_graph_tests {
    use super::{build_merge_graph, merge_clip_seek, padded_clip_range, ExportClip};
    use std::path::PathBuf;

    fn clip(source: &str, start: f64, end: f64) -> ExportClip {
        ExportClip { source: source.to_string(), start, end, fps: Some(24.0) }
    }

    fn millis(text: &str) -> u64 {
        (text.parse::<f64>().unwrap() * 1000.0).round() as u64
    }

    #[test]
    fn the_split_seek_adds_up_to_the_old_trim_start_exactly() {
        for start in [0.0, 0.0625, 1.5, 2.9994, 3.2, 300.0625, 5400.123456, 5999.9996] {
            let (coarse, fine) = merge_clip_seek(start);
            let old = format!("{start:.3}");
            assert_eq!(coarse * 1000 + millis(&fine), millis(&old), "start {start}");
        }
    }

    #[test]
    fn a_deep_clip_seeks_two_to_three_seconds_ahead() {
        let (coarse, fine) = merge_clip_seek(5400.5);
        assert_eq!(coarse, 5398);
        assert_eq!(fine, "2.500");
        let (coarse, fine) = merge_clip_seek(300.999);
        assert_eq!(coarse, 298);
        assert_eq!(fine, "2.999");
    }

    #[test]
    fn a_clip_near_the_start_keeps_the_old_unseeked_trim() {
        for start in [0.0, 1.5, 2.999] {
            let (coarse, fine) = merge_clip_seek(start);
            assert_eq!(coarse, 0);
            assert_eq!(fine, format!("{start:.3}"));
        }
    }

    #[test]
    fn every_clip_gets_its_own_seeked_input() {
        let clips = vec![clip("a.mkv", 300.0, 303.0), clip("a.mkv", 1.0, 4.0), clip("b.mkv", 5400.0, 5403.0)];
        let paths = vec![PathBuf::from("a.mkv"), PathBuf::from("b.mkv")];
        let graph = build_merge_graph(&clips, &paths, &[0, 0, 1], &[true, false], &[]);

        assert_eq!(
            graph.input_args,
            ["-ss", "298", "-i", "a.mkv", "-i", "a.mkv", "-ss", "5398", "-i", "b.mkv"]
        );
        let (start0, _) = padded_clip_range(&clips[0]);
        let (_, fine0) = merge_clip_seek(start0);
        // Scene 300-303 s at the 24 fps the UI sent: frames 7202 (300.083 s,
        // after the 1.5-frame start offset) to 7271. Frame 7272 sits exactly
        // on 303 s and opens the next scene, so it stays out: 70 frames.
        assert_eq!(
            graph.filter_parts[0],
            format!("[0:v]trim=start={fine0},setpts=PTS-STARTPTS,trim=end_frame=70[v0]")
        );
        // ...and the sound runs exactly as long as those 70 frames.
        assert_eq!(
            graph.filter_parts[1],
            format!("[0:a]atrim=start={fine0}:duration=2.916667,asetpts=PTS-STARTPTS[a0]")
        );
        assert!(graph.filter_parts[1].starts_with(&format!("[0:a]atrim=start={fine0}:")));
        // The unseeked clip trims at exactly the old absolute start.
        let (start1, _) = padded_clip_range(&clips[1]);
        assert!(graph.filter_parts[2].starts_with(&format!("[1:v]trim=start={start1:.3},")));
        // A source without audio is padded with silence, as long as its picture.
        assert!(graph.filter_parts[5].starts_with("anullsrc="));
        assert!(graph.filter_parts[5].contains("atrim=duration=2.916667,"));
        assert!(graph.filter_parts[5].ends_with("[a2]"));
        assert_eq!(graph.concat_inputs, "[v0][a0][v1][a1][v2][a2]");
        assert!(graph.any_has_audio);
    }

    fn input_count(graph: &super::MergeGraph) -> usize {
        graph.input_args.iter().filter(|arg| *arg == "-i").count()
    }

    #[test]
    fn neighbouring_clips_share_one_seeked_input() {
        // Scenes 100-103 s and 104-107 s: about a second apart in the same file.
        let clips = vec![clip("a.mkv", 100.0, 103.0), clip("a.mkv", 104.0, 107.0)];
        let paths = vec![PathBuf::from("a.mkv")];
        let graph = build_merge_graph(&clips, &paths, &[0, 0], &[true], &[]);

        assert_eq!(graph.input_args, ["-ss", "98", "-i", "a.mkv"]);
        // Both trims sit on input 0, each at its exact offset from the 98 s
        // seek: the old absolute trim start minus 98 s.
        let offset_from_seek = |clip: &ExportClip| {
            let (start, _) = padded_clip_range(clip);
            let ms = millis(&format!("{start:.3}")) - 98_000;
            format!("{}.{:03}", ms / 1000, ms % 1000)
        };
        let (fine0, fine1) = (offset_from_seek(&clips[0]), offset_from_seek(&clips[1]));
        assert!(fine0.starts_with("2.06") && fine1.starts_with("6.06"), "{fine0} {fine1}");
        assert!(graph.filter_parts[0].starts_with(&format!("[0:v]trim=start={fine0},")));
        assert!(graph.filter_parts[1].starts_with(&format!("[0:a]atrim=start={fine0}:")));
        assert!(graph.filter_parts[2].starts_with(&format!("[0:v]trim=start={fine1},")));
        assert!(graph.filter_parts[3].starts_with(&format!("[0:a]atrim=start={fine1}:")));
        assert_eq!(graph.concat_inputs, "[v0][a0][v1][a1]");
    }

    #[test]
    fn far_apart_or_backward_clips_get_their_own_inputs() {
        let clips = vec![
            clip("a.mkv", 100.0, 103.0),
            clip("a.mkv", 600.0, 603.0),
            clip("a.mkv", 300.0, 303.0),
        ];
        let paths = vec![PathBuf::from("a.mkv")];
        let graph = build_merge_graph(&clips, &paths, &[0, 0, 0], &[false], &[]);
        assert_eq!(
            graph.input_args,
            ["-ss", "98", "-i", "a.mkv", "-ss", "598", "-i", "a.mkv", "-ss", "298", "-i", "a.mkv"]
        );
        assert!(graph.filter_parts[0].starts_with("[0:v]trim=start=2.06"));
        assert!(graph.filter_parts[1].starts_with("[1:v]trim=start=2.06"));
        assert!(graph.filter_parts[2].starts_with("[2:v]trim=start=2.06"));
    }

    #[test]
    fn a_long_merge_folds_the_closest_clips_to_cap_open_inputs() {
        // Two more scenes than the cap, a minute apart, except two pairs that
        // are closer together.
        let count = super::MERGE_MAX_INPUTS + 2;
        let mut starts: Vec<f64> = (0..count).map(|k| 100.0 + 60.0 * k as f64).collect();
        starts[5] = starts[4] + 10.0;
        starts[21] = starts[20] + 12.0;
        let clips: Vec<ExportClip> = starts.iter().map(|&s| clip("a.mkv", s, s + 3.0)).collect();
        let paths = vec![PathBuf::from("a.mkv")];
        let graph = build_merge_graph(&clips, &paths, &vec![0; count], &[false], &[]);

        assert_eq!(input_count(&graph), super::MERGE_MAX_INPUTS);
        // Every clip still has its own trim, in merge order.
        assert_eq!(graph.filter_parts.len(), count);
        assert_eq!(graph.concat_inputs, (0..count).map(|i| format!("[v{i}]")).collect::<String>());
        // The closest pair was folded first: clip 5 reads from clip 4's input.
        let input_of = |part: &str| part[1..part.find(':').unwrap()].parse::<usize>().unwrap();
        assert_eq!(input_of(&graph.filter_parts[4]), input_of(&graph.filter_parts[5]));
        assert_eq!(input_of(&graph.filter_parts[20]), input_of(&graph.filter_parts[21]));
    }

    #[test]
    fn a_backward_merge_cannot_fold_and_keeps_one_input_per_clip() {
        let count = super::MERGE_MAX_INPUTS + 8;
        let clips: Vec<ExportClip> = (0..count)
            .rev()
            .map(|k| clip("a.mkv", 100.0 + 60.0 * k as f64, 103.0 + 60.0 * k as f64))
            .collect();
        let paths = vec![PathBuf::from("a.mkv")];
        let graph = build_merge_graph(&clips, &paths, &vec![0; count], &[false], &[]);
        assert_eq!(input_count(&graph), count);
    }

    // DEVTOOL, skipped by default: prints the merge inputs and filter chains
    // the app builds for a clip list, so a scratch benchmark can run the exact
    // command against a real source. MERGE_GRAPH_CLIPS holds JSON
    // [{"source","start","end","fps","hasAudio","sourceFps"}]. With
    // MERGE_GRAPH_FFPROBE set to an ffprobe path, every source is probed exactly
    // as the app probes it (sound, frame rate, each clip's frame listing).
    // Without it, "hasAudio" (default true) and "sourceFps" (default: the UI
    // rate) stand in, and each clip is counted at that rate.
    //   cargo test merge_graph_devtool -- --ignored --nocapture
    #[test]
    #[ignore]
    fn merge_graph_devtool() {
        use super::{clip_frame_count_at_rate, probe_merge_clip_frames, ClipFrames};
        let Ok(spec) = std::env::var("MERGE_GRAPH_CLIPS") else { return };
        let ffprobe = std::env::var("MERGE_GRAPH_FFPROBE").ok().map(PathBuf::from);
        let raw: Vec<serde_json::Value> = serde_json::from_str(&spec).unwrap();
        let clips: Vec<ExportClip> = raw
            .iter()
            .map(|c| ExportClip {
                source: c["source"].as_str().unwrap().to_string(),
                start: c["start"].as_f64().unwrap(),
                end: c["end"].as_f64().unwrap(),
                fps: c["fps"].as_f64(),
            })
            .collect();
        let mut paths: Vec<PathBuf> = Vec::new();
        let mut has_audio: Vec<bool> = Vec::new();
        let mut index_for_clip: Vec<usize> = Vec::new();
        for c in &raw {
            let path = PathBuf::from(c["source"].as_str().unwrap());
            let index = paths.iter().position(|p| *p == path).unwrap_or_else(|| {
                has_audio.push(match &ffprobe {
                    Some(ffprobe) => crate::probe_has_audio_stream(ffprobe, &path).unwrap_or(false),
                    None => c["hasAudio"].as_bool().unwrap_or(true),
                });
                paths.push(path);
                paths.len() - 1
            });
            index_for_clip.push(index);
        }
        let clip_frames: Vec<ClipFrames> = match &ffprobe {
            Some(ffprobe) => probe_merge_clip_frames(ffprobe, &clips, &paths, &index_for_clip),
            None => clips
                .iter()
                .zip(&raw)
                .map(|(clip, c)| {
                    let fps = c["sourceFps"].as_f64().or(clip.fps).unwrap_or(24.0);
                    let (start, duration) = padded_clip_range(clip);
                    ClipFrames::at_rate(clip_frame_count_at_rate(start, duration, fps), fps)
                })
                .collect(),
        };
        let graph = build_merge_graph(&clips, &paths, &index_for_clip, &has_audio, &clip_frames);
        println!(
            "MERGE_GRAPH {}",
            serde_json::json!({
                "inputArgs": graph.input_args,
                "filterParts": graph.filter_parts,
                "concatInputs": graph.concat_inputs,
                "totalDuration": graph.total_duration,
            })
        );
    }

    #[test]
    fn a_silent_merge_concats_video_only() {
        let clips = vec![clip("a.mkv", 10.0, 12.0), clip("a.mkv", 20.0, 22.0)];
        let paths = vec![PathBuf::from("a.mkv")];
        let graph = build_merge_graph(&clips, &paths, &[0, 0], &[false], &[]);
        assert_eq!(graph.filter_parts.len(), 2);
        assert_eq!(graph.concat_inputs, "[v0][v1]");
        assert!(!graph.any_has_audio);
    }

    #[test]
    fn each_clip_keeps_its_counted_frames_and_sound_of_the_same_length() {
        use super::ClipFrames;
        let clips = vec![
            ExportClip { source: "a.mkv".into(), start: 10.0, end: 12.5004, fps: Some(23.976) },
            ExportClip { source: "a.mkv".into(), start: 40.0, end: 42.0, fps: Some(23.976) },
        ];
        let paths = vec![PathBuf::from("a.mkv")];
        let ntsc = 24000.0 / 1001.0;
        // The counts the frame listing gave, at the source's real 23.976 fps.
        let frames = [ClipFrames::at_rate(58, ntsc), ClipFrames::at_rate(46, ntsc)];
        let graph = build_merge_graph(&clips, &paths, &[0, 0], &[true], &frames);
        // No time limit on the picture, just the frame cap.
        assert!(graph.filter_parts[0].ends_with(",setpts=PTS-STARTPTS,trim=end_frame=58[v0]"), "{}", graph.filter_parts[0]);
        assert!(!graph.filter_parts[0].contains("duration"), "{}", graph.filter_parts[0]);
        // 58 frames at 23.976 fps last 2.419083 s; the sound is cut to that.
        assert!(graph.filter_parts[1].contains(":duration=2.419083,"), "{}", graph.filter_parts[1]);
        assert!(graph.filter_parts[2].ends_with(",trim=end_frame=46[v1]"), "{}", graph.filter_parts[2]);
        assert!(graph.filter_parts[3].contains(":duration=1.918583,"), "{}", graph.filter_parts[3]);
        assert!((graph.total_duration - 104.0 / ntsc).abs() < 1e-9);
    }
}

#[cfg(test)]
mod clip_frame_tests {
    use super::{
        clip_fps, clip_frame_bounds, clip_frame_count, clip_frame_count_at_rate,
        listed_clip_frame_count, listed_clip_frames, padded_clip_range, reencode_clip_time_args,
        reencode_clip_video_filter, seek_on_source_clock, source_clock_tick, source_frame_rate,
        ClipFrames, ColorMetadata, ExportClip, SourceVideoParams,
    };

    const NTSC: f64 = 24000.0 / 1001.0;

    // Display times of frames `from..to` on a constant-rate grid, as a listing.
    fn grid(from: usize, to: usize, fps: f64) -> Vec<(f64, bool)> {
        (from..to).map(|k| (k as f64 / fps, k % 96 == 0)).collect()
    }

    // A scene the way clip_cli.py reports it: boundary frames turned into
    // seconds and rounded to the millisecond.
    fn scene(first: usize, next: usize, fps: f64, ui_fps: f64) -> ExportClip {
        let at = |frame: usize| (frame as f64 / fps * 1000.0).round() / 1000.0;
        ExportClip { source: "a.mkv".into(), start: at(first), end: at(next), fps: Some(ui_fps) }
    }

    #[test]
    fn a_detected_scene_ends_before_the_frame_that_opens_the_next_one() {
        // Scene boundaries at frames 1000 and 1100 of a 23.976 fps source, with
        // the UI's rounded 23.976. The 1.5-frame start offset puts the first
        // frame kept at 1002; the last frame kept is 1099, never 1100.
        let clip = scene(1000, 1100, NTSC, 23.976);
        let (start, duration) = padded_clip_range(&clip);
        let packets = grid(990, 1200, NTSC);
        let kept: Vec<usize> = (990..1200)
            .filter(|k| {
                let (from, to) = clip_frame_bounds(start, duration);
                let t = *k as f64 / NTSC;
                t >= from && t < to
            })
            .collect();
        assert_eq!(kept.first(), Some(&1002));
        assert_eq!(kept.last(), Some(&1099));
        assert_eq!(clip_frame_count(&packets, start, duration), 98);
        // Counting at the frame rate alone agrees with the listing.
        assert_eq!(clip_frame_count_at_rate(start, duration, NTSC), 98);
    }

    #[test]
    fn the_count_at_the_frame_rate_matches_a_listing_at_every_rate() {
        for fps in [NTSC, 24.0, 25.0, 30000.0 / 1001.0, 30.0, 60.0] {
            let packets = grid(0, 4000, fps);
            for step in 0..400 {
                // Awkward starts and lengths, sub-millisecond digits included.
                let start = 0.137 + step as f64 * 0.1173;
                let duration = 0.3 + (step % 37) as f64 * 0.0917;
                // A bound sitting exactly on a frame is decided by
                // floating-point noise in the listing; frames_exactly_on_a_bound
                // covers that case on exact values.
                let (from, to) = clip_frame_bounds(start, duration);
                let on_frame = |t: f64| ((t * fps) - (t * fps).round()).abs() < 1e-4;
                if on_frame(from) || on_frame(to) {
                    continue;
                }
                assert_eq!(
                    clip_frame_count_at_rate(start, duration, fps),
                    clip_frame_count(&packets, start, duration),
                    "fps {fps} start {start} duration {duration}"
                );
            }
        }
    }

    #[test]
    fn frames_exactly_on_a_bound_follow_the_rule() {
        // A frame starting exactly at the (millisecond) start is kept; one
        // starting exactly at the end is not.
        assert_eq!(clip_frame_count_at_rate(1.0, 1.0, 25.0), 25);
        assert_eq!(clip_frame_count(&grid(0, 100, 25.0), 1.0, 1.0), 25);
        // A degenerate clip still keeps one frame.
        assert_eq!(clip_frame_count_at_rate(1.0, 0.0, 25.0), 1);
    }

    #[test]
    fn a_listing_that_misses_the_start_is_not_trusted() {
        let packets = grid(30, 200, 24.0);
        // Starts at frame 31.5 or so: the listing reaches back to frame 30.
        assert_eq!(listed_clip_frame_count(&packets, 1.3125, 2.0), Some(48));
        // Starts before the listing's first frame: no count.
        assert_eq!(listed_clip_frame_count(&packets, 1.0, 2.0), None);
        // Nothing listed at all.
        assert_eq!(listed_clip_frame_count(&[], 1.3125, 2.0), None);
    }

    #[test]
    fn a_clip_is_timed_by_its_own_frames() {
        // Constant rate: exactly count / fps.
        let frames = listed_clip_frames(&grid(0, 400, NTSC), 4.0, 2.0, NTSC, None).unwrap();
        assert_eq!(frames.count, 48);
        assert!((frames.length - 48.0 / NTSC).abs() < 1e-9, "{}", frames.length);

        // Variable rate: 20 s at 30 fps, then 60 fps. The file averages 45 fps,
        // but a clip from the fast stretch keeps every one of its 180 frames
        // and is timed at 60 fps (3 s), not at 45 (4 s).
        let mut packets: Vec<(f64, bool)> = (0..600).map(|k| (k as f64 / 30.0, false)).collect();
        packets.extend((0..1200).map(|k| (20.0 + k as f64 / 60.0, false)));
        let frames = listed_clip_frames(&packets, 25.0, 3.0, 45.0, None).unwrap();
        assert_eq!(frames.count, 180);
        assert!((frames.length - 3.0).abs() < 1e-9, "{}", frames.length);
        // ...and the slow stretch is timed at 30 fps.
        let frames = listed_clip_frames(&packets, 5.0, 3.0, 45.0, None).unwrap();
        assert_eq!(frames.count, 90);
        assert!((frames.length - 3.0).abs() < 1e-9, "{}", frames.length);

        // A single frame is timed at the rate given.
        let frames = listed_clip_frames(&grid(0, 100, 25.0), 1.0, 0.03, 25.0, None).unwrap();
        assert_eq!(frames, ClipFrames { count: 1, length: 0.04 });
        // An untrusted listing gives nothing, so the caller counts at the rate.
        assert_eq!(listed_clip_frames(&[], 1.0, 2.0, 25.0, None), None);
    }

    #[test]
    fn the_count_starts_where_ffmpeg_seeks_on_a_coarse_clock() {
        // A 60 fps stretch on a 1/600 s clock (as ffprobe prints it): frame
        // 667 at 21.116667 s, 668 at 21.133333 s. A start of 21.117 s rounds
        // to the clock step at 21.116667, so ffmpeg keeps 667: the count
        // starts there too, and the clip still ends before 21.142 s.
        let packets: Vec<(f64, bool)> = (660..700)
            .map(|k| (((20.0 + (k - 600) as f64 / 60.0) * 1e6).round() / 1e6, false))
            .collect();
        let tick = Some(1.0 / 600.0);
        assert_eq!(listed_clip_frames(&packets, 21.117, 0.025, 60.0, tick).unwrap().count, 2);
        // Without the clock, the count would start at 668.
        assert_eq!(listed_clip_frames(&packets, 21.117, 0.025, 60.0, None).unwrap().count, 1);
        // On a millisecond clock nothing moves.
        assert!((seek_on_source_clock(21.117, Some(0.001)) - 21.117).abs() < 2e-6);
        let params = |time_base: &str| SourceVideoParams { time_base: time_base.to_string(), ..SourceVideoParams::default() };
        assert_eq!(source_clock_tick(&params("1/600")), Some(1.0 / 600.0));
        assert_eq!(source_clock_tick(&params("1001/24000")), Some(1001.0 / 24000.0));
        assert_eq!(source_clock_tick(&params("")), None);
        assert_eq!(source_clock_tick(&params("0/0")), None);
    }

    #[test]
    fn the_sources_own_frame_rate_wins_over_the_ui_value() {
        let params = |avg: &str, r: &str| SourceVideoParams {
            avg_frame_rate: avg.to_string(),
            r_frame_rate: r.to_string(),
            ..SourceVideoParams::default()
        };
        assert_eq!(source_frame_rate(&params("23.976024", "24000/1001")), Some(NTSC));
        // Variable-rate: nominal and average disagree, the average is used.
        assert_eq!(source_frame_rate(&params("30000/1001", "60/1")), Some(30000.0 / 1001.0));
        assert_eq!(source_frame_rate(&params("0/0", "25/1")), Some(25.0));
        assert_eq!(source_frame_rate(&params("25/1", "0/0")), Some(25.0));
        assert_eq!(source_frame_rate(&params("0/0", "0/0")), None);

        let ntsc = params("24000/1001", "24000/1001");
        assert_eq!(clip_fps(Some(&ntsc), Some(24.0)), NTSC);
        assert_eq!(clip_fps(Some(&params("0/0", "0/0")), Some(23.976)), 23.976);
        assert_eq!(clip_fps(None, None), 24.0);
        assert_eq!(clip_fps(None, Some(f64::NAN)), 24.0);
    }

    #[test]
    fn a_reencode_stops_on_the_frame_count_with_the_sound_half_a_frame_on() {
        let frames = ClipFrames::at_rate(57, NTSC);
        // The cap sits in the video filter, ahead of the color tags...
        let filter = reencode_clip_video_filter(&frames, &ColorMetadata::default());
        assert!(filter.starts_with("trim=end_frame=57,setparams="), "{filter}");
        // ...and the time limit, 57.5 frames at 23.976 fps, ends the sound.
        assert_eq!(reencode_clip_time_args(&frames), ["-t", "2.398229"]);
        assert!((frames.length() - 57.0 / NTSC).abs() < 1e-12);
        // The limit clears the last frame even when ffmpeg starts the picture
        // one frame in: that frame then starts 57 frames in, the limit is 57.5.
        assert!(frames.time_limit() > 57.0 / NTSC);
    }

    // DEVTOOL, skipped by default: prints, per clip, the time limit and video
    // filter (frame cap + color tags) a re-encoded single export uses, probed
    // exactly as the app probes, so a scratch benchmark can run the real
    // command. CLIP_LIMIT_CLIPS holds JSON [{"key","source","start","end","fps"}];
    // CLIP_LIMIT_FFPROBE is the ffprobe path. Color tags are the untagged
    // default.
    //   cargo test clip_limit_devtool -- --ignored --nocapture
    #[test]
    #[ignore]
    fn clip_limit_devtool() {
        use super::{probe_clip_frames, probe_source_video_params};
        use std::path::PathBuf;
        let (Ok(spec), Ok(ffprobe)) = (std::env::var("CLIP_LIMIT_CLIPS"), std::env::var("CLIP_LIMIT_FFPROBE")) else {
            return;
        };
        let ffprobe = PathBuf::from(ffprobe);
        let raw: Vec<serde_json::Value> = serde_json::from_str(&spec).unwrap();
        let mut out = serde_json::Map::new();
        for c in &raw {
            let clip = ExportClip {
                source: c["source"].as_str().unwrap().to_string(),
                start: c["start"].as_f64().unwrap(),
                end: c["end"].as_f64().unwrap(),
                fps: c["fps"].as_f64(),
            };
            let input = PathBuf::from(&clip.source);
            let (start, duration) = padded_clip_range(&clip);
            let params = probe_source_video_params(&ffprobe, &input).ok();
            let frames = probe_clip_frames(&ffprobe, &input, params.as_ref(), clip.fps, start, duration);
            out.insert(
                c["key"].as_str().unwrap().to_string(),
                serde_json::json!({
                    "output": reencode_clip_time_args(&frames),
                    // ProRes: the same time limit, before -i.
                    "input": ["-t", format!("{:.6}", frames.time_limit())],
                    "videoFilter": reencode_clip_video_filter(&frames, &ColorMetadata::default()),
                    "frames": frames.count,
                }),
            );
        }
        println!("CLIP_LIMITS {}", serde_json::Value::Object(out));
    }
}

// Called at the top of every export: a cancel request belongs to the export it
// was made during, never to the next one.
fn begin_clip_export() {
    CLIP_CANCEL_REQUESTED.store(false, std::sync::atomic::Ordering::SeqCst);
}

fn clip_export_cancelled() -> bool {
    CLIP_CANCEL_REQUESTED.load(std::sync::atomic::Ordering::SeqCst)
}

// Every ffmpeg run that belongs to a clip export goes through here. Killing the
// running child is not enough on its own: between two of them there is no child
// to kill, so the flag is checked before the next one starts and again after it
// returns. The error text matches what a killed run produces, so the frontend
// sees one cancellation either way.
fn run_clip_ffmpeg(
    window: &tauri::Window,
    ffmpeg: &Path,
    args: Vec<String>,
    duration: f64,
    label: &str,
) -> Result<(), String> {
    if clip_export_cancelled() {
        return Err(format!("{label} cancelled."));
    }
    let result = run_ffmpeg_with_progress(
        window,
        ffmpeg,
        args,
        duration,
        label,
        Some(&CLIP_CHILD_PID),
    );
    if clip_export_cancelled() {
        return Err(format!("{label} cancelled."));
    }
    result
}

// run_clip_ffmpeg for a merge: while ffmpeg is still reading the source on its
// way to the next clip there is no new output to count, so the progress line
// says that instead of sitting still.
fn run_clip_merge_ffmpeg(
    window: &tauri::Window,
    ffmpeg: &Path,
    args: Vec<String>,
    duration: f64,
    label: &str,
) -> Result<(), String> {
    if clip_export_cancelled() {
        return Err(format!("{label} cancelled."));
    }
    let result = crate::video_cmds::run_ffmpeg_with_progress_idle(
        window,
        ffmpeg,
        args,
        duration,
        label,
        Some(&CLIP_CHILD_PID),
        "seeking to the next clip in the source...",
    );
    if clip_export_cancelled() {
        return Err(format!("{label} cancelled."));
    }
    result
}

// Next free numbered output name in `dir`: the first `N.{ext}` at or after
// `start` that does not exist yet (so gaps left by deleted files get filled).
// Returns the path and the number it used. Single and merged exports both name
// their files through this so the two styles share one numbering sequence.
fn next_free_numbered_path(dir: &Path, ext: &str, start: u32) -> (PathBuf, u32) {
    let mut number = start.max(1);
    loop {
        let candidate = dir.join(format!("{number}.{ext}"));
        if !candidate.exists() {
            return (candidate, number);
        }
        number += 1;
    }
}

fn run_clip_export(
    window: tauri::Window,
    clips: Vec<ExportClip>,
    output_dir: String,
    preset: String,
    quality_value: Option<i32>,
    rate_mode: Option<String>,
    bitrate_mbps: Option<f64>,
) -> Result<String, String> {
    begin_clip_export();
    let (rate_mode, bitrate_mbps) = if preset_supports_rate_control(&preset) {
        (rate_mode, bitrate_mbps)
    } else {
        (None, None)
    };
    let root = app_root()?;
    let ffmpeg = find_tool(&root, "ffmpeg");
    let ffprobe = find_tool(&root, "ffprobe");
    ensure_tool(&ffmpeg)?;
    ensure_tool(&ffprobe)?;

    let out_dir = PathBuf::from(&output_dir);
    fs::create_dir_all(&out_dir).map_err(|e| format!("Could not create output directory: {e}"))?;

    let mut file_index = 1;
    let mut exported_paths = Vec::with_capacity(clips.len());

    for (i, clip) in clips.iter().enumerate() {
        let input = canonical_input_path(&clip.source)?;
        let color = probe_color_metadata(&ffprobe, &input);

        let ext = preset_extension_for(&preset, std::slice::from_ref(&input));
        let (output, used_index) = next_free_numbered_path(&out_dir, ext, file_index);
        file_index = used_index + 1;

        // Smart cut cannot share the single-invocation shape below: one clip is
        // a head re-encode + a body copy + a concat. It is handled here and the
        // arm list is left untouched.
        if preset == "smart-cut" {
            let (export_start, export_duration) = padded_clip_range(clip);
            let span = 100.0 / clips.len() as f32;
            run_smart_cut_clip(
                &window,
                &ffmpeg,
                &ffprobe,
                &input,
                &color,
                export_start,
                export_duration,
                &output,
                &format!("Smart cut clip {}/{}", i + 1, clips.len()),
                i as f32 * span,
                span,
                false,
                None,
            )?;
            exported_paths.push(output.to_string_lossy().to_string());
            continue;
        }

        // ffmpeg writes under a temporary name and the clip only takes its
        // numbered name once finished (see StagedOutput): a cancelled or
        // failed export used to leave a partial "1.mp4" behind, and the next
        // export skipped to "2.mp4".
        let staged = StagedOutput::new(&output);
        let staged_path = staged.path().to_string_lossy().to_string();

        let mut args = vec![
            "-y".to_string(),
            "-hide_banner".to_string(),
            "-nostdin".to_string(),
        ];

        let (export_start, export_duration) = padded_clip_range(clip);

        // Re-encodes stop on the clip's frame count (clip_frame_bounds), so they
        // end on the same last frame as smart cut. Lossless cut snaps to
        // keyframes anyway and keeps its time limit.
        let frames = (preset != "lossless-cut").then(|| {
            let params = probe_source_video_params(&ffprobe, &input).ok();
            probe_clip_frames(&ffprobe, &input, params.as_ref(), clip.fps, export_start, export_duration)
        });

        let mut input_args = vec![
            "-ss".to_string(),
            format!("{export_start:.3}"),
            "-i".to_string(),
            input.to_string_lossy().to_string(),
        ];
        match &frames {
            Some(frames) => input_args.extend(reencode_clip_time_args(frames)),
            None => input_args.extend(["-t".to_string(), format!("{export_duration:.3}")]),
        }
        // The frame cap rides in the video filter (reencode_clip_video_filter).
        let video_filter = frames
            .as_ref()
            .map_or_else(|| setparams_filter(&color), |frames| reencode_clip_video_filter(frames, &color));

        let message = match preset.as_str() {
            "gpu-intra" => {
                args.extend(input_args.iter().cloned());
                args.extend(gpu_intra_video_args(
                    quality_value,
                    rate_mode.as_deref(),
                    bitrate_mbps,
                )?);
                args.extend([
                    "-c:a".to_string(),
                    "copy".to_string(),
                ]);
                format!("Encoding GPU Intra clip {}/{}", i + 1, clips.len())
            }
            "prores-lt" | "prores-hq" => {
                let profile = if preset == "prores-lt" { "1" } else { "3" };
                // The time limit stays on the input side, as before.
                let limit = frames
                    .as_ref()
                    .map_or(export_duration, |frames| frames.time_limit());
                args.extend([
                    "-ss".to_string(),
                    format!("{export_start:.3}"),
                    "-t".to_string(),
                    format!("{limit:.6}"),
                    "-i".to_string(),
                    input.to_string_lossy().to_string(),
                    "-c:v".to_string(),
                    "prores_ks".to_string(),
                    "-profile:v".to_string(),
                    profile.to_string(),
                    "-pix_fmt".to_string(),
                    "yuv422p10le".to_string(),
                    "-c:a".to_string(),
                    "pcm_s16le".to_string(),
                ]);
                format!("Encoding ProRes clip {}/{}", i + 1, clips.len())
            }
            "h264-nvenc" => {
                args.extend(input_args.iter().cloned());
                args.extend(h264_nvenc_video_args(
                    quality_value,
                    rate_mode.as_deref(),
                    bitrate_mbps,
                )?);
                args.extend([
                    "-c:a".to_string(),
                    "aac".to_string(),
                    "-b:a".to_string(),
                    "320k".to_string(),
                ]);
                format!("Encoding H.264 (NVENC) clip {}/{}", i + 1, clips.len())
            }
            "h264-10bit-nvenc" => {
                args.extend(input_args.iter().cloned());
                args.extend(h264_10bit_nvenc_video_args(quality_value, rate_mode.as_deref(), bitrate_mbps)?);
                args.extend([
                    "-c:a".to_string(),
                    "aac".to_string(),
                    "-b:a".to_string(),
                    "320k".to_string(),
                ]);
                format!("Encoding H.264 10-bit (NVENC) clip {}/{}", i + 1, clips.len())
            }
            "av1-nvenc" => {
                args.extend(input_args.iter().cloned());
                args.extend(av1_nvenc_video_args(
                    quality_value,
                    rate_mode.as_deref(),
                    bitrate_mbps,
                )?);
                args.extend([
                    "-c:a".to_string(),
                    "aac".to_string(),
                    "-b:a".to_string(),
                    "320k".to_string(),
                ]);
                format!("Encoding AV1 (NVENC) clip {}/{}", i + 1, clips.len())
            }
            "h264-cpu" => {
                args.extend(input_args.iter().cloned());
                args.extend(h264_cpu_video_args(
                    quality_value,
                    rate_mode.as_deref(),
                    bitrate_mbps,
                )?);
                args.extend([
                    "-c:a".to_string(),
                    "aac".to_string(),
                    "-b:a".to_string(),
                    "320k".to_string(),
                ]);
                format!("Encoding H.264 (CPU) clip {}/{}", i + 1, clips.len())
            }
            "h264-10bit-cpu" => {
                args.extend(input_args.iter().cloned());
                args.extend(h264_10bit_cpu_video_args(quality_value, rate_mode.as_deref(), bitrate_mbps)?);
                args.extend([
                    "-c:a".to_string(),
                    "aac".to_string(),
                    "-b:a".to_string(),
                    "320k".to_string(),
                ]);
                format!("Encoding H.264 10-bit (CPU) clip {}/{}", i + 1, clips.len())
            }
            "hevc-cpu" => {
                args.extend(input_args.iter().cloned());
                args.extend(hevc_cpu_video_args(
                    quality_value,
                    rate_mode.as_deref(),
                    bitrate_mbps,
                )?);
                args.extend([
                    "-c:a".to_string(),
                    "aac".to_string(),
                    "-b:a".to_string(),
                    "320k".to_string(),
                ]);
                format!("Encoding HEVC (CPU) clip {}/{}", i + 1, clips.len())
            }
            "lossless-cut" => {
                // Bit-exact stream copy - no re-encode. Keyframe-only seek:
                // -ss BEFORE -i snaps the cut to the nearest preceding
                // keyframe (NOT frame-accurate; surfaced in the UI). Color
                // metadata rides along untouched with -c copy, so no color
                // tag flags are appended for this preset.
                args.extend([
                    "-ss".to_string(),
                    format!("{export_start:.3}"),
                    "-i".to_string(),
                    input.to_string_lossy().to_string(),
                    "-t".to_string(),
                    format!("{export_duration:.3}"),
                    "-c".to_string(),
                    "copy".to_string(),
                    "-avoid_negative_ts".to_string(),
                    "make_zero".to_string(),
                ]);
                format!("Lossless cut clip {}/{}", i + 1, clips.len())
            }
            _ => unreachable!(),
        };

        // Tag (do not convert) the source's color metadata on every re-encode
        // output. The setparams filter stamps the frame-level color props so
        // the encoder VUI carries primaries + transfer (output -color* flags
        // alone leave those "unknown"); color_tag_args stamps the muxer.
        // Skipped for lossless-cut, where -c copy preserves the original tags
        // verbatim. None of the re-encode single presets use -vf elsewhere, so
        // a single -vf (frame cap + setparams) is safe to append here.
        if preset != "lossless-cut" {
            args.push("-vf".to_string());
            args.push(video_filter.clone());
            args.extend(color_tag_args(&color));
        }

        // Keep the finished file to picture + optional audio. Chapter metadata
        // has a separate mapping switch and can otherwise stretch a MOV's
        // advertised timeline back to the full source episode.
        append_clip_stream_maps(&mut args, &["0:v:0", "0:a:0?"]);

        args.extend([
            "-progress".to_string(),
            "pipe:1".to_string(),
            "-stats_period".to_string(),
            "0.5".to_string(),
            staged_path.clone(),
        ]);

        let duration = frames.as_ref().map_or(export_duration, ClipFrames::length);
        emit_conversion_progress(&window, "starting", Some(0.0), message, None, None);
        let primary_result = run_clip_ffmpeg(
            &window,
            &ffmpeg,
            args,
            duration,
            "Exporting clip",
        );

        if let Err(primary_error) = primary_result {
            if matches!(
                preset.as_str(),
                "gpu-intra" | "h264-nvenc" | "h264-10bit-nvenc" | "av1-nvenc"
            ) {
                let fallback_message = match preset.as_str() {
                    "h264-10bit-nvenc" => "H.264 10-bit NVENC failed; retrying with the CPU 10-bit encoder",
                    "h264-nvenc" => "H.264 NVENC failed; retrying with libx264 software encoder",
                    "av1-nvenc" => "AV1 NVENC failed; retrying with libx264 software encoder",
                    _ => "GPU Intra NVENC failed; retrying with libx264 software encoder",
                };
                log_warn(
                    "clip.export.fallback",
                    fallback_message,
                    json!({ "clip": i + 1, "preset": &preset, "error": &primary_error }),
                );
                let _ = fs::remove_file(staged.path());
                let mut fallback_args: Vec<String> = vec![
                    "-y".to_string(),
                    "-hide_banner".to_string(),
                    "-nostdin".to_string(),
                ];
                fallback_args.extend(input_args.iter().cloned());
                fallback_args.extend([
                    "-vf".to_string(),
                    video_filter.clone(),
                ]);
                fallback_args.extend(gpu_cpu_fallback_video_args(
                    &preset,
                    quality_value,
                    rate_mode.as_deref(),
                    bitrate_mbps,
                )?);
                fallback_args.extend([
                    "-c:a".to_string(),
                    "aac".to_string(),
                    "-b:a".to_string(),
                    "320k".to_string(),
                ]);
                fallback_args.extend(color_tag_args(&color));
                append_clip_stream_maps(&mut fallback_args, &["0:v:0", "0:a:0?"]);
                fallback_args.extend([
                    "-progress".to_string(),
                    "pipe:1".to_string(),
                    "-stats_period".to_string(),
                    "0.5".to_string(),
                    staged_path.clone(),
                ]);
                run_clip_ffmpeg(
                    &window,
                    &ffmpeg,
                    fallback_args,
                    duration,
                    "Exporting clip (libx264 fallback)",
                )?;
            } else {
                return Err(primary_error);
            }
        }
        staged.commit()?;
        exported_paths.push(output.to_string_lossy().to_string());
    }

    serde_json::to_string(&json!({
        "type": "done",
        "input": format!("{} clips", clips.len()),
        "output": output_dir,
        "outputs": exported_paths,
        "archivedOriginal": null,
        "preset": preset,
    }))
    .map_err(|error| error.to_string())
}

#[tauri::command]
pub(crate) async fn clip_export_merged(
    window: tauri::Window,
    clips: Vec<ExportClip>,
    output_dir: String,
    preset: String,
    quality_value: Option<i32>,
    rate_mode: Option<String>,
    bitrate_mbps: Option<f64>,
) -> Result<String, String> {
    if clips.len() < 2 {
        return Err("Merge requires at least 2 clips".to_string());
    }
    if !VIDEO_PRESETS.contains(&preset.as_str()) {
        return Err(VIDEO_PRESET_ERROR.to_string());
    }
    log_info(
        "clip.export_merged.start",
        "Starting merged clip export",
        json!({ "clipCount": clips.len(), "outputDir": &output_dir, "preset": &preset, "qualityValue": quality_value, "rateMode": &rate_mode, "bitrateMbps": bitrate_mbps }),
    );
    let log_clip_count = clips.len();
    let log_output_dir = output_dir.clone();
    let log_preset = preset.clone();
    let log_rate_mode = rate_mode.clone();
    let result = tauri::async_runtime::spawn_blocking(move || {
        run_clip_export_merged(window, clips, output_dir, preset, quality_value, rate_mode, bitrate_mbps)
    })
    .await
    .map_err(|error| error.to_string())?;
    match &result {
        Ok(payload) => log_info(
            "clip.export_merged.complete",
            "Merged clip export completed",
            json!({ "clipCount": log_clip_count, "outputDir": log_output_dir, "preset": log_preset, "qualityValue": quality_value, "rateMode": log_rate_mode, "bitrateMbps": bitrate_mbps, "result": payload }),
        ),
        Err(error) => log_error(
            "clip.export_merged.error",
            "Merged clip export failed",
            json!({ "clipCount": log_clip_count, "outputDir": log_output_dir, "preset": log_preset, "qualityValue": quality_value, "rateMode": log_rate_mode, "bitrateMbps": bitrate_mbps, "error": error }),
        ),
    }
    result
}

fn run_clip_export_merged(
    window: tauri::Window,
    clips: Vec<ExportClip>,
    output_dir: String,
    preset: String,
    quality_value: Option<i32>,
    rate_mode: Option<String>,
    bitrate_mbps: Option<f64>,
) -> Result<String, String> {
    begin_clip_export();
    let (rate_mode, bitrate_mbps) = if preset_supports_rate_control(&preset) {
        (rate_mode, bitrate_mbps)
    } else {
        (None, None)
    };
    let root = app_root()?;
    let ffmpeg = find_tool(&root, "ffmpeg");
    let ffprobe = find_tool(&root, "ffprobe");
    ensure_tool(&ffmpeg)?;
    ensure_tool(&ffprobe)?;

    let out_dir = PathBuf::from(&output_dir);
    fs::create_dir_all(&out_dir).map_err(|e| format!("Could not create output directory: {e}"))?;

    // Sources are resolved BEFORE the output is named: smart cut picks the
    // container from them, so the name cannot be decided without them.
    let mut input_paths: Vec<PathBuf> = Vec::new();
    let mut input_index_for_clip: Vec<usize> = Vec::with_capacity(clips.len());
    for clip in clips.iter() {
        let canonical = canonical_input_path(&clip.source)?;
        let idx = match input_paths.iter().position(|p| p == &canonical) {
            Some(i) => i,
            None => {
                input_paths.push(canonical);
                input_paths.len() - 1
            }
        };
        input_index_for_clip.push(idx);
    }

    let ext = preset_extension_for(&preset, &input_paths);
    // Same numbering as single-clip exports: the next free whole number.
    let (output, _) = next_free_numbered_path(&out_dir, ext, 1);

    // Probe which inputs actually have audio streams
    let mut input_has_audio: Vec<bool> = Vec::with_capacity(input_paths.len());
    for path in &input_paths {
        let has_audio = probe_has_audio_stream(&ffprobe, path).unwrap_or(false);
        input_has_audio.push(has_audio);
    }
    let any_has_audio = input_has_audio.iter().any(|&h| h);

    // Color metadata is read off the first input. The merged output is a
    // single stream, so it carries one consistent tag set; for the typical
    // same-episode merge every segment shares these values anyway.
    let color = probe_color_metadata(&ffprobe, &input_paths[0]);

    // Lossless-cut merge takes a separate stream-copy path (filter_complex
    // requires re-encoding, which would defeat the point). Each segment is
    // copied to a temp keyframe-snapped file, then concatenated with the
    // concat demuxer - bit-exact, color tags ride along untouched.
    if preset == "lossless-cut" {
        return run_lossless_cut_merge(
            &window,
            &ffmpeg,
            &ffprobe,
            &clips,
            &input_paths,
            &input_index_for_clip,
            &out_dir,
            &output,
        );
    }

    // Smart-cut merge is the same stream-copy shape, with each segment cut
    // frame-accurately instead of snapped to a keyframe.
    if preset == "smart-cut" {
        return run_smart_cut_merge(
            &window,
            &ffmpeg,
            &ffprobe,
            &clips,
            &input_paths,
            &input_index_for_clip,
            &out_dir,
            &output,
            &color,
        );
    }

    let mut args: Vec<String> = vec![
        "-y".to_string(),
        "-hide_banner".to_string(),
        "-nostdin".to_string(),
    ];
    let clip_frames = probe_merge_clip_frames(&ffprobe, &clips, &input_paths, &input_index_for_clip);
    let MergeGraph {
        input_args,
        mut filter_parts,
        concat_inputs,
        total_duration,
        ..
    } = build_merge_graph(&clips, &input_paths, &input_index_for_clip, &input_has_audio, &clip_frames);
    args.extend(input_args);
    let n = clips.len();
    // filter_complex (trim/concat) strips stream-level color metadata, so we
    // re-stamp it inside the graph with setparams (matched by the output -color*
    // flags below). Untagged sources default to BT.709 limited - the anime BD
    // standard.
    let setparams = setparams_filter(&color);
    if any_has_audio {
        filter_parts.push(format!(
            "{concat_inputs}concat=n={n}:v=1:a=1[cv][outa];[cv]{setparams}[outv]"
        ));
    } else {
        filter_parts.push(format!(
            "{concat_inputs}concat=n={n}:v=1:a=0[cv];[cv]{setparams}[outv]"
        ));
    }
    args.push("-filter_complex".to_string());
    args.push(filter_parts.join(";"));
    let mut output_streams = vec!["[outv]"];
    if any_has_audio {
        output_streams.push("[outa]");
    }
    append_clip_stream_maps(&mut args, &output_streams);

    let encode_args: Vec<String> = match preset.as_str() {
        "gpu-intra" => {
            let mut v = gpu_intra_video_args(
                quality_value,
                rate_mode.as_deref(),
                bitrate_mbps,
            )?;
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            v
        }
        "prores-lt" | "prores-hq" => {
            let profile = if preset == "prores-lt" { "1" } else { "3" };
            let mut v = vec![
                "-c:v".to_string(), "prores_ks".to_string(),
                "-profile:v".to_string(), profile.to_string(),
                "-pix_fmt".to_string(), "yuv422p10le".to_string(),
            ];
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "pcm_s16le".to_string(),
                ]);
            }
            v
        }
        "h264-nvenc" => {
            let mut v = h264_nvenc_video_args(
                quality_value,
                rate_mode.as_deref(),
                bitrate_mbps,
            )?;
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            v
        }
        "h264-10bit-nvenc" => {
            let mut v = h264_10bit_nvenc_video_args(quality_value, rate_mode.as_deref(), bitrate_mbps)?;
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            v
        }
        "av1-nvenc" => {
            let mut v = av1_nvenc_video_args(
                quality_value,
                rate_mode.as_deref(),
                bitrate_mbps,
            )?;
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            v
        }
        "h264-cpu" => {
            let mut v = h264_cpu_video_args(
                quality_value,
                rate_mode.as_deref(),
                bitrate_mbps,
            )?;
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            v
        }
        "h264-10bit-cpu" => {
            let mut v = h264_10bit_cpu_video_args(quality_value, rate_mode.as_deref(), bitrate_mbps)?;
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            v
        }
        "hevc-cpu" => {
            let mut v = hevc_cpu_video_args(
                quality_value,
                rate_mode.as_deref(),
                bitrate_mbps,
            )?;
            if any_has_audio {
                v.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            v
        }
        _ => unreachable!(),
    };

    let pre_encode_args = args.clone();
    args.extend(encode_args);
    // Output-side color tags matching the in-graph setparams above, so the
    // muxer writes the labels into the container.
    args.extend(color_tag_args(&color));

    // Written under a temporary name and renamed once finished, so a cancelled
    // or failed merge leaves nothing under the numbered name (StagedOutput).
    let staged = StagedOutput::new(&output);
    args.extend([
        "-progress".to_string(),
        "pipe:1".to_string(),
        "-stats_period".to_string(),
        "0.5".to_string(),
        staged.path().to_string_lossy().to_string(),
    ]);

    let output_name = output
        .file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_default();
    emit_conversion_progress(
        &window,
        "starting",
        Some(0.0),
        format!("Merging {} clips into {output_name}", clips.len()),
        None,
        None,
    );
    let primary_result = run_clip_merge_ffmpeg(
        &window,
        &ffmpeg,
        args,
        total_duration,
        "Merging clips",
    );
    if let Err(primary_error) = primary_result {
        if matches!(
            preset.as_str(),
            "gpu-intra" | "h264-nvenc" | "h264-10bit-nvenc" | "av1-nvenc"
        ) {
            let fallback_message = match preset.as_str() {
                "h264-10bit-nvenc" => "H.264 10-bit NVENC failed during merge; retrying with the CPU 10-bit encoder",
                "h264-nvenc" => "H.264 NVENC failed during merge; retrying with libx264 software encoder",
                "av1-nvenc" => "AV1 NVENC failed during merge; retrying with libx264 software encoder",
                _ => "GPU Intra NVENC failed during merge; retrying with libx264 software encoder",
            };
            log_warn(
                "clip.export_merged.fallback",
                fallback_message,
                json!({ "preset": &preset, "error": &primary_error }),
            );
            let _ = fs::remove_file(staged.path());
            let mut fallback_args = pre_encode_args;
            fallback_args.extend(gpu_cpu_fallback_video_args(
                &preset,
                quality_value,
                rate_mode.as_deref(),
                bitrate_mbps,
            )?);
            if any_has_audio {
                fallback_args.extend([
                    "-c:a".to_string(), "aac".to_string(),
                    "-b:a".to_string(), "320k".to_string(),
                ]);
            }
            fallback_args.extend(color_tag_args(&color));
            fallback_args.extend([
                "-progress".to_string(), "pipe:1".to_string(),
                "-stats_period".to_string(), "0.5".to_string(),
                staged.path().to_string_lossy().to_string(),
            ]);
            run_clip_merge_ffmpeg(
                &window,
                &ffmpeg,
                fallback_args,
                total_duration,
                "Merging clips (libx264 fallback)",
            )?;
        } else {
            return Err(primary_error);
        }
    }
    staged.commit()?;

    let done = ConversionDone {
        r#type: "done".to_string(),
        input: format!("{} clips merged", clips.len()),
        output: output.to_string_lossy().to_string(),
        archived_original: None,
        preset,
    };
    serde_json::to_string(&done).map_err(|error| error.to_string())
}

// RAII-ish cleanup of a segment temp dir on every exit path - success, error,
// and cancel (the ffmpeg child dies first, then this unwinds).
struct TempDirGuard(PathBuf);
impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

// A final output written under a temporary name and moved into place only once
// ffmpeg has finished successfully.
//
// ffmpeg creates its output file the moment it opens it, so a failure, a
// cancel, or a killed process leaves a playable-looking file sitting in the
// export folder under the name the user asked for - usually zero bytes or a
// fraction of the clip. Writing beside it and renaming afterwards means the
// export folder only ever gains a file that is finished. The temp name keeps
// the real extension so ffmpeg still picks the right container, and starts with
// a dot so it is out of the way if anything ever interrupts the cleanup.
struct StagedOutput {
    temp: PathBuf,
    destination: PathBuf,
    committed: bool,
}

impl StagedOutput {
    fn new(destination: &Path) -> StagedOutput {
        let parent = destination.parent().unwrap_or_else(|| Path::new("."));
        let stem = destination
            .file_stem()
            .map(|stem| stem.to_string_lossy().to_string())
            .unwrap_or_else(|| "output".to_string());
        // The extension has to stay on the end: ffmpeg picks the container from
        // it, and a name ending in ".part1234" would fail to open at all.
        let temp_name = match destination.extension() {
            Some(ext) => format!(".{stem}.part{}.{}", std::process::id(), ext.to_string_lossy()),
            None => format!(".{stem}.part{}", std::process::id()),
        };
        StagedOutput {
            temp: parent.join(temp_name),
            destination: destination.to_path_buf(),
            committed: false,
        }
    }

    fn path(&self) -> &Path {
        &self.temp
    }

    fn commit(mut self) -> Result<(), String> {
        fs::rename(&self.temp, &self.destination)
            .map_err(|error| format!("Could not write the finished clip: {error}"))?;
        self.committed = true;
        Ok(())
    }
}

impl Drop for StagedOutput {
    fn drop(&mut self) {
        if !self.committed {
            let _ = fs::remove_file(&self.temp);
        }
    }
}

// Temp dir for intermediate segments, next to the output so the final rename /
// concat stays on one volume. The pid keeps two app instances writing into the
// same output folder apart.
fn create_segment_temp_dir(out_dir: &Path, prefix: &str) -> Result<PathBuf, String> {
    let temp_dir = out_dir.join(format!(".{prefix}_tmp_{}", std::process::id()));
    fs::create_dir_all(&temp_dir)
        .map_err(|e| format!("Could not create temporary merge directory: {e}"))?;
    Ok(temp_dir)
}

// Shared tail of every stream-copy join: write the concat-demuxer list for the
// finished segments, then join them with -c copy. List lines escape single
// quotes per ffmpeg's syntax. `bitstream_filter` is for callers that need the
// packets tidied on the way through (smart cut strips the access-unit
// delimiters its transport-stream intermediates add); it never re-encodes.
// `extra_output_args` carries container metadata (the MP4 `hvc1` tag); it never
// re-encodes either. `join_durations` (see segment_join_durations) is written
// into the list as each segment's length, so the join places the next segment
// exactly where this one's sound ends; empty leaves the join to read lengths
// off the files. `outpoints` (see lossless_segment_joins) is where the join
// stops reading each segment, on that segment's own timeline; a segment
// without one is read to its end.
#[allow(clippy::too_many_arguments)]
fn concat_copy_segments(
    window: &tauri::Window,
    ffmpeg: &Path,
    temp_dir: &Path,
    segments: &[PathBuf],
    join_durations: &[f64],
    outpoints: &[Option<f64>],
    total_duration: f64,
    output: &Path,
    bitstream_filter: Option<&str>,
    extra_output_args: &[String],
    percent: f32,
    message: String,
    label: &str,
) -> Result<(), String> {
    let mut concat_list = String::new();
    for (i, segment) in segments.iter().enumerate() {
        let escaped = segment.to_string_lossy().replace('\'', "'\\''");
        concat_list.push_str(&format!("file '{escaped}'\n"));
        if let Some(duration) = join_durations.get(i) {
            concat_list.push_str(&format!("duration {duration:.6}\n"));
        }
        if let Some(Some(outpoint)) = outpoints.get(i) {
            concat_list.push_str(&format!("outpoint {outpoint:.6}\n"));
        }
    }

    let list_path = temp_dir.join("concat.txt");
    fs::write(&list_path, concat_list)
        .map_err(|e| format!("Could not write concat list: {e}"))?;

    let mut concat_args: Vec<String> = vec![
        "-y".to_string(),
        "-hide_banner".to_string(),
        "-nostdin".to_string(),
        "-f".to_string(),
        "concat".to_string(),
        "-safe".to_string(),
        "0".to_string(),
        "-i".to_string(),
        list_path.to_string_lossy().to_string(),
    ];
    append_clip_stream_maps(&mut concat_args, &["0:v:0", "0:a:0?"]);
    concat_args.extend(["-c".to_string(), "copy".to_string()]);
    if let Some(filter) = bitstream_filter {
        concat_args.extend(["-bsf:v".to_string(), filter.to_string()]);
    }
    concat_args.extend(extra_output_args.iter().cloned());
    concat_args.extend([
        "-progress".to_string(),
        "pipe:1".to_string(),
        "-stats_period".to_string(),
        "0.5".to_string(),
        output.to_string_lossy().to_string(),
    ]);
    emit_conversion_progress(window, "encode", Some(percent), message, None, None);
    run_clip_ffmpeg(
        window,
        ffmpeg,
        concat_args,
        total_duration,
        label,
    )
}

// Packet timing of a short stream-copied segment: each stream's packets as
// (start, length) in seconds, sorted by start, and the start the file reports.
// That reported start is not always the first packet's: an AAC packet that
// carries encoder-delay trimming moves it later, and ffmpeg measures an input
// `-t` from it, so it is kept alongside the packets.
#[derive(Debug, Default, PartialEq)]
struct SegmentTiming {
    video: Vec<(f64, f64)>,
    audio: Vec<(f64, f64)>,
    start_time: f64,
}

// Reads ffprobe's JSON for `stream=index,codec_type`, `packet=stream_index,
// pts_time,duration_time` and `format=start_time`. Only the first video and the
// first audio stream are kept. A packet length ffprobe leaves out (some
// containers store none) is filled in with the stream's usual packet spacing.
fn parse_segment_timing(json_text: &str) -> Option<SegmentTiming> {
    let value: Value = serde_json::from_str(json_text).ok()?;
    let streams = value.get("streams").and_then(Value::as_array)?;
    let first_index = |kind: &str| {
        streams
            .iter()
            .find(|stream| stream.get("codec_type").and_then(Value::as_str) == Some(kind))
            .and_then(|stream| stream.get("index").and_then(Value::as_i64))
    };
    let (video_index, audio_index) = (first_index("video"), first_index("audio"));
    let seconds = |item: &Value, key: &str| {
        item.get(key)
            .and_then(Value::as_str)
            .and_then(|text| text.trim().parse::<f64>().ok())
            .filter(|number| number.is_finite())
    };
    let mut timing = SegmentTiming {
        start_time: value
            .get("format")
            .and_then(|format| seconds(format, "start_time"))
            .unwrap_or(0.0),
        ..SegmentTiming::default()
    };
    for packet in value.get("packets").and_then(Value::as_array).into_iter().flatten() {
        let Some(start) = seconds(packet, "pts_time") else { continue };
        let length = seconds(packet, "duration_time").filter(|l| *l > 0.0).unwrap_or(0.0);
        let index = packet.get("stream_index").and_then(Value::as_i64);
        if index.is_some() && index == video_index {
            timing.video.push((start, length));
        } else if index.is_some() && index == audio_index {
            timing.audio.push((start, length));
        }
    }
    for packets in [&mut timing.video, &mut timing.audio] {
        packets.sort_by(|a, b| a.0.total_cmp(&b.0));
        let spacing = usual_packet_spacing(packets);
        for packet in packets.iter_mut().filter(|packet| packet.1 <= 0.0) {
            packet.1 = spacing;
        }
    }
    Some(timing)
}

fn probe_segment_timing(ffprobe: &Path, input: &Path) -> Option<SegmentTiming> {
    let output = cmd(ffprobe)
        .arg("-v").arg("error")
        .arg("-show_entries")
        .arg("stream=index,codec_type:packet=stream_index,pts_time,duration_time:format=start_time")
        .arg("-of").arg("json")
        .arg(input)
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    parse_segment_timing(&String::from_utf8_lossy(&output.stdout))
}

// Average distance between packet starts (packets sorted by start). Averaged
// over the whole run rather than read off one packet, because MKV stores
// timestamps in whole milliseconds: one AAC packet reads 21 or 22 ms, the
// average reads the true 21.33.
fn usual_packet_spacing(packets: &[(f64, f64)]) -> f64 {
    match (packets.first(), packets.last()) {
        (Some(first), Some(last)) if packets.len() > 1 => {
            (last.0 - first.0) / (packets.len() - 1) as f64
        }
        (Some(only), _) => only.1,
        _ => 0.0,
    }
}

fn stream_end(packets: &[(f64, f64)]) -> Option<f64> {
    packets.iter().map(|(start, length)| start + length).max_by(f64::total_cmp)
}

// How many sound packets (sorted by start, counted from the first) it takes to
// keep playing until `video_end`, so the sound ends with the last frame or at
// most one packet after it. If the packets run out first, the missing stretch
// is counted in packets of the usual spacing. One millisecond of slack absorbs
// MKV's millisecond timestamps.
fn audio_packets_to_cover(audio: &[(f64, f64)], video_end: f64) -> usize {
    const SLACK: f64 = 0.001;
    if let Some(index) = audio.iter().position(|(start, length)| start + length >= video_end - SLACK) {
        return index + 1;
    }
    let spacing = usual_packet_spacing(audio);
    let Some(end) = stream_end(audio) else { return 0 };
    if spacing <= 0.0 {
        return audio.len();
    }
    audio.len() + ((video_end - SLACK - end) / spacing).ceil().max(1.0) as usize
}

// How far the stream-copy join should move on after each segment but the last,
// so the next segment's first sound packet starts exactly where this segment's
// sound ends.
//
// Left to itself, the join shifts each segment's packets back by the start the
// file reports but moves on by the file's stored length, which MKV measures
// from zero. Whenever a segment's reported start is above zero (its first
// sound packet sits a few milliseconds in, or carries the source's
// encoder-delay trim), the join left a hole of exactly that size: 27 to 38 ms
// per join on an MKV source even once each segment's sound matched its
// picture. Spelled out here, the next segment lands with no hole and no
// overlap. Continuity follows the sound when the next segment has any, else the
// picture. Empty when any segment cannot be read, which keeps the old join.
fn segment_join_durations(timings: &[SegmentTiming]) -> Vec<f64> {
    let mut durations = Vec::with_capacity(timings.len().saturating_sub(1));
    for pair in timings.windows(2) {
        let (this, next) = (&pair[0], &pair[1]);
        let end = match (stream_end(&this.video), stream_end(&this.audio)) {
            (Some(video), Some(audio)) => video.max(audio),
            (Some(only), None) | (None, Some(only)) => only,
            (None, None) => return Vec::new(),
        };
        let Some(&(next_first, _)) = next.audio.first().or(next.video.first()) else {
            return Vec::new();
        };
        let duration = (end - this.start_time) + (next.start_time - next_first);
        if !duration.is_finite() || duration <= 0.0 {
            return Vec::new();
        }
        durations.push(duration);
    }
    durations
}

// Probes every finished segment and works out the join lengths above.
fn probe_segment_join_durations(ffprobe: &Path, segments: &[PathBuf]) -> Vec<f64> {
    let timings: Option<Vec<SegmentTiming>> = segments
        .iter()
        .map(|segment| probe_segment_timing(ffprobe, segment))
        .collect();
    timings.map(|timings| segment_join_durations(&timings)).unwrap_or_default()
}

// A time limit that keeps exactly the first `count` sound packets: halfway
// through the last one wanted, so the next packet (which starts a full packet
// later) is past it whichever way the container rounded the timestamps.
fn audio_cut_point(audio: &[(f64, f64)], count: usize) -> Option<f64> {
    let (start, length) = audio.get(count.checked_sub(1)?)?;
    Some(start + length / 2.0)
}

// A stream-copy cut that writes picture and sound into one file can only stop
// each stream on a whole packet, and the two stop in different places: the
// picture is cut in decode order and runs a few frames past the requested end,
// the sound stops right on it. In a merge, the join lines the next clip up after
// the longer picture, so the sound's shortfall played as a gap at every join
// (93 to 226 ms measured on lossless merges).
//
// So each lossless segment is cut with this much more sound than picture, and
// the join keeps only the sound packets up to the one that plays through the
// last frame (see lossless_segment_joins): never short of the picture, never
// more than one sound packet (about 21 ms) past it. The extra only has to
// cover the few frames the picture runs over.
const LOSSLESS_SEGMENT_EXTRA_SOUND: f64 = 1.0;

// Cuts a segment's sound timing back to the packets the join keeps: up to the
// one that plays through the last frame (audio_packets_to_cover). Returns the
// point the join stops reading the segment at, on the segment's own timeline
// (the concat list's `outpoint`), or None when every packet is kept: the sound
// already ends with the picture, runs out before it (a clip at the very end of
// a source whose sound stops early), or there is no picture to measure.
//
// The join stops at the first packet of ANY stream that is due at or after
// that point, so it is also kept past every frame's start: on a very high
// frame rate the last frame could otherwise be due after it and be lost (the
// price is at most one extra sound packet).
//
// MKV stores each packet's length in whole milliseconds (21 for AAC's 21.33),
// so lengths are read as at least the usual spacing between packets: read as
// stored, a packet ending right on the last frame looked a fraction short of
// it and one packet too many was kept.
fn trim_segment_sound(timing: &mut SegmentTiming) -> Option<f64> {
    let video_end = stream_end(&timing.video)?;
    let last_frame = timing.video.iter().map(|(start, _)| *start).max_by(f64::total_cmp)?;
    let spacing = usual_packet_spacing(&timing.audio);
    let audio: Vec<(f64, f64)> = timing
        .audio
        .iter()
        .map(|(start, length)| (*start, length.max(spacing)))
        .collect();
    let wanted = audio_packets_to_cover(&audio, video_end);
    if wanted >= audio.len() {
        return None;
    }
    let cut = audio_cut_point(&audio, wanted)?.max(last_frame + 0.0005);
    timing.audio.retain(|(start, _)| *start < cut);
    Some(cut)
}

// How the join reads each lossless segment: the length to move on by after it
// (segment_join_durations, worked out on the trimmed sound) and where to stop
// reading it (trim_segment_sound). A segment that cannot be read is stopped at
// its requested length, which keeps its extra sound out of the next clip, and
// leaves the join to read lengths off the files.
fn lossless_segment_joins(
    timings: Vec<Option<SegmentTiming>>,
    requested: &[f64],
) -> (Vec<f64>, Vec<Option<f64>>) {
    let mut outpoints = Vec::with_capacity(timings.len());
    let mut trimmed = Vec::with_capacity(timings.len());
    for (i, timing) in timings.into_iter().enumerate() {
        match timing {
            Some(mut timing) => {
                outpoints.push(trim_segment_sound(&mut timing));
                trimmed.push(Some(timing));
            }
            None => {
                outpoints.push(requested.get(i).copied());
                trimmed.push(None);
            }
        }
    }
    let durations = trimmed
        .into_iter()
        .collect::<Option<Vec<_>>>()
        .map(|timings| segment_join_durations(&timings))
        .unwrap_or_default();
    (durations, outpoints)
}

#[cfg(test)]
mod copy_cut_audio_tests {
    use super::{audio_cut_point, audio_packets_to_cover, parse_segment_timing, stream_end};

    // AAC at 48 kHz: 1024-sample packets, 21.333 ms apart.
    const AAC: f64 = 1024.0 / 48000.0;

    fn aac_packets(count: usize, first: f64) -> Vec<(f64, f64)> {
        (0..count).map(|k| (first + k as f64 * AAC, AAC)).collect()
    }

    #[test]
    fn sound_that_stops_short_is_counted_on_to_the_last_frame() {
        // 150 packets end at 3.2 s; a picture ending at 3.5 s needs 15 more
        // (14.02 packets' worth, rounded up), so the sound ends 20 ms after the
        // last frame: never short of it, never a whole packet past it.
        let audio = aac_packets(150, 0.0);
        let wanted = audio_packets_to_cover(&audio, 3.5);
        assert_eq!(wanted, 165);
        let end = wanted as f64 * AAC;
        assert!(end >= 3.5 - 0.001 && end < 3.5 + AAC, "{end}");
    }

    #[test]
    fn sound_that_already_covers_the_picture_keeps_its_packets() {
        let audio = aac_packets(150, 0.0);
        let end = stream_end(&audio).unwrap();
        assert_eq!(audio_packets_to_cover(&audio, end), 150);
        // Within MKV's millisecond rounding counts as covering.
        assert_eq!(audio_packets_to_cover(&audio, end + 0.0008), 150);
    }

    #[test]
    fn sound_that_runs_a_packet_past_the_picture_is_trimmed_to_it() {
        let audio = aac_packets(150, 0.0);
        // The picture ends inside packet 140 (index 139): keep 140 packets.
        let video_end = 139.5 * AAC;
        assert_eq!(audio_packets_to_cover(&audio, video_end), 140);
    }

    #[test]
    fn the_cut_point_falls_inside_the_last_wanted_packet() {
        let audio = aac_packets(10, 0.014);
        let cut = audio_cut_point(&audio, 4).unwrap();
        assert!(cut > audio[3].0 && cut < audio[4].0, "{cut}");
        assert_eq!(audio_cut_point(&audio, 0), None);
        assert_eq!(audio_cut_point(&audio, 11), None);
    }

    #[test]
    fn segment_timing_reads_both_streams_and_fills_missing_lengths() {
        let json = r#"{
            "packets": [
                {"stream_index": 0, "pts_time": "0.080000"},
                {"stream_index": 1, "pts_time": "0.004000", "duration_time": "0.023000"},
                {"stream_index": 1, "pts_time": "0.027000", "duration_time": "0.023000"},
                {"stream_index": 0, "pts_time": "0.160000", "duration_time": "0.040000"},
                {"stream_index": 0, "pts_time": "0.120000", "duration_time": "0.040000"},
                {"stream_index": 2, "pts_time": "0.000000", "duration_time": "1.000000"}
            ],
            "streams": [
                {"index": 0, "codec_type": "video"},
                {"index": 1, "codec_type": "audio"},
                {"index": 2, "codec_type": "subtitle"}
            ],
            "format": {"start_time": "0.027000"}
        }"#;
        let timing = parse_segment_timing(json).unwrap();
        // Sorted by start; the missing length is the usual 40 ms spacing.
        assert_eq!(timing.video.len(), 3);
        assert_eq!(timing.video[0].0, 0.08);
        assert!((timing.video[0].1 - 0.04).abs() < 1e-9);
        assert!((stream_end(&timing.video).unwrap() - 0.2).abs() < 1e-9);
        assert_eq!(timing.audio, vec![(0.004, 0.023), (0.027, 0.023)]);
        assert_eq!(timing.start_time, 0.027);
        assert!(parse_segment_timing("not json").is_none());
    }

    #[test]
    fn the_join_places_each_segment_where_the_last_ones_sound_ends() {
        use super::{segment_join_durations, SegmentTiming};
        // An MKV segment: picture from 0.080 to 3.640, sound from 0.004 to
        // 3.649, and a reported start of 0.027 (encoder-delay trim on the
        // first sound packet). The next one starts its sound at 0.015 and
        // reports 0.038.
        let first = SegmentTiming {
            video: vec![(0.08, 0.04), (3.6, 0.04)],
            audio: vec![(0.004, 0.023), (3.626, 0.023)],
            start_time: 0.027,
        };
        let second = SegmentTiming {
            video: vec![(0.08, 0.04)],
            audio: vec![(0.015, 0.023), (0.038, 0.023)],
            start_time: 0.038,
        };
        let durations = segment_join_durations(&[first, second]);
        assert_eq!(durations.len(), 1);
        // The join shifts the first segment back by 0.027 (its sound ends at
        // 3.622) and the second back by 0.038 (its first packet at -0.023):
        // moving on by 3.645 puts that packet at 3.622 exactly.
        assert!((durations[0] - 3.645).abs() < 1e-9, "{}", durations[0]);
        let shifted_end = 3.649 - 0.027;
        let next_first = durations[0] + (0.015 - 0.038);
        assert!((shifted_end - next_first).abs() < 1e-9);
    }

    #[test]
    fn a_lossless_segment_keeps_just_enough_of_its_extra_sound() {
        use super::{lossless_segment_joins, SegmentTiming};
        // Picture: 25 fps frames from 0 to 3.0 s. Sound: cut a second longer.
        let video: Vec<(f64, f64)> = (0..75).map(|k| (k as f64 * 0.04, 0.04)).collect();
        let long = SegmentTiming { video: video.clone(), audio: aac_packets(188, 0.0), start_time: 0.0 };
        // The next segment's sound runs out before its picture (the clip ends
        // where the source's sound stops early): all of it is kept.
        let short = SegmentTiming { video, audio: aac_packets(139, 0.0), start_time: 0.0 };
        let (durations, outpoints) =
            lossless_segment_joins(vec![Some(long), Some(short)], &[3.0, 3.0]);
        let cut = outpoints[0].expect("the extra sound is cut");
        // Every frame is read before the cut; the sound kept ends with the
        // last frame or at most one packet after it.
        assert!(cut > 2.96, "{cut}");
        let kept_end = aac_packets(188, 0.0)
            .into_iter()
            .filter(|(start, _)| *start < cut)
            .map(|(start, length)| start + length)
            .fold(0.0, f64::max);
        assert!(kept_end >= 3.0 - 0.001 && kept_end < 3.0 + AAC, "{kept_end}");
        assert_eq!(outpoints[1], None);
        // The join moves on by the trimmed sound, not the full second extra.
        assert_eq!(durations.len(), 1);
        assert!((durations[0] - kept_end).abs() < 1e-9, "{}", durations[0]);
    }

    #[test]
    fn an_unreadable_lossless_segment_is_stopped_at_its_requested_length() {
        use super::{lossless_segment_joins, SegmentTiming};
        let readable = SegmentTiming {
            video: vec![(0.0, 0.04), (0.04, 0.04)],
            audio: aac_packets(100, 0.0),
            start_time: 0.0,
        };
        let (durations, outpoints) = lossless_segment_joins(vec![Some(readable), None], &[0.08, 2.5]);
        assert!(durations.is_empty());
        assert!(outpoints[0].is_some());
        assert_eq!(outpoints[1], Some(2.5));
    }

    #[test]
    fn a_silent_segment_joins_on_its_picture_and_an_unreadable_one_keeps_the_old_join() {
        use super::{segment_join_durations, SegmentTiming};
        let silent = |first: f64| SegmentTiming {
            video: vec![(first, 0.04), (2.0, 0.04)],
            audio: vec![],
            start_time: first,
        };
        assert_eq!(segment_join_durations(&[silent(0.0), silent(0.0)]), vec![2.04]);
        let unreadable = SegmentTiming::default();
        assert!(segment_join_durations(&[silent(0.0), unreadable]).is_empty());
        assert!(segment_join_durations(&[silent(0.0)]).is_empty());
    }
}

// How far back the audio cut seeks before the requested start. The demuxer
// snaps an input seek to a keyframe, so this only has to cover one GOP; a
// bigger window just means a few more packets are read and thrown away.
const SMART_CUT_AUDIO_BACKOFF: f64 = 15.0;

// One smart cut. The video is built from up to three pieces joined with the
// concat demuxer under -c copy:
// - the head (requested start -> first keyframe at or after it), re-encoded so
//   the clip opens on the exact requested frame; skipped when the start is
//   already on a keyframe;
// - the body (that keyframe -> the last point before the requested end where a
//   copy can stop cleanly), copied byte for byte (see SmartCutBodyPlan);
// - the tail (the few frames from there to the requested end), re-encoded.
// The clip holds exactly the source frames that start at or after the
// requested start and before the requested end. The audio is cut once, for the
// whole clip, and copied.
//
// The pieces are VIDEO-ONLY on purpose. ffmpeg leaves a re-encoded video stream
// on the source timeline whenever a stream-copied audio stream shares the same
// output, which makes the concat demuxer read the head as (head + start) long
// and pushes the body that far out (a 5.5s clip landed at 8.3s). Keeping video
// and audio in separate files and muxing them at the end sidesteps that
// entirely.
//
// The re-encoded pieces stop on a frame count, not a time limit: ffmpeg snaps
// re-encoded frame times to the output frame grid before applying a time limit,
// and with the half-frame start offset every frame sits exactly between two
// grid points, so a time limit kept or dropped the last frame by rounding (the
// head kept the body's first frame, shown twice).
//
// A keyframe past the requested end, a frame listing that cannot be read, or a
// copy that does not match its plan makes the whole clip a single re-encode.
// Refuses (Err) on codecs and frame rates that cannot be spliced. Every ffmpeg
// run goes through CLIP_CHILD_PID so cancel kills whichever child is live.
//
// `audio_follows_video` is set for merge segments: the sound is then cut to
// the length of the picture actually built instead of to the requested length,
// ending with the last frame or at most one sound packet after it. A
// single-clip export keeps the requested length.
//
// `video_timescale` is the MP4 timescale every piece is written with (see
// mp4_timescale_args). A merge passes one value for all its segments; None uses
// this source's own.
#[allow(clippy::too_many_arguments)]
fn run_smart_cut_clip(
    window: &tauri::Window,
    ffmpeg: &Path,
    ffprobe: &Path,
    input: &Path,
    color: &ColorMetadata,
    start: f64,
    duration: f64,
    output: &Path,
    label: &str,
    percent_from: f32,
    percent_span: f32,
    audio_follows_video: bool,
    video_timescale: Option<u32>,
) -> Result<(), String> {
    let params = probe_source_video_params(ffprobe, input)?;
    let fps = smart_cut_fps(&params)?;
    let head_encoder = smart_cut_head_encoder_args(&params.codec, &params.pix_fmt)?;
    // Container of the file we were asked to write. Every intermediate that can
    // become the finished clip follows it, so the silent-source path can rename
    // rather than remux, and so HEVC gets the MP4 tag QuickTime needs.
    let target_is_mp4 = is_mp4_family(output);
    let timescale = video_timescale
        .or_else(|| mp4_video_timescale(&params.time_base))
        .unwrap_or(SMART_CUT_FALLBACK_TIMESCALE);
    let mut tag_args = mp4_codec_tag_args(output, &params.codec);
    tag_args.extend(mp4_timescale_args(output, timescale));

    // Half a frame: closer than this and the cut IS the keyframe, so there is
    // nothing to re-encode before it.
    let tolerance = 0.5 / fps;
    let end = start + duration;
    let seek_start = millisecond_seek(start);
    // Where the re-encodes' seek really lands on this source's clock (see
    // seek_on_source_clock). The head and the whole-clip re-encode count their
    // frames from here, as the re-encode presets do: on a coarse clock (1/600
    // s, phone recordings) the seek can take in a frame just before the
    // millisecond start, and counted from the millisecond start the head
    // stopped one frame short, losing the frame just before the copied
    // keyframe (measured).
    let first_frame_from = seek_on_source_clock(seek_start, source_clock_tick(&params));
    let stage = |fraction: f32| Some(percent_from + percent_span * fraction);

    // Every frame from the requested start to a little past the requested end,
    // in stored order. Read on the container's own timeline and counted from
    // the first visible frame, like `start` and every -ss below: without that,
    // a source whose timestamps begin at 1.000 would make a cut at 3.000 look
    // like it landed on a keyframe that is really at 2.000. The listing starts
    // at the last keyframe at or before the start, so it holds every frame the
    // clip needs; if it does not reach back to the first one (an index that
    // lies), nothing is spliced.
    let listing = probe_clip_listing(ffprobe, input, start, end, params.start_offset);
    let packets = listing
        .as_deref()
        .map(|csv| parse_packet_list(csv, params.start_offset))
        .unwrap_or_default();
    let listing_covers_start = packets.iter().any(|(pts, _)| *pts <= seek_start);
    let keyframe = listing
        .as_deref()
        .filter(|_| listing_covers_start)
        .and_then(|csv| first_keyframe_at_or_after(csv, start, tolerance, params.start_offset));

    let temp_parent = output.parent().unwrap_or_else(|| Path::new("."));
    let temp_dir = create_segment_temp_dir(temp_parent, "smartcut")?;
    let _guard = TempDirGuard(temp_dir.clone());
    let video = temp_dir.join(if target_is_mp4 { "video.mp4" } else { "video.mkv" });

    // Head, tail and full re-encodes. -ss before -i is frame-accurate here
    // BECAUSE the video is re-encoded: ffmpeg decodes from the preceding
    // keyframe and throws away the frames before the seek point. Only -c copy
    // snaps to a keyframe. `frames` caps the output at that many frames; None
    // (no usable frame listing) falls back to a `seconds` time limit.
    let encode_args = |seek: &str, frames: Option<usize>, seconds: f64, target: &Path, as_ts: bool| {
        let mut args: Vec<String> = vec![
            "-y".to_string(),
            "-hide_banner".to_string(),
            "-nostdin".to_string(),
            "-loglevel".to_string(),
            "error".to_string(),
            "-ss".to_string(),
            seek.to_string(),
            "-i".to_string(),
            input.to_string_lossy().to_string(),
        ];
        match frames {
            Some(count) => args.extend(["-frames:v".to_string(), count.to_string()]),
            None => args.extend(["-t".to_string(), format!("{seconds:.3}")]),
        }
        append_clip_stream_maps(&mut args, &["0:v:0"]);
        args.extend(head_encoder.iter().cloned());
        // Keep every frame at its source time (counted from the seek point).
        // By default the encoder snaps frame times onto a 1/fps grid, and a
        // start that falls half a frame between two frames (the 1.5-frame
        // start offset) left frames on a tie: about 1 in 5 openings came out
        // with a frame one slot late, landing a millisecond before (or on)
        // the copied part's first frame, so that frame flashed for 1 ms and
        // its neighbour showed twice (measured on MKV and 1/600 s MP4). On
        // the source's own clock the pieces line up exactly where the join
        // places them, and no frame is ever dropped or doubled to fit a grid.
        args.extend(SMART_CUT_SOURCE_TIMING_ARGS.iter().map(|arg| arg.to_string()));
        args.push("-vf".to_string());
        args.push(setparams_filter(color));
        args.extend(color_tag_args(color));
        if as_ts {
            args.extend(["-f".to_string(), "mpegts".to_string()]);
        } else {
            // Writing the finished video directly (nothing to splice): this file
            // becomes the clip, so it needs the container tag now.
            args.extend(tag_args.iter().cloned());
        }
        args.push(target.to_string_lossy().to_string());
        args
    };

    // The pieces are joined as MPEG-TS, not MKV. A re-encoded head and an
    // untouched body carry different parameter sets, and MKV stores those once
    // in the header: the muxer takes the head's and then rejects the body's
    // packets outright ("Error muxing a packet" on HEVC). Transport streams
    // carry the parameter sets in-band with every keyframe, so the pieces splice.
    //
    // No piece gets -avoid_negative_ts make_zero: on a stream copy it shifts
    // every packet forward by the first frame's DTS/PTS gap (two frames on a
    // B-frame source), which both offsets the body inside the join and drags
    // two frames from before the keyframe in with it.
    let plan = keyframe
        .filter(|kf| *kf < end - tolerance)
        .and_then(|kf| plan_smart_cut_body(&packets, kf, end, tolerance).map(|plan| (kf, plan)))
        .filter(|(kf, plan)| {
            let clean = smart_cut_keyframe_is_clean_start(
                ffmpeg,
                input,
                &params.codec,
                smart_cut_body_seek(*kf, plan.next_keyframe),
            );
            if !clean {
                log_info(
                    "clip.smart_cut.open_gop",
                    "Smart cut keyframe is not a fresh start (open GOP); re-encoding the whole clip",
                    json!({ "input": input.to_string_lossy(), "keyframe": kf }),
                );
            }
            clean
        });
    let mut joined = false;
    if let Some((kf, plan)) = plan {
        let mut pieces: Vec<PathBuf> = Vec::with_capacity(3);
        // How far apart the pieces start in the source: the join places each
        // piece exactly that far after the one before it. Left to read the
        // lengths off the transport-stream pieces, the join put the copy one
        // frame too early on large (1080p) pieces, so two frames shared a
        // time and the clip came out a frame or two short, its sound drifting
        // by as much (measured on 3 of 4 clips).
        let mut piece_lengths: Vec<f64> = Vec::with_capacity(2);
        let body_start = plan.expected.first().copied().unwrap_or(kf);
        // Frames before the keyframe. None when the start is on the keyframe
        // (or less than a frame before it).
        let head_frames = frames_between(&packets, first_frame_from, kf - tolerance);
        if head_frames > 0 {
            let head = temp_dir.join("head.ts");
            emit_conversion_progress(
                window,
                "encode",
                stage(0.0),
                format!("{label}: re-encoding the opening frames..."),
                None,
                None,
            );
            run_clip_ffmpeg(
                window,
                ffmpeg,
                encode_args(&format!("{start:.3}"), Some(head_frames), 0.0, &head, true),
                kf - start,
                "Smart cut head",
            )?;
            pieces.push(head);
            let head_first = packets
                .iter()
                .map(|(pts, _)| *pts)
                .filter(|pts| *pts >= first_frame_from)
                .fold(f64::INFINITY, f64::min);
            piece_lengths.push(body_start - head_first);
        }

        let body = temp_dir.join("body.ts");
        emit_conversion_progress(
            window,
            "encode",
            stage(0.4),
            format!("{label}: copying the original stream..."),
            None,
            None,
        );
        // -copyts keeps the source's timestamps (plus the fixed offset) so the
        // check below can compare every frame with the listing. The transport
        // stream's own start delay is turned off for the same reason.
        let mut body_args = vec![
            "-y".to_string(),
            "-hide_banner".to_string(),
            "-nostdin".to_string(),
            "-loglevel".to_string(),
            "error".to_string(),
            "-copyts".to_string(),
            "-ss".to_string(),
            format!("{:.6}", smart_cut_body_seek(kf, plan.next_keyframe)),
            "-i".to_string(),
            input.to_string_lossy().to_string(),
        ];
        append_clip_stream_maps(&mut body_args, &["0:v:0"]);
        body_args.extend([
            "-frames:v".to_string(),
            plan.frames.to_string(),
            "-c".to_string(),
            "copy".to_string(),
            "-bsf:v".to_string(),
            smart_cut_body_filters(&params.codec),
            "-output_ts_offset".to_string(),
            format!("{SMART_CUT_BODY_TS_OFFSET:.3}"),
            "-muxdelay".to_string(),
            "0".to_string(),
            "-muxpreload".to_string(),
            "0".to_string(),
            "-f".to_string(),
            "mpegts".to_string(),
            body.to_string_lossy().to_string(),
        ]);
        run_clip_ffmpeg(
            window,
            ffmpeg,
            body_args,
            plan.frames as f64 / fps,
            "Smart cut body",
        )?;

        // A source whose keyframe index lies (ffmpeg says "File is broken,
        // keyframes not correctly marked") seeks to the wrong place on a stream
        // copy, and the body would silently hold footage from elsewhere in the
        // episode. Every copied frame's time is checked against the plan, so a
        // copy that is off by even one frame is caught; a copy that cannot be
        // read is treated the same way rather than assumed correct. Either way
        // the clip is re-encoded instead: slower, never wrong.
        let copied = probe_packet_listing(ffprobe, &body, None).map(|csv| {
            parse_packet_list(&csv, SMART_CUT_BODY_TS_OFFSET + params.start_offset)
        });
        let body_matches = copied
            .as_ref()
            .is_some_and(|copied| smart_cut_body_matches(&plan.expected, copied));
        if body_matches {
            pieces.push(body);
            // The last few frames before the end that the copy could not stop
            // on, re-encoded from half a frame before the first of them.
            let tail_frames = plan
                .tail_from
                .map_or(0, |from| frames_between(&packets, from, end));
            if let (Some(from), true) = (plan.tail_from, tail_frames > 0) {
                let tail = temp_dir.join("tail.ts");
                emit_conversion_progress(
                    window,
                    "encode",
                    stage(0.5),
                    format!("{label}: re-encoding the closing frames..."),
                    None,
                    None,
                );
                run_clip_ffmpeg(
                    window,
                    ffmpeg,
                    encode_args(&format!("{:.6}", from - tolerance), Some(tail_frames), 0.0, &tail, true),
                    tail_frames as f64 / fps,
                    "Smart cut tail",
                )?;
                pieces.push(tail);
                piece_lengths.push(from - body_start);
            }
            concat_copy_segments(
                window,
                ffmpeg,
                &temp_dir,
                &pieces,
                &piece_lengths,
                &[],
                duration,
                &video,
                Some(&format!("{}_metadata=aud=remove", params.codec)),
                &tag_args,
                percent_from + percent_span * 0.6,
                format!("{label}: joining..."),
                "Joining smart cut",
            )?;
            // Decode across the head-to-body join (see smart_cut_join_decodes).
            // A join the decoder cannot follow gets the whole clip re-encoded.
            let check_frames = head_frames + plan.frames.min(SMART_CUT_JOIN_CHECK_BODY_FRAMES);
            if head_frames == 0 || smart_cut_join_decodes(ffprobe, &video, check_frames, fps) {
                joined = true;
            } else {
                log_warn(
                    "clip.smart_cut.join_check_failed",
                    "Smart cut join did not decode cleanly; re-encoding the whole clip",
                    json!({
                        "input": input.to_string_lossy(),
                        "keyframe": kf,
                        "checkedFrames": check_frames,
                    }),
                );
            }
        } else {
            log_warn(
                "clip.smart_cut.body_mismatch",
                "Smart cut body copy did not match the source frames; re-encoding the whole clip",
                json!({
                    "input": input.to_string_lossy(),
                    "keyframe": kf,
                    "wantedFrames": plan.frames,
                    "copiedFrames": copied.as_ref().map(Vec::len),
                    "reason": if copied.is_some() { "frame times" } else { "unreadable" },
                }),
            );
        }
    }

    // No keyframe before the clip ends (a short clip inside one GOP, start near
    // EOF, or a source whose index cannot be trusted), or none that can follow
    // other footage cleanly (an open-GOP H.264 source): re-encode the whole clip.
    // Slower, but correctness wins. It stops on the same frame count a splice
    // would have produced whenever the listing could be read.
    if !joined {
        emit_conversion_progress(
            window,
            "encode",
            stage(0.0),
            format!("{label} (no clean keyframe to splice, re-encoding)..."),
            None,
            None,
        );
        let frames = listed_frames_between(&packets, first_frame_from, end);
        run_clip_ffmpeg(
            window,
            ffmpeg,
            encode_args(&format!("{start:.3}"), frames, duration, &video, false),
            duration,
            "Smart cut (full re-encode)",
        )?;
    }

    // Silent source: the joined video already IS the clip.
    if !probe_has_audio_stream(ffprobe, input).unwrap_or(false) {
        return fs::rename(&video, output)
            .map_err(|e| format!("Could not write the finished clip: {e}"));
    }

    // Audio, cut once for the whole clip. Two-stage seek: the input -ss gets
    // the demuxer near the cut (on its own it would snap back to a keyframe and
    // hand back seconds of extra audio), then the output -ss - measured from the
    // REQUESTED input seek, not from wherever the demuxer landed - drops the
    // overshoot packet by packet. Exact, and it never reads more than the
    // backoff window extra.
    let audio = temp_dir.join("audio.mka");
    let seek_from = (start - SMART_CUT_AUDIO_BACKOFF).max(0.0);
    // In a merge the sound has to last as long as the picture actually built,
    // which can run a few frames past `duration` (the body copy stops in decode
    // order): cut to the requested length, the sound ran out early and the join
    // played the rest as a gap (130 to 230 ms per join measured). The length is
    // measured on the timeline the mux below puts the picture on, which starts
    // where the file reports its start. The sound is then cut a second longer
    // and the mux keeps just enough of it.
    let picture_length = if audio_follows_video {
        probe_segment_timing(ffprobe, &video)
            .and_then(|timing| stream_end(&timing.video).map(|end| end - timing.start_time))
    } else {
        None
    };
    let audio_length = picture_length.map_or(duration, |length| length + 1.0);
    emit_conversion_progress(
        window,
        "encode",
        stage(0.75),
        format!("{label}: copying the audio..."),
        None,
        None,
    );
    let mut audio_args = vec![
        "-y".to_string(),
        "-hide_banner".to_string(),
        "-nostdin".to_string(),
        "-loglevel".to_string(),
        "error".to_string(),
        "-ss".to_string(),
        format!("{seek_from:.3}"),
        "-i".to_string(),
        input.to_string_lossy().to_string(),
        "-ss".to_string(),
        format!("{:.3}", start - seek_from),
        "-t".to_string(),
        format!("{audio_length:.3}"),
    ];
    append_clip_stream_maps(&mut audio_args, &["0:a:0"]);
    audio_args.extend([
        "-c".to_string(),
        "copy".to_string(),
        "-avoid_negative_ts".to_string(),
        "make_zero".to_string(),
        audio.to_string_lossy().to_string(),
    ]);
    run_clip_ffmpeg(
        window,
        ffmpeg,
        audio_args,
        duration,
        "Smart cut audio",
    )?;

    // How much of that longer sound the mux keeps: whole packets up to the one
    // that plays through the last frame. The mux shifts the sound to start
    // where its file reports its start, and an input -t counts from there, so
    // the packets are measured from that point too. If the sound cannot be
    // read, it is simply cut at the picture's length.
    let audio_limit = picture_length.map(|length| {
        probe_segment_timing(ffprobe, &audio)
            .and_then(|timing| {
                let shifted: Vec<(f64, f64)> = timing
                    .audio
                    .iter()
                    .map(|(packet_start, packet_length)| (packet_start - timing.start_time, *packet_length))
                    .collect();
                audio_cut_point(&shifted, audio_packets_to_cover(&shifted, length))
            })
            .unwrap_or(length)
    });

    emit_conversion_progress(
        window,
        "encode",
        stage(0.9),
        format!("{label}: writing the clip..."),
        None,
        None,
    );
    let staged = StagedOutput::new(output);
    let mut mux_args = vec![
        "-y".to_string(),
        "-hide_banner".to_string(),
        "-nostdin".to_string(),
        "-i".to_string(),
        video.to_string_lossy().to_string(),
    ];
    if let Some(limit) = audio_limit {
        mux_args.extend(["-t".to_string(), format!("{limit:.6}")]);
    }
    mux_args.extend(["-i".to_string(), audio.to_string_lossy().to_string()]);
    append_clip_stream_maps(&mut mux_args, &["0:v:0", "1:a:0"]);
    mux_args.extend(["-c".to_string(), "copy".to_string()]);
    run_clip_ffmpeg(
        window,
        ffmpeg,
        mux_args
            .into_iter()
            .chain(tag_args.iter().cloned())
            .chain([
            "-progress".to_string(),
            "pipe:1".to_string(),
            "-stats_period".to_string(),
            "0.5".to_string(),
            staged.path().to_string_lossy().to_string(),
        ])
        .collect(),
        duration,
        "Smart cut mux",
    )?;
    staged.commit()
}

// Smart-cut merge: identical in shape to the lossless merge below, except each
// temp segment is cut frame-accurately (head re-encode + body copy) instead of
// snapped to the nearest keyframe. The join is still -c copy. Color tags come
// from the first input, matching the rest of the merge path.
#[allow(clippy::too_many_arguments)]
fn run_smart_cut_merge(
    window: &tauri::Window,
    ffmpeg: &Path,
    ffprobe: &Path,
    clips: &[ExportClip],
    input_paths: &[PathBuf],
    input_index_for_clip: &[usize],
    out_dir: &Path,
    output: &Path,
    color: &ColorMetadata,
) -> Result<String, String> {
    // Compatibility first, before anything is written. The join copies every
    // segment under the first one's stream description, so mismatched sources
    // produce a file that plays for a few seconds and then breaks - with no
    // error anywhere. Refusing here costs the user one clear message instead.
    let mut profiles: Vec<SourceMergeProfile> = Vec::with_capacity(input_paths.len());
    for path in input_paths {
        profiles.push(SourceMergeProfile {
            name: path
                .file_name()
                .map(|name| name.to_string_lossy().to_string())
                .unwrap_or_else(|| path.to_string_lossy().to_string()),
            video: probe_source_video_params(ffprobe, path)?,
            audio: probe_source_audio_params(ffprobe, path),
        });
    }
    if let Some(message) = smart_cut_merge_mismatch(&profiles) {
        log_warn(
            "clip.smart_cut.merge_refused",
            "Smart cut merge refused: the selected clips cannot be joined without re-encoding",
            json!({ "sources": profiles.iter().map(|p| p.name.clone()).collect::<Vec<_>>() }),
        );
        return Err(message);
    }

    let temp_dir = create_segment_temp_dir(out_dir, "smartcutmerge")?;
    let _guard = TempDirGuard(temp_dir.clone());

    let mut total_duration = 0.0_f64;
    let mut segment_paths: Vec<PathBuf> = Vec::with_capacity(clips.len());
    let span = 90.0 / clips.len() as f32;
    // Segments carry the finished file's container, so each one is written
    // exactly as a single-clip export would be and the join is same-into-same.
    let segment_ext = if is_mp4_family(output) { "mp4" } else { "mkv" };
    // One MP4 timescale for every segment and the joined file, so the join
    // reads every segment's timestamps in the same units.
    let timescale = profiles
        .first()
        .and_then(|profile| mp4_video_timescale(&profile.video.time_base))
        .unwrap_or(SMART_CUT_FALLBACK_TIMESCALE);

    for (i, clip) in clips.iter().enumerate() {
        let input = &input_paths[input_index_for_clip[i]];
        let (start, duration) = padded_clip_range(clip);
        total_duration += duration;

        let segment = temp_dir.join(format!("seg_{i:04}.{segment_ext}"));
        run_smart_cut_clip(
            window,
            ffmpeg,
            ffprobe,
            input,
            color,
            start,
            duration,
            &segment,
            &format!("Smart cut segment {}/{}", i + 1, clips.len()),
            i as f32 * span,
            span,
            true,
            Some(timescale),
        )?;
        segment_paths.push(segment);
    }

    let mut merge_tag_args = profiles
        .first()
        .map(|profile| mp4_codec_tag_args(output, &profile.video.codec))
        .unwrap_or_default();
    merge_tag_args.extend(mp4_timescale_args(output, timescale));
    let join_durations = probe_segment_join_durations(ffprobe, &segment_paths);
    let staged = StagedOutput::new(output);
    concat_copy_segments(
        window,
        ffmpeg,
        &temp_dir,
        &segment_paths,
        &join_durations,
        &[],
        total_duration,
        staged.path(),
        None,
        &merge_tag_args,
        92.0_f32,
        format!("Joining {} smart-cut segments...", clips.len()),
        "Joining smart-cut segments",
    )?;
    staged.commit()?;

    let done = ConversionDone {
        r#type: "done".to_string(),
        input: format!("{} clips merged", clips.len()),
        output: output.to_string_lossy().to_string(),
        archived_original: None,
        preset: "smart-cut".to_string(),
    };
    serde_json::to_string(&done).map_err(|error| error.to_string())
}

// Lossless-cut merge: stream-copy each segment to a keyframe-snapped temp MKV,
// then concat-demux them into one MKV with -c copy. Bit-exact, no re-encode;
// color metadata + every other stream parameter ride along untouched. Cuts
// snap to the nearest preceding keyframe (not frame-accurate - surfaced in the
// UI). Audio is copied per-segment if present; segments with no audio simply
// have none in the concat (the concat demuxer tolerates a missing audio stream
// across parts so long as the muxer settings line up, which they do for
// same-codec same-source segments).
#[allow(clippy::too_many_arguments)]
fn run_lossless_cut_merge(
    window: &tauri::Window,
    ffmpeg: &Path,
    ffprobe: &Path,
    clips: &[ExportClip],
    input_paths: &[PathBuf],
    input_index_for_clip: &[usize],
    out_dir: &Path,
    output: &Path,
) -> Result<String, String> {
    let temp_dir = create_segment_temp_dir(out_dir, "losslesscut")?;
    let _guard = TempDirGuard(temp_dir.clone());

    let mut total_duration = 0.0_f64;
    let mut segment_paths: Vec<PathBuf> = Vec::with_capacity(clips.len());
    let mut requested: Vec<f64> = Vec::with_capacity(clips.len());

    for (i, clip) in clips.iter().enumerate() {
        let input = &input_paths[input_index_for_clip[i]];
        let (start, duration) = padded_clip_range(clip);
        total_duration += duration;

        let segment = temp_dir.join(format!("seg_{i:04}.mkv"));
        // One cut per segment: the picture and the sound are read through two
        // openings of the source with the same seek, so they land on the same
        // packets and the same timeline, and the sound is read further (see
        // LOSSLESS_SEGMENT_EXTRA_SOUND). The join trims the extra sound. This
        // used to cut each segment, cut it again with more sound and then
        // remux the two: three copies of every segment instead of one.
        //
        // The second opening also passes its picture to a throwaway output.
        // An opening that reads only sound lands differently after the seek
        // (on MKV, four sound packets later), which put the sound out of step
        // with the clip's picture; reading the picture too makes it land
        // exactly where the original cut did.
        let mut args: Vec<String> = vec![
            "-y".to_string(),
            "-hide_banner".to_string(),
            "-nostdin".to_string(),
            "-loglevel".to_string(),
            "error".to_string(),
            "-ss".to_string(),
            format!("{start:.3}"),
            "-t".to_string(),
            format!("{duration:.3}"),
            "-i".to_string(),
            input.to_string_lossy().to_string(),
            "-ss".to_string(),
            format!("{start:.3}"),
            "-t".to_string(),
            format!("{:.3}", duration + LOSSLESS_SEGMENT_EXTRA_SOUND),
            "-i".to_string(),
            input.to_string_lossy().to_string(),
        ];
        append_clip_stream_maps(&mut args, &["0:v:0", "1:a:0?"]);
        args.extend([
            "-c".to_string(),
            "copy".to_string(),
            "-avoid_negative_ts".to_string(),
            "make_zero".to_string(),
            segment.to_string_lossy().to_string(),
            "-map".to_string(),
            "1:v:0".to_string(),
            "-c".to_string(),
            "copy".to_string(),
            "-f".to_string(),
            "null".to_string(),
            "-".to_string(),
        ]);
        emit_conversion_progress(
            window,
            "decode",
            Some(((i as f32) / (clips.len() as f32)) * 90.0),
            format!("Cutting segment {}/{} (lossless)...", i + 1, clips.len()),
            None,
            None,
        );
        run_clip_ffmpeg(window, ffmpeg, args, duration, "Cutting lossless segment")?;
        requested.push(duration);
        segment_paths.push(segment);
    }

    let timings: Vec<Option<SegmentTiming>> = segment_paths
        .iter()
        .map(|segment| probe_segment_timing(ffprobe, segment))
        .collect();
    let (join_durations, outpoints) = lossless_segment_joins(timings, &requested);
    // Joined under a temporary name, renamed once finished (StagedOutput).
    let staged = StagedOutput::new(output);
    concat_copy_segments(
        window,
        ffmpeg,
        &temp_dir,
        &segment_paths,
        &join_durations,
        &outpoints,
        total_duration,
        staged.path(),
        None,
        &[],
        92.0_f32,
        format!("Joining {} lossless segments...", clips.len()),
        "Joining lossless segments",
    )?;
    staged.commit()?;

    let done = ConversionDone {
        r#type: "done".to_string(),
        input: format!("{} clips merged", clips.len()),
        output: output.to_string_lossy().to_string(),
        archived_original: None,
        preset: "lossless-cut".to_string(),
    };
    serde_json::to_string(&done).map_err(|error| error.to_string())
}

#[tauri::command]
pub(crate) async fn scene_clip_render(
    window: tauri::Window,
    scene_id: String,
    source_path: String,
    start: f64,
    end: f64,
) -> Result<String, String> {
    log_info(
        "scene.clip.start",
        "Starting scene clip render",
        json!({ "sceneId": &scene_id, "source": &source_path, "start": start, "end": end }),
    );
    let app_data_dir = window
        .app_handle()
        .path()
        .app_data_dir()
        .map_err(|error| format!("Could not get app data directory: {error}"))?;

    let log_scene_id = scene_id.clone();
    let log_source = source_path.clone();
    let result = tauri::async_runtime::spawn_blocking(move || {
        generate_scene_clip(app_data_dir, scene_id, source_path, start, end)
    })
    .await
    .map_err(|error| error.to_string())?;

    match &result {
        Ok(payload) => log_info(
            "scene.clip.complete",
            "Scene clip render completed",
            json!({ "sceneId": log_scene_id, "source": log_source, "result": payload }),
        ),
        Err(error) => log_error(
            "scene.clip.error",
            "Scene clip render failed",
            json!({ "sceneId": log_scene_id, "source": log_source, "error": error }),
        ),
    }
    result
}

fn generate_scene_clip(
    app_data_dir: PathBuf,
    scene_id: String,
    source_path: String,
    start: f64,
    end: f64,
) -> Result<String, String> {
    if !start.is_finite() || !end.is_finite() || end <= start {
        return Err("Scene range must have a valid start and end time.".to_string());
    }

    let root = app_root()?;
    let ffmpeg = find_tool(&root, "ffmpeg");
    let ffprobe = find_tool(&root, "ffprobe");
    ensure_tool(&ffmpeg)?;

    let input = canonical_input_path(&source_path)?;
    // Carry the source's color metadata through onto the preview so the player
    // shows the same range/matrix the final export will use (defaults to
    // BT.709 limited when untagged). ffprobe is optional here - if it's
    // missing we still render with the BT.709 default.
    let color = if ensure_tool(&ffprobe).is_ok() {
        probe_color_metadata(&ffprobe, &input)
    } else {
        ColorMetadata::default()
    };
    // Content-fingerprint key so renames / copies / moves of the same file
    // all share the same cache folder. Path-based keys here would cache-
    // miss every time the user renamed the source.
    let source_key = content_fingerprint(&input).ok_or_else(|| {
        "Could not compute scene cache fingerprint for source file.".to_string()
    })?;
    let cache_dir = app_data_dir
        .join("scene_clips")
        .join(&source_key);
    fs::create_dir_all(&cache_dir)
        .map_err(|error| format!("Could not create scene clip cache folder: {error}"))?;

    let start_key = format!("{:.3}", start);
    let end_key = format!("{:.3}", end);
    // v7: software decode, and files are written whole then renamed into place
    // (bumped from v6 so previews left corrupt by two renders writing the same
    // file at once are made again). v6: tag source color metadata onto the
    // preview. v5: dropped scene_id from filename; (start, end) is
    // unique-per-source by definition since scenes don't overlap.
    let range_key = short_stable_id(&[&start_key, &end_key, "scene-clip-v7"]);
    let output = cache_dir.join(format!("{range_key}.mp4"));
    let duration = (end - start).max(0.05);

    // A second request for the same scene waits here for the first one and
    // then gets its finished file from the cache check below, instead of
    // starting a second ffmpeg on the same output.
    let lock = scene_clip_lock(&output);
    let _guard = lock.lock().unwrap_or_else(|poisoned| poisoned.into_inner());

    if output
        .metadata()
        .map(|metadata| metadata.len() > 1024)
        .unwrap_or(false)
    {
        return serialize_clip_preview_done(scene_id, output, duration, true);
    }

    let use_nvenc = *H264_NVENC_AVAILABLE
        .get_or_init(|| ffmpeg_listing(&ffmpeg, "-encoders").contains("h264_nvenc"));

    // Render into a private file and rename it into place only once ffmpeg
    // has finished, so the cache never holds a half-written or failed mp4.
    let partial = cache_dir.join(format!(
        "{range_key}.{}-{}.part.mp4",
        std::process::id(),
        SCENE_CLIP_PART_SEQUENCE.fetch_add(1, Ordering::Relaxed)
    ));
    let rendered = match render_scene_clip_job(&ffmpeg, &input, &partial, start, duration, use_nvenc, &color) {
        Ok(()) => Ok(()),
        // Software fallback: NVENC can refuse some sources (10-bit HEVC, exotic
        // pixel formats) where libx264 still happily encodes.
        Err(_) if use_nvenc => render_scene_clip_job(&ffmpeg, &input, &partial, start, duration, false, &color),
        Err(error) => Err(error),
    };
    if let Err(error) = rendered {
        let _ = fs::remove_file(&partial);
        return Err(error);
    }
    if let Err(error) = fs::rename(&partial, &output) {
        let _ = fs::remove_file(&partial);
        return Err(format!("Could not save the scene preview: {error}"));
    }

    serialize_clip_preview_done(scene_id, output, duration, false)
}

// One lock per scene preview file. Two requests for the same scene arrive at
// once whenever the player asks twice (React runs effects twice in development
// builds; a remount does it too). Before this, both started ffmpeg on the same
// output file, the two writes interleaved, and the result was a corrupt mp4
// that played as a black picture and was then served from the cache forever.
// Entries are tiny (one path each) and live for the session.
static SCENE_CLIP_LOCKS: OnceLock<StdMutex<HashMap<PathBuf, Arc<StdMutex<()>>>>> = OnceLock::new();
static SCENE_CLIP_PART_SEQUENCE: AtomicU64 = AtomicU64::new(0);

fn scene_clip_lock(output: &Path) -> Arc<StdMutex<()>> {
    let locks = SCENE_CLIP_LOCKS.get_or_init(|| StdMutex::new(HashMap::new()));
    let mut locks = locks.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    locks.entry(output.to_path_buf()).or_default().clone()
}

fn render_scene_clip_job(
    ffmpeg: &Path,
    input: &Path,
    output: &Path,
    start: f64,
    duration: f64,
    use_nvenc: bool,
    color: &ColorMetadata,
) -> Result<(), String> {
    // Dual -ss for fast accurate seek:
    //   - Coarse -ss BEFORE -i: ffmpeg keyframe-seeks straight to ~2s before
    //     the cut. Without this, the demuxer walks every packet from t=0,
    //     which for a scene 18 minutes into an episode is the dominant cost
    //     of the whole render (~3-5s of wasted decode work).
    //   - Precise -ss AFTER -i: decodes-and-discards the remaining frames up
    //     to the exact cut point. This preserves the original scene-boundary
    //     semantics (no encoder "bleed" frames at the head) - see
    //     CLAUDE.md "Clip extractor : scene boundary semantics".
    // -avoid_negative_ts make_zero is the muxer-level safety net for any
    // residual negative PTS.
    let coarse_back: f64 = 2.0;
    let coarse_start = (start - coarse_back).max(0.0);
    let fine_offset = (start - coarse_start).max(0.0);
    let mut args: Vec<String> = vec![
        "-y".to_string(),
        "-hide_banner".to_string(),
        "-nostdin".to_string(),
        "-loglevel".to_string(),
        "error".to_string(),
        "-ss".to_string(),
        format!("{coarse_start:.3}"),
        // Software decode, per the frame-accuracy rule (no hardware input
        // decoders when seeking or cutting). Measured 2026-11-15 on a 1080p
        // HEVC 10-bit episode: a 2.7 s scene took 0.73 to 0.84 s with software
        // decode against 0.78 to 0.91 s with -hwaccel auto, so nothing is lost.
        "-i".to_string(),
        input.to_string_lossy().to_string(),
        "-ss".to_string(),
        format!("{fine_offset:.3}"),
        "-t".to_string(),
        format!("{duration:.3}"),
        // Optional audio mapping: silent sources skip the audio stream without
        // failing the encode.
        "-map".to_string(),
        "0:v:0".to_string(),
        "-map".to_string(),
        "0:a:0?".to_string(),
        // Downscale to 720p max (preserve aspect, round width to even). The
        // min() guard keeps sub-720p sources at native size instead of
        // upscaling, which would just slow the encode for no quality gain.
        // Single quotes are intentional - they tell ffmpeg's expression
        // parser to treat the inner comma as a function arg, not a filter
        // chain separator. setparams is chained on so the preview carries the
        // same color tags the export will (scale preserves color; setparams
        // only labels). Defaults to BT.709 limited when the source is untagged.
        "-vf".to_string(),
        format!("scale=-2:'min(720,ih)',{}", setparams_filter(color)),
    ];

    if use_nvenc {
        args.extend([
            "-c:v".to_string(),
            "h264_nvenc".to_string(),
            "-preset".to_string(),
            "p1".to_string(),
            "-cq".to_string(),
            "23".to_string(),
            "-pix_fmt".to_string(),
            "yuv420p".to_string(),
        ]);
    } else {
        args.extend([
            "-c:v".to_string(),
            "libx264".to_string(),
            "-preset".to_string(),
            "ultrafast".to_string(),
            "-crf".to_string(),
            "23".to_string(),
            "-pix_fmt".to_string(),
            "yuv420p".to_string(),
        ]);
    }

    // Tag the source color metadata onto the preview (scale preserves color,
    // so this labels rather than converts). Untagged sources default to
    // BT.709 limited.
    args.extend(color_tag_args(color));

    args.extend([
        "-c:a".to_string(),
        "aac".to_string(),
        "-b:a".to_string(),
        "128k".to_string(),
        "-ac".to_string(),
        "2".to_string(),
        "-avoid_negative_ts".to_string(),
        "make_zero".to_string(),
        "-movflags".to_string(),
        "+faststart".to_string(),
        output.to_string_lossy().to_string(),
    ]);

    let result = cmd(ffmpeg)
        .args(args)
        .output()
        .map_err(|error| format!("Could not start ffmpeg scene clip renderer: {error}"))?;
    if result.status.success() {
        return Ok(());
    }

    let stderr = String::from_utf8_lossy(&result.stderr).trim().to_string();
    if stderr.is_empty() {
        Err(format!(
            "Scene clip renderer exited with code {}",
            result.status.code().unwrap_or(-1)
        ))
    } else {
        Err(stderr)
    }
}

// ============================================================================
// Featherweight offset-playback previews - playback plan + source proxy.
//
// Instead of materializing one re-encoded clip per scene, the frontend points
// ONE <video> at a single decode-friendly source and produces the illusion of
// N clips with a currentTime offset loop. clip_playback_plan decides whether
// the ORIGINAL is directly playable in WebView2 (mode "direct") or needs a
// shared low-res short-GOP proxy (mode "proxy"); build_source_proxy produces
// that proxy. Both are gated frontend-side on the featherweight_previews flag.
// ============================================================================

// Friendly-source clauses: each must hold for "direct" playback in WebView2.
const FRIENDLY_VIDEO_CODECS: &[&str] = &["h264", "avc1"];
const FRIENDLY_PIX_FMTS: &[&str] = &["yuv420p", "yuvj420p"];
const FRIENDLY_AUDIO_CODECS: &[&str] = &["aac", "mp3"];
const FRIENDLY_CONTAINERS: &[&str] = &["mp4", "m4v", "mov"];
const FRIENDLY_MAX_WIDTH: u32 = 1920;
const FRIENDLY_MAX_HEIGHT: u32 = 1080;

// Preview-quality cap, threaded from the Settings "Preview quality" dropdown as
// the `height` invoke arg (Rust never reads config.json). The frontend sends 0
// (and `None` when absent) for the "Source"/unlimited preset. The two helpers
// below intentionally map None/0 DIFFERENTLY because the ceiling means two
// different things in the two call sites:
//   * resolve_preview_cap - the DIRECT-vs-PROXY decision. Source = no cap, so a
//     friendly file at any height stays "direct" (current behavior preserved).
//   * resolve_proxy_height - the forced ENCODE height. Source = cap at 1080,
//     because WebView2 gains nothing above 1080 even when a proxy is forced.

// Decision ceiling: None/0 (Source preset) -> None (don't force a proxy on an
// otherwise-friendly file); any other height -> Some(h).
fn resolve_preview_cap(height: Option<u32>) -> Option<u32> {
    match height {
        None | Some(0) => None,
        Some(h) => Some(h),
    }
}

// Encode ceiling: None/0 (Source preset) -> 1080 (no WebView2 benefit above
// that); any other height -> that height. The min(h,ih) clamp in the scale
// filter still prevents upscaling a shorter source.
fn resolve_proxy_height(height: Option<u32>) -> u32 {
    match height {
        None | Some(0) => 1080,
        Some(h) => h,
    }
}

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct PlaybackPlan {
    pub mode: String, // "direct" | "proxy"
    pub video_codec: Option<String>,
    pub audio_codec: Option<String>,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub pix_fmt: Option<String>,
    pub container: Option<String>,
    pub in_scope: bool,
    pub reasons: Vec<String>,
}

// True iff `path` resolves under one of the asset-protocol scope roots
// ($HOME / $APPDATA / $RESOURCE - see tauri.conf.json assetProtocol.scope).
// convertFileSrc() 403s for anything outside these, so an off-scope original
// is unplayable in WebView2 regardless of codec and MUST be proxied.
fn path_in_asset_scope(app: &tauri::AppHandle, path: &Path) -> bool {
    let resolver = app.path();
    let roots = [
        resolver.home_dir().ok(),
        resolver.app_data_dir().ok(),
        resolver.resource_dir().ok(),
    ];
    // Compare canonicalized forms so symlinks / `\\?\` prefixes / casing don't
    // produce false negatives. Falls back to the raw path if canonicalize fails.
    let canonical = path.canonicalize().unwrap_or_else(|_| path.to_path_buf());
    for root in roots.into_iter().flatten() {
        let root_canonical = root.canonicalize().unwrap_or(root);
        if canonical.starts_with(&root_canonical) {
            return true;
        }
    }
    false
}

// Lowercase file extension without the dot, if any.
fn lowercase_extension(path: &Path) -> Option<String> {
    path.extension()
        .and_then(|ext| ext.to_str())
        .map(|ext| ext.to_ascii_lowercase())
}

// Probe a source once and decide direct-vs-proxy. FRIENDLY (direct) requires
// ALL clauses; any failure routes to the always-in-scope, always-H.264 proxy
// (AAC or Opus sound). The proxy itself never needs this plan: it is friendly by
// construction.
#[tauri::command]
pub(crate) async fn clip_playback_plan(
    app: tauri::AppHandle,
    source_path: String,
    height: Option<u32>,
) -> Result<PlaybackPlan, String> {
    log_info(
        "clip.playback_plan.start",
        "Computing clip playback plan",
        json!({ "source": &source_path, "height": height }),
    );
    let result = tauri::async_runtime::spawn_blocking(move || compute_playback_plan(&app, source_path, height))
        .await
        .map_err(|error| error.to_string())?;
    match &result {
        Ok(plan) => log_info(
            "clip.playback_plan.complete",
            "Computed clip playback plan",
            json!({ "mode": &plan.mode, "inScope": plan.in_scope, "reasons": &plan.reasons }),
        ),
        Err(error) => log_error(
            "clip.playback_plan.error",
            "Could not compute clip playback plan",
            json!({ "error": error }),
        ),
    }
    result
}

fn compute_playback_plan(
    app: &tauri::AppHandle,
    source_path: String,
    height: Option<u32>,
) -> Result<PlaybackPlan, String> {
    let root = app_root()?;
    let ffprobe = find_tool(&root, "ffprobe");
    ensure_tool(&ffprobe)?;
    let input = canonical_input_path(&source_path)?;

    let summary: MediaSummary = probe_media_summary(&ffprobe, &input).unwrap_or_default();
    let container = lowercase_extension(&input);
    let in_scope = path_in_asset_scope(app, &input);
    // Source/unlimited -> None (no extra cap); any preset height -> Some(h).
    let cap = resolve_preview_cap(height);

    let mut reasons: Vec<String> = Vec::new();

    match summary.video_codec.as_deref() {
        Some(codec) if FRIENDLY_VIDEO_CODECS.contains(&codec) => {}
        Some(codec) => reasons.push(format!("video codec {codec} not WebView2-friendly")),
        None => reasons.push("no readable video stream".to_string()),
    }

    match summary.pix_fmt.as_deref() {
        Some(pix) if FRIENDLY_PIX_FMTS.contains(&pix) => {}
        Some(pix) => reasons.push(format!("pixel format {pix} not 8-bit 4:2:0")),
        None => reasons.push("unknown pixel format".to_string()),
    }

    // No audio stream is friendly (a silent source plays fine). A present audio
    // stream must be aac/mp3, or WebView2 plays video with no sound.
    match summary.audio_codec.as_deref() {
        None => {}
        Some(codec) if FRIENDLY_AUDIO_CODECS.contains(&codec) => {}
        Some(codec) => reasons.push(format!("audio codec {codec} not WebView2-friendly")),
    }

    match container.as_deref() {
        Some(ext) if FRIENDLY_CONTAINERS.contains(&ext) => {}
        Some(ext) => reasons.push(format!("container .{ext} not demuxable by <video>")),
        None => reasons.push("unknown container".to_string()),
    }

    match (summary.width, summary.height) {
        (Some(w), Some(h)) if w <= FRIENDLY_MAX_WIDTH && h <= FRIENDLY_MAX_HEIGHT => {}
        (Some(w), Some(h)) => reasons.push(format!("resolution {w}x{h} exceeds 1920x1080")),
        _ => reasons.push("unknown resolution".to_string()),
    }

    // Cap-aware proxy gate (independent of the 1920x1080 WebView2-friendliness
    // clause above): a friendly source TALLER than the chosen preview cap should
    // build a proxy so weak machines get a smoother, lower-res preview even on an
    // otherwise-direct file. Source preset (cap == None) skips this entirely, so
    // friendly files stay direct (current behavior).
    if let (Some(cap_h), Some(h)) = (cap, summary.height) {
        if h > cap_h {
            reasons.push(format!("source height {h} exceeds preview cap {cap_h}p"));
        }
    }

    if !in_scope {
        reasons.push("source outside asset-protocol scope ($HOME/$APPDATA/$RESOURCE)".to_string());
    }

    let mode = if reasons.is_empty() { "direct" } else { "proxy" };

    Ok(PlaybackPlan {
        mode: mode.to_string(),
        video_codec: summary.video_codec,
        audio_codec: summary.audio_codec,
        width: summary.width,
        height: summary.height,
        pix_fmt: summary.pix_fmt,
        container,
        in_scope,
        reasons,
    })
}

// Build (or reuse) the shared low-res short-GOP proxy for an unfriendly / off-
// scope source. Whole-file (NO -ss) so scene timecodes map 1:1 onto the proxy
// timeline; capped at the chosen preview height (the Settings "Preview quality"
// dropdown - default 240p, never upscaled), short fixed GOP + no B-frames so
// currentTime seeks land near a keyframe; yuv420p + AAC/Opus + faststart mp4 so it is
// friendly by construction and always lives under $APPDATA (in asset scope).
// Mirrors generate_scene_clip: NVENC fast path with a libx264 fallback (CPU/GPU
// parity), content-fingerprint cache key (which folds in the height so distinct
// qualities cache separately), atomic tmp+rename, progress events. The in-flight
// ffmpeg PID lives in PROXY_CHILD_PID so a new source selection / teardown
// cancels it. `height` carries the Settings cap (None/Some(0) = Source preset,
// which the encode caps at 1080 since WebView2 gains nothing above that).
#[tauri::command]
pub(crate) async fn build_source_proxy(
    window: tauri::Window,
    source_path: String,
    force: bool,
    height: Option<u32>,
    request_id: Option<String>,
) -> Result<String, String> {
    let start = std::time::Instant::now();
    let request_id = request_id.unwrap_or_else(generated_source_proxy_request_id);
    log_info(
        "clip.source_proxy.start",
        "Building source proxy",
        json!({ "source": &source_path, "height": height, "requestId": &request_id }),
    );
    // Serialize proxy builds: the single PROXY_CHILD_PID slot can only track one
    // encode, so hold this guard across the supersede-kill below AND the
    // spawn_blocking await. This guarantees exactly one live proxy encode owns
    // the slot at a time - a second invoke waits here instead of racing past the
    // best-effort kill and orphaning the first ffmpeg.
    let _build_guard = PROXY_BUILD_LOCK.get_or_init(|| AsyncMutex::new(())).lock().await;

    // A new source build supersedes any in-flight one - cancel it first so we
    // never run two proxy encodes at once (mirror the single-source contract).
    kill_child_pid(&PROXY_CHILD_PID);

    let app_data_dir = window
        .app_handle()
        .path()
        .app_data_dir()
        .map_err(|error| format!("Could not get app data directory: {error}"))?;

    let log_source = source_path.clone();
    let log_request_id = request_id.clone();
    let result = tauri::async_runtime::spawn_blocking(move || {
        generate_source_proxy(window, app_data_dir, source_path, force, height, request_id)
    })
    .await
    .map_err(|error| error.to_string())?;

    match &result {
        Ok(path) => log_info(
            "clip.source_proxy.complete",
            "Source proxy ready",
            json!({ "source": log_source, "proxy": path, "requestId": log_request_id, "elapsed_s": start.elapsed().as_secs_f64() }),
        ),
        Err(error) => log_error(
            "clip.source_proxy.error",
            "Source proxy build failed",
            json!({ "source": log_source, "requestId": log_request_id, "error": error, "elapsed_s": start.elapsed().as_secs_f64() }),
        ),
    }
    result
}

fn generate_source_proxy(
    window: tauri::Window,
    app_data_dir: PathBuf,
    source_path: String,
    force: bool,
    height: Option<u32>,
    request_id: String,
) -> Result<String, String> {
    let root = app_root()?;
    let ffmpeg = find_tool(&root, "ffmpeg");
    let ffprobe = find_tool(&root, "ffprobe");
    ensure_tool(&ffmpeg)?;

    // Resolve the encode height once: Source preset (None/0) caps at 1080 (no
    // WebView2 benefit above that); any preset height is used verbatim. The
    // min(h,ih) clamp in the scale filter still prevents upscaling. Defaulting
    // here also defends any non-Settings caller (warmup/other paths) that omits
    // the arg - they get the historical behavior.
    let h: u32 = resolve_proxy_height(height);

    let input = canonical_input_path(&source_path)?;
    // Carry the source's color metadata onto the proxy so offset playback looks
    // identical to the original (defaults to BT.709 limited when untagged).
    // ffprobe is optional - without it we still encode with the BT.709 default.
    let ffprobe_ok = ensure_tool(&ffprobe).is_ok();
    let color = if ffprobe_ok {
        probe_color_metadata(&ffprobe, &input)
    } else {
        ColorMetadata::default()
    };

    // Content fingerprint so renames / copies of the same file share the cache.
    let source_key = content_fingerprint(&input)
        .ok_or_else(|| "Could not compute source proxy fingerprint.".to_string())?;
    let cache_dir = app_data_dir.join("source_proxies").join(&source_key);
    fs::create_dir_all(&cache_dir)
        .map_err(|error| format!("Could not create source proxy cache folder: {error}"))?;

    let use_nvenc = *H264_NVENC_AVAILABLE
        .get_or_init(|| ffmpeg_listing(&ffmpeg, "-encoders").contains("h264_nvenc"));
    let encoder_decision = if use_nvenc { "nvenc" } else { "x264" };

    // Cache key folds in the resolution target + encoder decision + protocol
    // version. The height is the actual encode cap (e.g. "360p") so each preview
    // quality caches as a distinct proxy and switching rebuilds rather than
    // serving a stale size. NOT bumping "source-proxy-v3": the height now
    // distinguishes the key, so existing 240p caches stay valid for the 240p
    // preset. Bump "source-proxy-v3" only to invalidate every cached proxy.
    let proxy_key = short_stable_id(&[&source_key, &format!("{h}p"), encoder_decision, "source-proxy-v3"]);
    let output = cache_dir.join(format!("{proxy_key}.mp4"));

    // >1024-byte cache hit short-circuit (matches every other app cache).
    // `force` (from "extract again") bypasses it: a stale/buggy proxy must never
    // mask a rebuild, or any proxy fix is invisible behind the cache. The atomic
    // rename below replaces the old file on success.
    if !force
        && output
            .metadata()
            .map(|metadata| metadata.len() > 1024)
            .unwrap_or(false)
    {
        return Ok(output.to_string_lossy().to_string());
    }

    let duration = probe_duration(&ffprobe, &input).unwrap_or(0.0);

    // Sound decision for the proxy: copy a playable AAC track, else Opus.
    // Without ffprobe we cannot tell, so we encode. Old cached proxies (AAC
    // sound) stay valid; the cache key is unchanged on purpose.
    let first_audio = if ffprobe_ok {
        probe_first_audio_stream(&ffprobe, &input)
    } else {
        None
    };
    let audio_args = proxy_audio_args(first_audio.as_ref(), legacy_proxy_audio_requested());
    // Copy or Opus can fail where plain AAC works (a track the MP4 muxer
    // rejects, an ffmpeg build without Opus), so a failure retries with it.
    let plain_aac_args = plain_aac_proxy_audio_args();
    let audio_not_plain_aac = audio_args != plain_aac_args;

    // Atomic write: encode to a per-process tmp file, then rename into place so
    // a concurrent reader never sees a half-written proxy.
    let tmp_output = cache_dir.join(format!("{proxy_key}.{}.tmp.mp4", std::process::id()));
    let _ = fs::remove_file(&tmp_output);

    let primary = run_source_proxy_job(
        &window, &ffmpeg, &input, &tmp_output, duration, &source_path, &request_id, use_nvenc, &color, h,
        &audio_args,
    );

    if let Err(error) = primary {
        // NVENC can refuse exotic sources where libx264 still succeeds; mirror
        // generate_scene_clip's fallback. A copied or Opus sound track that
        // fails is also retried, with plain AAC sound. A user
        // cancel (PID kill) must NOT be retried: it surfaces as a
        // cancellation, not an encoder failure.
        if error.contains("cancelled") {
            let _ = fs::remove_file(&tmp_output);
            return Err(error);
        }
        if use_nvenc || audio_not_plain_aac {
            log_warn(
                "clip.source_proxy.fallback",
                "Proxy build failed; retrying with libx264 and plain AAC sound",
                json!({ "error": &error, "nvenc": use_nvenc, "audioArgs": &audio_args }),
            );
            let _ = fs::remove_file(&tmp_output);
            run_source_proxy_job(
                &window, &ffmpeg, &input, &tmp_output, duration, &source_path, &request_id, false, &color, h,
                &plain_aac_args,
            )?;
        } else {
            let _ = fs::remove_file(&tmp_output);
            return Err(error);
        }
    }

    fs::rename(&tmp_output, &output)
        .map_err(|error| format!("Could not finalize source proxy: {error}"))?;

    Ok(output.to_string_lossy().to_string())
}

// What the preview proxy needs to know about the source's FIRST audio track
// (the one `-map 0:a:0?` picks) to decide whether its sound can be copied.
#[derive(Clone, Debug, Default, PartialEq)]
struct ProxyAudioStream {
    codec: String,
    profile: Option<String>,
    channels: Option<u32>,
}

// Probe the first audio track. None = no audio track, or ffprobe failed; both
// lead to the re-encode branch, which is also harmless for silent sources.
fn probe_first_audio_stream(ffprobe: &Path, input: &Path) -> Option<ProxyAudioStream> {
    let output = cmd(ffprobe)
        .args([
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name,profile,channels",
            "-of",
            "json",
        ])
        .arg(input)
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let parsed: serde_json::Value = serde_json::from_slice(&output.stdout).ok()?;
    let stream = parsed.get("streams")?.as_array()?.first()?.clone();
    Some(ProxyAudioStream {
        codec: stream.get("codec_name")?.as_str()?.to_ascii_lowercase(),
        profile: stream
            .get("profile")
            .and_then(serde_json::Value::as_str)
            .map(str::to_string),
        channels: stream
            .get("channels")
            .and_then(serde_json::Value::as_u64)
            .map(|v| v as u32),
    })
}

// AAC profiles WebView2 plays from an MP4 (plain AAC and the HE variants).
// Main / LTP / SSR are rare and not reliably decoded, so they get re-encoded.
const PROXY_COPYABLE_AAC_PROFILES: &[&str] = &["LC", "HE-AAC", "HE-AACv2"];

// True when the first audio track can go into the proxy untouched: AAC of a
// profile the webview plays, mono or stereo (multichannel is re-encoded to
// stereo as before, so the preview never depends on the webview's downmix).
fn proxy_audio_copyable(stream: &ProxyAudioStream) -> bool {
    stream.codec == "aac"
        && stream
            .profile
            .as_deref()
            .map(|profile| PROXY_COPYABLE_AAC_PROFILES.contains(&profile))
            .unwrap_or(false)
        && matches!(stream.channels, Some(1) | Some(2))
}

// DEV-only A/B switch: AMV_DEV_PROXY_AUDIO=legacy restores the old full-quality
// AAC re-encode for every source. Compiled out of release builds.
fn legacy_proxy_audio_requested() -> bool {
    cfg!(debug_assertions)
        && std::env::var("AMV_DEV_PROXY_AUDIO")
            .map(|value| value.eq_ignore_ascii_case("legacy"))
            .unwrap_or(false)
}

// Sound arguments for the preview proxy (both encoder branches use the same
// ones, CPU/GPU parity). The proxy's sound is heard in the scene viewer, so it
// is kept. ffmpeg's default AAC encoder needed ~43 s per 24-minute episode and
// made the sound, not the picture, the slow part of the build. Now:
// - an AAC track the webview plays is copied untouched (no time, no loss);
// - anything else (FLAC, Opus, AC3, multichannel...) becomes 96k stereo Opus,
//   ~8 s per episode, which WebView2 plays from an MP4. ffmpeg's "fast" AAC
//   coder was tried and rejected: it ignores the bitrate (~15 kbps) and audibly
//   dulls the treble.
// `legacy` (dev A/B switch) and the failure retry use plain AAC, which every
// ffmpeg build can write.
fn proxy_audio_args(first_audio: Option<&ProxyAudioStream>, legacy: bool) -> Vec<String> {
    if legacy {
        return plain_aac_proxy_audio_args();
    }
    if first_audio.map(proxy_audio_copyable).unwrap_or(false) {
        return vec!["-c:a".to_string(), "copy".to_string()];
    }
    vec![
        "-c:a".to_string(),
        "libopus".to_string(),
        "-b:a".to_string(),
        "96k".to_string(),
        "-ac".to_string(),
        "2".to_string(),
    ]
}

// The original proxy sound settings: 96k stereo AAC with ffmpeg's built-in
// encoder. Slow, but available in every ffmpeg build.
fn plain_aac_proxy_audio_args() -> Vec<String> {
    vec![
        "-c:a".to_string(),
        "aac".to_string(),
        "-b:a".to_string(),
        "96k".to_string(),
        "-ac".to_string(),
        "2".to_string(),
    ]
}

#[cfg(test)]
mod proxy_audio_tests {
    use super::*;

    fn stream(codec: &str, profile: Option<&str>, channels: Option<u32>) -> ProxyAudioStream {
        ProxyAudioStream {
            codec: codec.to_string(),
            profile: profile.map(str::to_string),
            channels,
        }
    }

    #[test]
    fn stereo_and_mono_aac_lc_and_he_are_copied() {
        for profile in ["LC", "HE-AAC", "HE-AACv2"] {
            for channels in [1, 2] {
                let s = stream("aac", Some(profile), Some(channels));
                assert_eq!(proxy_audio_args(Some(&s), false), vec!["-c:a", "copy"]);
            }
        }
    }

    #[test]
    fn other_sound_is_encoded_to_stereo_opus() {
        let fast = vec!["-c:a", "libopus", "-b:a", "96k", "-ac", "2"];
        let cases = [
            stream("flac", None, Some(2)),
            stream("opus", None, Some(2)),
            stream("ac3", None, Some(6)),
            stream("eac3", None, Some(6)),
            stream("aac", Some("LC"), Some(6)),
            stream("aac", Some("Main"), Some(2)),
            stream("aac", None, Some(2)),
            stream("aac", Some("LC"), None),
        ];
        for s in cases {
            assert_eq!(proxy_audio_args(Some(&s), false), fast, "{s:?}");
        }
        assert_eq!(proxy_audio_args(None, false), fast);
    }

    #[test]
    fn legacy_switch_restores_the_old_encode() {
        let s = stream("aac", Some("LC"), Some(2));
        let legacy = vec!["-c:a", "aac", "-b:a", "96k", "-ac", "2"];
        assert_eq!(proxy_audio_args(Some(&s), true), legacy);
        assert_eq!(proxy_audio_args(None, true), legacy);
        assert_eq!(plain_aac_proxy_audio_args(), legacy);
    }

    // Real-file check of the probe, run only when AMV_PROXY_AUDIO_PROBE is set
    // to "<ffprobe path>|<media path>|<expected: copy or encode>".
    #[test]
    fn probe_decision_on_real_file() {
        let Ok(spec) = std::env::var("AMV_PROXY_AUDIO_PROBE") else { return };
        let parts: Vec<&str> = spec.split('|').collect();
        let stream = probe_first_audio_stream(Path::new(parts[0]), Path::new(parts[1]));
        let args = proxy_audio_args(stream.as_ref(), false);
        let decision = if args[1] == "copy" { "copy" } else { "encode" };
        assert_eq!(decision, parts[2], "{stream:?}");
    }
}

fn run_source_proxy_job(
    window: &tauri::Window,
    ffmpeg: &Path,
    input: &Path,
    output: &Path,
    duration: f64,
    source_path: &str,
    request_id: &str,
    use_nvenc: bool,
    color: &ColorMetadata,
    height: u32,
    audio_args: &[String],
) -> Result<(), String> {
    // Whole-file transcode (NO -ss) so the proxy timeline matches the source
    // 1:1. The decode prefix and -vf chain diverge by encoder so the NVENC path
    // can keep every frame on the GPU end-to-end while CPU users stay on a
    // pure-software pipeline (CPU/GPU parity rule).
    //
    // NVENC path (full-VRAM): `-hwaccel cuda -hwaccel_output_format cuda` keeps
    // NVDEC output as CUDA hwframes, then scale_cuda resizes on the GPU and
    // hands frames straight to NVENC -- no download-to-RAM / CPU-libswscale /
    // re-upload round-trip (that round-trip was the build-time cost). Two hard
    // requirements verified on this build: (1) setparams MUST precede scale_cuda
    // -- if dropped or placed after, ffmpeg inserts a CPU auto_scale to reconcile
    // unknown->bt709 colorspace which can't run on a CUDA hwframe and hard-fails
    // (exit 127), breaking untagged sources (the common anime case); (2) NO
    // top-level `-pix_fmt yuv420p` -- it's expressed as `scale_cuda=...:format=
    // yuv420p` instead, since a top-level pix_fmt against a cuda hwframe forces a
    // CPU conversion or fails. If NVDEC can't handle a codec the primary job
    // errors and the existing libx264 fallback retries with `auto`.
    //
    // libx264 path: plain `-hwaccel auto` (non-NVIDIA machines decode cleanly)
    // and the CPU scale/setparams chain, unchanged.
    let mut args: Vec<String> = vec![
        "-y".to_string(),
        "-hide_banner".to_string(),
        "-nostdin".to_string(),
    ];

    if use_nvenc {
        args.extend([
            "-hwaccel".to_string(),
            "cuda".to_string(),
            "-hwaccel_output_format".to_string(),
            "cuda".to_string(),
        ]);
    } else {
        args.extend([
            "-hwaccel".to_string(),
            "auto".to_string(),
        ]);
    }

    args.extend([
        "-i".to_string(),
        input.to_string_lossy().to_string(),
        // Optional audio: silent sources skip the audio stream without failing.
        "-map".to_string(),
        "0:v:0".to_string(),
        "-map".to_string(),
        "0:a:0?".to_string(),
    ]);

    // Configurable height cap from the Settings "Preview quality" dropdown
    // (default 240; never upscale via the min() guard). setparams carries the
    // same color tags as the export (scaling preserves color; setparams only
    // labels). Single quotes keep the inner comma an expression arg, not a
    // filter-chain separator. NVENC: setparams FIRST, then GPU scale_cuda (with
    // format) so the whole chain runs on cuda hwframes. CPU: software scale then
    // setparams. Both branches honor the SAME height (CPU/GPU parity).
    args.push("-vf".to_string());
    if use_nvenc {
        args.push(format!(
            "{},scale_cuda=-2:'min({height},ih)':format=yuv420p",
            setparams_filter(color)
        ));
    } else {
        args.push(format!("scale=-2:'min({height},ih)',{}", setparams_filter(color)));
    }

    if use_nvenc {
        // Short fixed GOP, no scene-cut, forced IDR, no B-frames so every
        // currentTime seek lands cleanly near a keyframe for tight offset loops.
        args.extend([
            "-c:v".to_string(),
            "h264_nvenc".to_string(),
            "-preset".to_string(),
            "p4".to_string(),
            "-rc".to_string(),
            "vbr".to_string(),
            "-cq".to_string(),
            "30".to_string(),
            "-g".to_string(),
            "12".to_string(),
            "-no-scenecut".to_string(),
            "1".to_string(),
            "-forced-idr".to_string(),
            "1".to_string(),
            "-bf".to_string(),
            "0".to_string(),
            // No top-level -pix_fmt here: the output pixel format is set on the
            // GPU via `scale_cuda=...:format=yuv420p` (see -vf above). A
            // top-level pix_fmt against a cuda hwframe forces a CPU conversion.
        ]);
    } else {
        args.extend([
            "-c:v".to_string(),
            "libx264".to_string(),
            "-preset".to_string(),
            "veryfast".to_string(),
            "-crf".to_string(),
            "30".to_string(),
            "-g".to_string(),
            "12".to_string(),
            "-keyint_min".to_string(),
            "12".to_string(),
            "-sc_threshold".to_string(),
            "0".to_string(),
            "-bf".to_string(),
            "0".to_string(),
            "-pix_fmt".to_string(),
            "yuv420p".to_string(),
        ]);
    }

    // Output-side color tags matching the in-graph setparams above.
    args.extend(color_tag_args(color));

    // Sound: copied when the source track is webview-playable AAC, otherwise
    // stereo Opus (see proxy_audio_args).
    args.extend(audio_args.iter().cloned());

    args.extend([
        "-movflags".to_string(),
        "+faststart".to_string(),
        "-progress".to_string(),
        "pipe:1".to_string(),
        "-stats_period".to_string(),
        "0.5".to_string(),
        output.to_string_lossy().to_string(),
    ]);

    // Forward a "proxy-progress" side-channel { sourcePath, requestId, percent, stage } so
    // the grid can show which source is building. The tapped FFmpeg runner
    // suppresses the shared conversion stream, and this source-specific stream
    // is bookended with "starting" and terminal "complete"/"error" ticks.
    let _ = window.emit(
        "proxy-progress",
        json!({ "sourcePath": source_path, "requestId": request_id, "percent": 0.0, "stage": "starting" }),
    );

    let label = if use_nvenc {
        "Building preview proxy"
    } else {
        "Building preview proxy (libx264)"
    };
    let result = crate::video_cmds::run_ffmpeg_with_progress_tap(
        window,
        ffmpeg,
        args,
        duration,
        label,
        Some(&PROXY_CHILD_PID),
        Some(("proxy-progress", source_path, request_id)),
    );

    let stage = if result.is_ok() { "complete" } else { "error" };
    let _ = window.emit(
        "proxy-progress",
        json!({ "sourcePath": source_path, "requestId": request_id, "percent": if result.is_ok() { 100.0 } else { 0.0 }, "stage": stage }),
    );

    result
}

// Pay ffmpeg's cold-start tax (process spawn + DLL loads + NVENC capability
// probe) once at app warmup, not on the user's first scene-preview click.
// On Windows the first ffmpeg invocation per session is ~400-900ms slower
// than subsequent ones because tools/ffmpeg-shared/avcodec-62.dll and ~6
// other DLLs cold-load from disk; the NVENC probe doubles that by spawning
// a second ffmpeg just to ask `-encoders`. Done as a fire-and-forget
// background task so it doesn't block the rest of the warmup.
//
// Idempotent: if H264_NVENC_AVAILABLE is already set, the work has already
// been done in this process, so subsequent calls are no-ops. Both clip
// modes (CPU + GPU) hit scene_clip_render, so the warmup is registered as
// its own Tauri command and called unconditionally from app startup -
// gating it on clipMode would leave CPU users with the cold-start tax on
// their first preview click, violating the CPU/GPU parity rule.
fn warm_ffmpeg_background() {
    if H264_NVENC_AVAILABLE.get().is_some() {
        return;
    }
    std::thread::spawn(|| {
        let Ok(root) = app_root() else { return };
        let ffmpeg = find_tool(&root, "ffmpeg");
        if ensure_tool(&ffmpeg).is_err() {
            log_warn(
                "clip.warmup.ffmpeg.missing",
                "Could not warm ffmpeg: binary not found",
                Value::Null,
            );
            return;
        }
        // Touch the DLLs by running a no-op. We don't care about the output.
        let _ = cmd(&ffmpeg)
            .args(["-hide_banner", "-version"])
            .output();
        // Cache the NVENC capability so the first scene_clip_render doesn't
        // spawn a second ffmpeg to discover it.
        H264_NVENC_AVAILABLE
            .get_or_init(|| ffmpeg_listing(&ffmpeg, "-encoders").contains("h264_nvenc"));
        log_info(
            "clip.warmup.ffmpeg.done",
            "Warmed ffmpeg DLL cache + NVENC probe",
            Value::Null,
        );
    });
}

#[tauri::command]
pub(crate) async fn warmup_ffmpeg() -> Result<(), String> {
    warm_ffmpeg_background();
    Ok(())
}

#[tauri::command]
pub(crate) async fn warmup_clip_server(app: tauri::AppHandle) -> Result<(), String> {
    log_info("clip.server.warmup.start", "Starting clip server warmup", Value::Null);
    warm_ffmpeg_background();
    let mutex: &AsyncMutex<Option<AsyncChild>> = CLIP_SERVER.get_or_init(|| AsyncMutex::new(None));
    let mut guard = mutex.lock().await;

    if let Some(child) = guard.as_mut() {
        if child.try_wait().map(|status| status.is_none()).unwrap_or(false) {
            // Still running
            log_info("clip.server.warmup.skip", "Clip server is already running", Value::Null);
            let _ = app.emit("clip-server-event", serde_json::json!({"type": "ready"}));
            return Ok(());
        }
        // Process died, clear it
        log_warn("clip.server.dead", "Clip server process had exited before warmup", Value::Null);
        *guard = None;
    }

    let root = app_root()?;
    let mut command = AsyncCommand::new(python_exe_checked(&root)?);
    command
        .arg("-I")
        .arg(clip_cli_path(&root))
        .arg("--server")
        .current_dir(&root)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped());
    apply_python_env_async(&mut command);

    #[cfg(target_os = "windows")]
    {
        command.creation_flags(0x0800_0000);
    }

    let mut child = command.spawn().map_err(|e| {
        log_error(
            "clip.server.spawn.error",
            "Failed to spawn clip server",
            json!({ "error": e.to_string() }),
        );
        format!("Failed to spawn clip server: {e}")
    })?;
    let stdout = child.stdout.take().ok_or("Failed to take stdout")?;
    let stderr = child.stderr.take().ok_or("Failed to take stderr")?;

    let app_handle = app.clone();
    tauri::async_runtime::spawn(async move {
        let mut reader = AsyncBufReader::new(stdout).lines();
        while let Ok(Some(line)) = reader.next_line().await {
            let line: &str = line.trim();
            if line.is_empty() {
                continue;
            }
            if line == "READY" {
                log_info("clip.server.ready", "Clip server reported ready", Value::Null);
                let _ = app_handle.emit("clip-server-event", serde_json::json!({"type": "ready"}));
                continue;
            }
            if let Ok(value) = serde_json::from_str::<Value>(line) {
                let event_type = value.get("type").and_then(Value::as_str);
                let is_progress = event_type == Some("progress");
                if matches!(event_type, Some("log") | Some("error") | Some("done")) {
                    let level = if event_type == Some("error") { "error" } else { "info" };
                    append_app_log(level, "clip.server.event", "Clip server emitted event", value.clone());
                }
                if event_type == Some("done") {
                    if let Ok(app_data_dir) = app_handle.path().app_data_dir() {
                        try_persist_scene_cache(&app_data_dir, &value);
                    }
                }
                let _ = app_handle.emit("clip-server-event", &value);
                // Also emit to clip-progress for backward compatibility if it's a progress event
                if is_progress {
                    let _ = app_handle.emit("clip-progress", &value);
                }
            }
        }
    });

    let app_handle_err = app.clone();
    tauri::async_runtime::spawn(async move {
        let mut reader = AsyncBufReader::new(stderr).lines();
        while let Ok(Some(line)) = reader.next_line().await {
            log_warn(
                "clip.server.stderr",
                "Clip server stderr",
                json!({ "line": &line }),
            );
            let _ = app_handle_err.emit("clip-server-event", serde_json::json!({"type": "log", "message": line}));
        }
    });

    *guard = Some(child);
    log_info("clip.server.spawn.complete", "Clip server spawned", Value::Null);
    Ok(())
}

// Scene-detection cache. The expensive AI pass (TransNetV2 / PySceneDetect)
// is fully determined by the input file's content + extraction mode, so
// the result can be reused verbatim on re-select. The cache key is purely
// content-based:
// - sampling SHA-256 fingerprint (head + middle + tail + size) - uniquely
//   identifies the bytes regardless of path, rename, or copy. Renaming a
//   file or extracting a duplicate copy in a different folder both reuse
//   the cache for free.
// - mode (CPU vs GPU may detect slightly differently)
// - protocol version (bump to invalidate the whole cache atomically)
// On cache hit, the original payload's "input" field (the path of the
// file the original extraction ran on) is overwritten with the path the
// user actually selected, so the rest of the app sees the correct path.
//
// v4: CPU detector switched from the old mean-abs-diff scorer to
// PySceneDetect's ContentDetector - the bump forces existing CPU-mode
// results to re-detect once on next select instead of serving stale cuts.
// (GPU caches drop too; GPU re-detection is deterministic, so it's cheap.)
const CLIP_SCENES_CACHE_VERSION: &str = "clip-scenes-v4";

pub(crate) fn scene_cache_key(input: &Path, mode: &str) -> Option<String> {
    // Path/size/mtime are deliberately NOT in the key. The fingerprint
    // already uniquely identifies the file's content (it folds in the
    // size as a salt), so any path-dependent factor would just defeat
    // cross-rename and cross-copy dedup. canonicalize() is still needed
    // to resolve the file the user pointed at - but only so we can read
    // its bytes for the fingerprint, not to make it part of the key.
    let canonical = input.canonicalize().ok()?;
    let fingerprint = content_fingerprint(&canonical)?;
    Some(short_stable_id(&[
        &fingerprint,
        mode,
        CLIP_SCENES_CACHE_VERSION,
    ]))
}

pub(crate) fn scene_cache_path(app_data_dir: &Path, key: &str) -> PathBuf {
    app_data_dir
        .join("clip_scenes_cache")
        .join(format!("{key}.json"))
}

pub(crate) fn read_scene_cache(path: &Path) -> Option<Value> {
    let content = fs::read_to_string(path).ok()?;
    serde_json::from_str(&content).ok()
}

fn write_scene_cache(path: &Path, payload: &Value) {
    // Atomic write via tmp + rename so a concurrent reader can't observe
    // a truncated JSON file (fs::write truncates in place). The 300-scene
    // payload is hundreds of KB; a torn read would silently fail
    // deserialization and re-trigger the full AI pass.
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let Ok(text) = serde_json::to_string(payload) else { return };
    let tmp = path.with_extension("json.tmp");
    if fs::write(&tmp, text).is_ok() {
        let _ = fs::rename(&tmp, path);
    }
}

// Called from both the persistent-server reader and the one-shot reader on
// every "done" event so successful extractions self-populate the cache
// regardless of which path produced them. The input + mode come straight
// from the done payload (clip_cli.py emits them), so this stays correct
// even if multiple extractions overlap.
pub(crate) fn try_persist_scene_cache(app_data_dir: &Path, done_payload: &Value) {
    let Some(input) = done_payload.get("input").and_then(Value::as_str) else { return };
    let Some(mode) = done_payload.get("mode").and_then(Value::as_str) else { return };
    let Some(key) = scene_cache_key(Path::new(input), mode) else { return };
    write_scene_cache(&scene_cache_path(app_data_dir, &key), done_payload);
}

/// The scene detection request Scene Splitter sends its server. Character
/// Search sends this same request (or the same values as command-line
/// arguments), so a saved scene list, which is keyed by file content and mode
/// only, means the same thing whichever page made it. Changing a value here
/// changes the scenes detection finds: bump CLIP_SCENES_CACHE_VERSION with it,
/// or lists saved with the old values would still be reused.
pub(crate) fn scene_detection_request(input_file: &str, mode: &str) -> Value {
    serde_json::json!({
        "command": "extract",
        "input_file": input_file,
        "mode": mode,
        "threshold": 0.5,
        "cpu_threshold": 27.0,
        "min_clip_seconds": 0.35,
        "batch_frames": 100,
        "overlap": 50
    })
}

/// `scene_detection_request` as `clip_cli.py extract` arguments, for a
/// one-off detection process.
pub(crate) fn scene_detection_cli_args(input_file: &str, mode: &str) -> Vec<String> {
    let request = scene_detection_request(input_file, mode);
    let value = |key: &str| request.get(key).map(Value::to_string).unwrap_or_default();
    vec![
        "extract".to_string(),
        input_file.to_string(),
        "--mode".to_string(),
        mode.to_string(),
        "--threshold".to_string(),
        value("threshold"),
        "--cpu-threshold".to_string(),
        value("cpu_threshold"),
        "--min-clip-seconds".to_string(),
        value("min_clip_seconds"),
        "--batch-frames".to_string(),
        value("batch_frames"),
        "--overlap".to_string(),
        value("overlap"),
    ]
}

#[tauri::command]
pub(crate) async fn clip_extract(
    window: tauri::Window,
    input_path: String,
    mode: String,
    force: Option<bool>,
) -> Result<String, String> {
    if mode != "cpu" && mode != "gpu" {
        return Err("Clip extraction mode must be cpu or gpu".to_string());
    }
    let force = force.unwrap_or(false);
    log_info(
        "clip.extract.start",
        "Starting clip extraction",
        json!({ "input": &input_path, "mode": &mode, "force": force }),
    );

    let input_path_buf = PathBuf::from(&input_path);
    if !input_path_buf.is_file() {
        return Err(format!("Clip source does not exist or is not a file: {input_path}"));
    }
    let source_path = input_path_buf.to_string_lossy().to_string();
    log_info(
        "clip.extract.source.ready",
        "Clip extraction source is ready",
        json!({ "input": &source_path }),
    );

    // Cache short-circuit: scene detection is fully deterministic for the
    // same (file content, mode) tuple, so reuse the prior JSON instead of
    // re-running the AI pass. The frontend's one-shot branch parses the
    // returned payload directly, so the cache hit looks identical to a
    // fast one-shot extraction from the UI side. `force` is set by the
    // "Extract again" button so a user can deliberately bust the cache
    // when they suspect detection drift or want a fresh run.
    if !force {
        if let Ok(app_data_dir) = window.app_handle().path().app_data_dir() {
            if let Some(key) = scene_cache_key(&input_path_buf, &mode) {
                let cache_path = scene_cache_path(&app_data_dir, &key);
                if let Some(mut payload) = read_scene_cache(&cache_path) {
                    let scene_count = payload
                        .get("sceneCount")
                        .and_then(Value::as_u64)
                        .unwrap_or(0);
                    // Cache may have been written by an earlier extraction
                    // of the same content at a different path (rename, copy
                    // to another folder, etc.). Rewrite the user-visible
                    // paths to whatever they selected this time - the
                    // top-level "input" used by progress messages AND each
                    // scene's "source" which the frontend feeds back into
                    // the preview backend as the clip's path. Leaving the
                    // original source there would make the preview backend
                    // try to open the prior path, which may no longer
                    // exist after a rename, producing 0/N cached.
                    if let Some(map) = payload.as_object_mut() {
                        map.insert("input".to_string(), Value::String(source_path.clone()));
                        if let Some(scenes) = map.get_mut("scenes").and_then(Value::as_array_mut) {
                            for scene in scenes {
                                if let Some(scene_obj) = scene.as_object_mut() {
                                    scene_obj.insert(
                                        "source".to_string(),
                                        Value::String(source_path.clone()),
                                    );
                                }
                            }
                        }
                    }
                    log_info(
                        "clip.extract.cache.hit",
                        "Reusing cached scene extraction",
                        json!({ "input": &source_path, "mode": &mode, "scenes": scene_count }),
                    );
                    let _ = window.emit(
                        "clip-progress",
                        json!({
                            "type": "progress",
                            "stage": "complete",
                            "percent": 100,
                            "message": format!("Loaded {} scenes from cache", scene_count),
                        }),
                    );
                    return Ok(payload.to_string());
                }
            }
        }
    }

    // Try to use persistent server first
    let server_mutex: &AsyncMutex<Option<AsyncChild>> = CLIP_SERVER.get_or_init(|| AsyncMutex::new(None));
    let mut guard = server_mutex.lock().await;

    if let Some(child) = guard.as_mut() {
        if let Some(stdin) = child.stdin.as_mut() {
            let command = scene_detection_request(&source_path, &mode);

            let mut payload = serde_json::to_string(&command).map_err(|e| e.to_string())?;
            payload.push('\n');

            if stdin.write_all(payload.as_bytes()).await.is_ok() && stdin.flush().await.is_ok() {
                // Now we need to wait for the "done" or "error" event from this server.
                // Since the server emits events via `clip-server-event`, the frontend
                // should already be listening. However, the `invoke` expects a return value.
                // The existing `run_streaming_clip_cli` waits for the process to finish.
                // Here, the process keeps running.

                // We'll return a special status indicating it's handled by the server.
                // Or better, we can wait for the response here if we can correlate them.
                // But the current protocol doesn't have request IDs.

                // For now, let's keep it simple: return "SERVER_TASK_STARTED".
                // The frontend will handle the "done" event.
                log_info(
                    "clip.extract.server.start",
                    "Clip extraction dispatched to persistent server",
                    json!({ "input": &source_path, "mode": &mode }),
                );
                return Ok(serde_json::json!({"type": "server_task_started"}).to_string());
            }
        }
        // If stdin failed, server might be dead
        log_warn(
            "clip.extract.server.unavailable",
            "Clip server stdin was unavailable; falling back to one-shot extraction",
            Value::Null,
        );
        *guard = None;
    }

    // Fallback to one-shot
    let log_input_path = source_path.clone();
    let log_mode = mode.clone();
    let result = tauri::async_runtime::spawn_blocking(move || {
        run_streaming_clip_cli(
            window,
            vec![
                "extract".to_string(),
                source_path,
                "--mode".to_string(),
                mode,
            ],
        )
    })
    .await
    .map_err(|error| error.to_string())?;
    match &result {
        Ok(payload) => log_info(
            "clip.extract.complete",
            "Clip extraction completed",
            json!({ "input": log_input_path, "mode": log_mode, "result": payload }),
        ),
        Err(error) => log_error(
            "clip.extract.error",
            "Clip extraction failed",
            json!({ "input": log_input_path, "mode": log_mode, "error": error }),
        ),
    }
    result
}

#[tauri::command]
pub(crate) async fn clip_compat_convert(
    window: tauri::Window,
    input_path: String,
) -> Result<String, String> {
    log_info(
        "clip.compat.start",
        "Starting compatibility conversion",
        json!({ "input": &input_path }),
    );
    let app_data_dir = window
        .app_handle()
        .path()
        .app_data_dir()
        .map_err(|error| format!("Could not get app data directory: {error}"))?;

    let log_input = input_path.clone();
    let result = tauri::async_runtime::spawn_blocking(move || {
        run_clip_compat_convert(window, app_data_dir, input_path)
    })
    .await
    .map_err(|error| error.to_string())?;
    match &result {
        Ok(payload) => log_info(
            "clip.compat.complete",
            "Compatibility conversion completed",
            json!({ "input": log_input, "result": payload }),
        ),
        Err(error) => log_error(
            "clip.compat.error",
            "Compatibility conversion failed",
            json!({ "input": log_input, "error": error }),
        ),
    }
    result
}

fn run_clip_compat_convert(
    window: tauri::Window,
    app_data_dir: PathBuf,
    input_path: String,
) -> Result<String, String> {
    let input = canonical_input_path(&input_path)?;
    let metadata = input
        .metadata()
        .map_err(|error| format!("Could not read source metadata: {error}"))?;
    let size_key = format!("{}", metadata.len());
    let mtime_key = metadata
        .modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| format!("{}", d.as_millis()))
        .unwrap_or_default();
    let path_key = input.to_string_lossy().to_string();
    let cache_key = short_stable_id(&[
        &path_key,
        &size_key,
        &mtime_key,
        "compat-h264-mp4-v1",
    ]);

    let source_name = sanitize_path_segment(
        input
            .file_stem()
            .and_then(|value| value.to_str())
            .unwrap_or("source"),
        "source",
        48,
    )
    .replace(' ', "_");

    let cache_dir = app_data_dir.join("clip_compat_cache");
    fs::create_dir_all(&cache_dir)
        .map_err(|error| format!("Could not create compat cache folder: {error}"))?;

    let output = cache_dir.join(format!("{source_name}-{cache_key}.mp4"));
    if output
        .metadata()
        .map(|m| m.len() > 1024)
        .unwrap_or(false)
    {
        log_info(
            "clip.compat.cache_hit",
            "Reusing cached compatible copy",
            json!({ "input": &path_key, "output": output.to_string_lossy() }),
        );
        let _ = window.emit(
            "clip-progress",
            json!({
                "type": "progress",
                "stage": "complete",
                "percent": 100,
                "message": "Using cached compatible copy",
            }),
        );
        return Ok(json!({
            "type": "done",
            "output": output.to_string_lossy().to_string(),
            "cached": true,
        })
        .to_string());
    }

    let root = app_root()?;
    let ffmpeg = find_tool(&root, "ffmpeg");
    let ffprobe = find_tool(&root, "ffprobe");
    ensure_tool(&ffmpeg)?;
    ensure_tool(&ffprobe)?;

    let duration_seconds = probe_duration_seconds(&ffprobe, &input).unwrap_or(0.0);

    let temp_output = output.with_extension("converting.mp4");
    let _ = fs::remove_file(&temp_output);

    let _ = window.emit(
        "clip-progress",
        json!({
            "type": "progress",
            "stage": "starting",
            "percent": 0,
            "message": "Converting to compatible format...",
        }),
    );

    let mut child = cmd(&ffmpeg)
        .arg("-hide_banner")
        .arg("-loglevel").arg("error")
        .arg("-y")
        .arg("-i").arg(&input)
        .arg("-map").arg("0:v:0")
        .arg("-map").arg("0:a:0?")
        .arg("-c:v").arg("libx264")
        .arg("-preset").arg("veryfast")
        .arg("-crf").arg("20")
        .arg("-pix_fmt").arg("yuv420p")
        .arg("-c:a").arg("aac")
        .arg("-b:a").arg("192k")
        .arg("-movflags").arg("+faststart")
        .arg("-progress").arg("pipe:1")
        .arg("-nostats")
        .arg(&temp_output)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("Could not start ffmpeg: {error}"))?;

    let stdout = child.stdout.take();
    let progress_handle = stdout.map(|stdout| {
        let window_clone = window.clone();
        let total = duration_seconds;
        thread::spawn(move || {
            let reader = BufReader::new(stdout);
            for line in reader.lines().map_while(Result::ok) {
                if let Some(rest) = line.strip_prefix("out_time_ms=") {
                    if let Ok(us) = rest.trim().parse::<u64>() {
                        let secs = us as f64 / 1_000_000.0;
                        let percent = if total > 0.0 {
                            (secs / total * 100.0).clamp(0.0, 99.0)
                        } else {
                            0.0
                        };
                        let message = if total > 0.0 {
                            format!("Converting... {percent:.0}%")
                        } else {
                            "Converting to compatible format...".to_string()
                        };
                        let _ = window_clone.emit(
                            "clip-progress",
                            json!({
                                "type": "progress",
                                "stage": "decode",
                                "percent": percent,
                                "message": message,
                            }),
                        );
                    }
                }
            }
        })
    });

    let stderr = child.stderr.take();
    let stderr_handle = stderr.map(|mut stderr| {
        thread::spawn(move || {
            use std::io::Read;
            let mut buf = String::new();
            let _ = stderr.read_to_string(&mut buf);
            buf
        })
    });

    let status = child
        .wait()
        .map_err(|error| format!("ffmpeg wait failed: {error}"))?;
    let _ = progress_handle.map(|h| h.join());
    let stderr_text = stderr_handle
        .and_then(|h| h.join().ok())
        .unwrap_or_default();

    if !status.success() {
        let _ = fs::remove_file(&temp_output);
        let trimmed = stderr_text.trim();
        let message = if trimmed.is_empty() {
            "Could not convert this file. The source may be corrupted or use a codec ffmpeg can't decode.".to_string()
        } else {
            format!(
                "Could not convert this file to a compatible format.\n\n{}",
                trimmed
            )
        };
        return Err(message);
    }

    fs::rename(&temp_output, &output)
        .map_err(|error| format!("Could not finalize converted file: {error}"))?;

    let _ = window.emit(
        "clip-progress",
        json!({
            "type": "progress",
            "stage": "complete",
            "percent": 100,
            "message": "Conversion complete",
        }),
    );

    Ok(json!({
        "type": "done",
        "output": output.to_string_lossy().to_string(),
        "cached": false,
    })
    .to_string())
}

fn probe_duration_seconds(ffprobe: &Path, input: &Path) -> Option<f64> {
    let output = cmd(ffprobe)
        .arg("-v").arg("error")
        .arg("-show_entries").arg("format=duration")
        .arg("-of").arg("default=nokey=1:noprint_wrappers=1")
        .arg(input)
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&output.stdout);
    text.trim().parse::<f64>().ok()
}

fn run_streaming_clip_cli(window: tauri::Window, args: Vec<String>) -> Result<String, String> {
    let root = app_root()?;
    log_info(
        "clip.bridge.start",
        "Starting one-shot clip bridge",
        json!({ "args": &args }),
    );
    let mut command = cmd(python_exe_checked(&root)?);
    command
        .arg("-I")
        .arg(clip_cli_path(&root))
        .args(&args)
        .current_dir(&root)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    apply_python_env(&mut command);
    let mut child = command.spawn().map_err(|error| {
        log_error(
            "clip.bridge.spawn.error",
            "Could not start one-shot clip bridge",
            json!({ "args": &args, "error": error.to_string() }),
        );
        format!("Could not start Python clip bridge: {error}")
    })?;
    store_child_pid(&CLIP_CHILD_PID, child.id());

    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| "Could not read clip extraction output".to_string())?;
    let stderr = child
        .stderr
        .take()
        .ok_or_else(|| "Could not read clip extraction error stream".to_string())?;

    let stderr_handle = thread::spawn(move || -> String {
        const MAX_TAIL: usize = 16 * 1024;
        let mut tail = String::new();
        for line in BufReader::new(stderr).lines() {
            let Ok(line) = line else { break };
            tail.push_str(&line);
            tail.push('\n');
            if tail.len() > MAX_TAIL {
                let cut = tail.len() - MAX_TAIL;
                tail.drain(..cut);
            }
        }
        tail
    });

    let mut final_payload: Option<String> = None;
    for line in BufReader::new(stdout).lines() {
        let line = line.map_err(|error| error.to_string())?;
        if line.trim().is_empty() {
            continue;
        }
        if let Ok(value) = serde_json::from_str::<Value>(&line) {
            match value.get("type").and_then(Value::as_str) {
                Some("progress") => {
                    let _ = window.emit("clip-progress", value);
                }
                Some("done") => {
                    if let Ok(app_data_dir) = window.app_handle().path().app_data_dir() {
                        try_persist_scene_cache(&app_data_dir, &value);
                    }
                    final_payload = Some(line);
                }
                Some("error") => {
                    final_payload = Some(line);
                }
                _ => {}
            }
        }
    }

    let wait_result = child.wait();
    clear_child_pid(&CLIP_CHILD_PID);
    let status = wait_result.map_err(|error| error.to_string())?;
    let stderr_tail = stderr_handle.join().unwrap_or_default();

    if status.success() {
        let result = final_payload.ok_or_else(|| {
            let tail = stderr_tail.trim();
            if tail.is_empty() {
                "Clip extraction finished without a result".to_string()
            } else {
                format!("Clip extraction finished without a result. {tail}")
            }
        });
        match &result {
            Ok(payload) => log_info(
                "clip.bridge.complete",
                "One-shot clip bridge completed",
                json!({ "args": &args, "result": payload }),
            ),
            Err(error) => log_error(
                "clip.bridge.error",
                "One-shot clip bridge finished without a result",
                json!({ "args": &args, "error": error, "stderr": truncate_log_text(stderr_tail.trim()) }),
            ),
        }
        result
    } else {
        let error = final_payload.unwrap_or_else(|| {
            let tail = stderr_tail.trim();
            if tail.is_empty() {
                format!(
                    "Python clip process exited with code {}",
                    status.code().unwrap_or(-1)
                )
            } else {
                tail.to_string()
            }
        });
        log_error(
            "clip.bridge.error",
            "One-shot clip bridge process failed",
            json!({
                "args": &args,
                "code": status.code(),
                "error": &error,
                "stderr": truncate_log_text(stderr_tail.trim()),
            }),
        );
        Err(error)
    }
}

pub(crate) async fn stop_clip_processes_for_dependency_setup(window: &tauri::Window) {
    // Same as a user cancel: an export mid-way between two ffmpeg runs must not
    // start another one against a runtime that is being reinstalled underneath it.
    CLIP_CANCEL_REQUESTED.store(true, std::sync::atomic::Ordering::SeqCst);
    kill_child_pid(&CLIP_CHILD_PID);
    kill_child_pid(&PREVIEW_MERGE_CHILD_PID);
    // A dependency-setup run reinstalls the Python/ffmpeg runtime an in-flight
    // proxy build is using - stop that build too, not just the clip child.
    kill_child_pid(&PROXY_CHILD_PID);

    let Some(mutex) = CLIP_SERVER.get() else {
        return;
    };
    let mut guard = mutex.lock().await;
    let Some(mut child) = guard.take() else {
        return;
    };

    log_info(
        "clip.server.kill",
        "Stopping clip server before dependency setup",
        Value::Null,
    );
    let _ = window.emit(
        "clip-server-event",
        serde_json::json!({ "type": "stopped", "reason": "dependency-setup" }),
    );

    if let Err(error) = child.start_kill() {
        log_warn(
            "clip.server.kill.warning",
            "Could not request clip server stop before dependency setup",
            json!({ "error": error.to_string() }),
        );
        return;
    }

    match tokio::time::timeout(std::time::Duration::from_secs(5), child.wait()).await {
        Ok(Ok(status)) => log_info(
            "clip.server.kill.complete",
            "Clip server stopped before dependency setup",
            json!({ "status": status.code() }),
        ),
        Ok(Err(error)) => log_warn(
            "clip.server.kill.warning",
            "Could not wait for clip server stop before dependency setup",
            json!({ "error": error.to_string() }),
        ),
        Err(_) => log_warn(
            "clip.server.kill.timeout",
            "Timed out waiting for clip server to stop before dependency setup",
            Value::Null,
        ),
    }
}

#[tauri::command]
pub(crate) async fn cancel_clip(window: tauri::Window) {
    log_warn("clip.cancel", "Cancelling active clip process", Value::Null);
    // Raised BEFORE the kill so an export that is between two of its ffmpeg
    // runs right now still sees it and stops instead of starting the next one.
    CLIP_CANCEL_REQUESTED.store(true, std::sync::atomic::Ordering::SeqCst);
    kill_child_pid(&CLIP_CHILD_PID);
    kill_child_pid(&PREVIEW_MERGE_CHILD_PID);
    crate::interpolate_cmds::cancel_interpolate_now();
    // A featherweight source-proxy build can be running independently of the
    // clip child; stop it on cancel too so it isn't left burning GPU/CPU after
    // the user cancelled.
    kill_child_pid(&PROXY_CHILD_PID);

    // The persistent clip server runs nelux/torchcodec native code that can
    // hang in C++ on unsupported codecs without ever raising. The one-shot
    // PID kill above doesn't touch this child : we must stop it explicitly
    // so the next extraction starts on a fresh process instead of writing
    // to a stuck stdin.
    if let Some(mutex) = CLIP_SERVER.get() {
        let mut guard = mutex.lock().await;
        if let Some(mut child) = guard.take() {
            log_info("clip.server.kill", "Stopping clip server on cancel", Value::Null);
            let _ = window.emit(
                "clip-server-event",
                json!({ "type": "stopped", "reason": "cancel" }),
            );
            if let Err(error) = child.start_kill() {
                log_warn(
                    "clip.server.kill.warning",
                    "Could not request clip server stop on cancel",
                    json!({ "error": error.to_string() }),
                );
            } else {
                let _ = tokio::time::timeout(
                    std::time::Duration::from_secs(3),
                    child.wait(),
                )
                .await;
            }
        }
    }
}

/// Stops a clip export and nothing else: the export's ffmpeg run, the next
/// run it would start, and its smoothing batch while that is running. Unlike
/// cancel_clip it leaves Scene Splitter's previews, proxy build and clip
/// server, the Interpolate page and tool installs alone, so a page that only
/// exports (Character Search) can cancel without stopping work elsewhere.
pub(crate) fn cancel_clip_export_now() {
    log_warn("clip.export.cancel", "Cancelling active clip export", Value::Null);
    CLIP_CANCEL_REQUESTED.store(true, std::sync::atomic::Ordering::SeqCst);
    kill_child_pid(&CLIP_CHILD_PID);
    crate::interpolate_cmds::cancel_export_smoothing_now();
}

#[tauri::command]
pub(crate) async fn cancel_clip_export() {
    cancel_clip_export_now();
}

#[tauri::command]
pub(crate) async fn clip_preview_merge(
    window: tauri::Window,
    clips: Vec<ExportClip>,
) -> Result<String, String> {
    if clips.len() < 2 {
        return Err("Merge requires at least 2 clips".to_string());
    }
    log_info(
        "clip.preview_merge.start",
        "Starting real-time preview merge",
        json!({ "clipCount": clips.len() }),
    );
    let log_clip_count = clips.len();
    let result = tauri::async_runtime::spawn_blocking(move || {
        run_clip_preview_merge(window, clips)
    })
    .await
    .map_err(|error| error.to_string())?;
    match &result {
        Ok(payload) => log_info(
            "clip.preview_merge.complete",
            "Real-time preview merge completed",
            json!({ "clipCount": log_clip_count, "result": payload }),
        ),
        Err(error) => log_error(
            "clip.preview_merge.error",
            "Real-time preview merge failed",
            json!({ "clipCount": log_clip_count, "error": error }),
        ),
    }
    result
}

fn run_clip_preview_merge(
    window: tauri::Window,
    clips: Vec<ExportClip>,
) -> Result<String, String> {
    let root = app_root()?;
    let ffmpeg = find_tool(&root, "ffmpeg");
    let ffprobe = find_tool(&root, "ffprobe");
    ensure_tool(&ffmpeg)?;
    ensure_tool(&ffprobe)?;

    let app_data_dir = window
        .app_handle()
        .path()
        .app_data_dir()
        .map_err(|error| format!("Could not get app data directory: {error}"))?;

    // Create unique key based on the clips to be merged
    let mut hash_input = String::new();
    for clip in &clips {
        hash_input.push_str(&clip.source);
        hash_input.push_str(&format!(":{:.3}:{:.3}", clip.start, clip.end));
    }
    // v2: previews cached before the sound was pinned to each clip's picture
    // have a short silence at every join, so they are not reused. v3: previews
    // cached before each clip stopped on its counted last frame often show the
    // next scene's first frame at every join.
    let range_key = short_stable_id(&[&hash_input, "preview-merge-v3"]);
    
    // Save under scene_clips so it uses same permissions/location as other preview clips
    let cache_dir = app_data_dir.join("scene_clips").join("merged");
    fs::create_dir_all(&cache_dir)
        .map_err(|error| format!("Could not create preview merge cache folder: {error}"))?;

    let output = cache_dir.join(format!("{range_key}.mp4"));
    let temp_output = output.with_extension("tmp.mp4");

    // Check if target output already exists and has non-trivial size
    if output.metadata().map(|m| m.len() > 1024).unwrap_or(false) {
        let mut total_duration = 0.0_f64;
        for clip in &clips {
            let (_, duration) = padded_clip_range(clip);
            total_duration += duration;
        }
        return serialize_clip_preview_done("merged-preview".to_string(), output, total_duration, true);
    }

    // Deduplicate inputs (exact same code as run_clip_export_merged)
    let mut input_paths: Vec<PathBuf> = Vec::new();
    let mut input_index_for_clip: Vec<usize> = Vec::with_capacity(clips.len());
    for clip in clips.iter() {
        let canonical = canonical_input_path(&clip.source)?;
        let idx = match input_paths.iter().position(|p| p == &canonical) {
            Some(i) => i,
            None => {
                input_paths.push(canonical);
                input_paths.len() - 1
            }
        };
        input_index_for_clip.push(idx);
    }

    // Probe which inputs actually have audio streams
    let mut input_has_audio: Vec<bool> = Vec::with_capacity(input_paths.len());
    for path in &input_paths {
        let has_audio = probe_has_audio_stream(&ffprobe, path).unwrap_or(false);
        input_has_audio.push(has_audio);
    }
    let mut args: Vec<String> = vec![
        "-y".to_string(),
        "-hide_banner".to_string(),
        "-nostdin".to_string(),
        "-loglevel".to_string(),
        "error".to_string(),
    ];
    // Same per-clip dual-seek inputs as the merged export, so this background
    // render no longer decodes the source from the start either.
    let clip_frames = probe_merge_clip_frames(&ffprobe, &clips, &input_paths, &input_index_for_clip);
    let MergeGraph {
        input_args,
        mut filter_parts,
        concat_inputs,
        total_duration,
        any_has_audio,
    } = build_merge_graph(&clips, &input_paths, &input_index_for_clip, &input_has_audio, &clip_frames);
    args.extend(input_args);
    let n = clips.len();
    if any_has_audio {
        filter_parts.push(format!(
            "{concat_inputs}concat=n={n}:v=1:a=1[mergedv][mergeda]"
        ));
    } else {
        filter_parts.push(format!(
            "{concat_inputs}concat=n={n}:v=1:a=0[mergedv]"
        ));
    }
    // Scale output to 720p maximum
    filter_parts.push("[mergedv]scale=-2:'min(720,ih)'[outv]".to_string());

    args.push("-filter_complex".to_string());
    args.push(filter_parts.join(";"));
    args.push("-map".to_string());
    args.push("[outv]".to_string());
    if any_has_audio {
        args.push("-map".to_string());
        args.push("[mergeda]".to_string());
    }

    // Check NVENC availability
    let use_nvenc = *H264_NVENC_AVAILABLE
        .get_or_init(|| ffmpeg_listing(&ffmpeg, "-encoders").contains("h264_nvenc"));

    let primary_result = run_preview_merge_encode(
        &ffmpeg,
        &args,
        preview_merge_encode_args(use_nvenc),
        any_has_audio,
        &temp_output,
    );
    if let Err(primary_error) = primary_result {
        if use_nvenc && primary_error != PREVIEW_MERGE_CANCELLED {
            log_warn(
                "clip.preview_merge.fallback",
                "Preview merge NVENC failed; retrying with libx264 software encoder",
                json!({ "error": &primary_error }),
            );
            run_preview_merge_encode(
                &ffmpeg,
                &args,
                preview_merge_encode_args(false),
                any_has_audio,
                &temp_output,
            )?;
        } else {
            return Err(primary_error);
        }
    }

    if !temp_output.metadata().map(|m| m.len() > 1024).unwrap_or(false) {
        let _ = fs::remove_file(&temp_output);
        return Err("FFmpeg did not create a valid merged preview file.".to_string());
    }

    if output.exists() {
        let _ = fs::remove_file(&output);
    }
    fs::rename(&temp_output, &output)
        .map_err(|error| format!("Could not finalize merged preview: {error}"))?;

    serialize_clip_preview_done("merged-preview".to_string(), output, total_duration, false)
}

const PREVIEW_MERGE_CANCELLED: &str = "Preview merge cancelled.";

fn preview_merge_encode_args(use_nvenc: bool) -> Vec<String> {
    if use_nvenc {
        vec![
            "-c:v".to_string(),
            "h264_nvenc".to_string(),
            "-preset".to_string(),
            "p1".to_string(),
            "-cq".to_string(),
            "26".to_string(),
            "-pix_fmt".to_string(),
            "yuv420p".to_string(),
        ]
    } else {
        vec![
            "-c:v".to_string(),
            "libx264".to_string(),
            "-preset".to_string(),
            "ultrafast".to_string(),
            "-crf".to_string(),
            "26".to_string(),
            "-pix_fmt".to_string(),
            "yuv420p".to_string(),
        ]
    }
}

fn run_preview_merge_encode(
    ffmpeg: &Path,
    base_args: &[String],
    encode_args: Vec<String>,
    any_has_audio: bool,
    temp_output: &Path,
) -> Result<(), String> {
    let mut final_args = base_args.to_vec();
    final_args.extend(encode_args);
    if any_has_audio {
        final_args.extend([
            "-c:a".to_string(),
            "aac".to_string(),
            "-b:a".to_string(),
            "128k".to_string(),
            "-ac".to_string(),
            "2".to_string(),
        ]);
    }
    final_args.extend([
        "-avoid_negative_ts".to_string(),
        "make_zero".to_string(),
        "-movflags".to_string(),
        "+faststart".to_string(),
        temp_output.to_string_lossy().to_string(),
    ]);

    let _ = fs::remove_file(temp_output);
    let child = cmd(ffmpeg)
        .args(final_args)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("Could not start ffmpeg for preview merge: {error}"))?;
    store_child_pid(&PREVIEW_MERGE_CHILD_PID, child.id());
    let wait_result = child.wait_with_output();
    clear_child_pid(&PREVIEW_MERGE_CHILD_PID);
    let result =
        wait_result.map_err(|error| format!("Could not run ffmpeg for preview merge: {error}"))?;

    if !result.status.success() {
        let stderr = String::from_utf8_lossy(&result.stderr).trim().to_string();
        let _ = fs::remove_file(temp_output);
        if result.status.code().is_none() || result.status.code() == Some(1) && stderr.is_empty() {
            return Err(PREVIEW_MERGE_CANCELLED.to_string());
        }
        return Err(if stderr.is_empty() {
            format!("FFmpeg exited with code {}", result.status.code().unwrap_or(-1))
        } else {
            stderr
        });
    }
    Ok(())
}

#[cfg(all(test, windows))]
mod export_cancel_tests {
    use super::*;
    use crate::INTERPOLATE_CHILD_PID;
    use std::process::{Child, Command};
    use std::sync::Mutex;
    use std::time::{Duration, Instant};

    // A harmless process that keeps running for half a minute unless killed.
    fn long_child() -> Child {
        Command::new("ping")
            .args(["-n", "30", "127.0.0.1"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("start ping")
    }

    fn ended_within(child: &mut Child, limit: Duration) -> bool {
        let start = Instant::now();
        while start.elapsed() < limit {
            if child.try_wait().unwrap().is_some() {
                return true;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        false
    }

    fn stop(slot: &OnceLock<Mutex<Option<u32>>>, mut child: Child) {
        clear_child_pid(slot);
        let _ = child.kill();
        let _ = child.wait();
    }

    // Only spawned children go into the slots: the kill helper runs taskkill
    // on whatever number is stored there. The slots are shared by the whole
    // test run, so the slot lock keeps other cancelling tests out meanwhile.
    #[test]
    fn export_cancel_stops_only_the_export() {
        let _slots = crate::PROCESS_SLOT_TEST_LOCK.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut export = long_child();
        let preview = long_child();
        let proxy = long_child();
        let interpolate = long_child();
        store_child_pid(&CLIP_CHILD_PID, export.id());
        store_child_pid(&PREVIEW_MERGE_CHILD_PID, preview.id());
        store_child_pid(&PROXY_CHILD_PID, proxy.id());
        store_child_pid(&INTERPOLATE_CHILD_PID, interpolate.id());

        cancel_clip_export_now();

        assert!(ended_within(&mut export, Duration::from_secs(10)), "the export's ffmpeg is stopped");
        assert!(CLIP_CANCEL_REQUESTED.load(std::sync::atomic::Ordering::SeqCst));
        let mut others = [preview, proxy, interpolate];
        for (name, child) in ["preview", "proxy", "interpolate"].iter().zip(others.iter_mut()) {
            assert!(child.try_wait().unwrap().is_none(), "the {name} process keeps running");
        }
        let [preview, proxy, mut interpolate] = others;
        stop(&PREVIEW_MERGE_CHILD_PID, preview);
        stop(&PROXY_CHILD_PID, proxy);
        clear_child_pid(&CLIP_CHILD_PID);

        // While the export's own smoothing batch runs, the cancel stops it too.
        {
            let _smoothing = crate::interpolate_cmds::ExportSmoothingRun::start();
            cancel_clip_export_now();
            assert!(ended_within(&mut interpolate, Duration::from_secs(10)), "the smoothing batch is stopped");
        }
        assert!(!crate::interpolate_cmds::export_smoothing_running());
        clear_child_pid(&INTERPOLATE_CHILD_PID);
        CLIP_CANCEL_REQUESTED.store(false, std::sync::atomic::Ordering::SeqCst);
    }
}

