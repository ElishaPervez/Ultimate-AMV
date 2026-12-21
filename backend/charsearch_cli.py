"""Character search job and scoring commands.

  python -I backend\\charsearch_cli.py search --request <file.json>
      One search. Prints one JSON object per line on stdout (started,
      progress, clip, log, done | cancelled | error). Write "cancel" and a
      newline to stdin to stop it; it exits within about a second, and is
      force-exited 3 s after the cancel if anything hangs. Exit codes: 0 done,
      1 error, 2 cancelled.
      A request with an "episodes" list is the Character Search page's
      search over many episodes (amv_charsearch/jobs.py).
  python -I backend\\charsearch_cli.py scan --request <file.json>
      The page's background scan of one episode (amv_charsearch/jobs.py).
      Same output and cancel rules; a JSON line on stdin such as
      {"type": "set-search", "searchId": "s1", "characters": [{"images": [...]}]} starts
      scoring each scanned scene against that search.
  python -I backend\\charsearch_cli.py faces --request <file.json>
      The "no face visible" check over a scanned episode's saved stills
      (amv_charsearch/faces.py). Same output and cancel rules; resumes after
      the last saved scene.
  python -I backend\\charsearch_cli.py gallery --request <file.json>
      Every head of one scanned episode for the head gallery
      (amv_charsearch/gallery.py). Prints done {"path": the saved gallery
      file, ...} | cancelled | error. Loads no model; reuses the saved file.
  python -I backend\\charsearch_cli.py gemini --request <file.json>
      The "Gemini (your key)" search (amv_charsearch/gemini_video.py): numbered
      video pieces sent to Google's Gemini Decision 2. Same output and cancel
      rules; a JSON line on stdin such as {"type": "drop-episode", "episodeId":
      "e1"} stops sending that episode. The key comes from ULTIMATE_AMV_GEMINI_KEY (set by the app from
      Windows Credential Manager), never from the request file.
  python -I backend\\charsearch_cli.py gemini-check
      One tiny request that proves the key in ULTIMATE_AMV_GEMINI_KEY works.
      Prints {"type": "key-check", "ok", "code", "message"}.
  python -I backend\\charsearch_cli.py matchers
  python -I backend\\charsearch_cli.py score-folder <labelled set or labelled root> --matcher NAME
  python -I backend\\charsearch_cli.py score-key --episode E --clips C.json --key K.json --matcher NAME
      Both scoring commands exit 0 when every clip was checked, 1 on an
      error, and 3 when the run stopped early (a web matcher's daily limit,
      or a cancel): the result files are still written, marked incomplete.

Runs in its own process, never inside the scene-detection server, so it
neither kills nor is killed by scene detection or previews. It only ever
runs when the user starts a search (nothing is pre-warmed).
"""

import argparse
import json
import os
import sys
import threading
import time

for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_print_lock = threading.Lock()

# Shown on the Character Search page when the app's setup never installed the
# parts it needs (the package names go in the line's "missing" field instead).
SETUP_NEEDED_MESSAGE = (
    "Character Search can't start because the app's AI engine isn't fully installed. "
    "Open Settings, install the CPU or GPU engine under AI Engine, then try again."
)


def emit(payload):
    with _print_lock:
        print(json.dumps(payload), flush=True)


def polled_stdin_lines(interval=0.1):
    """The lines written to stdin, without ever sitting in a read on an empty
    pipe. On Windows a compiled library can freeze for good while it loads if
    another thread is blocked reading the open stdin pipe (numpy did: every
    Gemini search hung before its first piece, 2026-12-19). Here the pipe is
    looked at first and read only once something is in it. Ends when the pipe
    closes; a stdin that is not a pipe is read the plain way."""
    if os.name != "nt":
        yield from iter(sys.stdin.buffer.readline, b"")
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    peek.restype = wintypes.BOOL
    broken_pipe = 109
    try:
        handle = msvcrt.get_osfhandle(0)
    except OSError:
        return
    waiting, pending = wintypes.DWORD(0), b""
    while True:
        if not peek(handle, None, 0, None, ctypes.byref(waiting), None):
            if ctypes.get_last_error() != broken_pipe:
                yield from iter(sys.stdin.buffer.readline, b"")
            return
        if not waiting.value:
            time.sleep(interval)
            continue
        pending += os.read(0, waiting.value)
        *lines, pending = pending.split(b"\n")
        yield from lines


def watch_stdin_for_cancel(token, grace_seconds=3.0, commands=None, poll=False):
    """'cancel' on stdin stops the job; a hung job is force-exited after the
    grace period (its ffmpeg children die with it through the job object).
    End of stdin does NOT cancel, so callers that never write are fine.
    Load any compiled library the job needs (scipy) BEFORE calling this: on
    Windows a library load can freeze for good while this thread is blocked
    reading an open pipe (see gallery.load_native_parts). poll=True has no
    such limit: it never blocks on the pipe (polled_stdin_lines).
    commands: a queue (or anything with put) that receives every other line
    that is a JSON object (the scan job's "set-search", the Gemini job's
    "drop-episode"); other lines are ignored."""
    polled = polled_stdin_lines() if poll else None

    def watch():
        # Read the raw byte stream: clip_cli (imported for its ffmpeg kill
        # job) reconfigures sys.stdin's text layer on import, and a text-layer
        # read already blocked in this thread then never saw "cancel"
        # (measured: the job ran on to the end, 179 s).
        stream = getattr(sys.stdin, "buffer", sys.stdin)
        while True:
            raw = next(polled, None) if poll else stream.readline()
            if raw is None or (not raw and not poll):
                return
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "replace")
            if commands is not None and raw.strip().startswith("{"):
                try:
                    command = json.loads(raw)
                except ValueError:
                    command = None
                if isinstance(command, dict):
                    commands.put(command)
                continue
            if raw.strip().lower() == "cancel":
                token.cancel()

                def force():
                    time.sleep(grace_seconds)
                    token.cancel()
                    os._exit(2)

                threading.Thread(target=force, daemon=True).start()
                return

    threading.Thread(target=watch, name="charsearch-cancel", daemon=True).start()


def _settings_from_args(args):
    from amv_charsearch.pipeline import SearchSettings

    return SearchSettings(
        matcher=args.matcher,
        matcher_settings=json.loads(args.matcher_settings) if args.matcher_settings else {},
        detector=args.detector,
        device=args.device,
        frame_height=args.frame_height,
        workers=args.workers,
    )


def _add_common(parser):
    parser.add_argument("--matcher", default="colour-standin", help="matcher name (see 'matchers')")
    parser.add_argument("--matcher-settings", default="", help="JSON object passed to the matcher")
    parser.add_argument("--detector", default="person", choices=["person", "head"])
    parser.add_argument("--device", default="auto", choices=["auto", "cpu", "gpu"])
    parser.add_argument("--frame-height", type=int, default=720)
    parser.add_argument("--workers", type=int, default=4, help="ffmpeg readers at once")
    parser.add_argument("--out", default="", help="folder for the results files")


def run_gemini_command(args):
    """The two Gemini commands. The key is read once and taken out of this
    process's environment, so no child process (ffmpeg) ever inherits it."""
    from amv_charsearch import gemini_api, gemini_video

    environ = {gemini_api.KEY_ENV: os.environ.pop(gemini_api.KEY_ENV, "")}
    if args.command == "gemini-check":
        code = gemini_video.run_key_check(emit, environ=environ)
        sys.stdout.flush()
        return code
    try:
        with open(args.request, encoding="utf-8") as handle:
            request = json.load(handle)
    except (OSError, ValueError) as error:
        emit({"type": "error", "message": f"Could not read the gemini request: {error}"})
        return 1
    if not isinstance(request, dict):
        emit({"type": "error", "message": "The gemini request must be a JSON object."})
        return 1
    try:
        import clip_cli  # noqa: F401 - its ffmpeg kill job; imported before stdin is watched
    except Exception:  # noqa: BLE001 - best effort, as in the search command
        pass
    try:
        # The compiled libraries this job uses: numpy (frames.py) and the
        # HTTPS ones. Loaded before stdin is watched; poll=True covers any
        # that a worker thread still loads later.
        import ssl  # noqa: F401
        import urllib.request  # noqa: F401

        from amv_charsearch import frames  # noqa: F401
    except Exception:  # noqa: BLE001 - the job reports a missing part itself
        pass
    token = gemini_video.JobToken()
    gemini_video.keep_job_light()
    # JobToken takes the shell's other commands ("drop-episode", "resend") too.
    watch_stdin_for_cancel(token, commands=token, poll=True)
    code = gemini_video.run_gemini_search(request, emit, token, environ=environ)
    token.cancel()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Ultimate AMV character search")
    sub = parser.add_subparsers(dest="command")
    search = sub.add_parser("search", help="run one search (JSON lines out)")
    search.add_argument("--request", required=True, help="path to the request JSON file")
    scan = sub.add_parser("scan", help="scan one episode for the Character Search page (JSON lines out)")
    scan.add_argument("--request", required=True, help="path to the request JSON file")
    faces = sub.add_parser("faces", help="the 'no face visible' check of one scanned episode (JSON lines out)")
    faces.add_argument("--request", required=True, help="path to the request JSON file (same shape as scan)")
    gallery = sub.add_parser("gallery", help="every head of one scanned episode for the head gallery (JSON lines out)")
    gallery.add_argument("--request", required=True, help="path to the request JSON file (same shape as scan)")
    gemini = sub.add_parser("gemini", help="search episodes with Gemini Decision 2 (JSON lines out)")
    gemini.add_argument("--request", required=True, help="path to the request JSON file")
    sub.add_parser("gemini-check", help="check the Gemini key in ULTIMATE_AMV_GEMINI_KEY (one JSON line out)")
    sub.add_parser("matchers", help="list matchers as JSON")
    folder = sub.add_parser("score-folder", help="score a matcher against a folder of labelled clip files")
    folder.add_argument("path", help="one labelled set folder, or the labelled folder holding several sets")
    folder.add_argument("--ref", action="append", default=[],
                        help='reference clips for a character, by file name: "kaguya=3.mp4,17.mp4" (repeatable)')
    _add_common(folder)
    key = sub.add_parser("score-key", help="score a matcher against answer keys for one episode")
    key.add_argument("--episode", required=True)
    key.add_argument("--clips", required=True, help="clip list JSON: the app's scene cache file or [{id,start,end}]")
    key.add_argument("--key", action="append", required=True, help="answer key file (repeat for more characters)")
    _add_common(key)
    args = parser.parse_args(argv)

    if args.command in ("gemini", "gemini-check"):
        # Needs only the standard library and ffmpeg, so it does not wait on
        # the AI engine check below (scene lists come from the app).
        return run_gemini_command(args)

    if args.command in ("search", "scan", "faces", "gallery"):
        import queue

        from amv_charsearch.jobs import run_faces, run_gallery, run_scan, run_search_many
        from amv_charsearch.pipeline import CancelToken
        from amv_charsearch.search import run_search

        try:
            with open(args.request, encoding="utf-8") as handle:
                request = json.load(handle)
        except (OSError, ValueError) as error:
            emit({"type": "error", "message": f"Could not read the {args.command} request: {error}"})
            return 1
        if not isinstance(request, dict):
            emit({"type": "error", "message": f"The {args.command} request must be a JSON object."})
            return 1
        try:
            import clip_cli  # noqa: F401 - its ffmpeg kill job; imported before stdin is watched
        except Exception:  # noqa: BLE001 - best effort, as in frames.tie_to_this_process
            pass
        if args.command == "gallery":
            # Compiled libraries must be loaded before stdin is watched: on
            # Windows, loading scipy's while the reader thread is blocked on
            # the open stdin pipe freezes the job for good (gallery.py).
            try:
                from amv_charsearch.gallery import load_native_parts

                load_native_parts()
            except Exception:  # noqa: BLE001 - a missing scipy is reported by the dependency check below
                pass
        token = CancelToken()
        commands = queue.Queue()
        watch_stdin_for_cancel(token, commands=commands)
        try:
            from amv_audio.dependencies import missing_feature_dependencies

            missing = missing_feature_dependencies("charsearch")
        except Exception as error:  # noqa: BLE001
            missing = [("check", str(error))]
        if missing:
            names = ", ".join(package for _module, package in missing)
            # The page shows a plain sentence; the app log keeps what is
            # missing (or why the check itself failed) for diagnosis.
            try:
                from amv_audio.logs import add_log

                add_log("charsearch.setup.missing", "Character Search could not start: setup incomplete",
                        level="error", details={"command": args.command, "missing": names})
            except Exception:  # noqa: BLE001 - logging must never hide the message below
                pass
            emit({"type": "error", "searchId": request.get("searchId"), "episodeId": request.get("episodeId"),
                  "message": SETUP_NEEDED_MESSAGE, "missing": names})
            return 1
        if args.command == "scan":
            code = run_scan(request, emit, token, commands)
        elif args.command == "faces":
            code = run_faces(request, emit, token)
        elif args.command == "gallery":
            code = run_gallery(request, emit, token)
        elif "episodes" in request:
            code = run_search_many(request, emit, token)
        else:
            code = run_search(request, emit, token)
        # Leave at once: a normal interpreter exit waits for the frame-reader
        # threads, which kept a cancelled job alive for about 3 s. Any ffmpeg
        # still running is killed first (and dies with the job object anyway).
        token.cancel()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)

    if args.command == "matchers":
        from amv_charsearch.matchers import available_matchers, matcher_class

        listing = []
        for name in available_matchers():
            cls = matcher_class(name)
            listing.append({"name": name, "label": cls.label, "standIn": cls.stand_in, "keepsNumbers": cls.keeps_numbers,
                            "usesNetwork": cls.uses_network, "defaultThreshold": cls.default_threshold})
        emit({"type": "matchers", "matchers": listing})
        return 0

    if args.command in ("score-folder", "score-key"):
        from amv_charsearch import evaluate

        def log(message):
            print(message, file=sys.stderr, flush=True)

        try:
            settings = _settings_from_args(args)
            if args.command == "score-folder":
                written = evaluate.score_folder_command(args.path, settings, args.out or None, log, refs=args.ref)
            else:
                written = evaluate.score_key_command(args.episode, args.clips, args.key, settings, args.out or None, log)
        except evaluate.ScoringError as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
        incomplete = False
        for json_path, text_path, summary in written:
            print(summary)
            print(f"Results: {json_path}")
            print(f"Summary: {text_path}")
            print()
            with open(json_path, encoding="utf-8") as handle:
                incomplete = incomplete or bool(json.load(handle).get("incomplete"))
        if incomplete:
            # Exit code 3: results were written, but the run stopped early
            # (daily limit or cancel), so some clips were not checked.
            print("The run stopped early; the result files above cover only the clips checked before it stopped.",
                  file=sys.stderr)
            return 3
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
