# derush_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Derush: the videos and sounds of a day on one page, by moment, to keep
or leave each shot in the evening; an interview opens in a player of its
own (see `derush_player`). At the end of the reportage, all that was
kept goes to DaVinci Resolve Studio (see `resolve_rushes`)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from . import derush_send, rushes, speed_stream, story
from .checks_window import Player, who
from .dates import day_label
from .db import AUDIO, VIDEO, Media, MediaRush, Story
from .derush_player import FRAME_KEYS, InterviewPage, frame_buttons
from .derush_story import StoryPage
from .derush_widgets import BEGUN, PASSAGE, Strip, Words
from .media import duration_text
from .media_panel import is_upright
from .panel_widgets import small_picture
from .rushes import KEPT, LEFT, Moment, Rush, Said, Shift
from .sound_service import Overview
from .textutils import fold
from .widgets import clear_box, confirm, follow, wrap_box

SMALL = (142, 84)
# The shot played, by the width of the window, and what is beside it.
LARGE = ((1300, 640, 360, 320), (1000, 480, 270, 280), (0, 320, 180, 130))
UPRIGHT = (72, 84)
# One filmed upright: (its room, its height), by the height of the others.
UPRIGHT_LARGE = {360: (330, 360), 270: (330, 320), 180: (320, 250)}
LEAST = 760
SOON = 180                  # ms before a shot plays: none is opened when
#                             one only goes past it


class ShotCard(Gtk.Box):
    """A shot or a sound: small, or played where it is once chosen."""

    __gtype_name__ = 'CarnetShotCard'

    def __init__(self, window: DerushWindow, uuid: str):
        super().__init__(valign=Gtk.Align.CENTER,
                         css_classes=['derush-shot'])
        self.window, self.uuid = window, uuid
        self.item = window.items[uuid]
        self.media = self.item.media
        self.player: Player | None = None
        self.strip: Strip | None = None
        self.words: Words | None = None
        self._begun: float | None = None    # an I without its O
        self.large = False
        self.fits = LARGE[0]
        self._soon = 0
        window.page.loader.request(self.item)
        self.show_small()

    @property
    def length(self) -> float:
        return self.media.duration or 0.01

    def _mark(self) -> None:
        state = self.window.state(self.uuid)
        for name in (KEPT, LEFT):
            (self.add_css_class if state == name
             else self.remove_css_class)(name)

    def _wave(self, height: int, **told) -> Strip:
        strip = Strip(height, **told)
        strip.set_hexpand(False)        # the card is as wide as asked
        strip.show_media(self.length,
                         [(self.window.db.levels(self.uuid), 0.0)])
        strip.show_choice(self.window.rush(self.uuid).passages)
        return strip

    def show_small(self) -> None:
        self.stop()
        self.large = False
        self.remove_css_class('large')
        self.set_hexpand(False)
        self.set_halign(Gtk.Align.FILL)
        clear_box(self)
        upright = self.window.upright(self.uuid)
        width, height = UPRIGHT if upright else SMALL
        if self.media.kind == AUDIO:
            strip = self._wave(height - 24)
            strip.set_size_request(width * 2, -1)
            strip.set_valign(Gtk.Align.CENTER)
            shown = Gtk.Box(css_classes=['derush-sound'],
                            height_request=height)
            shown.append(strip)
        else:
            shown = small_picture(self.item, width, height)
        frame = Gtk.Overlay(child=shown)
        state = self.window.state(self.uuid)
        if state == KEPT:
            frame.add_overlay(Gtk.Image(
                icon_name='object-select-symbolic', halign=Gtk.Align.START,
                valign=Gtk.Align.START, margin_start=5, margin_top=5,
                css_classes=['derush-kept']))
        rush = self.window.rush(self.uuid)
        length = sum(b - a for a, b in rush.passages) or self.length
        if len(rush.passages) > 1:
            frame.add_overlay(Gtk.Label(
                label=str(len(rush.passages)), halign=Gtk.Align.END,
                valign=Gtk.Align.START, margin_end=5, margin_top=5,
                css_classes=['derush-number']))
        if self.media.kind == VIDEO and not upright:    # no room
            frame.add_overlay(Gtk.Image(
                icon_name='media-playback-start-symbolic', pixel_size=12,
                halign=Gtk.Align.START, valign=Gtk.Align.END,
                margin_start=5, margin_bottom=5,
                css_classes=['derush-time']))
        frame.add_overlay(Gtk.Label(
            label=duration_text(length), halign=Gtk.Align.END,
            valign=Gtk.Align.END, margin_end=5, margin_bottom=5,
            css_classes=['derush-time', 'numeric']))
        button = Gtk.Button(
            child=frame, css_classes=['flat', 'check-picture'],
            focus_on_click=False,
            tooltip_text=Path(self.media.rel_path).name)
        button.connect('clicked', lambda _b: self.window.choose(self.uuid))
        self.append(button)
        self._mark()

    def show_large(self) -> None:
        """Seen here, to be cut, kept or left."""
        self.large = True
        self.add_css_class('large')
        clear_box(self)
        _least, width, height, beside = self.fits = self.window.sizes()
        upright = self.window.upright(self.uuid)
        if upright:
            width, height = UPRIGHT_LARGE[height]
        seen = round(height * self.window.shape(self.uuid)) if upright \
            else width
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.append(left)
        self.frame = Gtk.Overlay(css_classes=['derush-screen'],
                                 overflow=Gtk.Overflow.HIDDEN)
        self.picture = None
        path = self.window.path_of(self.uuid)
        if self.media.kind == VIDEO:
            self.frame.set_child(small_picture(self.item, seen, height,
                                               upright))
            if upright:         # no wider than it, whatever is under it
                self.frame.set_halign(Gtk.Align.CENTER)
            self.picture = Gtk.Picture(
                content_fit=Gtk.ContentFit.CONTAIN, visible=False,
                can_target=False, css_classes=['media-preview', 'letterbox'])
            self.frame.add_overlay(self.picture)
        left.append(self.frame)
        self.strip = self._wave(40 if self.media.kind == VIDEO else 90,
                                seek=self.seek, trimmed=self._trimmed,
                                whole=True, removed=self._remove)
        self.strip.set_size_request(width, -1)
        left.append(self.strip)
        line = Gtk.Box(spacing=6, margin_top=10, margin_bottom=10,
                       margin_start=8, margin_end=8)
        leave = Gtk.Button(label=_('Leave'), focus_on_click=False,
                           tooltip_text='←')
        leave.connect('clicked', lambda _b: self.window.decide(LEFT))
        self.said = Gtk.Label(hexpand=True, width_chars=5, css_classes=[
            'caption', 'dim-label', 'numeric'],
            ellipsize=Pango.EllipsizeMode.START)
        whole = Gtk.Button(icon_name='view-fullscreen-symbolic',
                           tooltip_text=_('Open large (double-click)'),
                           css_classes=['flat'], focus_on_click=False)
        whole.connect('clicked', lambda _b: self.window.enlarge(self.uuid))
        self.keep = Gtk.Button(focus_on_click=False, tooltip_text='→',
                               css_classes=['derush-keep'])
        self.keep.connect('clicked', lambda _b: self.window.decide(KEPT))
        line.append(leave)
        for key, tip, last in (('I', _('A passage starts here (I)'), False),
                               ('O', _('It ends here (O)'), True)):
            button = Gtk.Button(label=key, tooltip_text=tip,
                                focus_on_click=False)
            button.connect('clicked', lambda _b, end=last: self.set_end(end))
            line.append(button)
        if self.media.kind == VIDEO and self.fits is not LARGE[-1] and \
                not upright:            # no room
            line.append(frame_buttons(self.nudge))
        line.append(self.said)
        line.append(whole)
        line.append(self.keep)
        left.append(line)
        self.beside = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=6,
            width_request=beside, margin_top=10, margin_bottom=10,
            margin_start=8, margin_end=4)
        self.listed = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=2)
        self.beside.append(self.listed)
        said = self.window.said(self.uuid)
        self.words = Words(said, self.seek) if said else None
        if self.words is not None:
            self.beside.append(self.words)
        self.append(self.beside)
        self._mark()
        self._show_choice()
        if path is None:
            self.said.set_label(_('Not on this computer'))
        elif self.media.veiled and self.uuid not in self.window.unveiled:
            show = Gtk.Button(label=_('Show it'), halign=Gtk.Align.CENTER,
                              valign=Gtk.Align.CENTER, css_classes=['pill'])
            show.connect('clicked', lambda _b: (
                self.window.unveiled.add(self.uuid), self.show_large()))
            self.frame.add_overlay(show)
        else:
            self._soon = GLib.timeout_add(SOON, self._play_soon, path)

    def _play_soon(self, path: Path, at: float | None = None) -> bool:
        self._soon = 0
        self.player = Player(path, self._at, lambda: None,
                             self.window.speed, self._show_picture)
        if self.picture is not None:
            self.player.stream.connect(
                'invalidate-size', lambda _s: self._show_picture())
        passages = self.window.rush(self.uuid).passages
        self.player.play(at if at is not None
                         else passages[0][0] if passages else 0.0)
        return GLib.SOURCE_REMOVE

    def on_speed(self) -> None:
        """Opened again at the speed asked, where it is."""
        if self.player is None:
            return
        at, playing = self.strip.position or 0.0, self.player.playing
        self.player.close()
        self._play_soon(self.window.path_of(self.uuid), at)
        if not playing:
            self.player.pause()
            self.player.ready(at)

    def show_words(self) -> None:
        """What is said, once it was translated."""
        said = self.window.said(self.uuid)
        if self.words is not None:
            self.beside.remove(self.words)
        self.words = Words(said, self.seek) if said else None
        if self.words is not None:
            self.beside.append(self.words)
        self._show_choice()

    def _show_picture(self) -> None:
        seen = self.player and (self.player.still or self.player.stream)
        if seen and self.picture is not None and \
                seen.get_intrinsic_width() > 0:
            self.picture.set_paintable(seen)
            self.picture.set_visible(True)

    def _show_choice(self) -> None:
        """The passages: on the strip, in a list, in the text."""
        passages = self.window.rush(self.uuid).passages
        self.strip.show_choice(passages, begun=self._begun)
        if self.words is not None:
            self.words.show_choice(passages)
        clear_box(self.listed)
        for index, (start, end) in enumerate(passages):
            line = Gtk.Box(spacing=8)
            line.append(Gtk.Label(label=str(index + 1),
                                  valign=Gtk.Align.CENTER,
                                  css_classes=['derush-number']))
            times = Gtk.Button(
                label=f'{duration_text(start)} – {duration_text(end)}',
                css_classes=['flat', 'numeric'], hexpand=True,
                focus_on_click=False, tooltip_text=_('Play it'))
            times.get_child().set_xalign(0)
            times.connect('clicked', lambda _b, at=start: self.seek(at))
            line.append(times)
            remove = Gtk.Button(icon_name='window-close-symbolic',
                                css_classes=['flat', 'circular'],
                                valign=Gtk.Align.CENTER,
                                focus_on_click=False,
                                tooltip_text=_('Remove'))
            remove.connect('clicked', lambda _b, i=index:
                           self._remove(PASSAGE, i))
            line.append(remove)
            self.listed.append(line)
        self.beside.set_visible(bool(passages) or self.words is not None)
        # Without a text, an upright one takes no more than it needs.
        short = self.words is None and self.window.upright(self.uuid)
        self.set_halign(Gtk.Align.START if short else Gtk.Align.FILL)
        self.set_hexpand(not short)
        kept = sum(b - a for a, b in passages)
        self.keep.set_label(_('Keep %s') % duration_text(kept)
                            if kept else _('Keep'))

    def _at(self, seconds: float) -> None:
        if self.strip is None:
            return
        self.strip.set_position(seconds)
        frame = self.player.frame if self.player is not None else None
        self.said.set_label(
            duration_text(seconds) if frame is None else
            rushes.frame_text(frame, self.window.rate_of(self.uuid)))
        if self.words is not None:
            self.words.follow(seconds)
        passages = self.window.rush(self.uuid).passages
        if passages and self._begun is None and self.player and \
                seconds >= passages[-1][1] and self.player.playing and \
                not self._past:
            self._past = True
            self.player.pause()

    _past = False

    def seek(self, seconds: float) -> None:
        passages = self.window.rush(self.uuid).passages
        self._past = bool(passages) and seconds >= passages[-1][1]
        if self.strip is not None:      # I and O are there at once
            self.strip.set_position(max(0.0, min(seconds, self.length)))
        if self.player is not None:
            self.player.play(seconds)

    def toggle(self) -> None:
        if self.player is None:
            return
        if self.player.playing:
            self.player.pause()
        elif self._past or self.player.stream.get_ended():
            passages = self.window.rush(self.uuid).passages
            self.seek(passages[0][0] if passages else 0.0)
        else:
            self.player.play()

    def nudge(self, by: int) -> None:
        """Stopped, one frame further or back."""
        if self.player is not None and self.media.kind == VIDEO:
            self.player.step(by, self.window.rate_of(self.uuid),
                             self.strip.position or 0.0, self.length)

    def _choose(self, passages: list[tuple[float, float]]) -> None:
        self.window.rush(self.uuid).passages = passages
        self.window.save(self.uuid)
        self._show_choice()
        # Past the last one, what was chosen here does not stop it.
        # The last frame of a passage is in it.
        self._past = bool(passages) and (self.strip.position or 0.0) + \
            1.5 / self.window.rate_of(self.uuid) >= passages[-1][1]

    def _trimmed(self, index: int, start: float, end: float) -> None:
        passages = self.window.rush(self.uuid).passages
        whole = len(passages) < 2 and start <= 0.05 and \
            end >= self.length - 0.05
        self._choose([] if whole else rushes.replaced(
            passages, index, start, end))

    def _remove(self, what: str, index: int) -> None:
        """The passage begun, or one that can come back."""
        if what == BEGUN:
            self._begun = None
            self._show_choice()
            return
        passages = self.window.rush(self.uuid).passages
        one = passages[index]
        self._choose([p for p in passages if p != one])
        self.window.toast(_('Passage removed'), lambda: self._again(one))

    def _again(self, one: tuple[float, float]) -> None:
        rush = self.window.rush(self.uuid)
        passages = rushes.keep(rush.passages, *one)
        if self.strip is not None:
            self._choose(passages)
            return
        rush.passages = passages        # it is small again
        self.window.save(self.uuid)
        self.show_small()

    def set_end(self, last: bool) -> None:
        """I and O: a passage starts, or ends, here."""
        now = self.strip.position if self.strip is not None else None
        if now is None:
            return
        if self.media.kind == VIDEO:
            now = min(rushes.on_frame(now, self.window.rate_of(self.uuid),
                                      last), self.length)
        passages, self._begun = rushes.set_end(
            self.window.rush(self.uuid).passages, self._begun, now, last)
        self._choose(passages)

    def take_away(self) -> None:
        """The passage begun, or the one that is here."""
        if self.strip is None:
            return
        index = rushes.here(self.window.rush(self.uuid).passages,
                            self.strip.position or 0.0)
        if self._begun is not None:
            self._remove(BEGUN, 0)
        elif index >= 0:
            self._remove(PASSAGE, index)

    def finish(self) -> None:
        """Kept: a passage that has only begun goes to the end."""
        if self._begun is not None:
            begun, self._begun = self._begun, None
            self._choose(rushes.keep(self.window.rush(self.uuid).passages,
                                     begun, self.length))

    def stop(self) -> None:
        if self._soon:
            GLib.source_remove(self._soon)
            self._soon = 0
        self._past = False
        if self.large and self.picture is not None:
            self.picture.set_paintable(None)
        if self.player is not None:
            self.player.close()
            self.player = None
        self.strip = self.words = None
        self._begun = None


class InterviewCard(Gtk.Button):
    """An interview on the page of the day: a click opens it."""

    __gtype_name__ = 'CarnetInterviewCard'

    def __init__(self, window: DerushWindow, uuid: str):
        super().__init__(hexpand=True, focus_on_click=False,
                         css_classes=['flat', 'derush-interview'])
        self.uuid = uuid
        item, media = window.items[uuid], window.items[uuid].media
        rush, mate = window.rush(uuid), window.mate_of(uuid)
        window.page.loader.request(item)
        box = Gtk.Box(spacing=14)
        box.append(small_picture(item, *(
            UPRIGHT if window.upright(uuid) else SMALL)))
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                        hexpand=True, valign=Gtk.Align.CENTER)
        state = window.state(uuid)
        told = [ngettext('%d passage', '%d passages', len(rush.passages))
                % len(rush.passages)] if rush.passages else []
        if rush.markers:
            told.append(ngettext('%d marker', '%d markers',
                                 len(rush.markers)) % len(rush.markers))
        if state == LEFT:
            told = [_('Left')]
        elif not state:
            told.insert(0, _('To see'))
        line = Gtk.Box(spacing=8)
        if state == KEPT:
            line.append(Gtk.Image(icon_name='object-select-symbolic',
                                  css_classes=['success']))
        line.append(Gtk.Label(label=' · '.join(told), xalign=0,
                              hexpand=True, css_classes=['heading']))
        shift = rush.shifts.get(mate[0].uuid) if mate else None
        if shift is not None and shift.sure:
            line.append(Gtk.Label(label=_('In sync'),
                                  css_classes=['success', 'caption']))
        elif mate is not None:
            line.append(Gtk.Label(label=_('With the recorder'),
                                  css_classes=['dim-label', 'caption']))
        line.append(Gtk.Label(label=duration_text(media.duration or 0),
                              css_classes=['numeric', 'dim-label']))
        words.append(line)
        strip = Strip(24, bool(rush.markers))
        strip.set_can_target(False)
        lanes = [(window.db.levels(uuid), 0.0)]
        if mate is not None:
            lanes.append((window.db.levels(mate[0].uuid),
                          (shift.offset if shift else mate[1])))
        strip.show_media(media.duration or 0.01, lanes)
        strip.show_choice(rush.passages, rush.markers,
                          window.marker_names())
        words.append(strip)
        box.append(words)
        box.append(Gtk.Image(icon_name='go-next-symbolic',
                             css_classes=['dim-label']))
        self.set_child(box)
        if state == LEFT:
            self.add_css_class('left')
        self.connect('clicked', lambda _b: window.open_interview(uuid))


class DerushWindow(Adw.Window):
    """The rushes of a project, a day at a time."""

    __gtype_name__ = 'CarnetDerushWindow'

    def __init__(self, page):
        # A window of its own, as the Story wall.
        super().__init__(title=_('Derush'), default_width=1400,
                         default_height=900,
                         application=page.window.get_application(),
                         css_classes=['lighttable-window', 'derush-window'])
        self.page, self.db = page, page.db
        self.app = page.window.get_application()
        self.app.guard.watch(self)
        self.set_size_request(LEAST, 420)
        self._undoing: Adw.Toast | None = None
        self.items: dict = {}
        self.unveiled: set[str] = set()
        self._rushes: dict[str, Rush] = {}
        self._said: dict[str, list[Said]] = {}  # read once
        self._cards: dict[str, ShotCard | InterviewCard] = {}
        self._order: list[str] = []         # of the day, as shown
        self._day: str | None = None
        self._current = ''                  # the shot played
        self.interview: InterviewPage | None = None
        self._sending = False
        self._filling = False
        self.transcribed: set[str] = set()

        self.heading = Adw.WindowTitle(title=_('Derush'))
        header = Adw.HeaderBar(title_widget=self.heading,
                               css_classes=['lighttable-header'])
        self.back = Gtk.Button(icon_name='go-previous-symbolic',
                               tooltip_text=_('Back to the day'),
                               visible=False)
        self.back.connect('clicked', lambda _b: self.leave_interview())
        header.pack_start(self.back)
        self.send = Gtk.Button(label=_('Open in Resolve'),
                               css_classes=['suggested-action'])
        self.send.connect('clicked', lambda _b: self._ask_send())
        fullscreen = Gtk.Button(icon_name='view-fullscreen-symbolic',
                                tooltip_text=_('Full screen (F)'))
        fullscreen.connect('clicked', lambda _b: self._toggle_fullscreen())
        header.pack_end(fullscreen)
        self.speed = 1.0
        self._asked = 0             # how many are being translated
        self.speed_button = Gtk.Button(
            label='1×', tooltip_text=_('Speed (S)'), focus_on_click=False,
            css_classes=['numeric'], visible=speed_stream.available())
        self.speed_button.connect('clicked', lambda _b: self.next_speed())
        header.pack_end(self.speed_button)
        header.pack_end(self.send)
        self.translate = Gtk.Button(label=_('Translate'), visible=False,
                                    focus_on_click=False)
        self.translate.connect('clicked', lambda _b: self._translate())
        header.pack_start(self.translate)

        self.days = Adw.ToggleGroup(halign=Gtk.Align.START)
        self.days.connect('notify::active-name', lambda group, _p:
                          self._on_day(group.get_active_name()))
        self.days_bar = Gtk.ScrolledWindow(
            vscrollbar_policy=Gtk.PolicyType.NEVER, child=self.days)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                            margin_start=20, margin_end=20, margin_top=18,
                            margin_bottom=24)
        # The first click makes a shot larger: the second is then on what
        # took its place, so both are followed here.
        self._pressed = ''
        twice = Gtk.GestureClick(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        twice.connect('pressed', self._on_pressed)
        self.body.add_controller(twice)
        # Never as wide as its widest: the window can then be made
        # narrower, and the shot played follows (see `_on_width`).
        self.scroll = Gtk.ScrolledWindow(vexpand=True, child=self.body)
        self.story_button = Gtk.MenuButton(
            visible=False, valign=Gtk.Align.START,
            tooltip_text=_('The stories'), always_show_arrow=True)
        self.story_button.set_create_popup_func(
            lambda button: button.set_menu_model(self.story.menu()))
        self.days_bar.set_hexpand(True)
        bar = Gtk.Box(spacing=14, css_classes=['derush-bar', 'derush-tabs'])
        bar.append(self.days_bar)
        bar.append(self.story_button)
        self.story = StoryPage(self)
        self.pages = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        self.pages.add_named(self.scroll, 'day')
        self.pages.add_named(self.story, 'story')
        day = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        day.append(bar)
        day.append(self.pages)
        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            hhomogeneous=False)
        self.stack.add_named(day, 'day')
        self.stack.add_named(Adw.StatusPage(
            icon_name='camera-video-symbolic',
            title=_('No video or sound yet')), 'nothing')
        self.toasts = Adw.ToastOverlay(child=self.stack)
        view = Adw.ToolbarView(content=self.toasts)
        for button in (self.back, self.translate, self.send,
                       self.speed_button, fullscreen):
            button.add_css_class('derush-top')
        view.add_top_bar(header)
        self.set_content(view)
        if page.sounds is not None:
            follow(self, page.sounds, 'changed', lambda *_a: self.reload())
        if self.app.transcriber is not None:
            follow(self, self.app.transcriber, 'finished',
                   lambda _s, _u, error: self._on_translated(error))
            follow(self, self.app.transcriber, 'progress',
                   lambda *_a: self._offer_translation())
        key = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        key.connect('key-pressed', self._on_key)
        self.add_controller(key)
        self.connect('close-request', self._on_close)
        self._wide = 0
        # The project's window closed: this one too.
        self._leaving = page.connect('unrealize', lambda _p: self.close())
        self.reload()

    # -- what is chosen ---------------------------------------------------

    def rush(self, uuid: str) -> Rush:
        return self._rushes.setdefault(uuid, Rush())

    def state(self, uuid: str) -> str:
        return rushes.state_of(self.items[uuid].media,
                               self._rushes.get(uuid))

    def save(self, uuid: str) -> None:
        rush = self.rush(uuid)
        self.db.save_rush(MediaRush(
            None, self.page.project.id, uuid, rush.state,
            rushes.dump(rush)))

    def keep(self, uuid: str, start: float, end: float) -> None:
        """A sentence kept from its transcript."""
        rush = self.rush(uuid)
        rush.passages = rushes.keep(rush.passages, start, end)
        rush.state = KEPT
        self.save(uuid)
        if self.interview is None:
            self.reload()
        elif self.interview.uuid == uuid:
            self.interview.refresh()

    def marker_names(self) -> list[str]:
        """The names given in the reportage, in the order of the days."""
        found = [(self.items[uuid].media.captured_at, uuid)
                 for uuid in self._rushes if uuid in self.items]
        return list(dict.fromkeys(
            marker.name for _when, uuid in sorted(found)
            for marker in self._rushes[uuid].markers if marker.name))

    def path_of(self, uuid: str) -> Path | None:
        item = self.items.get(uuid)
        path = item.path if item is not None else None
        return path if path is not None and path.is_file() else None

    def rate_of(self, uuid: str) -> float:
        videos = self.page.videos
        found = videos.found(self.page.project).get(uuid) \
            if videos is not None else None
        return found.rate if found is not None and found.rate else 25.0

    def shape(self, uuid: str) -> float:
        """The width of a video for a height of 1, as it is seen."""
        item, videos = self.items[uuid], self.page.videos
        found = videos.found(self.page.project).get(uuid) \
            if videos is not None else None
        if found is not None and found.width and found.height:
            return found.width / found.height
        seen = item.texture
        return seen.get_intrinsic_width() / seen.get_intrinsic_height() \
            if seen is not None and seen.get_intrinsic_height() else 9 / 16

    def upright(self, uuid: str) -> bool:
        """Whether a video was filmed upright."""
        item = self.items.get(uuid)
        if item is None or item.media.kind != VIDEO:
            return False
        videos = self.page.videos
        found = videos.found(self.page.project).get(uuid) \
            if videos is not None else None
        if found is not None and found.width:
            return found.height > found.width       # as it is seen
        return is_upright(item.texture)

    def mate_of(self, uuid: str):
        """(media, offset) of the recorder that heard the same moment."""
        media = self.items[uuid].media
        if media.kind != VIDEO:
            return None
        return next(((other, offset) for other, offset, _good
                     in self.view.others(uuid) if other.kind == AUDIO
                     and other.uuid in self.items), None)

    def said(self, uuid: str) -> list[Said]:
        """What is said in a media, at its own times: from its transcript,
        else from that of the recorder that heard the same."""
        found = self._said.get(uuid)
        if found is None:
            found = self._transcribed_as(uuid)
            mate = None if found else self.mate_of(uuid)
            if mate is not None:
                other, offset = mate
                found = rushes.beside(
                    self._transcribed_as(other.uuid),
                    self.rush(uuid).shifts.get(other.uuid)
                    or Shift(offset),
                    self.items[uuid].media.duration or 0.0)
            self._said[uuid] = found
        return found

    def people_of(self, uuid: str) -> str:
        """Who is in a media; not someone who asked for anonymity."""
        hidden = self.db.anonymous_people()
        names = self.page.people_names()
        return ', '.join(dict.fromkeys(
            _('Anonymous') if p in hidden else names[p]
            for p in self.items[uuid].media.people if p in names))

    def _transcribed_as(self, uuid: str) -> list[Said]:
        said = self.db.transcript(uuid)
        if said is None:
            return []
        parts, version = said.parts(), said.translated()
        others = version[1] if version is not None and \
            version[0] == self._reader() != said.language \
            else [''] * len(parts)
        return [
            Said(start / 1000, max(end, start + 1) / 1000, text.strip(),
                 who_says, other.strip())
            for (start, end, text), who_says, other in zip(
                parts, self.speaker_names(said), others) if text.strip()]

    # -- the translation, and the speed -----------------------------------

    def _reader(self) -> str:
        service = self.app.transcriber
        return service.reader_language if service is not None else ''

    def _untranslated(self) -> list[Media]:
        """Heard in another language, among what is seen here."""
        if self.app.transcriber is None:
            return []
        uuids = [self.interview.uuid] if self.interview is not None else \
            [u for u in self.items if self.state(u) == KEPT] \
            if self.telling else self._uuids(self._day or '')
        reader, found = self._reader(), {}
        for uuid in uuids:
            if uuid not in self.transcribed:
                continue
            media, said = self.items[uuid].media, self.db.transcript(uuid)
            mate = self.mate_of(uuid) if said is None else None
            if mate is not None:
                media, said = mate[0], self.db.transcript(mate[0].uuid)
            if said is None or said.language in ('', reader):
                continue
            version = said.translated()
            if version is None or version[0] != reader:
                found[media.uuid] = media
        return list(found.values())

    def _offer_translation(self) -> None:
        left = self._untranslated()
        jobs = self.app.transcriber.jobs if left else {}
        busy = [jobs[m.uuid] for m in left if m.uuid in jobs]
        self.translate.set_visible(bool(left))
        self.translate.set_sensitive(len(busy) < len(left))
        if not busy:
            self._asked = 0
        # Those that are done count too: it never goes back.
        self._asked = max(self._asked, len(busy))
        self.translate.set_label(
            _('Translating… %d%%') % round(
                100 * (self._asked - len(busy)
                       + sum(j.fraction for j in busy)) / self._asked)
            if busy else _('Translate'))

    def _translate(self) -> None:
        service = self.app.transcriber
        missing = service.translation_ready()
        if missing:
            self.toast(missing)
            return
        for media in self._untranslated():
            service.translate(media, self.db.transcript(media.uuid))
        self._offer_translation()

    def _on_translated(self, error: str) -> None:
        """What is said is read again, what plays goes on."""
        if error:
            self.toast(error)
        self._said = {}
        card = self._cards.get(self._current)
        if self.interview is not None:
            self.interview.show_words()
        elif self.telling:
            self.story.rebuild()
        elif isinstance(card, ShotCard) and card.large:
            card.show_words()
        self._offer_translation()

    def next_speed(self) -> None:
        speeds = speed_stream.SPEEDS
        self.speed = speeds[(speeds.index(self.speed) + 1) % len(speeds)]
        self.speed_button.set_label(f'{self.speed:g}×')
        (self.speed_button.remove_css_class if self.speed == 1.0
         else self.speed_button.add_css_class)('derush-fast')
        self.story.teller.set_speed(self.speed)
        card = self._cards.get(self._current)
        if self.interview is not None:
            self.interview.on_speed()
        elif isinstance(card, ShotCard):
            card.on_speed()

    def speaker_names(self, said) -> list[str]:
        """Who says each sentence; not someone who asked for
        anonymity."""
        hidden = self.db.anonymous_people()
        secret = {fold(r['name']) for r in self.db.list_people()
                  if r['id'] in hidden}
        names = [said.speaker_of(i) for i in range(len(said.parts()))]
        return [_('Anonymous') if name and fold(name) in secret else name
                for name in names]

    # -- the page ---------------------------------------------------------

    def reload(self) -> None:
        """The media and what was chosen, as they are now."""
        project = self.page.project
        self.items = {i.media.uuid: i for i in self.page.items()
                      if i.media.kind in (VIDEO, AUDIO)}
        fresh = {r.media_uuid: rushes.parse(r.content, r.state)
                 for r in self.db.rushes(project.id)}
        self.view = Overview(self.db, project.id,
                             [i.media for i in self.items.values()])
        if self.interview is not None:
            if self.interview.uuid not in self.items:
                self.leave_interview()
            else:                   # what is open here goes on
                mine = self.interview.rush
                fresh[self.interview.uuid] = mine
        self._rushes, self._said = fresh, {}
        self.transcribed = self.db.transcribed(project.id)
        # A video is, when the recorder beside it was.
        self.transcribed |= {
            uuid for uuid in self.items if uuid not in self.transcribed
            and (mate := self.mate_of(uuid)) is not None
            and mate[0].uuid in self.transcribed}
        self.moments: dict[str, list[Moment]] = {}
        by_day: dict[str, list] = {}
        for item in self.items.values():
            by_day.setdefault(item.media.day or '', []).append(item.media)
        self._mates = {
            mate[0].uuid for uuid, item in self.items.items()
            if rushes.is_interview(item.media, self.transcribed)
            and (mate := self.mate_of(uuid)) is not None}
        for day in sorted(by_day, key=lambda d: (not d, d)):
            found = rushes.moments(by_day[day], self.transcribed,
                                   self._mates)
            if found:
                self.moments[day] = found
        if self.interview is None:
            self.stack.set_visible_child_name(
                'day' if self.moments else 'nothing')
        if self._day not in self.moments:
            days = sorted(self.moments, reverse=True)   # no date: last
            self._day = next((d for d in days if self._left(d)),
                             next(iter(days), None))
        if self.telling and not self._can_tell():
            self.show_story(False)
        self._fill_days()
        self._fill()
        if self.telling:
            self.story.reload()

    # -- the story --------------------------------------------------------

    @property
    def telling(self) -> bool:
        """Whether the story is seen, and not a day."""
        return self.pages.get_visible_child_name() == 'story'

    def _can_tell(self) -> bool:
        return any(self.state(u) == KEPT for u in self.items) or \
            bool(self.db.stories(self.page.project.id))

    def show_story(self, on: bool) -> None:
        self.choose('')
        self.pages.set_visible_child_name('story' if on else 'day')
        self.story_button.set_visible(on)
        if on:
            self.story.reload()
            self.set_focus(None)
        else:
            self.story.stop()
        self.story_changed()

    def story_changed(self) -> None:
        """Its name, its length."""
        self.story_button.set_label(self.story.title)
        self._say()

    def _uuids(self, day: str) -> list[str]:
        return [m.uuid for moment in self.moments.get(day, ())
                for m in moment.media]

    def _left(self, day: str) -> list[str]:
        """Those still to see."""
        return [u for u in self._uuids(day) if not self.state(u)]

    def _fill_days(self) -> None:
        """One a day; ticked once all of it was seen."""
        self._filling = True
        self.days.remove_all()
        for day in self.moments:
            label = date.fromisoformat(day).strftime('%a %-d') if day \
                else _('No date')
            if not self._left(day):
                label = f'✓ {label}'
            toggle = Adw.Toggle(name=day or 'none', label=label)
            toggle.set_tooltip(day_label(
                day or None, self.page.project.start_date,
                self.page.project.end_date))
            self.days.add(toggle)
        tell = self._can_tell()
        if tell:
            self.days.add(Adw.Toggle(name='story', label=_('Story')))
        if self.telling:
            self.days.set_active_name('story')
        elif self._day is not None:
            self.days.set_active_name(self._day or 'none')
        self.days_bar.set_visible(len(self.moments) > 1 or tell)
        self._filling = False
        self._say()

    def _on_day(self, name: str) -> None:
        day = '' if name == 'none' else name
        if self._filling:
            return
        if name == 'story':
            self.show_story(True)
            return
        if day not in self.moments:
            return
        if self.telling:
            self.show_story(False)
        elif day == self._day:
            return
        self._day, self._current = day, ''
        self._fill()
        self._say()
        self.scroll.get_vadjustment().set_value(0)

    def _say(self) -> None:
        """What is left to see, and what can be sent."""
        if self.interview is None and self.telling:
            self.heading.set_title(_('Derush'))
            self.heading.set_subtitle(
                f'{self.story.title} · {duration_text(self.story.length)}')
        elif self.interview is None and self._day is not None:
            left = self._left(self._day)
            length = sum(self.items[u].media.duration or 0 for u in left)
            self.heading.set_title(_('Derush'))
            self.heading.set_subtitle(
                _('%(count)d to see · %(length)s') % {
                    'count': len(left), 'length': duration_text(length)}
                if left else _('All seen'))
        self._offer_translation()
        self.send.set_visible(self.interview is None and (any(
            self.state(u) == KEPT for u in self.items)
            or self.telling and self.story.length > 0))

    def _fill(self) -> None:
        place = self.scroll.get_vadjustment().get_value()
        for card in self._cards.values():
            if isinstance(card, ShotCard):
                card.stop()
        clear_box(self.body)
        self._cards, self._order = {}, self._uuids(self._day or '')
        # How each is to be played is known before it is asked.
        paths = [path for u in self._order
                 if self.items[u].media.kind == VIDEO
                 and (path := self.path_of(u)) is not None]
        threading.Thread(target=lambda: [
            speed_stream.is_deep(path) for path in paths],
            daemon=True).start()
        for moment in self.moments.get(self._day or '', ()):
            self.body.append(self._row(moment))
        if self._current in self._cards and self.interview is None:
            self._cards[self._current].show_large()
        else:
            self._current = ''
        GLib.idle_add(lambda: self.scroll.get_vadjustment().set_value(place))

    def _row(self, moment: Moment) -> Gtk.Widget:
        first = moment.media[0]
        about = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        width_request=112, valign=Gtk.Align.CENTER)
        about.append(Gtk.Label(label=first.captured_at[11:16], xalign=0,
                               css_classes=['title-4', 'numeric']))
        if moment.interview:
            name = who(self.page, first)
            kind = _('Interview') if first.uuid in self.transcribed or \
                first.category == 'interview' else first.place
        else:
            name = first.place
            sounds = sum(m.kind == AUDIO for m in moment.media)
            shots = len(moment.media) - sounds
            kind = ', '.join(filter(None, (
                ngettext('%d video', '%d videos', shots) % shots
                if shots else '',
                ngettext('%d sound', '%d sounds', sounds) % sounds
                if sounds else '')))
        for text, style in ((name, 'body'), (kind, 'dim-label')):
            if text:
                about.append(Gtk.Label(
                    label=text, xalign=0, wrap=True, lines=2,
                    width_chars=11, max_width_chars=14,
                    ellipsize=Pango.EllipsizeMode.END, css_classes=[style]))
        row = Gtk.Box(spacing=14, css_classes=['card', 'derush-moment'])
        row.append(about)
        if moment.interview:
            card = self._cards[first.uuid] = InterviewCard(self, first.uuid)
            row.append(card)
            return row
        box = wrap_box(8, 8, hexpand=True, valign=Gtk.Align.CENTER)
        for media in moment.media:
            card = self._cards[media.uuid] = ShotCard(self, media.uuid)
            box.append(card)
        row.append(box)
        return row

    # -- the shots --------------------------------------------------------

    def choose(self, uuid: str) -> None:
        """This one is played, the one before is small again."""
        card = self._cards.get(self._current)
        if isinstance(card, ShotCard):
            card.show_small()
        self._current = ''
        card = self._cards.get(uuid)
        if isinstance(card, ShotCard):
            self._current = uuid
            card.show_large()
            GLib.timeout_add(60, self._show_card, uuid)

    def _on_pressed(self, gesture: Gtk.GestureClick, times: int, x: float,
                    y: float) -> None:
        """A double-click on a shot opens it in the whole window."""
        if times == 2 and self._pressed:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.enlarge(self._pressed)
        elif times == 1:
            under = self.body.pick(x, y, Gtk.PickFlags.DEFAULT)
            card = under and (under if isinstance(under, ShotCard)
                              else under.get_ancestor(ShotCard))
            # Of a large one, its picture only: not its buttons.
            self._pressed = card.uuid if card and (
                not card.large or under is card.frame
                or under.is_ancestor(card.frame)) else ''

    def enlarge(self, uuid: str) -> None:
        """A shot in the whole window, played from where it is."""
        card = self._cards.get(uuid)
        strip = card.strip if isinstance(card, ShotCard) else None
        passages = self.rush(uuid).passages
        self.open_interview(uuid, strip.position if strip is not None
                            and strip.position else
                            passages[0][0] if passages else 0.0)

    def _show_card(self, uuid: str) -> bool:
        card = self._cards.get(uuid)
        if card is not None:
            found, area = card.compute_bounds(self.body)
            if found:
                place = self.scroll.get_vadjustment()
                place.clamp_page(area.get_y() - 14, area.get_y()
                                 + area.get_height() + 14)
        return GLib.SOURCE_REMOVE

    def decide(self, state: str) -> None:
        """Keep or leave the shot played, then see the next one."""
        uuid = self._current
        if not uuid:
            self._go_on('')
            return
        if state == KEPT:
            self._cards[uuid].finish()
        self.rush(uuid).state = state
        self.save(uuid)
        self._fill_days()
        self._go_on(uuid)

    def _go_on(self, uuid: str) -> None:
        """To the next shot not seen yet of the day."""
        shots = [u for u in self._order
                 if isinstance(self._cards.get(u), ShotCard)]
        after = shots.index(uuid) + 1 if uuid in shots else 0
        self.choose(next((u for u in shots[after:] + shots[:after]
                          if not self.state(u)), ''))

    def _step(self, by: int) -> None:
        shots = [u for u in self._order
                 if isinstance(self._cards.get(u), ShotCard)]
        if shots:
            index = shots.index(self._current) + by \
                if self._current in shots else 0
            if 0 <= index < len(shots):
                self.choose(shots[index])

    # -- the interviews ---------------------------------------------------

    def open_interview(self, uuid: str, at: float | None = None) -> None:
        """In the whole window; `at`: played at once, from there."""
        self.choose('')
        self.interview = InterviewPage(self, uuid, at)
        self.stack.add_named(self.interview, 'interview')
        self.stack.set_visible_child_name('interview')
        self.back.set_visible(True)
        self.heading.set_title(self.interview.title)
        self.heading.set_subtitle(self.interview.subtitle)
        self._say()
        self.set_focus(None)

    def settle(self, state: str) -> None:
        """Keep or leave what is open, then see the next of the day."""
        page = self.interview
        if page is None:
            return
        if state == KEPT:
            page.finish()
        page.rush.state = state
        self.save(page.uuid)
        after = self._order.index(page.uuid) + 1 \
            if page.uuid in self._order else 0
        following = next((u for u in self._order[after:]
                          + self._order[:after] if not self.state(u)), '')
        if following:
            self._open_other(following)
        else:
            self.leave_interview()

    def turn(self, by: int) -> None:
        """What was taken before or after, in the whole window too."""
        if self.interview is not None and \
                self.interview.uuid in self._order:
            index = self._order.index(self.interview.uuid) + by
            if 0 <= index < len(self._order):
                self._open_other(self._order[index])

    def _open_other(self, uuid: str) -> None:
        page, self.interview = self.interview, None
        page.close()
        self.stack.remove(page)
        if isinstance(self._cards.get(uuid), ShotCard):
            self.enlarge(uuid)
        else:
            self.open_interview(uuid)

    def leave_interview(self) -> None:
        page, self.interview = self.interview, None
        if page is None:
            return
        page.close()
        self.stack.set_visible_child_name('day')
        self.stack.remove(page)
        self.back.set_visible(False)
        self.reload()

    # -- to Resolve -------------------------------------------------------

    def _ask_send(self) -> None:
        """A story, or all that was kept."""
        told = [one for one in self.db.stories(self.page.project.id)
                if story.pieces(story.parse(one.content))]
        if not told:
            self._confirm_send(None)
            return
        dialog = Adw.AlertDialog(heading=_('Open in Resolve'))
        now = self.story.record.uuid if self.telling and self.story.record \
            else ''
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        choices: list[tuple[Gtk.CheckButton, Story | None]] = []
        for one in [*told, None]:
            seconds = story.length(story.parse(one.content)) if one else 0
            button = Gtk.CheckButton(
                label=f'{one.title or _("Story")} · '
                f'{duration_text(seconds)}' if one
                else _('All that was kept, by day'),
                group=choices[0][0] if choices else None)
            choices.append((button, one))
            box.append(button)
        next((b for b, one in choices if one and one.uuid == now),
             choices[0 if self.telling else -1][0]).set_active(True)
        dialog.set_extra_child(box)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('open', _('Open'))
        dialog.set_response_appearance('open',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('open')
        dialog.set_close_response('cancel')
        dialog.connect('response', lambda _d, answer: self._confirm_send(
            next(one for button, one in choices if button.get_active()))
            if answer == 'open' else None)
        dialog.present(self)

    def _confirm_send(self, told: Story | None) -> None:
        sent = {shot.media for piece in story.pieces(story.parse(
            told.content)) for shot in (piece, *piece.over)} if told else {
                u for u in self.items if self.state(u) == KEPT}
        hidden = sum(self.items[u].media.veiled for u in sent
                     if u in self.items)
        if hidden:
            confirm(self, ngettext('%d of them is hidden',
                                   '%d of them are hidden', hidden) % hidden,
                    _('Hidden only in Carnet: seen as they are in Resolve.'),
                    _('Go on'), lambda: self._send(told))
        else:
            self._send(told)

    def _send(self, told: Story | None) -> None:
        if self._sending:
            return
        self._sending = True
        self.send.set_sensitive(False)
        gathered = derush_send.gather(self) if told is None else \
            derush_send.gather_story(self, told.title or _('Story'),
                                     story.parse(told.content))
        task = self.app.activity.add(_('Opening in DaVinci Resolve'))

        def work() -> None:
            told = derush_send.send(gathered)
            GLib.idle_add(finished, told)

        def finished(told: derush_send.Told) -> bool:
            task.finish()
            self._sending = False
            self.send.set_sensitive(True)
            if told.explain:
                dialog = Adw.AlertDialog(heading=_('Open DaVinci Resolve'),
                                         body=told.explain)
                dialog.add_response('ok', _('OK'))
                dialog.present(self)
            else:
                self.toast(told.text)
            return GLib.SOURCE_REMOVE
        threading.Thread(target=work, daemon=True).start()

    # -- the window -------------------------------------------------------

    def toast(self, text: str, undo: Callable[[], None] | None = None
              ) -> None:
        toast = Adw.Toast(title=text, use_markup=False)
        if undo is not None:
            # Only the last thing removed: those before do not wait.
            if self._undoing is not None:
                self._undoing.dismiss()
            self._undoing = toast
            toast.set_button_label(_('Undo'))
            toast.connect('button-clicked', lambda _t: undo())
        # Over the wave of an interview, not over its keys.
        (self.toasts.add_css_class if self.interview is not None
         else self.toasts.remove_css_class)('derush-over-keys')
        self.toasts.add_toast(toast)

    def sizes(self) -> tuple[int, int, int, int]:
        """How large the shot played is, in this window."""
        return next(s for s in LARGE if self.get_width() >= s[0])

    def do_size_allocate(self, width: int, height: int,
                         baseline: int) -> None:
        Adw.Window.do_size_allocate(self, width, height, baseline)
        if width != self._wide:
            self._wide = width
            GLib.idle_add(self._on_width)

    def _on_width(self) -> bool:
        self.story.on_width()
        card = self._cards.get(self._current)
        if isinstance(card, ShotCard) and card.large and \
                card.fits != self.sizes():
            card.stop()
            card.show_large()
            GLib.timeout_add(60, self._show_card, self._current)
        return GLib.SOURCE_REMOVE

    def _toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        if isinstance(self.get_focus(), Gtk.Editable) or \
                self.get_visible_dialog() is not None:
            return Gdk.EVENT_PROPAGATE
        if self.telling and self.interview is None and \
                self.story.on_key(keyval, state):
            return Gdk.EVENT_STOP
        if state & (
                Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return Gdk.EVENT_PROPAGATE
        if keyval in (Gdk.KEY_F11, Gdk.KEY_f, Gdk.KEY_F):
            self._toggle_fullscreen()
            return Gdk.EVENT_STOP
        if keyval in (Gdk.KEY_s, Gdk.KEY_S) and \
                self.speed_button.get_visible():
            self.next_speed()
            return Gdk.EVENT_STOP
        if keyval == Gdk.KEY_Escape:
            if self.interview is not None:
                self.leave_interview()
            elif self._current:
                self.choose('')
            elif self.is_fullscreen():
                self.unfullscreen()
            else:
                self.close()
            return Gdk.EVENT_STOP
        if self.interview is not None:
            return self.interview.on_key(keyval)
        if self.telling:
            return Gdk.EVENT_PROPAGATE
        card = self._cards.get(self._current)
        actions = {Gdk.KEY_Right: lambda: self.decide(KEPT),
                   Gdk.KEY_Left: lambda: self.decide(LEFT),
                   Gdk.KEY_Down: lambda: self._step(1),
                   Gdk.KEY_Up: lambda: self._step(-1)}
        if isinstance(card, ShotCard):
            actions |= {Gdk.KEY_space: card.toggle,
                        Gdk.KEY_i: lambda: card.set_end(False),
                        Gdk.KEY_o: lambda: card.set_end(True),
                        Gdk.KEY_BackSpace: card.take_away,
                        Gdk.KEY_Delete: card.take_away}
            actions |= {key: lambda n=by: card.nudge(n)
                        for key, by in FRAME_KEYS.items()}
        action = actions.get(Gdk.keyval_to_lower(keyval))
        if action is None:
            return Gdk.EVENT_PROPAGATE
        action()
        return Gdk.EVENT_STOP

    def _on_close(self, _window) -> bool:
        if self._leaving:
            self.page.disconnect(self._leaving)
            self._leaving = 0
        self.story.stop()
        if self.interview is not None:
            self.interview.close()
        for card in self._cards.values():
            if isinstance(card, ShotCard):
                card.stop()
        return GLib.SOURCE_REMOVE


