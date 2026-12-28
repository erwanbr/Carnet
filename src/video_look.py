# video_look.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Whether the pictures of a video are black, blown out, out of focus or
damaged somewhere.

A day of work may hold hours of 4K: decoding all of it would take the
computer for as long. One picture is read here and there, a key one, that
needs no other: every STEP seconds, MOST of them at the most however long
the video is, on a single thread that rests as long as it works. Around a
bad one only, a few more are read. What is shorter than STEP may be missed;
what is told must be plain, and last: a camera that turns, a bright window
or a scene at night are not problems. This module does not import GTK.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .media import Cancelled
from .video_check import CUT, UNREADABLE, CheckError, Video, run

BLACK, BLOWN, BLURRED, BROKEN = 'black', 'blown', 'blurred', 'broken'
STEP = 30.0                     # seconds between two pictures
LEAST, MOST = 2, 40             # pictures of a video
SHORT = 2.5                     # four in a minute
LASTS = (2.0, 4.0)              # still so after these seconds
CLOSE = 4.0                     # where it starts, to these seconds
SIDE = 1280                     # pixels: what a blur is measured on

DARK, FLAT, GREY = 40, 6, 100   # of 255: black, a cap on the lens
WHITE, MOSTLY = 250, 0.6        # blown out over this part of the picture
BLOCK, BLOCKS = 40, 8           # pixels; so many must show something
CONTRAST = 24                   # to show something
SOFT, VERY_SOFT = 0.21, 0.17    # the steepest edges, over their contrast
FINE = 0.70                     # details, over edges (see `culling`)


def available() -> bool:
    try:
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


# -- one picture ----------------------------------------------------------

def _steepness(gray) -> float | None:
    """How sudden the sharpest edges are (1: from one pixel to the next),
    whatever their contrast; None if there is hardly anything to see."""
    import numpy as np
    down, across = (side // BLOCK for side in gray.shape)
    blocks = gray[:down * BLOCK, :across * BLOCK].reshape(
        down, BLOCK, across, BLOCK).transpose(0, 2, 1, 3).reshape(
            down * across, BLOCK, BLOCK)
    flat = blocks.reshape(len(blocks), -1)
    contrast = np.percentile(flat, 99, axis=1) - np.percentile(
        flat, 1, axis=1)
    seen = contrast >= CONTRAST
    if seen.sum() < BLOCKS:
        return None
    blocks, contrast = blocks[seen], contrast[seen]
    steps = [np.percentile(np.abs(step).reshape(len(blocks), -1), 99,
                           axis=1) / 2
             for step in (blocks[:, :, 2:] - blocks[:, :, :-2],
                          blocks[:, 2:] - blocks[:, :-2])]
    return float(np.percentile(np.maximum(*steps) / contrast, 95))


def judge(data: bytes, width: int, height: int) -> str:
    """What is plainly wrong in a picture in shades of grey ('': nothing).
    One place in focus is enough."""
    import numpy as np
    from .culling import details
    gray = np.frombuffer(data, np.uint8).reshape(height, width)
    low, high = np.percentile(gray, (2, 98))
    # A lens cap is grey, not black, in the flat profiles (log).
    if high < DARK or (high - low < FLAT and high < GREY):
        return BLACK
    if (gray >= WHITE).mean() > MOSTLY:
        return BLOWN
    if max(width, height) < SIDE:
        return ''               # a small one is never sharp
    gray = gray.astype(np.float32)
    steep = _steepness(gray)
    if steep is None or steep >= SOFT:
        return ''
    fine = details(gray)
    if fine is None:
        return BLURRED if steep < VERY_SOFT else ''
    return BLURRED if fine < FINE else ''


def _shape(video: Video) -> tuple[int, int]:
    """The size a picture is looked at, never larger than it is."""
    ratio = min(1.0, SIDE / max(video.width, video.height))
    return (max(2, round(video.width * ratio)),
            max(2, round(video.height * ratio)))


def _picture(path: Path, at: float, shape: tuple[int, int],
             key: bool = True) -> tuple[bytes, bool]:
    """The key picture before a time, in grey (`key`: False for that very
    time, once there was none), and whether ffmpeg complained: it goes
    past what is damaged, or mends it, and gives a picture all the same."""
    said = run(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1',
                *(['-noaccurate_seek', '-skip_frame', 'nokey']
                  if key else []), '-ss', f'{at:.3f}', '-i', str(path),
                '-map', '0:V:0', '-frames:v', '1', '-vf',
                f'scale={shape[0]}:{shape[1]}:flags=area', '-threads', '1',
                '-pix_fmt', 'gray', '-f', 'rawvideo', '-'])
    size = shape[0] * shape[1]
    return (said.stdout[:size] if len(said.stdout) >= size else b'',
            bool(said.stderr.strip()))


# -- a whole video --------------------------------------------------------

def times(length: float) -> list[float]:
    """Where a video is looked at."""
    steps = length / STEP
    # Closer to each other in a short one, where each second counts more.
    count = max(LEAST, min(MOST, math.ceil(max(
        steps, SHORT * math.sqrt(steps)))))
    return [(place + 0.5) * length / count for place in range(count)]


def passages(length: float, judged: Callable[[float], str]
             ) -> list[tuple[str, float, float]]:
    """What is wrong, from when to when. `judged` tells of one time."""
    found: list[tuple[str, float, float]] = []
    before, was = 0.0, ''

    def edge(one: float, other: float, kind: str) -> float:
        """Between a time with this problem and one without it."""
        while abs(other - one) > CLOSE:
            middle = (one + other) / 2
            if judged(middle) == kind:
                one = middle
            else:
                other = middle
        return one

    def lasts(at: float, kind: str) -> bool:
        way = 1 if at + LASTS[-1] < length else -1
        near = [at + way * more for more in LASTS]
        near = [t for t in near if 0 <= t < length] or [
            length * 0.1, length * 0.9]
        return all(judged(t) == kind for t in near)

    for at in times(length):
        kind = judged(at)
        if kind and kind != was and not lasts(at, kind):
            kind = ''
        if kind != was:
            if was:
                name, start, _end = found[-1]
                found[-1] = name, start, edge(before, at, was)
            if kind:
                start = edge(at, before, kind) if before else (
                    edge(at, 0.0, kind) if judged(0.0) != kind else 0.0)
                found.append((kind, start, length))
        before, was = at, kind
    return [(kind, round(start, 1), round(end, 1))
            for kind, start, end in found]


def look(path: Path, video: Video, cancel: threading.Event | None = None
         ) -> list[tuple[str, float, float]]:
    """The passages of a video already checked that have a problem."""
    cancel = cancel or threading.Event()
    length = video.stops if video.state == CUT and video.stops \
        else video.duration
    if video.state == UNREADABLE or length <= 0 or \
            not video.width or not video.height:
        return []
    shape = _shape(video)
    known: dict[float, tuple[str, bool]] = {}
    trusted = True              # what ffmpeg complains of

    def judged(at: float) -> str:
        at = round(max(0.0, min(at, length - 0.2)), 2)
        if at not in known:
            if cancel.is_set():
                raise Cancelled
            began = time.monotonic()
            data, bad = _picture(path, at, shape)
            if not data:
                data, bad = _picture(path, at, shape, key=False)
            if not data and not path.is_file():
                raise CheckError('the file is no longer there')
            known[at] = (judge(data, *shape) if data else BROKEN, bad)
            # The computer is for the reporter: at most half of one core.
            cancel.wait(min(2.0, time.monotonic() - began))
        kind, bad = known[at]
        return BROKEN if bad and trusted else kind

    found = passages(length, judged)
    if sum(bad for _kind, bad in known.values()) > len(known) * 0.7:
        # Of all of it: the way of a camera, that does not harm.
        trusted = False
        found = passages(length, judged)
    if all(kind == BROKEN for kind, _bad in known.values()):
        return []               # not a way of filming ffmpeg knows
    return found
