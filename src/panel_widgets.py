# panel_widgets.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The pieces of the panel of Media (see `media_panel`): where a caption
is written, the stars and colours, a list of names, and the tabs."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from gettext import gettext as _

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from .db import AUDIO, LABELS, REJECTED
from .lighttable import label_name
from .media import expand_codes
from .textutils import fold
from .tokenentry import TokenEntryRow
from .widgets import veil, wrap_box


def small_picture(item, width: int, height: int,
                  whole: bool = True) -> Gtk.Widget:
    """The thumbnail of a media (a `MediaItem`) in a row, whole;
    without `whole`, cut to its room."""
    frame = Gtk.Overlay(overflow=Gtk.Overflow.HIDDEN,
                        valign=Gtk.Align.CENTER, width_request=width,
                        height_request=height, css_classes=['media-thumb'])
    if item.media.kind == AUDIO:
        frame.set_child(Gtk.Image(icon_name='audio-x-generic-symbolic',
                                  css_classes=['dim-label']))
        return frame
    picture = Gtk.Picture(
        content_fit=Gtk.ContentFit.CONTAIN if whole
        else Gtk.ContentFit.COVER, can_shrink=True)
    item.bind_property('texture', picture, 'paintable',
                       GObject.BindingFlags.SYNC_CREATE)
    veil(picture, item.media.veiled)
    # Of the size asked for, whatever that of the picture.
    frame.set_child(Gtk.Box())
    frame.add_overlay(picture)
    return frame


class Preview(Gtk.Picture):
    """A photo or a video over the whole width, never higher than one
    taken in 4:3, the camera held level: an upright one is between bars
    rather than twice as high."""

    __gtype_name__ = 'CarnetPreview'
    HIGHEST = 3 / 4             # of the width

    def __init__(self, **properties):
        super().__init__(css_classes=['media-preview'], **properties)
        self.connect('notify::paintable', lambda *_a: self._show_bars())
        self._show_bars()

    def _show_bars(self) -> None:
        if self.has_bars():
            self.add_css_class('letterbox')
        else:
            self.remove_css_class('letterbox')

    def _ratio(self) -> float:
        """Its height for its width (that of a photo when not known)."""
        shown = self.get_paintable()
        width = shown.get_intrinsic_width() if shown is not None else 0
        height = shown.get_intrinsic_height() if shown is not None else 0
        return height / width if width > 0 and height > 0 else 2 / 3

    def has_bars(self) -> bool:
        return self._ratio() > self.HIGHEST + 0.01

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: Gtk.Orientation,
                   for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 0, 280, -1, -1
        width = for_size if for_size > 0 else 280
        height = round(width * min(self._ratio(), self.HIGHEST))
        return height, height, -1, -1


class WidthHandle(Gtk.Overlay):
    """The panel of a split view, whose edge is dragged to widen it. A
    double click gives its usual width back. Kept on this computer."""

    __gtype_name__ = 'CarnetWidthHandle'
    LEAST, USUAL, MOST = 300, 380, 700
    SETTING = 'media_panel_width'

    def __init__(self, db, split: Adw.OverlaySplitView, panel: Gtk.Widget):
        super().__init__(child=panel)
        self.db = db
        self.split = split
        self._width = 0             # while it is dragged
        self.edge = Gtk.Box(halign=Gtk.Align.START, width_request=8,
                            css_classes=['width-handle'],
                            tooltip_text=_('Drag to change the width'))
        self.edge.set_cursor_from_name('col-resize')
        self.add_overlay(self.edge)
        drag = Gtk.GestureDrag()
        drag.connect('drag-begin', self._on_begin)
        drag.connect('drag-update', self._on_update)
        drag.connect('drag-end', self._on_end)
        self.edge.add_controller(drag)
        click = Gtk.GestureClick()
        click.connect('pressed', lambda _g, presses, _x, _y:
                      self.reset() if presses == 2 else None)
        self.edge.add_controller(click)
        try:
            self.set_width(int(db.get_setting(self.SETTING) or 0))
        except ValueError:
            self.set_width(0)

    def set_width(self, width: int) -> None:
        """`width` pixels, less in a narrow window (0: the usual one)."""
        split = self.split
        split.set_sidebar_width_unit(Adw.LengthUnit.PX if width
                                     else Adw.LengthUnit.SP)
        split.set_min_sidebar_width(self.LEAST)
        split.set_max_sidebar_width(
            min(max(width, self.LEAST), self.MOST) if width else self.USUAL)
        split.set_sidebar_width_fraction(0.6 if width else 0.25)

    def reset(self) -> None:
        self._width = 0
        self.set_width(0)
        self.db.set_setting(self.SETTING, '')

    def _on_begin(self, _drag, _x: float, _y: float) -> None:
        self._width = 0

    def _on_update(self, drag: Gtk.GestureDrag, moved: float,
                   _y: float) -> None:
        # Both seen from the edge, which follows the pointer.
        if not self._width and abs(moved) < 3:
            return
        self._width = min(max(round(self.get_width() - moved), self.LEAST),
                          self.MOST)
        self.set_width(self._width)

    def _on_end(self, _drag, _x: float, _y: float) -> None:
        if self._width:
            self.db.set_setting(self.SETTING, str(self._width))


class CaptionEditor(Gtk.Box):
    """A caption being written, on as many lines as it takes, with what
    is delivered around it in grey. `next`: Ctrl+Enter was pressed.

    `plain`: a mere field, for what is not a photo.
    """

    __gtype_name__ = 'CarnetCaptionEditor'
    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
                    'done': (GObject.SignalFlags.RUN_FIRST, None, ()),
                    'next': (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, codes: dict[str, str], placeholder: str,
                 small: bool = False, plain: bool = False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         css_classes=['caption-editor'])
        if small:
            self.add_css_class('small')
        if plain:
            self.add_css_class('plain')
        self._plain = plain
        self._codes = codes         # =pm= becomes "Prime Minister"
        self._filling = False
        self._tidying = 0           # to be done once typing is over
        self.before = self._around()
        self.after = self._around()
        self.view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                 accepts_tab=False, hexpand=True)
        self.view.update_property([Gtk.AccessibleProperty.LABEL],
                                  [_('Caption')])
        self.buffer = self.view.get_buffer()
        self.buffer.connect('changed', self._on_changed)
        self.placeholder = Gtk.Label(
            label=placeholder, xalign=0, yalign=0, wrap=True,
            can_target=False, css_classes=['dim-label'])
        overlay = Gtk.Overlay(child=self.view)
        overlay.add_overlay(self.placeholder)
        overlay.set_measure_overlay(self.placeholder, True)
        self.line = Gtk.Box(spacing=6)
        self.line.append(overlay)
        for widget in (self.before, self.line, self.after):
            self.append(widget)
        self.bar = Gtk.Box(spacing=6, css_classes=['caption-bar'],
                           visible=False)
        self.append(self.bar)
        keys = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._on_key)
        self.view.add_controller(keys)
        # GTK knows how many lines the text takes once it has its width.
        self.view.connect('map', lambda view: view.add_tick_callback(
            self._measure_again))
        # A click anywhere on the card writes there.
        click = Gtk.GestureClick()
        click.connect('released', lambda *_a: self.write())
        self.after.add_controller(click)

    def _measure_again(self, view: Gtk.TextView, _clock) -> bool:
        if view.get_width() <= 1:
            return True
        view.queue_resize()
        return False

    @staticmethod
    def _around() -> Gtk.Label:
        return Gtk.Label(xalign=0, wrap=True, visible=False,
                         wrap_mode=Pango.WrapMode.WORD_CHAR,
                         css_classes=['dim-label', 'delivered'],
                         tooltip_text=_('Added when it is delivered '
                                        '(Preferences › Metadata)'))

    def add_action(self, label: str, icon: str,
                   action: Callable[[Gtk.Button], None]) -> Gtk.Button:
        """A button under the caption (at the end of a plain field, if
        it has an icon)."""
        if self._plain and icon:
            button = Gtk.Button(icon_name=icon, valign=Gtk.Align.CENTER,
                                tooltip_text=label,
                                css_classes=['flat', 'circular'])
            button.connect('clicked', action)
            self.line.append(button)
            return button
        content = Adw.ButtonContent(label=label, icon_name=icon) \
            if icon else Gtk.Label(label=label,
                                   ellipsize=Pango.EllipsizeMode.END)
        button = Gtk.Button(child=content, css_classes=['flat', 'accent'])
        button.connect('clicked', action)
        self.bar.append(button)
        self.bar.set_visible(True)
        return button

    def _typed(self) -> str:
        return self.buffer.get_text(*self.buffer.get_bounds(), False)

    def get_text(self) -> str:
        """The caption as it is kept."""
        return self._tidy(self._typed())

    def set_text(self, text: str) -> None:
        """Another caption, not to be undone into the former one."""
        self.buffer.begin_irreversible_action()
        self.buffer.set_text(self._tidy(text))
        self.buffer.end_irreversible_action()

    def insert(self, text: str) -> None:
        """Put words where the cursor is, spaced from their neighbours."""
        at = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        whole, offset = self._typed(), at.get_offset()
        if offset and not whole[offset - 1].isspace():
            text = f' {text}'
        if offset < len(whole) and (whole[offset].isalnum()):
            text = f'{text} '
        self.buffer.insert_at_cursor(text)
        self.write()

    def show_around(self, before: str, after: str) -> None:
        for label, text in ((self.before, before), (self.after, after)):
            label.set_label(text)
            label.set_visible(bool(text))

    def write(self) -> bool:
        """Ready to be typed in."""
        self.view.grab_focus()
        return False

    def _tidy(self, text: str) -> str:
        """One paragraph (what is pasted is joined), the shortcuts
        replaced."""
        return expand_codes(' '.join(text.splitlines()), self._codes)

    def _on_changed(self, _buffer) -> None:
        text = self._typed()
        self.placeholder.set_visible(not text)
        if self._filling:
            return
        if self._tidy(text) != text and not self._tidying:
            # Once GTK is done with what is being typed or pasted.
            self._tidying = GLib.idle_add(self._tidy_up)
        self.emit('changed')

    def _tidy_up(self) -> bool:
        self._tidying = 0
        text = self._typed()
        wanted = self._tidy(text)
        if wanted != text:
            left = len(text) - self.buffer.props.cursor_position
            self._filling = True
            self.buffer.set_text(wanted)
            self.buffer.place_cursor(self.buffer.get_iter_at_offset(
                max(0, len(wanted) - left)))
            self._filling = False
        return GLib.SOURCE_REMOVE

    def _on_key(self, _keys, keyval, _code, state) -> bool:
        if keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        self.emit('next' if state & Gdk.ModifierType.CONTROL_MASK
                  else 'done')
        return True


class SortingRow(Gtk.Box):
    """Reject, the stars and the colour labels, a click each. A second click on
    the same one takes it away. `chosen(name, value)`: 'rating' or
    'label'."""

    __gtype_name__ = 'CarnetSortingRow'

    def __init__(self, chosen: Callable[[str, object], None]):
        super().__init__(css_classes=['sorting-row'])
        self._chosen = chosen
        self.rating, self.label = 0, ''
        self.reject = Gtk.Button(icon_name='window-close-symbolic',
                                 css_classes=['flat', 'star', 'reject'],
                                 valign=Gtk.Align.CENTER,
                                 tooltip_text=_('Reject'))
        self.reject.connect('clicked', lambda _b: self._choose(
            'rating', 0 if self.rating == REJECTED else REJECTED))
        self.append(self.reject)
        self.stars = []
        for number in range(1, 6):
            button = Gtk.Button(icon_name='non-starred-symbolic',
                                css_classes=['flat', 'star'],
                                valign=Gtk.Align.CENTER,
                                tooltip_text=str(number))
            button.connect('clicked', lambda _b, n=number: self._choose(
                'rating', 0 if n == self.rating else n))
            self.append(button)
            self.stars.append(button)
        self.said = Gtk.Label(xalign=0, hexpand=True, margin_start=6,
                              ellipsize=Pango.EllipsizeMode.END,
                              css_classes=['dim-label', 'caption'])
        self.append(self.said)
        self.dots = {}
        for name in LABELS:
            button = Gtk.Button(child=Gtk.Box(css_classes=[
                'label-dot', 'label-band', f'band-{name}'],
                halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER),
                css_classes=['flat', 'dot'], valign=Gtk.Align.CENTER,
                tooltip_text=label_name(name))
            button.connect('clicked', lambda _b, n=name: self._choose(
                'label', '' if n == self.label else n))
            self.append(button)
            self.dots[name] = button

    def show_sorting(self, rating: int, label: str, said: str = '') -> None:
        self.rating, self.label = rating, label
        for number, button in enumerate(self.stars, start=1):
            on = number <= rating
            button.set_icon_name('starred-symbolic' if on
                                 else 'non-starred-symbolic')
            (button.add_css_class if on else button.remove_css_class)('on')
        (self.reject.add_css_class if rating == REJECTED
         else self.reject.remove_css_class)('on')
        for name, button in self.dots.items():
            (button.add_css_class if name == label
             else button.remove_css_class)('chosen')
        self.reject.set_tooltip_text(_('Rejected') if rating == REJECTED
                                     else _('Reject'))
        self.said.set_label(said)

    def _choose(self, name: str, value) -> None:
        self.show_sorting(**{'rating': self.rating, 'label': self.label,
                             name: value})
        self._chosen(name, value)


class NamesField(Gtk.ListBox):
    """Names (tags, people): one is added when it is finished, by a comma,
    Enter or leaving the field, never while it is typed. They are shown
    as tags, or as rows made by `row(name)`.

    With `total`, names of several media: `counts` says how many have
    each; a click gives it to all, or takes it from all. `changed(name,
    added)` is called for each.
    """

    __gtype_name__ = 'CarnetNamesField'

    def __init__(self, title: str, suggestions: Iterable,
                 changed: Callable[[str, bool], None],
                 row: Callable[[str], Adw.ActionRow] | None = None,
                 total: int = 0):
        super().__init__(selection_mode=Gtk.SelectionMode.NONE,
                         css_classes=['boxed-list'])
        self._changed, self._row, self._total = changed, row, total
        self.names: list[str] = []
        self.counts: dict[str, int] = {}
        self._rows: list[Gtk.Widget] = []
        self.entry = TokenEntryRow(title, suggestions)
        self.entry.connect('changed', self._on_typed)
        self.entry.connect('entry-activated', lambda _e: self.finish())
        leave = Gtk.EventControllerFocus()
        leave.connect('leave', lambda _c: self.finish())
        self.entry.add_controller(leave)
        self.append(self.entry)

    def set_names(self, names: Iterable[str],
                  counts: dict[str, int] | None = None) -> None:
        self.names, self.counts = list(names), counts or {}
        self._draw()

    def _draw(self) -> None:
        for widget in self._rows:
            self.remove(widget)
        self._rows = []
        if self._row is not None:
            for place, name in enumerate(self.names):
                row = self._row(name)
                remove = Gtk.Button(icon_name='window-close-symbolic',
                                    valign=Gtk.Align.CENTER,
                                    css_classes=['flat', 'circular'],
                                    tooltip_text=_('Remove'))
                remove.connect('clicked', lambda _b, n=name: self.drop(n))
                row.add_suffix(remove)
                self.insert(row, place)
                self._rows.append(row)
        elif self.names:
            wrap = wrap_box(6, 6, margin_top=10, margin_bottom=10,
                            margin_start=12, margin_end=12)
            for name in self.names:
                wrap.append(self._chip(name))
            row = Adw.PreferencesRow(child=wrap, activatable=False)
            self.insert(row, 0)
            self._rows.append(row)

    def _chip(self, name: str) -> Gtk.Button:
        box = Gtk.Box(spacing=5)
        box.append(Gtk.Label(label=name, max_width_chars=24,
                             ellipsize=Pango.EllipsizeMode.END))
        chip = Gtk.Button(child=box, css_classes=['name-chip'])
        if self._total:
            count = self.counts.get(name, 0)
            every = count >= self._total
            box.append(Gtk.Label(label=f'{count}/{self._total}',
                                 css_classes=['numeric', 'dim-label',
                                              'caption']))
            if every:
                chip.add_css_class('every')
            chip.set_tooltip_text(_('Take it from all') if every
                                  else _('Give it to all'))
            chip.connect('clicked', lambda _b: self._changed(name,
                                                             not every))
        else:
            box.append(Gtk.Image(icon_name='window-close-symbolic',
                                 pixel_size=12))
            chip.set_tooltip_text(_('Remove'))
            chip.connect('clicked', lambda _b: self.drop(name))
        return chip

    def add(self, name: str) -> None:
        if self._total:
            self._changed(name, True)
        elif fold(name) not in {fold(n) for n in self.names}:
            self.names.append(name)
            self._draw()
            self._changed(name, True)

    def drop(self, name: str) -> None:
        if name in self.names:
            self.names.remove(name)
            self._draw()
            self._changed(name, False)

    def _on_typed(self, entry) -> None:
        done, comma, rest = entry.get_text().rpartition(',')
        if comma:
            entry.set_text(rest.lstrip())
            entry.set_position(-1)
            self._add_all(done)

    def finish(self) -> None:
        """What is typed is a whole name."""
        text = self.entry.get_text()
        if text.strip():
            self.entry.set_text('')
            self._add_all(text)

    def _add_all(self, text: str) -> None:
        for part in text.split(','):
            if part.strip():
                self.add(part.strip())


class Tabs(Gtk.Box):
    """One subject at a time under an icon each; a dot says which one
    needs a look. `opened(name)`: chosen by the user."""

    __gtype_name__ = 'CarnetPanelTabs'

    def __init__(self, opened: Callable[[str], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._opened = opened
        self._buttons: dict[str, Gtk.ToggleButton] = {}
        self._dots: dict[str, Gtk.Widget] = {}
        self.bar = Gtk.Box(spacing=4, homogeneous=True,
                           css_classes=['panel-tabs'])
        self.stack = Gtk.Stack(vhomogeneous=False)
        self.append(self.bar)
        self.append(self.stack)

    def add(self, name: str, title: str, icon: str,
            child: Gtk.Widget) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.append(Gtk.Image(icon_name=icon))
        box.append(Gtk.Label(label=title, css_classes=['tab-title'],
                             ellipsize=Pango.EllipsizeMode.END))
        dot = Gtk.Box(halign=Gtk.Align.END, valign=Gtk.Align.START,
                      visible=False, css_classes=['tab-dot'])
        overlay = Gtk.Overlay(child=box)
        overlay.add_overlay(dot)
        button = Gtk.ToggleButton(child=overlay, tooltip_text=title,
                                  css_classes=['flat'])
        if self._buttons:
            button.set_group(next(iter(self._buttons.values())))
        button.connect('toggled', lambda b: b.get_active() and
                       self._show(name))
        self._buttons[name], self._dots[name] = button, dot
        self.bar.append(button)
        self.stack.add_named(child, name)

    def _show(self, name: str) -> None:
        self.stack.set_visible_child_name(name)
        self._opened(name)

    def select(self, name: str) -> None:
        """Open a tab, the first one if there is no such tab here."""
        if name not in self._buttons:
            name = next(iter(self._buttons))
        opened, self._opened = self._opened, lambda _n: None
        self._buttons[name].set_active(True)
        self._opened = opened

    def set_dot(self, name: str, on: bool) -> None:
        if name in self._dots:
            self._dots[name].set_visible(on)
