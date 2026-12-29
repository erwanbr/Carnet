# listener.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The microphone left open for a conversation: each sentence is given as
it ends, with its language, without touching the computer.

GStreamer sends the sound to a process of its own (`listener_run`),
which hears the voices (Silero), recognises which of the two languages
is spoken (VoxLingua107) and writes it down (Cohere). Nothing is written
on the disk nor sent anywhere. This module does not import GTK."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import wave
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version('Gst', '1.0')
from gi.repository import GLib, Gst  # noqa: E402

from . import cohere, voice_memo  # noqa: E402
from .meaning import _die_with_parent  # noqa: E402
from .transcription import (VOICE, TranscriptionError,  # noqa: E402
                            threads_for_model)

SCRIPT = Path(__file__).with_name('listener_run.py')
RATE = 16000
# The queue holds what is said while the process is busy.
PIPELINE = ('{source} ! audioconvert ! audioresample ! '
            'audio/x-raw,format=S16LE,rate=16000,channels=1 ! '
            'queue max-size-time=0 max-size-bytes=0 max-size-buffers=0 ! '
            'fdsink fd={fd} sync=false')


def wav(sound: bytes) -> bytes:
    """A sentence as a WAV file."""
    made = io.BytesIO()
    with wave.open(made, 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(sound)
    return made.getvalue()


class Listener:
    """`heard(what)` receives, in the main loop, what `listener_run` says
    (`sound` as bytes); `ended(error)` comes once, after the last
    sentence. To be made in the main thread: the process ends with the
    thread that started it."""

    def __init__(self, folder: Path, mine: str, theirs: str,
                 heard: Callable[[dict], None],
                 ended: Callable[[str], None]):
        library = cohere.library(folder)
        if library is None or cohere.missing(folder):
            raise TranscriptionError(_(
                'Download Cohere Nano in Preferences › AI models.'))
        if not Gst.is_initialized():
            Gst.init(None)
        self._heard, self._ended = heard, ended
        self._error = ''
        self._over = False
        self.pipeline = None
        with tempfile.NamedTemporaryFile(
                'w', encoding='utf-8', suffix='.json', delete=False) as job:
            json.dump({
                'library': str(library), 'voices': str(VOICE),
                'model': str(Path(folder) / cohere.MODEL.name),
                'guesser': str(Path(folder) / cohere.GUESSER.name),
                'mine': mine, 'theirs': theirs,
                'languages': cohere.LANGUAGES,
                'threads': threads_for_model()}, job)
        self._job = job.name
        try:
            self.process = subprocess.Popen(
                [sys.executable or 'python3', '-I', str(SCRIPT), job.name],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0,
                preexec_fn=_die_with_parent)
        except OSError as error:
            os.unlink(job.name)
            raise TranscriptionError(str(error)) from error
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.pipeline = Gst.parse_launch(PIPELINE.format(
                source=voice_memo.SOURCE, fd=self.process.stdin.fileno()))
        except GLib.Error as error:
            self.cancel()
            raise TranscriptionError(error.message) from error
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        self._watch = bus.connect('message', self._on_message)
        if self.pipeline.set_state(Gst.State.PLAYING) == \
                Gst.StateChangeReturn.FAILURE:
            self.cancel()
            raise TranscriptionError(_('The microphone cannot be used'))

    def stop(self) -> None:
        """Close the microphone; what is being said is still heard."""
        if self.pipeline is not None:
            self.pipeline.send_event(Gst.Event.new_eos())

    def cancel(self) -> None:
        """Close everything now; nothing more is told."""
        self._over = True
        self._close_microphone()
        if self.process.poll() is None:
            self.process.kill()

    def _close_microphone(self) -> None:
        pipeline, self.pipeline = self.pipeline, None
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)
            bus = pipeline.get_bus()
            if getattr(self, '_watch', 0):
                bus.disconnect(self._watch)
                bus.remove_signal_watch()
        try:
            self.process.stdin.close()
        except OSError:
            pass

    def _on_message(self, _bus, message) -> None:
        if message.type == Gst.MessageType.EOS:
            self._close_microphone()
        elif message.type == Gst.MessageType.ERROR:
            self._error = self._error or message.parse_error()[0].message
            self._close_microphone()

    # -- the process --------------------------------------------------------

    def _read(self) -> None:
        with io.TextIOWrapper(self.process.stdout,
                              encoding='utf-8') as lines:
            for line in lines:
                try:
                    what = json.loads(line)
                    if 'sound' in what:
                        what['sound'] = base64.b64decode(what['sound'])
                except ValueError:
                    continue
                GLib.idle_add(self._told, what)
        code = self.process.wait()
        try:
            os.unlink(self._job)
        except OSError:
            pass
        GLib.idle_add(self._finished, code)

    def _told(self, what: dict) -> bool:
        if not self._over:
            if 'error' in what:
                self._error = what['error']
            self._heard(what)
        return GLib.SOURCE_REMOVE

    def _finished(self, code: int) -> bool:
        if not self._over:
            self._over = True
            self._close_microphone()
            self._ended(self._error if code == 0 or self._error
                        else _('The conversation stopped'))
        return GLib.SOURCE_REMOVE
