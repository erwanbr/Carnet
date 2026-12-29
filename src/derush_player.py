# derush_player.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""An interview in Derush: played, with the sentences on its right. A
sentence is kept or left, a marker is put where it plays, and the sound
of the recorder is placed under that of the camera."""

from __future__ import annotations

import shutil
import tempfile
import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Gdk, GLib, Gtk, Pango

from . import rushes
from .checks_window import LET_GO, Player, who
from .db import AUDIO, VIDEO
from .derush_widgets import Strip
from .media import duration_text
from .panel_widgets import small_picture
from .rushes import KEPT, LEFT, Marker, Shift
from .widgets import clear_box, veil, wrap_box

BACK = 5.0                  # seconds, with J and L
SAME_MARKER = 0.2           # seconds: the same one, set twice


def key_button(key: str, label: str, *classes: str) -> Gtk.Button:
    """A button that shows its key."""
    box = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
    box.append(Gtk.Label(label=key, css_classes=['derush-key']))
    box.append(Gtk.Label(label=label, ellipsize=Pango.EllipsizeMode.END))
    return Gtk.Button(child=box, hexpand=True, focus_on_click=False,
                      css_classes=['derush-action', *classes])


class SentenceRow(Gtk.ListBoxRow):
    __gtype_name__ = 'CarnetSentenceRow'

    def __init__(self, start: float, end: float, text: str, speaker: str):
        super().__init__(css_classes=['derush-sentence'])
        self.start, self.end = start, end
        self.text = text
        self.flags = wrap_box(4, 4)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=6, margin_bottom=6, margin_start=10,
                      margin_end=10)
        if speaker:
            box.append(Gtk.Label(label=speaker, xalign=0, css_classes=[
                'caption', 'dim-label']))
        box.append(self.flags)
        box.append(Gtk.Label(label=text, xalign=0, wrap=True,
                             wrap_mode=Pango.WrapMode.WORD_CHAR))
        self.set_child(box)


class InterviewPage(Gtk.Box):
    """`window`: the Derush window, which keeps what is chosen."""

    __gtype_name__ = 'CarnetInterviewPage'

    def __init__(self, window, uuid: str):
        super().__init__(spacing=14, margin_start=14, margin_end=14,
                         margin_bottom=14, margin_top=4)
        self.window, self.uuid = window, uuid
        self.item = window.items[uuid]
        self.media = self.item.media
        self.rush = window.rush(uuid)
        self.path = window.path_of(uuid)
        self.player: Player | None = None
        self._current: SentenceRow | None = None
        self._closed = False
        self._playing_excerpt: Gtk.MediaFile | None = None
        self._folder = ''           # of the excerpts, removed at the end
        self._placing = False
        self.mate = window.mate_of(uuid)    # (media, offset) of the recorder
        view = window.view
        sound = view.sound(uuid)
        self.length = self.media.duration or \
            (sound.duration if sound is not None else 0.0) or 0.01

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       hexpand=True)
        left.append(self._picture())
        self.strip = Strip(34, True, self.seek)
        left.append(self.strip)
        self.clock = Gtk.Label(css_classes=['numeric', 'dim-label'],
                               xalign=0)
        self.sync = Gtk.Box(spacing=8)
        line = Gtk.Box(spacing=12)
        line.append(self.clock)
        self.sync.set_hexpand(True)
        self.sync.set_halign(Gtk.Align.END)
        line.append(self.sync)
        left.append(line)
        keys = Gtk.Box(spacing=8, homogeneous=True)
        self.play_button = key_button(_('Space'), _('Play'))
        self.marker_button = key_button('M', _('Marker'), 'marker')
        for button, action in (
                (key_button('←', _('Leave')), self.leave),
                (self.play_button, self.toggle),
                (self.marker_button, self.mark),
                (key_button('→', _('Keep'), 'keep'), self.keep)):
            button.connect('clicked', lambda _b, a=action: a())
            keys.append(button)
        left.append(keys)
        self.append(left)
        self.append(self._words())
        self._show_strip()
        self.refresh()
        self._show_sync()
        self._at(0.0)
        if self.path is not None and not self._hidden():
            self._open()
        self._place()

    # -- the picture ------------------------------------------------------

    def _hidden(self) -> bool:
        return self.media.veiled and self.uuid not in self.window.unveiled

    def _picture(self) -> Gtk.Widget:
        self.frame = Gtk.Overlay(vexpand=True, css_classes=['derush-screen'],
                                 overflow=Gtk.Overflow.HIDDEN)
        self.still = small_picture(self.item, 320, 180)
        self.still.set_valign(Gtk.Align.FILL)
        if self.media.kind == VIDEO:
            self.frame.set_child(self.still)
        else:
            self.frame.set_child(Gtk.Image(
                icon_name='audio-input-microphone-symbolic', pixel_size=64,
                css_classes=['dim-label'], height_request=120))
        self.picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN, visible=False,
            css_classes=['media-preview', 'letterbox'])
        self.frame.add_overlay(self.picture)
        if self.path is None:
            self.frame.add_overlay(Gtk.Label(
                label=_('Not on this computer'), halign=Gtk.Align.CENTER,
                valign=Gtk.Align.CENTER, css_classes=['osd', 'derush-said']))
        elif self._hidden():
            show = Gtk.Button(label=_('Show it'), halign=Gtk.Align.CENTER,
                              valign=Gtk.Align.CENTER, css_classes=['pill'])
            show.connect('clicked', self._unveil)
            self.frame.add_overlay(show)
        return self.frame

    def _unveil(self, button: Gtk.Button) -> None:
        self.window.unveiled.add(self.uuid)
        self.frame.remove_overlay(button)
        veil(self.still, False)
        self._open()

    def _open(self) -> None:
        self.player = Player(self.path, self._at, self._changed)
        if self.media.kind == VIDEO:
            self.player.stream.connect(
                'invalidate-size', lambda _s: self._show_picture())

    def _show_picture(self, stream=None) -> None:
        stream = stream or (self.player and self.player.stream)
        if stream and stream.get_intrinsic_width() > 0:
            self.picture.set_paintable(stream)
            self.picture.set_visible(True)

    # -- playing ----------------------------------------------------------

    def _at(self, seconds: float) -> None:
        self.strip.set_position(seconds)
        self.clock.set_label(
            f'{duration_text(seconds)} / {duration_text(self.length)}')
        if self._current is not None and \
                self._current.start <= seconds < self._current.end:
            return
        row = next((r for r in self.rows
                    if r.start - 0.05 <= seconds < r.end), None)
        if row is not None and row is not self._current:
            self._select(row)

    def _changed(self) -> None:
        self.play_button.get_child().get_last_child().set_label(
            _('Pause') if self.player and self.player.playing else _('Play'))

    def position(self) -> float:
        return self.strip.position or 0.0

    def seek(self, seconds: float) -> None:
        self._stop_excerpt()
        seconds = max(0.0, min(seconds, self.length))
        self._at(seconds)
        if self.player is not None:
            self.player.play(seconds)

    def toggle(self) -> None:
        self._stop_excerpt()
        if self.player is None:
            return
        if self.player.playing:
            self.player.pause()
        elif self.player.stream.get_ended():
            self.player.play(0.0)
        else:
            self.player.play(self.position())

    # -- the sentences ----------------------------------------------------

    def _words(self) -> Gtk.Widget:
        self.rows: list[SentenceRow] = []
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['derush-words'])
        self.list.connect('row-activated',
                          lambda _l, row: self.seek(row.start)
                          if isinstance(row, SentenceRow) else None)
        said = self.window.db.transcript(self.uuid)
        names = self.window.speaker_names(said) if said is not None else []
        before = ''
        for (start, end, text), name in zip(said.parts() if said else (),
                                            names):
            row = SentenceRow(start / 1000, max(end, start + 1) / 1000,
                              text.strip(), name if name != before else '')
            before = name
            self.rows.append(row)
            self.list.append(row)
        self.scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True,
            child=self.list, css_classes=['card'], width_request=300)
        return self.scroll

    def _select(self, row: SentenceRow) -> None:
        if self._current is not None:
            self._current.remove_css_class('now')
        self._current = row
        row.add_css_class('now')
        found, area = row.compute_bounds(self.list)
        if found:
            place = self.scroll.get_vadjustment()
            top, page = place.get_value(), place.get_page_size()
            if area.get_y() < top or \
                    area.get_y() + area.get_height() > top + page:
                place.set_value(area.get_y() - page / 3)

    def _step(self, by: int) -> None:
        """The next or the previous sentence."""
        if not self.rows:
            self.seek(self.position() + by * BACK)
            return
        now = self.position()
        index = self.rows.index(self._current) if self._current else next(
            (i for i, r in enumerate(self.rows) if r.start > now),
            len(self.rows)) - (by > 0)
        if 0 <= index + by < len(self.rows):
            self._select(self.rows[index + by])
            self.seek(self.rows[index + by].start)

    def refresh(self) -> None:
        """What is chosen, as it is now."""
        rush = self.rush
        names = self.window.marker_names()
        self.strip.show_choice(rush.passages, rush.markers, names)
        for row in self.rows:
            for name, on in (('kept', rushes.holds(rush.passages, row.start,
                                                   row.end)),):
                (row.add_css_class if on else row.remove_css_class)(name)
            clear_box(row.flags)
        for index, marker in enumerate(rush.markers):
            row = next((r for i, r in enumerate(self.rows)
                        if marker.at < r.end or i == len(self.rows) - 1),
                       None)
            if row is not None:
                row.flags.append(self._flag(index, marker, names))
        for row in self.rows:
            row.flags.set_visible(row.flags.get_first_child() is not None)
        if not self.rows:
            self._list_choices(names)

    def _list_choices(self, names: list[str]) -> None:
        """Without a transcript: the passages and the markers, by time."""
        clear_box(self.list)
        told: list[tuple[float, Gtk.Widget]] = [
            (m.at, self._flag(i, m, names))
            for i, m in enumerate(self.rush.markers)]
        for start, end in self.rush.passages:
            line = Gtk.Box(spacing=6)
            line.append(Gtk.Label(
                label=f'{duration_text(start)} – {duration_text(end)}',
                css_classes=['numeric'], hexpand=True, xalign=0))
            remove = Gtk.Button(icon_name='user-trash-symbolic',
                                css_classes=['flat'],
                                tooltip_text=_('Remove'))
            remove.connect('clicked', lambda _b, a=start, b=end:
                           self._choose(rushes.drop(self.rush.passages,
                                                    a, b)))
            line.append(remove)
            told.append((start, line))
        for at, widget in sorted(told, key=lambda t: t[0]):
            widget.set_halign(Gtk.Align.FILL if isinstance(widget, Gtk.Box)
                              else Gtk.Align.START)
            row = Gtk.ListBoxRow(child=widget, activatable=False)
            self.list.append(row)
        if not told:
            self.list.append(Gtk.ListBoxRow(activatable=False, child=Gtk.Label(
                label=_('Not transcribed\nI and O: start and end of a '
                        'passage'), wrap=True, margin_top=24,
                margin_bottom=24, justify=Gtk.Justification.CENTER,
                css_classes=['dim-label'])))

    # -- keeping ----------------------------------------------------------

    def _choose(self, passages: list[tuple[float, float]]) -> None:
        self.rush.passages = passages
        self.window.save(self.uuid)
        self.refresh()

    def keep(self) -> None:
        """This sentence, then the next one."""
        row = self._current
        if row is None:
            if not self.rows:
                self.window.toast(_('I and O: start and end of a passage'))
            return
        self._choose(rushes.keep(self.rush.passages, row.start, row.end))
        self._step(1)

    def leave(self) -> None:
        row = self._current
        if row is None:
            return
        if rushes.holds(self.rush.passages, row.start, row.end):
            self._choose(rushes.drop(self.rush.passages, row.start,
                                     row.end))
        self._step(1)

    def set_end(self, last: bool) -> None:
        """I and O: a passage from here, then to here."""
        now = self.position()
        if not last:
            self._begin = now
            self.window.toast(_('From %s') % duration_text(now))
            return
        begin = getattr(self, '_begin', None)
        if begin is None or begin >= now:
            self.window.toast(_('I first: where it starts'))
            return
        self._begin = None
        self._choose(rushes.keep(self.rush.passages, begin, now))

    def done(self) -> str:
        """What the interview becomes once seen."""
        return KEPT if self.rush.passages or self.rush.markers else LEFT

    # -- the markers ------------------------------------------------------

    def _flag(self, index: int, marker: Marker,
              names: list[str]) -> Gtk.Widget:
        flag = Gtk.Button(
            label=marker.name or duration_text(marker.at),
            valign=Gtk.Align.CENTER, tooltip_text=_('Rename or remove'),
            css_classes=['derush-flag',
                         rushes.colour_of(marker.name, names)])
        flag.connect('clicked', lambda button: self._ask_name(
            button, marker, False))
        return flag

    def mark(self) -> None:
        self._stop_excerpt()
        resume = self.player is not None and self.player.playing
        if resume:
            self.player.pause()
        self._ask_name(self.marker_button, Marker(self.position()), True,
                       resume)

    def _ask_name(self, over: Gtk.Widget, marker: Marker, new: bool,
                  resume: bool = False) -> None:
        entry = Gtk.Entry(text=marker.name, placeholder_text=_('Marker'),
                          activates_default=False, width_chars=24)
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        line = Gtk.Box(spacing=6)
        line.append(entry)
        if not new:
            remove = Gtk.Button(icon_name='user-trash-symbolic',
                                tooltip_text=_('Remove'),
                                css_classes=['flat'])
            line.append(remove)
        box.append(line)

        def settle(name: str) -> None:
            marker.name = ' '.join(name.split())[:200]
            if new:
                self.rush.markers = [
                    m for m in self.rush.markers if m.name != marker.name
                    or abs(m.at - marker.at) >= SAME_MARKER]
                self.rush.markers.append(marker)
                self.rush.markers.sort(key=lambda m: m.at)
            popover.popdown()
            changed()

        def changed() -> None:
            self.window.save(self.uuid)
            self.refresh()

        def closed(_popover) -> None:
            GLib.idle_add(popover.unparent)
            if resume and self.player is not None and not self._closed:
                self.player.play()

        used = wrap_box(4, 4)
        known = self.window.marker_names()
        for name in known[-12:]:
            chip = Gtk.Button(label=name, css_classes=[
                'derush-flag', rushes.colour_of(name, known)])
            chip.connect('clicked', lambda _b, n=name: settle(n))
            used.append(chip)
        if known:
            box.append(used)
        entry.connect('activate', lambda e: settle(e.get_text()))
        if not new:
            def take_away(_button) -> None:
                self.rush.markers.remove(marker)
                popover.popdown()
                changed()
            remove.connect('clicked', take_away)
        popover.set_child(box)
        popover.set_parent(self if not new else over)
        if not new:         # the flag itself is drawn again
            found, area = over.compute_bounds(self)
            if found:
                place = Gdk.Rectangle()
                place.x, place.y = int(area.get_x()), int(area.get_y())
                place.width = int(area.get_width())
                place.height = int(area.get_height())
                popover.set_pointing_to(place)
        popover.connect('closed', closed)
        popover.popup()
        entry.grab_focus()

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
        clear_box(self.sync)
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
        told = Gtk.Box(spacing=6, css_classes=[style],
                       tooltip_text=Path(media.rel_path).name)
        told.append(Gtk.Image(icon_name=icon))
        told.append(Gtk.Label(label=text,
                              ellipsize=Pango.EllipsizeMode.END))
        self.sync.append(told)
        if self._placing or self.path is None or \
                self.window.path_of(media.uuid) is None:
            return
        if self.media.kind == VIDEO:
            hear = Gtk.Button(label=_('Check'), focus_on_click=False,
                              tooltip_text=_('Hear the recorder on the '
                                             'picture'))
            hear.connect('clicked', lambda _b: self._hear())
            self.sync.append(hear)
        nudge = Gtk.Box(css_classes=['linked'])
        for label, by, tip in (('−1', -1, _('Recorder one frame earlier')),
                               ('+1', 1, _('Recorder one frame later'))):
            button = Gtk.Button(label=label, tooltip_text=tip,
                                focus_on_click=False)
            button.connect('clicked', lambda _b, n=by: self._nudge(n))
            nudge.append(button)
        self.sync.append(nudge)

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
            stream.pause()
            self._show_picture()
            GLib.timeout_add(LET_GO, lambda: stream.clear() or False)
        return GLib.SOURCE_REMOVE

    # -- the keys ---------------------------------------------------------

    def on_key(self, keyval: int) -> bool:
        actions = {
            Gdk.KEY_space: self.toggle, Gdk.KEY_k: self.toggle,
            Gdk.KEY_Right: self.keep, Gdk.KEY_Left: self.leave,
            Gdk.KEY_Down: lambda: self._step(1),
            Gdk.KEY_Up: lambda: self._step(-1),
            Gdk.KEY_m: self.mark,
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
    def title(self) -> str:
        return who(self.window.page, self.media)

    @property
    def subtitle(self) -> str:
        return ' · '.join(filter(None, (
            self.media.captured_at[11:16], self.media.place,
            _('Sound') if self.media.kind == AUDIO else '')))
