# precull_view.py
#
# Copyright 2027 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""« Pre-cull » in the light table: what Carnet would choose of a day.

One click looks at the photos shown (`precull`); they come back in two
lists, Suggested, already ticked, and Left out, each photo saying why.
The reporter ticks (K) and unticks, then « Give ★ 1 » rates what is
ticked and has no star. Until then nothing is written. The light table
stays what it is: same prints, same keys, same loupe, with the faces and
the other photos of the same thing beside.
"""

from __future__ import annotations

import os
import threading
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path

from gi.repository import Adw, Gdk, GLib, Graphene, Gsk, Gtk, Pango

from . import faces, precull
from .db import REJECTED
from .widgets import veil

THREADS = 4
FACES = 4               # at most, beside the loupe
STRIP = 9               # photos of the same thing shown under it
SUGGESTED, LEFT_OUT = 'suggested', 'left'


def _flaw(why: str) -> str:
    return {precull.SOFT: _('Soft'), precull.SHUT: _('Eyes closed'),
            precull.TOO_DARK: _('Too dark'),
            precull.TOO_BRIGHT: _('Too bright'),
            precull.REJECT: _('Rejected')}.get(why, '')


class FaceView(Gtk.Widget):
    """A face of the photo in the loupe, close."""

    __gtype_name__ = 'CarnetFaceView'
    SIDE = 200

    def __init__(self, texture: Gdk.Paintable, box: list[float]):
        super().__init__(width_request=self.SIDE, height_request=self.SIDE,
                         overflow=Gtk.Overflow.HIDDEN,
                         css_classes=['precull-face'])
        self.texture, self.box = texture, box

    def do_snapshot(self, snapshot) -> None:
        width = self.texture.get_intrinsic_width()
        height = self.texture.get_intrinsic_height()
        x, y, w, h = self.box
        across = max(w * width, h * height) * 1.15
        if across <= 0:
            return
        scale = self.get_width() / across
        left = (x + w / 2) * width - across / 2
        top = (y + h / 2) * height - across / 2
        # Never beside the photo.
        left = max(0.0, min(left, width - across))
        top = max(0.0, min(top, height - across))
        area = Graphene.Rect().init(-left * scale, -top * scale,
                                    width * scale, height * scale)
        if isinstance(self.texture, Gdk.Texture):
            snapshot.append_scaled_texture(
                self.texture, Gsk.ScalingFilter.TRILINEAR, area)


class WholeView(Gtk.Widget):
    """A photo of the strip: one height for all, each its own shape."""

    __gtype_name__ = 'CarnetWholeView'
    TALL = 76

    def __init__(self):
        super().__init__(width_request=self.TALL, height_request=self.TALL)
        self.item, self._handler = None, 0

    def show_item(self, item) -> None:
        self.item = item
        self._handler = item.connect('notify::texture',
                                     lambda *_a: self._fit())
        self._fit()

    def do_unroot(self) -> None:
        if self._handler:
            self.item.disconnect(self._handler)
            self._handler = 0
        Gtk.Widget.do_unroot(self)

    def _fit(self) -> None:
        texture = self.item.texture
        if texture is not None:
            self.set_size_request(round(
                self.TALL * texture.get_width()
                / max(1, texture.get_height())), self.TALL)
        self.queue_draw()

    def do_snapshot(self, snapshot) -> None:
        if self.item is not None and self.item.texture is not None:
            snapshot.append_scaled_texture(
                self.item.texture, Gsk.ScalingFilter.TRILINEAR,
                Graphene.Rect().init(0, 0, self.get_width(),
                                     self.get_height()))


class PreCull:
    """What the light table (`table`) asks of it."""

    def __init__(self, table):
        self.table = table
        self.on = False                 # its lists are shown
        self.db = table.page.db
        self.criteria = precull.Criteria.parse(
            self.db.get_setting('precull', ''))
        self.looks: dict[str, precull.Look] = {}
        self.verdicts: dict[str, precull.Verdict] = {}
        self.kept: set[str] = set()     # ticked
        self._hand: dict[str, bool] = {}        # ticked or not by hand
        self._tab = SUGGESTED
        self._stop: threading.Event | None = None
        self._handler = 0
        self._offered = False           # the model of the eyes
        self._build_button()
        self._build_header()
        self._build_loupe()

    # -- widgets --------------------------------------------------------

    def _build_button(self) -> None:
        self.bar = Gtk.ProgressBar(css_classes=['precull-bar'])
        self.label = Gtk.Label(label=_('Pre-cull'), margin_start=12,
                               margin_end=12)
        inside = Gtk.Overlay(child=self.bar)
        inside.add_overlay(self.label)
        inside.set_measure_overlay(self.label, True)
        self.button = Gtk.Button(child=inside,
                                 css_classes=['precull-button'])
        self.button.connect('clicked', lambda _b: self._on_button())
        self._show_progress(None)

    def _build_header(self) -> None:
        self.header = Adw.HeaderBar(css_classes=['lighttable-header'],
                                    visible=False)
        self.title = Adw.WindowTitle(title=_('Pre-cull'))
        self.header.set_title_widget(self.title)
        back = Gtk.Button(icon_name='go-previous-symbolic',
                          tooltip_text=_('Back to the light table (Esc)'))
        back.connect('clicked', lambda _b: self.leave())
        self.header.pack_start(back)
        self.tabs = Adw.ToggleGroup()
        for name in (SUGGESTED, LEFT_OUT):
            self.tabs.add(Adw.Toggle(name=name, label=''))
        self.tabs.set_active_name(SUGGESTED)
        self.tabs.connect('notify::active-name', self._on_tab)
        self.header.pack_start(self.tabs)
        self.give_button = Gtk.Button(
            label=_('Give ★ 1'), css_classes=['suggested-action'],
            tooltip_text=_('To the photos ticked that have no star'))
        self.give_button.connect('clicked', lambda _b: self.give())
        self.header.pack_end(self.give_button)
        self.menu = Gtk.MenuButton(icon_name='view-more-symbolic',
                                   tooltip_text=_('What to look for'),
                                   popover=self._options())
        self.header.pack_end(self.menu)

    def _options(self) -> Gtk.Popover:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      width_request=260, margin_top=10, margin_bottom=10,
                      margin_start=10, margin_end=10)
        self.switches: dict[str, Gtk.Switch] = {}
        for name, title in (('burst', _('Best of each burst')),
                            ('sharp', _('Sharp')),
                            ('eyes', _('Eyes open')),
                            ('light', _('Well exposed'))):
            row = Gtk.Box(spacing=12)
            row.append(Gtk.Label(label=title, xalign=0, hexpand=True))
            switch = Gtk.Switch(active=getattr(self.criteria, name),
                                valign=Gtk.Align.CENTER)
            switch.update_property([Gtk.AccessibleProperty.LABEL], [title])
            switch.connect('notify::active', self._on_switch, name)
            if name == 'eyes':
                self.get_eyes = Gtk.Button(valign=Gtk.Align.CENTER,
                                           visible=False)
                self.get_eyes.connect('clicked',
                                      lambda _b: self._download())
                row.append(self.get_eyes)
            row.append(switch)
            self.switches[name] = switch
            box.append(row)
        box.append(Gtk.Separator())
        self.amount = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, 0, len(precull.AMOUNTS) - 1, 1)
        self.amount.set_draw_value(False)
        self.amount.set_round_digits(0)
        self.amount.set_value(self.criteria.amount)
        self.amount.update_property([Gtk.AccessibleProperty.LABEL],
                                    [_('How many are suggested')])
        self.amount.connect('value-changed', self._on_amount)
        ends = Gtk.Box()
        ends.append(Gtk.Label(label=_('Fewer'), xalign=0, hexpand=True,
                              css_classes=['dim-label']))
        ends.append(Gtk.Label(label=_('More'), xalign=1,
                              css_classes=['dim-label']))
        scale = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        scale.append(self.amount)
        scale.append(ends)
        box.append(scale)
        return Gtk.Popover(child=box)

    def _build_loupe(self) -> None:
        self.loupe_check = self._check()
        self.loupe_check.add_css_class('large')
        self.loupe_check.connect(
            'clicked', lambda _b: self.toggle([self.table._loupe_item]))
        self.faces = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                             spacing=12, valign=Gtk.Align.CENTER,
                             visible=False)
        self.strip = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER,
                             visible=False)

    @staticmethod
    def _check() -> Gtk.Button:
        return Gtk.Button(icon_name='object-select-symbolic',
                          halign=Gtk.Align.END, valign=Gtk.Align.START,
                          margin_top=6, margin_end=6, visible=False,
                          focusable=False, css_classes=['precull-check'])

    def marks(self, paper: Gtk.Overlay, cell) -> tuple:
        """The tick of a print, and why it is there."""
        check = self._check()
        check.connect('clicked', lambda _b: self.toggle([cell.item]))
        why = Gtk.Label(halign=Gtk.Align.START, valign=Gtk.Align.END,
                        margin_start=6, margin_bottom=6, margin_end=6,
                        visible=False, can_target=False,
                        ellipsize=Pango.EllipsizeMode.MIDDLE,
                        css_classes=['precull-why'])
        paper.add_overlay(check)
        paper.add_overlay(why)
        return check, why

    # -- looking at the photos ------------------------------------------

    @property
    def folder(self) -> Path:
        return self.table.get_application().transcriber.models_folder

    def _on_button(self) -> None:
        if self._stop is not None:
            self._stop.set()
        else:
            self.start()

    def _show_progress(self, fraction: float | None) -> None:
        going = fraction is not None
        self.bar.set_opacity(1 if going else 0)
        self.bar.set_fraction(fraction or 0.0)
        self.label.set_label(f'{fraction:.0%}' if going else _('Pre-cull'))
        self.button.set_tooltip_text(
            _('Stop') if going else
            _('Suggest a first choice among these photos'))

    def start(self) -> None:
        """Look at the photos of the day shown, then show the choice."""
        if self._stop is not None:
            return
        items = self.table.day_prints()
        paths = {i.media.uuid: i.path for i in items
                 if i.path is not None and i.available}
        if not paths:
            self.table.toasts.add_toast(Adw.Toast(
                title=_('These photos are not on this computer')))
            return
        folder = self.folder
        project = self.table.page.project
        day = self.table.day_menu.get_selected()
        stop = self._stop = threading.Event()
        task = self.table.get_application().activity.add(
            _('Looking at the photos'), stop.set)
        self._show_progress(0.0)
        # The saved looks read here: the database is not for threads.
        looks, todo = precull.known_looks(self.db, project, paths, folder)
        threads = min(THREADS, max(1, (os.cpu_count() or 2) // 2))

        def step(done: int) -> bool:
            if self._stop is stop:
                task.update(done / len(todo))
                self._show_progress(done / len(todo))
            return GLib.SOURCE_REMOVE

        def work() -> None:
            seen, found = precull.look_at(
                todo, folder, threads, stop,
                lambda done: GLib.idle_add(step, done)) if todo else ({}, {})
            GLib.idle_add(finished, seen, found)

        def finished(seen: dict, found: dict) -> bool:
            task.finish()
            if found:               # kept even if it was stopped
                precull.keep(self.db, project, found)
            self._stop = None
            self._show_progress(None)
            if not stop.is_set():
                self.looks = {**looks, **seen}
                self._arrive(day)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _arrive(self, day: int) -> None:
        """Its lists, in place of the day."""
        table = self.table
        if table.day_menu.get_selected() != day:    # another one meanwhile
            table.day_menu.set_selected(day)
        if table._loupe_item is not None:
            table._close_loupe()
        table._opened.clear()
        if not self.on:
            self._hand = {}
        self.on = True
        table.header.set_visible(False)
        self.header.set_visible(True)
        chosen = table.day_menu.get_selected_item()
        self.title.set_subtitle(chosen.get_string() if chosen else '')
        self._choose()
        self._tab = SUGGESTED
        self.tabs.set_active_name(SUGGESTED)
        table._show_day()
        table.grid.grab_focus()
        self._show_eyes()

    def leave(self) -> None:
        """Back to the light table, nothing written."""
        table = self.table
        targets = table._targets()
        if table._loupe_item is not None:
            table._close_loupe()
        self.on = False
        self.header.set_visible(False)
        table.header.set_visible(True)
        self.faces.set_visible(False)
        self.strip.set_visible(False)
        self.loupe_check.set_visible(False)
        table._show_day(targets[0].media.uuid if targets else '')
        table._refilter()
        table._redraw()
        table.grid.grab_focus()

    def close(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._handler:
            self.table.get_application().transcriber.disconnect(
                self._handler)
            self._handler = 0

    # -- the model of the eyes -------------------------------------------

    def _lacking(self) -> list:
        return [m for m in precull.missing(self.folder)
                if m is not faces.RECOGNIZER]

    def _show_eyes(self) -> None:
        """The eyes are asked for only if they can be seen."""
        lacking = self._lacking() if faces.available() else []
        service = self.table.get_application().transcriber
        going = [m for m in lacking if m.name in service.downloads]
        sees = precull.sees_eyes(self.folder)
        self.switches['eyes'].set_visible(sees or not lacking)
        self.switches['eyes'].set_sensitive(sees)
        self.switches['eyes'].set_tooltip_text(
            None if faces.available()
            else _('Install the package %s') % 'python3-opencv')
        self.get_eyes.set_visible(bool(lacking))
        self.get_eyes.set_sensitive(not going)
        size = GLib.format_size(sum(m.size for m in lacking))
        self.get_eyes.set_label('…' if going else size)
        self.get_eyes.set_tooltip_text(_('Download'))
        if lacking and not going and self.criteria.eyes and \
                not self._offered:
            self._offered = True
            toast = Adw.Toast(title=_('Closed eyes are not looked for yet'),
                              button_label=_('Download (%s)') % size,
                              timeout=10)
            toast.connect('button-clicked', lambda _t: self._download())
            self.table.toasts.add_toast(toast)

    def _download(self) -> None:
        service = self.table.get_application().transcriber
        if not self._handler:
            self._handler = service.connect('download', self._downloaded)
        for model in self._lacking():
            service.download(model)
        self._show_eyes()

    def _downloaded(self, service, _name: str) -> None:
        if any(m.name in service.downloads for m in self._lacking()):
            return
        self._show_eyes()
        if precull.sees_eyes(self.folder) and self.on:
            self.start()                # again, with the eyes

    # -- the choice ------------------------------------------------------

    def _choose(self) -> None:
        """With the criteria of now; what was ticked by hand stays."""
        medias = [i.media for i in self.table.day_prints()]
        self.verdicts = precull.choose(medias, self.looks, self.criteria)
        self.kept = {uuid for uuid, verdict in self.verdicts.items()
                     if self._hand.get(uuid, verdict.suggested)}
        self._count()

    def _count(self) -> None:
        kept = len(self.kept)
        for name, text, count in (
                (SUGGESTED, _('Suggested'), kept),
                (LEFT_OUT, _('Left out'), len(self.verdicts) - kept)):
            self.tabs.get_toggle_by_name(name).set_label(f'{text}  {count}')
        self.give_button.set_sensitive(bool(self._starless()))

    def _starless(self) -> list:
        """The photos ticked that have no star yet."""
        return [i for i in self.table.day_prints()
                if i.media.uuid in self.kept and i.media.rating <= 0]

    def prints(self, items: dict) -> tuple[list, dict]:
        """What the table shows, and the groups they stand for."""
        shown, groups = [], {}
        for uuid, item in items.items():
            verdict = self.verdicts.get(uuid)
            if verdict is None or \
                    (uuid in self.kept) != (self._tab == SUGGESTED):
                continue
            shown.append(item)
            if self._tab == SUGGESTED and len(verdict.group) > 1:
                uuids = [m.uuid for m in verdict.group]
                groups[uuid] = (uuids[0], uuids.index(uuid) + 1,
                                len(uuids), False)
        # Left out: one reason after the other.
        order = (precull.SOFT, precull.SHUT, precull.TOO_DARK,
                 precull.TOO_BRIGHT, precull.BETTER, precull.REJECT)
        whys = {u: order.index(v.why) if v.why in order else len(order)
                for u, v in self.verdicts.items()
                } if self._tab == LEFT_OUT else {}
        shown.sort(key=lambda i: (whys.get(i.media.uuid, 0),
                                  i.media.captured_at or '~',
                                  i.media.rel_path))
        return shown, groups

    def _on_tab(self, group, _param) -> None:
        if self.on and group.get_active_name() != self._tab:
            self._tab = group.get_active_name()
            self.table._show_day()
            self.table.grid.grab_focus()

    def _changed(self) -> None:
        self.db.set_setting('precull', self.criteria.dump())
        if self.on:
            self._choose()
            self.table._show_day()

    def _on_switch(self, switch, _param, name: str) -> None:
        setattr(self.criteria, name, switch.get_active())
        self._changed()

    def _on_amount(self, scale) -> None:
        amount = round(scale.get_value())
        if amount != self.criteria.amount:
            self.criteria.amount = amount
            self._changed()

    def toggle(self, items: list) -> None:
        """Tick these photos, or untick them if they all are. They stay
        where they are until the other list is opened."""
        uuids = [i.media.uuid for i in items if i is not None]
        if not uuids:
            return
        self._tick(uuids, not all(u in self.kept for u in uuids))

    def _tick(self, uuids: list[str], on: bool) -> None:
        for uuid in uuids:
            self._hand[uuid] = on
        if on:
            self.kept.update(uuids)
        else:
            self.kept.difference_update(uuids)
        self._count()
        self.table._redraw()
        self._show_check()

    def rated(self, items: list) -> None:
        """Stars given or a reject, with the usual keys: said of the
        photo, so ticked or not."""
        if not self.on:
            return
        self._tick([i.media.uuid for i in items if i.media.rating > 0], True)
        self._tick([i.media.uuid for i in items
                    if i.media.rating == REJECTED], False)

    def key(self, keyval: int) -> bool:
        """A key pressed while its lists are shown; True: done here."""
        table = self.table
        if keyval in (Gdk.KEY_k, Gdk.KEY_K):
            self.toggle(table._targets())
        elif keyval == Gdk.KEY_Escape and table._loupe_item is None:
            self.leave()
        elif keyval not in (Gdk.KEY_s, Gdk.KEY_S, Gdk.KEY_Page_Up,
                            Gdk.KEY_Page_Down):     # nothing to do here
            return False
        return True

    def give(self) -> None:
        """One star to what is ticked; those that have some keep them."""
        table = self.table
        items = self._starless()
        if not items:
            return
        table.page.renew(items)
        # Rated meanwhile, on another computer: left as it is.
        items = [i for i in items if i.media.rating <= 0]
        before = [(item, item.media.rating) for item in items]
        for item in items:
            item.media.rating = 1
        if items:
            table.page.save(items, write=True)
        self.leave()
        table.stars_filter.set_active_name('1')
        toast = Adw.Toast(
            title=ngettext('★ 1 given to %d photo', '★ 1 given to %d photos',
                           len(items)) % len(items),
            button_label=_('Undo'), timeout=10)
        toast.connect('button-clicked', lambda _t: self._undo(before))
        table.toasts.add_toast(toast)

    def _undo(self, before: list) -> None:
        table = self.table
        table.page.renew([item for item, _rating in before])
        back = [(i, rating) for i, rating in before if i.media.rating == 1]
        for item, rating in back:
            item.media.rating = rating
        if back:
            table.page.save([item for item, _rating in back], write=True)
        table.stars_filter.set_active_name('0')
        table._show_day()
        table._redraw()

    # -- saying why -------------------------------------------------------

    def told(self, media) -> list[str]:
        """Why a photo is suggested or left out, in a few words each."""
        verdict = self.verdicts.get(media.uuid)
        if verdict is None:
            return []
        if verdict.why == precull.BETTER:
            return [_('%s is better')
                    % Path(verdict.better.rel_path).stem]
        if not verdict.suggested:
            return [_flaw(verdict.why)]
        if verdict.why == precull.UNKNOWN:
            return [_('Not checked')]
        found = []
        if verdict.why == precull.RATED:
            found.append(_('Already rated'))
        elif verdict.why == precull.BEST:
            found.append(_('Best of %d') % len(verdict.group))
        look = self.looks.get(media.uuid)
        if look is not None:
            if self.criteria.sharp and look.sharp and not look.soft:
                found.append(_('Sharp'))
            if self.criteria.eyes and look.eyes is not None:
                found.append(_('Eyes closed') if look.shut
                             else _('Eyes open'))
        return found

    def draw(self, cell) -> None:
        check, why = cell.pre
        check.set_visible(self.on)
        if not self.on or cell.item is None:
            why.set_visible(False)
            return
        self._tell(check, cell.item.media.uuid)
        self._reason(cell, self._selected())

    def _tell(self, check: Gtk.Button, uuid: str) -> None:
        kept = uuid in self.kept
        if kept:
            check.add_css_class('kept')
        else:
            check.remove_css_class('kept')
        check.set_tooltip_text(_('Do not keep (K)') if kept
                               else _('Keep (K)'))

    def _selected(self) -> set[str]:
        bitset = self.table.selection.get_selection()
        model = self.table.selection.get_model()
        # A whole day selected at once: no need to say it on each.
        return {model.get_item(bitset.get_nth(i)).media.uuid
                for i in range(min(bitset.get_size(), 50))}

    def _reason(self, cell, selected: set[str]) -> None:
        _check, why = cell.pre
        media = cell.item.media
        told = self.told(media) if self._tab == LEFT_OUT or \
            media.uuid in selected else []
        why.set_label(' · '.join(told))
        why.set_visible(bool(told))

    def show_reasons(self) -> None:
        selected = self._selected()
        for cell in list(self.table._cells):
            if cell.item is not None:
                self._reason(cell, selected)

    # -- the loupe --------------------------------------------------------

    def _show_check(self) -> None:
        item = self.table._loupe_item
        self.loupe_check.set_visible(self.on and item is not None)
        if item is not None:
            self._tell(self.loupe_check, item.media.uuid)

    def show_loupe(self, item) -> None:
        """The faces, and the other photos of the same thing."""
        self._show_check()
        self.show_faces(item)
        while (child := self.strip.get_first_child()) is not None:
            self.strip.remove(child)
        verdict = self.verdicts.get(item.media.uuid) if self.on else None
        group = verdict.group if verdict is not None else []
        self.strip.set_visible(len(group) > 1)
        if len(group) < 2:
            return
        at = next((n for n, m in enumerate(group)
                   if m.uuid == item.media.uuid), 0)
        first = max(0, min(at - STRIP // 2, len(group) - STRIP))
        items = {i.media.uuid: i for i in self.table.day_prints()}
        for media in group[first:first + STRIP]:
            other = items.get(media.uuid)
            if other is not None:
                self.strip.append(self._frame(other, other is item))

    def _frame(self, item, current: bool) -> Gtk.Button:
        picture = WholeView()
        button = Gtk.Button(child=picture, focusable=False,
                            tooltip_text=Path(item.media.rel_path).name,
                            css_classes=['flat', 'precull-frame'])
        if current:
            button.add_css_class('current')
        veil(picture, item.media.veiled and not self.table._unveiled)
        picture.show_item(item)
        button.connect('clicked', lambda _b: self.table._open_loupe(item))
        self.table.page.loader.request(item)
        return button

    def show_faces(self, item) -> None:
        while (child := self.faces.get_first_child()) is not None:
            self.faces.remove(child)
        look = self.looks.get(item.media.uuid) if self.on else None
        texture = self.table.loupe_picture.get_paintable()
        hidden = item.media.veiled and not self.table._unveiled
        boxes = [] if look is None or texture is None or hidden \
            else look.boxes[:FACES]
        for box in boxes:
            self.faces.append(FaceView(texture, box))
        self.faces.set_visible(bool(boxes))
