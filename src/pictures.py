# pictures.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The photos of the light table at the size of the screen, read ahead.

The light table says which photos it wants, the most urgent first; a few
threads read them, and the last ones used are kept. What is no longer
wanted when its turn comes is not read. Everything but the reading is done
in the main thread.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from gi.repository import Gdk, GLib

from . import exif, images
from .media import is_raw


def read(path: Path, side: int):
    """A photo, upright, at most `side` pixels wide or high (the RAW's own
    JPEG for RAW files); None if it cannot be read."""
    try:
        if not is_raw(path.name):
            return images.load_scaled(str(path), side)
        preview = exif.raw_preview(path)
        return images.load_scaled_bytes(
            preview, side, exif.orientation(path)) if preview else None
    except (GLib.Error, OSError, ValueError):
        return None


class Pictures:
    """Photos of at most `side` pixels, the last `keep` ones kept;
    `ready(uuid)` is called when one has been read."""

    def __init__(self, side: int, keep: int, workers: int,
                 ready: Callable[[str], None]):
        self.side = side
        self.keep = keep
        self._most = workers
        self._ready = ready
        self._kept: OrderedDict[str, Gdk.Texture] = OrderedDict()
        self._wanted: list[tuple[str, Path]] = []
        self._reading: set[str] = set()
        self._failed: set[str] = set()
        self._closed = False

    def get(self, uuid: str) -> Gdk.Texture | None:
        return self._kept.get(uuid)

    def want(self, photos: list[tuple[str, Path]]) -> None:
        """The photos (uuid, path) wanted now, the most urgent first: they
        replace those asked before."""
        if self._closed:
            return
        photos = photos[:self.keep]
        # One that could not be read is tried again when it comes back.
        self._failed &= {uuid for uuid, _path in photos}
        for uuid, _path in reversed(photos):
            if uuid in self._kept:
                self._kept.move_to_end(uuid)
        self._wanted = photos
        self._start()

    def close(self) -> None:
        self._closed = True
        self._wanted = []
        self._kept.clear()

    def _start(self) -> None:
        for uuid, path in self._wanted:
            if len(self._reading) >= self._most:
                return
            if uuid in self._kept or uuid in self._reading or \
                    uuid in self._failed:
                continue
            self._reading.add(uuid)
            threading.Thread(target=self._work, args=(uuid, path),
                             daemon=True).start()

    def _work(self, uuid: str, path: Path) -> None:
        pixbuf = None
        try:
            pixbuf = read(path, self.side)
        finally:
            GLib.idle_add(self._done, uuid, pixbuf)

    def _done(self, uuid: str, pixbuf) -> bool:
        self._reading.discard(uuid)
        if self._closed:
            return GLib.SOURCE_REMOVE
        if pixbuf is None:
            self._failed.add(uuid)
        else:
            self._kept[uuid] = Gdk.Texture.new_for_pixbuf(pixbuf)
            wanted = {u for u, _path in self._wanted}
            for old in list(self._kept):
                if len(self._kept) <= self.keep:
                    break
                if old not in wanted:
                    del self._kept[old]
        self._start()
        if pixbuf is not None:
            self._ready(uuid)
        return GLib.SOURCE_REMOVE
