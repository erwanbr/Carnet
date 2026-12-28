# photo_notes.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Photos that are notes: a page of a notebook, a badge, a business card,
photographed to remember the names of the people around it.

All on this computer. OpenCV first says how much writing a photo holds
(fast: every photo). The few that hold enough are read by Tesseract, if
it is installed (see `ocr`): the names of an identity card are taken from
it, and Gemma finds those of a long printed text it read well. Else Gemma
looks at the photo itself: it sees the writing alone, enlarged, and gives
the names.
The reporter checks them before anything is written (see
`notes_dialog`). This module does not import GTK.

What was read is kept with the media (`Media.note_read`, JSON):
{"names": [{"name", "about", "anonymous", "person", "photos"}, …],
 "lines": [[x, y, width, height], …]}, the lines from 0 to 1.
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import faces, gemma, ocr
from .transcription import Model, TranscriptionError

DETECTOR = Model(
    'text_detection_en_ppocrv3_2023may.onnx', 'PP-OCRv3', 2_423_490,
    'https://media.githubusercontent.com/media/opencv/opencv_zoo/main/'
    'models/text_detection_ppocr/text_detection_en_ppocrv3_2023may.onnx',
    b'')
SIDE = 736              # what the detector looks at (a multiple of 32)
MIN_COVER = 0.04        # of the photo, covered by writing: worth reading
LONG, HIGH = 1.8, 0.25  # a line is longer than high, and not a big sign
MIN_LINES = 2
MANY_WRITTEN = 12       # lines: too many to be looked at in one picture
# Or many lines, even small: an identity card held in the hand.
MANY_LINES, MANY_COVER = 5, 0.01
READ_SIDE = 1600        # the writing, as Gemma gets it
MOST_NAMES = 60
NEAR_SECONDS = 3 * 3600     # photos offered around a note


@dataclass
class Name:
    """Someone named in a note."""

    name: str
    about: str = ''             # what the note says of them
    anonymous: bool = False     # it asks not to show or name them
    person: str = ''            # uuid, once accepted
    photos: list[str] = field(default_factory=list)     # media uuids


@dataclass
class Read:
    """What was read in a photo."""

    names: list[Name] = field(default_factory=list)
    lines: list[tuple[float, float, float, float]] = field(
        default_factory=list)


def _short(value, most: int) -> str:
    return ' '.join(value.split())[:most] if isinstance(value, str) else ''


def parse(text: str) -> Read:
    """What a media keeps; what is not well formed is left out."""
    try:
        data = json.loads(text or '{}')
    except ValueError:
        return Read()
    if not isinstance(data, dict):
        return Read()
    found = Read()
    names = data.get('names')
    for item in names if isinstance(names, list) else []:
        if not isinstance(item, dict) or not _short(item.get('name'), 80):
            continue
        photos = item.get('photos')
        found.names.append(Name(
            _short(item['name'], 80), _short(item.get('about'), 300),
            item.get('anonymous') is True, _short(item.get('person'), 64),
            [p[:64] for p in photos if isinstance(p, str)]
            if isinstance(photos, list) else []))
    lines = data.get('lines')
    for box in lines if isinstance(lines, list) else []:
        if isinstance(box, list) and len(box) == 4 and all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                and 0 <= v <= 1 for v in box):
            found.lines.append(tuple(float(v) for v in box))
    return found


def dump(read: Read) -> str:
    return json.dumps({
        'names': [n.__dict__ for n in read.names],
        'lines': [[round(v, 4) for v in box] for box in read.lines]},
        ensure_ascii=False, separators=(',', ':'))


def clean(text: str) -> str:
    """As another computer or a backup sends it, checked."""
    return dump(parse(text)) if text else ''


# -- finding the writing -------------------------------------------------

def available() -> bool:
    """OpenCV, with its reader of text, is installed."""
    if not faces.available():
        return False
    import cv2
    return hasattr(cv2, 'dnn') and hasattr(cv2.dnn, 'TextDetectionModel_DB')


def missing(folder: Path) -> list[Model]:
    return [] if (Path(folder) / DETECTOR.name).is_file() else [DETECTOR]


def ready(folder: Path) -> bool:
    return available() and not missing(folder)


class Finder:
    """The detector, loaded once. One thread only uses it."""

    def __init__(self, folder: Path):
        import cv2
        self.model = cv2.dnn.TextDetectionModel_DB(cv2.dnn.readNet(
            str(Path(folder) / DETECTOR.name)))
        self.model.setBinaryThreshold(0.3)
        self.model.setPolygonThreshold(0.6)
        self.model.setMaxCandidates(200)
        self.model.setUnclipRatio(1.6)
        self.model.setInputParams(
            1.0 / 255.0, (SIDE, SIDE),
            (122.67891434, 116.66876762, 104.00698793))

    def lines(self, image) -> list[tuple[float, float, float, float]]:
        """Where there is writing (x, y, width, height, 0 to 1), from
        the top of the photo."""
        import cv2
        import numpy as np
        height, width = image.shape[:2]
        scale = SIDE / max(height, width)
        small = cv2.resize(image, (max(1, round(width * scale)),
                                   max(1, round(height * scale))),
                           interpolation=cv2.INTER_AREA)
        # On a square, not stretched: letters keep their shape.
        square = np.zeros((SIDE, SIDE, 3), np.uint8)
        rows, columns = small.shape[:2]
        square[:rows, :columns] = small
        found, _scores = self.model.detect(square)
        boxes = []
        for quad in found:
            points = np.asarray(quad, dtype=float)
            x1, y1 = points.min(axis=0)
            x2, y2 = points.max(axis=0)
            x1, x2 = (min(1.0, max(0.0, x / columns)) for x in (x1, x2))
            y1, y2 = (min(1.0, max(0.0, y / rows)) for y in (y1, y2))
            wide, high = x2 - x1, y2 - y1
            if high > 0 and wide * columns >= LONG * high * rows and \
                    high <= HIGH:
                boxes.append(tuple(float(v) for v in (x1, y1, wide, high)))
        boxes.sort(key=lambda box: (round(box[1], 2), box[0]))
        return boxes


def looks_like_note(lines: list) -> bool:
    """Enough writing to be worth reading: a street sign far away or a
    brand on a shirt is not."""
    cover = sum(w * h for _x, _y, w, h in lines)
    return (len(lines) >= MIN_LINES and cover >= MIN_COVER) or \
        (len(lines) >= MANY_LINES and cover >= MANY_COVER)


def writing_only(image, lines: list):
    """The part of the photo that is written, with some room around: a
    badge seen from afar becomes readable."""
    import cv2
    if lines:
        height, width = image.shape[:2]
        left = min(b[0] for b in lines) - 0.03
        top = min(b[1] for b in lines) - 0.03
        right = max(b[0] + b[2] for b in lines) + 0.03
        bottom = max(b[1] + b[3] for b in lines) + 0.03
        image = image[max(0, int(top * height)):int(bottom * height) + 1,
                      max(0, int(left * width)):int(right * width) + 1]
    scale = READ_SIDE / max(image.shape[:2])
    if scale < 1 or max(image.shape[:2]) < READ_SIDE / 2:
        scale = min(scale, 2.0)
        image = cv2.resize(image, None, fx=scale, fy=scale,
                           interpolation=cv2.INTER_AREA if scale < 1
                           else cv2.INTER_CUBIC)
    return image


# -- reading it ----------------------------------------------------------

# No example: Gemma gave its name back. What each text is comes first:
# asked only for people, it made some out of a price list, or of
# nothing.
_ASK = (
    'List each name written, one per line, in three parts separated by '
    'the character |: first what it is, one of PERSON, PLACE, '
    'ORGANISATION, PRODUCT or OTHER; then the name exactly as it is '
    'spelled, with the same capitals; then everything written about it '
    '(age, job, organisation, remarks), copied in the same language, or '
    'nothing. PERSON is only for someone the reporter met, or whose badge '
    'or card this is. A town, a region, a country, a street, a square, a '
    'school or a shop is a PLACE, even when it bears the name of someone. '
    'Goods and prices are not a PERSON. On a sign or a shop front there '
    'is usually no PERSON at all: when in doubt, write OTHER. '
    'Never invent, never translate, never add a name that is not written. '
    'No other text. If there is no writing, answer only NONE. '
    'Every line must start with one of the words PERSON, PLACE, '
    'ORGANISATION, PRODUCT or OTHER, like this: KIND | NAME | ABOUT')
# The same, enforced: someone listed without PERSON would be passed over.
GRAMMAR = r'''
root ::= "NONE" | line ("\n" line)*
line ::= kind " | " name (" | " about)?
kind ::= "PERSON" | "PLACE" | "ORGANISATION" | "PRODUCT" | "OTHER"
name ::= [^|\n]+
about ::= [^|\n]*
'''
PROMPT = ('This photo was taken by a news reporter. Read the writing in it. '
          + _ASK)
# The same, of the text already read.
TEXT_PROMPT = ('Here is the writing on something a news reporter '
               'photographed, one line under the other. ' + _ASK)
# A street or a school named after someone, which Gemma takes for them.
_PLACE = re.compile(
    r'(rue|avenue|av\.|boulevard|bd|place|quai|route|impasse|allées?|pont'
    r'|foyer|centre|marché|mairie|maison|association|église|mosquée|musée'
    r'|école|ecole|lycée|lycee|collège|hôpital|hopital|stade|street|road'
    r'|square|school|hospital)\s|.*\s(street|road|avenue|boulevard|square'
    r'|school|hospital)$', re.I)
# What a reporter writes when someone does not want to be shown or named.
# Asked of Gemma, it said yes for the neighbour too. Wide on purpose: a
# request missed costs more than a box to untick.
_HIDDEN = re.compile(
    r'an[oó]n[yi]m|flout|blur|pseudonym|unnamed|unidentified'
    r'|off the record|identité (à |a )?(protég|cach|prot[eé]ger)'
    r"|\b(pas|sans|no|not|never|jamais|ne|don['’]?t|won['’]?t|can['’]?t"
    r'|cannot|nunca|sin)\b'
    r'[^.;,]{0,30}'
    r'\b(photos?|images?|visages?|faces?|noms?|prénoms?|names?|named|nommer'
    r'|nommée?s?|montrer|montrée?s?|show|shown|publi\w+|cit(er|ée?s?)'
    r'|quote|quoted|filmer|filmée?s?|film|reconn\w+|recogni\w+|identi\w+'
    r'|photographi\w+|photographed|apparaître|apparaitre|appear|diffus\w+'
    r'|être vue?s?|be seen|fotos?|nombre[ns]?|nombrad[ao]s?|nombrar\w*'
    r'|caras?|rostros?|mostrar|aparecer|aparezca|salir|salga|grabar'
    r'|reconozcan|mention\w*|pictures?|(news)?papers?|articles?|journal'
    r'|periódico|sepan?)\b'
    r'|\b(chang\w+|modif\w+|alter\w*|cambi\w+)\b[^.;,]{0,15}'
    r'\b(noms?|prénoms?|names?|nombre|voix|voice|voz)\b'
    r'|\b(voix|voice|voz) (à |a )?(chang|modif|alter|cambi|distor)'
    r'|\b(prénom|first name|nombre de pila) (seulement|uniquement|only|solo)'
    r'|\bde dos (seulement|uniquement)|\bfrom behind only|représailles'
    r'|discr[eè]t|reprisal|represalia'
    r'|\b(keep|leave)\b[^.;,]{0,20}\bout\b'
    r'|\b(refus\w*|cacher|masquer|hide|ocultar|esconder)\b[^.;,]{0,30}'
    r'\b(photo\w*|images?|visages?|faces?|noms?|prénoms?|names?|film\w*'
    r'|fotos?|nombre|cara|rostro|identi\w+)\b'
    r'|\b(photos?|images?|noms?|names?)\b[^.;,]{0,15}\brefus'
    r'|nom (changé|modifié|d.emprunt)|name changed|nombre cambiado', re.I)


def asks_to_hide(text: str) -> bool:
    """Whether what a note says of someone sounds like "no photo", "do
    not name": the box is then ticked, for the reporter to check."""
    return _HIDDEN.search(text) is not None


# On a plaque or a tomb: someone the reporter did not meet.
_LIVED = re.compile(r'\b1[4-9]\d\d\s*[-–—]\s*(1[4-9]|20)\d\d\b')
_KINDS = ('person', 'place', 'organisation', 'organization', 'product',
          'other')
# An identity document: its surname and given names, as Gemma may give
# them apart, by their labels.
_SURNAME = re.compile(
    r'\s*(nom|(sur|last\s?|family\s?)name)\s*($|[/:(])', re.I)
_GIVEN = re.compile(
    r'\s*(pr[ée]noms?|(given|first|fore)\s?names?)\s*($|[/:(])', re.I)
_GIVEN_SAID = re.compile(
    r'(?:pr[ée]noms?|(?:given|first|fore)\s?names?)\s*:\s*([^;|:]+)',
    re.I)


def _one_identity(found: list[Name]) -> list[Name]:
    """The surname and the given names of an identity card, read apart,
    are one person. Nothing else of the card is kept: its number and the
    date of birth have no place in the notes."""
    for item in found:              # all of it on the surname's line
        said = _GIVEN_SAID.match(item.about.lstrip())
        if said is not None:
            item.name = _short(f'{said[1].strip(" ,")} {item.name}', 80)
            item.about, item.anonymous = '', False
            return found
    surname = next((i for i, n in enumerate(found)
                    if _SURNAME.match(n.about)), None)
    given = next((i for i, n in enumerate(found) if _GIVEN.match(n.about)),
                 None)
    if surname is None:
        return found
    if given is None and surname + 1 < len(found):
        given = surname + 1         # given without their label
    if given is None:
        return found
    # The other given names follow the first one, nothing said of them.
    last = given + 1
    while last < len(found) and last != surname and not found[last].about:
        last += 1
    whole = Name(_short(' '.join(
        n.name for n in (*found[given:last], found[surname])), 80))
    taken = {surname, *range(given, last)}
    rest = [n for i, n in enumerate(found) if i not in taken]
    return [whole, *rest]


def _on_two_lines(found: list[Name]) -> list[Name]:
    """On a card, "Awa" then "DIALLO" under it are one person: a first
    name with nothing said of it, then a name in capitals."""
    names: list[Name] = []
    for item in found:
        first = names[-1] if names else None
        if first is not None and not first.about and \
                len(first.name.split()) == 1 and \
                not first.name.isupper() and item.name.isupper() and \
                len(item.name) > 2 and not item.name.endswith('.'):
            names[-1] = Name(_short(f'{first.name} {item.name}', 80),
                             item.about, item.anonymous)
        else:
            names.append(item)
    return names


_SMALL = ('de', 'du', 'des', 'd', 'von', 'van', 'da', 'di', 'dos', 'al')


def usual_case(name: str) -> str:
    """A name as it is written in a text: "Jean-Marc LE GOFF" on a card
    is Jean-Marc Le Goff. Initials (JP) and what already has small
    letters stay."""
    def word(match: re.Match) -> str:
        text = match[0]
        if len(text) == 1 and match.string[match.end():][:1] not in "'’" \
                or not text.isupper() or text in ('II', 'III', 'IV') or \
                (len(text) < 4 and not re.search('[AEIOUY]', ocr.fold(
                    text).upper())
                 and match.string[match.end():][:1] not in "'’"):
            return text
        if match.start() and text.casefold() in _SMALL:
            return text.lower()
        return text[0] + text[1:].lower()
    return re.sub(r'[^\W\d_]+', word, name)


def _hides_someone(parts: list[str]) -> bool:
    """Whether what is written is a name, then a request to hide it."""
    name, *more = re.split(r'\s[-–—]\s|[,;(:]', parts[0], maxsplit=1)
    words = name.split()
    return 0 < len(words) <= 4 and words[0][0].isupper() and \
        not asks_to_hide(name) and asks_to_hide(', '.join((*more,
                                                          *parts[1:])))


def names_of(answer: str) -> list[Name]:
    """The people in the model's answer."""
    found: list[Name] = []
    for line in answer.splitlines():
        for mark in ('<end_of_turn>', '[end of text]', '<eos>', '**', '`'):
            line = line.replace(mark, '')
        parts = [p.strip(' \t-–—•*"“”«»') for p in line.strip().strip('|')
                 .split('|')]
        # On a card, Gemma may say the text before what it is.
        if len(parts) > 2 and parts[0].casefold() not in _KINDS and \
                parts[1].casefold() in _KINDS:
            parts = parts[1:]
        if len(parts) < 2:
            continue                # a comment, or NONE
        kind, *parts = parts
        # "Marthe D. - do not name" was once taken for something else:
        # someone who asks to be hidden is never passed over.
        if not kind.casefold().startswith('person') and not (
                kind.casefold() == 'other' and _hides_someone(parts)):
            continue                # a place, goods
        # The job may come with the name: "Jane Doe - Nurse".
        # So may what is said: "Samir K. : do not name", else his name
        # with the request in it. A label ("Nom : …") is not a name.
        label = _SURNAME.match(parts[0]) or _GIVEN.match(parts[0]) or \
            re.match(r'\s*name\s*:', parts[0], re.I)
        name, *more = re.split(r'\s[-–—]\s|[,;(]' + ('' if label else '|:'),
                               parts[0], maxsplit=1)
        name = _short(name, 80)
        if not any(c.isalpha() for c in name) or \
                name.casefold() in ('none', 'name', 'names') or \
                _PLACE.match(name):
            continue
        about = _short(', '.join(
            p.strip(' ()') for p in (*more, *parts[1:])
            if p.casefold() not in ('yes', 'no', 'none')
            and any(c.isalnum() for c in p)), 300)
        if name.casefold() in (n.name.casefold() for n in found) or \
                _LIVED.search(' '.join(parts)):
            continue
        found.append(Name(name, about, asks_to_hide(about)))
    return _on_two_lines(_one_identity(found))[:MOST_NAMES]


def names_in_text(lines: list[str], model: Path,
                  cancel: threading.Event | None = None) -> list[Name]:
    """The people named in a text already read, found by Gemma; only
    those whose name is really in it."""
    text = '\n'.join(lines)
    found = names_of(gemma.ask(model, f'{TEXT_PROMPT}\n\n{text}', None,
                               cancel, max_tokens=2000, temperature=0,
                               grammar=GRAMMAR))
    written = set(re.findall(r'\w+', ocr.fold(text)))
    found = [n for n in found
             if set(re.findall(r'\w+', ocr.fold(n.name))) <= written]
    # Gemma leaves out some who ask not to be named: looked for here.
    for line in lines:
        if _hides_someone([line]):
            name, about = re.split(r'\s[-–—]\s|[,;(:]', line, maxsplit=1)
            same = next((n for n in found
                         if ocr.fold(n.name) == ocr.fold(name.strip())), None)
            if same is None:
                found.append(Name(_short(name, 80), _short(about, 300),
                                  True))
            else:
                same.anonymous = True
    return found[:MOST_NAMES]


def _contrasted(picture: Path) -> Path:
    """The same, in grey, its contrast evened out: a card's printed
    background and reflections hide its words less."""
    import cv2
    target = picture.with_name('grey.png')
    grey = cv2.imread(str(picture), cv2.IMREAD_GRAYSCALE)
    cv2.imwrite(str(target), cv2.createCLAHE(2.0, (8, 8)).apply(grey))
    return target


def _read_print(picture: Path, seen: int, model: Path,
                cancel: threading.Event | None) -> list[Name] | None:
    """The names of an identity card, or of a long printed list, when
    Tesseract reads it well; None when the photo must be looked at by
    Gemma, which keeps a name written on two lines of a card in one."""
    from .translation import user_language
    tesseract = ocr.program()
    langs = ocr.languages(tesseract, user_language()) if tesseract else ''
    if not langs:
        return None
    best = None
    try:
        for source, layout in ((picture, ocr.COLUMN),
                               (_contrasted(picture), ocr.COLUMN),
                               (picture, ocr.ANYWHERE)):
            lines = ocr.read(source, layout, langs, tesseract, cancel)
            whole = ocr.identity(lines)
            if whole:
                return [Name(whole)]
            if ocr.well_read(lines, seen):
                best = lines
                break
    except TranscriptionError as failure:
        print(f'carnet: Tesseract: {failure}')
        return None
    if best is None or len(best) < MANY_WRITTEN:
        return None
    return names_in_text([line.text for line in best], model, cancel)


def _usual(names: list[Name]) -> list[Name]:
    for name in names:
        name.name = usual_case(name.name)
    return names


def read_names(image, lines: list, model: Path,
               cancel: threading.Event | None = None,
               work_dir: Path | None = None) -> list[Name]:
    """The names written in a photo (BGR), read by Tesseract when it can,
    else by Gemma; raises TranscriptionError or Cancelled."""
    import cv2
    with tempfile.TemporaryDirectory(dir=work_dir,
                                     prefix='.note-') as folder:
        picture = Path(folder) / 'note.jpg'
        done, data = cv2.imencode('.jpg', writing_only(image, lines),
                                  [cv2.IMWRITE_JPEG_QUALITY, 92])
        if not done:
            raise TranscriptionError('the photo could not be prepared')
        picture.write_bytes(data.tobytes())
        printed = _read_print(picture, len(lines), model, cancel)
        if printed is not None:
            return _usual(printed)
        return _usual(names_of(gemma.ask(
            model, PROMPT, picture, cancel, max_tokens=2000, temperature=0,
            grammar=GRAMMAR)))


# -- the photos around ---------------------------------------------------

def _seconds(media) -> float | None:
    try:
        return datetime.fromisoformat(media.captured_at).timestamp()
    except (TypeError, ValueError):
        return None


def around(note, medias: list, most: int = 12) -> list[tuple[int, list]]:
    """The photos taken around a note: (seconds after it, the photos of
    a burst together), the nearest ones, in the order they were taken."""
    from . import culling
    from .db import FOUND, NOTE, PHOTO, REJECTED
    at = _seconds(note)
    if at is None:
        return []
    photos = [m for m in medias if m.uuid != note.uuid and m.kind == PHOTO
              and m.rating != REJECTED and m.note not in (NOTE, FOUND)
              and _seconds(m) is not None]
    found = [(round(_seconds(run[0]) - at), run)
             for run in culling.bursts(photos)]
    found = [(away, run) for away, run in found
             if abs(away) <= NEAR_SECONDS]
    found.sort(key=lambda pair: abs(pair[0]))
    return sorted(found[:most], key=lambda pair: pair[0])


def named_by(uuid: str, medias: list, people: set[str] = frozenset(),
             ) -> list[tuple]:
    """(note, Name) for each name of a note that a photo shows: `people`
    are the uuids of those in it, however they were put there. A name
    linked to nobody is on the photos chosen for it."""
    return [(media, name) for media in medias if media.is_note
            for name in parse(media.note_read).names
            if (name.person in people if name.person
                else uuid in name.photos)]
