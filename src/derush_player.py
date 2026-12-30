# derush_player.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A video or a sound of Derush, seen to be sorted: its picture between
what was rejected and what was kept, its wave, the buttons with their
keys, the sentence heard, its category and its tags. All of it is kept
or rejected, or only passages of it; moving in it never plays it; a
marker is put where it is, and the sound of the recorder is placed under
that of the camera."""

from __future__ import annotations

import shutil
import tempfile
import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from . import rushes
from .checks_window import Player, who
from .db import AUDIO, VIDEO
from .derush_widgets import (BEGUN, MARKER, PASSAGE, TAG_KEYS, NamePopover,
                             Pile, SentenceRow, Strip, Words, WordsButton,
                             digit_of, with_key)
from .media import categories_for, category_label, duration_text
from .panel_widgets import small_picture
from .rushes import KEPT, LEFT, Marker, Shift
from .textutils import fold
from .widgets import clear_box, let_go, veil, wrap_box

BACK = 5.0                  # seconds, with J and L
A_MOMENT = 0.1              # seconds, one step in a sound
NEAR_MARKER = 0.5           # seconds: the marker that is here
SAME_MARKER = 0.2           # seconds: the same one, set twice
BESIDE = 24                 # between the picture and the piles
READING = 340, 256          # the width of all the text, in a small window


class ShotPage(Gtk.Box):
    """`window`: the Derush window, which keeps what is chosen."""

    __gtype_name__ = 'CarnetShotPage'

    def __init__(self, window, uuid: str):
        super().__init__(spacing=BESIDE, margin_start=BESIDE,
                         margin_end=BESIDE, margin_top=6, margin_bottom=22)
        self.window, self.uuid = window, uuid
        self.item = window.items[uuid]
        self.rush = window.rush(uuid)
        self.path = window.path_of(uuid)
        self.player: Player | None = None
        self.begun: float | None = None     # an I without its O
        self._closed = False
        self._playing_excerpt: Gtk.MediaFile | None = None
        self._folder = ''           # of the excerpts, removed at the end
        self._placing = False
        self.mate = window.mate_of(uuid)    # (media, offset) of the recorder
        sound = window.view.sound(uuid)
        self.length = self.media.duration or \
            (sound.duration if sound is not None else 0.0) or 0.01

        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self.rejected = Pile(window, LEFT, _('Rejected'))
        self.kept = Pile(window, KEPT, _('Kept'))
        top = Gtk.Box(spacing=BESIDE)
        for widget in (self.rejected, self._picture(), self.kept):
            top.append(widget)
        main.append(top)
        # As wide as the picture.
        self.under = under = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=12)
        self.strip = Strip(36, True, self.seek, self._trimmed,
                           removed=self._remove, named=self._rename)
        under.append(self.strip)
        under.append(self._buttons())
        main.append(under)
        main.append(self._speech())
        self.about = wrap_box(20, 8, halign=Gtk.Align.CENTER, align=0.5,
                              margin_top=10)
        main.append(self.about)
        self.append(main)
        self.aside = Adw.Bin(visible=False, hexpand=False)
        self.append(self.aside)
        self._place_words()
        self._show_strip()
        self.refresh()
        self.show_about()
        self._show_sync()
        self._at(self.rush.passages[0][0] if self.rush.passages else 0.0)
        if self.path is not None and not self._hidden():
            self._open()
        self._place()

    @property
    def media(self):
        return self.window.items[self.uuid].media

    # -- the picture ------------------------------------------------------

    def _hidden(self) -> bool:
        return self.media.veiled and self.uuid not in self.window.unveiled

    def _picture(self) -> Gtk.Widget:
        self.frame = Gtk.Overlay(hexpand=True, vexpand=True,
                                 css_classes=['derush-screen'],
                                 overflow=Gtk.Overflow.HIDDEN)
        self.still = small_picture(self.item, 96, 54)
        self.still.set_valign(Gtk.Align.FILL)
        if self.media.kind == VIDEO:
            self.frame.set_child(self.still)
        self.picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN, visible=False,
            css_classes=['media-preview', 'letterbox'])
        self.frame.add_overlay(self.picture)
        self.told = Gtk.Label(halign=Gtk.Align.START, valign=Gtk.Align.START,
                              margin_start=12, margin_top=12, visible=False,
                              css_classes=['derush-said'])
        self.clock = Gtk.Label(halign=Gtk.Align.END, valign=Gtk.Align.END,
                               margin_end=12, margin_bottom=12,
                               css_classes=['derush-said', 'numeric'])
        self.sync = Gtk.MenuButton(
            halign=Gtk.Align.START, valign=Gtk.Align.END, margin_start=12,
            margin_bottom=12, visible=False, focus_on_click=False,
            css_classes=['derush-sync'])
        for widget in (self.told, self.clock, self.sync):
            self.frame.add_overlay(widget)
        if self.path is None:
            self.frame.add_overlay(Gtk.Label(
                label=_('Not on this computer'), halign=Gtk.Align.CENTER,
                valign=Gtk.Align.CENTER, css_classes=['osd', 'derush-said']))
        elif self._hidden():
            show = Gtk.Button(label=_('Show it'), halign=Gtk.Align.CENTER,
                              valign=Gtk.Align.CENTER, css_classes=['pill'])
            show.connect('clicked', self._unveil)
            self.frame.add_overlay(show)
        # Of the shape of the picture: no bars around it.
        self.shape = Gtk.AspectFrame(
            child=self.frame, obey_child=False, hexpand=True, vexpand=True,
            ratio=self.window.shape(self.uuid)
            if self.media.kind == VIDEO else 16 / 9)
        return self.shape

    def _buttons(self) -> Gtk.Widget:
        """What can be done, with its key: to reject, to play and to mark,
        to keep."""
        def button(label: str, key: str, action, *classes: str
                   ) -> Gtk.Button:
            made = Gtk.Button(child=with_key(label, key),
                              focus_on_click=False,
                              valign=Gtk.Align.CENTER,
                              css_classes=['derush-act', *classes])
            made.connect('clicked', lambda _b: action())
            return made

        def turn(icon: str, key: str, by: int, tip: str) -> Gtk.Button:
            made = button('', key, lambda: self.window.turn(by), 'flat')
            made.get_child().prepend(Gtk.Image(icon_name=icon))
            made.set_tooltip_text(tip)
            made.set_sensitive(bool(self.window.beside(by, self.uuid)))
            return made

        self.play_button = Gtk.Button(
            icon_name='media-playback-start-symbolic', focus_on_click=False,
            tooltip_text=_('Play (Space)'), valign=Gtk.Align.CENTER,
            css_classes=['circular', 'derush-play'])
        self.play_button.connect('clicked', lambda _b: self.toggle())
        self.previous = turn('go-previous-symbolic', '↑', -1,
                             _('Previous, nothing decided (↑)'))
        self.following = turn('go-next-symbolic', '↓', 1,
                              _('Next, nothing decided (↓)'))
        self.marker_button = button(_('Marker'), 'M', self.mark, 'flat')
        self.undo_button = button(_('Undo'), 'Z', self.window.undo, 'flat')
        before = Gtk.Box(spacing=4, halign=Gtk.Align.END, hexpand=True)
        after = Gtk.Box(spacing=4, halign=Gtk.Align.START, hexpand=True)
        for box, widgets in (
                (before, (button(_('In'), 'I', lambda: self.set_end(False),
                                 'flat'),
                          button(_('Out'), 'O', lambda: self.set_end(True),
                                 'flat'), self.previous)),
                (after, (self.following, self.marker_button,
                         self.undo_button))):
            for widget in widgets:
                box.append(widget)
        before.prepend(Gtk.Box(hexpand=True))   # against the one that plays
        middle = Gtk.CenterBox(start_widget=before, end_widget=after,
                               center_widget=self.play_button, hexpand=True,
                               margin_start=12, margin_end=12)
        # The one that plays stays in the middle.
        line = Gtk.CenterBox(
            start_widget=button(_('Reject'), 'X',
                                lambda: self.window.settle(LEFT), 'pill'),
            center_widget=middle,
            end_widget=button(_('Keep'), 'P',
                              lambda: self.window.settle(KEPT), 'pill',
                              'suggested-action'))
        halves = self._halves = Gtk.SizeGroup()     # kept with the page
        halves.add_widget(before)
        halves.add_widget(after)
        return line

    def _unveil(self, button: Gtk.Button) -> None:
        self.window.unveiled.add(self.uuid)
        self.frame.remove_overlay(button)
        veil(self.still, False)
        self._open()

    def _open(self) -> None:
        self.player = Player(self.path, self._at, self._changed,
                             self.window.speed, self._show_picture)
        if self.media.kind == VIDEO:
            self.player.stream.connect(
                'invalidate-size', lambda _s: self._show_picture())

    def on_speed(self) -> None:
        """Opened again at the speed asked, where it is."""
        if self.player is None:
            return
        self._stop_excerpt()
        at, playing = self.position(), self.player.playing
        self.player.close()
        self._open()
        if playing:
            self.player.play(at)
        else:
            self._rest(at)

    def show_words(self) -> None:
        """What is said, once it was written or translated."""
        self._place_words()
        self.refresh()

    def _show_picture(self, stream=None) -> None:
        stream = stream or (self.player and (
            self.player.still or self.player.stream))
        if stream and stream.get_intrinsic_width() > 0:
            self.picture.set_paintable(stream)
            self.picture.set_visible(True)
            if stream.get_intrinsic_height() > 0:
                self.shape.set_ratio(stream.get_intrinsic_width()
                                     / stream.get_intrinsic_height())

    # -- playing ----------------------------------------------------------

    def _at(self, seconds: float) -> None:
        self.strip.set_position(seconds)
        player, at = self.player, duration_text(seconds)
        if player is not None and player.frame is not None:
            at = rushes.frame_text(player.frame, self._rate())
        elif player is not None and player.rests is not None:
            at = f'{duration_text(int(seconds + 1e-6))}' \
                f'.{int(seconds * 10 + 1e-6) % 10}'
        self.clock.set_label(f'{at} / {duration_text(self.length)}')
        self.words.follow(seconds)
        self._show_line()

    def _changed(self) -> None:
        self.play_button.set_icon_name(
            'media-playback-pause-symbolic' if self.player and
            self.player.playing else 'media-playback-start-symbolic')

    def position(self) -> float:
        return self.strip.position or 0.0

    def seek(self, seconds: float) -> None:
        """Moved there: only the space bar plays."""
        self._stop_excerpt()
        self._rest(max(0.0, min(seconds, self.length)))

    def _rest(self, seconds: float) -> None:
        if self.player is None:
            self._at(seconds)
        else:
            self.player.rest(seconds, self._rate()
                             if self.media.kind == VIDEO else 0.0,
                             self.length)

    def nudge(self, by: int) -> None:
        """One frame further or back, or a tenth of a second of a
        sound."""
        self._stop_excerpt()
        if self.player is not None and self.media.kind == VIDEO:
            self.player.step(by, self._rate(), self.position(), self.length)
        else:
            self.seek(self.position() + by * A_MOMENT)

    def toggle(self) -> None:
        self._stop_excerpt()
        if self.player is None:
            return
        if self.player.playing:
            self.player.pause()
        else:       # from the start, once it is at the end
            at = self.position()
            self.player.play(0.0 if at >= self.length - A_MOMENT or (
                self.player.rests is None and self.player.frame is None
                and self.player.stream.get_ended()) else at)

    # -- the sentences ----------------------------------------------------

    def _speech(self) -> Gtk.Widget:
        """The sentence heard, its translation under it: a click shows all
        the text. Always as high, for the buttons not to move."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.sentence = Gtk.Label(
            wrap=True, lines=2, ellipsize=Pango.EllipsizeMode.END,
            justify=Gtk.Justification.CENTER, css_classes=['title-3'])
        self.translated = Gtk.Label(
            wrap=True, lines=2, ellipsize=Pango.EllipsizeMode.END,
            justify=Gtk.Justification.CENTER, css_classes=['dim-label'])
        words.append(self.sentence)
        words.append(self.translated)
        self.line = Gtk.Button(
            child=words, focus_on_click=False, halign=Gtk.Align.CENTER,
            tooltip_text=_('All the text (W)'),
            css_classes=['flat', 'derush-line'])
        self.line.connect('clicked', lambda _b: self.window.read(True))
        self.words_button = WordsButton(self.window)
        self.words_button.set_halign(Gtk.Align.CENTER)
        box.append(self.line)
        box.append(self.words_button)
        return Gtk.CenterBox(orientation=Gtk.Orientation.VERTICAL,
                             center_widget=box, height_request=96,
                             margin_top=12)

    def _place_words(self) -> None:
        """All the text: in place of the picture of a sound, else beside
        when it is asked."""
        self.words = Words(self.window.said(self.uuid), self.seek)
        self.rows = self.words.rows
        self.aside.set_child(None)
        if self.media.kind == AUDIO:
            self.frame.set_child(self.words if self.rows else Gtk.Image(
                icon_name='audio-input-microphone-symbolic', pixel_size=64,
                css_classes=['dim-label']))
        else:
            self.aside.set_child(self.words)
        self.words_button.offer(self.uuid)
        self.show_reading()

    def show_reading(self) -> None:
        aside = bool(self.rows) and self.media.kind == VIDEO
        self.aside.set_visible(aside and self.window.reading)
        self.line.set_visible(aside and not self.window.reading)
        # In a small window, the text takes the room of the piles.
        tight = self.window.tight and self.aside.get_visible()
        for pile in (self.rejected, self.kept):
            pile.set_visible(not tight)
        self.aside.set_size_request(READING[self.window.tight], -1)
        room = 0 if self.window.tight else Pile.WIDTH + BESIDE
        self.under.set_margin_start(room)
        self.under.set_margin_end(room)
        self.show_undo()
        self._show_line()

    def _show_line(self) -> None:
        if not self.line.get_visible():
            return
        row = self._current or self.rows[0]
        self.sentence.set_label(row.text)
        self.translated.set_label(row.other)
        self.translated.set_visible(bool(row.other))
        (self.line.add_css_class if self._current is not None
         and rushes.holds(self.rush.passages, row.start, row.end)
         else self.line.remove_css_class)('kept')

    @property
    def _current(self) -> SentenceRow | None:
        return self.words.current

    def _step(self, by: int) -> None:
        """The next or the previous sentence."""
        now = self.position()
        index = self.rows.index(self._current) if self._current else next(
            (i for i, r in enumerate(self.rows) if r.start > now),
            len(self.rows)) - (by > 0)
        if 0 <= index + by < len(self.rows):
            self.words.select(self.rows[index + by])
            self.seek(self.rows[index + by].start)

    def refresh(self) -> None:
        """What is chosen, as it is now."""
        rush = self.rush
        names = self.window.marker_names()
        self.strip.show_choice(rush.passages, rush.markers, names,
                               self.begun)
        self.words.show_choice(rush.passages)
        for row in self.rows:
            clear_box(row.flags)
        for marker in rush.markers if self.rows else ():
            row = next((r for r in self.rows if marker.at < r.end),
                       self.rows[-1])
            flag = Gtk.Button(
                label=marker.name or duration_text(marker.at),
                valign=Gtk.Align.CENTER, tooltip_text=_('Rename or remove'),
                focus_on_click=False, css_classes=[
                    'derush-flag', rushes.colour_of(marker.name, names)])
            flag.connect('clicked', lambda button, m=marker:
                         self._ask_name(m, False, button))
            row.flags.append(flag)
        for row in self.rows:
            row.flags.set_visible(row.flags.get_first_child() is not None)
        state = self.window.state(self.uuid)
        self.told.set_label(_('Kept') if state == KEPT else _('Rejected'))
        (self.told.add_css_class if state == KEPT
         else self.told.remove_css_class)('kept')
        self.told.set_visible(bool(state))
        self.show_undo()
        self._show_line()

    def show_undo(self) -> None:
        self.undo_button.set_visible(
            self.window.can_undo and self.rejected.get_visible())

    def show_piles(self) -> None:
        for button, by in ((self.previous, -1), (self.following, 1)):
            button.set_sensitive(bool(self.window.beside(by)))
        self.rejected.refresh()
        self.kept.refresh()

    # -- its category and its tags ----------------------------------------

    def categories(self) -> list[str]:
        found = categories_for([self.media.kind])
        now = self.media.category
        return found + [now] if now and now not in found else found

    def show_about(self) -> None:
        """Its category, then the tags of the reportage: those with a key,
        and the others it has."""
        clear_box(self.about)
        media = self.media
        self.category = Gtk.MenuButton(
            child=with_key(category_label(media.category) if media.category
                           else _('Category'), 'C'),
            focus_on_click=False, direction=Gtk.ArrowType.UP,
            css_classes=['flat', 'derush-tag', *(
                ['on'] if media.category else [])])
        self.category.set_create_popup_func(
            lambda button: button.set_popover(self._categories()))
        self.about.append(self.category)
        self.about.append(Gtk.Separator(
            orientation=Gtk.Orientation.VERTICAL, margin_top=8,
            margin_bottom=8))
        mine = {fold(tag) for tag in media.tags}
        for index, tag in enumerate(self.window.known_tags()):
            on = fold(tag) in mine
            if index >= TAG_KEYS and not on:
                continue
            button = Gtk.Button(
                child=with_key(tag, str(index + 1) if index < TAG_KEYS
                               else '', first=True),
                focus_on_click=False, css_classes=[
                    'flat', 'derush-tag', *(['on'] if on else [])])
            button.connect('clicked', lambda _b, t=tag:
                           self.window.set_tag(self.uuid, t))
            self.about.append(button)
        self.more_tags = Gtk.Button(
            icon_name='list-add-symbolic', tooltip_text=_('Another tag (T)'),
            focus_on_click=False, css_classes=['flat', 'derush-tag'])
        self.more_tags.connect('clicked', lambda _b: self.ask_tag())
        self.about.append(self.more_tags)

    def _categories(self) -> Gtk.Popover:
        """Each with a key: C, then it."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        popover = Gtk.Popover(child=box)
        for index, name in enumerate(self.categories()):
            line = Gtk.Box(spacing=12)
            line.append(Gtk.Label(
                label=str((index + 1) % 10) if index < 10 else '',
                width_chars=2, css_classes=['dim-label', 'numeric']))
            line.append(Gtk.Label(label=category_label(name), xalign=0,
                                  hexpand=True))
            if name == self.media.category:
                line.append(Gtk.Image(icon_name='object-select-symbolic'))
            button = Gtk.Button(child=line, css_classes=[
                'flat', 'derush-choice'])
            button.connect('clicked', lambda _b, n=name: self._choose_as(n))
            box.append(button)
        # Open, it has the keys, not the window.
        key = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        key.connect('key-pressed', lambda _c, keyval, code, _state:
                    self.on_choosing(keyval, code))
        popover.add_controller(key)
        return popover

    def _choose_as(self, category: str) -> None:
        self.category.popdown()
        self.window.set_category(self.uuid, category)

    @property
    def choosing(self) -> bool:
        """Whether the categories are open: the keys are theirs."""
        return self.category.get_active()

    def on_choosing(self, keyval: int, code: int) -> bool:
        digit, names = digit_of(keyval, code), self.categories()
        if digit is not None:
            index = (digit or 10) - 1
            if index < len(names):
                self._choose_as(names[index])
        elif Gdk.keyval_to_lower(keyval) in (Gdk.KEY_c, Gdk.KEY_Escape):
            self.category.popdown()
        else:
            return Gdk.EVENT_PROPAGATE      # the arrows, Enter
        return Gdk.EVENT_STOP

    def ask_tag(self) -> None:
        known = self.window.known_tags()
        mine = {fold(tag) for tag in self.media.tags}
        NamePopover(self.more_tags, _('Tag'), [
            (tag, 'derush-chip') for tag in known if fold(tag) not in mine],
            lambda tag: self.window.set_tag(self.uuid, tag)).popup()

    # -- keeping ----------------------------------------------------------

    def _choose(self, passages: list[tuple[float, float]]) -> None:
        self.window.remember(self.uuid)
        self.window.choose(self.uuid, passages)
        self.refresh()

    def keep_sentence(self) -> None:
        """This one, then the next; no longer kept if it was."""
        row = self._current
        if row is None:
            return
        if rushes.holds(self.rush.passages, row.start, row.end):
            self._choose(rushes.drop(self.rush.passages, row.start,
                                     row.end))
            return
        self._choose(rushes.keep(self.rush.passages, row.start, row.end))
        self._step(1)

    def finish(self) -> None:
        """Kept: a passage that has only begun goes to the end."""
        if self.begun is not None:
            begun, self.begun = self.begun, None
            self._choose(rushes.keep(self.rush.passages, begun,
                                     self.length))

    def set_end(self, last: bool) -> None:
        """I and O: a passage from here, then to here, as many times as
        wanted."""
        now = self.position()
        if self.media.kind == VIDEO:
            now = min(rushes.on_frame(now, self._rate(), last), self.length)
        passages, self.begun = rushes.set_end(
            self.rush.passages, self.begun, now, last)
        self._choose(passages)

    def _trimmed(self, index: int, start: float, end: float) -> None:
        """An end was drawn: on a frame of a video, which is then seen."""
        before, rate = self.rush.passages[index], self._rate()
        first = abs(start - before[0]) > abs(end - before[1])
        if self.media.kind == VIDEO:
            if first:
                start = round(start * rate) / rate
            else:
                end = min(round(end * rate) / rate, self.length)
        self._choose(rushes.replaced(self.rush.passages, index, start, end))
        self.seek(start if first else end - (
            1 / rate if self.media.kind == VIDEO else 0.0))

    def take_away(self) -> None:
        """The passage begun, or the marker or the passage that is here."""
        now, markers = self.position(), self.rush.markers
        near = min(range(len(markers)), default=-1,
                   key=lambda i: abs(markers[i].at - now))
        index = rushes.here(self.rush.passages, now)
        if self.begun is not None:
            self._remove(BEGUN, 0)
        elif near >= 0 and abs(markers[near].at - now) <= NEAR_MARKER:
            self._remove(MARKER, near)
        elif index >= 0:
            self._remove(PASSAGE, index)

    def _remove(self, what: str, index: int) -> None:
        """Something of the strip; it comes back when it is undone."""
        if what == BEGUN:
            self.begun = None
            self.refresh()
        elif what == MARKER:
            self.window.remember(self.uuid)
            del self.rush.markers[index]
            self._marked()
        else:
            self._choose([p for i, p in enumerate(self.rush.passages)
                          if i != index])

    # -- the markers ------------------------------------------------------

    def _marked(self) -> None:
        self.window.save(self.uuid)
        self.refresh()

    def mark(self) -> None:
        self._stop_excerpt()
        resume = self.player is not None and self.player.playing
        if resume:
            self.player.pause()
        self._ask_name(Marker(self.position()), True, self.marker_button,
                       resume=resume)

    def _rename(self, index: int, place: Gdk.Rectangle) -> None:
        self._ask_name(self.rush.markers[index], False, self.strip, place)

    def _ask_name(self, marker: Marker, new: bool, over: Gtk.Widget,
                  place: Gdk.Rectangle | None = None,
                  resume: bool = False) -> None:
        def settle(name: str) -> None:
            self.window.remember(self.uuid)
            marker.name = ' '.join(name.split())[:200]
            if new:
                self.rush.markers = sorted(
                    [m for m in self.rush.markers if m.name != marker.name
                     or abs(m.at - marker.at) >= SAME_MARKER] + [marker],
                    key=lambda m: m.at)
            self._marked()

        def closed() -> None:
            if resume and self.player is not None and not self._closed:
                self.player.play()

        known = self.window.marker_names()
        if over is not self.strip and not new:
            # The flag of the sentence is drawn again meanwhile.
            found, area = over.compute_bounds(self)
            if found:
                place = Gdk.Rectangle()
                place.x, place.y = int(area.get_x()), int(area.get_y())
                place.width = int(area.get_width())
                place.height = int(area.get_height())
            over = self
        NamePopover(over, _('Marker'), [
            (name, f'derush-flag {rushes.colour_of(name, known)}')
            for name in known], settle, marker.name, place, closed,
            None if new else lambda: self._remove(
                MARKER, self.rush.markers.index(marker))).popup()

    # -- the recorder -----------------------------------------------------

    def _shift(self) -> Shift | None:
        if self.mate is None:
            return None
        media, offset = self.mate
        return self.rush.shifts.get(media.uuid) or Shift(offset)

    def _rate(self) -> float:
        return self.window.rate_of(self.uuid)

    def _show_strip(self) -> None:
        db = self.window.db
        lanes = [(db.levels(self.uuid), 0.0)]
        if self.mate is not None:
            lanes.append((db.levels(self.mate[0].uuid),
                          self._shift().offset))
        self.strip.show_media(self.length, lanes)

    def _place(self) -> None:
        """Find the place of the recorder to the millisecond, once."""
        if self.mate is None or self.path is None:
            return
        media, offset = self.mate
        other = self.window.path_of(media.uuid)
        if media.uuid in self.rush.shifts or other is None:
            return
        self._placing = True
        self._show_sync()

        def work() -> None:
            found = rushes.align(self.path, other, offset, self.length,
                                 media.duration or 0.0)
            GLib.idle_add(self._placed, media.uuid, found)
        threading.Thread(target=work, daemon=True).start()

    def _placed(self, uuid: str, found: Shift | None) -> bool:
        self._placing = False
        if found is not None and uuid not in self.rush.shifts:
            self.rush.shifts[uuid] = found
            self.window.save(self.uuid)
        if not self._closed:
            self._show_strip()
            self._show_sync()
        return GLib.SOURCE_REMOVE

    def _show_sync(self) -> None:
        self.sync.set_visible(self.mate is not None)
        if self.mate is None:
            return
        media, _offset = self.mate
        shift = self._shift()
        adrift = rushes.frames_adrift(shift, self.length, self._rate())
        if self._placing:
            icon, text, style = 'view-refresh-symbolic', \
                _('Placing the recorder…'), 'dim-label'
        elif not shift.sure:
            icon, text, style = 'dialog-warning-symbolic', \
                _('Check by eye'), 'warning'
        elif adrift:
            icon, text, style = 'object-select-symbolic', ngettext(
                'In sync, %d frame of drift corrected',
                'In sync, %d frames of drift corrected',
                adrift) % adrift, 'success'
        else:
            icon, text, style = 'object-select-symbolic', _('In sync'), \
                'success'
        told = Gtk.Box(spacing=6, css_classes=[style])
        told.append(Gtk.Image(icon_name=icon))
        told.append(Gtk.Label(label=text))
        self.sync.set_child(told)
        self.sync.set_tooltip_text(Path(media.rel_path).name)
        here = not self._placing and self.path is not None and \
            self.window.path_of(media.uuid) is not None
        self.sync.set_sensitive(here)
        if not here:
            return
        box = Gtk.Box(spacing=8)
        if self.media.kind == VIDEO:
            hear = Gtk.Button(label=_('Check'), focus_on_click=False,
                              tooltip_text=_('Hear the recorder on the '
                                             'picture'))
            hear.connect('clicked', lambda _b: self._hear())
            box.append(hear)
        nudge = Gtk.Box(css_classes=['linked'])
        for label, by, tip in (('−1', -1, _('Recorder one frame earlier')),
                               ('+1', 1, _('Recorder one frame later'))):
            button = Gtk.Button(label=label, tooltip_text=tip,
                                focus_on_click=False)
            button.connect('clicked', lambda _b, n=by: self._nudge(n))
            nudge.append(button)
        box.append(nudge)
        if self.sync.get_popover() is None:
            self.sync.set_popover(Gtk.Popover(
                position=Gtk.PositionType.TOP))
        self.sync.get_popover().set_child(box)

    def _nudge(self, frames: int) -> None:
        shift = self._shift()
        self.rush.shifts[self.mate[0].uuid] = Shift(
            shift.offset + frames / self._rate(), shift.drift, True)
        self.window.save(self.uuid)
        self._show_strip()
        self._show_sync()
        if self.media.kind == VIDEO:
            self._hear()

    def _hear(self) -> None:
        """A few seconds of the picture with the sound of the recorder."""
        if self.player is None:
            return
        self.player.pause()
        self._stop_excerpt()
        if not self._folder:
            self._folder = tempfile.mkdtemp(prefix='carnet-')
        at, shift = self.position(), self._shift()
        at = max(0.0, min(max(at, shift.offset + 0.1),
                          self.length - rushes.EXCERPT))
        self._heard = getattr(self, '_heard', 0) + 1
        number, target = self._heard, Path(
            self._folder) / f'{self._heard}.mkv'
        other = self.window.path_of(self.mate[0].uuid)

        def work() -> None:
            made = rushes.excerpt(self.path, other, at, shift, target)
            GLib.idle_add(ready, made)

        def ready(made: bool) -> bool:
            if self._closed or number != self._heard:
                target.unlink(missing_ok=True)
            elif not made:
                self.window.toast(_('Nothing to hear here'))
            else:
                self._play_excerpt(target, at)
            return GLib.SOURCE_REMOVE
        threading.Thread(target=work, daemon=True).start()

    def _play_excerpt(self, path: Path, at: float) -> None:
        stream = self._playing_excerpt = Gtk.MediaFile.new_for_filename(
            str(path))
        stream.connect('invalidate-size',
                       lambda s: self._show_picture(s)
                       if s is self._playing_excerpt else None)
        stream.connect('notify::timestamp', lambda s, _p:
                       self._at(at + s.get_timestamp() / 1e6)
                       if s is self._playing_excerpt else None)
        stream.connect('notify::ended', lambda s, _p: GLib.idle_add(
            self._stop_excerpt) if s.get_ended() else None)
        stream.play()

    def _stop_excerpt(self) -> bool:
        stream, self._playing_excerpt = self._playing_excerpt, None
        if stream is not None:
            let_go(stream)
            self._show_picture()
        return GLib.SOURCE_REMOVE

    # -- the keys ---------------------------------------------------------

    def on_key(self, keyval: int, shift: bool = False) -> bool:
        def move(way: int) -> None:
            if shift:
                self.seek(self.position() + way)
            else:
                self.nudge(way)

        def turn(way: int) -> None:
            if shift:
                self._step(way)
            else:
                self.window.turn(way)
        actions = {
            Gdk.KEY_space: self.toggle, Gdk.KEY_k: self.toggle,
            Gdk.KEY_Right: lambda: move(1),
            Gdk.KEY_Left: lambda: move(-1),
            Gdk.KEY_p: lambda: self.window.settle(KEPT),
            Gdk.KEY_x: lambda: self.window.settle(LEFT),
            Gdk.KEY_Return: self.keep_sentence,
            Gdk.KEY_KP_Enter: self.keep_sentence,
            Gdk.KEY_Down: lambda: turn(1), Gdk.KEY_Up: lambda: turn(-1),
            Gdk.KEY_Page_Down: lambda: self.window.turn(1),
            Gdk.KEY_Page_Up: lambda: self.window.turn(-1),
            Gdk.KEY_c: self.category.popup, Gdk.KEY_t: self.ask_tag,
            Gdk.KEY_m: self.mark,
            Gdk.KEY_BackSpace: self.take_away,
            Gdk.KEY_Delete: self.take_away,
            Gdk.KEY_i: lambda: self.set_end(False),
            Gdk.KEY_o: lambda: self.set_end(True),
            Gdk.KEY_j: lambda: self.seek(self.position() - BACK),
            Gdk.KEY_l: lambda: self.seek(self.position() + BACK)}
        action = actions.get(Gdk.keyval_to_lower(keyval))
        if action is None:
            return Gdk.EVENT_PROPAGATE
        action()
        return Gdk.EVENT_STOP

    def close(self) -> None:
        self._closed = True
        self._stop_excerpt()
        self.picture.set_paintable(None)
        if self.player is not None:
            self.player.close()
            self.player = None
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)

    @property
    def subtitle(self) -> str:
        """Who, else its file; when and where."""
        names = self.window.page.protected_names(self.media)
        return ' · '.join(filter(None, (
            _('Anonymous') if names else who(self.window.page, self.media),
            self.media.captured_at[11:16], self.media.place)))
