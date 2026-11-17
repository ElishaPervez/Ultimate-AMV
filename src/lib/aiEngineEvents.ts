/** Fired on window after the AI engine was installed, switched or repaired
 * (Settings or the startup repair screen), so pages that cached what the
 * engine can do (BG Remover's graphics card check) ask again. */
export const AI_ENGINE_CHANGED_EVENT = "ai-engine-changed";

export function announceAiEngineChanged() {
  window.dispatchEvent(new CustomEvent(AI_ENGINE_CHANGED_EVENT));
}
