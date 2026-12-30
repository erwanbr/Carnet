# notes_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Notes tab: what the reporter writes, says and hears through the
interpreter, each attached to a day. Nothing opens a window: all is done
beside the list."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from . import notes_export, roles, voice_memo
from .dates import day_number, default_day, format_date, format_day
from .db import Note, StoredFile
from .interpreter_pane import InterpreterPane
from .memo_pane import MemoPane
from .memo_player import MemoPlayer, SoundBar
from .memo_voices import MemoVoices
from .richeditor import RichTextView, SelectionBar
from .richtext import MARKDOWN, Block, load, to_markdown, to_plain
from .textutils import fold
from .widgets import DateButton, clear_box, confirm

EMPTY, NOTE, MEMO, TALK = 'empty', 'note', 'memo', 'talk'   # the panes
LONE_ROLES = (roles.VOICE, roles.CONVERSATIONS)     # a note for each
KEPT_LOADED = 300       # seconds the interpreter's model stays, unused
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


def note_time(note: Note) -> str:
    """When a note was started, if it was on its day: '08:40'."""
    first = note_text(note).partition('\n')[0]
    if note.role in LONE_ROLES and voice_memo.is_head(first):
        return first[:5]
    try:
        when = datetime.fromisoformat(
            note.created_at.replace('Z', '+00:00')).astimezone()
    except ValueError:
        return ''
    return f'{when:%H:%M}' if when.date().isoformat() == note.day else ''


class NotesPage(Gtk.Box):
    """The notes by day, the latest first, and on the right the one being
    written, the memo being recorded or the conversation interpreted."""

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._note: Note | None = None
        self._head: list[Block] = []    # its first line, not shown
        self._showing = NOTE            # or a page of the stack
        self._save_source = 0
        self._loading = False
        self._dirty = False
        self.writing: set[str] = set()  # memos being written down
        self.recording: MemoPane | None = None
        self.interpreter: InterpreterPane | None = None
        self._talking = False           # it has its line in the list
        self._expiry = 0                # then its model is let go
        self._settled: Callable[[], None] | None = None

        # Sidebar: the three ways to take a note, and the notes.
        ways = Gtk.Box(spacing=8, homogeneous=True)
        for icon, label, tip, action in (
                ('document-edit-symbolic', _('Write'), _('New note'),
                 self.new_note),
                ('audio-input-microphone-symbolic', _('Record'),
                 _('Voice memo'), self.record_memo),
                ('carnet-interpreter-symbolic', _('Interpret'),
                 _('Interpreter (Ctrl+T)'), self.interpret)):
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=5, valign=Gtk.Align.CENTER)
            content.append(Gtk.Image(icon_name=icon, pixel_size=18))
            content.append(Gtk.Label(label=label))
            way = Gtk.Button(child=content, tooltip_text=tip,
                             css_classes=['note-way'])
            way.connect('clicked', lambda _b, do=action: do())
            ways.append(way)
        self.search = Gtk.SearchEntry(placeholder_text=_('Search notes'),
                                      css_classes=['note-search'])
        self.search.connect('search-changed',
                            lambda _entry: self.list.invalidate_filter())
        self.list = Gtk.ListBox(css_classes=['navigation-sidebar',
                                             'notes-list'])
        self.list.set_header_func(self._header)
        self.list.set_filter_func(self._filter)
        self._row_handler = self.list.connect(
            'row-selected', self._on_row_selected)
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=14, margin_start=14, margin_end=14)
        top.append(ways)
        top.append(self.search)
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar.append(top)
        sidebar.append(Gtk.ScrolledWindow(
            child=self.list, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))

        self.panes = Gtk.Stack(hexpand=True, hhomogeneous=False,
                               vhomogeneous=False)
        self.panes.add_named(Adw.StatusPage(
            icon_name='document-edit-symbolic', title=_('No notes yet'),
            description=_('Write down what you see and hear, '
                          'day by day.')), EMPTY)
        self.panes.add_named(self._make_editor(), NOTE)

        self.split = Adw.OverlaySplitView(
            sidebar=sidebar, content=self.panes, hexpand=True,
            min_sidebar_width=280, max_sidebar_width=340,
            sidebar_width_fraction=0.27)
        self.append(self.split)
        # Hidden when Carnet is locked: nobody is listened to then.
        window.connect('notify::visible', self._on_visible)
        keys = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._on_key)
        self.add_controller(keys)
        self.refresh()

    def _make_editor(self) -> Gtk.Widget:
        """The day and time, the title, the text: nothing else."""
        self.day_button = DateButton(
            allow_none=True, text=self._when, always_show_arrow=False,
            tooltip_text=_('Day of the note'),
            css_classes=['flat', 'note-when'])
        self.day_button.connect('changed', self._on_day_changed)
        self.status = Gtk.Label(css_classes=['dim-label'], margin_start=12,
                                visible=False,
                                label=_('Writing down…'))
        delete = Gtk.Button(icon_name='user-trash-symbolic',
                            tooltip_text=_('Delete'),
                            css_classes=['flat', 'dim-label'])
        delete.connect('clicked', lambda _btn: self._delete())
        self.number_label = Gtk.Label(
            xalign=0, css_classes=['dim-label', 'caption'])
        self.edited_label = Gtk.Label(
            xalign=0, css_classes=['dim-label', 'caption'])
        more = Gtk.Popover(css_classes=['menu'])
        items = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for label, action in (
                (_('Export…'), self._export),
                (_('Change the day…'),
                 lambda: GLib.idle_add(lambda: (
                     self.day_button.popup(), False)[1]))):
            item = Gtk.Button(child=Gtk.Label(label=label, xalign=0),
                              css_classes=['flat', 'note-menu'])
            item.connect('clicked', lambda _b, do=action: (
                more.popdown(), do()))
            items.append(item)
        about = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        margin_top=8, margin_bottom=6, margin_start=10,
                        margin_end=10)
        about.append(self.number_label)
        about.append(self.edited_label)
        items.append(about)
        more.set_child(items)
        bar = Gtk.Box(spacing=2)
        bar.append(self.day_button)
        bar.append(self.status)
        bar.append(Gtk.Box(hexpand=True))
        bar.append(delete)
        bar.append(Gtk.MenuButton(
            icon_name='view-more-symbolic', popover=more,
            tooltip_text=_('More'), css_classes=['flat', 'dim-label']))

        self.title = Gtk.Entry(placeholder_text=_('Title'),
                               css_classes=['flat', 'note-title'])
        self.title.connect('changed', self._on_edited)
        self.title.connect('activate',
                           lambda _e: self.body.grab_focus())
        self.sound = SoundBar(self.db, lambda text: self.window.toast(text))
        self.body = RichTextView(vexpand=True, bottom_margin=24,
                                 pixels_below_lines=4,
                                 pixels_inside_wrap=6,
                                 css_classes=['note-body'])
        self.body.connect('edited', self._on_edited)
        self.format_bar = SelectionBar(self.body)
        self.memos = MemoPlayer(self.body, self.db,
                                lambda text: self.window.toast(text))
        self.voices = MemoVoices(self.body, lambda: sorted(
            person['name']
            for person in self.db.project_people(self.project.id)))
        editor = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                         css_classes=['note-pane'])
        for widget in (bar, self.title, self.sound, self.body):
            editor.append(widget)
        return Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=720, child=editor),
            hscrollbar_policy=Gtk.PolicyType.NEVER)

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    def _export(self) -> None:
        """The note shown as a document (saved first)."""
        if self._note is None:
            return
        self.flush()
        ExportNoteDialog(self, self._note).present(self.window)

    # -- recording and interpreting ---------------------------------------

    def _come(self) -> None:
        """This tab, whatever was shown."""
        self.window.close_dialogs()
        self.window.stack.set_visible_child_name('notes')
        self.search.set_text('')

    def record_memo(self) -> None:
        """A voice memo, recorded here, with a note of its own."""
        self._come()
        if self.recording is None:
            if self.interpreter is not None and self.interpreter.listening:
                self.window.toast(_('The interpreter is listening'))
                self._show_pane(TALK)
                return
            self.memos.stop()           # not recorded over
            self.sound.stop()
            self._leave_talk()
            pane = MemoPane(self.window, self._memo_ended)
            if pane.recorder is None:
                self.window.toast(pane.problem)
                return
            self.recording = pane
            self._add_pane(pane, MEMO)
        self._show_pane(MEMO)

    def _memo_ended(self, note: Note | None) -> None:
        pane, self.recording = self.recording, None
        self._over(pane, MEMO, note)
        if pane is not None:
            self._remove_pane(MEMO)

    def interpret(self, person=None) -> None:
        """The interpreter, with someone if known; one conversation at a
        time, its model kept loaded a few minutes for the next."""
        self._come()
        if self.recording is not None:
            self.window.toast(_('A memo is being recorded'))
            self._show_pane(MEMO)
            return
        self.memos.stop()
        self.sound.stop()
        if self._expiry:
            GLib.source_remove(self._expiry)
            self._expiry = 0
        if self.interpreter is None:
            self.interpreter = InterpreterPane(
                self.window, self._talk_ended, person)
            self._add_pane(self.interpreter, TALK)
        elif not self.interpreter.going:
            self.interpreter.begin(person)
        self._talking = True
        self._show_pane(TALK)

    def _talk_ended(self, note: Note | None) -> None:
        self._talking = False
        self._over(self.interpreter, TALK, note)
        self._expire()

    def _leave_talk(self) -> None:
        """An interpreter opened for nothing leaves the list."""
        if self._talking and not self.interpreter.going:
            self._talking = False
            self._expire()

    def _expire(self) -> None:
        if self._expiry:
            GLib.source_remove(self._expiry)
        self._expiry = GLib.timeout_add_seconds(KEPT_LOADED, self._let_go)

    def _let_go(self) -> bool:
        self._expiry = 0
        pane, self.interpreter = self.interpreter, None
        if pane is not None:
            self._remove_pane(TALK)
            pane.quit()
        return GLib.SOURCE_REMOVE

    def _add_pane(self, pane: Gtk.Widget, name: str) -> None:
        self.panes.add_named(Adw.Clamp(maximum_size=760, child=pane), name)

    def _remove_pane(self, name: str) -> None:
        self.panes.remove(self.panes.get_child_by_name(name))

    def _over(self, pane, name: str, note: Note | None) -> None:
        """Its note is in the list, and shown if the pane still was."""
        shown = self._showing == name
        if shown:
            self._showing = NOTE
        self.refresh(note.id if note is not None and shown else None)
        self.show_live()
        settled, self._settled = self._settled, None
        if settled is not None:
            settled()

    def _show_pane(self, name: str) -> None:
        self.flush()
        self._showing = name
        self.refresh()
        self.show_live()

    @property
    def listening(self) -> bool:
        """The microphone is open."""
        return self.recording is not None or \
            self.interpreter is not None and self.interpreter.listening

    def show_live(self) -> None:
        """The line of what is being said, and a mark on the tab while
        the microphone is open."""
        row = self.list.get_first_child()
        while row is not None:
            if isinstance(row, Gtk.ListBoxRow) and row.live:
                self._update_live(row)
            row = row.get_next_sibling()
        page = self.window.stack.get_page(self) \
            if self.get_parent() is not None else None
        if page is not None:
            page.set_needs_attention(self.listening)

    def _update_live(self, row: Gtk.ListBoxRow) -> None:
        if row.live == MEMO and self.recording is not None:
            row.title.set_label(_('Recording…'))
            row.time.set_label(self.recording.length)
            hot = True
        elif row.live == TALK and self.interpreter is not None:
            row.title.set_label(self.interpreter.name)
            hot = self.interpreter.listening
            row.time.set_label(_('Listening') if hot else '')
        else:
            return
        for widget in (row.icon, row.time):
            (widget.add_css_class if hot
             else widget.remove_css_class)('memo-recording')

    def settle(self, then: Callable[[], None]) -> None:
        """The microphone closed, what was said kept, `then` something
        else (another project, a border vault)."""
        if self.interpreter is not None:
            if self.interpreter.going:
                self.interpreter.finish(now=True)
            self._talking = False
            if self._expiry:
                GLib.source_remove(self._expiry)
            self._let_go()
            self._showing = NOTE if self._showing == TALK \
                else self._showing
            self.refresh()
        if self.recording is None:
            then()
            return
        self._settled = then
        self.recording.stop()

    def _on_visible(self, window, _param) -> None:
        if not window.get_visible() and self.interpreter is not None and \
                self.interpreter.listening:
            self.interpreter.finish(now=True)

    def fill_screen(self, on: bool) -> None:
        """The interpreter alone on the screen, for the other person."""
        self.split.set_show_sidebar(not on)
        self.window.show_bars(not on)
        if on:
            self.window.fullscreen()
        else:
            self.window.unfullscreen()

    def _on_key(self, _controller, keyval, _code, _state) -> bool:
        if self._showing != TALK or self.interpreter is None:
            return False
        full = self.interpreter.full
        if keyval == Gdk.KEY_F11:
            full.set_active(not full.get_active())
            return True
        if keyval == Gdk.KEY_Escape and full.get_active():
            full.set_active(False)
            return True
        return False

    # -- list -------------------------------------------------------------

    def refresh(self, select_id: int | None = None) -> None:
        """Reload the list, keeping (or choosing) what is shown."""
        if select_id is not None:
            self._showing = NOTE
        elif self._note is not None:
            select_id = self._note.id
        notes = self.db.notes(self.project.id)
        current = self.interpreter.note if self._talking else None
        if current is not None:         # it has its line already
            notes = [n for n in notes if n.id != current.id]
        today = date.today().isoformat()
        lines = [(n.day, n, '') for n in notes]
        if self.recording is not None:
            lines.append((today, None, MEMO))
        if self._talking:
            lines.append((today, None, TALK))
        # The latest day first, its notes in their order; undated last.
        days = sorted({day for day, _n, _l in lines if day}, reverse=True)
        lines.sort(key=lambda x: days.index(x[0]) if x[0] else len(days))

        self.list.handler_block(self._row_handler)
        clear_box(self.list)
        selected = fallback = None
        for day, note, live in lines:
            row = self._make_row(day, note, live)
            self.list.append(row)
            if live and live == self._showing or self._showing == NOTE \
                    and note is not None and note.id == select_id:
                selected = row
            if note is not None and (fallback is None or
                                     day == fallback.day and day):
                fallback = row          # the last note of the latest day
        self.list.handler_unblock(self._row_handler)
        if selected is None:
            selected = fallback
        if selected is None:
            self._showing = NOTE
            self._note = None
            self.panes.set_visible_child_name(EMPTY)
        self.list.select_row(selected)
        # A voice memo, a conversation: the day is written down.
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:
            dashboard.evening_changed()

    def _make_row(self, day: str | None, note: Note | None,
                  live: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.note, row.day, row.live = note, day, live
        role = note.role if note is not None else \
            roles.VOICE if live == MEMO else roles.CONVERSATIONS
        if note is not None and roles.is_of(note, roles.VOICE):
            role = roles.VOICE
        icon, tip = {
            roles.VOICE: ('audio-input-microphone-symbolic',
                          _('Voice memo')),
            roles.CONVERSATIONS: ('carnet-interpreter-symbolic',
                                  _('Conversation')),
        }.get(role, ('document-edit-symbolic', _('Note')))
        row.icon = Gtk.Image(icon_name=icon, tooltip_text=tip,
                             css_classes=['note-icon'])
        row.title = Gtk.Label(xalign=0, hexpand=True,
                              ellipsize=Pango.EllipsizeMode.END)
        row.time = Gtk.Label(css_classes=['note-time', 'numeric'])
        box = Gtk.Box(spacing=12)
        for widget in (row.icon, row.title, row.time):
            box.append(widget)
        row.set_child(box)
        if live:
            self._update_live(row)
        else:
            self._update_row(row)
        return row

    @staticmethod
    def _update_row(row: Gtk.ListBoxRow) -> None:
        row.title.set_label(note_title(row.note))
        row.time.set_label(note_time(row.note))

    def _header(self, row: Gtk.ListBoxRow,
                before: Gtk.ListBoxRow | None) -> None:
        if before is not None and before.day == row.day:
            row.set_header(None)
            return
        name, detail = self._day_text(row.day)
        header = Gtk.Box(spacing=8, css_classes=['notes-day'])
        header.append(Gtk.Label(label=name, css_classes=['heading']))
        header.append(Gtk.Label(label=detail, css_classes=['dim-label'],
                                ellipsize=Pango.EllipsizeMode.END))
        row.set_header(header)

    def _day_text(self, iso: str | None) -> tuple[str, str]:
        """'Today', 'Day 6 · Wed 30 Dec'."""
        if not iso:
            return _('No date'), ''
        day = date.fromisoformat(iso)
        # Translators: a short day of the week before the date.
        text = f'{day:%a} ' + format_date(
            day, with_year=day.year != date.today().year)
        number = self._number(iso)
        numbered = _('Day %d') % number if number else ''
        if day == date.today():
            return _('Today'), ' · '.join(filter(None, (numbered, text)))
        return (numbered, text) if numbered else (text, '')

    def _number(self, iso: str | None) -> int | None:
        """Which day of the reportage, if it is one."""
        if not iso or self.project.end_date and \
                iso > self.project.end_date:
            return None
        return day_number(iso, self.project.start_date)

    def _filter(self, row: Gtk.ListBoxRow) -> bool:
        needle = fold(self.search.get_text().strip())
        if not needle or row.note is None:
            return True
        return needle in fold(f'{row.note.title}\n{note_text(row.note)}')

    # -- editor -----------------------------------------------------------

    def _on_row_selected(self, _list, row: Gtk.ListBoxRow | None) -> None:
        self.flush()
        if row is None:
            self._note = None
            self._load_editor()
            return
        if row.live:
            self._showing = row.live
            self.panes.set_visible_child_name(row.live)
            return
        self._showing = NOTE
        self._note = row.note
        self._load_editor()
        self.panes.set_visible_child_name(NOTE)

    def _load_editor(self) -> None:
        note = self._note
        self._loading = True
        self.title.set_text(note.title if note else '')
        blocks = load(note.body, note.body_format) if note else []
        self._head, sound = [], None
        length = ''
        if note is not None and note.role in LONE_ROLES and \
                voice_memo.alone([b.text for b in blocks]):
            # One memo: its time is over it, its sound under the title.
            first = blocks[0].text
            count = next((n for n, b in enumerate(blocks) if n and b.text),
                         len(blocks))
            self._head, blocks = blocks[:count], blocks[count:]
            if note.role == roles.VOICE:
                length = first.rpartition(' ')[2]
                sound = self._sound_of(note)
        self.body.set_blocks(blocks)
        self.sound.show_sound(sound, length)
        self.memos.show(None if self._head else note)
        self.voices.show(note, alone=bool(self._head))
        self._dirty = False
        self.day_button.set_value(
            date.fromisoformat(note.day) if note and note.day else None)
        self.status.set_visible(note is not None
                                and note.uuid in self.writing)
        self._loading = False
        self._refresh_labels()

    def _sound_of(self, note: Note) -> StoredFile | None:
        """The recording of a memo that has its own note."""
        lines = note_text(note).split('\n')
        if not voice_memo.alone(lines):
            return None
        found = voice_memo.sounds(lines[:1], note.day,
                                  self.db.files(note.project_id))
        return found.get(0)

    def _when(self, day: date | None) -> str:
        """Over the note: 'Wednesday 30 December · 08:40'."""
        if day is None:
            return _('No date')
        parts = [format_day(day)]
        if day.year != date.today().year:
            parts[0] += f' {day.year}'
        if self._note is not None:
            parts.append(note_time(self._note))
            if self._head and self._note.role == roles.CONVERSATIONS:
                parts.append(self._head[0].text.partition('(')[2]
                             .rstrip(')'))
        return ' · '.join(filter(None, parts))

    def _refresh_labels(self) -> None:
        note = self._note
        number = self._number(note.day) if note else None
        self.number_label.set_label(
            _('Day %d of the reportage') % number if number else '')
        self.number_label.set_visible(bool(number))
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
        body = to_markdown(self._head + self.body.get_blocks())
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
        self._come()
        self.flush()
        self._leave_talk()
        day = default_day(self.project.start_date, self.project.end_date)
        note = self.db.save_note(Note(None, self.project.id,
                                      day.isoformat(),
                                      body_format=MARKDOWN))
        self.refresh(note.id)
        self.title.grab_focus()

    def _delete(self) -> None:
        note = self._note
        if note is None:
            return
        sound = self._sound_of(note) if note.role == roles.VOICE else None
        confirm(self.window, _('Delete “%s”?') % note_title(note),
                _('The memo and its recording will be deleted for good.')
                if sound is not None else
                _('The note will be deleted for good.'), _('Delete'),
                lambda: self._delete_now(note, sound))

    def _delete_now(self, note: Note, sound: StoredFile | None) -> None:
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_source = 0
        self._dirty = False
        self.db.delete_note(note.id)
        if sound is not None:
            self.sound.stop()
            self.db.delete_file(sound.id)
            self.window.files.refresh()
        self._note = None
        self.refresh()
        self.window.toast(_('Memo deleted') if sound is not None
                          else _('Note deleted'))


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
