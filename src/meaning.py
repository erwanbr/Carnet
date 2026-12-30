# meaning.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Searching what was said and shown by its meaning, on this computer.

"Who spoke of the price of millet?" finds "les céréales ont pris un
tiers", in any language: each passage of the interviews (a sentence of
the transcript, who says it, when), of the notes and each caption of a
photo or a video (with its place and tags) is turned into a
vector by EmbeddingGemma (Google, 300M, over a hundred languages,
downloaded once into the folder of the AI models), the question too;
the nearest passages answer. llama.cpp's server computes them, started
for the time of a search on a socket of this computer only (never a
network port). The vectors are kept on this computer (`Store`), so that
each sentence is computed once. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from array import array
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .textutils import fold
from .transcription import Model

GGUF_MAGIC = b'GGUF'
MODEL = Model(
    'embeddinggemma-300M-Q8_0.gguf', 'EmbeddingGemma', 333_590_944,
    'https://huggingface.co/ggml-org/embeddinggemma-300M-GGUF/resolve/'
    'main/embeddinggemma-300M-Q8_0.gguf', GGUF_MAGIC)
PROGRAM = 'llama-server'
BATCH = 32
# EmbeddingGemma's prompts for a search.
QUERY = 'task: search result | query: '
DOCUMENT = 'title: none | text: '
START_TIMEOUT = 60


class MeaningError(Exception):
    pass


_SENTENCE = re.compile(r'[^.!?…]+[.!?…]*["»”]?')


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.findall(text.replace('\n', ' '))
            if s.strip()]


def key_of(project: str, source: str, ref: str, sentence: str) -> str:
    """The same for a sentence of the same place and words, always: the
    vectors are kept by it."""
    words = ' '.join(fold(sentence).split())
    return hashlib.sha1(f'{project}\n{source}\n{ref}\n{words}'.encode()
                        ).hexdigest()[:32]


def program() -> str | None:
    override = os.environ.get('CARNET_LLAMA_SERVER')
    if override:
        return override if os.access(override, os.X_OK) else None
    return shutil.which(PROGRAM)


@dataclass
class Passage:
    """Something said or written, and where."""

    key: str
    text: str
    source: str             # 'transcript', 'note' or 'caption'
    ref: str                # media uuid or note uuid
    title: str = ''
    at_ms: int = 0
    who: str = ''
    day: str = ''
    project: str = ''       # uuid
    context: str = ''       # searched with the text, not shown

    @property
    def document(self) -> str:
        """What is turned into a vector."""
        return f'{self.text} ({self.context})' if self.context \
            else self.text


def all_passages(db) -> list[Passage]:
    """The passages of every project."""
    return [p for project in db.list_projects()
            for p in passages(db, project)]


def passages(db, project) -> list[Passage]:
    """The sentences of a project's transcripts and notes, and the
    captions of its media."""
    from .media import one_each
    from .richtext import to_plain
    media = {m.uuid: m for m in db.media(project.id)}
    found = []
    for transcript in db.transcripts(project.id):
        item = media.get(transcript.media_uuid)
        if item is None:
            continue
        title = Path(item.rel_path).name
        day = item.day if len(item.day) == 10 else ''
        for index, (start, _end, text) in enumerate(transcript.parts()):
            text = text.strip()
            if len(text) > 3:
                found.append(Passage(
                    key_of(project.uuid, 'transcript', item.uuid, text),
                    text, 'transcript', item.uuid, title, start,
                    transcript.speaker_of(index), day, project.uuid))
    said = {' '.join(fold(p.text).split()) for p in found}
    for note in db.notes(project.id):
        for line in to_plain(note.body, note.body_format).split('\n'):
            for sentence in sentences(line):
                words = ' '.join(fold(sentence).split())
                if len(sentence) > 3 and words not in said:
                    said.add(words)         # once, where first said
                    found.append(Passage(
                        key_of(project.uuid, 'note', note.uuid, sentence),
                        sentence, 'note', note.uuid, note.title or '', 0,
                        '', note.day or '', project.uuid))
    for item in one_each(media.values()):
        caption = ' '.join(item.caption.split())
        if len(caption) <= 3:
            continue
        context = ', '.join(t for t in (item.place, *item.tags) if t)
        passage = Passage('', caption, 'caption', item.uuid,
                          Path(item.rel_path).name, 0, '',
                          item.day if len(item.day) == 10 else '',
                          project.uuid, context)
        # A new place or tag: computed again.
        passage.key = key_of(project.uuid, 'caption', item.uuid,
                             passage.document)
        found.append(passage)
    return found


class Store:
    """The vectors computed, kept on this computer (one per sentence's
    key and model). Used from one thread."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('CREATE TABLE IF NOT EXISTS vectors (key TEXT, '
                        'model TEXT, vector BLOB, PRIMARY KEY (key, model))')

    def get(self, keys: Iterable[str],
            model: str = MODEL.name) -> dict[str, array]:
        found = {}
        keys = list(keys)
        for start in range(0, len(keys), 500):
            part = keys[start:start + 500]
            rows = self.db.execute(
                'SELECT key, vector FROM vectors WHERE model = ? AND key IN '
                f'({", ".join("?" * len(part))})', [model, *part])
            for key, blob in rows:
                vector = array('f')
                vector.frombytes(blob)
                found[key] = vector
        return found

    def put(self, vectors: dict[str, list[float]],
            model: str = MODEL.name) -> None:
        with self.db:
            self.db.executemany(
                'INSERT OR REPLACE INTO vectors VALUES (?, ?, ?)',
                [(key, model, array('f', vector).tobytes())
                 for key, vector in vectors.items()])

    def close(self) -> None:
        self.db.close()


def _die_with_parent() -> None:
    """The server ends with Carnet, however Carnet ends (Linux)."""
    try:
        import ctypes
        import signal
        ctypes.CDLL('libc.so.6', use_errno=True).prctl(
            1, signal.SIGTERM)          # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass


class _Connection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Server:
    """llama.cpp's server computing vectors, on a socket of this computer
    (a folder only this user reads)."""

    def __init__(self, model: Path, _work_dir: Path | None = None):
        command = program()
        if command is None:
            raise MeaningError('llama.cpp is not installed '
                               '(package llama.cpp-tools)')
        # A socket's path is short (108 bytes): in the session's own
        # folder, private to this user.
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        self.folder = tempfile.mkdtemp(
            prefix='carnet-meaning-',
            dir=runtime if runtime and os.path.isdir(runtime) else None)
        os.chmod(self.folder, 0o700)
        # (llama.cpp takes a host ending in .sock for a socket)
        self.socket = os.path.join(self.folder, 'carnet.sock')
        threads = max(1, min(8, (os.cpu_count() or 2) - 1))
        self.process = subprocess.Popen(
            [command, '-m', str(model), '--embedding', '--host',
             self.socket, '--no-webui', '-c', '2048', '-b', '2048', '-ub',
             '2048', '-t', str(threads), '--log-disable'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent)
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            if self.process.poll() is not None:
                self.stop()
                raise MeaningError('llama.cpp could not start')
            try:
                status, _body = self._request('GET', '/health', None, 2)
                if status == 200:
                    break
            except OSError:
                pass
            if time.monotonic() > deadline:
                self.stop()
                raise MeaningError('llama.cpp did not start in time')
            time.sleep(0.2)

    def _request(self, method: str, path: str, body, timeout: float):
        connection = _Connection(self.socket, timeout)
        try:
            connection.request(method, path,
                               json.dumps(body) if body is not None
                               else None,
                               {'Content-Type': 'application/json'})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def embed(self, texts: list[str], prefix: str) -> list[list[float]]:
        found = []
        for start in range(0, len(texts), BATCH):
            part = [prefix + t for t in texts[start:start + BATCH]]
            try:
                status, body = self._request(
                    'POST', '/v1/embeddings', {'input': part}, 120)
            except OSError as error:
                raise MeaningError(str(error)) from error
            if status != 200:
                raise MeaningError(f'llama.cpp answered {status}')
            data = sorted(json.loads(body)['data'],
                          key=lambda d: d['index'])
            found += [d['embedding'] for d in data]
        return found

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        shutil.rmtree(self.folder, ignore_errors=True)


def index(server: Server, store: Store, found: list[Passage],
          progress: Callable[[int, int], None] = lambda _d, _t: None,
          cancel: threading.Event | None = None) -> dict[str, array]:
    """The vectors of the passages: those kept, the others computed."""
    vectors = store.get(p.key for p in found)
    todo = [p for p in found if p.key not in vectors]
    for start in range(0, len(todo), BATCH * 4):
        if cancel is not None and cancel.is_set():
            break
        part = todo[start:start + BATCH * 4]
        computed = server.embed([p.document for p in part], DOCUMENT)
        fresh = {p.key: v for p, v in zip(part, computed)}
        store.put(fresh)
        vectors.update({k: array('f', v) for k, v in fresh.items()})
        progress(min(start + len(part), len(todo)), len(todo))
    return vectors


def _norm(vector) -> float:
    return math.sqrt(sum(x * x for x in vector)) or 1.0


def nearest(query: list[float], found: list[Passage],
            vectors: dict[str, array], limit: int = 30,
            least: float = 0.12) -> list[tuple[float, Passage]]:
    """The passages nearest the question (cosine), the best first."""
    size = _norm(query)
    scored = []
    for passage in found:
        vector = vectors.get(passage.key)
        if vector is None:
            continue
        score = sum(a * b for a, b in zip(query, vector)) / (
            size * _norm(vector))
        if score >= least:
            scored.append((score, passage))
    scored.sort(key=lambda s: -s[0])
    return scored[:limit]
