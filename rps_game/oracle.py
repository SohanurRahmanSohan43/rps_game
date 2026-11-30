"""The Oracle: a computer opponent that learns how *you* play.

Rock Paper Scissors has no best move, only a best guess about the other player.
The Oracle keeps a small panel of models of its opponent: what they throw
lately, what they throw after their own last one, two or three throws, what
they throw after *its* last throw, how they react to winning, losing or
drawing, and what followed the longest earlier stretch that looks like now.

Each model's guess becomes three *experts*: counter the guess, counter what a
player who expected that counter would do, and one level deeper. Every expert
is scored on how its advice would have fared so far (recent rounds count most).
The Oracle follows the best expert while one is clearly ahead and otherwise
throws at random, so a truly random player holds it to a draw while any habit,
however subtle, gets found and punished.

Throws are numbered 0, 1, 2 (rock, paper, scissors) so that ``(i + 1) % 3``
beats ``i``.
"""
from __future__ import annotations

import random
from collections import Counter
from typing import Callable, Optional, Sequence

from .engine import MOVES, Move, Outcome, judge

_INDEX = {Move.ROCK: 0, Move.PAPER: 1, Move.SCISSORS: 2}
_MOVE = (Move.ROCK, Move.PAPER, Move.SCISSORS)
DEPTHS = 3                       # counter, counter-of-counter, and one level deeper


def _commonest(items: Sequence[int]) -> Optional[int]:
    """The most frequent item; a tie goes to the one seen most recently."""
    if not items:
        return None
    counts = Counter(items)
    top = max(counts.values())
    return next(item for item in reversed(items) if counts[item] == top)


class Oracle:
    """Watches a game one round at a time and advises what to throw next."""

    def __init__(self, *, decay: float = 0.9, threshold: float = 0.4) -> None:
        self._decay, self._threshold = decay, threshold
        self._theirs: list[int] = []
        self._mine: list[Optional[int]] = []            # None where we never saw our own throw
        self._panel: dict[str, Callable[[], Optional[int]]] = {
            "recent": lambda: self._frequency(6),
            "favourite": lambda: self._frequency(30),
            "habit-1": lambda: self._after(self._own_window, 1),
            "habit-2": lambda: self._after(self._own_window, 2),
            "habit-3": lambda: self._after(self._own_window, 3),
            "answer-1": lambda: self._after(self._my_window, 1),
            "answer-2": lambda: self._after(self._my_window, 2),
            "moment-1": lambda: self._after(self._both_window, 1),
            "reaction": self._reaction,
            "echo": self._echo,
        }
        self._scores = {(name, d): 0.0 for name in self._panel for d in range(DEPTHS)}
        self._advice: dict[tuple[str, int], int] = {}
        self._fresh = False

    # ------------------------------------------------------------------ learning

    @property
    def rounds(self) -> int:
        return len(self._theirs)

    def observe(self, theirs: Move, mine: Optional[Move]) -> None:
        """Record a finished round and grade every expert on it."""
        actual = _INDEX[theirs]
        if not self._fresh:
            self._consult()
        for key, throw in self._advice.items():
            gain = 1.0 if throw == (actual + 1) % 3 else -1.0 if actual == (throw + 1) % 3 else 0.0
            self._scores[key] = self._scores[key] * self._decay + gain
        self._theirs.append(actual)
        self._mine.append(None if mine is None else _INDEX[mine])
        self._fresh = False

    def advise(self) -> tuple[Optional[Move], float]:
        """(the throw to make, the score of the expert behind it), or (None, 0) when no
        expert has earned any trust, in which case the only sound play is a random one."""
        if not self._fresh:
            self._consult()
        best_key, best = None, self._threshold
        for key in self._advice:
            if self._scores[key] > best:
                best_key, best = key, self._scores[key]
        if best_key is None:
            return None, 0.0
        return _MOVE[self._advice[best_key]], best

    def _consult(self) -> None:
        advice = {}
        for name, predict in self._panel.items():
            guess = predict()
            if guess is not None:
                for depth in range(DEPTHS):
                    advice[(name, depth)] = (guess + 1 + 2 * depth) % 3
        self._advice, self._fresh = advice, True

    # ----------------------------------------------------------------- the panel

    def _frequency(self, window: int) -> Optional[int]:
        recent = self._theirs[-window:]
        return _commonest(recent) if len(recent) >= 3 else None

    def _own_window(self, i: int, k: int) -> Optional[tuple]:
        return tuple(self._theirs[i - k:i])

    def _my_window(self, i: int, k: int) -> Optional[tuple]:
        window = tuple(self._mine[i - k:i])
        return None if None in window else window

    def _both_window(self, i: int, k: int) -> Optional[tuple]:
        mine = self._my_window(i, k)
        return None if mine is None else (self._own_window(i, k), mine)

    def _after(self, window: Callable[[int, int], Optional[tuple]], k: int) -> Optional[int]:
        """What they threw each earlier time the last ``k`` rounds looked like the latest."""
        n = len(self._theirs)
        if n <= k:
            return None
        now = window(n, k)
        if now is None:
            return None
        return _commonest([self._theirs[i] for i in range(k, n) if window(i, k) == now])

    def _result(self, i: int) -> Optional[int]:
        """Round ``i`` from their side: 1 they won, -1 they lost, 0 drew, None unknown."""
        mine = self._mine[i]
        if mine is None:
            return None
        theirs = self._theirs[i]
        return 0 if theirs == mine else 1 if theirs == (mine + 1) % 3 else -1

    def _reaction(self) -> Optional[int]:
        """Win-stay / lose-shift and friends: the step they take after each kind of result."""
        n = len(self._theirs)
        last = self._result(n - 1) if n else None
        if last is None:
            return None
        steps = [(self._theirs[i] - self._theirs[i - 1]) % 3
                 for i in range(1, n) if self._result(i - 1) == last]
        step = _commonest(steps) if len(steps) >= 2 else None
        return None if step is None else (self._theirs[-1] + step) % 3

    def _echo(self) -> Optional[int]:
        """What followed the longest earlier stretch identical to the latest rounds."""
        n = len(self._theirs)
        pairs = list(zip(self._theirs, self._mine))
        for length in range(min(6, n - 1), 0, -1):
            tail = pairs[n - length:]
            if any(mine is None for _, mine in tail):
                continue
            for start in range(n - length - 1, -1, -1):
                if pairs[start:start + length] == tail:
                    return self._theirs[start + length]
        return None


class OracleStrategy:
    """The Oracle in the computer-opponent slot (it sees only the opponent's past throws).

    ``noise`` is the chance of ignoring the panel and throwing at random, which lets a
    lesser version be beaten by something other than chaos.
    """

    def __init__(self, *, noise: float = 0.0, rng: Optional[random.Random] = None) -> None:
        self._rng = rng or random.Random()
        self._noise = noise
        self._oracle = Oracle()
        self._seen = 0                                   # opponent throws already learned from
        self._pending: Optional[Move] = None             # our throw for the round in flight

    def choose(self, opponent_history: Sequence[Move]) -> Move:
        new = list(opponent_history)[self._seen:]
        for i, theirs in enumerate(new):
            # only the newest throw can be paired with the throw we made against it
            self._oracle.observe(theirs, self._pending if i == len(new) - 1 else None)
        self._seen = len(opponent_history)
        throw, _ = self._oracle.advise()
        if throw is None or self._rng.random() < self._noise:
            throw = self._rng.choice(MOVES)
        self._pending = throw
        return throw


def predictability(pairs: Sequence[tuple[Move, Optional[Move]]]) -> float:
    """How often the Oracle would have beaten the first player in each (theirs, mine) pair.

    Replays the game round by round, asking the Oracle for its throw before showing it
    what happened. A round where it had no opinion counts as the one-in-three a blind
    guess wins, so a perfectly random player scores about 0.33 and a metronome near 1.0.
    """
    if not pairs:
        return 0.0
    oracle, won = Oracle(), 0.0
    for theirs, mine in pairs:
        throw, _ = oracle.advise()
        if throw is None:
            won += 1 / 3
        elif judge(throw, theirs) is Outcome.WIN:
            won += 1.0
        oracle.observe(theirs, mine)
    return won / len(pairs)
