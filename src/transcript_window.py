# transcript_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The transcript of an interview, beside its player.

Clicking a sentence plays the recording from there; the sentence being
heard is highlighted. A sentence can be quoted in the Notes (a note per
recording, on the day it was made), the whole text copied. Without a
transcript yet, the window offers to make one (see
`transcription_service`).
"""

from __future__ import annotations

from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .db import VIDEO, Media, Note
from .richtext import ITALIC, MARKDOWN, QUOTE, Block, to_markdown
from . import roles, subtitles
from .textutils import fold
from .transcription import LANGUAGES, timestamp


def language_name(code: str) -> str:
    names = {'auto': _('Detect the language'), 'fr': _('French'),
             'en': _('English'), 'es': _('Spanish'), 'de': _('German'),
             'it': _('Italian'), 'pt': _('Portuguese'), 'ar': _('Arabic'),
             'uk': _('Ukrainian'), 'ru': _('Russian'), 'nl': _('Dutch'),
             'pl': _('Polish'), 'tr': _('Turkish'), 'fa': _('Persian'),
             'he': _('Hebrew'), 'zh': _('Chinese'), 'ja': _('Japanese'),
             'ko': _('Korean'), 'hi': _('Hindi'), 'sw': _('Swahili'),
             'ca': _('Catalan'), 'el': _('Greek'), 'ro': _('Romanian')}
    return names.get(code, code)


def quote_markdown(text: str, who: str, ms: int,
                   translated_from: str = '') -> str:
    """A quotation for a note: the words, who said them, and when."""
    words = ' '.join(text.split())
    source = f'{who}, {timestamp(ms)}'
    if translated_from:
        source += ' ' + _('(translated from %s)') % language_name(
            translated_from)
    return to_markdown([
        Block(QUOTE, [(f'« {words} »', frozenset())]),
        Block(QUOTE, [(f'— {source}', frozenset({ITALIC}))])])


class TranscriptWindow(Adw.Window):
    """One recording or video, and what is said in it."""

    def __init__(self, page, media: Media, path: Path | None):
        super().__init__(application=page.window.get_application(),
                         transient_for=page.window, modal=False,
                         default_width=720, default_height=720,
                         title=Path(media.rel_path).name)
        self.page = page
        self.media = media
        self.path = path
        self.app = page.window.get_application()
        self.service = self.app.transcriber
        self._rows: list[tuple[Gtk.ListBoxRow, int, int, str]] = []
        self._current = None
        self._following = False
        self._shown_from = ''       # language translated from, if so
        self.app.guard.watch(self)

        header = Adw.HeaderBar()
        self.copy_button = Gtk.Button(icon_name='edit-copy-symbolic',
                                      tooltip_text=_('Copy the transcript'))
        self.copy_button.connect('clicked', lambda _b: self._copy_all())
        header.pack_end(self.copy_button)
        self.srt_button = Gtk.Button(
            icon_name='media-view-subtitles-symbolic',
            tooltip_text=_('Export subtitles (SRT)…'))
        self.srt_button.connect('clicked', lambda _b: self._export_srt())
        header.pack_end(self.srt_button)
        self.speakers_button = Gtk.Button(
            icon_name='system-users-symbolic',
            tooltip_text=_('Who speaks? Recognise the speakers'))
        self.speakers_button.connect('clicked',
                                     lambda _b: self._find_speakers())
        header.pack_end(self.speakers_button)
        self.again_button = Gtk.Button(
            icon_name='view-refresh-symbolic',
            tooltip_text=_('Transcribe again'))
        self.again_button.connect('clicked', lambda _b: self._show_start())
        header.pack_end(self.again_button)
        # Original version / translated into the reader's language.
        self.reader = self.service.reader_language
        self.versions = Adw.ToggleGroup(css_classes=['round'],
                                        visible=False)
        self.versions.add(Adw.Toggle(name='original', label=_('Original')))
        self.versions.add(Adw.Toggle(
            name='translated', label=language_name(self.reader)))
        self.versions.set_active_name('original')
        self.versions.connect('notify::active-name',
                              lambda *_a: self._show())
        header.pack_start(self.versions)
        self.search = Gtk.SearchEntry(placeholder_text=_('Search the '
                                                         'transcript'))
        self.search.connect('search-changed', lambda _e: self._filter())
        header.set_title_widget(self.search)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.stream = None
        if path is not None and path.is_file():
            self.stream = Gtk.MediaFile.new_for_filename(str(path))
            if media.kind == VIDEO:
                player = Gtk.Video(media_stream=self.stream,
                                   height_request=240, autoplay=False)
            else:
                player = Gtk.MediaControls(media_stream=self.stream,
                                           margin_start=12, margin_end=12,
                                           margin_top=6, margin_bottom=6)
            box.append(player)
            self.stream.connect('notify::timestamp', self._on_time)
        else:
            box.append(Adw.Banner(
                title=_('The recording is not on this computer'),
                revealed=True))

        self.stack = Gtk.Stack()
        self.list = Gtk.ListBox(css_classes=['transcript'],
                                selection_mode=Gtk.SelectionMode.SINGLE)
        self.list.connect('row-activated', self._on_row)
        self.list.set_placeholder(Gtk.Label(label=_('No sentence matches'),
                                            css_classes=['dim-label'],
                                            margin_top=24))
        self.scroller = Gtk.ScrolledWindow(child=self.list, vexpand=True)
        self.stack.add_named(self.scroller, 'text')
        self.stack.add_named(self._start_page(), 'start')
        self.stack.add_named(self._working_page(), 'working')
        self.stack.add_named(self._translate_page(), 'translate')
        box.append(self.stack)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(header)
        self.toasts = Adw.ToastOverlay(child=view)
        self.set_content(self.toasts)

        self._handlers = [
            self.service.connect('progress', self._on_progress),
            self.service.connect('finished', self._on_finished),
        ]
        self.connect('close-request', self._on_close)
        key = Gtk.EventControllerKey()
        key.connect('key-pressed', self._on_key)
        self.add_controller(key)
        self._show()

    # -- states -----------------------------------------------------------

    def _start_page(self) -> Gtk.Widget:
        self.status = Adw.StatusPage(
            icon_name='audio-input-microphone-symbolic',
            title=_('No transcript yet'),
            description=_('The interview is transcribed on this computer: '
                          'nothing is sent anywhere. It takes a while, '
                          'from a quarter to the whole length of the '
                          'recording.'))
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          halign=Gtk.Align.CENTER, width_request=320)
        group = Adw.PreferencesGroup()
        self.language_row = Adw.ComboRow(
            title=_('Language'), model=Gtk.StringList.new(
                [language_name(code) for code in LANGUAGES]))
        self.language_row.set_selected(LANGUAGES.index(self.service.language))
        group.add(self.language_row)
        content.append(group)
        self.start_button = Gtk.Button(
            label=_('Transcribe'), halign=Gtk.Align.CENTER,
            css_classes=['suggested-action', 'pill'])
        self.start_button.connect('clicked', lambda _b: self._start())
        content.append(self.start_button)
        self.status.set_child(content)
        return self.status

    def _translate_page(self) -> Gtk.Widget:
        self.translate_status = Adw.StatusPage(
            icon_name='preferences-desktop-locale-symbolic',
            title=_('Not translated yet'))
        self.translate_button = Gtk.Button(
            label=_('Translate'), halign=Gtk.Align.CENTER,
            css_classes=['suggested-action', 'pill'])
        self.translate_button.connect('clicked', lambda _b: self._translate())
        self.translate_status.set_child(self.translate_button)
        return self.translate_status

    def _translate(self) -> None:
        said = self.app.db.transcript(self.media.uuid)
        if said is not None:
            self.service.translate(self.media, said)
        self._show()

    def _working_page(self) -> Gtk.Widget:
        self.working = page = Adw.StatusPage(
            icon_name='audio-input-microphone-symbolic',
            title=_('Transcribing…'),
            description=_('You can close this window and keep working: '
                          'Carnet will tell you when it is done.'))
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          halign=Gtk.Align.CENTER, width_request=320)
        self.bar = Gtk.ProgressBar(show_text=True)
        content.append(self.bar)
        stop = Gtk.Button(label=_('Stop'), halign=Gtk.Align.CENTER,
                          css_classes=['pill'])
        stop.connect('clicked',
                     lambda _b: self.service.cancel(self.media.uuid))
        content.append(stop)
        page.set_child(content)
        return page

    def _show(self) -> None:
        job = self.service.jobs.get(self.media.uuid)
        said = self.app.db.transcript(self.media.uuid)
        foreign = said is not None and bool(said.language) and \
            said.language != self.reader
        self.versions.set_visible(foreign and job is None)
        translated = foreign and \
            self.versions.get_active_name() == 'translated'
        has_text = said is not None and job is None
        if job is not None:
            self.working.set_title(
                _('Translating…') if job.translating
                else _('Recognising the speakers…')
                if job.finding_speakers else _('Transcribing…'))
            self.bar.set_fraction(job.fraction)
            self.bar.set_text(_('Waiting') if job.fraction == 0 else None)
            self.stack.set_visible_child_name('working')
        elif said is not None and translated:
            version = said.translated()
            if version is not None and version[0] == self.reader:
                self._shown_from = said.language
                self._fill([(a, b, text) for (a, b, _o), text
                            in zip(said.parts(), version[1])])
                self.stack.set_visible_child_name('text')
            else:
                missing = self.service.translation_ready()
                self.translate_status.set_description(missing or _(
                    'The transcript is translated on this computer: '
                    'nothing is sent anywhere.'))
                self.translate_button.set_sensitive(not missing)
                self.stack.set_visible_child_name('translate')
                has_text = False
        elif said is not None:
            self._shown_from = ''
            self._fill(said.parts())
            self.stack.set_visible_child_name('text')
        else:
            self._show_start()
        self.copy_button.set_visible(has_text)
        self.srt_button.set_visible(has_text)
        self.speakers_button.set_visible(has_text)
        self.again_button.set_visible(has_text)
        self.search.set_visible(has_text)

    def _show_start(self) -> None:
        missing = self.service.ready()
        if self.path is None or not self.path.is_file():
            missing = _('The recording is not on this computer: link it '
                        'first (Link media… on the banner of Media).')
        self.start_button.set_sensitive(not missing)
        if missing:
            self.status.set_description(missing)
        self.stack.set_visible_child_name('start')

    def _start(self) -> None:
        language = LANGUAGES[self.language_row.get_selected()]
        self.service.start(self.media, self.path, language)
        self._show()

    def _on_progress(self, _service, uuid: str, fraction: float) -> None:
        if uuid == self.media.uuid:
            self.bar.set_fraction(fraction)
            self.bar.set_text(None if fraction else _('Waiting'))
            self.stack.set_visible_child_name('working')

    def _on_finished(self, _service, uuid: str, error: str) -> None:
        if uuid != self.media.uuid:
            return
        if error:
            self.toasts.add_toast(Adw.Toast(title=error, timeout=0))
        self._show()

    # -- the text ---------------------------------------------------------

    def _fill(self, parts: list[tuple[int, int, str]]) -> None:
        self.list.remove_all()
        self._rows = []
        said = self.app.db.transcript(self.media.uuid)
        labels = said.speaker_labels() if said is not None else None
        for index, (start, end, text) in enumerate(parts):
            row = Gtk.ListBoxRow()
            line = Gtk.Box(spacing=12, margin_start=12, margin_end=6,
                           margin_top=6, margin_bottom=6)
            line.append(Gtk.Label(label=timestamp(start), yalign=0,
                                  width_chars=7, xalign=1,
                                  css_classes=['dim-label', 'numeric',
                                               'caption']))
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=2, hexpand=True)
            if labels is not None and labels[index] >= 0 and \
                    (index == 0 or labels[index - 1] != labels[index]):
                words.append(self._speaker_chip(said, labels[index]))
            words.append(Gtk.Label(label=text, xalign=0, hexpand=True,
                                   wrap=True, selectable=False,
                                   wrap_mode=Pango.WrapMode.WORD_CHAR))
            line.append(words)
            quote = Gtk.Button(icon_name='carnet-quote-symbolic',
                               valign=Gtk.Align.START,
                               tooltip_text=_('Quote in the notes'),
                               css_classes=['flat'])
            quote.connect('clicked', lambda _b, s=start, t=text, i=index:
                          self._quote(s, t, i))
            line.append(quote)
            edit = Gtk.Button(icon_name='list-add-symbolic',
                              valign=Gtk.Align.START,
                              tooltip_text=_('Add to the paper edit'),
                              css_classes=['flat'])
            edit.connect('clicked',
                         lambda _b, s=start, e=end, t=text, i=index:
                         self._add_to_edit(s, e, t, i))
            line.append(edit)
            row.set_child(line)
            self.list.append(row)
            self._rows.append((row, start, end, text))
        self._filter()

    def _filter(self) -> None:
        words = fold(self.search.get_text()).split()
        for row, _start, _end, text in self._rows:
            folded = fold(text)
            row.set_visible(all(word in folded for word in words))

    def _on_row(self, _list, row: Gtk.ListBoxRow) -> None:
        for candidate, start, _end, _text in self._rows:
            if candidate is row and self.stream is not None:
                self.stream.seek(start * 1000)
                self.stream.play()
                return

    def show_at(self, ms: int) -> None:
        """The sentence said at `ms`, selected and in view."""
        for row, start, end, _text in getattr(self, '_rows', []):
            if start <= ms < end or start >= ms:
                self.list.select_row(row)
                GLib.idle_add(lambda r=row: (r.grab_focus(), False)[1])
                return

    def _on_time(self, stream, _param) -> None:
        ms = stream.get_timestamp() // 1000
        for row, start, end, _text in self._rows:
            if start <= ms < end:
                if row is not self._current:
                    self._current = row
                    self.list.select_row(row)
                return

    def _on_key(self, _controller, keyval, _code, state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        if keyval == Gdk.KEY_space and not self.search.has_focus() and \
                self.stream is not None:
            self.stream.set_playing(not self.stream.get_playing())
            return True
        return False

    # -- quotes -----------------------------------------------------------

    def _who(self, index: int = -1) -> str:
        """Who says a sentence: its speaker if recognised, else the
        people of the media."""
        said = self.app.db.transcript(self.media.uuid)
        speaker = said.speaker_of(index) if said is not None else ''
        if speaker:
            return speaker
        names = self.page.people_names()
        people = [names[p] for p in self.media.people if p in names]
        return ', '.join(people) or Path(self.media.rel_path).name

    # -- speakers ---------------------------------------------------------

    def _find_speakers(self) -> None:
        said = self.app.db.transcript(self.media.uuid)
        missing = self.service.speakers_ready()
        if not missing and (self.path is None or not self.path.is_file()):
            missing = _('The recording is not on this computer: link it '
                        'first (Link media… on the banner of Media).')
        if missing or said is None:
            self.toasts.add_toast(Adw.Toast(title=missing, timeout=0))
            return
        self.service.find_speakers(self.media, self.path, said)
        self._show()

    def _speaker_chip(self, said, label: int) -> Gtk.MenuButton:
        """The name of who speaks; a click gives them a name."""
        name = said.speaker_names().get(label) or \
            _('Speaker %d') % (label + 1)
        chip = Gtk.MenuButton(label=name, halign=Gtk.Align.START,
                              css_classes=['flat', 'speaker-chip',
                                           f'speaker-{label % 6}'])
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=6, margin_bottom=6, margin_start=6,
                      margin_end=6)
        popover = Gtk.Popover(child=box)
        for person in sorted(self.page.people_names().values()):
            button = Gtk.Button(label=person, css_classes=['flat'])
            button.connect('clicked', lambda _b, n=person: (
                popover.popdown(), self._name_speaker(label, n)))
            box.append(button)
        entry = Gtk.Entry(placeholder_text=_('Another name'))
        entry.connect('activate', lambda e: (
            popover.popdown(), self._name_speaker(label, e.get_text())))
        box.append(entry)
        chip.set_popover(popover)
        return chip

    def _name_speaker(self, label: int, name: str) -> None:
        said = self.app.db.transcript(self.media.uuid)
        if said is None:
            return
        names = said.speaker_names()
        names[label] = name.strip()
        said.set_speakers(said.speaker_labels(), names)
        self.app.db.save_transcript(said)
        self._show()

    def _quote(self, start: int, text: str, index: int = -1) -> None:
        """Add the sentence to the note of quotes of this recording."""
        db = self.app.db
        day = self.media.captured_at[:10] or None
        title, english = roles.quotes_titles(Path(self.media.rel_path).name)
        role = roles.quotes_role(self.media.uuid)
        note = roles.note_of(db, self.media.project_id, day, role,
                             (title, english))
        quote = quote_markdown(text, self._who(index), start,
                               self._shown_from)
        if note is None:
            note = Note(None, self.media.project_id, day, title, quote,
                        body_format=MARKDOWN, role=role)
        elif note.body_format == MARKDOWN:
            note.body = f'{note.body.rstrip()}\n\n{quote}'
        else:
            note.body = f'{note.body.rstrip()}\n\n{text.strip()}'
        db.save_note(note)
        window = self.page.window
        if window.project.id == self.media.project_id:
            window.notes.refresh()
        self.toasts.add_toast(Adw.Toast(title=_('Quoted in the notes')))

    def _add_to_edit(self, start: int, end: int, text: str,
                     index: int = -1) -> None:
        """The sentence, at the end of the current paper edit."""
        from .paper_edit_window import add_sentence
        project = self.page.project
        if project.id != self.media.project_id:
            return
        said = self.app.db.transcript(self.media.uuid)
        who = said.speaker_of(index) if said is not None else ''
        sequence = add_sentence(self.app.db, project, self.media, start,
                                end, text, who)
        self.page.paper_edit_changed()
        toast = Adw.Toast(title=_('Added to “%(title)s” (%(count)d)') % {
            'title': sequence.title, 'count': len(sequence.parts())},
            button_label=_('Show'))
        toast.connect('button-clicked',
                      lambda _t: self.page.open_paper_edit())
        self.toasts.add_toast(toast)

    def _copy_all(self) -> None:
        lines = [f'[{timestamp(start)}] {text}'
                 for _row, start, _end, text in self._rows]
        self.get_clipboard().set('\n'.join(lines))
        self.toasts.add_toast(Adw.Toast(title=_('Transcript copied')))

    def _export_srt(self) -> None:
        """The version shown (original or translated) as subtitles,
        named so that players find them beside the video."""
        said = self.app.db.transcript(self.media.uuid)
        language = self.reader if self._shown_from else \
            (said.language if said is not None else '')
        parts = [(start, end, text) for _row, start, end, text
                 in self._rows]
        dialog = Gtk.FileDialog(
            title=_('Export subtitles'),
            initial_name=subtitles.file_name(self.media.rel_path,
                                             language))
        if self.path is not None and self.path.parent.is_dir():
            dialog.set_initial_folder(
                Gio.File.new_for_path(str(self.path.parent)))

        def chosen(source, result) -> None:
            try:
                target = Path(source.save_finish(result).get_path())
            except GLib.Error:
                return
            try:
                target.write_text(subtitles.srt(parts), encoding='utf-8')
            except OSError as error:
                self.toasts.add_toast(Adw.Toast(
                    title=_('The subtitles could not be written: %s')
                    % error.strerror))
                return
            self.toasts.add_toast(Adw.Toast(
                title=_('Subtitles saved as %s') % target.name))
        dialog.save(self, None, chosen)

    def _on_close(self, _window) -> bool:
        for handler in self._handlers:
            self.service.disconnect(handler)
        if self.stream is not None:
            self.stream.pause()
        return False


def open_transcript(page, item) -> None:
    """Show the transcript window of a media item of the Media tab."""
    TranscriptWindow(page, item.media, item.path).present()
