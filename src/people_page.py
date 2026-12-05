# people_page.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The People tab: who the reporter met and interviewed.

People are shared by every project (someone met twice is the same
person); their role is the one they had in this project. Media are linked
to the people who appear in them.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gdk, GLib, Gtk

from .interpreter_window import LANGUAGES
from .textutils import fold
from .transcript_window import language_name
from .widgets import RecordDialog, anonymity_sign, clear_box, plain_row


class PeoplePage(Gtk.Stack):
    """The people of the project, with the media they appear in."""

    def __init__(self, window, **kwargs):
        super().__init__(**kwargs)
        self.window = window

        add = Gtk.Button(child=Adw.ButtonContent(
            icon_name='contact-new-symbolic', label=_('Add a person…')),
            css_classes=['suggested-action', 'pill'],
            halign=Gtk.Align.CENTER)
        add.connect('clicked', lambda _btn: self.edit(None))
        self.add_named(Adw.StatusPage(
            icon_name='system-users-symbolic', title=_('Nobody yet'),
            description=_('The people you interview, your fixer, your '
                          'driver… Link them to the photos and videos they '
                          'appear in.'),
            child=add), 'empty')

        self.search = Gtk.SearchEntry(hexpand=True,
                                      placeholder_text=_('Search people'))
        self.search.connect('search-changed',
                            lambda _e: self.list.invalidate_filter())
        add_small = Gtk.Button(child=Adw.ButtonContent(
            icon_name='contact-new-symbolic', label=_('Add a person…')),
            css_classes=['suggested-action'])
        add_small.connect('clicked', lambda _btn: self.edit(None))
        toolbar = Gtk.Box(spacing=6)
        toolbar.append(self.search)
        toolbar.append(add_small)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['boxed-list'],
                                valign=Gtk.Align.START)
        self.list.set_filter_func(self._filter)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          margin_top=24, margin_bottom=24,
                          margin_start=24, margin_end=24)
        content.append(toolbar)
        content.append(self.list)
        self.add_named(Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=900, child=content),
            hscrollbar_policy=Gtk.PolicyType.NEVER), 'people')
        self.refresh()

    @property
    def db(self):
        return self.window.db

    @property
    def project(self):
        return self.window.project

    def refresh(self) -> None:
        people = self.db.project_people(self.project.id)
        counts = self.db.person_media_counts(self.project.id)
        globals_ = {row['id']: row for row in self.db.list_people()}
        clear_box(self.list)
        for person in people:
            self.list.append(self._row(person, globals_.get(person['id']),
                                       counts.get(person['id'], 0)))
        self.set_visible_child_name('people' if people else 'empty')

    def _row(self, person, stored, count: int) -> Adw.ActionRow:
        details = [d for d in (person['role'], person['contact']) if d]
        if person['language']:
            details.append(_('speaks %s') % language_name(
                person['language']))
        row = plain_row(person['name'], ' · '.join(details),
                        activatable=True, subtitle_lines=2)
        row.person = person
        avatar = Adw.Avatar(size=40, text=person['name'],
                            show_initials=True)
        row.add_prefix(avatar)
        show_avatar(self.window, avatar, person)
        if person['anonymous']:
            row.add_suffix(anonymity_sign())
        if count:
            show = Gtk.Button(
                label=ngettext('%d media', '%d media', count) % count,
                valign=Gtk.Align.CENTER, css_classes=['flat'],
                tooltip_text=_('Show the media where this person appears'))
            show.connect('clicked', lambda _btn: self.window.show_person(
                person['id']))
            row.add_suffix(show)
        talk = Gtk.Button(
            icon_name='carnet-interpreter-symbolic',
            valign=Gtk.Align.CENTER, css_classes=['flat'],
            tooltip_text=_('Talk through the interpreter'))
        talk.connect('clicked',
                     lambda _btn: self.window.open_interpreter(person))
        row.add_suffix(talk)
        row.add_suffix(Gtk.Image(icon_name='go-next-symbolic',
                                 css_classes=['dim-label']))
        row.connect('activated', lambda _row: self.edit(person, stored))
        return row

    def _filter(self, row: Gtk.ListBoxRow) -> bool:
        needle = fold(self.search.get_text().strip())
        if not needle:
            return True
        person = row.person
        return needle in fold(' '.join(
            [person['name'], person['role'], person['contact'],
             person['notes']]))

    def edit_uuid(self, uuid: str) -> None:
        stored = {row['uuid']: row for row in self.db.list_people()}
        found = stored.get(uuid)
        if found is None:
            return
        for person in self.db.project_people(self.project.id):
            if person['id'] == found['id']:
                self.edit(person, found)
                return

    def edit(self, person, stored=None) -> None:
        PersonDialog(person, stored, self._save, self._remove,
                     self.window).present(self.window)

    def _save(self, values: dict) -> None:
        db, project = self.db, self.project
        person_id = values['id']
        if person_id is None:
            # Someone already met in another project is the same person.
            same = [row for row in db.list_people()
                    if fold(row['name']) == fold(values['name'])]
            person_id = same[0]['id'] if same else None
        global_role = values.get('global_role', '')
        person_id = db.save_person(person_id, values['name'], global_role,
                                   values['contact'], values['notes'],
                                   values['anonymous'], values['language'])
        db.add_to_project(project.id, person_id, values['role'])
        self.window.people_changed()

    def _remove(self, person) -> None:
        self.db.remove_from_project(self.project.id, person['id'])
        self.window.people_changed()
        self.window.toast(_('%s is no longer in this project')
                          % person['name'])


class PersonDialog(RecordDialog):
    """Add a person to the project, or edit one."""

    def __init__(self, person, stored, on_save: Callable[[dict], None],
                 on_remove: Callable[[object], None], window=None):
        editing = person is not None
        self.window = window
        super().__init__(_('Edit person') if editing else _('New person'),
                         editing, on_save,
                         (lambda: on_remove(person)) if editing else None,
                         delete_label=_('Remove from the project'))
        self._person = person
        self._stored = stored
        self.name = Adw.EntryRow(title=_('Name'))
        self.role = Adw.EntryRow(title=_('Description'))
        self.contact = Adw.EntryRow(title=_('Contact (phone, email…)'))
        self.notes = Adw.EntryRow(title=_('Notes'))
        # The language they speak: the interpreter starts with it.
        self.language = Adw.ComboRow(
            title=_('Speaks'), enable_search=True,
            model=Gtk.StringList.new(
                [_('Not known')] + [language_name(code)
                                    for code in LANGUAGES]))
        group = Adw.PreferencesGroup()
        for row in (self.name, self.role, self.contact, self.language,
                    self.notes):
            group.add(row)
        self.content.append(group)
        # Shared by every project: someone protected stays protected.
        self.anonymous = Adw.SwitchRow(
            title=_('Asked for anonymity'),
            subtitle=_('A warning shows on the photos and videos where '
                       'this person appears; they are left out of '
                       'deliveries, or their face blurred'))
        self.anonymous.add_prefix(anonymity_sign())
        protection = Adw.PreferencesGroup()
        protection.add(self.anonymous)
        self.content.append(protection)
        if editing and stored is not None and window is not None and \
                getattr(window.get_application(), 'faces', None):
            self.content.append(self._picture_group(stored))
        if stored is not None:
            self.anonymous.set_active(bool(stored['anonymous']))
            if stored['language'] in LANGUAGES:
                self.language.set_selected(
                    LANGUAGES.index(stored['language']) + 1)
        if editing:
            self.name.set_text(person['name'])
            self.role.set_text(person['role'])
            self.contact.set_text(person['contact'])
            self.notes.set_text(person['notes'])
        self.name.connect('changed', self.refresh)
        self.name.connect('entry-activated', lambda _row: self.save())
        self.set_focus(self.name)
        self.refresh()

    def validate(self) -> bool:
        return bool(self.name.get_text().strip())

    # -- their picture ------------------------------------------------

    def _picture_group(self, stored) -> Adw.PreferencesGroup:
        """Their face on one of their photos, the best rated by default;
        another one can be chosen."""
        group = Adw.PreferencesGroup()
        self.picture_row = Adw.ActionRow(title=_('Picture'))
        self.picture = Adw.Avatar(size=48, text=stored['name'],
                                  show_initials=True)
        self.picture_row.add_prefix(self.picture)
        service = self.window.get_application().faces
        self._faces = service.faces_of_person(stored['uuid'])
        choose = Gtk.Button(label=_('Choose…'), valign=Gtk.Align.CENTER,
                            sensitive=bool(self._faces))
        choose.connect('clicked', lambda _b: self._choose_picture())
        self.picture_row.add_suffix(choose)
        group.add(self.picture_row)
        self._person_row = stored
        self._show_picture()
        return group

    def _show_picture(self) -> None:
        person = self._person_row
        if not self._faces:
            self.picture_row.set_subtitle(_(
                'Their face, once they are named on a photo where they '
                'are alone (or said in Media › Faces)'))
        elif person['avatar'] and any(m.uuid == person['avatar']
                                      for m, _f in self._faces):
            self.picture_row.set_subtitle(_('Chosen among their photos'))
        else:
            self.picture_row.set_subtitle(_('From their best rated photo'))
        self.picture.set_custom_image(None)
        show_avatar(self.window, self.picture, person)

    def _choose_picture(self) -> None:
        dialog = Adw.Dialog(title=_('Picture'), content_width=520,
                            content_height=480)
        header = Adw.HeaderBar()
        automatic = Gtk.Button(label=_('Best rated'),
                               tooltip_text=_('The face on their best rated '
                                              'photo, whichever it is'))
        header.pack_start(automatic)
        grid = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                           homogeneous=True, max_children_per_line=5,
                           min_children_per_line=3, column_spacing=6,
                           row_spacing=6, margin_start=12, margin_end=12,
                           valign=Gtk.Align.START,
                           margin_top=12, margin_bottom=12)
        service = self.window.get_application().faces

        def pick(media_uuid: str) -> None:
            db = self.window.db
            db.set_person_avatar(self._person_row['id'], media_uuid)
            self._person_row = next(r for r in db.list_people()
                                    if r['id'] == self._person_row['id'])
            self._show_picture()
            self.window.people.refresh()
            dialog.close()

        automatic.connect('clicked', lambda _b: pick(''))
        for media, face in self._faces[:30]:
            picture = Adw.Avatar(size=80, text=self._person_row['name'])
            button = Gtk.Button(child=picture, css_classes=['flat'],
                                halign=Gtk.Align.CENTER,
                                tooltip_text='★' * media.rating
                                or Path(media.rel_path).name)
            button.connect('clicked', lambda _b, u=media.uuid: pick(u))
            grid.append(button)
            service.face_file(self.window, media, face,
                              lambda path, a=picture: _face_image(a, path))
        view = Adw.ToolbarView(content=Gtk.ScrolledWindow(
            child=grid, hscrollbar_policy=Gtk.PolicyType.NEVER))
        view.add_top_bar(header)
        dialog.set_child(view)
        dialog.present(self)

    def collect(self) -> dict:
        return {
            'id': self._person['id'] if self._person else None,
            'name': self.name.get_text().strip(),
            'role': self.role.get_text().strip(),
            'global_role': self._stored['role'] if self._stored else '',
            'contact': self.contact.get_text().strip(),
            'notes': self.notes.get_text().strip(),
            'anonymous': self.anonymous.get_active(),
            'language': self._language(),
        }

    def _language(self) -> str | None:
        """The code chosen; None keeps one this list does not offer."""
        chosen = self.language.get_selected()
        if chosen == 0 and self._stored is not None and \
                self._stored['language'] not in LANGUAGES:
            return None
        return LANGUAGES[chosen - 1] if chosen > 0 else ''


def _face_image(avatar: Adw.Avatar, path) -> None:
    if path is not None:
        try:
            avatar.set_custom_image(Gdk.Texture.new_from_filename(
                str(path)))
        except GLib.Error:
            pass


def show_avatar(window, avatar: Adw.Avatar, person) -> None:
    """A person's face as their picture (else their initials)."""
    service = getattr(window.get_application(), 'faces', None) \
        if window is not None else None
    if service is None or not person['uuid']:
        return
    found = service.avatar_of(person)
    if found is None:
        return
    media, face = found

    service.face_file(window, media, face,
                      lambda path: _face_image(avatar, path))
