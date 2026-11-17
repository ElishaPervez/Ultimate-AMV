import { episodeTag } from "../../lib/episode";
import { fileName } from "../../lib/paths";
import type { ClipExportJob, ClipExportSegment } from "../clips/clipExportRun";
import { formatSceneTime, type SceneResult } from "./charSearchResults";

/**
 * Exporting found scenes through Scene Splitter's export. Every job carries
 * the scene's RAW times (sourceStart / sourceEnd), never the padded preview
 * window (start / end): previews pad inward so they never show a frame of the
 * neighbouring scene, but an export must not lose any of the scene itself.
 */

/** The selected scenes, in the order the grid shows them. Selected scenes the
 * strictness or a switch has since hidden are left out, as the count shows. */
export function scenesToExport(shown: SceneResult[], selected: ReadonlySet<string>): SceneResult[] {
  return shown.filter((result) => selected.has(result.key));
}

function sceneFps(result: SceneResult): number {
  return typeof result.fps === "number" && result.fps > 0 ? result.fps : 24;
}

function sceneLength(result: SceneResult): number {
  return Math.max(0, result.sourceEnd - result.sourceStart);
}

export type ExportPlan =
  | { mode: "single" | "merge"; jobs: ClipExportJob[] }
  | { blocked: string };

/**
 * What an export of these scenes does: one file per scene, or (merge) one
 * file with every scene in time order. A merge takes scenes from one episode
 * only, as in Scene Splitter: joining different episodes would need their
 * picture size, frame rate and sound to match, which nothing checks.
 */
export function exportPlan(
  scenes: SceneResult[],
  episodePaths: ReadonlyMap<string, string>,
  merge: boolean,
): ExportPlan {
  if (scenes.length === 0) {
    return { blocked: "Select the scenes to export: Ctrl+click or Shift+click them, or press Select all." };
  }
  if (scenes.some((result) => !episodePaths.has(result.episodeId))) {
    return { blocked: "Some selected scenes belong to an episode that is no longer in the list. Clear the selection and select again." };
  }
  if (!merge) {
    return {
      mode: "single",
      jobs: scenes.map((result) => {
        const path = episodePaths.get(result.episodeId)!;
        return {
          row: {
            id: result.key,
            label: `${episodeTag(path)} · ${formatSceneTime(result.sourceStart)}`,
            range: `${sceneLength(result).toFixed(1)} s`,
          },
          kind: "single",
          source: path,
          start: result.sourceStart,
          end: result.sourceEnd,
          fps: sceneFps(result),
        };
      }),
    };
  }
  if (scenes.length < 2) {
    return { blocked: "Select at least 2 scenes to merge them into one file." };
  }
  const episodeCount = new Set(scenes.map((result) => result.episodeId)).size;
  if (episodeCount > 1) {
    return {
      blocked: `Merging joins scenes from one episode, and these come from ${episodeCount} episodes. Select scenes from one episode, or turn off Merge to export each scene as its own file.`,
    };
  }
  const path = episodePaths.get(scenes[0].episodeId)!;
  const ordered = [...scenes].sort((a, b) => a.sourceStart - b.sourceStart);
  const segments: ClipExportSegment[] = ordered.map((result) => ({
    source: path,
    start: result.sourceStart,
    end: result.sourceEnd,
    index: result.sceneIndex,
    fps: sceneFps(result),
  }));
  const total = ordered.reduce((sum, result) => sum + sceneLength(result), 0);
  return {
    mode: "merge",
    jobs: [
      {
        row: {
          id: `merged-${ordered.map((result) => result.key).join("_")}`,
          label: `${episodeTag(path)} · ${ordered.length} scenes merged`,
          range: `${total.toFixed(1)} s`,
        },
        kind: "merged",
        segments,
      },
    ],
  };
}

/** The export's error in plain words: an episode file that was moved or
 * deleted since it was added names the file and what to do. */
export function describeExportError(text: string): string {
  const missing = text.match(/Input file not found:\s*(.+)$/);
  if (missing) {
    const path = missing[1].trim();
    return `${fileName(path)} is no longer at ${path}. Move it back, or remove the episode and add it again from where it is now.`;
  }
  return text;
}
