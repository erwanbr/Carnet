# thumbnails.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Thumbnails of media, and what GStreamer says about videos and sounds.

Thumbnails belong to the machine: they are kept in the data folder
(`thumbnails/<media uuid>.jpg`) and made again when missing. The functions
here run in worker threads.
"""

from __future__ import annotations

import os
import threading
import time
from array import array
from pathlib import Path

import gi

gi.require_version('GdkPixbuf', '2.0')
gi.require_version('Gst', '1.0')
gi.require_version('GstPbutils', '1.0')
gi.require_version('GstVideo', '1.0')

from gi.repository import (GdkPixbuf, GLib, Gst, GstPbutils,  # noqa: E402
                           GstVideo)

from . import exif, images  # noqa: E402
from .db import PHOTO, VIDEO  # noqa: E402
from .media import waveform_peaks  # noqa: E402

THUMB_SIDE = 480
# Its date: when Carnet began to follow the colours of Adobe RGB photos.
COLOURS_MARK = '.colours'
# Its date: when Carnet began to turn the videos filmed upright.
TURNED_MARK = '.turned'
TIMEOUT = 10 * Gst.SECOND
_init_lock = threading.Lock()


def _init_gst() -> None:
    with _init_lock:
        if not Gst.is_initialized():
            Gst.init(None)


def thumbnail_file(folder: Path, uuid: str) -> Path | None:
    """The existing thumbnail of a media, if any."""
    for extension in ('.jpg', '.png'):
        path = folder / f'{uuid}{extension}'
        if path.is_file():
            return path
    return None


def mark_thumbnails(folder: Path) -> None:
    """Note, once, that the thumbnails made from now on have the right
    colours, and are the right way up."""
    for mark in (COLOURS_MARK, TURNED_MARK):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / mark).touch(exist_ok=False)
        except OSError:
            pass                # already there, or a read-only folder


def is_outdated(thumbnail: Path, source: Path, kind: str) -> bool:
    """Whether a thumbnail is to be made again: that of a photo made
    before Carnet followed its colours, that of a video made before it was
    turned as it was filmed. The answer is noted (the date of the
    thumbnail): a media is only looked at once."""
    mark, wrong = (TURNED_MARK, is_turned) if kind == VIDEO \
        else (COLOURS_MARK, exif.is_adobe_rgb)
    try:
        since = (thumbnail.parent / mark).stat().st_mtime_ns
        if thumbnail.stat().st_mtime_ns >= since or not source.is_file():
            return False
        if wrong(source):
            return True
        os.utime(thumbnail)
    except OSError:
        pass
    return False


def make_thumbnail(source: Path, kind: str, folder: Path,
                   uuid: str) -> Path | None:
    """Write the thumbnail of a media file; None if it cannot be made."""
    try:
        if kind == PHOTO:
            pixbuf = _photo(source)
        elif kind == VIDEO:
            pixbuf = video_frame(source)
        else:
            pixbuf = waveform(source)
        if pixbuf is None:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        return images.save_image(pixbuf, folder / uuid)
    except (GLib.Error, OSError, ValueError):
        return None


def _photo(source: Path) -> GdkPixbuf.Pixbuf | None:
    return images.load_photo(source, THUMB_SIDE)


def _discover(source: Path) -> GstPbutils.DiscovererInfo | None:
    _init_gst()
    try:
        discoverer = GstPbutils.Discoverer.new(TIMEOUT)
        return discoverer.discover_uri(
            GLib.filename_to_uri(str(Path(source).resolve())))
    except GLib.Error:
        return None


def _orientation(stream: GstPbutils.DiscovererVideoInfo) -> str:
    """How the pictures of a video are to be turned to be seen
    ('rotate-90', 'flip-rotate-0'…; '' if they are not)."""
    tags = stream.get_tags()
    ok, value = tags.get_string(Gst.TAG_IMAGE_ORIENTATION) \
        if tags is not None else (False, '')
    return value if ok and value != 'rotate-0' else ''


def is_turned(source: Path) -> bool:
    """Whether a video was filmed with the camera on its side."""
    found = _discover(source)
    return found is not None and any(
        _orientation(stream) for stream in found.get_video_streams())


def media_info(source: Path) -> dict:
    """Duration (seconds), size and recorded date of a video or sound.

    Keys: duration, width, height, recorded (the container's date as ISO
    text, with its time zone if it has one; '' if none). See
    `media.recording_time` for what to make of it.
    """
    info = {'duration': 0.0, 'width': 0, 'height': 0, 'recorded': ''}
    found = _discover(source)
    if found is None:
        return info
    duration = found.get_duration()
    if duration and duration != Gst.CLOCK_TIME_NONE:
        info['duration'] = round(duration / Gst.SECOND, 2)
    for stream in found.get_video_streams():
        info['width'] = stream.get_width()
        info['height'] = stream.get_height()
        if _orientation(stream).endswith(('90', '270')):
            info['width'], info['height'] = info['height'], info['width']
        break
    tags = found.get_tags()
    if tags is not None:
        ok, when = tags.get_date_time(Gst.TAG_DATE_TIME)
        if ok and when.has_time():
            info['recorded'] = (when.to_iso8601_string() or '').replace(
                'Z', '+00:00')
    return info


def stream_facts(source: Path) -> dict:
    """How a video or sound was recorded: codec (of the pictures), and
    hertz, bits and channels of its first sound; what is not known is
    left out."""
    found = _discover(source)
    if found is None:
        return {}
    facts = {}
    for stream in found.get_video_streams()[:1]:
        name = GstPbutils.pb_utils_get_codec_description(stream.get_caps())
        facts['codec'] = (name or '').partition(' (')[0]
    for stream in found.get_audio_streams()[:1]:
        facts.update(hertz=stream.get_sample_rate(),
                     bits=stream.get_depth(),
                     channels=stream.get_channels())
    return {name: value for name, value in facts.items() if value}


def video_frame(source: Path) -> GdkPixbuf.Pixbuf | None:
    """A frame from the first seconds of a video, downscaled, turned as
    it was filmed."""
    _init_gst()
    uri = GLib.filename_to_uri(str(Path(source).resolve()))
    try:
        pipeline = Gst.parse_launch(
            f'uridecodebin uri="{uri}" ! videoconvert ! '
            'videoflip video-direction=auto ! videoscale ! '
            'video/x-raw,format=RGB,pixel-aspect-ratio=1/1 ! '
            'appsink name=sink sync=false')
    except GLib.Error:
        return None
    sink = pipeline.get_by_name('sink')
    try:
        pipeline.set_state(Gst.State.PAUSED)
        result, _state, _pending = pipeline.get_state(TIMEOUT)
        if result == Gst.StateChangeReturn.FAILURE:
            return None
        ok, duration = pipeline.query_duration(Gst.Format.TIME)
        position = min(Gst.SECOND, duration // 10) if ok and duration > 0 \
            else 0
        if position:
            pipeline.seek_simple(Gst.Format.TIME,
                                 Gst.SeekFlags.FLUSH
                                 | Gst.SeekFlags.KEY_UNIT, position)
            pipeline.get_state(TIMEOUT)
        sample = sink.emit('pull-preroll')
        if sample is None:
            return None
        video = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
        buffer = sample.get_buffer()
        ok, mapped = buffer.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            data = bytes(mapped.data)
        finally:
            buffer.unmap(mapped)
        pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, False, 8,
            video.width, video.height, video.stride[0])
        ratio = THUMB_SIDE / max(video.width, video.height)
        if ratio < 1:
            pixbuf = pixbuf.scale_simple(
                max(1, round(video.width * ratio)),
                max(1, round(video.height * ratio)),
                GdkPixbuf.InterpType.BILINEAR)
        return pixbuf
    finally:
        pipeline.set_state(Gst.State.NULL)


# -- sounds -----------------------------------------------------------------

WAVE_WIDTH, WAVE_HEIGHT = 480, 340
WAVE_BACKGROUND = bytes((0x24, 0x24, 0x24))
WAVE_COLOR = bytes((0x62, 0xA0, 0xEA))
WAVE_MIDDLE = bytes((0x3A, 0x3A, 0x3A))
DECODE_SECONDS = 60          # give up on sounds too long to decode


def audio_samples(source: Path, duration: float) -> array | None:
    """The sound, mono, 16 bits, at a rate low enough to stay quick (about
    400 000 samples whatever its length)."""
    _init_gst()
    rate = max(200, min(8000, int(400_000 / max(duration, 1.0))))
    uri = GLib.filename_to_uri(str(Path(source).resolve()))
    try:
        pipeline = Gst.parse_launch(
            f'uridecodebin uri="{uri}" ! audioconvert ! audioresample ! '
            f'audio/x-raw,format=S16LE,channels=1,rate={rate} ! '
            'appsink name=sink sync=false')
    except GLib.Error:
        return None
    sink = pipeline.get_by_name('sink')
    samples = array('h')
    started = time.monotonic()
    try:
        if pipeline.set_state(Gst.State.PLAYING) == \
                Gst.StateChangeReturn.FAILURE:
            return None
        while time.monotonic() - started < DECODE_SECONDS:
            sample = sink.emit('try-pull-sample', 5 * Gst.SECOND)
            if sample is None:
                break               # the end (or nothing more to come)
            buffer = sample.get_buffer()
            ok, mapped = buffer.map(Gst.MapFlags.READ)
            if ok:
                try:
                    data = bytes(mapped.data)
                finally:
                    buffer.unmap(mapped)
                samples.frombytes(data[:len(data) // 2 * 2])
    finally:
        pipeline.set_state(Gst.State.NULL)
    return samples if len(samples) else None


def draw_waveform(peaks: list[float]) -> GdkPixbuf.Pixbuf:
    """A waveform picture: one bar per column, around the middle."""
    width, height = len(peaks), WAVE_HEIGHT
    rows = [bytearray(WAVE_BACKGROUND * width) for _row in range(height)]
    middle = height // 2
    rows[middle] = bytearray(WAVE_MIDDLE * width)
    room = middle - 8
    for x, peak in enumerate(peaks):
        half = int(round(peak * room))
        for y in range(middle - half, middle + half + 1):
            rows[y][3 * x:3 * x + 3] = WAVE_COLOR
    data = b''.join(bytes(row) for row in rows)
    return GdkPixbuf.Pixbuf.new_from_bytes(
        GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, False, 8, width,
        height, width * 3)


def waveform(source: Path) -> GdkPixbuf.Pixbuf | None:
    """The thumbnail of a sound: its waveform, to see what is in it."""
    duration = media_info(source).get('duration') or 0.0
    samples = audio_samples(source, duration)
    if samples is None:
        return None
    return draw_waveform(waveform_peaks(samples, WAVE_WIDTH))
