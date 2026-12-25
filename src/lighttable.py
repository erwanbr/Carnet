# lighttable.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The light table: editing the day's RAW photos like prints on a table.

Prints lie on a warm light table; the selection is circled in red grease
pencil, colour labels are the stickers of slides, rejects are crossed
out. Everything is done with the keyboard, on every selected print:

    1 to 5   stars           0   no star         X   reject (again: undo)
    R Y G B P   red, yellow, green, blue, purple labels
    Space    loupe (Left, Right: previous, next)         F   full screen
    S        open or close a burst (see `culling`)
    H        veil a hard photo: blurred on the screen (again: undo)
    + and -  bigger, smaller prints                      Esc leave

Ratings and labels are written at once into the files (XMP, see `xmp`),
where Lightroom, darktable and the other developers find them.
"""

from __future__ import annotations

import json
import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from . import culling
from .db import LABELS, PHOTO, REJECTED
from .dates import day_label
from .media import is_raw
from .pictures import Pictures
from .widgets import anonymity_mark, veil, veil_mark

LOUPE_SIDE = 2560
LOUPE_KEEP = 8          # about 13 MB each
LOUPE_AHEAD = (0, 1, -1, 2)     # the photo shown, then those around it
# Print widths; the last step fills the window (one print at a time).
SIZES = (180, 220, 270, 330, 400, 520, 680, 900)
FILL = len(SIZES)
SHARP_FROM = 520        # beyond, the RAW's own JPEG replaces the thumbnail
SHARP_SIDE = 1800
SHARP_KEEP = 40         # about 6 MB each
SHARP_AHEAD = 24        # at most, those nearest to the middle
SETTLED = 150           # ms on a print before its loupe is prepared
# Colours by their initial, apart from the stars' digits.
KEY_LABELS = {getattr(Gdk, f'KEY_{key}'): label
              for letter, label in (('r', 'red'), ('y', 'yellow'),
                                    ('g', 'green'), ('b', 'blue'),
                                    ('p', 'purple'))
              for key in (letter, letter.upper())}
KEY_RATINGS = {getattr(Gdk, f'KEY_{n}'): n for n in range(6)}
KEY_RATINGS.update({getattr(Gdk, f'KEY_KP_{n}'): n for n in range(6)})


def table_items(items: list) -> list:
    """What goes on the table: the RAW photos of each day (all its photos
    on a day shot in JPEG only); never videos, sounds nor notes."""
    by_day: dict = {}
    for item in items:
        if item.media.kind == PHOTO and not item.media.is_note:
            by_day.setdefault(item.media.day, []).append(item)
    found = []
    for day in sorted(by_day, key=lambda d: d or '~'):
        photos = by_day[day]
        raws = [i for i in photos if is_raw(i.media.rel_path)]
        found += raws or photos
    return found


def label_name(label: str) -> str:
    return {'red': _('Red'), 'yellow': _('Yellow'), 'green': _('Green'),
            'blue': _('Blue'), 'purple': _('Purple')}.get(label, label)


def stars_text(rating: int) -> str:
    if rating == REJECTED:
        return _('Rejected')
    return '★' * rating + '☆' * (5 - rating)


class LightTable(Adw.Window):
    """The prints of the media page's current selection of media."""

    def __init__(self, page, items: list, day: str | None = None):
        super().__init__(title=_('Light table'), default_width=1400,
                         default_height=900, transient_for=page.window,
                         application=page.window.get_application(),
                         css_classes=['lighttable-window'])
        # Belonging to the application, it is hidden when Carnet locks.
        self.get_application().guard.watch(self)
        self.page = page
        self._size_index = 1
        self._cells: set = set()
        self._min_rating = 0
        self._label = ''
        self._hide_rejected = False
        self._loupe_item = None
        # Bursts: shown closed (one print) unless opened (S).
        self._stack = page.db.get_setting('stack_bursts', '1') == '1'
        self._opened: set[str] = set()
        self._burst: dict[str, tuple[str, int, int, bool]] = {}
        # Soft photos (see culling): measured in the background.
        self._scores: dict[str, float] = {}
        self._soft: set[str] = set()
        self._soft_only = False
        self._unveiled = False          # all shown, until it is closed
        self._stop_measure = threading.Event()

        self._prints = table_items(items)
        self._sharp = Pictures(SHARP_SIDE, SHARP_KEEP, 4, self._sharp_ready)
        self._full = Pictures(LOUPE_SIDE, LOUPE_KEEP, 3, self._full_ready)
        self._sharp_timer = 0
        self._loupe_timer = 0
        self.store = Gio.ListStore()
        self.filter = Gtk.CustomFilter.new(self._matches)
        filtered = Gtk.FilterListModel(model=self.store, filter=self.filter)
        filtered.connect('items-changed', lambda *_a: self._update_title())
        self.selection = Gtk.MultiSelection(model=filtered)
        self.selection.connect('selection-changed',
                               lambda *_a: self._prepare_loupe())
        factory = Gtk.SignalListItemFactory()
        factory.connect('setup', self._setup)
        factory.connect('bind', self._bind)
        factory.connect('unbind', self._unbind)
        self.grid = Gtk.GridView(model=self.selection, factory=factory,
                                 max_columns=30, enable_rubberband=True,
                                 css_classes=['lighttable-grid'])
        self.grid.connect('activate', lambda _g, pos: self._open_loupe(
            self.selection.get_model().get_item(pos)))
        scroll = Gtk.ScrolledWindow(child=self.grid, vexpand=True,
                                    css_classes=['lighttable'])
        self.scroll = scroll
        scroll.get_vadjustment().connect('value-changed',
                                         lambda _a: self._want_sharp())

        # The loupe, over the table.
        self.loupe_picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                                         vexpand=True)
        self.loupe_info = Gtk.Label(css_classes=['loupe-info'],
                                    ellipsize=Pango.EllipsizeMode.MIDDLE)
        loupe = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        css_classes=['loupe'], visible=False)
        self.loupe_veil = veil_mark()
        shown = Gtk.Overlay(child=self.loupe_picture, vexpand=True,
                            overflow=Gtk.Overflow.HIDDEN)
        shown.add_overlay(self.loupe_veil)
        loupe.append(shown)
        loupe.append(self.loupe_info)
        self.loupe = loupe
        overlay = Gtk.Overlay(child=scroll)
        overlay.add_overlay(loupe)

        header = Adw.HeaderBar(css_classes=['lighttable-header'])
        self.window_title = Adw.WindowTitle(title=_('Light table'))
        header.set_title_widget(self.window_title)
        # The whole reportage, or one of its days.
        project = page.project
        self._days = sorted({i.media.day for i in self._prints},
                            key=lambda d: d or '~')
        self.day_menu = Gtk.DropDown.new_from_strings(
            [_('Whole reportage')] + [
                day_label(d, project.start_date, project.end_date)
                for d in self._days])
        self.day_menu.set_tooltip_text(_('Day (Page Up, Page Down)'))
        self.day_menu.connect('notify::selected',
                              lambda *_a: self._show_day())
        header.pack_start(self.day_menu)
        stars = Adw.ToggleGroup()
        for name, label in (('0', _('All')), ('1', '★ 1+'), ('3', '★ 3+'),
                            ('5', '★ 5')):
            stars.add(Adw.Toggle(name=name, label=label))
        stars.set_active_name('0')
        stars.connect('notify::active-name', self._on_stars_filter)
        labels = Gtk.DropDown.new_from_strings(
            [_('Any colour'), *[label_name(n) for n in LABELS]])
        labels.connect('notify::selected', self._on_label_filter)
        reject = Gtk.ToggleButton(icon_name='view-conceal-symbolic',
                                  tooltip_text=_('Hide rejected'))
        reject.connect('toggled', self._on_reject_filter)
        stack = Gtk.ToggleButton(icon_name='view-paged-symbolic',
                                 active=self._stack,
                                 tooltip_text=_('Stack bursts (S opens '
                                                'or closes one)'))
        stack.connect('toggled', self._on_stack)
        self.soft_button = Gtk.ToggleButton(
            visible=False, tooltip_text=_('Only the soft photos (then '
                                          'Ctrl+A and X to reject them)'))
        self.soft_button.connect('toggled', self._on_soft_filter)
        header.pack_start(stars)
        header.pack_start(labels)
        header.pack_start(reject)
        header.pack_start(stack)
        header.pack_start(self.soft_button)
        # Hard photos: blurred, until one decides to look at them.
        self.veil_button = Gtk.ToggleButton(
            visible=False, child=Adw.ButtonContent(
                icon_name='view-conceal-symbolic'),
            tooltip_text=_('Show the veiled photos until this window is '
                           'closed (H veils one)'))
        self.veil_button.connect('toggled', self._on_unveil)
        header.pack_start(self.veil_button)
        fullscreen = Gtk.Button(icon_name='view-fullscreen-symbolic',
                                tooltip_text=_('Full screen (F)'))
        fullscreen.connect('clicked', lambda _b: self._toggle_fullscreen())
        smaller = Gtk.Button(icon_name='zoom-out-symbolic',
                             tooltip_text=_('Smaller prints (-)'))
        smaller.connect('clicked', lambda _b: self._zoom(-1))
        bigger = Gtk.Button(icon_name='zoom-in-symbolic',
                            tooltip_text=_('Bigger prints (+)'))
        bigger.connect('clicked', lambda _b: self._zoom(1))
        help_button = Gtk.MenuButton(
            icon_name='help-about-symbolic', tooltip_text=_('Keys'),
            popover=Gtk.Popover(child=Gtk.Label(
                label=_('1–5 stars · 0 none · X reject\n'
                        'R red · Y yellow · G green · B blue · P purple\n'
                        'Space loupe · ← → in the loupe · F full screen\n'
                        'S open or close a burst\n'
                        'H veil a hard photo, or unveil it\n'
                        '+ − print size, up to one filling the screen\n'
                        'Page Up, Page Down: the previous, next day\n'
                        'Esc leave'),
                margin_top=12, margin_bottom=12, margin_start=12,
                margin_end=12)))
        for widget in (fullscreen, bigger, smaller, help_button):
            header.pack_end(widget)

        toolbar = Adw.ToolbarView(content=overlay)
        toolbar.add_top_bar(header)
        self.set_content(toolbar)

        keys = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._on_key)
        self.add_controller(keys)
        self.day_menu.set_selected(self._days.index(day) + 1
                                   if day in self._days else 0)
        self._show_day()
        self.connect('notify::default-width', lambda *_a: self._redraw())
        self.connect('close-request', self._on_close)
        self._measure()
        self.connect('notify::fullscreened', lambda *_a: self._redraw())

    def _on_close(self, _window) -> bool:
        self._stop_measure.set()
        for timer in (self._sharp_timer, self._loupe_timer):
            if timer:
                GLib.source_remove(timer)
        self._sharp_timer = self._loupe_timer = 0
        self._sharp.close()
        self._full.close()
        return False

    def _show_day(self, keep: str = '') -> None:
        """The prints of the day chosen, bursts closed unless opened;
        `keep`: the uuid of the media to select again."""
        index = self.day_menu.get_selected()
        day = self._days[index - 1] if index > 0 else None
        items = {i.media.uuid: i for i in self._prints
                 if index == 0 or i.media.day == day}
        self.store.remove_all()
        self._burst = {}
        self._hue: dict[str, int] = {}      # opened bursts, by turns
        for run in culling.bursts(i.media for i in items.values()):
            first = run[0].uuid
            opened = not self._stack or first in self._opened
            if opened and len(run) > 1:
                self._hue[first] = len(self._hue) % 2
            if len(run) > 1:
                for number, media in enumerate(run, start=1):
                    self._burst[media.uuid] = (first, number, len(run),
                                               opened)
            shown = run if opened or len(run) == 1 else \
                [culling.top_of(run)]
            for media in shown:
                self.store.append(items[media.uuid])
        self._count_soft()
        self._count_veiled()
        self._update_title()
        selected = 0
        if keep:
            model = self.selection.get_model()
            selected = next((i for i in range(model.get_n_items())
                             if model.get_item(i).media.uuid == keep), 0)
        if self.selection.get_n_items():
            self.selection.select_item(selected, True)
            if keep:
                self.grid.scroll_to(selected, Gtk.ListScrollFlags.FOCUS,
                                    None)

    def _on_soft_filter(self, button) -> None:
        self._soft_only = button.get_active()
        self._refilter()

    def _on_unveil(self, button) -> None:
        self._unveiled = button.get_active()
        self._redraw()
        if self._loupe_item is not None:
            self._show_loupe_info()

    def _count_veiled(self) -> None:
        count = sum(1 for i in range(self.store.get_n_items())
                    if self.store.get_item(i).media.veiled)
        self.veil_button.get_child().set_label(
            ngettext('%d veiled', '%d veiled', count) % count)
        self.veil_button.set_visible(bool(count))

    def _toggle_veil(self) -> None:
        """Veil the selected photos, or lift their veil."""
        items = self._targets()
        if not items:
            return
        self.page.veil(items, not all(i.media.veiled for i in items))
        self._count_veiled()
        if self._loupe_item is not None:
            self._show_loupe_info()

    # -- soft photos ----------------------------------------------------

    def _measure(self) -> None:
        """How sharp each print is: kept on this computer (by file size
        and date), the others measured in the background."""
        if not culling.available():
            return
        db = self.page.db
        key = f'sharpness:{self.page.project.uuid}'
        try:
            kept = json.loads(db.get_setting(key) or '{}')
        except ValueError:
            kept = {}
        todo = []
        for item in self._prints:
            path = item.path
            if path is None or not item.available:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            signature = [stat.st_size, stat.st_mtime_ns]
            known = kept.get(item.media.uuid)
            if isinstance(known, list) and len(known) == 3 and \
                    known[:2] == signature:
                self._scores[item.media.uuid] = known[2]
            else:
                todo.append((item.media.uuid, path, signature))
        self._show_soft()
        if not todo:
            return
        app = self.get_application()
        task = app.activity.add(_('Looking for soft photos'),
                                self._stop_measure.set)
        stop = self._stop_measure

        def work() -> None:
            found = {}
            for done, (uuid, path, signature) in enumerate(todo, 1):
                if stop.is_set():
                    break
                score = culling.sharpness(path)
                if score is not None:
                    found[uuid] = signature + [round(score, 3)]
                GLib.idle_add(task.update, done / len(todo))
            GLib.idle_add(finished, found)

        def finished(found: dict) -> bool:
            task.finish()
            kept.update(found)
            known = {i.media.uuid for i in self._prints}
            db.set_setting(key, json.dumps(
                {u: v for u, v in kept.items() if u in known}))
            self._scores.update({u: v[2] for u, v in found.items()})
            if not stop.is_set():
                self._show_soft()
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _show_soft(self) -> None:
        medias = [i.media for i in self._prints]
        self._soft = culling.soft(self._scores, culling.bursts(medias))
        self._count_soft()
        self._refilter()
        self._redraw()

    def _count_soft(self) -> None:
        """The button says how many soft prints it would show: those of
        the day chosen, a closed burst being one print."""
        count = sum(1 for i in range(self.store.get_n_items())
                    if self.store.get_item(i).media.uuid in self._soft)
        self.soft_button.set_label(
            ngettext('%d soft', '%d soft', count) % count)
        self.soft_button.set_visible(bool(count))
        if not count and self._soft_only:
            self.soft_button.set_active(False)

    def _on_stack(self, button) -> None:
        self._stack = button.get_active()
        self.page.db.set_setting('stack_bursts',
                                 '1' if self._stack else '0')
        targets = self._targets()
        self._show_day(targets[0].media.uuid if targets else '')

    def _toggle_bursts(self) -> None:
        """Open the bursts of the selected prints, or close them."""
        targets = self._targets()
        runs = {self._burst[t.media.uuid][0] for t in targets
                if t.media.uuid in self._burst}
        if not runs or not self._stack:
            return
        if runs <= self._opened:
            self._opened -= runs
        else:
            self._opened |= runs
        self._show_day(targets[0].media.uuid)

    # -- filters --------------------------------------------------------

    def _matches(self, item) -> bool:
        media = item.media
        if self._hide_rejected and media.rating == REJECTED:
            return False
        if self._min_rating and media.rating < self._min_rating:
            return False
        if self._soft_only and media.uuid not in self._soft:
            return False
        return not self._label or media.label == self._label

    def _refilter(self) -> None:
        self.filter.changed(Gtk.FilterChange.DIFFERENT)

    def _on_stars_filter(self, group, _param) -> None:
        self._min_rating = int(group.get_active_name())
        self._refilter()

    def _on_label_filter(self, dropdown, _param) -> None:
        index = dropdown.get_selected()
        self._label = LABELS[index - 1] if index > 0 else ''
        self._refilter()

    def _on_reject_filter(self, button) -> None:
        self._hide_rejected = button.get_active()
        self._refilter()

    def _update_title(self) -> None:
        shown = self.selection.get_n_items()
        picked = sum(1 for i in range(self.store.get_n_items())
                     if self.store.get_item(i).media.rating > 0)
        self.window_title.set_subtitle(
            ngettext('%d print', '%d prints', shown) % shown + ' · '
            + ngettext('%d rated', '%d rated', picked) % picked)

    # -- prints ---------------------------------------------------------

    def _setup(self, _factory, list_item) -> None:
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                              can_shrink=True)
        sticker = Gtk.Box(halign=Gtk.Align.END, valign=Gtk.Align.START,
                          margin_top=6, margin_end=6,
                          css_classes=['sticker'])
        cross = Gtk.Label(label='✕', css_classes=['reject-mark'],
                          halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        kind = Gtk.Image(icon_name='camera-video-symbolic',
                         halign=Gtk.Align.START, valign=Gtk.Align.END,
                         margin_start=6, margin_bottom=6,
                         css_classes=['media-kind'])
        paper = Gtk.Overlay(child=picture, css_classes=['print'],
                            overflow=Gtk.Overflow.HIDDEN)
        danger = anonymity_mark()
        burst = Gtk.Label(halign=Gtk.Align.START, valign=Gtk.Align.START,
                          margin_top=6, margin_start=6,
                          css_classes=['burst-badge'])
        blur = Gtk.Label(label=_('Soft'), halign=Gtk.Align.END,
                         valign=Gtk.Align.END, margin_bottom=6,
                         margin_end=6, css_classes=['soft-badge'],
                         tooltip_text=_('This photo looks blurred'))
        veiled = veil_mark()
        for widget in (sticker, cross, kind, danger, burst, blur, veiled):
            paper.add_overlay(widget)
        number = Gtk.Label(xalign=0, hexpand=True,
                           ellipsize=Pango.EllipsizeMode.MIDDLE,
                           css_classes=['frame-number'])
        stars = Gtk.Label(xalign=1, css_classes=['print-stars'])
        legend = Gtk.Box(spacing=6)
        legend.append(number)
        legend.append(stars)
        # The margins are a padding (style.css): the band of an opened
        # burst then runs from one frame to the next.
        cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       css_classes=['print-cell'])
        cell.append(paper)
        cell.append(legend)
        cell.parts = (picture, sticker, cross, kind, paper, number, stars)
        cell.danger = danger
        cell.burst = burst
        cell.blur = blur
        cell.veiled = veiled
        cell.handlers = []
        cell.item = None
        list_item.set_child(cell)

    def _bind(self, _factory, list_item) -> None:
        cell = list_item.get_child()
        item = list_item.get_item()
        cell.item = item
        self._cells.add(cell)

        def update(*_args) -> None:
            self._draw(cell)

        cell.handlers = [item.connect('notify::texture', update),
                         item.connect('notify::version', update)]
        self._draw(cell)
        self.page.loader.request(item)

    def _unbind(self, _factory, list_item) -> None:
        cell = list_item.get_child()
        for handler in cell.handlers:
            cell.item.disconnect(handler)
        cell.handlers = []
        cell.item = None
        self._cells.discard(cell)

    def _draw(self, cell) -> None:
        item = cell.item
        if item is None:
            return
        media = item.media
        picture, sticker, cross, kind, paper, number, stars = cell.parts
        size = self._print_size()
        paper.set_size_request(size, round(size * 0.72))
        sharp = self._sharp.get(media.uuid) if size >= SHARP_FROM else None
        picture.set_paintable(sharp or item.texture)
        if size >= SHARP_FROM:
            self._want_sharp()
        sticker.set_css_classes(['sticker', media.label] if media.label
                                else ['sticker'])
        sticker.set_visible(bool(media.label))
        cross.set_visible(media.rating == REJECTED)
        cell.danger.set_visible(bool(self.page.protected_names(media)))
        cell.blur.set_visible(media.uuid in self._soft)
        hidden = media.veiled and not self._unveiled
        veil(picture, hidden)
        cell.veiled.set_visible(hidden)
        burst = self._burst.get(media.uuid)
        cell.burst.set_visible(burst is not None)
        if burst is not None:
            _run, frame, size, opened = burst
            cell.burst.set_label(f'{frame}/{size}' if opened
                                 else f'×{size}')
            cell.burst.set_tooltip_text(
                ngettext('A burst of %d photo', 'A burst of %d photos',
                         size) % size + ' · ' + (_('S closes it') if opened
                                                 else _('S opens it')))
            if opened:
                cell.burst.add_css_class('opened')
            else:
                cell.burst.remove_css_class('opened')
        if burst is not None and not burst[3]:
            paper.add_css_class('stacked')
        else:
            paper.remove_css_class('stacked')
        # An opened burst: a band behind its frames, from the first to
        # the last; two bursts next to each other differ by their edge.
        classes = ['print-cell']
        if burst is not None and burst[3]:
            run, frame, size, _opened = burst
            classes += ['burst-band', f'edge-{self._hue.get(run, 0)}']
            if frame == 1:
                classes.append('burst-first')
            if frame == size:
                classes.append('burst-last')
        cell.set_css_classes(classes)
        kind.set_visible(media.kind != PHOTO)
        if media.rating == REJECTED:
            paper.add_css_class('rejected')
        else:
            paper.remove_css_class('rejected')
        number.set_label(Path(media.rel_path).name)
        stars.set_label('' if media.rating == 0 else
                        stars_text(media.rating) if media.rating > 0
                        else _('Rejected'))

    def _print_size(self) -> int:
        """The width of a print; the last step fills the view."""
        if self._size_index < FILL:
            return SIZES[self._size_index]
        width = self.get_width() or 1400
        height = self.get_height() or 900
        return max(SIZES[-1], min(width - 90, int((height - 170) / 0.72)))

    def _zoom(self, step: int) -> None:
        self._size_index = max(0, min(FILL, self._size_index + step))
        self._redraw()
        # Once the grid is laid out again: the chosen print in view (at
        # the last step, it is the one filling the window).
        GLib.timeout_add(80, self._scroll_to_selected)

    def _scroll_to_selected(self) -> bool:
        position = self._first_selected()
        if position is not None:
            self.grid.scroll_to(position, Gtk.ListScrollFlags.FOCUS, None)
        return GLib.SOURCE_REMOVE

    def _first_selected(self) -> int | None:
        bitset = self.selection.get_selection()
        return bitset.get_nth(0) if bitset.get_size() else None

    def _redraw(self) -> None:
        for cell in list(self._cells):
            self._draw(cell)

    def _want_sharp(self) -> None:
        """For big prints, the pictures at a size fit for them: asked once
        the grid is laid out."""
        if not self._sharp_timer and self._print_size() >= SHARP_FROM:
            self._sharp_timer = GLib.timeout_add(30, self._ask_sharp)

    def _ask_sharp(self) -> bool:
        """The prints in view first. The grid also holds many out of
        view, which are not all read."""
        self._sharp_timer = 0
        middle = self.scroll.get_height() / 2
        near = []
        for cell in self._cells:
            item = cell.item
            if item is None or item.path is None or not cell.get_mapped():
                continue
            found, bounds = cell.compute_bounds(self.scroll)
            if found:
                away = abs(bounds.get_y() + bounds.get_height() / 2 - middle)
                near.append((away, bounds.get_x(), item))
        near.sort(key=lambda n: n[:2])
        self._sharp.want([(item.media.uuid, item.path)
                          for _y, _x, item in near[:SHARP_AHEAD]])
        return GLib.SOURCE_REMOVE

    def _sharp_ready(self, uuid: str) -> None:
        for cell in list(self._cells):
            if cell.item is not None and cell.item.media.uuid == uuid and \
                    self._print_size() >= SHARP_FROM:
                cell.parts[0].set_paintable(self._sharp.get(uuid))

    def _toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    # -- editing --------------------------------------------------------

    def _targets(self) -> list:
        if self._loupe_item is not None:
            return [self._loupe_item]
        bitset = self.selection.get_selection()
        model = self.selection.get_model()
        return [model.get_item(bitset.get_nth(i))
                for i in range(bitset.get_size())]

    def _apply(self, rating: int | None = None,
               label: str | None = None) -> None:
        items = self._targets()
        if not items:
            return
        self.page.renew(items)
        if label is not None and all(i.media.label == label for i in items):
            label = ''              # the same key again takes it off
        if rating == REJECTED and all(i.media.rating == REJECTED
                                      for i in items):
            rating = 0
        for item in items:
            if rating is not None:
                item.media.rating = rating
            if label is not None:
                item.media.label = label
        self.page.save(items, write=True)
        for item in items:
            item.version += 1
        self._update_title()
        if self._loupe_item is not None:
            self._show_loupe_info()

    def _on_key(self, _controller, keyval: int, _keycode: int,
                state: Gdk.ModifierType) -> bool:
        if state & (Gdk.ModifierType.CONTROL_MASK
                    | Gdk.ModifierType.ALT_MASK):
            return False
        if keyval in KEY_RATINGS:
            self._apply(rating=KEY_RATINGS[keyval])
        elif keyval in KEY_LABELS:
            self._apply(label=KEY_LABELS[keyval])
        elif keyval in (Gdk.KEY_x, Gdk.KEY_X):
            self._apply(rating=REJECTED)
        elif keyval in (Gdk.KEY_space, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if self._loupe_item is not None:
                self._close_loupe()
            else:
                targets = self._targets()
                if targets:
                    self._open_loupe(targets[0])
        elif keyval == Gdk.KEY_Escape:
            if self._loupe_item is not None:
                self._close_loupe()
            elif self.is_fullscreen():
                self.unfullscreen()
            else:
                self.close()
        elif keyval in (Gdk.KEY_s, Gdk.KEY_S):
            self._toggle_bursts()
        elif keyval in (Gdk.KEY_h, Gdk.KEY_H):
            self._toggle_veil()
        elif keyval in (Gdk.KEY_f, Gdk.KEY_F, Gdk.KEY_F11):
            self._toggle_fullscreen()
        elif keyval in (Gdk.KEY_plus, Gdk.KEY_KP_Add, Gdk.KEY_equal):
            self._zoom(1)
        elif keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._zoom(-1)
        elif keyval in (Gdk.KEY_Page_Up, Gdk.KEY_Page_Down):
            step = -1 if keyval == Gdk.KEY_Page_Up else 1
            count = len(self._days) + 1         # with the whole reportage
            self.day_menu.set_selected(
                (self.day_menu.get_selected() + step) % count)
        elif self._loupe_item is not None and keyval in (Gdk.KEY_Left,
                                                         Gdk.KEY_Right):
            self._step_loupe(-1 if keyval == Gdk.KEY_Left else 1)
        else:
            return False
        return True

    # -- loupe ----------------------------------------------------------

    def _position(self, item) -> int:
        model = self.selection.get_model()
        for position in range(model.get_n_items()):
            if model.get_item(position) is item:
                return position
        return -1

    def _open_loupe(self, item) -> None:
        self._loupe_item = item
        self.loupe.set_visible(True)
        # At once if it was read ahead; else the best there is meanwhile.
        uuid = item.media.uuid
        self._show_loupe_info()         # blurred first, if it is veiled
        self.loupe_picture.set_paintable(
            self._full.get(uuid) or self._sharp.get(uuid) or item.texture)
        self._want_full(item)

    def _close_loupe(self) -> None:
        item = self._loupe_item
        self._loupe_item = None
        self.loupe.set_visible(False)
        position = self._position(item) if item is not None else -1
        if position >= 0:
            self.selection.select_item(position, True)
            self.grid.scroll_to(position, Gtk.ListScrollFlags.FOCUS, None)

    def _step_loupe(self, step: int) -> None:
        model = self.selection.get_model()
        position = self._position(self._loupe_item) + step
        if 0 <= position < model.get_n_items():
            self._open_loupe(model.get_item(position))

    def _show_loupe_info(self) -> None:
        media = self._loupe_item.media
        hidden = media.veiled and not self._unveiled
        veil(self.loupe_picture, hidden)
        self.loupe_veil.set_visible(hidden)
        parts = [Path(media.rel_path).name]
        if media.rating:
            parts.append(stars_text(media.rating))
        if media.label:
            parts.append(label_name(media.label))
        if media.caption:
            parts.append(media.caption)
        self.loupe_info.set_label('   ·   '.join(parts))

    def _want_full(self, item) -> None:
        """The picture at screen size, and those of the prints around it."""
        model = self.selection.get_model()
        position = self._position(item)
        items = [item] if position < 0 else [
            model.get_item(position + step) for step in LOUPE_AHEAD
            if 0 <= position + step < model.get_n_items()]
        self._full.want([(i.media.uuid, i.path) for i in items
                         if i.media.kind == PHOTO and i.path is not None])

    def _full_ready(self, uuid: str) -> None:
        if self._loupe_item is not None and \
                self._loupe_item.media.uuid == uuid:
            self.loupe_picture.set_paintable(self._full.get(uuid))

    def _prepare_loupe(self) -> None:
        """The loupe of the print chosen, read before it is opened."""
        if self._loupe_timer:
            GLib.source_remove(self._loupe_timer)
        self._loupe_timer = GLib.timeout_add(SETTLED, self._loupe_ahead)

    def _loupe_ahead(self) -> bool:
        self._loupe_timer = 0
        position = self._first_selected()
        if self._loupe_item is None and position is not None:
            self._want_full(self.selection.get_model().get_item(position))
        return GLib.SOURCE_REMOVE
