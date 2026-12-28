# caption_suggest.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A caption suggested for a photo, a video or a sound, on this computer.

Gemma (the model of the translations, run by llama.cpp) is given what
Carnet knows — the place and the day, the people in it with their
description, the project, the tags and category, the pins nearby, the
beginning of the transcript — and, when its image projector is there,
the picture itself (a RAW's embedded preview, a frame of a video). It
writes a factual caption in the reporter's language; the reporter reads
it before it is kept. A smaller Gemma, far quicker with a picture, does
it once downloaded (see `caption_writer`). Nothing is sent anywhere.
This module does not import GTK.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import caption_writer
from .transcription import Model, TranscriptionError, _run
from .translation import GGUF_MAGIC, language_label, program

MMPROJ = Model(
    'gemma-3-4b-it-mmproj-f16.gguf', 'Gemma 3 vision', 851_251_104,
    'https://huggingface.co/ggml-org/gemma-3-4b-it-GGUF/resolve/main/'
    'mmproj-model-f16.gguf', GGUF_MAGIC)
VISION_PROGRAM = 'llama-cli'


@dataclass
class Facts:
    """What is known of a media, for its caption."""

    kind: str = 'photo'             # photo, video, sound
    day: str = ''                   # as people say it: 3 December 2026
    place: str = ''
    people: list[tuple[str, str]] = field(default_factory=list)
    project: str = ''
    tags: list[str] = field(default_factory=list)
    category: str = ''
    nearby: list[str] = field(default_factory=list)  # pins around
    said: str = ''                  # the beginning of its transcript
    caption: str = ''               # one already written, to improve


def prompt(facts: Facts, language: str, sees: bool) -> str:
    """The request: the facts, then how to write the caption."""
    lines = []
    if facts.place:
        lines.append(f'Place: {facts.place}')
    if facts.day:
        lines.append(f'Date: {facts.day}')
    for name, description in facts.people:
        lines.append(f'Person seen in the picture: {name}'
                     + (f' ({description})' if description else ''))
    if facts.project:
        lines.append(f'Title of the reportage (not a place): '
                     f'{facts.project}')
    if facts.category:
        lines.append(f'Kind of picture: {facts.category}')
    if facts.tags:
        lines.append('Keywords: ' + ', '.join(facts.tags))
    if facts.nearby:
        lines.append('Places marked nearby: ' + ', '.join(facts.nearby))
    if facts.said:
        lines.append(f'What is said in it: "{facts.said}"')
    if facts.caption:
        lines.append(f'Caption written so far: {facts.caption}')
    what = {'video': 'a news video', 'sound': 'a recorded interview'}.get(
        facts.kind, 'a news photograph')
    look = ('Look at the picture and describe what it shows. '
            if sees else 'You cannot see it: use only the facts. ')
    return (
        f'Write the caption of {what} for a press agency, in '
        f'{language_label(language)}. {look}One or two factual sentences, '
        'present tense: who, what, where, when. Use only the names, '
        'places and facts given; never invent a name, a number or an '
        'event; if something is uncertain, say it plainly without '
        'guessing. The people named are in the picture, not behind the '
        'camera. No title, no dateline, no formatting: answer with the '
        'caption only.\n\n' + '\n'.join(lines))


def answer_of_cli(output: str) -> str:
    """llama-cli talks like a chat: its banner, '> ' and the request,
    the answer, then timings and 'Exiting...'. The answer alone, without
    a preamble such as "Here is a caption:"."""
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.startswith('> ')), -1)
    answer = []
    for line in lines[start + 1:]:
        if line.startswith(('[ Prompt:', 'Exiting')):
            break
        answer.append(line)
    while answer and (not answer[0].strip()
                      or answer[0].rstrip().endswith(':')):
        answer.pop(0)
    return '\n'.join(answer)


def clean(text: str) -> str:
    """The caption in the model's answer."""
    text = text.rpartition('<start_of_turn>model')[2]
    for mark in ('<end_of_turn>', '[end of text]', '<eos>'):
        text = text.replace(mark, '')
    text = re.sub(r'^\s*(caption|légende|legende)\s*:\s*', '', text.strip(),
                  flags=re.IGNORECASE)
    lines = [line.strip() for line in text.splitlines() if line.strip()
             and not line.strip().startswith(('>', '[', 'llama', 'main:'))]
    caption = ' '.join(lines)
    caption = re.sub(r'^\*\*[^*]+\*\*\s*', '', caption.strip())  # a title
    caption = caption.replace('**', '').replace('__', '')
    caption = caption.strip().strip('"“”«» ')
    return re.sub(r'\s{2,}', ' ', caption)


def vision_program() -> str | None:
    override = os.environ.get('CARNET_LLAMA_VISION')
    if override:
        return override if os.access(override, os.X_OK) else None
    return shutil.which(VISION_PROGRAM)


def suggest_fast(facts: Facts, folder: Path, language: str,
                 image: Path | None = None,
                 cancel: threading.Event | None = None,
                 progress: Callable[[str], None] = lambda _t: None) -> str:
    """A caption by the fast model, in the models' `folder` (see
    `caption_writer`); `progress` receives what is written so far."""
    caption = clean(caption_writer.writer.write(
        folder, prompt(facts, language, image is not None), image, cancel,
        lambda text: progress(clean(text))))
    if not caption:
        raise TranscriptionError('the model gave no caption')
    return caption


def suggest(facts: Facts, model: Path, language: str,
            image: Path | None = None, projector: Path | None = None,
            cancel: threading.Event | None = None,
            work_dir: Path | None = None) -> str:
    """A caption; raises TranscriptionError (or Cancelled)."""
    sees = image is not None and projector is not None and \
        vision_program() is not None
    request = prompt(facts, language, sees)
    threads = max(1, min(8, (os.cpu_count() or 2) - 1))
    with tempfile.TemporaryDirectory(dir=work_dir,
                                     prefix='.caption-') as folder:
        answer = Path(folder) / 'answer.txt'
        if sees:
            # One line: llama-cli echoes it after '> ', then answers.
            # --simple-io: else, Carnet started from a terminal, it
            # answers in that terminal and not in the file.
            command = [vision_program(), '-m', str(model),
                       '--mmproj', str(projector), '--image', str(image),
                       '-p', ' '.join(request.split()), '-n', '200',
                       '--temp', '0.3', '-t', str(threads), '-st',
                       '--no-display-prompt', '--no-warmup',
                       '--no-show-timings', '--log-disable', '--simple-io']
        else:
            llama = program()
            if llama is None:
                raise TranscriptionError('llama.cpp is not installed')
            command = [llama, '-m', str(model), '-p',
                       f'<start_of_turn>user\n{request}<end_of_turn>\n'
                       '<start_of_turn>model\n', '-n', '200',
                       '--temp', '0.3', '-t', str(threads),
                       '--no-display-prompt', '--no-warmup', '-no-cnv',
                       '--simple-io']
        _run(command, cancel, output=answer)
        text = answer.read_text(encoding='utf-8', errors='replace')
        caption = clean(answer_of_cli(text) if sees else text)
    if not caption:
        raise TranscriptionError('the model gave no caption')
    return caption
