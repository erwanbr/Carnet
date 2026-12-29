# exposure_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""How the photos of a project were taken (aperture, shutter, ISO, focal
length), read once from each file in the background, for the filters of
Media. Kept on this computer only: the files say it again anywhere."""

from __future__ import annotations

import threading
from gettext import gettext as _
from pathlib import Path

from . import exif
from .db import PHOTO
from .video_service import VideosService


class ExposuresService(VideosService):
    """`found`: uuid -> `exif.read_exposure` ({}: the file says nothing)."""

    __gtype_name__ = 'CarnetExposuresService'

    KIND = PHOTO
    KEY = 'exposures'
    AT_ONCE = 200
    LOOKS = False

    @staticmethod
    def ready() -> bool:
        return True

    def wanted(self) -> bool:
        return True

    @staticmethod
    def title(project) -> str:
        return _('Reading the settings of the photos of %s') % project.title

    @staticmethod
    def look(path: Path, _stop: threading.Event) -> dict[str, float]:
        return {name: float(f'{value:.6g}')
                for name, value in exif.read_exposure(path).items()}

    @staticmethod
    def parse(data: object) -> dict[str, float] | None:
        if not isinstance(data, dict):
            return None
        return {name: value for name, value in data.items()
                if isinstance(value, (int, float)) and value > 0}

    @staticmethod
    def dump(found: dict[str, float]) -> dict[str, float]:
        return found
