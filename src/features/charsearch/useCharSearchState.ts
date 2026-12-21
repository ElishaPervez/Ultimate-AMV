import React from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { logFrontend, safeLogValue } from "../../lib/log";
import { parseBridgePayload, readBridgeError } from "../../utils/bridge";
import type { AppConfig } from "../../types/app";
import type {
  CharCharacter,
  CharClipLine,
  CharLineEvent,
  CharRoute,
  CharSearchSnapshot,
} from "../../types/charsearch";
import {
  mergeLines,
  newSearchRun,
  reduceSearchLine,
  type SceneResult,
  type SearchRun,
} from "./charSearchResults";

/** How often arriving scenes are drawn: hundreds of lines in a burst become a
 * handful of redraws. */
const FLUSH_MS = 200;

async function readClipMode(): Promise<"cpu" | "gpu" | undefined> {
  try {
    const payload = parseBridgePayload<AppConfig>(await invoke<string>("get_config"));
    return payload.clip_extraction_mode === "gpu" ? "gpu" : payload.clip_extraction_mode === "cpu" ? "cpu" : undefined;
  } catch {
    return undefined;
  }
}

/**
 * The Character Search page's link to the desktop shell: the episode list and
 * saved searches (state events), and every scored scene of every search
 * (line events), kept per search so switching back to a search shows its
 * scenes at once while its saved scores are replayed. A Gemini search goes on
 * while another one is shown; `runOf` gives any search's progress.
 *
 * `route`: the page's route. It goes out with every call that can start the
 * queue, so the queue never begins work the route does not need.
 */
export function useCharSearchState(route: CharRoute) {
  const [snapshot, setSnapshot] = React.useState<CharSearchSnapshot | null>(null);
  const [shownSearchId, setShownSearchId] = React.useState<string | null>(null);
  const [results, setResults] = React.useState<Map<string, SceneResult>>(() => new Map());
  const [run, setRun] = React.useState<SearchRun | null>(null);
  const [error, setError] = React.useState<string | null>(null);

  // A search that is not shown moved on: draw its status again.
  const [, redraw] = React.useReducer((count: number) => count + 1, 0);

  const routeRef = React.useRef(route);
  routeRef.current = route;
  const snapshotRef = React.useRef(snapshot);
  snapshotRef.current = snapshot;
  const shownRef = React.useRef<string | null>(null);
  const resultsBySearch = React.useRef(new Map<string, Map<string, SceneResult>>());
  const runsBySearch = React.useRef(new Map<string, SearchRun>());
  const buffer = React.useRef<CharClipLine[]>([]);

  const show = React.useCallback((searchId: string | null) => {
    shownRef.current = searchId;
    setShownSearchId(searchId);
    setResults(searchId ? new Map(resultsBySearch.current.get(searchId) ?? []) : new Map());
    setRun(searchId ? runsBySearch.current.get(searchId) ?? null : null);
  }, []);

  React.useEffect(() => {
    let disposed = false;
    const unlisteners: Array<() => void> = [];

    const flush = () => {
      if (buffer.current.length === 0) return;
      const lines = buffer.current;
      buffer.current = [];
      const bySearch = new Map<string, CharClipLine[]>();
      for (const line of lines) {
        const list = bySearch.get(line.searchId) ?? [];
        list.push(line);
        bySearch.set(line.searchId, list);
      }
      for (const [searchId, list] of bySearch) {
        const merged = mergeLines(resultsBySearch.current.get(searchId) ?? new Map(), list);
        resultsBySearch.current.set(searchId, merged);
        if (searchId === shownRef.current) setResults(merged);
      }
    };

    void listen<CharSearchSnapshot>("charsearch-state", (event) => {
      if (!disposed) setSnapshot(event.payload);
    }).then((unlisten) => (disposed ? unlisten() : unlisteners.push(unlisten)));
    void listen<CharLineEvent>("charsearch-line", (event) => {
      const { line } = event.payload;
      if (line.type === "clip") {
        buffer.current.push(line as unknown as CharClipLine);
        return;
      }
      const searchId = typeof line.searchId === "string" ? line.searchId : null;
      if (!searchId) return;
      // A scan job only reports picture problems here (pictures with no
      // character); its progress belongs to the episode list.
      if (event.payload.job === "scan" && line.type !== "search-error" && line.type !== "reference-note") return;
      // Draw the scenes that came before this line first, so "done" never
      // reports fewer scenes than the grid is about to show.
      flush();
      const current = runsBySearch.current.get(searchId) ?? newSearchRun(searchId);
      const next = reduceSearchLine(current, line);
      runsBySearch.current.set(searchId, next);
      if (searchId === shownRef.current) setRun(next);
      else redraw();
    }).then((unlisten) => (disposed ? unlisten() : unlisteners.push(unlisten)));

    const timer = window.setInterval(flush, FLUSH_MS);

    const load = async () => {
      const clipMode = await readClipMode();
      try {
        const state = await invoke<CharSearchSnapshot>("charsearch_state", { clipMode, route: routeRef.current });
        if (!disposed) {
          setSnapshot(state);
          // The saved list was damaged (a power cut) and restored, or lost.
          if (state.notice) setError(state.notice);
        }
      } catch (cause) {
        logFrontend("error", "frontend.charsearch.state.error", "Could not load Character Search", {
          error: safeLogValue(cause),
        });
        if (!disposed) setError(readBridgeError(cause));
      }
    };
    void load();
    // The Gemini key was saved or removed in Settings: this page stays mounted, so read it again.
    const onGeminiChanged = () => void load();
    window.addEventListener("charsearch-gemini-changed", onGeminiChanged);

    return () => {
      disposed = true;
      window.clearInterval(timer);
      window.removeEventListener("charsearch-gemini-changed", onGeminiChanged);
      unlisteners.forEach((unlisten) => unlisten());
    };
  }, []);

  const call = React.useCallback(async (command: string, args?: Record<string, unknown>) => {
    try {
      setError(null);
      const state = await invoke<CharSearchSnapshot>(command, args);
      setSnapshot(state);
      return state;
    } catch (cause) {
      const message = readBridgeError(cause);
      logFrontend("warn", "frontend.charsearch.command.error", "Character Search command failed", {
        command,
        error: safeLogValue(cause),
      });
      setError(message);
      return null;
    }
  }, []);

  /** Starts a search and shows it. Its first lines can arrive before the
   * command answers; they are kept (`searchId`: the saved search it may run
   * again, whose last run is over now). */
  const start = React.useCallback(async (command: string, args: { searchId: string | null; [key: string]: unknown }) => {
    const runs = runsBySearch.current;
    const before = args.searchId ? runs.get(args.searchId) : undefined;
    if (args.searchId) runs.delete(args.searchId);
    const state = await call(command, args);
    const started = state?.activeSearchId ?? null;
    if (args.searchId && before && started !== args.searchId && !runs.has(args.searchId)) runs.set(args.searchId, before);
    if (started) {
      if (!runs.has(started)) runs.set(started, newSearchRun(started));
      show(started);
    }
    return state;
  }, [call, show]);

  const actions = React.useMemo(() => ({
    addEpisodes: async (paths: string[]) => {
      if (paths.length === 0) return;
      const clipMode = await readClipMode();
      await call("charsearch_add_episodes", { paths, clipMode, route: routeRef.current });
    },
    /** The route switch: the queue does only what that route needs. */
    setRoute: (route: CharRoute) => call("charsearch_set_route", { route }),
    removeEpisode: (episodeId: string) => call("charsearch_remove_episode", { episodeId }),
    /** The removed episode's saved scan: delete it, or keep it (no rescan if added back). */
    deleteScan: (fingerprint: string) => call("charsearch_delete_scan", { fingerprint }),
    keepScan: () => call("charsearch_keep_scan"),
    retryEpisode: (episodeId: string) => call("charsearch_retry_episode", { episodeId }),
    setPaused: (paused: boolean) => call("charsearch_set_paused", { paused }),
    startSearch: (characters: CharCharacter[], name: string, searchId: string | null) =>
      start("charsearch_start_search", { characters, name, searchId }),
    /** The Gemini (your key) route: every question in one search, the
     * character cards first, then the typed words. Only episodes not in
     * `excludedEpisodes` are ever sent. */
    startGeminiSearch: (search: {
      characters: CharCharacter[];
      queries: string[];
      clearShots: boolean;
      name: string;
      searchId: string | null;
      excludedEpisodes: string[];
    }) => start("charsearch_start_gemini_search", search),
    /** Names and Include / Exclude only; the results update without a new job. */
    updateCharacters: (searchId: string, characters: CharCharacter[]) =>
      call("charsearch_update_characters", { searchId, characters }),
    /** A search that is at work, and whose progress this page followed, is
     * only shown. Any other shows its saved results. */
    openSearch: async (searchId: string) => {
      const known = runsBySearch.current.get(searchId);
      const state = snapshotRef.current;
      const followed = Boolean(known) && (state?.geminiRun?.searchId === searchId
        || (known!.running && state?.searchRunning === searchId));
      if (!followed) runsBySearch.current.set(searchId, newSearchRun(searchId));
      show(searchId);
      await call("charsearch_open_search", { searchId, followed });
    },
    cancelSearch: (searchId: string) => call("charsearch_cancel_search", { searchId }),
    newSearch: async () => {
      show(null);
      await call("charsearch_new_search");
    },
    deleteSearch: async (searchId: string) => {
      if (shownRef.current === searchId) show(null);
      resultsBySearch.current.delete(searchId);
      runsBySearch.current.delete(searchId);
      await call("charsearch_delete_search", { searchId });
    },
    setIncluded: (searchId: string, episodeId: string, included: boolean) => {
      // The box answers the click at once, so a Search pressed right after
      // it goes by what is on screen.
      setSnapshot((current) => current && {
        ...current,
        searches: current.searches.map((search) => (search.id !== searchId ? search : {
          ...search,
          excludedEpisodes: included
            ? search.excludedEpisodes.filter((id) => id !== episodeId)
            : [...search.excludedEpisodes.filter((id) => id !== episodeId), episodeId],
        })),
      });
      return call("charsearch_set_episode_included", { searchId, episodeId, included });
    },
    setDev: (gpuRuntime: string | null, modelsRoot: string | null) =>
      call("charsearch_dev_set", { gpuRuntime, modelsRoot }),
    setDevGemini: (
      pieceSeconds: number | null,
      crf: number | null,
      cutoff: number | null,
      wordsCutoff: number | null,
    ) =>
      call("charsearch_dev_set_gemini", {
        pieceSeconds,
        crf: crf == null ? null : Math.round(crf),
        cutoff,
        wordsCutoff,
      }),
    clearError: () => setError(null),
    showError: (message: string) => setError(message),
  }), [call, show, start]);

  /** How any search is getting on, shown or not; null when this page has not heard of it. */
  const runOf = (searchId: string) => runsBySearch.current.get(searchId) ?? null;

  return { snapshot, shownSearchId, results, run, runOf, error, actions };
}
