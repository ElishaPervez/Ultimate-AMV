import type { CharClipLine, CharEpisode, CharJunkReason } from "../../types/charsearch";
import {
  characterScore,
  deviceLabel,
  foundLabel,
  formatDuration,
  geminiCounts,
  geminiCutoff,
  geminiEpisodes,
  geminiMatched,
  geminiQuestions,
  geminiRunNotes,
  geminiScenesLine,
  geminiSearchLine,
  geminiSearchName,
  geminiTags,
  geminiVisible,
  geminiWaitText,
  isNoFace,
  mergeLines,
  newSearchRun,
  pictureProblems,
  reduceSearchLine,
  referenceName,
  resultKey,
  sceneVerdict,
  searchNameFor,
  visibleResults,
  type CastMember,
  type GeminiJoin,
  type GeminiView,
  type SceneResult,
} from "./charSearchResults";

function line(overrides: Partial<CharClipLine> = {}): CharClipLine {
  return {
    type: "clip",
    searchId: "s1",
    episodeId: "ep-a",
    clipId: "0",
    sceneIndex: 0,
    start: 10.125,
    end: 14.79,
    sourceStart: 10,
    sourceEnd: 15,
    score: 0.8,
    status: "scored",
    still: "C:\\still.jpg",
    cached: false,
    ...overrides,
  };
}

function results(lines: CharClipLine[]): Map<string, SceneResult> {
  return mergeLines(new Map(), lines);
}

describe("mergeLines", () => {
  it("keeps one result per scene, the newest line winning", () => {
    const first = results([line({ score: 0.4 })]);
    const second = mergeLines(first, [line({ score: 0.9, cached: true })]);
    expect(second.size).toBe(1);
    expect(second.get(resultKey(line()))?.score).toBe(0.9);
    expect(first.get(resultKey(line()))?.score).toBe(0.4); // the earlier map is untouched
  });

  it("returns the same map when nothing arrived", () => {
    const map = results([line()]);
    expect(mergeLines(map, [])).toBe(map);
  });
});

describe("visibleResults", () => {
  const order = ["ep-a", "ep-b"];
  const all = results([
    line({ episodeId: "ep-b", clipId: "1", start: 5, score: 0.7 }),
    line({ episodeId: "ep-a", clipId: "2", start: 40, score: 0.6 }),
    line({ episodeId: "ep-a", clipId: "1", start: 20, score: 0.95 }),
    line({ episodeId: "ep-a", clipId: "3", start: 60, score: 0.3 }),
    line({ episodeId: "ep-a", clipId: "4", start: 70, score: 0, status: "no-character" }),
    line({ episodeId: "gone", clipId: "1", start: 1, score: 0.99 }),
  ]);

  it("shows scenes at or over the strictness, in episode then time order", () => {
    const shown = visibleResults(all.values(), { threshold: 0.5, episodeOrder: order, excluded: new Set() });
    expect(shown.map((r) => r.key)).toEqual(["ep-a:1", "ep-a:2", "ep-b:1"]);
  });

  it("moving the slider only filters, with no new search", () => {
    const loose = visibleResults(all.values(), { threshold: 0.2, episodeOrder: order, excluded: new Set() });
    const strict = visibleResults(all.values(), { threshold: 0.9, episodeOrder: order, excluded: new Set() });
    expect(loose).toHaveLength(4);
    expect(strict.map((r) => r.key)).toEqual(["ep-a:1"]);
  });

  it("never shows a scene where no character was found, even at the loosest setting", () => {
    const shown = visibleResults(all.values(), { threshold: 0, episodeOrder: order, excluded: new Set() });
    expect(shown.some((r) => r.status === "no-character")).toBe(false);
  });

  it("leaves out unticked episodes and episodes no longer on the page", () => {
    const shown = visibleResults(all.values(), { threshold: 0.5, episodeOrder: order, excluded: new Set(["ep-a"]) });
    expect(shown.map((r) => r.key)).toEqual(["ep-b:1"]);
  });
});

describe("reduceSearchLine", () => {
  it("tracks progress per episode and the device the job reports", () => {
    let run = newSearchRun("s1", 0);
    run = reduceSearchLine(run, { type: "started", searchId: "s1", episodeCount: 2 });
    run = reduceSearchLine(run, { type: "progress", searchId: "s1", episodeId: "ep-a", done: 10, total: 377, devices: { matcher: "gpu" } });
    expect(run.episodes["ep-a"]).toEqual({ done: 10, total: 377 });
    expect(run.device).toBe("gpu");
    run = reduceSearchLine(run, { type: "done", searchId: "s1", elapsedSeconds: 5.2, devices: { matcher: "cpu", detector: "cpu" } });
    expect(run.running).toBe(false);
    expect(run.elapsedSeconds).toBe(5.2);
    expect(run.device).toBe("cpu");
  });

  it("shows the first-run model download, then clears it", () => {
    let run = reduceSearchLine(newSearchRun("s1"), { type: "progress", searchId: "s1", stage: "models", percent: 45.5 });
    expect(run.preparingPercent).toBe(45.5);
    run = reduceSearchLine(run, { type: "progress", searchId: "s1", stage: "models", percent: 100 });
    expect(run.preparingPercent).toBeNull();
  });

  it("keeps a refused picture's message and which picture it was", () => {
    const run = reduceSearchLine(newSearchRun("s1"), {
      type: "search-error",
      searchId: "s1",
      code: "no-character-in-reference",
      reference: "C:\\pics\\wall.png",
      message: "No character found in this image.",
    });
    expect(run.running).toBe(false);
    expect(run.errorCode).toBe("no-character-in-reference");
    expect(run.errorReference).toBe("C:\\pics\\wall.png");
  });

  it("ignores lines of another search", () => {
    const run = newSearchRun("s1");
    expect(reduceSearchLine(run, { type: "done", searchId: "s2" })).toBe(run);
  });

  it("keeps the pictures a running search left out, and keeps running", () => {
    const run = reduceSearchLine(newSearchRun("s1"), {
      type: "reference-note", searchId: "s1",
      refused: [{ character: 1, characterId: "x", picture: 0, path: "C:\\b.png" }, { bad: true }],
      skipped: [{ character: 1, characterId: "x" }],
    });
    expect(run.running).toBe(true);
    expect(run.refused).toEqual([{ character: 1, characterId: "x", picture: 0, path: "C:\\b.png" }]);
    expect(run.skipped).toEqual([{ character: 1, characterId: "x" }]);
  });
});

describe("pictureProblems", () => {
  const cards = [
    { id: "k", name: "Kaguya", references: ["C:\\k1.png", "C:\\k2.png", "C:\\k3.png"] },
    { id: "x", name: "", references: ["C:\\x1.png"] },
  ];
  const refused = (character: number, picture: number, path: string) => ({ character, characterId: character ? "x" : "k", picture, path });

  it("names each left-out picture by card and picture number, and the skipped Exclude card", () => {
    const run = { ...newSearchRun("s1"), refused: [refused(0, 1, "C:\\k2.png"), refused(1, 0, "C:\\x1.png")], skipped: [{ character: 1, characterId: "x" }] };
    const problems = pictureProblems(run, cards);
    expect([...problems.marked]).toEqual(["C:\\k2.png", "C:\\x1.png"]);
    expect(problems.problem).toBeNull();
    expect(problems.warning).toBe(
      "No character found in Kaguya, picture 2; Character 2, picture 1. The search ran without them. Character 2 had no usable picture, so it was left out.");
  });

  it("says the search did not run when an Include card has no usable picture", () => {
    const run = {
      ...newSearchRun("s1"), running: false, error: "x", errorCode: "no-character-in-reference",
      refused: [refused(0, 0, "C:\\k1.png"), refused(0, 1, "C:\\k2.png"), refused(0, 2, "C:\\k3.png")], blocked: [0],
    };
    const problems = pictureProblems(run, cards);
    expect(problems.marked.size).toBe(3);
    expect(problems.problem).toBe(
      "No character found in any of the 3 pictures on Kaguya, so the search did not run. Use a clear still of the character, taken from the anime itself.");
  });

  it("forgets a picture once it is removed from its card", () => {
    const run = { ...newSearchRun("s1"), refused: [refused(0, 1, "C:\\gone.png")] };
    expect(pictureProblems(run, cards)).toEqual({ marked: new Set(), problem: null, warning: null });
    expect(pictureProblems(null, cards).warning).toBeNull();
  });
});

describe("labels", () => {
  it("says which device really ran", () => {
    expect(deviceLabel("gpu")).toBe("on graphics card");
    expect(deviceLabel("cpu")).toBe("on processor");
    expect(deviceLabel(null)).toBeNull();
  });

  it("names a search after the picked picture, not a pasted one", () => {
    expect(referenceName("C:\\data\\references\\Kaguya 2-ref-1794687328942-0.jpg")).toBe("Kaguya 2");
    expect(referenceName("C:\\data\\references\\pasted-1794687328942-0.png")).toBeNull();
  });

  it("formats durations in plain words", () => {
    expect(formatDuration(5.24)).toBe("5.2 s");
    expect(formatDuration(100.4)).toBe("1 min 40 s");
    expect(formatDuration(null)).toBe("");
  });
});

describe("several characters", () => {
  const kaguya: CastMember = { name: "Kaguya", role: "include" };
  const miyuki: CastMember = { name: "Miyuki", role: "include" };
  const scores = (...values: number[]) => values.map((score) => ({ score }));

  it("shows a scene only when every included character appears in it", () => {
    const both = line({ clipId: "1", characters: scores(0.72, 0.61) });
    const onlyKaguya = line({ clipId: "2", characters: scores(0.9, 0) });
    const onlyMiyuki = line({ clipId: "3", characters: scores(0, 0.8) });
    const shown = visibleResults(results([both, onlyKaguya, onlyMiyuki]).values(), {
      threshold: 0.5, episodeOrder: ["ep-a"], excluded: new Set(), cast: [kaguya, miyuki],
    });
    expect(shown.map((r) => r.clipId)).toEqual(["1"]);
    const verdict = sceneVerdict(shown[0], [kaguya, miyuki], 0.5);
    expect(foundLabel(verdict.found)).toBe("Kaguya 0.72 · Miyuki 0.61");
    // The strictness applies to each character: at 0.65 Miyuki no longer counts.
    expect(sceneVerdict(shown[0], [kaguya, miyuki], 0.65).match).toBe(false);
  });

  it("counts each character from its own person, so one face never stands in for two", () => {
    // The scan gave the only face in the scene to Kaguya; Miyuki got nobody.
    const oneFace = line({ characters: [{ score: 0.88, frame: 1, cutout: 0 }, { score: 0 }] });
    expect(sceneVerdict(oneFace as SceneResult, [kaguya, miyuki], 0.5).match).toBe(false);
    expect(sceneVerdict(oneFace as SceneResult, [kaguya], 0.5).match).toBe(true);
  });

  it("drops a scene where an excluded character appears, even with the included ones there", () => {
    const excludeMiyuki: CastMember[] = [kaguya, { name: "Miyuki", role: "exclude" }];
    const together = line({ clipId: "1", characters: scores(0.9, 0.7) });
    const alone = line({ clipId: "2", characters: scores(0.9, 0.3) });
    const shown = visibleResults(results([together, alone]).values(), {
      threshold: 0.5, episodeOrder: ["ep-a"], excluded: new Set(), cast: excludeMiyuki,
    });
    expect(shown.map((r) => r.clipId)).toEqual(["2"]);
    expect(foundLabel(sceneVerdict(shown[0], excludeMiyuki, 0.5).found)).toBe("Kaguya 0.90");
    // Stricter, the weak Miyuki sighting no longer counts against the scene.
    expect(sceneVerdict(together as SceneResult, excludeMiyuki, 0.75).match).toBe(true);
  });

  it("never shows a scene with no character, or anything when no character is included", () => {
    const empty = line({ status: "no-character", score: 0, characters: scores(0) });
    expect(sceneVerdict(empty as SceneResult, [kaguya], 0.05).match).toBe(false);
    const scene = line({ characters: scores(0.9) });
    expect(sceneVerdict(scene as SceneResult, [{ name: "Miyuki", role: "exclude" }], 0.5).match).toBe(false);
  });

  it("reads a one-character line saved before characters existed from its scene score", () => {
    const old = line({ score: 0.8 });
    expect(characterScore(old as SceneResult, 0, 1)).toBe(0.8);
    expect(characterScore(old as SceneResult, 1, 2)).toBeNull();
    expect(sceneVerdict(old as SceneResult, [kaguya], 0.5).match).toBe(true);
  });

  it("names a new search after its characters", () => {
    const card = (name: string, role: "include" | "exclude", picture: string) => ({ name, role, references: [picture] });
    expect(searchNameFor([card("Character 1", "include", "C:\\r\\Kaguya 2-ref-1-0.jpg")])).toBe("Kaguya 2");
    expect(searchNameFor([card("Character 1", "include", "C:\\r\\pasted-1-2.png")])).toBe("");
    expect(searchNameFor([
      card("Kaguya", "include", "C:\\r\\pasted-1-2.png"),
      card("Character 2", "include", "C:\\r\\miyuki 2-ref-3-4.jpg"),
      card("Hayasaka", "exclude", "C:\\r\\pasted-5-6.png"),
    ])).toBe("Kaguya + miyuki 2 without Hayasaka");
  });
});

describe("only these characters", () => {
  const head = (character: number, score: number, junk: CharJunkReason[] = []) => ({
    frame: 0, cutout: 0, box: [0, 0, 10, 10], cropBox: null, size: [100, 100], confidence: 0.9, character, score, junk,
  });
  const cast: CastMember[] = [
    { name: "Kaguya", role: "include" },
    { name: "Hayasaka", role: "exclude" },
  ];
  const scene = (heads: unknown[]) =>
    line({ characters: [{ score: 0.8 }, { score: 0.1 }], detail: { heads } });

  it("keeps a scene only when every counted head is an included character", () => {
    const solo = scene([head(0, 0.8)]);
    const stranger = scene([head(0, 0.8), head(1, 0.2)]);
    const junkStranger = scene([head(0, 0.8), head(1, 0.2, ["small"])]);
    const old = line({ clipId: "9", characters: [{ score: 0.8 }, { score: 0.1 }] });
    const all = results([
      { ...solo, clipId: "1" }, { ...stranger, clipId: "2" }, { ...junkStranger, clipId: "3" }, old,
    ]);
    const options = { threshold: 0.5, episodeOrder: ["ep-a"], excluded: new Set<string>(), cast };
    expect(visibleResults(all.values(), options)).toHaveLength(4);
    const only = visibleResults(all.values(), { ...options, only: true }).map((r) => r.clipId);
    expect(only.sort()).toEqual(["1", "3", "9"]);
  });

  it("ignores heads with no face visible for Only, but not for Include", () => {
    const back = { ...head(1, 0.2), face: false, faceScore: 0.05 };
    const face = { ...head(1, 0.2), face: true, faceScore: 0.8 };
    const unchecked = head(1, 0.2); // the episode's face check has not run yet
    const all = results([
      { ...scene([head(0, 0.8), back]), clipId: "1" },
      { ...scene([head(0, 0.8), face]), clipId: "2" },
      { ...scene([head(0, 0.8), unchecked]), clipId: "3" },
      // The included character seen only from behind still matches her card.
      { ...scene([{ ...head(0, 0.8), face: false }]), clipId: "4" },
    ]);
    const options = { threshold: 0.5, episodeOrder: ["ep-a"], excluded: new Set<string>(), cast };
    expect(visibleResults(all.values(), options)).toHaveLength(4);
    expect(visibleResults(all.values(), { ...options, only: true }).map((r) => r.clipId)).toEqual(["1", "4"]);
    expect(isNoFace(back)).toBe(true);
    expect(isNoFace({ ...back, junk: ["small"] })).toBe(false); // junk wins: hidden, not labelled
    expect(isNoFace(unchecked)).toBe(false);
  });
});

describe("face must be visible", () => {
  const head = (character: number, score: number, face?: boolean) => ({
    frame: 0, cutout: 0, box: [0, 0, 10, 10], cropBox: null, size: [100, 100], confidence: 0.9,
    character, score, junk: [] as CharJunkReason[], ...(face === undefined ? {} : { face }),
  });
  const base = { threshold: 0.5, episodeOrder: ["ep-a"], excluded: new Set<string>() };
  const shownWith = (all: Map<string, SceneResult>, cast: CastMember[], extra: object = {}) =>
    visibleResults(all.values(), { ...base, cast, faceVisible: true, ...extra }).map((r) => r.clipId).sort();

  it("drops scenes where the card is matched only by the back of a head", () => {
    const cast: CastMember[] = [{ name: "Kaguya", role: "include" }];
    const scene = (clipId: string, heads: unknown[]) =>
      line({ clipId, characters: [{ score: 0.8 }], detail: { heads } });
    const all = results([
      scene("1", [head(0, 0.8, true)]),
      scene("2", [head(0, 0.8, false)]),
      // A face shown, but too weak to count at the strictness: only the back of the head clears it.
      scene("3", [head(0, 0.8, false), head(0, 0.3, true)]),
      scene("4", [head(0, 0.8, false), head(0, 0.6, true)]),
      scene("5", [head(0, 0.8)]), // face check not run yet: kept as before
      line({ clipId: "6", characters: [{ score: 0.8 }] }), // no head list: kept
    ]);
    expect(visibleResults(all.values(), { ...base, cast })).toHaveLength(6);
    expect(shownWith(all, cast)).toEqual(["1", "4", "5", "6"]);
  });

  it("needs a face for every Include card and leaves Exclude as it was", () => {
    const cast: CastMember[] = [
      { name: "Kaguya", role: "include" },
      { name: "Miyuki", role: "include" },
      { name: "Hayasaka", role: "exclude" },
    ];
    const scene = (clipId: string, heads: unknown[], exclude = 0.1) =>
      line({ clipId, characters: [{ score: 0.8 }, { score: 0.7 }, { score: exclude }], detail: { heads } });
    const all = results([
      scene("1", [head(0, 0.8, true), head(1, 0.7, true)]),
      scene("2", [head(0, 0.8, true), head(1, 0.7, false)]),
      // The excluded character seen from behind still keeps the scene out.
      scene("3", [head(0, 0.8, true), head(1, 0.7, true), head(2, 0.9, false)], 0.9),
    ]);
    expect(shownWith(all, cast)).toEqual(["1"]);
    expect(shownWith(all, cast, { faceVisible: false })).toEqual(["1", "2"]);
  });

  it("works together with Only these characters", () => {
    const cast: CastMember[] = [{ name: "Kaguya", role: "include" }];
    const scene = (clipId: string, heads: unknown[]) =>
      line({ clipId, characters: [{ score: 0.8 }], detail: { heads } });
    const all = results([
      scene("1", [head(0, 0.8, true)]),
      scene("2", [head(0, 0.8, true), head(0, 0.2, true)]), // someone else, recognised as nobody
      scene("3", [head(0, 0.8, false)]),
    ]);
    expect(shownWith(all, cast, { only: true })).toEqual(["1"]);
  });
});

describe("Gemini route", () => {
  const fold = (lines: Array<{ type: string; [key: string]: unknown }>, now = 0) =>
    lines.reduce((run, item) => reduceSearchLine(run, item, now), newSearchRun("s1", 0));
  const episode = (id: string, extra: Partial<CharEpisode> = {}): CharEpisode => ({
    id, path: `C:\\${id}.mkv`, name: `${id}.mkv`, addedAt: 1, ready: false, sceneCount: null, scenesFound: null,
    scanSeconds: null, scanDevice: null, status: "waiting", percent: null, message: null, device: null, error: null, ...extra,
  });
  const NAMES: Record<string, string> = { "ep-a": "E01", "ep-b": "E02", "ep-c": "E03" };
  const viewOf = (extra: Partial<GeminiView> = {}): GeminiView => ({
    episodeName: (id) => NAMES[id] ?? "?", covers: () => true, waiting: [], failed: [], live: true, now: 0, ...extra,
  });

  it("shows the per-minute wait and clears it on the next progress", () => {
    let run = fold([
      { type: "started", searchId: "s1", episodeCount: 1 },
      { type: "progress", searchId: "s1", episodeId: "ep-a", stage: "gemini", done: 40, total: 409 },
      { type: "wait", searchId: "s1", reason: "rate-limit", seconds: 31 },
    ]);
    expect(run.wait).toEqual({ reason: "rate-limit", seconds: 31 });
    expect(geminiSearchLine(run, 0)).toBe(
      "Waiting for Google's per-minute limit, then going on by itself. 40 of 409 scenes checked.",
    );
    run = reduceSearchLine(run, { type: "progress", searchId: "s1", episodeId: "ep-a", stage: "gemini", done: 80, total: 409 });
    expect(run.wait).toBeNull();
    expect(geminiSearchLine(run, 0)).toBe("Asking Gemini, 80 of 409 scenes checked");
    expect(geminiWaitText({ reason: "offline", seconds: 5 })).toBe("No connection to Google, trying again");
  });

  it("keeps going after a failed part or episode and says so", () => {
    const run = fold([
      { type: "started", searchId: "s1", episodeCount: 2 },
      { type: "piece-error", searchId: "s1", episodeId: "ep-a", message: "Google had a problem." },
      { type: "piece-error", searchId: "s1", episodeId: "ep-a", message: "Google had a problem." },
      { type: "episode-error", searchId: "s1", episodeId: "ep-b", message: "The episode file could not be read." },
      { type: "episode-error", searchId: "s1", episodeId: "ep-b", message: "again" },
      { type: "done", searchId: "s1", elapsedSeconds: 75, requests: 3, replayedPieces: 0, unanswered: 0 },
    ]);
    expect(run.running).toBe(false);
    expect(run.error).toBeNull();
    expect(run.failedPieces).toBe(2);
    expect(run.episodeErrors).toHaveLength(1);
    const failedScan = episode("ep-c", { status: "error", error: "Scene detection failed." });
    const view = viewOf({ live: false, waiting: [episode("ep-d")], failed: [failedScan] });
    expect(geminiRunNotes(run, view)).toEqual([
      "2 parts of episodes could not be checked (Google had a problem). Press Search again to retry them.",
      "E02 was left out: The episode file could not be read.",
      "E03 was left out: Scene detection failed.",
      "1 episode does not have its scenes yet.",
    ]);
    // Unticked since: no word about it any more.
    expect(geminiRunNotes(run, viewOf({ covers: () => false, live: false }))).toHaveLength(1);
    expect(geminiSearchLine(run, 12)).toBe("12 scenes checked. The search took 1 min 15 s.");
  });

  it("tells a waiting episode from one that can never be searched", () => {
    const list = [
      episode("ep-a", { scenesFound: 40 }),
      episode("ep-b"),
      episode("ep-c", { status: "error", error: "The episode file is missing. Was it moved or renamed?" }),
      episode("ep-d"),
    ];
    const { waiting, failed } = geminiEpisodes(list, new Set(["ep-d"]));
    expect(waiting.map((e) => e.id)).toEqual(["ep-b"]);
    expect(failed.map((e) => e.id)).toEqual(["ep-c"]);
    const run = fold([{ type: "started", searchId: "s1", episodes: [{ episodeId: "ep-a", scenes: 40, pieces: 2 }] }]);
    expect(geminiRunNotes(run, viewOf({ waiting, failed }))).toEqual([
      "E03 was left out: The episode file is missing. Was it moved or renamed?",
      "1 episode is still waiting for its scenes and will be searched when ready.",
    ]);
  });

  it("says which part is where, for how long, and how far the search is", () => {
    const started = {
      type: "started", searchId: "s1",
      episodes: [{ episodeId: "ep-a", scenes: 100, pieces: 3 }, { episodeId: "ep-b", scenes: 300, pieces: 12 }],
    };
    const stage = (episodeId: string, piece: number, name: string, extra = {}) =>
      ({ type: "stage", searchId: "s1", stage: name, episodeId, piece, ...extra });
    const say = (lines: Array<{ type: string; [key: string]: unknown }>, extra: Partial<GeminiView> = {}) =>
      geminiSearchLine(fold([started, ...lines], 1000), 0, viewOf({ now: 15_000, ...extra }));
    expect(say([stage("ep-a", 1, "building")])).toBe("Preparing the video of E01, part 1 of 3, 14 s. 0 of 400 scenes checked.");
    expect(say([stage("ep-a", 1, "sending")])).toBe("Sending E01, part 1 of 3 to Google, 14 s. 0 of 400 scenes checked.");
    // The first part still on its way is the one named, not the newest line.
    expect(say([stage("ep-b", 4, "waiting"), stage("ep-a", 2, "waiting"), stage("ep-a", 3, "building")])).toBe(
      "Waiting for Google's answers on E01, part 2 of 3, 14 s. 0 of 400 scenes checked.",
    );
    expect(say([
      stage("ep-a", 2, "waiting"), stage("ep-a", 2, "finished"),
      { type: "progress", searchId: "s1", episodeId: "ep-a", done: 100, total: 100 },
      stage("ep-b", 4, "reading"),
    ])).toBe("Reading the answers for E02, part 4 of 12. 100 of 400 scenes checked.");
    expect(say([stage("ep-a", 1, "retry", { kind: "offline" })])).toBe(
      "No connection to Google, trying again (E01, part 1 of 3). 0 of 400 scenes checked.",
    );
    expect(say([stage("ep-a", 1, "pacing")])).toContain("Waiting for Google's per-minute limit");
    // An unticked episode counts for nothing, and its parts are not named.
    expect(say([stage("ep-a", 1, "waiting"), stage("ep-b", 1, "waiting")], { covers: (id) => id === "ep-b" })).toBe(
      "Waiting for Google's answers on E02, part 1 of 12, 14 s. 0 of 300 scenes checked.",
    );
    // Before the first part and between two: never blank.
    expect(say([])).toBe("Asking Gemini, 0 of 400 scenes checked");
  });

  it("says what a search without any scenes yet is doing", () => {
    const finding = episode("ep-b", { status: "detecting", percent: 45.6 });
    expect(geminiScenesLine(viewOf({ waiting: [episode("ep-a"), finding] }), false)).toBe(
      "Finding scenes in E02, 45%. The search goes on once they are found.",
    );
    expect(geminiScenesLine(viewOf({ waiting: [episode("ep-a")] }), false)).toBe("Waiting to find the scenes of E01");
    expect(geminiScenesLine(viewOf({ waiting: [episode("ep-a"), episode("ep-b")] }), true)).toBe(
      "Paused: 2 episodes still need their scenes. Press Resume above the list to go on.",
    );
  });

  it("says that a search was cancelled and what it keeps", () => {
    const run = fold([{ type: "started", searchId: "s1" }, { type: "cancelled", searchId: "s1" }]);
    expect(run.running).toBe(false);
    expect(geminiSearchLine(run, 0)).toBe("Cancelled before any scene was checked.");
    expect(geminiSearchLine(run, 120)).toBe("Cancelled. 120 scenes checked, and their answers are saved.");
    expect(reduceSearchLine(run, { type: "started", searchId: "s1" }).cancelled).toBe(false);
  });

  it("a new run starts with a clean slate of problems", () => {
    const first = fold([
      { type: "piece-error", searchId: "s1", message: "x" },
      { type: "wait", searchId: "s1", reason: "pace", seconds: 10 },
    ]);
    const next = reduceSearchLine(first, { type: "started", searchId: "s1", episodeCount: 1 });
    expect(next.failedPieces).toBe(0);
    expect(next.pieceError).toBeNull();
    expect(next.wait).toBeNull();
  });

  it("says when every scene came from saved answers and nothing was sent", () => {
    const replay = fold([
      { type: "started", searchId: "s1", episodeCount: 1, replayOnly: true },
      { type: "done", searchId: "s1", elapsedSeconds: 1, requests: 0, replayedPieces: 13, unanswered: 0 },
    ]);
    expect(replay.replayOnly).toBe(true);
    expect(geminiSearchLine(replay, 409)).toBe("409 scenes from saved answers. Nothing was sent to Google.");
    const partial = reduceSearchLine(replay, {
      type: "done", searchId: "s1", elapsedSeconds: 1, requests: 0, replayedPieces: 2, unanswered: 330,
    });
    expect(geminiSearchLine(partial, 79)).toBe(
      "79 scenes from saved answers, 330 still need answers. Press Search to ask Google.",
    );
    const none = reduceSearchLine(replay, {
      type: "done", searchId: "s1", elapsedSeconds: 1, requests: 0, replayedPieces: 0, unanswered: 409,
    });
    expect(geminiSearchLine(none, 0)).toBe("409 scenes still need answers. Press Search to ask Google.");
  });

  it("explains a run with no episode ready yet", () => {
    const opened = fold([{ type: "done", searchId: "s1", noReadyEpisodes: true, replayOnly: true }]);
    const waiting = viewOf({ live: false, waiting: [episode("ep-a"), episode("ep-b")] });
    expect(geminiSearchLine(opened, 0, waiting)).toBe("No episode has its scenes yet. Press Search once they do.");
    expect(geminiRunNotes(opened, waiting)).toEqual([]); // the status line already says it
    const failed = viewOf({ live: false, failed: [episode("ep-a", { status: "error", error: "x" })] });
    expect(geminiSearchLine(opened, 0, failed)).toBe("None of the ticked episodes could be searched.");
    expect(geminiSearchLine(opened, 0, viewOf({ live: false }))).toBe("No episode to search. Add or tick episodes under Episodes.");
  });

});

describe("Gemini questions", () => {
  // One answer per question, in question order; null: not asked yet.
  const gemini = (clipId: string, scores: Array<number | null>, start: number, episodeId = "ep-a") => {
    const answered = scores.filter((score): score is number => score != null);
    return line({
      clipId, episodeId, start,
      score: answered.length ? Math.max(...answered) : null,
      characters: scores.map((score) => ({ score })),
      detail: { route: "gemini", piece: 1 },
    });
  };
  const card = (name: string) => ({ id: name, name, role: "include" as const, references: [`C:\\${name}.png`] });
  // Chinatsu (character), Taiki (character), close-up of eyes (typed).
  const questions = geminiQuestions({ characters: [card("Chinatsu"), card("Taiki")], queries: ["close-up of eyes"] });
  const cutoffs = { character: 0.3, text: 0.5 };
  const base = { questions, cutoffs, episodeOrder: ["ep-a", "ep-b"], excluded: new Set<string>() };
  const all = results([
    gemini("1", [0.9, 0.1, 0.1], 1), // Chinatsu
    gemini("2", [0.8, 0.6, 0.2], 2), // Chinatsu and Taiki
    gemini("3", [0.1, 0.1, 0.45], 3), // eyes at 0.45: under the words cutoff
    gemini("4", [0.35, 0.05, 0.7], 4), // Chinatsu (just) and eyes
    gemini("5", [0.2, 0.2, 0.2], 5), // nothing
    gemini("6", [null, null, 0.9], 6, "ep-b"), // eyes; the characters not asked yet
  ]);
  const ids = (picked: number[], join: GeminiJoin = "all") =>
    geminiVisible(all.values(), { ...base, picked, join }).map((r) => r.clipId);

  it("lists the characters, then the typed questions", () => {
    expect(questions).toEqual([
      { kind: "character", label: "Chinatsu" },
      { kind: "character", label: "Taiki" },
      { kind: "text", label: "close-up of eyes" },
    ]);
    expect(geminiQuestions({ characters: [{ ...card("x"), name: " " }], queries: undefined })).toEqual([
      { kind: "character", label: "Character 1" },
    ]);
    expect(geminiCutoff(questions[0], cutoffs)).toBe(0.3);
    expect(geminiCutoff(questions[2], cutoffs)).toBe(0.5);
  });

  it("judges each question at its own type's strictness; unanswered is no match", () => {
    expect(geminiMatched(all.get(resultKey(gemini("4", [], 4)))!, questions, cutoffs)).toEqual([true, false, true]);
    expect(geminiMatched(all.get(resultKey(gemini("3", [], 3)))!, questions, cutoffs)).toEqual([false, false, false]);
    expect(geminiMatched(all.get(resultKey(gemini("6", [], 6, "ep-b")))!, questions, cutoffs)).toEqual([false, false, true]);
  });

  it("shows all matches with nothing picked, then All of these or Any of these", () => {
    expect(ids([])).toEqual(["1", "2", "4", "6"]);
    expect(ids([0])).toEqual(["1", "2", "4"]);
    expect(ids([0, 1], "all")).toEqual(["2"]); // two characters together
    expect(ids([1, 2], "any")).toEqual(["2", "4", "6"]);
    expect(ids([0, 2], "all")).toEqual(["4"]);
    // Looser words: scene 3's eyes count too.
    expect(geminiVisible(all.values(), { ...base, cutoffs: { character: 0.3, text: 0.4 }, picked: [2], join: "all" })
      .map((r) => r.clipId)).toEqual(["3", "4", "6"]);
    // An episode left out of the search is left out of every view.
    expect(geminiVisible(all.values(), { ...base, excluded: new Set(["ep-b"]), picked: [], join: "all" })
      .map((r) => r.clipId)).toEqual(["1", "2", "4"]);
  });

  it("counts matches per question and in all, and tags each scene", () => {
    expect(geminiCounts(all.values(), base)).toEqual({ perQuestion: [3, 1, 2], any: 4 });
    expect(geminiCounts(all.values(), { ...base, excluded: new Set(["ep-b"]) })).toEqual({ perQuestion: [3, 1, 1], any: 3 });
    expect(geminiTags(all.get(resultKey(gemini("2", [], 2)))!, questions, cutoffs)).toBe("Chinatsu · Taiki");
    expect(geminiTags(all.get(resultKey(gemini("4", [], 4)))!, questions, cutoffs)).toBe("Chinatsu · close-up of eyes");
  });

  it("names a search after its characters, then its typed questions", () => {
    const exclude = { ...card("Taiki"), role: "exclude" as const };
    expect(geminiSearchName([card("Chinatsu"), exclude], ["close-up of eyes"])).toBe("Chinatsu + Taiki, close-up of eyes");
    expect(geminiSearchName([], ["rain at night", "eyes"])).toBe("rain at night, eyes");
    expect(geminiSearchName([card("Chinatsu")], [])).toBe("Chinatsu");
  });
});
