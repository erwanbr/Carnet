# pitch_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Offer to an Editor: the title, text and layout of the PDF, and what
it will look like.

The choices are on the left, in the order of the PDF. Those of the
layout are pictograms: a page is drawn as it will be, in the direction
chosen. On the right are the very pages of the PDF, drawn small by the
code that writes it (see `pitch.preview`), with the project's photos;
they follow each change, and show the page it is about.

The dialog stays while the file is made: its foot says how far it is,
then opens the file or its folder.

The title and text belong to the project (synchronised, backed up), and
are saved as they are typed: they are found again whatever happens. From
a wall, there can be a text for each chapter instead, kept on the wall.
The layout is a setting of this computer.
"""

from __future__ import annotations

import sys
import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

import cairo
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gsk, Gtk, Pango

from . import locator_map, pitch, wall
from .pitch import FULL, HALF, LANDSCAPE, PAGE, PORTRAIT, UNDER
from .richeditor import FormatBar, RichTextView
from .richtext import MARKDOWN, to_markdown
from .richtext import load as load_blocks

PAGE_SIDE = 300                 # the longest side of a page shown,
LANDSCAPE_SIDE = 250            # smaller lengthwise: two fit side by side
FIRST = 4                       # photos read before the first preview
A4_RATIO = 210 / 297
PROJECT, CHAPTERS = 'project', 'chapters'       # whose text


# -- pictograms ---------------------------------------------------------------

class Pictogram(Gtk.DrawingArea):
    """What a choice does to the pages, drawn in a few strokes with the
    colours of the theme."""

    def __init__(self, name: str, landscape: bool = False,
                 size: int = 64, **kwargs):
        super().__init__(content_height=size, content_width=size,
                         accessible_role=Gtk.AccessibleRole.PRESENTATION,
                         **kwargs)
        self.name = name
        self.landscape = landscape
        self.set_draw_func(self._draw)

    def turn(self, landscape: bool) -> None:
        """Draw it on a page in the other direction."""
        self.landscape = landscape
        self.queue_draw()

    def _draw(self, _area, cr: cairo.Context, width: int,
              height: int) -> None:
        self.ink = self.get_color()
        self.accent = Adw.StyleManager.get_default() \
            .get_accent_color_rgba()
        name = self.name
        landscape = {PORTRAIT: False, LANDSCAPE: True}.get(
            name, self.landscape)
        long = min(width, height) - 2
        w, h = (long, long * A4_RATIO) if landscape \
            else (long * A4_RATIO, long)
        x, y = (width - w) / 2, (height - h) / 2
        if name == PAGE:            # a page of photo, a page of captions
            shift = w * 0.2
            w, h = w * 0.86, h * 0.86
            x, y = (width - w - shift) / 2, (height - h * 1.1) / 2
            self._page(cr, x + shift, y + h * 0.1, w, h)
            self._list(cr, x + shift, y + h * 0.1, w, h)
            # The page in front hides the other one.
            cr.save()
            cr.set_operator(cairo.OPERATOR_CLEAR)
            cr.rectangle(x - 1, y - 1, w * 0.62 + 2, h * 0.8 + 2)
            cr.fill()
            cr.restore()
            w, h = w * 0.62, h * 0.8
            self._page(cr, x, y, w, h)
            self._photo(cr, x + w * 0.1, y + h * 0.1, w * 0.8, h * 0.8)
            return
        self._page(cr, x, y, w, h)
        gap = long * 0.08
        inner_w, inner_h = w - 2 * gap, h - 2 * gap
        left, top = x + gap, y + gap
        if name == PORTRAIT:
            half = (inner_h - gap) / 2
            self._photo(cr, left, top, inner_w, half)
            self._photo(cr, left, top + half + gap, inner_w, half)
        elif name == LANDSCAPE:
            half = (inner_w - gap) / 2
            self._photo(cr, left, top, half, inner_h)
            self._photo(cr, left + half + gap, top, half, inner_h)
        elif name == FULL:
            self._photo(cr, x, y, w, h)
            cr.set_source_rgba(1, 1, 1, 0.95)
            self._lines(cr, left, y + h - gap - 7, inner_w,
                        (0.75, 0.45), 2.4)
        elif name == HALF:
            if landscape:
                self._photo(cr, x, y, w * 0.55, h)
                self._set(cr, 0.75)
                self._lines(cr, x + w * 0.55 + gap, y + h * 0.4,
                            w * 0.45 - 2 * gap, (1.0, 0.6), 2.4)
            else:
                self._photo(cr, x, y, w, h * 0.5)
                self._set(cr, 0.75)
                self._lines(cr, left, y + h * 0.5 + gap + 2, inner_w,
                            (0.8, 0.5), 2.4)
                self._set(cr, 0.35)
                self._lines(cr, left, y + h * 0.5 + gap + 14, inner_w,
                            (1.0, 0.9), 1.4)
        elif name == UNDER:
            self._photo(cr, left, top, inner_w, inner_h - 11)
            self._set(cr, 0.75)
            self._lines(cr, left, top + inner_h - 6, inner_w,
                        (1.0, 0.6), 1.8)
        elif name == PROJECT:
            self._set(cr, 0.75)
            self._lines(cr, left, top + 2, inner_w, (0.6,), 2.8)
            self._set(cr, 0.45)
            self._lines(cr, left, top + 12, inner_w,
                        (1, 0.92, 1, 0.6), 2)
            self._photo(cr, left, top + inner_h * 0.62, inner_w,
                        inner_h * 0.38)
        elif name == CHAPTERS:
            for start in (0, 0.54):
                y = top + inner_h * start
                self._set(cr, 1, True)
                self._lines(cr, left, y, inner_w, (0.5,), 2.6)
                self._set(cr, 0.45)
                self._lines(cr, left, y + 6, inner_w, (1, 0.7), 1.8)
                self._photo(cr, left, y + 15, inner_w,
                            max(4, inner_h * 0.46 - 15))
        elif name == 'sheet':
            columns, rows = (5, 4) if landscape else (4, 5)
            step = 2.0
            cell_w = (inner_w - step * (columns - 1)) / columns
            cell_h = (inner_h - step * (rows - 1)) / rows
            self._set(cr, 1, True)
            for index in range(columns * rows - 1):
                cr.rectangle(left + index % columns * (cell_w + step),
                             top + index // columns * (cell_h + step),
                             cell_w, cell_h)
            cr.fill()
        elif name == 'map':
            self._set(cr, 0.35)
            cr.set_line_width(1.2)
            cr.move_to(x, y + h * 0.35)
            cr.curve_to(x + w * 0.4, y + h * 0.1, x + w * 0.5,
                        y + h * 0.75, x + w, y + h * 0.55)
            cr.stroke()
            self._set(cr, 1, True)
            for px, py in ((0.3, 0.6), (0.52, 0.34), (0.74, 0.72)):
                cr.arc(x + w * px, y + h * py, 2.4, 0, 6.3)
                cr.fill()

    def _set(self, cr: cairo.Context, alpha: float,
             accent: bool = False) -> None:
        colour = self.accent if accent else self.ink
        cr.set_source_rgba(colour.red, colour.green, colour.blue, alpha)

    def _page(self, cr: cairo.Context, x: float, y: float, w: float,
              h: float) -> None:
        cr.rectangle(x, y, w, h)
        self._set(cr, 0.07)
        cr.fill_preserve()
        self._set(cr, 0.5)
        cr.set_line_width(1)
        cr.stroke()

    def _photo(self, cr: cairo.Context, x: float, y: float, w: float,
               h: float) -> None:
        """A photo: a sun over two hills."""
        cr.save()
        cr.rectangle(x, y, w, h)
        cr.clip()
        self._set(cr, 0.45, True)
        cr.paint()
        side = min(w, h)
        self._set(cr, 1, True)
        cr.move_to(x, y + h)
        cr.line_to(x + w * 0.35, y + h - side * 0.5)
        cr.line_to(x + w * 0.6, y + h - side * 0.15)
        cr.line_to(x + w * 0.75, y + h - side * 0.32)
        cr.line_to(x + w, y + h)
        cr.fill()
        cr.arc(x + w * 0.72, y + side * 0.25, side * 0.09, 0, 6.3)
        cr.fill()
        cr.restore()

    @staticmethod
    def _lines(cr: cairo.Context, x: float, y: float, w: float,
               lengths: tuple[float, ...], thick: float) -> None:
        for index, length in enumerate(lengths):
            cr.rectangle(x, y + index * thick * 2, w * length, thick)
        cr.fill()

    def _list(self, cr: cairo.Context, x: float, y: float, w: float,
              h: float) -> None:
        """Numbered captions, down the page."""
        rows = max(3, int((h - 8) // 6))
        for index in range(rows):
            top = y + 6 + index * 6
            self._set(cr, 1, True)
            cr.rectangle(x + w * 0.66, top, 2.4, 2)
            cr.fill()
            self._set(cr, 0.6)
            cr.rectangle(x + w * 0.66 + 4, top,
                         w * 0.34 - 8, 2)
            cr.fill()


class Choices(Gtk.Box):
    """One choice among a few, each a pictogram, its name and what it
    brings."""

    def __init__(self, options: tuple[tuple[str, str, str], ...],
                 selected: str, landscape: bool, chosen):
        super().__init__(spacing=10, homogeneous=True)
        self.pictograms = []
        self.notes: dict[str, Gtk.Label] = {}
        self.buttons: dict[str, Gtk.ToggleButton] = {}
        if selected not in [value for value, _t, _n in options]:
            selected = options[0][0]
        first = None
        for value, title, note in options:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                          margin_top=8, margin_bottom=8, margin_start=4,
                          margin_end=4)
            picture = Pictogram(value, landscape)
            self.pictograms.append(picture)
            box.append(picture)
            box.append(Gtk.Label(label=title, wrap=True, margin_top=4,
                                 justify=Gtk.Justification.CENTER,
                                 css_classes=['heading']))
            self.notes[value] = Gtk.Label(
                label=note, wrap=True, justify=Gtk.Justification.CENTER,
                valign=Gtk.Align.START, max_width_chars=22,
                css_classes=['caption', 'dim-label'])
            box.append(self.notes[value])
            button = Gtk.ToggleButton(child=box, active=value == selected,
                                      css_classes=['card', 'pitch-choice'])
            if first is None:
                first = button
            else:
                button.set_group(first)
            button.connect('toggled', lambda b, v=value:
                           chosen(v) if b.get_active() else None)
            self.buttons[value] = button
            self.append(button)

    def turn(self, landscape: bool) -> None:
        for picture in self.pictograms:
            picture.turn(landscape)


# -- the pages ----------------------------------------------------------------

def page_name(page: pitch.Page) -> str:
    if page.kind == pitch.PHOTOS:
        if len(page.numbers) == 1:
            return _('Photo %d') % page.numbers[0]
        # Translators: two photos on a page, such as "Photos 3 and 4".
        return _('Photos %d and %d') % page.numbers
    if page.kind == pitch.QUOTE:
        return _('Quote')
    if page.kind == pitch.CHAPTER:
        return _('Chapter %d') % page.numbers[0]
    return {pitch.COVER: _('Cover'), pitch.TEXT: _('Text'),
            pitch.MAP: _('Map'), pitch.CAPTIONS: _('Captions'),
            pitch.SHEET: _('Contact sheet')}[page.kind]


class _PageView(Gtk.Box):
    """A page of the preview and its name."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                         halign=Gtk.Align.CENTER, valign=Gtk.Align.START)
        self.picture = Gtk.Picture(css_classes=['pitch-page'],
                                   can_shrink=False,
                                   halign=Gtk.Align.CENTER)
        self.label = Gtk.Label(css_classes=['caption', 'dim-label'])
        self.append(self.picture)
        self.append(self.label)

    def show_page(self, page: pitch.Page) -> None:
        self.kind, self.numbers = page.kind, page.numbers
        side = LANDSCAPE_SIDE if page.width > page.height else PAGE_SIDE
        scale = side / max(page.width, page.height)
        # Cairo's RGB24: the fourth byte says nothing.
        layout = Gdk.MemoryFormat.B8G8R8X8 if sys.byteorder == 'little' \
            else Gdk.MemoryFormat.X8R8G8B8
        texture = Gdk.MemoryTexture.new(
            page.width, page.height, layout, GLib.Bytes.new(page.pixels),
            page.stride)
        # Half the size it was drawn at: sharp on a dense screen too.
        size = Graphene.Size().init(round(page.width * scale),
                                    round(page.height * scale))
        snapshot = Gtk.Snapshot()
        snapshot.append_scaled_texture(
            texture, Gsk.ScalingFilter.TRILINEAR,
            Graphene.Rect().init(0, 0, size.width, size.height))
        self.picture.set_paintable(snapshot.to_paintable(size))
        name = page_name(page)
        self.picture.set_alternative_text(name)
        self.label.set_label(name)


class Preview(Gtk.Box):
    """The pages of the PDF. `make` gives what to draw (a `Pitch`); the
    drawing is done in a thread, one at a time, the last asked wins."""

    def __init__(self, make, **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.make = make
        self.views: list[_PageView] = []
        self.closed = False
        self._cache: dict = {}
        self._waiting = 0
        self._working = False
        self._again = False
        self._about = ''            # the kind of page to show,
        self._number = 0            # and which chapter
        self._light = 0
        head = Gtk.Box(spacing=8, margin_start=18, margin_end=18,
                       margin_top=12, margin_bottom=4)
        head.append(Gtk.Label(label=_('Preview'), css_classes=['heading']))
        self.count = Gtk.Label(css_classes=['dim-label'], hexpand=True,
                               xalign=0)
        head.append(self.count)
        self.spinner = Adw.Spinner(visible=False)
        head.append(self.spinner)
        self.append(head)
        self.flow = Adw.WrapBox(child_spacing=20, line_spacing=18, align=0.5,
                                margin_top=12, margin_bottom=24,
                                margin_start=18, margin_end=18)
        self.scrolled = Gtk.ScrolledWindow(
            child=self.flow, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(self.scrolled)

    def ask(self, about: str = '', delay: int = 60,
            number: int = 0) -> None:
        """Draw again soon, then show the page `about` which it is (that
        of the chapter `number`)."""
        if about:
            self._about, self._number = about, number
        if self._waiting:
            GLib.source_remove(self._waiting)
        self._waiting = GLib.timeout_add(delay, self._start)

    def close(self) -> None:
        self.closed = True
        for source in (self._waiting, self._light):
            if source:
                GLib.source_remove(source)
        self._waiting = self._light = 0

    def _start(self) -> bool:
        self._waiting = 0
        if self._working:
            self._again = True
            return GLib.SOURCE_REMOVE
        self._working = True
        self.spinner.set_visible(True)
        content = self.make()
        cache = self._cache

        def work() -> None:
            pages, error = [], ''
            try:
                # The first photos at once, the others when read.
                if any(p.path not in cache for p in content.photos[FIRST:]):
                    early = pitch.preview(
                        pitch.first(content, FIRST), cache,
                        2 * PAGE_SIDE, lambda: self.closed)
                    GLib.idle_add(self._show, early, False)
                pages = pitch.preview(content, cache, 2 * PAGE_SIDE,
                                      lambda: self.closed)
            except Exception as failure:  # noqa: BLE001 - cairo errors too
                error = str(failure)
                print(f'carnet: no preview of the PDF: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._done, pages, len(content.photos), error)

        threading.Thread(target=work, daemon=True).start()
        return GLib.SOURCE_REMOVE

    def _done(self, pages: list[pitch.Page], photos: int,
              error: str) -> bool:
        self._working = False
        if self.closed:
            return GLib.SOURCE_REMOVE
        if self._again:             # changed meanwhile
            self._again = False
            self._start()
            return GLib.SOURCE_REMOVE
        self.spinner.set_visible(False)
        if error:
            self.count.set_label(_('No preview: %s') % error)
            return GLib.SOURCE_REMOVE
        self.count.set_label(' · '.join((
            ngettext('%d page', '%d pages', len(pages)) % len(pages),
            ngettext('%d photo', '%d photos', photos) % photos)))
        self._show(pages, True)
        return GLib.SOURCE_REMOVE

    def _show(self, pages: list[pitch.Page], whole: bool) -> bool:
        if self.closed:
            return GLib.SOURCE_REMOVE
        # Pages already there are drawn again in place: no jump. The
        # first photos never shorten what is shown.
        if whole:
            for view in self.views[len(pages):]:
                self.flow.remove(view)
            del self.views[len(pages):]
        elif self.views:
            return GLib.SOURCE_REMOVE
        for index, page in enumerate(pages):
            if index == len(self.views):
                self.views.append(_PageView())
                self.flow.append(self.views[-1])
            self.views[index].show_page(page)
        if whole and self._about:
            about, self._about = self._about, ''
            view = next((v for v in self.views if v.kind == about and
                         (not self._number or self._number in v.numbers)),
                        None)
            if view is not None:
                # Once the pages have their new places.
                GLib.timeout_add(60, self._point_at, view)
        return GLib.SOURCE_REMOVE

    def _point_at(self, view: _PageView) -> bool:
        """Scroll to a page and outline it for a moment."""
        if self.closed or view.get_parent() is None:
            return GLib.SOURCE_REMOVE
        found, point = view.compute_point(self.flow, Graphene.Point())
        if found:
            adjustment = self.scrolled.get_vadjustment()
            top = adjustment.get_value()
            if point.y < top or point.y + view.get_height() > \
                    top + adjustment.get_page_size():
                adjustment.set_value(max(0, point.y - 6))
        self._unlight()
        view.picture.add_css_class('shown')
        self._light = GLib.timeout_add(1600, self._light_out)
        return GLib.SOURCE_REMOVE

    def _light_out(self) -> bool:
        self._light = 0
        self._unlight()
        return GLib.SOURCE_REMOVE

    def _unlight(self) -> None:
        if self._light:
            GLib.source_remove(self._light)
            self._light = 0
        for view in self.views:
            view.picture.remove_css_class('shown')


# -- making the file ------------------------------------------------------------

class MakingBar(Gtk.Stack):
    """The foot of the dialog: the button that makes the PDF, how far it
    is, then the file made, to open or to find."""

    def __init__(self, create):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE,
                         vhomogeneous=True, hhomogeneous=False)
        self.target: Path | None = None
        ready = self._page('ready', Gtk.Orientation.VERTICAL)
        ready.append(self._create_button(create))
        ready.append(Gtk.Label(
            label=_('You will be asked where to save it'), wrap=True,
            css_classes=['caption', 'dim-label']))
        making = self._page('making', Gtk.Orientation.VERTICAL)
        making.append(Gtk.Label(label=_('Making the PDF…'),
                                css_classes=['heading']))
        self.progress = Gtk.ProgressBar(width_request=320,
                                        halign=Gtk.Align.CENTER)
        making.append(self.progress)
        made = self._page('made', Gtk.Orientation.HORIZONTAL)
        self.sign = Gtk.Image(pixel_size=24)
        made.append(self.sign)
        said = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                       valign=Gtk.Align.CENTER)
        self.title = Gtk.Label(xalign=0, css_classes=['heading'],
                               ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.detail = Gtk.Label(xalign=0,
                                ellipsize=Pango.EllipsizeMode.MIDDLE,
                                css_classes=['caption', 'dim-label'])
        said.append(self.title)
        said.append(self.detail)
        made.append(said)
        self.again = Gtk.Button(label=_('Create again…'),
                                valign=Gtk.Align.CENTER)
        self.again.connect('clicked', lambda _b: create())
        self.folder = Gtk.Button(label=_('Show in the folder'),
                                 valign=Gtk.Align.CENTER)
        self.folder.connect('clicked', lambda _b: self._launcher()
                            .open_containing_folder(self.get_root(), None,
                                                    None))
        self.open = Gtk.Button(label=_('Open the PDF'),
                               valign=Gtk.Align.CENTER,
                               css_classes=['suggested-action'])
        self.open.connect('clicked', lambda _b: self._launcher().launch(
            self.get_root(), None, None))
        # On several lines when the window is narrow.
        buttons = Adw.WrapBox(child_spacing=8, line_spacing=8, align=1,
                              valign=Gtk.Align.CENTER)
        for button in (self.again, self.folder, self.open):
            buttons.append(button)
        made.append(buttons)

    def _page(self, name: str, orientation: Gtk.Orientation) -> Gtk.Box:
        box = Gtk.Box(orientation=orientation, spacing=8, margin_top=10,
                      margin_bottom=10, margin_start=18, margin_end=18,
                      valign=Gtk.Align.CENTER)
        self.add_named(box, name)
        return box

    @staticmethod
    def _create_button(create) -> Gtk.Button:
        button = Gtk.Button(label=_('Create the PDF…'),
                            halign=Gtk.Align.CENTER,
                            css_classes=['suggested-action', 'pill'])
        button.connect('clicked', lambda _b: create())
        return button

    def _launcher(self) -> Gtk.FileLauncher:
        return Gtk.FileLauncher.new(Gio.File.new_for_path(str(self.target)))

    def start(self) -> None:
        self.progress.set_fraction(0)
        self.set_visible_child_name('making')

    def changed(self) -> None:
        """The file made is no longer what the dialog shows."""
        if self.get_visible_child_name() == 'made':
            self.set_visible_child_name('ready')

    def done(self, target: Path, pages: int, error: str) -> None:
        self.target = target
        self.sign.set_from_icon_name(
            'dialog-error-symbolic' if error else 'object-select-symbolic')
        self.sign.set_css_classes(['error' if error else 'success'])
        if error:
            self.title.set_label(_('The PDF could not be made'))
            self.detail.set_label(error)
        else:
            self.title.set_label(_('%s is ready') % target.name)
            self.detail.set_label(' · '.join((
                ngettext('%d page', '%d pages', pages) % pages,
                GLib.format_size(target.stat().st_size),
                str(target.parent))))
        self.detail.set_tooltip_text(error or str(target))
        self.open.set_visible(not error)
        self.folder.set_visible(not error)
        self.set_visible_child_name('made')


# -- the dialog ---------------------------------------------------------------

class PitchDialog(Adw.Dialog):
    """`story`: the photos of a wall (uuids), in their order; `chapters`:
    those of the wall, or the only one exported (not `whole`), and `keep`
    what saves their texts."""

    def __init__(self, card, story: list[str] | None = None,
                 chapters: list[wall.Chapter] = (), keep=None,
                 whole: bool = True):
        super().__init__(title=_('Offer to an editor'), content_width=1120,
                         content_height=820)
        self.card = card
        self.story = story
        self.places = wall.places(chapters)
        self.chapters = list(chapters)
        self.photos = card.pitch_photos(story, self.places, self.chapters)
        self.said = card.wall_quotes(self.chapters) \
            if wall.clips(self.chapters) else []
        self.layout = card.pitch_layout()
        self.titles = [chapter.title for chapter in chapters]
        self.texts = [chapter.text for chapter in chapters]
        self.keep = keep
        self.part = 0               # the chapter whose text is shown
        # Chosen each time: a chapter alone comes with its own text.
        self.whole = whole
        self.layout['text'] = PROJECT if whole else CHAPTERS
        self._pending = 0
        page = Adw.PreferencesPage()
        page.add(self._format_group())
        page.add(self._cover_group(card.project))
        page.add(self._text_group(card.project))
        if self.said:
            page.add(self._quotes_group())
        page.add(self._photos_group())
        page.add(self._extra_group())
        self._show_cover()
        self._turn()
        # The room goes to the preview.
        choices = Adw.Clamp(child=page, maximum_size=480, hexpand=False)
        choices.set_size_request(430, -1)
        self.preview = Preview(self._pitch, hexpand=True,
                               css_classes=['pitch-preview'])
        body = Gtk.Box()
        body.append(choices)
        line = Gtk.Separator()
        body.append(line)
        body.append(self.preview)
        self.bar = MakingBar(self._create)
        view = Adw.ToolbarView(content=body,
                               bottom_bar_style=Adw.ToolbarStyle.RAISED)
        view.add_top_bar(Adw.HeaderBar())
        view.add_bottom_bar(self.bar)
        self.set_child(view)
        # A narrow window: the pages under the choices.
        narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse('max-width: 780sp'))
        narrow.add_setter(body, 'orientation', Gtk.Orientation.VERTICAL)
        narrow.add_setter(body, 'homogeneous', True)
        narrow.add_setter(line, 'visible', False)
        narrow.add_setter(choices, 'width-request', -1)
        narrow.add_setter(choices, 'maximum-size', 640)
        self.add_breakpoint(narrow)
        self.set_size_request(360, 360)
        self.connect('closed', self._on_closed)
        self.preview.ask()

    # -- the choices ------------------------------------------------------

    def _choices(self, key: str, about,
                 options: tuple[tuple[str, str, str], ...]) -> Choices:
        """`about`: the kind of page each value is seen on."""
        def chosen(value: str) -> None:
            self.layout[key] = value
            self.card.set_pitch_layout(self.layout)
            self.bar.changed()
            if key == 'page':
                self._turn()
            elif key == 'text':
                self._show_text()
            self.preview.ask(about[value])
        return Choices(options, self.layout[key],
                       self.layout['page'] == LANDSCAPE, chosen)

    def _format_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Pages'))
        self.format = self._choices(
            'page', {PORTRAIT: pitch.PHOTOS, LANDSCAPE: pitch.PHOTOS},
            ((PORTRAIT, _('Portrait'),
              _('Landscape photos go two to a page')),
             (LANDSCAPE, _('Landscape'),
              _('Portrait photos go two to a page, the others fill it'))))
        group.add(self.format)
        return group

    def _cover_group(self, project) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Cover'))
        self.cover = self._choices(
            'cover', {FULL: pitch.COVER, HALF: pitch.COVER},
            ((FULL, _('Whole page'), _('The title over the photo')),
             (HALF, _('Half page'), '')))
        self.cover.set_margin_bottom(12)
        group.add(self.cover)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                           css_classes=['boxed-list'])
        self.title_row = Adw.EntryRow(title=_('Title'))
        self.title_row.set_text(project.pitch_title or project.title)
        self.title_row.connect('changed', lambda _r: self._typed('cover'))
        rows.append(self.title_row)
        self.email_row = Adw.EntryRow(title=_('Email'))
        self.email_row.set_input_purpose(Gtk.InputPurpose.EMAIL)
        self.email_row.set_text(self.card.db.get_setting('pitch_email'))
        self.email_row.connect('changed', lambda _r: self._typed('cover'))
        rows.append(self.email_row)
        self.cover_row = Adw.ActionRow(title=_('Photo'))
        self.cover_clear = Gtk.Button(
            icon_name='edit-clear-symbolic', valign=Gtk.Align.CENTER,
            css_classes=['flat'],
            tooltip_text=_('The first of the chosen photos'))
        self.cover_clear.connect('clicked', lambda _b: self._set_cover(''))
        choose = Gtk.Button(icon_name='folder-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Choose a photo'))
        choose.connect('clicked', lambda _b: self._choose_cover())
        self.cover_row.add_suffix(self.cover_clear)
        self.cover_row.add_suffix(choose)
        rows.append(self.cover_row)
        rows.append(self._switch('month', pitch.COVER,
                                 _('Month on the cover'),
                                 _('Never the days nor the places')))
        group.add(rows)
        return group

    def _text_group(self, project) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Text'))
        self.summary = project.summary.strip()
        self.whose = None
        self.chapter = Gtk.DropDown(
            model=Gtk.StringList.new([title or _('Untitled chapter')
                                      for title in self.titles]),
            tooltip_text=_('The chapter this text is about'),
            margin_bottom=6)
        self.chapter.connect('notify::selected', self._on_chapter)
        if self.titles:
            self.whose = self._choices(
                'text', {PROJECT: pitch.TEXT, CHAPTERS: pitch.CHAPTER},
                ((PROJECT, _('One text'),
                  _('For the whole project, before the photos')),
                 (CHAPTERS, _('One per chapter'),
                  _('With its title, before the photos of the chapter'))
                 if self.whole else
                 (CHAPTERS, _('Text of the chapter'),
                  _('With its title, before the photos'))))
            self.whose.set_margin_bottom(12)
            group.add(self.whose)
        self.view = RichTextView(top_margin=10, bottom_margin=10,
                                 left_margin=12, right_margin=12,
                                 vexpand=True)
        self.view.connect('edited', lambda _v: self._wrote())
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        css_classes=['card'], overflow=Gtk.Overflow.HIDDEN)
        frame.append(Gtk.ScrolledWindow(
            child=self.view, min_content_height=200,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        bar = FormatBar(self.view, margin_bottom=6)
        bar.set_spacing(4)      # the column is narrow
        bar.add_css_class('pitch-format')
        group.add(self.chapter)
        group.add(bar)
        group.add(frame)
        self._show_text()
        return group

    def _quotes_group(self) -> Adw.PreferencesGroup:
        """The sentences pinned on the wall. Someone who asked for
        anonymity signs otherwise, or stays out."""
        group = Adw.PreferencesGroup(title=_('Quotes'), description=_(
            'The slips of paper are your own notes: they never leave the '
            'wall.'))
        self.quotes_row = self._switch(
            'quotes', pitch.QUOTE, _('Quotes of the wall'), '')
        group.add(self.quotes_row)
        names = self.card.window.media.people_names()
        signs = self.card.signs()
        self.sign_rows: dict[int, Adw.EntryRow] = {}
        for person in dict.fromkeys(one.secret for one in self.said
                                    if one.secret):
            row = Adw.EntryRow(title=_(
                # Translators: %s is someone who asked for anonymity.
                '%s asked for anonymity: sign as…') % GLib
                .markup_escape_text(names.get(person, '?')))
            row.set_text(signs.get(str(person), ''))
            row.connect('changed', self._signed, person)
            self.sign_rows[person] = row
            group.add(row)
        self._count_quotes()
        return group

    def _signed(self, row: Adw.EntryRow, person: int) -> None:
        self.card.set_sign(person, row.get_text().strip())
        self._count_quotes()
        self.bar.changed()
        self.preview.ask(pitch.QUOTE, 500)

    def _count_quotes(self) -> None:
        ready = len(self.card.pitch_quotes(self.said))
        text = ngettext('%d quote, where it is pinned',
                        '%d quotes, where they are pinned', ready) % ready
        named = sum(one.named for one in self.said)
        unsigned = len(self.said) - ready - named
        if unsigned:
            text += ' · ' + ngettext('%d left out until it is signed',
                                     '%d left out until they are signed',
                                     unsigned) % unsigned
        if named:
            text += ' · ' + ngettext(
                '%d left out: it names someone who asked for anonymity',
                '%d left out: they name someone who asked for anonymity',
                named) % named
        self.quotes_row.set_subtitle(text)

    def _photos_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Captions'))
        self.captions = self._choices(
            'captions', {UNDER: pitch.PHOTOS, PAGE: pitch.CAPTIONS},
            ((UNDER, _('With the photos'),
              _('Each photo is read with its caption')),
             (PAGE, _('On a page at the end'),
              _('Larger photos, only numbered'))))
        group.add(self.captions)
        return group

    def _extra_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Extra pages'))
        sheet = self._switch('sheet', pitch.SHEET, _('Contact sheet'),
                             _('Every photo, small and numbered, at the '
                               'end'))
        # A map of where the photos were taken, before them: drawn from
        # data downloaded once into the folder of the AI models.
        here = locator_map.available(self.card.app.transcriber.models_folder)
        located = any(p.position for p in self.photos)
        place = self._switch(
            'map', pitch.MAP, _('Map'),
            _('Download the map data first, in Preferences › AI models')
            if not here else
            _('Where the photos were taken, numbered, before them')
            if located else _('None of the photos has a position'))
        if not here:
            place.set_active(False)
        place.set_sensitive(here and located)
        self.small = []
        for row, name in ((sheet, 'sheet'), (place, 'map')):
            picture = Pictogram(name, size=44, margin_top=6,
                                margin_bottom=6)
            self.small.append(picture)
            row.add_prefix(picture)
            group.add(row)
        return group

    def _switch(self, key: str, about: str, title: str,
                subtitle: str) -> Adw.SwitchRow:
        row = Adw.SwitchRow(title=title, subtitle=subtitle,
                            active=bool(self.layout[key]))

        def switched(row: Adw.SwitchRow, _param) -> None:
            self.layout[key] = row.get_active()
            self.bar.changed()
            self.card.set_pitch_layout(self.layout)
            self.preview.ask(about)
        row.connect('notify::active', switched)
        return row

    def _turn(self) -> None:
        """The pictograms follow the direction of the pages."""
        landscape = self.layout['page'] == LANDSCAPE
        for choices in (self.cover, self.captions, self.whose):
            if choices is not None:
                choices.turn(landscape)
        for picture in self.small:
            picture.turn(landscape)
        self.cover.notes[HALF].set_label(
            _('The photo on the left, the title on the right') if landscape
            else _('The title under the photo, and the text if it is '
                   'short'))

    # -- the photo of the cover ---------------------------------------------

    def _show_cover(self) -> None:
        path = self.layout['cover_file']
        here = bool(path) and Path(path).is_file()
        self.cover_row.set_subtitle(GLib.markup_escape_text(
            Path(path).name if here
            else _('The first of the chosen photos')))
        self.cover_clear.set_visible(bool(path))

    def _set_cover(self, path: str) -> None:
        self.layout['cover_file'] = path
        self.card.set_pitch_layout(self.layout)
        self._show_cover()
        self.bar.changed()
        self.preview.ask(pitch.COVER)

    def _choose_cover(self) -> None:
        images = Gtk.FileFilter(name=_('Images'))
        images.add_mime_type('image/jpeg')
        images.add_mime_type('image/png')
        images.add_mime_type('image/tiff')
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(images)
        dialog = Gtk.FileDialog(title=_('Cover photo'), filters=filters)
        current = self.layout['cover_file']
        if current and Path(current).parent.is_dir():
            dialog.set_initial_folder(
                Gio.File.new_for_path(str(Path(current).parent)))

        def chosen(source, result) -> None:
            try:
                self._set_cover(source.open_finish(result).get_path())
            except GLib.Error:
                return
        dialog.open(self.get_root(), None, chosen)

    # -- the title and the text ---------------------------------------------

    @property
    def by_chapter(self) -> bool:
        """A text for each chapter, not one for the project."""
        return bool(self.titles) and self.layout['text'] == CHAPTERS

    def _show_text(self) -> None:
        """The text chosen: the project's, or that of a chapter."""
        self.chapter.set_visible(self.by_chapter and len(self.titles) > 1)
        self.view.set_blocks(load_blocks(
            self.texts[self.part] if self.by_chapter else self.summary,
            MARKDOWN))

    def _on_chapter(self, _menu, _param) -> None:
        part = self.chapter.get_selected()
        if part < len(self.texts) and part != self.part:
            self.part = part
            self._show_text()
            self.preview.ask(pitch.CHAPTER, number=part + 1)

    def _wrote(self) -> None:
        text = to_markdown(self.view.get_blocks()).strip()
        if self.by_chapter:
            self.texts[self.part] = text
        else:
            self.summary = text
        self._typed()

    def _pitch(self) -> pitch.Pitch:
        """The PDF as it is now in the dialog."""
        return self.card.make_pitch(
            self.photos, self.title_row.get_text(),
            '' if self.by_chapter else self.summary,
            self.email_row.get_text(), self.layout,
            list(zip(self.titles, self.texts)) if self.by_chapter else [],
            self.card.pitch_quotes(self.said) if self.said
            and self.layout['quotes'] else [])

    def content(self) -> pitch.Pitch:
        """The PDF to write, with the photos as they are now."""
        self.photos = self.card.pitch_photos(self.story, self.places,
                                             self.chapters)
        return self._pitch()

    def _typed(self, about: str = '') -> None:
        """Save, and draw the pages again, a moment after typing stops."""
        self.bar.changed()
        self.preview.ask(about, 500)
        if self._pending:
            GLib.source_remove(self._pending)
        self._pending = GLib.timeout_add(800, self._save_now)

    def _save_now(self) -> bool:
        self._pending = 0
        self._save()
        return GLib.SOURCE_REMOVE

    def _save(self) -> None:
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = 0
        db, project = self.card.db, self.card.project
        db.set_setting('pitch_email', self.email_row.get_text().strip())
        title = self.title_row.get_text().strip()
        title = '' if title == project.title else title
        text = self.summary
        if (title, text) != (project.pitch_title, project.summary):
            db.set_pitch(project.id, title, text)
            project.pitch_title, project.summary = title, text
        if self.keep is not None:
            self.keep(self.texts)

    def _on_closed(self, _dialog) -> None:
        self.preview.close()
        self._save()

    # -- the file -----------------------------------------------------------

    def _create(self) -> None:
        self._save()
        self.card.pitch(self.title_row.get_text(), self)

    def making(self) -> None:
        self.bar.start()

    def progress(self, fraction: float) -> None:
        self.bar.progress.set_fraction(fraction)

    def made(self, target: Path, pages: int, error: str) -> bool:
        """Show the file made; False when the dialog was closed."""
        if self.preview.closed:
            return False
        self.bar.done(target, pages, error)
        return True
