# facts_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The facts to check of a reportage (see `facts`): ticked, flagged as
wrong or as not worth checking, commented; each leads back to where it
was said or written."""

from __future__ import annotations

from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk, Pango

from . import facts
from .dates import format_date
from .db import FactCheck
from .transcription import timestamp


def markup(claim: facts.Claim) -> str:
    """The sentence, what is to check in bold on a highlight."""
    out, last = [], 0
    for start, end in claim.marks:
        out.append(GLib.markup_escape_text(claim.text[last:start]))
        out.append('<b><span background="#fbe9a6" foreground="#1c1c1c">'
                   + GLib.markup_escape_text(claim.text[start:end])
                   + '</span></b>')
        last = end
    out.append(GLib.markup_escape_text(claim.text[last:]))
    return ''.join(out)


class FactsWindow(Adw.Window):
    """Every sentence to check, day by day."""

    def __init__(self, window):
        super().__init__(application=window.get_application(),
                         transient_for=window, modal=False,
                         default_width=880, default_height=640,
                         title=_('Facts to check'))
        self.window = window
        self._show = 'todo'
        self.connect('close-request', self._on_close)
        header = Adw.HeaderBar()
        self.title_widget = Adw.WindowTitle(title=_('Facts to check'))
        header.set_title_widget(self.title_widget)
        # What is left to check, apart; what was decided, together.
        self.todo_button = Gtk.ToggleButton(label=_('To check'),
                                            active=True)
        self.todo_button.connect('toggled', self._on_todo)
        self.which = Adw.ToggleGroup()
        for name, label in (('all', _('All')), ('true', _('True')),
                            ('wrong', _('Wrong')),
                            ('irrelevant', _('Irrelevant'))):
            self.which.add(Adw.Toggle(name=name, label=label))
        self.which.set_active(Gtk.INVALID_LIST_POSITION)
        self.which.connect('notify::active', self._on_which)
        header.pack_start(self.todo_button)
        header.pack_start(self.which)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'])
        self.list.set_header_func(self._header)
        self.list.connect('row-activated', self._open)
        self.empty = Adw.StatusPage(
            icon_name='object-select-symbolic',
            title=_('Nothing to check'),
            description=_('The sentences of the interviews and the notes '
                          'with a number, an amount, a date or an '
                          'institution come here.'))
        self.stack = Gtk.Stack()
        self.stack.add_named(Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=700, child=self.list,
                            margin_top=18, margin_bottom=18,
                            margin_start=12, margin_end=12),
            hscrollbar_policy=Gtk.PolicyType.NEVER), 'list')
        self.stack.add_named(self.empty, 'empty')
        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        self.set_content(view)
        self.refresh()

    @property
    def db(self):
        return self.window.db

    def refresh(self) -> None:
        project = self.window.project
        self.claims = facts.gather(self.db, project)
        self.checks = {c.uuid: c for c in self.db.fact_checks(project.id)}
        self.list.remove_all()
        shown = 0
        for claim in self.claims:
            state = self.checks[claim.key].state \
                if claim.key in self.checks else ''
            if self._show == 'todo' and state:
                continue
            if self._show == 'wrong' and state != facts.WRONG:
                continue
            if self._show == 'true' and state != facts.CHECKED:
                continue
            if self._show == 'irrelevant' and state != facts.IRRELEVANT:
                continue
            self.list.append(self._row(claim))
            shown += 1
        todo = sum(1 for c in self.claims
                   if not (c.key in self.checks and
                           self.checks[c.key].state))
        self.title_widget.set_subtitle(
            ngettext('%d to check', '%d to check', todo) % todo)
        self.stack.set_visible_child_name('list' if shown else 'empty')
        if not shown and self.claims:
            self.empty.set_title({
                'todo': _('Everything is checked'),
                'true': _('No fact checked yet'),
                'wrong': _('No fact found wrong'),
                'irrelevant': _('No fact set aside'),
            }.get(self._show, _('Nothing to check')))
            self.empty.set_description(None)

    def _on_todo(self, button) -> None:
        if button.get_active():
            self.which.set_active(Gtk.INVALID_LIST_POSITION)
            self._show = 'todo'
            self.refresh()
        elif self.which.get_active() == Gtk.INVALID_LIST_POSITION:
            button.set_active(True)     # one of them always shown

    def _on_which(self, group, _param) -> None:
        name = group.get_active_name()
        if not name:
            return
        self._show = name
        self.todo_button.set_active(False)
        self.refresh()

    def _header(self, row, before) -> None:
        if before is not None and before.claim.day == row.claim.day:
            row.set_header(None)
            return
        day = row.claim.day
        label = _('Without a date')
        if day:
            from datetime import date
            label = format_date(date.fromisoformat(day))
        row.set_header(Gtk.Label(label=label, xalign=0, margin_start=12,
                                 margin_top=14 if before else 10,
                                 margin_bottom=6,
                                 css_classes=['heading']))

    def _row(self, claim: facts.Claim) -> Gtk.ListBoxRow:
        check = self.checks.get(claim.key)
        state = check.state if check else ''
        row = Gtk.ListBoxRow(activatable=True)
        row.claim = claim
        box = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8,
                      margin_start=10, margin_end=8)
        done = Gtk.CheckButton(active=state == facts.CHECKED,
                               valign=Gtk.Align.START,
                               tooltip_text=_('Checked'))
        done.connect('toggled', lambda b: self._set(
            claim, facts.CHECKED if b.get_active() else ''))
        box.append(done)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3,
                        hexpand=True)
        text = Gtk.Label(xalign=0, wrap=True,
                         wrap_mode=Pango.WrapMode.WORD_CHAR)
        text.set_markup(markup(claim))
        if state in (facts.CHECKED, facts.IRRELEVANT):
            text.add_css_class('dim-label')
        words.append(text)
        if claim.source == 'transcript':
            where = ' · '.join(x for x in (claim.title,
                                           timestamp(claim.at_ms),
                                           claim.who) if x)
        else:
            where = _('Note') + (f' · {claim.title}' if claim.title
                                 else '')
        words.append(Gtk.Label(label=where, xalign=0,
                               ellipsize=Pango.EllipsizeMode.END,
                               css_classes=['dim-label', 'caption']))
        if check is not None and check.note:
            words.append(Gtk.Label(label=check.note, xalign=0, wrap=True,
                                   css_classes=['caption']))
        box.append(words)
        wrong = Gtk.ToggleButton(icon_name='dialog-warning-symbolic',
                                 active=state == facts.WRONG,
                                 valign=Gtk.Align.START,
                                 tooltip_text=_('Wrong'),
                                 css_classes=['flat'])
        if state == facts.WRONG:
            wrong.add_css_class('error')
        wrong.connect('toggled', lambda b: self._set(
            claim, facts.WRONG if b.get_active() else ''))
        box.append(wrong)
        # Not worth checking ("the 3 children of the family").
        idle = Gtk.ToggleButton(icon_name='action-unavailable-symbolic',
                                active=state == facts.IRRELEVANT,
                                valign=Gtk.Align.START,
                                tooltip_text=_('Irrelevant: not worth '
                                               'checking'),
                                css_classes=['flat'])
        idle.connect('toggled', lambda b: self._set(
            claim, facts.IRRELEVANT if b.get_active() else ''))
        box.append(idle)
        box.append(self._comment(claim, check))
        row.set_child(box)
        return row

    def _comment(self, claim: facts.Claim,
                 check: FactCheck | None) -> Gtk.MenuButton:
        entry = Gtk.Entry(text=check.note if check else '',
                          placeholder_text=_('Source, correction…'),
                          width_chars=32)
        popover = Gtk.Popover(child=entry)

        def save(*_args) -> None:
            self._set(claim, None, entry.get_text().strip())
            popover.popdown()

        entry.connect('activate', save)
        return Gtk.MenuButton(icon_name='document-edit-symbolic',
                              popover=popover, valign=Gtk.Align.START,
                              tooltip_text=_('Comment'),
                              css_classes=['flat'])

    def _set(self, claim: facts.Claim, state: str | None,
             note: str | None = None) -> None:
        """A sentence checked, wrong, or commented (None: unchanged)."""
        project = self.window.project
        check = self.checks.get(claim.key) or FactCheck(
            None, project.id, uuid=claim.key)
        if state is not None:
            check.state = state
        if note is not None:
            check.note = note
        self.db.save_fact_check(check)
        GLib.idle_add(lambda: (self.refresh(), False)[1])
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None:       # the count on Actions' row
            dashboard.exports.update_actions()

    def _on_close(self, _window) -> bool:
        """The report of the day counts the facts left again."""
        dashboard = getattr(self.window, 'dashboard', None)
        if dashboard is not None and \
                self.window.get_application() is not None:  # still open
            dashboard.shown()
        return False

    def _open(self, _list, row) -> None:
        claim = row.claim
        open_source(self.window, claim.source, claim.ref, claim.at_ms)


def open_source(window, source: str, ref: str, at_ms: int = 0) -> None:
    """Where something was said (the interview, at its sentence) or
    written (the note)."""
    if source == 'note':
        window.show_record('note', ref)
        window.present()
        return
    media_page = window.media
    item = next((i for i in media_page._items if i.media.uuid == ref),
                None)
    if item is None:
        return
    from .transcript_window import TranscriptWindow
    transcript = TranscriptWindow(media_page, item.media, item.path)
    transcript.present()
    transcript.show_at(at_ms)
