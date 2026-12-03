# subtitles.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Subtitles (SRT) from a transcript, original or translated.

Each sentence of the transcript becomes one subtitle or more: lines of
at most 42 characters, two lines at most on screen (as broadcasters
ask); a longer sentence is shared between several subtitles, its time
divided as its text is. A subtitle stays at least a second on screen
when the next one leaves it room. This module does not import GTK.
"""

from __future__ import annotations

import textwrap
from collections.abc import Iterable
from pathlib import Path

LINE = 42               # characters per line
LINES = 2               # lines per subtitle
SHORTEST = 1000         # ms on screen, when there is room


def timecode(ms: int) -> str:
    """00:01:02,345"""
    ms = max(0, int(ms))
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    seconds, ms = divmod(ms, 1000)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}'


def _screens(text: str) -> list[list[str]]:
    """The text in lines, by groups of what fits on screen."""
    lines = textwrap.wrap(' '.join(text.split()), LINE,
                          break_long_words=True, break_on_hyphens=False)
    return [lines[i:i + LINES] for i in range(0, len(lines), LINES)]


def cues(parts: Iterable[tuple[int, int, str]]
         ) -> list[tuple[int, int, list[str]]]:
    """(start ms, end ms, lines) of each subtitle."""
    found: list[tuple[int, int, list[str]]] = []
    for start, end, text in parts:
        screens = _screens(text)
        if not screens:
            continue
        end = max(end, start)
        total = sum(len(' '.join(s)) for s in screens)
        at = start
        for screen in screens:
            share = (end - start) * len(' '.join(screen)) // max(total, 1)
            found.append((at, at + share, screen))
            at += share
        last = found[-1]
        found[-1] = (last[0], end, last[2])
    # Long enough to be read, never over the next one.
    timed = []
    for index, (start, end, lines) in enumerate(found):
        following = found[index + 1][0] if index + 1 < len(found) \
            else None
        end = max(end, start + SHORTEST)
        if following is not None:
            end = min(end, max(following, start + 1))
        timed.append((start, end, lines))
    return timed


def srt(parts: Iterable[tuple[int, int, str]]) -> str:
    """The SRT text of a transcript's segments."""
    blocks = [f'{number}\n{timecode(start)} --> {timecode(end)}\n'
              + '\n'.join(lines)
              for number, (start, end, lines)
              in enumerate(cues(parts), start=1)]
    return '\n\n'.join(blocks) + '\n' if blocks else ''


def file_name(media_name: str, language: str) -> str:
    """interview.MOV, 'fr' -> interview.fr.srt (players find it so)."""
    stem = Path(media_name).stem
    return f'{stem}.{language}.srt' if language else f'{stem}.srt'
