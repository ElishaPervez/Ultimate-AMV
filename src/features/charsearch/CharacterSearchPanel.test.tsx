/**
 * Character Search page, with the desktop shell mocked: the episode list
 * shows each scan's live status, a search fills the grid as lines arrive,
 * the slider only filters, a plain click plays the scene's padded window in
 * the big preview, Ctrl/Shift select like Scene Splitter, and a refused
 * picture shows its message.
 */
import React from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { dispatchTauriEvent, mockInvoke } from "../../../tests/setup/tauri";
import { mockDialogOpen } from "../../../tests/setup/dialog";
import { CharacterSearchPanel } from "./CharacterSearchPanel";
import { claimClipJobs, releaseClipJobs } from "../clips/clipExportRun";
import type { CharClipLine, CharSavedSearch, CharSearchSnapshot } from "../../types/charsearch";

// jsdom has no layout, so render every row of the virtual grid.
vi.mock("react-virtuoso", () => ({
  Virtuoso: (props: { data: unknown[]; itemContent: (index: number, item: unknown) => React.ReactNode }) =>
    React.createElement("div", null, props.data.map((item, index) =>
      React.createElement(React.Fragment, { key: index }, props.itemContent(index, item)))),
}));

const EPISODE = "C:\\anime\\Show - 09.mkv";

function snapshot(overrides: Partial<CharSearchSnapshot> = {}): CharSearchSnapshot {
  return {
    episodes: [
      { id: "ep-a", path: EPISODE, name: "Show - 09.mkv", addedAt: 1, ready: true, sceneCount: 377, scanSeconds: 100.4, scanDevice: "gpu", status: "ready", percent: null, message: null, device: "gpu", error: null },
      { id: "ep-b", path: "C:\\anime\\Show - 10.mkv", name: "Show - 10.mkv", addedAt: 2, ready: false, sceneCount: null, scanSeconds: null, scanDevice: null, status: "scanning", percent: 37.4, message: null, device: "cpu", error: null },
      { id: "ep-c", path: "C:\\anime\\Show - 11.mkv", name: "Show - 11.mkv", addedAt: 3, ready: false, sceneCount: null, scanSeconds: null, scanDevice: null, status: "waiting", percent: null, message: null, device: null, error: null },
    ],
    searches: [],
    paused: false,
    activeSearchId: null,
    searchRunning: null,
    scanningEpisodeId: "ep-b",
    jobDevice: "cpu",
    dev: null,
    ...overrides,
  };
}

const KAGUYA_REF = "C:\\refs\\Kaguya 2-ref-1-0.jpg";
const SEARCH: CharSavedSearch = {
  id: "s1",
  name: "Kaguya 2",
  characters: [{ id: "c1", name: "Character 1", role: "include", references: [KAGUYA_REF] }],
  createdAt: 1,
  excludedEpisodes: [],
};

function clip(clipId: string, start: number, score: number, extra: Partial<CharClipLine> = {}): CharClipLine {
  return {
    type: "clip", searchId: "s1", episodeId: "ep-a", clipId, sceneIndex: Number(clipId), start: start + 0.125,
    end: start + 1.8, sourceStart: start, sourceEnd: start + 2, fps: 24, score, status: "scored",
    still: `C:\\cache\\${clipId}_1.jpg`, cached: true, ...extra,
  };
}

async function renderWithSearch() {
  mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "gpu" }));
  mockInvoke("charsearch_state", () => snapshot());
  mockInvoke("charsearch_import_reference", () => KAGUYA_REF);
  const start = vi.fn(() => snapshot({ searches: [SEARCH], activeSearchId: "s1", searchRunning: "s1" }));
  mockInvoke("charsearch_start_search", start);
  render(<CharacterSearchPanel active />);
  await screen.findByText("Show - 09.mkv", { exact: false });
  fireEvent.click(screen.getByRole("button", { name: "Add character" }));
  mockDialogOpen.mockResolvedValueOnce(["C:\\pictures\\Kaguya 2.jpg"]);
  fireEvent.click(screen.getByRole("button", { name: "Add a picture of Character 1" }));
  await waitFor(() => expect(screen.getByRole("button", { name: /^Search$/ })).not.toBeDisabled());
  fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
  await waitFor(() => expect(start).toHaveBeenCalled());
  return start;
}

/** Ctrl+V with a copied picture on the clipboard. */
function paste() {
  const event = new Event("paste", { bubbles: true, cancelable: true });
  const file = { type: "image/png", arrayBuffer: async () => new Uint8Array([1, 2, 3]).buffer };
  Object.defineProperty(event, "clipboardData", {
    value: { items: [{ type: "image/png", getAsFile: () => file }] },
  });
  act(() => {
    document.body.dispatchEvent(event);
  });
}

function sendLines(lines: Array<Record<string, unknown>>) {
  act(() => {
    for (const line of lines) dispatchTauriEvent("charsearch-line", { job: "search", line });
  });
}

/** The left column, where the scan queue's status sits. */
const sideColumn = () => screen.getByRole("complementary", { name: "Searches and episodes" });

describe("CharacterSearchPanel", () => {
  it("lists each episode with its live scan status", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    const state = vi.fn(() => snapshot());
    mockInvoke("charsearch_state", state);
    render(<CharacterSearchPanel active />);
    expect(await screen.findByText(/377 scenes, scanned in 1 min 40 s on graphics card/)).toBeInTheDocument();
    expect(screen.getByText(/Scanning 37%/)).toBeInTheDocument();
    expect(screen.getByText("Not scanned")).toBeInTheDocument();
    expect(within(sideColumn()).getByText(/Scanning in E10 \(episode 2 of 3\), 37%, on processor/)).toBeInTheDocument();
    // A first-time user opens on On this PC, and the queue is told so.
    expect(state).toHaveBeenCalledWith({ clipMode: "cpu", route: "local" });
    expect(screen.getByRole("radio", { name: "On this PC" })).toHaveAttribute("aria-checked", "true");
  });

  it("has no header band, and no status row while the queue has nothing to say", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot({ scanningEpisodeId: null, episodes: [snapshot().episodes[0]] }));
    render(<CharacterSearchPanel active />);
    expect(await screen.findByText("Show - 09.mkv", { exact: false })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Character search" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Character search" })).toBeNull();
    expect(screen.queryByText(/ready to search/)).toBeNull();
    expect(document.querySelector(".charsearch-scan-status")).toBeNull();
    expect(screen.queryByRole("button", { name: /^(Pause|Resume)$/ })).toBeNull();
  });

  it("offers Resume over the side list while scanning is paused, on either tab", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    const base = snapshot().episodes;
    const episodes = [base[0], base[2]];
    mockInvoke("charsearch_state", () => snapshot({ paused: true, scanningEpisodeId: null, episodes, searches: [SEARCH] }));
    const resume = vi.fn(() => snapshot({ paused: false, scanningEpisodeId: null, episodes, searches: [SEARCH] }));
    mockInvoke("charsearch_set_paused", resume);
    render(<CharacterSearchPanel active />);
    expect(await within(sideColumn()).findByText("Scanning paused, 1 not scanned yet")).toBeInTheDocument();
    // The page picks its opening tab just after the first state arrives.
    await waitFor(() => expect(screen.getByRole("tab", { name: "Searches" })).toHaveAttribute("aria-selected", "true"));
    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(resume).toHaveBeenCalledWith({ paused: false }));
    // Resumed, nothing running yet: the waiting episode is still named, with Pause.
    expect(await screen.findByText("1 episode waiting to be scanned")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
  });

  it("tells a page with saved searches and no episodes to add some", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot({ scanningEpisodeId: null, episodes: [], searches: [SEARCH] }));
    render(<CharacterSearchPanel active />);
    expect(
      await screen.findByText("Add episodes under Episodes, then a picture under Characters."),
    ).toBeInTheDocument();
    expect(document.querySelector(".charsearch-scan-status")).toBeNull();
  });

  it("names the scan's current step with its elapsed time, and an interrupted scan as such", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    const base = snapshot().episodes;
    const started = Date.now() - 65_000;
    const states = [
      { ...base[1], step: "stills", percent: 12.2, startedAt: started },
      { ...base[1], step: "characters", percent: 56.9, startedAt: started, resumed: true },
      { ...base[1], status: "detecting" as const, step: "scenes", percent: 30, startedAt: started },
    ];
    mockInvoke("charsearch_state", () => snapshot({
      episodes: [base[0], states[0], { ...base[2], interrupted: true }],
    }));
    render(<CharacterSearchPanel active />);
    expect(await screen.findByText(/^Reading stills 12%, 1 min 0\d s$/)).toBeInTheDocument();
    expect(screen.getByText(/Reading stills in E10 \(episode 2 of 3\), 12%, 1 min 0\d s, on processor/)).toBeInTheDocument();
    // An episode whose scan was cut off by a close or a power cut.
    expect(screen.getByText("Interrupted, will resume")).toBeInTheDocument();
    act(() => dispatchTauriEvent("charsearch-state", snapshot({ episodes: [base[0], states[1], base[2]] })));
    expect(screen.getByText(/^Resuming: Recognising characters 56%, 1 min 0\d s$/)).toBeInTheDocument();
    act(() => dispatchTauriEvent("charsearch-state", snapshot({ episodes: [base[0], states[2], base[2]] })));
    expect(screen.getByText(/^Finding scenes 30%, 1 min 0\d s$/)).toBeInTheDocument();
    // Paused with an interrupted scan waiting.
    act(() => dispatchTauriEvent("charsearch-state", snapshot({
      paused: true, scanningEpisodeId: null,
      episodes: [base[0], { ...base[1], status: "waiting", percent: null, interrupted: true }, base[2]],
    })));
    expect(screen.getByText("Interrupted, resumes when you press Resume")).toBeInTheDocument();
    expect(screen.getByText("Not scanned (paused)")).toBeInTheDocument();
  });

  it("shows the face check as its own step, and a failed check with a retry", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    const base = snapshot().episodes;
    mockInvoke("charsearch_state", () => snapshot({
      episodes: [
        { ...base[0], status: "faces", percent: 42.6, device: "cpu", facesDone: false },
        { ...base[1], ready: true, status: "ready", percent: null, facesDone: false, facesError: "Face check failed: offline" },
        { ...base[2], ready: true, status: "ready", facesDone: true },
      ],
      scanningEpisodeId: "ep-a",
    }));
    render(<CharacterSearchPanel active />);
    expect(await screen.findByText("Checking faces 42%")).toBeInTheDocument();
    expect(screen.getByText(/Checking faces in E09 \(episode 2 of 3\), 42%, on processor/)).toBeInTheDocument();
    expect(screen.getByText("Face check failed: offline")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Check faces in Show - 10.mkv again" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
  });

  it("says so when the saved list was damaged and restored from its last good copy", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    const notice = "The episode list and saved searches were damaged, probably by a power cut, and were restored from the last good copy.";
    mockInvoke("charsearch_state", () => ({ ...snapshot(), notice }));
    render(<CharacterSearchPanel active />);
    expect(await screen.findByRole("alert")).toHaveTextContent(notice);
    expect(screen.getByText("Show - 09.mkv", { exact: false })).toBeInTheDocument();
  });

  it("says it is waiting while the app installs or repairs its parts", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    const base = snapshot().episodes;
    mockInvoke("charsearch_state", () => snapshot({
      setupRunning: true, scanningEpisodeId: null,
      episodes: [base[0], { ...base[1], status: "waiting", percent: null }, base[2]],
    }));
    render(<CharacterSearchPanel active />);
    expect(await within(sideColumn()).findByText("Waiting while the app installs or repairs its parts")).toBeInTheDocument();
  });

  it("offers to delete a removed episode's saved scan, with its size", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot());
    const offer = { fingerprint: "ab12", name: "Show - 09.mkv", bytes: 152 * 1024 * 1024 };
    const remove = vi.fn(() => snapshot({ episodes: snapshot().episodes.slice(1), removedScan: offer }));
    const deleteScan = vi.fn(() => snapshot({ episodes: snapshot().episodes.slice(1) }));
    mockInvoke("charsearch_remove_episode", remove);
    mockInvoke("charsearch_delete_scan", deleteScan);
    render(<CharacterSearchPanel active />);
    fireEvent.click(await screen.findByRole("button", { name: "Remove Show - 09.mkv" }));
    // The offer sits on its own row at the top of Episodes, both choices spelled out.
    expect(
      await screen.findByText("Its saved scan still uses 152 MB. Keep it to add the episode back without a new scan."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Kept/)).toBeNull();
    expect(screen.getByRole("button", { name: "Keep the saved scan of Show - 09.mkv" })).toHaveTextContent("Keep");
    fireEvent.click(screen.getByRole("button", { name: "Delete the saved scan of Show - 09.mkv" }));
    await waitFor(() => expect(deleteScan).toHaveBeenCalledWith({ fingerprint: "ab12" }));
    await waitFor(() => expect(screen.queryByText(/Its saved scan still uses/)).toBeNull());
  });

  it("keeps a removed episode's saved scan on Keep and hides the offer", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot());
    const offer = { fingerprint: "ab12", name: "Show - 09.mkv", bytes: 152 * 1024 * 1024 };
    mockInvoke("charsearch_remove_episode", () => snapshot({ episodes: snapshot().episodes.slice(1), removedScan: offer }));
    const keep = vi.fn(() => snapshot({ episodes: snapshot().episodes.slice(1) }));
    const deleteScan = vi.fn();
    mockInvoke("charsearch_keep_scan", keep);
    mockInvoke("charsearch_delete_scan", deleteScan);
    render(<CharacterSearchPanel active />);
    fireEvent.click(await screen.findByRole("button", { name: "Remove Show - 09.mkv" }));
    fireEvent.click(await screen.findByRole("button", { name: "Keep the saved scan of Show - 09.mkv" }));
    await waitFor(() => expect(keep).toHaveBeenCalled());
    await waitFor(() => expect(screen.queryByText(/Its saved scan still uses/)).toBeNull());
    expect(deleteScan).not.toHaveBeenCalled();
  });

  it("lets the user pick how many scenes sit on a row, and remembers it", async () => {
    window.localStorage.removeItem("charsearch.perRow");
    try {
      mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
      mockInvoke("charsearch_state", () => snapshot());
      const first = render(<CharacterSearchPanel active />);
      expect(await screen.findByText("Found scenes appear here, three to a row.")).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "3 per row" })).toHaveAttribute("aria-checked", "true");
      fireEvent.click(screen.getByRole("radio", { name: "5 per row" }));
      expect(screen.getByRole("radio", { name: "5 per row" })).toHaveAttribute("aria-checked", "true");
      expect(screen.getByText("Found scenes appear here, five to a row.")).toBeInTheDocument();
      expect(window.localStorage.getItem("charsearch.perRow")).toBe("5");
      first.unmount();

      render(<CharacterSearchPanel active />);
      expect(await screen.findByText("Found scenes appear here, five to a row.")).toBeInTheDocument();
      expect(screen.getByRole("radio", { name: "5 per row" })).toHaveAttribute("aria-checked", "true");
    } finally {
      window.localStorage.removeItem("charsearch.perRow");
    }
  });

  it("starts a search with the picked picture, named after it", async () => {
    const start = await renderWithSearch();
    expect(start).toHaveBeenCalledWith({
      characters: [expect.objectContaining({ name: "Character 1", role: "include", references: [KAGUYA_REF] })],
      name: "Kaguya 2",
      searchId: null,
    });
  });

  it("says in the middle what an On this PC search waits for until scenes are really checked", async () => {
    await renderWithSearch();
    const [, scanning] = snapshot().episodes;
    const middle = () => document.querySelector(".charsearch-grid-empty") as HTMLElement;
    const title = () => document.querySelector(".charsearch-results-title");
    const at = (change: Partial<CharSearchSnapshot["episodes"][number]>) =>
      act(() => dispatchTauriEvent("charsearch-state", snapshot({
        episodes: [{ ...scanning, ...change }], activeSearchId: "s1", searches: [SEARCH],
      })));
    expect(middle()).toHaveTextContent("Starting the search");
    sendLines([{ type: "done", searchId: "s1", scored: 0, noReadyEpisodes: true }]);
    at({ status: "detecting", percent: 19.6 });
    expect(middle()).toHaveTextContent("Finding scenes in E10, 19%. Matching starts after that.");
    expect(title()).toHaveTextContent(/^Kaguya 2$/);
    expect(document.querySelector(".charsearch-live-note")).toBeNull();
    expect(screen.queryByText(/0 of 0|0 scenes shown/)).toBeNull();
    at({ status: "scanning", step: "characters", percent: 56 });
    expect(middle()).toHaveTextContent("Recognising characters in E10, 56%. Its matches appear as it goes.");
    // Scenes are being checked, and none matches yet.
    sendLines([clip("1", 10, 0.1, { episodeId: "ep-b" })]);
    await waitFor(() => expect(middle()).toHaveTextContent(/^No scene passes this strictness/));
    expect(screen.getByText("E10 is still scanning; its matches appear as it goes.")).toBeInTheDocument();
  });

  it("says when a pause holds up the scans an On this PC search waits for", async () => {
    await renderWithSearch();
    const [first, , last] = snapshot().episodes;
    const shown = (paused: boolean, episodes: CharSearchSnapshot["episodes"], excludedEpisodes: string[] = []) =>
      act(() => dispatchTauriEvent("charsearch-state", snapshot({
        paused, episodes, scanningEpisodeId: null, activeSearchId: "s1", searches: [{ ...SEARCH, excludedEpisodes }],
      })));
    const title = () => document.querySelector(".charsearch-results-title");
    const held = "Paused: E11 is not scanned yet. Press Resume to go on.";
    const setPaused = vi.fn((_args: unknown) => snapshot({
      episodes: [last], scanningEpisodeId: null, activeSearchId: "s1", searches: [SEARCH],
    }));
    mockInvoke("charsearch_set_paused", setPaused);
    const middle = () => within(screen.getByRole("main", { name: "Found scenes" }));
    const row = () => screen.getByRole("button", { name: /^Kaguya 2/ });
    // No episode is scanned: the status line says it.
    sendLines([{ type: "done", searchId: "s1", scored: 0, noReadyEpisodes: true }]);
    shown(false, [last]);
    expect(title()).toHaveTextContent("No episode is scanned yet. Matches appear here as episodes finish scanning.");
    shown(true, [last]);
    expect(title()).toHaveTextContent(held);
    expect(row()).toHaveTextContent("Paused.");
    expect(document.querySelector(".charsearch-panel .audio-spin")).toBeNull();
    expect(within(sideColumn()).getByRole("button", { name: "Resume" })).toHaveTextContent("Resume");
    expect(middle().getByText("The search is paused")).toBeInTheDocument();
    fireEvent.click(middle().getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(setPaused).toHaveBeenCalledWith({ paused: false }));
    await waitFor(() => expect(row()).not.toHaveTextContent("Paused."));
    // Some are: their result stays, with the pause said under it.
    sendLines([{ type: "started", searchId: "s1" }, clip("1", 10, 0.9), { type: "done", searchId: "s1", elapsedSeconds: 2.7 }]);
    shown(true, [first, last]);
    expect(title()).toHaveTextContent("1 scenes checked.");
    expect(screen.getByText(held)).toBeInTheDocument();
    // An episode the search leaves out does not hold it up.
    shown(true, [first, last], ["ep-c"]);
    expect(screen.queryByText(held)).toBeNull();
  });

  it("fills the grid as scenes arrive and the slider only filters", async () => {
    await renderWithSearch();
    sendLines([
      { type: "started", searchId: "s1", episodeCount: 1 },
      clip("1", 10, 0.9),
      clip("2", 20, 0.55),
      clip("3", 30, 0.2),
      clip("4", 40, 0, { status: "no-character" }),
      { type: "done", searchId: "s1", elapsedSeconds: 2.7, devices: { matcher: "gpu" } },
    ]);
    await waitFor(() => expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(2));
    expect(screen.getByText(/4 scenes checked\. The search took 2\.7 s on graphics card\./)).toBeInTheDocument();
    fireEvent.change(screen.getByRole("slider", { name: "Strictness" }), { target: { value: "0.1" } });
    expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(3); // the no-character scene never shows
    fireEvent.change(screen.getByRole("slider", { name: "Strictness" }), { target: { value: "0.8" } });
    expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(1);
  });

  it("Face must be visible hides back-of-head-only scenes at once and is remembered", async () => {
    window.localStorage.removeItem("charsearch.faceVisible");
    try {
      await renderWithSearch();
      const head = (face: boolean) => ({
        frame: 0, cutout: 0, box: [0, 0, 10, 10], cropBox: null, size: [100, 100], confidence: 0.9,
        character: 0, score: 0.9, junk: [], face,
      });
      sendLines([
        clip("1", 10, 0.9, { characters: [{ score: 0.9 }], detail: { heads: [head(true)] } }),
        clip("2", 20, 0.9, { characters: [{ score: 0.9 }], detail: { heads: [head(false)] } }),
      ]);
      await waitFor(() => expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(2));
      const toggle = screen.getByRole("switch", { name: "Face must be visible" });
      expect(toggle).toHaveAttribute("aria-checked", "false");
      // The test episode's face check has not finished: the note says its scenes stay in.
      expect(screen.getByText(/Faces are not checked yet in 1 episode; its scenes stay in\./)).toBeInTheDocument();
      fireEvent.click(toggle);
      expect(toggle).toHaveAttribute("aria-checked", "true");
      expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(1);
      expect(window.localStorage.getItem("charsearch.faceVisible")).toBe("1");
      fireEvent.click(toggle);
      expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(2);
    } finally {
      window.localStorage.removeItem("charsearch.faceVisible");
    }
  });

  it("plays a clicked scene's padded window and selects with Ctrl and Shift", async () => {
    const render = vi.fn((_args: unknown) => JSON.stringify({ type: "done", sceneId: "x", path: "C:\\cache\\scene.mp4", duration: 1.7, cached: false }));
    mockInvoke("scene_clip_render", render);
    await renderWithSearch();
    sendLines([clip("1", 10, 0.9), clip("2", 20, 0.8), clip("3", 30, 0.7), clip("4", 40, 0.6)]);
    await waitFor(() => expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(4));
    const tiles = () => [...document.querySelectorAll<HTMLButtonElement>(".charsearch-tile .clip-preview-tile")];

    fireEvent.click(tiles()[1]);
    await waitFor(() => expect(render).toHaveBeenCalled());
    expect(render.mock.calls[0][0]).toMatchObject({ start: 20.125, end: 21.8, sourcePath: EPISODE });
    const preview = screen.getByRole("region", { name: "Scene preview" });
    expect(within(preview).getByText(/E09 · 0:20 to 0:22/)).toBeInTheDocument();

    fireEvent.click(tiles()[0], { ctrlKey: true });
    fireEvent.click(tiles()[2], { shiftKey: true });
    expect(screen.getByText("3 selected")).toBeInTheDocument();
    fireEvent.click(tiles()[3], { ctrlKey: true });
    expect(screen.getByText("4 selected")).toBeInTheDocument();
    fireEvent.click(tiles()[3], { ctrlKey: true });
    expect(screen.getByText("3 selected")).toBeInTheDocument();
  });

  it("boxes each head in the preview and adds a clicked head to a card", async () => {
    mockInvoke("scene_clip_render", () => JSON.stringify({ type: "done", sceneId: "x", path: "C:\\cache\\scene.mp4", duration: 1.7, cached: false }));
    const saved = vi.fn(() => "C:\\refs\\head-1.png");
    mockInvoke("charsearch_save_head_reference", saved);
    const head = (cutout: number, junk: string[]) => ({
      frame: 0, cutout, box: [100, 100, 300, 300], cropBox: [90, 90, 310, 310], size: [1280, 720],
      confidence: 0.9, character: 0, score: 0.8, junk,
    });
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, blob: async () => new Blob([new Uint8Array([1])]) })));
    vi.stubGlobal("createImageBitmap", vi.fn(async () => ({ width: 1280, height: 720, close: () => undefined })));
    const drawImage = vi.fn();
    const getContext = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ drawImage } as never);
    const toBlob = vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(function (callback: BlobCallback) {
      callback({ arrayBuffer: async () => new Uint8Array([7, 8]).buffer } as Blob);
    });
    try {
      await renderWithSearch();
      sendLines([clip("1", 10, 0.9, {
        stills: ["C:\\cache\\1_0.jpg", "C:\\cache\\1_1.jpg", "C:\\cache\\1_2.jpg"],
        detail: { heads: [head(0, []), head(1, ["small"]), { ...head(2, []), face: false, faceScore: 0.04 }] },
      })]);
      await waitFor(() => expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(1));
      fireEvent.click(document.querySelector<HTMLButtonElement>(".charsearch-tile .clip-preview-tile")!);
      const preview = screen.getByRole("region", { name: "Scene preview" });
      // No face visible: labelled and shown by default, and offered with a warning.
      const back = within(preview).getByRole("button", { name: /^Head with no face visible: Character 1 0\.80/ });
      expect(back).toHaveTextContent("No face");
      expect(back).not.toBeDisabled();
      fireEvent.click(back);
      expect(within(preview).getByText(/No face, ignored by Only/)).toBeInTheDocument();
      expect(within(preview).getByText(/Back views tend to pull in wrong matches/)).toBeInTheDocument();
      fireEvent.click(back);
      expect(within(preview).queryByRole("button", { name: /Hidden head/ })).toBeNull();
      fireEvent.click(within(preview).getByLabelText(/Show hidden \(1\)/));
      expect(within(preview).getByRole("button", { name: "Hidden head: too small" })).toBeDisabled();
      fireEvent.click(within(preview).getByRole("button", { name: /^Head: Character 1 0\.80/ }));
      fireEvent.click(within(preview).getByRole("menuitem", { name: "Add to Character 1" }));
      // Saved with where it came from, so the search uses the scan's head as it is.
      await waitFor(() => expect(saved).toHaveBeenCalledWith({
        data: [7, 8], head: { still: "C:\\cache\\1_0.jpg", frame: 0, cutout: 0, cropBox: [90, 90, 310, 310] },
      }));
      // The padded head cut-out, at full size.
      expect(drawImage).toHaveBeenCalledWith(expect.anything(), 90, 90, 220, 220, 0, 0, 220, 220);
      await waitFor(() => expect(document.querySelectorAll(".charsearch-ref")).toHaveLength(2));
    } finally {
      getContext.mockRestore();
      toBlob.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("shows the refusal for a picture with no character", async () => {
    await renderWithSearch();
    sendLines([{
      type: "search-error", searchId: "s1", code: "no-character-in-reference", reference: KAGUYA_REF,
      message: "No character found in this image. Use a clear still of the character, taken from the anime itself.",
    }]);
    expect(await screen.findByRole("alert")).toHaveTextContent("No character found in this image.");
    expect(document.querySelector(".charsearch-ref.is-refused")).not.toBeNull();
    expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(0);
  });

  it("names an Include card with no usable picture when the search cannot run", async () => {
    await renderWithSearch();
    sendLines([{
      type: "search-error", searchId: "s1", code: "no-character-in-reference", reference: KAGUYA_REF, blocked: [0],
      refused: [{ character: 0, characterId: "c1", picture: 0, path: KAGUYA_REF }],
      message: "No character found in this image. Use a clear still of the character, taken from the anime itself.",
    }]);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "No character found in the picture on Character 1, so the search did not run.");
    expect(document.querySelector(".charsearch-ref.is-refused")).not.toBeNull();
  });

  it("keeps a refused search in the list with its reason, and Search on the fixed card runs that same search", async () => {
    const start = await renderWithSearch();
    const reason = "No character found in this image. Use a clear still of the character, taken from the anime itself.";
    sendLines([{ type: "search-error", searchId: "s1", code: "no-character-in-reference", reference: KAGUYA_REF, message: reason }]);
    act(() => {
      dispatchTauriEvent("charsearch-state", snapshot({ searches: [{ ...SEARCH, error: reason }], activeSearchId: null }));
    });
    await waitFor(() => expect(document.querySelector(".charsearch-search-list")).not.toBeNull());
    const list = document.querySelector<HTMLElement>(".charsearch-search-list")!;
    expect(within(list).getByText("Kaguya 2")).toBeInTheDocument();
    expect(within(list).getByText(`Did not run: ${reason}`)).toBeInTheDocument();
    // Swap the refused picture for another one and press Search again.
    fireEvent.click(screen.getByRole("button", { name: "Remove this picture of Character 1" }));
    mockInvoke("charsearch_import_reference", () => "C:\\refs\\Kaguya face-ref-2-0.jpg");
    mockDialogOpen.mockResolvedValueOnce(["C:\\pictures\\Kaguya face.jpg"]);
    fireEvent.click(screen.getByRole("button", { name: "Add a picture of Character 1" }));
    await waitFor(() => expect(screen.getByRole("button", { name: /^Search$/ })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: /^Search$/ }));
    await waitFor(() => expect(start).toHaveBeenCalledTimes(2));
    expect(start).toHaveBeenLastCalledWith(expect.objectContaining({
      searchId: "s1",
      characters: [expect.objectContaining({ references: ["C:\\refs\\Kaguya face-ref-2-0.jpg"] })],
    }));
  });

  it("marks a picture the search left out, names its card and picture, and still shows the scenes", async () => {
    await renderWithSearch();
    sendLines([
      { type: "reference-note", searchId: "s1", refused: [{ character: 0, characterId: "c1", picture: 0, path: KAGUYA_REF }], skipped: [] },
      clip("1", 10, 0.9),
    ]);
    await waitFor(() => expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(1));
    expect(screen.getByText("No character found in Character 1, picture 1. The search ran without it.")).toBeInTheDocument();
    const refused = document.querySelector<HTMLElement>(".charsearch-ref.is-refused");
    expect(refused).toHaveAttribute("title", "Picture 1: no character found, the search leaves it out");
    expect(screen.queryByRole("alert")).toBeNull();
    // Removing the picture clears the mark and the message.
    fireEvent.click(screen.getByRole("button", { name: "Remove this picture of Character 1" }));
    await waitFor(() => expect(screen.queryByText(/The search ran without it/)).toBeNull());
  });

  it("pastes into the selected card only, and a paste with no cards starts an Include card", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot());
    let pasted = 0;
    mockInvoke("charsearch_save_pasted_reference", () => `C:\\refs\\pasted-${++pasted}.png`);
    render(<CharacterSearchPanel active />);
    await screen.findByText("Show - 09.mkv", { exact: false });
    const cards = () => [...document.querySelectorAll<HTMLElement>(".charsearch-card")];
    const pictures = (card: HTMLElement) =>
      [...card.querySelectorAll("img")].map((img) => img.getAttribute("src")?.replace(/^.*pasted-(\d)\.png$/, "$1"));

    paste();
    await waitFor(() => expect(cards()).toHaveLength(1));
    expect(within(cards()[0]).getByRole("textbox", { name: "Character name" })).toHaveValue("Character 1");
    expect(within(cards()[0]).getByRole("radio", { name: "Include" })).toHaveAttribute("aria-checked", "true");
    expect(cards()[0]).toHaveClass("is-target");
    await waitFor(() => expect(pictures(cards()[0])).toEqual(["1"]));

    fireEvent.click(screen.getByRole("button", { name: "Add character" }));
    expect(cards()[1]).toHaveClass("is-target"); // a new card is the paste target
    expect(cards()[0]).not.toHaveClass("is-target");
    // The paste hint sits on the selected card only.
    expect(within(cards()[1]).getByText("pastes into this character", { exact: false })).toBeInTheDocument();
    expect(within(cards()[0]).queryByText("pastes into this character", { exact: false })).toBeNull();
    paste();
    await waitFor(() => expect(pictures(cards()[1])).toEqual(["2"]));

    fireEvent.click(cards()[0]);
    expect(cards()[0]).toHaveClass("is-target");
    paste();
    await waitFor(() => expect(pictures(cards()[0])).toEqual(["1", "3"]));
    expect(pictures(cards()[1])).toEqual(["2"]);
  });

  it("applies Include and Exclude to the results at once, without a new search", async () => {
    const pair: CharSavedSearch = {
      id: "s2",
      name: "Kaguya + Miyuki",
      characters: [
        { id: "k", name: "Kaguya", role: "include", references: ["C:\\refs\\k.png"] },
        { id: "m", name: "Miyuki", role: "include", references: ["C:\\refs\\m.png"] },
      ],
      createdAt: 2,
      excludedEpisodes: [],
    };
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot({ searches: [pair] }));
    mockInvoke("charsearch_open_search", () => snapshot({ searches: [pair], activeSearchId: "s2" }));
    const update = vi.fn((args: { characters: CharSavedSearch["characters"] }) =>
      snapshot({ searches: [{ ...pair, characters: args.characters }], activeSearchId: "s2" }));
    mockInvoke("charsearch_update_characters", update);
    const start = vi.fn(() => snapshot());
    mockInvoke("charsearch_start_search", start);
    render(<CharacterSearchPanel active />);
    fireEvent.click(await screen.findByRole("button", { name: /^Kaguya \+ Miyuki/ }));
    sendLines([
      clip("1", 10, 0.9, { searchId: "s2", characters: [{ score: 0.72 }, { score: 0.61 }] }),
      clip("2", 20, 0.9, { searchId: "s2", characters: [{ score: 0.9 }, { score: 0 }] }),
      clip("3", 30, 0.8, { searchId: "s2", characters: [{ score: 0 }, { score: 0.8 }] }),
    ]);
    await waitFor(() => expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(1));
    expect(screen.getByText(/Kaguya 0\.72 · Miyuki 0\.61/)).toBeInTheDocument();

    const miyukiCard = [...document.querySelectorAll<HTMLElement>(".charsearch-card")][1];
    fireEvent.click(within(miyukiCard).getByRole("radio", { name: "Exclude" }));
    await waitFor(() => expect(screen.getByText(/Kaguya 0\.90/)).toBeInTheDocument());
    expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(1);
    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(update.mock.calls[0][0].characters[1]).toMatchObject({ id: "m", role: "exclude" });
    expect(start).not.toHaveBeenCalled();
  });

  it("offers Retry when the heads could not be read, and reads them again", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot());
    let calls = 0;
    const gallery = vi.fn(() => {
      calls += 1;
      if (calls === 1) throw "Reading the heads took more than 2 minutes and was stopped.";
      return { episodeId: "ep-a", facesDone: true, stills: [], heads: [], lookOrder: { clean: [], all: [] }, similar: [], similarScores: [] };
    });
    mockInvoke("charsearch_gallery", gallery);
    render(<CharacterSearchPanel active />);
    fireEvent.click(await screen.findByRole("button", { name: "Heads in Show - 09.mkv" }));
    expect(await screen.findByText(/took more than 2 minutes/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(gallery).toHaveBeenCalledTimes(2));
    expect(await screen.findByText("The scan found no heads in this episode.")).toBeInTheDocument();
    expect(screen.queryByText(/took more than 2 minutes/)).toBeNull();
  });

  it("ends a head gallery that never answers with a message and Retry", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot());
    let calls = 0;
    const gallery = vi.fn(() => {
      calls += 1;
      if (calls === 1) return new Promise(() => undefined); // stuck: no answer at all
      return { episodeId: "ep-a", facesDone: true, stills: [], heads: [], lookOrder: { clean: [], all: [] }, similar: [], similarScores: [] };
    });
    mockInvoke("charsearch_gallery", gallery);
    render(<CharacterSearchPanel active galleryLimitMs={60} />);
    fireEvent.click(await screen.findByRole("button", { name: "Heads in Show - 09.mkv" }));
    expect(await screen.findByText("Reading the heads did not finish in time. Press Retry to try again.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("The scan found no heads in this episode.")).toBeInTheDocument();
    expect(gallery).toHaveBeenCalledTimes(2);
  });

  it("picks heads from an episode's head gallery onto a new card and an existing one", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot());
    const galleryHead = (scene: number, extra: Record<string, unknown> = {}) => ({
      scene, clipId: String(scene), frame: 0, cutout: 0, still: scene, time: 60 + scene,
      box: [100, 100, 300, 300], cropBox: [90, 90, 310, 310], size: [1280, 720], confidence: 0.9, junk: [], face: true, ...extra,
    });
    const gallery = vi.fn(() => ({
      episodeId: "ep-a",
      facesDone: true,
      stills: [0, 1, 2, 3, 4].map((n) => `C:\\cache\\${n}_0.jpg`),
      heads: [galleryHead(0), galleryHead(1), galleryHead(2), galleryHead(3, { junk: ["small"] }), galleryHead(4, { face: false })],
      lookOrder: { clean: [2, 0, 1], all: [2, 0, 4, 1, 3] },
      similar: [[2, 1, 4, 3], [0, 2, 3, 4], [0, 1, 4, 3], [4, 1, 0, 2], [3, 0, 1, 2]],
      similarScores: [[0.9, 0.4, 0.3, 0.1], [0.5, 0.4, 0.3, 0.1], [0.9, 0.4, 0.3, 0.1], [0.5, 0.4, 0.3, 0.1], [0.5, 0.4, 0.3, 0.1]],
    }));
    mockInvoke("charsearch_gallery", gallery);
    let pasted = 0;
    const saved = vi.fn(() => `C:\\refs\\head-${++pasted}.png`);
    mockInvoke("charsearch_save_head_reference", saved);
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, blob: async () => new Blob([new Uint8Array([1])]) })));
    vi.stubGlobal("createImageBitmap", vi.fn(async () => ({ width: 1280, height: 720, close: () => undefined })));
    const getContext = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({ drawImage: () => undefined } as never);
    const toBlob = vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(function (callback: BlobCallback) {
      callback({ arrayBuffer: async () => new Uint8Array([7, 8]).buffer } as Blob);
    });
    const heads = () => [...document.querySelectorAll<HTMLButtonElement>(".charsearch-headtile-face")];
    const times = () => heads().map((tile) => tile.getAttribute("aria-label"));
    try {
      render(<CharacterSearchPanel active />);
      fireEvent.click(await screen.findByRole("button", { name: "Heads in Show - 09.mkv" }));
      await waitFor(() => expect(gallery).toHaveBeenCalledWith({ episodeId: "ep-a" }));
      await waitFor(() => expect(heads()).toHaveLength(3));
      expect(screen.getByText(/3 heads, 2 hidden/)).toBeInTheDocument();
      expect(times()).toEqual(["Head, Scene 1 · 1:00", "Head, Scene 2 · 1:01", "Head, Scene 3 · 1:02"]);

      // Hidden heads on request, labelled with why they are hidden.
      fireEvent.click(screen.getByLabelText("Show hidden (2)"));
      expect(heads()).toHaveLength(5);
      expect(times()[3]).toBe("Head, Scene 4 · 1:03, too small");
      expect(times()[4]).toBe("Head, Scene 5 · 1:04, No face");
      fireEvent.click(screen.getByLabelText("Show hidden (2)"));

      // By look: the saved order, no group names.
      fireEvent.click(screen.getByRole("radio", { name: "By look" }));
      expect(times()[0]).toBe("Head, Scene 3 · 1:02");
      fireEvent.click(screen.getByRole("radio", { name: "Scene order" }));

      // A plain click shows the head in its scene; Find similar lists the closest heads.
      fireEvent.click(heads()[0]);
      const pane = screen.getByRole("region", { name: "Head preview" });
      expect(within(pane).getByText(/E09 · Scene 1 · 1:00/)).toBeInTheDocument();
      fireEvent.click(within(pane).getByRole("button", { name: /Find similar/ }));
      expect(screen.getByText("Looks like the head at 1:00")).toBeInTheDocument();
      expect(times()).toEqual(["Head, Scene 1 · 1:00", "Head, Scene 3 · 1:02", "Head, Scene 2 · 1:01"]);
      expect(heads()[1]).toHaveTextContent("0.90");
      fireEvent.click(screen.getByRole("button", { name: /All heads/ }));

      // Ctrl and Shift select, as on the scene grid; then a new Include card.
      fireEvent.click(heads()[0], { ctrlKey: true });
      fireEvent.click(heads()[1], { shiftKey: true });
      expect(screen.getByText("2 selected")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "New card" }));
      await waitFor(() => expect(saved).toHaveBeenCalledTimes(2));
      expect(saved).toHaveBeenCalledWith({
        data: [7, 8], head: { still: "C:\\cache\\1_0.jpg", frame: 0, cutout: 0, cropBox: [90, 90, 310, 310] },
      });
      await waitFor(() => expect(document.querySelectorAll(".charsearch-ref")).toHaveLength(2));
      expect(screen.getByDisplayValue("Character 1")).toBeInTheDocument();
      expect(screen.queryByText("2 selected")).toBeNull();

      // The corner circle selects too; "Add to" puts it on the existing card.
      fireEvent.click(within(heads()[2].parentElement!).getByRole("button", { name: "Select head" }));
      fireEvent.click(screen.getByRole("button", { name: /^Add to/ }));
      fireEvent.click(screen.getByRole("menuitem", { name: /Character 1/ }));
      await waitFor(() => expect(document.querySelectorAll(".charsearch-ref")).toHaveLength(3));
      expect(screen.getAllByDisplayValue(/^Character/)).toHaveLength(1);

      // Closing goes back to the found scenes.
      fireEvent.click(screen.getByRole("button", { name: "Close the heads and show found scenes" }));
      expect(screen.queryByRole("main", { name: "Heads in this episode" })).toBeNull();
    } finally {
      getContext.mockRestore();
      toBlob.mockRestore();
      vi.unstubAllGlobals();
    }
  });
});

describe("CharacterSearchPanel export", () => {
  const OUT = "C:\\exports";
  const tiles = () => [...document.querySelectorAll<HTMLButtonElement>(".charsearch-tile .clip-preview-tile")];
  const exportPanel = () => screen.getByRole("region", { name: "Export" });

  /** A search showing these scenes. Each fixture scene's padded preview
   * window (start / end) differs from its raw times, so an export that used
   * the preview times would fail the assertions. */
  async function withScenes(lines: CharClipLine[]) {
    await renderWithSearch();
    sendLines(lines);
    await waitFor(() => expect(document.querySelectorAll(".charsearch-tile")).toHaveLength(lines.length));
  }

  afterEach(() => {
    window.localStorage.removeItem("charsearch.exportMerge");
    releaseClipJobs("scene-splitter");
  });

  it("exports the selected scenes with their raw scene times through Scene Splitter's export", async () => {
    let written = 0;
    const exported = vi.fn((_args: unknown) => JSON.stringify({ type: "done", output: `${OUT}\\${++written}.mov` }));
    mockInvoke("clip_export", exported);
    await withScenes([clip("1", 10, 0.9), clip("2", 20, 0.8), clip("3", 30, 0.7)]);

    expect(within(exportPanel()).getByRole("button", { name: "Select scenes to export" })).toBeDisabled();
    // Scene Splitter's own options open in a panel from the row naming the
    // format (ProRes LT to start); Escape closes it.
    expect(within(exportPanel()).queryByRole("group", { name: "Export options" })).toBeNull();
    fireEvent.click(within(exportPanel()).getByRole("button", { name: /^Export format: ProRes LT MOV\. Show/ }));
    const options = within(exportPanel()).getByRole("group", { name: "Export options" });
    expect(within(options).getByText("Export Format")).toBeInTheDocument();
    expect(within(options).getByText("Smooth motion · 2× FPS")).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(within(exportPanel()).queryByRole("group", { name: "Export options" })).toBeNull();
    fireEvent.click(tiles()[0], { ctrlKey: true });
    fireEvent.click(tiles()[2], { ctrlKey: true });
    mockDialogOpen.mockResolvedValueOnce(OUT);
    fireEvent.click(within(exportPanel()).getByRole("button", { name: "Export 2 scenes" }));

    await waitFor(() => expect(screen.getByRole("dialog", { name: "Export progress" })).toHaveTextContent("Exported 2 of 2 clips"));
    expect(exported).toHaveBeenCalledTimes(2);
    expect(exported.mock.calls[0][0]).toEqual({
      clips: [{ source: EPISODE, start: 10, end: 12, index: 0, fps: 24 }],
      outputDir: OUT,
      preset: "prores-lt",
      qualityValue: null,
      rateMode: null,
      bitrateMbps: null,
    });
    expect(exported.mock.calls[1][0]).toMatchObject({ clips: [{ source: EPISODE, start: 30, end: 32, index: 1, fps: 24 }] });
    // Done: the selection clears, as in Scene Splitter.
    expect(within(exportPanel()).getByText("0 selected")).toBeInTheDocument();
  });

  it("merges one episode's scenes into one file in play order, and refuses scenes from two episodes", async () => {
    const merged = vi.fn((_args: unknown) => JSON.stringify({ type: "done", output: `${OUT}\\1.mov` }));
    mockInvoke("clip_export_merged", merged);
    await withScenes([clip("1", 10, 0.9), clip("2", 20, 0.8), clip("5", 50, 0.8, { episodeId: "ep-b" })]);

    fireEvent.click(within(exportPanel()).getByRole("switch", { name: "Merge into one file" }));
    expect(window.localStorage.getItem("charsearch.exportMerge")).toBe("1");
    fireEvent.click(tiles()[1], { ctrlKey: true });
    fireEvent.click(tiles()[0], { ctrlKey: true });
    mockDialogOpen.mockResolvedValueOnce(OUT);
    fireEvent.click(within(exportPanel()).getByRole("button", { name: "Merge 2 scenes into one file" }));

    await waitFor(() => expect(screen.getByRole("dialog", { name: "Export progress" })).toHaveTextContent("Merge complete"));
    expect(merged).toHaveBeenCalledTimes(1);
    expect(merged.mock.calls[0][0]).toMatchObject({
      clips: [
        { source: EPISODE, start: 10, end: 12, index: 1, fps: 24 },
        { source: EPISODE, start: 20, end: 22, index: 2, fps: 24 },
      ],
      outputDir: OUT,
    });
    const dialog = screen.getByRole("dialog", { name: "Export progress" });
    fireEvent.click(within(dialog).getAllByRole("button", { name: "Close" }).at(-1)!);
    expect(screen.queryByRole("dialog", { name: "Export progress" })).toBeNull();

    // A scene from another episode in the selection: merging is refused, with the reason.
    fireEvent.click(tiles()[0], { ctrlKey: true });
    fireEvent.click(tiles()[2], { ctrlKey: true });
    expect(within(exportPanel()).getByText(/these come from 2 episodes\. Select scenes from one episode, or turn off Merge/)).toBeInTheDocument();
    expect(within(exportPanel()).getByRole("button", { name: "Merge 2 scenes into one file" })).toBeDisabled();
    // Merge off: both export as their own files.
    fireEvent.click(within(exportPanel()).getByRole("switch", { name: "Merge into one file" }));
    expect(within(exportPanel()).getByRole("button", { name: "Export 2 scenes" })).not.toBeDisabled();
  });

  it("names a moved or deleted episode file in plain words", async () => {
    mockInvoke("clip_export", () => Promise.reject(`Input file not found: ${EPISODE}`));
    await withScenes([clip("1", 10, 0.9)]);
    fireEvent.click(tiles()[0], { ctrlKey: true });
    mockDialogOpen.mockResolvedValueOnce(OUT);
    fireEvent.click(within(exportPanel()).getByRole("button", { name: "Export 1 scene" }));

    const message = `Show - 09.mkv is no longer at ${EPISODE}. Move it back, or remove the episode and add it again from where it is now.`;
    await waitFor(() => expect(screen.getByRole("dialog", { name: "Export progress" })).toHaveTextContent("Export failed"));
    expect(within(screen.getByRole("dialog", { name: "Export progress" })).getByText(message)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    // Nothing was written: the selection stays for another try.
    expect(within(exportPanel()).getByText("1 selected")).toBeInTheDocument();
  });

  it("stops on Cancel, says so, and keeps the selection", async () => {
    let fail!: (reason: string) => void;
    mockInvoke("clip_export", () => new Promise<string>((_resolve, reject) => {
      fail = reject;
    }));
    // The export-only cancel: the catch-all one would also stop the
    // Interpolate page, tool installs and Scene Splitter's previews.
    const cancel = vi.fn(() => undefined);
    const catchAll = vi.fn(() => undefined);
    mockInvoke("cancel_clip_export", cancel);
    mockInvoke("cancel_clip", catchAll);
    await withScenes([clip("1", 10, 0.9), clip("2", 20, 0.8)]);
    fireEvent.click(tiles()[0], { ctrlKey: true });
    fireEvent.click(tiles()[1], { ctrlKey: true });
    mockDialogOpen.mockResolvedValueOnce(OUT);
    fireEvent.click(within(exportPanel()).getByRole("button", { name: "Export 2 scenes" }));

    await waitFor(() => expect(screen.getByRole("dialog", { name: "Export progress" })).toHaveTextContent("Exporting clip 1 of 2"));
    expect(within(exportPanel()).getByRole("button", { name: "Exporting..." })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel export" }));
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(catchAll).not.toHaveBeenCalled();
    await act(async () => {
      fail("Exporting clip 1/2 cancelled.");
    });

    await waitFor(() => expect(screen.getByRole("dialog", { name: "Export progress" })).toHaveTextContent("Export cancelled"));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(within(exportPanel()).getByText("2 selected")).toBeInTheDocument();
  });

  it("waits while Scene Splitter is finding scenes or exporting", async () => {
    await withScenes([clip("1", 10, 0.9)]);
    fireEvent.click(tiles()[0], { ctrlKey: true });
    act(() => {
      claimClipJobs("scene-splitter");
    });
    expect(within(exportPanel()).getByText("Scene Splitter is finding scenes or exporting. Export here once it finishes.")).toBeInTheDocument();
    expect(within(exportPanel()).getByRole("button", { name: "Export 1 scene" })).toBeDisabled();
    act(() => {
      releaseClipJobs("scene-splitter");
    });
    expect(within(exportPanel()).getByRole("button", { name: "Export 1 scene" })).not.toBeDisabled();
  });
});

describe("CharacterSearchPanel, Gemini route", () => {
  const GEMINI = { keySaved: true, tier: "free" as const };
  const MIXED: CharSavedSearch = {
    id: "g1",
    name: "Kaguya 2, close-up of eyes",
    characters: [{ id: "c1", name: "Character 1", role: "include", references: [KAGUYA_REF] }],
    queries: ["close-up of eyes"],
    route: "gemini",
    clearShots: false,
    createdAt: 1,
    excludedEpisodes: [],
  };

  /** Gemini's answers for one scene: Character 1, then the typed question. */
  function answer(clipId: string, start: number, scores: Array<number | null>): CharClipLine {
    const answered = scores.filter((score): score is number => score != null);
    return clip(clipId, start, answered.length ? Math.max(...answered) : 0, {
      searchId: "g1",
      characters: scores.map((score) => ({ score })),
      detail: { route: "gemini", piece: 1 },
    });
  }

  const tiles = () => document.querySelectorAll(".charsearch-tile");

  /** One character card and one typed question, searched together on Gemini. */
  async function startMixedSearch() {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "gpu" }));
    mockInvoke("charsearch_state", () => snapshot({ gemini: GEMINI }));
    mockInvoke("charsearch_import_reference", () => KAGUYA_REF);
    mockInvoke("scene_clip_render", () => JSON.stringify({ type: "done", sceneId: "x", path: "C:\\cache\\scene.mp4", duration: 1.7, cached: false }));
    const start = vi.fn((_args: unknown) => running());
    mockInvoke("charsearch_start_gemini_search", start);
    const cancel = vi.fn((_args: unknown) => running({ geminiRun: null }));
    mockInvoke("charsearch_cancel_search", cancel);
    render(<CharacterSearchPanel active />);
    await screen.findByText("Show - 09.mkv", { exact: false });
    fireEvent.click(screen.getByRole("radio", { name: "Gemini (your key)" }));
    fireEvent.click(screen.getByRole("button", { name: "Add character" }));
    mockDialogOpen.mockResolvedValueOnce(["C:\\pictures\\Kaguya 2.jpg"]);
    fireEvent.click(screen.getByRole("button", { name: "Add a picture of Character 1" }));
    fireEvent.click(screen.getByRole("button", { name: /^Add words/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Typed question 1" }), { target: { value: " close-up   of eyes " } });
    await waitFor(() => expect(screen.getByRole("button", { name: "Search 3 episodes" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "Search 3 episodes" }));
    await waitFor(() => expect(start).toHaveBeenCalled());
    await screen.findByRole("button", { name: "Cancel" });
    return { start, cancel };
  }

  /** The shell while the Gemini search g1 runs, shown. */
  const running = (overrides: Partial<CharSearchSnapshot> = {}) => snapshot({
    searches: [MIXED], activeSearchId: "g1", gemini: GEMINI,
    geminiRun: { searchId: "g1", running: true, episodes: ["ep-a", "ep-b", "ep-c"] }, ...overrides,
  });
  const resultsTitle = () => document.querySelector(".charsearch-results-title") as HTMLElement;
  /** The empty middle: it has the status until scenes are being checked. */
  const emptyMiddle = () => document.querySelector(".charsearch-grid-empty") as HTMLElement;

  /** The page as it opens with saved searches, on the Gemini route. */
  async function openPage(state: CharSearchSnapshot) {
    window.localStorage.setItem("charsearch.route", "gemini");
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "gpu" }));
    mockInvoke("charsearch_state", () => state);
    render(<CharacterSearchPanel active />);
    await waitFor(() => expect(screen.getByRole("tab", { name: "Searches" })).toBeInTheDocument());
  }

  afterEach(() => {
    window.localStorage.removeItem("charsearch.geminiCharacterStrictness");
    window.localStorage.removeItem("charsearch.geminiWordsStrictness");
    window.localStorage.removeItem("charsearch.route");
  });

  beforeEach(() => {
    mockInvoke("charsearch_set_route", () => snapshot({ gemini: GEMINI }));
  });

  it("shows episodes with only their scenes as ready for Gemini, and as not scanned on this PC", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "gpu" }));
    const base = snapshot().episodes;
    const episodes = [
      { ...base[0], scenesFound: 377, facesDone: false, facesError: "Face check failed: offline" },
      { ...base[1], status: "waiting" as const, percent: null, scenesFound: 407 },
      { ...base[2], status: "detecting" as const, step: "scenes", percent: 30, scenesFound: null },
    ];
    const state = snapshot({ gemini: GEMINI, episodes });
    mockInvoke("charsearch_state", () => state);
    const setRoute = vi.fn(() => state);
    mockInvoke("charsearch_set_route", setRoute);
    render(<CharacterSearchPanel active />);
    expect(await screen.findByText("Not scanned")).toBeInTheDocument();
    expect(screen.getByText("Face check failed: offline")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("radio", { name: "Gemini (your key)" }));
    expect(setRoute).toHaveBeenCalledWith({ route: "gemini" });
    expect(await screen.findByText("407 scenes, ready for Gemini")).toBeInTheDocument();
    expect(screen.getByText("377 scenes, ready for Gemini")).toBeInTheDocument();
    expect(screen.queryByText("Face check failed: offline")).toBeNull();
    expect(screen.getByRole("tab", { name: "Episodes 2/3" })).toBeInTheDocument();
    expect(within(sideColumn()).getByText("Finding scenes in E11 (episode 3 of 3), 30%")).toBeInTheDocument();

    // Every episode has its scenes: the queue has nothing left to say.
    act(() => dispatchTauriEvent("charsearch-state", snapshot({
      gemini: GEMINI, scanningEpisodeId: null, episodes: [episodes[0], episodes[1]],
    })));
    expect(document.querySelector(".charsearch-scan-status")).toBeNull();

    fireEvent.click(screen.getByRole("radio", { name: "On this PC" }));
    await waitFor(() => expect(setRoute).toHaveBeenLastCalledWith({ route: "local" }));
    expect(screen.queryByText("407 scenes, ready for Gemini")).toBeNull();
  });

  it("remembers the picked route and tells the queue before anything is scanned", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "gpu" }));
    const state = vi.fn(() => snapshot({ gemini: GEMINI }));
    mockInvoke("charsearch_state", state);
    const add = vi.fn(() => snapshot({ gemini: GEMINI }));
    mockInvoke("charsearch_add_episodes", add);
    const first = render(<CharacterSearchPanel active />);
    await screen.findByText("Show - 09.mkv", { exact: false });
    fireEvent.click(screen.getByRole("radio", { name: "Gemini (your key)" }));
    first.unmount();

    render(<CharacterSearchPanel active />);
    expect(await screen.findByRole("radio", { name: "Gemini (your key)" })).toHaveAttribute("aria-checked", "true");
    await waitFor(() => expect(state).toHaveBeenLastCalledWith({ clipMode: "gpu", route: "gemini" }));
    mockDialogOpen.mockResolvedValueOnce(["C:\\anime\\Show - 12.mkv"]);
    fireEvent.click(screen.getByRole("button", { name: "Add episodes" }));
    await waitFor(() => expect(add).toHaveBeenCalledWith({
      paths: ["C:\\anime\\Show - 12.mkv"], clipMode: "gpu", route: "gemini",
    }));
  });

  it("opens a saved On this PC search on its own route without changing the remembered one", async () => {
    window.localStorage.setItem("charsearch.route", "gemini");
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "gpu" }));
    const state = snapshot({ gemini: GEMINI, searches: [SEARCH] });
    mockInvoke("charsearch_state", () => state);
    mockInvoke("charsearch_open_search", () => ({ ...state, activeSearchId: "s1" }));
    render(<CharacterSearchPanel active />);
    fireEvent.click(await screen.findByText("Kaguya 2"));
    await waitFor(() => expect(screen.getByRole("radio", { name: "On this PC" })).toHaveAttribute("aria-checked", "true"));
    expect(window.localStorage.getItem("charsearch.route")).toBe("gemini");
  });

  it("asks a character and typed words in one search, then filters the answers per question", async () => {
    const { start, cancel } = await startMixedSearch();
    expect(start).toHaveBeenCalledWith({
      characters: [expect.objectContaining({ name: "Character 1", references: [KAGUYA_REF] })],
      queries: ["close-up of eyes"],
      clearShots: false,
      name: "Kaguya 2, close-up of eyes",
      searchId: null,
      tickedEpisodes: ["ep-a", "ep-b", "ep-c"],
    });

    sendLines([
      { type: "started", searchId: "g1", episodeCount: 1, questions: 2 },
      answer("1", 10, [0.9, 0.1]), // the character
      answer("2", 20, [0.8, 0.7]), // both
      answer("3", 30, [0.1, 0.6]), // the eyes
      answer("4", 40, [0.2, 0.25]), // neither at the 0.30 start
    ]);
    await waitFor(() => expect(tiles()).toHaveLength(3));
    // Each tile names the questions it matched.
    expect(document.querySelector(".charsearch-grid-stage")).toHaveTextContent("Character 1 · close-up of eyes");
    // One strictness per question type, both starting at 0.30.
    expect(screen.getByRole("slider", { name: "Strictness for characters" })).toHaveValue("0.3");
    expect(screen.getByRole("slider", { name: "Strictness for words" })).toHaveValue("0.3");

    // Cancel is there while the search runs.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(cancel).toHaveBeenCalledWith({ searchId: "g1" }));

    const filters = screen.getByRole("group", { name: "Show scenes that match" });
    expect(within(filters).getByRole("button", { name: "All matches (3)" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(within(filters).getByRole("button", { name: "Character 1 (2)" }));
    expect(tiles()).toHaveLength(2);
    expect(within(filters).queryByRole("radiogroup")).toBeNull(); // All / Any only from two questions on
    fireEvent.click(within(filters).getByRole("button", { name: "close-up of eyes (2)" }));
    expect(within(filters).getByRole("radio", { name: "All of these" })).toHaveAttribute("aria-checked", "true");
    expect(tiles()).toHaveLength(1); // both in one scene
    fireEvent.click(within(filters).getByRole("radio", { name: "Any of these" }));
    expect(tiles()).toHaveLength(3);

    // Stricter words: scene 3's eyes (0.60) drop out, the counts follow.
    fireEvent.change(screen.getByRole("slider", { name: "Strictness for words" }), { target: { value: "0.65" } });
    expect(tiles()).toHaveLength(2);
    expect(within(filters).getByRole("button", { name: "close-up of eyes (1)" })).toBeInTheDocument();
    expect(window.localStorage.getItem("charsearch.geminiWordsStrictness")).toBe("0.65");

    // Select all and export act on the filtered view only.
    fireEvent.click(screen.getByRole("button", { name: "Select all" }));
    expect(screen.getByRole("button", { name: "Export 2 scenes" })).toBeInTheDocument();

    // The preview lists Gemini's answer to each question for the scene.
    fireEvent.click(document.querySelector<HTMLButtonElement>(".charsearch-tile .clip-preview-tile")!);
    const answers = await screen.findByRole("list", { name: "Gemini's answers for this scene" });
    expect(answers).toHaveTextContent("Character 1Character0.90");
    expect(answers).toHaveTextContent("close-up of eyesWords0.10");

    sendLines([{ type: "done", searchId: "g1", elapsedSeconds: 20, requests: 1, replayedPieces: 0, unanswered: 0 }]);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull());
  });

  it("says when no episode has its scenes yet", async () => {
    const { cancel } = await startMixedSearch();
    // No job yet: the search waits for the first scenes. Never a blank status.
    const waiting = { ...snapshot().episodes[2], scenesFound: null };
    const finding = { ...waiting, id: "ep-b", path: "C:\\anime\\Show - 10.mkv", status: "detecting" as const, percent: 45 };
    const waitingState = (extra: Partial<CharSearchSnapshot>) =>
      act(() => dispatchTauriEvent("charsearch-state", running({ geminiRun: { searchId: "g1", running: false, episodes: ["ep-b", "ep-c"] }, ...extra })));
    waitingState({ episodes: [finding, waiting] });
    expect(emptyMiddle()).toHaveTextContent("Finding scenes in E10, 45%. Matching starts once they are found.");
    waitingState({ episodes: [waiting], paused: true });
    expect(resultsTitle()).toHaveTextContent("Paused: E11 still needs its scenes. Press Resume to go on.");
    // Cancel is there all along.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(cancel).toHaveBeenCalledWith({ searchId: "g1" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull());
  });

  it("Search resumes a search that a pause holds up, without starting it over", async () => {
    const { start } = await startMixedSearch();
    const waiting = { ...snapshot().episodes[2], scenesFound: null };
    const held = (paused: boolean) => running({
      paused, scanningEpisodeId: null, episodes: [waiting], geminiRun: { searchId: "g1", running: false, episodes: ["ep-c"] },
    });
    const setPaused = vi.fn((_args: unknown) => held(false));
    mockInvoke("charsearch_set_paused", setPaused);
    act(() => dispatchTauriEvent("charsearch-state", held(false)));
    expect(screen.getByRole("button", { name: "Search 1 episode again" })).toBeDisabled();
    act(() => dispatchTauriEvent("charsearch-state", held(true)));
    fireEvent.click(screen.getByRole("button", { name: "Search 1 episode again" }));
    await waitFor(() => expect(setPaused).toHaveBeenCalledWith({ paused: false }));
    await waitFor(() => expect(emptyMiddle()).toHaveTextContent("Waiting to find the scenes of E11"));
    expect(start).toHaveBeenCalledTimes(1);
  });

  it("says in the middle what a Gemini search is at until scenes are really checked", async () => {
    await startMixedSearch();
    const [first, , last] = snapshot().episodes;
    const middle = emptyMiddle;
    const panel = () => screen.getByRole("region", { name: "Character search" });
    const noResultYet = () => {
      expect(panel()).not.toHaveTextContent(/0 of 0|0 scenes shown|Looking for matches/);
      expect(screen.getByText("Higher shows fewer scenes, with fewer mistakes.")).toBeInTheDocument();
      // Said once in the results column: the middle has it, the title does not.
      expect(resultsTitle()).toHaveTextContent(/^Kaguya 2, close-up of eyes$/);
      expect(document.querySelector(".charsearch-gemini-note")).toBeNull();
    };
    const finding = { ...last, status: "detecting" as const, percent: 19.6, scenesFound: null };
    act(() => dispatchTauriEvent("charsearch-state", running({
      episodes: [finding], geminiRun: { searchId: "g1", running: false, episodes: ["ep-c"] },
    })));
    expect(middle()).toHaveTextContent("Finding scenes in E11, 19%. Matching starts once they are found.");
    noResultYet();

    act(() => dispatchTauriEvent("charsearch-state", running({
      scanningEpisodeId: null, episodes: [first], geminiRun: { searchId: "g1", running: true, episodes: ["ep-a"] },
    })));
    const stage = (name: string) => sendLines([{ type: "stage", searchId: "g1", stage: name, episodeId: "ep-a", piece: 1 }]);
    sendLines([{ type: "started", searchId: "g1", episodes: [{ episodeId: "ep-a", scenes: 40, pieces: 4 }] }]);
    stage("building");
    expect(middle()).toHaveTextContent(/^Preparing the video of E09, part 1 of 4/);
    noResultYet();
    stage("waiting");
    expect(middle()).toHaveTextContent(/^Waiting for Google's answers on E09, part 1 of 4/);
    noResultYet();

    // The first answers are in, none of them a match.
    sendLines([
      { type: "progress", searchId: "g1", episodeId: "ep-a", done: 10, total: 40 },
      answer("1", 10, [0.1, 0.1]),
    ]);
    await waitFor(() => expect(middle()).toHaveTextContent("Looking for matches"));
    expect(resultsTitle()).toHaveTextContent("10 of 40 scenes checked.");
    await waitFor(() => expect(screen.getByText("0 of 1 checked scenes match")).toBeInTheDocument());
  });

  it("a paused Gemini search looks paused everywhere, with Resume in the middle and over the list", async () => {
    await startMixedSearch();
    const waiting = { ...snapshot().episodes[2], scenesFound: null };
    const other = { ...SEARCH, id: "s2", name: "Shirogane" };
    const held = (extra: Partial<CharSearchSnapshot> = {}) => running({
      paused: true, scanningEpisodeId: null, episodes: [waiting], searches: [MIXED, other],
      geminiRun: { searchId: "g1", running: false, episodes: ["ep-c"] }, ...extra,
    });
    const setPaused = vi.fn((_args: unknown) => held({ paused: false }));
    mockInvoke("charsearch_set_paused", setPaused);
    mockInvoke("charsearch_open_search", () => held({ activeSearchId: "s2" }));
    const panel = () => screen.getByRole("region", { name: "Character search" });
    const nothingRuns = () => {
      expect(panel()).not.toHaveTextContent(/Running|Looking for matches|will be searched when ready/);
      expect(panel().querySelector(".audio-spin")).toBeNull();
    };
    const row = () => screen.getByRole("button", { name: /^Kaguya 2, close-up of eyes/ });
    const middle = () => within(screen.getByRole("main", { name: "Found scenes" }));

    act(() => dispatchTauriEvent("charsearch-state", held()));
    nothingRuns();
    expect(row()).toHaveTextContent("Paused.");
    expect(resultsTitle()).toHaveTextContent("Paused: E11 still needs its scenes. Press Resume to go on.");
    expect(middle().getByText("The search is paused")).toBeInTheDocument();
    expect(middle().getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    // The button over the list shows its name too.
    expect(within(sideColumn()).getByRole("button", { name: "Resume" })).toHaveTextContent("Resume");

    fireEvent.click(middle().getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(setPaused).toHaveBeenCalledWith({ paused: false }));
    await waitFor(() => expect(emptyMiddle()).toHaveTextContent("Waiting to find the scenes of E11"));
    expect(row()).toHaveTextContent("Running.");
    expect(screen.queryByRole("button", { name: "Resume" })).toBeNull();

    // Another search on screen: the strip of the paused one does not spin either.
    act(() => dispatchTauriEvent("charsearch-state", held()));
    fireEvent.click(screen.getByRole("button", { name: /^Shirogane/ }));
    expect(await screen.findByRole("group", { name: /^Running search|^Paused search/ })).toHaveTextContent("Paused: E11");
    sendLines([{ type: "done", searchId: "s2", elapsedSeconds: 1 }]);
    nothingRuns();
  });

  it("says that a pause holds up the episodes still without scenes while others are searched", async () => {
    await startMixedSearch();
    const [first, , last] = snapshot().episodes;
    const during = (paused: boolean) => running({
      paused, scanningEpisodeId: null, episodes: [first, { ...last, scenesFound: null }],
      geminiRun: { searchId: "g1", running: true, episodes: ["ep-a", "ep-c"] },
    });
    act(() => dispatchTauriEvent("charsearch-state", during(false)));
    sendLines([{ type: "started", searchId: "g1", episodes: [{ episodeId: "ep-a", scenes: 40, pieces: 4 }] }]);
    expect(screen.getByText("1 episode is still waiting for its scenes and will be searched when ready.")).toBeInTheDocument();
    act(() => dispatchTauriEvent("charsearch-state", during(true)));
    expect(screen.getByText("Paused: 1 episode still needs its scenes. Press Resume to go on.")).toBeInTheDocument();
    // The other one is being searched right now, so the search itself runs.
    expect(screen.getByRole("button", { name: /^Kaguya 2, close-up of eyes/ })).toHaveTextContent("Running.");
  });

  it("opening a saved search or switching routes never lifts the pause", async () => {
    const state = running({ paused: true, geminiRun: null, activeSearchId: null, scanningEpisodeId: null });
    const setPaused = vi.fn();
    const open = vi.fn((_args: unknown) => ({ ...state, activeSearchId: "g1" }));
    mockInvoke("charsearch_set_paused", setPaused);
    mockInvoke("charsearch_open_search", open);
    mockInvoke("charsearch_set_route", () => state);
    await openPage(state);
    fireEvent.click(await screen.findByRole("button", { name: /^Kaguya 2, close-up of eyes/ }));
    await waitFor(() => expect(open).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("radio", { name: "On this PC" }));
    fireEvent.click(screen.getByRole("radio", { name: "Gemini (your key)" }));
    expect(setPaused).not.toHaveBeenCalled();
  });

  it("clicking a running search only shows it, with the progress it has", async () => {
    await startMixedSearch();
    const open = vi.fn((_args: unknown) => running());
    mockInvoke("charsearch_open_search", open);
    sendLines([
      { type: "started", searchId: "g1", episodes: [{ episodeId: "ep-a", scenes: 40, pieces: 4 }] },
      { type: "progress", searchId: "g1", episodeId: "ep-a", done: 10, total: 40 },
      { type: "stage", searchId: "g1", stage: "waiting", episodeId: "ep-a", piece: 2 },
    ]);
    expect(resultsTitle()).toHaveTextContent(/Waiting for Google's answers on E09, part 2 of 4.*10 of 40 scenes checked/);
    // Between two of its jobs it is not called finished.
    sendLines([{ type: "done", searchId: "g1", elapsedSeconds: 3 }]);
    expect(emptyMiddle()).toHaveTextContent("Starting the search");
    sendLines([
      { type: "started", searchId: "g1", episodes: [{ episodeId: "ep-a", scenes: 40, pieces: 4 }] },
      { type: "progress", searchId: "g1", episodeId: "ep-a", done: 10, total: 40 },
      { type: "stage", searchId: "g1", stage: "waiting", episodeId: "ep-a", piece: 2 },
    ]);
    fireEvent.click(screen.getByRole("button", { name: /^Kaguya 2, close-up of eyes/ }));
    await waitFor(() => expect(open).toHaveBeenCalledWith({ searchId: "g1", followed: true }));
    expect(resultsTitle()).toHaveTextContent(/Waiting for Google's answers on E09, part 2 of 4.*10 of 40 scenes checked/);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
  });

  it("keeps a running search in sight while another one is open, with Show and Cancel", async () => {
    const { cancel } = await startMixedSearch();
    const other = { ...SEARCH, id: "s2", name: "Shirogane" };
    act(() => dispatchTauriEvent("charsearch-state", running({ searches: [MIXED, other] })));
    const open = vi.fn((args: { searchId: string }) => running({ searches: [MIXED, other], activeSearchId: args.searchId }));
    mockInvoke("charsearch_open_search", open as (args: unknown) => unknown);
    fireEvent.click(screen.getByRole("button", { name: /^Shirogane/ }));
    await waitFor(() => expect(open).toHaveBeenCalledWith({ searchId: "s2", followed: false }));
    expect(cancel).not.toHaveBeenCalled();

    const strip = await screen.findByRole("group", { name: "Running search Kaguya 2, close-up of eyes" });
    sendLines([
      { type: "started", searchId: "g1", episodes: [{ episodeId: "ep-a", scenes: 40, pieces: 4 }] },
      { type: "stage", searchId: "g1", stage: "sending", episodeId: "ep-a", piece: 3 },
    ]);
    expect(strip).toHaveTextContent(/Sending E09, part 3 of 4 to Google/);
    expect(screen.getByRole("button", { name: /^Kaguya 2, close-up of eyes/ })).toHaveTextContent("Running.");
    fireEvent.click(within(strip).getByRole("button", { name: "Show" }));
    await waitFor(() => expect(open).toHaveBeenLastCalledWith({ searchId: "g1", followed: true }));
    expect(emptyMiddle()).toHaveTextContent(/Sending E09, part 3 of 4 to Google/);
    expect(screen.queryByRole("group", { name: /^Running search/ })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /^Shirogane/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel the search Kaguya 2, close-up of eyes" }));
    await waitFor(() => expect(cancel).toHaveBeenCalledWith({ searchId: "g1" }));
  });

  it("has tick boxes before any search, counts the ticked episodes, and names the unticked ones", async () => {
    await openPage(snapshot({ gemini: GEMINI }));
    const start = vi.fn((_args: unknown) => running());
    mockInvoke("charsearch_start_gemini_search", start);
    const box = (episode: string) => screen.getByRole("checkbox", { name: `Include ${episode} in this search` });
    expect(await screen.findByRole("checkbox", { name: "Include Show - 09.mkv in this search" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: /^Add words/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Typed question 1" }), { target: { value: "close-up of eyes" } });
    expect(screen.getByRole("button", { name: "Search 3 episodes" })).toBeEnabled();
    fireEvent.click(box("Show - 10.mkv"));
    fireEvent.click(box("Show - 11.mkv"));
    expect(screen.getByRole("button", { name: "Search 1 episode" })).toBeEnabled();
    fireEvent.click(box("Show - 09.mkv"));
    expect(screen.getByRole("button", { name: "Search" })).toBeDisabled();
    expect(screen.getByText("Tick at least one episode under Episodes.")).toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Typed question 1" }), { key: "Enter" });
    expect(start).not.toHaveBeenCalled();
    fireEvent.click(box("Show - 09.mkv"));
    fireEvent.click(screen.getByRole("button", { name: "Search 1 episode" }));
    await waitFor(() => expect(start).toHaveBeenCalledWith(expect.objectContaining({ tickedEpisodes: ["ep-a"] })));
  });

  it("offers an episode added after the search finished, and sends it only on Search", async () => {
    const { start } = await startMixedSearch();
    sendLines([
      { type: "started", searchId: "g1", episodes: [{ episodeId: "ep-a", scenes: 377, pieces: 4 }] },
      answer("1", 10, [0.9, 0.1]),
      { type: "done", searchId: "g1", elapsedSeconds: 20, requests: 1, replayedPieces: 0, unanswered: 0 },
    ]);
    const [first, second] = snapshot().episodes;
    const added = { ...second, status: "waiting" as const, percent: null, scenesFound: 407 };
    act(() => dispatchTauriEvent("charsearch-state", running({ geminiRun: null, scanningEpisodeId: null, episodes: [first] })));
    expect(screen.getByRole("button", { name: "Search 1 episode again" })).toBeEnabled();
    act(() => dispatchTauriEvent("charsearch-state", running({ geminiRun: null, scanningEpisodeId: null, episodes: [first, added] })));
    expect(screen.getByText("E10 is not searched yet. Press Search to send it too.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: /^Episodes/ }));
    expect(screen.getByText("407 scenes, not searched yet")).toBeInTheDocument();
    expect(screen.getByText("Ready for Gemini")).toBeInTheDocument(); // the searched one

    expect(start).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Search 2 episodes" }));
    await waitFor(() => expect(start).toHaveBeenLastCalledWith(
      expect.objectContaining({ searchId: "g1", tickedEpisodes: ["ep-a", "ep-b"] }),
    ));
  });

  it("shows an episode added during the search as not in it, and a tick or Search takes it in", async () => {
    const { start } = await startMixedSearch();
    const [first, second] = snapshot().episodes;
    const added = { ...second, status: "waiting" as const, percent: null, scenesFound: 407 };
    const during = (excludedEpisodes: string[], asked: string[]) => running({
      scanningEpisodeId: null, episodes: [first, added], searches: [{ ...MIXED, excludedEpisodes }],
      geminiRun: { searchId: "g1", running: true, episodes: asked },
    });
    const tick = vi.fn((_args: unknown) => during([], ["ep-a", "ep-b"]));
    mockInvoke("charsearch_set_episode_included", tick);
    act(() => dispatchTauriEvent("charsearch-state", during(["ep-b"], ["ep-a"])));
    fireEvent.click(screen.getByRole("tab", { name: /^Episodes/ }));
    expect(screen.getByText("407 scenes, not in this search")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Include Show - 10.mkv in this search" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Search 1 episode again" })).toBeDisabled();

    // Ticked while On this PC was chosen: the run does not cover it, and Search offers it.
    act(() => dispatchTauriEvent("charsearch-state", during([], ["ep-a"])));
    expect(screen.getByText("407 scenes, not searched yet")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Search 2 episodes" }));
    await waitFor(() => expect(tick).toHaveBeenCalledWith({ searchId: "g1", episodeId: "ep-b", included: true }));
    expect(await screen.findByText("407 scenes, ready for Gemini")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Search 2 episodes again" })).toBeDisabled();
    expect(start).toHaveBeenCalledTimes(1);
  });

  it("does not count an episode that cannot be searched, and New search keeps the ticks", async () => {
    const [a, b, c] = snapshot().episodes;
    const missing = { ...c, status: "error" as const, error: "The episode file is missing. Was it moved or renamed?" };
    const saved = { ...MIXED, excludedEpisodes: ["ep-b"] };
    const state = running({ searches: [saved], geminiRun: null, episodes: [a, b, missing] });
    await openPage({ ...state, activeSearchId: null });
    mockInvoke("charsearch_open_search", () => state);
    mockInvoke("charsearch_new_search", () => ({ ...state, activeSearchId: null }));
    fireEvent.click(await screen.findByRole("button", { name: /^Kaguya 2, close-up of eyes/ }));
    expect(await screen.findByRole("button", { name: "Search 1 episode again" })).toBeEnabled();
    sendLines([{ type: "started", searchId: "g1" }, { type: "done", searchId: "g1", elapsedSeconds: 3 }]);
    expect(screen.getByText("E11 was left out: The episode file is missing. Was it moved or renamed?")).toBeInTheDocument();
    expect(screen.queryByText(/still waiting for its scenes/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "New search" }));
    fireEvent.click(screen.getByRole("tab", { name: /^Episodes/ }));
    expect(screen.getByRole("checkbox", { name: "Include Show - 10.mkv in this search" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Include Show - 09.mkv in this search" })).toBeChecked();
  });

  it("says that another Gemini search would cancel the running one", async () => {
    await startMixedSearch();
    fireEvent.change(screen.getByRole("textbox", { name: "Typed question 1" }), { target: { value: "a sunset" } });
    expect(screen.getByText(/One Gemini search runs at a time: this one cancels "Kaguya 2, close-up of eyes"/)).toBeInTheDocument();
  });

  it("needs a saved key, and takes up to 6 questions in all", async () => {
    mockInvoke("get_config", () => JSON.stringify({ type: "config", clip_extraction_mode: "cpu" }));
    mockInvoke("charsearch_state", () => snapshot({ gemini: { keySaved: false, tier: "free" } }));
    render(<CharacterSearchPanel active />);
    await screen.findByText("Show - 09.mkv", { exact: false });
    fireEvent.click(screen.getByRole("radio", { name: "Gemini (your key)" }));
    expect(screen.getByText(/Add characters, words or both, up to 6 in all/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Add words/ }));
    expect(screen.getByText("Type what to look for, or remove the empty Words row.")).toBeInTheDocument();
    // No Include / Exclude on a Gemini card: Gemini answers each question on its own.
    fireEvent.click(screen.getByRole("button", { name: "Add character" }));
    expect(screen.queryByRole("radiogroup", { name: /^Scenes with/ })).toBeNull();
    expect(screen.getByText("Character 1 has no picture yet.")).toBeInTheDocument();
    for (let n = 0; n < 4; n += 1) fireEvent.click(screen.getByRole("button", { name: /^Add words/ }));
    expect(screen.getByText("6 of 6")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Add words/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add character" })).toBeNull();
    expect(screen.getByText(/No Gemini key saved yet/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Search 3 episodes" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Remove typed question 5" }));
    expect(screen.getByText("5 of 6")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Add words/ })).toBeInTheDocument();
  });
});
