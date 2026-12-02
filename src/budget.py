# budget.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Budget of a project: categories, amounts, totals and CSV export.

Amounts are integers in minor units (cents). Totals are kept per currency:
a reporter abroad pays in local money, and Carnet does not convert it.
This module does not import GTK.
"""

from __future__ import annotations

import csv
import io
import json
import locale
import re
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from gettext import gettext as _
from pathlib import Path

from .db import EXPENSE, INCOME, Transaction


def N_(message: str) -> str:  # noqa: N802
    """Mark a string for translation without translating it yet."""
    return message


# Stored key -> label. Keys are stored in the database: never rename one.
EXPENSE_CATEGORIES = {
    'transport': N_('Transport'),
    'food': N_('Food'),
    'lodging': N_('Lodging'),
    'rental': N_('Rental'),
    'equipment': N_('Equipment'),
    'supplies': N_('Shopping & Supplies'),
    'fixer': N_('Fixer & Translation'),
    'communication': N_('Phone & Internet'),
    'fees': N_('Fees & Visas'),
    'other': N_('Other'),
}
INCOME_CATEGORIES = {
    'sale': N_('Sale'),
    'commission': N_('Commission'),
    'crowdfunding': N_('Crowdfunding'),
    'grant': N_('Grant'),
    'other': N_('Other'),
}
CATEGORIES = {EXPENSE: EXPENSE_CATEGORIES, INCOME: INCOME_CATEGORIES}

DEFAULT_CURRENCY = 'EUR'
SYMBOLS = {'EUR': '€', 'USD': '$', 'GBP': '£', 'JPY': '¥', 'XOF': 'FCFA',
           'XAF': 'FCFA', 'ILS': '₪', 'UAH': '₴', 'INR': '₹', 'TRY': '₺'}
# Currencies without cents in everyday use: shown without decimals.
ZERO_DECIMALS = frozenset({
    'BIF', 'CLP', 'DJF', 'GNF', 'ISK', 'JPY', 'KMF', 'KRW', 'PYG', 'RWF',
    'UGX', 'VND', 'VUV', 'XAF', 'XOF', 'XPF'})

_CURRENCY_RE = re.compile(r'[A-Z]{3}')
_SPACES = '   \''


def category_label(kind: str, category: str) -> str:
    """The translated name of a category (the key itself if unknown)."""
    label = CATEGORIES.get(kind, {}).get(category)
    return _(label) if label else category


def is_currency(code: str) -> bool:
    """Whether `code` looks like an ISO 4217 code (three letters)."""
    return bool(_CURRENCY_RE.fullmatch(code))


def parse_amount(text: str) -> int | None:
    """Read an amount typed by a person; returns cents, None if invalid.

    Accepts '12', '12.5', '12,50', '1 234,56', '1,234.56', '1.234,56':
    the last separator followed by one or two digits is the decimal one.
    Negative amounts are refused: the kind of the line gives the sign.
    """
    text = ''.join(ch for ch in text.strip() if ch not in _SPACES)
    for symbol in sorted(SYMBOLS.values(), key=len, reverse=True):
        text = text.replace(symbol, '')
    if not text or not re.fullmatch(r'[\d.,]+', text):
        return None
    decimals = ''
    position = max(text.rfind(','), text.rfind('.'))
    if position >= 0 and 1 <= len(text) - position - 1 <= 2:
        decimals = text[position + 1:]
        text = text[:position]
    whole = text.replace(',', '').replace('.', '')
    if not whole and not decimals:
        return None
    return int(whole or '0') * 100 + int(decimals.ljust(2, '0') or '0')


def format_number(cents: int, decimals: bool = True,
                  point: str | None = None, thousands: str | None = None,
                  ) -> str:
    """'1 234,56' with the separators of the locale (LC_NUMERIC)."""
    if point is None or thousands is None:
        conventions = locale.localeconv()
        point = point if point is not None else (
            conventions['decimal_point'] or '.')
        thousands = thousands if thousands is not None else (
            conventions['thousands_sep'])
    sign = '-' if cents < 0 else ''
    cents = abs(cents)
    if not decimals:
        cents = (cents + 50) // 100 * 100
    whole = f'{cents // 100:,}'.replace(',', thousands or '')
    text = f'{sign}{whole}'
    if decimals:
        text += f'{point}{cents % 100:02d}'
    return text


def format_amount(cents: int, currency: str, **separators) -> str:
    """'1 234,56 €': the amount with the symbol (or code) of its currency.
    """
    number = format_number(cents, currency not in ZERO_DECIMALS,
                           **separators)
    # Translators: an amount of money; {amount} is the number and
    # {currency} the symbol or code, e.g. '12.50 €' or '€12.50'.
    return _('{amount} {currency}').format(
        amount=number, currency=SYMBOLS.get(currency, currency))


@dataclass
class Totals:
    """What was spent and earned in one currency."""

    currency: str
    expenses: int = 0
    income: int = 0
    # (kind, category) -> amount
    by_category: dict[tuple[str, str], int] = field(default_factory=dict)

    @property
    def balance(self) -> int:
        return self.income - self.expenses


def summarize(transactions: Iterable[Transaction]) -> list[Totals]:
    """Totals per currency, the currency with the most lines first."""
    totals: dict[str, Totals] = {}
    counts: dict[str, int] = {}
    for line in transactions:
        total = totals.setdefault(line.currency, Totals(line.currency))
        counts[line.currency] = counts.get(line.currency, 0) + 1
        if line.kind == INCOME:
            total.income += line.amount
        else:
            total.expenses += line.amount
        key = (line.kind, line.category)
        total.by_category[key] = total.by_category.get(key, 0) + line.amount
    return sorted(totals.values(),
                  key=lambda t: (-counts[t.currency], t.currency))


def export_csv(transactions: Iterable[Transaction], dest: str | Path) -> int:
    """Write the budget lines as CSV (for a spreadsheet); returns the count.

    Amounts are signed (expenses negative), with a dot as decimal point.
    """
    count = 0
    with open(dest, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle)
        writer.writerow([_('Date'), _('Type'), _('Category'), _('Label'),
                         _('Amount'), _('Currency'), _('Notes')])
        for line in transactions:
            kind = _('Income') if line.kind == INCOME else _('Expense')
            signed = line.signed_amount
            amount = f'{"-" if signed < 0 else ""}{abs(signed) // 100}' \
                     f'.{abs(signed) % 100:02d}'
            writer.writerow([line.day or '', kind,
                             category_label(line.kind, line.category),
                             line.label, amount, line.currency, line.notes])
            count += 1
    return count


# -- currencies and conversion ---------------------------------------------

# Currencies tied to the euro by a fixed rate (units for one euro).
EURO_PEGS = {'XOF': 655.957, 'XAF': 655.957, 'KMF': 491.96775,
             'CVE': 110.265, 'BAM': 1.95583, 'XPF': 1000 / 8.38}
RATES_SOURCE = 'open.er-api.com'
RATES_URL = 'https://open.er-api.com/v6/latest/{base}'


@lru_cache(maxsize=1)
def currency_names() -> tuple[tuple[str, str], ...]:
    """(ISO code, name in the person's language) of every currency.

    From the `iso-codes` package; only the codes when it is missing.
    """
    from .places import _iso_codes_dir, _read_entries, _translator
    base = _iso_codes_dir()
    if base is None:
        return tuple((code, code) for code in sorted(
            {*SYMBOLS, *EURO_PEGS, DEFAULT_CURRENCY}))
    translate = _translator(base, 'iso_4217')
    found = []
    for entry in _read_entries(base, 'iso_4217', '4217'):
        code = entry.get('alpha_3')
        if isinstance(code, str) and is_currency(code):
            found.append((code, translate(entry.get('name') or code)))
    return tuple(sorted(found))


def fixed_rate(code: str, reference: str) -> float | None:
    """The rate (reference units for one unit) of currencies tied to the
    euro, or None."""
    if code == reference:
        return 1.0
    per_euro = {**EURO_PEGS, 'EUR': 1.0}
    if code in per_euro and reference in per_euro:
        return per_euro[reference] / per_euro[code]
    return None


@dataclass
class Converted:
    """Totals of every currency, converted into the reference currency."""

    currency: str
    expenses: int = 0
    income: int = 0
    missing: list[str] = field(default_factory=list)   # codes without rate
    dates: set[str] = field(default_factory=set)

    @property
    def balance(self) -> int:
        return self.income - self.expenses


def rate_of(code: str, reference: str, rates: dict) -> float | None:
    """Reference units for one unit of `code` (None if unknown)."""
    if code == reference:
        return 1.0
    entry = rates.get(code)
    if isinstance(entry, dict):
        rate = entry.get('rate')
        if isinstance(rate, (int, float)) and not isinstance(rate, bool) \
                and rate > 0:
            return float(rate)
    return fixed_rate(code, reference)


def convert_amount(cents: int, code: str, reference: str,
                   rates: dict) -> int | None:
    rate = rate_of(code, reference, rates)
    return None if rate is None else round(cents * rate)


def convert(totals: Iterable[Totals], reference: str,
            rates: dict) -> Converted:
    """Add up the totals of several currencies at the given rates."""
    result = Converted(reference)
    for total in totals:
        rate = rate_of(total.currency, reference, rates)
        if rate is None:
            result.missing.append(total.currency)
            continue
        result.expenses += round(total.expenses * rate)
        result.income += round(total.income * rate)
        entry = rates.get(total.currency)
        if total.currency != reference and isinstance(entry, dict) and \
                isinstance(entry.get('date'), str):
            result.dates.add(entry['date'])
    return result


def parse_rates(data: dict, reference: str,
                codes: Iterable[str]) -> dict[str, dict]:
    """Rates for `codes` from an open.er-api.com answer (units of each
    currency for one unit of the reference)."""
    if not isinstance(data, dict) or data.get('result') != 'success' or \
            data.get('base_code') != reference:
        raise ValueError('unexpected answer')
    day = ''
    updated = data.get('time_last_update_unix')
    if isinstance(updated, (int, float)):
        day = datetime.fromtimestamp(updated, timezone.utc).date().isoformat()
    found = {}
    per_reference = data.get('rates')
    if not isinstance(per_reference, dict):
        raise ValueError('no rates')
    for code in codes:
        value = per_reference.get(code)
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and value > 0 and code != reference:
            found[code] = {'rate': 1 / value, 'date': day,
                           'source': RATES_SOURCE}
    return found


def fetch_rates(reference: str, codes: Iterable[str],
                timeout: float = 10) -> dict[str, dict]:
    """Today's rates from the Internet; raises OSError or ValueError.

    Only the reference currency is sent; nothing about the person.
    """
    import urllib.request
    request = urllib.request.Request(
        RATES_URL.format(base=reference),
        headers={'User-Agent': 'Carnet'})
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        data = json.loads(answer.read(1024 * 1024))
    return parse_rates(data, reference, codes)


def default_reference(project_currency: str, default: str,
                      totals: list[Totals]) -> str:
    """The currency the budget is added up in."""
    if is_currency(project_currency):
        return project_currency
    if is_currency(default):
        return default
    return totals[0].currency if totals else DEFAULT_CURRENCY


# -- expense report ---------------------------------------------------------

def _receipt_name(number: int, line: Transaction, source: Path) -> str:
    label = re.sub(r'[^\w\-]+', '-', line.label or line.category,
                   flags=re.UNICODE).strip('-')[:40] or 'receipt'
    return f'{number:03d}_{line.day or "undated"}_{label}' \
        f'{source.suffix.lower()}'


def export_report(lines: Iterable[Transaction], dest: str | Path,
                  reference: str, rates: dict,
                  receipts: dict[str, Path], title: str = '') -> int:
    """An expense report: a zip with the budget as CSV and the receipts.

    `receipts` maps the uuid of a receipt file to where it is stored.
    Each line gets its value in the reference currency (empty if there
    is no rate) and the name of its receipt in the `receipts/` folder.
    Returns how many receipts were included.
    """
    lines = sorted(lines, key=lambda line: (line.day or '', line.id or 0))
    table = io.StringIO()
    writer = csv.writer(table)
    writer.writerow([_('No.'), _('Date'), _('Type'), _('Category'),
                     _('Label'), _('Amount'), _('Currency'),
                     _('Amount in %s') % reference, _('Notes'),
                     _('Receipt')])
    attached = []
    for number, line in enumerate(lines, start=1):
        signed = line.signed_amount
        converted = convert_amount(signed, line.currency, reference, rates)
        receipt = ''
        source = receipts.get(line.receipt) if line.receipt else None
        if source is not None and source.is_file():
            receipt = f'receipts/{_receipt_name(number, line, source)}'
            attached.append((source, receipt))
        writer.writerow([
            number, line.day or '',
            _('Income') if line.kind == INCOME else _('Expense'),
            category_label(line.kind, line.category), line.label,
            _decimal(signed), line.currency,
            _decimal(converted) if converted is not None else '',
            line.notes, receipt])
    with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as archive:
        name = re.sub(r'[^\w\-]+', '-', title, flags=re.UNICODE).strip('-')
        archive.writestr(f'{name or "budget"}.csv',
                         '﻿' + table.getvalue())   # Excel wants a BOM
        for source, receipt in attached:
            archive.write(source, receipt)
    return len(attached)


def _decimal(cents: int) -> str:
    sign = '-' if cents < 0 else ''
    return f'{sign}{abs(cents) // 100}.{abs(cents) % 100:02d}'


def missing_rates(totals: Iterable[Totals], reference: str,
                  rates: dict) -> list[str]:
    """Currencies of the budget that have no rate yet (fixed ones have)."""
    return sorted({t.currency for t in totals
                   if rate_of(t.currency, reference, rates) is None})
