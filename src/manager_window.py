# manager_window.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The project manager: a searchable grid or list of projects."""

from __future__ import annotations

import sqlite3
import zipfile
from datetime import date
from gettext import gettext as _

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from .backup import BackupError, export_backup, import_backup
from .covers import CoverArt, set_avatar_cover
from .db import FINISHED, IN_PROGRESS, UPCOMING, Project
from .project_dialog import ProjectDialog
from .search import Searchable, parse_query, status_label

MIN_TILE = 160
MAX_TILE = 400
DEFAULT_TILE = 240
COVER_RATIO = 0.55            # cover height relative to the tile width
TEXT_WIDTH_CHARS = 20         # keeps wrapped labels from widening tiles

# Status -> (icon, style class). The style class gives the colour.
STATUS_STYLES = {
    IN_PROGRESS: ('media-record-symbolic', 'success'),
    UPCOMING: ('x-office-calendar-symbolic', 'accent'),
    FINISHED: ('object-select-symbolic', 'dim-label'),
}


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
        self._tile_size = (settings.get_int('tile-size')
                           if settings else DEFAULT_TILE)
        self._list_mode = (settings.get_boolean('list-view')
                           if settings else False)

        self._install_actions()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(self._build_header())
        self.toast_overlay = Adw.ToastOverlay(child=self._build_content())
        toolbar.set_content(self.toast_overlay)
        self.set_content(toolbar)
        self.refresh()

    @property
    def db(self):
        return self.get_application().db

    # -- construction -----------------------------------------------------

    def _build_header(self) -> Adw.HeaderBar:
        header = Adw.HeaderBar()

        new_button = Gtk.Button(label=_('New Project'),
                                css_classes=['suggested-action'])
        new_button.connect('clicked', lambda _btn: self.on_new_project())
        header.pack_start(new_button)
        header.pack_start(Gtk.Button(
            icon_name='document-save-symbolic', action_name='win.export-all',
            tooltip_text=_('Export a Backup…')))
        header.pack_start(Gtk.Button(
            icon_name='document-open-symbolic', action_name='win.import',
            tooltip_text=_('Import a Backup…')))

        self.search_entry = Gtk.SearchEntry(
            placeholder_text=_('Search projects, tags, places, years…'),
            tooltip_text=_('Tip: #tag searches tags only'))
        self.search_entry.connect('search-changed', self._on_search_changed)
        self.search_entry.connect('stop-search',
                                  lambda entry: entry.set_text(''))
        header.set_title_widget(Adw.Clamp(
            maximum_size=360, tightening_threshold=300,
            child=self.search_entry))

        menu = Gio.Menu()
        menu.append(_('_Keyboard Shortcuts'), 'app.shortcuts')
        menu.append(_('_About Carnet'), 'app.about')
        header.pack_end(Gtk.MenuButton(
            icon_name='open-menu-symbolic', menu_model=menu, primary=True,
            tooltip_text=_('Main Menu')))

        grid_button = Gtk.ToggleButton(icon_name='view-grid-symbolic',
                                       tooltip_text=_('Grid View'))
        self.list_button = Gtk.ToggleButton(
            icon_name='view-list-symbolic', tooltip_text=_('List View'),
            group=grid_button)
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
        self.size_scale.set_tooltip_text(_('Tile Size'))
        self.size_scale.set_value(self._tile_size)
        self.size_scale.set_sensitive(not self._list_mode)
        self.size_scale.connect('value-changed', self._on_size_changed)
        header.pack_end(self.size_scale)
        return header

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
            icon_name='system-search-symbolic', title=_('No Results'),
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
        self._add_action('focus-search', None,
                         lambda *args: self.search_entry.grab_focus())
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
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                       css_classes=['card', 'activatable'])
        card.append(Gtk.Image(icon_name='list-add-symbolic', pixel_size=48,
                              vexpand=True, valign=Gtk.Align.END,
                              margin_top=24))
        card.append(Gtk.Label(label=_('New Reportage'),
                              css_classes=['title-4'], vexpand=True,
                              valign=Gtk.Align.START, margin_bottom=24))
        self._tiles.append((card, None))
        tile = Gtk.FlowBoxChild(child=card)
        tile.set_name('new')
        return tile

    def _make_new_row(self) -> Adw.ActionRow:
        row = Adw.ActionRow(title=_('New Reportage'),
                            subtitle=_('Start a new project'),
                            activatable=True)
        row.add_prefix(Gtk.Image(icon_name='list-add-symbolic',
                                 pixel_size=32))
        row.set_name('new')
        return row

    def _make_card(self, project: Project, today: date) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       css_classes=['card', 'activatable'],
                       overflow=Gtk.Overflow.HIDDEN)

        cover = CoverArt()
        cover.set_cover(project.cover_path)
        overlay = Gtk.Overlay(child=cover)
        overlay.add_overlay(self._options_button(
            project, css_classes=['osd', 'circular'], halign=Gtk.Align.END,
            valign=Gtk.Align.START, margin_top=8, margin_end=8))
        card.append(overlay)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                       margin_top=12, margin_bottom=12,
                       margin_start=14, margin_end=14)
        badge = self._status_badge(project.status(today))
        if badge is not None:
            body.append(badge)
        body.append(self._label(project.title, ['heading']))
        for text in (project.period, ', '.join(project.places)):
            if text:
                body.append(self._label(text, ['dim-label']))
        if project.summary.strip():
            body.append(self._label(project.summary.strip(),
                                    ['caption', 'dim-label'], lines=2))
        if project.tags:
            body.append(self._tags_box(project))
        card.append(body)

        self._tiles.append((card, cover))
        return card

    def _make_row(self, project: Project, today: date) -> Adw.ActionRow:
        place = ', '.join(project.places)
        details = ' · '.join(t for t in (project.period, place) if t)
        subtitle = '\n'.join(
            t for t in (details, project.summary.strip()) if t)
        row = Adw.ActionRow(title=project.title, subtitle=subtitle,
                            use_markup=False, subtitle_lines=2,
                            activatable=True)
        row.set_name(f'project-{project.id}')

        avatar = Adw.Avatar(size=48)
        set_avatar_cover(avatar, project.cover_path)
        row.add_prefix(avatar)

        badge = self._status_badge(project.status(today))
        if badge is not None:
            badge.set_valign(Gtk.Align.CENTER)
            row.add_suffix(badge)
        if project.tags:
            tags = self._tags_box(project)
            tags.set_valign(Gtk.Align.CENTER)
            row.add_suffix(tags)
        row.add_suffix(self._options_button(
            project, css_classes=['flat'], valign=Gtk.Align.CENTER))
        return row

    @staticmethod
    def _label(text: str, css_classes: list[str],
               lines: int = -1) -> Gtk.Label:
        return Gtk.Label(label=text, xalign=0, wrap=True, lines=lines,
                         ellipsize=Pango.EllipsizeMode.END,
                         max_width_chars=TEXT_WIDTH_CHARS,
                         css_classes=css_classes)

    @staticmethod
    def _status_badge(status: str) -> Gtk.Box | None:
        style = STATUS_STYLES.get(status)
        if style is None:
            return None
        icon, css_class = style
        box = Gtk.Box(spacing=6, halign=Gtk.Align.START,
                      css_classes=[css_class])
        box.append(Gtk.Image(icon_name=icon))
        box.append(Gtk.Label(label=status_label(status),
                             css_classes=['caption-heading']))
        return box

    def _tags_box(self, project: Project) -> Adw.WrapBox:
        box = Adw.WrapBox(child_spacing=4, line_spacing=2)
        for tag in project.tags:
            button = Gtk.Button(
                label=f'#{tag}', css_classes=['flat', 'caption', 'accent'],
                tooltip_text=_('Search for this tag'))
            button.connect('clicked', self._on_tag_clicked, tag)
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
            tooltip_text=_('Project Options'), **props)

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

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._tokens = parse_query(entry.get_text())
        self.flow.invalidate_filter()
        self.listbox.invalidate_filter()
        self._update_page()

    def _on_tag_clicked(self, _button, tag: str) -> None:
        query = f'#"{tag}"' if ' ' in tag else f'#{tag}'
        self.search_entry.set_text(query)
        self.search_entry.set_position(-1)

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
            body=_('The project, its notes and its metadata will be '
                   'removed from Carnet. Photos and videos already saved '
                   'on your disk are not touched.'))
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
        if response == 'delete':
            self.db.delete_project(project.id)
            self.db.remove_cover(project.cover_path)
            self.refresh()
            self.toast(_('Project deleted'))

    # -- backup export and import -----------------------------------------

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
        dialog = Gtk.FileDialog(title=_('Export a Backup'),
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
        dialog = Gtk.FileDialog(title=_('Import a Backup'),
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
