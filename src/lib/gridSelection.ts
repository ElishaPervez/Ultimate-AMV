/**
 * Scene grid selection with modifier clicks, shared by Scene Splitter and
 * Character Search so both behave the same:
 * - Ctrl+click toggles one scene;
 * - Shift+click selects the range from the last clicked scene (replacing the
 *   selection);
 * - Ctrl+Shift+click adds that range to the selection;
 * - with no earlier click to range from, Shift selects just the clicked scene.
 * A plain click is not a selection click (it opens the scene), so it returns
 * null and the caller decides.
 */
export type SelectionModifiers = { ctrl: boolean; shift: boolean };

export type GridSelection = {
  selected: Set<string>;
  /** The scene a Shift range starts from: the last one clicked with a modifier. */
  anchor: string | null;
};

function selectOne(state: GridSelection, id: string): GridSelection {
  const selected = new Set(state.selected);
  selected.add(id);
  return { selected, anchor: id };
}

export function toggleOne(state: GridSelection, id: string): GridSelection {
  const selected = new Set(state.selected);
  if (selected.has(id)) selected.delete(id);
  else selected.add(id);
  return { selected, anchor: id };
}

function selectRange(state: GridSelection, orderedIds: string[], fromId: string, toId: string, add: boolean): GridSelection {
  const fromIndex = orderedIds.indexOf(fromId);
  const toIndex = orderedIds.indexOf(toId);
  if (fromIndex === -1 || toIndex === -1) return state;
  const selected = add ? new Set(state.selected) : new Set<string>();
  for (let i = Math.min(fromIndex, toIndex); i <= Math.max(fromIndex, toIndex); i++) {
    selected.add(orderedIds[i]);
  }
  return { selected, anchor: toId };
}

export function applySelectionClick(
  state: GridSelection,
  orderedIds: string[],
  clickedId: string,
  modifiers: SelectionModifiers,
): GridSelection | null {
  if (modifiers.ctrl && modifiers.shift) {
    return state.anchor
      ? selectRange(state, orderedIds, state.anchor, clickedId, true)
      : selectOne(state, clickedId);
  }
  if (modifiers.ctrl) return toggleOne(state, clickedId);
  if (modifiers.shift) {
    return state.anchor
      ? selectRange(state, orderedIds, state.anchor, clickedId, false)
      : selectOne(state, clickedId);
  }
  return null;
}
