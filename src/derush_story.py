# derush_story.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The « Story » tab of Derush: what was kept, dragged in the order it is
told, in parts; the shots dropped on a voice or a sound are seen over
it. On the right, the story plays, and in its frame what is chosen, which
is made shorter there; under, what is not in the story yet. Several
stories can be made (see `story`)."""

from __future__ import annotations

from dataclasses import dataclass
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from . import rushes, story
from .db import AUDIO, VIDEO, Story
from .derush_teller import Teller
from .derush_widgets import Strip, WordsButton
from .media import duration_text
from .panel_widgets import small_picture
from .rushes import KEPT
from .story import Part, Piece, Shot
from .widgets import ask_name, clear_box, confirm, veil, wrap_box

THUMB = (112, 62)
CARD = (122, 74)
UPRIGHT = (60, 74)
SENTENCE = 236
SIDES = ((1200, 400), (900, 320), (0, 236))     # by the window's width
PEOPLE = 4                  # in the filter, those heard the most
COLOURS = 6                 # see .story-who-0…
AROUND = 3.0                # seconds shown around the piece, to lengthen
UNDO = 100


@dataclass
class Kept:
    """A passage kept in the days."""

    shot: Shot
    number: int = 0             # when its file has several
    voice: bool = False
    who: str = ''
    text: str = ''
    other: str = ''             # translated


def translation(text: str, lines: int) -> Gtk.Label:
    return Gtk.Label(label=text, xalign=0, wrap=True, lines=lines,
                     wrap_mode=Pango.WrapMode.WORD_CHAR,
                     ellipsize=Pango.EllipsizeMode.END, tooltip_text=text,
                     css_classes=['derush-translated'])


class Lanes(Gtk.Grid):
    """The shots seen over a sound, at their lengths, above its wave."""

    __gtype_name__ = 'CarnetStoryLanes'
    UNITS = 60                  # the whole length

    def __init__(self, page: StoryPage, piece: Piece):
        super().__init__(column_homogeneous=True, row_spacing=3,
                         hexpand=True, margin_top=6)
        at = 0
        for start, shot in story.covers(piece):
            until = max(at + 1, min(self.UNITS, round(
                self.UNITS * (start + shot.length) / piece.length)))
            if at < self.UNITS:
                self.attach(self._block(page, shot), at, 0, until - at, 1)
            at = until
        if at < self.UNITS:         # then what the sound itself shows
            self.attach(self._block(page, piece), at, 0, self.UNITS - at, 1)
        wave = Strip(18)
        wave.set_can_target(False)
        wave.show_media(piece.length,
                        [(page.db.levels(piece.media), -piece.start)])
        self.attach(wave, 0, 1, self.UNITS, 1)

    @staticmethod
    def _block(page: StoryPage, shot: Shot) -> Gtk.Widget:
        block = Gtk.Overlay(
            child=Gtk.Box(height_request=30), overflow=Gtk.Overflow.HIDDEN,
            css_classes=['story-block'])
        item = page.window.items.get(shot.media)
        if item is None or item.media.kind != VIDEO:
            block.add_css_class('empty')
            return block
        page.window.page.loader.request(item)
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER,
                              can_shrink=True)
        item.bind_property('texture', picture, 'paintable',
                           GObject.BindingFlags.SYNC_CREATE)
        veil(picture, item.media.veiled)
        block.add_overlay(picture)
        block.set_tooltip_text(page.about(shot))
        return block


class PieceRow(Gtk.Box):
    """A line of the story."""

    __gtype_name__ = 'CarnetStoryRow'

    def __init__(self, page: StoryPage, piece: Piece):
        super().__init__(spacing=10, css_classes=['card', 'story-row'])
        self.piece = piece
        number = page.number_of(piece)
        self.append(Gtk.Image(icon_name='list-drag-handle-symbolic',
                              css_classes=['dim-label']))
        self.append(Gtk.Label(label=str(number), width_chars=2, css_classes=[
            'caption', 'numeric', 'dim-label']))
        self.append(page.thumb(piece, THUMB, piece))
        who, text = page.words_of(piece)
        other = page.translated(piece)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                        valign=Gtk.Align.CENTER, spacing=2)
        words.append(Gtk.Label(
            label=text or page.about(piece), xalign=0, wrap=not other,
            lines=1 if other else 2, wrap_mode=Pango.WrapMode.WORD_CHAR,
            ellipsize=Pango.EllipsizeMode.END,
            css_classes=[] if text else ['dim-label']))
        if other:
            words.append(translation(other, 2))
        if who:
            words.append(Gtk.Label(
                label=who, xalign=0, ellipsize=Pango.EllipsizeMode.END,
                css_classes=['caption-heading', page.colour(who)]))
        if piece.over:
            words.append(Lanes(page, piece))
        # Said over it all while a shot is dragged: it does not move.
        self.over = Gtk.Label(label=page.over_label(piece), visible=False,
                              can_target=False, css_classes=['story-over'])
        inside = Gtk.Overlay(child=words, hexpand=True)
        inside.add_overlay(self.over)
        self.append(inside)
        self.append(Gtk.Label(label=duration_text(piece.length),
                              css_classes=['numeric', 'heading']))
        click = Gtk.GestureClick()
        click.connect('released', lambda _g, count, _x, _y:
                      page.select(piece, play=count > 1))
        self.add_controller(click)
        page.make_draggable(self, piece)


class PartRow(Gtk.Box):
    """The title of a part, moved by its handle with all it holds."""

    __gtype_name__ = 'CarnetStoryPart'

    def __init__(self, page: StoryPage, part: Part, index: int):
        super().__init__(spacing=8, css_classes=['story-part'])
        self.part = part
        handle = Gtk.Box(tooltip_text=_('Move the part'))
        handle.append(Gtk.Image(icon_name='list-drag-handle-symbolic',
                                css_classes=['dim-label']))
        handle.set_cursor_from_name('grab')
        self.append(handle)
        self.title = Gtk.EditableLabel(text=part.title or _('Untitled'),
                                       css_classes=['heading'],
                                       tooltip_text=_('Rename'),
                                       max_width_chars=60)
        self.title.connect('notify::editing', lambda label, _p:
                           None if label.get_editing()
                           else page.rename_part(part, label.get_text()))
        self.append(self.title)
        # What it holds, seen while the parts are moved.
        self.inside = Gtk.Box(spacing=6, visible=False)
        for piece in part.pieces[:4]:
            self.inside.append(page.thumb(piece, (64, 36), piece, False))
        self.append(self.inside)
        self.append(Gtk.Label(label=duration_text(part.length), hexpand=True,
                              xalign=1, css_classes=['numeric',
                                                     'dim-label']))
        menu = Gio.Menu()
        menu.append(_('Rename'), f'story.rename-part({index})')
        if index:
            menu.append(_('Move up'), f'story.part-up({index})')
        if index + 1 < len(page.parts):
            menu.append(_('Move down'), f'story.part-down({index})')
        menu.append(_('Delete the title'), f'story.join-part({index})')
        self.append(Gtk.MenuButton(
            icon_name='view-more-symbolic', menu_model=menu,
            css_classes=['flat'], focus_on_click=False,
            tooltip_text=_('More')))
        page.make_draggable(handle, part, self)


class StoryMap(Gtk.DrawingArea):
    """The pieces at their lengths, and where it plays."""

    __gtype_name__ = 'CarnetStoryMap'
    PAINT = ((0.38, 0.63, 0.92), (0.86, 0.54, 0.87), (0.34, 0.89, 0.54),
             (0.97, 0.89, 0.36), (1.0, 0.75, 0.44), (0.6, 0.76, 0.95))
    SHOT = (0.55, 0.6, 0.54)

    def __init__(self, seek):
        super().__init__(hexpand=True, content_height=26,
                         valign=Gtk.Align.CENTER)
        self._seek = seek
        self.blocks: list[tuple[float, int | None]] = []
        self.position = 0.0
        self.only = -1              # the one played alone
        self.set_draw_func(self._draw)
        click = Gtk.GestureClick()
        click.connect('released', lambda _g, _n, x, _y: self._seek(
            max(0.0, x / max(1, self.get_width())) * self._length))
        self.add_controller(click)
        self.set_cursor_from_name('pointer')

    @property
    def _length(self) -> float:
        return sum(length for length, _c in self.blocks) or 0.01

    def show_blocks(self, blocks: list[tuple[float, int | None]]) -> None:
        self.blocks = blocks
        self.queue_draw()

    def set_position(self, seconds: float) -> None:
        self.position = seconds
        self.queue_draw()

    def _draw(self, _area, cr, width: int, height: int) -> None:
        at = 0.0
        for index, (length, colour) in enumerate(self.blocks):
            x, wide = at / self._length * width, length / self._length * width
            cr.set_source_rgba(
                *(self.SHOT if colour is None else self.PAINT[colour]),
                1.0 if self.only in (-1, index) else 0.3)
            cr.rectangle(x, 6, max(1, wide - 2), height - 12)
            cr.fill()
            at += length
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(min(width - 2, self.position / self._length * width),
                     0, 2, height)
        cr.fill()


class StoryPage(Gtk.Paned):
    """`window`: the Derush window, which knows what was kept."""

    __gtype_name__ = 'CarnetStoryPage'

    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         shrink_start_child=False, shrink_end_child=False,
                         resize_end_child=False)
        self.window, self.db = window, window.db
        self.record: Story | None = None    # None: not in the base yet
        self.parts: list[Part] = []
        self._undo: list[str] = []
        self._redo: list[str] = []
        self.kept: list[Kept] = []
        self.people: list[str] = []
        self._filter = ''
        self.selected: Piece | None = None
        self._cover: Shot | None = None     # of it, made shorter
        self._extra: Kept | None = None     # seen before it is added
        self.dragged: Kept | Piece | Part | None = None
        self._rows: list[PieceRow] = []
        self._heads: list[PartRow] = []
        self._scrolling = 0
        self._empty: bool | None = None

        self.whole = False          # all of it is played, or one only
        self.teller = Teller(window.path_of, self._on_tick, self._on_seen,
                             self._on_playing)
        top = Gtk.Box(spacing=20, margin_start=16, margin_end=20,
                      margin_top=14)
        top.append(self._story_list())
        top.append(self._viewer())
        self.set_start_child(top)
        self.set_end_child(self._tray())
        self._add_actions()
        self.on_width()

    # -- the widgets ------------------------------------------------------

    def _story_list(self) -> Gtk.Widget:
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                            margin_top=4, margin_bottom=14, margin_start=4,
                            margin_end=4)
        self.line = Gtk.Box(valign=Gtk.Align.START, visible=False,
                            can_target=False, css_classes=['story-line'])
        self.plus = Gtk.Button(label=_('+ Part'), visible=False,
                               valign=Gtk.Align.START,
                               halign=Gtk.Align.CENTER, focus_on_click=False,
                               css_classes=['story-plus'])
        self.plus.connect('clicked', lambda _b: self.add_part(self._cut))
        self._cut: story.Place = (0, 0)
        self.board = Gtk.Overlay(child=self.list,
                                 css_classes=['story-board'])
        self.board.add_overlay(self.line)
        self.board.add_overlay(self.plus)
        motion = Gtk.EventControllerMotion()
        motion.connect('motion', lambda _c, _x, y: self._offer_part(y))
        motion.connect('leave', lambda _c: self._offer_part(None))
        self.board.add_controller(motion)
        target = Gtk.DropTarget.new(
            GObject.TYPE_STRING, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        target.connect('motion', lambda _t, _x, y: self._on_drag(y))
        target.connect('leave', lambda _t: self._aim(None))
        target.connect('drop', lambda _t, _v, _x, y: self.drop(y))
        self.board.add_controller(target)
        self.scroll = Gtk.ScrolledWindow(
            hexpand=True, vexpand=True, child=self.board,
            hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=160)
        return self.scroll

    def _viewer(self) -> Gtk.Widget:
        self.screen = Gtk.Overlay(overflow=Gtk.Overflow.HIDDEN,
                                  css_classes=['derush-screen'])
        self.still = Adw.Bin()
        self.picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN, visible=False,
            can_target=False, css_classes=['media-preview', 'letterbox'])
        self.screen.set_child(self.still)
        self.screen.add_overlay(self.picture)
        self.veiled = Gtk.Button(label=_('Show it'), visible=False,
                                 halign=Gtk.Align.CENTER,
                                 valign=Gtk.Align.CENTER,
                                 css_classes=['pill'])
        self.veiled.connect('clicked', lambda _b: self._unveil())
        self.screen.add_overlay(self.veiled)
        self._shown: tuple[Shot, bool] | None = None
        self.playing_what = Gtk.Label(
            halign=Gtk.Align.START, valign=Gtk.Align.START, visible=False,
            margin_start=8, margin_top=8, can_target=False)
        self.screen.add_overlay(self.playing_what)

        self.words_button = WordsButton(self.window)
        self.who = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.text = Gtk.Label(xalign=0, wrap=True, lines=6, use_markup=True,
                              wrap_mode=Pango.WrapMode.WORD_CHAR,
                              ellipsize=Pango.EllipsizeMode.END,
                              css_classes=['story-text'])
        self.other = translation('', 6)
        self.cut = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.covers = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=4)
        self.play_button = Gtk.Button(
            child=Adw.ButtonContent(
                icon_name='media-playback-start-symbolic',
                label=_('Play the story')),
            focus_on_click=False, tooltip_text=_('Space'),
            css_classes=['suggested-action'])
        self.play_button.connect('clicked', lambda _b: self.play_story())
        self.clock = Gtk.Label(css_classes=['numeric', 'heading'])
        self.map = StoryMap(self.seek_story)
        self.map.set_hexpand(True)
        line = Gtk.Box(spacing=10)
        self.play_button.set_hexpand(True)
        line.append(self.play_button)
        line.append(self.clock)
        self.bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.bar.append(self.map)
        self.bar.append(line)
        self.number = Gtk.Label(xalign=0, hexpand=True,
                                css_classes=['story-number'])
        self.out = Gtk.Button(label=_('Take out'), focus_on_click=False,
                              tooltip_text=_('Out of the story (Delete)'),
                              css_classes=['story-out'])
        self.out.connect('clicked', lambda _b: self.take_out())
        head = Gtk.Box(spacing=8)
        head.append(self.number)
        head.append(self.out)
        self.segment = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=10, css_classes=['card',
                                                        'story-segment'])
        self.one_button: Gtk.Button | None = None   # plays what is chosen
        self.lasts = Gtk.Label()                    # how long it is
        for widget in (head, self.who, self.text, self.other,
                       self.words_button, self.cut, self.covers):
            self.segment.append(widget)
        # Above, the whole story; under, in its frame, what is chosen.
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_bottom=14, margin_top=4, margin_start=2,
                      margin_end=2)
        for widget in (self.screen, self.bar, self.segment):
            box.append(widget)
        self.side = Gtk.ScrolledWindow(
            child=box, hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
            visible=False)
        self.side.set_hexpand(False)    # as wide as asked, no more
        return self.side

    def _tray(self) -> Gtk.Widget:
        self.count = Gtk.Label(xalign=0, hexpand=True,
                               css_classes=['heading'],
                               ellipsize=Pango.EllipsizeMode.END)
        self.filters = Adw.ToggleGroup(css_classes=['caption'])
        self.filters.connect('notify::active-name', self._on_filter)
        self._filling = False
        head = Gtk.Box(spacing=12)
        head.append(self.count)
        head.append(self.filters)
        self.cards = wrap_box(8, 8, margin_top=4, margin_start=4,
                              margin_end=4, valign=Gtk.Align.START)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      css_classes=['derush-bar', 'story-tray'])
        box.append(head)
        box.append(Gtk.ScrolledWindow(
            child=self.cards, vexpand=True, min_content_height=CARD[1] + 10,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        # Dropped here, a piece leaves the story.
        target = Gtk.DropTarget.new(
            GObject.TYPE_STRING, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        target.connect('motion', lambda _t, _x, _y: Gdk.DragAction.MOVE
                       if isinstance(self.dragged, Piece) else 0)
        target.connect('drop', lambda _t, _v, _x, _y: self._drop_out())
        box.add_controller(target)
        return box

    def thumb(self, shot: Shot, size: tuple[int, int],
              piece: Piece | None = None, tags: bool = True) -> Gtk.Widget:
        """What is seen of it: its picture, else that of the shot over
        it, else the initials of who speaks."""
        seen, tag = shot, ''
        if piece is not None and piece.over:
            seen, tag = piece.over[0], self.over_label(piece)
        item = self.window.items.get(seen.media)
        if item is not None and item.media.kind == VIDEO:
            self.window.page.loader.request(item)
            # Upright, it is cut to a line, but seen whole when large.
            shown = small_picture(item, *size, size[0] > CARD[0]
                                  and self.window.upright(seen.media))
        else:
            who = self.words_of(shot)[0]
            shown = Gtk.Box(width_request=size[0], height_request=size[1],
                            css_classes=['story-face', self.colour(
                                who, 'face') if who else 'story-sound'])
            if who:
                shown.append(Gtk.Label(
                    label=''.join(w[0] for w in who.split()[:2]).upper(),
                    hexpand=True))
                if piece is not None and self.is_voice(shot.media):
                    tag = _('No picture')
            else:
                shown.append(Gtk.Image(
                    icon_name='audio-x-generic-symbolic', hexpand=True))
        shown.set_valign(Gtk.Align.CENTER)
        frame = Gtk.Overlay(child=shown)
        frame.set_hexpand(False)
        if tag and tags:
            frame.add_overlay(Gtk.Label(
                label=tag, halign=Gtk.Align.START, valign=Gtk.Align.END,
                margin_start=4, margin_bottom=4, css_classes=[
                    'story-tag', 'covered' if piece.over else 'bare']))
        return frame

    def _card(self, kept: Kept) -> Gtk.Widget:
        """Something kept, not in the story."""
        length = duration_text(kept.shot.length)
        if kept.voice:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                           width_request=SENTENCE, height_request=CARD[1],
                           css_classes=['card', 'story-sentence'])
            line = Gtk.Box(spacing=6)
            line.append(Gtk.Label(
                label=kept.who or self.about(kept.shot), xalign=0,
                hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                css_classes=['caption-heading', self.colour(kept.who)
                             if kept.who else 'dim-label']))
            line.append(Gtk.Label(label=length, css_classes=[
                'caption', 'numeric', 'dim-label']))
            card.append(line)
            text = translation(kept.other, 2) if kept.other else Gtk.Label(
                label=kept.text or _('Not transcribed'), xalign=0, wrap=True,
                lines=2, wrap_mode=Pango.WrapMode.WORD_CHAR,
                ellipsize=Pango.EllipsizeMode.END)
            text.set_max_width_chars(26)
            text.set_width_chars(20)
            if kept.other:          # both, under the mouse
                text.set_tooltip_text(f'{kept.text}\n{kept.other}')
            card.append(text)
        else:
            card = Gtk.Overlay(child=self.thumb(
                kept.shot, UPRIGHT if self.window.upright(kept.shot.media)
                else CARD))
            if kept.number:
                card.add_overlay(Gtk.Label(
                    label=str(kept.number), halign=Gtk.Align.END,
                    valign=Gtk.Align.START, margin_end=5, margin_top=5,
                    css_classes=['derush-number']))
            card.add_overlay(Gtk.Label(
                label=length, halign=Gtk.Align.END, valign=Gtk.Align.END,
                margin_end=5, margin_bottom=5,
                css_classes=['derush-time', 'numeric']))
            card.set_tooltip_text(self.about(kept.shot))
        click = Gtk.GestureClick()
        click.connect('released', lambda _g, count, _x, _y:
                      self.add(kept) if count == 2
                      else self.look_at(kept) if count == 1 else None)
        card.add_controller(click)
        card.set_cursor_from_name('pointer')
        self.make_draggable(card, kept)
        return card

    # -- what is known of a media ------------------------------------------

    def is_voice(self, uuid: str) -> bool:
        item = self.window.items.get(uuid)
        return item is not None and (
            rushes.is_interview(item.media, self.window.transcribed)
            or bool(self.window.said(uuid)))

    def over_label(self, piece: Piece) -> str:
        return _('Over the voice') if self.is_voice(piece.media) \
            else _('Over the sound')

    def _carries(self, piece: Piece) -> bool:
        """Whether shots can be seen over it."""
        item = self.window.items.get(piece.media)
        return self.is_voice(piece.media) or \
            item is not None and item.media.kind == AUDIO

    def number_of(self, piece: Piece) -> int:
        """Its place in the story, from 1 (0: not in it)."""
        return next((i for i, p in enumerate(story.pieces(self.parts), 1)
                     if p is piece), 0)

    def words_of(self, shot: Shot) -> tuple[str, str]:
        """(who, what is said)."""
        if shot.media not in self.window.items:
            return '', ''
        found = rushes.text_of(self.window.said(shot.media), shot.start,
                               shot.end)
        who = next((one.who for one in found if one.who), '')
        if not who and self.is_voice(shot.media):
            who = self.window.people_of(shot.media)
        return who, ' '.join(one.text for one in found)

    def translated(self, shot: Shot) -> str:
        """The same, in the reader's language; '' if it was not
        translated."""
        if shot.media not in self.window.items:
            return ''
        return ' '.join(one.other for one in rushes.text_of(
            self.window.said(shot.media), shot.start, shot.end) if one.other)

    def about(self, shot: Shot) -> str:
        item = self.window.items.get(shot.media)
        if item is None:
            return _('Removed from Media')
        return item.media.place or Path(item.media.rel_path).name

    def colour(self, who: str, kind: str = 'who') -> str:
        if who and who not in self.people:
            self.people.append(who)
        return f'story-{kind}-{self._paint(who)}'

    def _paint(self, who: str) -> int:
        return self.people.index(who) % COLOURS if who in self.people else 0

    # -- the stories ------------------------------------------------------

    @property
    def title(self) -> str:
        return (self.record.title if self.record else '') or _('Story')

    @property
    def length(self) -> float:
        return story.length(self.parts)

    def _setting(self) -> str:
        return f'derush_story:{self.window.page.project.uuid}'

    def reload(self) -> None:
        """The stories and what was kept, as they are now."""
        found = self.db.stories(self.window.page.project.id)
        wanted = self.record.uuid if self.record \
            else self.db.get_setting(self._setting())
        record = next((s for s in found if s.uuid == wanted),
                      next(iter(found), None))
        if record is None and self.record is None and self.parts:
            return
        if self.record is None or record is None or \
                record.uuid != self.record.uuid or \
                record.content != self.record.content:
            self._open(record)
        else:
            self.record = record
            self.rebuild()

    def _open(self, record: Story | None) -> None:
        self.record = record
        self.parts = story.parse(record.content) if record else []
        self._undo, self._redo = [], []
        self.selected = self._cover = self._extra = None
        if record is not None:
            self.db.set_setting(self._setting(), record.uuid)
        self.teller.stop()
        self.rebuild()
        self.window.story_changed()

    def _save(self) -> None:
        """What was changed is kept, and can be undone."""
        self.parts = story.cleaned(self.parts)
        now = story.dump(self.parts)
        before = self.record.content if self.record else '[]'
        if now == before:
            return
        self._undo, self._redo = [*self._undo, before][-UNDO:], []
        self._write(now)

    def _write(self, content: str) -> None:
        if self.record is None:
            self.record = Story(None, self.window.page.project.id,
                                _('Story'))
        self.record.content = content
        self.db.save_story(self.record)
        self.db.set_setting(self._setting(), self.record.uuid)
        self.window.story_changed()

    def changed(self, chosen: Piece | None = None) -> None:
        """The story was changed: kept, and seen as it is now."""
        self._save()
        playing = self.teller.playing
        self.teller.stop()
        self.selected = chosen if chosen is not None \
            and story.place_of(self.parts, chosen) else None
        self._cover = self._extra = None
        self.rebuild()
        if self.selected is not None:
            self.select(self.selected, playing, whole=playing and self.whole)

    def step(self, redo: bool = False) -> None:
        """Undo, or do again."""
        past, future = (self._redo, self._undo) if redo \
            else (self._undo, self._redo)
        if not past:
            return
        future.append(self.record.content if self.record else '[]')
        content = past.pop()
        self.parts = story.parse(content)
        self._write(content)
        self.teller.stop()
        self.selected = self._cover = self._extra = None
        self.rebuild()

    def menu(self) -> Gio.Menu:
        """The stories, and what can be done with this one."""
        menu, listed = Gio.Menu(), Gio.Menu()
        for one in self.db.stories(self.window.page.project.id):
            seconds = duration_text(story.length(story.parse(one.content)))
            item = Gio.MenuItem.new(
                f'{one.title or _("Story")} · {seconds}', None)
            item.set_action_and_target_value(
                'story.open', GLib.Variant('s', one.uuid))
            listed.append_item(item)
        menu.append_section(None, listed)
        new = Gio.Menu()
        new.append(_('Blank story…'), 'story.blank')
        if self.parts:
            new.append(_('Duplicate this story…'), 'story.duplicate')
        menu.append_section(None, new)
        if self.record is not None:
            this = Gio.Menu()
            this.append(_('Rename this story…'), 'story.rename')
            this.append(_('Delete this story…'), 'story.delete')
            menu.append_section(None, this)
        self.actions.lookup_action('open').set_state(GLib.Variant(
            's', self.record.uuid if self.record else ''))
        return menu

    def _add_actions(self) -> None:
        self.actions = Gio.SimpleActionGroup()
        opened = Gio.SimpleAction.new_stateful(
            'open', GLib.VariantType('s'), GLib.Variant('s', ''))
        opened.connect('activate', lambda _a, uuid: self._open(next(
            (s for s in self.db.stories(self.window.page.project.id)
             if s.uuid == uuid.get_string()), self.record)))
        self.actions.add_action(opened)
        for name, action in (
                ('blank', lambda: self._ask_new('[]', '')),
                ('duplicate', lambda: self._ask_new(
                    story.dump(self.parts), _('%s, copy') % self.title)),
                ('rename', lambda: ask_name(
                    self.window, _('Name of the story'), _('Rename'),
                    self._rename, self.title)),
                ('delete', self._ask_delete)):
            made = Gio.SimpleAction.new(name)
            made.connect('activate', lambda _a, _v, run=action: run())
            self.actions.add_action(made)
        for name, action in (
                ('rename-part', lambda i: self.edit_title(self.parts[i])),
                ('part-up', lambda i: self._move_part(i, i - 1)),
                ('part-down', lambda i: self._move_part(i, i + 2)),
                ('join-part', self._join)):
            made = Gio.SimpleAction.new(name, GLib.VariantType('i'))
            made.connect('activate', lambda _a, v, run=action:
                         GLib.idle_add(self._on_part, run, v.get_int32()))
            self.actions.add_action(made)
        self.window.insert_action_group('story', self.actions)

    def _on_part(self, run, index: int) -> bool:
        if index < len(self.parts):
            run(index)
        return GLib.SOURCE_REMOVE

    def _ask_new(self, content: str, title: str) -> None:
        def made(name: str) -> None:
            self._open(self.db.save_story(Story(
                None, self.window.page.project.id, name, content)))
        ask_name(self.window, _('Name of the story'), _('Create'), made,
                 title)

    def _rename(self, name: str) -> None:
        if self.record is not None:
            self.record.title = name
            self.db.save_story(self.record)
            self.window.story_changed()

    def _ask_delete(self) -> None:
        def deleted() -> None:
            if self.record is not None:
                self.db.delete_story(self.record.id)
                self.record, self.parts = None, []
                self.reload()
        confirm(self.window, _('Delete “%s”?') % self.title,
                _('What was kept stays in Derush.'), _('Delete'), deleted)

    # -- the page ---------------------------------------------------------

    def rebuild(self) -> None:
        self._find_kept()
        self._fill_story()
        self._fill_tray()
        self._show_side()

    def _find_kept(self) -> None:
        window = self.window
        self.kept = []
        items = sorted((i for u, i in window.items.items()
                        if window.state(u) == KEPT), key=lambda i: (
            not i.media.day, i.media.captured_at, i.media.rel_path))
        heard: dict[str, int] = {}
        for item in items:
            uuid = item.media.uuid
            passages = window.rush(uuid).passages or [
                (0.0, item.media.duration or 0.0)]
            for number, (start, end) in enumerate(passages, 1):
                if end - start < rushes.SHORTEST:
                    continue
                shot = Shot(uuid, start, end)
                voice = self.is_voice(uuid)
                who, text = self.words_of(shot) if voice else ('', '')
                if who:
                    heard[who] = heard.get(who, 0) + 1
                self.kept.append(Kept(
                    shot, number if len(passages) > 1 else 0, voice, who,
                    text, self.translated(shot) if voice else ''))
        for name in heard:              # a colour for each, that stays
            self.colour(name)
        self._heard = sorted(heard, key=lambda n: -heard[n])

    def _fill_story(self) -> None:
        place = self.scroll.get_vadjustment().get_value()
        self._aim(None)
        self._offer_part(None)
        clear_box(self.list)
        self._rows, self._heads = [], []
        titled = any(part.title for part in self.parts)
        for index, part in enumerate(self.parts):
            head = PartRow(self, part, index)
            # What is before the first title needs none.
            head.named = bool(part.title or index)
            head.set_visible(head.named)
            self._heads.append(head)
            self.list.append(head)
            for piece in part.pieces:
                row = PieceRow(self, piece)
                if piece is self.selected:
                    row.add_css_class('chosen')
                self._rows.append(row)
                self.list.append(row)
        empty = not self._rows
        if empty and not titled:
            self.list.append(Gtk.Label(
                label=_('Drag the first sentence or shot here'),
                vexpand=True, wrap=True, justify=Gtk.Justification.CENTER,
                css_classes=['story-here', 'title-4', 'dim-label']))
        else:
            add = Gtk.Button(label=_('+ Part'), focus_on_click=False,
                             css_classes=['flat', 'story-add'])
            add.connect('clicked', lambda _b: self.add_part(
                (len(self.parts) - 1, len(self.parts[-1].pieces))))
            self.list.append(add)
        if empty != self._empty:
            self._empty = empty
            GLib.idle_add(self._share_height)
        GLib.idle_add(lambda: self.scroll.get_vadjustment().set_value(place)
                      and False)

    def _share_height(self) -> bool:
        """More room for what was kept while the story is empty."""
        height = self.get_height()
        if height > 0:
            self.set_position(int(height * 0.45) if self._empty else
                              height - CARD[1] - 82)
        return GLib.SOURCE_REMOVE

    def do_map(self) -> None:
        Gtk.Paned.do_map(self)
        GLib.idle_add(self._share_height)

    def _fill_tray(self) -> None:
        left = [k for k in self.kept if not story.used(
            self.parts, k.shot.media, k.shot.start, k.shot.end)]
        shots = any(not k.voice for k in self.kept)
        names = self._heard[:PEOPLE]
        told = [('', _('All')), *((f'p:{n}', n.split()[0]) for n in names),
                *([('shots', _('Shots'))] if shots and names else [])]
        self._filling = True
        self.filters.remove_all()
        for key, label in told:
            self.filters.add(Adw.Toggle(name=key or 'all', label=label))
        if self._filter not in dict(told):
            self._filter = ''
        self.filters.set_active_name(self._filter or 'all')
        self.filters.set_visible(len(told) > 2)
        self._filling = False
        self.count.set_label(
            _('Not in the story · %d') % len(left) if left
            else _('All of it is in the story') if self.kept
            else _('Nothing kept yet'))
        clear_box(self.cards)
        for kept in left:
            if not self._filter or (not kept.voice if self._filter == 'shots'
                                    else kept.who == self._filter[2:]):
                self.cards.append(self._card(kept))

    def _on_filter(self, group, _param) -> None:
        name = group.get_active_name() or 'all'
        if not self._filling:
            self._filter = '' if name == 'all' else name
            GLib.idle_add(lambda: self._fill_tray() and False)

    # -- on the right -----------------------------------------------------

    def on_width(self) -> None:
        width = next(w for least, w in SIDES
                     if self.window.get_width() >= least)
        if width != getattr(self, '_width', 0):
            self._width = width
            self.side.set_size_request(width + 4, -1)    # its margins
            self.screen.set_size_request(width, width * 9 // 16)
            if self._shown is not None:     # its thumbnail, as wide
                shot, self._shown = self._shown[0], None
                self._on_seen(shot, self.picture.get_paintable())
        if self.get_mapped():
            self._share_height()

    def _show_side(self) -> None:
        """What is chosen, and how it is cut."""
        self.side.set_visible(bool(self.parts and self._rows)
                              or self._extra is not None)
        self.map.show_blocks([
            (piece.length, self._paint(who) if (who := self.words_of(
                piece)[0]) else None) for piece in story.pieces(self.parts)])
        self._say_time(0.0 if self.selected is None else None)
        for row in self._rows:
            (row.add_css_class if row.piece is self.selected
             else row.remove_css_class)('chosen')
        clear_box(self.cut)
        clear_box(self.covers)
        piece = self.selected or (self._extra and self._extra.shot)
        for widget in (self.who, self.text, self.other):
            widget.set_visible(False)
        self.strip = self.one_button = None
        self.bar.set_visible(bool(self._rows))
        self.segment.set_visible(piece is not None)
        self._show_scope()
        if piece is None:
            return
        self.number.set_label(
            _('Not in the story') if self.selected is None else
            _('Segment %(number)d of %(count)d') % {
                'number': self.number_of(piece), 'count': len(self._rows)})
        self.out.set_visible(self.selected is not None)
        self.words_button.offer(piece.media)
        who, text = self.words_of(piece)
        self.who.set_label(who or self.about(piece))
        self.who.set_css_classes(['heading', self.colour(who) if who
                                  else 'dim-label'])
        self.who.set_visible(True)
        self.text.set_markup(self._marked(piece))
        self.text.set_visible(bool(text))
        other = self.translated(piece)
        self.other.set_label(other)
        self.other.set_visible(bool(other))
        line = Gtk.Box(spacing=8)
        self.one_button = Gtk.Button(
            child=Adw.ButtonContent(
                icon_name='media-playback-start-symbolic',
                label=_('Play the segment')),
            focus_on_click=False, tooltip_text=_('Shift+Space'),
            css_classes=['story-one'])
        self.one_button.connect('clicked', lambda _b: self.play_one())
        self._on_playing()
        line.append(self.one_button)
        self.lasts = Gtk.Label(hexpand=True, xalign=0,
                               css_classes=['numeric', 'dim-label'])
        line.append(self.lasts)
        if self.selected is None:
            button = Gtk.Button(label=_('Add'), focus_on_click=False,
                                css_classes=['suggested-action'])
            button.connect('clicked', lambda _b: self.add(self._extra))
            self.lasts.set_label(duration_text(piece.length))
            line.append(button)
            self.cut.append(line)
            return
        shot = self._cover or piece
        self._show_strip(shot)
        was = shot.source[1] - shot.source[0]
        same = abs(was - shot.length) < 0.05
        times = duration_text(shot.length) if same else \
            f'{duration_text(was)} → {duration_text(shot.length)}'
        self.lasts.set_label(times)
        self.cut.append(line)
        self._show_covers(piece)

    def _marked(self, piece: Shot) -> str:
        """What is said in the passage; what is cut is struck."""
        said = rushes.text_of(self.window.said(piece.media), *piece.source) \
            if piece.media in self.window.items else []
        return ' '.join(
            GLib.markup_escape_text(one.text)
            if one.end > piece.start + 0.05 and one.start < piece.end - 0.05
            else '<span alpha="50%" strikethrough="true">'
                 f'{GLib.markup_escape_text(one.text)}</span>'
            for one in said)

    def _show_strip(self, shot: Shot) -> None:
        """Its wave, a little wider than it: its ends can be drawn."""
        item = self.window.items.get(shot.media)
        if item is None:
            return
        whole = max(item.media.duration or 0.0, shot.end)
        self._from = max(0.0, min(shot.start, shot.source[0]) - AROUND)
        until = min(whole, max(shot.end, shot.source[1]) + AROUND)
        strip = self.strip = Strip(
            46, seek=lambda at: self._seek_in(shot, self._from + at),
            trimmed=lambda _i, a, b: self.trim(shot, self._from + a,
                                               self._from + b))
        strip.show_media(until - self._from,
                         [(self.db.levels(shot.media), -self._from)])
        strip.show_choice([(shot.start - self._from,
                            shot.end - self._from)])
        self.cut.append(strip)

    def _show_covers(self, piece: Piece) -> None:
        """The shots over it, in their order: a click, and this one is cut."""
        for shot in piece.over:
            line = Gtk.Box(spacing=8)
            line.append(self.thumb(shot, (64, 36)))
            line.append(Gtk.Label(label=self.about(shot), hexpand=True,
                                  xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                  css_classes=['caption']))
            line.append(Gtk.Label(label=duration_text(shot.length),
                                  css_classes=['numeric', 'caption']))
            button = Gtk.Button(child=line, hexpand=True,
                                focus_on_click=False, css_classes=[
                                    'flat', 'story-cover',
                                    *(['chosen'] if shot is self._cover
                                      else [])])
            button.connect('clicked', lambda _b, s=shot: GLib.idle_add(
                self._cut_cover, s))
            row = Gtk.Box(spacing=4)
            row.append(button)
            if shot is not piece.over[0]:
                sooner = Gtk.Button(
                    icon_name='go-up-symbolic', valign=Gtk.Align.CENTER,
                    focus_on_click=False, tooltip_text=_('Sooner'),
                    css_classes=['flat', 'circular'])
                sooner.connect('clicked', lambda _b, s=shot: GLib.idle_add(
                    self._sooner, s))
                row.append(sooner)
            away = Gtk.Button(icon_name='window-close-symbolic',
                              valign=Gtk.Align.CENTER, focus_on_click=False,
                              tooltip_text=_('Remove'),
                              css_classes=['flat', 'circular'])
            away.connect('clicked', lambda _b, s=shot: self._uncover(s))
            row.append(away)
            self.covers.append(row)

    def _cut_cover(self, shot: Shot) -> bool:
        """Cut this shot; again, the voice."""
        self._cover = None if self._cover is shot else shot
        self._show_side()
        return GLib.SOURCE_REMOVE

    def _sooner(self, shot: Shot) -> bool:
        """Seen before the one it followed."""
        over = self.selected.over if self.selected is not None else []
        at = next((i for i, one in enumerate(over) if one is shot), 0)
        if at:
            over[at - 1:at + 1] = [shot, over[at - 1]]
            self.changed(self.selected)
        return GLib.SOURCE_REMOVE

    def _uncover(self, shot: Shot) -> None:
        piece = self.selected
        piece.over = [one for one in piece.over if one is not shot]
        self.changed(piece)

    # -- choosing, making -------------------------------------------------

    def select(self, piece: Piece, play: bool = False,
               offset: float = 0.0, whole: bool | None = None) -> None:
        """`whole`: played on from there, or this one only (None: on if it
        is to play)."""
        self.selected, self._cover, self._extra = piece, None, None
        pieces = story.pieces(self.parts)
        index = next((i for i, p in enumerate(pieces) if p is piece), None)
        if index is None:
            return
        self.whole = play if whole is None else whole
        self._show_side()
        self.teller.cue(*((pieces, index) if self.whole else ([piece], 0)),
                        offset)
        if play:
            self.teller.play()
        self._show_row(piece)

    def look_at(self, kept: Kept) -> None:
        """Something kept, seen before it is added."""
        self.selected, self._cover, self._extra = None, None, kept
        self.whole = False
        self._show_side()
        shot = kept.shot
        self.teller.cue([Piece(shot.media, shot.start, shot.end)], 0)
        self.teller.play()

    def _show_row(self, piece: Piece) -> None:
        row = next((r for r in self._rows if r.piece is piece), None)
        if row is not None:
            found, area = row.compute_bounds(self.list)
            if found:
                self.scroll.get_vadjustment().clamp_page(
                    area.get_y() - 8, area.get_y() + area.get_height() + 8)

    def add(self, kept: Kept, place: story.Place | None = None) -> None:
        """In the story, at its end or where it was dropped."""
        shot = kept.shot
        piece = Piece(shot.media, shot.start, shot.end)
        story.add(self.parts, piece, place)
        self.changed(piece)

    def take_out(self) -> None:
        """What is chosen leaves the story, the next one is chosen."""
        piece = self.selected
        if piece is None:
            return
        if self._cover is not None:
            self._uncover(self._cover)
            return
        pieces = story.pieces(self.parts)
        index = next(i for i, p in enumerate(pieces) if p is piece)
        story.take_out(self.parts, piece)
        self.changed(next(iter(pieces[index + 1:index + 2]
                               or pieces[max(0, index - 1):index]), None))

    def trim(self, shot: Shot, start: float, end: float) -> None:
        """Other ends, in this story only."""
        first = abs(start - shot.start) > 0.02
        shot.start, shot.end = start, end
        piece, cover = self.selected, self._cover
        self.changed(piece)
        if cover is not None:
            self._cut_cover(cover)
        elif not first:             # hear how it ends
            self.teller.cue(self.teller.pieces, self.teller.index,
                            piece.length - 2)

    def cover(self, piece: Piece, shot: Shot) -> None:
        """A shot seen over a voice or a sound, after the others."""
        piece.over.append(Shot(shot.media, shot.start, shot.end,
                               shot.source))
        self.changed(piece)

    def add_part(self, place: story.Place) -> None:
        count = sum(bool(part.title) for part in self.parts)
        part = story.split(self.parts, place, _('Part %d') % (count + 1))
        self.changed(self.selected)
        self.edit_title(part)

    def edit_title(self, part: Part) -> None:
        head = next((h for h in self._heads if h.part is part), None)
        if head is not None:
            head.set_visible(True)
            GLib.idle_add(lambda: head.title.start_editing() and False)

    def rename_part(self, part: Part, title: str) -> None:
        title = ' '.join(title.split())[:200]
        if title and title != (part.title or _('Untitled')):
            part.title = title
            self._save()
        GLib.idle_add(self._leave_title)

    def _leave_title(self) -> bool:
        """The keys are again those of the page."""
        focus = self.window.get_focus()
        if focus is not None and focus.is_ancestor(self):
            self.window.set_focus(None)
        self._fill_story()
        return GLib.SOURCE_REMOVE

    def _move_part(self, index: int, before: int) -> None:
        story.move_part(self.parts, self.parts[index], before)
        self.changed(self.selected)

    def _join(self, index: int) -> None:
        story.join(self.parts, self.parts[index])
        self.changed(self.selected)

    def move_by(self, by: int) -> None:
        """The piece chosen, one place up or down, over the titles too."""
        old = self.selected and story.place_of(self.parts, self.selected)
        if not old:
            return
        part, at = old
        if by < 0:
            place = (part, at - 1) if at else \
                (part - 1, len(self.parts[part - 1].pieces)) if part else None
        else:
            place = (part, at + 2) if at + 1 < len(
                self.parts[part].pieces) else (part + 1, 0) \
                if part + 1 < len(self.parts) else None
        if place is not None:
            story.move(self.parts, self.selected, place)
            self.changed(self.selected)

    # -- the mouse --------------------------------------------------------

    def make_draggable(self, widget: Gtk.Widget, what,
                       shown: Gtk.Widget | None = None) -> None:
        source = Gtk.DragSource(
            actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        source.connect('prepare', lambda *_a: Gdk.ContentProvider.
                       new_for_value('carnet-story'))

        def begin(source, _drag) -> None:
            source.set_icon(Gtk.WidgetPaintable.new(shown or widget), 24, 20)
            self.dragged = what
            self._offer_part(None)
            self._show_sounds(what)
            if isinstance(what, Part):
                GLib.idle_add(self._fold, True)

        def end(*_args) -> None:
            self.dragged = None
            self._aim(None)
            self._show_sounds(None)
            if isinstance(what, Part):
                GLib.idle_add(self._fold, False)
        source.connect('drag-begin', begin)
        source.connect('drag-end', end)
        widget.add_controller(source)

    def _show_sounds(self, what) -> None:
        """While a shot is dragged: every sound it can be seen over."""
        shot = what.shot if isinstance(what, Kept) else what
        can = isinstance(shot, Shot) and self._can_cover(shot)
        for row in self._rows:
            on = can and row.piece is not what and self._carries(row.piece)
            row.over.set_visible(on)
            (row.add_css_class if on
             else row.remove_css_class)('can-carry')

    def _fold(self, on: bool) -> bool:
        """Only the parts are seen, while one of them is moved."""
        for row in self._rows:
            row.set_visible(not on)
        for head in self._heads:
            head.set_visible(on or head.named)
            head.inside.set_visible(on)
            (head.add_css_class if on
             else head.remove_css_class)('card')
        return GLib.SOURCE_REMOVE

    def _span(self, widget: Gtk.Widget) -> tuple[float, float]:
        """Its top and its bottom on the board."""
        found, area = widget.compute_bounds(self.board)
        return (area.get_y(), area.get_y() + area.get_height()) if found \
            else (0.0, 0.0)

    def _slots(self) -> list[tuple[float, story.Place]]:
        """Where a piece can be put: (height on the board, place)."""
        found = []
        rows = iter(self._rows)
        for index, part in enumerate(self.parts):
            bottom = self._span(self._heads[index])[1] + 4 \
                if self._heads[index].named else 4.0
            for before in range(len(part.pieces)):
                top, bottom = self._span(next(rows))
                found.append((top - 4, (index, before)))
                bottom += 4
            found.append((bottom, (index, len(part.pieces))))
        return found

    def _target(self, y: float):
        """Where what is dragged would go: a `PieceRow` it would be seen
        over, or (height, place), or (height, which part it goes
        before)."""
        what = self.dragged
        if isinstance(what, Part):
            tops = [(self._span(h)[0] - 4, i)
                    for i, h in enumerate(self._heads)]
            tops.append((self._span(self._heads[-1])[1] + 4,
                         len(self._heads)))
            return min(tops, key=lambda slot: abs(slot[0] - y))
        shot = what.shot if isinstance(what, Kept) else what
        for row in self._rows if self._can_cover(shot) else ():
            top, bottom = self._span(row)
            edge = min(14, (bottom - top) / 5)      # else, between two
            if top + edge <= y <= bottom - edge and \
                    row.piece is not what and self._carries(row.piece):
                return row
        return min(self._slots(), key=lambda slot: abs(slot[0] - y),
                   default=(4.0, None))

    def _can_cover(self, shot: Shot) -> bool:
        item = self.window.items.get(shot.media)
        return item is not None and item.media.kind == VIDEO and \
            not self.is_voice(shot.media) and not getattr(shot, 'over', None)

    def _aim(self, target) -> None:
        """Show where it would go (None: nowhere)."""
        for row in self._rows:
            on = row is target
            (row.add_css_class if on else row.remove_css_class)('aimed')
        place = isinstance(target, tuple)
        if place:
            self.line.set_margin_top(max(0, int(target[0]) - 2))
        self.line.set_visible(place)
        if target is None:
            self._scroll_by = 0

    def _on_drag(self, y: float):
        if self.dragged is None:
            return 0
        self._aim(self._target(y))
        # Near the top or the bottom, the list goes on.
        place = self.scroll.get_vadjustment()
        seen = y - place.get_value()
        self._scroll_by = -12 if seen < 40 else \
            12 if seen > place.get_page_size() - 40 else 0
        if self._scroll_by and not self._scrolling:
            self._scrolling = GLib.timeout_add(30, self._scroll_on)
        return Gdk.DragAction.COPY if isinstance(self.dragged, Kept) \
            else Gdk.DragAction.MOVE

    def _scroll_on(self) -> bool:
        if not self._scroll_by or self.dragged is None:
            self._scrolling = 0
            return GLib.SOURCE_REMOVE
        place = self.scroll.get_vadjustment()
        place.set_value(place.get_value() + self._scroll_by)
        return GLib.SOURCE_CONTINUE

    def drop(self, y: float) -> bool:
        what = self.dragged
        if what is None:
            return False
        target = self._target(y)
        self._aim(None)
        self.dragged = None
        GLib.idle_add(self._dropped, what, target)      # the drag first
        return True

    def _dropped(self, what, target) -> bool:
        if isinstance(what, Part):
            story.move_part(self.parts, what, target[1])
            self.changed(self.selected)
        elif isinstance(target, PieceRow):
            if isinstance(what, Kept):
                self.cover(target.piece, what.shot)
            else:
                story.take_out(self.parts, what)
                self.cover(target.piece, what)
        elif isinstance(what, Kept):
            self.add(what, target[1])
        else:
            story.move(self.parts, what, target[1])
            self.changed(what)
        return GLib.SOURCE_REMOVE

    def _drop_out(self) -> bool:
        what, self.dragged = self.dragged, None
        if not isinstance(what, Piece):
            return False

        def gone() -> bool:
            story.take_out(self.parts, what)
            self.changed()
            return GLib.SOURCE_REMOVE
        GLib.idle_add(gone)
        return True

    def _offer_part(self, y: float | None) -> None:
        """« + Part » between the two lines under the mouse."""
        if y is not None and self.plus.get_visible():
            top = self.plus.get_margin_top()
            if top - 2 <= y <= top + self.plus.get_height() + 2:
                return                  # it is about to be clicked
        near = None
        if y is not None and self.dragged is None:
            near = next(((at, place) for at, place in self._slots()
                         if abs(at - y) <= 7
                         and 0 < place[1] < len(self.parts[place[0]].pieces)),
                        None)
        if near is not None:
            self._cut = near[1]
            self.plus.set_margin_top(max(0, int(near[0]) - 13))
            self.line.set_margin_top(max(0, int(near[0]) - 2))
        self.plus.set_visible(near is not None)
        if self.dragged is None:
            self.line.set_visible(near is not None)

    # -- playing ----------------------------------------------------------

    def play_story(self) -> None:
        """All of it from its start, or from where it was stopped."""
        if self.whole and self.teller.playing:
            self.teller.pause()
        elif self._stopped() and self.whole:
            self.teller.play()
        elif self._rows:
            self.select(self._rows[0].piece, play=True)

    def play_one(self) -> None:
        """Only what is chosen."""
        if not self.whole and self.teller.playing:
            self.teller.pause()
        elif self._stopped() and not self.whole:
            self.teller.play()
        elif self._extra is not None:
            self.look_at(self._extra)
        elif self.selected is not None:
            self.select(self.selected, True, whole=False)

    def _stopped(self) -> bool:
        """On its way: it can go on from there."""
        return bool(self.teller.pieces) and not self.teller.over and (
            self.whole or self.teller.offset > 0)

    def toggle(self) -> None:
        """The space bar: what plays stops and goes on, else the
        story."""
        if self.teller.playing:
            self.teller.pause()
        elif self._stopped():
            self.teller.play()
        else:
            self.play_story()

    def seek_story(self, seconds: float) -> None:
        for at, piece in reversed(story.times(self.parts)):
            if at <= seconds:
                self.select(piece, self.teller.playing, seconds - at, True)
                return

    def _seek_in(self, shot: Shot, at: float) -> None:
        """Clicked on the wave of what is cut: moved there, stopped."""
        piece = self.selected
        if shot is not piece:
            before = next((t for t, s in story.covers(piece)
                           if s.media == shot.media
                           and s.start == shot.start), 0.0)
            at = piece.start + before + at - shot.start
        self.whole = False
        self.teller.cue([piece], 0, at - piece.start)

    def choose_next(self, by: int) -> None:
        pieces = story.pieces(self.parts)
        index = next((i for i, p in enumerate(pieces)
                      if p is self.selected), None)
        index = 0 if index is None else index + by
        if 0 <= index < len(pieces):
            self.select(pieces[index], self.teller.playing, whole=
                        self.teller.playing and self.whole)

    def _say_time(self, offset: float | None) -> None:
        if offset is None:
            offset = self.teller.offset
        at = next((t for t, p in story.times(self.parts)
                   if p is self.selected), 0.0) + offset
        if self._extra is not None:
            self.lasts.set_label(f'{duration_text(offset)} / '
                                 f'{duration_text(self._extra.shot.length)}')
            at = 0.0
        self.clock.set_label(
            f'{duration_text(at)} / {duration_text(self.length)}')
        self.map.set_position(at)

    def _on_tick(self, index: int, offset: float) -> None:
        piece = self.teller.pieces[index]
        if self._extra is None and piece is not self.selected:
            self.selected, self._cover = piece, None    # the next one
            self._show_side()
            self._show_row(piece)
        self._say_time(offset)
        if self.strip is not None:
            self.strip.set_position(
                piece.start + offset - self._from
                if self._cover is None else None)

    def _on_playing(self) -> None:
        for button, whole in ((self.play_button, True),
                              (self.one_button, False)):
            if button is None:
                continue
            plays = self.teller.playing and self.whole == whole
            inside = button.get_child()
            inside.set_icon_name('media-playback-pause-symbolic' if plays
                                 else 'media-playback-start-symbolic')
            inside.set_label(_('Pause') if plays else _('Play the story')
                             if whole else _('Play the segment'))
        self._show_scope()

    def _show_scope(self) -> None:
        """What is played, on the picture and in the bar."""
        number = self.number_of(self.selected) if self.selected else 0
        self.map.only = number - 1 if number and not self.whole else -1
        self.map.queue_draw()
        self.playing_what.set_visible(self.teller.playing)
        self.playing_what.set_label(
            _('Story') if self.whole else _('Segment %d') % number
            if number else _('Not in the story'))
        self.playing_what.set_css_classes(
            ['story-playing', *([] if self.whole else ['one'])])
        for row in self._rows:      # the one the story is at, or chosen
            (row.add_css_class if self.whole and self.teller.playing
             else row.remove_css_class)('told')

    def offer_words(self) -> None:
        piece = self.selected or (self._extra and self._extra.shot)
        if piece is not None:
            self.words_button.offer(piece.media)

    def _on_seen(self, shot: Shot, stream) -> None:
        """What is seen: its picture, or its thumbnail meanwhile."""
        item = self.window.items.get(shot.media)
        hidden = item is not None and item.media.veiled and \
            shot.media not in self.window.unveiled
        if self._shown is None or self._shown[0].media != shot.media or \
                self._shown[1] != hidden:
            self.still.set_child(self._still(shot, item))
        self._shown = shot, hidden
        self.veiled.set_visible(hidden)
        if hidden or item is None or item.media.kind == AUDIO:
            stream = None
        if self.picture.get_paintable() is not stream:
            self.picture.set_paintable(stream)
        self.picture.set_visible(stream is not None)

    def _still(self, shot: Shot, item) -> Gtk.Widget:
        if item is not None and self.window.path_of(shot.media) is None:
            return Gtk.Label(label=_('Not on this computer'),
                             css_classes=['dim-label'])
        return self.thumb(shot, (self._width, self._width * 9 // 16))

    def _unveil(self) -> None:
        if self._shown is not None:
            self.window.unveiled.add(self._shown[0].media)
            playing = self.teller.playing
            self.teller.cue(self.teller.pieces, self.teller.index,
                            self.teller.offset)
            if playing:
                self.teller.play()

    # -- the keys ---------------------------------------------------------

    def on_key(self, keyval: int, state: Gdk.ModifierType) -> bool:
        key = Gdk.keyval_to_lower(keyval)
        if state & Gdk.ModifierType.CONTROL_MASK:
            if key != Gdk.KEY_z:
                return Gdk.EVENT_PROPAGATE
            self.step(bool(state & Gdk.ModifierType.SHIFT_MASK)
                      or keyval == Gdk.KEY_Z)
            return Gdk.EVENT_STOP
        moved = bool(state & Gdk.ModifierType.ALT_MASK)
        actions = {
            Gdk.KEY_space: self.play_one
            if state & Gdk.ModifierType.SHIFT_MASK else self.toggle,
            Gdk.KEY_k: self.toggle,
            Gdk.KEY_Down: lambda: (self.move_by if moved
                                   else self.choose_next)(1),
            Gdk.KEY_Up: lambda: (self.move_by if moved
                                 else self.choose_next)(-1),
            Gdk.KEY_BackSpace: self.take_out, Gdk.KEY_Delete: self.take_out}
        action = actions.get(key)
        if action is None or (moved and key not in (Gdk.KEY_Up,
                                                    Gdk.KEY_Down)):
            return Gdk.EVENT_PROPAGATE
        action()
        return Gdk.EVENT_STOP

    def stop(self) -> None:
        self.teller.stop()
        self.picture.set_paintable(None)
        self.picture.set_visible(False)
