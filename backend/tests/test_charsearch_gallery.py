"""The head gallery: every saved head of an episode, a look order that keeps
lookalikes together, each head's closest heads, and the saved file being
reused only while it is current.

Built on a fake saved scan (stills, head boxes and fingerprints written the
way the scan writes them); no model is loaded.
"""

import json
import sys
from pathlib import Path

import numpy as np

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch import cache, faces, gallery, jobs  # noqa: E402
from amv_charsearch.matchers.base import ClipNumbers  # noqa: E402
from amv_charsearch.pipeline import Engine, numbers_path, save_numbers  # noqa: E402

HEAD = [60, 30, 100, 90]      # a normal head in a 160 x 120 still
TINY = [10, 10, 14, 14]       # under the "small" junk rule
DIMS = 768


def _person(axis, rng):
    vector = np.zeros(DIMS, dtype=np.float32)
    vector[axis] = 1.0
    return vector + rng.normal(0, 0.01, DIMS).astype(np.float32)


def _scan(tmp_path, people):
    """A saved scan of a fake episode: scene n shows people[n] (0 or 1) in
    each of its 3 stills, plus one tiny junk head in the first still."""
    episode = tmp_path / "episode.mkv"
    episode.write_bytes(b"not really a video" * 100)
    request = {"episodeId": "ep-1", "episode": str(episode), "fps": 24.0, "device": "cpu",
               "cacheRoot": str(tmp_path / "cache"),
               "scenes": [{"index": n, "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(len(people))]}
    engine = Engine(jobs.app_settings(request))
    source, _windows = jobs.episode_source(request)
    source.fingerprint = cache.content_fingerprint(source.path)
    store = engine.store(source)
    rng = np.random.default_rng(1)
    still = np.zeros((120, 160, 3), dtype=np.uint8)
    for spec, person in zip(source.clips, people):
        store.save_frames(spec.key, spec, [(i, spec.start + i * 0.5, still, None) for i in range(3)])
        cutouts = []
        for i in range(3):
            frame = [{"box": HEAD, "cropBox": HEAD, "label": "head", "score": 0.9}]
            if i == 0:
                frame.append({"box": TINY, "cropBox": TINY, "label": "head", "score": 0.9})
            cutouts.append({"index": i, "cutouts": frame})
        store.save_cutouts(spec.key, {"frames": cutouts})
        rows, feats = [], []
        for i in range(3):
            rows.append([i, 0, 2400])
            feats.append(_person(person, rng))
            if i == 0:
                rows.append([i, 1, 16])
                feats.append(_person(5, rng))
        save_numbers(numbers_path(engine.numbers_dir(source.fingerprint), spec.key),
                     ClipNumbers(arrays={"features": np.stack(feats)}, meta={"rows": rows}))
    engine.close()
    return request


def _run(request):
    lines = []
    code = jobs.run_gallery(request, lines.append)
    assert code == 0, lines
    done = lines[-1]
    assert done["type"] == "done"
    return done, json.loads(Path(done["path"]).read_text(encoding="utf-8"))


def test_every_head_is_listed_in_scene_order_with_junk_marked(tmp_path):
    request = _scan(tmp_path, [0, 1, 0, 1])
    done, saved = _run(request)
    heads = saved["heads"]
    assert done["heads"] == len(heads) == 16 and not done["cached"]
    assert [head["scene"] for head in heads] == sorted(head["scene"] for head in heads)
    tiny = [head for head in heads if head["box"] == TINY]
    assert len(tiny) == 4 and all("small" in head["junk"] for head in tiny)
    first = heads[0]
    assert first["cropBox"] == HEAD and first["size"] == [160, 120] and first["junk"] == []
    assert Path(saved["stills"][first["still"]]).is_file()
    # No face check yet: no flags, and the file says so.
    assert "face" not in first and saved["facesDone"] is False
    assert not list(Path(done["path"]).parent.glob("*.part"))


def test_look_order_keeps_lookalikes_together(tmp_path):
    request = _scan(tmp_path, [0, 1, 0, 1, 0])
    _done, saved = _run(request)
    heads = saved["heads"]
    person = {i: (None if head["junk"] else heads[i]["scene"] % 2) for i, head in enumerate(heads)}
    clean = saved["lookOrder"]["clean"]
    assert sorted(clean) == [i for i, head in enumerate(heads) if not head["junk"]]
    runs = [person[i] for i in clean]
    # One change from one person to the other: each person's heads sit together.
    assert sum(1 for a, b in zip(runs, runs[1:]) if a != b) == 1
    assert sorted(saved["lookOrder"]["all"]) == list(range(len(heads)))


def test_similar_lists_the_closest_heads_first(tmp_path):
    request = _scan(tmp_path, [0, 1, 0, 1])
    _done, saved = _run(request)
    heads = saved["heads"]
    first = 0  # person 0, scene 0
    near, scores = saved["similar"][first], saved["similarScores"][first]
    assert first not in near
    assert scores == sorted(scores, reverse=True)
    same_person = {i for i, head in enumerate(heads) if not head["junk"] and head["scene"] % 2 == 0} - {first}
    assert set(near[:len(same_person)]) == same_person
    assert scores[0] > 0.9 and scores[-1] < 0.5


def test_the_saved_gallery_is_reused_until_the_face_check_or_scenes_change(tmp_path):
    request = _scan(tmp_path, [0, 1])
    done, saved = _run(request)
    again, _ = _run(request)
    assert again["cached"] and again["path"] == done["path"]
    keys = [spec.key for spec in jobs.episode_source(request)[0].clips]
    assert gallery.read_saved(done["path"], keys, faces_done=False) is not None
    assert gallery.read_saved(done["path"], keys, faces_done=True) is None   # face check finished since
    assert gallery.read_saved(done["path"], keys[:1], faces_done=False) is None  # scene list changed
    # A file cut short by a power cut is made again.
    Path(done["path"]).write_text('{"version": 1, "heads": [', encoding="utf-8")
    remade, saved_again = _run(request)
    assert not remade["cached"] and len(saved_again["heads"]) == len(saved["heads"])


def test_face_flags_are_added_once_the_episode_is_checked(tmp_path):
    request = _scan(tmp_path, [0, 1])
    engine = Engine(jobs.app_settings(request))
    source, _windows = jobs.episode_source(request)
    source.fingerprint = cache.content_fingerprint(source.path)
    store = engine.store(source)
    folder = faces.faces_dir(store.base, engine.sample_key)
    keys = [spec.key for spec in source.clips]
    # Scene 0: a face in every still's head; scene 1: none (backs of heads).
    for number, key in enumerate(keys):
        frames = [{"index": i, "faces": [[70, 40, 90, 60, 0.9]] if number == 0 else []} for i in range(3)]
        cache.atomic_write_json(folder / f"{key}.json", {"version": faces.VERSION, "clip": key, "frames": frames})
    cache.atomic_write_json(folder / faces.DONE_FILE, {"version": faces.VERSION, "clips": faces.clips_digest(keys)})
    engine.close()
    _done, saved = _run(request)
    heads = saved["heads"]
    assert saved["facesDone"] is True
    normal = [head for head in heads if not head["junk"]]
    assert [head["face"] for head in normal] == [True] * 3 + [False] * 3
    # No-face heads are left out of the default look order, kept in "all".
    clean = set(saved["lookOrder"]["clean"])
    assert all((i in clean) == (head["face"] and not head["junk"]) for i, head in enumerate(heads))


def test_a_missing_episode_is_reported(tmp_path):
    lines = []
    code = jobs.run_gallery({"episodeId": "x", "episode": str(tmp_path / "gone.mkv"), "scenes": [], "fps": 24}, lines.append)
    assert code == 1 and lines[-1]["type"] == "error" and "not found" in lines[-1]["message"]


def test_the_job_program_builds_a_gallery_with_its_input_left_open(tmp_path):
    """The job program started the way the desktop shell starts it: its input
    is a pipe that stays open and is never written. Building (not reusing) a
    gallery loads scipy's compiled maths; on Windows that load froze for good
    while the cancel reader sat in a read on that pipe, so the page spun
    forever (Trix S01E01, 2026-11-15). The job must finish."""
    import subprocess
    import time

    request = _scan(tmp_path, [0, 1, 0, 1, 0])
    request_file = tmp_path / "gallery-request.json"
    request_file.write_text(json.dumps(request), encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    child = subprocess.Popen(
        [sys.executable, "-I", str(BACKEND / "charsearch_cli.py"), "gallery", "--request", str(request_file)],
        cwd=str(BACKEND.parent), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
    )
    deadline = time.monotonic() + 90
    while child.poll() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    if child.poll() is None:
        child.kill()  # a frozen job does not even exit on its own
        child.wait()
        raise AssertionError("The gallery job froze with its input pipe left open (no result after 90 s).")
    lines = [json.loads(line) for line in child.stdout.read().decode("utf-8").splitlines() if line.strip().startswith("{")]
    child.stdin.close()
    assert lines and lines[-1]["type"] == "done", (lines, child.stderr.read().decode("utf-8", "replace")[-2000:])
    assert lines[-1]["cached"] is False and lines[-1]["heads"] > 3
