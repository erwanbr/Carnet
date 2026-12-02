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
import locale
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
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
