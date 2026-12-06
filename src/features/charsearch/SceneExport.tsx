import React from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { open } from "@tauri-apps/plugin-dialog";
import { ChevronDown, ChevronUp } from "lucide-react";
import { logFrontend, safeLogValue } from "../../lib/log";
import type { ConversionProgress } from "../../types/conversion";
import { ClipExportProgressModal, type ClipExportSession } from "../clips/ClipExportProgressModal";
import { ClipExportSettings } from "../clips/ClipExportSettings";
import {
  applyClipExportProgress,
  claimClipJobs,
  finishClipExportSession,
  releaseClipJobs,
  runClipExportJobs,
  startClipExportSession,
  useClipJobOwner,
  type ClipExportOutcome,
} from "../clips/clipExportRun";
import { useClipExportSettings } from "../clips/useClipExportSettings";
import type { SceneResult } from "./charSearchResults";
import { describeExportError, exportPlan, scenesToExport } from "./exportScenes";
import { useExportHardware } from "./useExportHardware";

const MERGE_KEY = "charsearch.exportMerge";
/** This page's own remembered export choices (Scene Splitter keeps its own). */
const EXPORT_SETTINGS_KEY = "charsearch.exportSettings";
const SCENE_SPLITTER_BUSY = "Scene Splitter is finding scenes or exporting. Export here once it finishes.";

function readFlag(key: string): boolean {
  try {
    return window.localStorage.getItem(key) === "1";
  } catch {
    return false;
  }
}

function writeFlag(key: string, value: boolean) {
  try {
    window.localStorage.setItem(key, value ? "1" : "0");
  } catch {
    // Not remembered; the switch still works for this session.
  }
}

/**
 * Export the selected found scenes with Scene Splitter's export: the same
 * format and quality options, the same backend commands and the same progress
 * dialog. Each scene becomes its own file, or with Merge on, the scenes of
 * one episode become one file in time order.
 */
export function SceneExport({
  shown,
  selected,
  episodePaths,
  onExported,
  onError,
}: {
  /** The found scenes the grid shows, in grid order. */
  shown: SceneResult[];
  selected: ReadonlySet<string>;
  episodePaths: ReadonlyMap<string, string>;
  /** Every file was written: the page clears the selection, as Scene Splitter does. */
  onExported: () => void;
  onError: (message: string) => void;
}) {
  const { clipMode, gpuStatus } = useExportHardware();
  const settings = useClipExportSettings(clipMode, gpuStatus, EXPORT_SETTINGS_KEY);
  const [merge, setMerge] = React.useState(() => readFlag(MERGE_KEY));
  const [session, setSession] = React.useState<ClipExportSession | null>(null);
  const [minimized, setMinimized] = React.useState(false);
  const [exporting, setExporting] = React.useState(false);
  const owner = useClipJobOwner();

  const sessionRef = React.useRef<ClipExportSession | null>(null);
  // The shared progress stream belongs to this page only while its export runs.
  const progressActiveRef = React.useRef(false);
  const cancellingRef = React.useRef(false);

  React.useEffect(() => {
    sessionRef.current = session;
    if (!session) setMinimized(false);
  }, [session]);

  React.useEffect(() => {
    let disposed = false;
    let unlisten: (() => void) | null = null;
    void listen<ConversionProgress>("conversion-progress", (event) => {
      if (disposed || !progressActiveRef.current || sessionRef.current?.phase !== "running") return;
      setSession((current) => applyClipExportProgress(current, event.payload));
    }).then((cleanup) => {
      if (disposed) cleanup();
      else unlisten = cleanup;
    });
    return () => {
      disposed = true;
      unlisten?.();
    };
  }, []);

  React.useEffect(() => () => releaseClipJobs("character-search"), []);

  function changeMerge(value: boolean) {
    setMerge(value);
    writeFlag(MERGE_KEY, value);
  }

  // The full options block is taller than this column has room for: it opens
  // from a one-line row naming the chosen format, as a panel floating above
  // the row, so the lists, the merge switch and the Export button never move.
  // Escape or a click outside closes it.
  const [optionsOpen, setOptionsOpen] = React.useState(false);
  const optionsRef = React.useRef<HTMLDivElement | null>(null);
  React.useEffect(() => {
    if (!optionsOpen) return undefined;
    const onPointer = (event: PointerEvent) => {
      if (!optionsRef.current?.contains(event.target as Node)) setOptionsOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOptionsOpen(false);
    };
    document.addEventListener("pointerdown", onPointer);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      window.removeEventListener("keydown", onKey);
    };
  }, [optionsOpen]);
  const formatName = settings.selectedExportOption?.label ?? settings.exportFormat;
  const formatLabel = settings.smoothExport ? `${formatName}, smooth 2× FPS` : formatName;

  const scenes = React.useMemo(() => scenesToExport(shown, selected), [shown, selected]);
  const plan = React.useMemo(() => exportPlan(scenes, episodePaths, merge), [scenes, episodePaths, merge]);
  const splitterBusy = owner === "scene-splitter";
  const formatBlocked = Boolean(settings.selectedExportOption?.disabled);

  let note: string | null = null;
  if (!exporting && splitterBusy) note = SCENE_SPLITTER_BUSY;
  else if (!exporting && scenes.length > 0 && "blocked" in plan) note = plan.blocked;
  const canExport = !exporting && !splitterBusy && !formatBlocked && !("blocked" in plan);

  let label: string;
  if (exporting) label = merge ? "Merging..." : "Exporting...";
  else if (scenes.length === 0) label = "Select scenes to export";
  else if (merge) label = `Merge ${scenes.length} scenes into one file`;
  else label = `Export ${scenes.length} scene${scenes.length === 1 ? "" : "s"}`;

  async function startExport() {
    if (!canExport || "blocked" in plan) return;
    const { mode, jobs } = plan;
    const picked = await open({
      multiple: false,
      directory: true,
      title: mode === "merge" ? "Select output folder for the merged scenes" : "Select output folder for exported scenes",
    });
    if (!picked || Array.isArray(picked)) return;
    if (!claimClipJobs("character-search")) {
      onError(SCENE_SPLITTER_BUSY);
      return;
    }

    cancellingRef.current = false;
    progressActiveRef.current = true;
    setOptionsOpen(false);
    setExporting(true);
    setMinimized(false);
    const first = startClipExportSession(mode, jobs, picked);
    sessionRef.current = first;
    setSession(first);
    logFrontend("info", "frontend.charsearch.export.start", "Exporting found scenes", {
      mode,
      files: jobs.length,
      scenes: scenes.length,
      preset: settings.exportFormat,
    });

    let outcome: ClipExportOutcome = { cancelled: false, failed: false, firstError: null };
    try {
      outcome = await runClipExportJobs({
        jobs,
        outputDir: picked,
        encode: settings.encode(),
        smooth: settings.smoothExport,
        clipMode,
        isCancelling: () => cancellingRef.current,
        update: setSession,
        describeError: describeExportError,
      });
    } finally {
      progressActiveRef.current = false;
      setSession((current) => finishClipExportSession(current, outcome));
      if (outcome.failed && outcome.firstError) {
        logFrontend("warn", "frontend.charsearch.export.error", "Exporting found scenes failed", {
          error: safeLogValue(outcome.firstError),
        });
        onError(outcome.firstError);
      } else if (!outcome.cancelled) {
        onExported();
      }
      cancellingRef.current = false;
      setExporting(false);
      releaseClipJobs("character-search");
    }
  }

  return (
    <section className="charsearch-export" aria-label="Export">
      <div className="charsearch-strictness-head">
        <span className="conversion-field-label">Export</span>
        <strong>{scenes.length} selected</strong>
      </div>
      <div className="charsearch-export-options" ref={optionsRef}>
        <button
          type="button"
          className="charsearch-export-format"
          aria-expanded={optionsOpen}
          aria-label={`Export format: ${formatLabel}. ${optionsOpen ? "Hide" : "Show"} the export options`}
          onClick={() => setOptionsOpen(!optionsOpen)}
        >
          <span>Format</span>
          <strong>{formatLabel}</strong>
          {optionsOpen ? <ChevronUp size={14} aria-hidden="true" /> : <ChevronDown size={14} aria-hidden="true" />}
        </button>
        {optionsOpen && (
          <div className="charsearch-export-popover" role="group" aria-label="Export options">
            <ClipExportSettings settings={settings} disabled={exporting} />
          </div>
        )}
      </div>
      <div className="charsearch-only">
        <div className="charsearch-only-text">
          <span>Merge into one file</span>
          <small>One episode's scenes, joined in play order.</small>
        </div>
        <button
          type="button"
          className="settings-toggle-switch spring-motion"
          role="switch"
          aria-checked={merge}
          aria-label="Merge into one file"
          data-on={merge ? "true" : "false"}
          disabled={exporting}
          onClick={() => changeMerge(!merge)}
        >
          <span className="settings-toggle-track" aria-hidden="true">
            <span className="settings-toggle-track-on">ON</span>
            <span className="settings-toggle-track-off">OFF</span>
            <span className="settings-toggle-knob" />
          </span>
        </button>
      </div>
      {note && <small className="charsearch-export-note">{note}</small>}
      <button type="button" className="conversion-run-btn" disabled={!canExport} onClick={() => void startExport()}>
        {label}
      </button>
      <ClipExportProgressModal
        session={session}
        minimized={minimized}
        onCancel={() => {
          progressActiveRef.current = false;
          cancellingRef.current = true;
          // Export-only: Scene Splitter's cancel also stops its previews, the
          // Interpolate page and tool installs, which are not this page's.
          void invoke("cancel_clip_export");
        }}
        onClose={() => {
          progressActiveRef.current = false;
          setSession(null);
        }}
        onMinimize={() => setMinimized(true)}
        onRestore={() => setMinimized(false)}
      />
    </section>
  );
}
