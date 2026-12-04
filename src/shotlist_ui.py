# shotlist_ui.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The shot list on the dashboard: what the story needs, what was taken
(see `shotlist`)."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gtk

from . import shotlist
from .db import PHOTO, VIDEO, Shot
from .media import categories_for, category_label
from .widgets import RecordDialog, clear_box, heading

STATES = {
    shotlist.DONE: ('object-select-symbolic', 'success'),
    shotlist.KEPT: ('object-select-symbolic', 'success'),
    shotlist.TAKEN: ('camera-photo-symbolic', 'dim-label'),
    shotlist.MISSING: ('radio-symbolic', 'warning'),
}


def moment_label(moment: str) -> str:
    return {'golden': _('At the golden hour'),
            'night': _('At night')}.get(moment, '')


class ShotListCard(Gtk.Box):
    """The list, under the day's tasks."""

    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.window = window

    @property
    def db(self):
        return self.window.db

    def refresh(self) -> None:
        clear_box(self)
        project = self.window.project
        shots = self.db.shots(project.id)
        people = {r['uuid']: r for r in self.db.list_people()}
        media = [i.media for i in getattr(self.window.media, '_items', [])]
        stars = self.db.get_setting(f'deliver_stars:{project.uuid}', '3')
        kept_from = int(stars) if stars.isdigit() and int(stars) > 0 else 3
        found = shotlist.coverage(
            shots, media, {u: r['id'] for u, r in people.items()},
            kept_from)
        top = Gtk.Box(spacing=6)
        title = heading(_('Shot list'), hexpand=True)
        top.append(title)
        if found:
            ready = sum(1 for c in found if c.state in (shotlist.KEPT,
                                                        shotlist.DONE))
            top.append(Gtk.Label(
                label=_('%(ready)d of %(all)d') % {'ready': ready,
                                                   'all': len(found)},
                css_classes=['dim-label', 'numeric']))
        add = Gtk.Button(icon_name='list-add-symbolic',
                         tooltip_text=_('A picture the story needs'),
                         css_classes=['flat'])
        add.connect('clicked', lambda _b: self._edit(None))
        top.append(add)
        self.append(top)
        if not found:
            self.append(Gtk.Label(
                label=_('The pictures the story needs: a portrait, a '
                        'detail, the street at night… Carnet tells which '
                        'are still missing.'),
                xalign=0, wrap=True, css_classes=['dim-label']))
            return
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                          css_classes=['boxed-list'])
        for item in found:
            box.append(self._row(item, people))
        self.append(box)

    def _row(self, item: shotlist.Coverage, people: dict) -> Adw.ActionRow:
        shot = item.shot
        wanted = [category_label(shot.category) if shot.category else '',
                  people[shot.person]['name']
                  if shot.person in people else '',
                  shot.place.strip(), moment_label(shot.moment),
                  f'#{shot.tag.strip()}' if shot.tag.strip() else '']
        row = Adw.ActionRow(title=shot.title, use_markup=False,
                            subtitle=' · '.join(w for w in wanted if w),
                            activatable=True)
        icon, style = STATES[item.state]
        row.add_prefix(Gtk.Image(icon_name=icon, css_classes=[style]))
        if item.state == shotlist.DONE:
            said = _('Done')
        elif item.found:
            count = len(item.found)
            said = ngettext('%d picture', '%d pictures', count) % count
            if item.kept:
                said += ' · ' + ngettext('%d kept', '%d kept',
                                         item.kept) % item.kept
        else:
            said = _('Missing')
        row.add_suffix(Gtk.Label(
            label=said, css_classes=['numeric', 'warning']
            if item.state == shotlist.MISSING else ['numeric',
                                                    'dim-label']))
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic',
                                 css_classes=['dim-label']))
        row.connect('activated', lambda _r: self._edit(shot))
        return row

    def _edit(self, shot: Shot | None) -> None:
        project = self.window.project
        editing = shot is not None
        if shot is None:
            count = len(self.db.shots(project.id))
            shot = Shot(None, project.id, position=count)

        def save(edited: Shot) -> None:
            self.db.save_shot(edited)
            self.refresh()

        def delete() -> None:
            self.db.delete_shot(shot.id)
            self.refresh()

        # The project's people, named by their uuid (it travels).
        ours = {r['id'] for r in self.db.project_people(project.id)}
        people = [(r['uuid'], r['name']) for r in self.db.list_people()
                  if r['id'] in ours]
        ShotDialog(shot, editing, people, save,
                   delete if editing else None).present(self.window)


class ShotDialog(RecordDialog):
    """A picture the story needs, and how to recognise it."""

    def __init__(self, shot: Shot, editing: bool,
                 people: list[tuple[str, str]],
                 on_save: Callable[[Shot], None],
                 on_delete: Callable[[], None] | None):
        super().__init__(_('Picture to take') if editing
                         else _('New picture to take'), editing, on_save,
                         on_delete)
        self._shot = shot
        self.title_row = Adw.EntryRow(title=_('What'), text=shot.title)
        self.title_row.connect('changed', self.refresh)
        top = Adw.PreferencesGroup()
        top.add(self.title_row)
        self.content.append(top)

        self._categories = ['', *categories_for((PHOTO, VIDEO))]
        self.category_row = Adw.ComboRow(
            title=_('Kind of picture'), model=Gtk.StringList.new(
                [_('Any')] + [category_label(c)
                              for c in self._categories[1:]]))
        self.category_row.set_selected(
            self._categories.index(shot.category)
            if shot.category in self._categories else 0)
        self._people = [('', _('Anyone'))] + people
        self.person_row = Adw.ComboRow(
            title=_('Person'), model=Gtk.StringList.new(
                [name for _u, name in self._people]))
        uuids = [u for u, _n in self._people]
        self.person_row.set_selected(uuids.index(shot.person)
                                     if shot.person in uuids else 0)
        self.place_row = Adw.EntryRow(title=_('Place'), text=shot.place)
        self._moments = ['', 'golden', 'night']
        self.moment_row = Adw.ComboRow(
            title=_('Moment'), model=Gtk.StringList.new(
                [_('Any time'), _('Golden hour'), _('Night')]))
        self.moment_row.set_selected(self._moments.index(shot.moment)
                                     if shot.moment in self._moments else 0)
        self.tag_row = Adw.EntryRow(title=_('Keyword'), text=shot.tag)
        wanted = Adw.PreferencesGroup(
            title=_('How to recognise it'),
            description=_('Among the photos and videos: what is left at '
                          'Any is not asked.'))
        for row in (self.category_row, self.person_row, self.place_row,
                    self.moment_row, self.tag_row):
            wanted.add(row)
        self.content.append(wanted)
        self.done_row = Adw.SwitchRow(
            title=_('Done'), subtitle=_('Ticked by hand, whatever the '
                                        'pictures say'),
            active=bool(shot.done))
        done = Adw.PreferencesGroup()
        done.add(self.done_row)
        self.content.append(done)
        self.refresh()

    def validate(self) -> bool:
        return bool(self.title_row.get_text().strip())

    def collect(self) -> Shot:
        shot = self._shot
        shot.title = self.title_row.get_text().strip()
        shot.category = self._categories[self.category_row.get_selected()]
        shot.person = self._people[self.person_row.get_selected()][0]
        shot.place = self.place_row.get_text().strip()
        shot.moment = self._moments[self.moment_row.get_selected()]
        shot.tag = self.tag_row.get_text().strip().lstrip('#')
        shot.done = self.done_row.get_active()
        return shot
