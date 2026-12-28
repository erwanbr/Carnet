# interpreter.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A pocket interpreter that needs no network.

The reporter speaks (or types) in their language, the screen shows it in
the other person's language, in large letters; the other person answers,
the reporter reads it in theirs. Each turn is recorded from the
microphone, written down by whisper.cpp (the language given, not
guessed: a short sentence is easily mistaken) and translated by Gemma,
which llama.cpp's server keeps loaded for the time of the conversation,
on a socket of this computer only (see `meaning`). The conversation can
be kept in the day's note. The recordings are not kept. This module
does not import GTK.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from gettext import gettext as _
from pathlib import Path

from .meaning import _Connection, _die_with_parent
from .meaning import program as server_program
from .translation import language_label

ME, THEM = 'me', 'them'
SLOTS = {ME: 0, THEM: 1}    # of llama.cpp's server
START_TIMEOUT = 120         # loading Gemma 3 4B takes a while
_PREFIX = re.compile(r'^\s*(translation|traduction)\s*:\s*', re.IGNORECASE)


class InterpreterError(Exception):
    pass


@dataclass
class Turn:
    """One sentence of the conversation, and its translation."""

    who: str                # ME or THEM
    said: str
    source: str             # language codes
    translated: str
    target: str
    at: datetime


# -- the model's request ------------------------------------------------------

def prompt(text: str, source: str, target: str) -> str:
    """The request for one sentence, in Gemma's chat format. The
    sentences said before are NOT given: with them, a 4B model mixes
    them in (a mine became a pencil, a third three quarters)."""
    request = (
        'You interpret a conversation between a journalist and a person '
        'they meet.\n\n'
        f'Translate the {language_label(source)} sentence below into '
        f'{language_label(target)}. Translate faithfully, word for word '
        'where you can: keep every number, quantity, fraction, date and '
        'name exactly as said, keep the tone and the register, do not '
        'add anything and do not explain. Answer with the '
        f'{language_label(target)} translation only.\n\n'
        f'{language_label(source)} sentence: ' + ' '.join(text.split()))
    return (f'<start_of_turn>user\n{request}<end_of_turn>\n'
            '<start_of_turn>model\n')


def clean(answer: str) -> str:
    """The translation alone, from the model's answer."""
    text = answer.replace('<end_of_turn>', '').replace('<eos>', '')
    lines = [line.strip() for line in text.strip().splitlines()
             if line.strip()]
    if not lines:
        return ''
    text = _PREFIX.sub('', ' '.join(lines))
    if len(text) > 1 and text[0] in '"“«' and text[-1] in '"”»':
        text = text[1:-1].strip()
    return text


# -- the conversation kept ----------------------------------------------------

def entry(turns: list[Turn], names: dict[str, str] | None = None) -> str:
    """A conversation as Markdown for the day's note: what each one said,
    and its translation as a quotation."""
    if not turns:
        return ''
    names = names or {}
    me = names.get(ME) or _('Me')
    them = names.get(THEM) or _('Them')
    first = turns[0].at.strftime('%H:%M')
    pair = f'{language_label(turns[0].source)} – ' \
        f'{language_label(turns[0].target)}' if turns[0].source else ''
    parts = [f'**{first}** · ' + _('conversation through the interpreter')
             + (f' ({pair})' if pair else '')]
    for turn in turns:
        speaker = me if turn.who == ME else them
        parts.append(f'**{speaker}:** {turn.said}\n> {turn.translated}')
    return '\n\n'.join(parts)


def first_name(name: str) -> str:
    """What the buttons call someone: the first word of their name."""
    words = name.split()
    return words[0] if words else ''


def add_to_body(body: str, text: str) -> str:
    return f'{body.rstrip()}\n\n{text}' if body.strip() else text


# -- llama.cpp's server, for a conversation ---------------------------------

class Server:
    """Gemma, loaded once, answering on a socket only this user reads.
    `wait` before the first translation."""

    def __init__(self, model: Path):
        command = server_program()
        if command is None:
            raise InterpreterError(
                'llama.cpp is not installed (package llama.cpp-tools)')
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        self.folder = tempfile.mkdtemp(
            prefix='carnet-interpreter-',
            dir=runtime if runtime and os.path.isdir(runtime) else None)
        os.chmod(self.folder, 0o700)
        self.socket = os.path.join(self.folder, 'carnet.sock')
        threads = max(1, min(8, (os.cpu_count() or 2) - 1))
        self.process = subprocess.Popen(
            [command, '-m', str(model), '--host', self.socket,
             '--no-webui', *self.options(threads), '--log-disable'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent)

    def options(self, threads: int) -> list[str]:
        # One slot for each person, which keeps the instructions of their
        # direction read (--swa-full: without it, Gemma reads them again
        # at each sentence). Writing is faster, and steadier, on few
        # threads: memory is what it waits for.
        return ['-c', '8192', '-np', '2', '--swa-full',
                '-t', str(min(4, threads)), '-tb', str(threads)]

    def wait(self) -> None:
        """Until the model is loaded (in a thread: the server itself is
        started from the main one, as it ends with the thread that
        started it)."""
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            if self.process.poll() is not None:
                self.stop()
                raise InterpreterError('llama.cpp could not start')
            try:
                status, _body = self._request('GET', '/health', None, 2)
                if status == 200:
                    break
            except OSError:
                pass
            if time.monotonic() > deadline:
                self.stop()
                raise InterpreterError('llama.cpp did not start in time')
            time.sleep(0.25)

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

    def prepare(self, source: str, target: str, who: str = ME) -> None:
        """Read the instructions of one direction before its first
        sentence. Nothing is lost if it fails."""
        try:
            self._request('POST', '/completion', {
                'prompt': prompt('', source, target), 'n_predict': 0,
                'id_slot': SLOTS[who], 'cache_prompt': True}, 120)
        except (OSError, http.client.HTTPException):
            pass

    def translate(self, text: str, source: str, target: str,
                  who: str = ME,
                  progress: Callable[[str], None] = lambda _t: None) -> str:
        """The translation; `progress` receives what is written of it so
        far, word after word."""
        budget = 64 + 4 * len(text)
        connection = _Connection(self.socket, 120)
        answer = ''
        try:
            connection.request('POST', '/completion', json.dumps({
                'prompt': prompt(text, source, target),
                'n_predict': min(1024, budget), 'temperature': 0.0,
                'stop': ['<end_of_turn>'], 'id_slot': SLOTS[who],
                'cache_prompt': True, 'stream': True}),
                {'Content-Type': 'application/json'})
            response = connection.getresponse()
            if response.status != 200:
                raise InterpreterError(
                    f'llama.cpp answered {response.status}')
            finished = False
            for line in response:
                if line.startswith(b'error:'):
                    raise InterpreterError('llama.cpp gave no answer')
                if not line.startswith(b'data:'):
                    continue
                data = line[5:].strip()
                if data == b'[DONE]':
                    break
                piece = json.loads(data)
                if 'error' in piece:
                    raise InterpreterError('llama.cpp gave no answer')
                finished = finished or bool(piece.get('stop'))
                if piece.get('content'):
                    answer += piece['content']
                    shown = clean(answer).lstrip('"“« ')
                    if shown:
                        progress(shown)
            if not finished:            # the server stopped half-way
                raise InterpreterError('llama.cpp gave no answer')
        except (OSError, http.client.HTTPException) as error:
            raise InterpreterError(str(error)) from error
        except ValueError as error:
            raise InterpreterError('llama.cpp gave no answer') from error
        finally:
            connection.close()
        return clean(answer)

    def stop(self) -> None:
        import shutil
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        shutil.rmtree(self.folder, ignore_errors=True)


def heard(parts: list[tuple[int, int, str]]) -> str:
    """The sentence whisper.cpp heard, in one line."""
    return ' '.join(' '.join(text.split()) for _s, _e, text in parts
                    if text.strip())
