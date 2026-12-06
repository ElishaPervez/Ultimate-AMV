/**
 * How much an AI engine install or repair downloads, worked out from the
 * install steps it will run (the setup plan's commands).
 *
 * Sizes were measured on 2026-11-18 by resolving each step for Windows and
 * the bundled Python 3.13 with the app's own version pins and adding up the
 * wheel sizes the package sites report (packages the slim installer already
 * ships, such as NumPy, are left out). Re-measure when a pin in
 * backend/amv_audio/runtime_versions.py or a package list in
 * backend/amv_audio/gpu.py changes.
 *
 * NeLux (1.17 MB, measured on PyPI) is left out of the GPU sound tools
 * figure: it is being dropped from the install. With it the step is 504 MB;
 * either way a fresh GPU install rounds to the same "about 3.3 GB".
 */
export const STEP_DOWNLOAD_MB = {
  /** PyTorch built for CUDA 12.8 (torch alone is 2.75 GB) plus its helpers. */
  gpuTorch: 2775,
  /** Sound and scene tools for GPU mode, including the 350 MB graphics card engine. */
  gpuStack: 503,
  /** The graphics card engine (CUDA 12 ONNX Runtime) on its own. */
  gpuRuntime: 350,
  /** Processor-only PyTorch plus its helpers. */
  cpuTorch: 130,
  /** The processor ONNX Runtime. */
  cpuRuntime: 17,
  /** Sound and scene tools for CPU mode. */
  cpuStack: 157,
  /** The NumPy / Numba pair (with the compiler layer Numba loads). */
  numeric: 53,
  /**
   * The fast package installer (uv, 25.7 MB in tools.json). It is fetched
   * when setup first runs, not on first launch, so a brand-new install
   * downloads it too.
   */
  installer: 26,
} as const;

/** Everything a brand-new install downloads, per engine. */
export const FRESH_INSTALL_MB = {
  gpu: STEP_DOWNLOAD_MB.installer + STEP_DOWNLOAD_MB.gpuTorch + STEP_DOWNLOAD_MB.gpuStack,
  cpu: STEP_DOWNLOAD_MB.installer + STEP_DOWNLOAD_MB.cpuTorch + STEP_DOWNLOAD_MB.cpuRuntime + STEP_DOWNLOAD_MB.cpuStack,
} as const;

export type DownloadEstimate = {
  /** Steps that fetch their packages whole: this much will come down. */
  mb: number;
  /** Steps that only fetch what is missing or out of date: at most this much. */
  upToMb: number;
};

function has(step: string[], test: (arg: string) => boolean): boolean {
  return step.some(test);
}

/**
 * What the given install steps download. On a brand-new install (`fresh`)
 * nothing is there yet, so every step counts in full. On a repair the sound
 * tools step only tops up what is missing, so it counts as "up to".
 */
export function estimateDownload(installs: string[][], fresh: boolean): DownloadEstimate {
  let mb = 0;
  let upToMb = 0;
  const stackRuns = installs.some((step) => has(step, (arg) => /^audio-separator(\[gpu\])?$/.test(arg)));
  for (const step of installs) {
    if (has(step, (arg) => arg === "uninstall")) continue;
    if (has(step, (arg) => /^torch==.*\+cu\d+$/.test(arg))) mb += STEP_DOWNLOAD_MB.gpuTorch;
    else if (has(step, (arg) => /^torch==.*\+cpu$/.test(arg))) mb += STEP_DOWNLOAD_MB.cpuTorch;
    else if (has(step, (arg) => arg === "audio-separator[gpu]")) {
      if (fresh) mb += STEP_DOWNLOAD_MB.gpuStack;
      else upToMb += STEP_DOWNLOAD_MB.gpuStack;
    } else if (has(step, (arg) => arg === "audio-separator")) {
      if (fresh) mb += STEP_DOWNLOAD_MB.cpuStack;
      else upToMb += STEP_DOWNLOAD_MB.cpuStack;
    } else if (has(step, (arg) => arg.startsWith("onnxruntime-gpu"))) mb += STEP_DOWNLOAD_MB.gpuRuntime;
    else if (has(step, (arg) => arg === "onnxruntime")) mb += STEP_DOWNLOAD_MB.cpuRuntime;
    // After the sound tools step the pair is already downloaded; the repair reuses it.
    else if (has(step, (arg) => arg.startsWith("numpy=="))) mb += stackRuns ? 0 : STEP_DOWNLOAD_MB.numeric;
  }
  // A brand-new install also fetches the package installer before its first step.
  if (fresh && mb > 0) mb += STEP_DOWNLOAD_MB.installer;
  return { mb, upToMb };
}

/** "about 3.3 GB", "about 330 MB", "about 2 MB". */
export function formatDownloadSize(mb: number): string {
  if (mb >= 1000) return `about ${(mb / 1000).toFixed(1).replace(/\.0$/, "")} GB`;
  if (mb >= 10) return `about ${Math.round(mb / 10) * 10} MB`;
  return `about ${Math.max(1, Math.round(mb))} MB`;
}

/**
 * One plain sentence for the setup screen, or null when nothing downloads:
 * "About 3.3 GB to download.", "Up to about 500 MB to download, usually much
 * less: only the missing parts are fetched.", or both parts together.
 */
export function downloadSentence({ mb, upToMb }: DownloadEstimate): string | null {
  if (mb > 0 && upToMb > 0) {
    return `About ${formatDownloadSize(mb).replace(/^about /, "")} to download, plus up to ${formatDownloadSize(upToMb)} for missing helper files.`;
  }
  if (mb > 0) return `About ${formatDownloadSize(mb).replace(/^about /, "")} to download.`;
  if (upToMb > 0) return `Up to ${formatDownloadSize(upToMb)} to download, usually much less: only the missing parts are fetched.`;
  return null;
}
