"""The Oracle: it must punish habits, not be exploitable, and never peek."""
import random

import pytest

from rps_game import cli, menu
from rps_game.engine import MOVES, Move, Outcome, Round, judge
from rps_game.oracle import Oracle, OracleStrategy, predictability
from rps_game.players import CpuOpponent
from rps_game.strategies import DIFFICULTIES, create_strategy

R, P, S = Move.ROCK, Move.PAPER, Move.SCISSORS


def simulate(player, rounds=150, seed=1, noise=0.0):
    """Play ``player`` against the Oracle; return (oracle wins, player wins, draws) as shares."""
    cpu = CpuOpponent(OracleStrategy(noise=noise, rng=random.Random(seed)))
    rng, history = random.Random(seed + 99), []                  # history: (their throw, oracle's)
    tally = {Outcome.LOSS: 0, Outcome.WIN: 0, Outcome.DRAW: 0}
    for i in range(rounds):
        mine = player(history, rng, i)
        theirs = cpu.play(mine)
        outcome = judge(mine, theirs)                            # from the human's side
        tally[outcome] += 1
        cpu.record(Round(mine, theirs, outcome))
        history.append((mine, theirs))
    return tuple(tally[o] / rounds for o in (Outcome.LOSS, Outcome.WIN, Outcome.DRAW))


HABITS = {
    "constant rock": lambda h, r, i: R,
    "cycle R-P-S": lambda h, r, i: MOVES[i % 3],
    "win-stay lose-shift": lambda h, r, i: (
        (h[-1][0] if judge(h[-1][0], h[-1][1]) is Outcome.WIN else h[-1][1].beaten_by)
        if h else R),
    "counter the computer's last throw": lambda h, r, i: h[-1][1].beaten_by if h else R,
    "copy the throw that just beat me": lambda h, r, i: (
        h[-1][1] if judge(h[-1][0], h[-1][1]) is Outcome.LOSS else h[-1][0]) if h else R,
}


@pytest.mark.parametrize("name", HABITS)
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_any_mechanical_habit_is_found_and_punished(name, seed):
    oracle_wins, player_wins, _ = simulate(HABITS[name], 150, seed)
    assert oracle_wins >= 0.85, f"{name}: only {oracle_wins:.2f}"
    assert player_wins <= 0.08


def test_a_favourite_throw_is_enough_to_lose_more_than_you_win():
    oracle, player = [], []
    for seed in range(1, 6):
        o, p, _ = simulate(lambda h, r, i: R if r.random() < 0.6 else r.choice(MOVES), 150, seed)
        oracle.append(o); player.append(p)
    assert sum(oracle) / 5 >= 0.5 and sum(player) / 5 <= 0.3


def test_a_uniformly_random_player_is_held_to_chance_both_ways():
    """No cheating (it can't beat true randomness) and no weakness (it never loses systematically)."""
    results = [simulate(lambda h, r, i: r.choice(MOVES), 300, seed) for seed in range(1, 6)]
    oracle = sum(r[0] for r in results) / 5
    player = sum(r[1] for r in results) / 5
    assert 0.27 <= oracle <= 0.40 and 0.27 <= player <= 0.40


def test_it_adapts_when_the_player_changes_style_halfway():
    def switcher(history, rng, i):
        return R if i < 60 else MOVES[i % 3]

    shares = []
    for seed in range(1, 4):
        cpu = CpuOpponent(OracleStrategy(rng=random.Random(seed)))
        wins_after = 0
        for i in range(120):
            mine = switcher(None, None, i)
            theirs = cpu.play(mine)
            cpu.record(Round(mine, theirs, judge(mine, theirs)))
            if i >= 60 and judge(theirs, mine) is Outcome.WIN:
                wins_after += 1
        shares.append(wins_after / 60)
    assert min(shares) >= 0.75


def test_noise_makes_it_beatable():
    wins, _, _ = simulate(HABITS["constant rock"], 300, 1, noise=1.0)   # always ignores its panel
    assert 0.2 <= wins <= 0.47


# ------------------------------------------------------------------ hygiene

def test_it_is_deterministic_for_a_given_seed():
    a = [simulate(HABITS["cycle R-P-S"], 60, 7), simulate(HABITS["cycle R-P-S"], 60, 7)]
    assert a[0] == a[1]


def test_it_never_sees_the_move_being_played_this_round():
    """CpuOpponent hands the strategy only the *past*; the move for this round can't leak."""
    one = CpuOpponent(OracleStrategy(rng=random.Random(5)))
    two = CpuOpponent(OracleStrategy(rng=random.Random(5)))
    assert [one.play(R) for _ in range(1)] == [two.play(S) for _ in range(1)]


def test_it_copes_with_a_history_handed_over_in_one_go():
    strategy = OracleStrategy(rng=random.Random(0))
    assert strategy.choose([R, R, P, S, R]) in MOVES
    assert strategy.choose([R, R, P, S, R, S]) in MOVES


def test_it_starts_with_no_opinion_and_forms_one():
    oracle = Oracle()
    assert oracle.advise() == (None, 0.0)
    for _ in range(12):
        oracle.observe(R, None)
    throw, confidence = oracle.advise()
    assert throw is P and confidence > 0.4                     # paper beats the rock it expects


def test_a_fresh_oracle_counts_no_rounds_and_grows():
    oracle = Oracle()
    assert oracle.rounds == 0
    oracle.observe(R, P)
    oracle.observe(S, R)
    assert oracle.rounds == 2


# ------------------------------------------------------------------ predictability

def test_predictability_of_nothing_is_zero():
    assert predictability([]) == 0.0


def test_a_metronome_is_almost_perfectly_predictable():
    assert predictability([(R, None)] * 40) > 0.9


def test_a_cycle_is_very_predictable():
    assert predictability([(MOVES[i % 3], None) for i in range(60)]) > 0.85


def test_randomness_scores_about_one_in_three():
    rng = random.Random(4)
    scores = [predictability([(rng.choice(MOVES), None) for _ in range(300)]) for _ in range(4)]
    assert all(0.27 <= s <= 0.40 for s in scores)


def test_predictability_uses_the_oracles_own_throws_when_known():
    """'Counter the computer's previous throw' is invisible without those throws, obvious with them."""
    rng = random.Random(2)
    pairs, previous = [], R
    for _ in range(80):
        theirs = previous.beaten_by                               # the player counters our LAST throw
        ours = rng.choice(MOVES)                                  # ... which is random, so only the pairing teaches
        pairs.append((theirs, ours))
        previous = ours
    with_ours = predictability(pairs)
    without = predictability([(t, None) for t, _ in pairs])
    assert with_ours > 0.8 and without < 0.45 and with_ours > without + 0.3


# ------------------------------------------------------------------ registration

def test_oracle_is_a_selectable_difficulty():
    assert "oracle" in DIFFICULTIES
    assert isinstance(create_strategy("oracle"), OracleStrategy)
    assert "oracle" in [o.value for o in menu.DIFFICULTIES]


def test_the_command_line_accepts_the_oracle_difficulty():
    assert cli.build_parser().parse_args(["-d", "oracle"]).difficulty == "oracle"
