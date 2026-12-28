# import_report.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What an import brought, in three lines at most: the photos, the videos
and sounds, and what is to check among these (see `checks_window`). Above
them, only when it matters, why the originals must not be erased yet."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gtk

from . import culling, soft_photos
from .checks import Checks
from .dates import format_date
from .db import AUDIO, PHOTO, VIDEO, Media
from .media import duration_text, one_each
from .sound_check import PROBLEMS
from .sound_service import enabled
from .sound_widgets import problem_name
from .thumbnails import thumbnail_file
from .video_check import CUT, UNREADABLE
from .video_service import enabled as videos_enabled

MOST_NAMES = 4


def when_text(media: list[Media]) -> str:
    """When these were taken: '27 Dec, 09:12 – 17:40', or the days."""
    times = sorted(m.captured_at for m in media if m.captured_at)
    if not times:
        return ''
    first, last = times[0], times[-1]
    try:
        one, two = (date.fromisoformat(t[:10]) for t in (first, last))
    except ValueError:
        return ''
    if one != two:
        return f'{format_date(one, False)} – {format_date(two, False)}'
    since, until = first[11:16], last[11:16]
    hours = since if since == until else f'{since} – {until}'
    return f'{format_date(one, False)}, {hours}'


def _names(media: list[Media]) -> str:
    names = [Path(m.rel_path).name for m in media]
    text = ', '.join(names[:MOST_NAMES])
    return text + '…' if len(names) > MOST_NAMES else text


class ImportReport(Gtk.Box):
    """The photos, then the videos and sounds of an import (`media`), as
    the window of `page` (Media) shows them. `leave` closes the dialog,
    before another window is opened."""

    __gtype_name__ = 'CarnetImportReport'

    def __init__(self, page, media: list[Media],
                 leave: Callable[[], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.page = page
        self._leave = leave
        self._stop = threading.Event()
        self._handlers: list[tuple] = []
        self._soft = False              # soft photos were found
        self._blind: list[Media] = []   # photos that cannot be shown
        self._lost: list[Media] = []    # videos damaged
        self._cut: set[str] = set()     # those read up to a point
        # Never hidden among the rest: what is still only on the card.
        self.careful = Adw.PreferencesGroup(visible=False)
        self._why = self._row(_('Do not erase the originals yet'),
                              'dialog-warning-symbolic', 'warning')
        self.careful.add(self._why)
        self.append(self.careful)
        self.lines = Adw.PreferencesGroup()
        self.append(self.lines)
        photos = one_each(m for m in media if m.kind == PHOTO)
        others = [m for m in media if m.kind in (VIDEO, AUDIO)]
        if photos:
            self._add_photos(photos, len([m for m in media
                                          if m.kind == PHOTO]))
        if others:
            self._add_others(others)

    def let_go(self) -> None:
        """The dialog is closed: nothing more is measured or told."""
        self._stop.set()
        for service, handler in self._handlers:
            service.disconnect(handler)
        self._handlers = []

    def _then(self, action: Callable[[], None]) -> None:
        self._leave()
        action()

    @staticmethod
    def _row(title: str, icon: str, *classes: str) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title, use_markup=False)
        row.image = Gtk.Image(icon_name=icon, css_classes=list(classes))
        row.add_prefix(row.image)
        return row

    def _opens(self, row: Adw.ActionRow, action: Callable[[], None]
               ) -> None:
        """The whole line is a button."""
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
        row.set_activatable(True)
        row.connect('activated', lambda _r: self._then(action))

    def _tell_careful(self) -> None:
        """What cannot be read here may still be on the card."""
        said = []
        cut = [m for m in self._lost if m.uuid in self._cut]
        dead = [m for m in self._lost if m.uuid not in self._cut]
        for media, text in (
                (self._blind, _('Cannot be shown: %s')),
                (dead, _('Cannot be read: %s')),
                (cut, _('Stops before its end: %s'))):
            if media:
                said.append(text % _names(media))
        self._why.set_subtitle('\n'.join(said))
        self.careful.set_visible(bool(said))

    # -- photos -----------------------------------------------------------

    def _add_photos(self, photos: list[Media], files: int) -> None:
        said = [when_text(photos)]
        paired = files - len(photos)
        if paired:
            said.append(ngettext('%d in RAW+JPEG', '%d in RAW+JPEG',
                                 paired) % paired)
        row = self._row(
            ngettext('%d photo', '%d photos', len(photos)) % len(photos),
            'camera-photo-symbolic')
        self._opens(row, lambda: self.page.open_light_table(
            soft=self._soft))
        self.lines.add(row)
        self.photos = row

        def tell(more: str = '') -> None:
            row.set_subtitle(' · '.join(filter(None, (*said, more))))

        tell()
        # A photo no picture can be made of may be damaged: known now, it
        # can still be looked at on the card.
        thumbs = self.page.window.thumbnails_dir
        self._blind = [m for m in photos
                       if thumbnail_file(thumbs, m.uuid) is None]
        self._tell_careful()
        if culling.available():
            self._measure(photos, tell)

    def _measure(self, photos: list[Media], tell: Callable[[str], None]
                 ) -> None:
        tell(_('looking for soft photos…'))
        uuids = {m.uuid for m in photos}
        items = [i for i in self.page.items() if i.media.uuid in uuids]

        def told(scores: dict[str, float], finished: bool) -> None:
            if finished:
                count = len(culling.soft(scores, culling.bursts(photos)))
                self._soft = count > 0
                tell(ngettext('%d soft photo', '%d soft photos', count)
                     % count if count else _('no soft photo'))

        soft_photos.measure(
            self.page.window.get_application(), self.page.db,
            self.page.project, items, self._stop, told,
            lambda _done, _total: None)

    # -- videos and sounds ------------------------------------------------

    def _add_others(self, media: list[Media]) -> None:
        parts = []
        for kind, singular, plural in ((VIDEO, '%d video', '%d videos'),
                                       (AUDIO, '%d sound', '%d sounds')):
            count = sum(m.kind == kind for m in media)
            if count:
                parts.append(ngettext(singular, plural, count) % count)
        length = sum(m.duration or 0 for m in media)
        row = self._row(
            ' · '.join(parts),
            'camera-video-symbolic' if any(m.kind == VIDEO for m in media)
            else 'audio-x-generic-symbolic')
        row.set_subtitle(duration_text(length) if length else '')
        self.lines.add(row)
        self._media = {m.uuid: m for m in media}
        self.checks = self._row('', 'object-select-symbolic')
        self._spinner = Adw.Spinner(visible=False)
        self.checks.add_prefix(self._spinner)
        self._opens(self.checks, self.page.open_checks)
        self.lines.add(self.checks)
        for service in (self.page.sounds, self.page.videos):
            if service is not None:
                self._handlers.append((service, service.connect(
                    'changed', lambda _s, _uuid: self._show_checks())))
        self._show_checks()

    def _left(self) -> tuple[set[str], set[str], bool]:
        """(those still to be checked, those that will not be, whether
        it is going on)."""
        page, project = self.page, self.page.project
        left: set[str] = set()
        never: set[str] = set()
        busy = False
        for service, on, kinds in (
                (page.sounds, enabled(page.db), (VIDEO, AUDIO)),
                (page.videos, videos_enabled(page.db), (VIDEO,))):
            mine = {u for u, m in self._media.items() if m.kind in kinds}
            if service is None or not on or not service.ready():
                never |= mine
                continue
            left |= mine & set(service.todo(project))
            never |= mine & service.failed
            busy = busy or service.busy(project)
        return left, never, busy

    def _show_checks(self) -> None:
        """One line for all: what is wrong is seen in the window of the
        checks. Never said to be well before all of it was checked."""
        checks = Checks(self.page)
        left, never, busy = self._left()
        busy = busy and bool(left)
        waiting = [u for u in checks.waiting() if u in self._media]
        self._lost = [self._media[u] for u in self._media
                      if checks.bad_video(u) is not None]
        self._cut = {m.uuid for m in self._lost
                     if checks.videos[m.uuid].state == CUT}
        self._tell_careful()
        said = self._counted(checks, waiting)
        if busy:
            title = _('Checking… %(done)d of %(total)d') % {
                'done': len(self._media) - len(left),
                'total': len(self._media)}
        elif waiting:
            title = ngettext('%d to check', '%d to check',
                             len(waiting)) % len(waiting)
        elif left | never:
            title = _('Not all checked')
        else:
            title = _('Nothing to check')
        missed = len((left | never) if not busy else never)
        if missed:
            said.append(ngettext('%d not checked', '%d not checked',
                                 missed) % missed)
        others = {u for _t, uuids, _w in checks.settings(self._media)
                  for u in uuids}
        if others:
            said.append(ngettext('%d filmed with other settings',
                                 '%d filmed with other settings',
                                 len(others)) % len(others))
        self.checks.set_title(title)
        self.checks.set_subtitle(' · '.join(said))
        self._spinner.set_visible(busy)
        image = self.checks.image
        image.set_visible(not busy)
        name, style = ('dialog-warning-symbolic', 'warning') if waiting \
            else ('dialog-information-symbolic', 'dim-label') \
            if left | never else ('object-select-symbolic', 'success')
        image.set_from_icon_name(name)
        image.set_css_classes([style])

    @staticmethod
    def _counted(checks: Checks, waiting: list[str]) -> list[str]:
        """'1 cut short', '2 clipped': each problem and how many."""
        found = []
        for state, text in ((UNREADABLE, _('%d unreadable')),
                            (CUT, _('%d cut short'))):
            count = sum((v := checks.bad_video(u)) is not None
                        and v.state == state for u in waiting)
            if count:
                found.append(text % count)
        for kind in PROBLEMS:
            count = sum(kind in [p.kind for p in checks.open_problems(u)]
                        for u in waiting)
            if count:
                found.append(f'{count} {problem_name(kind).lower()}')
        return found
