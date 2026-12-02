"""Tests for R1: Faded-loser reveal, --ascii/. fade, KO burst, compact, plain, online, and PTY."""
from __future__ import annotations

import fcntl
import io
import os
import pty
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
from rich.rule import Rule
from rich.text import Text

from netutil import PASS, ROOM, connected_pair
from rps_game import art, cli, terminal, ui as ui_mod
from rps_game.dualsetup import DualSetup
from rps_game.engine import Match, Move, Outcome, Round, Score, judge
from rps_game.net.errors import NetError
from rps_game.net.game import ChatLine, NetworkOpponent
from rps_game.net.play import play_dual
from rps_game.net.session import GameTerms
from rps_game.passkey import Passkey
from rps_game.players import Seat, Side
from rps_game.ui import CPU_STYLE, GAP, MIN_ART_COLUMNS, PLAYER_STYLE, GameUI, _View

R, P, S = Move.ROCK, Move.PAPER, Move.SCISSORS
SLOW = dict(ping_interval=60, first_ping_delay=60, liveness_timeout=600)


def _make_ui(*, width: int = 100, height: int = 30, ascii_only: bool = False,
             animate: bool = False, plain: bool = False,
             no_color: bool | None = None, color_system: str | None = "256"):
    out = io.StringIO()
    console = Console(
        file=out,
        width=width,
        height=height,
        force_terminal=False,
        no_color=no_color,
        color_system=None if no_color else color_system,
    )
    return GameUI(plain=plain, ascii_only=ascii_only, animate=animate, console=console), out


def _art_rows(ui: GameUI, view: _View) -> list[Text]:
    """Return the 6 hand-art Text rows from ``ui._arena(view)``."""
    arena = ui._arena(view)
    rule_indices = [i for i, item in enumerate(arena) if isinstance(item, Rule)]
    assert len(rule_indices) == 2
    between = [
        item for item in arena[rule_indices[0] + 1:rule_indices[1]]
        if isinstance(item, Text) and item.plain != ""
    ]
    assert len(between) == art.HEIGHT
    return between


def _span_styles_at(row: Text, start: int, end: int) -> list[str]:
    """Return styles of spans overlapping ``[start, end)`` on a Rich Text row."""
    styles: list[str] = []
    for sp in row.spans:
        if sp.end > start and sp.start < end:
            styles.append(str(sp.style))
    return styles


def _play_round(ui: GameUI, match: Match, session: Score, player: Move, opponent: Move,
                difficulty: str = "normal") -> Round:
    ui.start_round(match, session, difficulty)
    rnd = match.play(player, opponent)
    session.record(rnd.outcome)
    ui.show_round(rnd, match, session)
    return rnd


# ================================================================== art.fade_hand


def test_fade_hand_preserves_dimensions_and_replaces_outline_with_dots():
    hands = [
        art.FIST_RIGHT,
        art.FIST_LEFT,
        *art.HANDS_RIGHT.values(),
        *art.HANDS_LEFT.values(),
    ]
    for hand in hands:
        snapshot = tuple(hand)
        faded = art.fade_hand(hand)
        assert isinstance(faded, tuple)
        assert len(faded) == art.HEIGHT == 6
        assert {len(line) for line in faded} == {art.WIDTH} == {18}
        for orig_line, faded_line in zip(snapshot, faded):
            expected = "".join(" " if ch == " " else "." for ch in orig_line)
            assert faded_line == expected
        assert hand == snapshot

    # Sequence[str] other than tuple also returns tuple[str, ...].
    list_faded = art.fade_hand(list(art.HANDS_RIGHT[R]))
    assert isinstance(list_faded, tuple)
    assert len(list_faded) == art.HEIGHT


# ================================================================== _View state & clearing


def test_view_defaults_have_fade_and_ko_false():
    v = _View()
    assert v.left_fade is False
    assert v.right_fade is False
    assert v.ko is False


def test_start_round_clears_fade_and_ko():
    ui, _ = _make_ui()
    match, session = Match(first_to=1), Score()
    _play_round(ui, match, session, R, S)
    assert ui._view.right_fade is True
    assert ui._view.ko is True
    ui.end_round()

    next_match = Match(first_to=1)
    ui.start_round(next_match, session, "normal")
    assert ui._view.left_fade is False
    assert ui._view.right_fade is False
    assert ui._view.ko is False
    ui.end_round()


def test_countdown_frames_are_never_faded_or_ko(monkeypatch):
    monkeypatch.setattr(ui_mod.time, "sleep", lambda _s: None)
    ui, out = _make_ui(animate=True)
    # Force non-plain interactive-like Live drawing with countdown enabled.
    ui.animate = True
    frames: list[tuple[bool, bool, bool, str]] = []
    real_draw = ui._draw

    def spy_draw(**changes):
        real_draw(**changes)
        v = ui._view
        rendered = _render_to_str(ui, ui._render(v))
        frames.append((v.left_fade, v.right_fade, v.ko, rendered))

    monkeypatch.setattr(ui, "_draw", spy_draw)

    match, session = Match(first_to=1), Score()
    ui.start_round(match, session, "normal")
    # Simulate stale fade/ko flags right before _animate_countdown runs.
    ui._view.left_fade = True
    ui._view.right_fade = True
    ui._view.ko = True
    frames.clear()

    ui._animate_countdown()
    assert len(frames) >= 5  # spread frames + 3, 2, 1 + SHOOT!
    for left_fade, right_fade, ko, text in frames:
        assert left_fade is False
        assert right_fade is False
        assert ko is False
        assert "K.O." not in text
    ui.end_round()


# ================================================================== 6 combinations: side x outcome


@pytest.mark.parametrize(
    "side, player_move, opp_move, exp_left_fade, exp_right_fade",
    [
        (Side.LEFT, R, S, False, True),     # Left wins -> right fades
        (Side.LEFT, R, P, True, False),     # Left loses -> left fades
        (Side.LEFT, R, R, False, False),    # Left draws -> neither fades
        (Side.RIGHT, R, S, True, False),    # Right wins -> left fades
        (Side.RIGHT, R, P, False, True),    # Right loses -> right fades
        (Side.RIGHT, R, R, False, False),   # Right draws -> neither fades
    ],
)
def test_all_side_and_outcome_combinations_fade_only_loser(
    side, player_move, opp_move, exp_left_fade, exp_right_fade
):
    ui, _ = _make_ui()
    ui.set_players(Seat("You", side), Seat("Computer", side.other))
    match, session = Match(), Score()
    _play_round(ui, match, session, player_move, opp_move)

    assert ui._view.left_fade is exp_left_fade
    assert ui._view.right_fade is exp_right_fade

    rows = _art_rows(ui, ui._view)
    pad = (ui._game_width() - (2 * art.WIDTH + GAP)) // 2
    left_end = pad + art.WIDTH
    right_start = left_end + GAP
    right_end = right_start + art.WIDTH

    for row in rows:
        l_styles = _span_styles_at(row, pad, left_end)
        r_styles = _span_styles_at(row, right_start, right_end)
        if exp_left_fade:
            assert any("dim" in s and "grey42" in s for s in l_styles)
            assert not any(PLAYER_STYLE in s for s in l_styles)
        else:
            assert any(PLAYER_STYLE in s for s in l_styles)
            assert not any("grey42" in s for s in l_styles)

        if exp_right_fade:
            assert any("dim" in s and "grey42" in s for s in r_styles)
            assert not any(CPU_STYLE in s for s in r_styles)
        else:
            assert any(CPU_STYLE in s for s in r_styles)
            assert not any("grey42" in s for s in r_styles)
    ui.end_round()


# ================================================================== score-update persistence


def test_fade_and_ko_persist_through_score_update_frame(monkeypatch):
    ui, out = _make_ui()
    snapshots: list[tuple[bool, bool, bool, bool]] = []
    real_draw = ui._draw

    def spy_draw(**changes):
        real_draw(**changes)
        v = ui._view
        snapshots.append((v.left_fade, v.right_fade, v.ko, v.board is not None))

    monkeypatch.setattr(ui, "_draw", spy_draw)
    match, session = Match(first_to=1), Score()
    ui.start_round(match, session, "normal")
    snapshots.clear()

    rnd = match.play(R, S)
    session.record(rnd.outcome)
    ui.show_round(rnd, match, session)
    ui.end_round()

    # Expect reveal frame + score-update frame, both keeping right_fade=True and ko=True.
    assert len(snapshots) >= 2
    assert snapshots[0][:3] == (False, True, True)
    assert snapshots[-1] == (False, True, True, True)
    text = out.getvalue()
    assert "-- K.O. --" in text
    assert "You won the match 1-0!" in text


# ================================================================== --ascii & NO_COLOR


@pytest.mark.parametrize(
    "side, player_move, opp_move, fade_left, fade_right",
    [
        (Side.LEFT, R, S, False, True),
        (Side.RIGHT, R, S, True, False),
        (Side.LEFT, R, R, False, False),
    ],
)
def test_ascii_mode_applies_fade_hand_dots_only_to_loser(
    side, player_move, opp_move, fade_left, fade_right
):
    ui, out = _make_ui(ascii_only=True)
    ui.set_players(Seat("You", side), Seat("Computer", side.other))
    match, session = Match(first_to=1), Score()
    _play_round(ui, match, session, player_move, opp_move)

    left_expected = (
        art.HANDS_RIGHT[player_move] if side is Side.LEFT else art.HANDS_RIGHT[opp_move]
    )
    right_expected = (
        art.HANDS_LEFT[opp_move] if side is Side.LEFT else art.HANDS_LEFT[player_move]
    )
    if fade_left:
        left_expected = art.fade_hand(left_expected)
    if fade_right:
        right_expected = art.fade_hand(right_expected)

    rows = _art_rows(ui, ui._view)
    pad = (ui._game_width() - (2 * art.WIDTH + GAP)) // 2
    for idx, row in enumerate(rows):
        plain_row = row.plain
        assert plain_row[pad:pad + art.WIDTH] == left_expected[idx]
        assert plain_row[pad + art.WIDTH + GAP:pad + 2 * art.WIDTH + GAP] == right_expected[idx]
    ui.end_round()


def test_no_color_preserves_dim_attribute_and_renders_cleanly(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out = io.StringIO()
    console = Console(file=out, width=100, height=30, force_terminal=False)
    ui = GameUI(animate=False, ascii_only=True, console=console)
    match, session = Match(first_to=1), Score()
    _play_round(ui, match, session, R, S)

    rows = _art_rows(ui, ui._view)
    pad = (ui._game_width() - (2 * art.WIDTH + GAP)) // 2
    right_start = pad + art.WIDTH + GAP
    assert any("dim" in s for s in _span_styles_at(rows[1], right_start, right_start + art.WIDTH))

    ui.end_round()
    rendered = out.getvalue()
    assert "\x1b[" not in rendered
    assert "-- K.O. --" in rendered
    assert art.fade_hand(art.HANDS_LEFT[S])[1].strip() in rendered


# ================================================================== KO burst placement & gating


def test_ko_burst_rows_columns_and_style():
    ui, _ = _make_ui(width=100, height=30)
    match, session = Match(first_to=1), Score()
    _play_round(ui, match, session, R, S)

    rows = _art_rows(ui, ui._view)
    pad = (ui._game_width() - (2 * art.WIDTH + GAP)) // 2
    gap_start = pad + art.WIDTH
    gap_end = gap_start + GAP

    # Rows 0, 1, 5 have blank gap; rows 2, 3, 4 (1-indexed 3..5) hold the burst.
    assert rows[0].plain[gap_start:gap_end] == " " * GAP
    assert rows[1].plain[gap_start:gap_end] == " " * GAP
    assert rows[5].plain[gap_start:gap_end] == " " * GAP

    expected_burst = ["\\ | /", "-- K.O. --", "/ | \\"]
    for offset, token in enumerate(expected_burst):
        row = rows[2 + offset]
        gap_slice = row.plain[gap_start:gap_end]
        assert len(gap_slice) == GAP
        assert gap_slice.strip() == token
        styles = _span_styles_at(row, gap_start, gap_end)
        assert any("bold" in s and "yellow" in s for s in styles)
        # Hands stay at their exact columns without shifting.
        assert row.plain[pad:gap_start] == art.HANDS_RIGHT[R][2 + offset]
        assert row.plain[gap_end:gap_end + art.WIDTH] == art.HANDS_LEFT[S][2 + offset]
    ui.end_round()


def test_ko_only_on_deciding_round_for_first_to_and_best_of():
    for match in (Match(first_to=2), Match(best_of=3)):
        ui, out = _make_ui()
        session = Score()

        _play_round(ui, match, session, R, S)
        assert ui._view.ko is False
        ui.end_round()
        assert "K.O." not in out.getvalue()

        # Draw in the middle does not trigger KO.
        _play_round(ui, match, session, R, R)
        assert ui._view.ko is False
        ui.end_round()
        assert "K.O." not in out.getvalue()

        # Deciding win triggers KO.
        _play_round(ui, match, session, R, S)
        assert ui._view.ko is True
        ui.end_round()
        assert "-- K.O. --" in out.getvalue()

    # Deciding LOSS also triggers KO.
    ui, out = _make_ui()
    match, session = Match(first_to=2), Score()
    _play_round(ui, match, session, R, P)
    assert ui._view.ko is False
    ui.end_round()
    _play_round(ui, match, session, R, P)
    assert ui._view.ko is True
    ui.end_round()
    assert "-- K.O. --" in out.getvalue()


def test_ko_for_max_rounds_with_winner_and_never_on_tie_or_unlimited():
    # max_rounds=2 ending 1-0 (round 2 is a draw, match still ends with a winner)
    ui, out = _make_ui()
    match, session = Match(max_rounds=2), Score()
    _play_round(ui, match, session, R, S)
    assert ui._view.ko is False
    ui.end_round()
    assert "K.O." not in out.getvalue()

    _play_round(ui, match, session, R, R)
    assert match.is_over and match.winner is Outcome.WIN
    assert ui._view.ko is True
    assert ui._view.left_fade is False and ui._view.right_fade is False
    ui.end_round()
    assert "-- K.O. --" in out.getvalue()

    # max_rounds=2 ending 1-1 tie -> NO KO even though round 2 had a round loser
    ui2, out2 = _make_ui()
    match2, session2 = Match(max_rounds=2), Score()
    _play_round(ui2, match2, session2, R, S)
    ui2.end_round()
    _play_round(ui2, match2, session2, R, P)
    assert match2.is_over and match2.winner is Outcome.DRAW
    assert ui2._view.left_fade is True and ui2._view.right_fade is False
    assert ui2._view.ko is False
    ui2.end_round()
    assert "K.O." not in out2.getvalue()

    # Unlimited match -> NEVER KO
    ui3, out3 = _make_ui()
    match3, session3 = Match(), Score()
    for _ in range(4):
        _play_round(ui3, match3, session3, R, S)
        assert ui3._view.ko is False
        ui3.end_round()
    assert "K.O." not in out3.getvalue()


def test_no_win_fireworks_or_reveal_animation_loop(monkeypatch):
    monkeypatch.setattr(ui_mod.time, "sleep", lambda _s: None)
    ui, _ = _make_ui(animate=False)
    ui.animate = True
    draws = []
    real_draw = ui._draw

    def spy_draw(**changes):
        draws.append(changes)
        return real_draw(**changes)

    monkeypatch.setattr(ui, "_draw", spy_draw)
    monkeypatch.setattr(ui, "_animate_countdown", lambda: None)

    match, session = Match(first_to=1), Score()
    ui.start_round(match, session, "normal")
    draws.clear()
    rnd = match.play(R, S)
    session.record(rnd.outcome)
    ui.show_round(rnd, match, session)
    ui.end_round()

    # Exactly 2 draws in show_round: reveal frame + score-update frame (no fireworks loop).
    assert len(draws) == 2


# ================================================================== compact & --plain


@pytest.mark.parametrize("width, height", [(46, 30), (80, 22)])
def test_compact_layout_dims_loser_move_and_appends_ko_only_when_ko(width, height):
    # Unlimited round win -> dims loser move, no K.O.!
    ui, out = _make_ui(width=width, height=height)
    assert ui._art_on() is False
    match, session = Match(), Score()
    _play_round(ui, match, session, R, S)
    rendered = ui._render(ui._view)
    move_line = next(
        item for item in rendered.renderables
        if isinstance(item, Text) and "YOU:" in item.plain and "COMPUTER:" in item.plain
    )
    rock_idx = move_line.plain.index("rock")
    scis_idx = move_line.plain.index("scissors")
    assert any(PLAYER_STYLE in s for s in _span_styles_at(move_line, rock_idx, rock_idx + 4))
    assert any("dim" in s and "grey42" in s for s in _span_styles_at(move_line, scis_idx, scis_idx + 8))
    ui.end_round()
    assert "K.O." not in out.getvalue()

    # Side.RIGHT loss in compact -> dims right move ("rock"), keeps left ("paper") bright, adds K.O.! on match end
    ui2, out2 = _make_ui(width=width, height=height)
    ui2.set_players(Seat("You", Side.RIGHT), Seat("Computer", Side.LEFT))
    match2, session2 = Match(first_to=1), Score()
    _play_round(ui2, match2, session2, R, P)
    rendered2 = ui2._render(ui2._view)
    move_line2 = next(
        item for item in rendered2.renderables
        if isinstance(item, Text) and "COMPUTER:" in item.plain and "YOU:" in item.plain
    )
    paper_idx = move_line2.plain.index("paper")
    rock_idx2 = move_line2.plain.index("rock")
    assert any(PLAYER_STYLE in s for s in _span_styles_at(move_line2, paper_idx, paper_idx + 5))
    assert any("dim" in s and "grey42" in s for s in _span_styles_at(move_line2, rock_idx2, rock_idx2 + 4))
    ui2.end_round()
    text2 = out2.getvalue()
    assert "K.O.!" in text2
    assert "-- K.O. --" not in text2

    # Compact tied max_rounds=2 -> dims loser move, NO K.O.!
    ui3, out3 = _make_ui(width=width, height=height)
    match3, session3 = Match(max_rounds=2), Score()
    _play_round(ui3, match3, session3, R, S)
    ui3.end_round()
    out3.seek(0)
    out3.truncate(0)
    _play_round(ui3, match3, session3, R, P)
    ui3.end_round()
    assert "K.O." not in out3.getvalue()


def test_plain_mode_omits_ko_and_art(capsys):
    for match in (Match(first_to=1), Match(best_of=3), Match(max_rounds=2)):
        ui = GameUI(plain=True)
        session = Score()
        while not match.is_over:
            _play_round(ui, match, session, R, S)
        out = capsys.readouterr().out
        assert "You win!" in out
        assert "K.O." not in out
        assert "-- K.O. --" not in out


# ================================================================== side-by-side chat panel at 81x39


class _FakeChat:
    def __init__(self):
        self.name = "Bob"
        self.chat_enabled = True
        self.lines = [ChatLine("them", "good luck"), ChatLine("me", "gl hf")]
        self.chat_muted = False
        self.error = None

    def chat_lines(self, limit=50):
        return self.lines[-limit:]

    def chat_unread(self):
        return 0

    def chat_mark_read(self):
        pass

    def chat_preview(self):
        return "good luck"


def test_reveal_with_chat_panel_at_81x39():
    ui, out = _make_ui(width=81, height=39)
    ui.set_chat(_FakeChat())
    ui._cp.visible = True
    assert ui._panel_width() == 30
    assert ui._game_width() == 50 == MIN_ART_COLUMNS
    assert ui._art_on() is True

    match, session = Match(first_to=1), Score()
    _play_round(ui, match, session, R, S)
    assert ui._view.right_fade is True and ui._view.ko is True
    ui.end_round()

    text = out.getvalue()
    lines = text.splitlines()
    parsed = [Text.from_ansi(line) for line in lines]
    plain_text = "\n".join(t.plain for t in parsed)
    assert "\x1b[" in text
    assert max(t.cell_len for t in parsed) <= 81
    assert "-- K.O. --" in plain_text
    assert "Bob: good luck" in plain_text and "You: gl hf" in plain_text
    ko_line = next(line for line in lines if "-- K.O. --" in line)
    assert "\x1b[1;33m-- K.O. --\x1b[0m" in ko_line
    assert "\x1b[2;" in ko_line
    assert "\u2502" in ko_line[ko_line.index("-- K.O. --"):]


# ================================================================== online perspectives (Host & Joiner)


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


def _online_rich_ui(monkeypatch, keys, *, width=100, height=30):
    ui, out = _make_ui(width=width, height=height)
    pending = iter(keys)

    def read_key(timeout=None):
        if timeout == 0:
            return None
        return next(pending, None)

    monkeypatch.setattr(terminal, "is_interactive", lambda: True)
    monkeypatch.setattr(terminal, "flush_input", lambda: None)
    monkeypatch.setattr(terminal, "read_key", read_key)
    return ui, out


def test_online_host_and_joiner_perspectives_fade_and_ko(monkeypatch):
    # 1. Host chooses Side.RIGHT and wins first_to=2 -> opponent (LEFT) fades, KO on round 2 only
    ui_h, out_h = _online_rich_ui(monkeypatch, ["r", "r", terminal.KEY_DOWN, terminal.KEY_ENTER])
    views_h: list[tuple[bool, bool, bool]] = []
    real_show_h = ui_h.show_round

    def spy_show_h(rnd, match, session):
        real_show_h(rnd, match, session)
        views_h.append((ui_h._view.left_fade, ui_h._view.right_fade, ui_h._view.ko))

    ui_h.show_round = spy_show_h
    host, join, _ = connected_pair(terms=GameTerms(first_to=2))
    t = threading.Thread(
        target=lambda: _bot_moves(S, S)(NetworkOpponent(join, **SLOW)), daemon=True
    )
    t.start()
    play_dual(
        ui_h,
        DualSetup("host", "Sohan", Passkey(PASS), Side.RIGHT, ROOM, first_to=2),
        host,
        run_game=cli.run_game,
        **SLOW,
    )
    t.join(10)
    assert not t.is_alive()
    assert views_h == [(True, False, False), (True, False, True)]
    text_h = out_h.getvalue()
    assert "You won the match 2-0!" in text_h and "forfeit" not in text_h
    assert "-- K.O. --" in text_h

    # 2. Joiner chooses Side.RIGHT and loses first_to=2 -> joiner (RIGHT) fades, KO on round 2 only
    ui_j, out_j = _online_rich_ui(monkeypatch, ["r", "r", terminal.KEY_DOWN, terminal.KEY_ENTER])
    views_j: list[tuple[bool, bool, bool]] = []
    real_show_j = ui_j.show_round

    def spy_show_j(rnd, match, session):
        real_show_j(rnd, match, session)
        views_j.append((ui_j._view.left_fade, ui_j._view.right_fade, ui_j._view.ko))

    ui_j.show_round = spy_show_j
    host2, join2, _ = connected_pair(terms=GameTerms(first_to=2))
    t2 = threading.Thread(
        target=lambda: _bot_moves(P, P)(NetworkOpponent(host2, **SLOW)), daemon=True
    )
    t2.start()
    play_dual(
        ui_j,
        DualSetup("join", "Bob", Passkey(PASS), Side.RIGHT, ROOM, first_to=2),
        join2,
        run_game=cli.run_game,
        **SLOW,
    )
    t2.join(10)
    assert not t2.is_alive()
    assert views_j == [(False, True, False), (False, True, True)]
    text_j = out_j.getvalue()
    assert "Sohan won the match 2-0." in text_j and "forfeit" not in text_j
    assert "-- K.O. --" in text_j

    # 3. Online fixed-rounds tie (rounds=2, 1-1) -> NO KO on round 2
    ui_tie, out_tie = _online_rich_ui(monkeypatch, ["r", "r", terminal.KEY_DOWN, terminal.KEY_ENTER])
    views_tie: list[tuple[bool, bool, bool]] = []
    real_show_t = ui_tie.show_round

    def spy_show_t(rnd, match, session):
        real_show_t(rnd, match, session)
        views_tie.append((ui_tie._view.left_fade, ui_tie._view.right_fade, ui_tie._view.ko))

    ui_tie.show_round = spy_show_t
    host3, join3, _ = connected_pair(terms=GameTerms(rounds=2))
    t3 = threading.Thread(
        target=lambda: _bot_moves(S, P)(NetworkOpponent(join3, **SLOW)), daemon=True
    )
    t3.start()
    play_dual(
        ui_tie,
        DualSetup("host", "Sohan", Passkey(PASS), Side.LEFT, ROOM, rounds=2),
        host3,
        run_game=cli.run_game,
        **SLOW,
    )
    t3.join(10)
    assert not t3.is_alive()
    assert views_tie == [(False, True, False), (True, False, False)]
    assert "K.O." not in out_tie.getvalue()


# ================================================================== real-terminal PTY / pyte tests


def _render_to_str(ui: GameUI, renderable) -> str:
    c = Console(file=io.StringIO(), width=ui.console.width, height=ui.console.height,
                force_terminal=False)
    c.print(renderable)
    return c.file.getvalue()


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

    def send(self, keys: str | bytes) -> None:
        os.write(self.fd, keys.encode() if isinstance(keys, str) else keys)

    def row_of(self, needle: str) -> int:
        for y, line in enumerate(self.screen.display):
            if needle in line:
                return y
        raise AssertionError(f"{needle!r} not found on screen:\n{self.text()}")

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


def _hand_styles(screen: pyte.Screen, art_top: int, pad: int) -> tuple[list[tuple[str, bool]], list[tuple[str, bool]]]:
    """Collect (fg, bold) for non-space cells in left and right 18x6 hand regions."""
    left_styles: list[tuple[str, bool]] = []
    right_styles: list[tuple[str, bool]] = []
    right_start = pad + art.WIDTH + GAP
    for y in range(art_top, art_top + art.HEIGHT):
        row = screen.buffer[y]
        for x in range(pad, pad + art.WIDTH):
            ch = row[x]
            if ch.data != " ":
                left_styles.append((ch.fg, ch.bold))
        for x in range(right_start, right_start + art.WIDTH):
            ch = row[x]
            if ch.data != " ":
                right_styles.append((ch.fg, ch.bold))
    assert left_styles and right_styles
    return left_styles, right_styles


@pytest.mark.skipif(os.name == "nt", reason="POSIX pty test")
@pytest.mark.parametrize("cols, rows", [(80, 24), (81, 39)])
def test_pty_faded_loser_and_ko_only_on_deciding_round(tmp_path, cols, rows):
    drv = _PtyDriver(tmp_path, cols, rows, ["-f", "2", "--no-animation", "--no-save"], ["s", "s"])
    try:
        assert drv.wait_for("Your move!")
        drv.send("r")
        assert drv.wait_for("YOU WIN!")
        # Round 1 is NOT deciding: loser (RIGHT) is faded, winner (LEFT) bright, NO KO.
        assert "K.O." not in drv.text()
        header_y = drv.row_of("COMPUTER")
        pad = (cols - (2 * art.WIDTH + GAP)) // 2
        left_s, right_s = _hand_styles(drv.screen, header_y + 2, pad)
        assert all(fg == "cyan" and bold for fg, bold in left_s)
        assert all(not bold and fg not in ("cyan", "magenta", "default") for fg, bold in right_s)
        assert b"\x1b[2;" in drv.raw

        # Round 2 starts cleanly (no stale KO).
        assert drv.wait_for("Round 2")
        assert "K.O." not in drv.text()
        drv.send("r")
        assert drv.wait_for("-- K.O. --")

        # Deciding round shows 3-line bold yellow KO burst inside the 10-col gap.
        header_y2 = drv.row_of("COMPUTER")
        left_s2, right_s2 = _hand_styles(drv.screen, header_y2 + 2, pad)
        assert all(fg == "cyan" and bold for fg, bold in left_s2)
        assert all(not bold and fg not in ("cyan", "magenta", "default") for fg, bold in right_s2)

        gap_start = pad + art.WIDTH
        for offset, token in enumerate(("\\ | /", "-- K.O. --", "/ | \\")):
            y = header_y2 + 2 + 2 + offset
            line_slice = "".join(drv.screen.buffer[y][x].data for x in range(gap_start, gap_start + GAP))
            assert line_slice.strip() == token
            for x in range(gap_start, gap_start + GAP):
                cell = drv.screen.buffer[y][x]
                if cell.data != " ":
                    assert cell.fg in ("brown", "yellow") and cell.bold
        assert drv.wait_for("You won the match 2-0!")
    finally:
        drv.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX pty test")
@pytest.mark.parametrize(
    "argv, cpu_moves, keys",
    [
        (["-r", "2", "--no-animation", "--no-save"], ["s", "p"], ["r", "r"]),   # 1-1 tie
        (["-d", "easy", "--no-animation", "--no-save"], ["s"], ["r", "q"]),    # unlimited
    ],
)
def test_pty_never_shows_ko_in_tied_fixed_or_unlimited_play(tmp_path, argv, cpu_moves, keys):
    drv = _PtyDriver(tmp_path, 81, 39, argv, cpu_moves)
    try:
        assert drv.wait_for("Your move!")
        drv.send(keys[0])
        assert drv.wait_for("YOU WIN!")
        assert "K.O." not in drv.text()
        if len(cpu_moves) == 2:
            assert drv.wait_for("Round 2")
            drv.send(keys[1])
            assert drv.wait_for("YOU LOSE!")
            assert "K.O." not in drv.text()
            # Left lost round 2 -> left hand faded, right hand bright magenta.
            header_y = drv.row_of("COMPUTER")
            pad = (81 - (2 * art.WIDTH + GAP)) // 2
            left_s, right_s = _hand_styles(drv.screen, header_y + 2, pad)
            assert all(not bold and fg not in ("cyan", "magenta", "default") for fg, bold in left_s)
            assert all(fg == "magenta" and bold for fg, bold in right_s)
            assert drv.wait_for("ends in a tie")
            assert "K.O." not in drv.text()
        else:
            assert drv.wait_for("Round 2")
            drv.send(keys[1])
            assert drv.wait_for("Thanks for playing!")
            assert "K.O." not in drv.text()
    finally:
        drv.close()
