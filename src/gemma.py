# gemma.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Gemma 4 E2B, the model that translates, suggests captions and reads
the names of photographed notes, on this computer.

It looks at a picture in about 280 pieces, where Gemma 3 always took
4,096: most of a caption's time went there. llama.cpp's server keeps it
loaded for a while after an answer, as another request often follows,
and gives the words as they are written. It listens on a socket only
this user reads (see `meaning`). This module does not import GTK.
"""

from __future__ import annotations

import atexit
import base64
import http.client
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .meaning import GGUF_MAGIC, _Connection, _die_with_parent, program
from .transcription import (Cancelled, Model, TranscriptionError,
                            in_background, is_in_background, model_path,
                            threads_for_model)

_FROM = 'https://huggingface.co/ggml-org/gemma-4-E2B-it-GGUF/resolve/main/'
MODEL = Model('gemma-4-E2B-it-Q4_0.gguf', 'Gemma 4 E2B', 2_841_481_184,
              _FROM + 'gemma-4-E2B-it-Q4_0.gguf', GGUF_MAGIC)
EYES = Model('mmproj-gemma-4-E2B-it-Q8_0.gguf', 'Gemma 4 E2B vision',
             557_368_096, _FROM + 'mmproj-gemma-4-E2B-it-Q8_0.gguf',
             GGUF_MAGIC)
PARTS = (MODEL, EYES)
# What did the same before, and is of no use any more.
FORMER = ('gemma-3-4b-it-Q4_K_M.gguf', 'gemma-3-4b-it-mmproj-f16.gguf')
LOOKS = 280             # pieces of a picture: 140 is faster, but sees less
KEPT = 120.0            # seconds the model stays loaded, unused
START_TIMEOUT = 120     # loading it takes a while


def missing(folder: Path) -> list[Model]:
    """What is not in the models' folder yet."""
    return [m for m in PARTS
            if model_path(folder, m.name, m.magic) is None]


def find(folder: Path) -> Path | None:
    """The model in the models' folder, if all of it is there."""
    return None if missing(folder) else Path(folder) / MODEL.name


def former(folder: Path) -> list[Path]:
    """The files of the former model still in the folder."""
    return [path for name in FORMER
            if (path := Path(folder) / name).is_file()]


class Server:
    """Gemma, loaded once, answering on a socket only this user reads.
    `wait` before the first request."""

    def __init__(self, model: Path):
        command = program()
        if command is None:
            raise TranscriptionError(
                'llama.cpp is not installed (package llama.cpp-tools)')
        self.model = model
        # A socket's path is short (108 bytes): in the session's own
        # folder, private to this user.
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        self.folder = tempfile.mkdtemp(
            prefix='carnet-gemma-',
            dir=runtime if runtime and os.path.isdir(runtime) else None)
        os.chmod(self.folder, 0o700)
        self.socket = os.path.join(self.folder, 'carnet.sock')
        line = [command, '-m', str(model), '--host', self.socket,
                '--no-webui', *self.options(), '--log-disable']
        nice = shutil.which('nice') if is_in_background() else None
        if nice:                # it becomes the program: the same process
            line = [nice, '-n', '19', *line]
        self.process = subprocess.Popen(
            line, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent)

    def options(self) -> list[str]:
        looks = str(LOOKS)
        return ['--mmproj', str(self.model.with_name(EYES.name)),
                '-c', '8192', '-np', '1', '--image-min-tokens', looks,
                '--image-max-tokens', looks, '-t', str(threads_for_model())]

    def wait(self) -> None:
        """Until the model is loaded (in a thread: the server itself ends
        with the thread that started it)."""
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            if self.process.poll() is not None:
                self.stop()
                raise TranscriptionError('llama.cpp could not start')
            connection = _Connection(self.socket, 2)
            try:
                connection.request('GET', '/health')
                if connection.getresponse().status == 200:
                    break
            except (OSError, http.client.HTTPException):
                pass
            finally:
                connection.close()
            if time.monotonic() > deadline:
                self.stop()
                raise TranscriptionError('llama.cpp did not start in time')
            time.sleep(0.2)

    def ask(self, request: str, image: Path | None = None,
            progress: Callable[[str], None] = lambda _t: None,
            timeout: float = 300, **options) -> str:
        """The answer; `progress` receives what is written of it so far,
        word after word. `options` go to llama.cpp as they are."""
        content: list[dict] = [{'type': 'text', 'text': request}]
        if image is not None:
            data = base64.b64encode(image.read_bytes()).decode('ascii')
            content.insert(0, {'type': 'image_url', 'image_url': {
                'url': f'data:image/jpeg;base64,{data}'}})
        connection = _Connection(self.socket, timeout)
        answer, finished = '', False
        try:
            connection.request('POST', '/v1/chat/completions', json.dumps({
                'messages': [{'role': 'user', 'content': content}],
                'stream': True, 'cache_prompt': True,
                # Else it thinks aloud, in English, in its answer.
                'chat_template_kwargs': {'enable_thinking': False},
                **options}), {'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status != 200:
                raise TranscriptionError(
                    f'llama.cpp answered {response.status}')
            for line in response:
                if line.startswith(b'error:'):
                    raise TranscriptionError('llama.cpp gave no answer')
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

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        shutil.rmtree(self.folder, ignore_errors=True)


@dataclass
class _Job:
    model: Path
    request: str
    image: Path | None
    progress: Callable[[str], None]
    options: dict
    quiet: bool
    started: bool = False
    dropped: bool = False       # stopped before its turn came
    done: threading.Event = field(default_factory=threading.Event)
    answer: str = ''
    error: str = ''


class Keeper:
    """Answers one request at a time. The server ends with the thread
    that started it: that thread stays as long as the model is kept."""

    def __init__(self, kept: float = KEPT):
        self._kept = kept
        self._jobs: queue.Queue[_Job] = queue.Queue()
        self._lock = threading.Lock()
        self._working = False
        self._server: Server | None = None
        atexit.register(self.stop)

    def ask(self, model: Path, request: str, image: Path | None = None,
            cancel: threading.Event | None = None,
            progress: Callable[[str], None] = lambda _t: None,
            **options) -> str:
        """The model's answer (called in a thread; see `Server.ask`);
        raises TranscriptionError, or Cancelled."""
        job = _Job(model, request, image, progress, options,
                   is_in_background())
        with self._lock:
            self._jobs.put(job)
            if not self._working:
                self._working = True
                threading.Thread(target=self._work, daemon=True).start()
        while not job.done.wait(0.2):
            if cancel is not None and cancel.is_set():
                job.dropped = True
                if job.started:     # nothing else stops it at once
                    self.stop()
                raise Cancelled('stopped')
        if job.error:
            raise TranscriptionError(job.error)
        return job.answer

    def stop(self) -> None:
        """Let the model go."""
        server = self._server
        if server is not None:
            server.stop()

    def _work(self) -> None:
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
            if job.dropped:
                continue
            job.started = True
            try:
                job.answer = self._ready(job).ask(
                    job.request, job.image, job.progress, **job.options)
            except (TranscriptionError, OSError) as error:
                job.error = str(error) or 'llama.cpp gave no answer'
            finally:
                job.done.set()

    def _ready(self, job: _Job) -> Server:
        server = self._server
        if server is None or server.model != job.model or \
                server.process.poll() is not None:
            self.stop()
            with in_background(job.quiet):
                self._server = server = Server(job.model)
            server.wait()
        return server


# What nobody waits for has its own server, slower and of low priority:
# a caption asked meanwhile does not wait for it.
_asked, _quiet = Keeper(), Keeper(20.0)


def ask(model: Path, request: str, image: Path | None = None,
        cancel: threading.Event | None = None,
        progress: Callable[[str], None] = lambda _t: None,
        **options) -> str:
    """Gemma's answer (called in a thread; see `Keeper.ask`)."""
    keeper = _quiet if is_in_background() else _asked
    return keeper.ask(model, request, image, cancel, progress, **options)


def stop() -> None:
    """Let the model go."""
    _asked.stop()
    _quiet.stop()
