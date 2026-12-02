# preferences.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The preferences dialog: where the data is, and synchronisation."""

from __future__ import annotations

import socket
import threading
from datetime import datetime
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from .backup import last_auto_backup
from .budget import DEFAULT_CURRENCY, is_currency
from .budget_page import currency_row
from . import gnome_calendar
from .gnome_calendar import EVENTS, TASKS, CalendarError
from . import transcription, translation
from .transcript_window import language_name
from .dates import format_date
from .db import AUDIO, PHOTO, VIDEO
from .media import TemplateError, check_template, template_default
from .sync import (SyncError, check_folder, device_id, device_name,
                   host_name, list_devices, sync_folder)
from .lock_window import DELAYS, PasswordDialog
from .opening import (ASK, KINDS, applications, default_application,
                      sandboxed)
from .xmp import ADOBE, BOTH, DARKTABLE
from .opening import kind_title as open_kind_title
from .widgets import mark_invalid, template_preview

CARNET_CALENDAR = 'Carnet'
CARNET_COLOR = '#c64600'
SYNCTHING_ADDRESS = ('127.0.0.1', 8384)
SYNCTHING_URL = 'http://127.0.0.1:8384'
SYNCTHING_DOWNLOAD = 'https://syncthing.net/downloads/'
SYNCTHINGY = 'https://flathub.org/apps/com.github.zocker_160.SyncThingy'


def _folder_size(folder: Path) -> int:
    total = 0
    for path in folder.rglob('*'):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            pass
    return total


def when_text(stamp: str) -> str:
    """'2 déc. 2026, 14:05' from a UTC time as stored."""
    try:
        moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return ''
    moment = moment.astimezone()
    return f'{format_date(moment.date())}, {moment:%H:%M}'


def _real_name() -> str:
    name = GLib.get_real_name()
    return '' if not name or name == 'Unknown' else name


def _launch(widget: Gtk.Widget, uri: str) -> None:
    Gtk.UriLauncher.new(uri).launch(widget.get_root(), None, None)


class PreferencesDialog(Adw.PreferencesDialog):
    """General (data folder) and Synchronisation pages."""

    def __init__(self, app, **kwargs):
        super().__init__(search_enabled=False, **kwargs)
        self.app = app
        self.db = app.db
        self.add(self._general_page())
        self.add(self._backup_page())
        self.sync_page_widget = self._sync_page()
        self.add(self.sync_page_widget)
        self.privacy_page_widget = self._privacy_page()
        self.add(self.privacy_page_widget)
        self._handlers = [
            (app.sync, app.sync.connect('started',
                                        lambda *_a: self._show_status())),
            (app.sync, app.sync.connect('finished',
                                        lambda *_a: self._show_status())),
            (app.backups, app.backups.connect(
                'started', lambda *_a: self._show_backup())),
            (app.backups, app.backups.connect(
                'finished', lambda *_a: self._show_backup())),
            (app.calendar, app.calendar.connect(
                'finished', lambda *_a: self._show_calendar())),
        ]
        self.connect('closed', self._on_closed)
        self._show_status()
        self._show_backup()
        self._detect_syncthing()

    def _on_closed(self, _dialog) -> None:
        for cancel in (self._download_cancel, self._translation_cancel):
            if cancel is not None:
                cancel.set()
        for service, handler in self._handlers:
            service.disconnect(handler)
        self._save_name()
        for row, key in ((self.author_row, 'author_name'),
                         (self.rights_row, 'copyright')):
            self.db.set_setting(key, row.get_text().strip())

    # -- general ----------------------------------------------------------

    def _general_page(self) -> Adw.PreferencesPage:
        data_dir = self.db.path.parent if self.db.path else None
        page = Adw.PreferencesPage(title=_('General'),
                                   icon_name='preferences-system-symbolic')
        data = Adw.PreferencesGroup(
            title=_('Data'),
            description=_('The database, the cover images and the files of '
                          'the projects. Photos and videos stay in the '
                          'folders you choose for each project.'))
        folder_row = Adw.ActionRow(
            title=_('Data Folder'), use_markup=False,
            subtitle=str(data_dir) if data_dir else _('In memory only'),
            subtitle_selectable=True, css_classes=['property'])
        if data_dir is not None:
            open_button = Gtk.Button(icon_name='folder-open-symbolic',
                                     valign=Gtk.Align.CENTER,
                                     tooltip_text=_('Open the Folder'),
                                     css_classes=['flat'])
            open_button.connect('clicked', lambda _btn: self._open_folder(
                data_dir))
            folder_row.add_suffix(open_button)
        data.add(folder_row)
        if data_dir is not None and data_dir.is_dir():
            data.add(Adw.ActionRow(
                title=_('Space Used'), css_classes=['property'],
                subtitle=GLib.format_size(_folder_size(data_dir))))
        page.add(data)

        defaults = Adw.PreferencesGroup(
            title=_('New Projects'),
            description=_('What a new project starts with; each project '
                          'can change it (Edit Project…).'))
        self.base_row = Adw.ActionRow(
            title=_('Media Folders Go In'), use_markup=False,
            activatable=True, subtitle_selectable=True)
        clear = Gtk.Button(icon_name='edit-clear-symbolic',
                           valign=Gtk.Align.CENTER, css_classes=['flat'],
                           tooltip_text=_('No Default Folder'))
        clear.connect('clicked', lambda _b: self._set_base(''))
        self.base_row.add_suffix(clear)
        self.base_row.add_suffix(Gtk.Image(icon_name='folder-open-symbolic'))
        self.base_row.connect('activated', lambda _row: self._choose_base())
        defaults.add(self.base_row)
        self._show_base()
        self.default_templates = {}
        for kind, title in ((PHOTO, _('Photos Go To')),
                            (VIDEO, _('Videos Go To')),
                            (AUDIO, _('Sounds Go To'))):
            row = Adw.EntryRow(title=title, show_apply_button=True)
            row.set_text(template_default(self.db, kind))
            row.connect('apply', self._on_template, kind)
            defaults.add(row)
            self.default_templates[kind] = row
            template_preview(row, kind, lambda: (_('Reportage'), None))
        self.default_currency = currency_row(_('Budget Currency'))
        self.default_currency.set_show_apply_button(True)
        self.default_currency.set_text(
            self.db.get_setting('default_currency') or DEFAULT_CURRENCY)
        self.default_currency.connect('apply', self._on_currency)
        defaults.add(self.default_currency)
        page.add(defaults)

        author = Adw.PreferencesGroup(
            title=_('Captions in the Files'),
            description=_('Caption, tags, place, people, rating and the '
                          'reportage can be written into the media files '
                          '(Media › Write to Files), as IPTC/XMP fields read '
                          'by Lightroom, darktable, Photo Mechanic and the '
                          'agencies: inside JPEG files, in an XMP file '
                          'beside RAW files, videos and sounds.'))
        self.author_row = Adw.EntryRow(title=_('Author'),
                                       show_apply_button=True)
        self.author_row.set_text(self.db.get_setting('author_name')
                                 or _real_name())
        self.author_row.connect('apply', lambda r: self.db.set_setting(
            'author_name', r.get_text().strip()))
        author.add(self.author_row)
        self.rights_row = Adw.EntryRow(title=_('Copyright Notice'),
                                       show_apply_button=True)
        self.rights_row.set_text(self.db.get_setting('copyright'))
        self.rights_row.connect('apply', lambda r: self.db.set_setting(
            'copyright', r.get_text().strip()))
        author.add(self.rights_row)
        for key, title, subtitle, default in (
                ('write_metadata_auto', _('Write Automatically'),
                 _('Each time a media is described'), '0'),
                ('write_inside', _('Inside JPEG Files'),
                 _('Agencies expect it; off, JPEG files get an XMP file '
                   'beside them too, and stay untouched'), '1')):
            row = Adw.SwitchRow(title=title, subtitle=subtitle)
            row.set_active(self.db.get_setting(key, default) == '1')
            row.connect('notify::active', lambda r, _p, k=key: (
                self.db.set_setting(k, '1' if r.get_active() else '0')))
            author.add(row)
        styles = (BOTH, ADOBE, DARKTABLE)
        style_row = Adw.ComboRow(
            title=_('XMP Files Beside RAW Files'),
            subtitle=_('Lightroom, Capture One, Photo Mechanic read '
                       'DSC_0042.xmp; darktable reads DSC_0042.NEF.xmp'),
            model=Gtk.StringList.new([_('Both'), _('Adobe (DSC_0042.xmp)'),
                                      _('darktable (DSC_0042.NEF.xmp)')]))
        current = self.db.get_setting('sidecar_style', BOTH)
        style_row.set_selected(styles.index(current) if current in styles
                               else 0)
        style_row.connect('notify::selected', lambda r, _p: (
            self.db.set_setting('sidecar_style', styles[r.get_selected()])))
        author.add(style_row)
        page.add(author)
        page.add(self._open_with_group())
        page.add(self._calendar_group())
        page.add(self._transcription_group())
        page.add(self._translation_group())
        return page

    # -- transcription ----------------------------------------------------

    def _transcription_group(self) -> Adw.PreferencesGroup:
        """whisper.cpp's model and the usual language of interviews."""
        service = self.app.transcriber
        group = Adw.PreferencesGroup(
            title=_('Transcription'),
            description=_('Interviews are transcribed on this computer by '
                          'whisper.cpp; nothing is sent anywhere. The model '
                          'is downloaded once, from Hugging Face.'))
        found = transcription.program()
        group.add(Adw.ActionRow(
            title='whisper.cpp', css_classes=['property'],
            subtitle=found or _('Not installed: install the package '
                                'whisper.cpp-tools')))
        self._models = list(transcription.MODELS)
        self.model_row = Adw.ComboRow(
            title=_('Model'),
            subtitle=_('Larger models are more accurate, and slower'),
            model=Gtk.StringList.new([
                f'{m.title} ({GLib.format_size(m.size)})'
                for m in self._models]))
        names = [m.name for m in self._models]
        if service.model_name in names:
            self.model_row.set_selected(names.index(service.model_name))
        self.model_row.connect('notify::selected', self._on_model)
        group.add(self.model_row)
        self.download_row = Adw.ActionRow(title=_('Model File'))
        self.download_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                            width_request=120,
                                            visible=False)
        self.download_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.download_button.connect('clicked', self._on_download)
        self.download_row.add_suffix(self.download_bar)
        self.download_row.add_suffix(self.download_button)
        group.add(self.download_row)
        languages = transcription.LANGUAGES
        language_row = Adw.ComboRow(
            title=_('Language of the Interviews'),
            model=Gtk.StringList.new([language_name(c) for c in languages]))
        language_row.set_selected(languages.index(service.language))
        language_row.connect('notify::selected', lambda r, _p: (
            self.db.set_setting('transcription_language',
                                languages[r.get_selected()])))
        group.add(language_row)
        self._download_cancel = None
        self._show_model()
        return group

    def _translation_group(self) -> Adw.PreferencesGroup:
        """llama.cpp's model and the language transcripts go into."""
        service = self.app.transcriber
        group = Adw.PreferencesGroup(
            title=_('Translation of Transcripts'),
            description=_('A transcript in another language can be read '
                          'translated, beside the original. llama.cpp '
                          'translates it on this computer; its model is '
                          'downloaded once, from Hugging Face.'))
        found = translation.program()
        group.add(Adw.ActionRow(
            title='llama.cpp', css_classes=['property'],
            subtitle=found or _('Not installed: install the package '
                                'llama.cpp-tools')))
        codes = sorted(translation.NAMES,
                       key=lambda c: language_name(c).casefold())
        target = Adw.ComboRow(
            title=_('Translate Into'),
            model=Gtk.StringList.new([language_name(c) for c in codes]))
        current = service.reader_language
        if current in codes:
            target.set_selected(codes.index(current))
        target.connect('notify::selected', lambda r, _p: (
            self.db.set_setting('translation_target',
                                codes[r.get_selected()])))
        group.add(target)
        model = translation.MODELS[0]
        self.translation_row = Adw.ActionRow(
            title=_('Model: %s') % model.title)
        self.translation_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                               width_request=120,
                                               visible=False)
        self.translation_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.translation_button.connect('clicked',
                                        self._on_translation_download)
        self.translation_row.add_suffix(self.translation_bar)
        self.translation_row.add_suffix(self.translation_button)
        group.add(self.translation_row)
        self._translation_cancel = None
        self._show_translation_model()
        return group

    def _show_translation_model(self) -> None:
        model = translation.MODELS[0]
        path = translation.find_model(self.app.transcriber.data_dir,
                                      model.name)
        busy = self._translation_cancel is not None
        self.translation_bar.set_visible(busy)
        if busy:
            self.translation_row.set_subtitle(_('Downloading…'))
            self.translation_button.set_label(_('Stop'))
        elif path is not None:
            self.translation_row.set_subtitle(str(path))
            self.translation_button.set_label(_('Remove'))
        else:
            self.translation_row.set_subtitle(_('Not downloaded'))
            self.translation_button.set_label(
                _('Download (%s)') % GLib.format_size(model.size))

    def _on_translation_download(self, _button) -> None:
        if self._translation_cancel is not None:
            self._translation_cancel.set()
            return
        model = translation.MODELS[0]
        data_dir = self.app.transcriber.data_dir
        path = translation.find_model(data_dir, model.name)
        if path is not None:
            path.unlink(missing_ok=True)
            self._show_translation_model()
            return
        cancel = threading.Event()
        self._translation_cancel = cancel
        self._show_translation_model()

        def progress(done: int, total: int) -> None:
            GLib.idle_add(self.translation_bar.set_fraction,
                          min(1.0, done / total) if total else 0.0)

        def work() -> None:
            error = ''
            try:
                transcription.download_model(data_dir, model, progress,
                                             cancel)
            except transcription.Cancelled:
                pass
            except transcription.TranscriptionError as failure:
                error = str(failure)
            GLib.idle_add(self._translation_downloaded, error)

        threading.Thread(target=work, daemon=True).start()

    def _translation_downloaded(self, error: str) -> bool:
        self._translation_cancel = None
        self._show_translation_model()
        if error:
            self.add_toast(Adw.Toast(title=error, timeout=0))
        return GLib.SOURCE_REMOVE

    def _chosen_model(self) -> transcription.Model:
        return self._models[self.model_row.get_selected()]

    def _on_model(self, row: Adw.ComboRow, _param) -> None:
        self.db.set_setting('whisper_model', self._chosen_model().name)
        self._show_model()

    def _show_model(self) -> None:
        model = self._chosen_model()
        path = transcription.model_path(self.app.transcriber.data_dir,
                                        model.name)
        downloading = self._download_cancel is not None
        self.download_bar.set_visible(downloading)
        self.model_row.set_sensitive(not downloading)
        if downloading:
            self.download_row.set_subtitle(_('Downloading…'))
            self.download_button.set_label(_('Stop'))
        elif path is not None:
            self.download_row.set_subtitle(str(path))
            self.download_button.set_label(_('Remove'))
        else:
            self.download_row.set_subtitle(_('Not downloaded'))
            self.download_button.set_label(
                _('Download (%s)') % GLib.format_size(model.size))

    def _on_download(self, _button) -> None:
        if self._download_cancel is not None:
            self._download_cancel.set()
            return
        model = self._chosen_model()
        data_dir = self.app.transcriber.data_dir
        path = transcription.model_path(data_dir, model.name)
        if path is not None:
            path.unlink(missing_ok=True)
            self._show_model()
            return
        cancel = threading.Event()
        self._download_cancel = cancel
        self._show_model()

        def progress(done: int, total: int) -> None:
            GLib.idle_add(self.download_bar.set_fraction,
                          min(1.0, done / total) if total else 0.0)

        def work() -> None:
            error = ''
            try:
                transcription.download_model(data_dir, model, progress,
                                             cancel)
            except transcription.Cancelled:
                pass
            except transcription.TranscriptionError as failure:
                error = str(failure)
            GLib.idle_add(self._downloaded, error)

        threading.Thread(target=work, daemon=True).start()

    def _downloaded(self, error: str) -> bool:
        self._download_cancel = None
        self._show_model()
        if error:
            self.add_toast(Adw.Toast(title=error, timeout=0))
        return GLib.SOURCE_REMOVE

    # -- GNOME's calendar -------------------------------------------------

    def _calendar_group(self) -> Adw.PreferencesGroup:
        """Where the agenda is copied (see `calendar_service`)."""
        group = Adw.PreferencesGroup(
            title=_('GNOME Calendar'),
            description=_(
                'Carnet copies the events and tasks of every project into '
                'a calendar of this computer or of an online account '
                '(Google, Nextcloud, Microsoft…, set up in GNOME’s '
                'settings), to see them in GNOME Calendar and on the '
                'phone. Carnet stays the reference: changes made in the '
                'calendar are replaced by its own.'))
        self._calendar_rows = {}
        self._calendar_handlers = []
        for kind, title in ((EVENTS, _('Events')), (TASKS, _('Tasks'))):
            row = Adw.ComboRow(title=title, use_markup=False,
                               sensitive=False,
                               model=Gtk.StringList.new([_('Loading…')]))
            group.add(row)
            self._calendar_rows[kind] = row
        reminders = [('', _('No Reminder')), ('0', _('When It Starts')),
                     ('15', _('15 Minutes Before')),
                     ('30', _('30 Minutes Before')),
                     ('60', _('1 Hour Before')), ('120', _('2 Hours Before')),
                     ('1440', _('1 Day Before'))]
        values = [value for value, _label in reminders]
        reminder_row = Adw.ComboRow(
            title=_('Reminder'),
            subtitle=_('Before events; those of a whole day: at 18:00 the '
                       'day before'),
            model=Gtk.StringList.new([label for _v, label in reminders]))
        current = self.db.get_setting('calendar_reminder')
        reminder_row.set_selected(values.index(current)
                                  if current in values else 0)
        reminder_row.connect('notify::selected', lambda r, _p: (
            self.db.set_setting('calendar_reminder',
                                values[r.get_selected()]),
            self.app.calendar.changed()))
        group.add(reminder_row)
        self._reminder_row = reminder_row
        self.own_row = Adw.ButtonRow(visible=False,
                                     start_icon_name='list-add-symbolic')
        self.own_row.connect('activated', lambda _r: self._own_calendar())
        group.add(self.own_row)
        self.calendar_name = Adw.EntryRow(title=_('Calendar Name'),
                                          show_apply_button=True,
                                          visible=False)
        self.calendar_name.connect('apply',
                                   lambda _r: self._apply_appearance())
        group.add(self.calendar_name)
        self.calendar_color = Gtk.ColorDialogButton(
            valign=Gtk.Align.CENTER,
            dialog=Gtk.ColorDialog(with_alpha=False))
        self._color_handler = self.calendar_color.connect(
            'notify::rgba', lambda *_a: self._apply_appearance())
        self.color_row = Adw.ActionRow(title=_('Calendar Colour'),
                                       visible=False)
        self.color_row.add_suffix(self.calendar_color)
        group.add(self.color_row)
        self.calendar_status = Adw.ActionRow(
            title=_('Last Copy'), css_classes=['property'],
            subtitle=_('Never'), visible=False)
        group.add(self.calendar_status)
        self.online_note = Gtk.Label(
            label=_('GNOME cannot create a calendar in an online account. '
                    'To have the agenda on Google (or another service), '
                    'create a calendar named “Carnet” there, on the web: '
                    'it appears here after a moment and Carnet offers to '
                    'use it.'),
            wrap=True, xalign=0, margin_top=12,
            css_classes=['dim-label', 'caption'])
        group.add(self.online_note)
        if not gnome_calendar.available():
            group.set_description(_(
                'To copy the agenda into GNOME’s calendars (those of the '
                'online accounts included), install Evolution Data '
                'Server’s introspection data: the packages '
                'gir1.2-ecal-2.0, gir1.2-edataserver-1.2 and '
                'gir1.2-ical-3.0.'))
            for row in self._calendar_rows.values():
                row.set_model(Gtk.StringList.new([_('Unavailable')]))
            self._reminder_row.set_sensitive(False)
            self.online_note.set_visible(False)
            return group
        self._load_calendars()
        return group

    def _load_calendars(self) -> None:
        def work() -> None:
            found, error = {}, ''
            try:
                for kind in (EVENTS, TASKS):
                    found[kind] = gnome_calendar.calendars(kind)
            except CalendarError as failure:
                error = str(failure)
            GLib.idle_add(self._calendars_found, found, error)

        threading.Thread(target=work, daemon=True).start()

    def _calendars_found(self, found: dict, error: str) -> bool:
        service = self.app.calendar
        for row, handler in self._calendar_handlers:
            row.disconnect(handler)
        self._calendar_handlers = []
        self._found_calendars = found
        for kind, row in self._calendar_rows.items():
            choices = [('', _('Do Not Copy'))]
            for calendar in found.get(kind, []):
                label = (f'{calendar.name} — {calendar.account}'
                         if calendar.account else
                         _('%s — This Computer') % calendar.name)
                choices.append((calendar.uid, label))
            current = service.target(kind)
            ids = [uid for uid, _label in choices]
            if current and current not in ids:
                choices.append((current, _('A Calendar That Is Gone')))
                ids.append(current)
            row.set_model(Gtk.StringList.new(
                [label for _uid, label in choices]))
            row.set_selected(ids.index(current) if current in ids else 0)
            row.set_sensitive(not error)
            self._calendar_handlers.append((row, row.connect(
                'notify::selected', lambda r, _p, k=kind, i=ids: (
                    service.set_target(k, i[r.get_selected()]),
                    self._show_appearance()))))
        if error:
            self.calendar_status.set_title(_('Error'))
            self.calendar_status.set_subtitle(error)
            self.calendar_status.set_visible(True)
        else:
            self._show_calendar()
        self._show_appearance()
        return GLib.SOURCE_REMOVE

    def _show_appearance(self) -> None:
        """The name and colour of the chosen calendar, and whether Carnet
        offers a calendar of its own."""
        service = self.app.calendar
        uid = service.target(EVENTS)
        shown = gnome_calendar.appearance(uid, EVENTS) if uid else None
        self.calendar_name.set_visible(shown is not None)
        self.color_row.set_visible(shown is not None)
        if shown is not None:
            self.calendar_name.set_text(shown[0])
            color = Gdk.RGBA()
            if shown[1] and color.parse(shown[1]):
                with self.calendar_color.handler_block(self._color_handler):
                    self.calendar_color.set_rgba(color)
        named = gnome_calendar.find(CARNET_CALENDAR, EVENTS)
        if (named is not None and named.uid == uid) or \
                (named is None and shown is not None):
            self.own_row.set_visible(False)     # one is chosen already
            return
        self.own_row.set_visible(True)
        self.own_row.set_title(
            _('Use the Calendar “%(name)s” of %(account)s')
            % {'name': named.name, 'account': named.account
               or _('This Computer')} if named is not None
            else _('Create a “Carnet” Calendar on This Computer'))

    def _own_calendar(self) -> None:
        """Use the calendar named Carnet, or create one here."""
        service = self.app.calendar
        try:
            named = {kind: gnome_calendar.find(CARNET_CALENDAR, kind)
                     for kind in (EVENTS, TASKS)}
            if named[EVENTS] is None:
                made = gnome_calendar.create(CARNET_CALENDAR,
                                             CARNET_COLOR)
                uids = made
            else:
                uids = {kind: found.uid if found else service.target(kind)
                        for kind, found in named.items()}
        except CalendarError as error:
            self.add_toast(Adw.Toast(title=str(error), timeout=0))
            return
        for kind, uid in uids.items():
            service.set_target(kind, uid)
        self._load_calendars()

    def _apply_appearance(self) -> None:
        service = self.app.calendar
        rgba = self.calendar_color.get_rgba()
        color = '#{:02x}{:02x}{:02x}'.format(
            *(round(c * 255) for c in (rgba.red, rgba.green, rgba.blue)))
        name = self.calendar_name.get_text().strip()
        try:
            for kind in (EVENTS, TASKS):
                uid = service.target(kind)
                if uid:
                    gnome_calendar.set_appearance(uid, kind, name, color)
        except CalendarError as error:
            self.add_toast(Adw.Toast(title=str(error), timeout=0))
            return
        self._load_calendars()

    def _show_calendar(self) -> None:
        service = self.app.calendar
        self.calendar_status.set_visible(
            bool(service.last_error or service.last_report))
        if service.last_error:
            self.calendar_status.set_title(_('Error'))
            self.calendar_status.set_subtitle(service.last_error)
            return
        created = sum(r.created for r in service.last_report.values())
        modified = sum(r.modified for r in service.last_report.values())
        removed = sum(r.removed for r in service.last_report.values())
        self.calendar_status.set_title(_('Last Copy'))
        self.calendar_status.set_subtitle(
            _('%(new)d added, %(changed)d changed, %(gone)d removed')
            % {'new': created, 'changed': modified, 'gone': removed})

    def _open_with_group(self) -> Adw.PreferencesGroup:
        """One application per kind of media (Media › Open)."""
        boxed = sandboxed()
        self._open_rows = []
        group = Adw.PreferencesGroup(
            title=_('Open Media With'),
            description=_(
                'Carnet runs in a sandbox (Flatpak) and cannot see the '
                'applications of this computer: “Ask Every Time” shows '
                'the system’s chooser, which can remember your choice.')
            if boxed else None)
        for kind in KINDS:
            default = default_application(kind)
            choices = [('', _('Default Application (%s)')
                        % default.get_name() if default and not boxed
                        else _('Default Application')),
                       (ASK, _('Ask Every Time'))]
            if not boxed:
                choices += [(info.get_id(), info.get_name())
                            for info in applications(kind)]
            current = self.db.get_setting(f'open_with_{kind}')
            ids = [value for value, _label in choices]
            if current and current not in ids:
                choices.append((current, current))   # uninstalled since
                ids.append(current)
            row = Adw.ComboRow(title=open_kind_title(kind),
                               use_markup=False,
                               model=Gtk.StringList.new(
                                   [label for _v, label in choices]))
            row.set_selected(ids.index(current) if current in ids else 0)
            row.connect('notify::selected', lambda r, _p, k=kind, i=ids: (
                self.db.set_setting(f'open_with_{k}', i[r.get_selected()])))
            group.add(row)
            self._open_rows.append(row)
        return group

    def _show_base(self) -> None:
        base = self.db.get_setting('default_media_base')
        self.base_row.set_subtitle(
            _('%s/<project title>') % base if base
            else _('None: chosen at the first import of each project'))

    def _set_base(self, folder: str) -> None:
        self.db.set_setting('default_media_base', folder)
        self._show_base()

    def _choose_base(self) -> None:
        dialog = Gtk.FileDialog(title=_('Media Folders Go In'))
        dialog.select_folder(self.get_root(), None, self._on_base_chosen)

    def _on_base_chosen(self, dialog, result) -> None:
        try:
            self._set_base(dialog.select_folder_finish(result).get_path())
        except GLib.Error:
            return

    def _on_template(self, row: Adw.EntryRow, kind: str) -> None:
        text = row.get_text().strip()
        try:
            check_template(text)
        except TemplateError as error:
            mark_invalid(row, True)
            self.add_toast(Adw.Toast(title=str(error)))
            return
        mark_invalid(row, False)
        self.db.set_setting(f'default_template_{kind}', text)

    def _on_currency(self, row) -> None:
        code = row.get_text().strip().upper()
        mark_invalid(row, not is_currency(code))
        if is_currency(code):
            self.db.set_setting('default_currency', code)

    # -- backup -----------------------------------------------------------

    def _backup_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('Backup'),
                                   icon_name='document-save-symbolic')
        group = Adw.PreferencesGroup(
            title=_('Automatic Backup'),
            description=_('A backup of every project (notes, budget, '
                          'agenda, files, media descriptions; not the photos '
                          'and videos themselves) written regularly into a '
                          'folder, ideally on another disk. Restore one with '
                          '“Import a Backup…” in the project list.'))
        self.backup_folder = Adw.EntryRow(title=_('Folder'),
                                          show_apply_button=True)
        self.backup_folder.set_text(self.db.get_setting('backup_folder'))
        self.backup_folder.connect('apply', lambda _r: self._apply_backup())
        browse = Gtk.Button(icon_name='folder-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Choose a Folder'))
        browse.connect('clicked', lambda _b: self._browse(
            _('Backup Folder'), self.backup_folder, self._apply_backup))
        self.backup_folder.add_suffix(browse)
        group.add(self.backup_folder)
        self.backup_auto = Adw.SwitchRow(
            title=_('Back Up Automatically'),
            subtitle=_('Checked when Carnet starts, every hour and when it '
                       'quits'))
        self.backup_auto.set_active(
            self.db.get_setting('backup_auto') == '1')
        self.backup_auto.connect('notify::active', self._on_backup_auto)
        group.add(self.backup_auto)
        self.backup_interval = Adw.ComboRow(
            title=_('How Often'),
            model=Gtk.StringList.new([_('Every day'), _('Every week')]))
        self.backup_interval.set_selected(
            1 if self.db.get_setting('backup_interval') == 'weekly' else 0)
        self.backup_interval.connect(
            'notify::selected', lambda *_a: self.db.set_setting(
                'backup_interval',
                'weekly' if self.backup_interval.get_selected() else
                'daily'))
        group.add(self.backup_interval)
        self.backup_keep = Adw.SpinRow.new_with_range(1, 100, 1)
        self.backup_keep.set_title(_('Backups Kept'))
        self.backup_keep.set_subtitle(_('The oldest are removed; backups '
                                        'you export yourself never are'))
        self.backup_keep.set_value(self.app.backups.keep)
        self.backup_keep.connect('notify::value', lambda *_a: (
            self.db.set_setting('backup_keep',
                                str(int(self.backup_keep.get_value())))))
        group.add(self.backup_keep)
        self.backup_status = Adw.ActionRow(title=_('Last Backup'),
                                           use_markup=False,
                                           css_classes=['property'])
        self.backup_spinner = Adw.Spinner(visible=False)
        self.backup_button = Gtk.Button(label=_('Back Up Now'),
                                        valign=Gtk.Align.CENTER)
        self.backup_button.connect('clicked',
                                   lambda _b: self.app.backups.run())
        self.backup_status.add_suffix(self.backup_spinner)
        self.backup_status.add_suffix(self.backup_button)
        group.add(self.backup_status)
        page.add(group)
        return page

    def _browse(self, title: str, row: Adw.EntryRow, apply) -> None:
        dialog = Gtk.FileDialog(title=title)
        current = row.get_text().strip()
        if current and Path(current).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(current))

        def chosen(source, result) -> None:
            try:
                row.set_text(source.select_folder_finish(result).get_path())
            except GLib.Error:
                return
            apply()
        dialog.select_folder(self.get_root(), None, chosen)

    def _apply_backup(self) -> None:
        folder = self.backup_folder.get_text().strip()
        if folder and not Path(folder).is_dir():
            mark_invalid(self.backup_folder, True)
            self.add_toast(Adw.Toast(title=_('This folder does not exist')))
            return
        mark_invalid(self.backup_folder, False)
        self.db.set_setting('backup_folder', folder)
        self.app.backups.start()
        self._show_backup()

    def _on_backup_auto(self, row: Adw.SwitchRow, _param) -> None:
        self.db.set_setting('backup_auto', '1' if row.get_active() else '0')
        self.app.backups.start()

    def _show_backup(self) -> None:
        service = self.app.backups
        folder = service.folder
        self.backup_auto.set_sensitive(bool(folder))
        self.backup_spinner.set_visible(service.running)
        self.backup_button.set_sensitive(bool(folder)
                                         and not service.running)
        last = last_auto_backup(folder) if folder else None
        if service.running:
            text = _('Backing up…')
        elif service.last_error:
            text = _('Failed: %s') % service.last_error
        elif last is not None:
            moment = datetime.fromtimestamp(last.stat().st_mtime)
            text = f'{format_date(moment.date())}, {moment:%H:%M} · ' \
                f'{GLib.format_size(last.stat().st_size)}'
        else:
            text = _('Never')
        self.backup_status.set_subtitle(text)

    def _open_folder(self, folder: Path) -> None:
        Gtk.FileLauncher.new(Gio.File.new_for_path(str(folder))).launch(
            self.get_root(), None, None)

    # -- privacy ----------------------------------------------------------

    def _privacy_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('Privacy'),
                                   icon_name='system-lock-screen-symbolic')
        group = Adw.PreferencesGroup(
            title=_('Password'),
            description=_('Carnet asks for it when it starts, and hides its '
                          'windows when it locks (Ctrl+L, after a while '
                          'without use, or with the screen).'))
        self.lock_row = Adw.SwitchRow(title=_('Lock Carnet With a Password'))
        self.lock_row.set_active(self.app.guard.enabled)
        self.lock_row.connect('notify::active', self._on_lock_switch)
        group.add(self.lock_row)
        self.change_row = Adw.ButtonRow(title=_('Change the Password…'))
        self.change_row.connect('activated', lambda _r: self._password())
        group.add(self.change_row)
        labels = [_('Never') if minutes == 0 else
                  ngettext('After %d minute', 'After %d minutes', minutes)
                  % minutes for minutes in DELAYS]
        self.after_row = Adw.ComboRow(title=_('Lock When Not Used'),
                                      model=Gtk.StringList.new(labels))
        current = self.db.get_setting('lock_after', '0')
        self.after_row.set_selected(
            DELAYS.index(int(current)) if current.isdigit()
            and int(current) in DELAYS else 0)
        self.after_row.connect('notify::selected', lambda *_a: (
            self.db.set_setting('lock_after', str(DELAYS[
                self.after_row.get_selected()]))))
        group.add(self.after_row)
        self.screen_row = Adw.SwitchRow(
            title=_('Lock With the Screen'),
            subtitle=_('When the computer’s screen locks'))
        self.screen_row.set_active(
            self.db.get_setting('lock_with_screen', '1') == '1')
        self.screen_row.connect('notify::active', lambda r, _p: (
            self.db.set_setting('lock_with_screen',
                                '1' if r.get_active() else '0')))
        group.add(self.screen_row)
        page.add(group)
        tiles = Adw.SwitchRow(
            title=_('Load Map Tiles From the Internet'),
            subtitle=_('From OpenStreetMap: their servers see which areas '
                       'you look at. Off, the map shows only your photos, '
                       'pins and tracks.'))
        tiles.set_active(self.db.get_setting('map_tiles', '1') == '1')
        tiles.connect('notify::active', lambda r, _p: (
            self.db.set_setting('map_tiles', '1' if r.get_active()
                                else '0'), self._refresh_maps()))
        map_group = Adw.PreferencesGroup(title=_('Map'))
        map_group.add(tiles)
        page.add(map_group)
        page.add(Adw.PreferencesGroup(
            title=_('What a Password Does Not Do'),
            description=_(
                'The password keeps people who use this computer out of '
                'Carnet, but the data on the disk is not encrypted: anyone '
                'who takes the disk can read it, and so can other programs '
                'of your account. To protect your sources if the laptop is '
                'lost, stolen or seized, encrypt the whole disk (Debian '
                'offers it when installing: “encrypted LVM”), switch the '
                'computer off at borders and checkpoints, and keep the '
                'backup and media disks encrypted too (Disks › Format › '
                'Password protect volume).')))
        self._show_lock()
        return page

    def _refresh_maps(self) -> None:
        for window in self.app.get_windows():
            if hasattr(window, 'map') and hasattr(window.map, 'refresh'):
                window.map.refresh()

    def _show_lock(self) -> None:
        enabled = self.app.guard.enabled
        self.change_row.set_visible(enabled)
        self.after_row.set_sensitive(enabled)
        self.screen_row.set_sensitive(enabled)

    def _on_lock_switch(self, row: Adw.SwitchRow, _param) -> None:
        if row.get_active() == self.app.guard.enabled:
            return
        current = self.db.get_setting('lock_hash')
        dialog = PasswordDialog(current, self._password_set,
                                remove=bool(current))
        dialog.connect('closed', lambda _d: (
            row.set_active(self.app.guard.enabled), self._show_lock()))
        dialog.present(self)

    def _password(self) -> None:
        PasswordDialog(self.db.get_setting('lock_hash'),
                       self._password_set).present(self)

    def _password_set(self, value: str) -> None:
        self.db.set_setting('lock_hash', value)
        self.add_toast(Adw.Toast(
            title=_('Carnet now asks for its password') if value
            else _('Carnet no longer asks for a password')))
        self._show_lock()

    # -- synchronisation --------------------------------------------------

    def _sync_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('Synchronisation'),
                                   icon_name='mail-send-receive-symbolic')

        intro = Adw.PreferencesGroup(description=_(
            'Work on the same reportages from several computers: a laptop '
            'in the field, a desktop back home. Carnet writes what changes '
            'into a shared folder that a tool such as Syncthing copies '
            'between them, and merges what the others wrote. Every '
            'computer can edit everything; when the same note is changed '
            'on two of them, both versions are kept.'))
        page.add(intro)

        machine = Adw.PreferencesGroup(title=_('This Computer'))
        self.name_row = Adw.EntryRow(title=_('Name Shown to the Others'))
        self.name_row.set_text(device_name(self.db))
        self.name_row.connect('apply', lambda _row: self._save_name())
        self.name_row.set_show_apply_button(True)
        reset = Gtk.Button(icon_name='edit-undo-symbolic',
                           valign=Gtk.Align.CENTER, css_classes=['flat'],
                           tooltip_text=_('Use the Computer’s Name (%s)')
                           % host_name())
        reset.connect('clicked', lambda _b: self._reset_name())
        self.name_row.add_suffix(reset)
        machine.add(self.name_row)
        page.add(machine)

        shared = Adw.PreferencesGroup(title=_('Shared Folder'))
        self.folder_row = Adw.EntryRow(title=_('Folder'),
                                       show_apply_button=True)
        self.folder_row.set_text(sync_folder(self.db))
        self.folder_row.connect('apply', lambda _r: self._apply_folder())
        browse = Gtk.Button(icon_name='folder-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Choose a Folder'))
        browse.connect('clicked', lambda _b: self._browse(
            _('Shared Folder'), self.folder_row, self._apply_folder))
        self.folder_row.add_suffix(browse)
        shared.add(self.folder_row)
        self.auto_row = Adw.SwitchRow(
            title=_('Synchronise Automatically'),
            subtitle=_('When Carnet starts, every minute, and when it '
                       'quits'))
        self.auto_row.set_active(self.db.get_setting('sync_auto') == '1')
        self.auto_row.connect('notify::active', self._on_auto)
        shared.add(self.auto_row)
        self.thumbs_row = Adw.SwitchRow(
            title=_('Share the Thumbnails'),
            subtitle=_('The other computers show the media imported here '
                       'before they are linked (about 50 KB each)'))
        self.thumbs_row.set_active(
            self.db.get_setting('sync_thumbnails') == '1')
        self.thumbs_row.connect('notify::active', lambda row, _p: (
            self.db.set_setting('sync_thumbnails',
                                '1' if row.get_active() else '0')))
        shared.add(self.thumbs_row)
        self.status_row = Adw.ActionRow(title=_('Last Synchronisation'),
                                        use_markup=False,
                                        css_classes=['property'])
        self.spinner = Adw.Spinner(visible=False)
        self.sync_button = Gtk.Button(label=_('Synchronise Now'),
                                      valign=Gtk.Align.CENTER)
        self.sync_button.connect('clicked', lambda _b: self.app.sync.run())
        self.status_row.add_suffix(self.spinner)
        self.status_row.add_suffix(self.sync_button)
        shared.add(self.status_row)
        page.add(shared)

        self.devices = Adw.PreferencesGroup(title=_('Other Computers'))
        page.add(self.devices)
        self._device_rows: list[Gtk.Widget] = []

        guide = Adw.PreferencesGroup(
            title=_('Setting Up Syncthing'),
            description=_('Syncthing copies a folder between your computers, '
                          'directly, over the local network or the '
                          'internet, without any account or cloud. Do this '
                          'once on each computer.'))
        self.syncthing_row = Adw.ActionRow(
            title=_('Syncthing on This Computer'), use_markup=False,
            subtitle=_('Looking for it…'))
        self.open_syncthing = Gtk.Button(label=_('Open Syncthing'),
                                         valign=Gtk.Align.CENTER,
                                         visible=False)
        self.open_syncthing.connect(
            'clicked', lambda _b: _launch(self, SYNCTHING_URL))
        self.get_syncthing = Gtk.Button(label=_('Get Syncthing'),
                                        valign=Gtk.Align.CENTER,
                                        visible=False)
        self.get_syncthing.connect(
            'clicked', lambda _b: _launch(self, SYNCTHINGY))
        self.syncthing_row.add_suffix(self.open_syncthing)
        self.syncthing_row.add_suffix(self.get_syncthing)
        guide.add(self.syncthing_row)
        steps = (
            (_('Install Syncthing'),
             _('On each computer. On GNOME, the simplest is SyncThingy from '
               'Flathub, which keeps Syncthing running in the background. '
               'On Debian: sudo apt install syncthing, then start it with '
               'systemctl --user enable --now syncthing.')),
            (_('Introduce the computers to each other'),
             _('Open Syncthing (it opens in a web browser, at '
               '127.0.0.1:8384). On one computer, Actions › Show ID gives '
               'its identity; on the other, Add Remote Device and paste '
               'it. Accept the request on the first one.')),
            (_('Share a folder'),
             _('Create an empty folder, for example “Carnet-Sync” in your '
               'home folder, then in Syncthing Add Folder with that path '
               'and, in its Sharing tab, tick the other computer. Accept '
               'it on the other computer, at the place you prefer.')),
            (_('Choose it in Carnet'),
             _('Above, on each computer, choose that folder and switch on '
               'automatic synchronisation. That is all.')),
        )
        for number, (title, text) in enumerate(steps, start=1):
            row = Adw.ExpanderRow(title=f'{number}. {title}',
                                  use_markup=False)
            row.add_row(Gtk.Label(label=text, wrap=True, xalign=0,
                                  selectable=True, margin_top=12,
                                  margin_bottom=12, margin_start=12,
                                  margin_end=12))
            guide.add(row)
        page.add(guide)

        notes = Adw.PreferencesGroup(
            title=_('Good to Know'),
            description=_(
                'Never share Carnet’s own data folder: only the folder '
                'chosen above. Photos and videos are not copied by Carnet: '
                'their descriptions, tags and people are, and each '
                'computer links them to where it keeps them (Media › Link '
                'Media…), for instance a NAS. The computers do not need to '
                'be on at the same time: each one picks up what changed '
                'the next time it synchronises.'))
        page.add(notes)
        get = Adw.ActionRow(title=_('Syncthing Website'), activatable=True)
        get.add_suffix(Gtk.Image(icon_name='adw-external-link-symbolic'))
        get.connect('activated',
                    lambda _r: _launch(self, SYNCTHING_DOWNLOAD))
        notes.add(get)
        return page

    def _save_name(self) -> None:
        name = self.name_row.get_text().strip()
        if name and name != device_name(self.db):
            self.db.set_setting('device_name', name)

    def _reset_name(self) -> None:
        self.db.set_setting('device_name', '')
        self.name_row.set_text(host_name())

    def _apply_folder(self) -> None:
        folder = self.folder_row.get_text().strip()
        if folder:
            folder = str(Path(folder).expanduser())
            try:
                check_folder(folder, self.db)
            except SyncError as error:
                mark_invalid(self.folder_row, True)
                self.add_toast(Adw.Toast(title=str(error)))
                return
        mark_invalid(self.folder_row, False)
        self.folder_row.set_text(folder)
        self.db.set_setting('sync_folder', folder)
        self._show_status()
        self.app.sync.start()
        if folder:
            self.app.sync.run()

    def _on_auto(self, row: Adw.SwitchRow, _param) -> None:
        self.app.sync.set_automatic(row.get_active())

    def _show_status(self) -> None:
        folder = sync_folder(self.db)
        self.auto_row.set_sensitive(bool(folder))
        service = self.app.sync
        self.spinner.set_visible(service.running)
        self.sync_button.set_sensitive(bool(folder) and not service.running)
        last = self.db.get_setting('last_sync')
        if service.running:
            text = _('Synchronising…')
        elif service.last_error:
            text = _('Failed: %s') % service.last_error
        elif last:
            text = when_text(last)
            report = service.last_report
            if report is not None and report.conflicts:
                text += ' · ' + _('%d conflict copies of notes made') \
                    % report.conflicts
            if report is not None and report.waiting:
                text += ' · ' + _('some files have not arrived yet')
        else:
            text = _('Never')
        self.status_row.set_subtitle(text)
        if service.last_error:
            self.status_row.add_css_class('error')
        else:
            self.status_row.remove_css_class('error')
        self._show_devices(folder)

    def _show_devices(self, folder: str) -> None:
        for row in self._device_rows:
            self.devices.remove(row)
        self._device_rows = []
        devices = list_devices(folder, device_id(self.db)) if folder else []
        if not devices:
            row = Adw.ActionRow(
                title=_('None yet'), use_markup=False,
                subtitle=_('They appear once they synchronised with the '
                           'shared folder'))
            self.devices.add(row)
            self._device_rows.append(row)
        for device in devices:
            row = Adw.ActionRow(
                title=device.name, use_markup=False,
                subtitle=_('Last change sent: %s')
                % (when_text(device.written_at) or '—'))
            row.add_prefix(Gtk.Image(icon_name='computer-symbolic'))
            self.devices.add(row)
            self._device_rows.append(row)

    def _detect_syncthing(self) -> None:
        def work() -> None:
            try:
                with socket.create_connection(SYNCTHING_ADDRESS,
                                              timeout=0.5):
                    found = True
            except OSError:
                found = False
            GLib.idle_add(self._syncthing_found, found)
        threading.Thread(target=work, daemon=True).start()

    def _syncthing_found(self, found: bool) -> bool:
        self.syncthing_row.set_subtitle(
            _('Running: its settings open in your web browser') if found
            else _('Not detected (not installed, or not running)'))
        self.open_syncthing.set_visible(found)
        self.get_syncthing.set_visible(not found)
        return GLib.SOURCE_REMOVE
