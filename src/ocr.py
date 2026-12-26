# ocr.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Printed writing read by Tesseract, on this computer, in a second or
two: before Gemma, which looks at a photo for minutes on a small computer
(see `photo_notes`). It does not read handwriting; it says how sure it is
of each word, and Gemma takes over when it is not. This module does not
import GTK.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .transcription import _run

SURE = 80               # of 100, from which a word is taken as read
MOST_SURE = 0.75        # of the words, sure: the text is taken as read
LANGUAGES = {'fr': 'fra', 'en': 'eng', 'de': 'deu', 'es': 'spa',
             'it': 'ita', 'pt': 'por', 'nl': 'nld', 'pl': 'pol',
             'ro': 'ron', 'tr': 'tur', 'ca': 'cat', 'uk': 'ukr',
             'ru': 'rus', 'ar': 'ara', 'el': 'ell'}
COLUMN, ANYWHERE = '4', '11'        # how the writing is laid out


@dataclass
class Line:
    words: list[tuple[str, float]]      # the word, how sure (0 to 100)

    @property
    def text(self) -> str:
        return ' '.join(word for word, _sure in self.words)

    @property
    def sure(self) -> bool:
        return all(sure >= SURE for word, sure in self.words
                   if any(c.isalnum() for c in word))


def fold(text: str) -> str:
    """Without accents nor capitals, which are often misread."""
    return ''.join(c for c in unicodedata.normalize('NFD', text)
                   if not unicodedata.combining(c)).casefold()


def program() -> str | None:
    """Tesseract (`CARNET_TESSERACT` overrides), if it is installed."""
    override = os.environ.get('CARNET_TESSERACT')
    if override is not None:
        return override if os.access(override, os.X_OK) else None
    return shutil.which('tesseract')


def languages(tesseract: str, user: str) -> str:
    """The languages to read, of those installed: the reporter's, French
    and English; '' when none is."""
    try:
        listed = subprocess.run(
            [tesseract, '--list-langs'], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors='replace', timeout=20,
            check=False).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return ''
    wanted = dict.fromkeys(LANGUAGES[code] for code in (user, 'fr', 'en')
                           if code in LANGUAGES)
    return '+'.join(code for code in wanted if code in listed)


def parse(table: str) -> list[Line]:
    """The lines of Tesseract's table (TSV), from the top."""
    lines: dict[tuple[str, ...], list[tuple[str, float]]] = {}
    for row in table.splitlines():
        cells = row.split('\t')
        if len(cells) < 12 or cells[0] != '5' or \
                not any(c.isalnum() for c in cells[11]) and \
                cells[11].strip() not in ('-', '–', '—', ':'):
            continue
        try:
            sure = float(cells[10])
        except ValueError:
            continue
        lines.setdefault(tuple(cells[1:5]), []).append(
            (cells[11].strip(), sure))
    return [line for line in map(Line, lines.values())
            if any(c.isalnum() for c in line.text)]


def read(picture: Path, layout: str, langs: str, tesseract: str,
         cancel: threading.Event | None = None) -> list[Line]:
    """The writing of a picture; raises TranscriptionError or
    Cancelled."""
    with tempfile.TemporaryDirectory(dir=picture.parent,
                                     prefix='.ocr-') as folder:
        table = Path(folder) / 'table.tsv'
        _run([tesseract, str(picture), '-', '-l', langs, '--psm', layout,
              '-c', 'tessedit_create_tsv=1'], cancel, output=table)
        return parse(table.read_text(encoding='utf-8', errors='replace'))


def well_read(lines: list[Line], seen: int) -> bool:
    """Whether the text can be trusted: nearly every word is sure, and
    no line of those `seen` in the photo was passed over (handwriting
    beside print)."""
    words = [sure for line in lines for word, sure in line.words
             if sum(c.isalnum() for c in word) > 1]
    sure = sum(1 for one in words if one >= SURE)
    return sure >= 2 and sure >= MOST_SURE * len(words) and \
        len(lines) >= 0.6 * seen


# -- identity documents --------------------------------------------------

_DOCUMENT = re.compile(
    r'carte nationale|carte d.identite|identity card|passeport|passport'
    r'|permis de conduire|driving licen[cs]e|titre de sejour'
    r'|residence permit|\bnom\W+surname')
_SURNAME = re.compile(r'\W*(nom|surname|last name)\b(?!\s*d)')
_GIVEN = re.compile(r'\W*(prenoms?|given names?|first names?)\b')
_VALUE = re.compile(r'[:=]\s*(.+)$')
# What comes after the names on a card: they are not looked for further.
_AFTER = re.compile(r'\d|\b(sexe?|nationalit\w*|naiss\w*|birth|fra)\b')


def _name_in(line: Line) -> str:
    """The line, when it is surely a name and nothing else."""
    text = line.text.strip(' .,;:')
    return text if line.sure and 1 < len(text) <= 60 and all(
        c.isalpha() or c in " -'’,." for c in text) else ''


def identity(lines: list[Line]) -> str:
    """The given names and surname of an identity card or a passport,
    by its labels; '' when it is not one, or not surely read."""
    folded = [fold(line.text) for line in lines]
    if not any(_DOCUMENT.search(text) for text in folded):
        return ''
    start = next((i for i, text in enumerate(folded)
                  if _SURNAME.match(text)), None)
    if start is None:
        return ''
    names: list[str] = []
    for line, text in zip(lines[start:], folded[start:]):
        if _SURNAME.match(text) or _GIVEN.match(text):
            said = _VALUE.search(line.text)     # beside its label
            if said is None:
                continue
            words = said[1].split()
            line = Line(line.words[-len(words):])
        elif _AFTER.search(text):
            break
        name = _name_in(line)
        if name:
            names.append(name)
        if len(names) == 2:
            surname, given = names
            return f'{" ".join(given.replace(",", " ").split())} {surname}'
    return ''
