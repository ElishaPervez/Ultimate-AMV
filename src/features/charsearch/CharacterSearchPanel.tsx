import React from "react";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import { FilePlus2, Loader2, Pause, Play, Plus, Upload, X } from "lucide-react";
import { Toast } from "../../components/Toast";
import { logFrontend, safeLogValue } from "../../lib/log";
import { normalizeSelectedPaths } from "../../lib/paths";
import { useFileDrop } from "../../lib/useFileDrop";
import { isSupportedVideoPath, VIDEO_EXTENSIONS } from "../../lib/videoPaths";
import { applySelectionClick, toggleOne, type GridSelection, type SelectionModifiers } from "../../lib/gridSelection";
import { readBridgeError } from "../../utils/bridge";
import { episodeTag } from "../../lib/episode";
import {
  isGeminiSearch,
  type CharCharacter,
  type CharHead,
  type CharRole,
  type CharRoute,
  type CharSavedSearch,
  type HeadGalleryData,
} from "../../types/charsearch";
import {
  deviceLabel,
  elapsedSeconds,
  episodeUsable,
  foundLabel,
  formatDuration,
  formatElapsed,
  geminiCounts,
  geminiCutoff,
  geminiEpisodes,
  geminiQuestions,
  geminiSearchName,
  geminiRunNotes,
  geminiScenesLine,
  geminiSearchLine,
  geminiTags,
  geminiUnsearched,
  geminiVisible,
  stepLabel,
  pictureProblems,
  sceneVerdict,
  searchNameFor,
  visibleResults,
  type CastMember,
  type GeminiCutoffs,
  type GeminiJoin,
  type GeminiQuestion,
  type GeminiView,
  type SceneResult,
  type SearchRun,
} from "./charSearchResults";
import { CharacterCards, MAX_CHARACTERS, MAX_PICTURES } from "./CharacterCards";
import { EpisodeList } from "./EpisodeList";
import {
  AddWordsButton,
  GEMINI_MAX_CHARACTERS,
  GEMINI_MAX_QUESTIONS,
  GEMINI_PICTURES_SENT,
  GeminiFilters,
  GeminiFoot,
  RouteSwitch,
  WordsCard,
} from "./GeminiRoute";
import { HeadGallery } from "./HeadGallery";
import { galleryTiles, headId, hiddenCount, similarTiles, type GallerySort } from "./galleryTiles";
import { HeadPreviewPane } from "./HeadPreviewPane";
import { headPng } from "./headThumbs";
import { DEFAULT_PER_ROW, MAX_PER_ROW, MIN_PER_ROW, ResultsGrid } from "./ResultsGrid";
import { SavedSearchList } from "./SavedSearchList";
import { SceneExport } from "./SceneExport";
import { ScenePreviewPane } from "./ScenePreviewPane";
import { useCharSearchState } from "./useCharSearchState";

const PICTURE_EXTENSIONS = ["png", "jpg", "jpeg", "webp", "bmp"];
const STRICTNESS_KEY = "charsearch.strictness";
const DEFAULT_STRICTNESS = 0.5; // CCIP's published cutoff
/** Gemini's answers are yes-probabilities, not CCIP scores, so they have
 * their own cutoffs, one for character questions and one for typed words.
 * Both start at 0.30: in the Blue Box test (experiments\decision2-video) that
 * found 108 of 110 Chinatsu scenes, all 167 Taiki scenes and all 11 eye
 * close-ups, for a few more wrong picks than 0.50. Someone always looks
 * through the results, so a missed scene costs more than an extra one. */
const GEMINI_STRICTNESS_KEY = "charsearch.geminiCharacterStrictness";
const GEMINI_WORDS_STRICTNESS_KEY = "charsearch.geminiWordsStrictness";
const DEFAULT_GEMINI_STRICTNESS = 0.3;
const EMPTY_SELECTION: GridSelection = { selected: new Set(), anchor: null };

function readStrictness(key = STRICTNESS_KEY, fallback = DEFAULT_STRICTNESS): number {
  try {
    const value = Number(window.localStorage.getItem(key));
    return Number.isFinite(value) && value > 0 && value < 1 ? value : fallback;
  } catch {
    return fallback;
  }
}

function readGeminiStrictness(): number {
  return readStrictness(GEMINI_STRICTNESS_KEY, DEFAULT_GEMINI_STRICTNESS);
}

function readGeminiWordsStrictness(): number {
  return readStrictness(GEMINI_WORDS_STRICTNESS_KEY, DEFAULT_GEMINI_STRICTNESS);
}

function saveStrictness(key: string, value: number) {
  try {
    window.localStorage.setItem(key, String(value));
  } catch {
    // Not saved; the slider still works for this session.
  }
}

/** The typed questions as the shell keeps them: one line each, blanks and
 * repeats dropped. */
function cleanQueries(queries: string[]): string[] {
  const kept: string[] = [];
  for (const query of queries.map(cleanWords)) {
    if (query && !kept.includes(query)) kept.push(query);
  }
  return kept;
}

/** Typed words as the shell keeps them: one line. */
function cleanWords(text: string): string {
  return text.split(/\s+/).filter(Boolean).join(" ");
}

/** The page's own limit for reading an episode's heads. The desktop shell
 * already stops a stuck gallery job after 2 minutes with a message; this
 * covers the case where even that answer never arrives, so the spinner
 * always ends in a message with Retry. */
const GALLERY_PAGE_LIMIT_MS = 150_000;
const GALLERY_TIMEOUT_MESSAGE = "Reading the heads did not finish in time. Press Retry to try again.";

const ONLY_KEY = "charsearch.onlyThese";
const FACE_KEY = "charsearch.faceVisible";
const GALLERY_SORT_KEY = "charsearch.gallerySort";
const ONLY_HELP = "Best effort: hides scenes where anyone else is recognised. Tiny, unclear and cut-off heads, and heads with no face visible, are not counted.";
const FACE_HELP = "Best effort: hides scenes where a character is matched only by the back of the head. Some very close or side-on shots get hidden too.";
const PER_ROW_KEY = "charsearch.perRow";
const PER_ROW_CHOICES = Array.from({ length: MAX_PER_ROW - MIN_PER_ROW + 1 }, (_, n) => MIN_PER_ROW + n);
const PER_ROW_WORDS: Record<number, string> = { 2: "two", 3: "three", 4: "four", 5: "five", 6: "six" };

function readPerRow(): number {
  try {
    const value = Number(window.localStorage.getItem(PER_ROW_KEY));
    return Number.isInteger(value) && value >= MIN_PER_ROW && value <= MAX_PER_ROW ? value : DEFAULT_PER_ROW;
  } catch {
    return DEFAULT_PER_ROW;
  }
}

function readGallerySort(): GallerySort {
  try {
    return window.localStorage.getItem(GALLERY_SORT_KEY) === "look" ? "look" : "scene";
  } catch {
    return "scene";
  }
}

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

const ROUTE_KEY = "charsearch.route";

/** The route picked last; On this PC until the user has picked Gemini. */
function readRoute(): CharRoute {
  try {
    return window.localStorage.getItem(ROUTE_KEY) === "gemini" ? "gemini" : "local";
  } catch {
    return "local";
  }
}

function saveRoute(route: CharRoute) {
  try {
    window.localStorage.setItem(ROUTE_KEY, route);
  } catch {
    // Not remembered; the switch still works for this session.
  }
}

function isPicturePath(path: string): boolean {
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  return PICTURE_EXTENSIONS.includes(ext);
}

function sameList(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every((value, index) => value === b[index]);
}

/** Same characters with the same pictures, card by card (names and roles may differ). */
function samePictures(a: CharCharacter[], b: CharCharacter[]): boolean {
  return a.length === b.length && a.every((card, index) => sameList(card.references, b[index].references));
}

function sameDetails(a: CharCharacter[], b: CharCharacter[]): boolean {
  return a.length === b.length && a.every((card, index) => card.name === b[index].name && card.role === b[index].role);
}

let cardCounter = 0;
function newCardId(): string {
  cardCounter += 1;
  return `char-${Date.now()}-${cardCounter}`;
}

/** "Character N" with the smallest N no card uses yet. */
function nextCardName(cards: CharCharacter[]): string {
  const used = new Set(cards.map((card) => card.name.trim()));
  let number = 1;
  while (used.has(`Character ${number}`)) number += 1;
  return `Character ${number}`;
}

function cardLabel(card: CharCharacter): string {
  return card.name.trim() || "This character";
}

/**
 * Character Search: find every scene where a character appears, across the
 * episodes added to this page. Episodes scan in the background one at a time;
 * a search compares the pasted pictures against the saved scans, so results
 * arrive in seconds for scanned episodes and live for the one still scanning.
 */
export function CharacterSearchPanel({
  active,
  galleryLimitMs = GALLERY_PAGE_LIMIT_MS,
}: {
  active: boolean;
  /** Tests only: a shorter page-side limit for reading the heads. */
  galleryLimitMs?: number;
}) {
  // Where the next search runs, as picked last time (On this PC at first:
  // a Gemini search sends pieces of episodes to Google, so it is never on
  // unless the user chose it). The scan queue follows it.
  const [route, setRoute] = React.useState<CharRoute>(readRoute);
  const { snapshot, shownSearchId, results, run, runOf, error, actions } = useCharSearchState(route);
  const [tab, setTab] = React.useState<"searches" | "episodes">("episodes");
  const [localThreshold, setLocalThreshold] = React.useState(readStrictness);
  const [geminiThreshold, setGeminiThreshold] = React.useState(readGeminiStrictness);
  const [geminiWordsThreshold, setGeminiWordsThreshold] = React.useState(readGeminiWordsStrictness);
  /** The route switch: remembered, unlike the route of an opened saved search. */
  function pickRoute(next: CharRoute) {
    if (next === route) return;
    setRoute(next);
    saveRoute(next);
    void actions.setRoute(next);
  }
  // Gemini: the typed questions, next to the character cards.
  const [queries, setQueries] = React.useState<string[]>([]);
  // The Words row just added takes the typing focus.
  const [focusWords, setFocusWords] = React.useState<number | null>(null);
  const [clearShots, setClearShots] = React.useState(false);
  // Gemini: the episodes unticked for the next search while no search is open
  // (an open search keeps its own ticks).
  const [draftExcluded, setDraftExcluded] = React.useState<string[]>([]);
  // Gemini results: the questions picked as filters, and how two or more join.
  const [picked, setPicked] = React.useState<number[]>([]);
  const [join, setJoin] = React.useState<GeminiJoin>("all");
  const [only, setOnly] = React.useState(() => readFlag(ONLY_KEY));
  const changeOnly = React.useCallback((value: boolean) => {
    setOnly(value);
    writeFlag(ONLY_KEY, value);
  }, []);
  const [faceVisible, setFaceVisible] = React.useState(() => readFlag(FACE_KEY));
  const changeFaceVisible = React.useCallback((value: boolean) => {
    setFaceVisible(value);
    writeFlag(FACE_KEY, value);
  }, []);
  const [perRow, setPerRow] = React.useState(readPerRow);
  const changePerRow = React.useCallback((value: number) => {
    setPerRow(value);
    try {
      window.localStorage.setItem(PER_ROW_KEY, String(value));
    } catch {
      // Not remembered; the grid still changes for this session.
    }
  }, []);
  // The character cards in the right column (the search being edited).
  const [cards, setCards] = React.useState<CharCharacter[]>([]);
  const [targetId, setTargetId] = React.useState<string | null>(null);
  const [draftSearchId, setDraftSearchId] = React.useState<string | null>(null);
  const [selection, setSelection] = React.useState<GridSelection>(EMPTY_SELECTION);
  const [previewKey, setPreviewKey] = React.useState<string | null>(null);
  const [pastingInto, setPastingInto] = React.useState<string | null>(null);

  const episodes = React.useMemo(() => snapshot?.episodes ?? [], [snapshot]);
  const searches = snapshot?.searches ?? [];
  const shownSearch = searches.find((search) => search.id === shownSearchId) ?? null;
  // The results on screen are Gemini's (or, with none shown, the next search will be).
  const shownIsGemini = isGeminiSearch(shownSearch);
  const geminiView = shownSearch ? shownIsGemini : route === "gemini";
  const keySaved = Boolean(snapshot?.gemini?.keySaved);

  // Development builds: new starting cutoffs for Gemini from the dev settings apply at once.
  const devCutoff = snapshot?.dev?.geminiCutoff ?? null;
  const devWordsCutoff = snapshot?.dev?.geminiWordsCutoff ?? null;
  React.useEffect(() => {
    if (devCutoff != null && devCutoff > 0 && devCutoff < 1) setGeminiThreshold(devCutoff);
  }, [devCutoff]);
  React.useEffect(() => {
    if (devWordsCutoff != null && devWordsCutoff > 0 && devWordsCutoff < 1) setGeminiWordsThreshold(devWordsCutoff);
  }, [devWordsCutoff]);
  const episodePaths = React.useMemo(() => new Map(episodes.map((e) => [e.id, e.path])), [episodes]);
  const episodeOrder = React.useMemo(() => episodes.map((e) => e.id), [episodes]);
  // Every episode has a tick box on the Gemini route: a tick means it is sent
  // to Google. Off that route only an open search has ticks.
  const ticksShown = Boolean(shownSearch) || route === "gemini";
  const excludedIds = shownSearch ? shownSearch.excludedEpisodes : ticksShown ? draftExcluded : null;
  const excluded = React.useMemo(() => new Set(excludedIds ?? []), [excludedIds]);
  function changeTick(episodeId: string, included: boolean) {
    if (shownSearch) {
      void actions.setIncluded(shownSearch.id, episodeId, included);
      return;
    }
    setDraftExcluded((current) => [...current.filter((id) => id !== episodeId), ...(included ? [] : [episodeId])]);
  }

  // The paste target: the clicked card, or the first card.
  const pasteTarget = cards.some((card) => card.id === targetId) ? targetId : cards[0]?.id ?? null;
  const cardsRef = React.useRef(cards);
  cardsRef.current = cards;
  const pasteTargetRef = React.useRef(pasteTarget);
  pasteTargetRef.current = pasteTarget;

  // While the cards hold the shown search's pictures, their names and
  // Include / Exclude settings apply to the results at once (no new job:
  // every scene line already has each character's score).
  const draftMatchesShown = Boolean(
    shownSearch && draftSearchId === shownSearch.id && samePictures(cards, shownSearch.characters),
  );
  // On this PC: each character with Include / Exclude.
  const castSource = shownSearch && !shownIsGemini ? (draftMatchesShown ? cards : shownSearch.characters) : null;
  const castKey = castSource ? castSource.map((card) => `${card.role}:${card.name}`).join("|") : "";
  const cast = React.useMemo<CastMember[] | undefined>(
    () => castSource?.map((card) => ({ name: card.name.trim() || "Character", role: card.role })),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [castKey],
  );
  // Gemini: the search's questions, its characters then its typed words
  // (renamed characters show their new names at once, as above).
  const questionCards = shownSearch && shownIsGemini ? (draftMatchesShown ? cards : shownSearch.characters) : null;
  const questionKey = questionCards
    ? JSON.stringify([questionCards.map((card) => card.name), shownSearch?.queries ?? []])
    : "";
  const questions = React.useMemo<GeminiQuestion[]>(
    () => (questionCards ? geminiQuestions({ characters: questionCards, queries: shownSearch?.queries }) : []),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [questionKey],
  );
  const geminiCutoffs = React.useMemo<GeminiCutoffs>(
    () => ({ character: geminiThreshold, text: geminiWordsThreshold }),
    [geminiThreshold, geminiWordsThreshold],
  );
  // Gemini answers per scene, not per head: "Only" and "Face" cannot apply.
  const headRules = !geminiView;

  const shown = React.useMemo(
    () => (shownIsGemini
      ? geminiVisible(results.values(), { questions, cutoffs: geminiCutoffs, picked, join, episodeOrder, excluded })
      : visibleResults(results.values(), {
        threshold: localThreshold,
        episodeOrder,
        excluded,
        cast,
        only: headRules && only,
        faceVisible: headRules && faceVisible,
      })),
    [shownIsGemini, results, questions, geminiCutoffs, picked, join, localThreshold, episodeOrder, excluded, cast, only, faceVisible, headRules],
  );
  // Gemini: matches per question for the filter buttons, live as answers arrive.
  const matchCounts = React.useMemo(
    () => (shownIsGemini ? geminiCounts(results.values(), { questions, cutoffs: geminiCutoffs, episodeOrder, excluded }) : null),
    [shownIsGemini, results, questions, geminiCutoffs, episodeOrder, excluded],
  );
  const foundLabels = React.useMemo(() => {
    const labels = new Map<string, string>();
    if (shownIsGemini) {
      // Which questions each scene matched (with one question, its name says it).
      if (questions.length > 1) {
        for (const result of shown) labels.set(result.key, geminiTags(result, questions, geminiCutoffs));
      }
      return labels;
    }
    if (!cast) return labels;
    for (const result of shown) labels.set(result.key, foundLabel(sceneVerdict(result, cast, localThreshold).found));
    return labels;
  }, [shownIsGemini, questions, geminiCutoffs, shown, cast, localThreshold]);
  const previewQuestions = React.useMemo(
    () => (shownIsGemini ? questions.map((question) => ({ ...question, cutoff: geminiCutoff(question, geminiCutoffs) })) : null),
    [shownIsGemini, questions, geminiCutoffs],
  );
  const scoredCount = React.useMemo(() => {
    let count = 0;
    for (const result of results.values()) {
      if (result.status !== "error" && episodePaths.has(result.episodeId) && !excluded.has(result.episodeId)) count += 1;
    }
    return count;
  }, [results, episodePaths, excluded]);
  const shownIds = React.useMemo(() => shown.map((result) => result.key), [shown]);
  const previewResult: SceneResult | null = previewKey ? results.get(previewKey) ?? null : null;

  // A different search starts with nothing selected, previewed or filtered.
  React.useEffect(() => {
    setSelection(EMPTY_SELECTION);
    setPreviewKey(null);
    setPicked([]);
    setJoin("all");
  }, [shownSearchId]);

  // The removed episode was added back: its saved scan is in use again, so
  // the offer to delete it goes (the desktop side keeps offering it).
  const removedName = snapshot?.removedScan?.name ?? null;
  const removedIsBack = Boolean(removedName && episodes.some((episode) => episode.name === removedName));
  React.useEffect(() => {
    if (removedIsBack) void actions.keepScan();
  }, [removedIsBack, actions]);

  // The first visit with episodes but no searches lands on the list that matters.
  const tabChosen = React.useRef(false);
  React.useEffect(() => {
    if (!snapshot || tabChosen.current) return;
    tabChosen.current = true;
    setTab(snapshot.searches.length > 0 ? "searches" : "episodes");
  }, [snapshot]);

  // The strictness sliders. On this PC: one. Gemini: one per question type
  // the shown search asks (or, before a search, the questions being written),
  // since a character and typed words need not be equally sure.
  const geminiKinds = (["character", "text"] as const).filter((kind) => (shownSearch
    ? questions.some((question) => question.kind === kind)
    : kind === "character" ? cards.length > 0 : queries.length > 0));
  const sliders: Array<{ id: string; label: string; value: number; onChange: (value: number) => void }> = !geminiView
    ? [{
      id: "local",
      label: "Strictness",
      value: localThreshold,
      onChange: (value) => {
        setLocalThreshold(value);
        saveStrictness(STRICTNESS_KEY, value);
      },
    }]
    : (geminiKinds.length > 0 ? geminiKinds : (["character"] as const)).map((kind) => ({
      id: kind,
      label: geminiKinds.length > 1 ? `Strictness for ${kind === "text" ? "words" : "characters"}` : "Strictness",
      value: kind === "text" ? geminiWordsThreshold : geminiThreshold,
      onChange: (value: number) => {
        if (kind === "text") setGeminiWordsThreshold(value);
        else setGeminiThreshold(value);
        saveStrictness(kind === "text" ? GEMINI_WORDS_STRICTNESS_KEY : GEMINI_STRICTNESS_KEY, value);
      },
    }));

  // -- episodes ---------------------------------------------------------------

  async function pickEpisodes() {
    const picked = await open({
      multiple: true,
      filters: [{ name: "Episodes", extensions: VIDEO_EXTENSIONS.map((ext) => ext.replace(/^\./, "")) }],
    });
    await actions.addEpisodes(normalizeSelectedPaths(picked));
  }

  // -- character cards --------------------------------------------------------

  /** Whether a card can take another picture; says why not when it cannot. */
  const hasRoom = React.useCallback((cardId: string | null) => {
    const card = cardId ? cardsRef.current.find((item) => item.id === cardId) : undefined;
    if (!card) return cardsRef.current.length < MAX_CHARACTERS;
    if (card.references.length < MAX_PICTURES) return true;
    actions.showError(`${cardLabel(card)} already has ${MAX_PICTURES} pictures. Remove one first, or click another character.`);
    return false;
  }, [actions]);

  /** Add pictures to one card. With no card (none yet, or it was removed)
   * the pictures start a new Include card, which becomes the paste target. */
  const addPicturesTo = React.useCallback((cardId: string | null, paths: string[]) => {
    if (paths.length === 0) return;
    const exists = Boolean(cardId && cardsRef.current.some((card) => card.id === cardId));
    if (!exists) {
      if (cardsRef.current.length >= MAX_CHARACTERS) return;
      const fresh: CharCharacter = {
        id: newCardId(),
        name: nextCardName(cardsRef.current),
        role: "include",
        references: [...new Set(paths)].slice(0, MAX_PICTURES),
      };
      cardsRef.current = [...cardsRef.current, fresh];
      setCards(cardsRef.current);
      setTargetId(fresh.id);
      return;
    }
    setCards((current) => current.map((card) => {
      if (card.id !== cardId) return card;
      const added = paths.filter((path) => !card.references.includes(path));
      return { ...card, references: [...card.references, ...added].slice(0, MAX_PICTURES) };
    }));
  }, []);

  /** A head picked from a scan (the gallery, or "Add to <card>" in the scene
   * preview): its cut-out (the same padded crop the search compares) is saved
   * as the card's picture, together with where the head came from, so the
   * search uses the head the scan already found instead of looking for a
   * head inside the cut-out again. Pressing Search applies it. */
  async function saveHeadPicture(still: string, head: { frame: number; cutout: number; cropBox: number[] }): Promise<string> {
    const data = Array.from(await headPng(still, head.cropBox));
    return invoke<string>("charsearch_save_head_reference", {
      data,
      head: { still, frame: head.frame, cutout: head.cutout, cropBox: head.cropBox.map((value) => Math.round(value)) },
    });
  }

  async function addHeadToCard(cardId: string, still: string, head: CharHead) {
    if (!head.cropBox || !hasRoom(cardId)) return;
    setPastingInto(cardId);
    try {
      const path = await saveHeadPicture(still, { frame: head.frame, cutout: head.cutout, cropBox: head.cropBox });
      addPicturesTo(cardId, [path]);
      setTargetId(cardId);
    } catch (cause) {
      logFrontend("warn", "frontend.charsearch.addHead.error", "Could not add a head to a card", { error: safeLogValue(cause) });
      actions.showError(cause instanceof Error ? cause.message : readBridgeError(cause));
    } finally {
      setPastingInto(null);
    }
  }

  // -- head gallery -----------------------------------------------------------

  const [galleryEpisodeId, setGalleryEpisodeId] = React.useState<string | null>(null);
  const [gallery, setGallery] = React.useState<HeadGalleryData | null>(null);
  const [galleryLoading, setGalleryLoading] = React.useState(false);
  const [galleryError, setGalleryError] = React.useState<string | null>(null);
  const [gallerySort, setGallerySort] = React.useState<GallerySort>(readGallerySort);
  const [showHiddenHeads, setShowHiddenHeads] = React.useState(false);
  const [similarTo, setSimilarTo] = React.useState<number | null>(null);
  const [headSelection, setHeadSelection] = React.useState<GridSelection>(EMPTY_SELECTION);
  const [headFocus, setHeadFocus] = React.useState<number | null>(null);
  const galleryRequest = React.useRef(0);

  const loadGallery = React.useCallback(async (episodeId: string) => {
    const request = ++galleryRequest.current;
    setGalleryLoading(true);
    setGalleryError(null);
    let timer: number | undefined;
    try {
      const limit = new Promise<never>((_, reject) => {
        timer = window.setTimeout(() => reject(new Error(GALLERY_TIMEOUT_MESSAGE)), galleryLimitMs);
      });
      const data = await Promise.race([invoke<HeadGalleryData>("charsearch_gallery", { episodeId }), limit]);
      if (request === galleryRequest.current) setGallery(data);
    } catch (cause) {
      if (request !== galleryRequest.current) return;
      logFrontend("warn", "frontend.charsearch.gallery.error", "Could not read the heads", { error: safeLogValue(cause) });
      setGallery(null);
      setGalleryError(cause instanceof Error && cause.message === GALLERY_TIMEOUT_MESSAGE ? cause.message : readBridgeError(cause));
    } finally {
      window.clearTimeout(timer);
      if (request === galleryRequest.current) setGalleryLoading(false);
    }
  }, [galleryLimitMs]);

  function openGallery(episodeId: string) {
    setGalleryEpisodeId(episodeId);
    setHeadSelection(EMPTY_SELECTION);
    setHeadFocus(null);
    setSimilarTo(null);
    if (gallery?.episodeId !== episodeId) setGallery(null);
    void loadGallery(episodeId);
  }

  function closeGallery() {
    galleryRequest.current += 1;
    setGalleryEpisodeId(null);
    setGalleryLoading(false);
    setGalleryError(null);
    setSimilarTo(null);
    setHeadFocus(null);
  }

  function changeGallerySort(sort: GallerySort) {
    setGallerySort(sort);
    try {
      window.localStorage.setItem(GALLERY_SORT_KEY, sort);
    } catch {
      // Not remembered; the order still changes for this session.
    }
  }

  // The gallery's episode was removed: back to the found scenes.
  const galleryEpisode = episodes.find((episode) => episode.id === galleryEpisodeId) ?? null;
  React.useEffect(() => {
    if (galleryEpisodeId && !galleryEpisode) closeGallery();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [galleryEpisodeId, galleryEpisode]);

  // The face check finished while the gallery was open: read it again so
  // backs of heads move under "Show hidden".
  React.useEffect(() => {
    if (galleryEpisode?.facesDone && gallery && gallery.episodeId === galleryEpisode.id && !gallery.facesDone && !galleryLoading) {
      void loadGallery(galleryEpisode.id);
    }
  }, [galleryEpisode, gallery, galleryLoading, loadGallery]);

  const galleryData = gallery && gallery.episodeId === galleryEpisodeId ? gallery : null;
  const headTiles = React.useMemo(() => {
    if (!galleryData) return [];
    return similarTo != null
      ? similarTiles(galleryData, similarTo, showHiddenHeads)
      : galleryTiles(galleryData, gallerySort, showHiddenHeads);
  }, [galleryData, similarTo, gallerySort, showHiddenHeads]);
  const headIds = React.useMemo(() => headTiles.map((tile) => headId(tile.index)), [headTiles]);
  const hiddenHeads = React.useMemo(() => (galleryData ? hiddenCount(galleryData) : 0), [galleryData]);

  const headSelectionRef = React.useRef(headSelection);
  headSelectionRef.current = headSelection;
  const onHeadClick = React.useCallback((index: number, modifiers: SelectionModifiers) => {
    const next = applySelectionClick(headSelectionRef.current, headIds, headId(index), modifiers);
    if (next) setHeadSelection(next);
    else setHeadFocus(index);
  }, [headIds]);
  const onHeadToggle = React.useCallback((index: number) => {
    setHeadSelection((current) => toggleOne(current, headId(index)));
  }, []);

  /** The selected heads become pictures: on a new Include card (cardId null)
   * or one more set of pictures on an existing card. Each is cut and saved
   * exactly like "Add to card" in the scene preview; Search applies them. */
  async function addSelectedHeads(cardId: string | null) {
    if (!galleryData) return;
    const indices = [...headSelection.selected].map(Number).filter((index) => galleryData.heads[index]).sort((a, b) => a - b);
    if (indices.length === 0) return;
    const card = cardId ? cardsRef.current.find((item) => item.id === cardId) : undefined;
    if (cardId && !card) return;
    if (!card && cardsRef.current.length >= MAX_CHARACTERS) {
      actions.showError(`A search holds ${MAX_CHARACTERS} characters. Remove one first, or add these heads to an existing card.`);
      return;
    }
    const room = card ? MAX_PICTURES - card.references.length : MAX_PICTURES;
    if (indices.length > room) {
      actions.showError(card
        ? `${cardLabel(card)} has room for ${room} more picture${room === 1 ? "" : "s"}. Select fewer heads, or remove pictures from the card first.`
        : `A card holds ${MAX_PICTURES} pictures. Select ${MAX_PICTURES} heads or fewer.`);
      return;
    }
    setPastingInto(cardId ?? "new");
    try {
      const paths: string[] = [];
      for (const index of indices) {
        const head = galleryData.heads[index];
        const crop = head.cropBox ?? head.box;
        const still = galleryData.stills[head.still];
        if (!crop || !still) continue;
        paths.push(await saveHeadPicture(still, { frame: head.frame, cutout: head.cutout, cropBox: crop }));
      }
      addPicturesTo(cardId, paths);
      if (cardId) setTargetId(cardId);
      setHeadSelection(EMPTY_SELECTION);
    } catch (cause) {
      logFrontend("warn", "frontend.charsearch.addHeads.error", "Could not add heads to a card", { error: safeLogValue(cause) });
      actions.showError(cause instanceof Error ? cause.message : readBridgeError(cause));
    } finally {
      setPastingInto(null);
    }
  }

  async function importPictures(cardId: string | null, paths: string[]) {
    const copies: string[] = [];
    for (const path of paths.slice(0, MAX_PICTURES)) {
      try {
        copies.push(await invoke<string>("charsearch_import_reference", { path }));
      } catch (cause) {
        actions.showError(readBridgeError(cause));
      }
    }
    addPicturesTo(cardId, copies);
  }

  async function pickPictures(cardId: string) {
    setTargetId(cardId);
    const picked = await open({
      multiple: true,
      filters: [{ name: "Pictures", extensions: PICTURE_EXTENSIONS }],
    });
    await importPictures(cardId, normalizeSelectedPaths(picked));
  }

  function addCard() {
    if (cardsRef.current.length >= MAX_CHARACTERS) return;
    const fresh: CharCharacter = { id: newCardId(), name: nextCardName(cardsRef.current), role: "include", references: [] };
    cardsRef.current = [...cardsRef.current, fresh];
    setCards(cardsRef.current);
    setTargetId(fresh.id);
  }

  function updateCard(cardId: string, change: Partial<CharCharacter>) {
    setCards((current) => current.map((card) => (card.id === cardId ? { ...card, ...change } : card)));
  }

  function removeCard(cardId: string) {
    setCards((current) => current.filter((card) => card.id !== cardId));
  }

  // Ctrl+V anywhere on the page adds a copied picture to the selected card
  // only (or starts a new Include card when there is none).
  React.useEffect(() => {
    if (!active) return undefined;
    const onPaste = (event: ClipboardEvent) => {
      const items = Array.from(event.clipboardData?.items ?? []);
      const item = items.find((entry) => entry.type.startsWith("image/"));
      const file = item?.getAsFile();
      if (!file) return;
      // Typing in a field: copied text still pastes as text there.
      const target = event.target as HTMLElement | null;
      const typing = target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target?.isContentEditable;
      if (typing && items.some((entry) => entry.type === "text/plain")) return;
      event.preventDefault();
      const cardId = pasteTargetRef.current;
      if (!hasRoom(cardId)) return;
      setPastingInto(cardId ?? "new");
      void (async () => {
        try {
          const data = Array.from(new Uint8Array(await file.arrayBuffer()));
          const extension = file.type.split("/")[1] || "png";
          const path = await invoke<string>("charsearch_save_pasted_reference", { data, extension });
          addPicturesTo(cardId, [path]);
        } catch (cause) {
          logFrontend("warn", "frontend.charsearch.paste.error", "Could not paste a picture", { error: safeLogValue(cause) });
          actions.showError(readBridgeError(cause));
        } finally {
          setPastingInto(null);
        }
      })();
    };
    window.addEventListener("paste", onPaste);
    return () => window.removeEventListener("paste", onPaste);
  }, [active, addPicturesTo, hasRoom, actions]);

  const dropZone = useFileDrop({
    accept: (path) => isSupportedVideoPath(path) || isPicturePath(path),
    onDrop: (paths) => {
      const pictures = paths.filter(isPicturePath);
      const videos = paths.filter((path) => !isPicturePath(path));
      if (videos.length) void actions.addEpisodes(videos);
      if (pictures.length && hasRoom(pasteTargetRef.current)) void importPictures(pasteTargetRef.current, pictures);
    },
  });

  // -- searches ---------------------------------------------------------------

  // Renames and Include / Exclude changes of the shown search are kept.
  React.useEffect(() => {
    if (!shownSearch || !draftMatchesShown || sameDetails(cards, shownSearch.characters)) return undefined;
    if (cards.some((card) => !card.name.trim())) return undefined; // a name being retyped
    const timer = window.setTimeout(() => void actions.updateCharacters(shownSearch.id, cards), 400);
    return () => window.clearTimeout(timer);
  }, [cards, shownSearch, draftMatchesShown, actions]);

  const emptyCard = cards.find((card) => card.references.length === 0) ?? null;
  const hasInclude = cards.some((card) => card.role === "include");
  const cardsReady = cards.length > 0 && !emptyCard && hasInclude;
  const geminiRoute = route === "gemini";
  // Gemini: the character cards and the typed questions make one list of up
  // to GEMINI_MAX_QUESTIONS, asked together.
  const typed = cleanQueries(queries);
  const questionRows = cards.length + queries.length;
  const blankWords = queries.some((query) => !cleanWords(query));
  const tooManyCharacters = cards.length > GEMINI_MAX_CHARACTERS;
  const tooManyQuestions = questionRows > GEMINI_MAX_QUESTIONS;
  // The ticked episodes a Gemini search can use now or once their scenes are found.
  const ticked = episodes.filter((episode) => !excluded.has(episode.id));
  const tickedCount = ticked.filter((episode) => episode.status !== "error" || episodeUsable(episode, "gemini")).length;
  const canSearch = geminiRoute
    ? keySaved && cards.length + typed.length > 0 && !emptyCard && !blankWords && !tooManyCharacters && !tooManyQuestions
      && tickedCount > 0
    : cardsReady;
  // The Gemini search still at work: it goes on while another one is shown.
  const geminiRun = snapshot?.geminiRun ?? null;
  const shownIsLive = Boolean(shownSearch && geminiRun?.searchId === shownSearch.id);
  const liveSearch = searches.find((search) => search.id === geminiRun?.searchId) ?? null;
  let cardsNote: string | null = null;
  if (geminiRoute) {
    if (questionRows === 0) cardsNote = "Add characters, words or both, up to 6 in all. Asking them together costs little more than asking one.";
    else if (emptyCard) cardsNote = `${cardLabel(emptyCard)} has no picture yet.`;
    else if (blankWords) cardsNote = "Type what to look for, or remove the empty Words row.";
    else if (tooManyCharacters) cardsNote = `Gemini takes up to ${GEMINI_MAX_CHARACTERS} characters. Remove some, or search On this PC.`;
    else if (tooManyQuestions) cardsNote = `A Gemini search takes up to ${GEMINI_MAX_QUESTIONS} questions. Remove some.`;
    else if (episodes.length === 0) cardsNote = "Add an episode under Episodes first.";
    else if (ticked.length === 0) cardsNote = "Tick at least one episode under Episodes.";
    else if (tickedCount === 0) cardsNote = "None of the ticked episodes can be searched. See Episodes for the reason.";
    else if (cards.some((card) => card.references.length > GEMINI_PICTURES_SENT)) {
      cardsNote = `Gemini looks at the first ${GEMINI_PICTURES_SENT} pictures of each character.`;
    }
  } else if (cards.length === 0) {
    cardsNote = episodes.some((episode) => episode.ready)
      ? "Paste a clear still of the character, or pick heads from an episode with the face button in Episodes."
      : "Use a clear still of the character taken from the anime itself.";
  }
  else if (emptyCard) cardsNote = `${cardLabel(emptyCard)} has no picture yet.`;
  else if (!hasInclude) cardsNote = "Set at least one character to Include.";

  // A failed search being fixed: Search runs that same entry again (the
  // shell takes the new cards), instead of adding a second copy.
  const fixingFailed = Boolean(shownSearch?.error && draftSearchId === shownSearch.id);
  // Gemini: the shown Gemini search asked again with the same questions (the
  // shell then asks only what has no saved answer yet). Changed questions
  // make a new search; answers already saved for a question are still reused.
  const geminiDraftMatches = Boolean(
    shownSearch && shownIsGemini && geminiRoute && draftSearchId === shownSearch.id
      && Boolean(shownSearch.clearShots) === clearShots
      && samePictures(cards, shownSearch.characters)
      && sameList(typed, shownSearch.queries ?? []),
  );
  // Ticked episodes the shown Gemini search has no answers for and is not
  // asking about: added after Search was pressed. They wait for the next press.
  const answered = React.useMemo(() => new Set([...results.values()].map((result) => result.episodeId)), [results]);
  const unsearched = geminiRoute && shownIsGemini
    ? geminiUnsearched(episodes, { excluded, asked: shownIsLive ? geminiRun!.episodes : null, answered, run })
    : [];
  const unsearchedIds = new Set(unsearched.map((episode) => episode.id));
  /** Where an episode with its scenes stands in the open Gemini search. */
  function searchNote(episodeId: string): string {
    if (shownIsGemini && excluded.has(episodeId)) return "not in this search";
    return unsearchedIds.has(episodeId) ? "not searched yet" : "ready for Gemini";
  }
  // These very questions are being asked right now, for every ticked episode.
  const askingNow = geminiRoute && geminiDraftMatches && shownIsLive;
  // Pause holds up the scenes some of them still need: Search lifts it.
  const heldByPause = askingNow && Boolean(snapshot?.paused)
    && episodes.some((e) => geminiRun!.episodes.includes(e.id) && e.status !== "error" && !episodeUsable(e, "gemini"));
  const geminiBusy = askingNow && unsearched.length === 0 && !heldByPause;
  if (geminiRoute && canSearch && liveSearch && !askingNow) {
    cardsNote = `One Gemini search runs at a time: this one cancels "${liveSearch.name}". Its answers so far stay saved.`;
  }

  async function runSearch() {
    if (!canSearch || geminiBusy) return;
    if (askingNow && shownSearch) {
      // The shell lifts the pause for a search it starts; this one goes on.
      if (heldByPause) await actions.setPaused(false);
      // The search at work goes on, and takes these in right after.
      for (const episode of unsearched) await actions.setIncluded(shownSearch.id, episode.id, true);
      return;
    }
    const state = geminiRoute
      ? await actions.startGeminiSearch({
        characters: cards,
        queries: typed,
        clearShots,
        name: geminiSearchName(cards, typed),
        searchId: geminiDraftMatches ? draftSearchId : null,
        tickedEpisodes: ticked.map((episode) => episode.id),
      })
      : await actions.startSearch(cards, searchNameFor(cards), draftMatchesShown || fixingFailed ? draftSearchId : null);
    if (state?.activeSearchId) {
      setDraftSearchId(state.activeSearchId);
      setTab("searches");
      // The found scenes take the middle column again.
      closeGallery();
    }
  }

  async function openSearch(searchId: string) {
    const search = searches.find((item) => item.id === searchId);
    if (search) {
      setCards(search.characters.map((card) => ({ ...card, references: [...card.references] })));
      setTargetId(search.characters[0]?.id ?? null);
      setDraftSearchId(search.id);
      // The search's own route comes back with it (the shell moves the scan
      // queue to it too), without changing the route the page opens on.
      if (isGeminiSearch(search)) {
        setRoute("gemini");
        setQueries([...(search.queries ?? [])]);
        setClearShots(Boolean(search.clearShots));
      } else {
        setRoute("local");
        setQueries([]);
      }
    }
    closeGallery();
    await actions.openSearch(searchId);
  }

  async function startNewSearch() {
    setCards([]);
    setTargetId(null);
    setDraftSearchId(null);
    setQueries([]);
    // The next Gemini search keeps the ticks on screen: nothing gets ticked by itself.
    setDraftExcluded(geminiRoute ? [...excluded] : []);
    await actions.newSearch();
  }

  // -- grid -------------------------------------------------------------------

  const selectionRef = React.useRef(selection);
  selectionRef.current = selection;
  const onTileClick = React.useCallback((result: SceneResult, modifiers: SelectionModifiers) => {
    const next = applySelectionClick(selectionRef.current, shownIds, result.key, modifiers);
    if (next) setSelection(next);
    else setPreviewKey(result.key);
  }, [shownIds]);

  const onToggle = React.useCallback((result: SceneResult) => {
    setSelection((current) => toggleOne(current, result.key));
  }, []);

  const selectedShown = shownIds.filter((key) => selection.selected.has(key)).length;
  const clearSelection = React.useCallback(() => setSelection(EMPTY_SELECTION), []);

  // -- status -----------------------------------------------------------------

  const busyEpisode = episodes.find((e) => e.status === "detecting" || e.status === "preparing" || e.status === "scanning" || e.status === "faces") ?? null;
  // Episodes a search on this route can use now: scanned, or with their
  // scenes found when Gemini does the searching.
  const readyCount = episodes.filter((e) => episodeUsable(e, route)).length;
  const unscanned = episodes.filter((e) => !episodeUsable(e, route));
  // Scanned episodes still waiting for their one-time face check (not a
  // Gemini matter).
  const unchecked = geminiRoute ? [] : episodes.filter((e) => e.ready && e.facesDone === false && !e.facesError);
  // Scanned episodes the shown results cover whose faces are not checked yet
  // (waiting, running or failed): "Face must be visible" cannot judge them.
  const facesPending = episodes.filter((e) => e.ready && !e.facesDone && !excluded.has(e.id)).length;
  const queuePosition = busyEpisode ? Math.min(readyCount + 1, episodes.length) : 0;
  const scanDevice = deviceLabel(busyEpisode?.device ?? null);

  // A clock for the elapsed time, ticking only while something runs.
  const [now, setNow] = React.useState(() => Date.now());
  const ticking = Boolean(busyEpisode || geminiRun);
  React.useEffect(() => {
    if (!ticking) return undefined;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [ticking]);

  // The queue's news, shown over the side list only while there is some: a
  // scan running, waiting, paused or failed. An idle page shows no status
  // (the Episodes tab already counts the ready ones).
  const waiting = unscanned.filter((e) => e.status !== "error");
  const canPause = waiting.length > 0 || unchecked.length > 0;
  // "Recognising characters in E09" and ", 56%"
  const busyLinker = busyEpisode?.status === "preparing" || (busyEpisode?.status === "faces" && busyEpisode.message) ? "for" : "in";
  const busyWhat = busyEpisode ? `${stepLabel(busyEpisode)} ${busyLinker} ${episodeTag(busyEpisode.path)}` : "";
  const busyPercent = busyEpisode?.percent == null ? "" : `, ${Math.floor(busyEpisode.percent)}%`;
  let scanLine: string | null = null;
  if (episodes.length === 0) scanLine = null;
  else if (snapshot?.setupRunning) scanLine = "Waiting while the app installs or repairs its parts";
  else if (busyEpisode) {
    // "Recognising characters in E09 (episode 2 of 3), 56%, 1 min 05 s, on processor"
    const faces = busyEpisode.status === "faces";
    const scanned = episodes.filter((e) => e.ready);
    const position = faces ? scanned.filter((e) => e.facesDone).length + 1 : queuePosition;
    const count = faces ? scanned.length : episodes.length;
    const elapsed = elapsedSeconds(busyEpisode, now);
    const resumed = busyEpisode.resumed ? "Resuming: " : "";
    scanLine = `${resumed}${busyWhat} (episode ${position} of ${count})${busyPercent}${elapsed != null ? `, ${formatElapsed(elapsed)}` : ""}${scanDevice ? `, ${scanDevice}` : ""}`;
  } else if (geminiRoute && waiting.length > 0) {
    scanLine = `${snapshot?.paused ? "Paused, " : ""}${waiting.length} episode${waiting.length === 1 ? "" : "s"} waiting for ${waiting.length === 1 ? "its" : "their"} scenes`;
  } else if (snapshot?.paused && unscanned.length > 0) scanLine = `Scanning paused, ${unscanned.length} not scanned yet`;
  else if (snapshot?.paused && unchecked.length > 0) scanLine = `Paused, faces not checked yet in ${unchecked.length} episode${unchecked.length === 1 ? "" : "s"}`;
  else if (unscanned.some((e) => e.status === "error")) scanLine = `${readyCount} of ${episodes.length} episodes ready, some could not be scanned`;
  else if (waiting.length > 0) scanLine = `${waiting.length} episode${waiting.length === 1 ? "" : "s"} waiting to be scanned`;
  else if (unchecked.length > 0) scanLine = `Faces not checked yet in ${unchecked.length} episode${unchecked.length === 1 ? "" : "s"}`;

  const searchEpisodes = run ? Object.values(run.episodes) : [];
  const checked = searchEpisodes.reduce((sum, e) => sum + e.done, 0);
  const total = searchEpisodes.reduce((sum, e) => sum + e.total, 0);
  const runDevice = deviceLabel(run?.device ?? null);
  /** What the status of a Gemini search reads from the episode list. */
  function geminiViewOf(search: CharSavedSearch): GeminiView {
    const left = new Set(search.excludedEpisodes);
    // While it is at work: what the Search press covers, and nothing else.
    if (geminiRun?.searchId === search.id) {
      for (const episode of episodes) if (!geminiRun.episodes.includes(episode.id)) left.add(episode.id);
    }
    return {
      episodeName: (episodeId) => {
        const path = episodePaths.get(episodeId);
        return path ? episodeTag(path) : "An episode";
      },
      covers: (episodeId) => episodePaths.has(episodeId) && !left.has(episodeId),
      ...geminiEpisodes(episodes, left),
      live: geminiRun?.searchId === search.id,
      now,
    };
  }
  /** Its job runs: asking Google, or showing saved answers. */
  function geminiJobRuns(search: CharSavedSearch): boolean {
    return (geminiRun?.searchId === search.id && geminiRun.running) || snapshot?.searchRunning === search.id;
  }
  /** It does nothing until the queue is resumed: only scenes are missing, and Pause holds them up. */
  function geminiHeld(search: CharSavedSearch): boolean {
    const view = geminiViewOf(search);
    return Boolean(snapshot?.paused) && view.live && !geminiJobRuns(search)
      && view.waiting.length > 0 && !view.waiting.some((e) => e.status === "detecting");
  }
  /** A Gemini search's status, never blank while it is at work. Its job runs,
   * it waits for scenes, or it ended. */
  function geminiStatus(search: CharSavedSearch, itsRun: SearchRun | null, scored: number): string | null {
    const view = geminiViewOf(search);
    const jobRuns = geminiJobRuns(search);
    if (view.live && !jobRuns) return geminiScenesLine(view, Boolean(snapshot?.paused));
    if (!itsRun) return jobRuns ? "Asking Gemini" : null;
    // The next episode got its scenes and its job is starting: not finished yet.
    if (view.live && !itsRun.running) return "Starting the search";
    return geminiSearchLine({ ...itsRun, running: jobRuns && itsRun.running }, scored, view);
  }
  // A Gemini search counts as running while the shell says so: its job runs,
  // or it waits for the scenes of ticked episodes. Cancel is there all along.
  const searchRunning = shownIsGemini
    ? shownIsLive || Boolean(run?.running && snapshot?.searchRunning === shownSearch?.id)
    : Boolean(run?.running);
  // On this PC: episodes of the shown search that Pause keeps from being scanned.
  const held = shownSearch && !shownIsGemini && !geminiRoute && snapshot?.paused && !snapshot.setupRunning && !busyEpisode
    && !shownSearch.error && !run?.error
    ? waiting.filter((e) => !excluded.has(e.id))
    : [];
  const heldLine = held.length > 0
    ? `Paused: ${held.length === 1 ? `${episodeTag(held[0].path)} is` : `${held.length} episodes are`} not scanned yet. Press Resume to go on.`
    : null;
  // The page shows a held search as paused everywhere: nothing spins or says it runs.
  const shownHeld = Boolean(shownSearch && (shownIsGemini ? geminiHeld(shownSearch) : heldLine && !run?.running));
  const liveHeld = Boolean(liveSearch && geminiHeld(liveSearch));
  const heldIds = [shownHeld ? shownSearch!.id : null, liveHeld ? liveSearch!.id : null].filter((id) => id !== null);
  let searchLine: string | null = null;
  if (shownSearch && shownIsGemini) {
    searchLine = geminiStatus(shownSearch, run, scoredCount);
  } else if (shownSearch && run) {
    if (run.running) {
      searchLine = run.preparingPercent != null
        ? `Getting the character finder ready (first use only), ${Math.floor(run.preparingPercent)}%`
        : total > 0 ? `Searching, ${checked} of ${total} scenes checked` : "Starting the search";
    } else if (run.error) {
      searchLine = null;
    } else if (run.noReadyEpisodes) {
      searchLine = heldLine ?? (geminiRoute
        ? "No episode is scanned yet. Choose On this PC to scan them."
        : "No episode is scanned yet. Matches appear here as episodes finish scanning.");
    } else if (run.elapsedSeconds != null) {
      // The search's own time; scenes scored live by a running scan are
      // counted with the rest but did not take part in that time.
      searchLine = `${scoredCount} scenes checked. The search took ${formatDuration(run.elapsedSeconds)}${runDevice ? ` ${runDevice}` : ""}.`;
    }
  }
  const scansForShown = Boolean(shownSearch && !shownIsGemini && !geminiRoute && busyEpisode && !excluded.has(busyEpisode.id));
  // Until scenes are really being checked, the empty middle says what the
  // search is at, and the title and the notes leave it to the middle.
  let middleLine: string | null = null;
  if (shown.length === 0 && shownSearch && !shownHeld) {
    if (searchRunning) {
      const checking = Boolean(run?.running) && checked > 0 && (!shownIsGemini || geminiJobRuns(shownSearch));
      if (!checking) middleLine = searchLine;
    } else if (scansForShown && scoredCount === 0 && busyEpisode?.status !== "faces" && !run?.error && !shownSearch.error) {
      const scoring = busyEpisode?.status === "scanning" && busyEpisode.step !== "stills";
      middleLine = `${busyWhat}${busyPercent}. ${scoring ? "Its matches appear as it goes." : "Matching starts after that."}`;
    }
  }
  const titleLine = middleLine ? null : searchLine;
  const liveNote = scansForShown
    ? middleLine ? null : `${episodeTag(busyEpisode!.path)} is still scanning; its matches appear as it goes.`
    : searchLine === heldLine ? null : heldLine;
  // With no job running, the status line already names what it waits for.
  const geminiNotes = shownSearch && shownIsGemini && run
    ? geminiRunNotes(
      run,
      { ...geminiViewOf(shownSearch), ...(shownIsLive && !geminiJobRuns(shownSearch) ? { waiting: [] } : {}) },
      Boolean(snapshot?.paused),
    )
    : [];
  // Those the last run did take on have their own message (cancelled, failed, still need answers).
  const newcomers = unsearched.filter((episode) => !run?.episodes[episode.id]);
  if (newcomers.length > 0) {
    const one = newcomers.length === 1;
    geminiNotes.push(`${one ? `${episodeTag(newcomers[0].path)} is` : `${newcomers.length} episodes are`} not searched yet. Press Search to send ${one ? "it" : "them"} too.`);
  }
  // The running Gemini search has its status in the results bar. While
  // something else is there, it is told over the side list, with its Cancel.
  const awayLine = liveSearch && (!shownIsLive || galleryEpisode)
    ? geminiStatus(liveSearch, runOf(liveSearch.id), 0) ?? "Asking Gemini"
    : null;
  const pictures = React.useMemo(() => pictureProblems(run, cards), [run, cards]);
  const searchError = run?.error && run.errorCode !== "no-character-in-reference" ? run.error : null;

  return (
    <section
      ref={dropZone.ref}
      aria-label="Character search"
      className={`conversion-panel charsearch-panel drop-zone${dropZone.hover ? " is-drop-target" : ""}`}
    >
      <div className="drop-zone-overlay">
        <Upload size={32} strokeWidth={1.8} />
        <span>Drop episodes to scan, or a picture of the character</span>
        <small>Episodes: MP4 · MKV · MOV · WEBM. Pictures: PNG · JPG · WEBP</small>
      </div>

      {/* One-off messages (a picture could not be added, a command failed)
          float over the bottom of the page and fade; news about one episode
          sits on its row in Episodes instead. */}
      <Toast message={error} tone="error" onDismiss={actions.clearError} className="charsearch-toast" />

      <div className="charsearch-layout">
        <aside className="charsearch-side" aria-label="Searches and episodes">
          <section className="charsearch-strictness" aria-label="Strictness">
            {sliders.map((slider) => (
              <React.Fragment key={slider.id}>
                <div className="charsearch-strictness-head">
                  <span className="conversion-field-label">{slider.label}</span>
                  <strong>{slider.value.toFixed(2)}</strong>
                </div>
                <input
                  type="range"
                  className="video-output-slider"
                  min={0.05}
                  max={0.95}
                  step={0.01}
                  value={slider.value}
                  style={{ "--fill": `${((slider.value - 0.05) / 0.9) * 100}%` } as React.CSSProperties}
                  aria-label={slider.label}
                  onChange={(event) => slider.onChange(Number(event.currentTarget.value))}
                />
                <div className="charsearch-strictness-ends" aria-hidden="true">
                  <span>Loose</span>
                  <span>Strict</span>
                </div>
              </React.Fragment>
            ))}
            <p>
              {shownSearch && scoredCount > 0
                ? `${shown.length} of ${scoredCount} ${shownIsGemini ? "checked" : "scanned"} scenes match`
                : "Higher shows fewer scenes, with fewer mistakes."}
            </p>
            {headRules && (<>
            <div className="charsearch-only">
              <div className="charsearch-only-text" title={ONLY_HELP}>
                <span>Only these characters</span>
                <small className="charsearch-only-help">{ONLY_HELP}</small>
              </div>
              <button
                type="button"
                className="settings-toggle-switch spring-motion"
                role="switch"
                aria-checked={only}
                aria-label="Only these characters"
                data-on={only ? "true" : "false"}
                onClick={() => changeOnly(!only)}
              >
                <span className="settings-toggle-track" aria-hidden="true">
                  <span className="settings-toggle-track-on">ON</span>
                  <span className="settings-toggle-track-off">OFF</span>
                  <span className="settings-toggle-knob" />
                </span>
              </button>
            </div>
            <div className="charsearch-only">
              <div className="charsearch-only-text" title={FACE_HELP}>
                <span>Face must be visible</span>
                <small>
                  <span className="charsearch-only-help">{FACE_HELP} </span>
                  {facesPending > 0 &&
                    `Faces are not checked yet in ${facesPending} episode${facesPending === 1 ? "" : "s"}; ${facesPending === 1 ? "its" : "their"} scenes stay in.`}
                </small>
              </div>
              <button
                type="button"
                className="settings-toggle-switch spring-motion"
                role="switch"
                aria-checked={faceVisible}
                aria-label="Face must be visible"
                data-on={faceVisible ? "true" : "false"}
                onClick={() => changeFaceVisible(!faceVisible)}
              >
                <span className="settings-toggle-track" aria-hidden="true">
                  <span className="settings-toggle-track-on">ON</span>
                  <span className="settings-toggle-track-off">OFF</span>
                  <span className="settings-toggle-knob" />
                </span>
              </button>
            </div>
            </>)}
          </section>

          <div className="conversion-segment charsearch-tabs" role="tablist" aria-label="Show">
            <button type="button" role="tab" aria-selected={tab === "searches"} className={tab === "searches" ? "is-active" : ""} onClick={() => setTab("searches")}>
              Searches
            </button>
            <button type="button" role="tab" aria-selected={tab === "episodes"} className={tab === "episodes" ? "is-active" : ""} onClick={() => setTab("episodes")}>
              Episodes {episodes.length > 0 ? `${readyCount}/${episodes.length}` : ""}
            </button>
          </div>

          <div className="charsearch-side-list">
            <div className="charsearch-side-head">
              <div className="charsearch-side-toolbar">
                {tab === "searches" ? (
                  <button type="button" className="conversion-pick-btn" onClick={() => void startNewSearch()}>
                    <Plus size={14} /> New search
                  </button>
                ) : (
                  <button type="button" className="conversion-pick-btn" onClick={() => void pickEpisodes()}>
                    <FilePlus2 size={14} /> Add episodes
                  </button>
                )}
              </div>
              {scanLine && (
                <div className="charsearch-scan-status">
                  {busyEpisode && <Loader2 size={13} className="audio-spin" aria-hidden="true" />}
                  <span role="status" aria-live="polite" title={scanLine}>{scanLine}</span>
                  {canPause && (
                    <button
                      type="button"
                      className={`conversion-pick-btn ${snapshot?.paused ? "charsearch-status-show" : "charsearch-pause"}`}
                      aria-label={snapshot?.paused ? "Resume" : "Pause"}
                      title={snapshot?.paused ? "Resume scanning" : "Pause scanning"}
                      onClick={() => void actions.setPaused(!snapshot?.paused)}
                    >
                      {snapshot?.paused ? <><Play size={14} /> Resume</> : <Pause size={14} />}
                    </button>
                  )}
                </div>
              )}
              {liveSearch && awayLine && (
                <div className="charsearch-scan-status charsearch-away-status" role="group" aria-label={`${liveHeld ? "Paused" : "Running"} search ${liveSearch.name}`}>
                  {liveHeld ? <Pause size={13} aria-hidden="true" /> : <Loader2 size={13} className="audio-spin" aria-hidden="true" />}
                  <span title={awayLine}><strong>{liveSearch.name}</strong> {awayLine}</span>
                  <button
                    type="button"
                    className="conversion-pick-btn charsearch-status-show"
                    onClick={() => (shownIsLive ? closeGallery() : void openSearch(liveSearch.id))}
                  >
                    Show
                  </button>
                  <button
                    type="button"
                    className="conversion-pick-btn charsearch-pause"
                    aria-label={`Cancel the search ${liveSearch.name}`}
                    title="Cancel this search"
                    onClick={() => void actions.cancelSearch(liveSearch.id)}
                  >
                    <X size={14} />
                  </button>
                </div>
              )}
            </div>
            {tab === "searches" ? (
              <SavedSearchList
                searches={searches}
                runningSearchId={geminiRun?.searchId ?? null}
                heldSearchIds={heldIds}
                shownSearchId={shownSearchId}
                shownMatches={shownSearch && scoredCount > 0 ? shown.length : null}
                onOpen={(id) => void openSearch(id)}
                onDelete={(id) => void actions.deleteSearch(id)}
              />
            ) : (
              <EpisodeList
                episodes={episodes}
                paused={Boolean(snapshot?.paused)}
                route={route}
                tickable={ticksShown}
                excluded={excluded}
                searchNote={searchNote}
                onAdd={() => void pickEpisodes()}
                onRemove={(id) => void actions.removeEpisode(id)}
                onRetry={(id) => void actions.retryEpisode(id)}
                galleryEpisodeId={galleryEpisodeId}
                now={now}
                onBrowseHeads={(id) => (id === galleryEpisodeId ? closeGallery() : openGallery(id))}
                onToggleIncluded={changeTick}
                removedScan={removedIsBack ? null : snapshot?.removedScan ?? null}
                onDeleteScan={() => snapshot?.removedScan && void actions.deleteScan(snapshot.removedScan.fingerprint)}
                onKeepScan={() => void actions.keepScan()}
              />
            )}
          </div>

          <SceneExport
            shown={shown}
            selected={selection.selected}
            episodePaths={episodePaths}
            onExported={clearSelection}
            onError={actions.showError}
          />

          {import.meta.env.DEV && snapshot && (
            <DevSettings
              gpuRuntime={snapshot.dev?.gpuRuntime ?? ""}
              modelsRoot={snapshot.dev?.modelsRoot ?? ""}
              jobDevice={snapshot.jobDevice}
              onSave={(gpu, models) => void actions.setDev(gpu || null, models || null)}
              gemini={{
                pieceSeconds: snapshot.dev?.geminiPieceSeconds ?? null,
                crf: snapshot.dev?.geminiCrf ?? null,
                cutoff: snapshot.dev?.geminiCutoff ?? null,
                wordsCutoff: snapshot.dev?.geminiWordsCutoff ?? null,
              }}
              onSaveGemini={(pieceSeconds, crf, cutoff, wordsCutoff) =>
                void actions.setDevGemini(pieceSeconds, crf, cutoff, wordsCutoff)}
            />
          )}
        </aside>

        {galleryEpisode ? (
          <HeadGallery
            episodeTag={episodeTag(galleryEpisode.path)}
            data={galleryData}
            loading={galleryLoading}
            error={galleryError}
            tiles={headTiles}
            sort={gallerySort}
            showHidden={showHiddenHeads}
            hiddenTotal={hiddenHeads}
            similarTo={similarTo}
            selected={headSelection.selected}
            focusIndex={headFocus}
            cards={cards}
            busy={pastingInto !== null}
            onSort={changeGallerySort}
            onShowHidden={setShowHiddenHeads}
            onBackFromSimilar={() => setSimilarTo(null)}
            onClose={closeGallery}
            onRetry={() => void loadGallery(galleryEpisode.id)}
            onTileClick={onHeadClick}
            onToggle={onHeadToggle}
            onClearSelection={() => setHeadSelection(EMPTY_SELECTION)}
            onNewCard={() => void addSelectedHeads(null)}
            onAddTo={(cardId) => void addSelectedHeads(cardId)}
          />
        ) : (
        <main className="charsearch-results" aria-label="Found scenes">
          <div className="charsearch-results-bar">
            <div className="charsearch-results-title">
              <strong>{shownSearch ? shownSearch.name : "No search open"}</strong>
              <span title={titleLine ?? undefined}>{titleLine ?? (shownSearch ? "" : snapshot && episodes.length === 0
                ? "Add episodes under Episodes, then a picture under Characters."
                : geminiRoute
                  ? "Add characters or words under Questions, then press Search."
                  : "Paste a picture of a character under Characters, then press Search.")}</span>
            </div>
            <div className="charsearch-perrow" role="radiogroup" aria-label="Scenes per row" title="Scenes per row">
              <span aria-hidden="true">Per row</span>
              {PER_ROW_CHOICES.map((count) => (
                <button
                  key={count}
                  type="button"
                  role="radio"
                  aria-checked={perRow === count}
                  aria-label={`${count} per row`}
                  className={`clip-cols-tick${perRow === count ? " is-active" : ""}`}
                  onClick={() => changePerRow(count)}
                >
                  {count}
                </button>
              ))}
            </div>
            {shownSearch && searchRunning && (
              <button type="button" className="conversion-pick-btn" onClick={() => void actions.cancelSearch(shownSearch.id)}>
                <X size={14} /> Cancel
              </button>
            )}
            {shown.length > 0 && (
              <div className="charsearch-select-actions">
                <button type="button" className="conversion-pick-btn" onClick={() => setSelection({ selected: new Set(shownIds), anchor: null })}>
                  Select all
                </button>
                <button type="button" className="conversion-pick-btn" disabled={selectedShown === 0} onClick={() => setSelection(EMPTY_SELECTION)}>
                  Clear
                </button>
              </div>
            )}
          </div>
          {liveNote && <p className="charsearch-live-note">{liveNote}</p>}
          {geminiNotes.map((note) => (
            <p key={note} className="charsearch-live-note charsearch-gemini-note">{note}</p>
          ))}
          {searchError && <div className="interpolate-result is-error">{searchError}</div>}
          {shownIsGemini && matchCounts && questions.length > 1 && (
            <GeminiFilters
              questions={questions}
              counts={matchCounts.perQuestion}
              anyCount={matchCounts.any}
              picked={picked}
              join={join}
              onPick={(index) => setPicked((current) => (current.includes(index)
                ? current.filter((item) => item !== index)
                : [...current, index].sort((a, b) => a - b)))}
              onClear={() => setPicked([])}
              onJoin={setJoin}
            />
          )}
          <div className="charsearch-grid-stage">
            {shown.length > 0 ? (
              <ResultsGrid
                results={shown}
                columns={perRow}
                labels={foundLabels}
                episodePaths={episodePaths}
                selected={selection.selected}
                previewKey={previewKey}
                onTileClick={onTileClick}
                onToggle={onToggle}
              />
            ) : (
              <div className="charsearch-grid-empty">
                {!shownSearch ? (
                  <span>Found scenes appear here, {PER_ROW_WORDS[perRow]} to a row.</span>
                ) : shownHeld && (shownIsGemini || scoredCount === 0) ? (
                  <span>
                    <Pause size={16} aria-hidden="true" /> <span>The search is paused</span>
                    <button type="button" className="conversion-pick-btn" onClick={() => void actions.setPaused(false)}>
                      <Play size={14} /> Resume
                    </button>
                  </span>
                ) : middleLine ? (
                  <span><Loader2 size={16} className="audio-spin" aria-hidden="true" /> {middleLine}</span>
                ) : searchRunning ? (
                  <span><Loader2 size={16} className="audio-spin" aria-hidden="true" /> Looking for matches</span>
                ) : scoredCount > 0 && cast && !cast.some((member) => member.role === "include") ? (
                  <span>Set at least one character to Include to see scenes.</span>
                ) : scoredCount > 0 && shownIsGemini && picked.length > 1 && join === "all" ? (
                  <span>No scene matches all of these at this strictness. Try Any of these, or move a slider toward Loose.</span>
                ) : scoredCount > 0 && cast && cast.length > 1 ? (
                  <span>No scene has every included character{cast.some((member) => member.role === "exclude") ? " without the excluded ones" : ""} at this strictness. Move the slider toward Loose to see closer calls.</span>
                ) : scoredCount > 0 ? (
                  <span>No scene passes this strictness. Move the slider toward Loose to see closer calls.</span>
                ) : (
                  <span>No scenes checked yet.</span>
                )}
              </div>
            )}
          </div>
        </main>
        )}

        {/* Right column: the preview on top, the characters under it, the
            Search button at its foot. */}
        <div className="charsearch-right">
        {galleryEpisode ? (
          <HeadPreviewPane
            head={galleryData && headFocus != null ? galleryData.heads[headFocus] ?? null : null}
            still={galleryData && headFocus != null ? galleryData.stills[galleryData.heads[headFocus]?.still ?? -1] ?? null : null}
            episodeTag={episodeTag(galleryEpisode.path)}
            selected={headFocus != null && headSelection.selected.has(headId(headFocus))}
            similarOpen={headFocus != null && similarTo === headFocus}
            onFindSimilar={() => setSimilarTo(headFocus)}
            onToggleSelect={() => headFocus != null && onHeadToggle(headFocus)}
          />
        ) : (
          <ScenePreviewPane
            result={previewResult}
            episodePath={previewResult ? episodePaths.get(previewResult.episodeId) ?? null : null}
            cast={cast ?? null}
            questions={previewQuestions}
            threshold={localThreshold}
            active={active}
            cards={cards}
            adding={pastingInto}
            onAddHead={(cardId, still, head) => void addHeadToCard(cardId, still, head)}
          />
        )}

        <CharacterCards
          cards={cards}
          targetId={pasteTarget}
          pastingInto={pastingInto}
          refusedPictures={pictures.marked}
          problem={pictures.problem}
          warning={pictures.warning}
          note={cardsNote}
          canSearch={canSearch}
          searching={pastingInto !== null || (geminiRoute
            ? geminiBusy
            : Boolean(run?.running && draftMatchesShown))}
          searchLabel={geminiRoute
            ? `Search${tickedCount > 0 ? ` ${tickedCount} episode${tickedCount === 1 ? "" : "s"}` : ""}${geminiDraftMatches && unsearched.length === 0 ? " again" : ""}`
            : draftMatchesShown ? "Search again" : "Search"}
          title={geminiRoute ? "Questions" : "Characters"}
          route={<RouteSwitch route={route} onRoute={pickRoute} />}
          headExtra={geminiRoute && questionRows > 0
            ? <strong>{questionRows} of {GEMINI_MAX_QUESTIONS}</strong>
            : undefined}
          showRoles={!geminiRoute}
          maxCards={geminiRoute
            ? Math.max(0, Math.min(GEMINI_MAX_CHARACTERS, GEMINI_MAX_QUESTIONS - queries.length))
            : MAX_CHARACTERS}
          extraRows={geminiRoute
            ? queries.map((value, index) => (
              <WordsCard
                key={index}
                value={value}
                number={index + 1}
                autoFocus={index === focusWords}
                onChange={(text) => setQueries((current) => current.map((item, n) => (n === index ? text : item)))}
                onRemove={() => setQueries((current) => current.filter((_, n) => n !== index))}
                onSubmit={() => void runSearch()}
              />
            ))
            : undefined}
          addExtra={geminiRoute && questionRows < GEMINI_MAX_QUESTIONS
            ? (
              <AddWordsButton
                onAdd={() => {
                  setFocusWords(queries.length);
                  setQueries((current) => [...current, ""]);
                }}
              />
            )
            : undefined}
          footExtra={geminiRoute
            ? <GeminiFoot keySaved={keySaved} clearShots={clearShots} onClearShots={setClearShots} />
            : undefined}
          onTarget={setTargetId}
          onRename={(id, name) => updateCard(id, { name })}
          onNameDone={(id) => {
            const card = cards.find((item) => item.id === id);
            if (card && !card.name.trim()) updateCard(id, { name: nextCardName(cards.filter((item) => item.id !== id)) });
          }}
          onRole={(id, role: CharRole) => updateCard(id, { role })}
          onRemoveCard={removeCard}
          onRemovePicture={(id, index) => {
            const card = cards.find((item) => item.id === id);
            if (card) updateCard(id, { references: card.references.filter((_, n) => n !== index) });
          }}
          onPick={(id) => void pickPictures(id)}
          onAddCard={addCard}
          onSearch={() => void runSearch()}
        />
        </div>
      </div>
    </section>
  );
}

/* DEV TOOLS: development builds only (import.meta.env.DEV). Points character
 * search at the CUDA 13 runtime folder so it can use the graphics card, and
 * optionally at an empty models folder to show the first-run download. */
function DevSettings({
  gpuRuntime,
  modelsRoot,
  jobDevice,
  onSave,
  gemini,
  onSaveGemini,
}: {
  gpuRuntime: string;
  modelsRoot: string;
  jobDevice: string;
  onSave: (gpuRuntime: string, modelsRoot: string) => void;
  /** Gemini route: piece length, video quality and the starting cutoffs for
   * character and typed questions (empty = defaults). */
  gemini: { pieceSeconds: number | null; crf: number | null; cutoff: number | null; wordsCutoff: number | null };
  onSaveGemini: (
    pieceSeconds: number | null,
    crf: number | null,
    cutoff: number | null,
    wordsCutoff: number | null,
  ) => void;
}) {
  const [gpu, setGpu] = React.useState(gpuRuntime);
  const [models, setModels] = React.useState(modelsRoot);
  React.useEffect(() => setGpu(gpuRuntime), [gpuRuntime]);
  React.useEffect(() => setModels(modelsRoot), [modelsRoot]);
  const asText = (value: number | null) => (value == null ? "" : String(value));
  const [piece, setPiece] = React.useState(asText(gemini.pieceSeconds));
  const [crf, setCrf] = React.useState(asText(gemini.crf));
  const [cutoff, setCutoff] = React.useState(asText(gemini.cutoff));
  const [wordsCutoff, setWordsCutoff] = React.useState(asText(gemini.wordsCutoff));
  React.useEffect(() => setPiece(asText(gemini.pieceSeconds)), [gemini.pieceSeconds]);
  React.useEffect(() => setCrf(asText(gemini.crf)), [gemini.crf]);
  React.useEffect(() => setCutoff(asText(gemini.cutoff)), [gemini.cutoff]);
  React.useEffect(() => setWordsCutoff(asText(gemini.wordsCutoff)), [gemini.wordsCutoff]);
  const asNumber = (text: string) => (text.trim() === "" || !Number.isFinite(Number(text)) ? null : Number(text));
  return (
    <details className="charsearch-dev">
      <summary>Dev: jobs ask for {jobDevice === "gpu" ? "the graphics card" : "the processor"}</summary>
      <label>
        GPU runtime folder
        <input value={gpu} onChange={(event) => setGpu(event.currentTarget.value)} placeholder="CUDA 13 runtime folder" />
      </label>
      <label>
        Models folder
        <input value={models} onChange={(event) => setModels(event.currentTarget.value)} placeholder="Default: the app's tools folder" />
      </label>
      <button type="button" className="conversion-pick-btn" onClick={() => onSave(gpu.trim(), models.trim())}>
        Save
      </button>
      <label>
        Gemini piece length (s)
        <input value={piece} inputMode="decimal" onChange={(event) => setPiece(event.currentTarget.value)} placeholder="Default 118 (2 min); 298 = 5 min" />
      </label>
      <label>
        Gemini video quality (crf)
        <input value={crf} inputMode="numeric" onChange={(event) => setCrf(event.currentTarget.value)} placeholder="Default 34" />
      </label>
      <label>
        Gemini starting cutoff, characters
        <input value={cutoff} inputMode="decimal" onChange={(event) => setCutoff(event.currentTarget.value)} placeholder="Default 0.30" />
      </label>
      <label>
        Gemini starting cutoff, words
        <input value={wordsCutoff} inputMode="decimal" onChange={(event) => setWordsCutoff(event.currentTarget.value)} placeholder="Default 0.30" />
      </label>
      <button
        type="button"
        className="conversion-pick-btn"
        onClick={() => onSaveGemini(asNumber(piece), asNumber(crf), asNumber(cutoff), asNumber(wordsCutoff))}
      >
        Save Gemini
      </button>
    </details>
  );
}
