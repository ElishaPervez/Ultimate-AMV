import React from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import type { ClipPreviewItem } from "../../types/clip";
import { ScenePlayer } from "./ScenePlayer";

/**
 * Scene Splitter's scene preview pop-up: header, the shared ScenePlayer stage
 * (which owns playback, Space to play/pause, and the scene_clip_render /
 * featherweight paths) and a Close button. Escape closes unless the video is
 * fullscreen, so Escape can leave fullscreen without dismissing the pop-up.
 */
export function SceneViewerModal({
  clip,
  onClose,
}: {
  clip: ClipPreviewItem | null;
  onClose: () => void;
}) {
  React.useEffect(() => {
    if (!clip) return undefined;
    const handler = (event: KeyboardEvent) => {
      const target = event.target;
      if (
        target instanceof HTMLInputElement
        || target instanceof HTMLTextAreaElement
        || (target as HTMLElement | null)?.isContentEditable
      ) {
        return;
      }
      if (event.key === "Escape") {
        if (document.fullscreenElement) return;
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [clip, onClose]);

  if (!clip) return null;

  return createPortal(
    <div
      className="episode-label-backdrop scene-viewer-backdrop"
      role="dialog"
      aria-label="Scene preview"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="episode-label-modal scene-viewer-modal">
        <div className="episode-label-header">
          <div>
            <span className="episode-label-kicker">Scene preview</span>
            <h2>{clip.label}</h2>
            <p>
              {clip.sourceName} : {clip.range}
            </p>
          </div>
          <button
            type="button"
            className="episode-label-close"
            onClick={onClose}
            aria-label="Close"
          >
            <X size={16} />
          </button>
        </div>

        <ScenePlayer clip={clip} />

        <div className="episode-label-actions">
          <div className="episode-label-actions-right">
            <button type="button" className="episode-label-confirm" onClick={onClose}>
              Close
            </button>
          </div>
        </div>
      </div>
    </div>,
    document.body
  );
}
