# resolve_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Send the rushes to DaVinci Resolve (see `resolve_rushes`)."""

from __future__ import annotations

import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from . import resolve_rushes, subtitles
from .db import AUDIO, PHOTO, REJECTED, VIDEO
from .media import category_label
from .textutils import fold


def sent_message(done: dict) -> str:
    """What became of the clips, in a line."""
    said = [ngettext('%d clip sent to DaVinci Resolve',
                     '%d clips sent to DaVinci Resolve',
                     done['count']) % done['count']]
    if done['missing']:
        said.append(ngettext('%d file not imported',
                             '%d files not imported',
                             done['missing']) % done['missing'])
    if done['refused']:
        said.append(_('not taken: %s') % ', '.join(done['refused']))
    return ' · '.join(said)


class ResolveDialog(Adw.Dialog):
    """What goes to Resolve, then send."""

    def __init__(self, window):
        super().__init__(title=_('Send to DaVinci Resolve'),
                         content_width=480)
        self.window = window
        db = window.db
        group = Adw.PreferencesGroup(
            description=_('A bin a day in the open project of DaVinci '
                          'Resolve, each clip with its caption, tags, '
                          'people and place.'))
        self.markers = Adw.SwitchRow(
            title=_('Transcripts as markers'),
            subtitle=_('A marker a sentence, named after who speaks'),
            active=db.get_setting('resolve_markers', '1') == '1')
        self.subtitles = Adw.SwitchRow(
            title=_('Subtitles'), subtitle=_('Those of the interviews, in '
                                             'a bin of their own'),
            active=db.get_setting('resolve_subtitles', '1') == '1')
        self.photos = Adw.SwitchRow(
            title=_('Photos kept'),
            subtitle=_('Besides the videos and sounds'),
            active=db.get_setting('resolve_photos', '0') == '1')
        for row in (self.markers, self.subtitles, self.photos):
            group.add(row)
        send = Gtk.Button(label=_('Send'), halign=Gtk.Align.CENTER,
                          css_classes=['suggested-action', 'pill'])
        send.connect('clicked', lambda _b: self._send())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_top=12, margin_bottom=18, margin_start=18,
                      margin_end=18)
        box.append(group)
        box.append(send)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)

    def _send(self) -> None:
        window, db = self.window, self.window.db
        project = window.project
        for key, row in (('resolve_markers', self.markers),
                         ('resolve_subtitles', self.subtitles),
                         ('resolve_photos', self.photos)):
            db.set_setting(key, '1' if row.get_active() else '0')
        data = self._plan(self.markers.get_active(),
                          self.subtitles.get_active(),
                          self.photos.get_active())
        self.close()
        count = sum(len(b['clips']) for b in data['bins'])
        if not count:
            window.toast(_('No video, sound or photo to send'))
            return
        task = window.get_application().activity.add(
            _('Sending %s to DaVinci Resolve') % project.title)

        def work() -> None:
            done, error, script = {}, '', None
            try:
                resolve = resolve_rushes.connect()
                done = resolve_rushes.apply_plan(resolve, data,
                                                 lambda _line: None)
            except resolve_rushes.ResolveError as failure:
                error = str(failure)
                script = resolve_rushes.write_script(data)
            except Exception as failure:  # noqa: BLE001 - Resolve's own
                error = str(failure)
            GLib.idle_add(finished, done, error, script)

        def finished(done: dict, error: str, script) -> bool:
            task.finish()
            if script is not None:
                self._explain(error)
            elif error:
                window.toast(_('DaVinci Resolve said: %s') % error)
            else:
                window.toast(sent_message(done))
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _plan(self, markers: bool, with_subtitles: bool,
              photos: bool) -> dict:
        window, db = self.window, self.window.db
        project = window.project
        # Who asked for anonymity is not named (as in `resolve`), nor in
        # the markers of what they say.
        hidden = db.anonymous_people()
        names = {r['id']: r['name'] for r in db.project_people(project.id)
                 if r['id'] not in hidden}
        secret = {fold(r['name']) for r in db.list_people()
                  if r['id'] in hidden}

        def speakers(transcript):
            def who(index: int) -> str:
                name = transcript.speaker_of(index)
                return _('Anonymous') if fold(name) in secret else name
            return who

        stars = db.get_setting(f'deliver_stars:{project.uuid}', '3')
        kept_from = int(stars) if stars.isdigit() and int(stars) > 0 else 3
        transcripts = {t.media_uuid: t for t in db.transcripts(project.id)}
        folder = db.path.parent / 'resolve' / project.uuid \
            if db.path is not None else Path.home()
        items, srts = [], []
        for entry in window.media._items:
            media = entry.media
            if entry.path is None or not entry.available:
                continue
            if media.kind == PHOTO and not (
                    photos and media.rating >= kept_from):
                continue
            if media.kind not in (PHOTO, VIDEO, AUDIO) or \
                    media.rating == REJECTED:
                continue
            said = transcripts.get(media.uuid)
            parts = said.parts() if said is not None else []
            items.append(resolve_rushes.clip(
                media, entry.path,
                [names[p] for p in media.people if p in names],
                parts if markers else (),
                speakers(said) if said is not None else (lambda _i: ''),
                category_label(media.category) if media.category else '',
                media.rating >= kept_from,
                any(p in hidden for p in media.people)))
            if with_subtitles and parts:
                folder.mkdir(parents=True, exist_ok=True)
                target = folder / subtitles.file_name(
                    Path(media.rel_path).name, said.language or 'und')
                target.write_text(subtitles.srt(parts), encoding='utf-8')
                srts.append(str(target))
        return resolve_rushes.plan(project, items, srts)

    def _explain(self, why: str) -> None:
        dialog = Adw.AlertDialog(
            heading=_('Open DaVinci Resolve'),
            body=_('Carnet could not reach it (%s). In DaVinci Resolve, '
                   'open the project, then Workspace › Scripts › Carnet '
                   'rushes: the bins come in. With Resolve Studio, '
                   'Preferences › System › General › External scripting '
                   'using Local lets Carnet send them itself.') % why)
        dialog.add_response('ok', _('OK'))
        dialog.present(self.window)
