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

from gi.repository import Adw, GLib, GObject, Gtk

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
                 **kwargs):
        super().__init__(**kwargs)
        self._value = value
        self._updating = False
        self.calendar = Gtk.Calendar()
        self.calendar.connect('day-selected', self._on_day_selected)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        box.append(self.calendar)
        if allow_none:
            clear = Gtk.Button(label=_('No Date'))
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
        content = Adw.ButtonContent(icon_name='x-office-calendar-symbolic',
                                    label=(format_date(value) if value
                                           else _('No Date')))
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


def mark_invalid(widget: Gtk.Widget, invalid: bool) -> None:
    """Show (or clear) the error style of an entry row."""
    if invalid:
        widget.add_css_class('error')
    else:
        widget.remove_css_class('error')


def template_preview(row: Gtk.Widget, kind: str,
                     project: Callable[[], tuple[str, str | None]],
                     ) -> Callable[[], None]:
    """Show, when hovering a naming template, the file it would make.

    `project` gives the title and start date the example uses. Returns
    the function that updates the example (when they change).
    """
    from .media import TemplateError, example_path

    def update(*_args) -> None:
        title, start = project()
        try:
            text = _('For example: %s') % example_path(
                row.get_text(), kind, title, start)
        except TemplateError as error:
            text = str(error)
        row.set_tooltip_text(text)

    row.connect('changed', update)
    update()
    return update
