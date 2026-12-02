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
ok(m.conn.execute('PRAGMA user_version').fetchone()[0] == len(dbm.MIGRATIONS) and len(m.list_people()[0]['uuid']) == 32, 'schema up to date, people uuid backfilled')
ok(Database(old).conn.execute('PRAGMA user_version').fetchone()[0] == len(dbm.MIGRATIONS), 'reopening does not re-migrate')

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
ok(data['version'] == backup.VERSION and all(p['uuid'] for p in data['projects']), 'current format with uuids')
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
digits = d.save_project(Project(None, 'Digits', uuid='12345678' + 'a' * 24))
code, out, err = run('show', '12345678', '--db', dbpath)
ok(code == 0 and json.loads(out)['title'] == 'Digits', 'a uuid prefix made of digits is found too')
d.delete_project(digits.id)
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

# phase 2: inside a project (agenda, budget, notes, files) ---------------
from carnet import budget
from carnet.db import AgendaItem, Transaction, Note, Folder, StoredFile
f = Database(tmp / 'p2' / 'carnet.db')
rep = f.save_project(Project(None, 'Sahel', '2026-12-01', '2026-12-10'))
stamp = f.get_project(rep.id).updated_at; time.sleep(0.01)
ev = f.save_agenda_item(AgendaItem(None, rep.id, dbm.EVENT, ' Interview ', '2026-12-02', '14:00', '15:00', 'Niamey'))
ok(ev.id and len(ev.uuid) == 32 and ev.title == 'Interview', 'event saved, title trimmed')
ok(f.get_project(rep.id).updated_at > stamp, 'adding an event touches the project')
f.save_agenda_item(AgendaItem(None, rep.id, dbm.EVENT, 'Breakfast', '2026-12-02', '08:00'))
f.save_agenda_item(AgendaItem(None, rep.id, dbm.TASK, 'Visa', None))
f.save_agenda_item(AgendaItem(None, rep.id, dbm.EVENT, 'Arrival', '2026-12-02'))
task = f.save_agenda_item(AgendaItem(None, rep.id, dbm.TASK, 'Batteries', '2026-12-01'))
ok([i.title for i in f.agenda(rep.id)] == ['Batteries', 'Arrival', 'Breakfast', 'Interview', 'Visa'], 'agenda: by day, whole day first, then time, undated last')
task.done = True; f.save_agenda_item(task)
ok([i.done for i in f.agenda(rep.id) if i.title == 'Batteries'] == [True], 'task done flag persisted as bool')
f.delete_agenda_item(ev.id)
ok(len(f.agenda(rep.id)) == 4, 'event deleted')

t1 = f.save_transaction(Transaction(None, rep.id, dbm.EXPENSE, '2026-12-02', 'transport', 'Taxi', 1550, 'eur'))
f.save_transaction(Transaction(None, rep.id, dbm.EXPENSE, '2026-12-03', 'fixer', 'Moussa', 2500000, 'XOF'))
f.save_transaction(Transaction(None, rep.id, dbm.INCOME, '2026-12-05', 'sale', 'Le Monde', 40000, 'EUR'))
f.save_transaction(Transaction(None, rep.id, dbm.EXPENSE, '2026-12-04', 'transport', 'Train', 4450, 'EUR'))
ok(t1.currency == 'EUR' and [t.label for t in f.transactions(rep.id)][0] == 'Le Monde', 'currency upper-cased, newest day first')
try:
    f.save_transaction(Transaction(None, rep.id, dbm.EXPENSE, None, 'food', 'x', -5)); ok(False, 'negative amount refused')
except ValueError:
    ok(True, 'negative amount refused')
tot = budget.summarize(f.transactions(rep.id))
ok([t.currency for t in tot] == ['EUR', 'XOF'] and tot[0].expenses == 6000 and tot[0].income == 40000 and tot[0].balance == 34000, 'totals per currency')
ok(tot[0].by_category[(dbm.EXPENSE, 'transport')] == 6000, 'totals per category')
ok(f.currencies(rep.id)[0] == 'EUR', 'last used currency first')
pa = budget.parse_amount
ok([pa(x) for x in ('12', '12.5', '12,50', '1 234,56', '1,234.56', '1.234,56', '1 234', '€ 3', '1,234', '0,05')] ==
   [1200, 1250, 1250, 123456, 123456, 123456, 123400, 300, 123400, 5], 'amounts typed in many ways')
ok([pa(x) for x in ('', 'abc', '-5', '1e3', ',')] == [None] * 5, 'invalid amounts refused')
ok(budget.format_amount(123456, 'EUR', point=',', thousands=' ') == '1 234,56 €' and budget.format_amount(2500000, 'XOF', point=',', thousands=' ') == '25 000 FCFA' and budget.format_amount(-150, 'CHF', point='.', thousands=',') == '-1.50 CHF', 'amounts formatted with symbol, no cents for FCFA')
ok(budget.category_label(dbm.EXPENSE, 'fixer') == 'Fixer & Translation' and budget.category_label(dbm.INCOME, 'zzz') == 'zzz', 'category labels')
ok(budget.is_currency('EUR') and not budget.is_currency('EU') and not budget.is_currency('eur'), 'currency codes')
csv_path = tmp / 'budget.csv'
ok(budget.export_csv(f.transactions(rep.id), csv_path) == 4, 'CSV export count')
rows = csv_path.read_text(encoding='utf-8').splitlines()
ok(rows[1].startswith('2026-12-05,Income,Sale,Le Monde,400.00,EUR') and '-15.50,EUR' in rows[-1], 'CSV rows: signed amounts with a dot')

n1 = f.save_note(Note(None, rep.id, '2026-12-03', 'Market', 'Long text'))
f.save_note(Note(None, rep.id, '2026-12-01', 'Arrival'))
f.save_note(Note(None, rep.id, None, 'Ideas'))
ok([n.title for n in f.notes(rep.id)] == ['Arrival', 'Market', 'Ideas'] and n1.created_at == n1.updated_at, 'notes by day, undated last')
time.sleep(0.01); n1.body = 'Edited'; f.save_note(n1)
ok(n1.updated_at > n1.created_at, 'editing a note refreshes its updated_at')

src_file = tmp / 'contract.PDF'; src_file.write_bytes(b'%PDF-1.4 contract')
top = f.save_folder(Folder(None, rep.id, None, ' Admin '))
sub = f.save_folder(Folder(None, rep.id, top.id, 'Visas'))
other = f.save_folder(Folder(None, rep.id, None, 'Press'))
def store(name, folder, tags=()):
    stored_name = f.new_stored_name(rep.uuid, name)
    shutil.copyfile(src_file, f.stored_path(stored_name))
    return f.save_file(StoredFile(None, rep.id, folder, name, stored_name, name, 'application/pdf', src_file.stat().st_size, tags=list(tags)))
c1 = store('contract.PDF', top.id, ['Contrat', 'contrat', 'urgent'])
c2 = store('visa.pdf', sub.id)
c3 = store('press card.pdf', other.id)
ok(top.name == 'Admin' and c1.stored_name.endswith('/contract.PDF') and c1.stored_name.startswith(rep.uuid + '/') and c1.stored_name.count('/') == 2, 'stored under the project, in its own folder, name kept')
ok(f.stored_path(c1).read_bytes().startswith(b'%PDF') and f.stored_path('../../etc/passwd') is None and f.stored_path('') is None, 'stored path resolves inside files dir only')
ok([dbm.safe_filename(x) for x in ('../../etc/passwd', '..', 'a\\b.txt', ' a:b?.pdf ', '', 'x' * 300 + '.pdf')] == ['passwd', 'file', 'b.txt', 'a_b_.pdf', 'file', 'x' * 196 + '.pdf'], 'unsafe file names cleaned')
ok([x.tags for x in f.files(rep.id) if x.id == c1.id] == [['Contrat', 'urgent']] and f.file_tag_names(rep.id) == ['Contrat', 'urgent'], 'file tags deduplicated')
old_c1 = f.stored_path(c1); c1.name = 'Contract signed.pdf'; c1.folder_id = None; f.save_file(c1)
ok(c1.stored_name.endswith('/Contract signed.pdf') and f.stored_path(c1).is_file() and not old_c1.exists(), 'renaming a file renames its stored copy')
ok([x.name for x in f.files(rep.id)][0] == 'Contract signed.pdf' and f.files(rep.id)[0].folder_id is None, 'file renamed and moved')
ok(sorted(f.folder_descendants(top.id)) == sorted([top.id, sub.id]), 'folder tree')
visa_path = f.stored_path(c2)
f.delete_folder(top.id)
ok([x.name for x in f.folders(rep.id)] == ['Press'] and [x.name for x in f.files(rep.id)] == ['Contract signed.pdf', 'press card.pdf'] and not visa_path.exists() and not visa_path.parent.exists(), 'deleting a folder removes its sub-folders, files and stored copies')

# backup of the content, merged on another machine
f.save_agenda_item(AgendaItem(None, rep.id, dbm.TASK, 'Hard drive', '2026-12-09', done=True))
zip_p2 = tmp / 'p2.zip'
backup.export_backup(f, zip_p2)
zdata = json.loads(zipfile.ZipFile(zip_p2).read('carnet.json'))['projects'][0]
ok(len(zdata['agenda']) == 5 and len(zdata['transactions']) == 4 and len(zdata['notes']) == 3 and len(zdata['files']) == 2, 'content exported')
ok(all(name in zipfile.ZipFile(zip_p2).namelist() for name in (x['archive_name'] for x in zdata['files'])), 'stored files in the archive')
g = Database(tmp / 'p2b' / 'carnet.db')
backup.import_backup(g, zip_p2)
gp = g.find_project_by_uuid(rep.uuid)
ok([(i.title, i.done) for i in g.agenda(gp.id)] == [(i.title, i.done) for i in f.agenda(rep.id)], 'agenda restored')
ok([(t.uuid, t.amount, t.currency) for t in g.transactions(gp.id)] == [(t.uuid, t.amount, t.currency) for t in f.transactions(rep.id)], 'budget restored with uuids')
ok([(n.title, n.day, n.updated_at) for n in g.notes(gp.id)] == [(n.title, n.day, n.updated_at) for n in f.notes(rep.id)], 'notes restored with their times')
gfiles = g.files(gp.id)
ok([x.name for x in gfiles] == ['Contract signed.pdf', 'press card.pdf'] and g.stored_path(gfiles[0]).read_bytes() == src_file.read_bytes(), 'files restored with their content')
ok(g.folders(gp.id)[0].name == 'Press' and gfiles[1].folder_id == g.folders(gp.id)[0].id and gfiles[0].tags == ['Contrat', 'urgent'], 'folders and tags restored')
ok(gp.updated_at == f.get_project(rep.id).updated_at, 'import keeps the project timestamp')
old_stored = g.stored_path(gfiles[0])
time.sleep(0.01); f.delete_transaction(t1.id)
backup.export_backup(f, zip_p2)
r = backup.import_backup(g, zip_p2)
ok(r.updated == 1 and len(g.transactions(gp.id)) == 3 and len(g.files(gp.id)) == 2 and not old_stored.exists() and len(list((g.files_dir / rep.uuid).iterdir())) == 2, 'newer content replaces the old one, no orphan files')
r = backup.import_backup(g, zip_a)   # v2-style archive of other projects: no content keys
ok(len(g.transactions(gp.id)) == 3, 'archives without content keep what is there')
legacy = archive('legacy.zip', {'format': 'carnet-backup', 'version': 2, 'projects': [{'uuid': rep.uuid, 'title': 'Sahel (old app)', 'updated_at': '2999-01-01T00:00:00.000Z'}]})
backup.import_backup(g, legacy)
ok(g.find_project_by_uuid(rep.uuid).title == 'Sahel (old app)' and len(g.notes(gp.id)) == 3, 'a v2 backup updates metadata, keeps the content')
hostile = archive('hostile.zip', {'format': 'carnet-backup', 'version': 3, 'projects': [{'uuid': 'h1', 'title': 'H', 'updated_at': 'x',
    'agenda': [{'title': ''}, {'title': 'ok', 'kind': 'zzz', 'start_time': '25:00', 'uuid': ev.uuid}, 'junk'],
    'transactions': [{'amount': -1, 'currency': 'EUR'}, {'amount': True, 'currency': 'EUR'}, {'amount': 5, 'currency': 'euro'}, {'amount': 5, 'currency': 'usd', 'uuid': t1.uuid}],
    'notes': [{'uuid': n1.uuid}, {'uuid': n1.uuid}],
    'folders': [{'uuid': 'a', 'name': 'A', 'parent': 'b'}, {'uuid': 'b', 'name': 'B', 'parent': 'a'}, {'uuid': 'c', 'name': 'C', 'parent': 'gone'}, {'uuid': 'd', 'name': 'D', 'parent': None}],
    'files': [{'name': 'x', 'archive_name': 'files/../../../tmp/pwn2.sh'}, {'name': 'y', 'archive_name': 'missing'}, {'name': 'z', 'archive_name': 'files/z.txt', 'folder': 'd'}]}]},
    [('files/../../../tmp/pwn2.sh', b'#!/bin/sh'), ('files/z.txt', b'zz')])
backup.import_backup(g, hostile)
hp = g.find_project_by_uuid('h1')
hag = g.agenda(hp.id)
ok(len(hag) == 1 and hag[0].kind == dbm.EVENT and hag[0].start_time is None, 'hostile agenda sanitised')
ok([(t.amount, t.currency) for t in g.transactions(hp.id)] == [(5, 'USD')], 'hostile amounts and currencies refused, colliding uuid replaced')
ok(len(g.notes(hp.id)) == 2 and len({n.uuid for n in g.notes(hp.id)}) == 2, 'duplicate note uuids get fresh ones')
ok([x.name for x in g.folders(hp.id)] == ['D'], 'folder cycles and orphans dropped')
hf = {x.name: x for x in g.files(hp.id)}
ok(set(hf) == {'x', 'z'} and not Path('/tmp/pwn2.sh').exists() and all(g.stored_path(x).parent.parent == g.files_dir / 'h1' for x in hf.values()) and hf['z'].folder_id == g.folders(hp.id)[0].id, 'archived file names cannot escape the files dir')
proj_dir = g.files_dir / 'h1'
g.delete_project(hp.id)
ok(not proj_dir.exists() and g.agenda(hp.id) == [], 'deleting a project removes its records and stored files')

# day helpers
ok(dates.day_number('2026-12-03', '2026-12-01') == 3 and dates.day_number('2026-11-30', '2026-12-01') is None and dates.day_number(date(2026, 12, 1), None) is None, 'day of the reportage')
ok([dates.parse_time(x) for x in ('9', '9h30', '09:05', '0930', '21.05', ' 7 h ', '')] == ['09:00', '09:30', '09:05', '09:30', '21:05', '07:00', None], 'times typed in many ways')
for bad_time in ('24', '9:7', '12:60', 'midi', '1h2'):
    try:
        dates.parse_time(bad_time); ok(False, f'bad time {bad_time}')
    except ValueError:
        pass
ok(True, 'bad times refused')
ok(dates.week_start() in range(7), 'week start')
dd = dates.default_day
ok(dd('2026-12-01', '2026-12-10', today) == today and dd('2026-12-01', None, today) == today and dd(None, None, today) == today, 'default day: today during the reportage')
ok(dd('2027-01-05', None, today) == date(2027, 1, 5) and dd('2026-01-05', '2026-01-09', today) == date(2026, 1, 5), 'default day: first day before or after it')

# rich text notes (Markdown)
from carnet import richtext as rt
fz = frozenset
blocks = [rt.Block(rt.HEADING, [('Gare routière', fz())]),
          rt.Block(rt.PARAGRAPH, [('Les ', fz()), ('camions', fz({'bold'})), (' partent ', fz()), ('vite', fz({'bold', 'italic'})), (' et ', fz()), ('loin', fz({'underline'})), ('.', fz())]),
          rt.Block(rt.BULLET, [('eau', fz({'highlight'}))]), rt.Block(rt.BULLET, [('[pas une case]', fz())]),
          rt.Block(rt.NUMBER, [('un', fz())]), rt.Block(rt.NUMBER, [('deux', fz({'strike'}))]),
          rt.Block(rt.CHECK, [('fait', fz())], True), rt.Block(rt.CHECK, [('à faire', fz())]),
          rt.Block(rt.QUOTE, [('« On paie »', fz({'italic'}))]), rt.Block(),
          rt.Block(rt.PARAGRAPH, [('- pas une liste * 2 = 3 <b> \\ ~ _x_', fz())]), rt.Block(rt.PARAGRAPH, [('  1. non plus', fz())]),
          rt.Block(rt.PARAGRAPH, [('**', fz({'bold'})), ('x', fz())]),
          rt.Block(rt.PARAGRAPH, [('a', fz({'italic'})), ('b', fz({'bold'})), ('c', fz({'bold', 'italic'})), ('d', fz({'italic'}))])]
md = rt.to_markdown(blocks)
ok(md.split('\n')[:9] == ['## Gare routière', 'Les **camions** partent **_vite_** et <u>loin</u>.', '- ==eau==', '- \\[pas une case]', '1. un', '2. ~~deux~~', '- [x] fait', '- [ ] à faire', '> _« On paie »_'], 'notes written as readable Markdown')
back = rt.parse_markdown(md)
ok([(b.kind, b.runs, b.checked) for b in back] == [(b.kind, rt.merge_runs(b.runs), b.checked) for b in blocks], 'Markdown round trip keeps every style and block')
ok(rt.to_plain(md, rt.MARKDOWN).split('\n')[2:8] == ['• eau', '• [pas une case]', '1. un', '2. deux', '☑ fait', '☐ à faire'], 'plain text of a rich note')
ok(rt.to_plain('a **b**', rt.PLAIN) == 'a **b**' and rt.load('a *b*\n- c', rt.PLAIN)[1].kind == rt.PARAGRAPH, 'older notes stay plain text')
ok(rt.parse_inline('a ** b') == [('a ** b', fz())] and rt.parse_inline('*x*') == [('x', fz({'italic'}))], 'markers without a closer stay text; *italic* is read too')
ok([b.kind for b in rt.parse_markdown('# T\n* a\n+ b\n3) c\n>q\n  - [X] d')] == ['heading', 'bullet', 'bullet', 'number', 'quote', 'check'], 'common Markdown variants are read')
nb = f.save_note(Note(None, rep.id, None, 'Rich', md, body_format=rt.MARKDOWN))
ok([n.body_format for n in f.notes(rep.id) if n.id == nb.id] == ['markdown'] and [n.body_format for n in f.notes(rep.id) if n.id == n1.id] == ['text'], 'note body format stored')
backup.export_backup(f, zip_p2)
h = Database(tmp / 'rich' / 'carnet.db'); backup.import_backup(h, zip_p2)
ok(sorted(n.body_format for n in h.notes(h.find_project_by_uuid(rep.uuid).id)) == ['markdown', 'text', 'text', 'text'], 'body format survives a backup')
print('ALL OK')
