# export_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Export and Actions, two cards of the dashboard.

Export is what leaves Carnet for others:

- The delivery of the chosen photos, as developed in a RAW editor (see
  `delivery`): which photos, where the editor exports them, which are
  developed and which are still to develop, then a folder with
  their captions written in and a CSV.
- A PDF to offer the reportage to an editor (see `pitch` and
  `pitch_dialog`).

Actions, above it, is the rest: the facts to check, the copies of the
media, the border mode.

The cards have one line per entry; the settings of the exports (which
photos, where the developed ones are, the PDF's summary and contact)
are in a dialog. The folder of developed photos is remembered per
project and computer. Long work runs in a thread and shows in the
activity button.
"""

from __future__ import annotations

import dataclasses
import json
import sys
import threading
from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from . import delivery, wall
from .agency import load_agencies
from .agency_send import SendDialog
from .dates import caption_date, format_month, upper_first
from .db import LABELS, PHOTO, Media
from .lighttable import label_name
from .media import author_name, developed_folder, is_raw, one_each, pairs
from .pitch import (FULL, PORTRAIT, UNDER, Photo, Pitch, Quote,
                    write_pitch)
from .pitch_dialog import PitchDialog
from .textutils import fold
from .xmp import fields_for, split_place, strip_sorting
from .widgets import anonymity_sign
from .xmp import write as write_xmp

JPEG = {'.jpg', '.jpeg'}


def _open(widget: Gtk.Widget, path: Path) -> None:
    Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(
        widget.get_root(), None, None)


@dataclasses.dataclass
class Said:
    """A quote of a wall."""

    piece: wall.Piece
    chapter: int
    rank: int                   # among all the pieces of the wall
    who: str
    secret: int = 0             # who, when they asked for anonymity
    named: bool = False         # it says the name of someone who did


class ExportCard(Gtk.Box):
    """The dashboard's card of exports, and its settings dialog.

    `actions` is the card of the other actions, for the dashboard to
    place: its rows are kept here with those of the exports.
    'retouched' is emitted when the developed photos are no longer the
    same (one more, or exported again): see `retouch`."""

    __gsignals__ = {
        'retouched': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'choice': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, window, **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         css_classes=['card'], overflow=Gtk.Overflow.HIDDEN,
                         **kwargs)
        self.window = window
        self._developed: dict[str, list[Path]] = {}
        # Media uuid → its last developed JPEG, and when it was written.
        self._retouched: dict[str, tuple[Path, int]] = {}
        self._finding = False
        # The settings, shown in a dialog (kept between openings).
        self.settings = Adw.PreferencesPage(title=_('Delivery'),
                                            icon_name='document-send-'
                                            'symbolic')
        self.settings.add(self._selection_group())
        self.settings.add(self._developed_group())
        self._build_card()
        self.connect('map', lambda _w: self.refresh())

    def _build_card(self) -> None:
        top = Gtk.Box(spacing=6, margin_start=14, margin_end=8,
                      margin_top=10, margin_bottom=4)
        top.append(Gtk.Label(label=_('Export'), xalign=0, hexpand=True,
                             css_classes=['heading']))
        tune = Gtk.Button(icon_name='emblem-system-symbolic',
                          tooltip_text=_('Delivery settings'),
                          css_classes=['flat'])
        tune.connect('clicked', lambda _b: self.open_settings())
        top.append(tune)
        self.append(top)
        self.card_rows = {}
        self.actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               css_classes=['card'],
                               overflow=Gtk.Overflow.HIDDEN)
        self.actions.append(Gtk.Label(label=_('Actions'), xalign=0,
                                      margin_start=14, margin_end=14,
                                      margin_top=14, margin_bottom=8,
                                      css_classes=['heading']))
        # What reaches the others (photos, a PDF), then the rest.
        for card, entries in (
                (self, (
                    ('deliver', 'document-send-symbolic',
                     _('Deliver the photos…'),
                     lambda: self.deliver()),
                    ('pitch', 'x-office-document-symbolic',
                     _('Offer to an editor…'),
                     lambda: self.offer()),
                    ('agency', 'network-transmit-symbolic',
                     _('Send to an agency…'),
                     lambda: self.warn_veiled(lambda: SendDialog(
                         self).present(self.window))))),
                (self.actions, (
                    ('facts', 'object-select-symbolic',
                     _('Facts to check…'), self._facts),
                    ('copies', 'drive-harddisk-symbolic',
                     _('Copies of the media…'),
                     lambda: self.window.dashboard._open_copies()),
                    ('border', 'channel-secure-symbolic', _('Border mode…'),
                     lambda: self.window.activate_action('win.border'))))):
            rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                               css_classes=['navigation-sidebar'],
                               margin_bottom=6)
            for key, icon, title, action in entries:
                row = Adw.ActionRow(title=title, activatable=True)
                row.add_prefix(Gtk.Image(icon_name=icon))
                row.connect('activated', lambda _r, a=action: a())
                rows.append(row)
                self.card_rows[key] = row
            card.append(rows)
        self.update_actions()
        self.card_rows['border'].set_subtitle(
            _('Encrypt and hide it before a checkpoint'))

    alone = 0               # media in one place only (dashboard)
    copying = ''            # a backup disk being filled (dashboard)

    def show_alone(self) -> None:
        if self.copying:
            self._row_note('copies', self.copying, False)
            return
        self._row_note('copies', ngettext(
            '%d media in one place only', '%d media in one place only',
            self.alone) % self.alone if self.alone else '', self.alone > 0)

    def update_actions(self) -> None:
        """Grey out what has nothing to work on yet: the copies without
        media, the facts without anything said or written to read; say
        how many facts are to check, how many media in one place only."""
        from . import facts
        db, project = self.db, self.project
        has_media = bool(db.media(project.id))
        claims = facts.gather(db, project)
        has_facts = bool(claims)
        done = {c.uuid for c in db.fact_checks(project.id) if c.state}
        todo = sum(1 for claim in claims if claim.key not in done)
        self._row_note('facts', ngettext('%d to check', '%d to check',
                                         todo) % todo if todo else '',
                       todo > 0)
        self.show_alone()
        for key, usable, why in (
                ('copies', has_media, _('No media in this project yet')),
                ('facts', has_facts, _('No figure, date or institution in '
                                       'the transcripts and notes'))):
            row = self.card_rows.get(key)
            if row is not None:
                row.set_sensitive(usable)
                row.set_tooltip_text(None if usable else why)

    def _row_note(self, key: str, text: str, warn: bool) -> None:
        """A row of Actions says what waits there (a count, in colour)."""
        row = self.card_rows.get(key)
        if row is None:
            return
        row.set_subtitle(GLib.markup_escape_text(text))
        if warn:
            row.add_css_class('action-waiting')
        else:
            row.remove_css_class('action-waiting')

    def open_settings(self, over: Adw.Window | None = None) -> None:
        self.refresh()          # the folder may have changed since
        dialog = Adw.PreferencesDialog(title=_('Delivery settings'),
                                       search_enabled=False)
        dialog.add(self.settings)
        # The page outlives the dialog: it is taken back when it closes.
        dialog.connect('closed', lambda d: (self.flush(),
                                            d.remove(self.settings)))
        dialog.present(over or self.window)

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    @property
    def app(self):
        return self.window.get_application()

    def _key(self, name: str) -> str:
        return f'{name}:{self.project.uuid}'

    # -- which photos -----------------------------------------------------

    def _selection_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(
            title=_('Chosen photos'),
            description=_('Rate the photos and give them colour labels on '
                          'the light table (Media › Light table); the '
                          'rejected ones are never delivered.'))
        self.stars_row = Adw.ComboRow(
            title=_('Rating'), model=Gtk.StringList.new(
                [_('Any')] + [_('%s or more') % ('★' * n)
                              for n in range(1, 6)]))
        self.label_row = Adw.ComboRow(
            title=_('And colour label'), model=Gtk.StringList.new(
                [_('None')] + [label_name(label) for label in LABELS]))
        self.chosen_row = Adw.ActionRow(title=_('Photos'),
                                        css_classes=['property'])
        table = Gtk.Button(label=_('Light table'), valign=Gtk.Align.CENTER)
        table.connect('clicked', lambda _b: self.window.media.
                      open_light_table())
        self.chosen_row.add_suffix(table)
        for row in (self.stars_row, self.label_row):
            row.connect('notify::selected', lambda *_a: self._on_choice())
            group.add(row)
        # People who asked for anonymity: their photos stay home unless
        # one decides otherwise (a blurred face, a consent given since).
        self.anonymous_row = Adw.SwitchRow(
            title=_('Leave out the people who asked for anonymity'),
            active=True)
        self.anonymous_row.add_prefix(anonymity_sign())
        self.anonymous_row.connect('notify::active',
                                   lambda *_a: self._on_choice())
        group.add(self.anonymous_row)
        group.add(self.chosen_row)
        return group

    def selection(self) -> delivery.Selection:
        """Which photos are chosen, here and at the foot of the wall."""
        return self._selection()

    def _selection(self) -> delivery.Selection:
        stars = self.stars_row.get_selected()
        label = self.label_row.get_selected()
        left_out = frozenset(self.db.anonymous_people()) \
            if self.anonymous_row.get_active() else frozenset()
        return delivery.Selection(
            stars, (LABELS[label - 1],) if label else (), left_out)

    def _on_choice(self) -> None:
        if getattr(self, '_loading', False):
            return
        self.db.set_setting(self._key('deliver_stars'),
                            str(self.stars_row.get_selected()))
        self.db.set_setting(self._key('deliver_label'),
                            str(self.label_row.get_selected()))
        self.db.set_setting(self._key('deliver_anonymous'),
                            '0' if self.anonymous_row.get_active() else '1')
        self.with_camera = self.camera_check.get_active()
        self.db.set_setting(self._key('deliver_camera'),
                            '1' if self.with_camera else '0')
        self._show()
        self.emit('choice')

    with_camera = True      # the JPEGs of the camera are exported too
    _camera_jpegs: dict[str, Path] = {}     # of the RAW+JPEG photos, by RAW

    def chosen(self, story: list[str] | None = None
               ) -> list[tuple[Media, Path | None]]:
        """The chosen photos and where their file is on this computer.
        A `story` (uuids, from a wall) is a choice of its own: neither
        stars nor colours count, only what must never leave."""
        media = self.db.media(self.project.id)
        root = self.db.kind_roots(self.project.uuid)
        paths = self.db.media_paths(media)
        selection = self._selection()
        if story is not None:
            selection = delivery.Selection(0, (), selection.left_out)
        # Taken in RAW+JPEG: one photo, the JPEG kept for its RAW.
        raw_of = pairs(media)
        self._camera_jpegs = {}
        for m in media:
            path = self.db.locate(m, root, paths) if m.uuid in raw_of \
                else None
            if path is not None and path.suffix.lower() in JPEG:
                self._camera_jpegs[raw_of[m.uuid]] = path
        return [(m, self.db.locate(m, root, paths)) for m in media
                if m.uuid not in raw_of and m.kind == PHOTO
                and (story is None or m.uuid in story)
                and selection.wants(m)]

    # -- developed photos ---------------------------------------------------

    def _developed_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(
            title=_('Developed photos'),
            description=_('The folder where darktable, Lightroom, '
                          'RapidRaw… export the JPEGs (by default the one '
                          'of Preferences › General). Carnet finds the '
                          'one of each chosen RAW by its name and the '
                          'time it was taken.'))
        self.folder_row = Adw.ActionRow(title=_('Export folder'),
                                        subtitle_selectable=True)
        self.folder_reset = Gtk.Button(
            icon_name='edit-undo-symbolic', valign=Gtk.Align.CENTER,
            css_classes=['flat'],
            tooltip_text=_('Use the folder of every project'))
        self.folder_reset.connect('clicked', lambda _b: self._reset_folder())
        self.folder_row.add_suffix(self.folder_reset)
        choose = Gtk.Button(icon_name='folder-open-symbolic',
                            tooltip_text=_('Choose the folder'),
                            valign=Gtk.Align.CENTER, css_classes=['flat'])
        choose.connect('clicked', lambda _b: self._choose_folder())
        self.folder_row.add_suffix(choose)
        group.add(self.folder_row)
        self.found_row = Adw.ExpanderRow(title=_('Developed'))
        group.add(self.found_row)
        # Delivered too, but nobody worked on them: said apart.
        self.camera_row = Adw.ExpanderRow(
            title=_('JPEGs of the camera, not retouched'))
        self.camera_check = Gtk.CheckButton(
            active=True, valign=Gtk.Align.CENTER,
            tooltip_text=_('Export them too'))
        self.camera_check.connect('toggled', lambda *_a: self._on_choice())
        self.camera_row.add_prefix(self.camera_check)
        group.add(self.camera_row)
        self.missing_row = Adw.ExpanderRow(title=_('Still to develop'))
        group.add(self.missing_row)
        self._expanded: list[tuple[Adw.ExpanderRow, Gtk.Widget]] = []
        return group

    def _folder(self) -> Path | None:
        text = developed_folder(self.db, self.project.uuid)
        return Path(text) if text and Path(text).is_dir() else None

    def _reset_folder(self) -> None:
        self.db.set_setting(self._key('developed_folder'), '')
        self.refresh()

    def _choose_folder(self) -> None:
        dialog = Gtk.FileDialog(title=_('Folder of developed photos'))
        folder = self._folder()
        if folder is not None:
            dialog.set_initial_folder(Gio.File.new_for_path(str(folder)))
        dialog.select_folder(self.window, None, self._on_folder)

    def _on_folder(self, dialog, result) -> None:
        try:
            chosen = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        self.db.set_setting(self._key('developed_folder'),
                            chosen.get_path())
        self.refresh()

    def refresh(self) -> None:
        """Read the settings again and look for developed photos."""
        self.load_choice()
        self._find()

    def load_choice(self) -> None:
        self._loading = True
        stars = self.db.get_setting(self._key('deliver_stars'), '3')
        label = self.db.get_setting(self._key('deliver_label'), '0')
        self.stars_row.set_selected(int(stars) if stars.isdigit() else 3)
        self.label_row.set_selected(int(label) if label.isdigit() else 0)
        self.anonymous_row.set_active(
            self.db.get_setting(self._key('deliver_anonymous'), '0') != '1')
        self.with_camera = self.db.get_setting(
            self._key('deliver_camera'), '1') != '0'
        self.camera_check.set_active(self.with_camera)
        self._loading = False
        self.emit('choice')

    def _find(self) -> None:
        folder = self._folder()
        own = bool(self.db.get_setting(self._key('developed_folder')))
        self.folder_reset.set_visible(own)
        text = str(folder) if folder else _('None chosen')
        if folder and not own:
            text = _('%s (every project)') % folder
        self.folder_row.set_subtitle(text)
        if folder is None or self._finding:
            self._developed = {}
            if folder is None:
                self._know_retouched({})
            self._show()
            return
        raws = [m for m in one_each(self.db.media(self.project.id))
                if m.kind == PHOTO]
        self._finding = True
        if not self._developed:     # what is developed is not known yet
            self.card_rows['agency'].set_sensitive(False)
        task = self.app.activity.add(_('Looking for developed photos'))

        def work() -> None:
            found, retouched = {}, {}
            try:
                found = delivery.find_developed(
                    raws, folder, lambda n: GLib.idle_add(
                        task.update, -1, ngettext('%d file read',
                                                  '%d files read', n) % n))
                retouched = {uuid: (paths[0], paths[0].stat().st_mtime_ns)
                             for uuid, paths in found.items()}
            except OSError as error:
                print(f'carnet: cannot read {folder}: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._found, found, retouched, task)

        threading.Thread(target=work, daemon=True).start()

    def _found(self, found: dict, retouched: dict, task) -> bool:
        task.finish()
        self._finding = False
        self._developed = found
        if self.window.get_application() is not None:   # still open
            self._show()
            self._know_retouched(retouched)
        return GLib.SOURCE_REMOVE

    def _know_retouched(self, retouched: dict) -> None:
        if retouched != self._retouched:
            self._retouched = retouched
            self.emit('retouched')

    def retouch(self, uuid: str) -> tuple[Path, int] | None:
        """The last developed JPEG of a photo and when it was written, for
        the wall to show; never the camera's own."""
        return self._retouched.get(uuid)

    def look_again(self) -> None:
        """Look for developed photos, unless this is being done."""
        if not self._finding:
            self._find()

    def _developed_jpegs(self, media: Media,
                         path: Path | None) -> list[Path]:
        """What is delivered for a photo: its developed JPEGs, or the
        photo itself when the camera made a JPEG (alone, or beside its
        RAW), unless these are not wanted."""
        developed = self._developed.get(media.uuid)
        if developed:
            return developed
        jpeg = _jpeg(self._camera_jpegs.get(media.uuid, path))
        return [jpeg] if jpeg is not None and self.with_camera else []

    def _show(self) -> None:
        chosen = self.chosen()
        text = ngettext('%d photo chosen', '%d photos chosen',
                        len(chosen)) % len(chosen)
        selection = self._selection()
        if selection.left_out:
            kept = dataclasses.replace(selection, left_out=frozenset())
            out = sum(1 for m in one_each(self.db.media(self.project.id))
                      if kept.wants(m) and not selection.wants(m))
            if out:
                text += ' · ' + ngettext(
                    '%d left out for anonymity',
                    '%d left out for anonymity', out) % out
        self.chosen_row.set_subtitle(text)
        for row, child in self._expanded:
            row.remove(child)
        self._expanded = []
        ready = [(m, p) for m, p in chosen if self._developed_jpegs(m, p)]
        developed = [(m, p) for m, p in ready if self._developed.get(m.uuid)]
        # Listed even when left out, to be taken back.
        camera = [(m, _jpeg(self._camera_jpegs.get(m.uuid, p)))
                  for m, p in chosen if not self._developed.get(m.uuid)]
        camera = [(m, p) for m, p in camera if p is not None]
        others = {m.uuid for m, _p in developed + camera}
        missing = [(m, p) for m, p in chosen if m.uuid not in others]
        self.camera_row.set_visible(bool(camera))
        for row, items in ((self.found_row, developed),
                           (self.camera_row, camera),
                           (self.missing_row, missing)):
            text = ngettext('%d photo', '%d photos', len(items)) % len(items)
            if row is self.camera_row and not self.with_camera:
                # Translators: such as "3 photos · not exported".
                text = _('%s · not exported') % text
            row.set_subtitle(text)
            row.set_enable_expansion(bool(items))
            for media, path in items[:200]:
                jpegs = [path] if row is self.camera_row \
                    else self._developed_jpegs(media, path)
                child = Adw.ActionRow(
                    title=Path(media.rel_path).name, use_markup=False,
                    subtitle=' · '.join(j.name for j in jpegs)
                    or media.caption)
                row.add_row(child)
                self._expanded.append((row, child))
        for key in ('deliver', 'pitch'):
            self.card_rows[key].set_sensitive(bool(ready))
        # An agency may get the RAW files, straight from the camera (not
        # while the developed photos are looked for: see SendDialog).
        agency = bool(ready) or (not self._finding
                                 and bool(load_agencies(self.db)))
        self.card_rows['agency'].set_sensitive(agency)
        # What each action makes; why it cannot, when it cannot.
        if ready:
            deliver = _('Developed photos, captioned, in a folder, '
                        'with a table of captions (CSV)')
            pitch = _('A PDF presenting the reportage, to offer it')
        elif not chosen:
            deliver = pitch = _('No photo rated enough yet (light table)')
        elif self._folder() is None:
            deliver = pitch = _('Choose the folder of developed photos '
                                '(settings)')
        elif camera:
            deliver = pitch = _('Only JPEGs of the camera, which are not '
                                'exported (settings)')
        else:
            deliver = pitch = _('None of the chosen photos is developed '
                                'yet')
        # No subtitle (the column is narrow): why it cannot, as a tip.
        for key, usable, why in (
                ('deliver', ready, deliver), ('pitch', ready, pitch),
                ('agency', agency, _('Add the FTP server of your agency in '
                                     'Preferences › Cloud › Agencies.'))):
            self.card_rows[key].set_tooltip_text(None if usable else why)

    def show_agencies(self) -> None:
        """An agency was added or removed in the preferences."""
        self._show()

    def deliverable(self, story: list[str] | None = None
                    ) -> list[tuple[Media, Path]]:
        return [(media, jpeg) for media, path in self.chosen(story)
                for jpeg in self._developed_jpegs(media, path)]

    @property
    def looking(self) -> bool:
        """Whether the developed photos are still looked for."""
        return self._finding

    def undeveloped_raws(self) -> list[tuple[Media, Path]]:
        """The RAW files of the chosen photos that have no JPEG to
        export, neither developed nor of the camera (when wanted): an
        agency can get them."""
        return [(media, path) for media, path in self.chosen()
                if path is not None and is_raw(path.name)
                and not self._developed_jpegs(media, path)
                and path.is_file()]

    # `over`: the window (a wall) the dialogs are shown on, when it is not
    # the project's: they would be hidden behind it.

    def deliver(self, story: list[str] | None = None,
                over: Adw.Window | None = None,
                goal: wall.Goal | None = None) -> None:
        """Deliver the chosen photos, or those of a `story`, in its
        order and within the limits of its `goal`."""
        self._warn_missing(lambda: self._deliver(story, over, goal), story,
                           over)

    def offer(self, story: list[str] | None = None,
              over: Adw.Window | None = None, chapters: list = (),
              keep: Callable[[list[str]], None] | None = None,
              whole: bool = True) -> None:
        """The PDF of the chosen photos, or of a `story`, whose `chapters`
        (of a wall, the `whole` of it or one) can have their texts, given
        to `keep` when written."""
        self._warn_missing(
            lambda: PitchDialog(self, story, chapters, keep, whole)
            .present(over or self.window), story, over)

    def _tell(self, toast: Adw.Toast, over: Adw.Window | None) -> None:
        """On the window where it was asked, if it is still there."""
        overlay = over.toasts if over is not None and over.get_visible() \
            else self.window.toast_overlay
        overlay.add_toast(toast)

    def warn_veiled(self, then: Callable[[], None],
                    story: list[str] | None = None,
                    over: Adw.Window | None = None) -> None:
        """A veil is only for the screen of Carnet: say that hard photos
        leave as they are."""
        count = sum(1 for media, _path in self.chosen(story)
                    if media.veiled)
        if not count:
            then()
            return
        dialog = Adw.AlertDialog(
            heading=ngettext('%d of the chosen photos is veiled',
                             '%d of the chosen photos are veiled',
                             count) % count,
            body=_('The veil is only on your screen: whoever receives '
                   'them sees them as they are. You may want to warn '
                   'them first.'))
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('go', _('Go on'))
        dialog.set_response_appearance('go',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response('cancel')
        dialog.connect('response', lambda _d, answer: then()
                       if answer == 'go' else None)
        dialog.present(over or self.window)

    def _warn_missing(self, then: Callable[[], None],
                      story: list[str] | None = None,
                      over: Adw.Window | None = None) -> None:
        """Say which chosen photos stay behind, not being developed, and
        go on with the others if the user agrees."""
        chosen = self.chosen(story)
        missing = [Path(m.rel_path).name for m, p in chosen
                   if not self._developed_jpegs(m, p)]
        if not missing:
            self.warn_veiled(then, story, over)
            return
        ready = len(chosen) - len(missing)
        names, more = ', '.join(missing[:4]), len(missing) - 4
        if more > 0:
            names = ngettext('%(names)s and %(count)d other',
                             '%(names)s and %(count)d others', more) \
                % {'names': names, 'count': more}
        dialog = Adw.AlertDialog(
            heading=ngettext('%d chosen photo is not developed',
                             '%d chosen photos are not developed',
                             len(missing)) % len(missing),
            body=ngettext('It will be left out: %s.',
                          'They will be left out: %s.',
                          len(missing)) % names)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('list', _('See the list'))
        dialog.add_response('go', ngettext(
            'Go on with %d photo', 'Go on with %d photos', ready) % ready)
        dialog.set_response_enabled('go', ready > 0)
        dialog.set_response_appearance('go',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('go')
        dialog.set_close_response('cancel')

        def answered(_dialog, response: str) -> None:
            if response == 'go':
                self.warn_veiled(then, story, over)
            elif response == 'list':
                self.missing_row.set_expanded(True)
                self.open_settings(over)
        dialog.connect('response', answered)
        dialog.present(over or self.window)

    # -- delivery ---------------------------------------------------------

    def _deliver(self, story: list[str] | None = None,
                 over: Adw.Window | None = None,
                 goal: wall.Goal | None = None) -> None:
        dialog = Gtk.FileDialog(title=_('Folder to deliver into'))
        dialog.select_folder(over or self.window, None, self._on_target,
                             story, over, goal)

    def _on_target(self, dialog, result, story: list[str] | None = None,
                   over: Adw.Window | None = None,
                   goal: wall.Goal | None = None) -> None:
        try:
            chosen = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        name = _('%s – photos') % self.project.title
        target = Path(chosen.get_path()) / name
        files = self.deliverable(story)
        goal = goal or wall.Goal()
        if goal:
            target = delivery.new_folder(target.parent, ' – '.join(
                part for part in (self.project.title, goal.name) if part))
            # A limit counts the photos: one version of each.
            files = list({media.uuid: (media, path) for media, path
                          in reversed(files)}.values())
        items, text, fields = self.prepare(
            delivery.delivery_names(files, story=story))
        title = self.project.title
        stop = threading.Event()
        task = self.app.activity.add(_('Delivering %s') % title, stop.set)

        def write(item, copy: Path) -> None:
            if stop.is_set():
                raise InterruptedError
            try:
                write_xmp(copy, fields[item.name])
                strip_sorting(copy)
            except (OSError, GLib.Error, ValueError) as error:
                print(f'carnet: cannot write into {copy}: {error}',
                      file=sys.stderr)

        def work() -> None:
            made, error = None, ''
            try:
                made = delivery.deliver(
                    items, target, text, write, False,
                    lambda n: GLib.idle_add(task.update,
                                            min(1.0, n / len(items))),
                    goal.longest, goal.megabytes * 1_000_000)
            except InterruptedError:
                error = _('Stopped')
            except delivery.TooLarge as failure:
                error = _('%(size)s at the smallest, more than the '
                          '%(most)d MB asked') % {
                    'size': GLib.format_size(failure.size),
                    'most': goal.megabytes}
            except (OSError, GLib.Error) as failure:
                error = str(failure)
            GLib.idle_add(self._delivered, task, made, len(items), error,
                          over)

        threading.Thread(target=work, daemon=True).start()

    def _captioned(self, items: list[delivery.Delivered]
                   ) -> list[delivery.Delivered]:
        """The photos with their caption as it leaves Carnet (Preferences ›
        Metadata › Captions): the same delivered, sent and in the PDF."""
        people = self.window.media.people_names()
        author = author_name(self.db)
        agency = self.db.get_setting('agency_name')
        credit = delivery.credit_line(author, agency,
                                      self.db.get_setting('copyright'))
        template = delivery.caption_template(self.db)
        language = delivery.caption_language(self.db)
        captioned = []
        for item in items:
            media = item.media
            city, country = split_place(media.place)
            day = media.captured_at[:10]
            values = {
                'caption': media.caption, 'place': media.place,
                'city': city, 'country': country,
                'date': caption_date(date.fromisoformat(day), language)
                if len(day) == 10 else '',
                'people': ', '.join(people[p] for p in media.people
                                    if p in people),
                'author': author, 'agency': agency, 'credit': credit,
                'title': self.project.title}
            media = dataclasses.replace(
                media, caption=delivery.caption_text(template, media,
                                                     values))
            captioned.append(dataclasses.replace(item, media=media))
        return captioned

    def prepare(self, items: list[delivery.Delivered]
                ) -> tuple[list[delivery.Delivered], str, dict]:
        """The photos with their caption as delivered, the CSV of the
        captions, and the fields written into each copy (by name)."""
        people = self.window.media.people_names()
        author = author_name(self.db)
        rights = self.db.get_setting('copyright')
        agency = self.db.get_setting('agency_name')
        credit = delivery.credit_line(author, agency, rights)
        title = self.project.title
        headlines = {
            item.name: item.media.caption.split('.')[0][:120]
            if item.media.caption else title for item in items}
        captioned = self._captioned(items)
        headers = {'file': _('File'), 'caption': _('Caption'),
                   'date': _('Date'), 'place': _('Place'),
                   'people': _('People'), 'credit': _('Credit'),
                   'latitude': _('Latitude'), 'longitude': _('Longitude'),
                   'original': _('Original file')}
        text = delivery.captions_csv(captioned, people, credit, headers)
        fields = {item.name: fields_for(item.media, title, people, author,
                                        rights) for item in captioned}
        for item in captioned:
            value = fields[item.name]
            value.rating, value.label = 0, ''   # the photographer's own
            value.headline = headlines[item.name]
            value.credit = credit
            value.source = agency or author
            value.city, value.country = split_place(item.media.place)
        return captioned, text, fields

    def _delivered(self, task, made: Path | None, count: int, error: str,
                   over: Adw.Window | None = None) -> bool:
        task.finish()
        if made is None:
            self._tell(Adw.Toast(title=GLib.markup_escape_text(
                _('The delivery failed: %s') % error)), over)
            return GLib.SOURCE_REMOVE
        toast = Adw.Toast(title=ngettext('%d photo delivered',
                                         '%d photos delivered', count)
                          % count, button_label=_('Show'))
        toast.connect('button-clicked', lambda _t: _open(
            self, made if made.is_dir() else made.parent))
        self._tell(toast, over)
        return GLib.SOURCE_REMOVE

    # -- pitch ------------------------------------------------------------

    def flush(self) -> None:
        """Nothing waits to be saved here any more (see PitchDialog)."""

    def pitch_layout(self) -> dict:
        """How the PDF is laid out (this computer's setting, by project).
        """
        layout = {'page': PORTRAIT, 'cover': FULL, 'captions': UNDER,
                  'sheet': False, 'month': True, 'cover_file': '',
                  'map': False, 'quotes': True}
        try:
            saved = json.loads(self.db.get_setting(
                f'pitch_layout:{self.project.uuid}') or '{}')
        except ValueError:
            saved = {}
        if isinstance(saved, dict):
            layout.update({k: v for k, v in saved.items() if k in layout})
        return layout

    def set_pitch_layout(self, layout: dict) -> None:
        self.db.set_setting(f'pitch_layout:{self.project.uuid}',
                            json.dumps(layout))

    def _subtitle(self, month: bool) -> str:
        """The months of the reportage, never its days nor its places:
        an editor need not know them."""
        project = self.project
        when = ''
        day = project.start_date or project.end_date
        if month and day:
            first = date.fromisoformat(day)
            when = format_month(first)
            end = project.end_date
            if end and end[:7] != day[:7]:
                last = date.fromisoformat(end)
                start = format_month(first) if first.year != last.year \
                    else upper_first(first.strftime('%B'))
                when = f'{start} – {format_month(last)}'
        return when

    def pitch_photos(self, story: list[str] | None = None,
                     places: dict[str, int] | None = None,
                     chapters: list[wall.Chapter] = ()) -> list[Photo]:
        """The photos of the PDF, with what is written about them; `places`
        says the chapter of each (its index), the `chapters` of a wall
        their place among the quotes, and the pairs."""
        photos, seen = [], set()
        ranks, pairs = wall.ranks(chapters), wall.pairs(chapters)
        for item in self._captioned(delivery.delivery_names(
                self.deliverable(story), story=story)):
            media = item.media
            if media.uuid in seen:
                continue            # one version of each photo
            seen.add(media.uuid)
            photo = Photo(item.source, media.caption,
                          chapter=(places or {}).get(media.uuid, 0),
                          rank=ranks.get(media.uuid, 0),
                          pair=pairs.get(media.uuid, ''))
            if media.latitude is not None and media.longitude is not None:
                photo.position = (media.longitude, media.latitude)
            photos.append(photo)
        return photos

    # -- the quotes of a wall ---------------------------------------------

    def wall_quotes(self, chapters: list[wall.Chapter]) -> list[Said]:
        """The sentences of a wall, and who says them."""
        found = []
        places = [i for i, c in enumerate(chapters) for _p in c.pieces]
        names: dict[int, str] = {}
        for rank, piece in enumerate(wall.story(chapters)):
            if piece.kind != wall.QUOTE:
                continue
            if not names:
                names = self.window.media.people_names()
                hidden = self.db.anonymous_people() & set(names)
            media = self.db.media_by_uuid(piece.media)
            shown = [p for p in (media.people if media else [])
                     if p in names]
            who = piece.who or ', '.join(names[p] for p in shown)
            # Whole names first, so that someone else with the same first
            # name keeps theirs; then "Alhassane" alone is found too.
            rest, known = fold(who), False
            for person in names:
                if person not in hidden and fold(names[person]) in rest:
                    rest, known = rest.replace(fold(names[person]), ' '), \
                        True
            secret = next((p for p in hidden
                           if fold(names[p]) in rest
                           or wall.names_someone(rest, [names[p]])), 0)
            if not secret and not known:
                # A voice without a known name: anyone of the recording.
                secret = next((p for p in shown if p in hidden), 0)
            found.append(Said(
                piece, places[rank], rank, who, secret,
                wall.names_someone(piece.text,
                                   [names[p] for p in hidden])))
        return found

    def _signs_key(self) -> str:
        return f'quote_signs:{self.project.uuid}'

    def signs(self) -> dict[str, str]:
        """How the people who asked for anonymity sign their quotes, by
        id (a setting of this computer, without their names)."""
        try:
            kept = json.loads(self.db.get_setting(self._signs_key())
                              or '{}')
        except ValueError:
            return {}
        return kept if isinstance(kept, dict) else {}

    def set_sign(self, person: int, sign: str) -> None:
        self.db.set_setting(self._signs_key(), json.dumps(
            {**self.signs(), str(person): sign}))

    def pitch_quotes(self, said: list[Said]) -> list[Quote]:
        """Those that can leave: never the name of someone who asked for
        anonymity, neither as a signature nor in the sentence."""
        signs = self.signs()
        return [Quote(one.piece.text,
                      signs[str(one.secret)] if one.secret else one.who,
                      one.chapter, one.rank) for one in said
                if not one.named and (not one.secret
                                      or signs.get(str(one.secret)))]

    def captions(self, uuids: list[str]) -> dict[str, str]:
        """The captions of photos as they leave Carnet."""
        wanted = set(uuids)
        return {item.media.uuid: item.media.caption
                for item in self._captioned(
                    [delivery.Delivered(m, Path(), '')
                     for m in self.db.media(self.project.id)
                     if m.uuid in wanted])}

    def make_pitch(self, photos: list[Photo], title: str, summary: str,
                   email: str, layout: dict,
                   chapters: list[tuple[str, str]] = (),
                   quotes: list[Quote] = ()) -> Pitch:
        """What goes into the PDF, for the file and for its preview."""
        # The cover photo chosen on the disk, not among the pages; else
        # the first photo of the selection.
        cover = Path(layout['cover_file']) if layout['cover_file'] \
            else None
        if cover is not None and cover.is_file():
            photos = [p for p in photos if not _same_file(p.path, cover)]
        else:
            cover = None
        return Pitch(
            title.strip() or self.project.title,
            self._subtitle(layout['month']), summary, cover, photos,
            author_name(self.db), email.strip(),
            {'Captions': _('Captions'), 'Contact Sheet': _('Contact sheet'),
             'Map': _('Map'),
             # Translators: under the map of the PDF.
             'located': _('%d of the %d photos are located on the map.'),
             # Translators: under the title of the PDF; %s is the author.
             'byline': _('Photographs and text by %s')},
            page=layout['page'], cover_style=layout['cover'],
            captions=layout['captions'], contact_sheet=layout['sheet'],
            chapters=list(chapters), quotes=list(quotes),
            map_folder=self.app.transcriber.models_folder
            if layout['map'] else None)

    def pitch(self, title: str, follower) -> None:
        """Ask where, then make the PDF (title and text: PitchDialog).

        `follower`, the dialog, gives the `content()` of the PDF and is
        told how it goes: `making()`, `progress(f)`, then
        `made(target, pages, error)`, which says whether it was still
        there to show it; if not, a toast does."""
        dialog = Gtk.FileDialog(title=_('Save the PDF'),
                                accept_label=_('Create the PDF'),
                                initial_name=f'{title or self.project.title}'
                                '.pdf'.replace('/', '-'))
        over = follower.get_root()
        dialog.save(over, None, self._on_pitch_target, follower,
                    over if over is not self.window else None)

    def _on_pitch_target(self, dialog, result, follower,
                         over: Adw.Window | None = None) -> None:
        try:
            target = Path(dialog.save_finish(result).get_path())
        except GLib.Error:
            return
        follower.making()
        pitch = follower.content()
        task = self.app.activity.add(_('Making the PDF of %s')
                                     % self.project.title)

        def advance(fraction: float) -> bool:
            task.update(fraction)
            follower.progress(fraction)
            return GLib.SOURCE_REMOVE

        def work() -> None:
            pages, error = 0, ''
            try:
                pages = write_pitch(target, pitch, lambda f: GLib.idle_add(
                    advance, f))
            except Exception as failure:  # noqa: BLE001 - cairo errors too
                error = str(failure)
            GLib.idle_add(self._pitched, task, target, pages, error,
                          follower, over)

        threading.Thread(target=work, daemon=True).start()

    def _pitched(self, task, target: Path, pages: int, error: str,
                 follower, over: Adw.Window | None = None) -> bool:
        task.finish()
        if follower.made(target, pages, error):
            return GLib.SOURCE_REMOVE
        if error:
            self._tell(Adw.Toast(title=GLib.markup_escape_text(
                _('The PDF could not be made: %s') % error)), over)
            return GLib.SOURCE_REMOVE
        toast = Adw.Toast(title=ngettext('PDF of %d page made',
                                         'PDF of %d pages made', pages)
                          % pages, button_label=_('Open'))
        toast.connect('button-clicked', lambda _t: _open(self, target))
        self._tell(toast, over)
        return GLib.SOURCE_REMOVE

    # -- other exports ----------------------------------------------------

    def _facts(self) -> None:
        from .facts_window import FactsWindow
        FactsWindow(self.window).present()


def _jpeg(path: Path | None) -> Path | None:
    """The path of a JPEG that is there."""
    if path is not None and path.suffix.lower() in JPEG and path.is_file():
        return path
    return None


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False
