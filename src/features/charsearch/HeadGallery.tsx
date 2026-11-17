import React from "react";
import { Virtuoso } from "react-virtuoso";
import { ArrowLeft, CheckCircle2, ChevronDown, Circle, Loader2, RotateCcw, X } from "lucide-react";
import type { SelectionModifiers } from "../../lib/gridSelection";
import type { CharCharacter, GalleryHead, HeadGalleryData } from "../../types/charsearch";
import { ClipPreviewScroller } from "../clips/ClipPreviewScroller";
import { MAX_CHARACTERS, MAX_PICTURES } from "./CharacterCards";
import { formatSceneTime } from "./charSearchResults";
import { hiddenReason, headId, headPlace, type GallerySort, type GalleryTile } from "./galleryTiles";
import { headThumb } from "./headThumbs";

const TILE_MIN = 88;
const TILE_GAP = 8;
const VIRTUOSO_COMPONENTS = { Scroller: ClipPreviewScroller };
const VIRTUOSO_STYLE = { height: "100%" };

/** One head, cut from its still when the tile first renders (the grid only
 * renders the rows in view, so off-screen heads are never cut). */
const HeadTile = React.memo(function HeadTile({
  head,
  still,
  index,
  score,
  selected,
  focused,
  onClick,
  onToggle,
}: {
  head: GalleryHead;
  still: string;
  index: number;
  score?: number;
  selected: boolean;
  focused: boolean;
  onClick: (index: number, modifiers: SelectionModifiers) => void;
  onToggle: (index: number) => void;
}) {
  const canvasRef = React.useRef<HTMLCanvasElement>(null);
  const [state, setState] = React.useState<"loading" | "ready" | "failed">("loading");
  const crop = head.cropBox ?? head.box;
  React.useEffect(() => {
    let live = true;
    if (!crop) {
      setState("failed");
      return undefined;
    }
    setState("loading");
    headThumb(still, crop)
      .then((bitmap) => {
        const canvas = canvasRef.current;
        if (!live || !canvas) return;
        canvas.width = bitmap.width;
        canvas.height = bitmap.height;
        canvas.getContext("2d")?.drawImage(bitmap, 0, 0);
        setState("ready");
      })
      .catch(() => live && setState("failed"));
    return () => {
      live = false;
    };
    // The crop is fixed per head; joining it keeps the effect from rerunning on new arrays.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [still, crop?.join(",")]);
  const reason = hiddenReason(head);
  const place = headPlace(head);
  return (
    <div className={`charsearch-headtile${selected ? " is-selected" : ""}${focused ? " is-focused" : ""}${reason ? " is-hidden" : ""}`}>
      <button
        type="button"
        className="charsearch-headtile-face"
        title={`${place}${reason ? `, ${reason}` : ""}. Click to see it in its scene; Ctrl or Shift to select`}
        aria-label={`Head, ${place}${reason ? `, ${reason}` : ""}`}
        aria-pressed={selected}
        onClick={(event) => onClick(index, { ctrl: event.ctrlKey || event.metaKey, shift: event.shiftKey })}
      >
        <canvas ref={canvasRef} className={state === "ready" ? "is-ready" : ""} aria-hidden="true" />
        {state === "failed" && <span className="charsearch-headtile-missing">No picture</span>}
        {reason && <span className={`charsearch-headtile-reason${head.face === false && head.junk.length === 0 ? " is-noface" : ""}`}>{reason}</span>}
        {score != null && <span className="charsearch-headtile-score">{score.toFixed(2)}</span>}
      </button>
      <button
        type="button"
        className={`clip-corner-select charsearch-headtile-select${selected ? " is-selected" : ""}`}
        aria-label={selected ? "Deselect head" : "Select head"}
        onClick={() => onToggle(index)}
      >
        {selected ? <CheckCircle2 size={16} strokeWidth={2.5} /> : <Circle size={16} strokeWidth={2.5} />}
      </button>
    </div>
  );
});

function useColumns() {
  const ref = React.useRef<HTMLDivElement>(null);
  const [columns, setColumns] = React.useState(5);
  React.useLayoutEffect(() => {
    const node = ref.current;
    if (!node) return undefined;
    const measure = () => {
      const width = node.clientWidth - 8; // the scroller's right gutter
      setColumns(Math.max(2, Math.floor((width + TILE_GAP) / (TILE_MIN + TILE_GAP))));
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return { ref, columns };
}

/** "Add to <card>" for the selected heads: a small menu of the cards. */
function AddToMenu({
  cards,
  disabled,
  count,
  onAdd,
}: {
  cards: CharCharacter[];
  disabled: boolean;
  count: number;
  onAdd: (cardId: string) => void;
}) {
  const [open, setOpen] = React.useState(false);
  const ref = React.useRef<HTMLDivElement>(null);
  React.useEffect(() => {
    if (!open) return undefined;
    const close = (event: MouseEvent) => {
      if (!ref.current?.contains(event.target as Node)) setOpen(false);
    };
    window.addEventListener("mousedown", close);
    return () => window.removeEventListener("mousedown", close);
  }, [open]);
  if (cards.length === 0) return null;
  return (
    <div className="charsearch-addto" ref={ref}>
      <button type="button" className="conversion-pick-btn" disabled={disabled} aria-expanded={open} onClick={() => setOpen(!open)}>
        Add to <ChevronDown size={13} />
      </button>
      {open && (
        <div className="charsearch-head-menu charsearch-addto-menu" role="menu">
          {cards.map((card, n) => {
            const name = card.name.trim() || `Character ${n + 1}`;
            const room = MAX_PICTURES - card.references.length;
            return (
              <button
                key={card.id}
                type="button"
                role="menuitem"
                disabled={room <= 0}
                title={room <= 0 ? `${name} already has ${MAX_PICTURES} pictures` : room < count ? `Only ${room} more fit on ${name}` : undefined}
                onClick={() => {
                  setOpen(false);
                  onAdd(card.id);
                }}
              >
                {name}
                <span className="charsearch-addto-room">{card.references.length}/{MAX_PICTURES}</span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

/**
 * The head gallery of one episode, in the found-scenes column: every head the
 * scan found, cut from its saved still as it scrolls into view. Click shows a
 * head in its scene on the right; Ctrl, Shift and the corner circle select,
 * as on the scene grid. Selected heads become pictures on a new or existing
 * character card, exactly like "Add to card" in the scene preview.
 */
export function HeadGallery({
  episodeTag,
  data,
  loading,
  error,
  tiles,
  sort,
  showHidden,
  hiddenTotal,
  similarTo,
  selected,
  focusIndex,
  cards,
  busy,
  onSort,
  onShowHidden,
  onBackFromSimilar,
  onClose,
  onRetry,
  onTileClick,
  onToggle,
  onClearSelection,
  onNewCard,
  onAddTo,
}: {
  episodeTag: string;
  data: HeadGalleryData | null;
  loading: boolean;
  error: string | null;
  tiles: GalleryTile[];
  sort: GallerySort;
  showHidden: boolean;
  hiddenTotal: number;
  /** The head whose similar heads are listed, or null for the whole episode. */
  similarTo: number | null;
  selected: Set<string>;
  focusIndex: number | null;
  cards: CharCharacter[];
  /** Pictures are being saved to a card. */
  busy: boolean;
  onSort: (sort: GallerySort) => void;
  onShowHidden: (show: boolean) => void;
  onBackFromSimilar: () => void;
  onClose: () => void;
  /** Read the heads again after a failed or timed-out attempt. */
  onRetry: () => void;
  onTileClick: (index: number, modifiers: SelectionModifiers) => void;
  onToggle: (index: number) => void;
  onClearSelection: () => void;
  onNewCard: () => void;
  onAddTo: (cardId: string) => void;
}) {
  const { ref, columns } = useColumns();
  const rows = React.useMemo(() => {
    const out: GalleryTile[][] = [];
    for (let i = 0; i < tiles.length; i += columns) out.push(tiles.slice(i, i + columns));
    return out;
  }, [tiles, columns]);
  const clickRef = React.useRef(onTileClick);
  const toggleRef = React.useRef(onToggle);
  clickRef.current = onTileClick;
  toggleRef.current = onToggle;
  const click = React.useCallback((index: number, modifiers: SelectionModifiers) => clickRef.current(index, modifiers), []);
  const toggle = React.useCallback((index: number) => toggleRef.current(index), []);

  const count = selected.size;
  const shownCount = data ? tiles.length - (similarTo != null ? 1 : 0) : 0;
  const tooMany = count > MAX_PICTURES;
  const similarHead = data && similarTo != null ? data.heads[similarTo] : null;
  let title: string;
  let subline: string;
  if (similarHead) {
    title = `Looks like the head at ${formatSceneTime(similarHead.time)}`;
    subline = `${shownCount} closest heads in ${episodeTag}, closest first. The number is how close, on the strictness scale.`;
  } else {
    title = `Heads in ${episodeTag}`;
    subline = data
      ? `${tiles.length} heads${!showHidden && hiddenTotal > 0 ? `, ${hiddenTotal} hidden (too small, unclear, cut off or no face)` : ""}${data.facesDone ? "" : ". Faces not checked yet, so backs of heads are still shown"}`
      : "";
  }

  return (
    <main className="charsearch-results charsearch-gallery" aria-label="Heads in this episode">
      <div className="charsearch-results-bar">
        {similarHead && (
          <button type="button" className="conversion-pick-btn" onClick={onBackFromSimilar} title="Back to every head">
            <ArrowLeft size={14} /> All heads
          </button>
        )}
        <div className="charsearch-results-title">
          <strong>{title}</strong>
          <span>{loading ? "Reading the heads this episode's scan found" : subline}</span>
        </div>
        <button type="button" className="interpolate-remove" aria-label="Close the heads and show found scenes" title="Back to found scenes" onClick={onClose}>
          <X size={14} />
        </button>
      </div>
      {data && (
        <div className="charsearch-gallery-tools">
          {!similarHead && (
            <div className="conversion-segment charsearch-gallery-sort" role="radiogroup" aria-label="Order">
              <button type="button" role="radio" aria-checked={sort === "scene"} className={sort === "scene" ? "is-active" : ""} onClick={() => onSort("scene")}>
                Scene order
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={sort === "look"}
                className={sort === "look" ? "is-active" : ""}
                title="Puts similar-looking heads next to each other. Lookalike characters can still sit side by side."
                onClick={() => onSort("look")}
              >
                By look
              </button>
            </div>
          )}
          {hiddenTotal > 0 && (
            <label className="charsearch-heads-hidden">
              <input type="checkbox" checked={showHidden} onChange={(event) => onShowHidden(event.currentTarget.checked)} />
              Show hidden ({hiddenTotal})
            </label>
          )}
          <div className="charsearch-gallery-selection" aria-live="polite">
            {count > 0 && (
              <>
                <span className={tooMany ? "is-over" : ""}>
                  {tooMany ? `${count} selected, a card holds ${MAX_PICTURES}` : `${count} selected`}
                </span>
                <button
                  type="button"
                  className="conversion-pick-btn"
                  disabled={busy || tooMany || cards.length >= MAX_CHARACTERS}
                  title={cards.length >= MAX_CHARACTERS ? `A search holds ${MAX_CHARACTERS} characters` : undefined}
                  onClick={onNewCard}
                >
                  {busy ? <Loader2 size={13} className="audio-spin" aria-hidden="true" /> : null}
                  New card
                </button>
                <AddToMenu cards={cards} disabled={busy} count={count} onAdd={onAddTo} />
                <button type="button" className="conversion-pick-btn" onClick={onClearSelection}>
                  Clear
                </button>
              </>
            )}
          </div>
        </div>
      )}
      {error && (
        <div className="interpolate-result is-error charsearch-gallery-error">
          <span>{error}</span>
          {!loading && (
            <button type="button" className="conversion-pick-btn" onClick={onRetry}>
              <RotateCcw size={13} aria-hidden="true" /> Retry
            </button>
          )}
        </div>
      )}
      <div className="charsearch-grid-stage" ref={ref}>
        {data && tiles.length > 0 ? (
          <Virtuoso
            // A different list (order, hidden heads, similar heads) starts at the top.
            key={`${similarTo ?? "all"}-${sort}-${showHidden ? 1 : 0}`}
            data={rows}
            style={VIRTUOSO_STYLE}
            components={VIRTUOSO_COMPONENTS}
            computeItemKey={(index, row) => `${columns}-${index}-${row[0]?.index ?? ""}`}
            increaseViewportBy={300}
            itemContent={(_index, row) => (
              <div className="charsearch-headrow" style={{ "--head-cols": columns } as React.CSSProperties}>
                {row.map((tile, n) => {
                  const head = data.heads[tile.index];
                  return (
                    <HeadTile
                      key={`${tile.index}-${n}`}
                      head={head}
                      still={data.stills[head.still] ?? ""}
                      index={tile.index}
                      score={tile.score}
                      selected={selected.has(headId(tile.index))}
                      focused={focusIndex === tile.index}
                      onClick={click}
                      onToggle={toggle}
                    />
                  );
                })}
              </div>
            )}
          />
        ) : (
          <div className="charsearch-grid-empty">
            {loading ? (
              <span><Loader2 size={16} className="audio-spin" aria-hidden="true" /> Reading heads</span>
            ) : data ? (
              <span>{hiddenTotal > 0 ? "Every head here is hidden. Turn on Show hidden to see them." : "The scan found no heads in this episode."}</span>
            ) : (
              <span>{error ? "The heads could not be read." : ""}</span>
            )}
          </div>
        )}
      </div>
    </main>
  );
}
