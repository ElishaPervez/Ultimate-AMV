"""Scoring a matcher against hand-labelled truth.

Two ways to supply the truth:
- a folder of labelled clip files (score_folder_command), layout:
    <labelled>\\<set>\\<label>\\<clip file>
  <label> is a character name, several joined with "+" ("kaguya+chika"),
  or "none". Files whose name starts with "ref" are reference clips for the
  character(s) of their folder. Each file is one whole clip.
- answer keys for one episode (score_key_command), see answer_key.py.

Output: <name>.<matcher>.score.json plus a readable .score.txt, so results of
different matchers on the same set sit side by side.
"""

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from . import answer_key, cache
from .matchers.base import DailyLimitReached, SearchCancelled
from .pipeline import CancelToken, ClipSpec, Engine, ScoreLog, VideoSource, clip_line

THRESHOLDS = [round(0.05 * step, 2) for step in range(1, 20)]
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".m2ts", ".flv", ".wmv", ".mpg", ".mpeg"}
NONE_LABEL = "none"


class ScoringError(Exception):
    pass


# -- arithmetic ---------------------------------------------------------------

def sweep(entries, extra_thresholds=()):
    """entries: [{"name", "score", "expected"}]. One row per threshold.
    Entries with no score (not checked) are counted only as notChecked."""
    scores = {index: entry["score"] for index, entry in enumerate(entries)}
    positives = {index for index, entry in enumerate(entries) if entry["expected"]}
    thresholds = sorted(set(THRESHOLDS) | {round(float(t), 4) for t in extra_thresholds})
    return [answer_key.counts_at(scores, positives, threshold) for threshold in thresholds]


def best_row(rows):
    """Highest F1; ties go to fewer mistakes, then the lower threshold."""
    if not rows:
        return None
    return sorted(rows, key=lambda r: (-r["f1"], r["missed"] + r["wronglyIncluded"], r["threshold"]))[0]


def mistakes_at(entries, threshold):
    missed = [e["name"] for e in entries if e["expected"] and e["score"] is not None and e["score"] < threshold]
    wrong = [e["name"] for e in entries if not e["expected"] and e["score"] is not None and e["score"] >= threshold]
    not_checked = [e["name"] for e in entries if e["score"] is None]
    return {"missed": missed, "wronglyIncluded": wrong, "notChecked": not_checked}


def combine(rows_per_character):
    """Overall rows: counts summed per threshold across characters."""
    combined = {}
    for rows in rows_per_character:
        for row in rows:
            item = combined.setdefault(row["threshold"], {"threshold": row["threshold"], "found": 0, "missed": 0,
                                                          "wronglyIncluded": 0, "notChecked": 0})
            for name in ("found", "missed", "wronglyIncluded", "notChecked"):
                item[name] += row.get(name, 0)
    result = []
    for threshold in sorted(combined):
        item = combined[threshold]
        found, missed, wrong = item["found"], item["missed"], item["wronglyIncluded"]
        precision = found / (found + wrong) if found + wrong else 0.0
        recall = found / (found + missed) if found + missed else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        item.update(precision=round(precision, 4), recall=round(recall, 4), f1=round(f1, 4))
        result.append(item)
    return result


# -- labelled folder ----------------------------------------------------------

def natural_key(text):
    """'2.mp4' before '10.mp4': digit runs compare as numbers."""
    import re

    return [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", str(text).lower())]


def _in_progress(path):
    """Files the app is still writing: it writes '.<name>...part...' and renames
    it when done. Hidden dot-files are skipped too."""
    name = path.name
    return name.startswith(".") or ".part" in name.lower()


def _videos(folder):
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []
    return sorted((p for p in entries if p.is_file() and not _in_progress(p) and p.suffix.lower() in VIDEO_EXTENSIONS),
                  key=lambda p: natural_key(p.name))


def parse_label(name):
    """Folder name -> list of character names ([] for "none"). Raises on a
    badly formed name."""
    text = name.strip()
    if text.lower() == NONE_LABEL:
        return []
    parts = [part.strip() for part in text.split("+")]
    if not text or any(not part for part in parts):
        raise ScoringError(f"Folder name {name!r} is not a character name, names joined with '+', or 'none'.")
    if any(part.lower() == NONE_LABEL for part in parts):
        raise ScoringError(f"Folder name {name!r} mixes 'none' with character names.")
    return parts


def parse_ref_args(values):
    """--ref "kaguya=3.mp4,17.mp4" (repeatable) -> {"kaguya": ["3.mp4", "17.mp4"]}."""
    chosen = {}
    for value in values or []:
        name, sep, files = str(value).partition("=")
        if not sep or not name.strip() or not files.strip():
            raise ScoringError(f"--ref {value!r} must look like \"character=file1.mp4,file2.mp4\".")
        chosen.setdefault(name.strip().lower(), []).extend(f.strip() for f in files.split(",") if f.strip())
    return chosen


def read_set(set_dir, chosen_refs=None):
    """Parse one labelled set. Returns (files, characters, notes) where files
    are {"path", "name", "labels" (lowercase), "isRef"} and characters maps a
    lowercase name to {"name", "references": [files], "notes": [...]}.
    chosen_refs: {character: [file names]} from the command line; they win
    over files named "ref...". The folder is only read, never changed."""
    set_dir = Path(set_dir)
    chosen_refs = chosen_refs or {}
    notes, files = [], []
    label_dirs = sorted((p for p in set_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
                        key=lambda p: natural_key(p.name))
    if not label_dirs:
        raise ScoringError(f"{set_dir} has no label folders. Expected one folder per character (or 'a+b', or 'none').")
    display = {}
    for folder in label_dirs:
        labels = parse_label(folder.name)
        for label in labels:
            display.setdefault(label.lower(), label)
        entries = [p for p in folder.iterdir() if p.is_file()]
        in_progress = [p.name for p in entries if _in_progress(p)]
        if in_progress:
            notes.append(f"Ignored {len(in_progress)} file(s) still being written or hidden in {folder.name}.")
        skipped = [p.name for p in entries if not _in_progress(p) and p.suffix.lower() not in VIDEO_EXTENSIONS]
        if skipped:
            notes.append(f"Skipped {len(skipped)} non-video file(s) in {folder.name}: {', '.join(skipped[:5])}")
        videos = _videos(folder)
        if not videos:
            notes.append(f"Folder {folder.name} has no clips yet.")
        for path in videos:
            files.append({"path": path, "name": f"{folder.name}/{path.name}", "folder": folder.name,
                          "labels": [label.lower() for label in labels], "isRef": path.name.lower().startswith("ref")})
    if not files:
        raise ScoringError(f"{set_dir} has label folders but no video files in them.")
    unknown = sorted(set(chosen_refs) - set(display))
    if unknown:
        raise ScoringError(f"--ref names {', '.join(unknown)} but the folder only has: {', '.join(sorted(display)) or 'none'}.")
    characters = {}
    for key, name in sorted(display.items()):
        entry = {"name": name, "references": [], "notes": []}
        own = [f for f in files if key in f["labels"]]
        if not own:
            continue  # its empty folder is already noted above
        if key in chosen_refs:
            refs = []
            for wanted in chosen_refs[key]:
                match = [f for f in own if f["path"].name.lower() == wanted.lower() or f["name"].lower() == wanted.lower().replace("\\", "/")]
                if not match:
                    raise ScoringError(f"Reference {wanted!r} for {name} is not one of its clips.")
                refs.append(match[0])
            entry["notes"].append(f"References chosen on the command line: {', '.join(f['name'] for f in refs)}.")
        else:
            refs = [f for f in own if f["isRef"]]
        if len(refs) > 3:
            entry["notes"].append(f"{len(refs)} references given; using the first 3.")
            refs = refs[:3]
        if not refs:
            own_sorted = sorted(own, key=lambda f: (len(f["labels"]) != 1, natural_key(f["folder"]), natural_key(f["path"].name)))
            refs = own_sorted[:1]
            entry["notes"].append(f"No file starting with 'ref' for {name}; using {refs[0]['name']} as the reference.")
        entry["references"] = refs
        characters[key] = entry
    if not characters:
        raise ScoringError(f"{set_dir} has no character clips yet ('none' only); at least one character folder with clips is needed.")
    return files, characters, notes


def find_sets(path):
    """A set folder itself, or a folder of sets."""
    path = Path(path)
    if not path.is_dir():
        raise ScoringError(f"Folder not found: {path}")
    children = [p for p in path.iterdir() if p.is_dir()]
    if any(_videos(child) for child in children):
        return [path]
    sets = [child for child in sorted(children, key=lambda p: p.name.lower())
            if any(_videos(grand) for grand in child.iterdir() if grand.is_dir())]
    if not sets:
        raise ScoringError(f"{path} is empty: no set folders with labelled clip files were found. "
                           "Layout: <labelled>\\<set>\\<character or a+b or none>\\<clip files>.")
    return sets


def _file_view(engine, item, cache_views):
    """Prepare (once per run) the whole-file clip of one labelled file."""
    key = str(item["path"])
    if key not in cache_views:
        source = VideoSource(key, [])
        try:
            engine.probe(source)
            duration = float(source.info.get("duration") or 0.0)
            if duration <= 0:
                cache_views[key] = (source, None, "it has no readable duration")
            else:
                source.clips = [ClipSpec(item["name"], 0.0, duration)]
                views = list(engine.prepare(source))
                cache_views[key] = (source, views[0] if views else None, "")
        except (OSError, RuntimeError, ValueError) as error:  # a file being replaced while we read it
            cache_views[key] = (source, None, f"it could not be read ({error})")
    return cache_views[key]


class RunStop:
    """Shared by every character of one scoring run. Once the matcher says
    the run must stop (its daily limit, or a cancel), no further clip is sent
    to it; saved answers are still read, and the result files are still
    written, marked incomplete."""

    def __init__(self):
        self.kind = None    # "daily-limit" or "cancelled"
        self.reason = None

    def __bool__(self):
        return self.kind is not None

    def as_dict(self):
        return {"kind": self.kind, "reason": self.reason} if self else None


def _score_candidates(engine, reference, rows, stop):
    """rows: [{"name", "expected", "view", "store"}] in candidate order. Fills
    row["score"] from saved answers, then sends every unanswered clip through
    engine.score_views in ONE list, which packs them into matcher-sized
    batches exactly as a search does. Each answer is saved as soon as its
    batch returns. A clip with no answer keeps score None and gets
    row["notCheckedReason"]. Returns how many clips were sent, in how many
    batches, and how many came from saved answers."""
    pending, from_saved = [], 0
    for row in rows:
        row.setdefault("score", None)
        view, store = row.get("view"), row.get("store")
        if view is None:
            row["notCheckedReason"] = row.get("notCheckedReason") or "the clip could not be prepared"
            continue
        saved = store.saved.get(view.key)
        if saved is not None and saved.get("score") is not None:
            row["score"] = round(float(saved["score"]), 6)
            from_saved += 1
        else:
            pending.append(row)
    batches_before = engine.counts["scoreBatches"]
    sent_before = engine.counts["clipsSentToMatcher"]
    if pending and not stop:
        answers = engine.score_views(reference, [row["view"] for row in pending])
        try:
            for row, (view, result) in zip(pending, answers):
                if result.error or result.score is None:
                    row["notCheckedReason"] = f"no answer from the matcher: {result.error or 'no score'}"
                else:
                    row["score"] = round(float(result.score), 6)
                    row["store"].append(view.key, clip_line(None, view, result))
        except DailyLimitReached as error:
            stop.kind, stop.reason = "daily-limit", str(error) or "the matcher's daily limit was reached"
        except SearchCancelled as error:
            stop.kind, stop.reason = "cancelled", str(error) or "the run was cancelled"
    for row in pending:
        if row["score"] is None and not row.get("notCheckedReason"):
            row["notCheckedReason"] = f"never sent: the run stopped early ({stop.reason})"
    return {"clipsSent": engine.counts["clipsSentToMatcher"] - sent_before,
            "batches": engine.counts["scoreBatches"] - batches_before, "fromSaved": from_saved}


def _finish_character(entry, rows, engine, usage):
    scored = [{"name": row["name"], "score": row["score"], "expected": row["expected"]} for row in rows]
    rows_out = sweep(scored, [engine.matcher.default_threshold])
    best = best_row(rows_out)
    not_checked = [{"name": row["name"], "expected": row["expected"], "reason": row.get("notCheckedReason") or "no answer"}
                   for row in rows if row["score"] is None]
    entry.update(candidates=len(scored), positives=sum(1 for s in scored if s["expected"]), sweep=rows_out, best=best,
                 atBest=mistakes_at(scored, best["threshold"]) if best else None,
                 notChecked=not_checked, matcherUse=usage,
                 scores=sorted(scored, key=lambda s: -(s["score"] if s["score"] is not None else -1)))
    return entry


def score_set(set_dir, engine, log, chosen_refs=None):
    files, characters, notes = read_set(set_dir, chosen_refs)
    started = time.perf_counter()
    loaded = {}
    for number, item in enumerate(files, 1):
        log(f"[{Path(set_dir).name}] preparing {number}/{len(files)}: {item['name']}")
        _source, view, problem = _file_view(engine, item, loaded)
        if view is None:
            notes.append(f"{item['name']} left out: {problem}.")
    views = {path: (source, view) for path, (source, view, _problem) in loaded.items()}
    ready = [view for _source, view in views.values() if view is not None]
    detection = {
        "detector": engine.settings.detector,
        "clips": len(ready),
        "clipsWithCharacter": sum(1 for view in ready if view.cutouts),
        "framesSampled": sum(len(view.frames) for view in ready),
        "framesWithCharacter": sum(len({c.frame_index for c in view.cutouts}) for view in ready),
        "clipsWithoutCharacter": [view.clip_id for view in ready if not view.cutouts],
        "byFolder": {},
    }
    for item in files:
        view = views[str(item["path"])][1]
        if view is None:
            continue
        folder = detection["byFolder"].setdefault(item["folder"], {"clips": 0, "clipsWithCharacter": 0})
        folder["clips"] += 1
        folder["clipsWithCharacter"] += 1 if view.cutouts else 0
    files = [item for item in files if views[str(item["path"])][1] is not None]
    for character in characters.values():
        character["references"] = [f for f in character["references"] if views[str(f["path"])][1] is not None]
    results = []
    stop = RunStop()
    for key, character in characters.items():
        ref_items = character["references"]
        ref_views = [views[str(f["path"])][1] for f in ref_items if views[str(f["path"])][1] is not None]
        entry = {"name": character["name"], "references": [f["name"] for f in ref_items], "notes": list(character["notes"])}
        try:
            reference = engine.matcher.prepare_reference(ref_views)
        except ValueError as error:
            entry["notes"].append(f"Reference unusable: {error}")
            entry.update(candidates=0, positives=0, sweep=[], best=None, scores=[], notChecked=[])
            results.append(entry)
            continue
        ref_key = engine.reference_key([f"clip:{views[str(f['path'])][0].fingerprint}:{views[str(f['path'])][1].key}"
                                        for f in ref_items if views[str(f["path"])][1] is not None])
        ref_paths = {str(f["path"]) for f in ref_items}
        rows = []
        for item in files:
            source, view = views[str(item["path"])]
            if str(item["path"]) in ref_paths or view is None:
                continue
            rows.append({"name": item["name"], "expected": key in item["labels"], "view": view,
                         "store": ScoreLog(engine.scores_file(source.fingerprint, ref_key))})
        usage = _score_candidates(engine, reference, rows, stop)
        results.append(_finish_character(entry, rows, engine, usage))
    return {"set": Path(set_dir).name, "path": str(set_dir), "notes": notes, "characters": results,
            "detection": detection, "incomplete": stop.as_dict(),
            "elapsedSeconds": round(time.perf_counter() - started, 2)}


# -- answer keys ---------------------------------------------------------------

def load_clip_list(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("scenes") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        raise ScoringError(f"{path} has no clips (expected a list or an object with 'scenes').")
    clips = []
    for number, item in enumerate(items):
        start = item.get("previewStart", item.get("start"))
        end = item.get("previewEnd", item.get("end"))
        clips.append(ClipSpec(str(item.get("id", item.get("index", number))), float(start), float(end)))
    return clips


def score_keys(episode, clips, key_files, engine, log):
    started = time.perf_counter()
    source = VideoSource(str(episode), clips)
    engine.probe(source)
    log(f"Preparing {len(clips)} clips of {Path(episode).name}")
    views = {}
    for number, view in enumerate(engine.prepare(source), 1):
        views[view.key] = view
        if number % 25 == 0:
            log(f"  {number}/{len(clips)} clips ready")
    results, notes = [], []
    stop = RunStop()
    clip_dicts = [{"start": c.start, "end": c.end} for c in clips]
    for key_file in key_files:
        key = json.loads(Path(key_file).read_text(encoding="utf-8"))
        if key.get("kind") != answer_key.KIND:
            raise ScoringError(f"{key_file} is not an answer key (kind must be {answer_key.KIND!r}).")
        fingerprint = (key.get("episode") or {}).get("fingerprint")
        if fingerprint and fingerprint != source.fingerprint:
            notes.append(f"{Path(key_file).name} was made for a different file (fingerprint differs); matched by time anyway.")
        positives = answer_key.expected_positive(clip_dicts, key.get("clips") or [])
        ref_ranges = key.get("reference") or (key.get("clips") or [])[:1]
        if not ref_ranges:
            raise ScoringError(f"{key_file} lists no clips.")
        ref_specs = [ClipSpec(f"reference-{n}", float(r["start"]), float(r["end"])) for n, r in enumerate(ref_ranges[:3])]
        ref_views = list(engine.prepare(source, ref_specs))
        entry = {"name": key.get("character") or Path(key_file).stem, "keyFile": str(key_file),
                 "references": [f"{s.start:.3f}-{s.end:.3f}" for s in ref_specs], "notes": []}
        reference = engine.matcher.prepare_reference(ref_views)
        excluded = answer_key.expected_positive(clip_dicts, [{"start": s.start, "end": s.end} for s in ref_specs])
        ref_key = engine.reference_key([f"clip:{source.fingerprint}:{s.key}" for s in ref_specs])
        # Saved answers are full clip lines, so a later search with the same
        # reference can answer from them too.
        store = ScoreLog(engine.scores_file(source.fingerprint, ref_key))
        rows = [{"name": f"clip {clip.clip_id} ({clip.start:.2f}-{clip.end:.2f} s)", "expected": index in positives,
                 "view": views.get(clip.key), "store": store}
                for index, clip in enumerate(clips) if index not in excluded]
        usage = _score_candidates(engine, reference, rows, stop)
        results.append(_finish_character(entry, rows, engine, usage))
    return {"set": Path(episode).stem, "path": str(episode), "notes": notes, "characters": results,
            "incomplete": stop.as_dict(), "elapsedSeconds": round(time.perf_counter() - started, 2)}


# -- output ---------------------------------------------------------------------

def finish_result(result, engine, truth, elapsed):
    matcher = engine.matcher
    rows = combine([c["sweep"] for c in result["characters"] if c.get("sweep")])
    best = best_row(rows)
    default = next((r for r in rows if abs(r["threshold"] - matcher.default_threshold) < 1e-9), None)
    result.update({
        "kind": "ultimate-amv-character-search-score", "version": 1, "truth": truth,
        "matcher": matcher.name, "matcherLabel": matcher.label, "standIn": matcher.stand_in,
        "matcherSettings": matcher.cache_settings(), "detector": engine.settings.detector,
        "defaultThreshold": matcher.default_threshold, "providers": engine.providers,
        "clipsPerBatch": max(1, int(matcher.score_batch_size)),
        "notCheckedTotal": sum(len(c.get("notChecked") or []) for c in result["characters"]),
        "incomplete": result.get("incomplete"),
        "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "elapsedSeconds": round(elapsed, 2), "usage": engine.ctx.usage.snapshot(),
        "timings": {k: round(v, 2) for k, v in engine.timings.items()}, "counts": dict(engine.counts),
        "overall": {"sweep": rows, "best": best, "atDefault": default},
    })
    return result


def summary_text(result):
    lines = [f"Character search score: set '{result['set']}', matcher '{result['matcher']}'"
             + (" (TEST STAND-IN, scores mean nothing)" if result.get("standIn") else ""),
             f"Truth: {result['truth']}. Time: {result['elapsedSeconds']} s. Detector: {result['detector']}"
             f" on {', '.join(result.get('providers') or ['(not loaded, all cached)'])}."]
    incomplete = result.get("incomplete")
    if incomplete:
        lines[1:1] = [
            f"INCOMPLETE RUN, stopped early ({'daily limit' if incomplete['kind'] == 'daily-limit' else 'cancelled'}):"
            f" {incomplete['reason']}",
            f"  {result.get('notCheckedTotal', 0)} candidate clip(s) were not checked; every count below covers only the"
            " clips that were checked. Answers gathered so far are saved, so running the same command again later"
            " continues from where this run stopped.",
        ]
    usage = result.get("usage") or {}
    if usage.get("requests") or usage.get("tokens"):
        lines.append(f"Web usage: {usage.get('requests', 0)} requests, {usage.get('tokens', 0)} tokens, {usage.get('images', 0)} images.")
    counts = result.get("counts") or {}
    if "clipsPerBatch" in result:
        lines.append(f"Matcher calls: {counts.get('clipsSentToMatcher', 0)} clips sent in {counts.get('scoreBatches', 0)}"
                     f" batches of up to {result['clipsPerBatch']} clips (the same packing as an in-app search;"
                     " a web matcher sends one request per batch, plus any retries).")
    detection = result.get("detection")
    if detection:
        lines.append(f"Character detector ({detection['detector']}): found a character in {detection['clipsWithCharacter']}"
                     f" of {detection['clips']} clips ({detection['framesWithCharacter']} of {detection['framesSampled']}"
                     f" sampled frames).")
        for folder, counts in (detection.get("byFolder") or {}).items():
            lines.append(f"  {folder}: {counts['clipsWithCharacter']} of {counts['clips']} clips")
        if detection["clipsWithoutCharacter"]:
            lines.append(f"  No character found in: {', '.join(detection['clipsWithoutCharacter'])}")
    for note in result.get("notes") or []:
        lines.append(f"Note: {note}")
    shown =[t for t in (0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)]

    def table(rows, best, default):
        out = ["  strictness  found  missed  wrongly-included  F1"]
        marks = {}
        for row in rows:
            if row["threshold"] in shown or row is best or row is default:
                tag = []
                if row is best:
                    tag.append("best")
                if default is not None and row["threshold"] == default:
                    tag.append("matcher default")
                out.append(f"  {row['threshold']:>10.2f}  {row['found']:>5}  {row['missed']:>6}  {row['wronglyIncluded']:>16}"
                           f"  {row['f1']:.2f}{'  <- ' + ', '.join(tag) if tag else ''}")
                marks[row["threshold"]] = True
        return out

    for character in result["characters"]:
        lines.append("")
        lines.append(f"{character['name']}: {character['candidates']} candidate clips, {character['positives']} should match."
                     f" Reference: {', '.join(character['references'])}")
        not_checked = character.get("notChecked") or []
        should = sum(1 for item in not_checked if item["expected"])
        lines.append(f"  Not checked: {len(not_checked)}"
                     + (f" ({should} should match, {len(not_checked) - should} should not); left out of found, missed"
                        " and wrongly included below" if not_checked else ""))
        by_reason = {}
        for item in not_checked:
            by_reason.setdefault(item["reason"], []).append(item["name"])
        for reason, names in by_reason.items():
            lines.append(f"    {', '.join(names)}: {reason}")
        use = character.get("matcherUse")
        if use:
            lines.append(f"  Matcher: {use['clipsSent']} clips sent in {use['batches']} batches,"
                         f" {use['fromSaved']} answered from saved results.")
        for note in character.get("notes") or []:
            lines.append(f"  Note: {note}")
        if character.get("sweep"):
            lines += table(character["sweep"], character["best"], result["defaultThreshold"])
            at_best = character.get("atBest") or {}
            lines.append(f"  At the best strictness ({character['best']['threshold']:.2f}):")
            lines.append(f"    missed: {', '.join(at_best.get('missed') or []) or 'none'}")
            lines.append(f"    wrongly included: {', '.join(at_best.get('wronglyIncluded') or []) or 'none'}")
    overall = result["overall"]
    if overall["sweep"]:
        lines.append("")
        lines.append(f"All characters together (not checked: {result.get('notCheckedTotal', 0)}, left out of these counts):")
        lines += table(overall["sweep"], overall["best"], result["defaultThreshold"])
    return "\n".join(lines)


def write_result(result, out_dir):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # The detector joins the name when it is not the default, so a head-detector
    # run sits next to the person-detector run instead of replacing it.
    variant = result["matcher"] if result.get("detector", "person") == "person" else f"{result['matcher']}-{result['detector']}"
    stem = f"{answer_key.slug(result['set'])}.{variant}.score"
    json_path, text_path = out_dir / f"{stem}.json", out_dir / f"{stem}.txt"
    text = summary_text(result)
    cache.atomic_write_bytes(json_path, json.dumps(result, indent=1, ensure_ascii=False).encode("utf-8"))
    cache.atomic_write_bytes(text_path, text.encode("utf-8"))
    return json_path, text_path, text


def default_results_dir():
    from amv_audio.config import STATE_DIR

    return Path(STATE_DIR) / "character_search_results"


def score_folder_command(path, settings, out_dir=None, log=print, detector_factory=None, refs=None):
    """Score every set under path (or path itself when it is a set). The
    labelled folder is only read. Results go to out_dir, by default the app's
    own <state dir>\\character_search_results folder."""
    sets = find_sets(path)
    chosen = parse_ref_args(refs)
    if chosen and len(sets) > 1:
        raise ScoringError("--ref can only be used when scoring one set; pass that set's folder.")
    out_dir = Path(out_dir) if out_dir else default_results_dir()
    labelled = Path(path).resolve()
    if out_dir.resolve() == labelled or labelled in out_dir.resolve().parents:
        raise ScoringError(f"Results must not be written inside the labelled folder {labelled}; pick another --out.")
    written = []
    for set_dir in sets:
        engine = Engine(settings, CancelToken(), log=log, detector_factory=detector_factory)
        try:
            started = time.perf_counter()
            result = score_set(set_dir, engine, log, chosen)
            written.append(write_result(finish_result(result, engine, "labelled-folder", time.perf_counter() - started), out_dir))
        finally:
            engine.close()
    return written


def score_key_command(episode, clips_file, key_files, settings, out_dir=None, log=print, detector_factory=None):
    if not Path(episode).is_file():
        raise ScoringError(f"Episode not found: {episode}")
    clips = load_clip_list(clips_file)
    engine = Engine(settings, CancelToken(), log=log, detector_factory=detector_factory)
    try:
        started = time.perf_counter()
        result = score_keys(episode, clips, key_files, engine, log)
        return [write_result(finish_result(result, engine, "answer-key", time.perf_counter() - started),
                             out_dir or default_results_dir())]
    finally:
        engine.close()
