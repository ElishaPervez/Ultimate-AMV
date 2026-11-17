import React from "react";
import type { ClipExportFormat, ClipExportRateMode } from "../../types/clip";
import type { VideoGpuStatus } from "../../types/conversion";
import { clipExportOptions, clipQualitySpec, formatSupportsRateControl } from "./clipExportFormats";
import { clipExportEncode } from "./clipExportRun";

const DEFAULT_BITRATES: Record<ClipExportFormat, number> = {
  "gpu-intra": 60,
  "h264-nvenc": 20,
  "h264-10bit-nvenc": 20,
  "av1-nvenc": 8,
  "h264-cpu": 20,
  "h264-10bit-cpu": 20,
  "hevc-cpu": 12,
  "prores-lt": 20,
  "prores-hq": 20,
  "lossless-cut": 20,
  "smart-cut": 20,
};

const DEFAULT_QUALITY: Record<ClipExportFormat, number> = {
  "gpu-intra": 16,
  "h264-nvenc": 18,
  "h264-10bit-nvenc": 18,
  "av1-nvenc": 24,
  "h264-cpu": 18,
  "h264-10bit-cpu": 18,
  "hevc-cpu": 18,
  "prores-lt": 0,
  "prores-hq": 0,
  "lossless-cut": 0,
  "smart-cut": 0,
};

/**
 * The clip export options a page shows (format, rate mode, bitrate, quality,
 * motion smoothing) and the rules that keep them valid for the clip mode and
 * the graphics card. Moved out of ClipExtractorPanel unchanged so Character
 * Search offers exactly what Scene Splitter offers.
 */
export function useClipExportSettings(clipMode: "cpu" | "gpu", gpuStatus: VideoGpuStatus | null) {
  const [exportFormat, setExportFormat] = React.useState<ClipExportFormat>("prores-lt");
  const [smoothExport, setSmoothExport] = React.useState(false);
  const [rateMode, setRateMode] = React.useState<ClipExportRateMode>("quality");
  const [exportBitrate, setExportBitrate] = React.useState<Record<ClipExportFormat, number>>(DEFAULT_BITRATES);
  const [exportQuality, setExportQuality] = React.useState<Record<ClipExportFormat, number>>(DEFAULT_QUALITY);

  const exportOptions = React.useMemo(
    () => clipExportOptions(clipMode, gpuStatus),
    [clipMode, gpuStatus],
  );

  const dropdownOptions = React.useMemo(() => {
    return exportOptions.map((opt) => ({
      value: opt.value,
      label: opt.label,
      disabled: opt.disabled,
      description: opt.description ?? opt.reason,
    }));
  }, [exportOptions]);
  const selectedExportOption = exportOptions.find((option) => option.value === exportFormat);
  const qualitySpec = React.useMemo(() => clipQualitySpec(exportFormat), [exportFormat]);
  const supportsRateControl = formatSupportsRateControl(exportFormat);

  React.useEffect(() => {
    if (!supportsRateControl) {
      setRateMode("quality");
    }
  }, [supportsRateControl]);

  React.useEffect(() => {
    if (!qualitySpec) return;
    setExportQuality((current) => {
      const existing = current[exportFormat];
      if (existing != null && existing >= qualitySpec.min && existing <= qualitySpec.max) {
        return current;
      }
      return { ...current, [exportFormat]: qualitySpec.defaultValue };
    });
  }, [exportFormat, qualitySpec]);

  React.useEffect(() => {
    const current = clipExportOptions(clipMode, gpuStatus);
    const active = current.find((option) => option.value === exportFormat);
    if (!active || active.disabled) {
      setExportFormat(current.find((option) => !option.disabled)?.value ?? "prores-lt");
    }
  }, [clipMode, exportFormat, gpuStatus]);

  /** A new format; motion smoothing needs H.264, so another format turns it off. */
  const chooseFormat = (next: ClipExportFormat) => {
    setExportFormat(next);
    if (next !== "h264-nvenc" && next !== "h264-cpu") {
      setSmoothExport(false);
    }
  };

  /** Motion smoothing on or off; turning it on moves the format to H.264. */
  const chooseSmooth = (checked: boolean) => {
    setSmoothExport(checked);
    if (checked && exportFormat !== "h264-nvenc" && exportFormat !== "h264-cpu") {
      setExportFormat(
        clipMode === "gpu" && gpuStatus?.hasH264Nvenc
          ? "h264-nvenc"
          : "h264-cpu",
      );
    }
  };

  /** The encoder arguments for the export commands, as chosen right now. */
  const encode = () =>
    clipExportEncode({ exportFormat, rateMode, exportBitrate, exportQuality, hasQualitySpec: Boolean(qualitySpec) });

  return {
    clipMode,
    exportFormat,
    setExportFormat,
    smoothExport,
    setSmoothExport,
    rateMode,
    setRateMode,
    exportBitrate,
    setExportBitrate,
    exportQuality,
    setExportQuality,
    exportOptions,
    dropdownOptions,
    selectedExportOption,
    qualitySpec,
    supportsRateControl,
    chooseFormat,
    chooseSmooth,
    encode,
  };
}

export type ClipExportSettingsState = ReturnType<typeof useClipExportSettings>;
