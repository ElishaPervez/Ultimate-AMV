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

const RATE_MODES: ClipExportRateMode[] = ["quality", "vbr", "cbr"];

/** The processor format that stands in for a graphics card one while it cannot be used. */
const PROCESSOR_TWIN: Partial<Record<ClipExportFormat, ClipExportFormat>> = {
  "h264-nvenc": "h264-cpu",
  "h264-10bit-nvenc": "h264-10bit-cpu",
};

type SavedExportSettings = {
  exportFormat: ClipExportFormat;
  smoothExport: boolean;
  rateMode: ClipExportRateMode;
  exportBitrate: Record<ClipExportFormat, number>;
  exportQuality: Record<ClipExportFormat, number>;
};

function isFormat(value: unknown): value is ClipExportFormat {
  return typeof value === "string" && Object.prototype.hasOwnProperty.call(DEFAULT_BITRATES, value);
}

/** Per-format numbers from storage; anything missing or not a number keeps its default. */
function readNumbers(value: unknown, defaults: Record<ClipExportFormat, number>): Record<ClipExportFormat, number> {
  const out = { ...defaults };
  if (!value || typeof value !== "object") return out;
  for (const format of Object.keys(defaults) as ClipExportFormat[]) {
    const number = (value as Record<string, unknown>)[format];
    if (typeof number === "number" && Number.isFinite(number)) out[format] = number;
  }
  return out;
}

/** The page's last export choices, or null when none were saved (or they cannot be read). */
function readSaved(storageKey: string | undefined): SavedExportSettings | null {
  if (!storageKey) return null;
  try {
    const raw = window.localStorage.getItem(storageKey);
    if (!raw) return null;
    const data = JSON.parse(raw) as Record<string, unknown>;
    return {
      exportFormat: isFormat(data.exportFormat) ? data.exportFormat : "prores-lt",
      smoothExport: data.smoothExport === true,
      rateMode: RATE_MODES.includes(data.rateMode as ClipExportRateMode) ? (data.rateMode as ClipExportRateMode) : "quality",
      exportBitrate: readNumbers(data.exportBitrate, DEFAULT_BITRATES),
      exportQuality: readNumbers(data.exportQuality, DEFAULT_QUALITY),
    };
  } catch {
    return null;
  }
}

/**
 * The clip export options a page shows (format, rate mode, bitrate, quality,
 * motion smoothing) and the rules that keep them valid for the clip mode and
 * the graphics card. Moved out of ClipExtractorPanel unchanged so Character
 * Search offers exactly what Scene Splitter offers.
 *
 * With a `storageKey` the page's choices are remembered between visits and
 * app restarts, each page under its own key. A remembered graphics card
 * format comes back once the card's export support is known (until then the
 * format list greys those formats out and a fallback shows in the meantime).
 */
export function useClipExportSettings(clipMode: "cpu" | "gpu", gpuStatus: VideoGpuStatus | null, storageKey?: string) {
  const [saved] = React.useState(() => readSaved(storageKey));
  const [exportFormat, setFormatState] = React.useState<ClipExportFormat>(saved?.exportFormat ?? "prores-lt");
  // The format the user asked for. It differs from exportFormat only while
  // that format is unavailable (graphics card not checked yet, CPU mode).
  const [wantedFormat, setWantedFormat] = React.useState<ClipExportFormat>(saved?.exportFormat ?? "prores-lt");
  const [smoothExport, setSmoothExport] = React.useState(saved?.smoothExport ?? false);
  const [rateMode, setRateMode] = React.useState<ClipExportRateMode>(saved?.rateMode ?? "quality");
  const [exportBitrate, setExportBitrate] = React.useState<Record<ClipExportFormat, number>>(saved?.exportBitrate ?? DEFAULT_BITRATES);
  const [exportQuality, setExportQuality] = React.useState<Record<ClipExportFormat, number>>(saved?.exportQuality ?? DEFAULT_QUALITY);

  /** A format the user (or a loaded project) picked. */
  const setExportFormat = React.useCallback((next: ClipExportFormat) => {
    setFormatState(next);
    setWantedFormat(next);
  }, []);

  React.useEffect(() => {
    if (!storageKey) return;
    const data: SavedExportSettings = { exportFormat: wantedFormat, smoothExport, rateMode, exportBitrate, exportQuality };
    try {
      window.localStorage.setItem(storageKey, JSON.stringify(data));
    } catch {
      // Not remembered; the choices still apply for this session.
    }
  }, [storageKey, wantedFormat, smoothExport, rateMode, exportBitrate, exportQuality]);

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

  // Judged on the format the user asked for, so a remembered bitrate mode
  // survives the moment a stand-in format shows while the card is checked.
  const wantedSupportsRateControl = formatSupportsRateControl(wantedFormat);
  React.useEffect(() => {
    if (!wantedSupportsRateControl) {
      setRateMode("quality");
    }
  }, [wantedSupportsRateControl]);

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

  // An unavailable format shows a stand-in; the asked-for one comes back as
  // soon as it is available (the graphics card's check finished). The
  // stand-in is the processor version of the same format when there is one,
  // else the default ProRes LT: both cut on the exact frame, unlike the
  // first entry in the list (Lossless cut).
  React.useEffect(() => {
    const current = clipExportOptions(clipMode, gpuStatus);
    const usable = (format: ClipExportFormat) => current.some((option) => option.value === format && !option.disabled);
    if (exportFormat !== wantedFormat && usable(wantedFormat)) {
      setFormatState(wantedFormat);
    } else if (!usable(exportFormat)) {
      const twin = PROCESSOR_TWIN[wantedFormat];
      const standIn = [twin, "prores-lt" as const].find((format) => format && usable(format));
      setFormatState(standIn ?? current.find((option) => !option.disabled)?.value ?? "prores-lt");
    }
  }, [clipMode, exportFormat, wantedFormat, gpuStatus]);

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
