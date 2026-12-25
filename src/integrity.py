# integrity.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Are the media files still those that were imported?

Each media keeps the blake2b checksum of its file, made when it was
copied from the card (and again when Carnet writes into a JPEG). When a
project opens, its files are read again in the background and compared:

- damaged: the content differs but the file was not written since it
  was imported (a disk, a card or a copy that failed): the only case
  shown;
- rewritten: a program wrote into it after the import (Carnet itself,
  a photo editor, you): its new content quietly becomes the reference
  (`checksum` gives it);
- ok.

To spare the disks, a file is read again only when it was never checked
on this computer, when its size or date changed, or a month after its
last check (`media_checks`, kept by this computer only). Missing files
are the business of the media folder's watch. This module does not
import GTK.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .media import Cancelled, checksum

OK, DAMAGED, REWRITTEN = 'ok', 'damaged', 'rewritten'
AGAIN = timedelta(days=30)
MARGIN = 120                    # seconds: the import itself writes files


@dataclass
class Check:
    uuid: str
    path: Path
    size: int
    mtime_ns: int
    state: str
    checksum: str = ''          # of the file as it is now


def _stamp(text: str) -> float | None:
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def due(items: Iterable[tuple[object, Path]], checks: dict,
        now: datetime | None = None) -> list[tuple[object, Path]]:
    """The media (with their file) to read again."""
    now = now or datetime.now(timezone.utc)
    found = []
    for media, path in items:
        if not media.checksum or path is None:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue                    # missing: not this module's
        last = checks.get(media.uuid)
        if last is None or last['size'] != stat.st_size or \
                last['mtime_ns'] != stat.st_mtime_ns or \
                last['state'] != OK:
            found.append((media, path))
            continue
        when = _stamp(last['checked_at'])
        if when is None or now.timestamp() - when > AGAIN.total_seconds():
            found.append((media, path))
    return found


def verify(items: list[tuple[object, Path]],
           progress: Callable[[int], None] = lambda _n: None,
           cancelled: Callable[[], bool] = lambda: False) -> list[Check]:
    """Read the files whole and compare them with their checksum."""
    found = []
    for media, path in items:
        try:
            stat = path.stat()
            total = checksum(path, progress, cancelled)
        except Cancelled:
            raise
        except OSError:
            continue
        if total == media.checksum:
            state = OK
        else:
            imported = _stamp(media.imported_at)
            written = stat.st_mtime_ns / 1e9
            state = REWRITTEN if imported is not None and \
                written > imported + MARGIN else DAMAGED
        found.append(Check(media.uuid, path, stat.st_size, stat.st_mtime_ns,
                           state, total))
    return found
