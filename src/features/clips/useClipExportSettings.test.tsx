/**
 * Export choices are remembered per page (Character Search and Scene
 * Splitter each under their own key), survive a fresh mount (an app
 * restart), and a remembered graphics card format comes back once the
 * card's check finishes instead of being replaced by its stand-in.
 */
import { act, renderHook } from "@testing-library/react";
import type { VideoGpuStatus } from "../../types/conversion";
import { useClipExportSettings } from "./useClipExportSettings";

const CS_KEY = "charsearch.exportSettings";
const SS_KEY = "sceneSplitter.exportSettings";

const CARD: VideoGpuStatus = {
  compatible: true,
  gpuName: "NVIDIA GeForce RTX 4070",
  hasNvidiaGpu: true,
  hasFfmpeg: true,
  hasFfprobe: true,
  hasH264Cuvid: true,
  hasHevcCuvid: true,
  hasHevcNvenc: true,
  hasH264Nvenc: true,
  hasAv1Nvenc: true,
  message: "Ready",
};

describe("useClipExportSettings memory", () => {
  beforeEach(() => {
    window.localStorage.removeItem(CS_KEY);
    window.localStorage.removeItem(SS_KEY);
  });

  it("starts on ProRes LT with nothing remembered", () => {
    const { result } = renderHook(() => useClipExportSettings("cpu", null, CS_KEY));
    expect(result.current.exportFormat).toBe("prores-lt");
    expect(result.current.rateMode).toBe("quality");
  });

  it("brings a page's choices back on the next mount, and keeps the pages apart", () => {
    const first = renderHook(() => useClipExportSettings("cpu", null, CS_KEY));
    act(() => first.result.current.chooseFormat("hevc-cpu"));
    act(() => first.result.current.setRateMode("vbr"));
    act(() => first.result.current.setExportBitrate((prev) => ({ ...prev, "hevc-cpu": 9 })));
    first.unmount();

    const again = renderHook(() => useClipExportSettings("cpu", null, CS_KEY));
    expect(again.result.current.exportFormat).toBe("hevc-cpu");
    expect(again.result.current.rateMode).toBe("vbr");
    expect(again.result.current.exportBitrate["hevc-cpu"]).toBe(9);

    // Scene Splitter's own memory is untouched.
    const other = renderHook(() => useClipExportSettings("cpu", null, SS_KEY));
    expect(other.result.current.exportFormat).toBe("prores-lt");
    expect(other.result.current.rateMode).toBe("quality");
  });

  it("a remembered graphics card format comes back once the card's check finishes", () => {
    window.localStorage.setItem(CS_KEY, JSON.stringify({ exportFormat: "h264-nvenc", rateMode: "vbr", smoothExport: true }));
    const { result, rerender } = renderHook(({ status }) => useClipExportSettings("gpu", status, CS_KEY), {
      initialProps: { status: null as VideoGpuStatus | null },
    });
    // While the card is being checked: the processor version of the same format.
    expect(result.current.exportFormat).toBe("h264-cpu");
    expect(result.current.rateMode).toBe("vbr");
    rerender({ status: CARD });
    expect(result.current.exportFormat).toBe("h264-nvenc");
    expect(result.current.rateMode).toBe("vbr");
    expect(result.current.smoothExport).toBe(true);
    expect(JSON.parse(window.localStorage.getItem(CS_KEY) ?? "{}").exportFormat).toBe("h264-nvenc");
  });

  it("in processor mode a remembered graphics card format exports as a frame-accurate stand-in, and stays remembered", () => {
    window.localStorage.setItem(CS_KEY, JSON.stringify({ exportFormat: "av1-nvenc", rateMode: "cbr" }));
    const { result } = renderHook(() => useClipExportSettings("cpu", CARD, CS_KEY));
    expect(result.current.exportFormat).toBe("prores-lt");
    // ProRes takes no bitrate: nothing rate-related is sent with the export.
    expect(result.current.encode()).toEqual({ preset: "prores-lt", qualityValue: null, rateMode: null, bitrateMbps: null });
    expect(JSON.parse(window.localStorage.getItem(CS_KEY) ?? "{}").exportFormat).toBe("av1-nvenc");
  });

  it("ignores damaged or unknown saved values", () => {
    window.localStorage.setItem(CS_KEY, "{not json");
    expect(renderHook(() => useClipExportSettings("cpu", null, CS_KEY)).result.current.exportFormat).toBe("prores-lt");
    window.localStorage.setItem(CS_KEY, JSON.stringify({ exportFormat: "vp9", rateMode: "fast", exportBitrate: { "h264-cpu": "x" } }));
    const { result } = renderHook(() => useClipExportSettings("cpu", null, CS_KEY));
    expect(result.current.exportFormat).toBe("prores-lt");
    expect(result.current.rateMode).toBe("quality");
    expect(result.current.exportBitrate["h264-cpu"]).toBe(20);
  });

  it("remembers nothing without a key", () => {
    const { result } = renderHook(() => useClipExportSettings("cpu", null));
    act(() => result.current.chooseFormat("hevc-cpu"));
    expect(window.localStorage.getItem(CS_KEY)).toBeNull();
    expect(window.localStorage.getItem(SS_KEY)).toBeNull();
  });
});
