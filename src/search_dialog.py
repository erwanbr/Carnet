# search_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Search (Ctrl+Shift+F): every kind of record, by the words typed and,
below, by their meaning (see `meaning`): the passages of the interviews
and notes, and the captions of the media, nearest the question, in any
language. In the open project only (the project manager has no
search but its own field)."""

from __future__ import annotations

import queue
import threading
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, Gtk

from . import meaning, transcription
from .search_index import Hit, SearchIndex, snippet_markup
from .transcription import timestamp
from .widgets import veil

ICONS = {'project': 'folder-documents-symbolic',
         'note': 'document-edit-symbolic',
         'agenda': 'x-office-calendar-symbolic',
         'transaction': 'carnet-wallet-symbolic',
         'file': 'folder-symbolic',
         'media': 'camera-photo-symbolic',
         'person': 'avatar-default-symbolic',
         'transcript': 'audio-input-microphone-symbolic',
         'caption': 'camera-photo-symbolic'}
DELAY_MS = 200
NEAR = 15                   # passages near in meaning shown
LEAST = 0.25                # nearer than that (below: chance)


def kind_label(kind: str) -> str:
    return {'project': _('Project'), 'note': _('Note'),
            'agenda': _('Agenda'), 'transaction': _('Budget'),
            'file': _('File'), 'media': _('Media'),
            'person': _('Person')}[kind]


class SearchDialog(Adw.Dialog):
    """Type, see what matches, pick one: Carnet opens it."""

    def __init__(self, app, project=None, **kwargs):
        super().__init__(title=_('Search this project') if project
                         else _('Search every project'),
                         content_width=640, content_height=620, **kwargs)
        self.app = app
        self.project = project
        self.index = SearchIndex(app.db)
        self._source = 0
        self._hits: list[Hit] = []
        self.entry = Gtk.SearchEntry(
            hexpand=True, placeholder_text=_('Notes, captions, people, '
                                             'places, budget, files…'))
        self.entry.connect('search-changed', self._on_changed)
        self.entry.connect('activate', lambda _e: self._activate_first())
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'],
                                valign=Gtk.Align.START)
        self.list.connect('row-activated', self._on_row)
        # What is near in meaning, below what has the words.
        self.near_title = Gtk.Label(label=_('Near in meaning'), xalign=0,
                                    css_classes=['heading'], margin_top=6)
        self.near_note = Gtk.Label(xalign=0, wrap=True,
                                   css_classes=['dim-label'])
        self.near_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                     css_classes=['boxed-list'],
                                     valign=Gtk.Align.START)
        self.near_list.connect('row-activated', self._on_near_row)
        self.status = Adw.StatusPage(icon_name='edit-find-symbolic',
                                     vexpand=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=12, margin_start=12,
                      margin_end=12)
        for widget in (self.list, self.near_title, self.near_note,
                       self.near_list):
            box.append(widget)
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

        self._near: _Near | None = None
        self._near_state = ''       # '', 'reading', 'ready', 'failed'
        self._near_found: list | None = None
        self.connect('closed', self._on_closed)
        self._start_near()
        self._show()

    # -- by the words ---------------------------------------------------

    def _on_changed(self, _entry) -> None:
        if self._source:
            GLib.source_remove(self._source)
        self._source = GLib.timeout_add(DELAY_MS, self._search)

    def _search(self) -> bool:
        self._source = 0
        text = self.entry.get_text().strip()
        self._hits = self.index.search(text, project=self.project) \
            if text else []
        self.list.remove_all()
        for hit in self._hits:
            self.list.append(self._row(hit))
        self._near_found = None
        if text and self._near_state == 'ready':
            self._near.ask(text)
        self._show()
        return GLib.SOURCE_REMOVE

    def _show(self) -> None:
        """What is visible, from what was found so far."""
        text = self.entry.get_text().strip()
        near = self._near_state != ''
        self.list.set_visible(bool(self._hits))
        found = self._near_found or []
        self.near_list.remove_all()
        for score, passage in found:
            self.near_list.append(self._near_row(passage))
        self.near_list.set_visible(bool(found))
        note = ''
        if self._near_state == 'reading':
            note = self.near_note.get_label() or _('Getting ready…')
        elif self._near_state == 'failed':
            note = self.near_note.get_label()
        elif self._near_found == []:
            note = _('Nothing near it.')
        self.near_note.set_label(note)
        self.near_note.set_visible(bool(note))
        self.near_title.set_visible(bool(text) and near and (
            bool(found) or bool(note)))
        anything = bool(self._hits) or self.near_title.get_visible()
        self.scroll.set_visible(bool(text) and anything)
        self.status.set_visible(not self.scroll.get_visible())
        if text:
            self.status.set_title(_('No results'))
            self.status.set_description('')
        else:
            self.status.set_title(self.get_title())
            self.status.set_description(
                _('By the words, and by their meaning: interviews, notes '
                  'and captions, in any language') if near else '')

    def _row(self, hit: Hit) -> Adw.ActionRow:
        where = kind_label(hit.kind)
        if hit.project_title and hit.kind != 'project' and \
                self.project is None:
            where = f'{where} · {hit.project_title}'
        row = Adw.ActionRow(title=GLib.markup_escape_text(
            hit.title or '—'), activatable=True, subtitle_lines=2)
        snippet = snippet_markup(hit.snippet).strip()
        row.set_subtitle(f'{GLib.markup_escape_text(where)}'
                         + (f' — {snippet}' if snippet else ''))
        row.add_prefix(Gtk.Image(icon_name=ICONS[hit.kind]))
        row.hit = hit
        return row

    def _activate_first(self) -> None:
        row = self.list.get_row_at_index(0)
        if row is not None:
            self._on_row(self.list, row)
            return
        row = self.near_list.get_row_at_index(0)
        if row is not None:
            self._on_near_row(self.near_list, row)

    def _on_row(self, _list, row) -> None:
        hit: Hit = row.hit
        self.close()
        self.app.show_hit(hit)

    # -- by the meaning -------------------------------------------------

    def _start_near(self) -> None:
        """The model and llama.cpp there: the passages read (their
        vectors computed once, kept on this computer), then each
        question asked."""
        service = getattr(self.app, 'transcriber', None)
        if service is None or meaning.program() is None:
            return
        model = transcription.model_path(
            service.models_folder, meaning.MODEL.name, meaning.MODEL.magic)
        if model is None:
            return
        found = meaning.passages(self.app.db, self.project) \
            if self.project is not None \
            else meaning.all_passages(self.app.db)
        if not found:
            return
        titles = {p.uuid: p.title for p in self.app.db.list_projects()}
        self._titles = titles
        self._near_state = 'reading'
        self._near = _Near(model, service.data_dir / 'meaning.db', found,
                           self)

    def near_reading(self, done: int, total: int) -> bool:
        if self._near_state == 'reading':
            self.near_note.set_label(ngettext(
                'Getting ready: %d of %d passage read',
                'Getting ready: %d of %d passages read', total)
                % (done, total))
            self._show()
        return GLib.SOURCE_REMOVE

    def near_ready(self) -> bool:
        if self._near_state != 'reading':
            return GLib.SOURCE_REMOVE
        self._near_state = 'ready'
        self.near_note.set_label('')
        text = self.entry.get_text().strip()
        if text:
            self._near.ask(text)
        self._show()
        return GLib.SOURCE_REMOVE

    def near_failed(self, error: str) -> bool:
        self._near_state = 'failed'
        self.near_note.set_label(_('The search by meaning could not '
                                   'start: %s') % error)
        self._show()
        return GLib.SOURCE_REMOVE

    def near_found(self, question: str, found: list) -> bool:
        if question != self.entry.get_text().strip():
            return GLib.SOURCE_REMOVE       # another question since
        # A media whose caption has the words is there already.
        shown = {hit.uuid for hit in self._hits if hit.kind == 'media'}
        self._near_found = [
            (score, passage) for score, passage in found
            if not (passage.source == 'caption'
                    and passage.ref in shown)][:NEAR]
        self._show()
        return GLib.SOURCE_REMOVE

    def _near_row(self, passage: meaning.Passage) -> Adw.ActionRow:
        if passage.source == 'transcript':
            where = [passage.title, timestamp(passage.at_ms), passage.who]
        elif passage.source == 'note':
            where = [_('Note'), passage.title]
        else:
            where = [_('Caption'), passage.title]
        if self.project is None:
            where.append(self._titles.get(passage.project, ''))
        row = Adw.ActionRow(
            title=GLib.markup_escape_text(passage.text),
            subtitle=GLib.markup_escape_text(
                ' · '.join(w for w in where if w)),
            activatable=True, title_lines=3, subtitle_lines=1)
        row.add_prefix(self._near_icon(passage))
        row.passage = passage
        return row

    def _near_icon(self, passage: meaning.Passage) -> Gtk.Widget:
        if passage.source == 'caption':
            for extension in ('.jpg', '.png'):
                path = self.app.db.thumbnails_dir / (passage.ref
                                                     + extension)
                if path.is_file():
                    from .map_page import PhotoThumb
                    try:
                        texture = Gdk.Texture.new_from_filename(str(path))
                    except GLib.Error:
                        break
                    thumb = PhotoThumb(48, texture, widest=72)
                    thumb.set_valign(Gtk.Align.CENTER)
                    media = self.app.db.media_by_uuid(passage.ref)
                    veil(thumb, media is not None and media.veiled)
                    box = Gtk.Box(valign=Gtk.Align.CENTER, hexpand=True,
                                  halign=Gtk.Align.CENTER,
                                  overflow=Gtk.Overflow.HIDDEN,
                                  css_classes=['near-thumb'])
                    box.append(thumb)
                    # The words start at the same place on every line.
                    place = Gtk.Box(width_request=72, hexpand=False)
                    place.append(box)
                    return place
        return Gtk.Image(icon_name=ICONS[passage.source])

    def _on_near_row(self, _list, row) -> None:
        passage: meaning.Passage = row.passage
        self.close()
        self.app.show_passage(passage)

    def _on_closed(self, _dialog) -> None:
        if self._near is not None:
            self._near.stop()


class _Near:
    """llama.cpp's server for the time of a search, in a thread that
    lives as long as the dialog (the server ends with the thread that
    started it)."""

    def __init__(self, model, store_path, found, dialog: SearchDialog):
        self._jobs: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._args = (model, store_path, found, dialog)
        threading.Thread(target=self._work, daemon=True).start()

    def ask(self, question: str) -> None:
        self._jobs.put(question)

    def stop(self) -> None:
        self._stop.set()

    def _work(self) -> None:
        model, store_path, found, dialog = self._args
        server = store = None
        try:
            server = meaning.Server(model)
            store = meaning.Store(store_path)
            vectors = meaning.index(
                server, store, found,
                lambda done, total: GLib.idle_add(dialog.near_reading,
                                                  done, total), self._stop)
            if self._stop.is_set():
                return
            GLib.idle_add(dialog.near_ready)
            while not self._stop.is_set():
                try:
                    question = self._jobs.get(timeout=0.5)
                except queue.Empty:
                    continue
                while not self._jobs.empty():   # only the last one
                    question = self._jobs.get_nowait()
                query = server.embed([question], meaning.QUERY)[0]
                GLib.idle_add(dialog.near_found, question,
                              meaning.nearest(query, found, vectors,
                                              least=LEAST))
        except meaning.MeaningError as error:
            GLib.idle_add(dialog.near_failed, str(error))
        finally:
            if store is not None:
                store.close()
            if server is not None:
                server.stop()
