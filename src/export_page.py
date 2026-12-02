# export_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Export tab: what leaves Carnet for others.

- The delivery of the chosen photos, as developed in a RAW editor (see
  `delivery`): which photos, where the editor exports them, which are
  developed and which are still to develop, then a folder or a zip with
  their captions written in and a CSV.
- A PDF to offer the reportage to an editor (see `pitch`).
- The exports found elsewhere: expense report, backup, border mode.

The folder of developed photos is remembered per project and computer.
Long work runs in a thread and shows in the activity button.
"""

from __future__ import annotations

import sys
import threading
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from . import delivery
from .backup import export_backup
from .dates import format_date
from .db import LABELS, PHOTO, Media
from .lighttable import label_name
from .pitch import Photo, Pitch, quotes_from_notes, write_pitch
from .richtext import load as load_blocks
from .xmp import fields_for, strip_sorting, write as write_xmp

JPEG = {'.jpg', '.jpeg'}


def _open(widget: Gtk.Widget, path: Path) -> None:
    Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(
        widget.get_root(), None, None)


class ExportPage(Adw.Bin):
    """The last tab of a project window."""

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._developed: dict[str, list[Path]] = {}
        self._finding = False
        page = Adw.PreferencesPage()
        page.add(self._selection_group())
        page.add(self._developed_group())
        page.add(self._delivery_group())
        page.add(self._pitch_group())
        page.add(self._other_group())
        self.set_child(page)
        self.connect('map', lambda _w: self.refresh())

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
            title=_('Chosen Photos'),
            description=_('Rate the photos and give them colour labels on '
                          'the light table (Media › Light Table); the '
                          'rejected ones are never delivered.'))
        self.stars_row = Adw.ComboRow(
            title=_('Rating'), model=Gtk.StringList.new(
                [_('Any')] + [_('%s or More') % ('★' * n)
                              for n in range(1, 6)]))
        self.label_row = Adw.ComboRow(
            title=_('Or Colour Label'), model=Gtk.StringList.new(
                [_('None')] + [label_name(label) for label in LABELS]))
        self.chosen_row = Adw.ActionRow(title=_('Photos'),
                                        css_classes=['property'])
        table = Gtk.Button(label=_('Light Table'), valign=Gtk.Align.CENTER)
        table.connect('clicked', lambda _b: self.window.media.
                      open_light_table())
        self.chosen_row.add_suffix(table)
        for row in (self.stars_row, self.label_row):
            row.connect('notify::selected', lambda *_a: self._on_choice())
            group.add(row)
        group.add(self.chosen_row)
        return group

    def _selection(self) -> delivery.Selection:
        stars = self.stars_row.get_selected()
        label = self.label_row.get_selected()
        return delivery.Selection(
            stars, (LABELS[label - 1],) if label else ())

    def _on_choice(self) -> None:
        if getattr(self, '_loading', False):
            return
        self.db.set_setting(self._key('deliver_stars'),
                            str(self.stars_row.get_selected()))
        self.db.set_setting(self._key('deliver_label'),
                            str(self.label_row.get_selected()))
        self._show()

    def chosen(self) -> list[tuple[Media, Path | None]]:
        """The chosen photos and where their file is on this computer."""
        media = self.db.media(self.project.id)
        root = self.db.media_root(self.project.uuid)
        paths = self.db.media_paths(media)
        selection = self._selection()
        return [(m, self.db.locate(m, root, paths)) for m in media
                if m.kind == PHOTO and selection.wants(m)]

    # -- developed photos ---------------------------------------------------

    def _developed_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(
            title=_('Developed Photos'),
            description=_('The folder where darktable, Lightroom, '
                          'RapidRaw… export the JPEGs. Carnet finds the '
                          'one of each chosen RAW by its name and the '
                          'time it was taken.'))
        self.folder_row = Adw.ActionRow(title=_('Export Folder'),
                                        subtitle_selectable=True)
        choose = Gtk.Button(icon_name='folder-open-symbolic',
                            tooltip_text=_('Choose the Folder'),
                            valign=Gtk.Align.CENTER, css_classes=['flat'])
        choose.connect('clicked', lambda _b: self._choose_folder())
        self.folder_row.add_suffix(choose)
        group.add(self.folder_row)
        self.found_row = Adw.ExpanderRow(title=_('Developed'))
        group.add(self.found_row)
        self.missing_row = Adw.ExpanderRow(title=_('Still to Develop'))
        group.add(self.missing_row)
        self._expanded: list[tuple[Adw.ExpanderRow, Gtk.Widget]] = []
        return group

    def _folder(self) -> Path | None:
        text = self.db.get_setting(self._key('developed_folder'))
        return Path(text) if text and Path(text).is_dir() else None

    def _choose_folder(self) -> None:
        dialog = Gtk.FileDialog(title=_('Folder of Developed Photos'))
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
        self._loading = False
        self.contact_row.set_text(self.db.get_setting('pitch_contact'))
        self._find()

    def _find(self) -> None:
        folder = self._folder()
        self.folder_row.set_subtitle(str(folder) if folder
                                     else _('None chosen'))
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
        photo itself when the camera made a JPEG."""
        developed = self._developed.get(media.uuid)
        if developed:
            return developed
        if path is not None and path.suffix.lower() in JPEG and \
                path.is_file():
            return [path]
        return []

    def _show(self) -> None:
        chosen = self.chosen()
        self.chosen_row.set_subtitle(ngettext(
            '%d photo chosen', '%d photos chosen', len(chosen))
            % len(chosen))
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
        self.deliver_row.set_sensitive(bool(ready))
        self.pitch_row.set_sensitive(bool(ready))

    def deliverable(self) -> list[tuple[Media, Path]]:
        return [(media, jpeg) for media, path in self.chosen()
                for jpeg in self._developed_jpegs(media, path)]

    # -- delivery ---------------------------------------------------------

    def _delivery_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(
            title=_('Delivery'),
            description=_('Copies of the developed photos, numbered in '
                          'the order they were taken, with their caption, '
                          'place, people, credit and position written in, '
                          'and their captions in a table (CSV). The '
                          'exported files are left as they are.'))
        self.zip_row = Adw.SwitchRow(title=_('As One Zip File'),
                                     subtitle=_('To send it or put it '
                                                'online'))
        group.add(self.zip_row)
        self.deliver_row = Adw.ButtonRow(title=_('Deliver…'),
                                         start_icon_name='document-send-'
                                         'symbolic')
        self.deliver_row.connect('activated', lambda _r: self._deliver())
        group.add(self.deliver_row)
        return group

    def _deliver(self) -> None:
        name = _('%s – photos') % self.project.title
        if self.zip_row.get_active():
            dialog = Gtk.FileDialog(title=_('Deliver the Photos'),
                                    initial_name=f'{name}.zip')
            dialog.save(self.window, None, self._on_target)
        else:
            dialog = Gtk.FileDialog(title=_('Folder to Deliver Into'))
            dialog.select_folder(self.window, None, self._on_target)

    def _on_target(self, dialog, result) -> None:
        as_zip = self.zip_row.get_active()
        try:
            chosen = (dialog.save_finish(result) if as_zip
                      else dialog.select_folder_finish(result))
        except GLib.Error:
            return
        target = Path(chosen.get_path())
        if not as_zip:
            target = target / (_('%s – photos') % self.project.title)
        items = delivery.delivery_names(self.deliverable())
        people = self.window.media.people_names()
        author = self.db.get_setting('author_name')
        rights = self.db.get_setting('copyright')
        credit = rights or author
        headers = {'file': _('File'), 'caption': _('Caption'),
                   'date': _('Date'), 'place': _('Place'),
                   'people': _('People'), 'credit': _('Credit'),
                   'latitude': _('Latitude'), 'longitude': _('Longitude'),
                   'original': _('Original File')}
        text = delivery.captions_csv(items, people, credit, headers)
        title = self.project.title
        fields = {item.name: fields_for(item.media, title, people, author,
                                        rights) for item in items}
        for value in fields.values():   # the photographer's own sorting
            value.rating, value.label = 0, ''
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
                    items, target, text, write, as_zip,
                    lambda n: GLib.idle_add(task.update, n / len(items)))
            except InterruptedError:
                error = _('Stopped')
            except OSError as failure:
                error = str(failure)
            GLib.idle_add(self._delivered, task, made, len(items), error)

        threading.Thread(target=work, daemon=True).start()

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

    def _pitch_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(
            title=_('Offer to an Editor'),
            description=_('A PDF light enough for an e-mail: the cover, '
                          'the title, dates and places, the summary of the '
                          'project, the developed photos with their '
                          'captions, the quotes of the notes, and how to '
                          'reach you.'))
        self.contact_row = Adw.EntryRow(title=_('Your Contact Details'))
        self.contact_row.connect('changed', lambda r: self.db.set_setting(
            'pitch_contact', r.get_text().strip()))
        group.add(self.contact_row)
        self.quotes_row = Adw.SwitchRow(title=_('Quotes From the Notes'),
                                        active=True)
        group.add(self.quotes_row)
        self.pitch_row = Adw.ButtonRow(title=_('Create the PDF…'),
                                       start_icon_name='x-office-'
                                       'document-symbolic')
        self.pitch_row.connect('activated', lambda _r: self._pitch())
        group.add(self.pitch_row)
        return group

    def _when_where(self) -> str:
        project = self.project
        days = [d for d in (project.start_date, project.end_date) if d]
        when = ' – '.join(format_date(date.fromisoformat(d))
                          for d in dict.fromkeys(days))
        return ' · '.join(part for part in (when, ', '.join(project.places))
                          if part)

    def _pitch(self) -> None:
        dialog = Gtk.FileDialog(title=_('Offer to an Editor'),
                                initial_name=f'{self.project.title}.pdf')
        dialog.save(self.window, None, self._on_pitch_target)

    def _on_pitch_target(self, dialog, result) -> None:
        try:
            target = Path(dialog.save_finish(result).get_path())
        except GLib.Error:
            return
        project = self.project
        people = self.window.media.people_names()
        author = self.db.get_setting('author_name')
        credit = self.db.get_setting('copyright') or author
        photos = []
        for item in delivery.delivery_names(self.deliverable()):
            media = item.media
            if any(p.media.uuid == media.uuid for p in photos):
                continue            # one version of each photo
            details = [format_date(date.fromisoformat(
                media.captured_at[:10]))] if media.captured_at else []
            details += [media.place] if media.place else []
            names = [people[p] for p in media.people if p in people]
            details += [', '.join(names)] if names else []
            details += [f'© {credit}'] if credit and \
                not credit.startswith('©') else [credit] if credit else []
            photo = Photo(item.source, media.caption, ' · '.join(details))
            photo.media = media
            photos.append(photo)
        quotes = []
        if self.quotes_row.get_active():
            quotes = quotes_from_notes(
                self.db.notes(project.id),
                lambda note: load_blocks(note.body, note.body_format))
        cover = Path(project.cover_path) if project.cover_path else None
        pitch = Pitch(project.title, self._when_where(), project.summary,
                      cover if cover and cover.is_file() else None,
                      photos, quotes, author,
                      self.db.get_setting('pitch_contact'),
                      {'Quotes': _('Quotes'), 'Contact': _('Contact')})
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

    def _other_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Other Exports'))
        for title, subtitle, icon, action in (
                (_('Expense Report…'),
                 _('The budget as a table, with the receipts'),
                 'carnet-wallet-symbolic',
                 lambda: self.window.budget._export_report()),
                (_('Backup of This Project…'),
                 _('Everything but the photos and videos, to restore it '
                   'or give it to another Carnet'),
                 'document-save-symbolic', self._backup),
                (_('Border Mode…'),
                 _('Put the project away in an encrypted file before a '
                   'checkpoint'),
                 'channel-secure-symbolic',
                 lambda: self.window.activate_action('win.border'))):
            row = Adw.ActionRow(title=title, subtitle=subtitle,
                                activatable=True)
            row.add_prefix(Gtk.Image(icon_name=icon))
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
            row.connect('activated', lambda _r, a=action: a())
            group.add(row)
        return group

    def _backup(self) -> None:
        dialog = Gtk.FileDialog(
            title=_('Backup of This Project'),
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
