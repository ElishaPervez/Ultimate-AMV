import React from "react";
import { invoke } from "@tauri-apps/api/core";
import { logFrontend, safeLogValue } from "../../lib/log";
import { parseBridgePayload } from "../../utils/bridge";
import type { AppConfig } from "../../types/app";
import type { VideoGpuStatus } from "../../types/conversion";

/**
 * The clip mode (Settings: CPU or GPU) and what the graphics card can encode,
 * read the way Scene Splitter reads them, so the export formats offered and
 * the reasons a GPU format is unavailable are the same on both pages.
 */
export function useExportHardware() {
  const [clipMode, setClipMode] = React.useState<"cpu" | "gpu">("gpu");
  const [gpuStatus, setGpuStatus] = React.useState<VideoGpuStatus | null>(null);

  React.useEffect(() => {
    let disposed = false;
    void (async () => {
      try {
        const config = parseBridgePayload<AppConfig>(await invoke<string>("get_config"));
        if (!disposed) setClipMode(config.clip_extraction_mode ?? "gpu");
      } catch (cause) {
        logFrontend("warn", "frontend.charsearch.export.config", "Could not read the clip mode", { error: safeLogValue(cause) });
      }
      try {
        const status = parseBridgePayload<VideoGpuStatus>(await invoke<string>("video_gpu_status"));
        if (!disposed) setGpuStatus(status);
      } catch (cause) {
        logFrontend("warn", "frontend.charsearch.export.gpu", "Could not read the graphics card's export support", { error: safeLogValue(cause) });
      }
    })();
    const onModeChange = (event: Event) => setClipMode((event as CustomEvent<{ mode: "cpu" | "gpu" }>).detail.mode);
    window.addEventListener("clipmode-changed", onModeChange);
    return () => {
      disposed = true;
      window.removeEventListener("clipmode-changed", onModeChange);
    };
  }, []);

  return { clipMode, gpuStatus };
}
