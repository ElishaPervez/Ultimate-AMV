import type {
  CharClipLine,
  CharEpisode,
  CharHead,
  CharJunkReason,
  CharRole,
  CharRoute,
  CharSavedSearch,
} from "../../types/charsearch";

/** One scene's latest result for the shown search. */
export type SceneResult = CharClipLine & { key: string };

export function resultKey(line: Pick<CharClipLine, "episodeId" | "clipId">): string {
  return `${line.episodeId}:${line.clipId}`;
}

/** Lines arrive from both the search job and the live scan; the newest line
 * for a scene wins, so a replayed line never duplicates a tile. */
export function mergeLines(current: Map<string, SceneResult>, lines: CharClipLine[]): Map<string, SceneResult> {
  if (lines.length === 0) return current;
  const next = new Map(current);
  for (const line of lines) {
    const key = resultKey(line);
    next.set(key, { ...line, key });
  }
  return next;
}

export function isMatch(result: SceneResult, threshold: number): boolean {
  return result.status === "scored" && typeof result.score === "number" && result.score >= threshold;
}

/** A character card as the matching rules see it. */
export type CastMember = { name: string; role: CharRole };

/** One character's score in one scene (its best assigned person), or null
 * when the scene line has none for it. Lines saved before character cards
 * carry only the scene score, which is the one character's score. */
export function characterScore(result: SceneResult, index: number, castSize: number): number | null {
  const entry = result.characters?.[index];
  if (entry && typeof entry.score === "number") return entry.score;
  if (!result.characters && castSize === 1 && index === 0 && typeof result.score === "number") return result.score;
  return null;
}

export type SceneVerdict = {
  match: boolean;
  /** Included characters found in the scene, in card order. */
  found: Array<{ name: string; score: number }>;
};

/**
 * The search's rules for one scene. Each person the scan found was already
 * given to the one character it is closest to, so one face never counts for
 * two characters. The scene matches when EVERY included character clears the
 * strictness somewhere in the scene and NO excluded character does. A scene
 * with no character found never matches, and neither does a search with no
 * included character.
 */
export function sceneVerdict(result: SceneResult, cast: CastMember[], threshold: number): SceneVerdict {
  const found: SceneVerdict["found"] = [];
  if (result.status !== "scored") return { match: false, found };
  let match = true;
  let included = 0;
  cast.forEach((member, index) => {
    const score = characterScore(result, index, cast.length);
    const present = score != null && score >= threshold;
    if (member.role === "exclude") {
      if (present) match = false;
      return;
    }
    included += 1;
    if (present) found.push({ name: member.name, score: score! });
    else match = false;
  });
  return { match: match && included > 0, found };
}

/** Every head the scan found in a scene, or null for lines saved before
 * scene lines listed heads. */
export function sceneHeads(result: SceneResult): CharHead[] | null {
  const heads = result.detail?.heads;
  return Array.isArray(heads) ? (heads as CharHead[]) : null;
}

export const JUNK_LABELS: Record<CharJunkReason, string> = {
  small: "too small",
  unsure: "unclear",
  cutoff: "cut off",
};

/** A head that is not junk but shows no face (the back of a head, a face
 * hidden): it still matches cards, and only "Only" ignores it. False until
 * the episode's face check has run. */
export function isNoFace(head: CharHead): boolean {
  return head.junk.length === 0 && head.face === false;
}

/**
 * "Only these characters": on top of the normal rules, every head that is
 * not junk and shows a face must be one of the included characters at the
 * strictness. A head closest to an excluded card, or closest to nobody well
 * enough, keeps the scene out. Heads with no face visible are ignored once
 * the episode's face check has run; before that they count as today. Lines
 * without a head list cannot be judged and pass on the normal rules alone.
 */
export function onlyCast(result: SceneResult, cast: CastMember[], threshold: number): boolean {
  const heads = sceneHeads(result);
  if (!heads) return true;
  return heads.every((head) => {
    if (head.junk.length > 0 || head.face === false) return true;
    const member = cast[head.character];
    return member?.role === "include" && head.score >= threshold;
  });
}

/**
 * "Face must be visible": on top of the normal rules, every included
 * character must be matched in the scene by at least one head that shows a
 * face, at the strictness. A scene where an included character is matched
 * only through heads with no face visible (the back of a head) is left out.
 * Heads of an episode whose face check has not run yet count as faces, as
 * before the check existed. Exclude cards are unchanged. Lines without a
 * head list cannot be judged and pass on the normal rules alone.
 */
export function facesShown(result: SceneResult, cast: CastMember[], threshold: number): boolean {
  const heads = sceneHeads(result);
  if (!heads) return true;
  return cast.every((member, index) => {
    if (member.role !== "include") return true;
    return heads.some((head) => head.character === index && head.face !== false && head.score >= threshold);
  });
}

/** "Kaguya 0.72 · Miyuki 0.61": which included characters a scene matched. */
export function foundLabel(found: SceneVerdict["found"]): string {
  return found.map((item) => `${item.name} ${item.score.toFixed(2)}`).join(" · ");
}

/** The tiles to show: scenes that pass the search's rules at the strictness
 * cutoff, from episodes the search covers, in episode order and then time
 * order. A scene where no character was found is never shown, whatever the
 * cutoff. Without a cast the scene score alone decides. */
export function visibleResults(
  results: Iterable<SceneResult>,
  options: {
    threshold: number;
    episodeOrder: string[];
    excluded: Set<string>;
    cast?: CastMember[];
    only?: boolean;
    faceVisible?: boolean;
  },
): SceneResult[] {
  const rank = new Map(options.episodeOrder.map((id, index) => [id, index]));
  const shown: SceneResult[] = [];
  for (const result of results) {
    if (!rank.has(result.episodeId) || options.excluded.has(result.episodeId)) continue;
    const match = options.cast
      ? sceneVerdict(result, options.cast, options.threshold).match &&
        (!options.only || onlyCast(result, options.cast, options.threshold)) &&
        (!options.faceVisible || facesShown(result, options.cast, options.threshold))
      : isMatch(result, options.threshold);
    if (match) shown.push(result);
  }
  shown.sort((a, b) => (rank.get(a.episodeId)! - rank.get(b.episodeId)!) || a.start - b.start);
  return shown;
}

export type SearchRun = {
  searchId: string;
  running: boolean;
  startedAt: number;
  /** Scenes checked so far per episode, and each episode's scene count (and,
   * for Gemini, in how many pieces it goes out). */
  episodes: Record<string, { done: number; total: number; pieces?: number }>;
  episodeCount: number | null;
  /** First run only: percent of the model download, while it runs. */
  preparingPercent: number | null;
  elapsedSeconds: number | null;
  /** What the matcher really ran on ("gpu" / "cpu"), from the job's own report. */
  device: string | null;
  error: string | null;
  errorCode: string | null;
  /** The picture a "no character found" refusal names. */
  errorReference: string | null;
  /** Pictures the search left out: no character was found in them. */
  refused: RefusedPicture[];
  /** Exclude cards left out: none of their pictures shows a character. */
  skipped: SkippedCard[];
  /** Include cards with no usable picture: the search did not run (card numbers). */
  blocked: number[];
  noReadyEpisodes: boolean;
  /** Gemini route: what the run is waiting for right now ("rate-limit",
   * "pace", "server", "offline"), cleared by the next progress. */
  wait: GeminiWait | null;
  /** Gemini route: parts of episodes that could not be checked this run. */
  failedPieces: number;
  pieceError: string | null;
  /** Gemini route: episodes that could not be searched, with the reason. */
  episodeErrors: Array<{ episodeId: string; message: string }>;
  /** Gemini route: where each piece still on its way is, by "episode:piece". */
  pieces: Record<string, GeminiPiece>;
  /** The user cancelled this run. */
  cancelled: boolean;
  /** Gemini route, at the end: requests sent, parts shown from saved answers,
   * scenes never checked (a saved search opened without asking Google). */
  requests: number | null;
  replayedPieces: number | null;
  unanswered: number | null;
  /** Gemini route: this run only shows saved answers (a saved search opened). */
  replayOnly: boolean;
};

export type GeminiWait = { reason: string; seconds: number };

/** One piece of an episode on its way through a Gemini search (the job's
 * stage lines, backend gemini_video). */
export type GeminiPiece = {
  episodeId: string;
  /** 1-based, as shown. */
  piece: number;
  /** "building" | "built" | "kept" | "pacing" | "sending" | "waiting" | "retry" | "reading" */
  stage: string;
  /** Why it is being sent again ("offline", "server", "rate-limit"). */
  kind: string | null;
  /** When it entered this stage (ms since 1970). */
  since: number;
};

/** A card picture the search job left out (backend jobs.prepare_reference). */
export type RefusedPicture = { character: number; characterId: string; picture: number; path: string };
export type SkippedCard = { character: number; characterId: string };

export function newSearchRun(searchId: string, now = Date.now()): SearchRun {
  return {
    searchId,
    running: true,
    startedAt: now,
    episodes: {},
    episodeCount: null,
    preparingPercent: null,
    elapsedSeconds: null,
    device: null,
    error: null,
    errorCode: null,
    errorReference: null,
    refused: [],
    skipped: [],
    blocked: [],
    noReadyEpisodes: false,
    wait: null,
    failedPieces: 0,
    pieceError: null,
    episodeErrors: [],
    pieces: {},
    cancelled: false,
    requests: null,
    replayedPieces: null,
    unanswered: null,
    replayOnly: false,
  };
}

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function refusedList(value: unknown): RefusedPicture[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is RefusedPicture =>
    Boolean(item) && typeof item.path === "string" && typeof item.picture === "number" && typeof item.character === "number");
}

function skippedList(value: unknown): SkippedCard[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is SkippedCard => Boolean(item) && typeof item.character === "number");
}

function text(value: unknown): string | null {
  return typeof value === "string" && value ? value : null;
}

function deviceOf(line: Record<string, unknown>): string | null {
  const devices = line.devices as Record<string, unknown> | undefined;
  return text(devices?.matcher) ?? text(devices?.detector);
}

/** Every episode of a starting run at nothing done, so the totals are right
 * from the first moment (Gemini; an On this PC run reports them as it goes). */
function startedEpisodes(value: unknown): SearchRun["episodes"] {
  const episodes: SearchRun["episodes"] = {};
  if (!Array.isArray(value)) return episodes;
  for (const item of value) {
    const episodeId = text(item?.episodeId);
    if (episodeId) episodes[episodeId] = { done: 0, total: count(item.scenes) ?? 0, pieces: count(item.pieces) ?? undefined };
  }
  return episodes;
}

/** Stages in which a piece is no longer on its way. */
const PIECE_ENDS = new Set(["finished", "failed", "dropped"]);

function movePiece(run: SearchRun, line: Record<string, unknown>, now: number): SearchRun {
  const episodeId = text(line.episodeId);
  const piece = count(line.piece);
  const stage = text(line.stage);
  if (!episodeId || piece == null || !stage) return run;
  const key = `${episodeId}:${piece}`;
  const pieces = { ...run.pieces };
  if (PIECE_ENDS.has(stage)) {
    delete pieces[key];
    return { ...run, pieces };
  }
  const before = pieces[key];
  const since = before?.stage === stage ? before.since : now;
  pieces[key] = { episodeId, piece, stage, kind: text(line.kind), since };
  // Google is being talked to again.
  const wait = stage === "sending" || stage === "waiting" || stage === "reading" ? null : run.wait;
  return { ...run, pieces, wait };
}

/** Fold one search-job line (or a scan job's search error) into the run. */
export function reduceSearchLine(
  run: SearchRun,
  line: { type: string; [key: string]: unknown },
  now = Date.now(),
): SearchRun {
  if (line.searchId !== undefined && line.searchId !== run.searchId) return run;
  switch (line.type) {
    case "started":
      return {
        ...run,
        running: true,
        episodes: startedEpisodes(line.episodes),
        episodeCount: typeof line.episodeCount === "number" ? line.episodeCount : null,
        // A Gemini search runs again by itself when more episodes get their
        // scenes: each run reports its own problems.
        wait: null,
        failedPieces: 0,
        pieceError: null,
        episodeErrors: [],
        pieces: {},
        cancelled: false,
        noReadyEpisodes: false,
        error: null,
        errorCode: null,
        replayOnly: line.replayOnly === true,
      };
    case "stage":
      return movePiece(run, line, now);
    case "progress": {
      if (line.stage === "models") {
        const percent = typeof line.percent === "number" ? line.percent : 0;
        return { ...run, preparingPercent: percent >= 100 ? null : percent };
      }
      const episodeId = text(line.episodeId);
      if (!episodeId || typeof line.done !== "number" || typeof line.total !== "number") return run;
      return {
        ...run,
        episodes: { ...run.episodes, [episodeId]: { ...run.episodes[episodeId], done: line.done, total: line.total } },
        device: deviceOf(line) ?? run.device,
        wait: null,
      };
    }
    case "wait": {
      const reason = text(line.reason);
      return reason ? { ...run, wait: { reason, seconds: count(line.seconds) ?? 0 } } : run;
    }
    case "piece-error":
      return { ...run, failedPieces: run.failedPieces + 1, pieceError: text(line.message) ?? run.pieceError };
    case "episode-error": {
      const episodeId = text(line.episodeId);
      if (!episodeId || run.episodeErrors.some((item) => item.episodeId === episodeId)) return run;
      return {
        ...run,
        episodeErrors: [...run.episodeErrors, { episodeId, message: text(line.message) ?? "It could not be searched." }],
      };
    }
    case "done":
      return {
        ...run,
        running: false,
        wait: null,
        pieces: {},
        elapsedSeconds: typeof line.elapsedSeconds === "number" ? line.elapsedSeconds : run.elapsedSeconds,
        device: deviceOf(line) ?? run.device,
        noReadyEpisodes: line.noReadyEpisodes === true,
        requests: count(line.requests),
        replayedPieces: count(line.replayedPieces),
        unanswered: count(line.unanswered),
        replayOnly: typeof line.replayOnly === "boolean" ? line.replayOnly : run.replayOnly,
      };
    case "cancelled":
      return { ...run, running: false, wait: null, pieces: {}, cancelled: true };
    case "reference-note":
      // The search goes on without the pictures it names.
      return { ...run, refused: refusedList(line.refused), skipped: skippedList(line.skipped) };
    case "error":
    case "search-error":
      return {
        ...run,
        running: false,
        wait: null,
        pieces: {},
        error: text(line.message) ?? "The search failed.",
        errorCode: text(line.code),
        errorReference: text(line.reference),
        refused: line.type === "search-error" && Array.isArray(line.refused) ? refusedList(line.refused) : run.refused,
        blocked: Array.isArray(line.blocked) ? line.blocked.filter((n): n is number => typeof n === "number") : run.blocked,
      };
    default:
      return run;
  }
}

export type PictureProblems = {
  /** Card pictures to mark: no character was found in them. */
  marked: Set<string>;
  /** The search did not run (an Include card has no usable picture). */
  problem: string | null;
  /** The search ran without some pictures, or without an Exclude card. */
  warning: string | null;
};

const NO_PROBLEMS: PictureProblems = { marked: new Set(), problem: null, warning: null };

/**
 * What the cards show about the last run's left-out pictures, named by card
 * and picture number as the cards are now. A picture already removed from
 * its card is not mentioned any more.
 */
export function pictureProblems(
  run: SearchRun | null,
  cards: Array<{ id: string; name: string; references: string[] }>,
): PictureProblems {
  if (!run) return NO_PROBLEMS;
  const cardName = (index: number) => cards[index].name.trim() || `Character ${index + 1}`;
  const place = (path: string) => {
    for (let index = 0; index < cards.length; index += 1) {
      const picture = cards[index].references.indexOf(path);
      if (picture >= 0) return { card: index, picture: picture + 1 };
    }
    return null;
  };
  const refused = run.refused.flatMap((item) => {
    const at = place(item.path);
    return at ? [{ item, at }] : [];
  });
  const marked = new Set(refused.map(({ item }) => item.path));

  if (run.errorCode === "no-character-in-reference") {
    if (run.blocked.length === 0) {
      // An error line from before pictures were left out one by one: it names one picture.
      if (!run.errorReference || !place(run.errorReference)) return NO_PROBLEMS;
      return { marked: new Set([run.errorReference]), problem: run.error, warning: null };
    }
    const pieces = run.blocked.flatMap((number) => {
      const mine = refused.filter(({ item }) => item.character === number);
      if (mine.length === 0) return [];
      const name = cardName(mine[0].at.card);
      return [mine.length === 1 ? `the picture on ${name}` : `any of the ${mine.length} pictures on ${name}`];
    });
    if (pieces.length === 0) return NO_PROBLEMS;
    return {
      marked,
      problem: `No character found in ${pieces.join(" or in ")}, so the search did not run. Use a clear still of the character, taken from the anime itself.`,
      warning: null,
    };
  }

  if (refused.length === 0) return NO_PROBLEMS;
  const labels = refused.map(({ at }) => `${cardName(at.card)}, picture ${at.picture}`);
  let warning = `No character found in ${labels.join("; ")}. The search ran without ${labels.length === 1 ? "it" : "them"}.`;
  const left = run.skipped.flatMap((skipped) => {
    const mine = refused.find(({ item }) => item.character === skipped.character);
    return mine ? [cardName(mine.at.card)] : [];
  });
  if (left.length > 0) {
    warning += ` ${left.join(" and ")} had no usable picture, so ${left.length === 1 ? "it was" : "they were"} left out.`;
  }
  return { marked, problem: null, warning };
}

/** One question of a Gemini search, in the order the job scores them: the
 * character cards, then the typed questions (backend gemini_video). */
export type GeminiQuestion = { kind: "character" | "text"; label: string };
/** Each question type has its own strictness. */
export type GeminiCutoffs = { character: number; text: number };
/** Two or more questions picked: scenes matching every one, or at least one. */
export type GeminiJoin = "all" | "any";

export function geminiQuestions(search: Pick<CharSavedSearch, "characters" | "queries">): GeminiQuestion[] {
  return [
    ...search.characters.map((card, index): GeminiQuestion => ({
      kind: "character",
      label: card.name.trim() || `Character ${index + 1}`,
    })),
    ...(search.queries ?? []).map((text): GeminiQuestion => ({ kind: "text", label: text })),
  ];
}

export function geminiCutoff(question: GeminiQuestion, cutoffs: GeminiCutoffs): number {
  return question.kind === "text" ? cutoffs.text : cutoffs.character;
}

/** Whether the scene matched each question, at that question type's strictness.
 * A question with no answer for the scene yet is not a match. */
export function geminiMatched(result: SceneResult, questions: GeminiQuestion[], cutoffs: GeminiCutoffs): boolean[] {
  return questions.map((question, index) => {
    const score = result.characters?.[index]?.score;
    return result.status === "scored" && typeof score === "number" && score >= geminiCutoff(question, cutoffs);
  });
}

/** The scenes a Gemini search shows: with no question picked, every scene
 * that matched any question ("All matches"); with questions picked, scenes
 * matching all of them or any of them. Episode order, then time order. */
export function geminiVisible(
  results: Iterable<SceneResult>,
  options: {
    questions: GeminiQuestion[];
    cutoffs: GeminiCutoffs;
    picked: number[];
    join: GeminiJoin;
    episodeOrder: string[];
    excluded: Set<string>;
  },
): SceneResult[] {
  const rank = new Map(options.episodeOrder.map((id, index) => [id, index]));
  const picked = options.picked.filter((index) => index >= 0 && index < options.questions.length);
  const shown: SceneResult[] = [];
  for (const result of results) {
    if (!rank.has(result.episodeId) || options.excluded.has(result.episodeId)) continue;
    const matched = geminiMatched(result, options.questions, options.cutoffs);
    const match = picked.length === 0
      ? matched.some(Boolean)
      : options.join === "all"
        ? picked.every((index) => matched[index])
        : picked.some((index) => matched[index]);
    if (match) shown.push(result);
  }
  shown.sort((a, b) => (rank.get(a.episodeId)! - rank.get(b.episodeId)!) || a.start - b.start);
  return shown;
}

/** Matches per question, and scenes matching any question, over the
 * episodes the search covers. */
export function geminiCounts(
  results: Iterable<SceneResult>,
  options: { questions: GeminiQuestion[]; cutoffs: GeminiCutoffs; episodeOrder: string[]; excluded: Set<string> },
): { perQuestion: number[]; any: number } {
  const covered = new Set(options.episodeOrder);
  const perQuestion = options.questions.map(() => 0);
  let any = 0;
  for (const result of results) {
    if (!covered.has(result.episodeId) || options.excluded.has(result.episodeId)) continue;
    const matched = geminiMatched(result, options.questions, options.cutoffs);
    matched.forEach((hit, index) => {
      if (hit) perQuestion[index] += 1;
    });
    if (matched.some(Boolean)) any += 1;
  }
  return { perQuestion, any };
}

/** "Chinatsu · Close-up of eyes": the questions a scene matched, for its tile. */
export function geminiTags(result: SceneResult, questions: GeminiQuestion[], cutoffs: GeminiCutoffs): string {
  const matched = geminiMatched(result, questions, cutoffs);
  return questions.filter((_, index) => matched[index]).map((question) => question.label).join(" · ");
}

/** What a Gemini run is waiting for, in words. */
export function geminiWaitText(wait: GeminiWait): string {
  switch (wait.reason) {
    case "rate-limit":
    case "pace":
      return "Waiting for Google's per-minute limit, then going on by itself";
    case "offline":
      return "No connection to Google, trying again";
    case "server":
      return "Google had a problem, trying again";
    default:
      return "Waiting for Google";
  }
}

/** What a Gemini search's status needs to know besides its own run. */
export type GeminiView = {
  /** "E03" for an episode. */
  episodeName: (episodeId: string) => string;
  /** Whether the search covers the episode now (listed and ticked). */
  covers: (episodeId: string) => boolean;
  /** Ticked episodes whose scenes are not found yet, in list order. */
  waiting: CharEpisode[];
  /** Ticked episodes whose scenes could not be found, with the reason. */
  failed: CharEpisode[];
  /** The search is still at work: the episodes it waits for join it by themselves. */
  live: boolean;
  now: number;
};

/** The ticked episodes a Gemini search still waits for, and those it cannot
 * search. Read from the episode list, so it is never out of date. */
export function geminiEpisodes(episodes: CharEpisode[], excluded: Set<string>): Pick<GeminiView, "waiting" | "failed"> {
  const missing = episodes.filter((episode) => !excluded.has(episode.id) && !episodeUsable(episode, "gemini"));
  return {
    waiting: missing.filter((episode) => episode.status !== "error"),
    failed: missing.filter((episode) => episode.status === "error"),
  };
}

/** The ticked episodes a Gemini search could use but has no answer for and is
 * not about to ask: added or ticked after the user pressed Search. They wait
 * for the next press. `asked`: what the press at work covers (null when the
 * search is not at work). Empty while the search is still showing what it has. */
export function geminiUnsearched(
  episodes: CharEpisode[],
  options: { excluded: Set<string>; asked: string[] | null; answered: Set<string>; run: SearchRun | null },
): CharEpisode[] {
  const { excluded, asked, answered, run } = options;
  if (!run || (run.running && !asked)) return [];
  return episodes.filter((episode) => episodeUsable(episode, "gemini")
    && !excluded.has(episode.id) && !answered.has(episode.id) && !asked?.includes(episode.id));
}

/** Which part of the search to report: the first piece still on its way, in
 * episode order. The others are in the same few steps right behind it. */
function currentPiece(run: SearchRun, view: GeminiView): GeminiPiece | null {
  const order = Object.keys(run.episodes);
  const pieces = Object.values(run.pieces).filter((piece) => view.covers(piece.episodeId));
  pieces.sort((a, b) => (order.indexOf(a.episodeId) - order.indexOf(b.episodeId)) || a.piece - b.piece);
  return pieces[0] ?? null;
}

function pieceText(run: SearchRun, piece: GeminiPiece, view: GeminiView): string {
  const total = run.episodes[piece.episodeId]?.pieces;
  const where = `${view.episodeName(piece.episodeId)}, part ${piece.piece}${total ? ` of ${total}` : ""}`;
  const elapsed = Math.floor((view.now - piece.since) / 1000);
  const took = elapsed >= 1 ? `, ${formatElapsed(elapsed)}` : "";
  switch (piece.stage) {
    case "building":
      return `Preparing the video of ${where}${took}`;
    case "built":
    case "kept":
      return `Video ready for ${where}`;
    case "pacing":
      return `${geminiWaitText({ reason: "pace", seconds: 0 })} (${where})`;
    case "retry":
      return `${geminiWaitText({ reason: piece.kind ?? "server", seconds: 0 })} (${where})`;
    case "sending":
      return `Sending ${where} to Google${took}`;
    case "reading":
      return `Reading the answers for ${where}`;
    default:
      return `Waiting for Google's answers on ${where}${took}`;
  }
}

/** The status of a Gemini search that only waits for scenes right now. */
export function geminiScenesLine(view: GeminiView, paused: boolean): string {
  const { waiting } = view;
  // Its last scenes were found a moment ago and the job is starting.
  if (waiting.length === 0) return "Starting the search";
  const busy = waiting.find((episode) => episode.status === "detecting");
  if (busy) {
    const percent = busy.percent == null ? "" : `, ${Math.floor(busy.percent)}%`;
    return `Finding scenes in ${view.episodeName(busy.id)}${percent}. Matching starts once they are found.`;
  }
  const names = waiting.length === 1 ? view.episodeName(waiting[0].id) : `${waiting.length} episodes`;
  const whose = waiting.length === 1 ? "its" : "their";
  return paused
    ? `Paused: ${names} still need${waiting.length === 1 ? "s" : ""} ${whose} scenes. Press Resume to go on.`
    : `Waiting to find the scenes of ${names}`;
}

/** The status line of a Gemini search: while it runs, and once it ended. It
 * always says something, except when the error message says it all. */
export function geminiSearchLine(run: SearchRun, scoredCount: number, view?: GeminiView): string | null {
  const parts = Object.entries(run.episodes).filter(([episodeId]) => !view || view.covers(episodeId)).map(([, e]) => e);
  const checked = parts.reduce((sum, e) => sum + e.done, 0);
  const total = parts.reduce((sum, e) => sum + e.total, 0);
  if (run.running) {
    const piece = view ? currentPiece(run, view) : null;
    if (view && piece) return `${pieceText(run, piece, view)}. ${checked} of ${total} scenes checked.`;
    if (run.wait) return `${geminiWaitText(run.wait)}. ${checked} of ${total} scenes checked.`;
    if (run.replayOnly) return total > 0 ? `Showing saved answers, ${checked} of ${total} scenes` : "Reading the saved answers";
    return total > 0 ? `Asking Gemini, ${checked} of ${total} scenes checked` : "Starting the search";
  }
  if (run.error) return null;
  if (run.cancelled) {
    return scoredCount > 0
      ? `Cancelled. ${scoredCount} scenes checked, and their answers are saved.`
      : "Cancelled before any scene was checked.";
  }
  if (run.noReadyEpisodes) {
    if (view?.waiting.length) return "No episode has its scenes yet. Press Search once they do.";
    return run.episodeErrors.length > 0 || view?.failed.length
      ? "None of the ticked episodes could be searched."
      : "No episode to search. Add or tick episodes under Episodes.";
  }
  if (run.elapsedSeconds == null) {
    return scoredCount > 0 ? `${scoredCount} scenes checked.` : "Nothing checked yet. Press Search to ask Google.";
  }
  if (run.requests === 0 && (run.replayedPieces ?? 0) > 0) {
    return run.unanswered
      ? `${scoredCount} scenes from saved answers, ${run.unanswered} still need answers. Press Search to ask Google.`
      : `${scoredCount} scenes from saved answers. Nothing was sent to Google.`;
  }
  if (run.requests === 0 && run.unanswered) return `${run.unanswered} scenes still need answers. Press Search to ask Google.`;
  return `${scoredCount} scenes checked. The search took ${formatDuration(run.elapsedSeconds)}.`;
}

/** Problems of a Gemini run that did not stop it: parts or episodes left out,
 * and episodes still waiting for their scenes (`paused`: because of Pause). */
export function geminiRunNotes(run: SearchRun, view: GeminiView, paused = false): string[] {
  const notes: string[] = [];
  if (run.failedPieces > 0) {
    const parts = run.failedPieces === 1 ? "1 part of an episode" : `${run.failedPieces} parts of episodes`;
    notes.push(`${parts} could not be checked${run.pieceError ? ` (${run.pieceError.replace(/\.$/, "")})` : ""}. Press Search again to retry ${run.failedPieces === 1 ? "it" : "them"}.`);
  }
  const leftOut = new Map(run.episodeErrors.filter((item) => view.covers(item.episodeId)).map((item) => [item.episodeId, item.message]));
  for (const episode of view.failed) leftOut.set(episode.id, episode.error || "Its scenes could not be found.");
  for (const [episodeId, message] of leftOut) notes.push(`${view.episodeName(episodeId)} was left out: ${message}`);
  const waiting = view.waiting.length;
  // With nothing else to report, the status line already says it.
  if (waiting > 0 && !run.noReadyEpisodes && (run.running || !view.live)) {
    const one = waiting === 1;
    if (view.live && paused) {
      notes.push(`Paused: ${waiting} episode${one ? "" : "s"} still need${one ? "s its" : " their"} scenes. Press Resume to go on.`);
    } else notes.push(view.live
      ? `${waiting} episode${one ? " is" : "s are"} still waiting for ${one ? "its" : "their"} scenes and will be searched when ready.`
      : `${waiting} episode${one ? " does" : "s do"} not have ${one ? "its" : "their"} scenes yet.`);
  }
  return notes;
}

export function deviceLabel(device: string | null | undefined): string | null {
  if (device === "gpu") return "on graphics card";
  if (device === "cpu") return "on processor";
  return null;
}

/** A readable name for a search from its first picture: the picked file's
 * name ("Kaguya 2"), or null for a pasted picture. */
export function referenceName(path: string): string | null {
  const base = path.split(/[\\/]/).pop() ?? "";
  if (base.startsWith("pasted-")) return null;
  const stem = base.replace(/\.[^.]+$/, "").replace(/-ref-\d+-\d+$/, "").trim();
  return stem || null;
}

export function isDefaultCharacterName(name: string): boolean {
  return /^Character \d+$/.test(name.trim());
}

/** A readable name for a new search: "Kaguya 2" for one character (its
 * card name, or the first picture's file name), "Kaguya + Miyuki without
 * Hayasaka" for several. Empty when nothing better is known (the shell then
 * names it "Search N"). */
export function searchNameFor(cards: Array<{ name: string; role: CharRole; references: string[] }>): string {
  const label = (card: (typeof cards)[number]) =>
    isDefaultCharacterName(card.name) ? referenceName(card.references[0] ?? "") ?? card.name.trim() : card.name.trim();
  if (cards.length === 1) {
    const card = cards[0];
    return isDefaultCharacterName(card.name) ? referenceName(card.references[0] ?? "") ?? "" : card.name.trim();
  }
  const included = cards.filter((card) => card.role !== "exclude").map(label);
  const left = cards.filter((card) => card.role === "exclude").map(label);
  return `${included.join(" + ")}${left.length ? ` without ${left.join(", ")}` : ""}`;
}

/** "Chinatsu + Taiki, close-up of eyes": a Gemini search's name, its
 * characters (every one is looked for) then its typed questions. */
export function geminiSearchName(
  cards: Array<{ name: string; role: CharRole; references: string[] }>,
  typed: string[],
): string {
  const people = cards.length > 0 ? searchNameFor(cards.map((card) => ({ ...card, role: "include" as const }))) : "";
  return [people, ...typed].filter(Boolean).join(", ");
}

export function formatSceneTime(seconds: number): string {
  const safe = Math.max(0, seconds);
  const minutes = Math.floor(safe / 60);
  const rest = Math.floor(safe % 60);
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

/** "42 s", "3 min 05 s": a running clock in whole seconds. */
export function formatElapsed(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  if (safe < 60) return `${safe} s`;
  return `${Math.floor(safe / 60)} min ${String(safe % 60).padStart(2, "0")} s`;
}

/** What a busy episode is doing, in words: the step of its scan or face check. */
export function stepLabel(episode: Pick<CharEpisode, "status" | "step" | "message">): string {
  switch (episode.status) {
    case "detecting":
      return "Finding scenes";
    case "preparing":
      return "Getting the character finder ready";
    case "scanning":
      if (episode.step === "stills") return "Reading stills";
      if (episode.step === "characters") return "Recognising characters";
      return "Scanning";
    case "faces":
      // The message is set only while the face model downloads (first use).
      return episode.message || "Checking faces";
    default:
      return "";
  }
}

/** Whether a search on this route can use the episode now. On this PC needs
 * the finished scan; Gemini needs only the episode's scenes. */
export function episodeUsable(episode: Pick<CharEpisode, "ready" | "scenesFound">, route: CharRoute): boolean {
  return episode.ready || (route === "gemini" && episode.scenesFound != null);
}

/** Seconds since the episode's scan or face check began, or null. */
export function elapsedSeconds(episode: Pick<CharEpisode, "startedAt">, now: number): number | null {
  return typeof episode.startedAt === "number" && episode.startedAt > 0 ? Math.max(0, (now - episode.startedAt) / 1000) : null;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return "";
  if (seconds < 60) return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} s`;
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds % 60);
  return `${minutes} min ${rest} s`;
}
