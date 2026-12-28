# import_report.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What an import brought, only to be read: how many of each, the soft
photos (seen on the light table) and what is to check (seen in Checks).
Above, only when it matters, why the originals must not be erased yet."""

from __future__ import annotations

import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gtk

from . import culling, soft_photos
from .checks import Checks
from .db import AUDIO, PHOTO, VIDEO, Media
from .media import one_each
from .sound_service import enabled
from .thumbnails import thumbnail_file
from .video_check import CUT
from .video_service import enabled as videos_enabled

MOST_NAMES = 4


def _names(media: list[Media]) -> str:
    names = [Path(m.rel_path).name for m in media]
    text = ', '.join(names[:MOST_NAMES])
    return text + '…' if len(names) > MOST_NAMES else text


class ImportReport(Gtk.Box):
    """The photos, videos and sounds of an import (`media`), as the page
    `page` (Media) knows them."""

    __gtype_name__ = 'CarnetImportReport'

    def __init__(self, page, media: list[Media]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.page = page
        self._stop = threading.Event()
        self._handlers: list[tuple] = []
        self._soft: int | None = None   # how many, once looked for
        self._measuring = False
        self._blind: list[Media] = []   # photos that cannot be shown
        photos = one_each(m for m in media if m.kind == PHOTO)
        self._media = {m.uuid: m for m in media if m.kind in (VIDEO, AUDIO)}
        self._photos = {m.uuid: m for m in media if m.kind == PHOTO} \
            if page.photos is not None else {}

        self.what = self._label('heading')
        self.what.set_label(self._counts(
            photos, sum(m.kind == PHOTO for m in media) - len(photos)))
        self.append(self.what)
        # Never hidden among the rest: what is still only on the card.
        self.careful = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=2, visible=False)
        careful = self._label('heading', 'warning')
        careful.set_label(_('Do not erase the originals'))
        self.careful.append(careful)
        self.why = self._label('caption')
        self.careful.append(self.why)
        self.prepend(self.careful)
        self.going = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER,
                             visible=False)
        self.going.append(Adw.Spinner())
        self._progress = self._label('dim-label')
        self.going.append(self._progress)
        self.append(self.going)
        self.said = self._label()
        self.append(self.said)

        if photos:
            # A photo no picture can be made of may be damaged: known now,
            # it can still be looked at on the card.
            thumbs = page.window.thumbnails_dir
            self._blind = [m for m in photos
                           if thumbnail_file(thumbs, m.uuid) is None]
            if culling.available():
                self._measure(photos)
        if self._media or self._photos:
            for service in (page.sounds, page.videos, page.photos):
                if service is not None:
                    self._handlers.append((service, service.connect(
                        'changed', lambda _s, _uuid: self._show())))
        self._show()

    def let_go(self) -> None:
        """The dialog is closed: nothing more is measured or told."""
        self._stop.set()
        for service, handler in self._handlers:
            service.disconnect(handler)
        self._handlers = []

    @staticmethod
    def _label(*classes: str) -> Gtk.Label:
        return Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                         css_classes=list(classes))

    def _counts(self, photos: list[Media], paired: int) -> str:
        """'4 photos (4 in RAW+JPEG) · 3 videos'."""
        said = []
        if photos:
            text = ngettext('%d photo', '%d photos',
                            len(photos)) % len(photos)
            if paired:
                text += ' ' + ngettext('(%d in RAW+JPEG)',
                                       '(%d in RAW+JPEG)', paired) % paired
            said.append(text)
        for kind, singular, plural in ((VIDEO, '%d video', '%d videos'),
                                       (AUDIO, '%d sound', '%d sounds')):
            count = sum(m.kind == kind for m in self._media.values())
            if count:
                said.append(ngettext(singular, plural, count) % count)
        return ' · '.join(said)

    def _measure(self, photos: list[Media]) -> None:
        self._measuring = True
        uuids = {m.uuid for m in photos}
        items = [i for i in self.page.items() if i.media.uuid in uuids]

        def told(scores: dict[str, float], finished: bool) -> None:
            if finished:
                self._measuring = False
                self._soft = len(culling.soft(scores,
                                              culling.bursts(photos)))
                self._show()

        soft_photos.measure(
            self.page.window.get_application(), self.page.db,
            self.page.project, items, self._stop, told,
            lambda _done, _total: None)

    def _left(self) -> tuple[set[str], set[str], bool]:
        """(those still to be checked, those that will not be, whether
        it is going on)."""
        page, project = self.page, self.page.project
        left: set[str] = set()
        never: set[str] = set()
        busy = False
        all_of = self._media | self._photos
        for service, on, kinds in (
                (page.sounds, enabled(page.db), (VIDEO, AUDIO)),
                (page.videos, videos_enabled(page.db), (VIDEO,)),
                (page.photos, True, (PHOTO,))):
            mine = {u for u, m in all_of.items() if m.kind in kinds}
            if service is None or not on or not service.ready():
                never |= mine
                continue
            left |= mine & set(service.todo(project))
            never |= mine & service.failed
            busy = busy or service.busy(project)
        return left, never, busy

    def _show(self) -> None:
        """Never said to be well before all of it was checked."""
        checks = Checks(self.page)
        left, never, busy = self._left()
        busy = busy and bool(left)
        total = len(self._media) + len(self._photos)
        self.going.set_visible(busy or self._measuring)
        self._progress.set_label(
            _('Checking… %(done)d of %(total)d') % {
                'done': total - len(left), 'total': total}
            if busy else _('Looking for soft photos…'))
        said = []
        if self._soft:
            said.append(ngettext('%d soft photo', '%d soft photos',
                                 self._soft) % self._soft)
        count = sum(u in self._media or u in self._photos
                    for u in checks.waiting())
        if count:
            said.append(ngettext('%d to check', '%d to check',
                                 count) % count)
        missed = len(never if busy else left | never)
        if missed:
            said.append(ngettext('%d not checked', '%d not checked',
                                 missed) % missed)
        if not said and not self.going.get_visible() and \
                (self._media or self._photos or self._soft is not None):
            said.append(_('Nothing to check'))
        self.said.set_label('\n'.join(said))
        self.said.set_visible(bool(said))
        self._tell_careful(checks)

    def _tell_careful(self, checks: Checks) -> None:
        """What cannot be read here may still be on the card."""
        blind = {m.uuid for m in self._blind}
        lost = [(m, video) for u, m in (self._media | self._photos).items()
                if u not in blind and (
                    video := checks.bad_video(u)) is not None]
        why = []
        for media, text in (
                (self._blind, _('Cannot be shown: %s')),
                ([m for m, v in lost if v.state != CUT],
                 _('Unreadable: %s')),
                ([m for m, v in lost if v.state == CUT],
                 _('Cut short: %s'))):
            if media:
                why.append(text % _names(media))
        self.why.set_label('\n'.join(why))
        self.careful.set_visible(bool(why))
