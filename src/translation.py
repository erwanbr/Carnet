# translation.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Transcripts translated on this computer, with llama.cpp.

An interview in Ukrainian, Arabic or English becomes readable in the
reporter's language without leaving the computer, by Gemma (see
`gemma`). Segments are translated by batches of numbered lines, so that
each translated sentence stays beside its original (and its time in the
recording). This module does not import GTK.
"""

from __future__ import annotations

import locale
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path

from . import gemma
from .transcription import Cancelled, TranscriptionError

BATCH = 12                  # segments per request
NAMES = {'fr': 'French', 'en': 'English', 'es': 'Spanish', 'de': 'German',
         'it': 'Italian', 'pt': 'Portuguese', 'ar': 'Arabic',
         'uk': 'Ukrainian', 'ru': 'Russian', 'nl': 'Dutch', 'pl': 'Polish',
         'tr': 'Turkish', 'fa': 'Persian', 'he': 'Hebrew', 'zh': 'Chinese',
         'ja': 'Japanese', 'ko': 'Korean', 'hi': 'Hindi', 'sw': 'Swahili',
         'ca': 'Catalan', 'el': 'Greek', 'ro': 'Romanian'}
_NUMBERED = re.compile(r'^\s*(\d+)\s*[.)]\s*(.*?)\s*$')
TranslationError = TranscriptionError


def user_language() -> str:
    """The two letter code of the language Carnet is used in."""
    for variable in ('LANGUAGE', 'LC_ALL', 'LC_MESSAGES', 'LANG'):
        value = os.environ.get(variable, '')
        code = value.split(':')[0][:2].lower()
        if code.isalpha() and code not in ('c', 'po'):
            return code
    code = (locale.getlocale()[0] or 'en')[:2].lower()
    return code if code.isalpha() else 'en'


def language_label(code: str) -> str:
    """The English name of a language, for the model's instructions."""
    return NAMES.get(code, code)


def prompt(lines: list[str], source: str, target: str) -> str:
    """The request for one batch."""
    origin = (f'from {language_label(source)} ' if source else '')
    numbered = '\n'.join(f'{n}. {" ".join(text.split())}'
                         for n, text in enumerate(lines, 1))
    return (
        f'Translate the following numbered lines {origin}into '
        f'{language_label(target)}. They are consecutive sentences of a '
        'recorded interview. Translate faithfully, keep the tone, do not '
        'add anything. Answer with exactly the same numbering, one '
        'translated line per number, and nothing else.\n\n' + numbered)


def parse_answer(text: str, count: int) -> list[str | None]:
    """The translated lines by number (None where one is missing)."""
    text = text.rpartition('<start_of_turn>model')[2]
    text = text.replace('[end of text]', '')     # llama.cpp's own mark
    found: list[str | None] = [None] * count
    for line in text.splitlines():
        match = _NUMBERED.match(line.replace('<end_of_turn>', ''))
        if match:
            number = int(match.group(1))
            if 1 <= number <= count and found[number - 1] is None and \
                    match.group(2):
                found[number - 1] = match.group(2)
    return found


def translate(texts: list[str], source: str, target: str, model: Path,
              progress: Callable[[float], None] = lambda _f: None,
              cancel: threading.Event | None = None) -> list[str]:
    """Translate sentences; a sentence the model skipped stays as it was.

    Raises TranslationError or Cancelled.
    """
    result = list(texts)
    batches = range(0, len(texts), BATCH)
    for done, first in enumerate(batches):
        if cancel is not None and cancel.is_set():
            raise Cancelled('translation stopped')
        lines = texts[first:first + BATCH]
        budget = 64 + 4 * sum(len(line) for line in lines)
        answer = gemma.ask(model, prompt(lines, source, target), None,
                           cancel, max_tokens=min(4096, budget),
                           temperature=0.1)
        for offset, line in enumerate(parse_answer(answer, len(lines))):
            if line:
                result[first + offset] = line
        progress((done + 1) / len(batches))
    return result
