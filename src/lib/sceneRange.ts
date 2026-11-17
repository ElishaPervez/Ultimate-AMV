/**
 * A scene's preview window: its raw start and end moved a few frames inward,
 * because a detected scene start sits on the last frame of the previous scene
 * (see docs/agent/CLAUDE-NOTES.md, scene boundary semantics). Previews use this
 * window; exports use the raw times.
 *
 * Character search computes the same window in Python
 * (backend/amv_charsearch/scenes.py) to choose the stills it scans; both
 * versions are checked against backend/tests/fixtures/preview_ranges.json.
 */
export function previewClipRange(start: number, end: number, fps: number, index: number): { start: number; end: number } {
  const duration = Math.max(0, end - start);
  if (duration <= 0.2) return { start, end };

  const safeFps = Number.isFinite(fps) && fps > 0 ? fps : 24;
  const startFramePad = Math.min(0.16, Math.max(0.08, 3 / safeFps));
  const endFramePad = Math.min(0.22, Math.max(0.12, 5 / safeFps));
  const maxTotalPad = Math.max(0, duration - 0.2);
  const startPad = index === 0 || start <= 0 ? 0 : Math.min(startFramePad, maxTotalPad / 2);
  const endPad = Math.min(endFramePad, maxTotalPad - startPad);

  return {
    start: start + startPad,
    end: end - endPad,
  };
}
