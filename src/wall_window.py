# wall_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The wall: the prints of a reportage laid out to find its story.

Photos, sentences of the interviews and slips of paper are pinned in
chapters, moved with the mouse, made larger or smaller. Their places
give an order (see `wall`), used by the PDF for an editor, a delivery
and the paper edit.

    Drag     move what is selected     Ctrl+click   select more
    Space    see a print large         Delete       take off the wall
    Ctrl+Z   undo (with Shift: redo)   + and -      nearer, farther
    P        two prints side by side   R            read the story
"""

from __future__ import annotations

from gettext import gettext as _
from gettext import ngettext
from statistics import median_low

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gtk, Pango

from . import wall, wall_paper
from .db import Sequence, Wall
from .lighttable import label_name
from .map_page import SquareThumb
from .opening import kind_of_media, open_with_menu
from .pictures import Pictures
from .richeditor import FormatBar, RichTextView
from .richtext import MARKDOWN, to_markdown, to_plain
from .richtext import load as load_blocks
from .wall import BAND, GAP, LEFT, PRINT, QUOTE, SLIP, Chapter, Piece
from .wall_paper import TapedPaper, TapedPhoto
from .wall_reading import Reading
from .widgets import clear_box, veil, veil_mark

TOP = 16                # above the first chapter
BETWEEN = 14            # two chapters
HANDLE = 22             # the corner that resizes
TALLEST = BAND - 20     # a print keeps within its chapter
NEW_HEIGHT = 180        # of a print just pinned
MOVED = 4               # px, before a press is a move
EDGE = 40               # px, from the border: the wall scrolls
UNDO = 100
ZOOMS = (0.5, 0.65, 0.8, 1.0, 1.25, 1.5, 2.0)
LOUPE_SIDE = 2560
# The retouched photos shown on the wall: their size, how many are kept.
RETOUCH_SIDE = 800
RETOUCH_KEEP = 200
LOOK_AGAIN = 20_000_000     # µs between two looks at the retouch folder


def _named(one: Wall) -> str:
    """The title of a wall; the first one was called « Wall »."""
    return _('Story wall') if one.title in ('', 'Wall', _('Wall')) \
        else one.title


class WallWindow(Adw.Window):
    """The walls of one project."""

    def __init__(self, page):
        super().__init__(title=_('Story wall'), default_width=1400,
                         default_height=900,
                         application=page.window.get_application(),
                         css_classes=['lighttable-window', 'wall-window'])
        # Belonging to the application, it is hidden when Carnet locks.
        self.get_application().guard.watch(self)
        self.page = page
        self.db = page.db
        self.project = page.project
        self.chapters: list[Chapter] = []
        self._widgets: dict[int, Gtk.Widget] = {}   # id(piece) -> widget
        self._shapes: dict[str, tuple[wall_paper.Edges, float]] = {}
        self._sizes: dict[int, tuple[float, float]] = {}
        self._strips: dict[int, list[Piece]] = {}   # id(piece) -> its strip
        self._selected: list[Piece] = []
        self._current = 0               # the chapter that receives
        self._zoom = ZOOMS.index(1.0)
        self._undo: list[str] = []
        self._redo: list[str] = []
        self._drag: dict | None = None
        self._unveiled = False
        self._handlers: dict[str, tuple] = {}
        self._pending = 0
        self._loupe_uuid = ''
        self._full = Pictures(LOUPE_SIDE, 6, 2, self._full_ready)
        # The photos as developed, when they are (see `ExportCard`).
        self._retouches = Pictures(RETOUCH_SIDE, RETOUCH_KEEP, 2,
                                   self._retouch_ready)
        self._exports = page.window.dashboard.exports
        self._told = self._exports.connect(
            'retouched', lambda _e: self._retouched())
        self._exports.load_choice()
        self._chosen_told = self._exports.connect(
            'choice', lambda _e: self._fill_tray())
        self._looked_at = GLib.get_monotonic_time()

        header = Adw.HeaderBar(css_classes=['lighttable-header'])
        self.window_title = Adw.WindowTitle(title=_('Story wall'))
        header.set_title_widget(self.window_title)
        self.chooser = Gtk.DropDown(model=Gtk.StringList(),
                                    tooltip_text=_('The walls of this '
                                                   'project'))
        self.chooser.connect('notify::selected', lambda *_a: self._chosen())
        header.pack_start(self.chooser)
        walls = Gio.Menu()
        for label, action in ((_('New wall…'), 'new'),
                              (_('Duplicate this wall…'), 'duplicate'),
                              (_('Rename this wall…'), 'rename'),
                              (_('Text of the project…'), 'text'),
                              (_('Delete this wall…'), 'delete')):
            walls.append(label, f'wall.{action}')
        header.pack_start(Gtk.MenuButton(
            icon_name='view-more-symbolic', menu_model=walls,
            tooltip_text=_('Walls')))
        for icon, tip, action in (
                ('edit-undo-symbolic', _('Undo (Ctrl+Z)'), 'undo'),
                ('edit-redo-symbolic', _('Redo (Ctrl+Shift+Z)'), 'redo')):
            header.pack_start(Gtk.Button(icon_name=icon, tooltip_text=tip,
                                         action_name=f'wall.{action}'))
        self.veil_button = Gtk.ToggleButton(
            visible=False, child=Adw.ButtonContent(
                icon_name='view-conceal-symbolic'),
            tooltip_text=_('Show the hidden photos until this window is '
                           'closed'))
        self.veil_button.connect('toggled', self._on_unveil)
        header.pack_start(self.veil_button)
        self.use = Gtk.MenuButton(
            label=_('Use this order'), css_classes=['suggested-action'],
            tooltip_text=_('From the top chapter to the last, and from '
                           'left to right'))
        self.read = Gtk.Button(
            child=Adw.ButtonContent(
                icon_name='media-playback-start-symbolic',
                label=_('Read')),
            action_name='wall.read',
            tooltip_text=_('Read the story, one photo after the other (R)'))
        help_button = Gtk.MenuButton(
            icon_name='help-about-symbolic', tooltip_text=_('Keys'),
            popover=Gtk.Popover(child=Gtk.Label(
                label=_('Drag to move, by the corner to resize\n'
                        'Ctrl+click to select more\n'
                        'Space or double click: see a print large\n'
                        'Delete: take off the wall\n'
                        'P: two prints side by side, or no longer\n'
                        'R: read the story\n'
                        'Ctrl+Z undo · Ctrl+Shift+Z redo\n'
                        '+ − nearer, farther · F full screen\n'
                        'Esc leave'),
                margin_top=12, margin_bottom=12, margin_start=12,
                margin_end=12)))
        # From the right, as on the light table.
        fullscreen = Gtk.Button(icon_name='view-fullscreen-symbolic',
                                tooltip_text=_('Full screen (F)'))
        fullscreen.connect('clicked', lambda _b: self._toggle_fullscreen())
        header.pack_end(fullscreen)
        for icon, tip, step in (
                ('zoom-in-symbolic', _('Nearer (+)'), 1),
                ('zoom-out-symbolic', _('Farther (-)'), -1)):
            button = Gtk.Button(icon_name=icon, tooltip_text=tip)
            button.connect('clicked', lambda _b, s=step: self._on_zoom(s))
            header.pack_end(button)
        header.pack_end(help_button)
        header.pack_end(self.use)
        header.pack_end(self.read)

        self.canvas = Gtk.Fixed(focusable=True, css_classes=['wall'])
        self.scroll = Gtk.ScrolledWindow(child=self.canvas, vexpand=True,
                                         css_classes=['lighttable'])
        self._add_gestures()
        overlay = Gtk.Overlay(child=self.scroll)
        self.loupe_picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.CONTAIN)
        self.loupe_veil = veil_mark()
        shown = Gtk.Overlay(child=self.loupe_picture, vexpand=True,
                            overflow=Gtk.Overflow.HIDDEN)
        shown.add_overlay(self.loupe_veil)
        self.loupe_info = Gtk.Label(css_classes=['loupe-info'],
                                    ellipsize=Pango.EllipsizeMode.END)
        self.loupe = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                             spacing=8, css_classes=['loupe'],
                             visible=False)
        self.loupe.append(shown)
        self.loupe.append(self.loupe_info)
        leave = Gtk.GestureClick()
        leave.connect('released', lambda *_a: self._close_loupe())
        self.loupe.add_controller(leave)
        overlay.add_overlay(self.loupe)

        self.toasts = Adw.ToastOverlay(child=overlay)
        # Not a bottom bar: dragging one moves the window.
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.append(self.toasts)
        body.append(self._build_tray())
        self.reading = Reading(self, self._save, self._stop_reading)
        whole = Gtk.Overlay(child=body)
        whole.add_overlay(self.reading)
        self.view = Adw.ToolbarView(content=whole)
        self.view.add_top_bar(header)
        self.set_content(self.view)
        self._add_actions()
        keys = Gtk.EventControllerKey()
        keys.connect('key-pressed', self._on_key)
        self.add_controller(keys)
        self.connect('close-request', self._on_close)
        for signal in ('notify::default-width', 'notify::fullscreened',
                       'map'):
            self.connect(signal, lambda *_a: self._layout_soon())
        # The project's window closed: its walls too.
        self._leaving = page.connect('unrealize', lambda _p: self.close())
        self._fill_chooser(self.db.get_setting(f'wall:{self.project.uuid}'))
        self.canvas.grab_focus()
        self.connect('notify::is-active', lambda *_a: self._on_active())
        self._exports.look_again()

    def _on_close(self, _window) -> bool:
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = 0
        for item, handler in self._handlers.values():
            item.disconnect(handler)
        self._handlers = {}
        if self._leaving:
            self.page.disconnect(self._leaving)
            self._leaving = 0
        if self._told:
            self._exports.disconnect(self._told)
            self._exports.disconnect(self._chosen_told)
            self._told = 0
        for binding in self._bindings:
            binding.unbind()
        self._bindings = []
        self.reading.stop()
        self._full.close()
        self._retouches.close()
        return False

    # -- which wall -------------------------------------------------------

    def _fill_chooser(self, uuid: str) -> None:
        """The walls of the project (a first one made if there is none),
        `uuid` shown."""
        self._walls = self.db.walls(self.project.id)
        if not self._walls:
            self._walls = [self._create(_('Story wall'))]
        self._filling = True
        self.chooser.set_model(Gtk.StringList.new(
            [f'{_named(w)} · '
             f'{len(wall.photos(wall.parse(w.content)))}'
             for w in self._walls]))
        self.chooser.set_selected(next(
            (i for i, w in enumerate(self._walls) if w.uuid == uuid), 0))
        self.chooser.set_visible(len(self._walls) > 1)
        self._filling = False
        self._chosen()

    def _create(self, title: str, content: str = '') -> Wall:
        return self.db.save_wall(Wall(
            None, self.project.id, title,
            content or wall.dump([Chapter(_('Chapter %d') % 1)])))

    def _chosen(self) -> None:
        index = self.chooser.get_selected()
        if self._filling or not 0 <= index < len(self._walls):
            return
        self.wall = self._walls[index]
        self.db.set_setting(f'wall:{self.project.uuid}', self.wall.uuid)
        self._undo, self._redo = [], []
        self._current = 0
        self._show(self.wall.content)

    def reload(self) -> None:
        """The media were read again (an import, another computer): the
        wall follows, unless something is being moved."""
        if self._drag is not None or self.reading.get_visible():
            return
        fresh = next((w for w in self.db.walls(self.project.id)
                      if w.uuid == self.wall.uuid), None)
        if fresh is None:
            self._fill_chooser('')
            return
        if fresh.content != self.wall.content:
            self._undo, self._redo = [], []
        self.wall = fresh
        self._show(fresh.content)

    def _show(self, content: str) -> None:
        self.chapters = wall.parse(content) or [Chapter()]
        self._selected = []
        self._layout()

    def _save(self) -> None:
        """What was changed is kept, and can be undone."""
        wall.mend(self.chapters)
        self._arrange()
        content = wall.dump(self.chapters)
        if content != self.wall.content:
            self._undo = [*self._undo, self.wall.content][-UNDO:]
            self._redo = []
            self._keep(content)
        self._layout()

    def _keep(self, content: str) -> None:
        self.wall.content = content
        self.db.save_wall(self.wall)

    def _step(self, back: list[str], forth: list[str]) -> None:
        if back:
            forth.append(self.wall.content)
            self._keep(back.pop())
            self._show(self.wall.content)

    def _add_actions(self) -> None:
        group = Gio.SimpleActionGroup()
        self._actions = {}
        for name, callback in (
                ('new', lambda: self._ask(
                    _('New wall'), _('Wall %d') % (len(self._walls) + 1),
                    lambda title: self._fill_chooser(
                        self._create(title).uuid))),
                ('duplicate', lambda: self._ask(
                    _('Duplicate this wall'),
                    _('%s (copy)') % _named(self.wall),
                    lambda title: self._fill_chooser(self._create(
                        title, self.wall.content).uuid))),
                ('rename', lambda: self._ask(
                    _('Rename this wall'), self.wall.title, self._rename)),
                ('read', self._read),
                ('text', self._write_project),
                ('delete', self._delete_wall),
                ('undo', lambda: self._step(self._undo, self._redo)),
                ('redo', lambda: self._step(self._redo, self._undo))):
            action = Gio.SimpleAction(name=name)
            action.connect('activate', lambda _a, _v, cb=callback: cb())
            group.add_action(action)
            self._actions[name] = action
        # The chapter whose order is used; -1 for the whole wall.
        for name, callback in (('offer', self._offer),
                               ('deliver', self._deliver),
                               ('quotes', self._send_quotes)):
            action = Gio.SimpleAction(name=name,
                                      parameter_type=GLib.VariantType('i'))
            action.connect('activate', lambda _a, value, cb=callback:
                           cb(self._part(value.unpack())))
            group.add_action(action)
        self.insert_action_group('wall', group)

    def _rename(self, title: str) -> None:
        self.wall.title = title
        self.db.save_wall(self.wall)
        self._fill_chooser(self.wall.uuid)

    def _delete_wall(self) -> None:
        dialog = Adw.AlertDialog(
            heading=_('Delete this wall?'),
            body=_('The photos and the sentences stay in the project; only '
                   'the way they are laid out here is lost.'))
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('delete', _('Delete'))
        dialog.set_response_appearance('delete',
                                       Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response('cancel')

        def answered(_dialog, response: str) -> None:
            if response == 'delete':
                self.db.delete_wall(self.wall.id)
                self._fill_chooser('')
        dialog.connect('response', answered)
        dialog.present(self)

    def _ask(self, heading: str, text: str, done,
             long: bool = False) -> None:
        """A short text, or the words of a slip (`long`)."""
        dialog = Adw.AlertDialog(heading=heading)
        if long:
            view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                top_margin=8, bottom_margin=8,
                                left_margin=10, right_margin=10,
                                accepts_tab=False)
            view.get_buffer().set_text(text)
            child = Gtk.ScrolledWindow(child=view, min_content_height=110,
                                       css_classes=['card'])
            field = view

            def said() -> str:
                buffer = view.get_buffer()
                return buffer.get_text(*buffer.get_bounds(), False)
        else:
            child = field = Gtk.Entry(text=text, activates_default=True)

            def said() -> str:
                return field.get_text()
        dialog.set_extra_child(child)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('ok', _('OK'))
        dialog.set_response_appearance('ok',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('ok')
        dialog.set_close_response('cancel')
        dialog.connect('response', lambda _d, answer: done(said().strip())
                       if answer == 'ok' and said().strip() else None)
        dialog.present(self)
        field.grab_focus()

    def _write(self, heading: str, body: str, text: str, done) -> None:
        """A longer text, with its styles (Markdown)."""
        dialog = Adw.AlertDialog(heading=heading, body=body,
                                 prefer_wide_layout=True)
        view = RichTextView(top_margin=10, bottom_margin=10,
                            left_margin=12, right_margin=12, vexpand=True)
        view.set_blocks(load_blocks(text, MARKDOWN))
        bar = FormatBar(view)
        bar.set_spacing(4)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      width_request=480)
        box.append(bar)
        box.append(Gtk.ScrolledWindow(
            child=view, min_content_height=260, css_classes=['card'],
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        dialog.set_extra_child(box)
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('ok', _('OK'))
        dialog.set_response_appearance('ok',
                                       Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response('cancel')
        dialog.connect('response', lambda _d, answer: done(
            to_markdown(view.get_blocks()).strip())
            if answer == 'ok' else None)
        dialog.present(self)
        view.grab_focus()

    def _write_project(self) -> None:
        project = self.page.window.project

        def done(text: str) -> None:
            if text != project.summary:
                self.db.set_pitch(project.id, project.pitch_title, text)
                project.summary = text
        self._write(_('Text of the project'),
                    _('In the PDF offered to editors, before the photos.'),
                    project.summary, done)

    def _write_chapter(self, chapter: Chapter) -> None:
        def done(text: str) -> None:
            chapter.text = text
            self._save()
        self._write(chapter.title or _('Untitled chapter'),
                    _('In the PDF offered to editors, before the photos of '
                      'this chapter, if you choose one text per chapter or '
                      'export this chapter alone.'),
                    chapter.text, done)

    # -- drawing the wall -------------------------------------------------

    @property
    def _scale(self) -> float:
        return ZOOMS[self._zoom]

    @staticmethod
    def _top(index: int) -> int:
        return TOP + index * (BAND + BETWEEN)

    def _items(self) -> dict:
        return {item.media.uuid: item for item in self.page._items}

    # -- the retouched photos ----------------------------------------------

    def _on_active(self) -> None:
        """Back from the RAW editor: another photo may be developed."""
        now = GLib.get_monotonic_time()
        if self.is_active() and now - self._looked_at > LOOK_AGAIN:
            self._looked_at = now
            self._exports.look_again()

    def _key(self, uuid: str) -> str:
        """A photo in `Pictures`: exported again, it is read again."""
        retouch = self._exports.retouch(uuid)
        return f'{uuid}:{retouch[1]}:{retouch[0]}' if retouch else uuid

    def _texture(self, item) -> Gdk.Texture | None:
        """A photo as retouched, else as in Media (also until the first
        is read, and when it cannot be)."""
        return self._retouches.get(self._key(item.media.uuid)) \
            or item.texture

    def _want_retouches(self) -> None:
        """Those of the wall first, then those of the tray."""
        uuids = [*wall.photos(self.chapters), *self._thumbs]
        self._retouches.want([
            (self._key(uuid), retouch[0]) for uuid in uuids
            if (retouch := self._exports.retouch(uuid)) is not None])

    def _retouched(self) -> None:
        self._tray_shown = None
        self._layout_soon()
        if self._loupe_uuid:
            self._open_loupe(self._loupe_uuid)

    def _retouch_ready(self, key: str) -> None:
        uuid = key.partition(':')[0]
        thumb = self._thumbs.get(uuid)
        if thumb is not None:
            thumb.set_paintable(self._retouches.get(key))
        else:
            self._layout_soon()

    def _layout_soon(self) -> None:
        if not self._pending:
            self._pending = GLib.timeout_add(60, self._layout_now)

    def _layout_now(self) -> bool:
        self._pending = 0
        if self._drag is None:
            self._layout()
        return GLib.SOURCE_REMOVE

    def _arrange(self) -> None:
        """The chapters kept tidy, laid out again."""
        self._measure()
        heights: dict[int, float] = {}

        def height(piece: Piece) -> float:
            if piece.kind == PRINT:
                return self._size(piece)[1]
            if id(piece) not in heights:
                paper = self._draw(piece, None, 0)
                self.canvas.put(paper, 0, 0)    # with the style it has there
                width = round(piece.w * self._scale)
                heights[id(piece)] = paper.measure(
                    Gtk.Orientation.VERTICAL, width)[1] / self._scale
                self.canvas.remove(paper)
            return heights[id(piece)]
        for chapter in self.chapters:
            if chapter.tidy:
                wall.tidy(chapter, height, lambda p: self._size(p)[0],
                          wall.strips(chapter, self._on_strip))

    # -- prints and film ---------------------------------------------------

    def _shape(self, uuid: str) -> tuple[wall_paper.Edges, float]:
        """What surrounds a photo, and its height over its width. It is on
        film until it is developed; one that is gone stays a print."""
        return self._shapes.get(uuid) or self._new_shape(
            uuid, self._items().get(uuid))

    def _new_shape(self, uuid: str, item) -> tuple[wall_paper.Edges, float]:
        ratio = self._ratio(item)
        return wall_paper.edges(
            item is None or self._exports.retouch(uuid) is not None,
            ratio), ratio

    def _on_strip(self, piece: Piece) -> bool:
        """An upright photo keeps its own piece of film, turned."""
        return self._shape(piece.media)[0] == wall_paper.FILM

    def _measure(self) -> None:
        """How large each photo is shown: as it was made, within its
        chapter; on a strip, all of the same height."""
        self._sizes, self._strips = {}, {}
        items = self._items()
        self._shapes = {uuid: self._new_shape(uuid, items.get(uuid))
                        for uuid in wall.photos(self.chapters)}
        for chapter in self.chapters:
            for piece in chapter.pieces:
                if piece.kind == PRINT:
                    self._sizes[id(piece)] = self._alone(piece)
            for strip in wall.strips(chapter, self._on_strip):
                tall = median_low(self._sizes[id(p)][1] for p in strip)
                for piece in strip:
                    self._strips[id(piece)] = strip
                    self._sizes[id(piece)] = wall_paper.width(
                        wall_paper.FILM, tall,
                        self._shape(piece.media)[1]), tall

    def _alone(self, piece: Piece) -> tuple[float, float]:
        edges, ratio = self._shape(piece.media)
        wide = min(piece.w, wall_paper.width(edges, TALLEST, ratio))
        return wide, wall_paper.height(edges, wide, ratio)

    def _size(self, piece: Piece) -> tuple[float, float]:
        """Of a photo, as it is shown (not zoomed)."""
        return self._sizes.get(id(piece)) or self._alone(piece)

    def _put_strip(self, strip: list[Piece], top: int) -> None:
        """What is behind the frames of a strip, for its shadow."""
        scale, last = self._scale, strip[-1]
        left = round(strip[0].x * scale)
        behind = Gtk.Box(css_classes=['wall-strip'], can_target=False)
        behind.set_size_request(
            round((last.x + self._size(last)[0]) * scale) - left,
            round(self._size(last)[1] * scale))
        self.canvas.put(behind, left, round((top + strip[0].y) * scale))
        self._frames.append(behind)

    def _resize_strip(self, strip: list[Piece], tall: float) -> None:
        """Its photos keep the same height, one against the other."""
        scale, x = self._scale, strip[0].x
        for piece in strip:
            wide = wall_paper.width(wall_paper.FILM, tall,
                                    self._shape(piece.media)[1])
            piece.w = max(wall.NARROWEST, min(wall.WIDEST, wide))
            piece.x = x
            widget = self._widgets[id(piece)]
            widget.resize(wide * scale, tall * scale)
            self.canvas.move(widget, x * scale, (
                self._top(self._where(piece)) + piece.y) * scale)
            x += wide

    def _layout(self) -> None:
        """Everything drawn again, from the chapters."""
        scale = self._scale
        clear_box(self.canvas)
        self._widgets = {}
        self._frames = []
        self._arrange()
        items = self._items()
        width = max([p.x + p.w for c in self.chapters for p in c.pieces],
                    default=0) + 500
        width = max(width, 1300, self.scroll.get_width() / scale)
        self._bands = []
        number, veiled = 0, 0
        self._current = min(self._current, len(self.chapters) - 1)
        for index, chapter in enumerate(self.chapters):
            top = self._top(index)
            band = Gtk.Box(css_classes=['wall-band'])
            if index == self._current:
                band.add_css_class('current')
            band.set_size_request(round((width - 32) * scale),
                                  round(BAND * scale))
            self.canvas.put(band, 16 * scale, top * scale)
            self._bands.append(band)
            for one, other in self._couples(chapter):
                self._put_couple(one, other, top)
            for strip in wall.strips(chapter, self._on_strip):
                self._put_strip(strip, top)
            self.canvas.put(self._chapter_head(index, chapter),
                            28 * scale, (top + 10) * scale)
            numbers = {}
            for piece in chapter.ordered():
                item = items.get(piece.media)
                if piece.kind == PRINT and item is not None:
                    number += 1
                    numbers[id(piece)] = number
                    veiled += item.media.veiled
            for piece in chapter.pieces:
                widget = self._draw(piece, items.get(piece.media),
                                    numbers.get(id(piece), 0))
                self._widgets[id(piece)] = widget
                self.canvas.put(widget, round(piece.x * scale),
                                round((top + piece.y) * scale))
        self._raise(self._selected)
        if not any(chapter.pieces for chapter in self.chapters):
            self.canvas.put(Gtk.Label(
                label=_('Drag the photos here from the strip below, or '
                        'click them'), css_classes=['wall-count']),
                LEFT * scale, (TOP + BAND / 2 - 10) * scale)
        add = Gtk.Button(child=Adw.ButtonContent(
            icon_name='list-add-symbolic', label=_('New chapter')),
            css_classes=['flat'])
        add.connect('clicked', lambda _b: self._new_chapter())
        bottom = self._top(len(self.chapters))
        self.canvas.put(add, 16 * scale, bottom * scale)
        self.canvas.set_size_request(round(width * scale),
                                     round(bottom * scale) + 60)
        photos = wall.photos(self.chapters)
        quotes = wall.clips(self.chapters)
        parts = [ngettext('%d print', '%d prints', len(photos))
                 % len(photos)]
        if quotes:
            parts.append(ngettext('%d quote', '%d quotes', len(quotes))
                         % len(quotes))
        self.window_title.set_title(_named(self.wall))
        self.window_title.set_subtitle(' · '.join(parts))
        self.veil_button.get_child().set_label(
            ngettext('%d hidden', '%d hidden', veiled) % veiled)
        self.veil_button.set_visible(bool(veiled))
        self._actions['undo'].set_enabled(bool(self._undo))
        self._actions['redo'].set_enabled(bool(self._redo))
        self.use.set_menu_model(self._use_menu())
        self.use.set_sensitive(bool(photos or quotes))
        self._actions['read'].set_enabled(bool(wall.steps(self.chapters)))
        self._fill_tray()
        self._want_retouches()

    def _chapter_head(self, index: int, chapter: Chapter) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_size_request(round((LEFT - 44) * self._scale), -1)
        title = Gtk.Label(label=chapter.title or _('Untitled chapter'),
                          xalign=0, wrap=True, lines=3, max_width_chars=1,
                          hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                          wrap_mode=Pango.WrapMode.WORD_CHAR,
                          css_classes=['wall-chapter'])
        _sized(title, 1.2 * self._scale)
        rename = Gtk.Button(child=title, css_classes=['flat',
                                                      'wall-title'],
                            tooltip_text=_('Rename this chapter'))
        rename.connect('clicked', lambda _b: self._ask(
            _('Rename this chapter'), chapter.title,
            lambda text: self._title(chapter, text)))
        box.append(rename)
        prints = sum(1 for p in chapter.pieces if p.kind == PRINT)
        quotes = sum(1 for p in chapter.pieces if p.kind == QUOTE)
        parts = [ngettext('%d print', '%d prints', prints) % prints]
        if quotes:
            parts.append(ngettext('%d quote', '%d quotes', quotes)
                         % quotes)
        count = Gtk.Label(label=' · '.join(parts), xalign=0, wrap=True,
                          max_width_chars=1, css_classes=['wall-count'])
        _sized(count, 0.85 * self._scale)
        box.append(count)
        words = Gtk.Label(
            label=' '.join(to_plain(chapter.text, MARKDOWN).split())
            or _('Add a text…'), xalign=0, wrap=True, lines=3,
            max_width_chars=1, hexpand=True,
            ellipsize=Pango.EllipsizeMode.END,
            wrap_mode=Pango.WrapMode.WORD_CHAR, css_classes=['wall-words'])
        _sized(words, 0.85 * self._scale)
        write = Gtk.Button(child=words, css_classes=['flat', 'wall-title'],
                           tooltip_text=_('The text of this chapter, for '
                                          'the PDF'))
        write.connect('clicked', lambda _b: self._write_chapter(chapter))
        box.append(write)
        menu = Gio.Menu()
        group = Gio.SimpleActionGroup()
        last = len(self.chapters) - 1
        for name, label, usable, callback in (
                ('slip', _('Add a slip of paper…'), True,
                 lambda: self._ask(_('Slip of paper'), '', lambda text:
                                   self._pin(Piece(SLIP, text=text,
                                                   w=wall.WIDTHS[SLIP]),
                                             index), long=True)),
                ('tidy', _('Tidy up'), True, lambda: self._tidy(chapter)),
                ('up', _('Move up'), index > 0,
                 lambda: self._move_chapter(index, -1)),
                ('down', _('Move down'), index < last,
                 lambda: self._move_chapter(index, 1)),
                ('delete', _('Delete this chapter'), last > 0,
                 lambda: self._delete_chapter(index))):
            menu.append(label, f'chapter.{name}')
            action = Gio.SimpleAction(name=name, enabled=usable) \
                if name != 'tidy' else Gio.SimpleAction.new_stateful(
                    name, None, GLib.Variant('b', chapter.tidy))
            action.connect('activate', lambda _a, _v, cb=callback: cb())
            group.add_action(action)
        more = Gtk.MenuButton(icon_name='view-more-horizontal-symbolic',
                              menu_model=menu, halign=Gtk.Align.START,
                              css_classes=['flat'],
                              tooltip_text=_('This chapter'))
        more.insert_action_group('chapter', group)
        box.append(more)
        return box

    def _draw(self, piece: Piece, item, number: int) -> Gtk.Widget:
        """A print, a sentence or a slip of paper."""
        width = round(piece.w * self._scale)
        if piece.kind == PRINT:
            widget = self._draw_print(piece, item, number)
        else:
            slip = piece.kind == SLIP
            widget = TapedPaper(self._scale, piece.text, spacing=4,
                                css_classes=['wall-slip' if slip
                                             else 'wall-quote'])
            text = ' '.join(piece.text.split()) if not slip else piece.text
            words = Gtk.Label(
                label=text if slip else f'« {text} »', xalign=0, wrap=True,
                max_width_chars=1, lines=6, hexpand=True,
                ellipsize=Pango.EllipsizeMode.END,
                wrap_mode=Pango.WrapMode.WORD_CHAR)
            _sized(words, self._scale)
            widget.append(words)
            widget.set_tooltip_text(text)
            if not slip:
                clock = f'{piece.start // 60000:02d}:' \
                    f'{piece.start // 1000 % 60:02d}'
                who = Gtk.Label(
                    label=f'{piece.who} · {clock}' if piece.who else clock,
                    xalign=0, max_width_chars=1, css_classes=['wall-who'],
                    ellipsize=Pango.EllipsizeMode.END)
                _sized(who, 0.8 * self._scale)
                widget.append(who)
            widget.set_size_request(width, -1)
        if any(piece is p for p in self._selected):
            widget.add_css_class('chosen')
        return widget

    def _draw_print(self, piece: Piece, item, number: int) -> Gtk.Widget:
        """A photo: a print when it is developed, else on film."""
        scale = self._scale
        wide, tall = [side * scale for side in self._size(piece)]
        if item is None:
            paper = Gtk.Overlay(css_classes=['wall-print'])
            paper.set_size_request(round(wide), round(tall))
            paper.set_child(Gtk.Label(
                label=_('No longer in the project'), wrap=True,
                max_width_chars=1, justify=Gtk.Justification.CENTER,
                css_classes=['wall-gone']))
            return paper
        edges = self._shape(piece.media)[0]
        strip = self._strips.get(id(piece), [piece])
        if len(strip) > 1:      # no gap between two frames, once rounded
            wide = round((piece.x + wide / scale) * scale) \
                - round(piece.x * scale)
        paper = TapedPhoto(self._texture(item), edges, scale, number,
                           piece.media, len(strip) > 1,
                           piece.x - strip[0].x, piece is strip[0],
                           piece is strip[-1])
        paper.resize(wide, tall)
        paper.cover(item.media.veiled and not self._unveiled)
        if self.page.protected_names(item.media):
            paper.warn()
        if piece.doubt:
            paper.flag(_('Does not fit'))
        told = [item.media.caption] if item.media.caption else []
        if edges != wall_paper.MARGINS:
            told.append(_('Not developed yet'))
        paper.set_tooltip_text('\n'.join(told) or None)
        self._follow(item)
        return paper

    def _follow(self, item) -> None:
        """Its picture comes later, with its shape."""
        uuid = item.media.uuid
        known = self._handlers.get(uuid)
        if known is None or known[0] is not item:
            if known is not None:
                known[0].disconnect(known[1])
            self._handlers[uuid] = (item, item.connect(
                'notify::texture', lambda *_a: self._layout_soon()))
        self.page.loader.request(item)

    def _ratio(self, item) -> float:
        """Height over width, as the picture is seen."""
        texture = self._texture(item) if item is not None else None
        if texture is not None:
            return texture.get_height() / texture.get_width()
        media = item.media if item is not None else None
        if media is not None and media.width and media.height:
            return media.height / media.width
        return 2 / 3

    # -- chapters ---------------------------------------------------------

    def _title(self, chapter: Chapter, text: str) -> None:
        chapter.title = text
        self._save()

    def _tidy(self, chapter: Chapter) -> None:
        """Kept tidy by Carnet, or laid out by hand (each photo of a strip
        is then on its own, as large as it was shown)."""
        for piece in chapter.pieces:
            if id(piece) in self._strips:
                piece.w = self._size(piece)[0]
        wall.keep_tidy(chapter, not chapter.tidy)
        self._save()

    def _new_chapter(self) -> None:
        self.chapters.append(Chapter(
            _('Chapter %d') % (len(self.chapters) + 1)))
        self._current = len(self.chapters) - 1
        self._save()

    def _move_chapter(self, index: int, step: int) -> None:
        self.chapters.insert(index + step, self.chapters.pop(index))
        self._current = index + step
        self._save()

    def _delete_chapter(self, index: int) -> None:
        """What was pinned there goes back to the tray (or undo)."""
        self.chapters.pop(index)
        self._selected = []
        self._save()

    # -- pieces -----------------------------------------------------------

    def _pin(self, piece: Piece, index: int, x: float | None = None,
             y: float = GAP) -> None:
        """Pin something in a chapter: there, or after the others."""
        self._current = index = max(0, min(index, len(self.chapters) - 1))
        chapter = self.chapters[index]
        piece.y = max(0, min(y, BAND - 60))
        if x is None:
            piece.x = chapter.free_place()
            chapter.pieces.append(piece)
        else:
            wall.drop(chapter, piece, x)
        self._selected = [piece]
        self._save()

    def _new_print(self, uuid: str) -> Piece:
        edges, ratio = self._shape(uuid)
        wide = wall_paper.width(edges, NEW_HEIGHT, ratio)
        return Piece(PRINT, media=uuid,
                     w=max(wall.NARROWEST, min(wall.WIDEST, wide)))

    @staticmethod
    def _new_quote(clip) -> Piece:
        return Piece(QUOTE, w=wall.WIDTHS[QUOTE], media=clip.media,
                     text=clip.text, who=clip.who, start=clip.start,
                     end=clip.end)

    def _remove(self) -> None:
        if not self._selected:
            return
        gone = {id(p) for p in self._selected}
        for chapter in self.chapters:
            chapter.pieces = [p for p in chapter.pieces
                              if id(p) not in gone]
        self._selected = []
        self._save()

    def _edit(self, piece: Piece) -> None:
        def done(text: str) -> None:
            piece.text = text
            self._save()
        self._ask(_('Slip of paper'), piece.text, done, long=True)

    # -- pairs ------------------------------------------------------------

    def _couples(self, chapter: Chapter) -> list[tuple[Piece, Piece]]:
        pieces = chapter.ordered()
        return [(one, other) for one, other in zip(pieces, pieces[1:])
                if one.pair and one.pair == other.pair]

    def _put_couple(self, one: Piece, other: Piece, top: int) -> None:
        """The frame behind the two prints of a pair."""
        scale, edge = self._scale, 7
        low = max(p.y + self._size(p)[1] for p in (one, other))
        high = min(one.y, other.y)
        frame = Gtk.Box(css_classes=['wall-pair'], can_target=False)
        frame.set_size_request(
            round((other.x + self._size(other)[0] - one.x
                   + 2 * edge) * scale),
            round((low - high + 2 * edge) * scale))
        self.canvas.put(frame, (one.x - edge) * scale,
                        max(0, (top + high - edge) * scale))
        self._frames.append(frame)

    def _with_partners(self, pieces: list[Piece]) -> list[Piece]:
        """Two prints of a pair are moved together."""
        found = list(pieces)
        for piece in pieces:
            other = wall.partner(self.chapters, piece)
            if other is not None and not any(p is other for p in found):
                found.append(other)
        return found

    def _to_join(self) -> list[Piece] | None:
        """The two prints selected, when they can become a pair."""
        chosen = self._selected
        if len(chosen) == 2 and all(p.kind == PRINT for p in chosen) and \
                chosen[0].media != chosen[1].media and not (
                    chosen[0].pair and chosen[0].pair == chosen[1].pair):
            return chosen
        return None

    def _join(self) -> None:
        wall.join(self.chapters, *self._selected)
        self._save()

    def _part_couple(self, pieces: list[Piece]) -> None:
        for piece in self._with_partners(pieces):
            piece.pair = ''
        self._save()

    def _fits(self, piece: Piece) -> None:
        piece.doubt = False
        self._save()

    # -- the mouse --------------------------------------------------------

    def _add_gestures(self) -> None:
        drag = Gtk.GestureDrag()
        drag.connect('drag-begin', self._drag_begin)
        drag.connect('drag-update', self._drag_update)
        drag.connect('drag-end', self._drag_end)
        self.canvas.add_controller(drag)
        click = Gtk.GestureClick()
        click.connect('released', self._on_click)
        self.canvas.add_controller(click)
        drag.group(click)
        second = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        second.connect('pressed', self._on_menu)
        self.canvas.add_controller(second)
        target = Gtk.DropTarget.new(GObject.TYPE_STRING,
                                    Gdk.DragAction.COPY)
        target.connect('drop', self._on_drop)
        self.canvas.add_controller(target)

    def _at(self, x: float, y: float) -> tuple[Piece | None, bool]:
        """What is under the pointer, and whether it is on the corner
        that resizes it."""
        for chapter in reversed(self.chapters):
            for piece in reversed(chapter.pieces):
                widget = self._widgets.get(id(piece))
                if widget is None:
                    continue
                found, box = widget.compute_bounds(self.canvas)
                if found and box.contains_point(
                        Graphene.Point().init(x, y)):
                    corner = x > box.get_x() + box.get_width() - HANDLE \
                        and y > box.get_y() + box.get_height() - HANDLE
                    return piece, corner
        return None, False

    def _where(self, piece: Piece) -> int:
        return next(i for i, c in enumerate(self.chapters)
                    if any(p is piece for p in c.pieces))

    def _band_at(self, y: float) -> int:
        """The chapter at a height of the wall (not zoomed)."""
        index = int((y - TOP + BETWEEN / 2) // (BAND + BETWEEN))
        return max(0, min(index, len(self.chapters) - 1))

    def _drag_begin(self, gesture, x: float, y: float) -> None:
        self.canvas.grab_focus()
        piece, corner = self._at(x, y)
        more = gesture.get_current_event_state() & (
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)
        chosen = any(p is piece for p in self._selected)
        if piece is None:
            self._select([] if not more else self._selected)
            self._make_current(self._band_at(y / self._scale))
            return
        if more:
            self._select([p for p in self._selected if p is not piece]
                         if chosen else [*self._selected, piece])
        elif not chosen:
            self._select([piece])
        self._make_current(self._where(piece))
        self._drag = {
            'piece': piece, 'corner': corner and not more, 'moved': False,
            'alone': chosen and not more,
            'width': self._size(piece)[0] if piece.kind == PRINT
            else piece.w,
            'from': [(p, p.x, self._top(self._where(p)) + p.y)
                     for p in (self._with_partners(self._selected)
                               if not corner else [piece])]}
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _drag_update(self, _gesture, dx: float, dy: float) -> None:
        drag = self._drag
        if drag is None:
            return
        if not drag['moved']:
            if abs(dx) + abs(dy) < MOVED:
                return
            drag['moved'] = True
            for frame in self._frames:
                frame.set_visible(False)
            self._raise([piece for piece, _x, _y in drag['from']])
        scale = self._scale
        if drag['corner']:
            piece = drag['piece']
            piece.w = self._fitting(piece, drag['width'] + dx / scale)
            widget = self._widgets[id(piece)]
            if id(piece) in self._strips:
                self._resize_strip(self._strips[id(piece)],
                                   self._alone(piece)[1])
            elif piece.kind == PRINT:
                wide, tall = self._sizes[id(piece)] = self._alone(piece)
                widget.set_size_request(round(wide * scale),
                                        round(tall * scale))
            else:
                widget.set_size_request(round(piece.w * scale), -1)
            return
        for piece, x, y in drag['from']:
            self.canvas.move(self._widgets[id(piece)],
                             max(0, x * scale + dx), max(0, y * scale + dy))
        self._scroll_near(self._widgets[id(drag['piece'])])

    def _fitting(self, piece: Piece, width: float) -> float:
        """A width that keeps the piece within its chapter."""
        width = max(wall.NARROWEST, min(wall.WIDEST, width))
        if piece.kind == PRINT:
            edges, ratio = self._shape(piece.media)
            width = min(width, wall_paper.width(edges, TALLEST, ratio))
        return width

    def _scroll_near(self, widget: Gtk.Widget) -> None:
        """What is moved to the border pulls the wall along."""
        found, box = widget.compute_bounds(self.scroll)
        if not found:
            return
        for adjustment, low, size, view in (
                (self.scroll.get_hadjustment(), box.get_x(),
                 box.get_width(), self.scroll.get_width()),
                (self.scroll.get_vadjustment(), box.get_y(),
                 box.get_height(), self.scroll.get_height())):
            if low < 0:
                adjustment.set_value(adjustment.get_value() - EDGE)
            elif low + size > view:
                adjustment.set_value(adjustment.get_value() + EDGE)

    def _drag_end(self, _gesture, dx: float, dy: float) -> None:
        drag, self._drag = self._drag, None
        if drag is None:
            return
        if not drag['moved']:
            if drag['alone'] and len(self._selected) > 1:
                self._select([drag['piece']])
            return
        if drag['corner']:
            self._save()
            return
        scale = self._scale
        couples: dict[str, int] = {}    # a pair stays in one chapter
        for piece, x, y in drag['from']:
            height = self._widgets[id(piece)].get_height() / scale
            x, y = x + dx / scale, y + dy / scale
            index = self._band_at(y + height / 2)
            if piece.pair:
                index = couples.setdefault(piece.pair, index)
            chapter = self.chapters[self._where(piece)]
            chapter.pieces = [p for p in chapter.pieces if p is not piece]
            piece.y = max(0, min(y - self._top(index),
                                 max(0, BAND - height)))
            wall.drop(self.chapters[index], piece, x)
            self._current = index
        self._save()

    def _select(self, pieces: list[Piece]) -> None:
        self._selected = pieces
        chosen = {id(p) for p in pieces}
        for key, widget in self._widgets.items():
            if key in chosen:
                widget.add_css_class('chosen')
            else:
                widget.remove_css_class('chosen')
        self._raise(pieces)

    def _raise(self, pieces: list[Piece]) -> None:
        """Above the others, whose edge would hide what surrounds it."""
        for piece in pieces:
            widget = self._widgets.get(id(piece))
            if widget is not None:
                widget.insert_before(self.canvas, None)

    def _make_current(self, index: int) -> None:
        self._current = index
        for number, band in enumerate(self._bands):
            if number == index:
                band.add_css_class('current')
            else:
                band.remove_css_class('current')

    def _on_click(self, _gesture, presses: int, x: float,
                  y: float) -> None:
        piece, _corner = self._at(x, y)
        if presses != 2 or piece is None:
            return
        if piece.kind == SLIP:
            self._edit(piece)
        elif piece.kind == PRINT:
            self._open_loupe(piece.media)

    def _on_menu(self, _gesture, _presses: int, x: float,
                 y: float) -> None:
        piece, _corner = self._at(x, y)
        if piece is None:
            return
        if not any(p is piece for p in self._selected):
            self._select([piece])
        menu = Gio.Menu()
        group = Gio.SimpleActionGroup()
        entries = []
        item = self._items().get(piece.media) \
            if piece.kind in (PRINT, QUOTE) else None
        if item is not None:
            files = Gio.Menu()
            files.append(_('Open'), 'piece.open')
            files.append_submenu(_('Open with'), open_with_menu(
                self.db, kind_of_media(item.media), 'piece.open-with',
                'piece.open-other'))
            menu.append_section(None, files)
            action = Gio.SimpleAction(name='open')
            action.connect('activate', lambda _a, _v:
                           self.page.open_item(item, self))
            group.add_action(action)
            action = Gio.SimpleAction(name='open-other')
            action.connect('activate', lambda _a, _v:
                           self.page.open_item_with(item, self))
            group.add_action(action)
            action = Gio.SimpleAction(name='open-with',
                                      parameter_type=GLib.VariantType('s'))
            action.connect('activate', lambda _a, choice:
                           self.page.open_item(item, self,
                                               choice.unpack()))
            group.add_action(action)
        if piece.kind == PRINT and item is not None:
            entries += [('large', _('See it large'),
                         lambda: self._open_loupe(piece.media)),
                        ('media', _('Show in Media'),
                         lambda: self._show_in_media(piece.media))]
        if self._to_join() is not None:
            entries.append(('join', _('Show side by side'), self._join))
        elif piece.pair:
            entries.append(('part', _('No longer side by side'),
                            lambda: self._part_couple([piece])))
        if piece.doubt:
            entries.append(('fits', _('It fits: remove the mark'),
                            lambda: self._fits(piece)))
        if piece.kind == QUOTE and item is not None:
            entries.append(('media', _('Show the interview in Media'),
                            lambda: self._show_in_media(piece.media)))
        if piece.kind == SLIP:
            entries.append(('edit', _('Edit…'), lambda: self._edit(piece)))
        entries.append(('remove', _('Take off the wall'), self._remove))
        others = Gio.Menu()
        menu.append_section(None, others)
        for name, label, callback in entries:
            others.append(label, f'piece.{name}')
            action = Gio.SimpleAction(name=name)
            action.connect('activate', lambda _a, _v, cb=callback: cb())
            group.add_action(action)
        popover = Gtk.PopoverMenu.new_from_model(menu)
        popover.insert_action_group('piece', group)
        # Not in the scrolled window: it never lets its menus grow, and
        # the end of « Open with » would be cut off.
        over = self.scroll.get_parent()
        popover.set_parent(over)
        popover.set_has_arrow(False)
        found, point = self.canvas.compute_point(
            over, Graphene.Point().init(x, y))
        rect = Gdk.Rectangle()
        rect.x, rect.y = (int(point.x), int(point.y)) if found else (0, 0)
        rect.width = rect.height = 1
        popover.set_pointing_to(rect)
        popover.connect('closed', lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def toast(self, message: str) -> None:
        """What Media says of a file, said here."""
        self.toasts.add_toast(Adw.Toast(title=message))

    def _show_in_media(self, uuid: str) -> None:
        window = self.page.window
        window.stack.set_visible_child_name('media')
        self.page.select_uuid(uuid, on_its_day=True)
        window.present()

    def _on_drop(self, _target, value: str, x: float, y: float) -> bool:
        """Something of the tray, dropped on the wall."""
        kind, _colon, what = value.partition(':')
        piece = None
        if kind == PRINT and what in self._items():
            piece = self._new_print(what)
        elif kind == QUOTE and what.isdigit() and \
                int(what) < len(self._tray_quotes):
            piece = self._new_quote(self._tray_quotes[int(what)])
        if piece is None:
            return False
        x, y = x / self._scale, y / self._scale
        index = self._band_at(y)
        height = NEW_HEIGHT if kind == PRINT else 90
        self._pin(piece, index, x - piece.w / 2, max(0, min(
            y - self._top(index) - height / 2, BAND - height)))
        return True

    # -- the keyboard -----------------------------------------------------

    def _on_zoom(self, step: int) -> None:
        self._zoom = max(0, min(len(ZOOMS) - 1, self._zoom + step))
        self._layout()

    def _toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def _on_key(self, _controller, keyval: int, _keycode: int,
                state: Gdk.ModifierType) -> bool:
        if self.get_visible_dialog() is not None:
            return False
        if state & Gdk.ModifierType.CONTROL_MASK:
            if keyval in (Gdk.KEY_z, Gdk.KEY_Z):
                if keyval == Gdk.KEY_Z or \
                        state & Gdk.ModifierType.SHIFT_MASK:
                    self._step(self._redo, self._undo)
                else:
                    self._step(self._undo, self._redo)
                return True
            return False
        if keyval in (Gdk.KEY_f, Gdk.KEY_F, Gdk.KEY_F11):
            self._toggle_fullscreen()
            return True
        if getattr(self, 'reading', None) and self.reading.get_visible():
            if keyval == Gdk.KEY_Escape:
                self._stop_reading()
                return True
            return self.reading.on_key(keyval)
        if self._loupe_uuid:
            if keyval in (Gdk.KEY_Left, Gdk.KEY_Right):
                self._turn_loupe(-1 if keyval == Gdk.KEY_Left else 1)
            elif keyval in (Gdk.KEY_space, Gdk.KEY_Escape):
                self._close_loupe()
            else:
                return False
            return True
        if keyval in (Gdk.KEY_plus, Gdk.KEY_KP_Add, Gdk.KEY_equal):
            self._on_zoom(1)
        elif keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._on_zoom(-1)
        elif keyval in (Gdk.KEY_p, Gdk.KEY_P):
            if self._to_join() is not None:
                self._join()
            else:
                self._part_couple(self._selected)
        elif keyval in (Gdk.KEY_r, Gdk.KEY_R):
            self._read()
        elif keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace,
                        Gdk.KEY_KP_Delete):
            self._remove()
        elif keyval == Gdk.KEY_space:
            prints = [p for p in self._selected if p.kind == PRINT]
            if not prints:
                return False
            self._open_loupe(prints[0].media)
        elif keyval == Gdk.KEY_Escape:
            if self._selected:
                self._select([])
            elif self.is_fullscreen():
                self.unfullscreen()
            else:
                self.close()
        else:
            return False
        return True

    # -- the loupe --------------------------------------------------------

    def _on_unveil(self, button) -> None:
        self._unveiled = button.get_active()
        self._layout()
        if self._loupe_uuid:
            self._open_loupe(self._loupe_uuid)

    def _open_loupe(self, uuid: str) -> None:
        item = self._items().get(uuid)
        if item is None:
            return
        self._loupe_uuid = uuid
        hidden = item.media.veiled and not self._unveiled
        veil(self.loupe_picture, hidden)
        self.loupe_veil.set_visible(hidden)
        key = self._key(uuid)
        self.loupe_picture.set_paintable(self._full.get(key)
                                         or self._texture(item))
        self.loupe_info.set_label(item.media.caption)
        self.loupe.set_visible(True)
        self._want_full([uuid])

    def _want_full(self, uuids: list[str]) -> None:
        """Read these photos in full, the first ones first."""
        items, wanted = self._items(), []
        for uuid in uuids:
            retouch = self._exports.retouch(uuid)
            path = retouch[0] if retouch is not None else items[uuid].path
            if path is not None:
                wanted.append((self._key(uuid), path))
        self._full.want(wanted)

    def _full_ready(self, key: str) -> None:
        self.reading.ready(key)
        if self._loupe_uuid and key == self._key(self._loupe_uuid):
            self.loupe_picture.set_paintable(self._full.get(key))

    def _turn_loupe(self, step: int) -> None:
        """The next print of the story."""
        items = self._items()
        photos = [u for u in wall.photos(self.chapters) if u in items]
        if self._loupe_uuid in photos:
            place = photos.index(self._loupe_uuid) + step
            if 0 <= place < len(photos):
                self._open_loupe(photos[place])

    def _close_loupe(self) -> None:
        self._loupe_uuid = ''
        self.loupe.set_visible(False)

    # -- reading the story ------------------------------------------------

    def _read(self) -> None:
        self._close_loupe()
        if self.reading.start(next((p for p in self._selected
                                    if p.kind == PRINT), None)):
            self.view.set_reveal_top_bars(False)
            self.reading.next.grab_focus()

    def _stop_reading(self) -> None:
        self.reading.stop()
        self.view.set_reveal_top_bars(True)
        self._layout()
        self.canvas.grab_focus()

    # -- the tray ---------------------------------------------------------

    def _build_tray(self) -> Gtk.Widget:
        """What could be pinned, at the foot of the wall."""
        self._tray_kind = PRINT
        self._tray_shown: tuple | None = None
        self._thumbs: dict[str, SquareThumb] = {}   # of its photos
        self._tray_quotes: list = []
        self.tray_title = Gtk.Label(xalign=0, css_classes=['heading'],
                                    label=_('Not on the wall'))
        self.tray_count = Gtk.Label(xalign=0, css_classes=['wall-words'])
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        valign=Gtk.Align.CENTER)
        words.append(self.tray_title)
        words.append(self.tray_count)
        self.which = Gtk.MenuButton(
            child=words, css_classes=['flat'], valign=Gtk.Align.CENTER,
            always_show_arrow=True, popover=self._choice_popover(),
            tooltip_text=_('Which photos wait here'))
        self.tray = Gtk.Box(spacing=12, margin_top=6, margin_bottom=6,
                            margin_start=4, margin_end=4)
        kinds = Adw.ToggleGroup(valign=Gtk.Align.CENTER)
        kinds.add(Adw.Toggle(name=PRINT, label=_('Photos')))
        kinds.add(Adw.Toggle(name=QUOTE, label=_('Quotes'),
                             tooltip=_('The sentences of the paper '
                                       'edits')))
        kinds.set_active_name(PRINT)
        kinds.connect('notify::active-name', self._on_tray_kind)
        bar = Gtk.Box(spacing=16, css_classes=['wall-tray'])
        bar.append(self.which)
        bar.append(Gtk.ScrolledWindow(
            child=self.tray, hexpand=True,
            vscrollbar_policy=Gtk.PolicyType.NEVER))
        bar.append(kinds)
        return bar

    def _choice_popover(self) -> Gtk.Popover:
        """The very choice of the Export card: changed here or there, it
        is the same."""
        exports = self._exports
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                           css_classes=['boxed-list'], width_request=380)
        self._bindings = []
        for source, row, name in (
                (exports.stars_row, Adw.ComboRow(
                    model=exports.stars_row.get_model()), 'selected'),
                (exports.label_row, Adw.ComboRow(
                    model=exports.label_row.get_model()), 'selected'),
                (exports.anonymous_row, Adw.SwitchRow(), 'active')):
            row.set_title(source.get_title())
            self._bindings.append(source.bind_property(
                name, row, name, GObject.BindingFlags.BIDIRECTIONAL
                | GObject.BindingFlags.SYNC_CREATE))
            rows.append(row)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                      margin_top=10, margin_bottom=10, margin_start=10,
                      margin_end=10)
        box.append(rows)
        box.append(Gtk.Label(
            label=_('The same choice as in Export, on the dashboard. What '
                    'is already on the wall stays there.'),
            wrap=True, xalign=0, max_width_chars=44,
            css_classes=['caption', 'dim-label']))
        return Gtk.Popover(child=box)

    def _on_tray_kind(self, group, _param) -> None:
        self._tray_kind = group.get_active_name()
        self.which.set_sensitive(self._tray_kind == PRINT)
        self._fill_tray()

    def _fill_tray(self) -> None:
        if self._tray_kind == PRINT:
            self._fill_photos()
        else:
            self._fill_quotes()

    def _fill_photos(self) -> None:
        selection = self._exports.selection()
        pinned = set(wall.photos(self.chapters))
        kept = [i for i in self.page._items
                if i.raw is None and selection.wants(i.media)
                and i.media.uuid not in pinned]
        kept.sort(key=lambda i: (i.media.captured_at, i.media.rel_path))
        parts = [ngettext('%d photo', '%d photos', len(kept)) % len(kept)]
        if selection.stars:
            parts.append(f'★ {selection.stars}+')
        parts += [label_name(label) for label in selection.labels]
        self.tray_count.set_label(' · '.join(parts))
        now = (PRINT, self._unveiled,
               [(i.media.uuid, i.media.veiled, id(i)) for i in kept])
        if now == self._tray_shown:
            return
        self._tray_shown = now
        clear_box(self.tray)
        self._thumbs = {}
        for item in kept:
            thumb = SquareThumb(72, self._texture(item))
            self._thumbs[item.media.uuid] = thumb
            hidden = item.media.veiled and not self._unveiled
            veil(thumb, hidden)
            frame = Gtk.Box(css_classes=['print', 'near-thumb'],
                            overflow=Gtk.Overflow.HIDDEN)
            frame.append(thumb)
            uuid = item.media.uuid
            self._offer_piece(frame, f'{PRINT}:{uuid}', item.media.caption,
                              lambda u=uuid: self._new_print(u))
            if thumb.paintable is None:
                self._show_later(item, thumb)
        if not kept:
            self._tray_says(
                _('Every photo of this choice is on the wall') if pinned
                else _('Give stars to the photos on the light table, or '
                       'change the choice on the left'))

    def _show_later(self, item, thumb: SquareThumb) -> None:
        def came(one, _param) -> None:
            thumb.set_paintable(self._texture(one))
            one.disconnect(handler)
        handler = item.connect('notify::texture', came)
        self.page.loader.request(item)

    def _fill_quotes(self) -> None:
        pinned = {(c.media, c.start, c.end)
                  for c in wall.clips(self.chapters)}
        quotes = {}
        for sequence in self.db.sequences(self.project.id):
            for clip in sequence.parts():
                key = (clip.media, clip.start, clip.end)
                if key not in pinned and clip.text.strip():
                    quotes.setdefault(key, clip)
        names = self.page.people_names()
        items = self._items()
        self._tray_quotes = list(quotes.values())
        self._tray_shown, self._thumbs = None, {}
        self.tray_count.set_label(ngettext(
            '%d quote', '%d quotes', len(quotes)) % len(quotes))
        clear_box(self.tray)
        for index, clip in enumerate(self._tray_quotes):
            item = items.get(clip.media)
            if not clip.who and item is not None:
                clip.who = ', '.join(names[p] for p in item.media.people
                                     if p in names)
            card = Gtk.Box(css_classes=['wall-quote'])
            card.set_size_request(220, 72)
            card.append(Gtk.Label(
                label=f'« {" ".join(clip.text.split())} »', xalign=0,
                wrap=True, lines=2, max_width_chars=1, hexpand=True,
                ellipsize=Pango.EllipsizeMode.END))
            self._offer_piece(card, f'{QUOTE}:{index}', clip.text,
                              lambda c=clip: self._new_quote(c))
        if not quotes:
            self._tray_says(_('Add sentences with + in the transcript of an '
                              'interview: they wait here'))

    def _tray_says(self, text: str) -> None:
        self.tray.append(Gtk.Label(label=text, height_request=86,
                                   css_classes=['wall-count']))

    def _offer_piece(self, widget: Gtk.Widget, value: str, tip: str,
                     make) -> None:
        """Dragged to a place, or clicked: after the others in the
        chapter in use."""
        button = Gtk.Box(valign=Gtk.Align.CENTER,
                         tooltip_text=tip or None)
        button.append(widget)
        source = Gtk.DragSource(actions=Gdk.DragAction.COPY)
        source.connect('prepare', lambda *_a: Gdk.ContentProvider.
                       new_for_value(value))
        source.connect('drag-begin', lambda s, _d: s.set_icon(
            Gtk.WidgetPaintable.new(widget), 36, 36))
        button.add_controller(source)
        click = Gtk.GestureClick()
        # Later: the tray, and this widget with it, is made again.
        click.connect('released', lambda *_a: GLib.idle_add(
            lambda: self._pin(make(), self._current) and False))
        button.add_controller(click)
        self.tray.append(button)

    # -- the order --------------------------------------------------------

    def _use_menu(self) -> Gio.Menu:
        def entries(index: int, chapters: list[Chapter]) -> Gio.Menu:
            menu = Gio.Menu()
            if wall.photos(chapters):
                menu.append(_('Offer to an editor…'), f'wall.offer({index})')
                menu.append(_('Deliver the photos…'),
                            f'wall.deliver({index})')
            if wall.clips(chapters):
                menu.append(_('Send the quotes to the paper edit'),
                            f'wall.quotes({index})')
            return menu

        menu = Gio.Menu()
        menu.append_section(None, entries(-1, self.chapters))
        full = [(i, c) for i, c in enumerate(self.chapters)
                if wall.photos([c]) or wall.clips([c])]
        if len(full) > 1:
            parts = Gio.Menu()
            for index, chapter in full:
                parts.append_submenu(
                    chapter.title or _('Untitled chapter'),
                    entries(index, [chapter]))
            only = Gio.Menu()
            only.append_submenu(_('One chapter only'), parts)
            menu.append_section(None, only)
        return menu

    def _part(self, index: int) -> list[Chapter]:
        return self.chapters if index < 0 else self.chapters[index:index + 1]

    def _story(self, chapters: list[Chapter]) -> list[str]:
        """The photos to export, in order; says when some stay out."""
        story = wall.photos(chapters)
        chosen = {m.uuid for m, _p in
                  self._exports.chosen(story)}
        out = sum(1 for uuid in story if uuid not in chosen)
        if out:
            self.toasts.add_toast(Adw.Toast(title=ngettext(
                '%d photo of the wall stays out: rejected, removed, or '
                'showing someone who asked for anonymity',
                '%d photos of the wall stay out: rejected, removed, or '
                'showing someone who asked for anonymity', out) % out))
        return story if chosen else []

    def _offer(self, chapters: list[Chapter]) -> None:
        story = self._story(chapters)
        if not story:
            return
        places = [i for i, c in enumerate(self.chapters)
                  if any(c is one for one in chapters)]
        undone = False

        def keep(texts: list[str]) -> None:
            """Written in the dialog, as it is typed: undone at once."""
            nonlocal undone
            for index, text in zip(places, texts):
                if index < len(self.chapters):
                    self.chapters[index].text = text
            content = wall.dump(self.chapters)
            if content == self.wall.content:
                return
            if undone:
                self._keep(content)
                self._layout()
            else:
                undone = True
                self._save()
        self._exports.offer(story, self, chapters, keep,
                            chapters is self.chapters)

    def _deliver(self, chapters: list[Chapter]) -> None:
        story = self._story(chapters)
        if story:
            self._exports.deliver(story, self)

    def _send_quotes(self, chapters: list[Chapter]) -> None:
        """A new paper edit, in the order of the wall: the others stay
        as they are."""
        title = _named(self.wall)
        if len(chapters) == 1 and len(self.chapters) > 1:
            title = chapters[0].title or title
        sequence = Sequence(None, self.project.id, title)
        sequence.set_parts(wall.clips(chapters))
        self.db.save_sequence(sequence)
        self.db.set_setting(f'paper_edit:{self.project.uuid}',
                            sequence.uuid)
        toast = Adw.Toast(title=_('New paper edit: %s') % title,
                          button_label=_('Open'))
        toast.connect('button-clicked',
                      lambda _t: self.page.open_paper_edit(renew=True))
        self.toasts.add_toast(toast)


def _sized(label: Gtk.Label, scale: float) -> None:
    """The words follow the distance the wall is seen from."""
    attributes = Pango.AttrList()
    attributes.insert(Pango.attr_scale_new(scale))
    label.set_attributes(attributes)
