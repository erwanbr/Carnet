# agency.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sending photos to an agency or a newsroom, from the field.

Agencies receive photos on an FTP (or SFTP) server, captioned inside
(IPTC/XMP): the photos are prepared as for a delivery (`delivery`), made
smaller if the connection is poor (a satellite terminal), then sent one
by one under a temporary name, renamed once their size is checked
(`cloud.send_file`). What was sent is remembered for each agency and
project: sending again, after a cut connection or new photos, only sends
what is missing or has changed. A photo not developed yet can go as its RAW
file, untouched, its caption in an XMP sidecar. Passwords stay in
GNOME's keyring, saved when connecting from the preferences
(`cloud.mount`). This module does not import GTK.
"""

from __future__ import annotations

import json
import re
import unicodedata
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from gi.repository import Gio

from .cloud import (Cancelled, CloudError, Throttle, _make_dirs, mount,
                    send_file)
from .delivery import Delivered
from .media import is_raw
from .xmp import sidecar_path

SIZES = (0, 3000, 1600)             # longest side; 0: as developed


@dataclass
class Agency:
    """Where photos are sent: a server folder (GIO URI)."""

    id: str
    name: str
    uri: str
    longest: int = 0

    @property
    def folder(self) -> Gio.File:
        return Gio.File.new_for_uri(self.uri)


def load_agencies(db) -> list[Agency]:
    try:
        data = json.loads(db.get_setting('agencies', '[]'))
    except ValueError:
        return []
    found = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get('id') and item.get('uri'):
            longest = item.get('longest', 0)
            found.append(Agency(
                str(item['id']), str(item.get('name') or item['uri']),
                str(item['uri']),
                longest if longest in SIZES else 0))
    return found


def save_agencies(db, agencies: list[Agency]) -> None:
    db.set_setting('agencies', json.dumps(
        [asdict(a) for a in agencies], ensure_ascii=False))


def _sent_key(agency: Agency, project_uuid: str) -> str:
    return f'agency_sent:{agency.id}:{project_uuid}'


def sent(db, agency: Agency, project_uuid: str) -> dict[str, str]:
    """What this computer sent there: file name -> signature."""
    try:
        data = json.loads(db.get_setting(_sent_key(agency, project_uuid),
                                         '{}'))
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in data.items()} \
        if isinstance(data, dict) else {}


def remember(db, agency: Agency, project_uuid: str,
             done: dict[str, str]) -> None:
    db.set_setting(_sent_key(agency, project_uuid),
                   json.dumps(done, ensure_ascii=False, sort_keys=True))


def signature(updated_at: str, source: Path, longest: int) -> str:
    """Changes when the caption, the developed JPEG or the size do (a
    RAW file is always sent whole)."""
    longest = 0 if is_raw(source.name) else longest
    try:
        stat = source.stat()
        made = f'{stat.st_size}:{int(stat.st_mtime)}'
    except OSError:
        made = '?'
    return f'{updated_at}|{made}|{longest}'


@dataclass
class Report:
    sent: list[str] = field(default_factory=list)
    failed: str = ''                # why it stopped, if it did


def send(agency: Agency, files: list[tuple[str, Path]],
         cancel: threading.Event | None = None,
         progress: Callable[[int], None] = lambda _n: None,
         done: Callable[[str], None] = lambda _name: None,
         limit: int = 0) -> Report:
    """Send prepared files (name there, file here), in this order; stops
    at the first failure (the connection is gone: the rest waits for the
    next time). `done(name)` hears of each file arrived."""
    report = Report()
    folder = agency.folder
    try:
        mount(folder)
        _make_dirs(folder, None)
        throttle = Throttle(limit) if limit else None
        for name, path in files:
            send_file(path, folder.get_child(name), None, cancel, progress,
                      throttle)
            report.sent.append(name)
            done(name)
    except Cancelled:
        report.failed = 'stopped'
    except (CloudError, OSError) as error:
        report.failed = str(error)
    return report


def file_safe(text: str) -> str:
    """'Sahel, la route de l’or' -> 'sahel-la-route-de-lor': what any FTP
    server and any ingest system accept."""
    plain = unicodedata.normalize('NFKD', text).encode(
        'ascii', 'ignore').decode()
    plain = re.sub(r"['’]", '', plain.lower())
    return re.sub(r'[^a-z0-9]+', '-', plain).strip('-')[:40] or 'carnet'


def agency_names(items: list[tuple], title: str) -> list[Delivered]:
    """Names that stay the same from one sending to the next:
    sahel-la-route-de-lor_DSC_0042.jpg."""
    slug = file_safe(title)
    named, seen = [], set()
    for media, path in sorted(items, key=lambda pair: (
            pair[0].captured_at, pair[1].name)):
        name = f'{slug}_{path.stem}{path.suffix.lower() or ".jpg"}'
        if name in seen:
            continue
        seen.add(name)
        named.append(Delivered(media, path, name))
    return named


def files_to_send(items: list[Delivered], folder: Path,
                  ) -> list[tuple[str, Path]]:
    """What leaves for these photos (name there, file here): the copies
    prepared in `folder`, or the RAW files themselves (never copied nor
    written into), each after its sidecar so that a RAW that arrived has
    its caption."""
    files = []
    for item in items:
        if not is_raw(item.source.name):
            files.append((item.name, folder / item.name))
            continue
        sidecar = sidecar_path(folder / item.name)
        if sidecar.is_file():
            files.append((sidecar.name, sidecar))
        files.append((item.name, item.source))
    return files
