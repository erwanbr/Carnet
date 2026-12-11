# day_report_ui.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The report of a day gone by, on the Dashboard above its greyed
agenda (`day_report` gathers it).

Folded, it is one sentence and a strip of the best photos, with a way
to unfold it; unfolded, the whole day as a page of a journal: the best
photo large with its caption, the numbers, the people, the spending,
the copies and the Cloud (what of that day is sent, what is left, at
what speed, what exists in one place only), the shots of the list
taken that day and what is still left from it (tasks not done, photos
to sort, facts to check).
"""

from __future__ import annotations

import json
import threading
from datetime import date
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, Graphene, Gtk, Pango

from . import culling, day_report, exif, images, shotlist
from .budget import category_label, format_amount
from .cloud import same_signature
from .db import AUDIO, EXPENSE, PHOTO, VIDEO
from .media import duration_text, is_raw
from .thumbnails import thumbnail_file
from .widgets import clear_box


# Photos measured for sharpness at most, for the report of a day.
MEASURED_AT_MOST = 60

BEST = 5            # photos in the strip; the first is the large one
STRIP_HEIGHT = 78   # px
HERO_HEIGHT = 300   # px
HERO_SIDE = 1600    # px, the large photo loaded from the file
# The colours of the spending bar, the largest first.
SPENDING_COLOURS = ('#c64600', '#e66100', '#f5a26b', '#f9c9a5', '#deddda')


class CoverPicture(Gtk.Widget):
    """A picture filling its width at a given height, cropped (a
    Gtk.Picture asks for the whole size of its image)."""

    __gtype_name__ = 'CarnetCoverPicture'

    def __init__(self, height: int, paintable=None, **props):
        super().__init__(overflow=Gtk.Overflow.HIDDEN, hexpand=True,
                         **props)
        self.height = height
        self.paintable = paintable

    def set_paintable(self, paintable) -> None:
        self.paintable = paintable
        self.queue_draw()

    def do_measure(self, orientation, _for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 24, self.height, -1, -1
        return self.height, self.height, -1, -1

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        if self.paintable is None:
            return
        own_w = self.paintable.get_intrinsic_width() or width
        own_h = self.paintable.get_intrinsic_height() or height
        scale = max(width / own_w, height / own_h)
        shown_w, shown_h = own_w * scale, own_h * scale
        snapshot.save()
        snapshot.translate(Graphene.Point().init((width - shown_w) / 2,
                                                 (height - shown_h) / 2))
        self.paintable.snapshot(snapshot, shown_w, shown_h)
        snapshot.restore()


class DayReportCard(Gtk.Box):
    """The report of a day gone by, folded or unfolded."""

    def __init__(self, dashboard):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         visible=False)
        self.dashboard = dashboard
        self.window = dashboard.window
        self.day = ''
        self.said: day_report.DayReport | None = None
        self.items: dict = {}
        self.unfolded = False
        self.narrow = False
        self._built_for = ''        # the day the journal was made for

        self.card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            css_classes=['card', 'day-report'],
                            overflow=Gtk.Overflow.HIDDEN)
        # Shown softly, each time another day comes.
        self.fade = Gtk.Revealer(
            child=self.card, reveal_child=True,
            transition_type=Gtk.RevealerTransitionType.CROSSFADE,
            transition_duration=280)
        self.append(self.fade)

        # Folded: a sentence and a strip; all of it unfolds the day.
        self.summary = Gtk.Button(css_classes=['flat', 'report-summary'])
        self.summary.connect('clicked', lambda _b: self.toggle())
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        line = Gtk.Box(spacing=12)
        self.sentence = Gtk.Label(xalign=0, wrap=True, hexpand=True,
                                  wrap_mode=Pango.WrapMode.WORD_CHAR)
        line.append(self.sentence)
        self.more = Gtk.Box(spacing=6, valign=Gtk.Align.START,
                            css_classes=['report-more'])
        self.more_label = Gtk.Label()
        self.more_icon = Gtk.Image()
        self.more.append(self.more_label)
        self.more.append(self.more_icon)
        line.append(self.more)
        top.append(line)
        self.strip = Gtk.Box(spacing=6, homogeneous=True)
        top.append(self.strip)
        self.summary.set_child(top)
        self.card.append(self.summary)

        # Unfolded: the whole day.
        self.journal = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=18, margin_start=18, margin_end=18,
                               margin_bottom=18)
        self.unfold = Gtk.Revealer(
            child=self.journal, reveal_child=False,
            transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
            transition_duration=250)
        self.card.append(self.unfold)

    # -- the day ----------------------------------------------------------

    def show_day(self, iso: str) -> None:
        window = self.window
        media_page = getattr(window, 'media', None)
        if media_page is None or iso >= date.today().isoformat():
            self.set_visible(False)
            self.day = ''
            return
        db, project = window.db, window.project
        self.items = {item.media.uuid: item for item in media_page._items}
        track = [point for _stored, t in
                 getattr(self.dashboard.map, '_tracks', [])
                 for point in t.points]
        scores, todo = self._sharpness(iso)
        said = day_report.report(
            iso, [item.media for item in self.items.values()],
            db.transactions(project.id), db.notes(project.id),
            media_page.people_names(), track,
            db.transcribed(project.id), self.kept_from(), best=BEST,
            scores=scores)
        if said.empty:
            self.set_visible(False)
            self.day = ''
            return
        another = iso != self.day
        self.day, self.said = iso, said
        self._built_for = ''
        self.sentence.set_markup(self._sentence(said))
        self._fill_strip(said)
        self._show_fold()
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
                todo.append((item.media.uuid, path,
                             is_raw(item.media.rel_path), signature))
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
            for uuid, path, raw, signature in todo:
                score = culling.sharpness(path, raw)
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
            self._built_for = ''
            if self.unfolded and self.day:
                self._build_journal()

    def toggle(self) -> None:
        self.unfolded = not self.unfolded
        self._show_fold()

    def kept_from(self) -> int:
        stars = self.window.db.get_setting(
            f'deliver_stars:{self.window.project.uuid}', '3')
        return int(stars) if stars.isdigit() and int(stars) > 0 else 3

    def _show_fold(self) -> None:
        """Folded or unfolded; the journal made when first unfolded."""
        if self.unfolded and self._built_for != self.day:
            self._build_journal()
        self.more_label.set_label(_('Less') if self.unfolded
                                  else _('Examine the report'))
        self.more_icon.set_from_icon_name(
            'pan-up-symbolic' if self.unfolded else 'pan-down-symbolic')
        self.summary.set_tooltip_text(
            None if self.unfolded else _('Unfold the report of the day'))
        # Unfolded, the large photo and the others take the strip's place.
        self.strip.set_visible(not self.unfolded)
        self.unfold.set_reveal_child(self.unfolded)
        if self.unfolded:
            self.summary.add_css_class('unfolded')
        else:
            self.summary.remove_css_class('unfolded')

    # -- folded -----------------------------------------------------------

    @staticmethod
    def _sentence(said) -> str:
        """« Day report — 5 photos, 4 kept, 1 interview, 2 people met,
        12,500 FCFA spent in Agadez. »"""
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
        if said.spent:
            parts.append(_('%s spent') % ' + '.join(
                format_amount(cents, currency) for currency, cents
                in sorted(said.spent.items(), key=lambda kv: -kv[1])))
        if said.km >= 0.1 and not said.photos:
            parts.append(_('%.1f km') % said.km)
        text = ', '.join(parts)
        if said.places:
            text = _('%(what)s in %(where)s') % {
                'what': text, 'where': said.places[0].split(',')[0]}
        return '<b>%s</b>   %s' % (
            GLib.markup_escape_text(_('Day report')),
            GLib.markup_escape_text(text))

    def _fill_strip(self, said) -> None:
        clear_box(self.strip)
        for found in said.best:
            picture = CoverPicture(STRIP_HEIGHT, self._thumbnail(found),
                                   css_classes=['report-thumb'])
            self.strip.append(picture)
        # The strip is always five wide; the first place left says
        # there is more than this.
        if said.best and len(said.best) < BEST:
            rest = said.photos + said.videos + said.sounds - len(said.best)
            more = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                           valign=Gtk.Align.CENTER, spacing=2)
            if rest > 0:
                more.append(Gtk.Label(label='+%d' % rest,
                                      css_classes=['report-number']))
            more.append(Gtk.Label(label=_('more'),
                                  css_classes=['report-under']))
            tile = Gtk.Box(css_classes=['report-rest'])
            more.set_hexpand(True)
            tile.append(more)
            self.strip.append(tile)
            for _missing in range(BEST - len(said.best) - 1):
                self.strip.append(Gtk.Box())
        self.strip.set_visible(bool(said.best) and not self.unfolded)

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

    # -- unfolded ---------------------------------------------------------

    def _build_journal(self) -> None:
        clear_box(self.journal)
        self._built_for = self.day
        said = self.said
        if said.best:
            self.journal.append(self._photos(said.best))
        tiles = self._tiles(said)
        if tiles is not None:
            self.journal.append(tiles)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       hexpand=True)
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                        hexpand=True)
        for part in (self._people(said),
                     self._places_and_notes(said), self._spending(said)):
            if part is not None:
                left.append(part)
        for part in (self._cloud(), self._shots(), self._left()):
            if part is not None:
                right.append(part)
        columns = Gtk.Box(spacing=32, homogeneous=not self.narrow,
                          orientation=Gtk.Orientation.VERTICAL
                          if self.narrow else Gtk.Orientation.HORIZONTAL)
        for column in (left, right):
            if column.get_first_child() is not None:
                columns.append(column)
        if columns.get_first_child() is not None:
            self.journal.append(columns)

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
        """The best photo large, its caption on it; the others under."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        first = best[0]
        hero = CoverPicture(HERO_HEIGHT if not self.narrow
                            else HERO_HEIGHT * 2 // 3,
                            self._thumbnail(first))
        overlay = Gtk.Overlay(child=hero)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        valign=Gtk.Align.END, css_classes=['report-hero'])
        when = []
        if len(first.captured_at) >= 16:
            when.append(first.captured_at[11:16])
        if first.place:
            when.append(first.place)
        if first.rating > 0:
            when.append('★' * first.rating)
        if when:
            words.append(Gtk.Label(label='  ·  '.join(when), xalign=0,
                                   css_classes=['report-hero-when']))
        if first.caption:
            words.append(Gtk.Label(
                label=first.caption, xalign=0, wrap=True, lines=2,
                ellipsize=Pango.EllipsizeMode.END,
                css_classes=['report-hero-caption']))
        if words.get_first_child() is not None:
            overlay.add_overlay(words)
        button = Gtk.Button(child=overlay,
                            css_classes=['flat', 'report-photo'],
                            overflow=Gtk.Overflow.HIDDEN,
                            tooltip_text=_('Show in Media'))
        button.connect('clicked', lambda _b, u=first.uuid: self._select(u))
        box.append(button)
        self._load_large(first, hero)
        if len(best) > 1:
            row = Gtk.Box(spacing=6, homogeneous=True)
            for found in best[1:]:
                picture = CoverPicture(STRIP_HEIGHT + 20,
                                       self._thumbnail(found))
                small = Gtk.Button(
                    child=picture, overflow=Gtk.Overflow.HIDDEN,
                    css_classes=['flat', 'report-photo'],
                    tooltip_text='★' * found.rating or None)
                small.connect('clicked',
                              lambda _b, u=found.uuid: self._select(u))
                row.append(small)
            self._all_media(row, best)
            box.append(row)
        return box

    def _all_media(self, row: Gtk.Box, best: list) -> None:
        """The places left in the row: the first a way to all the media
        of the day."""
        said = self.said
        rest = said.photos + said.videos + said.sounds - len(best)
        left = BEST - len(best)
        if left and rest > 0:
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              valign=Gtk.Align.CENTER, spacing=2)
            content.append(Gtk.Label(label='+%d' % rest,
                                     css_classes=['report-number']))
            content.append(Gtk.Label(label=_('All the media'),
                                     css_classes=['report-under']))
            button = Gtk.Button(child=content,
                                css_classes=['flat', 'report-rest'])
            button.connect('clicked', lambda _b: self._go_media())
            row.append(button)
            left -= 1
        for _missing in range(left):
            row.append(Gtk.Box())

    def _load_large(self, media, picture: CoverPicture) -> None:
        """The photo itself, at the size of the card (the thumbnail is
        shown meanwhile)."""
        item = self.items.get(media.uuid)
        path = item.path if item is not None else None
        if media.kind != PHOTO or path is None or not path.exists():
            return

        def work() -> None:
            try:
                if is_raw(path.name):
                    preview = exif.raw_preview(path)
                    pixbuf = images.load_scaled_bytes(
                        preview, HERO_SIDE, exif.orientation(path)) \
                        if preview else None
                else:
                    pixbuf = images.load_scaled(str(path), HERO_SIDE)
            except (GLib.Error, OSError, ValueError):
                pixbuf = None
            if pixbuf is not None:
                GLib.idle_add(lambda: (picture.set_paintable(
                    Gdk.Texture.new_for_pixbuf(pixbuf)), False)[1])

        threading.Thread(target=work, daemon=True).start()

    def _tiles(self, said) -> Gtk.Widget | None:
        """The day in numbers, each a way to what it counts."""
        tiles = []
        if said.photos:
            under = [ngettext('%d kept', '%d kept', said.kept) % said.kept]
            if said.rejected:
                under.append(ngettext('%d rejected', '%d rejected',
                                      said.rejected) % said.rejected)
            tiles.append((str(said.photos), ngettext(
                'photo', 'photos', said.photos), ' · '.join(under),
                self._light_table))
        if said.videos:
            tiles.append((duration_text(said.video_seconds), ngettext(
                'of video', 'of video', said.videos), ngettext(
                '%d clip', '%d clips', said.videos) % said.videos,
                lambda: self._go_media(VIDEO)))
        if said.sounds:
            tiles.append((duration_text(said.sound_seconds), _('of sound'),
                          ngettext('%d transcribed', '%d transcribed',
                                   said.transcribed) % said.transcribed
                          if said.transcribed else
                          ngettext('%d recording', '%d recordings',
                                   said.sounds) % said.sounds,
                          lambda: self._go_media(AUDIO)))
        if said.km >= 0.1:
            tiles.append(('%.1f' % said.km, _('km of track'), '',
                          lambda: self.dashboard._map_of(self.day)))
        if said.spent:
            currency, cents = max(said.spent.items(), key=lambda kv: kv[1])
            others = len(said.spent) - 1
            tiles.append((format_amount(cents, currency), _('spent'),
                          ngettext('and %d other currency',
                                   'and %d other currencies', others)
                          % others if others else '',
                          lambda: self.window.stack.set_visible_child_name(
                              'budget')))
        if not tiles:
            return None
        box = Gtk.Box(spacing=8, homogeneous=True)
        for number, what, under, action in tiles:
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=0)
            content.append(Gtk.Label(label=number, xalign=0,
                                     ellipsize=Pango.EllipsizeMode.END,
                                     css_classes=['report-number']))
            content.append(Gtk.Label(label=what, xalign=0,
                                     ellipsize=Pango.EllipsizeMode.END,
                                     css_classes=['report-what']))
            if under:
                content.append(Gtk.Label(
                    label=under, xalign=0, ellipsize=Pango.EllipsizeMode.END,
                    css_classes=['report-under']))
            tile = Gtk.Button(child=content, css_classes=['report-tile'])
            tile.connect('clicked', lambda _b, a=action: a())
            box.append(tile)
        if self.narrow and len(tiles) > 3:
            box.set_homogeneous(False)
            flow = Adw.WrapBox(child_spacing=8, line_spacing=8)
            while (child := box.get_first_child()) is not None:
                box.remove(child)
                flow.append(child)
            return flow
        return box

    def _people(self, said) -> Gtk.Widget | None:
        if not said.people:
            return None
        from .people_page import show_avatar
        rows = {r['id']: r for r in self.window.db.list_people()}
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(self._title(_('People')))
        wrap = Adw.WrapBox(child_spacing=6, line_spacing=6)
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
            wrap = Adw.WrapBox(child_spacing=4, line_spacing=4)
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

    def _shots(self) -> Gtk.Widget | None:
        """The shots of the list taken that day; how many still missing."""
        db, project = self.window.db, self.window.project
        shots = db.shots(project.id)
        if not shots:
            return None
        people = {r['uuid']: r['id'] for r in db.list_people()}
        media = [item.media for item in self.items.values()]
        that_day = [m for m in media if m.day == self.day]
        taken = [c for c in shotlist.coverage(shots, that_day, people,
                                              self.kept_from())
                 if c.found]
        missing = shotlist.missing(shotlist.coverage(
            shots, media, people, self.kept_from()))
        if not taken and not missing:
            return None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self._title(_('Shot list')))
        for found in taken:
            line = Gtk.Box(spacing=8)
            line.append(Gtk.Image(icon_name='object-select-symbolic',
                                  css_classes=['success']))
            line.append(Gtk.Label(label=found.shot.title, xalign=0,
                                  wrap=True, hexpand=True))
            button = Gtk.Button(child=line, css_classes=['flat',
                                                         'report-line'])
            button.connect('clicked', lambda _b, u=found.found[0].uuid:
                           self._select(u))
            box.append(button)
        if missing:
            line = Gtk.Box(spacing=8, css_classes=['dim-label'],
                           margin_start=8)
            line.append(Gtk.Image(icon_name='content-loading-symbolic'))
            line.append(Gtk.Label(
                label=ngettext('%d still missing', '%d still missing',
                               len(missing)) % len(missing), xalign=0))
            box.append(line)
        return box

    def _undone_tasks(self) -> list:
        from .db import TASK
        return [item for item in getattr(self.dashboard, '_items', [])
                if item.kind == TASK and item.day == self.day
                and not item.done]

    def _day_uuids(self) -> set[str]:
        return {u for u, item in self.items.items()
                if item.media.day == self.day}

    def _cloud(self) -> Gtk.Widget | None:
        """The copies and the Cloud for the media of that day: what
        exists in one place only, what is on the server, what is left
        to send and how long it would take."""
        from . import end_of_day
        from .end_of_day_window import _duration
        window = self.window
        day = self._day_uuids()
        rows = []
        alone = day & set(getattr(self.dashboard, 'alone', set()))
        if alone:
            rows.append(('dialog-warning-symbolic', 'error', ngettext(
                '%d media of that day exists in one place only',
                '%d media of that day exist in one place only',
                len(alone)) % len(alone), _('Copy them now'),
                self.dashboard._open_copies))
        service = getattr(window.get_application(), 'cloud', None)
        settings = service.settings(window.project) \
            if service is not None else None
        destination = service.destination(settings.destination) \
            if settings is not None and settings.destination else None
        if destination is not None:
            sent = service.state(window.project).get('sent') or {}
            done = todo = 0
            for item in service.items(window.project, settings, None):
                if item.key.split(':')[0] not in day:
                    continue
                if same_signature(sent.get(item.key), item.signature):
                    done += item.size
                else:
                    todo += item.size

            def cloud() -> None:
                window.stack.set_visible_child_name('cloud')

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
                             _('%(time)s at the last speed seen (%(speed)s/s)')
                             % {'time': _duration(eta),
                                'speed': GLib.format_size(int(speed))}
                             if eta is not None else '',
                             cloud))
            elif not done:
                rows.append(('dialog-information-symbolic', 'dim-label',
                             _('Nothing of that day to send'), '', cloud))
        elif not alone:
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
        from . import end_of_day, facts
        window = self.window
        media = [item.media for item in self.items.values()]
        rows = []
        for task in self._undone_tasks():
            rows.append(('checkbox-symbolic', task.title or _('Untitled'),
                         lambda t=task: self.dashboard._open_dialog(
                             t, t.kind)))
        unsorted = end_of_day.sorting(media, self.day).unsorted
        if unsorted:
            rows.append(('view-grid-symbolic', ngettext(
                '%d photo not sorted', '%d photos not sorted', unsorted)
                % unsorted, self._light_table))
        done = {c.uuid for c in window.db.fact_checks(window.project.id)
                if c.state}
        todo = sum(1 for claim in facts.gather(window.db, window.project)
                   if claim.day == self.day and claim.key not in done)
        if todo:
            rows.append(('dialog-question-symbolic', ngettext(
                '%d fact to check', '%d facts to check', todo) % todo,
                self.dashboard.exports._facts))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self._title(_('Left from that day')))
        if not rows:
            line = Gtk.Box(spacing=8, margin_start=8)
            line.append(Gtk.Image(icon_name='object-select-symbolic',
                                  css_classes=['success']))
            line.append(Gtk.Label(label=_('Nothing'), xalign=0))
            box.append(line)
        for icon, text, action in rows:
            line = Gtk.Box(spacing=8)
            line.append(Gtk.Image(icon_name=icon, css_classes=['warning']))
            line.append(Gtk.Label(label=text, xalign=0, wrap=True,
                                  hexpand=True))
            line.append(Gtk.Image(icon_name='go-next-symbolic',
                                  css_classes=['dim-label']))
            button = Gtk.Button(child=line, css_classes=['flat',
                                                         'report-line'])
            button.connect('clicked', lambda _b, a=action: a())
            box.append(button)
        return box
