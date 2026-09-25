"""Placement for ``"node": "auto"`` (spec §11): the formula term by term over
committed load histories, stickiness, the sparse-node rule, and the launch
phase that applies it.

tests/fixtures/node_load/ holds 36 samples a minute apart, newest first,
relative to ``NOW``:

- quiet    31 in-window samples at u = 0.40; 5 older ones at u = 5.0
- bursty   31 in-window samples: 24 at u = 0.25, 7 bursts at u = 2.0
- starved  quiet's load with 1 % memory free inside the window
- sparse   3 in-window samples at u = 0.01, 33 older ones

Scores, verified by hand and pinned below: quiet 0.45, bursty 1.0625,
starved 0.52. sparse is never scored on its 3 samples when a live reading can
be taken.
"""

from __future__ import annotations

import pytest

from magent import nodes
from magent.nodes import LoadSample
from tests.unit._node_fixtures import NOW, seed_history


def _window(nick: str, fixture: str, tmp_path) -> list[LoadSample]:
    seed_history(nick, fixture, nodes_dir=tmp_path)
    return nodes.in_window(nodes.read_load_history(nick, nodes_dir=tmp_path), now=NOW)


def _sample(
    ts: float = NOW,
    *,
    nproc: int = 4,
    load1: float = 1.0,
    total: int = 16000,
    avail: int = 8000,
    mine: int = 0,
) -> LoadSample:
    # load5/load15 deliberately differ from load1: spec §11's u is load1 per
    # core, and a score reading either of the others must not pass unnoticed.
    return LoadSample(
        ts=ts,
        nproc=nproc,
        load1=load1,
        load5=load1 * 3,
        load15=load1 * 3,
        mem_total_mb=total,
        mem_avail_mb=avail,
        my_sessions=mine,
    )


# One load.jsonl row the parser takes; each bad row below differs in ONE field.
_GOOD_ROW = (
    '{"ts":1790000000.0,"nproc":4,"load1":1.6,"load5":1.6,"load15":1.6,'
    '"mem_total_mb":16000,"mem_avail_mb":8000,"my_sessions":1}'
)
_BAD_ROWS = {
    "infinity": _GOOD_ROW.replace('"nproc":4', '"nproc":Infinity'),
    "overflow-to-inf": _GOOD_ROW.replace(
        '"mem_total_mb":16000', '"mem_total_mb":1e400'
    ),
    "int-too-big-for-a-float": _GOOD_ROW.replace(
        '"ts":1790000000.0', '"ts":' + "9" * 401
    ),
    "nan": _GOOD_ROW.replace('"load1":1.6', '"load1":NaN'),
    "numeric-string": _GOOD_ROW.replace('"load1":1.6', '"load1":"1.5"'),
    "bool": _GOOD_ROW.replace('"nproc":4', '"nproc":true'),
    "fractional-count": _GOOD_ROW.replace('"nproc":4', '"nproc":4.9'),
    # A count too big for a float parses as a Python int; the reader must
    # refuse it, or score_node's float arithmetic crashes on it later.
    "count-overflow-nproc": _GOOD_ROW.replace('"nproc":4', '"nproc":' + "9" * 401),
    "count-overflow-mem-avail": _GOOD_ROW.replace(
        '"mem_avail_mb":8000', '"mem_avail_mb":' + "9" * 401
    ),
    "count-overflow-my-sessions": _GOOD_ROW.replace(
        '"my_sessions":1', '"my_sessions":' + "9" * 401
    ),
}


class TestTheLoadHistory:
    @pytest.mark.parametrize(
        ("fixture", "in_window"),
        [("quiet", 31), ("bursty", 31), ("starved", 31), ("sparse", 3)],
    )
    def test_each_fixture_holds_36_samples_and_the_documented_window(
        self, tmp_path, fixture, in_window
    ):
        seed_history("n", fixture, nodes_dir=tmp_path)

        history = nodes.read_load_history("n", nodes_dir=tmp_path)

        assert len(history) == 36
        assert len(nodes.in_window(history, now=NOW)) == in_window

    def test_a_torn_or_foreign_line_is_skipped_not_fatal(self, tmp_path):
        path = seed_history("n", "quiet", nodes_dir=tmp_path)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                'not json\n{"ts": 1}\n[1, 2]\n{"ts": 1790000000.0, "nproc": 4, "lo'
            )

        assert len(nodes.read_load_history("n", nodes_dir=tmp_path)) == 36

    def test_a_line_that_is_not_utf8_is_skipped_not_fatal(self, tmp_path):
        path = nodes.load_path("n", nodes_dir=tmp_path)
        path.parent.mkdir(parents=True)
        good = _GOOD_ROW.encode("utf-8")
        path.write_bytes(good + b"\n\xff\xfe garbage\n" + good + b"\n")

        assert len(nodes.read_load_history("n", nodes_dir=tmp_path)) == 2

    @pytest.mark.parametrize("bad", list(_BAD_ROWS.values()), ids=list(_BAD_ROWS))
    def test_a_row_the_strict_parse_refuses_is_skipped_not_fatal(self, tmp_path, bad):
        path = nodes.load_path("n", nodes_dir=tmp_path)
        path.parent.mkdir(parents=True)
        path.write_text(f"{_GOOD_ROW}\n{bad}\n{_GOOD_ROW}\n", encoding="utf-8")

        history = nodes.read_load_history("n", nodes_dir=tmp_path)

        assert len(history) == 2
        assert all(s.nproc == 4 and s.load1 == 1.6 for s in history)

    def test_the_history_reader_and_the_pull_path_share_one_parse(self):
        from magent import remote_mux

        assert remote_mux._load_sample is nodes._load_sample

    def test_a_node_the_daemon_never_sampled_has_no_history(self, tmp_path):
        assert nodes.read_load_history("never", nodes_dir=tmp_path) == []


class TestEachTermOfTheScore:
    def test_p75_interpolates_linearly_between_ranks(self):
        assert nodes._p75([1.0, 2.0, 3.0, 4.0]) == pytest.approx(3.25)

    def test_p75_of_one_sample_is_that_sample(self):
        assert nodes._p75([5.0]) == 5.0

    def test_the_load_term_is_the_p75_of_load_per_core(self, tmp_path):
        score = nodes.score_node("q", _window("q", "quiet", tmp_path))

        assert score.p75 == pytest.approx(0.40)

    def test_samples_older_than_30_minutes_do_not_count(self, tmp_path):
        # quiet's five old samples sit at u = 5.0: counted, they would spike.
        score = nodes.score_node("q", _window("q", "quiet", tmp_path))

        assert score.samples == 31
        assert score.spike == 0.0

    def test_a_bursty_box_pays_the_spike_penalty_despite_its_lower_p75(self, tmp_path):
        score = nodes.score_node("b", _window("b", "bursty", tmp_path))

        assert score.p75 == pytest.approx(0.25)
        assert score.spike == pytest.approx(0.8125)  # 0.5 * (2.0 - 1.5 * 0.25)

    def test_less_than_15_percent_free_memory_is_penalised(self, tmp_path):
        score = nodes.score_node("s", _window("s", "starved", tmp_path))

        assert score.mem == pytest.approx(0.07)  # 0.5 * (0.15 - 160 / 16000)

    def test_memory_above_15_percent_free_costs_nothing(self, tmp_path):
        assert nodes.score_node("q", _window("q", "quiet", tmp_path)).mem == 0.0

    def test_memory_is_read_from_the_newest_sample_whatever_the_order(self):
        window = [_sample(NOW - 60, avail=8000), _sample(NOW, avail=160)]

        assert nodes.score_node("n", window).mem == pytest.approx(0.07)
        assert nodes.score_node("n", window[::-1]).mem == pytest.approx(0.07)

    def test_an_unknown_memory_total_is_not_a_penalty(self):
        assert nodes.score_node("n", [_sample(total=0, avail=0)]).mem == 0.0

    def test_under_10_percent_free_puts_a_node_below_the_hard_floor(self, tmp_path):
        assert (
            nodes.score_node("s", _window("s", "starved", tmp_path)).below_floor is True
        )
        assert (
            nodes.score_node("q", _window("q", "quiet", tmp_path)).below_floor is False
        )

    def test_exactly_10_percent_free_is_eligible_and_so_is_an_unknown_total(self):
        assert nodes.score_node("n", [_sample(avail=1600)]).below_floor is False
        assert nodes.score_node("n", [_sample(avail=1599)]).below_floor is True
        assert nodes.score_node("n", [_sample(total=0, avail=0)]).below_floor is False

    def test_each_of_my_sessions_adds_five_hundredths(self):
        score = nodes.score_node("n", [_sample(load1=0.0, mine=1)], extra_sessions=2)

        assert score.my_sessions == 3
        assert score.score == pytest.approx(0.15)

    def test_the_load_term_reads_load1_not_load5_or_load15(self):
        sample = LoadSample(
            ts=NOW,
            nproc=4,
            load1=1.0,
            load5=8.0,
            load15=12.0,
            mem_total_mb=16000,
            mem_avail_mb=8000,
            my_sessions=0,
        )

        assert nodes.score_node("n", [sample]).p75 == pytest.approx(0.25)

    def test_a_negative_load_reading_counts_as_idle_never_below_it(self):
        score = nodes.score_node("n", [_sample(load1=-4.0)])

        assert score.p75 == 0.0
        assert score.score == 0.0

    def test_a_negative_free_memory_reading_counts_as_none_free(self):
        score = nodes.score_node("n", [_sample(load1=0.0, avail=-160000)])

        assert score.mem == pytest.approx(0.075)  # 0.5 * 0.15, never more
        assert score.below_floor is True

    def test_a_negative_session_count_counts_as_none(self):
        score = nodes.score_node("n", [_sample(load1=0.0, mine=-5)], extra_sessions=1)

        assert score.my_sessions == 1
        assert score.score == pytest.approx(0.05)

    def test_two_newest_samples_sharing_a_ts_read_as_the_worse_one(self):
        window = [
            _sample(NOW, avail=8000, mine=0),
            _sample(NOW, avail=160, mine=2),
        ]

        for ordered in (window, window[::-1]):
            score = nodes.score_node("n", ordered)
            assert score.mem == pytest.approx(0.07)
            assert score.below_floor is True
            assert score.my_sessions == 2

    def test_a_tie_on_ts_and_memory_reads_the_sample_with_more_sessions(self):
        window = [
            _sample(NOW, load1=0.0, avail=8000, mine=0),
            _sample(NOW, load1=0.0, avail=8000, mine=3),
        ]

        for ordered in (window, window[::-1]):
            score = nodes.score_node("n", ordered)
            assert score.my_sessions == 3
            assert score.score == pytest.approx(0.15)

    def test_a_node_reporting_zero_cores_counts_as_one(self):
        assert nodes.score_node(
            "n", [_sample(nproc=0, load1=0.5)]
        ).p75 == pytest.approx(0.5)

    def test_an_empty_window_cannot_be_scored(self):
        assert nodes.score_node("n", []) is None

    @pytest.mark.parametrize(
        ("fixture", "expected"),
        [("quiet", 0.45), ("bursty", 1.0625), ("starved", 0.52)],
    )
    def test_the_fixture_scores_are_the_documented_ones(
        self, tmp_path, fixture, expected
    ):
        score = nodes.score_node("n", _window("n", fixture, tmp_path))

        assert score.score == pytest.approx(expected)
