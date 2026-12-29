# cohere.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Interviews transcribed on this computer by Cohere Transcribe 2 Nano
(Apache 2.0): some ten times faster than Whisper Large v3 Turbo and as
accurate, with the time of each word, in 14 languages.

Carnet downloads, into the models' folder the reporter chose, the model,
the library that runs it (transcribe.cpp, MIT, a release of
github.com/handy-computer/transcribe.cpp) and a small model that
recognises the language (VoxLingua107, Apache 2.0): asked for another
language, Cohere writes nonsense without a word of warning, so Whisper
takes those. The library runs in a process of its own (`cohere_run`).
Nothing is sent anywhere. This module does not import GTK."""

from __future__ import annotations

import hashlib
import json
import math
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import threading
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

from . import transcription
from .transcription import (VOICE, Model, TranscriptionError, _run,
                            extract_audio, model_path, threads_for_model)
from .translation import user_language

LANGUAGES = ('en', 'fr', 'de', 'it', 'es', 'pt', 'el', 'nl', 'pl', 'zh',
             'ja', 'ko', 'vi', 'ar')
VERSION = '0.6.0'
FOLDER = f'transcribe.cpp-{VERSION}'        # in the models' folder
SCRIPT = Path(__file__).with_name('cohere_run.py')
GZIP, GGUF = b'\x1f\x8b', b'GGUF'
_HUB = 'https://huggingface.co/handy-computer/{}-gguf/resolve/main/{}'
_RELEASE = ('https://github.com/handy-computer/transcribe.cpp/releases/'
            f'download/v{VERSION}/')
# It is run: what is unpacked is that release, and nothing else.
_ARCHIVES = {
    'x86_64': (22_614_272, '6c5825c73f98f7413c66450fabb31e9c'
                           '3213434f9491356aa78e09ea8964da6d'),
    'aarch64': (18_271_700, '22f68478b923c78cb3a9bd2e7a014dc3'
                            'f978397db81cffc379d47c53299184f4'),
}
MODEL = Model(
    'cohere-transcribe-2.0-nano-Q8_0.gguf', 'Cohere Nano', 527_797_280,
    _HUB.format('cohere-transcribe-2.0-nano',
                'cohere-transcribe-2.0-nano-Q8_0.gguf'), GGUF)
GUESSER = Model(
    'lang-id-voxlingua107-ecapa-Q8_0.gguf', 'VoxLingua107', 27_000_000,
    _HUB.format('lang-id-voxlingua107-ecapa',
                'lang-id-voxlingua107-ecapa-Q8_0.gguf'), GGUF)

SENTENCE = 15_000           # ms: a longer one is cut
SHORT = 1500                # ms: a shorter one goes with the next
PAUSE = 1500                # ms: after it, another sentence
APART = 3000                # ms: the same, even after a single word
LAST = 200                  # ms: the last syllable, heard a little longer
_END = re.compile(r'[.!?…؟۔。！？]["»”’)\]]*$')
_COMMA = re.compile(r'[,;:،؛、，]["»”’)\]]*$')
_ABBREVIATED = re.compile(r'^\W*([A-ZÀ-Þ]|Mme|Mlle|Mr|Mrs|Ms|Dr|Pr|St)\.$')


def _machine() -> str:
    machine = platform.machine().lower()
    return 'aarch64' if machine == 'arm64' else machine


def available() -> bool:
    """Whether the library is published for this computer."""
    return sys.platform == 'linux' and _machine() in _ARCHIVES


def library_model() -> Model:
    """The archive of the library for this computer."""
    machine = _machine()
    name = f'transcribe-native-{VERSION}-linux-{machine}-cpu-vulkan.tar.gz'
    return Model(name, 'transcribe.cpp', _ARCHIVES[machine][0],
                 _RELEASE + name, GZIP)


def parts() -> list[Model]:
    """What has to be downloaded, in that order."""
    return [library_model(), GUESSER, MODEL]


def unpack(folder: Path, archive: Path) -> None:
    """Unpack the downloaded library, then remove the archive."""
    with open(archive, 'rb') as handle:
        found = hashlib.file_digest(handle, 'sha256').hexdigest()
    try:
        if found != _ARCHIVES[_machine()][1]:
            raise TranscriptionError(f'{archive.name} is not the one '
                                     'expected')
        with tarfile.open(archive, 'r:gz') as tar:
            tar.extractall(Path(folder) / FOLDER, filter='data')
    finally:
        archive.unlink(missing_ok=True)


def library(folder: Path) -> Path | None:
    """The folder of the library, once unpacked."""
    found = sorted((Path(folder) / FOLDER).glob('*/libtranscribe.so'))
    return found[0].parent if found else None


def missing(folder: Path) -> list[Model]:
    """The parts not yet on this computer."""
    return ([] if library(folder) else [library_model()]) + [
        m for m in (GUESSER, MODEL)
        if model_path(folder, m.name, m.magic) is None]


def remove(folder: Path) -> None:
    for model in (MODEL, GUESSER):
        (Path(folder) / model.name).unlink(missing_ok=True)
    shutil.rmtree(Path(folder) / FOLDER, ignore_errors=True)


def whisper(folder: Path) -> Path | None:
    """The best model of Whisper there, for the other languages."""
    here = transcription.installed_models(folder)
    return model_path(folder, here[-1].name) if here else None


def sentences(words: list[tuple[int, int, str]], language: str = '',
              length: float = math.inf) -> list[tuple[int, int, str]]:
    """Words and their times, as sentences: cut after a full stop or a
    pause, the long ones after a comma, else at their longest pause."""
    glue = '' if language in ('zh', 'ja') else ' '
    found: list[tuple[int, int, str]] = []

    def add(some: list) -> None:
        if some[-1][1] - some[0][0] > SENTENCE and len(some) > 1:
            middle = (some[0][0] + some[-1][1]) / 2
            cut = max(range(1, len(some)), key=lambda n: (
                bool(_COMMA.search(some[n - 1][2])) and
                abs(some[n][0] - middle) < SENTENCE / 2,
                some[n][0] - some[n - 1][1],
                -abs(some[n][0] - middle)))
            add(some[:cut])
            add(some[cut:])
            return
        found.append((some[0][0], max(some[0][0], some[-1][1]),
                      glue.join(text for _a, _b, text in some)))

    here: list[tuple[int, int, str]] = []
    for word in words:
        if here:
            blank = word[0] - here[-1][1]
            said = here[-1][2]
            if blank >= APART or here[-1][1] - here[0][0] >= SHORT and (
                    blank >= PAUSE or _END.search(said)
                    and not _ABBREVIATED.match(said)):
                add(here)
                here = []
        here.append(word)
    if here:
        add(here)
    after = [start for start, _end, _text in found[1:]] + [length]
    return [(start, max(end, min(end + LAST, then)), text)
            for (start, end, text), then in zip(found, after)]


def transcribe(source: Path, model: Path, language: str = 'auto',
               progress: Callable[[float], None] = lambda _f: None,
               cancel: threading.Event | None = None,
               work_dir: Path | None = None, short: bool = False,
               ) -> tuple[str, list[tuple[int, int, str]]]:
    """As `transcription.transcribe`, which calls this for Cohere's
    model; Whisper takes the languages it does not know."""
    folder = Path(model).parent

    def by_whisper(code: str) -> tuple[str, list[tuple[int, int, str]]]:
        other = whisper(folder)
        if other is None:
            raise TranscriptionError(_(
                'Whisper is needed for this language: Preferences › AI '
                'models'))
        return transcription.transcribe(source, other, code, progress,
                                        cancel, work_dir, short)

    if language != 'auto' and language not in LANGUAGES:
        return by_whisper(language)
    here = library(folder)
    if here is None or missing(folder):
        raise TranscriptionError(_(
            'Download a transcription model in Preferences › AI models.'))

    def line(text: str) -> None:
        match = transcription._PROGRESS.search(text)
        if match:
            progress(0.05 + 0.95 * min(100, int(match.group(1))) / 100)

    with tempfile.TemporaryDirectory(dir=work_dir,
                                     prefix='.transcribe-') as temporary:
        base = Path(temporary)
        sound, result = base / 'sound.wav', base / 'result.json'
        extract_audio(source, sound, cancel)
        progress(0.05)
        (base / 'job.json').write_text(json.dumps({
            'library': str(here), 'model': str(model),
            'guesser': str(folder / GUESSER.name), 'voices': str(VOICE),
            'sound': str(sound), 'result': str(result),
            'usual': user_language(),
            'languages': LANGUAGES, 'threads': threads_for_model(),
            'language': '' if language == 'auto' else language}),
            encoding='utf-8')
        _run([sys.executable or 'python3', '-I', str(SCRIPT),
              str(base / 'job.json')], cancel, line)
        try:
            data = json.loads(result.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            raise TranscriptionError(
                f'Cohere gave no result: {error}') from error
    found = str(data.get('language') or '')
    if 'words' not in data:
        return by_whisper(found if found in transcription.LANGUAGES
                          else 'auto')
    progress(1.0)
    return found, sentences([tuple(w) for w in data['words']], found,
                            data.get('length', math.inf))
