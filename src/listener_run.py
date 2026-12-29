# listener_run.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Listens to a conversation as it is spoken, in a process of its own
(see `listener`): finds where each sentence ends, which of the two
languages it is in, and writes it down when Cohere knows it.

`python3 -I listener_run.py job.json`, the sound (16 kHz, mono, 16-bit)
on the standard input until the conversation ends. A line of JSON for
each thing heard: {"voice": true or false} when someone starts or stops
speaking, {"language": code, "text": what is said (null for a language
Cohere does not know), "sound": the sentence in base64}, {"problem":
text} for a sentence lost, or {"error": text} at the end. Nothing is written on the disk."""

from __future__ import annotations

import base64
import json
import os
import queue
import sys
import threading
from array import array

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cohere_run import (LIKELY, PER_MS, RATE, Failed, Library,  # noqa: E402
                        Session, Threads, c)

STEP = 250                  # ms: how often the voices are looked for
AROUND = 150                # ms the library keeps around a voice
PAUSE = 1000                # ms of silence that end a sentence
LONGEST = 20_000            # ms: a longer sentence is cut
BEFORE = 1000               # ms kept while nobody speaks
MARGIN = 300                # ms given before a voice
VOICE = 0.5                 # how sure: the speakers are near
TELLING = 500               # ms: too short to tell a language
CLEARLY = 3                 # times likelier than the other language
CODES = {'he': 'iw'}        # as the small model names them


def sentence(voices: list[tuple[int, int]], length: int,
             over: bool = False) -> tuple[int, int] | None:
    """The first sentence that is finished, (start, end) in ms, among the
    voices heard in `length` ms; `over`: nothing more will come."""
    for (start, end), then in zip(voices, voices[1:]):
        if then[0] - end >= PAUSE - 2 * AROUND:
            return voices[0][0], end
    if not voices:
        return None
    start, end = voices[0][0], voices[-1][1]
    if over or length - end >= PAUSE - AROUND:
        return start, end
    if length - start < LONGEST:
        return None
    if len(voices) == 1:
        return start, length
    widest = max(range(1, len(voices)),
                 key=lambda n: voices[n][0] - voices[n - 1][1])
    return start, voices[widest - 1][1]


def chosen(guesses: list[tuple[str, float]], mine: str, theirs: str,
           last: str = '') -> str:
    """Which of the two languages is spoken. When it is not clear, the
    one that did not speak last: they answer each other."""
    likely = dict(guesses)
    a, b = (likely.get(CODES.get(code, code), 0.0)
            for code in (mine, theirs))
    if last and (max(a, b) < LIKELY or max(a, b) < CLEARLY * min(a, b)):
        return theirs if last == mine else mine
    return theirs if b > a else mine


def tell(**what) -> None:
    print(json.dumps(what, ensure_ascii=True), flush=True)


def sound_of(samples: array) -> str:
    raw = array('h', (int(value * 32768) for value in samples))
    if sys.byteorder == 'big':
        raw.byteswap()
    return base64.b64encode(raw.tobytes()).decode('ascii')


def listen(job: dict, stream) -> None:
    lib = Library(job['library'], 1)
    listener = lib.open(job['voices'], 'vad_', Threads)
    lib.threads = job['threads']
    guesser = lib.open(job['guesser'], 'langid_', Threads)
    mine, theirs = job['mine'], job['theirs']
    writer = lib.open(job['model'], '', Session) \
        if {mine, theirs} & set(job['languages']) else None
    tell(ready=True)

    # Read aside: the microphone does not wait while a sentence is
    # written down.
    pieces: queue.Queue[bytes] = queue.Queue()

    def read() -> None:
        while True:
            piece = stream.read(STEP * PER_MS * 2)
            pieces.put(piece)
            if not piece:
                return

    threading.Thread(target=read, daemon=True).start()

    def pcm(samples: array):
        return (c.c_float * len(samples)).from_buffer(samples)

    heard, last, speaking, over = array('f'), '', False, False
    while not over:
        waiting = [pieces.get()]
        while not pieces.empty():
            waiting.append(pieces.get())
        over = not waiting[-1]
        raw = array('h', b''.join(p[:len(p) // 2 * 2] for p in waiting))
        if sys.byteorder == 'big':
            raw.byteswap()
        heard.extend(value / 32768 for value in raw)
        while heard:
            length = len(heard) // PER_MS
            voices = lib.voices(listener, pcm(heard[:]), VOICE)
            found = sentence(voices, length, over)
            now = bool(voices) and found is None
            if now != speaking:
                speaking = now
                tell(voice=now)
            if found is None:
                if not voices:
                    del heard[:max(0, len(heard) - BEFORE * PER_MS)]
                break
            start, end = max(0, found[0] - MARGIN), found[1]
            said = heard[start * PER_MS:end * PER_MS]
            del heard[:end * PER_MS]
            try:
                guesses = lib.language(guesser, pcm(said[:])) \
                    if found[1] - found[0] >= TELLING else []
                language = chosen(guesses, mine, theirs, last)
                text = None
                if language in job['languages']:
                    glue = '' if language in ('zh', 'ja') else ' '
                    text = glue.join(word for _a, _b, word in lib.words(
                        writer, pcm(said[:]), language))
            except Failed as error:
                tell(problem=' '.join(str(error).split()))
                continue
            if text == '':
                continue            # a noise, not a sentence
            last = language
            tell(language=language, text=text, sound=sound_of(said))


def main() -> int:
    with open(sys.argv[1], encoding='utf-8') as handle:
        job = json.load(handle)
    try:
        listen(job, sys.stdin.buffer)
    except (Failed, OSError, AttributeError) as error:
        tell(error=' '.join(str(error).split()))
        return 1
    return 0


if __name__ == '__main__':
    assert RATE == 16000        # what `listener` sends
    sys.exit(main())
