# faces.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The faces in the photos: who is where, and blurring those who asked.

OpenCV (python3-opencv) finds the faces (YuNet) and turns each into a
signature of 128 numbers (SFace); two signatures of the same person are
close. Once a person is known on a photo (one face, one person named, or
said in the media's panel), Carnet suggests them on the others, people
who asked for anonymity included: one has to know where they are to
protect them. The faces of a photo are a record (`MediaFaces`), shared
by the synchronisation and the backups like the rest.

In a delivery, the face of a protected person can be blurred in the copy
sent, never in the original. Only when Carnet is sure which face is
theirs: in doubt, nothing is blurred and the photo is left out as
before. The models are downloaded into the folder of the AI models. This
module does not import GTK.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from pathlib import Path

from .transcription import Model

_ZOO = ('https://media.githubusercontent.com/media/opencv/opencv_zoo/main/'
        'models/')
DETECTOR = Model('face_detection_yunet_2023mar.onnx', 'YuNet', 232_589,
                 _ZOO + 'face_detection_yunet/'
                 'face_detection_yunet_2023mar.onnx', b'')
RECOGNIZER = Model('face_recognition_sface_2021dec.onnx', 'SFace',
                   38_696_353, _ZOO + 'face_recognition_sface/'
                   'face_recognition_sface_2021dec.onnx', b'')
MODEL_ID = 'yunet-2023mar/sface-2021dec'

DETECT_SIDE = 1600      # faces are looked for at this size (long side)
MIN_SCORE = 0.8         # how sure YuNet must be that it is a face
MIN_RECOGNISE = 40      # px: smaller faces are found, never recognised
SUGGEST = 0.45          # cosine similarity: suggested
SURE = 0.6              # and sure enough to blur
MARGIN = 0.1            # ahead of any other face of the photo
BLUR_GROW = 0.35        # the blurred area, larger than the face's box

LEARNT, CONFIRMED = 'learnt', 'confirmed'
# Where editors write who is in a photo, and where their face is.
NAMING_TAGS = ('Xmp.iptcExt.PersonInImage', 'Xmp.mwg-rs.Regions',
               'Xmp.MP.RegionInfo', 'Xmp.MPRI.', 'Xmp.MPReg.',
               'Xmp.acdsee-rs.', 'Xmp.digiKam.TagsList')


def available() -> bool:
    """OpenCV (with its face tools) and numpy are installed."""
    try:
        import cv2
        import numpy  # noqa: F401
    except ImportError:
        return False
    return hasattr(cv2, 'FaceDetectorYN') and hasattr(cv2,
                                                      'FaceRecognizerSF')


def parts() -> list[Model]:
    return [DETECTOR, RECOGNIZER]


def missing(folder: Path) -> list[Model]:
    """The models not yet in the folder of the models."""
    return [m for m in parts() if not (Path(folder) / m.name).is_file()]


def ready(folder: Path) -> bool:
    return available() and not missing(folder)


# -- the faces of a photo -------------------------------------------------

@dataclass
class Face:
    """A face found in a photo: where (0–1 of the oriented picture), how
    large (pixels), its signature, and who it is if known."""

    box: tuple[float, float, float, float]      # x, y, width, height
    px: int = 0
    vec: str = ''               # base64 float16; '' when too small
    person: str = ''            # uuid of a person
    how: str = ''               # LEARNT, CONFIRMED or ''
    rejected: list[str] = field(default_factory=list)   # "not them"

    @property
    def recognisable(self) -> bool:
        return bool(self.vec)

    def vector(self):
        return decode_vector(self.vec) if self.vec else None

    def as_dict(self) -> dict:
        data = {'box': [round(v, 4) for v in self.box], 'px': self.px,
                'vec': self.vec}
        if self.person:
            data['person'] = self.person
            data['how'] = self.how
        if self.rejected:
            data['not'] = list(self.rejected)
        return data


def parse(text: str) -> list[Face]:
    """The faces of a record (JSON); what is not well formed is left
    out."""
    try:
        data = json.loads(text or '[]')
    except ValueError:
        return []
    found = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        box = item.get('box')
        if not (isinstance(box, list) and len(box) == 4 and all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                and -0.5 <= v <= 1.5 for v in box)):
            continue
        vec = item.get('vec') if isinstance(item.get('vec'), str) else ''
        if vec and decode_vector(vec) is None:
            vec = ''
        px = item.get('px')
        person = item.get('person')
        how = item.get('how')
        rejected = item.get('not')
        found.append(Face(
            tuple(float(v) for v in box),
            px if isinstance(px, int) and not isinstance(px, bool)
            and px >= 0 else 0, vec,
            person[:64] if isinstance(person, str) else '',
            how if how in (LEARNT, CONFIRMED) and person else '',
            [str(r)[:64] for r in rejected if isinstance(r, str)]
            if isinstance(rejected, list) else []))
    return found


def dump(faces: list[Face]) -> str:
    return json.dumps([f.as_dict() for f in faces], separators=(',', ':'))


def encode_vector(vector) -> str:
    import numpy as np
    vector = np.asarray(vector, dtype=np.float32).ravel()
    norm = float(np.linalg.norm(vector)) or 1.0
    return base64.b64encode(
        (vector / norm).astype('<f2').tobytes()).decode('ascii')


def decode_vector(text: str):
    """The signature (unit length), or None if it is not one."""
    try:
        import numpy as np
        raw = base64.b64decode(text, validate=True)
    except (ImportError, ValueError):
        return None
    if len(raw) != 256:             # 128 half floats
        return None
    vector = np.frombuffer(raw, dtype='<f2').astype(np.float32)
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else None


def similarity(a, b) -> float:
    """Cosine similarity of two unit signatures (1: the same)."""
    return float(a @ b)


# -- reading the pictures ------------------------------------------------

_TURNS = {   # EXIF orientation -> how to make it upright (OpenCV codes)
    2: ('flip', 1), 3: ('rotate', 1), 4: ('flip', 0),
    5: ('transpose', None), 6: ('rotate', 0), 7: ('transverse', None),
    8: ('rotate', 2)}


def _upright(image, orientation: int):
    import cv2
    how, code = _TURNS.get(orientation, (None, None))
    if how == 'flip':
        return cv2.flip(image, code)
    if how == 'rotate':
        return cv2.rotate(image, (cv2.ROTATE_90_CLOCKWISE,
                                  cv2.ROTATE_180,
                                  cv2.ROTATE_90_COUNTERCLOCKWISE)[code])
    if how == 'transpose':
        return cv2.transpose(image)
    if how == 'transverse':
        return cv2.rotate(cv2.transpose(image), cv2.ROTATE_180)
    return image


def load_image(path: Path, raw: bool = False):
    """The photo upright (BGR), or None. A RAW gives its JPEG preview;
    JPEG, PNG, TIFF and WebP are read as they are."""
    import cv2
    import numpy as np
    from . import exif
    try:
        if raw:
            preview = exif.raw_preview(path)
            if preview is None:
                return None
            image = cv2.imdecode(np.frombuffer(preview, np.uint8),
                                 cv2.IMREAD_COLOR
                                 | cv2.IMREAD_IGNORE_ORIENTATION)
            return None if image is None else _upright(
                image, exif.orientation(path))
        data = np.fromfile(str(path), np.uint8)
    except (OSError, ValueError):
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)     # EXIF orientation


class Finder:
    """YuNet and SFace, loaded once. One thread only uses it."""

    def __init__(self, folder: Path):
        import cv2
        folder = Path(folder)
        self.detector = cv2.FaceDetectorYN.create(
            str(folder / DETECTOR.name), '', (320, 320), MIN_SCORE, 0.3,
            5000)
        self.recognizer = cv2.FaceRecognizerSF.create(
            str(folder / RECOGNIZER.name), '')

    def find(self, image) -> list[Face]:
        """The faces of a picture, the largest first."""
        import cv2
        height, width = image.shape[:2]
        scale = min(1.0, DETECT_SIDE / max(height, width))
        small = image if scale == 1.0 else cv2.resize(
            image, (max(1, round(width * scale)),
                    max(1, round(height * scale))),
            interpolation=cv2.INTER_AREA)
        self.detector.setInputSize((small.shape[1], small.shape[0]))
        _ok, found = self.detector.detect(small)
        faces = []
        for row in [] if found is None else found:
            full = row.copy()
            full[:14] /= scale          # box and landmarks, full size
            x, y, w, h = (float(v) for v in full[:4])
            px = round(w)
            vec = ''
            if px >= MIN_RECOGNISE:
                aligned = self.recognizer.alignCrop(image, full)
                vec = encode_vector(self.recognizer.feature(aligned))
            faces.append(Face((x / width, y / height, w / width,
                               h / height), px, vec))
        faces.sort(key=lambda f: -f.px)
        return faces

    def scan(self, path: Path, raw: bool = False) -> list[Face] | None:
        """The faces of a photo file (None: it cannot be read)."""
        image = load_image(path, raw)
        return None if image is None else self.find(image)


def crop(path: Path, raw: bool, box, size: int = 96) -> bytes | None:
    """A square JPEG of a face (with some room around), for the panel."""
    import cv2
    image = load_image(path, raw)
    if image is None:
        return None
    height, width = image.shape[:2]
    x, y, w, h = box
    side = max(w * width, h * height) * 1.6
    cx, cy = (x + w / 2) * width, (y + h / 2) * height
    left, top = max(0, round(cx - side / 2)), max(0, round(cy - side / 2))
    right = min(width, round(cx + side / 2))
    bottom = min(height, round(cy + side / 2))
    if right <= left or bottom <= top:
        return None
    part = cv2.resize(image[top:bottom, left:right], (size, size),
                      interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode('.jpg', part, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return data.tobytes() if ok else None


# -- who is who ---------------------------------------------------------

def learn(faces: list[Face], people: list[str]) -> bool:
    """One recognisable face, one person named on the photo: it is them
    (unless said otherwise). True if something was learnt."""
    if len(faces) != 1 or len(people) != 1:
        return False
    face, person = faces[0], people[0]
    if not face.recognisable or face.person or person in face.rejected:
        return False
    face.person, face.how = person, LEARNT
    return True


def forget_untagged(faces: list[Face], people: list[str]) -> bool:
    """A face learnt for someone no longer named on the photo is not
    theirs any more (one confirmed in the panel stays)."""
    changed = False
    for face in faces:
        if face.how == LEARNT and face.person not in people:
            face.person, face.how = '', ''
            changed = True
    return changed


def samples(records: list[list[Face]]) -> dict[str, list]:
    """The known signatures of each person, from every photo."""
    known: dict[str, list] = {}
    for faces in records:
        for face in faces:
            if face.person and face.recognisable:
                vector = face.vector()
                if vector is not None:
                    known.setdefault(face.person, []).append(vector)
    return known


def best_match(vector, known: dict[str, list],
               skip: set[str] = frozenset()) -> tuple[str, float]:
    """The closest person and how close ('' and 0 if nobody)."""
    best, score = '', 0.0
    for person, vectors in known.items():
        if person in skip or not vectors:
            continue
        value = max(similarity(vector, v) for v in vectors)
        if value > score:
            best, score = person, value
    return best, score


def suggestions(faces: list[Face], known: dict[str, list]
                ) -> dict[int, tuple[str, float]]:
    """Who each unknown face of a photo may be (index -> person, score):
    someone already on another face of it is not suggested twice."""
    taken = {f.person for f in faces if f.person}
    found: dict[int, tuple[str, float]] = {}
    for index, face in enumerate(faces):
        if face.person or not face.recognisable:
            continue
        person, score = best_match(face.vector(), known,
                                   taken | set(face.rejected))
        if person and score >= SUGGEST:
            found[index] = (person, score)
    # Two faces suggested as the same person: only the closer one.
    by_person: dict[str, int] = {}
    for index, (person, score) in sorted(found.items(),
                                         key=lambda i: -i[1][1]):
        if person in by_person:
            del found[index]
        else:
            by_person[person] = index
    return found


def face_of(faces: list[Face], vectors: list) -> Face | None:
    """The face of a photo that is surely this person's (sure enough,
    and clearly closer than any other face of it), else None."""
    scores = []
    for face in faces:
        vector = face.vector() if face.recognisable else None
        scores.append(max((similarity(vector, v) for v in vectors),
                          default=0.0) if vector is not None else 0.0)
    if not scores:
        return None
    order = sorted(range(len(scores)), key=lambda i: -scores[i])
    first = order[0]
    second = scores[order[1]] if len(order) > 1 else 0.0
    if scores[first] >= SURE and scores[first] - second >= MARGIN:
        return faces[first]
    return None


def protected_boxes(faces: list[Face], protected: dict[str, list]
                    ) -> list[tuple[float, float, float, float]] | None:
    """The boxes to blur for the protected people named on a photo
    (person -> their known signatures), or None when Carnet is not sure
    of each of them: in doubt, nothing is blurred."""
    boxes = []
    for vectors in protected.values():
        face = face_of(faces, vectors)
        if face is None:
            return None
        boxes.append(face.box)
    return boxes


# -- blurring ------------------------------------------------------------

def blur(image, boxes) -> None:
    """Blur the boxes of a picture, in place, beyond recognition: the
    area is reduced to a few blocks, then softened."""
    import cv2
    height, width = image.shape[:2]
    for x, y, w, h in boxes:
        grow_w, grow_h = w * BLUR_GROW, h * BLUR_GROW
        left = max(0, int((x - grow_w) * width))
        top = max(0, int((y - grow_h) * height))
        right = min(width, int((x + w + grow_w) * width) + 1)
        bottom = min(height, int((y + h + grow_h) * height) + 1)
        if right - left < 2 or bottom - top < 2:
            continue
        part = image[top:bottom, left:right]
        blocks = cv2.resize(part, (6, max(1, round(6 * (bottom - top)
                                                   / (right - left)))),
                            interpolation=cv2.INTER_AREA)
        part[:] = cv2.resize(blocks, (right - left, bottom - top),
                             interpolation=cv2.INTER_LINEAR)
        side = max(3, ((right - left) // 4) | 1)
        part[:] = cv2.GaussianBlur(part, (side, side), 0)


def blurred_copy(finder: Finder, source: Path, target: Path,
                 protected: dict[str, list],
                 names: tuple[str, ...] = ()) -> bool:
    """Write `target`, a JPEG of `source` with the protected faces
    blurred, keeping its metadata (GExiv2) but the keywords that hold
    one of their `names`. False when Carnet is not sure whose face is
    whose: nothing is written."""
    import cv2
    image = load_image(source)
    if image is None:
        return False
    boxes = protected_boxes(finder.find(image), protected)
    if not boxes:
        return False
    blur(image, boxes)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(target), image,
                       [cv2.IMWRITE_JPEG_QUALITY, 93]):
        return False
    from .xmp import gexiv2
    module = gexiv2()
    if module is not None:
        try:
            metadata = module.Metadata()
            metadata.open_path(str(source))
            metadata.try_set_orientation(module.Orientation.NORMAL)
            metadata.try_set_metadata_pixel_width(image.shape[1])
            metadata.try_set_metadata_pixel_height(image.shape[0])
            # The preview inside still shows the face: not kept; nor
            # the names and places of faces an editor wrote.
            metadata.erase_exif_thumbnail()
            for tag in [*metadata.get_xmp_tags(),
                        *metadata.get_iptc_tags()]:
                if tag.startswith(NAMING_TAGS):
                    metadata.clear_tag(tag)
            _drop_names(metadata, names)
            metadata.save_file(str(target))
        except Exception:               # noqa: BLE001 the pixels matter
            pass
    return True


KEYWORD_TAGS = ('Xmp.dc.subject', 'Xmp.lr.hierarchicalSubject',
                'Iptc.Application2.Keywords')


def without_names(values: list[str], names: tuple[str, ...]) -> list[str]:
    """The keywords that name none of these people."""
    folded = [n.casefold() for n in names if n.strip()]
    return [v for v in values
            if not any(name in v.casefold() for name in folded)]


def _drop_names(metadata, names: tuple[str, ...]) -> None:
    if not names:
        return
    for tag in KEYWORD_TAGS:
        if not metadata.has_tag(tag):
            continue
        values = metadata.try_get_tag_multiple(tag) or []
        kept = without_names(values, names)
        if len(kept) != len(values):
            metadata.clear_tag(tag)
            if kept:
                metadata.try_set_tag_multiple(tag, kept)
