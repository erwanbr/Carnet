# pitch.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A PDF to offer a reportage to an editor.

A4 pages: a cover (the cover photo, the title, when and where, the
summary), the photos with their captions (one upright or two lengthwise
per page), the quotes taken from the interviews, and who to contact.
Photos are embedded as JPEG, scaled down to a size fit for a screen or a
print at home, so that the file can be sent by e-mail. Drawn with Cairo
and Pango; this module does not import GTK.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import cairo
import gi

gi.require_version('GdkPixbuf', '2.0')
gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import GdkPixbuf, GLib, Pango, PangoCairo  # noqa: E402

WIDTH, HEIGHT = 595.276, 841.89         # A4, points
MARGIN = 48.0
LONGEST_SIDE = 1800                     # pixels of the embedded photos
QUALITY = '85'
INK = (0.13, 0.13, 0.13)
GREY = (0.45, 0.45, 0.45)
ACCENT = (0.78, 0.27, 0.0)


@dataclass
class Photo:
    path: Path
    caption: str = ''
    details: str = ''           # date, place, credit


@dataclass
class Quote:
    text: str
    source: str = ''


@dataclass
class Pitch:
    """What goes into the PDF (all texts already translated)."""

    title: str
    when_where: str = ''
    summary: str = ''           # Markdown of Carnet's rich text
    cover: Path | None = None
    photos: list[Photo] = field(default_factory=list)
    quotes: list[Quote] = field(default_factory=list)
    author: str = ''
    contact: str = ''           # free text: e-mail, phone, agency…
    labels: dict[str, str] = field(default_factory=dict)  # headings

    def label(self, key: str) -> str:
        return self.labels.get(key, key)


class _Image:
    """A photo ready to be drawn: a Cairo surface carrying its JPEG."""

    def __init__(self, path: Path):
        pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
        pixbuf = pixbuf.apply_embedded_orientation() or pixbuf
        scale = min(1.0, LONGEST_SIDE / max(pixbuf.get_width(),
                                            pixbuf.get_height()))
        if scale < 1.0:
            pixbuf = pixbuf.scale_simple(
                max(1, round(pixbuf.get_width() * scale)),
                max(1, round(pixbuf.get_height() * scale)),
                GdkPixbuf.InterpType.BILINEAR)
        if pixbuf.get_has_alpha():
            pixbuf = pixbuf.composite_color_simple(
                pixbuf.get_width(), pixbuf.get_height(),
                GdkPixbuf.InterpType.NEAREST, 255, 8, 0xFFFFFF, 0xFFFFFF)
        _ok, png = pixbuf.save_to_bufferv('png', [], [])
        _ok, jpeg = pixbuf.save_to_bufferv('jpeg', ['quality'], [QUALITY])
        self.surface = cairo.ImageSurface.create_from_png(io.BytesIO(png))
        # The PDF keeps the JPEG itself, not the decoded pixels.
        self.surface.set_mime_data(cairo.MIME_TYPE_JPEG, bytes(jpeg))
        self.width = pixbuf.get_width()
        self.height = pixbuf.get_height()

    @property
    def upright(self) -> bool:
        return self.height > self.width

    def draw(self, cr: cairo.Context, x: float, y: float, width: float,
             height: float) -> tuple[float, float, float, float]:
        """Fit into the box (centred); returns the drawn rectangle."""
        scale = min(width / self.width, height / self.height)
        w, h = self.width * scale, self.height * scale
        left, top = x + (width - w) / 2, y + (height - h) / 2
        cr.save()
        cr.translate(left, top)
        cr.scale(scale, scale)
        cr.set_source_surface(self.surface, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.paint()
        cr.restore()
        return left, top, w, h


def _layout(cr: cairo.Context, text: str, size: float, width: float,
            weight: Pango.Weight = Pango.Weight.NORMAL,
            italic: bool = False, family: str = 'Sans',
            align: Pango.Alignment = Pango.Alignment.LEFT,
            **style) -> Pango.Layout:
    layout = PangoCairo.create_layout(cr)
    font = Pango.FontDescription.from_string(f'{family} {size}')
    font.set_weight(weight)
    if italic:
        font.set_style(Pango.Style.ITALIC)
    layout.set_font_description(font)
    layout.set_width(int(width * Pango.SCALE))
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    layout.set_alignment(align)
    if style.get('markup'):
        layout.set_markup(text, -1)
    else:
        layout.set_text(text, -1)
    return layout


def _text(cr: cairo.Context, x: float, y: float, text: str, size: float,
          width: float, color=INK, **style) -> float:
    """Draw text; returns its height."""
    if not text:
        return 0.0
    layout = _layout(cr, text, size, width, **style)
    cr.set_source_rgb(*color)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    return layout.get_pixel_extents()[1].height


def _height(cr: cairo.Context, text: str, size: float, width: float,
            **style) -> float:
    if not text:
        return 0.0
    return _layout(cr, text, size, width, **style).get_pixel_extents()[
        1].height


class _Writer:
    def __init__(self, target: Path, pitch: Pitch):
        self.pitch = pitch
        self.surface = cairo.PDFSurface(str(target), WIDTH, HEIGHT)
        self.surface.set_metadata(cairo.PDFMetadata.TITLE, pitch.title)
        if pitch.author:
            self.surface.set_metadata(cairo.PDFMetadata.AUTHOR,
                                      pitch.author)
        self.surface.set_metadata(cairo.PDFMetadata.CREATOR, 'Carnet')
        self.cr = cairo.Context(self.surface)
        self.page = 1
        self.rest: list[str] = []       # text that did not fit the cover

    def next_page(self) -> None:
        self.footer()
        self.cr.show_page()
        self.page += 1

    def footer(self) -> None:
        if self.page == 1:
            return
        line = f'{self.pitch.title}   ·   {self.page}'
        _text(self.cr, MARGIN, HEIGHT - MARGIN + 14, line, 7.5,
              WIDTH - 2 * MARGIN, GREY, align=Pango.Alignment.RIGHT)

    def finish(self) -> None:
        self.footer()
        self.surface.finish()


def _cover(w: _Writer, image: _Image | None) -> None:
    cr, pitch = w.cr, w.pitch
    inner = WIDTH - 2 * MARGIN
    y = MARGIN
    if image is not None:
        box = HEIGHT * 0.5
        cr.save()
        cr.rectangle(0, 0, WIDTH, box)
        cr.clip()
        # Fill the top half, cropping what overflows.
        scale = max(WIDTH / image.width, box / image.height)
        # Upright photos keep their top (faces), others their middle.
        anchor = 0.3 if image.upright else 0.5
        cr.translate((WIDTH - image.width * scale) / 2,
                     (box - image.height * scale) * anchor)
        cr.scale(scale, scale)
        cr.set_source_surface(image.surface, 0, 0)
        cr.paint()
        cr.restore()
        y = box + 36
    cr.set_source_rgb(*ACCENT)
    cr.rectangle(MARGIN, y, 36, 3)
    cr.fill()
    y += 16
    y += _text(cr, MARGIN, y, pitch.title, 26, inner,
               weight=Pango.Weight.BOLD, family='Serif') + 8
    y += _text(cr, MARGIN, y, pitch.when_where, 11, inner, GREY) + 18
    room = HEIGHT - MARGIN - 40 - y
    paragraphs = text_markup(pitch.summary)
    w.rest = paragraphs
    if sum(_height(cr, m, 11, inner, family='Serif', markup=True) + 6
           for m in paragraphs) <= room:
        for markup in paragraphs:       # all of it fits on the cover
            y += _text(cr, MARGIN, y, markup, 11, inner, family='Serif',
                       markup=True) + 6
        w.rest = []
    byline = ' · '.join(part for part in (pitch.author, pitch.contact)
                        if part)
    _text(cr, MARGIN, HEIGHT - MARGIN - 12, byline, 9, inner, GREY)


def _long_text(w: _Writer) -> None:
    """The text that did not fit on the cover, on pages of its own."""
    cr = w.cr
    inner = WIDTH - 2 * MARGIN
    y = HEIGHT
    for markup in w.rest:
        height = _height(cr, markup, 11.5, inner, family='Serif',
                         markup=True)
        if y + height > HEIGHT - MARGIN:
            w.next_page()
            y = MARGIN
        y += _text(cr, MARGIN, y, markup, 11.5, inner, family='Serif',
                   markup=True) + 7


def text_markup(markdown: str) -> list[str]:
    """Pango markup of Carnet's rich text, one string per paragraph."""
    from .richtext import (BOLD, BULLET, CHECK, HEADING, HIGHLIGHT, ITALIC,
                           NUMBER, QUOTE, STRIKE, UNDERLINE, parse_markdown)
    tags = ((BOLD, '<b>', '</b>'), (ITALIC, '<i>', '</i>'),
            (UNDERLINE, '<u>', '</u>'), (STRIKE, '<s>', '</s>'),
            (HIGHLIGHT, '<span background="#fbe9a6">', '</span>'))
    found = []
    number = 0
    for block in parse_markdown(markdown.strip()) if markdown.strip() \
            else []:
        inline = ''
        for text, styles in block.runs:
            piece = GLib.markup_escape_text(text)
            for style, opening, closing in tags:
                if style in styles:
                    piece = f'{opening}{piece}{closing}'
            inline += piece
        number = number + 1 if block.kind == NUMBER else 0
        if not inline.strip() and block.kind not in (BULLET, NUMBER):
            continue                    # blank lines: paragraph spacing
        if block.kind == HEADING:
            inline = f'<span size="larger" weight="bold">{inline}</span>'
        elif block.kind == BULLET:
            inline = f'•  {inline}'
        elif block.kind == NUMBER:
            inline = f'{number}.  {inline}'
        elif block.kind == CHECK:
            inline = f'{"☑" if block.checked else "☐"}  {inline}'
        elif block.kind == QUOTE:
            inline = f'<i>    {inline}</i>'
        found.append(inline)
    return found


def _caption_height(cr, photo: Photo, width: float) -> float:
    return (_height(cr, photo.caption, 9.5, width) + 4
            + _height(cr, photo.details, 7.5, width))


def _photo(w: _Writer, image: _Image, photo: Photo, top: float,
           bottom: float) -> None:
    cr = w.cr
    inner = WIDTH - 2 * MARGIN
    room = bottom - top - _caption_height(cr, photo, inner) - 10
    left, y, width, height = image.draw(cr, MARGIN, top, inner, room)
    y += height + 8
    y += _text(cr, left, y, photo.caption, 9.5, width) + 4
    _text(cr, left, y, photo.details, 7.5, width, GREY)


def _photos(w: _Writer, images: list[tuple[_Image, Photo]]) -> None:
    """One upright photo a page, or two lengthwise ones."""
    index = 0
    while index < len(images):
        image, photo = images[index]
        w.next_page()
        pair = (not image.upright and index + 1 < len(images)
                and not images[index + 1][0].upright)
        if pair:
            middle = HEIGHT / 2
            _photo(w, image, photo, MARGIN, middle - 10)
            _photo(w, *images[index + 1], middle + 10, HEIGHT - MARGIN)
            index += 2
        else:
            _photo(w, image, photo, MARGIN, HEIGHT - MARGIN)
            index += 1


def _quotes(w: _Writer) -> None:
    cr, pitch = w.cr, w.pitch
    inner = WIDTH - 2 * MARGIN
    w.next_page()
    y = MARGIN
    y += _text(cr, MARGIN, y, pitch.label('Quotes'), 18, inner,
               weight=Pango.Weight.BOLD, family='Serif') + 24
    for quote in pitch.quotes:
        needed = (_height(cr, f'« {quote.text} »', 13, inner - 24,
                          italic=True, family='Serif')
                  + _height(cr, quote.source, 9, inner - 24) + 34)
        if y + needed > HEIGHT - MARGIN:
            w.next_page()
            y = MARGIN
        cr.set_source_rgb(*ACCENT)
        cr.rectangle(MARGIN, y + 2, 3, needed - 30)
        cr.fill()
        y += _text(cr, MARGIN + 18, y, f'« {quote.text} »', 13,
                   inner - 24, italic=True, family='Serif') + 6
        y += _text(cr, MARGIN + 18, y, quote.source, 9, inner - 24,
                   GREY) + 28


def _contact(w: _Writer) -> None:
    cr, pitch = w.cr, w.pitch
    if not (pitch.author or pitch.contact):
        return
    inner = WIDTH - 2 * MARGIN
    w.next_page()
    y = HEIGHT / 3
    y += _text(cr, MARGIN, y, pitch.label('Contact'), 18, inner,
               weight=Pango.Weight.BOLD, family='Serif') + 16
    y += _text(cr, MARGIN, y, pitch.author, 13, inner) + 8
    _text(cr, MARGIN, y, pitch.contact, 11, inner, GREY)


def write_pitch(target: Path, pitch: Pitch,
                progress: Callable[[float], None] = lambda _f: None,
                ) -> int:
    """Write the PDF; returns its number of pages. Photos that cannot
    be read are left out. Raises OSError (or cairo.Error)."""
    images = []
    for done, photo in enumerate(pitch.photos, start=1):
        try:
            images.append((_Image(photo.path), photo))
        except (GLib.Error, cairo.Error):
            pass
        progress(0.8 * done / max(1, len(pitch.photos)))
    cover = None
    if pitch.cover is not None:
        try:
            cover = _Image(pitch.cover)
        except (GLib.Error, cairo.Error):
            cover = None
    if cover is None and images:
        cover = images[0][0]
    partial = target.with_name(f'.{target.name}.part')
    try:
        writer = _Writer(partial, pitch)
        _cover(writer, cover)
        _long_text(writer)
        _photos(writer, images)
        if pitch.quotes:
            _quotes(writer)
        _contact(writer)
        pages = writer.page
        writer.finish()
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    progress(1.0)
    return pages


def quotes_from_notes(notes, load_blocks) -> list[Quote]:
    """The quotations of the notes (consecutive quote lines; a last line
    starting with a dash says who spoke)."""
    found = []
    for note in notes:
        current: list[str] = []
        for block in [*load_blocks(note), None]:
            if block is not None and block.kind == 'quote':
                current.append(''.join(text for text, _s in block.runs))
                continue
            lines = [line.strip() for line in current if line.strip()]
            current = []
            if not lines:
                continue
            source = ''
            if len(lines) > 1 and lines[-1].startswith(('—', '–', '-')):
                source = lines.pop().lstrip('—–- ').strip()
            text = ' '.join(lines).strip().strip('«»“”"').strip()
            if text:
                found.append(Quote(text, source))
    return found
