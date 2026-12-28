# window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Window of an opened project: one tab per part of the work."""

from __future__ import annotations

from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .activity import ActivityButton
from .cloud_page import CloudPage
from .border import BorderDialog
from .budget_page import BudgetPage
from .dashboard import DashboardPage
from .db import (AgendaItem, Database, Media, Note, Project, StoredFile,
                 Transaction)
from .files_page import FilesPage
from .media_page import MediaPage
from .notes_page import NotesPage
from .people_page import PeoplePage
from .project_dialog import ProjectDialog


@Gtk.Template(resource_path='/io/github/erwanbr/Carnet/window.ui')
class CarnetWindow(Adw.ApplicationWindow):
    """The project window: Dashboard, Map, Media, Budget, Notes, People, Files.

    Alt+1 to Alt+7 switch between the tabs.
    """

    __gtype_name__ = 'CarnetWindow'

    narrow = Gtk.Template.Child()
    stack = Gtk.Template.Child()
    header_bar = Gtk.Template.Child()
    toast_overlay = Gtk.Template.Child()
    checks_button = Gtk.Template.Child()
    checks_count = Gtk.Template.Child()

    def __init__(self, project: Project, **kwargs):
        super().__init__(**kwargs)
        self.project = project
        self.set_title(project.title)
        app = self.get_application()
        if getattr(app, 'activity', None) is not None:
            self.header_bar.pack_end(ActivityButton(app.activity))

        self.budget = BudgetPage(self)
        self.notes = NotesPage(self)
        self.files = FilesPage(self)
        self.media = MediaPage(self)
        self.people = PeoplePage(self)
        # After the media: its map shows them.
        self.dashboard = DashboardPage(self)
        self.map = self.dashboard.map
        self.export = self.dashboard.exports
        self.cloud = CloudPage(self)
        pages = (
            (self.dashboard, 'dashboard', _('Dashboard'),
             'view-grid-symbolic'),
            (self.media, 'media', _('Media'), 'camera-photo-symbolic'),
            (self.budget, 'budget', _('Budget'), 'carnet-wallet-symbolic'),
            (self.notes, 'notes', _('Notes'), 'document-edit-symbolic'),
            (self.people, 'people', _('People'), 'system-users-symbolic'),
            (self.files, 'files', _('Files'), 'folder-symbolic'),
            (self.cloud, 'cloud', _('Cloud'), 'network-server-symbolic'),
        )
        shortcuts = Gtk.ShortcutController(
            scope=Gtk.ShortcutScope.MANAGED)
        for number, (page, name, title, icon) in enumerate(pages, start=1):
            self.stack.add_titled_with_icon(page, name, title, icon)
            shortcuts.add_shortcut(Gtk.Shortcut(
                trigger=Gtk.ShortcutTrigger.parse_string(f'<alt>{number}'),
                action=Gtk.CallbackAction.new(self._show_page, name)))
        self.add_controller(shortcuts)
        self.stack.set_hhomogeneous(False)

        # Narrow window: the dashboard shows its two columns one above the
        # other (and the switcher moves to the bottom, see window.ui).
        self.narrow.connect('apply',
                            lambda _bp: self.dashboard.set_narrow(True))
        self.narrow.connect('unapply',
                            lambda _bp: self.dashboard.set_narrow(False))

        edit = Gio.SimpleAction(name='edit-project')
        edit.connect('activate', lambda *_args: self.edit_project())
        self.add_action(edit)
        border = Gio.SimpleAction(name='border')
        border.connect('activate', lambda *_args: BorderDialog(self).present(
            self))
        self.add_action(border)
        # Someone starts talking: one click (or Ctrl+T) from any tab.
        talk = Gio.SimpleAction(name='interpreter')
        talk.connect('activate', lambda *_args: self.open_interpreter())
        self.add_action(talk)
        checks = Gio.SimpleAction(name='checks')
        checks.connect('activate', lambda *_args: self.media.open_checks())
        self.add_action(checks)
        self.interpreter = None
        self.connect('close-request', self._on_close_request)
        # Nothing focused at first: the summary would show up selected.
        self.connect('map', lambda _win: GLib.idle_add(self._unfocus))

    def show_checks(self, count: int) -> None:
        """On the button of the checks, always there: how many videos and
        sounds are to check."""
        self.checks_count.set_label(str(count))
        self.checks_count.set_visible(count > 0)
        self.checks_button.set_tooltip_text(
            ngettext('%d video or sound to check',
                     '%d videos and sounds to check', count) % count
            if count else _('Checks of the videos and sounds'))

    def open_interpreter(self, person=None) -> None:
        from .interpreter_window import open_interpreter
        open_interpreter(self, person)

    def _unfocus(self) -> bool:
        self.set_focus(None)
        return GLib.SOURCE_REMOVE

    @property
    def db(self) -> Database:
        return self.get_application().db

    @property
    def thumbnails_dir(self) -> Path:
        """Thumbnails of the media: they belong to this machine."""
        return self.db.thumbnails_dir

    def people_changed(self, from_media: bool = False) -> None:
        """People were added, edited or removed: update every tab."""
        self.people.refresh()
        self.dashboard.refresh()
        if not from_media:
            self.media.refresh()

    def show_record(self, kind: str, uuid: str) -> None:
        """Show a record found by the global search."""
        db = self.db
        if kind == 'project':
            self.stack.set_visible_child_name('dashboard')
        elif kind == 'note':
            note = db.record_by_uuid(Note, 'notes', uuid)
            self.stack.set_visible_child_name('notes')
            if note is not None:
                self.notes.search.set_text('')
                self.notes.refresh(note.id)
        elif kind == 'agenda':
            item = db.record_by_uuid(AgendaItem, 'agenda', uuid)
            self.stack.set_visible_child_name('dashboard')
            if item is not None:
                self.dashboard.show_item(item)
        elif kind == 'transaction':
            line = db.record_by_uuid(Transaction, 'transactions', uuid)
            self.stack.set_visible_child_name('budget')
            if line is not None:
                self.budget.open_line(line)
        elif kind == 'file':
            stored = db.record_by_uuid(StoredFile, 'files', uuid)
            self.stack.set_visible_child_name('files')
            if stored is not None:
                self.files.open_folder(stored.folder_id)
                self.files.search.set_text(stored.name)
        elif kind == 'media':
            item = db.record_by_uuid(Media, 'media', uuid)
            self.stack.set_visible_child_name('media')
            if item is not None:
                self.media.select_uuid(uuid)
        elif kind == 'person':
            self.stack.set_visible_child_name('people')
            self.people.edit_uuid(uuid)

    def show_person(self, person_id: int) -> None:
        self.stack.set_visible_child_name('media')
        self.media.show_person(person_id)

    def _show_page(self, _widget, _args, name: str) -> bool:
        self.stack.set_visible_child_name(name)
        return True

    def toast(self, message: str, button: str = '', action=None) -> None:
        """Say something in passing; `button` calls `action`."""
        toast = Adw.Toast(title=message, use_markup=False)
        if button:
            toast.set_button_label(button)
            toast.connect('button-clicked', lambda _t: action())
        self.toast_overlay.add_toast(toast)

    # -- project metadata -------------------------------------------------

    def edit_project(self) -> None:
        ProjectDialog(self.db, self._save_project,
                      project=self.project).present(self)

    def _save_project(self, project: Project) -> None:
        previous = self.project
        self.db.save_project(project)
        if previous.cover_path != project.cover_path:
            self.db.remove_cover(previous.cover_path)
        self.project = project
        self.set_title(project.title)
        self.dashboard.refresh()
        self.notes.refresh()
        self.media.refresh()

    def flush(self) -> None:
        """Save what is waiting to be saved."""
        self.dashboard.flush()
        self.notes.flush()
        self.media.panel.flush()

    def _on_close_request(self, _window) -> bool:
        """Do not lose what was typed just before closing."""
        self.flush()
        return False

    def synced(self, report) -> None:
        """Another machine changed this project: show its changes."""
        uuid = self.project.uuid
        if uuid in report.deleted_projects:
            app = self.get_application()
            app.show_manager().toast(
                _('“%s” was deleted on another computer')
                % self.project.title)
            return
        kinds = {kind for project, kind in report.changed
                 if project == uuid}
        people = ('', 'people') in report.changed
        if not kinds and not people:
            return
        fresh = self.db.find_project_by_uuid(uuid)
        if fresh is None:
            return
        self.project = fresh
        self.set_title(fresh.title)
        if kinds & {'project', 'agenda'} or people:
            self.dashboard.refresh()
        if 'transaction' in kinds:
            self.budget.refresh()
        if 'note' in kinds:
            self.notes.flush()
            self.notes.refresh()
        if kinds & {'folder', 'file'}:
            self.files.refresh()
        if 'media' in kinds or 'project' in kinds or people:
            self.media.refresh()
        if kinds & {'sound', 'video'}:
            self.media.checks_synced()
        if kinds & {'media', 'pin', 'file'}:
            self.map.refresh()
        if people or 'project' in kinds or 'media' in kinds:
            self.people.refresh()
        self.dashboard.evening_changed()    # notes, media, a track
