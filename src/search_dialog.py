# search_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Search everywhere (Ctrl+Shift+F): every project, every kind of record."""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import Adw, GLib, Gtk

from .search_index import MARK_END, MARK_START, Hit, SearchIndex

ICONS = {'project': 'folder-documents-symbolic',
         'note': 'document-edit-symbolic',
         'agenda': 'x-office-calendar-symbolic',
         'transaction': 'carnet-wallet-symbolic',
         'file': 'folder-symbolic',
         'media': 'camera-photo-symbolic',
         'person': 'avatar-default-symbolic'}
DELAY_MS = 200


def kind_label(kind: str) -> str:
    return {'project': _('Project'), 'note': _('Note'),
            'agenda': _('Agenda'), 'transaction': _('Budget'),
            'file': _('File'), 'media': _('Media'),
            'person': _('Person')}[kind]


def _markup(snippet: str) -> str:
    text = GLib.markup_escape_text(snippet.replace('\n', ' '))
    return text.replace(MARK_START, '<b>').replace(MARK_END, '</b>')


class SearchDialog(Adw.Dialog):
    """Type, see what matches, pick one: Carnet opens it."""

    def __init__(self, app, **kwargs):
        super().__init__(title=_('Search Everywhere'), content_width=640,
                         content_height=620, **kwargs)
        self.app = app
        self.index = SearchIndex(app.db)
        self._source = 0
        self.entry = Gtk.SearchEntry(
            hexpand=True, placeholder_text=_('Notes, captions, people, '
                                             'places, budget, files…'))
        self.entry.connect('search-changed', self._on_changed)
        self.entry.connect('activate', lambda _e: self._activate_first())
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'],
                                valign=Gtk.Align.START)
        self.list.connect('row-activated', self._on_row)
        self.status = Adw.StatusPage(icon_name='edit-find-symbolic',
                                     title=_('Search Every Project'),
                                     vexpand=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=12, margin_start=12,
                      margin_end=12)
        box.append(self.list)
        self.scroll = Gtk.ScrolledWindow(child=box, vexpand=True,
                                         visible=False)
        header = Adw.HeaderBar(title_widget=self.entry)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(self.scroll)
        content.append(self.status)
        toolbar = Adw.ToolbarView(content=content)
        toolbar.add_top_bar(header)
        self.set_child(toolbar)
        self.set_focus(self.entry)

    def _on_changed(self, _entry) -> None:
        if self._source:
            GLib.source_remove(self._source)
        self._source = GLib.timeout_add(DELAY_MS, self._search)

    def _search(self) -> bool:
        self._source = 0
        text = self.entry.get_text().strip()
        hits = self.index.search(text) if text else []
        self.list.remove_all()
        for hit in hits:
            self.list.append(self._row(hit))
        self.scroll.set_visible(bool(hits))
        self.status.set_visible(not hits)
        self.status.set_title(_('No Results') if text
                              else _('Search Every Project'))
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _row(hit: Hit) -> Adw.ActionRow:
        where = kind_label(hit.kind)
        if hit.project_title and hit.kind != 'project':
            where = f'{where} · {hit.project_title}'
        row = Adw.ActionRow(title=GLib.markup_escape_text(
            hit.title or '—'), activatable=True, subtitle_lines=2)
        snippet = _markup(hit.snippet).strip()
        row.set_subtitle(f'{GLib.markup_escape_text(where)}'
                         + (f' — {snippet}' if snippet else ''))
        row.add_prefix(Gtk.Image(icon_name=ICONS[hit.kind]))
        row.hit = hit
        return row

    def _activate_first(self) -> None:
        row = self.list.get_row_at_index(0)
        if row is not None:
            self._on_row(self.list, row)

    def _on_row(self, _list, row) -> None:
        hit: Hit = row.hit
        self.close()
        self.app.show_hit(hit)
