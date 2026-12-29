# frame_reader.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The frames of a video seen one at a time, each the right one.

A player asked for a moment may show a later frame: in many videos the
frames just before a key frame need the group before it, which was not
read (an « open GOP »). Here the reading starts earlier, its first frames
are not believed, and each other is known by its own time. Those read are
kept a while: the next and the previous ones are then there at once.

All this takes a second or two in 4K: far from there, the nearest key
frame is shown meanwhile, and what is no longer asked is not read.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from gi.repository import Gdk, GLib

from . import speed_stream
from .speed_stream import Gst

LARGEST = 1920              # pixels of the longer side
BEFORE = 1.4                # seconds read before the frame asked
UNSURE = 0.5                # of them: the first may be wrong too
FAR = 1.5                   # seconds: further, it is sought and not read
ON_THE_WAY = 0.8            # seconds: read up to there rather than sought
NEAR = 0.3                  # seconds kept before a frame sought far away
KEPT = 30                   # frames
WAIT = 10 * 1_000_000_000   # ns, for one frame of a slow disk
VIDEO_ONLY = 1              # GstPlayFlags


class FrameReader:
    """`shown` hears, in GTK's thread, the texture of the last frame
    asked (those asked meanwhile are passed over)."""

    def __init__(self, path: Path, shown: Callable[[Gdk.Texture], None]):
        self._path, self._shown = Path(path).absolute(), shown
        self._asked: float | None = None        # not taken yet
        self._heard = threading.Condition()
        self._closed = False
        self._play = self._sink = None
        self._frames: list[tuple[float, Gdk.Texture]] = []
        self._ended = False
        self._sure = 0.0            # seconds: those before are not kept
        threading.Thread(target=self._work, daemon=True).start()

    def ask(self, seconds: float) -> None:
        with self._heard:
            self._asked = seconds
            self._heard.notify()

    def close(self) -> None:
        with self._heard:
            self._closed = True
            self._heard.notify()

    # -- in its own thread --------------------------------------------------

    def _work(self) -> None:
        try:
            while True:
                with self._heard:
                    self._heard.wait_for(
                        lambda: self._closed or self._asked is not None)
                    if self._closed:
                        return
                    at, self._asked = self._asked, None
                if self._is_far(at):
                    self._show(self._key_frame(at))
                    if self._passed(at):
                        continue
                self._show(self.frame(at))
        finally:
            self._shut()

    def _show(self, texture: Gdk.Texture | None) -> None:
        if texture is not None:
            GLib.idle_add(self._tell, texture)

    def _passed(self, at: float) -> bool:
        """Closed, or another place is asked, that this one is not on the
        way to."""
        other = self._asked
        return self._closed or other is not None and \
            not at - NEAR <= other < at + ON_THE_WAY

    def _is_far(self, at: float) -> bool:
        return not self._frames or not \
            self._frames[0][0] - FAR < at < self._frames[-1][0] + FAR

    def _tell(self, texture: Gdk.Texture) -> bool:
        if not self._closed:
            self._shown(texture)
        return GLib.SOURCE_REMOVE

    def _key_frame(self, at: float) -> Gdk.Texture | None:
        """The one nearest to a moment that is read at once."""
        self._frames, self._ended, self._sure = [], False, 0.0
        if self._play is None and not self._open() or \
                not self._play.seek_simple(
                    Gst.Format.TIME, Gst.SeekFlags.FLUSH
                    | Gst.SeekFlags.KEY_UNIT | Gst.SeekFlags.SNAP_NEAREST,
                    int(at * Gst.SECOND)):
            return None
        self._read()
        found, self._frames = self._frames, []
        return found[0][1] if found else None

    def frame(self, at: float) -> Gdk.Texture | None:
        """The one seen at a moment (None: another is wanted now).
        Blocking."""
        far = self._is_far(at)
        for before in (BEFORE, 4 * BEFORE):
            if not (self._frames and self._frames[0][0] <= at
                    < self._frames[-1][0] + FAR) and not self._seek(
                        max(0.0, at - before), at - NEAR
                        if far and before == BEFORE else 0.0):
                return None
            while not self._ended and (
                    not self._frames or self._frames[-1][0] <= at):
                if self._closed or far and self._passed(at):
                    return None
                self._read()
            if self._frames and (self._frames[0][0] <= at or at <= before):
                break
        seen = [t for start, t in self._frames if start <= at]
        return seen[-1] if seen else \
            self._frames[0][1] if self._frames else None

    def _seek(self, at: float, first: float) -> bool:
        """Read from there; `first`: those before are not wanted."""
        self._frames, self._ended = [], False
        self._sure = max(at + UNSURE if at else 0.0, first)
        if self._play is None and not self._open():
            return False
        return self._play.seek_simple(
            Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
            int(at * Gst.SECOND))

    def _not_wanted(self, pad: Gst.Pad, info: Gst.PadProbeInfo
                    ) -> Gst.PadProbeReturn:
        """Dropped before it is made smaller, which takes long too."""
        told, buffer = pad.get_sticky_event(
            Gst.EventType.SEGMENT, 0), info.get_buffer()
        at = told.parse_segment().to_stream_time(
            Gst.Format.TIME, buffer.pts) if told else 0
        if at >= self._sure * Gst.SECOND:
            return Gst.PadProbeReturn.OK
        # Given back while the chip still draws in it, it would be used
        # again too soon and show another moment: to read it is to wait.
        done, seen = buffer.map(Gst.MapFlags.READ)
        if done:
            buffer.unmap(seen)
        return Gst.PadProbeReturn.DROP

    def _read(self) -> None:
        """One more frame, or the end."""
        sample = self._sink.emit('try-pull-sample', WAIT)
        if sample is None:
            self._ended = True
            return
        buffer = sample.get_buffer()
        at = sample.get_segment().to_stream_time(
            Gst.Format.TIME, buffer.pts) / Gst.SECOND
        if at < self._sure:
            return
        shape = sample.get_caps().get_structure(0)
        width, height = shape.get_value('width'), shape.get_value('height')
        size = buffer.get_size()
        self._frames.append((at, Gdk.MemoryTexture.new(
            width, height, Gdk.MemoryFormat.B8G8R8X8,
            GLib.Bytes.new(buffer.extract_dup(0, size)), size // height)))
        del self._frames[:-KEPT]

    def _open(self) -> bool:
        speed_stream.available()
        for chip in speed_stream.by_chip(self._path):
            play = self._play = Gst.ElementFactory.make('playbin')
            seen = speed_stream.picture_sink(chip, LARGEST)
            self._sink = seen.get_by_name('seen')
            # As fast as it is read, and no frame is dropped.
            for name, value in (('sync', False), ('drop', False),
                                ('max-buffers', 2), ('emit-signals', False)):
                self._sink.set_property(name, value)
            seen.get_static_pad('sink').add_probe(
                Gst.PadProbeType.BUFFER, self._not_wanted)
            play.set_property('uri', self._path.as_uri())
            play.set_property('flags', VIDEO_ONLY)
            play.set_property('video-sink', seen)
            play.set_state(Gst.State.PLAYING)
            if play.get_state(WAIT)[0] in (Gst.StateChangeReturn.SUCCESS,
                                           Gst.StateChangeReturn.NO_PREROLL):
                return True
            self._shut()
        return False

    def _shut(self) -> None:
        play, self._play, self._sink = self._play, None, None
        self._frames = []
        if play is not None:
            play.set_state(Gst.State.NULL)
