# interpreter.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A pocket interpreter that needs no network.

The reporter speaks (or types) in their language, the screen shows it in
the other person's language, in large letters; the other person answers,
the reporter reads it in theirs. Each turn is recorded from the
microphone, or found in a conversation listened to without a break (see
`listener`), written down by Cohere, or by Whisper for the languages it
does not know (the language given, not guessed: a short sentence is
easily mistaken), and translated by Gemma,
which llama.cpp's server keeps loaded for the time of the conversation,
on a socket of this computer only (see `meaning`). The conversation has
a note of its own. The recordings are not kept. This module
does not import GTK.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from gettext import gettext as _

from . import gemma
from .transcription import TranscriptionError, threads_for_model
from .translation import language_label

ME, THEM = 'me', 'them'
SLOTS = {ME: 0, THEM: 1}    # of llama.cpp's server
_PREFIX = re.compile(r'^\s*(translation|traduction)\s*:\s*', re.IGNORECASE)


InterpreterError = TranscriptionError


@dataclass
class Turn:
    """One sentence of the conversation, and its translation."""

    who: str                # ME or THEM
    said: str
    source: str             # language codes
    translated: str
    target: str
    at: datetime
    sound: bytes = b''      # of a conversation, until it is kept


# -- the model's request ------------------------------------------------------

def prompt(text: str, source: str, target: str) -> str:
    """The request for one sentence. The sentences said before are NOT
    given: with them, a small model mixes them in (a mine became a
    pencil, a third three quarters)."""
    return (
        'You interpret a conversation between a journalist and a person '
        'they meet.\n\n'
        f'Translate the {language_label(source)} sentence below into '
        f'{language_label(target)}. Translate faithfully, word for word '
        'where you can: keep every number, quantity, fraction, date and '
        'name exactly as said, keep the tone and the register, do not '
        'add anything and do not explain. Answer with the '
        f'{language_label(target)} translation only.\n\n'
        f'{language_label(source)} sentence: ' + ' '.join(text.split()))


def clean(answer: str) -> str:
    """The translation alone, from the model's answer."""
    lines = [line.strip() for line in answer.strip().splitlines()
             if line.strip()]
    if not lines:
        return ''
    text = _PREFIX.sub('', ' '.join(lines))
    if len(text) > 1 and text[0] in '"“«' and text[-1] in '"”»':
        text = text[1:-1].strip()
    return text


# -- the conversation kept ----------------------------------------------------

def entry(turns: list[Turn], names: dict[str, str] | None = None) -> str:
    """A conversation as Markdown for its note: who speaks, then the
    sentence in the reporter's language, and in the other's as a
    quotation."""
    if not turns:
        return ''
    names = names or {}
    me = names.get(ME) or _('Me')
    them = names.get(THEM) or _('Them')
    first = turns[0].at.strftime('%H:%M')
    codes = (turns[0].source, turns[0].target)
    if turns[0].who == THEM:
        codes = codes[::-1]
    pair = f'{language_label(codes[0])} – {language_label(codes[1])}' \
        if turns[0].source else ''
    parts = [f'**{first}** · ' + _('conversation through the interpreter')
             + (f' ({pair})' if pair else '')]
    for turn in turns:
        speaker, mine, theirs = (me, turn.said, turn.translated) \
            if turn.who == ME else (them, turn.translated, turn.said)
        parts.append(f'**{speaker}**: {mine}\n> {theirs}')
    return '\n\n'.join(parts)


def first_name(name: str) -> str:
    """What the buttons call someone: the first word of their name."""
    words = name.split()
    return words[0] if words else ''


# -- llama.cpp's server, for a conversation ---------------------------------

class Server(gemma.Server):
    """Gemma, for the time of the conversation. `wait` before the first
    translation."""

    def options(self) -> list[str]:
        # One slot for each person, which keeps the instructions of their
        # direction read (--swa-full: without it, Gemma reads them again
        # at each sentence). Writing is faster, and steadier, on few
        # threads: memory is what it waits for.
        threads = threads_for_model()
        return ['-c', '8192', '-np', '2', '--swa-full',
                '-t', str(min(4, threads)), '-tb', str(threads)]

    def prepare(self, source: str, target: str, who: str = ME) -> None:
        """Read the instructions of one direction before its first
        sentence. Nothing is lost if it fails."""
        try:
            self.ask(prompt('', source, target), timeout=120, max_tokens=1,
                     id_slot=SLOTS[who])
        except InterpreterError:
            pass

    def translate(self, text: str, source: str, target: str,
                  who: str = ME,
                  progress: Callable[[str], None] = lambda _t: None) -> str:
        """The translation; `progress` receives what is written of it so
        far, word after word."""
        def written(answer: str) -> None:
            shown = clean(answer).lstrip('"“« ')
            if shown:
                progress(shown)

        return clean(self.ask(
            prompt(text, source, target), None, written, 120,
            max_tokens=min(1024, 64 + 4 * len(text)), temperature=0,
            id_slot=SLOTS[who]))


def heard(parts: list[tuple[int, int, str]]) -> str:
    """The sentence heard, in one line."""
    return ' '.join(' '.join(text.split()) for _s, _e, text in parts
                    if text.strip())
