# map_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Map tab: located photos, pins and GPS tracks of the reportage.

Map tiles come from OpenStreetMap (and are kept in a cache): looking at a
place tells their servers which area is looked at. They can be switched
off in the preferences (Privacy); the photos, pins and tracks stay.
GPS tracks (GPX) are kept as files of the project (a "GPS Tracks"
folder), so they travel with it; photos without position can be located
with them (see `geo`).
"""

from __future__ import annotations

import math
import sys
import tempfile
from collections.abc import Callable, Iterable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

import gi

gi.require_version('Shumate', '1.0')

from gi.repository import (Adw, Gdk, GLib, Gtk,  # noqa: E402
                           Pango, Shumate)

from . import exif, geo, roles  # noqa: E402
from .gear import gear_name  # noqa: E402
from .dates import format_date, format_day, upper_first  # noqa: E402
from .db import AUDIO, PHOTO, TRACK, Pin  # noqa: E402
from .files_store import add_file  # noqa: E402
from .geonames import distance_km  # noqa: E402
from .route_panel import PANEL_WIDTH, RoutePanel  # noqa: E402
from .route_panel import best_of, count_text  # noqa: E402
from .stops import NEAR_KM, Stop, find_stops  # noqa: E402
from .places import country_names  # noqa: E402
from .widgets import (PhotoThumb, RecordDialog, clear_box,  # noqa: E402
                      heading, photo_ratio, plain_row,
                      section_separators, sectioned_model, veil,
                      wrap_box)

USER_AGENT = 'Carnet/0.1 (GNOME; reportage notebook)'
TRACK_COLOURS = ('#e01b24', '#3584e4', '#2ec27e', '#e66100', '#9141ac')
PRINT = 60              # px between the media shown apart, every day at once
SETTLED = 120           # ms after the map moved, before drawing the media
PLACE_SPAN = 0.25       # degrees shown around a place known by its name


_source = None


def osm_source() -> Shumate.MapSource:
    """The same for all the small maps: its tiles are kept."""
    global _source
    if _source is None:
        Shumate.set_user_agent(USER_AGENT)
        _source = Shumate.MapSourceRegistry.new_with_defaults().get_by_id(
            Shumate.MAP_SOURCE_OSM_MAPNIK)
    return _source


class SmallMap(Gtk.Overlay):
    """Where media were taken, at a glance (the panel of Media). It
    stays still, so that the panel scrolls over it: a click is for
    `opened`. Nothing is asked of the network before it is seen."""

    __gtype_name__ = 'CarnetSmallMap'

    def __init__(self, places: Iterable[tuple[float, float]],
                 opened: Callable[[], None]):
        super().__init__(overflow=Gtk.Overflow.HIDDEN, height_request=150,
                         tooltip_text=_('Show on the map'),
                         css_classes=['small-map'])
        # Media taken at the same spot (10 m): one mark.
        self.places = list(dict.fromkeys(
            (round(lat, 4), round(lon, 4)) for lat, lon in places))
        self.map: Shumate.SimpleMap | None = None
        self.set_cursor_from_name('pointer')
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect('released', lambda *_a: opened())
        self.add_controller(click)
        self.connect('map', lambda _w: self._fill())

    def _fill(self) -> None:
        if self.map is not None:
            return
        self.map = Shumate.SimpleMap(show_zoom_buttons=False,
                                     can_target=False, can_focus=False)
        self.map.get_scale().set_visible(False)
        self.map.get_compass().set_visible(False)
        self.map.get_license().set_visible(False)   # too long for here
        self.map.set_map_source(osm_source())
        viewport = self.map.get_viewport()
        layer = Shumate.MarkerLayer.new(viewport)
        for lat, lon in self.places:
            marker = Shumate.Marker(child=Gtk.Box(
                css_classes=['small-map-mark']))
            marker.set_location(lat, lon)
            layer.add_marker(marker)
        self.map.add_overlay_layer(layer)
        self.set_child(self.map)
        self.add_overlay(Gtk.Label(
            label='© OpenStreetMap', can_target=False, halign=Gtk.Align.END,
            valign=Gtk.Align.END, css_classes=['small-map-source']))
        GLib.idle_add(self._centre)

    def _centre(self) -> bool:
        box = geo.bounds(self.places)
        if box is not None:
            self.map.get_viewport().set_zoom_level(
                13 if len(self.places) == 1 else geo.zoom_for(
                    box, max(200, self.get_width()),
                    max(120, self.get_height())))
            self.map.get_map().center_on((box[0] + box[2]) / 2,
                                         (box[1] + box[3]) / 2)
        return GLib.SOURCE_REMOVE


class MapPage(Gtk.Box):
    """The Maps tab: the route of a day (`RoutePanel`) beside the map,
    or the media of every day.

    `pick`: the map alone, a click gives its position to
    `pick(lat, lon)` (placing media by hand, `PlaceDialog`).
    """

    def __init__(self, window,
                 pick: Callable[[float, float], None] | None = None,
                 **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL
                         if pick else Gtk.Orientation.HORIZONTAL,
                         **kwargs)
        self.window = window
        self.pick = pick
        self.focus: tuple[float, float, float] | None = None
        self.day: str | None = None     # only the media of that day
        # The day the Dashboard shows: the one shown again after them all.
        self.its_day = date.today().isoformat()
        self._adding = False
        self._fitted = False
        self._stale = False             # changed while it was hidden
        self._tracks: list[tuple[object, geo.Track]] = []
        self._photo_items: list = []
        self._pins: list[Pin] = []
        self.stops: list[Stop] = []
        self.singles: list = []         # media taken alone somewhere
        self.waiting = 0                # media without a position
        self.on_track = False           # a track could place them
        Shumate.set_user_agent(USER_AGENT)

        self.map = Shumate.SimpleMap(hexpand=True, vexpand=True)
        self._source = Shumate.MapSourceRegistry.new_with_defaults() \
            .get_by_id(Shumate.MAP_SOURCE_OSM_MAPNIK)
        self.viewport = self.map.get_viewport()
        self.photo_layer = Shumate.MarkerLayer.new(self.viewport)
        self.pin_layer = Shumate.MarkerLayer.new(self.viewport)
        self._path_layers: list = []
        # What the photos' thumbnails listen to, let go at each filling
        # (else every refresh adds to the media's handlers, for good).
        self._texture_handlers: list = []
        # Tracks read once: path -> (size and time of the file, track),
        # (path, its size and time, day) -> the part of that day.
        self._gpx: dict[str, tuple] = {}
        self._gpx_days: dict[tuple, dict[str, geo.Track]] = {}
        # (path, its size and time, day) -> the line drawn.
        self._lines: dict[tuple, list] = {}
        # What is drawn: (how, uuids) -> its mark on the map.
        self._marks: dict[tuple, Shumate.Marker] = {}
        self._settling = 0
        for moved in ('zoom-level', 'latitude', 'longitude'):
            self.viewport.connect(f'notify::{moved}',
                                  lambda *_a: self._on_moved())
        self.map.add_overlay_layer(self.photo_layer)
        self.map.add_overlay_layer(self.pin_layer)
        click = Gtk.GestureClick()
        click.connect('released', self._on_map_click)
        self.map.get_map().add_controller(click)
        self.offline = Adw.Banner(
            title=_('Map tiles are switched off (Preferences › Safety)'))
        self.lists = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                             spacing=12)
        self.connect('map', lambda _w: self._on_shown())

        def button(icon: str, label: str, tip: str = '',
                   toggle: bool = False) -> Gtk.Button:
            kind = Gtk.ToggleButton if toggle else Gtk.Button
            return kind(child=Adw.ButtonContent(icon_name=icon, label=label),
                        tooltip_text=tip or None)

        self.locate = button(
            'find-location-symbolic', _('Locate…'), tip=_(
                'Place the photos, videos and sounds recorded without GPS, '
                'with the tracks of the phone, and write their position '
                'into the files'))
        if pick is not None:
            self.panel = None
            self.choice_layer = Shumate.MarkerLayer.new(self.viewport)
            self.map.add_overlay_layer(self.choice_layer)
            self.map.get_map().set_cursor_from_name('crosshair')
            self.append(self.offline)
            self.append(self.map)
            self.refresh()
            return
        self.add_css_class('maps-page')
        self.set_spacing(24)
        self.locate.connect('clicked', lambda _b: self._locate_dialog())
        self.add_pin = button('mark-location-symbolic', _('Add a pin'),
                              _('Add a pin, then click on the map'), True)
        self.add_pin.connect('toggled', self._on_add_toggled)
        import_track = button('document-open-symbolic',
                              _('Import a track…'))
        import_track.connect('clicked', lambda _b: self.choose_gpx())
        self.days = Adw.ToggleGroup()
        self.days.add(Adw.Toggle(name='one', label=_('One day')))
        self.days.add(Adw.Toggle(name='all', label=_('Whole reportage')))
        self.days.set_active_name('all')
        self.days.connect('notify::active-name', lambda *_a: self.set_day(
            self.its_day if self.days.get_active_name() == 'one' else None))
        self.lists.set_size_request(320, -1)
        for side in ('top', 'bottom', 'start', 'end'):
            self.lists.set_property(f'margin-{side}', 12)
        kept = Gtk.MenuButton(
            child=Adw.ButtonContent(icon_name='view-list-symbolic',
                                    label=_('Pins and tracks')),
            popover=Gtk.Popover(child=Gtk.ScrolledWindow(
                child=self.lists, propagate_natural_height=True,
                propagate_natural_width=True, max_content_height=460,
                hscrollbar_policy=Gtk.PolicyType.NEVER)))
        self._kept = kept
        bar = wrap_box(6, 6)
        for widget in (self.days, self.locate, self.add_pin, import_track,
                       kept):
            bar.append(widget)
        self.panel = RoutePanel(self)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       css_classes=['card'], overflow=Gtk.Overflow.HIDDEN,
                       vexpand=True)
        card.append(self.offline)
        card.append(self.map)
        self.side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=12, hexpand=True)
        self.side.append(bar)
        self.side.append(card)
        self.append(self.panel)
        self.append(self.side)
        self.refresh()

    def set_narrow(self, narrow: bool) -> None:
        """In a narrow window, the map above the route."""
        self.set_orientation(Gtk.Orientation.VERTICAL if narrow
                             else Gtk.Orientation.HORIZONTAL)
        self.set_spacing(12 if narrow else 24)
        self.reorder_child_after(self.panel, self.side if narrow else None)
        self.panel.set_size_request(-1 if narrow else PANEL_WIDTH, -1)

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    # -- content --------------------------------------------------------

    def refresh(self) -> None:
        """What it shows changed; hidden, it is filled once shown."""
        if self.get_mapped() or self.pick is not None:
            self._fill()
        else:
            self._stale = True

    def _on_shown(self) -> None:
        if self._stale:
            self._fill()
        self._fit_once()

    def _fill(self) -> None:
        self._stale = False
        online = self.db.get_setting('map_tiles', '1') == '1'
        self.map.set_map_source(self._source if online else None)
        # Without tiles, the media and the tracks are still in place.
        self.viewport.set_reference_map_source(self._source)
        self.offline.set_revealed(not online)
        self._fill_pins()               # they name the stops
        self._fill_photos()
        self._fill_tracks()
        # Those the map cannot show: else its count passes for all the
        # media of the day.
        self.waiting = sum(1 for item in self.window.media._items
                           if item.raw is None
                           and (self.day is None
                                or item.media.day == self.day)
                           and (item.media.latitude is None
                                or item.media.longitude is None))
        self.on_track = bool(self._stored_tracks())
        self.locate.set_sensitive(self.on_track)
        self._fill_lists()
        if self.panel is not None:
            self.panel.fill()

    def _fill_photos(self) -> None:
        """Every located media (photos, videos, sounds)."""
        self.photo_layer.remove_all()
        self._marks = {}
        self._release_textures()
        self._photo_items = [
            item for item in self.window.media._items
            if item.raw is None         # a RAW+JPEG photo: once
            and item.media.latitude is not None
            and item.media.longitude is not None
            and (self.day is None or item.media.day == self.day)]
        self.stops, self.singles = find_stops(self._photo_items)
        self._draw_media()

    def _on_moved(self) -> None:
        if not self._settling:
            self._settling = GLib.timeout_add(SETTLED, self._on_settled)

    def _on_settled(self) -> bool:
        self._settling = 0
        if self.get_mapped():
            self._draw_media()
        return GLib.SOURCE_REMOVE

    def _draw_media(self) -> None:
        """A thumbnail for a media taken alone somewhere, one for all
        those of a stop. Every day at once, one for all those that would
        cover one another, and only where the map is looked at: with
        hundreds of them, the map would no longer follow the mouse."""
        stops, singles = self.stops, self.singles
        zoom = round(self.viewport.get_zoom_level())
        centre = self.viewport.get_latitude(), self.viewport.get_longitude()
        pixel = geo.km_per_pixel(centre[0], zoom)
        if self.day is None:
            stops, singles = find_stops(self._photo_items,
                                        max(NEAR_KM, PRINT * pixel))
        # As far again as what is seen, on each side.
        high = max(300, self.map.get_height()) * pixel * 1.5 / 111
        wide = max(400, self.map.get_width()) * pixel * 1.5 / 111 \
            / max(0.01, math.cos(math.radians(centre[0])))

        def seen(lat: float, lon: float) -> bool:
            return self.day is not None or (abs(lat - centre[0]) < high
                                            and abs(lon - centre[1]) < wide)

        wanted = {}
        for item in singles:
            if seen(item.media.latitude, item.media.longitude):
                wanted[0, item.media.uuid] = (self._single_mark, item)
        for number, stop in enumerate(stops, start=1):
            if seen(stop.latitude, stop.longitude):
                wanted[number if self.day else -1, *(
                    i.media.uuid for i in stop.items)] = (
                        self._stop_mark, stop, number)
        for key in [k for k in self._marks if k not in wanted]:
            self.photo_layer.remove_marker(self._marks.pop(key))
        for key, (make, what, *rest) in wanted.items():
            if key not in self._marks:
                at = what.media if make == self._single_mark else what
                marker = Shumate.Marker(child=make(what, *rest))
                marker.set_location(at.latitude, at.longitude)
                self.photo_layer.add_marker(marker)
                self._marks[key] = marker

    def _single_mark(self, item) -> Gtk.Widget:
        frame = self.thumb(item, 44)
        if self.pick is None:
            click = Gtk.GestureClick()
            click.connect('released', lambda *_a, uuid=item.media.uuid:
                          self._show_photo(uuid))
            frame.add_controller(click)
        return frame

    def _stop_mark(self, stop: Stop, number: int) -> Gtk.Widget:
        # Of one day, its number on the route; else how many media.
        badge = Gtk.Label(
            label=str(number if self.day else len(stop.items)),
            halign=Gtk.Align.START, valign=Gtk.Align.START,
            css_classes=['numeric', 'route-number' if self.day
                         else 'stop-count'])
        over = Gtk.Overlay(child=self.thumb(best_of(stop.items), 44))
        over.add_overlay(badge)
        if self.pick is not None:
            return over
        button = Gtk.MenuButton(
            child=over, css_classes=['flat', 'map-stop'],
            tooltip_text=self.stop_text(stop))
        button.set_create_popup_func(
            lambda b: b.set_popover(self._stop_popover(stop)))
        if self.named(stop):            # above its pin, not under it
            button.set_margin_bottom(96)
        return button

    def thumb(self, item, size: int) -> Gtk.Widget:
        """A media as a small print, its picture as soon as it is there."""
        if item.media.kind == AUDIO:
            picture = Gtk.Image(icon_name='audio-input-microphone-symbolic',
                                width_request=size, height_request=size)
        else:
            picture = PhotoThumb(size, item.texture,
                                 photo_ratio(item.media), size * 2)
            veil(picture, item.media.veiled)
            self._texture_handlers.append((item, item.connect(
                'notify::texture', lambda i, _p, pic=picture:
                pic.set_paintable(i.texture))))
            self.window.media.loader.request(item)
        frame = Gtk.Box(css_classes=['map-photo'], halign=Gtk.Align.CENTER,
                        valign=Gtk.Align.CENTER,
                        overflow=Gtk.Overflow.HIDDEN,
                        tooltip_text=Path(item.media.rel_path).name)
        frame.append(picture)
        return frame

    def thumb_button(self, item, size: int) -> Gtk.Button:
        """The same, opening the media in Media."""
        button = Gtk.Button(child=self.thumb(item, size),
                            valign=Gtk.Align.CENTER,
                            css_classes=['flat', 'route-photo'])
        button.connect('clicked', lambda _b, uuid=item.media.uuid:
                       self._show_photo(uuid))
        return button

    def stop_name(self, stop: Stop) -> str:
        """The pin beside it, else the place its media are at."""
        near = [(distance_km(stop.latitude, stop.longitude, pin.latitude,
                             pin.longitude), pin.title)
                for pin in self._pins if pin.title]
        found = min(near, default=(1.0, ''))
        if found[0] <= NEAR_KM:
            return found[1]
        return stop.place.split(',')[0] or _('Unnamed place')

    def named(self, stop: Stop) -> bool:
        """Whether a pin names it."""
        return any(pin.title and distance_km(
            stop.latitude, stop.longitude, pin.latitude,
            pin.longitude) <= NEAR_KM for pin in self._pins)

    def name_stop(self, stop: Stop) -> None:
        """Name a stop: a pin put there."""
        PinDialog(Pin(None, self.project.id, stop.latitude,
                      stop.longitude), self._save_pin,
                  None).present(self.get_root())

    def stop_text(self, stop: Stop) -> str:
        return self.stop_name(stop) + ' · ' + count_text(stop.items)

    def _stop_popover(self, stop: Stop) -> Gtk.Popover:
        """All the media of a stop, each a way to Media."""
        wrap = wrap_box(6, 6)
        wrap.set_natural_line_length(330)
        for item in stop.items:
            wrap.append(self.thumb_button(item, 64))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=8, margin_bottom=8, margin_start=8,
                      margin_end=8)
        box.append(Gtk.Label(label=self.stop_text(stop), xalign=0,
                             wrap=True, css_classes=['heading']))
        box.append(Gtk.ScrolledWindow(
            child=wrap, propagate_natural_height=True, width_request=330,
            max_content_height=320, hscrollbar_policy=Gtk.PolicyType.NEVER))
        return Gtk.Popover(child=box)

    def _release_textures(self) -> None:
        for item, handler in self._texture_handlers:
            if item.handler_is_connected(handler):
                item.disconnect(handler)
        self._texture_handlers = []

    def _track(self, path: Path, day: str | None) -> geo.Track | None:
        """A GPX file's track (the part of `day`, if given), read again
        only once the file changed. None if it is no track."""
        try:
            stat = path.stat()
        except OSError:
            return None
        key = str(path)
        signature = (stat.st_size, stat.st_mtime_ns)
        known = self._gpx.get(key)
        if known is None or known[0] != signature:
            try:
                track = geo.read_gpx(path)
            except ValueError:
                track = None
            known = self._gpx[key] = (signature, track)
            self._gpx_days = {k: v for k, v in self._gpx_days.items()
                              if k[0] != key}
        track = known[1]
        if track is None or day is None:
            return track
        parts = self._gpx_days.get((key, signature))
        if parts is None:           # the days where the points are, once
            zones: dict = {}
            parts = self._gpx_days[key, signature] = {}
            for point in track.points:
                parts.setdefault(
                    geo.local_day(*point, zones, self._country_at),
                    geo.Track(track.name, [], track.waypoints)
                ).points.append(point)
        return parts.get(day) or geo.Track(track.name, [], track.waypoints)

    def _line(self, path: Path, track: geo.Track) -> list:
        """What is drawn of a track: finer when a day is looked at."""
        key = (str(path), self.day, len(track.points), track.start)
        if key not in self._lines:
            self._lines[key] = geo.simplified(
                [(p[1], p[2]) for p in track.points], 4 if self.day else 15)
        return self._lines[key]

    def _fill_pins(self) -> None:
        self.pin_layer.remove_all()
        self._pins = self.db.pins(self.project.id)
        for pin in self._pins:
            key, _label, icon = pin_category(pin.category)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                          css_classes=['map-pin', f'pin-{key}'])
            box.append(Gtk.Image(icon_name=icon, pixel_size=28))
            if pin.title:
                box.append(Gtk.Label(label=pin.title,
                                     css_classes=['map-pin-label'],
                                     ellipsize=Pango.EllipsizeMode.END,
                                     max_width_chars=22))
            if self.pick is None:
                click = Gtk.GestureClick()
                click.connect('released',
                              lambda *_a, p=pin: self._edit_pin(p))
                box.add_controller(click)
            marker = Shumate.Marker(child=box)
            marker.set_location(pin.latitude, pin.longitude)
            self.pin_layer.add_marker(marker)

    def _fill_tracks(self) -> None:
        for layer in self._path_layers:
            self.map.remove_overlay_layer(layer)
        self._path_layers = []
        self._tracks = []
        tracks = roles.folder_ids(self.db, self.project.id, roles.GPS)
        for stored in self.db.files(self.project.id):
            if stored.folder_id not in tracks and \
                    not stored.name.lower().endswith('.gpx'):
                continue
            path = self.db.stored_path(stored)
            if path is None or not path.is_file():
                continue
            track = self._track(path, self.day)
            if track is None or not track.points:
                continue
            colour = Gdk.RGBA()
            colour.parse(TRACK_COLOURS[len(self._tracks)
                                       % len(TRACK_COLOURS)])
            layer = Shumate.PathLayer.new(self.viewport)
            layer.set_stroke_color(colour)
            layer.set_stroke_width(4)
            for lat, lon in self._line(path, track):
                layer.add_node(Shumate.Coordinate.new_full(lat, lon))
            self.map.insert_overlay_layer_behind(layer, self.photo_layer)
            self._path_layers.append(layer)
            self._tracks.append((stored, track))

    def set_day(self, day: str | None) -> None:
        """Show only the media (and track) of a day, and go there (a day
        without any: to the area of the reportage); None: every day."""
        if day is not None:
            self.its_day = day
        if day == self.day:
            return
        self.day = day
        if self.panel is not None:
            self.days.set_active_name('one' if day else 'all')
        self.refresh()
        self._fit_again()

    def follow_day(self, day: str) -> None:
        """The Dashboard shows another day: this one too, unless every
        day is shown."""
        if self.day is None:
            self.its_day = day
        else:
            self.set_day(day)

    def day_track(self, day: str) -> list[tuple]:
        """The points of the project's GPS tracks recorded on `day`
        (where they were); the files are read once, until they change."""
        points = []
        for _stored, track in self._stored_tracks(day):
            points += track.points
        return points

    def _fill_lists(self) -> None:
        clear_box(self.lists)
        if not self._pins and not self._tracks:
            self.lists.append(Gtk.Label(
                label=_('No pin and no track'), css_classes=['dim-label']))
        if self._pins:
            self.lists.append(heading(_('Pins')))
            box = Gtk.ListBox(css_classes=['boxed-list'],
                              selection_mode=Gtk.SelectionMode.NONE)
            for pin in self._pins:
                key, label, icon = pin_category(pin.category)
                row = plain_row(pin.title or _('Pin'), ' · '.join(
                    t for t in (label if key else '', pin.notes) if t),
                    activatable=True)
                mark = Gtk.Box(valign=Gtk.Align.CENTER, css_classes=[
                    'map-pin', f'pin-{key}'])
                mark.append(Gtk.Image(icon_name=icon))
                row.add_prefix(mark)
                row.connect('activated', lambda _r, p=pin: self._go_to(
                    p.latitude, p.longitude, 14))
                box.append(row)
            self.lists.append(box)
        if self._tracks:
            self.lists.append(heading(_('GPS Tracks')))
            box = Gtk.ListBox(css_classes=['boxed-list'],
                              selection_mode=Gtk.SelectionMode.NONE)
            for index, (stored, track) in enumerate(self._tracks):
                start = track.start.astimezone()
                subtitle = ngettext('%d point', '%d points',
                                    len(track.points)) % len(track.points)
                subtitle += ' · ' + format_date(start.date())
                row = plain_row(track.name or stored.name, subtitle,
                                activatable=True)
                dot = Gtk.Box(css_classes=['track-dot'],
                              valign=Gtk.Align.CENTER)
                dot.set_name(f'track-{index % len(TRACK_COLOURS)}')
                row.add_prefix(dot)
                row.connect('activated', lambda _r, t=track: self._fit(
                    [(p[1], p[2]) for p in t.points]))
                box.append(row)
            self.lists.append(box)

    # -- view -----------------------------------------------------------

    def _coordinates(self) -> list[tuple[float, float]]:
        found = [(i.media.latitude, i.media.longitude)
                 for i in self._photo_items]
        # Of one day, its media rather than its whole track: hundreds of
        # kilometres on the road would put its stops on one another.
        if self.day is not None and found:
            return found
        for _stored, track in self._tracks:
            found += [(p[1], p[2]) for p in track.points]
        # Of one day, the pins of the others are not what to look at.
        if self.day is None or not found:
            found += [(p.latitude, p.longitude) for p in self._pins]
        return found

    def _area(self) -> list[tuple[float, float]]:
        """Where to look: what the map shows, else (a day without a
        position) all that the reportage has, else its first place known
        to GeoNames. Empty: nowhere, the map shows the world."""
        found = self._coordinates()
        if found:
            return found
        found = [(i.media.latitude, i.media.longitude)
                 for i in self.window.media._items
                 if i.media.latitude is not None
                 and i.media.longitude is not None]
        for _stored, track in self._stored_tracks():
            found += [(p[1], p[2]) for p in track.points]
        if found:
            return found
        dashboard = getattr(self.window, 'dashboard', None)
        place = dashboard.first_place() if dashboard is not None else None
        if place is None:
            return []
        lat, lon = place[0], place[1]
        return [(lat - PLACE_SPAN, lon - PLACE_SPAN),
                (lat + PLACE_SPAN, lon + PLACE_SPAN)]

    def _fit_again(self) -> None:
        """Something else to look at; hidden, once it is shown."""
        self._fitted = self.get_mapped()
        if self._fitted:
            self._fit(self._area())

    def _fit_once(self) -> None:
        if not self._fitted:
            self._fitted = True
            GLib.idle_add(self._fit_later)

    def _fit_later(self) -> bool:
        if self.focus is not None:
            self._go_to(*self.focus)
        else:
            self._fit(self._area())
        return GLib.SOURCE_REMOVE

    def _fit(self, coordinates: list[tuple[float, float]]) -> None:
        box = geo.bounds(coordinates)
        if box is None:
            self._go_to(20, 0, 2)
            return
        width = max(400, self.map.get_width())
        height = max(300, self.map.get_height())
        self._go_to((box[0] + box[2]) / 2, (box[1] + box[3]) / 2,
                    geo.zoom_for(box, width, height))

    def _go_to(self, lat: float, lon: float, zoom: float) -> None:
        self.viewport.set_zoom_level(zoom)
        self.map.get_map().center_on(lat, lon)

    def _show_photo(self, uuid: str) -> None:
        self.window.stack.set_visible_child_name('media')
        self.window.media.select_uuid(uuid, on_its_day=True)
        self.window.present()

    def _toast(self, message: str) -> None:
        self.window.toast(message)

    # -- pins -----------------------------------------------------------

    def _on_add_toggled(self, button) -> None:
        self._adding = button.get_active()
        self.map.get_map().set_cursor_from_name(
            'crosshair' if self._adding else None)
        # The click is for the map, also where a photo or a pin is: it
        # opened the photo in Media, or the pin there.
        for layer in (self.photo_layer, self.pin_layer):
            layer.set_can_target(not self._adding)

    def _on_map_click(self, gesture, n_press: int, x: float,
                      y: float) -> None:
        if self.pick is not None:
            lat, lon = self.viewport.widget_coords_to_location(
                self.map.get_map(), x, y)
            self.show_choice(lat, lon)
            self.pick(lat, lon)
            return
        if not self._adding:
            return
        lat, lon = self.viewport.widget_coords_to_location(
            self.map.get_map(), x, y)
        self.add_pin.set_active(False)
        PinDialog(Pin(None, self.project.id, lat, lon), self._save_pin,
                  None).present(self.get_root())

    def show_choice(self, lat: float, lon: float) -> None:
        """Where the media will be placed (picking)."""
        self.choice_layer.remove_all()
        image = Gtk.Image(icon_name='mark-location-symbolic',
                          pixel_size=36, css_classes=['map-choice'])
        marker = Shumate.Marker(child=image)
        marker.set_location(lat, lon)
        self.choice_layer.add_marker(marker)

    def _edit_pin(self, pin: Pin) -> None:
        PinDialog(pin, self._save_pin,
                  self._delete_pin).present(self.get_root())

    def _save_pin(self, pin: Pin) -> None:
        self.db.save_pin(pin)
        self.refresh()

    def _delete_pin(self, pin: Pin) -> None:
        self.db.delete_pin(pin.id)
        self.refresh()
        self._toast(_('Pin removed'))

    # -- tracks ---------------------------------------------------------

    def choose_gpx(self, then: Callable[[], None] | None = None,
                   offer: Callable[[str], None] | None = None) -> None:
        """Ask for a GPX file and import it; `then` once it is in;
        `offer`: see `import_gpx`."""
        tracks = Gtk.FileFilter(name=_('GPS tracks (GPX)'))
        tracks.add_pattern('*.gpx')
        tracks.add_pattern('*.GPX')
        dialog = Gtk.FileDialog(title=_('Import a GPS track'),
                                default_filter=tracks)
        dialog.open(self.get_root() or self.window, None,
                    self._on_gpx_chosen, (then, offer))

    def _on_gpx_chosen(self, dialog, result, after) -> None:
        then, offer = after
        try:
            path = Path(dialog.open_finish(result).get_path())
        except GLib.Error:
            return
        self.import_gpx(path, offer)
        if then is not None:
            then()

    def day_points(self, day: str) -> int:
        """How many points of the tracks were recorded on `day`."""
        return len(self.day_track(day))

    def _country_at(self, latitude: float, longitude: float) -> str:
        dashboard = getattr(self.window, 'dashboard', None)
        return dashboard.country_at(latitude, longitude) \
            if dashboard is not None else ''

    def proposed_offset(self, tracks: list[geo.Track]) -> int:
        """The camera time zone proposed: where the tracks were (the
        camera set to the local time), not this computer's: located back
        home, they are wrong."""
        offset = geo.track_offset_minutes(tracks, self._country_at)
        if offset is None:
            offset = geo.local_offset_minutes(
                self.project.start_date or date.today().isoformat())
        return offset

    def placeable(self, uuids: set[str] | None = None) -> int:
        """How many media without a position (`uuids`: only those) the
        project's tracks would place, in the time zone their camera wrote
        or, without one, the one proposed."""
        tracks = [t for _s, t in self._stored_tracks()]
        items = [i for i in getattr(self.window.media, '_items', [])
                 if uuids is None or i.media.uuid in uuids]
        captured = geo.to_locate(i.media for i in items)
        if not tracks or not captured:
            return 0
        waiting = {uuid for uuid, _when in captured}
        return geo.placeable(
            captured, tracks, self.proposed_offset(tracks),
            offsets=camera_offsets(
                [i for i in items if i.media.uuid in waiting], tracks))

    def offer_locating(self, uuids: set[str] | None = None,
                       message: str = '') -> None:
        """After an import: if the tracks would place media without a
        position (`uuids`: only those), offer it, in a toast whose button
        opens « Locate the media » (where the time zone and the clock are
        checked). Nothing is written without that. `message`: the toast
        to show anyway."""
        count = self.placeable(uuids)
        if not count:
            if message:
                self._toast(message)
            return
        found = ngettext('%d media without a position can be placed on '
                         'the GPS track',
                         '%d media without a position can be placed on '
                         'the GPS track', count) % count
        toast = Adw.Toast(title=f'{message} · {found}' if message
                          else found,
                          button_label=ngettext('Locate %d media',
                                                'Locate %d media', count)
                          % count, timeout=10)
        toast.connect('button-clicked', lambda _t: self.locate_dialog()
                      .present(self.get_root() or self.window))
        self.window.toast_overlay.add_toast(toast)

    def locate_dialog(self, day: str = '') -> 'LocateDialog':
        """The dialog placing the media (`day`: those of that day only)
        with all the project's tracks (not only the day shown on the
        map)."""
        return LocateDialog(self, [t for _s, t in self._stored_tracks()],
                            day)

    def _stored_tracks(self, day: str | None = None
                       ) -> list[tuple[object, geo.Track]]:
        """The project's GPS tracks (files) and what they hold (`day`:
        of that day)."""
        tracks = roles.folder_ids(self.db, self.project.id, roles.GPS)
        found = []
        for stored in self.db.files(self.project.id):
            if stored.folder_id not in tracks and \
                    not stored.name.lower().endswith('.gpx'):
                continue
            path = self.db.stored_path(stored)
            if path is None or not path.is_file():
                continue
            track = self._track(path, day)
            if track is not None:
                found.append((stored, track))
        return found

    def import_gpx(self, path: Path,
                   offer: Callable[[str], None] | None = None) -> None:
        """Add a GPX file to the project's track.

        The project keeps one track, which each import completes: points
        already there are not added again (the same day can be exported
        and imported several times), nor those out of the reportage's
        dates. Its new waypoints become pins. Then the media it can place
        are offered: by a toast or, given what to tell of the import, by
        `offer` (a file refused offers nothing).
        """
        offer = offer or (lambda told: self.offer_locating(message=told))
        try:
            track = geo.read_gpx(path)
        except ValueError as error:
            print(f'carnet: {path}: {error}', file=sys.stderr)
            self._toast(_('This is not a GPS track (GPX)'))
            return
        project = self.project
        stored = self._stored_tracks()
        kept = [(s, t) for s, t in stored if t.merged]
        days = [date.fromisoformat(d) if d else None
                for d in (project.start_date, project.end_date)]
        pins = [(p.title, p.latitude, p.longitude)
                for p in self.db.pins(project.id)]
        result = geo.import_track([t for _s, t in stored], track,
                                  days[0], days[1], pins)
        if not result.added and not result.waypoints:
            if result.outside and not result.known:
                self._toast(_('No point of this track is within the dates '
                              'of the reportage'))
            else:   # already there: its media may still wait for it
                message = _('Nothing new: this track is already there')
                if track.points:    # why it places none of the last ones
                    end = geo.local_time(*track.points[-1],
                                         self._country_at)
                    message += ' · ' + _('it ends on %(day)s at %(time)s') \
                        % {'day': format_date(end.date()),
                           'time': end.strftime('%H:%M')}
                offer(message)
            return
        result.track.name = project.title
        try:
            with tempfile.TemporaryDirectory() as folder:
                merged = Path(folder) / 'track.gpx'
                geo.write_gpx(result.track, merged)
                add_file(self.db, project, merged, roles.GPS,
                         name=_('%s – GPS Track.gpx') % project.title,
                         tags=[_('GPS')])
        except OSError as error:
            print(f'carnet: cannot keep the track: {error}',
                  file=sys.stderr)
            self._toast(_('The track could not be copied'))
            return
        for old, _t in kept:            # replaced by the merged one
            self.db.delete_file(old.id)
        for name, lat, lon in result.waypoints:
            self.db.save_pin(Pin(None, project.id, lat, lon, name))
        self.window.files.refresh()
        self.refresh()
        self._fit_again()
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.evening_changed()     # today's track
        message = ngettext('%d new point added', '%d new points added',
                           result.added) % result.added
        if result.known:
            message += ' · ' + ngettext('%d already there',
                                        '%d already there',
                                        result.known) % result.known
        offer(message)

    def _locate_dialog(self) -> None:
        self.locate_dialog(self.day or '').present(self.window)

    def apply_locations(self, found: dict[str, tuple[float, float]]) -> None:
        items = [item for item in self.window.media._items
                 if item.media.uuid in found]
        self.window.media.renew(items)
        for item in items:
            item.media.latitude, item.media.longitude = found[
                item.media.uuid]
            item.media.position_source = TRACK
        if items:
            # The town and country too, where none was given; then the
            # positions go into the files at once (XMP, JPEG).
            self.db.forget_place_named([i.media.uuid for i in items])
            self.window.media.fill_places([item.media for item in items])
            self.window.media.save(items, write=True)
        self.refresh()
        self._fit_again()
        self._toast(ngettext('%d media located and written',
                             '%d media located and written',
                             len(items)) % len(items))


def N_(message: str) -> str:  # noqa: N802
    """Marks a string to translate where it is shown."""
    return message


# key, name, icon; the colour comes from the style sheet (.pin-<key>).
PIN_CATEGORIES = (
    ('important', N_('Important'), 'emblem-important-symbolic'),
    ('danger', N_('Danger'), 'dialog-warning-symbolic'),
    ('visit', N_('To visit'), 'starred-symbolic'),
    ('meeting', N_('Meeting point'), 'system-users-symbolic'),
    ('waypoint', N_('Waypoint'), 'emoji-travel-symbolic'),
    ('checkpoint', N_('Checkpoint'), 'action-unavailable-symbolic'),
    ('administration', N_('Administration'), 'x-office-document-symbolic'),
    ('military', N_('Military'), 'security-high-symbolic'),
    ('monument', N_('Monument'), 'emoji-flags-symbolic'),
    ('infrastructure', N_('Infrastructure'),
     'applications-engineering-symbolic'),
    ('lodging', N_('Lodging'), 'user-home-symbolic'),
    ('restaurant', N_('Restaurant, bar'), 'emoji-food-symbolic'),
    ('other', N_('Other'), 'mark-location-symbolic'),
)
# How many categories each part of the menu holds (separated by lines).
PIN_SECTIONS = (3, 3, 7)


def pin_category(key: str) -> tuple[str, str, str]:
    """(key, translated name, icon) of a pin's category."""
    for found, label, icon in PIN_CATEGORIES:
        if found == key:
            return found, _(label), icon
    return 'other', _('Other'), 'mark-location-symbolic'


class PinDialog(RecordDialog):
    """Name a pin, with notes (a meeting point, a checkpoint…)."""

    def __init__(self, pin: Pin, on_save: Callable[[Pin], None],
                 on_delete: Callable[[Pin], None] | None):
        editing = pin.id is not None
        super().__init__(_('Pin') if editing else _('New pin'), editing,
                         on_save, (lambda: on_delete(pin)) if on_delete
                         else None)
        self._pin = pin
        self.title_row = Adw.EntryRow(title=_('Name'), text=pin.title)
        parts, start = [], 0
        for size in PIN_SECTIONS:
            parts.append([_(label) for _k, label, _i in
                          PIN_CATEGORIES[start:start + size]])
            start += size
        self.category_row = Adw.ComboRow(
            title=_('Category'), model=sectioned_model(parts),
            header_factory=section_separators())
        keys = [key for key, _l, _i in PIN_CATEGORIES]
        self.category_row.set_selected(
            keys.index(pin.category) if pin.category in keys
            else keys.index('other'))
        self.notes_row = Adw.EntryRow(title=_('Notes'), text=pin.notes)
        group = Adw.PreferencesGroup(
            description=f'{pin.latitude:.5f}, {pin.longitude:.5f}')
        group.add(self.title_row)
        group.add(self.category_row)
        group.add(self.notes_row)
        self.content.append(group)
        self.title_row.connect('entry-activated', lambda _r: self.save())
        self.set_focus(self.title_row)
        self.refresh()

    def validate(self) -> bool:
        return True

    def collect(self) -> Pin:
        self._pin.title = self.title_row.get_text().strip()
        self._pin.notes = self.notes_row.get_text().strip()
        self._pin.category = PIN_CATEGORIES[
            self.category_row.get_selected()][0]
        return self._pin


_offsets_read: dict[str, int | None] = {}     # by path: it never changes


def camera_offsets(items: Iterable, tracks: list[geo.Track]
                   ) -> dict[str, int]:
    """The time zone the camera wrote in the photos of `items` (by uuid,
    minutes from UTC). Only photos taken around the days of the tracks
    are read: no other can be placed."""
    times = [p[0] for t in tracks for p in t.points]
    if not times:
        return {}
    first = (min(times) - geo.DATE_MARGIN).date().isoformat()
    last = (max(times) + geo.DATE_MARGIN).date().isoformat()
    found = {}
    for item in items:
        media, path = item.media, getattr(item, 'path', None)
        if path is None or media.kind != PHOTO or \
                not first <= media.day <= last:
            continue
        key = str(path)
        if key not in _offsets_read:
            if not path.is_file():      # its disk may come back
                continue
            _offsets_read[key] = exif.utc_offset(path)
        offset = _offsets_read[key]
        if offset is not None:
            found[media.uuid] = offset
    return found


class LocateDialog(RecordDialog):
    """Place the photos without position with the GPS tracks (`day`:
    those of that day only, named in the dialog).

    The time zone a camera wrote in its photos is used. When it is not
    the track's, a row at the top says so, one for each camera; its zone
    may be wrong too (a clock set by hand), so the track's is one click
    away."""

    def __init__(self, page: MapPage, tracks: list[geo.Track],
                 day: str = ''):
        super().__init__(_('Locate the media'), False,
                         lambda found: page.apply_locations(found))
        self.save_button.set_label(_('Locate'))
        self._page = page
        self._tracks = tracks
        self._day = day
        # Where the tracks were (the camera set to the local time), not
        # this computer's time zone: located back home, they are wrong.
        offset = page.proposed_offset(tracks)
        self._proposed = offset
        items = [i for i in page.window.media._items
                 if not day or i.media.day == day]
        self._written = camera_offsets(items, tracks)
        zones = geo.camera_zones([i.media for i in items], self._written,
                                 tracks, page._country_at) \
            if self._written else []
        self._offsets = sorted({*range(-12 * 60, 14 * 60 + 1, 30), offset,
                                *(z.offset for z in zones),
                                *(z.place_offset for z in zones)})
        self.cameras = [(zone, self._camera_row(zone)) for zone in zones]
        self.zone = Adw.ComboRow(
            title=_('Camera time zone'),
            subtitle=_('For the other media') if zones else
            _('The time its clock was set to'),
            model=Gtk.StringList.new([_utc(m) for m in self._offsets]))
        self.zone.set_selected(self._offsets.index(offset))
        self.error = Adw.SpinRow.new_with_range(-180, 180, 1)
        self.error.set_value(0)     # else it starts at its minimum
        self.error.set_title(_('Camera clock ahead by (minutes)'))
        self.error.set_subtitle(_('Negative if it was late'))
        # Off: a position of their own (a GPS in the camera or the phone,
        # one placed by hand) is better than one read on the track. On:
        # every media is placed again (a wrong time zone, a camera clock).
        self.replace = Adw.SwitchRow(
            title=_('Replace positions already set'),
            subtitle=_('Media placed by their own GPS or earlier get the '
                       'track’s position instead'))
        group = Adw.PreferencesGroup(description=_(
            'Each photo, video and sound is placed where the phone was when '
            'it was recorded (within ten minutes), and its position is '
            'written into its file (XMP), for Lightroom, darktable and the '
            'agencies.'))
        if day:
            group.set_title(upper_first(format_day(date.fromisoformat(day))))
        for row in (*(row for _z, row in self.cameras), self.zone,
                    self.error, self.replace):
            group.add(row)
            row.connect('notify', lambda *_a: self.refresh())
        self.result = Gtk.Label(wrap=True, xalign=0,
                                css_classes=['dim-label'])
        self.content.append(group)
        self.content.append(self.result)
        self.refresh()

    def _camera_row(self, zone: geo.CameraZone) -> Adw.ComboRow:
        """A camera that was not on the time of the place: its own time
        zone chosen, the place's in one click."""
        values = {'camera': _utc(zone.offset),
                  'track': _utc(zone.place_offset),
                  'country': country_names().get(zone.country, '')}
        row = Adw.ComboRow(
            use_markup=False, title=gear_name(zone.camera) or _('Camera'),
            subtitle=(_('Camera set to %(camera)s, track in %(country)s '
                        '(%(track)s)') if values['country'] else
                      _('Camera set to %(camera)s, track in %(track)s'))
            % values,
            model=Gtk.StringList.new([_utc(m) for m in self._offsets]))
        row.add_prefix(Gtk.Image(icon_name='dialog-warning-symbolic',
                                 css_classes=['warning']))
        row.set_selected(self._offsets.index(zone.offset))
        place = self._offsets.index(zone.place_offset)
        back = Gtk.Button(label=_('Use %s') % values['track'],
                          valign=Gtk.Align.CENTER, css_classes=['flat'],
                          tooltip_text=_('Use the time zone of the track'))
        back.connect('clicked', lambda _b: row.set_selected(place))
        row.connect('notify::selected', lambda *_a: back.set_sensitive(
            row.get_selected() != place))
        row.add_suffix(back)
        return row

    def _own_offsets(self) -> dict[str, int]:
        """The time zone of the media that have one: written by their
        camera (moved with « Camera time zone » if it is changed), or
        chosen in the row of that camera."""
        moved = self._offsets[self.zone.get_selected()] - self._proposed
        own = {uuid: offset + moved
               for uuid, offset in self._written.items()}
        for zone, row in self.cameras:
            own.update(dict.fromkeys(
                zone.uuids, self._offsets[row.get_selected()]))
        return own

    def _found(self) -> dict[str, tuple[float, float]]:
        photos = geo.to_locate(
            [i.media for i in self._page.window.media._items
             if not self._day or i.media.day == self._day],
            self.replace.get_active())
        # Only the rows that say something of the media to place.
        left = {uuid for uuid, _when in photos}
        for zone, row in self.cameras:
            row.set_visible(not left.isdisjoint(zone.uuids))
        apart = {uuid for zone, _row in self.cameras for uuid in zone.uuids}
        self.zone.set_visible(not left or not left <= apart)
        return geo.locate(photos, self._tracks,
                          self._offsets[self.zone.get_selected()],
                          int(self.error.get_value()), self._own_offsets())

    def validate(self) -> bool:
        if not hasattr(self, 'result'):
            return False
        found = self._found()
        self.result.set_label(
            ngettext('%d media will be located',
                     '%d media will be located', len(found)) % len(found)
            if found else _('Nothing was recorded while the tracks were: '
                            'check the time zone.'))
        return bool(found)

    def collect(self) -> dict[str, tuple[float, float]]:
        return self._found()


def _utc(minutes: int) -> str:
    sign = '+' if minutes >= 0 else '−'
    hours, rest = divmod(abs(minutes), 60)
    return f'UTC {sign}{hours}' + (f':{rest:02d}' if rest else '')


class PlaceDialog(Adw.Dialog):
    """Media recorded without GPS nor track placed by hand: a click on
    the map, among the project's pins, tracks and located media."""

    def __init__(self, media_page, items: list):
        count = len(items)
        super().__init__(
            title=ngettext('Place %d media on the map',
                           'Place %d media on the map', count) % count,
            content_width=980, content_height=700)
        self.media_page = media_page
        self.items = items
        self.chosen: tuple[float, float] | None = None
        window = media_page.window
        self.page = MapPage(window, pick=self._picked, vexpand=True)
        located = [(i.media.latitude, i.media.longitude) for i in items
                   if i.media.latitude is not None
                   and i.media.longitude is not None]
        if located:
            # Where they are now.
            lat = sorted(p[0] for p in located)[len(located) // 2]
            lon = sorted(p[1] for p in located)[len(located) // 2]
            self.page.focus = (lat, lon, 14)
        elif not self.page._coordinates():
            # Nothing on the map yet: where the reportage is.
            where = window.dashboard._where(date.today())
            if where is not None:
                self.page.focus = (where[0], where[1], 10)

        header = Adw.HeaderBar()
        self.gazetteer = window.dashboard._gazetteer()
        if self.gazetteer is not None:
            self.search = Gtk.SearchEntry(
                placeholder_text=_('Search'), width_chars=28)
            self.search.connect('activate', self._go_to_town)
            header.set_title_widget(self.search)
        self.place_button = Gtk.Button(
            label=_('Confirm'), sensitive=False,
            css_classes=['suggested-action'])
        self.place_button.connect('clicked', self._place)
        header.pack_end(self.place_button)

        already = len(located)
        self.note = Gtk.Label(wrap=True, xalign=0, margin_top=10,
                              margin_bottom=10, margin_start=14,
                              margin_end=14)
        self._hint = _('Click where it was recorded.') if count == 1 \
            else _('Click where they were recorded.')
        if already:
            self._hint += ' ' + ngettext(
                '%d already has a position: it will be replaced.',
                '%d already have a position: it will be replaced.',
                already) % already
            self.note.add_css_class('warning')
        self.note.set_label(self._hint)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(self.page)
        content.append(Gtk.Separator())
        content.append(self.note)
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(header)
        self.set_child(view)

    def _go_to_town(self, entry) -> None:
        found = self.gazetteer.find(entry.get_text())
        if found is None:
            self.note.set_label(_('No town of that name'))
            return
        self.note.set_label(self._hint)
        self.page._go_to(found[0], found[1], 12)

    def _picked(self, lat: float, lon: float) -> None:
        self.chosen = (lat, lon)
        self.place_button.set_sensitive(True)
        self.note.set_label(f'{self._hint} ({lat:.5f}, {lon:.5f})')

    def _place(self, _button) -> None:
        if self.chosen is None:
            return
        self.close()
        self.media_page.place_items(self.items, *self.chosen)
