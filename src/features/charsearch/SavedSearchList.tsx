import { convertFileSrc } from "@tauri-apps/api/core";
import { AlertTriangle, Loader2, Pause, Search, TextSearch, Trash2 } from "lucide-react";
import { isGeminiSearch, type CharSavedSearch } from "../../types/charsearch";

/** Saved searches, newest first. Opening one replays its saved scores; one
 * that is running is only shown. A search whose last run failed shows why,
 * so its cards can be fixed. */
export function SavedSearchList({
  searches,
  shownSearchId,
  runningSearchId = null,
  heldSearchIds = [],
  shownMatches,
  onOpen,
  onDelete,
}: {
  searches: CharSavedSearch[];
  shownSearchId: string | null;
  /** The Gemini search still at work, shown or not. */
  runningSearchId?: string | null;
  /** Searches that do nothing until the queue is resumed. */
  heldSearchIds?: string[];
  shownMatches: number | null;
  onOpen: (searchId: string) => void;
  onDelete: (searchId: string) => void;
}) {
  if (searches.length === 0) {
    return (
      <div className="charsearch-list-empty">
        <Search size={20} aria-hidden="true" />
        <span>Searches you run are kept here. Paste a picture of a character under Characters to start one.</span>
      </div>
    );
  }
  return (
    <div className="charsearch-search-list" role="list">
      {searches.map((search) => {
        const shown = search.id === shownSearchId;
        const gemini = isGeminiSearch(search);
        const queries = gemini ? search.queries?.length ?? 0 : 0;
        const asked = search.characters.length + queries;
        const words = gemini && search.characters.length === 0;
        const thumb = words ? undefined : search.characters[0]?.references[0];
        const pictures = search.characters[0]?.references.length ?? 0;
        const what = gemini
          ? `Gemini, ${asked} question${asked === 1 ? "" : "s"}`
          : search.characters.length > 1
            ? `${search.characters.length} characters`
            : `${pictures} picture${pictures === 1 ? "" : "s"}`;
        return (
          <div key={search.id} role="listitem" className={`charsearch-search${shown ? " is-active" : ""}`}>
            <button
              type="button"
              className="charsearch-search-open"
              aria-pressed={shown}
              onClick={() => onOpen(search.id)}
            >
              <span className="charsearch-search-thumb">
                {thumb && <img src={convertFileSrc(thumb)} alt="" />}
                {words && <TextSearch size={16} aria-hidden="true" />}
              </span>
              <span className="charsearch-search-copy">
                <strong>{search.name}</strong>
                {search.error ? (
                  <span className="charsearch-search-failed" title={search.error}>
                    <AlertTriangle size={12} aria-hidden="true" />
                    {gemini ? "Stopped" : "Did not run"}: {search.error}
                  </span>
                ) : (
                  <span>
                    {heldSearchIds.includes(search.id) ? (
                      <span className="charsearch-search-running">
                        <Pause size={12} aria-hidden="true" />
                        Paused.{" "}
                      </span>
                    ) : search.id === runningSearchId && (
                      <span className="charsearch-search-running">
                        <Loader2 size={12} className="audio-spin" aria-hidden="true" />
                        Running.{" "}
                      </span>
                    )}
                    {shown && shownMatches != null
                      ? `${gemini ? "Gemini, " : ""}${shownMatches} scene${shownMatches === 1 ? "" : "s"} shown`
                      : what}
                    {search.excludedEpisodes.length > 0 ? ", some episodes left out" : ""}
                  </span>
                )}
              </span>
            </button>
            <button
              type="button"
              className="interpolate-remove"
              aria-label={`Delete the search ${search.name}`}
              title="Delete search"
              onClick={() => onDelete(search.id)}
            >
              <Trash2 size={14} />
            </button>
          </div>
        );
      })}
    </div>
  );
}
