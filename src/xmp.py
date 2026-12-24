# xmp.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Writing what Carnet knows of a media into the media files themselves.

Caption, tags, place, people, rating, the reportage (as the event), the
author and the copyright are written as standard IPTC/XMP fields, which
Lightroom, darktable, Photo Mechanic, digiKam and the agencies read:

Only photos: the XMP of videos and sounds is read by almost nothing
(Resolve does not, sound uses BWF and iXML), and the originals are never
changed; their metadata stays in Carnet (`written_for`).

* RAW files get an XMP sidecar next to them: Adobe's
  `DSC_0001.xmp` (Lightroom, Bridge, Capture One, Photo Mechanic,
  digiKam) and darktable's `DSC_0001.NEF.xmp`, or one of them (see
  SIDECAR_STYLES). An existing sidecar is updated: what other software
  wrote in it (develop settings…) is kept;
* the JPEG, TIFF, PNG, WebP and HEIF files imported get a sidecar just
  the same: nothing is ever written into an original;
* the copies made for a delivery or an agency get the fields inside
  them, as editors expect, when GExiv2 is installed (else a sidecar).

A RAW and a JPEG of the same name (DSC_0001.NEF, DSC_0001.JPG) would
share `DSC_0001.xmp`: it is the RAW's, and the JPEG only has
`DSC_0001.JPG.xmp`, whatever the style. RapidRAW sorts them the same way
(see `owns_short_name`).

The rating is xmp:Rating (-1: rejected, as Bridge and darktable do); the
colour label is xmp:Label (Lightroom's names) and darktable:colorlabels.
RapidRAW (its XMP sync on) reads x.xmp: xmp:Rating (-1 = reject),
xmp:Label, dc:subject; a rating it already has is kept.

A field Carnet has no value for is removed, so that clearing a caption
in Carnet clears it in the files. This module does not import GTK.
"""

from __future__ import annotations

import copy
import io
import os
import shutil
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from .geo import xmp_coordinate
from .media import PHOTO, VIDEO, is_raw, kind_of

NS = {
    'x': 'adobe:ns:meta/',
    'rdf': 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
    'dc': 'http://purl.org/dc/elements/1.1/',
    'xmp': 'http://ns.adobe.com/xap/1.0/',
    'photoshop': 'http://ns.adobe.com/photoshop/1.0/',
    'Iptc4xmpCore': 'http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/',
    'Iptc4xmpExt': 'http://iptc.org/std/Iptc4xmpExt/2008-02-29/',
    'darktable': 'http://darktable.sf.net/',
    'exif': 'http://ns.adobe.com/exif/1.0/',
    'xml': 'http://www.w3.org/XML/1998/namespace',
}
EMBEDDED = frozenset({'.jpg', '.jpeg', '.tif', '.tiff', '.png', '.webp',
                      '.heic', '.heif', '.hif'})
ADOBE, DARKTABLE, BOTH = 'adobe', 'darktable', 'both'
SIDECAR_STYLES = (BOTH, ADOBE, DARKTABLE)
# Carnet's labels -> Lightroom's xmp:Label, and darktable's numbers.
LABEL_NAMES = {'red': 'Red', 'yellow': 'Yellow', 'green': 'Green',
               'blue': 'Blue', 'purple': 'Purple'}
DARKTABLE_LABELS = {'red': '0', 'yellow': '1', 'green': '2', 'blue': '3',
                    'purple': '4'}
PACKET_START = '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
PACKET_END = '\n<?xpacket end="w"?>\n'


@dataclass
class Fields:
    """What is written for a media ('' or empty: removed)."""

    caption: str = ''
    tags: list[str] = field(default_factory=list)
    place: str = ''
    people: list[str] = field(default_factory=list)
    rating: int = 0                 # 1 to 5; -1: rejected
    label: str = ''                 # 'red', 'yellow', 'green'…
    event: str = ''                 # the reportage
    created: str = ''               # 'YYYY-MM-DDTHH:MM:SS'
    author: str = ''
    rights: str = ''
    latitude: float | None = None
    longitude: float | None = None
    # For deliveries: written only when given, never removed.
    headline: str = ''
    credit: str = ''                # 'Author / Agency'
    source: str = ''
    city: str = ''
    country: str = ''


def split_place(place: str) -> tuple[str, str]:
    """(city, country) of 'Kalsaka, Burkina Faso' or 'Agadez (Niger)'."""
    place = place.strip()
    if '(' in place and place.endswith(')'):
        city, _sep, country = place[:-1].partition('(')
        return city.strip(), country.strip()
    if ',' in place:
        city, _sep, country = place.rpartition(',')
        return city.strip(), country.strip()
    return place, ''


def _q(name: str) -> str:
    prefix, _sep, local = name.partition(':')
    return f'{{{NS[prefix]}}}{local}'


# (XMP property, kind of value, attribute of Fields)
PROPERTIES = (
    ('dc:description', 'alt', 'caption'),
    ('dc:subject', 'bag', 'tags'),
    ('Iptc4xmpCore:Location', 'text', 'place'),
    ('photoshop:City', 'text', 'city'),
    ('photoshop:Country', 'text', 'country'),
    ('Iptc4xmpExt:PersonInImage', 'bag', 'people'),
    ('xmp:Rating', 'text', 'rating'),
    ('xmp:Label', 'text', 'label_name'),
    ('darktable:colorlabels', 'seq', 'label_number'),
    ('Iptc4xmpExt:Event', 'alt', 'event'),
    ('photoshop:DateCreated', 'text', 'created'),
    ('dc:creator', 'seq', 'author'),
    ('dc:rights', 'alt', 'rights'),
    ('exif:GPSLatitude', 'text', 'gps_latitude'),
    ('exif:GPSLongitude', 'text', 'gps_longitude'),
)


def sidecar_path(path: Path) -> Path:
    """Where the XMP sidecar of a media file goes (Adobe's convention)."""
    return path.with_suffix('.xmp')


def darktable_sidecar_path(path: Path) -> Path:
    """darktable's sidecar: the whole file name, plus '.xmp'."""
    return path.with_name(path.name + '.xmp')


def _rank(name: str) -> tuple[int, str]:
    """Who comes first among files of the same name: the RAW, then the
    video, then the other pictures (as RapidRAW sorts them)."""
    return (0 if is_raw(name) else 1 if kind_of(name) == VIDEO else 2,
            name.lower())


def _stem(name: str) -> str:
    return os.path.splitext(name)[0].lower()


def _firsts(names: Iterable[str]) -> dict[str, str]:
    """Of the files of a folder: stem -> the photo or video that has
    `<stem>.xmp`."""
    firsts: dict[str, str] = {}
    for name in names:
        if kind_of(name) in (PHOTO, VIDEO):
            stem = _stem(name)
            if stem not in firsts or _rank(name) < _rank(firsts[stem]):
                firsts[stem] = name
    return firsts


def without_short_name(relatives: Iterable[str]) -> set[str]:
    """Of the media of a project (their paths), those whose `x.xmp` is
    another's: a JPEG beside its RAW."""
    folders: dict[str, list[str]] = {}
    for relative in relatives:
        folder, name = os.path.split(relative)
        folders.setdefault(folder, []).append(name)
    found = set()
    for folder, names in folders.items():
        firsts = _firsts(names)
        found |= {os.path.join(folder, name) for name in names
                  if firsts.get(_stem(name), name) != name}
    return found


LISTED = 2.0            # seconds a folder's list is used again
_listed: dict[Path, tuple[float, int | None, dict[str, str]]] = {}


def owns_short_name(path: Path) -> bool:
    """Whether `x.xmp` is the sidecar of this file, rather than of
    another file of the same name beside it (its RAW)."""
    folder = path.parent
    now, mtime = time.monotonic(), _mtime(folder)
    known = _listed.get(folder)
    if known is None or known[1] != mtime or now - known[0] > LISTED:
        try:
            names = os.listdir(folder)
        except OSError:
            names = []
        if len(_listed) > 64:
            _listed.clear()
        known = _listed[folder] = (now, mtime, _firsts(names))
    first = known[2].get(_stem(path.name), path.name)
    return first == path.name or _rank(path.name) < _rank(first)


def sidecar_paths(path: Path, style: str = BOTH) -> list[Path]:
    """The sidecars of a media file, in this style; never another
    file's."""
    if not owns_short_name(path):
        return [darktable_sidecar_path(path)]
    paths = []
    if style in (BOTH, ADOBE):
        paths.append(sidecar_path(path))
    if style in (BOTH, DARKTABLE):
        paths.append(darktable_sidecar_path(path))
    return paths


def writes_inside(path: Path) -> bool:
    """Whether the fields go inside the file rather than in a sidecar."""
    return path.suffix.lower() in EMBEDDED and not is_raw(path.name)


def _values(fields: Fields, attribute: str) -> list[str]:
    if attribute == 'label_name':
        name = LABEL_NAMES.get(fields.label)
        return [name] if name else []
    if attribute == 'label_number':
        number = DARKTABLE_LABELS.get(fields.label)
        return [number] if number else []
    if attribute in ('iptc_date', 'iptc_time'):
        if not (fields.headline or fields.credit) or \
                len(fields.created) < 19:
            return []                   # only for deliveries
        if attribute == 'iptc_date':
            return [fields.created[:10]]
        return [fields.created[11:19]]
    if attribute in ('gps_latitude', 'gps_longitude'):
        if fields.latitude is None or fields.longitude is None:
            return []
        if attribute == 'gps_latitude':
            return [xmp_coordinate(fields.latitude, 'N', 'S')]
        return [xmp_coordinate(fields.longitude, 'E', 'W')]
    value = getattr(fields, attribute)
    if attribute == 'rating':
        return [str(value)] if value else []
    if isinstance(value, list):
        return [v for v in value if v]
    return [value] if value else []


# -- sidecars -------------------------------------------------------------

def _register(text: str) -> None:
    """Keep the prefixes the file uses (ElementTree would rename them)."""
    for _event, (prefix, uri) in ET.iterparse(io.StringIO(text),
                                              events=('start-ns',)):
        if prefix and prefix not in ('xml',):
            ET.register_namespace(prefix, uri)
    for prefix, uri in NS.items():
        if prefix != 'xml':
            ET.register_namespace(prefix, uri)


def _empty() -> ET.Element:
    root = ET.Element(_q('x:xmpmeta'))
    rdf = ET.SubElement(root, _q('rdf:RDF'))
    ET.SubElement(rdf, _q('rdf:Description'), {_q('rdf:about'): ''})
    return root


def _parsed(existing: str) -> tuple[ET.Element, list[ET.Element]]:
    """The root of an XMP text and its descriptions (made if none), with
    Carnet's properties taken out. Raises ET.ParseError."""
    text = existing.strip()
    if text:
        _register(text)
        root = ET.fromstring(text)   # the xpacket instructions are skipped
        if root.tag == _q('rdf:RDF'):
            wrapper = ET.Element(_q('x:xmpmeta'))
            wrapper.append(root)
            root = wrapper
    else:
        _register('<a/>')
        root = _empty()
    rdf = root.find(_q('rdf:RDF'))
    if rdf is None:
        rdf = ET.SubElement(root, _q('rdf:RDF'))
    descriptions = rdf.findall(_q('rdf:Description'))
    if not descriptions:
        descriptions = [ET.SubElement(rdf, _q('rdf:Description'),
                                      {_q('rdf:about'): ''})]
    for name, _kind, _attribute in PROPERTIES:
        tag = _q(name)
        for description in descriptions:
            description.attrib.pop(tag, None)
            for child in description.findall(tag):
                description.remove(child)
    return root, descriptions


def merge_sidecar_text(ours: str, theirs: str) -> str:
    """A sidecar changed elsewhere (`theirs`: a darktable history, other
    programs' fields…) with Carnet's properties as `ours` says them:
    nothing of either is lost. Raises ET.ParseError."""
    _register(ours)
    mine = ET.fromstring(ours.strip())
    root, descriptions = _parsed(theirs)
    target = descriptions[0]
    for name, _kind, _attribute in PROPERTIES:
        tag = _q(name)
        for description in mine.iter(_q('rdf:Description')):
            if tag in description.attrib:
                target.set(tag, description.attrib[tag])
            for child in description.findall(tag):
                target.append(copy.deepcopy(child))
    ET.indent(root)
    return PACKET_START + ET.tostring(root, encoding='unicode') + PACKET_END


def replace_text(path: Path, text: str, before: int | None) -> None:
    """Write a sidecar's new text, as `write_sidecar` does: on the disk
    before its name, never over what another program wrote since
    `before` (its mtime when read; OSError then)."""
    partial = path.with_name(f'.{path.name}.{uuid4().hex[:12]}.part')
    try:
        with open(partial, 'x', encoding='utf-8') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        _unchanged(path, before)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def update_sidecar_text(existing: str, fields: Fields) -> str:
    """The XMP text with Carnet's fields set, everything else kept."""
    root, descriptions = _parsed(existing)
    target = descriptions[0]
    for name, kind, attribute in PROPERTIES:
        values = _values(fields, attribute)
        if not values:
            continue
        element = ET.SubElement(target, _q(name))
        if kind == 'text':
            element.text = values[0]
            continue
        container = ET.SubElement(element, _q(
            {'alt': 'rdf:Alt', 'bag': 'rdf:Bag', 'seq': 'rdf:Seq'}[kind]))
        for value in values[:1] if kind == 'alt' else values:
            item = ET.SubElement(container, _q('rdf:li'))
            if kind == 'alt':
                item.set(_q('xml:lang'), 'x-default')
            item.text = value
    ET.indent(root)
    return PACKET_START + ET.tostring(root, encoding='unicode') + PACKET_END


def read_values(path: Path) -> dict[str, list[str]]:
    """The values of the properties Carnet knows that a sidecar holds,
    by attribute of Fields (as `PROPERTIES` names them); absent ones are
    left out."""
    found: dict[str, list[str]] = {}
    root = ET.fromstring(path.read_text(encoding='utf-8').strip())
    for description in root.iter(_q('rdf:Description')):
        for name, _kind, attribute in PROPERTIES:
            tag = _q(name)
            values = []
            if tag in description.attrib:
                values = [description.attrib[tag]]
            for element in description.findall(tag):
                items = element.findall('.//' + _q('rdf:li'))
                values += [i.text or '' for i in items] if items \
                    else [element.text or '']
            if tag in description.attrib or description.find(tag) \
                    is not None:
                found.setdefault(attribute, []).extend(values)
    return found


def written_by_darktable(path: Path) -> bool:
    """Whether darktable wrote this sidecar (it keeps its version)."""
    try:
        return 'darktable:xmp_version' in path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return False


def read_sidecar(path: Path) -> Fields:
    """What a sidecar says (used to check what was written)."""
    fields = Fields()
    for attribute, values in read_values(path).items():
        if not values:
            continue
        if attribute == 'rating':
            fields.rating = int(values[0])
        elif attribute == 'label_name':
            names = {v: k for k, v in LABEL_NAMES.items()}
            fields.label = names.get(values[0], '')
        elif attribute == 'label_number':
            continue
        elif attribute in ('gps_latitude', 'gps_longitude'):
            text = values[0]
            number = float(text[:-1].split(',')[0]) + float(
                text[:-1].split(',')[1]) / 60
            if text[-1] in 'SW':
                number = -number
            setattr(fields, 'latitude' if attribute == 'gps_latitude'
                    else 'longitude', round(number, 6))
        elif isinstance(getattr(fields, attribute), list):
            setattr(fields, attribute, values)
        else:
            setattr(fields, attribute, values[0])
    return fields


def _mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _unchanged(path: Path, before: int | None) -> None:
    """Raise OSError if another program wrote the file meanwhile: what
    it wrote is never replaced (written again later, see
    metadata_writer, after taking what it says)."""
    if _mtime(path) != before:
        raise OSError(f'{path.name} changed by another program meanwhile')


def write_sidecar(path: Path, fields: Fields,
                  style: str = BOTH) -> Path:
    """Create or update the sidecar(s) of a media file; returns the first.
    """
    written = []
    for sidecar in sidecar_paths(path, style):
        before = _mtime(sidecar)
        existing = sidecar.read_text(encoding='utf-8') \
            if sidecar.is_file() else ''
        text = update_sidecar_text(existing, fields)
        # A name of its own: two writers never share the temporary file.
        partial = sidecar.with_name(f'.{sidecar.name}.{uuid4().hex[:12]}'
                                    f'.part')
        try:
            with open(partial, 'x', encoding='utf-8') as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())  # on the disk before its name
            _unchanged(sidecar, before)
            partial.replace(sidecar)
        finally:
            partial.unlink(missing_ok=True)
        written.append(sidecar)
    return written[0]


# -- inside the files -------------------------------------------------------

IPTC = (
    ('Iptc.Application2.Caption', 'caption', False),
    ('Iptc.Application2.Keywords', 'tags', True),
    ('Iptc.Application2.SubLocation', 'place', False),
    ('Iptc.Application2.Byline', 'author', False),
    ('Iptc.Application2.Copyright', 'rights', False),
)
# Delivery fields (agencies, editors' desks): set when given, else left.
IPTC_DELIVERY = (
    ('Iptc.Application2.Headline', 'headline'),
    ('Iptc.Application2.Credit', 'credit'),
    ('Iptc.Application2.Source', 'source'),
    ('Iptc.Application2.City', 'city'),
    ('Iptc.Application2.CountryName', 'country'),
    ('Iptc.Application2.DateCreated', 'iptc_date'),
    ('Iptc.Application2.TimeCreated', 'iptc_time'),
)
XMP_DELIVERY = (
    ('Xmp.photoshop.Headline', 'headline'),
    ('Xmp.photoshop.Credit', 'credit'),
    ('Xmp.photoshop.Source', 'source'),
    ('Xmp.photoshop.City', 'city'),
    ('Xmp.photoshop.Country', 'country'),
)
XMP_EMBEDDED = (
    ('Xmp.dc.description', 'caption', 'alt'),
    ('Xmp.dc.subject', 'tags', 'bag'),
    ('Xmp.iptc.Location', 'place', 'text'),
    ('Xmp.iptcExt.PersonInImage', 'people', 'bag'),
    ('Xmp.xmp.Rating', 'rating', 'text'),
    ('Xmp.xmp.Label', 'label_name', 'text'),
    ('Xmp.iptcExt.Event', 'event', 'alt'),
    ('Xmp.photoshop.DateCreated', 'created', 'text'),
    ('Xmp.dc.creator', 'author', 'seq'),
    ('Xmp.dc.rights', 'rights', 'alt'),
)


def gexiv2():
    """The GExiv2 module, or None when it is not installed."""
    try:
        import gi
        try:
            gi.require_version('GExiv2', '0.16')
        except ValueError:
            gi.require_version('GExiv2', '0.10')
        from gi.repository import GExiv2
        GExiv2.initialize()
        return GExiv2
    except (ImportError, ValueError):
        return None


def position(metadata) -> tuple[float, float] | None:
    """Latitude and longitude that a GExiv2 metadata holds (0.16 gives
    longitude, latitude and altitude; older ones, first, whether it
    could), None: none, or 0, 0."""
    try:
        *said, longitude, latitude, _altitude = metadata.get_gps_info()
    except Exception:  # noqa: BLE001 - none
        return None
    if (said and not said[0]) or not (abs(latitude) <= 90
                                      and abs(longitude) <= 180):
        return None                 # not a number, too
    return (latitude, longitude) if (latitude, longitude) != (0, 0) else None


def write_inside(path: Path, fields: Fields) -> None:
    """Set the fields inside an image file. Raises OSError on failure.

    Written into a copy that then takes the file's place: the photo is
    never left half written (a crash, a full disk) and whoever reads it
    meanwhile sees the old one, whole."""
    module = gexiv2()
    if module is None:
        raise OSError('GExiv2 is not installed')
    partial = path.with_name(f'.{path.name}.{uuid4().hex[:12]}.part')
    try:
        before = _mtime(path)
        shutil.copy2(path, partial)
        _write_inside(module, partial, fields)
        _on_disk(partial)       # never a photo renamed before written
        _unchanged(path, before)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def _on_disk(path: Path) -> None:
    """Wait until a file written is on the disk (a power cut then
    leaves the old version or the new, never an empty file)."""
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _write_inside(module, path: Path, fields: Fields) -> None:
    from gi.repository import GLib
    try:
        metadata = module.Metadata()
        metadata.open_path(str(path))
        # IPTC text is read as Latin-1 unless the file says it is UTF-8.
        metadata.set_tag_string('Iptc.Envelope.CharacterSet', '\x1b%G')
        for tag, attribute, repeated in IPTC:
            values = _values(fields, attribute)
            metadata.clear_tag(tag)
            if values:
                if repeated:
                    metadata.set_tag_multiple(tag, values)
                else:
                    metadata.set_tag_string(tag, values[0][:2000])
        for tag, attribute, kind in XMP_EMBEDDED:
            values = _values(fields, attribute)
            metadata.clear_tag(tag)
            if not values:
                continue
            if kind == 'alt':
                metadata.set_tag_string(tag,
                                        f'lang="x-default" {values[0]}')
            elif kind == 'text':
                metadata.set_tag_string(tag, values[0])
            else:
                metadata.set_tag_multiple(tag, values)
        if fields.latitude is not None and fields.longitude is not None:
            metadata.set_gps_info(fields.longitude, fields.latitude, 0.0)
        for tag, attribute in IPTC_DELIVERY + XMP_DELIVERY:
            values = _values(fields, attribute)
            if values:
                metadata.set_tag_string(tag, values[0][:2000])
        metadata.save_file(str(path))
    except GLib.Error as error:
        raise OSError(error.message) from error


SORTING_TAGS = ('Xmp.xmp.Rating', 'Xmp.xmp.Label', 'Xmp.darktable.colorlabels',
                'Xmp.MicrosoftPhoto.Rating', 'Exif.Image.Rating',
                'Exif.Image.RatingPercent')


def strip_sorting(path: Path) -> None:
    """Remove the stars and colour labels of an image (written by Carnet
    or a RAW editor): they are the photographer's, not the editor's.
    Raises OSError on failure."""
    module = gexiv2()
    if module is None:
        raise OSError('GExiv2 is not installed')
    from gi.repository import GLib
    try:
        metadata = module.Metadata()
        metadata.open_path(str(path))
        for tag in SORTING_TAGS:
            metadata.clear_tag(tag)
        metadata.save_file(str(path))
    except GLib.Error as error:
        raise OSError(error.message) from error


def holds(path: Path, fields: Fields, inside: bool = True,
          style: str = BOTH) -> bool:
    """Whether the file (or its sidecars) already says what `write`
    would write: then it need not be written (False if unsure)."""
    try:
        if inside and writes_inside(path) and gexiv2() is not None:
            return _holds_inside(path, fields)
        for sidecar in sidecar_paths(path, style):
            if not sidecar.is_file():
                return False
            found = read_values(sidecar)
            for _name, kind, attribute in PROPERTIES:
                wanted = _values(fields, attribute)
                if kind == 'alt':
                    wanted = wanted[:1]
                if found.get(attribute, []) != wanted:
                    return False
        return True
    except Exception:  # noqa: BLE001 - unreadable: written again
        return False


def _holds_inside(path: Path, fields: Fields) -> bool:
    metadata = gexiv2().Metadata()
    metadata.open_path(str(path))
    for tag, attribute, kind in XMP_EMBEDDED:
        wanted = _values(fields, attribute)
        if kind in ('bag', 'seq'):
            found = list(metadata.get_tag_multiple(tag) or []) \
                if metadata.has_tag(tag) else []
        else:
            text = metadata.get_tag_string(tag) \
                if metadata.has_tag(tag) else ''
            if kind == 'alt' and text.startswith('lang="x-default" '):
                text = text[len('lang="x-default" '):]
            found = [text] if text else []
            wanted = wanted[:1]
        if found != wanted:
            return False
    if fields.latitude is not None and fields.longitude is not None:
        found = position(metadata)
        if found is None or abs(found[0] - fields.latitude) > 1e-5 or \
                abs(found[1] - fields.longitude) > 1e-5:
            return False
    return True


def written_for(kind: str) -> bool:
    """Whether Carnet writes the metadata of this kind of media into
    the files: photos only."""
    return kind == 'photo'


def write(path: Path, fields: Fields, inside: bool = True,
          style: str = BOTH) -> Path:
    """Write the fields where they belong for this file; returns the file
    written (the media itself, or its sidecar)."""
    if inside and writes_inside(path) and gexiv2() is not None:
        write_inside(path, fields)
        return path
    return write_sidecar(path, fields, style)


def fields_for(media, project_title: str, people: dict[int, str],
               author: str = '', rights: str = '',
               extra_tags: Iterable[str] = ()) -> Fields:
    """The fields of a `db.Media`."""
    city, country = split_place(media.place)
    return Fields(
        caption=media.caption, tags=[*media.tags, *extra_tags],
        place=media.place, city=city, country=country,
        people=[people[p] for p in media.people if p in people],
        rating=media.rating, label=media.label, event=project_title,
        created=media.captured_at, author=author, rights=rights,
        latitude=media.latitude, longitude=media.longitude)
