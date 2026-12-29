# video_check.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Whether a video can be read to its end, and how it was filmed.

A camera whose battery dies, or a card taken out too soon, leaves a video
that is copied faithfully and yet cannot be opened, or stops halfway. Only
a few pictures are read, at the start and at the end: a long video in 4K
takes hardly longer than a short one. This module does not import GTK.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from .media import Cancelled

OK, UNREADABLE, CUT = 'ok', 'unreadable', 'cut'
SEEN = 'seen'                   # its pictures too were said to be fine
DAMAGES = (UNREADABLE, CUT)
SAME_STOP = 2.0                 # seconds: two copies cut at one place
SIDE = 16                       # pixels: pictures are counted, not seen
TIMEOUT = 120
SAMPLE = 10                     # seconds looked at for a variable rate
FAMILIES = (24, 25, 30)         # 50 goes with 25, 60 and 120 with 30


RATES = (Fraction(24000, 1001), Fraction(24), Fraction(25),
         Fraction(30000, 1001), Fraction(30), Fraction(50),
         Fraction(60000, 1001))


def closest_rate(rate: Fraction) -> Fraction:
    return min(RATES, key=lambda r: abs(float(r - rate)))


def _size(stream: dict) -> tuple[int, int]:
    """Width and height as shown (a phone held upright is rotated)."""
    width, height = (int(stream.get(k) or 0) for k in ('width', 'height'))
    turned = next((d.get('rotation') for d in
                   stream.get('side_data_list') or [] if 'rotation' in d), 0)
    try:
        upright = round(float(turned)) % 180 == 90
    except (TypeError, ValueError):
        upright = False
    return (height, width) if upright else (width, height)


class CheckError(Exception):
    """The check could not be made (the file is away, ffprobe is not
    there…): nothing is said of the video."""


@dataclass
class Video:
    """What was found of a video. Times are in seconds."""

    state: str = OK
    duration: float = 0.0       # as the file says
    stops: float = 0.0          # where the pictures stop, once CUT
    rate: float = 0.0           # pictures a second (0: not known)
    variable: bool = False
    width: int = 0              # as it is seen
    height: int = 0
    # (what is wrong in its pictures, from, to), None until they are
    # looked at (`video_look`).
    looks: list[tuple[str, float, float]] | None = None

    @property
    def damaged(self) -> bool:
        return self.state != OK


def accepted(video: Video, damage: str, stops: float) -> bool:
    """A video said to be fine with this damage still is: its copy here
    is not damaged further. Without a damage, only its settings were,
    and its pictures if SEEN."""
    if damage not in DAMAGES:
        return video.state == OK and (damage == SEEN or not video.looks)
    if video.state == UNREADABLE:
        return damage == UNREADABLE
    return video.state == OK or damage == UNREADABLE or \
        video.stops >= stops - SAME_STOP


def dump(video: Video) -> dict:
    return asdict(video)


def parse(data) -> Video | None:
    try:
        return Video(str(data['state']), float(data['duration']),
                     float(data['stops']), float(data['rate']),
                     bool(data['variable']), int(data['width']),
                     int(data['height']),
                     None if data.get('looks') is None else
                     [(str(kind), float(start), float(end))
                      for kind, start, end in data['looks']])
    except (KeyError, TypeError, ValueError):
        return None


def available() -> bool:
    return shutil.which('ffmpeg') is not None and \
        shutil.which('ffprobe') is not None


# -- reading --------------------------------------------------------------

def run(command: list[str]) -> subprocess.CompletedProcess:
    """In the background of everything else, and never for long."""
    nice = shutil.which('nice')
    if nice:
        command = [nice, '-n', '19', *command]
    try:
        return subprocess.run(command, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as failure:
        raise CheckError(str(failure)) from failure


def _pictures(path: Path, stream: int, at: float) -> int | None:
    """How many pictures can be read from a time (a few at most; None:
    ffmpeg does not know this kind of video)."""
    said = run(['ffmpeg', '-nostdin', '-v', 'error', '-threads', '2',
                 *(['-ss', f'{at:.3f}'] if at else []),
                 '-i', str(path), '-map', f'0:{stream}',
                 '-frames:v', '3', '-vf', f'scale={SIDE}:{SIDE}',
                 '-pix_fmt', 'gray', '-f', 'rawvideo', '-'])
    count = len(said.stdout) // (SIDE * SIDE)
    if not count and b'ecoder' in said.stderr and \
            b'not found' in said.stderr:
        return None
    return count


def _times(path: Path, stream: int, at: float) -> list[float]:
    """The times of the pictures of a few seconds, in order."""
    said = run(['ffprobe', '-v', 'error', '-select_streams', str(stream),
                 '-read_intervals', f'{at:.3f}%+{SAMPLE}', '-show_entries',
                 'packet=pts_time', '-of', 'csv=p=0', str(path)])
    found = []
    for line in said.stdout.decode(errors='replace').split():
        try:
            found.append(float(line.strip(',')))
        except ValueError:
            continue
    # The last ones may wait for others, further on in the file.
    return sorted(found)[:-4]


def is_variable(times: list[float]) -> bool:
    """Whether pictures come at uneven times, as phones film. One picture
    missing here and there, or times rounded to the millisecond, are not
    that."""
    gaps = [b - a for a, b in zip(times, times[1:]) if b > a]
    if len(gaps) < 20:
        return False
    usual = sorted(gaps)[len(gaps) // 2]
    odd = sum(abs(gap - usual) > max(0.0021, usual * 0.1) for gap in gaps)
    return odd > len(gaps) * 0.03


def _number(value) -> float:
    try:
        return max(0.0, float(Fraction(value)))
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _length(stream: dict, form: dict) -> float:
    """The duration of the pictures: a sound may go on after them."""
    known = _number(stream.get('duration'))
    if known:
        return known
    written = str((stream.get('tags') or {}).get('DURATION', ''))
    try:                                        # Matroska: 00:01:02.500
        hours, minutes, seconds = written.split(':')
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except ValueError:
        return _number(form.get('duration'))


def _stop(path: Path, stream: int, length: float,
          cancel: threading.Event | None) -> float:
    """Where the pictures stop, to a second or two."""
    good, bad = 0.0, length
    while bad - good > 1.5:
        if cancel is not None and cancel.is_set():
            raise Cancelled
        middle = (good + bad) / 2
        if _pictures(path, stream, middle):
            good = middle
        else:
            bad = middle
    return good


def check(path: Path, cancel: threading.Event | None = None) -> Video:
    """Read the start and the end of a video."""
    said = run(['ffprobe', '-v', 'error', '-show_streams',
                 '-show_format', '-of', 'json', str(path)])
    if not path.is_file():
        raise CheckError('the file is no longer there')
    try:
        data = json.loads(said.stdout or b'{}')
    except ValueError:
        data = {}
    streams, form = data.get('streams') or [], data.get('format') or {}
    # Without a duration: pictures found in the rubble of a file, no
    # application would play it (Matroska may not say it).
    if said.returncode or not streams or (
            'duration' not in form
            and 'matroska' not in str(form.get('format_name'))):
        return Video(UNREADABLE)
    stream = next((s for s in streams if s.get('codec_type') == 'video'
                   and not (s.get('disposition') or {}).get('attached_pic')),
                  None)
    if stream is None:              # a sound in the clothes of a video
        return Video()
    index = int(stream['index'])
    video = Video(duration=_length(stream, form))
    video.width, video.height = _size(stream)
    rate = _number(stream.get('avg_frame_rate'))
    if rate:
        near = float(closest_rate(Fraction(rate)))
        video.rate = round(near if abs(near / rate - 1) < 0.0005
                           else rate, 3)
    first = _pictures(path, index, 0)
    if first is None:
        return video
    if not first:
        video.state = UNREADABLE
        return video
    if cancel is not None and cancel.is_set():
        raise Cancelled
    length = video.duration
    if length > 2 and not _pictures(path, index, length - 2):
        stops = _stop(path, index, length, cancel)
        # The last picture may only last a while.
        if length - stops > min(3.0, length / 3):
            video.state, video.stops = CUT, round(stops, 1)
    if not path.is_file():              # its disk was unplugged meanwhile
        raise CheckError('the file is no longer there')
    video.variable = is_variable(_times(path, index, 0)) or (
        length > 4 * SAMPLE and video.state == OK
        and is_variable(_times(path, index, length / 2)))
    return video


# -- videos that do not go together ---------------------------------------

def families(rate: float) -> set[int]:
    """The rates a video goes with: every picture, one in two… is kept."""
    return {base for base in FAMILIES
            if round(rate / base) and
            abs(rate / base / round(rate / base) - 1) < 0.012}


def rate_text(rate: float) -> str:
    """'25', '29.97'."""
    return f'{rate:.2f}'.rstrip('0').rstrip('.')


def _usual(values: Iterable[tuple]):
    """The value of most of the footage, from (value, seconds): a few
    short clips never outweigh an interview."""
    found: Counter = Counter()
    for value, seconds in values:
        found[value] += max(1.0, seconds)
    return found.most_common(1)[0][0] if found else None


def goes_with(rate: float, edit: float) -> bool:
    """Whether a video can be edited at a rate, without jerks."""
    return bool(families(rate) & families(edit)) or \
        abs(rate - edit) < 0.02 * edit


def other_rates(new: dict[str, Video], known: dict[str, Video],
                edit: float = 0.0) -> tuple[float, dict[float, list[str]]]:
    """(the rate of the edit, the videos of `new` that do not go with it,
    by rate). `edit`: 0 for the usual rate of `known`. A variable rate is
    told on its own."""
    def steady(videos: dict[str, Video]) -> dict[str, float]:
        return {u: v.rate for u, v in videos.items()
                if v.rate and not v.variable}

    usual = edit or _usual((rate, known[u].duration) for u, rate
                           in steady(known).items()) or 0.0
    odd: dict[float, list[str]] = {}
    for uuid, rate in steady(new).items():
        if not goes_with(rate, usual):
            odd.setdefault(rate, []).append(uuid)
    return usual, odd


def other_sizes(new: dict[str, Video], known: dict[str, Video]
                ) -> tuple[tuple[int, int], dict[tuple[int, int],
                                                 list[str]]]:
    """The same for the sizes, whichever way the camera was held."""
    def size(video: Video) -> tuple[int, int]:
        return (max(video.width, video.height),
                min(video.width, video.height))

    usual = _usual((size(v), v.duration) for v in known.values()
                   if v.width) or (0, 0)
    odd: dict[tuple[int, int], list[str]] = {}
    for uuid, video in new.items():
        if video.width and size(video) != usual:
            odd.setdefault(size(video), []).append(uuid)
    return usual, odd
