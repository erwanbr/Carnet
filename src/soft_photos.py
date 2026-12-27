# soft_photos.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""How sharp the photos of a project are (`culling.sharpness`), kept on
this computer by file size and date, and measured in the background: for
the light table, and for what an import says of its photos."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterable
from gettext import gettext as _

from gi.repository import GLib

from . import culling


def _key(project) -> str:
    return f'sharpness:{project.uuid}'


def _kept(db, project) -> dict:
    try:
        found = json.loads(db.get_setting(_key(project)) or '{}')
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def measure(app, db, project, items: Iterable, stop: threading.Event,
            told: Callable[[dict[str, float], bool], None],
            progress: Callable[[int, int], None] | None = None) -> None:
    """Measure photos (`items` of Media). `told(scores, finished)` is
    called at once with what is known (uuid -> sharpness), then once all
    are measured, unless `stop` is set; `progress(done, total)` between.
    """
    if not culling.available():
        return
    kept = _kept(db, project)
    scores: dict[str, float] = {}
    todo = []
    for item in items:
        path = item.path
        if path is None or not item.available:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        signature = [stat.st_size, stat.st_mtime_ns]
        known = kept.get(item.media.uuid)
        if isinstance(known, list) and len(known) == 3 and \
                known[:2] == signature:
            scores[item.media.uuid] = known[2]
        else:
            todo.append((item.media.uuid, path, signature))
    told(dict(scores), not todo)
    if not todo:
        return
    task = app.activity.add(_('Looking for soft photos'), stop.set)

    def step(done: int) -> bool:
        task.update(done / len(todo))
        if progress is not None and not stop.is_set():
            progress(done, len(todo))
        return GLib.SOURCE_REMOVE

    def work() -> None:
        found = {}
        for done, (uuid, path, signature) in enumerate(todo, 1):
            if stop.is_set():
                break
            score = culling.sharpness(path)
            if score is not None:
                found[uuid] = signature + [round(score, 3)]
            GLib.idle_add(step, done)
        GLib.idle_add(finished, found)

    def finished(found: dict) -> bool:
        task.finish()
        # Read again: another window may have measured meanwhile.
        known = {m.uuid for m in db.media(project.id)}
        db.set_setting(_key(project), json.dumps(
            {u: v for u, v in {**_kept(db, project), **found}.items()
             if u in known}))
        scores.update({u: v[2] for u, v in found.items()})
        if not stop.is_set():
            told(dict(scores), True)
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, daemon=True).start()
