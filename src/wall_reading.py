# wall_reading.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The story of a wall read from its first photo to the last, as someone
who discovers it: one photo at a time (two of a pair), as large as the
screen allows.

    → Space   the next one        ←    the one before
    M         off the wall        Esc  back to the wall

Captions are those of the photos that leave Carnet: someone who asked for
anonymity is not named.
"""

from __future__ import annotations

from gettext import gettext as _

from gi.repository import Gdk, Gtk, Pango

from . import wall
from .richtext import MARKDOWN, to_plain
from .wall import Piece, Step
from .widgets import clear_box, veil, veil_mark

THUMB = 50                      # px, of the strip


def _wrapped(text: str, css: str, **props) -> Gtk.Label:
    return Gtk.Label(label=text, wrap=True, css_classes=[css],
                     wrap_mode=Pango.WrapMode.WORD_CHAR, **props)


class Reading(Gtk.Box):
    """`window`: the wall, which knows the photos; `take_off(pieces)`
    removes photos from it, `left()` is called when one goes back."""

    def __init__(self, window, take_off, left):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                         css_classes=['loupe', 'wall-reading'],
                         visible=False)
        self.window = window
        self._take_off, self._left = take_off, left
        self.steps: list[Step] = []
        self.place = 0
        self._pictures: dict[str, Gtk.Picture] = {}
        self._captions: dict[str, str] = {}
        head = Gtk.Box(spacing=12, margin_start=6, margin_end=6)
        self.title = Gtk.Label(xalign=0, hexpand=True,
                               ellipsize=Pango.EllipsizeMode.END,
                               css_classes=['wall-chapter'])
        head.append(self.title)
        self.count = Gtk.Label(css_classes=['wall-count'])
        head.append(self.count)
        leave = Gtk.Button(icon_name='window-close-symbolic',
                           css_classes=['flat'],
                           tooltip_text=_('Back to the wall (Esc)'))
        leave.connect('clicked', lambda _b: left())
        head.append(leave)
        self.append(head)
        self.page = Gtk.Box(spacing=36, vexpand=True, homogeneous=False,
                            margin_start=24, margin_end=24)
        self.append(self.page)
        foot = Gtk.Box(spacing=12, margin_start=6, margin_end=6)
        self.strip = Gtk.Box(spacing=6)
        self.scroll = Gtk.ScrolledWindow(
            child=self.strip, hexpand=True,
            vscrollbar_policy=Gtk.PolicyType.NEVER)
        foot.append(self.scroll)
        self.off = Gtk.Button(
            label=_('Take off the wall'), focus_on_click=False,
            valign=Gtk.Align.CENTER,
            tooltip_text=_('It goes back below the wall (M)'))
        self.off.connect('clicked', lambda _b: self.take_off())
        foot.append(self.off)
        self.back = Gtk.Button(icon_name='go-previous-symbolic',
                               focus_on_click=False,
                               valign=Gtk.Align.CENTER,
                               tooltip_text=_('The one before (←)'))
        self.back.connect('clicked', lambda _b: self.turn(-1))
        foot.append(self.back)
        self.next = Gtk.Button(icon_name='go-next-symbolic',
                               valign=Gtk.Align.CENTER,
                               css_classes=['suggested-action'],
                               tooltip_text=_('The next one (→)'))
        self.next.connect('clicked', lambda _b: self.turn(1))
        foot.append(self.next)
        self.append(foot)

    # -- going through it -------------------------------------------------

    def start(self, piece: Piece | None = None) -> bool:
        """From a print of the wall, or from the beginning; False when
        there is nothing to read."""
        if not self._read():
            return False
        self.set_visible(True)
        self.show_step(next((i for i, step in enumerate(self.steps)
                             if any(p is piece for p in step.prints)), 0))
        return True

    def again(self) -> None:
        """The wall changed meanwhile: a photo that came back is shown,
        else what is now at the same place."""
        known = {p.media for step in self.steps for p in step.prints}
        if not self._read():
            self._left()
            return
        self.show_step(next(
            (i for i, step in enumerate(self.steps)
             if any(p.media not in known for p in step.prints)),
            min(self.place, len(self.steps) - 1)))

    def take_off(self) -> None:
        """What is shown leaves the wall, and the next one comes."""
        if self.steps[self.place].prints:
            self._take_off(self.steps[self.place].prints)
            self.again()

    def _read(self) -> bool:
        window = self.window
        items = window._items()
        self.steps = []
        for step in wall.steps(window.chapters):
            step.prints = [p for p in step.prints if p.media in items]
            if step.text or step.prints:
                self.steps.append(step)
        if not self.steps:
            return False
        self._captions = window._exports.captions(
            wall.photos(window.chapters))
        self._fill_strip(items)
        return True

    def stop(self) -> None:
        self.set_visible(False)
        self._pictures = {}
        clear_box(self.page)
        clear_box(self.strip)

    def turn(self, step: int) -> None:
        if 0 <= self.place + step < len(self.steps):
            self.show_step(self.place + step)

    def show_step(self, place: int) -> None:
        self.place = place
        step = self.steps[place]
        chapter = self.window.chapters[step.chapter]
        self.title.set_label(chapter.title or _('Untitled chapter'))
        # Translators: where one is in the story, such as "4 of 12".
        self.count.set_label(_('%(place)d of %(count)d') % {
            'place': place + 1, 'count': len(self.steps)})
        self.back.set_sensitive(place > 0)
        self.next.set_sensitive(place + 1 < len(self.steps))
        self.off.set_sensitive(bool(step.prints))
        clear_box(self.page)
        self._pictures = {}
        if step.text:
            self.page.append(self._text(chapter.title, step.text))
        for piece in step.prints:
            self.page.append(self._print(piece))
        self._want()
        for index, thumb in enumerate(self._thumbs):
            if index == place:
                thumb.add_css_class('now')
            else:
                thumb.remove_css_class('now')
        # The strip follows, the photo shown near its middle.
        adjustment = self.scroll.get_hadjustment()
        found, box = self._thumbs[place].compute_bounds(self.strip)
        if found:
            adjustment.set_value(box.get_x() + box.get_width() / 2
                                 - self.scroll.get_width() / 2)

    # -- what is shown ----------------------------------------------------

    def _print(self, piece: Piece) -> Gtk.Widget:
        window = self.window
        item = window._items()[piece.media]
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                              vexpand=True, hexpand=True,
                              paintable=window._full.get(
                                  window._key(piece.media))
                              or window._texture(item))
        self._pictures[window._key(piece.media)] = picture
        hidden = item.media.veiled and not window._unveiled
        veil(picture, hidden)
        mark = veil_mark()
        mark.set_visible(hidden)
        shown = Gtk.Overlay(child=picture, overflow=Gtk.Overflow.HIDDEN)
        shown.add_overlay(mark)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(shown)
        box.append(_wrapped(self._captions.get(piece.media, ''),
                            'loupe-info', justify=Gtk.Justification.CENTER,
                            lines=3, ellipsize=Pango.EllipsizeMode.END))
        return box

    @staticmethod
    def _text(title: str, text: str) -> Gtk.Widget:
        """The text that opens a chapter."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER,
                      hexpand=True, margin_top=24, margin_bottom=24)
        box.append(_wrapped(title, 'title-1', xalign=0))
        box.append(_wrapped(to_plain(text, MARKDOWN), 'wall-opening',
                            xalign=0, max_width_chars=64))
        return Gtk.ScrolledWindow(child=box, hexpand=True, vexpand=True,
                                  hscrollbar_policy=Gtk.PolicyType.NEVER)

    def _fill_strip(self, items: dict) -> None:
        clear_box(self.strip)
        self._thumbs = []
        for index, step in enumerate(self.steps):
            if step.prints:
                item = items[step.prints[0].media]
                face = Gtk.Picture(content_fit=Gtk.ContentFit.COVER,
                                   can_shrink=True,
                                   paintable=self.window._texture(item))
                veil(face, item.media.veiled and not self.window._unveiled)
            else:
                face = Gtk.Label(label='¶')
            face.set_size_request(THUMB, THUMB)
            thumb = Gtk.Button(child=face, overflow=Gtk.Overflow.HIDDEN,
                               css_classes=['flat', 'wall-thumb'],
                               focus_on_click=False,
                               valign=Gtk.Align.CENTER)
            thumb.connect('clicked',
                          lambda _b, i=index: self.show_step(i))
            self._thumbs.append(thumb)
            self.strip.append(thumb)

    # -- the photos, in full ----------------------------------------------

    def _want(self) -> None:
        """Those shown, then the next and the previous."""
        near = [self.steps[i] for i in (self.place, self.place + 1,
                                        self.place - 1)
                if 0 <= i < len(self.steps)]
        self.window._want_full([p.media for step in near
                                for p in step.prints])

    def ready(self, key: str) -> None:
        picture = self._pictures.get(key)
        if picture is not None:
            picture.set_paintable(self.window._full.get(key))

    # -- the keyboard -----------------------------------------------------

    def on_key(self, keyval: int) -> bool:
        """What its keys do; Escape is the window's."""
        if keyval in (Gdk.KEY_Right, Gdk.KEY_space, Gdk.KEY_Page_Down):
            self.turn(1)
        elif keyval in (Gdk.KEY_Left, Gdk.KEY_Page_Up):
            self.turn(-1)
        elif keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self.take_off()
        else:
            return False
        return True
