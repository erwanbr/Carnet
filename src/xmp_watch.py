# xmp_watch.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What RAW editors changed in the XMP files of the media.

darktable, Lightroom, RapidRAW… write the rating, the colour label, the
keywords and sometimes the caption into the XMP file beside a photo
(`xmp`). A sidecar modified after the media last changed in Carnet was
changed by another program: what it says then becomes the media's, and
Carnet writes it back into the other style of sidecar.

Only what a file holds is taken (a property it lacks changes nothing),
darktable's own tags (darktable|…) are left out. This module does not
import GTK.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .db import Media
from .xmp import (DARKTABLE_LABELS, LABEL_NAMES, darktable_sidecar_path,
                  read_values, sidecar_path, written_by_darktable,
                  writes_inside)

MARGIN = 2.0            # seconds: Carnet's own writing just after a change
SYNCED = ('rating', 'label', 'tags', 'caption')


@dataclass
class Outside:
    """A media's fields as another program left them."""

    uuid: str
    sidecar: Path
    values: dict[str, object] = field(default_factory=dict)


def _stamp(text: str) -> float:
    """Seconds of an ISO UTC time ('' -> 0)."""
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')) \
            .timestamp()
    except ValueError:
        return 0.0


def sidecar_fields(path: Path, darktable: bool = False
                   ) -> dict[str, object]:
    """Rating, label, tags and caption a sidecar holds (only those it
    has). In a darktable sidecar (x.NEF.xmp) written by darktable, the
    label is its colorlabels, else xmp:Label."""
    raw = read_values(path)
    found: dict[str, object] = {}
    if 'rating' in raw and raw['rating']:
        try:
            rating = int(float(raw['rating'][0]))
        except ValueError:
            rating = None
        if rating is not None:
            # darktable once wrote 6 for a rejected photo.
            found['rating'] = -1 if rating in (-1, 6) else \
                max(0, min(5, rating))
    numbers = {v: k for k, v in DARKTABLE_LABELS.items()}
    names = {v.casefold(): k for k, v in LABEL_NAMES.items()}
    if darktable and ('label_number' in raw
                      or written_by_darktable(path)):
        labels = [numbers[n] for n in raw.get('label_number', [])
                  if n in numbers]
        found['label'] = labels[0] if labels else ''
    elif 'label_name' in raw:
        values = raw['label_name']
        found['label'] = names.get(values[0].strip().casefold(), '') \
            if values else ''
    if 'tags' in raw:
        found['tags'] = [t for t in raw['tags']
                         if t and not t.startswith('darktable|')]
    if 'caption' in raw and raw['caption']:
        found['caption'] = raw['caption'][0]
    return found


def _differs(item: Media, values: dict[str, object]) -> dict[str, object]:
    changed = {}
    for key, value in values.items():
        mine = getattr(item, key)
        if key == 'tags':
            if sorted(set(value)) != sorted(set(mine)):
                changed[key] = list(dict.fromkeys(value))
        elif value != mine:
            changed[key] = value
    return changed


def look(items: list[tuple[Media, Path]], seen: dict[Path, float],
         inside: bool = True) -> list[Outside]:
    """The media whose sidecars another program changed since Carnet
    last changed them. `seen` (sidecar -> mtime) spares reading files
    already read, and is updated. With `inside`, JPEGs have their fields
    inside them, not in a sidecar."""
    found = []
    for item, path in items:
        if inside and writes_inside(path):
            continue
        newest = None
        for sidecar in (sidecar_path(path), darktable_sidecar_path(path)):
            try:
                mtime = sidecar.stat().st_mtime
            except OSError:
                continue
            if seen.get(sidecar) == mtime:
                continue
            seen[sidecar] = mtime
            if mtime <= _stamp(item.updated_at) + MARGIN:
                continue                # Carnet's, or older than it
            if newest is None or mtime > newest[0]:
                newest = (mtime, sidecar)
        if newest is None:
            continue
        try:
            values = sidecar_fields(
                newest[1], newest[1] == darktable_sidecar_path(path))
        except (OSError, UnicodeDecodeError, ValueError, SyntaxError):
            continue                    # being written, or not XMP
        changed = _differs(item, values)
        if changed:
            found.append(Outside(item.uuid, newest[1], changed))
    return found


def apply(item: Media, outside: Outside) -> None:
    """Give a media what the other program set."""
    for key, value in outside.values.items():
        setattr(item, key, value)
