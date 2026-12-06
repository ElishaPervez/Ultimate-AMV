import React from "react";
import { Virtuoso } from "react-virtuoso";
import { ClipPreviewScroller } from "../clips/ClipPreviewScroller";
import { ClipPreviewTile, sameTileProps } from "../clips/ClipPreviewTile";
import type { SelectionModifiers } from "../../lib/gridSelection";
import type { ClipPreviewItem } from "../../types/clip";
import type { SceneResult } from "./charSearchResults";
import { sceneItem, stillSrc } from "./sceneItem";

/** How many found scenes a row can hold (the page's "Per row" choice). */
export const MIN_PER_ROW = 2;
export const MAX_PER_ROW = 6;
export const DEFAULT_PER_ROW = 3;

const Tile = React.memo(ClipPreviewTile, sameTileProps);
const VIRTUOSO_COMPONENTS = { Scroller: ClipPreviewScroller };
const VIRTUOSO_STYLE = { height: "100%" };

/**
 * Found scenes in Scene Splitter's tiles, `columns` to a row. Each tile shows
 * the still the scan saved (nothing is rendered for it). A plain click
 * previews the scene; Ctrl, Shift and the corner circle select, as in Scene
 * Splitter.
 */
export function ResultsGrid({
  results,
  columns = DEFAULT_PER_ROW,
  labels,
  episodePaths,
  selected,
  previewKey,
  onTileClick,
  onToggle,
}: {
  results: SceneResult[];
  /** Scenes per row. */
  columns?: number;
  /** Per scene: which included characters it matched ("Kaguya 0.72 · Miyuki 0.61"). */
  labels: Map<string, string>;
  episodePaths: Map<string, string>;
  selected: Set<string>;
  previewKey: string | null;
  onTileClick: (result: SceneResult, modifiers: SelectionModifiers) => void;
  onToggle: (result: SceneResult) => void;
}) {
  // Keep each tile's item object stable while its scene is unchanged, so the
  // memoised tiles do not redraw when other scenes arrive.
  type Entry = { result: SceneResult; item: ClipPreviewItem; label: string | undefined };
  const itemCache = React.useRef(new Map<string, Entry>());
  const items = React.useMemo(() => {
    const next = new Map<string, Entry>();
    for (const result of results) {
      const cached = itemCache.current.get(result.key);
      const path = episodePaths.get(result.episodeId) ?? "";
      const label = labels.get(result.key);
      if (cached && cached.result.score === result.score && cached.item.path === path && cached.label === label) {
        next.set(result.key, { result, item: cached.item, label });
      } else {
        next.set(result.key, { result, item: sceneItem(result, path, label), label });
      }
    }
    itemCache.current = next;
    return next;
  }, [results, labels, episodePaths]);

  const rows = React.useMemo(() => {
    const out: SceneResult[][] = [];
    for (let i = 0; i < results.length; i += columns) out.push(results.slice(i, i + columns));
    return out;
  }, [results, columns]);

  // The tiles call these through refs, as in Scene Splitter (their props
  // comparison skips the click handlers).
  const clickRef = React.useRef(onTileClick);
  const toggleRef = React.useRef(onToggle);
  clickRef.current = onTileClick;
  toggleRef.current = onToggle;

  return (
    <Virtuoso
      data={rows}
      style={VIRTUOSO_STYLE}
      components={VIRTUOSO_COMPONENTS}
      computeItemKey={(index, row) => `row-${columns}-${index}-${row[0]?.key ?? ""}`}
      increaseViewportBy={400}
      itemContent={(_index, row) => (
        <div className="clip-preview-grid-row" style={{ "--clip-cols": columns } as React.CSSProperties}>
          {row.map((result) => {
            const entry = items.get(result.key);
            if (!entry) return null;
            return (
              <div
                key={result.key}
                className={`charsearch-tile${previewKey === result.key ? " is-previewing" : ""}`}
              >
                <Tile
                  clip={entry.item}
                  selected={selected.has(result.key)}
                  mergeMode={false}
                  mergePosition={null}
                  paused
                  playable={false}
                  activationEpoch={0}
                  clipHoverPreview
                  featherweightEnabled={false}
                  posterSrc={stillSrc(result)}
                  onClick={(modifiers) => clickRef.current(result, modifiers)}
                  onToggleSelect={() => toggleRef.current(result)}
                />
              </div>
            );
          })}
          {row.length < columns && Array.from({ length: columns - row.length }, (_, n) => <span key={`gap-${n}`} />)}
        </div>
      )}
    />
  );
}
