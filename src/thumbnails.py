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

import threading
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
from .media import is_raw  # noqa: E402

THUMB_SIDE = 480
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


def make_thumbnail(source: Path, kind: str, folder: Path,
                   uuid: str) -> Path | None:
    """Write the thumbnail of a media file; None if it cannot be made."""
    try:
        if kind == PHOTO:
            pixbuf = _photo(source)
        elif kind == VIDEO:
            pixbuf = video_frame(source)
        else:
            return None
        if pixbuf is None:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        return images.save_image(pixbuf, folder / uuid)
    except (GLib.Error, OSError, ValueError):
        return None


def _photo(source: Path) -> GdkPixbuf.Pixbuf | None:
    if is_raw(source.name):
        preview = exif.raw_preview(source)
        if preview is None:
            return None
        return images.load_scaled_bytes(preview, THUMB_SIDE,
                                        exif.orientation(source))
    return images.load_scaled(str(source), THUMB_SIDE)


def media_info(source: Path) -> dict:
    """Duration (seconds), size and recorded date of a video or sound.

    Keys: duration, width, height, recorded (the container's date as ISO
    text, with its time zone if it has one; '' if none). See
    `media.recording_time` for what to make of it.
    """
    _init_gst()
    info = {'duration': 0.0, 'width': 0, 'height': 0, 'recorded': ''}
    try:
        discoverer = GstPbutils.Discoverer.new(TIMEOUT)
        uri = GLib.filename_to_uri(str(Path(source).resolve()))
        found = discoverer.discover_uri(uri)
    except GLib.Error:
        return info
    duration = found.get_duration()
    if duration and duration != Gst.CLOCK_TIME_NONE:
        info['duration'] = round(duration / Gst.SECOND, 2)
    for stream in found.get_video_streams():
        info['width'] = stream.get_width()
        info['height'] = stream.get_height()
        break
    tags = found.get_tags()
    if tags is not None:
        ok, when = tags.get_date_time(Gst.TAG_DATE_TIME)
        if ok and when.has_time():
            info['recorded'] = (when.to_iso8601_string() or '').replace(
                'Z', '+00:00')
    return info


def video_frame(source: Path) -> GdkPixbuf.Pixbuf | None:
    """A frame from the first seconds of a video, downscaled."""
    _init_gst()
    uri = GLib.filename_to_uri(str(Path(source).resolve()))
    try:
        pipeline = Gst.parse_launch(
            f'uridecodebin uri="{uri}" ! videoconvert ! videoscale ! '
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
