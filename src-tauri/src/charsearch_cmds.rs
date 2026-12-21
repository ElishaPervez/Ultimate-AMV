//! Character Search page: the episode list, the background scan queue and the
//! search jobs.
//!
//! - The episode list and saved searches live in
//!   `<app data>\character_searches\library.json` (not touched by Clear cache).
//! - Episodes are scanned one at a time on a background thread that survives
//!   page switches. An episode Scene Splitter already detected reuses that
//!   saved scene list. Otherwise scene detection runs in Character Search's
//!   OWN process (never Scene Splitter's shared server, so it never shows in
//!   Scene Splitter's progress bar and Scene Splitter's Cancel never stops it),
//!   with the same settings, and writes the same saved scene list. On the
//!   graphics card that process is a `clip_cli.py --server` kept for the whole
//!   queue, so the model loads once, not once per episode; on the processor it
//!   is a one-off `clip_cli.py extract`. Then `charsearch_cli.py scan` saves
//!   every scene's stills, cut-outs and CCIP numbers.
//! - Once no episode waits for a scan, the same queue runs the "no face
//!   visible" check (`charsearch_cli.py faces`) over each scanned episode's
//!   saved stills, once: right after a new scan, and as a one-time catch-up
//!   for episodes scanned before the check existed. It resumes where it
//!   stopped; the open search is replayed afterwards to pick up the flags.
//! - A search runs as a separate short job over the episodes that are ready,
//!   so it never waits for a scan. The scan job also scores each scene against
//!   the active search the moment it is scanned (sent on its stdin), which is
//!   how matches appear during a first scan.
//! - Every job has its own pid slot, killed with the app and before updates.
//! - A search has a route: "On this PC" (the default, everything above) or
//!   "Gemini (your key)", which sends small video pieces of each episode to
//!   Google's Gemini Decision 2 with the user's own key
//!   (`charsearch_cli.py gemini`, backend amv_charsearch/gemini_video.py). A
//!   Gemini search uses the scan queue's scene lists only: the scan job never
//!   scores it.
//! - There are two search slots. State::view holds the job of the search shown
//!   on the page (an On this PC search, or a saved Gemini search replaying its
//!   saved answers); it ends when another search is shown. State::gemini holds
//!   the one run that may ask Google. It belongs to the Search press, not to
//!   what is shown, so looking at another search leaves it running.
//! - The queue follows the route chosen on the page (State::gemini_route).
//!   With Gemini chosen an episode needs its scenes and nothing else: no
//!   character scan, no face check. "Scenes only" is never saved as a state:
//!   such an episode is simply not `ready`, its scene list is in Scene
//!   Splitter's saved lists, and State::scenes remembers it was seen there.
//!   Back on On this PC the queue scans it from that saved list.

use std::{
    collections::{HashMap, HashSet},
    fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex, OnceLock,
    },
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tauri::{AppHandle, Emitter, Manager};

use crate::clips::{
    read_scene_cache, scene_cache_key, scene_cache_path, scene_detection_cli_args, scene_detection_request,
    try_persist_scene_cache,
};
use crate::config::dir_file_stats;
use crate::gemini_key;
use crate::{
    app_root, app_state_dir, apply_python_env, clear_child_pid, clip_cli_path, cmd, content_fingerprint, kill_child_pid,
    log_error, log_info, log_warn, python_exe_checked, short_stable_id, store_child_pid,
    truncate_log_text, CHARSEARCH_DETECT_PID, CHARSEARCH_GALLERY_PID, CHARSEARCH_GEMINI_PID, CHARSEARCH_KEYCHECK_PID,
    CHARSEARCH_SCAN_PID, CHARSEARCH_SEARCH_PID,
};

const LIBRARY_DIR: &str = "character_searches";
/// Saved scans (stills, heads, fingerprints, scores), written by the Python jobs.
const SCANS_DIR: &str = "character_search";
const GPU_RUNTIME_ENV: &str = "ULTIMATE_AMV_CHARSEARCH_GPU_RUNTIME";
const MODELS_ROOT_ENV: &str = "ULTIMATE_AMV_CHARSEARCH_MODELS_ROOT";
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const BELOW_NORMAL_PRIORITY_CLASS: u32 = 0x0000_4000;
const STATE_EVENT: &str = "charsearch-state";
const LINE_EVENT: &str = "charsearch-line";

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
struct Episode {
    id: String,
    path: String,
    added_at: u64,
    ready: bool,
    /// Scene Splitter mode ("cpu" / "gpu") whose saved scene list the scan
    /// used, or, for an episode not scanned yet, the one found for it.
    scene_mode: Option<String>,
    scene_count: Option<u64>,
    scan_seconds: Option<f64>,
    scan_device: Option<String>,
    /// The "no face visible" check (backend amv_charsearch/faces.py) has run
    /// over this episode's saved stills. Lists saved before the check
    /// existed read as false, so those episodes get a one-time catch-up.
    faces_done: bool,
    faces_seconds: Option<f64>,
    faces_device: Option<String>,
    /// "scan" / "faces" while that work runs; saved, so a list read back with
    /// it still set means the app was closed or the power went in the middle
    /// ("Interrupted, will resume"). Cleared when the work ends any other way.
    #[serde(skip_serializing_if = "Option::is_none")]
    running: Option<String>,
    /// The file's content fingerprint: the name of its saved scan folder
    /// (`<app data>\character_search\<fingerprint>`), kept so the scan can be
    /// found (and offered for deletion) even once the file is gone.
    #[serde(skip_serializing_if = "Option::is_none")]
    fingerprint: Option<String>,
}

/// One character card of a search: its pictures and whether scenes must
/// show it ("include") or must not ("exclude").
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub(crate) struct SearchCharacter {
    id: String,
    name: String,
    role: String,
    references: Vec<String>,
}

const MAX_CHARACTERS: usize = 10;
const MAX_PICTURES_PER_CHARACTER: usize = 10;
const GEMINI_ROUTE: &str = "gemini";
/// The Gemini searches' own copy of their fields, next to library.json.
const GEMINI_SEARCHES_FILE: &str = "gemini-searches.json";
/// A Gemini search is a list of questions: characters (reference pictures,
/// labelled Person A to D, so at most 4; only the first 3 pictures of each are
/// sent) and typed words, at most 6 together (backend gemini_video
/// MAX_CHARACTERS and MAX_QUESTIONS_PER_SEARCH). Each question is asked once
/// per scene in the same request per piece.
const GEMINI_MAX_CHARACTERS: usize = 4;
const GEMINI_MAX_QUESTIONS: usize = 6;
const GEMINI_MAX_QUERY: usize = 200;
const NO_GEMINI_KEY: &str = "No Gemini key saved yet. Add your key in Settings, App Settings, Character Search.";
const KEY_REMOVED_MESSAGE: &str = "The search stopped because your Gemini key was removed. Its answers so far are saved.";

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
struct SavedSearch {
    id: String,
    name: String,
    characters: Vec<SearchCharacter>,
    /// Lists saved before character cards: the one character's pictures.
    /// Moved into `characters` when the list is read (`upgrade_searches`).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    references: Vec<String>,
    created_at: u64,
    excluded_episodes: Vec<String>,
    /// Why the last run failed (a refused picture, a job that crashed). The
    /// search stays in the list with this reason so the user can fix its
    /// cards and run it again; cleared when a run starts.
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    /// "gemini" for a Gemini (your key) search; empty for On this PC (every
    /// search saved before the Gemini route reads as On this PC).
    #[serde(skip_serializing_if = "String::is_empty")]
    route: String,
    /// Gemini: the typed questions ("close-up of eyes"). The search's
    /// questions are its character cards, then these, in this order.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    queries: Vec<String>,
    /// Gemini: count only people or things clearly on screen.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    clear_shots: bool,
}

impl SavedSearch {
    fn is_gemini(&self) -> bool {
        self.route == GEMINI_ROUTE
    }

    /// Every character with its pictures, in card order, for the Python jobs.
    /// Whether a scene counts as a match is applied by the page; the job uses
    /// the role only to decide what a card with no usable picture does (an
    /// Include card stops the search, an Exclude card is skipped).
    fn characters_payload(&self) -> Value {
        Value::Array(
            self.characters
                .iter()
                .map(|c| json!({ "id": c.id, "role": c.role, "images": c.references }))
                .collect(),
        )
    }

    /// A Gemini search's questions for the job, in the page's order: each
    /// character card, then each typed question.
    fn gemini_questions_payload(&self) -> Value {
        let characters = self.characters.iter().map(|c| {
            json!({ "kind": "character", "id": c.id, "name": c.name.trim(), "images": c.references })
        });
        let typed = self.queries.iter().map(|text| json!({ "kind": "text", "text": text }));
        Value::Array(characters.chain(typed).collect())
    }
}

/// A search saved before character cards held one list of pictures. It
/// becomes one included character holding those pictures; unknown roles are
/// read as include. True when anything changed.
fn upgrade_searches(library: &mut Library) -> bool {
    let mut changed = false;
    for search in &mut library.searches {
        if search.characters.is_empty() && !search.references.is_empty() {
            search.characters.push(SearchCharacter {
                id: format!("{}-c1", search.id),
                name: "Character 1".to_string(),
                role: "include".to_string(),
                references: std::mem::take(&mut search.references),
            });
            changed = true;
        }
        for (number, character) in search.characters.iter_mut().enumerate() {
            if character.role != "include" && character.role != "exclude" {
                character.role = "include".to_string();
                changed = true;
            }
            if character.id.is_empty() {
                character.id = format!("{}-c{}", search.id, number + 1);
                changed = true;
            }
        }
    }
    changed
}

/// The characters a search may run with: 1 to 10 cards, each with 1 to 10
/// pictures, at least one of them included.
fn check_characters(characters: &[SearchCharacter]) -> Result<(), String> {
    if characters.is_empty() || characters.iter().all(|c| c.references.is_empty()) {
        return Err("Add a picture of the character first.".to_string());
    }
    if characters.len() > MAX_CHARACTERS {
        return Err(format!("Use at most {MAX_CHARACTERS} characters for one search."));
    }
    if let Some(empty) = characters.iter().find(|c| c.references.is_empty()) {
        return Err(format!("{} has no picture yet. Add one, or remove that character.", empty.name.trim()));
    }
    if characters.iter().any(|c| c.references.len() > MAX_PICTURES_PER_CHARACTER) {
        return Err(format!("Use at most {MAX_PICTURES_PER_CHARACTER} pictures for one character."));
    }
    if !characters.iter().any(|c| c.role != "exclude") {
        return Err("Set at least one character to Include.".to_string());
    }
    Ok(())
}

fn same_pictures(a: &[SearchCharacter], b: &[SearchCharacter]) -> bool {
    a.len() == b.len() && a.iter().zip(b).all(|(x, y)| x.references == y.references)
}

/// Typed words for a Gemini search: one line, at most 200 characters.
fn clean_query(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(GEMINI_MAX_QUERY).collect()
}

/// The typed questions of a Gemini search: one line each, blanks and
/// repeats dropped.
fn clean_queries(queries: Vec<String>) -> Vec<String> {
    let mut cleaned: Vec<String> = Vec::new();
    for query in queries {
        let query = clean_query(&query);
        if !query.is_empty() && !cleaned.contains(&query) {
            cleaned.push(query);
        }
    }
    cleaned
}

/// What a Gemini search may run with: 1 to 6 questions, at most 4 of them
/// characters, every character with a picture.
fn check_gemini_search(characters: &[SearchCharacter], queries: &[String]) -> Result<(), String> {
    if characters.is_empty() && queries.is_empty() {
        return Err("Add a character or type what to look for first.".to_string());
    }
    if characters.len() > GEMINI_MAX_CHARACTERS {
        return Err(format!("A Gemini search takes up to {GEMINI_MAX_CHARACTERS} characters."));
    }
    if characters.len() + queries.len() > GEMINI_MAX_QUESTIONS {
        return Err(format!("A Gemini search takes up to {GEMINI_MAX_QUESTIONS} questions in all."));
    }
    if let Some(empty) = characters.iter().find(|c| c.references.is_empty()) {
        return Err(format!("{} has no picture yet. Add one, or remove that character.", empty.name.trim()));
    }
    if characters.iter().any(|c| c.references.len() > MAX_PICTURES_PER_CHARACTER) {
        return Err(format!("Use at most {MAX_PICTURES_PER_CHARACTER} pictures for one character."));
    }
    Ok(())
}

/// The saved Gemini search a Search press runs: the shown Gemini search
/// again when its questions are unchanged (or its last run failed and the
/// user fixed it), otherwise a new one at the top of the list. A new search
/// pays only for questions never asked before: answers are saved per question.
fn gemini_search_for_run(
    library: &mut Library,
    search_id: Option<&str>,
    characters: Vec<SearchCharacter>,
    queries: Vec<String>,
    clear_shots: bool,
    name: &str,
) -> String {
    if let Some(existing) = search_id.and_then(|id| library.searches.iter_mut().find(|s| s.id == id && s.is_gemini())) {
        let same = same_pictures(&existing.characters, &characters)
            && existing.queries == queries
            && existing.clear_shots == clear_shots;
        if same || existing.error.is_some() {
            if !same && !name.trim().is_empty() {
                existing.name = name.trim().to_string();
            }
            existing.characters = characters;
            existing.queries = queries;
            existing.clear_shots = clear_shots;
            return existing.id.clone();
        }
    }
    let id = new_id("search");
    let name = match name.trim() {
        "" if characters.is_empty() && !queries.is_empty() => queries.join(", "),
        "" => format!("Search {}", library.searches.len() + 1),
        given => given.to_string(),
    };
    library.searches.insert(
        0,
        SavedSearch {
            id: id.clone(),
            name,
            characters,
            created_at: now_millis(),
            route: GEMINI_ROUTE.to_string(),
            queries,
            clear_shots,
            ..SavedSearch::default()
        },
    );
    id
}

/// The ticked episodes that are in the list: what a Gemini search would
/// cover. An error when it is none.
fn check_ticked(library: &Library, ticked: &[String]) -> Result<HashSet<String>, String> {
    let listed: HashSet<String> =
        library.episodes.iter().filter(|e| ticked.contains(&e.id)).map(|e| e.id.clone()).collect();
    match listed.len() {
        0 if library.episodes.is_empty() => Err("Add an episode first.".to_string()),
        0 => Err("Tick at least one episode to search.".to_string()),
        _ => Ok(listed),
    }
}

/// The search covers these episodes; every other one in the list is unticked.
fn set_ticked(library: &mut Library, search_id: &str, ticked: &HashSet<String>) {
    let others = library.episodes.iter().filter(|e| !ticked.contains(&e.id)).map(|e| e.id.clone()).collect();
    if let Some(search) = library.searches.iter_mut().find(|s| s.id == search_id) {
        search.excluded_episodes = others;
    }
}

/// The job request for a Gemini search (backend gemini_video): the episodes
/// with their scenes, the ones left out with the reason, the questions, and
/// the development values (always empty in a release build, see
/// `dev_settings`).
fn gemini_request(search: &SavedSearch, episodes: Vec<Value>, full: bool, left_out: &[Value], dev: &DevSettings, tier: &str) -> Value {
    json!({
        "searchId": search.id,
        "episodes": episodes,
        "questions": search.gemini_questions_payload(),
        "clearShots": search.clear_shots,
        "replayOnly": !full,
        "tier": tier,
        "pieceSeconds": dev.gemini_piece_seconds,
        "crf": dev.gemini_crf,
        "leftOut": left_out,
    })
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
struct Library {
    episodes: Vec<Episode>,
    searches: Vec<SavedSearch>,
    /// The scan queue was paused; it stays paused after a restart until the
    /// user presses Resume.
    paused: bool,
}

/// What an episode is doing right now (not saved).
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct Live {
    /// "waiting" | "detecting" | "preparing" | "scanning" | "faces" | "ready" | "error"
    /// ("faces": the episode is searchable and its face check is running)
    stage: String,
    percent: Option<f64>,
    message: Option<String>,
    device: Option<String>,
    error: Option<String>,
    /// The step inside the stage, for the page's status: "scenes" (finding
    /// scenes), "models", "stills" (reading stills), "characters"
    /// (recognising characters), "faces" (checking faces).
    step: Option<String>,
    /// When this episode's current scan or face check began (ms since 1970),
    /// for the elapsed time.
    started_at: Option<u64>,
    /// This run picks up a scan or face check that was interrupted.
    resumed: bool,
    /// Waiting to pick up work that was interrupted (app closed, power cut).
    interrupted: bool,
}

impl Live {
    fn stage(stage: &str) -> Self {
        Live {
            stage: stage.to_string(),
            percent: None,
            message: None,
            device: None,
            error: None,
            step: None,
            started_at: None,
            resumed: false,
            interrupted: false,
        }
    }
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
pub(crate) struct DevSettings {
    gpu_runtime: Option<String>,
    models_root: Option<String>,
    /// Gemini route: piece length in seconds (default 118), video quality
    /// (x264 crf, default 34) and the page's starting cutoffs for character
    /// and typed questions (default 0.30 each).
    gemini_piece_seconds: Option<f64>,
    gemini_crf: Option<u32>,
    gemini_cutoff: Option<f64>,
    gemini_words_cutoff: Option<f64>,
}

/// The two search slots, see the top of this file.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Slot {
    View,
    Gemini,
}

impl Slot {
    fn pid(self) -> &'static OnceLock<Mutex<Option<u32>>> {
        match self {
            Slot::View => &CHARSEARCH_SEARCH_PID,
            Slot::Gemini => &CHARSEARCH_GEMINI_PID,
        }
    }
}

/// The job in one search slot.
#[derive(Default)]
struct SearchJob {
    stdin: Option<Box<dyn Write + Send>>,
    /// The search it runs, from the moment its episodes are chosen (the
    /// process itself starts a little later).
    running: Option<String>,
    /// Moves on with every start and stop, so an older job goes silent.
    generation: u64,
    /// Commands given before the process was up; written as soon as it is.
    queued: Vec<String>,
}

impl SearchJob {
    /// Sends a command to the running job. False when it did not take it (no
    /// job, or its process is gone).
    fn tell(&mut self, command: &Value) -> bool {
        if self.running.is_none() {
            return false;
        }
        let line = format!("{command}\n");
        match self.stdin.as_mut() {
            Some(stdin) => stdin.write_all(line.as_bytes()).and_then(|_| stdin.flush()).is_ok(),
            None => {
                self.queued.push(line);
                true
            }
        }
    }

    /// The process is up: commands go straight to it, the queued ones first.
    fn attach(&mut self, stdin: Option<Box<dyn Write + Send>>) {
        self.stdin = stdin;
        let queued = std::mem::take(&mut self.queued);
        if let Some(stdin) = self.stdin.as_mut() {
            for line in queued {
                let _ = stdin.write_all(line.as_bytes());
            }
            let _ = stdin.flush();
        }
    }

    /// The slot is taken for a run of this search. Returns its generation.
    fn begin(&mut self, search_id: &str) -> u64 {
        // The caller stopped the slot; this only matters if another start got
        // in between, so that no job is ever left running unseen.
        if let Some(mut stdin) = self.stdin.take() {
            let _ = stdin.write_all(b"cancel\n").and_then(|_| stdin.flush());
        }
        self.generation += 1;
        self.running = Some(search_id.to_string());
        self.queued.clear();
        self.generation
    }

    /// The run of `generation` is over (nothing happens when a newer one took the slot).
    fn end(&mut self, generation: u64) {
        if self.generation == generation {
            self.running = None;
            self.stdin = None;
            self.queued.clear();
        }
    }
}

#[derive(Default)]
struct State {
    loaded: bool,
    library: Library,
    live: HashMap<String, Live>,
    paused: bool,
    clip_mode: String,
    /// The search shown on the page. Set by the user's own actions only.
    active_search: Option<String>,
    scanning: Option<String>,
    scan_cancel: bool,
    scan_stdin: Option<ChildStdin>,
    /// The shown search's job.
    view: SearchJob,
    /// The run that may ask Google.
    gemini: SearchJob,
    /// Episodes whose face check failed this session, with the reason. Not
    /// retried on its own (no endless loop when offline); Retry clears it.
    faces_failed: HashMap<String, String>,
    /// Said once to the page: the saved list was damaged and recovered (or lost).
    library_notice: Option<String>,
    /// The saved scan of the episode just removed, offered for deletion.
    removed_scan: Option<RemovedScan>,
    /// The app is installing or repairing its Python parts: nothing of
    /// Character Search runs until it ends (its jobs use those parts).
    setup_running: bool,
    /// The Gemini search the user pressed Search for this session, while it is
    /// at work (see `gemini_live`). Cleared by Cancel, by a failed run, and as
    /// soon as every episode of `gemini_asked` is answered, failed or gone.
    gemini_armed: Option<String>,
    /// The only episodes the armed search may send to Google: those ticked
    /// when the user pressed Search (also while their scenes are still being
    /// found), and those ticked by hand on the Gemini route while it is at
    /// work. An episode added later is never in it. Never saved.
    gemini_asked: HashSet<String>,
    /// Episodes the current (or last) Gemini run took care of: handed to its
    /// job, or reported as left out.
    gemini_covered: HashSet<String>,
    /// A Gemini run is due: Search was just pressed, or more episodes of the
    /// press got their scenes, or were ticked by hand. While a run is going,
    /// the next one starts when it ends (saved answers are not sent again).
    gemini_pending: bool,
    /// The page's route is Gemini (your key): the queue only finds scenes.
    /// The page sends its route before anything is queued and on every change.
    gemini_route: bool,
    /// Episodes whose saved scene list was seen this session, with its scene
    /// count. Not saved: worked out again from the saved lists.
    scenes: HashMap<String, u64>,
    /// The episode being worked on is past finding its scenes (character scan
    /// or face check): work the Gemini route does not need.
    local_steps: bool,
}

impl State {
    fn job(&mut self, slot: Slot) -> &mut SearchJob {
        match slot {
            Slot::View => &mut self.view,
            Slot::Gemini => &mut self.gemini,
        }
    }

    fn search(&self, search_id: &str) -> Option<&SavedSearch> {
        self.library.searches.iter().find(|s| s.id == search_id)
    }
}

/// A removed episode's saved scan, which the page offers to delete (about
/// 150 MB per episode). Kept, re-adding the episode needs no new scan.
#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct RemovedScan {
    fingerprint: String,
    name: String,
    bytes: u64,
}

static STATE: OnceLock<Mutex<State>> = OnceLock::new();
static WORKER_RUNNING: AtomicBool = AtomicBool::new(false);
static ID_COUNTER: AtomicU64 = AtomicU64::new(0);

fn with_state<R>(f: impl FnOnce(&mut State) -> R) -> R {
    let mutex = STATE.get_or_init(|| Mutex::new(State::default()));
    let mut guard = match mutex.lock() {
        Ok(guard) => guard,
        Err(poisoned) => poisoned.into_inner(),
    };
    f(&mut guard)
}

fn now_millis() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis() as u64).unwrap_or(0)
}

fn new_id(prefix: &str) -> String {
    let n = ID_COUNTER.fetch_add(1, Ordering::SeqCst);
    format!("{prefix}-{}-{n}", now_millis())
}

fn library_dir() -> PathBuf {
    app_state_dir().join(LIBRARY_DIR)
}

/// The file at `path + suffix` (`library.json` -> `library.json.bak`).
fn with_suffix(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.file_name().map(|n| n.to_os_string()).unwrap_or_default();
    name.push(suffix);
    path.with_file_name(name)
}

/// Writes to a temporary name, forces the bytes onto the disk, then renames
/// over the target: a power cut leaves the old file or the new one, never a
/// renamed but empty or half-written file.
fn write_bytes_durable(path: &Path, bytes: &[u8]) -> Result<(), String> {
    let tmp = write_synced_tmp(path, bytes)?;
    fs::rename(&tmp, path).map_err(|e| e.to_string())
}

/// `path + ".tmp"` with the bytes forced onto the disk; the caller renames it.
fn write_synced_tmp(path: &Path, bytes: &[u8]) -> Result<PathBuf, String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let tmp = with_suffix(path, ".tmp");
    let mut file = fs::File::create(&tmp).map_err(|e| e.to_string())?;
    file.write_all(bytes).map_err(|e| e.to_string())?;
    file.sync_all().map_err(|e| e.to_string())?;
    Ok(tmp)
}

fn write_json_atomic(path: &Path, value: &impl Serialize) -> Result<(), String> {
    let text = serde_json::to_string_pretty(value).map_err(|e| e.to_string())?;
    write_bytes_durable(path, text.as_bytes())
}

fn read_library(path: &Path) -> Result<Library, String> {
    let bytes = fs::read(path).map_err(|e| e.to_string())?;
    serde_json::from_slice::<Library>(&bytes).map_err(|e| e.to_string())
}

/// Saves the episode list and saved searches. The file being replaced is
/// kept as `library.json.bak` first, but only when it reads as a whole list,
/// so the backup is always the last good copy.
fn save_library_in(dir: &Path, library: &Library) -> Result<(), String> {
    let file = dir.join("library.json");
    let text = serde_json::to_string_pretty(library).map_err(|e| e.to_string())?;
    let tmp = write_synced_tmp(&file, text.as_bytes())?;
    if read_library(&file).is_ok() {
        let _ = fs::rename(&file, with_suffix(&file, ".bak"));
    }
    fs::rename(&tmp, &file).map_err(|e| e.to_string())?;
    keep_gemini_searches(dir, library);
    Ok(())
}

/// What makes a saved search a Gemini search. Builds from before the Gemini
/// route share the data folder, do not know these fields and leave them out
/// when they save the list, so they are kept in a file of their own too.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
struct GeminiSearchFields {
    queries: Vec<String>,
    clear_shots: bool,
}

type GeminiSearches = std::collections::BTreeMap<String, GeminiSearchFields>;

fn read_gemini_searches(dir: &Path) -> GeminiSearches {
    fs::read(dir.join(GEMINI_SEARCHES_FILE)).ok().and_then(|bytes| serde_json::from_slice(&bytes).ok()).unwrap_or_default()
}

/// Writes the Gemini fields of every saved Gemini search, when they changed.
fn keep_gemini_searches(dir: &Path, library: &Library) {
    let now: GeminiSearches = library
        .searches
        .iter()
        .filter(|s| s.is_gemini())
        .map(|s| (s.id.clone(), GeminiSearchFields { queries: s.queries.clone(), clear_shots: s.clear_shots }))
        .collect();
    if now == read_gemini_searches(dir) {
        return;
    }
    if let Err(error) = write_json_atomic(&dir.join(GEMINI_SEARCHES_FILE), &now) {
        log_warn("charsearch.library.gemini.save.error", "Could not keep the Gemini searches' own copy", json!({ "error": error }));
    }
}

/// Gives saved Gemini searches back what another build's save left out. A
/// search deleted there stays deleted. That build could only fail to run
/// one, so its reason goes. Returns how many were restored.
fn restore_gemini_searches(dir: &Path, library: &mut Library) -> usize {
    let mut kept = read_gemini_searches(dir);
    let mut restored = 0;
    for search in library.searches.iter_mut().filter(|s| !s.is_gemini()) {
        let Some(fields) = kept.remove(&search.id) else { continue };
        search.route = GEMINI_ROUTE.to_string();
        search.queries = fields.queries;
        search.clear_shots = fields.clear_shots;
        search.error = None;
        restored += 1;
    }
    restored
}

fn save_library(library: &Library) {
    if let Err(error) = save_library_in(&library_dir(), library) {
        log_error("charsearch.library.save.error", "Could not save the character search list", json!({ "error": error }));
    }
}

/// Reads the episode list and saved searches, recovering from a damaged
/// file (a power cut while saving, a disk error) instead of starting empty
/// and then saving that empty list over everything. Order: the list itself,
/// a whole temporary file a cut left behind, then the last good copy. A
/// damaged list is moved aside (`library.damaged-<time>.json`), never
/// overwritten. Returns the list and, when something was recovered or lost,
/// a sentence for the page.
fn load_library_in(dir: &Path) -> (Library, Option<String>) {
    let file = dir.join("library.json");
    let damaged = match fs::metadata(&file) {
        Err(_) => None,
        Ok(_) => match read_library(&file) {
            Ok(library) => return (library, None),
            Err(error) => Some(error),
        },
    };
    let mut kept_as = None;
    if let Some(error) = &damaged {
        let aside = dir.join(format!("library.damaged-{}.json", now_millis()));
        if fs::rename(&file, &aside).is_ok() {
            kept_as = Some(aside.to_string_lossy().to_string());
        }
        log_warn(
            "charsearch.library.read.error",
            "The character search list could not be read; recovering",
            json!({ "error": error, "keptAs": &kept_as }),
        );
    }
    // A temporary file is only left behind when the very last save was cut
    // off, so a whole one is never older than the backup.
    for (candidate, newest) in [(with_suffix(&file, ".tmp"), true), (with_suffix(&file, ".bak"), false)] {
        if let Ok(library) = read_library(&candidate) {
            log_warn(
                "charsearch.library.recovered",
                "The character search list was restored from its last good copy",
                json!({ "from": candidate.to_string_lossy(), "episodes": library.episodes.len(), "searches": library.searches.len() }),
            );
            if let Err(error) = save_library_in(dir, &library) {
                log_error("charsearch.library.save.error", "Could not save the restored character search list", json!({ "error": error }));
            }
            // The newest save cut off just before its rename loses nothing.
            if newest && damaged.is_none() {
                return (library, None);
            }
            let notice = "The episode list and saved searches were damaged, probably by a power cut, and were restored from the last good copy. Changes from the last moments before it may be missing.";
            return (library, Some(notice.to_string()));
        }
    }
    let notice = damaged.map(|_| match &kept_as {
        Some(path) => format!("The episode list and saved searches could not be read and no good copy was found, so the list starts empty. The damaged file was kept as {path}."),
        None => "The episode list and saved searches could not be read and no good copy was found, so the list starts empty.".to_string(),
    });
    (Library::default(), notice)
}

fn ensure_loaded(state: &mut State) {
    if state.loaded {
        return;
    }
    state.loaded = true;
    if state.clip_mode.is_empty() {
        state.clip_mode = "cpu".to_string();
    }
    let (library, notice) = load_library_in(&library_dir());
    state.library = library;
    state.library_notice = notice;
    state.paused = state.library.paused;
    remove_leftover_tmp_files(&library_dir());
    let restored = restore_gemini_searches(&library_dir(), &mut state.library);
    if restored > 0 {
        log_info(
            "charsearch.library.gemini.restored",
            "Gemini searches another version of the app had saved without their questions were restored",
            json!({ "searches": restored }),
        );
        save_library(&state.library);
    } else {
        keep_gemini_searches(&library_dir(), &state.library);
    }
    if upgrade_episode_paths(&mut state.library, full_path) {
        log_info("charsearch.library.paths", "Episode paths rewritten to their full names", json!({}));
        save_library(&state.library);
    }
    if upgrade_searches(&mut state.library) {
        log_info("charsearch.library.characters", "Saved searches moved to character cards", json!({}));
        save_library(&state.library);
    }
    for episode in &state.library.episodes {
        state.live.insert(episode.id.clone(), live_after_restart(episode));
    }
}

/// Deletes the `*.tmp` files a cut-off save left in the list folder, its job
/// requests and its card pictures. Runs once, after the list was read (which
/// already used a whole `library.json.tmp` if it needed it); a write takes
/// milliseconds, so anything older than a minute belongs to no running save.
fn remove_leftover_tmp_files(dir: &Path) -> usize {
    let limit = SystemTime::now().checked_sub(Duration::from_secs(60)).unwrap_or(UNIX_EPOCH);
    let mut removed = 0;
    for folder in [dir.to_path_buf(), dir.join("jobs"), dir.join("references")] {
        let Ok(entries) = fs::read_dir(&folder) else { continue };
        for entry in entries.flatten() {
            let path = entry.path();
            let old = entry.metadata().ok().and_then(|m| m.modified().ok()).map(|t| t < limit).unwrap_or(false);
            if old && path.is_file() && path.extension().map(|e| e == "tmp").unwrap_or(false) && fs::remove_file(&path).is_ok() {
                removed += 1;
            }
        }
    }
    if removed > 0 {
        log_info("charsearch.library.leftovers", "Removed half-written files left by an earlier stop", json!({ "removed": removed }));
    }
    removed
}

/// An episode's status when the list is read at start-up. Work still marked
/// as running was cut off (app closed, power cut): "Interrupted, will resume".
fn live_after_restart(episode: &Episode) -> Live {
    let stage = if episode.ready { "ready" } else { "waiting" };
    Live { interrupted: episode.running.is_some(), ..Live::stage(stage) }
}

fn file_name(path: &str) -> String {
    Path::new(path).file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_else(|| path.to_string())
}

/// Longest path classic Windows programs can open by name (MAX_PATH less the
/// terminating zero), in UTF-16 units.
const CLASSIC_MAX_PATH: usize = 259;

/// Asks Windows for the long (real) or short (8.3) form of an existing file's
/// path. None when Windows has no answer (file gone, or short names turned off
/// on that drive).
#[cfg(windows)]
fn windows_path_form(path: &str, long: bool) -> Option<String> {
    use std::os::windows::ffi::OsStrExt;
    use windows::core::PCWSTR;
    use windows::Win32::Storage::FileSystem::{GetLongPathNameW, GetShortPathNameW};

    // The \\?\ prefix lets both calls read paths past 260 characters whatever
    // the PC's long path setting is. Only plain drive paths get it.
    let bytes = path.as_bytes();
    let prefixed = bytes.len() > 2 && bytes[1] == b':' && bytes[2] == b'\\';
    let input = if prefixed { format!(r"\\?\{path}") } else { path.to_string() };
    let wide: Vec<u16> = std::ffi::OsStr::new(&input).encode_wide().chain(std::iter::once(0)).collect();
    let call = |buffer: Option<&mut [u16]>| unsafe {
        if long {
            GetLongPathNameW(PCWSTR(wide.as_ptr()), buffer)
        } else {
            GetShortPathNameW(PCWSTR(wide.as_ptr()), buffer)
        }
    };
    let needed = call(None) as usize;
    if needed == 0 {
        return None;
    }
    let mut buffer = vec![0u16; needed];
    let written = call(Some(&mut buffer)) as usize;
    if written == 0 || written >= buffer.len() {
        return None;
    }
    let text = String::from_utf16(&buffer[..written]).ok()?;
    Some(if prefixed { text.strip_prefix(r"\\?\").unwrap_or(&text).to_string() } else { text })
}

#[cfg(not(windows))]
fn windows_path_form(_path: &str, _long: bool) -> Option<String> {
    None
}

/// The real, full path of an episode. Windows hands the file picker and drag
/// and drop the old short form of any path longer than 260 characters (for
/// example `D:\ANIME~1\SHOWNA~1\EPISOD~1.MKV`), which the page
/// then showed as the episode's name. Unchanged when Windows has no long form.
fn full_path(path: &str) -> String {
    windows_path_form(path, true).filter(|long| !long.is_empty()).unwrap_or_else(|| path.to_string())
}

/// The path handed to scene detection and the Python jobs. They open the file
/// by name, which fails for paths over 260 characters on PCs where Windows'
/// long path support is off (its default), so a path that long goes to them in
/// its short form: the same file, a name they can open. Shorter paths, and
/// drives with short names turned off, go as they are.
fn tool_path(path: &str) -> String {
    if path.encode_utf16().count() <= CLASSIC_MAX_PATH {
        return path.to_string();
    }
    windows_path_form(path, false)
        .filter(|short| !short.is_empty() && short.encode_utf16().count() <= CLASSIC_MAX_PATH)
        .unwrap_or_else(|| path.to_string())
}

/// Older lists saved the short form the file picker handed over. Rewrites
/// those to the real path (ids stay, so saved searches and scans still match)
/// and drops an episode that turns out to be a second copy of one already in
/// the list. True when anything changed.
fn upgrade_episode_paths(library: &mut Library, full: impl Fn(&str) -> String) -> bool {
    let mut changed = false;
    let mut seen: Vec<String> = Vec::new();
    let mut dropped: Vec<String> = Vec::new();
    library.episodes.retain_mut(|episode| {
        let real = full(&episode.path);
        if real != episode.path {
            episode.path = real;
            changed = true;
        }
        let key = episode.path.to_lowercase();
        if seen.contains(&key) {
            dropped.push(episode.id.clone());
            changed = true;
            return false;
        }
        seen.push(key);
        true
    });
    for search in &mut library.searches {
        search.excluded_episodes.retain(|id| !dropped.contains(id));
    }
    changed
}

fn scenes_found(state: &State, episode: &Episode) -> Option<u64> {
    if episode.ready { episode.scene_count } else { state.scenes.get(&episode.id).copied() }
}

fn snapshot(state: &State) -> Value {
    let episodes: Vec<Value> = state
        .library
        .episodes
        .iter()
        .map(|episode| {
            let live = state.live.get(&episode.id).cloned().unwrap_or_else(|| Live::stage("waiting"));
            json!({
                "id": episode.id,
                "path": episode.path,
                "name": file_name(&episode.path),
                "addedAt": episode.added_at,
                "ready": episode.ready,
                "sceneCount": episode.scene_count,
                // How many scenes a Gemini search can use now (null: not found yet).
                "scenesFound": scenes_found(state, episode),
                "scanSeconds": episode.scan_seconds,
                "scanDevice": episode.scan_device,
                "facesDone": episode.faces_done,
                "facesError": state.faces_failed.get(&episode.id),
                "status": live.stage,
                "percent": live.percent,
                "message": live.message,
                "device": live.device,
                "error": live.error,
                "step": live.step,
                "startedAt": live.started_at,
                "resumed": live.resumed,
                "interrupted": live.interrupted,
            })
        })
        .collect();
    json!({
        "episodes": episodes,
        "searches": state.library.searches,
        "paused": state.paused,
        "activeSearchId": state.active_search,
        "searchRunning": state.view.running,
        // The Gemini search still at work, shown or not: asking Google
        // ("running"), or waiting for the scenes of its episodes. "episodes":
        // the ones it may send, and no other.
        "geminiRun": gemini_live(state).map(|id| json!({
            "searchId": id,
            "running": state.gemini.running.is_some(),
            "episodes": state.library.episodes.iter().filter(|e| gemini_asks(state, &e.id)).map(|e| &e.id).collect::<Vec<_>>(),
        })),
        "scanningEpisodeId": state.scanning,
        "jobDevice": job_device(),
        "dev": if cfg!(debug_assertions) { Some(dev_settings()) } else { None },
        "removedScan": state.removed_scan,
        "setupRunning": state.setup_running,
        "gemini": gemini_key::summary(),
    })
}

// -- dependency setup -----------------------------------------------------------

const SETUP_MESSAGE: &str = "The app is installing or repairing its parts. Search again when that finishes.";

/// The app is about to install or repair its Python parts (Settings engine
/// switch, setup wizard, repair): every Character Search process is stopped,
/// since a job running from files being replaced can fail half-way or hold
/// them open so the install fails. Nothing starts again until
/// `release_after_dependency_setup`; what was saved is kept and the scan
/// resumes then.
pub(crate) fn hold_for_dependency_setup(app: &AppHandle) {
    with_state(|state| state.setup_running = true);
    log_info("charsearch.setup.hold", "Stopping character search while the app installs its parts", Value::Null);
    stop_current_scan();
    for search_id in stop_every_search() {
        emit_line(app, "search", json!({ "type": "error", "searchId": search_id, "message": SETUP_MESSAGE }));
    }
    kill_child_pid(&CHARSEARCH_GALLERY_PID);
    kill_child_pid(&CHARSEARCH_KEYCHECK_PID);
    stop_detect_server();
    let started = std::time::Instant::now();
    while with_state(|state| state.scanning.is_some()) && started.elapsed() < Duration::from_secs(5) {
        thread::sleep(Duration::from_millis(100));
    }
    emit_state(app);
}

/// The install or repair ended (either way): the scan queue picks up again.
pub(crate) fn release_after_dependency_setup(app: &AppHandle) {
    with_state(|state| state.setup_running = false);
    log_info("charsearch.setup.release", "Character search may run again", Value::Null);
    kick_worker(app);
    emit_state(app);
}

// -- saved scans --------------------------------------------------------------

/// Where the Python jobs keep every episode's saved scan (backend
/// amv_charsearch/cache.py default_root), one folder per file content.
fn scans_root() -> PathBuf {
    app_state_dir().join(SCANS_DIR)
}

/// The episode's content fingerprint: saved with the episode, or worked out
/// from the file (None when the file is gone and none was saved).
fn episode_fingerprint(episode: &Episode) -> Option<String> {
    episode.fingerprint.clone().or_else(|| content_fingerprint(Path::new(&episode.path)))
}

/// A fingerprint names a scan folder only when it is plain hex (never a path).
fn scan_folder_in(root: &Path, fingerprint: &str) -> Option<PathBuf> {
    let plain = !fingerprint.is_empty() && fingerprint.len() <= 128 && fingerprint.chars().all(|c| c.is_ascii_hexdigit());
    plain.then(|| root.join(fingerprint))
}

/// The scan a just-removed episode leaves behind, if it has one and no other
/// episode in the list uses the same file content.
fn removed_scan_offer(root: &Path, library: &Library, removed: &Episode, fingerprint: Option<String>) -> Option<RemovedScan> {
    let fingerprint = fingerprint?;
    let folder = scan_folder_in(root, &fingerprint)?;
    if !folder.is_dir() || library.episodes.iter().any(|e| episode_fingerprint(e).as_deref() == Some(fingerprint.as_str())) {
        return None;
    }
    let (_files, bytes) = dir_file_stats(&folder);
    Some(RemovedScan { fingerprint, name: file_name(&removed.path), bytes })
}

fn emit_state(app: &AppHandle) {
    let value = with_state(|state| snapshot(state));
    let _ = app.emit(STATE_EVENT, value);
}

fn emit_line(app: &AppHandle, job: &str, line: Value) {
    let _ = app.emit(LINE_EVENT, json!({ "job": job, "line": line }));
}

// -- development-only settings ------------------------------------------------

fn dev_file() -> PathBuf {
    library_dir().join("dev.json")
}

/// Development builds only: the CUDA 13 runtime folder that lets character
/// search use the graphics card, and an optional models folder (to show the
/// first-run download). Release builds always return nothing, and their jobs
/// never see these variables, even when inherited from the environment.
pub(crate) fn dev_settings() -> DevSettings {
    if !cfg!(debug_assertions) {
        return DevSettings::default();
    }
    let mut settings = saved_dev_settings();
    let clean = |value: Option<String>| value.map(|v| v.trim().to_string()).filter(|v| !v.is_empty());
    settings.gpu_runtime = clean(settings.gpu_runtime).or_else(|| clean(std::env::var(GPU_RUNTIME_ENV).ok()));
    settings.models_root = clean(settings.models_root).or_else(|| clean(std::env::var(MODELS_ROOT_ENV).ok()));
    settings
}

/// The development settings file as saved (no values from the environment).
fn saved_dev_settings() -> DevSettings {
    fs::read_to_string(dev_file()).ok().and_then(|text| serde_json::from_str(&text).ok()).unwrap_or_default()
}

/// "gpu" when the app's AI engine is set up for the graphics card (or a
/// development build has a GPU runtime folder that exists); otherwise the
/// processor. The job still reports what really ran: when the graphics card
/// libraries cannot load, the job runs on the processor and says so.
fn job_device() -> &'static str {
    match dev_settings().gpu_runtime {
        Some(path) if Path::new(&path).is_dir() => "gpu",
        _ if setup_wants_gpu(&app_state_dir().join("config.json")) => "gpu",
        _ => "cpu",
    }
}

/// True when the saved setup is the graphics card one and the processor is
/// not forced. A missing or unreadable settings file means the processor.
fn setup_wants_gpu(config_file: &Path) -> bool {
    let Some(config) = fs::read_to_string(config_file).ok().and_then(|text| serde_json::from_str::<Value>(&text).ok())
    else {
        return false;
    };
    config.get("setup_type").and_then(Value::as_str) == Some("gpu")
        && config.get("force_cpu").and_then(Value::as_bool) != Some(true)
}

fn charsearch_command(script: &Path, args: &[&str], background: bool) -> Result<Command, String> {
    let root = app_root()?;
    let mut command = cmd(python_exe_checked(&root)?);
    command.arg("-I").arg(script).args(args).current_dir(&root);
    apply_python_env(&mut command);
    command.env_remove(GPU_RUNTIME_ENV).env_remove(MODELS_ROOT_ENV);
    // No job sees a Gemini key it was not handed (start_gemini_job and the
    // key check set the app's own variable again, for that one job).
    for name in gemini_key::INHERITED_KEY_ENVS {
        command.env_remove(name);
    }
    if cfg!(debug_assertions) {
        let dev = dev_settings();
        if let Some(path) = dev.gpu_runtime.filter(|p| Path::new(p).is_dir()) {
            command.env(GPU_RUNTIME_ENV, path);
        }
        if let Some(path) = dev.models_root {
            command.env(MODELS_ROOT_ENV, path);
        }
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        // Background scans run below normal priority (their ffmpeg readers
        // inherit it), so the app and other work stay responsive.
        let flags = if background { CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS } else { CREATE_NO_WINDOW };
        command.creation_flags(flags);
    }
    #[cfg(not(target_os = "windows"))]
    let _ = background;
    Ok(command)
}

fn charsearch_cli(root: &Path) -> PathBuf {
    root.join("backend").join("charsearch_cli.py")
}

fn write_request(name: &str, value: &Value) -> Result<PathBuf, String> {
    let path = library_dir().join("jobs").join(format!("{name}.json"));
    write_json_atomic(&path, value)?;
    Ok(path)
}

fn stderr_tail(stderr: std::process::ChildStderr) -> thread::JoinHandle<String> {
    thread::spawn(move || {
        const MAX_TAIL: usize = 8 * 1024;
        let mut tail = String::new();
        for line in BufReader::new(stderr).lines() {
            let Ok(line) = line else { break };
            tail.push_str(&line);
            tail.push('\n');
            if tail.len() > MAX_TAIL {
                let cut = tail.len() - MAX_TAIL;
                tail.drain(..cut);
            }
        }
        tail
    })
}

// -- scene lists ----------------------------------------------------------------

fn app_data_dir(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_data_dir().ok()
}

fn saved_scene_list(app: &AppHandle, path: &str, mode: &str) -> Option<Value> {
    saved_scene_list_in(&app_data_dir(app)?, path, mode)
}

/// The scene list Scene Splitter (or an earlier Character Search scan) saved
/// for this file: the same lookup Scene Splitter does, keyed by the file's
/// content (not its path) and the mode, so a renamed or copied episode still
/// finds it. Both pages detect with `scene_detection_request`'s settings.
fn saved_scene_list_in(app_data: &Path, path: &str, mode: &str) -> Option<Value> {
    let key = scene_cache_key(Path::new(path), mode)?;
    let payload = read_scene_cache(&scene_cache_path(app_data, &key))?;
    payload.get("scenes").and_then(Value::as_array).filter(|s| !s.is_empty())?;
    Some(payload)
}

/// An episode's saved scene list and the mode it was found in: the list this
/// episode used before comes first, so changing the engine setting between a
/// Gemini search and a scan never finds the scenes twice. An episode not
/// scanned yet also takes the list of the mode set now.
fn episode_scene_list_in(app_data: &Path, episode: &Episode, clip_mode: &str) -> Option<(String, Value)> {
    let list = |mode: &str| saved_scene_list_in(app_data, &episode.path, mode).map(|payload| (mode.to_string(), payload));
    let used = episode.scene_mode.as_deref().unwrap_or(clip_mode);
    let found = list(used);
    if found.is_some() || episode.ready || used == clip_mode {
        return found;
    }
    list(clip_mode)
}

/// How a detection's output ended.
enum DetectOutput {
    Done(Value),
    Error(String),
    /// The output stopped without a result; `started` is true once the
    /// detector had reported any progress for this episode.
    Ended { started: bool },
}

/// Reads detection output up to its result. Progress goes to this episode's
/// row on the Character Search page only, never to Scene Splitter's events.
fn read_detection(app: &AppHandle, episode_id: &str, lines: &mut impl Iterator<Item = std::io::Result<String>>) -> DetectOutput {
    let mut started = false;
    for line in lines {
        let Ok(line) = line else { break };
        let Ok(value) = serde_json::from_str::<Value>(line.trim()) else { continue };
        match value.get("type").and_then(Value::as_str) {
            Some("progress") => {
                started = true;
                let percent = value.get("percent").and_then(Value::as_f64);
                with_state(|state| {
                    let live = state.live.entry(episode_id.to_string()).or_insert_with(|| Live::stage("detecting"));
                    live.stage = "detecting".to_string();
                    live.step = Some("scenes".to_string());
                    live.percent = percent;
                });
                emit_state(app);
            }
            Some("done") => return DetectOutput::Done(value),
            Some("error") => {
                let message = value.get("message").and_then(Value::as_str).unwrap_or("Scene detection failed.");
                return DetectOutput::Error(message.to_string());
            }
            _ => {}
        }
    }
    DetectOutput::Ended { started }
}

/// Keeps the last 8 KB of a process's error output while it runs (the pipe
/// must be read or a chatty process blocks on it).
fn shared_stderr_tail(stderr: std::process::ChildStderr) -> Arc<Mutex<String>> {
    const MAX_TAIL: usize = 8 * 1024;
    let tail = Arc::new(Mutex::new(String::new()));
    let sink = Arc::clone(&tail);
    thread::spawn(move || {
        for line in BufReader::new(stderr).lines() {
            let Ok(line) = line else { break };
            let mut text = sink.lock().unwrap_or_else(|p| p.into_inner());
            text.push_str(&line);
            text.push('\n');
            if text.len() > MAX_TAIL {
                let mut cut = text.len() - MAX_TAIL;
                while !text.is_char_boundary(cut) {
                    cut += 1;
                }
                text.drain(..cut);
            }
        }
    });
    tail
}

fn tail_text(tail: &Arc<Mutex<String>>) -> String {
    tail.lock().map(|t| t.trim().to_string()).unwrap_or_default()
}

/// Character Search's own warm scene detector for graphics-card mode: a
/// `clip_cli.py --server` process of its own (Scene Splitter keeps a separate
/// one), started when the queue first needs detection and stopped when the
/// queue is empty. Its pid sits in CHARSEARCH_DETECT_PID for its whole life,
/// so Pause, removing the episode being scanned, closing the app and updates
/// all stop it; Scene Splitter's Cancel never sees it.
struct DetectServer {
    child: Child,
    stdin: ChildStdin,
    stdout: std::io::Lines<BufReader<ChildStdout>>,
    stderr: Arc<Mutex<String>>,
}

impl DetectServer {
    fn alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    /// Asks it to quit, and kills it if it has not within two seconds.
    fn stop(mut self) {
        let _ = self.stdin.write_all(b"{\"command\":\"quit\"}\n");
        let _ = self.stdin.flush();
        for _ in 0..20 {
            if !self.alive() {
                break;
            }
            thread::sleep(Duration::from_millis(100));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
        clear_child_pid(&CHARSEARCH_DETECT_PID);
    }
}

static DETECT_SERVER: Mutex<Option<DetectServer>> = Mutex::new(None);

fn detect_server_slot() -> std::sync::MutexGuard<'static, Option<DetectServer>> {
    DETECT_SERVER.lock().unwrap_or_else(|p| p.into_inner())
}

/// Starts the detector and waits until its model is loaded ("READY").
fn start_detect_server() -> Result<DetectServer, String> {
    let root = app_root()?;
    let script = clip_cli_path(&root);
    // Only ever started for the graphics card: normal priority, like Scene
    // Splitter's detector (detection_below_normal).
    let mut command = charsearch_command(&script, &["--server"], detection_below_normal("gpu"))?;
    command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = command.spawn().map_err(|e| format!("Could not start scene detection: {e}"))?;
    store_child_pid(&CHARSEARCH_DETECT_PID, child.id());
    let (Some(stdin), Some(stdout), Some(stderr)) = (child.stdin.take(), child.stdout.take(), child.stderr.take()) else {
        let _ = child.kill();
        let _ = child.wait();
        clear_child_pid(&CHARSEARCH_DETECT_PID);
        return Err("Could not talk to scene detection.".to_string());
    };
    let mut server = DetectServer { child, stdin, stdout: BufReader::new(stdout).lines(), stderr: shared_stderr_tail(stderr) };
    loop {
        let line = match server.stdout.next() {
            Some(Ok(line)) => line,
            _ => {
                let tail = tail_text(&server.stderr);
                server.stop();
                return Err(if tail.is_empty() { "Scene detection stopped while starting.".to_string() } else { truncate_log_text(&tail) });
            }
        };
        let line = line.trim();
        if line == "READY" {
            return Ok(server);
        }
        if let Ok(value) = serde_json::from_str::<Value>(line) {
            if value.get("type").and_then(Value::as_str) == Some("error") {
                let message = value.get("message").and_then(Value::as_str).unwrap_or("Scene detection could not start.").to_string();
                server.stop();
                return Err(message);
            }
        }
    }
}

/// Stops the warm detector (the queue is empty or paused), so its memory and
/// graphics memory are given back.
fn stop_detect_server() {
    let server = detect_server_slot().take();
    if let Some(server) = server {
        log_info("charsearch.detect.server.stop", "Stopping character search scene detection", Value::Null);
        server.stop();
    }
}

enum DetectError {
    /// The warm detector could not be started or had died: a one-off process can still try.
    NoServer(String),
    Failed(String),
}

/// Detection on the warm detector. It is taken out of its slot while in use
/// and put back only after a clean result; after an error it is stopped (a
/// graphics card fault leaves that process unusable) and the next episode
/// starts a fresh one.
fn detect_with_server(app: &AppHandle, episode_id: &str, path: &str) -> Result<Value, DetectError> {
    let mut existing = detect_server_slot().take();
    let still_running = existing.as_mut().map(DetectServer::alive).unwrap_or(false);
    let (mut server, warm) = match existing {
        Some(server) if still_running => (server, true),
        stale => {
            if let Some(dead) = stale {
                dead.stop();
            }
            let started = std::time::Instant::now();
            let server = start_detect_server().map_err(DetectError::NoServer)?;
            log_info(
                "charsearch.detect.server.ready",
                "Character search scene detection ready",
                json!({ "seconds": (started.elapsed().as_secs_f64() * 100.0).round() / 100.0 }),
            );
            (server, false)
        }
    };
    log_info("charsearch.detect.start", "Detecting scenes for character search", json!({ "input": path, "mode": "gpu", "warm": warm }));
    let request = scene_detection_request(path, "gpu");
    let sent = server
        .stdin
        .write_all(format!("{request}\n").as_bytes())
        .and_then(|_| server.stdin.flush());
    if let Err(error) = sent {
        server.stop();
        return Err(DetectError::NoServer(format!("Could not send to scene detection: {error}")));
    }
    match read_detection(app, episode_id, &mut server.stdout) {
        DetectOutput::Done(payload) => {
            *detect_server_slot() = Some(server);
            Ok(payload)
        }
        DetectOutput::Error(message) => {
            server.stop();
            Err(DetectError::Failed(message))
        }
        DetectOutput::Ended { started } => {
            let tail = tail_text(&server.stderr);
            server.stop();
            let message = if tail.is_empty() { "Scene detection stopped without a result.".to_string() } else { truncate_log_text(&tail) };
            Err(if started { DetectError::Failed(message) } else { DetectError::NoServer(message) })
        }
    }
}

/// Scene detection's process priority. On the graphics card it runs at normal
/// priority, like Scene Splitter's (the card does the heavy work; below normal
/// only slowed the processor part that feeds it). On the processor alone it
/// runs below normal: it takes every core for about a minute per episode, in
/// the background, and must not make the app or other programs stutter.
fn detection_below_normal(mode: &str) -> bool {
    mode != "gpu"
}

/// Detection as a one-off `clip_cli.py extract` process (processor mode, or
/// when the warm detector cannot start).
fn detect_one_shot(app: &AppHandle, episode_id: &str, path: &str, mode: &str) -> Result<Value, String> {
    let root = app_root()?;
    let args = scene_detection_cli_args(path, mode);
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let mut command = charsearch_command(&clip_cli_path(&root), &args, detection_below_normal(mode))?;
    command.stdout(Stdio::piped()).stderr(Stdio::piped()).stdin(Stdio::null());
    let mut child = command.spawn().map_err(|e| format!("Could not start scene detection: {e}"))?;
    store_child_pid(&CHARSEARCH_DETECT_PID, child.id());
    log_info("charsearch.detect.start", "Detecting scenes for character search", json!({ "input": path, "mode": mode, "warm": false }));
    let stdout = child.stdout.take().ok_or("Could not read scene detection output")?;
    let stderr = child.stderr.take().ok_or("Could not read scene detection errors")?;
    let tail = stderr_tail(stderr);
    let output = read_detection(app, episode_id, &mut BufReader::new(stdout).lines());
    if !matches!(output, DetectOutput::Done(_)) {
        // An error line can come before the process exits; do not wait on it.
        let _ = child.kill();
    }
    let status = child.wait().map_err(|e| e.to_string())?;
    clear_child_pid(&CHARSEARCH_DETECT_PID);
    let tail = tail.join().unwrap_or_default();
    match output {
        DetectOutput::Done(payload) => Ok(payload),
        DetectOutput::Error(message) => Err(message),
        DetectOutput::Ended { .. } => {
            let tail = tail.trim();
            Err(if tail.is_empty() {
                format!("Scene detection stopped without a result (exit code {}).", status.code().unwrap_or(-1))
            } else {
                truncate_log_text(tail)
            })
        }
    }
}

/// Scene detection in Character Search's own process (never Scene Splitter's
/// shared server), with Scene Splitter's settings. The result is saved where
/// Scene Splitter looks, so either page reuses it.
fn detect_scenes(app: &AppHandle, episode_id: &str, path: &str, mode: &str) -> Result<Value, String> {
    let started = std::time::Instant::now();
    let mut how = "one-off";
    let mut result = None;
    if mode == "gpu" {
        match detect_with_server(app, episode_id, path) {
            Ok(payload) => {
                how = "warm";
                result = Some(Ok(payload));
            }
            Err(DetectError::Failed(message)) => result = Some(Err(message)),
            Err(DetectError::NoServer(message)) => {
                if scan_cancelled() {
                    return Err(message);
                }
                log_warn(
                    "charsearch.detect.server.unavailable",
                    "Character search scene detection could not use its warm detector; running it once instead",
                    json!({ "error": &message }),
                );
            }
        }
    }
    let result = match result {
        Some(result) => result,
        None => detect_one_shot(app, episode_id, path, mode),
    };
    if let Ok(payload) = &result {
        if let Some(dir) = app_data_dir(app) {
            try_persist_scene_cache(&dir, payload);
        }
        log_info(
            "charsearch.detect.done",
            "Scene detection for character search finished",
            json!({
                "input": path,
                "mode": mode,
                "how": how,
                "scenes": payload.get("sceneCount"),
                "detectorSeconds": payload.get("totalSeconds"),
                "seconds": (started.elapsed().as_secs_f64() * 100.0).round() / 100.0,
            }),
        );
    }
    result
}

const DAMAGED_FILE_MESSAGE: &str =
    "This episode could not be read: the file looks incomplete or damaged. Check that it plays, or download it again.";

/// The video tools' wording for a file that is cut short or not a video.
fn looks_damaged(text: &str) -> bool {
    let lower = text.to_lowercase();
    ["i/o error", "invalid data found", "ebml header parsing failed", "file ended prematurely", "moov atom not found"]
        .iter()
        .any(|needle| lower.contains(needle))
}

/// The page shows one short line; the full text (often a video tool's whole
/// error output) stays in the app log.
fn short_message(text: &str) -> String {
    let line = text.lines().map(str::trim).filter(|l| !l.is_empty()).last().unwrap_or("").to_string();
    if line.chars().count() > 220 {
        format!("{}...", line.chars().take(217).collect::<String>())
    } else {
        line
    }
}

fn scenes_for_job(payload: &Value) -> (Value, f64) {
    let scenes: Vec<Value> = payload
        .get("scenes")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .map(|s| json!({ "index": s.get("index"), "start": s.get("start"), "end": s.get("end") }))
                .collect()
        })
        .unwrap_or_default();
    let fps = payload.get("fps").and_then(Value::as_f64).unwrap_or(24.0);
    (Value::Array(scenes), fps)
}

fn scene_total(payload: &Value) -> u64 {
    payload.get("scenes").and_then(Value::as_array).map(|scenes| scenes.len() as u64).unwrap_or(0)
}

// -- the scan queue -------------------------------------------------------------

/// The search the scan job scores live: the active On this PC search only
/// (a Gemini search is never scored on this PC).
fn active_search_payload(state: &State) -> Value {
    let Some(id) = state.active_search.as_ref() else { return Value::Null };
    match state.library.searches.iter().find(|s| &s.id == id) {
        Some(search) if !search.is_gemini() => json!({ "searchId": search.id, "characters": search.characters_payload() }),
        _ => Value::Null,
    }
}

fn is_gemini_search(state: &State, search_id: &str) -> bool {
    state.library.searches.iter().any(|s| s.id == search_id && s.is_gemini())
}

/// What the background queue does next.
enum Work {
    Scan(Episode),
    Faces(Episode),
}

/// The episode's scenes are not found yet and still can be (no error).
fn awaits_scenes(state: &State, episode: &Episode) -> bool {
    !episode.ready
        && !state.scenes.contains_key(&episode.id)
        && state.live.get(&episode.id).map(|l| l.stage != "error").unwrap_or(true)
}

/// The Search press at work covers this episode, and it is still ticked: the
/// one condition under which an episode may go to Google.
fn gemini_asks(state: &State, episode_id: &str) -> bool {
    let armed = state.gemini_armed.as_deref().and_then(|id| state.search(id));
    state.gemini_asked.contains(episode_id)
        && armed.is_some_and(|search| !search.excluded_episodes.iter().any(|id| id == episode_id))
}

/// The Gemini search at work waits for this episode's scenes.
fn gemini_waits_for(state: &State, episode: &Episode) -> bool {
    gemini_asks(state, &episode.id) && !state.gemini_covered.contains(&episode.id) && awaits_scenes(state, episode)
}

fn gemini_waiting(state: &State) -> bool {
    state.library.episodes.iter().any(|episode| gemini_waits_for(state, episode))
}

/// The Gemini search that is still at work: its job runs or is about to run
/// again, or an episode it covers was not handed over yet (its scenes are
/// being found, or were found a moment ago). An episode whose scenes cannot
/// be found counts as failed.
fn gemini_live(state: &State) -> Option<String> {
    let id = state.gemini_armed.as_ref()?;
    let just_found = |e: &Episode| {
        state.scenes.contains_key(&e.id) && gemini_asks(state, &e.id) && !state.gemini_covered.contains(&e.id)
    };
    let at_work = state.gemini.running.as_ref() == Some(id)
        || state.gemini_pending
        || gemini_waiting(state)
        || state.library.episodes.iter().any(just_found);
    at_work.then(|| id.clone())
}

/// Pauses or resumes the scan queue, remembered across restarts. True when
/// the saved list changed: the caller saves it.
fn set_paused(state: &mut State, paused: bool) -> bool {
    state.paused = paused;
    std::mem::replace(&mut state.library.paused, paused) != paused
}

/// Pressing Search is a clear "go": it resumes the whole queue, so the search
/// never waits behind an earlier Pause (or one kept from before a restart).
/// This only finds scenes and scans; what may go to Google is `gemini_asks`.
/// Nothing else but the Resume button lifts a pause. While the app installs
/// its parts the search is refused, so the pause stays. True when lifted: the
/// caller saves the list.
fn lift_pause(state: &mut State) -> bool {
    !state.setup_running && set_paused(state, false)
}

/// The user pressed Search for this Gemini search: it covers `episodes`, the
/// ones ticked at that moment, and nothing else. True when it lifted a pause:
/// the caller saves the list.
fn arm_gemini(state: &mut State, search_id: &str, episodes: HashSet<String>) -> bool {
    disarm(state);
    state.gemini_armed = Some(search_id.to_string());
    state.gemini_asked = episodes;
    state.gemini_pending = true;
    lift_pause(state)
}

/// No search may ask Google any more, until the user presses Search again.
fn disarm(state: &mut State) {
    state.gemini_armed = None;
    state.gemini_asked.clear();
    state.gemini_covered.clear();
    state.gemini_pending = false;
}

/// A Search press whose every episode is answered, failed or gone is over.
/// Called wherever that can become true.
fn settle_gemini(state: &mut State) {
    if gemini_live(state).is_none() {
        disarm(state);
    }
}

/// The queue does only what a Gemini search needs: on the Gemini route, and
/// as long as a running Gemini search waits for scenes while an On this PC
/// search is shown (local scans take far longer and would hold it up).
fn scenes_only(state: &State) -> bool {
    state.gemini_route || gemini_waiting(state)
}

/// On this PC: every episode not scanned yet. Gemini: only those whose scenes
/// are not found yet.
fn needs_scan(state: &State, episode: &Episode) -> bool {
    !episode.ready
        && !(state.scenes.contains_key(&episode.id) && scenes_only(state))
        && state.live.get(&episode.id).map(|l| l.stage != "error").unwrap_or(true)
}

fn needs_faces(state: &State, episode: &Episode) -> bool {
    !scenes_only(state) && episode.ready && !episode.faces_done && !state.faces_failed.contains_key(&episode.id)
}

/// An episode's saved scene list was seen: a Gemini search can use it, and a
/// later scan starts from it. The caller saves the list.
fn note_scenes(state: &mut State, episode_id: &str, mode: &str, count: u64) {
    let Some(episode) = state.library.episodes.iter_mut().find(|e| e.id == episode_id) else { return };
    if !episode.ready {
        episode.scene_mode = Some(mode.to_string());
    }
    state.scenes.insert(episode_id.to_string(), count);
}

/// An episode's saved scene list is gone (or its file changed): it goes back
/// to the queue. The caller saves the list.
fn forget_scenes(state: &mut State, episode_id: &str) {
    state.scenes.remove(episode_id);
    if let Some(saved) = state.library.episodes.iter_mut().find(|e| e.id == episode_id) {
        saved.ready = false;
        saved.faces_done = false;
        state.live.insert(episode_id.to_string(), Live::stage("waiting"));
    }
}

/// The scenes of the episode being worked on are known. True when the work
/// goes on with the local steps (character scan); false on the Gemini route,
/// which needs nothing more. `saved`: the list can be read back later.
fn scenes_known(state: &mut State, episode_id: &str, mode: &str, count: u64, saved: bool) -> bool {
    if saved {
        note_scenes(state, episode_id, mode, count);
    }
    state.local_steps = !scenes_only(state);
    state.local_steps
}

/// The page's route changed. True when the work in progress must be stopped:
/// a character scan or face check once Gemini is chosen (what it saved is
/// kept). Finding scenes goes on either way, since both routes need them.
fn switch_route(state: &mut State, gemini: bool) -> bool {
    if state.gemini_route == gemini {
        return false;
    }
    state.gemini_route = gemini;
    if gemini {
        // A failed character scan does not matter to Gemini. It is tried
        // again when the route goes back to On this PC.
        for episode in state.library.episodes.iter().filter(|e| !e.ready && state.scenes.contains_key(&e.id)) {
            if let Some(live) = state.live.get_mut(&episode.id).filter(|l| l.stage == "error") {
                *live = Live::stage("waiting");
            }
        }
    }
    gemini && state.scanning.is_some() && state.local_steps
}

/// Puts the queue on the page's route ("local" / "gemini"; anything else
/// changes nothing). The caller starts the queue.
fn apply_route(route: Option<&str>) {
    let gemini = match route {
        Some(GEMINI_ROUTE) => true,
        Some("local") => false,
        _ => return,
    };
    let (changed, stop) = with_state(|state| {
        ensure_loaded(state);
        let changed = state.gemini_route != gemini;
        (changed, switch_route(state, gemini))
    });
    if changed {
        log_info("charsearch.route", "Character search route changed", json!({ "gemini": gemini, "stoppedScan": stop }));
    }
    if stop {
        stop_current_scan();
    }
}

/// Gemini route: episodes whose scenes are already saved (found before, or by
/// Scene Splitter) are ready at once, also while the queue is paused.
fn find_saved_scenes(app: &AppHandle) {
    let (episodes, clip_mode) = with_state(|state| {
        let wanted = scenes_only(state) && !state.setup_running;
        let episodes: Vec<Episode> = state
            .library
            .episodes
            .iter()
            .filter(|e| wanted && needs_scan(state, e) && state.scanning.as_ref() != Some(&e.id))
            .cloned()
            .collect();
        (episodes, state.clip_mode.clone())
    });
    let Some(app_data) = app_data_dir(app) else { return };
    let found: Vec<(String, String, u64)> = episodes
        .iter()
        .filter_map(|episode| {
            let (mode, payload) = episode_scene_list_in(&app_data, episode, &clip_mode)?;
            Some((episode.id.clone(), mode, scene_total(&payload)))
        })
        .collect();
    if found.is_empty() {
        return;
    }
    with_state(|state| {
        for (id, mode, count) in &found {
            note_scenes(state, id, mode, *count);
        }
        save_library(&state.library);
    });
    emit_state(app);
    for (id, _, _) in &found {
        gemini_scenes_found(app, id);
    }
}

/// Episodes a running Gemini search waits for come first, then every other
/// episode still to scan (new episodes become searchable sooner), then the
/// face check of each scanned episode that lacks it: right after a new scan,
/// or the one-time catch-up of older scans.
fn next_work(state: &State) -> Option<Work> {
    if state.paused || state.setup_running {
        return None;
    }
    let episodes = &state.library.episodes;
    let awaited = episodes.iter().find(|e| gemini_waits_for(state, e));
    if let Some(episode) = awaited.or_else(|| episodes.iter().find(|e| needs_scan(state, e))) {
        return Some(Work::Scan(episode.clone()));
    }
    episodes.iter().find(|e| needs_faces(state, e)).cloned().map(Work::Faces)
}

fn kick_worker(app: &AppHandle) {
    if WORKER_RUNNING.swap(true, Ordering::SeqCst) {
        return;
    }
    let app = app.clone();
    thread::spawn(move || {
        find_saved_scenes(&app);
        loop {
            match with_state(|state| next_work(state)) {
                Some(Work::Scan(episode)) => scan_episode(&app, episode),
                Some(Work::Faces(episode)) => {
                    // Scene detection is finished for every episode: give the
                    // warm detector's memory back before the face check runs.
                    stop_detect_server();
                    check_faces(&app, episode);
                }
                None => break,
            }
        }
        // Nothing left to detect: give the warm detector's memory back.
        stop_detect_server();
        WORKER_RUNNING.store(false, Ordering::SeqCst);
        if with_state(|state| next_work(state).is_some()) {
            kick_worker(&app);
        }
    });
}

fn set_live(app: &AppHandle, episode_id: &str, live: Live) {
    with_state(|state| {
        state.live.insert(episode_id.to_string(), live);
    });
    emit_state(app);
}

fn scan_cancelled() -> bool {
    with_state(|state| state.scan_cancel)
}

/// Marks an episode's scan or face check as running in the saved list, so a
/// list read back with the mark still on shows "Interrupted, will resume".
/// Returns true when the mark was already on: this run resumes cut-off work.
/// The caller saves the list.
fn mark_running(library: &mut Library, episode_id: &str, work: &str) -> bool {
    let Some(episode) = library.episodes.iter_mut().find(|e| e.id == episode_id) else { return false };
    episode.running.replace(work.to_string()).is_some()
}

/// The start of a scan or face check: the episode's status from now on keeps
/// when it began (elapsed time) and whether it picks up interrupted work.
fn begin_work(episode_id: &str, work: &str) -> Live {
    let resumed = with_state(|state| {
        state.scanning = Some(episode_id.to_string());
        state.scan_cancel = false;
        state.local_steps = work == "faces";
        let interrupted = state.live.get(episode_id).map(|l| l.interrupted).unwrap_or(false);
        let resumed = mark_running(&mut state.library, episode_id, work);
        save_library(&state.library);
        resumed || interrupted
    });
    let stage = if work == "faces" { "faces" } else { "detecting" };
    Live { started_at: Some(now_millis()), resumed, ..Live::stage(stage) }
}

fn finish_scan(app: &AppHandle, episode_id: &str, live: Live) {
    with_state(|state| {
        state.scanning = None;
        state.scan_stdin = None;
        state.scan_cancel = false;
        let was_running = state
            .library
            .episodes
            .iter_mut()
            .find(|e| e.id == episode_id)
            .map(|saved| saved.running.take().is_some())
            .unwrap_or(false);
        if was_running {
            save_library(&state.library);
        }
        if state.library.episodes.iter().any(|e| e.id == episode_id) {
            state.live.insert(episode_id.to_string(), live);
        } else {
            state.live.remove(episode_id);
        }
        // The last episode a Gemini search waited for may have failed.
        settle_gemini(state);
    });
    emit_state(app);
}

fn scan_episode(app: &AppHandle, episode: Episode) {
    let base = begin_work(&episode.id, "scan");
    let clip_mode = with_state(|state| state.clip_mode.clone());
    set_live(app, &episode.id, Live { percent: Some(0.0), step: Some("scenes".to_string()), ..base.clone() });
    if !Path::new(&episode.path).is_file() {
        let live = Live { error: Some("The episode file is missing. Was it moved or renamed?".to_string()), ..Live::stage("error") };
        return finish_scan(app, &episode.id, live);
    }
    // Remember where its scan is saved (offered for deletion when removed).
    if episode.fingerprint.is_none() {
        if let Some(fingerprint) = content_fingerprint(Path::new(&episode.path)) {
            with_state(|state| {
                if let Some(saved) = state.library.episodes.iter_mut().find(|e| e.id == episode.id) {
                    saved.fingerprint = Some(fingerprint);
                }
                save_library(&state.library);
            });
        }
    }
    let saved = app_data_dir(app).and_then(|dir| episode_scene_list_in(&dir, &episode, &clip_mode));
    let reused = saved.is_some();
    let (mode, payload) = match saved {
        Some(found) => found,
        None => match detect_scenes(app, &episode.id, &tool_path(&episode.path), &clip_mode) {
            Ok(payload) => (clip_mode, payload),
            Err(error) => {
                if scan_cancelled() {
                    return finish_scan(app, &episode.id, Live::stage("waiting"));
                }
                log_error("charsearch.detect.error", "Scene detection failed", json!({ "input": &episode.path, "error": &error }));
                let message = if looks_damaged(&error) {
                    DAMAGED_FILE_MESSAGE.to_string()
                } else {
                    format!("Scene detection failed: {}", short_message(&error))
                };
                return finish_scan(app, &episode.id, Live { error: Some(message), ..Live::stage("error") });
            }
        },
    };
    if scan_cancelled() {
        return finish_scan(app, &episode.id, Live::stage("waiting"));
    }
    // The scenes are known now: a Gemini search needs nothing more.
    let scene_count = scene_total(&payload);
    let list_saved = reused || saved_scene_list(app, &episode.path, &mode).is_some();
    let local_steps = with_state(|state| {
        let local_steps = scenes_known(state, &episode.id, &mode, scene_count, list_saved);
        save_library(&state.library);
        local_steps
    });
    if !local_steps {
        // A Gemini search reads the saved list, so a list that could not be
        // saved is an error here (and is not looked for again and again).
        let live = if list_saved {
            Live::stage("waiting")
        } else if scene_count == 0 {
            Live { error: Some("No scenes were found in this episode.".to_string()), ..Live::stage("error") }
        } else {
            let message = "The scenes of this episode could not be saved. Check the free space on the drive, then try again.";
            Live { error: Some(message.to_string()), ..Live::stage("error") }
        };
        finish_scan(app, &episode.id, live);
        if list_saved {
            gemini_scenes_found(app, &episode.id);
        }
        return;
    }
    gemini_scenes_found(app, &episode.id);
    let (scenes, fps) = scenes_for_job(&payload);
    let search = with_state(|state| active_search_payload(state));
    let request = json!({
        "episodeId": episode.id,
        "episode": tool_path(&episode.path),
        "scenes": scenes,
        "fps": fps,
        "device": job_device(),
        "search": search,
    });
    let result = (|| -> Result<(Value, Option<Value>), String> {
        let request_path = write_request(&format!("scan-{}", episode.id), &request)?;
        let root = app_root()?;
        let request_arg = request_path.to_string_lossy().to_string();
        let mut command = charsearch_command(&charsearch_cli(&root), &["scan", "--request", &request_arg], true)?;
        command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = command.spawn().map_err(|e| format!("Could not start the character scan: {e}"))?;
        store_child_pid(&CHARSEARCH_SCAN_PID, child.id());
        let stdin = child.stdin.take();
        let cancel_now = with_state(|state| {
            state.scan_stdin = stdin;
            state.scan_cancel
        });
        if cancel_now {
            write_to_scan("cancel");
        }
        log_info("charsearch.scan.start", "Character scan started", json!({ "input": &episode.path, "scenes": scene_count, "device": job_device() }));
        let stdout = child.stdout.take().ok_or("Could not read the scan output")?;
        let stderr = child.stderr.take().ok_or("Could not read the scan errors")?;
        let tail = stderr_tail(stderr);
        let mut final_line: Option<Value> = None;
        for line in BufReader::new(stdout).lines() {
            let Ok(line) = line else { break };
            let Ok(value) = serde_json::from_str::<Value>(line.trim()) else { continue };
            match value.get("type").and_then(Value::as_str) {
                Some("progress") => {
                    let stage = value.get("stage").and_then(Value::as_str).unwrap_or("scan");
                    let device = value
                        .pointer("/devices/matcher")
                        .and_then(Value::as_str)
                        .or_else(|| value.pointer("/devices/detector").and_then(Value::as_str))
                        .map(str::to_string);
                    let step = if stage == "models" {
                        Some("models".to_string())
                    } else {
                        value.get("step").and_then(Value::as_str).map(str::to_string)
                    };
                    let live = Live {
                        stage: if stage == "models" { "preparing" } else { "scanning" }.to_string(),
                        percent: value.get("percent").and_then(Value::as_f64),
                        message: value.get("message").and_then(Value::as_str).map(str::to_string),
                        device,
                        step,
                        ..base.clone()
                    };
                    set_live(app, &episode.id, live);
                }
                Some("clip") | Some("search-error") | Some("reference-note") | Some("live-search") => {
                    emit_line(app, "scan", value)
                }
                Some("log") => log_info("charsearch.scan.log", "Character scan", value),
                Some("done") | Some("cancelled") | Some("error") => final_line = Some(value),
                _ => {}
            }
        }
        let _ = child.wait();
        clear_child_pid(&CHARSEARCH_SCAN_PID);
        let tail = tail.join().unwrap_or_default();
        let tail = if tail.trim().is_empty() { None } else { Some(Value::String(truncate_log_text(tail.trim()))) };
        Ok((final_line.unwrap_or(Value::Null), tail))
    })();
    let (final_line, tail) = match result {
        Ok(pair) => pair,
        Err(error) => return finish_scan(app, &episode.id, Live { error: Some(error), ..Live::stage("error") }),
    };
    match final_line.get("type").and_then(Value::as_str) {
        Some("done") => {
            let device = final_line.pointer("/devices/matcher").and_then(Value::as_str).map(str::to_string);
            let seconds = final_line.get("elapsedSeconds").and_then(Value::as_f64);
            log_info("charsearch.scan.done", "Character scan finished", final_line.clone());
            let rerun = with_state(|state| {
                if let Some(saved) = state.library.episodes.iter_mut().find(|e| e.id == episode.id) {
                    saved.ready = true;
                    saved.scene_mode = Some(mode.clone());
                    saved.scene_count = Some(scene_count);
                    saved.scan_seconds = seconds;
                    saved.scan_device = device.clone();
                }
                save_library(&state.library);
                // A search that became active too late for this scan to score
                // live is replayed over the ready episodes (saved scores, fast).
                // A Gemini search does not use the scan (see gemini_scenes_found).
                let live_id = final_line.get("liveSearchId").and_then(Value::as_str).map(str::to_string);
                state
                    .active_search
                    .clone()
                    .filter(|active| Some(active) != live_id.as_ref() && !is_gemini_search(state, active))
            });
            finish_scan(app, &episode.id, Live { device, ..Live::stage("ready") });
            if let Some(search_id) = rerun {
                start_search_job(app, &search_id);
            }
        }
        Some("cancelled") => finish_scan(app, &episode.id, Live::stage("waiting")),
        _ => {
            if scan_cancelled() {
                return finish_scan(app, &episode.id, Live::stage("waiting"));
            }
            let message = final_line
                .get("message")
                .and_then(Value::as_str)
                .map(str::to_string)
                .or_else(|| tail.as_ref().and_then(Value::as_str).map(str::to_string))
                .unwrap_or_else(|| "The scan stopped without a result.".to_string());
            log_error(
                "charsearch.scan.error",
                "Character scan failed",
                json!({ "input": &episode.path, "error": &message, "detail": final_line.get("detail") }),
            );
            finish_scan(app, &episode.id, Live { error: Some(short_message(&message)), ..Live::stage("error") });
        }
    }
}

/// A face check that failed: the episode stays searchable (it is only "Only
/// these characters" that cannot ignore its backs of heads yet) and shows
/// the reason with a Retry button.
fn fail_faces(app: &AppHandle, episode_id: &str, message: String) {
    with_state(|state| {
        state.faces_failed.insert(episode_id.to_string(), message.clone());
    });
    finish_scan(app, episode_id, Live::stage("ready"));
}

/// The shown search's scenes of an episode are replayed (saved scores, fast)
/// once its face check ends, so they carry the new face flags. Gemini
/// searches do not use faces, so a finished check never touches one.
fn search_to_replay_after_faces(state: &State, episode_id: &str) -> Option<String> {
    let active = state.search(state.active_search.as_deref()?)?;
    let covered = !active.is_gemini() && !active.excluded_episodes.iter().any(|id| id == episode_id);
    covered.then(|| active.id.clone())
}

/// The "no face visible" check of one scanned episode (`charsearch_cli.py
/// faces`): the face model runs over the stills the scan saved. It runs in the
/// scan's slot, so Pause, removing the episode, closing the app and updates
/// stop it like a scan; what was saved is kept and the next run resumes.
fn check_faces(app: &AppHandle, episode: Episode) {
    let base = begin_work(&episode.id, "faces");
    set_live(app, &episode.id, Live { percent: Some(0.0), step: Some("faces".to_string()), ..base.clone() });
    if !Path::new(&episode.path).is_file() {
        return fail_faces(app, &episode.id, "The episode file is missing. Was it moved or renamed?".to_string());
    }
    let mode = episode.scene_mode.clone().unwrap_or_else(|| "cpu".to_string());
    let Some(payload) = saved_scene_list(app, &episode.path, &mode) else {
        // The saved scene list is gone (or the file changed): scan again.
        with_state(|state| {
            forget_scenes(state, &episode.id);
            save_library(&state.library);
        });
        return finish_scan(app, &episode.id, Live::stage("waiting"));
    };
    let (scenes, fps) = scenes_for_job(&payload);
    let request = json!({
        "episodeId": episode.id,
        "episode": tool_path(&episode.path),
        "scenes": scenes,
        "fps": fps,
        "device": job_device(),
    });
    let result = (|| -> Result<(Value, Option<Value>), String> {
        let request_path = write_request(&format!("faces-{}", episode.id), &request)?;
        let root = app_root()?;
        let request_arg = request_path.to_string_lossy().to_string();
        let mut command = charsearch_command(&charsearch_cli(&root), &["faces", "--request", &request_arg], true)?;
        command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = command.spawn().map_err(|e| format!("Could not start the face check: {e}"))?;
        store_child_pid(&CHARSEARCH_SCAN_PID, child.id());
        let stdin = child.stdin.take();
        let cancel_now = with_state(|state| {
            state.scan_stdin = stdin;
            state.scan_cancel
        });
        if cancel_now {
            write_to_scan("cancel");
        }
        log_info("charsearch.faces.start", "Face check started", json!({ "input": &episode.path, "device": job_device() }));
        let stdout = child.stdout.take().ok_or("Could not read the face check output")?;
        let stderr = child.stderr.take().ok_or("Could not read the face check errors")?;
        let tail = stderr_tail(stderr);
        let mut final_line: Option<Value> = None;
        for line in BufReader::new(stdout).lines() {
            let Ok(line) = line else { break };
            let Ok(value) = serde_json::from_str::<Value>(line.trim()) else { continue };
            match value.get("type").and_then(Value::as_str) {
                Some("progress") => {
                    let live = Live {
                        percent: value.get("percent").and_then(Value::as_f64),
                        // Set only while the face model downloads (first use).
                        message: value.get("message").and_then(Value::as_str).map(str::to_string),
                        device: value.pointer("/devices/faces").and_then(Value::as_str).map(str::to_string),
                        step: Some("faces".to_string()),
                        ..base.clone()
                    };
                    set_live(app, &episode.id, live);
                }
                Some("log") => log_info("charsearch.faces.log", "Face check", value),
                Some("done") | Some("cancelled") | Some("error") => final_line = Some(value),
                _ => {}
            }
        }
        let _ = child.wait();
        clear_child_pid(&CHARSEARCH_SCAN_PID);
        let tail = tail.join().unwrap_or_default();
        let tail = if tail.trim().is_empty() { None } else { Some(Value::String(truncate_log_text(tail.trim()))) };
        Ok((final_line.unwrap_or(Value::Null), tail))
    })();
    let (final_line, tail) = match result {
        Ok(pair) => pair,
        Err(error) => return fail_faces(app, &episode.id, error),
    };
    match final_line.get("type").and_then(Value::as_str) {
        Some("done") => {
            log_info("charsearch.faces.done", "Face check finished", final_line.clone());
            let rerun = with_state(|state| {
                if let Some(saved) = state.library.episodes.iter_mut().find(|e| e.id == episode.id) {
                    saved.faces_done = true;
                    if final_line.get("alreadyDone").and_then(Value::as_bool) != Some(true) {
                        saved.faces_seconds = final_line.get("elapsedSeconds").and_then(Value::as_f64);
                        saved.faces_device = final_line.pointer("/devices/faces").and_then(Value::as_str).map(str::to_string);
                    }
                }
                save_library(&state.library);
                search_to_replay_after_faces(state, &episode.id)
            });
            finish_scan(app, &episode.id, Live::stage("ready"));
            if let Some(search_id) = rerun {
                start_search_job(app, &search_id);
            }
        }
        Some("cancelled") => finish_scan(app, &episode.id, Live::stage("ready")),
        _ => {
            if scan_cancelled() {
                return finish_scan(app, &episode.id, Live::stage("ready"));
            }
            let message = final_line
                .get("message")
                .and_then(Value::as_str)
                .map(str::to_string)
                .or_else(|| tail.as_ref().and_then(Value::as_str).map(str::to_string))
                .unwrap_or_else(|| "The face check stopped without a result.".to_string());
            log_error("charsearch.faces.error", "Face check failed", json!({ "input": &episode.path, "error": &message }));
            fail_faces(app, &episode.id, format!("Face check failed: {}", short_message(&message)));
        }
    }
}

fn write_to_scan(text: &str) {
    with_state(|state| {
        if let Some(stdin) = state.scan_stdin.as_mut() {
            let _ = stdin.write_all(format!("{text}\n").as_bytes());
            let _ = stdin.flush();
        }
    });
}

/// Stop whatever the scan queue is doing for the current episode: the scan
/// job stops within about a second ("cancel" on stdin, then a forced kill),
/// scene detection is killed at once. What was saved so far is kept.
fn stop_current_scan() {
    let scanning = with_state(|state| {
        if state.scanning.is_some() {
            state.scan_cancel = true;
        }
        state.scanning.is_some()
    });
    if !scanning {
        return;
    }
    kill_child_pid(&CHARSEARCH_DETECT_PID);
    write_to_scan("cancel");
    // A model call already running cannot be interrupted, so the job gets a
    // short grace and is then killed. Safe: every saved file is written to a
    // temporary name and renamed, and a cut-off score line is skipped on read.
    thread::spawn(|| {
        thread::sleep(Duration::from_millis(700));
        let still = with_state(|state| state.scan_cancel && state.scanning.is_some());
        if still {
            kill_child_pid(&CHARSEARCH_SCAN_PID);
        }
    });
}

// -- searches ---------------------------------------------------------------------

/// Stop the job in a search slot: "cancel" on its stdin (it stops within about
/// 0.3 s), then a forced kill of that same process 1.5 s later in case it hung.
/// The stopped run goes silent at once (the generation moves on), so its
/// late "cancelled" or "stopped without a result" lines never reach the
/// page. Returns the id of the search that was running, if any.
fn stop_search_job(slot: Slot) -> Option<String> {
    let (running, stopped) = with_state(|state| {
        let job = state.job(slot);
        let running = job.stdin.is_some();
        if let Some(stdin) = job.stdin.as_mut() {
            let _ = stdin.write_all(b"cancel\n");
            let _ = stdin.flush();
        }
        let stopped = job.running.clone();
        job.end(job.generation);
        job.generation += 1;
        (running, stopped)
    });
    let pid = slot.pid().get().and_then(|m| m.lock().ok().and_then(|g| *g));
    if let (true, Some(pid)) = (running, pid) {
        thread::spawn(move || {
            thread::sleep(Duration::from_millis(1500));
            let _ = cmd("taskkill").args(["/F", "/T", "/PID", &pid.to_string()]).output();
        });
    }
    stopped
}

/// Ends the Gemini search the user pressed Search for: its job stops and it
/// asks for nothing more, also when it was only waiting for scenes. Returns
/// its id when it was still at work, for the caller to say how it ended.
fn stop_gemini_search() -> Option<String> {
    let live = with_state(|state| {
        let live = gemini_live(state);
        disarm(state);
        live
    });
    stop_search_job(Slot::Gemini).or(live)
}

/// The Gemini key was removed in Settings: a Gemini search at work stops (its
/// job was handed the key when it started). What was answered stays saved.
pub(crate) fn stop_gemini_search_without_key(app: &AppHandle) {
    let Some(search_id) = stop_gemini_search() else { return };
    log_info("charsearch.gemini.key.stopped", "Gemini search stopped, its key was removed", json!({ "searchId": &search_id }));
    emit_line(app, "search", json!({ "type": "error", "searchId": search_id, "message": KEY_REMOVED_MESSAGE }));
    // The queue may go back to local scans now.
    kick_worker(app);
    emit_state(app);
}

/// Stops both search slots. Returns every search that was at work.
fn stop_every_search() -> Vec<String> {
    let mut stopped: Vec<String> = stop_gemini_search().into_iter().collect();
    stopped.extend(stop_search_job(Slot::View).filter(|id| !stopped.contains(id)));
    stopped
}

fn emit_cancelled(app: &AppHandle, search_id: &str) {
    emit_line(app, "search", json!({ "type": "cancelled", "searchId": search_id }));
}

/// What a search job's output means for the shell.
enum SearchEvent {
    /// A line for the app log only.
    Log(Value),
    /// A line for the page.
    Line(Value),
    /// Its pictures were refused before anything was compared.
    Refused,
    /// The run failed, with this short reason (kept on the saved search).
    Failed(String),
}

/// Reads a search job's output lines and turns them into events, for as long
/// as the run is current. Once it is not (a newer run replaced it, or it was
/// cancelled), the rest is read and dropped: the old job shares the search's
/// id, so its end ("cancelled", or nothing at all when it was killed) would
/// otherwise end the new run on the page. Returns true when the job printed
/// its own end (done, cancelled or an error).
fn relay_search_lines(
    lines: impl Iterator<Item = String>,
    is_current: &dyn Fn() -> bool,
    send: &mut dyn FnMut(SearchEvent),
) -> bool {
    let mut finished = false;
    let mut scored_any = false;
    for line in lines {
        let Ok(value) = serde_json::from_str::<Value>(line.trim()) else { continue };
        let kind = value.get("type").and_then(Value::as_str).unwrap_or("").to_string();
        if matches!(kind.as_str(), "done" | "cancelled" | "error" | "search-error") {
            finished = true;
        }
        if !is_current() {
            continue;
        }
        if kind == "log" {
            send(SearchEvent::Log(value));
            continue;
        }
        scored_any = scored_any || kind == "clip";
        // A picture with no character is refused before anything is
        // compared. The search stays in the saved list with the reason, so
        // its cards can be fixed and run again.
        if kind == "search-error"
            && !scored_any
            && value.get("code").and_then(Value::as_str) == Some("no-character-in-reference")
        {
            send(SearchEvent::Refused);
        }
        if kind == "search-error" || kind == "error" {
            let message = value.get("message").and_then(Value::as_str).unwrap_or("The search failed.");
            send(SearchEvent::Failed(short_message(message)));
        }
        send(SearchEvent::Line(value));
    }
    finished
}

/// What the app log keeps of a search job's line, if anything: every stage a
/// Gemini piece goes through, every part or episode that failed with its
/// reason, and how the run ended. The page's own lines (scenes, progress) are
/// too many, and lines a job repeats for the page were logged the first time.
fn logged_search_line(line: &Value, episode: Option<&str>) -> Option<(&'static str, String, bool)> {
    if line.get("resent").and_then(Value::as_bool) == Some(true) {
        return None;
    }
    let of_episode = episode.map(|name| format!(", {name}")).unwrap_or_default();
    let part = || match line.get("piece").and_then(Value::as_u64) {
        Some(piece) => format!("{of_episode}, part {piece}"),
        None => of_episode.clone(),
    };
    match line.get("type").and_then(Value::as_str)? {
        "stage" => {
            let stage = line.get("stage").and_then(Value::as_str).unwrap_or("");
            let failed = matches!(stage, "failed" | "retry" | "stopped");
            Some(("charsearch.gemini.stage", format!("Gemini search: {stage}{}", part()), failed))
        }
        "piece-error" => Some(("charsearch.gemini.piece.error", format!("A part of an episode could not be checked{}", part()), true)),
        "episode-error" => Some(("charsearch.search.episode.error", format!("An episode was left out of the search{}", part()), true)),
        "error" | "search-error" => Some(("charsearch.search.error", "Character search failed".to_string(), true)),
        "done" => Some(("charsearch.search.done", "Character search finished".to_string(), false)),
        _ => None,
    }
}

fn log_search_line(line: &Value) {
    let name = line.get("episodeId").and_then(Value::as_str).and_then(|id| {
        with_state(|state| state.library.episodes.iter().find(|e| e.id == id).map(|e| file_name(&e.path)))
    });
    match logged_search_line(line, name.as_deref()) {
        Some((code, message, true)) => log_warn(code, &message, line.clone()),
        Some((code, message, false)) => log_info(code, &message, line.clone()),
        None => {}
    }
}

/// Records how a search's run ended: the reason it failed, or None once it
/// finished. A failed search is never removed from the list (it used to be,
/// when a picture was refused, so the user lost the cards they had built).
/// True when anything changed.
fn set_search_error(library: &mut Library, search_id: &str, error: Option<String>) -> bool {
    match library.searches.iter_mut().find(|s| s.id == search_id) {
        Some(search) if search.error != error => {
            search.error = error;
            true
        }
        _ => false,
    }
}

fn record_search_outcome(search_id: &str, error: Option<String>) {
    with_state(|state| {
        if set_search_error(&mut state.library, search_id, error) {
            save_library(&state.library);
        }
    });
}

/// A search whose pictures were refused stays in the list with its reason,
/// but the running scan stops scoring it (it would only be refused again).
fn stop_scoring_refused_search(search_id: &str) {
    let scanning = with_state(|state| {
        if state.active_search.as_deref() == Some(search_id) {
            state.active_search = None;
        }
        state.scanning.is_some()
    });
    if scanning {
        write_to_scan(&json!({ "type": "set-search", "searchId": Value::Null }).to_string());
    }
}

/// Show one saved search and run it over every ready episode it covers; the
/// scan job then scores it live. A Gemini search only shows its saved answers
/// here: asking Google goes through `start_gemini_job` with `full`.
fn start_search_job(app: &AppHandle, search_id: &str) {
    if with_state(|state| is_gemini_search(state, search_id)) {
        return start_gemini_job(app, search_id, false, true);
    }
    stop_search_job(Slot::View);
    if with_state(|state| state.setup_running) {
        emit_line(app, "search", json!({ "type": "error", "searchId": search_id, "message": SETUP_MESSAGE }));
        emit_state(app);
        return;
    }
    let prepared = with_state(|state| {
        let search = state.search(search_id).cloned()?;
        state.active_search = Some(search.id.clone());
        let generation = state.view.begin(search_id);
        // A new run: an earlier failure no longer applies.
        if set_search_error(&mut state.library, search_id, None) {
            save_library(&state.library);
        }
        let episodes: Vec<Episode> = state
            .library
            .episodes
            .iter()
            .filter(|e| e.ready && !search.excluded_episodes.contains(&e.id))
            .cloned()
            .collect();
        Some((search, episodes, generation, state.scanning.is_some()))
    });
    let Some((search, episodes, generation, scanning)) = prepared else { return };
    if scanning {
        let command = json!({ "type": "set-search", "searchId": search.id, "characters": search.characters_payload() });
        write_to_scan(&command.to_string());
    }
    let mut items = Vec::new();
    let mut lost = false;
    for episode in &episodes {
        let mode = episode.scene_mode.clone().unwrap_or_else(|| "cpu".to_string());
        match saved_scene_list(app, &episode.path, &mode) {
            Some(payload) => {
                let (scenes, fps) = scenes_for_job(&payload);
                items.push(json!({ "episodeId": episode.id, "episode": tool_path(&episode.path), "scenes": scenes, "fps": fps }));
            }
            None => {
                // The saved scene list is gone (or the file changed): scan again.
                lost = true;
                with_state(|state| {
                    forget_scenes(state, &episode.id);
                    save_library(&state.library);
                });
            }
        }
    }
    if lost {
        kick_worker(app);
    }
    if items.is_empty() {
        with_state(|state| state.view.end(generation));
        emit_line(app, "search", json!({ "type": "done", "searchId": search.id, "scored": 0, "noReadyEpisodes": true }));
        emit_state(app);
        return;
    }
    let request = json!({
        "searchId": search.id,
        "episodes": items,
        "reference": { "characters": search.characters_payload() },
        "device": job_device(),
    });
    emit_state(app);
    let app = app.clone();
    thread::spawn(move || run_search_process(&app, &search.id, Slot::View, generation, "search", &request, None));
}

/// Runs one search job (`charsearch_cli.py <subcommand>`, "search" or
/// "gemini") to its end in its search slot, relaying its lines to the page
/// while the run is current. `gemini_key` goes into that one job's
/// environment (a Gemini run that may ask Google).
fn run_search_process(
    app: &AppHandle,
    search_id: &str,
    slot: Slot,
    generation: u64,
    subcommand: &str,
    request: &Value,
    gemini_key: Option<String>,
) {
    // False once this run was replaced by a newer one or cancelled: from
    // then on nothing it prints reaches the page (it shares the search's
    // id, so its "stopped" lines would end the new run on the page).
    let is_current = move || with_state(|state| state.job(slot).generation == generation);
    let outcome = (|| -> Result<(), String> {
        if !is_current() {
            return Ok(());
        }
        // Both slots can hold the same search (a run, and a replay of what it saved).
        let name = if slot == Slot::Gemini { "gemini" } else { "search" };
        let request_path = write_request(&format!("{name}-{search_id}"), request)?;
        let root = app_root()?;
        let request_arg = request_path.to_string_lossy().to_string();
        let mut command = charsearch_command(&charsearch_cli(&root), &[subcommand, "--request", &request_arg], false)?;
        if let Some(key) = gemini_key {
            command.env(gemini_key::KEY_ENV, key);
        }
        command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = command.spawn().map_err(|e| format!("Could not start the search: {e}"))?;
        store_child_pid(slot.pid(), child.id());
        let stdin = child.stdin.take().map(|stdin| Box::new(stdin) as Box<dyn Write + Send>);
        let current = with_state(|state| {
            let job = state.job(slot);
            let current = job.generation == generation;
            if current {
                job.attach(stdin);
            }
            current
        });
        if !current {
            let _ = child.kill();
        }
        log_info(
            "charsearch.search.start",
            "Character search started",
            json!({ "searchId": search_id, "job": subcommand, "episodes": request["episodes"].as_array().map(|a| a.len()) }),
        );
        let stdout = child.stdout.take().ok_or("Could not read the search output")?;
        let stderr = child.stderr.take().ok_or("Could not read the search errors")?;
        let tail = stderr_tail(stderr);
        let lines = BufReader::new(stdout).lines().map_while(Result::ok);
        let finished = relay_search_lines(lines, &is_current, &mut |event| match event {
            SearchEvent::Refused => stop_scoring_refused_search(search_id),
            SearchEvent::Failed(message) => {
                record_search_outcome(search_id, Some(message));
                disarm_gemini(slot, search_id);
            }
            SearchEvent::Log(value) => log_info("charsearch.search.log", "Character search", value),
            SearchEvent::Line(value) => {
                log_search_line(&value);
                emit_line(app, "search", value);
            }
        });
        let status = child.wait().map_err(|e| e.to_string())?;
        let pid_matches = slot.pid().get().and_then(|m| m.lock().ok().and_then(|g| *g)) == Some(child.id());
        if pid_matches {
            clear_child_pid(slot.pid());
        }
        let tail = tail.join().unwrap_or_default();
        // A run that was replaced or cancelled was stopped on purpose (and
        // killed if it hung): its end is not this search's result.
        if !finished && is_current() {
            let message = if tail.trim().is_empty() {
                format!("The search stopped without a result (exit code {}).", status.code().unwrap_or(-1))
            } else {
                truncate_log_text(tail.trim())
            };
            record_search_outcome(search_id, Some(short_message(&message)));
            disarm_gemini(slot, search_id);
            let line = json!({ "type": "error", "searchId": search_id, "message": message });
            log_search_line(&line);
            emit_line(app, "search", line);
        }
        Ok(())
    })();
    if let Err(error) = outcome {
        if is_current() {
            record_search_outcome(search_id, Some(short_message(&error)));
            disarm_gemini(slot, search_id);
            let line = json!({ "type": "error", "searchId": search_id, "message": error });
            log_search_line(&line);
            emit_line(app, "search", line);
        }
    }
    with_state(|state| state.job(slot).end(generation));
    emit_state(app);
}

// -- the Gemini route ---------------------------------------------------------------

/// The Gemini search stops asking Google by itself: its run failed. A replay
/// of saved answers that failed (the other slot) changes nothing here.
fn disarm_gemini(slot: Slot, search_id: &str) {
    with_state(|state| {
        if slot == Slot::Gemini && state.gemini_armed.as_deref() == Some(search_id) {
            disarm(state);
        }
    });
}

/// The ticked episodes of a Gemini search, sorted by what can be done now.
#[derive(Default)]
struct GeminiEpisodes {
    /// Job items: every episode with a saved scene list, scanned on this PC or not.
    items: Vec<Value>,
    /// Their file is there but their scene list, once known, is gone.
    gone: Vec<String>,
    /// They cannot be searched, with the reason: their file is missing. (An
    /// episode not in any list still waits for its scenes.)
    left_out: Vec<Value>,
}

fn gemini_items(app_data: &Path, episodes: &[Episode], clip_mode: &str, known: &HashMap<String, u64>) -> GeminiEpisodes {
    let mut sorted = GeminiEpisodes::default();
    for episode in episodes {
        if let Some((_, payload)) = episode_scene_list_in(app_data, episode, clip_mode) {
            let (scenes, fps) = scenes_for_job(&payload);
            sorted.items.push(json!({ "episodeId": episode.id, "episode": tool_path(&episode.path), "scenes": scenes, "fps": fps }));
        } else if episode.ready || known.contains_key(&episode.id) {
            if Path::new(&episode.path).is_file() {
                sorted.gone.push(episode.id.clone());
            } else {
                let message = "The episode file is missing. Was it moved or renamed?";
                sorted.left_out.push(json!({ "episodeId": episode.id, "message": message }));
            }
        }
    }
    sorted
}

/// Whether a run of this search takes the episode. `full` (it may ask Google):
/// only what the Search press covers. Otherwise (saved answers) every ticked one.
fn run_takes(state: &State, search_id: &str, full: bool, episode_id: &str) -> bool {
    if full {
        return state.gemini_armed.as_deref() == Some(search_id) && gemini_asks(state, episode_id);
    }
    state.search(search_id).is_some_and(|s| !s.excluded_episodes.iter().any(|id| id == episode_id))
}

/// A Gemini run that has its slot, before its episodes' scenes were read.
struct GeminiRun {
    search: SavedSearch,
    generation: u64,
    episodes: Vec<Episode>,
}

/// Takes the slot for a run. None when it must not run: the search is gone,
/// or it is no longer the one the user pressed Search for (Cancel can land
/// just as a run is about to follow another; checked here, under the same
/// lock that starts the run). A run that is already going is never pushed
/// out: another one follows it.
fn begin_gemini_run(state: &mut State, search_id: &str, full: bool, show: bool) -> Option<GeminiRun> {
    let search = state.search(search_id).cloned()?;
    if full && state.gemini_armed.as_deref() != Some(search_id) {
        return None;
    }
    if show {
        state.active_search = Some(search.id.clone());
    }
    if full && state.gemini.running.is_some() {
        state.gemini_pending = true;
        return None;
    }
    // From here on an untick reaches this run (see SearchJob::tell).
    let generation = state.job(if full { Slot::Gemini } else { Slot::View }).begin(search_id);
    if full {
        state.gemini_pending = false;
        state.gemini_covered.clear();
        if set_search_error(&mut state.library, search_id, None) {
            save_library(&state.library);
        }
    }
    let episodes =
        state.library.episodes.iter().filter(|e| run_takes(state, search_id, full, &e.id)).cloned().collect();
    Some(GeminiRun { search, generation, episodes })
}

/// The last word on what the job is handed, right before it starts: episodes
/// unticked or removed since they were chosen are dropped from `items`. False
/// when the run was stopped meanwhile.
fn hand_over(state: &mut State, search_id: &str, full: bool, generation: u64, items: &mut Vec<Value>, left_out: &[Value]) -> bool {
    let slot = if full { Slot::Gemini } else { Slot::View };
    if state.job(slot).generation != generation {
        return false;
    }
    let listed = |id: &str| state.library.episodes.iter().any(|e| e.id == id);
    items.retain(|item| item["episodeId"].as_str().is_some_and(|id| listed(id) && run_takes(state, search_id, full, id)));
    if full {
        state.gemini_covered =
            items.iter().chain(left_out).filter_map(|item| item["episodeId"].as_str().map(str::to_string)).collect();
    }
    if items.is_empty() {
        state.job(slot).end(generation);
    }
    true
}

/// Run a Gemini search over its episodes whose scenes are known (the scan
/// queue finds them; Scene Splitter's saved lists count too).
/// `full`: ask Google for every piece without a saved answer, for the
/// episodes the user's Search press covers, in the Gemini slot. Otherwise
/// only saved answers are shown, for every ticked episode, in the shown
/// search's slot: opening a saved search never uploads or pays. `show`: it
/// becomes the search shown on the page; false when a run goes on by itself,
/// which never changes what the user is looking at.
fn start_gemini_job(app: &AppHandle, search_id: &str, full: bool, show: bool) {
    let slot = if full { Slot::Gemini } else { Slot::View };
    if full && with_state(|state| state.gemini_armed.as_deref() != Some(search_id)) {
        // Cancelled a moment ago (looked at again under the lock below).
        return;
    }
    if show {
        stop_search_job(slot);
    }
    // A replay of the same search would only repeat what the run shows.
    if full && with_state(|state| show || state.view.running.as_deref() == Some(search_id)) {
        stop_search_job(Slot::View);
    }
    if with_state(|state| state.setup_running) {
        disarm_gemini(slot, search_id);
        emit_line(app, "search", json!({ "type": "error", "searchId": search_id, "message": SETUP_MESSAGE }));
        emit_state(app);
        return;
    }
    let prepared = with_state(|state| {
        let run = begin_gemini_run(state, search_id, full, show)?;
        Some((run, show && state.scanning.is_some(), state.clip_mode.clone(), state.scenes.clone()))
    });
    let Some((GeminiRun { search, generation, episodes }, tell_scan, clip_mode, known)) = prepared else { return };
    if tell_scan {
        // The scan job scores On this PC searches only.
        write_to_scan(&json!({ "type": "set-search", "searchId": Value::Null }).to_string());
    }
    let GeminiEpisodes { mut items, gone, left_out } =
        app_data_dir(app).map(|dir| gemini_items(&dir, &episodes, &clip_mode, &known)).unwrap_or_default();
    if !gone.is_empty() {
        with_state(|state| {
            for id in gone.iter().filter(|id| state.scanning.as_ref() != Some(*id)).cloned().collect::<Vec<_>>() {
                forget_scenes(state, &id);
            }
            save_library(&state.library);
        });
        kick_worker(app);
    }
    if !with_state(|state| hand_over(state, search_id, full, generation, &mut items, &left_out)) {
        return;
    }
    if items.is_empty() {
        for left in &left_out {
            let mut line = left.clone();
            line["type"] = json!("episode-error");
            line["searchId"] = json!(search.id);
            log_search_line(&line);
            emit_line(app, "search", line);
        }
        if full && with_state(|state| after_gemini_run(state, search_id, generation)) {
            return start_gemini_job(app, search_id, true, false);
        }
        emit_state(app);
        // Its episodes whose scenes are not found yet: the scan queue finds
        // them, and the search starts then (see gemini_scenes_found).
        if !(full && with_state(|state| gemini_live(state).as_deref() == Some(search_id))) {
            let line = json!({ "type": "done", "searchId": search.id, "scored": 0, "noReadyEpisodes": true, "replayOnly": !full });
            emit_line(app, "search", line);
        }
        return;
    }
    let request = gemini_request(&search, items, full, &left_out, &dev_settings(), gemini_key::tier());
    let key = if full { gemini_key::read_key() } else { None };
    emit_state(app);
    let app = app.clone();
    thread::spawn(move || {
        run_search_process(&app, &search.id, slot, generation, "gemini", &request, key);
        if full {
            gemini_follow_up(&app, &search.id, generation);
        }
    });
}

/// What follows a finished Gemini run. True: run again for the episodes of
/// the Search press whose scenes were found, or which were ticked by hand,
/// while it ran (`begin_gemini_run` clears the note). With nothing left to do
/// the Search press has been answered, and nothing more is ever sent for it.
fn after_gemini_run(state: &mut State, search_id: &str, generation: u64) -> bool {
    if state.gemini.generation != generation || state.gemini_armed.as_deref() != Some(search_id) {
        return false;
    }
    if state.gemini_pending && !state.setup_running {
        return true;
    }
    state.gemini_pending = false;
    settle_gemini(state);
    false
}

fn gemini_follow_up(app: &AppHandle, search_id: &str, generation: u64) {
    if with_state(|state| after_gemini_run(state, search_id, generation)) {
        // The finished pieces replay from their saved answers.
        start_gemini_job(app, search_id, true, false);
    } else {
        // The queue may go back to local scans now.
        kick_worker(app);
        emit_state(app);
    }
}

/// An episode's scenes are known now. The Gemini search to start for it: the
/// one at work, when the user's Search press covers the episode. None when it
/// does not (the episode was added later), when the episode is already handed
/// over, or when it is taken in right after the run in progress.
fn take_in_episode(state: &mut State, episode_id: &str) -> Option<String> {
    let id = state.gemini_armed.clone()?;
    if !gemini_asks(state, episode_id) || state.gemini_covered.contains(episode_id) {
        return None;
    }
    state.gemini_pending = true;
    state.gemini.running.is_none().then_some(id)
}

fn gemini_scenes_found(app: &AppHandle, episode_id: &str) {
    if let Some(id) = with_state(|state| take_in_episode(state, episode_id)) {
        start_gemini_job(app, &id, true, false);
    }
}

/// An episode was unticked in this search, or removed: the Gemini run in
/// progress sends no further piece of it. False when the job could not be
/// told (its process is ending); the caller then makes sure it is over.
fn drop_from_gemini_run(state: &mut State, search_id: &str, episode_id: &str) -> bool {
    if state.gemini.running.as_deref() != Some(search_id) {
        return true;
    }
    state.gemini_covered.remove(episode_id);
    state.gemini.tell(&json!({ "type": "drop-episode", "episodeId": episode_id }))
}

/// A Gemini job that can no longer be told what to leave out must not go on.
fn end_deaf_gemini_job() {
    log_warn("charsearch.gemini.deaf", "The Gemini job did not take a command; ending it", Value::Null);
    kill_child_pid(&CHARSEARCH_GEMINI_PID);
}

/// What the shell does when the user opens a saved search.
#[derive(Debug, PartialEq)]
enum Open {
    /// It is running and the page follows it: only show it.
    Show,
    /// It is running and the page does not know how far it is: the job
    /// repeats where it stands.
    Resend,
    /// Show its saved results.
    Run,
}

/// Opening a search never stops, restarts or disarms the one that is running.
/// `followed`: the page already follows this search's run. A Gemini search
/// that has nothing left to do stops being the one that asks Google.
fn plan_open(state: &mut State, search_id: &str, followed: bool) -> Open {
    settle_gemini(state);
    let asking = state.gemini_armed.as_deref() == Some(search_id);
    let viewing = state.view.running.as_deref() == Some(search_id);
    if state.search(search_id).is_some() && (asking || viewing) {
        state.active_search = Some(search_id.to_string());
        if followed {
            return Open::Show;
        }
        if asking && state.gemini.running.is_some() && state.gemini.tell(&json!({ "type": "resend" })) {
            return Open::Resend;
        }
    }
    Open::Run
}

/// What the shell does after an episode was ticked or unticked in a search.
#[derive(Debug, PartialEq)]
enum Ticked {
    Nothing,
    /// The shown search runs again (On this PC, or a replay of saved answers).
    Show,
    /// The Gemini search the user pressed Search for asks for the episode.
    Ask,
    /// The running Gemini job did not take the change.
    EndJob,
}

/// A tick by hand on the Gemini route, in the Gemini search at work, is a
/// clear choice: the episode joins that search. In a search that is finished,
/// or on On this PC, the tick only says what the next Search press covers.
fn tick_episode(state: &mut State, search_id: &str, episode_id: &str, included: bool) -> Ticked {
    let Some(search) = state.library.searches.iter_mut().find(|s| s.id == search_id) else { return Ticked::Nothing };
    let gemini = search.is_gemini();
    search.excluded_episodes.retain(|id| id != episode_id);
    if !included {
        search.excluded_episodes.push(episode_id.to_string());
        if state.gemini_armed.as_deref() == Some(search_id) {
            state.gemini_asked.remove(episode_id);
        }
        let told = drop_from_gemini_run(state, search_id, episode_id);
        settle_gemini(state);
        return if told { Ticked::Nothing } else { Ticked::EndJob };
    }
    if !gemini {
        return if state.active_search.as_deref() == Some(search_id) { Ticked::Show } else { Ticked::Nothing };
    }
    settle_gemini(state);
    let at_work = state.gemini_armed.as_deref() == Some(search_id);
    if at_work && state.gemini_route {
        state.gemini_asked.insert(episode_id.to_string());
    }
    // An episode without its scenes joins once they are found.
    let known = state.library.episodes.iter().any(|e| e.id == episode_id && (e.ready || state.scenes.contains_key(&e.id)));
    if !known {
        return Ticked::Nothing;
    }
    if at_work {
        return if take_in_episode(state, episode_id).is_some() { Ticked::Ask } else { Ticked::Nothing };
    }
    if state.active_search.as_deref() == Some(search_id) { Ticked::Show } else { Ticked::Nothing }
}

// -- commands -------------------------------------------------------------------

fn remember_mode(state: &mut State, clip_mode: Option<String>) {
    if let Some(mode) = clip_mode.filter(|m| m == "cpu" || m == "gpu") {
        state.clip_mode = mode;
    }
}

/// The page's first call: loads the saved list and resumes any episode that
/// was not scanned yet (the user added it on purpose; nothing else is warmed).
/// `route`: the route the page opened on, known here before the queue starts,
/// so a Gemini user's episodes never begin a local scan.
#[tauri::command]
pub(crate) fn charsearch_state(app: AppHandle, clip_mode: Option<String>, route: Option<String>) -> Value {
    apply_route(route.as_deref());
    let value = with_state(|state| {
        ensure_loaded(state);
        remember_mode(state, clip_mode);
        let mut value = snapshot(state);
        // Shown once: the list was damaged and restored (or could not be).
        if let (Some(notice), Some(object)) = (state.library_notice.take(), value.as_object_mut()) {
            object.insert("notice".to_string(), json!(notice));
        }
        value
    });
    kick_worker(&app);
    value
}

/// The page's route switch: "local" (On this PC) or "gemini". The queue
/// follows it at once (see `switch_route`).
#[tauri::command]
pub(crate) fn charsearch_set_route(app: AppHandle, route: String) -> Value {
    apply_route(Some(&route));
    kick_worker(&app);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

#[tauri::command]
pub(crate) fn charsearch_add_episodes(
    app: AppHandle,
    paths: Vec<String>,
    clip_mode: Option<String>,
    route: Option<String>,
) -> Value {
    apply_route(route.as_deref());
    let added = with_state(|state| {
        ensure_loaded(state);
        remember_mode(state, clip_mode);
        let mut added = 0;
        for path in paths {
            let path = path.trim().to_string();
            if path.is_empty() || !Path::new(&path).is_file() {
                continue;
            }
            let path = full_path(&path);
            let key = path.to_lowercase();
            if state.library.episodes.iter().any(|e| e.path.to_lowercase() == key) {
                continue;
            }
            let id = format!("ep-{}", short_stable_id(&[&key, "charsearch-episode"]));
            add_episode(state, id, path);
            added += 1;
        }
        if added > 0 {
            save_library(&state.library);
        }
        added
    });
    log_info("charsearch.episodes.add", "Episodes added to character search", json!({ "added": added }));
    kick_worker(&app);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

#[tauri::command]
pub(crate) fn charsearch_remove_episode(app: AppHandle, episode_id: String) -> Value {
    let removed = with_state(|state| {
        ensure_loaded(state);
        state.library.episodes.iter().find(|e| e.id == episode_id).cloned()
    });
    let (was_scanning, remaining, told) = with_state(|state| {
        let told = forget_episode(state, &episode_id);
        save_library(&state.library);
        let scanning = if state.scanning.as_deref() != Some(episode_id.as_str()) {
            state.live.remove(&episode_id);
            false
        } else {
            true
        };
        (scanning, state.library.clone(), told)
    });
    if !told {
        end_deaf_gemini_job();
    }
    if was_scanning {
        stop_current_scan();
    }
    // Its saved scan is offered for deletion (worked out outside the lock:
    // it reads the start of the file and sizes the folder).
    let offer = removed.and_then(|episode| {
        let fingerprint = episode_fingerprint(&episode);
        removed_scan_offer(&scans_root(), &remaining, &episode, fingerprint)
    });
    with_state(|state| state.removed_scan = offer);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

/// Puts a new episode in the list. The Gemini search at work, if any, does
/// not cover it, on either route: it starts unticked there, and nothing of it
/// goes to Google until the user ticks it or presses Search with it ticked.
/// In any other search it starts ticked, for the next Search press.
fn add_episode(state: &mut State, id: String, path: String) {
    settle_gemini(state);
    let armed = state.gemini_armed.clone();
    if let Some(search) = state.library.searches.iter_mut().find(|s| armed.as_ref() == Some(&s.id)) {
        search.excluded_episodes.push(id.clone());
    }
    // An episode's id comes from its path: one removed and added again has the same.
    state.gemini_asked.remove(&id);
    state.live.insert(id.clone(), Live::stage("waiting"));
    state.library.episodes.push(Episode { id, path, added_at: now_millis(), ..Episode::default() });
}

/// Takes an episode out of the list and out of the Gemini search at work.
/// False when its running job could not be told (see `drop_from_gemini_run`).
fn forget_episode(state: &mut State, episode_id: &str) -> bool {
    let running = state.gemini.running.clone();
    let told = running.is_none_or(|id| drop_from_gemini_run(state, &id, episode_id));
    state.gemini_asked.remove(episode_id);
    state.gemini_covered.remove(episode_id);
    state.library.episodes.retain(|e| e.id != episode_id);
    state.faces_failed.remove(episode_id);
    state.scenes.remove(episode_id);
    for search in &mut state.library.searches {
        search.excluded_episodes.retain(|id| id != episode_id);
    }
    settle_gemini(state);
    told
}

/// Waits (up to `limit`) until no scan or face check is running for an
/// episode that is no longer in the list (one just removed is being stopped).
fn wait_for_removed_scan_to_stop(limit: Duration) {
    let started = std::time::Instant::now();
    while started.elapsed() < limit {
        let busy = with_state(|state| {
            state.scanning.as_ref().map(|id| !state.library.episodes.iter().any(|e| &e.id == id)).unwrap_or(false)
        });
        if !busy {
            return;
        }
        thread::sleep(Duration::from_millis(100));
    }
}

/// Deletes a folder, trying again once after a moment (a job that was just
/// stopped can hold a file open for a little while on Windows).
fn remove_folder(folder: &Path) -> Result<(), String> {
    match fs::remove_dir_all(folder) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(_) => {
            thread::sleep(Duration::from_millis(600));
            match fs::remove_dir_all(folder) {
                Err(error) if error.kind() != std::io::ErrorKind::NotFound => Err(error.to_string()),
                _ => Ok(()),
            }
        }
    }
}

/// Deletes the saved scan of a removed episode (the page's offer after
/// Remove). Refused when an episode in the list uses that scan (it was added
/// back). Frees about 150 MB per episode; adding the episode again means a
/// new scan.
#[tauri::command]
pub(crate) async fn charsearch_delete_scan(app: AppHandle, fingerprint: String) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let library = with_state(|state| {
            ensure_loaded(state);
            state.library.clone()
        });
        if library.episodes.iter().any(|e| episode_fingerprint(e).as_deref() == Some(fingerprint.as_str())) {
            with_state(|state| state.removed_scan = None);
            emit_state(&app);
            return Err("That episode is in the list again, so its scan was kept.".to_string());
        }
        let folder = scan_folder_in(&scans_root(), &fingerprint).ok_or("That is not a saved scan.")?;
        wait_for_removed_scan_to_stop(Duration::from_secs(5));
        let (files, bytes) = dir_file_stats(&folder);
        remove_folder(&folder).map_err(|e| format!("Could not delete the saved scan: {e}"))?;
        log_info("charsearch.scan.deleted", "Saved scan of a removed episode deleted", json!({ "files": files, "bytes": bytes }));
        with_state(|state| {
            if state.removed_scan.as_ref().map(|r| r.fingerprint == fingerprint).unwrap_or(false) {
                state.removed_scan = None;
            }
        });
        emit_state(&app);
        Ok(with_state(|state| snapshot(state)))
    })
    .await
    .map_err(|e| e.to_string())?
}

/// Keeps the removed episode's scan (the offer is dismissed).
#[tauri::command]
pub(crate) fn charsearch_keep_scan(app: AppHandle) -> Value {
    with_state(|state| state.removed_scan = None);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

/// Size of every saved Character Search scan, for Settings, Clear cache.
pub(crate) fn saved_scans_size() -> (u64, u64) {
    dir_file_stats(&scans_root())
}

/// Settings, Clear cache: deletes every saved scan. Running Character Search
/// work is stopped first, the scan queue is paused (so it does not start
/// rescanning, filling the disk again, the moment the space was freed), and
/// every listed episode goes back to "Not scanned": Resume on the Character
/// Search page scans them again. Returns (files, bytes) removed.
pub(crate) fn clear_saved_scans(app: &AppHandle) -> Result<(u64, u64), String> {
    let has_episodes = with_state(|state| {
        ensure_loaded(state);
        if !state.library.episodes.is_empty() {
            state.paused = true;
            state.library.paused = true;
        }
        !state.library.episodes.is_empty()
    });
    stop_current_scan();
    for search_id in stop_every_search() {
        emit_cancelled(app, &search_id);
    }
    kill_child_pid(&CHARSEARCH_GALLERY_PID);
    stop_detect_server();
    let started = std::time::Instant::now();
    while with_state(|state| state.scanning.is_some()) && started.elapsed() < Duration::from_secs(5) {
        thread::sleep(Duration::from_millis(100));
    }
    let root = scans_root();
    let (files, bytes) = dir_file_stats(&root);
    let result = remove_folder(&root);
    with_state(|state| {
        for episode in &mut state.library.episodes {
            episode.ready = false;
            episode.faces_done = false;
            episode.running = None;
            state.live.insert(episode.id.clone(), Live::stage("waiting"));
        }
        state.faces_failed.clear();
        state.removed_scan = None;
        if has_episodes {
            save_library(&state.library);
        }
    });
    // Gemini route: the scene lists are still saved, so the episodes are
    // still ready for Gemini (the paused queue itself starts nothing).
    kick_worker(app);
    emit_state(app);
    result.map(|_| (files, bytes)).map_err(|e| format!("Could not remove the Character Search scans: {e}"))
}

#[tauri::command]
pub(crate) fn charsearch_retry_episode(app: AppHandle, episode_id: String) -> Value {
    with_state(|state| {
        ensure_loaded(state);
        if let Some(live) = state.live.get_mut(&episode_id) {
            if live.stage == "error" {
                *live = Live::stage("waiting");
            }
        }
        // A failed face check is tried again too.
        state.faces_failed.remove(&episode_id);
    });
    kick_worker(&app);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

/// The final line of a gallery job: the saved gallery file's path on
/// success, the job's own message otherwise.
fn gallery_result(final_line: &Value, tail: &str) -> Result<PathBuf, String> {
    match final_line.get("type").and_then(Value::as_str) {
        Some("done") => final_line
            .get("path")
            .and_then(Value::as_str)
            .map(PathBuf::from)
            .ok_or_else(|| "The head gallery job did not say where it saved the heads.".to_string()),
        Some("cancelled") => Err("Reading the heads was stopped.".to_string()),
        _ => {
            let message = final_line
                .get("message")
                .and_then(Value::as_str)
                .map(str::to_string)
                .filter(|m| !m.trim().is_empty())
                .unwrap_or_else(|| if tail.trim().is_empty() { "The head gallery job stopped without a result.".to_string() } else { short_message(tail) });
            Err(format!("Could not read the heads of this episode: {}", short_message(&message)))
        }
    }
}

/// Longest a head gallery job may run. Building one took about 3 s for
/// 1,400 heads and reading a saved one well under a second, so a job still
/// running after this is stuck and is stopped.
const GALLERY_TIMEOUT: Duration = Duration::from_secs(120);

/// How a one-shot job ended: its last done / cancelled / error line (Null if
/// none), the end of its error output, and whether it was stopped for
/// running past its time limit.
struct ShortJobEnd {
    final_line: Value,
    tail: String,
    timed_out: bool,
}

/// Runs a one-shot job (nothing is ever sent to it) to its end and returns
/// its final line. Its input is closed at once: a job left with an open
/// input pipe froze for good on Windows when it loaded scipy (the Trix
/// gallery spun for 20 minutes, build log 2026-11-15). It is killed if it is
/// still running after `timeout`, so a stuck job ends as an error the page
/// can show instead of a spinner that never stops.
fn run_short_job(
    mut command: Command,
    timeout: Duration,
    pid_slot: &OnceLock<Mutex<Option<u32>>>,
) -> Result<ShortJobEnd, String> {
    command.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = command.spawn().map_err(|e| format!("Could not start the job: {e}"))?;
    store_child_pid(pid_slot, child.id());
    let stdout = child.stdout.take().ok_or("Could not read the job's output")?;
    let stderr = child.stderr.take().ok_or("Could not read the job's errors")?;
    let tail = stderr_tail(stderr);
    let child = Arc::new(Mutex::new(child));
    let timed_out = Arc::new(AtomicBool::new(false));
    let (finished, finished_rx) = std::sync::mpsc::channel::<()>();
    let watchdog = {
        let child = Arc::clone(&child);
        let timed_out = Arc::clone(&timed_out);
        thread::spawn(move || {
            if let Err(std::sync::mpsc::RecvTimeoutError::Timeout) = finished_rx.recv_timeout(timeout) {
                timed_out.store(true, Ordering::SeqCst);
                if let Ok(mut child) = child.lock() {
                    let _ = child.kill();
                }
            }
        })
    };
    let mut final_line = Value::Null;
    for line in BufReader::new(stdout).lines() {
        let Ok(line) = line else { break };
        let Ok(value) = serde_json::from_str::<Value>(line.trim()) else { continue };
        match value.get("type").and_then(Value::as_str) {
            Some("done") | Some("cancelled") | Some("error") | Some("key-check") => final_line = value,
            _ => {}
        }
    }
    let _ = finished.send(());
    let _ = watchdog.join();
    if let Ok(mut child) = child.lock() {
        let _ = child.wait();
    }
    clear_child_pid(pid_slot);
    Ok(ShortJobEnd { final_line, tail: tail.join().unwrap_or_default(), timed_out: timed_out.load(Ordering::SeqCst) })
}

/// Every head of one scanned episode for the page's head gallery
/// (`charsearch_cli.py gallery`): reads the saved scan only (no model), and
/// reuses the gallery file saved next to the scan while it is current, so a
/// second opening takes well under a second. Returns that file's contents.
/// Start, finish and every failure are logged.
#[tauri::command]
pub(crate) async fn charsearch_gallery(app: AppHandle, episode_id: String) -> Result<Value, String> {
    let result = gallery_for_episode(app, episode_id.clone()).await;
    if let Err(error) = &result {
        log_error("charsearch.gallery.error", "Head gallery failed", json!({ "episodeId": &episode_id, "error": error }));
    }
    result
}

async fn gallery_for_episode(app: AppHandle, episode_id: String) -> Result<Value, String> {
    let episode = with_state(|state| {
        ensure_loaded(state);
        state.library.episodes.iter().find(|e| e.id == episode_id).cloned()
    })
    .ok_or("This episode is no longer in the list.")?;
    if with_state(|state| state.setup_running) {
        return Err("The app is installing or repairing its parts. Press Retry when that finishes.".to_string());
    }
    if !episode.ready {
        return Err("This episode is not scanned yet. Its heads can be browsed once the scan finishes.".to_string());
    }
    tauri::async_runtime::spawn_blocking(move || {
        if !Path::new(&episode.path).is_file() {
            return Err("The episode file is missing. Was it moved or renamed?".to_string());
        }
        let mode = episode.scene_mode.clone().unwrap_or_else(|| "cpu".to_string());
        let payload = saved_scene_list(&app, &episode.path, &mode)
            .ok_or("This episode's scene list is gone. Remove the episode and add it again to scan it.")?;
        let (scenes, fps) = scenes_for_job(&payload);
        let request = json!({
            "episodeId": episode.id,
            "episode": tool_path(&episode.path),
            "scenes": scenes,
            "fps": fps,
        });
        let request_path = write_request(&format!("gallery-{}", episode.id), &request)?;
        let root = app_root()?;
        let request_arg = request_path.to_string_lossy().to_string();
        let command = charsearch_command(&charsearch_cli(&root), &["gallery", "--request", &request_arg], false)?;
        log_info("charsearch.gallery.start", "Head gallery started", json!({ "input": &episode.path, "episodeId": &episode.id }));
        let end = run_short_job(command, GALLERY_TIMEOUT, &CHARSEARCH_GALLERY_PID)
            .map_err(|e| format!("Could not start reading the heads: {e}"))?;
        if end.timed_out {
            log_warn(
                "charsearch.gallery.timeout",
                "Head gallery job stopped after its time limit",
                json!({ "input": &episode.path, "seconds": GALLERY_TIMEOUT.as_secs(), "stderrTail": truncate_log_text(&end.tail) }),
            );
            return Err(format!(
                "Reading the heads took longer than {} minutes and was stopped. Press Retry to try again.",
                GALLERY_TIMEOUT.as_secs() / 60
            ));
        }
        let path = gallery_result(&end.final_line, &end.tail)?;
        log_info("charsearch.gallery.done", "Head gallery ready", end.final_line.clone());
        let text = fs::read_to_string(&path).map_err(|e| format!("Could not read the saved heads: {e}"))?;
        let mut value: Value = serde_json::from_str(&text).map_err(|e| format!("The saved heads could not be read: {e}"))?;
        if let Some(object) = value.as_object_mut() {
            object.insert("episodeId".to_string(), json!(episode.id));
        }
        Ok(value)
    })
    .await
    .map_err(|e| format!("Reading the heads stopped unexpectedly: {e}"))?
}

#[tauri::command]
pub(crate) fn charsearch_set_paused(app: AppHandle, paused: bool) -> Value {
    with_state(|state| {
        ensure_loaded(state);
        if set_paused(state, paused) {
            save_library(&state.library);
        }
    });
    if paused {
        stop_current_scan();
    } else {
        kick_worker(&app);
    }
    log_info("charsearch.paused", "Character scan queue paused or resumed", json!({ "paused": paused }));
    emit_state(&app);
    with_state(|state| snapshot(state))
}

fn references_dir() -> PathBuf {
    library_dir().join("references")
}

/// A picture pasted with Ctrl+V, saved so the search can read it from disk.
#[tauri::command]
pub(crate) fn charsearch_save_pasted_reference(data: Vec<u8>, extension: String) -> Result<String, String> {
    if data.is_empty() {
        return Err("The pasted picture is empty.".to_string());
    }
    let ext = match extension.to_lowercase().as_str() {
        "jpg" | "jpeg" => "jpg",
        "webp" => "webp",
        "bmp" => "bmp",
        _ => "png",
    };
    let path = references_dir().join(format!("{}.{ext}", new_id("pasted")));
    write_bytes_durable(&path, &data).map_err(|e| format!("Could not save the pasted picture: {e}"))?;
    Ok(path.to_string_lossy().to_string())
}

/// Where a head picked from a scan came from: the saved still, the still's
/// number in its scene, the head's number in that still and its padded box.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct PickedHead {
    still: String,
    frame: u32,
    cutout: u32,
    crop_box: Vec<i64>,
}

/// Save a picked head's cut-out as `head-<id>.png` plus its record
/// `head-<id>.head.json` (read by backend amv_charsearch/pipeline.py,
/// HEAD_RECORD_SUFFIX), so the search uses the head the scan saved instead of
/// looking for a head inside the cut-out again. The record is written first:
/// a picture never exists without it.
fn save_head_reference(folder: &Path, data: &[u8], head: &PickedHead) -> Result<PathBuf, String> {
    if data.is_empty() {
        return Err("The head picture is empty.".to_string());
    }
    if head.still.trim().is_empty() || head.crop_box.len() != 4 {
        return Err("This head cannot be added: its place in the scene is missing.".to_string());
    }
    fs::create_dir_all(folder).map_err(|e| e.to_string())?;
    let id = new_id("head");
    let record = folder.join(format!("{id}.head.json"));
    let picture = folder.join(format!("{id}.png"));
    write_json_atomic(&record, head).map_err(|e| format!("Could not save the head: {e}"))?;
    write_bytes_durable(&picture, data).map_err(|e| format!("Could not save the head: {e}"))?;
    Ok(picture)
}

/// A head picked from a scan (head gallery or "Add to card" on a scene).
#[tauri::command]
pub(crate) fn charsearch_save_head_reference(data: Vec<u8>, head: PickedHead) -> Result<String, String> {
    save_head_reference(&references_dir(), &data, &head).map(|path| path.to_string_lossy().to_string())
}

/// A picture picked from disk, copied so the saved search keeps working if
/// the original is moved or deleted. The user's file is only read.
#[tauri::command]
pub(crate) fn charsearch_import_reference(path: String) -> Result<String, String> {
    let source = Path::new(&path);
    if !source.is_file() {
        return Err(format!("Picture not found: {path}"));
    }
    let stem = source.file_stem().map(|s| s.to_string_lossy().to_string()).unwrap_or_else(|| "picture".to_string());
    let safe: String = stem.chars().map(|c| if c.is_alphanumeric() || c == '-' || c == '_' || c == ' ' { c } else { '_' }).collect();
    let ext = source.extension().map(|e| e.to_string_lossy().to_lowercase()).unwrap_or_else(|| "png".to_string());
    let target = references_dir().join(format!("{}-{}.{ext}", safe.trim(), new_id("ref")));
    let data = fs::read(source).map_err(|e| format!("Could not copy the picture: {e}"))?;
    write_bytes_durable(&target, &data).map_err(|e| format!("Could not copy the picture: {e}"))?;
    Ok(target.to_string_lossy().to_string())
}

fn clean_characters(characters: Vec<SearchCharacter>) -> Vec<SearchCharacter> {
    characters
        .into_iter()
        .enumerate()
        .map(|(number, mut c)| {
            if c.role != "exclude" {
                c.role = "include".to_string();
            }
            if c.name.trim().is_empty() {
                c.name = format!("Character {}", number + 1);
            }
            if c.id.is_empty() {
                c.id = new_id("char");
            }
            c
        })
        .collect()
}

/// The saved search a Search press runs (see `charsearch_start_search`):
/// updated in place or newly made at the top of the list. Returns its id.
fn search_for_run(library: &mut Library, search_id: Option<&str>, characters: Vec<SearchCharacter>, name: &str) -> String {
    // A Gemini search is never turned into an On this PC one: that is a new search.
    if let Some(existing) = search_id.and_then(|id| library.searches.iter_mut().find(|s| s.id == id && !s.is_gemini())) {
        if same_pictures(&existing.characters, &characters) {
            existing.characters = characters;
            return existing.id.clone();
        }
        // A failed search whose cards were fixed: run it again in place,
        // instead of keeping the failed copy next to a new one.
        if existing.error.is_some() {
            existing.characters = characters;
            if !name.trim().is_empty() {
                existing.name = name.trim().to_string();
            }
            return existing.id.clone();
        }
    }
    let id = new_id("search");
    let name = if name.trim().is_empty() { format!("Search {}", library.searches.len() + 1) } else { name.trim().to_string() };
    library.searches.insert(0, SavedSearch { id: id.clone(), name, characters, created_at: now_millis(), ..SavedSearch::default() });
    id
}

/// The user pressed Search on the On this PC route: the search to run, with
/// the queue resumed so its episodes get scanned. The caller saves the list.
fn press_local_search(state: &mut State, search_id: Option<&str>, characters: Vec<SearchCharacter>, name: &str) -> String {
    lift_pause(state);
    search_for_run(&mut state.library, search_id, characters, name)
}

/// Start a search. With `search_id` of a saved search whose pictures are
/// unchanged (card by card) it re-runs that search, keeping the new names and
/// roles. A saved search whose last run failed takes the new cards whatever
/// they are (the user fixed them). Otherwise a new saved search is made.
/// A paused scan queue is resumed (see `lift_pause`).
#[tauri::command]
pub(crate) fn charsearch_start_search(
    app: AppHandle,
    search_id: Option<String>,
    characters: Vec<SearchCharacter>,
    name: String,
) -> Result<Value, String> {
    let characters = clean_characters(characters);
    check_characters(&characters)?;
    let id = with_state(|state| {
        ensure_loaded(state);
        let id = press_local_search(state, search_id.as_deref(), characters, &name);
        save_library(&state.library);
        id
    });
    // Episodes that only have scenes get their character scan now.
    apply_route(Some("local"));
    start_search_job(&app, &id);
    kick_worker(&app);
    emit_state(&app);
    Ok(with_state(|state| snapshot(state)))
}

/// Rename characters or switch them between Include and Exclude. Nothing is
/// re-run: every scene line already carries each character's score, and the
/// page applies the roles. Refused when the pictures differ (that needs a
/// new search).
#[tauri::command]
pub(crate) fn charsearch_update_characters(
    app: AppHandle,
    search_id: String,
    characters: Vec<SearchCharacter>,
) -> Result<Value, String> {
    let characters = clean_characters(characters);
    with_state(|state| {
        ensure_loaded(state);
        let Some(search) = state.library.searches.iter_mut().find(|s| s.id == search_id) else {
            return Err("That search no longer exists.".to_string());
        };
        if !same_pictures(&search.characters, &characters) {
            return Err("The pictures changed. Press Search to run the new search.".to_string());
        }
        if search.characters != characters {
            search.characters = characters;
            save_library(&state.library);
        }
        Ok(())
    })?;
    emit_state(&app);
    Ok(with_state(|state| snapshot(state)))
}

/// Shows a saved search. One that is running is only shown (see `plan_open`;
/// `followed`: the page already follows its run). Otherwise its saved results
/// are, and a Gemini search only replays its saved answers here (nothing is
/// sent to Google until the user presses Search). A running Gemini search
/// goes on while another one is shown. The page's route switch moves to the
/// search's own route, and the queue follows the switch.
#[tauri::command]
pub(crate) fn charsearch_open_search(app: AppHandle, search_id: String, followed: Option<bool>) -> Value {
    let (route, plan, other_shown) = with_state(|state| {
        ensure_loaded(state);
        let route = state.search(&search_id).map(|s| if s.is_gemini() { GEMINI_ROUTE } else { "local" });
        let plan = plan_open(state, &search_id, followed == Some(true));
        let other_shown = state.view.running.as_ref().is_some_and(|id| id != &search_id);
        (route, plan, other_shown)
    });
    log_info("charsearch.search.open", "Saved search opened", json!({ "searchId": &search_id, "plan": format!("{plan:?}") }));
    apply_route(route);
    if plan == Open::Run {
        start_search_job(&app, &search_id);
    } else {
        if other_shown {
            stop_search_job(Slot::View);
        }
        if route == Some(GEMINI_ROUTE) {
            write_to_scan(&json!({ "type": "set-search", "searchId": Value::Null }).to_string());
        }
    }
    kick_worker(&app);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

/// Cancels one search, shown or not, running or still waiting for scenes
/// (without an id: every one). Answers already received stay saved.
#[tauri::command]
pub(crate) fn charsearch_cancel_search(app: AppHandle, search_id: Option<String>) -> Value {
    let (asking, viewing) = with_state(|state| {
        let wanted = |id: &Option<String>| search_id.is_none() || (id.is_some() && *id == search_id);
        (wanted(&state.gemini_armed) || wanted(&state.gemini.running), wanted(&state.view.running))
    });
    // The stopped jobs are silent from now on, so their end is said here.
    let mut stopped: Vec<String> = Vec::new();
    if asking {
        // A cancelled Gemini search does not start again when more scenes are found.
        stopped.extend(stop_gemini_search());
    }
    if viewing {
        stopped.extend(stop_search_job(Slot::View).filter(|id| !stopped.contains(id)));
    }
    for id in &stopped {
        log_info("charsearch.search.cancel", "Character search cancelled", json!({ "searchId": id }));
        emit_cancelled(&app, id);
    }
    // The queue may go back to local scans now.
    kick_worker(&app);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

/// The page shows no search any more. A Gemini search still at work goes on.
#[tauri::command]
pub(crate) fn charsearch_new_search(app: AppHandle) -> Value {
    stop_search_job(Slot::View);
    with_state(|state| {
        state.active_search = None;
    });
    write_to_scan(&json!({ "type": "set-search", "searchId": Value::Null }).to_string());
    emit_state(&app);
    with_state(|state| snapshot(state))
}

#[tauri::command]
pub(crate) fn charsearch_delete_search(app: AppHandle, search_id: String) -> Value {
    let (was_active, asking) = with_state(|state| {
        ensure_loaded(state);
        let is_it = |id: &Option<String>| id.as_deref() == Some(search_id.as_str());
        (is_it(&state.active_search), is_it(&state.gemini_armed) || is_it(&state.gemini.running))
    });
    if asking {
        stop_gemini_search();
    }
    with_state(|state| {
        state.library.searches.retain(|s| s.id != search_id);
        save_library(&state.library);
    });
    if was_active {
        return charsearch_new_search(app);
    }
    emit_state(&app);
    with_state(|state| snapshot(state))
}

/// Ticks or unticks an episode in a saved search. A running Gemini search is
/// never started over for it: an unticked episode is dropped from the run at
/// once, one ticked on the Gemini route is searched right after it. In a
/// finished search a tick sends nothing: that takes a Search press.
#[tauri::command]
pub(crate) fn charsearch_set_episode_included(
    app: AppHandle,
    search_id: String,
    episode_id: String,
    included: bool,
) -> Value {
    let next = with_state(|state| {
        ensure_loaded(state);
        let next = tick_episode(state, &search_id, &episode_id, included);
        save_library(&state.library);
        next
    });
    match next {
        Ticked::Nothing => {}
        Ticked::Show => start_search_job(&app, &search_id),
        Ticked::Ask => start_gemini_job(&app, &search_id, true, false),
        Ticked::EndJob => end_deaf_gemini_job(),
    }
    kick_worker(&app);
    emit_state(&app);
    with_state(|state| snapshot(state))
}

/// Development builds only (the page hides the controls in real builds, and
/// this refuses there too).
#[tauri::command]
pub(crate) fn charsearch_dev_set(app: AppHandle, gpu_runtime: Option<String>, models_root: Option<String>) -> Result<Value, String> {
    if !cfg!(debug_assertions) {
        return Err("Development setting only.".to_string());
    }
    // The Gemini values are kept (they have their own setter).
    let settings = DevSettings { gpu_runtime, models_root, ..saved_dev_settings() };
    write_json_atomic(&dev_file(), &settings)?;
    log_info("charsearch.dev.set", "Character search development settings changed", json!(settings));
    emit_state(&app);
    Ok(with_state(|state| snapshot(state)))
}

/// Development builds only: the Gemini route's piece length, video quality
/// and starting cutoffs (character questions, typed questions). Empty or
/// out-of-range values mean the defaults.
#[tauri::command]
pub(crate) fn charsearch_dev_set_gemini(
    app: AppHandle,
    piece_seconds: Option<f64>,
    crf: Option<u32>,
    cutoff: Option<f64>,
    words_cutoff: Option<f64>,
) -> Result<Value, String> {
    if !cfg!(debug_assertions) {
        return Err("Development setting only.".to_string());
    }
    let cutoff_in_range = |v: &f64| v.is_finite() && (0.0..=1.0).contains(v);
    let settings = DevSettings {
        gemini_piece_seconds: piece_seconds.filter(|v| v.is_finite() && (10.0..=600.0).contains(v)),
        gemini_crf: crf.filter(|v| (18..=51).contains(v)),
        gemini_cutoff: cutoff.filter(cutoff_in_range),
        gemini_words_cutoff: words_cutoff.filter(cutoff_in_range),
        ..saved_dev_settings()
    };
    write_json_atomic(&dev_file(), &settings)?;
    log_info("charsearch.dev.set", "Character search development settings changed", json!(settings));
    emit_state(&app);
    Ok(with_state(|state| snapshot(state)))
}

/// Run a Gemini search (the page's Search with "Gemini (your key)" chosen):
/// its questions are the character cards and the typed questions, in any
/// mix. The shown Gemini search runs again when its questions are unchanged
/// (only what was not answered yet is sent); otherwise a new saved search is
/// made, which still pays only for questions never asked before.
/// `ticked_episodes`: the episodes ticked on the page at that moment, scenes
/// found or not. This press covers them and no other: one the page did not
/// list yet counts as not ticked, and one added later waits for the next
/// press. Pressing Search for the search that already runs only lifts a pause;
/// another Gemini search still at work is cancelled first.
/// A paused scan queue is resumed (see `lift_pause`).
#[tauri::command]
pub(crate) fn charsearch_start_gemini_search(
    app: AppHandle,
    search_id: Option<String>,
    characters: Vec<SearchCharacter>,
    queries: Vec<String>,
    clear_shots: bool,
    name: String,
    ticked_episodes: Vec<String>,
) -> Result<Value, String> {
    // Gemini answers per question; Include / Exclude does not apply.
    let characters: Vec<SearchCharacter> = clean_characters(characters)
        .into_iter()
        .map(|c| SearchCharacter { role: "include".to_string(), ..c })
        .collect();
    let queries = clean_queries(queries);
    check_gemini_search(&characters, &queries)?;
    if !gemini_key::key_saved() {
        return Err(NO_GEMINI_KEY.to_string());
    }
    let counts = json!({ "characters": characters.len(), "typed": queries.len() });
    let started = with_state(|state| {
        ensure_loaded(state);
        let ticked = check_ticked(&state.library, &ticked_episodes)?;
        let id = gemini_search_for_run(&mut state.library, search_id.as_deref(), characters, queries, clear_shots, &name);
        if state.gemini_armed.as_ref() == Some(&id) && state.gemini.running.is_some() {
            if lift_pause(state) {
                save_library(&state.library);
            }
            return Ok(None);
        }
        set_ticked(&mut state.library, &id, &ticked);
        save_library(&state.library);
        Ok::<_, String>(Some((id, ticked)))
    })?;
    let Some((id, ticked)) = started else {
        kick_worker(&app);
        emit_state(&app);
        return Ok(with_state(|state| snapshot(state)));
    };
    if let Some(replaced) = stop_gemini_search().filter(|other| other != &id) {
        emit_cancelled(&app, &replaced);
    }
    log_info(
        "charsearch.gemini.start",
        "Gemini search started",
        json!({ "searchId": &id, "questions": counts, "episodes": ticked.len() }),
    );
    with_state(|state| {
        if arm_gemini(state, &id, ticked) {
            save_library(&state.library);
        }
    });
    apply_route(Some(GEMINI_ROUTE));
    start_gemini_job(&app, &id, true, true);
    kick_worker(&app);
    emit_state(&app);
    Ok(with_state(|state| snapshot(state)))
}

/// Settings, Check key: one tiny request to Gemini Decision 2 with the saved
/// key (`charsearch_cli.py gemini-check`). Says in plain words whether the
/// key, the model and the region work.
#[tauri::command]
pub(crate) async fn charsearch_gemini_check_key() -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(|| {
        let Some(key) = gemini_key::read_key() else {
            return Ok(json!({ "ok": false, "code": "no-key", "message": "No key saved yet. Paste your key and press Save key." }));
        };
        let root = app_root()?;
        let mut command = charsearch_command(&charsearch_cli(&root), &["gemini-check"], false)?;
        command.env(gemini_key::KEY_ENV, key);
        let end = run_short_job(command, Duration::from_secs(90), &CHARSEARCH_KEYCHECK_PID)?;
        if end.final_line.get("type").and_then(Value::as_str) == Some("key-check") {
            let line = &end.final_line;
            log_info("charsearch.gemini.check", "Gemini key checked", json!({ "ok": line.get("ok"), "code": line.get("code") }));
            return Ok(json!({ "ok": line.get("ok"), "code": line.get("code"), "message": line.get("message") }));
        }
        if end.timed_out {
            return Ok(json!({
                "ok": false,
                "code": "offline",
                "message": "Google did not answer in time. Check the internet connection, then try again.",
            }));
        }
        let reason = if end.tail.trim().is_empty() { "The key check stopped without a result.".to_string() } else { short_message(&end.tail) };
        log_error("charsearch.gemini.check", "Gemini key check failed", json!({ "error": &reason }));
        Err(reason)
    })
    .await
    .map_err(|e| e.to_string())?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn character_search_follows_the_saved_setup_device() {
        let folder = std::env::temp_dir().join(format!("amv-charsearch-device-{}", new_id("t")));
        fs::create_dir_all(&folder).unwrap();
        let file = folder.join("config.json");
        let wants = |text: &str| {
            fs::write(&file, text).unwrap();
            setup_wants_gpu(&file)
        };
        assert!(wants(r#"{"setup_type":"gpu","force_cpu":false}"#));
        assert!(wants(r#"{"setup_type":"gpu"}"#));
        assert!(!wants(r#"{"setup_type":"gpu","force_cpu":true}"#));
        assert!(!wants(r#"{"setup_type":"cpu","force_cpu":false}"#));
        assert!(!wants(r#"{}"#));
        assert!(!wants("not json"));
        fs::remove_dir_all(&folder).unwrap();
        assert!(!setup_wants_gpu(&file), "a missing settings file means the processor");
    }

    fn card(id: &str, role: &str, pictures: &[&str]) -> SearchCharacter {
        SearchCharacter {
            id: id.to_string(),
            name: id.to_string(),
            role: role.to_string(),
            references: pictures.iter().map(|p| p.to_string()).collect(),
        }
    }

    #[test]
    fn searches_saved_before_the_gemini_route_read_as_on_this_pc() {
        let library: Library =
            serde_json::from_str(r#"{"searches":[{"id":"s1","name":"Old","characters":[]}]}"#).unwrap();
        assert!(!library.searches[0].is_gemini());
        // On this PC searches are saved exactly as before (no new keys).
        let saved = serde_json::to_value(&library.searches[0]).unwrap();
        for key in ["route", "queries", "clearShots"] {
            assert!(saved.get(key).is_none(), "{key} written for an On this PC search");
        }
    }

    #[test]
    fn the_scan_job_never_scores_a_gemini_search() {
        let mut state = State::default();
        state.library.searches.push(SavedSearch { id: "g".into(), route: GEMINI_ROUTE.into(), ..SavedSearch::default() });
        state.library.searches.push(SavedSearch { id: "l".into(), characters: vec![card("a", "include", &["a.png"])], ..SavedSearch::default() });
        state.active_search = Some("g".into());
        assert_eq!(active_search_payload(&state), Value::Null);
        state.active_search = Some("l".into());
        assert_eq!(active_search_payload(&state)["searchId"], "l");
        assert!(is_gemini_search(&state, "g") && !is_gemini_search(&state, "l"));
    }

    fn words(list: &[&str]) -> Vec<String> {
        list.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn a_gemini_search_is_checked_for_its_own_limits() {
        assert!(check_gemini_search(&[], &words(&["close-up of eyes"])).is_ok());
        assert_eq!(check_gemini_search(&[], &[]).unwrap_err(), "Add a character or type what to look for first.");
        let four: Vec<_> = (0..4).map(|n| card(&format!("c{n}"), "include", &["a.png"])).collect();
        assert!(check_gemini_search(&four, &words(&["rain", "eyes"])).is_ok());
        assert!(check_gemini_search(&four, &words(&["rain", "eyes", "sky"])).unwrap_err().contains("up to 6"));
        let five: Vec<_> = (0..5).map(|n| card(&format!("c{n}"), "include", &["a.png"])).collect();
        assert!(check_gemini_search(&five, &[]).unwrap_err().contains("up to 4"));
        assert!(check_gemini_search(&[card("a", "include", &[])], &[]).unwrap_err().contains("no picture"));
        assert_eq!(clean_query("  close-up\n of   eyes "), "close-up of eyes");
        assert_eq!(clean_query(&"x".repeat(500)).len(), GEMINI_MAX_QUERY);
        assert_eq!(clean_queries(words(&[" rain ", "", "rain", "eyes"])), words(&["rain", "eyes"]));
    }

    #[test]
    fn a_gemini_search_runs_again_only_when_its_questions_are_unchanged() {
        let mut library = Library::default();
        let cards = vec![card("a", "include", &["a.png"])];
        let first = gemini_search_for_run(&mut library, None, cards.clone(), Vec::new(), false, "Chinatsu");
        assert_eq!(library.searches[0].route, GEMINI_ROUTE);
        // Same questions: the same saved search (its answers are reused).
        assert_eq!(gemini_search_for_run(&mut library, Some(&first), cards.clone(), Vec::new(), false, ""), first);
        // "Clear shots only" changes Google's answers: a new search.
        let clear = gemini_search_for_run(&mut library, Some(&first), cards.clone(), Vec::new(), true, "");
        assert_ne!(clear, first);
        // A typed question added: a new entry (the character's answers are still reused by the job).
        let mixed = gemini_search_for_run(&mut library, Some(&clear), cards.clone(), words(&["close-up of eyes"]), true, "");
        assert_ne!(mixed, clear);
        let typed = gemini_search_for_run(&mut library, Some(&mixed), Vec::new(), words(&["close-up of eyes", "rain"]), false, "");
        assert_eq!(library.searches[0].name, "close-up of eyes, rain");
        assert_eq!(gemini_search_for_run(&mut library, Some(&typed), Vec::new(), words(&["close-up of eyes", "rain"]), false, ""), typed);
        assert_eq!(library.searches.len(), 4);
        // The earlier searches keep their own questions.
        let kept = library.searches.iter().find(|s| s.id == first).unwrap();
        assert!(kept.queries.is_empty() && kept.characters.len() == 1);
    }

    #[test]
    fn the_gemini_request_carries_every_question_in_order() {
        let mut library = Library::default();
        let mut chinatsu = card("a", "include", &["c1.png", "c2.png"]);
        chinatsu.name = " Chinatsu ".to_string();
        let id = gemini_search_for_run(&mut library, None, vec![chinatsu], words(&["close-up of eyes"]), true, "");
        let search = library.searches.iter().find(|s| s.id == id).unwrap().clone();
        let episode = json!({ "episodeId": "e1", "episode": "C:\\ep.mkv", "scenes": [{ "index": 0, "start": 0.0, "end": 2.0 }], "fps": 23.976 });
        let dev = DevSettings { gemini_piece_seconds: Some(298.0), gemini_crf: Some(30), ..DevSettings::default() };
        let left_out = [json!({ "episodeId": "e2", "message": "The episode file is missing." })];
        let request = gemini_request(&search, vec![episode.clone()], true, &left_out, &dev, "free");
        // The keys backend gemini_video.run_gemini_search reads.
        assert_eq!(request["searchId"], json!(id));
        assert_eq!(request["episodes"], json!([episode]));
        assert_eq!(
            request["questions"],
            json!([
                { "kind": "character", "id": "a", "name": "Chinatsu", "images": ["c1.png", "c2.png"] },
                { "kind": "text", "text": "close-up of eyes" }
            ])
        );
        assert_eq!(request["clearShots"], json!(true));
        assert_eq!(request["replayOnly"], json!(false));
        assert_eq!(request["tier"], json!("free"));
        assert_eq!(request["pieceSeconds"], json!(298.0));
        assert_eq!(request["crf"], json!(30));
        assert_eq!(request["leftOut"], json!(left_out));
        // Opening a saved search only replays; without dev values the job uses its defaults.
        let opened = gemini_request(&search, Vec::new(), false, &[], &DevSettings::default(), "paid");
        assert_eq!(opened["replayOnly"], json!(true));
        assert!(opened["pieceSeconds"].is_null() && opened["crf"].is_null());
        assert_eq!(opened["tier"], json!("paid"));
    }

    #[test]
    fn an_on_this_pc_search_never_reuses_a_gemini_search() {
        let mut library = Library::default();
        let cards = vec![card("a", "include", &["a.png"])];
        let gemini = gemini_search_for_run(&mut library, None, cards.clone(), Vec::new(), false, "");
        let local = search_for_run(&mut library, Some(&gemini), cards, "");
        assert_ne!(local, gemini);
        assert!(!library.searches.iter().find(|s| s.id == local).unwrap().is_gemini());
        assert!(library.searches.iter().find(|s| s.id == gemini).unwrap().is_gemini());
    }

    #[test]
    fn scene_list_for_a_job_keeps_index_and_times_only() {
        let payload = json!({
            "fps": 23.976,
            "scenes": [
                { "index": 0, "start": 0.0, "end": 2.5, "source": "x", "label": "Scene 1" },
                { "index": 1, "start": 2.5, "end": 4.0, "source": "x", "label": "Scene 2" }
            ]
        });
        let (scenes, fps) = scenes_for_job(&payload);
        assert_eq!(fps, 23.976);
        assert_eq!(scenes, json!([{ "index": 0, "start": 0.0, "end": 2.5 }, { "index": 1, "start": 2.5, "end": 4.0 }]));
        let (empty, default_fps) = scenes_for_job(&json!({}));
        assert_eq!(empty, json!([]));
        assert_eq!(default_fps, 24.0);
    }

    #[test]
    fn gallery_job_result_gives_the_saved_file_or_a_readable_reason() {
        let done = json!({ "type": "done", "path": "C:\\scan\\gallery-1.json", "heads": 3 });
        assert_eq!(gallery_result(&done, "").unwrap(), PathBuf::from("C:\\scan\\gallery-1.json"));
        let failed = json!({ "type": "error", "message": "Episode file not found: 'x'." });
        assert_eq!(
            gallery_result(&failed, "").unwrap_err(),
            "Could not read the heads of this episode: Episode file not found: 'x'."
        );
        // No final line (the job crashed): the last line of its error output.
        let crashed = gallery_result(&Value::Null, "Traceback\nMemoryError").unwrap_err();
        assert!(crashed.ends_with("MemoryError"), "{crashed}");
        assert!(gallery_result(&json!({ "type": "done" }), "").is_err());
    }

    #[test]
    fn short_message_keeps_the_last_line_only() {
        assert_eq!(short_message("[mkv] junk\n[mkv] more\nC:\\x.mkv: I/O error\n"), "C:\\x.mkv: I/O error");
        assert_eq!(short_message("One line."), "One line.");
        assert_eq!(short_message(&"a".repeat(300)).chars().count(), 220);
    }

    #[test]
    fn damaged_files_are_recognised_from_the_video_tool_output() {
        assert!(looks_damaged("[matroska] File ended prematurely\nC:\\a.mkv: I/O error"));
        assert!(looks_damaged("EBML header parsing failed"));
        assert!(!looks_damaged("CUDA out of memory"));
    }

    #[test]
    fn library_reads_old_or_partial_files() {
        let library: Library = serde_json::from_str(r#"{"episodes":[{"id":"ep-1","path":"C:\\a.mkv"}]}"#).unwrap();
        assert_eq!(library.episodes.len(), 1);
        assert!(!library.episodes[0].ready);
        assert!(library.searches.is_empty());
        // Scanned before the face check existed: it gets the one-time catch-up.
        let old: Library = serde_json::from_str(r#"{"episodes":[{"id":"ep-1","path":"C:\\a.mkv","ready":true,"sceneCount":3}]}"#).unwrap();
        assert!(old.episodes[0].ready && !old.episodes[0].faces_done);
    }

    fn work_name(state: &State) -> Option<String> {
        next_work(state).map(|work| match work {
            Work::Scan(e) => format!("scan {}", e.id),
            Work::Faces(e) => format!("faces {}", e.id),
        })
    }

    #[test]
    fn the_queue_scans_new_episodes_before_checking_faces_and_skips_failed_checks() {
        let mut state = State::default();
        let episode = |id: &str, ready: bool, faces_done: bool| Episode {
            id: id.into(),
            path: format!("C:\\{id}.mkv"),
            ready,
            faces_done,
            ..Episode::default()
        };
        state.library.episodes = vec![episode("old", true, false), episode("done", true, true), episode("new", false, false)];
        assert_eq!(work_name(&state).as_deref(), Some("scan new"));
        state.library.episodes[2].ready = true;
        assert_eq!(work_name(&state).as_deref(), Some("faces old"));
        state.faces_failed.insert("old".into(), "offline".into());
        assert_eq!(work_name(&state).as_deref(), Some("faces new"));
        state.library.episodes[2].faces_done = true;
        assert_eq!(work_name(&state), None);
        state.faces_failed.clear();
        state.paused = true;
        assert_eq!(work_name(&state), None);
        // While the app installs or repairs its parts nothing starts either.
        state.paused = false;
        state.library.episodes[2].faces_done = false;
        assert_eq!(work_name(&state).as_deref(), Some("faces old"));
        state.setup_running = true;
        assert_eq!(work_name(&state), None);
    }

    fn character(id: &str, role: &str, references: &[&str]) -> SearchCharacter {
        SearchCharacter {
            id: id.into(),
            name: format!("Name {id}"),
            role: role.into(),
            references: references.iter().map(|r| r.to_string()).collect(),
        }
    }

    #[test]
    fn active_search_payload_names_each_characters_pictures_in_card_order() {
        let mut state = State::default();
        let characters = vec![character("k", "include", &["C:\\k.png"]), character("m", "exclude", &["C:\\m.png", "C:\\m2.png"])];
        state.library.searches.push(SavedSearch { id: "s1".into(), characters, ..SavedSearch::default() });
        assert_eq!(active_search_payload(&state), Value::Null);
        state.active_search = Some("s1".into());
        assert_eq!(
            active_search_payload(&state),
            json!({ "searchId": "s1", "characters": [
                { "id": "k", "role": "include", "images": ["C:\\k.png"] },
                { "id": "m", "role": "exclude", "images": ["C:\\m.png", "C:\\m2.png"] },
            ] })
        );
        state.active_search = Some("gone".into());
        assert_eq!(active_search_payload(&state), Value::Null);
    }

    #[test]
    fn a_picked_head_is_saved_with_a_record_of_where_it_came_from() {
        let folder = std::env::temp_dir().join(format!("amv-charsearch-head-{}", new_id("t")));
        let head: PickedHead = serde_json::from_value(json!({
            "still": "C:\\cache\\fp\\frames-abc\\clip_1.jpg", "frame": 1, "cutout": 2, "cropBox": [3, 4, 50, 60]
        }))
        .unwrap();
        let picture = save_head_reference(&folder, b"png bytes", &head).unwrap();
        let name = picture.file_name().unwrap().to_string_lossy().to_string();
        assert!(name.starts_with("head-") && name.ends_with(".png"));
        assert_eq!(fs::read(&picture).unwrap(), b"png bytes");
        let stem = picture.file_stem().unwrap().to_string_lossy().to_string();
        let record: Value = serde_json::from_str(&fs::read_to_string(folder.join(format!("{stem}.head.json"))).unwrap()).unwrap();
        // The names the search job reads (pipeline.read_head_record).
        assert_eq!(record, json!({ "still": "C:\\cache\\fp\\frames-abc\\clip_1.jpg", "frame": 1, "cutout": 2, "cropBox": [3, 4, 50, 60] }));
        assert!(save_head_reference(&folder, b"", &head).is_err());
        let no_box = PickedHead { crop_box: vec![1, 2], ..head };
        assert!(save_head_reference(&folder, b"x", &no_box).is_err());
        let _ = fs::remove_dir_all(&folder);
    }

    #[test]
    fn an_old_saved_search_becomes_one_included_character() {
        let mut library: Library = serde_json::from_value(json!({
            "searches": [
                { "id": "s-old", "name": "Search 1", "references": ["C:\\a.png", "C:\\b.png"], "createdAt": 5, "excludedEpisodes": ["ep-x"] },
                { "id": "s-new", "name": "Pair", "characters": [{ "id": "c", "name": "Kaguya", "role": "odd", "references": ["C:\\k.png"] }] }
            ]
        }))
        .unwrap();
        assert!(upgrade_searches(&mut library));
        let old = &library.searches[0];
        assert_eq!(old.characters, vec![SearchCharacter {
            id: "s-old-c1".into(),
            name: "Character 1".into(),
            role: "include".into(),
            references: vec!["C:\\a.png".into(), "C:\\b.png".into()],
        }]);
        assert!(old.references.is_empty());
        assert_eq!((old.name.as_str(), old.created_at, old.excluded_episodes.clone()), ("Search 1", 5, vec!["ep-x".to_string()]));
        assert_eq!(library.searches[1].characters[0].role, "include"); // an unknown role reads as include
        // Saved again, the old field is gone and a second read changes nothing.
        let text = serde_json::to_string(&library).unwrap();
        let saved: Value = serde_json::from_str(&text).unwrap();
        assert!(saved["searches"][0].get("references").is_none());
        assert_eq!(saved["searches"][0]["characters"][0]["references"], json!(["C:\\a.png", "C:\\b.png"]));
        let mut again: Library = serde_json::from_str(&text).unwrap();
        assert!(!upgrade_searches(&mut again));
        assert_eq!(again.searches[0].characters.len(), 1);
    }

    #[test]
    fn a_scan_cut_off_by_a_close_or_power_cut_reads_back_as_interrupted() {
        let dir = scratch("interrupted");
        let mut library = library_with(&["ep-1", "ep-2"]);
        library.episodes[1].ready = true;
        // ep-1's scan starts; nothing ends it (the app is closed).
        assert!(!mark_running(&mut library, "ep-1", "scan"));
        save_library_in(&dir, &library).unwrap();
        let (after, _) = load_library_in(&dir);
        let live = live_after_restart(&after.episodes[0]);
        assert_eq!((live.stage.as_str(), live.interrupted), ("waiting", true));
        let quiet = live_after_restart(&after.episodes[1]);
        assert_eq!((quiet.stage.as_str(), quiet.interrupted), ("ready", false));
        // Next time it starts, the run knows it resumes cut-off work, and the
        // queue still picks the episode up.
        let mut again = after.clone();
        assert!(mark_running(&mut again, "ep-1", "scan"));
        let mut state = State::default();
        state.library = after;
        state.live.insert("ep-1".into(), live);
        assert_eq!(work_name(&state).as_deref(), Some("scan ep-1"));
        // An old list without the field reads as not running.
        let old: Library = serde_json::from_str(r#"{"episodes":[{"id":"ep-1","path":"C:\\a.mkv"}]}"#).unwrap();
        assert!(!live_after_restart(&old.episodes[0]).interrupted);
        fs::remove_dir_all(&dir).unwrap();
    }

    fn relay(lines: &[Value], current_until: usize) -> (bool, Vec<String>) {
        let seen = std::cell::Cell::new(0usize);
        let is_current = || {
            seen.set(seen.get() + 1);
            seen.get() <= current_until
        };
        let mut events = Vec::new();
        let finished = relay_search_lines(lines.iter().map(|v| v.to_string()), &is_current, &mut |event| {
            events.push(match event {
                SearchEvent::Log(_) => "log".to_string(),
                SearchEvent::Line(value) => format!("line {}", value["type"].as_str().unwrap_or("")),
                SearchEvent::Refused => "refused".to_string(),
                SearchEvent::Failed(message) => format!("failed {message}"),
            })
        });
        (finished, events)
    }

    #[test]
    fn a_replaced_search_run_goes_silent_so_its_end_never_reaches_the_new_run() {
        let clip = json!({ "type": "clip", "searchId": "s1" });
        let done = json!({ "type": "done", "searchId": "s1" });
        // A normal run: every line goes to the page (log lines to the app log) and it ends by itself.
        let (finished, events) = relay(&[json!({ "type": "log" }), clip.clone(), clip.clone(), done.clone()], usize::MAX);
        assert!(finished);
        assert_eq!(events, ["log", "line clip", "line clip", "line done"]);
        // The user pressed Search again after one scene; the old run was stuck,
        // then printed "cancelled": nothing after the restart is passed on.
        let (finished, events) = relay(&[clip.clone(), clip.clone(), json!({ "type": "cancelled", "searchId": "s1" })], 1);
        assert!(finished);
        assert_eq!(events, ["line clip"]);
        // The old run was killed without a word: it did not finish, and the
        // caller only reports "stopped without a result" while it is current.
        let (finished, events) = relay(&[clip.clone()], 0);
        assert!(!finished && events.is_empty());
        // A refused picture: kept with its reason, and the scan stops scoring it.
        let refused = json!({ "type": "search-error", "searchId": "s1", "code": "no-character-in-reference", "message": "No character found in this image." });
        let (finished, events) = relay(&[refused], usize::MAX);
        assert!(finished);
        assert_eq!(events, ["refused", "failed No character found in this image.", "line search-error"]);
    }

    #[test]
    fn a_removed_episodes_scan_is_offered_with_its_size_unless_another_episode_uses_it() {
        let root = scratch("scans");
        let fingerprint = "ab12".repeat(16);
        let folder = root.join(&fingerprint).join("frames-x");
        fs::create_dir_all(&folder).unwrap();
        fs::write(folder.join("a_1.jpg"), vec![1u8; 1000]).unwrap();
        fs::write(folder.join("a.json"), vec![2u8; 24]).unwrap();
        let removed = Episode { id: "ep-1".into(), path: r"C:\gone\Show - 09.mkv".into(), fingerprint: Some(fingerprint.clone()), ..Episode::default() };
        let library = library_with(&["ep-2"]);
        let offer = removed_scan_offer(&root, &library, &removed, Some(fingerprint.clone())).unwrap();
        assert_eq!((offer.name.as_str(), offer.bytes), ("Show - 09.mkv", 1024));
        assert_eq!(offer.fingerprint, fingerprint);
        // A copy of the same file is still in the list: its scan is not offered.
        let mut shared = library.clone();
        shared.episodes[0].fingerprint = Some(fingerprint.clone());
        assert!(removed_scan_offer(&root, &shared, &removed, Some(fingerprint.clone())).is_none());
        // Nothing saved, or no fingerprint: nothing to offer.
        assert!(removed_scan_offer(&root, &library, &removed, Some("cd34".repeat(16))).is_none());
        assert!(removed_scan_offer(&root, &library, &removed, None).is_none());
        // Only a plain fingerprint names a folder, never a path.
        assert!(scan_folder_in(&root, r"..\..\Windows").is_none());
        assert!(scan_folder_in(&root, "").is_none());
        assert_eq!(scan_folder_in(&root, &fingerprint), Some(root.join(&fingerprint)));
        assert!(remove_folder(&root.join(&fingerprint)).is_ok());
        assert!(!root.join(&fingerprint).exists());
        assert!(remove_folder(&root.join("never-there")).is_ok());
        fs::remove_dir_all(&root).unwrap();
    }

    static TEST_JOB_PID: OnceLock<Mutex<Option<u32>>> = OnceLock::new();

    /// The head gallery's 2-minute limit, at a test-sized limit: a job that
    /// never ends is killed and reported as timed out, quickly; a job that
    /// answers in time gives its final line and is not.
    #[cfg(windows)]
    #[test]
    fn a_short_job_past_its_time_limit_is_stopped_and_reported() {
        let mut stuck = cmd("ping");
        stuck.args(["-n", "60", "127.0.0.1"]); // about a minute, printing lines that are not JSON
        let started = std::time::Instant::now();
        let end = run_short_job(stuck, Duration::from_millis(800), &TEST_JOB_PID).unwrap();
        assert!(end.timed_out);
        assert_eq!(end.final_line, Value::Null);
        assert!(started.elapsed() < Duration::from_secs(10), "took {:?}", started.elapsed());
        assert_eq!(TEST_JOB_PID.get().and_then(|m| *m.lock().unwrap()), None);

        let folder = scratch("short-job");
        let output = folder.join("out.txt");
        fs::write(&output, "{\"type\":\"progress\"}\r\n{\"type\":\"done\",\"path\":\"C:\\\\scan\\\\gallery-1.json\"}\r\n").unwrap();
        let mut quick = cmd("cmd");
        quick.arg("/C").arg("type").arg(&output);
        let end = run_short_job(quick, Duration::from_secs(30), &TEST_JOB_PID).unwrap();
        assert!(!end.timed_out);
        assert_eq!(gallery_result(&end.final_line, &end.tail).unwrap(), PathBuf::from("C:\\scan\\gallery-1.json"));
        fs::remove_dir_all(&folder).unwrap();
        assert_eq!(GALLERY_TIMEOUT, Duration::from_secs(120));
    }

    #[test]
    fn scene_detection_is_below_normal_priority_on_the_processor_only() {
        assert!(!detection_below_normal("gpu"));
        assert!(detection_below_normal("cpu"));
    }

    #[test]
    fn pause_is_remembered_and_half_written_files_are_cleaned_up() {
        let dir = scratch("pause");
        let mut library = library_with(&["ep-1"]);
        library.paused = true;
        save_library_in(&dir, &library).unwrap();
        assert!(load_library_in(&dir).0.paused);
        // Lists saved before Pause was remembered read as not paused.
        let old: Library = serde_json::from_str(r#"{"episodes":[]}"#).unwrap();
        assert!(!old.paused);

        fs::create_dir_all(dir.join("jobs")).unwrap();
        fs::create_dir_all(dir.join("references")).unwrap();
        let stale = [dir.join("jobs").join("scan-ep-1.json.tmp"), dir.join("references").join("head-1.png.tmp")];
        let fresh = dir.join("references").join("head-2.png.tmp"); // a save that may be going on now
        let keep = dir.join("references").join("head-3.png");
        for path in stale.iter().chain([&fresh, &keep]) {
            fs::write(path, b"half").unwrap();
        }
        let an_hour_ago = SystemTime::now() - Duration::from_secs(3600);
        for path in stale.iter().chain([&keep]) {
            fs::File::options().write(true).open(path).unwrap().set_modified(an_hour_ago).unwrap();
        }
        assert_eq!(remove_leftover_tmp_files(&dir), 2);
        assert!(stale.iter().all(|p| !p.exists()) && fresh.exists() && keep.exists());
        assert!(dir.join("library.json").exists());
        fs::remove_dir_all(&dir).unwrap();
    }

    fn library_with(episodes: &[&str]) -> Library {
        Library {
            episodes: episodes.iter().map(|id| Episode { id: id.to_string(), path: format!("C:\\{id}.mkv"), ..Episode::default() }).collect(),
            searches: vec![SavedSearch { id: "s1".into(), name: "Kaguya".into(), ..SavedSearch::default() }],
            ..Library::default()
        }
    }

    fn ids(library: &Library) -> Vec<String> {
        library.episodes.iter().map(|e| e.id.clone()).collect()
    }

    /// What a power cut can leave in a file that was being written.
    fn damage(path: &Path, how: &str) {
        let data = fs::read(path).unwrap();
        let damaged = match how {
            "empty" => Vec::new(),
            "cut" => data[..data.len() / 2].to_vec(),
            _ => vec![0u8; data.len()],
        };
        fs::write(path, damaged).unwrap();
    }

    #[test]
    fn the_saved_list_keeps_a_last_good_copy_and_recovers_from_a_damaged_file() {
        for how in ["empty", "cut", "zeroed"] {
            let dir = scratch(&format!("library-{how}"));
            let file = dir.join("library.json");
            assert_eq!(load_library_in(&dir).0.episodes.len(), 0); // first run: nothing, no notice
            assert!(load_library_in(&dir).1.is_none());
            save_library_in(&dir, &library_with(&["ep-1"])).unwrap();
            save_library_in(&dir, &library_with(&["ep-1", "ep-2"])).unwrap();
            // The copy is the list before the last save.
            assert_eq!(ids(&read_library(&with_suffix(&file, ".bak")).unwrap()), ["ep-1"]);
            assert_eq!(ids(&read_library(&file).unwrap()), ["ep-1", "ep-2"]);

            let original = fs::read(&file).unwrap();
            damage(&file, how);
            let damaged_bytes = fs::read(&file).unwrap();
            let (library, notice) = load_library_in(&dir);
            assert_eq!(ids(&library), ["ep-1"], "{how}: restored from the last good copy");
            assert_eq!(library.searches.len(), 1);
            assert!(notice.unwrap().contains("restored from the last good copy"));
            // The restored list is saved again, and the damaged file is kept aside, untouched.
            assert_eq!(ids(&read_library(&file).unwrap()), ["ep-1"]);
            let aside: Vec<PathBuf> = fs::read_dir(&dir)
                .unwrap()
                .flatten()
                .map(|e| e.path())
                .filter(|p| p.file_name().unwrap().to_string_lossy().starts_with("library.damaged-"))
                .collect();
            assert_eq!(aside.len(), 1);
            assert_eq!(fs::read(&aside[0]).unwrap(), damaged_bytes);
            assert_ne!(damaged_bytes, original);
            fs::remove_dir_all(&dir).unwrap();
        }
    }

    #[test]
    fn gemini_searches_survive_a_save_by_a_build_that_does_not_know_them() {
        let dir = scratch("library-older-build");
        let file = dir.join("library.json");
        let gemini = |id: &str, words: &str| SavedSearch {
            id: id.into(),
            name: words.into(),
            route: GEMINI_ROUTE.into(),
            queries: vec![words.into()],
            clear_shots: true,
            excluded_episodes: vec!["ep-2".into()],
            ..SavedSearch::default()
        };
        let mut library = library_with(&["ep-1", "ep-2"]);
        library.searches.extend([gemini("g1", "close-up of eyes"), gemini("g2", "a sunset")]);
        save_library_in(&dir, &library).unwrap();

        // The other build drops the fields it does not know, fails to run one
        // of the searches and deletes the other.
        let mut value: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        let searches = value["searches"].as_array_mut().unwrap();
        searches.retain(|s| s["id"] != "g2");
        for search in searches.iter_mut() {
            let search = search.as_object_mut().unwrap();
            for field in ["route", "queries", "clearShots"] {
                search.remove(field);
            }
        }
        searches[1]["error"] = json!("Add a picture of the character first.");
        fs::write(&file, serde_json::to_vec(&value).unwrap()).unwrap();

        let (mut library, _) = load_library_in(&dir);
        assert_eq!(restore_gemini_searches(&dir, &mut library), 1);
        assert_eq!(library.searches.len(), 2, "the deleted search stays deleted");
        assert!(!library.searches[0].is_gemini(), "an On this PC search stays one");
        let back = &library.searches[1];
        assert!(back.is_gemini() && back.clear_shots && back.error.is_none());
        assert_eq!(back.queries, ["close-up of eyes"]);
        assert_eq!(back.excluded_episodes, ["ep-2"]);
        // Nothing left to restore, and the deleted one leaves the copy too.
        assert_eq!(restore_gemini_searches(&dir, &mut library), 0);
        save_library_in(&dir, &library).unwrap();
        assert_eq!(read_gemini_searches(&dir).keys().collect::<Vec<_>>(), ["g1"]);
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_save_cut_off_before_its_rename_loses_nothing() {
        let dir = scratch("library-rename");
        let file = dir.join("library.json");
        save_library_in(&dir, &library_with(&["ep-1"])).unwrap();
        save_library_in(&dir, &library_with(&["ep-1", "ep-2"])).unwrap();
        // Cut between "keep the old list as the copy" and "rename the new one in".
        fs::rename(&file, with_suffix(&file, ".bak")).unwrap();
        fs::write(with_suffix(&file, ".tmp"), serde_json::to_string(&library_with(&["ep-1", "ep-2", "ep-3"])).unwrap()).unwrap();
        let (library, notice) = load_library_in(&dir);
        assert_eq!(ids(&library), ["ep-1", "ep-2", "ep-3"]);
        assert!(notice.is_none());
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_damaged_list_with_no_good_copy_starts_empty_but_is_never_overwritten() {
        let dir = scratch("library-lost");
        let file = dir.join("library.json");
        fs::write(&file, b"{\"episodes\":[{\"id\":\"ep-1\",\"pa").unwrap();
        let (library, notice) = load_library_in(&dir);
        assert!(library.episodes.is_empty());
        let notice = notice.unwrap();
        assert!(notice.contains("could not be read") && notice.contains("library.damaged-"), "{notice}");
        save_library_in(&dir, &library_with(&["ep-9"])).unwrap();
        let kept = fs::read_dir(&dir).unwrap().flatten().any(|e| {
            e.file_name().to_string_lossy().starts_with("library.damaged-")
                && fs::read(e.path()).unwrap() == b"{\"episodes\":[{\"id\":\"ep-1\",\"pa"
        });
        assert!(kept, "the damaged list must survive the next save");
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_failed_search_stays_in_the_list_with_its_reason_and_is_fixed_in_place() {
        let mut library = Library::default();
        let first = vec![character("k", "include", &["C:\\back-of-head.png"])];
        let id = search_for_run(&mut library, None, first.clone(), "Kaguya");
        assert!(set_search_error(&mut library, &id, Some("No character found in this image.".into())));
        // Saved and read back (a restart): still there, with the reason.
        let text = serde_json::to_string(&library).unwrap();
        let mut again: Library = serde_json::from_str(&text).unwrap();
        assert_eq!(again.searches.len(), 1);
        assert_eq!(again.searches[0].error.as_deref(), Some("No character found in this image."));
        // The user swaps the refused picture and presses Search: the same
        // entry is run again, no second copy.
        let fixed = vec![character("k", "include", &["C:\\face.png"])];
        assert_eq!(search_for_run(&mut again, Some(&id), fixed.clone(), "Kaguya 2"), id);
        assert_eq!(again.searches.len(), 1);
        assert_eq!((again.searches[0].name.as_str(), again.searches[0].characters.clone()), ("Kaguya 2", fixed));
        assert!(set_search_error(&mut again, &id, None));
        assert!(!set_search_error(&mut again, &id, None));
        assert!(serde_json::to_value(&again).unwrap()["searches"][0].get("error").is_none());
        // A search that did not fail keeps its pictures: changed pictures make a new one.
        let other = search_for_run(&mut again, Some(&id), vec![character("m", "include", &["C:\\m.png"])], "");
        assert_ne!(other, id);
        assert_eq!(again.searches.len(), 2);
        assert_eq!(again.searches[0].name, "Search 2");
    }

    #[test]
    fn a_search_needs_pictures_on_every_card_and_one_included_character() {
        assert!(check_characters(&[]).is_err());
        assert!(check_characters(&[character("k", "include", &["a"])]).is_ok());
        assert!(check_characters(&[character("k", "include", &["a"]), character("m", "exclude", &["b"])]).is_ok());
        let empty = check_characters(&[character("k", "include", &["a"]), character("m", "include", &[])]).unwrap_err();
        assert!(empty.contains("Name m has no picture yet"));
        assert!(check_characters(&[character("m", "exclude", &["b"])]).unwrap_err().contains("Include"));
        let ten = ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"];
        assert!(check_characters(&[character("k", "include", &ten)]).is_ok());
        let eleven = ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k"];
        assert!(check_characters(&[character("k", "include", &eleven)]).is_err());
        let cast: Vec<SearchCharacter> = (0..10).map(|n| character(&n.to_string(), "include", &["a"])).collect();
        assert!(check_characters(&cast).is_ok());
        let too_many: Vec<SearchCharacter> = (0..11).map(|n| character(&n.to_string(), "include", &["a"])).collect();
        assert!(check_characters(&too_many).is_err());
        // Renaming or switching roles keeps the search; changing a picture does not.
        let a = vec![character("k", "include", &["a"]), character("m", "include", &["b"])];
        let mut renamed = a.clone();
        renamed[1].role = "exclude".into();
        renamed[1].name = "Miyuki".into();
        assert!(same_pictures(&a, &renamed));
        let mut swapped = a.clone();
        swapped.swap(0, 1);
        assert!(!same_pictures(&a, &swapped));
    }

    #[test]
    fn saved_short_paths_become_full_paths_and_ids_stay() {
        let long = r"D:\Anime\Show Name Season 2 - 09.mkv";
        let mut library: Library = serde_json::from_value(json!({
            "episodes": [
                { "id": "ep-short", "path": r"D:\Anime\SHOWNA~1.MKV", "ready": true },
                { "id": "ep-other", "path": r"C:\b.mkv" },
                { "id": "ep-copy", "path": long }
            ],
            "searches": [{ "id": "s1", "excludedEpisodes": ["ep-copy", "ep-other"] }]
        }))
        .unwrap();
        let full = |path: &str| if path.contains('~') { long.to_string() } else { path.to_string() };
        assert!(upgrade_episode_paths(&mut library, full));
        let paths: Vec<(&str, &str)> = library.episodes.iter().map(|e| (e.id.as_str(), e.path.as_str())).collect();
        // The short entry keeps its id (saved scans and searches point at it);
        // the later entry for the same file is dropped, and so is its exclusion.
        assert_eq!(paths, vec![("ep-short", long), ("ep-other", r"C:\b.mkv")]);
        assert!(library.episodes[0].ready);
        assert_eq!(library.searches[0].excluded_episodes, vec!["ep-other".to_string()]);
        // Already full: nothing to save.
        assert!(!upgrade_episode_paths(&mut library, full));
    }

    #[test]
    fn short_paths_are_only_used_for_tools_when_the_real_path_is_too_long() {
        assert_eq!(tool_path(r"C:\a.mkv"), r"C:\a.mkv");
        assert_eq!(full_path(r"C:\no such folder\a.mkv"), r"C:\no such folder\a.mkv");
    }

    /// Real Windows round trip on a file whose path is over 260 characters,
    /// made inside the build folder and removed afterwards.
    #[cfg(windows)]
    #[test]
    fn a_path_over_260_characters_round_trips_through_windows() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("target").join("charsearch-long-path-test");
        let _ = fs::remove_dir_all(&root);
        let folder = root.join("a".repeat(120)).join("b".repeat(120));
        fs::create_dir_all(&folder).unwrap();
        let file = folder.join("Kaguya Sama - Love Is War Season 2 - 09.mkv");
        fs::write(&file, b"x").unwrap();
        let long = file.to_string_lossy().to_string();
        assert!(long.encode_utf16().count() > CLASSIC_MAX_PATH);

        let short = tool_path(&long);
        assert!(Path::new(&short).is_file());
        if short != long {
            // Short names are on for this drive: the tool gets a classic-length
            // name, and turning it back gives the real path.
            assert!(short.encode_utf16().count() <= CLASSIC_MAX_PATH);
            assert!(short.contains('~'));
            assert_eq!(full_path(&short), long);
        }
        assert_eq!(full_path(&long), long);
        fs::remove_dir_all(&root).unwrap();
    }

    /// A video-sized file (bigger than the three 64 KB samples the content
    /// fingerprint reads), with one byte in the middle that can be changed.
    fn fake_episode(path: &Path, middle: u8) {
        let mut bytes: Vec<u8> = (0..400_000u32).map(|i| (i % 251) as u8).collect();
        bytes[200_000] = middle;
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, bytes).unwrap();
    }

    fn scratch(tag: &str) -> PathBuf {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("target")
            .join(format!("charsearch-scene-reuse-{tag}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).unwrap();
        root
    }

    #[test]
    fn scene_splitter_saved_list_is_reused_for_the_same_content_and_mode_only() {
        let root = scratch("key");
        let app_data = root.join("app data");
        let original = root.join("downloads").join("Episode 01.mkv");
        let renamed_copy = root.join("library").join("Show - 01 (renamed).mkv");
        let other_episode = root.join("downloads").join("Episode 02.mkv");
        fake_episode(&original, 1);
        fake_episode(&renamed_copy, 1);
        fake_episode(&other_episode, 2); // same size, one byte different

        // What Scene Splitter saves after detecting the original in GPU mode.
        let input = original.to_string_lossy().to_string();
        let payload = json!({
            "type": "done", "mode": "gpu", "input": &input, "sceneCount": 2, "fps": 23.976,
            "scenes": [{ "index": 0, "start": 0.0, "end": 4.2 }, { "index": 1, "start": 4.2, "end": 9.0 }],
        });
        try_persist_scene_cache(&app_data, &payload);

        let found = saved_scene_list_in(&app_data, &input, "gpu").expect("same file, same mode");
        assert_eq!(found["sceneCount"], 2);
        // Keyed by content, not path: a renamed copy finds it too.
        assert!(saved_scene_list_in(&app_data, &renamed_copy.to_string_lossy(), "gpu").is_some());
        // Processor and graphics card detect differently, so never across modes.
        assert!(saved_scene_list_in(&app_data, &input, "cpu").is_none());
        // Different bytes of the same size: a different episode.
        assert!(saved_scene_list_in(&app_data, &other_episode.to_string_lossy(), "gpu").is_none());
        // A missing file has no key.
        assert!(saved_scene_list_in(&app_data, &root.join("gone.mkv").to_string_lossy(), "gpu").is_none());
        fs::remove_dir_all(&root).unwrap();
    }

    fn new_episode(id: &str, path: &str) -> Episode {
        Episode { id: id.into(), path: path.into(), ..Episode::default() }
    }

    /// A queue on the Gemini route with one scanned episode (faces not
    /// checked) and two new ones.
    fn gemini_queue() -> State {
        let mut state = State { gemini_route: true, ..State::default() };
        let scanned = Episode { ready: true, scene_count: Some(300), ..new_episode("scanned", r"C:\0.mkv") };
        state.library.episodes = vec![scanned, new_episode("one", r"C:\1.mkv"), new_episode("two", r"C:\2.mkv")];
        state
    }

    #[test]
    fn the_gemini_route_queues_scenes_only() {
        let mut state = gemini_queue();
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
        // Its scenes are found: no character scan, and the next episode is up.
        assert!(!scenes_known(&mut state, "one", "gpu", 407, true));
        assert!(!state.library.episodes[1].ready);
        assert_eq!(work_name(&state).as_deref(), Some("scan two"));
        assert!(!scenes_known(&mut state, "two", "gpu", 12, true));
        // No face check for the scanned episode either.
        assert_eq!(work_name(&state), None);
        // A list that could not be saved is never taken as found.
        state.library.episodes.push(new_episode("three", r"C:\3.mkv"));
        assert!(!scenes_known(&mut state, "three", "gpu", 9, false));
        assert_eq!(work_name(&state).as_deref(), Some("scan three"));
    }

    #[test]
    fn choosing_on_this_pc_gives_scenes_only_episodes_the_rest_of_the_scan() {
        let mut state = gemini_queue();
        scenes_known(&mut state, "one", "gpu", 407, true);
        // Episode two is finding its scenes when the route changes: it goes on.
        state.scanning = Some("two".into());
        assert!(!switch_route(&mut state, false));
        assert!(scenes_known(&mut state, "two", "gpu", 12, true), "the scan goes on past the scenes");
        state.scanning = None;
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
        for episode in &mut state.library.episodes {
            episode.ready = true;
        }
        assert_eq!(work_name(&state).as_deref(), Some("faces scanned"));
    }

    #[test]
    fn choosing_gemini_stops_the_local_steps_and_keeps_the_scenes() {
        let mut state = gemini_queue();
        state.gemini_route = false;
        // Still finding scenes: both routes need them, nothing is stopped.
        state.scanning = Some("one".into());
        assert!(!switch_route(&mut state, true));
        switch_route(&mut state, false);
        // In the character scan: stopped, and it counts as ready for Gemini.
        assert!(scenes_known(&mut state, "one", "cpu", 407, true));
        assert!(switch_route(&mut state, true));
        assert!(!switch_route(&mut state, true), "stopped once");
        state.scanning = None;
        assert_eq!(work_name(&state).as_deref(), Some("scan two"));
        // A character scan that failed does not hold an episode back from
        // Gemini, and is tried again on this PC.
        switch_route(&mut state, false);
        state.live.insert("one".into(), Live { error: Some("offline".into()), ..Live::stage("error") });
        assert!(!needs_scan(&state, &state.library.episodes[1]));
        switch_route(&mut state, true);
        assert_eq!(state.live["one"].stage, "waiting");
        switch_route(&mut state, false);
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
    }

    #[test]
    fn a_scenes_only_episode_is_saved_as_not_scanned_for_older_versions() {
        let mut state = gemini_queue();
        scenes_known(&mut state, "one", "gpu", 407, true);
        let counts: Vec<_> = state.library.episodes.iter().map(|e| scenes_found(&state, e)).collect();
        assert_eq!(counts, [Some(300), Some(407), None]);
        let plain = serde_json::to_value(new_episode("x", "x")).unwrap();
        let saved = serde_json::to_value(&state.library.episodes[1]).unwrap();
        assert_eq!(saved["ready"], false);
        assert_eq!(saved["sceneMode"], "gpu");
        let keys = |value: &Value| value.as_object().unwrap().keys().cloned().collect::<Vec<_>>();
        assert_eq!(keys(&saved), keys(&plain), "no new saved fields");
        // Scanned episodes keep everything they had.
        assert!(state.library.episodes[0].ready && state.library.episodes[0].scene_count == Some(300));
    }

    #[test]
    fn a_scenes_only_episode_is_searched_by_gemini_and_its_scenes_are_reused_by_the_scan() {
        let root = scratch("scenes-only");
        let app_data = root.join("app data");
        let found = root.join("Show - 01.mkv");
        let waiting = root.join("Show - 02.mkv");
        fake_episode(&found, 1);
        fake_episode(&waiting, 2);
        let input = found.to_string_lossy().to_string();
        try_persist_scene_cache(
            &app_data,
            &json!({
                "type": "done", "mode": "gpu", "input": &input, "fps": 23.976,
                "scenes": [{ "index": 0, "start": 0.0, "end": 4.2 }, { "index": 1, "start": 4.2, "end": 9.0 }],
            }),
        );
        let mut state = State { gemini_route: true, ..State::default() };
        state.library.episodes = vec![new_episode("one", &input), new_episode("two", &waiting.to_string_lossy())];
        scenes_known(&mut state, "one", "gpu", 2, true);

        let sorted = gemini_items(&app_data, &state.library.episodes, "gpu", &state.scenes);
        assert_eq!(sorted.items.len(), 1);
        assert_eq!(sorted.items[0]["episodeId"], "one");
        assert_eq!(sorted.items[0]["scenes"][1], json!({ "index": 1, "start": 4.2, "end": 9.0 }));
        assert!(sorted.gone.is_empty(), "an episode still waiting for its scenes is not lost");
        assert!(sorted.left_out.is_empty());

        // On this PC: the scan starts from the same list, also after the
        // engine setting changed in between.
        for clip_mode in ["gpu", "cpu"] {
            let (mode, payload) = episode_scene_list_in(&app_data, &state.library.episodes[0], clip_mode).unwrap();
            assert_eq!((mode.as_str(), scene_total(&payload)), ("gpu", 2));
        }
        assert!(episode_scene_list_in(&app_data, &state.library.episodes[1], "gpu").is_none());

        // The saved list was deleted: the episode goes back to the queue.
        fs::remove_dir_all(&app_data).unwrap();
        let sorted = gemini_items(&app_data, &state.library.episodes, "gpu", &state.scenes);
        assert!(sorted.items.is_empty() && sorted.left_out.is_empty());
        assert_eq!(sorted.gone, ["one"]);

        // The episode file itself is gone: left out with the reason, not
        // "waiting for its scenes" for ever.
        fs::remove_file(&found).unwrap();
        let sorted = gemini_items(&app_data, &state.library.episodes, "gpu", &state.scenes);
        assert!(sorted.items.is_empty() && sorted.gone.is_empty());
        assert_eq!(
            sorted.left_out,
            [json!({ "episodeId": "one", "message": "The episode file is missing. Was it moved or renamed?" })]
        );

        forget_scenes(&mut state, "one");
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
        fs::remove_dir_all(&root).unwrap();
    }

    /// What a job was told on its stdin.
    #[derive(Clone, Default)]
    struct Pipe(Arc<Mutex<Vec<u8>>>);

    impl Pipe {
        fn told(&self) -> Vec<String> {
            String::from_utf8(self.0.lock().unwrap().clone()).unwrap().lines().map(str::to_string).collect()
        }
    }

    impl Write for Pipe {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(bytes);
            Ok(bytes.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    /// The pipe of a process that has ended.
    struct BrokenPipe;

    impl Write for BrokenPipe {
        fn write(&mut self, _: &[u8]) -> std::io::Result<usize> {
            Err(std::io::ErrorKind::BrokenPipe.into())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    /// The Gemini search "g" runs over the episodes "one" and "two" (scenes
    /// known) and is shown. "other" is a second saved Gemini search, "l" an On
    /// this PC one.
    fn asking() -> (State, Pipe) {
        let mut state = State { gemini_route: true, ..State::default() };
        for id in ["one", "two"] {
            state.library.episodes.push(new_episode(id, &format!(r"C:\{id}.mkv")));
            state.scenes.insert(id.into(), 40);
        }
        for (id, route) in [("g", GEMINI_ROUTE), ("other", GEMINI_ROUTE), ("l", "")] {
            state.library.searches.push(SavedSearch { id: id.into(), route: route.into(), ..SavedSearch::default() });
        }
        press(&mut state, "g", &["one", "two"]);
        let handed = run(&mut state, "g");
        assert_eq!(handed, ["one", "two"]);
        let pipe = Pipe::default();
        state.gemini.attach(Some(Box::new(pipe.clone())));
        (state, pipe)
    }

    /// The user presses Search with these episodes ticked.
    fn press(state: &mut State, search_id: &str, ticked: &[&str]) {
        let ticked: Vec<String> = ticked.iter().map(|id| id.to_string()).collect();
        let ticked = check_ticked(&state.library, &ticked).unwrap();
        set_ticked(&mut state.library, search_id, &ticked);
        arm_gemini(state, search_id, ticked);
        state.active_search = Some(search_id.into());
        state.gemini_route = true;
    }

    /// The Gemini run that may ask Google starts, by the same steps as
    /// `start_gemini_job`. Returns the episodes its job is handed: nothing
    /// else can be sent. Empty when it did not start or had nothing to do.
    fn run(state: &mut State, search_id: &str) -> Vec<String> {
        let Some(run) = begin_gemini_run(state, search_id, true, false) else { return Vec::new() };
        let known = |e: &&Episode| e.ready || state.scenes.contains_key(&e.id);
        let mut items: Vec<Value> = run.episodes.iter().filter(known).map(|e| json!({ "episodeId": e.id })).collect();
        assert!(hand_over(state, search_id, true, run.generation, &mut items, &[]));
        items.iter().map(|item| item["episodeId"].as_str().unwrap().to_string()).collect()
    }

    /// The Gemini job ends, and another run follows when one is due. Returns
    /// the episodes that run is handed.
    fn run_ends(state: &mut State) -> Vec<String> {
        let (id, generation) = (state.gemini.running.clone().unwrap(), state.gemini.generation);
        state.gemini.end(generation);
        if after_gemini_run(state, &id, generation) { run(state, &id) } else { Vec::new() }
    }

    fn add(state: &mut State, id: &str) {
        add_episode(state, id.into(), format!(r"C:\{id}.mkv"));
    }

    /// The scan queue found this episode's scenes. Returns the episodes a run
    /// started for it is handed.
    fn scenes_arrive(state: &mut State, id: &str) -> Vec<String> {
        note_scenes(state, id, "gpu", 12);
        match take_in_episode(state, id) {
            Some(search_id) => run(state, &search_id),
            None => Vec::new(),
        }
    }

    fn ticked_in(state: &State, search_id: &str, episode_id: &str) -> bool {
        !state.search(search_id).unwrap().excluded_episodes.iter().any(|id| id == episode_id)
    }

    const NOTHING: [&str; 0] = [];

    #[test]
    fn an_episode_added_on_this_pc_after_a_finished_gemini_search_is_never_sent() {
        let (mut state, _) = asking();
        assert_eq!(run_ends(&mut state), NOTHING);
        assert!(!switch_route(&mut state, false));
        assert_eq!(state.active_search.as_deref(), Some("g"), "the finished search is still shown");
        add(&mut state, "new");
        assert_eq!(scenes_arrive(&mut state, "new"), NOTHING);
        assert_eq!(run(&mut state, "g"), NOTHING, "nor by a run started any other way");
        // Back on Gemini it is still not sent, until Search is pressed with it ticked.
        switch_route(&mut state, true);
        assert_eq!(scenes_arrive(&mut state, "new"), NOTHING);
        assert!(ticked_in(&state, "g", "new"), "the next press offers it");
        press(&mut state, "g", &["one", "two", "new"]);
        assert_eq!(run(&mut state, "g"), ["one", "two", "new"]);
    }

    #[test]
    fn an_episode_added_on_this_pc_while_gemini_runs_is_never_sent() {
        let (mut state, pipe) = asking();
        assert!(!switch_route(&mut state, false));
        add(&mut state, "new");
        assert_eq!(scenes_arrive(&mut state, "new"), NOTHING);
        assert!(!ticked_in(&state, "g", "new"), "it is unticked in the running search");
        // Ticked there while On this PC is chosen: that sends nothing either.
        assert_eq!(tick_episode(&mut state, "g", "new", true), Ticked::Nothing);
        assert_eq!(snapshot(&state)["geminiRun"]["episodes"], json!(["one", "two"]));
        assert_eq!(state.gemini.running.as_deref(), Some("g"), "the run finishes what it covered");
        assert!(pipe.told().is_empty());
        assert_eq!(run_ends(&mut state), NOTHING);
        assert_eq!(state.gemini_armed, None);
    }

    #[test]
    fn an_episode_added_on_the_gemini_route_waits_for_the_next_press() {
        // After the search finished: ticked for the next press, not sent now.
        let (mut state, _) = asking();
        assert_eq!(run_ends(&mut state), NOTHING);
        add(&mut state, "new");
        assert!(ticked_in(&state, "g", "new"));
        assert_eq!(scenes_arrive(&mut state, "new"), NOTHING);
        // Unticking and ticking it in the finished search sends nothing.
        tick_episode(&mut state, "g", "new", false);
        assert_eq!(tick_episode(&mut state, "g", "new", true), Ticked::Show, "saved answers only");
        assert_eq!(run(&mut state, "g"), NOTHING);
        // While it runs: unticked, and not taken in afterwards.
        let (mut state, _) = asking();
        add(&mut state, "new");
        assert!(!ticked_in(&state, "g", "new"));
        assert_eq!(scenes_arrive(&mut state, "new"), NOTHING);
        assert_eq!(run_ends(&mut state), NOTHING);
        // Ticked by hand on the Gemini route while it runs: a clear choice, sent right after.
        let (mut state, _) = asking();
        add(&mut state, "new");
        assert_eq!(tick_episode(&mut state, "g", "new", true), Ticked::Nothing);
        assert_eq!(scenes_arrive(&mut state, "new"), NOTHING, "not in the run in progress");
        assert_eq!(run_ends(&mut state), ["one", "two", "new"]);
    }

    #[test]
    fn a_ticked_episode_whose_scenes_arrive_late_is_still_searched() {
        let (mut state, _) = asking();
        assert_eq!(run_ends(&mut state), NOTHING);
        for id in ["late", "later", "off"] {
            add(&mut state, id);
        }
        press(&mut state, "g", &["one", "late", "later"]);
        assert_eq!(run(&mut state, "g"), ["one"]);
        // One arrives during the run, the other after it, with On this PC chosen meanwhile.
        assert_eq!(scenes_arrive(&mut state, "late"), NOTHING);
        assert_eq!(run_ends(&mut state), ["one", "late"]);
        assert_eq!(run_ends(&mut state), NOTHING);
        assert_eq!(live_id(&state).as_deref(), Some("g"), "one episode still waits for its scenes");
        switch_route(&mut state, false);
        add(&mut state, "new");
        for uncovered in ["off", "new"] {
            assert_eq!(scenes_arrive(&mut state, uncovered), NOTHING);
        }
        assert_eq!(scenes_arrive(&mut state, "later"), ["one", "late", "later"]);
        assert_eq!(run_ends(&mut state), NOTHING);
        assert_eq!((state.gemini_armed.clone(), live_id(&state)), (None, None), "every episode is answered");
        add(&mut state, "last");
        assert_eq!(scenes_arrive(&mut state, "last"), NOTHING);
    }

    #[test]
    fn a_search_is_over_once_the_last_awaited_episode_fails_or_goes() {
        for how in ["fails", "is removed", "is unticked"] {
            let (mut state, _) = asking();
            run_ends(&mut state);
            add(&mut state, "late");
            press(&mut state, "g", &["one", "late"]);
            run(&mut state, "g");
            run_ends(&mut state);
            assert_eq!(state.gemini_armed.as_deref(), Some("g"));
            match how {
                "fails" => {
                    state.live.insert("late".into(), Live { error: Some("damaged".into()), ..Live::stage("error") });
                    settle_gemini(&mut state); // finish_scan
                }
                "is removed" => assert!(forget_episode(&mut state, "late")),
                _ => assert_eq!(tick_episode(&mut state, "g", "late", false), Ticked::Nothing),
            }
            assert_eq!(state.gemini_armed, None, "{how}");
            // Tried again, or put back: it waits for the next press.
            state.live.clear();
            if how == "is removed" {
                add(&mut state, "late");
            }
            tick_episode(&mut state, "g", "late", true);
            assert_eq!(scenes_arrive(&mut state, "late"), NOTHING, "{how}");
        }
    }

    #[test]
    fn an_episode_removed_and_added_again_during_the_run_is_a_new_one() {
        let (mut state, pipe) = asking();
        assert!(forget_episode(&mut state, "two"));
        add(&mut state, "two");
        assert_eq!(scenes_arrive(&mut state, "two"), NOTHING);
        assert!(!ticked_in(&state, "g", "two"));
        assert_eq!(pipe.told(), [r#"{"episodeId":"two","type":"drop-episode"}"#]);
        assert_eq!(run_ends(&mut state), NOTHING);
    }

    #[test]
    fn an_episode_unticked_during_the_run_is_not_in_the_run_that_follows() {
        let (mut state, pipe) = asking();
        run_ends(&mut state);
        add(&mut state, "late");
        press(&mut state, "g", &["one", "two", "late"]);
        run(&mut state, "g");
        state.gemini.attach(Some(Box::new(pipe.clone())));
        tick_episode(&mut state, "g", "two", false);
        assert_eq!(pipe.told(), [r#"{"episodeId":"two","type":"drop-episode"}"#]);
        scenes_arrive(&mut state, "late");
        assert_eq!(run_ends(&mut state), ["one", "late"]);
    }

    #[test]
    fn reopening_a_saved_search_or_restarting_the_app_sends_nothing() {
        let (mut state, _) = asking();
        run_ends(&mut state);
        add(&mut state, "new");
        for shown in ["other", "g"] {
            assert_eq!(plan_open(&mut state, shown, false), Open::Run);
            state.active_search = Some(shown.into());
            assert_eq!(run(&mut state, shown), NOTHING, "only a replay of saved answers may run");
        }
        assert_eq!(scenes_arrive(&mut state, "new"), NOTHING);
        // The app closes with a search at work, and starts with what was saved.
        let (mut before, _) = asking();
        add(&mut before, "late");
        tick_episode(&mut before, "g", "late", true);
        let saved = serde_json::to_string(&before.library).unwrap();
        let mut state = State { gemini_route: true, library: serde_json::from_str(&saved).unwrap(), ..State::default() };
        for id in ["one", "two", "late"] {
            assert_eq!(scenes_arrive(&mut state, id), NOTHING);
        }
        assert_eq!(plan_open(&mut state, "g", false), Open::Run);
        assert_eq!(run(&mut state, "g"), NOTHING);
        assert_eq!(tick_episode(&mut state, "g", "late", true), Ticked::Nothing);
        assert_eq!(live_id(&state), None);
    }

    #[test]
    fn a_cancel_between_two_runs_stops_the_one_that_was_due() {
        let (mut state, _) = asking();
        tick_episode(&mut state, "g", "two", false);
        tick_episode(&mut state, "g", "two", true);
        let generation = state.gemini.generation;
        state.gemini.end(generation);
        assert!(after_gemini_run(&mut state, "g", generation), "a run is due");
        // Cancel lands before that run has its slot.
        disarm(&mut state);
        assert!(begin_gemini_run(&mut state, "g", true, false).is_none());
        assert!(state.gemini.running.is_none());
        // The same when another Gemini search was started in between: it goes on.
        press(&mut state, "other", &["one"]);
        assert_eq!(run(&mut state, "other"), ["one"]);
        assert!(begin_gemini_run(&mut state, "g", true, false).is_none());
        assert_eq!(state.gemini.running.as_deref(), Some("other"));
    }

    /// The one test on the shell's own state (every other one makes its own).
    #[test]
    fn a_gemini_search_stops_when_its_key_is_removed() {
        let (state, pipe) = asking();
        with_state(|shared| *shared = state);
        assert_eq!(stop_gemini_search().as_deref(), Some("g"));
        assert_eq!(pipe.told(), ["cancel"], "its job stops and keeps what it saved");
        assert_eq!(with_state(|shared| (live_id(shared), shared.gemini_armed.clone())), (None, None));
        assert_eq!(stop_gemini_search(), None, "nothing to say when no search was at work");
        with_state(|shared| *shared = State::default());
    }

    fn live_id(state: &State) -> Option<String> {
        snapshot(state)["geminiRun"]["searchId"].as_str().map(str::to_string)
    }

    #[test]
    fn opening_the_running_gemini_search_only_shows_it() {
        let (mut state, pipe) = asking();
        let generation = state.gemini.generation;
        // The page follows it already: nothing at all happens to the run.
        assert_eq!(plan_open(&mut state, "g", true), Open::Show);
        assert!(pipe.told().is_empty());
        // A page that does not know how far it is gets the standing repeated.
        assert_eq!(plan_open(&mut state, "g", false), Open::Resend);
        assert_eq!(pipe.told(), [r#"{"type":"resend"}"#]);
        assert_eq!(state.gemini.generation, generation, "not stopped or restarted");
        assert_eq!(state.gemini.running.as_deref(), Some("g"));
        assert_eq!(state.gemini_armed.as_deref(), Some("g"), "not disarmed");
    }

    #[test]
    fn opening_another_search_leaves_the_running_one_alone() {
        for other in ["other", "l"] {
            let (mut state, pipe) = asking();
            assert_eq!(plan_open(&mut state, other, false), Open::Run);
            assert_eq!(state.gemini.running.as_deref(), Some("g"));
            assert_eq!(state.gemini_armed.as_deref(), Some("g"));
            assert!(pipe.told().is_empty());
            // The other one takes the shown search's slot, and the page still
            // hears which search is at work.
            state.active_search = Some(other.into());
            state.view.begin(other);
            let seen = snapshot(&state);
            assert_eq!(seen["searchRunning"], json!(other));
            assert_eq!(seen["geminiRun"], json!({ "searchId": "g", "running": true, "episodes": ["one", "two"] }));
            // And back: only shown.
            assert_eq!(plan_open(&mut state, "g", true), Open::Show);
            assert_eq!(state.active_search.as_deref(), Some("g"));
        }
    }

    #[test]
    fn opening_a_finished_gemini_search_never_asks_google_again() {
        let (mut state, _) = asking();
        state.gemini.end(state.gemini.generation);
        assert_eq!(live_id(&state), None);
        assert_eq!(plan_open(&mut state, "g", true), Open::Run);
        assert_eq!(state.gemini_armed, None, "opening it only replays saved answers");
    }

    #[test]
    fn an_unticked_or_removed_episode_is_dropped_from_the_run_without_a_restart() {
        let (mut state, pipe) = asking();
        let generation = state.gemini.generation;
        assert_eq!(tick_episode(&mut state, "g", "two", false), Ticked::Nothing);
        assert_eq!(pipe.told(), [r#"{"episodeId":"two","type":"drop-episode"}"#]);
        assert_eq!(state.search("g").unwrap().excluded_episodes, ["two"]);
        assert!(!state.gemini_covered.contains("two"));
        assert_eq!((state.gemini.generation, state.gemini.running.is_some()), (generation, true));
        // Removing an episode tells the run the same.
        assert!(drop_from_gemini_run(&mut state, "g", "one"));
        assert_eq!(pipe.told().len(), 2);
        // Unticking in a search that is not the running one changes nothing in the run.
        assert_eq!(tick_episode(&mut state, "other", "one", false), Ticked::Nothing);
        assert_eq!(pipe.told().len(), 2);
    }

    #[test]
    fn an_untick_before_the_job_is_up_is_not_lost() {
        let (mut state, _) = asking();
        // The run has chosen its episodes, but its process is not up yet.
        let generation = state.gemini.begin("g");
        assert_eq!(tick_episode(&mut state, "g", "two", false), Ticked::Nothing);
        let pipe = Pipe::default();
        state.gemini.attach(Some(Box::new(pipe.clone())));
        assert_eq!(pipe.told(), [r#"{"episodeId":"two","type":"drop-episode"}"#]);
        // Its request is filtered once more right before the process starts.
        let mut items = vec![json!({ "episodeId": "one" }), json!({ "episodeId": "two" }), json!({ "episodeId": "gone" })];
        assert!(hand_over(&mut state, "g", true, generation, &mut items, &[]));
        assert_eq!(items, [json!({ "episodeId": "one" })]);
        assert!(!hand_over(&mut state, "g", true, generation - 1, &mut items, &[]), "that run was stopped");
    }

    #[test]
    fn a_job_that_cannot_be_told_to_leave_an_episode_out_is_ended() {
        let (mut state, _) = asking();
        state.gemini.attach(Some(Box::new(BrokenPipe)));
        assert_eq!(tick_episode(&mut state, "g", "two", false), Ticked::EndJob);
    }

    #[test]
    fn ticking_an_episode_again_waits_for_the_run_in_progress() {
        let (mut state, _) = asking();
        let generation = state.gemini.generation;
        tick_episode(&mut state, "g", "two", false);
        // No restart: it is searched right after this run.
        assert_eq!(tick_episode(&mut state, "g", "two", true), Ticked::Nothing);
        assert_eq!(state.gemini.generation, generation);
        assert!(state.gemini_pending);
        assert_eq!(run_ends(&mut state), ["one", "two"]);
        assert_eq!(run_ends(&mut state), NOTHING, "only once");
        // The search is finished: a tick only shows saved answers, until Search is pressed.
        assert_eq!(tick_episode(&mut state, "g", "two", true), Ticked::Show);
        // At work, but no job runs (it waits for scenes): asked for right away.
        add(&mut state, "three");
        press(&mut state, "g", &["one", "three"]);
        run(&mut state, "g");
        run_ends(&mut state);
        assert_eq!(tick_episode(&mut state, "g", "two", true), Ticked::Ask);
        assert_eq!(run(&mut state, "g"), ["one", "two"]);
        // Not in a search the user did not press Search for.
        state.active_search = Some("other".into());
        assert_eq!(tick_episode(&mut state, "other", "two", true), Ticked::Show);
        // On this PC works as before.
        state.active_search = Some("l".into());
        assert_eq!(tick_episode(&mut state, "l", "two", true), Ticked::Show);
        assert_eq!(tick_episode(&mut state, "l", "two", false), Ticked::Nothing);
    }

    #[test]
    fn a_finished_face_check_never_touches_a_gemini_search() {
        let (mut state, _) = asking();
        assert_eq!(search_to_replay_after_faces(&state, "one"), None);
        state.active_search = Some("l".into());
        assert_eq!(search_to_replay_after_faces(&state, "one").as_deref(), Some("l"));
        tick_episode(&mut state, "l", "one", false);
        assert_eq!(search_to_replay_after_faces(&state, "one"), None);
    }

    #[test]
    fn a_gemini_search_is_at_work_while_it_waits_for_scenes() {
        let (mut state, _) = asking();
        run_ends(&mut state);
        add(&mut state, "three");
        press(&mut state, "g", &["three"]);
        assert_eq!(run(&mut state, "g"), NOTHING);
        // Not one scene is known yet for it: at work, but no job runs.
        assert_eq!(snapshot(&state)["geminiRun"], json!({ "searchId": "g", "running": false, "episodes": ["three"] }));
        assert_eq!(plan_open(&mut state, "g", true), Open::Show);
        assert_eq!(state.gemini_armed.as_deref(), Some("g"));
        // Its scenes cannot be found (the file is missing): it does not wait any more.
        state.live.insert("three".into(), Live { error: Some("missing".into()), ..Live::stage("error") });
        assert_eq!(live_id(&state), None);
        state.live.clear();
        // Its scenes are found: the search takes it in, whatever is shown.
        state.active_search = Some("l".into());
        assert_eq!(scenes_arrive(&mut state, "three"), ["three"]);
        assert_eq!(take_in_episode(&mut state, "three"), None, "already covered");
        assert_eq!(take_in_episode(&mut state, "one"), None, "not covered by the press");
    }

    #[test]
    fn scenes_a_gemini_search_waits_for_come_before_local_scans() {
        let (mut state, _) = asking();
        run_ends(&mut state);
        add(&mut state, "three");
        press(&mut state, "g", &["one", "two", "three"]);
        run(&mut state, "g");
        // The user looks at an On this PC search meanwhile: "one" and "two"
        // have scenes but no local scan, which would take far longer.
        state.active_search = Some("l".into());
        switch_route(&mut state, false);
        assert_eq!(work_name(&state).as_deref(), Some("scan three"));
        scenes_known(&mut state, "three", "gpu", 12, true);
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
    }

    /// Nothing scanned, no scenes known, and the queue paused since an
    /// earlier session. "g" is a saved Gemini search, "l" an On this PC one.
    fn paused_since_last_time(gemini_route: bool) -> State {
        let mut state = State { gemini_route, paused: true, ..State::default() };
        state.library.paused = true;
        for (id, route) in [("g", GEMINI_ROUTE), ("l", "")] {
            state.library.searches.push(SavedSearch { id: id.into(), route: route.into(), ..SavedSearch::default() });
        }
        for id in ["one", "two"] {
            add(&mut state, id);
        }
        assert_eq!(work_name(&state), None);
        state
    }

    #[test]
    fn search_on_the_gemini_route_lifts_the_pause_and_still_sends_only_ticked_episodes() {
        let mut state = paused_since_last_time(true);
        press(&mut state, "g", &["two"]);
        assert!(!state.paused && !state.library.paused, "also after a restart");
        assert_eq!(run(&mut state, "g"), NOTHING, "no scenes yet");
        assert_eq!(live_id(&state).as_deref(), Some("g"));
        // The ticked episode comes first, then the rest of the queue.
        assert_eq!(work_name(&state).as_deref(), Some("scan two"));
        assert_eq!(scenes_arrive(&mut state, "two"), ["two"]);
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
        assert_eq!(scenes_arrive(&mut state, "one"), NOTHING, "not ticked, so never sent");
        assert_eq!(run_ends(&mut state), NOTHING);
        assert_eq!(live_id(&state), None);
    }

    #[test]
    fn search_on_this_pc_lifts_the_pause() {
        let mut state = paused_since_last_time(false);
        let id = press_local_search(&mut state, None, vec![character("a", "include", &["a.png"])], "A");
        assert!(state.search(&id).is_some());
        assert!(!state.paused && !state.library.paused);
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
    }

    #[test]
    fn opening_a_search_switching_routes_or_restarting_keeps_the_pause() {
        let mut state = paused_since_last_time(true);
        for shown in ["l", "g"] {
            assert_eq!(plan_open(&mut state, shown, false), Open::Run);
            switch_route(&mut state, shown == "g");
            assert_eq!(run(&mut state, shown), NOTHING);
            assert!(state.paused && state.library.paused);
            assert_eq!(work_name(&state), None);
        }
        let saved = serde_json::to_string(&state.library).unwrap();
        assert!(serde_json::from_str::<Library>(&saved).unwrap().paused);
        // A Search refused while the app installs its parts keeps it too.
        state.setup_running = true;
        press_local_search(&mut state, None, vec![character("a", "include", &["a.png"])], "A");
        assert!(state.paused && state.library.paused);
    }

    #[test]
    fn pause_during_a_gemini_search_holds_its_scenes_until_resume_or_search() {
        let mut state = paused_since_last_time(true);
        press(&mut state, "g", &["one"]);
        run(&mut state, "g");
        assert!(set_paused(&mut state, true), "the list is saved with the pause");
        assert_eq!(work_name(&state), None);
        assert_eq!(live_id(&state).as_deref(), Some("g"), "it waits, it is not over");
        set_paused(&mut state, false);
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
        set_paused(&mut state, true);
        press(&mut state, "g", &["one"]);
        assert_eq!(work_name(&state).as_deref(), Some("scan one"));
    }

    #[test]
    fn a_finished_gemini_search_stops_asking_shown_or_not() {
        for shown in ["g", "l"] {
            let (mut state, _) = asking();
            state.active_search = Some(shown.into());
            assert_eq!(run_ends(&mut state), NOTHING);
            assert_eq!(state.gemini_armed, None);
        }
        // An episode added while it is at work starts unticked there, and ticked elsewhere.
        for shown in ["g", "l"] {
            let (mut state, _) = asking();
            state.active_search = Some(shown.into());
            add(&mut state, "new");
            let ticked = ["g", "other", "l"].map(|id| ticked_in(&state, id, "new"));
            assert_eq!(ticked, [false, true, true]);
        }
    }

    #[test]
    fn a_gemini_search_covers_exactly_the_ticked_episodes() {
        let (mut state, _) = asking();
        let ids = |ids: &[&str]| ids.iter().map(|id| id.to_string()).collect::<Vec<_>>();
        let ticked = check_ticked(&state.library, &ids(&["one", "not listed"])).unwrap();
        assert_eq!(ticked, HashSet::from(["one".to_string()]));
        assert_eq!(check_ticked(&state.library, &[]).unwrap_err(), "Tick at least one episode to search.");
        assert_eq!(check_ticked(&Library::default(), &[]).unwrap_err(), "Add an episode first.");
        state.library.searches[0].excluded_episodes = ids(&["one"]);
        set_ticked(&mut state.library, "g", &ticked);
        assert_eq!(state.search("g").unwrap().excluded_episodes, ["two"]);
    }

    #[test]
    fn the_app_log_keeps_stages_and_failure_reasons_only() {
        let logged = |line: Value| logged_search_line(&line, Some("Show - 03.mkv")).map(|(_, message, warn)| (message, warn));
        assert_eq!(
            logged(json!({ "type": "stage", "stage": "waiting", "piece": 4 })),
            Some(("Gemini search: waiting, Show - 03.mkv, part 4".to_string(), false))
        );
        assert_eq!(
            logged(json!({ "type": "stage", "stage": "failed", "piece": 4, "reason": "Google answered 500" })),
            Some(("Gemini search: failed, Show - 03.mkv, part 4".to_string(), true))
        );
        // A line about the whole search names no episode.
        assert_eq!(logged_search_line(&json!({ "type": "stage", "stage": "ready" }), None).unwrap().1, "Gemini search: ready");
        assert_eq!(logged(json!({ "type": "piece-error", "piece": 2, "message": "x" })).map(|l| l.1), Some(true));
        assert_eq!(logged(json!({ "type": "stage", "stage": "waiting", "piece": 4, "resent": true })), None);
        assert_eq!(logged(json!({ "type": "clip" })), None);
        assert_eq!(logged(json!({ "type": "progress" })), None);
    }

    #[test]
    fn a_saved_list_without_scenes_is_not_reused() {
        let root = scratch("empty");
        let app_data = root.join("app data");
        let episode = root.join("Episode 01.mkv");
        fake_episode(&episode, 1);
        let input = episode.to_string_lossy().to_string();
        try_persist_scene_cache(&app_data, &json!({ "type": "done", "mode": "gpu", "input": &input, "scenes": [] }));
        assert!(saved_scene_list_in(&app_data, &input, "gpu").is_none());
        fs::remove_dir_all(&root).unwrap();
    }

    /// The saved list is keyed by content and mode only, which is correct only
    /// while both pages detect with the same settings. Character Search builds
    /// its request from the very function Scene Splitter sends.
    #[test]
    fn character_search_detects_with_scene_splitters_settings() {
        let request = scene_detection_request(r"C:\a.mkv", "gpu");
        assert_eq!(
            request,
            json!({
                "command": "extract", "input_file": r"C:\a.mkv", "mode": "gpu", "threshold": 0.5,
                "cpu_threshold": 27.0, "min_clip_seconds": 0.35, "batch_frames": 100, "overlap": 50
            }),
            "detection settings changed: bump CLIP_SCENES_CACHE_VERSION in clips.rs so old saved lists are not reused"
        );
        let args = scene_detection_cli_args(r"C:\a.mkv", "cpu");
        assert_eq!(
            args,
            [
                "extract", r"C:\a.mkv", "--mode", "cpu", "--threshold", "0.5", "--cpu-threshold", "27.0",
                "--min-clip-seconds", "0.35", "--batch-frames", "100", "--overlap", "50",
            ]
        );
    }
}
