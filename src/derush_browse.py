# derush_browse.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Which shots are sorted in Derush: the row of them all under the
picture, and the list of what can be sorted at once (the reportage, a
day, a place, a person)."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GObject, Gtk

from .db import VIDEO
from .derush_widgets import with_key
from .media import duration_text
from .textutils import fold
from .widgets import clear_box, heading, plain_row, veil

HEIGHT = 70                 # of a picture of the row
APART = 10                  # between two of them
SLIDE = 200                 # ms
NOTCH = 90                  # pixels for one step of a mouse wheel


class Reel(Gtk.Box):
    """The shots by time, whole, the one seen in the middle. What was kept
    has a green line under it, what was rejected is grey. A click opens
    one; on both ends, the one before and the one after."""

    __gtype_name__ = 'CarnetDerushReel'

    def __init__(self, window):
        super().__init__(spacing=14, margin_start=24, margin_end=24,
                         margin_bottom=16, css_classes=['derush-reel'])
        self._window = window
        self._order: list[tuple] = []
        self._cells: dict[str, Gtk.Button] = {}
        self._middles: dict[str, float] = {}    # of each, in the row
        self._now = ''
        self.previous = self._turn('go-previous-symbolic', '↑', -1,
                                   _('Previous, nothing decided (↑)'))
        self.following = self._turn('go-next-symbolic', '↓', 1,
                                    _('Next, nothing decided (↓)'))
        self._line = Gtk.Box(spacing=APART)
        self._scrolled = Gtk.ScrolledWindow(
            child=self._line, hexpand=True,
            hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
            vscrollbar_policy=Gtk.PolicyType.NEVER)
        self._at = self._scrolled.get_hadjustment()
        self._at.connect('changed', lambda _a: self._centre(False))
        self._at.connect('value-changed', lambda _a: self._ask())
        self._slide = Adw.TimedAnimation.new(
            self, 0, 0, SLIDE,
            Adw.PropertyAnimationTarget.new(self._at, 'value'))
        wheel = Gtk.EventControllerScroll(
            flags=Gtk.EventControllerScrollFlags.VERTICAL,
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        wheel.connect('scroll', self._on_wheel)
        self._scrolled.add_controller(wheel)
        for widget in (self.previous, self._scrolled, self.following):
            self.append(widget)

    def _turn(self, icon: str, key: str, by: int, tip: str) -> Gtk.Button:
        face = with_key('', key)
        face.prepend(Gtk.Image(icon_name=icon))
        button = Gtk.Button(child=face, tooltip_text=tip,
                            height_request=HEIGHT, focus_on_click=False,
                            valign=Gtk.Align.START,
                            css_classes=['derush-turn'])
        button.connect('clicked', lambda _b: self._window.turn(by))
        return button

    def refresh(self, order: list[str], now: str) -> None:
        """Those of the scope, what was chosen of each, the one seen."""
        window = self._window
        shown = [(u, window.items[u], self._width(u)) for u in order]
        if shown != self._order:
            self._order = shown
            self._fill()
        for uuid, cell in self._cells.items():
            state = window.state(uuid)
            cell.set_css_classes(['flat', 'derush-cell', *filter(None, (
                state, 'now' if uuid == now else ''))])
        self.previous.set_sensitive(bool(window.beside(-1)))
        self.following.set_sensitive(bool(window.beside(1)))
        if now != self._now:
            self._now = now
            self._centre(self.get_mapped())
        self._ask()

    def _width(self, uuid: str) -> int:
        kind = self._window.items[uuid].media.kind
        return round(HEIGHT * (self._window.shape(uuid)
                               if kind == VIDEO else 16 / 9))

    def _fill(self) -> None:
        clear_box(self._line)
        self._cells, self._middles, at = {}, {}, 0.0
        for uuid, _item, width in self._order:
            self._cells[uuid] = cell = self._cell(uuid, width)
            self._middles[uuid] = at + width / 2
            at += width + APART
            self._line.append(cell)

    def _cell(self, uuid: str, width: int) -> Gtk.Button:
        item = self._window.items[uuid]
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER)
        item.bind_property('texture', picture, 'paintable',
                           GObject.BindingFlags.SYNC_CREATE)
        veil(picture, item.media.veiled and
             uuid not in self._window.unveiled)
        # Of its own shape, whatever the size of the picture.
        frame = Gtk.Overlay(child=Gtk.Box(
            width_request=width, height_request=HEIGHT),
            overflow=Gtk.Overflow.HIDDEN, css_classes=['derush-frame'])
        frame.add_overlay(picture)
        frame.add_overlay(Gtk.Label(
            label=duration_text(item.media.duration or 0),
            halign=Gtk.Align.END, valign=Gtk.Align.END, margin_end=4,
            margin_bottom=4, css_classes=['derush-time', 'numeric']))
        cell = Gtk.Button(
            child=frame, focus_on_click=False, valign=Gtk.Align.START,
            tooltip_text=' · '.join(filter(None, (
                item.media.original_name, item.media.captured_at[11:16],
                item.media.place))))
        cell.connect('clicked', lambda _b: self._window.open(uuid))
        return cell

    def _centre(self, slowly: bool) -> None:
        middle, page = self._middles.get(self._now), self._at.get_page_size()
        if middle is None or page <= 0:
            return
        value = max(0.0, min(middle - page / 2,
                             self._at.get_upper() - page))
        self._slide.pause()
        if slowly:
            self._slide.set_value_from(self._at.get_value())
            self._slide.set_value_to(value)
            self._slide.play()
        else:
            self._at.set_value(value)

    def _ask(self) -> None:
        """The pictures of those seen, and a little further."""
        first, page = self._at.get_value(), self._at.get_page_size()
        for uuid, middle in self._middles.items():
            if first - page / 2 < middle < first + 1.5 * page:
                self._window.page.loader.request(self._window.items[uuid])

    def _on_wheel(self, controller, _dx: float, dy: float) -> bool:
        self._slide.pause()
        self._at.set_value(self._at.get_value() + dy * (
            NOTCH if controller.get_unit() == Gdk.ScrollUnit.WHEEL else 1))
        return Gdk.EVENT_STOP


class ScopePopover(Gtk.Popover):
    """What can be sorted at once. `whole`: (scope, name, shots, left) of
    the reportage; `kinds`: [(title, the same of each)]. Written, a name
    is looked for among them all; Enter takes the first."""

    __gtype_name__ = 'CarnetDerushScopes'

    def __init__(self, whole: tuple, kinds: list[tuple[str, list[tuple]]],
                 now: tuple, chosen: Callable[[tuple], None]):
        super().__init__(css_classes=['derush-scopes'])
        self._kinds, self._now, self._chosen = dict(kinds), now, chosen
        self._titles: dict[Gtk.ListBoxRow, str] = {}
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      width_request=340, margin_top=4, margin_bottom=4,
                      margin_start=4, margin_end=4)
        self.entry = Gtk.SearchEntry(
            placeholder_text=_('A day, a place, a person'))
        self.entry.connect('search-changed', lambda _e: self._fill())
        self.entry.connect('activate', lambda _e: self._take_first())
        self.entry.connect('stop-search', lambda _e: self.popdown())
        self._whole = self._listed()
        self._whole.append(self._row(whole))
        self.kinds = Adw.ToggleGroup(homogeneous=True)
        for title in self._kinds:
            self.kinds.add(Adw.Toggle(name=title, label=title))
        self.kinds.set_active_name(next(
            (title for title, rows in kinds
             if any(scope == now for scope, *_rest in rows)),
            next(iter(self._kinds), None)))
        self.kinds.connect('notify::active', lambda *_a: self._fill())
        self.rows = self._listed()
        self.rows.set_header_func(self._head)
        self.nothing = Gtk.Label(label=_('Nothing by this name'),
                                 margin_top=18, margin_bottom=18,
                                 css_classes=['dim-label'])
        self.scrolled = Gtk.ScrolledWindow(
            child=self.rows, hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True, max_content_height=420)
        for widget in (self.entry, self._whole, self.kinds, self.scrolled,
                       self.nothing):
            box.append(widget)
        self.set_child(box)
        self._fill()
        self.connect('map', lambda _p: self.entry.grab_focus())

    def _listed(self) -> Gtk.ListBox:
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.connect('row-activated', lambda _l, row: self._take(row))
        return rows

    def _row(self, one: tuple) -> Adw.ActionRow:
        scope, name, shots, left = one
        row = plain_row(name, ngettext('%d shot', '%d shots', shots) % shots
                        + ' · ' + (_('%d left') % left if left
                                   else _('all seen')))
        row.set_activatable(True)
        row.scope = scope
        if scope == self._now:
            row.add_css_class('now')
            row.add_suffix(Gtk.Image(icon_name='object-select-symbolic'))
        return row

    def _fill(self) -> None:
        asked = fold(self.entry.get_text().strip())
        self._whole.set_visible(not asked)
        self.kinds.set_visible(not asked and len(self._kinds) > 1)
        self.rows.remove_all()
        self._titles = {}
        for title, rows in self._kinds.items():
            found = [one for one in rows if asked in fold(one[1])] if asked \
                else rows if title == self.kinds.get_active_name() else []
            for index, one in enumerate(found):
                row = self._row(one)
                if asked and not index:
                    self._titles[row] = title
                self.rows.append(row)
        self.rows.invalidate_headers()
        self.scrolled.set_visible(self.rows.get_row_at_index(0) is not None)
        self.nothing.set_visible(bool(asked)
                                 and not self.scrolled.get_visible())

    def _head(self, row, _before) -> None:
        row.set_header(heading(
            self._titles[row], margin_top=8, margin_bottom=4,
            margin_start=12) if row in self._titles else None)

    def _take_first(self) -> None:
        self._fill()        # typed fast: not looked for yet
        row = self.rows.get_row_at_index(0)
        if self.entry.get_text().strip() and row is not None:
            self._take(row)

    def _take(self, row) -> None:
        self.popdown()
        self._chosen(row.scope)
