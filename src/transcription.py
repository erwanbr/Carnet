# transcription.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Interviews transcribed on this computer, with whisper.cpp.

Nothing leaves the computer: the sound (of a recording or of a video) is
converted to 16 kHz mono WAV (ffmpeg, or GStreamer), then read by
whisper.cpp's command line program with a model downloaded once into
Carnet's data folder. The silences are skipped (see `without_silences`). The result is
a list of timed segments (see `db.Transcript`). This module does not import GTK.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
import wave
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

MODEL_URL = 'https://huggingface.co/ggerganov/whisper.cpp/resolve/main/{}'
PROGRAMS = ('whisper-cli', 'whisper.cpp', 'whisper-cpp', 'whisper.cpp-cli')
GGML_MAGIC = b'lmgg'            # 0x67676d6c, little endian
USER_AGENT = 'Carnet'
SHORTEST_WINDOW = 512       # see `window`: about 10 seconds
WINDOW_MARGIN = 2           # seconds
# Silero VAD (MIT, github.com/snakers4/silero-vad), as whisper.cpp reads
# it: it hears where someone speaks.
VOICE = Path(__file__).with_name('silero-v6.2.0.ggml')
BLANK = 1000                # ms: a shorter silence is a breath, and kept
AROUND = 200                # ms kept around the voices
END_OF_WORD = 1000          # ms: how far off whisper.cpp may be, AROUND
                            # included
LANGUAGES = ('auto', 'fr', 'en', 'es', 'de', 'it', 'pt', 'ar', 'uk', 'ru')


@dataclass(frozen=True)
class Model:
    """A whisper.cpp model one can download."""

    name: str           # file name
    title: str
    size: int           # bytes, about
    url: str = ''       # where to download it (MODEL_URL by default)
    magic: bytes = GGML_MAGIC   # how the file starts (b'': not checked)


MODELS = (
    Model('ggml-base.bin', 'Base', 148_000_000),
    Model('ggml-small.bin', 'Small', 488_000_000),
    Model('ggml-large-v3-turbo-q5_0.bin', 'Large v3 Turbo',
          574_000_000),
)
DEFAULT_MODEL = 'ggml-small.bin'
LANGUAGE_COUNT = 100            # those whisper.cpp knows (Large v3)


class TranscriptionError(Exception):
    """The program, the model or the sound is missing or failed."""


class Cancelled(TranscriptionError):
    """Stopped by the user."""


def program() -> str | None:
    """The path of whisper.cpp's program (`CARNET_WHISPER` overrides)."""
    override = os.environ.get('CARNET_WHISPER')
    if override:
        return override if os.access(override, os.X_OK) else None
    for name in PROGRAMS:
        found = shutil.which(name)
        if found:
            return found
    return None


@lru_cache(maxsize=4)
def _knows_voices(whisper: str) -> bool:
    """Whether this whisper.cpp can skip the silences (since 1.7.6)."""
    try:
        said = subprocess.run([whisper, '-h'], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return b'--vad-model' in said.stdout + said.stderr


def without_silences(whisper: str) -> list[str]:
    """The options by which whisper.cpp listens to the voices only. It
    takes as long over a silence as over speech, and makes up a sentence
    there. The times stay those of the recording. A low threshold: a
    faint voice is not a silence."""
    if not VOICE.is_file() or not _knows_voices(whisper):
        return []
    return ['--vad', '-vm', str(VOICE), '-vt', '0.15', '-vsd', str(BLANK),
            '-vp', str(AROUND)]


def model_path(folder: Path, name: str = DEFAULT_MODEL,
               magic: bytes = GGML_MAGIC) -> Path | None:
    """The model file in the models' folder, if it is there and looks
    like one."""
    path = Path(folder) / Path(name).name
    try:
        with open(path, 'rb') as handle:
            return path if handle.read(len(magic)) == magic else None
    except OSError:
        return None


def installed_models(folder: Path) -> list[Model]:
    return [m for m in MODELS if model_path(folder, m.name) is not None]


def download_model(folder: Path, model: Model,
                   progress: Callable[[int, int], None] = lambda _d, _t: 0,
                   cancel: threading.Event | None = None) -> Path:
    """Download a model (into a part file, renamed when complete).

    Only the model's name is sent, to huggingface.co where the models
    are published. Raises TranscriptionError or Cancelled.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / model.name
    partial = folder / f'.{model.name}.part'
    request = urllib.request.Request(model.url or
                                     MODEL_URL.format(model.name),
                                     headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response, \
                open(partial, 'wb') as out:
            total = int(response.headers.get('Content-Length') or 0)
            done = 0
            while chunk := response.read(1024 * 1024):
                if cancel is not None and cancel.is_set():
                    raise Cancelled('download stopped')
                out.write(chunk)
                done += len(chunk)
                progress(done, total or model.size)
        if total and done != total:
            raise TranscriptionError('the download is incomplete')
        with open(partial, 'rb') as handle:
            if model.magic and \
                    handle.read(len(model.magic)) != model.magic:
                raise TranscriptionError('this is not the expected model')
        os.replace(partial, target)
    except OSError as error:
        partial.unlink(missing_ok=True)
        raise TranscriptionError(str(error)) from error
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return target


_quiet = threading.local()


@contextmanager
def in_background(on: bool = True):
    """What this thread runs meanwhile, nobody waits for: with the lowest
    priority and fewer threads (see `threads_for_model`), so that the
    computer stays free for the rest."""
    before, _quiet.on = is_in_background(), on
    try:
        yield
    finally:
        _quiet.on = before


def is_in_background() -> bool:
    return getattr(_quiet, 'on', False)


def threads_for_model() -> int:
    """How many threads a model may use, called from this thread."""
    cores = os.cpu_count() or 2
    if is_in_background():
        return max(1, min(4, cores // 4))
    return max(1, min(8, cores - 1))


def _run(command: list[str], cancel: threading.Event | None,
         line: Callable[[str], None] = lambda _l: None,
         output: Path | None = None, env: dict | None = None) -> None:
    """Run a program, stopped if `cancel` is set; raise on failure.
    Its standard output goes to `output` (or nowhere)."""
    nice = shutil.which('nice') if is_in_background() else None
    if nice:                    # it becomes the program: the same process
        command = [nice, '-n', '19', *command]
    sink = open(output, 'wb') if output is not None else subprocess.DEVNULL
    try:
        # Never the terminal: a program that would wait for typing
        # (llama.cpp's conversation mode) would wait for ever.
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                   stdout=sink, stderr=subprocess.PIPE,
                                   text=True, errors='replace', env=env)
    except OSError as error:
        raise TranscriptionError(f'{command[0]}: {error}') from error
    finally:
        if output is not None:
            sink.close()
    stopper = None
    if cancel is not None:
        def watch() -> None:
            while process.poll() is None:
                if cancel.wait(0.3):
                    process.kill()
                    return
        stopper = threading.Thread(target=watch, daemon=True)
        stopper.start()
    tail = []
    for text in process.stderr:
        line(text)
        tail = (tail + [text.strip()])[-5:]
    process.wait()
    if cancel is not None and cancel.is_set():
        raise Cancelled('transcription stopped')
    if process.returncode != 0:
        detail = next((t for t in reversed(tail) if t), '')
        name = Path(command[3 if nice else 0]).name
        raise TranscriptionError(f'{name} failed: {detail}')


def extract_audio(source: Path, target: Path,
                  cancel: threading.Event | None = None) -> None:
    """The sound of a recording or video as 16 kHz mono 16-bit WAV."""
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg:
        command = [ffmpeg, '-nostdin', '-v', 'error', '-y', '-i',
                   str(source), '-vn', '-ar', '16000', '-ac', '1',
                   '-c:a', 'pcm_s16le', str(target)]
    else:
        gst = shutil.which('gst-launch-1.0')
        if not gst:
            raise TranscriptionError(
                'neither ffmpeg nor GStreamer can read the sound')
        command = [gst, '-q', 'filesrc', f'location={source}', '!',
                   'decodebin', '!', 'audioconvert', '!', 'audioresample',
                   '!', 'audio/x-raw,rate=16000,channels=1,format=S16LE',
                   '!', 'wavenc', '!', 'filesink', f'location={target}']
    _run(command, cancel)
    if not target.is_file() or target.stat().st_size <= 44:
        raise TranscriptionError('this file has no sound')


_PROGRESS = re.compile(r'progress\s*=\s*(\d+)\s*%')
_HEARD = re.compile(r'Including segment \d+: ([\d.]+) - ([\d.]+)')
_NOISE = re.compile(r'^\s*[\[(*♪][^\])]*[\])*♪]?\s*$')
# What Whisper read at the end of films, and says when nobody speaks.
_CREDITS = re.compile(
    r"^\W*(sous-titr(age|es|é)\b.*(radio-canada|st'? ?\d+|amara|"
    r"communaut|soustitreur).*|(subtitles|captions|transcri\w+) by\b.*"
    r"(amara|community).*|(amara\.org))\W*$", re.IGNORECASE)


def parse_output(data: dict) -> tuple[str, list[tuple[int, int, str]]]:
    """(language, segments) from whisper.cpp's JSON output (-oj)."""
    language = ''
    result = data.get('result')
    if isinstance(result, dict):
        language = str(result.get('language') or '')
    parts = []
    for item in data.get('transcription') or []:
        if not isinstance(item, dict):
            continue
        offsets = item.get('offsets') or {}
        text = str(item.get('text') or '').strip()
        try:
            start, end = int(offsets['from']), int(offsets['to'])
        except (KeyError, TypeError, ValueError):
            continue
        if not text or _NOISE.match(text) or _CREDITS.match(text):
            continue        # silence: [Music], (applause), ♪…
        parts.append((start, max(start, end), text))
    return language, parts


def from_the_voice(parts: list[tuple[int, int, str]],
                   voices: list[tuple[int, int]],
                   ) -> list[tuple[int, int, str]]:
    """The segments, each from where someone speaks to where they stop:
    once the silences are skipped, whisper.cpp often starts one with the
    last sound before a blank, which may be long, or ends it after. `voices`: (start, end) in ms, in order."""
    found = []
    for start, end, text in parts:
        here = [(a, b) for a, b in voices if b > start and a < end]
        if here and start >= here[0][0] and len(here) > 1 and \
                here[0][1] - start <= END_OF_WORD and \
                here[1][0] - here[0][1] >= BLANK // 2:
            del here[0]         # the end of what was said before
        if len(here) > 1 and end - here[-1][0] <= END_OF_WORD and \
                here[-1][0] - here[-2][1] >= BLANK // 2:
            del here[-1]        # the start of what is said next
        if here:
            start, end = max(start, here[0][0]), min(end, here[-1][1])
        found.append((start, end, text))
    return found


def window(sound: Path) -> int:
    """How much whisper.cpp listens to for a short WAV (its --audio-ctx,
    50 for a second), or 0 for its usual 30 seconds. It takes as long
    over silence as over speech; with too little room after the last
    word, it says the sentence twice."""
    try:
        with wave.open(str(sound), 'rb') as handle:
            seconds = handle.getnframes() / handle.getframerate()
    except (OSError, EOFError, wave.Error, ZeroDivisionError):
        return 0
    size = max(SHORTEST_WINDOW,
               64 * math.ceil((seconds + WINDOW_MARGIN) * 50 / 64))
    return size if size < 1500 else 0


def said_twice(parts: list[tuple[int, int, str]]) -> bool:
    """Whether a sentence of a few words comes twice in a row: said so,
    or a window too short."""
    text = ' '.join(text for _s, _e, text in parts)
    sentences = [re.findall(r'\w+', s.lower())
                 for s in re.split(r'[.!?…؟。]+', text)]
    sentences = [s for s in sentences if s]
    return any(a == b and len(a) > 2
               for a, b in zip(sentences, sentences[1:]))


def transcribe(source: Path, model: Path, language: str = 'auto',
               progress: Callable[[float], None] = lambda _f: None,
               cancel: threading.Event | None = None,
               work_dir: Path | None = None, short: bool = False,
               ) -> tuple[str, list[tuple[int, int, str]]]:
    """Transcribe a recording or video: (language, segments).

    `progress` receives a fraction (the sound's conversion counts for
    the first 5 %). `short`: a sentence someone waits for, listened to
    in a window of its length. Raises TranscriptionError or Cancelled.
    """
    from . import cohere            # which needs this module
    if Path(model).name == cohere.MODEL.name:
        return cohere.transcribe(source, model, language, progress, cancel,
                                 work_dir, short)
    whisper = program()
    if whisper is None:
        raise TranscriptionError('whisper.cpp is not installed')
    if language not in LANGUAGES and not (len(language) == 2
                                          and language.isalpha()):
        language = 'auto'      # (any two letter code: see interpreter)
    with tempfile.TemporaryDirectory(dir=work_dir,
                                     prefix='.transcribe-') as folder:
        sound = Path(folder) / 'sound.wav'
        extract_audio(source, sound, cancel)
        progress(0.05)
        base = Path(folder) / 'out'
        threads = max(1, min(8, (os.cpu_count() or 2) - 1))

        voices: list[tuple[int, int]] = []

        def line(text: str) -> None:
            heard = _HEARD.search(text)
            if heard:
                voices.append((round(float(heard[1]) * 1000),
                               round(float(heard[2]) * 1000)))
            match = _PROGRESS.search(text)
            if match:
                progress(0.05 + 0.95 * min(100, int(match.group(1))) / 100)

        def listen(size: int) -> tuple[str, list[tuple[int, int, str]]]:
            voices.clear()
            _run([whisper, '-m', str(model), '-f', str(sound), '-l',
                  language, '-t', str(threads), '-pp', '-oj', '-of',
                  str(base)] + (['-ac', str(size)] if size else [])
                 + without_silences(whisper),
                 cancel, line)
            try:
                data = json.loads(base.with_suffix('.json').read_text(
                    encoding='utf-8', errors='replace'))
            except (OSError, ValueError) as error:
                raise TranscriptionError(
                    f'whisper.cpp gave no result: {error}') from error
            spoken, parts = parse_output(data)
            return spoken, from_the_voice(parts, voices)

        size = window(sound) if short else 0
        found, parts = listen(size)
        if size and said_twice(parts):
            found, parts = listen(0)
    progress(1.0)
    # Of a silence, whisper.cpp says that it is in English.
    return found if language == 'auto' else language, parts


def timestamp(ms: int) -> str:
    """'1:02:03' or '2:03'."""
    seconds = max(0, ms) // 1000
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return (f'{hours}:{minutes:02d}:{seconds:02d}' if hours
            else f'{minutes}:{seconds:02d}')
