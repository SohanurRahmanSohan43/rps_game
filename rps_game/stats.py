"""Lifetime statistics, saved between sessions as a small JSON file.

Location: %APPDATA% on Windows, ~/Library/Application Support on macOS,
$XDG_DATA_HOME (or ~/.local/share) elsewhere. Override with RPS_STATS_FILE.
Reading is forgiving (a corrupt file just means a fresh start) and saving never
raises, so stats can never crash or block the game.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from .engine import Move, Outcome, Score

APP_DIR = "rps-game-cli"
FILE_VERSION = 2
MAX_RIVALS = 50
HABIT_KEYS = ("throws", "after_loss", "after_win", "after_draw")
_INSTALL_ID = re.compile(r"[0-9a-f]{32}")
_V1_INT_KEYS = (
    "wins", "losses", "draws", "matches_won", "matches_lost", "best_streak", "sessions",
)

RANKS: tuple[tuple[int, str], ...] = (
    (0, "Rookie"),
    (5, "Challenger"),
    (15, "Contender"),
    (30, "Tactician"),
    (60, "Veteran"),
    (100, "Master"),
    (200, "Grandmaster"),
)


@dataclass(frozen=True)
class AchievementDef:
    id: str
    title: str
    description: str
    check: Callable[["Stats"], bool]


@dataclass(frozen=True)
class AchievementStatus:
    id: str
    title: str
    description: str
    unlocked: bool


ACHIEVEMENTS: tuple[AchievementDef, ...] = (
    AchievementDef("first_win", "First Victory", "Win 1 round", lambda s: s.wins >= 1),
    AchievementDef("ten_wins", "Double Digits", "Win 10 rounds", lambda s: s.wins >= 10),
    AchievementDef("fifty_wins", "Half Century", "Win 50 rounds", lambda s: s.wins >= 50),
    AchievementDef("hundred_wins", "Centurion", "Win 100 rounds", lambda s: s.wins >= 100),
    AchievementDef(
        "match_winner", "Match Point", "Win 1 match or online game", lambda s: s.matches_won >= 1
    ),
    AchievementDef(
        "hot_streak", "On a Roll", "Reach a 5-round win streak", lambda s: s.best_streak >= 5
    ),
    AchievementDef(
        "unstoppable", "Unstoppable", "Reach a 10-round win streak", lambda s: s.best_streak >= 10
    ),
    AchievementDef("dedicated", "Regular", "Play 10 sessions", lambda s: s.sessions >= 10),
    AchievementDef(
        "all_rounder",
        "Balanced Hand",
        "Throw rock, paper, scissors 10+ times",
        lambda s: all(s.moves.get(m.value, 0) >= 10 for m in Move),
    ),
    AchievementDef(
        "first_rival",
        "Worthy Opponent",
        "Finish an online match with a rival",
        lambda s: len(s.rivals) >= 1,
    ),
)
ACHIEVEMENT_BY_ID = {a.id: a for a in ACHIEVEMENTS}


def rank_for(wins: int) -> str:
    title = RANKS[0][1]
    for threshold, name in RANKS:
        if wins >= threshold:
            title = name
    return title


def next_rank(wins: int) -> tuple[str, int] | None:
    for threshold, name in RANKS:
        if wins < threshold:
            return name, threshold - wins
    return None


def achievement_statuses(stats: "Stats") -> list[AchievementStatus]:
    unlocked = set(stats.achievements)
    return [
        AchievementStatus(
            id=a.id,
            title=a.title,
            description=a.description,
            unlocked=(a.id in unlocked or a.check(stats)),
        )
        for a in ACHIEVEMENTS
    ]


def stats_path() -> Path:
    override = os.environ.get("RPS_STATS_FILE")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / APP_DIR / "stats.json"


def _count(value: object) -> int:
    ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
    return value if ok else 0  # type: ignore[return-value]


def _valid_install_id(value: object) -> bool:
    return isinstance(value, str) and _INSTALL_ID.fullmatch(value) is not None


def _clean_name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value if ch.isprintable() or ch in "\u200c\u200d").strip()


def _empty_habits() -> dict[str, list[int]]:
    return {key: [0, 0, 0] for key in HABIT_KEYS}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _prune_rivals(rivals: dict[str, "RivalRecord"]) -> dict[str, "RivalRecord"]:
    if len(rivals) <= MAX_RIVALS:
        return rivals
    ranked = sorted(
        enumerate(rivals.items()),
        key=lambda entry: (entry[1][1].last_played, entry[0]),
        reverse=True,
    )
    kept = sorted(ranked[:MAX_RIVALS], key=lambda entry: entry[0])
    return {rid: rec for _pos, (rid, rec) in kept}


@dataclass
class RivalRecord:
    name: str
    games_won: int = 0
    games_lost: int = 0
    games_drawn: int = 0
    left_on_me: int = 0
    i_left: int = 0
    rounds_won: int = 0
    rounds_lost: int = 0
    rounds_drawn: int = 0
    streak: int = 0
    best_streak: int = 0
    last_played: str = ""

    @property
    def games_played(self) -> int:
        return self.games_won + self.games_lost + self.games_drawn

    @property
    def rounds(self) -> int:
        return self.rounds_won + self.rounds_lost + self.rounds_drawn

    @property
    def win_rate(self) -> float:
        return self.games_won / self.games_played if self.games_played else 0.0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "games_won": self.games_won,
            "games_lost": self.games_lost,
            "games_drawn": self.games_drawn,
            "left_on_me": self.left_on_me,
            "i_left": self.i_left,
            "rounds_won": self.rounds_won,
            "rounds_lost": self.rounds_lost,
            "rounds_drawn": self.rounds_drawn,
            "streak": self.streak,
            "best_streak": self.best_streak,
            "last_played": self.last_played,
        }

    @classmethod
    def from_dict(cls, data: object) -> "RivalRecord":
        if not isinstance(data, dict):
            return cls(name="")
        raw_lp = data.get("last_played")
        last_played = raw_lp if isinstance(raw_lp, str) else ""
        return cls(
            name=_clean_name(data.get("name")),
            games_won=_count(data.get("games_won")),
            games_lost=_count(data.get("games_lost")),
            games_drawn=_count(data.get("games_drawn")),
            left_on_me=_count(data.get("left_on_me")),
            i_left=_count(data.get("i_left")),
            rounds_won=_count(data.get("rounds_won")),
            rounds_lost=_count(data.get("rounds_lost")),
            rounds_drawn=_count(data.get("rounds_drawn")),
            streak=_count(data.get("streak")),
            best_streak=_count(data.get("best_streak")),
            last_played=last_played,
        )


def _parse_moves(raw_moves: object) -> dict[str, int]:
    known = {m.value for m in Move}
    if not isinstance(raw_moves, dict):
        return {}
    return {k: _count(v) for k, v in raw_moves.items() if k in known}


def _parse_habits(raw_habits: object) -> dict[str, list[int]]:
    habits = _empty_habits()
    if not isinstance(raw_habits, dict):
        return habits
    for key in HABIT_KEYS:
        vec = raw_habits.get(key)
        if isinstance(vec, list) and len(vec) == 3:
            habits[key] = [_count(x) for x in vec]
    return habits


def _parse_rivals(raw_rivals: object) -> dict[str, RivalRecord]:
    if not isinstance(raw_rivals, dict):
        return {}
    rivals: dict[str, RivalRecord] = {}
    for rid, rec in raw_rivals.items():
        if _valid_install_id(rid) and isinstance(rec, dict):
            rivals[rid] = RivalRecord.from_dict(rec)
    return _prune_rivals(rivals)


def _parse_achievements(raw_profile: object) -> list[str]:
    if not isinstance(raw_profile, dict):
        return []
    raw_list = raw_profile.get("achievements")
    if not isinstance(raw_list, list):
        return []
    seen: set[str] = set()
    kept: list[str] = []
    for item in raw_list:
        if isinstance(item, str) and item in ACHIEVEMENT_BY_ID and item not in seen:
            seen.add(item)
            kept.append(item)
    return kept


@dataclass
class Stats:
    wins: int = 0
    losses: int = 0
    draws: int = 0
    matches_won: int = 0
    matches_lost: int = 0
    best_streak: int = 0
    sessions: int = 0
    moves: dict[str, int] = field(default_factory=dict)
    habits: dict[str, list[int]] = field(default_factory=_empty_habits)
    rivals: dict[str, RivalRecord] = field(default_factory=dict)
    achievements: list[str] = field(default_factory=list)

    @property
    def rounds(self) -> int:
        return self.wins + self.losses + self.draws

    @property
    def win_rate(self) -> float:
        return self.wins / self.rounds if self.rounds else 0.0

    @property
    def favourite_move(self) -> tuple[str, float] | None:
        total = sum(self.moves.values())
        if not total:
            return None
        name, count = max(self.moves.items(), key=lambda item: item[1])
        return name, count / total

    @property
    def rank(self) -> str:
        return rank_for(self.wins)

    def evaluate_achievements(self) -> list[str]:
        existing = set(self.achievements)
        self.achievements = [
            a.id for a in ACHIEVEMENTS if a.id in existing or a.check(self)
        ]
        return list(self.achievements)

    def sorted_rivals(self) -> list[tuple[str, RivalRecord]]:
        items = sorted(
            self.rivals.items(),
            key=lambda item: (item[1].name.casefold(), item[0]),
        )
        items.sort(key=lambda item: item[1].last_played, reverse=True)
        return items

    def merge(
        self,
        session: Score,
        matches: Score,
        picks: Iterable[Move],
        *,
        habits: Mapping[str, Sequence[int]] | None = None,
    ) -> None:
        """Fold one finished session into the lifetime totals."""
        if session.rounds == 0:
            return
        self.wins += session.wins
        self.losses += session.losses
        self.draws += session.draws
        self.matches_won += matches.wins
        self.matches_lost += matches.losses
        self.best_streak = max(self.best_streak, session.best_streak)
        self.sessions += 1
        for move in picks:
            self.moves[move.value] = self.moves.get(move.value, 0) + 1
        if habits is not None:
            for key in HABIT_KEYS:
                incoming = habits.get(key)
                if incoming is not None and len(incoming) == 3:
                    cur = self.habits.setdefault(key, [0, 0, 0])
                    self.habits[key] = [cur[i] + _count(incoming[i]) for i in range(3)]
        self.evaluate_achievements()

    def record_online(
        self,
        *,
        opponent_id: str,
        opponent_name: str,
        session: Score,
        moves: Iterable[Move],
        game_outcome: Outcome | None,
        forfeited_by: str | None = None,
        played_at: str | None = None,
    ) -> None:
        """Record an online game (or D-10 forfeit). Never modifies ``self.habits``."""
        if forfeited_by not in (None, "opponent", "self"):
            raise ValueError(f"invalid forfeited_by: {forfeited_by!r}")
        self.wins += session.wins
        self.losses += session.losses
        self.draws += session.draws
        self.best_streak = max(self.best_streak, session.best_streak)
        self.sessions += 1
        for move in moves:
            self.moves[move.value] = self.moves.get(move.value, 0) + 1

        if forfeited_by == "opponent" or game_outcome is Outcome.WIN:
            self.matches_won += 1
            effective = Outcome.WIN
        elif forfeited_by == "self" or game_outcome is Outcome.LOSS:
            self.matches_lost += 1
            effective = Outcome.LOSS
        else:
            effective = Outcome.DRAW

        if _valid_install_id(opponent_id):
            rec = self.rivals.pop(opponent_id, None)
            clean_name = _clean_name(opponent_name)
            if rec is None:
                rec = RivalRecord(name=clean_name or "Opponent")
            elif clean_name:
                rec.name = clean_name
            rec.last_played = played_at if isinstance(played_at, str) and played_at else _now_iso()
            rec.rounds_won += session.wins
            rec.rounds_lost += session.losses
            rec.rounds_drawn += session.draws
            if forfeited_by == "opponent":
                rec.left_on_me += 1
            elif forfeited_by == "self":
                rec.i_left += 1
            if effective is Outcome.WIN:
                rec.games_won += 1
                rec.streak += 1
                rec.best_streak = max(rec.best_streak, rec.streak)
            elif effective is Outcome.LOSS:
                rec.games_lost += 1
                rec.streak = 0
            else:
                rec.games_drawn += 1
            self.rivals[opponent_id] = rec
            self.rivals = _prune_rivals(self.rivals)

        self.evaluate_achievements()

    def to_dict(self) -> dict:
        return {
            "version": FILE_VERSION,
            "lifetime": {
                "wins": self.wins,
                "losses": self.losses,
                "draws": self.draws,
                "matches_won": self.matches_won,
                "matches_lost": self.matches_lost,
                "best_streak": self.best_streak,
                "sessions": self.sessions,
                "moves": dict(self.moves),
            },
            "habits": {k: list(self.habits.get(k, [0, 0, 0])) for k in HABIT_KEYS},
            "rivals": {k: v.to_dict() for k, v in self.rivals.items()},
            "profile": {"achievements": list(self.achievements)},
        }

    @classmethod
    def from_dict(cls, data: object) -> "Stats":
        if not isinstance(data, dict):
            return cls()
        version = data.get("version")
        if "version" in data:
            if isinstance(version, bool) or not isinstance(version, int):
                return cls()
            if version == 2:
                lifetime = data.get("lifetime")
                if not isinstance(lifetime, dict):
                    return cls()
                st = cls(
                    wins=_count(lifetime.get("wins")),
                    losses=_count(lifetime.get("losses")),
                    draws=_count(lifetime.get("draws")),
                    matches_won=_count(lifetime.get("matches_won")),
                    matches_lost=_count(lifetime.get("matches_lost")),
                    best_streak=_count(lifetime.get("best_streak")),
                    sessions=_count(lifetime.get("sessions")),
                    moves=_parse_moves(lifetime.get("moves")),
                    habits=_parse_habits(data.get("habits")),
                    rivals=_parse_rivals(data.get("rivals")),
                    achievements=_parse_achievements(data.get("profile")),
                )
                st.evaluate_achievements()
                return st
            if version != 1:
                return cls()
        elif "lifetime" in data:
            return cls()

        st = cls(
            wins=_count(data.get("wins")),
            losses=_count(data.get("losses")),
            draws=_count(data.get("draws")),
            matches_won=_count(data.get("matches_won")),
            matches_lost=_count(data.get("matches_lost")),
            best_streak=_count(data.get("best_streak")),
            sessions=_count(data.get("sessions")),
            moves=_parse_moves(data.get("moves")),
        )
        st.evaluate_achievements()
        return st


def _is_v1_payload(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    if "version" in data:
        version = data.get("version")
        return not isinstance(version, bool) and version == 1
    if "lifetime" in data:
        return False
    return (
        any(
            isinstance(data.get(k), int) and not isinstance(data.get(k), bool)
            for k in _V1_INT_KEYS
        )
        or isinstance(data.get("moves"), dict)
    )


def load(path: Path | None = None) -> Stats:
    target = path or stats_path()
    try:
        raw = target.read_text("utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return Stats()
    migrated = Stats.from_dict(data)
    if _is_v1_payload(data):
        bak = target.with_name(target.name + ".v1.bak")
        if not bak.exists():
            bak_tmp = bak.with_name(bak.name + ".tmp")
            try:
                bak.parent.mkdir(parents=True, exist_ok=True)
                bak_tmp.write_text(raw, "utf-8")
                os.replace(bak_tmp, bak)
            except OSError:
                pass
        save(migrated, target)
    return migrated


def save(stats: Stats, path: Path | None = None) -> bool:
    """Atomically write stats. Returns False (never raises) on failure."""
    target = path or stats_path()
    tmp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(stats.to_dict(), indent=2), "utf-8")
        os.replace(tmp, target)
        return True
    except OSError:
        return False


def reset(path: Path | None = None) -> bool:
    target = path or stats_path()
    bak = target.with_name(target.name + ".v1.bak")
    ok = True
    for p in (target, bak):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            ok = False
    return ok
