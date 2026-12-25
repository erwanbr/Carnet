# pitch.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A PDF to offer a reportage to an editor.

A cover (a photo over the whole page or its top half, the title and,
at most, the months), the text (its first paragraph as a lead; or one for
each chapter of a wall, before its photos), then the photos, numbered: one
a page, two lengthwise one above the other on an upright page, two upright
side by side on a lengthwise page. From a wall, two photos chosen as a pair
share a page, and a sentence of an interview has one of its own, where it is
in the story. Their captions are under them or
gathered on a page of their own; a map of where they were taken can come
before them, a contact sheet can close the file. Photos are embedded as
JPEG, scaled down to a size fit for a screen or a print at home, so that
the file can be sent by e-mail. The same pages can be drawn small, for a
preview (see `preview`). Drawn with Cairo and Pango; this module does not
import GTK.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import cairo
import gi

gi.require_version('GdkPixbuf', '2.0')
gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import GdkPixbuf, GLib, Pango, PangoCairo  # noqa: E402

from . import locator_map  # noqa: E402

A4 = (595.276, 841.89)                  # points
LONGEST_SIDE = 1800                     # pixels of the embedded photos
QUALITY = '85'
PREVIEW_SIDE = 480                      # pixels, photos of the preview
INK = (0.12, 0.12, 0.12)
GREY = (0.45, 0.45, 0.45)
ACCENT = (0.78, 0.27, 0.0)
WHITE = (1.0, 1.0, 1.0)
LINE_GAP = 2.0                          # points between two lines typed
BLANK_LINE = 14.0                       # an empty one
PORTRAIT, LANDSCAPE = 'portrait', 'landscape'
FULL, HALF = 'full', 'half'             # cover photo
UNDER, PAGE = 'under', 'page'           # captions
# What a page of the PDF is (see `Page`).
COVER, TEXT, CHAPTER, MAP, PHOTOS, QUOTE, CAPTIONS, SHEET = (
    'cover', 'text', 'chapter', 'map', 'photos', 'quote', 'captions',
    'sheet')


@dataclass
class Photo:
    path: Path
    caption: str = ''
    position: tuple[float, float] | None = None     # longitude, latitude
    chapter: int = 0            # among those of the `Pitch`, if any
    rank: int = 0               # its place in the story, for the quotes
    pair: str = ''              # with the photo that has the same


@dataclass
class Quote:
    """A sentence of an interview."""

    text: str
    who: str = ''
    chapter: int = 0
    rank: int = 0


@dataclass
class Pitch:
    """What goes into the PDF (all texts already translated)."""

    title: str
    subtitle: str = ''          # the months, at most
    summary: str = ''           # Markdown of Carnet's rich text
    cover: Path | None = None
    photos: list[Photo] = field(default_factory=list)
    author: str = ''
    email: str = ''             # on the cover, under the byline
    labels: dict[str, str] = field(default_factory=dict)  # headings
    page: str = PORTRAIT
    cover_style: str = FULL
    captions: str = UNDER
    contact_sheet: bool = False
    # Title and text (Markdown) of each chapter, before its photos.
    chapters: list[tuple[str, str]] = field(default_factory=list)
    map_folder: Path | None = None  # the AI models' folder: draw a map
    quotes: list[Quote] = field(default_factory=list)

    def label(self, key: str) -> str:
        return self.labels.get(key, key)


@dataclass
class Page:
    """A page drawn for the preview (Cairo's RGB24 pixels)."""

    kind: str
    numbers: tuple[int, ...]    # of its photos, or of its chapter
    width: int
    height: int
    stride: int
    pixels: bytes


class _Image:
    """A photo ready to be drawn: a Cairo surface carrying its JPEG
    (not for a `small` one, of the preview)."""

    def __init__(self, path: Path, small: bool = False):
        longest = PREVIEW_SIDE if small else LONGEST_SIDE
        if small:       # far quicker: the JPEG is not wholly decoded
            _format, width, height = GdkPixbuf.Pixbuf.get_file_info(
                str(path))
            side = min(longest, max(width, height)) or longest
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                str(path), side, side, True)
        else:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
        pixbuf = pixbuf.apply_embedded_orientation() or pixbuf
        scale = min(1.0, longest / max(pixbuf.get_width(),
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
        self.surface = cairo.ImageSurface.create_from_png(io.BytesIO(png))
        self.width = pixbuf.get_width()
        self.height = pixbuf.get_height()
        if small:
            return
        # The PDF keeps the JPEG itself, not the decoded pixels (once,
        # however many times it is drawn).
        _ok, jpeg = pixbuf.save_to_bufferv('jpeg', ['quality'], [QUALITY])
        self.surface.set_mime_data(cairo.MIME_TYPE_JPEG, bytes(jpeg))
        self.surface.set_mime_data(cairo.MIME_TYPE_UNIQUE_ID,
                                   str(path).encode())

    @property
    def upright(self) -> bool:
        return self.height > self.width

    def fit(self, width: float, height: float) -> tuple[float, float]:
        scale = min(width / self.width, height / self.height)
        return self.width * scale, self.height * scale

    def draw(self, cr: cairo.Context, x: float, y: float, width: float,
             height: float, valign: float = 0.5,
             ) -> tuple[float, float, float, float]:
        """Fit into the box; returns the drawn rectangle."""
        w, h = self.fit(width, height)
        left, top = x + (width - w) / 2, y + (height - h) * valign
        self._paint(cr, left, top, w / self.width)
        return left, top, w, h

    def fill(self, cr: cairo.Context, x: float, y: float, width: float,
             height: float) -> None:
        """Fill the box, cropping what overflows (upright photos keep
        their top: faces)."""
        scale = max(width / self.width, height / self.height)
        anchor = 0.3 if self.upright else 0.5
        cr.save()
        cr.rectangle(x, y, width, height)
        cr.clip()
        self._paint(cr, x + (width - self.width * scale) / 2,
                    y + (height - self.height * scale) * anchor, scale)
        cr.restore()

    def _paint(self, cr: cairo.Context, x: float, y: float,
               scale: float) -> None:
        cr.save()
        cr.translate(x, y)
        cr.scale(scale, scale)
        cr.set_source_surface(self.surface, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.paint()
        cr.restore()


def _layout(cr: cairo.Context, text: str, size: float, width: float,
            weight: Pango.Weight = Pango.Weight.NORMAL,
            italic: bool = False, family: str = 'Sans',
            align: Pango.Alignment = Pango.Alignment.LEFT,
            spacing: float = 0.0, markup: bool = False,
            letters: float = 0.0, justify: bool = False) -> Pango.Layout:
    layout = PangoCairo.create_layout(cr)
    font = Pango.FontDescription.from_string(f'{family} {size}')
    font.set_weight(weight)
    if italic:
        font.set_style(Pango.Style.ITALIC)
    layout.set_font_description(font)
    layout.set_width(int(width * Pango.SCALE))
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    layout.set_alignment(align)
    layout.set_justify(justify)
    if spacing:
        layout.set_line_spacing(spacing)
    if letters:
        attributes = Pango.AttrList()
        attributes.insert(Pango.attr_letter_spacing_new(
            int(letters * Pango.SCALE)))
        layout.set_attributes(attributes)
    if markup:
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
    """The pages, one after the other; where they go is a subclass's.
    `cr` can be another one after `next_page`."""

    cr: cairo.Context

    def __init__(self, pitch: Pitch):
        self.pitch = pitch
        self.width, self.height = A4 if pitch.page != LANDSCAPE \
            else A4[::-1]
        self.landscape = pitch.page == LANDSCAPE
        self.margin = 40.0 if self.landscape else 48.0
        self.page = 1
        self.kind = COVER
        self.numbers: tuple[int, ...] = ()
        self.rest: list[str] = []       # text that did not fit the cover

    @property
    def inner(self) -> float:
        return self.width - 2 * self.margin

    @property
    def bottom(self) -> float:
        """Where the page's content ends (the footer is below)."""
        return self.height - self.margin

    def next_page(self, kind: str, numbers: tuple[int, ...] = ()) -> None:
        self.footer()
        self.end_page()
        self.page += 1
        self.kind, self.numbers = kind, numbers

    def end_page(self) -> None:
        raise NotImplementedError

    def footer(self) -> None:
        if self.page == 1:
            return
        cr, pitch = self.cr, self.pitch
        y = self.height - self.margin + 16
        left = ' — '.join(p for p in (pitch.title, pitch.author) if p)
        _text(cr, self.margin, y, left.upper(), 6.5, self.inner * 0.8,
              GREY, letters=0.8)
        _text(cr, self.margin, y, str(self.page), 7.5, self.inner, GREY,
              align=Pango.Alignment.RIGHT)

    def heading(self, text: str, left: float | None = None) -> float:
        """A page's heading; returns where what follows starts."""
        cr = self.cr
        x = self.margin if left is None else left
        y = self.margin
        cr.set_source_rgb(*ACCENT)
        cr.rectangle(x, y, 28, 2.5)
        cr.fill()
        y += 12
        y += _text(cr, x, y, text, 17, self.width - self.margin - x,
                   weight=Pango.Weight.BOLD, family='Serif')
        return y + 22


class _PdfWriter(_Writer):
    def __init__(self, target: Path, pitch: Pitch):
        super().__init__(pitch)
        self.surface = cairo.PDFSurface(str(target), self.width,
                                        self.height)
        self.surface.set_metadata(cairo.PDFMetadata.TITLE, pitch.title)
        if pitch.author:
            self.surface.set_metadata(cairo.PDFMetadata.AUTHOR,
                                      pitch.author)
        self.surface.set_metadata(cairo.PDFMetadata.CREATOR, 'Carnet')
        self.cr = cairo.Context(self.surface)

    def end_page(self) -> None:
        self.cr.show_page()

    def finish(self) -> None:
        self.footer()
        self.surface.finish()


class _PreviewWriter(_Writer):
    """The same pages as pictures. Each is recorded first: the text is
    measured as in a PDF (not fitted to the pixels), so that the lines
    and the pages break at the same places."""

    def __init__(self, pitch: Pitch, longest: int):
        super().__init__(pitch)
        self.scale = longest / max(self.width, self.height)
        self.pages: list[Page] = []
        self._blank()

    def _blank(self) -> None:
        self.surface = cairo.RecordingSurface(
            cairo.CONTENT_COLOR_ALPHA,
            cairo.Rectangle(0, 0, self.width, self.height))
        self.cr = cairo.Context(self.surface)

    def end_page(self) -> None:
        width = round(self.width * self.scale)
        height = round(self.height * self.scale)
        picture = cairo.ImageSurface(cairo.FORMAT_RGB24, width, height)
        cr = cairo.Context(picture)
        cr.set_source_rgb(*WHITE)
        cr.paint()
        cr.scale(self.scale, self.scale)
        cr.set_source_surface(self.surface, 0, 0)
        cr.paint()
        picture.flush()
        self.pages.append(Page(self.kind, self.numbers, width, height,
                               picture.get_stride(),
                               bytes(picture.get_data())))
        self._blank()

    def finish(self) -> None:
        self.footer()
        self.end_page()


# -- the cover and the text -------------------------------------------------

def _byline(pitch: Pitch) -> str:
    line = pitch.label('byline') % pitch.author if pitch.author else ''
    return '\n'.join(part for part in (line, pitch.email) if part)


def _cover_full(w: _Writer, image: _Image) -> None:
    """The photo over the whole page, the title on a shade at its foot."""
    cr, pitch = w.cr, w.pitch
    image.fill(cr, 0, 0, w.width, w.height)
    shade = cairo.LinearGradient(0, w.height * 0.45, 0, w.height)
    shade.add_color_stop_rgba(0, 0, 0, 0, 0)
    shade.add_color_stop_rgba(0.55, 0, 0, 0, 0.55)
    shade.add_color_stop_rgba(1, 0, 0, 0, 0.82)
    cr.set_source(shade)
    cr.rectangle(0, w.height * 0.45, w.width, w.height * 0.55)
    cr.fill()
    width = min(w.inner, 440 if not w.landscape else 560)
    size = 32 if w.landscape else 30
    lines = [(pitch.title, size, dict(weight=Pango.Weight.BOLD,
                                      family='Serif', spacing=1.05)),
             (pitch.subtitle, 11, dict(letters=0.6)),
             (_byline(pitch), 9, dict())]
    heights = [_height(cr, text, s, width, **style)
               for text, s, style in lines]
    y = w.height - w.margin - sum(heights) - 30
    cr.set_source_rgb(*ACCENT)
    cr.rectangle(w.margin, y - 16, 36, 3)
    cr.fill()
    colours = (WHITE, (0.88, 0.88, 0.88), (0.78, 0.78, 0.78))
    for (text, s, style), height, colour, gap in zip(
            lines, heights, colours, (12, 18, 0)):
        _text(cr, w.margin, y, text, s, width, colour, **style)
        y += height + (gap if text else 0)


def _cover_half(w: _Writer, image: _Image | None) -> None:
    """The photo over the top half (if any), the title and, if it fits,
    the text below."""
    cr, pitch = w.cr, w.pitch
    y, x, width = w.margin, w.margin, w.inner
    if image is not None and w.landscape:
        # Lengthwise: the photo on the left half, the title on the right.
        side = w.width * 0.55
        image.fill(cr, 0, 0, side, w.height)
        x, width = side + 36, w.width - side - 36 - w.margin
        block = (_height(cr, pitch.title, 26, width,
                         weight=Pango.Weight.BOLD, family='Serif',
                         spacing=1.05) + 70)
        y = (w.height - block) / 2
    elif image is not None:
        box = w.height * 0.5
        image.fill(cr, 0, 0, w.width, box)
        y = box + 30
    cr.set_source_rgb(*ACCENT)
    cr.rectangle(x, y, 36, 3)
    cr.fill()
    y += 16
    y += _text(cr, x, y, pitch.title, 26, width,
               weight=Pango.Weight.BOLD, family='Serif', spacing=1.05) + 8
    y += _text(cr, x, y, pitch.subtitle, 10.5, width, GREY,
               letters=0.6) + 6
    y += _text(cr, x, y, _byline(pitch), 9, width, GREY) + 18
    paragraphs = text_markup(pitch.summary)
    w.rest = paragraphs
    if not w.landscape and _fits(w, paragraphs, w.bottom - y):
        _paragraphs(w, paragraphs, w.margin, y, w.inner)
        w.rest = []


def _paragraph_style(index: int) -> dict:
    """The first paragraph is the lead, larger."""
    return dict(size=13.0 if index == 0 else 10.5, family='Serif',
                markup=True, spacing=1.3)


def _fits(w: _Writer, paragraphs: list[str], room: float) -> bool:
    total = 0.0
    for index, markup in enumerate(paragraphs):
        style = _paragraph_style(index)
        total += _height(w.cr, markup, style.pop('size'), w.inner,
                         **style) + LINE_GAP if markup else BLANK_LINE
    return total <= room


def _paragraphs(w: _Writer, paragraphs: list[str], x: float, y: float,
                width: float) -> None:
    for index, markup in enumerate(paragraphs):
        style = _paragraph_style(index)
        y += _text(w.cr, x, y, markup, style.pop('size'), width,
                   **style) + LINE_GAP if markup else BLANK_LINE


def _long_text(w: _Writer, paragraphs: list[str], kind: str = TEXT,
               numbers: tuple[int, ...] = (), title: str = '') -> None:
    """A text on pages of its own, under its title if it has one: one
    comfortable column, or two on a lengthwise page. Paragraphs flow
    from a column (and a page) to the next, line by line."""
    columns = 2 if w.landscape else 1
    gap = 28.0
    width = (w.inner - gap * (columns - 1)) / columns
    if columns == 1:
        width = min(width, 430.0)
    top = w.margin + 10

    def left(column: int) -> float:
        if columns == 1:
            return (w.width - width) / 2
        return w.margin + column * (width + gap)

    w.next_page(kind, numbers)
    if title:
        top = w.heading(title, left(0))
    column, y = 0, top
    w.cr.set_source_rgb(*INK)
    for index, markup in enumerate(paragraphs):
        if not markup:          # never at the head of a column
            y += BLANK_LINE if y > top else 0
            continue
        style = _paragraph_style(index)
        layout = _layout(w.cr, markup, style.pop('size'), width,
                         justify=index > 0, **style)
        lines = []
        it = layout.get_iter()
        while True:
            _ink, logical = it.get_line_extents()
            lines.append((it.get_line_readonly(), logical.y / Pango.SCALE,
                          logical.height / Pango.SCALE,
                          it.get_baseline() / Pango.SCALE))
            if not it.next_line():
                break
        for number, (line, line_top, height, baseline) in enumerate(lines):
            if y + height > w.bottom and y > top:
                column += 1
                if column == columns:
                    w.next_page(kind, numbers)
                    w.cr.set_source_rgb(*INK)
                    column, top = 0, w.margin + 10
                y = top
            w.cr.move_to(left(column), y + baseline - line_top)
            PangoCairo.show_layout_line(w.cr, line)
            y += (lines[number + 1][1] - line_top) \
                if number + 1 < len(lines) else height
        y += LINE_GAP


def text_markup(markdown: str) -> list[str]:
    """Pango markup of Carnet's rich text, one string per line typed,
    empty for an empty one."""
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
            found.append('')
            continue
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


# -- the photos -------------------------------------------------------------

def number_text(number: int) -> str:
    return f'{number:02d}'


def _caption_markup(photo: Photo, number: int, numbered: bool) -> str:
    """The number (in the accent colour), then the caption."""
    parts = []
    if numbered:
        parts.append(f'<span foreground="#c74500" weight="bold">'
                     f'{number_text(number)}</span>  ')
    parts.append(GLib.markup_escape_text(photo.caption))
    return ''.join(parts)


def _caption(w: _Writer, photo: Photo, number: int, width: float,
             under: bool) -> tuple[str, float]:
    """What is written under a photo, and its height."""
    if under:
        markup = _caption_markup(photo, number, True)
        size = 8.5
    else:
        markup = (f'<span foreground="#737373">{number_text(number)}'
                  '</span>')
        size = 7.5
    return markup, _height(w.cr, markup, size, width, markup=True) + 8


def _photo(w: _Writer, image: _Image, photo: Photo, number: int,
           x: float, y: float, width: float, height: float,
           valign: float = 0.5) -> None:
    under = w.pitch.captions == UNDER
    markup, room = _caption(w, photo, number, width, under)
    left, top, drawn_w, drawn_h = image.draw(w.cr, x, y, width,
                                             height - room, valign)
    _text(w.cr, left, top + drawn_h + 7, markup, 8.5 if under else 7.5,
          drawn_w, markup=True)


def _photo_beside(w: _Writer, image: _Image, photo: Photo,
                  number: int) -> None:
    """An upright photo on a lengthwise page, its caption beside it."""
    side = 190.0
    under = w.pitch.captions == UNDER
    top = w.margin
    height = w.bottom - top
    drawn_w, _h = image.fit(w.inner - side - 28, height)
    left = w.margin + (w.inner - side - 28 - drawn_w) / 2
    image.draw(w.cr, left, top, drawn_w, height)
    x = left + drawn_w + 28
    markup = _caption_markup(photo, number, True) if under else \
        f'<span foreground="#737373">{number_text(number)}</span>'
    size = 9.0 if under else 7.5
    text_h = _height(w.cr, markup, size, side, markup=True, spacing=1.2)
    _text(w.cr, x, top + height - text_h, markup, size, side, markup=True,
          spacing=1.2)


def _open_chapters(w: _Writer, start: int, end: int,
                   used: set[int]) -> int:
    """The title and text of the chapters from `start` to `end`: not of
    one without text nor photos. Returns the next one to open."""
    for index in range(start, end):
        title, text = w.pitch.chapters[index]
        paragraphs = text_markup(text)
        if paragraphs or (title.strip() and index in used):
            _long_text(w, paragraphs, CHAPTER, (index + 1,), title.strip())
    return max(start, end)


def _pair(w: _Writer, two: list[tuple[_Image, Photo]],
          number: int) -> None:
    """Two photos meant to be seen together, on one page: side by side at
    the same height or one above the other, whichever shows them larger.
    """
    under = w.pitch.captions == UNDER
    gap = 24.0
    height = w.bottom - w.margin
    ratios = [image.width / image.height for image, _photo in two]
    # Side by side: narrower photos may have longer captions.
    side = min(height - 24, (w.inner - gap) / sum(ratios))
    for _again in range(3):
        rooms = [_caption(w, photo, number + i, side * ratios[i], under)[1]
                 for i, (_image, photo) in enumerate(two)]
        side = max(40.0, min(side, height - max(rooms)))
    half = (height - gap) / 2
    stacked = [image.fit(w.inner, half - _caption(
        w, photo, number + i, w.inner, under)[1])
        for i, (image, photo) in enumerate(two)]
    if side * side * sum(ratios) >= sum(a * b for a, b in stacked):
        x = (w.width - side * sum(ratios) - gap) / 2
        top = w.margin + (height - side - max(rooms)) / 2
        for i, (image, photo) in enumerate(two):
            width = side * ratios[i]
            _photo(w, image, photo, number + i, x, top, width,
                   side + rooms[i], valign=0.0)
            x += width + gap
        return
    for i, (image, photo) in enumerate(two):
        _photo(w, image, photo, number + i, w.margin,
               w.margin + i * (half + gap), w.inner, half,
               valign=1.0 - i)


def _quote(w: _Writer, quote: Quote) -> None:
    """A sentence on a page of its own, as large as it fits."""
    w.next_page(QUOTE)
    width = min(w.inner, 520.0 if w.landscape else 400.0)
    x = (w.width - width) / 2
    room = w.bottom - w.margin - 60
    text = f'« {" ".join(quote.text.split())} »'
    style = dict(italic=True, family='Serif', spacing=1.35)
    size = next((s for s in (24, 20, 17, 14, 12, 10, 8.5)
                 if _height(w.cr, text, s, width, **style) <= room), 7)
    height = _height(w.cr, text, size, width, **style)
    y = w.margin + max(0.0, (room - height) / 2)
    w.cr.set_source_rgb(*ACCENT)
    w.cr.rectangle(x, y, 36, 3)
    w.cr.fill()
    y += 22
    y += _text(w.cr, x, y, text, size, width, **style) + 14
    _text(w.cr, x, y, quote.who, 9.5, width, GREY,
          weight=Pango.Weight.BOLD)


def _photos(w: _Writer, images: list[tuple[_Image, Photo]]) -> None:
    """One photo a page; two lengthwise ones above each other on an
    upright page, two upright ones side by side on a lengthwise page.
    Those of a chapter follow its text, and the quotes are where they
    are in the story."""
    chapters = len(w.pitch.chapters)
    quotes = sorted(w.pitch.quotes, key=lambda q: q.rank)
    used = {photo.chapter for _image, photo in images} | {
        quote.chapter for quote in quotes}
    opened = 0
    index = 0
    top, bottom = w.margin, w.bottom
    while index < len(images):
        image, photo = images[index]
        number = index + 1
        while quotes and quotes[0].rank < photo.rank:
            opened = _open_chapters(
                w, opened, min(chapters, quotes[0].chapter + 1), used)
            _quote(w, quotes.pop(0))
        opened = _open_chapters(w, opened, min(chapters, photo.chapter + 1),
                                used)
        after = images[index + 1][1] if index + 1 < len(images) else None
        if after is not None and photo.pair and after.pair == photo.pair:
            w.next_page(PHOTOS, (number, number + 1))
            _pair(w, images[index:index + 2], number)
            index += 2
            continue
        # Not across chapters nor a quote, and never half of a pair.
        following = images[index + 1][0] if after is not None \
            and (not chapters or after.chapter == photo.chapter) \
            and not (quotes and quotes[0].rank < after.rank) \
            and not _paired(images, index) \
            and not _paired(images, index + 1) else None
        # Two that lie across the page share it.
        pair = following is not None and \
            image.upright == following.upright == w.landscape
        w.next_page(PHOTOS, (number, number + 1) if pair else (number,))
        if pair and not w.landscape:
            middle = (top + bottom) / 2
            _photo(w, image, photo, number, w.margin, top, w.inner,
                   middle - top - 10, valign=1.0)
            _photo(w, *images[index + 1], number + 1, w.margin,
                   middle + 10, w.inner, bottom - middle - 10, valign=0.0)
            index += 2
        elif pair:
            half = (w.inner - 24) / 2
            _photo(w, image, photo, number, w.margin, top, half,
                   bottom - top)
            _photo(w, *images[index + 1], number + 1,
                   w.margin + half + 24, top, half, bottom - top)
            index += 2
        elif w.landscape and image.upright and \
                w.pitch.captions == UNDER:
            _photo_beside(w, image, photo, number)
            index += 1
        else:
            _photo(w, image, photo, number, w.margin, top, w.inner,
                   bottom - top)
            index += 1
    for quote in quotes:
        opened = _open_chapters(w, opened,
                                min(chapters, quote.chapter + 1), used)
        _quote(w, quote)
    _open_chapters(w, opened, chapters, used)


def _paired(images: list[tuple[_Image, Photo]], index: int) -> bool:
    """Whether a photo opens a pair (the other one may be missing)."""
    return index + 1 < len(images) and bool(images[index][1].pair) and \
        images[index][1].pair == images[index + 1][1].pair


def _captions_page(w: _Writer, photos: list[Photo]) -> None:
    """Every caption, numbered, on pages of their own."""
    columns = 2 if w.landscape else 1
    gap = 28.0
    width = (w.inner - gap * (columns - 1)) / columns
    w.next_page(CAPTIONS)
    start = w.heading(w.pitch.label('Captions'))
    column, y = 0, start
    for number, photo in enumerate(photos, start=1):
        markup = _caption_markup(photo, number, True)
        height = _height(w.cr, markup, 9, width, markup=True, spacing=1.2)
        if y + height > w.bottom and y > start:
            column += 1
            y = start
            if column == columns:
                w.next_page(CAPTIONS)
                column, y, start = 0, w.margin, w.margin
        x = w.margin + column * (width + gap)
        y += _text(w.cr, x, y, markup, 9, width, markup=True,
                   spacing=1.2) + 12


def _contact_sheet(w: _Writer, images: list[tuple[_Image, Photo]]) -> None:
    """Every photo small, numbered: what an editor picks from."""
    columns = 5 if w.landscape else 4
    gap = 10.0
    cell = (w.inner - gap * (columns - 1)) / columns
    box = cell * 2 / 3 if w.landscape else cell
    w.next_page(SHEET)
    y = w.heading(w.pitch.label('Contact Sheet'))
    if w.landscape:     # four rows, under the heading too
        box = min(box, (w.bottom - y - 3 * 22 - 14) / 4)
    for index, (image, _photo) in enumerate(images):
        column = index % columns
        if column == 0 and index:
            y += box + 22
        if column == 0 and y + box + 14 > w.bottom:
            w.next_page(SHEET)
            y = w.margin
        cr = w.cr
        x = w.margin + column * (cell + gap)
        cr.set_source_rgb(0.95, 0.95, 0.95)
        cr.rectangle(x, y, cell, box)
        cr.fill()
        image.draw(cr, x + 4, y + 4, cell - 8, box - 8)
        _text(cr, x, y + box + 4, number_text(index + 1), 7, cell, GREY)


def _map_page(w: _Writer, images: list[tuple[_Image, Photo]]) -> None:
    """Where the photos were taken, numbered as in the pages; nothing
    when none is located or the map data is not there."""
    points = [(photo.position[0], photo.position[1], number)
              for number, (_i, photo) in enumerate(images, start=1)
              if photo.position is not None]
    if not points or not locator_map.available(w.pitch.map_folder):
        return
    w.next_page(MAP)
    top = w.heading(w.pitch.label('Map'))
    height = w.bottom - top
    if not w.landscape:
        height = min(height, w.inner * 1.25)
    try:
        locator_map.draw(w.cr, w.margin, top, w.inner, height,
                         locator_map.Content(points), w.pitch.map_folder)
    except locator_map.MapDataError:
        pass
    shown = len(points)
    if shown < len(images) and top + height + 30 < w.bottom:
        _text(w.cr, w.margin, top + height + 10,
              w.pitch.labels.get('located', '%d of %d photos located')
              % (shown, len(images)), 8,
              w.inner, GREY)


def _compose(writer: _Writer, cover: _Image | None,
             images: list[tuple[_Image, Photo]]) -> None:
    """Every page, in order."""
    pitch = writer.pitch
    if cover is None and images:
        cover = images[0][0]
    if cover is not None and pitch.cover_style == FULL:
        _cover_full(writer, cover)
        writer.rest = text_markup(pitch.summary)
    else:
        _cover_half(writer, cover)
    if writer.rest:
        _long_text(writer, writer.rest)
    if pitch.map_folder is not None:
        _map_page(writer, images)
    _photos(writer, images)
    if pitch.captions == PAGE and images:
        _captions_page(writer, [photo for _i, photo in images])
    if pitch.contact_sheet and images:
        _contact_sheet(writer, images)


def _read(path: Path | None, small: bool = False) -> _Image | None:
    """The photo, or None when it cannot be read."""
    if path is None:
        return None
    try:
        return _Image(path, small)
    except (GLib.Error, cairo.Error):
        return None


def write_pitch(target: Path, pitch: Pitch,
                progress: Callable[[float], None] = lambda _f: None,
                ) -> int:
    """Write the PDF; returns its number of pages. Photos that cannot
    be read are left out. Raises OSError (or cairo.Error)."""
    images = []
    for done, photo in enumerate(pitch.photos, start=1):
        image = _read(photo.path)
        if image is not None:
            images.append((image, photo))
        progress(0.8 * done / max(1, len(pitch.photos)))
    cover = _read(pitch.cover)
    partial = target.with_name(f'.{target.name}.part')
    try:
        writer = _PdfWriter(partial, pitch)
        _compose(writer, cover, images)
        pages = writer.page
        writer.finish()
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    progress(1.0)
    return pages


def first(pitch: Pitch, count: int) -> Pitch:
    """The same with the first photos only."""
    photos = pitch.photos[:count]
    last = photos[-1].rank if photos else -1
    return replace(pitch, photos=photos, quotes=[
        q for q in pitch.quotes if q.rank < last])


def preview(pitch: Pitch, cache: dict[Path, _Image | None],
            longest: int = 640,
            stopped: Callable[[], bool] = lambda: False) -> list[Page]:
    """The pages of the PDF as small pictures, `longest` pixels on their
    longest side. The photos read are kept in `cache`: the next preview
    is made at once. Nothing when `stopped` says so meanwhile."""
    for path in [pitch.cover] + [photo.path for photo in pitch.photos]:
        if stopped():
            return []
        if path is not None and path not in cache:
            cache[path] = _read(path, small=True)
    images = [(image, photo) for photo in pitch.photos
              if (image := cache[photo.path]) is not None]
    writer = _PreviewWriter(pitch, longest)
    _compose(writer, cache[pitch.cover] if pitch.cover else None, images)
    writer.finish()
    return writer.pages
