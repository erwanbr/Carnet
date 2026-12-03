# field_dossier.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The field dossier: a reportage on paper, to carry with oneself.

A first page for safety (the travel documents and when they expire,
the check-ins, what to write by hand: embassy, insurance assistance,
who to call…), the programme day by day, a map of the pins and the GPS
track with the list of the pins and their coordinates, the people met
and how to reach them, and pages for notes.

The prudent version is the one to carry where papers may be read by
others: no people's list, the names of the project's people replaced
by their role in every text, the people who asked for anonymity never
named, no document numbers, no GPS track. Drawn with Cairo and Pango;
this module does not import GTK.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from . import documents as docs
from . import geo, locator_map
from .dates import format_date, format_day, format_period
from .db import EVENT, TASK
from .places import pin_category
from .pitch import ACCENT, GREY, INK, Pitch, _height, _text, _Writer

WARNING = (0.75, 0.11, 0.11)
RULE = (0.8, 0.8, 0.8)
PERSONAL = ('passport', 'id_card', 'press_card', 'insurance',
            'vaccination', 'driving_licence')


@dataclass
class Line:
    """Something of the programme."""

    time: str = ''
    title: str = ''
    details: str = ''
    task: bool = False
    done: bool = False


@dataclass
class Day:
    day: date | None
    number: int | None = None
    lines: list[Line] = field(default_factory=list)


@dataclass
class Paper:
    """A travel document as printed."""

    name: str
    number: str = ''
    expires: str = ''
    notes: str = ''
    warning: str = ''
    serious: bool = False


@dataclass
class Place:
    number: int
    title: str
    category: str
    latitude: float
    longitude: float
    notes: str = ''


@dataclass
class Contact:
    name: str
    role: str = ''
    contact: str = ''
    notes: str = ''
    anonymous: bool = False


@dataclass
class Dossier:
    """What the dossier holds, already chosen (and hidden when prudent).
    """

    title: str
    period: str = ''
    places: list[str] = field(default_factory=list)
    author: str = ''
    printed: str = ''
    prudent: bool = False
    papers: list[Paper] = field(default_factory=list)
    checkins: str = ''
    days: list[Day] = field(default_factory=list)
    pins: list[Place] = field(default_factory=list)
    tracks: list[list[tuple[float, float]]] = field(default_factory=list)
    people: list[Contact] = field(default_factory=list)
    map_folder: Path | None = None
    notes_pages: int = 2


# -- what goes in -------------------------------------------------------------

class Redactor:
    """The names of the project's people replaced by their role, in any
    text: for the prudent version."""

    def __init__(self, people: list[tuple[str, str]]):
        swaps: dict[str, str] = {}
        for name, role in people:
            if not name.strip():
                continue
            instead = f'[{role.strip()}]' if role.strip() else '[…]'
            swaps.setdefault(name.strip(), instead)
            # A first or last name alone, written with its capital.
            for part in re.split(r'[\s\-]+', name.strip()):
                if len(part) >= 3 and part[0].isupper():
                    swaps.setdefault(part, instead)
        self.swaps = swaps
        names = sorted(swaps, key=len, reverse=True)
        self.pattern = re.compile(
            r'(?<!\w)(' + '|'.join(re.escape(n) for n in names) + r')(?!\w)'
        ) if names else None

    def __call__(self, text: str) -> str:
        if not text or self.pattern is None:
            return text
        return self.pattern.sub(lambda m: self.swaps[m.group(1)], text)


def coordinates(latitude: float, longitude: float) -> str:
    """'13.2700° N, 2.0800° W': read aloud or typed into a GPS."""
    return (f'{abs(latitude):.4f}° {"N" if latitude >= 0 else "S"}, '
            f'{abs(longitude):.4f}° {"E" if longitude >= 0 else "W"}')


def _time(item) -> str:
    if not item.start_time:
        return ''
    if item.end_time and item.end_time != item.start_time:
        return f'{item.start_time}–{item.end_time}'
    return item.start_time


def gather(db, project, prudent: bool = False,
           models_folder: Path | None = None,
           today: date | None = None) -> Dossier:
    """The dossier of a project, from the database."""
    from .media import author_name
    today = today or date.today()
    people = db.project_people(project.id)
    hide = Redactor([(p['name'], p['role'] or '') for p in people]) \
        if prudent else (lambda text: text)
    dossier = Dossier(
        project.title, format_period(project.start_date, project.end_date),
        list(project.places), author_name(db), format_date(today),
        prudent, map_folder=models_folder)
    # Travel documents: the reporter's own, then the reportage's.
    papers = sorted(db.personal_documents(),
                    key=lambda d: PERSONAL.index(d.kind)
                    if d.kind in PERSONAL else len(PERSONAL))
    papers += db.documents(project.id)
    told = {id(w.document): w for w in docs.warnings(
        papers, project.start_date, project.end_date, today)}
    for paper in papers:
        warning = told.get(id(paper))
        expires = ''
        if paper.expires:
            try:
                expires = format_date(date.fromisoformat(paper.expires))
            except ValueError:
                expires = paper.expires
        dossier.papers.append(Paper(
            docs.title_of(paper), '' if prudent else paper.number, expires,
            hide(paper.notes), warning.text if warning else '',
            bool(warning and warning.serious)))
    if db.get_setting('checkin_enabled') == '1':
        hours = db.get_setting('checkin_hours', '24')
        hours = int(hours) if hours.isdigit() else 24
        dossier.checkins = ngettext(
            'Check in every %d hour with Carnet (“I’m safe”).',
            'Check in every %d hours with Carnet (“I’m safe”).',
            hours) % hours
    # The programme: every day of the reportage, and the others planned.
    items = sorted(db.agenda(project.id), key=lambda i: i.sort_key())
    days: dict[date | None, Day] = {}
    try:
        first = date.fromisoformat(project.start_date or '')
        last = date.fromisoformat(project.end_date or project.start_date)
        if (last - first).days <= 366:
            day = first
            while day <= last:
                days[day] = Day(day, (day - first).days + 1)
                day += timedelta(days=1)
    except ValueError:
        first = last = None
    for item in items:
        if item.kind not in (EVENT, TASK):
            continue
        try:
            when = date.fromisoformat(item.day) if item.day else None
        except ValueError:
            when = None
        if when not in days:
            number = (when - first).days + 1 if first and when and \
                first <= when <= last else None
            days[when] = Day(when, number)
        details = ' · '.join(d for d in (item.location, item.details) if d)
        days[when].lines.append(Line(
            _time(item), hide(item.title), hide(details),
            item.kind == TASK, item.done))
    dossier.days = sorted(days.values(), key=lambda d: (
        d.day is None, d.day or date.min))
    # Pins, numbered as on the map.
    for number, pin in enumerate(db.pins(project.id), start=1):
        dossier.pins.append(Place(
            number, hide(pin.title) or _('Pin %d') % number,
            pin_category(pin.category)[1], pin.latitude, pin.longitude,
            hide(pin.notes)))
    if not prudent:
        for stored in db.files(project.id):
            if not stored.name.lower().endswith('.gpx'):
                continue
            path = db.stored_path(stored)
            if path is None or not path.is_file():
                continue
            try:
                track = geo.read_gpx(path)
            except ValueError:
                continue
            if track.points:
                dossier.tracks.append([(lon, lat) for _t, lat, lon
                                       in track.points])
        for person in people:
            dossier.people.append(Contact(
                person['name'], person['role'] or '', person['contact'],
                person['notes'], bool(person['anonymous'])))
    return dossier


# -- on paper -----------------------------------------------------------------

class _Page:
    """A writer that flows from top to bottom, page after page."""

    def __init__(self, target: Path, dossier: Dossier):
        self.dossier = dossier
        self.w = _Writer(target, Pitch(dossier.title, author=dossier.author))
        self.cr = self.w.cr
        self.y = self.w.margin

    @property
    def left(self) -> float:
        return self.w.margin

    @property
    def width(self) -> float:
        return self.w.inner

    def new_page(self) -> None:
        self.w.next_page()
        self.y = self.w.margin

    def room(self, height: float) -> None:
        """A new page unless `height` still fits."""
        if self.y + height > self.w.bottom and self.y > self.w.margin:
            self.new_page()

    def section(self, text: str) -> None:
        """A part of the dossier, on a new page."""
        if self.y > self.w.margin:
            self.new_page()
        self.y = self.w.heading(text)

    def subheading(self, text: str) -> None:
        self.room(60)
        self.y += _text(self.cr, self.left, self.y, text.upper(), 8,
                        self.width, ACCENT, letters=1.2,
                        weight=_bold()) + 8

    def rule(self, color=RULE) -> None:
        self.cr.set_source_rgb(*color)
        self.cr.set_line_width(0.5)
        self.cr.move_to(self.left, self.y)
        self.cr.line_to(self.left + self.width, self.y)
        self.cr.stroke()


def _bold():
    from gi.repository import Pango
    return Pango.Weight.BOLD


def _cover(p: _Page) -> None:
    d = p.dossier
    cr = p.cr
    overline = _('Field dossier')
    p.y += _text(cr, p.left, p.y, overline.upper(), 8.5, p.width, ACCENT,
                 letters=1.6, weight=_bold()) + 6
    p.y += _text(cr, p.left, p.y, d.title, 24, p.width, weight=_bold(),
                 family='Serif') + 8
    facts = ' · '.join(x for x in (d.period, ', '.join(d.places)) if x)
    if facts:
        p.y += _text(cr, p.left, p.y, facts, 10.5, p.width, GREY) + 4
    who = ' · '.join(x for x in (d.author, _('printed on %s') % d.printed)
                     if x)
    p.y += _text(cr, p.left, p.y, who, 8.5, p.width, GREY) + 22


def _safety(p: _Page) -> None:
    d = p.dossier
    cr = p.cr
    p.subheading(_('Travel documents'))
    if not d.papers:
        p.y += _text(cr, p.left, p.y, _('None noted in Carnet.'), 9,
                     p.width, GREY) + 12
    name_w, number_w = p.width * 0.36, p.width * 0.30
    for paper in d.papers:
        details = ' · '.join(x for x in (paper.warning, paper.notes) if x)
        height = max(14.0, _height(cr, details, 8, name_w + number_w)
                     + 16)
        p.room(height)
        _text(cr, p.left, p.y, paper.name, 9.5, name_w - 8,
              weight=_bold())
        _text(cr, p.left + name_w, p.y,
              paper.number or ('' if d.prudent else '—'), 9.5,
              number_w - 8, family='Monospace')
        expiry = _('until %s') % paper.expires if paper.expires else ''
        _text(cr, p.left + name_w + number_w, p.y, expiry, 9,
              p.width - name_w - number_w,
              WARNING if paper.serious else INK)
        y = p.y + 14
        if details:
            y += _text(cr, p.left, y, details, 8, name_w + number_w,
                       WARNING if paper.warning and paper.serious
                       else GREY)
        p.y = y + 6
        p.rule()
        p.y += 6
    p.y += 10
    if d.checkins:
        p.subheading(_('Check-ins'))
        p.y += _text(cr, p.left, p.y, d.checkins, 9.5, p.width) + 18
    p.subheading(_('In case of emergency'))
    p.y += _text(cr, p.left, p.y, _('To fill in by hand.'), 8, p.width,
                 GREY) + 10
    for label in (_('Embassy or consulate'), _('Insurance assistance'),
                  _('Editor, newsroom'), _('Person to call'),
                  _('Local doctor or hospital'), _('Blood group'),
                  _('Allergies, treatments')):
        p.room(28)
        _text(cr, p.left, p.y, label, 9, p.width * 0.32, GREY)
        cr.set_source_rgb(*RULE)
        cr.set_line_width(0.6)
        cr.set_dash([1.0, 2.5])
        cr.move_to(p.left + p.width * 0.33, p.y + 11)
        cr.line_to(p.left + p.width, p.y + 11)
        cr.stroke()
        cr.set_dash([])
        p.y += 26


def _programme(p: _Page) -> None:
    d = p.dossier
    if not d.days:
        return
    cr = p.cr
    p.section(_('Programme'))
    time_w = 80.0
    for day in d.days:
        if day.day is None:
            title = _('Without a date')
        else:
            title = format_day(day.day).capitalize()
            if day.number is not None:
                title = _('Day %(number)d · %(date)s') % {
                    'number': day.number, 'date': title}
        p.room(40 + 16 * min(2, len(day.lines)))
        p.y += _text(cr, p.left, p.y, title, 10.5, p.width,
                     weight=_bold(), family='Serif') + 5
        if not day.lines:
            p.y += 4
            p.rule()
            p.y += 18
            continue
        for line in day.lines:
            body = line.title
            height = _height(cr, body, 9.5, p.width - time_w) + \
                (_height(cr, line.details, 8, p.width - time_w) + 2
                 if line.details else 0)
            p.room(height + 8)
            if line.task:
                mark = '☑' if line.done else '☐'
                _text(cr, p.left, p.y - 1, mark, 10.5, time_w, GREY)
            else:
                _text(cr, p.left, p.y + 0.5, line.time, 8.5, time_w,
                      ACCENT, family='Monospace')
            y = p.y + _text(cr, p.left + time_w, p.y, body, 9.5,
                            p.width - time_w,
                            GREY if line.done else INK)
            if line.details:
                y += 2 + _text(cr, p.left + time_w, y, line.details, 8,
                               p.width - time_w, GREY)
            p.y = y + 6
        p.y += 4
        p.rule()
        p.y += 12


def _map(p: _Page) -> None:
    d = p.dossier
    if not d.pins and not d.tracks:
        return
    cr = p.cr
    p.section(_('Map'))
    folder = d.map_folder
    if folder is not None and locator_map.available(folder):
        content = locator_map.Content(
            [(pin.longitude, pin.latitude, pin.number) for pin in d.pins],
            d.tracks)
        height = min(p.w.bottom - p.y, p.width * 1.0)
        try:
            locator_map.draw(cr, p.left, p.y, p.width, height, content,
                             folder)
            p.y += height + 16
        except locator_map.MapDataError:
            pass
    if not d.pins:
        return
    p.subheading(_('Pins'))
    number_w, where_w = 26.0, p.width * 0.34
    text_w = p.width - number_w - where_w
    for pin in d.pins:
        details = ' · '.join(x for x in (pin.category, pin.notes) if x)
        height = _height(cr, pin.title, 9.5, text_w - 8) + \
            _height(cr, details, 8, text_w - 8) + 4
        p.room(height + 10)
        _text(cr, p.left, p.y, str(pin.number), 9.5, number_w,
              weight=_bold())
        y = p.y + _text(cr, p.left + number_w, p.y, pin.title, 9.5,
                        text_w - 8, weight=_bold())
        y += 2 + _text(cr, p.left + number_w, y + 2, details, 8,
                       text_w - 8, GREY)
        _text(cr, p.left + number_w + text_w, p.y,
              coordinates(pin.latitude, pin.longitude), 8.5, where_w,
              family='Monospace')
        p.y = max(y, p.y + 14) + 6
        p.rule()
        p.y += 6


def _people(p: _Page) -> None:
    d = p.dossier
    if not d.people:
        return
    cr = p.cr
    p.section(_('People'))
    name_w = p.width * 0.36
    for person in d.people:
        right = '\n'.join(x for x in (person.contact, person.notes) if x)
        height = max(_height(cr, person.name, 9.5, name_w - 8) +
                     _height(cr, person.role, 8, name_w - 8),
                     _height(cr, right, 9, p.width - name_w))
        p.room(height + 22)
        y = p.y + _text(cr, p.left, p.y, person.name, 9.5, name_w - 8,
                        weight=_bold())
        if person.role:
            y += _text(cr, p.left, y + 1, person.role, 8, name_w - 8,
                       GREY) + 1
        if person.anonymous:
            y += 2 + _text(cr, p.left, y + 2, '⚠ ' + _(
                'Asked for anonymity'), 8, name_w - 8, WARNING,
                weight=_bold())
        y2 = p.y + _text(cr, p.left + name_w, p.y, right, 9,
                         p.width - name_w)
        p.y = max(y, y2) + 8
        p.rule()
        p.y += 8


def _notes(p: _Page) -> None:
    cr = p.cr
    for index in range(p.dossier.notes_pages):
        p.section(_('Notes')) if index == 0 else p.new_page()
        cr.set_source_rgb(*RULE)
        cr.set_line_width(0.4)
        y = p.y + 4
        while y < p.w.bottom:
            cr.move_to(p.left, y)
            cr.line_to(p.left + p.width, y)
            cr.stroke()
            y += 22


def write_dossier(target: Path, dossier: Dossier,
                  progress: Callable[[float], None] = lambda _f: None,
                  ) -> int:
    """Write the PDF; returns its number of pages."""
    partial = target.with_name(f'.{target.name}.part')
    try:
        page = _Page(partial, dossier)
        _cover(page)
        _safety(page)
        progress(0.2)
        _programme(page)
        progress(0.4)
        _map(page)
        progress(0.8)
        _people(page)
        _notes(page)
        pages = page.w.page
        page.w.finish()
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    progress(1.0)
    return pages
