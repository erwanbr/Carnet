# caption_writer.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The fast way to a suggested caption: Gemma 4 E2B, which looks at a
picture in about 280 pieces where Gemma 3 always takes 4,096.

On the reporter's laptop, most of a suggestion was spent looking at the
picture (nine seconds out of ten). llama.cpp's server keeps the model
loaded for a while after a caption, as the next photo often follows, and
gives the words as they are written. It listens on a socket only this
user reads (see `interpreter`). This module does not import GTK.
"""

from __future__ import annotations

import atexit
import base64
import http.client
import json
import queue
import threading
from collections.abc import Callable
from pathlib import Path

from .interpreter import InterpreterError, Server
from .meaning import _Connection
from .meaning import program as server_program
from .transcription import (Cancelled, Model, TranscriptionError,
                            model_path)
from .translation import GGUF_MAGIC

_FROM = 'https://huggingface.co/ggml-org/gemma-4-E2B-it-GGUF/resolve/main/'
MODEL = Model('gemma-4-E2B-it-Q4_0.gguf', 'Gemma 4 E2B', 2_841_481_184,
              _FROM + 'gemma-4-E2B-it-Q4_0.gguf', GGUF_MAGIC)
EYES = Model('mmproj-gemma-4-E2B-it-Q8_0.gguf', 'Gemma 4 E2B vision',
             557_368_096, _FROM + 'mmproj-gemma-4-E2B-it-Q8_0.gguf',
             GGUF_MAGIC)
PARTS = (MODEL, EYES)
LOOKS = 280         # pieces of a picture: 140 is faster, but sees less
KEPT = 120.0        # seconds the model stays loaded, unused


def missing(folder: Path) -> list[Model]:
    """What is not in the models' folder yet."""
    return [m for m in PARTS
            if model_path(folder, m.name, m.magic) is None]


def ready(folder: Path) -> bool:
    return server_program() is not None and not missing(folder)


class _Eyes(Server):
    """The server of the captions, which sees."""

    def __init__(self, model: Path, projector: Path):
        self.projector = projector
        super().__init__(model)

    def options(self, threads: int) -> list[str]:
        looks = str(LOOKS)
        return ['--mmproj', str(self.projector), '-c', '4096', '-np', '1',
                '--image-min-tokens', looks, '--image-max-tokens', looks,
                '-t', str(threads)]

    def write(self, request: str, image: Path | None,
              progress: Callable[[str], None]) -> str:
        """The answer; `progress` receives what is written of it."""
        content: list[dict] = [{'type': 'text', 'text': request}]
        if image is not None:
            data = base64.b64encode(image.read_bytes()).decode('ascii')
            content.insert(0, {'type': 'image_url', 'image_url': {
                'url': f'data:image/jpeg;base64,{data}'}})
        connection = _Connection(self.socket, 300)
        answer, finished = '', False
        try:
            connection.request('POST', '/v1/chat/completions', json.dumps({
                'messages': [{'role': 'user', 'content': content}],
                'max_tokens': 200, 'temperature': 0.3, 'stream': True,
                # Else Gemma 4 thinks aloud, in English, in its answer.
                'chat_template_kwargs': {'enable_thinking': False}}),
                {'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status != 200:
                raise TranscriptionError(
                    f'llama.cpp answered {response.status}')
            for line in response:
                if not line.startswith(b'data:'):
                    continue
                data = line[5:].strip()
                if data == b'[DONE]':
                    break
                piece = json.loads(data)
                if 'error' in piece:
                    raise TranscriptionError('llama.cpp gave no answer')
                for choice in piece.get('choices', ()):
                    finished = finished or bool(choice.get('finish_reason'))
                    more = choice.get('delta', {}).get('content')
                    if more:
                        answer += more
                        progress(answer)
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise TranscriptionError(f'llama.cpp: {error}') from error
        finally:
            connection.close()
        if not finished:            # the server stopped half-way
            raise TranscriptionError('llama.cpp gave no answer')
        return answer


class _Job:
    def __init__(self, folder: Path, request: str, image: Path | None,
                 progress: Callable[[str], None]):
        self.folder, self.request, self.image = folder, request, image
        self.progress = progress
        self.done = threading.Event()
        self.answer, self.error = '', ''


class Writer:
    """Writes one caption at a time. The server ends with the thread that
    started it: that thread stays as long as the model is kept."""

    def __init__(self, kept: float = KEPT):
        self._kept = kept
        self._jobs: queue.Queue[_Job] = queue.Queue()
        self._lock = threading.Lock()
        self._working = False
        self._server: _Eyes | None = None
        atexit.register(self.stop)

    def write(self, folder: Path, request: str, image: Path | None = None,
              cancel: threading.Event | None = None,
              progress: Callable[[str], None] = lambda _t: None) -> str:
        """The model's answer (called in a thread); raises
        TranscriptionError, or Cancelled."""
        job = _Job(folder, request, image, progress)
        with self._lock:
            self._jobs.put(job)
            if not self._working:
                self._working = True
                threading.Thread(target=self._work, daemon=True).start()
        while not job.done.wait(0.2):
            if cancel is not None and cancel.is_set():
                self.stop()         # nothing else stops it at once
                raise Cancelled('caption stopped')
        if job.error:
            raise TranscriptionError(job.error)
        return job.answer

    def stop(self) -> None:
        """Let the model go."""
        server = self._server
        if server is not None:
            server.stop()

    def _work(self) -> None:
        loaded = None
        while True:
            try:
                job = self._jobs.get(timeout=self._kept)
            except queue.Empty:
                with self._lock:
                    if not self._jobs.empty():
                        continue
                    self._working = False
                    self.stop()
                    self._server = None
                return
            try:
                if self._server is None or loaded != job.folder or \
                        self._server.process.poll() is not None:
                    self.stop()
                    self._server = _Eyes(job.folder / MODEL.name,
                                         job.folder / EYES.name)
                    loaded = job.folder
                    self._server.wait()
                job.answer = self._server.write(job.request, job.image,
                                                job.progress)
            except (InterpreterError, TranscriptionError, OSError) as error:
                job.error = str(error) or 'llama.cpp gave no answer'
            finally:
                job.done.set()


writer = Writer()
