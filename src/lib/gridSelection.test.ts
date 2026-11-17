import { applySelectionClick, toggleOne, type GridSelection } from "./gridSelection";

const ids = ["a", "b", "c", "d", "e"];
const none: GridSelection = { selected: new Set(), anchor: null };
const plain = { ctrl: false, shift: false };
const ctrl = { ctrl: true, shift: false };
const shift = { ctrl: false, shift: true };
const both = { ctrl: true, shift: true };

function picked(state: GridSelection | null): string[] {
  return state ? [...state.selected].sort() : [];
}

describe("applySelectionClick", () => {
  it("leaves a plain click to the caller", () => {
    expect(applySelectionClick(none, ids, "b", plain)).toBeNull();
  });

  it("Ctrl toggles one scene and moves the anchor", () => {
    const one = applySelectionClick(none, ids, "b", ctrl)!;
    expect(picked(one)).toEqual(["b"]);
    expect(one.anchor).toBe("b");
    const two = applySelectionClick(one, ids, "d", ctrl)!;
    expect(picked(two)).toEqual(["b", "d"]);
    expect(picked(applySelectionClick(two, ids, "b", ctrl))).toEqual(["d"]);
  });

  it("Shift selects the range from the anchor, replacing the selection", () => {
    const start = applySelectionClick(none, ids, "e", ctrl)!;
    const anchored = applySelectionClick(start, ids, "b", ctrl)!;
    const range = applySelectionClick(anchored, ids, "d", shift)!;
    expect(picked(range)).toEqual(["b", "c", "d"]);
    expect(range.anchor).toBe("d");
    const backwards = applySelectionClick(range, ids, "a", shift)!;
    expect(picked(backwards)).toEqual(["a", "b", "c", "d"]);
  });

  it("Shift with nothing clicked before selects just that scene", () => {
    const state = applySelectionClick(none, ids, "c", shift)!;
    expect(picked(state)).toEqual(["c"]);
    expect(state.anchor).toBe("c");
  });

  it("Ctrl+Shift adds the range to what is already selected", () => {
    let state = applySelectionClick(none, ids, "a", ctrl)!;
    state = applySelectionClick(state, ids, "c", ctrl)!;
    state = applySelectionClick(state, ids, "e", both)!;
    expect(picked(state)).toEqual(["a", "c", "d", "e"]);
  });

  it("ignores a range to a scene that is no longer shown", () => {
    const state = applySelectionClick(none, ids, "b", ctrl)!;
    expect(applySelectionClick(state, ids, "zz", shift)).toBe(state);
  });

  it("toggleOne is the corner checkbox", () => {
    const on = toggleOne(none, "c");
    expect(picked(on)).toEqual(["c"]);
    expect(picked(toggleOne(on, "c"))).toEqual([]);
  });
});
