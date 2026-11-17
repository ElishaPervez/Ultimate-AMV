import pytest

from amv_charsearch import answer_key, cache, frames
from amv_charsearch.matchers import available_matchers, matcher_class


def test_samples_land_at_quarter_half_and_three_quarters():
    assert frames.sample_times(10.0, 14.0) == [11.0, 12.0, 13.0]


def test_sample_positions_are_configurable():
    assert frames.sample_times(0.0, 10.0, (0.1, 0.9)) == [1.0, 9.0]


@pytest.mark.parametrize("positions", [(), (1.5,), (-0.1,)])
def test_bad_sample_positions_are_refused(positions):
    with pytest.raises(ValueError):
        frames.sample_times(0.0, 10.0, positions)


def test_chunks_split_on_big_gaps_and_size():
    targets = [(t, t) for t in (1.0, 2.0, 3.0, 30.0, 31.0)]
    chunks = frames.plan_chunks(targets, max_gap=6.0, max_targets=2)
    assert [[t for t, _ in chunk] for chunk in chunks] == [[1.0, 2.0], [3.0], [30.0, 31.0]]


def test_frames_shrink_to_720p_but_never_grow():
    assert frames.output_size(1920, 1080) == (1280, 720)
    assert frames.output_size(426, 240) == (426, 240)


def test_chunk_command_seeks_before_the_input_and_stops_after_the_last_frame():
    command = frames.chunk_command("ffmpeg", "ep.mkv", [10.0, 14.0], 24.0, 0.0, (1280, 720))
    assert command.index("-ss") < command.index("-i")
    assert command[command.index("-ss") + 1] == "9.000000"
    assert command[command.index("-t") + 1] == "6.000000"
    # A whole frame either side of the wanted time, so a time exactly between
    # two frames can never fall into a gap (that lost 105 of 1131 frames).
    assert "between(t,9.958333,10.041667)" in command[command.index("-vf") + 1]


def test_short_stable_id_matches_the_rust_shell():
    # Same algorithm as downloads.rs short_stable_id; empty input is the
    # FNV offset basis run through no bytes.
    assert cache.short_stable_id([]) == "cbf29ce484"
    assert len(cache.short_stable_id(["a", "b"])) == 10
    assert cache.short_stable_id(["a", "b"]) != cache.short_stable_id(["ab"])


def test_unknown_matcher_names_fail_clearly():
    assert "colour-standin" in available_matchers()
    with pytest.raises(ValueError, match="Unknown matcher 'nope'"):
        matcher_class("nope")


def test_answer_key_matches_by_overlap_not_equality():
    clips = [{"start": 0.0, "end": 4.0}, {"start": 4.0, "end": 6.1}, {"start": 6.1, "end": 9.0}]
    key = [{"start": 3.98, "end": 6.05}]
    assert answer_key.expected_positive(clips, key) == {1}


def test_scoring_arithmetic():
    scores = {0: 0.9, 1: 0.4, 2: 0.7, 3: None}
    result = answer_key.counts_at(scores, positives={0, 1}, threshold=0.5)
    assert (result["found"], result["missed"], result["wronglyIncluded"]) == (1, 1, 1)
    assert result["precision"] == 0.5 and result["recall"] == 0.5
    assert result["notChecked"] == 1


def test_clips_without_a_score_are_neither_missed_nor_correctly_left_out():
    scores = {0: 0.9, 1: None, 2: None, 3: 0.2}
    result = answer_key.counts_at(scores, positives={0, 1}, threshold=0.5)
    assert (result["found"], result["missed"], result["wronglyIncluded"], result["notChecked"]) == (1, 0, 0, 2)
    assert result["recall"] == 1.0
