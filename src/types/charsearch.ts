/** Character Search page: what the desktop shell reports (charsearch_cmds.rs). */

/** "faces": the episode is searchable and its one-time face check is running. */
export type CharEpisodeStatus = "waiting" | "detecting" | "preparing" | "scanning" | "faces" | "ready" | "error";

export type CharEpisode = {
  id: string;
  path: string;
  name: string;
  addedAt: number;
  ready: boolean;
  sceneCount: number | null;
  /** How many scenes a Gemini search can use now; null while they are not
   * found yet. Set without `ready` for an episode that only has its scenes. */
  scenesFound?: number | null;
  scanSeconds: number | null;
  /** "gpu" / "cpu": what the finished scan really ran on. */
  scanDevice: string | null;
  /** The "no face visible" check has run over this episode's stills. */
  facesDone?: boolean;
  /** Why the face check failed this session (the episode stays searchable). */
  facesError?: string | null;
  status: CharEpisodeStatus;
  percent: number | null;
  message: string | null;
  /** What the running scan reports right now. */
  device: string | null;
  error: string | null;
  /** The step of the running work: "scenes" (finding scenes), "models",
   * "stills" (reading stills), "characters" (recognising characters), "faces". */
  step?: string | null;
  /** When the running scan or face check began (ms since 1970). */
  startedAt?: number | null;
  /** The running work picks up a scan or face check that was cut off. */
  resumed?: boolean;
  /** Waiting to pick up work cut off by a close or power cut. */
  interrupted?: boolean;
};

export type CharRole = "include" | "exclude";

/** One character card: scenes must show it (include) or must not (exclude). */
export type CharCharacter = {
  id: string;
  name: string;
  role: CharRole;
  /** Saved copies of the reference pictures, 1 to 3. */
  references: string[];
};

/** Where a search runs: on this PC (the default) or with Google's Gemini and the user's own key. */
export type CharRoute = "local" | "gemini";

export type CharSavedSearch = {
  id: string;
  name: string;
  characters: CharCharacter[];
  createdAt: number;
  excludedEpisodes: string[];
  /** Why the last run failed; the search stays listed so its cards can be fixed. */
  error?: string | null;
  /** "gemini" for a Gemini (your key) search; absent for On this PC. */
  route?: string;
  /** Gemini: the typed questions. The search's questions are its character
   * cards, then these, in this order (see geminiQuestions). */
  queries?: string[];
  /** Gemini: only people or things clearly on screen count. */
  clearShots?: boolean;
};

export function isGeminiSearch(search: Pick<CharSavedSearch, "route"> | null | undefined): boolean {
  return search?.route === "gemini";
}

/** One character's result in one scene: its best assigned person. */
export type CharCharacterScore = {
  score: number | null;
  frame?: number | null;
  cutout?: number | null;
  difference?: number;
};

export type CharSearchSnapshot = {
  episodes: CharEpisode[];
  searches: CharSavedSearch[];
  paused: boolean;
  activeSearchId: string | null;
  /** The shown search's job, while it runs (On this PC, or a saved Gemini
   * search showing its saved answers). */
  searchRunning: string | null;
  /** The Gemini search still at work, shown or not: asking Google (running),
   * or waiting for the scenes of its episodes. `episodes`: the ones the
   * user's Search press covers; no other episode is ever sent by it. */
  geminiRun?: { searchId: string; running: boolean; episodes: string[] } | null;
  scanningEpisodeId: string | null;
  /** The device jobs are asked to use; each job still reports what really ran. */
  jobDevice: "cpu" | "gpu";
  /** Development builds only. */
  dev?: {
    gpuRuntime?: string | null;
    modelsRoot?: string | null;
    geminiPieceSeconds?: number | null;
    geminiCrf?: number | null;
    geminiCutoff?: number | null;
    geminiWordsCutoff?: number | null;
  } | null;
  /** The Gemini route: whether a key is saved (never the key) and the plan. */
  gemini?: { keySaved: boolean; tier: "free" | "paid" };
  /** First load only: the saved list was damaged and restored (or could not be). */
  notice?: string | null;
  /** The app is installing or repairing its parts: Character Search waits. */
  setupRunning?: boolean;
  /** The saved scan of the episode just removed, offered for deletion. */
  removedScan?: { fingerprint: string; name: string; bytes: number } | null;
};

/** One scored scene, as printed by backend/amv_charsearch/jobs.py. */
export type CharClipLine = {
  type: "clip";
  searchId: string;
  episodeId: string;
  clipId: string;
  sceneIndex: number;
  /** Padded preview window (previews). */
  start: number;
  end: number;
  /** Raw scene times (export). */
  sourceStart: number;
  sourceEnd: number;
  fps?: number | null;
  score: number | null;
  /** Each character's score, in card order (one entry for a one-character search). */
  characters?: CharCharacterScore[] | null;
  status: "scored" | "no-character" | "error";
  still: string;
  /** Every saved still of the scene, in order (lines saved before this have none). */
  stills?: string[];
  cached: boolean;
  best?: { frame: number; time: number | null; box: number[] | null } | null;
  detail?: Record<string, unknown>;
  error?: string | null;
};

/** Why a head does not count for "Only these characters". */
export type CharJunkReason = "small" | "unsure" | "cutoff";

/** One head the scan found in a scene (scene line detail.heads). */
export type CharHead = {
  frame: number;
  cutout: number;
  box: number[] | null;
  cropBox: number[] | null;
  /** The still's [width, height] in pixels. */
  size: number[] | null;
  confidence: number | null;
  /** The card (in card order) this head is closest to. */
  character: number;
  score: number;
  junk: CharJunkReason[];
  /** false: no face visible (back of head, face hidden); ignored by "Only"
   * but still matched to cards. true: a face was seen. Absent until the
   * episode's face check has run. */
  face?: boolean;
  /** The best face confidence inside the head box (0 when none). */
  faceScore?: number;
};

/** One head of an episode's head gallery (backend amv_charsearch/gallery.py). */
export type GalleryHead = {
  /** The scene's number in the episode (0-based). */
  scene: number;
  clipId: string;
  frame: number;
  cutout: number;
  /** Index into HeadGalleryData.stills. */
  still: number;
  /** Where the still sits in the episode, in seconds. */
  time: number;
  box: number[] | null;
  cropBox: number[] | null;
  size: number[] | null;
  confidence: number | null;
  junk: CharJunkReason[];
  face?: boolean;
  faceScore?: number;
};

/** Every head of one scanned episode (`charsearch_gallery`). */
export type HeadGalleryData = {
  episodeId: string;
  facesDone: boolean;
  stills: string[];
  heads: GalleryHead[];
  /** Head indices with lookalikes next to each other: the shown heads only, and every head. */
  lookOrder: { clean: number[]; all: number[] };
  /** Per head: the closest heads in the episode, closest first, with their score. */
  similar: number[][];
  similarScores: number[][];
};

export type CharLineEvent = {
  job: "scan" | "search";
  line: { type: string; [key: string]: unknown };
};
