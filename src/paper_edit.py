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
- the script as text, with timecodes and durations, for the newsroom.

The start timecode and frame rate of each file are read by ffprobe
(none: 00:00:00:00). This module does not import GTK.
"""

from __future__ import annotations

import json
import shutil
import subprocess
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


@dataclass
class Source:
    """What the export needs of a file."""

    path: Path | None
    name: str
    video: bool                 # a video (with its sound), else sound
    start: float = 0.0          # its own timecode at its start (seconds)
    rate: Fraction | None = None    # its frame rate, if a video
    duration: float = 0.0       # seconds


def _timecode_seconds(text: str, rate: Fraction) -> float | None:
    """'10:02:03:12' (or ;12) at a frame rate -> seconds."""
    parts = text.replace(';', ':').split(':')
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return None
    hours, minutes, seconds, frames = map(int, parts)
    base = round(rate)
    return (hours * 3600 + minutes * 60 + seconds) + frames / base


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
    for stream in streams:
        if stream.get('codec_type') == 'video' and source.rate is None:
            rate = stream.get('avg_frame_rate') or stream.get('r_frame_rate')
            try:
                value = Fraction(rate)
                if value > 0:
                    source.rate = closest_rate(value)
            except (ValueError, ZeroDivisionError, TypeError):
                pass
        tags.update(stream.get('tags') or {})
    timecode = next((v for k, v in tags.items() if k.lower() == 'timecode'),
                    '')
    if timecode:
        start = _timecode_seconds(timecode, source.rate or Fraction(25))
        if start is not None:
            source.start = start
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


def frames(seconds: float, rate: Fraction) -> int:
    """Whole frames at a rate (counted at its rounded base, as non drop
    frame timecode does)."""
    return int(round(seconds * round(rate)))


def timecode(count: int, rate: Fraction) -> str:
    base = round(rate)
    count = max(0, count)
    hours, rest = divmod(count, 3600 * base)
    minutes, rest = divmod(rest, 60 * base)
    seconds, frame = divmod(rest, base)
    return f'{hours % 24:02d}:{minutes:02d}:{seconds:02d}:{frame:02d}'


def _reel(name: str, number: int) -> str:
    return f'AX{number:02d}'[:8]


def edl(title: str, clips: list[Clip], sources: dict[str, Source],
        rate: Fraction) -> str:
    """CMX 3600: one event per clip, the clip's name in a comment."""
    lines = [f'TITLE: {title[:70] or "Carnet"}', 'FCM: NON-DROP FRAME', '']
    record = frames(RECORD_START, rate)
    reels: dict[str, int] = {}
    event = 0
    for clip in clips:
        source = sources.get(clip.media)
        if source is None:
            continue
        event += 1
        reel = reels.setdefault(clip.media, len(reels) + 1)
        start = frames(source.start + clip.start / 1000, rate)
        end = frames(source.start + clip.end / 1000, rate)
        length = max(1, end - start)
        track = 'AA/V' if source.video else 'AA'
        lines.append(
            f'{event:03d}  {_reel(source.name, reel):<8} {track:<5} C        '
            f'{timecode(start, rate)} {timecode(start + length, rate)} '
            f'{timecode(record, rate)} {timecode(record + length, rate)}')
        lines.append(f'* FROM CLIP NAME: {source.name}')
        if clip.text:
            said = ' '.join(clip.text.split())
            if clip.who:
                said = f'{clip.who}: {said}'
            lines.append(f'* COMMENT: {said[:200]}')
        lines.append('')
        record += length
    return '\n'.join(lines) + '\n'


def _rate_xml(rate: Fraction) -> str:
    ntsc = 'TRUE' if rate.denominator == 1001 else 'FALSE'
    return (f'<rate><timebase>{round(rate)}</timebase><ntsc>{ntsc}</ntsc>'
            '</rate>')


def fcp7_xml(title: str, clips: list[Clip], sources: dict[str, Source],
             rate: Fraction) -> str:
    """Final Cut 7 XML (xmeml 5): the clips one after the other, video
    and sound, the files linked by their path."""
    video, audio = [], []
    files_written: set[str] = set()
    at = 0
    for number, clip in enumerate(clips, start=1):
        source = sources.get(clip.media)
        if source is None:
            continue
        start = frames(clip.start / 1000, rate)
        end = max(start + 1, frames(clip.end / 1000, rate))
        length = end - start
        file_id = f'file-{clip.media[:12]}'
        if file_id in files_written:
            file_xml = f'<file id="{file_id}"/>'
        else:
            files_written.add(file_id)
            url = 'file://' + quote(str(source.path)) if source.path \
                else ''
            media = ('<media>' + ('<video><samplecharacteristics>'
                                  f'{_rate_xml(source.rate or rate)}'
                                  '</samplecharacteristics></video>'
                                  if source.video else '')
                     + '<audio><channelcount>2</channelcount></audio>'
                     '</media>')
            file_xml = (
                f'<file id="{file_id}"><name>{escape(source.name)}</name>'
                f'<pathurl>{escape(url)}</pathurl>{_rate_xml(rate)}'
                f'<duration>{frames(source.duration, rate)}</duration>'
                f'<timecode>{_rate_xml(rate)}<string>'
                f'{timecode(frames(source.start, rate), rate)}</string>'
                f'<frame>{frames(source.start, rate)}</frame>'
                '<displayformat>NDF</displayformat></timecode>'
                f'{media}</file>')
        item = (f'<name>{escape(source.name)}</name>'
                f'<duration>{frames(source.duration, rate) or end}'
                f'</duration>{_rate_xml(rate)}<start>{at}</start>'
                f'<end>{at + length}</end><in>{start}</in><out>{end}</out>'
                f'{file_xml}')
        comment = escape(' '.join(clip.text.split())[:200])
        if comment:
            item += f'<comments><mastercomment1>{comment}</mastercomment1>' \
                    '</comments>'
        if source.video:
            video.append(f'<clipitem id="v{number}">{item}</clipitem>')
            item = item.replace(file_xml, f'<file id="{file_id}"/>')
        audio.append(f'<clipitem id="a{number}">{item}'
                     '<sourcetrack><mediatype>audio</mediatype>'
                     '<trackindex>1</trackindex></sourcetrack></clipitem>')
        at += length
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE xmeml>\n<xmeml version="5"><sequence id="carnet">'
            f'<name>{escape(title or "Carnet")}</name>'
            f'<duration>{at}</duration>{_rate_xml(rate)}'
            '<media><video><format><samplecharacteristics>'
            f'{_rate_xml(rate)}</samplecharacteristics></format>'
            f'<track>{"".join(video)}</track></video>'
            f'<audio><track>{"".join(audio)}</track></audio></media>'
            '</sequence></xmeml>\n')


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
