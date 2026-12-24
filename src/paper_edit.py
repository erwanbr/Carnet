# paper_edit.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Paper edits: sentences chosen in the transcripts, in the order of the
story, sent to the editing software.

- An EDL (CMX 3600), that DaVinci Resolve and Premiere both read: one
  event per sentence, the source timecode of the rush (its timecode
  track, or the BWF time reference of a recorder), the clip's name;
- an XML of Final Cut 7 (xmeml), that Premiere and Resolve import with
  the files linked;
- subtitles (SRT) that follow the edit, for the same timeline;
- the script as text, with timecodes and durations, for the newsroom.

The start timecode, frame rate, size and sound channels of each file are
read by ffprobe (none: 00:00:00:00). This module does not import GTK.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

from .db import Clip

RATES = (Fraction(24000, 1001), Fraction(24), Fraction(25),
         Fraction(30000, 1001), Fraction(30), Fraction(50),
         Fraction(60000, 1001))
RECORD_START = 3600             # the sequence starts at 01:00:00:00
MOST_CHANNELS = 8               # of sound, taken from a file


@dataclass
class Source:
    """What the export needs of a file."""

    path: Path | None
    name: str
    video: bool                 # a video (with its sound), else sound
    # Its own timecode at its start, in seconds: for a video, frames
    # counted at the rounded rate, as timecode is; for a sound, real time.
    start: float = 0.0
    rate: Fraction | None = None    # its frame rate, if a video
    duration: float = 0.0       # seconds
    drop: bool = False          # its timecode is drop frame (10:00:00;02)
    channels: int = 1           # of sound (0: silent)
    width: int = 0
    height: int = 0


def _dropped(rate: Fraction) -> int:
    """Frame numbers skipped each minute by drop frame timecode."""
    return {30: 2, 60: 4}.get(round(rate), 0) \
        if rate.denominator == 1001 else 0


def _timecode_seconds(text: str, rate: Fraction) -> float | None:
    """'10:02:03:12' at a frame rate -> seconds of its rounded base;
    ';12' is drop frame: the numbers it skips are not frames."""
    parts = text.replace(';', ':').split(':')
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return None
    hours, minutes, seconds, count = map(int, parts)
    base = round(rate)
    count += (hours * 3600 + minutes * 60 + seconds) * base
    if ';' in text:
        minutes += hours * 60
        count -= _dropped(rate) * (minutes - minutes // 10)
    return count / base


def probe(path: Path, video: bool) -> Source:
    """The start timecode, frame rate and duration of a file (ffprobe);
    nothing known without it."""
    source = Source(path, path.name, video)
    ffprobe = shutil.which('ffprobe')
    if ffprobe is None or not path.is_file():
        return source
    try:
        result = subprocess.run(
            [ffprobe, '-v', 'error', '-print_format', 'json',
             '-show_format', '-show_streams', str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=30)
        data = json.loads(result.stdout or '{}')
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return source
    streams = data.get('streams') or []
    form = data.get('format') or {}
    try:
        source.duration = float(form.get('duration') or 0)
    except ValueError:
        pass
    tags = dict(form.get('tags') or {})
    channels = 0
    for stream in streams:
        if stream.get('codec_type') == 'video' and source.rate is None:
            rate = stream.get('avg_frame_rate') or stream.get('r_frame_rate')
            try:
                value = Fraction(rate)
                if value > 0:
                    source.rate = closest_rate(value)
            except (ValueError, ZeroDivisionError, TypeError):
                pass
            source.width, source.height = _size(stream)
        elif stream.get('codec_type') == 'audio':
            channels += int(stream.get('channels') or 0)
        tags.update(stream.get('tags') or {})
    if streams:
        source.channels = channels
    written = next((v for k, v in tags.items() if k.lower() == 'timecode'),
                   '')
    if written:
        start = _timecode_seconds(written, source.rate or Fraction(25))
        if start is not None:
            source.start = start
            source.drop = ';' in written
    elif 'time_reference' in tags:          # BWF: samples since midnight
        audio = next((s for s in streams
                      if s.get('codec_type') == 'audio'), {})
        try:
            source.start = int(tags['time_reference']) / int(
                audio.get('sample_rate') or 48000)
        except (ValueError, ZeroDivisionError):
            pass
    return source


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


def usual_rate(sources: Iterable[Source]) -> Fraction | None:
    """The frame rate most of these videos have."""
    rates = Counter(s.rate for s in sources if s.video and s.rate)
    return rates.most_common(1)[0][0] if rates else None


def frames(seconds: float, rate: Fraction) -> int:
    """How many frames this time lasts (a real time: at 29.97, ten
    minutes are 17 982 frames, not 18 000)."""
    return int(round(seconds * rate.numerator / rate.denominator))


def start_frame(source: Source, rate: Fraction) -> int:
    """The number of a file's first frame, by its own timecode."""
    if source.video:
        return int(round(source.start * round(rate)))
    return frames(source.start, rate)


def timecode(count: int, rate: Fraction, drop: bool = False) -> str:
    base = round(rate)
    count = max(0, count)
    skipped = _dropped(rate) if drop else 0
    if skipped:
        tens, rest = divmod(count, 600 * base - 9 * skipped)
        count += 9 * skipped * tens
        if rest >= 60 * base:
            count += skipped * ((rest - 60 * base)
                                // (60 * base - skipped) + 1)
    hours, rest = divmod(count, 3600 * base)
    minutes, rest = divmod(rest, 60 * base)
    seconds, frame = divmod(rest, base)
    return (f'{hours % 24:02d}:{minutes:02d}:{seconds:02d}'
            f'{";" if skipped else ":"}{frame:02d}')


def _placed(clips: list[Clip], sources: dict[str, Source], rate: Fraction
            ) -> Iterator[tuple[Clip, Source, int, int]]:
    """Each clip whose media is known, with its file, where it starts in
    the sequence and its length (frames of the sequence): the same for
    all the exports, so that they fit together."""
    at = 0
    for clip in clips:
        source = sources.get(clip.media)
        if source is not None:
            length = max(1, frames((clip.end - clip.start) / 1000, rate))
            yield clip, source, at, length
            at += length


def _reel(name: str, number: int) -> str:
    return f'AX{number:02d}'[:8]


def edl(title: str, clips: list[Clip], sources: dict[str, Source],
        rate: Fraction) -> str:
    """CMX 3600: one event per clip, the clip's name in a comment."""
    lines = [f'TITLE: {title[:70] or "Carnet"}', 'FCM: NON-DROP FRAME', '']
    reels: dict[str, int] = {}
    for event, (clip, source, at, length) in enumerate(
            _placed(clips, sources, rate), start=1):
        reel = reels.setdefault(clip.media, len(reels) + 1)
        start = start_frame(source, rate) + frames(clip.start / 1000, rate)
        record = RECORD_START * round(rate) + at
        track = 'AA/V' if source.video else 'AA'
        lines.append(
            f'{event:03d}  {_reel(source.name, reel):<8} {track:<5} C        '
            f'{timecode(start, rate, source.drop)} '
            f'{timecode(start + length, rate, source.drop)} '
            f'{timecode(record, rate)} {timecode(record + length, rate)}')
        lines.append(f'* FROM CLIP NAME: {source.name}')
        if clip.text:
            said = ' '.join(clip.text.split())
            if clip.who:
                said = f'{clip.who}: {said}'
            lines.append(f'* COMMENT: {said[:200]}')
        lines.append('')
    return '\n'.join(lines) + '\n'


def _rate_xml(rate: Fraction) -> str:
    ntsc = 'TRUE' if rate.denominator == 1001 else 'FALSE'
    return (f'<rate><timebase>{round(rate)}</timebase><ntsc>{ntsc}</ntsc>'
            '</rate>')


def _timecode_xml(count: int, rate: Fraction, drop: bool = False) -> str:
    drop = drop and _dropped(rate) > 0
    return (f'<timecode>{_rate_xml(rate)}<string>'
            f'{timecode(count, rate, drop)}</string><frame>{count}</frame>'
            f'<displayformat>{"DF" if drop else "NDF"}</displayformat>'
            '</timecode>')


def _size_xml(width: int, height: int) -> str:
    return f'<width>{width}</width><height>{height}</height>' \
        if width and height else ''


def _file_xml(file_id: str, source: Source, rate: Fraction,
              channels: int) -> str:
    """A file, in its own frame rate: a rush at 50 frames a second in a
    sequence at 25 is cut where it was chosen."""
    url = 'file://' + quote(str(source.path)) if source.path else ''
    media = ''
    if source.video:
        media += ('<video><samplecharacteristics>' + _rate_xml(rate)
                  + _size_xml(source.width, source.height)
                  + '</samplecharacteristics></video>')
    if channels:
        media += f'<audio><channelcount>{channels}</channelcount></audio>'
    return (f'<file id="{file_id}"><name>{escape(source.name)}</name>'
            f'<pathurl>{escape(url)}</pathurl>{_rate_xml(rate)}'
            f'<duration>{frames(source.duration, rate)}</duration>'
            f'{_timecode_xml(start_frame(source, rate), rate, source.drop)}'
            f'<media>{media}</media></file>')


def fcp7_xml(title: str, clips: list[Clip], sources: dict[str, Source],
             rate: Fraction) -> str:
    """Final Cut 7 XML (xmeml 5): the clips one after the other, the
    picture and each channel of the sound (two microphones are two
    tracks), linked together; the files by their path. A marker on each
    sentence says who speaks and what is said."""
    video: list[str] = []
    audio: list[list[str]] = []         # one list of clips per track
    markers = []
    files_written: set[str] = set()
    total = 0
    size = next(((s.width, s.height) for _c, s, _a, _l
                 in _placed(clips, sources, rate) if s.width and s.height),
                (1920, 1080))
    for number, (clip, source, at, length) in enumerate(
            _placed(clips, sources, rate), start=1):
        total = at + length
        own = source.rate or rate
        channels = min(source.channels, MOST_CHANNELS)
        start = frames(clip.start / 1000, own)
        end = start + max(1, frames(float(length / rate), own))
        said = ' '.join(clip.text.split())
        file_id = f'file-{clip.media[:12]}'
        item = (f'<name>{escape(source.name)}</name>'
                f'<duration>{frames(source.duration, own) or end}'
                f'</duration>{_rate_xml(own)}<start>{at}</start>'
                f'<end>{at + length}</end><in>{start}</in><out>{end}</out>')
        if said:
            comment = f'<comments><mastercomment1>{escape(said[:200])}' \
                      '</mastercomment1></comments>'
        else:
            comment = ''
        while len(audio) < channels:
            audio.append([])
        # The picture and the sounds of a clip, moved and cut together.
        parts = [(f'v{number}', 'video', 1, video)] if source.video else []
        parts += [(f'a{number}' + (f'-{n}' if n > 1 else ''), 'audio', n,
                   audio[n - 1]) for n in range(1, channels + 1)]
        links = ''.join(
            f'<link><linkclipref>{ref}</linkclipref><mediatype>{kind}'
            f'</mediatype><trackindex>{track}</trackindex><clipindex>'
            f'{len(items) + 1}</clipindex></link>'
            for ref, kind, track, items in parts) if len(parts) > 1 else ''
        for ref, kind, track, items in parts:
            if file_id in files_written:
                file_xml = f'<file id="{file_id}"/>'
            else:
                files_written.add(file_id)
                file_xml = _file_xml(file_id, source, own, channels)
            sound = ('<sourcetrack><mediatype>audio</mediatype><trackindex>'
                     f'{track}</trackindex></sourcetrack>') \
                if kind == 'audio' else ''
            items.append(f'<clipitem id="{ref}">{item}{file_xml}{comment}'
                         f'{sound}{links}</clipitem>')
        if said or clip.who:
            markers.append(f'<marker><name>{escape(clip.who or source.name)}'
                           f'</name><comment>{escape(said)}</comment>'
                           f'<in>{at}</in><out>-1</out></marker>')
    tracks = ''.join(f'<track>{"".join(items)}</track>' for items in audio)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE xmeml>\n<xmeml version="5"><sequence id="carnet">'
            f'<name>{escape(title or "Carnet")}</name>'
            f'<duration>{total}</duration>{_rate_xml(rate)}'
            f'{_timecode_xml(RECORD_START * round(rate), rate)}'
            '<media><video><format><samplecharacteristics>'
            f'{_rate_xml(rate)}{_size_xml(*size)}'
            '</samplecharacteristics></format>'
            f'<track>{"".join(video)}</track></video>'
            f'<audio>{tracks}</audio></media>'
            f'{"".join(markers)}</sequence></xmeml>\n')


def subtitle_parts(clips: list[Clip], sources: dict[str, Source],
                   rate: Fraction,
                   transcripts: dict[str, list[tuple[int, int, str]]]
                   ) -> list[tuple[int, int, str]]:
    """What is said, timed (ms) from the start of the edit: by the
    sentences of the transcript where the clip still says the same,
    else the text of the clip over its length."""
    found = []
    for clip, _source, at, length in _placed(clips, sources, rate):
        begin = round(at * 1000 / rate)
        end = round((at + length) * 1000 / rate)
        inside = [part for part in transcripts.get(clip.media, [])
                  if part[0] < clip.end and part[1] > clip.start]
        if ' '.join(' '.join(text for _s, _e, text in inside).split()) \
                != ' '.join(clip.text.split()):
            inside = [(clip.start, clip.end, clip.text)]
        for start, stop, text in inside:
            found.append((begin + max(0, start - clip.start),
                          min(end, begin + stop - clip.start), text))
    return found


def _clock(ms: int) -> str:
    seconds = ms // 1000
    return f'{seconds // 60}:{seconds % 60:02d}'


def script(title: str, clips: list[Clip], names: dict[str, str],
           who: dict[str, str]) -> str:
    """The paper edit as text: who, from which file, when, how long."""
    total = sum(clip.end - clip.start for clip in clips)
    lines = [title, f'{len(clips)} · {_clock(total)}', '']
    at = 0
    for number, clip in enumerate(clips, start=1):
        length = clip.end - clip.start
        speaker = clip.who or who.get(clip.media, '')
        lines.append(f'{number:02d}. [{_clock(at)}] '
                     + (f'{speaker} — ' if speaker else '')
                     + f'{names.get(clip.media, "?")} '
                     f'{_clock(clip.start)}–{_clock(clip.end)} '
                     f'({length / 1000:.1f} s)')
        lines.append(f'    « {" ".join(clip.text.split())} »')
        lines.append('')
        at += length
    return '\n'.join(lines)


def add(clips: list[Clip], clip: Clip) -> list[Clip]:
    """Add a sentence at the end; the next sentence of the same recording
    lengthens the last clip instead (a continuous answer stays one
    clip)."""
    if clips and clips[-1].media == clip.media and \
            clips[-1].who == clip.who and \
            0 <= clip.start - clips[-1].end <= 1500:
        last = clips[-1]
        return [*clips[:-1], Clip(last.media, last.start, clip.end,
                                  f'{last.text} {clip.text}'.strip(),
                                  last.who)]
    return [*clips, clip]
