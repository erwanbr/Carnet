# rushes.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What was chosen in the rushes, in the evening: the shots kept or left,
the passages to use, the markers put in the interviews, and where the
sound of the recorder falls on that of the camera.

All of it is kept in the database (`db.MediaRush`), synchronised, and
never written in a file. Times are in seconds from the start of the
media. The sound is placed by the noise both devices heard: `sound_check`
finds the moment to a tenth of a second, `align` to the millisecond, at
the start and at the end, for two clocks never run at the same speed.
Needs ffmpeg and numpy. This module does not import GTK."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .db import AUDIO, REJECTED, VIDEO, Clip, Media, Transcript
from .textutils import fold

KEPT, LEFT = 'kept', 'left'
STATES = ('', KEPT, LEFT)
COLOURS = ('orange', 'purple', 'blue', 'pink', 'cyan', 'yellow')
SAME_PLACE = timedelta(minutes=45)      # no longer apart: one moment
MOST = 2000                 # passages or markers of a media
SHORTEST = 0.2              # seconds of a passage
TOUCH = 0.02                # seconds: no more in common, they only touch
LONG = 180.0                # seconds: seen in the player, with markers

# Placing a sound to the millisecond.
RATE, STEP = 8000, 8        # samples a second, then one in so many
WINDOW = 12.0               # seconds compared
AROUND = 0.6                # seconds looked at on each side
LIKE = 0.35                 # likeness, at least
EXCERPT = 8.0               # seconds heard to check


@dataclass
class Marker:
    at: float
    name: str = ''


@dataclass
class Shift:
    """When another recording starts in this one: `offset` seconds at its
    start, `drift` more for each second; `sure`: found by the sound."""

    offset: float
    drift: float = 0.0
    sure: bool = False

    def at(self, seconds: float) -> float:
        return self.offset + self.drift * seconds


@dataclass
class Rush:
    """What was chosen in a media."""

    state: str = ''
    passages: list[tuple[float, float]] = field(default_factory=list)
    markers: list[Marker] = field(default_factory=list)
    shifts: dict[str, Shift] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not (self.state or self.passages or self.markers
                    or self.shifts)


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        return None
    return float(value)


def dump(rush: Rush) -> str:
    return json.dumps({
        'passages': [[round(a, 3), round(b, 3)] for a, b in rush.passages],
        'markers': [[round(m.at, 3), m.name] for m in rush.markers],
        'shifts': {uuid: [round(s.offset, 4), round(s.drift, 8), s.sure]
                   for uuid, s in rush.shifts.items()}},
        ensure_ascii=False)


def parse(text: str, state: str = '') -> Rush:
    """What is well formed of `dump`."""
    rush = Rush(state if state in STATES else '')
    try:
        data = json.loads(text or '{}')
    except ValueError:
        return rush
    if not isinstance(data, dict):
        return rush

    def rows(key: str, size: int) -> list:
        value = data.get(key)
        return [r for r in value[:MOST] if isinstance(r, list) and
                len(r) == size] if isinstance(value, list) else []

    for start, end in rows('passages', 2):
        start, end = _number(start), _number(end)
        if start is not None and end is not None and 0 <= start < end:
            rush.passages.append((start, end))
    rush.passages.sort()
    for at, name in rows('markers', 2):
        at = _number(at)
        if at is not None and at >= 0 and isinstance(name, str):
            rush.markers.append(Marker(at, name[:200]))
    rush.markers.sort(key=lambda m: m.at)
    shifts = data.get('shifts')
    for uuid, row in list(shifts.items())[:50] \
            if isinstance(shifts, dict) else []:
        if isinstance(row, list) and len(row) == 3:
            offset, drift = _number(row[0]), _number(row[1])
            if offset is not None and drift is not None and \
                    abs(drift) < 0.01:
                rush.shifts[uuid] = Shift(offset, drift, row[2] is True)
    return rush


# -- choosing -------------------------------------------------------------

def keep(passages: list[tuple[float, float]], start: float, end: float
         ) -> list[tuple[float, float]]:
    """With one more passage; those it covers in part become one. Two
    that only follow each other stay two: each has its place in a
    story."""
    if end - start < SHORTEST:
        return passages
    found = []
    for one in sorted([*passages, (start, end)]):
        if found and one[0] < found[-1][1] - TOUCH:
            found[-1] = (found[-1][0], max(found[-1][1], one[1]))
        else:
            found.append(one)
    return found


def replaced(passages: list[tuple[float, float]], index: int,
             start: float, end: float) -> list[tuple[float, float]]:
    """With other ends for one of them."""
    return keep([p for i, p in enumerate(passages) if i != index],
                start, end)


def here(passages: list[tuple[float, float]], at: float) -> int:
    """The passage a moment is in (-1: none)."""
    return next((i for i, (a, b) in enumerate(passages) if a <= at <= b),
                -1)


def set_end(passages: list[tuple[float, float]], begun: float | None,
            now: float, last: bool
            ) -> tuple[list[tuple[float, float]], float | None]:
    """I (or O, `last`) at a moment: (the passages, where one has begun
    and waits for its end). I then O make a passage, as many times as
    wanted; inside one, they move its start or its end. An O alone before
    any passage takes all from the start."""
    index = here(passages, now)
    if not last:
        if index >= 0 and passages[index][1] - now >= SHORTEST:
            return replaced(passages, index, now, passages[index][1]), None
        return passages, now
    if begun is not None and now - begun >= SHORTEST:
        return keep(passages, begun, now), None
    if index >= 0 and now - passages[index][0] >= SHORTEST:
        return replaced(passages, index, passages[index][0], now), None
    if begun is None and not any(a < now for a, _b in passages):
        return keep(passages, 0.0, now), None
    return passages, begun


def frame_at(seconds: float, rate: float) -> int:
    """The frame seen at a moment of a video, from 0."""
    return max(0, int(seconds * rate + 0.02))   # 3 / 25 * 25 is under 3


def frame_text(frame: int, rate: float) -> str:
    """'00:01:05:12': its place, the last figures counting the frames."""
    seconds = int(frame / rate + 1e-6)
    first = math.ceil(seconds * rate - 1e-6)    # of that second
    return (f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:'
            f'{seconds % 60:02d}:{max(0, frame - first):02d}')


def on_frame(seconds: float, rate: float, last: bool) -> float:
    """I and O of a video: where the frame seen starts, or (`last`) where
    it ends, so that it is in the passage."""
    return (frame_at(seconds, rate) + last) / rate


def drop(passages: list[tuple[float, float]], start: float, end: float
         ) -> list[tuple[float, float]]:
    """Without what is between these times."""
    found = []
    for one, two in passages:
        for a, b in ((one, min(two, start)), (max(one, end), two)):
            if b - a >= SHORTEST:
                found.append((a, b))
    return sorted(set(found))


def holds(passages: list[tuple[float, float]], start: float, end: float
          ) -> bool:
    """Whether most of these times is kept."""
    kept = sum(max(0.0, min(b, end) - max(a, start)) for a, b in passages)
    return end > start and kept >= 0.8 * (end - start)


def said_in(said: Transcript, passages: list[tuple[float, float]],
            secret: Iterable[str] = ()) -> list[Clip]:
    """The sentences of a transcript that were kept, with who says them
    (someone in `secret` asked for anonymity)."""
    hidden = {fold(name) for name in secret}
    found = []
    for index, (start, end, text) in enumerate(said.parts()):
        if text.strip() and holds(passages, start / 1000, end / 1000):
            name = said.speaker_of(index)
            found.append(Clip(said.media_uuid, start, end, text.strip(),
                              '' if fold(name) in hidden else name))
    return found


@dataclass
class Said:
    """A sentence, in seconds of the media it is read beside."""

    start: float
    end: float
    text: str
    who: str = ''
    other: str = ''             # the same, in the reader's language


def beside(said: list[Said], shift: Shift, length: float) -> list[Said]:
    """The sentences heard by another recording, at their times in this
    one; those said before its start or after its end are left out."""
    found = []
    for one in said:
        start, end = (at + shift.at(at + shift.offset)
                      for at in (one.start, one.end))
        if end > 0.05 and start < length - 0.05:
            found.append(Said(max(0.0, start), min(length, end), one.text,
                              one.who, one.other))
    return found


def text_of(said: list[Said], start: float, end: float) -> list[Said]:
    """What is said in a passage: the sentences mostly in it, else the
    one it is a part of."""
    inside = [one for one in said if holds([(start, end)], one.start,
                                           one.end)]
    if inside:
        return inside
    most = max(said, key=lambda one: min(one.end, end)
               - max(one.start, start), default=None)
    return [most] if most is not None and min(most.end, end) - max(
        most.start, start) > 0.3 * (end - start) else []


def colour_of(name: str, names: Iterable[str]) -> str:
    """The colour of a marker: one for each name, in the order the names
    came in the reportage."""
    known = list(dict.fromkeys(names))
    place = known.index(name) if name in known else len(known)
    return COLOURS[place % len(COLOURS)]


# -- the day --------------------------------------------------------------

@dataclass
class Moment:
    """An interview, or what was filmed and recorded around one place."""

    media: list[Media]
    interview: bool = False


def is_interview(media: Media, transcribed: set[str]) -> bool:
    """Said to be one, transcribed, or long and of no known kind."""
    return media.category == 'interview' or (
        media.category in ('', 'recording')
        and media.uuid in transcribed) or (
        not media.category and (media.duration or 0) >= LONG)


def _when(media: Media) -> datetime | None:
    try:
        return datetime.fromisoformat(media.captured_at).replace(tzinfo=None)
    except ValueError:
        return None


def moments(media: Iterable[Media], transcribed: set[str],
            mates: set[str] = frozenset()) -> list[Moment]:
    """The videos and sounds of a day, in the order they were taken.
    `mates`: the sounds shown with the interview they belong to."""
    found: list[Moment] = []
    last: datetime | None = None        # when the previous one ended
    for one in sorted((m for m in media if m.kind in (AUDIO, VIDEO)
                       and m.uuid not in mates),
                      key=lambda m: (m.captured_at, m.rel_path)):
        when = _when(one)
        if is_interview(one, transcribed):
            found.append(Moment([one], True))
        else:
            before = found[-1] if found else None
            if before is not None and not before.interview and \
                    before.media[-1].place == one.place and (
                        when is None or last is None
                        or when - last <= SAME_PLACE):
                before.media.append(one)
            else:
                found.append(Moment([one]))
        if when is not None:
            last = when + timedelta(seconds=one.duration or 0)
    return found


def state_of(media: Media, rush: Rush | None) -> str:
    """Kept, left, or '' while it is to see. What has a passage is kept
    unless it was left; one rejected is left."""
    if rush is not None and (rush.state or rush.passages):
        return rush.state or KEPT
    return LEFT if media.rating == REJECTED else ''


# -- the sound of the recorder --------------------------------------------

def _heard(path: Path, start: float, length: float):
    """How loud it is each millisecond (None: nothing could be read)."""
    import numpy as np

    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg is None:
        return None
    try:
        done = subprocess.run(
            [ffmpeg, '-v', 'error', '-nostdin', '-ss', f'{start:.4f}', '-t',
             f'{length:.4f}', '-i', str(path), '-map', '0:a:0', '-vn',
             '-af', 'highpass=f=200', '-ac', '1', '-ar', str(RATE), '-f',
             's16le', '-'], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    samples = np.frombuffer(done.stdout[:len(done.stdout) // 2 * 2],
                            np.int16).astype(np.float64)
    count = len(samples) // STEP
    if count < 1000:
        return None
    level = np.sqrt((samples[:count * STEP].reshape(count, STEP) ** 2)
                    .mean(1))
    level = np.log1p(level)
    width = 100             # a tenth of a second: the slow part goes
    total = np.cumsum(np.r_[0, np.pad(level, (width // 2,
                                              width - width // 2 - 1),
                                      'edge')])
    return level - (total[width:] - total[:-width]) / width


def _fine(one: Path, two: Path, at: float, offset: float
          ) -> tuple[float, float] | None:
    """(offset, likeness) of two recordings around a time of the first."""
    import numpy as np

    begin = at - offset - AROUND
    ours = _heard(one, at, WINDOW)
    theirs = _heard(two, max(0.0, begin), WINDOW + 2 * AROUND)
    if ours is None or theirs is None or len(theirs) <= len(ours):
        return None
    ours = ours - ours.mean()
    places = np.correlate(theirs, ours, 'valid')
    squares = np.cumsum(np.r_[0, theirs ** 2])
    energy = squares[len(ours):] - squares[:-len(ours)]
    size = math.sqrt(float((ours ** 2).sum()))
    if size <= 0:
        return None
    likeness = places / (np.sqrt(np.maximum(energy, 1e-9)) * size)
    best = int(likeness.argmax())
    found = max(0.0, begin) + best * STEP / RATE    # in the other one
    return at - found, float(likeness[best])


def align(one: Path, two: Path, offset: float, length: float,
          other: float) -> Shift | None:
    """Where `two` (lasting `other` seconds) starts in `one` (`length`),
    from a first idea of it, at both ends; None when it cannot be told."""
    first, last = max(0.0, offset), min(length, offset + other)
    room = last - first - WINDOW - 2 * AROUND
    if room < 0:
        return None
    found = []
    for places in ((0.02, 0.15, 0.3), (0.98, 0.85, 0.7)):
        if room < 30 and found:
            break                       # too short to drift
        for place in places:
            at = first + AROUND + room * place
            fine = _fine(one, two, at, offset)
            if fine is not None and fine[1] >= LIKE:
                found.append((at, fine[0]))
                break
    if not found:
        return None
    if len(found) == 1:
        return Shift(found[0][1], 0.0, True)
    (at, start), (then, end) = found
    drift = (end - start) / (then - at)
    if abs(drift) > 0.002:              # no clock is that wrong
        return None
    return Shift(start - drift * at, drift, True)


def frames_adrift(shift: Shift, length: float, rate: float) -> int:
    """By how many frames the two clocks part over the recording."""
    return int(round(abs(shift.drift) * length * rate))


def excerpt(video: Path, sound: Path, at: float, shift: Shift,
            target: Path) -> bool:
    """A few seconds of the video with the sound of the recorder, to see
    whether the lips follow."""
    ffmpeg = shutil.which('ffmpeg')
    there = at - shift.at(at)
    if ffmpeg is None or there < 0:
        return False
    try:
        done = subprocess.run(
            [ffmpeg, '-v', 'error', '-nostdin', '-y', '-ss', f'{at:.4f}',
             '-t', str(EXCERPT), '-i', str(video), '-ss', f'{there:.4f}',
             '-t', str(EXCERPT), '-i', str(sound), '-map', '0:v:0', '-map',
             '1:a:0', '-vf', 'scale=-2:480', '-c:v', 'libx264', '-preset',
             'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'pcm_s16le',
             '-ac', '2', str(target)], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and target.is_file()
