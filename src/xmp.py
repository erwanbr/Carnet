# xmp.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Writing what Carnet knows of a media into the media files themselves.

Caption, tags, place, people, rating, the reportage (as the event), the
author and the copyright are written as standard IPTC/XMP fields, which
Lightroom, darktable, Photo Mechanic, digiKam and the agencies read:

* RAW files, videos and sounds get an XMP sidecar next to them
  (`DSC_0001.xmp` for `DSC_0001.NEF`, as Adobe software does). An
  existing sidecar is updated: what other software wrote in it (develop
  settings…) is kept;
* JPEG, TIFF, PNG, WebP and HEIF files get the fields inside them, as
  agencies expect, when GExiv2 is installed (else a sidecar).

A field Carnet has no value for is removed, so that clearing a caption
in Carnet clears it in the files. This module does not import GTK.
"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .media import is_raw

NS = {
    'x': 'adobe:ns:meta/',
    'rdf': 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
    'dc': 'http://purl.org/dc/elements/1.1/',
    'xmp': 'http://ns.adobe.com/xap/1.0/',
    'photoshop': 'http://ns.adobe.com/photoshop/1.0/',
    'Iptc4xmpCore': 'http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/',
    'Iptc4xmpExt': 'http://iptc.org/std/Iptc4xmpExt/2008-02-29/',
    'xml': 'http://www.w3.org/XML/1998/namespace',
}
EMBEDDED = frozenset({'.jpg', '.jpeg', '.tif', '.tiff', '.png', '.webp',
                      '.heic', '.heif', '.hif'})
PACKET_START = '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
PACKET_END = '\n<?xpacket end="w"?>\n'


@dataclass
class Fields:
    """What is written for a media ('' or empty: removed)."""

    caption: str = ''
    tags: list[str] = field(default_factory=list)
    place: str = ''
    people: list[str] = field(default_factory=list)
    rating: int = 0
    event: str = ''                 # the reportage
    created: str = ''               # 'YYYY-MM-DDTHH:MM:SS'
    author: str = ''
    rights: str = ''


def _q(name: str) -> str:
    prefix, _sep, local = name.partition(':')
    return f'{{{NS[prefix]}}}{local}'


# (XMP property, kind of value, attribute of Fields)
PROPERTIES = (
    ('dc:description', 'alt', 'caption'),
    ('dc:subject', 'bag', 'tags'),
    ('Iptc4xmpCore:Location', 'text', 'place'),
    ('Iptc4xmpExt:PersonInImage', 'bag', 'people'),
    ('xmp:Rating', 'text', 'rating'),
    ('Iptc4xmpExt:Event', 'alt', 'event'),
    ('photoshop:DateCreated', 'text', 'created'),
    ('dc:creator', 'seq', 'author'),
    ('dc:rights', 'alt', 'rights'),
)


def sidecar_path(path: Path) -> Path:
    """Where the XMP sidecar of a media file goes (Adobe's convention)."""
    return path.with_suffix('.xmp')


def writes_inside(path: Path) -> bool:
    """Whether the fields go inside the file rather than in a sidecar."""
    return path.suffix.lower() in EMBEDDED and not is_raw(path.name)


def _values(fields: Fields, attribute: str) -> list[str]:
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


def update_sidecar_text(existing: str, fields: Fields) -> str:
    """The XMP text with Carnet's fields set, everything else kept."""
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


def read_sidecar(path: Path) -> Fields:
    """What a sidecar says (used to check what was written)."""
    fields = Fields()
    root = ET.fromstring(path.read_text(encoding='utf-8').strip())
    for description in root.iter(_q('rdf:Description')):
        for name, kind, attribute in PROPERTIES:
            tag = _q(name)
            values = []
            if tag in description.attrib:
                values = [description.attrib[tag]]
            for element in description.findall(tag):
                items = element.findall('.//' + _q('rdf:li'))
                values += [i.text or '' for i in items] if items \
                    else [element.text or '']
            if not values:
                continue
            if attribute == 'rating':
                fields.rating = int(values[0])
            elif isinstance(getattr(fields, attribute), list):
                setattr(fields, attribute, values)
            else:
                setattr(fields, attribute, values[0])
    return fields


def write_sidecar(path: Path, fields: Fields) -> Path:
    """Create or update the sidecar of a media file; returns its path."""
    sidecar = sidecar_path(path)
    existing = sidecar.read_text(encoding='utf-8') if sidecar.is_file() \
        else ''
    text = update_sidecar_text(existing, fields)
    partial = sidecar.with_name(f'.{sidecar.name}.part')
    partial.write_text(text, encoding='utf-8')
    partial.replace(sidecar)
    return sidecar


# -- inside the files -------------------------------------------------------

IPTC = (
    ('Iptc.Application2.Caption', 'caption', False),
    ('Iptc.Application2.Keywords', 'tags', True),
    ('Iptc.Application2.SubLocation', 'place', False),
    ('Iptc.Application2.Byline', 'author', False),
    ('Iptc.Application2.Copyright', 'rights', False),
)
XMP_EMBEDDED = (
    ('Xmp.dc.description', 'caption', 'alt'),
    ('Xmp.dc.subject', 'tags', 'bag'),
    ('Xmp.iptc.Location', 'place', 'text'),
    ('Xmp.iptcExt.PersonInImage', 'people', 'bag'),
    ('Xmp.xmp.Rating', 'rating', 'text'),
    ('Xmp.iptcExt.Event', 'event', 'alt'),
    ('Xmp.photoshop.DateCreated', 'created', 'text'),
    ('Xmp.dc.creator', 'author', 'seq'),
    ('Xmp.dc.rights', 'rights', 'alt'),
)


def gexiv2():
    """The GExiv2 module, or None when it is not installed."""
    try:
        import gi
        gi.require_version('GExiv2', '0.16')
        from gi.repository import GExiv2
        GExiv2.initialize()
        return GExiv2
    except (ImportError, ValueError):
        return None


def write_inside(path: Path, fields: Fields) -> None:
    """Set the fields inside an image file. Raises OSError on failure."""
    module = gexiv2()
    if module is None:
        raise OSError('GExiv2 is not installed')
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
        metadata.save_file(str(path))
    except GLib.Error as error:
        raise OSError(error.message) from error


def write(path: Path, fields: Fields, inside: bool = True) -> Path:
    """Write the fields where they belong for this file; returns the file
    written (the media itself, or its sidecar)."""
    if inside and writes_inside(path) and gexiv2() is not None:
        write_inside(path, fields)
        return path
    return write_sidecar(path, fields)


def fields_for(media, project_title: str, people: dict[int, str],
               author: str = '', rights: str = '',
               extra_tags: Iterable[str] = ()) -> Fields:
    """The fields of a `db.Media`."""
    return Fields(
        caption=media.caption, tags=[*media.tags, *extra_tags],
        place=media.place,
        people=[people[p] for p in media.people if p in people],
        rating=media.rating, event=project_title,
        created=media.captured_at, author=author, rights=rights)
