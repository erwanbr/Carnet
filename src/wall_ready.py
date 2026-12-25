# wall_ready.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What a wall is prepared for (how many photos, how heavy), and what is
still to be done before sending it.

`findings` looks at the photos of the wall; `ReadyDialog` shows what it
found, each thing with what mends it. Nothing is refused: the rules of a
contest are typed by the photographer, who reads them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gtk

from .wall import GOAL_LIMITS, Goal

ALIKE = 10                      # seconds between two photos


@dataclass
class Finding:
    """One line: `good`, or something to look at (`uuids`)."""

    good: bool
    title: str
    detail: str = ''
    uuids: list[str] = field(default_factory=list)


@dataclass
class Checked:
    """A photo of the wall, in the order of the story."""

    uuid: str
    number: int
    caption: str = ''
    place: str = ''
    captured_at: str = ''
    camera: str = ''
    pair: str = ''
    doubt: bool = False
    leaves: bool = True         # neither rejected nor anonymous…
    ready: bool = True          # has a JPEG to export
    developed: bool = True
    veiled: bool = False


def count_text(goal: Goal) -> str:
    """'7 to 10 photos'."""
    if goal.least and goal.most and goal.least != goal.most:
        return _('%(least)d to %(most)d photos') % {
            'least': goal.least, 'most': goal.most}
    if goal.most:
        return ngettext('%d photo', '%d photos', goal.most) % goal.most \
            if goal.least else ngettext(
                '%d photo at most', '%d photos at most',
                goal.most) % goal.most
    if goal.least:
        return ngettext('%d photo at least', '%d photos at least',
                        goal.least) % goal.least
    return ''


def _numbers(photos: list[Checked]) -> str:
    return ', '.join(f'{p.number:02d}' for p in photos)


def _seconds(one: Checked, other: Checked) -> float | None:
    try:
        first, second = (datetime.fromisoformat(p.captured_at)
                         for p in (one, other))
        return abs((second - first).total_seconds())
    except (ValueError, TypeError):
        return None


def findings(photos: list[Checked], goal: Goal) -> list[Finding]:
    """What is right and what is not, the most serious first."""
    leaving = [p for p in photos if p.leaves and p.ready]
    count = len(leaving)
    asked = count_text(goal)
    text = ngettext('%d photo can leave', '%d photos can leave',
                    count) % count
    fits = goal.fits(count) and count > 0
    detail = ''
    if asked:
        detail = _('%s asked') % asked
        if count > goal.most > 0:
            detail += ' · ' + ngettext('%d to take off', '%d to take off',
                                       count - goal.most) \
                % (count - goal.most)
        elif count < goal.least:
            detail += ' · ' + ngettext('%d to add', '%d to add',
                                       goal.least - count) \
                % (goal.least - count)
    found = [Finding(fits, text, detail)]

    def tell(those: list[Checked], text: Callable[[int], str],
             detail: str = '') -> None:
        if those:
            found.append(Finding(
                False, text(len(those)) % len(those),
                ' · '.join(p for p in (_numbers(those), detail) if p),
                [p.uuid for p in those]))
    # Translators: these lines are about the photos of a wall.
    tell([p for p in photos if not p.leaves],
         lambda n: ngettext(
             '%d photo stays out', '%d photos stay out', n),
         _('Rejected, removed, or showing someone who asked for '
           'anonymity'))
    tell([p for p in photos if p.leaves and not p.ready],
         lambda n: ngettext(
             '%d photo is not developed', '%d photos are not developed', n),
         _('No JPEG to send'))
    tell([p for p in leaving if p.doubt],
         lambda n: ngettext(
             '%d photo marked “does not fit”',
             '%d photos marked “does not fit”', n))
    tell([p for p in leaving if not p.caption.strip()],
         lambda n: ngettext(
             '%d photo without a caption', '%d photos without a caption', n))
    tell([p for p in leaving if not p.place.strip()],
         lambda n: ngettext(
             '%d photo without a place', '%d photos without a place', n))
    tell([p for p in leaving if not p.captured_at],
         lambda n: ngettext(
             '%d photo without a date', '%d photos without a date', n))
    for index, one in enumerate(leaving):
        for other in leaving[index + 1:]:
            gap = _seconds(one, other)
            if gap is None or gap > ALIKE or one.camera != other.camera \
                    or (one.pair and one.pair == other.pair):
                continue
            found.append(Finding(
                False, _('%(one)02d and %(other)02d may look alike') % {
                    'one': one.number, 'other': other.number},
                ngettext('Taken %d second apart', 'Taken %d seconds apart',
                         round(gap)) % round(gap),
                [one.uuid, other.uuid]))
    tell([p for p in leaving if not p.developed],
         lambda n: ngettext(
             '%d photo as the camera made it',
             '%d photos as the camera made them', n), _('Not retouched'))
    tell([p for p in leaving if p.veiled],
         lambda n: ngettext(
             '%d hard photo', '%d hard photos', n),
         _('Veiled on your screen, not in what is sent'))
    if len(found) == 1:
        found.append(Finding(True, _('Nothing else to look at'), _(
            'Captions, places and dates are there')))
    return found


# -- the dialogs ------------------------------------------------------------

def ask_goal(parent: Gtk.Widget, goal: Goal, heading: str, body: str,
             done: Callable[[Goal], None]) -> Adw.AlertDialog:
    """What the wall is for."""
    dialog = Adw.AlertDialog(heading=heading, body=body)
    rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                       css_classes=['boxed-list'], width_request=420)
    name = Adw.EntryRow(title=_('Name: a contest, a magazine…'))
    name.set_text(goal.name)
    rows.append(name)
    spins = {}
    for key, title, subtitle, step in (
            ('least', _('Photos, at least'), '', 1),
            ('most', _('Photos, at most'), '', 1),
            ('longest', _('Longest side'), _('In pixels'), 100),
            ('megabytes', _('All the files together'),
             _('In megabytes'), 1)):
        row = Adw.SpinRow.new_with_range(0, GOAL_LIMITS[key], step)
        row.set_title(title)
        row.set_subtitle(subtitle)
        row.set_value(getattr(goal, key))
        spins[key] = row
        rows.append(row)
    dialog.set_extra_child(rows)
    dialog.add_response('cancel', _('Cancel'))
    dialog.add_response('ok', _('OK'))
    dialog.set_response_appearance('ok', Adw.ResponseAppearance.SUGGESTED)
    dialog.set_close_response('cancel')

    def answered(_dialog, answer: str) -> None:
        if answer != 'ok':
            return
        chosen = Goal(name.get_text().strip(), **{
            key: int(row.get_value()) for key, row in spins.items()})
        if chosen.most and chosen.least > chosen.most:
            chosen.least, chosen.most = chosen.most, chosen.least
        done(chosen)
    dialog.connect('response', answered)
    dialog.present(parent)
    name.grab_focus()
    return dialog


class ReadyDialog(Adw.Dialog):
    """`show(uuids)` points at photos on the wall, `change()` asks for the
    limits, `send()` prepares the files."""

    def __init__(self, goal: Goal, found: list[Finding], looking: bool,
                 show: Callable[[list[str]], None],
                 change: Callable[[], None], send: Callable[[], None]):
        super().__init__(title=_('Ready to send?'), content_width=520,
                         content_height=620)
        page = Adw.PreferencesPage()
        asked = Adw.PreferencesGroup()
        limits = [count_text(goal)]
        if goal.longest:
            limits.append(_('%d pixels at most') % goal.longest)
        if goal.megabytes:
            limits.append(_('%d MB in all') % goal.megabytes)
        row = Adw.ActionRow(
            title=goal.name or _('What this wall is for'), use_markup=False,
            subtitle=' · '.join(part for part in limits if part)
            or _('No limit yet'))
        row.add_suffix(self._button(_('Change…'), change))
        asked.add(row)
        page.add(asked)
        group = Adw.PreferencesGroup()
        if looking:
            wait = Adw.ActionRow(title=_('Looking for the developed '
                                         'photos…'),
                                 subtitle=_('Open this again in a moment'))
            wait.add_prefix(Adw.Spinner())
            group.add(wait)
        for one in found:
            row = Adw.ActionRow(title=one.title, subtitle=one.detail,
                                use_markup=False)
            row.add_prefix(Gtk.Image(
                icon_name='object-select-symbolic' if one.good
                else 'dialog-warning-symbolic',
                css_classes=['success' if one.good else 'warning']))
            if one.uuids:
                row.add_suffix(self._button(
                    _('Show'), lambda uuids=one.uuids: show(uuids)))
            group.add(row)
        page.add(group)
        button = Gtk.Button(
            label=_('Prepare the files…'), halign=Gtk.Align.CENTER,
            margin_top=10, margin_bottom=10,
            css_classes=['suggested-action', 'pill'],
            tooltip_text=_('In a new folder, numbered in the order of the '
                           'wall, with their captions'))
        button.connect('clicked', lambda _b: (self.close(), send()))
        view = Adw.ToolbarView(content=page,
                               bottom_bar_style=Adw.ToolbarStyle.RAISED)
        view.add_top_bar(Adw.HeaderBar())
        view.add_bottom_bar(button)
        self.set_child(view)

    def _button(self, label: str, callback: Callable[[], None]
                ) -> Gtk.Button:
        button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        button.connect('clicked', lambda _b: (self.close(), callback()))
        return button
