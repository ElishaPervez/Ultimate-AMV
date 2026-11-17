import type { ClipExportFormat } from "../../types/clip";
import type { VideoControlSpec, VideoGpuStatus } from "../../types/conversion";

/* The clip export formats and their quality / bitrate rules. Shared by Scene
 * Splitter and Character Search, which export through the same backend
 * commands (clip_export, clip_export_merged). Moved here unchanged from
 * ClipExtractorPanel.tsx, which still re-exports them. */

export type ClipExportOption = {
  value: ClipExportFormat;
  label: string;
  disabled: boolean;
  // Shown as a warning under the dropdown when the option is selected
  // (typically the "why is this disabled" message).
  reason?: string;
  // Always-on dropdown description line for the option.
  description?: string;
};

// Containers whose contents are already legal in an mp4, so smart cut can copy
// them straight back into one. Mirrors is_mp4_family() in clips.rs.
const MP4_FAMILY_EXTENSIONS = ["mp4", "m4v", "mov"];

function isMp4FamilySource(sourcePath: string): boolean {
  const ext = sourcePath.split(/[\\/]/).pop()?.split(".").pop()?.toLowerCase() ?? "";
  return MP4_FAMILY_EXTENSIONS.includes(ext);
}

// Mirrors preset_extension_for() in src-tauri/src/clips.rs. Used for UI labels
// so the displayed filename matches the file the backend writes. Smart cut is
// the one preset that varies by source: it keeps an mp4 source in mp4 and falls
// back to mkv for everything else. The rule reads the source's NAME, never its
// contents, precisely so the label can be worked out here without a probe.
export function clipPresetExtension(
  format: ClipExportFormat,
  sourcePaths: string[] = [],
): string {
  switch (format) {
    case "prores-lt":
    case "prores-hq":
    case "gpu-intra":
      return "mov";
    case "h264-cpu":
    case "h264-10bit-cpu":
    case "hevc-cpu":
    case "h264-nvenc":
    case "h264-10bit-nvenc":
    case "av1-nvenc":
      return "mp4";
    case "smart-cut":
      return sourcePaths.length > 0 && sourcePaths.every(isMp4FamilySource) ? "mp4" : "mkv";
    case "lossless-cut":
      return "mkv";
    default:
      return "mov";
  }
}

export function clipQualitySpec(format: ClipExportFormat): VideoControlSpec | null {
  switch (format) {
    case "gpu-intra":
      return {
        label: "Constant quality",
        valueLabel: "QP",
        help: "Lower values keep more detail and create larger files.",
        min: 10,
        max: 28,
        step: 1,
        defaultValue: 16,
        suffix: "",
      };
    case "h264-nvenc":
      return {
        label: "Constant quality",
        valueLabel: "CQ",
        help: "Lower values keep more detail and create larger files.",
        min: 14,
        max: 28,
        step: 1,
        defaultValue: 18,
        suffix: "",
      };
    case "h264-10bit-nvenc":
      return {
        label: "10-bit quality",
        valueLabel: "QP",
        help: "0 keeps maximum detail with no bitrate cap. Higher values create smaller files.",
        min: 0,
        max: 28,
        step: 1,
        defaultValue: 18,
        suffix: "",
      };
    case "av1-nvenc":
      return {
        label: "Constant quality",
        valueLabel: "CQ",
        help: "Lower values keep more detail and create larger files.",
        min: 18,
        max: 34,
        step: 1,
        defaultValue: 24,
        suffix: "",
      };
    case "h264-cpu":
      return {
        label: "Constant rate factor",
        valueLabel: "CRF",
        help: "Lower values keep more detail and create larger files.",
        min: 14,
        max: 28,
        step: 1,
        defaultValue: 18,
        suffix: "",
      };
    case "h264-10bit-cpu":
      return {
        label: "10-bit quality",
        valueLabel: "CRF",
        help: "0 keeps maximum detail with no bitrate cap. Higher values create smaller files.",
        min: 0,
        max: 28,
        step: 1,
        defaultValue: 18,
        suffix: "",
      };
    case "hevc-cpu":
      return {
        label: "Constant rate factor",
        valueLabel: "CRF",
        help: "Lower values keep more detail and create larger files.",
        min: 14,
        max: 28,
        step: 1,
        defaultValue: 18,
        suffix: "",
      };
    case "prores-lt":
    case "prores-hq":
    case "lossless-cut":
    case "smart-cut":
    default:
      return null;
  }
}

export function formatSupportsRateControl(format: ClipExportFormat): boolean {
  switch (format) {
    case "prores-lt":
    case "prores-hq":
    case "lossless-cut":
    case "smart-cut":
      return false;
    default:
      return true;
  }
}

export function clipBitrateDefault(format: ClipExportFormat): number {
  switch (format) {
    case "gpu-intra":
      return 60;
    case "hevc-cpu":
      return 12;
    case "av1-nvenc":
      return 8;
    default:
      return 20;
  }
}

export function clipExportOptions(mode: "cpu" | "gpu", gpuStatus: VideoGpuStatus | null): ClipExportOption[] {
  const cpuModeReason = "GPU export presets are hidden in CPU clip mode. Switch clip extraction to GPU mode to use NVENC presets.";
  const gpuIntraReady = Boolean(gpuStatus?.hasHevcNvenc);
  const statusMessage = gpuStatus?.message ?? "Checking GPU export support...";
  const h264NvencReady = Boolean(gpuStatus?.hasH264Nvenc);
  const av1NvencReady = Boolean(gpuStatus?.hasAv1Nvenc);
  const gpuMode = mode === "gpu";

  return [
    {
      value: "lossless-cut",
      label: "Lossless cut (no re-encode)",
      disabled: false,
      description: "Bit-exact stream copy of the original, fastest. Snaps to the nearest keyframe (not frame-accurate). Saved as MKV.",
    },
    {
      value: "smart-cut",
      label: "Smart cut (frame-accurate, no quality loss)",
      disabled: false,
      description: "Re-encodes only the first and last few frames so the clip starts and ends on the exact frames, and copies the rest untouched like Lossless cut. H.264/HEVC sources only. Keeps the source's format: MP4 in, MP4 out; everything else saves as MKV.",
    },
    {
      value: "prores-lt",
      label: "ProRes LT MOV",
      disabled: false,
      description: "Editing-friendly 10-bit intermediate, larger files. Re-encoded from the original.",
    },
    {
      value: "prores-hq",
      label: "ProRes HQ MOV",
      disabled: false,
      description: "Highest-quality 10-bit intermediate for NLEs, largest files. Re-encoded from the original.",
    },
    {
      value: "h264-cpu",
      label: "H.264 CPU MP4",
      disabled: false,
      description: "Widely compatible delivery codec (libx264). Lower CRF = higher quality.",
    },
    {
      value: "h264-10bit-cpu",
      label: "H.264 10-bit CPU MP4",
      disabled: false,
      description: "High 10 H.264 via CPU. Quality reaches 0 with no bitrate cap.",
    },
    {
      value: "hevc-cpu",
      label: "HEVC CPU MP4",
      disabled: false,
      description: "Smaller files than H.264 at equal quality (libx265). Lower CRF = higher quality.",
    },
    {
      value: "gpu-intra",
      label: "GPU Intra MOV",
      disabled: !gpuMode || !gpuIntraReady,
      reason: !gpuMode ? cpuModeReason : gpuIntraReady ? undefined : statusMessage,
      description: "All-intra HEVC 10-bit via NVENC, edit-friendly and fast on RTX.",
    },
    {
      value: "h264-nvenc",
      label: "H.264 NVENC MP4",
      disabled: !gpuMode || !h264NvencReady,
      reason: !gpuMode ? cpuModeReason : h264NvencReady ? undefined : "Bundled FFmpeg does not expose h264_nvenc on this machine.",
      description: "Fast GPU H.264 delivery encode. Lower CQ = higher quality.",
    },
    {
      value: "h264-10bit-nvenc",
      label: "H.264 10-bit NVENC MP4",
      disabled: !gpuMode || !h264NvencReady,
      reason: !gpuMode ? cpuModeReason : h264NvencReady ? undefined : "Bundled FFmpeg does not expose h264_nvenc on this machine.",
      description: "High 10 H.264 on supported RTX GPUs; automatically retries on CPU if needed.",
    },
    {
      value: "av1-nvenc",
      label: "AV1 NVENC MP4",
      disabled: !gpuMode || !av1NvencReady,
      reason: !gpuMode ? cpuModeReason : av1NvencReady ? undefined : "Bundled FFmpeg does not expose av1_nvenc on this machine.",
      description: "Fast GPU AV1 delivery encode, smallest files. Lower CQ = higher quality.",
    },
  ];
}
