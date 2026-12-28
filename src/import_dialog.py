# import_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The import dialogs: what to import, then the progress."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from .dates import day_number, format_day, upper_first
from .db import AUDIO, MEDIA_KINDS, PHOTO, VIDEO, Media
from . import disks, phones
from .cloud_service import disk_moved
from .importer import (ImportJob, Progress, Result, cable_of, eject,
                       mount_of)
from .thumbnails import media_info
from .importer import is_card, library_folders, removable_sources
from .media import (Cancelled, SourceFile, TemplateError,
                    check_template, day_groups, effective_template,
                    follow_preferences, scan)
from .widgets import clear_box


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
    """Choose the card (or folder) and the days to import.

    Where the files go and how they are named is not asked here: the
    project's folders and Preferences › General say it.

    `on_start(job, eject_mount)` receives the job, ready to start.
    """

    def __init__(self, window, on_start: Callable, source: Path | None = None,
                 **kwargs):
        super().__init__(title=_('Import media'), content_width=580,
                         content_height=600, **kwargs)
        self.window = window
        self._on_start = on_start
        self._files: list[SourceFile] = []
        self._new: dict[str, list[SourceFile]] = {}
        self._day_checks: dict[str, Gtk.CheckButton] = {}
        self._scan_cancel = threading.Event()
        self._source: Path | None = None
        project = window.project
        self._problem = None        # the folders cannot be written into
        self._templates = {kind: effective_template(window.db, project, kind)
                           for kind in MEDIA_KINDS}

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
        self._folder_checks: dict[Path, Gtk.CheckButton] = {}
        self._source_rows: dict[Path, Adw.ActionRow] = {}
        self._closed_rows: list[Adw.ActionRow] = []
        self._opening = False       # a phone, see `_open_device`
        self._library = library_folders(window.db, window.project)
        sources = removable_sources(self._library)
        for name, folder, card in sources:
            self._add_source_row(name, folder, card)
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
        self._show_unopened()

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

        options = Adw.PreferencesGroup()
        self.eject_row = Adw.SwitchRow(
            title=_('Eject the card when done'),
            subtitle=_('Only if everything was copied and checked'))
        options.add(self.eject_row)
        page.add(options)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        # The folders of the Preferences cannot be reached (a disk
        # unplugged): said, and nothing is copied elsewhere instead.
        self.storage_banner = Adw.Banner()
        self.storage_banner.connect('button-clicked',
                                    lambda _b: self._mount_storage())
        toolbar.add_top_bar(self.storage_banner)
        toolbar.set_content(page)
        self.set_child(toolbar)
        monitor = Gio.VolumeMonitor.get()
        handlers = [monitor.connect(signal,
                                    lambda *_a: self._volumes_changed())
                    for signal in ('mount-added', 'mount-removed',
                                   'volume-added', 'volume-removed')]
        self.connect('closed', lambda _dialog: (
            self._scan_cancel.set(),
            [monitor.disconnect(handler) for handler in handlers]))

        if source is not None:
            self._show_source(source)
        elif sources and sources[0][2]:     # a card, never a disk
            self._source_checks[0].set_active(True)
        else:
            self._ask_source()
        self._refresh()

    # -- source -----------------------------------------------------------

    def _radio(self) -> Gtk.CheckButton:
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        if self._source_checks:
            check.set_group(self._source_checks[0])
        self._source_checks.append(check)
        return check

    def _add_source_row(self, name: str, folder: Path,
                        card: bool) -> None:
        row = Adw.ActionRow(title=name, subtitle=str(folder),
                            use_markup=False)
        check = self._radio()
        check.connect('toggled', lambda c: c.get_active()
                      and self._select_source(folder))
        self._folder_checks[folder] = check
        row.add_prefix(check)
        row.set_activatable_widget(check)
        cable = cable_of(folder) if card else ''
        if cable:                   # its folder is one of GVfs: no use
            row.set_subtitle(_('By its USB cable'))
        row.add_prefix(Gtk.Image(
            icon_name='phone-symbolic' if cable in phones.PHONE_SCHEMES
            else 'camera-photo-symbolic' if cable
            else 'media-flash-symbolic' if card
            else 'drive-harddisk-symbolic'))
        self._source_rows[folder] = row
        self.sources.add(row)

    def _ask_source(self) -> None:
        self.summary.set_label(_('Insert a memory card, plug in a phone, '
                                 'or choose a folder.'))

    def _show_unopened(self) -> None:
        """The phones plugged in that the system could not open."""
        for row in self._closed_rows:
            self.sources.remove(row)
        self._closed_rows = []
        for volume in phones.unopened():
            row = Adw.ActionRow(
                title=phones.name_of(volume), use_markup=False,
                activatable=True,
                subtitle=_('Unlock it, allow access to its files, then '
                           'click here'))
            row.add_prefix(Gtk.Image(icon_name='phone-symbolic'))
            row.connect('activated',
                        lambda _row, v=volume: self._open_device(v))
            self._closed_rows.append(row)
            self.sources.add(row)

    def _open_device(self, volume: Gio.Volume) -> None:
        self._opening = True        # chosen as soon as it is there
        phones.open_device(volume, Gtk.MountOperation(parent=self.window),
                           self.window.toast)

    def _volumes_changed(self) -> None:
        """A card, a disk or a phone came or went: the rows follow."""
        sources = removable_sources(self._library)
        there = {folder for _name, folder, _card in sources}
        for folder in [f for f in self._source_rows if f not in there]:
            check = self._folder_checks.pop(folder)
            chosen = check.get_active()
            self._source_checks.remove(check)
            check.set_group(None)
            self.sources.remove(self._source_rows.pop(folder))
            if chosen:
                self._forget_source()
        new = [s for s in sources if s[1] not in self._source_rows]
        if new:
            self.sources.remove(self.other_row)     # kept last
            for name, folder, card in new:
                self._add_source_row(name, folder, card)
            self.sources.add(self.other_row)
        self._show_unopened()
        for _name, folder, card in new:
            if card and (self._source is None or self._opening):
                self._opening = False
                self._folder_checks[folder].set_active(True)
                break
        self._refresh()

    def _forget_source(self) -> None:
        """What was being read or shown is no longer plugged in."""
        self._scan_cancel.set()
        self._source = None
        clear_box(self.days_box)
        self._files, self._new, self._day_checks = [], {}, {}
        self.spinner.set_visible(False)
        self.eject_row.set_visible(False)
        self._ask_source()

    def _choose_source(self) -> None:
        dialog = Gtk.FileDialog(title=_('Import from'))
        dialog.select_folder(self.window, None, self._on_source_chosen)

    def _on_source_chosen(self, dialog, result) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        self._show_other(Path(folder.get_path()))

    def _show_source(self, folder: Path) -> None:
        """Read this folder, its row being the one chosen under From."""
        check = self._folder_checks.get(folder)
        if check is not None:
            check.set_active(True)      # which reads it
        else:
            self._show_other(folder)

    def _show_other(self, folder: Path) -> None:
        self.other_check.set_active(True)
        self.other_row.set_subtitle(str(folder))
        self._select_source(folder)

    def _select_source(self, folder: Path) -> None:
        self._source = folder
        mount = mount_of(folder)
        cable = phones.scheme_of(mount)     # simply unplugged
        self.eject_row.set_visible(mount is not None and not cable)
        self.eject_row.set_active(mount is not None and not cable
                                  and is_card(mount, self._library))
        self._scan_cancel.set()
        self._scan_cancel = threading.Event()
        cancel = self._scan_cancel
        clear_box(self.days_box)
        self._files, self._new, self._day_checks = [], {}, {}
        self.spinner.set_visible(True)
        self.summary.set_label(_('Reading %s…') % (
            phones.name_of(mount) if cable else folder))
        self._refresh()
        if cable:
            whole = mount.get_root().get_path() == str(folder)
            self._read(lambda: phones.scan(folder, whole, cancel.is_set),
                       cancel)
        else:
            self._read(lambda: scan(folder, cancel.is_set, media_info),
                       cancel)

    def _read(self, look: Callable[[], list[SourceFile]],
              cancel: threading.Event) -> bool:
        """Look for the files in a thread, then show them."""
        if cancel.is_set():
            return GLib.SOURCE_REMOVE

        def work() -> None:
            try:
                files = look()
            except Cancelled:
                return
            except phones.Locked:
                GLib.idle_add(self._locked, look, cancel)
                return
            except OSError as error:
                GLib.idle_add(self._scan_failed, str(error),
                              cancel)
                return
            if not cancel.is_set():
                GLib.idle_add(self._scanned, files, cancel)
        threading.Thread(target=work, daemon=True).start()
        return GLib.SOURCE_REMOVE

    def _locked(self, look: Callable[[], list[SourceFile]],
                cancel: threading.Event) -> bool:
        """A phone that shows nothing yet: said, and looked at again."""
        if not cancel.is_set():
            self.summary.set_label(_(
                'Unlock the phone and allow access to its files. If it '
                'asks nothing, choose “File transfer” in its USB '
                'notification.'))
            GLib.timeout_add_seconds(3, self._read, look, cancel)
        return GLib.SOURCE_REMOVE

    def _scan_failed(self, message: str,
                     cancel: threading.Event | None = None) -> bool:
        if cancel is not None and cancel.is_set():
            return GLib.SOURCE_REMOVE   # another source was chosen since
        self.spinner.set_visible(False)
        self.summary.set_label(_('The folder could not be read: %s')
                               % message)
        return GLib.SOURCE_REMOVE

    def _scanned(self, files: list[SourceFile],
                 cancel: threading.Event | None = None) -> bool:
        if cancel is not None and cancel.is_set():
            return GLib.SOURCE_REMOVE   # another source was chosen since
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
        # The last day first: it is mostly the one to import.
        for day, group in reversed(day_groups(files).items()):
            fresh = self._new.get(day, [])
            heading = upper_first(format_day(date.fromisoformat(day)))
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

    # -- what is chosen ---------------------------------------------------

    def _template_error(self) -> str:
        """What is wrong with the naming templates ('' if nothing)."""
        for kind, text in self._templates.items():
            try:
                check_template(text)
            except TemplateError as error:
                return f'{kind_title(kind)} : {error}'
        return ''

    def _selected(self) -> list[SourceFile]:
        """The files of the days chosen, the oldest day first: they are
        numbered in this order."""
        chosen = []
        for day, check in sorted(self._day_checks.items()):
            if check.get_active():
                chosen.extend(self._new[day])
        return chosen

    def _look_at_storage(self, chosen: list[SourceFile]) -> None:
        """Whether the folders of the Preferences can be written into,
        for the kinds chosen (all of them while nothing is)."""
        db = self.window.db
        for old, new in disks.follow(db):
            disk_moved(db, old, new)
        self._problem = problem = disks.storage_problem(
            db, {f.kind for f in chosen} or MEDIA_KINDS)
        if problem is not None:
            self.storage_banner.set_title(disks.storage_text(problem))
            self.storage_banner.set_button_label(
                _('Mount') if problem.volume is not None else None)
        self.storage_banner.set_revealed(problem is not None)

    def _mount_storage(self) -> None:
        if self._problem is not None and self._problem.volume is not None:
            disks.mount(self._problem,
                        Gtk.MountOperation(parent=self.window),
                        self.window.toast)

    def _refresh(self) -> None:
        chosen = self._selected()
        self._look_at_storage(chosen)
        error = self._template_error()
        self.days.set_description(error or None)
        if chosen:
            self.import_button.set_label(
                ngettext('Import %d file', 'Import %d files', len(chosen))
                % len(chosen))
        else:
            self.import_button.set_label(_('Import'))
        self.import_button.set_sensitive(
            bool(chosen) and self._problem is None and not error)

    # -- start ------------------------------------------------------------

    def _start(self) -> None:
        db, project = self.window.db, self.window.project
        # Always as the Preferences say now, the folders and the names.
        self._templates = {kind: effective_template(db, project, kind)
                           for kind in MEDIA_KINDS}
        self._refresh()
        chosen = self._selected()
        if not chosen or self._problem is not None or \
                self._template_error():
            return
        follow_preferences(db, project)
        roots = {kind: Path(folder)
                 for kind, folder in db.kind_roots(project.uuid).items()}
        try:
            for kind in {f.kind for f in chosen}:
                roots[kind].mkdir(parents=True, exist_ok=True)
        except OSError as failure:
            self.window.toast(str(failure))
            return
        counters = {kind: 0 for kind in MEDIA_KINDS}
        for item in db.media(project.id):
            counters[item.kind] += 1
        mount = mount_of(self._source) if self.eject_row.get_active() \
            else None
        self._on_start(chosen, roots, dict(self._templates), counters, mount)
        self.close()


class ProgressDialog(Adw.Dialog):
    """Follows an import, then tells how it went (and sends a notice)."""

    def __init__(self, window, files: list[SourceFile],
                 root: Path | dict[str, Path],
                 templates: dict, counters: dict, mount: Gio.Mount | None,
                 on_media: Callable[[Media], None],
                 on_finished: Callable[[], None], page=None):
        """`page` (Media): what was imported is told in the end (see
        `import_report`)."""
        super().__init__(title=_('Importing'), follows_content_size=True,
                         can_close=False)
        self._page = page
        self._media: list[Media] = []
        self._report = None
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
                      margin_start=32, margin_end=32, width_request=416)
        for widget in (self.icon, self.title, self.bar, self.counts,
                       self.current, self.speed, self.details, self.errors):
            box.append(widget)
        self.button.set_margin_top(12)
        box.append(self.button)
        self.set_child(Gtk.ScrolledWindow(
            child=box, propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.connect('closed', lambda _d: self._report.let_go()
                     if self._report is not None else None)

        self.job = ImportJob(files, root, templates, window.project,
                             window.thumbnails_dir, counters,
                             self._progress, self._imported, self._done,
                             [m.rel_path for m in window.db.media(
                                 window.project.id)])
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

    def _imported(self, media: Media) -> None:
        self._media.append(media)
        self._on_media(media)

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
        lines = [ngettext('%d file copied and verified.',
                          '%d files copied and verified.',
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
        if self._page is not None and self._media:
            from .import_report import ImportReport
            self._report = ImportReport(self._page, self._media)
            self._report.careful.connect('notify::visible', self._careful)
            self._careful()
            box = self.button.get_parent()
            box.set_size_request(480, -1)
            box.insert_child_after(self._report, self.errors)

    def _careful(self, *_args) -> None:
        """No green tick above a file that is damaged."""
        if self._report.careful.get_visible():
            self.icon.set_from_icon_name('dialog-warning-symbolic')
            self.icon.set_css_classes(['warning'])

    def _finish(self, heading: str, icon: str, lines: list[str],
                result: Result) -> None:
        image = Gtk.Image(icon_name=icon, pixel_size=48,
                          halign=Gtk.Align.CENTER,
                          css_classes=['error'] if result.errors
                          else ['success'] if not result.cancelled else [])
        box = self.icon.get_parent()
        box.insert_child_after(image, self.icon)
        box.remove(self.icon)
        self.icon = image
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
