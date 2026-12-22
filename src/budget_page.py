# budget_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The Budget tab: expenses and income of the reportage."""

from __future__ import annotations

import locale
import shutil
import sys
import threading
from collections.abc import Callable, Iterable
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .budget import (CATEGORIES, DEFAULT_CURRENCY, RATES_SOURCE, SYMBOLS,
                     Totals,
                     category_label, convert, convert_amount,
                     currency_names, default_reference, export_csv,
                     export_report, fetch_rates, fixed_rate, format_amount,
                     format_number, is_currency, missing_rates, parse_amount,
                     rate_of, summarize)
from .datepicker import DateRow
from .dates import format_date
from . import roles
from .db import EXPENSE, INCOME, StoredFile, Transaction
from .widgets import (RecordDialog, clear_box, heading, mark_invalid,
                      plain_row)

ALL = 'all'


class BudgetPage(Gtk.Stack):
    """Totals per currency, spending per category, and the ledger."""

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window
        self._lines: list[Transaction] = []

        empty = Adw.StatusPage(
            icon_name='carnet-wallet-symbolic', title=_('No expenses yet'),
            description=_('Record what the reportage costs and earns: '
                          'transport, food, lodging, sales…'))
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        buttons.append(self._add_button(EXPENSE, pill=True))
        buttons.append(self._add_button(INCOME, pill=True))
        empty.set_child(buttons)
        self.add_named(empty, 'empty')

        self.filter = Adw.ToggleGroup()
        for name, label in ((ALL, _('All')), (EXPENSE, _('Expenses')),
                            (INCOME, _('Income'))):
            self.filter.add(Adw.Toggle(name=name, label=label))
        self.filter.set_active_name(ALL)
        self.filter.connect('notify::active-name',
                            lambda *_args: self._fill_ledger())

        export = Gtk.Button(
            child=Adw.ButtonContent(icon_name='document-save-as-symbolic',
                                    label=_('Export as CSV…')),
            tooltip_text=_('For a spreadsheet or your accountant'),
            css_classes=['flat'])
        export.connect('clicked', lambda _btn: self._export())
        toolbar = Gtk.Box(spacing=6)
        toolbar.append(self._add_button(EXPENSE))
        toolbar.append(self._add_button(INCOME))
        toolbar.append(Gtk.Box(hexpand=True))
        rates = Gtk.Button(
            child=Adw.ButtonContent(icon_name='view-refresh-symbolic',
                                    label=_('Currencies…')),
            tooltip_text=_('Reference currency and exchange rates'),
            css_classes=['flat'])
        rates.connect('clicked', lambda _btn: self.edit_rates())
        report = Gtk.Button(
            child=Adw.ButtonContent(icon_name='mail-attachment-symbolic',
                                    label=_('Expense report…')),
            tooltip_text=_('The budget and its receipts, in a zip file'),
            css_classes=['flat'])
        report.connect('clicked', lambda _btn: self._export_report())
        toolbar.append(rates)
        toolbar.append(report)
        toolbar.append(export)

        self.totals = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=12)
        self.categories = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                  spacing=12)
        ledger_header = Gtk.Box(spacing=12)
        ledger_header.append(heading(_('All lines'), hexpand=True))
        ledger_header.append(self.filter)
        self.ledger = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                  css_classes=['boxed-list'])

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24,
                          margin_top=24, margin_bottom=24,
                          margin_start=24, margin_end=24)
        for widget in (toolbar, self.totals, self.categories,
                       ledger_header, self.ledger):
            content.append(widget)
        self.add_named(Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=900, child=content),
            hscrollbar_policy=Gtk.PolicyType.NEVER), 'budget')
        self._fetching = False
        self._tried: set[tuple] = set()
        self.refresh()
        # Opening the tab fetches the rates the budget lacks.
        window.stack.connect('notify::visible-child',
                             lambda *_a: self._on_shown())

    @property
    def db(self):
        return self.window.db

    def _add_button(self, kind: str, pill: bool = False) -> Gtk.Button:
        label = _('Add expense') if kind == EXPENSE else _('Add income')
        icon = 'list-remove-symbolic' if kind == EXPENSE \
            else 'list-add-symbolic'
        button = Gtk.Button(child=Adw.ButtonContent(icon_name=icon,
                                                    label=label))
        if kind == EXPENSE:
            button.add_css_class('suggested-action')
        if pill:
            button.add_css_class('pill')
        button.connect('clicked', lambda _btn: self._open_dialog(None, kind))
        return button

    def refresh(self) -> None:
        project = self.window.project
        self._lines = self.db.transactions(project.id)
        self._all_totals = summarize(self._lines)
        self.reference = default_reference(
            project.currency, self.db.get_setting('default_currency'),
            self._all_totals)
        self.rates = project.exchange_rates
        self.set_visible_child_name('budget' if self._lines else 'empty')
        self._fill_totals()
        self._fill_ledger()

    # -- totals -----------------------------------------------------------

    def _fill_totals(self) -> None:
        clear_box(self.totals)
        clear_box(self.categories)
        all_totals = self._all_totals
        foreign = [t for t in all_totals if t.currency != self.reference]
        if foreign:
            self.totals.append(self._result_card(all_totals))
            self.totals.append(heading(_('By currency'), margin_top=6))
        for totals in all_totals:
            self.totals.append(self._totals_card(totals))
        for totals in all_totals:
            box = self._categories_card(totals, len(all_totals) > 1)
            if box is not None:
                self.categories.append(box)

    @staticmethod
    def _stat(title: str, value: str, css_class: str) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      hexpand=True)
        box.append(Gtk.Label(label=title, xalign=0,
                             css_classes=['caption-heading', 'dim-label']))
        box.append(Gtk.Label(label=value, xalign=0, selectable=True,
                             css_classes=['title-2', 'numeric', css_class]))
        return box

    def _result_card(self, all_totals: list[Totals]) -> Gtk.Box:
        """Everything added up in the reference currency."""
        reference = self.reference
        result = convert(all_totals, reference, self.rates)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      css_classes=['card', 'budget-totals', 'budget-result'])
        top = Gtk.Box(spacing=12)
        top.append(Gtk.Label(
            label=_('Result in %s') % reference, xalign=0, hexpand=True,
            css_classes=['heading']))
        change = Gtk.Button(label=_('Exchange rates…'),
                            css_classes=['flat'])
        change.connect('clicked', lambda _btn: self.edit_rates())
        top.append(change)
        box.append(top)
        stats = Gtk.Box(spacing=12)
        stats.append(self._stat(_('Expenses'),
                                format_amount(result.expenses, reference),
                                'error'))
        stats.append(self._stat(_('Income'),
                                format_amount(result.income, reference),
                                'success'))
        stats.append(self._stat(
            _('Balance'), format_amount(result.balance, reference),
            'success' if result.balance >= 0 else 'error'))
        box.append(stats)
        lines = []
        for total in all_totals:
            code = total.currency
            if code == reference:
                continue
            rate = rate_of(code, reference, self.rates)
            if rate is None:
                continue
            entry = self.rates.get(code) or {}
            how = (_('fixed rate') if fixed_rate(code, reference)
                   and code not in self.rates
                   else _('rate of %s') % format_date(
                       date.fromisoformat(entry['date']))
                   if entry.get('date') else _('rate set by hand'))
            lines.append(_('1 %(code)s = %(rate)s (%(how)s)') % {
                'code': code, 'rate': rate_text(rate, reference),
                'how': how})
        if result.missing:
            lines.append(_('Not counted, no rate yet: %s')
                         % ', '.join(result.missing))
        note = Gtk.Label(label='\n'.join(lines), xalign=0, wrap=True,
                         css_classes=['caption', 'dim-label'])
        if result.missing:
            note.set_css_classes(['caption', 'warning'])
        box.append(note)
        return box

    def _totals_card(self, totals: Totals) -> Gtk.Box:
        currency = totals.currency
        card = Gtk.Box(spacing=12, css_classes=['card', 'budget-totals'])
        card.append(self._stat(_('Expenses'),
                               format_amount(totals.expenses, currency),
                               'error'))
        card.append(self._stat(_('Income'),
                               format_amount(totals.income, currency),
                               'success'))
        card.append(self._stat(
            _('Balance'), format_amount(totals.balance, currency),
            'success' if totals.balance >= 0 else 'error'))
        return card

    def _categories_card(self, totals: Totals,
                         several: bool) -> Gtk.Box | None:
        spent = sorted(((amount, category) for (kind, category), amount
                        in totals.by_category.items() if kind == EXPENSE),
                       reverse=True)
        if not spent:
            return None
        title = _('Spending by category')
        if several:
            title = f'{title} ({totals.currency})'
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(heading(title))
        grid = Gtk.Grid(column_spacing=12, row_spacing=8,
                        css_classes=['card', 'budget-categories'])
        largest = spent[0][0] or 1
        for row, (amount, category) in enumerate(spent):
            grid.attach(Gtk.Label(label=category_label(EXPENSE, category),
                                  xalign=0), 0, row, 1, 1)
            bar = Gtk.LevelBar(min_value=0, max_value=largest, value=amount,
                               hexpand=True, valign=Gtk.Align.CENTER)
            bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_LOW)
            bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_HIGH)
            bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_FULL)
            grid.attach(bar, 1, row, 1, 1)
            share = round(100 * amount / totals.expenses) \
                if totals.expenses else 0
            grid.attach(Gtk.Label(label=f'{share} %', xalign=1,
                                  css_classes=['dim-label', 'numeric']),
                        2, row, 1, 1)
            grid.attach(Gtk.Label(
                label=format_amount(amount, totals.currency), xalign=1,
                css_classes=['numeric']), 3, row, 1, 1)
        box.append(grid)
        return box

    # -- ledger -----------------------------------------------------------

    def _fill_ledger(self) -> None:
        clear_box(self.ledger)
        wanted = self.filter.get_active_name()
        for line in self._lines:
            if wanted in (ALL, line.kind):
                self.ledger.append(self._line_row(line))

    def _line_row(self, line: Transaction) -> Adw.ActionRow:
        category = category_label(line.kind, line.category)
        row = plain_row(line.label or category, ' · '.join(
            p for p in (category if line.label else '', line.notes) if p),
            activatable=True)
        when = date.fromisoformat(line.day) if line.day else None
        row.add_prefix(Gtk.Label(
            label=format_date(when, with_year=when.year != date.today().year)
            if when else _('No date'), xalign=0, width_chars=11,
            css_classes=['dim-label', 'numeric']))
        sign = '−' if line.kind == EXPENSE else '+'
        amount = Gtk.Label(
            label=f'{sign} {format_amount(line.amount, line.currency)}',
            css_classes=['numeric', 'heading',
                         'error' if line.kind == EXPENSE else 'success'])
        if line.currency != self.reference:
            converted = convert_amount(line.amount, line.currency,
                                       self.reference, self.rates)
            if converted is not None:
                row.add_suffix(Gtk.Label(
                    label='≈ ' + format_amount(converted, self.reference),
                    css_classes=['caption', 'dim-label', 'numeric']))
        if line.receipt:
            row.add_suffix(Gtk.Image(icon_name='mail-attachment-symbolic',
                                     tooltip_text=_('Receipt attached'),
                                     css_classes=['dim-label']))
        row.add_suffix(amount)
        row.connect('activated',
                    lambda _row: self._open_dialog(line, line.kind))
        return row

    # -- editing ----------------------------------------------------------

    def _open_dialog(self, line: Transaction | None, kind: str) -> None:
        currencies = self.db.currencies(self.window.project.id)
        TransactionDialog(
            self.window.project.id, kind, date.today(),
            currencies[0] if currencies else self.reference,
            self._save, self._delete, line=line,
            receipts=ReceiptStore(self.window),
            currencies=[self.reference, *currencies]).present(self.window)

    # -- rates the budget lacks ---------------------------------------------

    def _on_shown(self) -> None:
        if self.window.stack.get_visible_child() is self:
            self.fetch_missing_rates()

    def fetch_missing_rates(self) -> None:
        """Get today's rate of the currencies that have none, once.

        Rates typed by the person, or fetched before, are never replaced:
        only missing ones are filled, with the date they were fetched.
        """
        missing = missing_rates(self._all_totals, self.reference,
                                self.rates)
        key = (self.window.project.uuid, self.reference, tuple(missing))
        if not missing or self._fetching or key in self._tried:
            return
        self._tried.add(key)
        self._fetching = True
        reference, project = self.reference, self.window.project

        def work() -> None:
            try:
                found = fetch_rates(reference, missing)
            except (OSError, ValueError) as error:
                print(f'carnet: no exchange rates: {error}', file=sys.stderr)
                found = {}
            GLib.idle_add(self._missing_fetched, project, reference, found)
        threading.Thread(target=work, daemon=True).start()

    def _missing_fetched(self, project, reference: str,
                         found: dict) -> bool:
        self._fetching = False
        if not found or self.window.get_application() is None or \
                project is not self.window.project or \
                reference != self.reference:
            return GLib.SOURCE_REMOVE
        rates = {**found, **project.exchange_rates}   # never replace
        self.db.set_exchange_rates(project.id, rates)
        project.exchange_rates = rates
        self.refresh()
        self.window.toast(_('Today’s rate fetched for %s')
                          % ', '.join(sorted(found)))
        return GLib.SOURCE_REMOVE

    def open_line(self, line: Transaction) -> None:
        self._open_dialog(line, line.kind)

    def edit_rates(self) -> None:
        codes = [t.currency for t in self._all_totals]
        RatesDialog(self.reference, codes, self.rates,
                    self._save_rates).present(self.window)

    def _save_rates(self, reference: str, rates: dict) -> None:
        project = self.window.project
        self.db.set_budget_currency(project.id, reference, rates)
        project.currency, project.exchange_rates = reference, rates
        self.refresh()

    def _save(self, line: Transaction) -> None:
        self.db.save_transaction(line)
        self.refresh()
        if line.receipt:
            self.window.files.refresh()   # the receipts folder

    def _delete(self, line: Transaction) -> None:
        self.db.delete_transaction(line.id)
        self.refresh()
        self.window.toast(_('Line deleted'))

    def _export_report(self) -> None:
        title = self.window.project.title
        dialog = Gtk.FileDialog(title=_('Expense report'),
                                initial_name=_('%s – expense report.zip')
                                % title)
        dialog.save(self.window, None, self._on_report_chosen)

    def _on_report_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            file = dialog.save_finish(result)
        except GLib.Error:
            return
        store = ReceiptStore(self.window)
        receipts = {line.receipt: store.path(line.receipt)
                    for line in self._lines if line.receipt}
        try:
            count = export_report(
                self._lines, file.get_path(), self.reference, self.rates,
                {k: v for k, v in receipts.items() if v is not None},
                self.window.project.title)
        except OSError as error:
            print(f'carnet: cannot export the report: {error}',
                  file=sys.stderr)
            self.window.toast(_('The report could not be exported'))
            return
        missing = sum(1 for line in self._lines if not line.receipt
                      and line.kind == EXPENSE)
        message = ngettext('Report exported with %d receipt',
                           'Report exported with %d receipts', count) % count
        if missing:
            message += ' · ' + ngettext('%d expense without receipt',
                                        '%d expenses without receipt',
                                        missing) % missing
        self.window.toast(message)

    def _export(self) -> None:
        title = self.window.project.title
        dialog = Gtk.FileDialog(title=_('Export the budget'),
                                initial_name=f'{title} – budget.csv')
        dialog.save(self.window, None, self._on_export_chosen)

    def _on_export_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            file = dialog.save_finish(result)
        except GLib.Error:
            return  # cancelled
        try:
            export_csv(self._lines, file.get_path())
        except OSError as error:
            print(f'carnet: cannot export the budget: {error}',
                  file=sys.stderr)
            self.window.toast(_('The budget could not be exported'))
            return
        self.window.toast(_('Budget exported'))


class TransactionDialog(RecordDialog):
    """Create or edit an expense or an income."""

    def __init__(self, project_id: int, kind: str, day: date,
                 currency: str, on_save: Callable[[Transaction], None],
                 on_delete: Callable[[Transaction], None],
                 line: Transaction | None = None,
                 receipts: ReceiptStore | None = None,
                 currencies: Iterable[str] = ()):
        editing = line is not None
        self._line = line
        self._project_id = project_id
        self._receipts = receipts
        self._receipt = line.receipt if editing else ''
        super().__init__(_('Edit line') if editing else _('New line'),
                         editing, on_save, lambda: on_delete(line))

        self.kind = Adw.ToggleGroup(halign=Gtk.Align.CENTER)
        self.kind.add(Adw.Toggle(name=EXPENSE, label=_('Expense')))
        self.kind.add(Adw.Toggle(name=INCOME, label=_('Income')))
        self.kind.set_active_name(kind)

        self.amount_row = Adw.EntryRow(title=_('Amount'),
                                       input_purpose=Gtk.InputPurpose.NUMBER)
        self.currency_row = CurrencyRow(_('Currency'), first=currencies)
        self.category_row = Adw.ComboRow(title=_('Category'), use_markup=False)
        self.label_row = Adw.EntryRow(title=_('Description'))
        self.day_row = DateRow(_('Day'))
        self.notes_row = Adw.EntryRow(title=_('Notes'))
        self.receipt_row = Adw.ActionRow(title=_('Receipt'), use_markup=False)
        self.receipt_open = Gtk.Button(icon_name='document-open-symbolic',
                                       valign=Gtk.Align.CENTER,
                                       tooltip_text=_('Open'),
                                       css_classes=['flat'])
        self.receipt_open.connect('clicked', lambda _b: self._open_receipt())
        self.receipt_remove = Gtk.Button(icon_name='edit-clear-symbolic',
                                         valign=Gtk.Align.CENTER,
                                         tooltip_text=_('Detach'),
                                         css_classes=['flat'])
        self.receipt_remove.connect('clicked',
                                    lambda _b: self._set_receipt(''))
        attach = Gtk.Button(icon_name='mail-attachment-symbolic',
                            valign=Gtk.Align.CENTER,
                            tooltip_text=_('Attach a photo or a document…'),
                            css_classes=['flat'])
        attach.connect('clicked', lambda _b: self._attach())
        for button in (self.receipt_open, self.receipt_remove, attach):
            self.receipt_row.add_suffix(button)
        group = Adw.PreferencesGroup()
        for row in (self.amount_row, self.currency_row, self.category_row,
                    self.label_row, self.day_row, self.notes_row):
            group.add(row)
        if receipts is not None:
            group.add(self.receipt_row)
        self._show_receipt()
        self.content.append(self.kind)
        self.content.append(group)

        self._fill_categories(line.category if editing else None)
        if editing:
            self.amount_row.set_text(format_number(line.amount))
            currency = line.currency
            self.label_row.set_text(line.label)
            self.notes_row.set_text(line.notes)
            day = date.fromisoformat(line.day) if line.day else None
        self.currency_row.set_code(currency)
        self.day_row.set_value(day)

        self.kind.connect('notify::active-name',
                          lambda *_args: self._fill_categories())
        self.amount_row.connect('changed', self.refresh)
        for row in (self.amount_row, self.label_row):
            row.connect('entry-activated', lambda _row: self.save())
        self.set_focus(self.amount_row)
        self.refresh()

    def _keys(self) -> list[str]:
        return list(CATEGORIES[self.kind.get_active_name()])

    def _fill_categories(self, selected: str | None = None) -> None:
        keys = self._keys()
        kind = self.kind.get_active_name()
        self.category_row.set_model(Gtk.StringList.new(
            [category_label(kind, key) for key in keys]))
        if selected in keys:
            self.category_row.set_selected(keys.index(selected))

    def validate(self) -> bool:
        amount = parse_amount(self.amount_row.get_text())
        mark_invalid(self.amount_row, bool(
            self.amount_row.get_text().strip()) and not amount)
        return bool(amount)

    def collect(self) -> Transaction:
        kind = self.kind.get_active_name()
        line = self._line or Transaction(None, self._project_id, kind,
                                         None, '', '', 0)
        line.kind = kind
        line.amount = parse_amount(self.amount_row.get_text())
        line.currency = self.currency_row.code
        line.category = self._keys()[self.category_row.get_selected()]
        line.label = self.label_row.get_text().strip()
        day = self.day_row.value
        line.day = day.isoformat() if day else None
        line.notes = self.notes_row.get_text().strip()
        line.receipt = self._receipt
        return line

    # -- receipt ----------------------------------------------------------

    def _show_receipt(self) -> None:
        name = self._receipts.name(self._receipt) \
            if self._receipts and self._receipt else ''
        if self._receipt and not name:
            name = _('(file deleted)')
        self.receipt_row.set_subtitle(name or _('None'))
        self.receipt_open.set_visible(bool(self._receipt) and name
                                      != _('(file deleted)'))
        self.receipt_remove.set_visible(bool(self._receipt))

    def _set_receipt(self, uuid: str) -> None:
        self._receipt = uuid
        self._show_receipt()

    def _attach(self) -> None:
        dialog = Gtk.FileDialog(title=_('Receipt'))
        dialog.open(self.get_root(), None, self._on_attach_chosen)

    def _on_attach_chosen(self, dialog, result) -> None:
        try:
            path = dialog.open_finish(result).get_path()
        except GLib.Error:
            return
        try:
            label = self.label_row.get_text().strip()
            self._set_receipt(self._receipts.add(Path(path), label))
        except OSError as error:
            print(f'carnet: cannot attach {path}: {error}', file=sys.stderr)
            self.receipt_row.set_subtitle(_('The file could not be copied'))

    def _open_receipt(self) -> None:
        path = self._receipts.path(self._receipt)
        if path is not None:
            Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(
                self.get_root(), None, None)


class CurrencyRow(Adw.ComboRow):
    """A currency, chosen in a list (code and name; type to search),
    never typed: what is chosen is always a currency. `first` comes at
    the top (those of the project), then every currency by code."""

    def __init__(self, title: str, code: str = DEFAULT_CURRENCY,
                 first: Iterable[str] = ()):
        super().__init__(title=title, use_markup=False, enable_search=True,
                         search_match_mode=Gtk.StringFilterMatchMode
                         .SUBSTRING)
        names = dict(currency_names())
        top = [c for c in dict.fromkeys(first) if is_currency(c)]
        self._codes = top + [c for c in names if c not in top]
        self._names = names
        self._fill()
        self.set_expression(Gtk.PropertyExpression.new(
            Gtk.StringObject, None, 'string'))
        self.set_code(code)

    def _fill(self) -> None:
        self.set_model(Gtk.StringList.new(
            [f'{code} – {self._names.get(code, code)}'
             if self._names.get(code, code) != code else code
             for code in self._codes]))

    @property
    def code(self) -> str:
        index = self.get_selected()
        return self._codes[index] if 0 <= index < len(self._codes) \
            else DEFAULT_CURRENCY

    def set_code(self, code: str) -> None:
        code = (code or '').strip().upper()
        if not is_currency(code):
            code = DEFAULT_CURRENCY
        if code not in self._codes:     # not in iso-codes: kept anyway
            self._codes.append(code)
            self._fill()
        self.set_selected(self._codes.index(code))


def rate_text(rate: float, reference: str) -> str:
    """A rate with enough digits to be useful (0.001524 €, 1.0832 €)."""
    digits = 4 if rate >= 0.01 else 8
    number = f'{rate:.{digits}f}'.rstrip('0').rstrip('.')
    point = locale.localeconv()['decimal_point'] or '.'
    return _('{amount} {currency}').format(
        amount=number.replace('.', point),
        currency=SYMBOLS.get(reference, reference))


def _parse_rate(text: str) -> float | None:
    text = text.strip().replace(' ', '').replace(',', '.')
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value > 0 else None


class RatesDialog(Adw.Dialog):
    """The currency the budget adds up in, and the other currencies' rates.

    Rates come from the person, or from the Internet (today's rates,
    open.er-api.com: only the reference currency is sent). Currencies tied
    to the euro (FCFA…) get their fixed rate.
    """

    def __init__(self, reference: str, codes: list[str], rates: dict,
                 on_save: Callable[[str, dict], None]):
        super().__init__(title=_('Currencies'), content_width=480)
        self._codes = sorted(set(codes))
        self._rates = {code: dict(entry) for code, entry in rates.items()
                       if isinstance(entry, dict)}
        self._on_save = on_save
        self._rows: dict[str, Adw.EntryRow] = {}

        header = Adw.HeaderBar(show_start_title_buttons=False,
                               show_end_title_buttons=False)
        cancel = Gtk.Button(label=_('Cancel'))
        cancel.connect('clicked', lambda _b: self.close())
        self.save_button = Gtk.Button(label=_('Save'),
                                      css_classes=['suggested-action'])
        self.save_button.connect('clicked', lambda _b: self._save())
        header.pack_start(cancel)
        header.pack_end(self.save_button)

        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            description=_('The budget is added up in this currency. Lines in '
                          'other currencies are converted at the rates '
                          'below.'))
        self.reference = CurrencyRow(_('Reference currency'), reference,
                                     first=[reference, *self._codes])
        self.reference.connect('notify::selected',
                               lambda *_a: self._on_reference())
        group.add(self.reference)
        page.add(group)
        self.rates_group = Adw.PreferencesGroup(title=_('Exchange rates'))
        self.fetch = Gtk.Button(label=_('Get today’s rates'),
                                css_classes=['flat'],
                                tooltip_text=_('From %s; only the reference '
                                               'currency is sent')
                                % RATES_SOURCE)
        self.fetch.connect('clicked', lambda _b: self._fetch())
        self.rates_group.set_header_suffix(self.fetch)
        page.add(self.rates_group)
        self.status = Gtk.Label(wrap=True, xalign=0,
                                css_classes=['caption', 'dim-label'])
        status_group = Adw.PreferencesGroup()
        status_group.add(self.status)
        page.add(status_group)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(page)
        self.set_child(toolbar)
        self._fill_rows()

    def _ref(self) -> str:
        return self.reference.code

    def _on_reference(self) -> None:
        if is_currency(self._ref()):
            self._rates = {}        # rates were for the former reference
            self._fill_rows()
        self._validate()

    def _fill_rows(self) -> None:
        for row in self._rows.values():
            self.rates_group.remove(row)
        self._rows = {}
        reference = self._ref()
        for code in self._codes:
            if code == reference:
                continue
            row = Adw.EntryRow(title=_('1 %(code)s in %(reference)s') % {
                'code': code, 'reference': reference})
            entry = self._rates.get(code)
            rate = entry.get('rate') if entry else fixed_rate(code,
                                                              reference)
            if isinstance(rate, (int, float)):
                row.set_text(f'{rate:.8f}'.rstrip('0').rstrip('.'))
            row.connect('changed', lambda _r: self._validate())
            self.rates_group.add(row)
            self._rows[code] = row
        self.rates_group.set_visible(bool(self._rows))
        self.fetch.set_sensitive(bool(self._rows))
        self._show_dates()
        self._validate()

    def _show_dates(self) -> None:
        days = {e.get('date') for e in self._rates.values()
                if e.get('source') == RATES_SOURCE and e.get('date')}
        self.status.set_label(
            _('Rates of %(day)s, from %(source)s.') % {
                'day': ', '.join(format_date(date.fromisoformat(d))
                                 for d in sorted(days)),
                'source': RATES_SOURCE} if days else
            _('Type the rates you paid, or get today’s rates.'))

    def _validate(self) -> bool:
        ok = is_currency(self._ref())
        for row in self._rows.values():
            bad = bool(row.get_text().strip()) and \
                _parse_rate(row.get_text()) is None
            mark_invalid(row, bad)
            ok = ok and not bad
        self.save_button.set_sensitive(ok)
        return ok

    def _fetch(self) -> None:
        reference, codes = self._ref(), list(self._rows)
        self.fetch.set_sensitive(False)
        self.status.set_label(_('Getting today’s rates…'))

        def work() -> None:
            try:
                found, error = fetch_rates(reference, codes), ''
            except (OSError, ValueError) as failure:
                found, error = {}, str(failure)
            GLib.idle_add(self._fetched, reference, found, error)
        threading.Thread(target=work, daemon=True).start()

    def _fetched(self, reference: str, found: dict, error: str) -> bool:
        self.fetch.set_sensitive(True)
        if reference != self._ref():
            return GLib.SOURCE_REMOVE
        if error or not found:
            self.status.set_label(_('The rates could not be obtained: %s')
                                  % (error or _('unknown currencies')))
            return GLib.SOURCE_REMOVE
        self._rates.update(found)
        for code, entry in found.items():
            if code in self._rows:
                self._rows[code].set_text(
                    f'{entry["rate"]:.8f}'.rstrip('0').rstrip('.'))
        self._show_dates()
        return GLib.SOURCE_REMOVE

    def _save(self) -> None:
        if not self._validate():
            return
        reference = self._ref()
        rates = {}
        for code, row in self._rows.items():
            rate = _parse_rate(row.get_text())
            if rate is None:
                continue
            entry = self._rates.get(code, {})
            if not entry or abs(entry.get('rate', 0) - rate) > 1e-12:
                pegged = fixed_rate(code, reference)
                if pegged is not None and abs(pegged - rate) < 1e-9:
                    continue        # the fixed rate needs no storing
                entry = {'rate': rate, 'date': date.today().isoformat(),
                         'source': 'manual'}
            rates[code] = entry
        self._on_save(reference, rates)
        self.close()


class ReceiptStore:
    """Receipts are files of the project, in a "Receipts" folder of the
    Files tab: they travel with backups and synchronisation."""

    def __init__(self, window):
        self.db = window.db
        self.project = window.project

    def _files(self) -> dict[str, StoredFile]:
        return {f.uuid: f for f in self.db.files(self.project.id)}

    def name(self, uuid: str) -> str:
        found = self._files().get(uuid)
        return found.name if found else ''

    def path(self, uuid: str) -> Path | None:
        found = self._files().get(uuid)
        if found is None:
            return None
        path = self.db.stored_path(found)
        return path if path is not None and path.is_file() else None

    def _folder(self) -> int:
        return roles.folder_for(self.db, self.project, roles.RECEIPTS)

    def add(self, source: Path, label: str = '') -> str:
        """Copy a receipt into the project; returns the file's uuid."""
        mime, _uncertain = Gio.content_type_guess(source.name, None)
        name = f'{date.today().isoformat()} {label}{source.suffix}' \
            if label else source.name
        stored_name = self.db.new_stored_name(self.project.uuid, name)
        target = self.db.stored_path(stored_name)
        try:
            shutil.copyfile(source, target)
        except OSError:
            self.db.remove_stored([stored_name])
            raise
        record = self.db.save_file(StoredFile(
            None, self.project.id, self._folder(), name, stored_name,
            source.name, mime or '', source.stat().st_size,
            tags=[_('receipt')]))
        return record.uuid
