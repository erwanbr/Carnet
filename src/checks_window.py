# checks_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Checks: the videos that stop before their end and the sounds with a
problem, in one list. Each is seen and heard where it goes wrong, compared
with another recording of the same moment, and decided: it is fine, the
other one is enough, or it is to be recorded again (an event of the
agenda, already filled). The videos filmed with other settings come
last."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from .dates import day_label, format_date
from .checks import Checks
from .db import (AUDIO, EVENT, FOUND, NOT_NOTE, PHOTO, VIDEO, AgendaItem,
                 Media)
from .media import duration_text
from .notes_dialog import open_notes
from .panel_widgets import Preview, small_picture
from .photo_notes import Read, parse
from .sound_check import AGAIN, FINE, OTHER, Problem, Sound
from .sound_service import Overview
from .sound_widgets import (ICONS, SoundWave, explain, listen_from,
                            play_button, summary)
from .video_check import CUT, UNREADABLE, Video
from .video_service import explain as explain_video
from .video_service import problem_name as video_problem
from .widgets import clear_box, follow, remember_size, veil

MOST_PASSAGES = 6
BEFORE_CUT = 5.0            # seconds seen again before a video stops
SETTINGS = 'settings'       # the row of the videos filmed otherwise
NOTES = 'notes'             # that of the photos that are notes
PICTURES = {VIDEO: 'camera-video-symbolic', PHOTO: 'camera-photo-symbolic'}


def who(page, media: Media) -> str:
    """The people of a recording, else its file."""
    names = page.people_names()
    people = [names[p] for p in media.people if p in names]
    return ', '.join(people) or Path(media.rel_path).name


def moment(media: Media) -> str:
    """'27 December 2026, 11:05'."""
    try:
        day = format_date(date.fromisoformat(media.captured_at[:10]))
    except ValueError:
        return ''
    clock = media.captured_at[11:16]
    return f'{day}, {clock}' if clock else day


def again_item(page, media: Media, problems: list[Problem],
               sound) -> AgendaItem:
    """The event that would record a sound again: tomorrow, at the same
    place, saying what was lost."""
    said, _meaning = explain(problems[0], sound)
    return AgendaItem(
        None, page.project.id, EVENT,
        _('Record again: %s') % who(page, media),
        (date.today() + timedelta(days=1)).isoformat(),
        location=media.place,
        details=f'{said} ({Path(media.rel_path).name})')


def record_again(page, media: Media, parent: Gtk.Widget,
                 done: Callable[[], None] | None = None) -> None:
    """Offer the event that would record a sound again; once added, the
    sound is no longer to check."""
    from .dashboard import AgendaDialog
    view = Overview(page.db, page.project.id)
    problems, sound = view.problems(media.uuid), view.sound(media.uuid)
    if not problems:
        return

    def save(item: AgendaItem) -> None:
        page.window.dashboard.add_item(item)
        page.sounds.decide(page.project, media.uuid, AGAIN)
        if done is not None:
            done()

    item = again_item(page, media, problems, sound)
    AgendaDialog(page.project.id, EVENT, date.fromisoformat(item.day),
                 save, lambda _item: None, item).present(parent)


class Player:
    """Plays a file from a time; `told` hears where it is."""

    def __init__(self, path: Path, told: Callable[[float], None],
                 changed: Callable[[], None]):
        self.stream = Gtk.MediaFile.new_for_filename(str(path))
        self._wanted: float | None = None
        self.stream.connect('notify::prepared', lambda *_a: self._seek())
        self.stream.connect(
            'notify::timestamp', lambda *_a: told(self.position)
            if self._wanted is None else None)
        self.stream.connect('notify::playing', lambda *_a: changed())

    @property
    def position(self) -> float:
        return self.stream.get_timestamp() / 1e6

    @property
    def playing(self) -> bool:
        return self.stream.get_playing()

    def play(self, seconds: float | None = None) -> None:
        if seconds is not None:
            self._wanted = max(0.0, seconds)
        self.stream.play()
        self._seek()

    def _seek(self) -> None:
        if self._wanted is not None and self.stream.is_prepared():
            wanted, self._wanted = self._wanted, None
            self.stream.seek(int(wanted * 1e6))

    def pause(self) -> None:
        self._wanted = None
        self.stream.pause()

    def close(self) -> None:
        """Done with the file."""
        self.pause()
        self.stream.clear()


class Listener(Adw.PreferencesRow):
    """The wave of one sound or video, played where it is clicked (the
    panel of Media). `path`: None when the file cannot be played here;
    `pictured`: called when the picture of a video can be shown;
    `compact`: on a single line, under that picture."""

    __gtype_name__ = 'CarnetListener'

    def __init__(self, uuid: str, path: Path | None,
                 pictured: Callable[[], None] | None = None,
                 compact: bool = False):
        super().__init__(activatable=False)
        self.uuid, self.path = uuid, path
        self._compact = compact
        self._pictured = pictured
        self._player: Player | None = None      # once asked for
        self._length = 0.0
        self.wave = SoundWave(62 if compact else 110,
                              self.play if path else None)
        self.wave.set_tooltip_text(_('Play from here') if path else None)
        self.button = Gtk.Button(
            icon_name='media-playback-start-symbolic',
            tooltip_text=_('Play or pause'), sensitive=path is not None,
            valign=Gtk.Align.CENTER,
            css_classes=['circular', 'suggested-action'])
        self.button.connect('clicked', lambda _b: self.toggle())
        self.clock = Gtk.Label(css_classes=['numeric', 'dim-label'])
        side = 8 if compact else 12
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=side, margin_bottom=side, margin_start=12,
                      margin_end=12)
        line = Gtk.Box(spacing=12)
        line.append(self.button)
        if compact:
            line.append(self.wave)
        else:
            box.append(self.wave)
        line.append(self.clock)
        box.append(line)
        self.set_child(box)

    def show_sound(self, levels: bytes, sound, problems,
                   video: Video | None = None) -> None:
        """Its wave, drawn again without stopping what plays. `video`: if
        it is a video cut short."""
        now = self.wave.position
        self._length = max(sound.duration,
                           video.duration if video is not None else 0.0)
        self.wave.show_sound(levels, sound, problems, video)
        self._at(now or 0.0)

    def _at(self, seconds: float) -> None:
        self.wave.set_position(seconds)
        now = duration_text(seconds)
        self.clock.set_label(now if self._compact else
                             f'{now} / {duration_text(self._length)}')

    def _changed(self) -> None:
        playing = self._player is not None and self._player.playing
        self.button.set_icon_name(
            'media-playback-pause-symbolic' if playing
            else 'media-playback-start-symbolic')

    def play(self, seconds: float) -> None:
        if self._player is None:
            self._player = Player(self.path, self._at, self._changed)
            if self._pictured is not None:
                self._player.stream.connect(
                    'invalidate-size', lambda _s: self._pictured())
        self._at(seconds)
        self._player.play(seconds)

    def toggle(self) -> None:
        player = self._player
        if player is None or player.stream.get_ended():
            self.play(0.0)
        elif player.playing:
            player.pause()
        else:
            player.play()

    def pause(self) -> None:
        if self._player is not None:
            self._player.pause()

    def close(self) -> None:
        if self._player is not None:
            self._player.close()
            self._player = None

    @property
    def picture(self) -> Gdk.Paintable | None:
        """The video being played, once it has a picture."""
        if self._player is None or \
                self._player.stream.get_intrinsic_width() <= 0:
            return None
        return self._player.stream


class ChecksWindow(Adw.Window):
    """The media of a project to check, one at a time."""

    __gtype_name__ = 'CarnetChecksWindow'

    def __init__(self, page, uuid: str = ''):
        super().__init__(transient_for=page.window, modal=False,
                         application=page.window.get_application(),
                         default_width=1000, default_height=680,
                         title=_('Checks'))
        self.page = page
        self.app = page.window.get_application()
        self.service = page.sounds
        self.app.guard.watch(self)
        remember_size(self, page.db, 'checks')
        self._uuid = uuid
        self._player: Player | None = None
        self._other: Player | None = None   # the other recording
        self._offset = 0.0                  # when it starts in this one
        self._checks = Checks(page)
        self._view = self._checks.sounds
        self._length = 0.0
        self._shown: tuple | None = None
        self._filling = False

        self.list = Gtk.ListBox(css_classes=['navigation-sidebar'])
        self.list.connect('row-selected', self._on_row)
        self.list.set_header_func(self._set_apart)
        self.heading = Adw.WindowTitle(title=_('Checks'))
        self.detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=12, margin_top=18, margin_bottom=18,
                              margin_start=24, margin_end=24)
        self.actions = Gtk.Box(spacing=8, halign=Gtk.Align.END,
                               margin_top=12, margin_bottom=18,
                               margin_start=24, margin_end=24)
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        right.append(Gtk.ScrolledWindow(
            child=self.detail, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        right.append(self.actions)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        left.append(Gtk.ScrolledWindow(
            child=self.list, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        # Under the list, the ones never checked: they could be bad too.
        self.unknown = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=8, margin_top=12, margin_bottom=18,
                               margin_start=12, margin_end=12)
        self.unknown_said = Gtk.Label(xalign=0, wrap=True,
                                      css_classes=['caption', 'dim-label'])
        self.ask_more = Gtk.Button()
        self.ask_more.connect('clicked', self._on_ask)
        self.unknown.append(self.unknown_said)
        self.unknown.append(self.ask_more)
        left.append(self.unknown)
        split = Adw.OverlaySplitView(
            content=right, sidebar=left,
            min_sidebar_width=240, max_sidebar_width=320)
        self.stack = Gtk.Stack()
        self.stack.add_named(split, 'checks')
        self.nothing = Adw.StatusPage()
        self.stack.add_named(self.nothing, 'nothing')
        view = Adw.ToolbarView(content=self.stack)
        header = Adw.HeaderBar(title_widget=self.heading)
        view.add_top_bar(header)
        self.toasts = Adw.ToastOverlay(child=view)
        self.set_content(self.toasts)

        self.ask = Gtk.Button(halign=Gtk.Align.CENTER, visible=False,
                              css_classes=['pill', 'suggested-action'])
        self.ask.connect('clicked', self._on_ask)
        self.nothing.set_child(self.ask)
        for service in (self.service, page.videos, page.photos):
            if service is not None:
                follow(self, service, 'changed', self._on_changed)
        self.connect('close-request', self._on_close)
        key = Gtk.EventControllerKey()
        key.connect('key-pressed', self._on_key)
        self.add_controller(key)
        self.reload(again=bool(uuid))

    # -- the list ---------------------------------------------------------

    def _on_ask(self, _button) -> None:
        self.page.check_unknown()
        self.reload()           # said at once, the first may be long

    def _on_changed(self, _service, project_uuid: str) -> None:
        if project_uuid in ('', self.page.project.uuid):
            self.reload()

    def show_media(self, uuid: str) -> None:
        """Another media is asked for, the window being open."""
        self._uuid = uuid
        self.reload(again=True)

    def _busy(self) -> bool:
        page = self.page
        return any(service is not None and service.busy(page.project)
                   for service in (self.service, page.videos, page.photos))

    def reload(self, again: bool = False) -> None:
        """What is to check, as it is now; the media shown stays."""
        checks = self._checks = Checks(self.page)
        self._view = checks.sounds
        waiting = checks.waiting()
        count = len(waiting)
        waiting = [u for u in waiting if u not in checks.notes]
        if self._uuid in checks.notes:
            self._uuid = NOTES
        # One already decided, or fine, can still be looked at.
        if self._uuid and self._uuid not in waiting and again and \
                checks.known(self._uuid):
            waiting.insert(0, self._uuid)
        _usual, settings = checks.settings()
        busy = self._busy()
        left = checks.unchecked(self.page)
        self.heading.set_subtitle(' · '.join(filter(None, (
            ngettext('%d to check', '%d to check', count) % count
            if count else '' if busy or left
            else _('Nothing left to check'),
            _('checking the others…') if busy else ngettext(
                '%d not checked yet', '%d not checked yet', left) % left
            if left else ''))))
        self._say_nothing(busy, left)
        rows = [(u, self._said(u), self._view.covered(u)) for u in waiting]
        if checks.notes:
            rows.append((NOTES, ngettext(
                '%d to check', '%d to check',
                len(checks.notes)) % len(checks.notes), False))
        elif checks.noted:
            rows.append((NOTES, ngettext(
                '%d photo', '%d photos',
                len(checks.noted)) % len(checks.noted), False))
        if settings:
            rows.append((SETTINGS, ngettext(
                '%d video', '%d videos', len(settings)) % len(settings),
                False))
        self.stack.set_visible_child_name('checks' if rows else 'nothing')
        if rows == getattr(self, '_rows', None) and not again:
            return
        self._rows = rows
        self._filling = True
        self.list.remove_all()
        for uuid, said, covered in rows:
            self.list.append(
                self._group_row(uuid, said, bool(checks.notes))
                if uuid in (NOTES, SETTINGS)
                else self._row(uuid, said, covered))
        self._filling = False
        if not rows:
            self._uuid = ''
            self._stop()
            return
        shown = [uuid for uuid, _said, _covered in rows]
        index = shown.index(self._uuid) if self._uuid in shown else 0
        # Others were checked meanwhile: what plays goes on.
        self._filling = not again and self._shown == self._as_now(
            shown[index])
        self.list.select_row(self.list.get_row_at_index(index))
        self._filling = False

    def _said(self, uuid: str) -> str:
        """What is wrong, in a few words: its pictures, then its sound."""
        checks = self._checks
        video, problems = checks.bad_video(uuid), checks.open_problems(uuid)
        if video is None and not problems:      # decided: what it was
            video = checks.damaged(uuid)
            problems = self._view.problems(uuid)
        return ' · '.join(filter(None, (
            _('Damaged') if uuid in checks.broken else '',
            video_problem(video) if video is not None else '',
            summary(problems) if problems else '')))

    def _say_nothing(self, busy: bool, left: int) -> None:
        """What the window shows without anything to check, and under the
        list the ones (`left`) never checked."""
        say = self.nothing
        here = min(left, len(self.page.unchecked_here()))
        away = ngettext('%d file away or unreadable',
                        '%d files away or unreadable',
                        left - here) % (left - here) if left > here else ''
        for button in (self.ask, self.ask_more):
            button.set_visible(here > 0 and not busy)
            button.set_label(ngettext('Check %d file', 'Check %d files',
                                      here) % here)
        self.unknown.set_visible(left > 0 and not busy)
        self.unknown_said.set_label(away)
        self.unknown_said.set_visible(bool(away))
        total = len(self._view.media) + len(self._checks.photos)
        if busy:
            say.set_icon_name('view-refresh-symbolic')
            say.set_title(_('Checking…'))
            say.set_description(_('%d left') % left)
            return
        if not total:
            say.set_icon_name('object-select-symbolic')
            say.set_title(_('Nothing to check'))
            say.set_description(_('No media yet'))
            return
        if self._view.media and not self.service.ready():
            say.set_icon_name('dialog-information-symbolic')
            say.set_title(_('Cannot check'))
            say.set_description(
                _('ffmpeg and numpy are needed'))
            return
        done = total - left
        say.set_icon_name('object-select-symbolic' if done
                          else 'dialog-information-symbolic')
        say.set_title(_('Nothing left to check') if done
                      else _('Not checked yet'))
        said = [ngettext('%d file checked', '%d files checked',
                         done) % done] \
            if done else []
        say.set_description(' · '.join([*said, away] if away else said))

    def _as_now(self, uuid: str) -> tuple:
        if uuid == SETTINGS:
            return (uuid, self._checks.settings())
        if uuid == NOTES:
            return (uuid, self._checks.noted, [
                (u, self._checks.media[u].note_read)
                for u in self._checks.notes])
        return (uuid, self._view.problems(uuid), self._view.others(uuid),
                self._view.state(uuid), self._checks.damaged(uuid),
                self._checks.fine(uuid), uuid in self._checks.broken)

    @staticmethod
    def _set_apart(row: Gtk.ListBoxRow, before: Gtk.ListBoxRow | None
                   ) -> None:
        """A line between what is to check and the rest."""
        row.set_header(Gtk.Separator(margin_top=12, margin_bottom=12)
                       if row.apart and before is not None
                       and not before.apart else None)

    @staticmethod
    def _group_row(uuid: str, said: str, waiting: bool) -> Gtk.ListBoxRow:
        """The last rows: the notes, and what is worth knowing (nothing
        is wrong with those)."""
        notes = uuid == NOTES
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        words.append(Gtk.Label(
            label=_('Notes') if notes else _('Worth knowing'), xalign=0,
            css_classes=['heading']))
        words.append(Gtk.Label(label=said, xalign=0, wrap=True,
                               css_classes=['caption', 'dim-label']))
        box = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8)
        box.append(Gtk.Image(
            icon_name='document-edit-symbolic' if notes
            else 'dialog-information-symbolic',
            css_classes=['sound-icon' if notes and waiting
                         else 'dim-label']))
        box.append(words)
        row = Gtk.ListBoxRow(child=box)
        row.uuid, row.apart = uuid, not (notes and waiting)
        return row

    def _row(self, uuid: str, said: str, covered: bool) -> Gtk.ListBoxRow:
        checks = self._checks
        media = checks.media[uuid]
        problems = checks.open_problems(uuid)
        icon = 'dialog-warning-symbolic' if uuid in checks.broken else \
            PICTURES.get(media.kind, '') if checks.bad_video(uuid) else \
            ICONS[problems[0].kind] if problems else ''
        box = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8)
        box.append(Gtk.Image(icon_name=icon or 'object-select-symbolic',
                             css_classes=['sound-icon'] if icon else []))
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        hexpand=True)
        words.append(Gtk.Label(label=who(self.page, media), xalign=0,
                               ellipsize=Pango.EllipsizeMode.END,
                               css_classes=['heading']))
        if covered:
            said = f'{said} · {_("good copy found")}'
        words.append(Gtk.Label(label=said or _('No problem'), xalign=0,
                               wrap=True,
                               css_classes=['caption', 'dim-label']))
        box.append(words)
        box.append(Gtk.Label(label=media.captured_at[11:16],
                             css_classes=['caption', 'dim-label',
                                          'numeric']))
        row = Gtk.ListBoxRow(child=box)
        row.uuid, row.apart = uuid, False
        return row

    def _on_row(self, _list, row: Gtk.ListBoxRow | None) -> None:
        if row is not None and not self._filling:
            self._uuid = row.uuid
            self._show()

    # -- one sound --------------------------------------------------------

    def _path(self, uuid: str) -> Path | None:
        path = self.page.path_of(uuid)
        return path if path is not None and path.is_file() else None

    def _show(self) -> None:
        self._stop()
        clear_box(self.detail)
        clear_box(self.actions)
        uuid = self._uuid
        self._shown = self._as_now(uuid)
        if uuid == SETTINGS:
            self._show_settings()
            return
        if uuid == NOTES:
            self._show_notes()
            return
        media = self._checks.media[uuid]
        sound = self._view.sound(uuid)
        problems = self._view.problems(uuid)
        video = self._checks.damaged(uuid)
        path = self._path(uuid)
        heard = sound.duration if sound is not None and sound.duration \
            else media.duration or 0.0
        cut = video if video is not None and video.state == CUT and \
            video.stops else None
        # As long as it should be, once cut short.
        self._length = max(heard, cut.duration if cut is not None else 0.0)
        title, name = who(self.page, media), Path(media.rel_path).name
        self.detail.append(Gtk.Label(label=title, xalign=0, wrap=True,
                                     css_classes=['title-2']))
        self.detail.append(Gtk.Label(
            label=' · '.join(filter(None, (
                name if name != title else '', moment(media), media.place,
                duration_text(self._length) if self._length else ''))),
            xalign=0, wrap=True, css_classes=['dim-label']))
        if path is None:
            self.detail.append(Gtk.Label(
                label=_('Not on this computer'),
                xalign=0, wrap=True, css_classes=['warning']))
        playable = path is not None and media.kind != PHOTO and (
            video is None or video.state != UNREADABLE)
        if playable:
            self._player = Player(path, self._heard, self._playing)
        if media.kind in (VIDEO, PHOTO):
            self._add_picture(media)
        self.wave = SoundWave(seek=self._play if playable else None)
        self.wave.show_sound(
            self.page.db.levels(uuid) or b'', sound if sound is not None
            and sound.tracks else Sound(heard), problems, cut)
        if self._length and (video is None or video.state != UNREADABLE):
            self.detail.append(self.wave)
        if playable:
            self.button = Gtk.Button(
                icon_name='media-playback-start-symbolic',
                tooltip_text=_('Play or pause (Space)'),
                css_classes=['circular', 'suggested-action'])
            self.button.connect('clicked', lambda _b: self._toggle())
            self.clock = Gtk.Label(css_classes=['numeric', 'dim-label'])
            line = Gtk.Box(spacing=12)
            line.append(self.button)
            line.append(self.clock)
            self.detail.append(line)
            start = max(0.0, video.stops - BEFORE_CUT) if cut else \
                listen_from(problems[0].spans[0]) if problems else 0.0
            self._from: float | None = start    # the first time it plays
            self._heard(start)

        group = Adw.PreferencesGroup()
        if uuid in self._checks.broken:
            row = Adw.ActionRow(
                title=_('Damaged since the import'), use_markup=False,
                subtitle=_('Replace it with a good copy'))
            row.add_prefix(Gtk.Image(icon_name='dialog-warning-symbolic',
                                     css_classes=['sound-icon']))
            folder = Gtk.Button(icon_name='folder-open-symbolic',
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'],
                                tooltip_text=_('Show in folder'))
            folder.connect('clicked', lambda _b: self._show_in_folder(uuid))
            row.add_suffix(folder)
            group.add(row)
        if video is not None:
            row = Adw.ActionRow(
                title=explain_video(video, media.kind), use_markup=False,
                subtitle=_('Keep the card: the rest may be recovered'))
            row.add_prefix(Gtk.Image(icon_name=PICTURES[media.kind],
                                     css_classes=['sound-icon']))
            if cut and playable:
                row.add_suffix(play_button(
                    max(0.0, video.stops - BEFORE_CUT), self._play))
            group.add(row)
        for problem in problems:
            self._add_problem(group, problem, sound, playable)
        others = self._view.others(uuid)
        self._add_others(group, others, problems)
        self.detail.append(group)
        self._add_actions(media, others, problems)

    def _add_picture(self, media: Media) -> None:
        """The photo, or the video, played in place of its thumbnail;
        blurred until asked for when it is veiled."""
        item = next((i for i in self.page.items()
                     if i.media.uuid == media.uuid), None)
        picture = Preview(content_fit=Gtk.ContentFit.CONTAIN)
        if item is not None:
            self.page.loader.request(item)
            thumb = item.bind_property('texture', picture, 'paintable',
                                       GObject.BindingFlags.SYNC_CREATE)
        frame = Gtk.Overlay(child=picture, overflow=Gtk.Overflow.HIDDEN)
        veil(picture, media.veiled)
        if media.veiled:
            show = Gtk.Button(
                halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                css_classes=['pill', 'osd'], child=Adw.ButtonContent(
                    icon_name='view-reveal-symbolic', label=_('Show it')))
            show.connect('clicked', lambda _b: (
                veil(picture, False), show.set_visible(False)))
            frame.add_overlay(show)
        if self._player is not None:
            stream = self._player.stream

            def seen(_stream) -> None:
                if stream.get_intrinsic_width() > 0 and \
                        picture.get_paintable() is not stream:
                    if item is not None:
                        thumb.unbind()
                    picture.set_paintable(stream)
            stream.connect('invalidate-size', seen)
        self.detail.append(Adw.Clamp(child=frame, maximum_size=320))

    def _show_settings(self) -> None:
        """The videos filmed with other settings, by day of the
        reportage: what differs in each."""
        usual, videos = self._checks.settings()
        self.detail.append(Gtk.Label(
            label=_('Worth knowing'), xalign=0, wrap=True,
            css_classes=['title-2']))
        if usual:
            self.detail.append(Gtk.Label(
                label=_('Usual: %s') % usual, xalign=0, wrap=True,
                css_classes=['dim-label']))
        items = {i.media.uuid: i for i in self.page.items()}
        project, shown, group = self.page.project, None, None
        for uuid, said in videos.items():
            media = self._view.media[uuid]
            if group is None or media.day != shown:
                shown = media.day
                group = Adw.PreferencesGroup(
                    title=GLib.markup_escape_text(day_label(
                        shown, project.start_date, project.end_date)))
                self.detail.append(group)
            row = Adw.ActionRow(
                title=Path(media.rel_path).name,
                use_markup=False, subtitle=said, activatable=True,
                tooltip_text=_('Show in Media'))
            if uuid in items:
                self.page.loader.request(items[uuid])
                picture = small_picture(items[uuid], 96, 54)
                picture.set_margin_top(8)
                picture.set_margin_bottom(8)
                row.add_prefix(picture)
            row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
            row.connect('activated',
                        lambda _r, u=uuid: self._show_in_media(u))
            group.add(row)

    def _show_notes(self) -> None:
        """The photos that are notes: first those that look like one, the
        names read in them being to check."""
        checks = self._checks
        items = {i.media.uuid: i for i in self.page.items()}
        self.detail.append(Gtk.Label(label=_('Notes'), xalign=0,
                                     css_classes=['title-2']))
        for title, uuids in ((_('To check'), checks.notes),
                             (_('Checked'), checks.noted)):
            if not uuids:
                continue
            group = Adw.PreferencesGroup(title=title)
            for uuid in uuids:
                group.add(self._note_row(items[uuid]))
            self.detail.append(group)
        waiting = [items[u] for u in checks.notes]
        if len(waiting) > 1:
            button = Gtk.Button(label=_('Check the names…'),
                                css_classes=['pill', 'suggested-action'])
            button.connect('clicked', lambda _b: open_notes(
                self.page, waiting, self))
            self.actions.append(button)

    def _note_row(self, item) -> Adw.ActionRow:
        media = item.media
        read = parse(media.note_read)
        row = Adw.ActionRow(
            title=', '.join(n.name for n in read.names)
            or Path(media.rel_path).name, use_markup=False,
            subtitle=' · '.join(filter(None, (moment(media), media.place))),
            title_lines=2, activatable=True)
        self.page.loader.request(item)
        picture = small_picture(item, 96, 64)
        picture.set_margin_top(8)
        picture.set_margin_bottom(8)
        row.add_prefix(picture)
        if media.note == FOUND:
            refuse = Gtk.Button(label=_('Not a note'),
                                valign=Gtk.Align.CENTER,
                                css_classes=['flat'])
            refuse.connect('clicked', lambda _b: self._refuse_note(item))
            row.add_suffix(refuse)
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic'))
        row.connect('activated', lambda _r: open_notes(
            self.page, [item], self))
        return row

    def _refuse_note(self, item) -> None:
        read = parse(item.media.note_read)
        self.page.set_note(item, NOT_NOTE, Read())
        toast = Adw.Toast(title=_('Not a note'), button_label=_('Undo'))
        toast.connect('button-clicked', lambda _t: self.page.set_note(
            item, FOUND, read))
        self.toasts.add_toast(toast)

    def _show_in_folder(self, uuid: str) -> None:
        item = next((i for i in self.page.items()
                     if i.media.uuid == uuid), None)
        if item is not None:
            self.page.show_in_folder(item)

    def _show_in_media(self, uuid: str) -> None:
        self.page.window.stack.set_visible_child_name('media')
        self.page.select_uuid(uuid)
        self.page.window.present()

    def _add_problem(self, group, problem: Problem, sound,
                     playable: bool) -> None:
        title, meaning = explain(problem, sound)
        row = Adw.ActionRow(title=title, subtitle=meaning,
                            use_markup=False)
        row.add_prefix(Gtk.Image(icon_name=ICONS[problem.kind],
                                 css_classes=['sound-icon']))
        group.add(row)
        if not playable or problem.kind not in ('clipped', 'lost'):
            return
        if len(problem.spans) == 1:
            row.add_suffix(play_button(listen_from(problem.spans[0]),
                                       self._play))
            return
        # Several passages: a button for each of the longest ones.
        buttons = Adw.WrapBox(child_spacing=4, line_spacing=4,
                              margin_top=4, margin_bottom=4,
                              margin_start=8, margin_end=8)
        longest = sorted(problem.spans, key=lambda s: s[0] - s[1])
        for span in sorted(longest[:MOST_PASSAGES]):
            buttons.append(play_button(listen_from(span), self._play))
        group.add(Adw.PreferencesRow(child=buttons, activatable=False))

    def _add_others(self, group, others, problems) -> None:
        """The other recordings of this moment, to be heard instead."""
        self._switches: list[Gtk.ToggleButton] = []
        for media, offset, good in others:
            name = Path(media.rel_path).name
            row = Adw.ActionRow(
                use_markup=False,
                title=_('Also in %s') % name,
                subtitle=(_('Good sound')
                          if good else
                          _('Does not replace it fully')
                          if problems else _('The two waves match')))
            row.add_prefix(Gtk.Image(
                icon_name='object-select-symbolic' if good
                else 'dialog-information-symbolic',
                css_classes=['success'] if good else ['dim-label']))
            path = self._path(media.uuid)
            if path is not None and self._player is not None:
                button = Gtk.ToggleButton(
                    label=_('Compare'), valign=Gtk.Align.CENTER,
                    tooltip_text=_('Hear this one instead'))
                button.connect('toggled', self._on_compare, path, offset)
                row.add_suffix(button)
                self._switches.append(button)
            group.add(row)
        if others or not problems:
            return
        near = self._view.by_clock(self._uuid) \
            if problems[0].kind == 'silent' else []     # not comparable
        row = Adw.ActionRow(
            use_markup=False, title=_('Perhaps another recording') if near
            else _('No other recording'),
            subtitle=', '.join(Path(m.rel_path).name for m in near[:3]))
        row.add_prefix(Gtk.Image(icon_name='dialog-information-symbolic',
                                 css_classes=['dim-label']))
        group.add(row)

    def _add_actions(self, media: Media, others, problems) -> None:
        def add(label: str, action, *classes: str) -> None:
            button = Gtk.Button(label=label, css_classes=['pill', *classes])
            button.connect('clicked', lambda _b: action())
            self.actions.append(button)

        add(_('Show in Media'), lambda: self._show_in_media(media.uuid),
            'flat')
        checks, uuid = self._checks, media.uuid
        if uuid not in checks.broken and checks.bad_video(uuid) is None \
                and not checks.open_problems(uuid):
            if not checks.decided(uuid):
                return
            add(_('Check it again'), lambda: self._decide(''))
            return
        problems = checks.open_problems(uuid)
        if not problems:
            add(_('It is fine'), lambda: self._decide(FINE))
            return
        good = next((m for m, _offset, fine in others if fine), None)
        add(_('It is fine'), lambda: self._decide(FINE))
        add(_('Record again…'), lambda: record_again(
            self.page, media, self), *([] if good else
                                       ['suggested-action']))
        if good is not None:
            add(_('%s is enough') % Path(good.rel_path).stem,
                lambda: self._decide(OTHER), 'suggested-action')

    def _decide(self, state: str) -> None:
        """For its sound and its pictures alike ('': both are to check
        again)."""
        uuid, checks, project = self._uuid, self._checks, self.page.project
        kind = checks.media[uuid].kind
        pictures = checks.damaged(uuid) is not None and \
            state in ('', FINE)
        broken = state == FINE and uuid in checks.broken

        def decide(sound: str, fine: bool) -> None:
            if pictures:
                (self.page.photos if kind == PHOTO else
                 self.page.videos).decide(project, uuid, fine)
            if kind in (AUDIO, VIDEO):
                self.service.decide(project, uuid, sound)

        if state:
            before = self._view.state(uuid), checks.fine(uuid)
            restore = self.page.accept_file(uuid) if broken else None
            toast = Adw.Toast(title=_('No longer to check'),
                              button_label=_('Undo'))
            toast.connect('button-clicked', lambda _t: (
                restore() if restore is not None else None,
                decide(*before), self.show_media(uuid)))
            self.toasts.add_toast(toast)
        decide(state if not state or checks.open_problems(uuid)
               else self._view.state(uuid), bool(state))

    # -- playing ----------------------------------------------------------

    def _heard(self, seconds: float) -> None:
        """The file shown is at this time (or the other one, there)."""
        if self._other is not None:
            return
        self._at(seconds)

    def _other_heard(self, seconds: float) -> None:
        if self._other is not None:
            self._at(seconds + self._offset)

    def _at(self, seconds: float) -> None:
        self._now = seconds
        self.wave.set_position(seconds)
        self.clock.set_label(f'{duration_text(seconds)} / '
                             f'{duration_text(self._length)}')

    def _current(self) -> Player | None:
        return self._other or self._player

    def _playing(self) -> None:
        current = self._current()
        if current is not None:
            self.button.set_icon_name(
                'media-playback-pause-symbolic' if current.playing
                else 'media-playback-start-symbolic')

    def _play(self, seconds: float) -> None:
        self._from = None
        self._at(seconds)
        if self._other is not None:
            self._other.play(seconds - self._offset)
        elif self._player is not None:
            self._player.play(seconds)

    def _toggle(self) -> None:
        current = self._current()
        if current is None:
            return
        if current.playing:
            current.pause()
        elif self._from is not None:
            self._play(self._from)
        else:
            current.play()

    def _on_compare(self, button: Gtk.ToggleButton, path: Path,
                    offset: float) -> None:
        """The same moment, in the other recording (or back)."""
        now = self._now
        if button.get_active():
            for other in self._switches:
                if other is not button:
                    other.set_active(False)
            self._player.pause()
            self._offset = offset
            self._other = Player(path, self._other_heard, self._playing)
        else:
            self._drop_other()
        self._play(now)

    def _drop_other(self) -> None:
        other, self._other = self._other, None
        if other is not None:
            other.pause()

    def _stop(self) -> None:
        self._drop_other()
        player, self._player = self._player, None
        if player is not None:
            player.pause()

    def _on_key(self, _controller, keyval, _code, _state) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return Gdk.EVENT_STOP
        if keyval == Gdk.KEY_space and not isinstance(
                self.get_focus(), Gtk.Button):
            self._toggle()
            return Gdk.EVENT_STOP
        return Gdk.EVENT_PROPAGATE

    def _on_close(self, _window) -> bool:
        self._stop()
        return GLib.SOURCE_REMOVE
