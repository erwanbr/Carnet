# application.py
#
# Copyright 2026 Erwan Briand
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The GTK application: windows, actions and startup logic."""

from __future__ import annotations

import sys
from datetime import date
from gettext import gettext as _, ngettext

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .db import TASK, Database, Project, default_db_path  # noqa: E402
from .manager_window import ProjectManagerWindow  # noqa: E402
from .preferences import PreferencesDialog  # noqa: E402
from .activity import ActivityCenter  # noqa: E402
from .backup_service import BackupService  # noqa: E402
from .calendar_service import CalendarService  # noqa: E402
from .cloud_service import CloudService  # noqa: E402
from .lock_window import LockGuard, LockWindow  # noqa: E402
from .search_dialog import SearchDialog  # noqa: E402
from .sync_service import SyncService  # noqa: E402
from .transcription_service import TranscriptionService  # noqa: E402
from .widgets import remember_size  # noqa: E402
from .window import CarnetWindow  # noqa: E402

APP_ID = 'io.github.erwanbr.Carnet'
SWEEP_FIRST = 20        # seconds after starting: the files' metadata
SWEEP_EVERY = 300       # then every five minutes (see MetadataWriter)


# Application actions that would show something while Carnet is locked.
UNLOCKED_ONLY = ('preferences', 'shortcuts', 'projects', 'new-project',
                 'search', 'about')


class CarnetApplication(Adw.Application):
    """The main application singleton class."""

    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
                         resource_base_path='/io/github/erwanbr/Carnet')
        self.db: Database | None = None
        self.sync: SyncService | None = None
        self.calendar: CalendarService | None = None
        self.transcriber: TranscriptionService | None = None
        self.activity = ActivityCenter()
        self.cloud: CloudService | None = None
        self.backup: BackupService | None = None
        self.writer = None              # MetadataWriter
        self.settings: Gio.Settings | None = None
        self.add_main_option('project', ord('p'), GLib.OptionFlags.NONE,
                             GLib.OptionArg.INT,
                             _('Open the project with this id'), _('ID'))
        self.create_action('quit', lambda *args: self.quit(), ['<control>q'])
        self.create_action('about', self.on_about_action)
        self.create_action('preferences', self.on_preferences_action,
                           ['<control>comma'])
        self.create_action('shortcuts', self.on_shortcuts_action,
                           ['<control>question'])
        self.create_action('projects', lambda *args: self.show_manager(),
                           ['<alt>Home'])
        self.create_action(
            'new-project',
            lambda *args: self.show_manager().on_new_project(),
            ['<control>n'])
        self.create_action('lock', lambda *args: self.guard.lock(),
                           ['<control>l'])
        self.create_action('search', lambda *args: self.search(),
                           ['<control><shift>f'])
        self.set_accels_for_action('win.focus-search', ['<control>f'])
        self.set_accels_for_action('win.interpreter', ['<control>t'])
        self.guard: LockGuard | None = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        self.db = Database(default_db_path())
        from .trash import prune
        prune(self.db)          # projects deleted a month ago forgotten
        self.sync = SyncService(self)
        self.sync.start()
        self.calendar = CalendarService(self)
        self.calendar.start()
        self.transcriber = TranscriptionService(self)
        from .faces_service import FacesService
        self.faces = FacesService(self)
        from .notes_service import NotesService
        self.notes = NotesService(self)
        from .sound_service import SoundsService
        self.sounds = SoundsService(self)
        from .video_service import VideosService
        self.videos = VideosService(self)
        from .photo_service import PhotosService
        self.photos = PhotosService(self)
        from .exposure_service import ExposuresService
        self.exposures = ExposuresService(self)
        self.cloud = CloudService(self)
        self.cloud.start()
        self.backup = BackupService(self)
        from .metadata_writer import MetadataWriter
        self.writer = MetadataWriter(self.db)
        # Every photo's file says what Carnet knows of it: looked at once
        # Carnet is up, then every few minutes (a disk back, a person
        # renamed…), and written alone.
        self.writer.others = self.cloud.others_files
        self.writer.on_written.append(self.cloud.soon)
        self.writer.on_written.append(self.backup.written)
        self.writer.on_taken.append(self._taken_from_files)
        self.writer.sweep_soon(SWEEP_FIRST)
        GLib.timeout_add_seconds(SWEEP_EVERY, self._sweep)
        # Kept: without a reference, it would tell nothing.
        self._volumes = Gio.VolumeMonitor.get()
        self._volumes.connect('mount-added', self._on_mount_added)
        self.guard = LockGuard(self)
        # Without the compiled schema (e.g. run from the source tree)
        # Gio.Settings would abort, so settings are simply left unset.
        source = Gio.SettingsSchemaSource.get_default()
        if source is not None and source.lookup(APP_ID, True) is not None:
            self.settings = Gio.Settings.new(APP_ID)

    def do_shutdown(self):
        if self.db is not None:
            self.flush_windows()
            for window in self.get_windows():
                if hasattr(window, 'save_size'):
                    window.save_size()
            if self.sync is not None:
                # What it brings is written into the files below.
                self.write_synced(self.sync.run_before_quitting())
            if self.writer is not None:
                self.writer.flush()     # the files as described
            if self.calendar is not None:
                self.calendar.run_before_quitting()
            if self.backup is not None:
                self.backup.close()
            self.db.close()
        Adw.Application.do_shutdown(self)
        # Its last window closed, GApplication still runs once whatever is
        # due in the main loop: every timer that came due while the lines
        # above were waiting, the database now closed. Not after quit().
        self.quit()

    def do_activate(self):
        """Launched by D-Bus (GNOME's application grid, Software…):
        the window already open, else the usual first one."""
        self.start()

    def set_locked(self, locked: bool) -> None:
        """Nothing but quitting (and locking) while Carnet is locked:
        no preferences over the lock window, no other window."""
        for name in UNLOCKED_ONLY:
            action = self.lookup_action(name)
            if action is not None:
                action.set_enabled(not locked)

    def do_command_line(self, command_line):
        options = command_line.get_options_dict()
        value = options.lookup_value('project', GLib.VariantType.new('i'))
        self.start(value.get_int32() if value is not None else None)
        return 0

    def start(self, project_id: int | None = None) -> None:
        """Ask for the password if Carnet is locked, then open."""
        if self.guard.locked:
            for window in self.get_windows():
                if isinstance(window, LockWindow):
                    window.present()
            return
        if self.guard.enabled and not self.get_windows():
            self.guard.lock(then=lambda: self._start(project_id))
            return
        self._start(project_id)

    def _start(self, project_id: int | None = None) -> None:
        """Open the requested project or, failing that, today's one.

        With no request, the project in progress is opened directly when
        there is exactly one. With several (or none) the project manager
        shows them, those in progress first.
        """
        project = None
        if project_id is not None:
            project = self.db.get_project(project_id)
            if project is None:
                print(f'carnet: no project with id {project_id}',
                      file=sys.stderr)
        elif self._main_window() is not None:
            self._main_window().present()
            return
        else:
            active = self.db.active_projects(date.today().isoformat())
            if len(active) == 1:
                project = active[0]

        if project is not None:
            self.open_project(project)
        else:
            self.show_manager()

    def _main_window(self) -> Gtk.Window | None:
        """A window of Carnet already open (the lock window is not one)."""
        for window in self.get_windows():
            if not isinstance(window, LockWindow):
                return window
        return None

    def _replace_windows(self, new_window: Gtk.Window) -> None:
        """Show `new_window`, then close the others (flushing their work)."""
        old_windows = [w for w in self.get_windows()
                       if w is not new_window
                       and not isinstance(w, LockWindow)]
        new_window.present()
        for window in old_windows:
            dashboard = getattr(window, 'dashboard', None)
            if dashboard is not None:
                # A dialog left open would close alone, not its window.
                dashboard.close_storage()
                dashboard.close_documents()
                window.close_dialogs()
            window.close()

    def open_project(self, project: Project) -> None:
        window = CarnetWindow(application=self, project=project)
        remember_size(window, self.db, 'project_window',
                      maximized_first=True)
        self.guard.watch(window)
        self._replace_windows(window)

    def show_manager(self) -> ProjectManagerWindow:
        """Show the project manager (replacing any project window)."""
        for window in self.get_windows():
            if isinstance(window, ProjectManagerWindow):
                window.refresh()
                window.present()
                return window
        manager = ProjectManagerWindow(application=self)
        remember_size(manager, self.db, 'manager_window')
        self.guard.watch(manager)
        self._replace_windows(manager)
        return manager

    def on_shortcuts_action(self, *args) -> None:
        builder = Gtk.Builder.new_from_resource(
            '/io/github/erwanbr/Carnet/shortcuts-dialog.ui')
        builder.get_object('shortcuts_dialog').present(
            self.props.active_window)

    def on_preferences_action(self, *args) -> None:
        window = self.props.active_window
        dialog = PreferencesDialog(self)
        dashboard = getattr(window, 'dashboard', None)
        if dashboard is not None:
            dialog.connect('closed',
                           lambda _d: (dashboard.exports.show_agencies(),
                                       dashboard.servers_changed()))
        dialog.present(window)

    def flush_windows(self) -> None:
        """Save what is being typed, before synchronising or quitting."""
        for window in self.get_windows():
            if isinstance(window, CarnetWindow):
                window.flush()

    def search(self) -> None:
        """The search, in the open project only: the project manager has
        none but its own field, which filters the projects."""
        window = self.props.active_window
        if not isinstance(window, CarnetWindow):
            return
        SearchDialog(self, window.project).present(window)

    def show_hit(self, hit) -> None:
        """Open what the global search found."""
        project_uuid = hit.project_uuid
        if hit.kind == 'person':
            row = self.db.conn.execute(
                'SELECT p.uuid FROM projects p JOIN project_people l ON '
                'l.project_id = p.id JOIN people x ON x.id = l.person_id '
                'WHERE x.uuid = ? ORDER BY p.updated_at DESC LIMIT 1',
                (hit.uuid,)).fetchone()
            project_uuid = row['uuid'] if row else ''
        window = self._project_window(project_uuid)
        if window is not None:
            GLib.idle_add(lambda: window.show_record(hit.kind, hit.uuid)
                          and False)

    def show_passage(self, passage) -> None:
        """Open what the search by meaning found: the interview at its
        sentence, the note, the media of the caption."""
        window = self._project_window(passage.project)
        if window is None:
            return
        if passage.source == 'transcript':
            from .transcript_window import open_source
            GLib.idle_add(lambda: open_source(
                window, 'transcript', passage.ref, passage.at_ms)
                and False)
        else:
            kind = 'note' if passage.source == 'note' else 'media'
            GLib.idle_add(lambda: window.show_record(kind, passage.ref)
                          and False)

    def _project_window(self, project_uuid: str):
        """The window of a project, opened if need be."""
        project = self.db.find_project_by_uuid(project_uuid) \
            if project_uuid else None
        if project is None:
            return None
        window = next((w for w in self.get_windows()
                       if isinstance(w, CarnetWindow)
                       and w.project.uuid == project.uuid), None)
        if window is None:
            self.open_project(project)
            window = next(w for w in self.get_windows()
                          if isinstance(w, CarnetWindow)
                          and w.project.uuid == project.uuid)
        window.present()
        return window

    def _sweep(self) -> bool:
        if self.writer is not None and self.db is not None:
            self.writer.sweep()
        return GLib.SOURCE_CONTINUE

    def _on_mount_added(self, _monitor, mount) -> None:
        """A disk plugged in: what its photos lack is written at once,
        not at the next sweep (Carnet may be closed before), and those
        that waited for it are sent. Not for a server: the sending mounts
        it itself, and would start again after each failure."""
        if self.writer is not None and self.db is not None:
            self.writer.sweep_soon()
        if self.cloud is not None and mount.get_root().is_native():
            self.cloud.soon()

    def _taken_from_files(self, projects: set[str], people: bool) -> None:
        """Media took what their files already said (written by another
        program): shown again, as after a synchronisation."""
        from .sync import SyncReport
        report = SyncReport()
        report.changed = {(uuid, 'media') for uuid in projects}
        if people:
            report.changed.add(('', 'people'))
        for window in list(self.get_windows()):
            if isinstance(window, CarnetWindow):
                window.synced(report)

    def write_synced(self, report) -> None:
        """Captions, ratings… given on another computer: into the files
        of this one too (when written automatically)."""
        media = getattr(report, 'media_written', None)
        if media and self.writer is not None and self.db is not None and \
                self.db.get_setting('write_metadata_auto', '1') == '1':
            if self.cloud is not None:  # never into a mirror's files
                media = self.cloud.own_files(set(media))
            self.writer.request(media)
        if self.writer is not None:
            self.writer.sweep_soon()    # a person renamed over there…

    def on_synced(self, report) -> None:
        """Other machines changed things: show them."""
        if self.cloud is not None:
            self.cloud.link_mirrors()   # new projects: their media here
            self.cloud.place_soon()     # their files, in this one's folders
        self.write_synced(report)
        for window in list(self.get_windows()):
            if isinstance(window, CarnetWindow):
                window.synced(report)
            elif isinstance(window, ProjectManagerWindow):
                window.refresh()

    def on_calendar_changes(self, items: list) -> None:
        """Events moved or tasks ticked in GNOME's calendar (on the phone,
        say) were changed here too: show it."""
        if len(items) == 1:
            message = (_('Task changed from the calendar: %s')
                       if items[0].kind == TASK
                       else _('Event moved from the calendar: %s')
                       ) % items[0].title
        else:
            message = ngettext(
                '%d change brought back from the calendar',
                '%d changes brought back from the calendar',
                len(items)) % len(items)
        projects = {item.project_id for item in items}
        for window in list(self.get_windows()):
            if isinstance(window, CarnetWindow):
                if window.project.id in projects:
                    window.dashboard.refresh()
                window.toast(message)
            elif isinstance(window, ProjectManagerWindow):
                window.refresh()
                window.toast(message)

    def on_about_action(self, *args) -> None:
        about = Adw.AboutDialog(
            application_name='Carnet',
            application_icon=APP_ID,
            developer_name='Erwan Briand',
            version='0.1.0',
            # Translators: Replace "translator-credits" with your
            # name/username, and optionally an email or URL.
            translator_credits=_('translator-credits'),
            developers=['Erwan Briand'],
            copyright='© 2026 Erwan Briand')
        about.present(self.props.active_window)

    def create_action(self, name, callback, shortcuts=None) -> None:
        """Add an application action.

        Args:
            name: the name of the action
            callback: the function to be called when the action is
              activated
            shortcuts: an optional list of accelerators
        """
        action = Gio.SimpleAction.new(name, None)
        action.connect('activate', callback)
        self.add_action(action)
        if shortcuts:
            self.set_accels_for_action(f'app.{name}', shortcuts)
