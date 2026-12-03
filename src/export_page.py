# export_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Exports, a card of the dashboard: what leaves Carnet for others.

- The delivery of the chosen photos, as developed in a RAW editor (see
  `delivery`): which photos, where the editor exports them, which are
  developed and which are still to develop, then a folder or a zip with
  their captions written in and a CSV.
- A PDF to offer the reportage to an editor (see `pitch`).
- The exports found elsewhere: expense report, backup, border mode.

The card has one line per export; their settings (which photos, where
the developed ones are, zip or folder, the PDF's summary and contact)
are in a dialog. The folder of developed photos is remembered per
project and computer. Long work runs in a thread and shows in the
activity button.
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
from .richeditor import FormatBar, RichTextView
from .richtext import MARKDOWN, to_markdown
from .richtext import load as load_blocks
from .xmp import fields_for, split_place, strip_sorting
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
        self.settings.add(self._delivery_group())
        self._build_card()
        self.connect('map', lambda _w: self.refresh())

    def _build_card(self) -> None:
        top = Gtk.Box(spacing=6, margin_start=14, margin_end=8,
                      margin_top=10, margin_bottom=4)
        top.append(Gtk.Label(label=_('Actions'), xalign=0, hexpand=True,
                             css_classes=['heading']))
        tune = Gtk.Button(icon_name='emblem-system-symbolic',
                          tooltip_text=_('Delivery Settings'),
                          css_classes=['flat'])
        tune.connect('clicked', lambda _b: self.open_settings())
        top.append(tune)
        self.append(top)
        actions = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                              css_classes=['navigation-sidebar'],
                              margin_bottom=6)
        self.card_rows = {}
        for key, icon, title, action in (
                ('deliver', 'document-send-symbolic',
                 _('Deliver the Photos…'), self._deliver),
                ('pitch', 'x-office-document-symbolic',
                 _('Offer to an Editor…'),
                 lambda: PitchDialog(self).present(self.window)),
                ('report', 'carnet-wallet-symbolic', _('Expense Report…'),
                 lambda: self.window.budget._export_report()),
                ('backup', 'document-save-symbolic',
                 _('Backup of This Project…'), self._backup),
                ('border', 'channel-secure-symbolic', _('Border Mode…'),
                 lambda: self.window.activate_action('win.border'))):
            row = Adw.ActionRow(title=title, activatable=True)
            row.add_prefix(Gtk.Image(icon_name=icon))
            row.connect('activated', lambda _r, a=action: a())
            actions.append(row)
            self.card_rows[key] = row
        self.card_rows['pitch'].set_subtitle(_('A PDF of the reportage'))
        self.card_rows['border'].set_subtitle(
            _('Encrypt and hide it before a checkpoint'))
        self.append(actions)

    def open_settings(self) -> None:
        dialog = Adw.PreferencesDialog(title=_('Delivery Settings'),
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
        for key in ('deliver', 'pitch'):
            self.card_rows[key].set_sensitive(bool(ready))
        folder = self._folder()
        if not chosen:
            text = _('No photo of the reportage chosen yet (light '
                     'table)')
        elif folder is None:
            text = ngettext('%d photo chosen in the reportage · no folder '
                            'of developed photos', '%d photos chosen in the '
                            'reportage · no folder of developed photos',
                            len(chosen)) % len(chosen)
        else:
            text = ngettext('%(chosen)d photo chosen in the reportage, '
                            '%(ready)d developed',
                            '%(chosen)d photos chosen in the reportage, '
                            '%(ready)d developed', len(chosen)) % {
                'ready': len(ready), 'chosen': len(chosen)}
        self.card_rows['deliver'].set_subtitle(text)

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
        agency = self.db.get_setting('agency_name')
        credit = f'{author} / {agency}' if author and agency \
            else (author or agency or rights)
        headers = {'file': _('File'), 'caption': _('Caption'),
                   'date': _('Date'), 'place': _('Place'),
                   'people': _('People'), 'credit': _('Credit'),
                   'latitude': _('Latitude'), 'longitude': _('Longitude'),
                   'original': _('Original File')}
        text = delivery.captions_csv(items, people, credit, headers)
        title = self.project.title
        fields = {item.name: fields_for(item.media, title, people, author,
                                        rights) for item in items}
        for item in items:
            value = fields[item.name]
            value.rating, value.label = 0, ''   # the photographer's own
            value.headline = item.media.caption.split('.')[0][:120] \
                if item.media.caption else title
            value.credit = credit
            value.source = agency or author
            value.city, value.country = split_place(item.media.place)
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

    def flush(self) -> None:
        """Nothing waits to be saved here any more (see PitchDialog)."""

    def _when_where(self) -> str:
        project = self.project
        days = [d for d in (project.start_date, project.end_date) if d]
        when = ' – '.join(format_date(date.fromisoformat(d))
                          for d in dict.fromkeys(days))
        return ' · '.join(part for part in (when, ', '.join(project.places))
                          if part)

    def pitch(self, title: str, quotes: bool) -> None:
        """Ask where, then make the PDF (title and text: PitchDialog)."""
        self._pitch_options = (title.strip() or self.project.title, quotes)
        dialog = Gtk.FileDialog(title=_('Offer to an Editor'),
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
        title, with_quotes = getattr(self, '_pitch_options',
                                     (project.title, True))
        quotes = []
        if with_quotes:
            quotes = quotes_from_notes(
                self.db.notes(project.id),
                lambda note: load_blocks(note.body, note.body_format))
        cover = Path(project.cover_path) if project.cover_path else None
        pitch = Pitch(title, self._when_where(), project.summary,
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


class PitchDialog(Adw.Dialog):
    """Offer to an Editor: the title and text of the PDF, then make it.

    The title and text belong to the project (synchronised, backed up),
    and are saved as they are typed: they are found again whatever
    happens. The contact details and the quotes switch are settings of
    this computer.
    """

    def __init__(self, card: ExportCard):
        super().__init__(title=_('Offer to an Editor'), content_width=640,
                         content_height=720)
        self.card = card
        db, project = card.db, card.project
        page = Adw.PreferencesPage()
        intro = Adw.PreferencesGroup(description=_(
            'A PDF light enough for an e-mail: a cover with the title, the '
            'dates and places and the text below, the developed photos '
            'with their captions, the quotes of the notes, and how to '
            'reach you.'))
        page.add(intro)
        head = Adw.PreferencesGroup()
        self.title_row = Adw.EntryRow(title=_('Title'))
        self.title_row.set_text(project.pitch_title or project.title)
        self._pending = 0
        self.title_row.connect('changed', lambda _r: self._later())
        head.add(self.title_row)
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
        more = Adw.PreferencesGroup()
        self.contact_row = Adw.EntryRow(title=_('Your Contact Details'))
        self.contact_row.set_text(db.get_setting('pitch_contact'))
        more.add(self.contact_row)
        self.quotes_row = Adw.SwitchRow(
            title=_('Quotes From the Notes'),
            active=db.get_setting(f'pitch_quotes:{project.uuid}',
                                  '1') == '1')
        more.add(self.quotes_row)
        count = len({m.uuid for m, _p in card.deliverable()})
        more.add(Adw.ActionRow(
            title=_('Photos'), css_classes=['property'],
            subtitle=ngettext('%d developed photo', '%d developed photos',
                              count) % count))
        page.add(more)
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
        db.set_setting('pitch_contact', self.contact_row.get_text().strip())
        db.set_setting(f'pitch_quotes:{project.uuid}',
                       '1' if self.quotes_row.get_active() else '0')
        title = self.title_row.get_text().strip()
        title = '' if title == project.title else title
        text = to_markdown(self.view.get_blocks()).strip()
        if (title, text) != (project.pitch_title, project.summary):
            db.set_pitch(project.id, title, text)
            project.pitch_title, project.summary = title, text

    def _create(self) -> None:
        self._save()
        title = self.title_row.get_text()
        quotes = self.quotes_row.get_active()
        self.close()
        self.card.pitch(title, quotes)
