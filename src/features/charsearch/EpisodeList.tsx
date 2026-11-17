import { AlertTriangle, Check, FilePlus2, Loader2, RotateCcw, ScanFace, Trash2 } from "lucide-react";
import { episodeTag } from "../../lib/episode";
import type { CharEpisode } from "../../types/charsearch";
import { deviceLabel, elapsedSeconds, formatDuration, formatElapsed, stepLabel } from "./charSearchResults";

function statusText(episode: CharEpisode, now: number, paused: boolean): string {
  const percent = episode.percent == null ? "" : ` ${Math.floor(episode.percent)}%`;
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

/**
 * The page's one episode list. Each row shows where its background scan is;
 * with a search open, the tick says whether that search covers the episode.
 */
export function EpisodeList({
  episodes,
  paused,
  searchOpen,
  excluded,
  onAdd,
  onRemove,
  onRetry,
  onToggleIncluded,
  galleryEpisodeId = null,
  onBrowseHeads,
  now = Date.now(),
}: {
  episodes: CharEpisode[];
  paused: boolean;
  searchOpen: boolean;
  excluded: Set<string>;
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
}) {
  if (episodes.length === 0) {
    return (
      <button type="button" className="interpolate-empty charsearch-empty-list" onClick={onAdd}>
        <FilePlus2 size={22} />
        <strong>Add the episodes to search</strong>
        <span>Drop episode files on the page, or click to browse. Each one is scanned in the background.</span>
      </button>
    );
  }
  return (
    <div className="charsearch-episode-list" role="list">
      {episodes.map((episode) => {
        const busy = BUSY.has(episode.status);
        const facesFailed = episode.status === "ready" && Boolean(episode.facesError);
        const failed = episode.status === "error" || facesFailed;
        const included = !excluded.has(episode.id);
        const tag = episodeTag(episode.path);
        const showTag = !episode.name.toUpperCase().startsWith(tag.toUpperCase());
        return (
          <div
            key={episode.id}
            role="listitem"
            className={`charsearch-episode is-${episode.status}${facesFailed ? " is-faces-failed" : ""}${searchOpen && !included ? " is-excluded" : ""}${galleryEpisodeId === episode.id ? " is-browsing" : ""}`}
          >
            {searchOpen && (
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
              <span className="charsearch-episode-status" title={episode.error ?? episode.facesError ?? undefined}>
                {busy && <Loader2 size={12} className="audio-spin" aria-hidden="true" />}
                {episode.status === "ready" && !facesFailed && <Check size={12} aria-hidden="true" />}
                {failed && <AlertTriangle size={12} aria-hidden="true" />}
                {statusText(episode, now, paused)}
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
  );
}
