# media_panel.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The panel at the right of Media: the media selected.

One: its picture (or its wave), its stars and colour, its caption being
written with what is delivered around it, then one subject at a time:
place, people, tags, what is said, what is wrong, the file. Several: a
caption for all or one by one, and what they have in common.
"""

from __future__ import annotations

import math
import tempfile
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from datetime import date, datetime
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path
from typing import TYPE_CHECKING

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from . import caption_suggest, exif, faces, images, photo_notes
from .dates import format_date, format_day, upper_first
from .db import AUDIO, FOUND, NOTE, PHOTO, REJECTED, VIDEO, Media
from .delivery import (added_by_template, around_caption,
                       caption_language)
from .media import (Cancelled, caption_codes, categories_for,
                    category_label, duration_text)
from .notes_dialog import open_notes
from .map_page import SmallMap
from .gear import gear_name
from .panel_widgets import (CaptionEditor, NamesField, Preview, SortingRow,
                            Tabs, small_picture)
from .places import world_places
from .sound_check import FINE, OTHER, Sound
from .sound_widgets import (ICONS as SOUND_ICONS, explain, level_text,
                            problem_name)
from .checks_window import Listener, record_again
from .textutils import fold, merge_edit, unique_names
from .thumbnails import stream_facts, video_frame
from .tokenentry import TokenEntryRow
from .transcript_window import open_transcript
from .transcription import TranscriptionError
from .video_check import CUT, Video, goes_with, other_rates, other_sizes
from .video_check import rate_text
from .video_service import edit_rate, explain as explain_video, look_name
from .video_service import look_text, looks_wrong
from .video_service import problem_name as video_problem
from .widgets import (anonymity_banner, anonymity_sign, clear_box, veil)

if TYPE_CHECKING:
    from .media_page import MediaItem, MediaPage

SAVE_DELAY_MS = 500
MOST_LISTED = 100           # captions written one by one, in the panel
SENTENCES = 40              # of a transcript, in the panel
BEFORE_CUT = 5.0            # seconds seen again before a video stops


def is_upright(picture: Gdk.Paintable | None) -> bool:
    """Whether a thumbnail or a video is taller than wide (a portrait, a
    phone…)."""
    return picture is not None and picture.get_intrinsic_height() > \
        picture.get_intrinsic_width()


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
        # Upright, and no larger than it is looked at.
        picture = images.load_photo(path, 1600)
        if picture is None:
            return None
        target = folder / 'picture.jpg'
        picture.savev(str(target), 'jpeg', ['quality'], ['90'])
        return target
    except (OSError, GLib.Error):
        return None


class MediaPanel(Gtk.Box):
    """The selected media: a picture, a caption, and what is known.

    One media is saved as it is edited. For several, each change is
    applied at once to all of them, and can be undone; only a caption
    for all waits for its button.
    """

    def __init__(self, page: MediaPage):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         css_classes=['media-panel'])
        self.page = page
        self._items: list[MediaItem] = []
        self._loading = False
        self._save_source = 0
        self._watch: tuple[MediaItem, int] | None = None
        self._shown_transcript: tuple | None = None
        self._shown_veiled: MediaItem | None = None     # its veil lifted
        self._listener: Listener | None = None  # plays the sound shown
        self._tab = 'file'                      # stays from one to another
        self._one_by_one = True                 # captions of several
        self._writing: MediaItem | None = None  # then, the one written
        self._facts: dict[tuple, dict] = {}     # read from the files
        self.caption: CaptionEditor | None = None
        self._unnamed = False                   # a face nobody named
        self.connect('unmap', lambda _p: self.pause())
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                           margin_top=12, margin_bottom=18,
                           margin_start=12, margin_end=12)
        self.scroll = Gtk.ScrolledWindow(
            child=self.box, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(self.scroll)
        self.actions = Gtk.Box(spacing=8, css_classes=['panel-actions'])
        self.append(self.actions)

    def refresh(self) -> None:
        if self._items:
            self.show(self._items)

    def shown_items(self) -> list[MediaItem]:
        """The media the panel is about."""
        return list(self._items)

    def refresh_media(self, uuid: str) -> None:
        """Show again what is said in a media (its transcript)."""
        if len(self._items) == 1 and self._items[0].media.uuid == uuid \
                and self._shown_transcript is not None and \
                self._shown_transcript != self._transcript_state(uuid):
            self._fill_speech(self._items[0])

    def refresh_faces(self) -> None:
        """Faces found or named: the faces of the media shown again."""
        if len(self._items) == 1 and getattr(self, '_faces_box', None) \
                is not None and self._faces_box.get_root() is not None:
            self._fill_faces(self._items[0])
            self._mark_tabs()

    def refresh_if_showing(self, items: list[MediaItem]) -> None:
        """Items changed elsewhere (the light table): show them again."""
        if getattr(self, '_saving_here', False):
            return
        if not self._save_source and any(i in self._items for i in items):
            self._loading = True
            self.show(self._items)

    def show(self, items: list[MediaItem]) -> None:
        again = items == self._items
        self.flush(finished=not again)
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
        self._loading = True        # the fields being left say nothing
        where = self.scroll.get_vadjustment().get_value() if again else 0.0
        self._shown_transcript = self.caption = None
        clear_box(self.box)
        if len(items) == 1:
            self._build_single(items[0])
        elif items:
            self._build_many(items)
        self._loading = False
        self._fill_actions()
        GLib.idle_add(lambda: self.scroll.get_vadjustment().set_value(where)
                      and False)

    def _header(self, title: str, items: list[MediaItem],
                *after: Gtk.Widget) -> None:
        """Its name, and what can be done (the menu of a right click)."""
        line = Gtk.Box(spacing=4)
        line.append(Gtk.Label(label=title, xalign=0, hexpand=True,
                              ellipsize=Pango.EllipsizeMode.MIDDLE,
                              tooltip_text=title, css_classes=['heading']))
        for widget in after:
            line.append(widget)
        menu = Gtk.Button(icon_name='view-more-symbolic',
                          tooltip_text=_('More actions'),
                          css_classes=['flat'])
        menu.connect('clicked', lambda b: (
            self.flush(), self.page.item_menu(items, b, b.get_width() / 2,
                                              b.get_height())))
        line.append(menu)
        self.box.append(line)

    # -- one media --------------------------------------------------------

    def _build_single(self, item: MediaItem) -> None:
        media = item.media
        folder = Gtk.Button(icon_name='folder-open-symbolic',
                            tooltip_text=_('Show in folder'),
                            visible=item.available, css_classes=['flat'])
        folder.connect('clicked', lambda _b: self.page.show_in_folder(item))
        self._header(Path(media.rel_path).name, [item], folder)
        self._add_picture(item)
        self._player_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.box.append(self._player_box)
        self._fill_player(item)
        self._show_preview()
        # The essential of the file, whatever the tab.
        self._quick = Gtk.Label(xalign=0, hexpand=True,
                                ellipsize=Pango.EllipsizeMode.END,
                                css_classes=['dim-label', 'numeric'])
        line = Gtk.Box(spacing=8, css_classes=['caption'], margin_start=2,
                       margin_end=2)
        line.append(self._quick)
        if media.captured_at:
            line.append(Gtk.Label(
                label=f'{datetime.fromisoformat(media.captured_at):%H:%M}',
                css_classes=['dim-label', 'numeric']))
        self.box.append(line)
        self.sorting = SortingRow(lambda _n, _v: self._on_changed())
        self.sorting.show_sorting(media.rating, media.label)
        self.box.append(self.sorting)
        self._warnings = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=12)
        self.box.append(self._warnings)
        self._fill_warnings(item)

        self.caption = self._editor(item)
        self.caption.set_text(media.caption)
        self.caption.connect('changed', lambda _e: self._on_changed())
        self.box.append(self.caption)

        self.tabs = Tabs(self._on_tab)
        self._file_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=12)
        self.tabs.add('file', _('File'), 'help-about-symbolic',
                      self._file_box)
        self.tabs.add('place', _('Place'), 'mark-location-symbolic',
                      self._place_tab(item))
        self.tabs.add('people', _('People'), 'system-users-symbolic',
                      self._people_tab(item))
        self.tabs.add('tags', _('Tags'), 'carnet-tag-symbolic',
                      self._tags_tab(item))
        if media.kind in (AUDIO, VIDEO):
            self._speech_box = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=12)
            self.tabs.add('speech', _('Speech'), 'carnet-quote-symbolic',
                          self._speech_box)
            self._sound_box = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL)
            self.tabs.add('checks', _('Checks'), 'object-select-symbolic',
                          self._sound_box)
            self._fill_speech(item)
            self._fill_checks(item)
        self.box.append(self.tabs)
        self.tabs.select(self._tab)
        self._loading = False
        self._form = self._form_values()
        self._show_file(item)
        self._show_delivered()
        self._mark_tabs()

    def _add_picture(self, item: MediaItem) -> None:
        """The photo or video; a sound has its wave instead."""
        media = item.media
        if media.kind == AUDIO:
            self._show_preview = lambda: None
            return
        picture = Preview(content_fit=Gtk.ContentFit.CONTAIN,
                          paintable=item.texture, tooltip_text=_('Open'))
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
        self._show_preview = show_preview
        self._watch = (item, item.connect('notify::texture', show_preview))
        frame = Gtk.Overlay(child=picture, overflow=Gtk.Overflow.HIDDEN)
        self.box.append(frame)
        if media.veiled:
            self._veil_preview(item, picture, frame)
        else:
            self._shown_veiled = None

    def _fill_warnings(self, item: MediaItem) -> None:
        """What must be known before writing: anonymity, a file away or
        damaged."""
        clear_box(self._warnings)
        protected = self.page.protected_names(item.media)
        if protected:
            self._warnings.append(anonymity_banner(ngettext(
                '%s asked for anonymity: do not publish a recognisable '
                'face or the name',
                '%s asked for anonymity: do not publish recognisable faces '
                'or their names', len(protected))
                % ', '.join(protected)))
        if not item.available:
            self._warnings.append(Gtk.Label(
                label=self.page.absence_text(item),
                xalign=0, wrap=True, css_classes=['warning', 'caption']))
        page, media, said = self.page, item.media, []
        if media.uuid in page.broken:
            said.append(_('Damaged since the import'))
        photo = page.checks().bad_video(media.uuid) \
            if media.kind == PHOTO else None
        if photo is not None:
            said.append(_('%s: keep the card') % explain_video(photo, PHOTO))
        for text in said:
            self._warnings.append(Gtk.Label(
                label=text, xalign=0, wrap=True,
                css_classes=['warning', 'caption']))
        self._warnings.set_visible(
            self._warnings.get_first_child() is not None)

    def _editor(self, item: MediaItem, small: bool = False
                ) -> CaptionEditor:
        """Where the caption of a media is written."""
        editor = CaptionEditor(caption_codes(self.page.db),
                               _('What is seen here?')
                               if item.media.kind == PHOTO else _('Caption'),
                               small, plain=item.media.kind != PHOTO)
        editor.connect('done', lambda _e: self.flush())
        editor.connect('next', lambda _e: self._go_next())
        editor.add_action(
            _('Suggest'), 'star-new-symbolic',
            lambda button: self._suggest_caption(item, editor, button)) \
            .set_tooltip_text(_('Suggest a caption'))
        return editor

    def _show_delivered(self) -> None:
        """In grey, what goes with the caption of a photo when it is
        delivered."""
        if len(self._items) != 1 or self.caption is None or \
                self._items[0].media.kind != PHOTO:
            return
        page = self.page
        shown = replace(self._items[0].media, place=self._place_text(),
                        caption=self.caption.get_text())
        self.caption.show_around(*around_caption(
            page.db, shown, page.people_names(), page.project.title))

    def _on_tab(self, name: str) -> None:
        self._tab = name

    def _mark_tabs(self) -> None:
        """A dot where something is missing."""
        media = self._items[0].media
        self.tabs.set_dot('place', not self._place_text())
        self.tabs.set_dot('tags', not self.tags.names
                          and not self._category())
        self.tabs.set_dot('people', media.kind == PHOTO and
                          self._unnamed)

    @staticmethod
    def _page_box(*widgets: Gtk.Widget) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for widget in widgets:
            box.append(widget)
        return box

    # -- its tabs ---------------------------------------------------------

    def _place_row(self, title: str, **kwargs) -> TokenEntryRow:
        page = self.page
        row = TokenEntryRow(title, unique_names([
            *page.db.media_place_names(page.project.id),
            *page.project.places, *page.db.place_names(),
            *world_places()]), **kwargs)
        pin = Gtk.Button(icon_name='mark-location-symbolic',
                         valign=Gtk.Align.CENTER, css_classes=['flat'],
                         tooltip_text=_('Place on the map…'))
        pin.connect('clicked', lambda _b: page.place_on_map(
            list(self._items)))
        row.add_suffix(pin)
        return row

    def _place_tab(self, item: MediaItem) -> Gtk.Widget:
        media = item.media
        group = Adw.PreferencesGroup()
        self.place = self._place_row(_('Place'))
        self.place.set_text(media.place)
        self.place.connect('changed', lambda _r: self._on_changed())
        group.add(self.place)
        if media.latitude is not None:
            row = _property_row(_('Position'),
                                f'{media.latitude:.5f}, {media.longitude:.5f}')
            show = Gtk.Button(label=_('Map'), valign=Gtk.Align.CENTER,
                              tooltip_text=_('Show on the map'),
                              css_classes=['flat', 'accent'])
            show.connect('clicked',
                         lambda _b: self.page._show_on_map(item))
            row.add_suffix(show)
            group.add(row)
        return self._page_box(group, *self._small_map([item]))

    def _small_map(self, items: list[MediaItem]) -> list[Gtk.Widget]:
        """The map of the media that have a position; none without, nor
        when the maps are not loaded (Preferences › Privacy)."""
        located = [i for i in items if i.media.latitude is not None
                   and i.media.longitude is not None]
        if not located or \
                self.page.db.get_setting('map_tiles', '1') != '1':
            return []
        return [SmallMap([(i.media.latitude, i.media.longitude)
                          for i in located],
                         lambda: self.page._show_on_map(located[0]))]

    def _names(self) -> list[str]:
        return sorted(self.page.people_names().values(), key=fold)

    def _people_tab(self, item: MediaItem) -> Gtk.Widget:
        page = self.page
        roles = {fold(row['name']): row['role'] or ''
                 for row in page.db.project_people(page.project.id)}

        def person(name: str) -> Adw.ActionRow:
            row = Adw.ActionRow(title=name, use_markup=False,
                                subtitle=roles.get(fold(name), ''))
            add = Gtk.Button(icon_name='insert-text-symbolic',
                             valign=Gtk.Align.CENTER,
                             tooltip_text=_('Add to the caption'),
                             css_classes=['flat', 'circular'])
            add.connect('clicked', lambda _b: self.caption.insert(name))
            row.add_suffix(add)
            return row

        self.people = NamesField(_('Add someone'), self._names(),
                                 lambda _n, _a: self._on_changed(), person)
        names = page.people_names()
        self.people.set_names(names[p] for p in item.media.people
                              if p in names)
        self._notes_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._faces_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._fill_notes(item)
        self._fill_faces(item)
        return self._page_box(self.people, self._notes_box, self._faces_box)

    def _tags_tab(self, item: MediaItem) -> Gtk.Widget:
        self.tags = NamesField(
            _('Add tags'),
            self.page.db.media_tag_names(self.page.project.id),
            lambda _n, _a: self._on_changed())
        self.tags.set_names(item.media.tags)
        group = Adw.PreferencesGroup()
        self.category = self._category_row('—')
        keys = self._category_keys
        self.category.set_selected(keys.index(item.media.category) + 1
                                   if item.media.category in keys else 0)
        self.category.connect('notify::selected', self._on_changed)
        group.add(self.category)
        return self._page_box(self.tags, group)

    def _category_row(self, none: str) -> Adw.ComboRow:
        """The categories of photos, videos or sounds; for a selection
        mixing them, all of those."""
        self._category_keys = categories_for(
            [item.media.kind for item in self._items])
        current = {item.media.category for item in self._items}
        self._category_keys += [k for k in sorted(current)
                                if k and k not in self._category_keys]
        return Adw.ComboRow(
            title=_('Category'), use_markup=False,
            model=Gtk.StringList.new(
                [none, *[category_label(k) for k in self._category_keys]]))

    def _fill_speech(self, item: MediaItem) -> None:
        """What is said: its first sentences, or have it transcribed."""
        clear_box(self._speech_box)
        uuid = item.media.uuid
        self._shown_transcript = self._transcript_state(uuid)
        said = self.page.db.transcript(uuid)
        group = Adw.PreferencesGroup()
        if said is None:
            group.set_description(
                _('Transcribing…') if self._shown_transcript[1] else
                _('What is said, sentence by sentence, made on this '
                  'computer'))
        parts = said.parts() if said is not None else []
        row = Adw.ButtonRow(
            title=_('Transcribe…') if said is None else
            _('Open the transcript') if len(parts) <= SENTENCES else
            _('Open the transcript (%d)') % len(parts),
            end_icon_name='go-next-symbolic')
        row.connect('activated', lambda _r: open_transcript(self.page, item))
        group.add(row)          # above: the sentences may be many
        for start, _end, text in parts[:SENTENCES]:
            group.add(self._sentence(start / 1000, text.strip()))
        self._speech_box.append(group)

    def _sentence(self, at: float, text: str) -> Gtk.Widget:
        """One sentence, whole, in as little room as it takes."""
        line = Gtk.Box(spacing=8, margin_top=2, margin_bottom=2,
                       margin_start=10, margin_end=4)
        line.append(Gtk.Label(
            label=duration_text(at), yalign=0, margin_top=6,
            css_classes=['caption', 'dim-label', 'numeric']))
        line.append(Gtk.Label(
            label=text, xalign=0, yalign=0, wrap=True, hexpand=True,
            margin_top=6, margin_bottom=6,
            wrap_mode=Pango.WrapMode.WORD_CHAR, css_classes=['caption']))
        add = Gtk.Button(icon_name='carnet-quote-symbolic',
                         valign=Gtk.Align.CENTER,
                         tooltip_text=_('Quote it in the caption'),
                         css_classes=['flat', 'circular'])
        add.connect('clicked', lambda _b: self.caption.insert(
            _('“%s”') % text))
        line.append(add)
        row = Adw.ActionRow(activatable=True, css_classes=['sentence'],
                            tooltip_text=_('Play from here'))
        row.set_child(line)
        row.connect('activated', lambda _r: self._play(at))
        return row

    def _play(self, seconds: float) -> None:
        if self._listener is not None and self._listener.path is not None:
            self._listener.play(max(0.0, seconds))

    # -- its file ---------------------------------------------------------

    def _show_file(self, item: MediaItem) -> None:
        """How it was taken, read from the file (never kept: the photos
        of an earlier Carnet have it too)."""
        key = (item.media.uuid, item.path)
        facts = self._facts.get(key)
        self._fill_file(item, facts or {})
        if facts is not None or not item.available or item.path is None:
            return
        path, kind = item.path, item.media.kind

        def work() -> None:
            found = exif.read_exposure(path) if kind == PHOTO \
                else stream_facts(path)
            GLib.idle_add(done, found)

        def done(found: dict) -> bool:
            if len(self._facts) > 300:
                self._facts.clear()
            self._facts[key] = found
            if len(self._items) == 1 and self._items[0] is item:
                self._fill_file(item, found)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _fill_file(self, item: MediaItem, facts: dict) -> None:
        clear_box(self._file_box)
        media = item.media
        video = self.page.video_of(media.uuid)
        shot = shooting(media, facts, video, is_upright(item.texture))
        self._quick.set_label('' if media.kind == AUDIO else ' · '.join(
            quick for _value, _title, quick in shot if quick))
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       css_classes=['card'])
        if shot:
            numbers = Gtk.Box(homogeneous=True, margin_top=10,
                              margin_bottom=10, css_classes=['shooting'])
            for value, title, _quick in shot:
                cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                cell.append(Gtk.Label(
                    label=value, css_classes=['heading', 'numeric'],
                    ellipsize=Pango.EllipsizeMode.END, selectable=True))
                cell.append(Gtk.Label(
                    label=title, css_classes=['dim-label', 'caption'],
                    ellipsize=Pango.EllipsizeMode.END))
                numbers.append(cell)
            card.append(numbers)
            card.append(Gtk.Separator())
        grid = Gtk.Grid(row_spacing=6, column_spacing=12, margin_top=12,
                        margin_bottom=12, margin_start=12, margin_end=12)
        for line, (title, value) in enumerate(_details(
                media, item, video, edit_rate(self.page.db))):
            grid.attach(Gtk.Label(label=title, xalign=0, yalign=0,
                                  css_classes=['dim-label', 'caption']),
                        0, line, 1, 1)
            grid.attach(Gtk.Label(
                label=value, xalign=0, wrap=True, hexpand=True,
                selectable=True, css_classes=['caption'],
                wrap_mode=Pango.WrapMode.WORD_CHAR), 1, line, 1, 1)
        card.append(grid)
        self._file_box.append(card)
        if media.kind == PHOTO and item.available and item.path is not None:
            button = Gtk.Button(label=_('All EXIF data…'),
                                halign=Gtk.Align.START,
                                css_classes=['flat', 'accent'])
            button.connect('clicked', lambda _b: self._all_tags(item))
            self._file_box.append(button)
        elif media.kind == PHOTO:
            self._file_box.append(Gtk.Label(
                label=_('How it was taken is written in its file, which is '
                        'not here.'), xalign=0, wrap=True,
                css_classes=['dim-label', 'caption']))

    def _all_tags(self, item: MediaItem) -> None:
        found = exif.all_tags(item.path)
        if not found:
            self.page.window.toast(_('No EXIF data could be read'))
            return
        TagsDialog(Path(item.media.rel_path).name, found).present(
            self.page.window)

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
            media.caption, added_by_template(db, media)
            if media.kind == PHOTO else frozenset())

    def _suggest_caption(self, item: MediaItem, editor: CaptionEditor,
                         button: Gtk.Button) -> None:
        """A caption written by Gemma, from the facts and the picture."""
        page = self.page
        app = page.window.get_application()
        service = app.transcriber
        missing = service.translation_ready()
        if missing:
            page.window.toast(missing)
            return
        model = service.translation_model()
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
        waiting = editor.placeholder.get_label()
        editor.placeholder.set_label(
            _('Writing…') if kind == AUDIO else _('Looking at it…'))

        def written(text: str) -> bool:
            # Where the caption will be, but not yet a caption to keep.
            if text and not button.get_sensitive():
                editor.placeholder.set_label(text)
            return GLib.SOURCE_REMOVE

        def work() -> None:
            caption, error = '', ''
            with tempfile.TemporaryDirectory(dir=work_dir,
                                             prefix='.picture-') as aside:
                image = _picture_of(path, kind, Path(aside))
                try:
                    caption = caption_suggest.suggest(
                        facts, model, language, image, stop,
                        lambda text: GLib.idle_add(written, text))
                except Cancelled:
                    error = _('Stopped')
                except TranscriptionError as failure:
                    error = str(failure)
            GLib.idle_add(done, caption, error)

        def done(caption: str, error: str) -> bool:
            task.finish()
            button.set_sensitive(True)
            editor.placeholder.set_label(waiting)
            if error:
                page.window.toast(_('No caption suggested: %s') % error)
                return GLib.SOURCE_REMOVE
            if self.caption is not editor or editor.get_root() is None:
                return GLib.SOURCE_REMOVE     # another media shown now
            current = editor.get_text().strip()
            if not current:
                editor.set_text(caption)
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
                           editor.set_text(caption))
            dialog.present(page.window)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _transcript_state(self, uuid: str) -> tuple:
        said = self.page.db.transcript(uuid)
        app = self.page.window.get_application()
        return (said.updated_at if said else '',
                uuid in app.transcriber.jobs)

    # -- its sound and its checks -----------------------------------------

    def refresh_sound(self) -> None:
        """Something was heard, checked or decided: shown again."""
        if len(self._items) == 1:
            self._fill_warnings(self._items[0])
        if len(self._items) != 1 or \
                self._items[0].media.kind not in (AUDIO, VIDEO):
            return
        self._fill_player(self._items[0])
        self._fill_checks(self._items[0])
        self._show_file(self._items[0])

    def _fill_player(self, item: MediaItem) -> None:
        """The wave of a sound, or of a video under its picture: played
        from a click, and seen above."""
        clear_box(self._player_box)
        media = item.media
        self._player_box.set_visible(False)
        if media.kind not in (AUDIO, VIDEO):
            return
        view = self.page.sound_view()
        sound = view.sound(media.uuid)
        if sound is None and not item.available:
            return
        self._player_box.set_visible(True)
        video = self.page.video_of(media.uuid)
        if video is not None and video.damaged and media.uuid not in \
                self.page.videos.fine(self.page.project):
            self._player_box.append(Gtk.Label(
                label=_('%s: keep the card') % explain_video(video),
                xalign=0, wrap=True, margin_bottom=12,
                css_classes=['warning', 'caption']))
        listener = self._listen_here(item)
        # Not listened to yet, or without sound: it is played all the same.
        listener.show_sound(self.page.db.levels(media.uuid) or b'',
                            sound if sound is not None and sound.tracks
                            else Sound(media.duration),
                            view.problems(media.uuid),
                            video if video is not None and
                            video.state == CUT else None)
        group = Adw.PreferencesGroup()
        group.add(listener)
        self._player_box.append(group)
        self._show_preview()

    def _fill_checks(self, item: MediaItem) -> None:
        """What is wrong with its pictures and its sound: a line each, a
        single one when all is well."""
        clear_box(self._sound_box)
        media = item.media
        group = Adw.PreferencesGroup()
        good: list[str] = []            # what is said when all is well
        waits, wrong = self._check_video(item, group, good)
        seen = media.kind == AUDIO or bool(good)
        heard = self._check_sound(item, group, good)
        wrong = wrong or heard == 'wrong'
        if heard == 'good' and seen and not wrong:
            group.add(_check_row(
                _('Video and sound are fine') if media.kind == VIDEO
                else _('Sound is fine'), upper_first(' · '.join(good)),
                fine=True))
        elif good and not wrong and heard != 'good':
            group.add(_check_row(_('Its pictures are fine'),
                                 ' · '.join(good), fine=True))
        elif heard == 'good':
            group.add(_check_row(_('Sound is fine'), upper_first(good[-1]),
                                 fine=True))
        if waits:
            group.add(Adw.ActionRow(title=_('Pictures not checked yet')))
        self._sound_box.append(group)
        self.tabs.set_dot('checks', wrong)

    def _check_video(self, item: MediaItem, group, good: list[str]
                     ) -> tuple[bool, bool]:
        """(still to be checked, something is wrong)."""
        page, uuid = self.page, item.media.uuid
        if item.media.kind != VIDEO:
            return False, False
        video = page.video_of(uuid)
        if video is None:
            return page.videos is not None and \
                uuid in page.videos.todo(page.project), False
        known = page.videos_found()
        rows = []
        if video.damaged:
            row = _check_row(
                video_problem(video),
                _('At %(stop)s of %(length)s') % {
                    'stop': duration_text(video.stops),
                    'length': duration_text(video.duration)}
                if video.state == CUT and video.stops
                else explain_video(video), 'camera-video-symbolic')
            if video.state == CUT and video.stops and item.available:
                watch = Gtk.Button(label=_('Watch the end'),
                                   valign=Gtk.Align.CENTER,
                                   css_classes=['flat', 'accent'])
                watch.connect('clicked', lambda _b: self._play(
                    video.stops - BEFORE_CUT))
                row.add_suffix(watch)
            rows.append(row)
        for kind in looks_wrong(video):
            rows.append(_check_row(look_name(kind), look_text(video, kind),
                                   'camera-video-symbolic'))
        edit = edit_rate(page.db)
        usual, odd = other_rates({uuid: video}, known, edit)
        if video.variable:
            rows.append(_check_row(
                _('Uneven frame rate'),
                _('About %s fps: the sound may drift in the edit')
                % rate_text(video.rate), 'camera-video-symbolic'))
        elif odd:
            rows.append(_check_row(
                _('%s fps') % rate_text(video.rate),
                (_('Your edits are in %s') if edit else
                 _('Most of your videos are in %s')) % rate_text(usual),
                'camera-video-symbolic'))
        size, odd = other_sizes({uuid: video}, known)
        if odd:
            rows.append(_check_row(
                f'{video.width} × {video.height}',
                _('Most of your videos are in %(width)d × %(height)d') % {
                    'width': size[0], 'height': size[1]},
                'camera-video-symbolic'))
        fine = bool(rows) and page.videos is not None and \
            uuid in page.videos.fine(page.project)
        if fine:
            row = Adw.ActionRow(title=_('You said it is fine'))
            undo = Gtk.Button(label=_('Undo'), valign=Gtk.Align.CENTER)
            undo.connect('clicked', lambda _b: page.videos.decide(
                page.project, uuid, False))
            row.add_suffix(undo)
            rows.append(row)
        elif rows:
            row = Adw.ActionRow(title=_('See it in Checks…'),
                                activatable=True)
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
            row.connect('activated', lambda _r: page.open_checks(uuid))
            rows.append(row)
        for row in rows:
            group.add(row)
        if not rows:
            good.append(_('Complete'))
            if video.rate:
                good.append(_('%s fps') % rate_text(video.rate))
        return False, bool(rows) and not fine

    def _check_sound(self, item: MediaItem, group, good: list[str]) -> str:
        """'good', 'wrong' or '' (nothing to say of it yet)."""
        media, service = item.media, self.page.sounds
        if service is None:
            return ''
        view = self.page.sound_view()
        sound = view.sound(media.uuid)
        if sound is None:
            if not service.ready() or not item.available:
                return ''
            waiting = media.uuid in service.todo(self.page.project)
            row = Adw.ActionRow(
                title=_('Listening to it…') if waiting
                else _('Sound cannot be read')
                if media.uuid in service.failed
                else _('Not checked yet') if media.kind == AUDIO
                else _('Sound not checked yet'))
            if not waiting:
                button = Gtk.Button(label=_('Check'),
                                    valign=Gtk.Align.CENTER)
                button.connect('clicked', lambda _b:
                               self.page.check_sounds([item]))
                row.add_suffix(button)
            group.add(row)
            return ''
        if not sound.tracks:
            group.add(Adw.ActionRow(title=_('This video has no sound')))
            return ''
        problems, state = view.problems(media.uuid), view.state(media.uuid)
        for problem in problems:
            row = _check_row(problem_name(problem.kind),
                             explain(problem, sound)[0],
                             SOUND_ICONS[problem.kind])
            row.set_activatable(True)
            row.add_suffix(Gtk.Label(label=_('Listen'),
                                     css_classes=['accent']))
            row.connect('activated', lambda _r:
                        self.page.open_checks(media.uuid))
            group.add(row)
        if sound.empty_tracks:
            group.add(_property_row(_('Track with nothing on it'), ', '.join(
                map(str, sound.empty_tracks))))
        self._add_sound_decision(group, media, problems, state)
        spoken = sound.spoken
        levels = []
        if spoken:
            levels.append(_('voice %s')
                          % level_text(max(t.voice for t in spoken)))
        if not sound.silent:
            levels.append(_('peak %s')
                          % level_text(max(t.peak for t in sound.tracks)))
        if problems:
            if levels:
                group.add(_property_row(_('Levels'),
                                        upper_first(' · '.join(levels))))
            return '' if state else 'wrong'
        good.append(' · '.join(levels) or _('nothing to report'))
        return 'good'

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
                                  lambda: self._show_preview(),
                                  compact=item.media.kind == VIDEO)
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
        self._missing = Gtk.Label(css_classes=['warning', 'caption'])
        self._header(ngettext('%d media selected', '%d media selected',
                              len(items)) % len(items), items, self._missing)
        media = [item.media for item in items]
        protected = [m for m in media if self.page.protected_names(m)]
        if protected:
            self.box.append(anonymity_banner(ngettext(
                '%d of them shows someone who asked for anonymity',
                '%d of them show someone who asked for anonymity',
                len(protected)) % len(protected)))
        self.sorting = SortingRow(self._sort_all)
        low, high = min(m.rating for m in media), max(m.rating
                                                      for m in media)
        labels = {m.label for m in media}
        self.sorting.show_sorting(
            high if low == high else 0,
            labels.pop() if len(labels) == 1 else '',
            '' if low == high else
            f"{'✕' if low == REJECTED else low}–{high}")
        self.box.append(self.sorting)
        ways = Adw.ToggleGroup(homogeneous=True)
        ways.add(Adw.Toggle(name='one', label=_('One by one')))
        ways.add(Adw.Toggle(name='all', label=_('One for all')))
        ways.set_active_name('one' if self._one_by_one else 'all')
        ways.connect('notify::active-name', self._on_way)
        self.box.append(ways)
        self._captions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=12)
        self.box.append(self._captions)
        if self._writing not in items:
            self._writing = None
        self._common = _common_text([m.caption for m in media])
        self._fill_captions()

        self.tabs = Tabs(self._on_tab)
        self.tabs.add('place', _('Place'), 'mark-location-symbolic',
                      self._places_tab(media))
        self.tabs.add('people', _('People'), 'system-users-symbolic',
                      self._counted_tab(
                          _('Add someone to all'), self._names(),
                          Counter(name for m in media for name in
                                  self._people_of(m)), self._person_to_all))
        self.tabs.add('tags', _('Tags'), 'carnet-tag-symbolic',
                      self._counted_tab(
                          _('Add tags to all'),
                          self.page.db.media_tag_names(self.page.project.id),
                          Counter(tag for m in media
                                  for tag in dict.fromkeys(m.tags)),
                          self._tag_to_all, self._categories_row(media)))
        self.box.append(self.tabs)
        self.tabs.select(self._tab)

    def _people_of(self, media: Media) -> list[str]:
        names = self.page.people_names()
        return [names[p] for p in dict.fromkeys(media.people) if p in names]

    def _on_way(self, ways: Adw.ToggleGroup, _spec) -> None:
        self.flush()
        self._one_by_one = ways.get_active_name() == 'one'
        self._fill_captions()
        self._fill_actions()

    def _without(self) -> list[MediaItem]:
        return [i for i in self._items if not i.media.caption.strip()]

    def _fill_captions(self) -> None:
        """The captions of several media: each, or one for all."""
        clear_box(self._captions)
        self._say_missing()
        if not self._one_by_one:
            self._fill_common()
            return
        items = self._items[:MOST_LISTED]
        if self._writing not in items:
            self._writing = next((i for i in items if not
                                  i.media.caption.strip()), items[0])
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                           css_classes=['boxed-list'])
        for item in items:
            rows.append(self._writing_row(item) if item is self._writing
                        else self._caption_row(item))
        self._captions.append(rows)
        if len(self._items) > len(items):
            self._captions.append(Gtk.Label(
                label=_('The first %d are listed') % len(items), xalign=0,
                css_classes=['dim-label', 'caption']))

    def _say_missing(self) -> None:
        left = len(self._without())
        self._missing.set_label(ngettext(
            '%d without caption', '%d without caption', left) % left
            if left else '')

    def _caption_row(self, item: MediaItem) -> Gtk.Widget:
        text = item.media.caption.strip()
        line = Gtk.Box(spacing=10, margin_top=8, margin_bottom=8,
                       margin_start=10, margin_end=10)
        line.append(small_picture(item, 64, 46))
        line.append(Gtk.Label(
            label=text or _('No caption yet'), xalign=0, wrap=True, lines=2,
            hexpand=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
            ellipsize=Pango.EllipsizeMode.END,
            css_classes=['caption'] if text else ['caption', 'warning']))
        row = Adw.PreferencesRow(child=line, activatable=True,
                                 title=Path(item.media.rel_path).name,
                                 tooltip_text=Path(item.media.rel_path).name)
        click = Gtk.GestureClick()
        click.connect('released', lambda *_a: self._write_one(item))
        row.add_controller(click)
        return row

    def _writing_row(self, item: MediaItem) -> Gtk.Widget:
        self.caption = editor = self._editor(item, small=True)
        editor.set_text(item.media.caption)
        editor.connect('changed', lambda _e: self._on_changed())
        items = self._items
        place = items.index(item)
        before = items[place - 1].media.caption.strip() if place else ''
        if before and before != item.media.caption.strip():
            editor.bar.append(Gtk.Box(hexpand=True))
            editor.add_action(_('As previous'), '',
                              lambda _b: editor.set_text(before))
        line = Gtk.Box(spacing=10, margin_top=10, margin_bottom=10,
                       margin_start=10, margin_end=10,
                       orientation=Gtk.Orientation.VERTICAL)
        if item.media.kind == AUDIO:
            line.append(small_picture(item, 236, 150))
        else:
            picture = Preview(content_fit=Gtk.ContentFit.CONTAIN)
            item.bind_property('texture', picture, 'paintable',
                               GObject.BindingFlags.SYNC_CREATE)
            veil(picture, item.media.veiled)
            line.append(Gtk.Overlay(child=picture,
                                    overflow=Gtk.Overflow.HIDDEN))
        line.append(editor)
        return Adw.PreferencesRow(child=line, activatable=False,
                                  title=Path(item.media.rel_path).name)

    def _write_one(self, item: MediaItem) -> None:
        """This caption now, the one being written saved."""
        self.flush()
        self._writing = item
        loading, self._loading = self._loading, True
        self._fill_captions()
        self._loading = loading
        self._fill_actions()
        GLib.idle_add(self.caption.write)

    def _fill_common(self) -> None:
        """One caption, for those without or for all."""
        page = self.page
        photos = all(i.media.kind == PHOTO for i in self._items)
        self.caption = editor = CaptionEditor(
            caption_codes(page.db), _('What is seen in all of them?')
            if photos else _('Caption'), plain=not photos)
        editor.set_text(self._common)
        around = {around_caption(page.db, i.media, page.people_names(),
                                 page.project.title)
                  for i in self._items[:MOST_LISTED]} \
            if photos and len(self._items) <= MOST_LISTED else set()
        if len(around) == 1:
            editor.show_around(*around.pop())
        self._captions.append(editor)
        left = len(self._without())
        self._only_missing = 0 < left < len(self._items)
        if self._only_missing:
            scope = Adw.ToggleGroup(homogeneous=True)
            scope.add(Adw.Toggle(name='missing', label=ngettext(
                'The %d without', 'The %d without', left) % left))
            scope.add(Adw.Toggle(name='all', label=_('All %d')
                                 % len(self._items)))
            scope.set_active_name('missing')

            def chosen(*_args) -> None:
                self._only_missing = scope.get_active_name() == 'missing'
                self._fill_actions()

            scope.connect('notify::active-name', chosen)
            self._captions.append(scope)

        def typed(_editor) -> None:
            self._common = editor.get_text()
            self._fill_actions()

        editor.connect('changed', typed)

    def _places_tab(self, media: list[Media]) -> Gtk.Widget:
        places = {m.place for m in media}
        group = Adw.PreferencesGroup()
        self.place = self._place_row(
            _('Place') if len(places) == 1 else _('Several places: one for '
                                                  'all'),
            show_apply_button=True)
        if len(places) == 1:
            self.place.set_text(places.pop())
        self.place.connect('apply', lambda _r: self._place_all())
        group.add(self.place)
        return self._page_box(group, *self._small_map(self._items))

    def _counted_tab(self, title: str, suggestions: list[str],
                     counts: Counter, changed: Callable[[str, bool], None],
                     *more: Gtk.Widget) -> Gtk.Widget:
        field = NamesField(title, suggestions, changed,
                           total=len(self._items))
        field.set_names([name for name, _n in counts.most_common(40)],
                        counts)
        return self._page_box(field, *more)

    def _categories_row(self, media: list[Media]) -> Gtk.Widget:
        current = {m.category for m in media}
        self.category = self._category_row(
            _('Several') if len(current) > 1 else '—')
        only = current.pop() if len(current) == 1 else ''
        if only in self._category_keys:
            self.category.set_selected(self._category_keys.index(only) + 1)
        mixed = len({m.category for m in media}) > 1

        def chosen(*_args) -> None:
            value = self._category()
            if value is None and mixed:
                return
            self._change_all(
                lambda m: setattr(m, 'category', value or ''),
                _('Category changed'))

        self.category.connect('notify::selected', chosen)
        group = Adw.PreferencesGroup()
        group.add(self.category)
        return group

    def _change_all(self, change: Callable[[Media], None], said: str,
                    items: list[MediaItem] | None = None,
                    write: bool = False) -> None:
        """Change all the media at once; a word says so, with « Undo »."""
        if self._loading:
            return
        self.flush()
        page = self.page
        items = [i for i in items or self._items
                 if page.db.media_by_uuid(i.media.uuid) is not None]
        page.renew(items)
        former = [replace(i.media) for i in items]
        for item in items:
            change(item.media)
        names = [one.name for one in dataclass_fields(Media)]
        undo = []           # (media, field, what it was, what it is now)
        for item, old in zip(items, former):
            undo += [(item, name, getattr(old, name),
                      getattr(item.media, name)) for name in names
                     if getattr(old, name) != getattr(item.media, name)]
        if not undo:
            return
        self._save_quietly(items, write)

        def back() -> None:
            changed = list({id(i): i for i, *_rest in undo}.values())
            changed = [i for i in changed if
                       page.db.media_by_uuid(i.media.uuid) is not None]
            page.renew(changed)
            for item, name, was, is_now in undo:
                # Not what was changed again since.
                if item in changed and getattr(item.media, name) == is_now:
                    setattr(item.media, name, was)
            self.flush()
            self._save_quietly(changed, write)

        count = len({id(i) for i, *_rest in undo})
        page.window.toast(
            ngettext('%(what)s: %(count)d media', '%(what)s: %(count)d media',
                     count) % {'what': said, 'count': count},
            _('Undo'), back)

    def _save_quietly(self, items: list[MediaItem], write: bool) -> None:
        """Save, then show the panel again once GTK is done with the
        widget that asked for it."""
        self._saving_here = True
        try:
            self.page.save(items, write=write)
        finally:
            self._saving_here = False
        GLib.idle_add(lambda: self.refresh() and False)

    def _sort_all(self, name: str, value) -> None:
        self._change_all(lambda m: setattr(m, name, value),
                         _('Rating changed') if name == 'rating'
                         else _('Colour label changed'), write=True)

    def _place_all(self) -> None:
        place = self._place_text()

        def change(media: Media) -> None:
            if media.place != place:
                media.place, media.place_auto = place, False

        self._change_all(change, _('Place changed'))

    def _tag_to_all(self, tag: str, added: bool) -> None:
        def change(media: Media) -> None:
            media.tags = unique_names([*media.tags, tag]) if added else [
                t for t in media.tags if fold(t) != fold(tag)]
        self._change_all(change, (_('“%s” added') if added
                                  else _('“%s” removed')) % tag)

    def _person_to_all(self, name: str, added: bool) -> None:
        if self._loading:
            return
        person = self.page.person_ids([name])[0]

        def change(media: Media) -> None:
            media.people = list(dict.fromkeys([*media.people, person])) \
                if added else [p for p in media.people if p != person]
        self._change_all(change, (_('%s added') if added
                                  else _('%s removed')) % name)

    def _write_common(self) -> None:
        text = self._common.strip()
        items = self._without() if self._only_missing else self._items
        self._change_all(lambda m: setattr(m, 'caption', text),
                         _('Caption written'), list(items))

    # -- from one to the next ---------------------------------------------

    def _fill_actions(self) -> None:
        """At the bottom: the previous one, and the next to write."""
        clear_box(self.actions)
        many = len(self._items) > 1
        if many and not self._one_by_one:
            count = len(self._without() if self._only_missing
                        else self._items)
            button = Gtk.Button(
                label=ngettext('Write it in %d media',
                               'Write it in %d media', count) % count,
                hexpand=True, css_classes=['suggested-action'],
                visible=bool(self._common.strip()))
            button.connect('clicked', lambda _b: self._write_common())
            self.actions.append(button)
            self.actions.set_visible(button.get_visible())
            return
        before = self._neighbour(-1)
        after, bare = self._following()
        if before is not None:
            back = Gtk.Button(icon_name='go-previous-symbolic',
                              tooltip_text=_('Previous'))
            back.connect('clicked', lambda _b: self._go(before))
            self.actions.append(back)
        if after is not None:
            line = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
            line.append(Gtk.Label(
                label=_('Next without caption') if bare else _('Next')))
            line.append(Gtk.Image(icon_name='go-next-symbolic'))
            button = Gtk.Button(
                child=line, hexpand=True,
                tooltip_text=_('Ctrl+Enter in the caption'),
                css_classes=['suggested-action'] if bare else [])
            button.connect('clicked', lambda _b: self._go_next())
            self.actions.append(button)
        self.actions.set_visible(before is not None or after is not None)

    def _around(self) -> tuple[list[MediaItem], int]:
        """The media one goes through, and where one is among them."""
        if len(self._items) > 1:
            items, now = self._items[:MOST_LISTED], self._writing
        else:
            items = self.page.shown_media() if self._items else []
            now = self._items[0] if self._items else None
        return items, items.index(now) if now in items else -1

    def _neighbour(self, step: int) -> MediaItem | None:
        items, at = self._around()
        return items[at + step] if at >= 0 and \
            0 <= at + step < len(items) else None

    def _following(self) -> tuple[MediaItem | None, bool]:
        """The next without a caption (from the start again after the
        last), else the next one."""
        items, at = self._around()
        if at < 0:
            return None, False
        for item in [*items[at + 1:], *items[:at]]:
            if not item.media.caption.strip():
                return item, True
        return self._neighbour(1), False

    def _go_next(self) -> None:
        self.flush()
        after, _bare = self._following()
        if after is not None:
            self._go(after)

    def _go(self, item: MediaItem) -> None:
        if len(self._items) > 1:
            self._write_one(item)
            return
        self.flush()
        self.page.select_item(item)
        if self.caption is not None:
            GLib.idle_add(self.caption.write)

    # -- faces ------------------------------------------------------------

    def _fill_faces(self, item: MediaItem) -> None:
        """Who is in the photo: each face, the one named, the one Carnet
        thinks of (to accept or not), or a choice among the people."""
        clear_box(self._faces_box)
        self._unnamed = False       # someone to be named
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
        self._unnamed = any(f.recognisable and not f.person for f in found)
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

    def _on_changed(self, *_args) -> None:
        if self._loading:
            return
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(SAVE_DELAY_MS, self._save)

    def _place_text(self) -> str:
        return self.place.get_text().strip().strip(',').strip()

    def _category(self) -> str | None:
        index = self.category.get_selected()
        return self._category_keys[index - 1] if index > 0 else None

    def _form_values(self) -> dict:
        """What the fields of one media say."""
        return {'caption': self.caption.get_text().strip(),
                'place': self._place_text(),
                'tags': list(self.tags.names),
                'people': [fold(n) for n in self.people.names],
                'category': self._category() or '',
                'rating': self.sorting.rating,
                'label': self.sorting.label}

    def _save(self) -> bool:
        self._save_source = 0
        if len(self._items) == 1:
            return self._save_single()
        if self._items and self._one_by_one:
            self._save_writing()
        return GLib.SOURCE_REMOVE

    def _save_writing(self) -> None:
        """The caption being written, among several media."""
        item, text = self._writing, self.caption.get_text().strip()
        if item is None or \
                self.page.db.media_by_uuid(item.media.uuid) is None:
            return
        self.page.renew([item])
        if item.media.caption == text:
            return
        item.media.caption = text
        self._saving_here = True
        try:
            self.page.save([item])
        finally:
            self._saving_here = False
        self._say_missing()
        self._fill_actions()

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
            clear_box(self.actions)
            self.caption = None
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
                wanted = self.page.person_ids(self.people.names)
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
            self._fill_warnings(item)
        self._show_delivered()
        self._fill_actions()
        self._mark_tabs()
        return GLib.SOURCE_REMOVE

    def flush(self, finished: bool = True) -> None:
        """Save now, the name being typed too (another media is shown,
        the window closes…) unless `finished` is false (the same media
        shown again: it is not a name yet)."""
        if finished and len(self._items) == 1 and self.caption is not None:
            self.tags.finish()
            self.people.finish()
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save()


class TagsDialog(Adw.Dialog):
    """Every EXIF field of a photo, to be searched and copied."""

    __gtype_name__ = 'CarnetTagsDialog'

    def __init__(self, title: str, found: list[tuple[str, str]]):
        super().__init__(title=title, content_width=520, content_height=640)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                           valign=Gtk.Align.START, margin_top=6,
                           margin_bottom=18, margin_start=12, margin_end=12,
                           css_classes=['boxed-list'])
        for name, value in found:
            rows.append(_property_row(name, value))
        search = Gtk.SearchEntry(placeholder_text=_('Search'),
                                 margin_start=12, margin_end=12,
                                 margin_bottom=6)
        rows.set_filter_func(lambda row: fold(search.get_text()) in fold(
            f'{row.get_title()} {row.get_subtitle()}'))
        search.connect('search-changed',
                       lambda _s: rows.invalidate_filter())
        header = Adw.HeaderBar()
        copy = Gtk.Button(icon_name='edit-copy-symbolic',
                          tooltip_text=_('Copy all'))
        copy.connect('clicked', lambda b: b.get_clipboard().set(
            '\n'.join(f'{name}: {value}' for name, value in found)))
        header.pack_start(copy)
        view = Adw.ToolbarView(content=Gtk.ScrolledWindow(
            child=rows, hscrollbar_policy=Gtk.PolicyType.NEVER))
        view.add_top_bar(header)
        view.add_top_bar(search)
        self.set_child(view)


def _check_row(title: str, said: str, icon: str = 'object-select-symbolic',
               fine: bool = False) -> Adw.ActionRow:
    row = Adw.ActionRow(title=title, subtitle=said, use_markup=False,
                        css_classes=['check-fine' if fine
                                     else 'check-problem'])
    row.add_prefix(Gtk.Image(icon_name=icon))
    return row


def _common_text(texts: list[str]) -> str:
    """The text of all of them, '' if they differ."""
    return texts[0] if len(set(texts)) == 1 else ''


def shutter_text(seconds: float) -> str:
    """'1/500', '1/3', '0.5 s', '2 s'."""
    if seconds < 0.4:
        return f'1/{round(1 / seconds)}'
    return _('%s s') % f'{seconds:.1f}'.removesuffix('.0')


def shooting(media: Media, facts: dict, video: Video | None,
             upright: bool = False) -> list[tuple[str, str, str]]:
    """How it was taken, as (value, its name, value in a line of text
    or '')."""
    found = []
    if media.kind == PHOTO:
        if 'shutter' in facts:
            text = shutter_text(facts['shutter'])
            found.append((text, _('Shutter'), text if text.endswith('s')
                          else _('%s s') % text))
        if 'aperture' in facts:
            text = 'f/' + f"{facts['aperture']:.1f}".removesuffix('.0')
            found.append((text, _('Aperture'), text))
        if 'iso' in facts:
            iso = f"{round(facts['iso'])}"
            found.append((iso, 'ISO', f'ISO {iso}'))
        if 'focal' in facts:
            text = _('%d mm') % round(facts['focal'])
            found.append((text, _('Focal'), text))
        return found
    if media.duration:
        found.append((duration_text(media.duration), _('Length'),
                      duration_text(media.duration)))
    if media.kind == VIDEO:
        width, height = media.width, media.height
        if upright:         # imported before Carnet knew it was turned
            width, height = sorted((width, height))
        if video is not None and video.rate:
            rate = rate_text(video.rate)
            found.append((rate, _('fps'), _('%s fps') % rate))
        if width and height:
            size = f'{width} × {height}'
            name = {3840: '4K', 1920: 'HD', 7680: '8K', 4096: '4K'}.get(
                max(width, height))
            found.append((name or f'{min(width, height)}p', _('Size'), size))
        if facts.get('codec'):
            found.append((facts['codec'], _('Codec'), ''))
        return found
    if facts.get('hertz'):
        text = f"{facts['hertz'] / 1000:.1f}".removesuffix('.0')
        found.append((_('%s kHz') % text, _('Rate'), ''))
    if facts.get('bits'):
        found.append((_('%d bit') % facts['bits'], _('Depth'), ''))
    if facts.get('channels'):
        found.append(({1: _('Mono'), 2: _('Stereo')}.get(
            facts['channels'], str(facts['channels'])), _('Tracks'), ''))
    return found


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
    camera = ' · '.join(gear_name(p) for p in (media.camera, media.lens) if p)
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
