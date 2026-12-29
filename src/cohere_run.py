# cohere_run.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Runs Cohere Transcribe with transcribe.cpp's library, in a process of
its own: a crash or a lot of memory never touches Carnet, and it is
stopped by ending it.

`python3 -I cohere_run.py job.json`: the job names the folder of the
library, the models, a 16 kHz mono 16-bit WAV, the language ('' to
recognise it) and where to write the result:
{"language": code, "words": [[start ms, end ms, text], …], "length": ms},
or {"language": code} for a language that Cohere does not know. Only the
standard library is used, nothing of Carnet."""

from __future__ import annotations

import ctypes as c
import json
import sys
import wave
from array import array

VERSION = '0.6.0'           # of transcribe.cpp: its structures change
RATE = 16000
PER_MS = RATE // 1000
BLOCK = 600 * RATE          # samples read at once to find the voices
LONGEST = 30_000            # ms given to the model at once
FAR = 3000                  # ms: what follows a longer blank is apart
WIDER = 400                 # ms given around the voices
BRIEF = 15_000              # ms: too little to be sure of the language
SURE, LIKELY = 0.95, 0.01   # of a language
LISTENED = 10_000           # ms of a blank listened to at once, louder
CPU = 1
WORDS = 3                   # TRANSCRIBE_TIMESTAMPS_WORD
# The text is there, incomplete: too long, or the same words for ever.
INCOMPLETE = (18, 19)


class Failed(Exception):
    """Told to Carnet, on one line."""


def _struct(name: str, *fields: tuple) -> type:
    return type(name, (c.Structure,), {
        '_fields_': [('struct_size', c.c_uint64), *fields]})


Backends = _struct('Backends', ('folder', c.c_char_p),
                   ('allowed', c.c_uint32))
Load = _struct('Load', ('backend', c.c_int), ('device', c.c_void_p),
               ('no_mmap', c.c_bool), ('metadata_only', c.c_bool))
Session = _struct('Session', ('threads', c.c_int), ('kv_type', c.c_int),
                  ('n_ctx', c.c_int32))
Threads = _struct('Threads', ('threads', c.c_int32))
Run = _struct(
    'Run', ('task', c.c_int), ('timestamps', c.c_int), ('pnc', c.c_int),
    ('itn', c.c_int), ('diarize', c.c_int), ('language', c.c_char_p),
    ('target', c.c_char_p), ('keep_tags', c.c_bool),
    ('family', c.c_void_p), ('drafts', c.c_int32),
    ('vocabulary', c.c_void_p), ('n_vocabulary', c.c_int32),
    ('prompt', c.c_char_p), ('prefix', c.c_char_p), ('style', c.c_int))
Word = _struct('Word', ('start', c.c_int64), ('end', c.c_int64),
               ('segment', c.c_int), ('first', c.c_int),
               ('tokens', c.c_int), ('text', c.c_char_p))
Guess = _struct('Guess', ('index', c.c_int32), ('code', c.c_char_p),
                ('name', c.c_char_p), ('p', c.c_float),
                ('logit', c.c_float))
Voices = _struct('Voices', ('threshold', c.c_double),
                 ('below', c.c_double), ('speech', c.c_int32),
                 ('silence', c.c_int32), ('around', c.c_int32),
                 ('longest', c.c_int32))
Heard = _struct('Heard', ('probs', c.c_int32), ('first', c.c_int64),
                ('segments', c.c_int32))
Voice = _struct('Voice', ('start', c.c_int64), ('end', c.c_int64))
# Their numbers in transcribe_abi_struct.
SIZES = ((Load, 0), (Session, 1), (Run, 2), (Word, 7), (Backends, 15),
         (Threads, 20), (Guess, 23), (Threads, 25), (Voices, 26),
         (Heard, 27), (Voice, 28))


def pieces(voices: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """What the model hears at once, from the (start, end) of the voices
    in ms: some 30 seconds at most, cut where nobody speaks, the widest
    blank first, and no long blank inside."""
    found: list[tuple[int, int]] = []
    here: list[tuple[int, int]] = []
    for voice in voices:
        if here and voice[0] - here[-1][1] >= FAR:
            found.append((here[0][0], here[-1][1]))
            here = []
        while here and voice[1] - here[0][0] > LONGEST:
            def worth(n: int, now=here, then=voice) -> tuple[bool, int]:
                after = now[n][0] if n < len(now) else then[0]
                late = now[n - 1][1] - now[0][0] >= LONGEST // 2
                return late, after - now[n - 1][1] if late else n
            cut = max(range(1, len(here) + 1), key=worth)
            found.append((here[0][0], here[cut - 1][1]))
            here = here[cut:]
        here.append(voice)
    if here:
        found.append((here[0][0], here[-1][1]))
    return found


def punctuated(words: list[tuple[int, int, str]], text: str,
               ) -> list[tuple[int, int, str]]:
    """The words with the signs that stand alone in the text, as in
    French (« Pourquoi ? », « 8 % »): they have no time of their own."""
    found: list[tuple[int, int, str]] = []
    before, left = '', list(reversed(words))
    for sign in text.split():
        if left and left[-1][2] == sign:
            start, end, _word = left.pop()
            found.append((start, end, before + sign))
            before = ''
        elif any(letter.isalnum() for letter in sign):
            return words            # not the same words: left as they are
        elif sign[0] in '«“„([¿¡' or not found:
            before += sign + '\xa0'
        else:
            start, end, word = found[-1]
            found[-1] = (start, end, f'{word}\xa0{sign}')
    return words if left else found


def blanks(voices: list[tuple[int, int]], length: int,
           ) -> list[tuple[int, int]]:
    """Where nobody was heard for a second, by ten seconds at most."""
    ends = [0, *(end for _start, end in voices)]
    starts = [*(start for start, _end in voices), length]
    return [(at, min(at + LISTENED, b)) for a, b in zip(ends, starts)
            if b - a >= 1000 for at in range(a, b, LISTENED)]


def widened(found: list[tuple[int, int]], length: int,
            ) -> list[tuple[int, int]]:
    """The pieces with a little of the blanks around them: the start of a
    word may be too faint to be heard as a voice."""
    ends = [-length, *(end for _start, end in found)]
    starts = [*(start for start, _end in found[1:]), 3 * length]
    return [(max(0, a - min(WIDER, max(0, a - before) // 2)),
             min(length, b + min(WIDER, max(0, after - b) // 2)))
            for (a, b), before, after in zip(found, ends, starts)]


def samples(found: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Where the language is listened to: the longest piece of each
    third, as the first words may be another's."""
    third = max(1, -(-len(found) // 3))
    return [max(found[n:n + third], key=lambda p: p[1] - p[0])
            for n in range(0, len(found), third)]


class Library:
    """The few functions of transcribe.cpp that Carnet needs."""

    def __init__(self, folder: str, threads: int):
        self.threads = threads
        lib = self.lib = c.CDLL(f'{folder}/libtranscribe.so')
        for name in ('version', 'status_string'):
            getattr(lib, 'transcribe_' + name).restype = c.c_char_p
        lib.transcribe_abi_struct_size.restype = c.c_size_t
        version = lib.transcribe_version().decode()
        if version != VERSION or any(
                lib.transcribe_abi_struct_size(number) != c.sizeof(kind)
                for kind, number in SIZES):
            raise Failed(f'transcribe.cpp {version} is not {VERSION}')
        lib.transcribe_log_set(None, None)
        self.check(lib.transcribe_init_backends_ex(c.byref(self.new(
            'backend_init_params', Backends, folder=folder.encode(),
            allowed=CPU))))

    def new(self, name: str, kind: type, **values):
        made = kind()
        getattr(self.lib, f'transcribe_{name}_init')(c.byref(made))
        for key, value in values.items():
            setattr(made, key, value)
        return made

    def check(self, status: int, fine: tuple = ()) -> None:
        if status and status not in fine:
            raise Failed(self.lib.transcribe_status_string(status).decode())

    def open(self, path: str, role: str, kind: type) -> c.c_void_p:
        """A session on a model; both last as long as the process."""
        model, session = c.c_void_p(), c.c_void_p()
        self.check(self.lib.transcribe_model_load_file(
            path.encode(), c.byref(self.new(
                'model_load_params', Load, backend=CPU)), c.byref(model)))
        self.check(getattr(self.lib, f'transcribe_{role}session_init')(
            model, c.byref(self.new(f'{role}session_params', kind,
                                    threads=self.threads)),
            c.byref(session)))
        return session

    def voices(self, session: c.c_void_p, pcm, threshold: float = 0.15,
               ) -> list[tuple[int, int]]:
        """Where someone speaks, in ms."""
        self.check(self.lib.transcribe_vad_run(
            session, pcm, len(pcm), c.byref(self.new(
                'vad_params', Voices, threshold=threshold, silence=300,
                around=150))))
        heard = self.new('vad_result', Heard)
        self.check(self.lib.transcribe_vad_get_result(
            session, c.byref(heard)))
        found = []
        for number in range(heard.segments):
            voice = self.new('vad_segment', Voice)
            self.check(self.lib.transcribe_vad_get_segment(
                session, number, c.byref(voice)))
            found.append((voice.start // PER_MS, voice.end // PER_MS))
        return found

    def language(self, session: c.c_void_p, pcm) -> list[tuple[str, float]]:
        """(language, how likely) of what is spoken, the likeliest
        first."""
        self.check(self.lib.transcribe_langid_run(
            session, pcm, len(pcm), None))
        found: list[tuple[str, float]] = []
        while True:
            guess = self.new('langid_candidate', Guess)
            self.check(self.lib.transcribe_langid_get_candidate(
                session, len(found), c.byref(guess)))
            if not guess.code:
                return found
            found.append((guess.code.decode(), guess.p))

    def words(self, session: c.c_void_p, pcm, language: str,
              ) -> list[tuple[int, int, str]]:
        """What is said, each word with its times in ms."""
        lib = self.lib
        self.check(lib.transcribe_run(session, pcm, len(pcm), c.byref(
            self.new('run_params', Run, timestamps=WORDS,
                     language=language.encode()))), INCOMPLETE)
        found = []
        for number in range(lib.transcribe_n_words(session)):
            word = self.new('word', Word)
            self.check(lib.transcribe_get_word(session, number,
                                               c.byref(word)))
            text = (word.text or b'').decode(errors='replace').strip()
            if text:
                found.append((word.start, word.end, text))
        lib.transcribe_full_text.restype = c.c_char_p
        text = (lib.transcribe_full_text(session) or b'').decode(
            errors='replace').strip()
        if not found and text:      # no times: the text as it is
            return [(0, len(pcm) // PER_MS, text)]
        return punctuated(found, text)


def read(sound: wave.Wave_read, start: int, count: int,
         louder: bool = False):
    """`count` samples from `start`, as the library wants them."""
    sound.setpos(min(start, sound.getnframes()))
    raw = array('h', sound.readframes(count))
    if sys.byteorder == 'big':
        raw.byteswap()
    full = 32768
    if louder and raw:
        full = min(full, max(2 * max(max(raw), -min(raw)), 32768 // 100))
    pcm = array('f', (value / full for value in raw))
    return (c.c_float * len(pcm)).from_buffer(pcm)


def spoken(heard: list[tuple[str, float]]) -> str:
    """The language heard most surely."""
    sure: dict[str, float] = {}
    for code, p in heard:
        sure[code] = sure.get(code, 0.0) + p
    return max(sure, key=sure.get) if sure else ''


def settled(heard: list[list[tuple[str, float]]], usual: str,
            length: int) -> str:
    """The language spoken. A few words with an accent are easily heard
    as another one: the usual language then, if it may be that."""
    if length < BRIEF and usual and any(
            guesses[0][1] < SURE and dict(guesses).get(usual, 0) >= LIKELY
            for guesses in heard if guesses):
        return usual
    return spoken([guesses[0] for guesses in heard if guesses])


def work(job: dict) -> dict:
    lib = Library(job['library'], job['threads'])
    language = job['language']
    with wave.open(job['sound'], 'rb') as sound:
        if (sound.getframerate(), sound.getnchannels(),
                sound.getsampwidth()) != (RATE, 1, 2):
            raise Failed('the sound is not 16 kHz mono')
        listener = lib.open(job['voices'], 'vad_', Threads)
        voices = []
        for start in range(0, sound.getnframes(), BLOCK):
            voices += [(a + start // PER_MS, b + start // PER_MS)
                       for a, b in lib.voices(
                           listener, read(sound, start, BLOCK))]
        whole = sound.getnframes() // PER_MS
        # Someone far from the microphone: listened to again, louder.
        for start, end in blanks(voices, whole):
            voices += [(a + start, b + start) for a, b in lib.voices(
                listener, read(sound, start * PER_MS,
                               (end - start) * PER_MS, True), 0.4)]
        found = widened(pieces(sorted(voices)), whole)

        def piece(start: int, end: int):
            return read(sound, start * PER_MS, (end - start) * PER_MS)

        if not found:
            return {'language': language, 'words': []}
        if not language:
            guesser = lib.open(job['guesser'], 'langid_', Threads)
            language = settled(
                [lib.language(guesser, piece(a, b))
                 for a, b in samples(found) if b - a >= 500],
                job['usual'], sum(b - a for a, b in found))
        if language not in job['languages']:
            return {'language': language}
        writer = lib.open(job['model'], '', Session)
        words = []
        length, done = sum(b - a for a, b in found), 0
        for start, end in found:
            words += [(a + start, b + start, text) for a, b, text in
                      lib.words(writer, piece(start, end), language)]
            done += end - start
            print(f'progress = {100 * done // length}%', file=sys.stderr,
                  flush=True)
    return {'language': language, 'words': words, 'length': whole}


def main() -> int:
    with open(sys.argv[1], encoding='utf-8') as handle:
        job = json.load(handle)
    try:
        result = work(job)
    except (Failed, OSError, EOFError, wave.Error, AttributeError) as error:
        print(' '.join(str(error).split()), file=sys.stderr)
        return 1
    with open(job['result'], 'w', encoding='utf-8') as handle:
        json.dump(result, handle, ensure_ascii=False)
    return 0


if __name__ == '__main__':
    sys.exit(main())
