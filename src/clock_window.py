# clock_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The cameras' clocks set right (see `clocks`): the time shown as a QR
code to photograph, then read back in the photo."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, GLib, Gtk

from . import clocks
from .media import is_raw


class ClockWindow(Adw.Window):
    """The time, as a QR code and in figures, to photograph."""

    def __init__(self, window):
        super().__init__(application=window.get_application(),
                         transient_for=window, modal=False,
                         default_width=560, default_height=720,
                         title=_('Camera clocks'))
        self.area = Gtk.DrawingArea(content_width=420, content_height=420,
                                    hexpand=True, vexpand=True)
        self.area.set_draw_func(self._draw)
        self.time = Gtk.Label(css_classes=['title-1', 'numeric'])
        hint = Gtk.Label(
            label=_('Photograph this screen with each camera, drone or '
                    'phone. Once the photos are imported, right-click one '
                    'in Media › Read the clock in this photo.'),
            wrap=True, justify=Gtk.Justification.CENTER,
            css_classes=['dim-label'])
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=18, margin_start=18,
                      margin_end=18)
        box.append(self.area)
        box.append(self.time)
        box.append(hint)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)
        self._tick = GLib.timeout_add(100, self._update)
        self.connect('close-request', self._on_close)
        self._update()

    def _update(self) -> bool:
        self.now = datetime.now(timezone.utc)
        self.time.set_label(self.now.astimezone().strftime('%H:%M:%S'))
        self.area.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _draw(self, _area, cr, width: int, height: int) -> None:
        cr.set_source_rgb(1, 1, 1)
        cr.paint()
        try:
            modules = clocks.matrix(clocks.payload(self.now))
        except clocks.ClockError:
            return
        count = len(modules) + 8            # with its quiet zone
        cell = max(1, min(width, height) // count)
        left = (width - cell * count) // 2 + 4 * cell
        top = (height - cell * count) // 2 + 4 * cell
        cr.set_source_rgb(0, 0, 0)
        for y, row in enumerate(modules):
            for x, dark in enumerate(row):
                if dark:
                    cr.rectangle(left + x * cell, top + y * cell, cell,
                                 cell)
        cr.fill()

    def _on_close(self, _window) -> bool:
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        return False


def duration_text(seconds: float) -> str:
    seconds = abs(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return _('%(h)d h %(m)02d min') % {'h': hours, 'm': minutes}
    if minutes:
        return _('%(m)d min %(s)02d s') % {'m': minutes, 's': seconds}
    return _('%d s') % seconds


def read_clock(page, item) -> None:
    """Read the time in a photo of the clock, then offer to set right
    the times of every media of that camera."""
    path = item.path
    media = item.media
    if path is None or not item.available or not media.captured_at:
        page.window.toast(_('This photo cannot be read here'))
        return

    def work() -> None:
        try:
            codes = clocks.read_codes(path, is_raw(media.rel_path))
            error = ''
        except clocks.ClockError as failure:
            codes, error = [], str(failure)
        GLib.idle_add(found, codes, error)

    def found(codes: list[str], error: str) -> bool:
        shown = next((clocks.parse(c) for c in codes
                      if clocks.parse(c) is not None), None)
        if shown is None:
            page.window.toast(error or _('No clock in this photo'))
            return GLib.SOURCE_REMOVE
        offset = clocks.measure(media.captured_at, shown)
        _offer(page, media, offset)
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, daemon=True).start()


def _offer(page, media, offset: clocks.Offset) -> None:
    camera = media.camera or _('This camera')
    same = [i for i in page._items if i.media.camera == media.camera
            and i.media.captured_at]
    if abs(offset.drift) < 1 and not offset.hours:
        page.window.toast(_('%s is on time') % camera)
        return
    if abs(offset.drift) < 1:
        heading = _('%s is on time') % camera
    elif offset.drift > 0:
        heading = _('%(camera)s is %(time)s ahead') % {
            'camera': camera, 'time': duration_text(offset.drift)}
    else:
        heading = _('%(camera)s is %(time)s behind') % {
            'camera': camera, 'time': duration_text(offset.drift)}
    dialog = Adw.AlertDialog(
        heading=heading,
        body=ngettext('Set right the time of its %d media in this '
                      'project?',
                      'Set right the time of its %d media in this '
                      'project?', len(same)) % len(same))
    zone = None
    if offset.hours:
        zone = Gtk.CheckButton(label=ngettext(
            'Also the time zone: %+d hour from this computer',
            'Also the time zone: %+d hours from this computer',
            abs(offset.hours)) % offset.hours)
        dialog.set_extra_child(zone)
    dialog.add_response('cancel', _('Cancel'))
    dialog.add_response('set', _('Set right'))
    dialog.set_response_appearance('set', Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response('set')

    def answered(_dialog, response: str) -> None:
        if response != 'set':
            return
        seconds = offset.drift + (offset.hours * clocks.HOUR
                                  if zone is not None and zone.get_active()
                                  else 0)
        for item in same:
            item.media.captured_at = clocks.corrected(item.media.captured_at,
                                                      seconds)
        page.save(same, write=True)
        page.refresh()
        page.window.toast(ngettext('%d media set right',
                                   '%d media set right', len(same))
                          % len(same))

    dialog.connect('response', answered)
    dialog.present(page.window)
