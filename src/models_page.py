# models_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Preferences › AI models: one row for each thing the models do.

A use (« Faces ») may need several files: they are downloaded, stopped
and removed together. The downloads belong to the transcription service:
they go on when the window is closed.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from . import (cohere, faces, gemma, geonames, locator_map, meaning,
               photo_notes, precull, speakers, transcription, translation)
from .transcript_window import language_name
from .transcription_service import Data

GEONAMES = Data(geonames.NAME, 'GeoNames', geonames.SIZE, geonames.download)
MAPS = Data(locator_map.FOLDER, 'Natural Earth', locator_map.SIZE,
            locator_map.download)


@dataclass
class Use:
    """What a row of the page is about."""

    title: str
    models: str                             # their names
    parts: Callable[[Path], list]           # every file it needs
    missing: Callable[[Path], list]         # those not there
    remove: Callable[[Path], None]
    # The package to install ('' when it is there, or none is needed).
    package: Callable[[], str] = lambda: ''
    removable: Callable[[Path], bool] = lambda _folder: True


def _unlink(folder: Path, *models) -> None:
    for model in models:
        (Path(folder) / model.name).unlink(missing_ok=True)


def _whispers(folder: Path) -> list:
    return transcription.installed_models(folder)[-1:] \
        or [transcription.MODELS[-1]]


def _missing_whispers(folder: Path) -> list:
    return [] if transcription.installed_models(folder) \
        else [transcription.MODELS[-1]]


def _gemma_parts(_folder: Path) -> list:
    return [*gemma.PARTS, *([photo_notes.DETECTOR]
                            if photo_notes.available() else [])]


def _missing_gemma(folder: Path) -> list:
    return gemma.missing(folder) + (
        photo_notes.missing(folder) if photo_notes.available() else [])


def _remove_gemma(folder: Path) -> None:
    gemma.remove(folder)
    _unlink(folder, photo_notes.DETECTOR)


def _remove_speakers(folder: Path) -> None:
    shutil.rmtree(Path(folder) / speakers.FOLDER, ignore_errors=True)
    _unlink(folder, speakers.EMBEDDING)


def _missing_places(folder: Path) -> list:
    return ([] if geonames.available(folder) else [GEONAMES]) + (
        [] if locator_map.available(folder) else [MAPS])


def _remove_places(folder: Path) -> None:
    _unlink(folder, GEONAMES)
    shutil.rmtree(locator_map.folder_of(folder), ignore_errors=True)


def _llama() -> str:
    return '' if gemma.program() else 'llama.cpp-tools'


def uses() -> list[Use]:
    """The rows of the page, on this computer."""
    whisper = Use(
        _('Transcription, other languages') if cohere.available()
        else _('Transcription'),
        _('Whisper · %d languages') % transcription.LANGUAGE_COUNT,
        _whispers, _missing_whispers,
        lambda folder: _unlink(folder, *transcription.MODELS),
        lambda: '' if transcription.program() else 'whisper.cpp-tools')
    return [
        *([Use(_('Transcription'),
               _('Cohere Nano · %d languages · faster') % len(cohere.LANGUAGES),
               lambda _folder: cohere.parts(), cohere.missing,
               cohere.remove)] if cohere.available() else []),
        whisper,
        Use(_('Translation, captions and notes'), 'Gemma 4', _gemma_parts,
            _missing_gemma, _remove_gemma, _llama),
        Use(_('Who speaks'), 'sherpa-onnx', lambda _folder: speakers.parts(),
            speakers.missing, _remove_speakers,
            # One installed with the system is not Carnet's to remove.
            removable=lambda folder: str(speakers.program(folder)).startswith(
                str(folder))),
        Use(_('Search by meaning'), 'EmbeddingGemma',
            lambda _folder: [meaning.MODEL],
            lambda folder: [] if transcription.model_path(
                folder, meaning.MODEL.name, meaning.MODEL.magic)
            else [meaning.MODEL],
            lambda folder: _unlink(folder, meaning.MODEL), _llama),
        Use(_('Faces'), 'YuNet, SFace, OCEC',
            lambda _folder: [*faces.parts(), precull.EYES], precull.missing,
            lambda folder: _unlink(folder, *faces.parts(), precull.EYES),
            lambda: '' if faces.available() else 'python3-opencv'),
        Use(_('Places and maps'), 'GeoNames, Natural Earth',
            lambda _folder: [GEONAMES, MAPS], _missing_places,
            _remove_places)]


class UseRow(Adw.ActionRow):
    """A use: there, being downloaded, or to download."""

    __gtype_name__ = 'CarnetModelUseRow'

    def __init__(self, page: ModelsPage, use: Use):
        super().__init__(title=use.title, use_markup=False)
        self.page, self.use = page, use
        self.bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=120)
        self.stop = Gtk.Button(icon_name='process-stop-symbolic',
                               valign=Gtk.Align.CENTER, css_classes=['flat'],
                               tooltip_text=_('Stop'))
        self.stop.connect('clicked', lambda _b: self._on_stop())
        self.download = Gtk.Button(valign=Gtk.Align.CENTER,
                                   tooltip_text=_('Download'))
        self.download.connect('clicked', lambda _b: self.start())
        self.here = Gtk.Image(icon_name='object-select-symbolic',
                              css_classes=['success'],
                              tooltip_text=_('Downloaded'))
        self.trash = Gtk.Button(icon_name='user-trash-symbolic',
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'],
                                tooltip_text=_('Remove'))
        self.trash.connect('clicked', lambda _b: self._on_remove())
        for widget in (self.bar, self.stop, self.download, self.here,
                       self.trash):
            self.add_suffix(widget)
        self.show_state()

    @property
    def service(self):
        return self.page.app.transcriber

    def going(self) -> list:
        return [m for m in self.use.parts(self.service.models_folder)
                if m.name in self.service.downloads]

    def lacking(self) -> list:
        """What is left to ask for."""
        return [m for m in self.use.missing(self.service.models_folder)
                if m.name not in self.service.downloads]

    def show_state(self) -> None:
        folder = self.service.models_folder
        missing, going = self.use.missing(folder), self.going()
        package = self.use.package()
        self.set_subtitle(_('Install the package %s') % package if package
                          else self.use.models)
        self.bar.set_visible(bool(going))
        self.stop.set_visible(bool(going))
        self.download.set_visible(bool(missing and not going))
        self.here.set_visible(not missing and not going and not package)
        self.trash.set_visible(not missing and not going
                               and self.use.removable(folder))
        if going:
            parts = self.use.parts(folder)
            size = sum(m.size for m in parts)
            done = size - sum(m.size for m in missing) + sum(
                self.service.downloads[m.name][0] * m.size for m in going)
            self.bar.set_fraction(max(0.0, min(1.0, done / size)))
        self.download.set_label(GLib.format_size(
            sum(m.size for m in missing)))

    def start(self) -> None:
        for model in self.lacking():
            self.service.download(model)
        self.page.show_state()

    def _on_stop(self) -> None:
        for model in self.going():
            self.service.stop_download(model.name)

    def _on_remove(self) -> None:
        dialog = Adw.AlertDialog(
            heading=_('Remove %s?') % self.use.models.split(' · ')[0],
            body=self.use.title)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('remove', _('Remove'))
        dialog.set_response_appearance('remove',
                                       Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.connect('response::remove', lambda *_a: self.remove())
        dialog.present(self)

    def remove(self) -> None:
        self.use.remove(self.service.models_folder)
        self.page.show_state()


class ModelsPage(Adw.PreferencesPage):
    __gtype_name__ = 'CarnetModelsPage'

    def __init__(self, app):
        super().__init__(title=_('AI models'),
                         icon_name='applications-science-symbolic')
        self.app = app
        self.db = app.db
        self.rows: list[UseRow] = []
        self.add(self._models_group())
        if faces.available():
            self.add(self._background_group())
        self.add(self._languages_group())
        self.show_state()

    def _models_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Models'))
        # Everything at once: before leaving for the field, on a good
        # connection.
        self.all_button = Gtk.Button(valign=Gtk.Align.CENTER,
                                     css_classes=['suggested-action'])
        self.all_button.connect('clicked', lambda _b: self._download_all())
        self.folder_button = Gtk.Button(icon_name='folder-open-symbolic',
                                        valign=Gtk.Align.CENTER,
                                        css_classes=['flat'])
        self.folder_button.update_property(
            [Gtk.AccessibleProperty.LABEL], [_('Folder of the models')])
        self.folder_button.connect('clicked', lambda _b: self._on_folder())
        box = Gtk.Box(spacing=6)
        box.append(self.all_button)
        box.append(self.folder_button)
        group.set_header_suffix(box)
        self.rows = [UseRow(self, use) for use in uses()]
        for row in self.rows:
            group.add(row)
        return group

    def _background_group(self) -> Adw.PreferencesGroup:
        """What Carnet does by itself."""
        group = Adw.PreferencesGroup(title=_('In the background'))
        switches = [('faces', _('Find the faces in the photos'))]
        if photo_notes.available():
            switches.append(('photo_notes',
                             _('Read the names in photographed notes')))
        for key, title in switches:
            row = Adw.SwitchRow(
                title=title, active=self.db.get_setting(key, '1') == '1')
            row.connect('notify::active', lambda r, _p, key=key: (
                self.db.set_setting(key, '1' if r.get_active() else '0')))
            group.add(row)
        return group

    def _languages_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=_('Languages'))
        service = self.app.transcriber
        for title, key, codes, current in (
                (_('Interviews'), 'transcription_language',
                 list(transcription.LANGUAGES), service.language),
                (_('Translate into'), 'translation_target',
                 sorted(translation.NAMES,
                        key=lambda c: language_name(c).casefold()),
                 service.reader_language)):
            row = Adw.ComboRow(title=title, model=Gtk.StringList.new(
                [language_name(c) for c in codes]))
            if current in codes:
                row.set_selected(codes.index(current))
            row.connect('notify::selected',
                        lambda r, _p, key=key, codes=codes: (
                            self.db.set_setting(key,
                                                codes[r.get_selected()])))
            group.add(row)
        return group

    def show_state(self) -> None:
        for row in self.rows:
            row.show_state()
        size = sum(m.size for m in self._lacking())
        self.all_button.set_visible(size > 0)
        self.all_button.set_label(_('Download all (%s)')
                                  % GLib.format_size(size))
        self.folder_button.set_tooltip_text(
            _('Folder of the models') + '\n'
            + str(self.app.transcriber.models_folder))

    def _lacking(self) -> list:
        """Without what this computer has no program for."""
        return [m for row in self.rows if not row.use.package()
                for m in row.lacking()]

    def _download_all(self) -> None:
        for model in self._lacking():
            self.app.transcriber.download(model)
        self.show_state()

    def _on_folder(self) -> None:
        dialog = Gtk.FileDialog(title=_('Folder of the models'))
        current = self.app.transcriber.models_folder
        if current.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(current)))

        def chosen(source, result) -> None:
            try:
                folder = source.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            self.db.set_setting('models_folder', folder)
            self.show_state()

        dialog.select_folder(self.get_root(), None, chosen)
