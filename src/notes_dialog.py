# notes_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The names read in a photographed note, checked by the reporter: the
photo on the left, each name on the right with what the note says, and
the photos taken around it to say who is in them. Nothing is written
before "Use these names"."""

from __future__ import annotations

import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Gtk

from . import gemma, photo_notes
from .db import FOUND, NOT_NOTE, NOTE
from .map_page import PhotoThumb, photo_ratio
from .pictures import read as read_picture
from .textutils import fold
from .widgets import clear_box, veil

PHOTO_SIDE = 1800
THUMB = 74


class _NameCard(Adw.PreferencesGroup):
    """One name: how it is spelled, what is said, on which photos."""

    def __init__(self, dialog, name: photo_notes.Name):
        super().__init__()
        self.dialog = dialog
        self.name = name
        self.chosen: set[str] = set(name.photos)
        self._following = False
        self.name_row = Adw.EntryRow(title=_('Name'))
        self.name_row.set_text(name.name)
        remove = Gtk.Button(icon_name='user-trash-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Leave this name out'))
        remove.connect('clicked', lambda _b: dialog.drop(self))
        self.name_row.add_suffix(remove)
        self.about_row = Adw.EntryRow(title=_('What the note says'))
        self.about_row.set_text(name.about)
        # Someone of the project, chosen here or found by the name; one
        # linked before stays, even if no longer in the project.
        self.people = list(dialog.people)
        self.linked = name.person       # chosen: the uuid, else ''
        self.fresh = False              # chosen: someone new, for sure
        self._fresh_name = ''           # … of this name, no other
        if self.linked and self.linked not in (
                row['uuid'] for row in self.people):
            row = next((r for r in dialog.everyone.values()
                        if r['uuid'] == self.linked), None)
            if row is None:
                self.linked = ''
            else:
                self.people.append(row)
        self.known_row = Adw.ComboRow(
            title=_('In People'), enable_search=True,
            search_match_mode=Gtk.StringFilterMatchMode.SUBSTRING,
            expression=Gtk.PropertyExpression.new(
                Gtk.StringObject, None, 'string'),
            model=Gtk.StringList.new([_('A new person'), *(
                ' · '.join(p for p in (row['name'], row['role']) if p)
                for row in self.people)]))
        self.known_row.connect('notify::selected',
                               lambda *_a: self._person_chosen())
        self.anonymous_row = Adw.SwitchRow(
            title=_('Asked for anonymity'), active=name.anonymous,
            subtitle=_('Carnet then warns before their face or name '
                       'leaves'))
        # The person linked takes the name of the note, unless refused.
        self.rename_row = Adw.SwitchRow(
            title=_('Use this name in People'), visible=False)
        self._rename_said = False       # the reporter chose, not Carnet
        self.rename_row.connect('notify::active',
                                lambda *_a: self._rename_chosen())
        self.anonymous_row.connect('notify::active',
                                   lambda *_a: self._show_rename())
        for row in (self.name_row, self.about_row, self.known_row,
                    self.rename_row, self.anonymous_row):
            self.add(row)
        self.photos = Gtk.Box(spacing=8, margin_top=8, margin_bottom=8,
                              margin_start=10, margin_end=10)
        self.photos_row = Adw.PreferencesRow(activatable=False)
        inside = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.photos_label = Gtk.Label(
            xalign=0, margin_top=8, margin_start=12, margin_end=12,
            css_classes=['caption', 'dim-label'])
        inside.append(self.photos_label)
        inside.append(Gtk.ScrolledWindow(
            child=self.photos, vscrollbar_policy=Gtk.PolicyType.NEVER))
        self.photos_row.set_child(inside)
        self.add(self.photos_row)
        self.name_row.connect('changed', lambda _r: self._show_known())
        self._show_known()
        self._fill_photos()

    @property
    def text(self) -> str:
        return ' '.join(self.name_row.get_text().split())

    def _person(self):
        """Who it is in the project: chosen, else of the same name; None
        for someone new."""
        if self.linked:
            return next((r for r in self.people if r['uuid'] == self.linked),
                        None)
        return None if self.fresh else self._of_that_name()

    def _of_that_name(self):
        wanted = fold(self.text)
        return next((r for r in self.people
                     if wanted and fold(r['name']) == wanted), None)

    def _show_known(self) -> None:
        if fold(self.text) != self._fresh_name:
            self.fresh = False          # another name: looked for again
        person = self._person()
        # Known elsewhere only: not made twice, and said.
        other = self.dialog.person_named(self.text) if person is None \
            and not self.fresh else None
        # The first of the list says what will be done.
        first = _('A new person') if not self.text else (
            _('Add “%s” to the project') if other is not None
            else _('Create “%s”')) % self.text
        model = self.known_row.get_model()
        index = 0 if person is None else self.people.index(person) + 1
        self._following = True
        if model.get_string(0) != first:
            model.splice(0, 1, [first])
        if index != self.known_row.get_selected():
            self.known_row.set_selected(index)
        self._following = False
        self.known_row.set_subtitle(
            _('Already met in another project') if other is not None
            else _('Someone else of this name is in the project')
            if self.fresh and self._of_that_name() is not None else '')
        known = person if person is not None else other
        if known is not None and known['anonymous']:
            self.anonymous_row.set_active(True)
        self._show_rename()
        self.dialog.names_changed()

    def _show_rename(self) -> None:
        """Whether the person's name becomes the note's: yes at first,
        but not for a name they may be hidden behind, nor for one that
        says less than theirs, nor when it was accepted before: they
        were renamed in People since."""
        person = self._person()
        differs = person is not None and bool(self.text) and \
            fold(person['name']) != fold(self.text)
        self.rename_row.set_visible(differs)
        if not differs:
            return
        self.rename_row.set_subtitle(GLib.markup_escape_text(
            _('“%(old)s” becomes “%(new)s”, in every project') % {
                'old': person['name'], 'new': self.text}))
        if not self._rename_said:
            accepted = person['uuid'] == self.name.person and \
                fold(self.text) == fold(self.name.name)
            self._following = True
            self.rename_row.set_active(
                not accepted and not person['anonymous']
                and not self.anonymous_row.get_active()
                and not set(fold(self.text).split())
                <= set(fold(person['name']).split()))
            self._following = False

    def _rename_chosen(self) -> None:
        if not self._following:
            self._rename_said = True

    @property
    def renames(self) -> bool:
        return self.rename_row.get_visible() and \
            self.rename_row.get_active()

    def _person_chosen(self) -> None:
        """Someone chosen in the list: the name read is theirs. Both
        names stay as they are written."""
        if self._following:
            return
        index = self.known_row.get_selected()
        if index == Gtk.INVALID_LIST_POSITION:
            return
        self.linked = self.people[index - 1]['uuid'] if index else ''
        self.fresh = not index
        self._fresh_name = fold(self.text)
        self._rename_said = False       # someone else: asked again
        self._show_known()

    def _fill_photos(self) -> None:
        runs = photo_notes.around(self.dialog.item.media,
                                  self.dialog.medias)
        shown = {m.uuid for _away, run in runs for m in run}
        by_uuid = {m.uuid: m for m in self.dialog.medias}
        # Those chosen before, farther than what is offered.
        runs = [(None, [by_uuid[u]]) for u in self.name.photos
                if u in by_uuid and u not in shown] + runs
        for away, run in runs:
            self.photos.append(self._thumb(away, run))
        self.photos_row.set_visible(bool(runs))
        self._show_count()

    def _thumb(self, away: int | None, run: list) -> Gtk.Widget:
        """The photos of a burst, chosen together."""
        items = self.dialog.items
        item = items[run[0].uuid]
        thumb = PhotoThumb(THUMB, item.texture, photo_ratio(run[0]))
        veil(thumb, run[0].veiled)
        if item.texture is None:
            self.dialog.show_later(item, thumb)
        frame = Gtk.Overlay(child=thumb, overflow=Gtk.Overflow.HIDDEN,
                            halign=Gtk.Align.CENTER,   # not as its text
                            css_classes=['near-thumb'])
        check = Gtk.Image(icon_name='object-select-symbolic',
                          halign=Gtk.Align.END, valign=Gtk.Align.START,
                          margin_top=4, margin_end=4,
                          css_classes=['note-check'])
        frame.add_overlay(check)
        if len(run) > 1:
            frame.add_overlay(Gtk.Label(
                label=f'×{len(run)}', halign=Gtk.Align.START,
                valign=Gtk.Align.START, margin_top=4, margin_start=4,
                css_classes=['burst-badge']))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.append(frame)
        box.append(Gtk.Label(label=_away_text(away),
                             css_classes=['caption', 'dim-label']))
        uuids = {m.uuid for m in run}
        button = Gtk.ToggleButton(
            child=box, active=bool(uuids & self.chosen),
            css_classes=['flat', 'note-photo'],
            tooltip_text=run[0].caption or Path(run[0].rel_path).name)
        check.set_visible(button.get_active())

        def toggled(one: Gtk.ToggleButton) -> None:
            check.set_visible(one.get_active())
            if one.get_active():
                self.chosen.update(uuids)
            else:
                self.chosen.difference_update(uuids)
            self._show_count()
        button.connect('toggled', toggled)
        return button

    def _show_count(self) -> None:
        count = len(self.chosen)
        self.photos_label.set_label(
            ngettext('In %d photo', 'In %d photos', count) % count
            if count else _('Choose the photos this person is in'))

    def said(self) -> photo_notes.Name:
        order = [m.uuid for m in self.dialog.medias
                 if m.uuid in self.chosen]
        person = self._person()
        return photo_notes.Name(self.text,
                                ' '.join(self.about_row.get_text().split()),
                                self.anonymous_row.get_active(),
                                person['uuid'] if person is not None else '',
                                order)


def _away_text(seconds: int | None) -> str:
    """'+2 min': how long after the note (before it: -)."""
    if seconds is None:
        return ''
    sign, away = ('−' if seconds < 0 else '+'), abs(seconds)
    if away < 60:
        return f'{sign}{away} s'
    if away < 3600:
        return f'{sign}{round(away / 60)} min'
    return f'{sign}{away // 3600} h {away % 3600 // 60:02d}'


class NotesDialog(Adw.Dialog):
    """`items`: the photos to check, one after the other."""

    def __init__(self, page, items: list):
        super().__init__(title=_('Names in your photos'),
                         content_width=1080, content_height=760)
        self.page = page
        self.queue = list(items)
        self.total = len(items)
        self.cards: list[_NameCard] = []
        self._stop: threading.Event | None = None
        self._closed = False
        self._handlers: list = []
        self._lines: list = []

        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                                   hexpand=True, vexpand=True)
        self.marks = Gtk.DrawingArea(can_target=False)
        self.marks.set_draw_func(self._draw_lines)
        left = Gtk.Overlay(child=self.picture, hexpand=True,
                           css_classes=['note-photo-large'])
        left.add_overlay(self.marks)
        self.heading = Gtk.Label(xalign=0, wrap=True,
                                 css_classes=['title-3'])
        self.explain = Gtk.Label(xalign=0, wrap=True,
                                 css_classes=['dim-label'])
        self.reading = Gtk.Box(spacing=10, visible=False)
        self.reading.append(Adw.Spinner())
        self.reading.append(Gtk.Label(
            label=_('Reading the note… You can already type.'), xalign=0,
            wrap=True))
        self.names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                             spacing=18)
        add = Gtk.Button(child=Adw.ButtonContent(
            icon_name='list-add-symbolic', label=_('Add a name')),
            halign=Gtk.Align.CENTER, css_classes=['pill'])
        add.connect('clicked', lambda _b: self._add(
            photo_notes.Name('')).name_row.grab_focus())
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                        margin_top=16, margin_bottom=20, margin_start=18,
                        margin_end=18)
        for widget in (self.heading, self.explain, self.reading,
                       self.names, add):
            right.append(widget)
        scroll = Gtk.ScrolledWindow(
            child=right, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_size_request(430, -1)
        body = Gtk.Box()
        body.append(left)
        body.append(scroll)
        self.no_note = Gtk.Button(label=_('Not a note'))
        self.no_note.connect('clicked', lambda _b: self._refuse())
        self.use = Gtk.Button(label=_('Use these names'),
                              css_classes=['suggested-action'])
        self.use.connect('clicked', lambda _b: self._accept())
        bar = Gtk.ActionBar()
        bar.pack_start(self.no_note)
        bar.pack_end(self.use)
        self.toasts = Adw.ToastOverlay(child=body)
        view = Adw.ToolbarView(content=self.toasts,
                               bottom_bar_style=Adw.ToolbarStyle.RAISED)
        view.add_top_bar(Adw.HeaderBar())
        view.add_bottom_bar(bar)
        self.set_child(view)
        # A narrow window: the photo over the names.
        narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse('max-width: 760sp'))
        narrow.add_setter(body, 'orientation', Gtk.Orientation.VERTICAL)
        narrow.add_setter(body, 'homogeneous', True)
        narrow.add_setter(scroll, 'width-request', -1)
        self.add_breakpoint(narrow)
        self.set_size_request(360, 400)
        self.connect('closed', self._on_closed)
        self._next()

    def _on_closed(self, _dialog) -> None:
        self._closed = True
        self._quiet()

    def _quiet(self) -> None:
        """Nothing goes on for the note shown until now."""
        if self._stop is not None:
            self._stop.set()
            self._stop = None
        for item, handler in self._handlers:
            if item.handler_is_connected(handler):
                item.disconnect(handler)
        self._handlers = []

    # -- one note ---------------------------------------------------------

    def _next(self) -> None:
        self._quiet()
        if not self.queue:
            self.close()
            return
        self.item = self.queue.pop(0)
        self.page.renew([self.item])
        media = self.item.media
        self.items = {i.media.uuid: i for i in self.page._items
                      if i.raw is None}
        self.medias = sorted(
            (i.media for i in self.items.values()),
            key=lambda m: (m.captured_at, m.rel_path))
        self.everyone = {fold(row['name']): row
                         for row in self.page.db.list_people()}
        self.people = self.page.db.project_people(self.page.project.id)
        found = photo_notes.parse(media.note_read)
        self.before = found
        place = self.total - len(self.queue)
        self.heading.set_label(
            _('Note %(number)d of %(count)d') % {
                'number': place, 'count': self.total}
            if self.total > 1 else Path(media.rel_path).name)
        self.explain.set_label(_(
            'Check the spelling, then choose the photos each person is '
            'in. Nothing is written before you accept.'))
        self.no_note.set_label(_('Not a note') if media.note
                               else _('Cancel'))
        self.picture.set_paintable(self.item.texture)
        self._show_lines(found.lines)
        self._load(self.item)
        clear_box(self.names)
        self.cards = []
        for name in found.names:
            self._add(name)
        self.reading.set_visible(False)
        if not found.names:
            self._add(photo_notes.Name(''))
            self._read()
        self.names_changed()

    def _add(self, name: photo_notes.Name) -> _NameCard:
        card = _NameCard(self, name)
        self.cards.append(card)
        self.names.append(card)
        self.names_changed()
        return card

    def drop(self, card: _NameCard) -> None:
        self.cards.remove(card)
        self.names.remove(card)
        self.names_changed()

    def names_changed(self) -> None:
        self.use.set_sensitive(any(c.text for c in self.cards))

    def person_named(self, name: str):
        return self.everyone.get(fold(name)) if name else None

    def show_later(self, item, thumb: PhotoThumb) -> None:
        self._handlers.append((item, item.connect(
            'notify::texture', lambda i, _p: thumb.set_paintable(
                i.texture))))
        self.page.loader.request(item)

    def _load(self, item) -> None:
        """The photo itself, large enough to be read."""
        path = item.path
        if path is None or not item.available:
            return

        def work() -> None:
            pixbuf = read_picture(path, PHOTO_SIDE)
            if pixbuf is not None:
                GLib.idle_add(done, pixbuf)

        def done(pixbuf) -> bool:
            if self.item is item and not self._closed:
                self.picture.set_paintable(
                    Gdk.Texture.new_for_pixbuf(pixbuf))
                self.marks.queue_draw()
            return GLib.SOURCE_REMOVE
        threading.Thread(target=work, daemon=True).start()

    def _read(self) -> None:
        """Read now, a photo the reporter says is a note."""
        service = self.page.window.get_application().notes
        item = self.item
        if item.path is None or not item.available:
            return
        if not service.can_read():
            self.explain.set_label(_(
                'Type the names. Carnet can read them by itself once '
                '%s is downloaded in Preferences › AI models.')
                % gemma.MODEL.title)
            return
        self.reading.set_visible(True)

        def done(read: photo_notes.Read, error: str) -> None:
            if self._closed or self.item is not item:
                return
            self._stop = None
            self.reading.set_visible(False)
            self._show_lines(read.lines)
            if error:
                self.toasts.add_toast(Adw.Toast(
                    title=_('The note could not be read: %s') % error))
                return
            if not read.names:
                self.toasts.add_toast(Adw.Toast(
                    title=_('No name could be read: type them')))
                return
            # What was typed meanwhile stays.
            for card in [c for c in self.cards if not c.text]:
                self.drop(card)
            typed = {fold(c.text) for c in self.cards}
            for name in read.names:
                if fold(name.name) not in typed:
                    self._add(name)
        self._stop = service.read(item.path, done)

    # -- the lines read ---------------------------------------------------

    def _show_lines(self, lines: list) -> None:
        self._lines = lines
        self.marks.queue_draw()

    def _draw_lines(self, _area, cr, width: int, height: int) -> None:
        paintable = self.picture.get_paintable()
        if paintable is None or not self._lines:
            return
        own_w = paintable.get_intrinsic_width()
        own_h = paintable.get_intrinsic_height()
        if not own_w or not own_h:
            return
        scale = min(width / own_w, height / own_h)
        shown_w, shown_h = own_w * scale, own_h * scale
        left, top = (width - shown_w) / 2, (height - shown_h) / 2
        colour = Adw.StyleManager.get_default().get_accent_color_rgba()
        cr.set_source_rgba(colour.red, colour.green, colour.blue, 0.8)
        cr.set_line_width(1.5)
        for x, y, w, h in self._lines:
            cr.rectangle(left + x * shown_w, top + y * shown_h,
                         w * shown_w, h * shown_h)
        cr.stroke()

    # -- the answer -------------------------------------------------------

    def _refuse(self) -> None:
        """Not a note: a photo like the others, never proposed again."""
        media = self.item.media
        if media.note:
            self.page.set_note(self.item, NOT_NOTE,     # if checked again
                               photo_notes.parse(media.note_read))
        self._next()

    def _accept(self) -> None:
        cards = [card for card in self.cards if card.text]
        names = [card.said() for card in cards]
        renamed = {name.person for card, name in zip(cards, names)
                   if card.renames}
        self.page.use_note(self.item, photo_notes.Read(names, self._lines),
                           self.before, renamed,
                           [name for card, name in zip(cards, names)
                            if card.fresh])
        self._next()


def open_notes(page, items: list, window: Gtk.Window | None = None) -> None:
    """Check the notes, or name one by hand; over `window`."""
    if items:
        NotesDialog(page, items).present(window or page.window)


def state_of(media) -> str:
    """What the grid says of a photo that is, or may be, a note."""
    return {NOTE: _('Note'), FOUND: _('Note?')}.get(media.note, '')
