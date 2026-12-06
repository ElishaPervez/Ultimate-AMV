import { FRESH_INSTALL_MB, downloadSentence, estimateDownload, formatDownloadSize } from "./setupDownload";

// The install steps the engine check plans (backend/amv_audio/gpu.py), cut
// down to the arguments the estimate reads.
const PIP = ["-m", "pip", "install", "--upgrade", "-c", "C:\\Temp\\pin.txt"];
const GPU_TORCH = [...PIP, "torch==2.11.0+cu128", "torchvision==0.26.0+cu128", "torchaudio==2.11.0+cu128"];
const CPU_TORCH = [...PIP, "torch==2.11.0+cpu", "torchvision==0.26.0+cpu", "torchaudio==2.11.0+cpu"];
const GPU_STACK = [...PIP, "typing_extensions", "audio-separator[gpu]", "transnetv2-pytorch", "numba==0.65.1", "numpy==2.4.4"];
const CPU_STACK = [...PIP, "typing_extensions", "audio-separator", "scenedetect>=0.6.7,<0.8", "numpy==2.4.4"];
const CPU_RUNTIME = [...PIP, "onnxruntime"];
const GPU_RUNTIME = [...PIP, "--force-reinstall", "onnxruntime-gpu @ https://example.invalid/onnxruntime_gpu-1.29.0.whl"];
const NUMERIC = [...PIP, "--force-reinstall", "numpy==2.4.4", "numba==0.65.1"];
const UNINSTALL = ["-m", "pip", "uninstall", "-y", "onnxruntime"];

describe("setup download estimate", () => {
  it("a brand-new install counts every step in full, plus the package installer", () => {
    expect(estimateDownload([GPU_TORCH, GPU_STACK], true)).toEqual({ mb: FRESH_INSTALL_MB.gpu, upToMb: 0 });
    expect(estimateDownload([CPU_TORCH, CPU_RUNTIME, CPU_STACK], true)).toEqual({ mb: FRESH_INSTALL_MB.cpu, upToMb: 0 });
    expect(formatDownloadSize(FRESH_INSTALL_MB.gpu)).toBe("about 3.3 GB");
    expect(formatDownloadSize(FRESH_INSTALL_MB.cpu)).toBe("about 330 MB");
  });

  it("a repair counts the sound tools step as 'up to', and skips uninstalls", () => {
    const estimate = estimateDownload([UNINSTALL, GPU_STACK], false);
    expect(estimate).toEqual({ mb: 0, upToMb: 503 });
    expect(downloadSentence(estimate)).toBe("Up to about 500 MB to download, usually much less: only the missing parts are fetched.");
  });

  it("a repair that swaps PyTorch says both parts", () => {
    expect(downloadSentence(estimateDownload([GPU_TORCH, GPU_STACK], false))).toBe(
      "About 2.8 GB to download, plus up to about 500 MB for missing helper files.",
    );
  });

  it("counts the graphics card engine and the NumPy repair on their own", () => {
    expect(estimateDownload([GPU_RUNTIME], false)).toEqual({ mb: 350, upToMb: 0 });
    expect(estimateDownload([NUMERIC], false)).toEqual({ mb: 53, upToMb: 0 });
    // After the sound tools step the NumPy pair is already downloaded.
    expect(estimateDownload([CPU_STACK, NUMERIC], false)).toEqual({ mb: 0, upToMb: 157 });
  });

  it("says nothing when nothing downloads", () => {
    expect(downloadSentence(estimateDownload([], true))).toBeNull();
    expect(downloadSentence(estimateDownload([UNINSTALL], false))).toBeNull();
  });

  it("rounds sizes to plain figures", () => {
    expect(formatDownloadSize(3304)).toBe("about 3.3 GB");
    expect(formatDownloadSize(2000)).toBe("about 2 GB");
    expect(formatDownloadSize(503)).toBe("about 500 MB");
    expect(formatDownloadSize(53)).toBe("about 50 MB");
    expect(formatDownloadSize(2)).toBe("about 2 MB");
  });
});
