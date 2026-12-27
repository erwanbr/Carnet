# import_report.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What an import brought, told while one can still go back: the photos
first (how many, the soft ones, those that cannot be shown), then the
videos and the sounds: those that cannot be read to the end, filmed with
other settings, or to listen to again."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gtk

from . import culling, soft_photos, video_check
from .dates import format_date
from .db import AUDIO, PHOTO, VIDEO, Media
from .media import duration_text, one_each
from .sound_service import Overview, enabled
from .sound_widgets import ICONS, summary
from .sounds_window import who
from .thumbnails import thumbnail_file
from .video_check import CUT, rate_text
from .video_service import edit_rate, enabled as videos_enabled

MOST_SOUNDS = 3                 # problems named here; the rest is counted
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
        self._handler = 0
        self._video_handler = 0
        self._sound_rows: list[Gtk.Widget] = []
        self._video_rows: list[Gtk.Widget] = []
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
        if self._handler:
            self.page.sounds.disconnect(self._handler)
            self._handler = 0
        if self._video_handler:
            self.page.videos.disconnect(self._video_handler)
            self._video_handler = 0

    def _then(self, action: Callable[[], None]) -> None:
        self._leave()
        action()

    @staticmethod
    def _row(title: str, subtitle: str = '', icon: str = '',
             *classes: str) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title, subtitle=subtitle,
                            use_markup=False)
        if icon:
            row.add_prefix(Gtk.Image(icon_name=icon,
                                     css_classes=list(classes)))
        return row

    # -- photos -----------------------------------------------------------

    def _add_photos(self, photos: list[Media], files: int) -> None:
        self._photos = Adw.PreferencesGroup()
        said = [when_text(photos)]
        paired = files - len(photos)
        if paired:
            said.append(ngettext('%d in RAW+JPEG', '%d in RAW+JPEG',
                                 paired) % paired)
        row = self._row(
            ngettext('%d photo', '%d photos', len(photos)) % len(photos),
            ' · '.join(filter(None, said)), 'camera-photo-symbolic')
        table = Gtk.Button(label=_('Light table'), valign=Gtk.Align.CENTER)
        table.connect('clicked', lambda _b: self._then(
            self.page.open_light_table))
        row.add_suffix(table)
        self._photos.add(row)
        # A photo no picture can be made of may be damaged: known now, it
        # can still be looked at on the card.
        thumbs = self.page.window.thumbnails_dir
        blind = [m for m in photos
                 if thumbnail_file(thumbs, m.uuid) is None]
        if blind:
            self._photos.add(self._row(
                ngettext('%d photo cannot be shown',
                         '%d photos cannot be shown', len(blind))
                % len(blind),
                _('%s: look at the originals before erasing the card')
                % _names(blind), 'dialog-warning-symbolic', 'warning'))
        self.append(self._photos)
        if culling.available():
            self._measure(photos)

    def _measure(self, photos: list[Media]) -> None:
        self._soft = self._row(_('Looking for soft photos…'), '',
                               'find-location-symbolic')
        self._photos.add(self._soft)
        uuids = {m.uuid for m in photos}
        items = [i for i in self.page.items() if i.media.uuid in uuids]

        def told(scores: dict[str, float], finished: bool) -> None:
            if not finished:
                return
            found = culling.soft(scores, culling.bursts(photos))
            count = len(found)
            if not count:
                self._soft.set_title(_('No soft photo'))
                self._soft.set_subtitle('')
                return
            self._soft.set_title(ngettext(
                '%d soft photo', '%d soft photos', count) % count)
            self._soft.set_subtitle(_names(
                [m for m in photos if m.uuid in found]))
            look = Gtk.Button(label=_('Look…'), valign=Gtk.Align.CENTER)
            look.connect('clicked', lambda _b: self._then(
                lambda: self.page.open_light_table(soft=True)))
            self._soft.add_suffix(look)

        soft_photos.measure(
            self.page.window.get_application(), self.page.db,
            self.page.project, items, self._stop, told, lambda done, total: self._soft.set_subtitle(
                _('%(done)d of %(total)d') % {'done': done,
                                              'total': total}))

    # -- videos and sounds ------------------------------------------------

    def _add_others(self, media: list[Media]) -> None:
        self._others = Adw.PreferencesGroup()
        parts = []
        for kind, singular, plural in ((VIDEO, '%d video', '%d videos'),
                                       (AUDIO, '%d sound', '%d sounds')):
            count = sum(m.kind == kind for m in media)
            if count:
                parts.append(ngettext(singular, plural, count) % count)
        length = sum(m.duration or 0 for m in media)
        self._others.add(self._row(
            ' · '.join(parts), duration_text(length) if length else '',
            'camera-video-symbolic' if any(m.kind == VIDEO for m in media)
            else 'audio-x-generic-symbolic'))
        self.append(self._others)
        self._heard = media
        self._filmed = {m.uuid: m for m in media if m.kind == VIDEO}
        self._video_group = Adw.PreferencesGroup(visible=False)
        self.append(self._video_group)
        videos = self.page.videos
        if self._filmed and videos is not None and videos.ready() and \
                videos_enabled(self.page.db):
            self._video_handler = videos.connect(
                'changed', lambda _s, _uuid: self._show_videos())
            self._show_videos()
        service = self.page.sounds
        if service is None or not enabled(self.page.db):
            return
        if not service.ready():
            self._others.add(self._row(
                _('Their sound was not checked'),
                _('ffmpeg and numpy are needed (python3-numpy)'),
                'dialog-information-symbolic', 'dim-label'))
            return
        self._handler = service.connect(
            'changed', lambda _s, _uuid: self._show_sounds())
        self._show_sounds()

    def _show_videos(self) -> None:
        """The videos that cannot be read to their end, then those filmed
        with other settings than the rest of the project."""
        for row in self._video_rows:
            self._video_group.remove(row)
        self._video_rows = []

        def add(title: str, media: Iterable[str], said: str = '%s',
                *look: str) -> Adw.ActionRow:
            row = self._row(title, said.replace('%s', _names(
                [self._filmed[u] for u in media])), *look)
            self._video_group.add(row)
            self._video_rows.append(row)
            return row

        service, project = self.page.videos, self.page.project
        known = service.found(project)
        new = {u: known[u] for u in self._filmed if u in known}
        left = len(self._filmed.keys() & set(service.todo(project)))
        for cut in (False, True):
            wrong = [u for u, v in new.items() if v.damaged
                     and (v.state == CUT) == cut]
            if wrong:
                add((ngettext('%d video stops before its end',
                              '%d videos stop before their end', len(wrong))
                     if cut else
                     ngettext('%d video cannot be read',
                              '%d videos cannot be read', len(wrong)))
                    % len(wrong), wrong,
                    _('%s: keep the card as it is, the rest may still be '
                      'recovered'), 'dialog-warning-symbolic', 'warning')
        if left and service.busy(project):
            add(_('Checking the videos…'), (), _(
                '%(done)d of %(total)d') % {
                    'done': len(self._filmed) - left,
                    'total': len(self._filmed)}).add_prefix(Adw.Spinner())
        elif new:
            if not any(v.damaged for v in new.values()):
                add(_('The videos can be read to their end'), (), '',
                    'object-select-symbolic', 'success')
            self._show_settings(new, known, add, edit_rate(self.page.db))
        self._video_group.set_visible(bool(self._video_rows))

    @staticmethod
    def _show_settings(new: dict, known: dict, add: Callable,
                       edit: float) -> None:
        icon = 'dialog-information-symbolic', 'dim-label'
        usual, odd = video_check.other_rates(new, known, edit)
        for rate, uuids in sorted(odd.items()):
            add(ngettext('%(count)d video at %(rate)s fps',
                         '%(count)d videos at %(rate)s fps', len(uuids)) % {
                             'count': len(uuids), 'rate': rate_text(rate)},
                uuids, (_('You edit at %s fps') if edit
                        else _('The others are at %s fps')).replace(
                    '%s', rate_text(usual)) + ' · %s', *icon)
        variable = [u for u, v in new.items() if v.variable]
        if variable:
            add(ngettext('%d video with a variable frame rate',
                         '%d videos with a variable frame rate',
                         len(variable)) % len(variable), variable,
                _('The sound may drift in the edit: give them a constant '
                  'rate first') + ' · %s', *icon)
        (width, height), sizes = video_check.other_sizes(new, known)
        for size, uuids in sorted(sizes.items()):
            add(ngettext('%(count)d video in %(size)s',
                         '%(count)d videos in %(size)s', len(uuids)) % {
                             'count': len(uuids),
                             'size': f'{size[0]} × {size[1]}'},
                uuids, _('The others are in %s').replace(
                    '%s', f'{width} × {height}') + ' · %s', *icon)

    def _show_sounds(self) -> None:
        for row in self._sound_rows:
            self._others.remove(row)
        self._sound_rows = []

        def add(row: Adw.ActionRow) -> Adw.ActionRow:
            self._others.add(row)
            self._sound_rows.append(row)
            return row

        page = self.page
        uuids = {m.uuid for m in self._heard}
        left = len(uuids.intersection(page.sounds.todo(page.project)))
        view = Overview(page.db, page.project.id)
        found = [u for u in view.waiting() if u in uuids]
        if left:
            row = add(self._row(_('Listening to them…'), _(
                '%(done)d of %(total)d') % {'done': len(uuids) - left,
                                            'total': len(uuids)}))
            row.add_prefix(Adw.Spinner())
        elif not found:
            failed = uuids & page.sounds.failed
            if failed:
                add(self._row(
                    ngettext('%d sound could not be read',
                             '%d sounds could not be read', len(failed))
                    % len(failed), _names([m for m in self._heard
                                           if m.uuid in failed]),
                    'dialog-warning-symbolic', 'warning'))
            elif uuids & set(view.sounds):
                add(self._row(_('No problem in their sound'), '',
                              'object-select-symbolic', 'success'))
        if not found:
            return
        alone = sum(not view.covered(u) for u in found)
        row = add(self._row(
            ngettext('%d sound to check', '%d sounds to check',
                     len(found)) % len(found),
            ngettext('%d has no other good recording',
                     '%d have no other good recording', alone) % alone
            if alone else _('Another recording is good for each of them'),
            'audio-volume-high-symbolic', 'sound-icon'))
        listen = Gtk.Button(label=_('Listen…'), valign=Gtk.Align.CENTER)
        listen.connect('clicked', lambda _b: self._then(page.open_sounds))
        row.add_suffix(listen)
        for uuid in found[:MOST_SOUNDS]:
            problems = view.problems(uuid)
            said = summary(problems)
            if view.covered(uuid):
                said = f'{said} · {_("good copy found")}'
            row = add(self._row(who(page, view.media[uuid]), said,
                                ICONS[problems[0].kind], 'sound-icon'))
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
            row.set_activatable(True)
            row.connect('activated', lambda _r, u=uuid: self._then(
                lambda: page.open_sounds(u)))
