# dates.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Field work dates as shown in the interface (localised).

The database and the command line keep ISO dates; these helpers only
format them for people. Month names follow the locale (LC_TIME), and the
order of day, month and year is a translatable string.
"""

from __future__ import annotations

from datetime import date
from gettext import gettext as _


def _parse(iso: str | None) -> date | None:
    try:
        return date.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def format_date(day: date, with_year: bool = True) -> str:
    """'20 Nov 2026' (or '20 Nov'), in the order and words of the locale."""
    # Translators: strftime format of a day; %-d is the day without a
    # leading zero, %b the abbreviated month name, %Y the year.
    pattern = _('%-d %b %Y') if with_year else _('%-d %b')
    return day.strftime(pattern)


def format_period(start_iso: str | None, end_iso: str | None) -> str:
    """The field work period, e.g. '10 Jan → 20 Jan 2026'; '' if undated."""
    start, end = _parse(start_iso), _parse(end_iso)
    if start and end and end != start:
        first = format_date(start, with_year=start.year != end.year)
        return f'{first} → {format_date(end)}'
    single = start or end
    return format_date(single) if single else ''


def year_span(start_iso: str | None, end_iso: str | None) -> str:
    """'2026', or '2025–2026' for a period over several years."""
    start, end = _parse(start_iso), _parse(end_iso)
    years = sorted({d.year for d in (start, end) if d})
    if not years:
        return ''
    if len(years) == 1:
        return str(years[0])
    return f'{years[0]}–{years[-1]}'
