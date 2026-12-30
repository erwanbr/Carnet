# interpreter_pane.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The pocket interpreter (see `interpreter`), in the Notes: a button
that listens to the whole conversation, two others, one for each person,
where it is noisy, and the translation in large letters, to turn the
screen towards the other. The conversation is written in a note of its
own as it goes."""

from __future__ import annotations

import shutil
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, GLib, Gtk, Pango

from . import cohere, interpreter, roles, translation, voice_memo
from .db import Note
from .interpreter import ME, THEM, Turn, first_name
from .listener import Listener, wav
from .media import author_name
from .richtext import MARKDOWN
from .transcript_window import language_name
from .transcription import TranscriptionError, transcribe
from .widgets import clear_box, confirm

LANGUAGES = tuple(translation.NAMES)
SOUNDS = 10         # the last sentences, which may be heard again


@dataclass
class Sentence:
    """One of the conversation, waiting for its translation."""

    who: str
    text: str | None            # None: not written down yet
    sound: bytes
    instead: Turn | None = None     # heard in the wrong language


class InterpreterPane(Gtk.Box):
    """A conversation between the reporter and someone met. `ended` is
    called with its note, or None, each time one is over: the pane, and
    the model loaded, may serve again until `quit`."""

    def __init__(self, window, ended: Callable[[Note | None], None],
                 person=None):
        """`person`: someone of the project (a row of `project_people`),
        whose language is used and learnt, and who is named."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                         css_classes=['note-pane'])
        self.window = window
        self.project = window.project
        self._ended = ended
        self.person = person
        self.them = first_name(person['name']) if person is not None \
            else ''
        self.app = window.get_application()
        self.service = self.app.transcriber
        self.turns: list[Turn] = []
        self.note: Note | None = None           # of this conversation
        self.server: interpreter.Server | None = None
        self.recorder: voice_memo.Recorder | None = None
        self.listener: Listener | None = None   # a conversation
        self._stopping = False                  # its last sentence
        self._finishing = False                 # then it is over
        self._stay = False          # over only if something was said
        self._ignore = False        # the sentence on its way: discarded
        self._waiting_sentences: list[Sentence] = []
        self._awake = 0                         # the screen stays on
        self._who = ME
        self._busy = False
        self._closing = False
        self._tick = 0
        self.folder = Path(tempfile.mkdtemp(
            prefix='carnet-interpreter-', dir=GLib.get_user_cache_dir()))
        self.mine = self.service.reader_language
        if self.mine not in LANGUAGES:
            self.mine = 'en'
        self.theirs = self._their_language()

        # Their language, who they are; over, discarded, full screen.
        names = [language_name(code) for code in LANGUAGES]
        self.language = Gtk.DropDown(
            model=Gtk.StringList.new(names), enable_search=True,
            expression=Gtk.PropertyExpression.new(
                Gtk.StringObject, None, 'string'),
            tooltip_text=_('The language of the person you talk with'))
        self.language.set_selected(LANGUAGES.index(self.theirs))
        self._language_handler = self.language.connect(
            'notify::selected', self._on_language)
        self.people = Gtk.DropDown(
            tooltip_text=_('Who you talk with'))
        self._people_handler = self.people.connect(
            'notify::selected', self._on_person)
        self.done = Gtk.Button(label=_('Done'), visible=False)
        self.done.connect('clicked', lambda _b: self.finish())
        discard = Gtk.Button(icon_name='user-trash-symbolic',
                             tooltip_text=_('Discard'),
                             css_classes=['flat', 'dim-label'])
        discard.connect('clicked', lambda _b: self._ask_discard())
        self.full = Gtk.ToggleButton(
            icon_name='view-fullscreen-symbolic',
            tooltip_text=_('Full screen (F11)'),
            css_classes=['flat', 'dim-label'])
        self.full.connect('toggled', lambda b: window.notes.fill_screen(
            b.get_active()))
        top = Gtk.Box(spacing=6)
        top.append(self.language)
        top.append(self.people)
        top.append(Gtk.Box(hexpand=True))
        for widget in (self.done, discard, self.full):
            top.append(widget)

        self.banner = Adw.Banner()
        # What was said before, in the reporter's language.
        self.history = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=6, valign=Gtk.Align.END)
        self.scroller = Gtk.ScrolledWindow(
            child=self.history, max_content_height=130, visible=False,
            propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.scroller.get_vadjustment().connect(
            'changed', lambda a: a.set_value(a.get_upper()))
        # The last sentence, large.
        # Selectable, but never focused: no caret before the sentence.
        self.big = Gtk.Label(wrap=True, selectable=True, focusable=False,
                             justify=Gtk.Justification.CENTER,
                             css_classes=['interpreter-big'])
        self.said = Gtk.Label(wrap=True, selectable=True, focusable=False,
                              justify=Gtk.Justification.CENTER,
                              css_classes=['interpreter-said', 'dim-label'])
        self.other = Gtk.Button(halign=Gtk.Align.CENTER, visible=False,
                                css_classes=['flat', 'accent'])
        self.other.connect('clicked', lambda _b: self._hear_again(
            self.turns[-1]) if self.turns else None)
        self.spinner = Adw.Spinner(visible=False, width_request=32,
                                   height_request=32)
        stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                        valign=Gtk.Align.CENTER, vexpand=True)
        for widget in (self.scroller, self.spinner, self.big, self.said,
                       self.other):
            stage.append(widget)
        self.scroller.set_margin_bottom(18)

        # The whole conversation; each voice where it is noisy; typing.
        self.talk_icon = Gtk.Image(pixel_size=26)
        self.talk = Gtk.Button(child=self.talk_icon, sensitive=False,
                               valign=Gtk.Align.CENTER,
                               css_classes=['circular', 'mic-button'])
        self.talk.connect('clicked', lambda _b: self._talk())
        self.buttons = {}
        for who in (ME, THEM):
            content = Adw.ButtonContent(
                icon_name='audio-input-microphone-symbolic')
            button = Gtk.Button(child=content, valign=Gtk.Align.CENTER,
                                css_classes=['pill', 'flat'])
            button.connect('clicked', lambda _b, w=who: self._voice(w))
            self.buttons[who] = (button, content)
        voices = Gtk.CenterBox(
            start_widget=self.buttons[ME][0], center_widget=self.talk,
            end_widget=self.buttons[THEM][0])
        self.typed = Gtk.Entry(hexpand=True,
                               placeholder_text=_('Type, then Enter'))
        self.typed.connect('activate', lambda _e: self._typed())
        self.writer = Gtk.DropDown(model=self._writers())
        typing = Gtk.Box(spacing=6)
        typing.append(self.writer)
        typing.append(self.typed)
        reveal = Gtk.Revealer(child=typing)
        type_button = Gtk.ToggleButton(
            label=_('Type instead'), halign=Gtk.Align.CENTER,
            css_classes=['flat', 'dim-label'])
        type_button.connect('toggled', lambda b: (
            reveal.set_reveal_child(b.get_active()),
            self.typed.grab_focus() if b.get_active() else None))
        for widget in (top, self.banner, stage, voices, type_button,
                       reveal):
            self.append(widget)
        self._show_people()
        self._labels()
        self._show_last()
        self._start()

    # -- the conversation -----------------------------------------------

    @property
    def listening(self) -> bool:
        """The microphone is open."""
        return self.listener is not None or self.recorder is not None

    @property
    def going(self) -> bool:
        """Something is said, or was, and is not over."""
        return bool(self.turns) or self.listening or \
            bool(self._waiting_sentences)

    @property
    def name(self) -> str:
        return self.person['name'] if self.person is not None \
            else _('Conversation')

    def _show_people(self) -> None:
        """Those of the project, and nobody in particular."""
        rows = self.window.db.project_people(self.project.id)
        self._rows = [None, *rows]
        chosen = next((n for n, row in enumerate(self._rows)
                       if row is not None and self.person is not None
                       and row['id'] == self.person['id']), 0)
        with self.people.handler_block(self._people_handler):
            self.people.set_model(Gtk.StringList.new(
                [_('Someone'), *(row['name'] for row in rows)]))
            self.people.set_selected(chosen)
        self.people.set_visible(bool(rows))

    def _on_person(self, dropdown, _param) -> None:
        """Said once the conversation has started too: it takes their
        name."""
        index = dropdown.get_selected()
        if index >= len(self._rows):
            return
        self._name(self._rows[index])
        if self.turns:
            self._learn()
            self._save()
            self._show_last()
        elif not self.going:
            self._speak(self._their_language())
        self.window.notes.show_live()

    def _name(self, person) -> None:
        self.person = person
        self.them = first_name(person['name']) if person is not None \
            else ''
        self.writer.set_model(self._writers())
        self._labels()

    def _speak(self, language: str) -> None:
        self.theirs = language
        with self.language.handler_block(self._language_handler):
            self.language.set_selected(LANGUAGES.index(language))
        self._labels()
        self._prepare()

    def begin(self, person=None) -> None:
        """Another conversation, the model still loaded."""
        self._name(person)
        self._show_people()
        self._speak(self._their_language())
        self._show_last()

    def finish(self, now: bool = False) -> None:
        """The conversation is over: the last sentence is waited for,
        unless `now`."""
        self._finishing, self._stay = True, False
        self._stop_talk(now=now)
        if now:
            self._drop()
        self._over()

    def _drop(self) -> None:
        """What is being recorded or translated is not wanted."""
        if self.recorder is not None:
            self.recorder.cancel()
            self._recorded()
        self._ignore = self._busy
        self._waiting_sentences.clear()

    def _over(self) -> None:
        """Told once nothing is on its way."""
        if not self._finishing or self.listening or \
                self._waiting_sentences or self._busy and not self._ignore:
            return
        self._finishing = False
        if self._stay and not self.turns:
            return                      # nothing was heard yet
        note = self.note
        self._forget()
        self._ended(note)

    def _forget(self) -> None:
        self.turns, self.note = [], None
        self._finishing = False
        self.full.set_active(False)
        self._show_history()
        self.banner.set_revealed(False)
        self._sensitive(not self._busy and self.server is not None)
        self._labels()
        self._show_last()

    def _ask_discard(self) -> None:
        if not self.turns:
            self.discard()
            return
        confirm(self.window, _('Discard this conversation?'),
                _('What was said is deleted for good.'), _('Discard'),
                self.discard)

    def discard(self) -> None:
        self._stop_talk(now=True)
        self._drop()
        if self.note is not None:
            self.window.db.delete_note(self.note.id)
        self._forget()
        self._ended(None)

    def _save(self) -> None:
        """Written in its note after each sentence: nothing is lost."""
        db = self.window.db
        names = {ME: author_name(db) or _('Me')}
        if self.person is not None:
            names[THEM] = self.person['name']
        if self.note is None:
            day = self.turns[0].at.date().isoformat()
            self.note = Note(None, self.project.id, day,
                             body_format=MARKDOWN, role=roles.CONVERSATIONS)
        self.note.title = self.name
        self.note.body = interpreter.entry(self.turns, names)
        self.note = db.save_note(self.note)

    # -- languages --------------------------------------------------------

    def _their_language(self) -> str:
        """The person's language if known, else the last one used in the
        project."""
        if self.person is not None and \
                self.person['language'] in LANGUAGES:
            return self.person['language']
        key = f'interpreter_language:{self.window.project.uuid}'
        code = self.window.db.get_setting(key)
        if code in LANGUAGES:
            return code
        return 'en' if self.mine != 'en' else 'fr'

    def _on_language(self, dropdown, _param) -> None:
        self._stop_talk(now=True)
        self.theirs = LANGUAGES[dropdown.get_selected()]
        self.window.db.set_setting(
            f'interpreter_language:{self.window.project.uuid}', self.theirs)
        self._labels()
        self._prepare()

    def _learn(self) -> None:
        """Once they have spoken through it, the person's language is
        known for next time (and shown in People)."""
        person = self.person
        if person is None or person['language'] == self.theirs:
            return
        self.window.db.set_person_language(person['id'], self.theirs)
        self.person = dict(person, language=self.theirs)
        self.window.people_changed()

    def _writers(self) -> Gtk.StringList:
        return Gtk.StringList.new(
            [_('I write'), _('%s writes') % self.them if self.them
             else _('They write')])

    def _labels(self) -> None:
        if self.listener is None:
            self.talk_icon.set_from_icon_name(
                'audio-input-microphone-symbolic')
            self.talk.set_tooltip_text(
                _('Listens to both of you until you stop it')
                if not cohere.missing(self.service.models_folder) else
                _('Download Cohere Nano in Preferences › AI models.'))
        else:
            self.talk_icon.set_from_icon_name(
                'media-playback-stop-symbolic')
            self.talk.set_tooltip_text(_('Stop'))
        self._classes(self.talk, ['circular', 'mic-button'] + (
            ['destructive-action'] if self.listener is not None
            else ['suggested-action']))
        self.done.set_visible(bool(self.turns) and not self.listening)
        for who, code in ((ME, self.mine), (THEM, self.theirs)):
            button, content = self.buttons[who]
            if self.recorder is not None and who == self._who:
                content.set_icon_name('media-playback-stop-symbolic')
                content.set_label(_('Stop') + ' · ' + voice_memo.length_text(
                    self.recorder.seconds))
                self._classes(button, ['pill', 'destructive-action'])
                continue
            if who == ME:
                label = _('I speak · %s') % language_name(code)
            elif self.them:
                label = _('%(name)s speaks · %(language)s') % {
                    'name': self.them, 'language': language_name(code)}
            else:
                label = _('They speak · %s') % language_name(code)
            content.set_icon_name('audio-input-microphone-symbolic')
            content.set_label(label)
            self._classes(button, ['pill', 'flat'])

    @staticmethod
    def _classes(button: Gtk.Button, classes: list[str]) -> None:
        """Only when they change: set again four times a second, the
        colour's transition starts over and the button stays pale."""
        if set(button.get_css_classes()) != set(classes):
            button.set_css_classes(classes)

    # -- the model ------------------------------------------------------

    def _start(self) -> None:
        """Gemma loaded in the background (a few seconds, half a
        minute the first time)."""
        model = self.service.translation_model()
        problem = self.service.translation_ready()
        if problem:
            self._problem(problem)
            self._sensitive(False)
            return
        self._sensitive(True)
        self._busy = True
        self._waiting(_('Loading the translation model…'))

        try:
            # Started here: it ends with the thread that started it.
            server = interpreter.Server(model)
        except interpreter.InterpreterError as error:
            self._busy = False
            self._done_waiting()
            self._problem(str(error))
            self._sensitive(False)
            return

        def work() -> None:
            try:
                server.wait()
            except interpreter.InterpreterError as error:
                GLib.idle_add(failed, str(error))
                return
            GLib.idle_add(ready, server)

        def ready(server) -> bool:
            if self._closing:
                server.stop()
                return GLib.SOURCE_REMOVE
            self.server = server
            self._busy = False
            self._done_waiting()
            self._sensitive(True)
            self._prepare()
            problem = self.service.ready()
            if problem:
                self._problem(_('Only typing: %s') % problem)
            return GLib.SOURCE_REMOVE

        def failed(error: str) -> bool:
            self._busy = False
            self._done_waiting()
            self._problem(error)
            self._sensitive(False)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _prepare(self) -> None:
        """The instructions of both directions read in the background,
        while the first sentence is said."""
        server, mine, theirs = self.server, self.mine, self.theirs
        if server is None:
            return

        def work() -> None:
            server.prepare(mine, theirs, ME)
            server.prepare(theirs, mine, THEM)

        threading.Thread(target=work, daemon=True).start()

    def _problem(self, text: str) -> None:
        self.banner.set_title(text)
        self.banner.set_revealed(True)

    def _sensitive(self, value: bool) -> None:
        voice = value and self.listener is None and \
            not self.service.ready()
        for button, _content in self.buttons.values():
            button.set_sensitive(voice)
        self.typed.set_sensitive(value)
        self.talk.set_sensitive(
            not self._stopping if self.listener is not None else
            voice and self.server is not None and
            not cohere.missing(self.service.models_folder))

    def _waiting(self, text: str) -> None:
        self.spinner.set_visible(True)
        self.other.set_visible(False)
        self.big.set_label('')
        self.said.set_label(text)

    def _done_waiting(self) -> None:
        self.spinner.set_visible(False)
        self._show_last()

    # -- speaking -------------------------------------------------------

    def _voice(self, who: str) -> None:
        if self.recorder is not None:
            if who == self._who:
                self._stop_recording()
            return
        if self._busy or self.server is None:
            return
        self._who = who
        target = self.folder / f'{datetime.now():%H%M%S%f}.ogg'
        try:
            self.recorder = voice_memo.Recorder(target, self._on_level)
            self.recorder.start()
        except voice_memo.RecordingError as error:
            self.recorder = None
            self._problem(str(error))
            return
        self._target = target
        other = THEM if who == ME else ME
        self.buttons[other][0].set_sensitive(False)
        self.talk.set_sensitive(False)
        self.other.set_visible(False)
        self.said.set_label(_('Listening…'))
        self.big.set_label('')
        self._tick = GLib.timeout_add(250, self._show_time)
        self._labels()

    def _show_time(self) -> bool:
        if self.recorder is None:
            self._tick = 0
            return GLib.SOURCE_REMOVE
        self._labels()
        return GLib.SOURCE_CONTINUE

    def _on_level(self, value: float) -> None:
        if value < 0:
            self._problem(_('The microphone stopped'))

    def _stop_recording(self) -> None:
        recorder, who = self.recorder, self._who
        target = self._target
        self._recorded()
        for button in (*(b for b, _c in self.buttons.values()), self.talk):
            button.set_sensitive(False)
        self._busy = True
        self._waiting(_('Writing down…'))

        def finished(error: str) -> None:
            if error:
                self._finish(None, error)
                return
            self._write_down(target, who)

        recorder.stop(finished)

    def _recorded(self) -> None:
        self.recorder = None
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        self._labels()
        self.window.notes.show_live()

    def _write_down(self, target: Path, who: str, sound: bytes = b'',
                    instead: Turn | None = None) -> None:
        """The sentence recorded in `target`, which is removed, written
        down then translated."""
        model, work_dir = self.service.model(), self.folder
        language = self.mine if who == ME else self.theirs

        def work() -> None:
            text, failure = '', ''
            try:
                if sound:
                    target.write_bytes(wav(sound))
                _found, parts = transcribe(target, model, language,
                                           work_dir=work_dir, short=True)
                text = interpreter.heard(parts)
            except TranscriptionError as problem:
                failure = str(problem)
            except Exception as problem:  # noqa: BLE001 - keep going
                failure = str(problem)
            finally:
                target.unlink(missing_ok=True)
            GLib.idle_add(heard, text, failure)

        def heard(text: str, failure: str) -> bool:
            if self._closing:
                return GLib.SOURCE_REMOVE
            if self._ignore:
                self._finish(None, '')
            elif failure or not text:
                self._finish(None, failure or _('Nothing was heard'))
            else:
                self._translate(text, who, sound, instead)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    # -- the whole conversation -------------------------------------------

    def _talk(self) -> None:
        if self.listener is not None:
            self._finishing = self._stay = True
            self._stop_talk()
            return
        if self._busy or self.server is None or self.recorder is not None:
            return
        try:
            self.listener = Listener(
                self.service.models_folder, self.mine, self.theirs,
                self._on_heard, self._on_ended)
        except TranscriptionError as error:
            self._problem(str(error))
            return
        self.banner.set_revealed(False)
        # Nobody touches the computer while they talk.
        self._awake = self.app.inhibit(
            self.window, Gtk.ApplicationInhibitFlags.IDLE |
            Gtk.ApplicationInhibitFlags.SUSPEND, _('Conversation'))
        self._sensitive(True)
        self._labels()
        self._show_last()
        self.window.notes.show_live()

    def _stop_talk(self, now: bool = False) -> None:
        """The microphone closed; what was being said is still
        translated, unless `now`."""
        if now:
            self._waiting_sentences.clear()
        if self.listener is None:
            return
        if now:
            self.listener.cancel()
            self._on_ended('')
        elif not self._stopping:
            self._stopping = True
            self.listener.stop()
            self._sensitive(not self._busy)
            self._labels()

    def _on_ended(self, error: str) -> None:
        self.listener = None
        self._stopping = False
        if self._awake:
            self.app.uninhibit(self._awake)
            self._awake = 0
        self._sensitive(not self._busy and self.server is not None)
        self._labels()
        if not self._busy:
            self._show_last()
        if error:
            self._problem(error)
            self._finishing = False
        self.window.notes.show_live()
        # The last sentence, if there is one, was given before.
        self._over()

    def _on_heard(self, what: dict) -> None:
        if 'language' in what:
            who = ME if what['language'] == self.mine else THEM
            self._waiting_sentences.append(
                Sentence(who, what['text'], what['sound']))
            self._next()
        elif 'problem' in what:
            self._problem(what['problem'])
        elif 'voice' in what and not self._busy:
            if what['voice']:
                self.said.set_label(_('Listening…'))
            else:
                self._show_last()

    def _next(self) -> None:
        """The next sentence, once the one before is translated."""
        if self._busy or self.server is None or \
                not self._waiting_sentences:
            return
        sentence = self._waiting_sentences.pop(0)
        self._busy = True
        self._sensitive(False)
        if sentence.text is not None:
            self._translate(sentence.text, sentence.who, sentence.sound,
                            sentence.instead)
            return
        self._waiting(_('Writing down…'))
        self._write_down(self.folder / f'{datetime.now():%H%M%S%f}.wav',
                         sentence.who, sentence.sound, sentence.instead)

    def _hear_again(self, turn: Turn) -> None:
        """It was the other one who spoke, in the other language."""
        if not turn.sound or any(s.instead is turn
                                 for s in self._waiting_sentences):
            return
        self._waiting_sentences.insert(0, Sentence(
            THEM if turn.who == ME else ME, None, turn.sound, turn))
        self._next()

    def _typed(self) -> None:
        text = ' '.join(self.typed.get_text().split())
        if not text or self._busy or self.server is None:
            return
        self.typed.set_text('')
        self._busy = True
        self._sensitive(False)
        self._translate(text, ME if self.writer.get_selected() == 0
                        else THEM)

    def _translate(self, text: str, who: str, sound: bytes = b'',
                   instead: Turn | None = None) -> None:
        source, target = ((self.mine, self.theirs) if who == ME
                          else (self.theirs, self.mine))
        self._waiting(_('Translating…'))
        self.said.set_label(text)
        server = self.server

        def written(so_far: str) -> bool:
            if not self._closing:
                self.spinner.set_visible(False)
                self.big.set_label(so_far)
            return GLib.SOURCE_REMOVE

        def work() -> None:
            try:
                answer = server.translate(
                    text, source, target, who,
                    lambda so_far: GLib.idle_add(written, so_far))
                GLib.idle_add(self._finish, Turn(
                    who, text, source, answer or '…', target,
                    instead.at if instead else datetime.now(), sound), '',
                    instead)
            except interpreter.InterpreterError as error:
                GLib.idle_add(self._finish, None, str(error))

        threading.Thread(target=work, daemon=True).start()

    def _finish(self, turn: Turn | None, error: str,
                instead: Turn | None = None) -> bool:
        if self._closing:
            return GLib.SOURCE_REMOVE
        self._busy = False
        self.spinner.set_visible(False)
        self._sensitive(self.server is not None)
        if self._ignore:                # discarded, or over, meanwhile
            self._ignore = False
            self._show_last()
            return GLib.SOURCE_REMOVE
        place = next((n for n, t in enumerate(self.turns)
                      if t is instead), None)
        if turn is not None:
            if place is None:
                self.turns.append(turn)
            else:
                self.turns[place] = turn
            for old in self.turns[:-SOUNDS]:
                old.sound = b''
            self._show_history()
            self.banner.set_revealed(False)
            self._learn()
            self._save()
        elif error:
            self._problem(error)
        self._labels()
        self._show_last()
        self.window.notes.show_live()
        self._next()
        self._over()
        return GLib.SOURCE_REMOVE

    # -- what is shown --------------------------------------------------

    def _show_last(self) -> None:
        last = self.turns[-1] if self.turns else None
        self.other.set_visible(last is not None and bool(last.sound))
        if last is None and (self.listener is not None or not
                             cohere.missing(self.service.models_folder)):
            self.big.set_label(_('Speak, each in turn'))
            self.said.set_label(_('The translation comes after a second '
                                  'of silence.'))
            return
        if last is None:
            self.big.set_label(_('Press a button and speak'))
            self.said.set_label(_('Press it again when the sentence is '
                                  'over: its translation shows here, '
                                  'large, for the other person.'))
            return
        self.big.set_label(last.translated)
        self.said.set_label(last.said)
        self.other.set_label(self._it_was(last))

    @staticmethod
    def _it_was(turn: Turn) -> str:
        return _('It was in %s') % language_name(turn.target)

    def _show_history(self) -> None:
        """All but the last sentence, shown large."""
        clear_box(self.history)
        for turn in self.turns[:-1]:
            self.history.append(self._line(turn))
        self.scroller.set_visible(len(self.turns) > 1)

    def _line(self, turn: Turn) -> Gtk.Box:
        mine = turn.said if turn.who == ME else turn.translated
        line = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        line.append(Gtk.Label(
            label=mine, wrap=True, justify=Gtk.Justification.CENTER,
            css_classes=['dim-label'] if turn.who == ME else ['heading']))
        if turn.sound:
            again = Gtk.Button(icon_name='view-refresh-symbolic',
                               valign=Gtk.Align.CENTER,
                               tooltip_text=self._it_was(turn),
                               css_classes=['flat', 'dim-label',
                                            'hear-again'])
            again.connect('clicked', lambda _b: self._hear_again(turn))
            line.append(again)
        return line

    def quit(self) -> None:
        """The model leaves the memory."""
        self._stop_talk(now=True)
        self._drop()
        self._closing = True
        if self.server is not None:
            server, self.server = self.server, None
            threading.Thread(target=server.stop, daemon=True).start()
        shutil.rmtree(self.folder, ignore_errors=True)
