# dates.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Field work dates as shown in the interface (localised).

The database and the command line keep ISO dates; these helpers only
format them for people. Month names follow the locale (LC_TIME), and the
order of day, month and year is a translatable string. Captions have a
language of their own (see `caption_date`), whatever the locales installed.
"""

from __future__ import annotations

from datetime import date
from gettext import gettext as _

# How a day is written in each language a caption may be in (words of the
# Unicode CLDR); most say '3 déc. 2026'.
_DAY = '{d} {m} {y}'
_DAYS = {
    'pt': '{d} de {m} de {y}',
    'de': '{d}. {m} {y}',
    'he': '{d} ב{m} {y}',
    'zh': '{y}年{n}月{d}日',
    'ja': '{y}年{n}月{d}日',
    'ko': '{y}년 {n}월 {d}일'}
_MONTHS = {
    'fr': 'janv.,févr.,mars,avr.,mai,juin,juil.,août,sept.,oct.,nov.,'
          'déc.',
    'en': 'Jan,Feb,Mar,Apr,May,Jun,Jul,Aug,Sep,Oct,Nov,Dec',
    'es': 'ene,feb,mar,abr,may,jun,jul,ago,sept,oct,nov,dic',
    'de': 'Jan.,Feb.,März,Apr.,Mai,Juni,Juli,Aug.,Sept.,Okt.,Nov.,Dez.',
    'it': 'gen,feb,mar,apr,mag,giu,lug,ago,set,ott,nov,dic',
    'pt': 'jan.,fev.,mar.,abr.,mai.,jun.,jul.,ago.,set.,out.,nov.,dez.',
    'ar': 'يناير,فبراير,مارس,أبريل,مايو,يونيو,يوليو,أغسطس,سبتمبر,'
          'أكتوبر,نوفمبر,ديسمبر',
    'uk': 'січ.,лют.,бер.,квіт.,трав.,черв.,лип.,серп.,вер.,жовт.,'
          'лист.,груд.',
    'ru': 'янв.,февр.,мар.,апр.,мая,июн.,июл.,авг.,сент.,окт.,нояб.,'
          'дек.',
    'nl': 'jan,feb,mrt,apr,mei,jun,jul,aug,sep,okt,nov,dec',
    'pl': 'sty,lut,mar,kwi,maj,cze,lip,sie,wrz,paź,lis,gru',
    'tr': 'Oca,Şub,Mar,Nis,May,Haz,Tem,Ağu,Eyl,Eki,Kas,Ara',
    'fa': 'ژانویه,فوریه,مارس,آوریل,مه,ژوئن,ژوئیه,اوت,سپتامبر,اکتبر,'
          'نوامبر,دسامبر',
    'he': 'ינו׳,פבר׳,מרץ,אפר׳,מאי,יוני,יולי,אוג׳,ספט׳,אוק׳,נוב׳,דצמ׳',
    'hi': 'जन॰,फ़र॰,मार्च,अप्रैल,मई,जून,जुल॰,अग॰,सित॰,अक्टू॰,नव॰,दिस॰',
    'sw': 'Jan,Feb,Mac,Apr,Mei,Jun,Jul,Ago,Sep,Okt,Nov,Des',
    'ca': 'de gen.,de febr.,de març,d’abr.,de maig,de juny,de jul.,'
          'd’ag.,de set.,d’oct.,de nov.,de des.',
    'el': 'Ιαν,Φεβ,Μαρ,Απρ,Μαΐ,Ιουν,Ιουλ,Αυγ,Σεπ,Οκτ,Νοε,Δεκ',
    'ro': 'ian.,feb.,mar.,apr.,mai,iun.,iul.,aug.,sept.,oct.,nov.,dec.'}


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


def caption_date(day: date, language: str) -> str:
    """'3 déc. 2026' in the language of a code ('fr'), without its
    locale; as the interface writes it for a language not known here."""
    if language not in _MONTHS and language not in _DAYS:
        return format_date(day)
    months = _MONTHS.get(language, ',' * 11).split(',')
    number = '1er' if language == 'fr' and day.day == 1 else day.day
    return _DAYS.get(language, _DAY).format(
        d=number, m=months[day.month - 1], n=day.month, y=day.year)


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


def upper_first(text: str) -> str:
    """'Jeudi 3 décembre' from 'jeudi 3 décembre', leaving the rest as
    it is (str.capitalize would make 'Thursday 3 december')."""
    return text[:1].upper() + text[1:]


def format_day(day: date) -> str:
    """'Tuesday 2 December', to head the agenda of a day."""
    # Translators: strftime format of a day heading; %A is the weekday,
    # %-d the day without a leading zero, %B the month name.
    return day.strftime(_('%A %-d %B'))


def format_month(day: date) -> str:
    """'December 2026', at the top of the calendar."""
    # Translators: strftime format of a month and its year.
    return upper_first(day.strftime(_('%B %Y')))


def day_number(day: str | date | None, start_iso: str | None) -> int | None:
    """The day of the reportage (1 for the start), or None before it."""
    first = _parse(start_iso)
    if isinstance(day, str):
        day = _parse(day)
    if first is None or day is None or day < first:
        return None
    return (day - first).days + 1


def parse_time(text: str) -> str | None:
    """'9', '9h30', '9:30', '0930' or '21.05' -> 'HH:MM'; None if empty.

    Raises ValueError when the text is not a time of day.
    """
    text = text.strip().lower().replace(' ', '')
    if not text:
        return None
    for separator in ('h', ':', '.'):
        if separator in text:
            hours, _sep, minutes = text.partition(separator)
            break
    else:
        hours, minutes = (text[:-2], text[-2:]) if len(text) > 2 else (
            text, '')
    if not hours.isdigit() or (minutes and not minutes.isdigit()):
        raise ValueError(f'not a time: {text!r}')
    hour, minute = int(hours), int(minutes or 0)
    if hour > 23 or minute > 59 or len(minutes) == 1:
        raise ValueError(f'not a time: {text!r}')
    return f'{hour:02d}:{minute:02d}'


def week_start() -> int:
    """First day of the week for the calendar: 0 for Monday, 6 for Sunday.
    """
    # Translators: first day of the week in calendars: 0 for Monday,
    # 6 for Sunday. Do not translate the words, only the number.
    value = _('calendar:week_start:0').rpartition(':')[2]
    return int(value) % 7 if value.isdigit() else 0


def default_day(start_iso: str | None, end_iso: str | None,
                today: date | None = None) -> date:
    """The day to show first: today during the reportage (or when it has
    no dates), otherwise its first day."""
    today = today or date.today()
    start, end = _parse(start_iso), _parse(end_iso)
    if start is None or start <= today <= (end or today):
        return today
    return start


def day_label(day: str | None, start_iso: str | None,
              end_iso: str | None) -> str:
    """'Day 3 · 2 Dec' within the reportage, '2 Dec' outside, 'No Date'."""
    if not day:
        return _('No date')
    when = date.fromisoformat(day)
    label = format_date(when, with_year=when.year != date.today().year)
    number = day_number(day, start_iso)
    if number is not None and (not end_iso or day <= end_iso):
        label = _('Day %(number)d · %(date)s') % {
            'number': number, 'date': label}
    return label
