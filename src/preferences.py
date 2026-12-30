# preferences.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The preferences dialog: where the data is, and synchronisation."""

from __future__ import annotations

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
from . import translation
from .transcript_window import language_name
from .dates import caption_date
from .db import AUDIO, PHOTO, VIDEO, Media
from .delivery import (CAPTION_ALONE, CAPTION_FIELDS, DATELINE, SCENE_FIRST,
                       caption_language, caption_template, caption_text,
                       credit_line, unknown_fields)
from .disks import storage_problem, storage_text
from .documents_ui import PersonalDocumentsGroup
from .media import (TemplateError, base_directory,
                    first_author,
                    caption_codes, set_caption_codes,
                    check_template, default_kind_root, default_template,
                    project_slug, template_default)
from .lock_window import DELAYS, PasswordDialog
from .models_page import ModelsPage
from .opening import (ASK, KINDS, applications, default_application,
                      other_applications)
from .xmp import ADOBE, BOTH, DARKTABLE, split_place
from .opening import kind_title as open_kind_title
from .video_service import EDIT_RATES, edit_rate_name
from .widgets import (FolderRow, MoreRow, mark_invalid, section_separators,
                      sectioned_model, template_preview, wrap_box)

CARNET_CALENDAR = 'Carnet'
CARNET_COLOR = '#c64600'


class PreferencesDialog(Adw.PreferencesDialog):
    """One short page for each subject; what is seldom changed is one
    click further, on a page of its own (`_subpage`)."""

    def __init__(self, app, **kwargs):
        super().__init__(search_enabled=False, **kwargs)
        self.app = app
        self.db = app.db
        self.add(self._general_page())
        self.add(self._author_page())
        self.models_page = ModelsPage(app)
        self.add(self.models_page)
        self.add(self._safety_page())
        # Copies on a server, mirror of the media, and synchronisation
        # between computers: one page.
        self.cloud_prefs = CloudPrefs(self)
        self.add(self.cloud_prefs.page())
        self._handlers = [
            (app.sync, app.sync.connect(
                'started', lambda *_a: self.cloud_prefs.show_status())),
            (app.sync, app.sync.connect(
                'finished', lambda *_a: self.cloud_prefs.show_status())),
            (app.calendar, app.calendar.connect(
                'finished', lambda *_a: self._show_calendar())),
            (app.transcriber, app.transcriber.connect(
                'download', lambda *_a: self.models_page.show_state())),
        ]
        # A disk plugged in or removed: whether the folders are there.
        monitor = Gio.VolumeMonitor.get()
        self._handlers += [
            (monitor, monitor.connect(signal, lambda *_a: self._show_kinds()))
            for signal in ('mount-added', 'mount-removed',
                           'volume-added', 'volume-removed')]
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
        for row, key in ((self.author_row, 'author_name'),
                         (self.rights_row, 'copyright'),
                         (self.agency_row, 'agency_name')):
            self.db.set_setting(key, row.get_text().strip())
        self._keep_template()

    def _subpage(self, row: MoreRow, *groups: Adw.PreferencesGroup) -> None:
        """What a row opens: a page with these groups and a way back."""
        page = Adw.PreferencesPage()
        for group in groups:
            page.add(group)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        subpage = Adw.NavigationPage(title=row.get_title(), child=view)
        row.connect('activated', lambda _r: self.push_subpage(subpage))

    # -- general ----------------------------------------------------------

    def _general_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title=_('General'),
                                   icon_name='preferences-system-symbolic')
        folders = Adw.PreferencesGroup(title=_('Folders'))
        self.base_row = Adw.ActionRow(
            title=_('Media'), use_markup=False,
            activatable=True, subtitle_selectable=True)
        self.base_row.add_suffix(Gtk.Image(icon_name='folder-open-symbolic'))
        self.base_row.connect('activated', lambda _row: self._choose_base())
        folders.add(self.base_row)
        self._show_base()
        # Where the RAW editors export.
        folders.add(self._developed_row())
        # What is not the usual shows on the row (`_show_kinds`).
        self.kinds_row = MoreRow(_('By kind of media'))
        folders.add(self.kinds_row)
        self._subpage(self.kinds_row, *self._kinds_groups())
        self._show_kinds()
        page.add(folders)
        page.add(self._checks_group())
        defaults = Adw.PreferencesGroup(title=_('Defaults'))
        self.open_row = MoreRow(_('Open media with'))
        self._subpage(self.open_row, self._open_with_group())
        self._show_open_with()
        defaults.add(self.open_row)
        self.default_currency = CurrencyRow(
            _('Currency of new projects'),
            self.db.get_setting('default_currency') or DEFAULT_CURRENCY)
        self.default_currency.connect('notify::selected', self._on_currency)
        defaults.add(self.default_currency)
        page.add(defaults)
        return page

    def _kinds_groups(self) -> list[Adw.PreferencesGroup]:
        """The folder and the file names of each kind."""
        groups = []
        self.default_templates = {}
        for kind, title in ((PHOTO, _('Photos')), (VIDEO, _('Videos')),
                            (AUDIO, _('Sounds'))):
            group = Adw.PreferencesGroup(title=title)
            # A folder of its own (a photo library…), else the project's.
            row = Adw.EntryRow(title=_('File names'), show_apply_button=True)
            folder = FolderRow(
                _('Folder'), default_kind_root(self.db, kind),
                _("In the project's folder"),
                lambda path, k=kind, r=row: (self.db.set_setting(
                    f'default_folder_{k}', path), r.emit('changed'),
                    self._show_kinds()))
            group.add(folder)
            row.set_text(template_default(self.db, kind))
            row.connect('apply', self._on_template, kind)
            group.add(row)
            self.default_templates[kind] = row
            template_preview(row, kind, lambda: (_('Reportage'), None),
                             lambda f=folder: f.path or str(
                                 Path(base_directory(self.db))
                                 / project_slug(_('Reportage'))))
            groups.append(group)
        return groups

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
            title=_('Agency or collective'), show_apply_button=True)
        self.agency_row.set_text(self.db.get_setting('agency_name'))
        self.agency_row.connect('apply', lambda r: self.db.set_setting(
            'agency_name', r.get_text().strip()))
        author.add(self.agency_row)
        page.add(author)
        page.add(self._captions_group())
        page.add(self._files_group())
        return page

    def _files_group(self) -> Adw.PreferencesGroup:
        """What Carnet writes beside the photos, and the town and country
        of the located media (GeoNames)."""
        files = Adw.PreferencesGroup(title=_('Files'))
        row = Adw.SwitchRow(
            title=_('Write the XMP files'),
            subtitle=_('Beside the photos, which are never modified'))
        row.set_active(self.db.get_setting('write_metadata_auto',
                                           '1') == '1')
        row.connect('notify::active', lambda r, _p: self.db.set_setting(
            'write_metadata_auto', '1' if r.get_active() else '0'))
        files.add(row)
        styles = (BOTH, ADOBE, DARKTABLE)
        style_row = Adw.ComboRow(
            title=_('XMP format'),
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
        places = Adw.SwitchRow(title=_('Name the places from the GPS'))
        places.set_active(self.db.get_setting('places_from_gps', '1')
                          == '1')
        places.connect('notify::active', lambda r, _p: self.db.set_setting(
            'places_from_gps', '1' if r.get_active() else '0'))
        files.add(places)
        return files

    def _captions_group(self) -> Adw.PreferencesGroup:
        """How delivered photos are captioned, and caption shortcuts."""
        group = Adw.PreferencesGroup(title=_('Captions'))
        self.example_row = Adw.ActionRow(
            title=_('Example'), use_markup=False, subtitle_lines=0,
            css_classes=['property'])
        # Usual forms to start from; the last is one's own, and only then
        # is its template shown.
        self._forms = (SCENE_FIRST, DATELINE, CAPTION_ALONE)
        self.form_row = Adw.ComboRow(
            title=_('Format'),
            model=Gtk.StringList.new([
                _('Place and date last'), _('Place and date first'),
                _('Caption alone'), _('Custom')]))
        self.template_row = Adw.EntryRow(title=_('Template'),
                                         show_apply_button=True)
        self.fields_row = self._fields_row()
        # The words are the reporter's: only what Carnet adds follows.
        languages = sorted(translation.NAMES,
                           key=lambda c: language_name(c).casefold())
        self.caption_language_row = Adw.ComboRow(
            title=_('Language'),
            model=Gtk.StringList.new([language_name(c)
                                      for c in languages]))
        current = caption_language(self.db)
        self.caption_language_row.set_selected(
            languages.index(current if current in languages else 'en'))
        self.caption_language_row.connect(
            'notify::selected', lambda r, _p: (
                self.db.set_setting('caption_language',
                                    languages[r.get_selected()]),
                self._show_example()))
        text = caption_template(self.db)
        self.template_row.set_text(text)
        self.template_row.set_position(-1)
        self.form_row.set_selected(
            self._forms.index(text or CAPTION_ALONE)
            if (text or CAPTION_ALONE) in self._forms
            else len(self._forms))
        self._on_form(self.form_row, None)
        self._show_example()
        self.form_row.connect('notify::selected', self._on_form)
        self.template_row.connect('changed',
                                  lambda _r: self._show_example())
        self.template_row.connect('apply', lambda _r: self._keep_template())
        for row in (self.author_row, self.agency_row, self.rights_row):
            row.connect('changed', lambda _r: self._show_example())
        self.codes_row = MoreRow(_('Shortcuts'))
        for row in (self.example_row, self.form_row, self.template_row,
                    self.fields_row, self.caption_language_row,
                    self.codes_row):
            group.add(row)
        self.codes_group = Adw.PreferencesGroup(
            title=_('Typed between = signs'))
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('Add a shortcut'),
                         valign=Gtk.Align.CENTER, css_classes=['flat'])
        add.connect('clicked', lambda _b: self._add_code())
        self.codes_group.set_header_suffix(add)
        self._subpage(self.codes_row, self.codes_group)
        self._code_rows: list[Gtk.Widget] = []
        self._show_codes()
        return group

    def _fields_row(self) -> Adw.PreferencesRow:
        """The fields of a template, each put in it by a click."""
        box = wrap_box(6, 6, margin_top=10, margin_bottom=10,
                       margin_start=12, margin_end=12)
        for name in CAPTION_FIELDS:
            chip = Gtk.Button(label=f'{{{name}}}', focus_on_click=False,
                              css_classes=['field-chip'])
            chip.connect('clicked',
                         lambda _b, n=name: self._insert_field(n))
            box.append(chip)
        box.append(Gtk.Label(label=_('{CITY} for capitals'),
                             css_classes=['caption', 'dim-label'],
                             margin_start=6))
        return Adw.PreferencesRow(child=box, activatable=False,
                                  focusable=False)

    def _insert_field(self, name: str) -> None:
        """A field where the cursor is in the template, never inside
        another field."""
        place = self.template_row.get_position()
        text = self.template_row.get_text()
        if text.rfind('{', 0, place) > text.rfind('}', 0, place):
            place = text.find('}', place) + 1 or len(text)
        field = f'{{{name}}}'
        self.template_row.set_text(text[:place] + field + text[place:])
        self.template_row.grab_focus_without_selecting()
        self.template_row.set_position(place + len(field))

    def _on_form(self, row: Adw.ComboRow, _param) -> None:
        """A usual form chosen: its template; or one's own, shown."""
        index = row.get_selected()
        custom = index >= len(self._forms)
        self.template_row.set_visible(custom)
        self.fields_row.set_visible(custom)
        if not custom and \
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
                'date': caption_date(date.today(),
                                     caption_language(self.db)),
                'people': _('Jean Martin'), 'title': _('Reportage'),
                'author': author, 'agency': agency,
                'credit': credit_line(author, agency,
                                      self.rights_row.get_text().strip())}))

    def _show_codes(self) -> None:
        for row in self._code_rows:
            self.codes_group.remove(row)
        self._code_rows = []
        codes = caption_codes(self.db)
        self.codes_row.set_value(str(len(codes)) if codes else _('None yet'))
        if not codes:
            row = Adw.ActionRow(title=_('No shortcut yet'), subtitle=_(
                '=pm= can become Prime Minister: add it with +'))
            self.codes_group.add(row)
            self._code_rows.append(row)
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
            self.codes_group.add(row)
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

    # -- GNOME's calendar -------------------------------------------------

    def _calendar_groups(self) -> list[Adw.PreferencesGroup]:
        """Where the agenda is copied (see `calendar_service`)."""
        group = Adw.PreferencesGroup(title=_('Copy to'))
        self._calendar_rows = {}
        self._calendar_handlers = []
        self._found_calendars: dict = {}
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
            subtitle=_('Whole days: at 18:00 the day before'),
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
        chosen = Adw.PreferencesGroup(title=_('Calendar'), visible=False)
        self._chosen_group = chosen
        self.calendar_name = Adw.EntryRow(title=_('Name and colour'),
                                          show_apply_button=True,
                                          visible=False)
        self.calendar_name.connect('apply',
                                   lambda _r: self._apply_appearance())
        chosen.add(self.calendar_name)
        self.calendar_color = Gtk.ColorDialogButton(
            valign=Gtk.Align.CENTER, tooltip_text=_('Calendar colour'),
            dialog=Gtk.ColorDialog(with_alpha=False))
        self._color_handler = self.calendar_color.connect(
            'notify::rgba', lambda *_a: self._apply_appearance())
        self.calendar_name.add_suffix(self.calendar_color)
        self.calendar_status = Adw.ActionRow(
            title=_('Last copy'), css_classes=['property'],
            subtitle=_('Never'), visible=False)
        chosen.add(self.calendar_status)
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
            self.calendar_row.set_value(_('Unavailable'))
            return [group, chosen]
        self._load_calendars()
        return [group, chosen]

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
            self._show_calendar(error)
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
        self._show_chosen()
        # On the row that opens the page: where the agenda goes.
        targets = [service.target(kind) for kind in (EVENTS, TASKS)]
        names = [calendar.name
                 for kind, target in zip((EVENTS, TASKS), targets)
                 for calendar in self._found_calendars.get(kind, [])
                 if target and calendar.uid == target]
        self.calendar_row.set_value(
            ', '.join(dict.fromkeys(names)) if names
            else _('A calendar that is gone') if any(targets)
            else _('Do not copy'))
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

    def _show_chosen(self) -> None:
        self._chosen_group.set_visible(self.calendar_name.get_visible()
                                       or self.calendar_status.get_visible())

    def _show_calendar(self, error: str = '') -> None:
        """What the last copy did; an error, also on the row that opens
        the page."""
        service = self.app.calendar
        error = error or service.last_error
        self.calendar_status.set_visible(bool(error or service.last_report))
        self._show_chosen()
        self.calendar_row.set_subtitle(error)
        if error:
            self.calendar_row.add_css_class('error')
            self.calendar_status.set_title(_('Error'))
            self.calendar_status.set_subtitle(error)
            return
        self.calendar_row.remove_css_class('error')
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
        group = Adw.PreferencesGroup()
        for kind in KINDS:
            default = default_application(kind)
            choices = [('', _('%s (default)')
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
                self.db.set_setting(f'open_with_{k}', i[r.get_selected()]),
                self._show_open_with()))
            group.add(row)
            self._open_rows.append(row)
        return group

    def _show_open_with(self) -> None:
        """On the row that opens the page: the applications chosen."""
        chosen = [row.get_selected_item().get_string()
                  for row in self._open_rows if row.get_selected()]
        self.open_row.set_value(', '.join(dict.fromkeys(chosen))
                                or _('Default applications'))

    def _checks_group(self) -> Adw.PreferencesGroup:
        """What is looked at after an import: `sound_check` and
        `video_check`."""
        group = Adw.PreferencesGroup(title=_('Checks after an import'))
        self.sound_row, self.video_row = (Adw.SwitchRow(
            title=title, active=self.db.get_setting(key, '1') == '1')
            for key, title in (('sound_check', _('Sounds')),
                               ('video_check', _('Videos'))))
        rates = ('', *EDIT_RATES)
        self.edit_rate_row = Adw.ComboRow(
            title=_('Frame rate of your edits'),
            model=Gtk.StringList.new([
                _('That of most videos'), *map(edit_rate_name, EDIT_RATES)]))
        current = self.db.get_setting('edit_rate')
        self.edit_rate_row.set_selected(
            rates.index(current) if current in rates else 0)
        self.video_row.bind_property('active', self.edit_rate_row,
                                     'sensitive',
                                     GObject.BindingFlags.SYNC_CREATE)
        self.sound_row.connect('notify::active', lambda r, _p:
                               self.db.set_setting(
                                   'sound_check',
                                   '1' if r.get_active() else '0'))
        self.video_row.connect('notify::active', lambda r, _p:
                               self._set_video(
                                   'video_check',
                                   '1' if r.get_active() else '0'))
        self.edit_rate_row.connect('notify::selected', lambda r, _p:
                                   self._set_video(
                                       'edit_rate', rates[r.get_selected()]))
        for row in (self.sound_row, self.video_row, self.edit_rate_row):
            group.add(row)
        return group

    def _set_video(self, key: str, value: str) -> None:
        self.db.set_setting(key, value)
        service = getattr(Gio.Application.get_default(), 'videos', None)
        if service is not None:
            service.emit('changed', '')

    def _developed_row(self) -> Adw.ActionRow:
        """Where darktable, Lightroom, RapidRaw… export the JPEGs: Carnet
        looks there for the developed version of each RAW."""
        self.developed_row = Adw.ActionRow(
            title=_('Exported JPEGs'), use_markup=False,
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

    def _show_kinds(self) -> None:
        """On the folded row: each kind with a folder or file names of its
        own, and why such a folder cannot be used now."""
        lines, problems = [], []
        for kind, name in ((PHOTO, _('Photos')), (VIDEO, _('Videos')),
                           (AUDIO, _('Sounds'))):
            folder = default_kind_root(self.db, kind)
            own = [folder] if folder else []
            if template_default(self.db, kind) != default_template(kind):
                own.append(_('file names changed'))
            if own:
                lines.append(_('%(kind)s: %(what)s') % {
                    'kind': name, 'what': ', '.join(own)})
            problem = storage_problem(self.db, (kind,)) if folder else None
            if problem is not None:
                problems.append(storage_text(problem))
        self.kinds_row.warning.set_visible(bool(problems))
        self.kinds_row.set_subtitle(
            '\n'.join([*dict.fromkeys(problems), *lines])
            or _("In the project's folder, with the usual file names"))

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
        self._show_kinds()

    def _on_currency(self, row, _param=None) -> None:
        self.db.set_setting('default_currency', row.code)

    # -- safety -----------------------------------------------------------

    def _safety_page(self) -> Adw.PreferencesPage:
        """The password, what goes on the internet, and the reporter's
        own documents."""
        page = Adw.PreferencesPage(title=_('Safety'),
                                   icon_name='security-high-symbolic')
        group = Adw.PreferencesGroup(title=_('Lock'))
        self.lock_switch = Gtk.Switch(valign=Gtk.Align.CENTER,
                                      active=self.app.guard.enabled)
        self.lock_switch.connect('notify::active', self._on_lock_switch)
        self.change_button = Gtk.Button(label=_('Change…'),
                                        valign=Gtk.Align.CENTER,
                                        css_classes=['flat'])
        self.change_button.connect('clicked', lambda _b: self._password())
        self.lock_row = Adw.ActionRow(title=_('Password'),
                                      activatable_widget=self.lock_switch)
        self.lock_row.add_suffix(self.change_button)
        self.lock_row.add_suffix(self.lock_switch)
        group.add(self.lock_row)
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
            title=_('Lock with the screen'))
        self.screen_row.set_active(
            self.db.get_setting('lock_with_screen', '1') == '1')
        self.screen_row.connect('notify::active', lambda r, _p: (
            self.db.set_setting('lock_with_screen',
                                '1' if r.get_active() else '0')))
        group.add(self.screen_row)
        page.add(group)
        tiles = Adw.SwitchRow(
            title=_('Map tiles'),
            subtitle=_('OpenStreetMap sees which areas you look at'))
        tiles.set_active(self.db.get_setting('map_tiles', '1') == '1')
        tiles.connect('notify::active', lambda r, _p: (
            self.db.set_setting('map_tiles', '1' if r.get_active()
                                else '0'), self._refresh_maps()))
        online = Adw.PreferencesGroup(title=_('Online'))
        online.add(tiles)
        forecast = Adw.SwitchRow(
            title=_('Weather forecast'),
            subtitle=_('Open-Meteo receives where you are, to about 10 km'))
        forecast.set_active(self.db.get_setting('weather') == '1')
        forecast.connect('notify::active', lambda r, _p: (
            self.db.set_setting('weather', '1' if r.get_active() else '0'),
            self._refresh_dashboards()))
        online.add(forecast)
        # The agenda leaves Carnet for the calendars of the computer.
        self.calendar_row = MoreRow(_('GNOME Calendar'), _('Loading…'))
        online.add(self.calendar_row)
        self._subpage(self.calendar_row, *self._calendar_groups())
        page.add(online)
        page.add(PersonalDocumentsGroup(self))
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
        self.change_button.set_visible(enabled)
        self.after_row.set_sensitive(enabled)
        self.screen_row.set_sensitive(enabled)

    def _on_lock_switch(self, row: Gtk.Switch, _param) -> None:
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
