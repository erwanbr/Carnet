# speed_stream.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A video or a sound played faster, the voices at their own pitch. GTK's
own player has one speed only, and does not bear every video (see
`is_deep`): this one drives GStreamer, and is used as the other (a `Gtk.MediaStream`, seen in a `Gtk.Picture`). The picture is
made smaller before it is copied, so that a 4K film stays light."""

from __future__ import annotations

import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import gi

gi.require_version('Gst', '1.0')
from gi.repository import Gdk, GLib, Gst, Gtk  # noqa: E402

SPEEDS = (1.0, 1.5, 2.0)
LARGEST = 1280              # pixels of a picture's longer side
TICK = 40                   # ms between two times told
SECOND = 1_000_000          # GTK counts in microseconds, Gst in nano
_not_by_chip: set[Path] = set()     # those it could not read
NEEDED = ('playbin', 'scaletempo', 'appsink', 'videoconvertscale')
# The graphics chip makes the picture smaller, for a tenth of the work.
CHIP = 'vapostproc'
SMALLER = 'videoconvertscale n-threads=4'
PICTURE = ('{smaller} ! videoflip video-direction=auto '
           '! capsfilter caps="video/x-raw,format=BGRx,'
           'width=[1,{largest}],height=[1,{largest}],'
           'pixel-aspect-ratio=1/1" ! appsink name=seen max-buffers=1 '
           'drop=true emit-signals=true')


def available() -> bool:
    if not Gst.is_initialized():
        Gst.init(None)
    return all(Gst.ElementFactory.find(name) for name in NEEDED)


@lru_cache(maxsize=2000)
def _colours(path: Path) -> tuple[bool, bool]:
    """Of a video: (more than 8 bits a colour, from 0 to 255 and not from
    16 to 235)."""
    if shutil.which('ffprobe') is None:
        return False, False
    try:
        said = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=pix_fmt,color_range', '-of',
             'default=nw=1:nk=1', str(path)], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=5, check=False).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return False, False
    return (any(depth in said[0] for depth in (b'10', b'12', b'14', b'16'))
            if said else False,
            b'pc' in said or any(b'yuvj' in word for word in said))


def is_deep(path: Path) -> bool:
    """Whether a video has more than 8 bits a colour. GTK (4.24) stops the
    whole program when its own player shows one where one of 8 bits was
    seen: such a video is played here, at any speed."""
    return _colours(path)[0]


def by_chip(path: Path) -> tuple[bool, ...]:
    """How to make its pictures smaller, the best first: by the graphics
    chip (it takes every colour for one from 16 to 235), or not."""
    return (True, False) if path not in _not_by_chip and \
        Gst.ElementFactory.find(CHIP) is not None and \
        not _colours(path)[1] else (False,)


def picture_sink(chip: bool, largest: int = LARGEST) -> Gst.Bin:
    """Where the pictures go, its appsink named « seen »."""
    return Gst.parse_bin_from_description(PICTURE.format(
        smaller=CHIP if chip else SMALLER, largest=largest), True)


class SpeedStream(Gtk.MediaStream, Gdk.Paintable):
    __gtype_name__ = 'CarnetSpeedStream'

    def __init__(self, path: Path, speed: float):
        super().__init__()
        self._path, self._speed = Path(path).absolute(), speed
        self._going, self._sound = False, (False, 1.0)
        self._texture: Gdk.Texture | None = None
        self._size = (0, 0)
        self._rated = False         # the speed is set by the first seek
        self._looking = False       # for a place GTK asked
        self._timer = 0
        available()
        self._open()

    # -- GStreamer --------------------------------------------------------

    def _open(self) -> None:
        self._chip = by_chip(self._path)[0]
        self._play = Gst.ElementFactory.make('playbin')
        self._play.set_property('uri', self._path.as_uri())
        self._play.set_property('audio-filter',
                                Gst.ElementFactory.make('scaletempo'))
        seen = picture_sink(self._chip)
        sink = seen.get_by_name('seen')
        sink.connect('new-sample', self._on_picture, 'pull-sample')
        sink.connect('new-preroll', self._on_picture, 'pull-preroll')
        self._play.set_property('video-sink', seen)
        bus = self._play.get_bus()
        bus.add_signal_watch()
        self._heard = bus.connect('message', self._on_message)
        self._play.set_property('mute', self._sound[0])
        self._play.set_property('volume', self._sound[1])
        self._play.set_state(Gst.State.PLAYING if self._going
                             else Gst.State.PAUSED)

    def _shut(self) -> None:
        play, self._play = self._play, None
        if play is not None:
            bus = play.get_bus()
            bus.disconnect(self._heard)
            bus.remove_signal_watch()
            play.set_state(Gst.State.NULL)

    def _on_picture(self, sink, pull: str) -> Gst.FlowReturn:
        """In GStreamer's thread: one picture, as a texture."""
        sample = sink.emit(pull)
        if sample is None:
            return Gst.FlowReturn.OK
        shape, buffer = sample.get_caps().get_structure(0), \
            sample.get_buffer()
        width, height = shape.get_value('width'), shape.get_value('height')
        size = buffer.get_size()
        texture = Gdk.MemoryTexture.new(
            width, height, Gdk.MemoryFormat.B8G8R8X8,
            GLib.Bytes.new(buffer.extract_dup(0, size)), size // height)
        GLib.idle_add(self._show, texture,
                      priority=GLib.PRIORITY_DEFAULT)
        return Gst.FlowReturn.OK

    def _show(self, texture: Gdk.Texture) -> bool:
        if self._play is None:
            return GLib.SOURCE_REMOVE
        size = texture.get_width(), texture.get_height()
        self._texture = texture
        if size != self._size:
            self._size = size
            self.invalidate_size()
        self.invalidate_contents()
        return GLib.SOURCE_REMOVE

    def _on_message(self, _bus, message) -> None:
        if self._play is None:
            return
        if message.type == Gst.MessageType.ASYNC_DONE:
            if not self._rated:
                self._rated = True
                self._go(0)
            elif not self.is_prepared():
                found, length = self._play.query_duration(Gst.Format.TIME)
                self.stream_prepared(
                    self._play.get_property('n-audio') > 0,
                    self._play.get_property('n-video') > 0, True,
                    length // 1000 if found else 0)
            elif self._looking:
                self._looking = False
                self._tell()
                self.seek_success()
        elif message.type == Gst.MessageType.EOS:
            self._stop_telling()
            if not self.get_ended():
                self.stream_ended()
        elif message.type == Gst.MessageType.ERROR and self._chip and \
                not self.is_prepared():
            # What the processor decodes, the chip may refuse.
            _not_by_chip.add(self._path)
            self._shut()
            self._rated = False
            self._open()
        elif message.type == Gst.MessageType.ERROR:
            self._stop_telling()
            self._play.set_state(Gst.State.NULL)
            if self.get_error() is None:
                self.gerror(message.parse_error()[0])

    def _go(self, at: int) -> bool:
        return self._play.seek(
            self._speed, Gst.Format.TIME,
            Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
            Gst.SeekType.SET, at * 1000, Gst.SeekType.NONE, -1)

    def _tell(self) -> bool:
        found, at = self._play.query_position(Gst.Format.TIME)
        if found and self.is_prepared():
            self.update(at // 1000)
        return GLib.SOURCE_CONTINUE

    def _stop_telling(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    # -- asked by GTK -----------------------------------------------------

    def do_play(self) -> bool:
        if self._play is None:
            return False
        self._going = True
        self._play.set_state(Gst.State.PLAYING)
        if not self._timer:
            self._timer = GLib.timeout_add(TICK, self._tell)
        return True

    def do_pause(self) -> None:
        self._going = False
        self._stop_telling()
        if self._play is not None:
            self._play.set_state(Gst.State.PAUSED)

    def do_seek(self, timestamp: int) -> None:
        self._looking = True
        if self._play is None or not self._go(timestamp):
            self._looking = False
            self.seek_failed()

    def do_update_audio(self, muted: bool, volume: float) -> None:
        self._sound = muted, volume
        if self._play is not None:
            self._play.set_property('mute', muted)
            self._play.set_property('volume', volume)

    def clear(self) -> None:
        """The file is let go (as that of `Gtk.MediaFile`)."""
        self._stop_telling()
        self._shut()

    # -- seen -------------------------------------------------------------

    def do_snapshot(self, snapshot, width: float, height: float) -> None:
        if self._texture is not None:
            self._texture.snapshot(snapshot, width, height)

    def do_get_current_image(self) -> Gdk.Paintable:
        return self._texture or Gdk.Paintable.new_empty(*self._size)

    def do_get_intrinsic_width(self) -> int:
        return self._size[0]

    def do_get_intrinsic_height(self) -> int:
        return self._size[1]

    def do_get_intrinsic_aspect_ratio(self) -> float:
        width, height = self._size
        return width / height if height else 0.0

    def do_get_flags(self) -> Gdk.PaintableFlags:
        return Gdk.PaintableFlags(0)
