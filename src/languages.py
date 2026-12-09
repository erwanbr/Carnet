# languages.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The languages a person may speak: every living language of ISO 639-3
(`iso-codes`, translated), those the interpreter knows first.

Without GTK. A language is kept by its ISO 639-1 code when it has one
('ha'), else by its ISO 639-3 code ('taq' for Tamasheq).
"""

from __future__ import annotations

from functools import lru_cache
from gettext import gettext

from .translation import NAMES as INTERPRETED


@lru_cache(maxsize=1)
def _world() -> dict[str, str]:
    """code -> name (in the language of the interface) of every living
    language."""
    from .places import _iso_codes_dir, _read_entries, _translator
    base = _iso_codes_dir()
    if base is None:
        return {}
    translate = _translator(base, 'iso_639-3')
    found = {}
    for entry in _read_entries(base, 'iso_639-3', '639-3'):
        if entry.get('type') != 'L' or entry.get('scope') not in ('I', 'M'):
            continue
        code = entry.get('alpha_2') or entry.get('alpha_3')
        name = entry.get('name')
        if isinstance(code, str) and isinstance(name, str) and code:
            found[code] = translate(name)
    return found


def language_name(code: str) -> str:
    """'fr' -> 'French', 'taq' -> 'Tamasheq' (the code if unknown)."""
    # iso-codes first, so that every name is in the same language.
    name = _world().get(code)
    if name:
        return name
    if code in INTERPRETED:
        return gettext(INTERPRETED[code])
    return code


def spoken_languages() -> list[str]:
    """The codes of the languages offered: those the interpreter knows,
    then every other living language, each by name."""
    from .textutils import fold
    first = sorted(INTERPRETED, key=lambda c: fold(language_name(c)))
    rest = sorted((c for c in _world() if c not in INTERPRETED),
                  key=lambda c: (fold(_world()[c]), c))
    return first + rest
