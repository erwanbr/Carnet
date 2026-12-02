# richtext.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Rich text of the notes, stored as Markdown.

A note is a list of blocks, one per line: paragraphs, headings, bulleted,
numbered and check lists, quotes. Inside a block, runs of text carry
styles: bold, italic, underline, strikethrough and highlight.

The Markdown written here is plain CommonMark where it can be (`**bold**`,
`_italic_`, `~~struck~~`, `- item`, `1. item`, `- [x] done`, `> quote`,
`## heading`) and uses two common extensions: `<u>underline</u>` and
`==highlight==`. One line is one block. This module does not import GTK.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

PARAGRAPH = 'paragraph'
HEADING = 'heading'
BULLET = 'bullet'
NUMBER = 'number'
CHECK = 'check'
QUOTE = 'quote'
BLOCK_KINDS = (PARAGRAPH, HEADING, BULLET, NUMBER, CHECK, QUOTE)
LIST_KINDS = (BULLET, NUMBER, CHECK)

BOLD = 'bold'
ITALIC = 'italic'
UNDERLINE = 'underline'
STRIKE = 'strike'
HIGHLIGHT = 'highlight'
STYLES = (BOLD, ITALIC, UNDERLINE, STRIKE, HIGHLIGHT)   # nesting order

PLAIN = 'text'          # notes written before rich text: plain text
MARKDOWN = 'markdown'

_OPEN = {BOLD: '**', ITALIC: '_', UNDERLINE: '<u>', STRIKE: '~~',
         HIGHLIGHT: '=='}
_CLOSE = {**_OPEN, UNDERLINE: '</u>'}
# Tried in this order, so that '**' is not read as two '*'. Italics are
# written with '_' (never next to the '**' of bold), but '*' is read too.
_TOGGLES = (('**', BOLD), ('~~', STRIKE), ('==', HIGHLIGHT), ('_', ITALIC),
            ('*', ITALIC))
_ESCAPED = set('\\*_~=<')
# Text that would be read as the start of another block ('*' is always
# escaped anyway).
_BLOCK_LIKE = re.compile(r'\s*(#|[-+>]|\d+[.)]|\[)')

_HEADING_RE = re.compile(r'#{1,6} (.*)')
_CHECK_RE = re.compile(r'[-*+] \[([ xX])\] (.*)')
_BULLET_RE = re.compile(r'[-*+] (.*)')
_NUMBER_RE = re.compile(r'\d+[.)] (.*)')
_QUOTE_RE = re.compile(r'> ?(.*)')

Run = tuple[str, frozenset]


@dataclass
class Block:
    """One line of a note."""

    kind: str = PARAGRAPH
    runs: list[Run] = field(default_factory=list)
    checked: bool = False           # check lists only

    @property
    def text(self) -> str:
        return ''.join(text for text, _styles in self.runs)


def plain_blocks(text: str) -> list[Block]:
    """Blocks of a plain text note: one paragraph per line."""
    return [Block(PARAGRAPH, [(line, frozenset())] if line else [])
            for line in text.split('\n')]


# -- writing --------------------------------------------------------------

def _escape(text: str) -> str:
    return ''.join(f'\\{ch}' if ch in _ESCAPED else ch for ch in text)


def merge_runs(runs: Iterable[Run]) -> list[Run]:
    """Join neighbouring runs of the same styles; drop empty ones."""
    merged: list[Run] = []
    for text, styles in runs:
        if not text:
            continue
        styles = frozenset(styles) & frozenset(STYLES)
        if merged and merged[-1][1] == styles:
            merged[-1] = (merged[-1][0] + text, styles)
        else:
            merged.append((text, styles))
    return merged


def _inline(runs: Iterable[Run]) -> str:
    out: list[str] = []
    stack: list[str] = []
    for text, styles in merge_runs(runs):
        while stack and not set(stack) <= styles:
            out.append(_CLOSE[stack.pop()])
        for style in STYLES:
            if style in styles and style not in stack:
                stack.append(style)
                out.append(_OPEN[style])
        out.append(_escape(text))
    while stack:
        out.append(_CLOSE[stack.pop()])
    return ''.join(out)


def to_markdown(blocks: Iterable[Block]) -> str:
    """The Markdown of a note."""
    lines = []
    number = 0
    for block in blocks:
        number = number + 1 if block.kind == NUMBER else 0
        prefix = {
            HEADING: '## ',
            BULLET: '- ',
            NUMBER: f'{number}. ',
            CHECK: '- [x] ' if block.checked else '- [ ] ',
            QUOTE: '> ',
        }.get(block.kind, '')
        runs = merge_runs(block.runs)
        body = _inline(runs)
        if runs and not runs[0][1]:
            match = _BLOCK_LIKE.match(runs[0][0])
            if match:   # escape the first character after the spaces
                at = match.start(1)
                body = f'{body[:at]}\\{body[at:]}'
        lines.append(prefix + body)
    return '\n'.join(lines)


# -- reading --------------------------------------------------------------

def _has_closer(text: str, start: int, marker: str) -> bool:
    """Whether `marker` appears, unescaped, from `start` on."""
    index = start
    while index < len(text):
        if text[index] == '\\':
            index += 2
            continue
        if text.startswith(marker, index):
            return True
        index += 1
    return False


def parse_inline(text: str) -> list[Run]:
    """Styled runs of one line of Markdown.

    Markers without a closing one are kept as text.
    """
    runs: list[Run] = []
    styles: set[str] = set()
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            runs.append((''.join(buffer), frozenset(styles)))
            buffer.clear()

    index = 0
    while index < len(text):
        if text[index] == '\\' and index + 1 < len(text):
            buffer.append(text[index + 1])
            index += 2
            continue
        if text.startswith('</u>', index) and UNDERLINE in styles:
            flush()
            styles.discard(UNDERLINE)
            index += 4
            continue
        if (text.startswith('<u>', index) and UNDERLINE not in styles
                and _has_closer(text, index + 3, '</u>')):
            flush()
            styles.add(UNDERLINE)
            index += 3
            continue
        for marker, style in _TOGGLES:
            if not text.startswith(marker, index):
                continue
            end = index + len(marker)
            if style in styles:
                flush()
                styles.discard(style)
                index = end
            elif _has_closer(text, end, marker):
                flush()
                styles.add(style)
                index = end
            else:
                buffer.append(text[index])
                index += 1
            break
        else:
            buffer.append(text[index])
            index += 1
    flush()
    return merge_runs(runs)


def parse_line(line: str) -> Block:
    """The block of one line of Markdown."""
    stripped = line.lstrip()
    for pattern, kind in ((_HEADING_RE, HEADING), (_CHECK_RE, CHECK),
                          (_BULLET_RE, BULLET), (_NUMBER_RE, NUMBER),
                          (_QUOTE_RE, QUOTE)):
        match = pattern.fullmatch(stripped)
        if match:
            content = match.group(match.lastindex)
            checked = kind == CHECK and match.group(1) in 'xX'
            return Block(kind, parse_inline(content), checked)
    return Block(PARAGRAPH, parse_inline(line))


def parse_markdown(text: str) -> list[Block]:
    """The blocks of a note written in Markdown."""
    return [parse_line(line) for line in text.split('\n')]


def load(body: str, body_format: str) -> list[Block]:
    """The blocks of a note, whatever the format it was saved in."""
    if body_format == MARKDOWN:
        return parse_markdown(body)
    return plain_blocks(body)


def to_plain(body: str, body_format: str) -> str:
    """The text of a note without its styles, for previews and searches.

    List items keep a bullet, a number or a check box.
    """
    if body_format != MARKDOWN:
        return body
    lines = []
    number = 0
    for block in parse_markdown(body):
        number = number + 1 if block.kind == NUMBER else 0
        marks = {BULLET: '• ', NUMBER: f'{number}. ',
                 CHECK: '☑ ' if block.checked else '☐ '}
        prefix = marks.get(block.kind, '')
        lines.append(prefix + block.text)
    return '\n'.join(lines)
