import type { GalleryHead, HeadGalleryData } from "../../types/charsearch";
import { galleryTiles, hiddenCount, hiddenReason, headPlace, similarTiles } from "./galleryTiles";

function head(scene: number, extra: Partial<GalleryHead> = {}): GalleryHead {
  return {
    scene, clipId: String(scene), frame: 0, cutout: 0, still: 0, time: scene * 10 + 65,
    box: [10, 10, 50, 50], cropBox: [5, 5, 55, 55], size: [160, 120], confidence: 0.9, junk: [], face: true, ...extra,
  };
}

// Heads 0 and 2 look alike, head 1 is someone else, head 3 is junk, head 4 shows no face.
const DATA: HeadGalleryData = {
  episodeId: "ep-a",
  facesDone: true,
  stills: ["C:\\cache\\a.jpg"],
  heads: [head(0), head(1), head(2), head(3, { junk: ["small", "unsure"] }), head(4, { face: false })],
  lookOrder: { clean: [0, 2, 1], all: [0, 2, 4, 1, 3] },
  similar: [[2, 4, 1, 3], [3, 0, 2, 4], [0, 4, 1, 3], [1, 0, 2, 4], [2, 0, 1, 3]],
  similarScores: [[0.92, 0.7, 0.3, 0.1], [0.4, 0.3, 0.2, 0.1], [0.92, 0.6, 0.3, 0.1], [0.4, 0.3, 0.2, 0.1], [0.7, 0.6, 0.2, 0.1]],
};

describe("head gallery tiles", () => {
  it("lists shown heads in scene order and hides junk and no-face heads by default", () => {
    expect(galleryTiles(DATA, "scene", false).map((tile) => tile.index)).toEqual([0, 1, 2]);
    expect(galleryTiles(DATA, "scene", true).map((tile) => tile.index)).toEqual([0, 1, 2, 3, 4]);
    expect(hiddenCount(DATA)).toBe(2);
    expect(hiddenReason(DATA.heads[3])).toBe("too small, unclear");
    expect(hiddenReason(DATA.heads[4])).toBe("No face");
    expect(hiddenReason(DATA.heads[0])).toBe("");
  });

  it("orders by look with the saved order, which has no groups or names", () => {
    expect(galleryTiles(DATA, "look", false).map((tile) => tile.index)).toEqual([0, 2, 1]);
    expect(galleryTiles(DATA, "look", true).map((tile) => tile.index)).toEqual([0, 2, 4, 1, 3]);
  });

  it("lists similar heads closest first after the clicked head, with their scores", () => {
    expect(similarTiles(DATA, 0, false)).toEqual([{ index: 0 }, { index: 2, score: 0.92 }, { index: 1, score: 0.3 }]);
    expect(similarTiles(DATA, 0, true).map((tile) => tile.index)).toEqual([0, 2, 4, 1, 3]);
  });

  it("says where a head is in the episode", () => {
    expect(headPlace(DATA.heads[2])).toBe("Scene 3 · 1:25");
  });
});
