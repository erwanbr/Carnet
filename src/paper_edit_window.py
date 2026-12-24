# paper_edit_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The paper edit window: sentences of the interviews put in the order of
the story (added from the transcript windows), listened to, then sent to
DaVinci Resolve or Premiere (see `paper_edit`), with what Carnet knows of
all the videos and sounds (see `resolve`)."""

from __future__ import annotations

import threading
from fractions import Fraction
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from . import paper_edit, resolve, subtitles
from .db import AUDIO, VIDEO, Clip, Sequence
from .widgets import clear_box

RATE_LABELS = ('23.976', '24', '25', '29.97', '30', '50', '59.94')


def current_sequence(db, project, create: bool = True) -> Sequence | None:
    """The paper edit sentences are added to (the last one used)."""
    key = f'paper_edit:{project.uuid}'
    sequences = db.sequences(project.id)
    chosen = db.get_setting(key)
    found = next((s for s in sequences if s.uuid == chosen), None) \
        or (sequences[0] if sequences else None)
    if found is None and create:
        found = db.save_sequence(Sequence(None, project.id,
                                          _('Paper edit')))
    if found is not None:
        db.set_setting(key, found.uuid)
    return found


def add_sentence(db, project, media, start: int, end: int,
                 text: str, who: str = '') -> Sequence:
    sequence = current_sequence(db, project)
    sequence.set_parts(paper_edit.add(sequence.parts(),
                                      Clip(media.uuid, start, end, text,
                                           who)))
    db.save_sequence(sequence)
    return sequence


class PaperEditWindow(Adw.Window):
    """One project's paper edits."""

    def __init__(self, page):
        super().__init__(application=page.window.get_application(),
                         transient_for=page.window, modal=False,
                         default_width=760, default_height=760,
                         title=_('Paper edit'))
        self.page = page
        self.db = page.db
        self.project = page.project
        self.stream: Gtk.MediaFile | None = None
        self._stop_at = 0
        self.toasts = Adw.ToastOverlay()

        header = Adw.HeaderBar()
        self.chooser = Gtk.DropDown(model=Gtk.StringList(),
                                    tooltip_text=_('Paper edit'))
        self.chooser.connect('notify::selected', lambda *_a: self._chosen())
        header.pack_start(self.chooser)
        new = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('New paper edit'))
        new.connect('clicked', lambda _b: self._new())
        header.pack_start(new)
        menu = Gio.Menu()
        edit, media = Gio.Menu(), Gio.Menu()
        for label, action in ((_('Timeline (XML, Resolve and Premiere)…'),
                               'xml'),
                              (_('Subtitles of the timeline (SRT)…'), 'srt'),
                              (_('EDL…'), 'edl'),
                              (_('Script (text)…'), 'script')):
            edit.append(label, f'paper.{action}')
        media.append(_('Metadata for DaVinci Resolve (CSV)…'),
                     'paper.metadata')
        menu.append_section(_('This paper edit'), edit)
        menu.append_section(_('All the videos and sounds'), media)
        export = Gtk.MenuButton(label=_('Export'), menu_model=menu,
                                css_classes=['suggested-action'])
        header.pack_end(export)
        actions = Gio.SimpleActionGroup()
        self._edit_actions = []
        for name in ('xml', 'srt', 'edl', 'script'):
            action = Gio.SimpleAction(name=name)
            action.connect('activate', lambda _a, _p, n=name: self._export(n))
            actions.add_action(action)
            self._edit_actions.append(action)
        action = Gio.SimpleAction(name='metadata')
        action.connect('activate', lambda _a, _p: self._export_metadata())
        actions.add_action(action)
        self.insert_action_group('paper', actions)

        self.title_row = Adw.EntryRow(title=_('Title'),
                                      show_apply_button=True)
        self.title_row.connect('apply', lambda _r: self._rename())
        self.rate_row = Adw.ComboRow(
            title=_('Frame rate of the sequence'),
            model=Gtk.StringList.new(list(RATE_LABELS)))
        self.rate_row.set_selected(2)
        self.rate_row.connect('notify::selected',
                              lambda *_a: self._rate_chosen())
        self.total = Adw.ActionRow(title=_('Duration'),
                                   css_classes=['property'])
        delete = Gtk.Button(icon_name='user-trash-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Delete this paper edit'))
        delete.connect('clicked', lambda _b: self._delete())
        self.total.add_suffix(delete)
        settings = Adw.PreferencesGroup()
        for row in (self.title_row, self.rate_row, self.total):
            settings.add(row)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'])
        self.empty = Adw.StatusPage(
            icon_name='carnet-quote-symbolic', title=_('No sentence yet'),
            description=_('In the transcript of an interview, add the '
                          'sentences you want with +: they come here, in '
                          'order. A sentence that follows the last one '
                          'lengthens it.'))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_top=18, margin_bottom=24, margin_start=18,
                      margin_end=18)
        box.append(settings)
        box.append(self.list)
        box.append(self.empty)
        view = Adw.ToolbarView(content=Gtk.ScrolledWindow(
            child=Adw.Clamp(child=box, maximum_size=900),
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        view.add_top_bar(header)
        self.toasts.set_child(view)
        self.set_content(self.toasts)
        self.connect('close-request', lambda _w: self._stop() or False)
        self._sequence = current_sequence(self.db, self.project)
        self._fill_chooser()

    # -- which paper edit -------------------------------------------------

    def _fill_chooser(self) -> None:
        self._sequences = self.db.sequences(self.project.id)
        if not self._sequences:
            self._sequences = [current_sequence(self.db, self.project)]
        self._filling = True
        self.chooser.set_model(Gtk.StringList.new(
            [s.title or _('Paper edit') for s in self._sequences]))
        index = next((i for i, s in enumerate(self._sequences)
                      if s.uuid == self._sequence.uuid), 0)
        self.chooser.set_selected(index)
        self._filling = False
        self._chosen()

    def _chosen(self) -> None:
        if getattr(self, '_filling', False):
            return
        index = self.chooser.get_selected()
        if not 0 <= index < len(self._sequences):
            return
        self._sequence = self._sequences[index]
        self.db.set_setting(f'paper_edit:{self.project.uuid}',
                            self._sequence.uuid)
        self.title_row.set_text(self._sequence.title)
        self.refresh()
        self._show_rate()

    def _new(self) -> None:
        self._sequence = self.db.save_sequence(Sequence(
            None, self.project.id, _('Paper edit %d')
            % (len(self._sequences) + 1)))
        self._fill_chooser()

    def _rename(self) -> None:
        self._sequence.title = self.title_row.get_text().strip()
        self.db.save_sequence(self._sequence)
        self._fill_chooser()

    def _delete(self) -> None:
        self.db.delete_sequence(self._sequence.id)
        self._sequence = current_sequence(self.db, self.project)
        self._fill_chooser()

    # -- its frame rate ---------------------------------------------------

    def _rate_key(self) -> str:
        return f'paper_edit_rate:{self._sequence.uuid}'

    def _select_rate(self, index: int) -> None:
        self._filling = True
        self.rate_row.set_selected(index)
        self._filling = False

    def _rate_chosen(self) -> None:
        if not getattr(self, '_filling', False):
            self.db.set_setting(self._rate_key(),
                                RATE_LABELS[self.rate_row.get_selected()])

    def _show_rate(self) -> None:
        """The rate chosen for this paper edit, else that of its videos
        (of the reportage when it has none)."""
        kept = self.db.get_setting(self._rate_key())
        if kept in RATE_LABELS:
            self._select_rate(RATE_LABELS.index(kept))
            return
        self._select_rate(2)
        items = self._media()
        used = dict.fromkeys(clip.media for clip in self._sequence.parts())
        videos = [items[u].path for u in used if u in items
                  and items[u].media.kind == VIDEO and items[u].path] \
            or [item.path for item in items.values()
                if item.media.kind == VIDEO and item.path]
        uuid = self._sequence.uuid

        def work() -> None:
            rate = paper_edit.usual_rate(paper_edit.probe(path, True)
                                         for path in videos[:12])
            if rate is not None:
                GLib.idle_add(self._rate_found, uuid, rate)
        if videos:
            threading.Thread(target=work, daemon=True).start()

    def _rate_found(self, uuid: str, rate: Fraction) -> bool:
        if uuid == self._sequence.uuid and \
                not self.db.get_setting(self._rate_key()):
            self._select_rate(paper_edit.RATES.index(rate))
        return GLib.SOURCE_REMOVE

    # -- the sentences ----------------------------------------------------

    def _media(self) -> dict:
        return {item.media.uuid: item for item in self.page._items}

    def refresh(self) -> None:
        self._sequence = next((s for s in self.db.sequences(self.project.id)
                               if s.uuid == self._sequence.uuid),
                              self._sequence)
        clips = self._sequence.parts()
        items = self._media()
        names = self.page.people_names()
        clear_box(self.list)
        at = 0
        for index, clip in enumerate(clips):
            item = items.get(clip.media)
            name = Path(item.media.rel_path).name if item else '?'
            who = clip.who or (', '.join(names[p] for p in item.media.people
                                         if p in names) if item else '')
            row = Adw.ActionRow(
                title=f'« {" ".join(clip.text.split())} »',
                subtitle=f'{index + 1:02d} · {_clock(at)} · '
                + (f'{who} · ' if who else '')
                + f'{name} {_clock(clip.start)}–{_clock(clip.end)}',
                use_markup=False, title_lines=4)
            play = Gtk.Button(icon_name='media-playback-start-symbolic',
                              valign=Gtk.Align.CENTER, css_classes=['flat'],
                              tooltip_text=_('Listen'),
                              sensitive=item is not None and
                              item.path is not None)
            play.connect('clicked', lambda _b, c=clip, i=item:
                         self._play(i, c))
            row.add_prefix(play)
            for icon, tip, move in (('go-up-symbolic', _('Earlier'), -1),
                                    ('go-down-symbolic', _('Later'), 1)):
                button = Gtk.Button(icon_name=icon, valign=Gtk.Align.CENTER,
                                    css_classes=['flat'], tooltip_text=tip,
                                    sensitive=0 <= index + move < len(clips))
                button.connect('clicked', lambda _b, i=index, m=move:
                               self._move(i, m))
                row.add_suffix(button)
            remove = Gtk.Button(icon_name='list-remove-symbolic',
                                valign=Gtk.Align.CENTER, css_classes=['flat'],
                                tooltip_text=_('Remove'))
            remove.connect('clicked', lambda _b, i=index: self._remove(i))
            row.add_suffix(remove)
            self.list.append(row)
            at += clip.end - clip.start
        self.list.set_visible(bool(clips))
        self.empty.set_visible(not clips)
        for action in self._edit_actions:
            action.set_enabled(bool(clips))
        self.total.set_subtitle(ngettext(
            '%(count)d sentence · %(time)s', '%(count)d sentences · %(time)s',
            len(clips)) % {'count': len(clips), 'time': _clock(at)})

    def _save_clips(self, clips: list[Clip]) -> None:
        self._sequence.set_parts(clips)
        self.db.save_sequence(self._sequence)
        self.refresh()

    def _move(self, index: int, move: int) -> None:
        clips = self._sequence.parts()
        clips[index], clips[index + move] = clips[index + move], clips[index]
        self._save_clips(clips)

    def _remove(self, index: int) -> None:
        clips = self._sequence.parts()
        del clips[index]
        self._save_clips(clips)

    # -- listening --------------------------------------------------------

    def _play(self, item, clip: Clip) -> None:
        self._stop()
        if item is None or item.path is None:
            return
        self.stream = Gtk.MediaFile.new_for_filename(str(item.path))
        self._stop_at = clip.end * 1000
        self.stream.connect('notify::timestamp', self._on_time)

        def ready(stream, _param) -> None:
            if stream.is_prepared():
                stream.seek(clip.start * 1000)
                stream.play()
        self.stream.connect('notify::prepared', ready)

    def _on_time(self, stream, _param) -> None:
        if stream.get_timestamp() >= self._stop_at:
            stream.pause()

    def _stop(self) -> None:
        if self.stream is not None:
            self.stream.pause()
            self.stream = None

    # -- export -----------------------------------------------------------

    def _rate(self) -> Fraction:
        return paper_edit.RATES[self.rate_row.get_selected()]

    def _export(self, kind: str) -> None:
        clips = self._sequence.parts()
        if not clips:
            return
        title = self._sequence.title or _('Paper edit')
        suffix = {'edl': '.edl', 'xml': '.xml', 'srt': '.srt',
                  'script': '.txt'}[kind]
        dialog = Gtk.FileDialog(title=_('Export the paper edit'),
                                initial_name=f'{title}{suffix}')
        dialog.save(self, None, lambda d, r: self._export_to(
            d, r, kind, title, clips))

    def _export_to(self, dialog, result, kind: str, title: str,
                   clips: list[Clip]) -> None:
        try:
            target = Path(dialog.save_finish(result).get_path())
        except GLib.Error:
            return
        items = self._media()
        names = self.page.people_names()
        wanted = {clip.media for clip in clips}
        files = {uuid: (items[uuid].path, Path(items[uuid].media.rel_path)
                        .name, items[uuid].media.kind == VIDEO)
                 for uuid in wanted if uuid in items}
        who = {uuid: ', '.join(names[p] for p in items[uuid].media.people
                               if p in names)
               for uuid in wanted if uuid in items}
        rate = self._rate()
        spoken = {}
        if kind == 'srt':
            for uuid in files:
                transcript = self.db.transcript(uuid)
                if transcript is not None:
                    spoken[uuid] = transcript.parts()
        missing = sum(uuid not in files or files[uuid][0] is None
                      for uuid in wanted) if kind == 'xml' else 0

        def work() -> None:
            error = ''
            try:
                sources = {uuid: _source(path, name, video) for uuid,
                           (path, name, video) in files.items()}
                if kind == 'edl':
                    text = paper_edit.edl(title, clips, sources, rate)
                elif kind == 'xml':
                    text = paper_edit.fcp7_xml(title, clips, sources, rate)
                elif kind == 'srt':
                    text = subtitles.srt(paper_edit.subtitle_parts(
                        clips, sources, rate, spoken))
                else:
                    text = paper_edit.script(
                        title, clips, {u: n for u, (_p, n, _v)
                                       in files.items()}, who)
                target.write_text(text, encoding='utf-8')
            except OSError as failure:
                error = failure.strerror or str(failure)
            GLib.idle_add(self._exported, target, error, missing)
        threading.Thread(target=work, daemon=True).start()

    def _exported(self, target: Path, error: str, missing: int) -> bool:
        title = _('Not written: %s') % error if error \
            else _('Paper edit saved as %s') % target.name
        if missing and not error:
            title += ' · ' + ngettext(
                '%d file is not on this computer',
                '%d files are not on this computer', missing) % missing
        self.toasts.add_toast(Adw.Toast(title=title, use_markup=False))
        return GLib.SOURCE_REMOVE

    # -- the metadata, for Resolve ----------------------------------------

    def _export_metadata(self) -> None:
        if not any(item.media.kind in (VIDEO, AUDIO)
                   for item in self._media().values()):
            self.toasts.add_toast(Adw.Toast(
                title=_('No video or sound in this reportage')))
            return
        name = self.project.title.replace('/', '-').strip() or 'Carnet'
        dialog = Gtk.FileDialog(title=_('Metadata for DaVinci Resolve'),
                                initial_name=f'{name} - Resolve.csv')
        dialog.save(self, None, self._metadata_to)

    def _metadata_to(self, dialog, result) -> None:
        try:
            target = Path(dialog.save_finish(result).get_path())
        except GLib.Error:
            return
        names = self.page.people_names()
        hidden = self.db.anonymous_people()
        found = []
        for item in self._media().values():
            media = item.media
            if media.kind not in (VIDEO, AUDIO):
                continue
            found.append((media, item.path,
                          [names[p] for p in media.people
                           if p in names and p not in hidden],
                          any(p in hidden for p in media.people)))
        found.sort(key=lambda one: (one[0].captured_at, one[0].rel_path))
        rate = self._rate()
        self.toasts.add_toast(Adw.Toast(
            title=_('Reading the videos and sounds…')))

        def work() -> None:
            error = ''
            try:
                text = resolve.metadata_csv(
                    [resolve.Entry(media, _source(
                        path, Path(media.rel_path).name,
                        media.kind == VIDEO), people, protected)
                     for media, path, people, protected in found],
                    self.project.title, rate)
                target.write_text(text, encoding='utf-8')
            except OSError as failure:
                error = failure.strerror or str(failure)
            GLib.idle_add(self._metadata_saved, target, len(found), error)
        threading.Thread(target=work, daemon=True).start()

    def _metadata_saved(self, target: Path, count: int, error: str) -> bool:
        if error:
            self.toasts.add_toast(Adw.Toast(
                title=_('Not written: %s') % error, use_markup=False))
            return GLib.SOURCE_REMOVE
        dialog = Adw.AlertDialog(
            heading=ngettext('Metadata of %d file saved',
                             'Metadata of %d files saved', count) % count,
            body=_('In DaVinci Resolve, with your project open and the '
                   'files in its Media Pool:\n\n'
                   '1. File › Import Metadata To › Media Pool, then choose '
                   '%s.\n'
                   '2. Untick the match by timecode, tick the match by '
                   'source file paths.\n\n'
                   'Do it again whenever you like: the same clips are '
                   'updated.') % target.name)
        dialog.add_response('close', _('Close'))
        dialog.present(self)
        return GLib.SOURCE_REMOVE


def _source(path: Path | None, name: str, video: bool) -> paper_edit.Source:
    source = paper_edit.probe(path, video) if path is not None \
        else paper_edit.Source(None, name, video)
    source.name = name
    return source


def _clock(ms: int) -> str:
    seconds = ms // 1000
    return f'{seconds // 60}:{seconds % 60:02d}'
