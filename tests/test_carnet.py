import contextlib, io, json, sqlite3, sys, tempfile, time, zipfile
from datetime import date
from pathlib import Path

from carnet import backup, cli, places, search, textutils
from carnet import db as dbm
from carnet.db import Database, Project

tmp = Path(tempfile.mkdtemp())


def ok(cond, msg):
    print(('PASS ' if cond else 'FAIL ') + msg)
    if not cond:
        sys.exit(1)


today = date(2026, 12, 2)
def P(title, s=None, e=None, i=1):
    return Project(i, title, s, e)

# statuses and ordering
ok(P('a', '2026-12-01').status(today) == 'in-progress', 'open-ended started -> in progress')
ok(P('a', '2026-12-02').status(today) == 'in-progress', 'starts today -> in progress')
ok(P('a', '2026-12-03').status(today) == 'upcoming', 'future -> upcoming')
ok(P('a', '2026-11-01', '2026-12-01').status(today) == 'finished', 'ended yesterday -> finished')
ok(P('a', '2026-11-01', '2026-12-02').status(today) == 'in-progress', 'ends today -> in progress')
ok(P('a').status(today) == 'undated', 'no dates -> undated')
ps = [P('fin', '2026-01-01', '2026-01-05', 1), P('fut2', '2027-05-01', None, 2),
      P('cur', '2026-12-01', None, 3), P('undated', None, None, 4),
      P('fut1', '2026-12-20', None, 5), P('fin2', '2026-06-01', '2026-06-02', 6)]
ok([p.title for p in sorted(ps, key=lambda p: p.sort_key(today))] ==
   ['cur', 'fut1', 'fut2', 'fin2', 'fin', 'undated'], 'sort: in progress, upcoming, finished, undated')

# database
d = Database(tmp / 'a' / 'carnet.db')
a = d.save_project(Project(None, 'Gaza', '2026-12-01', None, places=['Gaza'], tags=['guerre', 'Human rights']))
b = d.save_project(Project(None, 'Paris', '2026-05-01', '2026-05-04', tags=['street']))
d.save_project(Project(None, 'Futur', '2027-01-01'))
ok([p.title for p in d.active_projects('2026-12-02')] == ['Gaza'], 'active_projects includes open-ended started project')
ok(d.active_projects('2026-11-30') == [], 'not active before start')
ok(len(a.uuid) == 32 and a.updated_at.endswith('Z') and '.' in a.updated_at, 'uuid + millisecond updated_at')
t1 = a.updated_at; time.sleep(0.01); d.save_project(a)
ok(a.updated_at > t1, 'two quick saves get ordered timestamps')
ok(d.tag_names() == ['guerre', 'Human rights', 'street'], 'tag_names for autocompletion')

old = tmp / 'v1.db'
con = sqlite3.connect(old)
con.executescript(dbm.MIGRATIONS[0] + 'PRAGMA user_version = 1;')
con.execute("INSERT INTO projects (title, naming_template) VALUES ('legacy', 'x')")
con.execute("INSERT INTO people (name) VALUES ('Old Person')")
con.commit(); con.close()
m = Database(old)
lp = m.list_projects()[0]
ok(lp.title == 'legacy' and len(lp.uuid) == 32 and lp.updated_at and lp.cover_path == '', 'migration v1->v2 backfills uuid/updated_at')
ok(m.conn.execute('PRAGMA user_version').fetchone()[0] == 2 and len(m.list_people()[0]['uuid']) == 32, 'schema v2, people uuid backfilled')
ok(Database(old).conn.execute('PRAGMA user_version').fetchone()[0] == 2, 'reopening does not re-migrate')

# covers
cov = d.new_cover_path('.jpg'); cov.write_bytes(b'\xff\xd8fake')
a.cover_path = str(cov); d.save_project(a)
outside = tmp / 'precious.jpg'; outside.write_bytes(b'x')
d.remove_cover(outside)
ok(outside.exists(), 'remove_cover never touches files outside covers dir')
ok(d.new_cover_path().parent == d.covers_dir, 'new cover path is inside covers dir')

# export
amal = d.add_person('Amal', 'fixeur', '+972', 'n')
d.link_person(a.id, amal, 'fixeur principal')
zip_a = tmp / 'a.zip'
ok(backup.export_backup(d, zip_a) == 3, 'export all = 3 projects')
z = zipfile.ZipFile(zip_a); names = z.namelist(); data = json.loads(z.read('carnet.json'))
ok('carnet.json' in names and any(n.startswith('covers/') for n in names), 'zip holds json + cover')
ok(data['version'] == 2 and all(p['uuid'] for p in data['projects']), 'format v2 with uuids')
zip_one = tmp / 'one.zip'
ok(backup.export_backup(d, zip_one, [b.id]) == 1, 'export single project')
ok(json.loads(zipfile.ZipFile(zip_one).read('carnet.json'))['people'] == [], 'single export carries only linked people')

# import / sync between two "machines"
e = Database(tmp / 'b' / 'carnet.db')
r = backup.import_backup(e, zip_a)
ok((r.created, r.updated, r.skipped) == (3, 0, 0), f'import creates 3 ({r})')
ea = e.find_project_by_uuid(a.uuid)
ok(ea.title == 'Gaza' and ea.tags == ['guerre', 'Human rights'], 'metadata imported')
ok(Path(ea.cover_path).is_file() and Path(ea.cover_path).parent == e.covers_dir, 'cover copied into local covers dir')
ok(e.project_people(ea.id)[0]['role'] == 'fixeur principal', 'people link and role restored')
r = backup.import_backup(e, zip_a)
ok((r.created, r.updated, r.skipped) == (0, 0, 3), f're-import is idempotent ({r})')
a.title = 'Gaza (renamed)'; d.save_project(a)
zip_a2 = tmp / 'a2.zip'; backup.export_backup(d, zip_a2)
old_cover = ea.cover_path
r = backup.import_backup(e, zip_a2)
ok((r.created, r.updated, r.skipped) == (0, 1, 2), f'newer version updates only that project ({r})')
ok(e.find_project_by_uuid(a.uuid).title == 'Gaza (renamed)', 'rename synced')
r = backup.import_backup(e, zip_a)
ok(r.updated == 0 and r.skipped == 3, f'older archive never overwrites newer data ({r})')
r = backup.import_backup(e, zip_a, overwrite=True)
ok(r.updated == 3 and e.find_project_by_uuid(a.uuid).title == 'Gaza', '--overwrite forces the older archive')
ok(len(e.list_projects()) == 3, 'no duplicates after all that')
ok(len(list(e.covers_dir.iterdir())) == 1, 'no orphan cover files left behind')

# broken / hostile archives
bad = tmp / 'bad.zip'; bad.write_bytes(b'not a zip')
for label, path in (('garbage file', bad), ('missing file', tmp / 'nope.zip')):
    try:
        backup.import_backup(e, path); ok(False, label)
    except backup.BackupError as err:
        ok(True, f'{label} -> BackupError')
def archive(name, payload, extra=()):
    path = tmp / name
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('carnet.json', json.dumps(payload))
        for arc, blob in extra:
            zf.writestr(arc, blob)
    return path
for label, payload in (('foreign json', {'format': 'x', 'version': 1}),
                       ('future version', {'format': 'carnet-backup', 'version': 99, 'projects': []}),
                       ('project without title', {'format': 'carnet-backup', 'version': 2, 'projects': [{'uuid': 'z'}]})):
    try:
        backup.import_backup(e, archive(label.replace(' ', '_') + '.zip', payload)); ok(False, label)
    except backup.BackupError:
        ok(True, f'{label} refused')
evil = archive('evil.zip', {'format': 'carnet-backup', 'version': 2, 'projects': [
    {'uuid': 'u1', 'title': 'Evil', 'start_date': 'nope', 'cover': 'covers/../../../tmp/pwned.jpg',
     'tags': ['ok', 3, None], 'people': [{'person_uuid': 'ghost'}]}]},
    [('covers/../../../tmp/pwned.jpg', b'zzz')])
backup.import_backup(e, evil)
ev = e.find_project_by_uuid('u1')
ok(ev.title == 'Evil' and ev.start_date is None and ev.tags == ['ok'], 'invalid dates and tags sanitised')
ok(not Path('/tmp/pwned.jpg').exists() and (ev.cover_path == '' or Path(ev.cover_path).parent == e.covers_dir), 'path traversal in cover name has no effect')

# CLI
def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as exit_:
            code = exit_.code
    return code, out.getvalue(), err.getvalue()
dbpath = str(tmp / 'a' / 'carnet.db')
code, out, err = run('list', '--db', dbpath)
ok(code == 0 and 'Gaza' in out.split('\n')[0], 'list: in-progress project first')
code, out, err = run('list', '--db', dbpath, '--status', 'upcoming', '--json')
ok(code == 0 and [p['title'] for p in json.loads(out)] == ['Futur'], 'list --status upcoming --json')
code, out, err = run('show', a.uuid[:8], '--db', dbpath)
sj = json.loads(out)
ok(code == 0 and sj['people'][0]['name'] == 'Amal' and sj['status'] == 'in-progress', 'show by uuid prefix')
code, out, err = run('show', '999', '--db', dbpath)
ok(code == 1 and 'no such project' in err and out == '', 'unknown project: exit 1, message on stderr')
code, out, err = run('export', '--db', dbpath, '-o', str(tmp / 'cli.zip'), '-p', str(b.id))
ok(code == 0 and out.strip() == str(tmp / 'cli.zip') and zipfile.is_zipfile(tmp / 'cli.zip'), 'export -p -o prints the path')
code, out, err = run('import', str(tmp / 'cli.zip'), '--db', str(tmp / 'c' / 'carnet.db'))
ok(code == 0 and 'created: 1' in out, 'import into a fresh database')
code, out, err = run('import', str(bad), '--db', dbpath)
ok(code == 1 and err.startswith('carnet: error:'), 'garbage import: exit 1')
code, out, err = run('frobnicate')
ok(code == 2, 'unknown command: exit 2')
sys.argv = ['carnet', 'list', '--db', dbpath]
from carnet import main as mainmod
out = io.StringIO()
with contextlib.redirect_stdout(out):
    rc = mainmod.main('0.1.0')
ok(rc == 0 and 'Gaza' in out.getvalue() and 'gi.repository' not in sys.modules, 'main() runs the CLI without importing GTK')

# places, text, search
w = places.world_places()
ok('Sahel' in w and 'France' in w, 'regions and countries present')
ok(any(n.endswith('(France)') for n in w), 'subdivisions present as "Name (Country)"')
ok(not any(',' in n for n in w), 'no place name contains the comma separator')
wc = places._without_comma
ok(wc('Korea, Republic of') == 'Republic of Korea' and wc('Madrid, Comunidad de') == 'Comunidad de Madrid' and wc('France') == 'France', 'inverted names are put back in order')
ok(wc('Bonaire, Sint Eustatius and Saba') == 'Bonaire – Sint Eustatius and Saba' and wc('Tierra del Fuego, Antártida, e Islas del Atlántico Sur') == 'Tierra del Fuego – Antártida – e Islas del Atlántico Sur', 'lists are joined with a dash, not inverted')
ok(len({textutils.fold(n) for n in w}) == len(places.unique_names(w)) if hasattr(places, 'unique_names') else True, 'ok')
print('   world places:', len(w))
ok(textutils.fold('Île-de-France') == 'ile-de-france', 'fold strips accents')
ok(textutils.unique_names([' Gaza', 'gaza', 'Île', 'ile', '']) == ['Gaza', 'Île'], 'unique_names ignores case and accents')
gaza = d.get_project(a.id)
def S(q, project=gaza):
    return search.Searchable.from_project(project, today).matches(search.parse_query(q))
ok(S('gaza') and S('GAZA') and S('2026') and S('2026-12') and S('guerre') and S('in progress'), 'matches title/year/date/tag/status')
ok(S('#guerre') and not S('#gaza') and S('#"human rights"') and not S('#"human"') and S('#human'), 'tag tokens: #x partial, #"x y" exact')
ok(S('gaza guerre') and not S('gaza paris'), 'all tokens must match')
ok(not S('2025'), 'year before the start does not match')
paris = d.get_project(b.id)
ok(S('2026', paris) and not S('2027', paris), 'year range of a finished project')
ok(search.parse_query('#') == [] and search.parse_query('') == [], 'empty tokens ignored')

# dates shown in the interface (C locale: English month names)
from carnet import dates
ok(dates.format_period('2026-11-20', None) == '20 Nov 2026' and dates.format_period(None, None) == '', 'single date, undated')
ok(dates.format_period('2026-01-10', '2026-01-20') == '10 Jan → 20 Jan 2026', 'period within a year: year once')
ok(dates.format_period('2025-12-28', '2026-01-03') == '28 Dec 2025 → 3 Jan 2026', 'period across years: both years')
ok(dates.format_period('2026-05-01', '2026-05-01') == '1 May 2026' and dates.format_period('junk', None) == '', 'same day once, bad date ignored')
ok(dates.year_span('2026-11-20', None) == '2026' and dates.year_span('2025-12-28', '2026-01-03') == '2025–2026' and dates.year_span(None, None) == '', 'year span')

# EXIF orientation
import struct
from carnet import exif
def tiff_block(order, value):
    f = '<' if order == b'II' else '>'
    return order + struct.pack(f + 'HI', 42, 8) + struct.pack(f + 'H', 1) + struct.pack(f + 'HHIHH', 0x0112, 3, 1, value, 0) + struct.pack(f + 'I', 0)
def jpeg_with(app1):
    jfif = b'\xff\xe0' + struct.pack('>H', 16) + b'JFIF\x00' + bytes(9)
    seg = b'\xff\xe1' + struct.pack('>H', len(app1) + 2) + app1
    return b'\xff\xd8' + jfif + seg + b'\xff\xda\x00\x02' + bytes(50) + b'\xff\xd9'
tmpd = Path(tempfile.mkdtemp())
cases = {'mm6.jpg': jpeg_with(b'Exif\x00\x00' + tiff_block(b'MM', 6)),
         'ii8.jpg': jpeg_with(b'Exif\x00\x00' + tiff_block(b'II', 8)),
         'raw3.tif': tiff_block(b'II', 3),
         'none.jpg': jpeg_with(b'XMP stuff'),
         'bad.jpg': jpeg_with(b'Exif\x00\x00MM\x00*\x00\x00\xff\xff'),
         'junk.jpg': jpeg_with(b'Exif\x00\x00' + tiff_block(b'MM', 42)),
         'text.txt': b'hello'}
for name, data in cases.items():
    (tmpd / name).write_bytes(data)
got = {name: exif.orientation(tmpd / name) for name in cases}
ok(got == {'mm6.jpg': 6, 'ii8.jpg': 8, 'raw3.tif': 3, 'none.jpg': 1, 'bad.jpg': 1, 'junk.jpg': 1, 'text.txt': 1}, 'EXIF orientation: JPEG both byte orders, TIFF, missing/corrupt -> 1')
ok(exif.orientation(tmpd / 'missing.jpg') == 1, 'EXIF orientation of a missing file is 1')
ok(S('@gaza') and S('@"Gaza"') and not S('@guerre') and not S('@"gaz"') and not S('#gaza'), 'place tokens: @x partial, @"x y" exact')
ok(search.split_terms('gaza #gu') == ([], 'gaza #gu') and search.split_terms('gaza #gu ') == (['gaza', '#gu'], ''), 'terms finished by a space')
ok(search.split_terms('#"human ') == ([], '#"human ') and search.split_terms('#"human', final=True) == (['#"human"'], ''), 'open quotes wait, Enter closes them')
ok(search.split_terms('# @ x ') == (['x'], ''), 'empty terms dropped')
ok(search.term_for('place', 'Middle "East"') == '@"Middle East"' and S(search.term_for('tag', 'Human rights')), 'exact term for a tag or place')
ok(search.describe_term('@"Middle East"') == ('place', 'Middle East') and search.describe_term('#"a b"') == ('tag', '#a b') and search.describe_term('"x y"') == ('text', 'x y'), 'term labels')
# French catalogue: world regions are translated
import gettext, os, shutil, subprocess
if shutil.which('msgfmt'):
    po = Path(__file__).resolve().parent.parent / 'po' / 'fr.po'
    localedir = Path(tempfile.mkdtemp())
    (localedir / 'fr' / 'LC_MESSAGES').mkdir(parents=True)
    subprocess.run(['msgfmt', '--check', '-o', str(localedir / 'fr' / 'LC_MESSAGES' / 'carnet.mo'), str(po)], check=True)
    saved = os.environ.get('LANGUAGE'), gettext.textdomain()
    os.environ['LANGUAGE'] = 'fr'
    gettext.bindtextdomain('carnet', str(localedir))
    gettext.textdomain('carnet')
    places.world_places.cache_clear()
    fr_places = places.world_places()
    ok(all(n in fr_places for n in ('Moyen-Orient', 'Afrique de l’Ouest', 'Corne de l’Afrique', 'Sahel')) and 'Middle East' not in fr_places, 'world regions translated in French')
    ok(not any(',' in n for n in fr_places), 'no comma in French place names either')
    if saved[0] is None:
        del os.environ['LANGUAGE']
    else:
        os.environ['LANGUAGE'] = saved[0]
    gettext.textdomain(saved[1])
    places.world_places.cache_clear()
else:
    print('SKIP French catalogue (msgfmt not installed)')
print('ALL OK')
