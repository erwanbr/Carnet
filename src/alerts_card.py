# alerts_card.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What is to look at in the project, in one line of the Dashboard."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from gettext import ngettext

from gi.repository import Adw, Gtk

from .widgets import plain_row


@dataclass
class Alert:
    text: str               # the whole of it
    short: str              # in the line that sums them up
    serious: bool = False
    action: Callable[[], None] | None = field(default=None, compare=False)


class AlertsCard(Gtk.ListBox):
    """One line for all the alerts, unfolded into each of them; the only
    one there is, as it is; hidden without any."""

    def __init__(self):
        super().__init__(selection_mode=Gtk.SelectionMode.NONE,
                         css_classes=['boxed-list', 'alerts-card'],
                         visible=False)
        self.alerts: list[Alert] = []
        self._summary: Adw.ExpanderRow | None = None

    def tell(self, alerts: list[Alert]) -> None:
        if alerts == self.alerts:
            return              # during a sending, nothing moves
        unfolded = self._summary is not None and \
            self._summary.get_expanded()
        self.alerts = alerts
        self._summary = None
        self.remove_all()
        self.set_visible(bool(alerts))
        if len(alerts) == 1:
            self.append(self._row(alerts[0]))
        elif alerts:
            row = self._summary = Adw.ExpanderRow(
                use_markup=False, expanded=unfolded)
            row.set_title(ngettext('%d to look at', '%d to look at',
                                   len(alerts)) % len(alerts))
            row.set_subtitle(' · '.join(a.short for a in alerts))
            row.set_subtitle_lines(1)
            row.add_prefix(self._sign(any(a.serious for a in alerts)))
            for alert in alerts:
                row.add_row(self._row(alert))
            self.append(row)

    @staticmethod
    def _sign(serious: bool) -> Gtk.Image:
        return Gtk.Image(icon_name='dialog-warning-symbolic',
                         css_classes=['error' if serious else 'warning'])

    def _row(self, alert: Alert) -> Adw.ActionRow:
        row = plain_row(alert.text, activatable=alert.action is not None,
                        title_lines=0)
        row.add_prefix(self._sign(alert.serious))
        if alert.action is not None:
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic',
                                     css_classes=['dim-label']))
            row.connect('activated', lambda _r: alert.action())
        return row
