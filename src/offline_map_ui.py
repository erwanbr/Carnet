# offline_map_ui.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Offline maps in the interface (see `offline_maps`): the tiles made on
this computer given to libshumate's vector renderer, and the dialog that
downloads the country of a reportage and makes its map."""

from __future__ import annotations

import threading
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, GLib, Gtk, Shumate

from . import offline_maps
from .offline_maps import Extract, MapError, Tiles
from .places import country_codes
from .transcription import Cancelled


class OfflineSource(Shumate.DataSource):
    """Tiles of the MBTiles files of this computer."""

    def __init__(self, files: list[Path]):
        super().__init__()
        self.tiles = [Tiles(path) for path in files]
        self.set_min_zoom_level(offline_maps.MIN_ZOOM)
        self.set_max_zoom_level(offline_maps.MAX_ZOOM)

    def do_start_request(self, x: int, y: int, zoom: int, _cancellable):
        request = Shumate.DataSourceRequest(x=x, y=y, zoom_level=zoom)
        data = None
        for tiles in self.tiles:
            try:
                data = tiles.tile(zoom, x, y)
            except Exception:           # noqa: BLE001 - a broken file
                data = None
            if data:
                break

        def answer() -> bool:
            if data:
                request.emit_data(GLib.Bytes.new(data), True)
            else:
                request.emit_error(GLib.Error(_('No offline tile here')))
            return GLib.SOURCE_REMOVE
        GLib.idle_add(answer)
        return request


def renderer(data_dir: Path) -> Shumate.MapSource | None:
    """What draws the offline maps (None when there is none)."""
    files = offline_maps.installed(data_dir)
    if not files:
        return None
    vector = Shumate.VectorRenderer.new('carnet-offline',
                                        offline_maps.style())
    vector.set_data_source('carnet', OfflineSource(files))
    vector.set_license(offline_maps.ATTRIBUTION)
    return vector


class OfflineMapDialog(Adw.Dialog):
    """Download the country of the reportage and make its map."""

    def __init__(self, page):
        super().__init__(title=_('Map for offline use'), content_width=480,
                         content_height=620)
        self.page = page
        app = page.window.get_application()
        self.app = app
        self.data_dir = app.transcriber.data_dir
        self.extracts: list[Extract] = []
        self.chosen: list[Extract] = []
        prefs = Adw.PreferencesPage()
        intro = Adw.PreferencesGroup(description=_(
            'Before leaving: the map of the country of the reportage, '
            'downloaded from Geofabrik (OpenStreetMap) and made on this '
            'computer by tilemaker. It is then shown when there is no '
            'network, or when you ask for it.'))
        prefs.add(intro)
        self.suggested = Adw.PreferencesGroup(title=_('For this reportage'))
        self.waiting = Adw.ActionRow(title=_('Looking at Geofabrik’s '
                                             'regions…'))
        self.suggested.add(self.waiting)
        prefs.add(self.suggested)
        other = Adw.PreferencesGroup(title=_('Another region'))
        self.search = Adw.EntryRow(title=_('Country or region'))
        self.search.connect('changed', lambda _r: self._find())
        other.add(self.search)
        self.found = Gtk.ListBox(css_classes=['boxed-list'],
                                 selection_mode=Gtk.SelectionMode.NONE,
                                 visible=False)
        other.add(self.found)
        prefs.add(other)
        self.ready = Adw.PreferencesGroup(title=_('Maps on this computer'))
        prefs.add(self.ready)
        self._ready_rows: list[Gtk.Widget] = []
        self.status = Gtk.Label(wrap=True, xalign=0,
                                css_classes=['caption', 'dim-label'])
        box = Adw.PreferencesGroup()
        box.add(self.status)
        prefs.add(box)
        view = Adw.ToolbarView(content=prefs)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        if offline_maps.tilemaker() is None:
            self.status.set_text(_('tilemaker makes the map on this '
                                   'computer: install it first (sudo apt '
                                   'install tilemaker).'))
        self._show_ready()
        threading.Thread(target=self._load, daemon=True).start()

    # -- which region ---------------------------------------------------

    def _points(self) -> list[tuple[float, float]]:
        page = self.page
        points = [(pin.longitude, pin.latitude) for pin in page._pins]
        points += [(item.media.longitude, item.media.latitude)
                   for item in page.window.media._items
                   if item.media.latitude is not None]
        for _stored, track in page._tracks:
            if track.points:
                for point in track.points[::max(1, len(track.points) // 20)]:
                    points.append((point[2], point[1]))
        return points[:200]

    def _load(self) -> None:
        error = ''
        try:
            extracts = offline_maps.load_index(self.data_dir)
        except MapError as failure:
            extracts, error = [], str(failure)
        GLib.idle_add(self._loaded, extracts, error)

    def _loaded(self, extracts: list[Extract], error: str) -> bool:
        self.extracts = extracts
        self.suggested.remove(self.waiting)
        if error:
            self.suggested.add(Adw.ActionRow(title=_('Not reachable'),
                                             subtitle=error))
            return GLib.SOURCE_REMOVE
        project = self.page.project
        chosen = offline_maps.suggest(
            extracts, self._points(), country_codes(project.places))
        if not chosen:
            self.suggested.add(Adw.ActionRow(
                title=_('Nothing to suggest'),
                subtitle=_('Add places, pins or a track to the project, '
                           'or look for the country below')))
        for extract in chosen:
            self.suggested.add(self._region_row(extract))
        return GLib.SOURCE_REMOVE

    def _find(self) -> None:
        text = self.search.get_text().strip().casefold()
        self.found.remove_all()
        matches = [e for e in self.extracts
                   if text and len(text) > 1 and
                   (text in e.name.casefold() or text == e.id)][:8]
        for extract in matches:
            self.found.append(self._region_row(extract))
        self.found.set_visible(bool(matches))

    def _region_row(self, extract: Extract) -> Adw.ActionRow:
        parent = next((e.name for e in self.extracts
                       if e.id == extract.parent), '')
        row = Adw.ActionRow(title=extract.name, subtitle=parent,
                            use_markup=False)
        done = offline_maps.map_file(self.data_dir, extract.id).is_file()
        button = Gtk.Button(
            label=_('Make it again') if done else _('Download'),
            valign=Gtk.Align.CENTER,
            css_classes=[] if done else ['suggested-action'])
        button.connect('clicked', lambda _b: self._make(extract))
        row.add_suffix(button)
        return row

    # -- making it ------------------------------------------------------

    def _make(self, extract: Extract) -> None:
        if offline_maps.tilemaker() is None:
            self.status.set_text(_('Install tilemaker first: sudo apt '
                                   'install tilemaker'))
            return
        make_offline_map(self.app, self.data_dir, extract,
                         lambda: self.page.refresh())
        self.close()

    def _show_ready(self) -> None:
        for row in self._ready_rows:
            self.ready.remove(row)
        self._ready_rows = []
        files = offline_maps.installed(self.data_dir)
        if not files:
            row = Adw.ActionRow(title=_('None yet'))
            self.ready.add(row)
            self._ready_rows.append(row)
        for path in files:
            size = GLib.format_size(path.stat().st_size)
            row = Adw.ActionRow(title=Tiles(path).metadata().get(
                'name', path.stem), subtitle=size, use_markup=False)
            remove = Gtk.Button(icon_name='user-trash-symbolic',
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'],
                                tooltip_text=_('Remove'))
            remove.connect('clicked', lambda _b, p=path: self._remove(p))
            row.add_suffix(remove)
            self.ready.add(row)
            self._ready_rows.append(row)

    def _remove(self, path: Path) -> None:
        path.unlink(missing_ok=True)
        self._show_ready()
        self.page.refresh()


def make_offline_map(app, data_dir: Path, extract: Extract,
                     done) -> None:
    """Download a region's data and make its map, in the background."""
    stop = threading.Event()
    task = app.activity.add(_('Map of %s') % extract.name, stop.set)
    task.update(0.0, _('Downloading'))
    folder = offline_maps.maps_dir(data_dir)
    source = folder / 'source' / f'{extract.id}.osm.pbf'
    target = offline_maps.map_file(data_dir, extract.id)

    def moved(count: int, total: int) -> None:
        if total:
            GLib.idle_add(task.update, 0.6 * count / total, '')

    def made(line: str) -> None:
        if 'tile' in line.lower() or '%' in line:
            GLib.idle_add(task.update, -1, _('Making the map'))

    def work() -> None:
        error = ''
        try:
            offline_maps.download(extract, source, moved, stop)
            GLib.idle_add(task.update, 0.6, _('Making the map'))
            offline_maps.build(source, target, extract.name, stop, made)
        except Cancelled:
            error = _('Stopped')
        except MapError as failure:
            error = str(failure)
        finally:
            source.unlink(missing_ok=True)
        GLib.idle_add(finished, error)

    def finished(error: str) -> bool:
        task.finish()
        window = app.props.active_window
        if hasattr(window, 'toast'):
            window.toast(_('The map could not be made: %s') % error
                         if error else _('Map of %s ready for offline use')
                         % extract.name)
        done()
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, daemon=True).start()
