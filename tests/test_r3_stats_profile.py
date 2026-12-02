"""Tests for R3: Unified stats v2, migration, online/forfeit recording, rivals, profile, UI, and PTY."""
from __future__ import annotations

import fcntl
import io
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time

import pyte
import pytest
from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from netutil import PASS, ROOM
from rps_game import cli, insight, names, stats, terminal
from rps_game.dualsetup import DualSetup
from rps_game.engine import Move, Outcome, Round, Score, judge
from rps_game.menu import GameConfig
from rps_game.net.errors import NetError
from rps_game.net.game import NetworkOpponent
from rps_game.net.play import play_dual
from rps_game.net.session import GameTerms, HostSession, JoinSession
from rps_game.net.transport import MemoryMailbox
from rps_game.passkey import Passkey
from rps_game.players import Side
from rps_game.ui import GameUI

R, P, S = Move.ROCK, Move.PAPER, Move.SCISSORS
SLOW = dict(ping_interval=60, first_ping_delay=60, liveness_timeout=600)


# ------------------------------------------------------------------ helpers


def _hex_id(seed: int) -> str:
    return f"{seed:032x}"


def _make_ui(*, width: int = 100, height: int = 30, ascii_only: bool = False,
             plain: bool = False, no_color: bool | None = None,
             color_system: str | None = "256"):
    out = io.StringIO()
    console = Console(
        file=out,
        width=width,
        height=height,
        force_terminal=False,
        no_color=True if plain else no_color,
        color_system=None if (plain or no_color) else color_system,
    )
    return GameUI(plain=plain, ascii_only=ascii_only, animate=False, console=console), out


def _keys(monkeypatch, keys):
    pending = iter(keys)

    def read_key(timeout=None):
        if timeout == 0:
            return None
        return next(pending, None)

    monkeypatch.setattr(terminal, "is_interactive", lambda: True)
    monkeypatch.setattr(terminal, "flush_input", lambda: None)
    monkeypatch.setattr(terminal, "read_key", read_key)


def _pair_with_ids(host_id: str = "a" * 32, join_id: str = "b" * 32,
                   host_name: str = "Sohan", join_name: str = "Bob",
                   terms: GameTerms = GameTerms(first_to=2)):
    box = MemoryMailbox()
    out: dict = {}

    def host():
        out["host"] = HostSession(
            box.transport, name=host_name, passkey=Passkey(PASS), room_code=ROOM,
            terms=terms, install_id=host_id, lobby_timeout=5,
        ).run()

    def join():
        out["join"] = JoinSession(
            box.transport, name=join_name, passkey=Passkey(PASS), room_code=ROOM,
            install_id=join_id, ask_name=lambda _r: None,
            confirm_terms=lambda _h, _t: True, join_timeout=5,
        ).run()

    ht = threading.Thread(target=host, daemon=True)
    ht.start()
    time.sleep(0.05)
    jt = threading.Thread(target=join, daemon=True)
    jt.start()
    ht.join(10)
    jt.join(10)
    return out["host"], out["join"], box


def _bot(*moves, then: str = "wait", rematch: int = 0):
    def run(opp):
        try:
            for m in moves:
                theirs = opp.play(m)
                opp.record(Round(m, theirs, judge(m, theirs)))
            for _ in range(rematch):
                opp.rematch()
                for m in moves:
                    theirs = opp.play(m)
                    opp.record(Round(m, theirs, judge(m, theirs)))
            if then == "leave":
                opp.close("quit")
            else:
                deadline = time.monotonic() + 5
                while opp.error is None and time.monotonic() < deadline:
                    time.sleep(0.02)
        except NetError:
            pass
        finally:
            opp.close()
    return run


def _host_setup(name: str = "Sohan", terms: GameTerms = GameTerms(first_to=2)) -> DualSetup:
    return DualSetup("host", name, Passkey(PASS), Side.LEFT, ROOM,
                     rounds=terms.rounds, first_to=terms.first_to)


def _drive_online(monkeypatch, inputs, bot, *, terms=GameTerms(first_to=2),
                  host_id="a" * 32, join_id="b" * 32, join_name="Bob",
                  save: bool = True, **play_options):
    host, join, _ = _pair_with_ids(host_id=host_id, join_id=join_id,
                                   join_name=join_name, terms=terms)
    it = iter(inputs)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(it))
    t = threading.Thread(
        target=lambda: bot(NetworkOpponent(join, **SLOW)),
        daemon=True,
    )
    t.start()
    ret = play_dual(
        GameUI(plain=True), _host_setup(terms=terms), host,
        run_game=cli.run_game, save=save, **{**SLOW, **play_options},
    )
    t.join(10)
    assert not t.is_alive()
    return ret, host


# ================================================================== v2 schema & constants


def test_r3_constants_and_v2_schema_layout():
    assert stats.FILE_VERSION == 2
    assert stats.MAX_RIVALS == 50
    assert stats.HABIT_KEYS == ("throws", "after_loss", "after_win", "after_draw")

    empty = stats.Stats()
    d = empty.to_dict()
    assert set(d.keys()) == {"version", "lifetime", "habits", "rivals", "profile"}
    assert d["version"] == 2
    assert "gauntlet" not in d
    assert "xp" not in json.dumps(d).lower()
    assert d["lifetime"] == {
        "wins": 0,
        "losses": 0,
        "draws": 0,
        "matches_won": 0,
        "matches_lost": 0,
        "best_streak": 0,
        "sessions": 0,
        "moves": {},
    }
    assert d["habits"] == {
        "throws": [0, 0, 0],
        "after_loss": [0, 0, 0],
        "after_win": [0, 0, 0],
        "after_draw": [0, 0, 0],
    }
    assert d["rivals"] == {}
    assert d["profile"] == {"achievements": []}


# ================================================================== v1 -> v2 migration, backup, corruption


@pytest.mark.parametrize("include_version", [True, False])
def test_v1_auto_migrates_to_v2_writes_one_time_backup_and_is_idempotent(
    isolated_stats, include_version
):
    v1_dict = {
        "wins": 10,
        "losses": 4,
        "draws": 2,
        "matches_won": 3,
        "matches_lost": 1,
        "best_streak": 5,
        "sessions": 4,
        "moves": {"rock": 10, "paper": 6},
    }
    if include_version:
        v1_dict = {"version": 1, **v1_dict}
    raw_v1 = json.dumps(v1_dict, indent=2)
    isolated_stats.write_text(raw_v1, encoding="utf-8")

    loaded = stats.load()
    assert (loaded.wins, loaded.losses, loaded.draws) == (10, 4, 2)
    assert (loaded.matches_won, loaded.matches_lost, loaded.best_streak, loaded.sessions) == (
        3, 1, 5, 4
    )
    assert loaded.moves == {"rock": 10, "paper": 6}
    assert loaded.habits == {k: [0, 0, 0] for k in stats.HABIT_KEYS}
    assert loaded.rivals == {}
    assert set(loaded.achievements) >= {"first_win", "ten_wins", "match_winner", "hot_streak"}

    bak = isolated_stats.with_name(isolated_stats.name + ".v1.bak")
    assert bak.exists()
    assert bak.read_text("utf-8") == raw_v1

    on_disk = json.loads(isolated_stats.read_text("utf-8"))
    assert on_disk["version"] == 2
    assert "gauntlet" not in on_disk
    assert on_disk["lifetime"]["wins"] == 10
    assert "ten_wins" in on_disk["profile"]["achievements"]
    assert not isolated_stats.with_name(isolated_stats.name + ".tmp").exists()
    assert not bak.with_name(bak.name + ".tmp").exists()

    # Second load on v2 is idempotent and does NOT overwrite .v1.bak.
    bak.write_text("KEEP-EXISTING-BACKUP", encoding="utf-8")
    loaded2 = stats.load()
    assert loaded2.to_dict() == loaded.to_dict()
    assert bak.read_text("utf-8") == "KEEP-EXISTING-BACKUP"


def test_existing_v1_backup_is_not_overwritten_during_migration(isolated_stats):
    bak = isolated_stats.with_name(isolated_stats.name + ".v1.bak")
    bak.write_text("ORIGINAL-SENTINEL-BACKUP", encoding="utf-8")
    isolated_stats.write_text(
        json.dumps({"version": 1, "wins": 6, "losses": 1, "sessions": 2}),
        encoding="utf-8",
    )

    loaded = stats.load()
    assert loaded.wins == 6
    assert bak.read_text("utf-8") == "ORIGINAL-SENTINEL-BACKUP"
    assert json.loads(isolated_stats.read_text("utf-8"))["version"] == 2


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "",
        "[]",
        "123",
        '"hello"',
        json.dumps({"version": 2, "lifetime": "bad"}),
        json.dumps({"version": 2, "lifetime": []}),
        json.dumps({"version": 99, "wins": 5}),
        json.dumps({"version": True, "wins": 5}),
        json.dumps({"version": "2", "wins": 5}),
        json.dumps({"version": 0, "wins": 5}),
        json.dumps({"wins": "lots", "moves": 7}),
    ],
)
def test_corrupt_or_unknown_version_falls_back_to_defaults_without_backup(
    isolated_stats, payload
):
    isolated_stats.write_text(payload, encoding="utf-8")
    loaded = stats.load()
    assert loaded.wins == 0
    assert loaded.rounds == 0
    assert loaded.rivals == {}
    assert loaded.habits == {k: [0, 0, 0] for k in stats.HABIT_KEYS}
    assert loaded.achievements == []
    bak = isolated_stats.with_name(isolated_stats.name + ".v1.bak")
    assert not bak.exists()


def test_v2_sanitises_malformed_nested_fields(isolated_stats):
    bad_v2 = {
        "version": 2,
        "lifetime": {
            "wins": -3,
            "losses": True,
            "draws": 2,
            "matches_won": "5",
            "matches_lost": 1,
            "best_streak": -1,
            "sessions": 1,
            "moves": {"rock": 3, "paper": -2, "scissors": True, "lizard": 9},
        },
        "habits": {
            "throws": [1, -4, True],
            "after_loss": [1, 2],          # wrong length
            "after_win": "bad",            # wrong type
            "after_draw": [0, 2, 1],
        },
        "rivals": {
            "not-a-hex-id": {"name": "Bad"},
            "A" * 32: {"name": "UppercaseInvalid"},
            _hex_id(1): "not-a-dict",
            _hex_id(2): {
                "name": "Valid",
                "games_won": -1,
                "games_lost": True,
                "games_drawn": 2,
                "left_on_me": 1,
                "i_left": -9,
                "rounds_won": 3,
                "rounds_lost": 1,
                "rounds_drawn": 0,
                "streak": -2,
                "best_streak": 4,
                "last_played": "2026-11-30T00:00:00Z",
            },
        },
        "profile": {"achievements": ["bogus_id", "first_rival", "first_rival"]},
    }
    isolated_stats.write_text(json.dumps(bad_v2), encoding="utf-8")
    loaded = stats.load()
    assert (loaded.wins, loaded.losses, loaded.draws, loaded.matches_won, loaded.matches_lost) == (
        0, 0, 2, 0, 1
    )
    assert loaded.moves == {"rock": 3, "paper": 0, "scissors": 0}
    assert loaded.habits == {
        "throws": [1, 0, 0],
        "after_loss": [0, 0, 0],
        "after_win": [0, 0, 0],
        "after_draw": [0, 2, 1],
    }
    assert list(loaded.rivals.keys()) == [_hex_id(2)]
    rival = loaded.rivals[_hex_id(2)]
    assert (rival.games_won, rival.games_lost, rival.games_drawn, rival.left_on_me, rival.i_left) == (
        0, 0, 2, 1, 0
    )
    assert "bogus_id" not in loaded.achievements
    assert "first_rival" in loaded.achievements


def test_atomic_save_and_reset_removes_stats_and_v1_backup(isolated_stats):
    bak = isolated_stats.with_name(isolated_stats.name + ".v1.bak")
    isolated_stats.write_text(json.dumps({"version": 1, "wins": 2}), encoding="utf-8")
    st = stats.load()
    assert isolated_stats.exists() and bak.exists()
    assert not isolated_stats.with_name(isolated_stats.name + ".tmp").exists()

    assert stats.save(st) is True
    assert not isolated_stats.with_name(isolated_stats.name + ".tmp").exists()

    assert stats.reset() is True
    assert not isolated_stats.exists()
    assert not bak.exists()
    assert stats.reset() is True   # idempotent when both already missing


# ================================================================== single-player habits vs online & --no-save


def test_single_player_run_game_updates_habits_and_zero_round_is_noop(isolated_stats):
    class ScriptedOpp:
        name = "Cpu"

        def __init__(self, moves):
            self._moves = iter(moves)

        def play(self, _own):
            return next(self._moves)

        def record(self, _rnd):
            pass

    class ScriptedUI:
        plain = True

        def __init__(self, moves):
            self._moves = iter(moves)

        def intro(self, **_): ...
        def start_round(self, *_): ...
        def end_round(self): ...
        def ask_move(self): return next(self._moves, None)
        def show_round(self, *_): ...

    # Session 1: 4 rounds
    p1 = [R, R, P, S]
    o1 = [S, P, R, S]
    res1 = cli.run_game(
        ScriptedUI(p1), GameConfig(difficulty="easy", rounds=4),
        save=True, opponent=ScriptedOpp(o1),
    )
    assert len(res1.rounds) == 4
    expected1 = insight.extract_habits(res1.rounds)
    st1 = stats.load()
    assert st1.habits == expected1
    assert st1.sessions == 1

    # Session 2: 3 more rounds -> accumulates elementwise
    p2 = [P, S, R]
    o2 = [R, P, P]
    res2 = cli.run_game(
        ScriptedUI(p2), GameConfig(difficulty="easy", rounds=3),
        save=True, opponent=ScriptedOpp(o2),
    )
    expected2 = insight.extract_habits(res2.rounds)
    st2 = stats.load()
    for key in stats.HABIT_KEYS:
        assert st2.habits[key] == [a + b for a, b in zip(expected1[key], expected2[key])]
    assert st2.sessions == 2

    # Zero-round quit does not alter sessions or habits
    res0 = cli.run_game(
        ScriptedUI([]), GameConfig(difficulty="easy"),
        save=True, opponent=ScriptedOpp([]),
    )
    assert res0.quit_by_player is True
    st3 = stats.load()
    assert st3.sessions == 2
    assert st3.habits == st2.habits


def test_no_save_leaves_stats_untouched_in_single_player_and_online(monkeypatch, isolated_stats):
    class FixedOpp:
        name = "Cpu"
        def play(self, _own): return S
        def record(self, _rnd): pass

    class FixedUI:
        plain = True
        def __init__(self, moves): self._it = iter(moves)
        def intro(self, **_): ...
        def start_round(self, *_): ...
        def end_round(self): ...
        def ask_move(self): return next(self._it, None)
        def show_round(self, *_): ...

    res = cli.run_game(
        FixedUI([R, R]), GameConfig(difficulty="easy", rounds=2),
        save=False, opponent=FixedOpp(),
    )
    assert res.lifetime is None
    assert not isolated_stats.exists()

    # Online play_dual(..., save=False) records nothing
    _drive_online(monkeypatch, ["r", "r", "2"], _bot(S, S), save=False)
    assert not isolated_stats.exists()
    assert stats.load().rounds == 0
    assert stats.load().rivals == {}


def test_run_menu_forwards_no_save_to_play_dual(monkeypatch, isolated_stats):
    setup = _host_setup(terms=GameTerms(first_to=1))

    # 1. With --no-save -> play_dual receives save=False and writes nothing
    configs_nosave = iter([setup, None])
    monkeypatch.setattr(cli, "select_game", lambda _ui: next(configs_nosave))
    host1, join1, _ = _pair_with_ids(terms=GameTerms(first_to=1))
    monkeypatch.setattr(cli, "connect_dual", lambda *_a, **_kw: host1)
    inputs1 = iter(["r", "2"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs1))
    t1 = threading.Thread(target=lambda: _bot(S)(NetworkOpponent(join1, **SLOW)), daemon=True)
    t1.start()
    assert cli.main(["--plain", "--no-save"]) == 0
    t1.join(10)
    assert not isolated_stats.exists()
    assert stats.load().rivals == {}

    # 2. Without --no-save -> play_dual records online game & rival, habits stay zero
    configs_save = iter([setup, None])
    monkeypatch.setattr(cli, "select_game", lambda _ui: next(configs_save))
    host2, join2, _ = _pair_with_ids(terms=GameTerms(first_to=1))
    monkeypatch.setattr(cli, "connect_dual", lambda *_a, **_kw: host2)
    inputs2 = iter(["r", "2"])
    monkeypatch.setattr("builtins.input", lambda _p="": next(inputs2))
    t2 = threading.Thread(target=lambda: _bot(S)(NetworkOpponent(join2, **SLOW)), daemon=True)
    t2.start()
    assert cli.main(["--plain"]) == 0
    t2.join(10)
    saved = stats.load()
    assert saved.wins == 1 and saved.matches_won == 1
    assert host2.opponent_id in saved.rivals
    assert saved.habits == {k: [0, 0, 0] for k in stats.HABIT_KEYS}


# ================================================================== online recording, rivals & D-10 forfeits


def test_online_completed_win_loss_and_draw_never_touch_habits(monkeypatch, isolated_stats):
    opp_id = _hex_id(101)

    # 1. Completed win (first_to=2)
    ret1, _ = _drive_online(
        monkeypatch, ["r", "r", "2"], _bot(S, S),
        terms=GameTerms(first_to=2), join_id=opp_id, join_name="Bob",
    )
    assert ret1 is False
    st = stats.load()
    assert (st.wins, st.losses, st.draws, st.matches_won, st.matches_lost, st.sessions) == (
        2, 0, 0, 1, 0, 1
    )
    assert st.habits == {k: [0, 0, 0] for k in stats.HABIT_KEYS}
    rival = st.rivals[opp_id]
    assert rival.name == "Bob"
    assert (rival.games_won, rival.games_lost, rival.games_drawn) == (1, 0, 0)
    assert (rival.rounds_won, rival.rounds_lost, rival.rounds_drawn) == (2, 0, 0)
    assert (rival.streak, rival.best_streak) == (1, 1)
    assert (rival.left_on_me, rival.i_left) == (0, 0)

    # 2. Same install_id returns with new name, loses (first_to=2)
    ret2, _ = _drive_online(
        monkeypatch, ["r", "r", "2"], _bot(P, P),
        terms=GameTerms(first_to=2), join_id=opp_id, join_name="Bobby",
    )
    assert ret2 is False
    st = stats.load()
    assert (st.wins, st.losses, st.matches_won, st.matches_lost, st.sessions) == (2, 2, 1, 1, 2)
    assert st.habits == {k: [0, 0, 0] for k in stats.HABIT_KEYS}
    rival = st.rivals[opp_id]
    assert rival.name == "Bobby"
    assert (rival.games_won, rival.games_lost, rival.games_drawn) == (1, 1, 0)
    assert (rival.rounds_won, rival.rounds_lost, rival.rounds_drawn) == (2, 2, 0)
    assert (rival.streak, rival.best_streak) == (0, 1)

    # 3. Tied fixed-round game (rounds=2: 1 win + 1 loss -> Outcome.DRAW)
    ret3, _ = _drive_online(
        monkeypatch, ["r", "r", "2"], _bot(S, P),
        terms=GameTerms(rounds=2), join_id=opp_id, join_name="Bobby",
    )
    assert ret3 is False
    st = stats.load()
    assert (st.matches_won, st.matches_lost, st.sessions) == (1, 1, 3)
    rival = st.rivals[opp_id]
    assert (rival.games_won, rival.games_lost, rival.games_drawn) == (1, 1, 1)
    assert (rival.rounds_won, rival.rounds_lost, rival.rounds_drawn) == (3, 3, 0)


@pytest.mark.parametrize("mid_match", [False, True])
def test_d10_opponent_left_records_forfeit_win_at_zero_and_mid_match(
    monkeypatch, isolated_stats, mid_match
):
    opp_id = _hex_id(202)
    moves = (S,) if mid_match else ()
    inputs = ["r", "r"] if mid_match else ["r"]
    ret, _ = _drive_online(
        monkeypatch, inputs, _bot(*moves, then="leave"),
        terms=GameTerms(first_to=2), join_id=opp_id, join_name="Quitter",
    )
    assert ret is False
    st = stats.load()
    assert st.matches_won == 1 and st.matches_lost == 0 and st.sessions == 1
    assert st.habits == {k: [0, 0, 0] for k in stats.HABIT_KEYS}
    rival = st.rivals[opp_id]
    assert (rival.left_on_me, rival.i_left) == (1, 0)
    assert (rival.games_won, rival.games_lost) == (1, 0)
    assert rival.rounds_won == (1 if mid_match else 0)


@pytest.mark.parametrize("mid_match", [False, True])
def test_d10_quit_by_player_records_forfeit_loss_at_zero_and_mid_match(
    monkeypatch, isolated_stats, mid_match
):
    opp_id = _hex_id(203)
    moves = (S,) if mid_match else ()
    inputs = ["r", "q", "y"] if mid_match else ["q", "y"]
    ret, _ = _drive_online(
        monkeypatch, inputs, _bot(*moves),
        terms=GameTerms(first_to=2), join_id=opp_id, join_name="Stayer",
    )
    assert ret is False
    st = stats.load()
    assert st.matches_won == 0 and st.matches_lost == 1 and st.sessions == 1
    assert st.habits == {k: [0, 0, 0] for k in stats.HABIT_KEYS}
    rival = st.rivals[opp_id]
    assert (rival.left_on_me, rival.i_left) == (0, 1)
    assert (rival.games_won, rival.games_lost) == (0, 1)
    assert rival.rounds_won == (1 if mid_match else 0)


@pytest.mark.parametrize("mid_match", [False, True])
def test_d10_interrupted_records_forfeit_loss_and_returns_true(
    monkeypatch, isolated_stats, mid_match
):
    opp_id = _hex_id(204)
    host, join, _ = _pair_with_ids(join_id=opp_id, join_name="Pat", terms=GameTerms(first_to=2))
    seq = iter(["r"] if mid_match else [])

    def ask_or_interrupt(_prompt=""):
        val = next(seq, None)
        if val is None:
            raise KeyboardInterrupt
        return val

    monkeypatch.setattr("builtins.input", ask_or_interrupt)
    moves = (S,) if mid_match else ()
    t = threading.Thread(
        target=lambda: _bot(*moves)(NetworkOpponent(join, **SLOW)), daemon=True
    )
    t.start()
    ret = play_dual(
        GameUI(plain=True), _host_setup(terms=GameTerms(first_to=2)), host,
        run_game=cli.run_game, save=True, **SLOW,
    )
    t.join(10)
    assert ret is True
    st = stats.load()
    assert st.matches_won == 0 and st.matches_lost == 1 and st.sessions == 1
    rival = st.rivals[opp_id]
    assert (rival.left_on_me, rival.i_left) == (0, 1)
    assert (rival.games_won, rival.games_lost) == (0, 1)
    assert rival.rounds_won == (1 if mid_match else 0)


def test_failed_rematch_does_not_record_spurious_forfeit_and_successful_rematch_records_both(
    monkeypatch, isolated_stats
):
    opp_id = _hex_id(205)

    # 1. Opponent leaves when rematch is requested -> only 1 game recorded, 0 forfeits
    _drive_online(
        monkeypatch, ["r", "r", "1"], _bot(S, S, then="leave"),
        terms=GameTerms(first_to=2), join_id=opp_id, join_name="Bob",
    )
    st1 = stats.load()
    r1 = st1.rivals[opp_id]
    assert (st1.matches_won, st1.matches_lost, st1.sessions) == (1, 0, 1)
    assert (r1.games_won, r1.games_lost, r1.left_on_me, r1.i_left) == (1, 0, 0, 0)

    # 2. Rematch times out -> still no extra game or forfeit recorded
    _drive_online(
        monkeypatch, ["r", "r", "1"], _bot(S, S),
        terms=GameTerms(first_to=2), join_id=opp_id, join_name="Bob",
        rematch_timeout=0.25,
    )
    st2 = stats.load()
    r2 = st2.rivals[opp_id]
    assert (st2.matches_won, st2.matches_lost, st2.sessions) == (2, 0, 2)
    assert (r2.games_won, r2.games_lost, r2.left_on_me, r2.i_left) == (2, 0, 0, 0)

    # 3. Successful rematch -> both Game 1 and Game 2 recorded separately
    _drive_online(
        monkeypatch, ["r", "r", "1", "r", "r", "2"], _bot(S, S, rematch=1),
        terms=GameTerms(first_to=2), join_id=opp_id, join_name="Bob",
    )
    st3 = stats.load()
    r3 = st3.rivals[opp_id]
    assert (st3.matches_won, st3.matches_lost, st3.sessions) == (4, 0, 4)
    assert (r3.games_won, r3.streak, r3.best_streak) == (4, 4, 4)
    assert (r3.left_on_me, r3.i_left) == (0, 0)


def test_invalid_install_id_is_ignored_for_rivals_and_cap_prunes_to_50(isolated_stats):
    st = stats.Stats()
    st.record_online(
        opponent_id="not-valid-hex",
        opponent_name="Anon",
        session=Score(wins=1),
        moves=[Move.ROCK],
        game_outcome=Outcome.WIN,
        played_at="2026-11-30T00:00:00Z",
    )
    assert st.wins == 1
    assert st.rivals == {}

    # Insert 55 rivals with ascending timestamps (oldest: 1..5, newest: 6..55)
    for i in range(1, 56):
        day = (i - 1) // 24 + 1
        hour = (i - 1) % 24
        st.record_online(
            opponent_id=_hex_id(i),
            opponent_name=f"Rival{i:02d}",
            session=Score(wins=1),
            moves=[Move.ROCK],
            game_outcome=Outcome.WIN,
            played_at=f"2026-11-{day:02d}T{hour:02d}:00:00Z",
        )
    assert len(st.rivals) == stats.MAX_RIVALS == 50
    for dropped in range(1, 6):
        assert _hex_id(dropped) not in st.rivals
    for kept in range(6, 56):
        assert _hex_id(kept) in st.rivals

    sorted_ids = [rid for rid, _ in st.sorted_rivals()]
    assert len(sorted_ids) == 50
    assert sorted_ids[0] == _hex_id(55)
    assert sorted_ids[-1] == _hex_id(6)

    stats.save(st)
    reloaded = stats.load()
    assert [rid for rid, _ in reloaded.sorted_rivals()] == sorted_ids

    # Same-timestamp tie-breaker: 51 rivals at identical played_at keeps 50 most recently updated
    tied = stats.Stats()
    same_ts = "2026-12-01T00:00:00Z"
    for i in range(1, 52):
        tied.record_online(
            opponent_id=_hex_id(i),
            opponent_name=f"Peer{52 - i:02d}",
            session=Score(wins=1),
            moves=[R],
            game_outcome=Outcome.WIN,
            played_at=same_ts,
        )
    assert len(tied.rivals) == 50
    assert _hex_id(1) not in tied.rivals
    assert _hex_id(51) in tied.rivals
    tied_sorted = tied.sorted_rivals()
    assert [r.name.casefold() for _, r in tied_sorted] == sorted(
        r.name.casefold() for _, r in tied_sorted
    )


# ================================================================== profile: ranks & 10 achievements


@pytest.mark.parametrize(
    "wins, expected_rank, expected_next",
    [
        (0, "Rookie", ("Challenger", 5)),
        (4, "Rookie", ("Challenger", 1)),
        (5, "Challenger", ("Contender", 10)),
        (14, "Challenger", ("Contender", 1)),
        (15, "Contender", ("Tactician", 15)),
        (29, "Contender", ("Tactician", 1)),
        (30, "Tactician", ("Veteran", 30)),
        (59, "Tactician", ("Veteran", 1)),
        (60, "Veteran", ("Master", 40)),
        (99, "Veteran", ("Master", 1)),
        (100, "Master", ("Grandmaster", 100)),
        (199, "Master", ("Grandmaster", 1)),
        (200, "Grandmaster", None),
        (500, "Grandmaster", None),
    ],
)
def test_win_derived_rank_thresholds_and_next_rank(wins, expected_rank, expected_next):
    assert stats.rank_for(wins) == expected_rank
    assert stats.next_rank(wins) == expected_next
    assert stats.Stats(wins=wins).rank == expected_rank


def test_achievements_catalog_constraints_and_exact_unlock_boundaries():
    assert len(stats.ACHIEVEMENTS) == 10
    for ach in stats.ACHIEVEMENTS:
        assert len(ach.title) <= 20
        assert len(ach.description) <= 42

    def unlocked_ids(st: stats.Stats) -> set[str]:
        st.evaluate_achievements()
        return {a.id for a in stats.achievement_statuses(st) if a.unlocked}

    assert unlocked_ids(stats.Stats()) == set()

    # Wins milestones: 1, 10, 50, 100
    assert "first_win" not in unlocked_ids(stats.Stats(wins=0))
    assert "first_win" in unlocked_ids(stats.Stats(wins=1))
    assert "ten_wins" not in unlocked_ids(stats.Stats(wins=9))
    assert "ten_wins" in unlocked_ids(stats.Stats(wins=10))
    assert "fifty_wins" not in unlocked_ids(stats.Stats(wins=49))
    assert "fifty_wins" in unlocked_ids(stats.Stats(wins=50))
    assert "hundred_wins" not in unlocked_ids(stats.Stats(wins=99))
    assert "hundred_wins" in unlocked_ids(stats.Stats(wins=100))

    # Match winner
    assert "match_winner" not in unlocked_ids(stats.Stats(matches_won=0))
    assert "match_winner" in unlocked_ids(stats.Stats(matches_won=1))

    # Streak milestones: 5, 10
    assert "hot_streak" not in unlocked_ids(stats.Stats(best_streak=4))
    assert "hot_streak" in unlocked_ids(stats.Stats(best_streak=5))
    assert "unstoppable" not in unlocked_ids(stats.Stats(best_streak=9))
    assert "unstoppable" in unlocked_ids(stats.Stats(best_streak=10))

    # Dedicated: 10 sessions
    assert "dedicated" not in unlocked_ids(stats.Stats(sessions=9))
    assert "dedicated" in unlocked_ids(stats.Stats(sessions=10))

    # All-rounder: rock, paper, scissors each >= 10
    assert "all_rounder" not in unlocked_ids(
        stats.Stats(moves={"rock": 10, "paper": 10, "scissors": 9})
    )
    assert "all_rounder" in unlocked_ids(
        stats.Stats(moves={"rock": 10, "paper": 10, "scissors": 10})
    )

    # First rival
    st_rival = stats.Stats()
    assert "first_rival" not in unlocked_ids(st_rival)
    st_rival.record_online(
        opponent_id=_hex_id(1), opponent_name="Bob",
        session=Score(losses=1), moves=[R], game_outcome=Outcome.LOSS,
        played_at="2026-11-30T10:00:00Z",
    )
    assert "first_rival" in unlocked_ids(st_rival)


# ================================================================== UI: Head-to-head & Profile + parity


def test_head_to_head_empty_state_rich_and_plain(monkeypatch, capsys):
    ui_rich, out_rich = _make_ui()
    _keys(monkeypatch, ["x"])
    ui_rich.show_head_to_head(stats.Stats())
    assert "No online games recorded yet." in out_rich.getvalue()

    ui_plain = GameUI(plain=True)
    ui_plain.show_head_to_head(stats.Stats())
    plain_out = capsys.readouterr().out
    assert "\x1b[" not in plain_out
    assert "No online games recorded yet." in plain_out


def test_head_to_head_cjk_alignment_detail_and_cursor_preservation(monkeypatch):
    st = stats.Stats()
    st.record_online(
        opponent_id=_hex_id(1), opponent_name="Alice",
        session=Score(wins=2, losses=1), moves=[R, R, P],
        game_outcome=Outcome.WIN, played_at="2026-11-28T10:00:00Z",
    )
    st.record_online(
        opponent_id=_hex_id(2), opponent_name="李雷李雷",
        session=Score(wins=1, losses=2, draws=1), moves=[R, P, S, R],
        game_outcome=Outcome.LOSS, played_at="2026-11-29T10:00:00Z",
    )
    st.record_online(
        opponent_id=_hex_id(3), opponent_name="সোহান",
        session=Score(wins=1, losses=0), moves=[R],
        game_outcome=None, forfeited_by="opponent", played_at="2026-11-30T10:00:00Z",
    )

    ui, out = _make_ui(width=80, height=24)
    choose_calls: list[tuple[int, str | None]] = []
    real_choose = ui.choose

    def spy_choose(*args, **kwargs):
        picked = real_choose(*args, **kwargs)
        choose_calls.append((kwargs.get("start", 0), picked))
        return picked

    ui.choose = spy_choose
    # 1st item = সোহান (11-30), 2nd = 李雷李雷 (11-29), 3rd = Alice (11-28)
    # Move down to index 1 (李雷李雷), open detail, return, re-open detail at preserved cursor, Esc
    _keys(monkeypatch, [
        terminal.KEY_DOWN, terminal.KEY_ENTER, "x",
        terminal.KEY_ENTER, "x", terminal.KEY_ESC,
    ])
    ui.show_head_to_head(st)
    plain = Text.from_ansi(out.getvalue()).plain

    # Verify list W-L column alignment across ASCII/CJK/Bengali names
    row_sohan = next(l for l in plain.splitlines() if "সোহান" in l and "1W-0L" in l)
    row_cjk = next(l for l in plain.splitlines() if "李雷李雷" in l and "0W-1L" in l)
    row_alice = next(l for l in plain.splitlines() if "Alice" in l and "1W-0L" in l)
    assert cell_len(row_sohan[:row_sohan.index("1W-0L")]) == cell_len(
        row_cjk[:row_cjk.index("0W-1L")]
    ) == cell_len(row_alice[:row_alice.index("1W-0L")])
    assert names.MAX_NAME_CELLS == 14

    # Cursor preserved at index 1 across list -> detail -> list -> detail -> Esc
    assert choose_calls == [
        (0, _hex_id(2)),
        (1, _hex_id(2)),
        (1, None),
    ]
    assert "Forfeits" in plain
    assert "Current streak" in plain
    assert "Best streak" in plain


def test_profile_and_head_to_head_parity_across_plain_ascii_and_no_color(monkeypatch, capsys):
    st = stats.Stats(wins=200, losses=10, matches_won=5, best_streak=10, sessions=12,
                     moves={"rock": 12, "paper": 12, "scissors": 12})
    st.record_online(
        opponent_id=_hex_id(9), opponent_name="Bob",
        session=Score(wins=2, losses=1), moves=[],
        game_outcome=Outcome.WIN, played_at="2026-11-30T12:00:00Z",
    )
    st.evaluate_achievements()

    # 1. --plain Profile (Grandmaster -> no next rank needed, no XP, [x]/[ ] markers)
    ui_plain = GameUI(plain=True)
    ui_plain.show_profile(st)
    plain_prof = capsys.readouterr().out
    assert "\x1b[" not in plain_prof
    assert "Grandmaster" in plain_prof
    assert "XP" not in plain_prof.upper().split()
    assert "[x]" in plain_prof
    assert "First Victory" in plain_prof and "Centurion" in plain_prof

    # 2. --ascii + NO_COLOR=1 Profile (non-Grandmaster -> shows next rank)
    st_low = stats.Stats(wins=7, matches_won=1)
    st_low.evaluate_achievements()
    monkeypatch.setenv("NO_COLOR", "1")
    ui_nc, out_nc = _make_ui(width=80, height=24, ascii_only=True, no_color=True)
    _keys(monkeypatch, ["x"])
    ui_nc.show_profile(st_low)
    nc_text = out_nc.getvalue()
    assert "\x1b[" not in nc_text
    assert "+--" in nc_text
    assert "Challenger" in nc_text and "Contender" in nc_text
    assert "[x]" in nc_text and "[ ]" in nc_text

    # 3. --ascii + NO_COLOR=1 Head-to-head detail
    ui_h2h, out_h2h = _make_ui(width=80, height=24, ascii_only=True, no_color=True)
    _keys(monkeypatch, [terminal.KEY_ENTER, "x", terminal.KEY_ESC])
    ui_h2h.show_head_to_head(st)
    h2h_text = out_h2h.getvalue()
    assert "\x1b[" not in h2h_text
    assert "+--" in h2h_text
    assert "Bob" in h2h_text
    assert "Games" in h2h_text and "Rounds" in h2h_text


def test_cli_stats_and_reset_stats_preserve_or_clear_v2_and_backup(
    monkeypatch, capsys, isolated_stats
):
    bak = isolated_stats.with_name(isolated_stats.name + ".v1.bak")
    isolated_stats.write_text(
        json.dumps({"version": 1, "wins": 5, "losses": 2, "sessions": 1, "moves": {"rock": 7}}),
        encoding="utf-8",
    )

    assert cli.main(["--plain", "--stats"]) == 0
    out = capsys.readouterr().out
    assert "Rounds 7" in out and "Sessions: 1" in out
    assert bak.exists()

    monkeypatch.setattr("builtins.input", lambda _p="": "n")
    assert cli.main(["--reset-stats"]) == 0
    assert isolated_stats.exists() and bak.exists()

    monkeypatch.setattr("builtins.input", lambda _p="": "y")
    assert cli.main(["--reset-stats"]) == 0
    assert not isolated_stats.exists() and not bak.exists()


# ================================================================== real PTY / pyte at 80x24 & 81x39


class _PtyMenuDriver:
    """Drive `cli.main([])` in a real POSIX PTY and feed pyte."""

    def __init__(self, stats_file, settings_file, identity_file, cols: int, rows: int,
                 argv: list[str] | None = None) -> None:
        self.cols = cols
        self.rows = rows
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.raw = bytearray()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ["TERM"] = "xterm-256color"
            os.environ["RPS_STATS_FILE"] = str(stats_file)
            os.environ["RPS_SETTINGS_FILE"] = str(settings_file)
            os.environ["RPS_IDENTITY_FILE"] = str(identity_file)
            os.environ.pop("NO_COLOR", None)
            os.environ.pop("COLORTERM", None)
            cli_argv = argv or []
            script = f"from rps_game import cli; raise SystemExit(cli.main({cli_argv!r}))"
            os.execv(sys.executable, [sys.executable, "-c", script])
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def pump(self, duration: float = 0.15) -> None:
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

    def wait_for(self, needle: str, timeout: float = 8.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(0.08)
            if needle in self.text():
                return True
        return False

    def send(self, keys: str | bytes) -> None:
        os.write(self.fd, keys.encode() if isinstance(keys, str) else keys)

    def wait_exit(self, timeout: float = 5.0) -> int:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid != 0:
                return os.waitstatus_to_exitcode(status)
            self.pump(0.05)
        raise AssertionError("child process did not exit in time")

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
def test_pty_head_to_head_50_rivals_and_profile_fit_terminal(tmp_path, cols, rows):
    stats_file = tmp_path / "stats.json"
    settings_file = tmp_path / "settings.json"
    identity_file = tmp_path / "identity.json"

    st = stats.Stats(wins=15, losses=5, matches_won=3, best_streak=5, sessions=6,
                     moves={"rock": 10, "paper": 10, "scissors": 5})
    for i in range(1, 51):
        day = (i - 1) // 24 + 1
        hour = (i - 1) % 24
        label = "李雷李雷" if i == 50 else ("সোহান" if i == 49 else f"Player{i:02d}")
        st.record_online(
            opponent_id=_hex_id(i),
            opponent_name=label,
            session=Score(wins=1, losses=0),
            moves=[R],
            game_outcome=Outcome.WIN,
            played_at=f"2026-11-{day:02d}T{hour:02d}:00:00Z",
        )
    stats.save(st, stats_file)

    drv = _PtyMenuDriver(stats_file, settings_file, identity_file, cols, rows)
    try:
        assert drv.wait_for("Stats & settings")
        drv.send("\x1b[B\r")                          # Main menu -> Stats & settings
        assert drv.wait_for("Head-to-head")
        drv.send("\x1b[B\r")                          # Stats & settings -> Head-to-head
        assert drv.wait_for("Showing 1-")
        assert drv.wait_for("of 50")
        assert drv.wait_for("Esc back")
        assert all(len(line) <= cols for line in drv.screen.display)

        # Scroll down into the 50-rival list and open rival #11 detail
        drv.send("\x1b[B" * 10)
        drv.pump(0.15)
        assert all(len(line) <= cols for line in drv.screen.display)
        drv.send("\r")
        assert drv.wait_for("Press any key to go back")
        detail = drv.text()
        assert "Forfeits" in detail and "Best streak" in detail
        assert all(len(line) <= cols for line in drv.screen.display)

        # Return to Head-to-head list, then back to Stats & settings, then open Profile
        drv.send("x")
        assert drv.wait_for("of 50")
        drv.send("\x1b")
        assert drv.wait_for("Profile")
        drv.send("\x1b[B\r")                          # cursor stayed on Head-to-head -> Down to Profile
        assert drv.wait_for("PROFILE")
        assert drv.wait_for("Press any key to go back")
        prof = drv.text()
        assert "First Victory" in prof
        assert all(len(line) <= cols for line in drv.screen.display)

        drv.send("x")
        assert drv.wait_for("Stats & settings")
        drv.send("\x1b")
        assert drv.wait_for("Main menu")
        drv.send("q")
        assert drv.wait_exit() == 0
    finally:
        drv.close()


# ================================================================== lazy network & circular import safety


def test_r3_modules_keep_lazy_network_imports_and_no_circular_import():
    code_a = (
        "import rps_game.stats, rps_game.identity, rps_game.menu, rps_game.ui, rps_game.cli, sys; "
        "bad = [m for m in ('twisted', 'wormhole') if m in sys.modules]; "
        "sys.exit(1 if bad else 0)"
    )
    code_b = (
        "import rps_game.identity, rps_game.stats, sys; "
        "bad = [m for m in ('twisted', 'wormhole') if m in sys.modules]; "
        "sys.exit(1 if bad else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code_a]).returncode == 0
    assert subprocess.run([sys.executable, "-c", code_b]).returncode == 0
