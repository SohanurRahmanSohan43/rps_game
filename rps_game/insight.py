"""Post-game pattern analysis ("Insight") for single-player sessions.

Pure logic — no I/O, no screen or network dependencies. Feeds on completed
``Round`` records, grades predictability using the Oracle, and surfaces up to
two strongest behavioural tells in plain, neutral wording.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .engine import MOVES, Move, Outcome, Round
from .oracle import predictability

MIN_ROUNDS = 8

_MOVE_INDEX = {move: idx for idx, move in enumerate(MOVES)}
_OUTCOME_BUCKET = {
    Outcome.LOSS: "after_loss",
    Outcome.WIN: "after_win",
    Outcome.DRAW: "after_draw",
}
_PRIORITY = {
    "favourite": 0,
    "repeat": 1,
    "after_loss": 2,
    "after_win": 3,
    "after_draw": 4,
}
_REACTION_PHRASES = {
    "after_loss": (
        "After a loss you stayed on the same throw {share:.0%} of the time.",
        "After a loss you copied the throw that beat you {share:.0%} of the time.",
        "After a loss you shifted down a throw {share:.0%} of the time.",
    ),
    "after_win": (
        "After a win you stuck with the same throw {share:.0%} of the time.",
        "After a win you shifted up a throw {share:.0%} of the time.",
        "After a win you shifted down a throw {share:.0%} of the time.",
    ),
    "after_draw": (
        "After a draw you stayed on the same throw {share:.0%} of the time.",
        "After a draw you shifted up a throw {share:.0%} of the time.",
        "After a draw you shifted down a throw {share:.0%} of the time.",
    ),
}


def verdict_for(score: float) -> str:
    """Bucket a predictability score in [0, 1] into a human-readable verdict."""
    if score < 0.40:
        return "Unreadable"
    if score < 0.50:
        return "Hard to read"
    if score < 0.65:
        return "Readable"
    return "An open book"


def extract_habits(rounds: Sequence[Round]) -> dict[str, list[int]]:
    """Summarise throw counts and post-outcome transitions across ``rounds``.

    Returns a dictionary matching the R3 lifetime habits layout:
    - ``throws``: counts in ``(rock, paper, scissors)`` order
    - ``after_loss`` / ``after_win`` / ``after_draw``: ``[stay, step_up, step_down]``
      where ``step_up`` is ``prev.player.beaten_by`` and ``step_down`` is
      ``prev.player.beats``.
    """
    throws = [0, 0, 0]
    buckets: dict[str, list[int]] = {
        "after_loss": [0, 0, 0],
        "after_win": [0, 0, 0],
        "after_draw": [0, 0, 0],
    }
    for rnd in rounds:
        throws[_MOVE_INDEX[rnd.player]] += 1
    for prev, cur in zip(rounds, rounds[1:]):
        bucket = buckets[_OUTCOME_BUCKET[prev.outcome]]
        if cur.player is prev.player:
            bucket[0] += 1
        elif cur.player is prev.player.beaten_by:
            bucket[1] += 1
        else:
            bucket[2] += 1
    return {"throws": throws, **buckets}


@dataclass(frozen=True)
class Tell:
    kind: str
    strength: float
    text: str


@dataclass(frozen=True)
class InsightReport:
    rounds: int
    readability: float
    verdict: str
    tells: tuple[str, ...]
    habits: dict[str, list[int]]

    def lines(self) -> tuple[str, ...]:
        """Two or three crisp lines for the results screen."""
        header = (
            f"Insight: {self.verdict} "
            f"({self.readability:.0%} predictable over {self.rounds} rounds)."
        )
        if self.tells:
            return (header, *self.tells)
        return (header, "No strong tells stood out - keeping the oracle guessing.")


def _favourite_tell(throws: list[int], total: int) -> Tell | None:
    top = max(throws)
    share = top / total
    if share < 0.45:
        return None
    move: Move = MOVES[throws.index(top)]
    return Tell(
        kind="favourite",
        strength=share,
        text=f"You favoured {move.value} {share:.0%} of the time.",
    )


def _repeat_tell(rounds: Sequence[Round]) -> Tell | None:
    transitions = len(rounds) - 1
    if transitions <= 0:
        return None
    repeats = sum(1 for prev, cur in zip(rounds, rounds[1:]) if cur.player is prev.player)
    rate = repeats / transitions
    if rate >= 0.50:
        return Tell(
            kind="repeat",
            strength=rate,
            text=f"You repeated your last throw {rate:.0%} of the time.",
        )
    if len(rounds) >= 12 and rate <= 0.10:
        return Tell(
            kind="repeat",
            strength=1.0 - rate,
            text=f"You rarely repeated your last throw ({rate:.0%} repeats).",
        )
    return None


def _reaction_tells(habits: dict[str, list[int]]) -> list[Tell]:
    found: list[Tell] = []
    for kind in ("after_loss", "after_win", "after_draw"):
        counts = habits[kind]
        total = sum(counts)
        if total < 4:
            continue
        top = max(counts)
        share = top / total
        if share < 0.60:
            continue
        idx = counts.index(top)
        found.append(
            Tell(
                kind=kind,
                strength=share,
                text=_REACTION_PHRASES[kind][idx].format(share=share),
            )
        )
    return found


def analyze(rounds: Sequence[Round]) -> InsightReport | None:
    """Analyse a completed single-player session; returns None below MIN_ROUNDS."""
    if len(rounds) < MIN_ROUNDS:
        return None
    score = predictability([(r.player, r.opponent) for r in rounds])
    habits = extract_habits(rounds)
    candidates: list[Tell] = []
    fav = _favourite_tell(habits["throws"], len(rounds))
    if fav is not None:
        candidates.append(fav)
    rep = _repeat_tell(rounds)
    if rep is not None:
        candidates.append(rep)
    candidates.extend(_reaction_tells(habits))
    candidates.sort(key=lambda t: (-t.strength, _PRIORITY[t.kind]))
    tells = tuple(t.text for t in candidates[:2])
    return InsightReport(
        rounds=len(rounds),
        readability=score,
        verdict=verdict_for(score),
        tells=tells,
        habits=habits,
    )
