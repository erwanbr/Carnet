# facts.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The facts to check before writing: in what was said and written.

In the transcripts and the notes, the sentences that carry something a
reader can check — a number (in figures or in words, English or
French), a percentage, an amount, a year or a month, an institution's
acronym — become a list to tick, each line leading back to where it was
said (the interview, at its minute, and who speaks) or written. Each
sentence has a stable key (its project, its source and its words): the
state given to it (checked, wrong, not worth checking, a comment) is a
record of the
project, synchronised. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from .textutils import fold

CHECKED, WRONG = 'checked', 'wrong'
IRRELEVANT = 'irrelevant'      # not worth checking

_FIGURES = r'\d+(?:[\s.,]\d{3})*(?:[.,]\d+)?'
_PATTERNS = [
    # 300, 1 200, 3,5, 2023, 40 %, 12,500 FCFA, $3…
    # (never a time of day nor a length: 07:41, 0:38)
    re.compile(r'(?<![\w:])[$€£]?\s?' + _FIGURES +
               r'(?:\s?(?:%|‰|°C?|km|kg|m|€|\$|£|FCFA|CFA|USD|EUR))?'
               r'(?![\w:])'),
    # numbers in words, the ones that are facts more than manners: tens,
    # and what counts (three hundred, deux mille…)
    re.compile(r'(?i)\b(?:(?:one|two|three|four|five|six|seven|eight|'
               r'nine|ten|a few|several|un|une|deux|trois|quatre|cinq|'
               r'six|sept|huit|neuf|dix|plusieurs|quelques)[\s-]+)?'
               r'(?:hundreds?|thousands?|millions?|billions?|'
               r'dozens?|percent|per cent|half|third|quarter|double|'
               r'twice|triple|tripled|doubled|halved|cents?|mille|'
               r'milliers?|milliards?|douzaines?|pour cent|moitié|'
               r'tiers|quart|triplé|doublé|twenty|thirty|forty|fifty|'
               r'sixty|seventy|eighty|ninety|vingt|trente|quarante|'
               r'cinquante|soixante|quatre-vingts?|cents)\b'),
    # months
    re.compile(r'(?i)\b(?:january|february|march|april|may|june|july|'
               r'august|september|october|november|december|janvier|'
               r'février|mars|avril|mai|juin|juillet|août|septembre|'
               r'octobre|novembre|décembre)\b'),
    # acronyms of institutions (UNHCR, ONU, PAM), not a shout of one word
    re.compile(r'\b[A-Z][A-Z0-9]{1,6}\b'),
]
_NOT_ACRONYMS = {'OK', 'TV', 'AM', 'PM', 'I', 'A', 'AU', 'OH', 'AH', 'EH'}
# An interview quoted into a note: « words », then who said them and when.
_QUOTED = re.compile(r'«.*»\s*')
_SAID_BY = re.compile(r'—\s.*,\s(?:(\d+):)?(\d{1,2}):(\d\d)'
                      r'(?:\s\([^()]*\))?\s*')
_SENTENCE = re.compile(r'[^.!?…]+[.!?…]*["»”]?')


@dataclass
class Claim:
    """A sentence to check, and where it comes from."""

    key: str
    text: str
    marks: list[tuple[int, int]] = field(default_factory=list)
    source: str = ''            # 'transcript' or 'note'
    ref: str = ''               # media uuid or note uuid
    title: str = ''             # the file, or the note's title
    at_ms: int = 0              # in a recording
    who: str = ''
    day: str = ''


def marks_of(sentence: str) -> list[tuple[int, int]]:
    """Where a sentence says something to check (start, end), merged."""
    found = []
    for pattern in _PATTERNS:
        for match in pattern.finditer(sentence):
            text = match.group(0).strip()
            if not text:
                continue
            if pattern is _PATTERNS[3] and (
                    text in _NOT_ACRONYMS or
                    re.fullmatch(r'[IVXLCDM]+', text)):
                continue
            start = match.start() + (len(match.group(0))
                                     - len(match.group(0).lstrip()))
            found.append((start, start + len(text)))
    found.sort()
    merged: list[tuple[int, int]] = []
    for start, end in found:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.findall(text.replace('\n', ' '))
            if s.strip()]


def key_of(project: str, source: str, ref: str, sentence: str) -> str:
    words = ' '.join(fold(sentence).split())
    return hashlib.sha1(f'{project}\n{source}\n{ref}\n{words}'.encode()
                        ).hexdigest()[:32]


def from_transcript(project: str, media_uuid: str, title: str, day: str,
                    parts: Iterable[tuple[int, int, str]],
                    who_of=lambda _index: '') -> list[Claim]:
    """The claims of a transcript; `who_of(index)` names the speaker."""
    found = []
    for index, (start, _end, text) in enumerate(parts):
        for sentence in sentences(text):
            marks = marks_of(sentence)
            if marks:
                found.append(Claim(
                    key_of(project, 'transcript', media_uuid, sentence),
                    sentence, marks, 'transcript', media_uuid, title,
                    start, who_of(index), day))
    return found


def _said_at(line: str, after: str) -> int | None:
    """When the words of `line` were said (in seconds), if they are a
    quote and `after` tells who said them."""
    match = _SAID_BY.fullmatch(after) if _QUOTED.fullmatch(line) else None
    if match is None:
        return None
    hours, minutes, seconds = (int(n or 0) for n in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def from_note(project: str, note_uuid: str, title: str, day: str,
              text: str, listed: Iterable[int] = ()) -> list[Claim]:
    """The claims of a note. `listed`: the seconds at which the interview
    it quotes already has some; what was said then is not repeated."""
    found = []
    lines = text.split('\n')
    signature = False
    for line, after in zip(lines, [*lines[1:], '']):
        if signature:           # « — Speaker 1, 0:32 » states nothing
            signature = False
            continue
        at = _said_at(line, after)
        signature = at is not None
        if signature and at in listed:
            continue
        for sentence in sentences(line):
            marks = marks_of(sentence)
            if marks:
                found.append(Claim(
                    key_of(project, 'note', note_uuid, sentence),
                    sentence, marks, 'note', note_uuid, title, 0, '', day))
    return found


def _words(text: str) -> str:
    """The words alone, to know a sentence between quotation marks."""
    return ' '.join(re.sub(r'[^\w]+', ' ', fold(text)).split())


def unique(claims: Iterable[Claim]) -> list[Claim]:
    """Each sentence once (a quote copied into a note stays in both)."""
    seen, found = set(), []
    for claim in claims:
        if claim.key not in seen:
            seen.add(claim.key)
            found.append(claim)
    return found


def gather(db, project) -> list[Claim]:
    """The claims of a project: its transcripts (who speaks), then its
    notes; a sentence quoted from an interview into a note is kept once,
    with the interview."""
    from pathlib import Path
    from . import roles
    from .richtext import to_plain
    media = {m.uuid: m for m in db.media(project.id)}
    found = []
    said = set()
    listed: dict[str, set[int]] = {}    # role of its quotes -> seconds
    for transcript in db.transcripts(project.id):
        item = media.get(transcript.media_uuid)
        if item is None:
            continue
        claims = from_transcript(
            project.uuid, item.uuid, Path(item.rel_path).name,
            item.day if len(item.day) == 10 else '', transcript.parts(),
            transcript.speaker_of)
        said |= {_words(c.text) for c in claims}
        listed[roles.quotes_role(item.uuid)] = {
            c.at_ms // 1000 for c in claims}
        found += claims
    for note in db.notes(project.id):
        for claim in from_note(project.uuid, note.uuid,
                               note.title or '', note.day or '',
                               to_plain(note.body, note.body_format),
                               listed.get(note.role, ())):
            words = _words(claim.text)
            if words not in said:       # once, where first said
                said.add(words)
                found.append(claim)
    return unique(sorted(found, key=lambda c: (c.day or '~', c.source !=
                                               'transcript', c.title,
                                               c.at_ms)))


def to_check(db, project) -> int:
    """How many sentences of a project are still to check."""
    done = {c.uuid for c in db.fact_checks(project.id) if c.state}
    return sum(1 for claim in gather(db, project) if claim.key not in done)
