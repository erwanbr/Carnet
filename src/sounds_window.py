# sounds_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sounds to check: the videos and recordings with a problem, to hear
where it is, to compare with another recording of the same moment, and to
decide: it is fine, the other one is enough, or it is to be recorded
again (an event of the agenda, already filled)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .dates import format_date
from .db import EVENT, AgendaItem, Media
from .media import duration_text
from .sound_check import AGAIN, FINE, OTHER, Problem
from .sound_service import Overview
from .sound_widgets import (ICONS, SoundWave, explain, listen_from,
                            play_button, summary)
from .widgets import clear_box, follow, remember_size

MOST_PASSAGES = 6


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
                   stops: float = 0.0) -> None:
        """Its wave, drawn again without stopping what plays. `stops`:
        where the pictures of a video cut short stop."""
        now = self.wave.position
        self._length = sound.duration
        self.wave.show_sound(levels, sound, problems)
        self.wave.stops = stops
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


class SoundsWindow(Adw.Window):
    """The sounds of a project with a problem, one at a time."""

    __gtype_name__ = 'CarnetSoundsWindow'

    def __init__(self, page, uuid: str = ''):
        super().__init__(transient_for=page.window, modal=False,
                         application=page.window.get_application(),
                         default_width=1000, default_height=680,
                         title=_('Sounds to check'))
        self.page = page
        self.app = page.window.get_application()
        self.service = page.sounds
        self.app.guard.watch(self)
        remember_size(self, page.db, 'sounds')
        self._uuid = uuid
        self._player: Player | None = None
        self._other: Player | None = None   # the other recording
        self._offset = 0.0                  # when it starts in this one
        self._view = Overview(page.db, page.project.id)
        self._shown: tuple | None = None
        self._filling = False

        self.list = Gtk.ListBox(css_classes=['navigation-sidebar'])
        self.list.connect('row-selected', self._on_row)
        self.heading = Adw.WindowTitle(title=_('Sounds to check'))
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
        split = Adw.OverlaySplitView(
            content=right, sidebar=Gtk.ScrolledWindow(
                child=self.list, vexpand=True,
                hscrollbar_policy=Gtk.PolicyType.NEVER),
            min_sidebar_width=240, max_sidebar_width=320)
        self.stack = Gtk.Stack()
        self.stack.add_named(split, 'sounds')
        self.nothing = Adw.StatusPage()
        self.stack.add_named(self.nothing, 'nothing')
        view = Adw.ToolbarView(content=self.stack)
        header = Adw.HeaderBar(title_widget=self.heading)
        view.add_top_bar(header)
        self.toasts = Adw.ToastOverlay(child=view)
        self.set_content(self.toasts)

        follow(self, self.service, 'changed', self._on_changed)
        self.connect('close-request', self._on_close)
        key = Gtk.EventControllerKey()
        key.connect('key-pressed', self._on_key)
        self.add_controller(key)
        self.reload(again=bool(uuid))

    # -- the list ---------------------------------------------------------

    def _on_changed(self, _service, project_uuid: str) -> None:
        if project_uuid in ('', self.page.project.uuid):
            self.reload()

    def show_sound(self, uuid: str) -> None:
        """Another sound is asked for, the window being open."""
        self._uuid = uuid
        self.reload(again=True)

    def reload(self, again: bool = False) -> None:
        """What is to check, as it is now; the sound shown stays."""
        self._view = Overview(self.page.db, self.page.project.id)
        waiting = self._view.waiting()
        # One already decided, or fine, can still be looked at.
        if self._uuid and self._uuid not in waiting and again and \
                self._view.sound(self._uuid) is not None:
            waiting.insert(0, self._uuid)
        busy = self.service.busy(self.page.project)
        self.heading.set_subtitle(' · '.join(filter(None, (
            ngettext('%d sound', '%d sounds', len(waiting)) % len(waiting)
            if waiting else '',
            _('listening to the others…') if waiting and busy else ''))))
        self._say_nothing(busy)
        rows = [(u, summary(p) if (p := self._view.problems(u)) else '',
                 self._view.covered(u)) for u in waiting]
        self.stack.set_visible_child_name('sounds' if rows else 'nothing')
        if rows == getattr(self, '_rows', None) and not again:
            return
        self._rows = rows
        self._filling = True
        self.list.remove_all()
        for uuid, said, covered in rows:
            self.list.append(self._row(uuid, said, covered))
        self._filling = False
        if not rows:
            self._uuid = ''
            self._stop()
            return
        index = waiting.index(self._uuid) if self._uuid in waiting else 0
        # Others were heard meanwhile: what plays goes on.
        self._filling = not again and self._shown == self._as_now(
            waiting[index])
        self.list.select_row(self.list.get_row_at_index(index))
        self._filling = False

    def _say_nothing(self, busy: bool) -> None:
        """What the window shows without a sound to check."""
        if busy:
            left = len(self.service.todo(self.page.project))
            self.nothing.set_icon_name('audio-volume-high-symbolic')
            self.nothing.set_title(_('Listening to the sounds…'))
            self.nothing.set_description(ngettext(
                '%d left. It will be shown here if it has a problem.',
                '%d left. Those with a problem will be shown here.',
                left) % left)
            return
        if not self.service.ready():
            self.nothing.set_icon_name('dialog-information-symbolic')
            self.nothing.set_title(_('The sounds cannot be checked'))
            self.nothing.set_description(
                _('ffmpeg and numpy are needed (python3-numpy)'))
            return
        self.nothing.set_icon_name('object-select-symbolic')
        self.nothing.set_title(_('Nothing left to check'))
        self.nothing.set_description(
            _('The sounds heard have no problem, or you have decided for '
              'each of them.'))

    def _as_now(self, uuid: str) -> tuple:
        return (uuid, self._view.problems(uuid), self._view.others(uuid),
                self._view.state(uuid))

    def _row(self, uuid: str, said: str, covered: bool) -> Gtk.ListBoxRow:
        media = self._view.media[uuid]
        problems = self._view.problems(uuid)
        box = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8)
        box.append(Gtk.Image(
            icon_name=ICONS[problems[0].kind] if problems
            else 'object-select-symbolic',
            css_classes=['sound-icon'] if problems else []))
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
        row.uuid = uuid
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
        media = self._view.media[uuid]
        sound = self._view.sound(uuid)
        problems = self._view.problems(uuid)
        path = self._path(uuid)
        self.detail.append(Gtk.Label(
            label=who(self.page, media), xalign=0, wrap=True,
            css_classes=['title-2']))
        self.detail.append(Gtk.Label(
            label=' · '.join(filter(None, (
                Path(media.rel_path).name, moment(media), media.place,
                duration_text(sound.duration)))),
            xalign=0, wrap=True, css_classes=['dim-label']))
        self.wave = SoundWave(seek=self._play if path else None)
        self.wave.show_sound(self.page.db.levels(uuid), sound, problems)
        self.detail.append(self.wave)

        if path is not None:
            self._player = Player(path, self._heard, self._playing)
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
            start = listen_from(problems[0].spans[0]) if problems else 0.0
            self._from: float | None = start    # the first time it plays
            self._heard(start)
        else:
            self.detail.append(Gtk.Label(
                label=_('This file is not on this computer: it cannot be '
                        'played here.'),
                xalign=0, wrap=True, css_classes=['warning']))

        group = Adw.PreferencesGroup()
        for problem in problems:
            self._add_problem(group, problem, sound, path is not None)
        others = self._view.others(uuid)
        self._add_others(group, others, problems)
        self.detail.append(group)
        self._add_actions(media, others, problems)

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
                title=_('%s recorded the same moment') % name,
                subtitle=(_('Its sound is good there: the two waves match')
                          if good else
                          _('It does not replace this one everywhere')
                          if problems else _('The two waves match')))
            row.add_prefix(Gtk.Image(
                icon_name='object-select-symbolic' if good
                else 'dialog-information-symbolic',
                css_classes=['success'] if good else ['dim-label']))
            path = self._path(media.uuid)
            if path is not None and self._player is not None:
                button = Gtk.ToggleButton(
                    label=_('Compare'), valign=Gtk.Align.CENTER,
                    tooltip_text=_('Hear this one instead, at the same '
                                   'moment'))
                button.connect('toggled', self._on_compare, path, offset)
                row.add_suffix(button)
                self._switches.append(button)
            group.add(row)
        if others or not problems:
            return
        near = self._view.by_clock(self._uuid)
        if near:
            names = ', '.join(Path(m.rel_path).name for m in near[:3])
            title = _('No other recording of this moment')
            said = ngettext(
                '%s was recording around then, but its sound does not '
                'match', '%s were recording around then, but their sound '
                'does not match', len(near)) % names
            if problems[0].kind == 'silent':    # nothing to compare
                title = _('Perhaps another recording of this moment')
                said = ngettext(
                    '%s was recording around then: a silent file cannot '
                    'be compared', '%s were recording around then: a '
                    'silent file cannot be compared', len(near)) % names
        else:
            title = _('No other recording of this moment')
            said = _('Nothing else was recording around then')
        row = Adw.ActionRow(title=title, subtitle=said, use_markup=False)
        row.add_prefix(Gtk.Image(icon_name='dialog-information-symbolic',
                                 css_classes=['dim-label']))
        group.add(row)

    def _add_actions(self, media: Media, others, problems) -> None:
        def add(label: str, action, *classes: str) -> None:
            button = Gtk.Button(label=label, css_classes=['pill', *classes])
            button.connect('clicked', lambda _b: action())
            self.actions.append(button)

        if self._view.state(media.uuid):
            add(_('Check it again'), lambda: self._decide(''))
            return
        if not problems:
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
        uuid = self._uuid
        if state:
            toast = Adw.Toast(title=_('No longer to check'),
                              button_label=_('Undo'))
            toast.connect('button-clicked', lambda _t: (
                self.service.decide(self.page.project, uuid, ''),
                self.show_sound(uuid)))
            self.toasts.add_toast(toast)
        self.service.decide(self.page.project, uuid, state)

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
        length = self._view.sound(self._uuid).duration
        self.clock.set_label(f'{duration_text(seconds)} / '
                             f'{duration_text(length)}')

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
