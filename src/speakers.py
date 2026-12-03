# speakers.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Who speaks when, in an interview: speaker diarization on this
computer, by sherpa-onnx (k2-fsa, Apache 2.0).

Carnet downloads, into the models' folder the reporter chose, the
program (sherpa-onnx-offline-speaker-diarization, a release of
github.com/k2-fsa/sherpa-onnx) and its two models: pyannote's
segmentation (where someone speaks) and a speaker embedding (whose voice
it is, any language). The sound goes in as 16 kHz WAV; out come turns
(start, end, speaker), given to each sentence of the transcript by the
longest overlap. `CARNET_DIARIZE` names another program. Nothing is sent
anywhere. This module does not import GTK.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import tarfile
import tempfile
import threading
from pathlib import Path

from .transcription import (Cancelled, Model, TranscriptionError, _run,
                            extract_audio)

VERSION = 'v2.0.3'
RELEASES = 'https://github.com/k2-fsa/sherpa-onnx/releases/download/'
PROGRAM = 'sherpa-onnx-offline-speaker-diarization'
FOLDER = 'sherpa-onnx'              # in the models' folder
BZIP2 = b'BZh'
_ARCHIVES = {
    'x86_64': (f'sherpa-onnx-{VERSION}-linux-x64-shared-no-tts.tar.bz2',
               27_264_882),
    'aarch64': (f'sherpa-onnx-{VERSION}-linux-aarch64-shared-cpu.tar.bz2',
                29_516_176),
}
SEGMENTATION = Model(
    'sherpa-onnx-pyannote-segmentation-3-0.tar.bz2',
    'Pyannote segmentation 3.0', 6_958_444,
    RELEASES + 'speaker-segmentation-models/'
    'sherpa-onnx-pyannote-segmentation-3-0.tar.bz2', BZIP2)
EMBEDDING = Model(
    '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx',
    '3D-Speaker CAM++', 28_281_165,
    RELEASES + 'speaker-recongition-models/'
    '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx', b'')
_TURN = re.compile(r'^\s*(\d+(?:\.\d+)?)\s+--\s+(\d+(?:\.\d+)?)\s+'
                   r'speaker_(\d+)\s*$')


def program_model() -> Model | None:
    """The program's archive for this computer (None: not published)."""
    machine = platform.machine().lower()
    found = _ARCHIVES.get('aarch64' if machine in ('arm64', 'aarch64')
                          else machine)
    if found is None:
        return None
    name, size = found
    return Model(name, 'sherpa-onnx', size, RELEASES + f'{VERSION}/{name}',
                 BZIP2)


def parts() -> list[Model]:
    """What has to be downloaded, in that order."""
    program = program_model()
    return [m for m in (program, SEGMENTATION, EMBEDDING) if m is not None]


def unpack(folder: Path, archive: Path) -> None:
    """Unpack a downloaded archive into the sherpa-onnx folder, then
    remove it (only regular files and folders are taken)."""
    target = Path(folder) / FOLDER
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, 'r:bz2') as tar:
        tar.extractall(target, filter='data')
    archive.unlink(missing_ok=True)


def program(folder: Path) -> Path | None:
    """The diarization program: CARNET_DIARIZE, the one Carnet
    downloaded, or one installed."""
    override = os.environ.get('CARNET_DIARIZE')
    if override:
        return Path(override) if os.access(override, os.X_OK) else None
    for found in sorted((Path(folder) / FOLDER).glob(f'*/bin/{PROGRAM}')):
        if os.access(found, os.X_OK):
            return found
    found = shutil.which(PROGRAM)
    return Path(found) if found else None


def segmentation_model(folder: Path) -> Path | None:
    found = sorted((Path(folder) / FOLDER).glob(
        'sherpa-onnx-pyannote-segmentation-3-0/model.onnx'))
    return found[0] if found else None


def embedding_model(folder: Path) -> Path | None:
    path = Path(folder) / EMBEDDING.name
    return path if path.is_file() and path.stat().st_size > 1_000_000 \
        else None


def missing(folder: Path) -> list[Model]:
    """The parts not yet on this computer."""
    lacking = []
    program_part = program_model()
    if program_part is not None and program(folder) is None:
        lacking.append(program_part)
    if segmentation_model(folder) is None:
        lacking.append(SEGMENTATION)
    if embedding_model(folder) is None:
        lacking.append(EMBEDDING)
    return lacking


def parse_turns(text: str) -> list[tuple[int, int, int]]:
    """'0.318 -- 6.865 speaker_00' lines -> (start ms, end ms, speaker)."""
    turns = []
    for line in text.splitlines():
        match = _TURN.match(line)
        if match:
            start, end = float(match.group(1)), float(match.group(2))
            if end > start:
                turns.append((round(start * 1000), round(end * 1000),
                              int(match.group(3))))
    return turns


def diarize(source: Path, folder: Path, speakers: int = 0,
            cancel: threading.Event | None = None,
            work_dir: Path | None = None) -> list[tuple[int, int, int]]:
    """The turns of speech of a recording or video (`speakers`: how many
    there are, 0 when unknown). Raises TranscriptionError or
    Cancelled."""
    executable = program(folder)
    segmentation = segmentation_model(folder)
    embedding = embedding_model(folder)
    if executable is None or segmentation is None or embedding is None:
        raise TranscriptionError('sherpa-onnx or its models are missing')
    env = dict(os.environ)
    lib = executable.parent.parent / 'lib'
    if lib.is_dir():
        env['LD_LIBRARY_PATH'] = os.pathsep.join(
            p for p in (str(lib), env.get('LD_LIBRARY_PATH', '')) if p)
    with tempfile.TemporaryDirectory(dir=work_dir,
                                     prefix='.speakers-') as folder_tmp:
        wav = Path(folder_tmp) / 'sound.wav'
        extract_audio(source, wav, cancel)
        answer = Path(folder_tmp) / 'turns.txt'
        lines: list[str] = []
        clustering = (f'--clustering.num-clusters={speakers}' if speakers
                      else '--clustering.cluster-threshold=0.5')
        _run([str(executable), clustering,
              f'--segmentation.pyannote-model={segmentation}',
              f'--embedding.model={embedding}',
              '--min-duration-on=0.3', '--min-duration-off=0.5',
              str(wav)], cancel, lines.append, output=answer, env=env)
        text = answer.read_text(errors='replace') + ''.join(lines)
    return parse_turns(text)


def assign(segments: list[tuple[int, int, str]],
           turns: list[tuple[int, int, int]]) -> list[int]:
    """The speaker of each sentence: the one who speaks the longest
    during it (-1: nobody heard). Speakers are numbered in the order
    they first speak."""
    order: dict[int, int] = {}
    for _start, _end, who in sorted(turns):
        order.setdefault(who, len(order))
    found = []
    for start, end, _text in segments:
        heard: dict[int, int] = {}
        for begin, finish, who in turns:
            overlap = min(end, finish) - max(start, begin)
            if overlap > 0:
                heard[who] = heard.get(who, 0) + overlap
        found.append(order[max(heard, key=heard.get)] if heard else -1)
    return found


__all__ = ['Cancelled', 'TranscriptionError', 'assign', 'diarize',
           'missing', 'parts', 'unpack']
