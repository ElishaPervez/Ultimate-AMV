import { invoke } from "@tauri-apps/api/core";
import { useSyncExternalStore } from "react";
import type { ClipExportFormat, ClipExportRateMode, ClipPreviewItem } from "../../types/clip";
import type { ConversionProgress } from "../../types/conversion";
import { parseBridgePayload, readBridgeError } from "../../utils/bridge";
import type { ClipExportRow, ClipExportSession } from "./ClipExportProgressModal";
import { clipBitrateDefault, formatSupportsRateControl } from "./clipExportFormats";

/* The clip export run shared by Scene Splitter and Character Search. Moved
 * out of ClipExtractorPanel's startExport unchanged: the same backend
 * commands, the same arguments in the same order, the same per-row status
 * updates, the same one motion-smoothing batch at the end. */

/** One segment of a merged export, exactly the shape the merge commands take. */
export type ClipExportSegment = NonNullable<ClipPreviewItem["segments"]>[number];

/** One output file: a single scene, or several scenes merged into one. The
 * times are raw source times (sourceStart / sourceEnd), never the padded
 * preview window. */
export type ClipExportJob = {
  row: Pick<ClipExportRow, "id" | "label" | "range">;
} & (
  | { kind: "single"; source: string | undefined; start: number; end: number; fps: number }
  | { kind: "merged"; segments: ClipExportSegment[] }
);

/** The encoder arguments every export command takes. */
export type ClipExportEncode = {
  preset: ClipExportFormat;
  qualityValue: number | null;
  rateMode: ClipExportRateMode | null;
  bitrateMbps: number | null;
};

/** The encoder arguments for the chosen format, rate mode, bitrate and quality. */
export function clipExportEncode(settings: {
  exportFormat: ClipExportFormat;
  rateMode: ClipExportRateMode;
  exportBitrate: Record<ClipExportFormat, number>;
  exportQuality: Record<ClipExportFormat, number>;
  hasQualitySpec: boolean;
}): ClipExportEncode {
  const { exportFormat, rateMode, exportBitrate, exportQuality } = settings;
  const supportsRc = formatSupportsRateControl(exportFormat);
  const rateModeArg = supportsRc ? rateMode : null;
  const bitrateMbps = supportsRc && rateMode !== "quality"
    ? (exportBitrate[exportFormat] ?? clipBitrateDefault(exportFormat))
    : null;
  const qualityValue = settings.hasQualitySpec && rateMode === "quality"
    ? exportQuality[exportFormat]
    : null;
  return { preset: exportFormat, qualityValue, rateMode: rateModeArg, bitrateMbps };
}

/** A fresh, running export session with every row waiting. */
export function startClipExportSession(
  mode: ClipExportSession["mode"],
  jobs: ClipExportJob[],
  outputDir: string,
): ClipExportSession {
  return {
    mode,
    rows: jobs.map((job) => ({ ...job.row, status: "pending" })),
    activeIndex: 0,
    activePercent: 0,
    activeFps: null,
    activeSpeed: null,
    activeMessage: null,
    phase: "running",
    outputDir,
  };
}

export type ClipExportOutcome = { cancelled: boolean; failed: boolean; firstError: string | null };

type SessionUpdate = (change: (current: ClipExportSession | null) => ClipExportSession | null) => void;

/**
 * Export every job in order, then (when asked) smooth every exported clip in
 * one interpolation batch. Never throws: a failure marks its row and the run
 * goes on, a cancel stops the run. The caller publishes the final phase with
 * finishClipExportSession once it has released the progress stream.
 */
export async function runClipExportJobs({
  jobs,
  outputDir,
  encode,
  smooth,
  clipMode,
  isCancelling,
  update,
  describeError = (text) => text,
}: {
  jobs: ClipExportJob[];
  outputDir: string;
  encode: ClipExportEncode;
  smooth: boolean;
  clipMode: "cpu" | "gpu";
  /** True once the user pressed Cancel. */
  isCancelling: () => boolean;
  update: SessionUpdate;
  /** Rewords a backend error for the row and the page (default: as is). */
  describeError?: (text: string) => string;
}): Promise<ClipExportOutcome> {
  let cancelled = false;
  let failed = false;
  let firstError: string | null = null;
  const exportedPaths: string[] = [];
  const { preset, qualityValue, rateMode: rateModeArg, bitrateMbps } = encode;

  try {
    for (let index = 0; index < jobs.length; index += 1) {
      if (isCancelling()) {
        cancelled = true;
        break;
      }
      const job = jobs[index];
      update((current) =>
        current
          ? {
              ...current,
              activeIndex: index,
              activePercent: 0,
              activeFps: null,
              activeSpeed: null,
              activeMessage: null,
              rows: current.rows.map((row, rowIdx) =>
                rowIdx === index ? { ...row, status: "active" } : row,
              ),
            }
          : current,
      );

      try {
        if (job.kind === "merged") {
          const raw = await invoke<string>("clip_export_merged", {
            clips: job.segments,
            outputDir,
            preset,
            qualityValue,
            rateMode: rateModeArg,
            bitrateMbps,
          });
          const payload = parseBridgePayload<{ output?: string }>(raw);
          if (payload.output) exportedPaths.push(payload.output);
        } else {
          const raw = await invoke<string>("clip_export", {
            clips: [
              {
                source: job.source,
                start: job.start,
                end: job.end,
                index,
                fps: job.fps,
              },
            ],
            outputDir,
            preset,
            qualityValue,
            rateMode: rateModeArg,
            bitrateMbps,
          });
          const payload = parseBridgePayload<{ output?: string; outputs?: string[] }>(raw);
          if (payload.outputs?.length) {
            exportedPaths.push(...payload.outputs);
          } else if (payload.output) {
            exportedPaths.push(payload.output);
          }
        }
        update((current) =>
          current
            ? {
                ...current,
                activePercent: 100,
                rows: current.rows.map((row, rowIdx) =>
                  rowIdx === index ? { ...row, status: "done" } : row,
                ),
              }
            : current,
        );
      } catch (e) {
        if (isCancelling()) {
          cancelled = true;
          update((current) =>
            current
              ? {
                  ...current,
                  rows: current.rows.map((row, rowIdx) =>
                    rowIdx === index ? { ...row, status: "cancelled" } : row,
                  ),
                }
              : current,
          );
          break;
        }
        failed = true;
        const errorText = describeError(readBridgeError(e));
        if (!firstError) firstError = errorText;
        update((current) =>
          current
            ? {
                ...current,
                rows: current.rows.map((row, rowIdx) =>
                  rowIdx === index
                    ? { ...row, status: "error", errorMessage: errorText }
                    : row,
                ),
              }
            : current,
        );
      }
    }
    // A Cancel pressed after the last clip finished but before smoothing
    // starts finds nothing to stop, so it is honoured here instead.
    if (!cancelled && !failed && smooth && isCancelling()) cancelled = true;
    if (!cancelled && !failed && smooth) {
      if (exportedPaths.length !== jobs.length) {
        throw new Error("The app could not identify every exported clip for motion smoothing.");
      }
      update((current) =>
        current
          ? {
              ...current,
              activeIndex: 0,
              activePercent: 0,
              activeFps: null,
              activeSpeed: null,
              activeMessage: "Preparing one motion-smoothing batch",
              rows: current.rows.map((row) => ({ ...row, status: "pending" })),
            }
          : current,
      );
      await invoke<string>("interpolate_exported_clips", {
        paths: exportedPaths,
        factor: 2,
        model: "rife4.25",
        gpu: clipMode === "gpu",
        half: clipMode === "gpu",
        rateMode: rateModeArg ?? "quality",
        quality: qualityValue ?? 18,
        bitrateMbps: bitrateMbps ?? 20,
      });
      update((current) =>
        current
          ? {
              ...current,
              activePercent: 100,
              rows: current.rows.map((row) => ({ ...row, status: "done" })),
            }
          : current,
      );
    }
  } catch (e) {
    const errorText = describeError(readBridgeError(e));
    if (isCancelling()) {
      cancelled = true;
    } else {
      failed = true;
      firstError = errorText;
      update((current) =>
        current
          ? {
              ...current,
              rows: current.rows.map((row, index) =>
                index === current.activeIndex
                  ? { ...row, status: "error", errorMessage: errorText }
                  : row,
              ),
            }
          : current,
      );
    }
  }
  return { cancelled, failed, firstError };
}

/** The session's final phase; rows that never started read as cancelled
 * after a cancel. */
export function finishClipExportSession(
  current: ClipExportSession | null,
  outcome: Pick<ClipExportOutcome, "cancelled" | "failed">,
): ClipExportSession | null {
  const finalPhase = outcome.cancelled
    ? "cancelled"
    : outcome.failed
      ? "error"
      : "complete";
  return current
    ? {
        ...current,
        phase: finalPhase,
        rows: current.rows.map((row) =>
          row.status === "pending"
            ? { ...row, status: outcome.cancelled ? "cancelled" : row.status }
            : row,
        ),
      }
    : current;
}

/** One shared "conversion-progress" tick applied to the running export: the
 * active row's bar, and during motion smoothing which clip is being smoothed. */
export function applyClipExportProgress(
  current: ClipExportSession | null,
  payload: ConversionProgress,
): ClipExportSession | null {
  const percent = typeof payload.percent === "number" ? payload.percent : 0;
  const smoothingIndex = typeof payload.clipIndex === "number"
    ? Math.max(0, payload.clipIndex - 1)
    : null;
  return current
    ? {
        ...current,
        activeIndex: smoothingIndex ?? current.activeIndex,
        activePercent: Math.max(0, Math.min(100, percent)),
        activeFps: payload.fps ?? current.activeFps,
        activeSpeed: payload.speed ?? current.activeSpeed,
        activeMessage: payload.message || current.activeMessage,
        rows: smoothingIndex == null
          ? current.rows
          : current.rows.map((row, index) => ({
            ...row,
            status: index < smoothingIndex || (index === smoothingIndex && percent >= 100)
              ? "done"
              : index === smoothingIndex
                ? "active"
                : "pending",
          })),
      }
    : current;
}

/* Which page is using the clip exporter right now. The backend keeps ONE
 * running export process, one cancel switch and one progress stream for
 * clip work, and Scene Splitter's cancel also stops its scene detector
 * (Character Search cancels with the export-only command). So
 * Scene Splitter (detecting or exporting) and Character Search (exporting)
 * never run at the same time: each page checks this before it starts. */
export type ClipJobOwner = "scene-splitter" | "character-search";

let clipJobOwner: ClipJobOwner | null = null;
const ownerListeners = new Set<() => void>();

function setClipJobOwner(next: ClipJobOwner | null) {
  if (clipJobOwner === next) return;
  clipJobOwner = next;
  for (const listener of ownerListeners) listener();
}

export function currentClipJobOwner(): ClipJobOwner | null {
  return clipJobOwner;
}

/** Marks the clip exporter as used by `owner`; false when the other page has it. */
export function claimClipJobs(owner: ClipJobOwner): boolean {
  if (clipJobOwner && clipJobOwner !== owner) return false;
  setClipJobOwner(owner);
  return true;
}

export function releaseClipJobs(owner: ClipJobOwner) {
  if (clipJobOwner === owner) setClipJobOwner(null);
}

function subscribeClipJobOwner(listener: () => void): () => void {
  ownerListeners.add(listener);
  return () => ownerListeners.delete(listener);
}

export function useClipJobOwner(): ClipJobOwner | null {
  return useSyncExternalStore(subscribeClipJobOwner, currentClipJobOwner, currentClipJobOwner);
}
