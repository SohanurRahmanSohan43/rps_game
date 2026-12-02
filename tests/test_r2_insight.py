"""Tests for R2: Insight (readability verdict, tell detectors, habits, CLI/UI, online exclusion, PTY)."""
from __future__ import annotations

import dataclasses
import fcntl
import io
import os
import pty
import random
import select
import signal
import struct
import sys
import termios
import threading
import time

import pyte
import pytest
from rich.console import Console
from rich.text import Text

from netutil import PASS, ROOM, connected_pair
from rps_game import cli, stats, terminal
from rps_game.dualsetup import DualSetup
from rps_game.engine import MOVES, Match, Move, Outcome, Round, Score, judge
from rps_game.menu import GameConfig
from rps_game.net.errors import NetError
from rps_game.net.game import NetworkOpponent
from rps_game.net.play import play_dual
from rps_game.net.session import GameTerms
from rps_game.oracle import predictability
from rps_game.passkey import Passkey
from rps_game.players import Side
from rps_game.ui import GameUI, Option

R, P, S = Move.ROCK, Move.PAPER, Move.SCISSORS
SLOW = dict(ping_interval=60, first_ping_delay=60, liveness_timeout=600)


# ------------------------------------------------------------------ helpers


def _opp_for(player: Move, outcome: Outcome) -> Move:
    if outcome is Outcome.DRAW:
        return player
    return player.beats if outcome is Outcome.WIN else player.beaten_by


def _make_rounds(pairs: list[tuple[Move, Move]]) -> list[Round]:
    return [Round(p, o, judge(p, o)) for p, o in pairs]


def _make_balanced_rounds(seq: list[Move]) -> list[Round]:
    """Assign outcomes to ``seq`` so no reaction bucket reaches >= 4 samples with >= 60%."""
    # Transition buckets: 0=stay, 1=step_up, 2=step_down.
    # Cycle outcomes differently per transition kind so every bucket stays balanced.
    out_cycle = {
        0: (Outcome.WIN, Outcome.LOSS, Outcome.DRAW),
        1: (Outcome.LOSS, Outcome.DRAW, Outcome.WIN),
        2: (Outcome.DRAW, Outcome.WIN, Outcome.LOSS),
    }
    seen = {0: 0, 1: 0, 2: 0}
    rounds: list[Round] = []
    for i, player in enumerate(seq):
        if i < len(seq) - 1:
            nxt = seq[i + 1]
            kind = 0 if nxt is player else 1 if nxt is player.beaten_by else 2
            outcome = out_cycle[kind][seen[kind] % 3]
            seen[kind] += 1
        else:
            outcome = Outcome.DRAW
        rounds.append(Round(player, _opp_for(player, outcome), outcome))
    return rounds


def _make_ui(*, width: int = 100, height: int = 30, plain: bool = False,
             no_color: bool | None = None, color_system: str | None = "256"):
    out = io.StringIO()
    console = Console(
        file=out,
        width=width,
        height=height,
        force_terminal=False,
        no_color=True if plain else no_color,
        color_system=None if (plain or no_color) else color_system,
    )
    return GameUI(plain=plain, animate=False, console=console), out


# ================================================================== threshold gating


def test_min_rounds_is_8_and_analyze_gates_below_threshold():
    from rps_game import insight

    assert insight.MIN_ROUNDS == 8
    for count in (0, 1, 7):
        rounds = _make_rounds([(R, S)] * count)
        assert insight.analyze(rounds) is None

    for count in (8, 12):
        rounds = _make_rounds([(R, S)] * count)
        report = insight.analyze(rounds)
        assert isinstance(report, insight.InsightReport)
        assert report.rounds == count


@pytest.mark.parametrize("count", [0, 1, 7])
def test_goodbye_hides_insight_below_8_rounds_in_rich_and_plain(count, capsys):
    rounds = _make_rounds([(R, S)] * count)
    session = Score(wins=count)

    ui_rich, out_rich = _make_ui()
    ui_rich.goodbye(session, rounds=rounds)
    rich_text = out_rich.getvalue()
    assert "Insight" not in rich_text
    assert "open book" not in rich_text.lower()

    ui_plain = GameUI(plain=True)
    ui_plain.goodbye(session, rounds=rounds)
    plain_text = capsys.readouterr().out
    assert "Insight" not in plain_text
    assert "open book" not in plain_text.lower()


# ================================================================== exact verdict thresholds


@pytest.mark.parametrize(
    "score, expected",
    [
        (0.0, "Unreadable"),
        (0.3999, "Unreadable"),
        (0.40, "Hard to read"),
        (0.4999, "Hard to read"),
        (0.50, "Readable"),
        (0.6499, "Readable"),
        (0.65, "An open book"),
        (1.0, "An open book"),
    ],
)
def test_verdict_for_exact_boundaries(score, expected):
    from rps_game import insight

    assert insight.verdict_for(score) == expected


def test_analyze_end_to_end_high_vs_low_predictability():
    from rps_game import insight

    # Constant throws -> Oracle quickly locks on -> An open book
    const_rounds = _make_rounds([(R, S)] * 12)
    expected_const = predictability([(r.player, r.opponent) for r in const_rounds])
    assert expected_const >= 0.65
    const_report = insight.analyze(const_rounds)
    assert const_report is not None
    assert const_report.readability == pytest.approx(expected_const)
    assert const_report.verdict == "An open book"

    # Cycling R-P-S -> An open book
    cycle_rounds = _make_rounds([(MOVES[i % 3], S) for i in range(12)])
    expected_cycle = predictability([(r.player, r.opponent) for r in cycle_rounds])
    assert expected_cycle >= 0.65
    cycle_report = insight.analyze(cycle_rounds)
    assert cycle_report is not None
    assert cycle_report.readability == pytest.approx(expected_cycle)
    assert cycle_report.verdict == "An open book"

    # Low-predictability seeded uniform play -> Unreadable (< 0.40)
    rng = random.Random(1)
    rand_rounds = _make_rounds([(rng.choice(MOVES), rng.choice(MOVES)) for _ in range(40)])
    expected_rand = predictability([(r.player, r.opponent) for r in rand_rounds])
    assert expected_rand < 0.40
    rand_report = insight.analyze(rand_rounds)
    assert rand_report is not None
    assert rand_report.readability == pytest.approx(expected_rand)
    assert rand_report.verdict == "Unreadable"


# ================================================================== tell detectors


def test_favourite_throw_detector_triggers_at_45_percent_and_not_below():
    from rps_game import insight

    # Exact 45% (9 / 20 Rock, 6 Paper, 5 Scissors), 2/19 = 10.5% repeats, balanced buckets
    seq_45 = [R, S, R, R, P, R, P, R, S, P, S, P, S, R, P, S, R, R, P, R]
    report_45 = insight.analyze(_make_balanced_rounds(seq_45))
    assert report_45 is not None
    assert len(report_45.tells) == 1
    assert "rock" in report_45.tells[0].lower()
    assert "45%" in report_45.tells[0]

    # Below 45%: 3/8 = 37.5% (3 R, 3 P, 2 S), 2/7 = 28.6% repeats, 7 transitions (<4 in each bucket)
    seq_37 = [R, R, P, P, S, R, S, P]
    rounds_37 = [
        Round(p, _opp_for(p, o), o)
        for p, o in zip(
            seq_37,
            [Outcome.WIN, Outcome.LOSS, Outcome.DRAW, Outcome.WIN,
             Outcome.LOSS, Outcome.DRAW, Outcome.WIN, Outcome.DRAW],
        )
    ]
    report_37 = insight.analyze(rounds_37)
    assert report_37 is not None
    assert report_37.tells == ()

    # Below 45%: 8/18 = 44.4% (8 R, 5 P, 5 S), 2/17 = 11.8% repeats, balanced buckets (<= 3 per outcome/dir)
    seq_44 = [R, R, P, R, S, R, P, R, S, R, S, P, S, P, S, P, R, R]
    # Outcomes chosen so each bucket has >= 4 samples and <= 50% share (no reaction tell):
    outcomes_44 = [
        Outcome.WIN, Outcome.WIN, Outcome.WIN, Outcome.WIN, Outcome.LOSS, Outcome.LOSS,
        Outcome.LOSS, Outcome.LOSS, Outcome.DRAW, Outcome.DRAW, Outcome.DRAW, Outcome.DRAW,
        Outcome.WIN, Outcome.LOSS, Outcome.WIN, Outcome.LOSS, Outcome.DRAW, Outcome.DRAW,
    ]
    rounds_44 = [Round(p, _opp_for(p, o), o) for p, o in zip(seq_44, outcomes_44)]
    report_44 = insight.analyze(rounds_44)
    assert report_44 is not None
    assert not any("rock" in t.lower() or "paper" in t.lower() or "scissors" in t.lower()
                   for t in report_44.tells)

    # Tie at >= 45%: 4 Rock + 4 Paper in 8 rounds -> deterministic MOVES order chooses Rock
    tie_rounds = _make_balanced_rounds([R, P, R, P, R, P, R, P])
    tie_report = insight.analyze(tie_rounds)
    assert tie_report is not None
    assert len(tie_report.tells) == 1
    assert "rock" in tie_report.tells[0].lower()
    assert "50%" in tie_report.tells[0]


def test_repeat_tendency_high_and_avoidance_thresholds():
    from rps_game import insight

    # 1. Repeat >= 50%: 9 rounds, 4 repeats / 8 transitions = 50% (throws 4/3/2 -> 44.4% < 45%)
    seq_rep50 = [R, R, P, P, S, S, R, R, P]
    report_50 = insight.analyze(_make_balanced_rounds(seq_rep50))
    assert report_50 is not None
    assert len(report_50.tells) == 1
    assert "repeat" in report_50.tells[0].lower()
    assert "50%" in report_50.tells[0]

    # 2. Repeat < 50%: 9 rounds, 2 repeats / 8 transitions = 25% -> no repeat tell
    seq_rep25 = [R, R, P, P, S, R, S, R, S]
    report_25 = insight.analyze(_make_balanced_rounds(seq_rep25))
    assert report_25 is not None
    assert report_25.tells == ()

    # 3. Repeat avoidance <= 10% with >= 12 rounds: 12 rounds, 0/11 = 0% repeats, balanced buckets
    seq_12 = [R, P, S, P, R, S, R, P, R, S, P, S]
    out_12 = [
        Outcome.WIN, Outcome.LOSS, Outcome.WIN, Outcome.LOSS, Outcome.DRAW, Outcome.WIN,
        Outcome.LOSS, Outcome.WIN, Outcome.LOSS, Outcome.DRAW, Outcome.DRAW, Outcome.DRAW,
    ]
    rounds_12 = [Round(p, _opp_for(p, o), o) for p, o in zip(seq_12, out_12)]
    report_avoid_12 = insight.analyze(rounds_12)
    assert report_avoid_12 is not None
    assert len(report_avoid_12.tells) == 1
    assert "repeat" in report_avoid_12.tells[0].lower()

    # 4. Repeat avoidance <= 10% with 11 rounds ONLY: must NOT trigger
    report_avoid_11 = insight.analyze(rounds_12[:11])
    assert report_avoid_11 is not None
    assert report_avoid_11.tells == ()

    # 5. > 10% repeat with >= 12 rounds (2/11 = 18.2%) must NOT trigger repeat avoidance
    seq_rep18 = [R, R, P, S, P, P, R, S, R, P, S, R]
    out_rep18 = [
        Outcome.DRAW, Outcome.WIN, Outcome.LOSS, Outcome.WIN, Outcome.DRAW, Outcome.LOSS,
        Outcome.WIN, Outcome.LOSS, Outcome.WIN, Outcome.LOSS, Outcome.DRAW, Outcome.DRAW,
    ]
    rounds_rep18 = [Round(p, _opp_for(p, o), o) for p, o in zip(seq_rep18, out_rep18)]
    report_rep18 = insight.analyze(rounds_rep18)
    assert report_rep18 is not None
    assert not any("repeat" in t.lower() for t in report_rep18.tells)


@pytest.mark.parametrize("target_outcome", [Outcome.LOSS, Outcome.WIN, Outcome.DRAW])
@pytest.mark.parametrize("reaction_idx", [0, 1, 2])
def test_reaction_after_outcome_triggers_with_4_samples_and_60_percent(target_outcome, reaction_idx):
    from rps_game import insight

    # Build a 12-round game where:
    # - throws are 4 R, 4 P, 4 S (33.3% < 45% -> no favourite tell)
    # - 2 or 3 repeats out of 11 (18.2% or 27.3% -> outside <=10% and >=50%, no repeat tell)
    # - target_outcome appears 5 times (indices 0..4), with 3 matching `reaction_idx` (60%)
    #   and 2 taking other reactions; remaining 6 transitions use other outcomes (3 each < 4).
    other_outcomes = [o for o in (Outcome.LOSS, Outcome.WIN, Outcome.DRAW) if o is not target_outcome]

    def next_move(m: Move, idx: int) -> Move:
        return m if idx == 0 else m.beaten_by if idx == 1 else m.beats

    patterns = {
        0: ([0, 1, 0, 1, 0], [1, 1, 1, 1, 1, 1]),  # 3/5 stay (60%), 3/11 repeats, 4R/4P/4S
        1: ([1, 1, 0, 1, 2], [1, 1, 0, 1, 1, 1]),  # 3/5 step_up (60%), 2/11 repeats, 4R/4P/4S
        2: ([2, 2, 0, 2, 1], [1, 0, 1, 2, 1, 1]),  # 3/5 step_down (60%), 2/11 repeats, 4R/4P/4S
    }
    target_reactions, filler_reactions = patterns[reaction_idx]

    seq = [R]
    outcomes: list[Outcome] = []
    for step in target_reactions:
        outcomes.append(target_outcome)
        seq.append(next_move(seq[-1], step))
    for i, step in enumerate(filler_reactions):
        outcomes.append(other_outcomes[i % 2])  # 3 each -> < 4 samples
        seq.append(next_move(seq[-1], step))
    outcomes.append(other_outcomes[0])  # final round has no transition

    rounds = [Round(p, _opp_for(p, o), o) for p, o in zip(seq, outcomes)]
    assert max(seq.count(m) for m in MOVES) / len(rounds) < 0.45
    rep_rate = sum(1 for a, b in zip(seq, seq[1:]) if a is b) / (len(rounds) - 1)
    assert 0.10 < rep_rate < 0.50

    report = insight.analyze(rounds)
    assert report is not None
    assert len(report.tells) == 1
    tell_lower = report.tells[0].lower()
    assert target_outcome.value in tell_lower
    assert "60%" in report.tells[0]


def test_reaction_does_not_trigger_below_4_samples_or_below_60_percent():
    from rps_game import insight

    # 3 losses all followed by step_up (100% share, but only 3 samples < 4);
    # 3 wins, 3 draws; balanced throws (3R, 4P, 3S -> 40% < 45%); 2/9 repeats -> NO tells.
    seq = [R, P, S, R, P, S, S, R, P, P]
    outcomes = [
        Outcome.LOSS, Outcome.LOSS, Outcome.LOSS,
        Outcome.WIN, Outcome.WIN, Outcome.WIN,
        Outcome.DRAW, Outcome.DRAW, Outcome.DRAW,
        Outcome.DRAW,
    ]
    rounds = [Round(p, _opp_for(p, o), o) for p, o in zip(seq, outcomes)]
    report = insight.analyze(rounds)
    assert report is not None
    assert report.tells == ()

    # 4 losses: 2 stay, 2 step_up (50% < 60%); balanced throws (4R, 3P, 3S); 2/9 repeats -> does NOT trigger
    seq2 = [R, R, P, P, S, R, S, P, S, R]
    outcomes2 = [
        Outcome.LOSS, Outcome.LOSS, Outcome.LOSS, Outcome.LOSS,  # stay, step_up, stay, step_up -> 2/4 = 50%
        Outcome.WIN, Outcome.WIN, Outcome.WIN,
        Outcome.DRAW, Outcome.DRAW,
        Outcome.DRAW,
    ]
    rounds2 = [Round(p, _opp_for(p, o), o) for p, o in zip(seq2, outcomes2)]
    report2 = insight.analyze(rounds2)
    assert report2 is not None
    assert report2.tells == ()


@pytest.mark.parametrize("seed, count", [(1, 40), (42, 60)])
def test_random_seeded_game_produces_no_strong_tells(seed, count):
    from rps_game import insight

    rng = random.Random(seed)
    rounds = _make_rounds([(rng.choice(MOVES), rng.choice(MOVES)) for _ in range(count)])
    report = insight.analyze(rounds)
    assert report is not None
    assert report.tells == ()


def test_more_than_two_tells_keeps_top_two_strongest_first():
    from rps_game import insight

    # Construct a 10-round game where:
    # - 10/10 = 100% Rock (favourite strength = 1.0)
    # - 9/9 = 100% repeat (repeat strength = 1.0)
    # - 5 losses before transitions, 5/5 = 100% stay? Let us differentiate strengths:
    # 7/10 = 70% Rock (favourite strength = 0.70)
    # 6/9 = 66.7% repeat (repeat strength = 0.667)
    # 4/4 = 100% stay after loss (after_loss strength = 1.0)
    # 4/5 = 80% stay? Wait: 4 after_loss (100% stay) + 5 after_win (4/5 = 80% step_up? Let us check!).
    # Build explicitly:
    # Round 0..3: LOSS -> stay (R, R, R, R -> 4 losses, 4 stays = 100% after_loss!)
    # Round 4..8: WIN -> 4 step_up (R->P, P->S, S->R, R->P? Wait: if 4 stays on LOSS and 1 stay elsewhere -> 5/9 = 55.6% repeat!)
    # Let us check strengths:
    # after_loss: 4/4 = 100% (strength 1.0)
    # after_win: 4/5 = 80% (strength 0.8)
    # favourite: let R appear 5/10 = 50% (strength 0.5)
    # repeat: 5/9 = 55.6% (strength 0.556)
    # Expected top 2: after_loss (1.0) first, after_win (0.8) second!
    seq = [R, R, R, R, R, P, S, R, P, P]
    # Transitions:
    # 0->1: R->R (stay)  [LOSS]
    # 1->2: R->R (stay)  [LOSS]
    # 2->3: R->R (stay)  [LOSS]
    # 3->4: R->R (stay)  [LOSS]  -> after_loss = [4, 0, 0] -> 100%
    # 4->5: R->P (up)    [WIN]
    # 5->6: P->S (up)    [WIN]
    # 6->7: S->R (up)    [WIN]
    # 7->8: R->P (up)    [WIN]
    # 8->9: P->P (stay)  [WIN]   -> after_win = [1, 4, 0] -> 80%
    outcomes = [
        Outcome.LOSS, Outcome.LOSS, Outcome.LOSS, Outcome.LOSS,
        Outcome.WIN, Outcome.WIN, Outcome.WIN, Outcome.WIN, Outcome.WIN,
        Outcome.DRAW,
    ]
    rounds = [Round(p, _opp_for(p, o), o) for p, o in zip(seq, outcomes)]
    # throws: R=6(60%), P=3, S=1; repeat=5/9(55.6%); after_loss=4/4(100%); after_win=4/5(80%)
    report = insight.analyze(rounds)
    assert report is not None
    assert len(report.tells) == 2
    assert "loss" in report.tells[0].lower() and "100%" in report.tells[0]
    assert "win" in report.tells[1].lower() and "80%" in report.tells[1]


def test_insight_report_lines_and_dataclasses():
    from rps_game import insight

    assert dataclasses.is_dataclass(insight.Tell)
    assert dataclasses.is_dataclass(insight.InsightReport)
    tell = insight.Tell(kind="favourite", strength=0.75, text="You favour rock 75% of the time.")
    with pytest.raises(dataclasses.FrozenInstanceError):
        tell.strength = 0.5  # type: ignore[misc]

    # Report with 2 tells -> 3 lines
    rounds_high = _make_rounds([(R, S)] * 10)
    rep_high = insight.analyze(rounds_high)
    assert rep_high is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        rep_high.verdict = "Nope"  # type: ignore[misc]
    lines_high = rep_high.lines()
    assert isinstance(lines_high, tuple)
    assert 2 <= len(lines_high) <= 3
    assert "Insight" in lines_high[0]
    assert rep_high.verdict in lines_high[0]
    assert lines_high[1:] == rep_high.tells

    # Report with 0 tells -> 2 lines (verdict + neutral/light-touch line)
    rng = random.Random(1)
    rounds_low = _make_rounds([(rng.choice(MOVES), rng.choice(MOVES)) for _ in range(40)])
    rep_low = insight.analyze(rounds_low)
    assert rep_low is not None
    assert rep_low.tells == ()
    lines_low = rep_low.lines()
    assert isinstance(lines_low, tuple)
    assert len(lines_low) == 2
    assert "Insight" in lines_low[0] and rep_low.verdict in lines_low[0]
    assert lines_low[1].strip()


# ================================================================== extract_habits & stats v1


def test_extract_habits_empty_single_and_all_transitions():
    from rps_game import insight

    empty = insight.extract_habits([])
    assert empty == {
        "throws": [0, 0, 0],
        "after_loss": [0, 0, 0],
        "after_win": [0, 0, 0],
        "after_draw": [0, 0, 0],
    }

    single = insight.extract_habits([Round(P, R, Outcome.WIN)])
    assert single == {
        "throws": [0, 1, 0],
        "after_loss": [0, 0, 0],
        "after_win": [0, 0, 0],
        "after_draw": [0, 0, 0],
    }

    # 10 rounds covering all 9 transition cells (stay, step_up, step_down) x (loss, win, draw),
    # plus a final round whose outcome must NOT create a transition.
    # Moves:
    # 0: R [LOSS] -> 1: R (stay)
    # 1: R [LOSS] -> 2: P (step_up: R.beaten_by)
    # 2: P [LOSS] -> 3: R (step_down: P.beats)
    # 3: R [WIN]  -> 4: R (stay)
    # 4: R [WIN]  -> 5: P (step_up)
    # 5: P [WIN]  -> 6: R (step_down)
    # 6: R [DRAW] -> 7: R (stay)
    # 7: R [DRAW] -> 8: P (step_up)
    # 8: P [DRAW] -> 9: S (step_up again -> after_draw step_up=2, step_down=0, let us instead do P->R step_down and add S!)
    # Let us include S explicitly so throws has all 3 moves too:
    # 8: P [DRAW] -> 9: R (step_down)
    # 9: R [WIN]  -> 10: S (step_down: R.beats)
    # 10: S [LOSS] (final round - no transition!)
    seq = [R, R, P, R, R, P, R, R, P, R, S]
    outs = [
        Outcome.LOSS, Outcome.LOSS, Outcome.LOSS,
        Outcome.WIN, Outcome.WIN, Outcome.WIN,
        Outcome.DRAW, Outcome.DRAW, Outcome.DRAW,
        Outcome.WIN,
        Outcome.LOSS,
    ]
    rounds = [Round(p, _opp_for(p, o), o) for p, o in zip(seq, outs)]
    habits = insight.extract_habits(rounds)
    assert habits == {
        "throws": [7, 3, 1],
        "after_loss": [1, 1, 1],
        "after_win": [1, 1, 2],
        "after_draw": [1, 1, 1],
    }


def test_stats_file_version_is_v2_and_loads_v1_compat(isolated_stats):
    import json

    assert stats.FILE_VERSION == 2
    v1_payload = {
        "version": 1,
        "wins": 4,
        "losses": 2,
        "draws": 1,
        "matches_won": 1,
        "matches_lost": 0,
        "best_streak": 3,
        "sessions": 2,
        "moves": {"rock": 4, "paper": 3},
    }
    isolated_stats.write_text(json.dumps(v1_payload), encoding="utf-8")
    loaded = stats.load()
    assert (loaded.wins, loaded.losses, loaded.draws, loaded.sessions) == (4, 2, 1, 2)
    assert loaded.moves == {"rock": 4, "paper": 3}


# ================================================================== cli & ui integration + online exclusion


def test_run_game_collects_rounds_for_complete_and_interrupted_games():
    class FixedOpp:
        name = "Fixed"

        def play(self, own):
            return S

        def record(self, rnd):
            pass

    class CompleteUI:
        plain = True

        def __init__(self, moves):
            self._moves = iter(moves)

        def intro(self, **_): ...
        def start_round(self, *_): ...
        def end_round(self): ...
        def ask_move(self): return next(self._moves)
        def show_round(self, *_): ...

    # Complete fixed-round game (8 rounds)
    res_done = cli.run_game(
        CompleteUI([R, P, S, R, P, S, R, P]),
        GameConfig(difficulty="easy", rounds=8),
        save=False,
        opponent=FixedOpp(),
    )
    assert not res_done.interrupted
    assert isinstance(res_done.rounds, tuple)
    assert len(res_done.rounds) == 8
    assert res_done.rounds[0] == Round(R, S, Outcome.WIN)
    assert res_done.rounds[1] == Round(P, S, Outcome.LOSS)
    assert res_done.rounds[2] == Round(S, S, Outcome.DRAW)

    # Interrupted game on round 4 after 3 completed rounds
    class InterruptUI(CompleteUI):
        def ask_move(self):
            m = next(self._moves, None)
            if m is None:
                raise KeyboardInterrupt
            return m

    res_int = cli.run_game(
        InterruptUI([R, R, R]),
        GameConfig(difficulty="easy"),
        save=False,
        opponent=FixedOpp(),
    )
    assert res_int.interrupted is True
    assert isinstance(res_int.rounds, tuple)
    assert len(res_int.rounds) == 3
    assert all(r == Round(R, S, Outcome.WIN) for r in res_int.rounds)


def test_play_direct_shows_insight_only_on_results_screen(monkeypatch, capsys):
    # 8 predictable rounds -> Insight on results screen ONLY, never during round play
    answers = iter(["r"] * 8)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    assert cli.main(["-d", "easy", "-r", "8", "--plain", "--no-save"]) == 0
    out = capsys.readouterr().out
    assert "\x1b[" not in out
    before_results, sep, results = out.partition("Thanks for playing!")
    assert sep == "Thanks for playing!"
    assert "Insight" not in before_results
    assert "Insight" in results
    assert "An open book" in results

    # 5 rounds (< 8) -> NO Insight anywhere
    answers5 = iter(["r"] * 5)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers5))
    assert cli.main(["-d", "easy", "-r", "5", "--plain", "--no-save"]) == 0
    out5 = capsys.readouterr().out
    assert "Insight" not in out5


def test_run_menu_passes_rounds_to_goodbye_for_normal_and_interrupted(monkeypatch, capsys):
    # Normal exit after 8-round single-player game, then Exit menu
    configs = iter([GameConfig(difficulty="easy", rounds=8), None])
    monkeypatch.setattr(cli, "select_game", lambda _ui: next(configs))
    answers = iter(["r"] * 8)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    assert cli.main(["--plain", "--no-save"]) == 0
    out = capsys.readouterr().out
    before_results, sep, results = out.partition("Game over")
    assert sep == "Game over"
    assert "Insight" not in before_results
    assert "Insight" in results
    assert "An open book" in results

    # Interrupted exit after playing 8 rounds in unlimited mode (9th raises KeyboardInterrupt)
    monkeypatch.setattr(cli, "select_game", lambda _ui: GameConfig(difficulty="easy"))
    moves_then_interrupt = iter(["r"] * 8)

    def ask_or_interrupt(_prompt=""):
        val = next(moves_then_interrupt, None)
        if val is None:
            raise KeyboardInterrupt
        return val

    monkeypatch.setattr("builtins.input", ask_or_interrupt)
    assert cli.main(["--plain", "--no-save"]) == 0
    out_int = capsys.readouterr().out
    assert "Insight" in out_int
    assert "An open book" in out_int


def test_rich_goodbye_renders_insight_dim_and_plain_has_no_ansi(capsys):
    from rps_game import insight

    rounds = _make_rounds([(R, S)] * 8)
    session = Score(wins=8)
    report = insight.analyze(rounds)
    assert report is not None

    # Rich console capture: Insight lines exist and use dim ANSI (\x1b[2m)
    ui_rich, out_rich = _make_ui()
    rich_parts, plain_parts = ui_rich._results_header(
        session, None, None, None, insight=report.lines()
    )
    insight_texts = [
        item for item in rich_parts
        if isinstance(item, Text) and item.plain in report.lines()
    ]
    assert len(insight_texts) == len(report.lines())
    assert all("dim" in str(item.style) for item in insight_texts)

    ui_rich.goodbye(session, rounds=rounds)
    raw_rich = out_rich.getvalue()
    assert "\x1b[2m" in raw_rich
    for line in report.lines():
        assert line in Text.from_ansi(raw_rich).plain

    # Plain mode: clean text, no ANSI
    ui_plain = GameUI(plain=True)
    ui_plain.goodbye(session, rounds=rounds)
    raw_plain = capsys.readouterr().out
    assert "\x1b[" not in raw_plain
    for line in report.lines():
        assert line in raw_plain


def _bot_moves(*moves):
    def run(opp):
        try:
            for m in moves:
                theirs = opp.play(m)
                opp.record(Round(m, theirs, judge(m, theirs)))
            deadline = time.monotonic() + 5
            while opp.error is None and time.monotonic() < deadline:
                time.sleep(0.02)
        except NetError:
            pass
        finally:
            opp.close()
    return run


def test_online_play_dual_and_results_menu_never_show_insight(monkeypatch, capsys):
    # 1. Plain online game of 10 identical throws -> ZERO Insight lines
    host, join, _ = connected_pair(terms=GameTerms(rounds=10))
    inputs = iter(["r"] * 10 + ["2"])  # 2 = Back to the menu
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))
    t = threading.Thread(
        target=lambda: _bot_moves(*([S] * 10))(NetworkOpponent(join, **SLOW)),
        daemon=True,
    )
    t.start()
    play_dual(
        GameUI(plain=True),
        DualSetup("host", "Sohan", Passkey(PASS), Side.LEFT, ROOM, rounds=10),
        host,
        run_game=cli.run_game,
        **SLOW,
    )
    t.join(10)
    assert not t.is_alive()
    plain_out = capsys.readouterr().out
    assert "You won the game 10-0!" in plain_out
    assert "Insight" not in plain_out
    assert "open book" not in plain_out.lower()

    # 2. Rich online game of 10 identical throws -> ZERO Insight lines
    ui_rich, out_rich = _make_ui()
    pending = iter(["r"] * 10 + [terminal.KEY_DOWN, terminal.KEY_ENTER])

    def read_key(timeout=None):
        if timeout == 0:
            return None
        return next(pending, None)

    monkeypatch.setattr(terminal, "is_interactive", lambda: True)
    monkeypatch.setattr(terminal, "flush_input", lambda: None)
    monkeypatch.setattr(terminal, "read_key", read_key)

    host2, join2, _ = connected_pair(terms=GameTerms(rounds=10))
    t2 = threading.Thread(
        target=lambda: _bot_moves(*([S] * 10))(NetworkOpponent(join2, **SLOW)),
        daemon=True,
    )
    t2.start()
    play_dual(
        ui_rich,
        DualSetup("host", "Sohan", Passkey(PASS), Side.LEFT, ROOM, rounds=10),
        host2,
        run_game=cli.run_game,
        **SLOW,
    )
    t2.join(10)
    assert not t2.is_alive()
    rich_out = Text.from_ansi(out_rich.getvalue()).plain
    assert "You won the game 10-0!" in rich_out
    assert "Insight" not in rich_out
    assert "open book" not in rich_out.lower()

    # 3. Direct ui.results_menu check -> no insight parameter/output
    ui_menu, out_menu = _make_ui()
    monkeypatch.setattr(terminal, "is_interactive", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")
    match = Match(max_rounds=10)
    session = Score()
    for _ in range(10):
        rnd = match.play(R, S)
        session.record(rnd.outcome)
    choice = ui_menu.results_menu("Game over", session, match, [Option("Back", "back")])
    assert choice == "back"
    assert "Insight" not in out_menu.getvalue()


# ================================================================== real-terminal PTY / pyte tests


class _PtyDriver:
    """Drive a real child Python/rps process inside a POSIX PTY and feed pyte."""

    def __init__(self, tmp_path, cols: int, rows: int, cli_argv: list[str],
                 cpu_moves: list[str]) -> None:
        self.cols = cols
        self.rows = rows
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.raw = bytearray()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            env = {
                "TERM": "xterm-256color",
                "RPS_STATS_FILE": str(tmp_path / "stats.json"),
                "RPS_SETTINGS_FILE": str(tmp_path / "settings.json"),
                "RPS_IDENTITY_FILE": str(tmp_path / "identity.json"),
            }
            for k, v in env.items():
                os.environ[k] = v
            os.environ.pop("NO_COLOR", None)
            os.environ.pop("COLORTERM", None)
            script = (
                "from rps_game import cli\n"
                "from rps_game.engine import Move\n"
                f"seq = iter({cpu_moves!r})\n"
                "class Fixed:\n"
                "    def choose(self, h):\n"
                "        return Move.parse(next(seq))\n"
                "cli.create_strategy = lambda _d: Fixed()\n"
                f"raise SystemExit(cli.main({cli_argv!r}))\n"
            )
            os.execv(sys.executable, [sys.executable, "-c", script])
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def pump(self, duration: float = 0.2) -> None:
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.fd], [], [], 0.05)
            if self.fd in ready:
                try:
                    chunk = os.read(self.fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                self.raw.extend(chunk)
                self.stream.feed(chunk)

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self.screen.display)

    def wait_for(self, needle: str, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(0.1)
            if needle in self.text():
                return True
        return False

    def drain(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.fd], [], [], 0.05)
            if self.fd not in ready:
                break
            try:
                chunk = os.read(self.fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self.raw.extend(chunk)
            self.stream.feed(chunk)

    def wait_exit(self, timeout: float = 5.0) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(0.05)
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid != 0:
                self.drain(0.5)
                return os.waitstatus_to_exitcode(status)
        raise AssertionError("child process did not exit in time")

    def send(self, keys: str | bytes) -> None:
        os.write(self.fd, keys.encode() if isinstance(keys, str) else keys)

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            pid, _ = os.waitpid(self.pid, os.WNOHANG)
            if pid == 0:
                os.kill(self.pid, signal.SIGKILL)
                os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX pty test")
@pytest.mark.parametrize("cols, rows", [(80, 24), (81, 39)])
def test_pty_rich_shows_insight_at_8_rounds_and_hides_at_5(tmp_path, cols, rows):
    # 1. 8 rounds -> Insight appears on results screen only (and with dim styling)
    drv8 = _PtyDriver(
        tmp_path,
        cols,
        rows,
        ["-d", "easy", "-r", "8", "--no-animation", "--no-save"],
        ["s"] * 8,
    )
    try:
        for round_num in range(1, 9):
            assert drv8.wait_for(f"Round {round_num} of 8")
            assert "Insight" not in drv8.text()
            drv8.send("r")
            assert drv8.wait_for("YOU WIN!")
            assert "Insight" not in drv8.text()
        assert drv8.wait_for("Thanks for playing!")
        assert drv8.wait_for("Insight:")
        assert drv8.wait_for("An open book")
        assert drv8.wait_exit() == 0
        screen_text = drv8.text()
        assert "Insight:" in screen_text
        assert "An open book" in screen_text
        raw_str = drv8.raw.decode("utf-8", errors="replace")
        idx = raw_str.rfind("Insight:")
        assert idx != -1
        prefix = raw_str[max(0, idx - 80):idx]
        assert "\x1b[2m" in prefix
        assert "\x1b[0m" not in prefix.split("\x1b[2m")[-1]
        # Every rendered line fits within terminal columns
        assert all(len(line) <= cols for line in drv8.screen.display)
    finally:
        drv8.close()

    # 2. 5 rounds -> NO Insight on results screen
    drv5 = _PtyDriver(
        tmp_path,
        cols,
        rows,
        ["-d", "easy", "-r", "5", "--no-animation", "--no-save"],
        ["s"] * 5,
    )
    try:
        for round_num in range(1, 6):
            assert drv5.wait_for(f"Round {round_num} of 5")
            drv5.send("r")
            assert drv5.wait_for("YOU WIN!")
        assert drv5.wait_for("Thanks for playing!")
        assert drv5.wait_exit() == 0
        assert "Insight" not in drv5.text()
        assert "open book" not in drv5.text().lower()
    finally:
        drv5.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX pty test")
@pytest.mark.parametrize("cols, rows", [(80, 24), (81, 39)])
def test_pty_plain_shows_insight_at_8_rounds_and_hides_at_5(tmp_path, cols, rows):
    drv8 = _PtyDriver(
        tmp_path,
        cols,
        rows,
        ["-d", "easy", "-r", "8", "--plain", "--no-save"],
        ["s"] * 8,
    )
    try:
        assert drv8.wait_for("Round 1 of 8")
        for round_num in range(1, 9):
            assert drv8.wait_for(f"Round {round_num} of 8")
            drv8.send("r\n")
        assert drv8.wait_for("Thanks for playing!")
        assert drv8.wait_for("An open book")
        assert drv8.wait_exit() == 0
        raw_text = drv8.raw.decode("utf-8", errors="replace")
        screen_text = drv8.text()
        before, sep, after = raw_text.partition("Thanks for playing!")
        assert sep == "Thanks for playing!"
        assert "Insight" not in before
        assert "Insight:" in screen_text
        assert "An open book" in screen_text
        assert "Insight:" in after
        assert "An open book" in after
        # Plain mode prints Insight lines unstyled (no ANSI escapes on Insight lines, no color/box art)
        insight_lines = [line for line in after.splitlines() if "Insight:" in line]
        assert insight_lines and all("\x1b[" not in line for line in insight_lines)
        assert "\x1b[3" not in raw_text and "\x1b[9" not in raw_text and "╭" not in raw_text
    finally:
        drv8.close()

    drv5 = _PtyDriver(
        tmp_path,
        cols,
        rows,
        ["-d", "easy", "-r", "5", "--plain", "--no-save"],
        ["s"] * 5,
    )
    try:
        assert drv5.wait_for("Round 1 of 5")
        for round_num in range(1, 6):
            assert drv5.wait_for(f"Round {round_num} of 5")
            drv5.send("r\n")
        assert drv5.wait_for("Thanks for playing!")
        assert drv5.wait_exit() == 0
        raw_text5 = drv5.raw.decode("utf-8", errors="replace")
        assert "Insight" not in drv5.text()
        assert "Insight" not in raw_text5
        assert "\x1b[3" not in raw_text5 and "\x1b[9" not in raw_text5 and "╭" not in raw_text5
    finally:
        drv5.close()
