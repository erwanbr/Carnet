# import_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The import dialogs: what to import and where, then the progress."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from .dates import day_number, format_day
from .db import AUDIO, MEDIA_KINDS, PHOTO, VIDEO, Media
from .importer import ImportJob, Progress, Result, eject, mount_of
from .thumbnails import media_info
from .importer import removable_sources
from .media import (FIELDS, Cancelled, SourceFile, TemplateError,
                    apply_default_kind_roots, check_template, day_groups,
                    effective_template, render,
                    scan, suggested_media_folder, template_default,
                    template_values)
from .widgets import (clear_box, kind_folder_title, mark_invalid,
                      template_preview)


def kind_title(kind: str) -> str:
    return {PHOTO: _('Photos'), VIDEO: _('Videos'), AUDIO: _('Sounds')}[kind]


def count_text(files: list[SourceFile]) -> str:
    """'84 photos · 3 videos · 12.1 GB'."""
    parts = []
    for kind, singular, plural in (
            (PHOTO, '%d photo', '%d photos'),
            (VIDEO, '%d video', '%d videos'),
            (AUDIO, '%d sound', '%d sounds')):
        number = sum(1 for f in files if f.kind == kind)
        if number:
            parts.append(ngettext(singular, plural, number) % number)
    parts.append(GLib.format_size(sum(f.size for f in files)))
    return ' · '.join(parts)


def _duration_text(seconds: float) -> str:
    minutes = round(seconds / 60)
    if seconds < 60:
        return _('less than a minute')
    if minutes < 60:
        return ngettext('about %d minute', 'about %d minutes',
                        minutes) % minutes
    hours, minutes = divmod(minutes, 60)
    return _('about %(hours)d h %(minutes)02d') % {'hours': hours,
                                                   'minutes': minutes}


class ImportDialog(Adw.Dialog):
    """Choose the card (or folder), the days to import and where they go.

    `on_start(job, eject_mount)` receives the job, ready to start.
    """

    def __init__(self, window, on_start: Callable, source: Path | None = None,
                 **kwargs):
        super().__init__(title=_('Import media'), content_width=580,
                         content_height=720, **kwargs)
        self.window = window
        self._on_start = on_start
        self._files: list[SourceFile] = []
        self._new: dict[str, list[SourceFile]] = {}
        self._day_checks: dict[str, Gtk.CheckButton] = {}
        self._scan_cancel = threading.Event()
        self._source: Path | None = None
        project = window.project
        self._root = suggested_media_folder(window.db, project)

        header = Adw.HeaderBar(show_start_title_buttons=False,
                               show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda _btn: self.close())
        self.import_button = Gtk.Button(label=_('Import'), sensitive=False,
                                        css_classes=['suggested-action'])
        self.import_button.connect('clicked', lambda _btn: self._start())
        header.pack_start(cancel)
        header.pack_end(self.import_button)

        page = Adw.PreferencesPage()

        # Where from.
        self.sources = Adw.PreferencesGroup(title=_('From'))
        page.add(self.sources)
        self._source_checks: list[Gtk.CheckButton] = []
        cards = removable_sources()
        for name, folder in cards:
            self._add_source_row(name, folder)
        self.other_row = Adw.ActionRow(
            title=_('Another folder…'), activatable=True,
            subtitle=_('A card reader that is not detected, a folder of '
                       'files…'))
        self.other_check = self._radio()
        self.other_row.add_prefix(self.other_check)
        self.other_row.add_suffix(Gtk.Image(
            icon_name='folder-open-symbolic'))
        self.other_row.connect('activated',
                               lambda _row: self._choose_source())
        self.sources.add(self.other_row)

        # Where to.
        self.destination = Adw.PreferencesGroup(
            title=_('To'),
            description=_('The media folder of this project on this '
                          'computer. Another computer can use its own.'))
        self.root_row = Adw.ActionRow(title=_('Media folder'),
                                      use_markup=False, activatable=True,
                                      subtitle_selectable=True)
        self.root_row.add_suffix(Gtk.Image(icon_name='folder-open-symbolic'))
        self.root_row.connect('activated', lambda _row: self._choose_root())
        self.destination.add(self.root_row)
        # Kinds kept elsewhere (a photo library…): Edit Project….
        if not window.db.media(project.id):
            apply_default_kind_roots(window.db, project.uuid)
        own = window.db.own_kind_roots(project.uuid)
        for kind in MEDIA_KINDS:
            if own.get(kind):
                self.destination.add(Adw.ActionRow(
                    title=kind_folder_title(kind), subtitle=own[kind],
                    subtitle_selectable=True, css_classes=['property']))
        page.add(self.destination)

        # What.
        self.days = Adw.PreferencesGroup(title=_('Days to import'))
        self.summary = Gtk.Label(xalign=0, wrap=True,
                                 css_classes=['dim-label'])
        self.days_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                    css_classes=['boxed-list'])
        self.spinner = Adw.Spinner(visible=False, height_request=32)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(self.summary)
        box.append(self.spinner)
        box.append(self.days_box)
        self.days.add(box)
        page.add(self.days)

        # How.
        naming = Adw.PreferencesGroup(
            title=_('Folders and names'),
            description=_('Fields: ') + ' '.join(f'{{{f}}}' for f in FIELDS)
            + '\n' + _('Dates accept formats, as {date:%Y/%m}.'))
        self.templates: dict[str, Adw.EntryRow] = {}
        for kind in MEDIA_KINDS:
            row = Adw.EntryRow(title=kind_title(kind))
            row.set_text(effective_template(window.db, project, kind))
            row.connect('changed', lambda _row: self._refresh())
            template_preview(row, kind, lambda: (project.title,
                                                 project.start_date),
                             lambda k=kind: window.db.kind_roots(
                                 project.uuid).get(k, ''))
            naming.add(row)
            self.templates[kind] = row
        self.example = Gtk.Label(xalign=0, wrap=True, margin_top=6,
                                 wrap_mode=Pango.WrapMode.WORD_CHAR,
                                 css_classes=['caption', 'dim-label'])
        naming.add(self.example)
        page.add(naming)

        options = Adw.PreferencesGroup()
        self.eject_row = Adw.SwitchRow(
            title=_('Eject the card when done'),
            subtitle=_('Only if everything was copied and checked'))
        options.add(self.eject_row)
        page.add(options)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(page)
        self.set_child(toolbar)
        self.connect('closed', lambda _dialog: self._scan_cancel.set())

        self._show_root()
        if source is not None:
            self._select_source(source)
        elif cards:
            self._source_checks[0].set_active(True)
        else:
            self.summary.set_label(_('Insert a memory card, or choose a '
                                     'folder.'))
        self._refresh()

    # -- source -----------------------------------------------------------

    def _radio(self) -> Gtk.CheckButton:
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        if self._source_checks:
            check.set_group(self._source_checks[0])
        self._source_checks.append(check)
        return check

    def _add_source_row(self, name: str, folder: Path) -> None:
        row = Adw.ActionRow(title=name, subtitle=str(folder),
                            use_markup=False)
        check = self._radio()
        check.connect('toggled', lambda c: c.get_active()
                      and self._select_source(folder))
        row.add_prefix(check)
        row.set_activatable_widget(check)
        row.add_prefix(Gtk.Image(icon_name='media-flash-symbolic'))
        self.sources.add(row)

    def _choose_source(self) -> None:
        dialog = Gtk.FileDialog(title=_('Import from'))
        dialog.select_folder(self.window, None, self._on_source_chosen)

    def _on_source_chosen(self, dialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        self.other_check.set_active(True)
        self.other_row.set_subtitle(folder.get_path())
        self._select_source(Path(folder.get_path()))

    def _select_source(self, folder: Path) -> None:
        self._source = folder
        self.eject_row.set_visible(mount_of(folder) is not None)
        self.eject_row.set_active(mount_of(folder) is not None)
        self._scan_cancel.set()
        self._scan_cancel = threading.Event()
        cancel = self._scan_cancel
        clear_box(self.days_box)
        self._files, self._new, self._day_checks = [], {}, {}
        self.spinner.set_visible(True)
        self.summary.set_label(_('Reading %s…') % folder)
        self._refresh()

        def work() -> None:
            try:
                files = scan(folder, cancel.is_set, media_info)
            except Cancelled:
                return
            except OSError as error:
                GLib.idle_add(self._scan_failed, str(error))
                return
            if not cancel.is_set():
                GLib.idle_add(self._scanned, files)
        threading.Thread(target=work, daemon=True).start()

    def _scan_failed(self, message: str) -> bool:
        self.spinner.set_visible(False)
        self.summary.set_label(_('The folder could not be read: %s')
                               % message)
        return GLib.SOURCE_REMOVE

    def _scanned(self, files: list[SourceFile]) -> bool:
        self.spinner.set_visible(False)
        imported = self.window.db.imported_sources()
        self._files = files
        new = [f for f in files if f.key not in imported]
        self._new = day_groups(new)
        already = len(files) - len(new)
        if not files:
            self.summary.set_label(_('No photos, videos or sounds here.'))
        else:
            text = ngettext('%d file found', '%d files found',
                            len(files)) % len(files)
            if already:
                text += ' · ' + ngettext(
                    '%d already imported', '%d already imported',
                    already) % already
            self.summary.set_label(text)
        project = self.window.project
        for day, group in day_groups(files).items():
            fresh = self._new.get(day, [])
            heading = format_day(date.fromisoformat(day)).capitalize()
            number = day_number(day, project.start_date)
            in_period = number is not None and (
                not project.end_date or day <= project.end_date)
            if in_period:
                heading = _('Day %(number)d · %(date)s') % {
                    'number': number, 'date': heading}
            if fresh:
                subtitle = count_text(fresh)
                if len(fresh) < len(group):
                    subtitle += ' · ' + _('the others are already imported')
            else:
                subtitle = _('Already imported')
            row = Adw.ActionRow(title=heading, subtitle=subtitle,
                                use_markup=False)
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER,
                                    sensitive=bool(fresh))
            # Days outside the reportage are left out unless chosen.
            check.set_active(bool(fresh) and (in_period
                                              or not project.start_date))
            if fresh and project.start_date and not in_period:
                row.set_subtitle(subtitle + ' · ' + _('outside the '
                                                      'reportage'))
            check.connect('toggled', lambda _c: self._refresh())
            row.add_suffix(check)
            row.set_activatable_widget(check)
            self.days_box.append(row)
            if fresh:
                self._day_checks[day] = check
        self._refresh()
        return GLib.SOURCE_REMOVE

    # -- destination and naming -------------------------------------------

    def _show_root(self) -> None:
        self.root_row.set_subtitle(self._root or _('Not chosen yet'))
        if self._root:
            self.root_row.remove_css_class('error')
        else:
            self.root_row.add_css_class('error')

    def _choose_root(self) -> None:
        dialog = Gtk.FileDialog(title=_('Media folder'))
        if self._root and Path(self._root).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(self._root))
        dialog.select_folder(self.window, None, self._on_root_chosen)

    def _on_root_chosen(self, dialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        self._root = folder.get_path()
        self._show_root()
        self._refresh()

    def _templates(self) -> dict[str, str] | None:
        """The templates, or None if one is invalid (marked as such)."""
        found = {}
        for kind, row in self.templates.items():
            text = row.get_text().strip()
            try:
                check_template(text)
            except TemplateError as error:
                mark_invalid(row, True)
                self.example.set_label(f'{kind_title(kind)} : {error}')
                return None
            mark_invalid(row, False)
            found[kind] = text
        return found

    def _selected(self) -> list[SourceFile]:
        chosen = []
        for day, check in self._day_checks.items():
            if check.get_active():
                chosen.extend(self._new[day])
        return chosen

    def _refresh(self) -> None:
        templates = self._templates()
        chosen = self._selected()
        if templates is not None:
            sample = chosen[0] if chosen else None
            lines = []
            for kind in MEDIA_KINDS:
                example = next((f for f in chosen if f.kind == kind), None)
                if example is None and kind == PHOTO:
                    example = sample
                if example is None:
                    continue
                project = self.window.project
                values = template_values(example, project.title,
                                         project.start_date, 1)
                try:
                    lines.append('→ ' + render(templates[example.kind],
                                               values))
                except TemplateError as error:
                    lines.append(str(error))
            self.example.set_label('\n'.join(lines))
        if chosen:
            self.import_button.set_label(
                ngettext('Import %d file', 'Import %d files', len(chosen))
                % len(chosen))
        else:
            self.import_button.set_label(_('Import'))
        self.import_button.set_sensitive(
            bool(chosen) and bool(self._root) and templates is not None)

    # -- start ------------------------------------------------------------

    def _start(self) -> None:
        templates = self._templates()
        chosen = self._selected()
        if not chosen or not self._root or templates is None:
            return
        db, project = self.window.db, self.window.project
        db.set_media_root(project.uuid, self._root)
        roots = {kind: Path(folder)
                 for kind, folder in db.kind_roots(project.uuid).items()}
        stored = {kind: '' if text == template_default(db, kind) else text
                  for kind, text in templates.items()}
        if any(stored[k] != project.template(k) for k in MEDIA_KINDS):
            db.set_media_templates(project.id, stored[PHOTO], stored[VIDEO],
                                   stored[AUDIO])
            for kind in MEDIA_KINDS:
                setattr(project, f'{kind}_template', stored[kind])
        counters = {kind: 0 for kind in MEDIA_KINDS}
        for item in db.media(project.id):
            counters[item.kind] += 1
        mount = mount_of(self._source) if self.eject_row.get_active() \
            else None
        self._on_start(chosen, roots, templates, counters, mount)
        self.close()


class ProgressDialog(Adw.Dialog):
    """Follows an import, then tells how it went (and sends a notice)."""

    def __init__(self, window, files: list[SourceFile],
                 root: Path | dict[str, Path],
                 templates: dict, counters: dict, mount: Gio.Mount | None,
                 on_media: Callable[[Media], None],
                 on_finished: Callable[[], None]):
        super().__init__(title=_('Importing'), content_width=480,
                         can_close=False)
        self.window = window
        self._mount = mount
        self._on_media = on_media
        self._on_finished = on_finished
        self._total = len(files)
        self._cookie = window.get_application().inhibit(
            window, Gtk.ApplicationInhibitFlags.SUSPEND
            | Gtk.ApplicationInhibitFlags.LOGOUT,
            _('Importing media'))

        self.icon = Adw.Spinner(width_request=48, height_request=48,
                                halign=Gtk.Align.CENTER)
        self.title = Gtk.Label(css_classes=['title-2'], wrap=True,
                               justify=Gtk.Justification.CENTER,
                               label=ngettext('Importing %d file',
                                              'Importing %d files',
                                              len(files)) % len(files))
        self.bar = Gtk.ProgressBar(show_text=True)
        self.counts = Gtk.Label(css_classes=['numeric'])
        self.current = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE,
                                 css_classes=['dim-label', 'caption'])
        self.speed = Gtk.Label(css_classes=['dim-label', 'caption',
                                            'numeric'])
        self.details = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                 visible=False)
        self.errors = Gtk.Expander(label=_('Files not imported'),
                                   visible=False)
        self.button = Gtk.Button(label=_('Stop'), halign=Gtk.Align.CENTER,
                                 css_classes=['pill'])
        self.button.connect('clicked', lambda _btn: self._on_button())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=24, margin_bottom=24,
                      margin_start=32, margin_end=32)
        for widget in (self.icon, self.title, self.bar, self.counts,
                       self.current, self.speed, self.details, self.errors):
            box.append(widget)
        self.button.set_margin_top(12)
        box.append(self.button)
        self.set_child(box)

        self.job = ImportJob(files, root, templates, window.project,
                             window.thumbnails_dir, counters,
                             self._progress, on_media, self._done)
        self._progress(self.job.progress)
        self.job.start()

    def _progress(self, state: Progress) -> None:
        self.bar.set_fraction(state.fraction)
        self.bar.set_text(f'{round(100 * state.fraction)} %')
        self.counts.set_label(_('%(done)d of %(total)d files · %(bytes)s of '
                                '%(all)s') % {
            'done': state.done_files, 'total': state.total_files,
            'bytes': GLib.format_size(state.done_bytes // 2),
            'all': GLib.format_size(state.total_bytes // 2)})
        self.current.set_label(state.current)
        remaining = state.remaining
        if remaining is None:
            self.speed.set_label(_('Copying and checking every file…'))
        else:
            self.speed.set_label(_('%(speed)s/s · %(left)s left') % {
                'speed': GLib.format_size(int(state.speed)),
                'left': _duration_text(remaining)})

    def _on_button(self) -> None:
        if self.get_can_close():
            self.close()
        else:
            self.button.set_sensitive(False)
            self.button.set_label(_('Stopping…'))
            self.job.cancel()

    def _done(self, result: Result) -> None:
        if self._cookie:
            self.window.get_application().uninhibit(self._cookie)
            self._cookie = 0
        lines = [ngettext('%d file copied and checked.',
                          '%d files copied and checked.',
                          result.imported) % result.imported]
        if result.already_there:
            lines.append(ngettext(
                '%d file was already in the media folder.',
                '%d files were already in the media folder.',
                result.already_there) % result.already_there)
        if result.cancelled:
            heading, icon = _('Import stopped'), 'process-stop-symbolic'
        elif result.errors:
            heading, icon = _('Import incomplete'), 'dialog-warning-symbolic'
            lines.append(ngettext('%d file could not be imported.',
                                  '%d files could not be imported.',
                                  len(result.errors)) % len(result.errors))
        else:
            heading, icon = _('Import complete'), 'object-select-symbolic'
        self._finish(heading, icon, lines, result)
        if (self._mount is not None and not result.cancelled
                and not result.errors):
            self.details.set_label(self.details.get_label() + '\n'
                                   + _('Ejecting the card…'))
            eject(self._mount, lambda ok, message: self._ejected(
                ok, message, heading, lines))
        else:
            self._notify(heading, lines)
        self._on_finished()

    def _finish(self, heading: str, icon: str, lines: list[str],
                result: Result) -> None:
        image = Gtk.Image(icon_name=icon, pixel_size=48,
                          halign=Gtk.Align.CENTER,
                          css_classes=['error'] if result.errors
                          else ['success'] if not result.cancelled else [])
        box = self.icon.get_parent()
        box.insert_child_after(image, self.icon)
        box.remove(self.icon)
        self.title.set_label(heading)
        self.bar.set_visible(False)
        self.current.set_visible(False)
        self.speed.set_visible(False)
        self.counts.set_visible(False)
        self.details.set_label('\n'.join(lines))
        self.details.set_visible(True)
        if result.errors:
            text = '\n'.join(f'{name} : {message}'
                             for name, message in result.errors)
            self.errors.set_child(Gtk.Label(label=text, xalign=0, wrap=True,
                                            selectable=True,
                                            css_classes=['caption']))
            self.errors.set_visible(True)
            for name, message in result.errors:
                print(f'carnet: {name} not imported: {message}',
                      file=sys.stderr)
        self.set_can_close(True)
        self.button.set_sensitive(True)
        self.button.set_label(_('Close'))
        self.button.add_css_class('suggested-action')

    def _ejected(self, ok: bool, message: str, heading: str,
                 lines: list[str]) -> None:
        text = (_('The card can be removed.') if ok
                else _('The card could not be ejected: %s') % message)
        lines = [*lines, text]
        self.details.set_label('\n'.join(lines))
        self._notify(heading, lines)

    def _notify(self, heading: str, lines: list[str]) -> None:
        notification = Gio.Notification.new(
            f'{heading} – {self.window.project.title}')
        notification.set_body(' '.join(lines))
        notification.set_icon(Gio.ThemedIcon.new('camera-photo-symbolic'))
        self.window.get_application().send_notification('import',
                                                        notification)
