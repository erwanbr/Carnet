# documents.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Travel documents and the dates they expire.

A reportage has its own documents (visa, accreditation, permit), the
reporter has theirs, valid for every reportage (passport, press card,
insurance). Before leaving, what would expire before the end of the
field work is said; a passport is also said when it is valid less than
six months after the return, as many countries ask. This module does
not import GTK.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from gettext import gettext as _

PASSPORT_MARGIN = 183           # days of validity after the return
SOON = 30                       # without dates: said a month before


def N_(message: str) -> str:  # noqa: N802
    """Marks a string to translate where it is shown."""
    return message


# key -> (name, icon); the reporter's own come first.
KINDS = {
    'passport': (N_('Passport'), 'contact-new-symbolic'),
    'id_card': (N_('Identity card'), 'contact-new-symbolic'),
    'press_card': (N_('Press card'), 'camera-photo-symbolic'),
    'insurance': (N_('Insurance'), 'security-high-symbolic'),
    'driving_licence': (N_('Driving licence'), 'avatar-default-symbolic'),
    'vaccination': (N_('Vaccination certificate'), 'document-edit-symbolic'),
    'visa': (N_('Visa'), 'mail-attachment-symbolic'),
    'accreditation': (N_('Accreditation'), 'x-office-document-symbolic'),
    'permit': (N_('Permit'), 'x-office-document-symbolic'),
    'other': (N_('Other'), 'text-x-generic-symbolic'),
}
PERSONAL_KINDS = ('passport', 'id_card', 'press_card', 'insurance',
                  'driving_licence', 'vaccination', 'other')
PROJECT_KINDS = ('visa', 'accreditation', 'permit', 'insurance', 'other')


def kind_name(kind: str) -> str:
    return _(KINDS.get(kind, KINDS['other'])[0])


def title_of(document) -> str:
    return document.title or kind_name(document.kind)


@dataclass
class Warning:
    """A document that would fail the reporter."""

    document: object
    serious: bool               # expired, or before/during the field work
    text: str


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def warnings(documents: list, start: str | None, end: str | None,
             today: date | None = None) -> list[Warning]:
    """What to say of these documents for a reportage (dates may be
    missing), the most pressing first."""
    today = today or date.today()
    first, last = _day(start or ''), _day(end or '')
    last = last or first
    found = []
    for document in documents:
        expires = _day(document.expires)
        if expires is None:
            continue
        name = title_of(document)
        when = expires.strftime('%x')
        if expires < today:
            found.append(Warning(document, True, _(
                '%(name)s expired on %(date)s') % {'name': name,
                                                   'date': when}))
        elif last is not None and last >= today and expires < first:
            found.append(Warning(document, True, _(
                '%(name)s expires on %(date)s, before the reportage')
                % {'name': name, 'date': when}))
        elif last is not None and last >= today and expires <= last:
            found.append(Warning(document, True, _(
                '%(name)s expires on %(date)s, during the reportage')
                % {'name': name, 'date': when}))
        elif document.kind == 'passport' and last is not None and \
                last >= today and \
                expires < last + timedelta(days=PASSPORT_MARGIN):
            found.append(Warning(document, False, _(
                '%(name)s is valid less than six months after the return '
                '(%(date)s): many countries refuse it')
                % {'name': name, 'date': when}))
        elif (last is None or last < today) and \
                expires <= today + timedelta(days=SOON):
            found.append(Warning(document, False, _(
                '%(name)s expires on %(date)s') % {'name': name,
                                                   'date': when}))
    return sorted(found, key=lambda w: (not w.serious,
                                        w.document.expires))
