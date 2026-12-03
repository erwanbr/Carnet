# searchfield.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A search field showing each finished search term as a removable chip."""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import Gdk, GLib, GObject, Gtk

from .search import describe_term, parse_query, split_terms


class SearchField(Gtk.Box):
    """Search entry whose terms become chips: hover one, click to remove.

    A term becomes a chip once followed by a space or on Enter; the text
    still being typed is searched too. Backspace in an empty field removes
    the last chip, Escape clears everything. `changed` is emitted whenever
    the query changes.
    """

    __gtype_name__ = 'CarnetSearchField'
    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, placeholder_text: str = '', **kwargs) -> None:
        super().__init__(spacing=6, css_classes=['search-field'],
                         cursor=Gdk.Cursor.new_from_name('text'), **kwargs)
        self._terms: list[str] = []
        self._placeholder = placeholder_text

        self.append(Gtk.Image(icon_name='system-search-symbolic'))

        self._chips = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
        self._chips_scroller = Gtk.ScrolledWindow(
            child=self._chips, propagate_natural_width=True,
            hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
            vscrollbar_policy=Gtk.PolicyType.NEVER, visible=False)
        self.append(self._chips_scroller)

        self.text = Gtk.Text(hexpand=True, width_chars=12,
                             placeholder_text=placeholder_text)
        self.text.connect('changed', self._on_text_changed)
        self.text.connect('activate', lambda _text: self._finish_terms(True))
        keys = Gtk.EventControllerKey()
        keys.connect('key-pressed', self._on_key_pressed)
        self.text.add_controller(keys)
        self.append(self.text)

        self._clear_button = Gtk.Button(
            icon_name='edit-clear-symbolic', visible=False,
            css_classes=['flat', 'circular', 'search-clear'],
            tooltip_text=_('Clear the search'), focus_on_click=False)
        self._clear_button.connect('clicked', lambda _btn: self.clear())
        self.append(self._clear_button)

        click = Gtk.GestureClick()
        click.connect('released', lambda *args: self.text.grab_focus())
        self.add_controller(click)

    # -- public API -------------------------------------------------------

    @property
    def query(self) -> str:
        """Every term, finished or still being typed, as one search."""
        return ' '.join([*self._terms, self.text.get_text()])

    def add_term(self, term: str) -> None:
        """Add a search term as a chip, unless an equal one is there."""
        tokens = parse_query(term)
        if not tokens or any(parse_query(t) == tokens for t in self._terms):
            return
        self._terms.append(term)
        self._chips.append(self._make_chip(term))
        self._update()

    def clear(self) -> None:
        """Remove every chip and the typed text."""
        self._terms.clear()
        while (child := self._chips.get_first_child()) is not None:
            self._chips.remove(child)
        self.text.set_text('')   # emits `changed` through the text
        self._update()

    def focus_text(self) -> None:
        self.text.grab_focus()

    # -- chips ------------------------------------------------------------

    def _make_chip(self, term: str) -> Gtk.Button:
        family, label = describe_term(term)
        content = Gtk.Box(spacing=4)
        if family == 'place':
            content.append(Gtk.Image(icon_name='mark-location-symbolic',
                                     pixel_size=12))
        content.append(Gtk.Label(label=label))
        content.append(Gtk.Image(icon_name='window-close-symbolic',
                                 pixel_size=10, css_classes=['chip-close']))
        chip = Gtk.Button(child=content, focus_on_click=False,
                          css_classes=['search-chip', family],
                          cursor=Gdk.Cursor.new_from_name('pointer'),
                          tooltip_text=_('Remove from the search'))
        chip.connect('clicked', self._on_chip_clicked, term)
        return chip

    def _on_chip_clicked(self, chip: Gtk.Button, term: str) -> None:
        if term in self._terms:
            self._terms.remove(term)
        self._chips.remove(chip)
        self._update()
        self.text.grab_focus()

    def _remove_last_chip(self) -> None:
        last = self._chips.get_last_child()
        if last is not None:
            self._terms.pop()
            self._chips.remove(last)
            self._update()

    # -- typing -----------------------------------------------------------

    def _finish_terms(self, final: bool) -> None:
        terms, rest = split_terms(self.text.get_text(), final)
        if not terms and rest == self.text.get_text():
            return
        for term in terms:
            if parse_query(term) not in map(parse_query, self._terms):
                self._terms.append(term)
                self._chips.append(self._make_chip(term))
        self.text.set_text(rest)   # emits `changed` through the text

    def _on_text_changed(self, _text: Gtk.Text) -> None:
        if self.text.get_text()[-1:].isspace():
            # Not from inside the text's own change notification.
            GLib.idle_add(self._finish_terms_idle)
        self._update()

    def _finish_terms_idle(self) -> bool:
        self._finish_terms(False)
        return GLib.SOURCE_REMOVE

    def _on_key_pressed(self, _controller, keyval: int, _keycode: int,
                        _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape and self.query.strip():
            self.clear()
            return True
        if (keyval == Gdk.KEY_BackSpace and not self.text.get_text()
                and self._terms):
            self._remove_last_chip()
            return True
        return False

    def _update(self) -> None:
        self._chips_scroller.set_visible(bool(self._terms))
        self.text.set_placeholder_text(
            '' if self._terms else self._placeholder)
        self._clear_button.set_visible(bool(self.query.strip()))
        self.emit('changed')
