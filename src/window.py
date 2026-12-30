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
from .map_page import MapPage
from .media_page import MediaPage
from .notes_page import NotesPage
from .people_page import PeoplePage
from .project_dialog import ProjectDialog


@Gtk.Template(resource_path='/io/github/erwanbr/Carnet/window.ui')
class CarnetWindow(Adw.ApplicationWindow):
    """The project window: Dashboard, Media, Maps, Budget, Notes, Files.

    Alt+1 to Alt+6 switch between the tabs.
    """

    __gtype_name__ = 'CarnetWindow'

    narrow = Gtk.Template.Child()
    stack = Gtk.Template.Child()
    header_bar = Gtk.Template.Child()
    view = Gtk.Template.Child()
    toast_overlay = Gtk.Template.Child()
    checks_button = Gtk.Template.Child()
    checks_count = Gtk.Template.Child()

    def __init__(self, project: Project, **kwargs):
        super().__init__(**kwargs)
        self.project = project
        self._dialogs: dict[Gtk.Widget, Adw.Dialog] = {}    # see _over
        self.set_title(project.title)
        app = self.get_application()
        if getattr(app, 'activity', None) is not None:
            self.header_bar.pack_end(ActivityButton(app.activity))

        self.budget = BudgetPage(self)
        self.notes = NotesPage(self)
        self.files = FilesPage(self)        # in a dialog (open_files)
        self.media = MediaPage(self)
        self.people = PeoplePage(self)      # in a dialog (open_people)
        # After the media: it shows them, on the day of the dashboard.
        self.map = MapPage(self)
        self.dashboard = DashboardPage(self)
        self.export = self.dashboard.exports
        # Shown from the dashboard (Storage & Cloud).
        self.cloud = CloudPage(self)
        self.dashboard.follow_cloud(self.cloud)
        pages = (
            (self.dashboard, 'dashboard', _('Dashboard'),
             'view-grid-symbolic'),
            (self.media, 'media', _('Media'), 'camera-photo-symbolic'),
            (self.map, 'maps', _('Maps'), 'mark-location-symbolic'),
            (self.budget, 'budget', _('Budget'), 'carnet-wallet-symbolic'),
            (self.notes, 'notes', _('Notes'), 'document-edit-symbolic'),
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
        for signal, narrow in (('apply', True), ('unapply', False)):
            self.narrow.connect(signal, lambda _bp, n=narrow: (
                self.dashboard.set_narrow(n), self.map.set_narrow(n)))

        edit = Gio.SimpleAction(name='edit-project')
        edit.connect('activate', lambda *_args: self.edit_project())
        self.add_action(edit)
        border = Gio.SimpleAction(name='border')
        # Nothing recorded meanwhile: the project may leave the computer.
        border.connect('activate', lambda *_args: self.notes.settle(
            lambda: BorderDialog(self).present(self)))
        self.add_action(border)
        # Someone starts talking: one click (or Ctrl+T) from any tab.
        talk = Gio.SimpleAction(name='interpreter')
        talk.connect('activate', lambda *_args: self.open_interpreter())
        self.add_action(talk)
        checks = Gio.SimpleAction(name='checks')
        checks.connect('activate', lambda *_args: self.media.open_checks())
        self.add_action(checks)
        self.connect('close-request', self._on_close_request)
        # Nothing focused at first: the summary would show up selected.
        self.connect('map', lambda _win: GLib.idle_add(self._unfocus))

    def show_checks(self, count: int) -> None:
        """On the button of the checks, always there: how many media are
        to check."""
        self.checks_count.set_label(str(count))
        self.checks_count.set_visible(count > 0)
        self.checks_button.set_tooltip_text(
            ngettext('%d to check', '%d to check', count) % count
            if count else _('Checks'))

    def open_interpreter(self, person=None) -> None:
        """In the Notes, with someone if known."""
        self.notes.interpret(person)

    def show_bars(self, shown: bool) -> None:
        """The tabs and the buttons over them."""
        self.view.set_reveal_top_bars(shown)
        self.view.set_reveal_bottom_bars(shown)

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
            self.open_files()
            if stored is not None:
                self.files.open_folder(stored.folder_id)
                self.files.search.set_text(stored.name)
        elif kind == 'media':
            item = db.record_by_uuid(Media, 'media', uuid)
            self.stack.set_visible_child_name('media')
            if item is not None:
                self.media.select_uuid(uuid)
        elif kind == 'person':
            self.open_people()
            self.people.edit_uuid(uuid)

    def show_on_map(self, day: str | None) -> None:
        """The Maps tab, on a day (None: every day)."""
        self.stack.set_visible_child_name('maps')
        self.map.set_day(day)

    def open_people(self) -> None:
        """The people of the project, over any tab."""
        self._over(self.people, _('People'), 760)

    def close_people(self) -> None:
        self._close_over(self.people)

    def open_files(self) -> None:
        """The files of the project, over any tab."""
        self._over(self.files, _('Files'), 860)

    def close_dialogs(self) -> None:
        """Before the window closes: a dialog left open would close alone,
        not its window."""
        for page in list(self._dialogs):
            self._close_over(page)

    def _over(self, page: Gtk.Widget, title: str, width: int) -> None:
        """A page without a tab, in a dialog. What it says in passing is
        said there, not behind."""
        if page.get_root() is not None:
            return                      # already shown
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        dialog = Adw.Dialog(
            title=title, content_width=width, content_height=640,
            child=Adw.ToastOverlay(child=view))
        self._dialogs[page] = dialog

        def closed(_dialog) -> None:
            # The page outlives the dialog: it is taken back.
            view.set_content(None)
            if self._dialogs.get(page) is dialog:
                del self._dialogs[page]
        dialog.connect('closed', closed)
        dialog.present(self)

    def _close_over(self, page: Gtk.Widget) -> None:
        if page in self._dialogs:
            self._dialogs.pop(page).force_close()

    def show_person(self, person_id: int) -> None:
        """The media where someone appears."""
        self.close_people()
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
        overlay = self.toast_overlay
        if self._dialogs:
            overlay = list(self._dialogs.values())[-1].get_child()
        overlay.add_toast(toast)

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
        if self.notes.recording is not None:
            self.notes.settle(self.close)   # the memo kept, then closed
            return True
        self.notes.settle(lambda: None)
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
