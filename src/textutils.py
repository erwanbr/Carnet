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
