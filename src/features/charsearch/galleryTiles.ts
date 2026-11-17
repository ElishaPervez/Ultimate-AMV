import type { GalleryHead, HeadGalleryData } from "../../types/charsearch";
import { formatSceneTime, JUNK_LABELS } from "./charSearchResults";

export type GallerySort = "scene" | "look";

/** One tile of the head gallery: a head, plus its score when listing similar heads. */
export type GalleryTile = { index: number; score?: number };

/** Hidden by default: junk (too small, unclear, cut off) or no face visible. */
export function isHiddenHead(head: GalleryHead): boolean {
  return head.junk.length > 0 || head.face === false;
}

/** Why a head is hidden, in the page's words ("" when it is shown). */
export function hiddenReason(head: GalleryHead): string {
  if (head.junk.length > 0) return head.junk.map((reason) => JUNK_LABELS[reason]).join(", ");
  return head.face === false ? "No face" : "";
}

export function hiddenCount(data: HeadGalleryData): number {
  return data.heads.reduce((count, head) => count + (isHiddenHead(head) ? 1 : 0), 0);
}

/**
 * The gallery's tiles: in scene order (as the episode plays), or "by look",
 * where similar-looking heads sit next to each other. "By look" is only an
 * order: there are no named people, so a mixed run of lookalikes cannot
 * pretend to be one character.
 */
export function galleryTiles(data: HeadGalleryData, sort: GallerySort, showHidden: boolean): GalleryTile[] {
  if (sort === "look") {
    const order = showHidden ? data.lookOrder.all : data.lookOrder.clean;
    return order.filter((index) => index >= 0 && index < data.heads.length).map((index) => ({ index }));
  }
  const tiles: GalleryTile[] = [];
  data.heads.forEach((head, index) => {
    if (showHidden || !isHiddenHead(head)) tiles.push({ index });
  });
  return tiles;
}

/** "Find similar": the clicked head first, then its closest heads in the
 * episode, closest first, each with its score (0.5 = the search's default
 * strictness). Hidden heads are left out unless they are shown. */
export function similarTiles(data: HeadGalleryData, index: number, showHidden: boolean): GalleryTile[] {
  const near = data.similar[index] ?? [];
  const scores = data.similarScores[index] ?? [];
  const tiles: GalleryTile[] = [{ index }];
  near.forEach((other, n) => {
    const head = data.heads[other];
    if (head && (showHidden || !isHiddenHead(head))) tiles.push({ index: other, score: scores[n] });
  });
  return tiles;
}

/** A head's id for selection; stable across sorts. */
export function headId(index: number): string {
  return String(index);
}

/** "Scene 12 · 4:05": where a head is, as the user sees it in the episode. */
export function headPlace(head: GalleryHead): string {
  return `Scene ${head.scene + 1} · ${formatSceneTime(head.time)}`;
}
