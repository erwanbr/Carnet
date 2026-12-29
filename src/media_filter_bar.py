# media_filter_bar.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The line above the media: their kind at the left; their stars, their
colour, the Filter menu and the order at the right. What is chosen is said
under it (`FilterBar.chips`), and taken away from there."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Graphene, Gsk, Gtk, Pango

from . import media_filters as mf
from .db import AUDIO, LABELS, PHOTO, REJECTED, VIDEO, Media
from .filter_map import FilterMap
from .gear import gear_icon, gear_name
from .lighttable import label_name
from .map_page import PhotoThumb, photo_ratio
from .media import CATEGORIES, category_label
from .media_filters import Filters, Scale
from .textutils import fold
from .widgets import clear_box, wrap_box

ALL = 'all'
EXPOSURE = 'exposure'
SEARCHED = 8                    # a search above lists longer than that


TAB_ICONS = {'category': 'carnet-tag-symbolic',
             'people': 'system-users-symbolic',
             'place': 'mark-location-symbolic',
             'gear': 'camera-photo-symbolic',
             EXPOSURE: 'display-brightness-symbolic',
             'unsorted': 'non-starred-symbolic'}
PICTURE = 36                    # of a face or a photo, in the lists


class Pictures:
    """What the Filter menu shows beside the names (`MediaPage` has
    them): nothing here."""

    def maps(self) -> bool:
        """May maps be loaded?"""
        return False

    def portrait(self, person_id: int, avatar: Adw.Avatar) -> None:
        """Put a person's face in their avatar."""

    def photo(self, media: Media, thumb: PhotoThumb) -> None:
        """Put a media in a thumbnail, once it is loaded."""

    def forget(self) -> None:
        """The thumbnails given are gone."""


def _tabs() -> list[tuple[str, str, tuple[str, ...]]]:
    """(name, title, keys) of what is in the Filter menu."""
    return [('category', _('Category'), (mf.CATEGORY,)),
            ('people', _('People'), (mf.PEOPLE,)),
            ('place', _('Place'), (mf.PLACE,)),
            ('gear', _('Camera, lens'), (mf.CAMERA, mf.LENS)),
            (EXPOSURE, _('Exposure'), ()),
            ('unsorted', _('Not sorted'), (mf.UNRATED, mf.UNLABELLED,
                                           mf.VEILED))]


def _sorts() -> list[tuple[str, str, str, str, str]]:
    """(name, in the menu, on the button, one way, the other way)."""
    return [
        ('taken', _('Date taken'), _('Date'), _('Oldest first'),
         _('Newest first')),
        ('imported', _('Date imported'), _('Imported'), _('Oldest first'),
         _('Newest first')),
        ('name', _('Name'), _('Name'), _('A to Z'), _('Z to A')),
        ('rating', _('Rating'), _('Rating'), _('Lowest first'),
         _('Best first')),
        ('place', _('Place'), _('Place'), _('A to Z'), _('Z to A')),
        ('size', _('Size'), _('Size'), _('Smallest first'),
         _('Largest first'))]


def scale_title(scale: Scale) -> str:
    return {'aperture': _('Aperture'), 'shutter': _('Shutter speed'),
            'iso': 'ISO', 'focal': _('Focal length')}[scale.name]


def stop_text(scale: Scale, at: int) -> str:
    value = scale.stops[at]
    if scale is mf.APERTURE:
        return f'f/{value:g}'
    if scale is mf.SHUTTER:
        return f'1/{round(1 / value)}' if value < 1 else f'{value:g} s'
    return f'{value:g}' if value < 1e5 else f'{round(value)}'


def bar_text(scale: Scale, bar: tuple[int, int]) -> str:
    """'f/4', or '≥1/4000' for the bar that holds what is beyond."""
    if bar[0] == bar[1]:
        return stop_text(scale, bar[0])
    return '≤' + stop_text(scale, bar[1]) if bar[0] == 0 \
        else '≥' + stop_text(scale, bar[0])


def range_text(scale: Scale, chosen: tuple[int, int]) -> str:
    """'f/2.8 – f/5.6', 'ISO 100', '24 – 70 mm', '≥ 1/1000'."""
    first, last = chosen
    if first == last:
        text = stop_text(scale, first)
    elif first == 0:
        text = '≤ ' + stop_text(scale, last)
    elif last == len(scale.stops) - 1:
        text = '≥ ' + stop_text(scale, first)
    else:
        text = f'{stop_text(scale, first)} – {stop_text(scale, last)}'
    if scale is mf.ISO:
        return f'ISO {text}'
    return _('%s mm') % text if scale is mf.FOCAL else text


def some_text(names: list[str]) -> str:
    """'Street, Portrait +2'."""
    more = len(names) - 2
    return ', '.join(names[:2]) + (f' +{more}' if more > 0 else '')


class BarredIcon(Gtk.Image):
    """An icon with a bar across: without anyone, without a place…"""

    __gtype_name__ = 'CarnetBarredIcon'

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        half = self.get_pixel_size() / 2 - 1
        line = Gsk.PathBuilder.new()
        line.move_to(width / 2 - half, height / 2 - half)
        line.line_to(width / 2 + half, height / 2 + half)
        line = line.to_path()
        colour = self.get_color()
        # The icon, but for a gap along the bar.
        snapshot.push_mask(Gsk.MaskMode.INVERTED_ALPHA)
        snapshot.append_stroke(line, Gsk.Stroke.new(5), colour)
        snapshot.pop()
        Gtk.Image.do_snapshot(self, snapshot)
        snapshot.pop()
        stroke = Gsk.Stroke.new(2)
        stroke.set_line_cap(Gsk.LineCap.ROUND)
        snapshot.append_stroke(line, stroke, colour)


class PhotoPile(Gtk.Overlay):
    """A photo over the edges of two others: it is only an example."""

    __gtype_name__ = 'CarnetPhotoPile'
    SIDE, WIDEST, STEP, ROUND = 30, 45, 4, 5
    # Of every pile: the names start at the same place.
    WIDTH = WIDEST + 2 * STEP + 1

    def __init__(self, thumb: PhotoThumb):
        thumb.set_halign(Gtk.Align.START)
        thumb.set_valign(Gtk.Align.END)
        thumb.add_css_class('filter-thumb')
        self.thumb = thumb
        super().__init__(child=Gtk.Box(
            width_request=self.WIDTH,
            height_request=self.SIDE + 2 * self.STEP + 1),
                         valign=Gtk.Align.CENTER)
        self.add_overlay(thumb)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        step, r = self.STEP, self.ROUND
        wide, high = self.thumb.sides()
        foot = self.get_height() - high - 2 * step - 1
        colour = self.get_color()
        for at, strength in ((1, 0.6), (2, 0.35)):
            # What the one before leaves to see: from its left edge,
            # over its top, down to its foot.
            x, y = at * step + 0.5, foot + (2 - at) * step + 0.5
            path = Gsk.Path.parse(
                f'M {x} {y + r} '
                f'Q {x} {y} {x + r} {y} H {x + wide - r} '
                f'Q {x + wide} {y} {x + wide} {y + r} V {y + high - r} '
                f'Q {x + wide} {y + high} {x + wide - step + 1.5} '
                f'{y + high}')
            colour.alpha = strength
            snapshot.append_stroke(path, Gsk.Stroke.new(1.2), colour)
        Gtk.Overlay.do_snapshot(self, snapshot)


class _Option(Gtk.ListBoxRow):
    """A value to choose, how many media have it."""

    def __init__(self, key: str, value, name: str, group: str = '',
                 picture: Gtk.Widget | None = None):
        super().__init__()
        self.key, self.value, self.name, self.group = key, value, name, group
        box = Gtk.Box(spacing=10 if picture is not None else 8)
        if picture is not None:
            box.append(picture)
        # The country is said above.
        town = name.removesuffix(f', {group}')
        self.label = Gtk.Label(label=town, xalign=0, hexpand=True,
                               ellipsize=Pango.EllipsizeMode.END)
        self.check = Gtk.Image(icon_name='object-select-symbolic',
                               css_classes=['accent'])
        self.count = Gtk.Label(xalign=1, width_chars=3,
                               css_classes=['dim-label', 'numeric',
                                            'caption'])
        for widget in (self.label, self.check, self.count):
            box.append(widget)
        self.set_child(box)

    def show(self, on: bool, count: int) -> None:
        # Its place is kept, so that nothing moves.
        self.check.set_opacity(1 if on else 0)
        (self.label.add_css_class if on
         else self.label.remove_css_class)('heading')
        self.count.set_label(str(count))
        self.update_state([Gtk.AccessibleState.CHECKED], [
            int(Gtk.AccessibleTristate.TRUE if on
                else Gtk.AccessibleTristate.FALSE)])


class _ScaleBox(Gtk.Box):
    """The photos at each stop of a setting: click one, then another for
    a range."""

    HEIGHT = 28

    def __init__(self, scale: Scale, bars: list[tuple[int, int]],
                 clicked: Callable[[Scale, tuple[int, int]], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.scale, self.bars = scale, bars
        head = Gtk.Box(spacing=8)
        head.append(Gtk.Label(label=scale_title(scale), xalign=0,
                              hexpand=True))
        self.said = Gtk.Label(xalign=1)
        head.append(self.said)
        self.append(head)
        row = Gtk.Box(homogeneous=True, spacing=2)
        self.buttons: list[tuple[Gtk.Button, Gtk.Box]] = []
        for bar in bars:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            space = Gtk.Box(height_request=self.HEIGHT,
                            css_classes=['stop-space'])
            fill = Gtk.Box(valign=Gtk.Align.END, hexpand=True,
                           css_classes=['stop-fill'])
            space.append(fill)
            box.append(space)
            box.append(Gtk.Label(label=bar_text(scale, bar),
                                 css_classes=['stop-name', 'numeric']))
            button = Gtk.Button(child=box, css_classes=['flat', 'stop'])
            button.connect('clicked', lambda _b, b=bar: clicked(scale, b))
            row.append(button)
            self.buttons.append((button, fill))
        self.append(row)

    def show(self, stops, chosen: tuple[int, int] | None) -> None:
        counts = [sum(stops[at] for at in range(first, last + 1))
                  for first, last in self.bars]
        most = max(1, *counts)
        for (button, fill), bar, count in zip(self.buttons, self.bars,
                                              counts):
            on = chosen is not None and chosen[0] <= bar[0] and \
                bar[1] <= chosen[1]
            fill.set_size_request(-1, max(
                2, round(self.HEIGHT * count / most)))
            fill.set_opacity(1 if count else 0)
            fill.set_css_classes(['stop-fill', *(
                ['on'] if on else ['off'] if chosen is not None else [])])
            button.set_tooltip_text(
                ngettext('%d photo', '%d photos', count) % count)
        self.said.set_label(_('Any') if chosen is None
                            else range_text(self.scale, chosen))
        self.said.set_css_classes(['dim-label'] if chosen is None
                                  else ['accent'])


class FilterMenu(Gtk.Popover):
    """What is not chosen in one click: a list for each thing."""

    def __init__(self, bar: FilterBar):
        super().__init__(css_classes=['filter-menu'])
        self.bar = bar
        self._rows: list[_Option] = []
        self._scales: list[_ScaleBox] = []
        self.tabs = Gtk.ListBox(css_classes=['navigation-sidebar'],
                                width_request=176)
        self._tab_counts: dict[str, Gtk.Label] = {}
        for name, title, _keys in _tabs():
            box = Gtk.Box(spacing=10)
            box.append(Gtk.Image(icon_name=TAB_ICONS[name]))
            box.append(Gtk.Label(label=title, xalign=0, hexpand=True))
            count = Gtk.Label(css_classes=['accent', 'numeric', 'caption'])
            box.append(count)
            row = Gtk.ListBoxRow(child=box)
            row.name = name
            self.tabs.append(row)
            self._tab_counts[name] = count
        self.tabs.connect('row-selected', lambda _l, _r: self._fill())

        self.search = Gtk.SearchEntry(placeholder_text=_('Search'),
                                      margin_start=8, margin_end=8,
                                      margin_top=8, margin_bottom=2)
        self.search.connect('search-changed', lambda _e: self._sift())
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['navigation-sidebar'])
        self.list.connect('row-activated', self._on_row)
        self.list.set_filter_func(lambda row: fold(
            self.search.get_text().strip()) in fold(row.name))
        self.list.set_header_func(self._header)
        nothing = Gtk.Label(label=_('No result'), margin_top=24,
                            css_classes=['dim-label'])
        self.list.set_placeholder(nothing)
        self.scroll = Gtk.ScrolledWindow(
            child=self.list, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.around = Adw.ToggleGroup(homogeneous=True, margin_start=8,
                                      margin_end=8, margin_top=4,
                                      margin_bottom=8)
        for km in mf.RADII:
            self.around.add(Adw.Toggle(
                name=str(km), label=_('%d km') % km if km else _('Town')))
        self.around.set_tooltip_text(_('Around the places chosen'))
        self.around.connect('notify::active-name', self._on_radius)
        lists = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        # The places, when the maps may be loaded.
        self.map_place = Adw.Bin(visible=False)
        for widget in (self.map_place, self.search, self.scroll,
                       self.around):
            lists.append(widget)
        self.exposure = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                spacing=8, margin_top=10, margin_bottom=8,
                                margin_start=12, margin_end=12)
        self.stack = Gtk.Stack(hexpand=True, hhomogeneous=True)
        self.stack.add_named(lists, 'lists')
        self.stack.add_named(self.exposure, EXPOSURE)
        box = Gtk.Box(width_request=600, height_request=460)
        box.append(self.tabs)
        box.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
        box.append(self.stack)
        self.set_child(box)
        self.connect('map', lambda _p: self._fill())
        self.tabs.select_row(self.tabs.get_row_at_index(0))

    @property
    def filters(self) -> Filters:
        return self.bar.filters

    @property
    def tab(self) -> str:
        row = self.tabs.get_selected_row()
        return row.name if row is not None else ''

    def open_tab(self, name: str) -> None:
        index = [tab for tab, _title, _keys in _tabs()].index(name)
        self.tabs.select_row(self.tabs.get_row_at_index(index))

    def reload(self) -> None:
        """The media changed."""
        if self.get_mapped():
            self._fill()

    def _fill(self) -> None:
        """What the tab offers now: only what some media have, the most
        frequent first."""
        if not self.get_mapped():
            return
        if self.tab == EXPOSURE:
            self._fill_exposure()
            return
        keys = next(k for name, _title, k in _tabs() if name == self.tab)
        self.bar.pictures.forget()
        rows = []
        for key in keys:
            counts = self.filters.counts(self.bar.media, key)
            chosen = self.filters.chosen.get(key, set())
            examples = self._examples() if key == mf.CATEGORY else {}
            options = [_Option(key, value, self.bar.name_of(key, value),
                               self._group(key, value),
                               self._picture(key, value, examples))
                       for value in {*counts, *chosen}
                       if key != mf.LENS or value != mf.NOTHING]
            options.sort(key=lambda o: (-counts[o.value], fold(o.name)))
            if key == mf.PLACE:         # the most seen country first
                weight: dict[str, int] = {}
                for one in options:
                    weight[one.group] = weight.get(one.group, 0) + \
                        counts[one.value]
                options.sort(key=lambda o: (o.group == '', -weight[o.group],
                                            fold(o.group)))
            # "No category", "Nobody"… always last.
            options.sort(key=lambda o: o.value == mf.NOTHING)
            rows += options
        self._rows = rows
        self.list.remove_all()
        for row in rows:
            self.list.append(row)
        self.search.set_text('')
        self.search.set_visible(len(rows) > SEARCHED)
        self.scroll.get_vadjustment().set_value(0)
        self._fill_map()
        self.stack.set_visible_child_name('lists')
        self.show_chosen()

    def _examples(self) -> dict[str, Media]:
        """The best photo of each category, to recognise it."""
        found: dict[str, Media] = {}
        for one in self.bar.media:
            if one.kind == AUDIO or one.veiled or one.rating == REJECTED \
                    or not self.filters.matches(one, mf.CATEGORY):
                continue
            best = found.get(one.category)
            if best is None or one.rating > best.rating:
                found[one.category] = one
        return found

    def _picture(self, key: str, value,
                 examples: dict[str, Media]) -> Gtk.Widget | None:
        pictures = self.bar.pictures
        if key == mf.PEOPLE and value != mf.NOTHING:
            avatar = Adw.Avatar(size=PICTURE, show_initials=True,
                                text=self.bar.name_of(key, value))
            pictures.portrait(value, avatar)
            return avatar
        if key == mf.CATEGORY and value in examples:
            thumb = PhotoThumb(PhotoPile.SIDE,
                               ratio=photo_ratio(examples[value]),
                               widest=PhotoPile.WIDEST)
            pictures.photo(examples[value], thumb)
            return PhotoPile(thumb)
        icon = {mf.PEOPLE: 'avatar-default-symbolic',
                mf.CATEGORY: 'carnet-tag-symbolic',
                mf.PLACE: 'mark-location-symbolic',
                mf.CAMERA: gear_icon(self.bar.name_of(key, value)),
                mf.LENS: 'carnet-lens-symbolic',
                mf.UNRATED: 'window-close-symbolic' if value == REJECTED
                else 'non-starred-symbolic',
                mf.UNLABELLED: 'media-record-symbolic',
                mf.VEILED: 'view-conceal-symbolic'}[key]
        big = key in (mf.PEOPLE, mf.CATEGORY)
        without = value == mf.NOTHING and key not in (
            mf.CAMERA, mf.CATEGORY)
        return (BarredIcon if without else Gtk.Image)(
            icon_name=icon, pixel_size=20 if big else 16,
            css_classes=['filter-icon', *(['filter-thumb'] if big else []),
                         *(['round'] if key == mf.PEOPLE else [])],
            width_request=PICTURE if big else 20,
            margin_end=PhotoPile.WIDTH - PICTURE
            if key == mf.CATEGORY else 0,
            height_request=PICTURE if big else 20)

    def _fill_map(self) -> None:
        shown = self.tab == 'place' and self.bar.pictures.maps()
        places = [(row.value, row.name, self.filters.centres[row.value],
                   counted) for row, counted in self._counted()
                  if row.value in self.filters.centres] if shown else []
        self.map_place.set_visible(bool(places))
        if not places:
            return
        if self.map_place.get_child() is None:
            self.map_place.set_child(FilterMap(self._on_bubble))
        self.map_place.get_child().fill(places)

    def _counted(self) -> list[tuple[_Option, int]]:
        counts = {key: self.filters.counts(self.bar.media, key)
                  for key in {row.key for row in self._rows}}
        return [(row, counts[row.key][row.value]) for row in self._rows]

    def _on_bubble(self, place: str) -> None:
        self.filters.toggle(mf.PLACE, place)
        self.bar.changed()

    def _group(self, key: str, value) -> str:
        if key == mf.PLACE:
            town, _comma, country = self.bar.name_of(
                key, value).rpartition(', ')
            return country if town else ''
        return {mf.CAMERA: _('Camera'), mf.LENS: _('Lens')}.get(key, '')

    @staticmethod
    def _header(row: _Option, before: _Option | None) -> None:
        group = row.group
        if row.value == mf.NOTHING and \
                row.key not in (mf.UNLABELLED, mf.CAMERA) and \
                before is not None and before.key == row.key:
            row.set_header(Gtk.Separator(       # "No category", "Nobody"…
                css_classes=['filter-without']))
        elif not group or (before is not None and before.group == group):
            row.set_header(None)
        else:
            row.set_header(Gtk.Label(
                label=group, xalign=0,
                css_classes=['heading', 'filter-part',
                             *(['after'] if before is not None else [])]
                if row.key in (mf.CAMERA, mf.LENS) else
                ['dim-label', 'caption-heading', 'filter-group-name']))

    def _fill_exposure(self) -> None:
        clear_box(self.exposure)
        self._scales = []
        every = [stops for stops in self.filters.stops.values()]
        for scale in mf.SCALES:
            bars = mf.bars_of(scale, mf.Counter(
                stops[scale.name] for stops in every
                if scale.name in stops))
            if bars:
                self._scales.append(_ScaleBox(scale, bars, self._on_stop))
                self.exposure.append(self._scales[-1])
        reading = self.bar.reading()
        if reading or not self._scales:
            self.exposure.append(Gtk.Label(
                label=_('Reading the photos…') if reading
                else _('No photo says how it was taken'),
                wrap=True, vexpand=not self._scales,
                css_classes=['dim-label', 'caption']))
        self.stack.set_visible_child_name(EXPOSURE)
        self.show_chosen()

    def show_chosen(self) -> None:
        """What is chosen, and how many each thing would show."""
        filters = self.filters
        for name, _title, keys in _tabs():
            count = len(filters.ranges) if name == EXPOSURE else sum(
                len(filters.chosen.get(key, ())) for key in keys)
            self._tab_counts[name].set_label(str(count) if count else '')
        if not self.get_mapped():
            return
        if self.tab == EXPOSURE:
            for box in self._scales:
                box.show(filters.stop_counts(self.bar.media, box.scale),
                         filters.ranges.get(box.scale.name))
            return
        for row, count in self._counted():
            row.show(row.value in filters.chosen.get(row.key, ()), count)
        if self.map_place.get_visible():
            self.map_place.get_child().show_chosen(
                filters.chosen.get(mf.PLACE, set()), filters.radius)
        self.around.set_visible(self.tab == 'place' and any(
            place in filters.centres
            for place in filters.chosen.get(mf.PLACE, ())))
        if self.around.get_active_name() != str(filters.radius):
            self.around.set_active_name(str(filters.radius))

    def _sift(self) -> None:
        self.list.invalidate_filter()
        self.list.invalidate_headers()

    def _on_row(self, _list, row: _Option) -> None:
        self.filters.toggle(row.key, row.value)
        self.bar.changed()

    def _on_stop(self, scale: Scale, bar: tuple[int, int]) -> None:
        self.filters.set_range(scale.name, mf.click(
            self.filters.ranges.get(scale.name), bar))
        self.bar.changed()

    def _on_radius(self, group: Adw.ToggleGroup, _param) -> None:
        radius = int(group.get_active_name() or 0)
        if radius != self.filters.radius and mf.PLACE in self.filters.chosen:
            self.filters.radius = radius
            self.bar.changed()


class SortMenu(Gtk.Popover):
    """The order of the media, and its way."""

    def __init__(self, bar: FilterBar):
        super().__init__(css_classes=['filter-menu'])
        self.bar = bar
        self.list = Gtk.ListBox(css_classes=['navigation-sidebar'],
                                selection_mode=Gtk.SelectionMode.NONE)
        self._checks: dict[str, Gtk.Image] = {}
        for name, title, *_rest in _sorts():
            box = Gtk.Box(spacing=8)
            box.append(Gtk.Label(label=title, xalign=0, hexpand=True))
            self._checks[name] = Gtk.Image(
                icon_name='object-select-symbolic', css_classes=['accent'])
            box.append(self._checks[name])
            row = Gtk.ListBoxRow(child=box)
            row.name = name
            self.list.append(row)
        self.list.connect('row-activated', lambda _l, row: bar.set_sort(
            row.name, row.name in mf.BEST_FIRST))
        self.way = Adw.ToggleGroup(homogeneous=True, margin_start=8,
                                   margin_end=8, margin_top=4,
                                   margin_bottom=8)
        self._ways = [Adw.Toggle(name=name) for name in ('up', 'down')]
        for toggle in self._ways:
            self.way.add(toggle)
        self.way.connect('notify::active-name', self._on_way)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                      width_request=250)
        box.append(self.list)
        box.append(self.way)
        self.set_child(box)
        self.show_chosen()

    def show_chosen(self) -> None:
        for name, check in self._checks.items():
            check.set_opacity(1 if name == self.bar.sort else 0)
        *_names, up, down = next(s for s in _sorts()
                                 if s[0] == self.bar.sort)
        for toggle, label in zip(self._ways, (up, down)):
            toggle.set_label(label)
        way = 'down' if self.bar.backwards else 'up'
        if self.way.get_active_name() != way:
            self.way.set_active_name(way)

    def _on_way(self, group: Adw.ToggleGroup, _param) -> None:
        backwards = group.get_active_name() == 'down'
        if backwards != self.bar.backwards:
            self.bar.set_sort(self.bar.sort, backwards)


class FilterBar(Adw.Bin):
    """`changed` and `sorted` are called when the person chooses."""

    def __init__(self, changed: Callable[[], None],
                 sorted_: Callable[[], None],
                 reading: Callable[[], bool] = lambda: False,
                 pictures: Pictures | None = None,
                 ask: Callable[[str], None] = lambda _t: None):
        """`ask` is given the question typed: whoever has the media
        answers it (`Filters.question`)."""
        super().__init__()
        self.pictures = pictures or Pictures()
        self.filters = Filters()
        self.sort, self.backwards = mf.TAKEN, False
        self.media: list[Media] = []    # of the project, or its day
        self.reading = reading          # are the exposures still read?
        self._changed, self._sorted = changed, sorted_
        self._people: dict[int, str] = {}
        self._learnt = False
        self._names: dict[tuple[str, str], str] = {}

        self.kinds = Adw.ToggleGroup(valign=Gtk.Align.CENTER,
                                     css_classes=['media-kinds'])
        self.kinds.add(Adw.Toggle(name=ALL, label=_('All')))
        for kind, icon, name in (
                (PHOTO, 'camera-photo-symbolic', _('Photos')),
                (VIDEO, 'camera-video-symbolic', _('Videos')),
                (AUDIO, 'audio-x-generic-symbolic', _('Sounds'))):
            self.kinds.add(Adw.Toggle(name=kind, icon_name=icon,
                                      tooltip=name))
        self.kinds.connect('notify::active-name', self._on_kind)

        self.stars: list[Gtk.Button] = []
        stars = Gtk.Box(css_classes=['sorting-row', 'filter-group'])
        for number in range(1, 6):
            button = Gtk.Button(
                icon_name='non-starred-symbolic',
                css_classes=['flat', 'star'], valign=Gtk.Align.CENTER,
                tooltip_text=ngettext('%d star or more', '%d stars or more',
                                      number) % number
                if number < 5 else _('5 stars'))
            button.connect('clicked', lambda _b, n=number: self._on_star(n))
            stars.append(button)
            self.stars.append(button)
        self.dots: dict[str, Gtk.Button] = {}
        dots = Gtk.Box(spacing=3, css_classes=['sorting-row',
                                               'filter-group'])
        for name in LABELS:
            button = Gtk.Button(
                child=Gtk.Box(css_classes=['label-dot', 'label-band',
                                           f'band-{name}'],
                              halign=Gtk.Align.CENTER,
                              valign=Gtk.Align.CENTER),
                css_classes=['flat', 'dot'], valign=Gtk.Align.CENTER,
                tooltip_text=label_name(name))
            button.connect('clicked', lambda _b, n=name: self._on_dot(n))
            dots.append(button)
            self.dots[name] = button

        self.menu = FilterMenu(self)
        inside = Gtk.Box(spacing=6)
        inside.append(Gtk.Image(icon_name='carnet-filter-symbolic'))
        inside.append(Gtk.Label(label=_('Filter')))
        self.badge = Gtk.Label(css_classes=['filter-badge', 'numeric'],
                               valign=Gtk.Align.CENTER, visible=False)
        inside.append(self.badge)
        self.menu_button = Gtk.MenuButton(
            child=inside, popover=self.menu, always_show_arrow=True)
        self._sort_name = Gtk.Label()
        inside = Gtk.Box(spacing=6)
        inside.append(Gtk.Image(icon_name='view-sort-descending-symbolic'))
        inside.append(self._sort_name)
        self.sort_menu = SortMenu(self)
        self.sort_button = Gtk.MenuButton(
            child=inside, popover=self.sort_menu, always_show_arrow=True,
            tooltip_text=_('Sort'))
        self.question = Gtk.Entry(
            width_chars=38, primary_icon_name='edit-find-symbolic',
            placeholder_text=_('Photos of Ana in Agadez, in the evening'))
        self.question.connect('activate', self._on_question, ask)
        self.ask_button = Gtk.MenuButton(
            icon_name='edit-find-symbolic', css_classes=['flat'],
            popover=Gtk.Popover(child=self.question),
            tooltip_text=_('Ask a question'))
        self.right = wrap_box(6, 6)
        for widget in (stars, dots, self.ask_button, self.menu_button,
                       self.sort_button):
            self.right.append(widget)
        # At both ends of the line; on two lines when it is narrow.
        line = wrap_box(12, 6, justify=Adw.JustifyMode.SPREAD,
                        justify_last_line=True)
        line.append(self.kinds)
        line.append(self.right)
        self.set_child(line)

        self.chips = wrap_box(6, 6, visible=False)
        self.show_chosen()

    # -- the media --------------------------------------------------------

    def learn(self, media: list[Media], people: dict[int, str],
              exposures: dict[str, dict[str, float]]) -> None:
        """The media of the project, the names of its people (id ->
        name), how the photos were taken."""
        self._people = people
        self._learnt = True
        self._names = {}
        for one in media:
            for key, name in ((mf.PLACE, one.place.strip()),
                              (mf.CAMERA, gear_name(one.camera)),
                              (mf.LENS, gear_name(one.lens))):
                self._names.setdefault((key, fold(name)), name)
        self.filters.learn(media, exposures)
        if mf.PEOPLE in self.filters.chosen:
            self.filters.choose(mf.PEOPLE, self.filters.chosen[mf.PEOPLE]
                                & {*people, mf.NOTHING})
        self.show_chosen()

    def look_at(self, media: list[Media]) -> None:
        """The media filtered now: those of the day."""
        same = [id(one) for one in media] == [id(one) for one in self.media]
        self.media = media
        # A choice leaves the list as it is: its search, what is in view.
        if not same or self.menu.tab == EXPOSURE and self._learnt:
            self.menu.reload()
        self._learnt = False

    def name_of(self, key: str, value) -> str:
        if key == mf.CATEGORY:
            return category_label(value) if value else _('No category')
        if key == mf.PEOPLE:
            return self._people.get(value, '?') if value else _('Nobody')
        if key == mf.UNRATED:
            return _('Rejected') if value == REJECTED else _('Not rated')
        if key == mf.UNLABELLED:
            return _('No label')
        if key == mf.VEILED:
            return _('Hidden')
        return self._names.get((key, value), value) if value else (
            _('No place') if key == mf.PLACE else _('Unknown camera'))

    # -- choosing ---------------------------------------------------------

    def changed(self) -> None:
        self.show_chosen()
        self._changed()

    def clear(self) -> None:
        self.filters.clear()
        self.question.set_text('')
        self.changed()

    def _on_question(self, entry: Gtk.Entry,
                     ask: Callable[[str], None]) -> None:
        self.ask_button.popdown()
        ask(entry.get_text().strip())

    def _forget_question(self) -> None:
        self.filters.question, self.filters.answer = None, set()
        self.question.set_text('')

    def _on_kind(self, group: Adw.ToggleGroup, _param) -> None:
        name = group.get_active_name()
        kind = None if name in (ALL, None) else name
        if kind != self.filters.kind:
            self.filters.kind = kind
            self.changed()

    def _on_star(self, number: int) -> None:
        self.filters.set_rating(0 if number == self.filters.rating
                                else number)
        self.changed()

    def _on_dot(self, name: str) -> None:
        self.filters.set_label('' if name == self.filters.label else name)
        self.changed()

    def set_sort(self, name: str, backwards: bool) -> None:
        if (name, backwards) == (self.sort, self.backwards):
            return
        self.sort, self.backwards = name, backwards
        self.show_chosen()
        self._sorted()

    # -- what is chosen ---------------------------------------------------

    def show_chosen(self) -> None:
        filters = self.filters
        kind = filters.kind or ALL
        if self.kinds.get_active_name() != kind:
            self.kinds.set_active_name(kind)
        for number, button in enumerate(self.stars, start=1):
            on = number <= filters.rating
            button.set_icon_name('starred-symbolic' if on
                                 else 'non-starred-symbolic')
            (button.add_css_class if on else button.remove_css_class)('on')
        for name, button in self.dots.items():
            (button.add_css_class if name == filters.label
             else button.remove_css_class)('chosen')
        inside = sum(1 for keys in (
            keys for _name, _title, keys in _tabs())
            for key in keys if key in filters.chosen) + len(filters.ranges)
        self.badge.set_label(str(inside))
        self.badge.set_visible(inside > 0)
        self._sort_name.set_label(next(
            short for name, _title, short, _up, _down in _sorts()
            if name == self.sort))
        self.sort_menu.show_chosen()
        self._show_chips()
        self.menu.show_chosen()

    def said(self) -> list[tuple[str, str, Callable[[], None]]]:
        """(text, colour label or '', how to take it away) of each filter
        chosen, but for the kind: its button says it."""
        filters = self.filters
        found: list[tuple[str, str, Callable[[], None]]] = []
        if filters.question:
            found.append((filters.question.text, '', self._forget_question))
        if filters.text:
            found.append((filters.text, '',
                          lambda: setattr(filters, 'text', '')))
        if filters.rating:
            found.append((f'★ {filters.rating}' + (
                '+' if filters.rating < 5 else ''), '',
                lambda: filters.set_rating(0)))
        if filters.label:
            found.append((label_name(filters.label), filters.label,
                          lambda: filters.set_label('')))
        for key in mf.KEYS:
            if key not in filters.chosen:
                continue
            text = some_text(sorted(
                (self.name_of(key, value).partition(', ')[0]
                 if key == mf.PLACE else self.name_of(key, value)
                 for value in filters.chosen[key]), key=fold))
            if key == mf.PLACE and filters.radius:
                text += ' · ' + _('%d km') % filters.radius
            found.append((text, '',
                          lambda k=key: filters.choose(k, set())))
        for scale in mf.SCALES:
            if scale.name in filters.ranges:
                found.append((
                    range_text(scale, filters.ranges[scale.name]), '',
                    lambda s=scale: filters.set_range(s.name, None)))
        return found

    def _show_chips(self) -> None:
        clear_box(self.chips)
        said = self.said()
        for text, colour, take_away in said:
            box = Gtk.Box(spacing=6)
            if colour:
                box.append(Gtk.Box(
                    css_classes=['label-dot', 'label-band',
                                 f'band-{colour}'],
                    valign=Gtk.Align.CENTER))
            box.append(Gtk.Label(label=text, max_width_chars=40,
                                 ellipsize=Pango.EllipsizeMode.END))
            box.append(Gtk.Image(icon_name='window-close-symbolic',
                                 pixel_size=12))
            chip = Gtk.Button(child=box, css_classes=['filter-chip'],
                              tooltip_text=_('Remove this filter'))
            chip.connect('clicked', self._on_chip, take_away)
            self.chips.append(chip)
            question = self.filters.question
            if take_away == self._forget_question and (
                    question.parts != [f'“{question.rest}”']):
                # What was understood of it.
                self.chips.append(Gtk.Label(
                    label=' · '.join(question.parts),
                    max_width_chars=60, ellipsize=Pango.EllipsizeMode.END,
                    css_classes=['dim-label', 'caption']))
        if said:
            clear = Gtk.Button(label=_('Clear'), css_classes=[
                'flat', 'filter-clear'],
                tooltip_text=_('Clear the filters'))
            clear.connect('clicked', lambda _b: self._later(self.clear))
            self.chips.append(clear)
        self.chips.set_visible(bool(said))

    def _on_chip(self, _button, take_away: Callable[[], None]) -> None:
        take_away()
        self._later(self.changed)

    @staticmethod
    def _later(work: Callable[[], None]) -> None:
        """Not while the button that goes away is still clicked."""
        GLib.idle_add(lambda: (work(), GLib.SOURCE_REMOVE)[1])
