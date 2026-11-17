import fixture from "../../backend/tests/fixtures/preview_ranges.json";
import { previewClipRange } from "./sceneRange";

describe("previewClipRange", () => {
  it("gives the same windows as the character search scan (shared cases)", () => {
    expect(fixture.cases.length).toBeGreaterThanOrEqual(8);
    for (const item of fixture.cases) {
      const range = previewClipRange(item.start, item.end, item.fps, item.index);
      expect(range.start).toBeCloseTo(item.expected[0], 5);
      expect(range.end).toBeCloseTo(item.expected[1], 5);
    }
  });
});
