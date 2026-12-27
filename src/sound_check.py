# sound_check.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What is wrong with the sound of a video or of a recording.

Read once with ffmpeg, a tenth of a second at a time, on each track:

- clipped: the tops of the wave are cut flat (three samples in a row at
  the highest level of the file, at least three times);
- lost: the sound falls well under the noise of the place for two
  seconds or more (a microphone unplugged, a wireless link cut);
- silent: nothing was ever recorded;
- too low: someone speaks, but far under the usual level. The sound of a
  place, without a voice, is never too low.

`check` measures and `problems` judges, so that the thresholds of the
Preferences apply without listening again. The levels kept every tenth
of a second draw the wave, and find another recording of the same moment
(`match`): two devices in the same place hear the same rises and falls,
even with clocks that disagree. Needs ffmpeg and numpy (python3-numpy).
Nothing is ever changed in a file. This module does not import GTK."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .media import Cancelled

CLIPPED, LOST, SILENT, LOW = 'clipped', 'lost', 'silent', 'low'
PROBLEMS = (LOST, SILENT, CLIPPED, LOW)         # the worst first

# What the reporter decided about a sound (`MediaSound.state`).
FINE, OTHER, AGAIN = 'fine', 'other', 'again'
STATES = ('', FINE, OTHER, AGAIN)

VERSION = 1
RATE = 10                       # measures per second
LOW_LEVEL = -38.0               # dB, the mean of the voice
SPEECH = 10.0                   # dB of a voice over the place, at least
FLOOR = -60.0                   # nothing is heard under this
LOST_SECONDS = 2.0
END_SECONDS = 5.0               # a microphone unplugged before the stop
CLIP_GAP = 3.0                  # clipped passages this close are one
MAX_SPANS = 200
MAX_MATCHES = 20

# Two recordings of the same moment (see `match`).
SAME = 0.45                     # likeness, at least
SAME_MARGIN = 0.25              # over the second best place, at least
OVERLAP = 20.0                  # seconds heard by both, at least

# Categories whose sound is not a voice, or not used.
NO_VOICE = ('ambience', 'roomtone', 'music')
NO_SOUND = ('broll', 'drone', 'illustration', 'sequence')


class SoundError(Exception):
    """The sound of a file cannot be read."""


@dataclass
class Track:
    """The levels of one track, in dB."""

    voice: float = -120.0
    room: float = -120.0
    peak: float = -120.0
    silent: bool = False


@dataclass
class Sound:
    """What was measured in a file. Times are in seconds, tracks are
    counted from 1; `matches`: (media uuid, seconds between the start of
    this file and the start of that one, likeness)."""

    duration: float = 0.0
    tracks: list[Track] = field(default_factory=list)
    clipped: list[tuple[float, float, int]] = field(default_factory=list)
    lost: list[tuple[float, float, int]] = field(default_factory=list)
    matches: list[tuple[str, float, float]] = field(default_factory=list)

    @property
    def silent(self) -> bool:
        """Nothing on any track."""
        return bool(self.tracks) and all(t.silent for t in self.tracks)

    @property
    def empty_tracks(self) -> list[int]:
        """The tracks with nothing on them, when another has sound."""
        return [] if self.silent else [
            i for i, track in enumerate(self.tracks, 1) if track.silent]

    @property
    def spoken(self) -> list[Track]:
        """The tracks where someone speaks over the place."""
        return [t for t in self.tracks
                if not t.silent and t.voice - t.room >= SPEECH]


@dataclass
class Problem:
    """One thing wrong, where it is heard, and on which tracks (none:
    all of them)."""

    kind: str
    spans: list[tuple[float, float]]
    tracks: list[int] = field(default_factory=list)


@dataclass
class Limits:
    """What the Preferences ask for."""

    clipped: bool = True
    lost: bool = True
    low: float = LOW_LEVEL


# -- judging --------------------------------------------------------------

def problems(sound: Sound, category: str = '',
             limits: Limits | None = None) -> list[Problem]:
    """What is wrong in a file of this category, the worst first. A video
    without any audio track has nothing wrong."""
    limits = limits or Limits()
    whole = [(0.0, sound.duration)]
    if not sound.tracks:
        return []
    if sound.silent:
        return [Problem(SILENT, whole)] \
            if limits.lost and category not in NO_SOUND else []
    found = []
    for kind, wanted, spans in ((LOST, limits.lost, sound.lost),
                                (CLIPPED, limits.clipped, sound.clipped)):
        if wanted and spans:
            tracks = sorted({track for _s, _e, track in spans})
            heard = len(sound.tracks) - len(sound.empty_tracks)
            found.append(Problem(kind, _merged(
                (start, end) for start, end, _track in spans),
                tracks if len(tracks) < heard else []))
    # The best track counts: the second one is often a safety track,
    # recorded lower on purpose.
    spoken = sound.spoken
    if spoken and category not in NO_VOICE + NO_SOUND and \
            max(t.voice for t in spoken) < limits.low:
        found.append(Problem(LOW, whole))
    return found


def covers(problem: Problem, other: Sound, offset: float,
           category: str = '', limits: Limits | None = None) -> bool:
    """Whether another recording of the same moment is good wherever
    this problem is heard. `offset`: when it starts in this one."""
    if not other.tracks or other.silent:
        return False
    wrong = problems(other, category, limits)
    slack = 0.05 * (problem.spans[0][1] - problem.spans[0][0]) \
        if problem.kind in (LOW, SILENT) else 0.0
    for start, end in problem.spans:
        start, end = start - offset, end - offset
        if start < -slack or end > other.duration + slack:
            return False
        if any(s < end and e > start for p in wrong for s, e in p.spans):
            return False
    return True


def _merged(spans: Iterable[tuple[float, float]]
            ) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


# -- as kept in the database ----------------------------------------------

def dump(sound: Sound) -> str:
    return json.dumps({
        'version': VERSION, 'duration': sound.duration,
        'tracks': [[t.voice, t.room, t.peak, int(t.silent)]
                   for t in sound.tracks],
        'clipped': sound.clipped, 'lost': sound.lost,
        'matches': sound.matches})


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or \
            not math.isfinite(value):
        raise ValueError(value)
    return float(value)


def parse(text: str) -> Sound:
    """The measures kept, what is malformed left out (they may come from
    another computer)."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return Sound()
    if not isinstance(data, dict):
        return Sound()

    def rows(key: str, most: int) -> list:
        found = data.get(key)
        return [r for r in found if isinstance(r, list)][:most] \
            if isinstance(found, list) else []

    sound = Sound()
    try:
        sound.duration = max(0.0, _number(data.get('duration')))
    except ValueError:
        pass
    for row in rows('tracks', 64):
        try:
            voice, room, peak, silent = map(_number, row)
        except ValueError:
            continue
        sound.tracks.append(Track(voice, room, peak, bool(silent)))
    for key, spans in (('clipped', sound.clipped), ('lost', sound.lost)):
        for row in rows(key, MAX_SPANS):
            try:
                start, end, track = map(_number, row)
            except ValueError:
                continue
            if 0 <= start <= end and 1 <= track <= len(sound.tracks):
                spans.append((start, end, int(track)))
    for row in rows('matches', MAX_MATCHES):
        if len(row) == 3 and isinstance(row[0], str) and row[0]:
            try:
                sound.matches.append((row[0][:80], _number(row[1]),
                                      _number(row[2])))
            except ValueError:
                continue
    return sound


# -- listening ------------------------------------------------------------

def available() -> bool:
    """ffmpeg and numpy are there."""
    if shutil.which('ffmpeg') is None or shutil.which('ffprobe') is None:
        return False
    try:
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


def _streams(path: Path) -> list[tuple[int, int, str]]:
    """(rate, channels, codec) of each audio stream."""
    try:
        said = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'a',
             '-show_entries', 'stream=sample_rate,channels,codec_name',
             '-of', 'json', str(path)],
            capture_output=True, text=True, timeout=60)
        streams = json.loads(said.stdout or '{}').get('streams', [])
        if said.returncode:
            raise SoundError(said.stderr.strip()[-200:]
                             or f'ffprobe: {said.returncode}')
        found = [(int(s.get('sample_rate') or 0),
                  int(s.get('channels') or 0), str(s.get('codec_name')))
                 for s in streams]
    except (OSError, ValueError, AttributeError,
            subprocess.SubprocessError) as failure:
        raise SoundError(str(failure)) from failure
    return [s for s in found if s[0] >= 1000 and s[1] > 0]


def _command(path: Path, streams: list[tuple[int, int, str]]) -> list[str]:
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path)]
    if len(streams) == 1:
        command += ['-map', '0:a:0']
    else:
        # A camera may keep one stream for each microphone.
        rate = streams[0][0]
        change = 'anull' if all(s[0] == rate for s in streams) \
            else f'aresample={rate}'
        parts = [f'[0:a:{i}]{change}[a{i}]' for i in range(len(streams))]
        inputs = ''.join(f'[a{i}]' for i in range(len(streams)))
        parts.append(f'{inputs}amerge=inputs={len(streams)}[all]')
        command += ['-filter_complex', ';'.join(parts), '-map', '[all]']
    return command + ['-f', 'f32le', '-']


def _read(path: Path, streams: list[tuple[int, int, str]],
          cancel: threading.Event | None,
          progress: Callable[[float], None] | None):
    """For each tenth of a second and each track: the level, the peak and
    the number of samples in flat tops."""
    import numpy as np

    rate = streams[0][0]
    channels = sum(s[1] for s in streams)
    # A lossy codec rounds the flat tops: samples at full scale instead.
    lossy = any(not (codec.startswith('pcm') or codec in ('flac', 'alac'))
                for _rate, _channels, codec in streams)
    window = rate // RATE
    size = window * channels * 4 * 200          # 20 s at a time
    levels, peaks, flats = [], [], []
    with subprocess.Popen(_command(path, streams), stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            while data := process.stdout.read(size):
                if cancel is not None and cancel.is_set():
                    raise Cancelled
                count = len(data) // (4 * channels * window)
                if not count:
                    break
                wave = np.nan_to_num(np.frombuffer(
                    data, '<f4', count * window * channels)).reshape(
                        count, window, channels)
                loud = np.abs(wave)
                peak = loud.max(1)
                levels.append(np.sqrt((wave * wave).mean(1)))
                peaks.append(peak)
                near = (loud >= peak[:, None] * 0.999) & \
                    (peak[:, None] > 0.1)
                sign = wave > 0
                runs = near[:, 2:] & near[:, 1:-1] & near[:, :-2] & \
                    (sign[:, 2:] == sign[:, :-2])
                flat = runs.sum(1)
                if lossy:
                    flat = np.maximum(flat, (loud >= 0.99).sum(1))
                flats.append(flat)
                if progress is not None:
                    progress(sum(map(len, levels)) / RATE)
        finally:
            process.kill()
    if not levels:
        raise SoundError('no sound could be decoded')
    return tuple(map(np.concatenate, (levels, peaks, flats))), lossy


def _runs(mask, least: float, gap: float) -> list[tuple[float, float]]:
    """The passages where `mask` is true for `least` seconds or more,
    those less than `gap` seconds apart taken as one."""
    import numpy as np

    places = np.flatnonzero(mask)
    if not len(places):
        return []
    cuts = np.flatnonzero(np.diff(places) > max(1, round(gap * RATE)))
    starts = places[np.r_[0, cuts + 1]]
    ends = places[np.r_[cuts, len(places) - 1]] + 1
    return [(round(s / RATE, 1), round(e / RATE, 1))
            for s, e in zip(starts.tolist(), ends.tolist())
            if e - s >= least * RATE]


def check(path: Path, cancel: threading.Event | None = None,
          progress: Callable[[float], None] | None = None,
          ) -> tuple[Sound, bytes]:
    """Listen to a file: what was measured, and its levels (see `wave`).
    `progress` is told the seconds heard. Raises `SoundError` when it
    cannot be read, `Cancelled` when stopped."""
    streams = _streams(path)
    if not streams:
        return Sound(), b''             # a video without sound
    import numpy as np

    try:
        (levels, peaks, flats), lossy = _read(path, streams, cancel,
                                              progress)
    except OSError as failure:
        raise SoundError(str(failure)) from failure

    def db(values):
        return 20 * np.log10(np.maximum(values, 1e-6))

    count = len(levels)
    sound = Sound(count / RATE)
    for index in range(levels.shape[1]):
        level = db(levels[:, index])
        top = float(peaks[:, index].max())
        track = Track(peak=round(float(db(top)), 1))
        sound.tracks.append(track)
        if (level > FLOOR).mean() < 0.02:
            track.silent = True
            continue
        # The noise of the place: the quiet moments of the passages where
        # something is heard, five seconds at a time.
        blocks = level[:count // 50 * 50].reshape(-1, 50) \
            if count >= 50 else level[None]
        quiet = np.percentile(blocks, 10, axis=1)
        heard = np.percentile(blocks, 90, axis=1) > -55
        room = float(np.median(quiet[heard] if heard.any() else quiet))
        voiced = level[level > max(room + 6, float(level.max()) - 30)]
        voice = 10 * math.log10(float((10 ** (voiced / 10)).mean())) \
            if len(voiced) else float(level.max())
        track.room, track.voice = round(room, 1), round(voice, 1)
        cut = flats[:, index] >= 3
        if not lossy:
            cut &= peaks[:, index] > top * 0.97
        if cut.sum() >= 3:
            sound.clipped += [(s, e, index + 1) for s, e in
                              _runs(cut, 0, CLIP_GAP)]
        gone = _runs(level < min(room - 15, -50), LOST_SECONDS, 0.2)
        sound.lost += [
            (s, e, index + 1) for s, e in gone
            if e - s >= END_SECONDS or (s > 0 and e < sound.duration)]
    del sound.clipped[MAX_SPANS:], sound.lost[MAX_SPANS:]
    alive = [i for i, t in enumerate(sound.tracks) if not t.silent] or [0]
    kept = np.stack([db(np.sqrt((levels[:, alive] ** 2).mean(1))),
                     db(peaks.max(1))])
    return sound, np.clip(np.round(-2 * kept), 0, 255).astype(
        np.uint8).tobytes()


def wave(levels: bytes, points: int) -> list[float]:
    """The peaks of the kept levels, from 0 to 1, as `points` bars."""
    peaks = levels[len(levels) // 2:]
    if not peaks or points <= 0:
        return []
    points = min(points, len(peaks))
    bars = []
    for i in range(points):
        part = peaks[len(peaks) * i // points:
                     len(peaks) * (i + 1) // points]
        # 48 dB from the top to nothing: a voice too low looks low.
        bars.append(max(0.0, 1 - min(part) / 2 / 48))
    return bars


# -- two recordings of the same moment ------------------------------------

def shape(levels: bytes):
    """The rises and falls of a recording, to be compared (None: too
    short to tell)."""
    import numpy as np

    level = np.frombuffer(levels[:len(levels) // 2], np.uint8) / -2.0
    if len(level) < OVERLAP * RATE:
        return None
    level = np.maximum(level, np.percentile(level, 95) - 35)
    width = 3 * RATE
    total = np.cumsum(np.r_[0, np.pad(
        level, (width // 2, width - width // 2 - 1), 'edge')])
    return level - (total[width:] - total[:-width]) / width


def match(one, two) -> tuple[float, float] | None:
    """(seconds from the start of `one` to the start of `two`, likeness)
    when two shapes are the same moment, else None."""
    import numpy as np

    size = 1 << (len(one) + len(two)).bit_length()

    def cross(a, b):
        return np.fft.irfft(np.fft.rfft(a, size)
                            * np.conj(np.fft.rfft(b, size)), size)

    ones, twos = np.ones(len(one)), np.ones(len(two))
    overlap = np.round(cross(ones, twos))
    energy = cross(one * one, twos) * cross(ones, two * two)
    enough = overlap >= OVERLAP * RATE
    likeness = np.where(
        enough & (energy > 1e-3),
        cross(one, two) / np.sqrt(np.maximum(energy, 1e-3)), 0.0)
    place = int(likeness.argmax())
    best = float(likeness[place])
    likeness[np.arange(place - RATE, place + RATE + 1) % size] = 0
    if best < SAME or best - float(likeness.max()) < SAME_MARGIN:
        return None
    if place >= len(one):
        place -= size
    return place / RATE, round(min(best, 1.0), 2)
