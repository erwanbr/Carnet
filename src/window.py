# window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Main window of an opened project."""

from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from .covers import set_avatar_cover
from .dates import format_period
from .db import Project

SAVE_DELAY_MS = 600   # wait for a pause in typing before saving


@Gtk.Template(resource_path='/io/github/erwanbr/Carnet/window.ui')
class CarnetWindow(Adw.ApplicationWindow):
    """The project window, with its purpose line along the bottom."""

    __gtype_name__ = 'CarnetWindow'

    window_title = Gtk.Template.Child()
    project_avatar = Gtk.Template.Child()
    project_name = Gtk.Template.Child()
    summary_entry = Gtk.Template.Child()

    def __init__(self, project: Project, **kwargs):
        super().__init__(**kwargs)
        self.project = project
        self._save_source = 0

        self.window_title.set_title(project.title)
        self.window_title.set_subtitle(
            format_period(project.start_date, project.end_date))
        self.project_name.set_label(project.title)
        set_avatar_cover(self.project_avatar, project.cover_path)

        self.summary_entry.set_text(project.summary)
        self.summary_entry.connect('changed', self._on_summary_changed)
        self.connect('close-request', self._on_close_request)

    def _on_summary_changed(self, _entry) -> None:
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(SAVE_DELAY_MS,
                                             self._save_summary)

    def _save_summary(self) -> bool:
        self._save_source = 0
        summary = self.summary_entry.get_text()
        if summary != self.project.summary:
            self.get_application().db.set_summary(self.project.id, summary)
            self.project.summary = summary
        return GLib.SOURCE_REMOVE

    def _on_close_request(self, _window) -> bool:
        """Do not lose a summary typed just before closing."""
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_summary()
        return False
