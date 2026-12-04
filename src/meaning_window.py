# meaning_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What was said in a reportage, searched by its meaning (see
`meaning`): a question in any language, the nearest passages of the
interviews and notes."""

from __future__ import annotations

import queue
import threading
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk, Pango

from . import meaning, transcription
from .facts_window import open_source
from .transcription import timestamp
from .widgets import remember_size


class MeaningWindow(Adw.Window):
    """A question, and what answers it."""

    def __init__(self, window):
        super().__init__(application=window.get_application(),
                         transient_for=window, modal=False,
                         default_width=820, default_height=720,
                         title=_('What was said'))
        self.window = window
        remember_size(self, window.db, 'meaning_window')
        app = window.get_application()
        service = app.transcriber
        self.model = transcription.model_path(
            service.models_folder, meaning.MODEL.name, meaning.MODEL.magic)
        self.store_path = service.data_dir / 'meaning.db'
        self.work_dir = service.data_dir
        self.passages = meaning.passages(window.db, window.project)
        self._jobs: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._ready = False

        header = Adw.HeaderBar()
        self.title_widget = Adw.WindowTitle(title=_('What was said'))
        header.set_title_widget(self.title_widget)
        self.search = Gtk.SearchEntry(
            hexpand=True, placeholder_text=_('Who spoke of the price of '
                                             'millet?'))
        self.search.connect('activate', lambda _e: self._ask())
        self.bar = Gtk.ProgressBar(visible=False, margin_top=6)
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=12,
                      margin_bottom=6, margin_start=12, margin_end=12)
        top.append(self.search)
        top.append(self.bar)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'])
        self.list.connect('row-activated', self._open)
        self.status = Adw.StatusPage(icon_name='system-search-symbolic')
        self.stack = Gtk.Stack()
        self.stack.add_named(Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=780, child=self.list,
                            margin_top=12, margin_bottom=18,
                            margin_start=12, margin_end=12),
            hscrollbar_policy=Gtk.PolicyType.NEVER), 'list')
        self.stack.add_named(self.status, 'status')
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.append(Adw.Clamp(maximum_size=780, child=top))
        content.append(self.stack)
        self.stack.set_vexpand(True)
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(header)
        self.set_content(view)
        self.connect('close-request', self._on_close)
        if not self._can_start():
            return
        self._say(_('Reading the interviews and notes…'), '')
        self.search.set_sensitive(False)
        threading.Thread(target=self._work, daemon=True).start()

    def _can_start(self) -> bool:
        if self.model is None:
            self._say(_('The model is not downloaded'),
                      _('Download %s in Preferences › AI models.')
                      % meaning.MODEL.title)
        elif meaning.program() is None:
            self._say(_('llama.cpp is not installed'),
                      _('Install the package llama.cpp-tools.'))
        elif not self.passages:
            self._say(_('Nothing said or written yet'),
                      _('Transcribe the interviews, write notes: they can '
                        'then be searched by their meaning.'))
        else:
            return True
        self.search.set_sensitive(False)
        return False

    def _say(self, title: str, text: str) -> None:
        self.status.set_title(title)
        self.status.set_description(text)
        self.stack.set_visible_child_name('status')

    # -- the worker: the server, the vectors, the questions -------------

    def _work(self) -> None:
        server = store = None
        try:
            server = meaning.Server(self.model, self.work_dir)
            store = meaning.Store(self.store_path)
            vectors = meaning.index(
                server, store, self.passages,
                lambda done, total: GLib.idle_add(self._indexing, done,
                                                  total), self._stop)
            GLib.idle_add(self._indexed)
            while not self._stop.is_set():
                try:
                    question = self._jobs.get(timeout=0.5)
                except queue.Empty:
                    continue
                query = server.embed([question], meaning.QUERY)[0]
                found = meaning.nearest(query, self.passages, vectors)
                GLib.idle_add(self._show, question, found)
        except meaning.MeaningError as error:
            GLib.idle_add(self._failed, str(error))
        finally:
            if store is not None:
                store.close()
            if server is not None:
                server.stop()

    def _indexing(self, done: int, total: int) -> bool:
        self.bar.set_visible(True)
        self.bar.set_fraction(done / total if total else 1)
        self.bar.set_text(ngettext('%d sentence read', '%d sentences read',
                                   done) % done)
        return GLib.SOURCE_REMOVE

    def _indexed(self) -> bool:
        self.bar.set_visible(False)
        self.search.set_sensitive(True)
        self.search.grab_focus()
        count = len(self.passages)
        self.title_widget.set_subtitle(ngettext(
            '%d sentence', '%d sentences', count) % count)
        self._say(_('Ask what was said'),
                  _('In your words, in any language: the nearest passages '
                    'of the interviews and notes come first.'))
        return GLib.SOURCE_REMOVE

    def _failed(self, error: str) -> bool:
        self.bar.set_visible(False)
        self._say(_('The search could not start'), error)
        return GLib.SOURCE_REMOVE

    def _ask(self) -> None:
        question = self.search.get_text().strip()
        if question:
            self._jobs.put(question)

    def _show(self, question: str, found: list) -> bool:
        if question != self.search.get_text().strip():
            return GLib.SOURCE_REMOVE       # another question since
        self.list.remove_all()
        if not found:
            self._say(_('Nothing near it'), _('Try other words.'))
            return GLib.SOURCE_REMOVE
        for score, passage in found:
            self.list.append(self._row(score, passage))
        self.stack.set_visible_child_name('list')
        return GLib.SOURCE_REMOVE

    def _row(self, score: float, passage: meaning.Passage) -> Gtk.Widget:
        row = Gtk.ListBoxRow(activatable=True)
        row.passage = passage
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3,
                      margin_top=8, margin_bottom=8, margin_start=12,
                      margin_end=12)
        box.append(Gtk.Label(label=passage.text, xalign=0, wrap=True,
                             wrap_mode=Pango.WrapMode.WORD_CHAR))
        if passage.source == 'transcript':
            where = [passage.title, timestamp(passage.at_ms), passage.who]
        else:
            where = [_('Note'), passage.title]
        line = Gtk.Box(spacing=8)
        line.append(Gtk.Label(label=' · '.join(w for w in where if w),
                              xalign=0, hexpand=True,
                              ellipsize=Pango.EllipsizeMode.END,
                              css_classes=['dim-label', 'caption']))
        near = Gtk.LevelBar(min_value=0, max_value=0.6,
                            value=min(score, 0.6), width_request=60,
                            valign=Gtk.Align.CENTER,
                            tooltip_text=_('How near the question'))
        line.append(near)
        box.append(line)
        row.set_child(box)
        return row

    def _open(self, _list, row) -> None:
        passage = row.passage
        open_source(self.window, passage.source, passage.ref,
                    passage.at_ms)

    def _on_close(self, _window) -> bool:
        self._stop.set()
        return False
