# media_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Media tab: imported photos, videos and sounds, day by day.

A media whose file is not found on this computer is shown as unavailable:
it was most probably imported on another machine, or moved (to a NAS…).
"Link Media…" finds the files again and remembers where they are on this
machine only; the project itself is not modified. On the banner it looks
for the missing ones; under Import, for all of them (moved to another disk),
and is greyed while every file is found.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import queue
import sqlite3
import sys
import threading
from dataclasses import fields as dataclass_fields
from datetime import date, datetime
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from .application_dialog import ApplicationDialog
from .calendar_view import MonthCalendar
from .dates import day_label, format_date
from .checks import Checks
from .checks_window import ChecksWindow
from .db import (AUDIO, FOUND, HAND, NOTE, PHOTO, VIDEO, Media, MediaRush,
                 now_iso)
from . import disks
from .copies import load_disks
from .cloud_service import disk_moved
from .import_dialog import ImportDialog, ProgressDialog
from .found_files import FoundFiles, leave_out, left_out, take_back
from .folder_watch import Changes, look, others_files, places
from .gear import gear_name
from .importer import (cable_of, library_folders, make_media,
                       removable_sources)
from .media import (Cancelled, category_label, checksum,
                    developed_folder, duration_text, find_media,
                    follow_preferences, free_name, in_folder,
                    looks_like_card, pairs, project_folder, source_file)
from .opening import kind_of_media, open_media, remember
from .places import may_name, place_text
from .textutils import fold, unique_names
from .thumbnails import (is_outdated, make_thumbnail, mark_thumbnails,
                         media_info, thumbnail_file)
from .widgets import anonymity_mark, follow, veil, veil_mark
from .notes_dialog import open_notes, state_of
from .sound_service import Overview, enabled as sounds_enabled
from .sound_widgets import ICONS as SOUND_ICONS, problem_name
from .video_check import Video
from .video_service import enabled as videos_enabled
from .video_service import look_name, problem_name as video_problem
from .lighttable import LightTable, table_items
from .media_filter_bar import FilterBar, Pictures
from .media_filters import PEOPLE, TAKEN, ranks
from .media_panel import MediaPanel
from .panel_widgets import WidthHandle
from .metadata_writer import NEW
from .xmp import written_for
from .xmp import sidecar_paths as xmp_sidecars
from . import (geonames, integrity, meaning, media_question, photo_notes,
               rushes, transcription, xmp_watch)

THUMB = 168                     # how wide a thumbnail is
THUMBS = (120, 336)             # the smallest, the biggest
THUMB_STEP = 8
SHAPE = 3 / 2                   # width over height of the thumbnails
KIND_ICONS = {PHOTO: 'camera-photo-symbolic', VIDEO: 'camera-video-symbolic',
              AUDIO: 'audio-x-generic-symbolic'}
SAVE_DELAY_MS = 500
LOOK_SECONDS = 120          # the media folder is looked at again


def _split(text: str) -> list[str]:
    return [part.strip() for part in text.split(',') if part.strip()]


class MediaItem(GObject.Object):
    """A media in the grid, with its thumbnail once loaded."""

    __gtype_name__ = 'CarnetMediaItem'

    texture = GObject.Property(type=Gdk.Texture)
    available = GObject.Property(type=bool, default=True)
    version = GObject.Property(type=int, default=0)   # its data changed
    # The file is here, but no picture could be made of it (a RAW of a
    # kind no reader knows…): said, rather than an empty cell.
    no_preview = GObject.Property(type=bool, default=False)

    def __init__(self, media: Media, path: Path | None):
        super().__init__()
        self.media = media
        self.path = path
        self.absence = disks.Absence()  # its disk, if it is the reason
        self.linked = False     # was seen on this computer
        self.requested = False
        # Taken in RAW+JPEG: one photo, shown by its RAW.
        self.raw: MediaItem | None = None       # of a JPEG, not shown
        self.copies: list[MediaItem] = []       # of a RAW, its JPEG

    @property
    def files(self) -> list[MediaItem]:
        """All the files of the photo, its RAW first."""
        shown = self.raw or self
        return [shown, *shown.copies]

    @property
    def pair_name(self) -> str:
        """'RAW+JPG' for a photo of two files, else ''."""
        if not self.copies:
            return ''
        jpeg = any(c.media.rel_path.lower().endswith(('.jpg', '.jpeg'))
                   for c in self.copies)
        return 'RAW+JPG' if jpeg else 'RAW+HEIF'


def pair_items(items: list[MediaItem]) -> bool:
    """Put the photos taken in RAW+JPEG together (see `media.pairs`);
    whether one shown until now no longer is."""
    by_uuid = {item.media.uuid: item for item in items}
    raw_of = pairs(item.media for item in items)
    hidden = False
    for item in items:
        item.raw, before = by_uuid.get(raw_of.get(item.media.uuid)), item.raw
        hidden = hidden or (item.raw is not None and before is None)
        item.copies = []
    for item in items:
        if item.raw is not None:
            item.raw.copies.append(item)
    return hidden


class ThumbnailLoader:
    """Loads (and makes, if needed) thumbnails in a worker thread.

    The most recently requested thumbnails come first: those the person
    is looking at.
    """

    def __init__(self, folder: Path):
        self.folder = folder
        self._queue: queue.LifoQueue = queue.LifoQueue()
        # Shown; whether they are outdated is looked at once nothing else
        # waits.
        self._shown: list[MediaItem] = []
        # Their file was not there: looked at again once it is (`retry`).
        self._away: list[MediaItem] = []
        mark_thumbnails(folder)
        threading.Thread(target=self._work, daemon=True).start()

    def request(self, item: MediaItem) -> None:
        if not item.requested:
            item.requested = True
            self._queue.put(item)

    def retry(self) -> None:
        """Files are back (their disk was plugged in)."""
        away, self._away = self._away, []
        for item in away:
            self._queue.put(item)

    def _work(self) -> None:
        while True:
            try:
                item = self._queue.get(block=not self._shown)
            except queue.Empty:
                self._renew(self._shown.pop())
                continue
            media = item.media
            path = thumbnail_file(self.folder, media.uuid)
            here = item.path is not None and item.path.is_file()
            if not here:
                self._away.append(item)
            elif path is None:
                path = make_thumbnail(item.path, media.kind, self.folder,
                                      media.uuid)
                if path is None and media.kind == PHOTO:
                    GLib.idle_add(self._failed, item)
            if path is None:
                continue
            try:
                texture = Gdk.Texture.new_from_filename(str(path))
            except GLib.Error:
                continue
            GLib.idle_add(self._set, item, texture)
            if media.kind != AUDIO and here:
                self._shown.append(item)

    def _renew(self, item: MediaItem) -> None:
        """Make again a thumbnail older than the reading of colours, or
        than the turning of videos."""
        path = thumbnail_file(self.folder, item.media.uuid)
        kind = item.media.kind
        if path is None or not is_outdated(path, item.path, kind):
            return
        path = make_thumbnail(item.path, kind, self.folder,
                              item.media.uuid)
        if path is not None:
            try:
                texture = Gdk.Texture.new_from_filename(str(path))
            except GLib.Error:
                return
            GLib.idle_add(self._set, item, texture)

    @staticmethod
    def _set(item: MediaItem, texture: Gdk.Texture) -> bool:
        item.texture = texture
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _failed(item: MediaItem) -> bool:
        item.no_preview = True
        item.version += 1               # the cell says so
        return GLib.SOURCE_REMOVE


def taken_message(outside: list[xmp_watch.Outside]) -> str:
    """What was taken from another program, said plainly: "darktable
    changed the rating and the keywords of 3 media"."""
    names = {'rating': _('the rating'), 'label': _('the colour label'),
             'tags': _('the keywords'), 'caption': _('the caption')}
    keys = [key for key in names
            if any(key in change.values for change in outside)]
    what = [names[key] for key in keys]
    fields = what[0] if len(what) == 1 else _('%(some)s and %(last)s') % {
        'some': ', '.join(what[:-1]), 'last': what[-1]}
    programs = list(dict.fromkeys(c.program for c in outside if c.program))
    if not programs or any(not c.program for c in outside):
        program = _('Another program') if not programs else \
            _('%(some)s and another program') % {
                'some': ', '.join(programs)}
    else:
        program = programs[0] if len(programs) == 1 else \
            _('%(some)s and %(last)s') % {
                'some': ', '.join(programs[:-1]), 'last': programs[-1]}
    count = len({change.uuid for change in outside})
    if len(programs) > 1 or (programs and program != programs[0]):
        # Several programs: a verb in the plural where languages have one.
        return ngettext(
            '%(programs)s changed %(fields)s of %(count)d media',
            '%(programs)s changed %(fields)s of %(count)d media',
            count) % {'programs': program, 'fields': fields,
                      'count': count}
    return ngettext('%(program)s changed %(fields)s of %(count)d media',
                    '%(program)s changed %(fields)s of %(count)d media',
                    count) % {'program': program, 'fields': fields,
                              'count': count}


class PagePictures(Pictures):
    """The faces and the photos of the Filter menu."""

    def __init__(self, page: MediaPage):
        self.page = page
        self._given: list[tuple[MediaItem, int]] = []
        self._people: dict[int, str] | None = None
        self._rows: dict = {}
        self._faces: dict[int, Adw.Avatar] = {}

    def maps(self) -> bool:
        return self.page.db.get_setting('map_tiles', '1') == '1'

    def portrait(self, person_id: int, avatar: Adw.Avatar) -> None:
        page = self.page
        if self._people is not page._people:    # read again since
            self._people, self._faces = page._people, {}
            self._rows = {row['id']: row for row
                          in page.db.project_people(page.project.id)}
        face = self._faces.get(person_id)
        if face is None and person_id in self._rows:
            # Looked for once, after the menu is shown: all the faces
            # known are read for each.
            face = self._faces[person_id] = Adw.Avatar(size=avatar.get_size())
            GLib.idle_add(self._look_for, face, self._rows[person_id])
        if face is not None:
            face.bind_property('custom-image', avatar, 'custom-image',
                               GObject.BindingFlags.SYNC_CREATE)

    def _look_for(self, face: Adw.Avatar, person) -> bool:
        from .people_page import show_avatar
        show_avatar(self.page.window, face, person)
        return GLib.SOURCE_REMOVE

    def photo(self, media: Media, thumb) -> None:
        item = next((i for i in self.page._items if i.media is media), None)
        if item is None:
            return
        thumb.set_paintable(item.texture)
        self._given.append((item, item.connect(
            'notify::texture',
            lambda i, _p: thumb.set_paintable(i.texture))))
        self.page.loader.request(item)

    def forget(self) -> None:
        for item, handler in self._given:
            item.disconnect(handler)
        self._given = []


def count_text(kind: str | None, count: int) -> str:
    """'4 videos', or '4 media' when all kinds are shown."""
    if kind == PHOTO:
        return ngettext('%d photo', '%d photos', count) % count
    if kind == VIDEO:
        return ngettext('%d video', '%d videos', count) % count
    if kind == AUDIO:
        return ngettext('%d sound', '%d sounds', count) % count
    return ngettext('%d media', '%d media', count) % count


def thumb_size(said: str | float) -> int:
    """The width of the thumbnails, from the slider or the settings."""
    try:
        size = round(float(said) / THUMB_STEP) * THUMB_STEP
    except ValueError:
        return THUMB
    return min(max(size, THUMBS[0]), THUMBS[1])


class MediaPage(Gtk.Stack):
    """Days on the left, the grid of media, the selected media on the right.
    """

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._day: str | None = None
        self._items: list[MediaItem] = []
        self._shot: dict[str, dict] | None = None   # how they were taken
        self._people: dict[int, str] = {}
        self._card: Path | None = None
        self._looking = False
        self._look_again = False
        self._xmp_seen: dict[Path, float] = {}  # sidecar -> mtime read
        self._importing = False
        self._import_roots: dict[str, Path] = {}
        self._looked_at = GLib.get_monotonic_time()
        self.loader = ThumbnailLoader(window.thumbnails_dir)

        # Empty project.
        empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=12, halign=Gtk.Align.CENTER)
        import_button = Gtk.Button(
            child=Adw.ButtonContent(icon_name='media-flash-symbolic',
                                    label=_('Import media…')),
            css_classes=['suggested-action', 'pill'])
        import_button.connect('clicked', lambda _btn: self.import_media())
        empty_box.append(import_button)
        self.empty = Adw.StatusPage(
            icon_name='camera-photo-symbolic', title=_('No media yet'),
            description=_('Insert a memory card to import the photos, videos '
                          'and sounds of the reportage. Every file is '
                          'checked after its copy, and nothing is ever '
                          'written on the card.'),
            child=empty_box)
        self.empty_banner = Adw.Banner(button_label=_('Import'))
        self.empty_banner.connect('button-clicked',
                                  lambda _b: self.import_media(self._card))
        empty_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        empty_page.append(self.empty_banner)
        # The folders of the Preferences cannot be written into.
        self._storage = None
        self.storage_banners = (Adw.Banner(), Adw.Banner())
        for banner in self.storage_banners:
            banner.connect('button-clicked',
                           lambda _b: self._on_storage_button())
        empty_page.append(self.storage_banners[1])
        empty_page.append(self.empty)
        self.add_named(empty_page, 'empty')

        # Banners: a card was inserted; media are missing.
        self.card_banner = Adw.Banner(button_label=_('Import'))
        self.card_banner.connect('button-clicked',
                                 lambda _b: self.import_media(self._card))
        self.missing_banner = Adw.Banner()
        self.missing_banner.connect('button-clicked',
                                    lambda _b: self._on_missing_button())
        self._absence = disks.Absence()     # why, for the first of them
        # Files copied into the folders of the reportage by hand: `_found`
        # is where each is -> the folder of its kind.
        self._found: dict[Path, Path] = {}
        self._adding = False
        self.found_banners = (Adw.Banner(button_label=_('Look…')),
                              Adw.Banner(button_label=_('Look…')))
        for banner in self.found_banners:
            banner.connect('button-clicked',
                           lambda _b: self.look_at_found())
        empty_page.insert_child_after(self.found_banners[1],
                                      self.storage_banners[1])
        # Photos that are notes: the names read in them are to be checked.
        self._sound_view: Overview | None = None
        self._checks: Checks | None = None
        self._to_check: list[str] = []
        self._verified_once = False
        # Damaged on the disk since they were imported (see `integrity`).
        self.broken: set[str] = set()
        self._replacing: set[str] = set()
        self._panel_waits = False

        # Sidebar: calendar and days.
        self.calendar = MonthCalendar(margin_top=12, margin_bottom=12,
                                      margin_start=12, margin_end=12)
        self.calendar.connect('day-selected', self._on_calendar_day)
        self.days = Gtk.ListBox(css_classes=['navigation-sidebar'])
        self.days.connect('row-selected', self._on_day_row)
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        # The light table first: sorting the photos is the main work here.
        light_table = Gtk.Button(
            child=Adw.ButtonContent(icon_name='view-grid-symbolic',
                                    label=_('Light table')),
            tooltip_text=_('Sort the photos of the reportage, like prints '
                           'on a light box: stars, colours, rejects'),
            css_classes=['suggested-action', 'pill'], margin_top=12,
            margin_start=12, margin_end=12)
        light_table.connect('clicked', lambda _btn: self.open_light_table())
        sidebar.append(light_table)
        # The prints pinned in chapters: the order of the story.
        wall = Gtk.Button(
            child=Adw.ButtonContent(icon_name='view-paged-symbolic',
                                    label=_('Story wall')),
            tooltip_text=_('Lay out the photos kept to find the story, '
                           'then use its order'),
            css_classes=['pill'], margin_top=6, margin_start=12,
            margin_end=12)
        wall.connect('clicked', lambda _btn: self.open_wall())
        sidebar.append(wall)
        # The videos and sounds, kept or left in the evening.
        self.derush_button = Gtk.Button(
            child=Adw.ButtonContent(icon_name='camera-video-symbolic',
                                    label=_('Derush')),
            tooltip_text=_('Keep the good shots, mark the interviews, then '
                           'open them in DaVinci Resolve'),
            visible=False, css_classes=['pill'], margin_top=6, margin_start=12,
            margin_end=12)
        self.derush_button.connect('clicked',
                                   lambda _btn: self.open_derush())
        sidebar.append(self.derush_button)
        sidebar.append(self.calendar)
        sidebar.append(Gtk.Separator())
        sidebar.append(Gtk.ScrolledWindow(
            child=self.days, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        # Importing, at the foot of the days.
        import_small = Gtk.Button(
            child=Adw.ButtonContent(icon_name='media-flash-symbolic',
                                    label=_('Import…')),
            tooltip_text=_('Import from a memory card or a folder'),
            css_classes=['pill'], margin_top=12, margin_bottom=6,
            margin_start=12, margin_end=12)
        import_small.connect('clicked', lambda _btn: self.import_media())
        sidebar.append(Gtk.Separator())
        sidebar.append(import_small)
        # The media moved elsewhere: greyed when all of them are found.
        self.link_button = Gtk.Button(
            child=Adw.ButtonContent(icon_name='insert-link-symbolic',
                                    label=_('Link media…')),
            action_name='media.link', css_classes=['pill'],
            margin_bottom=12, margin_start=12, margin_end=12)
        sidebar.append(self.link_button)

        # Filters (the search of the window looks for words).
        self.bar = FilterBar(self._refilter, self._resort, self._reading,
                             PagePictures(self), self.ask)
        self.filters = self.bar.filters
        menu = Gio.Menu()
        # Written as the media are described (Preferences › Author); by
        # hand only when that is off.
        if self.db.get_setting('write_metadata_auto', '1') != '1':
            menu.append(_('Write metadata of all photos'), 'media.write')
        more = Gtk.MenuButton(icon_name='view-more-symbolic', menu_model=menu,
                              tooltip_text=_('More'),
                              visible=menu.get_n_items() > 0)
        group = Gio.SimpleActionGroup()
        for name, callback in (('link', lambda: self.link_media(True)),
                               ('write', lambda: self.write_metadata(
                                   list(self._items)))):
            action = Gio.SimpleAction(name=name)
            action.connect('activate', lambda *_a, cb=callback: cb())
            group.add_action(action)
        self.insert_action_group('media', group)
        self._link_action = group.lookup_action('link')
        self._allow_link(False)

        filters = Gtk.Box(spacing=6, margin_top=12, margin_bottom=2,
                          margin_start=12, margin_end=12)
        self.bar.set_hexpand(True)
        filters.append(self.bar)
        filters.append(more)
        more.set_valign(Gtk.Align.START)
        # What is chosen at the left, how many media at the right. The day
        # is said by the list beside.
        self.count = Gtk.Label(css_classes=['dim-label', 'numeric'])
        seen = Gtk.Box(spacing=12, valign=Gtk.Align.START,
                       height_request=34)       # as high as the filters
        seen.append(self.count)
        under = Gtk.Box(spacing=12, margin_top=6, margin_start=18,
                        margin_end=18)
        under.append(Adw.Bin(child=self.bar.chips, hexpand=True))
        under.append(seen)
        self._cells: set[Gtk.Box] = set()
        self._thumb = thumb_size(self.db.get_setting('media_thumb_size'))
        self.size = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, *THUMBS, THUMB_STEP)
        self.size.set_value(self._thumb)
        self.size.set_draw_value(False)
        self.size.set_size_request(110, -1)
        self.size.set_valign(Gtk.Align.CENTER)
        self.size.set_tooltip_text(_('Thumbnail size (double click: the usual '
                                     'one)'))
        # A gesture is refused the clicks that the slider takes.
        twice = Gtk.EventControllerLegacy(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        twice.connect('event', self._on_size_event)
        self.size.add_controller(twice)
        self._size_pressed = 0      # when, in ms
        self.size.add_css_class('thumb-size')
        self.size.connect('value-changed', self._on_size)
        seen.append(self.size)

        # Grid.
        self.store = Gio.ListStore(item_type=MediaItem)
        self.filter = Gtk.CustomFilter.new(self._matches)
        # In the order they were taken, unless another is asked for.
        self._ranks: dict[str, int] = {}
        self.sorted = Gtk.SortListModel(model=self.store)
        filtered = Gtk.FilterListModel(model=self.sorted, filter=self.filter)
        self.selection = Gtk.MultiSelection(model=filtered)
        # Of the selection, not the filtered model: it has caught up then.
        self.selection.connect('items-changed',
                               lambda *_a: self._shown_changed())
        self.selection.connect('selection-changed',
                               lambda *_a: self._on_selection())
        factory = Gtk.SignalListItemFactory()
        factory.connect('setup', self._setup_cell)
        factory.connect('bind', self._bind_cell)
        factory.connect('unbind', self._unbind_cell)
        factory.connect('teardown', self._teardown_cell)
        self.grid = Gtk.GridView(model=self.selection, factory=factory,
                                 max_columns=24,
                                 min_columns=self._least_columns(),
                                 enable_rubberband=True,
                                 css_classes=['media-grid'])
        self.grid.connect('activate', self._on_activate)
        self._texts: dict[str, str] = {}    # what is searched, folded
        self._close: set[str] = set()       # near the question in meaning
        self.no_match = Adw.StatusPage(
            icon_name='edit-find-symbolic', title=_('No media here'),
            description=_('Nothing matches this day and these filters.'),
            vexpand=True, visible=False)
        grid_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        grid_box.append(filters)
        grid_box.append(under)
        self.grid_scroll = Gtk.ScrolledWindow(
            child=self.grid, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER)
        grid_box.append(self.grid_scroll)
        grid_box.append(self.no_match)

        self.panel = MediaPanel(self)
        faces_service = getattr(window.get_application(), 'faces', None)
        if faces_service is not None:
            follow(window, faces_service, 'changed', self._faces_changed)
        notes_service = getattr(window.get_application(), 'notes', None)
        if notes_service is not None:
            follow(window, notes_service, 'found', self._notes_found)
        if self.sounds is not None:
            follow(window, self.sounds, 'changed', self._sounds_changed)
        self._videos: dict[str, Video] | None = None    # as checked
        if self.videos is not None:
            follow(window, self.videos, 'changed', self._videos_changed)
        if self.photos is not None:
            follow(window, self.photos, 'changed', self._photos_changed)
        if self.exposures is not None:
            follow(window, self.exposures, 'changed',
                   self._exposures_changed)
        transcriber = getattr(window.get_application(), 'transcriber', None)
        if transcriber is not None:   # "Transcribing…", then the text
            for signal in ('finished', 'progress'):
                follow(window, transcriber, signal, lambda _s, uuid, *_a:
                       self.panel.refresh_media(uuid))
            follow(window, transcriber, 'finished',
                   lambda *_a: self._offer_derush())
        self.details = Adw.OverlaySplitView(
            content=grid_box, show_sidebar=False,
            sidebar_position=Gtk.PackType.END)
        self.details.set_sidebar(
            WidthHandle(self.db, self.details, self.panel))
        split = Adw.OverlaySplitView(content=self.details, sidebar=sidebar,
                                     min_sidebar_width=260,
                                     max_sidebar_width=300)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        page.append(self.card_banner)
        page.append(self.storage_banners[0])
        page.append(self.missing_banner)
        page.append(self.found_banners[0])
        page.append(split)
        self.add_named(page, 'media')

        monitor = Gio.VolumeMonitor.get()
        self._monitor = monitor
        follow(window, monitor, 'mount-added',
               lambda *_a: self._disks_changed(inserted=True))
        for signal in ('mount-removed', 'volume-added', 'volume-removed'):
            follow(window, monitor, signal,
                   lambda *_a: self._disks_changed())
        self.refresh()
        self._check_cards()
        window.connect('notify::is-active', self._on_active)
        GLib.timeout_add_seconds(LOOK_SECONDS, self._on_tick)

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    @property
    def sounds(self):
        """The service that listens to the sounds (see `sound_service`)."""
        return getattr(self.window.get_application(), 'sounds', None)

    def items(self) -> list[MediaItem]:
        """Every media of the project."""
        return list(self._items)

    def path_of(self, uuid: str) -> Path | None:
        """Where a media of the project is on this computer."""
        return next((i.path for i in self._items if i.media.uuid == uuid),
                    None)

    @property
    def importing(self) -> bool:
        return self._importing

    # -- loading ----------------------------------------------------------

    def _follow_storage(self) -> None:
        """The disks mounted elsewhere, then the Preferences, are
        followed: where the media are, and where the next ones go."""
        for old, new in disks.follow(self.db):
            disk_moved(self.db, old, new)
        root = self.db.media_root(self.project.uuid)
        # A mirror's media are placed by the Cloud, which then follows.
        if not self._importing and not (root and self._in_mirror(root)):
            follow_preferences(self.db, self.project)

    def refresh(self) -> None:
        """Reload the media from the database."""
        self._follow_storage()
        project = self.project
        media = self.db.media(project.id)
        root = self.db.kind_roots(project.uuid)
        paths = self.db.media_paths(media)
        self._people = {row['id']: row['name']
                        for row in self.db.project_people(project.id)}
        self._anonymous = self.db.anonymous_people()
        self._items = [MediaItem(m, self.db.locate(m, root, paths))
                       for m in media]
        pair_items(self._items)
        if (self.bar.sort, self.bar.backwards) != (TAKEN, False):
            self._ranks = ranks(media, self.bar.sort, self.bar.backwards)
        self.store.splice(0, self.store.get_n_items(), self._items)
        self.set_visible_child_name('media' if media else 'empty')
        if not self._verified_once:     # once a window, a moment later
            self._verified_once = True
            GLib.timeout_add_seconds(8, self._verify)
            GLib.timeout_add_seconds(3, self._places_once)
        self._fill_days()
        self._fill_filters()
        self._refilter()
        self._check_available()
        self._show_copies()
        self._show_sounds()
        self._offer_derush()
        self._follow_derush()
        self._listen()
        self._faces_soon()
        self._follow_wall()
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.evening_changed()     # today's media

    # -- faces ------------------------------------------------------------

    def _faces_soon(self) -> None:
        """Look for faces a little later (after an import, once the
        window is open): only the photos not looked at yet."""
        if not getattr(self, '_faces_pending', 0):
            self._faces_pending = GLib.timeout_add_seconds(
                12, self._scan_faces)

    def _scan_faces(self) -> bool:
        self._faces_pending = 0
        service = getattr(self.window.get_application(), 'faces', None)
        if service is not None and self.window.get_visible():
            service.scan(self.project, [
                (item.media, item.path) for item in self._items
                if item.raw is None         # the same faces
                and not item.media.is_note
                and item.available and item.path is not None])
        notes = getattr(self.window.get_application(), 'notes', None)
        if notes is not None and self.window.get_visible():
            notes.scan(self.project, [
                (item.media, item.path) for item in self._items
                if item.raw is None
                and item.available and item.path is not None])
        return GLib.SOURCE_REMOVE

    # -- sounds -----------------------------------------------------------

    def _listen(self, new: Iterable[Media] = ()) -> None:
        """Listen to what is just imported (`new`), and to what was left
        to hear, in the background; the videos are checked too."""
        if self._importing:
            return
        new = list(new)
        if self.videos is not None and videos_enabled(self.db):
            here = [(item.media, item.path) for item in self._items
                    if item.media.kind == VIDEO and item.path is not None]
            self.videos.ask(self.project, new)
            self.videos.ask_unknown(self.project, [m for m, _p in here])
            self.videos.scan(self.project, here)
        if self.photos is not None:
            here = [(item.media, item.path) for item in self._items
                    if item.media.kind == PHOTO and item.path is not None]
            self.photos.ask_unknown(self.project, [m for m, _p in here])
            self.photos.scan(self.project, here)
        if self.exposures is not None:
            here = [(item.media, item.path) for item in self._items
                    if item.media.kind == PHOTO and item.path is not None
                    and item.raw is None]       # its RAW says the same
            self.exposures.ask_unknown(self.project, [m for m, _p in here])
            self.exposures.scan(self.project, here)
        if self.sounds is None:
            return
        if new and sounds_enabled(self.db):
            self.sounds.ask(self.project, new)
        self.sounds.scan(self.project, [
            (item.media, item.path) for item in self._items
            if item.media.kind in (AUDIO, VIDEO) and item.path is not None])

    @property
    def videos(self):
        """Checks the videos (a VideosService)."""
        return getattr(self.window.get_application(), 'videos', None)

    @property
    def photos(self):
        """Checks the files of the photos (a PhotosService)."""
        return getattr(self.window.get_application(), 'photos', None)

    def video_of(self, uuid: str) -> Video | None:
        """What was found of a video, once checked."""
        if self._videos is None:
            self._videos = self.videos.found(self.project) \
                if self.videos is not None else {}
        return self._videos.get(uuid)

    def videos_found(self) -> dict[str, Video]:
        """All the videos checked, by uuid."""
        self.video_of('')
        return self._videos

    def _videos_changed(self, _service, project_uuid: str) -> None:
        if project_uuid not in ('', self.project.uuid):
            return
        self._videos = None
        self._show_checks()             # before the badges, drawn from it
        for item in self._items:
            if item.media.kind == VIDEO:
                item.version += 1
        self.panel.refresh_sound()

    def _photos_changed(self, _service, project_uuid: str) -> None:
        if project_uuid not in ('', self.project.uuid):
            return
        before = self._checks
        self._show_checks()
        for item in self._items:
            uuid = item.media.uuid
            if self._checks.damaged(uuid) or (
                    before is not None and before.damaged(uuid)):
                item.version += 1
        self.panel.refresh_sound()

    def check_sounds(self, items: list[MediaItem]) -> None:
        """Listen to these videos and recordings."""
        here = [i.media for i in items
                if i.media.kind in (AUDIO, VIDEO) and i.available
                and i.path is not None]
        if self.sounds is None or not self.sounds.ready():
            self.window.toast(
                _('ffmpeg and numpy are needed (python3-numpy)'))
        elif not here:
            self.window.toast(_('No video or sound on this computer'))
        else:
            self.sounds.ask(self.project, here)
            self._listen()
            self.panel.refresh_sound()

    def _sounds_changed(self, _service, project_uuid: str) -> None:
        if project_uuid in ('', self.project.uuid):
            self._show_sounds()

    def sound_view(self) -> Overview:
        if self._sound_view is None:
            self._show_sounds()
        return self._sound_view

    def _show_sounds(self) -> None:
        """The badges, the filter and the button, as the sounds are."""
        self._sound_view = Overview(
            self.db, self.project.id, [i.media for i in self._items])
        for item in self._items:
            if item.media.kind in (AUDIO, VIDEO):
                item.version += 1
        self._show_checks()
        self.panel.refresh_sound()

    def checks_synced(self) -> None:
        """Something was heard or decided on another computer: said by the
        services, which the Checks window follows too."""
        for service in (self.sounds, self.videos, self.photos):
            if service is not None:
                service.emit('changed', self.project.uuid)

    def checks(self) -> Checks:
        """What is to check, as it was last counted."""
        if self._checks is None:
            self._show_checks()
        return self._checks

    def _show_checks(self) -> None:
        """How many media are to check, on the button of the window."""
        checks = self._checks = Checks(self, self.sound_view())
        self._to_check = checks.waiting()
        tell = getattr(self.window, 'show_checks', None)
        if tell is not None:
            tell(len(self._to_check))

    def _unheard(self) -> list[MediaItem]:
        """The videos and recordings here, never listened to."""
        view, service = self._sound_view, self.sounds
        if view is None or service is None or not service.ready():
            return []
        return [i for i in self._items if i.media.kind in (AUDIO, VIDEO)
                and i.available and i.path is not None
                and view.sound(i.media.uuid) is None
                and i.media.uuid not in service.failed]

    def unchecked_here(self) -> list[MediaItem]:
        """The videos and recordings here, never checked."""
        unheard = self._unheard()
        if self.videos is None or not self.videos.ready():
            return unheard
        known, failed = self.videos_found(), self.videos.failed
        return [i for i in self._items if i in unheard or (
            i.media.kind == VIDEO and i.available and i.path is not None
            and i.media.uuid not in known and i.media.uuid not in failed)]

    def check_unknown(self) -> None:
        """Check them, their pictures and their sound."""
        items = self.unchecked_here()
        if not items:
            return
        self.sounds.ask(self.project, [i.media for i in self._unheard()])
        if self.videos is not None:
            known = self.videos_found()
            self.videos.ask(self.project, [
                i.media for i in items if i.media.uuid not in known])
        self._listen()

    def _checks_moved(self) -> None:
        """What no service tells (a note, a damaged file) changed."""
        self._show_checks()
        window = getattr(self, '_checks_window', None)
        if window is not None and window.get_visible():
            window.reload()

    def open_checks(self, uuid: str = '') -> None:
        """What is to check, on this media."""
        self.panel.pause()
        window = getattr(self, '_checks_window', None)
        if window is None or not window.get_visible():
            window = self._checks_window = ChecksWindow(self, uuid)
        elif uuid:
            window.show_media(uuid)
        window.present()

    # -- notes ------------------------------------------------------------

    def _notes_found(self, _service, project_uuid: str) -> None:
        """Names were read in a photo: it is shown as such."""
        if project_uuid == self.project.uuid:
            self.renew(self._items)
            for item in self._items:
                if item.media.note == FOUND:
                    item.version += 1
            self._checks_moved()

    def set_note(self, item: MediaItem, state: str,
                 read: photo_notes.Read) -> None:
        """Say whether a photo is a note, and what it says."""
        self.renew([item])
        item.media.note = state
        item.media.note_read = photo_notes.dump(read) \
            if read.names else ''
        self.save([item])
        self._checks_moved()
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.media_sorted()

    def use_note(self, item: MediaItem, read: photo_notes.Read,
                 before: photo_notes.Read,
                 renamed: set[str] = frozenset(),
                 fresh: Iterable[photo_notes.Name] = ()) -> None:
        """The names of a note, as the reporter accepted them: people of
        the project, each on the photos chosen for them. `before`: what
        was accepted earlier, taken back where it changed. `renamed`:
        the people (uuid) who take the name of the note; `fresh`: the
        names of someone new, even if another has the same."""
        ids = {}
        for name in read.names:
            person, name.person = self._person_of_note(
                name, name.person in renamed,
                any(name is one for one in fresh))
            ids[name.person] = person
        self.window.people_changed(from_media=True)
        self._people = {row['id']: row['name'] for row
                        in self.db.project_people(self.project.id)}
        self._anonymous = self.db.anonymous_people()
        given: dict[str, list[int]] = {}
        for name in read.names:
            for uuid in name.photos:
                given.setdefault(uuid, []).append(ids[name.person])
        taken: dict[str, list[int]] = {}
        for name in before.names:
            person = self.db.person_id(name.person) if name.person else None
            if person is not None:
                for uuid in name.photos:
                    taken.setdefault(uuid, []).append(person)
        items = [i for i in self._items
                 if i.media.uuid in given or i.media.uuid in taken]
        self.renew(items)
        changed = []
        for one in items:
            uuid = one.media.uuid
            people = [p for p in one.media.people
                      if p not in taken.get(uuid, [])
                      or p in given.get(uuid, [])]
            people = list(dict.fromkeys([*people, *given.get(uuid, [])]))
            if people != one.media.people:
                one.media.people = people
                changed.append(one)
        if changed:
            self.save(changed)
        self.set_note(item, NOTE, read)
        self._fill_filters()
        self.window.toast(ngettext(
            '%(names)s: %(count)d photo named', '%(names)s: %(count)d '
            'photos named', len(given)) % {
                'names': ', '.join(dict.fromkeys(
                    self._people[ids[n.person]] for n in read.names)),
                'count': len(given)})

    def _person_of_note(self, name: photo_notes.Name,
                        rename: bool = False,
                        fresh: bool = False) -> tuple[int, str]:
        """The (id, uuid) of someone named in a note: the one chosen, else
        someone of People of that name, of this project or another, else
        a new person."""
        everyone = self.db.list_people()
        row = next((r for r in everyone if r['uuid'] == name.person), None) \
            if name.person else None
        if row is None and not fresh:
            row = {fold(r['name']): r for r in everyone}.get(fold(name.name))
        if row is None:
            person = self.db.save_person(None, name.name, notes=name.about,
                                         anonymous=name.anonymous)
        else:
            person = row['id']
            notes = row['notes']
            if name.about and fold(name.about) not in fold(notes):
                notes = f'{notes}\n{name.about}'.strip()
            hidden = bool(row['anonymous']) or name.anonymous
            called = name.name if rename else row['name']
            if notes != row['notes'] or called != row['name'] or \
                    hidden != bool(row['anonymous']):
                self.db.save_person(
                    person, called, row['role'], notes, hidden,
                    phone=row['phone'], email=row['email'],
                    social=row['social'])
        if person not in self._people:
            self.db.add_to_project(self.project.id, person)
        return person, self.db.person_uuid(person)

    def _faces_changed(self, _service, project_uuid: str) -> None:
        if project_uuid == self.project.uuid:
            self.panel.refresh_faces()

    def _show_copies(self) -> None:
        """The dashboard follows the media: their copies."""
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.show_copies()

    def _check_available(self) -> None:
        """Look at the files in a thread (a NAS can be slow): those
        missing, and what changed in the media folder (see
        `folder_watch`): new files are offered, moved ones followed."""
        if self._looking:
            self._look_again = True
            return
        self._looking = True
        self._look_again = False
        self._follow_storage()
        items = list(self._items)
        media = [item.media for item in items]
        project = self.project
        paths = self.db.media_paths(media)
        kind_roots = self.db.kind_roots(project.uuid)
        for item in items:
            item.path = self.db.locate(item.media, kind_roots, paths)
        skip = [Path(folder) for folder in (
            developed_folder(self.db, project.uuid),
            self.db.get_setting('developed_folder')) if folder]
        where = places(self.db, project, media, paths)
        for place in where:
            place.adopt = not self._in_mirror(str(place.root))
        # In a folder shared by every project, another one's files are
        # not offered.
        shared = any(place.scopes is not None for place in where) or any(
            # Another project of the same title has the same folder.
            project_folder(self.db, other) == project_folder(self.db,
                                                             project)
            for other in self.db.list_projects()
            if other.uuid != project.uuid)
        foreign = others_files(self.db, project) if shared else set()
        # Files added by hand are offered (moved ones are followed).
        adopt = not self._importing
        removed = self.db.removed_files(project.uuid) \
            | left_out(self.db, project)
        # What RAW editors changed in the XMP files.
        sidecars = [(item.media, item.path) for item in items
                    if item.path is not None]
        seen = self._xmp_seen
        # As Carnet wrote them: never taken for another program's.
        stamps = {path: mtime for files in self.db.written_files().values()
                  for path, mtime in files.items()}
        said = self.db.read_inside()

        def work() -> None:
            changes = Changes()
            try:
                if where:
                    changes = look(where, media, paths, skip, adopt,
                                   foreign=foreign, removed=removed)
            except (OSError, Cancelled) as error:
                print(f'carnet: looking at the media folder: {error}',
                      file=sys.stderr)
            outside = []
            try:
                outside = xmp_watch.look(sidecars, seen, stamps, said)
            except OSError as error:
                print(f'carnet: reading the XMP files: {error}',
                      file=sys.stderr)
            moved = {uuid: str(path) for uuid, path in changes.moved.items()}
            missing = [item for item in items
                       if item.media.uuid not in moved
                       and (item.path is None or not item.path.exists())]
            GLib.idle_add(self._changes_found, changes, moved, missing,
                          items, outside)
        threading.Thread(target=work, daemon=True).start()

    def _allow_link(self, allowed: bool) -> None:
        """Link media…: only when a file is not found."""
        self._link_action.set_enabled(allowed)
        self.link_button.set_tooltip_text(
            _('The media were moved to another disk or folder: '
              'show Carnet where they are now') if allowed
            else _('All the media are found on this computer'))

    def _tell_missing(self, missing: list[MediaItem]) -> None:
        """The banner: a disk to plug in or to mount first, then the
        files moved or deleted, then those of another computer."""
        def rank(item: MediaItem) -> int:
            if item.absence.state == disks.UNPLUGGED:
                return 0
            if item.absence.state == disks.UNMOUNTED:
                return 1
            return 2 if item.linked else 3
        self._absence = disks.Absence()
        if missing:
            first = min(missing, key=rank)
            self._absence = first.absence
            count = sum(rank(item) == rank(first)
                        and item.absence.name == first.absence.name
                        for item in missing)
            values = {'disk': first.absence.name, 'count': count}
            title, label = {
                0: (ngettext('Plug in “%(disk)s” to see %(count)d media',
                             'Plug in “%(disk)s” to see %(count)d media',
                             count), None),
                1: (ngettext('“%(disk)s” is plugged in but not mounted: '
                             '%(count)d media is on it',
                             '“%(disk)s” is plugged in but not mounted: '
                             '%(count)d media are on it', count),
                    _('Mount')),
                2: (ngettext('%(count)d media is missing: deleted, or '
                             'moved out of its folder',
                             '%(count)d media are missing: deleted, or '
                             'moved out of their folder', count),
                    _('Link media…')),
                3: (ngettext('%(count)d media is not on this computer: '
                             'imported on another one',
                             '%(count)d media are not on this computer: '
                             'imported on another one', count),
                    _('Link media…'))}[rank(first)]
            self.missing_banner.set_title(title % values)
            self.missing_banner.set_button_label(label)
        self.missing_banner.set_revealed(bool(missing))
        self._allow_link(bool(missing))

    def _on_missing_button(self) -> None:
        if self._absence.state == disks.UNMOUNTED:
            self._mount(self._absence)
        else:
            self.link_media()

    def _tell_storage(self, now: disks.Disks | None = None) -> None:
        """Say when the folders of the Preferences cannot be written
        into (once: not the disk the other banner asks for). A disk away
        that holds none of the project's media (linked elsewhere since)
        is not asked for: only importing needs it, and its window says so.
        """
        problem = disks.storage_problem(self.db, disks=now)
        if problem is not None and self._items and \
                problem.state in (disks.UNPLUGGED, disks.UNMOUNTED) and \
                not any(item.absence.name == problem.name
                        for item in self._items):
            problem = None
        self._storage = problem
        told = problem is not None and problem.name and \
            self._absence.name == problem.name
        for banner in self.storage_banners:
            if problem is not None:
                banner.set_title(disks.storage_text(problem))
                banner.set_button_label(
                    _('Mount') if problem.state == disks.UNMOUNTED
                    else None if problem.state == disks.UNPLUGGED
                    else _('Preferences'))
            banner.set_revealed(problem is not None and not told)

    def _on_storage_button(self) -> None:
        if self._storage is None:
            return
        if self._storage.state == disks.UNMOUNTED:
            self._mount(self._storage)
        else:
            self.window.get_application().activate_action('preferences')

    def _mount(self, absence: disks.Absence) -> None:
        if absence.volume is not None:
            disks.mount(absence, Gtk.MountOperation(parent=self.window),
                        self.window.toast)

    def _disks_changed(self, inserted: bool = False) -> None:
        """A disk or a card came or went."""
        self._check_cards(inserted)
        self._check_available()

    def absence_text(self, item: MediaItem) -> str:
        """Why the file of a media is not there."""
        if item.absence.state == disks.UNPLUGGED:
            return _('On “%s”, which is not plugged in.') \
                % item.absence.name
        if item.absence.state == disks.UNMOUNTED:
            return _('On “%s”, plugged in but not mounted.') \
                % item.absence.name
        if item.linked:
            return _('Its file was deleted or moved. Use “Link media…” to '
                     'find it again.')
        return _('Not on this computer: imported on another one. Use “Link '
                 'media…” if its file is here.')

    # -- integrity of the files --------------------------------------------

    def _verify(self) -> bool:
        """Read again, in the background, the files that are due."""
        if not self.window.get_visible():
            return GLib.SOURCE_REMOVE
        items = [(item.media, item.path) for item in self._items
                 if item.available and item.path is not None]
        checks = self.db.media_checks()
        todo = integrity.due(items, checks)
        if not todo:
            self._show_integrity(checks)
            return GLib.SOURCE_REMOVE
        total = sum(path.stat().st_size for _m, path in todo
                    if path.exists()) or 1
        stop = threading.Event()
        task = self.window.get_application().activity.add(
            _('Checking the files of %s') % self.project.title, stop.set)
        read = [0]
        db = self.db

        def progress(count: int) -> None:
            read[0] += count
            if read[0] % (64 * 1024 * 1024) < count:
                GLib.idle_add(task.update, read[0] / total, '')

        def work() -> None:
            found = []
            try:
                found = integrity.verify(todo, progress, stop.is_set)
            except Cancelled:
                pass
            GLib.idle_add(done, found)

        def done(found: list) -> bool:
            task.finish()
            stamp = now_iso()
            closed = self.window.get_application() is None
            if closed:      # the sound ones; the others, read next time
                found = [c for c in found if c.state == integrity.OK]
            else:
                self._accept_rewritten(found)
            db.set_media_checks([(c.uuid, c.size, c.mtime_ns, stamp,
                                  c.state) for c in found])
            if not closed:
                self._show_integrity(db.media_checks())
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()
        return GLib.SOURCE_REMOVE

    def _accept_rewritten(self, found: list) -> None:
        """Files a program wrote into since the import (Carnet, a photo
        editor, you): as they are now, they become the reference, without
        a word. Only damaged files are shown."""
        here = {item.media.uuid: item for item in self._items}
        changed = []
        for check in found:
            item = here.get(check.uuid)
            if check.state != integrity.REWRITTEN or item is None:
                continue
            self.renew([item])          # only its checksum changes
            item.media.checksum = check.checksum
            item.media.size = check.size
            changed.append(item.media)
            check.state = integrity.OK
        if changed:
            self.db.save_media(changed, touch=False)

    def _show_integrity(self, checks: dict) -> None:
        here = {item.media.uuid: item for item in self._items}
        before, self.broken = self.broken, {
            uuid for uuid, row in checks.items()
            if uuid in here and row['state'] == integrity.DAMAGED}
        if before != self.broken:
            self._checks_moved()
            for uuid in before ^ self.broken:
                if uuid in here:
                    here[uuid].version += 1
            self.panel.refresh_sound()
        damaged = len(self.broken)
        text = ngettext('%d file is damaged', '%d files are damaged',
                        damaged) % damaged if damaged else ''
        self.window.dashboard.show_integrity(
            _('%s since the import (Checks)') % text if damaged else '',
            serious=True)

    def accept_file(self, uuid: str) -> Callable[[], None] | None:
        """The damaged file as it is now becomes the reference, that of
        the import being kept; returns what takes it back."""
        item = next((i for i in self._items if i.media.uuid == uuid), None)
        if item is None or item.path is None:
            return None
        path, media = item.path, item.media
        before = integrity.Accepted(media.checksum, media.size)
        # Accepted twice, the import is still the first one.
        first = integrity.accepted(self.db, self.project.uuid).get(uuid)

        def work() -> None:
            try:
                stat = path.stat()
                total = checksum(path)
            except OSError:
                return
            GLib.idle_add(self._set_reference, uuid, total, stat.st_size,
                          stat.st_mtime_ns, integrity.OK, first or before)

        threading.Thread(target=work, daemon=True).start()
        return lambda: self._set_reference(uuid, *before[:2], 0,
                                           integrity.DAMAGED, first)

    def refuse_file(self, uuid: str) -> None:
        """A damaged file accepted before is to check again."""
        before = integrity.accepted(self.db, self.project.uuid).get(uuid)
        if before is not None:
            self._set_reference(uuid, *before[:2], 0, integrity.DAMAGED,
                                None)

    def _set_reference(self, uuid: str, total: str, size: int,
                       mtime_ns: int, state: str,
                       imported: integrity.Accepted | None) -> bool:
        """What the file of a media is compared to; `imported`: what it
        was, once a damaged one is accepted."""
        here = next((i for i in self._items if i.media.uuid == uuid), None)
        if here is None:
            return GLib.SOURCE_REMOVE
        self.renew([here])              # only its checksum changes
        here.media.checksum = total
        here.media.size = size
        self.db.save_media([here.media], touch=False)
        self.db.set_media_checks([(uuid, size, mtime_ns, now_iso(), state)])
        integrity.note_accepted(self.db, self.project.uuid, uuid, imported)
        self._show_integrity(self.db.media_checks())
        return GLib.SOURCE_REMOVE

    def replace_file(self, uuid: str, copy: Path,
                     say: Callable[[str], None],
                     refused: Callable[[], None] | None = None,
                     forced: bool = False) -> None:
        """A good copy takes the place of a damaged file, if it is the
        file that was imported, else `refused` is called; `forced`: the
        reporter wants it all the same. `say` tells how it went."""
        item = next((i for i in self._items if i.media.uuid == uuid), None)
        if item is None or item.path is None or uuid in self._replacing:
            return
        if not _same_kind(copy, item.path):
            say(_('Not the same kind of file'))
            return
        self._replacing.add(uuid)
        path, media, folder = item.path, item.media, self.loader.folder
        expected, size, kind = media.checksum, media.size, media.kind
        first = integrity.accepted(self.db, self.project.uuid).get(uuid)
        before = first or integrity.Accepted(expected, size)
        stop, read = threading.Event(), [0]
        task = self.window.get_application().activity.add(
            _('Replacing %s') % path.name, stop.set)

        def progress(count: int) -> None:
            read[0] += count
            if read[0] % (64 * 1024 * 1024) < count:
                GLib.idle_add(task.update,
                              min(1.0, read[0] / (2 * size or 1)), '')

        def work() -> None:
            stat, total, texture, told, info = None, '', None, '', {}
            try:
                stat, total = integrity.replace(
                    path, copy, expected, size, progress, stop.is_set,
                    _discard if forced else None)
            except Cancelled:
                pass
            except integrity.NotTheSame:
                if refused is not None:
                    GLib.idle_add(lambda: refused() and False)
                else:
                    told = _('Not the imported file: nothing changed')
            except OSError as error:
                told = _('Not replaced: %s') % (error.strerror or error)
            if stat is not None:
                # Another file may have been there before the good one.
                source = source_file(path, media_info)
                info = source.meta if source is not None else {}
                # The thumbnail may show the damaged one.
                thumb = make_thumbnail(path, kind, folder, uuid)
                try:
                    texture = Gdk.Texture.new_from_filename(str(thumb)) \
                        if thumb is not None else None
                except GLib.Error:
                    pass
            GLib.idle_add(done, stat, total, info, texture, told)

        def done(stat, total: str, info: dict, texture,
                 told: str) -> bool:
            task.finish()
            self._replacing.discard(uuid)
            if stat is not None:
                self.db.set_media_checks([(uuid, stat.st_size,
                                           stat.st_mtime_ns, now_iso(),
                                           integrity.OK)])
                self._take_other(uuid, info)
                if total == expected:
                    integrity.note_accepted(self.db, self.project.uuid, uuid,
                                            None)
                else:
                    self._set_reference(
                        uuid, total, stat.st_size, stat.st_mtime_ns,
                        integrity.OK, before._replace(replaced=True))
            if self.window.get_application() is None:
                return GLib.SOURCE_REMOVE
            if told:
                say(told)
            here = next((i for i in self._items
                         if i.media.uuid == uuid), None)
            if stat is None or here is None:
                return GLib.SOURCE_REMOVE
            if texture is not None:
                here.texture = texture
            # What was found of it may be of the damaged one.
            if self.photos is not None:
                self.photos.ask(self.project, [here.media])
            self._listen([here.media])
            self._show_integrity(self.db.media_checks())
            say(_('Replaced by the good copy') if total == expected
                else _('Replaced by another file'))
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _take_other(self, uuid: str, info: dict) -> None:
        """The size and length of the file put in place of its own."""
        here = next((i for i in self._items if i.media.uuid == uuid), None)
        if here is not None:
            self.renew([here])
            for name in ('width', 'height', 'duration'):
                if info.get(name):
                    setattr(here.media, name, info[name])
            self.db.save_media([here.media], touch=False)

    def _in_mirror(self, root: str) -> bool:
        """Whether the media folder is a mirror's, filled by Carnet from
        another computer: nothing there is adopted."""
        cloud = getattr(self.window.get_application(), 'cloud', None)
        return cloud is not None and cloud.in_mirror(root)

    def _changes_found(self, changes: Changes, moved: dict[str, str],
                       missing: list[MediaItem],
                       checked: list[MediaItem],
                       outside: list[xmp_watch.Outside] = ()) -> bool:
        self._looking = False
        if self.window.get_application() is None:
            return GLib.SOURCE_REMOVE   # closed since: seen next time
        self._take_outside(outside)
        if moved:
            self.db.set_media_paths(moved)
            for item in checked:
                if item.media.uuid in moved:
                    item.path = Path(moved[item.media.uuid])
        self._show_missing(missing, checked)
        self._show_found(changes)
        if moved:
            self.window.toast(ngettext('%d moved file followed',
                                       '%d moved files followed',
                                       len(moved)) % len(moved))
            self._fill_days()
            self._fill_filters()
            self._refilter()
        if self._look_again or changes.settling:
            GLib.timeout_add_seconds(
                2 if self._look_again else 25, self._look_later)
        return GLib.SOURCE_REMOVE

    # -- files added by hand ----------------------------------------------

    def _show_found(self, changes: Changes) -> None:
        """Offer the files copied into the folders of the reportage."""
        before = set(self._found)
        self._found = {} if self._importing or self._adding else {
            path: changes.roots[path] for path in changes.new}
        count = len(self._found)
        title = ngettext('%d file added by hand', '%d files added by hand',
                         count) % count
        for banner in self.found_banners:
            banner.set_title(title)
            banner.set_revealed(count > 0)
        stack = getattr(self.window, 'stack', None)
        if set(self._found) - before and stack is not None and \
                stack.get_visible_child() is not self:
            toast = Adw.Toast(title=title, button_label=_('Look…'),
                              timeout=10)
            toast.connect('button-clicked', lambda _t: (
                stack.set_visible_child_name('media'), self.look_at_found()))
            self.window.toast_overlay.add_toast(toast)

    def look_at_found(self) -> None:
        """The files added by hand, to import or to leave."""
        if self._found:
            FoundFiles(list(self._found), self.take_found,
                       self._leave_found).present(self.window)

    def _leave_found(self, paths: list[Path]) -> None:
        keys = leave_out(self.db, self.project, paths)
        self._check_available()
        toast = Adw.Toast(
            title=ngettext('%d file will not be offered again',
                           '%d files will not be offered again',
                           len(paths)) % len(paths),
            button_label=_('Undo'))
        toast.connect('button-clicked', lambda _t: (
            take_back(self.db, self.project, keys),
            self._check_available()))
        self.window.toast_overlay.add_toast(toast)

    def take_found(self, paths: list[Path]) -> None:
        """Make media of these files, where they are."""
        project = self.project
        # Another reportage may have taken them since they were found.
        taken = others_files(self.db, project)
        wanted = [(path, self._found[path]) for path in paths
                  if path in self._found and path not in taken]
        if not wanted or self._adding:
            self._check_available()
            return
        self._adding = True
        for banner in self.found_banners:
            banner.set_revealed(False)
        stop = threading.Event()
        task = self.window.get_application().activity.add(
            ngettext('Importing %d file', 'Importing %d files',
                     len(wanted)) % len(wanted), stop.set)
        names = {item.media.rel_path for item in self._items}
        thumbs = self.window.thumbnails_dir

        def work() -> None:
            new: list[tuple[Media, str]] = []
            for done, (path, root) in enumerate(wanted, 1):
                if stop.is_set():
                    break
                try:
                    source = source_file(path, media_info)
                    if source is None:
                        continue
                    found = make_media(
                        source, project.id, root,
                        path.relative_to(root).as_posix(),
                        checksum(path, cancelled=stop.is_set), thumbs)
                except Cancelled:
                    break
                except (OSError, ValueError) as error:
                    print(f'carnet: {path} not imported: {error}',
                          file=sys.stderr)
                    continue
                # A name in the project another media has, in another
                # folder: the file keeps its own.
                found.rel_path = free_name(found.rel_path, names)
                names.add(found.rel_path)
                new.append((found, str(path)))
                GLib.idle_add(task.update, done / len(wanted), path.name)
            GLib.idle_add(finished, new)

        def finished(new: list[tuple[Media, str]]) -> bool:
            task.finish()
            self._adding = False
            if self.window.get_application() is None:
                return GLib.SOURCE_REMOVE       # closed: offered again
            for media, path in new:
                self._on_imported(media, path)
            self._offer_locating({media.uuid for media, _path in new})
            self._listen(media for media, _path in new)
            self.window.toast(ngettext('%d file imported',
                                       '%d files imported', len(new))
                              % len(new))
            self._fill_days()
            self._fill_filters()
            self._refilter()
            self._check_available()
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _take_outside(self, outside: list[xmp_watch.Outside]) -> None:
        """Take what a RAW editor wrote into XMP files (rating, label,
        keywords, caption); the other style of sidecar follows."""
        by_uuid = {item.media.uuid: item for item in self._items}
        taken = []
        for change in outside:
            item = by_uuid.get(change.uuid)
            if item is not None:
                self.renew([item])
                xmp_watch.apply(item.media, change)
                taken.append(item)
        if not taken:
            return
        self.save(taken)
        self._fill_filters()
        self.window.toast(taken_message(
            [c for c in outside if c.uuid in by_uuid]))

    def _look_later(self) -> bool:
        if self.window.get_visible():
            self._check_available()
        return GLib.SOURCE_REMOVE

    def _on_tick(self) -> bool:
        if not self.window.get_visible():
            return GLib.SOURCE_REMOVE        # the window was closed
        if self.window.is_active():
            self._check_available()
        return GLib.SOURCE_CONTINUE

    def _on_active(self, window, _param) -> None:
        now = GLib.get_monotonic_time()
        if window.is_active() and now - self._looked_at > 20_000_000:
            self._looked_at = now
            self._check_available()

    def _show_missing(self, missing: list[MediaItem],
                      checked: list[MediaItem]) -> bool:
        absent = set(map(id, missing))
        shown = set(map(id, self.panel._items))
        changed = back = False
        for item in checked:
            available = id(item) not in absent
            if item.available != available:
                item.available = available
                back = back or available
                changed = changed or id(item) in shown
        # Where each media was seen is noted: a file gone since is then
        # told from one that never was on this computer.
        linked = self.db.media_paths([item.media for item in checked])
        seen = {item.media.uuid: str(item.path) for item in checked
                if id(item) not in absent and item.path is not None
                and item.media.uuid not in linked}
        if seen:
            self.db.set_media_paths(seen)
        disks.remember(self.db, [
            *disks.chosen_folders(self.db), *seen.values(),
            *(disk.path for disk in load_disks(self.db)),
            *(linked[item.media.uuid] for item in checked
              if id(item) not in absent and item.media.uuid in linked)])
        now = disks.Disks(self.db)
        for item in checked:
            before, item.absence = item.absence, disks.Absence()
            if id(item) in absent:
                item.absence = now.absence(item.path) \
                    if item.path is not None else disks.Absence()
                item.linked = item.media.uuid in linked
            if item.absence.state != before.state:
                changed = changed or id(item) in shown
        self._tell_missing(missing)
        self._tell_storage(now)
        if changed:     # never rebuilt for nothing (it loses what is typed)
            self.panel.refresh()
        self._show_copies()
        self.loader.retry()
        if back:
            self._listen()      # and the videos not checked yet
        return GLib.SOURCE_REMOVE

    def _fill_days(self) -> None:
        self.days.remove_all()
        counts: dict[str, int] = {}
        for item in self._items:
            if item.raw is None:
                counts[item.media.day] = counts.get(item.media.day, 0) + 1
        self.days.append(self._day_row(None, _('Whole reportage'),
                                       sum(counts.values())))
        project = self.project
        for day in sorted(counts):
            label = day_label(day, project.start_date, project.end_date)
            self.days.append(self._day_row(day, label, counts[day]))
        self.calendar.set_period(
            date.fromisoformat(project.start_date)
            if project.start_date else None,
            date.fromisoformat(project.end_date)
            if project.end_date else None)
        self.calendar.set_busy({date.fromisoformat(d) for d in counts if d})
        if self._day not in counts:
            self._day = None
        self._select_day_row()

    @staticmethod
    def _day_row(day: str | None, label: str, count: int) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=12, margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        box.append(Gtk.Label(label=label, xalign=0, hexpand=True,
                             ellipsize=Pango.EllipsizeMode.END))
        box.append(Gtk.Label(label=str(count),
                             css_classes=['dim-label', 'numeric']))
        row = Gtk.ListBoxRow(child=box)
        row.day = day
        return row

    def _select_day_row(self) -> None:
        index = 0
        while (row := self.days.get_row_at_index(index)) is not None:
            if row.day == self._day:
                self.days.select_row(row)
                return
            index += 1

    @property
    def exposures(self):
        """Reads how the photos were taken (an ExposuresService)."""
        return getattr(self.window.get_application(), 'exposures', None)

    def _reading(self) -> bool:
        return self.exposures is not None and \
            self.exposures.busy(self.project)

    def _exposures_changed(self, _service, project_uuid: str) -> None:
        if project_uuid == self.project.uuid:
            self._shot = None
            self._fill_filters()
            self._refilter()

    def _fill_filters(self) -> None:
        """What the filters offer: what the media of the project have."""
        if self._shot is None:
            self._shot = self.exposures.found(self.project) \
                if self.exposures is not None else {}
        self.bar.learn([item.media for item in self._items], self._people,
                       self._shot)
        self._texts = {}
        self._answer()

    # -- a question -------------------------------------------------------

    def ask(self, text: str) -> None:
        """Show the media that answer a question (see `media_question`).
        What is not a name, a place, a date… is also looked for by its
        meaning, when its model is there: loaded for this question."""
        self._close = set()
        self.filters.question = media_question.understand(
            text, [item.media for item in self._items], self._people) \
            if text else None
        if self.filters.question and self.filters.question.days is not None \
                and self._day is not None:
            self._day = None            # it says the days itself
            self._select_day_row()
        self._answer()
        self._refilter()
        self._look_near()

    def _answer(self) -> None:
        question = self.filters.question
        if question is None:
            return
        # Read again: a name or a place may have changed.
        self.filters.question = question = media_question.understand(
            question.text, [item.media for item in self._items],
            self._people)
        if question.words and not self._texts:
            said = {t.media_uuid: ' '.join(p[2] for p in t.parts())
                    for t in self.db.transcripts(self.project.id)}
            self._texts = {
                item.media.uuid: f'{self._text_of(item)} '
                f'{fold(said.get(item.media.uuid, ""))}'
                for item in self._items}
        self.filters.answer = question.answer(
            [item.media for item in self._items],
            lambda media: self._texts.get(media.uuid, ''), self._close)

    def _look_near(self) -> None:
        question = self.filters.question
        service = getattr(self.window.get_application(), 'transcriber', None)
        if question is None or not question.words or service is None or \
                meaning.program() is None:
            return
        model = transcription.model_path(
            service.models_folder, meaning.MODEL.name, meaning.MODEL.magic)
        found = media_question.passages(self.db, self.project) \
            if model is not None else []
        if not found:
            return
        store = service.data_dir / 'meaning.db'

        def work() -> None:
            try:
                close = media_question.near(model, store, found,
                                            question.rest)
            except (meaning.MeaningError, OSError, sqlite3.Error):
                return                  # the words have answered
            GLib.idle_add(self._found_near, question.text, close)

        threading.Thread(target=work, daemon=True).start()

    def _found_near(self, text: str, close: set[str]) -> bool:
        question = self.filters.question
        if question is not None and question.text == text and close:
            self._close = close
            self._answer()
            self._refilter()
        return GLib.SOURCE_REMOVE

    # -- days and filters -------------------------------------------------

    def _on_day_row(self, _list, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        self.filters.text = ''
        self._day = row.day
        if row.day:
            self.calendar.select(date.fromisoformat(row.day), emit=False)
        self._refilter()

    def _on_calendar_day(self, calendar: MonthCalendar) -> None:
        self.filters.text = ''
        self._day = calendar.selected.isoformat()
        self._select_day_row()
        if self.days.get_selected_row() is not None and \
                self.days.get_selected_row().day != self._day:
            self.days.unselect_all()
        self._refilter()

    def _clear_filters(self) -> None:
        """Everything of the day shown, whatever was chosen."""
        self.filters.clear()

    def show_filtered(self, day: str | None, kind: str | None = None,
                      person: int | None = None, text: str = '') -> None:
        """Show the media of a day (from the dashboard): of a kind, of
        a person, or matching a text (a place)."""
        self._clear_filters()
        if kind in (PHOTO, VIDEO, AUDIO):
            self.filters.kind = kind
        if person in self._people:
            self.filters.choose(PEOPLE, {person})
        self._day = day
        self._select_day_row()
        if day:
            self.calendar.select(date.fromisoformat(day), emit=False)
        self.filters.text = text    # after the day: choosing one clears it
        self._refilter()

    def show_person(self, person_id: int) -> None:
        """Show the media where a person appears (from the People tab)."""
        self._day = None
        self._select_day_row()
        self._clear_filters()
        if person_id in self._people:
            self.filters.choose(PEOPLE, {person_id})
        self._refilter()

    def _matches(self, item: MediaItem) -> bool:
        if item.raw is not None:
            return False                # shown by its RAW
        media = item.media
        if self._day is not None and media.day != self._day:
            return False
        if not self.filters.matches(media):
            return False
        needle = fold(self.filters.text.strip())
        if needle:
            haystack = self._text_of(item)
            return all(word in haystack for word in needle.split())
        return True

    def _text_of(self, item: MediaItem) -> str:
        """What is written of a media, folded."""
        media = item.media
        return fold(' '.join([
            media.original_name, Path(media.rel_path).name,
            *[Path(c.media.rel_path).name for c in item.copies],
            media.caption, media.place, media.camera, media.lens,
            gear_name(media.camera), gear_name(media.lens),
            category_label(media.category), *media.tags,
            *[self._people.get(p, '') for p in media.people]]))

    def _refilter(self) -> None:
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self.bar.show_chosen()
        self.bar.look_at([
            item.media for item in self._items if item.raw is None
            and self._day in (None, item.media.day)])
        self._update_count()

    def _resort(self) -> None:
        """The order asked for; what is selected stays so."""
        chosen = {id(item) for item in self.selected_items()}
        media = [item.media for item in self._items]
        if (self.bar.sort, self.bar.backwards) == (TAKEN, False):
            self.sorted.set_sorter(None)
        else:
            self._ranks = ranks(media, self.bar.sort, self.bar.backwards)
            self.sorted.set_sorter(Gtk.CustomSorter.new(self._compare))
        places = Gtk.Bitset.new_empty()
        for place, item in enumerate(self.shown_media()):
            if id(item) in chosen:
                places.add(place)
        if chosen:
            self.selection.set_selection(places, places)
        if self.selection.get_n_items():
            self.grid.scroll_to(0, Gtk.ListScrollFlags.NONE, None)

    def _compare(self, one: MediaItem, other: MediaItem, _data) -> int:
        last = len(self._ranks)         # imported since: at the end
        first, second = (self._ranks.get(item.media.uuid, last)
                         for item in (one, other))
        return (first > second) - (first < second)

    def _shown_changed(self) -> None:
        """Media shown or hidden (a filter, a day, a reload): those hidden
        leave the selection without a word from GTK; the panel follows,
        so that nothing done there touches a media no longer shown."""
        self._update_count()
        # Once things settle: never in the middle of the sheet saving
        # (its save refilters) or of GTK updating the selection.
        if not getattr(self, '_shown_pending', 0):
            self._shown_pending = GLib.idle_add(self._follow_shown)

    def _follow_shown(self) -> bool:
        self._shown_pending = 0
        if getattr(self, 'panel', None) is not None and \
                [id(i) for i in self.selected_items()] != \
                [id(i) for i in self.panel.shown_items()]:
            self._on_selection()
        return GLib.SOURCE_REMOVE

    def _update_count(self) -> None:
        shown = self.selection.get_n_items()
        self.count.set_label(count_text(self.filters.kind, shown))
        self.no_match.set_visible(shown == 0 and bool(self._items))
        self.grid_scroll.set_visible(shown > 0 or not self._items)

    # -- grid -------------------------------------------------------------

    def _setup_cell(self, _factory, list_item: Gtk.ListItem) -> None:
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                              can_shrink=True)
        icon = Gtk.Image(pixel_size=32, halign=Gtk.Align.CENTER,
                         valign=Gtk.Align.CENTER, css_classes=['dim-label'])
        badge_text = Gtk.Label(css_classes=['numeric'])
        badge = Gtk.Box(halign=Gtk.Align.START, valign=Gtk.Align.END,
                        margin_start=6, margin_bottom=6,
                        css_classes=['media-badge'])
        badge.append(badge_text)
        # What it is, at a glance: photo, video or sound.
        badge_icon = Gtk.Image(pixel_size=14, halign=Gtk.Align.END,
                               valign=Gtk.Align.END, margin_end=6,
                               margin_bottom=6, css_classes=['media-kind'])
        missing = Gtk.Image(icon_name='image-missing-symbolic',
                            halign=Gtk.Align.END, valign=Gtk.Align.START,
                            margin_top=6, margin_end=6,
                            css_classes=['media-missing'],
                            tooltip_text=_('Not on this computer'))
        # Of its own shape, however wide the column.
        overlay = Gtk.Overlay(child=picture, overflow=Gtk.Overflow.HIDDEN,
                              halign=Gtk.Align.CENTER,
                              css_classes=['media-thumb'])
        # The colour label: a band over the bottom of the picture, seen
        # whatever its shape.
        band = Gtk.Box(valign=Gtk.Align.END, height_request=5,
                       visible=False, css_classes=['label-band'])
        # Someone in it asked for anonymity: a danger sign.
        danger = anonymity_mark()
        veiled = veil_mark()
        # A badge or a page photographed to remember a name.
        note = Gtk.Label(halign=Gtk.Align.CENTER, valign=Gtk.Align.START,
                         margin_top=6, visible=False,
                         css_classes=['note-badge'])
        # What is wrong with its sound.
        sound = Gtk.Box(spacing=4, halign=Gtk.Align.CENTER,
                        valign=Gtk.Align.START, margin_top=6, visible=False,
                        css_classes=['sound-badge'])
        sound.append(Gtk.Image(pixel_size=13))
        sound.append(Gtk.Label())
        for widget in (veiled, icon, band, badge, badge_icon, missing,
                       danger, note, sound):
            overlay.add_overlay(widget)
        name = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE,
                         max_width_chars=18,
                         css_classes=['caption', 'dim-label'])
        cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                       margin_top=4, margin_bottom=4, margin_start=4,
                       margin_end=4)
        cell.append(overlay)
        cell.append(name)
        cell.parts = (picture, icon, badge, badge_icon, badge_text, missing,
                      name, overlay)
        cell.band = band
        cell.danger = danger
        cell.veiled = veiled
        cell.note = note
        cell.sound = sound
        cell.handlers = []
        self._cells.add(cell)
        self._size_cell(cell)
        # A right click (or a long press): what can be done with it.
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect('pressed', lambda _g, _n, x, y, c=cell:
                      self._context_menu(c, x, y))
        cell.add_controller(click)
        press = Gtk.GestureLongPress(touch_only=True)
        press.connect('pressed', lambda _g, x, y, c=cell:
                      self._context_menu(c, x, y))
        cell.add_controller(press)
        list_item.set_child(cell)

    def _teardown_cell(self, _factory, list_item: Gtk.ListItem) -> None:
        self._cells.discard(list_item.get_child())

    def _size_cell(self, cell: Gtk.Box) -> None:
        cell.parts[-1].set_size_request(self._thumb, round(self._thumb / SHAPE))

    def _least_columns(self) -> int:
        """Big thumbnails do not widen the window."""
        return 2 if self._thumb <= THUMB else 1

    def _on_size_event(self, controller, _event) -> bool:
        """A double click gives the usual size."""
        event = controller.get_current_event()      # the other is None
        if event is None or event.get_event_type() != Gdk.EventType.BUTTON_PRESS or \
                event.get_button() != Gdk.BUTTON_PRIMARY:
            return Gdk.EVENT_PROPAGATE
        before, self._size_pressed = self._size_pressed, event.get_time()
        if not before or self._size_pressed - before > \
                self.get_settings().props.gtk_double_click_time:
            return Gdk.EVENT_PROPAGATE
        self._size_pressed = 0
        self.size.set_value(THUMB)
        return Gdk.EVENT_STOP

    def _on_size(self, scale: Gtk.Scale) -> None:
        size = thumb_size(scale.get_value())
        if size == self._thumb:
            return
        self._thumb = size
        self.db.set_setting('media_thumb_size', str(size))
        self.grid.set_min_columns(self._least_columns())
        for cell in self._cells:
            self._size_cell(cell)

    def _bind_cell(self, _factory, list_item: Gtk.ListItem) -> None:
        cell = list_item.get_child()
        item: MediaItem = list_item.get_item()
        media = item.media

        def update(*_args) -> None:
            (picture, icon, badge, badge_icon, badge_text, missing, name,
             overlay) = cell.parts
            picture.set_paintable(item.texture)
            # Always whole, never cropped: between bars when it has not
            # the shape of the thumbnail (3:2). A sound's drawing fills it.
            picture.set_content_fit(
                Gtk.ContentFit.COVER if media.kind == AUDIO
                else Gtk.ContentFit.CONTAIN)
            if media.kind != AUDIO and item.texture is not None and abs(
                    item.texture.get_intrinsic_aspect_ratio()
                    - SHAPE) > 0.03:
                overlay.add_css_class('letterbox')
            else:
                overlay.remove_css_class('letterbox')
            unavailable = item.no_preview and item.texture is None
            icon.set_from_icon_name('image-missing-symbolic'
                                    if unavailable
                                    else KIND_ICONS[media.kind])
            icon.set_tooltip_text(_('Preview unavailable')
                                  if unavailable else None)
            icon.set_visible(item.texture is None)
            text = []
            if media.kind != PHOTO and media.duration:
                text.append(duration_text(media.duration))
            if media.rating > 0:
                text.append('★' * media.rating)
            elif media.rating < 0:
                text.append('✕')
            if item.pair_name:
                text.append(item.pair_name)
            cell.band.set_visible(bool(media.label))
            cell.band.set_css_classes(['label-band', f'band-{media.label}']
                                      if media.label else ['label-band'])
            if media.rating < 0:
                overlay.add_css_class('rejected')
            else:
                overlay.remove_css_class('rejected')
            badge_icon.set_from_icon_name(KIND_ICONS[media.kind])
            badge_icon.set_tooltip_text(kind_name(media.kind))
            badge_text.set_label(' '.join(text))
            badge.set_visible(bool(text))
            missing.set_visible(not item.available)
            cell.danger.set_visible(bool(self.protected_names(media)))
            veil(picture, media.veiled)
            cell.veiled.set_visible(media.veiled
                                    and item.texture is not None)
            cell.note.set_label(state_of(media))
            cell.note.set_visible(bool(state_of(media)))
            self._show_sound_badge(cell.sound, media)
            if item.available:
                overlay.remove_css_class('unavailable')
            else:
                overlay.add_css_class('unavailable')
            name.set_label(Path(media.rel_path).name)
            cell.set_tooltip_text(_tooltip(media))

        cell.handlers = [item.connect('notify::texture', update),
                         item.connect('notify::available', update),
                         item.connect('notify::version', update)]
        cell.item = item
        update()
        self.loader.request(item)

    def _show_sound_badge(self, badge: Gtk.Box, media: Media) -> None:
        video = self._checks.bad_video(media.uuid) \
            if self._checks is not None else None
        if video is not None or media.uuid in self.broken:
            badge.get_first_child().set_from_icon_name(
                'dialog-warning-symbolic')
            badge.get_last_child().set_label(
                video_problem(video) if video is not None
                else _('Damaged'))
            badge.set_visible(True)
            return
        view = self._sound_view
        wrong = view.problems(media.uuid) if view is not None and \
            not view.state(media.uuid) else []
        badge.set_visible(bool(wrong))
        if wrong:
            badge.get_first_child().set_from_icon_name(
                SOUND_ICONS[wrong[0].kind])
            badge.get_last_child().set_label(problem_name(wrong[0].kind))
        elif self._checks is not None:
            looks = self._checks.looks(media.uuid)
            told = look_name(looks[0]) if looks else \
                self._checks.odd(media.uuid)
            if told:
                badge.get_first_child().set_from_icon_name(
                    'camera-video-symbolic')
                badge.get_last_child().set_label(told)
                badge.set_visible(True)

    @staticmethod
    def _unbind_cell(_factory, list_item: Gtk.ListItem) -> None:
        cell = list_item.get_child()
        item = getattr(cell, 'item', None)
        for handler in cell.handlers:
            item.disconnect(handler)
        cell.handlers = []
        cell.item = None

    def select_uuid(self, uuid: str, on_its_day: bool = False) -> None:
        """Select a media, whatever the filters: among all (the global
        search), or `on_its_day`, among those of its day (from the
        dashboard, the map)."""
        found = next((i for i in self._items if i.media.uuid == uuid), None)
        if found is not None and found.raw is not None:
            found = found.raw           # its JPEG is not shown
            uuid = found.media.uuid
        self._day = found.media.day or None \
            if on_its_day and found is not None else None
        self._select_day_row()
        if self._day:
            self.calendar.select(date.fromisoformat(self._day), emit=False)
        elif self.days.get_row_at_index(0) is not None:
            self.days.select_row(self.days.get_row_at_index(0))
        self._clear_filters()
        self._refilter()
        model = self.selection.get_model()
        for position in range(model.get_n_items()):
            if model.get_item(position).media.uuid == uuid:
                self.selection.select_item(position, True)
                self.grid.scroll_to(position, Gtk.ListScrollFlags.FOCUS,
                                    None)
                return

    def shown_media(self) -> list[MediaItem]:
        """The media of the grid, in its order."""
        model = self.selection.get_model()
        return [model.get_item(place) for place in
                range(model.get_n_items())]

    def select_item(self, item: MediaItem) -> None:
        """Select a media of the grid, alone, and show it."""
        for place, one in enumerate(self.shown_media()):
            if one is item:
                self.selection.select_item(place, True)
                self.grid.scroll_to(place, Gtk.ListScrollFlags.NONE, None)
                return

    # -- right click --------------------------------------------------------

    def _context_menu(self, cell, x: float, y: float) -> None:
        item = getattr(cell, 'item', None)
        if item is None:
            return
        if item not in self.selected_items():     # it alone, then
            model = self.selection.get_model()
            for position in range(model.get_n_items()):
                if model.get_item(position) is item:
                    self.selection.select_item(position, True)
                    break
        self.item_menu(self.selected_items(), cell, x, y)

    def item_menu(self, items: list[MediaItem], parent: Gtk.Widget,
                  x: float, y: float) -> None:
        """What can be done with these media (a right click on them, the
        menu of the panel): only what the panel does not offer."""
        single = items[0] if len(items) == 1 else None
        here = [i for i in items if i.available and i.path is not None]
        menu = Gio.Menu()
        if single is not None and single in here:
            first = Gio.Menu()
            first.append(_('Open'), 'item.open')
            first.append(_('Copy the path'), 'item.path')
            menu.append_section(None, first)
        marks = Gio.Menu()
        pictures = [i for i in items if i.media.kind != AUDIO]
        hide = not all(i.media.veiled for i in pictures)
        if pictures:
            marks.append(_('Hide (blurred on screen)') if hide
                         else _('Show'), 'item.veil')
        if single is not None and single.media.kind == PHOTO and \
                single.media.note not in (FOUND, NOTE):
            marks.append(_('This is a note…'), 'item.note')
        menu.append_section(None, marks)
        files = Gio.Menu()
        # Written as they are described, unless that is off.
        if self.db.get_setting('write_metadata_auto', '1') != '1' and any(
                written_for(i.media.kind) for i in here):
            files.append(_('Write metadata'), 'item.write')
        # Removing is drawn in red (a widget of its own: a menu's items
        # cannot be coloured).
        forget = Gio.MenuItem()
        forget.set_attribute_value('custom', GLib.Variant('s', 'forget'))
        files.append_item(forget)
        menu.append_section(None, files)

        group = Gio.SimpleActionGroup()

        def add(name: str, callback) -> None:
            action = Gio.SimpleAction(name=name)
            action.connect('activate', lambda _a, value: callback(value))
            group.add_action(action)

        add('open', lambda _v: self.open_item(single))
        add('path', lambda _v: self.get_clipboard().set(str(single.path)))
        add('note', lambda _v: (self.panel.flush(),
                                open_notes(self, [single])))
        add('veil', lambda _v: self.veil(pictures, hide))
        add('write', lambda _v: self.write_metadata(here))
        popover = Gtk.PopoverMenu.new_from_model(menu)
        popover.insert_action_group('item', group)
        remove = Gtk.Button(
            child=Gtk.Label(
                label=_('Remove from the project…') if single is not None
                else ngettext('Remove %d media from the project…',
                              'Remove %d media from the project…',
                              len(items)) % len(items), xalign=0),
            css_classes=['flat', 'menu-destructive'], hexpand=True)
        remove.connect('clicked', lambda _b: (popover.popdown(),
                                              self.forget(items)))
        popover.add_child(remove, 'forget')
        popover.set_parent(parent)
        popover.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.connect('closed', lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def veil(self, items: list[MediaItem], on: bool) -> None:
        """Blur hard photos and videos on the screen, or show them."""
        self.renew(items)
        for item in items:
            item.media.veiled = on
        self.save(items)
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.veiled_changed()

    def place_on_map(self, items: list[MediaItem]) -> None:
        """Place media by hand on a map (no GPS, no track)."""
        if not items:
            return
        self.panel.flush()
        from .map_page import PlaceDialog
        PlaceDialog(self, items).present(self.window)

    def place_items(self, items: list[MediaItem], lat: float,
                    lon: float) -> None:
        """Their new position, written into the files at once; their
        town and country too where none was given."""
        self.renew(items)
        for item in items:
            item.media.latitude, item.media.longitude = lat, lon
            item.media.position_source = HAND
        uuids = [item.media.uuid for item in items]
        self.db.forget_place_named(uuids)
        self.fill_places([item.media for item in items])
        self.save(items, write=True)
        self.panel.show(self.selected_items())
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.map.refresh()
        self.window.toast(ngettext('%d media placed on the map',
                                   '%d media placed on the map',
                                   len(items)) % len(items))

    def _show_on_map(self, item: MediaItem) -> None:
        from .map_page import MapWindow
        window = MapWindow(self.window)
        window.page.set_day(item.media.day or None)
        window.present()
        GLib.timeout_add(300, lambda: window.page._go_to(
            item.media.latitude, item.media.longitude, 15) or False)

    def selected_items(self) -> list[MediaItem]:
        bitset = self.selection.get_selection()
        model = self.selection.get_model()
        return [model.get_item(bitset.get_nth(i))
                for i in range(bitset.get_size())]

    def _on_selection(self) -> None:
        items = self.selected_items()
        self.panel.show(items)
        self._show_panel()

    def _show_panel(self) -> None:
        """Shown while something is selected. Not before this page has its
        size: opened in the very moment the page is first shown (a media
        looked for from elsewhere), Adwaita slides the panel over a width
        it does not know, and gives the grid a negative one."""
        if self.details.get_width() > 0 or not self.selected_items():
            self.details.set_show_sidebar(bool(self.selected_items()))
        elif not self._panel_waits:
            self._panel_waits = True
            self.details.add_tick_callback(self._on_sized)

    def _on_sized(self, _details, _clock) -> bool:
        if self.details.get_width() <= 0:
            return GLib.SOURCE_CONTINUE
        self._panel_waits = False
        self._show_panel()
        return GLib.SOURCE_REMOVE

    def _on_activate(self, _grid, position: int) -> None:
        item = self.selection.get_model().get_item(position)
        self.open_item(item)

    def open_item(self, item: MediaItem, window=None,
                  choice: str | None = None) -> None:
        """Open with the application chosen for this kind of file, or
        with `choice` this once. `window`: the one it is asked from."""
        window = window or self.window
        self._when_openable(item, window,
                            lambda: self._open(item, window, choice))

    def open_item_with(self, item: MediaItem, window) -> None:
        """Open with any application, which is then remembered."""
        kind = kind_of_media(item.media)

        def chosen(choice: str) -> None:
            remember(self.db, kind, choice)
            self._open(item, window, choice)
        self._when_openable(item, window, lambda: ApplicationDialog(
            kind, chosen).present(window))

    def _when_openable(self, item: MediaItem, window, then) -> None:
        """A file that is there and, veiled, that may be shown."""
        if item.path is None or not item.path.exists():
            window.toast(self.absence_text(item))
            return
        if item.media.veiled:
            dialog = Adw.AlertDialog(
                heading=_('Open this hidden media?'),
                body=_('It will be shown as it is, not blurred, and with '
                       'its sound if it is a video.'))
            dialog.add_response('cancel', _('Cancel'))
            dialog.add_response('open', _('Open'))
            dialog.set_close_response('cancel')
            dialog.connect('response', lambda _d, answer: then()
                           if answer == 'open' else None)
            dialog.present(window)
            return
        then()

    def _open(self, item: MediaItem, window, choice: str | None) -> None:
        self.panel.pause()              # not played twice at once
        kind = kind_of_media(item.media)
        if choice is None:
            choice = self.db.get_setting(f'open_with_{kind}')
        open_media(window, item.path, kind, choice)

    def show_in_folder(self, item: MediaItem) -> None:
        if item.path is not None and item.path.exists():
            Gtk.FileLauncher.new(Gio.File.new_for_path(
                str(item.path))).open_containing_folder(self.window, None,
                                                        None)

    # -- import -----------------------------------------------------------

    def _check_cards(self, inserted: bool = False) -> None:
        """Offer to import a card (camera, sound recorder…) just inserted,
        or a phone just plugged in, which is not read to know (slow);
        never an external disk, nor the one of the media library.

        Nothing is imported without the person asking: a banner in this
        tab and, from the other tabs, a notice with an Import button.
        """
        library = library_folders(self.db, self.project)
        cards = [(name, path) for name, path, card
                 in removable_sources(library)
                 if card and (cable_of(path) or looks_like_card(path))]
        self._card = cards[0][1] if cards else None
        title = ''
        if cards:
            title = (_('“%s” plugged in') if cable_of(cards[0][1])
                     else _('Memory card “%s” inserted')) % cards[0][0]
        for banner in (self.card_banner, self.empty_banner):
            if cards:
                banner.set_title(title)
            banner.set_revealed(bool(cards))
        if inserted and cards and \
                self.window.stack.get_visible_child() is not self:
            toast = Adw.Toast(
                title=title,
                button_label=_('Import…'), timeout=10)
            card = cards[0][1]
            toast.connect('button-clicked',
                          lambda _toast: self._import_from_toast(card))
            self.window.toast_overlay.add_toast(toast)

    def _import_from_toast(self, card: Path) -> None:
        self.window.stack.set_visible_child_name('media')
        self.import_media(card)

    def import_media(self, source: Path | None = None) -> None:
        ImportDialog(self.window, self._start_import,
                     source=source).present(self.window)

    def _start_import(self, files, root, templates, counters, mount) -> None:
        self.card_banner.set_revealed(False)
        self.empty_banner.set_revealed(False)
        self._importing = True      # its files are not new ones
        self._import_roots = root
        self._imported_now: set[str] = set()
        ProgressDialog(self.window, files, root, templates, counters, mount,
                       self._on_imported,
                       self._import_finished,
                       page=self).present(self.window)

    def _import_finished(self) -> None:
        self._importing = False
        now = getattr(self, '_imported_now', set())
        self.refresh()
        self._listen(i.media for i in self._items if i.media.uuid in now)
        map_page = getattr(self.window, 'map', None)
        if map_page is not None:
            map_page.refresh()      # its media, and those it cannot place
        self._offer_locating(getattr(self, '_imported_now', set()))
        self._imported_now = set()

    def _offer_locating(self, uuids: set[str]) -> None:
        """New media without a position the GPS tracks would place: the
        map offers it (see `MapPage.offer_locating`)."""
        map_page = getattr(self.window, 'map', None)
        if uuids and map_page is not None:
            map_page.offer_locating(uuids)

    def _on_imported(self, media: Media, path: str | None = None) -> None:
        self.fill_places([media])
        self.db.save_media(media)
        if written_for(media.kind):     # what it says inside: read once
            self.db.set_written({media.uuid: NEW})
        # Where it was stored, whatever the Preferences say later.
        if path is None and media.kind in self._import_roots:
            path = str(Path(self._import_roots[media.kind])
                       / media.rel_path)
        if path is not None:
            self.db.set_media_paths({media.uuid: path})
        if self._importing:
            getattr(self, '_imported_now', set()).add(media.uuid)
        if self.get_visible_child_name() == 'empty':
            self.set_visible_child_name('media')
        roots = self.db.kind_roots(self.project.uuid)
        item = MediaItem(media, self.db.locate(
            media, roots, self.db.media_paths([media])))
        self._items.append(item)
        # Its RAW, or its JPEG, may be there already.
        near = [i for i in self._items
                if media.captured_at
                and i.media.captured_at == media.captured_at]
        if len(near) > 1 and media.kind == PHOTO:
            self.renew(near)            # what one had, the other has now
            hidden = pair_items(near)
            for one in near:
                one.version += 1
            if hidden:
                self.filter.changed(Gtk.FilterChange.MORE_STRICT)
        self.store.append(item)
        app = self.window.get_application()
        writer = getattr(app, 'writer', None)
        if writer is not None and written_for(media.kind) and \
                self.db.get_setting('write_metadata_auto', '1') == '1':
            # Its metadata into it first; then off to the server, once
            # written (see MetadataWriter.on_written).
            writer.unwritten.add(media.uuid)
            writer.request([media.uuid])
            return
        cloud = getattr(app, 'cloud', None)
        if cloud is not None:
            cloud.soon()            # off to the server, as it comes

    # -- where the files are ----------------------------------------------

    def link_media(self, everything: bool = False) -> None:
        """Ask where the missing media are, or all of them (`everything`:
        their folder was moved or copied to another disk)."""
        dialog = Gtk.FileDialog(title=_('Where are the media now?'))
        dialog.select_folder(
            self.window, None, lambda source, result:
            self._on_link_folder(source, result, everything))

    def _on_link_folder(self, dialog, result, everything: bool) -> None:
        try:
            folder = Path(dialog.select_folder_finish(result).get_path())
        except GLib.Error:
            return
        self.link_in(folder, everything)

    def link_in(self, folder: Path, everything: bool = False) -> None:
        """Look for the media in `folder`, in a thread."""
        wanted = [item.media for item in self._items
                  if everything or not item.available]
        self.window.toast(_('Looking for the media in %s…') % folder.name)

        def work() -> None:
            # A media that is not missing only follows the same file.
            linked: dict[str, str] = {}
            try:
                _count, found = find_media(wanted, folder,
                                           same_size=everything)
                linked = {media.uuid: str(folder / media.rel_path)
                          for media in wanted if media.uuid not in found
                          and in_folder(media, folder, everything)}
                linked.update((uuid, str(path))
                              for uuid, path in found.items())
            except (Cancelled, OSError) as error:
                print(f'carnet: linking the media: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._linked, linked, len(wanted), everything)
        threading.Thread(target=work, daemon=True).start()

    def _linked(self, linked: dict[str, str], wanted: int,
                everything: bool) -> bool:
        if self.window.get_application() is None:
            return GLib.SOURCE_REMOVE   # closed since
        # Only this machine's settings change: never the project, nor
        # where the next media go (the Preferences alone say it).
        if linked:
            self.db.set_media_paths(linked)
            message = ngettext('%d media found', '%d media found',
                               len(linked)) % len(linked)
            still = wanted - len(linked)
            if still > 0:
                message += ' · ' + (
                    ngettext('%d not in this folder, left as it was',
                             '%d not in this folder, left as they were',
                             still) if everything
                    else ngettext('%d still missing', '%d still missing',
                                  still)) % still
        else:
            message = _('No media of this project in this folder')
        self.window.toast(message)
        self.refresh()
        return GLib.SOURCE_REMOVE

    # -- editing ----------------------------------------------------------

    def people_names(self) -> dict[int, str]:
        return dict(self._people)

    def protected_names(self, media: Media) -> list[str]:
        """Who, in this media, asked for anonymity."""
        hidden = getattr(self, '_anonymous', set())
        return [self._people.get(p, '?') for p in media.people
                if p in hidden]

    def person_ids(self, names: list[str]) -> list[int]:
        """Ids of people by name; new names become people of the project.
        """
        by_name = {fold(name): pid for pid, name in self._people.items()}
        ids = []
        created = False
        for name in unique_names(names):
            pid = by_name.get(fold(name))
            if pid is None:
                pid = self.db.save_person(None, name)
                self.db.add_to_project(self.project.id, pid)
                self._people[pid] = name
                by_name[fold(name)] = pid
                created = True
            ids.append(pid)
        if created:
            self.window.people_changed(from_media=True)
        return ids

    def fill_places(self, media: list[Media]) -> list[Media]:
        """Give an empty Place the town and country of the position
        (GeoNames, offline); the media whose Place was filled."""
        if self.db.get_setting('places_from_gps', '1') != '1':
            return []
        data_dir = self.window.get_application().transcriber.models_folder
        if not geonames.available(data_dir):
            return []
        gazetteer = getattr(self, '_gazetteer', None)
        if gazetteer is None or gazetteer.path != geonames.path_of(data_dir):
            gazetteer = self._gazetteer = geonames.Gazetteer(data_dir)
        # Each media is named once: a Place emptied on purpose stays so.
        named = self.db.places_named()
        filled, looked = [], []
        for item in media:
            if item.uuid in named or item.latitude is None or \
                    item.longitude is None:
                continue
            looked.append(item.uuid)
            if not may_name(item.place, item.place_auto):
                continue                # the reporter's own
            found = gazetteer.nearest(item.latitude, item.longitude)
            if found is not None:
                item.place, item.place_auto = place_text(*found), True
                filled.append(item)
            elif item.place_auto:       # named from where it no longer is
                item.place, item.place_auto = '', False
                filled.append(item)
        self.db.mark_places_named(looked)
        return filled

    def _places_once(self) -> bool:
        """Name the places of the located media that have none."""
        if self.window.get_application() is None:
            return GLib.SOURCE_REMOVE   # the window closed since
        self.renew(self._items)
        filled = {m.uuid for m in self.fill_places(
            [item.media for item in self._items])}
        if filled:
            self.save([item for item in self._items
                       if item.media.uuid in filled])
        return GLib.SOURCE_REMOVE

    def renew(self, items: list[MediaItem]) -> None:
        """Their media as the database has them now, before one of their
        fields is changed: what another computer, another program or the
        file itself brought meanwhile is never saved back as it was."""
        for item in items:
            fresh = self.db.media_by_uuid(item.media.uuid)
            if fresh is not None:
                for one in dataclass_fields(fresh):
                    setattr(item.media, one.name, getattr(fresh, one.name))

    def save(self, items: list[MediaItem], write: bool = False) -> None:
        """Save media; `write` also writes their files' metadata (as the
        light table does for every rating), else only if automatic. The
        other file of a RAW+JPEG photo follows."""
        followed = self.db.save_media([item.media for item in items])
        if followed:
            others = [i for i in self._items if i.media.uuid in followed]
            self.renew(others)
            items = [*items, *others]
        service = getattr(self.window.get_application(), 'faces', None)
        if service is not None:         # a lone face is the one named
            service.people_changed(self.project,
                                   [item.media.uuid for item in items])
        for item in items:
            item.version += 1           # redraw the cells
        if any(i.media.kind in (AUDIO, VIDEO) for i in items):
            self._show_sounds()         # the category counts
        self._fill_filters()
        self._refilter()
        self.window.people.refresh()   # how many media each person is in
        self._follow_wall()
        if write or self.db.get_setting('write_metadata_auto', '1') == '1':
            self.write_metadata(items, quiet=True)
        self.panel.refresh_if_showing(items)

    def open_wall(self) -> None:
        from .wall_window import WallWindow
        window = getattr(self, '_wall_window', None)
        if window is None or not window.get_visible():
            window = self._wall_window = WallWindow(self)
            window.fullscreen()     # the whole screen for the prints
        window.present()

    def _follow_wall(self) -> None:
        window = getattr(self, '_wall_window', None)
        if window is not None and window.get_visible():
            window.reload()

    def open_derush(self) -> None:
        from .derush_window import DerushWindow
        window = getattr(self, '_derush_window', None)
        if window is None or not window.get_visible():
            window = self._derush_window = DerushWindow(self)
            window.fullscreen()     # as the Story wall
        window.present()

    def _follow_derush(self) -> None:
        window = getattr(self, '_derush_window', None)
        if window is not None and window.get_visible():
            window.reload()

    def _offer_derush(self) -> None:
        """Derush: shown once there is a video or a sound, or an interview
        transcribed."""
        self.derush_button.set_visible(
            any(i.media.kind in (VIDEO, AUDIO) for i in self._items)
            or bool(self.db.transcribed(self.project.id)))

    def keep_sentence(self, media: Media, start: int, end: int) -> None:
        """A sentence of a transcript (ms), kept in Derush."""
        window = getattr(self, '_derush_window', None)
        begin, stop = start / 1000, max(end, start + 1) / 1000
        media, begin, stop = self._seen_as(media, begin, stop)
        if window is not None and window.get_visible() and \
                media.uuid in window.items:
            window.keep(media.uuid, begin, stop)
        else:
            found = next((r for r in self.db.rushes(media.project_id)
                          if r.media_uuid == media.uuid), None)
            rush = rushes.parse(found.content, found.state) if found \
                else rushes.Rush()
            rush.passages = rushes.keep(rush.passages, begin, stop)
            rush.state = rushes.KEPT
            self.db.save_rush(MediaRush(
                None, media.project_id, media.uuid, rush.state,
                rushes.dump(rush)))

    def _seen_as(self, media: Media, begin: float, stop: float
                 ) -> tuple[Media, float, float]:
        """The same moment in the video shown in Derush, for the recorder
        that is heard beside it."""
        if media.kind != AUDIO:
            return media, begin, stop
        view = Overview(self.db, media.project_id,
                        self.db.media(media.project_id))
        for video, _offset, _good in view.others(media.uuid):
            mate = next((m for m in view.others(video.uuid)
                         if m[0].kind == AUDIO), None) \
                if video.kind == VIDEO else None
            if mate is None or mate[0].uuid != media.uuid:
                continue
            kept = next((r for r in self.db.rushes(media.project_id)
                         if r.media_uuid == video.uuid), None)
            shift = (rushes.parse(kept.content).shifts.get(media.uuid)
                     if kept else None) or rushes.Shift(mate[1])
            there = rushes.beside([rushes.Said(begin, stop, '')], shift,
                                  video.duration or 0.0)
            if there:
                return video, there[0].start, there[0].end
        return media, begin, stop

    def open_light_table(self) -> None:
        """The light table, with the RAW photos shown (see table_items)."""
        # The whole reportage, opened on the day shown here.
        if not table_items(self._items):
            self.window.toast(_('No photos to edit here'))
            return
        self._table = LightTable(self, self._items, self._day)
        self._table.fullscreen()    # the whole screen for the prints
        self._table.present()

    # -- metadata in the files --------------------------------------------

    def write_metadata(self, items: list[MediaItem],
                       quiet: bool = False) -> None:
        """Write caption, tags, place, people… beside the media files.

        Photos only, RAW and JPEG alike, in XMP sidecars (see `xmp`):
        the files themselves are never written into; videos and sounds
        keep theirs in Carnet. Media not on this computer are skipped.
        The application's one writer does it (see
        `metadata_writer`): gathered for a moment when `quiet`, with the
        values the database has then.
        """
        # Both files of a RAW+JPEG photo, each once.
        items = list({id(one): one for item in items for one in item.files
                      if written_for(one.media.kind)}.values())
        writer = getattr(self.window.get_application(), 'writer', None)
        if not items or writer is None:
            return
        if not any(item.available and item.path is not None
                   for item in items):
            if not quiet:
                self.window.toast(_('None of these media is on this '
                                    'computer'))
            return
        writer.request([item.media.uuid for item in items], now=not quiet,
                       done=lambda outcome: self._metadata_written(
                           outcome, quiet))

    def _metadata_written(self, outcome, quiet: bool) -> None:
        if self.window.get_application() is None:
            return                      # the window closed since
        errors = outcome.errors
        if errors:
            self.window.toast(ngettext(
                '%d file could not be written', '%d files could not be '
                'written', len(errors)) % len(errors))
        elif not quiet:
            message = ngettext('Metadata written for %d media',
                               'Metadata written for %d media',
                               outcome.count) % outcome.count
            if outcome.skipped:
                message += ' · ' + ngettext(
                    '%d not on this computer', '%d not on this computer',
                    outcome.skipped) % outcome.skipped
            self.window.toast(message)

    def forget(self, items: list[MediaItem]) -> None:
        """Remove media from the project (asked first). Their files stay,
        unless they are moved to the trash; the watched media folder
        never takes them back. A RAW+JPEG photo goes with both files."""
        pair = any(item.copies for item in items)
        items = list({id(one): one for item in items
                      for one in item.files}.values())
        trash = Gtk.CheckButton(
            label=_('Also move their files to the trash'))
        dialog = Adw.AlertDialog(
            heading=ngettext('Remove %d media from the project?',
                             'Remove %d media from the project?',
                             len(items)) % len(items),
            body=_('Their tags, captions and links to people are lost.')
            + (' ' + _('A RAW+JPG photo counts for two: both its files '
                       'leave it.') if pair else ''),
            extra_child=trash)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('confirm', _('Remove'))
        dialog.set_response_appearance('confirm',
                                       Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')

        def answered(_dialog, response: str) -> None:
            if response != 'confirm':
                return
            files = [item.path for item in items if item.path is not None] \
                if trash.get_active() else []
            self.db.forget_media([item.media.id for item in items])
            for item in items:
                thumb = thumbnail_file(self.window.thumbnails_dir,
                                       item.media.uuid)
                if thumb is not None:
                    thumb.unlink(missing_ok=True)
            failed = _to_trash(files)
            self.refresh()
            self.window.toast(
                _('Media removed; %d files could not be moved to the '
                  'trash') % failed if failed
                else _('Media removed from the project'))
        dialog.connect('response', answered)
        dialog.present(self.window)


def _discard(path: Path) -> None:
    """One file to the trash, its XMP staying; OSError if it cannot."""
    try:
        Gio.File.new_for_path(str(path)).trash(None)
    except GLib.Error as error:
        raise OSError(_('no trash on this disk')) from error


def _same_kind(one: Path, other: Path) -> bool:
    """A JPEG is never put under the name of a RAW."""
    return len({suffix.replace('jpeg', 'jpg') for suffix in (
        one.suffix.lower(), other.suffix.lower())}) == 1


def _to_trash(paths: list[Path]) -> int:
    """Move files, and the XMP files next to them, to the trash (the
    user can bring them back); returns how many could not be moved."""
    failed = 0
    for path in paths:
        # Its own only: x.xmp stays with x.NEF when x.JPG goes.
        for one in [path, *xmp_sidecars(path)]:
            if not one.exists():
                continue
            try:
                Gio.File.new_for_path(str(one)).trash(None)
            except GLib.Error:
                failed += one == path
    return failed


def kind_name(kind: str) -> str:
    return {PHOTO: _('Photo'), VIDEO: _('Video'), AUDIO: _('Sound')}[kind]


def _tooltip(media: Media) -> str:
    parts = [Path(media.rel_path).name]
    if media.captured_at:
        when = datetime.fromisoformat(media.captured_at)
        parts.append(f'{format_date(when.date())} {when:%H:%M:%S}')
    if media.caption:
        parts.append(media.caption)
    return '\n'.join(parts)
