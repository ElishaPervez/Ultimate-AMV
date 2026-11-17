/**
 * Which found scenes an export writes, and with which times: always the raw
 * scene times (sourceStart / sourceEnd), never the padded preview window.
 */
import type { SceneResult } from "./charSearchResults";
import { describeExportError, exportPlan, scenesToExport } from "./exportScenes";

const EP_A = "C:\\anime\\Show S01E09.mkv";
const EP_B = "C:\\anime\\Show S01E10.mkv";
const PATHS = new Map([["ep-a", EP_A], ["ep-b", EP_B]]);

/** A scene whose padded preview window (start / end) differs from its raw
 * times, so a mix-up between the two shows in every assertion. */
function scene(episodeId: string, clipId: string, sourceStart: number, fps: number | null = 23.976): SceneResult {
  return {
    type: "clip", searchId: "s1", episodeId, clipId, key: `${episodeId}:${clipId}`, sceneIndex: Number(clipId),
    start: sourceStart + 0.125, end: sourceStart + 2.6, sourceStart, sourceEnd: sourceStart + 3,
    fps, score: 0.9, status: "scored", still: "", cached: true,
  };
}

describe("scenesToExport", () => {
  it("keeps the grid's order and leaves out selected scenes the grid no longer shows", () => {
    const shown = [scene("ep-a", "1", 10), scene("ep-a", "2", 20), scene("ep-b", "3", 5)];
    const selected = new Set(["ep-b:3", "ep-a:1", "ep-a:9"]);
    expect(scenesToExport(shown, selected).map((result) => result.key)).toEqual(["ep-a:1", "ep-b:3"]);
  });
});

describe("exportPlan", () => {
  it("exports each scene as its own file with its raw scene times, its episode and its frame rate", () => {
    const plan = exportPlan([scene("ep-a", "1", 10), scene("ep-b", "3", 5, null)], PATHS, false);
    if ("blocked" in plan) throw new Error(plan.blocked);
    expect(plan.mode).toBe("single");
    expect(plan.jobs).toEqual([
      {
        row: { id: "ep-a:1", label: "S01E09 · 0:10", range: "3.0 s" },
        kind: "single", source: EP_A, start: 10, end: 13, fps: 23.976,
      },
      {
        row: { id: "ep-b:3", label: "S01E10 · 0:05", range: "3.0 s" },
        kind: "single", source: EP_B, start: 5, end: 8, fps: 24,
      },
    ]);
  });

  it("merges one episode's scenes into one file in the order they play, with raw times", () => {
    const plan = exportPlan([scene("ep-a", "7", 70), scene("ep-a", "2", 20), scene("ep-a", "4", 40)], PATHS, true);
    if ("blocked" in plan) throw new Error(plan.blocked);
    expect(plan.mode).toBe("merge");
    expect(plan.jobs).toHaveLength(1);
    const job = plan.jobs[0];
    expect(job.row).toMatchObject({ label: "S01E09 · 3 scenes merged", range: "9.0 s" });
    expect(job.kind === "merged" && job.segments).toEqual([
      { source: EP_A, start: 20, end: 23, index: 2, fps: 23.976 },
      { source: EP_A, start: 40, end: 43, index: 4, fps: 23.976 },
      { source: EP_A, start: 70, end: 73, index: 7, fps: 23.976 },
    ]);
  });

  it("does not merge scenes from different episodes, and says why", () => {
    const plan = exportPlan([scene("ep-a", "1", 10), scene("ep-b", "3", 5)], PATHS, true);
    expect(plan).toEqual({ blocked: expect.stringMatching(/from 2 episodes\. Select scenes from one episode, or turn off Merge/) });
  });

  it("needs two scenes to merge and one scene to export", () => {
    expect(exportPlan([scene("ep-a", "1", 10)], PATHS, true)).toEqual({ blocked: expect.stringMatching(/at least 2 scenes/) });
    expect(exportPlan([], PATHS, false)).toEqual({ blocked: expect.stringMatching(/^Select the scenes to export/) });
  });

  it("refuses scenes whose episode left the list", () => {
    expect(exportPlan([scene("ep-gone", "1", 10)], PATHS, false)).toEqual({ blocked: expect.stringMatching(/no longer in the list/) });
  });
});

describe("describeExportError", () => {
  it("names a moved or deleted episode file and what to do", () => {
    expect(describeExportError(`Input file not found: ${EP_A}`)).toBe(
      `Show S01E09.mkv is no longer at ${EP_A}. Move it back, or remove the episode and add it again from where it is now.`,
    );
    expect(describeExportError("Encoder failed")).toBe("Encoder failed");
  });
});
