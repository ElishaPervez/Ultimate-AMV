import { convertFileSrc } from "@tauri-apps/api/core";
import { MousePointerClick, Search } from "lucide-react";
import type { GalleryHead } from "../../types/charsearch";
import { hiddenReason, headPlace } from "./galleryTiles";

/**
 * The right-hand pane while the head gallery is open: the clicked head shown
 * in its whole still (so a crop that is hard to read can be judged in
 * context), where it is in the episode, and "Find similar".
 */
export function HeadPreviewPane({
  head,
  still,
  episodeTag,
  selected,
  similarOpen,
  onFindSimilar,
  onToggleSelect,
}: {
  head: GalleryHead | null;
  still: string | null;
  episodeTag: string;
  selected: boolean;
  /** The grid already lists the heads similar to this one. */
  similarOpen: boolean;
  onFindSimilar: () => void;
  onToggleSelect: () => void;
}) {
  if (!head || !still) {
    return (
      <section className="charsearch-preview" aria-label="Head preview">
        <div className="scene-viewer-stage charsearch-preview-empty">
          <MousePointerClick size={22} aria-hidden="true" />
          <span>Click a head to see it in its scene.</span>
        </div>
      </section>
    );
  }
  const reason = hiddenReason(head);
  const box = head.box && head.size
    ? {
        left: `${(head.box[0] / head.size[0]) * 100}%`,
        top: `${(head.box[1] / head.size[1]) * 100}%`,
        width: `${((head.box[2] - head.box[0]) / head.size[0]) * 100}%`,
        height: `${((head.box[3] - head.box[1]) / head.size[1]) * 100}%`,
      }
    : null;
  return (
    <section className="charsearch-preview" aria-label="Head preview">
      <figure className="charsearch-heads-still charsearch-headpreview-still">
        <img src={convertFileSrc(still)} alt="" draggable={false} />
        {box && <span className={`charsearch-head-box is-static${head.face === false && head.junk.length === 0 ? " is-noface" : ""}`} style={box} aria-hidden="true" />}
      </figure>
      <div className="charsearch-preview-facts">
        <h3>
          {episodeTag} · {headPlace(head)}
        </h3>
        {reason && (
          <p className="charsearch-headpreview-note">
            {head.junk.length > 0
              ? `Hidden: ${reason}. "Only these characters" does not count heads like this.`
              : "No face visible. Back views tend to pull in wrong matches; use one only if the face shots miss this character."}
          </p>
        )}
        <div className="charsearch-headpreview-actions">
          <button type="button" className="conversion-pick-btn" disabled={similarOpen} onClick={onFindSimilar}>
            <Search size={14} /> Find similar
          </button>
          <button type="button" className="conversion-pick-btn" aria-pressed={selected} onClick={onToggleSelect}>
            {selected ? "Deselect" : "Select"}
          </button>
        </div>
      </div>
    </section>
  );
}
