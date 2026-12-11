# manager_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The project manager: a searchable grid or list of projects."""

from __future__ import annotations

import sqlite3
import threading
import zipfile
from datetime import date
from gettext import gettext as _
from gettext import ngettext

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from . import trash
from .activity import ActivityButton
from .backup import BackupError, export_backup, import_backup
from .border import choose_vault
from .cloud_restore import restore as restore_cloud
from .covers import CoverArt, set_avatar_cover
from .dates import format_period, year_span
from .db import Database, Project
from .project_dialog import ProjectDialog
from .search import Searchable, parse_query, term_for
from .searchfield import SearchField
from .widgets import status_badge

MIN_TILE = 320
MAX_TILE = 800
DEFAULT_TILE = MIN_TILE
COVER_RATIO = 0.55            # cover height relative to the tile width
TEXT_WIDTH_CHARS = 20         # keeps wrapped labels from widening tiles


class TileBox(Gtk.Widget):
    """A tile whose width comes from the tile size, not from its text.

    It reports its content's minimum width as its natural one, so long
    titles, places or tags wrap inside the tile instead of widening every
    tile of the (homogeneous) grid.
    """

    __gtype_name__ = 'CarnetTileBox'

    def __init__(self, child: Gtk.Widget, **kwargs) -> None:
        super().__init__(**kwargs)
        self._child = child
        child.set_parent(self)

    def do_dispose(self) -> None:
        if self._child.get_parent() is self:
            self._child.unparent()
        super().do_dispose()

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: Gtk.Orientation,
                   for_size: int) -> tuple[int, int, int, int]:
        minimum, natural, _base, _nat_base = self._child.measure(
            orientation, for_size)
        if orientation == Gtk.Orientation.HORIZONTAL:
            natural = minimum
        return minimum, natural, -1, -1

    def do_size_allocate(self, width: int, height: int,
                         baseline: int) -> None:
        self._child.allocate(width, height, baseline, None)


# -- the window -----------------------------------------------------------


class ProjectManagerWindow(Adw.ApplicationWindow):
    """Project browser: tiles or rows, searchable, one click to open."""

    def __init__(self, **kwargs):
        super().__init__(title=_('Carnet'), default_width=1100,
                         default_height=720, **kwargs)
        self._tiles: list[tuple[Gtk.Widget, CoverArt | None]] = []
        self._searchable: dict[int, Searchable] = {}
        self._tokens: list[tuple[str, str]] = []

        settings = self.get_application().settings
        self._tile_size = max(MIN_TILE, min(MAX_TILE, (
            settings.get_int('tile-size') if settings else DEFAULT_TILE)))
        self._list_mode = (settings.get_boolean('list-view')
                           if settings else False)

        self._install_actions()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(self._build_header())
        self.toast_overlay = Adw.ToastOverlay(child=self._build_content())
        toolbar.set_content(self.toast_overlay)
        toolbar.add_bottom_bar(self._build_footer())
        toolbar.set_bottom_bar_style(Adw.ToolbarStyle.RAISED)
        self.set_content(toolbar)
        self.refresh()

    @property
    def db(self):
        return self.get_application().db

    # -- construction -----------------------------------------------------

    def _build_header(self) -> Adw.HeaderBar:
        header = Adw.HeaderBar()

        new_button = Gtk.Button(label=_('New reportage'),
                                css_classes=['suggested-action'])
        new_button.connect('clicked', lambda _btn: self.on_new_project())
        header.pack_start(new_button)
        header.pack_start(Gtk.Button(
            icon_name='document-save-symbolic', action_name='win.export-all',
            tooltip_text=_('Export a backup…')))
        header.pack_start(Gtk.Button(
            icon_name='document-open-symbolic', action_name='win.import',
            tooltip_text=_('Import a backup…')))

        menu = Gio.Menu()
        menu.append(_('Open a _border vault…'), 'win.open-vault')
        menu.append(_('_Restore from a server…'), 'win.restore-cloud')
        menu.append(_('_Deleted projects…'), 'win.deleted-projects')
        menu.append(_('_Preferences'), 'app.preferences')
        menu.append(_('_Keyboard shortcuts'), 'app.shortcuts')
        menu.append(_('_About Carnet'), 'app.about')
        header.pack_end(Gtk.MenuButton(
            icon_name='open-menu-symbolic', menu_model=menu, primary=True,
            tooltip_text=_('Main menu')))
        header.pack_end(Gtk.Button(
            icon_name='preferences-system-symbolic',
            action_name='app.preferences', tooltip_text=_('Preferences')))
        app = self.get_application()
        if getattr(app, 'activity', None) is not None:
            header.pack_end(ActivityButton(app.activity))

        grid_button = Gtk.ToggleButton(icon_name='view-grid-symbolic',
                                       tooltip_text=_('Grid view'))
        self.list_button = Gtk.ToggleButton(
            icon_name='view-list-symbolic', tooltip_text=_('List view'),
            group=grid_button)
        grid_button.set_active(not self._list_mode)
        self.list_button.set_active(self._list_mode)
        self.list_button.connect('toggled', self._on_view_toggled)
        switcher = Gtk.Box(css_classes=['linked'], valign=Gtk.Align.CENTER)
        switcher.append(grid_button)
        switcher.append(self.list_button)
        header.pack_end(switcher)

        self.size_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, MIN_TILE, MAX_TILE, 10)
        self.size_scale.set_draw_value(False)
        self.size_scale.set_size_request(120, -1)
        self.size_scale.set_valign(Gtk.Align.CENTER)
        self.size_scale.set_tooltip_text(_('Tile size'))
        self.size_scale.set_value(self._tile_size)
        self.size_scale.set_sensitive(not self._list_mode)
        self.size_scale.connect('value-changed', self._on_size_changed)
        header.pack_end(self.size_scale)
        return header

    def _build_footer(self) -> Gtk.Box:
        """Full-width search field, then the application tagline."""
        self.search = SearchField(
            placeholder_text=_('Search projects, tags, places, years…'),
            tooltip_text=_('Tip: #tag searches tags only, @place places '
                           'only. Click a term to remove it.'))
        self.search.connect('changed', self._on_search_changed)

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                         margin_top=10, margin_bottom=8,
                         margin_start=12, margin_end=12)
        footer.append(self.search)
        footer.append(Gtk.Label(
            label=_('Carnet — a fieldwork management app for '
                    'photojournalists and videographers on the go!'),
            css_classes=['caption', 'dim-label'], wrap=True,
            justify=Gtk.Justification.CENTER))
        return footer

    def _build_content(self) -> Gtk.Stack:
        self.flow = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
            valign=Gtk.Align.START, min_children_per_line=1,
            max_children_per_line=30, column_spacing=14, row_spacing=14,
            margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)
        self.flow.set_filter_func(self._filter_row)
        self.flow.connect('child-activated', self._on_item_activated)

        self.listbox = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE,
            css_classes=['boxed-list'], valign=Gtk.Align.START,
            margin_top=24, margin_bottom=24, margin_start=24, margin_end=24)
        self.listbox.set_filter_func(self._filter_row)
        self.listbox.connect('row-activated', self._on_item_activated)

        no_results = Adw.StatusPage(
            icon_name='system-search-symbolic', title=_('No results'),
            description=_('No project matches this search.'))

        self.stack = Gtk.Stack()
        self.stack.add_named(Gtk.ScrolledWindow(child=self.flow), 'grid')
        self.stack.add_named(
            Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=900,
                                               child=self.listbox)),
            'list')
        self.stack.add_named(no_results, 'empty')
        return self.stack

    # -- actions ----------------------------------------------------------

    def _add_action(self, name: str, parameter_type: str | None,
                    callback) -> None:
        action = Gio.SimpleAction.new(
            name,
            GLib.VariantType.new(parameter_type) if parameter_type else None)
        action.connect('activate', callback)
        self.add_action(action)

    def _install_actions(self) -> None:
        self._add_action('export-all', None, lambda *args: self._export(None))
        self._add_action('import', None, lambda *args: self._import())
        self._add_action('open-vault', None,
                         lambda *args: choose_vault(self, self._vault_opened))
        self._add_action('restore-cloud', None,
                         lambda *args: restore_cloud(self,
                                                     self._vault_opened))
        self._add_action('deleted-projects', None,
                         lambda *args: self._show_trash())
        self._add_action('focus-search', None,
                         lambda *args: self.search.focus_text())
        self._add_action('edit-project', 'i', self._on_edit)
        self._add_action('export-project', 'i', self._on_export_project)
        self._add_action('delete-project', 'i', self._on_delete)

    def _project_for(self, parameter: GLib.Variant) -> Project | None:
        return self.db.get_project(parameter.get_int32())

    # -- project list -----------------------------------------------------

    def refresh(self) -> None:
        """Rebuild the tiles and rows, in-progress projects first."""
        today = date.today()
        projects = sorted(self.db.list_projects(),
                          key=lambda p: p.sort_key(today))
        self.flow.remove_all()
        self.listbox.remove_all()
        self._tiles.clear()
        self._searchable.clear()

        self.flow.append(self._make_new_tile())
        self.listbox.append(self._make_new_row())
        for project in projects:
            self._searchable[project.id] = Searchable.from_project(
                project, today)
            tile = Gtk.FlowBoxChild(child=self._make_card(project, today))
            tile.set_name(f'project-{project.id}')
            self.flow.append(tile)
            self.listbox.append(self._make_row(project, today))
        self._apply_tile_size()
        self._update_page()

    def _make_new_tile(self) -> Gtk.FlowBoxChild:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        content.append(Gtk.Image(icon_name='list-add-symbolic',
                                 pixel_size=48, vexpand=True,
                                 valign=Gtk.Align.END, margin_top=24))
        content.append(Gtk.Label(label=_('New reportage'),
                                 css_classes=['title-4'], vexpand=True,
                                 valign=Gtk.Align.START, margin_bottom=24))
        card = TileBox(content, css_classes=['card', 'activatable'])
        self._tiles.append((card, None))
        tile = Gtk.FlowBoxChild(child=card)
        tile.set_name('new')
        return tile

    def _make_new_row(self) -> Adw.ActionRow:
        row = Adw.ActionRow(title=_('New reportage'),
                            subtitle=_('Start a new project'),
                            activatable=True)
        row.add_prefix(Gtk.Image(icon_name='list-add-symbolic',
                                 pixel_size=32))
        row.set_name('new')
        return row

    def _make_card(self, project: Project, today: date) -> TileBox:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        cover = CoverArt()
        cover.set_cover(project.cover_path)
        overlay = Gtk.Overlay(child=cover)
        overlay.add_overlay(self._options_button(
            project, css_classes=['osd', 'circular'], halign=Gtk.Align.END,
            valign=Gtk.Align.START, margin_top=8, margin_end=8))
        content.append(overlay)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                       margin_top=12, margin_bottom=12,
                       margin_start=14, margin_end=14)
        # Title, with the status and the year on the right.
        title_line = Gtk.Box(spacing=8)
        title = self._label(project.title, ['title-3'])
        title.set_hexpand(True)
        title_line.append(title)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       valign=Gtk.Align.START, margin_top=4)
        badge = status_badge(project.status(today))
        if badge is not None:
            badge.set_halign(Gtk.Align.END)
            side.append(badge)
        years = year_span(project.start_date, project.end_date)
        if years:
            side.append(Gtk.Label(
                label=years, xalign=1, halign=Gtk.Align.END,
                css_classes=['caption', 'dim-label', 'numeric'],
                tooltip_text=format_period(project.start_date,
                                           project.end_date)))
        if side.get_first_child() is not None:
            title_line.append(side)
        body.append(title_line)
        if project.places:
            places = self._places_box(project)
            places.set_margin_top(8)
            body.append(places)
        if project.tags:
            tags = self._tags_box(project)
            tags.set_margin_top(4 if project.places else 8)
            body.append(tags)
        content.append(body)

        card = TileBox(content, css_classes=['card', 'activatable'],
                       overflow=Gtk.Overflow.HIDDEN)
        self._tiles.append((card, cover))
        return card

    def _make_row(self, project: Project, today: date) -> Gtk.ListBoxRow:
        """Avatar, title with its status, dates; places and tags right."""
        content = Gtk.Box(spacing=12, margin_top=6, margin_bottom=6,
                          margin_start=12, margin_end=6)

        avatar = Adw.Avatar(size=36, valign=Gtk.Align.CENTER)
        set_avatar_cover(avatar, project.cover_path)
        content.append(avatar)

        # Title, then the status right after it on the same line.
        title_line = Gtk.Box(spacing=10)
        title_line.append(Gtk.Label(
            label=project.title, xalign=0, ellipsize=Pango.EllipsizeMode.END,
            css_classes=['project-title']))
        badge = status_badge(project.status(today))
        if badge is not None:
            badge.set_valign(Gtk.Align.CENTER)
            title_line.append(badge)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       hexpand=True, valign=Gtk.Align.CENTER)
        text.append(title_line)
        period = format_period(project.start_date, project.end_date)
        subtitle = period
        if subtitle:
            text.append(Gtk.Label(
                label=subtitle, xalign=0, ellipsize=Pango.EllipsizeMode.END,
                css_classes=['caption', 'dim-label']))
        content.append(text)

        # Places above tags, small and right-aligned, to keep rows short.
        if project.places or project.tags:
            labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                             valign=Gtk.Align.CENTER, css_classes=['compact'])
            if project.places:
                places = self._places_box(project)
                places.set_halign(Gtk.Align.END)
                labels.append(places)
            if project.tags:
                tags = self._tags_box(project)
                tags.set_halign(Gtk.Align.END)
                labels.append(tags)
            content.append(labels)
        content.append(self._options_button(
            project, css_classes=['flat'], valign=Gtk.Align.CENTER))

        row = Gtk.ListBoxRow(child=content, activatable=True,
                             css_classes=['project-row'])
        row.set_name(f'project-{project.id}')
        return row

    @staticmethod
    def _label(text: str, css_classes: list[str],
               lines: int = 3) -> Gtk.Label:
        return Gtk.Label(label=text, xalign=0, wrap=True, lines=lines,
                         ellipsize=Pango.EllipsizeMode.END,
                         max_width_chars=TEXT_WIDTH_CHARS,
                         css_classes=css_classes)

    def _tags_box(self, project: Project) -> Adw.WrapBox:
        box = Adw.WrapBox(child_spacing=4, line_spacing=2)
        for tag in project.tags:
            button = Gtk.Button(
                label=f'#{tag}',
                css_classes=['flat', 'caption', 'accent', 'tag-button'],
                tooltip_text=_('Search for this tag'))
            button.connect('clicked', self._on_term_clicked,
                           term_for('tag', tag))
            box.append(button)
        return box

    def _places_box(self, project: Project) -> Adw.WrapBox:
        box = Adw.WrapBox(child_spacing=2, line_spacing=2)
        for place in project.places:
            content = Gtk.Box(spacing=4)
            content.append(Gtk.Image(icon_name='mark-location-symbolic',
                                     pixel_size=12))
            content.append(Gtk.Label(label=place, ellipsize=(
                Pango.EllipsizeMode.END), max_width_chars=TEXT_WIDTH_CHARS))
            button = Gtk.Button(
                child=content, css_classes=['flat', 'place-button'],
                tooltip_text=_('Search for this place'))
            button.connect('clicked', self._on_term_clicked,
                           term_for('place', place))
            box.append(button)
        return box

    def _options_button(self, project: Project, **props) -> Gtk.MenuButton:
        def item(label: str, action: str) -> Gio.MenuItem:
            entry = Gio.MenuItem.new(label, None)
            entry.set_action_and_target_value(
                action, GLib.Variant.new_int32(project.id))
            return entry

        menu = Gio.Menu()
        main_section = Gio.Menu()
        main_section.append_item(item(_('_Edit…'), 'win.edit-project'))
        main_section.append_item(item(_('E_xport…'), 'win.export-project'))
        menu.append_section(None, main_section)
        danger_section = Gio.Menu()
        danger_section.append_item(item(_('_Delete…'), 'win.delete-project'))
        menu.append_section(None, danger_section)
        return Gtk.MenuButton(
            icon_name='view-more-symbolic', menu_model=menu,
            tooltip_text=_('Project options'), **props)

    # -- search, view mode and tile size ----------------------------------

    def _visible(self, name: str) -> bool:
        if not name.startswith('project-'):
            return True   # the "new project" entries are always shown
        searchable = self._searchable.get(int(name.removeprefix('project-')))
        return searchable is None or searchable.matches(self._tokens)

    def _filter_row(self, row: Gtk.Widget) -> bool:
        return self._visible(row.get_name())

    def _update_page(self) -> None:
        """Pick the grid, the list, or the 'no results' page."""
        any_match = any(s.matches(self._tokens)
                        for s in self._searchable.values())
        if self._searchable and not any_match:
            self.stack.set_visible_child_name('empty')
        else:
            self.stack.set_visible_child_name(
                'list' if self._list_mode else 'grid')

    def _on_search_changed(self, field: SearchField) -> None:
        self._tokens = parse_query(field.query)
        self.flow.invalidate_filter()
        self.listbox.invalidate_filter()
        self._update_page()

    def _on_term_clicked(self, _button, term: str) -> None:
        """Add a tag or place to the search (clicking its chip removes it)."""
        self.search.add_term(term)

    def _on_view_toggled(self, button: Gtk.ToggleButton) -> None:
        self._list_mode = button.get_active()
        self.size_scale.set_sensitive(not self._list_mode)
        settings = self.get_application().settings
        if settings is not None:
            settings.set_boolean('list-view', self._list_mode)
        self._update_page()

    def _on_size_changed(self, scale: Gtk.Scale) -> None:
        self._tile_size = int(scale.get_value())
        settings = self.get_application().settings
        if settings is not None:
            settings.set_int('tile-size', self._tile_size)
        self._apply_tile_size()

    def _apply_tile_size(self) -> None:
        for card, cover in self._tiles:
            card.set_size_request(self._tile_size, -1)
            if cover is not None:
                cover.set_height(int(self._tile_size * COVER_RATIO))

    # -- opening, creating, editing ---------------------------------------

    def _on_item_activated(self, _container, item: Gtk.Widget) -> None:
        name = item.get_name()
        if name == 'new':
            self.on_new_project()
        elif name.startswith('project-'):
            project = self.db.get_project(int(name.removeprefix('project-')))
            if project is not None:
                self.get_application().open_project(project)

    def on_new_project(self) -> None:
        ProjectDialog(self.db, self._save_project).present(self)

    def _on_edit(self, _action, parameter: GLib.Variant) -> None:
        project = self._project_for(parameter)
        if project is not None:
            ProjectDialog(self.db, self._save_project,
                          project=project).present(self)

    def _save_project(self, project: Project) -> None:
        previous = (self.db.get_project(project.id)
                    if project.id is not None else None)
        self.db.save_project(project)
        if previous and previous.cover_path != project.cover_path:
            self.db.remove_cover(previous.cover_path)
        self.refresh()

    # -- delete -----------------------------------------------------------

    def _on_delete(self, _action, parameter: GLib.Variant) -> None:
        project = self._project_for(parameter)
        if project is None:
            return
        dialog = Adw.AlertDialog(
            heading=_('Delete “%s”?') % project.title,
            body=_('The project and everything recorded in it (agenda, '
                   'budget, notes, files, media descriptions) will be '
                   'removed from Carnet, also on the computers synchronised '
                   'with this one. Photos and videos saved on your disks '
                   'are not touched. For 30 days, it can be brought back '
                   'from Deleted Projects, in the main menu.'))
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('delete', _('Delete'))
        dialog.set_response_appearance('delete',
                                       Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.connect('response', self._on_delete_response, project)
        dialog.present(self)

    def _on_delete_response(self, _dialog, response: str,
                            project: Project) -> None:
        if response != 'delete':
            return
        path = self.db.path
        self.set_sensitive(False)

        def work() -> None:
            # A month in the trash first (a large project takes a while:
            # never in the window's way).
            if path is not None:
                db = Database(path)
                try:
                    trash.keep(db, db.get_project(project.id))
                finally:
                    db.close()
            GLib.idle_add(deleted)

        def deleted() -> bool:
            self.set_sensitive(True)
            self.db.delete_project(project.id)
            self.db.remove_cover(project.cover_path)
            self.refresh()
            self.toast(_('Project deleted'))
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    # -- deleted projects, kept a month -----------------------------------

    def _show_trash(self) -> None:
        dialog = Adw.Dialog(title=_('Deleted projects'), content_width=460,
                            content_height=420)
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(description=_(
            'Kept 30 days after they were deleted, here or on another '
            'computer. Brought back, a project comes back on the '
            'computers synchronised with this one too.'))
        kept = trash.kept_projects(self.db)
        for item in kept:
            when = GLib.DateTime.new_from_unix_local(int(item.deleted_at))
            row = Adw.ActionRow(title=item.title or _('Untitled'),
                                subtitle=when.format('%x %H:%M'))
            button = Gtk.Button(label=_('Bring back'),
                                valign=Gtk.Align.CENTER)
            button.connect('clicked', lambda _b, k=item: self._untrash(
                dialog, k))
            row.add_suffix(button)
            group.add(row)
        if not kept:
            group.add(Adw.ActionRow(title=_('No project deleted in the '
                                            'last 30 days')))
        page.add(group)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        dialog.set_child(view)
        dialog.present(self)

    def _untrash(self, dialog: Adw.Dialog, kept) -> None:
        try:
            trash.restore(self.db, kept)
        except (BackupError, sqlite3.Error, OSError) as error:
            self.toast(_('The project could not be brought back: %s')
                       % error)
            return
        dialog.close()
        self._vault_opened(kept.uuid)

    # -- backup export and import -----------------------------------------

    def _vault_opened(self, project_uuid: str) -> None:
        self.refresh()
        project = self.db.find_project_by_uuid(project_uuid)
        self.toast(_('“%s” is back') % project.title if project
                   else _('Project brought back'))

    def toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast(title=message))

    def _on_export_project(self, _action, parameter: GLib.Variant) -> None:
        project = self._project_for(parameter)
        if project is not None:
            self._export([project.id])

    def _export(self, project_ids: list[int] | None) -> None:
        today = date.today().isoformat()
        if project_ids is None:
            name = f'carnet-backup-{today}.zip'
        else:
            name = f'carnet-project-{project_ids[0]}-{today}.zip'
        dialog = Gtk.FileDialog(title=_('Export a backup'),
                                initial_name=name)
        dialog.save(self, None, self._on_export_chosen, project_ids)

    def _on_export_chosen(self, dialog: Gtk.FileDialog, result,
                          project_ids: list[int] | None) -> None:
        try:
            file = dialog.save_finish(result)
        except GLib.Error:
            return  # cancelled
        path = file.get_path()
        if not path:
            self.toast(_('Backup failed: this location is not supported'))
            return
        try:
            export_backup(self.db, path, project_ids)
        except (OSError, sqlite3.Error) as error:
            self.toast(_('Backup failed: %s') % error)
        else:
            self.toast(_('Backup saved'))

    def _import(self) -> None:
        archives = Gtk.FileFilter(name=_('Carnet backups'))
        archives.add_pattern('*.zip')
        archives.add_mime_type('application/zip')
        dialog = Gtk.FileDialog(title=_('Import a backup'),
                                default_filter=archives)
        dialog.open(self, None, self._on_import_chosen)

    def _on_import_chosen(self, dialog: Gtk.FileDialog, result) -> None:
        try:
            file = dialog.open_finish(result)
        except GLib.Error:
            return  # cancelled
        path = file.get_path()
        if not path:
            self.toast(_('Import failed: this location is not supported'))
            return
        try:
            outcome = import_backup(self.db, path)
        except (BackupError, OSError, sqlite3.Error,
                zipfile.BadZipFile) as error:
            self.toast(_('Import failed: %s') % error)
            return
        self.refresh()
        counts = {'created': outcome.created, 'updated': outcome.updated,
                  'skipped': outcome.skipped}
        self.toast(_('Imported: %(created)d new, %(updated)d updated, '
                     '%(skipped)d unchanged') % counts)
        if outcome.left_out:
            self.toast(ngettext(
                '%d record of the backup was left out: it was not valid',
                '%d records of the backup were left out: they were not '
                'valid', len(outcome.left_out)) % len(outcome.left_out))
