# interpreter_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The pocket interpreter (see `interpreter`): a button that listens to
the whole conversation, two others, one for each person, where it is
noisy, and the translation in large letters, to turn the screen towards
the other."""

from __future__ import annotations

import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import date, datetime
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

LANGUAGES = tuple(translation.NAMES)
SOUNDS = 10         # the last sentences, which may be heard again


@dataclass
class Sentence:
    """One of the conversation, waiting for its translation."""

    who: str
    text: str | None            # None: not written down yet
    sound: bytes
    instead: Turn | None = None     # heard in the wrong language


class InterpreterWindow(Adw.Window):
    """A conversation between the reporter and someone met."""

    def __init__(self, window, person=None):
        """`person`: someone of the project (a row of `project_people`),
        whose language is used and learnt, and who is named."""
        # One of the application's windows: hidden with the others when
        # Carnet is locked (what is said there must not stay on screen).
        super().__init__(title=_('Interpreter'), default_width=900,
                         default_height=720, transient_for=window,
                         application=window.get_application())
        self.window = window
        self.person = person
        self.them = first_name(person['name']) if person is not None \
            else ''
        app = window.get_application()
        self.service = app.transcriber
        self.turns: list[Turn] = []
        self._kept = 0                  # turns already in the notes
        self.server: interpreter.Server | None = None
        self.recorder: voice_memo.Recorder | None = None
        self.listener: Listener | None = None   # a conversation
        self._stopping = False                  # its last sentence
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

        # header: their language, keep, full screen
        self.title = Adw.WindowTitle(
            title=_('Interpreter'),
            subtitle=person['name'] if person is not None else '')
        bar = Adw.HeaderBar(title_widget=self.title)
        names = [language_name(code) for code in LANGUAGES]
        self.language = Gtk.DropDown(
            model=Gtk.StringList.new(names), enable_search=True,
            tooltip_text=_('The language of the person you talk with'))
        self.language.set_selected(LANGUAGES.index(self.theirs))
        self._language_handler = self.language.connect(
            'notify::selected', self._on_language)
        bar.pack_start(self.language)
        self.keep = Gtk.Button(
            child=Adw.ButtonContent(icon_name='document-edit-symbolic',
                                    label=_('Keep in the notes')),
            sensitive=False,
            tooltip_text=_('The conversation in the day’s note '
                           '“Conversations”'))
        self.keep.connect('clicked', lambda _b: self._keep())
        full = Gtk.ToggleButton(icon_name='view-fullscreen-symbolic',
                                tooltip_text=_('Full screen (F11)'))
        full.connect('toggled', lambda b: self.fullscreen()
                     if b.get_active() else self.unfullscreen())
        self.full = full
        bar.pack_end(full)
        bar.pack_end(self.keep)

        self.banner = Adw.Banner()
        # the last sentence, large
        # Selectable, but never focused: no caret before the sentence.
        self.big = Gtk.Label(wrap=True, selectable=True, focusable=False,
                             justify=Gtk.Justification.CENTER,
                             css_classes=['interpreter-big'])
        self.said = Gtk.Label(wrap=True, selectable=True, focusable=False,
                              justify=Gtk.Justification.CENTER,
                              css_classes=['interpreter-said', 'dim-label'])
        self.other = Gtk.Button(halign=Gtk.Align.CENTER, visible=False,
                                css_classes=['pill'])
        self.other.connect('clicked', lambda _b: self._hear_again(
            self.turns[-1]) if self.turns else None)
        self.spinner = Adw.Spinner(visible=False, width_request=32,
                                   height_request=32)
        stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                        valign=Gtk.Align.CENTER, vexpand=True,
                        margin_start=36, margin_end=36)
        for widget in (self.spinner, self.big, self.said, self.other):
            stage.append(widget)

        # what was said before
        self.history = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                   css_classes=['boxed-list'])
        scroller = Gtk.ScrolledWindow(
            child=self.history, min_content_height=150,
            max_content_height=220, propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER, margin_start=24,
            margin_end=24)
        self.scroller = scroller
        scroller.set_visible(False)

        # the whole conversation; the two voices, and typing
        self.talk_content = Adw.ButtonContent()
        self.talk = Gtk.Button(child=self.talk_content, sensitive=False,
                               margin_start=24, margin_end=24,
                               css_classes=['pill', 'interpreter-voice'])
        self.talk.connect('clicked', lambda _b: self._talk())
        self.buttons = {}
        voices = Gtk.Box(spacing=12, homogeneous=True, margin_start=24,
                         margin_end=24)
        for who in (ME, THEM):
            content = Adw.ButtonContent(
                icon_name='audio-input-microphone-symbolic')
            button = Gtk.Button(child=content,
                                css_classes=['pill', 'interpreter-voice'])
            button.connect('clicked', lambda _b, w=who: self._voice(w))
            voices.append(button)
            self.buttons[who] = (button, content)
        self.typed = Gtk.Entry(hexpand=True,
                               placeholder_text=_('Or type, then Enter'))
        self.typed.connect('activate', lambda _e: self._typed())
        self.writer = Gtk.DropDown(model=self._writers())
        typing = Gtk.Box(spacing=6, margin_start=24, margin_end=24,
                         margin_bottom=18)
        typing.append(self.writer)
        typing.append(self.typed)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for widget in (self.banner, stage, scroller, self.talk, voices,
                       typing):
            body.append(widget)
        view = Adw.ToolbarView(content=body)
        view.add_top_bar(bar)
        self.set_content(view)
        keys = Gtk.EventControllerKey()
        keys.connect('key-pressed', self._on_key)
        self.add_controller(keys)
        self.connect('close-request', self._on_close)
        # Hidden when Carnet is locked: nobody is listened to then.
        self.connect('notify::visible', self._on_visible)
        self._labels()
        self._show_last()
        self._start()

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

    def set_person(self, person) -> None:
        """Talk with someone else, the model still loaded (what was said
        before is kept or lost first: see `open_interpreter`)."""
        self._stop_talk(now=True)
        self.person = person
        self.them = first_name(person['name']) if person is not None \
            else ''
        self.title.set_subtitle(person['name'] if person is not None
                                else '')
        self.writer.set_model(self._writers())
        self.theirs = self._their_language()
        with self.language.handler_block(self._language_handler):
            self.language.set_selected(LANGUAGES.index(self.theirs))
        self.turns = []
        self._kept = 0
        self.history.remove_all()
        self.scroller.set_visible(False)
        self.keep.set_sensitive(False)
        self._labels()
        self._show_last()
        self._prepare()

    def _labels(self) -> None:
        if self.listener is None:
            self.talk_content.set_icon_name(
                'microphone-sensitivity-high-symbolic')
            self.talk_content.set_label(_('Conversation'))
            self.talk.set_tooltip_text(
                _('Listens to both of you until you stop it')
                if not cohere.missing(self.service.models_folder) else
                _('Download Cohere Nano in Preferences › AI models.'))
        else:
            self.talk_content.set_icon_name('media-playback-stop-symbolic')
            self.talk_content.set_label(
                _('Stop') + ' · ' + _('the microphone is open')
                if not self._stopping else _('The last sentence…'))
            self.talk.set_tooltip_text(None)
        self._classes(self.talk, ['destructive-action']
                      if self.listener is not None else [])
        for who, code in ((ME, self.mine), (THEM, self.theirs)):
            button, content = self.buttons[who]
            if self.recorder is not None and who == self._who:
                content.set_icon_name('media-playback-stop-symbolic')
                content.set_label(_('Stop') + ' · ' + voice_memo.length_text(
                    self.recorder.seconds))
                self._classes(button, ['destructive-action'])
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
            self._classes(button, ['suggested-action'] if who == ME
                          else [])

    @staticmethod
    def _classes(button: Gtk.Button, extra: list[str]) -> None:
        """Only when they change: set again four times a second, the
        colour's transition starts over and the button stays pale."""
        classes = ['pill', 'interpreter-voice'] + extra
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
        self.recorder = None
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        self._labels()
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
            if failure or not text:
                self._finish(None, failure or _('Nothing was heard'))
            else:
                self._translate(text, who, sound, instead)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    # -- the whole conversation -------------------------------------------

    def _talk(self) -> None:
        if self.listener is not None:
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
        self._awake = self.get_application().inhibit(
            self, Gtk.ApplicationInhibitFlags.IDLE |
            Gtk.ApplicationInhibitFlags.SUSPEND, _('Conversation'))
        self._sensitive(True)
        self._labels()
        self._show_last()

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
            self.get_application().uninhibit(self._awake)
            self._awake = 0
        self._sensitive(not self._busy and self.server is not None)
        self._labels()
        if not self._busy:
            self._show_last()
        if error:
            self._problem(error)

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

    def _on_visible(self, _window, _param) -> None:
        if not self.get_visible():
            self._stop_talk(now=True)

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
        self._sensitive(True)
        place = next((n for n, t in enumerate(self.turns)
                      if t is instead), None)
        if instead is not None and not instead.sound:
            turn = None                 # kept in the notes meanwhile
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
        elif error:
            self._problem(error)
        self.keep.set_sensitive(len(self.turns) > self._kept)
        self._show_last()
        self._next()
        return GLib.SOURCE_REMOVE

    # -- what is shown --------------------------------------------------

    def _show_last(self) -> None:
        last = self.turns[-1] if self.turns else None
        self.other.set_visible(last is not None and bool(last.sound))
        if last is None and self.listener is not None:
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
        self.history.remove_all()
        for turn in self.turns:
            self._add_row(turn)

    def _add_row(self, turn: Turn) -> None:
        who = _('Me') if turn.who == ME else self.them or _('Them')
        row = Adw.ActionRow(title=turn.said, subtitle=turn.translated,
                            use_markup=False, subtitle_lines=4,
                            title_lines=4)
        row.add_prefix(Gtk.Label(label=who, width_chars=6,
                                 max_width_chars=10, xalign=0,
                                 ellipsize=Pango.EllipsizeMode.END,
                                 css_classes=['caption-heading']))
        if turn.sound:
            again = Gtk.Button(icon_name='view-refresh-symbolic',
                               valign=Gtk.Align.CENTER,
                               tooltip_text=self._it_was(turn),
                               css_classes=['flat'])
            again.connect('clicked', lambda _b: self._hear_again(turn))
            row.add_suffix(again)
        row.add_suffix(Gtk.Label(label=turn.at.strftime('%H:%M'),
                                 css_classes=['dim-label', 'numeric']))
        self.history.prepend(row)
        self.scroller.set_visible(len(self.turns) > 1)

    # -- keeping --------------------------------------------------------

    def _keep(self) -> None:
        window = self.window
        db, project = window.db, window.project
        turns = self.turns[self._kept:]
        if not turns:
            return
        day = date.today().isoformat()
        names = {ME: author_name(db) or _('Me')}
        if self.person is not None:
            names[THEM] = self.person['name']
        text = interpreter.entry(turns, names)
        note = roles.note_of(db, project.id, day, roles.CONVERSATIONS)
        if note is None:
            note = Note(None, project.id, day,
                        roles.note_title(roles.CONVERSATIONS), text,
                        body_format=MARKDOWN, role=roles.CONVERSATIONS)
        else:
            note.body = interpreter.add_to_body(note.body, text)
        note = db.save_note(note)
        self._kept = len(self.turns)
        for turn in self.turns:
            turn.sound = b''        # written in the notes as they are
        self._show_history()
        if not self._busy:
            self._show_last()
        self.keep.set_sensitive(False)
        window.notes.refresh(select_id=note.id)
        toast = Adw.Toast(title=_('Conversation kept in the notes'))
        window.toast_overlay.add_toast(toast)

    # -- keys and closing -----------------------------------------------

    def _on_key(self, _controller, keyval, _code, _state) -> bool:
        from gi.repository import Gdk
        if keyval == Gdk.KEY_F11:
            self.full.set_active(not self.full.get_active())
            return True
        if keyval == Gdk.KEY_Escape and self.full.get_active():
            self.full.set_active(False)
            return True
        return False

    def _on_close(self, _window) -> bool:
        self._stop_talk(now=True)
        if len(self.turns) > self._kept and not self._closing:
            dialog = Adw.AlertDialog(
                heading=_('Keep the conversation?'),
                body=_('It goes into the day’s note “Conversations”. '
                       'Otherwise it is lost.'))
            dialog.add_response('lose', _('Lose it'))
            dialog.add_response('keep', _('Keep in the notes'))
            dialog.set_response_appearance(
                'lose', Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_response_appearance(
                'keep', Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response('keep')
            dialog.set_close_response('cancel')
            dialog.connect('response', self._on_answer)
            dialog.present(self)
            return True
        self._quit()
        return False

    def _on_answer(self, _dialog, response: str) -> None:
        if response == 'cancel':
            return
        if response == 'keep':
            self._keep()
        self._quit()
        self.close()

    def _quit(self) -> None:
        self._stop_talk(now=True)
        self._closing = True
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        if self.recorder is not None:
            self.recorder.cancel()
            self.recorder = None
        if self.server is not None:
            server, self.server = self.server, None
            threading.Thread(target=server.stop, daemon=True).start()
        shutil.rmtree(self.folder, ignore_errors=True)


def open_interpreter(window, person=None) -> None:
    """One interpreter at a time, its model kept loaded: shown again, for
    the person asked if what was said before is in the notes (otherwise
    it stays as it is, to be kept or lost first)."""
    current = getattr(window, 'interpreter', None)
    if current is not None and not current._closing:
        def who(row):
            return None if row is None else row['id']
        if who(current.person) != who(person) and \
                len(current.turns) <= current._kept and \
                current.listener is None and not current._busy:
            current.set_person(person)
        current.present()
        return
    window.interpreter = InterpreterWindow(window, person)
    window.interpreter.present()
