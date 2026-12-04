# culling.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Help for the light table: bursts stacked, soft photos found.

A burst is a run of photos of the same camera taken one after the
other, less than BURST_GAP apart: shown as one print (the best rated,
else the first) that opens to choose.

Sharpness is measured on the picture at SHARP_SIDE pixels (a RAW's own
JPEG preview), in tiles: the mean of its Laplacian (second differences)
over the mean of its gradient (first differences). Blur takes away the
second differences first; neither the contrast (fog, night) nor the
picture's size changes the measure. The sharpest tiles count (a sharp
face on a blurred background is sharp), flat ones (a sky) not at all.
Sharp photos measure about 1.3–1.5, a slight blur 1.0–1.1 (left alone),
a real blur or a shaken one under 0.75. A photo of a burst much softer
than the burst's best is soft too. Carnet never rejects anything: it
shows. Needs numpy (python3-numpy); without it, nothing is measured.
This module
does not import GTK.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

BURST_GAP = 1.0                 # seconds between two frames of a burst
SHARP_SIDE = 1024
TILES = 4                       # 4 × 4 tiles
SOFT = 0.85                     # soft under this
IN_BURST = 0.8                  # or under this share of its burst's best
FLAT = 2.0                      # tiles with a weaker gradient do not count


def _moment(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def bursts(medias: Iterable) -> list[list]:
    """The photos in runs, in the order they were taken; a photo alone is
    a run of one. Photos without a date are alone."""
    dated, alone = [], []
    for media in medias:
        moment = _moment(media.captured_at)
        (dated if moment is not None else alone).append((moment, media))
    dated.sort(key=lambda p: (p[1].camera, p[0], p[1].rel_path))
    runs: list[list] = []
    previous = None
    for moment, media in dated:
        if previous is not None and media.camera == previous[1].camera \
                and (moment - previous[0]).total_seconds() <= BURST_GAP:
            runs[-1].append(media)
        else:
            runs.append([media])
        previous = (moment, media)
    runs.sort(key=lambda run: (run[0].captured_at, run[0].rel_path))
    return runs + [[media] for _m, media in alone]


def top_of(run: list):
    """The print a closed burst shows: the best rated, else the first."""
    return max(run, key=lambda m: (m.rating, -run.index(m)))


def available() -> bool:
    try:
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


def sharpness(path: Path, raw: bool = False) -> float | None:
    """How sharp a photo is (higher: sharper); None if it cannot be
    read or numpy is missing."""
    try:
        import numpy as np
        import gi
        gi.require_version('GdkPixbuf', '2.0')
        from gi.repository import GLib
        from . import exif, images
    except (ImportError, ValueError):
        return None
    try:
        if raw:
            preview = exif.raw_preview(path)
            if preview is None:
                return None
            pixbuf = images.load_scaled_bytes(preview, SHARP_SIDE,
                                              exif.orientation(path))
        else:
            pixbuf = images.load_scaled(str(path), SHARP_SIDE)
    except (GLib.Error, OSError, ValueError):
        return None
    width, height = pixbuf.get_width(), pixbuf.get_height()
    stride, channels = pixbuf.get_rowstride(), pixbuf.get_n_channels()
    data = np.frombuffer(pixbuf.get_pixels(), dtype=np.uint8)
    rows = np.lib.stride_tricks.as_strided(
        data, shape=(height, width, channels),
        strides=(stride, channels, 1))
    gray = rows[..., :3].astype(np.float32) @ np.array(
        [0.299, 0.587, 0.114], dtype=np.float32)
    laplacian = np.abs(gray[1:-1, :-2] + gray[1:-1, 2:] + gray[:-2, 1:-1]
                       + gray[2:, 1:-1] - 4 * gray[1:-1, 1:-1])
    gradient = (np.abs(np.diff(gray, axis=1))[1:-1, :-1]
                + np.abs(np.diff(gray, axis=0))[:-1, 1:-1])
    h, w = laplacian.shape
    ratios = []
    for i in range(TILES):
        for j in range(TILES):
            part = (slice(h * i // TILES, h * (i + 1) // TILES),
                    slice(w * j // TILES, w * (j + 1) // TILES))
            texture = float(gradient[part].mean())
            if texture >= FLAT:
                ratios.append(float(laplacian[part].mean()) / texture)
    if not ratios:
        return None             # nothing to judge (a flat picture)
    ratios.sort()
    return ratios[-2] if len(ratios) > 1 else ratios[-1]


def soft(scores: dict[str, float], runs: list[list]) -> set[str]:
    """The uuids of the soft photos: under SOFT, or much softer than the
    best of their burst (`runs` of media)."""
    found = {uuid for uuid, score in scores.items() if score < SOFT}
    for run in runs:
        measured = [m.uuid for m in run if m.uuid in scores]
        if len(measured) < 2:
            continue
        best = max(scores[u] for u in measured)
        found |= {u for u in measured if scores[u] < IN_BURST * best}
    return found
