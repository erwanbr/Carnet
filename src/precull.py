# precull.py
#
# Copyright 2027 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A first choice among the photos of a day, for the light table.

Each photo is looked at once (`Looker`): how sharp it is (`culling`),
and its faces; whether their eyes are open (OCEC, a model of 1.7 MB run
by OpenCV), whether it is far too dark or too bright, and a tiny picture
of it, to know two photos of the same thing. `choose` then suggests some
of them, and says why each is there or left out.

Carnet only suggests: nothing is written, and the doubt is always in
favour of the photo. One already rated is suggested, closed eyes only
count between photos of the same thing (a prayer, a sleep may be the very
picture), and a photo that could not be read is suggested too. This
module does not import GTK.
"""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import culling, faces
from .db import REJECTED
from .media import is_raw
from .transcription import Model

EYES = Model('ocec_m.onnx', 'OCEC', 1_693_332,
             'https://github.com/PINTO0309/OCEC/releases/download/onnx/'
             'ocec_m.onnx', b'')

HEAVY = 3_000_000       # bytes: read at half its size, twice as fast
FACE = 0.045            # a face narrower than this share is in the crowd
FACE_PX = 60            # and under this nothing is said of its eyes
MAIN = 0.5              # the faces that count: half the largest, or more
TURNED = 0.28           # eyes this near (of the face's width): in profile
CLOSED = 0.25           # how open an eye must seem not to be closed
AROUND = (0.62, 0.78, 0.95)     # an eye is looked at this wide (of their gap)
FACE_SIDE = 160         # a face is measured at this width
FACE_SOFT = 0.62        # soft under this
DARK, BRIGHT = 38, 222  # of 255: nearly all of it below, or above
SIGNS = 8               # the tiny picture: 8 × 8 colours

SOFT, SHUT, TOO_DARK, TOO_BRIGHT = 'soft', 'shut', 'dark', 'bright'
REJECT, BETTER = 'reject', 'better'
RATED, BEST, FINE, UNKNOWN = 'rated', 'best', 'fine', 'unknown'

# How many are suggested: photos of the same thing, taken this close
# (seconds) and this alike, are one; the bursts always are.
AMOUNTS = ((180.0, 0.72), (60.0, 0.80), (20.0, 0.86), (5.0, 0.92),
           (0.0, 2.0))
AMOUNT = 2


def missing(folder: Path) -> list[Model]:
    """What is not there to see the eyes."""
    return faces.missing(folder) + (
        [] if (Path(folder) / EYES.name).is_file() else [EYES])


def sees_eyes(folder: Path) -> bool:
    return faces.available() and not [
        m for m in missing(folder) if m is not faces.RECOGNIZER]


# -- looking at a photo ---------------------------------------------------

@dataclass
class Look:
    """What was seen of a photo."""

    sharp: float | None = None      # see `culling.details`
    face: float | None = None       # the same, on its softest main face
    eyes: float | None = None       # how open the most closed are, 0–1
    boxes: list[list[float]] = field(default_factory=list)  # main faces
    light: str = ''                 # TOO_DARK, TOO_BRIGHT or ''
    tiny: str = ''                  # base64, SIGNS × SIGNS × 3 bytes
    eyes_seen: bool = False         # the model was there

    def dump(self) -> list:
        return [self.sharp, self.face, self.eyes, self.boxes, self.light,
                self.tiny, self.eyes_seen]

    @classmethod
    def parse(cls, data: object) -> Look | None:
        if not isinstance(data, list) or len(data) != 7:
            return None
        return cls(*data)

    @property
    def soft(self) -> bool:
        if self.face is not None and self.face < FACE_SOFT:
            return True
        return self.sharp is not None and self.sharp < culling.SOFT

    @property
    def shut(self) -> bool:
        return self.eyes is not None and self.eyes < CLOSED


def _read(path: Path):
    """The photo upright (BGR), not larger than it must be, or None."""
    import cv2
    import numpy as np
    from . import exif
    try:
        raw = is_raw(path.name)
        data = exif.raw_preview(path) if raw else path.read_bytes()
    except (OSError, ValueError):
        return None
    image = None
    if data:
        flag = cv2.IMREAD_REDUCED_COLOR_2 if len(data) > HEAVY \
            else cv2.IMREAD_COLOR
        try:
            image = cv2.imdecode(
                np.frombuffer(data, np.uint8),
                flag | (cv2.IMREAD_IGNORE_ORIENTATION if raw else 0))
        except cv2.error:
            image = None
        if image is not None and raw:
            image = faces._upright(image, exif.orientation(path))
    return image


class Looker:
    """Looks at photos, one at a time: each thread has its own."""

    def __init__(self, folder: Path):
        self.detector = self.net = None
        if not sees_eyes(folder):
            return
        import cv2
        try:
            self.detector = cv2.FaceDetectorYN.create(
                str(Path(folder) / faces.DETECTOR.name), '', (320, 320),
                faces.MIN_SCORE, 0.3, 5000)
            self.net = cv2.dnn.readNetFromONNX(str(Path(folder) / EYES.name))
        except cv2.error:               # a model cut short
            self.detector = self.net = None

    def look(self, path: Path) -> Look | None:
        """None: it cannot be read."""
        if not faces.available():       # without OpenCV: its sharpness
            sharp = culling.sharpness(path)
            return None if sharp is None else Look(sharp=sharp)
        import cv2
        image = _read(Path(path))
        if image is None:
            return None
        try:
            return self._seen(image)
        except cv2.error:
            return None

    def _seen(self, image) -> Look:
        import cv2
        import numpy as np
        small = _fitted(image, culling.SHARP_SIDE)
        gray = _gray(small)
        sharp = culling.details(gray)
        low, high = np.percentile(gray, (4, 96))
        look = Look(
            sharp=None if sharp is None else round(sharp, 3),
            light=TOO_DARK if high < DARK else
            TOO_BRIGHT if low > BRIGHT else '',
            tiny=base64.b64encode(cv2.resize(
                small, (SIGNS, SIGNS), interpolation=cv2.INTER_AREA)
                .tobytes()).decode('ascii'),
            eyes_seen=self.net is not None)
        if self.detector is not None:
            self._faces(image, look)
        return look

    def _faces(self, image, look: Look) -> None:
        height, width = image.shape[:2]
        shown = _fitted(image, faces.DETECT_SIDE)
        scale = shown.shape[1] / width
        self.detector.setInputSize((shown.shape[1], shown.shape[0]))
        _ok, found = self.detector.detect(shown)
        if found is None:
            return
        found = sorted((row[:14] / scale for row in found),
                       key=lambda r: -r[2])
        least = max(found[0][2] * MAIN, FACE * width)
        sharp, eyes = [], []
        for row in found:
            x, y, w, h = (float(v) for v in row[:4])
            if w < least:
                break
            look.boxes.append([round(x / width, 4), round(y / height, 4),
                               round(w / width, 4), round(h / height, 4)])
            part = image[max(0, int(y)):int(y + h), max(0, int(x)):int(x + w)]
            if w >= FACE_PX and part.size:
                value = culling.details(_gray(_fitted(part, FACE_SIDE)))
                if value is not None:
                    sharp.append(value)
                eyes += self._eyes(image, row, w)
        if sharp:
            look.face = round(min(sharp), 3)
        if eyes:
            look.eyes = round(min(eyes), 3)

    def _eyes(self, image, row, wide: float) -> list[float]:
        """How open the eyes of a face are: the more open of the two (a
        wink, a lock of hair, a shadow is not a blink); nothing of a face
        in profile."""
        import cv2
        import numpy as np
        (ax, ay), (bx, by) = row[4:6], row[6:8]
        apart = float(np.hypot(bx - ax, by - ay))
        if apart < TURNED * wide:
            return []
        angle = float(np.degrees(np.arctan2(by - ay, bx - ax)))
        found = []
        for wide_as in AROUND:          # one look alone is easily wrong
            pair = []
            for x, y in ((ax, ay), (bx, by)):
                # The eye level, 40 × 24 pixels.
                turn = cv2.getRotationMatrix2D((float(x), float(y)), angle,
                                               40 / (apart * wide_as))
                turn[:, 2] += (20 - float(x), 12 - float(y))
                eye = cv2.warpAffine(image, turn, (40, 24),
                                     flags=cv2.INTER_AREA,
                                     borderMode=cv2.BORDER_REPLICATE)
                self.net.setInput(cv2.dnn.blobFromImage(
                    eye, 1 / 255, (40, 24), swapRB=True))
                pair.append(float(self.net.forward().ravel()[0]))
            found.append(max(pair))
        return [sum(found) / len(found)]


def _fitted(image, side: int):
    import cv2
    height, width = image.shape[:2]
    ratio = side / max(height, width)
    return image if ratio >= 1 else cv2.resize(
        image, (max(1, round(width * ratio)), max(1, round(height * ratio))),
        interpolation=cv2.INTER_AREA)


def _gray(image):
    import numpy as np
    return image[..., :3].astype(np.float32) @ np.array(
        [0.114, 0.587, 0.299], dtype=np.float32)


# -- choosing -------------------------------------------------------------

@dataclass
class Criteria:
    """What is asked of a photo (the menu of the light table)."""

    burst: bool = True
    sharp: bool = True
    eyes: bool = True
    light: bool = True
    amount: int = AMOUNT        # of AMOUNTS: fewer … more

    def dump(self) -> str:
        return json.dumps(self.__dict__)

    @classmethod
    def parse(cls, text: str) -> Criteria:
        found = cls()
        try:
            data = json.loads(text or '{}')
        except ValueError:
            return found
        if isinstance(data, dict):
            for name in ('burst', 'sharp', 'eyes', 'light'):
                if isinstance(data.get(name), bool):
                    setattr(found, name, data[name])
            amount = data.get('amount')
            if type(amount) is int and 0 <= amount < len(AMOUNTS):
                found.amount = amount
        return found


@dataclass
class Verdict:
    """Why a photo is suggested, or left out."""

    suggested: bool
    why: str                    # RATED, BEST… or SOFT, BETTER…
    group: list = field(default_factory=list)   # media of the same thing
    better: object = None       # the media that is, when BETTER


def alike(a: Look | None, b: Look | None) -> float:
    """How much two photos look the same (1: the same)."""
    if a is None or b is None or not a.tiny or not b.tiny:
        return 0.0
    import numpy as np
    one, two = (np.frombuffer(base64.b64decode(x.tiny), np.uint8).astype(
        np.float32) for x in (a, b))
    if one.size != two.size:
        return 0.0
    away = float(np.abs(one - two).mean()) / 255
    one, two = one - one.mean(), two - two.mean()
    size = float(np.linalg.norm(one) * np.linalg.norm(two))
    shape = float(one @ two) / size if size else 1.0
    return max(0.0, shape) * max(0.0, 1 - 2 * away)


def groups(medias: Iterable, looks: dict[str, Look],
           criteria: Criteria) -> list[list]:
    """The photos of the same thing together: the bursts, and those taken
    a moment later that look the same."""
    runs = culling.bursts(medias)
    if not criteria.burst:
        return [[m] for run in runs for m in run]
    gap, near = AMOUNTS[criteria.amount]
    found: list[list] = []
    last: dict[str, list] = {}          # the group of each camera
    for run in runs:
        first = run[0]
        before = last.get(first.camera)
        if before is not None and gap and first.captured_at:
            a = culling._moment(before[-1].captured_at)
            b = culling._moment(first.captured_at)
            # An hour with its zone and one without cannot be compared.
            if a and b and (a.tzinfo is None) == (b.tzinfo is None) and \
                    (b - a).total_seconds() <= gap and alike(
                        looks.get(before[-1].uuid),
                        looks.get(first.uuid)) >= near:
                before.extend(run)
                continue
        group = list(run)
        found.append(group)
        if first.captured_at:
            last[first.camera] = group
    return found


def choose(medias: Iterable, looks: dict[str, Look],
           criteria: Criteria) -> dict[str, Verdict]:
    """What is suggested and what is left out: uuid -> Verdict."""
    def flaw(media) -> str:
        look = looks.get(media.uuid)
        if look is None:
            return ''
        if criteria.sharp and look.soft:
            return SOFT
        return look.light if criteria.light else ''

    def shut(media) -> bool:
        look = looks.get(media.uuid)
        return criteria.eyes and look is not None and look.shut

    def rank(media) -> tuple:
        look = looks.get(media.uuid) or Look()
        value = look.face if look.face is not None else look.sharp
        return (media.rating, not flaw(media), not shut(media),
                (value or 0.0) if criteria.sharp else 0.0)

    found: dict[str, Verdict] = {}
    for group in groups(medias, looks, criteria):
        able = [m for m in group if m.rating != REJECTED]
        # The first of equals: `max` keeps it.
        best = max(able, key=rank) if able else None
        mean = [looks[m.uuid].sharp for m in group
                if m.uuid in looks and looks[m.uuid].sharp]
        for media in group:
            bad = flaw(media)
            look = looks.get(media.uuid)
            if not bad and criteria.sharp and look is not None and \
                    look.sharp and look.sharp < culling.IN_BURST * max(mean):
                bad = SOFT
            if media.rating == REJECTED:
                verdict = Verdict(False, REJECT)
            elif media.rating > 0:
                verdict = Verdict(True, RATED)
            elif bad:
                verdict = Verdict(False, bad)
            elif media is not best:
                verdict = Verdict(False, SHUT) if shut(media) and \
                    not shut(best) else Verdict(False, BETTER, better=best)
            elif look is None:
                verdict = Verdict(True, UNKNOWN)
            else:
                verdict = Verdict(True, BEST if len(group) > 1 else FINE)
            verdict.group = group
            found[media.uuid] = verdict
    return found


# -- a whole day, in the background ---------------------------------------

def _key(project) -> str:
    return f'precull:{project.uuid}'


def kept(db, project) -> dict:
    """What was seen before: uuid -> [size, date, Look.dump()]."""
    try:
        found = json.loads(db.get_setting(_key(project)) or '{}')
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def keep(db, project, found: dict) -> None:
    known = {m.uuid for m in db.media(project.id)}
    db.set_setting(_key(project), json.dumps(
        {u: v for u, v in {**kept(db, project), **found}.items()
         if u in known}, separators=(',', ':')))


def known_looks(db, project, paths: dict[str, Path], folder: Path
                ) -> tuple[dict[str, Look], dict[str, tuple[Path, list]]]:
    """Of these photos (uuid -> file), what is known already, and what is
    left to look at (with the file's size and date)."""
    before = kept(db, project)
    eyes = sees_eyes(folder)
    looks, todo = {}, {}
    for uuid, path in paths.items():
        try:
            stat = path.stat()
        except OSError:
            continue
        signature = [stat.st_size, stat.st_mtime_ns]
        entry = before.get(uuid)
        look = Look.parse(entry[2]) if isinstance(entry, list) and \
            len(entry) == 3 and entry[:2] == signature else None
        if look is not None and (look.eyes_seen or not eyes):
            looks[uuid] = look
        else:
            todo[uuid] = (path, signature)
    return looks, todo


def look_at(todo: dict[str, tuple[Path, list]], folder: Path, threads: int,
            stop: threading.Event, moved) -> tuple[dict[str, Look], dict]:
    """Look at photos with a few threads; `moved(done)` after each, from
    any of them. What was seen, and what to keep of it."""
    left = list(todo.items())
    lock = threading.Lock()
    looks: dict[str, Look] = {}
    found: dict[str, list] = {}
    done = [0]

    def work() -> None:
        looker = Looker(folder)
        while not stop.is_set():
            with lock:
                if not left:
                    return
                uuid, (path, signature) = left.pop()
            look = looker.look(path)
            with lock:
                if look is not None:
                    looks[uuid] = look
                    found[uuid] = [*signature, look.dump()]
                done[0] += 1
                moved(done[0])

    workers = [threading.Thread(target=work, daemon=True)
               for _n in range(max(1, min(threads, len(left))))]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    return looks, found
