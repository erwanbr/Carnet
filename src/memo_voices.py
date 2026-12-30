# memo_voices.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Who speaks in a voice memo of several people, in its note (see
`voice_memo.conversation`): a colour per voice, and a click on its name
gives it another, everywhere in that memo.

The names are plain bold text at the start of the lines: the note keeps
nothing else, and can be written over like any other."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Gdk, GLib, Gtk

from . import roles, voice_memo
from .db import Note
from .richtext import BOLD

COLOURS = ('#3584e4', '#e66100', '#26a269', '#9141ac', '#c01c28', '#986a44')


class MemoVoices:
    """The names of who speaks, over a `RichTextView`."""

    def __init__(self, view, people: Callable[[], list[str]]):
        self.view = view
        self.people = people
        self.names: dict[int, str] = {}     # line -> who speaks
        self._heads: list[int] = []         # where the memos start
        self._shown = False
        self._alone = False     # one memo, its first line not shown
        self._source = 0
        self.popover: Gtk.Popover | None = None
        for index, colour in enumerate(COLOURS):
            view.buffer.create_tag(f'voice-{index}', foreground=colour)
        view.buffer.connect('changed', lambda _b: self._later())
        click = Gtk.GestureClick(
            button=Gdk.BUTTON_PRIMARY,
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        click.connect('pressed', self._on_pressed)
        view.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect('motion', self._on_motion)
        view.add_controller(motion)

    def show(self, note: Note | None, alone: bool = False) -> None:
        """The note now in the view; `alone`: a memo or a conversation
        without its first line (see `notes_page`)."""
        self._shown = note is not None and (
            alone or roles.is_of(note, roles.VOICE))
        self._alone = alone
        self._later()

    def _later(self) -> None:
        if not self._source:
            self._source = GLib.idle_add(self._sync)

    def _sync(self) -> bool:
        self._source = 0
        self.names, self._heads = {}, [0] if self._alone else []
        buffer = self.view.buffer
        for index in range(len(COLOURS)):
            buffer.remove_tag_by_name(f'voice-{index}', *buffer.get_bounds())
        if not self._shown:
            return GLib.SOURCE_REMOVE
        order: dict[str, int] = {}
        for line, block in enumerate(self.view.get_blocks()):
            if voice_memo.is_head(block.text):
                self._heads.append(line)
                order = {}
                continue
            name = voice_memo.speaker(block) if self._heads else ''
            if name:
                self.names[line] = name
                index = order.setdefault(name, len(order)) % len(COLOURS)
                buffer.apply_tag_by_name(f'voice-{index}',
                                         *self._bounds(line))
        return GLib.SOURCE_REMOVE

    def _bounds(self, line: int) -> tuple[Gtk.TextIter, Gtk.TextIter]:
        """The name at the start of a line."""
        start = self.view.buffer.get_iter_at_line(line)[1]
        end = start.copy()
        end.forward_chars(len(self.names[line]))
        return start, end

    def memo_lines(self, line: int) -> list[int]:
        """The lines with a name in the same memo."""
        first = max((h for h in self._heads if h <= line), default=0)
        after = min((h for h in self._heads if h > line),
                    default=self.view.buffer.get_line_count())
        return [n for n in self.names if first <= n < after]

    # -- changing a name --------------------------------------------------

    def rename(self, line: int, name: str, everywhere: bool = True) -> None:
        """Another name for who speaks on this line, in the whole memo
        or there only."""
        name = ' '.join(name.split()).strip(' :')
        old = self.names.get(line)
        if not name or old is None or name == old:
            return
        lines = [n for n in self.memo_lines(line) if self.names[n] == old] \
            if everywhere else [line]
        self.view.replace_starts({n: len(old) for n in lines}, name, BOLD)

    def _at(self, x: float, y: float) -> int | None:
        """The line whose name is under the pointer."""
        bx, by = self.view.window_to_buffer_coords(
            Gtk.TextWindowType.WIDGET, int(x), int(y))
        found, where = self.view.get_iter_at_location(bx, by)
        if not found or where.get_line() not in self.names:
            return None
        line = where.get_line()
        return line if where.compare(self._bounds(line)[1]) < 0 else None

    def _on_motion(self, _controller, x: float, y: float) -> None:
        self.view.set_cursor_from_name(
            'pointer' if self._at(x, y) is not None else 'text')

    def _on_pressed(self, gesture: Gtk.GestureClick, _n: int, x: float,
                    y: float) -> None:
        line = self._at(x, y)
        if line is not None:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.ask(line)

    def ask(self, line: int) -> None:
        """Who is this? Shown under the name."""
        name = self.names[line]
        others = list(dict.fromkeys(
            self.names[n] for n in self.memo_lines(line)
            if self.names[n] != name))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=6, margin_bottom=6, margin_start=6,
                      margin_end=6)
        popover = self.popover = Gtk.Popover(
            child=box, position=Gtk.PositionType.BOTTOM)

        def title(text: str) -> None:
            box.append(Gtk.Label(label=text, xalign=0, margin_start=6,
                                 margin_top=4,
                                 css_classes=['dim-label', 'caption']))

        def choice(text: str, everywhere: bool) -> None:
            button = Gtk.Button(child=Gtk.Label(label=text, xalign=0),
                                css_classes=['flat'])
            button.connect('clicked', lambda _b: (
                popover.popdown(), self.rename(line, text, everywhere)))
            box.append(button)

        title(_('Who is %s? In the whole memo') % name)
        people = [p for p in self.people() if p != name and p not in others]
        for person in people:
            choice(person, True)
        entry = Gtk.Entry(placeholder_text=_('Another name'))
        entry.connect('activate', lambda e: (
            popover.popdown(), self.rename(line, e.get_text())))
        box.append(entry)
        if others:
            title(_('Only this line was said by'))
            for other in others:
                choice(other, False)
        where = self.view.get_iter_location(self._bounds(line)[0])
        end = self.view.get_iter_location(self._bounds(line)[1])
        x, y = self.view.buffer_to_window_coords(
            Gtk.TextWindowType.WIDGET, where.x, where.y)
        spot = Gdk.Rectangle()
        spot.x, spot.y = x, y
        spot.width, spot.height = max(1, end.x - where.x), where.height
        popover.set_parent(self.view)
        popover.set_pointing_to(spot)
        popover.connect('closed', lambda p: GLib.idle_add(
            lambda: (p.unparent(), False)[1]))
        popover.popup()
