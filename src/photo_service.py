# photo_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The photos of a project, the end of each file looked at once in the
background (`photo_check`), as `video_service` does for the videos. It
takes a few milliseconds a photo: it is always done."""

from __future__ import annotations

import threading
from gettext import gettext as _
from pathlib import Path

from . import photo_check
from .db import PHOTO
from .video_check import Video
from .video_service import VideosService


class PhotosService(VideosService):
    """What the reporter decides is kept with that of the videos: a photo
    is one that stops nowhere in particular."""

    __gtype_name__ = 'CarnetPhotosService'

    KIND = PHOTO
    KEY = 'photos'
    AT_ONCE = 200
    LOOKS = False

    @staticmethod
    def ready() -> bool:
        return True

    def wanted(self) -> bool:
        return True

    @staticmethod
    def title(project) -> str:
        return _('Checking the photos of %s') % project.title

    @staticmethod
    def look(path: Path, _stop: threading.Event) -> Video:
        return Video(photo_check.check(path))
