# derush_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Derush: the videos and sounds of a reportage sorted one at a time, with
the keys. Each is kept or rejected, all of it or some passages, with
markers, a category and tags (see `derush_player`); nothing is edited
here. What was kept then goes to DaVinci Resolve Studio (see
`resolve_rushes`)."""

from __future__ import annotations

import threading
from datetime import date
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from . import derush_send, rushes, speed_stream
from .dates import format_date
from .db import AUDIO, VIDEO, Media, MediaRush
from .derush_browse import Reel, ScopePopover
from .derush_player import ShotPage
from .derush_widgets import TAG_KEYS, digit_of, with_key
from .rushes import KEPT, LEFT, Rush, Said, Shift
from .sound_service import Overview
from .textutils import fold
from .transcription_service import Job
from .widgets import confirm, follow


def N_(text: str) -> str:     # translated when shown
    return text


LEAST = 960                 # half of a usual screen
TIGHT = 1300                # under it, all the text takes some room
WHOLE = ('', '')            # the scope: all the reportage
SEE = 'see'                 # only those nothing was decided for
SOMEONE = -1                # the scope: who asked for anonymity
STEPS_BACK = 200            # that can be undone
KEYS = (
    ('P', N_('Keep')), ('X', N_('Reject')),
    ('↑ ↓', N_('Previous, next')), ('Space', N_('Play')),
    ('← →', N_('One frame')), ('⇧ ← →', N_('One second')),
    ('Ctrl ← →', N_('Start, end')),
    ('J L', N_('Five seconds')), ('I O', N_('In, out')),
    ('M', N_('Marker')), ('⌫', N_('Remove what is here')),
    ('G', N_('Day, place, person')), ('C', N_('Category')),
    ('1 … 9', N_('Tags')), ('T', N_('Another tag')),
    ('W', N_('All the text')), ('⇧ ↑ ↓', N_('Sentences')),
    ('⏎', N_('Keep the sentence')), ('S', N_('Speed')), ('Z', N_('Undo')),
    ('F', N_('Full screen')))


class DerushWindow(Adw.Window):
    """The rushes of a project, one at a time."""

    __gtype_name__ = 'CarnetDerushWindow'

    def __init__(self, page):
        # A window of its own, as the Story wall.
        super().__init__(title=_('Derush'), default_width=1400,
                         default_height=900,
                         application=page.window.get_application(),
                         css_classes=['lighttable-window', 'derush-window'])
        self.page, self.db = page, page.db
        self.app = page.window.get_application()
        self.app.guard.watch(self)
        self.set_size_request(LEAST, 560)
        self.items: dict = {}
        self.unveiled: set[str] = set()
        self._rushes: dict[str, Rush] = {}
        self._said: dict[str, list[Said]] = {}  # read once
        self.scope: tuple[str, object] | None = None
        self.order: list[str] = []          # of the scope, by time
        self.only = ''              # SEE, KEPT or LEFT; '': all of them
        self._undo: list[tuple] = []
        self._tags: list[str] = []          # on the keys, never moved
        self.tight = False
        self.reading = False                # all the text is seen
        self.shot: ShotPage | None = None
        self._sending = self._changing = False
        self.transcribed: set[str] = set()

        self.subtitle = Gtk.Label(ellipsize=Pango.EllipsizeMode.END,
                                  css_classes=['caption', 'dim-label'])
        header = Adw.HeaderBar(title_widget=self._counts(),
                               css_classes=['lighttable-header'])
        self.scope_name = Gtk.Label(ellipsize=Pango.EllipsizeMode.END,
                                    max_width_chars=24)
        name = with_key('', 'G')
        name.prepend(self.scope_name)
        self.scope_button = Gtk.MenuButton(
            child=name, always_show_arrow=True,
            focus_on_click=False)
        self.scope_button.set_create_popup_func(
            lambda button: button.set_popover(self._scopes()))
        header.pack_start(self.scope_button)
        self.speed = 1.0
        self.speeds = Adw.ToggleGroup(halign=Gtk.Align.CENTER,
                                      visible=speed_stream.available())
        for speed in speed_stream.SPEEDS:
            self.speeds.add(Adw.Toggle(name=f'{speed:g}',
                                       label=f'{speed:g}×'))
        self.speeds.set_active_name('1')
        self.speeds.connect('notify::active-name', lambda group, _p:
                            self._on_speed(group.get_active_name()))
        self.more = Gtk.MenuButton(
            icon_name='view-more-symbolic', tooltip_text=_('Speed, keys'),
            popover=self._keys(), focus_on_click=False)
        self.send = Gtk.Button(label=_('Send to Resolve'),
                               focus_on_click=False)
        self.send.connect('clicked', lambda _b: self._ask_send())
        header.pack_end(self.more)
        header.pack_end(self.send)
        for button in (self.scope_button, self.more, self.send):
            button.add_css_class('flat')
            button.add_css_class('derush-top')

        self.room = Adw.Bin()
        self.stack = Gtk.Stack()
        self.reel = Reel(self)
        sorting = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.room.set_vexpand(True)
        sorting.append(self.room)
        sorting.append(self.reel)
        self.stack.add_named(sorting, 'shot')
        self.stack.add_named(Adw.StatusPage(
            icon_name='camera-video-symbolic',
            title=_('No video or sound yet')), 'nothing')
        self.toasts = Adw.ToastOverlay(child=self.stack)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        self.set_content(view)
        small = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(
            f'max-width: {TIGHT}px'))
        small.connect('apply', lambda _b: self._fit(True))
        small.connect('unapply', lambda _b: self._fit(False))
        self.add_breakpoint(small)
        if page.sounds is not None:
            follow(self, page.sounds, 'changed', lambda *_a: self.reload())
        if self.app.transcriber is not None:
            follow(self, self.app.transcriber, 'finished',
                   lambda _s, uuid, error: self._on_words(uuid, error))
            follow(self, self.app.transcriber, 'progress',
                   lambda *_a: self._on_progress())
        key = Gtk.EventControllerKey(
            propagation_phase=Gtk.PropagationPhase.CAPTURE)
        key.connect('key-pressed', self._on_key)
        self.add_controller(key)
        self.connect('close-request', self._on_close)
        # The project's window closed: this one too.
        self._leaving = page.connect('unrealize', lambda _p: self.close())
        self.reload()

    # -- what is chosen ---------------------------------------------------

    def rush(self, uuid: str) -> Rush:
        return self._rushes.setdefault(uuid, Rush())

    def state(self, uuid: str) -> str:
        return rushes.state_of(self.items[uuid].media,
                               self._rushes.get(uuid))

    def save(self, uuid: str) -> None:
        rush = self.rush(uuid)
        self.db.save_rush(MediaRush(
            None, self.page.project.id, uuid, rush.state,
            rushes.dump(rush)))

    def choose(self, uuid: str, passages: list[tuple[float, float]]
               ) -> None:
        """Its passages. One more, and what was rejected is so no longer:
        it is kept (see `rushes.state_of`)."""
        rush, before = self.rush(uuid), self.state(uuid)
        if rush.state == LEFT and len(passages) >= len(rush.passages) \
                and passages != rush.passages:
            rush.state = ''
        rush.passages = passages
        self.save(uuid)
        now = self.state(uuid)
        if now != before:
            self.say()

    def keep(self, uuid: str, start: float, end: float) -> None:
        """A sentence kept from its transcript."""
        self.remember(uuid)
        self.choose(uuid, rushes.keep(self.rush(uuid).passages, start, end))
        if self.shot is not None and self.shot.uuid == uuid:
            self.shot.refresh()

    def settle(self, state: str) -> None:
        """Keep or reject what is seen, then the next one, as ↓."""
        page = self.shot
        if page is None:
            return
        self.remember(page.uuid)
        if state == KEPT:
            page.finish()
        page.rush.state = state
        self.save(page.uuid)
        following = self.beside(1)
        if following:
            self.open(following)
        else:
            page.refresh()
            self.say()

    def turn(self, by: int) -> None:
        """What was taken before or after, whatever was chosen: nothing is
        decided."""
        uuid = self.beside(by)
        if uuid:
            self.open(uuid)

    def beside(self, by: int, uuid: str = '') -> str:
        """The one before or after this one, or what is seen."""
        uuid = uuid or (self.shot.uuid if self.shot is not None else '')
        if uuid not in self.order:
            return ''
        index = self.order.index(uuid) + by
        return self.order[index] if 0 <= index < len(self.order) else ''

    def _to_see(self, uuid: str = '') -> str:
        """The next nothing was decided for, after this one, then from the
        start."""
        after = self.order.index(uuid) + 1 if uuid in self.order else 0
        return next((u for u in self.order[after:] + self.order[:after]
                     if not self.state(u)), '')

    # -- its category and its tags ----------------------------------------

    def _change(self, uuid: str, change) -> None:
        """A field of a media, saved as the panel of Media does."""
        item = self.items[uuid]
        self.remember(uuid)
        self._changing = True       # it comes back by `reload`
        try:
            self.page.renew([item])
            change(item.media)
            self.page.save([item])
        finally:
            self._changing = False
        if self.shot is not None and self.shot.uuid == uuid:
            self.shot.show_about()

    def set_category(self, uuid: str, category: str) -> None:
        """This one; none when it was."""
        self._change(uuid, lambda media: setattr(
            media, 'category',
            '' if media.category == category else category))

    def set_tag(self, uuid: str, tag: str) -> None:
        """Given, or taken away when it was."""
        tag = ' '.join(tag.split())
        if not tag:
            return
        name = next((t for t in self.known_tags() if fold(t) == fold(tag)),
                    tag)

        def change(media: Media) -> None:
            without = [t for t in media.tags if fold(t) != fold(name)]
            media.tags = without if len(without) < len(media.tags) \
                else [*media.tags, name]
        self._change(uuid, change)

    def known_tags(self) -> list[str]:
        """The tags of the reportage; the first nine have their key. Those
        most used come first, then none ever moves: a key is always the
        same tag while the window is open."""
        known = {fold(tag) for tag in self._tags}
        for tag in self.db.media_tags_by_use(self.page.project.id):
            if fold(tag) not in known:
                known.add(fold(tag))
                self._tags.append(tag)
        return self._tags

    # -- undoing ----------------------------------------------------------

    def remember(self, uuid: str) -> None:
        """How a media is now, before something of it is changed."""
        rush, media = self.rush(uuid), self.items[uuid].media
        now = (uuid, rush.state, tuple(rush.passages), tuple(
            (m.at, m.name) for m in rush.markers), media.category,
            tuple(media.tags))
        if not self._undo or self._undo[-1] != now:
            self._undo = [*self._undo[-STEPS_BACK:], now]
        if self.shot is not None:
            self.shot.show_undo()

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    def undo(self) -> None:
        """The last thing chosen, wherever it was."""
        if self.shot is not None and self.shot.begun is not None:
            self.shot.begun = None      # an I, without its O yet
            self.shot.refresh()
            return
        while self._undo:
            uuid, state, passages, markers, category, tags = \
                self._undo.pop()
            if uuid not in self.items:
                continue
            rush, media = self.rush(uuid), self.items[uuid].media
            said = (rush.state, tuple(rush.passages), tuple(
                (m.at, m.name) for m in rush.markers))
            about = media.category, tuple(media.tags)
            if said == (state, passages, markers) and \
                    about == (category, tags):
                continue            # nothing came of it
            if said != (state, passages, markers):
                rush.state, rush.passages = state, list(passages)
                rush.markers = [rushes.Marker(*m) for m in markers]
                self.save(uuid)
            if about != (category, tags):
                def change(media: Media) -> None:
                    media.category, media.tags = category, list(tags)
                self._change(uuid, change)
                self._undo.pop()    # undoing is not undone
            break
        else:
            uuid = ''
        if uuid and (self.shot is None or self.shot.uuid != uuid):
            self.open(uuid)
        elif self.shot is not None:
            self.shot.refresh()
            self.shot.show_about()
            self.say()
        if self.shot is not None:
            self.shot.show_undo()

    # -- what is known of them --------------------------------------------

    def marker_names(self) -> list[str]:
        """The names given in the reportage, in the order of the days."""
        found = [(self.items[uuid].media.captured_at, uuid)
                 for uuid in self._rushes if uuid in self.items]
        return list(dict.fromkeys(
            marker.name for _when, uuid in sorted(found)
            for marker in self._rushes[uuid].markers if marker.name))

    def path_of(self, uuid: str) -> Path | None:
        item = self.items.get(uuid)
        path = item.path if item is not None else None
        return path if path is not None and path.is_file() else None

    def rate_of(self, uuid: str) -> float:
        videos = self.page.videos
        found = videos.found(self.page.project).get(uuid) \
            if videos is not None else None
        return found.rate if found is not None and found.rate else 25.0

    def shape(self, uuid: str) -> float:
        """The width of a video for a height of 1, as it is seen."""
        item, videos = self.items[uuid], self.page.videos
        found = videos.found(self.page.project).get(uuid) \
            if videos is not None else None
        if found is not None and found.width and found.height:
            return found.width / found.height
        seen = item.texture
        return seen.get_intrinsic_width() / seen.get_intrinsic_height() \
            if seen is not None and seen.get_intrinsic_height() else 9 / 16

    def mate_of(self, uuid: str):
        """(media, offset) of the recorder that heard the same moment."""
        media = self.items[uuid].media
        if media.kind != VIDEO:
            return None
        return next(((other, offset) for other, offset, _good
                     in self.view.others(uuid) if other.kind == AUDIO
                     and other.uuid in self.items), None)

    def said(self, uuid: str) -> list[Said]:
        """What is said in a media, at its own times: from its transcript,
        else from that of the recorder that heard the same."""
        found = self._said.get(uuid)
        if found is None:
            found = self._transcribed_as(uuid)
            mate = None if found else self.mate_of(uuid)
            if mate is not None:
                other, offset = mate
                found = rushes.beside(
                    self._transcribed_as(other.uuid),
                    self.rush(uuid).shifts.get(other.uuid)
                    or Shift(offset),
                    self.items[uuid].media.duration or 0.0)
            self._said[uuid] = found
        return found

    def _transcribed_as(self, uuid: str) -> list[Said]:
        said = self.db.transcript(uuid)
        if said is None:
            return []
        parts, version = said.parts(), said.translated()
        others = version[1] if version is not None and \
            version[0] == self._reader() != said.language \
            else [''] * len(parts)
        return [
            Said(start / 1000, max(end, start + 1) / 1000, text.strip(),
                 who_says, other.strip())
            for (start, end, text), who_says, other in zip(
                parts, self.speaker_names(said), others) if text.strip()]

    # -- the translation, and the speed -----------------------------------

    def _reader(self) -> str:
        service = self.app.transcriber
        return service.reader_language if service is not None else ''

    def words_job(self, uuid: str) -> tuple[Media, bool, Job | None] | None:
        """What can be done for what is said in a media: (it or the
        recorder beside it, to write it or else to translate it, how far
        it is). None: nothing."""
        service, item = self.app.transcriber, self.items.get(uuid)
        if service is None or item is None:
            return None
        media, said = item.media, self.db.transcript(uuid)
        mate = self.mate_of(uuid) if said is None else None
        if mate is not None:
            media, said = mate[0], self.db.transcript(mate[0].uuid)
        job = service.jobs.get(media.uuid)
        if said is None:
            sound = self.view.sound(media.uuid)     # None: not known yet
            return (media, True, job) if job is not None or (
                (sound is None or sound.tracks and not sound.silent)
                and self.path_of(media.uuid) is not None) else None
        reader, version = self._reader(), said.translated()
        if said.language in ('', reader) or \
                version is not None and version[0] == reader:
            return None
        return media, False, job

    def ask_words(self, uuid: str) -> None:
        """Written or translated, in the background."""
        found, service = self.words_job(uuid), self.app.transcriber
        if found is None or found[2] is not None:
            return
        media, write, _job = found
        missing = service.ready() if write else service.translation_ready()
        if missing:
            self.toast(missing)
        elif write:
            service.start(media, self.path_of(media.uuid))
        else:
            service.translate(media, self.db.transcript(media.uuid))

    def _on_words(self, uuid: str, error: str) -> None:
        """What is said is read again, what plays goes on."""
        said = self.db.transcript(uuid) if uuid in self.items else None
        if error:
            self.toast(error)
        elif said is not None and not said.parts():
            self.toast(_('Nothing said here'))
        self.reload()
        if self.shot is not None:
            self.shot.show_words()

    def _on_progress(self) -> None:
        if self.shot is not None:
            self.shot.words_button.offer(self.shot.uuid)

    def next_speed(self) -> None:
        speeds = speed_stream.SPEEDS
        speed = speeds[(speeds.index(self.speed) + 1) % len(speeds)]
        self.speeds.set_active_name(f'{speed:g}')
        self.toast(f'{speed:g}×')

    def _on_speed(self, name: str) -> None:
        speed = next(s for s in speed_stream.SPEEDS if f'{s:g}' == name)
        if speed == self.speed:
            return
        self.speed = speed
        (self.more.remove_css_class if speed == 1.0
         else self.more.add_css_class)('derush-fast')
        if self.shot is not None:
            self.shot.on_speed()

    def _keys(self) -> Gtk.Popover:
        """The speed, the whole screen, and what each key does."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                      margin_top=8, margin_bottom=8, margin_start=8,
                      margin_end=8)
        box.append(self.speeds)
        grid = Gtk.Grid(column_spacing=16, row_spacing=6)
        for row, (key, text) in enumerate(KEYS):
            half = (len(KEYS) + 1) // 2
            grid.attach(Gtk.Label(label=key, xalign=1, css_classes=[
                'dim-label', 'numeric']), row // half * 2, row % half, 1, 1)
            grid.attach(Gtk.Label(label=_(text), xalign=0),
                        row // half * 2 + 1, row % half, 1, 1)
        box.append(grid)
        return Gtk.Popover(child=box)

    def speaker_names(self, said) -> list[str]:
        """Who says each sentence; not someone who asked for
        anonymity."""
        hidden = self.db.anonymous_people()
        secret = {fold(r['name']) for r in self.db.list_people()
                  if r['id'] in hidden}
        names = [said.speaker_of(i) for i in range(len(said.parts()))]
        return [_('Anonymous') if name and fold(name) in secret else name
                for name in names]

    # -- the page ---------------------------------------------------------

    def reload(self) -> None:
        """The media and what was chosen, as they are now."""
        if self._changing:
            return
        project = self.page.project
        self.items = {i.media.uuid: i for i in self.page.items()
                      if i.media.kind in (VIDEO, AUDIO)}
        fresh = {r.media_uuid: rushes.parse(r.content, r.state)
                 for r in self.db.rushes(project.id)}
        self.view = Overview(self.db, project.id,
                             [i.media for i in self.items.values()])
        if self.shot is not None and self.shot.uuid in self.items:
            fresh[self.shot.uuid] = self.shot.rush      # it goes on
        self._rushes, self._said = fresh, {}
        # Listened to and nothing was said: a shot like the others.
        self.transcribed = {
            uuid for uuid in self.db.transcribed(project.id)
            if (said := self.db.transcript(uuid)) and said.parts()}
        # A video is, when the recorder beside it was.
        self.transcribed |= {
            uuid for uuid in self.items if uuid not in self.transcribed
            and (mate := self.mate_of(uuid)) is not None
            and mate[0].uuid in self.transcribed}
        # The recorder of an interview is heard with it, not after it.
        mates = {
            mate[0].uuid for uuid, item in self.items.items()
            if rushes.is_interview(item.media, self.transcribed)
            and (mate := self.mate_of(uuid)) is not None}
        self.all = sorted(
            (u for u in self.items if u not in mates),
            key=lambda u: (not self.items[u].media.day,
                           self.items[u].media.captured_at,
                           self.items[u].media.rel_path))
        if self.scope is None:      # the last day with some to see
            days = sorted({self.items[u].media.day or '' for u in self.all
                           if not self.state(u)}, reverse=True)
            self.scope = ('day', days[0]) if days and days[0] else WHOLE
        if not any(self._in(self.scope, u) for u in self.all):
            self.scope = WHOLE
        self.order = self._listed(set(self.order))
        self.stack.set_visible_child_name('shot' if self.all else 'nothing')
        if self.shot is not None and self.shot.uuid in self.items:
            self.shot.refresh()
            self.shot.show_about()
            self.say()
        elif self.order:
            self.open(self._to_see() or self.order[0])
        else:
            self._leave()
            self.say()

    def _in(self, scope: tuple[str, object], uuid: str) -> bool:
        kind, value = scope
        media = self.items[uuid].media
        if kind == 'day':
            return (media.day or '') == value
        if kind == 'place':
            return media.place == value
        if kind == 'person':
            if value == SOMEONE:
                return bool(set(media.people)
                            & self.db.anonymous_people())
            return value in media.people
        return True

    def scopes(self) -> list[tuple[str, list[tuple[tuple, str]]]]:
        """What can be sorted at once: (heading, [(scope, its name)])."""
        media = [self.items[u].media for u in self.all]
        hidden, names = self.db.anonymous_people(), self.page.people_names()
        people = {p for m in media for p in m.people}
        found = [
            (_('Days'), [(('day', d), format_date(date.fromisoformat(d))
                          if d else _('No date'))
                         for d in sorted({m.day or '' for m in media},
                                         key=lambda d: (not d, d))]),
            (_('Places'), [(('place', p), p) for p in sorted(
                {m.place for m in media if m.place}, key=fold)]),
            (_('People'), [(('person', p), names[p]) for p in sorted(
                (p for p in people if p in names and p not in hidden),
                key=lambda p: fold(names[p]))] + (
                    [(('person', SOMEONE), _('Anonymous'))]
                    if people & hidden else []))]
        return [('', [(WHOLE, _('Whole reportage'))]),
                *[(title, rows) for title, rows in found if rows]]

    def _scopes(self) -> Gtk.Popover:
        def told(scope: tuple, name: str) -> tuple:
            found = [u for u in self.all if self._in(scope, u)]
            return scope, name, len(found), sum(
                not self.state(u) for u in found)
        (_none, [whole]), *kinds = self.scopes()
        return ScopePopover(told(*whole), [
            (title, [told(*one) for one in rows]) for title, rows in kinds],
            self.scope, self.show_scope)

    def show_scope(self, scope: tuple[str, object]) -> None:
        self.scope, self.only = scope, ''
        self.order = self._listed()
        self.open(self._to_see() or self.order[0])

    def show_only(self, only: str) -> None:
        """All of them, or those of one state now: one that is decided
        then stays in the row."""
        self.only = only
        self.order = self._listed()
        if self.shot is not None and self.shot.uuid in self.order:
            self.say()
        elif self.order:
            self.open(self.order[0])

    def _listed(self, beside: set[str] = frozenset()) -> list[str]:
        """Those of the scope, by time, and among them of the state asked;
        `beside`: those that stay whatever it is."""
        return [u for u in self.all if self._in(self.scope, u) and (
            not self.only or u in beside
            or (self.state(u) or SEE) == self.only)]

    def open(self, uuid: str) -> None:
        """Seen in the window; it waits to be played."""
        if self.shot is not None and self.shot.uuid == uuid:
            self.say()
            return
        if uuid not in self.order:      # undone elsewhere
            self.only = ''
            if not self._in(self.scope, uuid):
                self.scope = WHOLE
            self.order = self._listed()
            if uuid not in self.order:
                return
        self._leave()
        self.shot = ShotPage(self, uuid)
        self.room.set_child(self.shot)
        self.set_focus(None)
        self.say()
        self._get_ready(uuid)

    def _leave(self) -> None:
        page, self.shot = self.shot, None
        if page is not None:
            page.close()
            self.room.set_child(None)

    def _get_ready(self, uuid: str) -> None:
        """How the next ones are to be played, known before it is asked."""
        at = self.order.index(uuid)
        paths = []
        for one in self.order[at:at + 4]:
            self.page.loader.request(self.items[one])
            if self.items[one].media.kind == VIDEO and \
                    (path := self.path_of(one)) is not None:
                paths.append(path)
        threading.Thread(target=lambda: [
            speed_stream.is_deep(path) for path in paths],
            daemon=True).start()

    def _counts(self) -> Gtk.Widget:
        """How many shots, and of each state: a click shows only those."""
        self.counts: dict[str, Gtk.Button] = {}
        line = Gtk.Box(halign=Gtk.Align.CENTER, spacing=6)
        for only in ('', SEE, KEPT, LEFT):
            button = Gtk.Button(focus_on_click=False)
            button.connect('clicked', lambda _b, o=only: self.show_only(o))
            self.counts[only] = button
            line.append(button)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      valign=Gtk.Align.CENTER)
        box.append(line)
        box.append(self.subtitle)
        return box

    def say(self) -> None:
        """What is sorted, what is left, and what can be sent."""
        self.scope_name.set_label(next(
            (name for _title, rows in self.scopes() for scope, name in rows
             if scope == self.scope), _('Whole reportage')))
        states = [self.state(u) for u in self.all if self._in(self.scope, u)]
        for only, text, count in (
                ('', ngettext('%d shot', '%d shots', len(states)),
                 len(states)),
                (SEE, _('%d left'), states.count('')),
                (KEPT, _('%d kept'), states.count(KEPT)),
                (LEFT, _('%d rejected'), states.count(LEFT))):
            button = self.counts[only]
            button.set_label(text % count)
            button.set_visible(bool(count) or only == self.only)
            button.set_css_classes([
                'flat', 'derush-tag', *(['on'] if only == self.only else [])])
        self.subtitle.set_label(self.shot.subtitle if self.shot else '')
        self.send.set_visible(any(self.state(u) == KEPT for u in self.items))
        self.reel.refresh(self.order, self.shot.uuid if self.shot else '')

    # -- to Resolve -------------------------------------------------------

    def _ask_send(self) -> None:
        hidden = sum(self.items[u].media.veiled for u in self.items
                     if self.state(u) == KEPT)
        if hidden:
            confirm(self, ngettext('%d of them is hidden',
                                   '%d of them are hidden', hidden) % hidden,
                    _('Hidden only in Carnet: seen as they are in Resolve.'),
                    _('Go on'), self._send)
        else:
            self._send()

    def _send(self) -> None:
        if self._sending:
            return
        self._sending = True
        self.send.set_sensitive(False)
        gathered = derush_send.gather(self)
        task = self.app.activity.add(_('Sending to DaVinci Resolve'))

        def work() -> None:
            told = derush_send.send(gathered)
            GLib.idle_add(finished, told)

        def finished(told: derush_send.Told) -> bool:
            task.finish()
            self._sending = False
            self.send.set_sensitive(True)
            if told.explain:
                dialog = Adw.AlertDialog(heading=_('Open DaVinci Resolve'),
                                         body=told.explain)
                dialog.add_response('ok', _('OK'))
                dialog.present(self)
            else:
                self.toast(told.text)
            return GLib.SOURCE_REMOVE
        threading.Thread(target=work, daemon=True).start()

    # -- the window -------------------------------------------------------

    def toast(self, text: str) -> None:
        self.toasts.add_toast(Adw.Toast(title=text, use_markup=False,
                                        timeout=3))

    def _toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def _on_key(self, _controller, keyval, code, state) -> bool:
        if isinstance(self.get_focus(), Gtk.Editable) or \
                self.get_visible_dialog() is not None:
            return Gdk.EVENT_PROPAGATE
        lower = Gdk.keyval_to_lower(keyval)
        if state & Gdk.ModifierType.CONTROL_MASK and lower == Gdk.KEY_z:
            self.undo()
            return Gdk.EVENT_STOP
        if state & Gdk.ModifierType.CONTROL_MASK and self.shot is not None \
                and not self.shot.choosing and lower in (
                    Gdk.KEY_Left, Gdk.KEY_Right):
            self.shot.seek(0.0 if lower == Gdk.KEY_Left
                           else self.shot.length)
            return Gdk.EVENT_STOP
        if state & (
                Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return Gdk.EVENT_PROPAGATE
        if self.shot is not None and self.shot.choosing:
            return self.shot.on_choosing(keyval, code)
        if self.scope_button.get_active() or self.more.get_active():
            return Gdk.EVENT_PROPAGATE      # the arrows are theirs
        digit = digit_of(keyval, code)
        if digit is not None and self.shot is not None:
            known = self.known_tags()[:TAG_KEYS]
            if 1 <= digit <= len(known):
                self.set_tag(self.shot.uuid, known[digit - 1])
            return Gdk.EVENT_STOP
        if keyval == Gdk.KEY_Escape and self.reading:
            self.read(False)
            return Gdk.EVENT_STOP
        action = {
            Gdk.KEY_F11: self._toggle_fullscreen,
            Gdk.KEY_f: self._toggle_fullscreen,
            Gdk.KEY_z: self.undo,
            Gdk.KEY_g: self.scope_button.popup,
            Gdk.KEY_w: lambda: self.read(not self.reading),
            Gdk.KEY_s: self.next_speed if speed_stream.available()
            else lambda: None,
            Gdk.KEY_Escape: self.unfullscreen if self.is_fullscreen()
            else self.close}.get(lower)
        if action is not None:
            action()
            return Gdk.EVENT_STOP
        if self.shot is not None:
            return self.shot.on_key(
                keyval, bool(state & Gdk.ModifierType.SHIFT_MASK))
        return Gdk.EVENT_PROPAGATE

    def read(self, on: bool) -> None:
        """All that is said beside the picture, or its sentence only."""
        self.reading = on
        if self.shot is not None:
            self.shot.show_reading()

    def _fit(self, tight: bool) -> None:
        self.tight = tight
        if self.shot is not None:
            self.shot.show_reading()

    def _on_close(self, _window) -> bool:
        if self._leaving:
            self.page.disconnect(self._leaving)
            self._leaving = 0
        self._leave()
        return Gdk.EVENT_PROPAGATE
