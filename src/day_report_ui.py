# day_report_ui.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The report of a day gone by, on the Dashboard under its band
(`day_report` gathers it).

The day as a page of a journal: the best photo large with its caption,
the others, the people, the spending, the copies and the Cloud (what of
that day is sent, what is left, at what speed, what exists in one place
only) and what is still left from it (tasks not done, photos to sort).
Its sentence and its figures are the dashboard's to place (`sentence`,
`figures`), those of today too.
"""

from __future__ import annotations

import json
import threading
from datetime import date
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from . import culling, day_report, disks, images
from .budget import (SYMBOLS, ZERO_DECIMALS, category_label,
                     format_amount, format_number)
from .cloud import same_signature
from .db import AUDIO, EXPENSE, PHOTO, VIDEO
from .media import duration_text
from .thumbnails import thumbnail_file
from .widgets import PhotoThumb, clear_box, photo_ratio, wrap_box


# Photos measured for sharpness at most, for the report of a day.
MEASURED_AT_MOST = 60

BEST = 5            # photos shown; the first is the large one
SMALL_HEIGHT = 62   # px, the others
SMALL_WIDEST = 130  # px, a panorama is less high
HERO_HEIGHT = 420   # px, at most
HERO_SIDE = 1600    # px, the large photo loaded from the file
# The colours of the spending bar, the largest first.
SPENDING_COLOURS = ('#c64600', '#e66100', '#f5a26b', '#f9c9a5', '#deddda')


class WholePicture(Gtk.Widget):
    """A picture, whole, as wide as the room there is and at most
    `height` high; `ratio`: its height over its width."""

    __gtype_name__ = 'CarnetWholePicture'

    def __init__(self, height: int, ratio: float, paintable=None, **props):
        super().__init__(overflow=Gtk.Overflow.HIDDEN,
                         halign=Gtk.Align.START, **props)
        self.height = height
        self.ratio = ratio
        self.paintable = paintable

    def set_paintable(self, paintable) -> None:
        self.paintable = paintable
        self.queue_draw()

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        widest = round(self.height / self.ratio)
        if orientation == Gtk.Orientation.HORIZONTAL:
            return min(120, widest), widest, -1, -1
        wide = min(for_size, widest) if for_size > 0 else widest
        height = max(1, round(wide * self.ratio))
        # At no width given, it may be as low as its narrowest.
        least = height if for_size > 0 else max(1, round(
            min(120, widest) * self.ratio))
        return least, height, -1, -1

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        if self.paintable is not None:
            self.paintable.snapshot(snapshot, self.get_width(),
                                    self.get_height())


class DayReportCard(Gtk.Box):
    """The report of a day gone by."""

    def __init__(self, dashboard):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         visible=False)
        self.dashboard = dashboard
        self.window = dashboard.window
        self.day = ''
        self.said: day_report.DayReport | None = None
        self.items: dict = {}
        self.narrow = False
        self._built_for = ''        # the day the journal was made for
        self.journal = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=18, css_classes=['card',
                                                        'day-report'])
        # Shown softly, each time another day comes.
        self.fade = Gtk.Revealer(
            child=self.journal, reveal_child=True,
            transition_type=Gtk.RevealerTransitionType.CROSSFADE,
            transition_duration=280)
        self.append(self.fade)

    # -- the day ----------------------------------------------------------

    def show_day(self, iso: str) -> None:
        """Read a day; a day gone by is told, of today only the figures
        are."""
        window = self.window
        media_page = getattr(window, 'media', None)
        today = date.today().isoformat()
        self.said = None
        if media_page is None or iso > today:
            self.set_visible(False)
            self.day = ''
            self.dashboard.day_told()
            return
        db, project = window.db, window.project
        self.items = {item.media.uuid: item for item in media_page._items
                      if item.raw is None}
        scores, todo = self._sharpness(iso) if iso < today else ({}, [])
        said = self.said = day_report.report(
            iso, [item.media for item in self.items.values()],
            db.transactions(project.id), db.notes(project.id),
            media_page.people_names(), window.map.day_track(iso),
            db.transcribed(project.id), self.kept_from(), best=BEST,
            scores=scores, country_at=self.dashboard.country_at)
        another = iso != self.day
        self.day = iso
        self.dashboard.day_told()
        if said.empty or iso == today:
            self.set_visible(False)
            self._built_for = ''
            return
        self._files = None          # of that day, for its server
        self._build_journal()
        self.set_visible(True)
        if another:
            self.fade.set_reveal_child(False)
            GLib.idle_add(lambda: (self.fade.set_reveal_child(True),
                                   False)[1])
        if todo:
            self._measure(iso, todo)

    # -- sharpness --------------------------------------------------------

    def _sharpness_key(self) -> str:
        return f'sharpness:{self.window.project.uuid}'

    def _sharpness(self, iso: str) -> tuple[dict[str, float], list]:
        """The sharpness of the photos of a day as measured on this
        computer (by the light table, or here), and those that may be
        shown but were never measured (`MEASURED_AT_MOST`)."""
        try:
            kept = json.loads(self.window.db.get_setting(
                self._sharpness_key()) or '{}')
        except ValueError:
            kept = {}
        photos = [item for item in self.items.values()
                  if item.media.day == iso and item.media.kind == PHOTO
                  and item.media.rating >= 0]
        chosen = [i for i in photos if i.media.rating > 0 or i.media.label]
        scores, todo = {}, []
        for item in chosen or photos:
            path = item.path
            if path is None or not item.available:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            signature = [stat.st_size, stat.st_mtime_ns]
            known = kept.get(item.media.uuid) if isinstance(kept, dict) \
                else None
            if isinstance(known, list) and len(known) == 3 and \
                    known[:2] == signature:
                scores[item.media.uuid] = known[2]
            else:
                todo.append((item.media.uuid, path, signature))
        return scores, todo[:MEASURED_AT_MOST]

    def _measure(self, iso: str, todo: list) -> None:
        """Measured in the background, kept for the light table too;
        the photos of the day drawn again if it is still shown."""
        # Each photo tried once a session (one that cannot be read is
        # not tried again and again).
        tried = self.__dict__.setdefault('_tried', set())
        todo = [t for t in todo if t[0] not in tried]
        if not todo or not culling.available() or \
                getattr(self, '_measuring', False):
            return
        tried.update(t[0] for t in todo)
        self._measuring = True

        def work() -> None:
            found = {}
            for uuid, path, signature in todo:
                score = culling.sharpness(path)
                if score is not None:
                    found[uuid] = signature + [round(score, 3)]
            GLib.idle_add(finished, found)

        def finished(found: dict) -> bool:
            self._measuring = False
            if self.window.get_application() is None or not found:
                return GLib.SOURCE_REMOVE
            db, key = self.window.db, self._sharpness_key()
            try:
                kept = json.loads(db.get_setting(key) or '{}')
            except ValueError:
                kept = {}
            if not isinstance(kept, dict):
                kept = {}
            kept.update(found)
            db.set_setting(key, json.dumps(kept))
            if self.day == iso:
                self.show_day(iso)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def set_narrow(self, narrow: bool) -> None:
        if narrow != self.narrow:
            self.narrow = narrow
            if self._built_for:
                self._build_journal()

    def kept_from(self) -> int:
        from .end_of_day import kept_from
        return kept_from(self.window.db, self.window.project.uuid)

    @staticmethod
    def sentence(said) -> str:
        """« 5 photos, 4 kept, 1 interview, 2 people met in Agadez »
        (what is spent and the distance are among the figures)."""
        parts = []
        if said.photos:
            parts.append(ngettext('%d photo', '%d photos', said.photos)
                         % said.photos)
        if said.kept:
            parts.append(ngettext('%d kept', '%d kept', said.kept)
                         % said.kept)
        if said.videos:
            parts.append(ngettext('%d video', '%d videos', said.videos)
                         % said.videos)
        if said.transcribed:
            parts.append(ngettext('%d interview', '%d interviews',
                                  said.transcribed) % said.transcribed)
        elif said.sounds:
            parts.append(ngettext('%d sound', '%d sounds', said.sounds)
                         % said.sounds)
        if said.people:
            parts.append(ngettext('%d person met', '%d people met',
                                  len(said.people)) % len(said.people))
        text = ', '.join(parts)
        if said.places:
            text = _('%(what)s in %(where)s') % {
                'what': text, 'where': said.places[0].split(',')[0]}
        return text

    def _thumbnail(self, media) -> Gdk.Texture | None:
        """The thumbnail of a media, even before Media has loaded it."""
        item = self.items.get(media.uuid)
        if item is not None and item.texture is not None:
            return item.texture
        path = thumbnail_file(self.window.thumbnails_dir, media.uuid)
        if path is None:
            return None
        try:
            return Gdk.Texture.new_from_filename(str(path))
        except GLib.Error:
            return None

    # -- the journal ------------------------------------------------------

    def _build_journal(self) -> None:
        clear_box(self.journal)
        self._built_for = self.day
        said = self.said
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                        hexpand=True)
        self._copies = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._show_copies()
        for part in (self._people(said), self._places_and_notes(said),
                     self._copies, self._left(), self._spending(said)):
            if part is not None:
                right.append(part)
        columns = Gtk.Box(spacing=18 if self.narrow else 26,
                          homogeneous=bool(said.best) and not self.narrow,
                          orientation=Gtk.Orientation.VERTICAL
                          if self.narrow else Gtk.Orientation.HORIZONTAL)
        if said.best:
            columns.append(self._photos(said.best))
        columns.append(right)
        self.journal.append(columns)
        if said.veiled:
            self.journal.append(Gtk.Label(label=ngettext(
                '%d hidden photo of this day is not shown here',
                '%d hidden photos of this day are not shown here',
                said.veiled) % said.veiled, xalign=0, wrap=True,
                css_classes=['caption', 'dim-label']))

    def _show_copies(self, again: bool = False) -> None:
        clear_box(self._copies)
        part = self._cloud(again)
        self._copies.set_visible(part is not None)
        if part is not None:
            self._copies.append(part)

    def copies_changed(self) -> None:
        """Files arrived on the server, or on this mirror: only the
        copies are told again."""
        if self.day and self._built_for == self.day:
            self._show_copies(again=True)

    def _go_media(self, kind=None, person=None, text='') -> None:
        self.window.stack.set_visible_child_name('media')
        self.window.media.show_filtered(self.day, kind, person, text)

    def _light_table(self) -> None:
        self.window.stack.set_visible_child_name('media')
        self.window.media.show_filtered(self.day)
        self.window.media.open_light_table()

    def _select(self, uuid: str) -> None:
        self.window.stack.set_visible_child_name('media')
        self.window.media.select_uuid(uuid, on_its_day=True)

    @staticmethod
    def _title(text: str) -> Gtk.Label:
        return Gtk.Label(label=text, xalign=0,
                         css_classes=['report-section'])

    @staticmethod
    def _link(label: str, action, tip: str = '') -> Gtk.Button:
        button = Gtk.Button(label=label, css_classes=['report-link'],
                            tooltip_text=tip or None)
        button.connect('clicked', lambda _b: action())
        return button

    def _photos(self, best: list) -> Gtk.Widget:
        """The best photo large, its caption under it, then the others:
        each whole."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        first = best[0]
        hero = WholePicture(HERO_HEIGHT, photo_ratio(first),
                            self._thumbnail(first))
        button = Gtk.Button(child=hero, halign=Gtk.Align.START,
                            css_classes=['flat', 'report-photo'],
                            overflow=Gtk.Overflow.HIDDEN,
                            tooltip_text=_('Show in Media'))
        button.connect('clicked', lambda _b, u=first.uuid: self._select(u))
        box.append(button)
        if hero.paintable is None:
            self._await(first, hero)
        self._load_large(first, hero)
        if first.caption:
            box.append(Gtk.Label(
                label=first.caption, xalign=0, wrap=True, lines=3,
                margin_top=4, ellipsize=Pango.EllipsizeMode.END,
                css_classes=['heading']))
        when = [first.captured_at[11:16]] \
            if len(first.captured_at) >= 16 else []
        if first.place:
            when.append(first.place)
        if first.rating > 0:
            when.append('★' * first.rating)
        if when:
            box.append(Gtk.Label(label=' · '.join(when), xalign=0, wrap=True,
                                 css_classes=['dim-label', 'caption']))
        said = self.said
        rest = said.photos + said.videos + said.sounds - len(best)
        if len(best) > 1 or rest > 0:
            row = wrap_box(6, 6, margin_top=6)
            for found in best[1:]:
                picture = PhotoThumb(SMALL_HEIGHT, self._thumbnail(found),
                                     photo_ratio(found), SMALL_WIDEST)
                if picture.paintable is None:
                    self._await(found, picture)
                small = Gtk.Button(
                    child=picture,
                    overflow=Gtk.Overflow.HIDDEN, valign=Gtk.Align.CENTER,
                    css_classes=['flat', 'report-photo'],
                    tooltip_text='★' * found.rating or None)
                small.connect('clicked',
                              lambda _b, u=found.uuid: self._select(u))
                row.append(small)
            if rest > 0:
                more = Gtk.Button(label='+%d' % rest, width_request=54,
                                  height_request=SMALL_HEIGHT,
                                  css_classes=['flat', 'report-rest'],
                                  tooltip_text=_('All the media'))
                more.connect('clicked', lambda _b: self._go_media())
                row.append(more)
            box.append(row)
        return box

    def _await(self, media, picture: Gtk.Widget) -> None:
        """Its thumbnail is not made yet: shown once it is."""
        item = self.items.get(media.uuid)
        if item is None:
            return
        handler = item.connect('notify::texture', lambda i, _p: (
            i.disconnect(handler), picture.paintable
            or picture.set_paintable(i.texture)))
        self.window.media.loader.request(item)

    def _load_large(self, media, picture: WholePicture) -> None:
        """The photo itself, at the size of the card (the thumbnail is
        shown meanwhile)."""
        item = self.items.get(media.uuid)
        path = item.path if item is not None else None
        if media.kind != PHOTO or path is None or not path.exists():
            return

        def work() -> None:
            try:
                pixbuf = images.load_photo(path, HERO_SIDE)
            except (GLib.Error, OSError, ValueError):
                pixbuf = None
            if pixbuf is not None:
                GLib.idle_add(lambda: (picture.set_paintable(
                    Gdk.Texture.new_for_pixbuf(pixbuf)), False)[1])

        threading.Thread(target=work, daemon=True).start()

    def figures(self) -> list[tuple]:
        """The day in numbers, each a way to what it counts: (icon,
        number, what, under, action)."""
        said = self.said
        if said is None:
            return []
        found = []
        today = self.day == date.today().isoformat()
        if said.photos:
            under = [ngettext('%d kept', '%d kept', said.kept) % said.kept] \
                if said.kept or not today else []
            if said.rejected:
                under.append(ngettext('%d rejected', '%d rejected',
                                      said.rejected) % said.rejected)
            found.append((
                'camera-photo-symbolic', str(said.photos),
                ngettext('photo', 'photos', said.photos),
                ' · '.join(under), self._light_table))
        if said.videos:
            found.append((
                'camera-video-symbolic', duration_text(said.video_seconds),
                ngettext('of video', 'of video', said.videos),
                ngettext('%d clip', '%d clips', said.videos) % said.videos,
                lambda: self._go_media(VIDEO)))
        if said.sounds:
            found.append((
                'audio-input-microphone-symbolic',
                duration_text(said.sound_seconds), _('of sound'),
                ngettext('%d transcribed', '%d transcribed',
                         said.transcribed) % said.transcribed
                if said.transcribed else
                ngettext('%d recording', '%d recordings',
                         said.sounds) % said.sounds,
                lambda: self._go_media(AUDIO)))
        if said.km >= 0.1:
            found.append(('mark-location-symbolic', '%.1f' % said.km,
                          _('km of track'), _('See the map'),
                          lambda: self.window.show_on_map(self.day)))
        if said.spent:
            currency, cents = max(said.spent.items(), key=lambda kv: kv[1])
            others = len(said.spent) - 1
            found.append((
                'carnet-wallet-symbolic',
                format_number(cents, currency not in ZERO_DECIMALS),
                # Translators: under an amount: '€ spent'.
                _('%s spent') % SYMBOLS.get(currency, currency), ngettext(
                    'and %d other currency', 'and %d other currencies',
                    others) % others if others else ', '.join(
                    category_label(EXPENSE, c)
                    for c, _cents in said.by_category[:2]),
                lambda: self.window.stack.set_visible_child_name('budget')))
        if said.notes:
            count = len(said.notes)
            found.append((
                'document-edit-symbolic', str(count),
                ngettext('note', 'notes', count), said.notes[0],
                lambda u=said.note_uuids[0]: self.window.show_record(
                    'note', u)))
        return found

    def _people(self, said) -> Gtk.Widget | None:
        if not said.people:
            return None
        from .people_page import show_avatar
        rows = {r['id']: r for r in self.window.db.list_people()}
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(self._title(_('People')))
        wrap = wrap_box(6, 6)
        for name, pid in zip(said.people, said.people_ids):
            person = rows.get(pid)
            content = Gtk.Box(spacing=8)
            avatar = Adw.Avatar(size=28, text=name, show_initials=True)
            if person is not None:
                show_avatar(self.window, avatar, person)
            content.append(avatar)
            content.append(Gtk.Label(label=name))
            tip = None
            if person is not None and person['anonymous']:
                content.append(Gtk.Image(icon_name='dialog-warning-symbolic',
                                         css_classes=['error']))
                tip = _('Asked for anonymity')
            button = Gtk.Button(child=content, tooltip_text=tip,
                                css_classes=['flat', 'report-person'])
            button.connect('clicked',
                           lambda _b, p=pid: self._go_media(person=p))
            wrap.append(button)
        box.append(wrap)
        return box

    def _places_and_notes(self, said) -> Gtk.Widget | None:
        rows = []
        if said.places:
            rows.append((_('Places'), [
                self._link(place, lambda t=place: self._go_media(text=t))
                for place in said.places]))
        if said.notes:
            rows.append((_('Notes'), [
                self._link(title, lambda u=uuid: self.window.show_record(
                    'note', u))
                for title, uuid in zip(said.notes, said.note_uuids)]))
        if not rows:
            return None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for title, buttons in rows:
            part = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            part.append(self._title(title))
            wrap = wrap_box(4, 4)
            for button in buttons:
                wrap.append(button)
            part.append(wrap)
            box.append(part)
        return box

    def _spending(self, said) -> Gtk.Widget | None:
        """Spending by category, as a bar and in words."""
        if not said.by_category:
            return None
        currency = max(said.spent.items(), key=lambda kv: kv[1])[0]
        total = sum(cents for _c, cents in said.by_category) or 1
        parts = said.by_category[:len(SPENDING_COLOURS) - 1]
        rest = sum(cents for _c, cents in
                   said.by_category[len(SPENDING_COLOURS) - 1:])
        if rest:
            parts = parts + [('', rest)]
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(self._title(_('Spending')))
        bar = Gtk.DrawingArea(content_height=10, hexpand=True)

        def draw(_area, cr, width, height) -> None:
            x = 0.0
            for index, (_category, cents) in enumerate(parts):
                rgba = Gdk.RGBA()
                rgba.parse(SPENDING_COLOURS[index])
                cr.set_source_rgba(rgba.red, rgba.green, rgba.blue, 1)
                part = width * cents / total
                cr.rectangle(x, 0, max(part - 2, 1), height)
                cr.fill()
                x += part

        bar.set_draw_func(draw)
        button = Gtk.Button(child=bar, css_classes=['flat', 'report-bar'],
                            tooltip_text=_('Budget'))
        button.connect('clicked', lambda _b: self.window.stack
                       .set_visible_child_name('budget'))
        box.append(button)
        words = ' · '.join(
            '%s %s' % (category_label(EXPENSE, category) if category
                       else _('Other'), format_amount(cents, currency))
            for category, cents in parts)
        box.append(Gtk.Label(label=words, xalign=0, wrap=True,
                             css_classes=['report-under']))
        return box

    def _undone_tasks(self) -> list:
        from .db import TASK
        return [item for item in getattr(self.dashboard, '_items', [])
                if item.kind == TASK and item.day == self.day
                and not item.done]

    def _day_uuids(self) -> set[str]:
        return {u for u, item in self.items.items()
                if item.media.day == self.day}

    def _cloud(self, again: bool = False) -> Gtk.Widget | None:
        """The copies and the Cloud for the media of that day: what
        exists in one place only, what is on the server, what is left
        to send and how long it would take. `again`, during a sending:
        its files are not looked at anew."""
        from . import end_of_day
        from .end_of_day_window import _duration
        window = self.window
        day = self._day_uuids()
        rows = []
        awaited = day & self.dashboard.awaited()
        alone = day & self.dashboard.alone - awaited
        if awaited:
            rows.append(('dialog-warning-symbolic', 'warning', ngettext(
                '%d media not received yet', '%d media not received yet',
                len(awaited)) % len(awaited), '',
                self.dashboard.open_storage))
        if alone:
            rows.append(('dialog-warning-symbolic', 'error', ngettext(
                '%d media of that day exists in one place only',
                '%d media of that day exist in one place only',
                len(alone)) % len(alone), _('Copy them now'),
                self.dashboard.open_storage))
        service = getattr(window.get_application(), 'cloud', None)
        settings = service.settings(window.project) \
            if service is not None else None
        destination = service.destination(settings.destination) \
            if settings is not None and settings.destination else None
        if destination is not None:
            state = service.state(window.project)
            sent = state.get('sent') or {}
            wrong = bool(state.get('error') or state.get('failed'))
            done = todo = 0
            unplugged = set()
            running = service.running == window.project.uuid
            if not (again and running and self._files is not None):
                self._files = [item for item in service.items(
                    window.project, settings, None, away=True)
                    if item.key.split(':')[0] in day]
            # The sending under way just put them there.
            arrived = service.on_server(window.project) - sent.keys()
            for item in self._files:
                if item.key in arrived or same_signature(
                        sent.get(item.key), item.signature):
                    done += item.size
                else:
                    todo += item.size
                    if item.away:
                        unplugged.add(item.away)

            def cloud() -> None:
                self.dashboard.open_storage(server=wrong)

            if done:
                rows.append(('object-select-symbolic', 'success',
                             _('%(size)s sent to %(server)s') % {
                                 'size': GLib.format_size(done),
                                 'server': destination.name}, '', cloud))
            speed = end_of_day.measured_speed(window.db, destination.id)
            if todo:
                eta = end_of_day.sending_time(todo, speed)
                rows.append(('send-to-symbolic', 'warning',
                             _('%s still to send') % GLib.format_size(todo),
                             disks.plug_to_send(unplugged) if unplugged else
                             _('%(time)s at the last speed seen (%(speed)s/s)')
                             % {'time': _duration(eta),
                                'speed': GLib.format_size(int(speed))}
                             if eta is not None else '',
                             cloud))
            elif not done:
                rows.append(('dialog-information-symbolic', 'dim-label',
                             _('Nothing of that day to send'), '', cloud))
        elif not rows:
            return None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self._title(_('Copies and Cloud')))
        for icon, style, text, under, action in rows:
            line = Gtk.Box(spacing=8)
            line.append(Gtk.Image(icon_name=icon, css_classes=[style],
                                  valign=Gtk.Align.START, margin_top=2))
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            hexpand=True)
            words.append(Gtk.Label(label=text, xalign=0, wrap=True,
                                   css_classes=['error'] if style == 'error'
                                   else []))
            if under:
                words.append(Gtk.Label(label=under, xalign=0, wrap=True,
                                       css_classes=['report-under']))
            line.append(words)
            line.append(Gtk.Image(icon_name='go-next-symbolic',
                                  css_classes=['dim-label']))
            button = Gtk.Button(child=line, css_classes=['flat',
                                                         'report-line'])
            button.connect('clicked', lambda _b, a=action: a())
            box.append(button)
        return box

    def _left(self) -> Gtk.Widget:
        """What is still left from that day."""
        from . import end_of_day
        media = [item.media for item in self.items.values()]
        rows = []
        for task in self._undone_tasks():
            rows.append(('checkbox-symbolic', task.title or _('Untitled'),
                         lambda t=task: self.dashboard._open_dialog(
                             t, t.kind)))
        # Photos without stars: a reminder until a choice was made; once
        # sorted, only said (greyed) beside what is left, never under
        # « Nothing ».
        sorted_ = end_of_day.sorting(media, self.day, self.kept_from())
        quiet = []
        if sorted_.unrated:
            line = ('view-grid-symbolic', ngettext(
                '%d photo left without stars',
                '%d photos left without stars', sorted_.unrated)
                % sorted_.unrated, self._light_table)
            (quiet if sorted_.done else rows).append(line)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self._title(_('Left from that day')))
        if not rows:
            line = Gtk.Box(spacing=8, margin_start=8)
            line.append(Gtk.Image(icon_name='object-select-symbolic',
                                  css_classes=['success']))
            line.append(Gtk.Label(label=_('Nothing'), xalign=0))
            box.append(line)
            quiet = []
        for (icon, text, action), style in [(r, 'warning') for r in rows] \
                + [(r, 'dim-label') for r in quiet]:
            line = Gtk.Box(spacing=8)
            line.append(Gtk.Image(icon_name=icon, css_classes=[style]))
            line.append(Gtk.Label(label=text, xalign=0, wrap=True,
                                  hexpand=True, css_classes=[]
                                  if style == 'warning' else ['dim-label']))
            line.append(Gtk.Image(icon_name='go-next-symbolic',
                                  css_classes=['dim-label']))
            button = Gtk.Button(child=line, css_classes=['flat',
                                                         'report-line'])
            button.connect('clicked', lambda _b, a=action: a())
            box.append(button)
        return box
