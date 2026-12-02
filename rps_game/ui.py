"""Everything the player sees and touches.

Two presentation levels share one class:

* rich mode  - full-screen layouts redrawn each time: menus, the round screen
  (ASCII hands + centred scoreboard) and the results screen.
* plain mode - linear text only, no animation, no colour, numbered line-based
  menus. Meant for screen readers, dumb terminals and pipes.

Results are always spelled out in words, never conveyed by colour alone.
"""
from __future__ import annotations

import getpass
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Callable, Optional, Sequence

import pyfiglet
from rich import box
from rich.align import Align
from rich.cells import cell_len, set_cell_size
from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from . import art, insight, terminal
from .chat import MAX_CHAT_CHARS
from .engine import Match, Move, Outcome, Round, Score
from .names import MAX_NAME_CELLS
from .players import Seat, Side
from .stats import RivalRecord, Stats, achievement_statuses, next_rank

GAP = 10                                    # blank columns between the two hands
MIN_ART_COLUMNS = 2 * art.WIDTH + GAP + 4   # narrower terminals get a compact layout
MIN_ART_ROWS = 24                           # shorter terminals too
SCOREBOARD_BIG_MIN_ROWS = 27                 # below this the heading is one plain line
HOLD_REVEAL = 1.0                           # seconds the revealed hands stay up
HOLD_SCORE = 0.9                            # seconds the updated score stays up

CHAT_PANEL_MAX = 34                         # widest the chat panel gets
CHAT_PANEL_MIN = 24                         # narrowest worth drawing; below this, full-screen chat
CHAT_PANEL_MESSAGES = 10                    # newest messages considered for the panel
CHAT_MESSAGE_LINES = 3                      # one message never takes more rows than this
NARROW_GAME_COLUMNS = 62                    # below this the game screen uses shorter wording
CHAT_OFF_TEXT = "Chat is turned off. Turn it on under Stats & settings in the main menu."
PLAYER_STYLE = "bold cyan"
CPU_STYLE = "bold magenta"
FADED_STYLE = "dim grey42"
KO_STYLE = "bold yellow"
QUIT_WORDS = {"q", "quit", "exit"}
BACK_WORDS = {"q", "b", "back", "quit", "exit"}
OUTCOME_STYLE = {
    Outcome.WIN: "bold green",
    Outcome.LOSS: "bold red",
    Outcome.DRAW: "bold yellow",
}
OUTCOME_TEXT = {
    Outcome.WIN: "You win!",
    Outcome.LOSS: "You lose!",
    Outcome.DRAW: "It's a draw!",
}


def _line(text: str = "", style: str = "") -> Text:
    """A single centred line (also the way to get a blank line in a Group)."""
    return Text(text, style=style, justify="center", no_wrap=True)


def center_cells(text: str, width: int) -> str:
    """Centre ``text`` in ``width`` terminal cells (wide characters count as 2)."""
    if cell_len(text) >= width:
        return set_cell_size(text, width)
    left = (width - cell_len(text)) // 2
    return " " * left + text + " " * (width - cell_len(text) - left)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def mode_text(best_of: Optional[int] = None, rounds: Optional[int] = None,
              first_to: Optional[int] = None) -> str:
    if first_to:
        return f"first to {first_to} wins"
    if best_of:
        return f"best of {best_of} (first to {best_of // 2 + 1})"
    if rounds:
        return f"{_plural(rounds, 'round')}, highest score wins"
    return "unlimited rounds"


def _match_summary(match: Match, opponent: str = "Computer") -> tuple[str, str]:
    """(message, style) describing how a finished match or game ended."""
    s = match.score
    w, l, d = s.wins, s.losses, s.draws
    if match.max_rounds is not None:
        extra = f" ({_plural(d, 'draw')})" if d else ""
        if match.winner is Outcome.WIN:
            return f"You won the game {w}-{l}{extra}!", OUTCOME_STYLE[Outcome.WIN]
        if match.winner is Outcome.LOSS:
            return f"{opponent} won the game {l}-{w}{extra}.", OUTCOME_STYLE[Outcome.LOSS]
        return f"The game ends in a tie, {w}-{l}{extra}.", OUTCOME_STYLE[Outcome.DRAW]
    if match.winner is Outcome.WIN:
        return f"You won the match {w}-{l}!", OUTCOME_STYLE[Outcome.WIN]
    return f"{opponent} won the match {l}-{w}.", OUTCOME_STYLE[Outcome.LOSS]


@dataclass(frozen=True)
class Option:
    """One selectable menu entry."""

    label: str
    value: str
    description: str = ""
    enabled: bool = True
    tag: str = ""          # shown after the label, e.g. "coming soon"


@dataclass
class _ChatState:
    """Where the chat panel is: shown or not, and whether keys currently type into it."""

    visible: bool = False
    typing: bool = False
    text: str = ""
    notice: str = ""


@dataclass(frozen=True)
class _Board:
    """What the scoreboard shows. A snapshot, so we can show the *old* score
    while the hands are revealed and only then flip to the new one."""

    session: Score
    match: Optional[Score]
    needed: Optional[int]
    played: int
    max_rounds: Optional[int]


@dataclass
class _View:
    title: str = ""
    title_short: str = ""
    left_art: Sequence[str] = art.FIST_RIGHT
    right_art: Sequence[str] = art.FIST_LEFT
    left_move: str = "?"
    right_move: str = "?"
    left_fade: bool = False
    right_fade: bool = False
    ko: bool = False
    spread: int = 0
    lift: int = 0
    caption: Text = field(default_factory=_line)
    prompt: Text = field(default_factory=_line)
    notice: Text = field(default_factory=_line)
    board: Optional[_Board] = None
    chat: Optional[Text] = None            # one-line chat preview; None when there is no chat


def _clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


class Waiter:
    """A "please wait" screen for something slow (the network): a spinner, the
    elapsed time, status lines you can change, Esc to cancel and, if a secret is
    supplied, ``p`` to show or hide it. In plain mode it just prints new lines.

    Poll ``tick()`` from the waiting loop: it redraws, reads keys and returns
    False once the player cancelled.
    """

    _ASCII = "|/-\\"
    _FANCY = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"

    def __init__(self, ui: "GameUI", title: str, crumbs: str, lines: Sequence[str],
                 secret: Optional[str]) -> None:
        self._ui = ui
        self.title, self.crumbs, self.lines = title, crumbs, list(lines)
        self.secret = secret
        self.show_secret = False
        self.cancelled = False
        self._live: Optional[Live] = None
        self._t0 = time.monotonic()
        self._last_draw = 0.0

    # -- lifecycle
    def __enter__(self) -> "Waiter":
        self._start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop()

    def _start(self) -> None:
        ui = self._ui
        if ui._interactive():
            ui._clear()
            self._live = Live(console=ui.console, auto_refresh=False)
            self._live.start()
            self._draw()
        else:
            ui._say()
            ui._say(self.title, "bold")
            for line in self.lines:
                ui._say(line)

    def _stop(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None

    @contextmanager
    def paused(self):
        """Hand the screen to a prompt (a name, a yes/no) and take it back after."""
        was_live = self._live is not None
        self._stop()
        try:
            yield
        finally:
            if was_live:
                self._start()

    # -- content
    def set_lines(self, lines: Sequence[str]) -> None:
        new = list(lines)
        changed, self.lines = new != self.lines, new
        if self._live is not None:
            self._draw()
        elif changed:
            for line in new:
                self._ui._say(line)

    def _draw(self) -> None:
        if self._live is None:
            return
        ui = self._ui
        frames = self._ASCII if ui.ascii_only else self._FANCY
        spinner = frames[int((time.monotonic() - self._t0) * 10) % len(frames)]
        parts: list[RenderableType] = ui._logo()
        if self.crumbs:
            parts.append(_line(self.crumbs, "dim"))
        parts += [_line(self.title, "bold"), _line(),
                  _line(f"{spinner}  {_clock(time.monotonic() - self._t0)}", "cyan"), _line()]
        parts += [_line(text) for text in self.lines]
        hint = "Esc cancel"
        if self.secret is not None:
            bullet = "*" if ui.ascii_only else "\u2022"
            shown = self.secret if self.show_secret else bullet * len(self.secret)
            parts += [_line(), _line(f"Passkey: {shown}", "bold")]
            hint += "   p " + ("hide" if self.show_secret else "show") + " passkey"
        parts += [_line(), _line(hint, "dim")]
        self._live.update(ui._vcenter(parts), refresh=True)
        self._last_draw = time.monotonic()

    # -- polling
    def tick(self) -> bool:
        if self.cancelled:
            return False
        if self._live is not None:
            key = terminal.read_key(timeout=0)
            if key == terminal.KEY_ESC:
                self.cancelled = True
                return False
            if key and key.lower() == "p" and self.secret is not None:
                self.show_secret = not self.show_secret
                self._draw()
            elif time.monotonic() - self._last_draw >= 0.1:
                self._draw()
        return True


class GameUI:
    def __init__(
        self,
        *,
        plain: bool = False,
        ascii_only: bool = False,
        animate: bool = True,
        console: Console | None = None,
    ) -> None:
        self.plain = plain
        self.ascii_only = plain or ascii_only
        self.console = console or Console(
            highlight=False, emoji=False, no_color=True if plain else None
        )
        self.animate = animate and not plain and self.console.is_terminal
        self._live: Optional[Live] = None
        self._view = _View()
        self._board = _Board(Score(), None, None, 0, None)
        self._logo_text: Optional[str] = None
        self._board_text: Optional[str] = None
        self._wait_text = ""
        self._chat = None                  # the opponent's chat port, online play only
        self._chat_disabled = False        # online, but the player turned chat off
        self._cp = _ChatState()            # the side panel's state (online play only)
        self._chat_sig: Optional[str] = None
        self.you = Seat("You", Side.LEFT)
        self.opponent = Seat("Computer", Side.RIGHT)

    def set_players(self, you: Seat, opponent: Seat) -> None:
        """Say who is playing and where each hand goes on *this* screen."""
        if opponent.side is you.side:                 # two hands can't share a side
            opponent = Seat(opponent.name, you.side.other)
        self.you, self.opponent = you, opponent

    # -- small helpers ---------------------------------------------------

    def _say(self, message: str = "", style: str = "") -> None:
        self.console.print(Text(message, style=style))

    def _art_on(self) -> bool:
        return (
            not self.plain
            and self._game_width() >= MIN_ART_COLUMNS
            and self.console.height >= MIN_ART_ROWS
        )

    def _pause(self, seconds: float) -> None:
        if self.console.is_terminal:
            time.sleep(seconds)

    def _clear(self) -> None:
        if self.console.is_terminal:
            self.console.clear()

    def _box(self):
        return box.ASCII if self.ascii_only else box.ROUNDED

    def _vcenter(self, parts: Sequence[RenderableType]) -> Group:
        """Pad above so the block sits in the vertical middle of the screen."""
        height = len(self.console.render_lines(Group(*parts), pad=False))
        top = max(0, (self.console.height - height - 1) // 2)
        return Group(*[_line()] * top, *parts)

    def _interactive(self) -> bool:
        return not self.plain and terminal.is_interactive()

    def _logo(self) -> list[RenderableType]:
        """The RPS GAME banner, or a one-line title on small terminals."""
        if self.console.width >= 60 and self.console.height >= 22:
            if self._logo_text is None:
                self._logo_text = pyfiglet.figlet_format("RPS GAME", font="slant").rstrip()
            return [Align.center(Text(self._logo_text, style="bold cyan")), _line()]
        return [_line("ROCK PAPER SCISSORS", "bold cyan"), _line()]

    # -- menus -------------------------------------------------------------

    def choose(
        self,
        title: str,
        options: Sequence[Option],
        *,
        crumbs: str = "",
        back_label: str = "back",
        start: int = 0,
        header: Sequence[RenderableType] = (),
        plain_header: Sequence[str] = (),
        idle: Optional[Callable[[], str]] = None,
    ) -> Optional[str]:
        """Show a menu. Returns the chosen option's value, or None for back/exit.

        ``start`` is the index the cursor begins on (rich mode). ``header`` (rich) and
        ``plain_header`` (plain) are shown above the options, e.g. a results table.
        ``idle`` is polled while waiting for a key and returns a status line to show
        (rich mode only), e.g. "Bob wants to play again."
        """
        if not self._interactive():
            return self._choose_plain(title, options, crumbs, back_label, plain_header)
        return self._choose_rich(title, options, crumbs, back_label, start, header, idle)

    def _choose_plain(self, title, options, crumbs, back_label, plain_header=()) -> Optional[str]:
        self._say()
        if crumbs:
            self._say(crumbs, "dim")
        self._say(title, "bold")
        for line in plain_header:
            self._say(line)
        for i, o in enumerate(options, 1):
            tag = f" ({o.tag})" if o.tag else ""
            desc = f" - {o.description}" if o.description else ""
            self._say(f"  {i}. {o.label}{tag}{desc}")
        while True:
            self._plain_chat_flush()
            typed = input(f"Choose 1-{len(options)}, or q to {back_label}: ")
            if self._plain_chat_command(typed):
                continue
            raw = typed.strip().lower()
            if raw in BACK_WORDS:
                return None
            if raw.isdigit() and 1 <= int(raw) <= len(options):
                option = options[int(raw) - 1]
                if option.enabled:
                    return option.value
                self._say(f"{option.label} is {option.tag or 'not available'}.")
            else:
                self._say(f"Please type a number from 1 to {len(options)}.")

    def _menu_screen(self, title, options, index, crumbs, notice, hint, header=()) -> Group:
        if header:                          # a results-style screen: no logo, save the rows
            parts: list[RenderableType] = [_line(title, "bold"), _line(), *header, _line()]
        else:
            parts = self._logo()
            if crumbs:
                parts.append(_line(crumbs, "dim"))
            parts += [_line(title, "bold"), _line()]
        max_w = max(10, self._game_width() - 2)
        render_opts = self.console.options.update(width=self._game_width())
        before_h = len(self.console.render_lines(Group(*parts), render_opts, pad=False))
        max_rows = max(3, self.console.height - before_h - 6)
        total = len(options)
        if total > max_rows:
            half = max_rows // 2
            start_i = max(0, min(index - half, total - max_rows))
            end_i = start_i + max_rows
        else:
            start_i, end_i = 0, total
        rows = []
        for i in range(start_i, end_i):
            o = options[i]
            selected = i == index
            label = o.label + (f"  ({o.tag})" if o.tag else "")
            if selected:
                style = "bold cyan" if o.enabled else "bold"
            else:
                style = "" if o.enabled else "dim"
            rows.append(Text(("> " if selected else "  ") + label, style=style, no_wrap=True))
        parts.append(Align.center(Group(*rows)))
        desc = (
            self._ellipsize(options[index].description, max_w)
            if options[index].description else ""
        )
        window_note = f"Showing {start_i + 1}-{end_i} of {total}" if total > max_rows else ""
        shown_notice = notice or window_note
        notice_style = "yellow" if notice else "dim"
        parts += [
            _line(),
            _line(desc, "dim"),
            _line(shown_notice, notice_style),
            _line(),
            _line(self._ellipsize(hint, max_w), "dim"),
        ]
        return self._compose(parts)

    def _choose_rich(self, title, options, crumbs, back_label, start=0, header=(),
                     idle=None) -> Optional[str]:
        updown = "Up/Down" if self.ascii_only else "\u2191/\u2193"
        hint = f"{updown} move   Enter select   Esc {back_label}"
        if self._chat_active():
            hint += "   / chat"
        index, notice = max(0, min(start, len(options) - 1)), ""
        terminal.flush_input()
        self._clear()
        live = Live(console=self.console, auto_refresh=False)
        live.start()
        try:
            while True:
                status = idle() if idle is not None else ""
                live.update(
                    self._menu_screen(title, options, index, crumbs, notice or status, hint,
                                      header),
                    refresh=True,
                )
                key = terminal.read_key(timeout=0.3) if idle is not None else terminal.read_key()
                if key is None:                     # nothing pressed: just refresh the status
                    continue
                if self._chat_active():
                    if key == "/" and not self._panel_possible() and not self._cp.typing:
                        live.stop()                  # too narrow for a panel: full-screen chat
                        self._chat_screen()
                        self._clear()
                        live = Live(console=self.console, auto_refresh=False)
                        live.start()
                        continue
                    if self._chat_key(key):
                        continue
                notice = ""
                select = key in (terminal.KEY_ENTER, terminal.KEY_RIGHT, " ")
                if key in (terminal.KEY_UP, "k"):
                    index = (index - 1) % len(options)
                elif key in (terminal.KEY_DOWN, "j"):
                    index = (index + 1) % len(options)
                elif len(key) == 1 and key.isdigit() and 1 <= int(key) <= len(options):
                    index, select = int(key) - 1, True
                elif key in (terminal.KEY_ESC, terminal.KEY_LEFT, terminal.KEY_BACKSPACE,
                             "q", "b"):
                    return None
                if select:
                    option = options[index]
                    if option.enabled:
                        return option.value
                    notice = f"{option.label} is {option.tag or 'not available yet'}."
        finally:
            live.stop()

    def ask_number(self, title: str, low: int, high: int, *, crumbs: str = "") -> Optional[int]:
        """Ask for an integer in [low, high]. None means the player went back."""
        if not self._interactive():
            return self._ask_number_plain(title, low, high)
        digits, notice = "", ""
        terminal.flush_input()
        self._clear()
        live = Live(console=self.console, auto_refresh=False)
        live.start()
        try:
            while True:
                parts: list[RenderableType] = self._logo()
                if crumbs:
                    parts.append(_line(crumbs, "dim"))
                parts += [
                    _line(title, "bold"),
                    _line(),
                    _line(f"> {digits}_", "bold cyan"),
                    _line(),
                    _line(notice, "yellow"),
                    _line(),
                    _line(f"Type a number from {low} to {high}   Enter confirm   Esc back", "dim"),
                ]
                live.update(self._vcenter(parts), refresh=True)
                key = terminal.read_key()
                notice = ""
                if len(key) == 1 and key.isdigit():
                    if len(digits) < len(str(high)):
                        digits += key
                elif key == terminal.KEY_BACKSPACE:
                    digits = digits[:-1]
                elif key == terminal.KEY_ESC:
                    return None
                elif key == terminal.KEY_ENTER:
                    if digits and low <= int(digits) <= high:
                        return int(digits)
                    notice = f"Please enter a number between {low} and {high}."
        finally:
            live.stop()

    def _ask_number_plain(self, title: str, low: int, high: int) -> Optional[int]:
        self._say()
        self._say(title, "bold")
        while True:
            raw = input(f"Number from {low} to {high}, or q to go back: ").strip().lower()
            if raw in BACK_WORDS:
                return None
            if raw.isdigit() and low <= int(raw) <= high:
                return int(raw)
            self._say(f"Please enter a number between {low} and {high}.")

    def ask_text(
        self,
        title: str,
        *,
        crumbs: str = "",
        validator: Optional[Callable[[str], Optional[str]]] = None,
        max_cells: int = 40,
        mask: bool = False,
        initial: str = "",
    ) -> Optional[str]:
        """Free-text entry (names, passkeys, codes).

        ``validator(text)`` returns an error message, or None when the text is
        fine; Enter is refused until it passes. With ``mask`` the text is shown
        as bullets and, in plain mode, read without echo. Returns the text, or
        None if the player went back (Esc, or ``/back`` in plain mode).
        """
        if not self._interactive():
            return self._ask_text_plain(title, validator, mask)
        bullet = "*" if self.ascii_only else "\u2022"
        text, notice = initial, ""
        terminal.flush_input()
        self._clear()
        live = Live(console=self.console, auto_refresh=False)
        live.start()
        try:
            while True:
                shown = bullet * len(text) if mask else text
                parts: list[RenderableType] = self._logo()
                if crumbs:
                    parts.append(_line(crumbs, "dim"))
                parts += [
                    _line(title, "bold"),
                    _line(),
                    _line(f"> {shown}_", "bold cyan"),
                    _line(),
                    _line(notice, "yellow"),
                    _line(),
                    _line(("Typing is hidden   " if mask else "") + "Enter confirm   Esc back",
                          "dim"),
                ]
                live.update(self._vcenter(parts), refresh=True)
                key = terminal.read_key()
                notice = ""
                if key == terminal.KEY_ESC:
                    return None
                if key == terminal.KEY_BACKSPACE:
                    text = text[:-1]
                elif key == "\x15":                         # Ctrl-U clears the line
                    text = ""
                elif key == terminal.KEY_ENTER:
                    error = validator(text) if validator else None
                    if error:
                        notice = error
                    else:
                        return text
                elif key and len(key) == 1 and (key.isprintable() or key in "\u200c\u200d"):
                    if cell_len(text + key) > max_cells:
                        notice = f"That is the maximum length ({max_cells})."
                    else:
                        text += key
        finally:
            live.stop()

    def _ask_text_plain(self, title, validator, mask) -> Optional[str]:
        self._say()
        self._say(title, "bold")
        prompt = "(type /back to go back) > "
        while True:
            raw = getpass.getpass(prompt) if mask else input(prompt)
            if raw.strip().lower() == "/back":
                return None
            error = validator(raw) if validator else None
            if error is None:
                return raw
            self._say(error)

    def waiting(self, title: str, *, crumbs: str = "", lines: Sequence[str] = (),
                secret: Optional[str] = None) -> Waiter:
        """Use as ``with ui.waiting("...") as w:`` and call ``w.tick()`` while waiting."""
        return Waiter(self, title, crumbs, lines, secret)

    def message(self, title: str, lines: Sequence[str], *, crumbs: str = "") -> None:
        """A centred message that waits for a key (plain mode just prints it)."""
        if not self._interactive():
            self._say()
            self._say(title, "bold")
            for line in lines:
                self._say(line)
            return
        parts: list[RenderableType] = self._logo()
        if crumbs:
            parts.append(_line(crumbs, "dim"))
        parts += [_line(title, "bold"), _line(), *[_line(l) for l in lines],
                  _line(), _line("Press any key to continue", "dim")]
        self._clear()
        self.console.print(self._vcenter(parts))
        terminal.flush_input()
        terminal.read_key()

    def confirm(self, question: str, *, crumbs: str = "") -> bool:
        """Yes/no question; anything but an explicit yes means no."""
        if not self._interactive():
            return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
        terminal.flush_input()
        self._clear()
        parts: list[RenderableType] = self._logo()
        if crumbs:
            parts.append(_line(crumbs, "dim"))
        parts += [_line(question, "bold"), _line(),
                  Text.assemble("[", ("y", "bold"), "] Yes     [", ("n", "bold"), "] No",
                                justify="center")]
        self.console.print(self._vcenter(parts))
        while True:
            key = terminal.read_key()
            if key and key.lower() == "y":
                return True
            if key and (key.lower() in ("n", "q") or key in (terminal.KEY_ESC, terminal.KEY_ENTER)):
                return False

    def farewell(self) -> None:
        if not self.plain:
            self._clear()
        self._say("Thanks for playing!", "bold")

    # -- game intro ----------------------------------------------------------

    def intro(self, *, best_of: Optional[int], rounds: Optional[int], difficulty: str,
              first_to: Optional[int] = None) -> None:
        """Plain mode prints a header; rich mode goes straight to the round screen."""
        if not self.plain:
            return
        self._say()
        self._say("ROCK PAPER SCISSORS", "bold")
        who = f"{self.opponent.name}: {difficulty}" if difficulty else f"Opponent: {self.opponent.name}"
        self._say(f"Mode: {mode_text(best_of, rounds, first_to)}   {who}")
        self._say("Type r, p or s (or 1, 2, 3). Type q to quit.", "dim")
        if self._chat_active():
            self._say("Chat: type /message to send, / alone to read, /mute to hide.", "dim")

    # -- round lifecycle --------------------------------------------------

    @staticmethod
    def _snapshot(match: Match, session: Score) -> _Board:
        return _Board(
            session=replace(session),
            match=replace(match.score) if match.wins_needed is not None else None,
            needed=match.wins_needed,
            played=len(match.rounds),
            max_rounds=match.max_rounds,
        )

    # -- chat ----------------------------------------------------------------

    def set_chat(self, port, *, disabled: bool = False) -> None:
        """Attach the other player's chat (online play), or detach it with None.
        ``disabled`` says chat exists but is switched off, so "/" can explain itself."""
        self._chat = port
        self._chat_disabled = bool(disabled and port is None)
        self._cp = _ChatState()

    def _chat_active(self) -> bool:
        return self._chat is not None and bool(getattr(self._chat, "chat_enabled", False))

    def _ellipsize(self, text: str, width: int) -> str:
        if cell_len(text) <= width:
            return text
        dots = "..." if self.ascii_only else "\u2026"
        return set_cell_size(text, max(1, width - len(dots))).rstrip() + dots

    # -- the chat side panel -------------------------------------------------

    def _panel_possible(self) -> bool:
        """Is the terminal wide enough to keep the arena *and* a chat panel beside it?"""
        return self.console.width - MIN_ART_COLUMNS - 1 >= CHAT_PANEL_MIN

    def _panel_width(self) -> int:
        """Columns the panel takes right now (0 when hidden or it can't fit)."""
        if not (self._chat_active() and self._cp.visible and self._panel_possible()):
            return 0
        return min(CHAT_PANEL_MAX, self.console.width - MIN_ART_COLUMNS - 1)

    def _game_width(self) -> int:
        """Columns left for the game itself."""
        pw = self._panel_width()
        return self.console.width - (pw + 1) if pw else self.console.width

    def _compose(self, parts: Sequence[RenderableType]) -> Group:
        """Centre ``parts`` on the screen, with the chat panel on the right if it is showing.
        The panel is exactly as tall as the game, so opening it never moves the game."""
        pw = self._panel_width()
        if not pw:
            return self._vcenter(parts)
        left_w = self.console.width - pw - 1
        left = Group(*parts)
        height = len(self.console.render_lines(left, self.console.options.update(width=left_w),
                                               pad=False))
        grid = Table.grid(padding=0)
        grid.add_column(width=left_w)
        grid.add_column(width=1)
        grid.add_column(width=pw)
        grid.add_row(left, "", self._chat_panel(pw, height))
        top = max(0, (self.console.height - height - 1) // 2)
        return Group(*[_line()] * top, grid)

    def _chat_key(self, key: str) -> bool:
        """Offer a key to the chat. Returns True if chat used it.

        ``/`` opens the panel and starts typing; while typing every key goes into the
        message (Enter sends, ``/`` on an empty line closes the panel, Esc stops typing
        but leaves the panel up so you can keep watching). Not typing, Esc hides it."""
        port, cp = self._chat, self._cp
        if cp.typing:
            cp.notice = ""
            if key == "/" and not cp.text.strip():
                cp.visible = cp.typing = False
                cp.text = ""
            elif key == terminal.KEY_ESC:
                cp.typing = False
            elif key == terminal.KEY_ENTER:
                if cp.text.strip():
                    error = port.send_chat(cp.text)
                    if error:
                        cp.notice = error
                    else:
                        cp.text = ""
            elif key == terminal.KEY_BACKSPACE:
                cp.text = cp.text[:-1]
            elif key == "\x15":                                  # Ctrl-U clears the line
                cp.text = ""
            elif len(key) == 1 and (key.isprintable() or key in "\u200c\u200d"):
                if len(cp.text) >= MAX_CHAT_CHARS:
                    cp.notice = f"That is the maximum length ({MAX_CHAT_CHARS})."
                else:
                    cp.text += key
            return True
        if key == "/":
            if self._panel_possible():
                cp.visible = cp.typing = True
                port.chat_mark_read()
            else:
                self._open_chat()                                 # too narrow for a panel
            return True
        if key == terminal.KEY_ESC and cp.visible:
            cp.visible = False
            return True
        return False

    def _chat_sync(self) -> None:
        """Redraw the round screen if anything chat shows has changed."""
        if not self._chat_active() or self._live is None:
            return
        port, cp = self._chat, self._cp
        showing = self._panel_width() > 0
        if showing:
            port.chat_mark_read()
        preview = None if showing else self._chat_text()
        lines = tuple((l.sender, l.text) for l in port.chat_lines(CHAT_PANEL_MESSAGES))
        sig = (showing, preview.plain if preview else None, cp.typing, cp.text, cp.notice,
               port.chat_muted, lines if showing else None, self.console.size)
        if sig != self._chat_sig:
            self._chat_sig = sig
            self._draw(chat=preview)

    def _panel_rows(self, line, port, inner: int) -> list[Text]:
        if line.sender == "me":
            row = Text.assemble(("You", "bold cyan"), ": ", line.text)
        elif line.sender == "them":
            row = Text.assemble((port.name, "bold magenta"), ": ", line.text)
        else:
            row = Text(line.text, style="dim italic")
        wrapped = row.wrap(self.console, inner, overflow="fold")
        rows = list(wrapped[:CHAT_MESSAGE_LINES])
        if len(wrapped) > CHAT_MESSAGE_LINES:                     # a long message is cut, not allowed to push others out
            last = rows[-1].copy()
            last.truncate(inner - 3, overflow="crop")
            last.append("..." if self.ascii_only else "\u2026")
            rows[-1] = last
        return rows

    def _chat_panel(self, width: int, height: int) -> Panel:
        port, cp = self._chat, self._cp
        inner = max(8, width - 4)
        budget = max(2, height - 5)                               # borders, spacer, input and hint rows
        shown: list[Text] = []
        used = 0
        for line in reversed(port.chat_lines(CHAT_PANEL_MESSAGES)):   # newest first until full
            rows = self._panel_rows(line, port, inner)
            if used + len(rows) > budget:
                break
            shown = rows + shown
            used += len(rows)
        history: list[RenderableType] = [Text("")] * (budget - used) + shown
        if cp.typing:
            tail = cp.text[-(inner - 3):]
            entry = Text("> " + tail + "_", style="bold cyan", no_wrap=True, overflow="crop")
            hint = "Enter send  Esc stop  / close"
        else:
            entry = Text("/ to type", style="dim")
            hint = "Esc hide   m mute"
        notice = cp.notice
        if not notice and getattr(port, "error", None) is not None:
            notice = f"{port.name} has left the game."
        footer = Text(notice or hint, style="yellow" if notice else "dim",
                      no_wrap=True, overflow="ellipsis")
        title = "Chat" + ("  (muted)" if port.chat_muted else "")
        return Panel(Group(*history, Text(""), entry, footer), title=title, box=self._box(),
                     width=width, height=height, padding=(0, 1))

    def _chat_text(self, *, menu: bool = False, used: int = 0) -> Text:
        """The one-line chat preview: newest message, unread count and the key to open chat."""
        port = self._chat
        if port.chat_muted:
            return _line(f"Chat from {port.name} is muted" + ("" if menu else "   m unmute"), "dim")
        latest, unread = port.chat_preview(), port.chat_unread()
        if not latest:
            return _line("Press / to chat" + ("" if menu else "   m mute"), "dim")
        room = max(10, self.console.width - 28 - used)
        suffix = f"  ({unread} new)" if unread else ""
        return _line(f"{port.name}: {self._ellipsize(latest, room)}{suffix}   / chat",
                     "bold cyan" if unread else "dim")

    def _toggle_mute(self) -> None:
        self._chat.set_chat_muted(not self._chat.chat_muted)

    def _open_chat(self) -> None:
        """Show the chat screen over the round screen, then put the round screen back."""
        was_live = self._live is not None
        self.end_round()
        self._chat_screen()
        self._wait_text, self._chat_sig = "", None               # whatever was drawn must be redrawn
        if was_live:
            self._clear()
            self._live = Live(console=self.console, auto_refresh=False)
            self._live.start()
            self._draw()

    def _chat_screen(self) -> None:
        """Full-screen chat. Enter sends; ``/`` on an empty line (or Esc) goes back.
        A slash after the first character is just a slash. New messages appear live."""
        port = self._chat
        text, notice = "", ""
        terminal.flush_input()
        self._clear()
        live = Live(console=self.console, auto_refresh=False)
        live.start()
        try:
            while True:
                port.chat_mark_read()
                live.update(self._chat_view(text, notice), refresh=True)
                key = terminal.read_key(timeout=0.25)
                if key is None:
                    continue
                notice = ""
                if key == terminal.KEY_ESC or (key == "/" and not text.strip()):
                    return                                    # "/" on an empty (or all-spaces) line
                if key == terminal.KEY_ENTER:
                    if text.strip():
                        error = port.send_chat(text)
                        if error:
                            notice = error
                        else:
                            text = ""
                elif key == terminal.KEY_BACKSPACE:
                    text = text[:-1]
                elif key == "\x15":                              # Ctrl-U clears the line
                    text = ""
                elif len(key) == 1 and (key.isprintable() or key in "\u200c\u200d"):
                    if len(text) >= MAX_CHAT_CHARS:
                        notice = f"That is the maximum length ({MAX_CHAT_CHARS})."
                    else:
                        text += key
        finally:
            live.stop()

    def _chat_view(self, text: str, notice: str) -> Group:
        port = self._chat
        title = f"Chat with {port.name}" + ("  (muted)" if port.chat_muted else "")
        budget = max(3, self.console.height - 9)
        shown: list[Text] = []
        used = 0
        for line in reversed(port.chat_lines(60)):             # newest first, until the screen is full
            if line.sender == "me":
                row = Text.assemble(("You", "bold cyan"), ": ", line.text)
            elif line.sender == "them":
                row = Text.assemble((port.name, "bold magenta"), ": ", line.text)
            else:
                row = Text(line.text, style="dim italic")
            height = len(self.console.render_lines(row, pad=False))
            if used + height > budget:
                break
            shown.append(row)
            used += height
        shown.reverse()
        history: list[RenderableType] = [_line()] * (budget - used) + shown
        if not notice and getattr(port, "error", None) is not None:
            notice = f"{port.name} has left the game."
        parts: list[RenderableType] = [
            _line(title, "bold"), _line(), *history, _line(),
            Text("> " + text + "_", style="bold cyan"),
            _line(notice, "yellow"),
            _line("Enter send   / or Esc back   (messages are never saved)", "dim"),
        ]
        return self._vcenter(parts)

    # -- chat in plain mode: "/message" sends, "/" reads, "/mute" hides ---------

    def _plain_chat_flush(self) -> None:
        """Print anything new the other player has written."""
        if self._chat_active():
            for line in self._chat.chat_take_unread():
                self._say(f"{self._chat.name}: {line.text}", "cyan")

    def _plain_chat_command(self, raw: str) -> bool:
        """Handle a line starting with "/". Returns True if it was a chat command."""
        raw = raw.strip()
        if raw.startswith("/") and self._chat_disabled:
            self._say(CHAT_OFF_TEXT, "yellow")
            return True
        if not raw.startswith("/") or not self._chat_active():
            return False
        body, port = raw[1:].strip(), self._chat
        if not body:
            lines = port.chat_lines(10)
            if not lines:
                self._say("No chat messages yet. Type /message to send one.", "dim")
            for line in lines:
                who = "You" if line.sender == "me" else port.name
                self._say(line.text if line.sender == "note" else f"{who}: {line.text}")
            port.chat_mark_read()
        elif body.lower() in ("mute", "unmute"):
            port.set_chat_muted(body.lower() == "mute")
            self._say("Chat muted." if body.lower() == "mute" else "Chat unmuted.", "dim")
        else:
            error = port.send_chat(body)
            if error:
                self._say(error, "yellow")
        return True

    def start_round(self, match: Match, session: Score, difficulty: str, *,
                    note: str = "") -> None:
        """Begin a round: in rich mode, wipe the screen and draw it fresh."""
        number = len(match.rounds) + 1
        of = f" of {match.max_rounds}" if match.max_rounds else ""
        self._wait_text = ""                           # a new round may need the same waiting text again
        self._chat_sig = None
        if self.plain:
            self._say()
            self._say(f"Round {number}{of}", "bold")
            return
        self._board = self._snapshot(match, session)
        title_parts = [
            "ROCK PAPER SCISSORS",
            f"{self.opponent.name}: {difficulty}" if difficulty else f"vs {self.opponent.name}",
            f"Round {number}{of}",
            *([note] if note else []),
        ]
        self._view = _View(
            title="   |   ".join(title_parts),
            title_short="  |  ".join(["RPS", *title_parts[1:]]),
            caption=_line("Your move!", "dim"),
            prompt=self._choices_prompt(chat=self._chat_active()),
            board=self._board,
            chat=self._chat_text() if self._chat_active() and not self._panel_width() else None,
        )
        self._clear()
        self._live = Live(console=self.console, auto_refresh=False)
        self._live.start()
        self._draw()

    def opponent_wait(self, text: str, leave_prompt: str = "") -> bool:
        """Called repeatedly while waiting on the other player.
        Returns False if the player chose to leave (after confirming)."""
        if self._live is None:                       # plain mode: say each new thing once
            self._plain_chat_flush()
            if text != self._wait_text:
                self._wait_text = text
                self._say(text, "dim")
            return True
        chat = self._chat_active()
        if text != self._wait_text:
            self._wait_text = text
            hint = "Press q to leave (you forfeit the game)"
            self._draw(prompt=_line(text, "bold"),
                       notice=_line(("/ chat   " if chat else "") + hint, "dim"))
        if self._interactive():
            while True:                              # use every waiting key, so typing never lags
                key = terminal.read_key(timeout=0)
                if key is None:
                    break
                if chat and self._chat_key(key):
                    continue
                if chat and key.lower() == "m":
                    self._toggle_mute()
                    self._chat_sig = None
                elif key.lower() == "q" or key == terminal.KEY_ESC:
                    if not leave_prompt or self._confirm_leave(leave_prompt):
                        return False
                    self._wait_text, self._chat_sig = "", None   # the screen was rebuilt
        self._chat_sync()
        return True

    def end_round(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None

    # -- move input ------------------------------------------------------

    def ask_move(self, idle: Optional[Callable[[], str]] = None,
                 leave_prompt: str = "") -> Optional[Move]:
        """Return the chosen Move, or None if the player wants to quit.

        Online play passes ``idle`` (polled while waiting; returns a status line such
        as "Bob has locked in", and may raise if the opponent is gone) and a
        ``leave_prompt`` (asked before quitting, since leaving forfeits the game)."""
        if not self._interactive():
            return self._ask_line(leave_prompt)
        return self._ask_key(idle, leave_prompt)

    def _ask_line(self, leave_prompt: str = "") -> Optional[Move]:
        while True:
            self._plain_chat_flush()
            raw = input("Your move (rock, paper, scissors, or quit): ")
            if self._plain_chat_command(raw):
                continue
            if raw.strip().lower() in QUIT_WORDS:
                if leave_prompt and not self.confirm(leave_prompt):
                    continue
                return None
            move = Move.parse(raw)
            if move:
                return move
            self._say(
                f"'{raw.strip()}' is not a valid move. "
                "Use r, p, s, 1, 2, 3, a full word, or q to quit."
            )

    @staticmethod
    def _choices_prompt(chat: bool = False) -> Text:
        return Text.assemble(
            "[", ("r", "bold"), "]ock  ",
            "[", ("p", "bold"), "]aper  ",
            "[", ("s", "bold"), "]cissors  ",
            "[", ("q", "bold"), "]uit",
            *(["  [", ("/", "bold"), "] chat"] if chat else []),
            justify="center",
        )

    def _confirm_leave(self, question: str) -> bool:
        """Ask "really leave?" over the round screen, and put the screen back if not."""
        was_live = self._live is not None
        self.end_round()
        leaving = self.confirm(question)
        if not leaving and was_live:
            self._clear()
            self._live = Live(console=self.console, auto_refresh=False)
            self._live.start()
            self._draw()
        return leaving

    def _ask_key(self, idle=None, leave_prompt: str = "") -> Optional[Move]:
        terminal.flush_input()
        last = None
        while True:
            if idle is not None:
                status = idle()
                if status != last:
                    last = status
                    self._draw(notice=_line(status, "dim"))
                self._chat_sync()
                key = terminal.read_key(timeout=0.25)
                if key is None:
                    continue
            else:
                key = terminal.read_key()
            if self._chat_active() and self._chat_key(key):
                last = None                          # chat used the key (it may have rebuilt the screen)
                continue
            if key == "/" and self._chat_disabled:
                self._draw(notice=_line(CHAT_OFF_TEXT, "yellow"))
                last = None
                continue
            if key.lower() == "m" and self._chat_active():
                self._toggle_mute()
                self._chat_sig = None
                continue
            if key.lower() == "q":
                if leave_prompt and not self._confirm_leave(leave_prompt):
                    last = None
                    continue
                return None
            move = Move.parse(key)
            if move:
                self._draw(prompt=_line(f"You chose {move}.", "bold"), notice=_line())
                return move
            if len(key) == 1 and key.strip() and key.isprintable():
                self._draw(
                    notice=_line(f"'{key}' is not a move. Use r, p, s (or 1-3), or q.", "yellow")
                )

    # -- rendering (round screen) ----------------------------------------

    def _draw(self, **changes) -> None:
        if self._live is None:
            return
        self._view = replace(self._view, **changes)
        self._live.update(self._render(self._view), refresh=True)

    def _render(self, v: _View) -> Group:
        narrow = self._game_width() < NARROW_GAME_COLUMNS
        title = v.title_short if narrow and v.title_short else v.title
        parts: list[RenderableType] = [_line(title, "bold"), _line()]
        art_on = self._art_on()
        caption = v.caption
        if art_on:
            parts += self._arena(v)
        else:
            left_seat, right_seat = self._seats_by_side()
            left_style = FADED_STYLE if v.left_fade else PLAYER_STYLE
            right_style = FADED_STYLE if v.right_fade else CPU_STYLE
            parts.append(
                Text.assemble(
                    (f"{left_seat.name.upper()}: ", "bold"), (v.left_move, left_style), "      ",
                    (f"{right_seat.name.upper()}: ", "bold"), (v.right_move, right_style),
                    justify="center",
                )
            )
            if v.ko and "K.O.!" not in caption.plain:
                caption = caption.copy()
                caption.append("  K.O.!" if caption.plain else "K.O.!", KO_STYLE)
        parts += [caption, _line()]
        if v.board is not None:
            parts += self._scoreboard_heading(SCOREBOARD_BIG_MIN_ROWS)
            parts.append(Align.center(self._board_table(v.board)))
        parts += [_line(), v.prompt, v.notice]
        if v.chat is not None:                                    # the panel replaces the one-liner,
            parts.append(_line() if self._panel_width() else v.chat)   # but its row stays: no jumping
        return self._compose(parts)

    def _arena(self, v: _View) -> list[RenderableType]:
        w = art.WIDTH
        gap = GAP + 2 * v.spread
        pad = " " * max(0, (self._game_width() - (2 * w + gap)) // 2)
        left_seat, right_seat = self._seats_by_side()
        header = Text.assemble(
            pad, (center_cells(left_seat.name.upper(), w), "bold"), " " * gap,
            (center_cells(right_seat.name.upper(), w), "bold"),
        )
        left_art = art.fade_hand(v.left_art) if self.ascii_only and v.left_fade else v.left_art
        right_art = art.fade_hand(v.right_art) if self.ascii_only and v.right_fade else v.right_art
        left_style = FADED_STYLE if v.left_fade else PLAYER_STYLE
        right_style = FADED_STYLE if v.right_fade else CPU_STYLE
        burst = {
            2: center_cells("\\ | /", gap),
            3: center_cells("-- K.O. --", gap),
            4: center_cells("/ | \\", gap),
        }
        rows = []
        for idx, (l, r) in enumerate(zip(left_art, right_art)):
            mid: str | tuple[str, str] = (
                (burst[idx], KO_STYLE) if v.ko and idx in burst else " " * gap
            )
            rows.append(Text.assemble(pad, (l, left_style), mid, (r, right_style)))
        rows = [_line()] * v.lift + rows + [_line()] * (1 - v.lift)
        rule = Rule(characters="=", style="dim")
        return [header, rule, *rows, rule]

    def _seats_by_side(self) -> tuple[Seat, Seat]:
        """(left seat, right seat) as drawn on this screen."""
        if self.you.side is Side.LEFT:
            return self.you, self.opponent
        return self.opponent, self.you

    def _hands(self, you_move: Optional[Move], opp_move: Optional[Move]):
        """(left_art, right_art) for the two moves, honouring who sits where.

        The left seat always uses right-facing art and the right seat left-facing
        art, so the hands point at each other whichever side you chose. A None
        move means a closed fist.
        """
        def pick(move, facing_right: bool):
            if move is None:
                return art.FIST_RIGHT if facing_right else art.FIST_LEFT
            return (art.HANDS_RIGHT if facing_right else art.HANDS_LEFT)[move]

        if self.you.side is Side.LEFT:
            return pick(you_move, True), pick(opp_move, False)
        return pick(opp_move, True), pick(you_move, False)

    def _scoreboard_heading(self, big_min_rows: int) -> list[RenderableType]:
        """A medium-size SCOREBOARD banner when the screen is tall enough,
        otherwise a single bold line so nothing gets pushed off a small terminal."""
        if self.plain:
            return []
        if self.console.height >= big_min_rows and self.console.width >= 50:
            if self._board_text is None:
                self._board_text = pyfiglet.figlet_format(
                    "SCOREBOARD", font="cybermedium", width=200
                ).rstrip("\n")
            return [Align.center(Text(self._board_text, style="bold"))]
        return [_line("SCOREBOARD", "bold")]

    def _board_table(self, b: _Board) -> Table:
        table = Table(box=self._box(), header_style="bold", expand=False)
        table.add_column("Wins", style="green", justify="center", min_width=6)
        table.add_column("Losses", style="red", justify="center", min_width=6)
        table.add_column("Draws", style="yellow", justify="center", min_width=6)
        narrow = self._game_width() < NARROW_GAME_COLUMNS
        table.add_column("Streak" if narrow else "Win streak", justify="center",
                         min_width=6 if narrow else 10)
        row = [str(b.session.wins), str(b.session.losses),
               str(b.session.draws), str(b.session.streak)]
        if b.match is not None:
            table.add_column(f"First to {b.needed}" if narrow else f"Match (first to {b.needed})",
                             justify="center")
            row.append(f"{b.match.wins} - {b.match.losses}")
        if b.max_rounds is not None:
            table.add_column("Round", justify="center", min_width=7)
            row.append(f"{b.played} / {b.max_rounds}")
        table.add_row(*row)
        return table

    def _max_spread(self) -> int:
        room = (self._game_width() - 2 * art.WIDTH - GAP) // 2 - 1
        return max(0, min(12, room))

    # -- showing a round ---------------------------------------------------

    def show_round(self, rnd: Round, match: Match, session: Score) -> None:
        if self.plain:
            self._show_round_plain(rnd, match, session)
            return

        verdict = OUTCOME_TEXT[rnd.outcome].upper()
        if rnd.outcome is Outcome.WIN and session.streak >= 2:
            verdict += f"   ({session.streak} wins in a row)"

        if self.animate:
            self._animate_countdown()
        left_art, right_art = self._hands(rnd.player, rnd.opponent)
        you_move, opp_move = str(rnd.player), str(rnd.opponent)
        left_move, right_move = (
            (you_move, opp_move) if self.you.side is Side.LEFT else (opp_move, you_move)
        )
        if rnd.outcome is Outcome.LOSS:
            left_fade = self.you.side is Side.LEFT
            right_fade = self.you.side is Side.RIGHT
        elif rnd.outcome is Outcome.WIN:
            left_fade = self.you.side is Side.RIGHT
            right_fade = self.you.side is Side.LEFT
        else:
            left_fade = False
            right_fade = False
        ko = match.is_over and match.winner is not Outcome.DRAW
        self._draw(
            left_art=left_art, right_art=right_art,
            left_move=left_move, right_move=right_move,
            left_fade=left_fade, right_fade=right_fade,
            ko=ko,
            spread=0, lift=0,
            caption=_line(verdict, OUTCOME_STYLE[rnd.outcome]),
            prompt=_line(f"You played {rnd.player}. {self.opponent.name} played {rnd.opponent}."),
            notice=_line(),
        )
        self._pause(HOLD_REVEAL)

        # Score updates here, then the next round wipes the hands away.
        self._board = self._snapshot(match, session)
        self._draw(board=self._board, notice=self._match_notice(match))
        self._pause(HOLD_SCORE)

    def _match_notice(self, match: Match) -> Text:
        if not match.is_over:
            return _line()
        text, style = _match_summary(match, self.opponent.name)
        if match.max_rounds is None:
            text += " A new match starts next round."
        return _line(text, style)

    def _animate_countdown(self) -> None:
        art_on = self._art_on()
        blank = dict(
            caption=_line(), prompt=_line(), notice=_line(),
            left_move="?", right_move="?",
            left_fade=False, right_fade=False, ko=False,
        )
        fist_l, fist_r = self._hands(None, None)
        if art_on:
            for spread in range(self._max_spread(), -1, -1):      # fists close in
                self._draw(left_art=fist_l, right_art=fist_r,
                           spread=spread, lift=0, **blank)
                time.sleep(0.015)
        for count in ("3", "2", "1"):                              # pump and count
            for lift in ((1, 0) if art_on else (0,)):
                self._draw(left_art=fist_l, right_art=fist_r,
                           spread=0, lift=lift,
                           **{**blank, "caption": _line(count, "bold yellow")})
                time.sleep(0.22 if art_on else 0.4)
        self._draw(left_art=fist_l, right_art=fist_r, spread=0, lift=0,
                   **{**blank, "caption": _line("SHOOT!", "bold yellow")})
        time.sleep(0.35)

    def _show_round_plain(self, rnd: Round, match: Match, session: Score) -> None:
        self._say(f"You played {rnd.player}. {self.opponent.name} played {rnd.opponent}.")
        result = OUTCOME_TEXT[rnd.outcome]
        if rnd.outcome is Outcome.WIN and session.streak >= 2:
            result += f" ({session.streak} wins in a row)"
        self._say(result)
        if match.wins_needed is not None:
            self._say(
                f"Match: You {match.score.wins} - {match.score.losses} {self.opponent.name} "
                f"(first to {match.wins_needed})"
            )
        if match.max_rounds:
            self._say(f"Round {len(match.rounds)} of {match.max_rounds} played.")
        if match.is_over:
            self._say(_match_summary(match, self.opponent.name)[0])
        self._say(
            f"Score: {session.wins} wins, {session.losses} losses, {session.draws} draws"
        )

    # -- statistics and results -------------------------------------------

    def _stats_table(self, rows: Sequence[tuple[str, Score | Stats]]) -> Table:
        table = Table(box=self._box(), header_style="bold", expand=False)
        table.add_column("")
        table.add_column("Wins", style="green", justify="right")
        table.add_column("Losses", style="red", justify="right")
        table.add_column("Draws", style="yellow", justify="right")
        table.add_column("Rounds", justify="right")
        table.add_column("Win rate", justify="right")
        table.add_column("Best streak", justify="right")
        for label, s in rows:
            table.add_row(label, str(s.wins), str(s.losses), str(s.draws),
                          str(s.rounds), f"{s.win_rate:.0%}", str(s.best_streak))
        return table

    @staticmethod
    def _stats_line(label: str, s: Score | Stats) -> str:
        return (f"{label}: Wins {s.wins}, Losses {s.losses}, Draws {s.draws}, "
                f"Rounds {s.rounds}, Win rate {s.win_rate:.0%}, Best streak {s.best_streak}")

    def _results_header(self, session, matches, lifetime, finished,
                        insight: Sequence[str] = ()):
        """(rich parts, plain lines) describing a finished game; no title."""
        match_line = None
        if matches is not None and matches.rounds:
            match_line = f"Matches won: {matches.wins}   Matches lost: {matches.losses}"
        summary = (_match_summary(finished, self.opponent.name)
                   if finished is not None and finished.is_over else None)
        rich: list[RenderableType] = []
        plain: list[str] = []
        if summary:
            rich += [_line(summary[0], summary[1]), _line()]
            plain.append(summary[0])
        if session.rounds:
            rows: list[tuple[str, Score | Stats]] = [("This session", session)]
            plain.append(self._stats_line("This session", session))
            if lifetime is not None and lifetime.rounds:
                rows.append(("All time", lifetime))
            rich += self._scoreboard_heading(22)
            rich.append(Align.center(self._stats_table(rows)))
            if match_line:
                rich += [_line(), _line(match_line)]
                plain.append(match_line)
            if lifetime is not None and lifetime.rounds:
                plain.append(self._stats_line("All time", lifetime))
        else:
            rich.append(_line("No rounds played this time.", "dim"))
        if insight:
            rich.append(_line())
            rich.extend(_line(line, "dim") for line in insight)
            plain.append("")
            plain.extend(insight)
        return rich, plain

    def results_menu(self, title: str, session: Score, finished: Optional[Match],
                     options: Sequence[Option], *, idle: Optional[Callable[[], str]] = None,
                     back_label: str = "leave") -> Optional[str]:
        """Game over: the result and scoreboard with a menu underneath."""
        self.end_round()
        rich, plain = self._results_header(session, None, None, finished)
        if self._chat_active():
            base = idle

            def idle() -> str:                       # noqa: F811 - wraps the caller's status
                status = base() if base is not None else ""
                chat = self._chat_text(menu=True, used=len(status)).plain
                return "   ".join(part for part in (status, chat) if part)
        return self.choose(title, options, back_label=back_label, header=rich,
                           plain_header=plain, idle=idle)

    def goodbye(
        self,
        session: Score,
        matches: Optional[Score] = None,
        lifetime: Optional[Stats] = None,
        *,
        title: str = "Thanks for playing!",
        finished: Optional[Match] = None,
        pause: bool = False,
        rounds: Sequence[Round] = (),
    ) -> None:
        """Results screen: a centred scoreboard. With ``pause`` it waits for a
        key (used when returning to the menu); otherwise it stays on screen."""
        self.end_round()
        report = insight.analyze(rounds) if rounds else None
        rich, plain = self._results_header(
            session, matches, lifetime, finished,
            insight=report.lines() if report else (),
        )
        if self.plain:
            self._say()
            self._say(title, "bold")
            for line in plain:
                self._say(line)
            return
        parts: list[RenderableType] = [_line(title, "bold"), _line(), *rich, _line()]
        if pause:
            parts.append(_line("Press any key to return to the menu", "bold"))
        self._clear()
        self.console.print(self._vcenter(parts))
        if pause and terminal.is_interactive():
            terminal.flush_input()
            terminal.read_key()

    def show_stats(self, stats: Stats, *, wait: bool = False) -> None:
        """Lifetime numbers. Inline for `rps --stats`; with ``wait`` a centred
        full screen that stays until a key is pressed (used from the Stats menu)."""
        screen = wait and self._interactive()
        if stats.rounds == 0:
            if screen:
                self._stats_screen([_line("No games recorded yet. Play a few rounds first!", "dim")])
            else:
                self._say("No games recorded yet. Play a few rounds first!")
            return
        fav = stats.favourite_move
        extras = [f"Sessions: {stats.sessions}",
                  f"Matches won: {stats.matches_won}   lost: {stats.matches_lost}"]
        if fav:
            extras.append(f"Favourite move: {fav[0]} ({fav[1]:.0%} of your throws)")
        if self.plain:
            self._say("Lifetime statistics", "bold")
            self._say(self._stats_line("All time", stats))
            for extra in extras:
                self._say(extra)
            return
        parts: list[RenderableType] = [
            _line("LIFETIME STATISTICS", "bold"),
            Align.center(self._stats_table([("All time", stats)])),
            *[_line(extra) for extra in extras],
        ]
        if screen:
            self._stats_screen(parts)
            return
        self._say()
        for part in parts:
            self.console.print(part)
        self._say()

    def show_head_to_head(self, stats: Stats) -> None:
        """Show online rivals sorted by recency, with a drill-down detail screen."""
        if not stats.rivals:
            if self._interactive():
                self._stats_screen([
                    _line("HEAD-TO-HEAD", "bold"),
                    _line(),
                    _line("No online games recorded yet.", "dim"),
                    _line("Play a Dual Player match to start tracking rivals!", "dim"),
                ])
            else:
                self._say("Head-to-head", "bold")
                self._say("No online games recorded yet.")
            return
        options: list[Option] = []
        for opp_id, rival in stats.sorted_rivals():
            padded = set_cell_size(self._ellipsize(rival.name, MAX_NAME_CELLS), MAX_NAME_CELLS)
            record = f"{rival.games_won}W-{rival.games_lost}L"
            if rival.games_drawn:
                record += f"-{rival.games_drawn}D"
            played = rival.last_played[:10] if rival.last_played else "-"
            label = f"{padded}  {record}  {played}"
            desc = f"Games: {rival.games_played} ({record})   Rounds: {rival.rounds}"
            options.append(Option(label, opp_id, desc))
        index = 0
        while True:
            picked = self.choose(
                "Head-to-head",
                options,
                crumbs="Main menu > Stats & settings",
                start=index,
            )
            if picked is None:
                return
            index = next(i for i, o in enumerate(options) if o.value == picked)
            self._show_rival_detail(stats.rivals[picked])

    def _show_rival_detail(self, rival: RivalRecord) -> None:
        games_total = rival.games_played
        rounds_total = rival.rounds
        game_rate = rival.win_rate
        round_rate = rival.rounds_won / rounds_total if rounds_total else 0.0
        played = rival.last_played[:10] if rival.last_played else "unknown"
        if not self._interactive():
            self._say()
            self._say(f"Head-to-head: {rival.name}", "bold")
            self._say(
                f"Games: Won {rival.games_won}, Lost {rival.games_lost}, "
                f"Drawn {rival.games_drawn}, Total {games_total}, Win rate {game_rate:.0%}"
            )
            self._say(
                f"Rounds: Won {rival.rounds_won}, Lost {rival.rounds_lost}, "
                f"Drawn {rival.rounds_drawn}, Total {rounds_total}, Win rate {round_rate:.0%}"
            )
            self._say(f"Current streak: {rival.streak}   Best streak: {rival.best_streak}")
            self._say(f"Forfeits - they left: {rival.left_on_me}   you left: {rival.i_left}")
            self._say(f"Last played: {played}")
            return
        table = Table(box=self._box(), header_style="bold", expand=False)
        table.add_column("")
        table.add_column("Won", style="green", justify="right")
        table.add_column("Lost", style="red", justify="right")
        table.add_column("Drawn", style="yellow", justify="right")
        table.add_column("Total", justify="right")
        table.add_column("Win rate", justify="right")
        table.add_row(
            "Games", str(rival.games_won), str(rival.games_lost),
            str(rival.games_drawn), str(games_total), f"{game_rate:.0%}",
        )
        table.add_row(
            "Rounds", str(rival.rounds_won), str(rival.rounds_lost),
            str(rival.rounds_drawn), str(rounds_total), f"{round_rate:.0%}",
        )
        sep = "-" if self.ascii_only else "\u2014"
        parts: list[RenderableType] = [
            _line(f"HEAD-TO-HEAD: {rival.name}", "bold"),
            _line(),
            Align.center(table),
            _line(),
            _line(f"Current streak: {rival.streak}   Best streak: {rival.best_streak}"),
            _line(f"Forfeits {sep} they left: {rival.left_on_me}   you left: {rival.i_left}"),
            _line(f"Last played: {played}", "dim"),
        ]
        self._stats_screen(parts)

    def show_profile(self, stats: Stats) -> None:
        """Display win-derived rank and achievements."""
        rank = stats.rank
        nxt = next_rank(stats.wins)
        statuses = achievement_statuses(stats)
        unlocked_count = sum(1 for a in statuses if a.unlocked)
        if not self._interactive():
            self._say()
            self._say("Profile", "bold")
            self._say(f"Rank: {rank} (Wins: {stats.wins})")
            if nxt is not None:
                self._say(f"Next rank: {nxt[0]} ({_plural(nxt[1], 'more win')})")
            self._say(
                f"Matches won: {stats.matches_won}   lost: {stats.matches_lost}   "
                f"Best streak: {stats.best_streak}   Rivals: {len(stats.rivals)}"
            )
            self._say(f"Achievements: {unlocked_count}/{len(statuses)}")
            for a in statuses:
                mark = "[x]" if a.unlocked else "[ ]"
                self._say(f"  {mark} {a.title} - {a.description}")
            return
        next_txt = f"   Next: {nxt[0]} ({_plural(nxt[1], 'win')})" if nxt is not None else ""
        rank_line = f"Rank: {rank} ({_plural(stats.wins, 'win')}){next_txt}"
        summary_line = (
            f"Achievements: {unlocked_count}/{len(statuses)}   "
            f"Best streak: {stats.best_streak}   Rivals: {len(stats.rivals)}"
        )
        table = Table(box=self._box(), header_style="bold", expand=False)
        table.add_column("", justify="center")
        table.add_column("Achievement")
        table.add_column("Condition")
        for a in statuses:
            if self.ascii_only:
                mark = "[x]" if a.unlocked else "[ ]"
            else:
                mark = "\u2713" if a.unlocked else "-"
            row_style = "green" if a.unlocked else "dim"
            table.add_row(Text(mark), Text(a.title), Text(a.description), style=row_style)
        parts: list[RenderableType] = [
            _line("PROFILE", "bold"),
            _line(rank_line, "bold cyan"),
            _line(summary_line, "dim"),
            _line(),
            Align.center(table),
        ]
        self._stats_screen(parts)

    def _stats_screen(self, parts: list[RenderableType]) -> None:
        self._clear()
        self.console.print(self._vcenter([*parts, _line(),
                                          _line("Press any key to go back", "dim")]))
        terminal.flush_input()
        terminal.read_key()
