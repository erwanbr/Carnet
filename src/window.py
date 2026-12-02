# window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Window of an opened project: one tab per part of the work."""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from .budget_page import BudgetPage
from .dashboard import DashboardPage
from .db import Database, Project
from .files_page import FilesPage
from .notes_page import NotesPage
from .project_dialog import ProjectDialog


@Gtk.Template(resource_path='/io/github/erwanbr/Carnet/window.ui')
class CarnetWindow(Adw.ApplicationWindow):
    """The project window: Dashboard, Media, Budget, Notes, People, Files.

    Alt+1 to Alt+6 switch between the tabs.
    """

    __gtype_name__ = 'CarnetWindow'

    narrow = Gtk.Template.Child()
    stack = Gtk.Template.Child()
    toast_overlay = Gtk.Template.Child()

    def __init__(self, project: Project, **kwargs):
        super().__init__(**kwargs)
        self.project = project
        self.set_title(project.title)

        self.dashboard = DashboardPage(self)
        self.budget = BudgetPage(self)
        self.notes = NotesPage(self)
        self.files = FilesPage(self)
        pages = (
            (self.dashboard, 'dashboard', _('Dashboard'),
             'view-grid-symbolic'),
            (self._coming_later(
                'camera-photo-symbolic', _('Media'),
                _('Importing the photos and videos of the memory cards '
                  'is coming in a next version.')),
             'media', _('Media'), 'camera-photo-symbolic'),
            (self.budget, 'budget', _('Budget'), 'carnet-wallet-symbolic'),
            (self.notes, 'notes', _('Notes'), 'document-edit-symbolic'),
            (self._coming_later(
                'system-users-symbolic', _('People'),
                _('The people you interview will be listed here in a '
                  'next version.')),
             'people', _('People'), 'system-users-symbolic'),
            (self.files, 'files', _('Files'), 'folder-symbolic'),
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
        vertical = GObject.Value(Gtk.Orientation, Gtk.Orientation.VERTICAL)
        self.narrow.add_setter(self.dashboard.columns, 'orientation',
                               vertical)
        self.narrow.connect('apply',
                            lambda _bp: self.dashboard.set_narrow(True))
        self.narrow.connect('unapply',
                            lambda _bp: self.dashboard.set_narrow(False))

        edit = Gio.SimpleAction(name='edit-project')
        edit.connect('activate', lambda *_args: self.edit_project())
        self.add_action(edit)
        self.connect('close-request', self._on_close_request)
        # Nothing focused at first: the summary would show up selected.
        self.connect('map', lambda _win: GLib.idle_add(self._unfocus))

    def _unfocus(self) -> bool:
        self.set_focus(None)
        return GLib.SOURCE_REMOVE

    @property
    def db(self) -> Database:
        return self.get_application().db

    @staticmethod
    def _coming_later(icon: str, title: str,
                      description: str) -> Adw.StatusPage:
        return Adw.StatusPage(icon_name=icon, title=title,
                              description=description)

    def _show_page(self, _widget, _args, name: str) -> bool:
        self.stack.set_visible_child_name(name)
        return True

    def toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast(title=message))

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

    def _on_close_request(self, _window) -> bool:
        """Do not lose what was typed just before closing."""
        self.dashboard.flush()
        self.notes.flush()
        return False
