# transcription_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Transcribes interviews one after the other while Carnet is open.

Windows ask for a media to be transcribed and follow the `progress` and
`finished` signals; closing a window does not stop the work. Suspend is
blocked meanwhile, and a notification tells when a transcript is ready.
"""

from __future__ import annotations

import queue
import sys
import tarfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from gettext import gettext as _
from pathlib import Path

from gi.repository import Gio, GLib, GObject, Gtk

from . import cohere, gemma, speakers, translation
from .db import Media, Transcript
from .transcription import (LANGUAGES, MODELS, Cancelled,
                            TranscriptionError, download_model,
                            installed_models, model_path, program,
                            transcribe)


@dataclass(frozen=True)
class Data:
    """What is downloaded beside the models: the places, the maps."""

    name: str
    title: str
    size: int                       # bytes, about
    fetch: Callable                 # (folder, progress, stop event)


@dataclass
class Job:
    """A media waiting for, or being, transcribed (or its transcript
    translated: then `language` is the target, `texts` the sentences)."""

    media: Media
    path: Path | None
    language: str
    model: Path | None
    model_name: str
    texts: list[str] | None = None
    source: str = ''
    fraction: float = 0.0
    cancel: threading.Event = field(default_factory=threading.Event)
    task: object = None             # activity.Task
    # Who speaks: the segments to give a speaker to (not transcribing).
    segments: list | None = None

    @property
    def translating(self) -> bool:
        return self.texts is not None

    @property
    def finding_speakers(self) -> bool:
        return self.segments is not None


class TranscriptionService(GObject.Object):
    """The worker thread never touches the database (SQLite connections
    belong to their thread): all it needs is in the job.

    Signals: `progress` (media uuid, fraction), `finished` (media uuid,
    error text: '' when the transcript was saved)."""

    __gtype_name__ = 'CarnetTranscriptionService'
    __gsignals__ = {
        'progress': (GObject.SignalFlags.RUN_LAST, None, (str, float)),
        'finished': (GObject.SignalFlags.RUN_LAST, None, (str, str)),
        # a model download moved on, ended (error text) or stopped
        'download': (GObject.SignalFlags.RUN_LAST, None, (str,)),
    }

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.jobs: dict[str, Job] = {}
        self._queue: queue.Queue[Job] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._cookie = 0
        # model file name -> (fraction, stop event)
        self.downloads: dict[str, tuple[float, threading.Event]] = {}
        self.download_error = ''

    @property
    def models_folder(self) -> Path:
        """Where the models are downloaded (a setting of this computer:
        they are big; by default in Carnet's data folder)."""
        chosen = self.app.db.get_setting('models_folder')
        return Path(chosen) if chosen else self.data_dir / 'models'

    @property
    def data_dir(self) -> Path:
        path = self.app.db.path
        return path.parent if path is not None else Path.home()

    @property
    def model_name(self) -> str:
        """Cohere's; Whisper's best one there as long as Cohere is not
        downloaded, or where it does not exist."""
        folder = self.models_folder
        here = installed_models(folder)
        if cohere.available() and (not here or not cohere.missing(folder)):
            return cohere.MODEL.name
        return (here or MODELS)[-1].name

    @property
    def by_cohere(self) -> bool:
        """Whether Cohere is the one chosen, not Whisper."""
        return self.model_name == cohere.MODEL.name

    @property
    def language(self) -> str:
        value = self.app.db.get_setting('transcription_language', 'auto')
        return value if value in LANGUAGES else 'auto'

    def model(self) -> Path | None:
        if self.by_cohere:
            return None if cohere.missing(self.models_folder) \
                else self.models_folder / self.model_name
        return model_path(self.models_folder, self.model_name)

    def ready(self) -> str:
        """'' when transcribing is possible, else what is missing."""
        if not self.by_cohere and program() is None:
            return _('whisper.cpp is not installed (package '
                     'whisper.cpp-tools).')
        if self.model() is None:
            return _('Download a transcription model in Preferences › AI '
                     'models.')
        return ''

    # -- translation ------------------------------------------------------

    def translation_model(self) -> Path | None:
        """Gemma, which also suggests captions and reads the notes."""
        return gemma.find(self.models_folder)

    @property
    def reader_language(self) -> str:
        """The language transcripts are translated into."""
        return (self.app.db.get_setting('translation_target')
                or translation.user_language())

    def translation_ready(self) -> str:
        """'' when translating is possible, else what is missing."""
        if gemma.program() is None:
            return _('llama.cpp is not installed (package '
                     'llama.cpp-tools).')
        if self.translation_model() is None:
            return _('Download %s in Preferences › AI models.') \
                % gemma.MODEL.title
        return ''

    def speakers_ready(self) -> str:
        """'' when speakers can be recognised, else what is missing."""
        if speakers.missing(self.models_folder):
            return _('Download what recognises the speakers in '
                     'Preferences › AI models.')
        return ''

    def find_speakers(self, media: Media, path: Path,
                      said: Transcript) -> None:
        """Who speaks each sentence of a transcript."""
        if media.uuid in self.jobs:
            return
        # The folder of the models goes with the job: the worker thread
        # never reads the database.
        job = Job(media, path, '', self.models_folder, '',
                  segments=said.parts())
        self._queue_job(job)

    def translate(self, media: Media, said: Transcript) -> None:
        """Translate a transcript into the reader's language."""
        if media.uuid in self.jobs:
            return
        job = Job(media, None, self.reader_language,
                  self.translation_model(), gemma.MODEL.name,
                  texts=[text for _a, _b, text in said.parts()],
                  source=said.language)
        self._queue_job(job)

    # -- jobs -------------------------------------------------------------

    def start(self, media: Media, path: Path,
              language: str | None = None) -> None:
        """Transcribe a media (after those already waiting)."""
        if media.uuid in self.jobs:
            return
        job = Job(media, path, language or self.language, self.model(),
                  self.model_name)
        self._queue_job(job)

    def _queue_job(self, job: Job) -> None:
        media = job.media
        name = Path(media.rel_path).name
        job.task = self.app.activity.add(
            (_('Translating %s') if job.translating
             else _('Recognising the speakers of %s')
             if job.finding_speakers
             else _('Transcribing %s')) % name,
            lambda uuid=media.uuid: self.cancel(uuid))
        job.task.update(0.0, _('Waiting'))
        self.jobs[media.uuid] = job
        self._queue.put(job)
        if not self._cookie:
            window = self.app.props.active_window
            self._cookie = self.app.inhibit(
                window, Gtk.ApplicationInhibitFlags.SUSPEND,
                _('Transcribing interviews'))
        if self._worker is None:      # one worker, waiting for jobs
            self._worker = threading.Thread(target=self._work, daemon=True)
            self._worker.start()
        self.emit('progress', media.uuid, 0.0)

    def cancel(self, media_uuid: str) -> None:
        job = self.jobs.get(media_uuid)
        if job is not None:
            job.cancel.set()

    def _work(self) -> None:
        while True:
            job = self._queue.get()
            if job.cancel.is_set():
                GLib.idle_add(self._done, job, None, _('Stopped'))
                continue
            result, error = None, ''
            progress = (lambda f, j=job:
                        GLib.idle_add(self._progress, j, f))
            try:
                if job.finding_speakers:
                    turns = speakers.diarize(job.path, job.model, 0,
                                             job.cancel, self.data_dir)
                    result = speakers.assign(job.segments, turns)
                elif job.model is None:
                    raise TranscriptionError('no model')
                elif job.translating:
                    result = translation.translate(
                        job.texts, job.source, job.language, job.model,
                        progress, job.cancel)
                else:
                    result = transcribe(job.path, job.model, job.language,
                                        progress, job.cancel, self.data_dir)
            except Cancelled:
                error = _('Stopped')
            except TranscriptionError as failure:
                error = str(failure)
            except Exception as failure:   # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
                print(f'carnet: transcription failed: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._done, job, result, error)

    def _progress(self, job: Job, fraction: float) -> bool:
        job.fraction = fraction
        job.task.update(fraction, '')
        self.emit('progress', job.media.uuid, fraction)
        return GLib.SOURCE_REMOVE

    def _done(self, job: Job, result, error: str) -> bool:
        media = job.media
        self.jobs.pop(media.uuid, None)
        job.task.finish()
        if result is not None and job.finding_speakers:
            said = self.app.db.transcript(media.uuid)
            if said is not None and len(said.parts()) == len(result):
                said.set_speakers(result, said.speaker_names())
                self.app.db.save_transcript(said)
        elif result is not None and job.translating:
            said = self.app.db.transcript(media.uuid)
            if said is not None and len(said.parts()) == len(result):
                said.set_translation(job.language, result)
                self.app.db.save_transcript(said)
        elif result is not None:
            language, parts = result
            said = self.app.db.transcript(media.uuid) or Transcript(
                None, media.project_id, media.uuid)
            said.language = language
            said.model = job.model_name
            said.set_parts(parts)
            said.translation = ''       # of the previous transcript
            self.app.db.save_transcript(said)
            self._notify(media)
        if not self.jobs and self._cookie:
            self.app.uninhibit(self._cookie)
            self._cookie = 0
        self.emit('finished', media.uuid, error)
        return GLib.SOURCE_REMOVE

    def _notify(self, media: Media) -> None:
        notification = Gio.Notification.new(_('Transcript ready'))
        notification.set_body(Path(media.rel_path).name)
        notification.set_icon(Gio.ThemedIcon.new('audio-x-generic-symbolic'))
        self.app.send_notification(f'transcript-{media.uuid}', notification)

    # -- model downloads --------------------------------------------------

    def download(self, model) -> None:
        """Download a model (transcription.Model, or Data) in the
        background."""
        if model.name in self.downloads:
            return
        stop = threading.Event()
        self.downloads[model.name] = (0.0, stop)
        task = self.app.activity.add(_('Downloading %s') % model.title,
                                     stop.set)
        task.update(0.0, GLib.format_size(model.size))
        folder = self.models_folder

        def moved(done: int, total: int) -> None:
            GLib.idle_add(self._downloading, model.name, task,
                          done / total if total else 0.0)

        def work() -> None:
            error = ''
            try:
                if isinstance(model, Data):
                    model.fetch(folder, moved, stop)
                    GLib.idle_add(self._downloaded, model, task, '')
                    return
                path = download_model(folder, model, moved, stop)
                unpack = (speakers.unpack       # sherpa-onnx
                          if path.name.endswith('.tar.bz2') else
                          cohere.unpack         # transcribe.cpp
                          if path.name.endswith('.tar.gz') else None)
                if unpack is not None:
                    try:
                        unpack(folder, path)
                    except (OSError, tarfile.TarError) as failure:
                        raise TranscriptionError(
                            f'cannot unpack {path.name}: {failure}') \
                            from failure
            except Cancelled:
                error = _('Stopped')
            except Exception as failure:  # noqa: BLE001 - always say
                error = _('Stopped') if stop.is_set() else str(failure)
            GLib.idle_add(self._downloaded, model, task, error)

        threading.Thread(target=work, daemon=True).start()
        self.emit('download', model.name)

    def _downloading(self, name: str, task, fraction: float) -> bool:
        if name in self.downloads:
            self.downloads[name] = (fraction, self.downloads[name][1])
            task.update(fraction)
            self.emit('download', name)
        return GLib.SOURCE_REMOVE

    def _downloaded(self, model, task, error: str) -> bool:
        self.downloads.pop(model.name, None)
        task.finish()
        notification = Gio.Notification.new(
            _('Model downloaded') if not error
            else _('The download stopped'))
        notification.set_body(f'{model.title}{": " + error if error else ""}')
        self.app.send_notification(f'model-{model.name}', notification)
        self.download_error = error
        self.emit('download', model.name)
        return GLib.SOURCE_REMOVE

    def stop_download(self, name: str) -> None:
        if name in self.downloads:
            self.downloads[name][1].set()
