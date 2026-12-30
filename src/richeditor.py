# richeditor.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A text view for rich notes: styles, headings, lists and check boxes.

Styles are text tags. Each line is a block (see `richtext`): headings and
quotes are tags over the line; list items start with a marker ('• ',
'1. ', '☐ ' or '☑ '), real text carrying the `marker` tag, so the cursor
and the line wrapping treat it like the rest of the line.

Shortcuts: Ctrl+B, Ctrl+I, Ctrl+U, Ctrl+Shift+X (strikethrough),
Ctrl+Shift+H (highlight), Ctrl+\\ (clear styles). Typing '- ', '* ',
'1. ', '[] ', '# ' or '> ' at the start of a line starts a list, a
heading or a quote; Enter on an empty item ends the list.
"""

from __future__ import annotations

from collections.abc import Iterable
from gettext import gettext as _

from gi.repository import Gdk, GLib, GObject, Gtk, Pango

from .richtext import (BOLD, BULLET, CHECK, HEADING, HIGHLIGHT, ITALIC,
                       LIST_KINDS, NUMBER, PARAGRAPH, QUOTE, STRIKE, STYLES,
                       UNDERLINE, Block)

LINE_TAGS = ('heading', 'quote', 'list', 'done')
BULLET_MARK = '• '
CHECK_MARKS = {False: '☐ ', True: '☑ '}
SHORTCUTS = {'-': BULLET, '*': BULLET, '1.': NUMBER, '[]': CHECK,
             '#': HEADING, '##': HEADING, '>': QUOTE}
ACCENT = '#4c8a74'           # glaz, read on light and dark


def _marker_text(kind: str, number: int = 1, checked: bool = False) -> str:
    if kind == BULLET:
        return BULLET_MARK
    if kind == NUMBER:
        return f'{number}. '
    return CHECK_MARKS[checked]


def _kind_of_marker(text: str) -> tuple[str, bool] | None:
    """The list kind (and check state) of a marker, None if it is not one.
    """
    if text == BULLET_MARK:
        return BULLET, False
    for checked, mark in CHECK_MARKS.items():
        if text == mark:
            return CHECK, checked
    number, dot, space = text.partition('.')
    if number.isdigit() and dot and space == ' ':
        return NUMBER, False
    return None


class RichTextView(Gtk.TextView):
    """Edit a note as `richtext.Block`s.

    Signals: `edited` when the content changes (text or styles, never
    while `set_blocks` loads a note), `styles-changed` when the styles at
    the cursor change (to update a toolbar).
    """

    __gtype_name__ = 'CarnetRichTextView'
    __gsignals__ = {
        'edited': (GObject.SignalFlags.RUN_LAST, None, ()),
        'styles-changed': (GObject.SignalFlags.RUN_LAST, None, ()),
    }

    def __init__(self, **kwargs):
        super().__init__(wrap_mode=Gtk.WrapMode.WORD_CHAR, **kwargs)
        self.buffer = self.get_buffer()
        self._typing: set[str] = set()     # styles of the text being typed
        self._internal = 0                 # > 0 while changing it ourselves
        self._insert_kind = PARAGRAPH
        self._pending: tuple[Gtk.TextMark, str] | None = None
        self._normalize_source = 0
        self.line_widgets: dict[int, Gtk.Widget] = {}
        self._widget_places: dict[Gtk.Widget, tuple[int, int]] = {}
        self._place_source = 0
        self._create_tags()

        self.buffer.connect('insert-text', self._before_insert)
        self.buffer.connect_after('insert-text', self._after_insert)
        self.buffer.connect_after('delete-range', self._after_delete)
        self.buffer.connect('mark-set', self._on_mark_set)

        keys = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._on_key_pressed)
        self.add_controller(keys)

        click = Gtk.GestureClick(
            button=Gdk.BUTTON_PRIMARY,
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        click.connect('pressed', self._on_pressed)
        self.add_controller(click)

        shortcuts = Gtk.ShortcutController(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        for trigger, style in (('<Control>b', BOLD), ('<Control>i', ITALIC),
                               ('<Control>u', UNDERLINE),
                               ('<Control><Shift>x', STRIKE),
                               ('<Control><Shift>h', HIGHLIGHT)):
            shortcuts.add_shortcut(Gtk.Shortcut(
                trigger=Gtk.ShortcutTrigger.parse_string(trigger),
                action=Gtk.CallbackAction.new(self._shortcut, style)))
        shortcuts.add_shortcut(Gtk.Shortcut(
            trigger=Gtk.ShortcutTrigger.parse_string('<Control>backslash'),
            action=Gtk.CallbackAction.new(self._shortcut, None)))
        self.add_controller(shortcuts)

    def _create_tags(self) -> None:
        accent = Gdk.RGBA()
        accent.parse(ACCENT)
        dim = Gdk.RGBA(red=0.5, green=0.5, blue=0.5, alpha=1)
        add = self.buffer.create_tag
        add(BOLD, weight=Pango.Weight.BOLD)
        add(ITALIC, style=Pango.Style.ITALIC)
        add(UNDERLINE, underline=Pango.Underline.SINGLE)
        add(STRIKE, strikethrough=True)
        add(HIGHLIGHT, background_rgba=Gdk.RGBA(red=1, green=0.82,
                                                blue=0.1, alpha=0.45))
        add('heading', scale=1.4, weight=800, pixels_above_lines=12,
            pixels_below_lines=4)
        add('quote', style=Pango.Style.ITALIC, left_margin=24,
            foreground_rgba=dim)
        add('list', left_margin=30, indent=-22)
        add('done', strikethrough=True, foreground_rgba=dim)
        add('marker', foreground_rgba=accent, weight=Pango.Weight.BOLD)

    # -- loading and saving -----------------------------------------------

    def set_blocks(self, blocks: Iterable[Block]) -> None:
        """Show a note; this is not an edit and cannot be undone."""
        buffer = self.buffer
        if self._pending is not None:
            buffer.delete_mark(self._pending[0])
            self._pending = None
        self._internal += 1
        buffer.begin_irreversible_action()
        buffer.set_text('')
        number = 0
        for index, block in enumerate(blocks):
            end = buffer.get_end_iter()
            if index:
                buffer.insert(end, '\n')
            number = number + 1 if block.kind == NUMBER else 0
            if block.kind in LIST_KINDS:
                buffer.insert_with_tags_by_name(
                    buffer.get_end_iter(),
                    _marker_text(block.kind, number, block.checked),
                    'marker')
            line_start = buffer.get_end_iter().get_offset()
            for text, styles in block.runs:
                buffer.insert_with_tags_by_name(
                    buffer.get_end_iter(), text,
                    *[s for s in STYLES if s in styles])
            if block.kind in (HEADING, QUOTE):
                buffer.apply_tag_by_name(
                    'heading' if block.kind == HEADING else 'quote',
                    buffer.get_iter_at_offset(line_start),
                    buffer.get_end_iter())
            self._restyle_line(buffer.get_end_iter().get_line())
        buffer.end_irreversible_action()
        buffer.place_cursor(buffer.get_start_iter())
        self._internal -= 1
        self._update_typing()

    def get_blocks(self) -> list[Block]:
        """The note as blocks, one per line."""
        blocks = []
        for line in range(self.buffer.get_line_count()):
            kind, checked = self.line_kind(line)
            start = self._content_start(line)
            end = self._line_end(line)
            runs = []
            here = start.copy()
            while here.compare(end) < 0:
                step = here.copy()
                if not step.forward_to_tag_toggle(None) or \
                        step.compare(end) > 0:
                    step = end.copy()
                styles = frozenset(
                    tag.props.name for tag in here.get_tags()
                    if tag.props.name in STYLES)
                runs.append((self.buffer.get_text(here, step, False),
                             styles))
                here = step
            blocks.append(Block(kind, runs, checked))
        return blocks

    def replace_starts(self, lengths: dict[int, int], text: str,
                       style: str) -> None:
        """`text`, in this style, instead of the first characters of
        some lines ({line: how many}). Undone in one go, but GTK gives
        text back without its styles."""
        self.buffer.begin_user_action()
        self._internal += 1
        for line, length in lengths.items():
            start = self._line_start(line)
            end = start.copy()
            end.forward_chars(length)
            self.buffer.delete(start, end)
            self.buffer.insert_with_tags_by_name(self._line_start(line),
                                                 text, style)
        self._internal -= 1
        self.buffer.end_user_action()
        self._update_typing()
        self.emit('edited')

    # -- widgets after the lines -------------------------------------------

    def lines(self) -> list[str]:
        """The text of each line, its list marker included."""
        return [self.buffer.get_text(self._line_start(line),
                                     self._line_end(line), False)
                for line in range(self.buffer.get_line_count())]

    def set_line_widgets(self, widgets: dict[int, Gtk.Widget]) -> None:
        """Small widgets shown after the text of some lines, over the
        note: they are not part of it. Those not given any more are
        hidden (`spare_widgets`), to be given again: GTK does not let go
        of a widget shown over a text."""
        self.line_widgets = dict(widgets)
        shown = set(widgets.values())
        for widget in shown | set(self._widget_places):
            widget.set_visible(widget in shown)
        self._place_widgets()

    def spare_widgets(self) -> list[Gtk.Widget]:
        """The widgets hidden, to use before making others."""
        shown = set(self.line_widgets.values())
        return [w for w in self._widget_places if w not in shown]

    def _wanted_places(self) -> dict[Gtk.Widget, tuple[int, int]]:
        places = {}
        for line, widget in self.line_widgets.items():
            if line >= self.buffer.get_line_count():
                continue                # just deleted: soon taken away
            end = self.get_iter_location(self._line_end(line))
            _least, size = widget.get_preferred_size()
            x = end.x + 6
            if self.get_width():        # a full line: over its end
                x = max(0, min(x, self.get_width() - size.width))
            places[widget] = (x, end.y + (end.height - size.height) // 2)
        return places

    def _place_widgets(self) -> bool:
        self._place_source = 0
        for widget, place in self._wanted_places().items():
            if widget not in self._widget_places:
                self.add_overlay(widget, *place)
            elif self._widget_places[widget] != place:
                self.move_overlay(widget, *place)
            self._widget_places[widget] = place
        return GLib.SOURCE_REMOVE

    def do_snapshot_layer(self, layer: Gtk.TextViewLayer,
                          _snapshot: Gtk.Snapshot) -> None:
        """Drawn again (typing, another width): the widgets follow."""
        if layer != Gtk.TextViewLayer.BELOW_TEXT or not self.line_widgets \
                or self._place_source:
            return
        if any(self._widget_places.get(widget) != place
               for widget, place in self._wanted_places().items()):
            self._place_source = GLib.idle_add(self._place_widgets)

    # -- lines ------------------------------------------------------------

    def _line_start(self, line: int) -> Gtk.TextIter:
        return self.buffer.get_iter_at_line(line)[1]

    def _line_end(self, line: int) -> Gtk.TextIter:
        end = self._line_start(line)
        if not end.ends_line():
            end.forward_to_line_end()
        return end

    def _marker_end(self, line: int) -> Gtk.TextIter | None:
        """End of the line's list marker; None if it has none."""
        start = self._line_start(line)
        marker = self.buffer.get_tag_table().lookup('marker')
        if start.ends_line() or not start.has_tag(marker):
            return None
        end = start.copy()
        end.forward_to_tag_toggle(marker)
        line_end = self._line_end(line)
        return end if end.compare(line_end) <= 0 else line_end

    def _content_start(self, line: int) -> Gtk.TextIter:
        return self._marker_end(line) or self._line_start(line)

    def line_kind(self, line: int) -> tuple[str, bool]:
        """The block kind of a line, and whether its box is checked."""
        marker_end = self._marker_end(line)
        if marker_end is not None:
            text = self.buffer.get_text(self._line_start(line), marker_end,
                                        False)
            found = _kind_of_marker(text)
            if found is not None:
                return found
        start = self._line_start(line)
        table = self.buffer.get_tag_table()
        if not start.ends_line():
            if start.has_tag(table.lookup('heading')):
                return HEADING, False
            if start.has_tag(table.lookup('quote')):
                return QUOTE, False
        elif self._pending is not None:
            mark, kind = self._pending
            if self.buffer.get_iter_at_mark(mark).get_line() == line:
                return kind, False
        return PARAGRAPH, False

    def _restyle_line(self, line: int, kind: str | None = None) -> None:
        """Set the line tags of a line from its kind (or the given one)."""
        if kind is None:
            kind, checked = self.line_kind(line)
        else:
            checked = False
        start, end = self._line_start(line), self._line_end(line)
        for name in LINE_TAGS:
            self.buffer.remove_tag_by_name(name, start, end)
        if kind == HEADING:
            self.buffer.apply_tag_by_name('heading', start, end)
        elif kind == QUOTE:
            self.buffer.apply_tag_by_name('quote', start, end)
        elif kind in LIST_KINDS:
            self.buffer.apply_tag_by_name('list', start, end)
            if checked:
                self.buffer.apply_tag_by_name(
                    'done', self._content_start(line), end)

    def _selected_lines(self) -> range:
        start, end = self._selection()
        return range(start.get_line(), end.get_line() + 1)

    def _selection(self) -> tuple[Gtk.TextIter, Gtk.TextIter]:
        bounds = self.buffer.get_selection_bounds()
        if bounds:
            return bounds[0], bounds[1]
        cursor = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        return cursor, cursor.copy()

    def set_line_kind(self, line: int, kind: str,
                      checked: bool = False) -> None:
        """Turn a line into a paragraph, heading, quote or list item."""
        buffer = self.buffer
        self._internal += 1
        marker_end = self._marker_end(line)
        if marker_end is not None:
            buffer.delete(self._line_start(line), marker_end)
        start, end = self._line_start(line), self._line_end(line)
        buffer.remove_tag_by_name('heading', start, end)
        buffer.remove_tag_by_name('quote', start, end)
        self._pending = None
        if kind in LIST_KINDS:
            buffer.insert_with_tags_by_name(
                self._line_start(line), _marker_text(kind, 1, checked),
                'marker')
        elif kind in (HEADING, QUOTE):
            if start.ends_line():   # empty line: for the text to come
                self._pending = (buffer.create_mark(None, start, True),
                                 kind)
            else:
                buffer.apply_tag_by_name(
                    'heading' if kind == HEADING else 'quote', start, end)
        self._restyle_line(line)
        self._internal -= 1
        self._schedule_normalize()

    # -- user actions -----------------------------------------------------

    def style_active(self, style: str) -> bool:
        """Whether the selection (or the text being typed) has a style."""
        bounds = self.buffer.get_selection_bounds()
        if not bounds:
            return style in self._typing
        tag = self.buffer.get_tag_table().lookup(style)
        start, end = bounds
        here = start.copy()
        while here.compare(end) < 0:
            if not here.has_tag(tag) and not here.ends_line():
                return False
            here.forward_char()
        return True

    def toggle_style(self, style: str) -> None:
        """Add or remove a style on the selection or for what is typed."""
        bounds = self.buffer.get_selection_bounds()
        if not bounds:
            self._typing ^= {style}
        elif self.style_active(style):
            self.buffer.remove_tag_by_name(style, *bounds)
            self.emit('edited')
        else:
            self.buffer.apply_tag_by_name(style, *bounds)
            self.emit('edited')
        self.emit('styles-changed')

    def clear_styles(self) -> None:
        """Back to plain text: the selection, or else the cursor's line.

        Styles are removed, and the lines become paragraphs (no heading,
        quote or list).
        """
        bounds = self.buffer.get_selection_bounds()
        lines = self._selected_lines()
        self.buffer.begin_user_action()
        if bounds:
            start, end = bounds
        else:
            start = self._line_start(lines.start)
            end = self._line_end(lines.start)
        start_mark = self.buffer.create_mark(None, start, True)
        end_mark = self.buffer.create_mark(None, end, False)
        for line in lines:
            if self.line_kind(line)[0] != PARAGRAPH:
                self.set_line_kind(line, PARAGRAPH)
        start = self.buffer.get_iter_at_mark(start_mark)
        end = self.buffer.get_iter_at_mark(end_mark)
        for style in STYLES:
            self.buffer.remove_tag_by_name(style, start, end)
        self.buffer.delete_mark(start_mark)
        self.buffer.delete_mark(end_mark)
        self.buffer.end_user_action()
        self._typing.clear()
        self.emit('edited')
        self.emit('styles-changed')

    def block_kind(self) -> str:
        """The kind of the line holding the cursor."""
        return self.line_kind(self._selection()[0].get_line())[0]

    def toggle_block(self, kind: str) -> None:
        """Make the selected lines `kind`, or paragraphs if they are."""
        lines = self._selected_lines()
        all_kind = all(self.line_kind(line)[0] == kind for line in lines)
        self.buffer.begin_user_action()
        for line in lines:
            self.set_line_kind(line, PARAGRAPH if all_kind else kind)
        self.buffer.end_user_action()
        self.emit('edited')
        self.emit('styles-changed')

    def toggle_check(self, line: int) -> None:
        kind, checked = self.line_kind(line)
        if kind != CHECK:
            return
        self.buffer.begin_user_action()
        self._internal += 1
        self.buffer.delete(self._line_start(line), self._marker_end(line))
        self.buffer.insert_with_tags_by_name(
            self._line_start(line), CHECK_MARKS[not checked], 'marker')
        self._restyle_line(line)
        self._internal -= 1
        self.buffer.end_user_action()
        self.emit('edited')

    def _shortcut(self, _widget, _args, style: str | None) -> bool:
        if style is None:
            self.clear_styles()
        else:
            self.toggle_style(style)
        return True

    # -- typing -----------------------------------------------------------

    def _cursor(self) -> Gtk.TextIter:
        return self.buffer.get_iter_at_mark(self.buffer.get_insert())

    def _update_typing(self) -> None:
        """Typed text takes the styles of the character before it."""
        cursor = self._cursor()
        probe = cursor.copy()
        if cursor.compare(self._content_start(cursor.get_line())) > 0:
            probe.backward_char()
        self._typing = {tag.props.name for tag in probe.get_tags()
                        if tag.props.name in STYLES}
        self.emit('styles-changed')

    def _on_mark_set(self, _buffer, location: Gtk.TextIter,
                     mark: Gtk.TextMark) -> None:
        if mark != self.buffer.get_insert() or self._internal:
            return
        # Keep the cursor out of list markers.
        if not self.buffer.get_has_selection():
            marker_end = self._marker_end(location.get_line())
            if (marker_end is not None
                    and location.compare(marker_end) < 0):
                self.buffer.place_cursor(marker_end)
                return
        self._update_typing()

    def _before_insert(self, _buffer, location: Gtk.TextIter, _text: str,
                       _length: int) -> None:
        if not self._internal:
            self._insert_kind = self.line_kind(location.get_line())[0]

    def _after_insert(self, buffer, location: Gtk.TextIter, text: str,
                      _length: int) -> None:
        if self._internal:
            return
        end_offset = location.get_offset()
        start_offset = end_offset - len(text)
        first = buffer.get_iter_at_offset(start_offset).get_line()
        last = location.get_line()
        start = buffer.get_iter_at_offset(start_offset)
        end = buffer.get_iter_at_offset(end_offset)
        # Typed (or plain pasted) text has no tags: give it the styles
        # being typed. Rich text pasted from a note keeps its own.
        if not self._has_any_tag(start, end):
            for style in self._typing:
                buffer.apply_tag_by_name(style, start, end)
        if self._pending is not None:
            buffer.delete_mark(self._pending[0])
            self._pending = None
        self._restyle_line(first, self._insert_kind
                           if self._insert_kind in (HEADING, QUOTE)
                           else None)
        for line in range(first + 1, last + 1):
            self._restyle_line(line)
        self._schedule_normalize()
        self.emit('edited')

    @staticmethod
    def _has_any_tag(start: Gtk.TextIter, end: Gtk.TextIter) -> bool:
        here = start.copy()
        while here.compare(end) < 0:
            if here.get_tags():
                return True
            here.forward_char()
        return False

    def _after_delete(self, _buffer, start: Gtk.TextIter,
                      _end: Gtk.TextIter) -> None:
        if self._internal:
            return
        self._restyle_line(start.get_line())
        self._schedule_normalize()
        self.emit('edited')

    def _schedule_normalize(self) -> None:
        if not self._normalize_source:
            self._normalize_source = GLib.idle_add(self._normalize)

    def _normalize(self) -> bool:
        """Remove broken or misplaced markers, renumber numbered lists."""
        self._normalize_source = 0
        buffer = self.buffer
        marker = buffer.get_tag_table().lookup('marker')
        self._internal += 1
        number = 0
        for line in range(buffer.get_line_count()):
            # Marker text inside a line (two items joined): plain text.
            here = self._content_start(line)
            end = self._line_end(line)
            while here.compare(end) < 0:
                if here.has_tag(marker):
                    following = here.copy()
                    following.forward_to_tag_toggle(marker)
                    buffer.remove_tag(marker, here, following)
                    end = self._line_end(line)
                    here = following
                else:
                    here.forward_char()
            marker_end = self._marker_end(line)
            if marker_end is not None:
                text = buffer.get_text(self._line_start(line), marker_end,
                                       False)
                if _kind_of_marker(text) is None:   # partly deleted
                    buffer.delete(self._line_start(line), marker_end)
            kind = self.line_kind(line)[0]
            number = number + 1 if kind == NUMBER else 0
            if kind == NUMBER:
                wanted = _marker_text(NUMBER, number)
                marker_end = self._marker_end(line)
                if buffer.get_text(self._line_start(line), marker_end,
                                   False) != wanted:
                    buffer.delete(self._line_start(line), marker_end)
                    buffer.insert_with_tags_by_name(
                        self._line_start(line), wanted, 'marker')
            self._restyle_line(line)
        self._internal -= 1
        return GLib.SOURCE_REMOVE

    def _on_key_pressed(self, _controller, keyval: int, _keycode: int,
                        state: Gdk.ModifierType) -> bool:
        if state & (Gdk.ModifierType.CONTROL_MASK
                    | Gdk.ModifierType.ALT_MASK):
            return False
        if self.buffer.get_has_selection():
            return False
        cursor = self._cursor()
        line = cursor.get_line()
        kind = self.line_kind(line)[0]
        content_start = self._content_start(line)

        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and \
                not state & Gdk.ModifierType.SHIFT_MASK:
            if kind not in LIST_KINDS:
                return False
            if content_start.equal(self._line_end(line)):
                self.set_line_kind(line, PARAGRAPH)   # empty item: end
            else:
                self._new_item(kind)
            self.emit('edited')
            self.emit('styles-changed')
            return True

        if keyval == Gdk.KEY_BackSpace and cursor.equal(content_start):
            if kind in LIST_KINDS or (kind != PARAGRAPH
                                      and cursor.starts_line()):
                self.buffer.begin_user_action()
                self.set_line_kind(line, PARAGRAPH)
                self.buffer.end_user_action()
                self.emit('edited')
                self.emit('styles-changed')
                return True
            return False

        if keyval == Gdk.KEY_space and kind == PARAGRAPH:
            typed = self.buffer.get_text(self._line_start(line), cursor,
                                         False)
            wanted = SHORTCUTS.get(typed)
            if wanted is None:
                return False
            self.buffer.begin_user_action()
            self._internal += 1
            self.buffer.delete(self._line_start(line), cursor)
            self._internal -= 1
            self.set_line_kind(line, wanted)
            self.buffer.end_user_action()
            self.emit('edited')
            self.emit('styles-changed')
            return True
        return False

    def _new_item(self, kind: str) -> None:
        """Enter in a list item: a new item of the same list below."""
        buffer = self.buffer
        buffer.begin_user_action()
        self._internal += 1
        cursor = self._cursor()
        offset = cursor.get_offset()
        buffer.insert(cursor, '\n')
        line = buffer.get_iter_at_offset(offset + 1).get_line()
        buffer.remove_tag_by_name('marker', self._line_start(line),
                                  self._line_end(line))
        buffer.insert_with_tags_by_name(self._line_start(line),
                                        _marker_text(kind), 'marker')
        self._restyle_line(line - 1)
        self._restyle_line(line)
        buffer.place_cursor(self._content_start(line))
        self._internal -= 1
        buffer.end_user_action()
        self._update_typing()
        self._schedule_normalize()

    def _on_pressed(self, gesture: Gtk.GestureClick, n_press: int,
                    x: float, y: float) -> None:
        """A click on a check box ticks it."""
        bx, by = self.window_to_buffer_coords(Gtk.TextWindowType.WIDGET,
                                              int(x), int(y))
        found, where = self.get_iter_at_location(bx, by)
        if not found:
            return
        marker = self.buffer.get_tag_table().lookup('marker')
        line = where.get_line()
        if where.has_tag(marker) and self.line_kind(line)[0] == CHECK:
            self.toggle_check(line)
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)


class FormatBar(Gtk.Box):
    """Buttons for the styles and blocks of a `RichTextView`.

    They show what applies at the cursor, and never take the focus away
    from the text.
    """

    def __init__(self, view: RichTextView, **kwargs):
        super().__init__(spacing=12, css_classes=['format-bar'], **kwargs)
        self.view = view
        self._syncing = False
        self._styles: dict[str, Gtk.ToggleButton] = {}
        self._blocks: dict[str, Gtk.ToggleButton] = {}

        groups = (
            ((HEADING, None, 'H', _('Heading (type “# ”)')),
             (QUOTE, None, '“', _('Quote (type “> ”)'))),
            ((BOLD, 'format-text-bold-symbolic', None, _('Bold (Ctrl+B)')),
             (ITALIC, 'format-text-italic-symbolic', None,
              _('Italic (Ctrl+I)')),
             (UNDERLINE, 'format-text-underline-symbolic', None,
              _('Underline (Ctrl+U)')),
             (STRIKE, 'format-text-strikethrough-symbolic', None,
              _('Strikethrough (Ctrl+Shift+X)')),
             (HIGHLIGHT, None, 'A', _('Highlight (Ctrl+Shift+H)'))),
            ((BULLET, 'view-list-bullet-symbolic', None,
              _('Bulleted list (type “- ”)')),
             (NUMBER, 'view-list-ordered-symbolic', None,
              _('Numbered list (type “1. ”)')),
             (CHECK, 'checkbox-checked-symbolic', None,
              _('Check list (type “[] ”)'))),
        )
        for group in groups:
            box = Gtk.Box(css_classes=['linked'])
            for name, icon, label, tooltip in group:
                button = Gtk.ToggleButton(focus_on_click=False,
                                          tooltip_text=tooltip,
                                          css_classes=['flat'])
                if icon:
                    button.set_icon_name(icon)
                else:
                    button.set_child(Gtk.Label(
                        label=label, css_classes=[f'{name}-sample']))
                button.connect('clicked', self._on_clicked, name)
                if name in STYLES:
                    self._styles[name] = button
                else:
                    self._blocks[name] = button
                box.append(button)
            self.append(box)
        clear = Gtk.Button(icon_name='edit-clear-all-symbolic',
                           focus_on_click=False, css_classes=['flat'],
                           tooltip_text=_('Clear styles (Ctrl+\\)'))
        clear.connect('clicked', lambda _btn: self._clear())
        self.append(clear)
        view.connect('styles-changed', lambda _view: self.sync())
        self.sync()

    def _on_clicked(self, _button, name: str) -> None:
        if self._syncing:
            return
        if name in STYLES:
            self.view.toggle_style(name)
        else:
            self.view.toggle_block(name)
        self.view.grab_focus()
        self.sync()

    def _clear(self) -> None:
        self.view.clear_styles()
        self.view.grab_focus()

    def sync(self) -> None:
        """Show the styles and the block kind at the cursor."""
        self._syncing = True
        for name, button in self._styles.items():
            button.set_active(self.view.style_active(name))
        kind = self.view.block_kind()
        for name, button in self._blocks.items():
            button.set_active(name == kind)
        self._syncing = False


class SelectionBar(Gtk.Popover):
    """The `FormatBar` of a view, over the text selected and only then:
    nothing is between the reporter and the note while it is written."""

    def __init__(self, view: RichTextView):
        super().__init__(child=FormatBar(view), autohide=False,
                         position=Gtk.PositionType.TOP, can_focus=False,
                         css_classes=['selection-bar'])
        self.view = view
        self._source = 0
        self.set_parent(view)
        view.buffer.connect('notify::has-selection',
                            lambda *_a: self._later())
        view.connect('styles-changed', lambda _v: self._later())
        view.connect('unmap', lambda _v: self.popdown())
        focus = Gtk.EventControllerFocus()
        focus.connect('leave', lambda _c: self._later())
        view.add_controller(focus)

    def _later(self) -> None:
        # Once the selection is made, not at each letter of it.
        if self._source:
            GLib.source_remove(self._source)
        self._source = GLib.timeout_add(200, self._sync)

    def _sync(self) -> bool:
        self._source = 0
        bounds = self.view.buffer.get_selection_bounds()
        if not bounds or not self.view.get_mapped() or \
                not self.view.has_focus():
            self.popdown()
            return GLib.SOURCE_REMOVE
        start, end = (self.view.get_iter_location(i) for i in bounds)
        x, y = self.view.buffer_to_window_coords(
            Gtk.TextWindowType.WIDGET, start.x, start.y)
        spot = Gdk.Rectangle()
        spot.x, spot.y = x, y
        spot.width = max(1, end.x - start.x) if end.y == start.y else \
            max(1, self.view.get_width() - x)
        spot.height = start.height
        self.set_pointing_to(spot)
        self.popup()
        return GLib.SOURCE_REMOVE
