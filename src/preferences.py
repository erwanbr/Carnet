# preferences.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The preferences dialog: where the data is, and synchronisation."""

from __future__ import annotations

import shutil
import threading
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from .budget import DEFAULT_CURRENCY
from .budget_page import CurrencyRow
from .cloud_prefs import CloudPrefs
from . import gnome_calendar
from .gnome_calendar import EVENTS, TASKS, CalendarError
from . import (caption_suggest, credentials, faces, geonames, locator_map,
               meaning, provenance, speakers, transcription, translation)
from .transcript_window import language_name
from .dates import format_date
from .db import AUDIO, PHOTO, VIDEO, Media
from .delivery import (CAPTION_ALONE, DATELINE, SCENE_FIRST, caption_template,
                       caption_text, credit_line, unknown_fields)
from .documents_ui import PersonalDocumentsGroup
from .media import (TemplateError, author_name, base_directory,
                    first_author,
                    caption_codes, set_caption_codes,
                    check_template, default_kind_root, project_slug,
                    template_default)
from .lock_window import DELAYS, PasswordDialog
from .opening import (ASK, KINDS, applications, default_application,
                      other_applications)
from .xmp import ADOBE, BOTH, DARKTABLE, split_place
from .opening import kind_title as open_kind_title
from .widgets import (FolderRow, kind_folder_title, mark_invalid,
                      section_separators, sectioned_model, template_preview)

CARNET_CALENDAR = 'Carnet'
CARNET_COLOR = '#c64600'


def _line() -> Adw.PreferencesGroup:
    """A line between groups of a page that have little in common."""
    group = Adw.PreferencesGroup()
    group.add(Gtk.Separator(margin_top=6, margin_bottom=6))
    return group


class PreferencesDialog(Adw.PreferencesDialog):
    """General (data folder) and Synchronisation pages."""

    def __init__(self, app, **kwargs):
        super().__init__(search_enabled=False, **kwargs)
        self.app = app
        self.db = app.db
        self.add(self._general_page())
        self.add(self._author_page())
        self.add(self._transcription_page())
        self.privacy_page_widget = self._privacy_page()
        self.add(self.privacy_page_widget)
        # The reporter's own safety: documents (more to come).
        safety = Adw.PreferencesPage(title=_('Safety'),
                                     icon_name='security-high-symbolic')
        safety.add(PersonalDocumentsGroup(self))
        self.add(safety)
        # Copies on a server, mirror of the media, and synchronisation
        # between computers: one page.
        self.cloud_prefs = CloudPrefs(self)
        cloud_page = self.cloud_prefs.page()
        self.add(cloud_page)
        self.sync_page_widget = cloud_page
        self._handlers = [
            (app.sync, app.sync.connect(
                'started', lambda *_a: self.cloud_prefs.show_status())),
            (app.sync, app.sync.connect(
                'finished', lambda *_a: self.cloud_prefs.show_status())),
            (app.calendar, app.calendar.connect(
                'finished', lambda *_a: self._show_calendar())),
            (app.transcriber, app.transcriber.connect(
                'download', lambda *_a: self._show_models())),
        ]
        self.cloud_prefs.follow()
        self.connect('closed', self._on_closed)
        self.connect('destroy', lambda _d: self._let_go())

    def _let_go(self) -> None:
        """No handler of a service left pointing at this dialog (once:
        closed, then destroyed)."""
        for service, handler in self._handlers:
            service.disconnect(handler)
        self._handlers = []
        self.cloud_prefs.unfollow()

    def _on_closed(self, _dialog) -> None:
        self._let_go()
        self.cloud_prefs.save_name()
        for row, key in ((self.author_row, 'author_name'),
                         (self.rights_row, 'copyright'),
                         (self.agency_row, 'agency_name')):
            self.db.set_setting(key, row.get_text().strip())
        self._keep_template()

    # -- general ----------------------------------------------------------

    def _general_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('General'),
                                   icon_name='preferences-system-symbolic')
        defaults = Adw.PreferencesGroup(
            title=_('Media'),
            description=_('Where they are sorted when imported, for every '
                          'project. Media already imported stay where they '
                          'are.'))
        self.base_row = Adw.ActionRow(
            title=_('Base directory'), use_markup=False,
            activatable=True, subtitle_selectable=True)
        self.base_row.add_suffix(Gtk.Image(icon_name='folder-open-symbolic'))
        self.base_row.connect('activated', lambda _row: self._choose_base())
        defaults.add(self.base_row)
        self._show_base()
        page.add(defaults)
        # Apart from the Base Directory: where each kind goes.
        defaults = Adw.PreferencesGroup()
        self.default_templates = {}
        for kind, title in ((PHOTO, _('Photos go to')),
                            (VIDEO, _('Videos go to')),
                            (AUDIO, _('Sounds go to'))):
            # A folder of its own (a photo library…), else the project's.
            row = Adw.EntryRow(title=title, show_apply_button=True)
            folder = FolderRow(
                kind_folder_title(kind), default_kind_root(self.db, kind),
                _("In the project's folder"),
                lambda path, k=kind, r=row: (self.db.set_setting(
                    f'default_folder_{k}', path), r.emit('changed')))
            defaults.add(folder)
            row.set_text(template_default(self.db, kind))
            row.connect('apply', self._on_template, kind)
            defaults.add(row)
            self.default_templates[kind] = row
            template_preview(row, kind, lambda: (_('Reportage'), None),
                             lambda f=folder: f.path or str(
                                 Path(base_directory(self.db))
                                 / project_slug(_('Reportage'))))
        page.add(defaults)
        # Where the RAW editors export: next to where the media go, apart.
        developed = Adw.PreferencesGroup()
        developed.add(self._developed_row())
        page.add(developed)
        page.add(self._watch_group())

        budget = Adw.PreferencesGroup(title=_('Budget'))
        self.default_currency = CurrencyRow(
            _('Currency of new projects'),
            self.db.get_setting('default_currency') or DEFAULT_CURRENCY)
        self.default_currency.connect('notify::selected', self._on_currency)
        budget.add(self.default_currency)
        page.add(budget)

        page.add(self._open_with_group())
        page.add(self._calendar_group())
        return page

    def _author_page(self) -> Adw.PreferencesPage:
        """Who signs the photos, and what goes into the files."""
        page = Adw.PreferencesPage(title=_('Metadata'),
                                   icon_name='avatar-default-symbolic')
        author = Adw.PreferencesGroup(title=_('Author'))
        self.author_row = Adw.EntryRow(title=_('Author'),
                                       show_apply_button=True)
        self.author_row.set_text(first_author(self.db))
        self.author_row.connect('apply', lambda r: self.db.set_setting(
            'author_name', r.get_text().strip()))
        author.add(self.author_row)
        self.rights_row = Adw.EntryRow(title=_('Copyright notice'),
                                       show_apply_button=True)
        self.rights_row.set_text(self.db.get_setting('copyright'))
        self.rights_row.connect('apply', lambda r: self.db.set_setting(
            'copyright', r.get_text().strip()))
        author.add(self.rights_row)
        self.agency_row = Adw.EntryRow(
            title=_('Agency or collective (credit line: author / agency)'),
            show_apply_button=True)
        self.agency_row.set_text(self.db.get_setting('agency_name'))
        self.agency_row.connect('apply', lambda r: self.db.set_setting(
            'agency_name', r.get_text().strip()))
        author.add(self.agency_row)
        page.add(author)
        files = Adw.PreferencesGroup(
            title=_('IPTC/XMP'),
            description=_('Photos only. RAW files are never modified: '
                          'their metadata go into a small XMP file beside '
                          'them. Videos and sounds keep theirs in Carnet.'))
        for key, title, subtitle, default in (
                ('write_metadata_auto', _('Write it with the media'),
                 _('As soon as you change a caption, tags, place, people '
                   'or a rating'), '1'),
                ('write_inside', _('Inside JPEG files'),
                 _('As agencies expect. Off: in an XMP file beside the '
                   'JPEG, which stays as it was'), '1')):
            row = Adw.SwitchRow(title=title, subtitle=subtitle)
            row.set_active(self.db.get_setting(key, default) == '1')
            row.connect('notify::active', lambda r, _p, k=key: (
                self.db.set_setting(k, '1' if r.get_active() else '0')))
            files.add(row)
        styles = (BOTH, ADOBE, DARKTABLE)
        style_row = Adw.ComboRow(
            title=_('XMP files'),
            subtitle=_('Each program uses its own format'),
            # Lightroom and RapidRAW read DSC_0042.xmp, darktable
            # DSC_0042.NEF.xmp.
            model=sectioned_model([[_('Both')], [_('Lightroom style'),
                                                 _('darktable style')]]),
            header_factory=section_separators())
        current = self.db.get_setting('sidecar_style', BOTH)
        style_row.set_selected(styles.index(current) if current in styles
                               else 0)
        style_row.connect('notify::selected', lambda r, _p: (
            self.db.set_setting('sidecar_style', styles[r.get_selected()])))
        files.add(style_row)
        page.add(files)
        page.add(self._places_group())
        page.add(_line())
        page.add(self._captions_group())
        page.add(_line())
        page.add(self._credentials_group())
        return page

    def _places_group(self) -> Adw.PreferencesGroup:
        """The town and country of the located media, from GeoNames."""
        group = Adw.PreferencesGroup(
            title=_('Places'),
            description=_('The town and country of each located photo, '
                          'video or sound, found on this computer in '
                          'GeoNames’ list of places (downloaded in AI '
                          'models): an empty Place is filled, and written '
                          'into the files. Positions never leave the '
                          'computer.'))
        switch = Adw.SwitchRow(title=_('Name the places from the GPS'))
        switch.set_active(self.db.get_setting('places_from_gps', '1')
                          == '1')
        switch.connect('notify::active', lambda r, _p: self.db.set_setting(
            'places_from_gps', '1' if r.get_active() else '0'))
        group.add(switch)
        return group

    def _places_data_group(self) -> Adw.PreferencesGroup:
        """GeoNames and Natural Earth, kept with the models."""
        group = Adw.PreferencesGroup(
            title=_('Places and maps'))
        group.add(self._download_row(
            'GeoNames', geonames.SIZE,
            lambda folder: geonames.path_of(folder)
            if geonames.available(folder) else None,
            geonames.download, geonames.GeoNamesError,
            lambda folder: geonames.path_of(folder).unlink(
                missing_ok=True)))
        group.add(self._download_row(
            _('Map data (Natural Earth)'), locator_map.SIZE,
            lambda folder: locator_map.folder_of(folder)
            if locator_map.available(folder) else None,
            locator_map.download, locator_map.MapDataError,
            lambda folder: shutil.rmtree(locator_map.folder_of(folder),
                                         ignore_errors=True)))
        return group

    def _download_row(self, title: str, size: int, where, download,
                      failure: type[Exception], remove) -> Adw.ActionRow:
        """A row downloading data into the folder of the AI models:
        `where(folder)` is its path once there (else None),
        `download(folder, progress, stop)`, `remove(folder)`."""
        # Its subtitle may be an error message: shown as it is.
        row = Adw.ActionRow(title=title, use_markup=False, subtitle_lines=3)
        bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=120,
                              visible=False)
        button = Gtk.Button(valign=Gtk.Align.CENTER)
        row.add_suffix(bar)
        row.add_suffix(button)
        state: dict[str, threading.Event | None] = {'stop': None}

        def show(error: str = '') -> None:
            folder = self.app.transcriber.models_folder
            going = state['stop'] is not None
            bar.set_visible(going)
            path = where(folder)
            if going:
                row.set_subtitle(_('Downloading…'))
                button.set_label(_('Stop'))
            elif path is not None:
                row.set_subtitle(str(path))
                button.set_label(_('Remove'))
            else:
                row.set_subtitle(error or _('Not downloaded'))
                button.set_label(_('Download (%s)')
                                 % GLib.format_size(size))

        def clicked(_button: Gtk.Button) -> None:
            folder = self.app.transcriber.models_folder
            if state['stop'] is not None:
                state['stop'].set()
                return
            if where(folder) is not None:
                remove(folder)
                show()
                return
            stop = state['stop'] = threading.Event()

            def moved(done: int, total: int) -> None:
                GLib.idle_add(bar.set_fraction, done / total if total else 0)

            def work() -> None:
                error = ''
                try:
                    download(folder, moved, stop)
                except failure as problem:
                    error = str(problem)
                except Exception as problem:  # noqa: BLE001 - always say
                    error = f'{type(problem).__name__}: {problem}'
                GLib.idle_add(finished, error)

            def finished(error: str) -> bool:
                state['stop'] = None
                show(error)
                return GLib.SOURCE_REMOVE

            threading.Thread(target=work, daemon=True).start()
            show()

        button.connect('clicked', clicked)
        show()

        def start() -> None:
            if state['stop'] is None and \
                    where(self.app.transcriber.models_folder) is None:
                clicked(button)

        def finished_too(*_args) -> None:
            self._show_everything()

        button.connect_after('clicked', finished_too)
        if not hasattr(self, '_data_downloads'):
            self._data_downloads = []
        self._data_downloads.append((
            size, lambda: state['stop'] is None and where(
                self.app.transcriber.models_folder) is None, start))
        return row

    def _credentials_group(self) -> Adw.PreferencesGroup:
        """c2patool, to check the content credentials of the media."""
        group = Adw.PreferencesGroup(
            title=_('Content credentials'),
            description=_('Recent cameras and programs sign what they make '
                          '(C2PA). Carnet shows who signed a photo and '
                          'whether it changed since, with c2patool (Content '
                          'Authenticity Initiative, on GitHub), downloaded '
                          'once into the folder of the models.'))
        self.c2pa_row = Adw.ActionRow(title='c2patool', subtitle_lines=3)
        self.c2pa_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                        width_request=120, visible=False)
        self.c2pa_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.c2pa_button.connect('clicked', lambda _b: self._on_c2pa())
        self.c2pa_row.add_suffix(self.c2pa_bar)
        self.c2pa_row.add_suffix(self.c2pa_button)
        group.add(self.c2pa_row)
        # One's certificate, to sign the delivered photos.
        self.cert_row = Adw.ActionRow(title=_('Signing certificate'),
                                      subtitle_lines=3)
        for label, action in ((_('Create…'), self._create_certificate),
                              (_('Import…'), self._import_certificate),
                              (_('Export…'), self._export_certificate),
                              (_('Remove'), self._forget_certificate)):
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.connect('clicked', lambda _b, a=action: a())
            self.cert_row.add_suffix(button)
            setattr(self, f'_cert_{action.__name__}', button)
        group.add(self.cert_row)
        self.sign_row = Adw.SwitchRow(
            title=_('Sign the delivered photos'),
            subtitle=_('With your certificate, the RAW as their origin: '
                       'its own credentials (the camera\'s) come along'))
        self.sign_row.set_active(self.db.get_setting('c2pa_sign') == '1')
        self.sign_row.connect('notify::active', lambda r, _p: (
            self.db.set_setting('c2pa_sign',
                                '1' if r.get_active() else '0')))
        group.add(self.sign_row)
        # Asks the network at each photo: only when wanted.
        self.stamp_row = Adw.SwitchRow(
            title=_('Date the signatures'),
            subtitle=_('An authority (DigiCert) certifies when each photo '
                       'was signed, which stays provable after the '
                       'certificate expires. It receives a fingerprint of '
                       'the signature, never the photo; needs a connection'))
        self.stamp_row.set_active(self.db.get_setting('c2pa_stamp') == '1')
        self.stamp_row.connect('notify::active', lambda r, _p: (
            self.db.set_setting('c2pa_stamp',
                                '1' if r.get_active() else '0')))
        group.add(self.stamp_row)
        self._show_c2pa()
        self._show_certificate()
        return group

    def _show_certificate(self) -> None:
        found = provenance.identity(self.app.transcriber.data_dir)
        if found is None:
            self.cert_row.set_subtitle(_('None: create one (shown as not '
                                         'in a trust list) or import the '
                                         'one of an authority'))
        else:
            self.cert_row.set_subtitle(_('%(name)s, until %(date)s') % {
                'name': found.name or '?', 'date': found.expires or '?'})
        self._cert__forget_certificate.set_visible(found is not None)
        self._cert__export_certificate.set_visible(found is not None)
        self._cert__export_certificate.set_tooltip_text(
            _('The public certificate, for whoever checks your photos; '
              'your key stays here'))
        self._cert__create_certificate.set_visible(found is None)
        self._cert__import_certificate.set_visible(found is None)
        self.sign_row.set_sensitive(found is not None)
        self.stamp_row.set_sensitive(found is not None)

    def _create_certificate(self) -> None:
        dialog = Adw.AlertDialog(
            heading=_('Create a signing certificate'),
            body=_('Carnet makes a root of your own and a certificate '
                   'under it, valid three years, kept on this computer '
                   'only. Verifiers show the chain intact, the signer as '
                   'not in a trust list.'))
        name = Adw.EntryRow(title=_('Name on the certificate'))
        name.set_text(author_name(self.db))
        box = Adw.PreferencesGroup()
        box.add(name)
        dialog.set_extra_child(box)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('create', _('Create'))
        dialog.set_response_appearance('create',
                                       Adw.ResponseAppearance.SUGGESTED)

        def answered(_dialog, response: str) -> None:
            if response != 'create':
                return
            try:
                provenance.make_certificate(self.app.transcriber.data_dir,
                                            name.get_text())
            except (provenance.SigningError, OSError) as error:
                self.add_toast(Adw.Toast(title=str(error)))
            self._show_certificate()
        dialog.connect('response', answered)
        dialog.present(self)

    def _import_certificate(self) -> None:
        files = Gtk.FileFilter(name=_('Certificates and keys (P12, PEM)'))
        for pattern in ('*.p12', '*.pfx', '*.pem', '*.crt', '*.key',
                        '*.cer'):
            files.add_pattern(pattern)
        dialog = Gtk.FileDialog(title=_('The certificate and its private '
                                        'key'), default_filter=files)

        def chosen(source, result) -> None:
            try:
                picked = source.open_multiple_finish(result)
                found = [Path(f.get_path()).read_bytes() for f in picked]
            except GLib.Error:
                return
            except OSError as error:
                self.add_toast(Adw.Toast(title=str(error)))
                return
            self._keep_certificate(found)
        dialog.open_multiple(self.get_root(), None, chosen)

    def _keep_certificate(self, files: list[bytes],
                          password: str = '') -> None:
        try:
            provenance.import_certificate(self.app.transcriber.data_dir,
                                          files, password)
        except provenance.PasswordNeeded:
            self._ask_certificate_password(files, bool(password))
        except (provenance.SigningError, OSError) as error:
            self.add_toast(Adw.Toast(title=str(error)))
        self._show_certificate()

    def _ask_certificate_password(self, files: list[bytes],
                                  again: bool) -> None:
        dialog = Adw.AlertDialog(
            heading=_('Password of the certificate'),
            body=_('This is not the password of this file.') if again else
            _('The one chosen when it was made or given with it. Carnet '
              'does not keep it.'))
        entry = Adw.PasswordEntryRow(title=_('Password'),
                                     activates_default=True)
        box = Adw.PreferencesGroup()
        box.add(entry)
        dialog.set_extra_child(box)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('open', _('Import'))
        dialog.set_response_appearance('open',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('open')
        dialog.connect('response', lambda _d, response: (
            self._keep_certificate(files, entry.get_text())
            if response == 'open' and entry.get_text() else None))
        dialog.present(self)

    def _export_certificate(self) -> None:
        """The public side only, for whoever checks the signatures."""
        found = provenance.identity(self.app.transcriber.data_dir)
        if found is None:
            return
        name = ''.join(c if c.isalnum() else '-' for c in found.name)
        dialog = Gtk.FileDialog(
            title=_('Export the public certificate'),
            initial_name=f'{name or "carnet"}-c2pa.pem')

        def chosen(source, result) -> None:
            try:
                target = source.save_finish(result)
                Path(target.get_path()).write_bytes(
                    provenance.public_certificate(found))
            except GLib.Error:
                return
            except (OSError, ValueError) as error:
                self.add_toast(Adw.Toast(title=str(error)))
                return
            self.add_toast(Adw.Toast(
                title=_('Public certificate exported, without the key')))
        dialog.save(self.get_root(), None, chosen)

    def _forget_certificate(self) -> None:
        """Asked first: its key is nowhere else."""
        dialog = Adw.AlertDialog(
            heading=_('Remove the signing certificate?'),
            body=_('Its key is erased from this computer and cannot be '
                   'made again. The photos already signed stay valid; the '
                   'next ones would carry another certificate.'))
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('remove', _('Remove'))
        dialog.set_response_appearance('remove',
                                       Adw.ResponseAppearance.DESTRUCTIVE)

        def answered(_dialog, response: str) -> None:
            if response != 'remove':
                return
            provenance.forget(self.app.transcriber.data_dir)
            self.db.set_setting('c2pa_sign', '0')
            self.sign_row.set_active(False)
            self._show_certificate()
        dialog.connect('response', answered)
        dialog.present(self)

    def _show_c2pa(self) -> None:
        if not hasattr(self, 'c2pa_row'):
            return
        service = self.app.transcriber
        folder = service.models_folder
        model = credentials.tool_model()
        found = credentials.program(folder)
        state = service.downloads.get(model.name) if model else None
        self.c2pa_bar.set_visible(state is not None)
        if state is not None:
            self.c2pa_bar.set_fraction(state[0])
            self.c2pa_row.set_subtitle(_('Downloading…'))
            self.c2pa_button.set_label(_('Stop'))
        elif found is not None:
            self.c2pa_row.set_subtitle(str(found))
            self.c2pa_button.set_label(_('Remove'))
        elif model is not None:
            self.c2pa_row.set_subtitle(_('Not downloaded'))
            self.c2pa_button.set_label(_('Download (%s)')
                                       % GLib.format_size(model.size))
        else:
            self.c2pa_row.set_subtitle(_('Not published for this '
                                         'computer: install c2patool'))
        self.c2pa_button.set_visible(
            state is not None or model is not None and (
                found is None or str(found).startswith(str(folder))))

    def _on_c2pa(self) -> None:
        service = self.app.transcriber
        folder = service.models_folder
        model = credentials.tool_model()
        state = service.downloads.get(model.name) if model else None
        if state is not None:
            state[1].set()
        elif credentials.program(folder) is not None:
            shutil.rmtree(folder / credentials.FOLDER, ignore_errors=True)
        elif model is not None:
            service.download(model)
        self._show_c2pa()

    def _captions_group(self) -> Adw.PreferencesGroup:
        """How delivered photos are captioned, and caption shortcuts."""
        group = Adw.PreferencesGroup(
            title=_('Captions'),
            description=_('Written into the copies delivered or sent to an '
                          'agency; your own captions stay as you wrote '
                          'them. Fields: {caption} {place} {city} {country} '
                          '{date} {people} {author} {agency} {credit} '
                          '{title}; in capitals ({CITY}) for capitals. '
                          'Shortcuts are typed between = signs: =pm=.'))
        # Usual forms to start from; the last is one's own.
        self._following = False
        self._forms = (SCENE_FIRST, DATELINE, CAPTION_ALONE)
        self.form_row = Adw.ComboRow(
            title=_('Caption of the delivered photos'),
            model=Gtk.StringList.new([
                _('Place and date last'), _('Place and date first'),
                _('Caption alone'), _('Custom')]))
        self.template_row = Adw.EntryRow(title=_('Template'),
                                         show_apply_button=True)
        self.example_row = Adw.ActionRow(
            title=_('Example'), use_markup=False, subtitle_lines=0,
            css_classes=['property'])
        self.template_row.set_text(caption_template(self.db))
        self._show_example()
        self.form_row.connect('notify::selected', self._on_form)
        self.template_row.connect('changed',
                                  lambda _r: self._show_example())
        self.template_row.connect('apply', lambda _r: self._keep_template())
        for row in (self.author_row, self.agency_row, self.rights_row):
            row.connect('changed', lambda _r: self._show_example())
        for row in (self.form_row, self.template_row, self.example_row):
            group.add(row)
        self.codes_row = Adw.ExpanderRow(title=_('Shortcuts'))
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add a shortcut'),
                         valign=Gtk.Align.CENTER, css_classes=['flat'])
        add.connect('clicked', lambda _b: self._add_code())
        self.codes_row.add_suffix(add)
        group.add(self.codes_row)
        self._code_rows: list[Gtk.Widget] = []
        self._show_codes()
        return group

    def _on_form(self, row: Adw.ComboRow, _param) -> None:
        """A usual form chosen: its template, then free to change."""
        index = row.get_selected()
        if not self._following and index < len(self._forms) and \
                self.template_row.get_text().strip() != self._forms[index]:
            self.template_row.set_text(self._forms[index])
            self._keep_template()

    def _keep_template(self) -> None:
        """Remember the template, unless it has a field unknown."""
        text = self.template_row.get_text().strip()
        if text != caption_template(self.db) and not unknown_fields(text):
            self.db.set_setting('caption_template', text)

    def _show_example(self) -> None:
        """What the template makes of a photo, as it is typed."""
        text = self.template_row.get_text().strip()
        self._following = True          # not chosen by the reporter
        self.form_row.set_selected(
            self._forms.index(text or CAPTION_ALONE)
            if (text or CAPTION_ALONE) in self._forms
            else len(self._forms))
        self._following = False
        unknown = unknown_fields(text)
        mark_invalid(self.template_row, bool(unknown))
        if unknown:
            self.example_row.set_subtitle(
                _('Unknown field: %s') % f'{{{unknown[0]}}}')
            return
        author = self.author_row.get_text().strip()
        agency = self.agency_row.get_text().strip()
        caption = _('A fisherman mends his nets on the harbour.')
        place = _('Brest, France')
        city, country = split_place(place)
        self.example_row.set_subtitle(caption_text(
            text, Media(None, 0, PHOTO, '', '', 0, '', caption=caption), {
                'caption': caption, 'place': place,
                'city': city, 'country': country,
                'date': format_date(date.today()),
                'people': _('Jean Martin'), 'title': _('Reportage'),
                'author': author, 'agency': agency,
                'credit': credit_line(author, agency,
                                      self.rights_row.get_text().strip())}))

    def _show_codes(self) -> None:
        for row in self._code_rows:
            self.codes_row.remove(row)
        self._code_rows = []
        codes = caption_codes(self.db)
        self.codes_row.set_subtitle(
            ngettext('%d shortcut', '%d shortcuts', len(codes))
            % len(codes) if codes else _('None yet'))
        for code, text in sorted(codes.items()):
            row = Adw.ActionRow(title=f'={code}=', subtitle=text,
                                use_markup=False)
            remove = Gtk.Button(icon_name='user-trash-symbolic',
                                tooltip_text=_('Remove'),
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'])
            remove.connect('clicked',
                           lambda _b, c=code: self._set_code(c, ''))
            row.add_suffix(remove)
            self.codes_row.add_row(row)
            self._code_rows.append(row)

    def _set_code(self, code: str, text: str) -> None:
        codes = caption_codes(self.db)
        codes.pop(code, None)
        if code and text:
            codes[code] = text
        set_caption_codes(self.db, codes)
        self._show_codes()

    def _add_code(self) -> None:
        dialog = Adw.AlertDialog(heading=_('Add a shortcut'))
        box = Adw.PreferencesGroup()
        code = Adw.EntryRow(title=_('Code (pm)'))
        text = Adw.EntryRow(title=_('Becomes (Prime Minister)'))
        box.add(code)
        box.add(text)
        dialog.set_extra_child(box)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('add', _('Add'))
        dialog.set_response_appearance('add',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('add')

        def answered(_dialog, response: str) -> None:
            key = code.get_text().strip().strip('=').casefold()
            if response == 'add' and key and text.get_text().strip():
                self._set_code(key, text.get_text().strip())
        dialog.connect('response', answered)
        dialog.present(self)

    def _transcription_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(
            title=_('AI models'),
            icon_name='applications-science-symbolic')
        page.add(self._models_group())         # where, before downloading
        page.add(self._transcription_group())
        page.add(self._translation_group())
        page.add(self._seeing_group())
        page.add(self._speakers_group())
        page.add(self._faces_group())
        page.add(self._places_data_group())
        self._show_everything()
        return page

    def _models_group(self) -> Adw.PreferencesGroup:
        """Where the models are kept (they weigh hundreds of MB)."""
        group = Adw.PreferencesGroup(title=_('Models'))
        self.models_row = Adw.ActionRow(
            title=_('Folder of the models'), use_markup=False,
            activatable=True, subtitle_selectable=True)
        self.models_row.add_suffix(Gtk.Image(
            icon_name='folder-open-symbolic'))
        self.models_row.connect('activated',
                                lambda _r: self._choose_models_folder())
        self.models_row.set_subtitle(str(self.app.transcriber.models_folder))
        group.add(self.models_row)
        # Everything at once, once the folder is chosen: before leaving
        # for the field, on a good connection.
        self.everything_row = Adw.ActionRow(title=_('All the models'),
                                            subtitle_lines=2)
        self.everything_button = Gtk.Button(valign=Gtk.Align.CENTER,
                                            css_classes=['suggested-action'])
        self.everything_button.connect('clicked',
                                       lambda _b: self._download_everything())
        self.everything_row.add_suffix(self.everything_button)
        group.add(self.everything_row)
        return group

    def _lacking_models(self) -> list:
        """The models (transcription.Model) not in the folder yet."""
        service = self.app.transcriber
        folder = service.models_folder
        lacking = [m for m in (self._chosen_model(),
                               translation.MODELS[0], caption_suggest.MMPROJ,
                               meaning.MODEL)
                   if transcription.model_path(folder, m.name, m.magic)
                   is None]
        lacking += speakers.missing(folder)
        if faces.available():
            lacking += faces.missing(folder)
        tool = credentials.tool_model()
        if tool is not None and credentials.program(folder) is None:
            lacking.append(tool)
        return lacking

    def _show_everything(self) -> None:
        if not hasattr(self, 'everything_row') or \
                not hasattr(self, 'model_row'):
            return
        service = self.app.transcriber
        lacking = self._lacking_models()
        extra = [(size, start) for size, lacking_now, start in
                 getattr(self, '_data_downloads', []) if lacking_now()]
        going = [m for m in lacking if m.name in service.downloads]
        waiting = [m for m in lacking if m.name not in service.downloads]
        size = sum(m.size for m in waiting) + sum(s for s, _x in extra)
        if not lacking and not extra:
            self.everything_row.set_subtitle(_('Every model is here'))
            self.everything_button.set_visible(False)
            return
        self.everything_button.set_visible(bool(waiting or extra))
        self.everything_button.set_label(_('Download all (%s)')
                                         % GLib.format_size(size))
        count = len(waiting) + len(extra)
        text = ngettext('%d to download', '%d to download', count) % count
        if going:
            text += ' · ' + ngettext('%d downloading', '%d downloading',
                                     len(going)) % len(going)
        self.everything_row.set_subtitle(text)

    def _download_everything(self) -> None:
        service = self.app.transcriber
        for model in self._lacking_models():
            service.download(model)
        for _size, lacking_now, start in getattr(self, '_data_downloads',
                                                 []):
            if lacking_now():
                start()
        self._show_models()

    def _choose_models_folder(self) -> None:
        dialog = Gtk.FileDialog(title=_('Folder of the models'))
        current = self.app.transcriber.models_folder
        if current.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(current)))

        def chosen(source, result) -> None:
            try:
                folder = source.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            self.db.set_setting('models_folder', folder)
            self.models_row.set_subtitle(folder)
            self._show_models()

        dialog.select_folder(self.get_root(), None, chosen)

    # -- transcription ----------------------------------------------------

    def _transcription_group(self) -> Adw.PreferencesGroup:
        """whisper.cpp's model and the usual language of interviews."""
        service = self.app.transcriber
        group = Adw.PreferencesGroup(
            title=_('Transcription'))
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
        self.download_row = Adw.ActionRow(title=_('Model file'))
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
            title=_('Language of the interviews'),
            model=Gtk.StringList.new([language_name(c) for c in languages]))
        language_row.set_selected(languages.index(service.language))
        language_row.connect('notify::selected', lambda r, _p: (
            self.db.set_setting('transcription_language',
                                languages[r.get_selected()])))
        group.add(language_row)
        self._show_model()
        return group

    def _translation_group(self) -> Adw.PreferencesGroup:
        """llama.cpp's model and the language transcripts go into."""
        service = self.app.transcriber
        group = Adw.PreferencesGroup(
            title=_('Translation'))
        found = translation.program()
        group.add(Adw.ActionRow(
            title='llama.cpp', css_classes=['property'],
            subtitle=found or _('Not installed: install the package '
                                'llama.cpp-tools')))
        codes = sorted(translation.NAMES,
                       key=lambda c: language_name(c).casefold())
        target = Adw.ComboRow(
            title=_('Translate into'),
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
        self._show_translation_model()
        return group

    def _seeing_group(self) -> Adw.PreferencesGroup:
        """The models that see the pictures (captions) and read the
        meaning of what was said (search)."""
        group = Adw.PreferencesGroup(title=_('Captions and search'))
        # So that Gemma sees the picture when it suggests a caption.
        vision = caption_suggest.MMPROJ
        self.vision_row = Adw.ActionRow(
            title=_('Model: %s') % vision.title,
            subtitle_lines=3)
        self.vision_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                          width_request=120, visible=False)
        self.vision_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.vision_button.connect('clicked',
                                   lambda _b: self._toggle_download(vision))
        self.vision_row.add_suffix(self.vision_bar)
        self.vision_row.add_suffix(self.vision_button)
        self.vision_row.set_tooltip_text(_('For the suggested captions: '
                                           'without it, Gemma writes them '
                                           'from the facts only'))
        group.add(self.vision_row)
        # So that what was said can be searched by its meaning.
        self.meaning_row = Adw.ActionRow(
            title=_('Model: %s') % meaning.MODEL.title,
            subtitle_lines=3)
        self.meaning_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                           width_request=120, visible=False)
        self.meaning_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.meaning_button.connect(
            'clicked', lambda _b: self._toggle_download(meaning.MODEL))
        self.meaning_row.add_suffix(self.meaning_bar)
        self.meaning_row.add_suffix(self.meaning_button)
        self.meaning_row.set_tooltip_text(_('For the search: interviews, '
                                            'notes and captions found by '
                                            'their meaning'))
        group.add(self.meaning_row)
        self._show_translation_model()
        return group

    def _show_translation_model(self) -> None:
        self._show_download(translation.MODELS[0], self.translation_row,
                            self.translation_bar, self.translation_button)
        if hasattr(self, 'vision_row'):
            self._show_download(caption_suggest.MMPROJ, self.vision_row,
                                self.vision_bar, self.vision_button)
        if hasattr(self, 'meaning_row'):
            self._show_download(meaning.MODEL, self.meaning_row,
                                self.meaning_bar, self.meaning_button)

    def _on_translation_download(self, _button) -> None:
        self._toggle_download(translation.MODELS[0])

    def _chosen_model(self) -> transcription.Model:
        return self._models[self.model_row.get_selected()]

    def _on_model(self, row: Adw.ComboRow, _param) -> None:
        self.db.set_setting('whisper_model', self._chosen_model().name)
        self._show_model()

    def _show_model(self) -> None:
        model = self._chosen_model()
        self._show_download(model, self.download_row, self.download_bar,
                            self.download_button)
        self.model_row.set_sensitive(
            model.name not in self.app.transcriber.downloads)

    def _show_download(self, model, row: Adw.ActionRow,
                       bar: Gtk.ProgressBar, button: Gtk.Button) -> None:
        """A model's row: downloaded, downloading or to download."""
        service = self.app.transcriber
        path = transcription.model_path(service.models_folder, model.name,
                                        model.magic)
        state = service.downloads.get(model.name)
        bar.set_visible(state is not None)
        if state is not None:
            bar.set_fraction(state[0])
            row.set_subtitle(_('Downloading… it goes on when this window '
                               'is closed'))
            button.set_label(_('Stop'))
        elif path is not None:
            row.set_subtitle(str(path))
            button.set_label(_('Remove'))
        else:
            row.set_subtitle(_('Not downloaded'))
            button.set_label(_('Download (%s)')
                             % GLib.format_size(model.size))

    def _toggle_download(self, model) -> None:
        service = self.app.transcriber
        if model.name in service.downloads:
            service.stop_download(model.name)
            return
        path = transcription.model_path(service.models_folder, model.name,
                                        model.magic)
        if path is not None:
            path.unlink(missing_ok=True)
        else:
            service.download(model)
        self._show_models()

    def _show_models(self) -> None:
        self._show_model()
        self._show_translation_model()
        self._show_speakers()
        self._show_faces()
        self._show_c2pa()
        self._show_everything()

    # -- faces ------------------------------------------------------------

    def _faces_group(self) -> Adw.PreferencesGroup:
        """OpenCV's face models: who is who in the photos."""
        group = Adw.PreferencesGroup(title=_('Faces'))
        if not faces.available():
            group.add(Adw.ActionRow(
                title='OpenCV', css_classes=['property'],
                subtitle=_('Not installed: install the package '
                           'python3-opencv')))
            return group
        switch = Adw.SwitchRow(
            title=_('Find the faces in the photos'),
            subtitle=_('Who is who, suggested in Media'))
        switch.set_active(self.db.get_setting('faces', '1') == '1')
        switch.connect('notify::active', lambda r, _p: self.db.set_setting(
            'faces', '1' if r.get_active() else '0'))
        group.add(switch)
        self.faces_row = Adw.ActionRow(title='YuNet + SFace',
                                       subtitle_lines=3)
        self.faces_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                         width_request=120, visible=False)
        self.faces_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.faces_button.connect('clicked', lambda _b: self._on_faces())
        self.faces_row.add_suffix(self.faces_bar)
        self.faces_row.add_suffix(self.faces_button)
        group.add(self.faces_row)
        self._show_faces()
        return group

    def _show_faces(self) -> None:
        if not hasattr(self, 'faces_row'):
            return
        service = self.app.transcriber
        folder = service.models_folder
        lacking = faces.missing(folder)
        going = [m for m in faces.parts() if m.name in service.downloads]
        self.faces_bar.set_visible(bool(going))
        if going:
            fractions = [service.downloads[m.name][0] for m in going]
            self.faces_bar.set_fraction(sum(fractions) / len(fractions))
            self.faces_row.set_subtitle(_('Downloading… it goes on when '
                                          'this window is closed'))
            self.faces_button.set_label(_('Stop'))
        elif lacking:
            size = sum(m.size for m in lacking)
            self.faces_row.set_subtitle(_('Not downloaded'))
            self.faces_button.set_label(_('Download (%s)')
                                        % GLib.format_size(size))
        else:
            self.faces_row.set_subtitle(str(folder))
            self.faces_button.set_label(_('Remove'))

    def _on_faces(self) -> None:
        service = self.app.transcriber
        folder = service.models_folder
        going = [m for m in faces.parts() if m.name in service.downloads]
        lacking = faces.missing(folder)
        if going:
            for model in going:
                service.downloads[model.name][1].set()
        elif lacking:
            for model in lacking:
                service.download(model)
        else:
            for model in faces.parts():
                (folder / model.name).unlink(missing_ok=True)
        self._show_faces()
        self._show_everything()

    def _speakers_group(self) -> Adw.PreferencesGroup:
        """sherpa-onnx and its models, downloaded into the models'
        folder: who speaks when, in an interview."""
        group = Adw.PreferencesGroup(
            title=_('Speakers'))
        self.speakers_row = Adw.ActionRow(title='sherpa-onnx',
                                          subtitle_lines=3)
        self.speakers_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER,
                                            width_request=120,
                                            visible=False)
        self.speakers_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.speakers_button.connect('clicked',
                                     lambda _b: self._on_speakers())
        self.speakers_row.add_suffix(self.speakers_bar)
        self.speakers_row.add_suffix(self.speakers_button)
        group.add(self.speakers_row)
        self._show_speakers()
        return group

    def _show_speakers(self) -> None:
        if not hasattr(self, 'speakers_row'):
            return
        service = self.app.transcriber
        folder = service.models_folder
        lacking = speakers.missing(folder)
        going = [m for m in speakers.parts() if m.name in service.downloads]
        self.speakers_bar.set_visible(bool(going))
        if going:
            fractions = [service.downloads[m.name][0] for m in going]
            self.speakers_bar.set_fraction(sum(fractions) / len(fractions))
            self.speakers_row.set_subtitle(_('Downloading… it goes on '
                                             'when this window is closed'))
            self.speakers_button.set_label(_('Stop'))
        elif lacking:
            size = sum(m.size for m in lacking)
            self.speakers_row.set_subtitle(_('Not downloaded'))
            self.speakers_button.set_label(_('Download (%s)')
                                           % GLib.format_size(size))
        else:
            found = speakers.program(folder)
            self.speakers_row.set_subtitle(str(found or folder))
            self.speakers_button.set_label(_('Remove'))
        self.speakers_button.set_visible(
            bool(going or lacking or speakers.program(folder) and str(
                speakers.program(folder)).startswith(str(folder))))

    def _on_speakers(self) -> None:
        service = self.app.transcriber
        folder = service.models_folder
        going = [m for m in speakers.parts() if m.name in service.downloads]
        lacking = speakers.missing(folder)
        if going:
            for model in going:
                service.downloads[model.name][1].set()
        elif lacking:
            for model in lacking:
                service.download(model)
        else:
            shutil.rmtree(folder / speakers.FOLDER, ignore_errors=True)
            (folder / speakers.EMBEDDING.name).unlink(missing_ok=True)
        self._show_speakers()

    def _on_download(self, _button) -> None:
        self._toggle_download(self._chosen_model())

    # -- GNOME's calendar -------------------------------------------------

    def _calendar_group(self) -> Adw.PreferencesGroup:
        """Where the agenda is copied (see `calendar_service`)."""
        group = Adw.PreferencesGroup(title=_('GNOME Calendar'))
        self._calendar_rows = {}
        self._calendar_handlers = []
        for kind, title in ((EVENTS, _('Events')), (TASKS, _('Tasks'))):
            # The calendar's name under the title, on the whole width.
            row = Adw.ComboRow(title=title, use_markup=False,
                               use_subtitle=True, sensitive=False,
                               model=Gtk.StringList.new([_('Loading…')]))
            group.add(row)
            self._calendar_rows[kind] = row
        reminders = [('', _('No reminder')), ('0', _('When it starts')),
                     ('15', _('15 minutes before')),
                     ('30', _('30 minutes before')),
                     ('60', _('1 hour before')), ('120', _('2 hours before')),
                     ('1440', _('1 day before'))]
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
        self.calendar_name = Adw.EntryRow(title=_('Calendar name'),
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
        self.color_row = Adw.ActionRow(title=_('Calendar colour'),
                                       visible=False)
        self.color_row.add_suffix(self.calendar_color)
        group.add(self.color_row)
        self.calendar_status = Adw.ActionRow(
            title=_('Last copy'), css_classes=['property'],
            subtitle=_('Never'), visible=False)
        group.add(self.calendar_status)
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
            choices = [('', _('Do not copy'))]
            for calendar in found.get(kind, []):
                label = (f'{calendar.name} — {calendar.account}'
                         if calendar.account else
                         _('%s — this computer') % calendar.name)
                choices.append((calendar.uid, label))
            current = service.target(kind)
            ids = [uid for uid, _label in choices]
            if current and current not in ids:
                choices.append((current, _('A calendar that is gone')))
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
            _('Use the calendar “%(name)s” of %(account)s')
            % {'name': named.name, 'account': named.account
               or _('This computer')} if named is not None
            else _('Create a “Carnet” calendar on this computer'))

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
        self.calendar_status.set_title(_('Last copy'))
        self.calendar_status.set_subtitle(
            _('%(new)d added, %(changed)d changed, %(gone)d removed')
            % {'new': created, 'changed': modified, 'gone': removed})

    def _open_with_group(self) -> Adw.PreferencesGroup:
        """One application per kind of media (Media › Open)."""
        self._open_rows = []
        group = Adw.PreferencesGroup(title=_('Open media with'))
        for kind in KINDS:
            default = default_application(kind)
            choices = [('', _('Default application (%s)')
                        % default.get_name() if default
                        else _('Default application')),
                       (ASK, _('Ask every time'))]
            choices += [(info.get_id(), info.get_name())
                        for info in applications(kind)]
            # After a line, every other application (RapidRAW does not
            # say it opens RAW files).
            others = [(info.get_id(), info.get_name())
                      for info in other_applications(kind)]
            current = self.db.get_setting(f'open_with_{kind}')
            if current and current not in [v for v, _l in choices + others]:
                others.append((current, current))   # uninstalled since
            ids = [value for value, _label in choices + others]
            row = Adw.ComboRow(
                title=open_kind_title(kind), use_markup=False,
                model=sectioned_model([[label for _v, label in choices],
                                       [label for _v, label in others]]),
                header_factory=section_separators())
            row.set_selected(ids.index(current) if current in ids else 0)
            row.connect('notify::selected', lambda r, _p, k=kind, i=ids: (
                self.db.set_setting(f'open_with_{k}', i[r.get_selected()])))
            group.add(row)
            self._open_rows.append(row)
        return group

    def _watch_group(self) -> Adw.PreferencesGroup:
        """Whether files added by hand to the media folders are imported
        (`folder_watch`)."""
        group = Adw.PreferencesGroup(
            title=_('Media folders'),
            description=_('Moved files are always followed, and missing '
                          'ones shown.'))
        watch = Adw.SwitchRow(
            title=_('Import files added by hand'),
            subtitle=_('Photos, videos and sounds copied into a '
                       "project's folders become its media"))
        others = Adw.SwitchRow(
            title=_("Leave other projects' files"),
            subtitle=_('In a folder shared by every project (a photo '
                       'library), a media of another project is not '
                       'taken'))
        for row, key in ((watch, 'watch_folders'),
                         (others, 'watch_skip_others')):
            row.set_active(self.db.get_setting(key, '1') == '1')
            row.connect('notify::active', lambda r, _p, k=key: (
                self.db.set_setting(k, '1' if r.get_active() else '0')))
            group.add(row)
        watch.bind_property('active', others, 'sensitive',
                            GObject.BindingFlags.SYNC_CREATE)
        return group

    def _developed_row(self) -> Adw.ActionRow:
        """Where darktable, Lightroom, RapidRaw… export the JPEGs: Carnet
        looks there for the developed version of each RAW."""
        self.developed_row = Adw.ActionRow(
            title=_('Folder of the exported JPEGs'),
            subtitle_selectable=True)
        self.developed_clear = Gtk.Button(
            icon_name='edit-clear-symbolic', valign=Gtk.Align.CENTER,
            tooltip_text=_('No folder'), css_classes=['flat'])
        self.developed_clear.connect(
            'clicked', lambda _b: self._set_developed(''))
        choose = Gtk.Button(icon_name='folder-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Choose the folder'))
        choose.connect('clicked', lambda _b: self._choose_developed())
        self.developed_row.add_suffix(self.developed_clear)
        self.developed_row.add_suffix(choose)
        self._show_developed()
        return self.developed_row

    def _show_developed(self) -> None:
        folder = self.db.get_setting('developed_folder')
        self.developed_row.set_subtitle(folder or _('None chosen'))
        self.developed_clear.set_visible(bool(folder))

    def _set_developed(self, folder: str) -> None:
        self.db.set_setting('developed_folder', folder)
        self._show_developed()

    def _choose_developed(self) -> None:
        dialog = Gtk.FileDialog(title=_('Folder of the exported JPEGs'))
        current = self.db.get_setting('developed_folder')
        if current and Path(current).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(current))

        def chosen(source, result) -> None:
            try:
                self._set_developed(
                    source.select_folder_finish(result).get_path())
            except GLib.Error:
                return
        dialog.select_folder(self.get_root(), None, chosen)

    def _show_base(self) -> None:
        shown = _('%s/<project title>') % base_directory(self.db)
        self.base_row.set_subtitle(shown)
        self.base_row.set_tooltip_text(shown)

    def _set_base(self, folder: str) -> None:
        self.db.set_setting('default_media_base', folder)
        self._show_base()
        cloud = getattr(self.app, 'cloud', None)
        if cloud is not None:       # the other computers find it there
            cloud.tell_where()      # the former mirror, until moved:
            cloud.place_soon()      # then moved beside it, and told

    def _choose_base(self) -> None:
        dialog = Gtk.FileDialog(title=_('Media folders go in'))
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

    def _on_currency(self, row, _param=None) -> None:
        self.db.set_setting('default_currency', row.code)

    # -- privacy ----------------------------------------------------------

    def _privacy_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('Privacy'),
                                   icon_name='system-lock-screen-symbolic')
        group = Adw.PreferencesGroup(
            title=_('Password'),
            description=_('Asked at start-up and when Carnet locks '
                          '(Ctrl+L).'))
        self.lock_row = Adw.SwitchRow(title=_('Lock Carnet with a password'))
        self.lock_row.set_active(self.app.guard.enabled)
        self.lock_row.connect('notify::active', self._on_lock_switch)
        group.add(self.lock_row)
        self.change_row = Adw.ButtonRow(title=_('Change the password…'))
        self.change_row.connect('activated', lambda _r: self._password())
        group.add(self.change_row)
        labels = [_('Never') if minutes == 0 else
                  ngettext('After %d minute', 'After %d minutes', minutes)
                  % minutes for minutes in DELAYS]
        self.after_row = Adw.ComboRow(title=_('Lock when not used'),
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
            title=_('Lock with the screen'),
            subtitle=_('When the computer’s screen locks'))
        self.screen_row.set_active(
            self.db.get_setting('lock_with_screen', '1') == '1')
        self.screen_row.connect('notify::active', lambda r, _p: (
            self.db.set_setting('lock_with_screen',
                                '1' if r.get_active() else '0')))
        group.add(self.screen_row)
        page.add(group)
        tiles = Adw.SwitchRow(
            title=_('Load map tiles from the internet'),
            subtitle=_('OpenStreetMap sees which areas you look at'))
        tiles.set_active(self.db.get_setting('map_tiles', '1') == '1')
        tiles.connect('notify::active', lambda r, _p: (
            self.db.set_setting('map_tiles', '1' if r.get_active()
                                else '0'), self._refresh_maps()))
        map_group = Adw.PreferencesGroup(title=_('Map'))
        map_group.add(tiles)
        page.add(map_group)
        forecast = Adw.SwitchRow(
            title=_('Weather forecast on the dashboard'),
            subtitle=_('Open-Meteo receives where you are, to about 10 km'))
        forecast.set_active(self.db.get_setting('weather') == '1')
        forecast.connect('notify::active', lambda r, _p: (
            self.db.set_setting('weather', '1' if r.get_active() else '0'),
            self._refresh_dashboards()))
        weather_group = Adw.PreferencesGroup(title=_('Weather'))
        weather_group.add(forecast)
        page.add(weather_group)
        self._show_lock()
        return page

    def _refresh_maps(self) -> None:
        for window in self.app.get_windows():
            if hasattr(window, 'map') and hasattr(window.map, 'refresh'):
                window.map.refresh()

    def _refresh_dashboards(self) -> None:
        for window in self.app.get_windows():
            dashboard = getattr(window, 'dashboard', None)
            if dashboard is not None:
                dashboard._show_day()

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
