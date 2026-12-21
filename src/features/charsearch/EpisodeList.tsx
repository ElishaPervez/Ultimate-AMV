import { AlertTriangle, Check, FilePlus2, Loader2, RotateCcw, ScanFace, Trash2 } from "lucide-react";
import { episodeTag } from "../../lib/episode";
import { formatBytes } from "../../lib/format";
import type { CharEpisode, CharRoute } from "../../types/charsearch";
import { deviceLabel, elapsedSeconds, episodeUsable, formatDuration, formatElapsed, stepLabel } from "./charSearchResults";

function statusText(episode: CharEpisode, now: number, paused: boolean, route: CharRoute, searchNote: string): string {
  const percent = episode.percent == null ? "" : ` ${Math.floor(episode.percent)}%`;
  // Gemini needs the episode's scenes and nothing else, scanned or not.
  if (route === "gemini" && !BUSY.has(episode.status) && episode.status !== "error") {
    if (episodeUsable(episode, route)) {
      const text = episode.scenesFound != null ? `${episode.scenesFound} scenes, ${searchNote}` : searchNote;
      return text.charAt(0).toUpperCase() + text.slice(1);
    }
    if (!episode.interrupted) return paused ? "Waiting for its scenes (paused)" : "Waiting for its scenes";
  }
  switch (episode.status) {
    case "detecting":
    case "preparing":
    case "scanning":
    case "faces": {
      const elapsed = elapsedSeconds(episode, now);
      const resumed = episode.resumed ? "Resuming: " : "";
      return `${resumed}${stepLabel(episode)}${percent}${elapsed != null ? `, ${formatElapsed(elapsed)}` : ""}`;
    }
    case "ready": {
      if (episode.facesError) return episode.facesError;
      if (episode.interrupted && episode.facesDone === false) {
        return paused ? "Face check interrupted, resumes when you press Resume" : "Face check interrupted, will resume";
      }
      const parts = [episode.sceneCount != null ? `${episode.sceneCount} scenes` : "Ready"];
      const took = formatDuration(episode.scanSeconds);
      const where = deviceLabel(episode.scanDevice);
      if (took) parts.push(`scanned in ${took}${where ? ` ${where}` : ""}`);
      return parts.join(", ");
    }
    case "error":
      return episode.error || "The scan failed";
    default:
      if (episode.interrupted) return paused ? "Interrupted, resumes when you press Resume" : "Interrupted, will resume";
      return paused ? "Not scanned (paused)" : "Not scanned";
  }
}

const BUSY = new Set(["detecting", "preparing", "scanning", "faces"]);

/** The episode just removed, whose saved scan is still on disk. */
export type RemovedScan = { name: string; bytes: number };

/**
 * Its row stays at the top of the list until the user decides, with both
 * choices spelled out: delete the saved scan to free the space, or keep it
 * so adding the episode back needs no new scan. Either one hides the row.
 */
function RemovedScanRow({ scan, onDelete, onKeep }: { scan: RemovedScan; onDelete: () => void; onKeep: () => void }) {
  const size = formatBytes(scan.bytes) || "a little space";
  return (
    <div className="charsearch-episode charsearch-removed" role="status">
      <div className="charsearch-episode-copy">
        <strong title={scan.name}>
          <span className="charsearch-removed-tag">Removed</span>
          {scan.name}
        </strong>
        <span className="charsearch-episode-status">
          Its saved scan still uses {size}. Keep it to add the episode back without a new scan.
        </span>
        <div className="charsearch-removed-actions">
          <button
            type="button"
            className="conversion-pick-btn charsearch-removed-delete"
            aria-label={`Delete the saved scan of ${scan.name}`}
            onClick={onDelete}
          >
            <Trash2 size={13} /> Delete scan
          </button>
          <button
            type="button"
            className="conversion-pick-btn charsearch-removed-keep"
            aria-label={`Keep the saved scan of ${scan.name}`}
            onClick={onKeep}
          >
            Keep
          </button>
        </div>
      </div>
    </div>
  );
}

/**
 * The page's one episode list. Each row shows where its background scan is;
 * the tick says whether the open search covers the episode or, on the Gemini
 * route with no search open, whether the next search will send it.
 * News about one episode (its scan failed, it was removed and its saved scan
 * kept) sits on that episode's row, not in a banner over the page.
 */
export function EpisodeList({
  episodes,
  paused,
  route = "local",
  tickable,
  excluded,
  searchNote = () => "ready for Gemini",
  onAdd,
  onRemove,
  onRetry,
  onToggleIncluded,
  galleryEpisodeId = null,
  onBrowseHeads,
  now = Date.now(),
  removedScan = null,
  onDeleteScan,
  onKeepScan,
}: {
  episodes: CharEpisode[];
  paused: boolean;
  /** The page's route: it decides what "ready" means for an episode. */
  route?: CharRoute;
  /** Each row has a tick box. */
  tickable: boolean;
  excluded: Set<string>;
  /** Gemini route: where an episode with its scenes stands ("not searched yet"). */
  searchNote?: (episodeId: string) => string;
  onAdd: () => void;
  onRemove: (episodeId: string) => void;
  onRetry: (episodeId: string) => void;
  onToggleIncluded: (episodeId: string, included: boolean) => void;
  /** The episode whose heads are open in the middle column. */
  galleryEpisodeId?: string | null;
  /** Opens (or closes) the episode's head gallery. */
  onBrowseHeads?: (episodeId: string) => void;
  /** The clock for elapsed times (ms since 1970), ticking while work runs. */
  now?: number;
  /** The episode just removed, while its saved scan is offered for deletion. */
  removedScan?: RemovedScan | null;
  onDeleteScan?: () => void;
  onKeepScan?: () => void;
}) {
  const removedRow = removedScan && onDeleteScan && onKeepScan
    ? <RemovedScanRow scan={removedScan} onDelete={onDeleteScan} onKeep={onKeepScan} />
    : null;
  if (episodes.length === 0) {
    const empty = (
      <button type="button" className="interpolate-empty charsearch-empty-list" onClick={onAdd}>
        <FilePlus2 size={22} />
        <strong>Add the episodes to search</strong>
        <span>Drop episode files on the page, or click to browse. Each one is scanned in the background.</span>
      </button>
    );
    if (!removedRow) return empty;
    return (
      <div className="charsearch-episode-list">
        {removedRow}
        {empty}
      </div>
    );
  }
  return (
    <div className="charsearch-episode-list">
      {removedRow}
      <div role="list">
      {episodes.map((episode) => {
        const busy = BUSY.has(episode.status);
        // The face check is part of the local scan; Gemini does not use it.
        const facesFailed = route === "local" && episode.status === "ready" && Boolean(episode.facesError);
        const failed = episode.status === "error" || facesFailed;
        const usable = !busy && !failed && episodeUsable(episode, route);
        const included = !excluded.has(episode.id);
        const tag = episodeTag(episode.path);
        const showTag = !episode.name.toUpperCase().startsWith(tag.toUpperCase());
        return (
          <div
            key={episode.id}
            role="listitem"
            className={`charsearch-episode is-${usable ? "ready" : episode.status}${facesFailed ? " is-faces-failed" : ""}${tickable && !included ? " is-excluded" : ""}${galleryEpisodeId === episode.id ? " is-browsing" : ""}`}
          >
            {tickable && (
              <input
                type="checkbox"
                className="charsearch-episode-tick"
                checked={included}
                aria-label={`Include ${episode.name} in this search`}
                onChange={(event) => onToggleIncluded(episode.id, event.currentTarget.checked)}
              />
            )}
            <div className="charsearch-episode-copy">
              <strong title={episode.path}>
                {showTag && <span className="charsearch-episode-tag">{tag}</span>}
                {episode.name}
              </strong>
              <span className="charsearch-episode-status" title={episode.error ?? (facesFailed ? episode.facesError : null) ?? undefined}>
                {busy && <Loader2 size={12} className="audio-spin" aria-hidden="true" />}
                {usable && <Check size={12} aria-hidden="true" />}
                {failed && <AlertTriangle size={12} aria-hidden="true" />}
                {statusText(episode, now, paused, route, searchNote(episode.id))}
              </span>
              {busy && (
                <span className="audio-progress-track charsearch-episode-progress" aria-hidden="true">
                  <span className="audio-progress-fill" style={{ width: `${Math.max(2, episode.percent ?? 0)}%` }} />
                </span>
              )}
            </div>
            {episode.ready && onBrowseHeads && (
              <button
                type="button"
                className={`interpolate-remove charsearch-episode-heads${galleryEpisodeId === episode.id ? " is-active" : ""}`}
                aria-label={`Heads in ${episode.name}`}
                aria-pressed={galleryEpisodeId === episode.id}
                title={galleryEpisodeId === episode.id ? "Close the heads" : "Heads: pick reference pictures from this episode"}
                onClick={() => onBrowseHeads(episode.id)}
              >
                <ScanFace size={14} />
              </button>
            )}
            {failed && (
              <button
                type="button"
                className="interpolate-remove"
                aria-label={facesFailed ? `Check faces in ${episode.name} again` : `Scan ${episode.name} again`}
                title={facesFailed ? "Check faces again" : "Scan again"}
                onClick={() => onRetry(episode.id)}
              >
                <RotateCcw size={14} />
              </button>
            )}
            <button
              type="button"
              className="interpolate-remove"
              aria-label={`Remove ${episode.name}`}
              title={busy ? "Stop scanning and remove" : "Remove"}
              onClick={() => onRemove(episode.id)}
            >
              <Trash2 size={14} />
            </button>
          </div>
        );
      })}
      </div>
    </div>
  );
}
