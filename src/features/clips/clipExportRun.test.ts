/**
 * The export pieces Scene Splitter and Character Search share: the encoder
 * arguments for the chosen options, and the rule that only one page uses the
 * backend's clip process at a time.
 */
import type { ClipExportFormat } from "../../types/clip";
import { mockInvoke } from "../../../tests/setup/tauri";
import {
  claimClipJobs,
  clipExportEncode,
  currentClipJobOwner,
  finishClipExportSession,
  releaseClipJobs,
  runClipExportJobs,
  startClipExportSession,
} from "./clipExportRun";

const bitrates = { "h264-cpu": 20, "prores-lt": 20 } as Record<ClipExportFormat, number>;
const quality = { "h264-cpu": 21, "prores-lt": 0 } as Record<ClipExportFormat, number>;

describe("clipExportEncode", () => {
  it("sends quality only in quality mode, bitrate only in bitrate modes, neither for ProRes", () => {
    expect(clipExportEncode({ exportFormat: "h264-cpu", rateMode: "quality", exportBitrate: bitrates, exportQuality: quality, hasQualitySpec: true }))
      .toEqual({ preset: "h264-cpu", qualityValue: 21, rateMode: "quality", bitrateMbps: null });
    expect(clipExportEncode({ exportFormat: "h264-cpu", rateMode: "cbr", exportBitrate: bitrates, exportQuality: quality, hasQualitySpec: true }))
      .toEqual({ preset: "h264-cpu", qualityValue: null, rateMode: "cbr", bitrateMbps: 20 });
    expect(clipExportEncode({ exportFormat: "prores-lt", rateMode: "quality", exportBitrate: bitrates, exportQuality: quality, hasQualitySpec: false }))
      .toEqual({ preset: "prores-lt", qualityValue: null, rateMode: null, bitrateMbps: null });
  });
});

describe("finishClipExportSession", () => {
  it("marks rows that never started as cancelled after a cancel", () => {
    const session = startClipExportSession("single", [
      { row: { id: "a", label: "A", range: "1 s" }, kind: "single", source: "x", start: 0, end: 1, fps: 24 },
      { row: { id: "b", label: "B", range: "1 s" }, kind: "single", source: "x", start: 1, end: 2, fps: 24 },
    ], "C:\\out");
    const done = { ...session, rows: [{ ...session.rows[0], status: "done" as const }, session.rows[1]] };
    expect(finishClipExportSession(done, { cancelled: true, failed: false })).toMatchObject({
      phase: "cancelled",
      rows: [{ status: "done" }, { status: "cancelled" }],
    });
    expect(finishClipExportSession(done, { cancelled: false, failed: true })?.phase).toBe("error");
  });
});

describe("runClipExportJobs", () => {
  it("does not start motion smoothing when Cancel came after the last clip finished", async () => {
    let cancelling = false;
    mockInvoke("clip_export", () => {
      // The clip is written, then the user presses Cancel before smoothing.
      cancelling = true;
      return JSON.stringify({ type: "done", outputs: ["C:\\out\\1.mp4"] });
    });
    const smoothing = vi.fn(() => "{}");
    mockInvoke("interpolate_exported_clips", smoothing);

    const outcome = await runClipExportJobs({
      jobs: [{ row: { id: "a", label: "A", range: "1 s" }, kind: "single", source: "x", start: 0, end: 1, fps: 24 }],
      outputDir: "C:\\out",
      encode: { preset: "h264-cpu", qualityValue: 21, rateMode: "quality", bitrateMbps: null },
      smooth: true,
      clipMode: "cpu",
      isCancelling: () => cancelling,
      update: () => {},
    });

    expect(smoothing).not.toHaveBeenCalled();
    expect(outcome.cancelled).toBe(true);
  });
});

describe("clip job owner", () => {
  afterEach(() => {
    releaseClipJobs("scene-splitter");
    releaseClipJobs("character-search");
  });

  it("lets one page at a time use the clip process", () => {
    expect(claimClipJobs("scene-splitter")).toBe(true);
    expect(claimClipJobs("character-search")).toBe(false);
    expect(currentClipJobOwner()).toBe("scene-splitter");
    releaseClipJobs("character-search"); // not the owner: no effect
    expect(currentClipJobOwner()).toBe("scene-splitter");
    releaseClipJobs("scene-splitter");
    expect(claimClipJobs("character-search")).toBe(true);
    expect(currentClipJobOwner()).toBe("character-search");
  });
});
