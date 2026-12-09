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

from .contacts import (CALLING_CODES, SOCIAL_NETWORKS, country_label,
                       flag, is_email, join_phone, join_social,
                       phone_countries, social_icon, split_phone,
                       split_social, vcard)
from .textutils import fold
from .languages import INTERPRETED, language_name, spoken_languages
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
        # The same person recorded twice (met in two projects, added on
        # two computers): offered to be made one.
        self.twins = Adw.Banner(button_label=_('Review…'))
        self.twins.connect('button-clicked', lambda _b: self.review_twins())
        people = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        people.append(self.twins)
        people.append(Gtk.ScrolledWindow(
            child=Adw.Clamp(maximum_size=900, child=content),
            hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True))
        self.add_named(people, 'people')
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
        self._show_twins({person['id'] for person in people})

    def _twin_groups(self, mine: set[int] | None = None) -> list[list]:
        """Groups of records of one person, those of this project."""
        if mine is None:
            mine = {person['id'] for person in
                    self.db.project_people(self.project.id)}
        return [group for group in self.db.duplicate_people()
                if any(row['id'] in mine for row in group)]

    def _show_twins(self, mine: set[int]) -> None:
        count = len(self._twin_groups(mine))
        self.twins.set_title(ngettext(
            '%d person of this project seems to be recorded twice',
            '%d people of this project seem to be recorded twice',
            count) % count)
        self.twins.set_revealed(bool(count))

    def review_twins(self) -> None:
        TwinsDialog(self.db, self._twin_groups(), self._merged
                    ).present(self.window)

    def _merged(self) -> None:
        self.window.people_changed()

    def _row(self, person, stored, count: int) -> Adw.ActionRow:
        details = [d for d in (person['role'], person['phone'],
                               person['email'], person['social']) if d]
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
            [person['name'], person['role'], person['phone'],
             person['email'], person['social'], person['notes']]))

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
                     self.window, country=self._usual_country()
                     ).present(self.window)

    def _usual_country(self) -> str:
        """The calling code a new number most likely has: the one most
        people of the project have, else the country of its places."""
        seen: dict[str, int] = {}
        for person in self.db.project_people(self.project.id):
            country, _number = split_phone(person['phone'])
            if country:
                seen[country] = seen.get(country, 0) + 1
        if seen:
            return max(seen, key=seen.get)
        return country_of_places(self.project.places)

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
                                   values['notes'], values['anonymous'],
                                   values['language'],
                                   phone=values['phone'],
                                   email=values['email'],
                                   social=values['social'])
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
                 on_remove: Callable[[object], None], window=None,
                 country: str = ''):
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
        # The calling code is chosen in a list, never typed.
        # The calling code is chosen in a list, never typed; it sits at
        # the start of the number.
        self.country = PhoneCodeButton(country)
        self.phone = Adw.EntryRow(title=_('Phone'),
                                  input_purpose=Gtk.InputPurpose.PHONE)
        self.phone.add_prefix(self.country)
        self.phone.connect('changed', self._on_phone)
        self.email = Adw.EntryRow(title=_('Email'),
                                  input_purpose=Gtk.InputPurpose.EMAIL)
        self.email.connect('changed', self.refresh)
        # Their accounts, one a line, each with its network.
        self.social_rows: list[SocialRow] = []
        self.add_social = Adw.ButtonRow(
            title=_('Add a social account'),
            start_icon_name='list-add-symbolic')
        self.add_social.connect('activated',
                                lambda _r: self._add_social('', '', True))
        self.notes = Adw.EntryRow(title=_('Notes'))
        # The language they speak (every living one; those the
        # interpreter knows first, marked): the interpreter starts with it.
        self.languages = spoken_languages()
        self.language = LanguageRow(self.languages)
        group = Adw.PreferencesGroup()
        for row in (self.name, self.role, self.language, self.notes):
            group.add(row)
        self.content.append(group)
        self.reach = Adw.PreferencesGroup(title=_('Contact'))
        self.export = Gtk.Button(
            child=Adw.ButtonContent(icon_name='document-send-symbolic',
                                    label=_('Export…')),
            css_classes=['flat'],
            tooltip_text=_('Save as a contact card (.vcf), for a phone or '
                           'an address book; the notes stay here'))
        self.export.connect('clicked', lambda _b: self._export())
        self.reach.set_header_suffix(self.export)
        for row in (self.email, self.phone, self.add_social):
            self.reach.add(row)
        self.content.append(self.reach)
        # Shared by every project: someone protected stays protected.
        self.anonymous = Adw.SwitchRow(
            title=_('Asked for anonymity'),
            subtitle=_('A warning shows on the photos and videos where '
                       'this person appears; they are left out of '
                       'deliveries'))
        self.anonymous.add_prefix(anonymity_sign())
        protection = Adw.PreferencesGroup()
        protection.add(self.anonymous)
        self.content.append(protection)
        if editing and stored is not None and window is not None and \
                getattr(window.get_application(), 'faces', None):
            self.content.append(self._picture_group(stored))
        if stored is not None:
            self.anonymous.set_active(bool(stored['anonymous']))
            if stored['language'] in self.languages:
                self.language.set_selected(
                    self.languages.index(stored['language']) + 1)
        if editing:
            self.name.set_text(person['name'])
            self.role.set_text(person['role'])
            country, number = split_phone(person['phone'])
            if country or not number:
                self.country.set_country(country or self.country.country)
            else:
                self.country.set_country('')    # a number kept as typed
            self.phone.set_text(number)
            self.email.set_text(person['email'])
            for network, handle in split_social(person['social']):
                self._add_social(network, handle)
            self.notes.set_text(person['notes'])
        if not self.social_rows:
            self._add_social('whatsapp', '')
        self.name.connect('changed', self.refresh)
        self.name.connect('entry-activated', lambda _row: self.save())
        self.set_focus(self.name)
        self.refresh()

    def validate(self) -> bool:
        email = self.email.get_text().strip()
        good_email = not email or is_email(email)
        if good_email:
            self.email.remove_css_class('error')
        else:
            self.email.add_css_class('error')
        self.export.set_sensitive(bool(self.name.get_text().strip()))
        return bool(self.name.get_text().strip()) and good_email

    def card(self) -> str:
        """The person as filled in, as a contact card."""
        values = self.collect()
        language = values['language']
        return vcard(values['name'], values['role'], values['phone'],
                     values['email'], values['social'],
                     language_name(language) if language else '')

    def _export(self) -> None:
        name = self.name.get_text().strip()
        dialog = Gtk.FileDialog(title=_('Export the contact'),
                                initial_name=f'{name or _("Contact")}.vcf')

        def done(source, result) -> None:
            try:
                target = source.save_finish(result)
            except GLib.Error:
                return              # cancelled
            try:
                Path(target.get_path()).write_text(self.card(),
                                                   encoding='utf-8')
            except OSError as error:
                message = str(error)
            else:
                message = _('Contact card saved')
            if self.window is not None:
                self.window.toast(message)

        dialog.save(self.get_root(), None, done)

    def _add_social(self, network: str, handle: str,
                    focus: bool = False) -> None:
        """One more account line, above the button that adds them."""
        row = SocialRow(network, handle, self._remove_social)
        self.social_rows.append(row)
        self.reach.remove(self.add_social)
        self.reach.add(row)
        self.reach.add(self.add_social)
        if focus:
            row.grab_focus()

    def _remove_social(self, row: 'SocialRow') -> None:
        self.social_rows.remove(row)
        self.reach.remove(row)
        if not self.social_rows:
            self._add_social('whatsapp', '')

    def _on_phone(self, _row=None) -> None:
        """A number pasted with its calling code: the code goes to the
        list, the number stays."""
        text = self.phone.get_text().strip()
        if text.startswith(('+', '00')):
            country, number = split_phone(text, self.country.country)
            if country:
                self.country.set_country(country)
                self.phone.set_text(number)
        self.refresh()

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
            'phone': join_phone(self.country.country,
                                self.phone.get_text()),
            'email': self.email.get_text().strip(),
            'social': join_social((row.network, row.get_text())
                                  for row in self.social_rows),
            'notes': self.notes.get_text().strip(),
            'anonymous': self.anonymous.get_active(),
            'language': self._language(),
        }

    def _language(self) -> str | None:
        """The code chosen; None keeps one this list does not offer."""
        chosen = self.language.get_selected()
        if chosen == 0 and self._stored is not None and \
                self._stored['language'] not in self.languages:
            return None
        return self.languages[chosen - 1] \
            if 0 < chosen <= len(self.languages) else ''


class LanguageRow(Adw.ComboRow):
    """The language someone speaks, among every living one (type to
    search); those the interpreter knows come first, with its sign."""

    def __init__(self, codes: list[str]):
        names = [_('Not known')] + [language_name(c) for c in codes]
        super().__init__(title=_('Speaks'), use_markup=False,
                         enable_search=True,
                         search_match_mode=Gtk.StringFilterMatchMode
                         .SUBSTRING, model=Gtk.StringList.new(names))
        self.set_expression(Gtk.PropertyExpression.new(
            Gtk.StringObject, None, 'string'))
        interpreted = [i + 1 for i, c in enumerate(codes)
                       if c in INTERPRETED]

        def row(index: int) -> tuple[str, str]:
            icon = 'carnet-interpreter-symbolic' \
                if index in interpreted else ''
            return icon, names[index] if index < len(names) else ''

        factory = _label_factory(row, icon_last=True)
        self.set_list_factory(factory)


class TwinsDialog(Adw.Dialog):
    """People who seem to be one (same name, same number or address):
    each group made one person, or said to be different people."""

    def __init__(self, db, groups: list[list], on_change: Callable[[], None]):
        super().__init__(title=_('The same person?'), content_width=560,
                         content_height=520)
        self.db = db
        self._on_change = on_change
        self.page = Adw.PreferencesPage(description=_(
            'They have the same name and the same phone number or email '
            'address. Made one, they keep every project, photo and face '
            'of each, on every computer you synchronize.'))
        self._left = len(groups)
        for group in groups:
            self.page.add(self._group(group))
        toolbar = Adw.ToolbarView(content=self.page)
        toolbar.add_top_bar(Adw.HeaderBar())
        self.set_child(toolbar)

    def _group(self, group: list) -> Adw.PreferencesGroup:
        box = Adw.PreferencesGroup(title=GLib.markup_escape_text(
            group[0]['name']))
        for row in group:
            projects = self.db.person_projects(row['id'])
            details = [d for d in (row['phone'], row['email'],
                                   row['social']) if d]
            details.append(', '.join(projects) if projects
                           else _('In no project'))
            box.add(plain_row(row['name'], ' · '.join(details),
                              subtitle_lines=3))
        different = Gtk.Button(label=_('Different people'),
                               css_classes=['flat'])
        same = Gtk.Button(label=_('Same person'),
                          css_classes=['suggested-action'])
        buttons = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        buttons.append(different)
        buttons.append(same)
        box.set_header_suffix(buttons)
        same.connect('clicked', lambda _b: self._decide(box, group, True))
        different.connect('clicked',
                          lambda _b: self._decide(box, group, False))
        return box

    def _decide(self, box: Adw.PreferencesGroup, group: list,
                same: bool) -> None:
        if same:
            self.db.merge_people(group[0]['id'],
                                 [row['id'] for row in group[1:]])
        else:
            self.db.set_distinct(row['uuid'] for row in group)
        self.page.remove(box)
        self._on_change()
        self._left -= 1
        if not self._left:
            self.close()


def _label_factory(text_of: Callable[[int], tuple[str, str]],
                   icon_last: bool = False) -> Gtk.ListItemFactory:
    """Rows of a drop-down: an icon (or none) and a text, from the
    position of the item."""
    factory = Gtk.SignalListItemFactory()

    def setup(_factory, item) -> None:
        box = Gtk.Box(spacing=6)
        image = Gtk.Image(visible=False)
        if icon_last:
            image.set_tooltip_text(_('The interpreter knows it'))
        label = Gtk.Label(xalign=0, hexpand=icon_last)
        for child in ((label, image) if icon_last else (image, label)):
            box.append(child)
        item.set_child(box)

    def bind(_factory, item) -> None:
        icon, text = text_of(item.get_position())
        box = item.get_child()
        image, label = (box.get_last_child(), box.get_first_child()) \
            if icon_last else (box.get_first_child(), box.get_last_child())
        image.set_visible(bool(icon))
        image.set_from_icon_name(icon or None)
        label.set_label(text)

    factory.connect('setup', setup)
    factory.connect('bind', bind)
    return factory


class PhoneCodeButton(Gtk.DropDown):
    """The calling code at the start of a phone number: a country chosen in
    a list (flag, name, code; type to search by name or code), never
    typed. Shows the flag and the code; '' is none."""

    def __init__(self, country: str = ''):
        super().__init__(enable_search=True, valign=Gtk.Align.CENTER,
                         search_match_mode=Gtk.StringFilterMatchMode
                         .SUBSTRING, tooltip_text=_('Country code'),
                         css_classes=['flat'])
        self._countries = [''] + phone_countries()
        labels = [_('No country code')] + [
            country_label(c) for c in self._countries[1:]]
        self.set_model(Gtk.StringList.new(labels))
        self.set_expression(Gtk.PropertyExpression.new(
            Gtk.StringObject, None, 'string'))

        def short(index: int) -> tuple[str, str]:
            code = self._countries[index] if index < len(
                self._countries) else ''
            if not code:
                return '', '+'
            return '', f'{flag(code)} +{CALLING_CODES[code]}'

        def full(index: int) -> tuple[str, str]:
            return '', labels[index] if index < len(labels) else ''

        self.set_factory(_label_factory(short))
        self.set_list_factory(_label_factory(full))
        self.set_country(country)

    @property
    def country(self) -> str:
        """The ISO code of the country chosen ('': none)."""
        index = self.get_selected()
        return self._countries[index] \
            if 0 <= index < len(self._countries) else ''

    def set_country(self, country: str) -> None:
        country = (country or '').upper()
        self.set_selected(self._countries.index(country)
                          if country in self._countries else 0)


class SocialRow(Adw.EntryRow):
    """One account of a person: its network, chosen in a list (with their
    logos), then the name, number or link."""

    NETWORKS = [key for key, _name, _hosts in SOCIAL_NETWORKS] + ['']

    def __init__(self, network: str, handle: str,
                 on_remove: Callable[['SocialRow'], None]):
        super().__init__(title=_('Social'))
        names = [name for _key, name, _hosts in SOCIAL_NETWORKS] + \
            [_('Other')]
        self.chooser = Gtk.DropDown(
            model=Gtk.StringList.new(names), valign=Gtk.Align.CENTER,
            css_classes=['flat'], tooltip_text=_('Network'))
        self.chooser.set_factory(_label_factory(
            lambda i: (social_icon(self.NETWORKS[i]), '')))
        self.chooser.set_list_factory(_label_factory(
            lambda i: (social_icon(self.NETWORKS[i]), names[i])))
        self.chooser.connect('notify::selected',
                             lambda *_a: self._show_network())
        self.add_prefix(self.chooser)
        remove = Gtk.Button(icon_name='user-trash-symbolic',
                            valign=Gtk.Align.CENTER, css_classes=['flat'],
                            tooltip_text=_('Remove this account'))
        remove.connect('clicked', lambda _b: on_remove(self))
        self.add_suffix(remove)
        self.network = network
        self.set_text(handle)

    @property
    def network(self) -> str:
        index = self.chooser.get_selected()
        return self.NETWORKS[index] if 0 <= index < len(self.NETWORKS) \
            else ''

    @network.setter
    def network(self, key: str) -> None:
        self.chooser.set_selected(self.NETWORKS.index(key)
                                  if key in self.NETWORKS else
                                  len(self.NETWORKS) - 1)
        self._show_network()

    def _show_network(self) -> None:
        index = self.chooser.get_selected()
        model = self.chooser.get_model()
        self.set_title(model.get_string(index)
                       if 0 <= index < model.get_n_items() else _('Social'))


def country_of_places(places) -> str:
    """The ISO code of the first country among a project's places
    ('Niger', 'Agadez (Niger)'), or ''."""
    from .places import country_names
    by_name = {name.casefold(): code
               for code, name in country_names().items()}
    for place in places or ():
        place = place.strip()
        inner = place[place.rfind('(') + 1:-1] \
            if place.endswith(')') and '(' in place else ''
        for name in (place, inner):
            if name and name.casefold() in by_name:
                return by_name[name.casefold()]
    return ''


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
