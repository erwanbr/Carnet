# tokenentry.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""An entry row with autocompletion, for comma separated lists or one value.
"""

from __future__ import annotations

from collections.abc import Iterable

from gi.repository import Adw, Gdk, Gtk, Pango

from .textutils import fold

MAX_SUGGESTIONS = 6


class TokenEntryRow(Adw.EntryRow):
    """Suggests names for the item being typed after the last comma.

    Down/Up pick a suggestion, Tab or Enter accepts it, Escape closes the
    list. Names already present in the entry are not suggested again.

    With `multiple=False` the whole text is one value. Suggestions may be
    (value, label) pairs: the label is shown and searched, the value is
    what goes in the entry (a currency code and its name, say).
    """

    __gtype_name__ = 'CarnetTokenEntryRow'

    def __init__(self, title: str, suggestions: Iterable = (),
                 multiple: bool = True, **kwargs):
        super().__init__(title=title, **kwargs)
        self._multiple = multiple
        self._index: list[tuple[str, str, str]] = []
        self._updating = False
        self.set_suggestions(suggestions)

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE,
                                 focusable=False,
                                 css_classes=['navigation-sidebar'])
        self._list.connect('row-activated', self._on_row_activated)
        self._popover = Gtk.Popover(child=self._list, has_arrow=False,
                                    autohide=False, focusable=False,
                                    position=Gtk.PositionType.BOTTOM)
        self._popover.set_parent(self)

        self.connect('changed', self._on_changed)
        keys = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._on_key_pressed)
        self.add_controller(keys)
        self._focus = Gtk.EventControllerFocus()
        self._focus.connect('leave', self._on_focus_leave)
        self.add_controller(self._focus)

    def do_dispose(self):
        """Detach the popover, which has this row as its parent."""
        popover = getattr(self, '_popover', None)
        if popover is not None and popover.get_parent() is not None:
            popover.unparent()
        super().do_dispose()

    def set_suggestions(self, suggestions: Iterable) -> None:
        self._index = []
        for item in suggestions:
            value, label = item if isinstance(item, tuple) else (item, item)
            self._index.append((fold(label), value, label))

    # -- matching ---------------------------------------------------------

    def _current_token(self) -> str:
        if not self._multiple:
            return self.get_text().strip()
        return self.get_text().rpartition(',')[2].strip()

    def _matches(self, token: str) -> list[tuple[str, str]]:
        """(value, label) of the suggestions for `token`."""
        used = set()
        if self._multiple:
            used = {fold(part) for part in self.get_text().split(',')[:-1]}
        needle = fold(token)
        prefix, inside = [], []
        for folded, value, label in self._index:
            if fold(value) in used:
                continue
            if not self._multiple and fold(value) == needle:
                return []           # already a whole value
            if folded.startswith(needle):
                prefix.append((value, label))
            elif needle in folded:
                inside.append((value, label))
        return (prefix + inside)[:MAX_SUGGESTIONS]

    # -- popover ----------------------------------------------------------

    def _on_changed(self, _row) -> None:
        if self._updating:
            return
        # Only suggest while the user types: text set by the program (as
        # when a dialog is filled before it is shown) must not pop up a
        # list, which cannot even be shown outside a window.
        if not self._focus.props.contains_focus or self.get_root() is None:
            self._popover.popdown()
            return
        token = self._current_token()
        matches = self._matches(token) if token else []
        if not matches:
            self._popover.popdown()
            return
        self._list.remove_all()
        for value, label in matches:
            row = Gtk.ListBoxRow(focusable=False)
            row.set_child(Gtk.Label(label=label, xalign=0, margin_top=6,
                                    margin_bottom=6, margin_start=8,
                                    margin_end=8, max_width_chars=40,
                                    ellipsize=Pango.EllipsizeMode.END))
            row.value = value
            self._list.append(row)
        self._list.select_row(self._list.get_row_at_index(0))
        self._popover.set_size_request(self.get_width(), -1)
        self._popover.popup()

    def _on_focus_leave(self, _controller) -> None:
        self._popover.popdown()

    def _on_row_activated(self, _list, row) -> None:
        self._accept(row.value)

    def _accept(self, name: str) -> None:
        self._updating = True
        if not self._multiple:
            self.set_text(name)
            self.set_position(-1)
            self._updating = False
            self._popover.popdown()
            return
        text = self.get_text()
        head = text.rpartition(',')[0]
        prefix = f'{head.rstrip()}, ' if head else ''
        self.set_text(f'{prefix}{name}, ')
        self.set_position(-1)
        self._updating = False
        self._popover.popdown()

    def _move_selection(self, step: int) -> None:
        row = self._list.get_selected_row()
        index = (row.get_index() if row else -1) + step
        target = self._list.get_row_at_index(index)
        if target is not None:
            self._list.select_row(target)

    def _on_key_pressed(self, _controller, keyval, _keycode, _state):
        if not self._popover.is_visible():
            return False
        if keyval == Gdk.KEY_Down:
            self._move_selection(1)
            return True
        if keyval == Gdk.KEY_Up:
            self._move_selection(-1)
            return True
        if keyval == Gdk.KEY_Escape:
            self._popover.popdown()
            return True
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            row = self._list.get_selected_row()
            if row is not None:
                self._accept(row.value)
                return True
        return False
