# delivery.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Delivering the chosen photos, as developed in a RAW editor.

The light table chooses RAW files (stars, colour labels); darktable,
Lightroom, RapidRaw… develop them and export JPEGs into a folder. To
find which JPEG comes from which RAW, Carnet reads in each JPEG:

- the name of its RAW, written by the editor (darktable:
  xmpMM:DerivedFrom, Lightroom: crs:RawFileName, others:
  xmpMM:PreservedFileName), or else the start of its own file name
  (DSC_0042.jpg, DSC_0042-2.jpg, DSC_0042_01.jpg…);
- the time the photo was taken (EXIF, kept by every editor) and the
  camera, which tell apart two cards that both had a DSC_0042.

A RAW can have several JPEGs (virtual copies, crops): all are kept, the
most recent first. The delivery copies them, numbered in the order they
were taken, with their caption, place, people, credit and position
written in, and a CSV of the captions for the editor. A photo taken in
RAW+JPEG and not developed is delivered as the camera's JPEG. This module
does not import GTK.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import tempfile
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

from .dates import caption_date
from .db import PHOTO, REJECTED, Media
from .exif import read_metadata
from .media import author_name
from .xmp import split_place

EXPORTED = {'.jpg', '.jpeg'}
XMP_HEADER = b'http://ns.adobe.com/xap/1.0/\x00'
_SOURCE_NAMES = re.compile(
    r'(?:xmpMM:DerivedFrom|crs:RawFileName|xmpMM:PreservedFileName)'
    r'\s*(?:=\s*"([^"]+)"|>([^<]+)<)')
_COPY_SUFFIX = re.compile(r'^[\s_\-.(]*(?:v|copy|copie)?[\s_\-.]*\d*\)?'
                          r'(?:[\s_\-.].*)?$', re.IGNORECASE)
_XMP_DATES = re.compile(
    r'(?:exif:DateTimeOriginal|photoshop:DateCreated|xmp:CreateDate)'
    r'\s*(?:=\s*"([^"]+)"|>([^<]+)<)')
HEADER_BYTES = 512 * 1024


@dataclass
class Exported:
    """What a developed JPEG says about where it comes from."""

    path: Path
    sources: list[str] = field(default_factory=list)   # RAW file names
    captured_at: str = ''
    camera: str = ''
    mtime: float = 0.0


@dataclass
class Selection:
    """Which photos are delivered: at least `stars`, and one of the
    `labels` if any are given (neither: every photo but the rejected
    ones). Photos showing one of the `left_out` people (who asked for
    anonymity) are not."""

    stars: int = 0
    labels: tuple[str, ...] = ()
    left_out: frozenset[int] = frozenset()

    def wants(self, media: Media) -> bool:
        if media.kind != PHOTO or media.rating == REJECTED or \
                media.is_note:
            return False
        if self.left_out.intersection(media.people):
            return False
        if self.stars and media.rating < self.stars:
            return False
        return not self.labels or media.label in self.labels


def _xmp_packet(data: bytes) -> str:
    """The XMP packet of a JPEG's header, '' if none."""
    at = data.find(XMP_HEADER)
    if at < 0:
        return ''
    end = data.find(b'<?xpacket end', at)
    end = end if end > 0 else min(len(data), at + 65536)
    return data[at + len(XMP_HEADER):end].decode('utf-8', 'replace')


def read_exported(path: Path) -> Exported:
    """The RAW names, time and camera a developed JPEG carries."""
    found = Exported(path)
    try:
        with open(path, 'rb') as handle:
            data = handle.read(HEADER_BYTES)
        found.mtime = path.stat().st_mtime
    except OSError:
        return found
    packet = _xmp_packet(data)
    for match in _SOURCE_NAMES.finditer(packet):
        name = (match.group(1) or match.group(2) or '').strip()
        name = name.replace('\\', '/').rpartition('/')[2]
        if name and name not in found.sources:
            found.sources.append(name)
    info = read_metadata(path)
    found.captured_at = info['captured_at'] or _xmp_date(packet)
    found.camera = info['camera']
    return found


def _xmp_date(packet: str) -> str:
    """The date the photo was taken, from XMP ('2026-11-16T10:56:49',
    the time zone left out: cameras keep local time)."""
    for match in _XMP_DATES.finditer(packet):
        text = (match.group(1) or match.group(2) or '').strip()
        text = text.replace(':', '-', 2) if text[4:5] == ':' else text
        text = text.replace(' ', 'T')
        if len(text) >= 19 and text[10] == 'T':
            return text[:19]
    return ''


def _stem(name: str) -> str:
    return name.rpartition('.')[0].casefold() if '.' in name \
        else name.casefold()


def _named_after(jpeg_stem: str, raw_stem: str) -> bool:
    """DSC_0042, DSC_0042-2, DSC_0042_01, DSC_0042 (copie 2)… but not
    DSC_00420."""
    if not jpeg_stem.startswith(raw_stem):
        return False
    rest = jpeg_stem[len(raw_stem):]
    return not rest or (not rest[0].isalnum()
                        and bool(_COPY_SUFFIX.match(rest)))


def _same_camera(a: str, b: str) -> bool:
    if not a or not b:
        return True
    a, b = a.casefold(), b.casefold()
    return a in b or b in a


def score(raw: Media, exported: Exported) -> int:
    """How surely a JPEG comes from a RAW (0: it does not)."""
    raw_name = Path(raw.original_name or raw.rel_path).name
    raw_stem = _stem(raw_name)
    named = any(_stem(source) == raw_stem for source in exported.sources)
    by_name = named or _named_after(_stem(exported.path.name), raw_stem)
    same_time = bool(exported.captured_at) and \
        exported.captured_at[:19] == raw.captured_at[:19]
    if exported.captured_at and raw.captured_at and not same_time:
        return 0                # another photo with the same name
    if not _same_camera(exported.camera, raw.camera):
        return 0
    points = (4 if named else 2 if by_name else 0) + (2 if same_time else 0)
    return points if by_name or (same_time and exported.camera) else 0


def find_developed(raws: Iterable[Media], folder: Path,
                   progress: Callable[[int], None] = lambda _n: None,
                   ) -> dict[str, list[Path]]:
    """Media uuid → its developed JPEGs (most recent first) under
    `folder` and its subfolders."""
    raws = list(raws)
    by_stem: dict[str, list[Media]] = {}
    by_time: dict[str, list[Media]] = {}
    for raw in raws:
        name = Path(raw.original_name or raw.rel_path).name
        by_stem.setdefault(_stem(name), []).append(raw)
        if raw.captured_at:
            by_time.setdefault(raw.captured_at[:19], []).append(raw)
    found: dict[str, list[Exported]] = {}
    count = 0
    for path in sorted(folder.rglob('*')):
        if path.suffix.lower() not in EXPORTED or not path.is_file() or \
                any(part.startswith('.') for part in
                    path.relative_to(folder).parts):
            continue
        count += 1
        progress(count)
        exported = read_exported(path)
        stem = _stem(path.name)
        candidates = {id(r): r for r in by_time.get(
            exported.captured_at[:19], [])}
        for source in exported.sources:
            for raw in by_stem.get(_stem(source), []):
                candidates[id(raw)] = raw
        for raw_stem, group in by_stem.items():
            if stem.startswith(raw_stem):
                for raw in group:
                    candidates[id(raw)] = raw
        scored = sorted(((score(raw, exported), raw)
                         for raw in candidates.values()),
                        key=lambda pair: -pair[0])
        if not scored or scored[0][0] == 0:
            continue
        if len(scored) > 1 and scored[1][0] == scored[0][0]:
            continue            # two RAWs fit as well: say nothing
        found.setdefault(scored[0][1].uuid, []).append(exported)
    return {uuid: [e.path for e in sorted(items, key=lambda e: -e.mtime)]
            for uuid, items in found.items()}


@dataclass
class Delivered:
    """A photo as delivered."""

    media: Media
    source: Path
    name: str


def delivery_names(items: list[tuple[Media, Path]], prefix: str = '',
                   story: list[str] | None = None) -> list[Delivered]:
    """Numbered names in the order the photos were taken, or that of the
    `story` (uuids, from a wall):
    '<prefix>01_DSC_0042.jpg' (several JPEGs of a RAW: 01a, 01b…)."""
    places = {uuid: n for n, uuid in enumerate(story or [])}
    order = sorted(items, key=lambda pair: (
        places.get(pair[0].uuid, len(places)), pair[0].captured_at,
        pair[0].rel_path))
    numbers: dict[str, int] = {}
    for media, _path in order:
        numbers.setdefault(media.uuid, len(numbers) + 1)
    width = max(2, len(str(len(numbers))))
    seen: dict[str, int] = {}
    named = []
    for media, path in order:
        copies = sum(1 for m, _p in order if m.uuid == media.uuid)
        index = seen.get(media.uuid, 0)
        seen[media.uuid] = index + 1
        letter = chr(ord('a') + index) if copies > 1 and index < 26 else ''
        number = f'{numbers[media.uuid]:0{width}d}{letter}'
        named.append(Delivered(media, path,
                               f'{prefix}{number}_{path.stem}'
                               f'{path.suffix.lower() or ".jpg"}'))
    return named


CSV_COLUMNS = ('file', 'caption', 'date', 'place', 'people', 'credit',
               'latitude', 'longitude', 'original')


def captions_csv(delivered: list[Delivered], people: dict[int, str],
                 credit: str, headers: dict[str, str] | None = None) -> str:
    """The captions, for the editor's desk."""
    headers = headers or {}
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([headers.get(c, c) for c in CSV_COLUMNS])
    for item in delivered:
        media = item.media
        writer.writerow([
            item.name, media.caption, media.captured_at.replace('T', ' '),
            media.place,
            ', '.join(people[p] for p in media.people if p in people),
            credit,
            '' if media.latitude is None else f'{media.latitude:.6f}',
            '' if media.longitude is None else f'{media.longitude:.6f}',
            Path(media.original_name or media.rel_path).name])
    return out.getvalue()


def resized_copy(source: Path, target: Path, longest: int) -> bool:
    """A smaller JPEG of `source` (`longest` pixels on its long side),
    keeping its metadata (EXIF, IPTC, XMP) when GExiv2 is installed.
    False when the photo is small enough already (nothing written)."""
    import gi
    gi.require_version('GdkPixbuf', '2.0')
    from gi.repository import GdkPixbuf
    pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(source))
    pixbuf = pixbuf.apply_embedded_orientation() or pixbuf
    width, height = pixbuf.get_width(), pixbuf.get_height()
    if max(width, height) <= longest:
        return False
    scale = longest / max(width, height)
    small = pixbuf.scale_simple(max(1, round(width * scale)),
                                max(1, round(height * scale)),
                                GdkPixbuf.InterpType.HYPER)
    small.savev(str(target), 'jpeg', ['quality'], ['90'])
    from .xmp import gexiv2
    module = gexiv2()
    if module is not None:
        try:
            metadata = module.Metadata()
            metadata.open_path(str(source))
            metadata.try_set_orientation(module.Orientation.NORMAL)
            metadata.try_set_metadata_pixel_width(small.get_width())
            metadata.try_set_metadata_pixel_height(small.get_height())
            metadata.save_file(str(target))
        except Exception:               # noqa: BLE001 the pixels matter
            pass
    return True


CAPTION_FIELDS = ('caption', 'place', 'city', 'country', 'date', 'people',
                  'author', 'agency', 'credit', 'title')

# What a press caption says besides the scene: where, when, by whom. As
# news agencies open it, with the place and the date…
DATELINE = '{CITY}, {country} — {date}: {caption} ({credit})'
# …or as the AP and World Press Photo ask: the scene, then place and date.
SCENE_FIRST = '{caption} — {city}, {country}, {date} ({credit})'
CAPTION_ALONE = '{caption}'

_FIELD = re.compile(r'\{(\w+)\}')
_EMPTY = '\uf8ff'                 # stands for a field with nothing to say
_FIRST = 0xe000                  # and these for the values, by number
_MARKS = ',:;/—–-'
_NO_CAPTION = '\u2060'         # stands for one still to be written


def caption_template(db) -> str:
    """The template of the delivered captions (Preferences › Metadata);
    `SCENE_FIRST` until another is chosen."""
    return db.get_setting('caption_template', SCENE_FIRST)


def caption_language(db) -> str:
    """The language the reporter writes captions in (Preferences ›
    Metadata), a two letter code; that of Carnet until one is chosen."""
    from .translation import user_language
    return db.get_setting('caption_language') or user_language()


def unknown_fields(template: str) -> list[str]:
    """The {fields} of a template that do not exist, as typed."""
    return [name for name in _FIELD.findall(template)
            if name.lower() not in CAPTION_FIELDS]


def credit_line(author: str, agency: str, rights: str = '') -> str:
    """'Author / Agency', or what there is of them."""
    if author and agency:
        return f'{author} / {agency}'
    return author or agency or rights


def caption_values(db, media: Media, people: dict[int, str],
                   title: str) -> dict[str, str]:
    """What the fields of the template say of a media (`people`: names by
    id; `title`: of the reportage)."""
    city, country = split_place(media.place)
    day = media.captured_at[:10]
    author, agency = author_name(db), db.get_setting('agency_name')
    return {
        'caption': media.caption, 'place': media.place, 'city': city,
        'country': country,
        'date': caption_date(date.fromisoformat(day), caption_language(db))
        if len(day) == 10 else '',
        'people': ', '.join(people[p] for p in media.people if p in people),
        'author': author, 'agency': agency,
        'credit': credit_line(author, agency, db.get_setting('copyright')),
        'title': title}


def added_by_template(db, media: Media) -> frozenset[str]:
    """What the template says beside the caption of this photo: 'place'
    (its town at least) and 'date', when they are known."""
    fields = {name.lower() for name in _FIELD.findall(caption_template(db))}
    added = set()
    if media.place.strip() and fields & {'place', 'city'}:
        added.add('place')
    if media.day and 'date' in fields:
        added.add('date')
    return frozenset(added)


def around_caption(db, media: Media, people: dict[int, str],
                   title: str) -> tuple[str, str]:
    """What is written before and after the caption once delivered."""
    written = media.caption.strip()
    media = replace(media, caption=written or _NO_CAPTION)
    values = caption_values(db, media, people, title)
    text = caption_text(caption_template(db), media, values)
    before, found, after = text.partition(media.caption)
    if not found:
        return '', text
    return before.strip(), after.strip() if written else after.lstrip(' ,')


def caption_text(template: str, media: Media, values: dict[str, str]
                 ) -> str:
    """The caption as delivered, from a template such as `DATELINE` (a
    field in capitals is written in capitals). Empty template: the
    caption. An empty field goes with the punctuation that led to it;
    what the values say is never touched."""
    if not template.strip():
        return media.caption
    said: list[str] = []

    def place(match: re.Match) -> str:
        name = match.group(1)
        value = values.get(name.lower(), '').strip()
        if not value:
            return _EMPTY
        said.append(value.upper() if name.isupper() else value)
        return chr(_FIRST + len(said) - 1)

    text = _FIELD.sub(place, template)
    text = re.sub(rf'\s*[{_MARKS}]?\s*{_EMPTY}', '', text)
    text = re.sub(rf'\(\s*[{_MARKS}]*\s*', '(', text)
    text = text.replace('()', '')
    text = re.sub(r'\s{2,}', ' ', text).strip()
    text = text.lstrip(' .' + _MARKS).rstrip(' ' + _MARKS)

    def value_of(match: re.Match) -> str:
        value = said[ord(match.group(1)) - _FIRST]
        # A caption with its full stop, and one in the template: one.
        return value if value[-1] in '.!?…' else value + match.group(2)

    return re.sub(rf'([{chr(_FIRST)}-{chr(_FIRST + 255)}])(\.?)', value_of,
                  text)


def deliver(delivered: list[Delivered], target: Path, csv_text: str,
            write: Callable[[Delivered, Path], None],
            as_zip: bool = False,
            progress: Callable[[int], None] = lambda _n: None,
            longest: int = 0) -> Path:
    """Copy the photos into the folder `target` (or a zip of that name),
    `write(item, copy)` putting the metadata in each copy; with
    `longest`, larger photos are made smaller. Returns what was made.
    The developed JPEGs are never modified."""
    if as_zip:
        # Built aside, so that nothing of the user's is ever removed.
        work = Path(tempfile.mkdtemp(dir=target.parent, prefix='.carnet-'))
        folder = work / target.stem
    else:
        folder = target
    folder.mkdir(parents=True, exist_ok=True)
    made = []
    for done, item in enumerate(delivered, start=1):
        copy = folder / item.name
        if not longest or not resized_copy(item.source, copy, longest):
            shutil.copyfile(item.source, copy)
        write(item, copy)
        made.append(copy)
        progress(done)
    captions = folder / 'captions.csv'
    captions.write_text(csv_text, encoding='utf-8')
    if not as_zip:
        return folder
    archive = target.with_suffix('.zip')
    partial = work / archive.name
    try:
        with zipfile.ZipFile(partial, 'w', zipfile.ZIP_STORED) as out:
            for path in [*made, captions]:
                out.write(path, f'{folder.name}/{path.name}')
        shutil.move(partial, archive)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return archive
