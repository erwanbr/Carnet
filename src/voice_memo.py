# voice_memo.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Voice memos: said into the computer, kept, and written down.

The sound is recorded by GStreamer (the default microphone, Opus in an
Ogg file), kept in the project's Files (folder "Voice memos"), then
transcribed on this computer by whisper.cpp (see `transcription`); what
was said goes into a note of its own, after the time and length of the
memo (before December 2026, all those of a day shared one). When several people speak (see `speakers`), each
turn has its line, after the name of who speaks. This module does not
import GTK.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version('Gst', '1.0')
from gi.repository import GLib, Gst  # noqa: E402

from .richtext import BOLD, PARAGRAPH, Block, to_markdown  # noqa: E402

SOURCE = 'autoaudiosrc'          # the default microphone
PIPELINE = ('{source} ! audioconvert ! audioresample ! '
            'audio/x-raw,rate=48000,channels=1 ! '
            'level name=level interval=100000000 post-messages=true ! '
            'audioconvert ! opusenc bitrate=48000 ! oggmux ! '
            'filesink name=sink')


# The start of a memo in its note, and its file, whatever the language.
_HEAD = re.compile(r'(\d\d:\d\d) · ')
_FILE = re.compile(r'(\d{4}-\d\d-\d\d) (\d\d)\.(\d\d)\.\d\d\.ogg$')


class RecordingError(Exception):
    pass


def file_name(when: datetime) -> str:
    # Translators: the file of a voice memo; keep the extension.
    return when.strftime(_('Memo %Y-%m-%d %H.%M.%S.ogg'))


def length_text(seconds: float) -> str:
    seconds = round(seconds)
    return f'{seconds // 60}:{seconds % 60:02d}'


def entry(when: datetime, seconds: float, text: str,
          problem: str = '') -> str:
    """The memo in the note (Markdown): its time and length, then what
    was said, or why it is not written down."""
    start = head(when, seconds)
    if text.strip():
        return f'{start}\n\n{text.strip()}'
    if problem:
        return f'{start}\n\n_{_("Not written down: %s") % problem}_'
    return f'{start}\n\n_{_("Nothing was heard.")}_'


def head(when: datetime, seconds: float) -> str:
    """The first line of a memo in its note."""
    return _('**%(time)s** · voice memo, %(length)s') % {
        'time': when.strftime('%H:%M'), 'length': length_text(seconds)}


def title(text: str, longest: int = 42) -> str:
    """What a memo is called: its first sentence, or as many of its
    words as fit."""
    words = text.split()
    chosen = ''
    for word in words:
        if chosen and len(chosen) + 1 + len(word) > longest:
            return chosen.rstrip(',;:') + '…'
        chosen = f'{chosen} {word}'.strip()
        if word[-1] in '.!?…' and len(chosen) > 8:
            break
    return chosen.rstrip('.')


def alone(lines: list[str]) -> bool:
    """Whether the text of a note is one memo, or one conversation, and
    nothing before it."""
    return bool(lines) and is_head(lines[0]) and \
        sum(map(is_head, lines)) == 1


def conversation(parts: list[tuple[int, int, str]],
                 voices: list[int]) -> str:
    """What several people said (Markdown), a line each time another one
    speaks; '' when one voice only was heard. A sentence of nobody
    (-1) goes with the one before."""
    if len({v for v in voices if v >= 0}) < 2:
        return ''
    turns: list[tuple[int, list[str]]] = []
    last = next(v for v in voices if v >= 0)
    for (_start, _end, text), voice in zip(parts, voices):
        last = voice if voice >= 0 else last
        if not turns or turns[-1][0] != last:
            turns.append((last, []))
        turns[-1][1].append(text.strip())
    return to_markdown(
        Block(PARAGRAPH, [(_('Speaker %d') % (voice + 1),
                           frozenset({BOLD})),
                          (': ' + ' '.join(said), frozenset())])
        for voice, said in turns)


def is_head(line: str) -> bool:
    """Whether a line of a note (its text) starts a memo."""
    return _HEAD.match(line) is not None


def speaker(block: Block) -> str:
    """Who speaks on a line of a memo: the bold text before its colon
    ('' when there is none)."""
    if block.kind != PARAGRAPH or len(block.runs) < 2:
        return ''
    (name, styles), (after, _styles) = block.runs[:2]
    return name if BOLD in styles and name.strip() and \
        after.lstrip().startswith(':') else ''


def add_to_body(body: str, memo: str) -> str:
    return f'{body.rstrip()}\n\n{memo}' if body.strip() else memo


def sounds(lines: list[str], day: str | None, files: list) -> dict:
    """The file of each memo of a note: {line: file}.

    `lines` is the text of the note, `files` those of the project. A memo
    is found by its day and time, those of the same minute in their
    order. If the note is of another day (moved, or a memo stopped after
    midnight), by its time alone, when only one day has it."""
    by_time: dict[str, dict[str, list]] = {}
    for file in sorted(files, key=lambda f: f.name):
        match = _FILE.search(file.name)
        if match:
            when, hour, minute = match.groups()
            by_time.setdefault(f'{hour}:{minute}', {}).setdefault(
                when, []).append(file)
    found, seen = {}, {}
    for index, line in enumerate(lines):
        match = _HEAD.match(line)
        if not match:
            continue
        time = match[1]
        days = by_time.get(time, {})
        same = days.get(day or '')
        if same is None and len(days) == 1:
            same = next(iter(days.values()))
        rank = seen[time] = seen.get(time, -1) + 1
        if same and rank < len(same):
            found[index] = same[rank]
    return found


class Recorder:
    """One recording into `target`; `level(fraction)` hears the
    microphone (0 silence, 1 loud) ten times a second."""

    def __init__(self, target: Path,
                 level: Callable[[float], None] = lambda _l: None):
        if not Gst.is_initialized():
            Gst.init(None)
        self.target = target
        self._level = level
        self._finished: Callable[[str], None] | None = None
        try:
            self.pipeline = Gst.parse_launch(PIPELINE.format(source=SOURCE))
        except GLib.Error as error:
            raise RecordingError(error.message) from error
        self.pipeline.get_by_name('sink').set_property(
            'location', str(target))
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        self._watch = bus.connect('message', self._on_message)
        self.started: float | None = None

    def start(self) -> None:
        if self.pipeline.set_state(Gst.State.PLAYING) == \
                Gst.StateChangeReturn.FAILURE:
            raise RecordingError(_('The microphone cannot be used'))
        self.started = GLib.get_monotonic_time() / 1e6

    @property
    def seconds(self) -> float:
        if self.started is None:
            return 0.0
        return GLib.get_monotonic_time() / 1e6 - self.started

    def stop(self, finished: Callable[[str], None]) -> None:
        """Ends the file properly; `finished('')` once it is written
        (or with the error)."""
        self._finished = finished
        self.pipeline.send_event(Gst.Event.new_eos())

    def cancel(self) -> None:
        self._close()
        self.target.unlink(missing_ok=True)

    def _close(self) -> None:
        self.pipeline.set_state(Gst.State.NULL)
        bus = self.pipeline.get_bus()
        bus.disconnect(self._watch)
        bus.remove_signal_watch()

    def _on_message(self, _bus, message) -> None:
        if message.type == Gst.MessageType.ELEMENT:
            structure = message.get_structure()
            if structure is not None and structure.get_name() == 'level':
                peak = structure.get_value('peak')
                if peak:
                    decibels = max(peak)
                    self._level(min(1.0, max(0.0, (decibels + 60) / 60)))
        elif message.type == Gst.MessageType.EOS:
            self._close()
            if self._finished is not None:
                self._finished('')
        elif message.type == Gst.MessageType.ERROR:
            error, _debug = message.parse_error()
            self._close()
            if self._finished is not None:
                self._finished(error.message)
            else:
                self._level(-1.0)       # tells the dialog it stopped
