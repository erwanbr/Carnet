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
    6 to 9   red, yellow, green, blue (as Lightroom)     V   purple
    Space    loupe (Left, Right: previous, next)         F   full screen
    + and -  bigger, smaller prints                      Esc leave

Ratings and labels are written at once into the files (XMP, see `xmp`),
where Lightroom, darktable and the other developers find them.
"""

from __future__ import annotations

import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

from . import exif, images
from .db import LABELS, PHOTO, REJECTED
from .dates import day_label
from .media import is_raw
from .widgets import anonymity_mark

LOUPE_SIDE = 2560
# Print widths; the last step fills the window (one print at a time).
SIZES = (180, 220, 270, 330, 400, 520, 680, 900)
FILL = len(SIZES)
SHARP_FROM = 520        # beyond, the RAW's own JPEG replaces the thumbnail
SHARP_SIDE = 1800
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
    on a day shot in JPEG only); never videos nor sounds."""
    by_day: dict = {}
    for item in items:
        if item.media.kind == PHOTO:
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

        self._prints = table_items(items)
        self._sharp: dict[str, Gdk.Texture] = {}
        self._loading_sharp: set[str] = set()
        self.store = Gio.ListStore()
        self.filter = Gtk.CustomFilter.new(self._matches)
        filtered = Gtk.FilterListModel(model=self.store, filter=self.filter)
        filtered.connect('items-changed', lambda *_a: self._update_title())
        self.selection = Gtk.MultiSelection(model=filtered)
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

        # The loupe, over the table.
        self.loupe_picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                                         vexpand=True)
        self.loupe_info = Gtk.Label(css_classes=['loupe-info'],
                                    ellipsize=Pango.EllipsizeMode.MIDDLE)
        loupe = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        css_classes=['loupe'], visible=False)
        loupe.append(self.loupe_picture)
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
        header.pack_start(stars)
        header.pack_start(labels)
        header.pack_start(reject)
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
        self.connect('notify::fullscreened', lambda *_a: self._redraw())

    def _show_day(self) -> None:
        index = self.day_menu.get_selected()
        day = self._days[index - 1] if index > 0 else None
        self.store.remove_all()
        for item in self._prints:
            if index == 0 or item.media.day == day:
                self.store.append(item)
        self._update_title()
        if self.selection.get_n_items():
            self.selection.select_item(0, True)

    # -- filters --------------------------------------------------------

    def _matches(self, item) -> bool:
        media = item.media
        if self._hide_rejected and media.rating == REJECTED:
            return False
        if self._min_rating and media.rating < self._min_rating:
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
        for widget in (sticker, cross, kind, danger):
            paper.add_overlay(widget)
        number = Gtk.Label(xalign=0, hexpand=True,
                           ellipsize=Pango.EllipsizeMode.MIDDLE,
                           css_classes=['frame-number'])
        stars = Gtk.Label(xalign=1, css_classes=['print-stars'])
        legend = Gtk.Box(spacing=6)
        legend.append(number)
        legend.append(stars)
        cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       margin_top=14, margin_bottom=10, margin_start=14,
                       margin_end=14, css_classes=['print-cell'])
        cell.append(paper)
        cell.append(legend)
        cell.parts = (picture, sticker, cross, kind, paper, number, stars)
        cell.danger = danger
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
        picture.set_paintable(self._sharp.get(item.media.uuid)
                              if size >= SHARP_FROM and
                              item.media.uuid in self._sharp
                              else item.texture)
        if size >= SHARP_FROM:
            self._load_sharp(item)
        sticker.set_css_classes(['sticker', media.label] if media.label
                                else ['sticker'])
        sticker.set_visible(bool(media.label))
        cross.set_visible(media.rating == REJECTED)
        cell.danger.set_visible(bool(self.page.protected_names(media)))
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

    def _load_sharp(self, item) -> None:
        """For big prints, the picture at a size fit for them."""
        uuid = item.media.uuid
        path = item.path
        if uuid in self._sharp or uuid in self._loading_sharp or \
                path is None or not path.exists():
            return
        self._loading_sharp.add(uuid)

        def work() -> None:
            try:
                if is_raw(path.name):
                    preview = exif.raw_preview(path)
                    pixbuf = images.load_scaled_bytes(
                        preview, SHARP_SIDE, exif.orientation(path)) \
                        if preview else None
                else:
                    pixbuf = images.load_scaled(str(path), SHARP_SIDE)
            except (GLib.Error, OSError, ValueError):
                pixbuf = None
            GLib.idle_add(self._sharp_loaded, uuid, pixbuf)

        threading.Thread(target=work, daemon=True).start()

    def _sharp_loaded(self, uuid: str, pixbuf) -> bool:
        self._loading_sharp.discard(uuid)
        if pixbuf is not None:
            if len(self._sharp) > 40:           # keep memory in check
                self._sharp.pop(next(iter(self._sharp)))
            self._sharp[uuid] = Gdk.Texture.new_for_pixbuf(pixbuf)
            for cell in list(self._cells):
                if cell.item is not None and cell.item.media.uuid == uuid:
                    self._draw(cell)
        return GLib.SOURCE_REMOVE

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
        self.loupe_picture.set_paintable(item.texture)
        self._show_loupe_info()
        self._load_full(item)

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
        parts = [Path(media.rel_path).name]
        if media.rating:
            parts.append(stars_text(media.rating))
        if media.label:
            parts.append(label_name(media.label))
        if media.caption:
            parts.append(media.caption)
        self.loupe_info.set_label('   ·   '.join(parts))

    def _load_full(self, item) -> None:
        """The picture at screen size (the RAW's own JPEG for RAW files)."""
        path = item.path
        if item.media.kind != PHOTO or path is None or not path.exists():
            return

        def work() -> None:
            try:
                if is_raw(path.name):
                    preview = exif.raw_preview(path)
                    pixbuf = images.load_scaled_bytes(
                        preview, LOUPE_SIDE, exif.orientation(path)) \
                        if preview else None
                else:
                    pixbuf = images.load_scaled(str(path), LOUPE_SIDE)
            except (GLib.Error, OSError, ValueError):
                pixbuf = None
            if pixbuf is not None:
                GLib.idle_add(self._show_full, item, pixbuf)

        threading.Thread(target=work, daemon=True).start()

    def _show_full(self, item, pixbuf: GdkPixbuf.Pixbuf) -> bool:
        if item is self._loupe_item:
            self.loupe_picture.set_paintable(
                Gdk.Texture.new_for_pixbuf(pixbuf))
        return GLib.SOURCE_REMOVE
