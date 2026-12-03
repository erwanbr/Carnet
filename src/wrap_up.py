# wrap_up.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The wrap-up of a reportage: what it gave, in a PDF to keep.

A cover with the figures of the whole reportage (days, photos kept,
videos and sounds, interviews, people, kilometres, spending), a map of
where each day was spent with the GPS track, then the reportage day by
day (its best photos, figures, places, people, notes), the people met,
the interviews and the budget. For the reporter's archive, the
accounts of a newsroom, the application for a grant. Drawn with Cairo
and Pango; this module does not import GTK.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path
from statistics import median

import cairo
from gi.repository import GLib

from . import budget, geo, locator_map
from .dates import format_date, format_day, format_period, upper_first
from .day_report import report as day_report
from .db import AUDIO, EXPENSE, PHOTO, VIDEO
from .pitch import ACCENT, GREY, INK, Pitch, _height, _Image, _text, _Writer

WARNING = (0.75, 0.11, 0.11)
RULE = (0.82, 0.82, 0.82)
BEST = 4                        # photos shown for each day


@dataclass
class DayPage:
    day: date
    number: int | None
    places: list[str] = field(default_factory=list)
    figures: list[str] = field(default_factory=list)
    photos: list[Path] = field(default_factory=list)
    people: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    where: tuple[float, float] | None = None     # lon, lat


@dataclass
class Met:
    name: str
    role: str = ''
    media: int = 0
    anonymous: bool = False


@dataclass
class Interview:
    name: str
    day: str = ''
    length: str = ''
    language: str = ''
    speakers: list[str] = field(default_factory=list)
    opening: str = ''


@dataclass
class Spending:
    currency: str               # the reference currency
    lines: list[tuple[str, str]] = field(default_factory=list)
    total: str = ''
    income: str = ''
    by_currency: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


@dataclass
class WrapUp:
    title: str
    period: str = ''
    places: list[str] = field(default_factory=list)
    author: str = ''
    printed: str = ''
    cover: Path | None = None
    figures: list[tuple[str, str]] = field(default_factory=list)
    days: list[DayPage] = field(default_factory=list)
    tracks: list[list[tuple[float, float]]] = field(default_factory=list)
    people: list[Met] = field(default_factory=list)
    interviews: list[Interview] = field(default_factory=list)
    spending: Spending | None = None
    map_folder: Path | None = None


def length(seconds: float) -> str:
    """'1 h 05' or '3 min 20'."""
    seconds = round(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f'{hours} h {minutes:02d}'
    return f'{minutes} min {seconds:02d}' if minutes else f'{seconds} s'


# -- what goes in -------------------------------------------------------------

def _tracks(db, project) -> list[geo.Track]:
    found = []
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
            found.append(track)
    return found


def _picture(db, item, roots, paths) -> Path | None:
    """A small picture of a media: its thumbnail, made if needed."""
    from . import thumbnails
    folder = db.thumbnails_dir
    found = thumbnails.thumbnail_file(folder, item.uuid)
    if found is None:
        source = db.locate(item, roots, paths)
        if source is not None and source.is_file():
            found = thumbnails.make_thumbnail(source, item.kind, folder,
                                              item.uuid)
    return found


def gather(db, project, models_folder: Path | None = None,
           today: date | None = None) -> WrapUp:
    """The wrap-up of a project, from the database."""
    from .media import author_name
    today = today or date.today()
    media = db.media(project.id)
    people = {p['id']: p for p in db.project_people(project.id)}
    names = {pid: p['name'] for pid, p in people.items()}
    transactions = db.transactions(project.id)
    notes = db.notes(project.id)
    agenda = db.agenda(project.id)
    transcripts = db.transcripts(project.id)
    tracks = _tracks(db, project)
    points = [p for t in tracks for p in t.points]
    stars = db.get_setting(f'deliver_stars:{project.uuid}', '3')
    kept_from = int(stars) if stars.isdigit() and int(stars) > 0 else 3
    roots = db.kind_roots(project.uuid)
    paths = db.media_paths(media)
    cover = Path(project.cover_path) if project.cover_path else None
    wrap = WrapUp(project.title,
                  format_period(project.start_date, project.end_date),
                  list(project.places), author_name(db),
                  format_date(today),
                  cover if cover is not None and cover.is_file() else None,
                  tracks=[[(lon, lat) for _t, lat, lon in t.points]
                          for t in tracks],
                  map_folder=models_folder)
    # The days: those of the reportage, and any other that gave media.
    days = {m.day for m in media if len(m.day) == 10}
    try:
        first = date.fromisoformat(project.start_date or '')
        last = date.fromisoformat(project.end_date or '') \
            if project.end_date else max(
                [first] + [date.fromisoformat(d) for d in days])
        day = first
        while day <= last and (day - first).days <= 366:
            days.add(day.isoformat())
            day += timedelta(days=1)
    except ValueError:
        first = last = None
    transcribed = {t.media_uuid for t in transcripts if t.parts()}
    total_km = 0.0
    for iso in sorted(days):
        found = day_report(iso, media, transactions, notes, names, points,
                           transcribed, kept_from, BEST)
        when = date.fromisoformat(iso)
        events = [i.title for i in agenda if i.day == iso and i.title]
        if found.empty and not events:
            continue
        number = (when - first).days + 1 if first and last and \
            first <= when <= last else None
        page = DayPage(when, number, found.places, people=found.people,
                       notes=found.notes, events=events)
        total_km += found.km
        figures = []
        if found.photos:
            figures.append(ngettext('%d photo', '%d photos', found.photos)
                           % found.photos + (
                               ' (' + ngettext('%d kept', '%d kept',
                                               found.kept) % found.kept
                               + ')' if found.kept else ''))
        if found.videos:
            figures.append(ngettext('%d video', '%d videos', found.videos)
                           % found.videos
                           + f' ({length(found.video_seconds)})')
        if found.sounds:
            figures.append(ngettext('%d sound', '%d sounds', found.sounds)
                           % found.sounds
                           + f' ({length(found.sound_seconds)})')
        if found.km >= 0.1:
            figures.append(_('%s km') % f'{found.km:.0f}')
        for currency, cents in found.spent.items():
            figures.append(_('%s spent') % budget.format_amount(cents,
                                                                currency))
        page.figures = figures
        # The best photos of the day, then the others (never rejected).
        chosen = list(found.best)
        if len(chosen) < BEST:
            chosen += sorted((m for m in media if m.day == iso
                              and m.kind == PHOTO and m.rating == 0),
                             key=lambda m: m.captured_at)[
                                 :BEST - len(chosen)]
        for item in chosen:
            picture = _picture(db, item, roots, paths)
            if picture is not None:
                page.photos.append(picture)
        located = [(m.longitude, m.latitude) for m in media
                   if m.day == iso and m.latitude is not None
                   and m.longitude is not None]
        if not located:
            located = [(lon, lat) for t, lat, lon in points
                       if t.astimezone().date().isoformat() == iso]
        if located:
            page.where = (median(p[0] for p in located),
                          median(p[1] for p in located))
        wrap.days.append(page)
    # The figures of the whole reportage.
    photos = [m for m in media if m.kind == PHOTO]
    videos = [m for m in media if m.kind == VIDEO]
    sounds = [m for m in media if m.kind == AUDIO]
    kept = sum(1 for m in photos if m.rating >= kept_from)
    count = (last - first).days + 1 if first and last else len(wrap.days)
    figures = [(str(count), ngettext('day', 'days', count)),
               (str(len(photos)), ngettext('photo', 'photos', len(photos)))]
    if kept:
        figures.append((str(kept), ngettext('photo kept', 'photos kept',
                                            kept)))
    if videos:
        figures.append((length(sum(m.duration for m in videos)),
                        ngettext('of video', 'of videos', len(videos))))
    if sounds:
        figures.append((length(sum(m.duration for m in sounds)),
                        _('of sound')))
    if transcribed:
        figures.append((str(len(transcribed)), ngettext(
            'interview transcribed', 'interviews transcribed',
            len(transcribed))))
    seen = {pid for m in media for pid in m.people}
    if people:
        met = len(seen & set(people)) or len(people)
        figures.append((str(met), ngettext('person met', 'people met',
                                           met)))
    if total_km >= 1:
        figures.append((f'{total_km:.0f}', _('km travelled')))
    # Spending, in the project's currency.
    totals = budget.summarize(transactions)
    if totals:
        reference = budget.default_reference(
            project.currency, db.get_setting('default_currency'), totals)
        rates = project.exchange_rates or {}
        converted = budget.convert(totals, reference, rates)
        spending = Spending(reference, missing=converted.missing)
        categories: dict[str, int] = {}
        for total in totals:
            for (kind, category), cents in total.by_category.items():
                if kind != EXPENSE:
                    continue
                amount = budget.convert_amount(cents, total.currency,
                                               reference, rates)
                if amount is not None:
                    label = budget.category_label(kind, category)
                    categories[label] = categories.get(label, 0) + amount
        spending.lines = [(label, budget.format_amount(cents, reference))
                          for label, cents in sorted(
                              categories.items(), key=lambda c: -c[1])]
        spending.total = budget.format_amount(converted.expenses, reference)
        if converted.income:
            spending.income = budget.format_amount(converted.income,
                                                   reference)
        if len(totals) > 1:
            spending.by_currency = [
                budget.format_amount(t.expenses, t.currency)
                for t in totals if t.expenses]
        if converted.expenses:
            figures.append((spending.total, _('spent')))
        wrap.spending = spending
    wrap.figures = figures
    # The people met, those seen most first.
    counts = {pid: sum(1 for m in media if pid in m.people)
              for pid in people}
    for pid, person in sorted(people.items(),
                              key=lambda p: (-counts[p[0]], p[1]['name'])):
        wrap.people.append(Met(person['name'], person['role'] or '',
                               counts[pid], bool(person['anonymous'])))
    # The interviews.
    by_uuid = {m.uuid: m for m in media}
    from .translation import language_label
    for transcript in transcripts:
        item = by_uuid.get(transcript.media_uuid)
        parts = transcript.parts()
        if item is None or not parts:
            continue
        speakers = []
        try:
            data = json.loads(transcript.speakers) if transcript.speakers \
                else {}
            speakers = sorted({str(n) for n in
                               (data.get('names') or {}).values() if n})
        except (ValueError, AttributeError):
            pass
        opening = ' '.join(text.strip() for _s, _e, text in parts[:3])
        if len(opening) > 220:
            opening = opening[:219].rsplit(' ', 1)[0] + '…'
        day = ''
        if len(item.day) == 10:
            day = format_date(date.fromisoformat(item.day))
        wrap.interviews.append(Interview(
            item.original_name or Path(item.rel_path).name, day,
            length(item.duration or parts[-1][1] / 1000),
            language_label(transcript.language)
            if transcript.language else '', speakers, opening))
    wrap.interviews.sort(key=lambda i: i.day)
    return wrap


# -- on paper -----------------------------------------------------------------

class _Flow:
    def __init__(self, target: Path, wrap: WrapUp):
        self.wrap = wrap
        self.w = _Writer(target, Pitch(wrap.title, author=wrap.author))
        self.cr = self.w.cr
        self.y = self.w.margin
        self.images: dict[Path, _Image | None] = {}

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
        if self.y + height > self.w.bottom and self.y > self.w.margin:
            self.new_page()

    def section(self, text: str) -> None:
        if self.y > self.w.margin:
            self.new_page()
        self.y = self.w.heading(text)

    def rule(self) -> None:
        self.cr.set_source_rgb(*RULE)
        self.cr.set_line_width(0.5)
        self.cr.move_to(self.left, self.y)
        self.cr.line_to(self.left + self.width, self.y)
        self.cr.stroke()

    def image(self, path: Path) -> _Image | None:
        if path not in self.images:
            try:
                self.images[path] = _Image(path)
            except (GLib.Error, cairo.Error):
                self.images[path] = None
        return self.images[path]


def _cover(f: _Flow) -> None:
    wrap, cr = f.wrap, f.cr
    f.y += _text(cr, f.left, f.y, _('Wrap-up').upper(), 8.5, f.width,
                 ACCENT, letters=1.6, weight=_bold_weight()) + 6
    f.y += _text(cr, f.left, f.y, wrap.title, 26, f.width,
                 weight=_bold_weight(), family='Serif') + 8
    facts = ' · '.join(x for x in (wrap.period, ', '.join(wrap.places))
                       if x)
    if facts:
        f.y += _text(cr, f.left, f.y, facts, 10.5, f.width, GREY) + 4
    who = ' · '.join(x for x in (wrap.author,
                                 _('printed on %s') % wrap.printed) if x)
    f.y += _text(cr, f.left, f.y, who, 8.5, f.width, GREY) + 18
    cover = wrap.cover or next(
        (p for d in wrap.days for p in d.photos), None)
    image = f.image(cover) if cover is not None else None
    if image is not None:
        height = f.width * 0.56
        image.fill(cr, f.left, f.y, f.width, height)
        f.y += height + 24
    # The figures, four by line.
    columns = 4
    cell = f.width / columns
    for index, (value, label) in enumerate(wrap.figures):
        column = index % columns
        if column == 0 and index:
            f.y += 58
        x = f.left + column * cell
        cr.set_source_rgb(*ACCENT)
        cr.rectangle(x, f.y, 18, 2)
        cr.fill()
        _text(cr, x, f.y + 8, value, 17, cell - 10, INK,
              weight=_bold_weight(), family='Serif')
        _text(cr, x, f.y + 32, label, 8.5, cell - 10, GREY)
    f.y += 70


def _map(f: _Flow) -> None:
    wrap = f.wrap
    located = [d for d in wrap.days if d.where is not None]
    if not located and not wrap.tracks:
        return
    folder = wrap.map_folder
    if folder is None or not locator_map.available(folder):
        return
    f.section(_('Where'))
    points = [(d.where[0], d.where[1], d.number or 0) for d in located
              if d.number is not None]
    height = min(f.w.bottom - f.y - 30, f.width * 1.15)
    try:
        locator_map.draw(f.cr, f.left, f.y, f.width, height,
                         locator_map.Content(points, wrap.tracks), folder)
    except locator_map.MapDataError:
        return
    f.y += height + 10
    if points:
        _text(f.cr, f.left, f.y, _('The numbers are the days of the '
                                   'reportage.'), 8, f.width, GREY)


def _days(f: _Flow) -> None:
    wrap, cr = f.wrap, f.cr
    if not wrap.days:
        return
    f.section(_('Day by day'))
    gap = 6.0
    side = (f.width - gap * (BEST - 1)) / BEST
    for page in wrap.days:
        title = upper_first(format_day(page.day))
        if page.number is not None:
            title = _('Day %(number)d · %(date)s') % {
                'number': page.number, 'date': title}
        lines = [' · '.join(page.figures)]
        if page.places:
            lines.append(_('Places: %s') % ', '.join(page.places))
        if page.people:
            lines.append(_('People: %s') % ', '.join(page.people))
        if page.events:
            lines.append(_('Agenda: %s') % ', '.join(page.events))
        if page.notes:
            lines.append(_('Notes: %s') % ', '.join(page.notes))
        text = '\n'.join(line for line in lines if line)
        height = 22 + _height(cr, text, 8.5, f.width, spacing=1.15) + \
            (side + 10 if page.photos else 0)
        f.room(height + 16)
        f.y += _text(cr, f.left, f.y, title, 11.5, f.width,
                     weight=_bold_weight(), family='Serif') + 6
        if page.photos:
            for index, path in enumerate(page.photos[:BEST]):
                image = f.image(path)
                if image is None:
                    continue
                image.fill(cr, f.left + index * (side + gap), f.y, side,
                           side)
            f.y += side + 10
        f.y += _text(cr, f.left, f.y, text, 8.5, f.width, INK,
                     spacing=1.15) + 12
        f.rule()
        f.y += 14


def _people(f: _Flow) -> None:
    wrap, cr = f.wrap, f.cr
    if not wrap.people:
        return
    f.section(_('People met'))
    for person in wrap.people:
        f.room(30)
        _text(cr, f.left, f.y, person.name, 9.5, f.width * 0.4,
              weight=_bold_weight())
        _text(cr, f.left + f.width * 0.4, f.y, person.role, 9,
              f.width * 0.35, GREY)
        seen = ngettext('in %d media', 'in %d media', person.media) \
            % person.media if person.media else ''
        _text(cr, f.left + f.width * 0.75, f.y, seen, 9, f.width * 0.25,
              GREY)
        f.y += 15
        if person.anonymous:
            f.y += _text(cr, f.left, f.y, '⚠ ' + _('Asked for anonymity'),
                         8, f.width, WARNING, weight=_bold_weight()) + 2
        f.y += 4
        f.rule()
        f.y += 7


def _interviews(f: _Flow) -> None:
    wrap, cr = f.wrap, f.cr
    if not wrap.interviews:
        return
    f.section(_('Interviews'))
    for interview in wrap.interviews:
        facts = ' · '.join(x for x in (
            interview.day, interview.length, interview.language,
            ', '.join(interview.speakers)) if x)
        # Translators: a quotation of an interview.
        opening = _('“%s”') % interview.opening if interview.opening \
            else ''
        height = 16 + _height(cr, facts, 8.5, f.width) + \
            _height(cr, opening, 9, f.width, italic=True)
        f.room(height + 16)
        f.y += _text(cr, f.left, f.y, interview.name, 9.5, f.width,
                     weight=_bold_weight()) + 2
        f.y += _text(cr, f.left, f.y, facts, 8.5, f.width, GREY) + 4
        f.y += _text(cr, f.left, f.y, opening, 9, f.width, INK,
                     italic=True) + 10
        f.rule()
        f.y += 10


def _spending(f: _Flow) -> None:
    wrap, cr = f.wrap, f.cr
    spending = wrap.spending
    if spending is None or not spending.lines:
        return
    f.section(_('Budget'))
    for label, amount in spending.lines:
        f.room(20)
        _text(cr, f.left, f.y, label, 9.5, f.width * 0.6)
        _text(cr, f.left, f.y, amount, 9.5, f.width, INK,
              align=_right())
        f.y += 16
        f.rule()
        f.y += 4
    f.y += 4
    _text(cr, f.left, f.y, _('Total spent'), 10.5, f.width * 0.6,
          weight=_bold_weight())
    _text(cr, f.left, f.y, spending.total, 10.5, f.width, INK,
          align=_right(), weight=_bold_weight())
    f.y += 22
    more = []
    if spending.income:
        more.append(_('Received: %s') % spending.income)
    if spending.by_currency:
        more.append(_('Paid in: %s') % ', '.join(spending.by_currency))
    if spending.missing:
        more.append(_('Not counted, without a rate: %s')
                    % ', '.join(spending.missing))
    if more:
        f.y += _text(cr, f.left, f.y, '\n'.join(more), 8.5, f.width, GREY,
                     spacing=1.2)


def _right():
    from gi.repository import Pango
    return Pango.Alignment.RIGHT


def _bold_weight():
    from gi.repository import Pango
    return Pango.Weight.BOLD


def write_wrap_up(target: Path, wrap: WrapUp,
                  progress: Callable[[float], None] = lambda _f: None,
                  ) -> int:
    """Write the PDF; returns its number of pages."""
    partial = target.with_name(f'.{target.name}.part')
    try:
        flow = _Flow(partial, wrap)
        _cover(flow)
        progress(0.1)
        _map(flow)
        progress(0.3)
        _days(flow)
        progress(0.8)
        _people(flow)
        _interviews(flow)
        _spending(flow)
        pages = flow.w.page
        flow.w.finish()
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    progress(1.0)
    return pages
