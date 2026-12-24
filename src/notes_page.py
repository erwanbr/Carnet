# notes_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Notes tab: the reporter's notes, each attached to a day."""

from __future__ import annotations

from datetime import date, datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from .dates import day_number, default_day, format_date
from .db import Note
from . import notes_export, roles
from .memo_player import MemoPlayer
from .memo_voices import MemoVoices
from .richeditor import FormatBar, RichTextView
from .richtext import MARKDOWN, load, to_markdown, to_plain
from .textutils import fold
from .widgets import DateButton, clear_box, confirm

SAVE_DELAY_MS = 600


def note_title(note: Note) -> str:
    """The title, or the first line of the text, or a placeholder."""
    if note.title.strip():
        return note.title.strip()
    first = note_text(note).strip().partition('\n')[0]
    return first or _('Untitled note')


def note_text(note: Note) -> str:
    """The note's text without its styles."""
    return to_plain(note.body, note.body_format)


class NotesPage(Gtk.Stack):
    """A list of notes grouped by day, and the note being written."""

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._note: Note | None = None
        self._save_source = 0
        self._loading = False
        self._dirty = False

        new_button = Gtk.Button(
            child=Adw.ButtonContent(icon_name='document-new-symbolic',
                                    label=_('New note')),
            css_classes=['suggested-action', 'pill'],
            halign=Gtk.Align.CENTER)
        new_button.connect('clicked', lambda _btn: self.new_note())
        self.add_named(Adw.StatusPage(
            icon_name='document-edit-symbolic', title=_('No notes yet'),
            description=_('Write down what you see and hear, day by day.'),
            child=new_button), 'empty')

        # Sidebar: search, new note, and the list.
        self.search = Gtk.SearchEntry(hexpand=True,
                                      placeholder_text=_('Search notes'))
        self.search.connect('search-changed',
                            lambda _entry: self.list.invalidate_filter())
        add = Gtk.Button(icon_name='document-new-symbolic',
                         tooltip_text=_('New note'))
        add.connect('clicked', lambda _btn: self.new_note())
        memo = Gtk.Button(icon_name='audio-input-microphone-symbolic',
                          tooltip_text=_('Voice memo'))
        memo.connect('clicked', lambda _btn: self.record_memo())
        top = Gtk.Box(spacing=6, margin_top=12, margin_bottom=6,
                      margin_start=12, margin_end=12)
        top.append(self.search)
        top.append(memo)
        top.append(add)
        self.list = Gtk.ListBox(css_classes=['navigation-sidebar'])
        self.list.set_header_func(self._header)
        self.list.set_filter_func(self._filter)
        self.list.connect('row-selected', self._on_row_selected)
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar.append(top)
        sidebar.append(Gtk.ScrolledWindow(
            child=self.list, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))

        # Editor: day, title, text.
        self.day_button = DateButton(allow_none=True,
                                     tooltip_text=_('Day of the note'))
        self.day_button.connect('changed', self._on_day_changed)
        self.day_label = Gtk.Label(css_classes=['dim-label'])
        self.edited_label = Gtk.Label(hexpand=True, xalign=1,
                                      css_classes=['dim-label', 'caption'])
        delete = Gtk.Button(icon_name='user-trash-symbolic',
                            tooltip_text=_('Delete note'),
                            css_classes=['flat'])
        delete.connect('clicked', lambda _btn: self._delete())
        export = Gtk.Button(icon_name='document-save-symbolic',
                            tooltip_text=_('Export this note…'),
                            css_classes=['flat'])
        export.connect('clicked', lambda _btn: self._export())
        bar = Gtk.Box(spacing=12)
        for widget in (self.day_button, self.day_label, self.edited_label,
                       export, delete):
            bar.append(widget)

        self.title = Gtk.Entry(placeholder_text=_('Title'),
                               css_classes=['flat', 'note-title'])
        self.title.connect('changed', self._on_edited)
        self.body = RichTextView(vexpand=True, top_margin=6,
                                 bottom_margin=24,
                                 css_classes=['note-body'])
        self.body.connect('edited', self._on_edited)
        self.format_bar = FormatBar(self.body)
        self.memos = MemoPlayer(self.body, self.db,
                                lambda text: self.window.toast(text))
        self.voices = MemoVoices(self.body, lambda: sorted(
            person['name']
            for person in self.db.project_people(self.project.id)))
        editor = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                         margin_top=18, margin_bottom=6,
                         margin_start=24, margin_end=24)
        editor.append(bar)
        editor.append(self.title)
        editor.append(self.format_bar)
        editor.append(self.body)
        editor_scroll = Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=760, child=editor),
            hscrollbar_policy=Gtk.PolicyType.NEVER)

        split = Adw.OverlaySplitView(
            sidebar=sidebar, content=editor_scroll,
            min_sidebar_width=240, max_sidebar_width=340,
            sidebar_width_fraction=0.3)
        self.add_named(split, 'notes')
        self.refresh()

    @property
    def db(self):
        return self.window.db

    def _export(self) -> None:
        """The note shown as a document (saved first)."""
        if self._note is None:
            return
        self.flush()
        ExportNoteDialog(self, self._note).present(self.window)

    def record_memo(self) -> None:
        """A voice memo, written down in the day's note."""
        from .memo_dialog import MemoDialog
        self.memos.stop()               # not recorded over
        MemoDialog(self.window).present(self.window)

    @property
    def project(self):
        return self.window.project

    # -- list -------------------------------------------------------------

    def refresh(self, select_id: int | None = None) -> None:
        """Reload the list, keeping (or choosing) the selected note."""
        if select_id is None and self._note is not None:
            select_id = self._note.id
        notes = self.db.notes(self.project.id)
        self.set_visible_child_name('notes' if notes else 'empty')
        clear_box(self.list)
        selected = None
        for note in notes:
            row = self._make_row(note)
            self.list.append(row)
            if note.id == select_id:
                selected = row
        if selected is None and notes:
            # The latest note of a day, the reportage's latest news.
            dated = [i for i, note in enumerate(notes) if note.day]
            index = dated[-1] if dated else len(notes) - 1
            selected = self.list.get_row_at_index(index)
        if selected is None:
            self._note = None
        self.list.select_row(selected)
        # A voice memo, a conversation: the day is written down.
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.evening_changed()

    def _make_row(self, note: Note) -> Gtk.ListBoxRow:
        title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END,
                          css_classes=['heading'])
        preview = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END,
                            css_classes=['dim-label', 'caption'])
        # Voice memos (see voice_memo) apart from the notes written.
        memo = Gtk.Image(icon_name='audio-input-microphone-symbolic',
                         pixel_size=14, css_classes=['dim-label'],
                         tooltip_text=_('Voice memos'))
        top = Gtk.Box(spacing=6)
        top.append(memo)
        top.append(title)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=6, margin_bottom=6)
        box.append(top)
        box.append(preview)
        row = Gtk.ListBoxRow(child=box)
        row.note = note
        row.labels = (title, preview)
        row.memo = memo
        self._update_row(row)
        return row

    @staticmethod
    def _update_row(row: Gtk.ListBoxRow) -> None:
        note = row.note
        title, preview = row.labels
        title.set_label(note_title(note))
        row.memo.set_visible(roles.is_of(note, roles.VOICE))
        lines = [line for line in note_text(note).strip().split('\n')
                 if line.strip()]
        if not note.title.strip():
            lines = lines[1:]
        preview.set_label(lines[0] if lines else '')
        preview.set_visible(bool(lines))

    def _header(self, row: Gtk.ListBoxRow,
                before: Gtk.ListBoxRow | None) -> None:
        if before is not None and before.note.day == row.note.day:
            row.set_header(None)
            return
        row.set_header(Gtk.Label(label=self._day_text(row.note.day),
                                 xalign=0, css_classes=['notes-day',
                                                        'caption-heading']))

    def _day_text(self, iso: str | None) -> str:
        if not iso:
            return _('No date')
        day = date.fromisoformat(iso)
        text = format_date(day, with_year=day.year != date.today().year)
        number = day_number(day, self.project.start_date)
        if number is not None and (not self.project.end_date
                                   or iso <= self.project.end_date):
            text = _('Day %(number)d · %(date)s') % {'number': number,
                                                     'date': text}
        return text

    def _filter(self, row: Gtk.ListBoxRow) -> bool:
        needle = fold(self.search.get_text().strip())
        if not needle:
            return True
        return needle in fold(f'{row.note.title}\n{note_text(row.note)}')

    # -- editor -----------------------------------------------------------

    def _on_row_selected(self, _list, row: Gtk.ListBoxRow | None) -> None:
        self.flush()
        self._note = row.note if row is not None else None
        self._load_editor()

    def _load_editor(self) -> None:
        note = self._note
        self._loading = True
        self.title.set_text(note.title if note else '')
        self.body.set_blocks(load(note.body, note.body_format)
                             if note else [])
        self.memos.show(note)
        self.voices.show(note)
        self._dirty = False
        self.day_button.set_value(
            date.fromisoformat(note.day) if note and note.day else None)
        self._loading = False
        self._refresh_labels()

    def _refresh_labels(self) -> None:
        note = self._note
        number = day_number(note.day, self.project.start_date) \
            if note else None
        self.day_label.set_label(
            _('Day %d of the reportage') % number if number else '')
        self.edited_label.set_label('')
        if note and note.updated_at:
            try:
                when = datetime.fromisoformat(
                    note.updated_at.replace('Z', '+00:00')).astimezone()
            except ValueError:
                return
            self.edited_label.set_label(_('Edited %(date)s, %(time)s') % {
                'date': format_date(when.date()),
                'time': when.strftime('%H:%M')})

    def _on_edited(self, *_args) -> None:
        if self._loading or self._note is None:
            return
        self._dirty = True
        if self._note.title != self.title.get_text():
            self._note.title = self.title.get_text()
            self._update_selected_row()
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(SAVE_DELAY_MS, self._save)

    def _update_selected_row(self) -> None:
        row = self.list.get_selected_row()
        if row is not None:
            self._update_row(row)

    def _save(self) -> bool:
        """Save the note being written, if it changed."""
        self._save_source = 0
        note = self._note
        if note is None or not self._dirty:
            return GLib.SOURCE_REMOVE
        self._dirty = False
        body = to_markdown(self.body.get_blocks())
        if body != note.body or note.body_format != MARKDOWN:
            note.body, note.body_format = body, MARKDOWN
            self._update_selected_row()
        self.db.save_note(note)
        self._refresh_labels()
        return GLib.SOURCE_REMOVE

    def flush(self) -> None:
        """Save the note now if it is waiting to be saved."""
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save()

    def _on_day_changed(self, button: DateButton) -> None:
        if self._loading or self._note is None:
            return
        self.flush()
        day = button.value
        self._note.day = day.isoformat() if day else None
        self.db.save_note(self._note)
        self.refresh(self._note.id)

    # -- new and delete ---------------------------------------------------

    def new_note(self) -> None:
        self.flush()
        day = default_day(self.project.start_date, self.project.end_date)
        note = self.db.save_note(Note(None, self.project.id,
                                      day.isoformat(),
                                      body_format=MARKDOWN))
        self.search.set_text('')
        self.refresh(note.id)
        self.title.grab_focus()

    def _delete(self) -> None:
        note = self._note
        if note is None:
            return
        confirm(self.window, _('Delete “%s”?') % note_title(note),
                _('The note will be deleted for good.'), _('Delete'),
                lambda: self._delete_now(note))

    def _delete_now(self, note: Note) -> None:
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_source = 0
        self.db.delete_note(note.id)
        self._note = None
        self.refresh()
        self.window.toast(_('Note deleted'))


class ExportNoteDialog(Adw.Dialog):
    """A note as a document, to write the story from (see
    `notes_export`)."""

    FORMATS = (('odt', '.odt'), ('md', '.md'))

    def __init__(self, page: NotesPage, note: Note):
        super().__init__(title=_('Export this note'), content_width=460)
        self.page = page
        self.note = note
        db = page.db
        group = Adw.PreferencesGroup()
        self.format_row = Adw.ComboRow(
            title=_('Format'), model=Gtk.StringList.new(
                [_('LibreOffice (.odt)'), _('Markdown (.md)')]))
        self.format_row.set_selected(
            1 if db.get_setting('notes_export_format') == 'md' else 0)
        group.add(self.format_row)
        self.captions_row = Adw.SwitchRow(
            title=_('Captions of the photos kept'),
            subtitle=_('Those of the note’s day, after it'),
            active=db.get_setting('notes_export_captions', '1') == '1',
            sensitive=bool(note.day))
        group.add(self.captions_row)
        export = Gtk.Button(label=_('Export…'), halign=Gtk.Align.CENTER,
                            css_classes=['suggested-action', 'pill'])
        export.connect('clicked', lambda _b: self._choose())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_top=12, margin_bottom=18, margin_start=18,
                      margin_end=18)
        box.append(group)
        box.append(export)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)

    def _choose(self) -> None:
        db = self.page.db
        key, extension = self.FORMATS[self.format_row.get_selected()]
        captions = self.captions_row.get_active() and bool(self.note.day)
        db.set_setting('notes_export_format', key)
        db.set_setting('notes_export_captions',
                       '1' if self.captions_row.get_active() else '0')
        name = (note_title(self.note) + extension).replace('/', '-')
        dialog = Gtk.FileDialog(title=_('Export this note'),
                                initial_name=name)
        window = self.page.window
        self.close()
        dialog.save(window, None, lambda d, r: self._save(d, r, captions))

    def _save(self, dialog, result, captions: bool) -> None:
        try:
            target = Path(dialog.save_finish(result).get_path())
        except GLib.Error:
            return
        page = self.page
        try:
            notes_export.write(notes_export.gather_note(
                page.db, page.project, self.note, captions), target)
        except OSError as error:
            page.window.toast(_('The note could not be exported: %s')
                              % error)
            return
        toast = Adw.Toast(title=_('Note exported'), button_label=_('Open'))
        toast.connect('button-clicked', lambda _t: Gtk.FileLauncher.new(
            Gio.File.new_for_path(str(target))).launch(page.window, None,
                                                       None))
        page.window.toast_overlay.add_toast(toast)
