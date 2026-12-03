pkgdatadir = get_option('prefix') / get_option('datadir') / meson.project_name()
moduledir = pkgdatadir / 'carnet'
gnome = import('gnome')

gnome.compile_resources('carnet',
  'carnet.gresource.xml',
  gresource_bundle: true,
  install: true,
  install_dir: pkgdatadir,
)

python = import('python')

conf = configuration_data()
conf.set('PYTHON', python.find_installation('python3').full_path())
conf.set('VERSION', meson.project_version())
conf.set('localedir', get_option('prefix') / get_option('localedir'))
conf.set('pkgdatadir', pkgdatadir)

configure_file(
  input: 'carnet.in',
  output: 'carnet',
  configuration: conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'rwxr-xr-x'
)

carnet_sources = [
  '__init__.py',
  'activity.py',
  'agency.py',
  'agency_prefs.py',
  'agency_send.py',
  'application.py',
  'backup.py',
  'border.py',
  'budget.py',
  'budget_page.py',
  'calendar_export.py',
  'calendar_service.py',
  'calendar_view.py',
  'checkin.py',
  'checkin_service.py',
  'checkin_ui.py',
  'cli.py',
  'cloud.py',
  'cloud_page.py',
  'cloud_prefs.py',
  'cloud_restore.py',
  'cloud_service.py',
  'cloud_sync.py',
  'covers.py',
  'credentials.py',
  'dashboard.py',
  'documents.py',
  'documents_ui.py',
  'datepicker.py',
  'dates.py',
  'db.py',
  'delivery.py',
  'exif.py',
  'export_page.py',
  'files_page.py',
  'files_store.py',
  'geo.py',
  'gnome_calendar.py',
  'images.py',
  'import_dialog.py',
  'folder_watch.py',
  'importer.py',
  'lighttable.py',
  'lock.py',
  'lock_window.py',
  'main.py',
  'manager_window.py',
  'map_page.py',
  'media.py',
  'media_page.py',
  'notes_page.py',
  'opening.py',
  'paper_edit.py',
  'paper_edit_window.py',
  'people_page.py',
  'pitch.py',
  'places.py',
  'preferences.py',
  'project_dialog.py',
  'provenance.py',
  'richeditor.py',
  'richtext.py',
  'search.py',
  'search_dialog.py',
  'search_index.py',
  'searchfield.py',
  'speakers.py',
  'subtitles.py',
  'sync.py',
  'sync_service.py',
  'textutils.py',
  'thumbnails.py',
  'tokenentry.py',
  'transcript_window.py',
  'transcription.py',
  'transcription_service.py',
  'translation.py',
  'vault.py',
  'widgets.py',
  'window.py',
  'xmp.py',
  'xmp_watch.py',
]

install_data(carnet_sources, install_dir: moduledir)
