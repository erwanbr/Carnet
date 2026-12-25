# end_of_day.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The end of a day in the field, checked rather than remembered.

Every evening a reporter does the same things, tired, in a hotel room:
everything copied twice, the photos sorted, the selection sent, the day
written down. This module tells what is done and what is not, from what
Carnet knows. It does not import GTK.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# -- the day --------------------------------------------------------------

@dataclass
class Sorting:
    """The photos of a day, as sorted on the light table."""

    photos: int = 0
    kept: int = 0           # with the stars of a delivery (`kept_from`)
    rejected: int = 0
    chosen: int = 0         # rated or with a colour label
    unrated: int = 0        # no star, no label, not rejected
    kept_from: int = 3

    @property
    def done(self) -> bool:
        """A selection was made (or there is nothing to sort)."""
        return self.photos == 0 or self.chosen > 0


def kept_from(db, project_uuid: str) -> int:
    """The stars from which a photo is kept: those of the deliveries
    (Delivery settings), 3 unless changed."""
    stars = db.get_setting(f'deliver_stars:{project_uuid}', '3')
    return int(stars) if stars.isdigit() and int(stars) > 0 else 3


def sorting(media, day: str, kept_from: int = 3) -> Sorting:
    from .media import PHOTO, one_each
    found = Sorting(kept_from=kept_from)
    for item in one_each(media):
        if item.kind != PHOTO or item.day != day or item.is_note:
            continue
        found.photos += 1
        if item.rating < 0:
            found.rejected += 1
            continue
        if item.rating >= kept_from:
            found.kept += 1
        if item.rating > 0 or item.label:
            found.chosen += 1
        else:
            found.unrated += 1
    return found


def unplaced(media, day: str) -> int:
    """How many photos of the day have no position (none from the camera,
    none from a track yet)."""
    from .media import PHOTO, one_each
    return sum(1 for item in one_each(media) if item.kind == PHOTO
               and item.day == day and item.latitude is None)


def written(notes, day: str) -> int:
    """How many notes (voice memos included) the day has."""
    return sum(1 for n in notes if n.day == day and (
        n.body.strip() or n.title.strip()))


# -- what is left --------------------------------------------------------

RUNNING, LEFT, SENT = 'running', 'left', 'sent'


@dataclass
class Checked:
    """What Carnet found of a day: the facts the list of the end of the
    day shows and the Dashboard's button counts, so that both always
    say the same."""

    today: int = 0              # media shot that day
    alone: int = 0              # of them, in one place only
    sorting: Sorting = field(default_factory=Sorting)
    tracks: bool = True         # can a track be imported (a map)?
    points: int = 0             # of the GPS tracks, recorded that day
    unplaced: int = 0           # photos of the day without a position
    sending: str = ''           # '' (no server), RUNNING, LEFT or SENT
    written: int = 0            # notes of the day
    unwritten: bool = False     # no note that day, chosen by the reporter
    untracked: bool = False     # no track that day, chosen likewise
    server: str = ''            # the server's name
    todo_files: int = 0         # to send (see `to_send`)
    todo_bytes: int = 0
    unplugged: list[str] = field(default_factory=list)  # disks of these
    can_send: bool = True       # some of them can be sent now
    project_waits: bool = False     # the project's file is not there yet
    project_stuck: str = ''     # why it will not go by itself


def copies_left(found: Checked) -> bool:
    return found.today > 0 and found.alone > 0


def sorting_left(found: Checked) -> bool:
    return found.sorting.photos > 0 and not found.sorting.done


def track_left(found: Checked) -> bool:
    """No point of a GPS track that day: always a thing to do (photos
    without a position or not), unless the reporter chose to close the
    day without one."""
    return found.tracks and not found.points and not found.untracked


def sending_left(found: Checked) -> bool:
    return found.sending == LEFT


def note_left(found: Checked) -> bool:
    """Nothing written, unless the reporter chose to close the day
    without a note."""
    return not found.written and not found.unwritten


def left(found: Checked) -> list[str]:
    """The things left to do, in the order of the list."""
    return [key for key, todo in (
        ('copies', copies_left), ('sort', sorting_left),
        ('track', track_left), ('send', sending_left),
        ('note', note_left)) if todo(found)]


# -- sending -------------------------------------------------------------

def to_send(summary, stuck: str = '') -> tuple[int, int]:
    """The files left to send, and their bytes: the media. The project's
    own file changes with every note or task and goes by itself minutes
    after: it counts only when it will not (`stuck`: why)."""
    sizes = [size for key, (_signature, size) in summary.waiting.items()
             if key != 'project' or stuck]
    return len(sizes), sum(sizes)


def sending_time(todo_bytes: int, speed: float) -> float | None:
    """Seconds left to send (None: speed unknown)."""
    if speed <= 0:
        return None
    return todo_bytes / speed


@dataclass
class Evening:
    """What is still to do tonight, as last checked (for the Dashboard)."""

    day: str
    todo: list[str] = field(default_factory=list)

    @property
    def closed(self) -> bool:
        return not self.todo


def _evening_key(project_uuid: str) -> str:
    return f'end_of_day:{project_uuid}'


def remember(db, project_uuid: str, evening: Evening) -> None:
    import json
    db.set_setting(_evening_key(project_uuid), json.dumps(
        {'day': evening.day, 'todo': evening.todo}))


def recall(db, project_uuid: str, day: str) -> Evening | None:
    """The evening of `day` as last checked (None: not checked)."""
    import json
    try:
        data = json.loads(db.get_setting(_evening_key(project_uuid)) or '{}')
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get('day') != day:
        return None
    todo = data.get('todo')
    return Evening(day, [str(t) for t in todo]
                   if isinstance(todo, list) else [])


def _no_note_key(project_uuid: str) -> str:
    return f'end_of_day_no_note:{project_uuid}'


def set_no_note(db, project_uuid: str, day: str) -> None:
    """The reporter closes `day` without a note."""
    db.set_setting(_no_note_key(project_uuid), day)


def no_note(db, project_uuid: str, day: str) -> bool:
    """Was `day` closed without a note? (Only the latest day is kept: a
    choice for one evening.)"""
    return bool(day) and db.get_setting(_no_note_key(project_uuid)) == day


def _no_track_key(project_uuid: str) -> str:
    return f'end_of_day_no_track:{project_uuid}'


def set_no_track(db, project_uuid: str, day: str) -> None:
    """The reporter closes `day` without a GPS track."""
    db.set_setting(_no_track_key(project_uuid), day)


def no_track(db, project_uuid: str, day: str) -> bool:
    """Was `day` closed without a GPS track? (The latest day only.)"""
    return bool(day) and db.get_setting(_no_track_key(project_uuid)) == day


def speed_key(destination_id: str) -> str:
    """Bytes a second last measured towards a server (machine)."""
    return f'cloud_speed:{destination_id}'


def measured_speed(db, destination_id: str) -> float:
    try:
        return float(db.get_setting(speed_key(destination_id)) or 0)
    except ValueError:
        return 0.0
