import { convertFileSrc } from "@tauri-apps/api/core";
import { episodeTag } from "../../lib/episode";
import { fileStem } from "../../lib/paths";
import type { ClipPreviewItem } from "../../types/clip";
import { formatSceneTime, type SceneResult } from "./charSearchResults";

/**
 * A found scene in the shape Scene Splitter's tile and player take. The
 * padded window (start / end) goes to previewStart / previewEnd, which is what
 * the player plays; the raw scene times stay in sourceStart / sourceEnd for a
 * later export, exactly as in Scene Splitter. No playbackSrc: the big preview
 * renders the scene on demand when clicked, nothing is prepared ahead.
 */
export function sceneItem(result: SceneResult, episodePath: string, found?: string): ClipPreviewItem {
  const score = found
    ? `${found} · `
    : typeof result.score === "number" ? `match ${result.score.toFixed(2)} · ` : "";
  const length = Math.max(0, result.sourceEnd - result.sourceStart).toFixed(1);
  return {
    id: result.key,
    index: result.sceneIndex,
    label: `${episodeTag(episodePath)} · ${formatSceneTime(result.sourceStart)}`,
    range: `${score}${length} s`,
    sourceName: fileStem(episodePath),
    sourceSrc: convertFileSrc(episodePath),
    sourceStart: result.sourceStart,
    sourceEnd: result.sourceEnd,
    previewStart: result.start,
    previewEnd: result.end,
    fps: typeof result.fps === "number" && result.fps > 0 ? result.fps : 24,
    path: episodePath,
  };
}

export function stillSrc(result: SceneResult): string | undefined {
  return result.still ? convertFileSrc(result.still) : undefined;
}
