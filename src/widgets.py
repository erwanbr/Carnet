# widgets.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Small widgets and helpers shared by the windows and tabs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from pathlib import Path

from gi.repository import (Adw, Gdk, Gio, GLib, GObject, Graphene, Gsk, Gtk,
                           Pango)

from .dates import format_date
from .db import FINISHED, IN_PROGRESS, UPCOMING
from .search import status_label

# Status -> (icon, style class). The style class gives the colour.
STATUS_STYLES = {
    IN_PROGRESS: ('media-record-symbolic', 'success'),
    UPCOMING: ('x-office-calendar-symbolic', 'accent'),
    FINISHED: ('object-select-symbolic', 'dim-label'),
}


def status_badge(status: str) -> Gtk.Box | None:
    """The coloured status of a project; None for undated projects."""
    style = STATUS_STYLES.get(status)
    if style is None:
        return None
    icon, css_class = style
    box = Gtk.Box(spacing=6, css_classes=[css_class])
    box.append(Gtk.Image(icon_name=icon))
    box.append(Gtk.Label(label=status_label(status),
                         css_classes=['caption-heading']))
    return box


# Glaz, the accent of style.css, for what is drawn: light, dark.
GLAZ = '#005d66', '#5bbba4'


def accent() -> Gdk.RGBA:
    """The accent colour of Carnet (Adw.StyleManager only knows that of the
    desktop)."""
    colour = Gdk.RGBA()
    colour.parse(GLAZ[Adw.StyleManager.get_default().get_dark()])
    return colour


LET_GO = 400                # ms before a file played is closed


def let_go(stream: Gtk.MediaStream) -> None:
    """Done with a file played: closed once what it was asked is over (one
    cleared while it is looked for can crash GStreamer)."""
    stream.pause()
    GLib.timeout_add(LET_GO, lambda: stream.clear() or GLib.SOURCE_REMOVE)


def wrap_box(spacing: int, lines: int, **props) -> Adw.WrapBox:
    """Widgets on as many lines as they need, `spacing` apart, their lines
    `lines` apart (a space style.css knows).

    Always use this one. Given a line spacing, Adw.WrapBox (1.8, 1.9)
    stops the whole program when it is allocated, even for one frame, less
    height than the spaces between its lines: here the widgets carry that
    space themselves, half above and half under."""
    box = Adw.WrapBox(child_spacing=spacing, line_spacing=0, **props)
    box.add_css_class(f'lines-{lines}')
    return box


def plain_row(title: str, subtitle: str = '', **props) -> Adw.ActionRow:
    """An action row showing text as is (titles may contain '&' or '<')."""
    row = Adw.ActionRow(use_markup=False, **props)
    row.set_title(title)
    row.set_subtitle(subtitle)
    return row


def clear_box(box: Gtk.Widget) -> None:
    """Remove every child of a box (or list box, or wrap box)."""
    if isinstance(box, Gtk.ListBox):
        box.remove_all()   # its row headers are children too
        return
    child = box.get_first_child()
    while child is not None:
        following = child.get_next_sibling()
        box.remove(child)
        child = following


def heading(text: str, **props) -> Gtk.Label:
    """A section title, aligned to the start."""
    return Gtk.Label(label=text, xalign=0, css_classes=['heading'], **props)


def to_date(value: GLib.DateTime) -> date:
    return date(value.get_year(), value.get_month(),
                value.get_day_of_month())


def to_datetime(value: date) -> GLib.DateTime:
    return GLib.DateTime.new_local(value.year, value.month, value.day,
                                   0, 0, 0)


class DateButton(Gtk.MenuButton):
    """A button showing a date, which opens a calendar to change it.

    `value` is a datetime.date or None (when `allow_none`). Emits
    `changed` when the person picks another day.
    """

    __gtype_name__ = 'CarnetDateButton'
    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, value: date | None = None, allow_none: bool = False,
                 text: Callable[[date | None], str] | None = None,
                 **kwargs):
        """`text`: how the day is written, without the icon."""
        super().__init__(**kwargs)
        self._text = text
        self._value = value
        self._updating = False
        self.calendar = Gtk.Calendar()
        self.calendar.connect('day-selected', self._on_day_selected)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        box.append(self.calendar)
        if allow_none:
            clear = Gtk.Button(label=_('No date'))
            clear.connect('clicked', lambda _btn: self._pick(None))
            box.append(clear)
        self.set_popover(Gtk.Popover(child=box))
        self.set_value(value)

    @property
    def value(self) -> date | None:
        return self._value

    def set_value(self, value: date | None) -> None:
        """Show `value`, without emitting `changed`."""
        self._value = value
        if value is not None:
            self._updating = True
            self.calendar.select_day(to_datetime(value))
            self._updating = False
        if self._text is not None:
            self.set_child(Gtk.Label(label=self._text(value)))
            return
        content = Adw.ButtonContent(icon_name='x-office-calendar-symbolic',
                                    label=(format_date(value) if value
                                           else _('No date')))
        self.set_child(content)

    def _pick(self, value: date | None) -> None:
        self.set_value(value)
        self.popdown()
        self.emit('changed')

    def _on_day_selected(self, calendar: Gtk.Calendar) -> None:
        if not self._updating:
            self._pick(to_date(calendar.get_date()))


def confirm(parent: Gtk.Widget, heading_text: str, body: str,
            action_label: str, on_confirm: Callable[[], None]) -> None:
    """Ask before a destructive action; run `on_confirm` if accepted."""
    dialog = Adw.AlertDialog(heading=heading_text, body=body)
    dialog.add_response('cancel', _('Cancel'))
    dialog.add_response('confirm', action_label)
    dialog.set_response_appearance('confirm',
                                   Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_default_response('cancel')
    dialog.set_close_response('cancel')
    dialog.connect('response', lambda _dialog, response: (
        on_confirm() if response == 'confirm' else None))
    dialog.present(parent)


def ask_name(parent: Gtk.Widget, heading_text: str, action_label: str,
             on_name: Callable[[str], None], initial: str = '') -> None:
    """Ask for a name (a new folder, a new file name…)."""
    entry = Gtk.Entry(text=initial, activates_default=True)
    dialog = Adw.AlertDialog(heading=heading_text, extra_child=entry)
    dialog.add_response('cancel', _('Cancel'))
    dialog.add_response('ok', action_label)
    dialog.set_response_appearance('ok', Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response('ok')
    dialog.set_close_response('cancel')

    def refresh(_entry=None) -> None:
        dialog.set_response_enabled('ok', bool(entry.get_text().strip()))

    def respond(_dialog, response: str) -> None:
        if response == 'ok' and entry.get_text().strip():
            on_name(entry.get_text().strip())

    entry.connect('changed', refresh)
    dialog.connect('response', respond)
    refresh()
    dialog.present(parent)
    entry.grab_focus()
    entry.select_region(0, len(initial.rpartition('.')[0] or initial))


class RecordDialog(Adw.Dialog):
    """Base of the dialogs that create or edit a record of a project.

    Subclasses fill `self.content` and implement `validate` (returns
    whether the record can be saved) and `collect` (builds the record).
    """

    def __init__(self, title: str, editing: bool,
                 on_save: Callable[[object], None],
                 on_delete: Callable[[], None] | None = None,
                 delete_label: str | None = None, **kwargs):
        super().__init__(title=title, content_width=460, **kwargs)
        self._on_save = on_save
        self._on_delete = on_delete

        header = Adw.HeaderBar(show_start_title_buttons=False,
                               show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda _btn: self.close())
        self.save_button = Gtk.Button(
            label=_('Save') if editing else _('Add'), sensitive=False,
            css_classes=['suggested-action'])
        self.save_button.connect('clicked', lambda _btn: self.save())
        header.pack_start(cancel)
        header.pack_end(self.save_button)

        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=18, margin_top=12, margin_bottom=24,
                               margin_start=24, margin_end=24)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.append(self.content)
        if editing and on_delete is not None:
            delete = Gtk.Button(label=delete_label or _('Delete'),
                                halign=Gtk.Align.CENTER,
                                margin_bottom=24,
                                css_classes=['destructive-action', 'pill'])
            delete.connect('clicked', lambda _btn: self._delete())
            outer.append(delete)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(Gtk.ScrolledWindow(
            child=outer, propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.set_child(toolbar)

    def refresh(self, *_args) -> None:
        """Enable Save when the record is valid."""
        self.save_button.set_sensitive(self.validate())

    def validate(self) -> bool:
        raise NotImplementedError

    def collect(self) -> object:
        raise NotImplementedError

    def save(self) -> None:
        if self.validate():
            self._on_save(self.collect())
            self.close()

    def _delete(self) -> None:
        self.close()
        self._on_delete()


class MoreRow(Adw.ActionRow):
    """A row that opens a page, with what is set there on its right."""

    def __init__(self, title: str, value: str = ''):
        super().__init__(title=title, use_markup=False, activatable=True)
        self._value = Gtk.Label(css_classes=['dim-label'], xalign=1,
                                ellipsize=Pango.EllipsizeMode.END)
        # Something wrong on that page.
        self.warning = Gtk.Image(icon_name='dialog-warning-symbolic',
                                 css_classes=['warning'], visible=False)
        self.add_suffix(self._value)
        self.add_suffix(self.warning)
        self.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
        self.set_value(value)

    def get_value(self) -> str:
        return self._value.get_text()

    def set_value(self, value: str) -> None:
        self._value.set_text(value)
        self._value.set_visible(bool(value))


class FolderRow(Adw.ActionRow):
    """A folder chosen on this computer, or none (then `empty` says
    what is used instead); `on_change` hears of the new path ('')."""

    def __init__(self, title: str, path: str, empty: str,
                 on_change: Callable[[str], None]):
        super().__init__(title=title, use_markup=False,
                         subtitle_selectable=True)
        self._path = path
        self._empty = empty
        self._on_change = on_change
        self.clear = Gtk.Button(icon_name='edit-clear-symbolic',
                                valign=Gtk.Align.CENTER, css_classes=['flat'],
                                tooltip_text=empty)
        self.clear.connect('clicked', lambda _b: self.set_path(''))
        choose = Gtk.Button(icon_name='folder-open-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Choose a folder'))
        choose.connect('clicked', lambda _b: self._choose())
        self.add_suffix(self.clear)
        self.add_suffix(choose)
        self._show()

    @property
    def path(self) -> str:
        return self._path

    def set_path(self, path: str) -> None:
        self._path = path
        self._show()
        self._on_change(path)

    def _show(self) -> None:
        self.set_subtitle(self._path or self._empty)
        self.set_tooltip_text(self._path or None)
        self.clear.set_visible(bool(self._path))

    def _choose(self) -> None:
        dialog = Gtk.FileDialog(title=self.get_title())
        if self._path and Path(self._path).is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(self._path))

        def chosen(source, result) -> None:
            try:
                self.set_path(source.select_folder_finish(result).get_path())
            except GLib.Error:
                return
        dialog.select_folder(self.get_root(), None, chosen)


def mark_invalid(widget: Gtk.Widget, invalid: bool) -> None:
    """Show (or clear) the error style of an entry row."""
    if invalid:
        widget.add_css_class('error')
    else:
        widget.remove_css_class('error')


def template_preview(row: Gtk.Widget, kind: str,
                     project: Callable[[], tuple[str, str | None]],
                     folder: Callable[[], str] = lambda: '',
                     ) -> Callable[[], None]:
    """Show, when hovering a naming template, the file it would make.

    `project` gives the title and start date the example uses, `folder`
    the folder the template starts from (its full path is shown).
    Returns the function that updates the example (when they change).
    """
    from .media import TemplateError, example_path

    def update(*_args) -> None:
        title, start = project()
        try:
            path = example_path(row.get_text(), kind, title, start)
            text = str(Path(folder()) / path) if folder() else path
        except TemplateError as error:
            text = str(error)
        row.set_tooltip_text(text)

    row.connect('changed', update)
    update()
    return update


SCREEN_FRACTION = 0.8


def when_closed(window: Gtk.Window, let_go: Callable[[], None]) -> None:
    """Call `let_go` as soon as a window is closed.

    Its `destroy` signal comes too late for that: GTK emits it once
    nothing holds the window any more, and its pages do (Python frees
    them much later, or never). Until then a closed window, which has no
    application left, would still be told of what happens. Hidden while
    Carnet is locked, a window is not closed: nothing is called.
    """
    window.connect('unrealize', lambda _w: let_go())


def follow(window: Gtk.Window, source: GObject.Object, signal: str,
           handler: Callable) -> None:
    """Connect to a signal of something that outlives the window (a
    service, the disks), until the window is closed."""
    connected = [source.connect(signal, handler)]

    def let_go() -> None:
        while connected:
            source.disconnect(connected.pop())
    when_closed(window, let_go)


def remember_size(window: Gtk.Window, db, name: str,
                  maximized_first: bool = False,
                  first_width: int = 0) -> None:
    """Open a window as it was left on this computer.

    The first time, it takes about 80 % of the screen (or is maximized,
    with `maximized_first`; `first_width` wide, if given). Its size and
    whether it is maximized are then kept in this machine's settings:
    never synchronised, so a laptop and a desktop each keep their own.
    """
    try:
        width = int(db.get_setting(f'{name}_width', '0'))
        height = int(db.get_setting(f'{name}_height', '0'))
    except ValueError:
        width = height = 0
    maximized = db.get_setting(f'{name}_maximized',
                               '1' if maximized_first else '0') == '1'
    if width <= 0 or height <= 0:
        width, height = _screen_share(window)
        width = first_width or width
        if not maximized:
            # The first time, fit the screen it really opens on.
            window.connect('realize', _fit_screen_when_shown, first_width)
    window.set_default_size(width, height)
    if maximized:
        window.maximize()

    def save(*_args) -> None:
        if window.is_maximized():
            db.set_setting(f'{name}_maximized', '1')
        else:
            current_width, current_height = window.get_default_size()
            if current_width > 0 and current_height > 0:
                db.set_setting(f'{name}_width', str(current_width))
                db.set_setting(f'{name}_height', str(current_height))
            db.set_setting(f'{name}_maximized', '0')

    window.save_size = save
    window.connect('close-request', lambda *_a: save() or False)


def _share_of(monitor) -> tuple[int, int]:
    area = monitor.get_geometry()
    return (max(800, int(area.width * SCREEN_FRACTION)),
            max(560, int(area.height * SCREEN_FRACTION)))


def _screen_share(window: Gtk.Window) -> tuple[int, int]:
    """About 80 % of the first monitor (1100 × 720 if unknown); the
    window is fitted to its own screen once shown."""
    display = window.get_display()
    monitors = display.get_monitors() if display else None
    if monitors is None or monitors.get_n_items() == 0:
        return 1100, 720
    return _share_of(monitors.get_item(0))


def _fit_screen_when_shown(window: Gtk.Window, width: int) -> None:
    surface = window.get_surface()

    def entered(_surface, monitor) -> None:
        surface.disconnect(handler)
        if not window.is_maximized():
            share, height = _share_of(monitor)
            window.set_default_size(width or share, height)

    handler = surface.connect('enter-monitor', entered)


class SplitColumns(Gtk.Widget):
    """Two columns sharing the width (`share` for the first: 0.25 is a
    quarter), each keeping at least its minimum; or, `stacked`, one above
    the other (the second first, as the main content)."""

    __gtype_name__ = 'CarnetSplitColumns'

    def __init__(self, first: Gtk.Widget, second: Gtk.Widget,
                 share: float = 0.25, spacing: int = 24, **kwargs):
        super().__init__(**kwargs)
        self.first, self.second = first, second
        self.share, self.spacing = share, spacing
        self.stacked = False
        first.set_parent(self)
        second.set_parent(self)

    def set_stacked(self, stacked: bool) -> None:
        self.stacked = stacked
        self.queue_resize()

    def do_get_request_mode(self):
        # The height depends on the width: a column narrower than its
        # natural width wraps its texts and grows; without this, GTK asks
        # for a height without a width and cuts the taller column.
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_dispose(self):
        for child in (self.first, self.second):
            if child.get_parent() is self:
                child.unparent()

    def _order(self) -> tuple[Gtk.Widget, Gtk.Widget]:
        return (self.second, self.first) if self.stacked \
            else (self.first, self.second)

    def _widths(self, width: int) -> tuple[int, int]:
        horizontal = Gtk.Orientation.HORIZONTAL
        first_min = self.first.measure(horizontal, -1)[0]
        second_min = self.second.measure(horizontal, -1)[0]
        room = max(0, width - self.spacing)
        first = max(first_min, int(room * self.share))
        first = min(first, max(first_min, room - second_min))
        return first, max(second_min, room - first)

    def do_measure(self, orientation, for_size):
        horizontal = orientation == Gtk.Orientation.HORIZONTAL
        children = self._order()
        if self.stacked:
            sizes = [c.measure(orientation, for_size) for c in children]
            if horizontal:
                return (max(s[0] for s in sizes), max(s[1] for s in sizes),
                        -1, -1)
            return (sum(s[0] for s in sizes) + self.spacing,
                    sum(s[1] for s in sizes) + self.spacing, -1, -1)
        if horizontal:
            sizes = [c.measure(orientation, -1) for c in children]
            return (sizes[0][0] + sizes[1][0] + self.spacing,
                    max(sizes[0][1] / self.share,
                        sizes[1][1] / (1 - self.share)) + self.spacing,
                    -1, -1)
        if for_size < 0:            # the height at the natural width
            for_size = self.do_measure(Gtk.Orientation.HORIZONTAL, -1)[1]
        widths = self._widths(for_size)
        sizes = [c.measure(orientation, w)
                 for c, w in zip(children, widths)]
        return (max(s[0] for s in sizes), max(s[1] for s in sizes), -1, -1)

    def do_size_allocate(self, width, height, baseline):
        if self.stacked:
            y = 0
            for child in self._order():
                child_height = child.measure(Gtk.Orientation.VERTICAL,
                                             width)[1]
                child.allocate(width, child_height, -1, Gsk.Transform.new(
                ).translate(Graphene.Point().init(0, y)))
                y += child_height + self.spacing
            return
        first, second = self._widths(width)
        self.first.allocate(first, height, -1, None)
        self.second.allocate(second, height, -1, Gsk.Transform.new(
        ).translate(Graphene.Point().init(first + self.spacing, 0)))


def sectioned_model(parts: list[list[str]]) -> Gtk.FlattenListModel:
    """Strings in parts, for a menu (Adw.ComboRow) that separates them
    (see `section_separators`): a flattened list knows its sections."""
    lists = Gio.ListStore(item_type=Gio.ListModel)
    for part in parts:
        lists.append(Gtk.StringList.new(part))
    return Gtk.FlattenListModel(model=lists)


def section_separators() -> Gtk.SignalListItemFactory:
    """A line before each part of a menu but the first."""
    factory = Gtk.SignalListItemFactory()
    factory.connect('setup', lambda _f, header: header.set_child(
        Gtk.Separator()))
    factory.connect('bind', lambda _f, header: header.get_child().set_visible(
        header.get_start() > 0))
    return factory


def anonymity_mark() -> Gtk.Image:
    """The danger sign on a media showing someone who asked for
    anonymity (hidden until shown)."""
    return Gtk.Image(icon_name='dialog-warning-symbolic',
                     halign=Gtk.Align.START, valign=Gtk.Align.START,
                     margin_top=6, margin_start=6, visible=False,
                     css_classes=['anonymity-mark'],
                     tooltip_text=_('Someone in it asked for anonymity'))


class PhotoThumb(Gtk.Widget):
    """A thumbnail of a whole photo, never cropped: `size` high, as wide
    as the photo is (a Gtk.Picture asks for the whole size of its
    image). `ratio`: its height over its width, until it is loaded.
    `widest`: a wider one, a panorama, is less high."""

    __gtype_name__ = 'CarnetPhotoThumb'

    def __init__(self, size: int, paintable: Gdk.Paintable | None = None,
                 ratio: float = 1, widest: int | None = None):
        super().__init__(overflow=Gtk.Overflow.HIDDEN)
        self.size = size
        self.paintable = paintable
        self.ratio = ratio
        self.widest = widest

    def set_paintable(self, paintable: Gdk.Paintable | None) -> None:
        self.paintable = paintable
        self.queue_resize()

    def sides(self) -> tuple[int, int]:
        """Its width and its height."""
        ratio = self.ratio
        if self.paintable is not None:
            ratio = 1 / (self.paintable.get_intrinsic_aspect_ratio() or 1)
        width, height = self.size / ratio, self.size
        if self.widest is not None and width > self.widest:
            width, height = self.widest, self.widest * ratio
        return max(1, round(width)), max(1, round(height))

    def do_measure(self, orientation, _for_size):
        side = self.sides()[orientation == Gtk.Orientation.VERTICAL]
        return side, side, -1, -1

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        if self.paintable is not None:
            self.paintable.snapshot(snapshot, self.get_width(),
                                    self.get_height())


def photo_ratio(media) -> float:
    """Height over width of a media, 1 when not known."""
    return media.height / media.width if media.width and media.height \
        else 1


def veil(widget: Gtk.Widget, on: bool) -> None:
    """Blur what a widget shows, or show it again (the screen only:
    the file and its exports stay as they are)."""
    if on:
        widget.add_css_class('veiled')
    else:
        widget.remove_css_class('veiled')


def veil_mark() -> Gtk.Box:
    """Says why a picture is blurred (hidden until shown)."""
    box = Gtk.Box(spacing=4, halign=Gtk.Align.CENTER,
                  valign=Gtk.Align.CENTER, visible=False,
                  can_target=False, css_classes=['veil-mark'])
    box.append(Gtk.Image(icon_name='view-conceal-symbolic', pixel_size=14))
    box.append(Gtk.Label(label=_('Hidden')))
    return box


def anonymity_banner(text: str) -> Gtk.Box:
    """A red panel saying who asked for anonymity."""
    box = Gtk.Box(spacing=10, css_classes=['anonymity-banner'])
    box.append(Gtk.Image(icon_name='dialog-warning-symbolic',
                         valign=Gtk.Align.START))
    box.append(Gtk.Label(label=text, xalign=0, wrap=True, hexpand=True,
                         wrap_mode=Pango.WrapMode.WORD_CHAR))
    return box


def anonymity_sign() -> Gtk.Image:
    """The danger sign of a person who asked for anonymity."""
    return Gtk.Image(icon_name='dialog-warning-symbolic',
                     valign=Gtk.Align.CENTER, css_classes=['error'],
                     tooltip_text=_('Asked for anonymity'))
