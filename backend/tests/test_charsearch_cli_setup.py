"""When the app's setup never installed what Character Search needs, every job
stops at once with a plain sentence that tells the user where to fix it,
not a developer note with package names (those go in a separate field)."""

import json
import sys
import types

import charsearch_cli
from amv_audio import dependencies, logs


def _run_with_missing(monkeypatch, tmp_path, capsys, command, missing, logged=None):
    if callable(missing):
        monkeypatch.setattr(dependencies, "missing_feature_dependencies", missing)
    else:
        monkeypatch.setattr(dependencies, "missing_feature_dependencies", lambda feature: missing)
    records = logged if logged is not None else []
    monkeypatch.setattr(logs, "add_log", lambda event, message, level="info", details=None: records.append(
        {"event": event, "level": level, "details": details}))
    monkeypatch.setattr(charsearch_cli, "watch_stdin_for_cancel", lambda *args, **kwargs: None)
    # The real module ties this process to its ffmpeg kill job; not wanted in a test run.
    monkeypatch.setitem(sys.modules, "clip_cli", types.ModuleType("clip_cli"))
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"searchId": "s1", "episodeId": "ep-1"}), encoding="utf-8")
    code = charsearch_cli.main([command, "--request", str(request)])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    return code, lines


def test_missing_setup_gives_a_plain_message(monkeypatch, tmp_path, capsys):
    code, lines = _run_with_missing(monkeypatch, tmp_path, capsys, "scan", [("PIL", "Pillow"), ("onnxruntime", "onnxruntime")])

    assert code == 1
    assert len(lines) == 1
    line = lines[0]
    assert line["type"] == "error"
    assert line["searchId"] == "s1" and line["episodeId"] == "ep-1"
    assert line["message"] == charsearch_cli.SETUP_NEEDED_MESSAGE
    assert "Settings" in line["message"]
    for developer_word in ("feature", "charsearch", "Pillow", "onnxruntime"):
        assert developer_word not in line["message"]
    assert line["missing"] == "Pillow, onnxruntime"


def test_search_job_gives_the_same_message(monkeypatch, tmp_path, capsys):
    code, lines = _run_with_missing(monkeypatch, tmp_path, capsys, "search", [("PIL", "Pillow")])

    assert code == 1
    assert lines[-1]["message"] == charsearch_cli.SETUP_NEEDED_MESSAGE


def test_the_app_log_records_what_is_missing(monkeypatch, tmp_path, capsys):
    logged = []
    _run_with_missing(monkeypatch, tmp_path, capsys, "search", [("PIL", "Pillow"), ("scipy", "scipy")], logged)

    assert len(logged) == 1
    assert logged[0]["level"] == "error"
    assert logged[0]["details"] == {"command": "search", "missing": "Pillow, scipy"}


def test_the_app_log_keeps_the_error_when_the_check_itself_fails(monkeypatch, tmp_path, capsys):
    def broken_check(feature):
        raise OSError("metadata folder unreadable")

    logged = []
    code, lines = _run_with_missing(monkeypatch, tmp_path, capsys, "scan", broken_check, logged)

    assert code == 1
    assert lines[-1]["message"] == charsearch_cli.SETUP_NEEDED_MESSAGE
    assert "metadata folder unreadable" in logged[0]["details"]["missing"]
