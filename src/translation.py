# translation.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Transcripts translated on this computer, with llama.cpp.

An interview in Ukrainian, Arabic or English becomes readable in the
reporter's language without leaving the computer: llama.cpp's
`llama-completion` runs a multilingual model (Gemma 3), downloaded once
into Carnet's data folder like whisper.cpp's. Segments are translated by
batches of numbered lines, so that each translated sentence stays beside
its original (and its time in the recording). This module does not
import GTK.
"""

from __future__ import annotations

import locale
import os
import re
import shutil
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

from .transcription import (Cancelled, Model, TranscriptionError, _run,
                            model_path)

GGUF_MAGIC = b'GGUF'
MODELS = (
    Model('gemma-3-4b-it-Q4_K_M.gguf', 'Gemma 3 4B', 2_489_757_856,
          'https://huggingface.co/ggml-org/gemma-3-4b-it-GGUF/resolve/main/'
          'gemma-3-4b-it-Q4_K_M.gguf', GGUF_MAGIC),
)
DEFAULT_MODEL = MODELS[0].name
PROGRAMS = ('llama-completion', 'llama-cli')
BATCH = 12                  # segments per request
NAMES = {'fr': 'French', 'en': 'English', 'es': 'Spanish', 'de': 'German',
         'it': 'Italian', 'pt': 'Portuguese', 'ar': 'Arabic',
         'uk': 'Ukrainian', 'ru': 'Russian', 'nl': 'Dutch', 'pl': 'Polish',
         'tr': 'Turkish', 'fa': 'Persian', 'he': 'Hebrew', 'zh': 'Chinese',
         'ja': 'Japanese', 'ko': 'Korean', 'hi': 'Hindi', 'sw': 'Swahili',
         'ca': 'Catalan', 'el': 'Greek', 'ro': 'Romanian'}
_NUMBERED = re.compile(r'^\s*(\d+)\s*[.)]\s*(.*?)\s*$')
TranslationError = TranscriptionError


def program() -> str | None:
    """llama.cpp's program (`CARNET_LLAMA` overrides)."""
    override = os.environ.get('CARNET_LLAMA')
    if override:
        return override if os.access(override, os.X_OK) else None
    for name in PROGRAMS:
        found = shutil.which(name)
        if found:
            return found
    return None


def find_model(folder: Path, name: str = DEFAULT_MODEL) -> Path | None:
    """The model in the models' folder, if it is there."""
    return model_path(folder, name, GGUF_MAGIC)


def user_language() -> str:
    """The two letter code of the language Carnet is used in."""
    for variable in ('LANGUAGE', 'LC_ALL', 'LC_MESSAGES', 'LANG'):
        value = os.environ.get(variable, '')
        code = value.split(':')[0][:2].lower()
        if code.isalpha() and code not in ('c', 'po'):
            return code
    code = (locale.getlocale()[0] or 'en')[:2].lower()
    return code if code.isalpha() else 'en'


def language_label(code: str) -> str:
    """The English name of a language, for the model's instructions."""
    return NAMES.get(code, code)


def prompt(lines: list[str], source: str, target: str) -> str:
    """The request for one batch, in Gemma's chat format."""
    origin = (f'from {language_label(source)} ' if source else '')
    numbered = '\n'.join(f'{n}. {" ".join(text.split())}'
                         for n, text in enumerate(lines, 1))
    request = (
        f'Translate the following numbered lines {origin}into '
        f'{language_label(target)}. They are consecutive sentences of a '
        'recorded interview. Translate faithfully, keep the tone, do not '
        'add anything. Answer with exactly the same numbering, one '
        'translated line per number, and nothing else.\n\n' + numbered)
    return (f'<start_of_turn>user\n{request}<end_of_turn>\n'
            '<start_of_turn>model\n')


def parse_answer(text: str, count: int) -> list[str | None]:
    """The translated lines by number (None where one is missing)."""
    text = text.rpartition('<start_of_turn>model')[2]
    text = text.replace('[end of text]', '')     # llama.cpp's own mark
    found: list[str | None] = [None] * count
    for line in text.splitlines():
        match = _NUMBERED.match(line.replace('<end_of_turn>', ''))
        if match:
            number = int(match.group(1))
            if 1 <= number <= count and found[number - 1] is None and \
                    match.group(2):
                found[number - 1] = match.group(2)
    return found


def translate(texts: list[str], source: str, target: str, model: Path,
              progress: Callable[[float], None] = lambda _f: None,
              cancel: threading.Event | None = None,
              work_dir: Path | None = None) -> list[str]:
    """Translate sentences; a sentence the model skipped stays as it was.

    Raises TranslationError or Cancelled.
    """
    llama = program()
    if llama is None:
        raise TranslationError('llama.cpp is not installed')
    threads = max(1, min(8, (os.cpu_count() or 2) - 1))
    result = list(texts)
    batches = range(0, len(texts), BATCH)
    with tempfile.TemporaryDirectory(dir=work_dir,
                                     prefix='.translate-') as folder:
        answer = Path(folder) / 'answer.txt'
        for done, first in enumerate(batches):
            if cancel is not None and cancel.is_set():
                raise Cancelled('translation stopped')
            lines = texts[first:first + BATCH]
            request = prompt(lines, source, target)
            budget = 64 + 4 * sum(len(line) for line in lines)
            command = [llama, '-m', str(model), '-p', request,
                       '-n', str(min(4096, budget)), '-c', '8192',
                       '--temp', '0.1', '-t', str(threads),
                       '--no-display-prompt', '--no-warmup', '--simple-io']
            # Gemma has a chat template: without this, both programs
            # start a conversation and wait for the next question.
            command.append('-no-cnv')
            _run(command, cancel, output=answer)
            translated = parse_answer(
                answer.read_text(encoding='utf-8', errors='replace'),
                len(lines))
            for offset, line in enumerate(translated):
                if line:
                    result[first + offset] = line
            progress((done + 1) / len(batches))
    return result
