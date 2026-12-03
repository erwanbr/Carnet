# places.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Places the user can pick from: world regions, countries, subdivisions.

Sources:
  * macro regions: the list below (UN M49 geoscheme sub-regions plus the
    regions reporters actually use, like the Sahel or the Middle East);
  * countries and subdivisions: the `iso-codes` package (ISO 3166-1 and
    ISO 3166-2), which is offline and already translated. When it is not
    installed only the macro regions are offered.

Any other place can still be typed freely.
"""

from __future__ import annotations

import gettext
import json
import os
from functools import lru_cache
from pathlib import Path


def N_(message: str) -> str:  # noqa: N802
    """Mark a string for translation without translating it yet."""
    return message


# Translators: names of world regions, offered when typing a place.
MACRO_REGIONS = (
    # Continents and large areas
    N_('Africa'), N_('Antarctica'), N_('Asia'), N_('Europe'),
    N_('North America'), N_('Central America'), N_('South America'),
    N_('Oceania'), N_('Caribbean'), N_('Latin America'), N_('Arctic'),
    # UN M49 sub-regions
    N_('Northern Africa'), N_('Western Africa'), N_('Middle Africa'),
    N_('Eastern Africa'), N_('Southern Africa'), N_('Central Asia'),
    N_('Eastern Asia'), N_('South-eastern Asia'), N_('Southern Asia'),
    N_('Western Asia'), N_('Eastern Europe'), N_('Northern Europe'),
    N_('Southern Europe'), N_('Western Europe'), N_('Melanesia'),
    N_('Micronesia'), N_('Polynesia'), N_('Australia and New Zealand'),
    # Regions used in reporting
    N_('Middle East'), N_('Maghreb'), N_('Sahel'), N_('Sahara'),
    N_('Horn of Africa'), N_('Great Lakes region'), N_('Levant'),
    N_('Gulf states'), N_('Caucasus'), N_('Balkans'),
    N_('Baltic states'), N_('Scandinavia'), N_('Central Europe'),
    N_('Indian subcontinent'), N_('Indochina'), N_('Amazon basin'),
)


def _iso_codes_dir() -> Path | None:
    """The data directory (e.g. /usr/share) that holds `iso-codes`."""
    data_dirs = (os.environ.get('XDG_DATA_DIRS')
                 or '/usr/local/share:/usr/share')
    candidates = [Path(d) for d in data_dirs.split(':') if d]
    candidates.append(Path('/usr/share'))
    for base in candidates:
        if (base / 'iso-codes' / 'json' / 'iso_3166-1.json').is_file():
            return base
    return None


def _read_entries(base: Path, name: str, key: str) -> list[dict]:
    path = base / 'iso-codes' / 'json' / f'{name}.json'
    try:
        with path.open(encoding='utf-8') as handle:
            entries = json.load(handle)[key]
    except (OSError, ValueError, KeyError):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def _translator(base: Path, domain: str):
    return gettext.translation(
        domain, str(base / 'locale'), fallback=True).gettext


# Words that show a comma separates the items of a list, as in
# 'Bonaire, Sint Eustatius and Saba', instead of inverting a name.
_CONJUNCTIONS = frozenset({'and', 'et', 'y', 'e', 'und', 'i', 'en', 'og',
                           'och', 'ja'})


def _without_comma(name: str) -> str:
    """Rewrite a name without commas, which separate places when typed.

    'Korea, Republic of' -> 'Republic of Korea'; a list such as
    'Bonaire, Sint Eustatius and Saba' -> 'Bonaire – Sint Eustatius and
    Saba'.
    """
    parts = [part.strip() for part in name.split(',') if part.strip()]
    if len(parts) < 2:
        return parts[0] if parts else name.strip()
    if len(parts) == 2:
        head, tail = parts
        if not _CONJUNCTIONS.intersection(tail.lower().split()):
            return f'{tail} {head}'
    return ' – '.join(parts)


@lru_cache(maxsize=1)
def world_places() -> tuple[str, ...]:
    """Macro regions, then countries, then subdivisions (translated)."""
    names = [gettext.gettext(region) for region in MACRO_REGIONS]

    base = _iso_codes_dir()
    if base is None:
        return tuple(names)

    translate_country = _translator(base, 'iso_3166-1')
    translate_subdivision = _translator(base, 'iso_3166-2')

    countries: dict[str, str] = {}
    for entry in _read_entries(base, 'iso_3166-1', '3166-1'):
        raw = entry.get('common_name') or entry.get('name')
        if raw and entry.get('alpha_2'):
            countries[entry['alpha_2']] = _without_comma(
                translate_country(raw))
    names.extend(sorted(countries.values()))

    subdivisions = []
    for entry in _read_entries(base, 'iso_3166-2', '3166-2'):
        country = countries.get(str(entry.get('code', '')).split('-')[0])
        if country and entry.get('name'):
            label = _without_comma(translate_subdivision(entry['name']))
            subdivisions.append(f'{label} ({country})')
    names.extend(sorted(subdivisions))
    return tuple(names)


@lru_cache(maxsize=1)
def _country_names() -> dict[str, str]:
    base = _iso_codes_dir()
    if base is None:
        return {}
    translate = _translator(base, 'iso_3166-1')
    return {entry['alpha_2']: _without_comma(translate(
        entry.get('common_name') or entry['name']))
        for entry in _read_entries(base, 'iso_3166-1', '3166-1')
        if entry.get('alpha_2') and entry.get('name')}


def country_name(code: str) -> str:
    """'NE' -> 'Niger' (in the language of the interface)."""
    return _country_names().get(code.upper(), code)


def place_text(town: str, country: str) -> str:
    """The Place of a media: 'Kalsaka, Burkina Faso'."""
    name = country_name(country) if country else ''
    return f'{town}, {name}' if town and name else town or name


# The categories of the pins of a map: key, name, icon.
PIN_CATEGORIES = (
    ('important', N_('Important'), 'emblem-important-symbolic'),
    ('danger', N_('Danger'), 'dialog-warning-symbolic'),
    ('visit', N_('To visit'), 'starred-symbolic'),
    ('meeting', N_('Meeting point'), 'system-users-symbolic'),
    ('waypoint', N_('Waypoint'), 'emoji-travel-symbolic'),
    ('checkpoint', N_('Checkpoint'), 'action-unavailable-symbolic'),
    ('administration', N_('Administration'), 'x-office-document-symbolic'),
    ('military', N_('Military'), 'security-high-symbolic'),
    ('monument', N_('Monument'), 'emoji-flags-symbolic'),
    ('infrastructure', N_('Infrastructure'),
     'applications-engineering-symbolic'),
    ('lodging', N_('Lodging'), 'user-home-symbolic'),
    ('restaurant', N_('Restaurant, bar'), 'emoji-food-symbolic'),
    ('other', N_('Other'), 'mark-location-symbolic'),
)
# How many categories each part of the menu holds (separated by lines).
PIN_SECTIONS = (3, 3, 7)


def pin_category(key: str) -> tuple[str, str, str]:
    """(key, translated name, icon) of a pin's category."""
    for found, label, icon in PIN_CATEGORIES:
        if found == key:
            return found, gettext.gettext(label), icon
    return 'other', gettext.gettext('Other'), 'mark-location-symbolic'
