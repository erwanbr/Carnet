# resolve.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What Carnet knows of the videos and sounds, for DaVinci Resolve.

Resolve reads no XMP: it imports metadata into the clips that are already
in the Media Pool of the open project, from a CSV with one line per file
(File > Import Metadata To > Media Pool). The clips are found by their
name, their folder and their timecode; nothing is written in the files.

- `File Name` must be the first thing of the file: UTF-8, no BOM;
- keywords and people are separated by commas;
- the stars and the colour are given twice, in `Rating` and `Flags` and
  as keywords: the names of these columns are not documented;
- a person who asked for anonymity is not named: a keyword says so.

This module does not import GTK.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass, field
from fractions import Fraction
from gettext import gettext as _
from gettext import ngettext

from .db import REJECTED, Media
from .media import category_label
from .paper_edit import Source, frames, start_frame, timecode

COLUMNS = ('File Name', 'Clip Directory', 'Start TC', 'End TC',
           'Description', 'Keywords', 'People', 'Comments', 'Rating',
           'Flags', 'Location', 'Shot Type', 'Date Recorded',
           'Camera Type', 'Program Name')
# Carnet's labels, all among the colours of Resolve's flags.
FLAGS = {'red': 'Red', 'yellow': 'Yellow', 'green': 'Green',
         'blue': 'Blue', 'purple': 'Purple'}


@dataclass
class Entry:
    """A video or a sound, and its file on this computer."""

    media: Media
    source: Source
    people: list[str] = field(default_factory=list)
    protected: bool = False     # shows someone who asked for anonymity


def _one_line(text: str) -> str:
    return ' '.join(text.split())


def _listed(values: Iterable[str]) -> str:
    """Values separated by commas, each once, none with a comma."""
    clean = (_one_line(value.replace(',', ' ')) for value in values)
    return ', '.join(dict.fromkeys(value for value in clean if value))


def _keywords(entry: Entry) -> str:
    media = entry.media
    words = [*media.tags]
    if media.place:
        words.append(media.place)
    if media.rating == REJECTED:
        words.append(_('Rejected'))
    elif media.rating > 0:
        words.append(ngettext('%d star', '%d stars', media.rating)
                     % media.rating)
    if media.label:
        words.append({'red': _('Red'), 'yellow': _('Yellow'),
                      'green': _('Green'), 'blue': _('Blue'),
                      'purple': _('Purple')}.get(media.label, ''))
    if media.category:
        words.append(category_label(media.category))
    if entry.protected:
        words.append(_('Anonymity requested'))
    if media.veiled:
        words.append(_('Hard images'))
    return _listed(words)


def _comments(media: Media) -> str:
    parts = [media.place]
    if media.latitude is not None and media.longitude is not None:
        parts.append(f'{media.latitude:.6f}, {media.longitude:.6f}')
    return ' · '.join(_one_line(part) for part in parts if part)


def metadata_csv(entries: Iterable[Entry], project_title: str,
                 rate: Fraction) -> str:
    """The CSV; `rate`: that of the timecode of the sounds, which have
    none of their own (Resolve counts them in that of the project)."""
    text = io.StringIO()
    writer = csv.writer(text, lineterminator='\n')
    writer.writerow(COLUMNS)
    for entry in entries:
        media, source = entry.media, entry.source
        own = source.rate or rate
        first = last = ''
        if source.duration:
            start = start_frame(source, own)
            first = timecode(start, own, source.drop)
            last = timecode(start + frames(source.duration, own), own,
                            source.drop)
        writer.writerow((
            source.name,
            str(source.path.parent) if source.path else '',
            first, last, _one_line(media.caption), _keywords(entry),
            _listed(entry.people), _comments(media),
            media.rating if media.rating > 0 else '',
            FLAGS.get(media.label, ''), _one_line(media.place),
            category_label(media.category) if media.category else '',
            media.captured_at.replace('T', ' '), media.camera,
            _one_line(project_title)))
    return text.getvalue()
