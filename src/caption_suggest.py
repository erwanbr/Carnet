# caption_suggest.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A caption suggested for a photo, a video or a sound, on this computer.

Gemma (see `gemma`) is given what Carnet knows — the place and the day,
the people in it with their description, the project, the tags and
category, the pins nearby, the beginning of the transcript — and the
picture itself (a RAW's embedded preview, a frame of a video). It writes
a factual caption in the reporter's language; the reporter reads it
before it is kept. Nothing is sent anywhere. This module does not import
GTK.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import gemma
from .transcription import TranscriptionError
from .translation import language_label


@dataclass
class Facts:
    """What is known of a media, for its caption."""

    kind: str = 'photo'             # photo, video, sound
    day: str = ''                   # as people say it: 3 December 2026
    place: str = ''
    people: list[tuple[str, str]] = field(default_factory=list)
    project: str = ''
    tags: list[str] = field(default_factory=list)
    category: str = ''
    nearby: list[str] = field(default_factory=list)  # pins around
    said: str = ''                  # the beginning of its transcript
    caption: str = ''               # one already written, to improve
    # What the template of the captions adds around it: 'place', 'date'.
    added: frozenset[str] = frozenset()


def prompt(facts: Facts, language: str, sees: bool) -> str:
    """The request: the facts, then how to write the caption."""
    lines = []
    # What is added around the caption is not even told: it would be said
    # twice. Nor the pins around, then taken for the place.
    place, date = 'place' not in facts.added, 'date' not in facts.added
    if facts.place and place:
        lines.append(f'Place: {facts.place}')
    if facts.day and date:
        lines.append(f'Date: {facts.day}')
    for name, description in facts.people:
        lines.append(f'Person seen in the picture: {name}'
                     + (f' ({description})' if description else ''))
    if facts.project:
        lines.append(f'Title of the reportage (not a place): '
                     f'{facts.project}')
    if facts.category:
        lines.append(f'Kind of picture: {facts.category}')
    if facts.tags:
        lines.append('Keywords: ' + ', '.join(facts.tags))
    if facts.nearby and place:
        lines.append('Places marked nearby (not where it was taken): '
                     + ', '.join(facts.nearby))
    if facts.said:
        lines.append(f'What is said in it: "{facts.said}"')
    if facts.caption:
        lines.append(f'Caption written so far: {facts.caption}')
    what = {'video': 'a news video', 'sound': 'a recorded interview'}.get(
        facts.kind, 'a news photograph')
    look = ('Look at the picture and describe what it shows. '
            if sees else 'You cannot see it: use only the facts. ')
    if facts.kind == 'sound':
        look = ('Say who speaks and sum up what they say in your own words, '
                'without quoting them. The title of the reportage is that '
                'of the reporter, not of the person who speaks. ')
    asked = ', '.join(['who', 'what', *['where'] * place,
                       *['when'] * date])
    never = ' or '.join([*['the place, the town, the country'] * (not place),
                         *['the date'] * (not date)])
    if never:
        never = (f' Never write {never}: this is added next to the '
                 'caption.')
    return (
        f'Write the caption of {what} for a press agency, in '
        f'{language_label(language)}. {look}One or two factual sentences, '
        f'present tense: {asked}.{never} Use only the names, '
        'places and facts given; never invent a name, a number or an '
        'event; if something is uncertain, say it plainly without '
        'guessing. The people named are in the picture, not behind the '
        'camera. No title, no dateline, no formatting: answer with the '
        'caption only.\n\n' + '\n'.join(lines))


def clean(text: str) -> str:
    """The caption in the model's answer."""
    text = re.sub(r'^\s*(caption|légende|legende)\s*:\s*', '', text.strip(),
                  flags=re.IGNORECASE)
    lines = [line.strip() for line in text.splitlines() if line.strip()
             and not line.strip().startswith(('>', '[', 'llama', 'main:'))]
    caption = ' '.join(lines)
    caption = re.sub(r'^\*\*[^*]+\*\*\s*', '', caption.strip())  # a title
    caption = caption.replace('**', '').replace('__', '')
    caption = _unquoted(caption.strip())
    return re.sub(r'\s{2,}', ' ', caption)


def _unquoted(text: str) -> str:
    """A caption given between quotation marks, without them. Those of
    someone's words in it stay."""
    marks = '"“”«»'
    count = sum(text.count(mark) for mark in marks)
    around = (text[:1] in marks) + (text[-1:] in marks) if text else 0
    return text.strip(marks + ' ') if around == count else text


def suggest(facts: Facts, model: Path, language: str,
            image: Path | None = None,
            cancel: threading.Event | None = None,
            progress: Callable[[str], None] = lambda _t: None) -> str:
    """A caption; raises TranscriptionError (or Cancelled). `progress`
    receives what is written of it so far."""
    caption = clean(gemma.ask(
        model, prompt(facts, language, image is not None), image, cancel,
        lambda text: progress(clean(text)), max_tokens=200,
        temperature=0.3))
    if not caption:
        raise TranscriptionError('the model gave no caption')
    return caption
