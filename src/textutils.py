# textutils.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Small text helpers shared by the data and UI layers."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable


def fold(text: str) -> str:
    """Lower-case `text` and strip accents, for forgiving comparisons."""
    decomposed = unicodedata.normalize('NFKD', text.casefold())
    return ''.join(c for c in decomposed if not unicodedata.combining(c))


def unique_names(names: Iterable[str]) -> list[str]:
    """Strip names, drop empty ones and (accent-insensitive) duplicates.

    The first spelling of each name wins and the order is preserved.
    """
    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        name = name.strip()
        key = fold(name)
        if name and key not in seen:
            seen.add(key)
            result.append(name)
    return result


def merge_edit(current: list, shown: Iterable, wanted: Iterable,
               key=fold) -> list:
    """A list edited in a form, applied to what it holds now: what was
    removed from `shown` (the list as the form showed it) leaves
    `current`, what was added to it joins; what another window or
    computer added or removed meanwhile is kept so. Compared by `key`.
    """
    shown, wanted = list(shown), list(wanted)
    if [key(x) for x in current] == [key(x) for x in shown]:
        return wanted               # nothing changed meanwhile
    before = {key(x) for x in shown}
    after = {key(x) for x in wanted}
    result = [x for x in current if key(x) not in before - after]
    have = {key(x) for x in result}
    for x in wanted:
        if key(x) not in before and key(x) not in have:
            have.add(key(x))
            result.append(x)
    return result
