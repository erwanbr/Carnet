# activity.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Work going on in the background, shown in every window.

Downloads of models, transcriptions, translations, deliveries, PDFs…
take minutes and go on when their window is closed. Each registers a
`Task` with the application's `ActivityCenter`; the `ActivityButton` in
the header bars spins while there is one, and lists them with their
progress and a button to stop them.
"""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Adw, GObject, Gtk, Pango


class Task(GObject.Object):
    """One piece of work. `fraction` < 0 while its length is unknown."""

    __gtype_name__ = 'CarnetTask'

    def __init__(self, center: ActivityCenter, title: str,
                 cancel: Callable[[], None] | None):
        super().__init__()
        self.center = center
        self.title = title
        self.detail = ''
        self.fraction = -1.0
        self.cancel = cancel

    def update(self, fraction: float | None = None,
               detail: str | None = None) -> None:
        if fraction is not None:
            self.fraction = max(-1.0, min(1.0, fraction))
        if detail is not None:
            self.detail = detail
        self.center.emit('changed')

    def finish(self) -> None:
        self.center.remove(self)


class ActivityCenter(GObject.Object):
    """The tasks of the application. Signal `changed`."""

    __gtype_name__ = 'CarnetActivityCenter'
    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self):
        super().__init__()
        self.tasks: list[Task] = []

    def add(self, title: str,
            cancel: Callable[[], None] | None = None) -> Task:
        task = Task(self, title, cancel)
        self.tasks.append(task)
        self.emit('changed')
        return task

    def remove(self, task: Task) -> None:
        if task in self.tasks:
            self.tasks.remove(task)
            self.emit('changed')


class ActivityButton(Gtk.MenuButton):
    """Spins in a header bar while work goes on; lists it."""

    __gtype_name__ = 'CarnetActivityButton'

    def __init__(self, center: ActivityCenter, **kwargs):
        super().__init__(visible=False, css_classes=['flat'],
                         tooltip_text=_('Work in Progress'), **kwargs)
        self.center = center
        self.set_child(Adw.Spinner())
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'])
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=6, margin_bottom=6, margin_start=6,
                      margin_end=6, width_request=340)
        box.append(Gtk.Label(label=_('Work in Progress'), xalign=0,
                             css_classes=['heading'], margin_start=6))
        box.append(self.list)
        box.append(Gtk.Label(
            label=_('It goes on when its window is closed.'),
            xalign=0, wrap=True, margin_start=6,
            css_classes=['dim-label', 'caption']))
        self.set_popover(Gtk.Popover(child=box))
        self._handler = center.connect('changed', lambda _c: self._show())
        self.connect('destroy', lambda _b: center.disconnect(self._handler))
        self._show()

    def _show(self) -> None:
        tasks = list(self.center.tasks)
        self.set_visible(bool(tasks))
        if not tasks:
            self.popdown()
        self.list.remove_all()
        for task in tasks:
            self.list.append(self._row(task))

    @staticmethod
    def _row(task: Task) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=8, margin_bottom=8, margin_start=10,
                      margin_end=6)
        top = Gtk.Box(spacing=6)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        hexpand=True)
        texts.append(Gtk.Label(label=task.title, xalign=0,
                               ellipsize=Pango.EllipsizeMode.MIDDLE))
        if task.detail:
            texts.append(Gtk.Label(label=task.detail, xalign=0,
                                   ellipsize=Pango.EllipsizeMode.END,
                                   css_classes=['dim-label', 'caption']))
        top.append(texts)
        if task.cancel is not None:
            stop = Gtk.Button(icon_name='process-stop-symbolic',
                              tooltip_text=_('Stop'),
                              valign=Gtk.Align.CENTER,
                              css_classes=['flat', 'circular'])
            stop.connect('clicked', lambda _b: task.cancel())
            top.append(stop)
        box.append(top)
        bar = Gtk.ProgressBar()
        if task.fraction < 0:
            bar.pulse()
        else:
            bar.set_fraction(task.fraction)
        box.append(bar)
        return Gtk.ListBoxRow(child=box, activatable=False)
