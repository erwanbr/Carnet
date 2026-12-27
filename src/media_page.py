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

from collections.abc import Iterable
import math
import queue
import sys
import tempfile
import threading
from dataclasses import fields as dataclass_fields
from datetime import date, datetime
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from .application_dialog import ApplicationDialog
from .calendar_view import MonthCalendar
from .dates import (day_label, day_number, format_date, format_day,
                    upper_first)
from .db import (AUDIO, FOUND, HAND, LABELS, NOTE, PHOTO, REJECTED,
                 VIDEO, Media, now_iso)
from .delivery import caption_language
from . import disks
from .copies import load_disks
from .cloud_service import disk_moved
from .import_dialog import ImportDialog, ProgressDialog
from .found_files import FoundFiles, leave_out, left_out, take_back
from .folder_watch import Changes, look, others_files, places
from .importer import (cable_of, library_folders, make_media,
                       removable_sources)
from .media import (CATEGORIES, Cancelled, caption_codes,
                    categories_for, expand_codes,
                    category_label, checksum, developed_folder,
                    duration_text, find_media, follow_preferences,
                    free_name, in_folder, is_raw, looks_like_card, pairs,
                    project_folder, source_file)
from .transcription import TranscriptionError
from .opening import kind_of_media, open_media, remember
from .places import may_name, place_text, world_places
from .textutils import fold, merge_edit, unique_names
from .thumbnails import (is_outdated, make_thumbnail, mark_thumbnails,
                         media_info, thumbnail_file, video_frame)
from .tokenentry import TokenEntryRow
from .transcript_window import open_transcript
from .widgets import (anonymity_banner, anonymity_mark, anonymity_sign,
                      clear_box, follow, veil, veil_mark)
from .notes_dialog import open_notes, state_of
from .sound_check import FINE, OTHER, PROBLEMS, Sound
from .sound_service import Overview, enabled as sounds_enabled
from .sound_widgets import (ICONS as SOUND_ICONS, explain,
                            level_text, problem_name)
from .sounds_window import Listener, SoundsWindow, record_again
from .video_check import Video, goes_with, rate_text
from .video_service import edit_rate, explain as explain_video
from .video_service import enabled as videos_enabled
from .video_service import problem_name as video_problem
from .lighttable import LightTable, label_name, table_items
from .metadata_writer import NEW
from .xmp import written_for
from .xmp import sidecar_paths as xmp_sidecars
from . import (caption_suggest, exif, faces, geonames, images, integrity,
               photo_notes, transcription, xmp_watch)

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


class MediaPage(Gtk.Stack):
    """Days on the left, the grid of media, the selected media on the right.
    """

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._day: str | None = None
        self._person: int | None = None
        self._items: list[MediaItem] = []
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
        # Files that are no longer what was imported (see `integrity`).
        self.integrity_banner = Adw.Banner(button_label=_('Details…'))
        self.integrity_banner.connect('button-clicked',
                                      lambda _b: self._integrity_details())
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
        self.notes_banner = Adw.Banner(button_label=_('Check the names…'))
        self.notes_banner.connect('button-clicked',
                                  lambda _b: self._check_notes())
        # Videos and recordings whose sound has a problem.
        self.sound_banner = Adw.Banner(button_label=_('Listen…'))
        self.sound_banner.connect('button-clicked',
                                  lambda _b: self.open_sounds())
        self._sound_view: Overview | None = None
        self._verified_once = False
        self._problems: list = []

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
            tooltip_text=_('Lay out the photos kept, sentences and slips '
                           'of paper to find the story, then use its '
                           'order'),
            css_classes=['pill'], margin_top=6, margin_start=12,
            margin_end=12)
        wall.connect('clicked', lambda _btn: self.open_wall())
        sidebar.append(wall)
        # The sentences of the interviews, in the order of the story.
        self.paper_button = Gtk.Button(
            child=Adw.ButtonContent(icon_name='carnet-quote-symbolic',
                                    label=_('Paper edit')),
            tooltip_text=_('Sentences of the interviews in the order of '
                           'the story, for DaVinci Resolve or Premiere'),
            visible=False, css_classes=['pill'], margin_top=6, margin_start=12,
            margin_end=12)
        self.paper_button.connect('clicked',
                                  lambda _btn: self.open_paper_edit())
        sidebar.append(self.paper_button)
        # The sounds with a problem, those never heard being listened to.
        self.sound_button = Gtk.Button(
            child=Adw.ButtonContent(icon_name='audio-volume-high-symbolic',
                                    label=_('Sound checks')),
            tooltip_text=_('Clipped, too low or silent sounds and lost '
                           'microphones; those never checked are listened '
                           'to'),
            visible=False, css_classes=['pill'], margin_top=6,
            margin_start=12, margin_end=12)
        self.sound_button.connect('clicked',
                                  lambda _btn: self.open_sound_checks())
        sidebar.append(self.sound_button)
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
        self._needle = ''       # a place of the day report (dashboard)
        self.kind_filter = Gtk.DropDown.new_from_strings(
            [_('All media'), _('Photos'), _('Videos'), _('Sounds')])
        self.kind_filter.connect('notify::selected',
                                 lambda *_a: self._refilter())
        self.camera_filter = Gtk.DropDown.new_from_strings(
            [_('All cameras')])
        self.camera_filter.connect('notify::selected',
                                   lambda *_a: self._refilter())
        self.category_filter = Gtk.DropDown.new_from_strings(
            [_('Any category')])
        self._categories: list[str] = []
        self.category_filter.connect('notify::selected',
                                     lambda *_a: self._refilter())
        # Shown when a sound of the reportage has a problem.
        self.sound_filter = Gtk.DropDown.new_from_strings(
            [_('Any sound'), _('To check'),
             *[problem_name(kind) for kind in PROBLEMS]])
        self.sound_filter.set_visible(False)
        self.sound_filter.connect('notify::selected',
                                  lambda *_a: self._refilter())
        # Stars and colour labels, as on the light table.
        self._ratings = (None, 1, 2, 3, 4, 5, 0, REJECTED)
        self.rating_filter = Gtk.DropDown.new_from_strings(
            [_('Any rating'), '★ 1+', '★ 2+', '★ 3+', '★ 4+', '★ 5',
             _('Not rated'), _('Rejected')])
        self.rating_filter.connect('notify::selected',
                                   lambda *_a: self._refilter())
        self.label_filter = Gtk.DropDown.new_from_strings(
            [_('Any colour'), *[label_name(n) for n in LABELS],
             _('No label')])
        self.label_filter.connect('notify::selected',
                                  lambda *_a: self._refilter())
        self.person_filter = Gtk.DropDown.new_from_strings([_('Everyone')])
        self.person_filter.connect('notify::selected',
                                   lambda *_a: self._on_person_filter())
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

        filters = Gtk.Box(spacing=6, margin_top=12, margin_bottom=6,
                          margin_start=12, margin_end=12)
        for widget in (self.kind_filter, self.sound_filter,
                       self.rating_filter,
                       self.label_filter, self.category_filter,
                       self.camera_filter, self.person_filter, more):
            filters.append(widget)
        self.title = Gtk.Label(xalign=0, css_classes=['title-3'],
                               hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.count = Gtk.Label(css_classes=['dim-label', 'numeric'])
        title_bar = Gtk.Box(spacing=12, margin_top=8, margin_bottom=2,
                            margin_start=18, margin_end=18)
        title_bar.append(self.title)
        title_bar.append(self.count)

        # Grid.
        self.store = Gio.ListStore(item_type=MediaItem)
        self.filter = Gtk.CustomFilter.new(self._matches)
        filtered = Gtk.FilterListModel(model=self.store, filter=self.filter)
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
        self.grid = Gtk.GridView(model=self.selection, factory=factory,
                                 max_columns=24, min_columns=2,
                                 enable_rubberband=True,
                                 css_classes=['media-grid'])
        self.grid.connect('activate', self._on_activate)
        self.no_match = Adw.StatusPage(
            icon_name='edit-find-symbolic', title=_('No media here'),
            description=_('Nothing matches this day and these filters.'),
            vexpand=True, visible=False)
        grid_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        grid_box.append(filters)
        grid_box.append(title_bar)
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
        transcriber = getattr(window.get_application(), 'transcriber', None)
        if transcriber is not None:   # "Transcribing…", then the text
            for signal in ('finished', 'progress'):
                follow(window, transcriber, signal, lambda _s, uuid, *_a:
                       self.panel.refresh_media(uuid))
            follow(window, transcriber, 'finished',
                   lambda *_a: self._offer_paper_edit())
        self.details = Adw.OverlaySplitView(
            content=grid_box, sidebar=self.panel, show_sidebar=False,
            sidebar_position=Gtk.PackType.END, min_sidebar_width=300,
            max_sidebar_width=380)
        split = Adw.OverlaySplitView(content=self.details, sidebar=sidebar,
                                     min_sidebar_width=260,
                                     max_sidebar_width=300)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        page.append(self.card_banner)
        page.append(self.storage_banners[0])
        page.append(self.missing_banner)
        page.append(self.found_banners[0])
        page.append(self.integrity_banner)
        page.append(self.notes_banner)
        page.append(self.sound_banner)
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
        self._show_notes()
        self._show_sounds()
        self._offer_paper_edit()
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

    def video_of(self, uuid: str) -> Video | None:
        """What was found of a video, once checked."""
        if self._videos is None:
            self._videos = self.videos.found(self.project) \
                if self.videos is not None else {}
        return self._videos.get(uuid)

    def _videos_changed(self, _service, project_uuid: str) -> None:
        if project_uuid not in ('', self.project.uuid):
            return
        self._videos = None
        for item in self._items:
            if item.media.kind == VIDEO:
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
        """The badges, the banner and the filter, as the sounds are."""
        view = self._sound_view = Overview(
            self.db, self.project.id, [i.media for i in self._items])
        for item in self._items:
            if item.media.kind in (AUDIO, VIDEO):
                item.version += 1
        waiting = view.waiting()
        alone = sum(not view.covered(uuid) for uuid in waiting)
        title = ngettext('%d sound to check', '%d sounds to check',
                         len(waiting)) % len(waiting)
        if alone:
            title += ' · ' + ngettext(
                '%d has no other good recording',
                '%d have no other good recording', alone) % alone
        self.sound_banner.set_title(title)
        self.sound_banner.set_revealed(bool(waiting))
        self._offer_sound_checks()
        self.sound_filter.set_visible(
            self.sound_filter.get_selected() > 0
            or any(view.problems(uuid) for uuid in view.sounds))
        if self.sound_filter.get_selected():
            self._refilter()
        self.panel.refresh_sound()

    def _unheard(self) -> list[MediaItem]:
        """The videos and recordings here, never listened to."""
        view, service = self._sound_view, self.sounds
        if view is None or service is None or not service.ready():
            return []
        return [i for i in self._items if i.media.kind in (AUDIO, VIDEO)
                and i.available and i.path is not None
                and view.sound(i.media.uuid) is None
                and i.media.uuid not in service.failed]

    def _offer_sound_checks(self) -> None:
        """Sound checks: shown with a sound to check or to listen to."""
        view = self._sound_view
        if view is None:
            return
        self.sound_button.set_visible(
            bool(view.waiting() or self._unheard()))

    def open_sound_checks(self) -> None:
        """The sounds to check; those never heard are listened to."""
        unheard = self._unheard()
        if unheard:
            self.check_sounds(unheard)
        self.open_sounds()

    def open_sounds(self, uuid: str = '') -> None:
        """The sounds to check, on this one."""
        self.panel.pause()
        window = getattr(self, '_sounds_window', None)
        if window is None or not window.get_visible():
            window = self._sounds_window = SoundsWindow(self, uuid)
        elif uuid:
            window.show_sound(uuid)
        window.present()

    # -- notes ------------------------------------------------------------

    def _notes_found(self, _service, project_uuid: str) -> None:
        """Names were read in a photo: it is shown as such."""
        if project_uuid == self.project.uuid:
            self.renew(self._items)
            for item in self._items:
                if item.media.note == FOUND:
                    item.version += 1
            self._show_notes()

    def _found_notes(self) -> list[MediaItem]:
        return [i for i in self._items
                if i.media.note == FOUND and i.raw is None]

    def _show_notes(self) -> None:
        count = len(self._found_notes())
        self.notes_banner.set_title(ngettext(
            '%d photo looks like a note: names were read in it',
            '%d photos look like notes: names were read in them',
            count) % count)
        self.notes_banner.set_revealed(count > 0)

    def _check_notes(self) -> None:
        self.panel.flush()
        open_notes(self, self._found_notes())

    def set_note(self, item: MediaItem, state: str,
                 read: photo_notes.Read) -> None:
        """Say whether a photo is a note, and what it says."""
        self.renew([item])
        item.media.note = state
        item.media.note_read = photo_notes.dump(read) \
            if read.names else ''
        self.save([item])
        self._show_notes()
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
        self._offer_sound_checks()      # those never heard may be back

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
        self._problems = [(here[uuid], row['state'])
                          for uuid, row in checks.items()
                          if uuid in here
                          and row['state'] == integrity.DAMAGED]
        damaged = len(self._problems)
        text = ngettext('%d file is damaged', '%d files are damaged',
                        damaged) % damaged if damaged else ''
        self.integrity_banner.set_title(text)
        self.integrity_banner.set_revealed(bool(damaged))
        self.window.dashboard.show_integrity(
            _('%s since the import (Media)') % text if damaged else '',
            serious=True)

    def _integrity_details(self) -> None:
        dialog = Adw.Dialog(title=_('Damaged files'),
                            content_width=520, content_height=480)
        group = Adw.PreferencesGroup(description=_(
            'Their content changed though nothing wrote into them since '
            'the import: a disk, a card or a copy failed. Replace them '
            'with a good copy (a backup, the card, the other computer), '
            'or accept them as they are.'))
        for item, _state in self._problems:
            row = Adw.ActionRow(
                title=Path(item.media.rel_path).name, use_markup=False,
                subtitle=_('Damaged'))
            folder = Gtk.Button(icon_name='folder-open-symbolic',
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'],
                                tooltip_text=_('Show in folder'))
            folder.connect('clicked', lambda _b, i=item:
                           self.show_in_folder(i))
            accept = Gtk.Button(label=_('Accept as it is'),
                                valign=Gtk.Align.CENTER)
            accept.connect('clicked', lambda b, i=item, r=row:
                           self._accept(i, b, r))
            row.add_suffix(folder)
            row.add_suffix(accept)
            group.add(row)
        page = Adw.PreferencesPage()
        page.add(group)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        dialog.set_child(view)
        dialog.present(self.window)

    def _accept(self, item: MediaItem, button: Gtk.Button,
                row: Adw.ActionRow) -> None:
        """The file as it is now becomes the reference."""
        button.set_sensitive(False)
        path = item.path

        def work() -> None:
            try:
                stat = path.stat()
                total = checksum(path)
            except OSError:
                return
            GLib.idle_add(done, total, stat)

        def done(total: str, stat) -> bool:
            self.renew([item])      # only its checksum changes
            item.media.checksum, item.media.size = total, stat.st_size
            self.db.save_media([item.media], touch=False)
            self.db.set_media_checks([(item.media.uuid, stat.st_size,
                                       stat.st_mtime_ns, now_iso(),
                                       integrity.OK)])
            row.set_subtitle(_('Accepted'))
            self._show_integrity(self.db.media_checks())
            return GLib.SOURCE_REMOVE
        threading.Thread(target=work, daemon=True).start()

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

    def _fill_filters(self) -> None:
        # The camera chosen stays chosen (a new list starts at "All").
        chosen = self.camera_filter.get_selected()
        previous = self._cameras[chosen - 1] \
            if 0 < chosen <= len(getattr(self, '_cameras', [])) else None
        cameras = unique_names(item.media.camera for item in self._items
                               if item.media.camera)
        self._cameras = sorted(cameras, key=fold)
        self.camera_filter.set_model(Gtk.StringList.new(
            [_('All cameras'), *self._cameras]))
        self.camera_filter.set_selected(
            1 + self._cameras.index(previous)
            if previous in self._cameras else 0)
        self.camera_filter.set_visible(len(self._cameras) > 1
                                       or previous in self._cameras)
        self._fill_categories()
        self._person_ids = sorted(self._people,
                                  key=lambda pid: fold(self._people[pid]))
        self.person_filter.set_model(Gtk.StringList.new(
            [_('Everyone'), *[self._people[p] for p in self._person_ids]]))
        self.person_filter.set_visible(bool(self._person_ids))
        if self._person in self._person_ids:
            self.person_filter.set_selected(
                1 + self._person_ids.index(self._person))
        else:
            self._person = None

    def _fill_categories(self) -> None:
        """The categories given to media of the project, in their order,
        then none (''): what is still to sort."""
        used = {item.media.category for item in self._items
                if item.media.category}
        found = [*(k for k in CATEGORIES if k in used),
                 *sorted(used - set(CATEGORIES)), '']
        if found == self._categories:
            return
        chosen = self.category_filter.get_selected()
        previous = self._categories[chosen - 1] \
            if 0 < chosen <= len(self._categories) else None
        self._categories = found
        self.category_filter.set_model(Gtk.StringList.new(
            [_('Any category'),
             *[category_label(k) if k else _('No category')
               for k in found]]))
        self.category_filter.set_selected(
            1 + found.index(previous) if previous in found else 0)

    # -- days and filters -------------------------------------------------

    def _on_day_row(self, _list, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        self._needle = ''
        self._day = row.day
        if row.day:
            self.calendar.select(date.fromisoformat(row.day), emit=False)
        self._refilter()

    def _on_calendar_day(self, calendar: MonthCalendar) -> None:
        self._needle = ''
        self._day = calendar.selected.isoformat()
        self._select_day_row()
        if self.days.get_selected_row() is not None and \
                self.days.get_selected_row().day != self._day:
            self.days.unselect_all()
        self._refilter()

    def _on_person_filter(self) -> None:
        index = self.person_filter.get_selected()
        self._person = (self._person_ids[index - 1]
                        if 0 < index <= len(self._person_ids) else None)
        self._refilter()

    def show_filtered(self, day: str | None, kind: str | None = None,
                      person: int | None = None, text: str = '') -> None:
        """Show the media of a day (from the dashboard): of a kind, of
        a person, or matching a text (a place)."""
        self.kind_filter.set_selected(
            (None, PHOTO, VIDEO, AUDIO).index(kind) if kind in (
                PHOTO, VIDEO, AUDIO) else 0)
        self.rating_filter.set_selected(0)
        self.label_filter.set_selected(0)
        self.camera_filter.set_selected(0)
        self.category_filter.set_selected(0)
        self.sound_filter.set_selected(0)
        self.person_filter.set_selected(
            1 + self._person_ids.index(person)
            if person in self._person_ids else 0)
        self._day = day
        self._select_day_row()
        if day:
            self.calendar.select(date.fromisoformat(day), emit=False)
        self._needle = text     # after the day: choosing one clears it
        self._refilter()

    def show_person(self, person_id: int) -> None:
        """Show the media where a person appears (from the People tab)."""
        self._day = None
        self._select_day_row()
        self._needle = ''
        self.kind_filter.set_selected(0)
        self.rating_filter.set_selected(0)
        self.label_filter.set_selected(0)
        self.camera_filter.set_selected(0)
        self.category_filter.set_selected(0)
        self.sound_filter.set_selected(0)
        if person_id in self._person_ids:
            self.person_filter.set_selected(
                1 + self._person_ids.index(person_id))
        self._refilter()        # even when that person was chosen

    def _matches(self, item: MediaItem) -> bool:
        if item.raw is not None:
            return False                # shown by its RAW
        media = item.media
        if self._day is not None and media.day != self._day:
            return False
        kind = (None, PHOTO, VIDEO, AUDIO)[self.kind_filter.get_selected()]
        if kind and media.kind != kind:
            return False
        camera = self.camera_filter.get_selected()
        if 0 < camera <= len(self._cameras) and \
                fold(media.camera) != fold(self._cameras[camera - 1]):
            return False
        category = self.category_filter.get_selected()
        if 0 < category <= len(self._categories) and \
                media.category != self._categories[category - 1]:
            return False
        if self._person is not None and self._person not in media.people:
            return False
        rating = self._ratings[self.rating_filter.get_selected()]
        if rating == REJECTED or rating == 0:
            if media.rating != rating:
                return False
        elif rating is not None and media.rating < rating:
            return False
        sound = self.sound_filter.get_selected()
        if sound:
            view = self.sound_view()
            wrong = view.problems(media.uuid)
            if not wrong or (sound == 1 and view.state(media.uuid)) or (
                    sound > 1 and PROBLEMS[sound - 2]
                    not in [p.kind for p in wrong]):
                return False
        colour = self.label_filter.get_selected()
        if 0 < colour <= len(LABELS) and media.label != LABELS[colour - 1]:
            return False
        if colour == len(LABELS) + 1 and media.label:
            return False
        needle = fold(self._needle.strip())
        if needle:
            haystack = fold(' '.join([
                media.original_name, Path(media.rel_path).name,
                *[Path(c.media.rel_path).name for c in item.copies],
                media.caption, media.place, media.camera, media.lens,
                category_label(media.category), *media.tags,
                *[self._people.get(p, '') for p in media.people]]))
            return all(word in haystack for word in needle.split())
        return True

    def _refilter(self) -> None:
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        if self._day:
            when = date.fromisoformat(self._day)
            title = upper_first(format_day(when))
            number = day_number(self._day, self.project.start_date)
            if number is not None:
                title = _('Day %(number)d · %(date)s') % {'number': number,
                                                          'date': title}
        else:
            title = _('Whole reportage')
        if self._needle:
            title = f'{title} · {self._needle}'
        self.title.set_label(title)
        self._update_count()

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
        self.count.set_label(ngettext('%d media', '%d media', shown)
                             % shown)
        self.no_match.set_visible(shown == 0 and bool(self._items))
        self.grid_scroll.set_visible(shown > 0 or not self._items)

    # -- grid -------------------------------------------------------------

    def _setup_cell(self, _factory, list_item: Gtk.ListItem) -> None:
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER,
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
        overlay = Gtk.Overlay(child=picture, overflow=Gtk.Overflow.HIDDEN,
                              width_request=168, height_request=120,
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

    def _bind_cell(self, _factory, list_item: Gtk.ListItem) -> None:
        cell = list_item.get_child()
        item: MediaItem = list_item.get_item()
        media = item.media

        def update(*_args) -> None:
            (picture, icon, badge, badge_icon, badge_text, missing, name,
             overlay) = cell.parts
            picture.set_paintable(item.texture)
            # Upright media are shown whole, between black bars; the others
            # fill their thumbnail.
            upright = is_upright(item.texture)
            picture.set_content_fit(Gtk.ContentFit.CONTAIN if upright
                                    else Gtk.ContentFit.COVER)
            if upright:
                overlay.add_css_class('letterbox')
            else:
                overlay.remove_css_class('letterbox')
            unavailable = item.no_preview and item.texture is None
            icon.set_from_icon_name('eye-not-looking-symbolic'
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
        video = self.video_of(media.uuid) if media.kind == VIDEO else None
        if video is not None and video.damaged:
            badge.get_first_child().set_from_icon_name(
                'dialog-warning-symbolic')
            badge.get_last_child().set_label(video_problem(video))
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
        self._needle = ''
        self.kind_filter.set_selected(0)
        self.rating_filter.set_selected(0)
        self.label_filter.set_selected(0)
        self.camera_filter.set_selected(0)
        self.category_filter.set_selected(0)
        self.sound_filter.set_selected(0)
        self.person_filter.set_selected(0)
        self._refilter()
        model = self.selection.get_model()
        for position in range(model.get_n_items()):
            if model.get_item(position).media.uuid == uuid:
                self.selection.select_item(position, True)
                self.grid.scroll_to(position, Gtk.ListScrollFlags.FOCUS,
                                    None)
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
        items = self.selected_items()
        single = items[0] if len(items) == 1 else None
        here = [i for i in items if i.available and i.path is not None]
        menu = Gio.Menu()
        first = Gio.Menu()
        if single is not None and single in here:
            first.append(_('Open'), 'item.open')
            first.append(_('Show in folder'), 'item.folder')
            if single.media.kind in (AUDIO, VIDEO):
                first.append(_('Transcript…'), 'item.transcript')
                if self.sound_view().problems(single.media.uuid):
                    first.append(_('Listen to the problem…'), 'item.sound')
            first.append(_('Copy the path'), 'item.path')
        if single is not None and single.media.latitude is not None:
            first.append(_('Show on the map'), 'item.map')
        first.append(_('Place on the map…'), 'item.place')
        if any(i.media.kind == PHOTO for i in items):
            first.append(_('Light table'), 'item.table')
        menu.append_section(None, first)
        rating = Gio.Menu()
        for value, label in ((5, '★★★★★'), (4, '★★★★'), (3, '★★★'),
                             (2, '★★'), (1, '★'), (0, _('No rating')),
                             (REJECTED, _('Rejected'))):
            rating.append(label, f'item.rate({value})')
        colours = Gio.Menu()
        for label in LABELS:
            colours.append(label_name(label), f"item.label('{label}')")
        colours.append(_('No label'), "item.label('')")
        sorting = Gio.Menu()
        sorting.append_submenu(_('Rating'), rating)
        sorting.append_submenu(_('Colour label'), colours)
        pictures = [i for i in items if i.media.kind != AUDIO]
        hide = not all(i.media.veiled for i in pictures)
        if pictures:
            sorting.append(_('Veil (blurred on screen)') if hide
                           else _('Unveil'), 'item.veil')
        if single is not None and single.media.kind == PHOTO:
            sorting.append(_('Names of this note…') if single.media.note
                           in (FOUND, NOTE) else _('This is a note…'),
                           'item.note')
        menu.append_section(None, sorting)
        files = Gio.Menu()
        if any(written_for(i.media.kind) for i in here):
            files.append(_('Write metadata'), 'item.write')
        problems = {i.media.uuid for i, _s in self._problems}
        if any(i.media.uuid in problems for i in here):
            files.append(_('Accept the file as it is'), 'item.accept')
        # Removing is drawn in red (a widget of its own: a menu's items
        # cannot be coloured).
        forget = Gio.MenuItem()
        forget.set_attribute_value('custom', GLib.Variant('s', 'forget'))
        files.append_item(forget)
        menu.append_section(None, files)

        group = Gio.SimpleActionGroup()

        def add(name: str, callback, kind: str | None = None) -> None:
            action = Gio.SimpleAction(
                name=name, parameter_type=GLib.VariantType(kind)
                if kind else None)
            action.connect('activate', lambda _a, value: callback(
                value.unpack() if value is not None else None))
            group.add_action(action)

        add('open', lambda _v: self.open_item(single))
        add('folder', lambda _v: self.show_in_folder(single))
        add('transcript', lambda _v: open_transcript(self, single))
        add('sound', lambda _v: self.open_sounds(single.media.uuid))
        add('path', lambda _v: self.get_clipboard().set(str(single.path)))
        add('map', lambda _v: self._show_on_map(single))
        add('place', lambda _v: self.place_on_map(items))
        add('table', lambda _v: self.open_light_table())
        add('rate', lambda value: self._sort(items, rating=value), 'i')
        add('label', lambda value: self._sort(items, label=value), 's')
        add('note', lambda _v: (self.panel.flush(),
                                open_notes(self, [single])))
        add('veil', lambda _v: self.veil(pictures, hide))
        add('write', lambda _v: self.write_metadata(here))
        add('accept', lambda _v: [self._accept_quietly(i) for i in here
                                  if i.media.uuid in problems])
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
        popover.set_parent(cell)
        popover.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.connect('closed', lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def _sort(self, items: list[MediaItem], rating: int | None = None,
              label: str | None = None) -> None:
        """A rating or a colour label for several media at once."""
        self.renew(items)
        for item in items:
            if rating is not None:
                item.media.rating = rating
            if label is not None:
                item.media.label = label
        self.save(items, write=True)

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

    def _accept_quietly(self, item: MediaItem) -> None:
        """Accept a changed file as the reference (see integrity)."""
        def work() -> None:
            try:
                stat = item.path.stat()
                total = checksum(item.path)
            except OSError:
                return
            GLib.idle_add(done, total, stat)

        def done(total: str, stat) -> bool:
            self.renew([item])      # only its checksum changes
            item.media.checksum, item.media.size = total, stat.st_size
            self.db.save_media([item.media], touch=False)
            self.db.set_media_checks([(item.media.uuid, stat.st_size,
                                       stat.st_mtime_ns, now_iso(),
                                       integrity.OK)])
            self._show_integrity(self.db.media_checks())
            return GLib.SOURCE_REMOVE
        threading.Thread(target=work, daemon=True).start()

    def selected_items(self) -> list[MediaItem]:
        bitset = self.selection.get_selection()
        model = self.selection.get_model()
        return [model.get_item(bitset.get_nth(i))
                for i in range(bitset.get_size())]

    def _on_selection(self) -> None:
        items = self.selected_items()
        self.panel.show(items)
        self.details.set_show_sidebar(bool(items))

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
                heading=_('Open this veiled media?'),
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
        self._fill_categories()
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

    def open_paper_edit(self, renew: bool = False) -> None:
        """`renew`: on the paper edit just made (the wall)."""
        from .paper_edit_window import PaperEditWindow
        window = getattr(self, '_paper_window', None)
        if renew and window is not None:
            window.close()
            window = None
        if window is None or window.get_root() is None or \
                not window.get_visible():
            window = self._paper_window = PaperEditWindow(self)
        window.present()

    def _offer_paper_edit(self) -> None:
        """Paper edit: shown once an interview is transcribed, or with
        sentences already chosen."""
        self.paper_button.set_visible(
            bool(self.db.transcribed(self.project.id))
            or any(s.parts() for s in self.db.sequences(self.project.id)))

    def paper_edit_changed(self) -> None:
        self._offer_paper_edit()
        window = getattr(self, '_paper_window', None)
        if window is not None and window.get_visible():
            window.refresh()

    def open_light_table(self, soft: bool = False) -> None:
        """The light table, with the RAW photos shown (see table_items);
        on the soft ones only (`soft`)."""
        # The whole reportage, opened on the day shown here.
        if not table_items(self._items):
            self.window.toast(_('No photos to edit here'))
            return
        self._table = LightTable(self, self._items, self._day)
        self._table.fullscreen()    # the whole screen for the prints
        self._table.present()
        if soft and self._table.soft_button.get_visible():
            self._table.soft_button.set_active(True)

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


def is_upright(picture: Gdk.Paintable | None) -> bool:
    """Whether a thumbnail or a video is taller than wide (a portrait, a
    phone…)."""
    return picture is not None and picture.get_intrinsic_height() > \
        picture.get_intrinsic_width()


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


def _picture_of(path: Path | None, kind: str, folder: Path) -> Path | None:
    """A JPEG the model can look at: a RAW's preview, a video's frame,
    the photo itself (None for a sound, or without the file)."""
    if path is None or not path.is_file():
        return None
    try:
        if kind == VIDEO:
            frame = video_frame(path)
            if frame is None:
                return None
            target = folder / 'frame.jpg'
            frame.savev(str(target), 'jpeg', ['quality'], ['90'])
            return target
        if kind != PHOTO:
            return None
        if is_raw(path.name):
            preview = exif.raw_preview(path)
            if preview is None:
                return None
            target = folder / 'preview.jpg'
            target.write_bytes(preview)
            return target
        if path.suffix.lower() in ('.jpg', '.jpeg', '.png'):
            return path
        picture = images.load_scaled(str(path), 1600)
        target = folder / 'picture.jpg'
        picture.savev(str(target), 'jpeg', ['quality'], ['90'])
        return target
    except (OSError, GLib.Error):
        return None


def _expand_in(row: Adw.EntryRow, codes: dict[str, str]) -> None:
    """Replace a caption shortcut just typed, the cursor after it."""
    text = row.get_text()
    expanded = expand_codes(text, codes)
    if expanded != text:
        row.set_text(expanded)
        row.set_position(-1)


class MediaPanel(Gtk.ScrolledWindow):
    """The selected media: a preview, what is known, and what to add.

    One media is saved as it is edited; several get an "Apply" button
    that adds tags and people and sets the other fields that were filled.
    """

    def __init__(self, page: MediaPage):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER,
                         css_classes=['media-panel'])
        self.page = page
        self._items: list[MediaItem] = []
        self._loading = False
        self._save_source = 0
        self._watch: tuple[MediaItem, int] | None = None
        self._shown_transcript: tuple | None = None
        self._shown_veiled: MediaItem | None = None     # its veil lifted
        self._listener: Listener | None = None  # plays the sound shown
        self.connect('unmap', lambda _p: self.pause())
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                           margin_top=12, margin_bottom=18,
                           margin_start=12, margin_end=12)
        self.set_child(self.box)

    def refresh(self) -> None:
        if self._items:
            self.show(self._items)

    def shown_items(self) -> list[MediaItem]:
        """The media the panel is about."""
        return list(self._items)

    def refresh_media(self, uuid: str) -> None:
        """Show a media again if it is the one shown (its transcript)."""
        if len(self._items) == 1 and self._items[0].media.uuid == uuid:
            if self._shown_transcript != self._transcript_state(uuid):
                self.flush()
                self._loading = True
                self.show(self._items)

    def refresh_faces(self) -> None:
        """Faces found or named: the faces of the media shown again."""
        if len(self._items) == 1 and getattr(self, '_faces_box', None) \
                is not None and self._faces_box.get_root() is not None:
            self._fill_faces(self._items[0])

    def refresh_if_showing(self, items: list[MediaItem]) -> None:
        """Items changed elsewhere (the light table): show them again."""
        if getattr(self, '_saving_here', False):
            return
        if not self._save_source and any(i in self._items for i in items):
            self._loading = True
            self.show(self._items)

    def show(self, items: list[MediaItem]) -> None:
        self.flush(finished=items != self._items)
        if self._watch is not None:
            self._watch[0].disconnect(self._watch[1])
            self._watch = None
        self._items = items
        if self._shown_veiled not in items:
            self._shown_veiled = None
        if self._listener is not None and \
                [i.media.uuid for i in items] != [self._listener.uuid]:
            self._listener.close()
            self._listener = None
        clear_box(self.box)
        if not items:
            return
        if len(items) == 1:
            self._build_single(items[0])
        else:
            self._build_many(items)

    # -- one media --------------------------------------------------------

    def _build_single(self, item: MediaItem) -> None:
        media = item.media
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                              height_request=200, paintable=item.texture,
                              tooltip_text=_('Open'),
                              css_classes=['media-preview'])
        picture.set_cursor_from_name('pointer')
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect('released', lambda _g, presses, _x, _y:
                      self.page.open_item(item) if presses == 1 else None)
        picture.add_controller(click)

        def show_preview(*_args) -> None:
            # The video itself once it is played, else its thumbnail.
            shown = self._listener.picture if media.kind == VIDEO and \
                self._listener is not None else None
            shown = shown or item.texture
            picture.set_paintable(shown)
            if is_upright(shown):
                picture.add_css_class('letterbox')
            else:
                picture.remove_css_class('letterbox')
        self._show_preview = show_preview
        self._watch = (item, item.connect('notify::texture', show_preview))
        frame = Gtk.Overlay(child=picture, overflow=Gtk.Overflow.HIDDEN)
        self.box.append(frame)
        if media.veiled:
            self._veil_preview(item, picture, frame)
        self._player_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.append(self._player_box)
        self._fill_player(item)
        show_preview()
        self.box.append(Gtk.Label(label=Path(media.rel_path).name, xalign=0,
                                  wrap=True, selectable=True,
                                  wrap_mode=Pango.WrapMode.WORD_CHAR,
                                  css_classes=['heading']))
        protected = self.page.protected_names(media)
        if protected:
            self.box.append(anonymity_banner(ngettext(
                '%s asked for anonymity: do not publish a recognisable '
                'face or the name',
                '%s asked for anonymity: do not publish recognisable faces '
                'or their names', len(protected))
                % ', '.join(protected)))
        if not item.available:
            warning = Gtk.Label(
                label=self.page.absence_text(item),
                xalign=0, wrap=True, css_classes=['warning', 'caption'])
            self.box.append(warning)
        buttons = Gtk.Box(spacing=6)
        open_button = Gtk.Button(label=_('Open'), sensitive=item.available)
        open_button.connect('clicked', lambda _b: self.page.open_item(item))
        folder_button = Gtk.Button(icon_name='folder-open-symbolic',
                                   tooltip_text=_('Show in folder'),
                                   sensitive=item.available)
        folder_button.connect('clicked',
                              lambda _b: self.page.show_in_folder(item))
        buttons.append(open_button)
        buttons.append(folder_button)
        self.box.append(buttons)
        if media.kind in (AUDIO, VIDEO):
            self._add_transcript_button(item)
        self._sound_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.append(self._sound_box)
        self._fill_sound(item)

        self._build_fields(single=True)
        self.caption.set_text(media.caption)
        self.place.set_text(media.place)
        self.tags.set_text(', '.join(media.tags))
        names = self.page.people_names()
        self.people.set_text(', '.join(names[p] for p in media.people
                                       if p in names))
        keys = self._category_keys
        self.category.set_selected(keys.index(media.category) + 1
                                   if media.category in keys else 0)
        self._set_stars(media.rating)
        self.label_row.set_selected(LABELS.index(media.label) + 1
                                    if media.label in LABELS else 0)
        self._loading = False
        self._form = self._form_values()
        self._notes_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.append(self._notes_box)
        self._fill_notes(item)
        self._faces_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.append(self._faces_box)
        self._fill_faces(item)

        info = Adw.PreferencesGroup(title=_('Details'))
        for title, value in _details(
                media, item, self.page.video_of(media.uuid),
                edit_rate(self.page.db)):
            info.add(_property_row(title, value))
        if media.latitude is not None:
            row = _property_row(_('Position'),
                                f'{media.latitude:.5f}, {media.longitude:.5f}')
            map_button = Gtk.Button(icon_name='mark-location-symbolic',
                                    valign=Gtk.Align.CENTER,
                                    tooltip_text=_('Show on the map'),
                                    css_classes=['flat'])
            map_button.connect('clicked',
                               lambda _b: self.page._show_on_map(item))
            row.add_suffix(map_button)
            info.add(row)
        self.box.append(info)
        self._add_forget_button()

    def _fill_notes(self, item: MediaItem) -> None:
        """What the notes say of the people in this photo, or the names
        of the note it is."""
        page, media = self.page, item.media
        clear_box(self._notes_box)
        group = Adw.PreferencesGroup()
        if media.note in (FOUND, NOTE):
            names = photo_notes.parse(media.note_read).names
            group.set_title(_('Names of this note'))
            group.set_description(None if media.is_note else _(
                'Read by Carnet, to be checked'))
            for name in names:
                group.add(_property_row(name.name, name.about or '—'))
            check = Gtk.Button(label=_('Check the names…'),
                               halign=Gtk.Align.CENTER, margin_top=6)
            check.connect('clicked', lambda _b: (
                self.flush(), open_notes(page, [item])))
            self._notes_box.append(group)
            self._notes_box.append(check)
            return
        given = photo_notes.named_by(
            media.uuid, [i.media for i in page._items if i.raw is None],
            {page.db.person_uuid(person) for person in media.people})
        if not given:
            return
        group.set_title(_('Names from a note'))
        for note, name in given:
            row = _property_row(name.name, name.about or '—')
            show = Gtk.Button(icon_name='go-next-symbolic',
                              valign=Gtk.Align.CENTER, css_classes=['flat'],
                              tooltip_text=_('Show the note'))
            show.connect('clicked', lambda _b, u=note.uuid: page.select_uuid(
                u, on_its_day=True))
            row.add_suffix(show)
            group.add(row)
        self._notes_box.append(group)

    def _veil_preview(self, item: MediaItem, picture: Gtk.Picture,
                      frame: Gtk.Overlay) -> None:
        """Blurred; a button shows it while it stays selected."""
        veil(picture, self._shown_veiled is not item)
        button = Gtk.Button(
            halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
            css_classes=['pill', 'osd'],
            child=Adw.ButtonContent(icon_name='view-reveal-symbolic',
                                    label=_('Show it')),
            visible=self._shown_veiled is not item)

        def reveal(_button) -> None:
            self._shown_veiled = item
            veil(picture, False)
            button.set_visible(False)
            self._fill_faces(item)
            self.refresh_sound()        # it can be heard too

        button.connect('clicked', reveal)
        frame.add_overlay(button)

    def _caption_facts(self, item: MediaItem) -> caption_suggest.Facts:
        """What Carnet knows of a media (read here, in the main thread).
        """
        page = self.page
        db, project, media = page.db, page.project, item.media
        roles = {row['id']: row['role'] or ''
                 for row in db.project_people(project.id)}
        names = page.people_names()
        nearby = []
        if media.latitude is not None:
            for pin in db.pins(project.id):
                north = (pin.latitude - media.latitude) * 111.0
                east = (pin.longitude - media.longitude) * 111.0 * max(
                    0.1, math.cos(math.radians(media.latitude)))
                if pin.title and math.hypot(north, east) <= 2.0:
                    nearby.append(pin.title)
        said = db.transcript(media.uuid)
        day = format_day(date.fromisoformat(media.day)) if media.day else ''
        return caption_suggest.Facts(
            {PHOTO: 'photo', VIDEO: 'video'}.get(media.kind, 'sound'), day,
            media.place, [(names[p], roles.get(p, '')) for p in media.people
                          if p in names], project.title, list(media.tags),
            category_label(media.category) if media.category else '',
            nearby, said.text[:600] if said is not None else '',
            media.caption)

    def _suggest_caption(self, item: MediaItem, button: Gtk.Button) -> None:
        """A caption written by Gemma, from the facts and the picture."""
        page = self.page
        app = page.window.get_application()
        service = app.transcriber
        missing = service.translation_ready()
        if missing:
            page.window.toast(missing)
            return
        model = service.translation_model()
        projector = transcription.model_path(
            service.models_folder, caption_suggest.MMPROJ.name,
            caption_suggest.MMPROJ.magic)
        facts = self._caption_facts(item)
        language = caption_language(page.db)
        work_dir = service.data_dir
        path = item.path if item.available else None
        kind = item.media.kind
        button.set_sensitive(False)
        stop = threading.Event()
        task = app.activity.add(_('Suggesting a caption for %s')
                                % Path(item.media.rel_path).name, stop.set)
        task.update(-1, '')

        def work() -> None:
            caption, error = '', ''
            with tempfile.TemporaryDirectory(dir=work_dir,
                                             prefix='.picture-') as folder:
                image = _picture_of(path, kind, Path(folder)) \
                    if projector is not None else None
                try:
                    caption = caption_suggest.suggest(
                        facts, model, language, image, projector, stop,
                        work_dir)
                except Cancelled:
                    error = _('Stopped')
                except TranscriptionError as failure:
                    error = str(failure)
            GLib.idle_add(done, caption, error)

        def done(caption: str, error: str) -> bool:
            task.finish()
            button.set_sensitive(True)
            if error:
                page.window.toast(_('No caption suggested: %s') % error)
                return GLib.SOURCE_REMOVE
            if len(self._items) != 1 or self._items[0] is not item:
                return GLib.SOURCE_REMOVE     # another media shown now
            current = self.caption.get_text().strip()
            if not current:
                self.caption.set_text(caption)
                page.window.toast(_('Caption suggested: read it before '
                                    'keeping it'))
                return GLib.SOURCE_REMOVE
            dialog = Adw.AlertDialog(heading=_('Suggested caption'),
                                     body=caption)
            dialog.add_response('keep', _('Keep mine'))
            dialog.add_response('use', _('Use it'))
            dialog.set_response_appearance(
                'use', Adw.ResponseAppearance.SUGGESTED)
            dialog.connect('response', lambda _d, r: r == 'use' and
                           self.caption.set_text(caption))
            dialog.present(page.window)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _transcript_state(self, uuid: str) -> tuple:
        said = self.page.db.transcript(uuid)
        app = self.page.window.get_application()
        return (said.updated_at if said else '',
                uuid in app.transcriber.jobs)

    def _add_transcript_button(self, item: MediaItem) -> None:
        """Transcript of an interview: read it, or have it made."""
        self._shown_transcript = self._transcript_state(item.media.uuid)
        said = self.page.db.transcript(item.media.uuid)
        working = self._shown_transcript[1]
        if said is not None:
            words = said.text
            label = _('Transcript')
            subtitle = words[:140] + ('…' if len(words) > 140 else '')
        else:
            label = _('Transcribe…')
            subtitle = (_('Transcribing…') if working else
                        _('What is said, sentence by sentence, made on this '
                          'computer'))
        row = Adw.ButtonRow(title=label, start_icon_name='carnet-quote-'
                            'symbolic', end_icon_name='go-next-symbolic')
        row.connect('activated', lambda _r: open_transcript(self.page, item))
        group = Adw.PreferencesGroup(description=subtitle)
        group.add(row)
        self.box.append(group)

    def refresh_sound(self) -> None:
        """Something was heard or decided: its section shown again."""
        box = getattr(self, '_sound_box', None)
        if len(self._items) == 1 and box is not None and \
                box.get_root() is not None:
            self._fill_player(self._items[0])
            self._fill_sound(self._items[0])

    def _fill_player(self, item: MediaItem) -> None:
        """Under the picture of a video, its wave: played from a click,
        and seen above."""
        clear_box(self._player_box)
        media = item.media
        self._player_box.set_visible(False)
        if media.kind != VIDEO:
            return
        view = self.page.sound_view()
        sound = view.sound(media.uuid)
        if sound is None and not item.available:
            return
        self._player_box.set_visible(True)
        video = self.page.video_of(media.uuid)
        if video is not None and video.damaged:
            self._player_box.append(Gtk.Label(
                label=_('%s: keep its card as it is, the rest may still be '
                        'recovered') % explain_video(video),
                xalign=0, wrap=True, margin_bottom=12,
                css_classes=['warning', 'caption']))
        listener = self._listen_here(item)
        # Not listened to yet, or without sound: it is played all the same.
        listener.show_sound(self.page.db.levels(media.uuid) or b'',
                            sound or Sound(media.duration),
                            view.problems(media.uuid))
        group = Adw.PreferencesGroup()
        group.add(listener)
        self._player_box.append(group)
        self._show_preview()

    def _fill_sound(self, item: MediaItem) -> None:
        """What is wrong with its sound, and its levels."""
        clear_box(self._sound_box)
        media, service = item.media, self.page.sounds
        if service is None or media.kind not in (AUDIO, VIDEO):
            return
        view = self.page.sound_view()
        sound = view.sound(media.uuid)
        group = Adw.PreferencesGroup(title=_('Sound'))
        if sound is None:
            if not service.ready() or not item.available:
                return
            waiting = media.uuid in service.todo(self.page.project)
            row = Adw.ActionRow(
                title=_('Listening to it…') if waiting
                else _('It could not be read')
                if media.uuid in service.failed else _('Not checked yet'))
            if not waiting:
                button = Gtk.Button(label=_('Check'),
                                    valign=Gtk.Align.CENTER)
                button.connect('clicked', lambda _b:
                               self.page.check_sounds([item]))
                row.add_suffix(button)
            group.add(row)
            self._sound_box.append(group)
            return
        problems, state = view.problems(media.uuid), view.state(media.uuid)
        if not sound.tracks:
            group.add(Adw.ActionRow(title=_('This video has no sound')))
            self._sound_box.append(group)
            return
        # That of a video is under its picture.
        levels = self.page.db.levels(media.uuid)
        if levels and media.kind == AUDIO:
            listener = self._listen_here(item)
            listener.show_sound(levels, sound, problems)
            group.add(listener)
        for problem in problems:
            row = Adw.ActionRow(title=problem_name(problem.kind),
                                subtitle=explain(problem, sound)[0],
                                use_markup=False, activatable=True)
            row.add_prefix(Gtk.Image(icon_name=SOUND_ICONS[problem.kind],
                                     css_classes=['sound-icon']))
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
            row.connect('activated', lambda _r:
                        self.page.open_sounds(media.uuid))
            group.add(row)
        spoken = sound.spoken
        if spoken:
            voice = max(t.voice for t in spoken)
            group.add(_property_row(
                _('Voice level'), f'{level_text(voice)} · ' + (
                    _('good') if voice >= view.limits.low else _('low'))))
        if not sound.silent:
            group.add(_property_row(_('Highest peak'), level_text(
                max(t.peak for t in sound.tracks))))
        if sound.empty_tracks:
            group.add(_property_row(_('Track with nothing on it'), ', '.join(
                map(str, sound.empty_tracks))))
        self._add_sound_decision(group, media, problems, state)
        self._sound_box.append(group)

    def _listen_here(self, item: MediaItem) -> Listener:
        """Plays its sound; the same one while this media is shown, so
        that what plays goes on when the panel is filled again."""
        # The sound of a veiled video is veiled with it.
        path = item.path if item.available and (
            not item.media.veiled or self._shown_veiled is item) else None
        old = self._listener
        if old is not None and (old.uuid, old.path) == (item.media.uuid,
                                                        path):
            if old.get_parent() is not None:    # the former group's list
                old.get_parent().remove(old)
            return old
        if old is not None:
            old.close()
        self._listener = Listener(item.media.uuid, path,
                                  lambda: self._show_preview())
        return self._listener

    def pause(self) -> None:
        if self._listener is not None:
            self._listener.pause()

    def _add_sound_decision(self, group, media: Media, problems,
                            state: str) -> None:
        page = self.page

        def decide(value: str) -> None:
            page.sounds.decide(page.project, media.uuid, value)

        if state and problems:
            row = Adw.ActionRow(title={
                FINE: _('You said it is fine'),
                OTHER: _('Another recording is enough')}.get(
                    state, _('To be recorded again')))
            undo = Gtk.Button(label=_('Undo'), valign=Gtk.Align.CENTER)
            undo.connect('clicked', lambda _b: decide(''))
            row.add_suffix(undo)
            group.add(row)
        elif problems:
            buttons = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8,
                              margin_start=12, margin_end=12)
            fine = Gtk.Button(label=_('It is fine'))
            fine.connect('clicked', lambda _b: decide(FINE))
            again = Gtk.Button(label=_('Record again…'))
            again.connect('clicked', lambda _b: record_again(
                page, media, page.window))
            buttons.append(fine)
            buttons.append(again)
            group.add(Adw.PreferencesRow(child=buttons,
                                         activatable=False))

    # -- several media ----------------------------------------------------

    def _build_many(self, items: list[MediaItem]) -> None:
        self.box.append(Gtk.Label(
            label=ngettext('%d media selected', '%d media selected',
                           len(items)) % len(items),
            xalign=0, css_classes=['title-3']))
        self.box.append(Gtk.Label(
            label=_('Tags and people are added to each media; the other '
                    'fields replace theirs when filled.'),
            xalign=0, wrap=True, css_classes=['dim-label', 'caption']))
        protected = [item for item in items
                     if self.page.protected_names(item.media)]
        if protected:
            self.box.append(anonymity_banner(ngettext(
                '%d of them shows someone who asked for anonymity',
                '%d of them show someone who asked for anonymity',
                len(protected)) % len(protected)))
        self._build_fields(single=False)
        self._set_stars(0)
        self._loading = False
        apply = Gtk.Button(label=ngettext('Apply to %d media',
                                          'Apply to %d media',
                                          len(items)) % len(items),
                           css_classes=['suggested-action', 'pill'],
                           halign=Gtk.Align.CENTER)
        apply.connect('clicked', lambda _b: self._apply_many())
        self.box.append(apply)
        self._add_forget_button()

    def _add_forget_button(self) -> None:
        forget = Gtk.Button(label=_('Remove from the project…'),
                            halign=Gtk.Align.CENTER, margin_top=12,
                            css_classes=['flat', 'destructive-action'])
        forget.connect('clicked',
                       lambda _b: self.page.forget(list(self._items)))
        self.box.append(forget)

    # -- faces ------------------------------------------------------------

    def _fill_faces(self, item: MediaItem) -> None:
        """Who is in the photo: each face, the one named, the one Carnet
        thinks of (to accept or not), or a choice among the people."""
        clear_box(self._faces_box)
        page = self.page
        app = page.window.get_application()
        service = getattr(app, 'faces', None)
        media = item.media
        if service is None or media.kind != PHOTO:
            return
        record = page.db.faces_of(media.uuid)
        if record is None and not service.ready():
            return
        group = Adw.PreferencesGroup(title=_('Faces'))
        self._faces_box.append(group)
        if record is None:
            group.set_description(_('Not looked at yet'))
            return
        found = faces.parse(record.faces)
        if not found:
            group.set_description(_('No face found'))
            return
        everyone = {row['uuid']: row for row in page.db.list_people()}
        known = service.known()
        guesses = faces.suggestions(found, known)
        for index, face in enumerate(found[:12]):
            group.add(self._face_row(item, record, index, face,
                                     guesses.get(index), everyone))

    def _face_row(self, item: MediaItem, record, index: int, face,
                  guess, everyone: dict) -> Adw.ActionRow:
        page = self.page
        service = page.window.get_application().faces
        project = page.project
        media = item.media
        row = Adw.ActionRow(use_markup=False)
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER,
                              width_request=40, height_request=40,
                              valign=Gtk.Align.CENTER,
                              css_classes=['face-crop'])
        veil(picture, media.veiled and self._shown_veiled is not item)
        holder = Gtk.Box(valign=Gtk.Align.CENTER,
                         overflow=Gtk.Overflow.HIDDEN)
        holder.append(picture)
        row.add_prefix(holder)
        self._load_face(item, index, face, picture)

        def flat(icon: str, tip: str, action) -> Gtk.Button:
            button = Gtk.Button(icon_name=icon, tooltip_text=tip,
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'])
            button.connect('clicked', lambda _b: action())
            row.add_suffix(button)
            return button

        def protected(person: str) -> None:
            person_row = everyone.get(person)
            if person_row is not None and person_row['anonymous']:
                row.add_prefix(anonymity_sign())

        if face.person:
            person = everyone.get(face.person)
            row.set_title(person['name'] if person else _('Someone'))
            row.set_subtitle(_('Recognised from the people named')
                             if face.how == faces.LEARNT else '')
            protected(face.person)
            flat('edit-clear-symbolic', _('Not them'), lambda: (
                service.reject(project, media.uuid, index, face.person)))
        elif guess is not None and guess[0] in everyone:
            person, score = guess
            row.set_title(_('%s?') % everyone[person]['name'])
            row.set_subtitle(_('%d%% alike') % round(score * 100))
            protected(person)
            flat('object-select-symbolic', _('Yes, it is them'),
                 lambda: self._name_face(item, index, person))
            flat('window-close-symbolic', _('Not them'), lambda: (
                service.reject(project, media.uuid, index, person)))
        elif face.recognisable:
            row.set_title(_('Unknown'))
            names = sorted(((r['name'], uuid) for uuid, r in
                            everyone.items() if r['id'] in
                            page.people_names()), key=lambda n: fold(n[0]))
            if names:
                menu = Gio.Menu()
                group = Gio.SimpleActionGroup()
                action = Gio.SimpleAction(
                    name='name', parameter_type=GLib.VariantType('s'))
                action.connect('activate', lambda _a, value: (
                    self._name_face(item, index, value.get_string())))
                group.add_action(action)
                for name, uuid in names:
                    menu.append(name, f'face.name::{uuid}')
                button = Gtk.MenuButton(
                    label=_('Who is it?'), menu_model=menu,
                    valign=Gtk.Align.CENTER, css_classes=['flat'])
                button.insert_action_group('face', group)
                row.add_suffix(button)
        else:
            row.set_title(_('Too small to recognise'))
            row.add_css_class('dim-label')
        return row

    def _name_face(self, item: MediaItem, index: int, person: str) -> None:
        """A face is this person: they are named on the photo too."""
        page = self.page
        db, project = page.db, page.project
        service = page.window.get_application().faces
        person_row = next((r for r in db.list_people()
                           if r['uuid'] == person), None)
        if person_row is None:
            return
        service.name(project, item.media.uuid, index, person)
        if person_row['id'] not in item.media.people:
            if person_row['id'] not in page.people_names():
                db.add_to_project(project.id, person_row['id'])
                page.window.people_changed(from_media=True)
            self.flush()
            page.renew([item])
            item.media.people = [*item.media.people, person_row['id']]
            page.save([item])
            self._loading = True
            self.show(self._items)

    def _load_face(self, item: MediaItem, index: int, face,
                   picture: Gtk.Picture) -> None:
        """The face cut from the photo, kept with the thumbnails."""
        service = self.page.window.get_application().faces

        def done(path) -> None:
            if path is not None:
                picture.set_filename(str(path))

        service.face_file(self.page.window, item.media, face, done)

    # -- fields -----------------------------------------------------------

    def _build_fields(self, single: bool) -> None:
        self._loading = True
        page = self.page
        db, project = page.db, page.project
        group = Adw.PreferencesGroup()
        self.caption = Adw.EntryRow(title=_('Caption'))
        # Shortcuts: =pm= becomes "Prime Minister" as soon as typed.
        codes = caption_codes(db)
        self.caption.connect('changed', lambda row: _expand_in(row, codes))
        if single and self._items:
            suggest = Gtk.Button(icon_name='star-new-symbolic',
                                 valign=Gtk.Align.CENTER,
                                 css_classes=['flat'],
                                 tooltip_text=_('Suggest a caption'))
            item = self._items[0]
            suggest.connect('clicked', lambda b: self._suggest_caption(
                item, b))
            self.caption.add_suffix(suggest)
        self.place = TokenEntryRow(_('Place'), unique_names([
            *db.media_place_names(project.id), *project.places,
            *db.place_names(), *world_places()]))
        pin = Gtk.Button(icon_name='mark-location-symbolic',
                         valign=Gtk.Align.CENTER, css_classes=['flat'],
                         tooltip_text=_('Place on the map…'))
        pin.connect('clicked', lambda _b: page.place_on_map(
            list(self._items)))
        self.place.add_suffix(pin)
        self.tags = TokenEntryRow(_('Tags (comma separated)') if single
                                  else _('Add tags'),
                                  db.media_tag_names(project.id))
        self.people = TokenEntryRow(_('People (comma separated)') if single
                                    else _('Add people'),
                                    sorted(page.people_names().values(),
                                           key=fold))
        # Leaving People saves the name being typed (see _save_single).
        leave = Gtk.EventControllerFocus()
        leave.connect('leave', lambda _c: self._on_changed())
        self.people.add_controller(leave)
        # The categories of photos, videos or sounds; for a selection
        # mixing them, all of those.
        self._category_keys = categories_for(
            [item.media.kind for item in self._items])
        current = {item.media.category for item in self._items}
        self._category_keys += [k for k in sorted(current)
                                if k and k not in self._category_keys]
        self.category = Adw.ComboRow(
            title=_('Category'), use_markup=False,
            model=Gtk.StringList.new(
                ['—' if single else _('Unchanged'),
                 *[category_label(key) for key in self._category_keys]]))
        self.label_row = Adw.ComboRow(
            title=_('Colour label'), use_markup=False,
            model=Gtk.StringList.new(
                ['—' if single else _('Unchanged'),
                 *[label_name(name) for name in LABELS]]))
        stars = Adw.ActionRow(title=_('Rating'))
        self.stars = []
        star_box = Gtk.Box(valign=Gtk.Align.CENTER)
        for number in range(1, 6):
            button = Gtk.Button(icon_name='non-starred-symbolic',
                                css_classes=['flat', 'circular'],
                                tooltip_text=str(number))
            button.connect('clicked', self._on_star, number)
            star_box.append(button)
            self.stars.append(button)
        stars.add_suffix(star_box)
        for row in (self.caption, self.place, self.tags, self.people,
                    self.category, self.label_row, stars):
            group.add(row)
        if single and self._items and self._items[0].media.kind != AUDIO:
            shown = self._items[0]
            veiled = Adw.SwitchRow(
                title=_('Veiled'), active=shown.media.veiled,
                subtitle=_('Blurred on screen, never in the files'))
            veiled.connect('notify::active', lambda row, _p: self._on_veiled(
                shown, row.get_active()))
            group.add(veiled)
        self.box.append(group)
        if single:
            for row in (self.caption, self.place, self.tags, self.people):
                row.connect('changed', self._on_changed)
            self.category.connect('notify::selected', self._on_changed)
            self.label_row.connect('notify::selected', self._on_changed)

    def _on_veiled(self, item: MediaItem, on: bool) -> None:
        self.flush()
        self._shown_veiled = None
        # Once GTK is done with the switch: the panel is made again.
        GLib.idle_add(lambda: self.page.veil([item], on) and False)

    def _set_stars(self, rating: int) -> None:
        self._rating = rating
        for number, button in enumerate(self.stars, start=1):
            button.set_icon_name('starred-symbolic' if number <= rating
                                 else 'non-starred-symbolic')

    def _on_star(self, _button, number: int) -> None:
        self._set_stars(0 if number == self._rating else number)
        if len(self._items) == 1:
            self._on_changed()

    def _on_changed(self, *_args) -> None:
        if self._loading:
            return
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(SAVE_DELAY_MS, self._save_single)

    def _place_text(self) -> str:
        return self.place.get_text().strip().strip(',').strip()

    def _category(self) -> str | None:
        index = self.category.get_selected()
        return self._category_keys[index - 1] if index > 0 else None

    def _form_values(self) -> dict:
        """What the fields of one media say."""
        index = self.label_row.get_selected()
        return {'caption': self.caption.get_text().strip(),
                'place': self._place_text(),
                'tags': _split(self.tags.get_text()),
                'people': [fold(n) for n in self._finished_people()],
                'category': self._category() or '',
                'rating': self._rating,
                'label': LABELS[index - 1] if index > 0 else ''}

    def _save_single(self) -> bool:
        """Save what was changed in the fields, and only that: the
        rating given meanwhile in the light table, or a field changed by
        another computer, is never written back as it was shown."""
        self._save_source = 0
        if len(self._items) != 1:
            return GLib.SOURCE_REMOVE
        item = self._items[0]
        media = item.media
        now = self._form_values()
        before = getattr(self, '_form', {})
        changed = [name for name, value in now.items()
                   if before.get(name) != value]
        if not changed:
            return GLib.SOURCE_REMOVE
        fresh = self.page.db.media_by_uuid(media.uuid)
        if fresh is None:
            # Removed meanwhile (here, or by another computer): saving
            # would bring it back. The sheet empties, and says why.
            self._form = now
            self._items = []
            clear_box(self.box)
            self.page.window.toast(_('This media was removed meanwhile: '
                                     'what was typed is not kept'))
            return GLib.SOURCE_REMOVE
        # Everything as the database has it now (a position or a
        # checksum changed meanwhile is not written back as it was)…
        for one in dataclass_fields(fresh):
            setattr(media, one.name, getattr(fresh, one.name))
        # …but what was changed in the sheet.
        for name in changed:
            if name == 'tags':
                # What was typed is applied to the tags it has now: one
                # added meanwhile (light table, another computer) stays.
                media.tags = merge_edit(fresh.tags, before.get('tags', []),
                                        now['tags'])
            elif name == 'people':
                by_name = {fold(n): pid for pid, n
                           in self.page.people_names().items()}
                shown = [by_name[n] for n in before.get('people', [])
                         if n in by_name]
                wanted = self.page.person_ids(self._finished_people())
                media.people = merge_edit(fresh.people, shown, wanted,
                                          key=lambda pid: pid)
            else:
                setattr(media, name, now[name])
                if name == 'place':
                    media.place_auto = False    # the reporter's own now
        self._form = now
        # Saved here: the panel stays as it is (rebuilding it would close
        # the suggestions being chosen).
        self._saving_here = True
        try:
            self.page.save([item])
        finally:
            self._saving_here = False
        if 'people' in changed:
            self._fill_notes(item)      # what the notes say of them
        return GLib.SOURCE_REMOVE

    def _finished_people(self) -> list[str]:
        """The names of People, but the one still being typed: a pause
        while typing "Amad" must not make a person of it."""
        text = self.people.get_text()
        names = _split(text)
        typing = not getattr(self, '_flushing', False) and (
            self.people.get_focus_child() is not None
            or self.people.has_focus())
        if typing and names and not text.rstrip().endswith(','):
            known = {fold(n) for n in self.page.people_names().values()}
            if fold(names[-1]) not in known:
                names = names[:-1]
        return names

    def flush(self, finished: bool = True) -> None:
        """Save now, the name being typed in People too (another media
        is shown, the window closes…) unless `finished` is false (the
        same media shown again: it is not a person yet)."""
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._flushing = finished
            try:
                self._save_single()
            finally:
                self._flushing = False

    def _apply_many(self) -> None:
        tags = _split(self.tags.get_text())
        people = self.page.person_ids(_split(self.people.get_text()))
        caption = self.caption.get_text().strip()
        place = self._place_text()
        category = self._category()
        self.page.renew(self._items)
        for item in self._items:
            media = item.media
            media.tags = unique_names([*media.tags, *tags])
            media.people = list(dict.fromkeys([*media.people, *people]))
            if caption:
                media.caption = caption
            if place:
                media.place, media.place_auto = place, False
            if category is not None:
                media.category = category
            if self._rating:
                media.rating = self._rating
            index = self.label_row.get_selected()
            if index > 0:
                media.label = LABELS[index - 1]
        self.page.save(self._items)
        self.page.window.toast(ngettext('%d media updated',
                                        '%d media updated',
                                        len(self._items))
                               % len(self._items))
        self.show(self._items)


def _property_row(title: str, value: str) -> Adw.ActionRow:
    row = Adw.ActionRow(use_markup=False, css_classes=['property'],
                        subtitle_selectable=True)
    row.set_title(title)
    row.set_subtitle(value)
    return row


def _details(media: Media, item: MediaItem,
             video: Video | None = None,
             edit: float = 0.0) -> list[tuple[str, str]]:
    rows = []
    if media.captured_at:
        when = datetime.fromisoformat(media.captured_at)
        rows.append((_('Taken'),
                     f'{format_date(when.date())}, {when:%H:%M:%S}'))
    camera = ' · '.join(p for p in (media.camera, media.lens) if p)
    if camera:
        rows.append((_('Camera'), camera))
    size = []
    if media.width and media.height:
        width, height = media.width, media.height
        if media.kind == VIDEO and is_upright(item.texture):
            # Imported before Carnet knew which way it was filmed.
            width, height = sorted((width, height))
        size.append(f'{width} × {height}')
    if media.duration:
        size.append(duration_text(media.duration))
    size.append(GLib.format_size(media.size))
    rows.append((_('Size'), ' · '.join(size)))
    if video is not None and video.rate:
        rate = _('%s fps') % rate_text(video.rate)
        if video.variable:
            rate = _('%s, variable') % rate
        elif edit and not goes_with(video.rate, edit):
            rate += ' · ' + _('you edit at %s fps') % rate_text(edit)
        rows.append((_('Frame rate'), rate))
    if media.original_name != Path(media.rel_path).name:
        rows.append((_('Original name'), media.original_name))
    rows.append((_('File'), home_relative(item.path) if item.path
                 else media.rel_path))
    for copy in item.copies:
        rows.append((_('Camera JPEG'), home_relative(copy.path)
                     if copy.path else copy.media.rel_path))
    return rows


def home_relative(path: Path) -> str:
    """'~/Pictures/…' for a file of the home folder, as GNOME shows it."""
    home = Path(GLib.get_home_dir())
    try:
        return str(Path('~') / path.relative_to(home))
    except ValueError:
        return str(path)
