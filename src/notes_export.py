# notes_export.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A note as a document, to write the story from.

Its title, its day and reportage, its rich text (see `richtext`) and, if
asked, the captions of the photos kept that day. Written as Markdown,
or as an OpenDocument text (.odt) for LibreOffice, built here without
any library. (A document can hold several days and notes; an empty
title or label is not written.) This module does not import GTK.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

from .richtext import (BOLD, BULLET, CHECK, HEADING, HIGHLIGHT, ITALIC,
                       NUMBER, QUOTE, STRIKE, UNDERLINE, Block,
                       to_markdown)


@dataclass
class Written:
    title: str
    blocks: list[Block]


@dataclass
class Caption:
    name: str               # file name
    caption: str
    details: str = ''       # place, people


@dataclass
class Day:
    label: str              # 'Day 3 · Monday 30 November', 'Without a date'
    notes: list[Written] = field(default_factory=list)
    captions: list[Caption] = field(default_factory=list)


@dataclass
class Document:
    title: str
    subtitle: str = ''      # the period
    days: list[Day] = field(default_factory=list)
    captions_title: str = 'Photos'


# -- from the database -------------------------------------------------------

def gather_note(db, project, note, captions: bool = True) -> Document:
    """One note: titled by its title, under it its day and reportage;
    with `captions`, those of the photos kept that day (rated as for a
    delivery, never the rejected)."""
    from gettext import gettext as _
    from .db import PHOTO
    from .media import one_each
    from .richtext import load
    blocks = load(note.body, note.body_format)
    title = note.title.strip() or next(
        (b.text for b in blocks if b.text.strip()), _('Untitled note'))
    if not note.title.strip() and blocks and blocks[0].text == title:
        blocks = blocks[1:]         # the first line became the title
    subtitle = ' — '.join(x for x in (
        _label(note.day, project) if note.day else '', project.title) if x)
    day = Day('', [Written('', blocks)])
    if captions and note.day:
        people = {p['id']: p['name'] for p in db.project_people(project.id)}
        stars = db.get_setting(f'deliver_stars:{project.uuid}', '3')
        least = int(stars) if stars.isdigit() and int(stars) > 0 else 1
        for media in sorted(one_each(db.media(project.id)),
                            key=lambda m: m.captured_at):
            if media.kind != PHOTO or media.day != note.day or \
                    media.rating < least or not media.caption.strip():
                continue
            names = [people[p] for p in media.people if p in people]
            details = ', '.join(x for x in (media.place, *names) if x)
            day.captions.append(Caption(Path(media.rel_path).name,
                                        media.caption.strip(), details))
    return Document(title, subtitle, [day], captions_title=_('Photos'))


def _label(iso: str | None, project) -> str:
    from datetime import date
    from gettext import gettext as _
    from .dates import day_number, format_day, upper_first
    if not iso:
        return _('Without a date')
    title = upper_first(format_day(date.fromisoformat(iso)))
    number = day_number(iso, project.start_date)
    if number is not None and (not project.end_date
                               or iso <= project.end_date):
        return _('Day %(number)d · %(date)s') % {
            'number': number, 'date': title}
    return title


# -- Markdown -----------------------------------------------------------------

def markdown(document: Document) -> str:
    parts = [f'# {document.title}']
    if document.subtitle:
        parts.append(f'_{document.subtitle}_')
    for day in document.days:
        if day.label:
            parts.append(f'## {day.label}')
        for note in day.notes:
            if note.title:
                parts.append(f'### {note.title}')
            body = to_markdown(note.blocks).strip()
            if body:
                parts.append(body)
        if day.captions:
            parts.append(f'#### {document.captions_title}')
            parts.append('\n'.join(
                f'- **{c.name}** — {c.caption}'
                + (f' ({c.details})' if c.details else '')
                for c in day.captions))
    return '\n\n'.join(parts) + '\n'


# -- OpenDocument -------------------------------------------------------------

_INLINE = {BOLD: 'T_bold', ITALIC: 'T_italic', UNDERLINE: 'T_underline',
           STRIKE: 'T_strike', HIGHLIGHT: 'T_highlight'}

_STYLES = '''<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles
 xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
 office:version="1.3">
<office:styles>
 <style:default-style style:family="paragraph">
  <style:paragraph-properties fo:margin-bottom="0.18cm"
   fo:line-height="120%"/>
  <style:text-properties fo:font-size="11pt" fo:language="none"/>
 </style:default-style>
 <style:style style:name="Standard" style:family="paragraph"/>
 <style:style style:name="Text_body" style:display-name="Text body"
  style:family="paragraph" style:parent-style-name="Standard"/>
 <style:style style:name="Title" style:family="paragraph"
  style:parent-style-name="Standard">
  <style:paragraph-properties fo:margin-bottom="0.1cm"/>
  <style:text-properties fo:font-size="24pt" fo:font-weight="bold"/>
 </style:style>
 <style:style style:name="Subtitle" style:family="paragraph"
  style:parent-style-name="Standard">
  <style:paragraph-properties fo:margin-bottom="0.6cm"/>
  <style:text-properties fo:font-size="12pt" fo:font-style="italic"
   fo:color="#666666"/>
 </style:style>
 <style:style style:name="Heading_1" style:display-name="Heading 1"
  style:family="paragraph" style:parent-style-name="Standard"
  style:default-outline-level="1">
  <style:paragraph-properties fo:margin-top="0.8cm"
   fo:margin-bottom="0.2cm" fo:keep-with-next="always"/>
  <style:text-properties fo:font-size="17pt" fo:font-weight="bold"
   fo:color="#c64600"/>
 </style:style>
 <style:style style:name="Heading_2" style:display-name="Heading 2"
  style:family="paragraph" style:parent-style-name="Standard"
  style:default-outline-level="2">
  <style:paragraph-properties fo:margin-top="0.45cm"
   fo:margin-bottom="0.15cm" fo:keep-with-next="always"/>
  <style:text-properties fo:font-size="13pt" fo:font-weight="bold"/>
 </style:style>
 <style:style style:name="Heading_3" style:display-name="Heading 3"
  style:family="paragraph" style:parent-style-name="Standard"
  style:default-outline-level="3">
  <style:paragraph-properties fo:margin-top="0.3cm"
   fo:keep-with-next="always"/>
  <style:text-properties fo:font-size="11pt" fo:font-weight="bold"/>
 </style:style>
 <style:style style:name="Heading_4" style:display-name="Heading 4"
  style:family="paragraph" style:parent-style-name="Standard"
  style:default-outline-level="4">
  <style:paragraph-properties fo:margin-top="0.3cm"
   fo:keep-with-next="always"/>
  <style:text-properties fo:font-size="10pt" fo:font-weight="bold"
   fo:color="#666666"/>
 </style:style>
 <style:style style:name="Quotations" style:family="paragraph"
  style:parent-style-name="Standard">
  <style:paragraph-properties fo:margin-left="0.8cm"
   fo:margin-right="0.8cm"/>
  <style:text-properties fo:font-style="italic"/>
 </style:style>
 <style:style style:name="Check_item" style:display-name="Check item"
  style:family="paragraph" style:parent-style-name="Text_body">
  <style:paragraph-properties fo:margin-left="0.4cm"/>
 </style:style>
 <style:style style:name="Caption_line" style:display-name="Caption line"
  style:family="paragraph" style:parent-style-name="Standard">
  <style:text-properties fo:font-size="10pt"/>
 </style:style>
 <style:style style:name="T_bold" style:family="text">
  <style:text-properties fo:font-weight="bold"/></style:style>
 <style:style style:name="T_italic" style:family="text">
  <style:text-properties fo:font-style="italic"/></style:style>
 <style:style style:name="T_underline" style:family="text">
  <style:text-properties style:text-underline-style="solid"
   style:text-underline-width="auto" style:text-underline-color="font-color"/>
 </style:style>
 <style:style style:name="T_strike" style:family="text">
  <style:text-properties style:text-line-through-style="solid"/>
 </style:style>
 <style:style style:name="T_highlight" style:family="text">
  <style:text-properties fo:background-color="#fbe9a6"/></style:style>
 <text:list-style style:name="Bullets">
  <text:list-level-style-bullet text:level="1" text:bullet-char="•">
   <style:list-level-properties text:list-level-position-and-space-mode=
"label-alignment"><style:list-level-label-alignment text:label-followed-by=
"listtab" fo:text-indent="-0.4cm" fo:margin-left="0.8cm"/>
   </style:list-level-properties></text:list-level-style-bullet>
 </text:list-style>
 <text:list-style style:name="Numbers">
  <text:list-level-style-number text:level="1" style:num-format="1"
   style:num-suffix=".">
   <style:list-level-properties text:list-level-position-and-space-mode=
"label-alignment"><style:list-level-label-alignment text:label-followed-by=
"listtab" fo:text-indent="-0.5cm" fo:margin-left="0.8cm"/>
   </style:list-level-properties></text:list-level-style-number>
 </text:list-style>
</office:styles>
</office:document-styles>
'''

_MANIFEST = '''<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest
 xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0"
 manifest:version="1.3">
 <manifest:file-entry manifest:full-path="/" manifest:version="1.3"
  manifest:media-type="application/vnd.oasis.opendocument.text"/>
 <manifest:file-entry manifest:full-path="content.xml"
  manifest:media-type="text/xml"/>
 <manifest:file-entry manifest:full-path="styles.xml"
  manifest:media-type="text/xml"/>
 <manifest:file-entry manifest:full-path="meta.xml"
  manifest:media-type="text/xml"/>
</manifest:manifest>
'''


def _text(text: str) -> str:
    """Text for ODF: spaces kept, tabs as tabs."""
    out = escape(text).replace('\t', '<text:tab/>')
    # Runs of spaces collapse in ODF unless written as <text:s/>.
    while '  ' in out:
        out = out.replace('  ', ' <text:s/>')
    return out


def _runs(block: Block) -> str:
    out = []
    for text, styles in block.runs:
        piece = _text(text)
        for style in sorted(styles, key=lambda s: list(_INLINE).index(s)
                            if s in _INLINE else 9):
            if style in _INLINE:
                piece = (f'<text:span text:style-name="{_INLINE[style]}">'
                         f'{piece}</text:span>')
        out.append(piece)
    return ''.join(out)


def _blocks(blocks: list[Block]) -> list[str]:
    out: list[str] = []
    open_list = ''
    for block in blocks:
        kind = block.kind
        wanted = 'Bullets' if kind == BULLET else \
            'Numbers' if kind == NUMBER else ''
        if open_list and wanted != open_list:
            out.append('</text:list>')
            open_list = ''
        if wanted and not open_list:
            out.append(f'<text:list text:style-name="{wanted}">')
            open_list = wanted
        inline = _runs(block)
        if kind == CHECK:
            inline = ('☑ ' if block.checked else '☐ ') + inline
        if wanted:
            out.append('<text:list-item><text:p text:style-name="Text_body">'
                       f'{inline}</text:p></text:list-item>')
        elif kind == CHECK:
            out.append(f'<text:p text:style-name="Check_item">{inline}'
                       '</text:p>')
        elif kind == HEADING:
            out.append('<text:h text:style-name="Heading_4" '
                       f'text:outline-level="4">{inline}</text:h>')
        elif kind == QUOTE:
            out.append(f'<text:p text:style-name="Quotations">{inline}'
                       '</text:p>')
        elif block.text.strip():
            out.append(f'<text:p text:style-name="Text_body">{inline}'
                       '</text:p>')
    if open_list:
        out.append('</text:list>')
    return out


def _heading(level: int, text: str) -> str:
    return (f'<text:h text:style-name="Heading_{level}" '
            f'text:outline-level="{level}">{_text(text)}</text:h>')


def write_odt(document: Document, target: Path) -> None:
    body = [f'<text:p text:style-name="Title">{_text(document.title)}'
            '</text:p>']
    if document.subtitle:
        body.append(f'<text:p text:style-name="Subtitle">'
                    f'{_text(document.subtitle)}</text:p>')
    for day in document.days:
        if day.label:
            body.append(_heading(1, day.label))
        for note in day.notes:
            if note.title:
                body.append(_heading(2, note.title))
            body += _blocks(note.blocks)
        if day.captions:
            body.append(_heading(3, document.captions_title))
            for caption in day.captions:
                details = f' ({_text(caption.details)})' \
                    if caption.details else ''
                body.append(
                    '<text:p text:style-name="Caption_line">'
                    f'<text:span text:style-name="T_bold">'
                    f'{_text(caption.name)}</text:span> — '
                    f'{_text(caption.caption)}{details}</text:p>')
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
        'xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:'
        'xsl-fo-compatible:1.0" office:version="1.3">'
        '<office:body><office:text>' + '\n'.join(body)
        + '</office:text></office:body></office:document-content>\n')
    meta = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<office:document-meta '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0" '
        'office:version="1.3"><office:meta>'
        f'<dc:title>{escape(document.title)}</dc:title>'
        '<meta:generator>Carnet</meta:generator>'
        '</office:meta></office:document-meta>\n')
    partial = target.with_name(f'.{target.name}.part')
    try:
        with zipfile.ZipFile(partial, 'w') as archive:
            # The type first and stored, as OpenDocument requires.
            archive.writestr(zipfile.ZipInfo('mimetype'),
                             'application/vnd.oasis.opendocument.text',
                             compress_type=zipfile.ZIP_STORED)
            for name, text in (('content.xml', content),
                               ('styles.xml', _STYLES), ('meta.xml', meta),
                               ('META-INF/manifest.xml', _MANIFEST)):
                archive.writestr(name, text,
                                 compress_type=zipfile.ZIP_DEFLATED)
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def write(document: Document, target: Path) -> None:
    """Markdown for .md, OpenDocument otherwise."""
    if target.suffix.lower() in ('.md', '.markdown', '.txt'):
        target.write_text(markdown(document), encoding='utf-8')
    else:
        write_odt(document, target)
