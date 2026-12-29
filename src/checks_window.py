# checks_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Checks: all that is to check, on one page, by day of the reportage.
Each media says what it is and what is wrong, is seen and heard where it
goes wrong, compared with another recording of the same moment, and
decided on the spot: it is fine, the other one is enough, it is to be
recorded again (an event of the agenda, already filled), it is no note.
A day filmed with other settings is one row."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from datetime import date, timedelta
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from . import speed_stream
from .dates import day_label, format_date, upper_first
from .checks import Checks
from .db import (AUDIO, EVENT, FOUND, NOTE, NOT_NOTE, PHOTO, VIDEO, AgendaItem,
                 Media)
from .frame_reader import FrameReader
from .media import duration_text
from .notes_dialog import open_notes
from .panel_widgets import small_picture
from .photo_notes import parse
from .rushes import frame_at
from .speed_stream import SpeedStream
from .sound_check import AGAIN, FINE, OTHER, Problem, Sound
from .sound_service import Overview
from .sound_widgets import ICONS, SoundWave, explain, listen_from
from .sound_widgets import problem_name as sound_problem
from .video_check import CUT, UNREADABLE, Video
from .video_look import BROKEN
from .video_service import explain as explain_video, look_name, look_text
from .video_service import problem_name as video_problem
from .widgets import (clear_box, confirm, follow, let_go, remember_size,
                      wrap_box)

BEFORE_CUT = 5.0            # seconds seen again before a video stops
SMALL = (150, 100)                          # the picture
LARGE, LARGE_NARROW = (384, 256), (240, 160)        # once played
UPRIGHT = (150, 200)                        # the same, held upright
WIDTH = 900                 # as it opens first
NARROW, LEAST = 820, 690    # the buttons under the words, then no less
ALIKE = 4                   # so many videos alike in a day: one row
KINDS, ALL = (PHOTO, VIDEO, AUDIO), 'all'
DONE = 'object-select-symbolic'
WAITING, SETTLED = 'waiting', 'settled'     # what the window shows
KIND_ICONS = {VIDEO: 'camera-video-symbolic', PHOTO: 'camera-photo-symbolic',
              AUDIO: 'audio-x-generic-symbolic'}


def who(page, media: Media) -> str:
    """The people of a recording, else its file."""
    names = page.people_names()
    people = [names[p] for p in media.people if p in names]
    return ', '.join(people) or Path(media.rel_path).name


def moment(media: Media) -> str:
    """'27 December 2026, 11:05'."""
    try:
        day = format_date(date.fromisoformat(media.captured_at[:10]))
    except ValueError:
        return ''
    clock = media.captured_at[11:16]
    return f'{day}, {clock}' if clock else day


def again_item(page, media: Media, problems: list[Problem],
               sound) -> AgendaItem:
    """The event that would record a sound again: tomorrow, at the same
    place, saying what was lost."""
    said, _meaning = explain(problems[0], sound)
    return AgendaItem(
        None, page.project.id, EVENT,
        _('Record again: %s') % who(page, media),
        (date.today() + timedelta(days=1)).isoformat(),
        location=media.place,
        details=f'{said} ({Path(media.rel_path).name})')


def record_again(page, media: Media, parent: Gtk.Widget,
                 done: Callable[[], None] | None = None) -> None:
    """Offer the event that would record a sound again; once added, the
    sound is no longer to check."""
    from .dashboard import AgendaDialog
    view = Overview(page.db, page.project.id)
    problems, sound = view.problems(media.uuid), view.sound(media.uuid)
    if not problems:
        return

    def save(item: AgendaItem) -> None:
        page.window.dashboard.add_item(item)
        page.sounds.decide(page.project, media.uuid, AGAIN)
        if done is not None:
            done()

    item = again_item(page, media, problems, sound)
    AgendaDialog(page.project.id, EVENT, date.fromisoformat(item.day),
                 save, lambda _item: None, item).present(parent)


class Player:
    """Plays a file from a time; `told` hears where it is."""

    def __init__(self, path: Path, told: Callable[[float], None],
                 changed: Callable[[], None], speed: float = 1.0,
                 pictured: Callable[[], None] = lambda: None):
        own = speed != 1.0 or (speed_stream.is_deep(path)
                               and speed_stream.available())
        self.stream = SpeedStream(path, speed) if own \
            else Gtk.MediaFile.new_for_filename(str(path))
        self._wanted: float | None = None
        self._gone = False
        self._path, self._told, self._pictured = path, told, pictured
        self.frame: int | None = None       # stopped on it (see `step`)
        self.still: Gdk.Texture | None = None       # that frame
        self.rests: float | None = None     # moved there, not playing
        self._rate = 25.0
        self._reader: FrameReader | None = None
        self.stream.connect('notify::prepared', lambda *_a: self._seek())
        self.stream.connect('notify::timestamp',
                            lambda *_a: self._on_time())
        self.stream.connect('notify::playing', lambda *_a: changed()
                            if not self._gone else None)

    @property
    def position(self) -> float:
        return self.stream.get_timestamp() / 1e6

    @property
    def playing(self) -> bool:
        return self.stream.get_playing()

    def step(self, by: int, rate: float, at: float, length: float) -> None:
        """Stopped `by` frames from a moment: each is seen."""
        self.pause()
        last = max(0, math.ceil(length * rate - 0.02) - 1)
        self._rate = rate
        self.frame = max(0, min(frame_at(at, rate) + by, last))
        self._told(self.frame / rate)
        if self._reader is None:
            self._reader = FrameReader(self._path, self._on_frame)
        self._reader.ask((self.frame + 0.5) / rate)

    def rest(self, seconds: float, rate: float, length: float) -> None:
        """Moved there, stopped; `rate`: 0 for a sound."""
        seconds = max(0.0, min(seconds, length))
        if rate:        # never the frame before what starts there
            self.step(0, rate, math.ceil(seconds * rate - 0.02) / rate,
                      length)
            return
        self.pause()
        self.rests = seconds
        self._told(seconds)

    def _on_frame(self, texture: Gdk.Texture) -> None:
        if self.frame is not None:
            self.still = texture
            self._pictured()

    def _on_time(self) -> None:
        # Where it was, until it is where it was asked to go.
        if self._wanted is not None or self._gone or \
                self.frame is not None or self.rests is not None or \
                self.stream.is_seeking():
            return
        if self.still is not None:      # it is there: seen again
            self.still = None
            self._pictured()
        self._told(self.position)

    def _read_no_more(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def play(self, seconds: float | None = None) -> None:
        if self.frame is not None:
            seconds = self.frame / self._rate if seconds is None else seconds
            self.frame = None
            self._read_no_more()
        elif seconds is None:
            seconds = self.rests
        self.rests = None
        if seconds is not None:
            self._wanted = max(0.0, seconds)
        self.stream.play()
        self._seek()

    def ready(self, seconds: float) -> None:
        """Stopped there, to be played later."""
        self.frame = self.rests = None
        self._read_no_more()
        self._wanted = max(0.0, seconds)
        self._seek()

    def _seek(self) -> None:
        if self._wanted is not None and self.stream.is_prepared():
            wanted, self._wanted = self._wanted, None
            self.stream.seek(int(wanted * 1e6))

    def pause(self) -> None:
        self._wanted = None
        self.stream.pause()

    def close(self) -> None:
        """Done with the file."""
        self._wanted = None
        self._gone = True
        self.still = None
        self._read_no_more()
        let_go(self.stream)


class Listener(Adw.PreferencesRow):
    """The wave of one sound or video, played where it is clicked (the
    panel of Media). `path`: None when the file cannot be played here;
    `pictured`: called when the picture of a video can be shown;
    `compact`: on a single line, under that picture. `start`: where it
    plays from the first time."""

    __gtype_name__ = 'CarnetListener'

    def __init__(self, uuid: str, path: Path | None,
                 pictured: Callable[[], None] | None = None,
                 compact: bool = False, start: float = 0.0):
        super().__init__(activatable=False)
        self.playing_here: Callable[[Listener], None] | None = None
        self._start = start
        self._other: Player | None = None       # another recording
        self._offset = 0.0                      # when it starts in this one
        self.uuid, self.path = uuid, path
        self._compact = compact
        self._pictured = pictured
        self._player: Player | None = None      # once asked for
        self._length = 0.0
        self.wave = SoundWave(62 if compact else 110,
                              self.play if path else None)
        self.wave.set_tooltip_text(_('Play from here') if path else None)
        self.button = Gtk.Button(
            icon_name='media-playback-start-symbolic',
            tooltip_text=_('Play or pause'), sensitive=path is not None,
            valign=Gtk.Align.CENTER,
            css_classes=['circular', 'suggested-action'])
        self.button.connect('clicked', lambda _b: self.toggle())
        self.clock = Gtk.Label(css_classes=['numeric', 'dim-label'])
        side = 8 if compact else 12
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=side, margin_bottom=side, margin_start=12,
                      margin_end=12)
        line = Gtk.Box(spacing=12)
        line.append(self.button)
        if compact:
            line.append(self.wave)
        else:
            box.append(self.wave)
        line.append(self.clock)
        box.append(line)
        self.set_child(box)

    def show_sound(self, levels: bytes, sound, problems,
                   video: Video | None = None,
                   seen: list[tuple[float, float]] | None = None) -> None:
        """Its wave, drawn again without stopping what plays. `video`: if
        it is a video cut short; `seen`: where its pictures are bad."""
        now = self.wave.position
        self._length = max(sound.duration,
                           video.duration if video is not None else 0.0)
        self.wave.show_sound(levels, sound, problems, video, seen)
        self._at(now or 0.0)

    def _at(self, seconds: float) -> None:
        self.wave.set_position(seconds)
        now = duration_text(seconds)
        self.clock.set_label(now if self._compact else
                             f'{now} / {duration_text(self._length)}')

    def _changed(self) -> None:
        player = self._other or self._player
        playing = player is not None and player.playing
        self.button.set_icon_name(
            'media-playback-pause-symbolic' if playing
            else 'media-playback-start-symbolic')
        if playing and self.playing_here is not None:
            self.playing_here(self)

    def compare(self, path: Path | None, offset: float = 0.0) -> None:
        """Hear the same moment in another recording, or this one again
        (None)."""
        now = self.wave.position or 0.0
        self.pause()
        self._drop_other()
        if path is not None:
            self._offset = offset
            self._other = Player(path, lambda s: self._at(s + offset),
                                 self._changed)
        self.play(now)

    def _drop_other(self) -> None:
        other, self._other = self._other, None
        if other is not None:
            other.close()

    def play(self, seconds: float) -> None:
        if self._other is not None:
            self._at(seconds)
            self._other.play(seconds - self._offset)
            return
        if self._player is None:
            self._player = Player(self.path, self._at, self._changed)
            if self._pictured is not None:
                self._player.stream.connect(
                    'invalidate-size', lambda _s: self._pictured())
        self._at(seconds)
        self._player.play(seconds)

    def toggle(self) -> None:
        player = self._other or self._player
        if player is None:
            self.play(self._start)
        elif player.stream.get_ended():
            self.play(0.0)
        elif player.playing:
            player.pause()
        else:
            player.play()

    def pause(self) -> None:
        for player in (self._player, self._other):
            if player is not None:
                player.pause()

    def close(self) -> None:
        self._drop_other()
        if self._player is not None:
            self._player.close()
            self._player = None

    @property
    def picture(self) -> Gdk.Paintable | None:
        """The video being played, once it has a picture."""
        if self._player is None or \
                self._player.stream.get_intrinsic_width() <= 0:
            return None
        return self._player.stream


def _problem(icon: str, name: str, told: str, style: str) -> Gtk.Box:
    """What is wrong, said first: a coloured pill, then a few words."""
    pill = Gtk.Box(spacing=6, css_classes=['check-pill', style]
                   if style else ['check-pill'], valign=Gtk.Align.CENTER)
    pill.append(Gtk.Image(icon_name=icon, pixel_size=16))
    pill.append(Gtk.Label(label=name))
    line = Gtk.Box(spacing=10)
    line.append(pill)
    line.append(Gtk.Label(label=upper_first(told), xalign=0, hexpand=True,
                          wrap=True))
    return line


class AlikeRow(Gtk.ListBoxRow):
    """Several videos of a day filmed with the same other settings."""

    __gtype_name__ = 'CarnetAlikeRow'
    SHOWN = 6

    def __init__(self, window: ChecksWindow, uuids: list[str]):
        checks = window.checks
        settled = checks.fine(uuids[0])
        super().__init__(activatable=False, selectable=False, css_classes=[
            'check-row', 'settled'] if settled else ['check-row'])
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        hexpand=True)
        words.append(_problem(
            DONE if settled else KIND_ICONS[VIDEO], checks.differs[uuids[0]],
            _('They are fine') if settled else
            _('Usual: %s') % checks.usual if checks.usual else '',
            'settled' if settled else ''))
        words.append(Gtk.Label(
            label=ngettext('%d video', '%d videos', len(uuids)) % len(uuids),
            xalign=0, css_classes=['caption', 'dim-label']))
        pictures = wrap_box(6, 6)
        for uuid in uuids[:self.SHOWN]:
            item = window.items[uuid]
            window.page.loader.request(item)
            show = Gtk.Button(
                child=small_picture(item, 72, 48),
                css_classes=['flat', 'check-picture'],
                tooltip_text=Path(item.media.rel_path).name)
            show.connect('clicked',
                         lambda _b, u=uuid: window.show_in_media(u))
            pictures.append(show)
        if len(uuids) > self.SHOWN:
            pictures.append(Gtk.Label(
                label=f'+{len(uuids) - self.SHOWN}',
                css_classes=['dim-label', 'numeric']))
        words.append(pictures)
        fine = Gtk.Button(label=_('Check them again') if settled
                          else _('They are fine'), valign=Gtk.Align.CENTER)
        fine.connect('clicked',
                     lambda _b: window.decide_alike(uuids, not settled))
        line = Gtk.Box(spacing=12, margin_top=12, margin_bottom=12,
                       margin_start=12, margin_end=12)
        line.append(words)
        line.append(fine)
        self.set_child(line)


class CheckRow(Gtk.ListBoxRow):
    """One media to check: its picture, what is wrong, where it is heard,
    and what can be done, all in sight."""

    __gtype_name__ = 'CarnetCheckRow'

    def __init__(self, window: ChecksWindow, uuid: str):
        super().__init__(activatable=False, selectable=False)
        self.window, self.page, self.uuid = window, window.page, uuid
        checks = self.checks = window.checks
        self.media = checks.media[uuid]
        self.item = window.items[uuid]
        self.listener: Listener | None = None
        self._large = False                 # the video was played
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                           hexpand=True, valign=Gtk.Align.CENTER)
        self.actions = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                        hexpand=True)
        self.top = Gtk.Box(spacing=12)
        self.top.append(words)
        self.top.append(self.actions)
        # Under the words, the buttons take as many lines as they need.
        self.under = wrap_box(6, 6)
        self.top.append(self.under)
        self.set_narrow(window.narrow)
        line = Gtk.Box(spacing=14, margin_top=12, margin_bottom=12,
                       margin_start=12, margin_end=12)
        line.append(self._picture())
        line.append(self.box)
        self.set_child(line)
        words.append(self._wrong())
        words.append(self._title())
        self.box.append(self.top)
        if self.media.kind != PHOTO:
            self._add_player()
            self._add_others()
        self._add_actions()

    def set_narrow(self, narrow: bool) -> None:
        upright = self._large and self._upright()
        under = narrow or (self._large and not upright)
        self.top.set_orientation(Gtk.Orientation.VERTICAL if under
                                 else Gtk.Orientation.HORIZONTAL)
        here, there = (self.actions, self.under) if under else \
            (self.under, self.actions)
        while (button := here.get_first_child()) is not None:
            here.remove(button)
            there.append(button)
        self.actions.set_visible(not under)
        self.under.set_visible(under)
        if self._large:
            self.frame.set_size_request(
                *(UPRIGHT if upright else LARGE_NARROW if narrow
                  else LARGE))

    # -- what it is -------------------------------------------------------

    def _picture(self) -> Gtk.Widget:
        self.page.loader.request(self.item)
        width, height = SMALL
        frame = self.frame = small_picture(
            self.item, width, height if self.media.kind != AUDIO
            else height * 3 // 5)
        frame.set_valign(Gtk.Align.START)
        if self.media.kind != AUDIO:
            frame.add_overlay(Gtk.Image(
                icon_name=KIND_ICONS[self.media.kind],
                halign=Gtk.Align.END, valign=Gtk.Align.END, margin_end=6,
                margin_bottom=6, css_classes=['media-kind']))
        return frame

    def _upright(self) -> bool:
        """A phone's video: as large as the others, it would be mostly
        bars."""
        video = self.checks.videos.get(self.uuid)
        if video is not None and video.width:
            return video.height > video.width
        shown = self.item.texture
        return shown is not None and \
            shown.get_height() > shown.get_width()

    def _pictured(self) -> None:
        """The video plays where its thumbnail was, larger."""
        stream = self.listener.picture if self.listener else None
        if stream is None or self._large:
            return
        self._large = True
        self.set_narrow(self.window.narrow)
        self._playing = Gtk.Picture(
            paintable=stream, content_fit=Gtk.ContentFit.CONTAIN,
            can_target=False, css_classes=['media-preview', 'letterbox'])
        self.frame.add_overlay(self._playing)
        self.frame.add_css_class('playing')

    def played(self, plays: bool) -> None:
        """This one plays, or another does: small again."""
        if plays:
            self._pictured()
            return
        if self.listener is not None:
            self.listener.pause()
        if self._large:
            self._large = False
            self.frame.remove_overlay(self._playing)
            self.frame.remove_css_class('playing')
            self.frame.set_size_request(*SMALL)
            self.set_narrow(self.window.narrow)

    def _title(self) -> Gtk.Widget:
        media = self.media
        name = Path(media.rel_path).name
        title = who(self.page, media)
        about = ' · '.join(filter(None, (
            {VIDEO: _('Video'), PHOTO: _('Photo'),
             AUDIO: _('Sound')}[media.kind],
            media.captured_at[11:16], media.place,
            name if name != title else '')))
        return Gtk.Label(label=f'{title} · {about}', xalign=0,
                         ellipsize=Pango.EllipsizeMode.END,
                         css_classes=['caption', 'dim-label'])

    def _wrong(self) -> Gtk.Widget:
        """What is wrong, one after the other, the worst first."""
        checks, uuid = self.checks, self.uuid
        said: list[tuple[str, str, str, str]] = []
        if uuid in checks.broken or (uuid in checks.accepted and
                                     uuid not in self.window.waiting):
            said.append(('dialog-warning-symbolic', _('Damaged'),
                         _('Replace it with a good copy'), 'serious'))
        video = checks.damaged(uuid)
        if video is not None:
            told = explain_video(video, self.media.kind)
            name = video_problem(video)
            said.append(('dialog-warning-symbolic', name, ' · '.join(
                filter(None, (told if told != name else '',
                              _('keep the card')))), 'serious'))
        looks = [(('dialog-warning-symbolic', look_name(kind),
                   ' · '.join((look_text(checks.videos[uuid], kind),
                               _('keep the card'))), 'serious')
                  if kind == BROKEN else
                  (KIND_ICONS[VIDEO], look_name(kind),
                   look_text(checks.videos[uuid], kind), ''))
                 for kind in checks.wrong_looks(uuid)]
        said += [line for line in looks if line[3]]
        sound = checks.sounds.sound(uuid)
        for problem in checks.sounds.problems(uuid):
            said.append((ICONS[problem.kind], sound_problem(problem.kind),
                         explain(problem, sound)[0], ''))
        said += [line for line in looks if not line[3]]
        if uuid in checks.notes:
            said.append(('document-edit-symbolic', _('Note?'),
                         ', '.join(checks.names(uuid)), 'note'))
        if uuid in checks.differs:
            said.append((KIND_ICONS[VIDEO], checks.differs[uuid],
                         _('Usual: %s') % checks.usual if checks.usual
                         else '', ''))
        if self.media.note == NOTE:
            said.append((DONE, _('Note'), ', '.join(checks.names(uuid)),
                         'settled'))
        elif self.media.note == NOT_NOTE:
            said.append((DONE, _('Not a note'), '', 'settled'))
        if uuid not in self.window.waiting and checks.decided(uuid):
            told = {OTHER: _('Another recording is enough'),
                    AGAIN: _('To record again')}.get(
                        checks.sounds.state(uuid), _('It is fine'))
            if uuid in checks.accepted and checks.accepted[uuid].replaced:
                told = _('Replaced by another file')
            said = [(DONE, name, told if not place else '', 'settled')
                    for place, (_i, name, _t, _s) in enumerate(said)]
        self.set_css_classes(
            ['check-row', *(style for _i, _n, _t, style in said[:1]
                            if style)])
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for icon, name, told, style in said:
            told = told.removeprefix(name + ' ')    # not said twice
            box.append(_problem(icon, name, told, style))
        return box

    # -- heard and seen ---------------------------------------------------

    def _add_player(self) -> None:
        checks, uuid, media = self.checks, self.uuid, self.media
        video, sound = checks.damaged(uuid), checks.sounds.sound(uuid)
        path = self.window.path_of(uuid)
        if path is None:
            self.box.append(Gtk.Label(
                label=_('Not on this computer'), xalign=0,
                css_classes=['warning', 'caption']))
        if video is not None and video.state == UNREADABLE:
            return
        problems = checks.sounds.problems(uuid)
        cut = video if video is not None and video.state == CUT and \
            video.stops else None
        seen = [(start, end) for _kind, start, end in
                (checks.videos[uuid].looks or ())] \
            if uuid in checks.videos else []
        veiled = media.veiled and uuid not in self.window.unveiled
        self.listener = Listener(
            uuid, None if veiled else path, self._pictured, compact=True,
            start=max(0.0, cut.stops - BEFORE_CUT) if cut else
            listen_from(problems[0].spans[0]) if problems else
            listen_from(seen[0]) if seen else 0.0)
        self.listener.playing_here = self.window.only
        self.listener.show_sound(
            self.page.db.levels(uuid) or b'', sound if sound is not None
            and sound.tracks else Sound(media.duration or 0.0), problems, cut,
            seen)
        holder = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                             css_classes=['check-player'])
        holder.append(self.listener)
        self.box.append(holder)

    def _add_others(self) -> None:
        """The other recordings of this moment, to be heard instead."""
        view = self.checks.sounds
        problems = view.problems(self.uuid)
        others = view.others(self.uuid)
        switches: list[Gtk.ToggleButton] = []
        if not others and problems and problems[0].kind == 'silent':
            near = view.by_clock(self.uuid)         # not comparable
            if near:
                self.box.append(Gtk.Label(
                    label=_('Perhaps also in %s') % ', '.join(
                        Path(m.rel_path).name for m in near[:3]),
                    xalign=0, wrap=True, css_classes=['caption']))

        def switched(button: Gtk.ToggleButton, path: Path,
                     offset: float) -> None:
            if button.get_active():
                for other in switches:
                    if other is not button:
                        other.set_active(False)
                self.listener.compare(path, offset)
            elif not any(b.get_active() for b in switches):
                self.listener.compare(None)

        for media, offset, good in others:
            line = Gtk.Box(spacing=8)
            line.append(Gtk.Image(
                icon_name='object-select-symbolic' if good
                else 'dialog-information-symbolic',
                css_classes=['success'] if good else ['dim-label']))
            line.append(Gtk.Label(
                label=(_('Good sound in %s') if good
                       else _('Also in %s')) % Path(media.rel_path).name,
                xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                css_classes=['caption']))
            path = self.window.path_of(media.uuid)
            if path is not None and self.listener is not None and \
                    self.listener.path is not None:
                button = Gtk.ToggleButton(
                    label=_('Compare'), valign=Gtk.Align.CENTER,
                    tooltip_text=_('Hear this one instead'))
                button.connect('toggled', switched, path, offset)
                line.append(button)
                switches.append(button)
            self.box.append(line)

    # -- what can be done -------------------------------------------------

    def _add_actions(self) -> None:
        uuid, window = self.uuid, self.window

        def add(label: str, action, *classes: str) -> None:
            button = Gtk.Button(label=label, css_classes=list(classes))
            button.connect('clicked', lambda _b: action())
            self.actions.append(button)

        self._decisions(add)
        show = Gtk.Button(icon_name='go-next-symbolic', css_classes=['flat'],
                          tooltip_text=_('Show in Media'))
        show.connect('clicked', lambda _b: window.show_in_media(uuid))
        self.actions.append(show)
        self.set_narrow(window.narrow)

    def _again(self) -> None:
        if self.media.note == NOT_NOTE:
            self.page.set_note(self.item, FOUND,
                               parse(self.media.note_read))
        if self.checks.decided(self.uuid):
            self.window.decide(self.uuid, '')

    def _decisions(self, add: Callable) -> None:
        checks, uuid, window = self.checks, self.uuid, self.window
        if self.media.veiled and self.media.kind == VIDEO and \
                uuid not in window.unveiled:
            add(_('Show it'), lambda: window.unveil(uuid))
        if uuid not in window.waiting:
            if checks.decided(uuid) or self.media.note == NOT_NOTE:
                add(_('Check it again'), self._again)
            if self.media.note == NOTE:
                add(_('Check the names…'), lambda: open_notes(
                    self.page, [self.item], window))
            return
        problems = checks.open_problems(uuid)
        good = next((m for m, _offset, fine in checks.sounds.others(uuid)
                     if fine), None) if problems else None
        if good is not None:
            add(_('%s is enough') % Path(good.rel_path).stem,
                lambda: window.decide(uuid, OTHER), 'suggested-action')
        if uuid in checks.broken or checks.bad_video(uuid) is not None or \
                problems or checks.odd(uuid) or checks.looks(uuid):
            add(_('It is fine'), lambda: window.decide(uuid, FINE))
        if problems:
            add(_('Record again…'),
                lambda: record_again(self.page, self.media, window))
        if uuid in checks.broken:
            if self.window.path_of(uuid) is not None:
                add(_('Replace…'), lambda: window.replace(self.item))
        if uuid in checks.notes:
            add(_('Check the names…'),
                lambda: open_notes(self.page, [self.item], window),
                'suggested-action')
            add(_('Not a note'), lambda: window.refuse_note(self.item))


class ChecksWindow(Adw.Window):
    """The media of a project to check, on one page."""

    __gtype_name__ = 'CarnetChecksWindow'

    def __init__(self, page, uuid: str = ''):
        super().__init__(transient_for=page.window, modal=False,
                         application=page.window.get_application(),
                         title=_('Checks'))
        self.page = page
        self.app = page.window.get_application()
        self.service = page.sounds
        self.app.guard.watch(self)
        remember_size(self, page.db, 'checks_window', first_width=WIDTH)
        self.checks = Checks(page)
        self.items: dict = {}               # uuid -> as Media shows it
        self.waiting: set[str] = set()
        self.unveiled: set[str] = set()     # shown until it is closed
        self._asked = uuid                  # shown, whatever it is
        self._state, self._kind = WAITING, ''   # of the bar
        self._rows: dict[str, tuple[tuple, CheckRow]] = {}
        self._shown: dict | None = None
        self._filling = True        # until there is something to show
        self._together: dict[str, list[str]] = {}
        self._said: Adw.Toast | None = None
        self._last: Listener | None = None  # what the space bar plays
        self.narrow = False
        self.set_size_request(LEAST, 360)
        small = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(
            f'max-width: {NARROW}sp'))
        small.connect('apply', lambda _b: self._set_narrow(True))
        small.connect('unapply', lambda _b: self._set_narrow(False))
        self.add_breakpoint(small)

        self.heading = Adw.WindowTitle(title=_('Checks'))
        # Those never checked: they could be bad too.
        self.unknown = Gtk.Box(spacing=12)
        self.unknown_said = Gtk.Label(xalign=0, wrap=True, hexpand=True,
                                      css_classes=['dim-label'])
        self.ask_more = Gtk.Button(valign=Gtk.Align.CENTER)
        self.ask_more.connect('clicked', self._on_ask)
        self.unknown.append(self.unknown_said)
        self.unknown.append(self.ask_more)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=24)
        inside = self.inside = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=12,
            margin_bottom=12, margin_start=12, margin_end=12)
        for part in (self.unknown, self.body):
            inside.append(part)
        self.scroll = Gtk.ScrolledWindow(
            child=inside, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.stack = Gtk.Stack()
        self.stack.add_named(self.scroll, 'checks')
        self.nothing = Adw.StatusPage()
        self.stack.add_named(self.nothing, 'nothing')
        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(Adw.HeaderBar(title_widget=self.heading))
        view.add_top_bar(self._bar())
        self.toasts = Adw.ToastOverlay(child=view)
        self.set_content(self.toasts)

        self.ask = Gtk.Button(halign=Gtk.Align.CENTER, visible=False,
                              css_classes=['pill', 'suggested-action'])
        self.ask.connect('clicked', self._on_ask)
        self.nothing.set_child(self.ask)
        for service in (self.service, page.videos, page.photos):
            if service is not None:
                follow(self, service, 'changed', self._on_changed)
        self.connect('close-request', self._on_close)
        key = Gtk.EventControllerKey()
        key.connect('key-pressed', self._on_key)
        self.add_controller(key)
        self.reload()
        if uuid:
            self.show_media(uuid)

    def _set_narrow(self, narrow: bool) -> None:
        self.narrow = narrow
        for _state, row in self._rows.values():
            row.set_narrow(narrow)

    def _on_ask(self, _button) -> None:
        self.page.check_unknown()
        self.reload()           # said at once, the first may be long

    def _on_changed(self, _service, project_uuid: str) -> None:
        if project_uuid in ('', self.page.project.uuid):
            self.reload()

    def path_of(self, uuid: str) -> Path | None:
        item = self.items.get(uuid)
        path = item.path if item is not None else None
        return path if path is not None and path.is_file() else None

    # -- the page ---------------------------------------------------------

    def show_media(self, uuid: str) -> None:
        """Another media is asked for, the window being open."""
        self._asked, self._kind = uuid, ''
        self.reload()
        self._show(SETTLED if uuid in self.checks.settled() else WAITING)
        self._scroll_to(uuid)

    def _busy(self) -> bool:
        page = self.page
        return any(service is not None and service.busy(page.project)
                   for service in (self.service, page.videos, page.photos))

    def reload(self) -> None:
        """What is to check, as it is now; what plays goes on."""
        checks = self.checks = Checks(self.page)
        self.items = {i.media.uuid: i for i in self.page.items()}
        waiting, settled = checks.waiting(), checks.settled()
        self.waiting = set(waiting)
        if not settled:
            self._state = WAITING
        shown = settled if self._state == SETTLED else waiting
        self._fill_bar(len(waiting), len(settled),
                       [checks.media[uuid].kind for uuid in shown])
        if self._kind:
            shown = [u for u in shown if checks.media[u].kind == self._kind]
        # One that is fine can still be looked at.
        if self._asked and self._state == WAITING and not self._kind and \
                self._asked not in {*waiting, *settled} and \
                checks.known(self._asked):
            shown.insert(0, self._asked)
        busy, left = self._busy(), checks.unchecked(self.page)
        self.heading.set_subtitle(
            _('Checking the others…') if busy else ngettext(
                '%d not checked yet', '%d not checked yet', left) % left
            if left else '')
        self._say_nothing(busy, left)
        now = {uuid: self._as_now(uuid) for uuid in shown}
        self.stack.set_visible_child_name('checks' if shown else 'nothing')
        if now == self._shown:
            return
        self._shown = now
        self._fill(now)

    # -- the bar ----------------------------------------------------------

    def _bar(self) -> Gtk.Widget:
        """What is to check or already checked, and of which kind."""
        self.states = Adw.ToggleGroup()
        for name in (WAITING, SETTLED):
            self.states.add(Adw.Toggle(name=name))
        self.states.connect('notify::active-name', lambda group, _p:
                            self._show(group.get_active_name()))
        self.kinds = Adw.ToggleGroup(hexpand=True, halign=Gtk.Align.END)
        self.kinds.add(Adw.Toggle(name=ALL, label=_('All')))
        for kind in KINDS:
            self.kinds.add(Adw.Toggle(name=kind))
        self.kinds.connect('notify::active-name', lambda group, _p:
                           self._on_kind(group.get_active_name()))
        bar = self.bar = Gtk.Box(spacing=12, margin_top=6, margin_bottom=6,
                                 margin_start=12, margin_end=12)
        bar.append(self.states)
        bar.append(self.kinds)
        return bar

    def _fill_bar(self, waiting: int, settled: int,
                  shown: list[str]) -> None:
        """`shown`: the kind of each media there, whatever is chosen."""
        self._filling = True
        self.bar.set_visible(bool(waiting or settled))
        for name, text in (
                (WAITING, _('To check %d') % waiting),
                (SETTLED, _('Already checked %d') % settled)):
            self.states.get_toggle_by_name(name).set_label(text)
        self.states.get_toggle_by_name(SETTLED).set_enabled(settled > 0)
        self.states.set_active_name(self._state)
        if self._kind not in shown:
            self._kind = ''
        for kind, text in ((PHOTO, _('Photos %d')), (VIDEO, _('Videos %d')),
                           (AUDIO, _('Sounds %d'))):
            toggle = self.kinds.get_toggle_by_name(kind)
            toggle.set_label(text % shown.count(kind))
            toggle.set_enabled(kind in shown)
        # Nothing to choose from a single kind.
        self.kinds.set_visible(len(set(shown)) > 1)
        self.kinds.set_active_name(self._kind or ALL)
        self._filling = False

    def _show(self, state: str) -> None:
        if self._filling or state == self._state:
            return
        self._state, self._kind = state, ''
        self.reload()
        self._to_top()

    def _on_kind(self, kind: str) -> None:
        """Only this kind, or all of them."""
        kind = '' if kind == ALL else kind
        if self._filling or kind == self._kind:
            return
        self._kind = kind
        self.reload()
        self._to_top()

    def _to_top(self) -> None:
        GLib.idle_add(lambda: self.scroll.get_vadjustment().set_value(0))

    # -- the days ---------------------------------------------------------

    def _as_now(self, uuid: str) -> tuple:
        checks, media = self.checks, self.checks.media[uuid]
        view = checks.sounds
        return (uuid, view.problems(uuid), view.others(uuid),
                view.state(uuid), checks.damaged(uuid), checks.fine(uuid),
                uuid in checks.broken, checks.accepted.get(uuid),
                checks.differs.get(uuid),
                checks.usual if uuid in checks.differs else '',
                media.note, media.note_read,
                media.day, media.captured_at, media.place, media.veiled,
                checks.videos[uuid].looks if uuid in checks.videos else None,
                uuid in self.unveiled, self.path_of(uuid),
                who(self.page, media))

    def _alike(self, uuids: Iterable[str]) -> dict[str, list[str]]:
        """The videos shown in one row, by the first of them: those of a
        day with the same other settings, and nothing else to check."""
        checks, found = self.checks, {}
        for uuid in uuids:
            if uuid in checks.differs and uuid != self._asked and \
                    uuid not in checks.broken and \
                    checks.damaged(uuid) is None and \
                    not checks.wrong_looks(uuid) and \
                    not checks.sounds.problems(uuid):
                found.setdefault((checks.media[uuid].day,
                                  checks.differs[uuid]), []).append(uuid)
        return {alike[0]: alike for alike in found.values()
                if len(alike) >= ALIKE}

    def _fill(self, now: dict[str, tuple]) -> None:
        checks = self.checks
        place = self.scroll.get_vadjustment().get_value()
        # The rows that did not change stay as they are, playing or not.
        rows = {}
        self._together = self._alike(now)
        alike = {u for uuids in self._together.values() for u in uuids}
        for uuid, state in now.items():
            if uuid in alike:
                continue
            known = self._rows.pop(uuid, None)
            rows[uuid] = known if known is not None and \
                known[0] == state else (state, CheckRow(self, uuid))
            if known is not None and known is not rows[uuid]:
                self._let_go(known[1])
        for _state, row in self._rows.values():
            self._let_go(row)
        self._rows = rows
        for _state, row in rows.values():
            if row.get_parent() is not None:
                row.get_parent().remove(row)
        clear_box(self.body)
        by_day: dict[str, list[str]] = {}
        for uuid in now:
            by_day.setdefault(checks.media[uuid].day or '', []).append(uuid)
        for day in sorted(by_day, key=lambda d: (not d, d)):
            self._add_day(day, by_day[day])
        GLib.idle_add(lambda: self.scroll.get_vadjustment().set_value(place))

    def _let_go(self, row: CheckRow) -> None:
        if row.listener is not None:
            if self._last is row.listener:
                self._last = None
            row.listener.close()

    def _day_name(self, day: str) -> str:
        project = self.page.project
        return day_label(day or None, project.start_date, project.end_date)

    def _add_day(self, day: str, uuids: list[str]) -> None:
        part = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        part.append(Gtk.Label(label=self._day_name(day), xalign=0,
                              css_classes=['title-3']))
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                           css_classes=['boxed-list'])
        for uuid in uuids:
            if uuid in self._rows:
                rows.append(self._rows[uuid][1])
            elif uuid in self._together:
                rows.append(AlikeRow(self, self._together[uuid]))
        part.append(rows)
        self.body.append(part)

    def _scroll_to(self, uuid: str) -> None:
        if uuid in self._rows:
            self._scroll_to_widget(self._rows[uuid][1])

    def _scroll_to_widget(self, widget: Gtk.Widget) -> None:
        def go() -> bool:
            found, area = widget.compute_bounds(self.inside)
            if found:
                self.scroll.get_vadjustment().set_value(
                    area.get_y())
            return GLib.SOURCE_REMOVE
        GLib.timeout_add(60, go)        # once it has a place

    def _say_nothing(self, busy: bool, left: int) -> None:
        """What the window shows without anything to check, and above the
        rest the ones (`left`) never checked."""
        say, view = self.nothing, self.checks.sounds
        here = min(left, len(self.page.unchecked_here()))
        away = ngettext('%d file away or unreadable',
                        '%d files away or unreadable',
                        left - here) % (left - here) if left > here else ''
        for button in (self.ask, self.ask_more):
            button.set_visible(here > 0 and not busy)
            button.set_label(ngettext('Check %d file', 'Check %d files',
                                      here) % here)
        self.unknown.set_visible(
            left > 0 and not busy and self._state == WAITING)
        self.unknown_said.set_label(away or _('Not checked yet'))
        total = len(view.media) + len(self.checks.photos)
        if busy:
            say.set_icon_name('view-refresh-symbolic')
            say.set_title(_('Checking…'))
            say.set_description(_('%d left') % left)
            return
        if not total:
            say.set_icon_name('object-select-symbolic')
            say.set_title(_('Nothing to check'))
            say.set_description(_('No media yet'))
            return
        if view.media and not self.service.ready():
            say.set_icon_name('dialog-information-symbolic')
            say.set_title(_('Cannot check'))
            say.set_description(
                _('ffmpeg and numpy are needed'))
            return
        done = total - left
        say.set_icon_name('object-select-symbolic' if done
                          else 'dialog-information-symbolic')
        say.set_title(_('Nothing left to check') if done
                      else _('Not checked yet'))
        said = [ngettext('%d file checked', '%d files checked',
                         done) % done] \
            if done else []
        say.set_description(' · '.join([*said, away] if away else said))

    # -- what is decided --------------------------------------------------

    def show_in_media(self, uuid: str) -> None:
        self.page.window.stack.set_visible_child_name('media')
        self.page.select_uuid(uuid)
        self.page.window.present()

    def unveil(self, uuid: str) -> None:
        self.unveiled.add(uuid)
        self.reload()

    def replace(self, item) -> None:
        """Ask for a good copy of a damaged file, wherever it is."""
        dialog = Gtk.FileDialog(
            title=_('A good copy of %s') % (
                item.media.original_name or Path(item.media.rel_path).name))
        dialog.open(self, None, lambda source, result:
                    self._on_copy(source, result, item))

    def _on_copy(self, dialog, result, item) -> None:
        try:
            chosen = dialog.open_finish(result).get_path()
        except GLib.Error:
            return
        if not chosen:
            return
        uuid, copy = item.media.uuid, Path(chosen)
        self.page.replace_file(uuid, copy, self.say, lambda: confirm(
            self, _('Not the imported file'),
            _('Use it anyway? The damaged file goes to the trash.'),
            _('Replace anyway'), lambda: self.page.replace_file(
                uuid, copy, self.say, forced=True)))

    def say(self, text: str) -> None:
        if self._said is not None:
            self._said.dismiss()        # not true any more
        self._said = Adw.Toast(title=text)
        self.toasts.add_toast(self._said)

    def refuse_note(self, item) -> None:
        read = parse(item.media.note_read)
        self.page.set_note(item, NOT_NOTE, read)    # if checked again
        toast = Adw.Toast(title=_('Not a note'), button_label=_('Undo'))
        toast.connect('button-clicked', lambda _t: self.page.set_note(
            item, FOUND, read))
        self.toasts.add_toast(toast)

    def decide(self, uuid: str, state: str) -> None:
        """For its sound and its pictures alike ('': both are to check
        again)."""
        checks, project = self.checks, self.page.project
        kind = checks.media[uuid].kind
        pictures = (checks.damaged(uuid) is not None or
                    uuid in checks.differs or
                    bool(checks.wrong_looks(uuid))) and \
            state in ('', FINE)
        broken = state == FINE and uuid in checks.broken

        def settle(sound: str, fine: bool) -> None:
            if pictures:
                (self.page.photos if kind == PHOTO else
                 self.page.videos).decide(project, uuid, fine)
            if kind in (AUDIO, VIDEO):
                self.service.decide(project, uuid, sound)

        if state:
            if self._asked == uuid:
                self._asked = ''
            before = checks.sounds.state(uuid), checks.fine(uuid)
            restore = self.page.accept_file(uuid) if broken else None
            toast = Adw.Toast(title=_('No longer to check'),
                              button_label=_('Undo'))
            toast.connect('button-clicked', lambda _t: (
                restore() if restore is not None else None,
                settle(*before), self.show_media(uuid)))
            self.toasts.add_toast(toast)
        if not state and uuid in checks.accepted:
            self.page.refuse_file(uuid)
        settle(state if not state or checks.open_problems(uuid)
               else checks.sounds.state(uuid), bool(state))
        self.reload()

    def decide_alike(self, uuids: list[str], fine: bool = True) -> None:
        videos, project = self.page.videos, self.page.project
        if not fine:
            videos.decide_all(project, uuids, False)
            return
        toast = Adw.Toast(title=_('No longer to check'),
                          button_label=_('Undo'))
        toast.connect('button-clicked', lambda _t: videos.decide_all(
            project, uuids, False))
        self.toasts.add_toast(toast)
        videos.decide_all(project, uuids, True)

    # -- playing ----------------------------------------------------------

    def only(self, listener: Listener) -> None:
        """One plays: the others stop."""
        self._last = listener
        for _state, row in self._rows.values():
            row.played(row.listener is listener)

    def _on_key(self, _controller, keyval, _code, _state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return Gdk.EVENT_STOP
        if keyval == Gdk.KEY_space and self._last is not None and \
                not isinstance(self.get_focus(), Gtk.Button):
            self._last.toggle()
            return Gdk.EVENT_STOP
        return Gdk.EVENT_PROPAGATE

    def _on_close(self, _window) -> bool:
        for _state, row in self._rows.values():
            self._let_go(row)
        return GLib.SOURCE_REMOVE
