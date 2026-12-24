# end_of_day_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The end of the day (see `end_of_day`): what is done, what is not, and
a button for each thing left. Carnet checks; only what it cannot know is
left to the reporter."""

from __future__ import annotations

from datetime import date
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk

from . import disks, end_of_day
from .copies_dialog import count_of, servers_of
from .dates import format_day, upper_first
from .db import Note
from .richtext import MARKDOWN

DONE, TODO, INFO = 'done', 'todo', 'info'


def _duration(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return ngettext('about %d minute', 'about %d minutes',
                        minutes) % minutes
    hours = round(minutes / 60)
    return ngettext('about %d hour', 'about %d hours', hours) % hours


class EndOfDayDialog(Adw.Dialog):
    """Tonight's list, checked by Carnet."""

    def __init__(self, window):
        super().__init__(title=_('End of the day'), content_width=600)
        self.window = window
        self.day = date.today().isoformat()
        self.header = Adw.WindowTitle(
            title=_('End of the day'),
            subtitle=upper_first(format_day(date.today())))
        bar = Adw.HeaderBar(title_widget=self.header)
        again = Gtk.Button(icon_name='view-refresh-symbolic',
                           tooltip_text=_('Check again'))
        again.connect('clicked', lambda _b: self.refresh())
        bar.pack_start(again)
        # A few lines: as tall as they are, no scrolling.
        self.page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                            margin_start=18, margin_end=18, margin_top=12,
                            margin_bottom=18)
        view = Adw.ToolbarView(content=self.page)
        view.add_top_bar(bar)
        self.set_child(view)
        self._groups: list[Adw.PreferencesGroup] = []
        self._todo: list[str] = []
        self._handlers = []
        app = window.get_application()
        cloud = getattr(app, 'cloud', None)
        if cloud is not None:
            self._handlers.append((cloud, cloud.connect(
                'changed', lambda *_a: self._soon())))
        self.connect('closed', self._on_closed)
        self._pending = 0
        self.refresh()

    # -- refreshing -------------------------------------------------------

    def _on_closed(self, _dialog) -> None:
        for source, handler in self._handlers:
            source.disconnect(handler)
        self._handlers = []

    def _soon(self) -> None:
        """Many changes at once (a sending) shown once a second."""
        if not self._pending:
            self._pending = GLib.timeout_add(1000, self._redraw)

    def _redraw(self) -> bool:
        self._pending = 0
        # Only the Cloud moved: the disks are not looked at again (a stat
        # of every media on each disk, every second of a sending).
        self.show(scan=False)
        return GLib.SOURCE_REMOVE

    def refresh(self) -> None:
        self.show()

    def _again_after(self, dialog) -> None:
        """Check again once a dialog opened from here is closed."""
        dialog.connect('closed', lambda _d: self.refresh())

    # -- the list ---------------------------------------------------------

    def _row(self, group: Adw.PreferencesGroup, state: str, title: str,
             subtitle: str = '') -> Adw.ActionRow:
        row = Adw.ActionRow(title=title, subtitle=subtitle,
                            use_markup=False, subtitle_lines=4)
        icon, style = {
            DONE: ('object-select-symbolic', 'success'),
            TODO: ('dialog-warning-symbolic', 'warning'),
            INFO: ('dialog-information-symbolic', 'dim-label'),
        }[state]
        row.add_prefix(Gtk.Image(icon_name=icon, css_classes=[style]))
        group.add(row)
        return row

    @staticmethod
    def _button(row: Adw.ActionRow, label: str, action,
                suggested: bool = True) -> Gtk.Button:
        button = Gtk.Button(label=label, valign=Gtk.Align.CENTER,
                            css_classes=['suggested-action']
                            if suggested else [])
        button.connect('clicked', lambda _b: action())
        row.add_suffix(button)
        return button

    def show(self, scan: bool = True) -> None:
        """Fill the list; `scan`: look again at the disks plugged in
        (else what was seen of them last)."""
        for group in self._groups:
            self.page.remove(group)
        self._groups = []
        window = self.window
        db, project = window.db, window.project
        found = check(window, self.day, scan=scan)
        self._todo = end_of_day.left(found)
        group = self._group(_('Today'))
        if not found.today:
            self._row(group, INFO, _('No media shot today'))
        elif end_of_day.copies_left(found):
            row = self._row(group, TODO, ngettext(
                '%d media of today exists in one place only',
                '%d media of today exist in one place only',
                found.alone) % found.alone,
                _('A second copy, on a backup disk or the server.'))
            self._button(row, _('Back up…'), self._back_up)
        else:
            self._row(group, DONE, ngettext(
                'Today’s media exists in two places at least',
                'Today’s %(count)d media exist in two places at least',
                found.today) % {'count': found.today})

        sorted_ = found.sorting
        if sorted_.photos:
            if not end_of_day.sorting_left(found):
                stars = sorted_.kept_from
                kept = ngettext('%(kept)d kept (%(stars)d star or more)',
                                '%(kept)d kept (%(stars)d stars or more)',
                                stars) % {'kept': sorted_.kept,
                                          'stars': stars}
                row = self._row(group, DONE, _('Photos sorted'), _(
                    '%(kept)s, %(rejected)d rejected, %(left)d without '
                    'stars') % {'kept': kept, 'rejected': sorted_.rejected,
                                'left': sorted_.unrated})
                self._button(row, _('Light table'), self._light_table,
                             False)
            else:
                row = self._row(group, TODO, ngettext(
                    '%d photo not sorted yet', '%d photos not sorted yet',
                    sorted_.photos) % sorted_.photos,
                    _('Rate or label the ones to keep.'))
                self._button(row, _('Light table'), self._light_table)

        self._track_row(group, found)
        self._sending_rows(group, found)

        if found.written:
            row = self._row(group, DONE, _('The day is written down'))
        elif found.unwritten:
            # Closed without a note: still a word to write one.
            row = self._row(group, DONE, _('No note today'), _(
                'A few lines while you remember are still welcome.'))
            self._button(row, _('Write'), self._write, False)
        else:
            row = self._row(group, TODO, _('Nothing written today'), _(
                'A few lines while you remember: who, where, what was '
                'said.'))
            self._button(row, _('Write'), self._write)
        memo = Gtk.Button(icon_name='audio-input-microphone-symbolic',
                          tooltip_text=_('Voice memo'),
                          valign=Gtk.Align.CENTER, css_classes=['flat'])
        memo.connect('clicked', lambda _b: self._memo())
        row.add_suffix(memo)
        if end_of_day.note_left(found):
            self._button(row, _('Not today'),
                         self._no_note, False)

        left = len(self._todo)
        self.header.set_subtitle(
            ngettext('%d thing left to do', '%d things left to do', left)
            % left if left else _('All done for today'))
        end_of_day.remember(db, project.uuid,
                            end_of_day.Evening(self.day, self._todo))
        dashboard = getattr(window, 'dashboard', None)
        if dashboard is not None:
            dashboard.evening_changed(self._todo)

    def _group(self, title: str) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=title)
        self.page.append(group)
        self._groups.append(group)
        return group

    def _track_row(self, group: Adw.PreferencesGroup,
                   found: end_of_day.Checked) -> None:
        """Today's GPS track: in the project, or a button to import it
        (a thing to do as long as it is not)."""
        if not found.tracks:
            return
        points, unplaced = found.points, found.unplaced
        if found.untracked and not points:
            # Closed without a track: one can still be imported.
            row = self._row(group, DONE, _('No GPS track today'))
            self._button(row, _('Import…'), self._import_track, False)
            return
        if not end_of_day.track_left(found):
            details = ngettext('%d point recorded today',
                               '%d points recorded today', points) % points
            if unplaced:
                details += '\n' + ngettext(
                    '%d photo of today without a position',
                    '%d photos of today without a position',
                    unplaced) % unplaced
            row = self._row(group, DONE, _('Today’s GPS track is in'),
                            details)
            if unplaced:
                self._button(row, _('Locate…'), self._locate)
            more = Gtk.Button(icon_name='document-open-symbolic',
                              tooltip_text=_('Import a GPS track'),
                              valign=Gtk.Align.CENTER, css_classes=['flat'])
            more.connect('clicked', lambda _b: self._import_track())
            row.add_suffix(more)
            return
        if unplaced:
            details = ngettext('%d photo of today without a position',
                               '%d photos of today without a position',
                               unplaced) % unplaced + '\n' + _(
                'The track recorded by your phone places them.')
        else:
            details = _('Recorded by your phone: import it to keep where '
                        'the day went.')
        row = self._row(group, TODO, _('No GPS track for today'), details)
        self._button(row, _('Import…'), self._import_track)
        self._button(row, _('No track today'), self._no_track, False)

    def _sending_rows(self, group: Adw.PreferencesGroup,
                      found: end_of_day.Checked) -> None:
        window = self.window
        service = getattr(window.get_application(), 'cloud', None)
        name = found.server
        if found.sending == end_of_day.RUNNING:
            done, total = service.progress
            self._row(group, INFO, _('Sending to %s…') % name, _(
                '%(done)s of %(total)s') % {
                    'done': GLib.format_size(done),
                    'total': GLib.format_size(total)})
        elif end_of_day.sending_left(found):
            settings = service.settings(window.project)
            destination = service.destination(settings.destination)
            speed = end_of_day.measured_speed(window.db, destination.id)
            eta = end_of_day.sending_time(found.todo_bytes, speed)
            details = ngettext(
                '%(files)d file left to send (%(size)s)',
                '%(files)d files left to send (%(size)s)',
                found.todo_files) % {
                    'files': found.todo_files,
                    'size': GLib.format_size(found.todo_bytes)}
            if eta is not None:
                details += ' · ' + _('%s at the last speed seen') \
                    % _duration(eta)
            why = service.why_waiting() or found.project_stuck
            if why:
                details += '\n' + why
            if found.unplugged:
                details += '\n' + disks.plug_to_send(found.unplugged)
            row = self._row(group, TODO, _('Not all sent to %s') % name,
                            details)
            if found.can_send:
                self._button(row, _('Send now'), self._send)
        elif found.sending == end_of_day.SENT and found.project_waits:
            # Notes, tasks… changed since: nothing to do for it.
            details = _('The project’s file (notes, tasks, budget…) goes '
                        'by itself.')
            why = service.why_waiting()
            if why:
                details += '\n' + why
            self._row(group, DONE, _('All the media are on %s') % name,
                      details)
        elif found.sending == end_of_day.SENT:
            self._row(group, DONE, _('Everything is on %s') % name)
        from .agency import load_agencies
        if load_agencies(window.db):
            row = self._row(group, INFO, _('Agency'), _(
                'The photos chosen for the agency, sent from Export.'))
            self._button(row, _('Send to an agency…'), self._agency, False)

    # -- actions ----------------------------------------------------------

    def _back_up(self) -> None:
        from .copies_dialog import CopiesDialog
        dialog = CopiesDialog(self.window)
        self._again_after(dialog)
        dialog.present(self.window)

    def _light_table(self) -> None:
        page = self.window.media
        page.show_filtered(self.day)
        page.open_light_table()
        table = getattr(page, '_table', None)
        if table is not None:
            table.connect('close-request',
                          lambda _w: GLib.idle_add(self.refresh) and False)

    def _import_track(self) -> None:
        self.window.map.choose_gpx(self.refresh, self._track_imported)

    def _track_imported(self, message: str) -> None:
        """The track is in: « Locate the media » opens at once on the
        media of today it can place (nothing is written until the
        reporter confirms there). Those of other days are offered by the
        toast telling of the import, as anywhere else."""
        page = self.window.map
        today, others = set(), set()
        for item in self.window.media._items:
            (today if item.media.day == self.day else others).add(
                item.media.uuid)
        page.offer_locating(others, message)
        if page.placeable(today):
            dialog = page.locate_dialog(self.day)
            self._again_after(dialog)
            dialog.present(self.window)

    def _locate(self) -> None:
        dialog = self.window.map.locate_dialog()
        self._again_after(dialog)
        dialog.present(self.window)

    def _send(self) -> None:
        service = getattr(self.window.get_application(), 'cloud', None)
        if service is not None:
            service.run(only=self.window.project, force=True)
            self._soon()

    def _agency(self) -> None:
        from .agency_send import SendDialog
        exports = self.window.dashboard.exports

        def send() -> None:
            dialog = SendDialog(exports)
            self._again_after(dialog)
            dialog.present(self.window)

        exports.warn_veiled(send)

    def _write(self) -> None:
        window = self.window
        note = window.db.save_note(Note(None, window.project.id, self.day,
                                        body_format=MARKDOWN))
        self.close()
        window.stack.set_visible_child_name('notes')
        window.notes.search.set_text('')
        window.notes.refresh(note.id)

    def _no_track(self) -> None:
        end_of_day.set_no_track(self.window.db, self.window.project.uuid,
                                self.day)
        self.show(scan=False)

    def _no_note(self) -> None:
        end_of_day.set_no_note(self.window.db, self.window.project.uuid,
                               self.day)
        self.show(scan=False)

    def _memo(self) -> None:
        from .memo_dialog import MemoDialog
        dialog = MemoDialog(self.window)
        self._again_after(dialog)
        dialog.present(self.window)


def check(window, day: str, scan: bool = False) -> end_of_day.Checked:
    """What Carnet knows of `day` in a window's project; `scan`: look
    again at the disks plugged in (else what was seen of them last, as
    cheap as reading a setting a disk)."""
    db, project = window.db, window.project
    items = getattr(getattr(window, 'media', None), '_items', [])
    media = [i.media for i in items]
    today = [i for i in items if i.media.day == day and i.raw is None]
    found = end_of_day.Checked(
        today=len(today), sorting=end_of_day.sorting(
            media, day, end_of_day.kept_from(db, project.uuid)),
        unplaced=end_of_day.unplaced(media, day),
        written=end_of_day.written(db.notes(project.id), day),
        unwritten=end_of_day.no_note(db, project.uuid, day),
        untracked=end_of_day.no_track(db, project.uuid, day))
    if today:
        places = count_of(window, scan=scan).places
        found.alone = sum(1 for i in today
                          if places.get(i.media.uuid, 0) < 2)
    map_page = getattr(window, 'map', None)
    found.tracks = map_page is not None
    if map_page is not None:
        found.points = map_page.day_points(day)
    service = getattr(window.get_application(), 'cloud', None)
    servers = servers_of(window)
    if service is not None and servers:
        found.server = next(iter(servers))
        if service.running == project.uuid:
            found.sending = end_of_day.RUNNING
        else:
            summary = service.summary(project)
            found.project_waits = 'project' in summary.waiting
            if found.project_waits:
                found.project_stuck = service.project_stuck(project)
            found.todo_files, found.todo_bytes = end_of_day.to_send(
                summary, found.project_stuck)
            found.unplugged = sorted(set(summary.away.values()))
            found.can_send = found.todo_files > len(summary.away)
            found.sending = end_of_day.LEFT \
                if found.todo_files else end_of_day.SENT
    return found


def left_to_do(window, day: str, scan: bool = False) -> list[str]:
    """The things left to do on `day` (the keys of `end_of_day.left`),
    checked now: the same checks as the list."""
    return end_of_day.left(check(window, day, scan=scan))


def evening_label(todo: list[str]) -> str:
    """The Dashboard's words for tonight."""
    if not todo:
        return _('Day closed')
    left = len(todo)
    return ngettext('%d to do', '%d to do', left) % left
