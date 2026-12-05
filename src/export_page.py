# export_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Exports, a card of the dashboard: what leaves Carnet for others.

- The delivery of the chosen photos, as developed in a RAW editor (see
  `delivery`): which photos, where the editor exports them, which are
  developed and which are still to develop, then a folder with
  their captions written in and a CSV.
- A PDF to offer the reportage to an editor (see `pitch`).
- The exports found elsewhere: expense report, backup, border mode.

The card has one line per export; their settings (which photos, where
the developed ones are, the PDF's summary and contact)
are in a dialog. The folder of developed photos is remembered per
project and computer. Long work runs in a thread and shows in the
activity button.
"""

from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import threading
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from . import credentials, delivery, faces, locator_map, provenance
from .agency_send import SendDialog
from .backup import export_backup
from .dates import format_date, format_month, upper_first
from .db import LABELS, PHOTO, Media
from .lighttable import label_name
from .media import author_name, developed_folder
from .pitch import (FULL, HALF, LANDSCAPE, PAGE, PORTRAIT, UNDER, Photo,
                    Pitch, write_pitch)
from .richeditor import FormatBar, RichTextView
from .richtext import MARKDOWN, to_markdown
from .richtext import load as load_blocks
from .xmp import fields_for, split_place, strip_sorting
from .widgets import anonymity_sign
from .xmp import write as write_xmp

JPEG = {'.jpg', '.jpeg'}


def _open(widget: Gtk.Widget, path: Path) -> None:
    Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(
        widget.get_root(), None, None)


class ExportCard(Gtk.Box):
    """The dashboard's card of exports, and its settings dialog."""

    def __init__(self, window, **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         css_classes=['card'], overflow=Gtk.Overflow.HIDDEN,
                         **kwargs)
        self.window = window
        self._developed: dict[str, list[Path]] = {}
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
        top.append(Gtk.Label(label=_('Actions'), xalign=0, hexpand=True,
                             css_classes=['heading']))
        tune = Gtk.Button(icon_name='emblem-system-symbolic',
                          tooltip_text=_('Delivery settings'),
                          css_classes=['flat'])
        tune.connect('clicked', lambda _b: self.open_settings())
        top.append(tune)
        self.append(top)
        self.card_rows = {}
        # What reaches the others (photos, a PDF), then the rest.
        for heading_text, entries in (
                (None, (
                    ('deliver', 'document-send-symbolic',
                     _('Deliver the photos…'),
                     lambda: self.with_blurred(self._deliver)),
                    ('agency', 'network-transmit-symbolic',
                     _('Send to an agency…'),
                     lambda: self.with_blurred(
                         lambda: SendDialog(self).present(self.window))),
                    ('pitch', 'x-office-document-symbolic',
                     _('Offer to an editor…'),
                     lambda: self.with_blurred(
                         lambda: PitchDialog(self).present(self.window))))),
                (_('More'), (
                    ('meaning', 'system-search-symbolic',
                     _('What was said…'), self._meaning),
                    ('facts', 'object-select-symbolic',
                     _('Facts to check…'), self._facts),
                    ('copies', 'drive-harddisk-symbolic',
                     _('Copies of the media…'),
                     lambda: self.window.dashboard._open_copies()),
                    ('backup', 'document-save-symbolic',
                     _('Backup of this project…'), self._backup),
                    ('border', 'channel-secure-symbolic', _('Border mode…'),
                     lambda: self.window.activate_action('win.border'))))):
            if heading_text:
                self.append(Gtk.Label(label=heading_text, xalign=0,
                                      margin_start=14, margin_top=4,
                                      css_classes=['heading']))
            actions = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                  css_classes=['navigation-sidebar'],
                                  margin_bottom=6)
            for key, icon, title, action in entries:
                row = Adw.ActionRow(title=title, activatable=True)
                row.add_prefix(Gtk.Image(icon_name=icon))
                row.connect('activated', lambda _r, a=action: a())
                actions.append(row)
                self.card_rows[key] = row
            self.append(actions)
        self.update_actions()
        self.card_rows['border'].set_subtitle(
            _('Encrypt and hide it before a checkpoint'))

    def update_actions(self) -> None:
        """Grey out what has nothing to work on yet: the copies without
        media, what was said and the facts without anything said or
        written to read."""
        from . import facts, meaning
        db, project = self.db, self.project
        has_media = bool(db.media(project.id))
        has_text = bool(meaning.passages(db, project))
        has_facts = has_text and bool(facts.gather(db, project))
        for key, usable, why in (
                ('copies', has_media, _('No media in this project yet')),
                ('meaning', has_text, _('No transcript nor note yet')),
                ('facts', has_facts, _('No figure, date or institution in '
                                       'the transcripts and notes'))):
            row = self.card_rows.get(key)
            if row is not None:
                row.set_sensitive(usable)
                row.set_tooltip_text(None if usable else why)

    def open_settings(self) -> None:
        dialog = Adw.PreferencesDialog(title=_('Delivery settings'),
                                       search_enabled=False)
        dialog.add(self.settings)
        # The page outlives the dialog: it is taken back when it closes.
        dialog.connect('closed', lambda d: (self.flush(),
                                            d.remove(self.settings)))
        dialog.present(self.window)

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
        # Or their face blurred in the copy, when Carnet knows which it
        # is (Media › Faces); in doubt the photo stays out.
        self.blur_row = Adw.SwitchRow(
            title=_('Blur their face instead'),
            subtitle=_('Only when Carnet is sure which face is theirs; '
                       'otherwise the photo stays out. Shown before '
                       'anything is sent'))
        self.blur_row.connect('notify::active',
                              lambda *_a: self._on_choice())
        self.anonymous_row.bind_property(
            'active', self.blur_row, 'sensitive',
            GObject.BindingFlags.SYNC_CREATE)
        group.add(self.blur_row)
        # Writing a caption into a signed photo (C2PA) breaks its
        # signature: those are delivered as they are, captions in the CSV.
        self.c2pa_row = Adw.SwitchRow(
            title=_('Keep content credentials'),
            subtitle=_('Photos signed by the camera or the editing program '
                       'are delivered untouched; their caption is in the '
                       'table only'), active=True)
        self.c2pa_row.connect('notify::active',
                              lambda r, _p: self.db.set_setting(
                                  self._key('deliver_keep_c2pa'),
                                  '1' if r.get_active() else '0'))
        group.add(self.c2pa_row)
        # Unretouched: the camera's own files, whose signature (C2PA)
        # stays valid; nothing written, resized nor signed again.
        self.originals_row = Adw.SwitchRow(
            title=_('Unretouched'),
            subtitle=_('The JPEG the camera made beside each RAW (else '
                       'the RAW), untouched: the camera\'s content '
                       'credentials stay valid; captions in the table '
                       'only'))
        self.originals_row.connect('notify::active',
                                   lambda *_a: self._on_choice())
        group.add(self.originals_row)
        group.add(self.chosen_row)
        return group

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
        self.db.set_setting(self._key('deliver_blur'),
                            '1' if self.blur_row.get_active() else '0')
        self.db.set_setting(self._key('deliver_originals'),
                            '1' if self.originals_row.get_active() else '0')
        self._camera = None
        self._show()

    def signer(self, resized: bool = False):
        # (None too when the camera's own files go, untouched.)
        """A function signing a delivered copy (C2PA, the RAW as its
        origin), or None when signing is off or impossible. Made in the
        main thread: the work thread never reads the database."""
        if self.db.get_setting('c2pa_sign') != '1' or self.originals():
            return None
        service = self.app.transcriber
        found = provenance.identity(service.data_dir)
        if found is None:
            return None
        folder, author = service.models_folder, author_name(self.db)
        raws = {media.uuid: path for media, path in self.chosen()}
        window = self.window
        told = []

        def sign(item, copy: Path) -> None:
            try:
                provenance.sign(copy, folder, found, author,
                                raws.get(item.media.uuid), resized)
            except provenance.SigningError as error:
                print(f'carnet: {copy.name} not signed: {error}',
                      file=sys.stderr)
                if not told:
                    told.append(error)
                    GLib.idle_add(window.toast, _(
                        'Photos delivered without signature: %s') % error)
        return sign

    def originals(self) -> bool:
        """The camera's own files are delivered, untouched."""
        return self.db.get_setting(self._key('deliver_originals')) == '1'

    def _camera_jpegs(self) -> dict[tuple[str, str], Path]:
        """The JPEGs the camera made, by name and time taken."""
        if getattr(self, '_camera', None) is None:
            media = self.db.media(self.project.id)
            roots = self.db.kind_roots(self.project.uuid)
            paths = self.db.media_paths(media)
            found = {}
            for item in media:
                if item.kind != PHOTO or \
                        Path(item.rel_path).suffix.lower() not in JPEG:
                    continue
                path = self.db.locate(item, roots, paths)
                if path is not None and path.is_file():
                    found[(Path(item.rel_path).stem.casefold(),
                           item.captured_at[:19])] = path
            self._camera = found
        return self._camera

    def keeps_credentials(self) -> bool:
        return self.db.get_setting(self._key('deliver_keep_c2pa'),
                                   '1') == '1'

    def chosen(self) -> list[tuple[Media, Path | None]]:
        """The chosen photos and where their file is on this computer."""
        media = self.db.media(self.project.id)
        root = self.db.kind_roots(self.project.uuid)
        paths = self.db.media_paths(media)
        selection = self._selection()
        return [(m, self.db.locate(m, root, paths)) for m in media
                if m.kind == PHOTO and selection.wants(m)]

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
        self._loading = True
        stars = self.db.get_setting(self._key('deliver_stars'), '3')
        label = self.db.get_setting(self._key('deliver_label'), '0')
        self.stars_row.set_selected(int(stars) if stars.isdigit() else 3)
        self.label_row.set_selected(int(label) if label.isdigit() else 0)
        self.anonymous_row.set_active(
            self.db.get_setting(self._key('deliver_anonymous'), '0') != '1')
        self.blur_row.set_active(
            self.db.get_setting(self._key('deliver_blur'), '1') == '1')
        self.c2pa_row.set_active(self.keeps_credentials())
        self.originals_row.set_active(self.originals())
        self._camera = None
        self._loading = False
        self._find()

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
            self._show()
            return
        raws = [m for m in self.db.media(self.project.id)
                if m.kind == PHOTO]
        self._finding = True
        task = self.app.activity.add(_('Looking for developed photos'))

        def work() -> None:
            found = {}
            try:
                found = delivery.find_developed(
                    raws, folder, lambda n: GLib.idle_add(
                        task.update, -1, ngettext('%d file read',
                                                  '%d files read', n) % n))
            except OSError as error:
                print(f'carnet: cannot read {folder}: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._found, found, task)

        threading.Thread(target=work, daemon=True).start()

    def _found(self, found: dict, task) -> bool:
        task.finish()
        self._finding = False
        self._developed = found
        self._show()
        return GLib.SOURCE_REMOVE

    def _developed_jpegs(self, media: Media,
                         path: Path | None) -> list[Path]:
        """What is delivered for a photo: its developed JPEGs, or the
        photo itself when the camera made a JPEG; unretouched, the
        camera's JPEG beside the RAW, else the RAW."""
        if self.originals():
            twin = self._camera_jpegs().get(
                (Path(media.rel_path).stem.casefold(),
                 media.captured_at[:19]))
            original = twin or path
            return [original] if original is not None and \
                original.is_file() else []
        developed = self._developed.get(media.uuid)
        if developed:
            return developed
        if path is not None and path.suffix.lower() in JPEG and \
                path.is_file():
            return [path]
        return []

    def _show(self) -> None:
        chosen = self.chosen()
        text = ngettext('%d photo chosen', '%d photos chosen',
                        len(chosen)) % len(chosen)
        selection = self._selection()
        if selection.left_out:
            kept = dataclasses.replace(selection, left_out=frozenset())
            out = sum(1 for m in self.db.media(self.project.id)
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
        missing = [(m, p) for m, p in chosen
                   if not self._developed_jpegs(m, p)]
        self.found_row.set_subtitle(ngettext(
            '%d photo', '%d photos', len(ready)) % len(ready))
        self.missing_row.set_subtitle(ngettext(
            '%d photo', '%d photos', len(missing)) % len(missing))
        for row, items in ((self.found_row, ready),
                           (self.missing_row, missing)):
            row.set_enable_expansion(bool(items))
            for media, path in items[:200]:
                jpegs = self._developed_jpegs(media, path)
                child = Adw.ActionRow(
                    title=Path(media.rel_path).name, use_markup=False,
                    subtitle=' · '.join(j.name for j in jpegs)
                    or media.caption)
                row.add_row(child)
                self._expanded.append((row, child))
        for key in ('deliver', 'agency', 'pitch'):
            self.card_rows[key].set_sensitive(bool(ready))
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
        else:
            deliver = pitch = _('None of the chosen photos is developed '
                                'yet')
        # No subtitle (the column is narrow): why it cannot, as a tip.
        for key, why in (('deliver', deliver), ('agency', deliver),
                         ('pitch', pitch)):
            self.card_rows[key].set_tooltip_text(None if ready else why)

    def deliverable(self) -> list[tuple[Media, Path]]:
        """The photos to send and their JPEG, with the copies whose
        protected faces are blurred (see `with_blurred`)."""
        found = [(media, jpeg) for media, path in self.chosen()
                 for jpeg in self._developed_jpegs(media, path)]
        blurred = getattr(self, '_blurred', {})
        if blurred:
            media = {m.uuid: m for m in self.db.media(self.project.id)}
            found += [(self.unnamed(media[uuid]), jpeg)
                      for uuid, jpegs in blurred.items() if uuid in media
                      for jpeg in jpegs]
            found.sort(key=lambda pair: (pair[0].captured_at,
                                         pair[0].rel_path))
        return found

    def unnamed(self, media: Media) -> Media:
        """A photo whose protected faces are blurred: their names are
        not written anywhere either (caption fields, table, PDF)."""
        hidden = self.db.anonymous_people()
        return dataclasses.replace(media, people=[
            p for p in media.people if p not in hidden])

    # -- blurring the protected faces ---------------------------------------

    def with_blurred(self, then) -> None:
        """Before an action: the photos left out for anonymity whose
        protected faces Carnet surely knows are blurred in copies, shown,
        and sent if one agrees. In doubt a photo stays out."""
        self._blurred = {}
        service = getattr(self.app, 'faces', None)
        selection = self._selection()
        if not selection.left_out or not self.blur_row.get_active() or \
                self.originals() or service is None or \
                not service.ready():
            then()
            return
        kept = dataclasses.replace(selection, left_out=frozenset())
        media = self.db.media(self.project.id)
        root = self.db.kind_roots(self.project.uuid)
        paths = self.db.media_paths(media)
        everyone = self.db.list_people()
        people = {row['id']: row['uuid'] for row in everyone}
        names = tuple(row['name'] for row in everyone
                      if row['id'] in selection.left_out)
        known = service.known()
        todo, unsure = [], 0
        for item in media:
            if not kept.wants(item) or selection.wants(item):
                continue
            protected = {people[p]: known.get(people[p], [])
                         for p in item.people if p in selection.left_out
                         and p in people}
            jpegs = self._developed_jpegs(
                item, self.db.locate(item, root, paths))
            if not jpegs or not all(protected.values()):
                unsure += 1         # nobody knows their face yet
                continue
            todo.append((item.uuid, jpegs, protected))
        if not todo:
            then()
            return
        folder = Path(tempfile.mkdtemp(prefix='carnet-blurred-',
                                       dir=GLib.get_user_cache_dir()))
        models = service.folder
        stop = threading.Event()
        task = self.app.activity.add(_('Blurring the protected faces'),
                                     stop.set)

        def work() -> None:
            done: dict[str, list[Path]] = {}
            doubts = 0
            try:
                finder = faces.Finder(models)
            except Exception as error:  # noqa: BLE001 cv2.error, OSError
                print(f'carnet: cannot blur: {error}', file=sys.stderr)
                finder = None
            for index, (uuid, jpegs, protected) in enumerate(todo):
                if finder is None or stop.is_set():
                    break
                made = []
                for jpeg in jpegs:
                    target = folder / uuid / jpeg.name
                    try:
                        if faces.blurred_copy(finder, jpeg, target,
                                              protected, names):
                            made.append(target)
                    except Exception as error:  # noqa: BLE001 a bad file
                        print(f'carnet: cannot blur {jpeg}: {error}',
                              file=sys.stderr)
                if made and len(made) == len(jpegs):
                    done[uuid] = made
                else:
                    doubts += 1
                GLib.idle_add(task.update, (index + 1) / len(todo), '')
            GLib.idle_add(finished, done, doubts, stop.is_set())

        def finished(done: dict, doubts: int, stopped: bool) -> bool:
            task.finish()
            if stopped:
                return GLib.SOURCE_REMOVE
            if not done:
                then()
                return GLib.SOURCE_REMOVE
            BlurredDialog(self, done, doubts + unsure, then).present(
                self.window)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    # -- delivery ---------------------------------------------------------

    def _deliver(self) -> None:
        dialog = Gtk.FileDialog(title=_('Folder to deliver into'))
        dialog.select_folder(self.window, None, self._on_target)

    def _on_target(self, dialog, result) -> None:
        try:
            chosen = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        name = _('%s – photos') % self.project.title
        target = Path(chosen.get_path()) / name
        items, text, fields = self.prepare(
            delivery.delivery_names(self.deliverable()))
        title = self.project.title
        untouched = self.originals()
        sign = None if untouched else self.signer()
        keep = self.keeps_credentials() and sign is None
        stop = threading.Event()
        task = self.app.activity.add(_('Delivering %s') % title, stop.set)

        def write(item, copy: Path) -> None:
            if stop.is_set():
                raise InterruptedError
            if untouched or keep and credentials.has_manifest(copy):
                return              # as the camera made it, or signed
            try:
                write_xmp(copy, fields[item.name])
                strip_sorting(copy)
            except (OSError, GLib.Error, ValueError) as error:
                print(f'carnet: cannot write into {copy}: {error}',
                      file=sys.stderr)
            if sign is not None:    # captioned, then signed by you
                sign(item, copy)

        def work() -> None:
            made, error = None, ''
            try:
                made = delivery.deliver(
                    items, target, text, write, False,
                    lambda n: GLib.idle_add(task.update, n / len(items)))
            except InterruptedError:
                error = _('Stopped')
            except OSError as failure:
                error = str(failure)
            GLib.idle_add(self._delivered, task, made, len(items), error)

        threading.Thread(target=work, daemon=True).start()

    def prepare(self, items: list[delivery.Delivered]
                ) -> tuple[list[delivery.Delivered], str, dict]:
        """The photos with their caption as delivered (Preferences ›
        Metadata › Captions), the CSV of the captions, and the fields
        written into each copy (by name)."""
        people = self.window.media.people_names()
        author = author_name(self.db)
        rights = self.db.get_setting('copyright')
        agency = self.db.get_setting('agency_name')
        credit = f'{author} / {agency}' if author and agency \
            else (author or agency or rights)
        title = self.project.title
        template = self.db.get_setting('caption_template')
        headlines = {}
        captioned = []
        for item in items:
            media = item.media
            headlines[item.name] = media.caption.split('.')[0][:120] \
                if media.caption else title
            city, country = split_place(media.place)
            day = media.captured_at[:10]
            values = {
                'caption': media.caption, 'place': media.place,
                'city': city, 'country': country,
                'date': format_date(date.fromisoformat(day))
                if len(day) == 10 else '',
                'people': ', '.join(people[p] for p in media.people
                                    if p in people),
                'author': author, 'agency': agency, 'credit': credit,
                'title': title}
            media = dataclasses.replace(
                media, caption=delivery.caption_text(template, media,
                                                     values))
            captioned.append(dataclasses.replace(item, media=media))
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

    def _delivered(self, task, made: Path | None, count: int,
                   error: str) -> bool:
        task.finish()
        if made is None:
            self.window.toast(_('The delivery failed: %s') % error)
            return GLib.SOURCE_REMOVE
        toast = Adw.Toast(title=ngettext('%d photo delivered',
                                         '%d photos delivered', count)
                          % count, button_label=_('Show'))
        toast.connect('button-clicked', lambda _t: _open(
            self, made if made.is_dir() else made.parent))
        self.window.toast_overlay.add_toast(toast)
        return GLib.SOURCE_REMOVE

    # -- pitch ------------------------------------------------------------

    def flush(self) -> None:
        """Nothing waits to be saved here any more (see PitchDialog)."""

    def pitch_layout(self) -> dict:
        """How the PDF is laid out (this computer's setting, by project).
        """
        layout = {'page': PORTRAIT, 'cover': FULL, 'captions': UNDER,
                  'sheet': False, 'month': True, 'cover_file': '',
                  'map': False}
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

    def pitch(self, title: str) -> None:
        """Ask where, then make the PDF (title and text: PitchDialog)."""
        self._pitch_title = title.strip() or self.project.title
        dialog = Gtk.FileDialog(title=_('Offer to an editor'),
                                initial_name=f'{title or self.project.title}'
                                '.pdf'.replace('/', '-'))
        dialog.save(self.window, None, self._on_pitch_target)

    def _on_pitch_target(self, dialog, result) -> None:
        try:
            target = Path(dialog.save_finish(result).get_path())
        except GLib.Error:
            return
        project = self.project
        people = self.window.media.people_names()
        author = author_name(self.db)
        credit = self.db.get_setting('copyright') or author
        photos = []
        for item in delivery.delivery_names(self.deliverable()):
            media = item.media
            if any(p.media.uuid == media.uuid for p in photos):
                continue            # one version of each photo
            details = [media.place] if media.place else []
            names = [people[p] for p in media.people if p in people]
            details += [', '.join(names)] if names else []
            details += [f'© {credit}'] if credit and \
                not credit.startswith('©') else [credit] if credit else []
            photo = Photo(item.source, media.caption, ' · '.join(details))
            if media.latitude is not None and media.longitude is not None:
                photo.position = (media.longitude, media.latitude)
            photo.media = media
            photos.append(photo)
        title = getattr(self, '_pitch_title', project.title)
        layout = self.pitch_layout()
        # The cover photo chosen on the disk, not among the pages; else
        # the first photo of the selection.
        cover = Path(layout['cover_file']) if layout['cover_file'] \
            else None
        if cover is not None and cover.is_file():
            photos = [p for p in photos if not _same_file(p.path, cover)]
        else:
            cover = None
        pitch = Pitch(
            title, self._subtitle(layout['month']), project.summary,
            cover, photos, author,
            self.db.get_setting('pitch_email').strip(),
            {'Captions': _('Captions'), 'Contact Sheet': _('Contact sheet'),
             'Map': _('Map'),
             # Translators: under the map of the PDF.
             'located': _('%d of the %d photos are located on the map.'),
             # Translators: under the title of the PDF; %s is the author.
             'byline': _('Photographs and text by %s')},
            page=layout['page'], cover_style=layout['cover'],
            captions=layout['captions'], contact_sheet=layout['sheet'],
            map_folder=self.app.transcriber.models_folder
            if layout['map'] else None)
        task = self.app.activity.add(_('Making the PDF of %s')
                                     % project.title)

        def work() -> None:
            pages, error = 0, ''
            try:
                pages = write_pitch(target, pitch, lambda f: GLib.idle_add(
                    task.update, f))
            except Exception as failure:  # noqa: BLE001 - cairo errors too
                error = str(failure)
            GLib.idle_add(self._pitched, task, target, pages, error)

        threading.Thread(target=work, daemon=True).start()

    def _pitched(self, task, target: Path, pages: int, error: str) -> bool:
        task.finish()
        if error:
            self.window.toast(_('The PDF could not be made: %s') % error)
            return GLib.SOURCE_REMOVE
        toast = Adw.Toast(title=ngettext('PDF of %d page made',
                                         'PDF of %d pages made', pages)
                          % pages, button_label=_('Open'))
        toast.connect('button-clicked', lambda _t: _open(self, target))
        self.window.toast_overlay.add_toast(toast)
        return GLib.SOURCE_REMOVE

    # -- other exports ----------------------------------------------------

    def _meaning(self) -> None:
        from .meaning_window import MeaningWindow
        MeaningWindow(self.window).present()

    def _facts(self) -> None:
        from .facts_window import FactsWindow
        FactsWindow(self.window).present()

    def _backup(self) -> None:
        dialog = Gtk.FileDialog(
            title=_('Backup of this project'),
            initial_name=_('%s – Carnet backup.zip') % self.project.title)
        dialog.save(self.window, None, self._on_backup)

    def _on_backup(self, dialog, result) -> None:
        try:
            target = dialog.save_finish(result).get_path()
        except GLib.Error:
            return
        self.window.flush()
        try:
            export_backup(self.db, target, [self.project.id])
        except OSError as error:
            self.window.toast(_('The backup failed: %s') % error)
            return
        self.window.toast(_('Project saved'))


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return False


class PitchDialog(Adw.Dialog):
    """Offer to an Editor: the title and text of the PDF, then make it.

    The title and text belong to the project (synchronised, backed up),
    and are saved as they are typed: they are found again whatever
    happens. The layout is a setting of this computer.
    """

    def __init__(self, card: ExportCard):
        super().__init__(title=_('Offer to an editor'), content_width=640,
                         content_height=720)
        self.card = card
        project = card.project
        page = Adw.PreferencesPage()
        head = Adw.PreferencesGroup()
        self.title_row = Adw.EntryRow(title=_('Title'))
        self.title_row.set_text(project.pitch_title or project.title)
        self._pending = 0
        self.title_row.connect('changed', lambda _r: self._later())
        head.add(self.title_row)
        self.email_row = Adw.EntryRow(title=_('Email'))
        self.email_row.set_input_purpose(Gtk.InputPurpose.EMAIL)
        self.email_row.set_text(card.db.get_setting('pitch_email'))
        head.add(self.email_row)
        page.add(head)
        text = Adw.PreferencesGroup(title=_('Text'))
        self.view = RichTextView(top_margin=10, bottom_margin=10,
                                 left_margin=12, right_margin=12,
                                 vexpand=True)
        self.view.set_blocks(load_blocks(project.summary, MARKDOWN))
        self.view.connect('edited', lambda _v: self._later())
        bar = FormatBar(self.view, margin_bottom=6)
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        css_classes=['card'], overflow=Gtk.Overflow.HIDDEN)
        frame.append(Gtk.ScrolledWindow(
            child=self.view, min_content_height=260,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        text.add(bar)
        text.add(frame)
        page.add(text)
        layout = card.pitch_layout()
        self.layout = layout
        front = Adw.PreferencesGroup(title=_('Cover'))
        self.cover_row = Adw.ActionRow(title=_('Photo'))
        self.cover_clear = Gtk.Button(
            icon_name='edit-clear-symbolic', valign=Gtk.Align.CENTER,
            css_classes=['flat'],
            tooltip_text=_('One of the chosen photos'))
        self.cover_clear.connect('clicked', lambda _b: self._set_cover(''))
        choose = Gtk.Button(icon_name='folder-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Choose a photo'))
        choose.connect('clicked', lambda _b: self._choose_cover())
        self.cover_row.add_suffix(self.cover_clear)
        self.cover_row.add_suffix(choose)
        front.add(self.cover_row)
        front.add(self._combo('cover', _('Size'), (
            (FULL, _('Whole page')), (HALF, _('Top half')))))
        front.add(self._switch('month', _('Month on the cover'),
                               _('Never the days nor the places')))
        page.add(front)
        self._show_cover()
        inside = Adw.PreferencesGroup(title=_('Pages'))
        inside.add(self._combo('page', _('Orientation'), (
            (PORTRAIT, _('Portrait')), (LANDSCAPE, _('Landscape')))))
        inside.add(self._combo('captions', _('Captions'), (
            (UNDER, _('Under the photos')),
            (PAGE, _('On a page at the end')))))
        inside.add(self._switch(
            'sheet', _('Contact sheet'),
            _('Every photo, small and numbered, at the end')))
        inside.add(self._map_row())
        count = len({m.uuid for m, _p in card.deliverable()})
        inside.add(Adw.ActionRow(
            title=_('Photos'), css_classes=['property'],
            subtitle=ngettext('%d developed photo', '%d developed photos',
                              count) % count))
        page.add(inside)
        create = Gtk.Button(label=_('Create the PDF…'),
                            halign=Gtk.Align.CENTER, margin_top=6,
                            margin_bottom=18,
                            css_classes=['suggested-action', 'pill'])
        create.connect('clicked', lambda _b: self._create())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(page)
        box.append(create)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self.connect('closed', lambda _d: self._save())

    def _combo(self, key: str, title: str,
               options: tuple[tuple[str, str], ...]) -> Adw.ComboRow:
        row = Adw.ComboRow(title=title, model=Gtk.StringList.new(
            [label for _v, label in options]))
        values = [value for value, _l in options]
        row.set_selected(values.index(self.layout[key])
                         if self.layout[key] in values else 0)
        row.connect('notify::selected', self._on_choice, key, values)
        return row

    def _switch(self, key: str, title: str,
                subtitle: str) -> Adw.SwitchRow:
        row = Adw.SwitchRow(title=title, subtitle=subtitle,
                            active=bool(self.layout[key]))
        row.connect('notify::active', self._on_switch, key)
        return row

    def _map_row(self) -> Adw.SwitchRow:
        """A map of where the photos were taken, before them: drawn
        from data downloaded once into the folder of the AI models
        (Preferences › AI models)."""
        here = locator_map.available(self.card.app.transcriber.models_folder)
        row = self._switch(
            'map', _('Map'),
            _('Where the photos were taken, numbered, before them')
            if here else _('Download the map data first, in Preferences '
                           '› AI models'))
        row.set_sensitive(here)
        if not here:
            row.set_active(False)
        return row

    def _show_cover(self) -> None:
        path = self.layout['cover_file']
        here = bool(path) and Path(path).is_file()
        self.cover_row.set_subtitle(
            Path(path).name if here else _('One of the chosen photos'))
        self.cover_clear.set_visible(bool(path))

    def _set_cover(self, path: str) -> None:
        self.layout['cover_file'] = path
        self.card.set_pitch_layout(self.layout)
        self._show_cover()

    def _choose_cover(self) -> None:
        images = Gtk.FileFilter(name=_('Images'))
        images.add_mime_type('image/jpeg')
        images.add_mime_type('image/png')
        images.add_mime_type('image/tiff')
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(images)
        dialog = Gtk.FileDialog(title=_('Cover photo'), filters=filters)
        current = self.layout['cover_file']
        if current and Path(current).parent.is_dir():
            dialog.set_initial_folder(
                Gio.File.new_for_path(str(Path(current).parent)))

        def chosen(source, result) -> None:
            try:
                self._set_cover(source.open_finish(result).get_path())
            except GLib.Error:
                return
        dialog.open(self.get_root(), None, chosen)

    def _on_choice(self, row: Adw.ComboRow, _param, key: str,
                   values: list[str]) -> None:
        self.layout[key] = values[row.get_selected()]
        self.card.set_pitch_layout(self.layout)

    def _on_switch(self, row: Adw.SwitchRow, _param, key: str) -> None:
        self.layout[key] = row.get_active()
        self.card.set_pitch_layout(self.layout)

    def _later(self) -> None:
        """Save a moment after typing stops."""
        if self._pending:
            GLib.source_remove(self._pending)
        self._pending = GLib.timeout_add(800, self._save_now)

    def _save_now(self) -> bool:
        self._pending = 0
        self._save()
        return GLib.SOURCE_REMOVE

    def _save(self) -> None:
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = 0
        db, project = self.card.db, self.card.project
        db.set_setting('pitch_email', self.email_row.get_text().strip())
        title = self.title_row.get_text().strip()
        title = '' if title == project.title else title
        text = to_markdown(self.view.get_blocks()).strip()
        if (title, text) != (project.pitch_title, project.summary):
            db.set_pitch(project.id, title, text)
            project.pitch_title, project.summary = title, text

    def _create(self) -> None:
        self._save()
        title = self.title_row.get_text()
        self.close()
        self.card.pitch(title)


class BlurredDialog(Adw.Dialog):
    """The photos whose protected faces are blurred, before they go."""

    def __init__(self, card: ExportCard, done: dict[str, list[Path]],
                 doubts: int, then):
        super().__init__(title=_('Blurred faces'), content_width=720,
                         content_height=620)
        self.card, self.done, self.then = card, done, then
        count = len(done)
        header = Adw.HeaderBar(show_end_title_buttons=False,
                               show_start_title_buttons=False)
        leave = Gtk.Button(label=_('Leave them out'))
        leave.connect('clicked', lambda _b: self._go(False))
        header.pack_start(leave)
        use = Gtk.Button(label=ngettext('Send %d blurred photo',
                                        'Send %d blurred photos',
                                        count) % count,
                         css_classes=['suggested-action'])
        use.connect('clicked', lambda _b: self._go(True))
        header.pack_end(use)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_start=18, margin_end=18, margin_top=12,
                      margin_bottom=18)
        text = _('The face of the person who asked for anonymity is '
                 'blurred in these copies; the originals are untouched, '
                 'and their name is written nowhere. Check each one, and '
                 'that no caption names them.')
        if doubts:
            text += ' ' + ngettext(
                '%d photo stays out: Carnet is not sure which face is '
                'theirs.', '%d photos stay out: Carnet is not sure which '
                'face is theirs.', doubts) % doubts
        box.append(Gtk.Label(label=text, wrap=True, xalign=0))
        grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                           homogeneous=True, max_children_per_line=3,
                           column_spacing=8, row_spacing=8)
        for paths in done.values():
            for path in paths:
                picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                                      height_request=180,
                                      can_shrink=True)
                picture.set_filename(str(path))
                grid.append(picture)
        box.append(grid)
        scroller = Gtk.ScrolledWindow(child=box, vexpand=True,
                                      hscrollbar_policy=Gtk.PolicyType.NEVER)
        view = Adw.ToolbarView(content=scroller)
        view.add_top_bar(header)
        self.set_child(view)

    def _go(self, use: bool) -> None:
        self.card._blurred = self.done if use else {}
        self.close()
        self.then()
