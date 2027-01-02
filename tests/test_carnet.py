import contextlib, io, json, sqlite3, struct, sys, tempfile, time, zipfile
from datetime import date
from pathlib import Path

from carnet import backup, cli, places, search, textutils
from carnet import db as dbm
from carnet.db import Database, Project

# Every temporary file of the tests in one folder, removed at the end
# (even after a failure): /tmp is often in memory.
import atexit, shutil
tempfile.tempdir = tempfile.mkdtemp(prefix='carnet-tests-')
atexit.register(shutil.rmtree, tempfile.tempdir, True)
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
d.save_project(Project(None, 'Futur', '2127-01-01'))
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
# contacts: the free 'Contact' of older versions sorted into phone, email, social
from carnet import contacts as ct
old29 = tmp / 'v29.db'
con = sqlite3.connect(old29)
for script in dbm.MIGRATIONS[:29]:
    con.executescript(script)
con.execute("INSERT INTO people (name, contact, notes, uuid, updated_at) VALUES ('Moussa', '+227 90 12 34 56, moussa@gmail.com, fb.com/moussa.ag', '', 'm29', '2026-01-01T00:00:00.000Z')")
con.execute("INSERT INTO people (name, contact, notes, uuid, updated_at) VALUES ('Ali', 'WhatsApp 0022796000000 ou 96 11 22 33', 'chauffeur', 'a29', '2026-01-01T00:00:00.000Z')")
con.execute("INSERT INTO people (name, contact, notes, uuid, updated_at) VALUES ('Awa', 'à l''hôtel Terminus', '', 'w29', '2026-01-01T00:00:00.000Z')")
con.execute('PRAGMA user_version = 29'); con.commit(); con.close()
m29 = {r['uuid']: r for r in Database(old29).list_people()}
ok((m29['m29']['phone'], m29['m29']['email'], m29['m29']['social'], m29['m29']['contact']) == ('+227 90 12 34 56', 'moussa@gmail.com', 'fb.com/moussa.ag', ''), f"migration: an old contact sorted into phone, email, social ({dict(m29['m29'])})")
ok(m29['a29']['phone'] == '+227 96000000' and m29['a29']['notes'] == 'chauffeur\nContact: WhatsApp, 96 11 22 33', f"migration: what fits no field (a second number, a word) goes to the notes ({m29['a29']['phone']!r}, {m29['a29']['notes']!r})")
ok(m29['w29']['notes'] == "Contact: à l'hôtel Terminus" and not m29['w29']['phone'] and all(r['updated_at'] == '2026-01-01T00:00:00.000Z' for r in m29.values()), 'migration: a contact that is no number nor address kept in the notes; times kept')
ok(ct.split_phone('+227 90 12 34 56') == ('NE', '90 12 34 56') and ct.split_phone('00227 90123456') == ('NE', '90123456') and ct.split_phone('06 12 34 56 78') == (None, '06 12 34 56 78'), 'phone: its calling code found, 00 read as +, a local number kept')
ok(ct.split_phone('+1 876 555 1234')[0] == 'JM' and ct.split_phone('+1 212 555 1234')[0] == 'US' and ct.split_phone('+44 1481 123456')[0] == 'GG' and ct.split_phone('+7 701 123 4567')[0] == 'RU' and ct.split_phone('+7 701 123 4567', 'KZ')[0] == 'KZ', 'phone: shared calling codes told apart by their digits, else the main country, else the one chosen before')
ok(ct.join_phone('NE', ' 90-12 34 56 abc') == '+227 90-12 34 56' and ct.join_phone('JM', '555 1234') == '+1 876 555 1234' and ct.join_phone('JM', '876 555 1234') == '+1 876 555 1234' and ct.join_phone('NE', '') == '' and ct.join_phone('', '90 12') == '90 12', 'phone: stored as +code number, only digits and separators')
ok(all(ct.join_phone(*ct.split_phone(ct.join_phone(c, '555 0100'), c)) == ct.join_phone(c, '555 0100') for c in ct.CALLING_CODES), 'phone: every country\'s number read back the same')
_iso = {e['alpha_2'] for e in json.load(open('/usr/share/iso-codes/json/iso_3166-1.json'))['3166-1']} if Path('/usr/share/iso-codes/json/iso_3166-1.json').is_file() else set(ct.CALLING_CODES)
ok(set(ct.CALLING_CODES) == _iso and all(ct.digits(v) and set(v) <= set('0123456789 ') for v in ct.CALLING_CODES.values()) and all(ct.PRIMARY[k] in ct.CALLING_CODES and ct.digits(ct.CALLING_CODES[ct.PRIMARY[k]]) == k for k in ct.PRIMARY), f'calling codes: one for every country of ISO 3166 ({sorted(_iso ^ set(ct.CALLING_CODES))})')
ok(ct.flag('ne') == '\U0001F1F3\U0001F1EA' and ct.flag('') == '' and ct.country_label('NE').endswith('(+227)') and ct.country_label('NE').startswith(ct.flag('NE')), 'calling codes: shown with flag, country name and code')
ok(ct.split_social('WhatsApp: +227 90, instagram.com/moussa; Twitter: @a\n@b@mastodon.social, @c') == [('whatsapp', '+227 90'), ('instagram', 'instagram.com/moussa'), ('x', '@a'), ('mastodon', '@b@mastodon.social'), ('', '@c')], 'social: each account and its network, from a name or a link')
ok(ct.join_social([('whatsapp', '+227 90'), ('instagram', 'instagram.com/m'), ('signal', ''), ('', '@c'), ('x', 'a, b')]) == 'WhatsApp: +227 90, instagram.com/m, @c, X: a b' and ct.split_social(ct.join_social([('telegram', '@t')])) == [('telegram', '@t')], 'social: stored as one line, read back the same')
from carnet import languages as lg
_spk = lg.spoken_languages()
ok(_spk[:len(lg.INTERPRETED)] == sorted(lg.INTERPRETED, key=lambda c: textutils.fold(lg.language_name(c))) and len(_spk) > 5000 and len(set(_spk)) == len(_spk) and {'taq', 'dje', 'ha', 'bm', 'wo', 'ff'} <= set(_spk), f'languages: those of the interpreter first, then every living language ({len(_spk)})')
ok(all(lg.language_name(c) not in ('', c) for c in ('fr', 'taq', 'ha')) and lg.language_name('zz') == 'zz' and lg.language_name('fr') == lg._world().get('fr', lg.language_name('fr')), 'languages: named (by iso-codes in the language of the interface), by their shortest code')
_vc = ct.vcard('Moussa Ag Ahmed', 'fixeur; Agadez', '+227 90 12 34 56', 'moussa@example.org', 'WhatsApp: +227 96, https://instagram.com/moussa', 'Tamasheq')
ok(_vc.startswith('BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Moussa Ag Ahmed\r\nN:Ahmed;Moussa Ag;;;\r\n') and 'TITLE:fixeur\\; Agadez\r\n' in _vc and 'TEL;TYPE=CELL:+227 90 12 34 56' in _vc and 'EMAIL;TYPE=INTERNET:moussa@example.org' in _vc and 'X-SOCIALPROFILE;TYPE=whatsapp:+227 96' in _vc and 'URL:https://instagram.com/moussa' in _vc and _vc.endswith('END:VCARD\r\n'), 'contact card: name, role, phone, email, accounts')
ok(all(len(l.encode()) <= 75 for l in ct.vcard('É' * 60, phone='+1').split('\r\n')), 'contact card: long lines folded')
ok(ct.is_email('a.b+c@d-e.fr') and not ct.is_email('a@b') and not ct.is_email('moussa'), 'email: an address is checked')
ok(ct.read_contact({'contact': '+227 90 00 00 00 x@y.org'}, 'n') == ({'phone': '+227 90 00 00 00', 'email': 'x@y.org', 'social': ''}, 'n') and ct.read_contact({'phone': '+33 6', 'email': 5, 'contact': 'ignored'}, '') == ({'phone': '+33 6', 'email': '', 'social': ''}, ''), 'contacts: read from an older version (contact) or a newer one (three fields)')

# covers
cov = d.new_cover_path('.jpg'); cov.write_bytes(b'\xff\xd8fake')
a.cover_path = str(cov); d.save_project(a)
outside = tmp / 'precious.jpg'; outside.write_bytes(b'x')
d.remove_cover(outside)
ok(outside.exists(), 'remove_cover never touches files outside covers dir')
ok(d.new_cover_path().parent == d.covers_dir, 'new cover path is inside covers dir')

# export
amal = d.add_person('Amal', 'fixeur', 'n', phone='+972 50 123 4567')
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
code, out, err = run('show', 'zzz', '--db', dbpath)       # never the start of a uuid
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
ok(textutils.merge_edit(['nuit', 'or'], ['nuit', 'or'], ['or', 'mine']) == ['or', 'mine'], 'a list edited in a form: as typed when nothing changed meanwhile')
ok(textutils.merge_edit(['nuit', 'or', 'Rafale'], ['nuit', 'or'], ['or', 'mine']) == ['or', 'Rafale', 'mine'], 'a list edited in a form: what was added meanwhile stays')
ok(textutils.merge_edit(['or'], ['nuit', 'or'], ['nuit', 'or', 'mine']) == ['or', 'mine'], 'a list edited in a form: what was removed meanwhile stays removed')
ok(textutils.merge_edit([1, 3], [1], [1, 2], key=lambda x: x) == [1, 3, 2], 'a list edited in a form: people by their ids')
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
ok(budget.category_label(dbm.EXPENSE, 'fixer') == 'Fixer & translation' and budget.category_label(dbm.INCOME, 'zzz') == 'zzz', 'category labels')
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

# phase 3: media ----------------------------------------------------------
from datetime import datetime
from carnet import media as med
from carnet.db import Media
ok([med.kind_of(n) for n in ('A.NEF', 'b.jpg', 'c.MOV', 'd.wav', 'e.xmp', 'f.CR3')] == ['photo', 'photo', 'video', 'audio', None, 'photo'], 'media kinds by extension')
ok(med.source_key('DSC_0001.NEF', 12) == med.source_key('dsc_0001.nef', 12) != med.source_key('DSC_0001.NEF', 13), 'source key: name (any case) and size')
vals = {'captured': datetime(2026, 12, 2, 14, 5, 9), 'name': 'DSC_0042', 'ext': '.NEF', 'camera': 'NIKON Z 6/II', 'reportage_day': 5, 'project': 'Sahel', 'counter': 7}
ok(med.render('rush/{date}/{name}{ext}', vals) == 'rush/2026-12-02/DSC_0042.NEF', 'template: rush/date/file')
ok(med.render('{date:%Y/%m}/{camera}_{counter}{ext}', vals) == '2026/12/NIKON Z 6-II_0007.NEF', 'date formats make folders, values never do')
ok(med.render('J{reportage_day}/{time}_{name}{ext}', vals) == 'J05/14-05-09_DSC_0042.NEF', 'day of the reportage and time')
ok(med.render('{project}/.{name}{ext}', {**vals, 'project': '..'}) == 'DSC_0042.NEF', 'values cannot climb out of the media folder or hide files')
for bad in ('', '/abs/{name}', '../{name}', '{nope}{name}', '{name', 'photos/fixed.jpg', '{name}{ext!r}', '{counter:zz}'):
    try:
        med.check_template(bad); ok(False, f'bad template accepted: {bad!r}')
    except med.TemplateError:
        pass
ok(True, 'bad templates refused')
for kind in ('photo', 'video', 'audio'):
    med.check_template(med.default_template(kind))
ok(True, 'default templates are valid')
mroot = Path(tempfile.mkdtemp())
(mroot / 'a').mkdir(); (mroot / 'a' / 'x.jpg').write_bytes(b'1')
ok(med.unique_path(mroot, 'a/x.jpg', set()) == 'a/x_2.jpg' and med.unique_path(mroot, 'a/y.jpg', {'a/y.jpg'}) == 'a/y_2.jpg' and med.unique_path(mroot, 'a/z', set()) == 'a/z', 'unique paths')

# verified copies never write to the source
card = Path(tempfile.mkdtemp()) / 'card'
(card / 'DCIM' / '100NZ_6').mkdir(parents=True)
(card / '.Trashes').mkdir()
(card / '.Trashes' / 'old.jpg').write_bytes(b'x')
src_photo = card / 'DCIM' / '100NZ_6' / 'DSC_0001.JPG'
def jpeg_exif(date_text, model, gps=None):
    """A tiny JPEG whose EXIF block holds a model, a date and a position."""
    entries0 = [(0x010F, 2, b'NIKON CORPORATION\0'), (0x0110, 2, model + b'\0'), (0x8769, 4, None)]
    if gps:
        entries0.append((0x8825, 4, None))
    # layout: header(8) IFD0, then exif IFD, gps IFD, then data
    def ifd_size(n): return 2 + 12 * n + 4
    off_ifd0 = 8
    off_exif = off_ifd0 + ifd_size(len(entries0))
    exif_entries = [(0x9003, 2, date_text + b'\0'), (0xA434, 2, b'NIKKOR Z 24-70mm f/4 S\0')]
    off_gps = off_exif + ifd_size(len(exif_entries))
    gps_entries = []
    if gps:
        lat, lon = gps
        def rat(v):
            d = int(v); m = int((v - d) * 60); sec = round(((v - d) * 60 - m) * 60 * 100)
            return struct.pack('>6I', d, 1, m, 1, sec, 100)
        gps_entries = [(1, 2, b'N\0'), (2, 5, rat(lat)), (3, 2, b'E\0'), (4, 5, rat(lon))]
    data_at = off_gps + (ifd_size(len(gps_entries)) if gps else 0)
    blob = b''
    def build(entries, special):
        nonlocal blob, data_at
        out = struct.pack('>H', len(entries))
        for tag, kind, value in entries:
            if tag in special:
                out += struct.pack('>HHII', tag, 4, 1, special[tag])
                continue
            count = len(value) if kind == 2 else (len(value) // 8 if kind == 5 else 1)
            if len(value) <= 4:
                out += struct.pack('>HHI', tag, kind, count) + value.ljust(4, b'\0')
            else:
                out += struct.pack('>HHII', tag, kind, count, data_at + len(blob))
                blob += value
        return out + b'\0\0\0\0'
    tiff = b'MM\x00*' + struct.pack('>I', off_ifd0)
    tiff += build(entries0, {0x8769: off_exif, 0x8825: off_gps})
    tiff += build(exif_entries, {})
    if gps:
        tiff += build(gps_entries, {})
    tiff += blob
    app1 = b'Exif\0\0' + tiff
    sof = b'\xff\xc0' + struct.pack('>HBHHB', 11, 8, 3000, 4500, 1) + b'\x01\x11\x00'
    return b'\xff\xd8' + b'\xff\xe1' + struct.pack('>H', len(app1) + 2) + app1 + sof + b'\xff\xda\x00\x02' + bytes(500) + b'\xff\xd9'
src_photo.write_bytes(jpeg_exif(b'2026:12:02 09:15:00', b'NIKON Z 6', (13.512, 2.112)))
meta = exif.read_metadata(src_photo)
ok(meta['captured_at'] == '2026-12-02T09:15:00' and meta['camera'] == 'NIKON Z 6' and meta['lens'] == 'NIKKOR Z 24-70mm f/4 S', 'EXIF date, camera and lens')
ok((meta['width'], meta['height']) == (4500, 3000) and abs(meta['latitude'] - 13.512) < 1e-3 and abs(meta['longitude'] - 2.112) < 1e-3, 'EXIF size and GPS position')
ok(exif.read_metadata(tmpd / 'text.txt')['captured_at'] == '' and exif.read_metadata(tmpd / 'bad.jpg')['camera'] == '', 'no or broken EXIF: empty values')
# a TIFF based RAW holding a big and a small JPEG preview
big_jpeg = b'\xff\xd8' + b'B' * 5000 + b'\xff\xd9'
small_jpeg = b'\xff\xd8' + b's' * 100 + b'\xff\xd9'
raw = bytearray(b'II*\x00' + struct.pack('<I', 8))
ifd0 = struct.pack('<H', 2) + struct.pack('<HHII', 0x0201, 4, 1, 0) + struct.pack('<HHII', 0x014A, 4, 1, 0) + struct.pack('<I', 0)
raw += ifd0
sub_at = len(raw)
raw += struct.pack('<H', 2) + struct.pack('<HHII', 0x0201, 4, 1, 0) + struct.pack('<HHII', 0x0202, 4, 1, len(big_jpeg)) + struct.pack('<I', 0)
small_at = len(raw); raw += small_jpeg
big_at = len(raw); raw += big_jpeg
struct.pack_into('<I', raw, 8 + 2 + 8, small_at)            # IFD0 JPEG offset (no length: ignored)
struct.pack_into('<I', raw, 8 + 2 + 12 + 8, sub_at)         # SubIFDs
struct.pack_into('<I', raw, sub_at + 2 + 8, big_at)
(card / 'DCIM' / '100NZ_6' / 'DSC_0002.NEF').write_bytes(bytes(raw))
ok(exif.raw_preview(card / 'DCIM' / '100NZ_6' / 'DSC_0002.NEF') == big_jpeg and exif.raw_preview(src_photo) is None, 'largest JPEG preview of a RAW file')
# an IFD further than the first megabyte is read too
far = bytearray(b'II*\x00' + struct.pack('<I', 8))
far += struct.pack('<H', 1) + struct.pack('<HHII', 0x014A, 4, 1, 0) + struct.pack('<I', 0)
far += bytes(1_500_000)
far_sub = len(far)
far += struct.pack('<H', 2) + struct.pack('<HHII', 0x0201, 4, 1, 0) + struct.pack('<HHII', 0x0202, 4, 1, len(big_jpeg)) + struct.pack('<I', 0)
far_jpeg = len(far); far += big_jpeg
struct.pack_into('<I', far, 8 + 2 + 8, far_sub); struct.pack_into('<I', far, far_sub + 2 + 8, far_jpeg)
(tmpd / 'far.NEF').write_bytes(bytes(far))
ok(exif.raw_preview(tmpd / 'far.NEF') == big_jpeg, 'RAW preview: an IFD past the first megabyte is found')
# Fujifilm RAF: the header says where its JPEG is, with the camera's EXIF
raf_jpeg = jpeg_exif(b'2026:12:03 07:40:00', b'X-T4', (13.5, 2.1))
raf = bytearray(b'FUJIFILMCCD-RAW 0201FF383501X-T4'.ljust(84, b'\0'))
raf += struct.pack('>II', 148, len(raf_jpeg)); raf = raf.ljust(148, b'\0') + raf_jpeg + bytes(1000)
(tmpd / 'DSCF0001.RAF').write_bytes(bytes(raf))
_rm = exif.read_metadata(tmpd / 'DSCF0001.RAF')
ok(exif.raw_preview(tmpd / 'DSCF0001.RAF') == raf_jpeg and _rm['captured_at'] == '2026-12-03T07:40:00' and _rm['camera'].endswith('X-T4'), f'RAF: preview, date and camera read without a library ({_rm})')
(card / 'DCIM' / '100NZ_6' / 'DSC_0003.MOV').write_bytes(b'\0' * 3000)
(card / 'DCIM' / '100NZ_6' / 'DSC_0003.XMP').write_bytes(b'<x/>')
before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in card.rglob('*') if p.is_file()}
found_files = med.scan(card)
ok(sorted(f.name for f in found_files) == ['DSC_0001.JPG', 'DSC_0002.NEF', 'DSC_0003.MOV'], 'scan: media only, hidden folders skipped')
ok([f.captured_at for f in found_files if f.name == 'DSC_0001.JPG'] == ['2026-12-02T09:15:00'], 'scan dates photos from EXIF')
dest_root = Path(tempfile.mkdtemp()) / 'Sahel'
target = dest_root / 'Photos' / 'x.jpg'
seen = []
sum1 = med.copy_verified(src_photo, target, seen.append)
ok(target.read_bytes() == src_photo.read_bytes() and sum1 == med.checksum(src_photo) and sum(seen) == 2 * src_photo.stat().st_size, 'verified copy: same content, each byte read twice')
ok(target.stat().st_mtime_ns == src_photo.stat().st_mtime_ns and not list(target.parent.glob('.*.part')), 'copy keeps the date, no leftover part file')
try:
    med.copy_verified(src_photo, target); ok(False, 'existing target')
except FileExistsError:
    ok(not list(target.parent.glob('.*.part')), 'never overwrites a file, cleans up')
real_checksum = med.checksum
med.checksum = lambda *a, **k: 'blake2b:bad'
try:
    med.copy_verified(src_photo, dest_root / 'bad.jpg'); ok(False, 'verify')
except med.VerifyError:
    ok(not (dest_root / 'bad.jpg').exists() and not list(dest_root.glob('.*.part')), 'a copy that differs is refused and removed')
med.checksum = real_checksum
try:
    med.copy_verified(src_photo, dest_root / 'c.jpg', cancelled=lambda: True); ok(False, 'cancel')
except med.Cancelled:
    ok(not (dest_root / 'c.jpg').exists(), 'cancelled copy leaves nothing')
after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in card.rglob('*') if p.is_file()}
ok(before == after, 'nothing on the card was modified')

# media in the database
mdb = Database(tmp / 'media' / 'carnet.db')
mp = mdb.save_project(Project(None, 'Sahel', '2026-11-28', '2026-12-08'))
amadou = mdb.save_person(None, 'Amadou')
mdb.add_to_project(mp.id, amadou, 'orpailleur')
m1 = Media(None, mp.id, 'photo', 'Photos/2026-12-02/DSC_0001.JPG', 'DSC_0001.JPG', 100, med.source_key('DSC_0001.JPG', 100), 'blake2b:aa', '2026-12-02T09:15:00', camera='NIKON Z 6', tags=['mine', 'Mine', 'or'], people=[amadou, amadou])
m2 = Media(None, mp.id, 'video', 'Videos/2026-12-01/DSC_0003.MOV', 'DSC_0003.MOV', 3000, med.source_key('DSC_0003.MOV', 3000), 'blake2b:bb', '2026-12-01T18:00:00', duration=65.2)
mdb.save_media([m1, m2])
got = mdb.media(mp.id)
ok([g.original_name for g in got] == ['DSC_0003.MOV', 'DSC_0001.JPG'] and got[1].tags == ['mine', 'or'] and got[1].people == [amadou], 'media by date, tags and people deduplicated')
ok(got[1].day == '2026-12-02' and set(mdb.imported_sources()) == {m1.source_key, m2.source_key}, 'day and imported sources')
ok(mdb.person_media_counts(mp.id) == {amadou: 1} and mdb.media_tag_names(mp.id) == ['mine', 'or'], 'counts and tag names')
stamp = mdb.get_project(mp.id).updated_at
mdb.set_media_root(mp.uuid, '/mnt/nas/Sahel')
ok(mdb.media_root(mp.uuid) == '/mnt/nas/Sahel' and mdb.get_project(mp.id).updated_at == stamp, 'media folder: a setting of the machine, the project is untouched')
mdb.set_media_paths({m2.uuid: '/elsewhere/DSC_0003.MOV'})
paths = mdb.media_paths(got)
ok(mdb.locate(got[1], '/mnt/nas/Sahel', paths) == Path('/mnt/nas/Sahel/Photos/2026-12-02/DSC_0001.JPG') and mdb.locate(got[0], '/mnt/nas/Sahel', paths) == Path('/elsewhere/DSC_0003.MOV') and mdb.locate(got[1], '') is None, 'where a media is on this machine')
mdb.remove_from_project(mp.id, amadou)
ok(mdb.media(mp.id)[1].people == [] and mdb.project_people(mp.id) == [], 'removing a person from a project unlinks its media')
mdb.add_to_project(mp.id, amadou, 'orpailleur'); m1.people = [amadou]; mdb.save_media(m1)
mdb.set_media_templates(mp.id, 'rush/{date}/{name}{ext}', '', '')
ok(mdb.get_project(mp.id).photo_template == 'rush/{date}/{name}{ext}', 'naming templates saved with the project')

# the media folder is never exported; media metadata are
zip_m = tmp / 'media.zip'
backup.export_backup(mdb, zip_m)
zm = json.loads(zipfile.ZipFile(zip_m).read('carnet.json'))
pm = zm['projects'][0]
ok('root_dir' not in pm and '/mnt/nas' not in json.dumps(zm) and pm['photo_template'] == 'rush/{date}/{name}{ext}', 'no machine path in the backup')
ok(len(pm['media']) == 2 and pm['media'][1]['people'] == [mdb.list_people()[0]['uuid']] and not any(n.endswith('.JPG') for n in zipfile.ZipFile(zip_m).namelist()), 'media described, their files not included')
other = Database(tmp / 'media2' / 'carnet.db')
backup.import_backup(other, zip_m)
op = other.find_project_by_uuid(mp.uuid)
om = other.media(op.id)
ok([(o.uuid, o.rel_path, o.tags, o.duration) for o in om] == [(o.uuid, o.rel_path, o.tags, o.duration) for o in mdb.media(mp.id)] and other.media_root(op.uuid) == '', 'media restored on another machine, without a media folder')
ok([other.list_people()[0]['name']] == ['Amadou'] and om[1].people == [other.list_people()[0]['id']] and op.photo_template == 'rush/{date}/{name}{ext}', 'people links and templates restored')
backup.import_backup(other, zip_p2)   # a v3 archive of another project: media untouched
ok(len(other.media(op.id)) == 2, 'older archives keep the media')
hostile_m = archive('hostile_media.zip', {'format': 'carnet-backup', 'version': 4, 'projects': [{'uuid': 'hm', 'title': 'HM', 'updated_at': 'x', 'root_dir': '/etc',
    'media': [{'kind': 'photo', 'rel_path': '../../etc/passwd'}, {'kind': 'photo', 'rel_path': '/etc/passwd'}, {'kind': 'exe', 'rel_path': 'a'},
              {'kind': 'photo', 'rel_path': 'ok.jpg', 'size': 'big', 'rating': 99, 'latitude': 'x', 'longitude': 2, 'captured_at': 'never', 'people': ['ghost']}]}]})
backup.import_backup(other, hostile_m)
hm = other.media(other.find_project_by_uuid('hm').id)
ok([(h.rel_path, h.size, h.rating, h.latitude, h.captured_at, h.people) for h in hm] == [('ok.jpg', 0, 5, None, '', [])] and other.media_root('hm') == '/etc', 'hostile media entries sanitised (an old root_dir only fills an empty media folder)')

# migration of the old root_dir into this machine's media folder
old4 = tmp / 'v4.db'
con = sqlite3.connect(old4)
for script in dbm.MIGRATIONS[:4]:
    con.executescript(script)
con.execute("INSERT INTO projects (title, naming_template, root_dir, uuid, updated_at) VALUES ('old', 'x', '/media/disk/old', 'olduuid', 'z')")
con.execute('PRAGMA user_version = 4'); con.commit(); con.close()
ok(Database(old4).media_root('olduuid') == '/media/disk/old', 'migration: the old root_dir becomes the media folder of this machine')

# finding media again (another disk, a NAS)
nas = Path(tempfile.mkdtemp())
(nas / 'Photos' / '2026-12-02').mkdir(parents=True)
(nas / 'Photos' / '2026-12-02' / 'DSC_0001.JPG').write_bytes(b'p' * 100)
(nas / 'tri').mkdir()
(nas / 'tri' / 'DSC_0003.MOV').write_bytes(b'v' * 3000)
in_place, found = med.find_media(mdb.media(mp.id), nas)
ok(in_place == 1 and found == {m2.uuid: nas / 'tri' / 'DSC_0003.MOV'}, 'media found in place, or by name and size elsewhere')
(nas / 'tri2').mkdir()
(nas / 'tri2' / 'DSC_0003.MOV').write_bytes(b'w' * 3000)
m2.checksum = med.checksum(nas / 'tri2' / 'DSC_0003.MOV')
in_place, found = med.find_media([m2], nas)
ok(found == {m2.uuid: nas / 'tri2' / 'DSC_0003.MOV'}, 'same name and size twice: the checksum decides')

# a whole import, as the interface runs it
import gi
gi.require_version('Gtk', '4.0')
from gi.repository import GLib
from carnet import importer, thumbnails
job_root = Path(tempfile.mkdtemp()) / 'Sahel'
thumbs = Path(tempfile.mkdtemp())
saved, results, progress = [], [], []
loop = GLib.MainLoop()
templates = {'photo': 'Photos/{date}/{name}{ext}', 'video': 'rush/{date}/{name}{ext}', 'audio': 'Sons/{date}/{name}{ext}'}
def finished(result):
    results.append(result); loop.quit()
job_root.mkdir(parents=True, exist_ok=True)       # made by the dialog
job = importer.ImportJob(found_files, job_root, templates, mp, thumbs, {}, progress.append, saved.append, finished)
job.start(); GLib.timeout_add_seconds(60, loop.quit); loop.run()
res = results[0]
ok(res.imported == 3 and not res.errors and not res.cancelled, f'import: every file copied and checked ({res})')
ok(sorted(m.rel_path for m in saved) == sorted(['Photos/2026-12-02/DSC_0001.JPG', f'Photos/{found_files[1].day}/DSC_0002.NEF', f'rush/{found_files[2].day}/DSC_0003.MOV']), 'files placed by the templates')
ok(all((job_root / m.rel_path).read_bytes() == f.path.read_bytes() and m.checksum == med.checksum(f.path) for m in saved for f in found_files if f.name == m.original_name), 'copies identical to the card')
ok([m.camera for m in saved if m.original_name == 'DSC_0001.JPG'] == ['NIKON Z 6'] and progress[-1].done_files == 3 and progress[-1].fraction == 1.0, 'metadata kept, progress complete')
ok(all(thumbnails.thumbnail_file(thumbs, m.uuid) is None for m in saved), 'undecodable files: no thumbnail, no crash')
gi.require_version('Gdk', '4.0')
from gi.repository import Gdk
png = Path(tempfile.mkdtemp()) / 'real.png'
Gdk.MemoryTexture.new(800, 600, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(bytes(range(256)) * (800 * 600 * 3 // 256)), 800 * 3).save_to_png(str(png))
made = thumbnails.make_thumbnail(png, 'photo', thumbs, 'real')
ok(made is not None and made == thumbnails.thumbnail_file(thumbs, 'real') and Gdk.Texture.new_from_filename(str(made)).get_width() == thumbnails.THUMB_SIDE, 'thumbnail of a real image, downscaled')
ok(before == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in card.rglob('*') if p.is_file()}, 'the card is untouched after an import')
results.clear(); saved.clear()
job = importer.ImportJob(found_files[:1], job_root, templates, mp, thumbs, {}, lambda p: None, saved.append, finished)
job.start(); loop = GLib.MainLoop(); GLib.timeout_add_seconds(60, loop.quit); loop.run()
ok(results[0].already_there == 1 and saved[0].rel_path == 'Photos/2026-12-02/DSC_0001.JPG' and not (job_root / 'Photos/2026-12-02/DSC_0001_2.JPG').exists(), 'a file already at its place is recognised, not copied twice')

# an import into a folder per kind (a photo library, a video folder)
lib_ = Path(tempfile.mkdtemp()) / 'Photothèque'; vid_ = Path(tempfile.mkdtemp()) / 'Projets vidéo'; lib_.mkdir(); vid_.mkdir()
results.clear(); saved.clear()
job = importer.ImportJob(found_files, {'photo': lib_, 'video': vid_, 'audio': vid_}, {'photo': '{date}/{name}{ext}', 'video': '{project}/rush/{name}{ext}', 'audio': '{project}/audio/{name}{ext}'}, mp, thumbs, {}, lambda p: None, saved.append, finished)
job.start(); loop = GLib.MainLoop(); GLib.timeout_add_seconds(60, loop.quit); loop.run()
ok(results[0].imported == 3 and (lib_ / '2026-12-02' / 'DSC_0001.JPG').is_file() and any(p.name == 'DSC_0003.MOV' and p.parent.name == 'rush' for p in vid_.rglob('*')), 'import: photos into the library by day, videos into the project folder of the video folder')

# dates come from the files, never from the day of the import
os.environ['TZ'] = 'Europe/Paris'; time.tzset()
rec = Path(tempfile.mkdtemp()) / 'H6'
(rec / 'STEREO' / 'FOLDER01').mkdir(parents=True)
def bwf(day, clock, recorder):
    bext = bytearray(602)
    bext[256:256 + len(recorder)] = recorder
    bext[320:330] = day; bext[330:338] = clock
    fmt = struct.pack('<HHIIHH', 1, 2, 48000, 192000, 4, 16)
    body = b'WAVE' + b'fmt ' + struct.pack('<I', len(fmt)) + fmt + b'bext' + struct.pack('<I', len(bext)) + bytes(bext) + b'data' + struct.pack('<I', 8) + bytes(8)
    return b'RIFF' + struct.pack('<I', len(body)) + body
wav = rec / 'STEREO' / 'FOLDER01' / 'ZOOM0001.WAV'
wav.write_bytes(bwf(b'2026-11-30', b'07:12:00', b'ZOOM H6'))
plain = rec / 'STEREO' / 'FOLDER01' / 'ZOOM0002.WAV'
plain.write_bytes(bwf(b'', b'', b''))
yesterday = time.mktime((2026, 12, 1, 18, 30, 0, 0, 0, -1))
os.utime(plain, (yesterday, yesterday))
ok(med.wav_info(wav) == {'captured_at': '2026-11-30T07:12:00', 'camera': 'ZOOM H6'} and med.wav_info(plain)['captured_at'] == '' and med.wav_info(src_photo)['captured_at'] == '', 'recording time and recorder of a broadcast WAV')
ok(med.looks_like_card(rec) and med.looks_like_card(card) and not med.looks_like_card(Path(tempfile.mkdtemp())), 'cards: cameras (DCIM) and sound recorders')
# an external disk is no memory card, nor is the disk of the media library
import types
from gi.repository import Gio
class _Drive5:
    def __init__(self, removable, media, device): self.r, self.m, self.d = removable, media, device
    def is_removable(self): return self.r
    def is_media_removable(self): return self.m
    def get_identifier(self, _kind): return self.d
class _Mount5:
    def __init__(self, path, drive, eject=False): self.p, self.d, self.e = path, drive, eject
    def get_root(self): return Gio.File.new_for_path(str(self.p))
    def get_drive(self): return self.d
    def can_eject(self): return self.e
_vol5 = Path(tempfile.mkdtemp())
_ssd5 = _Mount5(_vol5, _Drive5(True, False, '/dev/sda')); _sd5 = _Mount5(_vol5, _Drive5(True, True, '/dev/sdb'), True)
_slot5 = _Mount5(_vol5, _Drive5(True, False, '/dev/mmcblk0')); _cam5 = _Mount5(_vol5, None, True)
ok(not importer.is_card(_ssd5) and all(importer.is_card(m) for m in (_sd5, _slot5, _cam5))
   and not importer.is_card(_sd5, [_vol5 / 'Pool']) and importer.is_card(_sd5, [_vol5.parent / (_vol5.name + '-other')]),
   'cards: an external SSD or hard disk is not one, nor the disk of the media library')
for _m5, _n5 in ((_ssd5, 'ssd'), (_sd5, 'card')):
    _m5.get_name = lambda n=_n5: n; _m5.is_shadowed = lambda: False
_sd5.p = Path(tempfile.mkdtemp())
_gio5 = importer.Gio
importer.Gio = types.SimpleNamespace(VOLUME_IDENTIFIER_KIND_UNIX_DEVICE='unix-device', VolumeMonitor=types.SimpleNamespace(
    get=lambda: types.SimpleNamespace(get_mounts=lambda: [_ssd5, _sd5])))
try:
    _all5 = importer.removable_sources(); _kept5 = importer.removable_sources([_vol5 / 'Pool'])
finally:
    importer.Gio = _gio5
ok([s[0] for s in _all5] == ['card', 'ssd'] and [s[0] for s in _kept5] == ['card'],
   'import: the cards first, then the disks, never the disk of the media library')
# a server mounted by GVfs that stopped answering: reading it would never
# return, and Carnet would start without ever showing its window
_srv5 = _Mount5(Path(tempfile.mkdtemp()), None); _srv5.get_name = lambda: 'server'; _srv5.is_shadowed = lambda: False
_read5, _holds5 = [], importer._holds_library
importer._holds_library = lambda root, library: _read5.append(root) or _holds5(root, library)
importer.Gio = types.SimpleNamespace(VOLUME_IDENTIFIER_KIND_UNIX_DEVICE='unix-device', VolumeMonitor=types.SimpleNamespace(
    get=lambda: types.SimpleNamespace(get_mounts=lambda: [_srv5, _sd5])))
try:
    _found5 = [s[0] for s in importer.removable_sources([_vol5 / 'Pool'])]; _iscard5 = importer.is_card(_srv5, [_vol5 / 'Pool'])
finally:
    importer.Gio, importer._holds_library = _gio5, _holds5
ok(_found5 == ['card'] and not _iscard5 and _read5 and str(_srv5.p) not in _read5,
   'import: a server mounted in Files is never read when looking for cards')
# a phone or a camera plugged in by its cable: GVfs says of it neither a
# drive nor that it can be ejected
from carnet import phones
class _Root5:
    def __init__(self, path, scheme): self.p, self.s = path, scheme
    def get_path(self): return str(self.p)
    def get_uri_scheme(self): return self.s
class _Phone5(_Mount5):
    def __init__(self, path, scheme, name): super().__init__(path, None); self.s, self.n = scheme, name
    def get_root(self): return _Root5(self.p, self.s)
    def get_name(self): return self.n
    def is_shadowed(self): return False
    def can_unmount(self): return True
_ph5 = Path(tempfile.mkdtemp()); _phone5 = _Phone5(_ph5, 'mtp', 'Galaxy')
importer.Gio = types.SimpleNamespace(VOLUME_IDENTIFIER_KIND_UNIX_DEVICE='unix-device', VolumeMonitor=types.SimpleNamespace(
    get=lambda: types.SimpleNamespace(get_mounts=lambda: [_ssd5, _phone5, _Phone5(_ph5, 'sftp', 'server')])))
try:
    _found5 = importer.removable_sources()
finally:
    importer.Gio = _gio5
ok(_found5 == [('Galaxy', _ph5, True), ('ssd', _vol5, False)] and importer.is_card(_phone5), f'import: a phone is offered as a card is, not a server ({_found5})')
_names5 = [phones.name_of(types.SimpleNamespace(get_name=lambda n=n: n)) for n in ('samsung SM-S911B', 'iPhone', 'Galaxy S24', 'samsung', '')]
ok(_names5 == ['Samsung SM-S911B', 'iPhone', 'Galaxy S24', 'Samsung', ''], f'phone: its name with a capital, unless it has one of its own ({_names5})')
importer.Gio = types.SimpleNamespace(VOLUME_IDENTIFIER_KIND_UNIX_DEVICE='unix-device', VolumeMonitor=types.SimpleNamespace(
    get=lambda: types.SimpleNamespace(get_mounts=lambda: [_ssd5, _Phone5(_ph5, 'mtp', 'samsung SM-S911B')])))
try:
    _found5 = [name for name, _folder, _card in importer.removable_sources()]
finally:
    importer.Gio = _gio5
ok(_found5 == ['Samsung SM-S911B', 'ssd'], f'import: a phone has its capital, a disk its exact name ({_found5})')
try:
    phones.scan(_ph5, True); ok(False, 'locked phone')
except phones.Locked:
    ok(True, 'phone: locked, it shows nothing, and is told from an empty one')
for _p5 in ('DCIM/Camera/20261227_143210.jpg', 'DCIM/Camera/20261227_150000.mp4', 'DCIM/Camera/notes.txt', 'DCIM/.thumbnails/1.jpg', 'DCIM/Screenshots/Screenshot_1.jpg',
            'Recordings/Voice Recorder/Voice 001.m4a', 'Recordings/Call/Ana.m4a', 'Android/media/WhatsApp/IMG-20261227-WA0001.jpg', 'Music/song.mp3'):
    (_ph5 / 'Internal storage' / _p5).parent.mkdir(parents=True, exist_ok=True); (_ph5 / 'Internal storage' / _p5).write_bytes(b'x')
    os.utime(_ph5 / 'Internal storage' / _p5, (time.mktime((2026, 12, 26, 9, 0, 0, 0, 0, -1)),) * 2)
(_ph5 / 'SD card' / 'DCIM').mkdir(parents=True); shutil.copy(src_photo, _ph5 / 'SD card' / 'DCIM' / 'IMG_0009.jpg')
os.utime(_ph5 / 'SD card' / 'DCIM' / 'IMG_0009.jpg', (time.mktime((2026, 12, 20, 9, 0, 0, 0, 0, -1)),) * 2)
_list5 = phones.scan(_ph5, True)
ok([(f.name, f.captured_at) for f in _list5] == [('IMG_0009.jpg', '2026-12-20T09:00:00'), ('Voice 001.m4a', '2026-12-26T09:00:00'), ('20261227_143210.jpg', '2026-12-27T14:32:10'), ('20261227_150000.mp4', '2026-12-27T15:00:00')]
   and all(f.unread for f in _list5), f'phone: its camera and its recordings only, dated without opening a file ({[(f.name, f.captured_at) for f in _list5]})')
ok([f.name for f in phones.scan(_ph5 / 'Internal storage' / 'DCIM' / 'Screenshots', False)] == ['Screenshot_1.jpg'], 'phone: everything of a folder chosen in it')
ok((phones.named_time('IMG_20261227_143210.jpg'), phones.named_time('PXL_20261227_143210123.jpg'), phones.named_time('20261327_143210.jpg')) == ('2026-12-27T14:32:10', '', ''), 'phone: the time in the names, unless it is in UTC')
results.clear(); saved.clear()
job = importer.ImportJob([f for f in _list5 if f.kind == 'photo'], Path(tempfile.mkdtemp()), {'photo': '{date}/{name}{ext}', 'video': '{name}{ext}', 'audio': '{name}{ext}'}, mp, thumbs, {}, lambda p: None, saved.append, finished)
job.start(); loop = GLib.MainLoop(); GLib.timeout_add_seconds(60, loop.quit); loop.run()
ok([(m.rel_path, m.captured_at) for m in saved] == [('2026-12-02/IMG_0009.jpg', '2026-12-02T09:15:00'), ('2026-12-27/20261227_143210.jpg', '2026-12-27T14:32:10')] and not results[0].errors,
   f'phone: what is imported is read then, and dated by its EXIF ({[(m.rel_path, m.captured_at) for m in saved]}, {results[0].errors})')
ok(med.kind_of('GOPR0042.GPR') == 'photo' and med.is_raw('GOPR0042.GPR') and exif.is_raw_name('GOPR0042.GPR') and med.kind_of('GX010042.LRV') is None, 'GoPro: its RAW photos are taken, not its low resolution copies')
end = datetime(2026, 11, 30, 7, 11, 0)
ok(med.recording_time('2026-11-30T06:10:00+00:00', end, 60) == '2026-11-30T07:10:00', 'video date in UTC: shown in local time')
ok(med.recording_time('2026-11-30T07:10:00+00:00', end, 60) == '2026-11-30T07:10:00', 'camera wrote its local time as UTC: the card date decides')
ok(med.recording_time('2026-11-30T07:10:00', end, 60) == '2026-11-30T07:10:00' and med.recording_time('1904-01-01T00:00:00+00:00', end, 60) == '' and med.recording_time('junk', end, 0) == '', 'dates without zone, unset clocks, junk')
ok(med.recording_time('2026-11-30T12:10:00+00:00', end, 60) == '2026-11-30T07:10:00', 'camera on New York time, computer on Paris time: the camera clock wins, like the photos')
ok(med.recording_time('2026-11-30T05:40:00+00:00', datetime(2026, 11, 30, 11, 11, 0), 60) == '2026-11-30T11:10:00', 'half-hour time zones (India)')
ok(med.recording_time('2026-11-30T07:11:00+00:00', end, 520) == '2026-11-30T07:11:00' and med.recording_time('2026-11-30T06:11:01+00:00', end, 520) == '2026-11-30T07:11:01', 'a long take whose file has the date of its start: not a quarter of an hour early')
ok(med.recording_time('2026-11-30T06:10:00+00:00', datetime(1980, 1, 1), 60) == '2026-11-30T07:10:00', 'card date unusable: this computer time zone')
clip = rec / 'CLIP0001.MOV'; clip.write_bytes(b'\0' * 100)
os.utime(clip, (time.mktime((2026, 11, 30, 7, 11, 0, 0, 0, -1)),) * 2)
infos = {'CLIP0001.MOV': {'duration': 60, 'width': 1920, 'height': 1080, 'recorded': '2026-11-30T06:10:00+00:00'}}
got = {f.name: (f.captured_at, f.meta.get('camera', ''), f.meta.get('duration', 0)) for f in med.scan(rec, read_info=lambda p: infos.get(p.name, {'duration': 3.5}))}
ok(got == {'ZOOM0001.WAV': ('2026-11-30T07:12:00', 'ZOOM H6', 3.5), 'ZOOM0002.WAV': ('2026-12-01T18:30:00', '', 3.5), 'CLIP0001.MOV': ('2026-11-30T07:10:00', '', 60)}, f'scan dates every file as recorded ({got})')
ok(all(not v[0].startswith(date.today().isoformat()) for v in got.values()), 'never the day of the import')
ok(med.categories_for(['photo'])[:4] == ['portrait', 'reportage', 'street', 'event'] and med.categories_for(['audio'])[:3] == ['interview', 'recording', 'ambience'] and 'broll' in med.categories_for(['video']) and set(med.categories_for(['photo', 'audio'])) == set(med.KIND_CATEGORIES['photo']) | set(med.KIND_CATEGORIES['audio']), 'categories for each kind of media')
old_keys = {'portrait', 'illustration', 'street', 'reportage', 'landscape', 'event', 'interview', 'recording', 'ambience', 'voiceover', 'archive', 'other'}
ok(old_keys <= set(med.CATEGORIES), 'no earlier category was removed')
ok(med.category_label('recording') == 'Field recording' and med.category_label('unknown') == 'unknown', 'shot labels')
results.clear(); saved.clear()
job = importer.ImportJob(med.scan(rec, read_info=lambda p: infos.get(p.name, {'duration': 3.5})), job_root, templates, mp, thumbs, {}, lambda p: None, saved.append, finished)
job.start(); loop = GLib.MainLoop(); GLib.timeout_add_seconds(60, loop.quit); loop.run()
ok(sorted((m.rel_path, m.captured_at, m.camera) for m in saved) == [('Sons/2026-11-30/ZOOM0001.WAV', '2026-11-30T07:12:00', 'ZOOM H6'), ('Sons/2026-12-01/ZOOM0002.WAV', '2026-12-01T18:30:00', ''), ('rush/2026-11-30/CLIP0001.MOV', '2026-11-30T07:10:00', '')], 'imported the next day: folders and dates are those of the recordings')

# phase 4: synchronisation between a laptop and a desktop ----------------
from carnet import sync
shared = Path(tempfile.mkdtemp()) / 'Carnet-Sync'
shared.mkdir()
laptop = Database(tmp / 'laptop' / 'carnet.db')
desktop = Database(tmp / 'desktop' / 'carnet.db')
laptop.set_setting('device_name', 'portable'); desktop.set_setting('device_name', 'fixe')
try:
    sync.synchronize(laptop, tmp / 'laptop'); ok(False, 'data folder as shared folder')
except sync.SyncError:
    ok(True, 'the data folder itself is never the shared folder')
try:
    sync.synchronize(laptop, ''); ok(False, 'no folder')
except sync.SyncError:
    ok(True, 'no shared folder: a clear error')
# on the field, with the laptop
lp = laptop.save_project(Project(None, 'Sahel', '2026-11-28', '2026-12-08', places=['Agadez'], tags=['or']))
cover = laptop.new_cover_path('.jpg'); cover.write_bytes(b'\xff\xd8cover'); lp.cover_path = str(cover); laptop.save_project(lp)
moussa = laptop.save_person(None, 'Moussa', phone='+227 90 12 34 56', email='moussa@example.org', social='@moussa')
laptop.add_to_project(lp.id, moussa, 'fixeur')
note = laptop.save_note(Note(None, lp.id, '2026-12-02', 'Gare routière', 'Les camions', body_format='markdown'))
expense = laptop.save_transaction(Transaction(None, lp.id, 'expense', '2026-12-02', 'transport', 'Taxi', 1500, 'EUR'))
task = laptop.save_agenda_item(AgendaItem(None, lp.id, 'task', 'Batteries', '2026-12-02'))
admin = laptop.save_folder(Folder(None, lp.id, None, 'Admin'))
doc_name = laptop.new_stored_name(lp.uuid, 'contrat.pdf')
laptop.stored_path(doc_name).write_bytes(b'%PDF contrat')
doc = laptop.save_file(StoredFile(None, lp.id, admin.id, 'contrat.pdf', doc_name, 'contrat.pdf', 'application/pdf', 12, tags=['urgent']))
shot = Media(None, lp.id, 'photo', 'Photos/2026-12-02/DSC_1.NEF', 'DSC_1.NEF', 10, 'dsc_1.nef|10', 'blake2b:x', '2026-12-02T09:00:00', tags=['mine'], people=[moussa])
laptop.save_media(shot)
laptop.set_media_root(lp.uuid, '/media/me/SSD/Sahel')
r1 = sync.synchronize(laptop, shared)
state_file = shared / 'devices' / sync.device_id(laptop) / 'state.json'
ok(r1.wrote and state_file.is_file() and not list(shared.rglob('*.db')) and '/media/me/SSD' not in state_file.read_text(), 'the laptop writes its state: no database, no media folder')
ok(not sync.synchronize(laptop, shared).wrote, 'nothing changed: the state is not rewritten (no needless traffic)')
# back home, on the desktop
r2 = sync.synchronize(desktop, str(shared))
dp = desktop.find_project_by_uuid(lp.uuid)
ok(dp is not None and dp.places == ['Agadez'] and dp.tags == ['or'] and Path(dp.cover_path).read_bytes() == b'\xff\xd8cover', 'project and cover arrive on the desktop')
ok([n.title for n in desktop.notes(dp.id)] == ['Gare routière'] and desktop.notes(dp.id)[0].body_format == 'markdown' and [t.amount for t in desktop.transactions(dp.id)] == [1500] and [a.title for a in desktop.agenda(dp.id)] == ['Batteries'], 'notes, budget and agenda arrive')
dfile = desktop.files(dp.id)[0]
ok(dfile.name == 'contrat.pdf' and dfile.tags == ['urgent'] and desktop.stored_path(dfile).read_bytes() == b'%PDF contrat' and desktop.folders(dp.id)[0].name == 'Admin' and dfile.folder_id == desktop.folders(dp.id)[0].id, 'documents arrive with their folder')
dmedia = desktop.media(dp.id)[0]
ok(dmedia.rel_path == shot.rel_path and dmedia.tags == ['mine'] and [desktop.project_people(dp.id)[0]['name']] == ['Moussa'] and dmedia.people == [desktop.project_people(dp.id)[0]['id']] and desktop.media_root(dp.uuid) == '', 'media described with their people, but the media folder stays the laptop’s')
ok([d.name for d in r2.devices] == ['portable'] and r2.changed and not r2.conflicts, 'the desktop sees the laptop')
# both machines work on different things
dnote = desktop.notes(dp.id)[0]; dnote.body = 'Les camions partent'; time.sleep(0.01); desktop.save_note(dnote)
task.done = True; time.sleep(0.01); laptop.save_agenda_item(task)
desktop.delete_transaction(desktop.transactions(dp.id)[0].id)
laptop.save_transaction(Transaction(None, lp.id, 'income', '2026-12-03', 'sale', 'Le Monde', 50000, 'EUR'))
for machine in (laptop, desktop, laptop, desktop):
    sync.synchronize(machine, shared)
def snapshot(machine):
    p = machine.find_project_by_uuid(lp.uuid)
    return ([(n.title, n.body) for n in machine.notes(p.id)], [(a.title, a.done) for a in machine.agenda(p.id)],
            sorted((t.label, t.amount) for t in machine.transactions(p.id)), [f.name for f in machine.files(p.id)])
ok(snapshot(laptop) == snapshot(desktop) == ([('Gare routière', 'Les camions partent')], [('Batteries', True)], [('Le Monde', 50000)], ['contrat.pdf']), f'both machines converge, each change kept ({snapshot(laptop)})')
# the same note written on both sides: nothing is lost
lnote = laptop.notes(lp.id)[0]; lnote.body = 'Version du portable'; laptop.save_note(lnote)
time.sleep(0.01)
dnote = desktop.notes(dp.id)[0]; dnote.body = 'Version du fixe'; desktop.save_note(dnote)
sync.synchronize(desktop, shared)
r3 = sync.synchronize(laptop, shared)
sync.synchronize(desktop, shared)
bodies = sorted(n.body for n in laptop.notes(lp.id))
ok(r3.conflicts == 1 and bodies == ['Version du fixe', 'Version du portable'] and any('(conflict, portable)' in n.title for n in laptop.notes(lp.id)), 'a note changed on both sides: the newer one wins, the other is kept as a conflict copy')
ok(sorted(n.body for n in desktop.notes(dp.id)) == bodies, 'the conflict copy reaches the other machine')
r4 = sync.synchronize(laptop, shared)
ok(r4.conflicts == 0, 'no conflict once both agree')
# deletions travel; a change made after a deletion wins over it
laptop.delete_folder(laptop.folders(lp.id)[0].id)
laptop_media = laptop.media(lp.id)[0]
sync.synchronize(laptop, shared); sync.synchronize(desktop, shared)
ok(desktop.folders(dp.id) == [] and desktop.files(dp.id) == [] and not list((tmp / 'desktop' / 'carnet' / 'files' / lp.uuid).rglob('*.pdf')), 'a deleted folder and its documents disappear on the other machine')
desktop.forget_media([desktop.media(dp.id)[0].id])
time.sleep(0.01)
laptop_media.caption = 'Légende ajoutée après'; laptop.save_media(laptop_media)
sync.synchronize(desktop, shared); sync.synchronize(laptop, shared); sync.synchronize(desktop, shared)
ok([m.caption for m in desktop.media(dp.id)] == ['Légende ajoutée après'] and len(laptop.media(lp.id)) == 1, 'edited after being removed elsewhere: the media comes back')
# a third machine (a second laptop) gets everything from one of the others
third = Database(tmp / 'third' / 'carnet.db')
other_shared = Path(tempfile.mkdtemp())
(other_shared / 'devices').mkdir()
shutil.copytree(shared / 'devices' / sync.device_id(desktop), other_shared / 'devices' / sync.device_id(desktop))
sync.synchronize(third, other_shared)
tp = third.find_project_by_uuid(lp.uuid)
ok(tp is not None and [n.body for n in sorted(third.notes(tp.id), key=lambda n: n.body)] == bodies, 'what a machine merged, it passes on')
# a clock late by an hour does not lose the next change
far = Database(tmp / 'far' / 'carnet.db')
sync.synchronize(far, shared)
fp = far.find_project_by_uuid(lp.uuid)
dbm._clock_floor = ''
real_datetime = dbm.datetime
class Late(real_datetime):
    @classmethod
    def now(cls, tz=None):
        return real_datetime.now(tz) - dbm.timedelta(hours=1)
dbm.datetime = Late
far.close(); far = Database(tmp / 'far' / 'carnet.db')   # restarted late
sync.synchronize(far, shared)          # sees the others' recent times
fnote = far.notes(fp.id)[0]; fnote.body = 'Écrit avec une horloge en retard'; far.save_note(fnote)
dbm.datetime = real_datetime
sync.synchronize(far, shared); sync.synchronize(laptop, shared)
ok('Écrit avec une horloge en retard' in [n.body for n in laptop.notes(lp.id)], 'a computer whose clock is late still has its latest change kept')
# a document whose file has not arrived yet waits for the next time
late_doc = laptop.new_stored_name(lp.uuid, 'carte.png')
laptop.stored_path(late_doc).write_bytes(b'PNG' * 10)
laptop.save_file(StoredFile(None, lp.id, None, 'carte.png', late_doc, 'carte.png', 'image/png', 30))
sync.synchronize(laptop, shared)
blob_dir = next((shared / 'devices' / sync.device_id(laptop) / 'files').glob('*/carte.png')).parent
hidden = blob_dir.with_name('.hidden'); blob_dir.rename(hidden)
r5 = sync.synchronize(desktop, shared)
ok(r5.waiting == 1 and 'carte.png' not in [f.name for f in desktop.files(dp.id)], 'a document not arrived yet is not created empty')
hidden.rename(blob_dir)
r6 = sync.synchronize(desktop, shared)
ok(r6.waiting == 0 and 'carte.png' in [f.name for f in desktop.files(dp.id)], 'it comes with the next synchronisation')
# deleting a project deletes it everywhere
laptop.delete_project(lp.id)
sync.synchronize(laptop, shared); r7 = sync.synchronize(desktop, shared)
ok(desktop.find_project_by_uuid(lp.uuid) is None and lp.uuid in r7.deleted_projects, 'a project deleted on one machine is deleted on the other')
sync.synchronize(laptop, shared)
ok(laptop.find_project_by_uuid(lp.uuid) is None, 'and it does not come back')
# the command line
os.environ['XDG_CACHE_HOME'] = tempfile.mkdtemp()
shared_cli = Path(tempfile.mkdtemp())
code, out, err = run('sync', '--db', str(tmp / 'laptop' / 'carnet.db'), '--folder', str(shared_cli))
code, out, err = run('sync', '--db', str(tmp / 'desktop' / 'carnet.db'), '--folder', str(shared_cli))
ok(code == 0 and 'conflicts: 0' in out and 'portable' in out, 'carnet sync (through a folder, now a server)')
code, out, err = run('sync', '--db', str(tmp / 'nofolder' / 'carnet.db'))
ok(code == 1 and 'no server' in err, 'carnet sync without a server: exit 1')
from carnet import cli as _cli
ok({'sync', 'password'} <= set(_cli.COMMANDS), 'every command reaches the command line, not the window')
# the check-ins were taken out: the timer left on the computer that
# watched over them removes itself the next time it runs `carnet guard`
_gx = Path(tempfile.mkdtemp()); _gu = _gx / 'systemd' / 'user'; _gu.mkdir(parents=True)
(_gu / 'carnet-guard.timer').write_text('[Timer]\n'); (_gu / 'carnet-guard.service').write_text('[Service]\n')
_gold = os.environ.get('XDG_CONFIG_HOME'); os.environ['XDG_CONFIG_HOME'] = str(_gx)
try:
    ok('guard' in _cli.COMMANDS and _cli.main(['guard']) == 0 and not list(_gu.iterdir()) and _cli.main(['guard']) == 0, 'check-ins gone: their timer removed, quietly')
finally:
    if _gold is None:
        del os.environ['XDG_CONFIG_HOME']
    else:
        os.environ['XDG_CONFIG_HOME'] = _gold

# currencies, conversion, defaults, automatic backups (phase 4, part 2) --
names = dict(budget.currency_names())
ok(len(names) > 150 and 'XOF' in names and 'EUR' in names, 'currency list from iso-codes')
ok(abs(budget.fixed_rate('XOF', 'EUR') - 1 / 655.957) < 1e-12 and abs(budget.fixed_rate('EUR', 'XOF') - 655.957) < 1e-9 and budget.fixed_rate('USD', 'EUR') is None and budget.fixed_rate('XAF', 'XOF') == 1.0, 'currencies tied to the euro')
rates = {'USD': {'rate': 0.9, 'date': '2026-12-02', 'source': 'manual'}}
tots = budget.summarize([Transaction(None, 1, 'expense', None, 'food', 'a', 10000, 'EUR'),
                         Transaction(None, 1, 'expense', None, 'fixer', 'b', 6559570, 'XOF'),
                         Transaction(None, 1, 'income', None, 'sale', 'c', 20000, 'USD'),
                         Transaction(None, 1, 'expense', None, 'food', 'd', 500, 'GBP')])
conv = budget.convert(tots, 'EUR', rates)
ok((conv.expenses, conv.income, conv.balance) == (20000, 18000, -2000) and conv.missing == ['GBP'] and conv.dates == {'2026-12-02'}, 'everything added up in the reference currency; currencies without a rate are named')
ok(budget.convert_amount(1000, 'USD', 'EUR', rates) == 900 and budget.convert_amount(1000, 'GBP', 'EUR', rates) is None and budget.rate_of('USD', 'EUR', {'USD': {'rate': -1}}) is None, 'line conversion, bad rates ignored')
answer = {'result': 'success', 'base_code': 'EUR', 'time_last_update_unix': 1795219200, 'rates': {'EUR': 1, 'USD': 1.25, 'XOF': 655.957, 'BAD': 0, 'NAN': 'x'}}
parsed = budget.parse_rates(answer, 'EUR', ['USD', 'XOF', 'BAD', 'NAN', 'GBP'])
ok(set(parsed) == {'USD', 'XOF'} and parsed['USD']['rate'] == 0.8 and parsed['USD']['date'] == '2026-11-21' and parsed['USD']['source'] == budget.RATES_SOURCE, 'today’s rates read from the service answer')
for broken in ({'result': 'error'}, {'result': 'success', 'base_code': 'USD', 'rates': {}}, [], {'result': 'success', 'base_code': 'EUR'}):
    try:
        budget.parse_rates(broken, 'EUR', ['USD']); ok(False, 'broken answer')
    except ValueError:
        pass
ok(True, 'broken answers refused')
ok(budget.default_reference('USD', 'EUR', tots) == 'USD' and budget.default_reference('', 'CHF', tots) == 'CHF' and budget.default_reference('', '', tots) == tots[0].currency and budget.default_reference('', '', []) == 'EUR', 'reference currency: the project’s, the default, the most used')
cur = Database(tmp / 'cur' / 'carnet.db')
cp = cur.save_project(Project(None, 'Kyiv'))
cur.set_budget_currency(cp.id, 'EUR', {'UAH': {'rate': 0.022, 'date': '2026-12-02', 'source': 'manual'}})
ok(cur.get_project(cp.id).currency == 'EUR' and cur.get_project(cp.id).exchange_rates['UAH']['rate'] == 0.022, 'currency and rates kept with the project')
backup.export_backup(cur, tmp / 'cur.zip')
cur2 = Database(tmp / 'cur2' / 'carnet.db'); backup.import_backup(cur2, tmp / 'cur.zip')
ok(cur2.find_project_by_uuid(cp.uuid).exchange_rates == cur.get_project(cp.id).exchange_rates, 'rates in backups')
cur_shared = Path(tempfile.mkdtemp())
sync.synchronize(cur, cur_shared); sync.synchronize(cur2, cur_shared)
time.sleep(0.01); cur.set_budget_currency(cp.id, 'USD', {})
sync.synchronize(cur, cur_shared); sync.synchronize(cur2, cur_shared)
ok(cur2.find_project_by_uuid(cp.uuid).currency == 'USD' and cur2.find_project_by_uuid(cp.uuid).exchange_rates == {}, 'currency changes synchronised')
# defaults of this machine
ok(med.template_default(cur, 'video') == med.default_template('video'), 'built-in template by default')
cur.set_setting('default_template_video', 'rush/{date}/{name}{ext}')
ok(med.effective_template(cur, cp, 'video') == 'rush/{date}/{name}{ext}' and med.effective_template(cur, Project(None, 'x', video_template='v/{name}'), 'video') == 'rush/{date}/{name}{ext}', 'templates: those of Preferences › General only (a project\'s own of earlier versions is not used)')
ok(med.project_folder(cur, cur.get_project(cp.id)).endswith('Carnet/' + med.project_slug(cur.get_project(cp.id).title)), 'without a Base Directory: Carnet in the Pictures folder')
cur.set_setting('default_media_base', '/srv/Reportages')
ok(med.project_folder(cur, cur.get_project(cp.id)) == '/srv/Reportages/Kyiv' and (cur.set_media_root(cp.uuid, '/nas/Kyiv') or med.project_folder(cur, cur.get_project(cp.id)) == '/srv/Reportages/Kyiv'), 'media folder: always the one of the Preferences + title')
# host name and thumbnails
ok(sync.host_name() and sync.device_name(Database(':memory:')) == sync.host_name(), 'machine name prefilled with the computer’s name')
thumb_a = Database(tmp / 'tha' / 'carnet.db'); thumb_b = Database(tmp / 'thb' / 'carnet.db')
tp_ = thumb_a.save_project(Project(None, 'Thumbs'))
tm = Media(None, tp_.id, 'photo', 'P/x.jpg', 'x.jpg', 1, 'x.jpg|1'); thumb_a.save_media(tm)
thumb_a.thumbnails_dir.mkdir(parents=True); (thumb_a.thumbnails_dir / f'{tm.uuid}.jpg').write_bytes(b'\xff\xd8thumb')
th_shared = Path(tempfile.mkdtemp())
sync.synchronize(thumb_a, th_shared); sync.synchronize(thumb_b, th_shared)
ok(not (thumb_b.thumbnails_dir / f'{tm.uuid}.jpg').exists(), 'thumbnails not shared unless asked')
thumb_a.set_setting('sync_thumbnails', '1'); sync.synchronize(thumb_a, th_shared)
thumb_b.set_setting(f'seen:{sync.device_id(thumb_a)}', '')
r8 = sync.synchronize(thumb_b, th_shared)
ok((thumb_b.thumbnails_dir / f'{tm.uuid}.jpg').read_bytes() == b'\xff\xd8thumb' and (tp_.uuid, 'media') in r8.changed, 'shared thumbnails reach the other computer')
thumb_a.set_setting('sync_thumbnails', '0'); sync.synchronize(thumb_a, th_shared)
ok(not (th_shared / 'devices' / sync.device_id(thumb_a) / 'thumbnails').exists(), 'switched off: the shared thumbnails are removed')
# a record that could not be taken (a full disk…) is taken at the next
# synchronisation, even if the other computer wrote nothing new since
se_a = Database(tmp / 'sea' / 'carnet.db'); se_b = Database(tmp / 'seb' / 'carnet.db'); se_dir = Path(tempfile.mkdtemp())
se_p = se_a.save_project(Project(None, 'Erreur')); se_a.save_note(Note(None, se_p.id, '2026-12-01', 'Retenue', 'x'))
sync.synchronize(se_a, se_dir)
_se_save = se_b.save_note
def _se_full(*_a, **_k):
    raise OSError('disk full')
se_b.save_note = _se_full
_se_r1 = sync.synchronize(se_b, se_dir)
se_b.save_note = _se_save
_se_r2 = sync.synchronize(se_b, se_dir)
_se_bp = se_b.find_project_by_uuid(se_p.uuid)
ok(_se_r1.errors and _se_bp is not None and [n.title for n in se_b.notes(_se_bp.id)] == ['Retenue'], f'sync: a record that failed is taken next time ({_se_r1.errors})')
# a project deleted is kept a month in the trash (here, and on the other
# computers when the deletion reaches them); brought back, everywhere
from carnet import trash as _tr
_tr_p = se_a.find_project_by_uuid(se_p.uuid)
se_a.delete_project(_tr_p.id) if _tr.keep(se_a, _tr_p) else None
sync.synchronize(se_a, se_dir); sync.synchronize(se_b, se_dir)
_tr_a, _tr_b = _tr.kept_projects(se_a), _tr.kept_projects(se_b)
ok(se_a.find_project_by_uuid(se_p.uuid) is None and se_b.find_project_by_uuid(se_p.uuid) is None and [k.title for k in _tr_a] == ['Erreur'] and [k.uuid for k in _tr_b] == [se_p.uuid], 'trash: a project deleted is kept, here and where the deletion arrives')
_tr.restore(se_b, _tr_b[0]); sync.synchronize(se_b, se_dir); sync.synchronize(se_a, se_dir)
_tr_back = se_a.find_project_by_uuid(se_p.uuid)
ok(_tr_back is not None and [n.title for n in se_a.notes(_tr_back.id)] == ['Retenue'] and not se_b.deleted_at(se_p.uuid) and _tr.kept_projects(se_b) == [], 'trash: brought back, on the other computer too, with what was in it')
os.utime(_tr_a[0].path, (1, 1)); _tr.prune(se_a)
ok(_tr.kept_projects(se_a) == [] and _tr.kept_projects(Database(':memory:')) == [], 'trash: forgotten after a month')

# captions written into the media files ----------------------------------
from carnet import xmp, lock
xdir = Path(tempfile.mkdtemp())
raw_file = xdir / 'DSC_0042.NEF'; raw_file.write_bytes(b'raw')
(xdir / 'DSC_0042.xmp').write_text("""<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/" xmp:Rating="1" crs:Exposure2012="+0.35">
<dc:subject><rdf:Bag><rdf:li>ancien</rdf:li></rdf:Bag></dc:subject></rdf:Description></rdf:RDF></x:xmpmeta>
<?xpacket end="w"?>""", encoding='utf-8')
fields = xmp.Fields(caption='Orpailleurs & poussière <aube>', tags=['mine', 'or'], place='Tchibarakaten (Niger)', people=['Amadou Issa'], rating=4, event='Sahel', created='2026-12-02T09:15:00', author='Jeanne Reporter', rights='© Jeanne Reporter')
written = xmp.write(raw_file, fields)
ok(written == xdir / 'DSC_0042.xmp' and raw_file.read_bytes() == b'raw', 'RAW files: an XMP sidecar, the RAW itself untouched')
ok(xmp.read_sidecar(written) == fields, 'every field written in the sidecar')
side = written.read_text(encoding='utf-8')
ok('crs:Exposure2012="+0.35"' in side and 'ancien' not in side and side.startswith('<?xpacket begin'), 'what other software wrote is kept (develop settings), Carnet’s fields replaced')
xmp.write(raw_file, xmp.Fields(caption='Autre', tags=[]))
again = xmp.read_sidecar(written)
ok(again.caption == 'Autre' and again.tags == [] and again.rating == 0 and again.people == [] and 'crs:Exposure2012' in written.read_text(), 'cleared fields are removed from the files')
ok(xmp.write(xdir / 'CLIP.MOV', fields) == xdir / 'CLIP.xmp' and xmp.sidecar_path(Path('a/b.WAV')) == Path('a/b.xmp'), 'videos and sounds get sidecars too')
ok(xmp.written_for('photo') and not xmp.written_for('video') and not xmp.written_for('audio'), 'metadata written into the files of photos only (videos and sounds: in Carnet)')
ok(xmp.writes_inside(Path('x.JPG')) and not xmp.writes_inside(Path('x.NEF')) and not xmp.writes_inside(Path('x.MOV')), 'which files get the fields inside')
ok(xmp.write(png, fields, inside=False) == png.with_suffix('.xmp'), 'inside writing switched off: a sidecar')
if xmp.gexiv2() is not None:
    jpeg = xdir / 'photo.jpg'
    Gdk.MemoryTexture.new(64, 48, Gdk.MemoryFormat.R8G8B8, GLib.Bytes.new(bytes(64 * 48 * 3)), 64 * 3).save_to_png(str(xdir / 'p.png'))
    from carnet import images
    images.save_image(images.load_scaled(str(xdir / 'p.png'), 64), xdir / 'photo')
    if jpeg.is_file():
        before_sum = med.checksum(jpeg)
        ok(xmp.write(jpeg, fields) == jpeg and not jpeg.with_suffix('.xmp').exists() and med.checksum(jpeg) != before_sum, 'JPEG files: the fields go inside')
        G = xmp.gexiv2(); meta = G.Metadata(); meta.open_path(str(jpeg))
        ok(meta.get_tag_string('Iptc.Application2.Caption') == 'Orpailleurs & poussière <aube>' and meta.get_tag_multiple('Iptc.Application2.Keywords') == ['mine', 'or'] and meta.get_tag_string('Xmp.xmp.Rating') == '4' and meta.get_tag_multiple('Xmp.iptcExt.PersonInImage') == ['Amadou Issa'], 'IPTC and XMP fields read back (UTF-8)')
    else:
        print('SKIP JPEG writing (no JPEG encoder here)')
else:
    print('SKIP JPEG writing (GExiv2 not installed)')
fm = Media(None, 1, 'photo', 'P/a.jpg', 'a.jpg', 1, 'a|1', caption='C', tags=['t'], people=[7, 99], rating=2, captured_at='2026-12-02T09:00:00')
ff = xmp.fields_for(fm, 'Sahel', {7: 'Amadou'}, 'Awa', '©')
ok((ff.caption, ff.tags, ff.people, ff.rating, ff.event, ff.author, ff.rights, ff.created) == ('C', ['t'], ['Amadou'], 2, 'Sahel', 'Awa', '©', '2026-12-02T09:00:00'), 'fields of a media')

# receipts and the expense report ----------------------------------------
rc = Database(tmp / 'receipts' / 'carnet.db')
rp = rc.save_project(Project(None, 'Notes de frais'))
ticket_name = rc.new_stored_name(rp.uuid, 'ticket.jpg')
rc.stored_path(ticket_name).write_bytes(b'\xff\xd8ticket')
ticket = rc.save_file(StoredFile(None, rp.id, None, 'ticket.jpg', ticket_name, 'ticket.jpg', 'image/jpeg', 9))
taxi = rc.save_transaction(Transaction(None, rp.id, 'expense', '2026-12-02', 'transport', 'Taxi / aéroport', 1500, 'EUR', receipt=ticket.uuid))
rc.save_transaction(Transaction(None, rp.id, 'expense', '2026-12-03', 'fixer', 'Moussa', 6559570, 'XOF'))
rc.save_transaction(Transaction(None, rp.id, 'income', '2026-12-04', 'sale', 'Le Monde', 30000, 'EUR'))
ok(rc.transactions(rp.id)[-1].receipt == ticket.uuid, 'a budget line keeps its receipt')
report_zip = tmp / 'report.zip'
count = budget.export_report(rc.transactions(rp.id), report_zip, 'EUR', {}, {ticket.uuid: rc.stored_path(ticket)}, 'Notes de frais')
zr = zipfile.ZipFile(report_zip)
csv_text = zr.read('Notes-de-frais.csv').decode('utf-8-sig').splitlines()
ok(count == 1 and zr.read('receipts/001_2026-12-02_Taxi-aéroport.jpg') == b'\xff\xd8ticket', 'expense report: receipts numbered with their line')
ok(csv_text[1].split(',')[-1] == 'receipts/001_2026-12-02_Taxi-aéroport.jpg' and ',-15000.00,XOF' not in csv_text[2] and csv_text[2].split(',')[7] == '-100.00' and csv_text[3].split(',')[7] == '300.00', f'CSV with each line in the reference currency ({csv_text[2]})')
backup.export_backup(rc, tmp / 'rc.zip')
rc2 = Database(tmp / 'receipts2' / 'carnet.db'); backup.import_backup(rc2, tmp / 'rc.zip')
rp2 = rc2.find_project_by_uuid(rp.uuid)
ok([t.receipt for t in rc2.transactions(rp2.id) if t.label.startswith('Taxi')] == [ticket.uuid] and ticket.uuid in {f.uuid for f in rc2.files(rp2.id)}, 'receipts in backups')
rc_shared = Path(tempfile.mkdtemp())
rc3 = Database(tmp / 'receipts3' / 'carnet.db')
sync.synchronize(rc, rc_shared); sync.synchronize(rc3, rc_shared)
rp3 = rc3.find_project_by_uuid(rp.uuid)
r3 = [t for t in rc3.transactions(rp3.id) if t.receipt]
ok(len(r3) == 1 and rc3.stored_path([f for f in rc3.files(rp3.id) if f.uuid == r3[0].receipt][0]).read_bytes() == b'\xff\xd8ticket', 'receipts synchronised with their file')

# the password -------------------------------------------------------------
stored = lock.hash_password('mot de passe')
ok(stored.startswith('scrypt$') and 'mot de passe' not in stored and stored != lock.hash_password('mot de passe'), 'password stored salted and hashed, never as is')
ok(lock.check_password('mot de passe', stored) and not lock.check_password('Mot de passe', stored) and not lock.check_password('x', 'garbage') and not lock.check_password('x', ''), 'password check')
ok([lock.wait_after(n) for n in (1, 4, 5, 6, 9, 30)] == [0, 0, 2, 4, 32, 300], 'waiting grows after five wrong passwords')
pw_db = str(tmp / 'pw' / 'carnet.db')
Database(pw_db).set_setting('lock_hash', stored)
code, out, err = run('password', '--db', pw_db)
ok(code == 0 and 'asks for a password' in out, 'carnet password')
code, out, err = run('password', '--remove', '--db', pw_db)
ok(code == 0 and Database(pw_db).get_setting('lock_hash') == '', 'carnet password --remove (forgotten password)')

# hover previews of naming templates; rates the budget lacks
ok(med.example_path('rush/{date}/{name}{ext}', 'video', 'Sahel', '2026-11-28') == 'rush/2026-11-29/DSC_0043.MOV' and med.example_path('J{reportage_day}_{project}/{name}{ext}', 'audio', 'Sahel', '2026-11-28') == 'J02_Sahel/ZOOM0007.WAV', 'example of a renamed file for a template')
try:
    med.example_path('{nope}', 'photo'); ok(False, 'bad template example')
except med.TemplateError:
    ok(True, 'a wrong template says why instead of an example')
ok(budget.missing_rates(tots, 'EUR', rates) == ['GBP'] and budget.missing_rates(tots, 'EUR', {**rates, 'GBP': {'rate': 1.2}}) == [] and budget.missing_rates(budget.summarize([]), 'EUR', {}) == [], 'currencies without a rate (fixed rates count)')
cur.set_exchange_rates(cp.id, {'GBP': {'rate': 1.17, 'date': '2026-12-02', 'source': 'open.er-api.com'}})
ok(cur.get_project(cp.id).exchange_rates['GBP']['rate'] == 1.17, 'fetched rates kept with the project')

# which application opens which media
from carnet import opening
ok([opening.kind_of_media(Media(None, 1, k, n, n, 1, 'k')) for k, n in (('photo', 'a/x.NEF'), ('photo', 'a/x.jpg'), ('video', 'v.MOV'), ('audio', 's.WAV'))] == ['raw', 'photo', 'video', 'audio'], 'RAW photos are a kind of their own for opening')
apps = {k: [a.get_id() for a in opening.applications(k)] for k in opening.KINDS}
ok(all(isinstance(v, list) and len(v) == len(set(v)) for v in apps.values()), f'applications listed per kind, without doubles ({sum(map(len, apps.values()))} found)')

_owset = {}
_owdb = types.SimpleNamespace(get_setting=lambda k, d='': _owset.get(k, d), set_setting=_owset.__setitem__)
def _owlist():
    menu = opening.open_with_menu(_owdb, 'raw', 'piece.open-with', 'piece.open-other')
    parts = [menu.get_item_link(i, 'section') for i in range(menu.get_n_items())]
    return [p.get_item_attribute_value(i, 'target', None).unpack() for p in parts[:-1] for i in range(p.get_n_items())], parts[-1].get_item_attribute_value(0, 'action', None).unpack()
def _owapp(name):
    return types.SimpleNamespace(get_id=lambda: name, get_name=lambda: name, get_icon=lambda: None)
_owkeep = opening.applications, opening.other_applications
opening.applications, opening.other_applications = lambda _k: [_owapp('gimp')], lambda _k: [_owapp(n) for n in ('Éditeur', 'RapidRAW', 'zed')]
_owgot = [_owlist()]
opening.remember(_owdb, 'raw', 'RapidRAW'); opening.remember(_owdb, 'raw', 'gimp'); opening.remember(_owdb, 'raw', 'gone'); _owgot.append(_owlist())
_owset['open_with_raw'] = 'zed'; _owgot.append(_owlist())
ok(_owgot == [(['gimp'], 'piece.open-other'), (['gimp', 'RapidRAW'], 'piece.open-other'), (['zed', 'gimp', 'RapidRAW'], 'piece.open-other')], f'open with: the usual application, those used before, those that say they open the file; none uninstalled ({_owgot})')
for _n in 'abcdeca':
    opening.remember(_owdb, 'photo', _n)
ok(opening.used(_owdb, 'photo') == ['a', 'c', 'e', 'd', 'b'] and opening.used(_owdb, 'video') == [], 'open with: the last five are remembered, for this kind of file')
from gi.repository import Gtk
if Gtk.init_check():
    from carnet import application_dialog as _owd
    _owdkeep = _owd.applications, _owd.other_applications
    _owd.applications, _owd.other_applications = opening.applications, opening.other_applications
    _owchosen = []
    _owdlg = _owd.ApplicationDialog('raw', _owchosen.append)
    def _owshown(): return [r.choice for r in _owdlg._rows if r.get_visible()]
    _owfound = [_owshown()]
    for _n in ('raw', 'edit', 'nothing'):
        _owdlg.search.set_text(_n); _owfound.append(_owshown()); _owdlg.search.emit('activate')
    _owd.applications, _owd.other_applications = _owdkeep
    ok(_owfound == [['gimp', 'Éditeur', 'RapidRAW', 'zed'], ['RapidRAW'], ['Éditeur'], []] and _owchosen == ['RapidRAW', 'Éditeur'] and _owdlg.stack.get_visible_child_name() == 'none', f'open with: every application is found by its name, Enter takes the first ({_owfound}, {_owchosen})')
opening.applications, opening.other_applications = _owkeep
# opened from the wall: asked, said and opened there, with this application once
from carnet import media_page as _owp
_owsaid, _owopened = [], []
_owwall = types.SimpleNamespace(toast=_owsaid.append)
_owpage = types.SimpleNamespace(window=None, panel=types.SimpleNamespace(pause=lambda: None), absence_text=lambda _i: 'absent', db=types.SimpleNamespace(get_setting=lambda k: k))
for _n in ('_open', '_when_openable'):
    setattr(_owpage, _n, types.MethodType(getattr(_owp.MediaPage, _n), _owpage))
_owreal, _owp.open_media = _owp.open_media, lambda *a: _owopened.append(a)
_owfile = Path(tempfile.mkdtemp()) / 'x.NEF'; _owfile.write_bytes(b'x')
_owmedia = Media(None, 1, 'photo', 'x.NEF', 'x.NEF', 1, 'k')
for _owpath, _owchoice in ((_owfile, None), (_owfile, opening.ASK), (None, None)):
    _owp.MediaPage.open_item(_owpage, types.SimpleNamespace(path=_owpath, media=_owmedia), _owwall, _owchoice)
_owpage.db = _owdb
_owdialog, _owp.ApplicationDialog = _owp.ApplicationDialog, lambda _k, done: types.SimpleNamespace(present=lambda _w: done('RapidRAW'))
_owset.clear()
_owusual, _owmissing = _owopened[:], _owsaid[:]
for _owpath in (_owfile, None):
    _owp.MediaPage.open_item_with(_owpage, types.SimpleNamespace(path=_owpath, media=_owmedia), _owwall)
_owp.ApplicationDialog, _owp.open_media = _owdialog, _owreal
ok(_owopened[2:] == [(_owwall, _owfile, 'raw', 'RapidRAW')] and _owsaid == ['absent'] * 2 and _owset == {'opened_with_raw': 'RapidRAW'}, f'open with another application: opened, and remembered; nothing asked for a missing file ({_owset})')
_owopened, _owsaid = _owusual, _owmissing
ok(_owopened == [(_owwall, _owfile, 'raw', 'open_with_raw'), (_owwall, _owfile, 'raw', opening.ASK)] and _owsaid == ['absent'], f'open: from the wall, with the usual application or another one ({_owopened}, {_owsaid})')

# waveforms of sounds
from array import array as _array
ok(med.waveform_peaks(_array('h', [0, 100, -200, 50, 0, 0, 400, -400]), 4) == [0.25, 0.5, 0.0, 1.0] and med.waveform_peaks(_array('h'), 3) == [0.0, 0.0, 0.0] and med.waveform_peaks(_array('h', [0, 0]), 2) == [0.0, 0.0], 'waveform peaks, scaled to the loudest moment')
import math, wave
take = Path(tempfile.mkdtemp()) / 'ZOOM0001.WAV'
with wave.open(str(take), 'wb') as out:
    out.setnchannels(2); out.setsampwidth(2); out.setframerate(8000)
    out.writeframes(b''.join(struct.pack('<hh', v, v) for v in (int(20000 * math.sin(i / 5) * (1 if 4000 < i < 12000 else 0.05)) for i in range(16000))))
wave_thumb = thumbnails.make_thumbnail(take, 'audio', thumbs, 'take')
ok(wave_thumb is not None and Gdk.Texture.new_from_filename(str(wave_thumb)).get_width() == thumbnails.WAVE_WIDTH, 'a sound gets its waveform as thumbnail')
ok(thumbnails.make_thumbnail(png, 'audio', thumbs, 'notsound') is None, 'not a sound: no waveform, no crash')

# colour labels, rejects and darktable's sidecars
dt_raw = xdir / 'DSC_0100.NEF'; dt_raw.write_bytes(b'raw')
xmp.write(dt_raw, xmp.Fields(rating=-1, label='green', tags=['x']))
for side in (xdir / 'DSC_0100.xmp', xdir / 'DSC_0100.NEF.xmp'):
    got_side = xmp.read_sidecar(side)
    ok(got_side.rating == -1 and got_side.label == 'green' and 'darktable:colorlabels' in side.read_text() and '<rdf:li>2</rdf:li>' in side.read_text() and 'Green' in side.read_text(), f'{side.name}: reject, Lightroom label and darktable label')
xmp.write(xdir / 'DSC_0101.NEF', xmp.Fields(label='red'), style=xmp.ADOBE)
ok((xdir / 'DSC_0101.xmp').exists() and not (xdir / 'DSC_0101.NEF.xmp').exists(), 'Adobe sidecars only, when chosen')
lm = Media(None, mp.id, 'photo', 'P/l.jpg', 'l.jpg', 1, 'l|1', rating=-1, label='purple')
mdb.save_media(lm)
ok([(m.rating, m.label) for m in mdb.media(mp.id) if m.uuid == lm.uuid] == [(-1, 'purple')] and xmp.fields_for(lm, 'P', {}).label == 'purple', 'labels and rejects stored')
backup.export_backup(mdb, tmp / 'labels.zip')
lab = Database(tmp / 'labels' / 'carnet.db'); backup.import_backup(lab, tmp / 'labels.zip')
ok([(m.rating, m.label) for m in lab.media(lab.find_project_by_uuid(mp.uuid).id) if m.uuid == lm.uuid] == [(-1, 'purple')], 'labels and rejects in backups')

# search everywhere
from carnet.search_index import SearchIndex
six = SearchIndex(mdb)
mdb.save_note(Note(None, mp.id, '2026-12-02', 'Orpailleurs', 'Les **orpailleurs** de Tchibarakaten', body_format='markdown'))
hits = six.search('orpa tchib')
ok([h.kind for h in hits] == ['note'] and hits[0].project_title == 'Sahel' and '\x02' in hits[0].snippet, 'search: every word, start of words, project and snippet')
ok(six.search('ORPAILLEURS')[0].kind == 'note' and six.search('Tchîbàrakaten') and six.search('   ') == [] and six.search('"') == [], 'search ignores case and accents; empty searches')
mdb.save_note(Note(None, mp.id, None, 'Garimpeiros', 'au Brésil'))
ok(six.search('garimp')[0].title == 'Garimpeiros', 'the index follows new records')
ok({h.kind for h in six.search('amadou')} >= {'person'} and six.search('mine')[0].kind in ('media', 'note'), 'people and media are searched too')
_other_p = mdb.save_project(Project(None, 'Amazonie')); mdb.save_note(Note(None, _other_p.id, None, 'Garimpeiros du Pará', 'orpailleurs aussi'))
_in_mp = six.search('orpailleurs', project=mp); _in_all = six.search('orpailleurs')
ok({h.project_uuid for h in _in_mp} == {mp.uuid} and {h.project_uuid for h in _in_all} == {mp.uuid, _other_p.uuid}, 'search: in the open project only, every project from the manager')
_pp = {r['uuid'] for r in mdb.project_people(mp.id)}
ok(all(h.uuid in _pp and h.project_uuid == mp.uuid for h in six.search('amadou', project=mp) if h.kind == 'person') and not [h for h in six.search('amadou', project=_other_p) if h.kind == 'person' and h.uuid not in {r['uuid'] for r in mdb.project_people(_other_p.id)}], 'search: only the people of the open project')

# GPS tracks and locating photos
from carnet import geo
gpx = Path(tempfile.mkdtemp()) / 'route.gpx'
gpx.write_text("""<?xml version="1.0"?>
<gpx version="1.1" creator="phone" xmlns="http://www.topografix.com/GPX/1/1">
 <metadata><name>Niamey-Agadez</name></metadata>
 <wpt lat="16.9742" lon="7.9865"><name>Agadez</name></wpt>
 <trk><trkseg>
  <trkpt lat="13.5000" lon="2.1000"><time>2026-12-02T08:00:00Z</time></trkpt>
  <trkpt lat="13.6000" lon="2.2000"><time>2026-12-02T08:10:00Z</time></trkpt>
  <trkpt lat="14.0000" lon="3.0000"><time>2026-12-02T10:00:00Z</time></trkpt>
  <trkpt lat="999" lon="1"><time>2026-12-02T10:05:00Z</time></trkpt>
 </trkseg></trk>
</gpx>""")
track = geo.read_gpx(gpx)
ok(track.name == 'Niamey-Agadez' and len(track.points) == 3 and track.waypoints == [('Agadez', 16.9742, 7.9865)], 'GPX read: points, name, waypoints, bad points dropped')
for bad in ('<html/>', 'not xml'):
    bad_file = gpx.with_name('bad.gpx'); bad_file.write_text(bad)
    try:
        geo.read_gpx(bad_file); ok(False, 'bad gpx')
    except ValueError:
        pass
ok(True, 'not GPX files refused')
photos = [('a', '2026-12-02T09:05:00'), ('b', '2026-12-02T09:09:00'), ('c', '2026-12-02T12:00:00'), ('d', 'junk')]
found = geo.locate(photos, [track], 60)          # camera on UTC+1 (Niger)
ok(found['a'] == (13.55, 2.15) and set(found) == {'a', 'b'}, f'photos placed between two points of the track, by the camera’s time zone ({found})')
ok(geo.locate([('x', '2026-12-02T09:20:00')], [track], 60, clock_error_minutes=15) == {'x': (13.55, 2.15)}, 'a camera clock ahead is corrected')
ok(geo.locate([('y', '2026-12-02T10:30:00')], [track], 60) == {} and geo.locate([('z', '2026-12-02T11:08:00')], [track], 60) == {'z': (14.0, 3.0)}, 'beyond ten minutes from the track: not placed')
ok(geo.placeable([('x', '2026-12-02T09:20:00'), ('y', '2026-12-02T10:30:00'), ('z', '2026-12-02T11:08:00'), ('w', 'not a time')], [track], 60) == 2 and geo.placeable([], [track], 60) == 0 and geo.placeable([('x', '2026-12-02T09:20:00')], [], 60) == 0, 'locating media: how many the tracks would place, offered after an import')
# where a position comes from: only a track's is redone, a Place named by Carnet follows
from carnet import db as _pdb, places as _ppl, sync as _psync, backup as _pbk, xmp_watch as _pxw
from types import SimpleNamespace as _PSN
_pm = lambda u, lat, src='', when='2026-12-02T09:20:00': _PSN(uuid=u, captured_at=when, latitude=lat, position_source=src)
ok(geo.to_locate([_pm('n', None), _pm('t', 13.0, 'track'), _pm('g', 13.0), _pm('h', 13.0, 'hand'), _pm('x', None, when='')]) == [('n', '2026-12-02T09:20:00')] and [u for u, _c in geo.to_locate([_pm('n', None), _pm('t', 13.0, 'track'), _pm('g', 13.0), _pm('h', 13.0, 'hand'), _pm('x', 13.0, when='')], True)] == ['n', 't', 'g', 'h'], 'locating media: those without a position, or all of them when replacing')
ok(_ppl.may_name('', False) and _ppl.may_name('Rennes, France', True) and not _ppl.may_name('Baie de Somme', False), 'places: Carnet names an empty Place, renames its own, never one written')
_pd = _pdb.Database(tmp / 'possrc' / 'carnet.db')
ok({'position_source', 'place_auto'} <= {r[1] for r in _pd.conn.execute('PRAGMA table_info(media)')}, 'migration: where a position comes from, whether Carnet named the Place')
_pp = _pd.save_project(_pdb.Project(None, 'P'))
_pmed = _pdb.Media(None, _pp.id, 'photo', 'a.jpg', 'a.jpg', 10, 'k', latitude=48.1, longitude=-1.7, place='Rennes, France', position_source=_pdb.TRACK, place_auto=True)
_pd.save_media(_pmed)
_back = _pd.media(_pp.id)[0]
ok((_back.position_source, _back.place_auto) == ('track', True) and _pdb.Media(None, 1, 'photo', 'b', 'b', 1, 'k2').place_auto is False, 'media: the source of the position and the Place named kept (a boolean)')
_sd = _psync._record_data(_back, _pp.uuid, {}, {})
_built = _psync._Merger._build_media(_PSN(people={}), _sd, _pp.id, None, _back.updated_at)
_old = _psync._Merger._build_media(_PSN(people={}), {k: v for k, v in _sd.items() if k not in ('position_source', 'place_auto')} | {}, _pp.id, None, _back.updated_at)
_mad = _psync._Merger._build_media(_PSN(people={}), _sd | {'position_source': 'satellite', 'place_auto': 'yes'}, _pp.id, None, _back.updated_at)
ok(_sd['position_source'] == 'track' and _sd['place_auto'] is True and (_built.position_source, _built.place_auto) == ('track', True) and (_old.position_source, _old.place_auto) == ('', False) and (_mad.position_source, _mad.place_auto) == ('', False), 'sync: the source of a position travels with the media; an older Carnet\'s, or a mad one, says nothing')
_be = _pbk._media_entry(_back, {})
ok(_be['position_source'] == 'track' and _be['place_auto'] is True, 'backups: the source of a position and the Place named kept')
_xo = _PSN(values={'latitude': 48.0, 'longitude': -3.0, 'place': 'Rennes'})
_pxw.apply(_back, _xo)
ok((_back.position_source, _back.place_auto, _back.place) == ('', False, 'Rennes'), 'XMP: a position and a Place written by another program are theirs')
ok(geo.xmp_coordinate(13.512, 'N', 'S') == '13,30.720000N' and geo.xmp_coordinate(-2.25, 'E', 'W') == '2,15.000000W', 'XMP GPS coordinates')
ok(geo.bounds([(1, 2), (3, -4)]) == (1, -4, 3, 2) and geo.bounds([]) is None and 2 <= geo.zoom_for((13, 2, 14, 3), 800, 600) <= 16, 'map bounds and zoom')
gps_raw = xdir / 'DSC_0200.NEF'; gps_raw.write_bytes(b'raw')
xmp.write(gps_raw, xmp.Fields(latitude=13.512, longitude=-2.25))
back_gps = xmp.read_sidecar(xdir / 'DSC_0200.xmp')
ok((back_gps.latitude, back_gps.longitude) == (13.512, -2.25), 'GPS positions written into the XMP files')

# pins: stored, synchronised, backed up
from carnet.db import Pin
pin = mdb.save_pin(Pin(None, mp.id, 13.51, 2.11, 'Gare routière', 'départ des camions'))
ok([p.title for p in mdb.pins(mp.id)] == ['Gare routière'], 'pins stored')
backup.export_backup(mdb, tmp / 'pins.zip')
pins2 = Database(tmp / 'pins2' / 'carnet.db'); backup.import_backup(pins2, tmp / 'pins.zip')
ok([(p.title, p.latitude) for p in pins2.pins(pins2.find_project_by_uuid(mp.uuid).id)] == [('Gare routière', 13.51)], 'pins in backups')
pin_shared = Path(tempfile.mkdtemp()); pins3 = Database(tmp / 'pins3' / 'carnet.db')
sync.synchronize(mdb, pin_shared); sync.synchronize(pins3, pin_shared)
p3 = pins3.find_project_by_uuid(mp.uuid)
ok([p.notes for p in pins3.pins(p3.id)] == ['départ des camions'], 'pins synchronised')
mdb.delete_pin(pin.id); sync.synchronize(mdb, pin_shared); sync.synchronize(pins3, pin_shared)
ok(pins3.pins(p3.id) == [], 'a removed pin disappears elsewhere')

# border mode: the encrypted vault
from carnet import vault
vdir = Path(tempfile.mkdtemp())
(vdir / 'm' / 'Photos').mkdir(parents=True)
(vdir / 'm' / 'Photos' / 'a.NEF').write_bytes(os.urandom(2_500_000))
(vdir / 'm' / 'Photos' / 'a.xmp').write_text('<x/>')
(vdir / 'backup.zip').write_bytes(b'PK backup of the project')
content = vault.VaultContent('puuid', vdir / 'backup.zip', '/media/x', vault.media_files(vdir / 'm', ['Photos/a.NEF', 'gone.NEF']))
ok([name for _p, name in content.files] == ['Photos/a.NEF', 'Photos/a.xmp'], 'media files with their XMP, missing ones skipped')
vfile = vdir / 'v.carnetvault'
try:
    vault.write_vault(vfile, 'short', content); ok(False, 'short passphrase')
except vault.VaultError:
    ok(not vfile.exists(), 'too short a passphrase is refused')
manifest = vault.write_vault(vfile, 'a long passphrase', content)
raw = vfile.read_bytes()
ok(raw.startswith(vault.MAGIC2) and b'backup of the project' not in raw and b'Photos' not in raw and b'puuid' not in raw, 'nothing readable in the vault')
ok(not list(vdir.glob('.*.part')), 'no part file left')
at_, len_ = vault.compartment(vfile, 'a long passphrase'); mid_ = at_ + len_ // 2
for label, data in (('tampered', raw[:mid_] + bytes([raw[mid_] ^ 1]) + raw[mid_ + 1:]), ('cut short', raw[:at_ + len_ // 2]), ('header', raw[:9] + bytes([raw[9] ^ 1]) + raw[10:]), ('foreign', b'hello' * 20)):
    bad = vdir / f'{label}.carnetvault'; bad.write_bytes(data)
    try:
        vault.check_vault(bad, 'a long passphrase', manifest); ok(False, label)
    except vault.VaultError:
        pass
ok(True, 'tampered, cut short, damaged headers or foreign vaults are refused')
try:
    vault.check_vault(vfile, 'another passphrase', manifest); ok(False, 'wrong passphrase')
except vault.VaultError:
    ok(True, 'wrong passphrase refused')
restored_dir = vdir / 'back'
got_manifest = vault.open_vault(vfile, 'a long passphrase', vdir / 'p.zip', lambda m: restored_dir)
ok(got_manifest['project'] == 'puuid' and (vdir / 'p.zip').read_bytes() == b'PK backup of the project' and (restored_dir / 'Photos' / 'a.NEF').read_bytes() == (vdir / 'm' / 'Photos' / 'a.NEF').read_bytes() and (restored_dir / 'Photos' / 'a.xmp').exists(), 'the vault gives everything back')

# media back from a vault keep their time: the server has them already
from carnet import cloud as vcl_
vt_ = vdir / 'times'; (vt_ / 'm').mkdir(parents=True); (vt_ / 'srv').mkdir()
for n_, name_ in enumerate(('a.NEF', 'b.MOV', 'a.xmp')):
    (vt_ / 'm' / name_).write_bytes(os.urandom(3000 + n_)); os.utime(vt_ / 'm' / name_, ns=(1766583765123456789 + n_,) * 2)
vt_dest = vcl_.Destination(id='d' * 32, name='S', uri=(vt_ / 'srv').as_uri())
def vt_send(folder_):
    return vcl_.send_project(vt_dest, None, vcl_.Manifest('e' * 32, 'T'), [vcl_.Item(p_.name, p_, f'media/{p_.name}', 'photo', p_.stat().st_size, vcl_.signature_of(p_)) for p_ in sorted(folder_.iterdir())])
vt_files = [(p_, p_.name) for p_ in sorted((vt_ / 'm').iterdir())]
vt_c = vault.VaultContent('e' * 32, vdir / 'backup.zip', '', vt_files)
ok(len(vt_send(vt_ / 'm').sent) == 3, 'vault times: sent once')
vault.write_vault(vt_ / 'v.carnetvault', 'a long passphrase', vt_c)
vault.open_vault(vt_ / 'v.carnetvault', 'a long passphrase', vt_ / 'p.zip', lambda m: vt_ / 'new')
ok([(vt_ / 'new' / n_).stat().st_mtime_ns for _p, n_ in vt_files] == [p_.stat().st_mtime_ns for p_, _n in vt_files], 'vault times: back to the nanosecond')
ok(not vt_send(vt_ / 'new').sent, 'vault times: nothing is sent again')
vt_made = vault._manifest
vault._manifest = lambda c_: {k_: v_ for k_, v_ in vt_made(c_).items() if k_ != 'times'}
try:
    vault.write_vault(vt_ / 'old.carnetvault', 'a long passphrase', vt_c)
finally:
    vault._manifest = vt_made
vault.open_vault(vt_ / 'old.carnetvault', 'a long passphrase', vt_ / 'p2.zip', lambda m: vt_ / 'old')
ok(not vt_send(vt_ / 'old').sent, 'vault times: nor from a vault of an earlier version')
(vt_ / 'old' / 'a.NEF').write_bytes(os.urandom(3000))
ok(vt_send(vt_ / 'old').sent == ['a.NEF'], 'vault times: what changed since is sent')

# a project put away is removed here only, and synchronisation leaves it
hide_a = Database(tmp / 'hide_a' / 'carnet.db'); hide_b = Database(tmp / 'hide_b' / 'carnet.db')
hp_ = hide_a.save_project(Project(None, 'Sources sensibles'))
hide_shared = Path(tempfile.mkdtemp())
sync.synchronize(hide_a, hide_shared); sync.synchronize(hide_b, hide_shared)
hide_a.set_hidden(hp_.uuid, True); hide_a.delete_project(hp_.id, remember=False)
ok(hide_a.deleted_at(hp_.uuid) == '' and hp_.uuid in hide_a.hidden_projects(), 'put away: no deletion sent to the others')
sync.synchronize(hide_a, hide_shared); sync.synchronize(hide_b, hide_shared); sync.synchronize(hide_a, hide_shared)
ok(hide_a.find_project_by_uuid(hp_.uuid) is None and hide_b.find_project_by_uuid(hp_.uuid) is not None, 'the other computer keeps it, synchronisation does not bring it back here')
hide_a.set_hidden(hp_.uuid, False)
ok(hp_.uuid not in hide_a.hidden_projects(), 'brought back: no longer hidden')
# the agenda as iCalendar entries for GNOME's calendars
from carnet import calendar_export as cx
from carnet.db import AgendaItem, EVENT, TASK
cal_db = Database(tmp / 'cal' / 'carnet.db')
cal_p = cal_db.save_project(Project(None, 'Kyiv, hiver'))
ev = cal_db.save_agenda_item(AgendaItem(None, cal_p.id, EVENT, 'Interview; maire', '2026-12-03', '23:30', '01:00', 'Mairie, Kyiv', 'Ligne 1\nLigne 2'))
allday = cal_db.save_agenda_item(AgendaItem(None, cal_p.id, EVENT, 'Route', '2026-12-04'))
undated = cal_db.save_agenda_item(AgendaItem(None, cal_p.id, EVENT, 'Un jour', None))
task = cal_db.save_agenda_item(AgendaItem(None, cal_p.id, TASK, 'Accréditation', '2026-12-01', done=True))
found = cx.entries(cal_db)
ok(set(found) == {f'carnet-{ev.uuid}', f'carnet-{allday.uuid}', f'carnet-{task.uuid}'}, 'calendar: events with a day and tasks are copied')
ev_text = found[f'carnet-{ev.uuid}'].component()
ok('DTSTART:20261203T233000' in ev_text and 'DTEND:20261204T010000' in ev_text and 'SUMMARY:Interview\; maire · Kyiv\\, hiver' in ev_text, 'calendar: floating times, past midnight, escaped text')
ok('DESCRIPTION:Ligne 1\\nLigne 2\\n\\nCarnet — Kyiv\\, hiver' in ev_text.replace('\r\n ', '') and 'X-CARNET-HASH:' in ev_text and 'CATEGORIES:Carnet' in ev_text, 'calendar: details, project, category and hash')
ad = found[f'carnet-{allday.uuid}'].component()
ok('DTSTART;VALUE=DATE:20261204' in ad and 'DTEND;VALUE=DATE:20261205' in ad, 'calendar: whole day event')
td = found[f'carnet-{task.uuid}'].component()
ok(td.startswith('BEGIN:VTODO') and 'DUE;VALUE=DATE:20261201' in td and 'STATUS:COMPLETED' in td and found[f'carnet-{task.uuid}'].kind == TASK, 'calendar: task with due day, done')
ok(all(len(line.encode()) <= 75 for line in cx.fold('DESCRIPTION:' + 'é' * 100).split('\r\n')), 'calendar: lines folded at 75 octets without cutting a character')
before = found[f'carnet-{ev.uuid}'].digest
cal_db.save_agenda_item(ev)
ok(cx.entries(cal_db)[f'carnet-{ev.uuid}'].digest == before, 'calendar: saving again changes nothing to copy')
present = [cx.Found(f'carnet-{ev.uuid}', before), cx.Found(f'carnet-{allday.uuid}', 'old'), cx.Found('carnet-gone', 'x'), cx.Found('other-uid', 'y')]
plan_ = cx.plan(found, present)
ok([e.uid for e in plan_.create] == [f'carnet-{task.uuid}'] and [e.uid for _u, e in plan_.modify] == [f'carnet-{allday.uuid}'] and plan_.remove == ['carnet-gone'], 'calendar: create, modify, remove only Carnet entries')
ok(not cx.plan(found, [cx.Found(u, e.digest) for u, e in found.items()]), 'calendar: nothing to do when in step')
ok(cx.fingerprint(found) != cx.fingerprint({}), 'calendar: fingerprint')
# tasks in Google Tasks: UIDs of its own, no category and no hash
import dataclasses as _dc
from datetime import datetime as _dt
_tu = f'carnet-{task.uuid}'; _te = found[_tu]
_tdesc = [l for l in _te.component('G1').replace('\r\n ', '').split('\r\n') if l.startswith('DESCRIPTION:')][0][12:].replace('\\n', '\n').replace('\\,', ',')
ok('UID:G1\r\n' in _te.component('G1') and _tu not in _te.component('G1') and _tdesc == f'{_te.description}\n[carnet:{task.uuid[:12]}-{_te.digest[:8]}]', "calendar: a task's description ends with its reference")
_tw = {_tu: _te}
def _gt(uid='G1', done=True, desc=_tdesc, stamp='20990101T000000Z', summary=_te.summary):
    return cx.Found(uid, '', summary, desc, None, done, stamp)
ok(not cx.plan(_tw, [_gt()]) and cx.changes(_tw, [_gt()]) == [], 'google tasks: a task copied is recognised, not copied again')
_tp = cx.plan(_tw, [_gt(desc=_te.description), _gt('G0', desc=_te.description, stamp='20260101T000000Z'), _gt('mine', desc='', summary='Pain')])
ok(not _tp.create and [u for u, _e in _tp.modify] == ['G1'] and _tp.remove == ['G0'], 'google tasks: those copied before the reference are taken over, one of each; the others left alone')
ok(cx.plan({}, [_gt(), _gt('mine', desc='')]).remove == ['G1'], 'google tasks: a task gone from Carnet is removed')
_tc = cx.changes(_tw, [_gt(done=False)])
ok([c.done for c in _tc] == [False] and _tc[0].apply(_dc.replace(task)), 'google tasks: unticked there, unticked here')
ok(cx.changes(_tw, [_gt(done=False, desc=_tdesc[:-9] + '00000000]')]) == [], 'google tasks: changed in Carnet too, Carnet wins')
ok(len(cx.changes(_tw, [_gt(done=False, desc=_te.description)])) == 1 and cx.changes(_tw, [_gt(done=False, desc=_te.description, stamp='20200101T000000Z')]) == [], 'google tasks: without a reference, the last change wins')
# events moved in the calendar
def _moved(item, start, end, digest=None):
    made = cx.entry(item, cal_p.title)
    got = cx.changes({made.uid: made}, [cx.Found(made.uid, digest or made.digest, times=(start, end))])
    copy = _dc.replace(item)
    return (got[0].apply(copy), copy.day, copy.start_time, copy.end_time) if got else None
ok(_moved(ev, *found[f'carnet-{ev.uuid}'].times) is None, 'calendar: an event left alone brings nothing')
ok(_moved(ev, _dt(2026, 12, 5, 9, 15), _dt(2026, 12, 5, 11)) == (True, '2026-12-05', '09:15', '11:00'), 'calendar: an event moved there is moved here')
ok(_moved(ev, _dt(2026, 12, 5, 9, 15), _dt(2026, 12, 5, 11), 'other') is None, 'calendar: moved there and changed here, Carnet wins')
ok(_moved(ev, date(2026, 12, 6), date(2026, 12, 7)) == (True, '2026-12-06', None, None) and _moved(allday, _dt(2026, 12, 4, 8), _dt(2026, 12, 4, 9)) == (True, '2026-12-04', '08:00', None), 'calendar: to a whole day, and from one')
ok(_moved(ev, date(2026, 12, 6), date(2026, 12, 9)) is None and _moved(ev, _dt(2026, 12, 3, 9), _dt(2026, 12, 5, 9)) is None, 'calendar: over several days, it is left there')
_noend = AgendaItem(None, 1, EVENT, 'RDV', '2026-12-03', '09:00', uuid='n1')
ok(_moved(_noend, _dt(2026, 12, 3, 10), _dt(2026, 12, 3, 11)) == (True, '2026-12-03', '10:00', None) and _moved(_noend, _dt(2026, 12, 3, 9), _dt(2026, 12, 3, 11)) == (True, '2026-12-03', '09:00', '11:00'), 'calendar: an event without an end stays so, unless it is made longer')
# brought back into the database
from carnet.calendar_service import CalendarService as _CalS
class _CalApp: db = cal_db
_cals = _CalS(_CalApp())
_bw = cx.entries(cal_db); _bt = cx.Change(_bw[_tu], done=False); _be = cx.Change(_bw[f'carnet-{ev.uuid}'], times=(_dt(2026, 12, 5, 9), _dt(2026, 12, 5, 10, 30)))
allday.title = 'Route longue'; cal_db.save_agenda_item(allday)
_bs = cx.Change(_bw[f'carnet-{allday.uuid}'], times=(date(2026, 12, 9), date(2026, 12, 10)))
_bi = _cals.bring_back([_bt, _be, _bs]); _ba = {i.uuid: i for i in cal_db.agenda(cal_p.id)}
ok({i.uuid for i in _bi} == {task.uuid, ev.uuid} and not _ba[task.uuid].done and (_ba[ev.uuid].day, _ba[ev.uuid].start_time, _ba[ev.uuid].end_time) == ('2026-12-05', '09:00', '10:30') and _ba[ev.uuid].updated_at > ev.updated_at, 'calendar: changes saved, for synchronisation too')
ok(_ba[allday.uuid].day == '2026-12-04', 'calendar: one changed here meanwhile is left as it is')
ok(_cals.bring_back([_bt, _be]) == [], 'calendar: brought back once')
# the whole turn: read, bring back, then copy
import carnet.calendar_service as _calsm
from gi.repository import GLib as _CGLib
_cgc, _csaid = _calsm.gnome_calendar, []
class _FakeGnome:
    CalendarError, Report = _cgc.CalendarError, _cgc.Report
    available = staticmethod(lambda: True)
    @staticmethod
    def changes(uid, kind, wanted, refresh):
        _csaid.append(('look', kind, refresh))
        return [cx.Change(wanted[_tu], done=True)] if _tu in wanted and not wanted[_tu].done else []
    @staticmethod
    def copy(uid, kind, wanted):
        _csaid.append(('copy', kind, wanted[_tu].done)); return _cgc.Report()
_CalApp.on_calendar_changes = lambda _self, items: _csaid.append(('shown', [i.uuid for i in items]))
cal_db.set_setting('gnome_tasks', 'list')
_calsm.gnome_calendar, _calsm.ANSWER_SECONDS = _FakeGnome, 1
try:
    for _ in range(2):
        _cals.run(); _cend = time.monotonic() + 10
        while _cals.running and time.monotonic() < _cend:
            _CGLib.MainContext.default().iteration(False); time.sleep(0.002)
    _cfirst, _cend = list(_csaid), time.monotonic() + 10
    while (len(_csaid) == len(_cfirst) or _cals.running) and time.monotonic() < _cend:
        _CGLib.MainContext.default().iteration(False); time.sleep(0.002)
finally:
    _calsm.gnome_calendar = _cgc; cal_db.set_setting('gnome_tasks', '')
ok(_csaid[len(_cfirst):] == [('look', 'tasks', False)], 'calendar: read again shortly after the service was asked')
ok(_cfirst == [('look', 'tasks', True), ('shown', [task.uuid]), ('copy', 'tasks', True), ('look', 'tasks', False)], f'calendar: read first, brought back and shown, then copied; unchanged, only read {_cfirst}')
# transcription: whisper.cpp's output, the pipeline, sync and backup
import os, subprocess as _sp, wave
from carnet import transcription as tr
from carnet.db import Media as _Media, Transcript, transcript_uuid
lang_, parts_ = tr.parse_output({'result': {'language': 'fr'}, 'transcription': [
    {'offsets': {'from': 0, 'to': 2500}, 'text': ' Bonjour, merci de me recevoir.'},
    {'offsets': {'from': 2500, 'to': 4000}, 'text': ' [Musique]'},
    {'offsets': {'from': 4000, 'to': 5000}, 'text': ' (applaudissements)'},
    {'offsets': {'from': 5000, 'to': 9000}, 'text': " C'est la première fois."},
    {'offsets': {}, 'text': 'broken'}]})
ok(lang_ == 'fr' and parts_ == [(0, 2500, 'Bonjour, merci de me recevoir.'), (5000, 9000, "C'est la première fois.")], 'transcription: segments read, silence markers dropped')
ok(tr.parse_output({'transcription': [{'offsets': {'from': n, 'to': n + 1}, 'text': t_} for n, t_ in enumerate((' Sous-titrage Société Radio-Canada', " Sous-titrage ST' 501", ' Sous-titres réalisés par la communauté d\'Amara.org', ' Le sous-titrage de mon film a pris un an.', ' Subtitles by the Amara.org community', ' Je travaille à Radio-Canada.'))]})[1] == [(3, 4, 'Le sous-titrage de mon film a pris un an.'), (5, 6, 'Je travaille à Radio-Canada.')], 'transcription: the credits Whisper makes up are dropped, not what is said of them')
_vo = [(100_000, 118_600), (165_180, 172_040), (173_500, 180_000)]
ok(tr.from_the_voice([(118_150, 171_900, 'a'), (130_000, 172_000, 'b'), (101_000, 118_000, 'c'), (117_000, 170_000, 'd'), (165_300, 179_000, 'e'), (120_000, 125_000, 'f'), (102_000, 165_900, 'g'), (166_000, 172_900, 'h')], _vo) == [(165_180, 171_900, 'a'), (165_180, 172_000, 'b'), (101_000, 118_000, 'c'), (117_000, 170_000, 'd'), (165_300, 179_000, 'e'), (120_000, 125_000, 'f'), (102_000, 118_600, 'g'), (166_000, 172_040, 'h')] and tr.from_the_voice([(5, 9, 'a')], []) == [(5, 9, 'a')], 'transcription: a sentence starts with the voice, not with the blank before it, and ends with it')
ok(tr.timestamp(3_723_000) == '1:02:03' and tr.timestamp(65_000) == '1:05', 'transcription: timestamps')
wdir = Path(tempfile.mkdtemp())
fake = wdir / 'fake-whisper'
fake.write_text('#!/usr/bin/env python3\nimport json, sys, wave\nargs = sys.argv\nwav = wave.open(args[args.index("-f") + 1])\nassert wav.getframerate() == 16000 and wav.getnchannels() == 1\nprint("whisper_print_progress_callback: progress =  50%", file=sys.stderr)\nout = args[args.index("-of") + 1] + ".json"\njson.dump({"result": {"language": args[args.index("-l") + 1].replace("auto", "en")}, "transcription": [{"offsets": {"from": 0, "to": 1000}, "text": " Hello."}]}, open(out, "w"))\n')
fake.chmod(0o755)
sound = wdir / 'interview.wav'
with wave.open(str(sound), 'wb') as w_:
    w_.setnchannels(2); w_.setsampwidth(2); w_.setframerate(48000); w_.writeframes(b'\0\0' * 2 * 48000)
model_dir = wdir / 'data'
(model_dir / 'models').mkdir(parents=True)
(model_dir / 'models' / 'ggml-small.bin').write_bytes(b'lmgg' + b'\0' * 10)
(model_dir / 'models' / 'ggml-base.bin').write_bytes(b'nope')
ok(tr.model_path(model_dir / 'models') is not None and tr.model_path(model_dir / 'models', 'ggml-base.bin') is None and [m.name for m in tr.installed_models(model_dir / 'models')] == ['ggml-small.bin'], 'transcription: models recognised by their signature')
os.environ['CARNET_WHISPER'] = str(fake)
seen = []
got = tr.transcribe(sound, tr.model_path(model_dir / 'models'), 'fr', seen.append, work_dir=wdir)
ok(got == ('fr', [(0, 1000, 'Hello.')]) and seen[-1] == 1.0 and any(0.5 < f < 0.6 for f in seen), 'transcription: sound converted to 16 kHz mono, progress, result')
def _silence(seconds):
    with wave.open(str(wdir / 'short.wav'), 'wb') as w_:
        w_.setnchannels(1); w_.setsampwidth(2); w_.setframerate(16000); w_.writeframes(b'\0\0' * int(16000 * seconds))
    return wdir / 'short.wav'
ok([tr.window(_silence(s)) for s in (2, 14, 40)] == [512, 832, 0] and tr.window(wdir / 'missing.wav') == 0, 'transcription: a short sentence is listened to in a window of its length')
ok(tr.said_twice([(0, 1, 'We live here now.'), (1, 2, 'We live here now.')]) and not tr.said_twice([(0, 1, 'No. No. We live here.')]), 'transcription: a sentence written twice is seen')
twice = wdir / 'twice-whisper'
twice.write_text('#!/usr/bin/env python3\nimport json, sys\nargs = sys.argv\ntext = "We live here now." + (" We live here now." if "-ac" in args else "")\njson.dump({"transcription": [{"offsets": {"from": 0, "to": 1000}, "text": text}]}, open(args[args.index("-of") + 1] + ".json", "w"))\n')
twice.chmod(0o755); os.environ['CARNET_WHISPER'] = str(twice)
ok(tr.transcribe(_silence(2), tr.model_path(model_dir / 'models'), 'en', work_dir=wdir, short=True)[1] == [(0, 1000, 'We live here now.')], 'transcription: written twice, listened to again in full')
voices_ = wdir / 'voices-whisper'
voices_.write_text('#!/usr/bin/env python3\nimport json, sys\nargs = sys.argv\nif "-h" in args:\n    print("-vm --vad-model FNAME", file=sys.stderr); sys.exit()\nassert open(args[args.index("-vm") + 1], "rb").read(4) == b"lmgg"\nprint("whisper_vad: Including segment 0: 0.00 - 0.01 (duration: 0.01)\\nwhisper_vad: Including segment 1: 2.50 - 4.00 (duration: 1.50)", file=sys.stderr)\njson.dump({"transcription": [{"offsets": {"from": 0, "to": 3900}, "text": args[args.index("-vsd") + 1]}]}, open(args[args.index("-of") + 1] + ".json", "w"))\n')
voices_.chmod(0o755); os.environ['CARNET_WHISPER'] = str(voices_)
ok(tr.transcribe(sound, tr.model_path(model_dir / 'models'), 'fr', work_dir=wdir)[1] == [(2500, 3900, '1000')] and tr.without_silences(str(fake)) == [], 'transcription: the silences are skipped, when whisper.cpp can')
os.environ['CARNET_WHISPER'] = str(fake)
ok(not list(wdir.glob('.transcribe-*')), 'transcription: the converted sound is removed')
from carnet import cohere as _co, cohere_run as _cor
ok(_cor.pieces([(0, 9000), (9500, 20_000), (21_000, 28_000), (28_400, 33_000), (90_000, 91_000)]) == [(0, 20_000), (21_000, 33_000), (90_000, 91_000)] and _cor.pieces([(0, 70_000), (70_500, 72_000)]) == [(0, 70_000), (70_500, 72_000)] and _cor.pieces([]) == [], f'cohere: heard by 30 seconds, cut at the widest blank ({_cor.pieces([(0, 9000), (9500, 20_000), (21_000, 28_000), (28_400, 33_000), (90_000, 91_000)])})')
ok(_cor.blanks([(500, 3000), (3500, 9000), (32_000, 40_000)], 40_500) == [(9000, 19_000), (19_000, 29_000), (29_000, 32_000)] and _cor.blanks([], 5000) == [(0, 5000)] and _cor.widened([(100, 9000), (9200, 20_000), (30_000, 40_000)], 40_100) == [(0, 9100), (9100, 20_400), (29_600, 40_100)] and _cor.widened([], 9) == [], 'cohere: the blanks are listened to again, and a little of them given')
ok(_cor.samples([(0, 1), (1, 9), (9, 10), (10, 30), (30, 31), (31, 35), (35, 36)]) == [(1, 9), (10, 30), (35, 36)] and _cor.samples([(0, 1)]) == [(0, 1)] and _cor.spoken([('ru', .9), ('fr', .8), ('fr', .7)]) == 'fr' and _cor.spoken([]) == '', 'cohere: the language is listened to in three places')
_cog = [[('ln', .6), ('fr', .3), ('ru', .001)]]
ok([_cor.settled(_cog, 'fr', 4000), _cor.settled(_cog, 'fr', 60_000), _cor.settled(_cog, 'ru', 4000), _cor.settled([[('ru', .99), ('fr', .02)]], 'fr', 4000), _cor.settled([], 'fr', 100)] == ['fr', 'ln', 'ln', 'ru', ''], 'cohere: a few words with an accent are of the usual language')
_cow = [(0, 400, 'Oui.'), (450, 900, 'M.'), (900, 1400, 'Ba'), (1400, 2000, 'parle.'), (2100, 2500, 'Il'), (2500, 3000, 'part'), (4600, 5000, 'demain.'), (9000, 9100, 'Euh'), (10_300, 12_000, 'non.')]
ok(_co.sentences(_cow) == [(0, 2100, 'Oui. M. Ba parle.'), (2100, 5200, 'Il part demain.'), (9000, 12_200, 'Euh non.')] and _co.sentences([]) == [] and _co.sentences([(0, 9, 'a'), (9, 20, 'b')], 'zh') == [(0, 220, 'ab')], f'cohere: words made into sentences ({_co.sentences(_cow)})')
_cop = [(0, 1, 'Il'), (1, 2, 'dit'), (2, 3, 'pourquoi'), (4, 5, 'Huit'), (5, 6, 'fois.')]
ok([t for _a, _b, t in _cor.punctuated(_cop, 'Il dit : « pourquoi ? » Huit % fois.')] == ['Il', 'dit\xa0:', '«\xa0pourquoi\xa0?\xa0»', 'Huit\xa0%', 'fois.'] and _cor.punctuated(_cop, 'Il dit autre chose ?') == _cop and _cor.punctuated(_cop, 'Il dit') == _cop and _cor.punctuated([], '') == [], 'cohere: the signs that stand alone in French are kept')
_col = _co.sentences([(n * 500, n * 500 + 450, 'mot,' if n == 21 else 'mot') for n in range(40)])
ok([(a, b) for a, b, _t in _col] == [(0, 11_000), (11_000, 20_150)], f'cohere: a sentence without end is cut after a comma ({[(a, b) for a, b, _t in _col]})')
_cof = model_dir / 'models'
ok([m.name for m in _co.missing(_cof)] == [m.name for m in _co.parts()] and _co.whisper(_cof) == _cof / 'ggml-small.bin' and _co.whisper(wdir) is None, 'cohere: what is to download, and Whisper for the rest')
(_cof / _co.library_model().name).write_bytes(b'\x1f\x8bnot it')
try: _co.unpack(_cof, _cof / _co.library_model().name); _cobad = 'taken'
except tr.TranscriptionError: _cobad = 'refused'
ok(_cobad == 'refused' and not (_cof / _co.library_model().name).exists() and _co.library(_cof) is None, 'cohere: a library that is not the published one is not unpacked')
for _con in (_co.MODEL, _co.GUESSER): (_cof / _con.name).write_bytes(b'GGUF')
(_cof / _co.FOLDER / 'x').mkdir(parents=True); (_cof / _co.FOLDER / 'x' / 'libtranscribe.so').write_bytes(b'')
_cos = _co.SCRIPT; _co.SCRIPT = wdir / 'fake-cohere.py'
_co.SCRIPT.write_text("import json, sys, wave\njob = json.load(open(sys.argv[1]))\nassert wave.open(job['sound']).getframerate() == 16000 and job['library'].endswith('/x')\nprint('progress = 50%', file=sys.stderr)\nheard = job['language'] or 'ru'\njson.dump({'language': heard, **({'words': [[0, 900, 'Bonjour.']], 'length': 1000} if heard in job['languages'] else {})}, open(job['result'], 'w'))\n")
_coseen = []; _com = _cof / _co.MODEL.name
ok(tr.transcribe(sound, _com, 'fr', _coseen.append, work_dir=wdir) == ('fr', [(0, 1000, 'Bonjour.')]) and any(0.5 < f < 0.6 for f in _coseen) and _coseen[-1] == 1.0, 'cohere: in a process of its own, with its progress')
ok(tr.transcribe(sound, _com, 'uk', work_dir=wdir)[1] == [(0, 1000, 'Hello.')] == tr.transcribe(sound, _com, 'auto', work_dir=wdir)[1] and tr.transcribe(sound, _com, 'auto', work_dir=wdir)[0] == 'ru', 'cohere: a language it does not know goes to Whisper, asked for or recognised')
_co.SCRIPT = _cos
_cor2 = _sp.run([sys.executable, '-I', str(_cos), '/dev/stdin'], input=json.dumps({'library': '/nowhere', 'threads': 1, 'language': ''}), capture_output=True, text=True)
ok(_cor2.returncode == 1 and 'libtranscribe.so' in _cor2.stderr and 'Traceback' not in _cor2.stderr, 'cohere: what fails is told on one line')
_co.remove(_cof); ok(len(_co.missing(_cof)) == 3 and tr.model_path(_cof) is not None, 'cohere: removed, Whisper kept')
import threading as _th
stop_ = _th.Event(); stop_.set()
try:
    tr.transcribe(sound, tr.model_path(model_dir / 'models'), cancel=stop_, work_dir=wdir); ok(False, 'cancel')
except tr.Cancelled:
    ok(True, 'transcription: can be stopped')
try:
    tr.transcribe(wdir / 'missing.wav', tr.model_path(model_dir / 'models'), work_dir=wdir); ok(False, 'missing')
except tr.TranscriptionError:
    ok(True, 'transcription: a missing file is an error')
del os.environ['CARNET_WHISPER']

ts_a = Database(tmp / 'ts_a' / 'carnet.db'); ts_b = Database(tmp / 'ts_b' / 'carnet.db')
tp = ts_a.save_project(Project(None, 'Interviews'))
tm = _Media(None, tp.id, 'audio', 'Sons/ZOOM0001.WAV', 'ZOOM0001.WAV', 10, 'k', '', '2026-12-02T10:00:00')
ts_a.save_media(tm)
said = Transcript(None, tp.id, tm.uuid, 'fr'); said.set_parts(parts_)
ts_a.save_transcript(said)
ok(said.uuid == transcript_uuid(tm.uuid) != tm.uuid and ts_a.transcript(tm.uuid).parts() == parts_ and ts_a.transcribed(tp.id) == {tm.uuid}, 'transcripts saved, found by media')
ok(said.text == "Bonjour, merci de me recevoir. C'est la première fois.", 'transcript text')
from carnet.search_index import SearchIndex
ok([h.uuid for h in SearchIndex(ts_a).search('premiere fois')] == [tm.uuid], 'transcripts found by the global search (the media)')
ts_shared = Path(tempfile.mkdtemp())
sync.synchronize(ts_a, ts_shared); sync.synchronize(ts_b, ts_shared)
got_b = ts_b.transcript(tm.uuid)
ok(got_b is not None and got_b.parts() == parts_ and got_b.language == 'fr', 'transcripts synchronised')
zip_ts = tmp / 'ts.zip'; backup.export_backup(ts_a, zip_ts)
ts_c = Database(tmp / 'ts_c' / 'carnet.db'); backup.import_backup(ts_c, zip_ts)
ok(ts_c.transcript(tm.uuid) is not None and ts_c.transcript(tm.uuid).parts() == parts_, 'transcripts in backups')
ts_a.forget_media([ts_a.media(tp.id)[0].id])
ok(ts_a.transcript(tm.uuid) is None and ts_a.deleted_at(said.uuid), 'removing a media removes its transcript')
sync.synchronize(ts_a, ts_shared); sync.synchronize(ts_b, ts_shared)
ok(ts_b.transcript(tm.uuid) is None and ts_b.media(ts_b.list_projects()[0].id) == [], 'and on the other computer too')
bad = Transcript(None, tp.id, 'x', segments='[[0, 10, "ok"], ["a", 2, "no"], 5]')
ok(bad.parts() == [(0, 10, 'ok')] and Transcript(None, 1, 'y', segments='{').parts() == [], 'malformed segments ignored')
# reminders in GNOME's calendar
rem_item = AgendaItem(None, 1, EVENT, 'RDV', '2026-12-03', '09:00', uuid='r1', updated_at='2026-12-02T10:00:00.000Z')
rem = cx.entry(rem_item, 'P', 15)
ok('TRIGGER:-PT15M' in rem.text and rem.component().index('X-CARNET-HASH') < rem.component().index('BEGIN:VALARM') and rem.digest != cx.entry(rem_item, 'P').digest, 'calendar: reminder before the event, hash outside the alarm, part of the digest')
ok('TRIGGER:-PT360M' in cx.entry(AgendaItem(None, 1, EVENT, 'Jour', '2026-12-03', uuid='r2'), 'P', 15).text and 'VALARM' not in cx.entry(AgendaItem(None, 1, TASK, 'T', '2026-12-03', uuid='r3'), 'P', 15).text, 'calendar: whole day events remind the evening before, tasks never')
cal_db.set_setting('calendar_reminder', '30'); ok(cx.reminder_setting(cal_db) == 30, 'calendar: reminder setting'); cal_db.set_setting('calendar_reminder', '')
ok(cx.reminder_setting(cal_db) is None, 'calendar: no reminder by default')

# translation of transcripts (llama.cpp)
from carnet import translation as tl
pr = tl.prompt(['Привіт.', 'Дякую!'], 'uk', 'fr')
ok('from Ukrainian into French' in pr and '1. Привіт.\n2. Дякую!' in pr and 'turn>' not in pr, 'translation: numbered request')
ok(tl.parse_answer('1. Bonjour.\n\n3) Merci !\n2. Hors limite\n9. trop', 3) == ['Bonjour.', 'Hors limite', 'Merci !'], 'translation: answers read by number')
ok(tl.parse_answer('1. Bonjour.', 2) == ['Bonjour.', None], 'translation: a missing line is None')
from carnet import gemma as _gm
gg = wdir / 'data' / 'models'; (gg / _gm.MODEL.name).write_bytes(b'GGUF' + b'\0' * 8); ggno = _gm.find(gg); (gg / _gm.EYES.name).write_bytes(b'GGUF')
ok(ggno is None and _gm.find(gg) == gg / _gm.MODEL.name and _gm.find(wdir) is None, 'gemma: there once its two files are')
import re as _tre
def _tlfake(model, request, image, cancel, **options):
    assert image is None and options['max_tokens'] > 64
    return '\n'.join(f'{n}. FR:{t}' for n, t in _tre.findall(r'^(\d+)\. (.*)$', request, _tre.M) if n != '2')
_tlreal, _gm.ask = _gm.ask, _tlfake
texts_ = [f'line {i}' for i in range(15)]
marks_ = []
out_ = tl.translate(texts_, 'en', 'fr', _gm.find(gg), marks_.append)
_gm.ask = _tlreal
ok(out_[0] == 'FR:line 0' and out_[1] == 'line 1' and out_[13] == 'line 13' and out_[14] == 'FR:line 14' and marks_ == [0.5, 1.0], 'translation: by batches, a skipped line stays original')
os.environ['LANGUAGE'] = 'fr:en'; ok(tl.user_language() == 'fr', 'translation: the reader language comes from the locale')
ts_t = Database(tmp / 'ts_t' / 'carnet.db'); tpp = ts_t.save_project(Project(None, 'Lviv'))
tmm = _Media(None, tpp.id, 'audio', 'a.wav', 'a.wav', 1, 'k', '', '2026-12-02T10:00:00'); ts_t.save_media(tmm)
st = Transcript(None, tpp.id, tmm.uuid, 'uk'); st.set_parts([(0, 1000, 'Привіт.'), (1000, 2000, 'Дякую!')])
st.set_translation('fr', ['Bonjour.', 'Merci !']); ts_t.save_transcript(st)
ok(ts_t.transcript(tmm.uuid).translated() == ('fr', ['Bonjour.', 'Merci !']), 'translation stored beside the transcript')
bad_t = Transcript(None, 1, 'x'); bad_t.set_parts([(0, 1, 'a')]); bad_t.set_translation('fr', ['a', 'b'])
ok(bad_t.translated() is None, 'a translation that does not match the segments is ignored')
ok([h.uuid for h in SearchIndex(ts_t).search('merci')] == [tmm.uuid], 'translations found by the global search')
ts_t2 = Database(tmp / 'ts_t2' / 'carnet.db'); ts_sh = Path(tempfile.mkdtemp())
sync.synchronize(ts_t, ts_sh); sync.synchronize(ts_t2, ts_sh)
ok(ts_t2.transcript(tmm.uuid).translated() == ('fr', ['Bonjour.', 'Merci !']), 'translations synchronised')
zt = tmp / 'tst.zip'; backup.export_backup(ts_t, zt); ts_t3 = Database(tmp / 'ts_t3' / 'carnet.db'); backup.import_backup(ts_t3, zt)
ok(ts_t3.transcript(tmm.uuid).translated() == ('fr', ['Bonjour.', 'Merci !']), 'translations in backups')
# delivery: developed JPEGs found back, numbered, captioned
from carnet import delivery as dv
from carnet.db import REJECTED
import gi; gi.require_version('GdkPixbuf', '2.0')
from gi.repository import GdkPixbuf
dev = Path(tempfile.mkdtemp())
def jpeg(path, xmp=''):
    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 64, 48); pb.fill(0x806040ff)
    ok_, data = pb.save_to_bufferv('jpeg', [], [])
    data = bytes(data)
    if xmp:
        packet = dv.XMP_HEADER + ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description ' + xmp + '/></rdf:RDF></x:xmpmeta><?xpacket end="w"?>').encode()
        data = data[:2] + b'\xff\xe1' + (len(packet) + 2).to_bytes(2, 'big') + packet + data[2:]
    path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data)
raw_a = _Media(None, 1, 'photo', 'P/DSC_0042.NEF', 'DSC_0042.NEF', 1, 'a', '', '2026-11-16T10:56:49', camera='Nikon Z 6', rating=5, uuid='ra')
raw_b = _Media(None, 1, 'photo', 'P/DSC_0043.NEF', 'DSC_0043.NEF', 1, 'b', '', '2026-11-16T11:00:00', camera='Nikon Z 6', rating=2, label='red', uuid='rb')
raw_c = _Media(None, 1, 'photo', 'Q/DSC_0042.NEF', 'DSC_0042.NEF', 1, 'c', '', '2026-11-20T08:00:00', camera='Nikon Z 6', rating=REJECTED, uuid='rc')
jpeg(dev / 'dt' / 'DSC_0042.jpg', 'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" photoshop:DateCreated="2026-11-16T10:56:49+01:00"')
jpeg(dev / 'dt' / 'DSC_0042_01.jpg', 'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" photoshop:DateCreated="2026-11-16T10:56:49"')
jpeg(dev / 'lr' / 'Reportage-007.jpg', 'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" crs:RawFileName="DSC_0043.NEF"')
jpeg(dev / 'dt' / 'DSC_00420.jpg'); jpeg(dev / '.hidden' / 'DSC_0043.jpg'); jpeg(dev / 'other.jpg')
ex_ = dv.read_exported(dev / 'lr' / 'Reportage-007.jpg')
ok(ex_.sources == ['DSC_0043.NEF'] and dv.read_exported(dev / 'dt' / 'DSC_0042.jpg').captured_at == '2026-11-16T10:56:49', 'delivery: RAW name and date read in the exported JPEG')
ok(dv._named_after('dsc_0042-2', 'dsc_0042') and dv._named_after('dsc_0042 (copie 2)', 'dsc_0042') and not dv._named_after('dsc_00420', 'dsc_0042'), 'delivery: copies named after their RAW, not longer numbers')
found_ = dv.find_developed([raw_a, raw_b, raw_c], dev)
ok(sorted(found_) == ['ra', 'rb'] and sorted(p.name for p in found_['ra']) == ['DSC_0042.jpg', 'DSC_0042_01.jpg'] and [p.name for p in found_['rb']] == ['Reportage-007.jpg'], 'delivery: by name and date (two cards with a DSC_0042 told apart), by the name the editor wrote, hidden folders skipped')
sel = dv.Selection(3)
ok(sel.wants(raw_a) and not sel.wants(raw_b) and dv.Selection(2, ('red',)).wants(raw_b) and not dv.Selection(3, ('red',)).wants(raw_b) and dv.Selection(0, ('red',)).wants(raw_b) and not dv.Selection(0, ('red',)).wants(raw_a) and not dv.Selection().wants(raw_c), 'delivery: chosen by stars and colour label, never the rejected')
items_ = dv.delivery_names([(raw_b, found_['rb'][0])] + [(raw_a, p) for p in sorted(found_['ra'])])
ok([i.name for i in items_] == ['01a_DSC_0042.jpg', '01b_DSC_0042_01.jpg', '02_Reportage-007.jpg'], 'delivery: numbered in shooting order, versions lettered')
raw_a.caption = 'Un orpailleur, "puits" n°12'
csv_ = dv.captions_csv(items_, {}, '© E. B.', {'file': 'Fichier'})
ok(csv_.splitlines()[0].startswith('Fichier,caption') and '"Un orpailleur, ""puits"" n°12"' in csv_ and 'DSC_0042.NEF' in csv_, 'delivery: CSV of captions')
written_ = []
out_dir = Path(tempfile.mkdtemp())
made_ = dv.deliver(items_, out_dir / 'Sahel.zip', csv_, lambda i, c: written_.append(c.name), as_zip=True)
with zipfile.ZipFile(made_) as z_:
    ok(made_.name == 'Sahel.zip' and sorted(z_.namelist()) == ['Sahel/01a_DSC_0042.jpg', 'Sahel/01b_DSC_0042_01.jpg', 'Sahel/02_Reportage-007.jpg', 'Sahel/captions.csv'] and len(written_) == 3, 'delivery: zip with the photos and captions, metadata written in each copy')
ok(sorted(p.name for p in out_dir.iterdir()) == ['Sahel.zip'], 'delivery: nothing left beside the zip')
(out_dir / 'Mine').mkdir(); (out_dir / 'Mine' / 'keep.txt').write_text('x')
dv.deliver(items_, out_dir / 'Mine', csv_, lambda i, c: None)
ok((out_dir / 'Mine' / 'keep.txt').exists() and (out_dir / 'Mine' / '02_Reportage-007.jpg').exists(), 'delivery: into a folder, the files already there are kept')
ok((dev / 'dt' / 'DSC_0042.jpg').read_bytes()[:2] == b'\xff\xd8', 'delivery: the exported files are untouched')

# PDF to offer the reportage
from carnet import pitch as pt
from carnet.richtext import load as _load
pdf_ = out_dir / 'pitch.pdf'
pages_ = pt.write_pitch(pdf_, pt.Pitch('Sahel', 'Niger · Décembre 2026', 'Résumé ' * 300, None, [pt.Photo(dev / 'dt' / 'DSC_0042.jpg', 'Légende'), pt.Photo(dev / 'lr' / 'Reportage-007.jpg'), pt.Photo(dev / 'missing.jpg')], 'E. B.', 'eb@example.org', {'byline': 'Par %s'}))
ok(pages_ == 5 and pdf_.read_bytes()[:5] == b'%PDF-' and b'/DCTDecode' in pdf_.read_bytes(), f'pitch: full page cover, the text on pages of its own (line by line), photos (two lengthwise on a page, unreadable ones left out); photos kept as JPEG ({pages_})')
pages_ = pt.write_pitch(out_dir / 'pitch2.pdf', pt.Pitch('Sahel', '', 'Court.', None, [pt.Photo(dev / 'dt' / 'DSC_0042.jpg', 'Légende'), pt.Photo(dev / 'lr' / 'Reportage-007.jpg')], page=pt.LANDSCAPE, cover_style=pt.HALF, captions=pt.PAGE, contact_sheet=True))
ok(pages_ == 6, f'pitch: landscape, text page, one photo a page, captions page, contact sheet ({pages_})')
ok(pt.text_markup('## Titre\n\nUn **mot** & _autre_ ==clé==\n- un\n- deux\n1. a\n2. b\n> cité') == ['<span size="larger" weight="bold">Titre</span>', '', 'Un <b>mot</b> &amp; <i>autre</i> <span background="#fbe9a6">clé</span>', '•  un', '•  deux', '1.  a', '2.  b', '<i>    cité</i>'], 'pitch: rich text as Pango markup')
ok(pt.write_pitch(out_dir / 'short.pdf', pt.Pitch('Court', '', '**Bref.**', None, [pt.Photo(dev / 'dt' / 'DSC_0042.jpg')], cover_style=pt.HALF)) == 2, 'pitch: a short text stays on a half page cover')
# its preview: the very pages of the file, small
_pvland, _pvup = out_dir / 'land.jpg', out_dir / 'up.jpg'
for _pvp, _pvs in ((_pvland, '900x600'), (_pvup, '600x900')):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'color=c=orange:s={_pvs}', '-frames:v', '1', str(_pvp)], check=True)
_pvwrong = []
for _pvpage in (pt.PORTRAIT, pt.LANDSCAPE):
    for _pvcover in (pt.FULL, pt.HALF):
        for _pvcap in (pt.UNDER, pt.PAGE):
            _pvpitch = pt.Pitch('Sahel', 'Décembre 2026', '**Lead** ' * 40 + '\n\n' + 'Un texte assez long. ' * 250, None, [pt.Photo(p, 'Une légende un peu longue ' * 9) for p in (_pvland, _pvland, _pvup, _pvup, _pvland)] + [pt.Photo(dev / 'missing.jpg')], page=_pvpage, cover_style=_pvcover, captions=_pvcap, contact_sheet=True)
            _pvpages = pt.preview(_pvpitch, {}, 300)
            if len(_pvpages) != pt.write_pitch(out_dir / 'same.pdf', _pvpitch) or {max(p.width, p.height) for p in _pvpages} != {300}:
                _pvwrong.append((_pvpage, _pvcover, _pvcap))
ok(not _pvwrong, f'pitch preview: as many pages as the file, for every layout ({_pvwrong})')
_pvkinds = [(p.kind, p.numbers) for p in _pvpages]
ok(_pvkinds[0] == (pt.COVER, ()) and [n for k, n in _pvkinds if k == pt.PHOTOS] == [(1,), (2,), (3, 4), (5,)] and [k for k, _n in _pvkinds[-2:]] == [pt.CAPTIONS, pt.SHEET], f'pitch preview: each page says what it is, upright photos share a lengthwise page ({_pvkinds})')
_pvsheets = [[p.kind for p in pt.preview(pt.Pitch('Sahel', photos=[pt.Photo(_pvland)] * n, page=pt.LANDSCAPE, contact_sheet=True), {}, 300)].count(pt.SHEET) for n in (20, 21, 40, 41)]
ok(_pvsheets == [1, 2, 2, 3], f'pitch: four rows of five photos on each lengthwise contact sheet ({_pvsheets})')
ok(pt.preview(_pvpitch, {}, 300, lambda: True) == [], 'pitch preview: stopped when its window is closed')
# the lines of the text as typed: a return, then empty lines
def _pvlines(text, page, cover):
    p = pt.preview(pt.Pitch('Sahel', summary=text, photos=[pt.Photo(_pvland)], page=page, cover_style=cover), {}, 842)
    p = p[0] if cover == pt.HALF and page == pt.PORTRAIT else p[1]
    rows = [any(p.pixels[y * p.stride + x * 4] < 128 for x in range(p.width)) for y in range(p.height - 60)]
    return max(y for y, dark in enumerate(rows) if dark)
for _pvpage, _pvcover in ((pt.PORTRAIT, pt.FULL), (pt.LANDSCAPE, pt.FULL), (pt.PORTRAIT, pt.HALF)):
    _pvends = [_pvlines(t, _pvpage, _pvcover) for t in ('Un Deux', 'Un\nDeux', 'Un\n\nDeux', 'Un\n\n\nDeux')]
    ok(_pvends[0] + 8 < _pvends[1] and abs(_pvends[2] - _pvends[1] - pt.BLANK_LINE) < 2 and abs(_pvends[3] - _pvends[2] - pt.BLANK_LINE) < 2, f'pitch: returns and empty lines are kept, {_pvpage}, {_pvcover} ({_pvends})')
# delivered copies lose the photographer's stars and colour labels
from carnet import xmp as _xmp
_gx = _xmp.gexiv2()
if _gx is not None:
    sorted_ = out_dir / 'sorted.jpg'; jpeg(sorted_)
    md_ = _gx.Metadata(); md_.open_path(str(sorted_))
    for tag_, value_ in (('Xmp.xmp.Rating', '5'), ('Xmp.xmp.Label', 'Green'), ('Exif.Image.Rating', '5'), ('Exif.Image.RatingPercent', '99'), ('Xmp.dc.title', 'kept')):
        md_.try_set_tag_string(tag_, value_) if hasattr(md_, 'try_set_tag_string') else md_.set_tag_string(tag_, value_)
    md_.save_file(str(sorted_))
    _xmp.strip_sorting(sorted_)
    md_ = _gx.Metadata(); md_.open_path(str(sorted_))
    ok(not any(md_.has_tag(t) for t in _xmp.SORTING_TAGS if not t.startswith(('Xmp.darktable', 'Xmp.MicrosoftPhoto'))) and md_.has_tag('Xmp.dc.title'), 'delivery: stars and colour labels removed, the rest kept')
import threading
# cloud: encrypted copies on a server (a local folder here)
from carnet import cloud as cl
k1 = cl.Keys.derive('une longue phrase', b'0' * 16, n=2 ** 10)
big = os.urandom(cl.CHUNK * 2 + 5)
sealed = k1.seal(big)
ok(len(sealed) == cl.sealed_size(len(big)) and k1.open(sealed) == big and k1.open(k1.seal(b'')) == b'', 'cloud: sealed in chunks and opened back, sizes known in advance')
for bad_, what_ in ((sealed[:-1], 'cut'), (sealed[:40] + bytes([sealed[40] ^ 1]) + sealed[41:], 'changed'), (cl.Keys.derive('autre phrase!!', b'0' * 16, n=2 ** 10), 'key')):
    try:
        (bad_.open(sealed) if what_ == 'key' else k1.open(bad_)); ok(False, 'cloud: ' + what_)
    except cl.CloudError:
        pass
ok(True, 'cloud: a cut, changed or foreign file is refused')
ok(k1.name('media/a.wav') == k1.name('media/a.wav') != k1.name('media/b.wav') and 'wav' not in k1.name('media/a.wav'), 'cloud: names replaced by keyed digests')
ok(cl.make_uri('sftp', 'example.org', 2222, 'moi@x', '/home/moi/sauvegardes/') == 'sftp://moi%40x@example.org:2222/home/moi/sauvegardes' and cl.make_uri('davs', '::1') == 'davs://[::1]/', 'cloud: server addresses')
srv_ = Path(tempfile.mkdtemp()); med_ = Path(tempfile.mkdtemp())
(med_ / 'son.wav').write_bytes(os.urandom(3000)); (med_ / 'film.mov').write_bytes(os.urandom(cl.CHUNK + 10)); (med_ / 'p.zip').write_bytes(b'PK zip')
def items_():
    return [cl.Item('v', med_ / 'film.mov', 'media/film.mov', 'video', cl.CHUNK + 10, cl.signature_of(med_ / 'film.mov')),
            cl.Item('a', med_ / 'son.wav', 'media/Sons/son.wav', 'audio', 3000, cl.signature_of(med_ / 'son.wav')),
            cl.Item('project', med_ / 'p.zip', 'project.zip', 'project', 6, '2026-12-02T10:00:00.000Z')]
dest_ = cl.Destination('d1', 'test', srv_.as_uri(), True)
keys_ = cl.open_keys(dest_, 'une longue phrase', create=True)
order_ = []
rep_ = cl.send_project(dest_, keys_, cl.Manifest('ab' * 16, 'Sahel', '2026'), items_(), progress=lambda k, n: order_.append(k) if k not in order_ else None)
ok(rep_.sent == ['project', 'a', 'v'] and order_ == ['project', 'a', 'v'] and not rep_.failed, 'cloud: the project first, then the interviews, the videos last')
names_ = sorted(p.name for p in (srv_ / 'Carnet' / ('ab' * 16) / 'data').iterdir())
ok(len(names_) == 3 and not any('wav' in n or 'mov' in n or n.startswith('.') for n in names_) and b'Sahel' not in (srv_ / 'Carnet' / ('ab' * 16) / 'manifest').read_bytes(), 'cloud: nothing readable on the server, no part file left')
ok(cl.send_project(dest_, keys_, cl.Manifest('ab' * 16, 'Sahel'), items_()).sent == [], 'cloud: what is there is not sent again')
time.sleep(1.1); (med_ / 'son.wav').write_bytes(os.urandom(3001))
ok(cl.send_project(dest_, keys_, cl.Manifest('ab' * 16, 'Sahel'), items_()).sent == ['a'], 'cloud: a changed file is sent again')
try:
    cl.open_keys(dest_, 'mauvaise phrase'); ok(False, 'wrong')
except cl.CloudError:
    ok(True, 'cloud: a wrong passphrase is refused')
other_ = cl.Destination('d2', 'second computer', srv_.as_uri(), True)
k2_ = cl.open_keys(other_, 'une longue phrase')
listed_ = cl.list_projects(other_, k2_)
ok([(m.title, len(m.files)) for m in listed_] == [('Sahel', 3)], 'cloud: another computer with the passphrase sees the project')
back_ = Path(tempfile.mkdtemp())
failed_ = cl.fetch_project(other_, k2_, listed_[0], back_ / 'p.zip', back_ / 'm')
ok(not failed_ and (back_ / 'p.zip').read_bytes() == b'PK zip' and (back_ / 'm' / 'Sons' / 'son.wav').read_bytes() == (med_ / 'son.wav').read_bytes() and (back_ / 'm' / 'film.mov').stat().st_size == cl.CHUNK + 10, 'cloud: a project brought back whole')
(back_ / 'm' / 'film.mov').write_bytes(b'mine')
cl.fetch_project(other_, k2_, listed_[0], back_ / 'p2.zip', back_ / 'm')
ok((back_ / 'm' / 'film.mov').read_bytes() == b'mine', 'cloud: files already there are kept')
stop_ = threading.Event(); stop_.set()
ok(cl.send_project(dest_, keys_, cl.Manifest('cd' * 16, 'X'), items_(), stop_).sent == [], 'cloud: stopped, nothing sent')
plain_ = cl.Destination('d3', 'plain', Path(tempfile.mkdtemp()).as_uri(), False)
ok(cl.open_keys(plain_, '') is None and cl.send_project(plain_, None, cl.Manifest('ef' * 16, 'P'), items_()).sent == ['project', 'a', 'v'], 'cloud: a server without encryption')
# checking what a server holds: one listing a folder, nothing downloaded
_ck = cl.check_project(dest_, keys_, 'ab' * 16)
ok(_ck.checked == 3 and not _ck.bad, f'cloud check: every file there, at its size ({_ck})')
_data = srv_ / 'Carnet' / ('ab' * 16) / 'data'
_man = cl.read_manifest(dest_.root.get_child('ab' * 16), 'ab' * 16, keys_)
(_data / _man.files['a']['remote'].split('/')[-1]).unlink()
_vf = _data / _man.files['v']['remote'].split('/')[-1]
_vf.write_bytes(_vf.read_bytes()[:-5])
_ck = cl.check_project(dest_, keys_, 'ab' * 16)
ok(_ck.missing == ['a'] and _ck.wrong == ['v'] and set(cl.read_manifest(dest_.root.get_child('ab' * 16), 'ab' * 16, keys_).files) == {'project'}, f'cloud check: missing and cut files found, out of the manifest ({_ck})')
ok(sorted(cl.send_project(dest_, keys_, cl.Manifest('ab' * 16, 'Sahel'), items_()).sent) == ['a', 'v'] and not cl.check_project(dest_, keys_, 'ab' * 16).bad, 'cloud check: what was missing is sent again')
_pk = cl.check_project(plain_, None, 'ef' * 16)
(Path(plain_.root.get_path()) / ('ef' * 16) / 'media' / 'Sons' / 'son.wav').unlink()
ok(_pk.checked == 3 and cl.check_project(plain_, None, 'ef' * 16).missing == ['a'] and cl.send_project(plain_, None, cl.Manifest('ef' * 16, 'P'), items_()).sent == ['a'], 'cloud check: a mirror too, by its paths; the missing file sent again')
ok(cl.check_project(plain_, None, 'nothing' * 4).checked == 0, 'cloud check: a project the server does not hold')
# over SSH, the content of each file sent is checked by the server's
# sha256sum before the file gets its name (only the sum comes back)
import hashlib
from gi.repository import Gio as _Gio
ok(cl.ssh_sum_command(_Gio.File.new_for_uri("sftp://moi@example.org:2222/home/moi/l'été/.a b.part")) == ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-p', '2222', '-l', 'moi', '--', 'example.org', "sha256sum -- '/home/moi/l'\"'\"'été/.a b.part'"], 'cloud sums: the ssh command, user, port and quoted path')
try:
    cl.ssh_sum_command(_Gio.File.new_for_uri('file:///tmp/x')); ok(False, 'ssh on a local file')
except cl.SumUnavailable:
    ok(cl.sum_check(plain_) is None and isinstance(cl.sum_check(cl.Destination('s', 's', 'sftp://h/x', False)), cl.SumCheck), 'cloud sums: over SSH only')
_orig = (cl.sum_check, cl.remote_sha256)
_calls = []
def _true_sum(f, c=None):
    _calls.append(f.get_basename()); return hashlib.sha256(Path(f.get_path()).read_bytes()).hexdigest()
cl.sum_check = lambda d: cl.SumCheck()
try:
    cl.remote_sha256 = _true_sum
    for _d, _k, _pr in ((plain_, None, '78' * 16), (dest_, keys_, '79' * 16)):
        _calls.clear()
        _rs = cl.send_project(_d, _k, cl.Manifest(_pr, 'S'), items_())
        _fd = _d.root.get_child(_pr)
        _mf = cl.read_manifest(_fd, _pr, _k)
        ok(sorted(_rs.sent) == ['a', 'project', 'v'] and _rs.sums.checked == 3 and not _rs.sums.reason and all(c.endswith('.part') for c in _calls) and all(e['sha256'] == hashlib.sha256(Path(cl.entry_file(_fd, _mf, str(e['remote']), k, {}).get_path()).read_bytes()).hexdigest() for k, e in _mf.files.items()), f'cloud sums: each file compared before its name, its sum in the manifest ({"sealed" if _k else "plain"})')
    cl.remote_sha256 = lambda f, c=None: '0' * 64
    _rs = cl.send_project(plain_, None, cl.Manifest('7a' * 16, 'S'), items_())
    _fd = Path(plain_.root.get_path()) / ('7a' * 16)
    ok(_rs.sent == [] and 'arrived damaged' in _rs.failed.get('project', '') and not [p for p in _fd.rglob('*') if p.name.endswith('.part')] and not cl.read_manifest(plain_.root.get_child('7a' * 16), '7a' * 16, None).files, f'cloud sums: a damaged file never gets its name, left out of the manifest ({_rs.failed})')
    cl.remote_sha256 = _true_sum
    ok(sorted(cl.send_project(plain_, None, cl.Manifest('7a' * 16, 'S'), items_()).sent) == ['a', 'project', 'v'], 'cloud sums: the damaged files sent again at the next round')
    _calls.clear()
    def _no_key(f, c=None):
        _calls.append(f); raise cl.SumUnavailable('no key')
    cl.remote_sha256 = _no_key
    _rs = cl.send_project(plain_, None, cl.Manifest('7b' * 16, 'S'), items_())
    ok(sorted(_rs.sent) == ['a', 'project', 'v'] and len(_calls) == 1 and _rs.sums.reason == 'no key' and not any('sha256' in e for e in cl.read_manifest(plain_.root.get_child('7b' * 16), '7b' * 16, None).files.values()), 'cloud sums: no sum from the server, the size alone, ssh tried once a round')
finally:
    cl.sum_check, cl.remote_sha256 = _orig
# the ssh run for real, with a stand-in that runs the command here
_bin = Path(tempfile.mkdtemp()); _ssh = _bin / 'ssh'
_path0 = os.environ.get('PATH', '')
os.environ['PATH'] = f'{_bin}:{_path0}'
try:
    _ssh.write_text('#!/bin/sh\nfor a; do last="$a"; done\nexec sh -c "$last"\n'); _ssh.chmod(0o755)
    _sf = med_ / "l'été.bin"; _sf.write_bytes(os.urandom(5000))
    _uri = _Gio.File.new_for_uri('sftp://h' + _Gio.File.new_for_path(str(_sf)).get_uri()[len('file://'):])
    ok(cl.remote_sha256(_uri) == hashlib.sha256(_sf.read_bytes()).hexdigest(), 'cloud sums: the sum computed by the server comes back')
    for _code, _said, _want in ((255, 'Permission denied (publickey).', 'Permission denied (publickey).'), (127, 'sha256sum: not found', 'sha256sum')):
        _ssh.write_text(f'#!/bin/sh\necho "{_said}" >&2\nexit {_code}\n')
        try:
            cl.remote_sha256(_uri); ok(False, f'ssh {_code}')
        except cl.SumUnavailable as _why:
            ok(_want in str(_why), f'cloud sums: told why the server cannot ({_why})')
finally:
    os.environ['PATH'] = _path0
# a damaged manifest on the server: never read as empty in silence, set
# aside by the sending (all is sent again), skipped by the list
for _d, _k, _pr, _junk in ((dest_, keys_, '12' * 16, b'[]'), (plain_, None, '34' * 16, b'{"files": {')):
    cl.send_project(_d, _k, cl.Manifest(_pr, 'Damaged'), items_())
    _mf = Path(_d.root.get_path()) / _pr / 'manifest'; _mf.write_bytes(_junk)
    try:
        cl.read_manifest(_d.root.get_child(_pr), _pr, _k); ok(False, 'damaged manifest read')
    except cl.ManifestDamaged:
        pass
    ok(_pr not in [m.project for m in cl.list_projects(_d, _k)], 'cloud: a damaged manifest is left out of the list')
    _rp = cl.send_project(_d, _k, cl.Manifest(_pr, 'Damaged'), items_())
    ok(sorted(_rp.sent) == ['a', 'project', 'v'] and any(x.name.startswith('manifest.bad-') for x in _mf.parent.iterdir()) and len(cl.read_manifest(_d.root.get_child(_pr), _pr, _k).files) == 3, f'cloud: a damaged manifest ({_junk!r}) set aside, all sent again')
    _mf.write_bytes(_junk)
    ok(cl.check_project(_d, _k, _pr).checked == 0, 'cloud check: a damaged manifest set aside too')
# Stop: even a write that blocks is interrupted (GIO cancellable)
from gi.repository import Gio
_cn = Gio.Cancellable(); _cn.cancel()
try:
    _rs = cl.send_project(dest_, keys_, cl.Manifest('56' * 16, 'X'), items_(), cancellable=_cn).sent
except cl.Cancelled:
    _rs = []
ok(_rs == [] and not (Path(dest_.root.get_path()) / ('56' * 16) / 'manifest').exists(), 'cloud: stopped through the cancellable, nothing sent')
_cn = Gio.Cancellable(); threading.Timer(0.3, _cn.cancel).start(); _t0 = time.monotonic()
try:
    cl.mount(Gio.File.new_for_uri('sftp://192.0.2.1/x'), _cn)
except cl.CloudError:
    pass
ok(time.monotonic() - _t0 < 5, 'cloud: a mount that hangs is given up when stopped')
class _Silent:
    """A server whose mounting never answers, even to its cancelling."""
    def get_uri_scheme(self): return 'sftp'
    def find_enclosing_mount(self, _c): raise GLib.Error('not mounted')
    def mount_enclosing_volume(self, *_a): pass
_mt = cl.MOUNT_TIMEOUT; cl.MOUNT_TIMEOUT = 0.3; _t0 = time.monotonic()
try:
    cl.mount(_Silent()); _how = 'returned'
except cl.Cancelled:
    _how = 'cancelled'
except cl.CloudError:
    _how = 'timeout'
ok(_how == 'timeout' and time.monotonic() - _t0 < 3, f'cloud: a server that never answers is given up after the time limit ({_how})')
_cn = Gio.Cancellable(); threading.Timer(0.2, _cn.cancel).start(); cl.MOUNT_TIMEOUT = 60; _t0 = time.monotonic()
try:
    cl.mount(_Silent(), _cn); _how = 'returned'
except cl.Cancelled:
    _how = 'cancelled'
except cl.CloudError:
    _how = 'other'
cl.MOUNT_TIMEOUT = _mt
_cn = Gio.Cancellable(); _cn.cancel(); _fb = Path(tempfile.mkdtemp())
try:
    cl.fetch_project(other_, k2_, listed_[0], _fb / 'p.zip', _fb / 'm', cancellable=_cn); _how = 'returned'
except cl.Cancelled:
    _how = 'cancelled'
ok(_how == 'cancelled' and not list(_fb.rglob('*.part')) and not (_fb / 'p.zip').exists(), f'cloud: bringing back a project stops at Stop, nothing half written ({_how})')
ok(cl.MANIFEST_GRACE <= 5, 'cloud: after Stop, the manifest gets a few seconds only')
ok(_how == 'cancelled' and time.monotonic() - _t0 < 3, f'cloud: a server that never answers is let go at Stop ({_how})')
th_ = cl.Throttle(1_000_000); t0_ = time.monotonic(); th_.spent(300_000, threading.Event())
ok(0.25 < time.monotonic() - t0_ < 0.6, 'cloud: speed limit')
cl.save_destinations(cal_db, [dest_, plain_])
ok([d.id for d in cl.load_destinations(cal_db)] == ['d1', 'd3'] and cl.load_destinations(cal_db)[1].encrypt is False, 'cloud: servers kept in the settings of this computer')
from carnet.cloud_service import Summary
sm_ = Summary(10, 1000, 7, 600, 1)
ok(sm_.todo_files == 3 and sm_.todo_bytes == 400 and sm_.fraction == 0.6 and Summary(0, 0, 0, 0).fraction == 1.0 and Summary(1, 0, 0, 0).fraction == 0.0, 'cloud: what is here, what the server has, what is left')
from carnet.search_index import snippet_markup
ok(snippet_markup('…règle, \x02ignorez\x03-la & <b>') == '…règle, <b>ignorez</b>-la &amp; &lt;b&gt;', 'search: matched words in bold, the rest escaped')
from carnet.xmp import split_place
ok(split_place('Kalsaka, Burkina Faso') == ('Kalsaka', 'Burkina Faso') and split_place('Agadez (Niger)') == ('Agadez', 'Niger') and split_place('Sahel') == ('Sahel', ''), 'delivery: city and country of a place')
# cloud mirror: readable on the server, and found by another computer
mir_root = Path(plain_.uri[len('file://'):])
mir_proj = mir_root / 'Carnet' / ('ef' * 16)
ok((mir_proj / 'media' / 'Sons' / 'son.wav').read_bytes() == (med_ / 'son.wav').read_bytes() and (mir_proj / 'media' / 'film.mov').exists() and (mir_proj / 'project.zip').read_bytes() == b'PK zip' and not (mir_proj / 'data').exists(), 'cloud mirror: the files with their own folders and names')
ok(b'"title"' in (mir_proj / 'manifest').read_bytes(), 'cloud mirror: a readable manifest')
back2_ = Path(tempfile.mkdtemp())
ok(not cl.fetch_project(plain_, None, cl.list_projects(plain_, None)[0], back2_ / 'p.zip', back2_ / 'm') and (back2_ / 'm' / 'Sons' / 'son.wav').exists(), 'cloud mirror: brought back too')
from carnet.cloud_service import CloudService
class _App:
    pass
home_ = Database(tmp / 'home' / 'carnet.db')
home_p = home_.save_project(Project(None, 'Mirrored'))
mirror_dir = Path(tempfile.mkdtemp()); (mirror_dir / 'Carnet' / home_p.uuid / 'media').mkdir(parents=True)
_app = _App(); _app.db = home_
svc_ = CloudService(_app)
cl.save_destinations(home_, [cl.Destination('m1', 'NAS', 'sftp://nas/x', False)])
ok(svc_.set_mirror_folder(svc_.destinations()[0], str(mirror_dir)) == 1 and home_.media_root(home_p.uuid) == str(mirror_dir / 'Carnet' / home_p.uuid / 'media'), 'cloud mirror: media found on the home computer without anything to do')
own_ = Path(tempfile.mkdtemp()); other_p = home_.save_project(Project(None, 'Own')); home_.set_media_root(other_p.uuid, str(own_)); (mirror_dir / 'Carnet' / other_p.uuid / 'media').mkdir(parents=True)
ok(svc_.link_mirrors() == 0 and home_.media_root(other_p.uuid) == str(own_), 'cloud mirror: a computer with its own media keeps them')
# what the synchronisation brings is written into this computer's own
# files, never into a mirror's (the other computer sends its own there)
_mm = _Media(None, home_p.id, 'photo', 'P/m.NEF', 'm.NEF', 1, 'mm1', '', '2026-12-02T10:00:00')
_mo = _Media(None, other_p.id, 'photo', 'P/o.NEF', 'o.NEF', 1, 'mo1', '', '2026-12-02T10:00:00')
home_.save_media([_mm, _mo])
ok(svc_.own_files({_mm.uuid, _mo.uuid, 'gone' * 8}) == {_mo.uuid} and svc_.in_mirror(mirror_dir / 'Carnet') and not svc_.in_mirror(own_), 'cloud mirror: what the synchronisation brings is never written into the mirror\'s files')
# the folder of a mirror over SSH, found on the other computer: its
# Carnet tells it beside its database, read there by the one adding it
import json as _js
from gi.repository import Gio as _Gio
ok(_js.loads((tmp / 'home' / cl.WHEREABOUTS).read_text()) == {'mirror': str(mirror_dir)}, 'mirror over SSH: a computer tells where its mirror is, beside its database')
_rh = Path(tempfile.mkdtemp()); _rhome = _Gio.File.new_for_path(str(_rh))
ok(cl.read_whereabouts(_rhome) == '', 'mirror over SSH: nothing told on a NAS without Carnet')
cl.write_whereabouts(_rh / '.local' / 'share' / 'carnet', '/srv/miroir/')
ok(cl.read_whereabouts(_rhome) == '/srv/miroir' and not list((_rh / '.local' / 'share' / 'carnet').glob('*.part')), 'mirror over SSH: the folder told by an installed Carnet')
_fh = Path(tempfile.mkdtemp()); cl.write_whereabouts(_fh / '.var' / 'app' / cl.APP_ID / 'data' / 'carnet', '/home/e/Images/Carnet')
ok(cl.read_whereabouts(_Gio.File.new_for_path(str(_fh))) == '/home/e/Images/Carnet', 'mirror over SSH: the folder told by Carnet in Flatpak')
for _bad in (b'{"mirror": "Images/Carnet"}', b'{"mirror": "/home/e/../../etc"}', b'{"mirror": 3}', b'["/srv"]', b'not json', b'\xff\xfe'):
    (_rh / '.local' / 'share' / 'carnet' / cl.WHEREABOUTS).write_bytes(_bad)
    ok(cl.read_whereabouts(_rhome) == '', f'mirror over SSH: what is told is checked ({_bad!r})')
cl.write_whereabouts(_rh / '.local' / 'share' / 'carnet', '/srv/miroir')
_real_home = cl.remote_home
cl.remote_home = lambda server, cancellable=None: _rhome
ok(cl.find_mirror(_rhome) == ('/srv/miroir', True), 'mirror over SSH: the folder of the Carnet there, found alone')
cl.remote_home = lambda server, cancellable=None: _Gio.File.new_for_path(str(_fh / 'nas'))
ok(cl.find_mirror(_rhome) == (str(_fh / 'nas'), False), 'mirror over SSH: without Carnet there (a NAS), the home folder of the account')
cl.remote_home = lambda server, cancellable=None: None
ok(cl.find_mirror(_rhome) == ('', False), 'mirror over SSH: nothing known, the person says where')
cl.remote_home = _real_home
ok(cl.remote_home(_rhome) is None, 'mirror over SSH: a folder of this computer has no home on a server')
ok(cl.remote_path(_Gio.File.new_for_uri('sftp://moi@maison/home/m%C3%A9/Images')) == '/home/mé/Images' and cl.with_folder(cl.make_uri('sftp', 'maison', 0, 'moi'), '/home/mé/Mes images') == 'sftp://moi@maison/home/m%C3%A9/Mes%20images', 'mirror over SSH: the address with the folder found')
# a computer without a mirror of its own tells the folder of its media;
# what another computer sends there is found here as in a mirror
nb_ = Database(tmp / 'nomirror' / 'carnet.db'); nb_base = Path(tempfile.mkdtemp())
nb_.set_setting('default_media_base', str(nb_base))
class _A3: pass
_a3 = _A3(); _a3.db = nb_; nbs_ = CloudService(_a3)
nbp_ = nb_.save_project(Project(None, 'Carnet')); (nb_base / 'Carnet' / nbp_.uuid / 'media').mkdir(parents=True)
ok(nbs_.link_mirrors() == 1 and nb_.media_root(nbp_.uuid) == str(nb_base / 'Carnet' / nbp_.uuid / 'media') and _js.loads((tmp / 'nomirror' / cl.WHEREABOUTS).read_text()) == {'mirror': str(nb_base)}, 'mirror over SSH: sent into the folder of the media of a computer without a mirror, and found there')
ok(nbs_.in_mirror(nb_base / 'Carnet' / nbp_.uuid / 'media' / 'a.NEF') and not nbs_.in_mirror(nb_base / 'Carnet') and not nbs_.in_mirror(nb_base / 'Carnet' / 'DSC_1.NEF') and not nbs_.in_mirror(nb_base / 'Kherson'), 'mirror over SSH: the projects of that folder stay its own, even one titled Carnet')
cl.save_destinations(nb_, [cl.Destination('n1', 'NAS', 'sftp://nas/x', False)]); nbs_.set_mirror_folder(nbs_.destinations()[0], '/mnt/nas')
ok(_js.loads((tmp / 'nomirror' / cl.WHEREABOUTS).read_text()) == {'mirror': '/mnt/nas'}, 'mirror over SSH: a mirror given by the person is told first')
# what another computer sends into a mirror here is placed as this
# computer places its own media (its folders of each kind, its naming
# templates); the computer sending still checks the files, there
from gi.repository import Gio as _Gio2
from carnet.cloud_service import place_received
_px = Path(tempfile.mkdtemp()); _pv = Path(tempfile.mkdtemp()); _plap = Path(tempfile.mkdtemp())
_pdb = Database(tmp / 'placing' / 'carnet.db'); _pdb.set_setting('default_media_base', str(_px))
_pdb.set_setting('default_template_photo', 'Images/{year}/{name}{ext}'); _pdb.set_setting('default_folder_video', str(_pv))
_pp = _pdb.save_project(Project(None, 'Kherson'))
_pm1 = _Media(None, _pp.id, 'photo', 'P/DSC_1.NEF', 'DSC_1.NEF', 10, 'k1', '', '2026-12-01T10:00:00')
_pm2 = _Media(None, _pp.id, 'video', 'V/C0001.MP4', 'C0001.MP4', 20, 'k2', '', '2026-12-01T11:00:00')
_pdb.save_media([_pm1, _pm2])
(_plap / 'DSC_1.NEF').write_bytes(b'p' * 10); (_plap / 'DSC_1.NEF.xmp').write_bytes(b'<x/>'); (_plap / 'C0001.MP4').write_bytes(b'v' * 20)
def _pitems():
    return [cl.Item(_pm1.uuid, _plap / 'DSC_1.NEF', 'media/P/DSC_1.NEF', 'photo', (_plap / 'DSC_1.NEF').stat().st_size, cl.signature_of(_plap / 'DSC_1.NEF')),
            cl.Item(f'{_pm1.uuid}:DSC_1.NEF.xmp', _plap / 'DSC_1.NEF.xmp', 'media/P/DSC_1.NEF.xmp', 'sidecar', 4, cl.signature_of(_plap / 'DSC_1.NEF.xmp')),
            cl.Item(_pm2.uuid, _plap / 'C0001.MP4', 'media/V/C0001.MP4', 'video', 20, cl.signature_of(_plap / 'C0001.MP4'))]
_pdest = cl.Destination('px', 'Maison', _px.as_uri(), False)
ok(sorted(cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems()).sent) == sorted([_pm1.uuid, f'{_pm1.uuid}:DSC_1.NEF.xmp', _pm2.uuid]), 'placing: the other computer sends into the mirror')
_pplaced = place_received(_pdb, _px, _pp)
_pphoto = _px / 'Kherson' / 'Images' / '2026' / 'DSC_1.NEF'; _pvideo = _pv / 'Videos' / '2026-12-01' / 'C0001.MP4'
ok(sorted(_pplaced) == sorted([str(_pphoto), str(_pvideo)]) and _pphoto.read_bytes() == b'p' * 10 and (_pphoto.parent / 'DSC_1.NEF.xmp').read_bytes() == b'<x/>' and _pvideo.is_file() and not (_px / 'Carnet' / _pp.uuid / 'media' / 'P' / 'DSC_1.NEF').exists(), f'placing: in the folders and names of this computer ({_pplaced})')
ok(_pdb.media_root(_pp.uuid) == str(_px / 'Kherson') and _pdb.locate(_pm1, _pdb.kind_roots(_pp.uuid), _pdb.media_paths([_pm1])) == _pphoto and _pdb.locate(_pm2, _pdb.kind_roots(_pp.uuid), _pdb.media_paths([_pm2])) == _pvideo, 'placing: this computer finds them there')
ok(len(cl.read_placed_here(_px / 'Carnet' / _pp.uuid)) == 3 and place_received(_pdb, _px, _pp) == [], 'placing: written down, done once')
ok(not cl.check_project(_pdest, None, _pp.uuid).bad and cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems()).sent == [], 'placing: the computer sending checks them where they were placed, sends nothing again')
# a file is known to the nanosecond: two writes of one size in one second
# are two versions; what earlier versions noted to the second still holds
_sgf = Path(tempfile.mkdtemp()) / 'x.xmp'; _sgf.write_bytes(b'abcd'); _sg1 = cl.signature_of(_sgf)
os.utime(_sgf, ns=(_sgf.stat().st_atime_ns, _sgf.stat().st_mtime_ns + 1000)); _sg2 = cl.signature_of(_sgf)
_sgold = f'4:{_sgf.stat().st_mtime_ns // 1_000_000_000}'
ok(_sg1 != _sg2 and not cl.same_signature(_sg1, _sg2) and cl.same_signature(_sgold, _sg2) and not cl.same_signature(f'5:{_sgold[2:]}', _sg2) and not cl.same_signature(None, _sg2) and not cl.same_signature('2026-12-01T10:00:00.000Z', _sg2), 'cloud: a file known to the nanosecond, the notes of earlier versions still hold')
# placing stopped half way (a disk full, Carnet quitting): what was
# placed is known to this computer, nothing placed twice, no copy left
import carnet.cloud_service as _ics
_ix = Path(tempfile.mkdtemp()); _ilap = Path(tempfile.mkdtemp())
_idb = Database(tmp / 'interrupted' / 'carnet.db'); _idb.set_setting('default_media_base', str(_ix))
_ip = _idb.save_project(Project(None, 'Coupure'))
_ims = [_Media(None, _ip.id, 'photo', f'P/I{n}.NEF', f'I{n}.NEF', 3, f'i{n}', '', f'2026-12-01T10:00:0{n}') for n in range(3)]
_idb.save_media(_ims)
for n in range(3):
    (_ilap / f'I{n}.NEF').write_bytes(bytes([65 + n]) * 3)
_idest = cl.Destination('ix', 'M', _ix.as_uri(), False)
cl.send_project(_idest, None, cl.Manifest(_ip.uuid, 'Coupure'), [cl.Item(m.uuid, _ilap / f'I{n}.NEF', f'media/P/I{n}.NEF', 'photo', 3, cl.signature_of(_ilap / f'I{n}.NEF')) for n, m in enumerate(_ims)])
_imove, _icalls = _ics._move, []
def _ifull(source, target):
    _icalls.append(target)
    if len(_icalls) == 2:
        raise OSError('disk full')
    _imove(source, target)
_ics._move = _ifull
try:
    place_received(_idb, _ix, _ip); _iraised = False
except OSError:
    _iraised = True
finally:
    _ics._move = _imove
_iroots = _idb.kind_roots(_ip.uuid)
ok(_iraised and _idb.locate(_ims[0], _iroots, _idb.media_paths([_ims[0]])) == _icalls[0] and _icalls[0].is_file(), 'placing stopped: the file placed before is known here at once')
_iagain = place_received(_idb, _ix, _ip)
_iwhere = [_idb.locate(m, _iroots, _idb.media_paths([m])) for m in _ims]
_iall = [f for f in Path(_iroots['photo']).rglob('*.NEF')]
ok(len(_iagain) == 2 and all(w is not None and w.is_file() for w in _iwhere) and len(_iall) == 3 and not list((_ix / 'Carnet' / _ip.uuid / 'media').rglob('*.NEF')), f'placing stopped: the rest placed next time, each once ({_iall})')
(_ix / 'Carnet' / _ip.uuid / 'media' / 'P' / 'I0.NEF').write_bytes(_iwhere[0].read_bytes())
place_received(_idb, _ix, _ip)
ok(not (_ix / 'Carnet' / _ip.uuid / 'media' / 'P' / 'I0.NEF').exists() and _iwhere[0].is_file(), 'placing stopped: a copy left in the mirror once placed is removed')
# a sidecar made after its media was placed joins it there
(_plap / 'C0001.xmp').write_bytes(b'<v/>')
_pvside = cl.Item(f'{_pm2.uuid}:C0001.xmp', _plap / 'C0001.xmp', 'media/V/C0001.xmp', 'sidecar', 4, cl.signature_of(_plap / 'C0001.xmp'))
ok(cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [_pvside]).sent == [_pvside.key] and place_received(_pdb, _px, _pp) == [] and (_pvideo.with_suffix('.xmp')).read_bytes() == b'<v/>' and not (_px / 'Carnet' / _pp.uuid / 'media' / 'V' / 'C0001.xmp').exists() and cl.read_placed_here(_px / 'Carnet' / _pp.uuid).get(_pvside.key) == str(_pvideo.with_suffix('.xmp')), 'placing: a sidecar made after its media was placed joins it there')
(_plap / 'C0001.xmp').write_bytes(b'<v2/>')
ok(cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [cl.Item(_pvside.key, _plap / 'C0001.xmp', 'media/V/C0001.xmp', 'sidecar', 5, cl.signature_of(_plap / 'C0001.xmp'))]).sent == [_pvside.key] and _pvideo.with_suffix('.xmp').read_bytes() == b'<v2/>', 'placing: its next version goes straight there')
# a sidecar placed at home and changed there (a darktable history): the
# laptop writes Carnet's fields into that version, never replaces it
from carnet import xmp as _mx
_mtheirs = '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about="" xmlns:darktable="http://darktable.sf.net/" xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="1"><darktable:history><rdf:Seq><rdf:li darktable:operation="exposure"/></rdf:Seq></darktable:history></rdf:Description></rdf:RDF></x:xmpmeta>'
_mmerged = _mx.merge_sidecar_text(_mx.update_sidecar_text('', _mx.Fields(rating=4, caption='Pont')), _mtheirs)
_mmf = Path(tempfile.mkdtemp()) / 'm.xmp'; _mmf.write_text(_mmerged)
ok('exposure' in _mmerged and _mx.read_sidecar(_mmf).rating == 4 and _mx.read_sidecar(_mmf).caption == 'Pont', 'XMP: merged, the history of the other program and the fields of Carnet both kept')
_mside = _pvideo.with_suffix('.xmp')
def _mitem():
    return cl.Item(_pvside.key, _plap / 'C0001.xmp', 'media/V/C0001.xmp', 'sidecar', (_plap / 'C0001.xmp').stat().st_size, cl.signature_of(_plap / 'C0001.xmp'))
(_plap / 'C0001.xmp').write_text(_mx.update_sidecar_text('', _mx.Fields(rating=2)))
cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [_mitem()])
_mside.write_text(_mtheirs)
ok(not cl.check_project(_pdest, None, _pp.uuid).bad and cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [_mitem()]).sent == [], 'merge: a sidecar changed at home is not damaged, nothing sent over it')
(_plap / 'C0001.xmp').write_text(_mx.update_sidecar_text((_plap / 'C0001.xmp').read_text(), _mx.Fields(rating=4, caption='Pont')))
_mrep = cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [_mitem()])
_mhome = _mx.read_sidecar(_mside)
ok(_mrep.sent == [_pvside.key] and 'exposure' in _mside.read_text() and _mhome.rating == 4 and _mhome.caption == 'Pont' and 'exposure' in (_plap / 'C0001.xmp').read_text() and cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [_mitem()]).sent == [], f'merge: the laptop\'s fields written into the version of the house, its history kept, here too ({_mrep})')
(_plap / 'C0001.xmp').write_text(_mx.update_sidecar_text((_plap / 'C0001.xmp').read_text(), _mx.Fields(rating=5, caption='Pont')))
cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [_mitem()])
ok(_mx.read_sidecar(_mside).rating == 5 and 'exposure' in _mside.read_text(), 'merge: unchanged at home since, the new version simply replaces it')
_pphoto.with_suffix('.xmp').write_text(_mtheirs)
(_plap / 'DSC_1.xmp').write_text(_mx.update_sidecar_text('', _mx.Fields(rating=3, caption='Arrivée')))
_mlate = cl.Item(f'{_pm1.uuid}:DSC_1.xmp', _plap / 'DSC_1.xmp', 'media/P/DSC_1.xmp', 'sidecar', (_plap / 'DSC_1.xmp').stat().st_size, cl.signature_of(_plap / 'DSC_1.xmp'))
cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems() + [_mlate])
place_received(_pdb, _px, _pp)
_mlh = _mx.read_sidecar(_pphoto.with_suffix('.xmp'))
ok('exposure' in _pphoto.with_suffix('.xmp').read_text() and _mlh.rating == 3 and _mlh.caption == 'Arrivée' and not (_px / 'Carnet' / _pp.uuid / 'media' / 'P' / 'DSC_1.xmp').exists(), 'merge: a sidecar arriving where the house made one keeps both')
(_plap / 'DSC_1.xmp').unlink()
# the server keeps the backups of a project a new one replaces: one a
# day at most, the last seven; any of them can be brought back
from carnet.backup import export_backup as _vexp
_vdb = Database(tmp / 'versions' / 'carnet.db'); _vp = _vdb.save_project(Project(None, 'Versions'))
_vx = Path(tempfile.mkdtemp()); _vdest = cl.Destination('v', 'V', _vx.as_uri(), False); _vz = Path(tempfile.mkdtemp())
def _vsend(title):
    _vdb.save_project(Project(_vp.id, title, uuid=_vp.uuid)); _z = _vz / f'{title}.zip'; _vexp(_vdb, _z, [_vp.id])
    return cl.send_project(_vdest, None, cl.Manifest(_vp.uuid, title), [cl.Item('project', _z, 'project.zip', 'project', _z.stat().st_size, title)])
_vsend('Un'); _vsend('Deux'); _vsend('Trois')
_vman = cl.read_manifest(_vdest.root.get_child(_vp.uuid), _vp.uuid, None)
ok(len(_vman.versions) == 1 and (_vx / 'Carnet' / _vp.uuid / _vman.versions[0]['remote']).is_file(), f'versions: the backup replaced is kept on the server, one a day ({_vman.versions})')
_vev = cl.VERSION_EVERY; cl.VERSION_EVERY = -1
try:
    for _vi in range(8):
        _vsend(f'V{_vi}')
finally:
    cl.VERSION_EVERY = _vev
_vman = cl.read_manifest(_vdest.root.get_child(_vp.uuid), _vp.uuid, None)
ok(len(_vman.versions) == cl.VERSIONS and len([f for f in (_vx / 'Carnet' / _vp.uuid).iterdir() if f.name.startswith('project.zip.')]) <= cl.VERSIONS + 1, f'versions: the last {cl.VERSIONS} only')
_vback = Path(tempfile.mkdtemp()) / 'old.zip'
cl.fetch_project(_vdest, None, _vman, _vback, None, version=_vman.versions[-1]['remote'])
from carnet.trash import bring_back as _vbring
_vbring(_vdb, _vback, overwrite=True)
_vnow = _vdb.find_project_by_uuid(_vp.uuid)
ok(_vnow.title == 'V0' and _vnow.updated_at > '2026-01-01', f'versions: an older one brought back, newest everywhere ({_vnow.title})')
try:
    cl.fetch_project(_vdest, None, _vman, Path(tempfile.mkdtemp()) / 'x.zip', None, version='../../etc/passwd'); _vbad = False
except cl.CloudError:
    _vbad = True
ok(_vbad, 'versions: only one the manifest names is brought back')
# a Carnet of before the versions sends and writes a manifest without
# them: they are found again from the files on the server
_vfolder = _vdest.root.get_child(_vp.uuid); _vjson = json.loads((_vx / 'Carnet' / _vp.uuid / 'manifest').read_bytes()); _vlisted = _vjson.pop('versions')
(_vx / 'Carnet' / _vp.uuid / 'manifest').write_bytes(json.dumps(_vjson).encode())
_vfound = cl.read_manifest(_vfolder, _vp.uuid, None).versions
ok([v['remote'] for v in _vfound][:len(_vlisted)] == [v['remote'] for v in _vlisted] and len(_vfound) >= len(_vlisted) and _vfound[0]['at'] == _vlisted[0]['at'] and all(v['size'] > 0 for v in _vfound), f'versions: found again after an older Carnet forgot them ({len(_vfound)})')
_vsend('Apres'); ok(len(cl.read_manifest(_vfolder, _vp.uuid, None).versions) >= cl.VERSIONS and 'versions' in json.loads((_vx / 'Carnet' / _vp.uuid / 'manifest').read_bytes()), 'versions: written back in the manifest')
_vek = cl.Keys.derive('une longue phrase', b'0' * 16, n=2 ** 10); _vex = Path(tempfile.mkdtemp()); _vedest = cl.Destination('ve', 'VE', _vex.as_uri(), True)
_vez = _vz / 'e.zip'; _vexp(_vdb, _vez, [_vp.id])
cl.send_project(_vedest, _vek, cl.Manifest(_vp.uuid, 'E'), [cl.Item('project', _vez, 'project.zip', 'project', _vez.stat().st_size, 'E')])
_vedata = _vex / 'Carnet' / _vp.uuid / 'data'; _veproj = [f for f in _vedata.iterdir()][0]
(_vedata / (_veproj.name + '.20261201T080000042')).write_bytes(b'old'); (_vedata / (_veproj.name + '.2026x')).write_bytes(b'not one')
_vef = cl.read_manifest(_vedest.root.get_child(_vp.uuid), _vp.uuid, _vek).versions
ok([v['remote'] for v in _vef] == [f'data/{_veproj.name}.20261201T080000042'] and _vef[0]['at'] == '2026-12-01T08:00:00Z', f'versions: found again when encrypted, only names of the kind ({_vef})')
(_plap / 'C0001.xmp').unlink()
(_plap / 'DSC_1.NEF').write_bytes(b'q' * 12)
ok(cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems()).sent == [_pm1.uuid] and _pphoto.read_bytes() == b'q' * 12 and not (_px / 'Carnet' / _pp.uuid / 'media' / 'P' / 'DSC_1.NEF').exists(), 'placing: a new version goes where the file was placed')
_pback = Path(tempfile.mkdtemp())
ok(not cl.fetch_project(_pdest, None, cl.list_projects(_pdest, None)[0], _pback / 'p.zip', _pback / 'm') and (_pback / 'm' / 'P' / 'DSC_1.NEF').read_bytes() == b'q' * 12, 'placing: brought back from there')
_psvc = CloudService(type('_A', (), {'db': _pdb})())
ok(_psvc.in_mirror(_pphoto) and _psvc.in_mirror(_pvideo) and not _psvc.in_mirror(_px / 'Kherson' / 'Images' / 'autre.NEF') and _psvc.own_files({_pm1.uuid, _pm2.uuid}) == set(), 'placing: the files of the other computer are never written into here')
# the computer that sent a photo no longer has it: the one that placed
# it writes its metadata from then on; back there, it is left again
ok(_psvc.gone_files(_pp) == set(), 'gone: a computer that has its files has none gone')
_pvaway = _pvideo.with_name('ailleurs.MP4'); _pvideo.rename(_pvaway)
ok(_psvc.gone_files(_pp) == {_pm2.uuid}, 'gone: a file no longer here is said gone')
_pvaway.rename(_pvideo)
# on a disk that is unplugged, it is still this computer's: never said
# removed, neither to the server nor to the computer that placed it
from carnet import disks as _gdk
_gwas = _pdb.media_paths([_pm2]).get(_pm2.uuid); _gknown = _pdb.get_setting(_gdk.SETTING)
_groot = Path(tempfile.mkdtemp()) / 'ssd'; _pdb.set_media_paths({_pm2.uuid: str(_groot / 'Pool' / 'C0001.MP4')})
ok(_psvc.gone_files(_pp) == {_pm2.uuid}, 'gone: in a folder of this computer that is not there, removed')
_pdb.set_setting(_gdk.SETTING, json.dumps({'u-1': {'name': 'ssd', 'root': str(_groot)}}))
ok(_gdk.offline(_pdb, _groot / 'Pool' / 'C0001.MP4') and _psvc.gone_files(_pp) == set(), 'gone: media on an unplugged disk are not said removed')
_pdb.set_setting(_gdk.SETTING, _gknown); _pdb.set_media_paths({_pm2.uuid: _gwas or str(_pvideo)})
ok(cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), [], gone={_pm1.uuid}).sent == [] and _js.loads((_px / 'Carnet' / _pp.uuid / 'manifest').read_text())['files'][_pm1.uuid].get(cl.GONE), 'gone: said in the manifest of the mirror')
_psvc._placed = None
ok(not _psvc.in_mirror(_pphoto) and _psvc.in_mirror(_pvideo) and _psvc.own_files({_pm1.uuid, _pm2.uuid}) == {_pm1.uuid}, 'gone: the photo placed here is now this computer\'s to write')
(_pphoto.parent / 'DSC_1.NEF.xmp').write_bytes(b'<x>written here</x>')
ok(not cl.check_project(_pdest, None, _pp.uuid).bad, 'gone: written here, the computer that sent it does not take it for damaged')
cl.send_project(_pdest, None, cl.Manifest(_pp.uuid, 'Kherson'), _pitems(), gone=set()); _psvc._placed = None
ok(_psvc.in_mirror(_pphoto) and not _js.loads((_px / 'Carnet' / _pp.uuid / 'manifest').read_text())['files'][_pm1.uuid].get(cl.GONE), 'gone: back on the computer that sent it, left to it again')
# media sent beside Carnet/ by an earlier version are found, then placed
_ox = Path(tempfile.mkdtemp()); (_ox / 'Carnet' / ('cd' * 16)).mkdir(parents=True); (_ox / 'Vieux').mkdir()
(_ox / 'Carnet' / ('cd' * 16) / 'manifest').write_text(json.dumps({'media_folder': 'Vieux', 'files': {}}))
ok(cl.local_media_folder(_ox, 'cd' * 16) == _ox / 'Vieux' and cl.local_media_folder(_ox, 'ef' * 16) == _ox / 'Carnet' / ('ef' * 16) / 'media', 'placing: media sent beside Carnet/ by an earlier version are found')
# the mirror of this computer is hidden at the top of its folder of media
# (.carnet-mirror/<project>), its synchronisation beside the database;
# the former ones (Carnet/ in the folder of the media, `mirror` beside the
# database) are moved there once their media are placed
import errno as _errno
from carnet import cloud_service as _cs
from carnet.cloud_service import own_mirror, own_sync, own_mirrors, former_mirrors, move_former_mirror, make_own_mirror, NO_FOLDER, NOT_KNOWN
from carnet.sync_service import follow as _follow
_hdb = Database(tmp / 'hidden' / 'carnet.db'); _hx = Path(tempfile.mkdtemp()); _hdb.set_setting('default_media_base', str(_hx))
_hsvc = CloudService(type('_A', (), {'db': _hdb})())
_hown = _hx / '.carnet-mirror'
ok(own_mirror(_hdb) == _hown and own_sync(_hdb) == tmp / 'hidden' and _hsvc.base_mirror() == str(_hown) and _hsvc.mirror_folders() == [str(_hown)], 'hidden mirror: at the top of the folder of the media, its synchronisation beside the database')
_hsvc.tell_where()
ok(_hown.is_dir() and _js.loads((tmp / 'hidden' / cl.WHEREABOUTS).read_text()) == {'mirror': str(_hown), 'sync': str(tmp / 'hidden')} and not move_former_mirror(_hdb), 'hidden mirror: made and told to the others, with its synchronisation; nothing to move')
_habsent = Path(tempfile.mkdtemp()) / 'disque' / 'Carnet'
_hdb.set_setting('default_media_base', str(_habsent)); _hsvc.tell_where()
ok(not make_own_mirror(_hdb) and not _habsent.parent.exists(), 'hidden mirror: a folder of the media on a disk unplugged is never made')
_hdb.set_setting('default_media_base', str(_hx)); _hsvc.tell_where()
ok(cl.mirror_root(_hown) == _hown and cl.mirror_root(_hx) == _hx / 'Carnet' and cl.Destination('d', 'D', _hown.as_uri(), False).root.get_path() == str(_hown) and cl.Destination('n', 'NAS', 'sftp://nas/x', False).root.get_uri() == 'sftp://nas/x/Carnet', 'hidden mirror: the projects right in it; a NAS keeps Carnet/')
# the former ones: Carnet/ in the folder of the media, then `mirror` beside
# the database (and a project titled Carnet that has its own folder there)
_hp = _hdb.save_project(Project(None, 'Odessa')); _hq = _hdb.save_project(Project(None, 'Carnet')); _hr = _hdb.save_project(Project(None, 'Lviv'))
(_hx / 'Carnet' / _hp.uuid / 'media' / 'P').mkdir(parents=True); (_hx / 'Carnet' / _hp.uuid / 'manifest').write_text('{}'); (_hx / 'Carnet' / _hp.uuid / 'media' / 'P' / 'a.NEF').write_bytes(b'a')
(_hx / 'Carnet' / 'sync' / 'devices' / ('b' * 32)).mkdir(parents=True); (_hx / 'Carnet' / 'sync' / 'devices' / ('b' * 32) / 'index').write_text('i')
(_hx / 'Carnet' / 'Images').mkdir(); (_hx / 'Carnet' / 'Images' / 'mine.jpg').write_bytes(b'm')
(tmp / 'hidden' / 'mirror' / 'Carnet' / _hr.uuid).mkdir(parents=True); (tmp / 'hidden' / 'mirror' / 'Carnet' / _hr.uuid / 'manifest').write_text('{"r": 1}')
_hdb.set_media_root(_hp.uuid, str(_hx / 'Carnet' / _hp.uuid / 'media')); _hdb.set_media_root(_hq.uuid, str(_hx / 'Carnet'))
_hdb.set_media_paths({'u1': str(_hx / 'Carnet' / _hp.uuid / 'media' / 'P' / 'a.NEF')})
_hd = cl.Destination('hd', 'This computer', _hx.as_uri(), False); cl.save_destinations(_hdb, [_hd]); _hdb.set_setting('sync_destination', 'hd')
_hsvc.tell_where()
ok(own_mirrors(_hdb) == [_hx, tmp / 'hidden' / 'mirror', _hown] and _js.loads((tmp / 'hidden' / cl.WHEREABOUTS).read_text()) == {'mirror': str(_hx)} and _hsvc.is_here(_hd), 'hidden mirror: a former one is still told until it is moved')
ok(_hsvc.in_mirror(tmp / 'hidden' / 'mirror' / 'Carnet' / _hr.uuid / 'manifest') and not _hsvc.in_mirror(_hx / 'Carnet' / 'Images' / 'mine.jpg'), 'hidden mirror: what a former one holds is the other computer\'s')
ok(move_former_mirror(_hdb), 'hidden mirror: the former ones are moved')
ok((_hown / _hp.uuid / 'manifest').is_file() and (_hown / _hp.uuid / 'media' / 'P' / 'a.NEF').read_bytes() == b'a' and (_hown / _hr.uuid / 'manifest').read_text() == '{"r": 1}' and (tmp / 'hidden' / 'sync' / 'devices' / ('b' * 32) / 'index').read_text() == 'i' and not (_hown / 'sync').exists() and not (_hx / 'Carnet' / _hp.uuid).exists() and not (_hx / 'Carnet' / 'sync').exists() and not (tmp / 'hidden' / 'mirror').exists(), 'hidden mirror: what the other computer sent goes into it, the synchronisation beside the database')
ok((_hx / 'Carnet' / 'Images' / 'mine.jpg').read_bytes() == b'm' and _hdb.media_root(_hq.uuid) == str(_hx / 'Carnet') and own_mirrors(_hdb) == [_hown], 'hidden mirror: the folder of a project titled Carnet stays where it is')
_hdest = cl.load_destinations(_hdb)[0]
ok(_hdb.media_root(_hp.uuid) == str(_hown / _hp.uuid / 'media') and _hdb.media_paths([type('_M', (), {'uuid': 'u1'})()]) == {'u1': str(_hown / _hp.uuid / 'media' / 'P' / 'a.NEF')} and _hdest.uri == _hown.as_uri() and _hdest.sync == str(tmp / 'hidden') and _hdb.get_setting('mirror_at') == str(_hown), 'hidden mirror: the settings that named them follow')
_hsvc.tell_where()
ok(_js.loads((tmp / 'hidden' / cl.WHEREABOUTS).read_text()) == {'mirror': str(_hown), 'sync': str(tmp / 'hidden')} and _hsvc.is_here(_hdest) and cl.sync_root(_hdest).get_path() == str(tmp / 'hidden'), 'hidden mirror: then told where it is now')
ok(not _hsvc.in_mirror(_hx / 'Carnet' / 'Images' / 'mine.jpg') and _hsvc.in_mirror(_hown / _hp.uuid / 'media' / 'P' / 'a.NEF'), 'hidden mirror: what is in it is the other computer\'s')
# merged: of two files, the one written last wins
(_hx / 'Carnet' / ('ab' * 16)).mkdir(); (_hown / ('ab' * 16)).mkdir()
(_hown / ('ab' * 16) / 'placed').write_text('old'); (_hx / 'Carnet' / ('ab' * 16) / 'manifest').write_text('old')
time.sleep(0.02)
(_hx / 'Carnet' / ('ab' * 16) / 'placed').write_text('new'); (_hown / ('ab' * 16) / 'manifest').write_text('new'); (_hx / 'Carnet' / ('ab' * 16) / 'project.zip').write_text('z')
ok(move_former_mirror(_hdb) and (_hown / ('ab' * 16) / 'manifest').read_text() == 'new' and (_hown / ('ab' * 16) / 'placed').read_text() == 'new' and (_hown / ('ab' * 16) / 'project.zip').read_text() == 'z' and not (_hx / 'Carnet' / ('ab' * 16)).exists(), 'hidden mirror: merged, the file written last wins')
# the folder of the media changes: the mirror follows it
_hy = Path(tempfile.mkdtemp()); _hdb.set_setting('default_media_base', str(_hy)); _hsvc.tell_where()
ok(former_mirrors(_hdb) == [_hown] and _js.loads((tmp / 'hidden' / cl.WHEREABOUTS).read_text()) == {'mirror': str(_hown)}, 'hidden mirror: the folder of the media changed, the former mirror told until moved')
ok(move_former_mirror(_hdb) and (_hy / '.carnet-mirror' / _hp.uuid / 'media' / 'P' / 'a.NEF').read_bytes() == b'a' and not _hown.exists() and cl.load_destinations(_hdb)[0].uri == (_hy / '.carnet-mirror').as_uri() and _hdb.media_root(_hp.uuid) == str(_hy / '.carnet-mirror' / _hp.uuid / 'media'), 'hidden mirror: moved beside the new folder of the media, the settings with it')
_hsvc.tell_where()
ok(_js.loads((tmp / 'hidden' / cl.WHEREABOUTS).read_text()) == {'mirror': str(_hy / '.carnet-mirror'), 'sync': str(tmp / 'hidden')}, 'hidden mirror: and told there')
# the computer sending never makes it: absent (a disk unplugged), nothing
# is written there, nothing concluded; a NAS still gets its folder made
_hgone = Path(tempfile.mkdtemp()) / 'disque'
_hgd = cl.Destination('g', 'Maison', (_hgone / '.carnet-mirror').as_uri(), False)
def _hraises(f):
    try:
        f(); return False
    except cl.CloudError as e:
        return 'missing' in str(e)
ok(_hraises(lambda: cl.send_project(_hgd, None, cl.Manifest('ab' * 16, 'X'), [])) and _hraises(lambda: cl.check_project(_hgd, None, 'ab' * 16)) and _hraises(lambda: cl.list_projects(_hgd, None)) and not _hgone.exists(), 'hidden mirror: absent there, never made from here, nothing concluded')
_hgs = cl.Destination('gs', 'Maison', _hown.as_uri(), False, str(_hgone / 'carnet'))
ok(_hraises(lambda: cl.require_mirror(_hgs, sync=True)) and not _hgone.exists(), 'hidden mirror: the folder of the synchronisation is never made from here either')
# the connection lost is not a folder missing: said as such, and a mount
# that outlived its connection (the computer slept) is let go of
_lerr = lambda name: GLib.Error.new_literal(Gio.io_error_quark(), name, getattr(Gio.IOErrorEnum, name))
class _LFile:
    """A folder of a server whose answer is `error`, or none at all."""
    def __init__(self, error=None, hangs=False): self.error, self.hangs, self.mounted, self.forced = error, hangs, True, []
    def get_uri_scheme(self): return 'sftp'
    def find_enclosing_mount(self, _c):
        if not self.mounted: raise _lerr('NOT_MOUNTED')
        return self
    def query_info(self, _a, _f, c):
        while self.hangs and not c.is_cancelled(): time.sleep(0.02)
        raise _lerr('CANCELLED' if self.hangs else self.error)
    def unmount_with_operation(self, flags, _o, _c, done): self.mounted = False; self.forced.append(flags); done(self, None)
    def unmount_with_operation_finish(self, _r): return True
    def mount_enclosing_volume(self, _f, _o, _c, done): self.mounted, self.hangs, self.error = True, False, 'NOT_FOUND'; done(self, None)
    def mount_enclosing_volume_finish(self, _r): return True
def _lsaid(name):
    try:
        cl.require_mirror(type('_D', (), {'sync': '', 'hidden': True, 'root': _LFile(name)})())
    except cl.CloudError as e:
        return type(e).__name__, 'missing' in str(e)
ok([_lsaid(n) for n in ('NOT_FOUND', 'CLOSED', 'NOT_MOUNTED', 'TIMED_OUT', 'CANCELLED')] == [('CloudError', True)] + [('ConnectionLost', False)] * 3 + [('Cancelled', False)], 'cloud lost: the folder is said missing only when the server says so')
_lpt = cl.PROBE_TIMEOUT; cl.PROBE_TIMEOUT = 0.3
_lf1, _lf2, _lf3 = _LFile(hangs=True), _LFile('CLOSED'), _LFile('NOT_FOUND')
_t0 = time.monotonic(); cl.mount(_lf1); cl.mount(_lf2); cl.mount(_lf3)
ok(time.monotonic() - _t0 < 3 and [f.forced for f in (_lf1, _lf2, _lf3)] == [[Gio.MountUnmountFlags.FORCE]] * 2 + [[]] and all(f.mounted for f in (_lf1, _lf2, _lf3)), 'cloud lost: a dead mount is let go of and made anew, one that answers is kept')
cl.PROBE_TIMEOUT = 60; _cn = Gio.Cancellable(); threading.Timer(0.2, _cn.cancel).start(); _lf4 = _LFile(hangs=True); _t0 = time.monotonic()
try:
    cl.mount(_lf4, _cn); _how = 'returned'
except cl.Cancelled:
    _how = 'cancelled'
cl.PROBE_TIMEOUT = _lpt
ok(_how == 'cancelled' and time.monotonic() - _t0 < 3 and not _lf4.forced, 'cloud lost: Stop is not held up by a dead mount')
_lsrc = Path(tempfile.mkdtemp()); (_lsrc / 'a').write_bytes(b'a'); _lsend = cl.send_file
def _llost(*_a, **_k): raise cl.ConnectionLost('gone')
cl.send_file = _llost
_lrep = cl.send_project(cl.Destination('l', 'L', Path(tempfile.mkdtemp()).as_uri(), False), None, cl.Manifest('ab' * 16, 'X'), [cl.Item(k, _lsrc / 'a', 'a', 'photo', 1, 's') for k in ('k1', 'k2')])
cl.send_file = _lsend
ok(_lrep.lost == 'gone' and not _lrep.failed and not _lrep.sent, 'cloud lost: the sending stops there, no file is blamed')
# tried again once soon after, then at the next tick; the old error is
# not told of a project being sent again
_lsvc = CloudService(type('_A', (), {'db': _hdb})()); _lruns = []
_lsvc.run = lambda *_a: _lruns.append(1); _lsvc._next = lambda _s: False
_ltask = type('_T', (), {'finish': lambda self: None})()
_lsvc._sent(_hp, _ltask, [], None, 'gone', None, _lsvc.settings(_hp).destination, lost=True)
ok(_lsvc._retry and _lsvc.project_stuck(_hp) == 'gone', 'cloud lost: told, and tried again soon')
GLib.source_remove(_lsvc._retry); _lsvc.running = 'x'; _lkept = _lsvc._retry_now(); _lsvc.running = ''; _ldone = _lsvc._retry_now()
_lsvc._sent(_hp, _ltask, [], None, 'gone', None, _lsvc.settings(_hp).destination, lost=True)
ok(_lkept and not _ldone and _lruns == [1] and not _lsvc._retry, 'cloud lost: once only, after the sending under way')
_lsvc.running = _hp.uuid
ok(_lsvc.project_stuck(_hp) != 'gone', 'cloud lost: the old error is not told while it is sent again')
_lsvc.running = ''; _lwoke = []; _lsvc.woke = lambda: _lwoke.append(1)
for _lb in (True, False):
    _lsvc._on_sleep(None, None, None, None, None, GLib.Variant('(b)', (_lb,)))
ok(_lwoke == [1], 'cloud lost: looked at when the computer wakes up, not when it goes to sleep')
_hnas = Path(tempfile.mkdtemp()) / 'nas'
ok(not cl.send_project(cl.Destination('n', 'NAS', _hnas.as_uri(), False), None, cl.Manifest('ab' * 16, 'X'), []).sent and (_hnas / 'Carnet' / ('ab' * 16)).is_dir(), 'hidden mirror: a NAS gets its Carnet/ made as ever')
# never fills the disk there
_hfree = cl.free_space
cl.free_space = lambda folder, cancellable=None: cl.FREE_MARGIN + 5
_hfd = Path(tempfile.mkdtemp()); (_hfd / 'Carnet').mkdir(); (_hfd / 'gros.mov').write_bytes(b'v' * 10)
_hfrep = cl.send_project(cl.Destination('f', 'NAS', _hfd.as_uri(), False), None, cl.Manifest('ab' * 16, 'X'), [cl.Item('g', _hfd / 'gros.mov', 'media/gros.mov', 'video', 10, cl.signature_of(_hfd / 'gros.mov'))])
cl.free_space = _hfree
ok(_hfrep.full and _hfrep.sent == [] and not (_hfd / 'Carnet' / ('ab' * 16) / 'media' / 'gros.mov').exists() and isinstance(cl.free_space(_Gio2.File.new_for_path(str(_hfd))), int), 'hidden mirror: nothing sent past what the disk there has free, less a margin')
# placing: the folder of a kind on a disk unplugged is never made, its
# media wait in the mirror (counted)
_kdb = Database(tmp / 'kindgone' / 'carnet.db'); _kx = Path(tempfile.mkdtemp()); _kdb.set_setting('default_media_base', str(_kx))
_kgone = Path(tempfile.mkdtemp()) / 'video-disk'; _kdb.set_setting('default_folder_video', str(_kgone))
_kp = _kdb.save_project(Project(None, 'Bakhmout')); _kv = _Media(None, _kp.id, 'video', 'V/C1.MP4', 'C1.MP4', 3, 'k', '', '2026-12-01T11:00:00'); _kdb.save_media([_kv])
(_kx / '.carnet-mirror' / _kp.uuid / 'media' / 'V').mkdir(parents=True); (_kx / '.carnet-mirror' / _kp.uuid / 'media' / 'V' / 'C1.MP4').write_bytes(b'abc')
(_kx / '.carnet-mirror' / _kp.uuid / 'manifest').write_text(json.dumps({'files': {_kv.uuid: {'path': 'media/V/C1.MP4'}, 'z' * 32: {'path': 'media/V/C2.MP4'}}}))
(_kx / '.carnet-mirror' / _kp.uuid / 'media' / 'V' / 'C2.MP4').write_bytes(b'z')
_kwait = {}
ok(place_received(_kdb, _kx / '.carnet-mirror', _kp, _kwait) == [] and _kwait == {NO_FOLDER: 1, NOT_KNOWN: 1} and not _kgone.exists() and (_kx / '.carnet-mirror' / _kp.uuid / 'media' / 'V' / 'C1.MP4').is_file(), f'hidden mirror: a folder of a kind unplugged is never made, its media wait ({_kwait})')
_kgone.mkdir()
ok(len(place_received(_kdb, _kx / '.carnet-mirror', _kp)) == 1 and not (_kx / '.carnet-mirror' / _kp.uuid / 'media' / 'V' / 'C1.MP4').exists(), 'hidden mirror: placed once that disk is back')
# to another disk: copied under a hidden name, then named, then removed
_mvd = Path(tempfile.mkdtemp()); (_mvd / 'a.MOV').write_bytes(b'x' * 1000); (_mvd / 'out').mkdir(); (_mvd / 'out' / '.a.MOV.part').write_bytes(b'stale')
_mvreal = _cs.os.replace
def _mvcross(source, target):
    if Path(source) == _mvd / 'a.MOV':
        raise OSError(_errno.EXDEV, 'Invalid cross-device link')
    return _mvreal(source, target)
_cs.os.replace = _mvcross
try:
    _cs._move(_mvd / 'a.MOV', _mvd / 'out' / 'a.MOV')
finally:
    _cs.os.replace = _mvreal
ok((_mvd / 'out' / 'a.MOV').read_bytes() == b'x' * 1000 and not (_mvd / 'a.MOV').exists() and not list((_mvd / 'out').glob('.*.part')), 'hidden mirror: moved to another disk whole, no .part left')
# a project whose server fails never keeps the others from being sent
from carnet.cloud_service import ProjectCloud as _PC
cl.save_destinations(home_, [cl.Destination('m1', 'NAS', 'sftp://nas/x', False)])
for _p in (home_p, other_p):
    svc_.set_settings(_p, _PC('m1', True))
_tries = []
def _fake_send(project, settings):
    _tries.append(project.title); svc_._begin(project); return True
svc_._send = _fake_send; svc_._verify_due = lambda p: False; svc_.why_waiting = lambda: ''
svc_.run(); svc_._end(); svc_._next(set()); svc_._end(); svc_._next(set())
ok(_tries == ['Mirrored', 'Own'] and not svc_.running, f'cloud: after a failure the next project is sent, then the round ends ({_tries})')
svc_.run(); svc_.stop()
ok(svc_._end() is True and svc_._cancellable is None, 'cloud: Stop is seen, and the service is free again')
ok(_tries[-1] == 'Mirrored', 'cloud: a new round tries again the one that failed')
# a metered connection: the daily check still runs, the sending waits
_checks = []
def _fake_verify(project, settings):
    _checks.append(project.title); svc_._begin(project); return True
_tries.clear()
svc_._verify = _fake_verify; svc_._verify_due = lambda p: p.title not in _checks
svc_.why_waiting = lambda: 'Paused: the connection is metered'; svc_.can_check = lambda: True
svc_.run(); svc_._end(); svc_._next(set()); svc_._end(); svc_._next(set())
ok(_checks == ['Mirrored', 'Own'] and _tries == [] and not svc_.running, f'cloud: on a metered connection the servers are checked, nothing is sent ({_checks}, {_tries})')
svc_.can_check = lambda: False; _checks.clear()
svc_.run()
ok(_checks == [] and _tries == [] and not svc_.running, 'cloud: without network nothing is checked either')
svc_.run(force=True); svc_._end()
ok(_checks == ['Mirrored'] and not svc_.running, 'cloud: "Send now" goes on even so')
del svc_._send, svc_._verify_due, svc_.why_waiting, svc_._verify, svc_.can_check
if svc_._delay:
    GLib.source_remove(svc_._delay); svc_._delay = 0     # no sending later in the tests
# what is typed when a sending starts is saved first: the backup sent
# bears the project's time after it (else it goes again next time)
zdb = Database(tmp / 'zip_once' / 'carnet.db'); zp = zdb.save_project(Project(None, 'Zip'))
class _ZApp:
    db = zdb
    class activity:
        @staticmethod
        def add(*_a):
            class _T:
                def update(self, *_a): pass
                def finish(self): pass
            return _T()
    @staticmethod
    def flush_windows():
        zdb.save_note(Note(None, zp.id, '2026-12-02', 'Typed', 'just now'))
zsvc = CloudService(_ZApp())
cl.save_destinations(zdb, [cl.Destination('z', 'Z', Path(tempfile.mkdtemp()).as_uri(), False)])
_zitems = []
_zorig = zsvc.items
zsvc.items = lambda p, st, b, **k: _zitems.extend(_zorig(p, st, b, **k)) or list(_zitems)
time.sleep(0.01)
zsvc._send(zdb.get_project(zp.id), _PC('z', True)); zsvc.stop()
_zsig = next(i.signature for i in _zitems if i.key == 'project')
ok(_zsig == zdb.get_project(zp.id).updated_at, 'cloud: the backup sent bears the time of the project once what was typed is saved')
if zsvc._delay:
    GLib.source_remove(zsvc._delay); zsvc._delay = 0
# removed while the windows were saved: nothing sent, the server's
# backup never replaced by an empty one
zgone = zdb.save_project(Project(None, 'Gone'))
_ZApp.flush_windows = staticmethod(lambda: zdb.delete_project(zgone.id))
_zitems.clear(); zsvc._end()
ok(zsvc._send(zdb.get_project(zgone.id), _PC('z', True)) is False and not zsvc.running and not _zitems, 'cloud: a project removed meanwhile is not sent')
if zsvc._delay:
    GLib.source_remove(zsvc._delay); zsvc._delay = 0
# a window opened before a change keeps the project's former time: its
# Cloud tab and "Send now" go by the one in the database (else one file
# stays "to send" for ever and "Send now" does nothing)
_ZApp.flush_windows = staticmethod(lambda: None)
zstale = zdb.save_project(Project(None, 'Stale')); time.sleep(0.01)
zdb.save_note(Note(None, zstale.id, '2026-12-02', 'Later', 'typed after the window opened'))
ok(zdb.get_project(zstale.id).updated_at != zstale.updated_at, 'cloud: (a change moves the time of the project)')
zdb.set_setting(f'cloud:{zstale.uuid}', _js.dumps({'destination': 'z'}))
zdb.set_setting(f'cloud_state:{zstale.uuid}', _js.dumps({'destination': 'z', 'sent': {'project': zdb.get_project(zstale.id).updated_at}}))
ok(zsvc.summary(zstale).todo_files == 0, 'cloud: what was sent is not still to send for a window opened before')
# changed here since it was sent (metadata written): out of date on the
# server, not absent
from carnet import cloud_page as _olpg
from gi.repository import Gtk as _OlGtk
from gi.repository import GLib as _OlGLib
_olp = zdb.save_project(Project(None, 'Older')); zdb.set_setting(f'cloud:{_olp.uuid}', _js.dumps({'destination': 'z'}))
_olroot = Path(tempfile.mkdtemp()); zdb.set_media_root(_olp.uuid, str(_olroot))
_olm = [_Media(None, _olp.id, 'photo', f'O{_i}.NEF', f'O{_i}.NEF', 5, f'older{_i}', '', f'2026-12-0{_i + 1}T10:00:00') for _i in range(2)]
for _m in _olm:
    (_olroot / _m.rel_path).write_bytes(b'photo')
zdb.save_media(_olm)
def _olstate(**sent):
    _zitems.clear()
    zdb.set_setting(f'cloud_state:{_olp.uuid}', _js.dumps({'destination': zsvc.settings(_olp).destination, 'sent': {'project': zdb.get_project(_olp.id).updated_at, **sent}}))
    return zsvc.summary(_olp)
_olone = _olstate(**{_olm[0].uuid: '4:1'}); _olall = _olstate(**{m.uuid: '4:1' for m in _olm})
ok((_olone.todo_files, _olone.older, _olall.todo_files, len(_olall.older)) == (2, frozenset({_olm[0].uuid}), 2, 2), f'cloud: a file changed since it was sent is out of date there, not absent ({_olone})')
zsvc.running = _olp.uuid; zsvc._arrived_at = zsvc.settings(_olp).destination
zsvc._arrived = {_olm[0].uuid}; zsvc._sending = {_olm[0].uuid: _olall.waiting[_olm[0].uuid][0]}
ok(zsvc.followed(_olp, _olall).older == {_olm[1].uuid}, 'cloud: sent again, it is no longer out of date')
zsvc.running = ''; zsvc._arrived = set(); zsvc._sending = {}
if _OlGtk.init_check():
    from types import SimpleNamespace as _OlNS
    _olpage = _olpg.CloudPage(_OlNS(db=zdb, project=_olp, get_application=lambda: None))
    _olsaid = []
    for _s in (_olone, _olall):
        _olpage._show_sent(_s, {}, False); _olpage._show_verdict('NAS', False, _s, zsvc.settings(_olp), '', '')
        _olsaid.append((_olpage.verdict.get_label(), _olpage.sent_row.get_subtitle().split('\n')[-1]))
    ok(_olsaid == [('1 file is not on NAS yet', '1 more in an earlier version, to be updated'), ('2 files on NAS are to be updated', '2 more in an earlier version, to be updated')], f'cloud: the tab tells the files to update from those absent ({_olsaid})')
# this computer is the mirror of a project: another one sends it here
_mhdb = Database(tmp / 'mirrorhere' / 'carnet.db'); _mhbase = Path(tempfile.mkdtemp()); _mhdb.set_setting('default_media_base', str(_mhbase))
_mhp = _mhdb.save_project(Project(None, 'Received')); _mhno = _mhdb.save_project(Project(None, 'Not received'))
_mhroot = Path(tempfile.mkdtemp()); _mhdb.set_media_root(_mhp.uuid, str(_mhroot))
_mhm = [_Media(None, _mhp.id, 'photo', f'M{_i}.NEF', f'M{_i}.NEF', 5, f'mirror{_i}', '', f'2026-12-0{_i + 1}T10:00:00') for _i in range(4)]
for _m in _mhm[:3]:         # the last one has not come yet
    (_mhroot / _m.rel_path).write_bytes(b'photo')
_mhdb.save_media(_mhm)
_mhown = Path(_mhbase) / cl.MIRROR; (_mhown / _mhp.uuid).mkdir(parents=True); _mhman = _mhown / _mhp.uuid / 'manifest'
_mhman.write_text(json.dumps({'files': {'project': {'size': 7}, _mhm[0].uuid: {'size': 5}, _mhm[1].uuid: {'size': 5, cl.GONE: True}}}))
from carnet.cloud_service import CloudService as _MhS
_mhapp = type('_A', (), {'db': _mhdb, 'sync': None})(); _mhs = _mhapp.cloud = _MhS(_mhapp)
cl.save_destinations(_mhdb, [cl.Destination('here', 'Here', _mhown.as_uri(), False), cl.Destination('nas', 'NAS', 'sftp://nas/x', False)])
_mhgot = _mhs.received(_mhp)
ok(_mhgot.keys == {'project', _mhm[0].uuid} and _mhgot.bytes == 12 and _mhgot.at and _mhs.received(_mhno) is None, 'mirror here: what another computer sent, without what it no longer has; nothing for a project not received')
_mhdisk = Path(tempfile.mkdtemp()); (_mhdisk / 'Carnet' / _mhno.uuid).mkdir(parents=True); (_mhdisk / 'Carnet' / _mhno.uuid / 'manifest').write_text(_mhman.read_text())
_mhdb.set_setting('cloud_local:nas', str(_mhdisk))
ok(_mhs.received(_mhno) is None, 'mirror here: a disk this computer sends to does not make it the mirror')
if _OlGtk.init_check():
    from carnet import cloud_service as _mhcs
    def _mhlook(project):
        page = _olpg.CloudPage(_OlNS(db=_mhdb, project=project, get_application=lambda: _mhapp, connect=lambda *_a: 0)); page.refresh(); return page
    _mhnames = lambda page: [page.server_row.get_model().get_string(i) for i in range(page.server_row.get_model().get_n_items())]
    _mhpage = _mhlook(_mhp)
    _mhtell = lambda: (_mhpage.refresh(), (_mhpage.verdict.get_label(), _mhpage.verdict_detail.get_label().split('\n')))[1]
    _mhown2 = '2 media of this computer are not sent anywhere'; _mhsays = _mhtell()
    ok(_mhsays == ('Receiving from another computer…', ['1 media to come', _mhown2]) and _mhpage.bar.get_visible() and _mhpage.bar.get_fraction() == 0.75, f'mirror here: receiving, and what is not elsewhere ({_mhsays})')
    import os as _mhos, time as _mhtime
    _mhago = _mhtime.time() - 3600; _mhos.utime(_mhman, (_mhago, _mhago)); _mhsays = _mhtell()
    ok(_mhsays[0] == '1 media not received yet' and _mhsays[1][0].startswith('Nothing came since ') and _mhsays[1][1] == _mhown2 and not _mhpage.bar.get_visible(), f'mirror here: nothing comes any more ({_mhsays})')
    _mhvid = _mhown / _mhp.uuid / 'media' / 'V'; _mhvid.mkdir(parents=True); (_mhvid / '.big.MP4.part').write_bytes(b'x'); _mhsays = _mhtell()
    ok(_mhsays[0].startswith('Receiving'), 'mirror here: a big file on its way counts, the manifest not written meanwhile'); (_mhvid / '.big.MP4.part').unlink()
    _mhwas = _mhman.read_text(); _mhfull = json.loads(_mhwas); _mhfull['files'][_mhm[3].uuid] = {'size': 5}; _mhman.write_text(json.dumps(_mhfull))
    _mhs.waiting = {_mhcs.NOT_KNOWN: 4}; ok(_mhtell()[0] == 'This computer is the mirror', 'mirror here: what waits for another project is not told here')
    _mhs.waiting = {_mhcs.NO_FOLDER: 5}; _mhsays = _mhtell(); ok(_mhsays[0] == '1 media received waits to be filed' and 'disk' in _mhsays[1][0], f'mirror here: received, waiting to be filed ({_mhsays})')
    _mhs.waiting = {}; (_mhroot / _mhm[3].rel_path).write_bytes(b'photo'); _mhsays = _mhtell()
    ok(_mhsays == ('This computer is the mirror', ['Everything the other computer sends is here', _mhown2]), f'mirror here: all is here ({_mhsays})')
    _mhpage.watch('a'); _mhpage.watch('b'); _mhpage.rest('a'); _mhtimer = _mhpage._timer; _mhpage.rest('b'); ok(_mhtimer and not _mhpage._timer, 'mirror here: looked at again only while someone shows it')
    # a sending starts, goes on and ends (or is cut) while the tab is open:
    # shown at the next look, before the manifest says anything
    def _mhnext():
        _mhpage._look(); _mhend = _mhtime.time() + 10
        while _mhpage._looking and _mhtime.time() < _mhend:
            _OlGLib.MainContext.default().iteration(False); _mhtime.sleep(0.002)
        return _mhpage.verdict.get_label(), _mhpage.verdict_detail.get_label().split('\n')[0], _mhpage.sent_row.get_subtitle().split('\n')[0]
    def _mhaged(path, seconds):
        _mhwhen = _mhtime.time() - seconds; _mhos.utime(path, (_mhwhen, _mhwhen))
    (_mhroot / _mhm[3].rel_path).unlink(); _mhman.write_text(_mhwas); _mhaged(_mhman, 3600); _mhpage.watch('a')
    _mhmedia = _mhman.parent / 'media'; _mhpart = _mhmedia / f'.{_mhm[3].rel_path}.part'; _mhthere = _mhmedia / _mhm[3].rel_path
    _mhidle = _mhnext(); _mhpart.write_bytes(b'ph'); _mhstarted = _mhnext()
    ok(_mhidle[0] == '1 media not received yet' and _mhstarted == ('Receiving from another computer…', '1 media to come', _olpg._files(2, 12)), f'mirror here: a sending that starts is seen while the tab is open ({_mhidle}, {_mhstarted})')
    _mhaged(_mhpart, 8); _mhgrows = _mhnext()[0]; _mhaged(_mhpart, 20); _mhcut = _mhnext()[0]
    ok(_mhgrows.startswith('Receiving') and _mhcut == '1 media not received yet', f'mirror here: cut in the middle of a file (Carnet closed there), said within seconds ({_mhgrows}, {_mhcut})')
    _mhnote = _mhmedia / '.M0.xmp.part'; _mhnote.write_bytes(b'<x'); _mhaged(_mhnote, 20); ok(not _mhnext()[0].startswith('Receiving'), 'mirror here: nor for a description half there'); _mhnote.unlink()
    _mhpart.write_bytes(b'photo'); _mhaged(_mhpart, 60); ok(_mhnext()[0].startswith('Receiving'), 'mirror here: a big file all there, being checked, keeps it receiving')
    _mhaged(_mhman, 50); ok(not _mhnext()[0].startswith('Receiving'), 'mirror here: a manifest written since: what is half there was left behind'); _mhaged(_mhman, 3600)
    _mhaged(_mhpart, 600); ok(_mhnext()[0] == '1 media not received yet', 'mirror here: cut in the middle of a file, no longer receiving')
    _mhpart.rename(_mhthere); _mhthere.write_bytes(b'photo'); _mhside = _mhmedia / 'M3.xmp'; _mhside.write_bytes(b'<x/>'); (_mhmedia / 'stray.txt').write_bytes(b'?'); _mhcame = _mhnext()
    ok(_mhcame[0].startswith('Receiving') and 'to come' not in _mhcame[1] and _mhcame[2] == _olpg._files(4, 21), f'mirror here: files counted as they come, before the manifest lists them, no other file ({_mhcame})')
    _mhaged(_mhthere, 20); _mhaged(_mhside, 20); ok(_mhnext()[0].startswith('Receiving'), 'mirror here: between two files, still receiving')
    _mhaged(_mhthere, 40); _mhaged(_mhside, 40); _mhcut = _mhnext()[0]; ok(not _mhcut.startswith('Receiving'), f'mirror here: cut between two files, no longer receiving ({_mhcut})')
    _mhman.write_text(json.dumps({'files': {**json.loads(_mhwas)['files'], _mhm[3].uuid: {'size': 5, 'path': 'media/M3.NEF'}, f'{_mhm[3].uuid}:M3.xmp': {'size': 4, 'path': 'media/M3.xmp'}}})); _mhaged(_mhman, 12); _mhended = _mhnext()
    ok(_mhended[0] == 'This computer is the mirror' and _mhended[2] == _olpg._files(4, 21), f'mirror here: the sending ended, said so without opening the tab again ({_mhended})')
    _mhreads = []; _mhcount = _mhpage._count_mirror; _mhpage._count_mirror = lambda *_a: _mhreads.append(1); _mhnext(); _mhnext(); _mhpage._count_mirror = _mhcount
    ok(not _mhreads, 'mirror here: nothing counted again while nothing changes')
    _mhpage._look(); _mhpage.rest('a'); _mhthen = _mhpage.verdict.get_label(); _mhpart.write_bytes(b'x')
    while _mhpage._looking: _OlGLib.MainContext.default().iteration(False)
    ok(_mhpage.verdict.get_label() == _mhthen, 'mirror here: a look that ends once the tab is hidden shows nothing')
    import shutil as _mhsh; _mhsh.rmtree(_mhmedia); _mhman.write_text(_mhwas); _mhpage.refresh()
    ok(_mhpage.sent_row.get_title() == 'Received' and _mhpage.sent_row.get_subtitle().split('\n')[0] == _olpg._files(2, 12) and _mhnames(_mhpage) == ['This computer (mirror)', 'NAS'] and not any(w.get_visible() for w in (_mhpage.send_button, _mhpage.add_button, _mhpage.what_row, _mhpage.failed_row, _mhpage.level)), f'mirror here: nothing to send is shown, another server can be chosen ({_mhnames(_mhpage)})')
    _mhpno = _mhlook(_mhno)
    ok(_mhpno.verdict.get_label() == 'Not copied to a server' and _mhnames(_mhpno) == ['None', 'Here', 'NAS'] and not _mhpno.send_button.get_visible() and not _mhpno.what_row.get_visible() and _mhpno.sent_row.get_title() == 'On this computer', 'mirror here: a project not received nor sent')
    _mhdb.set_setting(f'cloud:{_mhp.uuid}', json.dumps({'destination': 'nas', 'auto': False})); _mhpage.refresh()
    ok(_mhpage.send_button.get_visible() and _mhpage.what_row.get_visible() and _mhpage.sent_row.get_title() == 'On NAS' and _mhpage.verdict.get_label() != 'This computer is the mirror' and not _mhpage._mirror and _mhnames(_mhpage)[0] == 'This computer (mirror)', 'mirror here: a server chosen all the same, the tab sends there')
    _mhdb.set_setting(f'cloud:{_mhp.uuid}', '{}')
# the tab sent from: each state, the switches, and nothing written nor sent
# by looking at it
if _OlGtk.init_check():
    _mhkinds = [_Media(None, _mhno.id, _k, f'k.{_k}', f'k.{_k}', 5, f'kind{_k}', '', '2026-12-01T10:00:00') for _k in ('photo', 'video', 'audio')]
    _mhkroot = Path(tempfile.mkdtemp()); _mhdb.set_media_root(_mhno.uuid, str(_mhkroot))
    for _m in _mhkinds:
        (_mhkroot / _m.rel_path).write_bytes(b'media')
    _mhdb.save_media(_mhkinds)
    _mhcalls = []; _mhs.why_waiting = lambda: ''; _mhs.soon = lambda: _mhcalls.append('soon'); _mhs.run = lambda *_a, **_k: _mhcalls.append('run')
    _mhnow = {i.key: i.signature for i in _mhs.items(_mhno, _mhcs.ProjectCloud('nas'), None)} | {'project': _mhdb.get_project(_mhno.id).updated_at}
    def _mhstate(sent, noted=None, **state):
        _mhdb.set_setting(f'cloud:{_mhno.uuid}', json.dumps({'destination': 'nas', 'auto': False, **(noted or {})}))
        _mhdb.set_setting(f'cloud_state:{_mhno.uuid}', json.dumps({'destination': 'nas', 'sent': sent, **state}))
        _mhpno.refresh()
        return _mhpno.verdict.get_label(), _mhpno.verdict_detail.get_label(), _mhpno.sent_row.get_subtitle()
    _mhat = '2026-12-01T10:00:00Z'; _mhone = {k: v for k, v in _mhnow.items() if k != _mhkinds[1].uuid}
    _mht = _mhstate(_mhnow, at=_mhat); ok(_mht[0] == 'Everything is on NAS' and _mht[1].startswith('Last sent: ') and _mht[2] == _olpg._files(4, 15) and not _mhpno.level.get_visible() and not _mhpno.send_button.get_visible(), f'cloud tab: all sent ({_mht})')
    _mht = _mhstate(_mhone, at=_mhat); ok(_mht[0] == '1 file is not on NAS yet' and _mht[1].endswith('not sent automatically') and _mht[2].startswith('3 of 4 files') and 'Last sent: ' in _mht[2] and _mhpno.level.get_visible() and _mhpno.send_button.get_sensitive(), f'cloud tab: some left to send ({_mht})')
    ok(not _mhpno.alert.get_visible(), 'cloud tab: no check, no alarm')
    for _mhcheck in ({'verified_at': _mhat, 'verified': {'missing': 3}}, {'verified_at': _mhat, 'verify_failed_at': _mhat, 'verify_error': 'No route'}):
        _mht = _mhstate(_mhnow, **_mhcheck); ok(_mhpno.alert.get_visible() and ('3 files were missing' in _mht[2] or ('right size' in _mht[2] and 'No route' in _mht[2])), f'cloud tab: a check that found or failed is seen ({_mht[2]})')
    _mhs.why_waiting = lambda: 'No network'; _mht = _mhstate(_mhone); ok(_mht[1].endswith('No network') and 'Never sent' in _mht[2], f'cloud tab: why it waits ({_mht})')
    _mht = _mhstate(_mhone, error='No <b>route'); ok(_mht[0] == 'The copy to NAS is failing' and _mht[1] == 'No <b>route\nNo network' and _mhpno.verdict_detail.get_selectable(), f'cloud tab: failing ({_mht})'); _mhs.why_waiting = lambda: ''
    _mht = _mhstate(_mhone, failed={_mhkinds[1].uuid: 'refused'}); ok(_mht[0] == '1 file could not be sent' and _mhpno.failed_row.get_visible() and [r.get_title() for r in _mhpno._failed] == ['k.video'] and not _mhpno.verdict_detail.get_label().endswith('\n'), f'cloud tab: a file not sent, and why ({_mht})')
    _mhstate(_mhone); _mhs.running = _mhno.uuid; _mhs.progress = (2, 5); _mhpno.refresh(); _mhpno._watchers.add('a')
    _mhs.progress = (4, 5); _mhsum = _mhs.summary; _mhs.summary = None; _mhpno._on_changed(_mhs, _mhno.uuid); _mhs.summary = _mhsum
    ok(_mhpno.verdict.get_label() == 'Sending to NAS…' and _mhpno.verdict_detail.get_label() == _olpg._files(1, 1).replace('file', 'file left') and abs(_mhpno.bar.get_fraction() - 0.8) < 0.01 and _mhpno.stop_button.get_visible() and not _mhpno.send_button.get_visible(), f'cloud tab: sending, followed without looking at the files again ({_mhpno.verdict_detail.get_label()})')
    _mhs.running = ''; _mhs.emit('changed', _mhno.uuid); _mhpno._on_changed(_mhs, _mhno.uuid)
    ok(_mhpno.verdict.get_label() == '1 file is not on NAS yet' and not _mhpno.stop_button.get_visible() and not _mhpno.bar.get_visible(), 'cloud tab: a sending stopped is seen while the tab is open')
    _mhs.running = _mhno.uuid; _mhpno._on_changed(_mhs, _mhno.uuid); ok(_mhpno.verdict.get_label() == 'Sending to NAS…' and _mhpno.stop_button.get_visible(), 'cloud tab: a sending that starts is seen while the tab is open'); _mhs.running = ''
    _mhs.why_waiting = lambda: 'No network'; _mhpno._on_reachable(); ok(_mhpno.verdict_detail.get_label().endswith('No network'), 'cloud tab: the network gone or a disk plugged in, told at once'); _mhs.why_waiting = lambda: ''
    _mhs.progress = (0, 0); _mhpno._watchers.clear()
    _mhkept = lambda: json.loads(_mhdb.get_setting(f'cloud:{_mhno.uuid}'))
    _mhstate(_mhnow, {'photos': 'chosen', 'auto': True}); _mhtold = _mhpno.what_row.get_subtitle(); _mhpno.videos_row.set_active(False)
    ok(_mhtold == 'Automatically · chosen photos · videos · sounds' and _mhpno.photos_row.get_active() and _mhkept()['photos'] == 'chosen' and _mhkept()['videos'] is False, f'cloud tab: the chosen photos only, kept while the switch is not used ({_mhtold})')
    _mhpno.photos_row.set_active(False); _mhoff = _mhkept()['photos']; _mhsaid = _mhpno.what_row.get_subtitle(); _mhpno.photos_row.set_active(True)
    _mhpno.sounds_row.set_active(False); _mhquiet = _mhkept()['sounds'], _mhpno.what_row.get_subtitle(); _mhpno.sounds_row.set_active(True)
    ok(_mhquiet == (False, 'Automatically · photos') and _mhkept()['sounds'] is True, f'cloud tab: the sounds sent or not, by a switch ({_mhquiet})')
    ok((_mhoff, _mhkept()['photos'], _mhsaid) == ('none', 'all', 'Automatically · sounds'), f'cloud tab: the photos sent or not, by a switch ({_mhsaid})')
    _mhcalls.clear(); _mhset = _mhdb.set_setting; _mhwrote = []; _mhdb.set_setting = lambda *a: _mhwrote.append(a)
    for _mhq in (_mhp, _mhno):
        _mhlooked = _mhlook(_mhq); _mhlooked.what_row.set_expanded(True); _mhlooked.what_row.set_expanded(False); _mhlooked.failed_row.set_expanded(True); _mhlooked.refresh(); _mhlooked._on_received(_mhs)
    _mhdb.set_setting = _mhset; ok(not _mhwrote and not _mhcalls, f'cloud tab: looking at it writes no setting and sends nothing ({_mhwrote}, {_mhcalls})')
    cl.save_destinations(_mhdb, []); _mhdb.set_setting(f'cloud:{_mhno.uuid}', '{}'); _mhpno.refresh()
    ok(_mhpno.add_button.get_visible() and not _mhpno.server_row.get_visible() and not _mhpno.what_row.get_visible() and _mhpno.verdict_detail.get_label() == 'None is set up yet', 'cloud tab: no server in Carnet, one can be added')
# sounds not sent: those already on the server stay there, as the videos do
_snd = Path(tempfile.mkdtemp()); _sndroot = Path(tempfile.mkdtemp()); _sndp = _mhdb.save_project(Project(None, 'Sounds')); _mhdb.set_media_root(_sndp.uuid, str(_sndroot))
_sndm = [_Media(None, _sndp.id, _k, f's.{_k}', f's.{_k}', 5, f'snd{_k}', '', '2026-12-01T10:00:00') for _k in ('photo', 'audio')]
for _m in _sndm:
    (_sndroot / _m.rel_path).write_bytes(b'media')
_mhdb.save_media(_sndm); _snddest = cl.Destination('snd', 'Snd', _snd.as_uri(), False); cl.save_destinations(_mhdb, [_snddest])
def _sndset(**noted):
    _mhdb.set_setting(f'cloud:{_sndp.uuid}', json.dumps({'destination': 'snd', **noted}))
    return _mhs.items(_sndp, _mhs.settings(_sndp), None)
_sndkinds = lambda items: sorted(i.kind for i in items)
ok([_sndkinds(_sndset()), _sndkinds(_sndset(auto=True, photos='all', videos=True)), _sndkinds(_sndset(sounds=False)), _sndkinds(_sndset(sounds=True))] == [['audio', 'photo'], ['audio', 'photo'], ['photo'], ['audio', 'photo']], 'sounds: sent unless the switch says no, also with the settings of an earlier version')
_sndsend = lambda items: cl.send_project(_snddest, None, cl.Manifest(_sndp.uuid, 'Sounds'), items, gone=_mhs.gone_files(_sndp))
_sndfiles = lambda: json.loads((_snd / 'Carnet' / _sndp.uuid / 'manifest').read_text())['files']
_sndall = _sndsend(_sndset()); _sndkey = _sndm[1].uuid; _sndentry = _sndfiles()[_sndkey]; _sndthere = _snd / 'Carnet' / _sndp.uuid / 'media' / 's.audio'
(_sndroot / 's.photo').write_bytes(b'media, changed'); _sndoff = _sndsend(_sndset(sounds=False))
ok(sorted(_sndall.sent) == sorted(m.uuid for m in _sndm) and _sndoff.sent == [_sndm[0].uuid] and _sndthere.read_bytes() == b'media' and _sndfiles()[_sndkey] == _sndentry and not _sndentry.get(cl.GONE), f'sounds: no longer sent, those on the server are neither removed, forgotten nor said gone ({_sndoff})')
_sndcheck = cl.check_project(_snddest, None, _sndp.uuid); ok(not _sndcheck.bad and _sndkey in _sndcheck.listed, 'sounds: the daily check finds nothing wrong')
ok(_sndsend(_sndset(sounds=True)).sent == [], 'sounds: sent again, those unchanged do not go twice')
for _mhbad in ('{"files": ', '[]', '{"files": {"a": 1}}', '{"files": []}'):
    _mhman.write_text(_mhbad); ok(_mhs.received(_mhp) is None, f'mirror here: a damaged manifest breaks nothing ({_mhbad})')
if _OlGtk.init_check():
    _mhpage.refresh(); ok(_mhpage.verdict.get_label() == 'Not copied to a server', 'mirror here: nor does the tab')
_mhdb.close()
zdb.delete_project(_olp.id); _zitems.clear()
_zitems.clear(); zsvc._end()
ok(zsvc._send(zstale, _PC('z', True)) is False and not zsvc.running and not (zdb.path.parent / f'.cloud-{zstale.uuid}.zip').exists(), 'cloud: nothing to send, no backup made and left for nothing')
if zsvc._delay:
    GLib.source_remove(zsvc._delay); zsvc._delay = 0
# the PDF's title and text belong to the project: kept, synchronised, backed up
pa_ = Database(tmp / 'pitch_a' / 'carnet.db'); pb_ = Database(tmp / 'pitch_b' / 'carnet.db')
pp_ = pa_.save_project(Project(None, 'Sahel'))
pa_.set_pitch(pp_.id, 'La route de l’or', '## Titre\n\nUn **texte**.')
ok((pa_.get_project(pp_.id).pitch_title, pa_.get_project(pp_.id).summary) == ('La route de l’or', '## Titre\n\nUn **texte**.'), 'pitch: title and text saved with the project')
pshared_ = Path(tempfile.mkdtemp()); sync.synchronize(pa_, pshared_); sync.synchronize(pb_, pshared_)
ok(pb_.find_project_by_uuid(pp_.uuid).pitch_title == 'La route de l’or', 'pitch: synchronised')
pz_ = tmp / 'pitch.zip'; backup.export_backup(pa_, pz_); pc_ = Database(tmp / 'pitch_c' / 'carnet.db'); backup.import_backup(pc_, pz_)
ok(pc_.find_project_by_uuid(pp_.uuid).pitch_title == 'La route de l’or' and '**texte**' in pc_.find_project_by_uuid(pp_.uuid).summary, 'pitch: in backups')
# synchronisation through a server of the Cloud (encrypted, or a mirror)
os.environ['XDG_CACHE_HOME'] = tempfile.mkdtemp()
from carnet import cloud_sync
from carnet.sync_service import adopt_shared_folder, sync_destination
for enc_ in (True, False):
    srv_s = Path(tempfile.mkdtemp())
    sa_ = Database(tmp / f'csa{enc_}' / 'carnet.db'); sb_ = Database(tmp / f'csb{enc_}' / 'carnet.db')
    dsa_ = cl.Destination(f'a{enc_}', 'S', srv_s.as_uri(), enc_); dsb_ = cl.Destination(f'b{enc_}', 'S', srv_s.as_uri(), enc_)
    ksa_ = cl.open_keys(dsa_, 'une longue phrase', create=True) if enc_ else None
    ksb_ = cl.open_keys(dsb_, 'une longue phrase') if enc_ else None
    sp_ = sa_.save_project(Project(None, 'Odessa'))
    sa_.save_note(Note(None, sp_.id, '2026-12-01', 'Source', 'Rencontre confidentielle'))
    secret_doc = tmp / 'Contrat_source.pdf'; secret_doc.write_bytes(b'%PDF contrat')
    from carnet.files_store import add_file as _add_file
    _add_file(sa_, sp_, secret_doc, 'documents')
    cloud_sync.synchronize_via(sa_, dsa_, ksa_); cloud_sync.synchronize_via(sb_, dsb_, ksb_)
    spb_ = sb_.find_project_by_uuid(sp_.uuid)
    ok(spb_ is not None and [n.title for n in sb_.notes(spb_.id)] == ['Source'] and [f.name for f in sb_.files(spb_.id)] == ['Contrat_source.pdf'] and sb_.stored_path(sb_.files(spb_.id)[0]).read_bytes() == b'%PDF contrat', f'sync via a server ({"encrypted" if enc_ else "mirror"}): project, notes and documents reach the other computer')
    on_server = b''.join(x.read_bytes() for x in srv_s.rglob('*') if x.is_file())
    names_ = ' '.join(x.name for x in srv_s.rglob('*'))
    if enc_:
        ok(b'Rencontre' not in on_server and 'Contrat' not in names_, 'sync via an encrypted server: nothing readable there, names included')
    sb_.save_note(Note(None, spb_.id, '2026-12-02', 'De B', 'x'))
    cloud_sync.synchronize_via(sb_, dsb_, ksb_); cloud_sync.synchronize_via(sa_, dsa_, ksa_)
    ok('De B' in [n.title for n in sa_.notes(sp_.id)] and cloud_sync.push(dsa_, ksa_, cloud_sync.cache_dir(dsa_), sync.device_id(sa_)) == 0, 'sync via a server: back the other way, and nothing sent when nothing changed')
old_ = Database(tmp / 'oldsync' / 'carnet.db'); old_.set_setting('sync_folder', str(tmp / 'Carnet-Sync'))
adopt_shared_folder(old_)
ok(sync_destination(old_) is not None and sync_destination(old_).uri.endswith('Carnet-Sync') and not sync_destination(old_).encrypt and old_.get_setting('sync_folder') == '', 'the shared folder of earlier versions becomes a server')
# another computer sends over SSH into the folder of the media here and
# synchronises there: that folder becomes this computer's server, alone
from carnet.sync_service import adopt_base_mirror
ab_ = Database(tmp / 'adopt' / 'carnet.db'); ab_base = Path(tempfile.mkdtemp()); ab_.set_setting('default_media_base', str(ab_base))
ok(not adopt_base_mirror(ab_) and sync_destination(ab_) is None, 'mirror over SSH: nothing adopted while no other computer synchronises here')
(ab_base / 'Carnet' / 'sync' / 'devices' / sync.device_id(ab_)).mkdir(parents=True)
ok(not adopt_base_mirror(ab_), 'mirror over SSH: this computer alone there adopts nothing')
(ab_base / 'Carnet' / 'sync' / 'devices' / ('b' * 32)).mkdir()
ok(adopt_base_mirror(ab_) and Path(Gio.File.new_for_uri(sync_destination(ab_).uri).get_path()) == ab_base and not sync_destination(ab_).encrypt and ab_.get_setting('sync_auto') == '1', 'mirror over SSH: the folder another computer synchronises in becomes the server, switched on')
ok(not adopt_base_mirror(ab_) and len(cl.load_destinations(ab_)) == 1, 'mirror over SSH: adopted once')
class _A4: pass
_a4 = _A4(); _a4.db = ab_; abs_ = CloudService(_a4)
ok(abs_.default_destination() == '' and abs_.is_here(sync_destination(ab_)), 'mirror over SSH: the projects of this computer are never sent into its own folder')
# end to end: a laptop set up by an earlier version (the mirror in Carnet/
# of the folder of the media at home) follows the house alone once its
# Carnet moves the mirror into .carnet-mirror: nothing is sent again
from carnet.cloud_service import move_former_mirror as _emove
_eh = Path(tempfile.mkdtemp()); _edata = _eh / '.local' / 'share' / 'carnet'
_emdb = Database(_edata / 'carnet.db'); _ebase = _eh / 'Images' / 'Carnet'; _ebase.mkdir(parents=True); _emdb.set_setting('default_media_base', str(_ebase))
_eldb = Database(tmp / 'e2e-laptop' / 'carnet.db')
_elp = _eldb.save_project(Project(None, 'Kherson'))
_elm = _Media(None, _elp.id, 'photo', 'P/DSC_9.NEF', 'DSC_9.NEF', 5, 'k9', '', '2026-12-03T09:00:00'); _eldb.save_media([_elm])
_elf = Path(tempfile.mkdtemp()); (_elf / 'DSC_9.NEF').write_bytes(b'n' * 5)
def _eitems():
    return [cl.Item(_elm.uuid, _elf / 'DSC_9.NEF', 'media/P/DSC_9.NEF', 'photo', (_elf / 'DSC_9.NEF').stat().st_size, cl.signature_of(_elf / 'DSC_9.NEF'))]
_eld = cl.Destination('maison', 'Maison', _ebase.as_uri(), False)
cl.save_destinations(_eldb, [_eld]); _eldb.set_setting('sync_destination', 'maison')
cloud_sync.synchronize_via(_eldb, _eld, None)
ok(cl.send_project(_eld, None, cl.Manifest(_elp.uuid, 'Kherson'), _eitems()).sent == [_elm.uuid] and (_ebase / 'Carnet' / _elp.uuid / 'media' / 'P' / 'DSC_9.NEF').is_file() and (_ebase / 'Carnet' / 'sync' / 'devices' / sync.device_id(_eldb)).is_dir(), 'mirror end to end: an earlier version sent into Carnet/ of the folder of the media at home')
ok(adopt_base_mirror(_emdb), 'mirror end to end: the house synchronises through it')
cloud_sync.synchronize_via(_emdb, sync_destination(_emdb), None)
_emp = _emdb.find_project_by_uuid(_elp.uuid)
ok(_emp is not None and [m.uuid for m in _emdb.media(_emp.id)] == [_elm.uuid], 'mirror end to end: the project and its media reached the house')
_ephoto = Path(place_received(_emdb, _ebase, _emp)[0])
_emsvc = CloudService(type('_A', (), {'db': _emdb})())
ok(_emove(_emdb) and not (_ebase / 'Carnet').exists() and (_ebase / '.carnet-mirror' / _elp.uuid / 'placed').is_file() and (_edata / 'sync' / 'devices' / sync.device_id(_eldb)).is_dir() and _ephoto.read_bytes() == b'n' * 5, 'mirror end to end: placed in the folders of the house, then the mirror moved, nothing left in sight')
_emsvc.tell_where()
_erh = cl.remote_home
cl.remote_home = lambda server, cancellable=None: _Gio2.File.new_for_path(str(_eh))
try:
    _follow(_eldb, _eld)
finally:
    cl.remote_home = _erh
ok(_eld.uri == (_ebase / '.carnet-mirror').as_uri() and _eld.sync == str(_edata) and (cl.load_destinations(_eldb)[0].uri, cl.load_destinations(_eldb)[0].sync) == (_eld.uri, _eld.sync), 'mirror end to end: the laptop follows alone')
ok(not cl.check_project(_eld, None, _elp.uuid).bad and cl.send_project(_eld, None, cl.Manifest(_elp.uuid, 'Kherson'), _eitems()).sent == [] and cloud_sync.push(_eld, None, cloud_sync.cache_dir(_eld), sync.device_id(_eldb)) == 0, 'mirror end to end: nothing sent again, the copies still checked')
_eldb.save_note(Note(None, _elp.id, '2026-12-03', 'Du portable', 'x'))
cloud_sync.synchronize_via(_eldb, _eld, None); cloud_sync.synchronize_via(_emdb, sync_destination(_emdb), None)
ok('Du portable' in [n.title for n in _emdb.notes(_emp.id)] and not (_ebase / '.carnet-mirror' / 'sync').exists(), 'mirror end to end: the synchronisation goes on, beside the database of the house')
# a disk of the house unplugged: what was placed on it is unavailable,
# never lost, never made again from the laptop
_eaway = _ephoto.parent.parent.with_name('away'); _ephoto.parent.parent.rename(_eaway)
_echeck = cl.check_project(_eld, None, _elp.uuid)
(_elf / 'DSC_9.NEF').write_bytes(b'm' * 6)
_erep = cl.send_project(_eld, None, cl.Manifest(_elp.uuid, 'Kherson'), _eitems())
ok(_echeck.unavailable == [_elm.uuid] and not _echeck.bad and _erep.failed == {_elm.uuid: 'unavailable'} and not _ephoto.parent.exists(), f'mirror end to end: placed on a disk unplugged, unavailable, never made again from here ({_echeck}, {_erep})')
_eaway.rename(_ephoto.parent.parent)
ok(cl.send_project(_eld, None, cl.Manifest(_elp.uuid, 'Kherson'), _eitems()).sent == [_elm.uuid] and _ephoto.read_bytes() == b'm' * 6, 'mirror end to end: the disk back, the new version goes there')
# a file placed at home and removed there by hand, its disk there: the
# house forgets where it was, the laptop's check finds it missing, sends it
# again, the house places it anew; its disk unplugged: nothing changes
_emir = _ebase / '.carnet-mirror'
_ekroot = Path(_emdb.kind_roots(_emp.uuid)['photo'])
_ekaway = _ekroot.with_name('away'); _ekroot.rename(_ekaway)
place_received(_emdb, _emir, _emp)
ok(_elm.uuid in cl.read_placed_here(_emir / _elp.uuid) and not _ekroot.exists(), 'mirror end to end: a file placed on a disk unplugged stays where it was placed')
_ekaway.rename(_ekroot)
_ephoto.unlink()
place_received(_emdb, _emir, _emp)
ok(_elm.uuid not in cl.read_placed_here(_emir / _elp.uuid) and _elm.uuid not in _emdb.media_paths(_emdb.media(_emp.id)), 'mirror end to end: removed by hand, its disk there: forgotten where it was')
_echeck2 = cl.check_project(_eld, None, _elp.uuid)
_erep2 = cl.send_project(_eld, None, cl.Manifest(_elp.uuid, 'Kherson'), _eitems())
ok(_echeck2.missing == [_elm.uuid] and _erep2.sent == [_elm.uuid] and (_emir / _elp.uuid / 'media' / 'P' / 'DSC_9.NEF').is_file(), f'mirror end to end: the laptop finds it missing and sends it again ({_echeck2}, {_erep2})')
ok(place_received(_emdb, _emir, _emp) == [str(_ephoto)] and _ephoto.read_bytes() == b'm' * 6 and not cl.check_project(_eld, None, _elp.uuid).bad, 'mirror end to end: placed anew, checked there')
# a media removed in Carnet at home is never sent again
_elsvc = CloudService(type('_A', (), {'db': _eldb})())
_emdb.forget_media([m.id for m in _emdb.media(_emp.id)])
cloud_sync.synchronize_via(_emdb, sync_destination(_emdb), None); cloud_sync.synchronize_via(_eldb, _eld, None)
_ephoto.unlink(); place_received(_emdb, _emir, _emp)
ok(_eldb.media(_elp.id) == [] and not [i for i in _elsvc.items(_elp, _elsvc.settings(_elp), None) if i.key.startswith(_elm.uuid)] and cl.send_project(_eld, None, cl.Manifest(_elp.uuid, 'Kherson'), []).sent == [], 'mirror end to end: a media removed in Carnet is never sent again')
_eld.uri = (_eh / 'absent' / '.carnet-mirror').as_uri()
try:
    cloud_sync.synchronize_via(_eldb, _eld, None); _esync = True
except cl.CloudError:
    _esync = False
ok(_esync, 'mirror end to end: the synchronisation never waits for the disk of the media')
# adding one of my computers starts the synchronisation through it
from carnet.cloud_prefs import should_sync_through
sst_ = Database(tmp / 'sst' / 'carnet.db')
ok(should_sync_through(sst_, cl.Destination('m', 'Maison', 'sftp://maison/home/e', False)) and not should_sync_through(sst_, cl.Destination('h', 'Hébergeur', 'davs://h/x', True)), 'adding a server: synchronised through one of my computers, never a hosting service')
sst_.set_setting('sync_destination', 'autre')
ok(not should_sync_through(sst_, cl.Destination('m', 'Maison', 'sftp://maison/home/e', False)), 'adding a server: a synchronisation already chosen is kept')
sst_.set_setting('sync_destination', ''); sst_.set_setting('sync_auto', '0')
ok(not should_sync_through(sst_, cl.Destination('m', 'Maison', 'sftp://maison/home/e', False)), 'adding a server: a synchronisation turned off stays off')
from types import SimpleNamespace as _SsNs
from carnet.sync_service import SyncService as _SsS
_ssa = Database(tmp / 'ssauto' / 'carnet.db')
ok(_SsS.automatic.fget(_SsNs(db=_ssa, destination=object())) and not _SsS.automatic.fget(_SsNs(db=_ssa, destination=None)) and not _SsS.automatic.fget(_SsNs(db=sst_, destination=object())), 'synchronisation: automatic once a server is chosen, unless turned off')
# pins sorted by category: kept, synchronised, backed up
from carnet.db import Pin as _Pin
pa2 = Database(tmp / 'pins_a' / 'carnet.db'); pb2 = Database(tmp / 'pins_b' / 'carnet.db')
pp2 = pa2.save_project(Project(None, 'Lviv'))
pa2.save_pin(_Pin(None, pp2.id, 49.84, 24.03, 'Checkpoint nord', 'Fermé la nuit', category='danger'))
psh = Path(tempfile.mkdtemp()); sync.synchronize(pa2, psh); sync.synchronize(pb2, psh)
ok([p.category for p in pb2.pins(pb2.find_project_by_uuid(pp2.uuid).id)] == ['danger'], 'pins: their category synchronised')
pz2 = tmp / 'pins.zip'; backup.export_backup(pa2, pz2); pc2 = Database(tmp / 'pins_c' / 'carnet.db'); backup.import_backup(pc2, pz2)
ok([p.category for p in pc2.pins(pc2.find_project_by_uuid(pp2.uuid).id)] == ['danger'], 'pins: their category in backups')
# the mirror with nothing to do: the laptop sends there by default, the
# computer that has the mirror never copies it onto itself
from carnet.cloud_service import CloudService as _CS
lap_ = Database(tmp / 'mlap' / 'carnet.db'); home2 = Database(tmp / 'mhome' / 'carnet.db')
mirror2 = Path(tempfile.mkdtemp())
for d_ in (lap_, home2):
    cl.save_destinations(d_, [cl.Destination('nas', 'Maison', 'sftp://maison/x', False)])
    d_.set_setting('sync_destination', 'nas')
class _A2: pass
la_ = _A2(); la_.db = lap_; ho_ = _A2(); ho_.db = home2
slap, shome = _CS(la_), _CS(ho_)
shome.set_mirror_folder(shome.destinations()[0], str(mirror2))
mp_ = lap_.save_project(Project(None, 'Kherson'))
ok(slap.settings(mp_).destination == 'nas' and shome.settings(mp_).destination == '', 'mirror: projects of the laptop go to it by default, not those of the computer that has it')
hp_ = home2.save_project(Project(None, 'Kherson', uuid=mp_.uuid))
inside_ = mirror2 / 'Carnet' / hp_.uuid / 'media' / 'P'; inside_.mkdir(parents=True); (inside_ / 'a.jpg').write_bytes(b'x' * 10)
home2.set_media_root(hp_.uuid, str(mirror2 / 'Carnet' / hp_.uuid / 'media'))
home2.save_media(_Media(None, hp_.id, 'photo', 'P/a.jpg', 'a.jpg', 10, 'k', '', '2026-12-02T10:00:00'))
st_ = shome.settings(hp_); st_.destination = 'nas'
ok([i.key for i in shome.items(hp_, st_, None)] == [], 'mirror: the media already in it are not sent onto themselves')
lib2_ = Path(tempfile.mkdtemp()); (lib2_ / 'P').mkdir(); (lib2_ / 'P' / 'a.jpg').write_bytes(b'y' * 10)
home2.set_kind_root(hp_.uuid, 'photo', str(lib2_))
sent_ = [i for i in shome.items(hp_, st_, None) if i.relative == 'media/P/a.jpg']
ok(len(sent_) == 1 and sent_[0].path == lib2_ / 'P' / 'a.jpg', 'cloud: a photo of the library is sent from there')
home2.set_kind_root(hp_.uuid, 'photo', '')
# the alert of the media received waiting to be placed follows the
# placing live: a signal only when what waits changes, or the mirror moved
from carnet.cloud_service import NO_FOLDER as _NOF, NOT_KNOWN as _NOK
_wsvc = _CS(ho_); _wsig = []
_wsvc.connect('placing-changed', lambda _s: _wsig.append(dict(_s.waiting)))
_wsvc._placed_done([], False, {_NOF: 2}); _wsvc._placed_done([], False, {_NOF: 2})
ok(_wsig == [{_NOF: 2}], f'placing: a signal when the media waiting change, none when they stay the same ({_wsig})')
_wsvc._placed_done([], False, {_NOF: 2, _NOK: 0}); _wsvc._placed_done([], False, {_NOF: 1, _NOK: 1})
ok(_wsig == [{_NOF: 2}, {_NOF: 1, _NOK: 1}], f'placing: a reason that changes is a change, a reason at zero is none ({_wsig})')
_wsvc.tell_where = lambda: None
_wsvc._placed_done([], True, {_NOF: 1, _NOK: 1}); _wsvc._placed_done([], False, {}); _wsvc._placed_done([], False, None)
ok(_wsig[2:] == [{_NOF: 1, _NOK: 1}, {}], f'placing: a signal when the mirror moved, and when nothing waits any more ({_wsig})')
gi.require_version('Adw', '1')
from gi.repository import Adw as _WAdw, Gtk as _WGtk
if _WGtk.init_check():
    _WAdw.init()
    from carnet.cloud_prefs import CloudPrefs as _WCP
    _wapp = type('_WApp', (), {'cloud': _wsvc, 'db': home2})()
    _wcp = _WCP(type('_WD', (), {'app': _wapp, 'db': home2})())
    _wcp.servers = _WAdw.PreferencesGroup(); _wwin = _WGtk.Window(child=_wcp.servers)
    _wcp._show_servers(); _wcp.follow(); _wcp.follow()
    def _wtitles():
        return [r.get_title() for r in _wcp._server_rows if isinstance(r, _WAdw.ActionRow)]
    _wn = len(_wcp._server_rows)
    _wsvc._placed_done([], False, {_NOF: 3})
    ok(len(_wcp._server_rows) == _wn + 1 and _wcp._waiting_row is not None and '3' in _wcp._waiting_row.get_title() and 'disk' in _wcp._waiting_row.get_subtitle(), f'placing: the alert appears on the open page ({_wtitles()})')
    _wsvc._placed_done([], False, {_NOK: 1})
    ok(len(_wcp._server_rows) == _wn + 1 and '1' in _wcp._waiting_row.get_title() and 'disk' not in _wcp._waiting_row.get_subtitle(), f'placing: the alert is updated, one line only ({_wtitles()})')
    _wsvc._placed_done([], False, {})
    ok(len(_wcp._server_rows) == _wn and _wcp._waiting_row is None, 'placing: the alert goes when nothing waits any more')
    _wh = _wcp._placing_handler
    _wcp.unfollow(); _wcp.unfollow()
    ok(_wh and not _wsvc.handler_is_connected(_wh) and not _wcp._placing_handler, 'placing: the page closed lets the service go')
    _wcp.follow(); _wh = _wcp._placing_handler
    _wwin.set_child(None); _wwin.destroy()
    _wsvc._placed_done([], False, {_NOF: 5})
    ok(not _wsvc.handler_is_connected(_wh) and _wcp._waiting_row is None, 'placing: a page gone with its window lets go at the next signal, untouched')
else:
    print('SKIP placing alert on the page (no display)')
# RAW files, videos and sounds are never modified: their metadata go
# into an XMP file beside them; only JPEG (and alike) are written inside
from carnet import xmp as _x
untouched_dir = Path(tempfile.mkdtemp())
ok_all = True
for ext in ('.NEF', '.ARW', '.CR3', '.DNG', '.RAF', '.ORF', '.RW2', '.MOV', '.mp4', '.mkv', '.WAV', '.mp3', '.ogg'):
    f_ = untouched_dir / f'file{ext}'; f_.write_bytes(b'original bytes ' + ext.encode())
    before_ = f_.read_bytes()
    written_ = _x.write(f_, _x.Fields(caption='Légende', rating=4, label='red', latitude=13.5, longitude=2.1))
    ok_all &= (not _x.writes_inside(f_)) and written_ != f_ and written_.suffix == '.xmp' and f_.read_bytes() == before_
ok(ok_all and _x.writes_inside(Path('a.JPG')), 'RAW of every maker, videos and sounds: never modified, metadata beside them')
# the project's media folder, changed behind Carnet's back
from carnet import folder_watch as _fw, media as _md
fw_root = Path(tempfile.mkdtemp())
def _put(rel, data, age=3600):
    f = fw_root / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(data)
    t = time.time() - age; import os as _os; _os.utime(f, (t, t)); return f
_put('Photos/a.NEF', b'aaaa'); _put('Photos/b.JPG', b'bbbbb')
fa = _md.checksum(fw_root / 'Photos/a.NEF'); fb = _md.checksum(fw_root / 'Photos/b.JPG')
ma = _Media(None, 1, 'photo', 'Photos/a.NEF', 'a.NEF', 4, 'a.nef|4', fa, uuid='ua')
mb = _Media(None, 1, 'photo', 'Photos/b.JPG', 'b.JPG', 5, 'b.jpg|5', fb, uuid='ub')
ok(not _fw.look(fw_root, [ma, mb], {}).changed, 'folder as Carnet left it: nothing to do')
_put('Sons/zoom.WAV', b'RIFF....'); _put('Photos/copie/a.NEF', b'aaaa'); _put('.cache/x.JPG', b'x')
_put('Livraison/01.jpg', b'jj'); _put('Livraison/captions.csv', b'c'); _put('Developpees/a.jpg', b'dd')
_put('Photos/notes.txt', b't'); _put('Photos/recent.JPG', b'rr', age=2)
ch = _fw.look(fw_root, [ma, mb], {}, skip=[fw_root / 'Developpees'])
ok([p.relative_to(fw_root).as_posix() for p in ch.new] == ['Sons/zoom.WAV'] and ch.settling, f'new files adopted; copies, hidden, deliveries, developed, recent left alone ({ch.new})')
(fw_root / 'Photos/b.JPG').rename(fw_root / 'Photos/b-moved.JPG')
ch = _fw.look(fw_root, [ma, mb], {}, skip=[fw_root / 'Developpees'])
ok(ch.moved == {'ub': fw_root / 'Photos/b-moved.JPG'} and not ch.missing and all(p.name != 'b-moved.JPG' for p in ch.new), 'a file moved within the folder is followed')
(fw_root / 'Photos/b-moved.JPG').unlink()
ch = _fw.look(fw_root, [ma, mb], {})
ok(ch.missing == ['ub'] and not ch.moved, 'a deleted file is missing')
ch = _fw.look(fw_root, [ma, mb], {}, adopt=False)
ok(not ch.new, 'a mirror: nothing adopted')
# a media removed from the project: its file, left there, never adopted again
rmdb_a = Database(tmp / 'rm_a' / 'carnet.db'); rmdb_b = Database(tmp / 'rm_b' / 'carnet.db')
rp_ = rmdb_a.save_project(Project(None, 'Retrait'))
rz_ = _Media(None, rp_.id, 'audio', 'Sons/zoom.WAV', 'ZOOM0001.WAV', 8, 'zoom.wav|8', '', uuid='uz'); rmdb_a.save_media([rz_])
rsh_ = Path(tempfile.mkdtemp()); sync.synchronize(rmdb_a, rsh_); sync.synchronize(rmdb_b, rsh_)
rmdb_a.forget_media([rmdb_a.media_by_uuid('uz').id])
gone_a = rmdb_a.removed_files(rp_.uuid)
ch = _fw.look(fw_root, [ma, mb], {}, removed=gone_a)
ok(gone_a == {'zoom.wav|8', 'zoom0001.wav|8'} and all(p.name != 'zoom.WAV' for p in ch.new), f'a removed media: its file left in the folder is not imported again ({gone_a}, {ch.new})')
sync.synchronize(rmdb_a, rsh_); sync.synchronize(rmdb_b, rsh_)
ok(rmdb_b.media_by_uuid('uz') is None and rmdb_b.removed_files(rp_.uuid) == gone_a, 'a removed media: the other computer does not import its file again either')
# the folder of developed photos: the project's, else every project's
from carnet.media import developed_folder as _devf
dv_db = Database(Path(tempfile.mkdtemp()) / 'c.db')
ok(_devf(dv_db, 'p1') == '', 'developed photos: no folder')
dv_db.set_setting('developed_folder', '/home/x/Exports')
ok(_devf(dv_db, 'p1') == '/home/x/Exports', 'developed photos: the folder of every project')
dv_db.set_setting('developed_folder:p1', '/home/x/Sahel')
ok(_devf(dv_db, 'p1') == '/home/x/Sahel' and _devf(dv_db, 'p2') == '/home/x/Exports', 'developed photos: a project may have its own')
# GPS tracks imported several times a day: merged, never doubled
from carnet import geo as _geo
from datetime import datetime as _dt, timezone as _tz, date as _date
def _pts(hours):
    return [(_dt(2026, 12, 2, h, m, tzinfo=_tz.utc), 13.5 + h / 100, 2.1 + m / 1000) for h in hours for m in (0, 30)]
morning = _geo.Track('Colota', _pts([8, 9]), [('Puits', 13.51, 2.11)])
whole_day = _geo.Track('Colota', _pts([8, 9, 14, 15]) + [(_dt(2026, 11, 1, 9, 0, tzinfo=_tz.utc), 1.0, 1.0)], [('Puits', 13.51, 2.11), ('Marché', 13.6, 2.2)])
r1 = _geo.merge(None, [], morning, _date(2026, 11, 28), _date(2026, 12, 8))
ok(r1.added == 4 and r1.track.merged and len(r1.waypoints) == 1, 'track: first import kept')
r1b = _geo.merge(r1.track, [], morning, _date(2026, 11, 28), _date(2026, 12, 8))
ok(r1b.added == 0 and r1b.known == 4 and not r1b.waypoints, 'track: the same export again adds nothing')
r2 = _geo.merge(r1.track, [], whole_day, _date(2026, 11, 28), _date(2026, 12, 8), places=[('puits', 13.510001, 2.11)])
ok(r2.added == 4 and r2.known == 4 and r2.outside == 1 and len(r2.track.points) == 8 and [w[0] for w in r2.waypoints] == ['Marché'], f'track: the rest of the day added, the morning not doubled, other dates left out ({r2.added}, {r2.known}, {r2.outside})')
ok(_geo.merge(None, [_geo.Track('old', _pts([8]))], morning).added == 2, 'track: points of a track imported before are not doubled')
ok(_geo.merge(None, [_geo.Track('other', [(t, 0.0, 0.0) for t, _a, _o in _pts([8, 9])])], morning).added == 4, 'track: the same times elsewhere (another device) are not the same points')
gpx_ = Path(tempfile.mkdtemp()) / 't.gpx'; _geo.write_gpx(r2.track, gpx_)
back_ = _geo.read_gpx(gpx_)
ok(back_.merged and back_.points == r2.track.points and len(back_.waypoints) == 2 and gpx_.read_text().count('<trkseg>') == 2, 'track: written as GPX and read back (segments where it stopped)')
# GPS tracks: a day exported and imported two or three times, as it goes
# on, with real GPX files (what the phone writes, what Carnet keeps)
_gday = Path(tempfile.mkdtemp())
def _gpx_file(name, minutes, day=2, wpts=(), offset='Z', fraction=''):
    """A phone's export: a point each minute of `minutes` (from midnight UTC)."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gpx version="1.1" creator="phone" xmlns="http://www.topografix.com/GPX/1/1">']
    out += [f'<wpt lat="{la}" lon="{lo}"><name>{n}</name></wpt>' for n, la, lo in wpts]
    out.append('<trk><name>Track</name><trkseg>')
    for m in minutes:
        h, mm = divmod(m, 60)
        when = f'2026-12-{day:02d}T{h:02d}:{mm:02d}:00{fraction}Z'
        if offset != 'Z':           # the same moment, in local time
            when = _dt.fromisoformat(when.replace('Z', '+00:00')).astimezone(
                _dt.fromisoformat('2026-01-01T00:00:00' + offset).tzinfo).isoformat()
        out.append(f'<trkpt lat="{13.5 + m / 10000:.9f}" lon="{2.1 + m / 20000:.9f}"><time>{when}</time></trkpt>')
    out.append('</trkseg></trk></gpx>')
    path = _gday / name
    path.write_text('\n'.join(out))
    return path
class _GpsFolder:
    """The project's GPS folder and its pins, imported into as the map does."""
    def __init__(self):
        self.folder = Path(tempfile.mkdtemp()); self.pins = []; self.n = 0
    def files(self):
        return sorted(self.folder.glob('*.gpx'))
    def tracks(self):
        return [_geo.read_gpx(f) for f in self.files()]
    def kept(self):
        kept = [t for t in self.tracks() if t.merged]
        return kept[0] if len(kept) == 1 else None
    def add(self, path):
        stored = self.files()
        result = _geo.import_track([_geo.read_gpx(f) for f in stored], _geo.read_gpx(path),
                                   _date(2026, 12, 1), _date(2026, 12, 6), self.pins)
        if result.added or result.waypoints:
            self.n += 1
            _geo.write_gpx(result.track, self.folder / f'track-{self.n}.gpx')
            for old in stored:
                if _geo.read_gpx(old).merged:
                    old.unlink()
            self.pins += result.waypoints
        return result
def _unique(track):
    times = [p[0] for p in track.points]
    return len(times) == len(set(times)) and times == sorted(times)
g = _GpsFolder()
r = g.add(_gpx_file('matin.gpx', range(480, 600), wpts=[('Puits', '13.512344996', '2.112345004')]))
ok(r.added == 120 and r.known == 0 and len(g.pins) == 1, 'GPX imports: the morning, first import of the day')
r = g.add(_gpx_file('midi.gpx', range(480, 840)))
ok(r.added == 240 and r.known == 120 and len(g.kept().points) == 360, f'GPX imports: the day goes on, a second export: only the afternoon added ({r.added}, {r.known})')
r = g.add(_gpx_file('soir.gpx', range(480, 1140), wpts=[('Puits', '13.512344996', '2.112345004'), ('Marché', '13.6', '2.2')]))
ok(r.added == 300 and r.known == 360 and [w[0] for w in r.waypoints] == ['Marché'] and len(g.kept().points) == 660 and _unique(g.kept()), f'GPX imports: a third, longer export: the evening added, nothing doubled ({r.added}, {r.known})')
ok(len(g.files()) == 1 and len(g.kept().waypoints) == 2, 'GPX imports: one track kept, the older ones replaced')
before = g.files()
r = g.add(_gday / 'soir.gpx')
ok(r.added == 0 and r.known == 660 and not r.waypoints and g.files() == before, 'GPX imports: the same export again adds nothing, the track not rewritten')
r = g.add(_gday / 'matin.gpx')
ok(r.added == 0 and r.known == 120 and len(g.kept().points) == 660, 'GPX imports: an older, shorter export imported after the longer one adds nothing')
# overlapping exports, out of order, and the same moments written otherwise
g = _GpsFolder()
ok(g.add(_gpx_file('b.gpx', range(660, 960))).added == 300, 'GPX overlaps: an export of the middle of the day')
r = g.add(_gpx_file('a.gpx', range(480, 720)))
ok(r.added == 180 and r.known == 60, f'GPX overlaps: one ending inside it: only what came before ({r.added}, {r.known})')
r = g.add(_gpx_file('c.gpx', range(420, 1200)))
ok(r.added == 300 and r.known == 480 and len(g.kept().points) == 780 and _unique(g.kept()), f'GPX overlaps: one around both: only both ends added ({r.added}, {r.known})')
r = g.add(_gpx_file('local.gpx', range(420, 1200), offset='+01:00', fraction='.400'))
ok(r.added == 0 and r.known == 780, f'GPX overlaps: the same moments in local time, with fractions of a second, are the same points ({r.added})')
r = g.add(_gpx_file('d3.gpx', range(480, 600), day=3))
ok(r.added == 120 and len(g.kept().points) == 900 and _unique(g.kept()), 'GPX overlaps: the next day completes the same track')
# a waypoint whose pin was moved or removed does not come back: Carnet's
# file keeps 7 decimals, the phone's more, on either side of a rounding
g = _GpsFolder()
r = g.add(_gpx_file('w1.gpx', range(480, 490), wpts=[('Puits', '13.512344996', '2.112345004'), ('Gué', '-6.904305033', '1.0')]))
ok(len(r.waypoints) == 2, 'GPX waypoints: first import makes pins')
g.pins = []                         # the person removed or moved them
r = g.add(_gday / 'w1.gpx')
ok(not r.waypoints and r.added == 0, f'GPX waypoints: removed pins not brought back by the same export ({r.waypoints})')
ok(len(_geo.merge(None, [], _geo.Track('x', [], [('Puits', 13.6, 2.1)]), places=[('Puits', 13.51, 2.11)]).waypoints) == 1, 'GPX waypoints: another place of the same name is new')
# two computers each kept a track of the same day (synchronisation)
g = _GpsFolder()
g.add(_gpx_file('pc1.gpx', range(480, 720)))
(g.folder / 'track-1.gpx').rename(g.folder / 'computer-1.gpx')
g2 = _GpsFolder(); g2.add(_gpx_file('pc2.gpx', range(600, 900)))
(g2.folder / 'track-1.gpx').rename(g.folder / 'computer-2.gpx')
ok(len([t for t in g.tracks() if t.merged]) == 2, 'GPX two computers: two kept tracks')
r = g.add(_gpx_file('pc3.gpx', range(840, 960)))
ok(r.added == 60 and r.known == 60 and len(g.files()) == 1 and len(g.kept().points) == 480 and _unique(g.kept()), f'GPX two computers: their tracks become one, nothing doubled ({r.added}, {len(g.kept().points)})')
# a GPX file put among the project's files by hand is not a kept track
g = _GpsFolder()
import shutil as _sh; _sh.copy(_gpx_file('raw.gpx', range(480, 600)), g.folder / 'raw.gpx')
r = g.add(_gpx_file('raw2.gpx', range(480, 660)))
ok(r.added == 60 and r.known == 120 and len(g.files()) == 2, 'GPX imports: the points of another GPX file of the project are not taken again')
# a folder per kind of media, and a library shared by every projects
kdb = Database(Path(tempfile.mkdtemp()) / 'k.db')
kp = kdb.save_project(Project(None, 'Sahel', '2026-12-01', '2026-12-03'))
kq = kdb.save_project(Project(None, 'Autre', '2026-12-03', '2026-12-03'))
kbase = Path(tempfile.mkdtemp()) / 'Sahel'; klib = Path(tempfile.mkdtemp()) / 'Numérique'
kdb.set_media_root(kp.uuid, str(kbase))
ok(kdb.kind_roots(kp.uuid) == {'photo': str(kbase), 'video': str(kbase), 'audio': str(kbase)}, 'kinds: in the media folder by default')
kdb.set_kind_root(kp.uuid, 'photo', str(klib))
import dataclasses
kdb.set_setting('default_template_photo', '{date}/{name}{ext}')
kp = kdb.get_project(kp.id)
kph = _Media(None, kp.id, 'photo', '2026-12-02/DSC_1.NEF', 'DSC_1.NEF', 3, 'dsc_1.nef|3', uuid='kph')
kvi = _Media(None, kp.id, 'video', 'Videos/C1.MP4', 'C1.MP4', 3, 'c1.mp4|3', uuid='kvi')
ok(kdb.locate(kph, kdb.kind_roots(kp.uuid)) == klib / '2026-12-02/DSC_1.NEF' and kdb.locate(kvi, kdb.kind_roots(kp.uuid)) == kbase / 'Videos/C1.MP4', 'kinds: each found in its own folder')
ok(_fw.template_folders('{date}/{name}{ext}', 'Sahel', _date(2026, 12, 1), _date(2026, 12, 3)) == ['2026-12-01', '2026-12-02', '2026-12-03'] and _fw.template_folders('{project}/rush/{name}{ext}', 'Sahel', _date(2026, 12, 1), _date(2026, 12, 3)) == ['Sahel/rush'] and _fw.template_folders('{camera}/{name}{ext}', 'S', _date(2026, 12, 1), None) is None and _fw.template_folders('{name}{ext}', 'S', _date(2026, 12, 1), None) is None, 'library: the subfolders a template gives for the days of the reportage')
for rel, data in (('2026-12-02/DSC_1.NEF', b'abc'), ('2026-12-02/DSC_2.NEF', b'new'), ('2026-11-15/VACANCES.NEF', b'perso'), ('2026-12-03/AUTRE.NEF', b'other'), ('2026-12-03/SAHEL_3.NEF', b'mine')):
    f_ = klib / rel; f_.parent.mkdir(parents=True, exist_ok=True); f_.write_bytes(data); import os as _os; _os.utime(f_, (time.time() - 3600,) * 2)
(kbase / 'Videos').mkdir(parents=True); (kbase / 'Videos' / 'C1.MP4').write_bytes(b'vvv'); (kbase / 'Videos' / 'C2.MP4').write_bytes(b'v2'); _os.utime(kbase / 'Videos' / 'C2.MP4', (time.time() - 3600,) * 2)
kdb.set_media_root(kq.uuid, str(Path(tempfile.mkdtemp()))); kdb.set_kind_root(kq.uuid, 'photo', str(klib))
kdb.save_media(_Media(None, kq.id, 'photo', '2026-12-03/AUTRE.NEF', 'AUTRE.NEF', 5, 'autre.nef|5', uuid='kother'))
kpl = _fw.places(kdb, kp, [kph, kvi], {})
lib_place = [p_ for p_ in kpl if p_.root == klib][0]
ok(lib_place.scopes is not None and klib / '2026-12-02' in lib_place.scopes and [p_ for p_ in kpl if p_.root == kbase][0].scopes is None, 'library: only the project\'s subfolders; its own folder: all of it')
kch = _fw.look(kpl, [kph, kvi], {}, foreign=_fw.others_files(kdb, kp))
got_ = sorted(p.relative_to(kch.roots[p]).as_posix() for p in kch.new)
ok(got_ == ['2026-12-02/DSC_2.NEF', '2026-12-03/SAHEL_3.NEF', 'Videos/C2.MP4'], f'library: new files of the reportage days adopted; other days and other projects\' files left alone ({got_})')
# restored media go back into the folder of their kind
from carnet.media import Placement, restore_roots, set_restored_roots
rfold = Path(tempfile.mkdtemp()); rlib = Path(tempfile.mkdtemp()); rown = Path(tempfile.mkdtemp())
rr_ = restore_roots({'photo': str(rlib), 'video': '', 'audio': ''}, rfold / 'P')
ok(rr_ == {'photo': rlib, 'video': rfold / 'P', 'audio': rfold / 'P'}, 'restore: the folders of the Preferences, else the restore folder')
ok(restore_roots({'photo': str(rlib)}, rfold, {'photo': str(rown), 'video': '/nowhere/here'})['photo'] == rown and restore_roots({}, rfold, {'video': '/nowhere/here'})['video'] == rfold, 'restore: the project\'s own folders when still there')
pl_ = Placement(rr_, ['2026-12-02/A.NEF', '2026-12-02/A.xmp', '2026-12-02/B.JPG.xmp', 'Sahel/rush/C.MOV', 'Sahel/rush/C.xmp', 'Sahel/audio/D.WAV'])
ok(pl_('2026-12-02/A.NEF') == rlib / '2026-12-02/A.NEF' and pl_('2026-12-02/A.xmp') == rlib / '2026-12-02/A.xmp' and pl_('Sahel/rush/C.xmp') == rfold / 'P' / 'Sahel/rush/C.xmp' and pl_('Sahel/audio/D.WAV').parent == rfold / 'P' / 'Sahel/audio' and pl_.kind('2026-12-02/B.JPG.xmp') == 'photo', 'restore: each file, and its XMP, into the folder of its kind')
set_restored_roots(kdb, kp.uuid, rfold / 'P', rr_)
ok(kdb.media_root(kp.uuid) == str(rfold / 'P') and kdb.own_kind_roots(kp.uuid) == {'photo': str(rlib)}, 'restore: the kinds remembered where they came back')
kv_ = vault.VaultContent('puuid', vdir / 'backup.zip', '/media/x', content.files, {'photo': str(rown)})
vfile2 = vdir / 'v2.carnetvault'
m2_ = vault.write_vault(vfile2, 'a long passphrase', kv_)
ok(m2_['kind_roots'] == {'photo': str(rown)}, 'vault: the folders of each kind kept')
vault.open_vault(vfile2, 'a long passphrase', vdir / 'p2.zip', lambda m: Placement(restore_roots({}, vdir / 'back2', m['kind_roots']), m['files']))
ok((rown / 'Photos' / 'a.NEF').exists() and (rown / 'Photos' / 'a.xmp').exists() and not (vdir / 'back2' / 'Photos').exists(), 'vault: media back into their kind\'s folder')
back3_ = Path(tempfile.mkdtemp())
lst3_ = cl.list_projects(plain_, None)[0]
pl3_ = Placement({'photo': back3_ / 'm', 'video': back3_ / 'v', 'audio': back3_ / 's'}, [str(e['path'])[6:] for e in lst3_.files.values() if str(e.get('path', '')).startswith('media/')])
ok(not cl.fetch_project(plain_, None, lst3_, back3_ / 'p.zip', pl3_) and (back3_ / 's' / 'Sons' / 'son.wav').exists() and (back3_ / 'v' / 'film.mov').exists(), 'cloud: media brought back into the folder of their kind')
# what RAW editors change in the XMP files comes back into Carnet
from carnet import xmp_watch, xmp as _xmp
from datetime import timezone
xw = Path(tempfile.mkdtemp()); (xw / 'DSC_9.NEF').write_bytes(b'raw')
xm = _Media(None, 1, 'photo', 'DSC_9.NEF', 'DSC_9.NEF', 3, 'k', uuid='xw1', tags=['or'], rating=2, label='', caption='Mine')
xm.updated_at = '2026-12-01T10:00:00.000Z'
_xmp.write_sidecar(xw / 'DSC_9.NEF', _xmp.fields_for(xm, 'Sahel', {}))
old_ = datetime(2026, 12, 1, 10, 0, 1, tzinfo=timezone.utc).timestamp()
for f_ in xw.glob('*.xmp'): os.utime(f_, (old_, old_))
xseen = {}
ok(xmp_watch.look([(xm, xw / 'DSC_9.NEF')], xseen) == [], 'xmp watch: the sidecars Carnet wrote change nothing')
dt_ = (xw / 'DSC_9.NEF.xmp')
dt_.write_text(dt_.read_text().replace('<x:xmpmeta ', '<x:xmpmeta xmlns:darktable="http://darktable.sf.net/" ').replace('<xmp:Rating>2</xmp:Rating>', '<xmp:Rating>5</xmp:Rating>').replace('<rdf:li>or</rdf:li>', '<rdf:li>or</rdf:li><rdf:li>Niger</rdf:li><rdf:li>darktable|format|nef</rdf:li>').replace('</rdf:Description>', '<darktable:xmp_version>5</darktable:xmp_version><darktable:colorlabels><rdf:Seq><rdf:li>2</rdf:li></rdf:Seq></darktable:colorlabels></rdf:Description>'))
got_ = xmp_watch.look([(xm, xw / 'DSC_9.NEF')], xseen)
ok(len(got_) == 1 and got_[0].values == {'rating': 5, 'label': 'green', 'tags': ['or', 'Niger']}, f'xmp watch: darktable\'s rating, colour label and tags taken ({got_ and got_[0].values})')
ok(got_[0].program == 'darktable', f'xmp watch: darktable named ({got_[0].program!r})')
from carnet.media_page import taken_message as _tm
ok(_tm(got_) == 'darktable changed the rating, the colour label and the keywords of 1 media', f'xmp watch: what was taken said plainly ({_tm(got_)})')
ok(_tm([xmp_watch.Outside('a', xw, {'rating': 1}, 'Lightroom'), xmp_watch.Outside('b', xw, {'tags': ['x']}, 'Lightroom')]) == 'Lightroom changed the rating and the keywords of 2 media', 'xmp watch: two media, one program')
ok(_tm([xmp_watch.Outside('a', xw, {'caption': 'c'}, '')]) == 'Another program changed the caption of 1 media', 'xmp watch: a program that does not say its name')
ok(_tm([xmp_watch.Outside('a', xw, {'rating': 1}, 'darktable'), xmp_watch.Outside('b', xw, {'rating': 2}, 'Lightroom')]) == 'darktable and Lightroom changed the rating of 2 media' and _tm([xmp_watch.Outside('a', xw, {'rating': 1}, 'darktable'), xmp_watch.Outside('b', xw, {'rating': 2}, '')]) == 'darktable and another program changed the rating of 2 media', 'xmp watch: several programs named together')
import gettext as _gt_fr
_fr_tr = _gt_fr.translation('carnet', str(Path(__file__).resolve().parent.parent / '.run' / 'locale'), ['fr'], fallback=True)
if isinstance(_fr_tr, _gt_fr.GNUTranslations):
    ok(_fr_tr.ngettext('%(programs)s changed %(fields)s of %(count)d media', '%(programs)s changed %(fields)s of %(count)d media', 2) == '%(programs)s ont changé %(fields)s de %(count)d médias' and _fr_tr.ngettext('%(program)s changed %(fields)s of %(count)d media', '%(program)s changed %(fields)s of %(count)d media', 1) == '%(program)s a changé %(fields)s de %(count)d média', 'xmp watch: in French, the verb agrees with one program or several')
ok(xmp_watch.look([(xm, xw / 'DSC_9.NEF')], xseen) == [], 'xmp watch: a file already read is not read again')
xmp_watch.apply(xm, got_[0]); xm.updated_at = '2026-12-02T10:00:00.000Z'
ad_ = xw / 'DSC_9.xmp'
ad_.write_text(ad_.read_text().replace('<xmp:Rating>2</xmp:Rating>', '<xmp:Rating>-1</xmp:Rating>').replace('</rdf:Description>', '<xmp:Label>Blue</xmp:Label></rdf:Description>'))
later_ = datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc).timestamp(); os.utime(ad_, (later_, later_))
got_ = xmp_watch.look([(xm, xw / 'DSC_9.NEF')], xseen)
ok(len(got_) == 1 and got_[0].values.get('rating') == -1 and got_[0].values.get('label') == 'blue' and 'caption' not in got_[0].values, f'xmp watch: Lightroom or RapidRAW: a rejection and a label ({got_ and got_[0].values})')
ok(got_[0].program == '', 'xmp watch: a sidecar with no mark of its program names none')
lr_ = xw / 'L.xmp'; lr_.write_text('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" crs:Version="15.0"/></rdf:RDF></x:xmpmeta>')
ok(xmp_watch.program_of(lr_) == 'Lightroom' and xmp_watch.program_of(xw / 'nothing.xmp') == '', 'xmp watch: Lightroom known by its settings')
bare_ = xw / 'B.NEF'; bare_.write_bytes(b'r'); (xw / 'B.xmp').write_text('<x:xmpmeta xmlns:x="adobe:ns:meta/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:xmp="http://ns.adobe.com/xap/1.0/"><rdf:RDF><rdf:Description rdf:about="" xmp:Rating="3"/></rdf:RDF></x:xmpmeta>')
bm_ = _Media(None, 1, 'photo', 'B.NEF', 'B.NEF', 1, 'b', uuid='xw2', tags=['gardé'], caption='Gardée')
got_ = xmp_watch.look([(bm_, bare_)], {})
ok(len(got_) == 1 and got_[0].values == {'rating': 3}, 'xmp watch: what a sidecar does not hold is left as it is')
# anonymity: kept, synchronised, backed up, left out of deliveries
from carnet import delivery as _dl
adb = Database(tmp / 'anon_a' / 'carnet.db'); bdb = Database(tmp / 'anon_b' / 'carnet.db')
ap_ = adb.save_project(Project(None, 'Anonymes'))
anon_id = adb.save_person(None, 'Source protégée', anonymous=True)
plain_id = adb.save_person(None, 'Fixeur')
adb.add_to_project(ap_.id, anon_id); adb.add_to_project(ap_.id, plain_id)
ok(adb.anonymous_people() == {anon_id} and [bool(r['anonymous']) for r in adb.project_people(ap_.id)] == [False, True], 'anonymity: kept with the person')
adb.save_person(anon_id, 'Source protégée', notes='vue à Agadez')
ok(adb.anonymous_people() == {anon_id}, 'anonymity: kept when the person is edited without saying')
an_shared = Path(tempfile.mkdtemp())
sync.synchronize(adb, an_shared); sync.synchronize(bdb, an_shared)
ok({r['name'] for r in bdb.list_people() if r['anonymous']} == {'Source protégée'}, 'anonymity: synchronised')
bdb.upsert_person([r['uuid'] for r in bdb.list_people() if r['name'] == 'Source protégée'][0], 'Source protégée', updated_at='2099-01-01T00:00:00.000Z')
ok({r['name'] for r in bdb.list_people() if r['anonymous']} == {'Source protégée'}, 'anonymity: a machine that does not know it does not undo it')
an_zip = Path(tempfile.mkdtemp()) / 'b.zip'; backup.export_backup(adb, an_zip)
cdb = Database(tmp / 'anon_c' / 'carnet.db'); backup.import_backup(cdb, an_zip)
ok({r['name'] for r in cdb.list_people() if r['anonymous']} == {'Source protégée'}, 'anonymity: in backups')
# the language a person speaks (migration 25): kept, learnt, synchronised, backed up
lang_id = adb.save_person(None, 'Mohamed Ag Alhassane', language='fr'); adb.add_to_project(ap_.id, lang_id)
ok([r['language'] for r in adb.project_people(ap_.id) if r['id'] == lang_id] == ['fr'], 'people language: kept')
adb.save_person(lang_id, 'Mohamed Ag Alhassane', notes='guide')
ok([r['language'] for r in adb.list_people() if r['id'] == lang_id] == ['fr'], 'people language: kept when the person is edited without saying')
before_ = adb.get_project(ap_.id).updated_at; time.sleep(0.01)
adb.set_person_language(lang_id, 'ar')
ok([r['language'] for r in adb.list_people() if r['id'] == lang_id] == ['ar'] and adb.get_project(ap_.id).updated_at > before_, 'people language: learnt from the interpreter, the project changed')
sync.synchronize(adb, an_shared); sync.synchronize(bdb, an_shared)
ok([r['language'] for r in bdb.list_people() if r['name'] == 'Mohamed Ag Alhassane'] == ['ar'], 'people language: synchronised')
adb.set_person_avatar(lang_id, 'media-uuid-7'); adb.save_person(lang_id, 'Mohamed Ag Alhassane', notes='guide, Agadez')
ok([r['avatar'] for r in adb.project_people(ap_.id) if r['id'] == lang_id] == ['media-uuid-7'], 'people picture: the photo chosen kept when the person is edited')
sync.synchronize(adb, an_shared); sync.synchronize(bdb, an_shared)
ok([r['avatar'] for r in bdb.list_people() if r['name'] == 'Mohamed Ag Alhassane'] == ['media-uuid-7'], 'people picture: synchronised')
lz_ = Path(tempfile.mkdtemp()) / 'l.zip'; backup.export_backup(adb, lz_)
ldb = Database(tmp / 'lang_c' / 'carnet.db'); backup.import_backup(ldb, lz_)
ok([(r['language'], r['avatar']) for r in ldb.list_people() if r['name'] == 'Mohamed Ag Alhassane'] == [('ar', 'media-uuid-7')], 'people language and picture: in backups')
pm_ = _Media(None, ap_.id, 'photo', 'a.NEF', 'a.NEF', 1, 'a', uuid='an1', rating=4); pm_.people = [anon_id]
pf_ = _Media(None, ap_.id, 'photo', 'b.NEF', 'b.NEF', 1, 'b', uuid='an2', rating=4); pf_.people = [plain_id]
sel_ = _dl.Selection(3, (), frozenset(adb.anonymous_people()))
ok(not sel_.wants(pm_) and sel_.wants(pf_) and _dl.Selection(3).wants(pm_), 'anonymity: left out of deliveries unless one decides otherwise')
# subtitles from a transcript
from carnet import subtitles as _st
ok(_st.timecode(3_723_045) == '01:02:03,045' and _st.file_name('Rush/INTERVIEW.MOV', 'fr') == 'INTERVIEW.fr.srt', 'subtitles: timecodes and the name players look for')
long_ = 'Nous creusons depuis l\'aube, et le soir nous remontons la terre pour la laver au bord de la mare, avec les enfants du village qui nous aident.'
srt_ = _st.srt([(0, 900, 'Bonjour.'), (1000, 13000, long_), (13000, 13500, '  '), (14000, 14200, 'Oui.')])
blocks_ = srt_.strip().split('\n\n')
ok(blocks_[0] == '1\n00:00:00,000 --> 00:00:01,000\nBonjour.', f'subtitles: a short sentence stays a second when there is room ({blocks_[0]!r})')
lines_ = [l for b in blocks_ for l in b.split('\n')[2:]]
ok(all(len(l) <= 42 for l in lines_) and all(len(b.split('\n')) <= 4 for b in blocks_), 'subtitles: 42 characters a line, two lines a subtitle')
cues_ = _st.cues([(1000, 13000, long_)])
ok(len(cues_) > 1 and cues_[0][0] == 1000 and cues_[-1][1] == 13000 and all(a[1] <= b[0] for a, b in zip(cues_, cues_[1:])), 'subtitles: a long sentence shared between subtitles, its time divided')
ok(len(blocks_) == len(cues_) + 2 and blocks_[-1].endswith('Oui.') and srt_.endswith('\n') and _st.srt([]) == '', 'subtitles: empty sentences left out, numbered in order')
# sending to an agency: captions, shortcuts, smaller photos, resuming
from carnet import agency as _ag, delivery as _dl2
from carnet.media import expand_codes, caption_codes, set_caption_codes
cap_m = _Media(None, 1, 'photo', 'a.NEF', 'a.NEF', 1, 'a', uuid='cap1', caption='Un orpailleur remonte du puits.')
vals_ = {'caption': cap_m.caption, 'city': 'Kalsaka', 'country': 'Burkina Faso', 'date': '3 Dec 2026', 'credit': 'Clémence Duvernois / Collectif'}
ok(_dl2.caption_text('{CITY}, {country} — {date}: {caption} ({credit})', cap_m, vals_) == 'KALSAKA, Burkina Faso — 3 Dec 2026: Un orpailleur remonte du puits. (Clémence Duvernois / Collectif)', 'captions: the agency\'s template, capitals where asked')
got_cap = _dl2.caption_text('{CITY}, {country} — {date}: {caption} ({credit})', cap_m, {'caption': cap_m.caption, 'city': 'Kalsaka'})
ok('()' not in got_cap and ', —' not in got_cap and got_cap == 'KALSAKA: Un orpailleur remonte du puits.', f'captions: empty fields leave no stray punctuation ({got_cap})')
ok(_dl2.caption_text('', cap_m, vals_) == cap_m.caption, 'captions: no template, the caption')
_ct = lambda t, **v: _dl2.caption_text(t, cap_m, v)
ok(_dl2.caption_text(_dl2.SCENE_FIRST, cap_m, vals_) == 'Un orpailleur remonte du puits. — Kalsaka, Burkina Faso, 3 Dec 2026 (Clémence Duvernois / Collectif)' and _ct(_dl2.SCENE_FIRST, caption='A', country='Niger') == 'A, Niger', 'captions: place and date after the scene')
ok(_ct(_dl2.DATELINE, city='Agadez', country='Niger', date='3 Dec 2026', credit='E') == 'AGADEZ, Niger — 3 Dec 2026 (E)', 'captions: a photo not captioned yet, its place and date')
ok(_ct(_dl2.DATELINE) == '' and _ct(_dl2.DATELINE, caption='A') == 'A' and _ct('({author} / {agency})', author='E') == '(E)' and _ct('({author} / {agency})', agency='C') == '(C)', 'captions: nothing left of the empty fields')
_own = 'He said :  «go» -- then, - left ( )\nTwo lines, {city} -'
ok(_ct(_dl2.DATELINE, caption=_own, city='Agadez', credit='E') == f'AGADEZ: {_own} (E)', 'captions: the words of the reporter are never tidied')
ok(_ct('{caption}. {city}.', caption='A.', city='B') == 'A. B.', 'captions: one full stop')
ok(_dl2.unknown_fields('{CITY} {lieu}') == ['lieu'] and not any(_dl2.unknown_fields(t) for t in (_dl2.DATELINE, _dl2.SCENE_FIRST)), 'captions: unknown fields told')
_tdb = Database(tmp / 'captpl' / 'carnet.db')
ok(_dl2.caption_template(_tdb) == _dl2.SCENE_FIRST, 'captions: a press caption until another is chosen')
_tdb.set_setting('caption_template', ''); ok(_dl2.caption_template(_tdb) == '', 'captions: an emptied template stays empty'); _tdb.close()
from datetime import date as _ldate
from carnet import dates as _ld, translation as _ldtr
_ldsaid = {c: _ld.caption_date(_ldate(2026, 12, 3), c) for c in ('fr', 'en', 'es', 'de', 'ar', 'ja', 'ca')}
ok(_ldsaid == {'fr': '3 déc. 2026', 'en': '3 Dec 2026', 'es': '3 dic 2026', 'de': '3. Dez. 2026', 'ar': '3 ديسمبر 2026', 'ja': '2026年12月3日', 'ca': '3 de des. 2026'} and _ld.caption_date(_ldate(2026, 5, 1), 'fr') == '1er mai 2026' and _ld.caption_date(_ldate(2026, 5, 1), 'ha') == _ld.format_date(_ldate(2026, 5, 1)), f'captions: the date in their language, without its locale ({_ldsaid})')
ok(all(len(m.split(',')) == 12 and all(m.split(',')) for m in _ld._MONTHS.values()) and set(_ldtr.NAMES) == set(_ld._MONTHS) | set(_ld._DAYS), 'captions: every language offered has its months')
cdb_ = Database(tmp / 'codes' / 'carnet.db'); set_caption_codes(cdb_, {'PM': 'Prime Minister', 'x': ''})
ok(caption_codes(cdb_) == {'pm': 'Prime Minister'} and expand_codes('The =pm= and =Pm= said =unknown=', caption_codes(cdb_)) == 'The Prime Minister and Prime Minister said =unknown=', 'captions: shortcuts typed between = signs')
import gi as _gi; _gi.require_version('GdkPixbuf', '2.0'); from gi.repository import GdkPixbuf as _Pb
big_ = Path(tempfile.mkdtemp()) / 'big.jpg'
_pb = _Pb.Pixbuf.new(_Pb.Colorspace.RGB, False, 8, 4000, 3000); _pb.fill(0x80a0c0ff); _pb.savev(str(big_), 'jpeg', ['quality'], ['90'])
from carnet import xmp as _xmp2
_md = _xmp2.gexiv2().Metadata(); _md.open_path(str(big_)); _md.try_set_tag_string('Exif.Image.Model', 'NIKON Z 6'); _md.save_file(str(big_))
small_ = big_.with_name('small.jpg')
ok(_dl2.resized_copy(big_, small_, 1600) and _Pb.Pixbuf.get_file_info(str(small_))[1:] == (1600, 1200) and not _dl2.resized_copy(small_, big_.with_name('s2.jpg'), 3000) and not big_.with_name('s2.jpg').exists(), 'agency: photos made smaller, never larger')
_md2 = _xmp2.gexiv2().Metadata(); _md2.open_path(str(small_))
ok(_md2.try_get_tag_string('Exif.Image.Model') == 'NIKON Z 6' and _md2.try_get_metadata_pixel_width() == 1600, 'agency: the smaller copy keeps the camera\'s metadata')
ag_dir = Path(tempfile.mkdtemp()) / 'ftp'
ag_ = _ag.Agency('a1', 'Agence', ag_dir.as_uri(), 1600)
_ag.save_agencies(cdb_, [ag_, _ag.Agency('a2', 'X', 'ftp://h/', 1234)])
ok([(a.id, a.longest) for a in _ag.load_agencies(cdb_)] == [('a1', 1600), ('a2', 0)], 'agency: kept in this computer\'s settings')
names_ = _ag.agency_names([(cap_m, Path('/x/DSC_2.jpg')), (cap_m, Path('/x/DSC_1.jpg')), (cap_m, Path('/y/DSC_1.jpg'))], 'Sahel, la route de l’or')
ok([d.name for d in names_] == ['sahel-la-route-de-lor_DSC_1.jpg', 'sahel-la-route-de-lor_DSC_2.jpg'], 'agency: names that do not change from one sending to the next')
f1_ = Path(tempfile.mkdtemp()) / 'one.jpg'; f1_.write_bytes(b'1' * 5000); f2_ = f1_.with_name('two.jpg'); f2_.write_bytes(b'2' * 7000)
rep_ = _ag.send(ag_, [('sahel_one.jpg', f1_), ('sahel_two.jpg', f2_)])
ok(rep_.sent == ['sahel_one.jpg', 'sahel_two.jpg'] and not rep_.failed and (ag_dir / 'sahel_two.jpg').read_bytes() == f2_.read_bytes() and not list(ag_dir.glob('.*')), 'agency: photos arrive whole, no part file left')
sig_ = _ag.signature('2026-12-03T10:00:00.000Z', f1_, 1600)
_ag.remember(cdb_, ag_, 'puuid', {'sahel_one.jpg': sig_})
ok(_ag.sent(cdb_, ag_, 'puuid') == {'sahel_one.jpg': sig_} and _ag.signature('2026-12-03T10:00:00.000Z', f1_, 3000) != sig_, 'agency: what was sent remembered, a new size sends again')
gone_ = _ag.send(_ag.Agency('a3', 'Off', 'sftp://nowhere.invalid/x', 0), [('a.jpg', f1_)])
ok(gone_.sent == [] and gone_.failed, 'agency: an unreachable server stops the sending, nothing marked sent')
# travel documents: what would fail the reportage
from carnet import documents as _docs
from carnet.db import Document as _Doc, PersonalDocument as _PDoc
td_ = _date(2026, 12, 3)
pp_ = _PDoc(None, 'passport', expires='2027-03-01'); vv_ = _Doc(None, 1, 'visa', expires='2026-12-20')
ac_ = _Doc(None, 1, 'accreditation', 'Accréditation MINCOM', expires='2026-12-10'); ins_ = _PDoc(None, 'insurance', expires='2026-11-30')
ok_ = _PDoc(None, 'press_card', expires='2028-01-01'); nd_ = _PDoc(None, 'other')
w_ = _docs.warnings([pp_, vv_, ac_, ins_, ok_, nd_], '2026-12-05', '2026-12-15', td_)
txt_ = [(w.document.kind, w.serious) for w in w_]
ok(txt_ == [('insurance', True), ('accreditation', True), ('passport', False)], f'documents: expired, expiring during the reportage, a passport short of six months; the others are quiet ({txt_})')
ok('Accréditation MINCOM' in w_[1].text and 'during' in w_[1].text, 'documents: said by their name')
ok([w.document.kind for w in _docs.warnings([_Doc(None, 1, 'visa', expires='2026-12-04')], '2026-12-05', '2026-12-15', td_)] == ['visa'] and 'before' in _docs.warnings([_Doc(None, 1, 'visa', expires='2026-12-04')], '2026-12-05', '2026-12-15', td_)[0].text, 'documents: one that expires before the reportage')
ok([w.document.kind for w in _docs.warnings([pp_, _PDoc(None, 'id_card', expires='2026-12-20')], None, None, td_)] == ['id_card'], 'documents: without dates, a month ahead')
ddb = Database(tmp / 'docs_a' / 'carnet.db'); edb = Database(tmp / 'docs_b' / 'carnet.db')
dp_ = ddb.save_project(Project(None, 'Visa', '2026-12-05', '2026-12-15'))
visa_ = ddb.save_document(_Doc(None, dp_.id, 'visa', 'Visa Niger', 'NE123', '2026-12-20'))
mine_ = ddb.save_personal_document(_PDoc(None, 'passport', number='18AB', expires='2027-03-01'))
ok([d.title for d in ddb.documents(dp_.id)] == ['Visa Niger'] and [d.number for d in ddb.personal_documents()] == ['18AB'], 'documents: kept')
dsh_ = Path(tempfile.mkdtemp())
sync.synchronize(ddb, dsh_); sync.synchronize(edb, dsh_)
ep_ = edb.find_project_by_uuid(dp_.uuid)
ok(ep_ is not None and [(d.title, d.expires) for d in edb.documents(ep_.id)] == [('Visa Niger', '2026-12-20')] and [(d.kind, d.number) for d in edb.personal_documents()] == [('passport', '18AB')], 'documents: synchronised, the reportage\'s and one\'s own')
mine_.expires = '2036-03-01'; ddb.save_personal_document(mine_)
sync.synchronize(ddb, dsh_); sync.synchronize(edb, dsh_)
ok([d.expires for d in edb.personal_documents()] == ['2036-03-01'], 'documents: a renewed passport reaches the other computer')
ddb.delete_personal_document(mine_.id); ddb.delete_document(visa_.id)
sync.synchronize(ddb, dsh_); sync.synchronize(edb, dsh_)
ok(edb.personal_documents() == [] and edb.documents(ep_.id) == [], 'documents: deletions reach the other computer')
ddb.save_personal_document(_PDoc(None, 'press_card', expires='2028-01-01')); ddb.save_document(_Doc(None, dp_.id, 'accreditation', expires='2026-12-31'))
dz_ = Path(tempfile.mkdtemp()) / 'd.zip'; backup.export_backup(ddb, dz_)
fdb = Database(tmp / 'docs_c' / 'carnet.db'); backup.import_backup(fdb, dz_)
fp_ = fdb.find_project_by_uuid(dp_.uuid)
ok([d.kind for d in fdb.personal_documents()] == ['press_card'] and [d.kind for d in fdb.documents(fp_.id)] == ['accreditation'], 'documents: in backups')
dz2_ = Path(tempfile.mkdtemp()) / 'one.zip'; backup.export_backup(ddb, dz2_, [dp_.id])
ok(json.loads(zipfile.ZipFile(dz2_).read('carnet.json'))['personal_documents'] == [], 'documents: one\'s own stay out of the backup of a project')
# translation: llama.cpp's end mark is not part of the last line
from carnet import translation as _tr
ok(_tr.parse_answer('1. Bonjour.\n2. Comment allez-vous ? [end of text]', 2) == ['Bonjour.', 'Comment allez-vous ?'], 'translation: llama.cpp\'s end mark left out')
# scans of one's own documents: kept, synchronised, backed up
sdb = Database(tmp / 'scan_a' / 'carnet.db'); tdb = Database(tmp / 'scan_b' / 'carnet.db')
scan_src = Path(tempfile.mkdtemp()) / 'passeport scan.pdf'; scan_src.write_bytes(b'%PDF ' + os.urandom(3000))
pd_ = _PDoc(None, 'passport', expires='2030-01-01'); sdb.set_personal_scan(pd_, scan_src); sdb.save_personal_document(pd_)
ok(sdb.personal_scan(pd_) is not None and sdb.personal_scan(pd_).read_bytes() == scan_src.read_bytes() and pd_.scan == 'passeport scan.pdf', 'scans: one\'s own kept apart')
_sc_doc = _PDoc(None, 'id'); _sc_a = Path(tempfile.mkdtemp()) / 'a.pdf'; _sc_a.write_bytes(b'%PDF a')
sdb.set_personal_scan(_sc_doc, _sc_a); _sc_kept = sdb.personal_scan(_sc_doc)
sdb.set_personal_scan(_sc_doc, _sc_kept)
try:
    sdb.set_personal_scan(_sc_doc, Path(tempfile.mkdtemp()) / 'absent.pdf'); _sc_raised = False
except OSError:
    _sc_raised = True
ok(_sc_raised and sdb.personal_scan(_sc_doc) is not None and sdb.personal_scan(_sc_doc).read_bytes() == b'%PDF a' and len(list(sdb.personal_scan(_sc_doc).parent.iterdir())) == 1, 'scans: chosen again, or a copy that fails, the scan there is kept')
ssh_ = Path(tempfile.mkdtemp())
sync.synchronize(sdb, ssh_); sync.synchronize(tdb, ssh_)
got_ = tdb.personal_documents()
ok(len(got_) == 1 and tdb.personal_scan(got_[0]) is not None and tdb.personal_scan(got_[0]).read_bytes() == scan_src.read_bytes(), 'scans: reach the other computer with the document')
sz_ = Path(tempfile.mkdtemp()) / 's.zip'; backup.export_backup(sdb, sz_)
udb = Database(tmp / 'scan_c' / 'carnet.db'); backup.import_backup(udb, sz_)
ok(udb.personal_scan(udb.personal_documents()[0]).read_bytes() == scan_src.read_bytes(), 'scans: in a backup of everything')
sdb.delete_personal_document(pd_.id)
ok(not (sdb.files_dir / 'personal' / pd_.uuid).exists(), 'scans: removed with their document')
# border vaults: a decoy for a passphrase given under pressure
dv_ = Path(tempfile.mkdtemp())
(dv_ / 'real.zip').write_bytes(b'PK the real reportage'); (dv_ / 'decoy.zip').write_bytes(b'PK holidays at the sea')
real_c = vault.VaultContent('real-uuid', dv_ / 'real.zip'); decoy_c = vault.VaultContent('decoy-uuid', dv_ / 'decoy.zip')
try:
    vault.write_vault(dv_ / 'same.carnetvault', 'a long passphrase', real_c, decoy=('a long passphrase', decoy_c)); ok(False, 'same passphrase')
except vault.VaultError:
    ok(not (dv_ / 'same.carnetvault').exists(), 'decoy: its passphrase must differ from the real one')
vault.write_vault(dv_ / 'v.carnetvault', 'the real passphrase', real_c, decoy=('the decoy passphrase', decoy_c))
m1_ = vault.open_vault(dv_ / 'v.carnetvault', 'the real passphrase', dv_ / 'out1.zip', lambda m: None)
m2_ = vault.open_vault(dv_ / 'v.carnetvault', 'the decoy passphrase', dv_ / 'out2.zip', lambda m: None)
ok(m1_['project'] == 'real-uuid' and (dv_ / 'out1.zip').read_bytes() == b'PK the real reportage' and m2_['project'] == 'decoy-uuid' and (dv_ / 'out2.zip').read_bytes() == b'PK holidays at the sea', 'decoy: each passphrase opens its own compartment')
vault.write_vault(dv_ / 'plain.carnetvault', 'the real passphrase', real_c)
heads_ = [(dv_ / n).read_bytes()[:vault.HEADER2] for n in ('v.carnetvault', 'plain.carnetvault')]
ok(all(h.startswith(vault.MAGIC2) and len(h) == vault.HEADER2 for h in heads_) and (dv_ / 'plain.carnetvault').stat().st_size > vault.CHUNK, 'decoy: a vault without one has two compartments too (random data)')
try:
    vault.open_vault(dv_ / 'v.carnetvault', 'neither of them', dv_ / 'out3.zip', lambda m: None); ok(False, 'wrong')
except vault.VaultError:
    ok(not (dv_ / 'out3.zip').exists(), 'decoy: another passphrase opens nothing')
# a vault of an earlier version still opens
old_ = dv_ / 'old.carnetvault'; salt_, pre_ = os.urandom(16), os.urandom(8)
with open(old_, 'wb') as raw_:
    raw_.write(vault.MAGIC + salt_ + struct.pack('<III', vault.N, vault.R, vault.P) + pre_)
    w_ = vault._Writer(raw_, vault._key('the old passphrase', salt_, vault.N, vault.R, vault.P), pre_)
    vault._write_tar(w_, real_c, vault._manifest(real_c), lambda _n: None)
ok(vault.open_vault(old_, 'the old passphrase', dv_ / 'out4.zip', lambda m: None)['project'] == 'real-uuid', 'vaults of the first version still open')
# paper edits of the first Carnets: still synchronised and in backups, for the computers that have them
from carnet.db import Clip as _Clip, Sequence as _Seq
cl_ = [_Clip('a', 1000, 5000, 'Nous creusons.'), _Clip('b', 0, 2000, 'Le prix monte.'), _Clip('a', 9000, 11000, 'Plus tard.')]
sq_ = _Seq(None, 1, 'Sujet'); sq_.set_parts(cl_); sq_.clips = sq_.clips[:-1] + ', {"media": "", "start": 5, "end": 1}, "junk"]'
ok(len(sq_.parts()) == 3, 'paper edit: clips not well formed left out')
pdb_ = Database(tmp / 'paper_a' / 'carnet.db'); qdb_ = Database(tmp / 'paper_b' / 'carnet.db')
pp2_ = pdb_.save_project(Project(None, 'Montage'))
seq_ = _Seq(None, pp2_.id, 'Version courte'); seq_.set_parts(cl_); pdb_.save_sequence(seq_)
psh_ = Path(tempfile.mkdtemp()); sync.synchronize(pdb_, psh_); sync.synchronize(qdb_, psh_)
qp_ = qdb_.find_project_by_uuid(pp2_.uuid)
ok([(s.title, len(s.parts())) for s in qdb_.sequences(qp_.id)] == [('Version courte', 3)], 'paper edit: synchronised')
pz_ = Path(tempfile.mkdtemp()) / 'p.zip'; backup.export_backup(pdb_, pz_)
rdb_ = Database(tmp / 'paper_c' / 'carnet.db'); backup.import_backup(rdb_, pz_)
ok([len(s.parts()) for s in rdb_.sequences(rdb_.find_project_by_uuid(pp2_.uuid).id)] == [3], 'paper edit: in backups')
import shutil as _sh
import subprocess as _sp
# who speaks: sherpa-onnx's turns given to the sentences
from carnet import speakers as _spk
from carnet.db import Transcript as _Tr
out_ = 'Started\n0.000 -- 4.200 speaker_01\n4.500 -- 9.000 speaker_00\nbad line\n9.000 -- 12.000 speaker_01\nDuration : 12.0 s\n'
turns_ = _spk.parse_turns(out_)
ok(turns_ == [(0, 4200, 1), (4500, 9000, 0), (9000, 12000, 1)], 'speakers: sherpa-onnx\'s turns read')
segs_ = [(0, 4000, 'Bonjour.'), (4100, 8000, 'Oui, merci.'), (8500, 11500, 'Nous creusons.'), (20000, 21000, '…')]
ok(_spk.assign(segs_, turns_) == [0, 1, 0, -1], 'speakers: each sentence to who speaks the longest, numbered in the order they speak')
mf_ = Path(tempfile.mkdtemp())
ok([m.name for m in _spk.missing(mf_)][1:] == [_spk.SEGMENTATION.name, _spk.EMBEDDING.name], 'speakers: what is still to download')
tr_ = _Tr(None, 1, 'mu'); tr_.set_parts(segs_); tr_.set_speakers([0, 1, 0, -1], {1: 'Amadou'})
ok(tr_.speaker_of(0) == 'Speaker 1' and tr_.speaker_of(1) == 'Amadou' and tr_.speaker_of(3) == '' and tr_.speaker_labels() == [0, 1, 0, -1], 'speakers: names given, others numbered')
tr_.set_parts(segs_[:2])
ok(tr_.speaker_labels() is None and tr_.speaker_of(0) == '', 'speakers: forgotten when the transcript changes')
if _sh.which('ffmpeg'):
    fake_ = mf_ / 'fake-diarize'
    fake_.write_text('#!/bin/sh\nprintf "0.0 -- 4.2 speaker_03\\n4.5 -- 9.0 speaker_07\\n"\n'); fake_.chmod(0o755)
    (mf_ / 'sherpa-onnx' / 'sherpa-onnx-pyannote-segmentation-3-0').mkdir(parents=True)
    (mf_ / 'sherpa-onnx' / 'sherpa-onnx-pyannote-segmentation-3-0' / 'model.onnx').write_bytes(b'x')
    (mf_ / _spk.EMBEDDING.name).write_bytes(b'x' * 1_000_001)
    snd_ = mf_ / 'i.wav'; _sp.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=1', str(snd_)], check=True, stdin=_sp.DEVNULL)
    os.environ['CARNET_DIARIZE'] = str(fake_)
    try:
        ok(_spk.missing(mf_) == [] and _spk.diarize(snd_, mf_) == [(0, 4200, 3), (4500, 9000, 7)], 'speakers: the program run on the sound, its turns read')
    finally:
        del os.environ['CARNET_DIARIZE']
sdb2 = Database(tmp / 'spk_a' / 'carnet.db'); tdb2 = Database(tmp / 'spk_b' / 'carnet.db')
sp2_ = sdb2.save_project(Project(None, 'Voix'))
sm2_ = _Media(None, sp2_.id, 'audio', 'a.wav', 'a.wav', 1, 'a', uuid='vox1'); sdb2.save_media([sm2_])
st2_ = _Tr(None, sp2_.id, 'vox1', 'fr', uuid=transcript_uuid('vox1')); st2_.set_parts(segs_); st2_.set_speakers([0, 1, 0, -1], {0: 'Fatima'}); sdb2.save_transcript(st2_)
sh2_ = Path(tempfile.mkdtemp()); sync.synchronize(sdb2, sh2_); sync.synchronize(tdb2, sh2_)
ok(tdb2.transcript('vox1').speaker_of(2) == 'Fatima', 'speakers: synchronised with the transcript')
z2_ = Path(tempfile.mkdtemp()) / 's.zip'; backup.export_backup(sdb2, z2_)
udb2 = Database(tmp / 'spk_c' / 'carnet.db'); backup.import_backup(udb2, z2_)
ok(udb2.transcript('vox1').speaker_labels() == [0, 1, 0, -1] and udb2.transcript('vox1').speaker_of(0) == 'Fatima', 'speakers: in backups')
# delivery names: a file keeps its own extension
from carnet import delivery as _dl3
nm_ = [d.name for d in _dl3.delivery_names([(_Media(None, 1, 'photo', 'a.NEF', 'a.NEF', 1, 'a', uuid='o1', captured_at='2026-12-01T10:00:00'), Path('/x/DSC_1.NEF')), (_Media(None, 1, 'photo', 'b.JPG', 'b.JPG', 1, 'b', uuid='o2', captured_at='2026-12-01T11:00:00'), Path('/x/DSC_2.JPG'))])]
ok(nm_ == ['01_DSC_1.nef', '02_DSC_2.jpg'] and _ag.agency_names([(_Media(None, 1, 'photo', 'a.NEF', 'a.NEF', 1, 'a', uuid='o3'), Path('/x/DSC_1.NEF'))], 'Sahel')[0].name == 'sahel_DSC_1.nef', 'delivery names: a RAW keeps its extension')
# integrity: the files read again, damaged told from rewritten
from datetime import timedelta as _td
from carnet import integrity as _ig
from carnet.media import checksum as _cs
igd_ = Path(tempfile.mkdtemp())
good_ = igd_ / 'good.NEF'; good_.write_bytes(b'a' * 5000)
bad_ = igd_ / 'bad.NEF'; bad_.write_bytes(b'b' * 5000)
edit_ = igd_ / 'edit.JPG'; edit_.write_bytes(b'c' * 5000)
imp_ = '2026-12-01T10:00:00.000Z'; before_ts = datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp()
for f_ in (good_, bad_, edit_): os.utime(f_, (before_ts, before_ts))
mk_ = lambda u, f: _Media(None, 1, 'photo', f.name, f.name, 5000, u, uuid=u, checksum=_cs(f), imported_at=imp_)
mg_, mb_, me_ = mk_('g', good_), mk_('b', bad_), mk_('e', edit_)
bad_.write_bytes(b'B' + b'b' * 4999); os.utime(bad_, (before_ts, before_ts))      # bit rot: date unchanged
edit_.write_bytes(b'C' + b'c' * 4999)                                               # a program wrote it now
items_ig = [(mg_, good_), (mb_, bad_), (me_, edit_)]
ok(len(_ig.due(items_ig, {})) == 3, 'integrity: files never checked are read')
res_ = {c.uuid: c.state for c in _ig.verify(items_ig)}
ok(res_ == {'g': 'ok', 'b': 'damaged', 'e': 'rewritten'}, f'integrity: damaged told from rewritten ({res_})')
ok([c.checksum for c in _ig.verify(items_ig) if c.uuid == 'e'] == [_cs(edit_)], 'integrity: a rewritten file comes with its new checksum (taken as the reference)')
idb_ = Database(tmp / 'integ' / 'carnet.db')
now_ = datetime.now(timezone.utc)
idb_.set_media_checks([(c.uuid, c.size, c.mtime_ns, now_.isoformat(), c.state) for c in _ig.verify(items_ig)])
chk_ = idb_.media_checks()
ok([m.uuid for m, _p in _ig.due(items_ig, chk_)] == ['b', 'e'], 'integrity: a file checked whole is not read again, problems are')
ok([m.uuid for m, _p in _ig.due(items_ig, chk_, now_ + _td(days=31))] == ['g', 'b', 'e'], 'integrity: read again a month later')
os.utime(good_, (before_ts + 10, before_ts + 10))
ok([m.uuid for m, _p in _ig.due(items_ig, chk_)][0] == 'g', 'integrity: a file whose date changed is read again')
# a damaged file replaced by a good copy of it
card_ = igd_ / 'DSC_1.NEF'; card_.write_bytes(b'b' * 5000); wrong_ = igd_ / 'wrong.NEF'; wrong_.write_bytes(b'x' * 5000)
def _igtry(copy, **more):
    try: _ig.replace(bad_, copy, mb_.checksum, 5000, **more); return 'replaced'
    except (_ig.NotTheSame, _ig.Cancelled, OSError) as error: return type(error).__name__
_igold, _igstat, _igcard = bad_.read_bytes(), bad_.stat().st_mtime_ns, card_.stat().st_mtime_ns
_igno = [_igtry(wrong_), _igtry(bad_), _igtry(card_, cancelled=lambda: True), _igtry(igd_ / 'none.NEF')]
ok(_igno == ['NotTheSame', 'NotTheSame', 'Cancelled', 'FileNotFoundError'] and bad_.read_bytes() == _igold and not list(igd_.glob('.*')), f'integrity: another file, itself or a copy stopped replaces nothing ({_igno})')
ok(_igtry(card_) == 'replaced' and bad_.read_bytes() == b'b' * 5000 and bad_.stat().st_mtime_ns == _igstat and card_.stat().st_mtime_ns == _igcard and not list(igd_.glob('.*')) and _ig.verify([(mb_, bad_)])[0].state == 'ok', 'integrity: a good copy, whatever its name, takes the place of the damaged file, at its date')
import re as _wbre
_wbold = [p.name for p in sorted((Path(__file__).resolve().parent.parent / 'src').glob('*.py')) if 'Adw.WrapBox(' in p.read_text() and p.name != 'widgets.py']
_wbused = {n for p in (Path(__file__).resolve().parent.parent / 'src').glob('*.py') for n in _wbre.findall(r'(?<!def )\bwrap_box\(\s*\d+,\s*(\d+)', p.read_text())}
_wbknown = set(_wbre.findall(r'\.lines-(\d+) >', (Path(__file__).resolve().parent.parent / 'src' / 'style.css').read_text()))
ok(not _wbold and _wbused and _wbused <= _wbknown, f'widgets: no Adw.WrapBox with a line spacing (it can stop Carnet), every space known by the style ({_wbold}, {_wbused - _wbknown})')
_igaside, _igbad = [], bad_.read_bytes()
def _ignotrash(_p): raise OSError('no trash')
_igforced = [_igtry(wrong_, discard=_ignotrash), bad_.read_bytes() == _igbad, _igtry(wrong_, discard=lambda p: _igaside.append(p.read_bytes()))]
ok(_igforced == ['OSError', True, 'replaced'] and _igaside == [_igbad] and bad_.read_bytes() == b'x' * 5000 and bad_.stat().st_mtime_ns == _igstat and not list(igd_.glob('.*')), f'integrity: another file, wanted all the same, only once the damaged one is put aside ({_igforced})')
_ig.note_accepted(idb_, 'pr', 'b', _ig.Accepted('blake2b:first', 5000, True)); _ig.note_accepted(idb_, 'pr', 'g', ('x', 1)); _ig.note_accepted(idb_, 'pr', 'g', None); idb_.set_setting('accepted:odd', '[3]'); idb_.set_setting('accepted:before', '{"b": ["x", 7]}')
ok(_ig.accepted(idb_, 'pr') == {'b': ('blake2b:first', 5000, True)} and _ig.accepted(idb_, 'before') == {'b': ('x', 7, False)} and _ig.accepted(idb_, 'none') == {} == _ig.accepted(idb_, 'odd'), 'integrity: a damaged file accepted keeps what it was at the import')
# places from the GPS: GeoNames, offline
from carnet import geonames as _gn
from carnet.places import place_text as _pt
gnd_ = Path(tempfile.mkdtemp())
def _gl(i, name, lat, lon, cc, pop, cls='P'):
    return '\t'.join([str(i), name, name, '', str(lat), str(lon), cls, 'PPL', cc, '', '', '', '', '', str(pop), '', '', 'Africa/Ouagadougou', '2024-01-01']) + '\n'
lines_ = [_gl(9, 'Ouahigouya Secteur 3', 13.56, -2.40, 'BF', 90000).replace('PPL', 'PPLX', 1), _gl(1, 'Kalsaka', 13.27, -2.08, 'BF', 3000), _gl(2, 'Ouahigouya', 13.58, -2.42, 'BF', 120000), _gl(3, 'Petit hameau', 13.28, -2.09, 'BF', 0), _gl(4, 'A mountain', 13.27, -2.08, 'BF', 0, 'T'), _gl(5, 'Niamey', 13.51, 2.11, 'NE', 1000000)]
ok(_gn.make(iter(lines_), _gn.path_of(gnd_)) == 4, 'places: GeoNames\' populated places kept')
gz_ = _gn.Gazetteer(gnd_)
ok(gz_.nearest(13.271, -2.081) == ('Kalsaka', 'BF') and gz_.nearest(13.52, 2.10) == ('Niamey', 'NE') and gz_.nearest(0.0, 0.0) is None, 'places: the nearest town within 30 km, nothing at sea')
ok(gz_.nearest(13.56, -2.40) == ('Ouahigouya', 'BF'), 'places: a town a little further wins over a hamlet next door')
ok(_pt('Kalsaka', 'BF') == 'Kalsaka, Burkina Faso' and _pt('', 'NE') == 'Niger', 'places: the Place of a media')
xr_ = Path(tempfile.mkdtemp()) / 'DSC_7.NEF'; xr_.write_bytes(b'raw')
_xmp.write_sidecar(xr_, _xmp.fields_for(_Media(None, 1, 'photo', 'DSC_7.NEF', 'DSC_7.NEF', 1, 'k', uuid='pl1', place='Kalsaka, Burkina Faso'), 'Sahel', {}))
vals_ = _xmp.read_values(xr_.with_suffix('.xmp'))
ok(vals_.get('city') == ['Kalsaka'] and vals_.get('country') == ['Burkina Faso'], 'places: town and country written into the XMP of a RAW')
# the locator map: Natural Earth (faked here) and GeoNames, drawn by Cairo
from carnet import locator_map as _lm
import cairo
import json as _js
lmd_ = Path(tempfile.mkdtemp())
ok(not _lm.available(lmd_) and _lm.folder_of(lmd_) == lmd_ / 'naturalearth', 'map: its data goes into the folder of the AI models')
(lmd_ / 'naturalearth').mkdir()
def _sq(name, code, w, s_, e, n):
    return {'type': 'Feature', 'properties': {'NAME': name, 'ISO_A2_EH': code, 'LABEL_X': (w + e) / 2, 'LABEL_Y': (s_ + n) / 2}, 'geometry': {'type': 'Polygon', 'coordinates': [[[w, s_], [e, s_], [e, n], [w, n], [w, s_]]]}}
for key_, feats_ in (('countries', [_sq('Burkina Faso', 'BF', -5.5, 9.4, 2.4, 15.1), _sq('Niger', 'NE', 2.4, 11.7, 16.0, 23.5)]), ('lakes', [_sq('Lac', '', -1.6, 12.2, -1.4, 12.4)]), ('rivers', [{'type': 'Feature', 'properties': {'name': 'Nakambé'}, 'geometry': {'type': 'LineString', 'coordinates': [[-1.0, 13.0], [-0.5, 12.0]]}}])):
    (lmd_ / 'naturalearth' / _lm.FILES[key_][0]).write_text(_js.dumps({'type': 'FeatureCollection', 'features': feats_}))
ok(_lm.available(lmd_), 'map: available once its three files are there')
_gn.make(iter(lines_), _gn.path_of(lmd_))
ct_ = _lm.Content([(-2.08, 13.27, 1), (-2.081, 13.271, 2), (-2.42, 13.58, 3)], [[(-2.08, 13.27), (-2.42, 13.58)]])
bx_ = _lm.area(ct_, 400, 300)
ok(bx_[0] < -2.42 and bx_[2] > -2.08 and bx_[1] < 13.27 and bx_[3] > 13.58 and abs((bx_[3] - bx_[1]) - (bx_[2] - bx_[0]) * 0.973 * 300 / 400) < 0.01, 'map: the area shows everything, shaped like its frame')
ok(_lm.towns(lmd_, bx_)[:2] == [(-2.42, 13.58, 'Ouahigouya'), (-2.08, 13.27, 'Kalsaka')], 'map: the biggest towns inside first')
ok(_lm._numbers([3, 1, 2]) == '1–3' and _lm._numbers([1, 4]) == '1, 4', 'map: photos taken close together share one mark')
svg_ = tmp / 'map.svg'
sf_ = cairo.SVGSurface(str(svg_), 400, 300)
_lm.draw(cairo.Context(sf_), 0, 0, 400, 300, ct_, lmd_)
sf_.finish()
ok(svg_.stat().st_size > 2000, 'map: drawn without network')
try:
    _lm.area(_lm.Content(), 10, 10); ok(False, 'map: nothing located')
except _lm.MapDataError:
    ok(True, 'map: nothing located, no map')
mp_ = out_dir / 'map.pdf'
ok(pt.write_pitch(mp_, pt.Pitch('Sahel', '', 'Court.', None, [pt.Photo(dev / 'dt' / 'DSC_0042.jpg', position=(-2.08, 13.27)), pt.Photo(dev / 'lr' / 'Reportage-007.jpg')], cover_style=pt.HALF, map_folder=lmd_)) == 3 and pt.write_pitch(mp_, pt.Pitch('Sahel', '', 'Court.', None, [pt.Photo(dev / 'dt' / 'DSC_0042.jpg')], cover_style=pt.HALF, map_folder=lmd_)) == 2, 'pitch: a page of map before the photos, none if no photo is located')
# the sun and the weather of a day
from carnet import sun as _sun, weather as _wx
from datetime import datetime as _wdt, timedelta as _wtd
_z = _sun.time_zone(48.857, 2.352, 'FR')
_t = _sun.sun_times(date(2026, 12, 3), 48.857, 2.352, _z)
ok(str(_z) == 'Europe/Paris' and _t.sunrise.strftime('%H:%M') in ('08:23', '08:24', '08:25') and _t.sunset.strftime('%H:%M') in ('16:55', '16:56', '16:57') and _t.golden_until < _t.golden_from, f'sun: Paris on 3 December, in its own time ({_t.sunrise:%H:%M}–{_t.sunset:%H:%M})')
_ta = _sun.sun_times(date(2026, 12, 3), 16.97, 7.99, _sun.time_zone(16.97, 7.99, 'NE'))
ok(_ta.sunrise.tzname() == 'WAT' and _ta.sunrise.strftime('%H:%M') == '06:42', f'sun: Agadez, in the time of Niamey ({_ta.sunrise})')
ok(_sun.sun_times(date(2026, 12, 21), 69.65, 18.96).polar == 'night' and _sun.sun_times(date(2026, 6, 21), 69.65, 18.96).polar == 'day', 'sun: polar night and day')
ok(str(_sun.time_zone(40.71, -74.0, 'US')) == 'America/New_York' and str(_sun.time_zone(34.05, -118.24)) == 'America/Los_Angeles', 'sun: the time zone of a place, from zone.tab')
ok(gz_.find('Kalsaka (Burkina Faso)')[:2] == (13.27, -2.08) and gz_.find('Ouahigouya, Burkina Faso') is not None and gz_.find('Sahel') is None, 'places: a project\'s place found by its name')
_wa = {'daily': {'time': ['2026-12-03', '2026-12-04'], 'weather_code': [0, 61], 'temperature_2m_max': [31.2, 29.0], 'temperature_2m_min': [17.6, None], 'precipitation_probability_max': [3, 70], 'wind_speed_10m_max': [12.4, 20.0]}}
_wp = _wx.parse(_wa)
ok(list(_wp) == ['2026-12-03'] and _wp['2026-12-03'].high == 31.2 and _wp['2026-12-03'].rain == 3, 'weather: Open-Meteo\'s days, the incomplete left out')
_wn = _wdt(2026, 12, 3, 12, tzinfo=timezone.utc)
_wat, _wdays = _wx.from_json(_wx.to_json(_wp, _wn))
ok(_wat == _wn and _wdays == _wp and _wx.fresh(_wat, _wn + _wtd(hours=2)) and not _wx.fresh(_wat, _wn + _wtd(hours=4)), 'weather: kept three hours')
ok(_wx.place_key(16.9733, 7.9911) == '17.0,8.0' and _wx.describe(61)[1] == 'weather-showers-symbolic' and _wx.describe(0)[0] == 'Clear', 'weather: the position rounded to about 10 km; the codes described')
# voice memos: recorded, kept, written down
from carnet import voice_memo as _vm
from datetime import datetime as _vdt
_vw = _vdt(2026, 12, 4, 14, 32, 5)
ok(_vm.entry(_vw, 42, ' The convoy leaves at six. ') == '**14:32** · voice memo, 0:42\n\nThe convoy leaves at six.' and 'Not written down: no model' in _vm.entry(_vw, 3, '', 'no model') and _vm.file_name(_vw) == 'Memo 2026-12-04 14.32.05.ogg', 'memo: its time, length and what was said')
ok(_vm.add_to_body('', 'a') == 'a' and _vm.add_to_body('first\n', 'b') == 'first\n\nb', 'memo: added after the others of the day')
_vfiles = [types.SimpleNamespace(name=n) for n in ('Memo 2026-12-04 14.32.50.ogg', 'Memo 2026-12-04 14.32.05.ogg', 'Memo 2026-12-05 14.32.00.ogg', 'Mémo 2026-12-05 00.01.10.ogg', 'photo.jpg')]
_vlines = ['14:32 · voice memo, 0:42', '', 'We left at 14:32 · or so.', '14:32 · mémo vocal, 0:03', '14:32 · voice memo, 0:01', '00:01 · voice memo, 0:05', '09:00 · voice memo, 0:05']
_vfound = {k: v.name for k, v in _vm.sounds(_vlines, '2026-12-04', _vfiles).items()}
ok(_vfound == {0: 'Memo 2026-12-04 14.32.05.ogg', 3: 'Memo 2026-12-04 14.32.50.ogg', 5: 'Mémo 2026-12-05 00.01.10.ogg'}, f'memo: its sound found by its day and time ({_vfound})')
ok(_vm.sounds(_vlines[:1], None, _vfiles) == {}, 'memo: no sound rather than one of another day')
_vcparts = [(0, 2000, 'We leave at six.'), (2000, 3000, ' Too early? '), (3000, 4000, 'Seven.'), (4000, 5000, 'Seven, *then*.')]
_vctext = _vm.conversation(_vcparts, [0, 1, -1, 0])
ok(_vctext == '**Speaker 1**: We leave at six.\n**Speaker 2**: Too early? Seven.\n**Speaker 1**: Seven, \\*then\\*.', f'memo: a line each time another one speaks ({_vctext!r})')
ok(_vm.conversation(_vcparts, [0, 0, -1, 0]) == '' and _vm.conversation(_vcparts, [-1] * 4) == '', 'memo: one voice, written down as before')
from carnet.richtext import load as _vcload
ok([_vm.speaker(b) for b in _vcload(_vm.entry(_vw, 5, _vctext) + '\nA **word**: here', 'markdown')] == ['', '', 'Speaker 1', 'Speaker 2', 'Speaker 1', ''], 'memo: who speaks found again in the note')
_vm.SOURCE = 'audiotestsrc is-live=true wave=sine volume=0.5'
_vf = tmp / 'memo.ogg'
_vr = _vm.Recorder(_vf, lambda level: _vlevels.append(level))
_vlevels, _vdone = [], []
from gi.repository import GLib as _VG
_vloop = _VG.MainLoop()
_vr.start()
_VG.timeout_add(1200, lambda: (_vr.stop(lambda e: (_vdone.append(e), _vloop.quit())), False)[1])
_VG.timeout_add(8000, _vloop.quit)
_vloop.run()
ok(_vdone == [''] and _vf.read_bytes()[:4] == b'OggS' and _vf.stat().st_size > 2000 and _vlevels and max(_vlevels) > 0.5, f'memo: recorded as Opus in Ogg, with the level heard ({_vf.stat().st_size} bytes, {len(_vlevels)} levels)')
_vm.SOURCE = 'autoaudiosrc'
# culling: bursts stacked
from carnet import culling as _cu
def _cm(name, when, rating=0, camera='Z6'):
    return _Media(None, 1, 'photo', name, name, 1, name, captured_at=when, rating=rating, camera=camera, uuid=name)
_cms = [_cm('a', '2026-12-03T07:52:00'), _cm('b', '2026-12-03T07:52:00', 3), _cm('c', '2026-12-03T07:52:01'), _cm('d', '2026-12-03T07:52:05'),
        _cm('e', '2026-12-03T07:52:01', camera='A7'), _cm('f', ''), _cm('g', '2026-12-03T07:52:06', -1)]
_runs = [[m.uuid for m in r] for r in _cu.bursts(_cms)]
ok(_runs == [['a', 'b', 'c'], ['e'], ['d', 'g'], ['f']], f'culling: bursts of one camera, less than a second apart ({_runs})')
ok(_cu.top_of(_cu.bursts(_cms)[0]).uuid == 'b' and _cu.top_of([_cms[0], _cms[2]]).uuid == 'a' and _cu.top_of([_cms[6], _cms[3]]).uuid == 'd', 'culling: a closed burst shows its best, else its first, never a reject first')
# culling: soft photos found (the test photos are drawn with Pillow,
# which Carnet itself does not need: without it, skipped)
import importlib.util as _ilu
if not _ilu.find_spec('PIL'):
    print('SKIP culling: soft photos found (Pillow, python3-pil, missing)')
elif _cu.available():
    from PIL import Image as _PI, ImageDraw as _PD, ImageFilter as _PF
    import random as _rnd
    _rnd.seed(4)
    _sharp = _PI.new('RGB', (1600, 1067), (120, 110, 100))
    _dr = _PD.Draw(_sharp)
    for _ in range(900):
        _x, _y = _rnd.randrange(1600), _rnd.randrange(1067)
        _dr.rectangle((_x, _y, _x + _rnd.randrange(4, 60), _y + _rnd.randrange(4, 60)), fill=tuple(_rnd.randrange(256) for _c in range(3)))
    _sp, _bp, _fp = tmp / 'sharp.jpg', tmp / 'blurred.jpg', tmp / 'flat.jpg'
    _sharp.save(_sp, quality=92)
    _sharp.filter(_PF.GaussianBlur(3)).save(_bp, quality=92)
    _PI.new('RGB', (800, 600), (90, 140, 200)).save(_fp)
    _s1, _s2 = _cu.sharpness(_sp), _cu.sharpness(_bp)
    ok(_s1 > 1.2 and _s2 < _cu.SOFT and _cu.sharpness(_fp) is None and _cu.sharpness(tmp / 'missing.jpg') is None, f'culling: sharp, blurred, flat (nothing to judge) ({_s1:.2f}, {_s2:.2f})')
    ok(_cu.soft({'a': 1.4, 'b': 0.6, 'c': 1.0, 'd': 1.35}, [[_cms[0]], [_cm('c', ''), _cm('d', '')]]) == {'b', 'c'}, 'culling: soft alone, or much softer than its burst\'s best')
# pre-cull: what is suggested, what is left out and why
from carnet import precull as _pc
_pt = [_pc.base64.b64encode(bytes((i * k) % 256 for i in range(_pc.SIGNS ** 2 * 3))).decode() for k in (3, 3, 71)]
_pms = [_cm('a', '2026-12-03T07:52:00'), _cm('b', '2026-12-03T07:52:00'), _cm('c', '2026-12-03T07:52:04'), _cm('d', '2026-12-03T07:52:06'),
        _cm('e', '2026-12-03T08:00:00'), _cm('f', '2026-12-03T08:10:00', 3), _cm('g', '2026-12-03T08:20:00', -1), _cm('h', '2026-12-03T08:30:00'),
        _cm('i', '2026-12-03T08:40:00'), _cm('j', '2026-12-03T08:50:00')]
_pl = {'a': _pc.Look(1.5, 1.2, 0.1, tiny=_pt[0]), 'b': _pc.Look(1.4, 1.1, 0.9, tiny=_pt[0]), 'c': _pc.Look(1.5, 1.0, 0.9, tiny=_pt[1]), 'd': _pc.Look(1.5, tiny=_pt[2]),
       'e': _pc.Look(1.5, 1.2, 0.05), 'f': _pc.Look(0.3), 'g': _pc.Look(1.5), 'h': _pc.Look(1.5, 0.4), 'i': _pc.Look(1.5, light=_pc.TOO_DARK)}
_pv = _pc.choose(_pms, _pl, _pc.Criteria())
ok({u: v.why for u, v in _pv.items()} == {'a': _pc.SHUT, 'b': _pc.BEST, 'c': _pc.BETTER, 'd': _pc.FINE, 'e': _pc.FINE, 'f': _pc.RATED, 'g': _pc.REJECT, 'h': _pc.SOFT, 'i': _pc.TOO_DARK, 'j': _pc.UNKNOWN},
   f'pre-cull: best of a burst and of what looks the same, eyes open; alone, closed eyes stay; rated stay; unknown stays ({ {u: v.why for u, v in _pv.items()} })')
ok(_pv['c'].better.uuid == 'b' and [m.uuid for m in _pv['a'].group] == ['a', 'b', 'c'] and {u for u, v in _pv.items() if v.suggested} == {'b', 'd', 'e', 'f', 'j'}, 'pre-cull: says which is better, and the group')
_pv = _pc.choose(_pms, _pl, _pc.Criteria(burst=False, sharp=False, eyes=False, light=False))
ok([u for u, v in _pv.items() if not v.suggested] == ['g'], 'pre-cull: nothing asked, only the rejects left out')
_pcount = [sum(v.suggested for v in _pc.choose(_pms, _pl, _pc.Criteria(amount=n)).values()) for n in range(len(_pc.AMOUNTS))]
ok(_pcount == sorted(_pcount), f'pre-cull: from fewer to more ({_pcount})')
ok(_pc.Criteria.parse(_pc.Criteria(eyes=False, amount=4).dump()) == _pc.Criteria(eyes=False, amount=4) and _pc.Criteria.parse('[x') == _pc.Criteria.parse('{"amount": 9, "burst": 2}') == _pc.Criteria()
   and _pc.Look.parse(_pl['a'].dump()) == _pl['a'] and _pc.Look.parse([1]) is None, 'pre-cull: criteria and looks kept')
if _ilu.find_spec('PIL') and _cu.available():
    import threading as _pth
    _pfiles = {'s': (_sp, [1, 1]), 'b': (_bp, [1, 1]), 'n': (tmp / 'missing.jpg', [1, 1])}
    _pdone = []
    _plooks, _pfound = _pc.look_at(_pfiles, tmp / 'no-models', 2, _pth.Event(), _pdone.append)
    ok(set(_plooks) == set(_pfound) == {'s', 'b'} and not _plooks['s'].soft and _plooks['b'].soft and not _plooks['s'].eyes_seen and sorted(_pdone) == [1, 2, 3], 'pre-cull: looked at without the models, one that cannot be read passed over')
# the notes as one document
from carnet import notes_export as _ne
from carnet.richtext import parse_markdown as _pm
_nd = _ne.Document('Sahel', '28 Nov → 8 Dec 2026', [_ne.Day('Day 1 · Saturday 28 November', [_ne.Written('Arrival', _pm('**Hot** day\n- one\n- two\n1. first\n- [x] done\n> said'))], [_ne.Caption('A.JPG', 'A caption', 'Agadez')])], 'Photos')
_nm = _ne.markdown(_nd)
ok(_nm.startswith('# Sahel\n\n_28 Nov → 8 Dec 2026_\n\n## Day 1') and '### Arrival\n\n**Hot** day' in _nm and '- **A.JPG** — A caption (Agadez)' in _nm, 'notes export: Markdown, day by day')
_no = tmp / 'notes.odt'
_ne.write(_nd, _no)
with zipfile.ZipFile(_no) as _nz:
    _ninfo = _nz.infolist()
    _ncontent = _nz.read('content.xml').decode()
    import xml.dom.minidom as _mdom
    for _nn in ('content.xml', 'styles.xml', 'meta.xml', 'META-INF/manifest.xml'):
        _mdom.parseString(_nz.read(_nn))
ok(_ninfo[0].filename == 'mimetype' and _ninfo[0].compress_type == zipfile.ZIP_STORED and 'T_bold' in _ncontent and '<text:list text:style-name="Bullets">' in _ncontent and '☑ done' in _ncontent and 'Quotations' in _ncontent, 'notes export: an OpenDocument text, well formed')
from carnet.db import Note as _NN
_ndb = Database(tmp / 'ne' / 'carnet.db')
_npr = _ndb.save_project(Project(None, 'Sahel', '2026-11-28', '2026-11-30'))
for _day, _title in (('2026-11-30', 'Last'), (None, 'Undated'), ('2026-11-28', 'First')):
    _ndb.save_note(_NN(None, _npr.id, _day, _title, 'text', body_format='markdown'))
_ndb.save_media([_Media(None, _npr.id, 'photo', 'P1.JPG', 'P1.JPG', 1, 'k1', captured_at='2026-11-28T10:00:00', rating=4, caption='Kept', uuid='n1'),
                 _Media(None, _npr.id, 'photo', 'P2.JPG', 'P2.JPG', 1, 'k2', captured_at='2026-11-28T11:00:00', rating=1, caption='Not kept', uuid='n2')])
_nn1 = [n for n in _ndb.notes(_npr.id) if n.title == 'First'][0]
_ngn = _ne.gather_note(_ndb, _npr, _nn1, True)
ok(_ngn.title == 'First' and _ngn.subtitle.startswith('Day 1 · ') and _ngn.subtitle.endswith(' — Sahel') and [c.caption for c in _ngn.days[0].captions] == ['Kept'] and _ne.markdown(_ngn) == f'# First\n\n_{_ngn.subtitle}_\n\ntext\n\n#### Photos\n\n- **P1.JPG** — Kept\n', f'notes export: one note, its day and reportage, the day\'s captions ({_ne.markdown(_ngn)!r})')
# copies of the media: no photo in one place only
from carnet import copies as _cp
_cpdb = Database(tmp / 'cp' / 'carnet.db')
_cpd = tmp / 'ssd'
_cpd.mkdir()
_disk = _cp.new_disk(str(_cpd))
_cp.save_disks(_cpdb, [_disk])
ok([d.path for d in _cp.load_disks(_cpdb)] == [str(_cpd)] and _cp.load_disks(_cpdb)[0].here, 'copies: a backup disk declared, plugged in')
_cproot = tmp / 'cpmedia'
(_cproot / 'Photos').mkdir(parents=True)
_cpf = []
for _i in range(3):
    _f = _cproot / 'Photos' / f'P{_i}.NEF'
    _f.write_bytes(b'raw' * (100 + _i))
    _cpf.append(_f)
(_cproot / 'Photos' / 'P0.xmp').write_text('<x/>')
_cpproj = Project(None, 'Agadez: market', uuid='cpproj')
_cpm = [_cp.Media(f'u{_i}', f'Photos/P{_i}.NEF', _f.stat().st_size, _f, [_cproot / 'Photos' / f'P{_i}.xmp'] if _i == 0 else []) for _i, _f in enumerate(_cpf)]
_cpm.append(_cp.Media('gone', 'Photos/P9.NEF', 10, None))
_have, _errs = _cp.copy_missing(_disk, _cpproj, _cpm[:2], {})
_cdir = _disk.folder(_cpproj)
ok(not _errs and set(_have) == {'u0', 'u1'} and (_cdir / 'Photos' / 'P0.NEF').read_bytes() == _cpf[0].read_bytes() and (_cdir / 'Photos' / 'P0.xmp').exists() and _cdir.name == 'Agadez market', f'copies: copied onto the disk, verified, with the XMP ({_cdir})')
ok(_cp.scan(_disk, _cpproj, _cpm) == _have, 'copies: a disk looked at again finds what it holds (by size)')
_cp.set_seen(_cpdb, _disk, _cpproj, _have)
_cnt = _cp.count(_cpm, {'Server': {'u1', 'gone'}}, {'SSD': _cp.seen(_cpdb, _disk, _cpproj)}, 'Here')
ok(_cnt.places == {'u0': 2, 'u1': 3, 'u2': 1, 'gone': 1} and sorted(_cnt.alone()) == ['gone', 'u2'] and _cnt.by_place == {'Here': 3, 'SSD': 2, 'Server': 2}, f'copies: how many places hold each media ({_cnt})')
# the disk of the collection unplugged: its media are still on it, in one place
def _cpon(path, away):
    return _cp.Media('u0', 'P0.NEF', 5, path, disk='/run/media/x/ssd', away=away)
_cin, _cout = [_cp.count([_m], {'Server': {'u0'}}, {'Pool': {'u0': 5}}, 'Here', {'Pool': '/run/media/x/ssd'}) for _m in (_cpon(_cpf[0], False), _cpon(None, True))]
ok(_cin == _cout and _cout.places == {'u0': 2} and _cout.by_disk == {'/run/media/x/ssd': 1} and 'Here' not in _cout.by_place, f'copies: the same whether the disk of the media is plugged in or not; a copy on that disk is no other place ({_cout})')
ok(_cp.count([_cp.Media('u0', 'P0.NEF', 5, None)], {}, {}, 'Here').places == {'u0': 0}, 'copies: a file deleted counts nowhere')
_have2, _ = _cp.copy_missing(_disk, _cpproj, _cpm, _have)
ok(set(_have2) == {'u0', 'u1', 'u2'}, 'copies: only the missing ones copied, never one not on this computer')
# the backup disks are filled by themselves (backup_service)
from carnet import backup_service as _bk, disks as _bkd
from types import SimpleNamespace as _BSN
from gi.repository import GLib as _BGL, Gtk as _BGtk
_bkdb = Database(tmp / 'bk' / 'carnet.db'); _bkroot = Path(tempfile.mkdtemp()); _bkd1 = Path(tempfile.mkdtemp())
_bkp = _bkdb.save_project(Project(None, 'Auto'))
_bkm = [_Media(None, _bkp.id, 'photo', f'B{_i}.NEF', f'B{_i}.NEF', 5, f'bk{_i}', '', f'2026-12-0{_i + 1}T10:00:00') for _i in range(4)]
for _m in _bkm:
    (_bkroot / _m.rel_path).write_bytes(b'photo')
(_bkroot / 'B0.xmp').write_text('<one/>')
_bkdb.save_media(_bkm)
_bkdisk = _cp.new_disk(str(_bkd1)); _cp.save_disks(_bkdb, [_bkdisk]); _bkto = _bkdisk.folder(_bkp)
from carnet.activity import ActivityCenter as _BAC
_bktold = []; _bkshown = []
_bkapp = _BSN(db=_bkdb, activity=_BAC(), cloud=None, get_windows=lambda: [_BSN(media="a transcript"), _bkwin])
_bkapp.backup = _bks = _bk.BackupService(_bkapp)
_bkitems = [_BSN(media=m, raw=None, path=_bkroot / m.rel_path, available=True, linked=True) for m in _bkm]
_bkwin = _BSN(db=_bkdb, project=_bkp, get_application=lambda: _bkapp, toast=_bktold.append,
              media=_BSN(_items=_bkitems[:3], importing=False), dashboard=_BSN(show_copies=lambda: _bkshown.append(1)))
_bkdelay, _bk.DELAY, _bk.TELL_EVERY = _bk.DELAY, 0, 0
_bkreal = _cp.copy_verified
def _bkwait(what, seconds=20):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        _BGL.MainContext.default().iteration(False); time.sleep(0.002)
    return what()
_bkidle = lambda: not _bks._jobs and not _bks._timer
_bkhas = lambda: sorted(p.name for p in _bkto.iterdir()) if _bkto.is_dir() else []
_bkgate = threading.Event(); _bkgate.set(); _bkcopied = []
def _bkcopy(source, target, *a, **k):
    if source.suffix == '.NEF':
        _bkcopied.append(source.name)
        if len(_bkcopied) == 2:
            _bkgate.wait(20)
    return _bkreal(source, target, *a, **k)
try:
    _cp.copy_verified = _bkcopy; _bkgate.clear()
    _bkgui = _BGtk.init_check()
    if _bkgui:
        from carnet.copies_dialog import StorageDialog as _BCD
        from carnet.cloud_page import CloudPage as _BCP
        _bkwin.connect, _bkwin.disconnect = (lambda *_a: 0), (lambda *_a: None); _bkwin.cloud = _BCP(_bkwin)
        _bkdialog = _BCD(_bkwin)
    _bks.soon(_bkwin)
    ok(_bkwait(lambda: (_j := _bks.job(_bkp.uuid)) is not None and _j.copied == 1 and _bkapp.activity.tasks[0].detail == '1 of 3'), f'backup: starts by itself, says how far it is ({_bkcopied})')
    if _bkgui:
        _bkl = _bkdialog._copying[_bkdisk.id]
        ok('1 of 3' in _bkl.get_subtitle() and _bkl.held.get_label() == '1 of 3' and _bkl.bar.get_fraction() > 0.3, f'backup: the copy under way is shown in the dialog ({_bkl.get_subtitle()})')
    _bkgate.set()
    ok(_bkwait(_bkidle) and _bkhas() == ['B0.NEF', 'B0.xmp', 'B1.NEF', 'B2.NEF'] and len(_cp.seen(_bkdb, _bkdisk, _bkp)) == 3 and _bkapp.activity.tasks == [] and len(_bktold) == 1 and _bkshown, f'backup: all copied, told once ({_bkhas()}, {_bktold})')
    if _bkgui:
        ok(_bkdialog._copying == {} and _bkdialog._disk_state(_bkdisk, None)[1] == '' and _bkdialog._disk_state(_bkdisk, None)[0].startswith('Up to date'), 'backup: then the disk is up to date')
    _bks.soon(_bkwin)
    ok(_bkwait(_bkidle) and len(_bkcopied) == 3 and len(_bktold) == 1, 'backup: nothing new, nothing copied nor told')
    # an import, and a caption written later
    _bkwin.media._items = _bkitems
    (_bkroot / 'B0.xmp').write_text('<two/>'); os.utime(_bkroot / 'B0.xmp', (time.time() + 9, time.time() + 9))
    _bks.written()
    ok(_bkwait(_bkidle) and _bkcopied[3:] == ['B3.NEF'] and (_bkto / 'B0.xmp').read_text() == '<two/>', 'backup: only the media imported since, the XMP written since follow')
    # a long import: copied as it comes, said once when it is over
    _bkn = len(_bktold); _bkwin.media.importing = True
    def _bkadd(i):
        (_bkroot / f'C{i}.NEF').write_bytes(b'photo')
        _bkwin.media._items = _bkwin.media._items + [_BSN(media=_Media(None, _bkp.id, 'photo', f'C{i}.NEF', f'C{i}.NEF', 5, f'bkc{i}', '', '2026-12-09T10:00:00', uuid=f'bkc{i}'), raw=None, path=_bkroot / f'C{i}.NEF', available=True, linked=True)]
    for _i in range(3):
        _bkadd(_i); _bks.written(); _bkwait(_bkidle)
    ok({'C0.NEF', 'C1.NEF', 'C2.NEF'} <= set(_bkhas()) and len(_bktold) == _bkn, f'backup: during an import, copied as it comes, nothing said ({_bktold[_bkn:]})')
    _bkwin.media.importing = False; _bks.soon(_bkwin); _bkwait(_bkidle); _bks.soon(_bkwin)
    ok(_bkwait(_bkidle) and _bktold[_bkn:] == [f'The media are on {_bkdisk.name}'], f'backup: said once, when the import is over ({_bktold[_bkn:]})')
    # one that cannot be copied is said at the end too, not as if all were there
    _bkn = len(_bktold); _bkwin.media.importing = True
    (_bkto / 'C3.NEF').write_bytes(b'other file'); _bkadd(3); _bks.written(); _bkwait(_bkidle); _bkadd(4); _bks.written(); _bkwait(_bkidle)
    _bkquiet = len(_bktold) == _bkn; _bkwin.media.importing = False; _bks.soon(_bkwin)
    ok(_bkwait(_bkidle) and _bkquiet and len(_bktold) == _bkn + 1 and _bktold[-1].startswith('1 '), f'backup: a failure during an import is said once, at its end ({_bktold[_bkn:]})')
    (_bkto / 'C3.NEF').unlink(); _bkwin.media._items = _bkitems
    # stopped by hand: left alone until asked for
    (_bkto / 'B1.NEF').unlink(); _bks.stop(_bkdisk.id); _bks._looked.clear(); _bks.soon(_bkwin)
    ok(_bkwait(_bkidle) and 'B1.NEF' not in _bkhas(), 'backup: stopped, it does not start again by itself')
    _bks.retry(_bkdisk, _bkwin)
    ok(_bkwait(_bkidle) and 'B1.NEF' in _bkhas(), 'backup: asked for, it goes on')
    # another file of the name: never replaced, told, not tried for ever
    (_bkto / 'B2.NEF').write_bytes(b'other file'); _bks.written(); _bkwait(_bkidle); _bkn = len(_bktold); _bks.written()
    ok(_bkwait(_bkidle) and (_bkto / 'B2.NEF').read_bytes() == b'other file' and list(_bks.failed(_bkdisk.id, _bkp.uuid)) == [_bkm[2].uuid] and len(_bktold) == _bkn, 'backup: a different file on the disk is kept, the failure told once')
    # the empty folder where a disk was mounted is not the disk
    _bkd._keep(_bkdb, [_bkd.Disk('id', 'T7', str(_bkd1))])
    (_bkto / 'B1.NEF').unlink(); _bks.written()
    ok(not _cp.load_disks(_bkdb)[0].here and _bkwait(_bkidle) and 'B1.NEF' not in _bkhas(), 'backup: nothing written where the disk is not mounted')
    ok(_bks.failed(_bkdisk.id, _bkp.uuid) == {}, 'backup: all is tried anew once the disk is back')
    _bkelse = str(_bkd1) + 'x'
    _bkd.follow(_bkdb, [_bkd.Volume('id', 'T7', _bkelse)])
    ok(_cp.load_disks(_bkdb)[0].path == _bkelse, 'backup: a disk mounted elsewhere is followed')
    ok(_cp.elsewhere([_cp.Media('a', 'a', 1, None, disk='/d'), _cp.Media('b', 'b', 1, None)], _bkd.Disk('i', 'n', '/d'))[0].uuid == 'b', 'backup: not onto the very disk of the media')
    _bks.close()
finally:
    _cp.copy_verified = _bkreal; _bkgate.set(); _bk.DELAY = _bkdelay
# tasks of the dashboard: those to come are put away under a line
from carnet import dashboard as _tda
_tdt = [AgendaItem(None, 1, dbm.TASK, *x) for x in (('late', '2026-12-10'), ('today', '2026-12-22'), ('soon', '2026-12-24'), ('far', '2027-02-01'), ('undated', None))]
from datetime import datetime as _tdd
_tdu = lambda day: _tdd.fromisoformat(day + 'T12:00').astimezone(dbm.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
_tdt += [AgendaItem(None, 1, dbm.TASK, *x, done=True, updated_at=_tdu(at)) for *x, at in (('ticked', '2026-12-10', '2026-12-22'), ('ticked undated', None, '2026-12-22'), ('ticked before', '2026-12-10', '2026-12-10'), ('undated before', None, '2026-12-01'))]
_tds = lambda shown: [[t.title for t in part] for part in _tda.sort_tasks(_tdt, shown, '2026-12-22')]
ok(_tds('2026-12-22') == [['late'], ['today', 'undated'], [], ['soon', 'far'], ['ticked', 'ticked undated']], 'tasks: those of the days to come apart, the undated ones stay; done, only those ticked that day')
ok(_tds('2026-12-25') == [[], ['undated'], ['late', 'today', 'soon'], ['far'], []], 'tasks: from a day to come, those due before it apart, none said overdue')
ok(_tds('2026-12-01') == [['late'], ['today', 'undated'], [], ['soon', 'far'], ['undated before']], "tasks: from a day gone by, today's are never put away; done, those ticked that day")
# the events to come too, all of them, under a line of their own
from types import SimpleNamespace as _TSN
from gi.repository import Gtk as _TGtk
if _TGtk.init_check():
    _tdl = []; _tdp = _TSN(coming=_TGtk.Box(), todo=_TGtk.Box(), report=_TSN(get_visible=lambda: False), _item_list=lambda items, **_k: (_tdl.append([e.title for e in items]), _TGtk.Box())[1])
    _tdp._items = [AgendaItem(None, 1, dbm.EVENT, f'e{_i}', f'2026-12-{20 + _i}') for _i in range(9)]
    _tdp._group = lambda *a: _tda.DashboardPage._group(_tdp, *a)
    def _tdnames(box):
        found, kid = [], box.get_first_child()
        while kid is not None:
            if isinstance(kid, _TGtk.Label): found.append(kid.get_label())
            kid = kid.get_next_sibling()
        return found
    _tda.DashboardPage._build_coming(_tdp, '2026-12-20')
    ok(_tdnames(_tdp.coming) == ['Coming up'] and _tdl == [[f'e{_i}' for _i in range(1, 9)]], f'events to come: all of them under their title, none folded ({_tdl})')
    _tda.DashboardPage._build_coming(_tdp, '2026-12-28'); ok(_tdp.coming.get_first_child() is None, 'events to come: no title when there are none')
    from datetime import date as _tddate, timedelta as _tddelta
    _tdday = lambda n: (_tddate.today() + _tddelta(days=n)).isoformat()
    _tdp._items = [AgendaItem(None, 1, dbm.TASK, *x) for x in (('late', _tdday(-2)), ('today', _tdday(0)), ('soon', _tdday(2)), ('far', _tdday(9)), ('undated', None))]
    _tdl.clear(); _tda.DashboardPage._build_todo(_tdp, _tdday(0))
    ok(_tdnames(_tdp.todo) == ['Tasks', 'Tasks coming up'] and _tdl == [['late', 'today', 'undated'], ['soon', 'far']], f'tasks of today: the late ones first ({_tdl})')
    _tdl.clear(); _tda.DashboardPage._build_todo(_tdp, _tdday(2))
    ok(_tdnames(_tdp.todo) == ['Tasks for that day', 'Tasks due earlier', 'Tasks without a date', 'Tasks coming up'] and _tdl == [['soon'], ['late', 'today'], ['undated'], ['far']], f'tasks of a day to come: each group under its title ({_tdl})')
    _tdl.clear(); _tda.DashboardPage._build_todo(_tdp, _tdday(-2))
    ok(_tdnames(_tdp.todo) == ['Tasks'] and _tdl == [['late']], f'tasks of a day gone by: its own only ({_tdl})')
# the band of a day: its hours, its lines, its photos put together
from carnet import day_band as _bd
ok(_bd.span(None, []) == (5, 21) and _bd.span(_bd.Sky(4.6, 22.3), []) == (3, 24) and _bd.span(None, [2.5, 23.2]) == (2, 24), 'day band: from before the sun to after it, and all the day holds')
ok(_bd.lanes([(0, 100), (50, 150), (104, 200), (120, 210)]) == [0, 1, 0, 2] and _bd.lanes([]) == [], 'day band: events at the same hour one under the other')
ok(_bd.group([8.0, 8.4, 9.1, 12.0], 1.0) == [[0, 1], [2], [3]] and _bd.hours('08:30') == 8.5 and _bd.hours('') is None and _bd.hours(None) is None, 'day band: photos taken around the same time are one')
if _TGtk.init_check():
    from datetime import date as _bdd
    _bdo = []
    _bdm = lambda at, kind='photo', **k: _TSN(texture=None, connect=lambda *_a: 1, disconnect=lambda _h: None, media=_TSN(uuid=at, kind=kind, captured_at=f'2026-12-03T{at}:00' if at else '', rating=0, veiled=False, width=3, height=2, caption='', place='', **k))
    _bde = [AgendaItem(None, 1, dbm.EVENT, 'late', '2026-12-03', '23:30'), AgendaItem(None, 1, dbm.EVENT, 'all day', '2026-12-03'), AgendaItem(None, 1, dbm.EVENT, 'early', '2026-12-03', '02:00', '03:00'), AgendaItem(None, 1, dbm.EVENT, 'too', '2026-12-03', '02:30')]
    _bdb = _bd.DayBand(_bdd(2026, 12, 3), None, _bde, [_bdm('10:00'), _bdm(''), _bdm('09:00', 'audio')], None, _bdo.append, None)
    ok([e.title for e in _bdb.events] == ['early', 'too', 'late'] and _bdb.span == (2, 24) and _bdb.times == [9.0, 10.0], 'day band: whatever the hour, an event is in it; what has no hour is not')
    ok(all(0 <= a < b <= 500 for a, b in _bdb._boxes(500)) and _bdb.measure(_TGtk.Orientation.VERTICAL, 500)[0] == _bd.SUN_LINE + _bd.HOURS + 2 * _bd.LANE + _bd.PRINTS, f'day band: nothing cut at its ends, as high as its lines ({_bdb._boxes(500)})')
    _bdb._buttons[0].emit('clicked'); ok(_bdo == [_bde[2]], 'day band: a click opens the event')
    from carnet.alerts_card import Alert as _Al, AlertsCard as _AlC
    _alc = _AlC(); _alg = []
    _alc.tell([_Al('Passport expires', 'Passport', action=lambda: _alg.append('p'))]); _alone = _alc.get_row_at_index(0); _alone.emit('activated')
    ok(_alc.get_visible() and _alone.get_title() == 'Passport expires' and _alg == ['p'], 'alerts: the only one said as it is, a click goes there')
    _alc.tell([_Al('Passport expires', 'Passport'), _Al('2 files are damaged', '2 files', True)]); _alone = _alc.get_row_at_index(0)
    ok(_alone.get_title() == '2 to look at' and _alone.get_subtitle() == 'Passport · 2 files' and _alc.get_row_at_index(1) is None, 'alerts: several in one line'); _alone.set_expanded(True)
    _alc.tell([_Al('Passport expires', 'Passport'), _Al('3 files are damaged', '3 files', True)]); ok(_alc.get_row_at_index(0).get_expanded(), 'alerts: unfolded, it stays so')
    _alc.tell([]); ok(not _alc.get_visible(), 'alerts: nothing without any')
# the stops of a day: where several photos were taken at one place
from carnet import stops as _stp
_stm = lambda at, la, lo, place='': _TSN(media=_TSN(captured_at=f'2026-12-03T{at}:00', latitude=la, longitude=lo, place=place))
_sts, _sta = _stp.find_stops([_stm('12:00', 16.98, 8.0, 'Agadez'), _stm('08:00', 16.97, 7.99), _stm('09:30', 16.9705, 7.9905), _stm('12:20', 16.9801, 8.0001, 'Agadez'), _stm('18:00', 16.9702, 7.9901), _stm('15:00', 17.2, 8.3), _stm('16:00', None, None)])
ok([(s.hours, len(s.items), s.place) for s in _sts] == [(('08:00', '18:00'), 3, ''), (('12:00', '12:20'), 2, 'Agadez')] and [i.media.captured_at[11:16] for i in _sta] == ['15:00'], f'stops: photos at one place, by their first hour; one alone is no stop ({[(s.hours, len(s.items)) for s in _sts]})')
_stn = [_stm(f'{n % 24:02d}:00', 48 + (n // 2) * .01, 179.9 + (n % 2) * 1e-4) for n in range(4000)]
# the line drawn of a track: few points, none far from the real one
import math as _slm, time as _slt
from carnet import geo as _slg
_slp = [(16.9 + n * 2e-6, 8 + .01 * _slm.sin(n / 4000)) for n in range(40000)]; _sl0 = _slt.monotonic(); _sls = _slg.simplified(_slp, 15); _sl0 = _slt.monotonic() - _sl0
def _sloff(p):
    return min(_slm.hypot((p[0] - a[0] - t * (b[0] - a[0])) * 111320, (p[1] - a[1] - t * (b[1] - a[1])) * 106500) for a, b in zip(_sls, _sls[1:]) for t in [max(0, min(1, ((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2)))])
ok(len(_sls) < 200 and _sls[0] == _slp[0] and _sls[-1] == _slp[-1] and max(map(_sloff, _slp[::97])) < 25 and _sl0 < 5, f'track drawn: {len(_slp)} points in {len(_sls)}, at most {max(map(_sloff, _slp[::97])):.0f} m away')
ok(_slg.simplified([(1, 2)] * 5, 5) == [(1, 2)] * 2 and _slg.simplified([], 5) == [] and _slg.simplified([(1, 2)], 5) == [(1, 2)], 'track drawn: one that never moved, an empty one')
ok(len(_stp.find_stops([_stm('08:00', 16.97, 7.99), _stm('09:00', 16.98, 7.99)], 2)[0]) == 1 and not _stp.find_stops([_stm('08:00', 16.97, 7.99), _stm('09:00', 16.98, 7.99)])[0], 'stops: seen from afar, media further apart are one')
import time as _stt; _st0 = _stt.monotonic(); ok([len(_stp.find_stops(x)[k]) for x, k in ((_stn, 0), (_stn, 1), ([], 0))] == [2000, 0, 0] and _stt.monotonic() - _st0 < 5, 'stops: thousands of media, quickly')
# the daily check of the server: what it found, or why it failed, is told
from carnet import cloud_page as _vpg
_vst = {'destination': 'd', 'sent': {'a': 1, 'b': 1}}; _vstop = [False]
_vsv = _TSN(state=lambda _p: _vst, _end=lambda: _vstop[0], db=_TSN(set_setting=lambda *_a: None), emit=lambda *_a: None, _copies_now=lambda _p: None, _next=lambda _s: False)
_vrun = lambda report, error='': CloudService._verified(_vsv, _TSN(uuid='u'), _TSN(finish=lambda: None), report, error, 'd')
_vstop[0] = True; _vrun(None, 'stopped'); _vstop[0] = False
ok(_vpg._check_text(_vst) == '', 'cloud check: stopped by hand is no failure')
_vrun(None, 'No route <x>')
ok('No route <x>' in _vpg._check_text(_vst) and 'right size' not in _vpg._check_text(_vst), 'cloud check: a failure is told, even before any check')
_vrun(cl.Check(checked=2, listed={'a', 'b'}))
ok('right size' in _vpg._check_text(_vst) and 'No route' not in _vpg._check_text(_vst), 'cloud check: once it works again, the failure is gone')
_vrun(None, 'No route')
ok([('right size' in x, 'No route' in x) for x in _vpg._check_text(_vst).split('\n')] == [(True, False), (False, True)], 'cloud check: the last good check stays above the failure')
_vrun(cl.Check(checked=2, listed={'a', 'b'}, missing=['a']))
ok('missing' in _vpg._check_text(_vst) and set(_vst['sent']) == {'b'}, 'cloud check: a missing file is told')
# a sending under way: each media counts as soon as it is on the server,
# checked, never before; the dialog follows without reading a file again
from types import SimpleNamespace as _CSN
from carnet import cloud_service as _ccs, copies_dialog as _ccd, dashboard as _cda
from gi.repository import GLib as _CGL, Gtk as _CGtk
_ccdb = Database(tmp / 'cplive' / 'carnet.db'); _ccroot = Path(tempfile.mkdtemp()); _ccsrv = Path(tempfile.mkdtemp())
_ccp = _ccdb.save_project(Project(None, 'Live')); _ccdb.set_media_root(_ccp.uuid, str(_ccroot))
_ccm = [_Media(None, _ccp.id, 'photo', f'L{_i}.NEF', f'L{_i}.NEF', 5, f'live{_i}', '', f'2026-12-0{_i + 1}T10:00:00') for _i in range(4)]
for _m in _ccm:
    (_ccroot / _m.rel_path).write_bytes(b'photo')
_ccdb.save_media(_ccm)
cl.save_destinations(_ccdb, [cl.Destination('live', 'Live', _ccsrv.as_uri(), False)])
_ccdb.set_setting(f'cloud:{_ccp.uuid}', _js.dumps({'destination': 'live', 'auto': False}))
_cctask = _CSN(update=lambda *_a: None, finish=lambda: None)
_ccapp = _CSN(db=_ccdb, activity=_CSN(add=lambda *_a: _cctask), flush_windows=lambda: None)
_ccsvc = CloudService(_ccapp); _ccapp.cloud = _ccsvc
_cctold = []; _ccsvc.connect('copies-changed', lambda _s, u: _cctold.append((u, len(_ccsvc.on_server(_ccp) & {m.uuid for m in _ccm}))))
def _ccwait(what, seconds=20):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        _CGL.MainContext.default().iteration(False); time.sleep(0.002)
    return what()
_ccgui = _CGtk.init_check()
_ccrow = []
if _ccgui:
    _ccwin = _CSN(db=_ccdb, project=_ccp, get_application=lambda: _ccapp, dashboard=_CSN(), connect=lambda *_a: 0, disconnect=lambda *_a: None, flush=lambda: None,
                  media=_CSN(_items=[_CSN(media=m, raw=None, path=_ccroot / m.rel_path, available=True, linked=True) for m in _ccm]))
    from carnet import cloud_page as _ccpg
    _ccpage = _ccwin.cloud = _ccpg.CloudPage(_ccwin); _ccdialog = _ccd.StorageDialog(_ccwin)
    _ccdash = _CSN(window=_ccwin, project=_ccp, copies_dialog=_ccdialog, _looked=_ccd.look_at(_ccwin),
                   exports=_CSN(alone=0, show_alone=lambda: _ccrow.append(_ccdash.exports.alone)))
    _ccdash._count_alone = lambda: _cda.DashboardPage._count_alone(_ccdash); _ccdash.alone = set(); _ccdash.awaited = lambda: _cda.DashboardPage.awaited(_ccdash); _ccdash._report_soon = lambda: None
    _ccsvc.connect('copies-changed', lambda s, u: _cda.DashboardPage._sent_more(_ccdash, s, u))
_ccsent = []; _ccgate = threading.Event()
_ccreal = (cl.send_file, cl.write_manifest, _ccs.TELL_MS, _ccd.look_at)
def _ccsend(source, target, *a, **k):
    if len(_ccsent) == 3:           # the backup and two photos are there
        _ccsent.append('')
        _ccgate.wait(30)
    size = _ccreal[0](source, target, *a, **k)
    _ccsent.append(source.name)
    return size
def _ccmanifest(folder, manifest, *a, **k):
    if len(manifest.files) > 1:     # the last one: the connection is gone
        raise cl.CloudError('gone')
    return _ccreal[1](folder, manifest, *a, **k)
try:
    cl.send_file, cl.write_manifest, _ccs.TELL_MS = _ccsend, _ccmanifest, 20
    def _ccnolook(*_a, **_k): raise AssertionError('files read again')
    _ccd.look_at = _ccnolook
    _ccbase = _ccsvc.summary(_ccp); _ccitems = _ccsvc.items
    _ccsvc._send(_ccp, _ccsvc.settings(_ccp))
    ok(_ccwait(lambda: _cctold and _cctold[-1] == (_ccp.uuid, 2)) and _ccsvc.running == _ccp.uuid and not _ccsvc.state(_ccp).get('sent'),
       f'copies: during a sending, the media there counted, not the one on its way ({_cctold})')
    _ccsvc.items = _ccnolook
    _ccnow = _ccsvc.followed(_ccp, _ccbase)
    ok((_ccbase.sent_files, _ccnow.sent_files, _ccnow.sent_bytes, _ccnow.todo_files) == (0, 3, 10, 2), f'cloud: what is sent and left follows the sending, no file read again ({_ccnow})')
    _ccold = _ccs.replace(_ccbase, waiting={k: ('9:9', s) for k, (_g, s) in _ccbase.waiting.items()})
    ok(_ccsvc.followed(_ccp, _ccold).sent_files == 0, 'cloud: a file changed since the sending began is still to send')
    if _ccgui:
        _ccpage._summary = _ccbase
        _ccpage._sent_more(_ccsvc, _ccp.uuid)
        ok(_ccpage.sent_row.get_subtitle().startswith('3 of 5 files') and _ccpage.percent.get_label() == '50%' and _ccpage.verdict_detail.get_label().startswith('2 files left') and _ccpage.bar.get_visible() and not _ccpage.level.get_visible(), f'cloud: the tab follows the sending ({_ccpage.sent_row.get_subtitle()}, {_ccpage.percent.get_label()})')
    _ccsvc.items = _ccitems
    if _ccgui:
        ok(_ccdialog.server_held.get_label() == _ccdialog._held(2) and _ccdialog.card.verdict.get_label() == '2 media in one place only' and _ccdialog.card.detail.get_label() == 'On their way to Live' and _ccdialog.server_row.get_subtitle().startswith('Sending…') and _ccdialog.server_bar.get_visible() and _ccdialog.server_stop.get_visible() and _ccrow[-1] == 2,
           f'copies: the dialog and the Dashboard follow the sending, no file read again ({_ccrow})')
    _ccgate.set()
    ok(_ccwait(lambda: not _ccsvc.running) and set(_ccsvc.state(_ccp)['sent']) == {'project'} and _ccsvc.state(_ccp)['error'] == 'gone' and _cctold[-1][1] == 0,
       'copies: the connection lost, only what the server lists is kept')
    cl.write_manifest = _ccreal[1]
    _ccsvc._end(); _ccsvc._send(_ccp, _ccsvc.settings(_ccp))
    ok(_ccwait(lambda: not _ccsvc.running) and len(_ccsvc.state(_ccp)['sent']) == 5 and _cctold[-1][1] == 4 and not _ccsvc._telling
       and (not _ccgui or (_ccdialog.server_held.get_label() == _ccdialog._held(4) and _ccrow[-1] == 0 and _ccdialog.card.verdict.get_label() == 'Every media is in two places at least' and _ccdialog.server_row.get_subtitle() == 'Everything is there' and not _ccdialog.server_bar.get_visible() and not _ccdialog.server_stop.get_visible())), 'copies: all sent, all counted at once')
finally:
    cl.send_file, cl.write_manifest, _ccs.TELL_MS, _ccd.look_at = _ccreal; _ccgate.set()
if _ccsvc._delay:
    _CGL.source_remove(_ccsvc._delay); _ccsvc._delay = 0
# the disk of the media unplugged before all was sent: Storage & Cloud,
# the end of the day and the page of the Cloud say the same as before
from carnet import disks as _cud, end_of_day as _cue, end_of_day_window as _cuw
_cust = _ccsvc.state(_ccp); _culeft = [_ccm[0].uuid, _ccm[2].uuid]
_custate = lambda sent: _ccdb.set_setting(f'cloud_state:{_ccp.uuid}', _js.dumps({**_cust, 'sent': sent}))
_cuall = dict(_cust['sent']); _custate({k: v for k, v in _cuall.items() if k not in _culeft})
_ccdb.set_setting(_cud.SETTING, _js.dumps({'u-cu': {'name': 'media-ssd', 'root': str(_ccroot)}}))
def _culook(away):
    win = _CSN(db=_ccdb, project=_ccp, get_application=lambda: _ccapp, media=_CSN(_items=[
        _CSN(media=m, raw=None, path=_ccroot / m.rel_path, available=not away, linked=True, absence=_CSN(state=_cud.UNPLUGGED if away else _cud.HERE)) for m in _ccm]))
    f = _cuw.check(win, '2026-12-01'); s = _ccsvc.summary(_ccp)
    return (len(_ccd.look_at(win).count(_ccd.servers_of(win)).alone()), f.alone, f.sending, f.todo_files, f.todo_bytes, s.local_files, s.sent_files, s.todo_bytes), f, s
_cumount = _cud.os.path.ismount; _cuaway = _ccroot.with_name(_ccroot.name + '-away')
try:
    _cud.os.path.ismount = lambda p: str(p) == str(_ccroot) or _cumount(p)
    _cuin, _cufi, _cusi = _culook(False)
    _cud.os.path.ismount = _cumount; _ccroot.rename(_cuaway)
    _cuout, _cufo, _cuso = _culook(True)
    ok(_cuin == _cuout and _cuout[:4] == (2, 1, _cue.LEFT, 2), f'unplugged: what is not on the server is said left to send, as when the disk is there ({_cuin}, {_cuout})')
    ok(_cusi.away == {} and _cufi.can_send and set(_cuso.away) == set(_culeft) and _cufo.unplugged == ['media-ssd'] and not _cufo.can_send and not _cuso.can_send, f'unplugged: the disk to plug in is named, nothing can be sent meanwhile ({_cuso.away})')
    ok(_ccsvc.items(_ccp, _ccsvc.settings(_ccp), None) == [], 'unplugged: a sending never takes a file that is not there')
    _custate(_cuall)
    ok(_culook(True)[0][2:4] == (_cue.SENT, 0) and _ccsvc.summary(_ccp).away == {}, 'unplugged: all sent before, everything is on the server')
    _custate({k: v for k, v in _cuall.items() if k not in _culeft}); _ccdb.set_setting(_cud.SETTING, '{}')
    ok(_ccsvc.summary(_ccp).todo_files == 0, 'unplugged: a file deleted from this computer is not left to send')
finally:
    _cud.os.path.ismount = _cumount
    if _cuaway.exists():
        _cuaway.rename(_ccroot)
    _custate(_cuall)
# what was said and written: a project with an interview and notes
from carnet.db import FactCheck as _FCk, Transcript as _FTr, Note as _FNo
_fdb = Database(tmp / 'fc' / 'carnet.db')
_fpr = _fdb.save_project(Project(None, 'Agadez', '2026-11-28', '2026-12-08'))
_fdb.save_media(_Media(None, _fpr.id, 'audio', 'Audio/ZOOM1.WAV', 'ZOOM1.WAV', 1, 'z', captured_at='2026-12-03T11:40:00', uuid='fa1'))
_ftr = _FTr(None, _fpr.id, 'fa1', 'en', speakers='{"labels": [0, 1], "names": {"0": "Ibrahim Moussa"}}')
_ftr.set_parts([(0, 4000, 'We are three hundred drivers now.'), (4000, 9000, 'Nobody knows why. The UNHCR said so in March.')])
_fdb.save_transcript(_ftr)
_fdb.save_note(_FNo(None, _fpr.id, '2026-12-03', 'Quotes — ZOOM1.WAV', '> We are three hundred drivers now.', body_format='markdown'))
_fdb.save_note(_FNo(None, _fpr.id, '2026-12-03', 'Prices', 'Millet up by a third since the border closed.', body_format='markdown'))
# the facts checked in earlier versions: no longer shown, never lost
_fdb.save_fact_check(_FCk(None, _fpr.id, 'wrong', 'The union says 240', 'f1' * 16))
_fbz = tmp / 'facts.zip'; backup.export_backup(_fdb, _fbz, [_fpr.id])
_fdb2 = Database(tmp / 'fc2' / 'carnet.db'); backup.import_backup(_fdb2, _fbz)
ok([(c.uuid, c.state, c.note) for c in _fdb2.fact_checks(_fdb2.list_projects()[0].id)] == [('f1' * 16, 'wrong', 'The union says 240')], 'facts: what was checked, backed up')
_fsh = Path(tempfile.mkdtemp()); _fdb3 = Database(tmp / 'fc3' / 'carnet.db')
sync.synchronize(_fdb, _fsh); sync.synchronize(_fdb3, _fsh)
ok([c.state for c in _fdb3.fact_checks(_fdb3.find_project_by_uuid(_fpr.uuid).id)] == ['wrong'], 'facts: what was checked, synchronised')
# what was said, searched by its meaning (the vectors without the model)
from carnet import meaning as _mn
ok(_mn.key_of('p', 'transcript', 'fa1', 'We are  three hundred Déjà.') == 'cb4759c0c5164e4f9e9590ec214e4804' and _mn.sentences('Nobody knows why. The\nUNHCR said so') == ['Nobody knows why.', 'The UNHCR said so'], 'meaning: a sentence keeps the key its vector is kept by')
from carnet.transcript_window import open_source as _mopen, quote_markdown as _mquote
_mwent = []; _mopen(type('_W', (), {'show_record': lambda _s, *a: _mwent.append(a), 'present': lambda _s: _mwent.append('shown')})(), 'note', 'n1')
_mopen(type('_W', (), {'media': type('_P', (), {'_items': []})()})(), 'transcript', 'gone')
ok(_mwent == [('note', 'n1'), 'shown'], 'meaning: a passage found leads to its note; an interview gone opens nothing')
ok(_mquote('Il y en a mille.', 'Speaker 1', 3723000).count('Il y en a mille.') == 1 and '1:02:03' in _mquote('Il y en a mille.', 'Speaker 1', 3723000), 'transcript: a quote says its words and when')
_mp = _mn.passages(_fdb, _fpr)
ok([(p.source, p.who, p.at_ms) for p in _mp][:2] == [('transcript', 'Ibrahim Moussa', 0), ('transcript', 'Speaker 2', 4000)] and any(p.source == 'note' and 'Millet' in p.text for p in _mp), 'meaning: the passages of the interviews (who, when) and notes')
_mmedia = _fdb.media(_fpr.id)[0]; _mmedia.caption = 'Camels  resting by the well'; _mmedia.place = 'Agadez'; _mmedia.tags = ['market']; _fdb.save_media(_mmedia)
_mcap = [p for p in _mn.passages(_fdb, _fpr) if p.source == 'caption']
ok(len(_mcap) == 1 and _mcap[0].text == 'Camels resting by the well' and _mcap[0].document == 'Camels resting by the well (Agadez, market)' and _mcap[0].ref == _mmedia.uuid and _mcap[0].project == _fpr.uuid, 'meaning: the captions searched too, with their place and tags')
_mkey = _mcap[0].key; _mmedia.tags = ['well']; _fdb.save_media(_mmedia)
ok([p.key for p in _mn.passages(_fdb, _fpr) if p.source == 'caption'] != [_mkey] and any(p.source == 'caption' for p in _mn.all_passages(_fdb)), 'meaning: a new tag, the caption read again; every project searched')
_mst = _mn.Store(tmp / 'meaning' / 'meaning.db')
_mst.put({'a': [1.0, 0.0, 0.0], 'b': [0.0, 1.0, 0.0], 'c': [0.7, 0.7, 0.0]})
_mv = _mst.get(['a', 'b', 'c', 'zz'])
ok(sorted(_mv) == ['a', 'b', 'c'] and list(_mv['c']) == [0.699999988079071, 0.699999988079071, 0.0], 'meaning: the vectors kept on this computer, once')
_mps = [_mn.Passage(k, k, 'note', 'n') for k in ('a', 'b', 'c')]
ok([p.key for _s, p in _mn.nearest([1.0, 0.1, 0.0], _mps, _mv)] == ['a', 'c'] and _mn.nearest([0.0, 0.0, 1.0], _mps, _mv) == [], 'meaning: the nearest first, nothing when nothing is near')
_mst.close()
# a download that fails on the network says why, plainly
import ssl as _ssl, urllib.error as _ue
ok(_gn.network_error(_ue.URLError(_ssl.SSLCertVerificationError(1, 'Hostname mismatch')), _gn.URL) == 'Connection not trusted' and _gn.network_error(_ue.URLError('timed out'), _gn.URL) == 'Connection error', 'downloads: a failure on the network told shortly')
# the report of a day
from carnet import day_report as _drp
from carnet.db import Transaction as _Tx, Note as _Nt
dm_ = [_Media(None, 1, 'photo', 'a.NEF', 'a', 1, 'a', uuid='d1', captured_at='2026-12-02T09:00:00', rating=5, place='Kalsaka, Burkina Faso'),
       _Media(None, 1, 'photo', 'b.NEF', 'b', 1, 'b', uuid='d2', captured_at='2026-12-02T10:00:00', rating=-1),
       _Media(None, 1, 'photo', 'c.NEF', 'c', 1, 'c', uuid='d3', captured_at='2026-12-02T11:00:00', rating=3),
       _Media(None, 1, 'video', 'v.MOV', 'v', 1, 'v', uuid='d4', captured_at='2026-12-02T12:00:00', duration=125.0),
       _Media(None, 1, 'audio', 's.WAV', 's', 1, 's', uuid='d5', captured_at='2026-12-02T13:00:00', duration=600.0),
       _Media(None, 1, 'photo', 'x.NEF', 'x', 1, 'x', uuid='d6', captured_at='2026-12-03T09:00:00', rating=5)]
dm_[0].people = [7]; dm_[4].people = [7, 8]
tx_ = [_Tx(None, 1, 'expense', '2026-12-02', 'food', 'Repas', 4200, 'EUR'), _Tx(None, 1, 'expense', '2026-12-02', 'transport', 'Taxi', 12500, 'XOF'), _Tx(None, 1, 'income', '2026-12-02', 'other', 'Avance', 50000, 'EUR'), _Tx(None, 1, 'expense', '2026-12-03', 'other', 'Autre', 1000, 'EUR')]
nt_ = [_Nt(None, 1, '2026-12-02', 'Rencontre à la mine'), _Nt(None, 1, '2026-12-03', 'Demain')]
from datetime import datetime as _dtt
tk_ = [(_dtt(2026, 12, 2, 9, tzinfo=timezone.utc), 13.27, -2.08), (_dtt(2026, 12, 2, 10, tzinfo=timezone.utc), 13.36, -2.08)]
rp_ = _drp.report('2026-12-02', dm_, tx_, nt_, {7: 'Amadou', 8: 'Fatima'}, tk_, {'d5'})
ok((rp_.photos, rp_.kept, rp_.rejected, rp_.videos, rp_.sounds, rp_.video_seconds, rp_.transcribed) == (3, 2, 1, 1, 1, 125.0, 1) and [m.uuid for m in rp_.best] == ['d1', 'd3'], 'day report: photos taken, kept, rejected, the best first')
ok(rp_.people == ['Amadou', 'Fatima'] and rp_.places == ['Kalsaka, Burkina Faso'] and rp_.spent == {'EUR': 4200, 'XOF': 12500} and rp_.notes == ['Rencontre à la mine'] and 9.5 < rp_.km < 10.5, f'day report: people, places, spending, notes, kilometres ({rp_.km:.1f})')
ok(_drp.report('2026-12-10', dm_, tx_, nt_, {}).empty, 'day report: an empty day says nothing')
# standing still, the GPS wanders a few metres: that is not a journey
import random as _rnd
_rj = _rnd.Random(4)
jt_ = [(_dtt(2026, 12, 2, 8, i // 60, i % 60, tzinfo=timezone.utc), 13.27 + _rj.uniform(-0.0002, 0.0002), -2.08 + _rj.uniform(-0.0002, 0.0002)) for i in range(600)]
ok(_drp.report('2026-12-02', [], [], [], {}, jt_).km < 0.1, 'day report: a GPS wandering around a place standing still adds no kilometres')
wk_ = [(_dtt(2026, 12, 2, 9, 0, i, tzinfo=timezone.utc), 13.27 + i * 0.00002, -2.08) for i in range(60)]
ok(0.12 < _drp.report('2026-12-02', [], [], [], {}, wk_).km < 0.14, 'day report: a slow walk, a couple of metres at a time, still counts')
from carnet import geo as _carnet_geo
# the day of a track point is that of the place, not the computer's
_gt = _carnet_geo.Track('t', [(_dtt(2026, 7, 2, 12, tzinfo=timezone.utc), 40.7, -74.0), (_dtt(2026, 7, 1, 23, tzinfo=timezone.utc), 40.7, -74.0)])
if _sun.time_zone(40.7, -74.0) is not None:
    ok(_carnet_geo.track_offset_minutes([_gt]) == -240 and _carnet_geo.track_offset_minutes([]) is None, 'locating media: the camera time zone proposed is that of the track, summer time included')
_vn = _carnet_geo.Track('v', [(_dtt(2026, 12, 21, 23, 30, tzinfo=timezone.utc), 48.114, -1.681)])
if _sun.time_zone(48.114, -1.681, 'FR') is not None:
    ok(str(_sun.time_zone(48.114, -1.681, 'FR')) == 'Europe/Paris' and _carnet_geo.track_offset_minutes([_vn], lambda la, lo: 'FR') == 60, 'locating media: near Rennes, with its country, the camera is at UTC+1 in winter (not Jersey)')
    ok(_carnet_geo.local_day(_vn.points[0][0], 48.114, -1.681, {}, lambda la, lo: 'FR') == '2026-12-22', 'track days: half past midnight in Rennes is the next day')
ok(_carnet_geo.country_near(48.11, -1.68, [(48.86, 2.35, 'FR'), (13.51, 2.11, 'NE')]) == 'FR' and _carnet_geo.country_near(13.5, 2.1, [(48.86, 2.35, 'FR')]) == '', 'time zones: the country of a known place nearby, none too far')
if _sun.time_zone(40.7, -74.0) is not None:
    ny_ = [(_dtt(2026, 12, 3, 3, tzinfo=timezone.utc), 40.70, -74.0), (_dtt(2026, 12, 3, 3, 30, tzinfo=timezone.utc), 40.75, -74.0)]
    ok(_drp.report('2026-12-02', [], [], [], {}, ny_).km > 5 and _drp.report('2026-12-03', [], [], [], {}, ny_).km == 0, 'day report: a walk at 10 pm in New York is on that day, wherever the computer is')
# the photos a day is shown by: the best rated, one per burst, sharp, the latest first, half an hour apart
def _pk(u, t, r=0, label='', cam='Z9'):
    m = _Media(None, 1, 'photo', u + '.NEF', u, 1, u, uuid=u, captured_at='2026-12-02T' + t, rating=r, label=label)
    m.camera = cam
    return m
pk_ = [_pk('a', '08:00:00', 5), _pk('b', '08:00:00.5', 5), _pk('c', '08:00:01', 4),
       _pk('d', '17:00:00', 5), _pk('d2', '17:10:00', 5, cam='Z6'),
       _pk('e', '09:00:00', 4), _pk('f', '10:00:00', 4), _pk('g', '16:50:00', 4), _pk('h', '12:00:00', 4),
       _pk('i', '13:00:00', 2), _pk('j', '14:00:00', 0, 'red'), _pk('k', '15:00:00', 0), _pk('x', '18:00:00', -1)]
ok([m.uuid for m in _drp.pick(pk_, 5, {'a': 0.6, 'b': 1.4})] == ['d2', 'b', 'h', 'f', 'e'], 'day report: the best rated, one per burst, the sharp one, the latest first, half an hour apart')
ok([m.uuid for m in _drp.pick(pk_, 20)] == ['d2', 'a', 'h', 'f', 'e', 'i', 'j', 'd', 'g'], 'day report: a colour label counts, the unrated and rejected never; a short day filled by the best left')
ok([m.uuid for m in _drp.pick([_pk('k', '15:00:00'), _pk('l', '16:00:00'), _pk('m', '17:00:00', -1)], 5, {'k': 0.5})] == ['l', 'k'], 'day report: nothing rated, the sharp ones first')
tx2_ = tx_ + [_Tx(None, 1, 'expense', '2026-12-02', 'food', 'Thé', 1000, 'XOF'), _Tx(None, 1, 'expense', '2026-12-02', 'fixer', 'Fixeur', 20000, 'XOF')]
ok(_drp.report('2026-12-02', dm_, tx2_, nt_, {}).by_category == [('fixer', 20000), ('transport', 12500), ('food', 1000)], 'day report: spending by category, in the currency most spent')
# a Place named once from the GPS is never named again by itself
pndb_ = Database(tmp / 'pn' / 'carnet.db')
pndb_.mark_places_named(['m1', 'm2'])
pndb_.forget_place_named(['m2'])
ok(pndb_.places_named() == {'m1'}, 'places: named once, again only after a new position')
# suggested captions: the facts given, the answer cleaned
from carnet import caption_suggest as _cap
f_cap = _cap.Facts('photo', '2 December 2026', 'Kalsaka, Burkina Faso', [('Amadou Issa', 'orpailleur')], 'Sahel', ['or', 'mine'], 'Portrait', ['Mine de Tchibarakaten'], '', '')
p_cap = _cap.prompt(f_cap, 'fr', True)
ok('in French' in p_cap and 'Person seen in the picture: Amadou Issa (orpailleur)' in p_cap and 'never invent' in p_cap and 'Look at the picture' in p_cap and 'cannot see' in _cap.prompt(f_cap, 'en', False), 'captions: the facts and the rules given to the model')
import dataclasses as _capdc
p_capless = _cap.prompt(_capdc.replace(f_cap, added=frozenset({'place', 'date'})), 'fr', True); p_capday = _cap.prompt(_capdc.replace(f_cap, added=frozenset({'date'})), 'fr', True)
ok(not any(w in p_capless for w in ('Kalsaka', '2026', 'Tchibarakaten', 'where', 'when')) and 'Never write the place, the town, the country or the date' in p_capless and 'who, what, where. Never write the date' in p_capday and 'Kalsaka' in p_capday, 'captions: the place and the date the template adds are not asked for')
ok('who, what, where, when. Use only' in p_cap and 'Never write' not in p_cap, 'captions: said by the caption itself when nothing adds them')
from carnet.delivery import added_by_template as _capadd
_capdb = Database(Path(tempfile.mkdtemp()) / 'carnet.db')
def _capwith(template, place='Agadez, Niger', at='2026-12-03T10:00:00'):
    if template is not None: _capdb.set_setting('caption_template', template)
    return sorted(_capadd(_capdb, Media(None, 1, 'photo', 'a', 'a', 5, 'a', captured_at=at, place=place)))
ok([_capwith(None), _capwith('{CITY} — {date}: {caption}', place=''), _capwith('{PLACE}: {caption}'), _capwith('{caption}'), _capwith('{caption} {country} {date}', at='')] == [['date', 'place'], ['date'], ['place'], [], []], 'captions: what the template adds, when it is known')
ok(_cap.clean('Caption: « Un orpailleur remonte du puits à Kalsaka. »') == 'Un orpailleur remonte du puits à Kalsaka.' and _cap.clean('llama_model_loader: x\n> prompt\nAmadou Issa travaille.\n') == 'Amadou Issa travaille.', 'captions: the caption alone, from the answer')
# Gemma: a server that sees, kept for the next photo
from carnet import gemma as _cw
fk_cw = tmp / 'fake-eyes'; cw_dir = tmp / 'eyes'; cw_dir.mkdir(); [(cw_dir / m.name).write_bytes(b'GGUF') for m in _cw.PARTS]; (cw_dir / 'p.jpg').write_bytes(b'JPEG')
fk_cw.write_text('''#!/usr/bin/env python3
import base64, json, os, sys, time, socketserver
from http.server import BaseHTTPRequestHandler
open(os.path.dirname(__file__) + '/eyes/starts', 'a').write('x')
class H(BaseHTTPRequestHandler):
    def address_string(self): return 'local'
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(200); self.send_header('Content-Length', '0'); self.end_headers()
    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers['Content-Length']))); parts = asked['messages'][0]['content']; assert asked['chat_template_kwargs'] == {'enable_thinking': False}
        said = parts[-1]['text']; saw = len(parts) == 2 and base64.b64decode(parts[0]['image_url']['url'].partition(',')[2]) == b'JPEG' and '--mmproj' in sys.argv
        if 'SLOW' in said: time.sleep(60)
        if 'WAIT' in said: time.sleep(1.5)
        self.send_response(200); self.end_headers()
        for piece in ('**Caption**: ', 'Seen ' if saw else 'Unseen ', 'here.'):
            self.wfile.write(b'data: ' + json.dumps({'choices': [{'delta': {'content': piece}, 'finish_reason': None}]}).encode() + b'\\n\\n')
        if 'CUT' not in said: self.wfile.write(b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\\n\\ndata: [DONE]\\n\\n')
class S(socketserver.UnixStreamServer):
    def get_request(self):
        request, _ = super().get_request(); return request, ('local', 0)
S(sys.argv[sys.argv.index('--host') + 1], H).serve_forever()
'''); fk_cw.chmod(0o755)
os.environ['CARNET_LLAMA_SERVER'] = str(fk_cw); cw_real = _cw._asked; _cw._asked = _cw.Keeper(1.5); cw_m = cw_dir / _cw.MODEL.name
try:
    cw_told = []; cw_one = _cap.suggest(f_cap, cw_m, 'fr', cw_dir / 'p.jpg', None, cw_told.append); cw_two = _cap.suggest(f_cap, cw_m, 'fr')
    ok(cw_one.endswith('Seen here.') and 'Unseen' in cw_two and cw_told[-1] == cw_one and len(cw_told) == 3, f'captions: Gemma sees the photo, its words shown as they come ({cw_one}, {cw_told})')
    ok((cw_dir / 'starts').read_text() == 'x', 'captions: the model is loaded once for several photos')
    try: _cw.ask(cw_m, 'CUT'); ok(False, 'captions: cut')
    except _cw.TranscriptionError: ok(True, 'captions: one cut half-way is an error')
    cw_stop = threading.Event(); threading.Timer(0.5, cw_stop.set).start(); cw_at = time.monotonic()
    try: _cw.ask(cw_m, 'SLOW', None, cw_stop); ok(False, 'captions: stopped')
    except _cw.Cancelled: ok(time.monotonic() - cw_at < 10, 'captions: stopped at once')
    ok('Unseen' in _cap.suggest(f_cap, cw_m, 'fr') and (cw_dir / 'starts').read_text() == 'xx', 'captions: and started again for the next one')
    cw_server = _cw._asked._server; time.sleep(3)
    ok(cw_server.process.poll() is not None and _cw._asked._server is None and 'Unseen' in _cap.suggest(f_cap, cw_m, 'fr'), 'captions: the model is let go after a while, and comes back')
    from carnet.transcription import in_background as cw_bg
    cw_slow = threading.Event(); cw_out = []; cw_t = threading.Thread(target=lambda: cw_out.append(_cw.ask(cw_m, 'WAIT'))); cw_t.start(); time.sleep(0.4); threading.Timer(0.3, cw_slow.set).start()
    try: _cw.ask(cw_m, 'x', None, cw_slow); ok(False, 'gemma: stopped before its turn')
    except _cw.Cancelled: cw_t.join(); ok(cw_out == ['**Caption**: Unseen here.'], f'gemma: a request stopped before its turn does not stop the one being answered ({cw_out})')
    with cw_bg(): _cw.ask(cw_m, 'x')
    ok(os.getpriority(os.PRIO_PROCESS, _cw._quiet._server.process.pid) == 19 and '-t' in _cw._quiet._server.options(), 'gemma: what nobody waits for has its own server, of the lowest priority')
finally:
    _cw.stop(); _cw._asked = cw_real; del os.environ['CARNET_LLAMA_SERVER']
ok([_cap.clean(t) for t in ('Awa raconte : « Le puits est sec. »', '“Hi,” she says.', '"A man walks."', '« Le vent se lève.')] == ['Awa raconte : « Le puits est sec. »', '“Hi,” she says.', 'A man walks.', 'Le vent se lève.'], 'captions: the marks of a quotation stay')
ok(_cap.clean('**Agadez, Niger – 16 novembre 2026** Une vue **aérienne** de la ville.') == 'Une vue aérienne de la ville.', 'captions: no title, no markdown')
# the end of the day: sorting, notes, sending
from carnet import end_of_day as _eod
from carnet.db import Media as _EM, Note as _EN
md_ = [_EM(None, 1, 'photo', 'a', 'a', 10, 'k1', captured_at='2026-12-04T10:00:00', rating=3),
       _EM(None, 1, 'photo', 'b', 'b', 10, 'k2', captured_at='2026-12-04T10:01:00', rating=-1),
       _EM(None, 1, 'photo', 'c', 'c', 10, 'k3', captured_at='2026-12-04T10:02:00', label='red'),
       _EM(None, 1, 'photo', 'd', 'd', 10, 'k4', captured_at='2026-12-04T10:03:00'),
       _EM(None, 1, 'video', 'e', 'e', 10, 'k5', captured_at='2026-12-04T10:04:00'),
       _EM(None, 1, 'photo', 'f', 'f', 10, 'k6', captured_at='2026-12-03T10:00:00')]
so_ = _eod.sorting(md_, '2026-12-04')
ok((so_.photos, so_.kept, so_.rejected, so_.chosen, so_.unrated, so_.done) == (4, 1, 1, 2, 1, True), 'end of day: photos kept (3 stars or more), rejected, chosen, without stars')
so2_ = _eod.sorting(md_, '2026-12-04', kept_from=1)
ok((so2_.kept, so2_.unrated, so2_.kept_from) == (1, 1, 1) and _eod.sorting(md_, '2026-12-04', kept_from=4).kept == 0, 'end of day: kept follows the stars of the deliveries')
ok(not _eod.sorting(md_[3:], '2026-12-04').done and _eod.sorting([], '2026-12-04').done, 'end of day: no selection yet; nothing to sort is done')
md_[0].latitude, md_[0].longitude = 13.5, 2.1
ok(_eod.unplaced(md_, '2026-12-04') == 3 and _eod.unplaced(md_, '2026-12-05') == 0, 'end of day: the photos of the day without a position (videos and other days left out)')
ok(_eod.written([_EN(None, 1, '2026-12-04', 'Voice memos', 'x'), _EN(None, 1, '2026-12-04', '', ''), _EN(None, 1, '2026-12-03', 'x', 'y')], '2026-12-04') == 1, 'end of day: the notes of the day, empty ones left out')
now_ = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)
ok(_eod.sending_time(1000, 100) == 10 and _eod.sending_time(1000, 0) is None, 'end of day: the time to send at the speed measured')
ck_ = _eod.Checked(today=3, alone=0, sorting=_eod.Sorting(4, 1, 0, chosen=1), points=0, unplaced=0, sending=_eod.SENT, written=0)
ok(_eod.left(ck_) == ['track', 'note'], 'end of day: no track today (no photo left without a position) and nothing written: two things left')
ck_.points, ck_.written, ck_.alone, ck_.sending = 120, 1, 2, _eod.LEFT
ok(_eod.left(ck_) == ['copies', 'send'], 'end of day: a track and a note done; copies and sending left')
ck_.sending, ck_.alone, ck_.today = _eod.RUNNING, 0, 0
ck_.sorting = _eod.Sorting(2, 0, 1)
ok(_eod.left(ck_) == ['sort'] and _eod.left(_eod.Checked(tracks=False, written=1)) == [], 'end of day: a sending under way is not left to do; no map, no track row')
eodb_ = Database(tmp / 'eod' / 'carnet.db')
_eod.remember(eodb_, 'P', _eod.Evening('2026-12-04', ['sort', 'note']))
ok(_eod.recall(eodb_, 'P', '2026-12-04').todo == ['sort', 'note'] and _eod.recall(eodb_, 'P', '2026-12-05') is None and _eod.recall(eodb_, 'Q', '2026-12-04') is None, 'end of day: the evening remembered for its day only')
_eod.set_no_note(eodb_, 'P', '2026-12-04')
ok(_eod.no_note(eodb_, 'P', '2026-12-04') and not _eod.no_note(eodb_, 'P', '2026-12-05') and not _eod.no_note(eodb_, 'Q', '2026-12-04'), 'end of day: a day closed without a note, that day and that project only')
ok(_eod.left(_eod.Checked(points=1, unwritten=True)) == [] and _eod.left(_eod.Checked(points=1)) == ['note'], 'end of day: no note chosen, nothing left to write')
_eod.set_no_track(eodb_, 'P', '2026-12-04')
ok(_eod.no_track(eodb_, 'P', '2026-12-04') and not _eod.no_track(eodb_, 'P', '2026-12-05') and not _eod.no_track(eodb_, 'Q', '2026-12-04'), 'end of day: a day closed without a GPS track, that day and that project only')
ok(_eod.left(_eod.Checked(written=1, untracked=True)) == [] and _eod.left(_eod.Checked(written=1)) == ['track'], 'end of day: no track chosen, no track left to import')
# what is left to send tonight: the media; the project's file only when it
# will not go by itself
ws_ = Summary(3, 30, 1, 10, waiting={'project': ('T', 5), 'k1': ('s', 15)})
ok(_eod.to_send(ws_) == (1, 15) and _eod.to_send(ws_, 'why') == (2, 20), "end of day: the project's file is not counted with the media, unless it will not go by itself")
from carnet import end_of_day_window as _eow0
_wdb = Database(tmp / 'eodsend' / 'carnet.db'); _wapp = _App(); _wapp.db = _wdb
_wsvc = CloudService(_wapp); _wapp.cloud = _wsvc
cl.save_destinations(_wdb, [cl.Destination('w1', 'NAS', 'sftp://nas/x', False)])
_wp = _wdb.save_project(Project(None, 'Evening'))
_wset = lambda **k: _wdb.set_setting(f'cloud:{_wp.uuid}', json.dumps({'destination': 'w1', **k}))
_wstate = lambda **k: _wdb.set_setting(f'cloud_state:{_wp.uuid}', json.dumps({'destination': 'w1', 'sent': {}, 'project_size': 7, **k}))
_wwin = type('_W', (), {'db': _wdb, 'project': _wp, 'get_application': lambda s: _wapp})()
_wcheck = lambda: (lambda f: (f.sending, f.todo_files, f.project_waits, f.project_stuck))(_eow0.check(_wwin, '2026-12-04'))
_wset(); _wstate()
ok(_wcheck() == (_eod.SENT, 0, True, ''), "end of day: the project's file changed since the last sending is nothing to do")
_wstate(error='No route to host')
ok(_wcheck() == (_eod.LEFT, 1, True, 'No route to host'), "end of day: a project's file that could not be sent is left to do, and why")
_wstate(failed={'project': 'refused'})
ok(_wcheck()[0::3] == (_eod.LEFT, 'refused'), "end of day: a project's file the server refused is left to do")
_wstate(verify_error='unreachable')
ok(_wcheck()[0::3] == (_eod.LEFT, 'unreachable'), 'end of day: a daily check that fails holds the sending: left to do')
_wset(auto=False); _wstate()
ok(_wcheck()[:3] == (_eod.LEFT, 1, True) and _wcheck()[3], "end of day: without automatic sending, the project's file is left to do")
_wstate(sent={'project': _wdb.get_project(_wp.id).updated_at}, error='old')
ok(_wcheck() == (_eod.SENT, 0, False, ''), "end of day: the project's file on the server, nothing left")
_wdb.close()
eodb_.set_setting(_eod.speed_key('srv'), '250000')
ok(_eod.kept_from(eodb_, 'P') == 3, 'end of day: kept from 3 stars unless changed')
eodb_.set_setting('deliver_stars:P', '4')
ok(_eod.kept_from(eodb_, 'P') == 4 and _eod.kept_from(eodb_, 'Q') == 3, 'end of day: kept from the stars of Delivery settings, per project')
eodb_.set_setting('deliver_stars:P', 'x')
ok(_eod.kept_from(eodb_, 'P') == 3, 'end of day: a setting unreadable, 3 stars')
ok(_eod.measured_speed(eodb_, 'srv') == 250000 and _eod.measured_speed(eodb_, 'other') == 0, 'end of day: the speed measured towards a server')
from carnet import weather as _wx
at_wx, _days_wx = _wx.from_json('{"at": "2026-12-03T10:00:00", "days": {}}')
ok(at_wx is not None and at_wx.tzinfo is not None and not _wx.fresh(at_wx, datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)), 'weather: a cache dated without a time zone is read as UTC')
# the interpreter: the request, the answer cleaned, the note, the server
from carnet import interpreter as _ip
from datetime import datetime as _ipdt
t1_ = _ip.Turn(_ip.ME, 'Combien coûte le mil ?', 'fr', 'How much is millet?', 'en', _ipdt(2026, 12, 4, 10, 5))
t2_ = _ip.Turn(_ip.THEM, 'A third more than last year.', 'en', 'Un tiers de plus que l’an dernier.', 'fr', _ipdt(2026, 12, 4, 10, 6))
pr_ = _ip.prompt('And   the rice?', 'en', 'fr')
ok('English sentence below into French' in pr_ and 'English sentence: And the rice?' in pr_ and 'number, quantity, fraction' in pr_ and 'turn>' not in pr_, 'interpreter: the sentence and the languages asked, nothing else')
ok(_ip.clean('Translation: « Et le riz ? »') == 'Et le riz ?' and _ip.clean('\n Et le riz ?\n') == 'Et le riz ?' and _ip.clean('') == '', 'interpreter: the translation alone')
ok(_ip.first_name(' Mohamed  Ag Alhassane') == 'Mohamed' and _ip.first_name('') == '', 'interpreter: a person called by their first name')
en_ = _ip.entry([t1_, t2_], {_ip.ME: 'Awa', _ip.THEM: 'Amadou'})
ok(en_.startswith('**10:05** · conversation through the interpreter (French – English)') and '**Awa**: Combien coûte le mil ?\n> How much is millet?' in en_ and '\n> A third more' in en_ and '**Amadou**: ' in en_ and _ip.entry([]) == '', "interpreter: the conversation for the day's note")
ok(_ip.heard([(0, 900, ' Et le  riz'), (900, 1500, ' ?'), (1500, 1600, '  ')]) == 'Et le riz ?', 'interpreter: what whisper heard, in one line')
# a conversation listened to: where a sentence ends, whose language it is
from carnet import listener as _ls, listener_run as _lsr
ok([_lsr.sentence(v, n) for v, n in (([], 900), ([(200, 1500)], 1900), ([(200, 1500)], 2400), ([(200, 1500), (1900, 3000)], 3100), ([(200, 1500), (2300, 3000)], 3100))] == [None, None, (200, 1500), None, (200, 1500)] and _lsr.sentence([(200, 1500)], 1600, True) == (200, 1500), 'conversation: a sentence ends after a second of silence, or with the conversation')
ok(_lsr.sentence([(0, 8000), (8600, 15_000), (15_200, 20_500)], 20_600) == (0, 8000) and _lsr.sentence([(100, 20_500)], 20_600) == (100, 20_600), 'conversation: a sentence without end is cut, where the blank is the widest')
ok([_lsr.chosen(g, 'fr', 'he', l) for g, l in (([('ru', .6), ('iw', .3), ('fr', .01)], 'he'), ([('fr', .9)], 'fr'), ([('fr', .4), ('iw', .3)], 'fr'), ([], 'he'), ([], ''))] == ['he', 'fr', 'he', 'fr', 'fr'], 'conversation: one of the two languages; not clear, the one who did not speak last')
import io as _lsio, wave as _lsw
with _lsw.open(_lsio.BytesIO(_ls.wav(b'\x01\x00' * 160))) as _lsh:
    ok((_lsh.getframerate(), _lsh.getnchannels(), _lsh.getnframes()) == (16000, 1, 160), 'conversation: a sentence as a sound file, to hear it again')
_lsp = subprocess.run([sys.executable, '-I', str(_ls.SCRIPT), '/dev/stdin'], input=json.dumps({'library': '/nowhere'}), capture_output=True, text=True)
ok(_lsp.returncode == 1 and 'libtranscribe.so' in json.loads(_lsp.stdout)['error'] and not _lsp.stderr, 'conversation: what fails is told on one line')
try:
    _ls.Listener(tmp / 'no-models', 'fr', 'en', print, print); ok(False, 'conversation: no model')
except _ls.TranscriptionError:
    ok(True, 'conversation: without its models, the microphone is not opened')
fake_srv = tmp / 'fake-llama-server'
fake_srv.write_text("""#!/usr/bin/env python3
import json, os, sys, socketserver
from http.server import BaseHTTPRequestHandler
path = sys.argv[sys.argv.index('--host') + 1]
class H(BaseHTTPRequestHandler):
    def address_string(self): return 'local'
    def log_message(self, *a): pass
    def _send(self, data):
        body = json.dumps(data).encode(); self.send_response(200)
        self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self): self._send({'status': 'ok'})
    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert asked['id_slot'] == 1; asked_ = asked['messages'][0]['content'][0]['text']
        self.send_response(200); self.end_headers()
        for piece in ('Translation: ', '« Et le', ' riz ? »'):
            self.wfile.write(b'data: ' + json.dumps({'choices': [{'delta': {'content': piece}}]}).encode() + b'\\n\\n')
        if 'cut' not in asked_: self.wfile.write(b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\\n\\n')
class S(socketserver.UnixStreamServer):
    def get_request(self):
        request, _ = super().get_request(); return request, ('local', 0)
S(path, H).serve_forever()
""")
fake_srv.chmod(0o755)
os.environ['CARNET_LLAMA_SERVER'] = str(fake_srv)
try:
    sv_ = _ip.Server(Path('/m.gguf'))
    try:
        sv_.wait()
        sv_.prepare('en', 'fr', _ip.THEM); shown_ = []
        ok(sv_.translate('And the rice?', 'en', 'fr', _ip.THEM, shown_.append) == 'Et le riz ?', "interpreter: translated by llama.cpp's server on a socket")
        ok(shown_ == ['Et le', 'Et le riz ?'], 'interpreter: the translation shown as it is written')
        try:
            sv_.translate('cut', 'en', 'fr', _ip.THEM); ok(False, 'interpreter: cut')
        except _ip.InterpreterError:
            ok(True, 'interpreter: a translation cut half-way is an error, not a translation')
    finally:
        folder_ = sv_.folder; sv_.stop()
    ok(not os.path.exists(folder_), 'interpreter: the server stopped, its socket removed')
finally:
    del os.environ['CARNET_LLAMA_SERVER']
# faces: found, learnt, suggested, shared
import numpy as _np
from carnet import faces as _fc
from carnet.db import MediaFaces as _MF, faces_uuid as _fuuid
_rng = _np.random.default_rng(7)
def _vec(base=None, noise=0.0):
    v = _rng.normal(size=128) if base is None else base + _rng.normal(size=128) * noise
    return v / _np.linalg.norm(v)
amadou_, fatima_, other_ = _vec(), _vec(), _vec()
f1_ = _fc.Face((0.1, 0.2, 0.05, 0.08), 120, _fc.encode_vector(amadou_))
ok(_fc.similarity(f1_.vector(), amadou_) > 0.999 and len(f1_.vec) == 344, 'faces: a signature kept in 344 characters (half floats)')
back_ = _fc.parse(_fc.dump([f1_, _fc.Face((0.5, 0.5, 0.01, 0.01), 12)]))
ok(len(back_) == 2 and back_[0].recognisable and not back_[1].recognisable and back_[1].px == 12, 'faces: written and read again; too small to recognise')
ok(_fc.parse('[{"box": [0, 0, 1]}, {"box": [0.1, 0.1, 0.2, 0.2], "vec": "nope", "person": "x", "how": "weird"}, 3]') == [_fc.Face((0.1, 0.1, 0.2, 0.2), 0, '', 'x', '')], 'faces: what is not well formed is left out')
lone_ = [_fc.Face((0.1, 0.2, 0.05, 0.08), 120, _fc.encode_vector(amadou_))]
ok(_fc.learn(lone_, ['amadou']) and lone_[0].person == 'amadou' and lone_[0].how == _fc.LEARNT, 'faces: one face, one person named: it is them')
two_ = [_fc.Face((0, 0, .1, .1), 90, _fc.encode_vector(amadou_)), _fc.Face((.5, 0, .1, .1), 90, _fc.encode_vector(fatima_))]
ok(not _fc.learn(two_, ['amadou']) and not _fc.learn(list(lone_[:0]) + [_fc.Face((0, 0, .1, .1), 90, _fc.encode_vector(fatima_), rejected=['fatima'])], ['fatima']), 'faces: two faces, or a person said not to be them: nothing learnt')
ok(_fc.forget_untagged(lone_, []) and not lone_[0].person, 'faces: someone no longer named: their learnt face is forgotten')
known_ = {'amadou': [amadou_], 'fatima': [fatima_]}
shot_ = [_fc.Face((0, 0, .1, .1), 90, _fc.encode_vector(_vec(amadou_, 0.04))), _fc.Face((.4, 0, .1, .1), 90, _fc.encode_vector(_vec(other_, 0.0))), _fc.Face((.8, 0, .1, .1), 90, _fc.encode_vector(_vec(fatima_, 0.04)), rejected=['fatima'])]
sug_ = _fc.suggestions(shot_, known_)
ok(set(sug_) == {0} and sug_[0][0] == 'amadou', f'faces: Amadou suggested; a stranger and a "not them" are not ({sug_})')
pair_ = [_fc.Face((0, 0, .1, .1), 90, _fc.encode_vector(_vec(amadou_, 0.04))), _fc.Face((.4, 0, .1, .1), 90, _fc.encode_vector(_vec(amadou_, 0.05)))]
ok(len(_fc.suggestions(pair_, known_)) == 1, 'faces: one person suggested on one face of a photo only')
fdb = Database(tmp / 'faces_a' / 'carnet.db'); gdb = Database(tmp / 'faces_b' / 'carnet.db')
fp_ = fdb.save_project(Project(None, 'Visages'))
fdb.save_media([_Media(None, fp_.id, 'photo', 'v.jpg', 'v.jpg', 1, 'v', uuid='media-1')])
rec_ = fdb.save_faces(_MF(None, fp_.id, 'media-1', _fc.dump(shot_), _fc.MODEL_ID), touch=False, stamp=True)
ok(rec_.uuid == _fuuid('media-1') and fdb.faces_of('media-1').faces == _fc.dump(shot_), 'faces: one record a photo, its uuid from the media')
again_ = fdb.save_faces(_MF(None, fp_.id, 'media-1', '[]', _fc.MODEL_ID))
ok(again_.id == rec_.id and len(fdb.all_faces(fp_.id)) == 1 and len(fdb.all_faces()) == 1, 'faces: looked at again, the same record')
fdb.save_faces(_MF(None, fp_.id, 'media-1', _fc.dump(shot_), _fc.MODEL_ID))
fsh_ = Path(tempfile.mkdtemp())
sync.synchronize(fdb, fsh_); sync.synchronize(gdb, fsh_)
got_ = gdb.faces_of('media-1')
ok(got_ is not None and _fc.parse(got_.faces)[2].rejected == ['fatima'], 'faces: synchronised, "not them" included')
fz_ = Path(tempfile.mkdtemp()) / 'f.zip'; backup.export_backup(fdb, fz_)
hdb = Database(tmp / 'faces_c' / 'carnet.db'); backup.import_backup(hdb, fz_)
ok(hdb.faces_of('media-1') is not None and len(_fc.parse(hdb.faces_of('media-1').faces)) == 3, 'faces: in backups')
# faces of a removed photo never come back, nor recognise anyone
fgo_ = gdb.media_by_uuid('media-1')
fdb.forget_media([fdb.media_by_uuid('media-1').id])
sync.synchronize(fdb, fsh_)
ok(fgo_ is not None and fdb.faces_of('media-1') is None, 'faces: removed with their photo, the other computer not yet told')
sync.synchronize(gdb, fsh_); sync.synchronize(fdb, fsh_); sync.synchronize(gdb, fsh_)
ok(fdb.faces_of('media-1') is None and gdb.faces_of('media-1') is None and gdb.media_by_uuid('media-1') is None and not any(f.media_uuid == 'media-1' for f in fdb.all_faces() + gdb.all_faces()), 'faces: a removed photo\'s faces gone on every computer, never back')
# an old backup restored never wins over what was changed since elsewhere
import time as _time_b
bka = Database(tmp / 'bk_a' / 'carnet.db'); bkb = Database(tmp / 'bk_b' / 'carnet.db')
bkp_ = bka.save_project(Project(None, 'Lundi'))
bkx_ = bka.save_transaction(Transaction(None, bkp_.id, dbm.EXPENSE, '2026-12-01', 'food', 'Riz', 1200, 'XOF'))
bkv_ = bka.save_agenda_item(AgendaItem(None, bkp_.id, dbm.EVENT, 'Interview', '2026-12-02'))
bkpid_ = bka.upsert_person('a' * 32, 'Amadou', phone='+227 1')
bka.save_project(bka.get_project(bkp_.id), person_links=[(bkpid_, '')])
bksh_ = Path(tempfile.mkdtemp()); sync.synchronize(bka, bksh_); sync.synchronize(bkb, bksh_)
bkz_ = Path(tempfile.mkdtemp()) / 'monday.zip'; backup.export_backup(bka, bkz_)
_time_b.sleep(0.01)
bbp_ = bkb.find_project_by_uuid(bkp_.uuid)
tx_ = next(t for t in bkb.transactions(bbp_.id)); tx_.amount = 1500; bkb.save_transaction(tx_)
ag_ = next(a for a in bkb.agenda(bbp_.id)); ag_.title = 'Interview with the mayor'; bkb.save_agenda_item(ag_)
bkb.upsert_person('a' * 32, 'Amadou', phone='+227 2')
bbp_.title = 'Mardi'; bkb.save_project(bbp_)
sync.synchronize(bkb, bksh_)
bkc = Database(tmp / 'bk_c' / 'carnet.db'); backup.import_backup(bkc, bkz_)
cp_ = bkc.find_project_by_uuid(bkp_.uuid)
ok(cp_.updated_at < bkb.find_project_by_uuid(bkp_.uuid).updated_at and next(t for t in bkc.transactions(cp_.id)).updated_at == bkx_.updated_at, 'backups: what is restored keeps its own time')
sync.synchronize(bkc, bksh_); sync.synchronize(bkb, bksh_)
got_c = (bkc.find_project_by_uuid(bkp_.uuid).title, [t.amount for t in bkc.transactions(cp_.id)], [a.title for a in bkc.agenda(cp_.id)], bkc.conn.execute('SELECT phone FROM people').fetchone()[0])
got_b = (bkb.find_project_by_uuid(bkp_.uuid).title, [t.amount for t in bkb.transactions(bbp_.id)], [a.title for a in bkb.agenda(bbp_.id)], bkb.conn.execute('SELECT phone FROM people').fetchone()[0])
want_ = ('Mardi', [1500], ['Interview with the mayor'], '+227 2')
ok(got_c == want_ and got_b == want_, f'backups: Monday\'s backup restored, Tuesday\'s changes made elsewhere still win ({got_c}, {got_b})')
bkd = Database(tmp / 'bk_d' / 'carnet.db')
_saved_ag = bkd.save_agenda_item
def _broken(*a, **k): raise OSError('disk full')
bkd.save_agenda_item = _broken
try:
    backup.import_backup(bkd, bkz_); ok(False, 'backups: a failure half way is a BackupError')
except backup.BackupError:
    ok(True, 'backups: a failure half way is a BackupError')
bkd.save_agenda_item = _saved_ag
backup.import_backup(bkd, bkz_)
dp2_ = bkd.find_project_by_uuid(bkp_.uuid)
ok([a.title for a in bkd.agenda(dp2_.id)] == ['Interview'] and dp2_.updated_at > '2000', 'backups: a restoring stopped half way is done again in full')
# forged or mad times from another computer: never applied
tza = Database(tmp / 'stamp_a' / 'carnet.db'); tzb = Database(tmp / 'stamp_b' / 'carnet.db')
tzp_ = tza.save_project(Project(None, 'Horloge'))
tzx_ = tza.save_transaction(Transaction(None, tzp_.id, dbm.EXPENSE, '2026-12-01', 'food', 'Riz', 1200, 'XOF'))
tzsh_ = Path(tempfile.mkdtemp()); sync.synchronize(tza, tzsh_); sync.synchronize(tzb, tzsh_)
tzdev_ = next(d for d in (tzsh_ / sync.DEVICES).iterdir() if (d / sync.STATE).is_file() and json.loads((d / sync.STATE).read_text())['device']['id'] == sync.device_id(tza))
tzst_ = json.loads((tzdev_ / sync.STATE).read_text())
tzst_['written_at'] = '2026-12-05T11:00:00.000Z'
tzst_['records']['transaction'][0].update(updated_at='zzz', amount=99)
tzst_['deletions'].append({'uuid': tzp_.uuid, 'kind': 'project', 'project': tzp_.uuid, 'deleted_at': 'zzz'})
(tzdev_ / sync.STATE).write_text(json.dumps(tzst_))
tzr_ = sync.synchronize(tzb, tzsh_)
tzbp_ = tzb.find_project_by_uuid(tzp_.uuid)
ok(tzbp_ is not None and [t.amount for t in tzb.transactions(tzbp_.id)] == [1200] and sum("'zzz'" in e for e in tzr_.errors) == 2, f'sync: a forged time neither deletes a project nor wins a merge, and is said ({tzr_.errors})')
far_ = '2099-01-01T00:00:00.000Z'
ok(not sync._newer({'updated_at': far_}, {'updated_at': '2026-12-05T10:00:00.000Z'}) and not dbm.valid_stamp(far_), 'sync: a time years ahead never wins')
# a backup: its places kept, its forged records left out and said
plz_ = Path(tempfile.mkdtemp()) / 'places.zip'
pdb_ = Database(tmp / 'places_a' / 'carnet.db'); pdb_.save_project(Project(None, 'Lieux'))
backup.export_backup(pdb_, plz_)
pdata_ = json.loads(zipfile.ZipFile(plz_).read('carnet.json'))
pdata_['places'] = [{'name': 'Ouagadougou', 'kind': 'city', 'parent': 'Burkina Faso', 'latitude': 12.4, 'longitude': -1.5}]
pdata_['people'] = [{'uuid': '../../x', 'name': 'Forged'}, {'uuid': 'b' * 32, 'name': 'Awa'}]
with zipfile.ZipFile(plz_, 'w') as z_:
    z_.writestr('carnet.json', json.dumps(pdata_))
with zipfile.ZipFile(plz_) as z_:
    kept_ = backup._read_data(z_, [])
ok(kept_['places'][0]['parent'] == 'Burkina Faso', 'backups: places keep their parent region (a name, not an identifier)')
pres_ = backup.import_backup(Database(tmp / 'places_b' / 'carnet.db'), plz_)
ok(pres_.left_out == ["uuid '../../x'"], f'backups: a forged record is left out and said ({pres_.left_out})')
_prow = {r['name']: dict(r) for r in Database(tmp / 'places_b' / 'carnet.db').list_places()}
ok(_prow.get('Ouagadougou') == {'name': 'Ouagadougou', 'kind': 'city', 'parent': 'Burkina Faso', 'latitude': 12.4, 'longitude': -1.5}, f'backups: places restored with their kind, region and position ({_prow})')
_pd2 = Database(tmp / 'places_d' / 'carnet.db'); _pd2.complete_place('Ouagadougou', 'capital', None, 12.37, None)
backup.import_backup(_pd2, plz_)
ok({r['name']: (r['kind'], r['latitude'], r['longitude']) for r in _pd2.list_places()}['Ouagadougou'] == ('capital', 12.37, -1.5), 'backups: a place known here keeps what it has, gets only what it lacks')
ok(backup._coordinate(170, 90) is None and backup._coordinate(170, 180) == 170.0 and backup._coordinate(True, 90) is None, 'backups: a latitude past 90° is not one')
code, out, err = run('import', str(plz_), '--db', str(tmp / 'places_c' / 'carnet.db'))
ok(code == 0 and "../../x" in err, 'backups: the command line says what was left out')
# folders and notes made by Carnet: found by their role, whatever the language
from carnet import roles as _ro
from carnet.db import Folder as _Fo, Note as _No
rodb = Database(tmp / 'roles_a' / 'carnet.db'); rodb2 = Database(tmp / 'roles_b' / 'carnet.db')
rop_ = rodb.save_project(Project(None, 'Langues'))
old_gps = rodb.save_folder(_Fo(None, rop_.id, None, 'GPS Tracks'))          # before roles
old_memo = rodb.save_note(_No(None, rop_.id, '2026-12-02', 'Voice memos', 'x'))
ok(_ro.folder_ids(rodb, rop_.id, _ro.GPS) == {old_gps.id} and _ro.is_of(old_memo, _ro.VOICE), 'roles: those made before roles found by their English name')
_fr = {'GPS Tracks': 'Traces GPS', 'Voice memos': 'Mémos vocaux', 'Receipts': 'Justificatifs'}
_ro._ = lambda text: _fr.get(text, text)                               # the interface in French
try:
    ok(_ro.folder_for(rodb, rop_, _ro.GPS) == old_gps.id and rodb.folders(rop_.id)[0].role == _ro.GPS, 'roles: in French, the English folder is still the one (and gets its role)')
    memo_ = _ro.note_of(rodb, rop_.id, '2026-12-02', _ro.VOICE); rodb.save_note(memo_)
    ok(memo_ is not None and memo_.id == old_memo.id and memo_.role == _ro.VOICE, 'roles: in French, the day\'s English note of memos is still the one')
    rid_ = _ro.folder_for(rodb, rop_, _ro.RECEIPTS)
    ok(next(f.name for f in rodb.folders(rop_.id) if f.id == rid_) == 'Justificatifs', 'roles: a new folder named in the language of the interface')
finally:
    import gettext as _gt; _ro._ = _gt.gettext
ok(_ro.folder_for(rodb, rop_, _ro.RECEIPTS) == rid_ and len([f for f in rodb.folders(rop_.id) if f.role == _ro.RECEIPTS]) == 1, 'roles: back in English, the French folder is found, never made twice')
rosh_ = Path(tempfile.mkdtemp()); sync.synchronize(rodb, rosh_); sync.synchronize(rodb2, rosh_)
rop2_ = rodb2.find_project_by_uuid(rop_.uuid)
ok({f.name: f.role for f in rodb2.folders(rop2_.id)} == {'GPS Tracks': 'gps', 'Justificatifs': 'receipts'}, 'roles: synchronised with their folders')
rz_ = Path(tempfile.mkdtemp()) / 'r.zip'; backup.export_backup(rodb, rz_)
rodb3 = Database(tmp / 'roles_c' / 'carnet.db'); backup.import_backup(rodb3, rz_)
rop3_ = rodb3.find_project_by_uuid(rop_.uuid)
ok({f.role for f in rodb3.folders(rop3_.id)} == {'gps', 'receipts'} and [n.role for n in rodb3.notes(rop3_.id)] == ['voice'], 'roles: kept in backups')
# a folder of a role moved into another is still the one; finding an
# old one changes nothing of the project
rnp_ = rodb.save_project(Project(None, 'Rangé'))
arch_ = rodb.save_folder(_Fo(None, rnp_.id, None, 'Archives'))
moved_ = rodb.save_folder(_Fo(None, rnp_.id, arch_.id, 'Traces', role=_ro.GPS))
day1_ = rodb.save_folder(_Fo(None, rnp_.id, moved_.id, 'Jour 1'))
ok(_ro.folder_for(rodb, rnp_, _ro.GPS) == moved_.id and len(rodb.folders(rnp_.id)) == 3, 'roles: a folder moved into another is found, never made again')
ok(_ro.folder_ids(rodb, rnp_.id, _ro.GPS) == {moved_.id, day1_.id}, 'roles: the folders inside it are its too')
oldr_ = rodb.save_folder(_Fo(None, rnp_.id, None, 'Receipts'))
_stamp_before = rodb.get_project(rnp_.id).updated_at; time.sleep(0.01)
ok(_ro.folder_for(rodb, rnp_, _ro.RECEIPTS) == oldr_.id and rodb.get_project(rnp_.id).updated_at == _stamp_before and next(f for f in rodb.folders(rnp_.id) if f.id == oldr_.id).updated_at > oldr_.updated_at, 'roles: an old folder gets its role without changing the project (the folder is synchronised)')
# hostile data: an identifier or a path from elsewhere never leaves its folder
from carnet import guards as _gd
from carnet.media import Placement as _Pl
ok(_gd.valid_id('0123456789abcdef0123456789abcdef') and _gd.valid_id('demo0001') and not _gd.valid_id('../..') and not _gd.valid_id('a/b') and not _gd.valid_id('') and not _gd.valid_id(None), 'guards: what an identifier is')
gr_ = Path(tempfile.mkdtemp())
bad_ = []
for rel_ in ('/tmp/x', '../x', 'a/../../x', 'a//b', '', 'a\\b', 'a\x00b', './a'):
    try:
        _gd.inside(gr_, rel_); bad_.append(rel_)
    except _gd.UnsafePath:
        pass
ok(not bad_ and _gd.inside(gr_, 'Day 1/a.NEF') == gr_ / 'Day 1' / 'a.NEF', f'guards: a relative path stays inside its folder ({bad_})')
(gr_ / 'out').symlink_to('/tmp')
try:
    _gd.inside(gr_, 'out/x'); ok(False, 'guards: a link out of the folder is refused')
except _gd.UnsafePath:
    ok(True, 'guards: a link out of the folder is refused')
pl_ = _Pl({'photo': gr_, 'video': gr_, 'audio': gr_}, [])
try:
    pl_('/tmp/x'); ok(False, 'guards: a restored media never goes out of its folder')
except _gd.UnsafePath:
    ok(True, 'guards: a restored media never goes out of its folder')
from carnet import cloud as _cl_g
from gi.repository import Gio as _Gio_g
try:
    _cl_g.remote_file(_Gio_g.File.new_for_path(str(gr_)), '../../etc/passwd'); ok(False, 'guards: a server entry stays in the project')
except _cl_g.CloudError:
    ok(True, 'guards: a server entry stays in the project')
vdb_ = Database(tmp / 'hostile_a' / 'carnet.db'); xdb_ = Database(tmp / 'hostile_b' / 'carnet.db')
xdb_.save_personal_document(_PDoc(None, 'passport', expires='2030-01-01'))
hsh_ = Path(tempfile.mkdtemp())
sync.synchronize(xdb_, hsh_)
dev_ = next(d for d in (hsh_ / sync.DEVICES).iterdir())
st_ = json.loads((dev_ / sync.STATE).read_text())
st_['written_at'] = '2026-12-05T10:00:00.000Z'
st_['personal_documents'][0].update(uuid='../..', scan='')
st_['projects'].append({**st_['projects'][0], 'uuid': '../../x'}) if st_.get('projects') else None
(dev_ / sync.STATE).write_text(json.dumps(st_))
rep_h = sync.synchronize(vdb_, hsh_)
ok(vdb_.path.is_file() and vdb_.files_dir.parent.is_dir() and vdb_.personal_documents() == [] and any('../..' in e for e in rep_h.errors), 'guards: a forged document "../.." deletes nothing, it is left out and said')
try:
    vdb_.new_stored_name('../..', 'x.txt'); ok(False, 'guards: no stored file out of files/')
except _gd.UnsafePath:
    ok(True, 'guards: no stored file out of files/')
# the one writer of the metadata: gathered, read again from the
# database when written, one file at a time, never half written
from carnet.metadata_writer import MetadataWriter
from carnet import xmp as _xw
from gi.repository import GdkPixbuf as _PbW
wdb = Database(tmp / 'writer' / 'carnet.db')
wp = wdb.save_project(Project(None, 'Writer'))
wroot = Path(tempfile.mkdtemp()); wdb.set_media_root(wp.uuid, str(wroot))
(wroot / 'DSC_0001.NEF').write_bytes(b'raw bytes')
_PbW.Pixbuf.new(_PbW.Colorspace.RGB, False, 8, 64, 48).savev(str(wroot / 'DSC_0002.JPG'), 'jpeg', [], [])
wn = _Media(None, wp.id, 'photo', 'DSC_0001.NEF', 'DSC_0001.NEF', 9, 'w1', '', '2026-12-02T10:00:00')
wj = _Media(None, wp.id, 'photo', 'DSC_0002.JPG', 'DSC_0002.JPG', (wroot / 'DSC_0002.JPG').stat().st_size, 'w2', med.checksum(wroot / 'DSC_0002.JPG'), '2026-12-02T10:00:01')
wv = _Media(None, wp.id, 'video', 'C0001.MP4', 'C0001.MP4', 9, 'w3', '', '2026-12-02T10:00:02')
wgone = _Media(None, wp.id, 'photo', 'GONE.NEF', 'GONE.NEF', 9, 'w4', '', '2026-12-02T10:00:03')
wdb.save_media([wn, wj, wv, wgone])
wn, wj, wv, wgone = (wdb.media_by_uuid(m.uuid) for m in (wn, wj, wv, wgone))
writer_ = MetadataWriter(wdb)
told_ = []
wn.caption = 'First'; wdb.save_media([wn]); writer_.request([wn.uuid])
wn.caption = 'Second'; wn.rating = 4; wdb.save_media([wn]); writer_.request([wn.uuid, wv.uuid, wgone.uuid], done=told_.append)
before_ = (wroot / 'DSC_0001.NEF').read_bytes()
writer_.flush()
_txt = _xw.sidecar_path(wroot / 'DSC_0001.NEF').read_text()
ok('Second' in _txt and 'First' not in _txt and (wroot / 'DSC_0001.NEF').read_bytes() == before_, 'metadata writer: asked twice, written once with the values of the database')
ok(len(told_) == 1 and told_[0].count == 1 and told_[0].skipped == 2 and not told_[0].errors, f'metadata writer: a video and a missing file are not written ({told_})')
ok(not [x for x in wroot.iterdir() if x.name.endswith('.part')], 'metadata writer: no temporary file left')
if _xw.gexiv2() is not None:
    wj.caption = 'Inside'; wdb.save_media([wj]); old_sum = wj.checksum
    writer_.request([wj.uuid], now=True); writer_.flush()
    wj2 = wdb.media_by_uuid(wj.uuid)
    ok(wj2.checksum == old_sum == med.checksum(wroot / 'DSC_0002.JPG') and 'Inside' in _xw.sidecar_path(wroot / 'DSC_0002.JPG').read_text() and not [x for x in wroot.iterdir() if x.name.endswith('.part')], 'metadata writer: a JPEG imported is never written into, its caption goes beside')
    wdb.forget_media([wj.id])
    told_.clear(); writer_.request([wj.uuid], now=True, done=told_.append); writer_.flush()
    ok(told_ and told_[0].count == 0 and not told_[0].errors, 'metadata writer: a media removed meanwhile is not written')
    # a position written in a JPEG is read again, whatever GExiv2 returns
    shutil.copy(wroot / 'DSC_0002.JPG', wroot / 'located.jpg')
    _where = _xw.Fields(caption='A well.', latitude=16.97, longitude=7.99)
    _xw.write_inside(wroot / 'located.jpg', _where)
    ok(_xw.holds(wroot / 'located.jpg', _where) and not _xw.holds(wroot / 'located.jpg', _xw.Fields(caption='A well.', latitude=1.0, longitude=2.0)), 'xmp: a photo with a position is known to hold what was written')
    _gps = lambda *said: _xw.position(types.SimpleNamespace(get_gps_info=lambda: said))
    ok(_gps(7.99, 16.97, 0.0) == (16.97, 7.99) and _gps(True, 7.99, 16.97, 0.0) == (16.97, 7.99) and _gps(False, 7.99, 16.97, 0.0) is None and _gps(float('nan'), float('nan'), 0.0) is None and _gps(0.0, 0.0, 0.0) is None, 'xmp: the position given by GExiv2 0.16 and by the older ones')
    # signed by the camera (C2PA): the file stays as it is, a sidecar says it
    def _c2pa_jpeg(path):
        """A JPEG with an (empty) C2PA box where a camera puts it."""
        plain = (wroot / 'DSC_0002.JPG').read_bytes()
        box = b'JP\x00\x01\x00\x00\x00\x01' + b'\x00\x00\x00\x30jumb\x00\x00\x00\x1ejumdc2pa' + bytes(28)
        segment = b'\xff\xeb' + (len(box) + 2).to_bytes(2, 'big') + box
        path.write_bytes(plain[:2] + segment + plain[2:])
    _c2pa_jpeg(wroot / 'DSC_0005.JPG')
    wsig = _Media(None, wp.id, 'photo', 'DSC_0005.JPG', 'DSC_0005.JPG', 9, 'w5', med.checksum(wroot / 'DSC_0005.JPG'), '2026-12-02T10:00:04')
    wdb.save_media([wsig]); wsig = wdb.media_by_uuid(wsig.uuid); wsig.caption = 'Beside'; wdb.save_media([wsig])
    _whole = (wroot / 'DSC_0005.JPG').read_bytes()
    told_.clear(); writer_.request([wsig.uuid], now=True, done=told_.append); writer_.flush()
    ok((wroot / 'DSC_0005.JPG').read_bytes() == _whole and 'Beside' in _xw.sidecar_path(wroot / 'DSC_0005.JPG').read_text() and told_[0].count == 1, 'signed photos: never written into, the caption goes beside')
    ok(wsig.uuid not in writer_.sweep(), 'signed photos: written once, not at every sweep')
    writer_.flush()
    _xsw = _xw.sidecar_path(wroot / 'DSC_0005.JPG'); _xsw.write_text(_xsw.read_text().replace('Beside', 'Edited elsewhere'))
    from carnet import xmp_watch as _xwa
    _said = _xwa.look([(wdb.media_by_uuid(wsig.uuid), wroot / 'DSC_0005.JPG')], {}, {str(_xsw): 1})
    ok(_said and _said[0].values.get('caption') == 'Edited elsewhere', 'signed photos: what another program writes beside is read')
# changed while its file was being written (synchronisation): written again
wn = wdb.media_by_uuid(wn.uuid); wn.caption = 'Before'; wdb.save_media([wn])
writer_.request([wn.uuid], now=True)
time.sleep(0.01); wn.caption = 'From the other computer'; wdb.save_media([wn])
writer_.flush()
ok('From the other computer' in _xw.sidecar_path(wroot / 'DSC_0001.NEF').read_text(), 'metadata writer: a media changed while being written is written again')
# a caption given on another computer reaches the files here too; a
# checksum (each computer's own file) does not make a write
sya = Database(tmp / 'syncw_a' / 'carnet.db'); syb = Database(tmp / 'syncw_b' / 'carnet.db')
syp = sya.save_project(Project(None, 'Deux postes'))
sym = _Media(None, syp.id, 'photo', 'X.NEF', 'X.NEF', 3, 'sx', '', '2026-12-02T10:00:00')
sya.save_media([sym]); sym = sya.media_by_uuid(sym.uuid)
syshare = Path(tempfile.mkdtemp()); sync.synchronize(sya, syshare); sync.synchronize(syb, syshare)
sybroot = Path(tempfile.mkdtemp()); syb.set_media_root(syp.uuid, str(sybroot)); (sybroot / 'X.NEF').write_bytes(b'raw')
time.sleep(0.01); sym.caption = 'Légende du portable'; sya.save_media([sym]); sync.synchronize(sya, syshare)
_rep = sync.synchronize(syb, syshare)
ok(_rep.media_written == {sym.uuid}, f'sync: a caption from another computer is to be written into the files ({_rep.media_written})')
_wb = MetadataWriter(syb); _wb.request(_rep.media_written); _wb.flush()
ok('Légende du portable' in _xw.sidecar_path(sybroot / 'X.NEF').read_text(), 'sync: and it is, into the XMP of this computer')
time.sleep(0.01); sym = sya.media_by_uuid(sym.uuid); sym.checksum = 'blake2b:other'; sya.save_media([sym]); sync.synchronize(sya, syshare)
ok(sync.synchronize(syb, syshare).media_written == set(), 'sync: a checksum only (the other computer\'s file) writes nothing here')
ok(syb.media_by_uuid(sym.uuid).checksum == '' and syb.media_by_uuid(sym.uuid).caption == 'Légende du portable', 'sync: the checksum of the other computer\'s copy is never taken: each its own (no false damaged or rewritten)')
syb_m = syb.media_by_uuid(sym.uuid); syb_m.checksum = 'blake2b:mine'; syb.save_media([syb_m], touch=False); sync.synchronize(syb, syshare); sync.synchronize(sya, syshare)
ok(sya.media_by_uuid(sym.uuid).checksum == 'blake2b:other' and syb.media_by_uuid(sym.uuid).checksum == 'blake2b:mine', 'sync: the same media with two checksums is the same version on both computers')
time.sleep(0.01); sym = sya.media_by_uuid(sym.uuid); sym.rating = 3; sya.save_media([sym]); sync.synchronize(sya, syshare); sync.synchronize(syb, syshare)
ok(syb.media_by_uuid(sym.uuid).rating == 3 and syb.media_by_uuid(sym.uuid).checksum == 'blake2b:mine', 'sync: a rating from the other computer, this computer\'s checksum kept')
# the files' metadata caught up alone: an import, a person renamed, a
# crash, a disk away, a failure; what a file already says is not
# written again, nor another computer's file
swdb = Database(tmp / 'sweep' / 'carnet.db')
swp = swdb.save_project(Project(None, 'Rattrapage'))
swroot = Path(tempfile.mkdtemp()); swdb.set_media_root(swp.uuid, str(swroot))
swdb.set_setting('author_name', 'Awa B.')
(swroot / 'A.NEF').write_bytes(b'raw a')
_PbW.Pixbuf.new(_PbW.Colorspace.RGB, False, 8, 64, 48).savev(str(swroot / 'B.JPG'), 'jpeg', [], [])
_swp1 = swdb.save_person(None, 'Mariama'); swdb.link_person(swp.id, _swp1)
swa = _Media(None, swp.id, 'photo', 'A.NEF', 'A.NEF', 5, 'swa', '', '2026-12-02T10:00:00')
swa.people = [_swp1]
swb = _Media(None, swp.id, 'photo', 'B.JPG', 'B.JPG', (swroot / 'B.JPG').stat().st_size, 'swb', med.checksum(swroot / 'B.JPG'), '2026-12-02T10:00:01')
swv = _Media(None, swp.id, 'video', 'C.MP4', 'C.MP4', 9, 'swv', '', '2026-12-02T10:00:02')
swdb.save_media([swa, swb, swv])
_A, _B = swa.uuid, swb.uuid
swa, swb = swdb.media_by_uuid(_A), swdb.media_by_uuid(_B)
_sww = MetadataWriter(swdb); _swtold = []
_sww.on_written.append(lambda: _swtold.append(1))
_swfirst = _sww.sweep(); _swheld = set(_sww.unwritten); _sww.flush()
_swa_txt = _xw.sidecar_path(swroot / 'A.NEF').read_text()
ok(_swfirst == {_A, _B} and _swheld == {_A, _B} and 'Awa B.' in _swa_txt and 'Mariama' in _swa_txt and 'Rattrapage' in _swa_txt, f'sweep: imported photos get their metadata, without a button ({_swfirst})')
ok(not _sww.unwritten and _swtold and set(swdb.written_digests()) == {_A, _B}, 'sweep: once written, they are let go to the servers, and remembered')
if _xw.gexiv2() is not None:
    ok(swdb.media_by_uuid(_B).checksum == med.checksum(swroot / 'B.JPG') and _xw.holds(swroot / 'B.JPG', _xw.fields_for(swdb.media_by_uuid(_B), 'Rattrapage', {_swp1: 'Mariama'}, 'Awa B.', ''), False), 'sweep: the sidecars of a JPEG say it all, the JPEG is as it was')
_swm = {p: p.stat().st_mtime_ns for p in swroot.iterdir()}
ok(_sww.sweep() == set() and {p: p.stat().st_mtime_ns for p in swroot.iterdir()} == _swm, 'sweep: nothing written twice')
# a person renamed (the media itself unchanged): written again
swdb.save_person(_swp1, 'Mariama Issa')
ok(_sww.sweep() == {_A}, 'sweep: a person renamed rewrites her photos')
_sww.flush()
ok('Mariama Issa' in _xw.sidecar_path(swroot / 'A.NEF').read_text(), 'sweep: with her new name')
# the project retitled and the author changed: every photo
swp = swdb.get_project(swp.id); swp.title = 'Rattrapage 2'; swdb.save_project(swp)
swdb.set_setting('copyright', '© Awa')
ok(_sww.sweep() == {_A, _B}, 'sweep: a project retitled, a copyright given: every photo again')
_sww.flush()
ok('Rattrapage 2' in _xw.sidecar_path(swroot / 'A.NEF').read_text() and '© Awa' in _xw.sidecar_path(swroot / 'A.NEF').read_text(), 'sweep: with the new title and copyright')
# a crash: changed, never written, Carnet started again
swa = swdb.media_by_uuid(_A); swa.caption = 'Avant la panne'; swdb.save_media([swa])
del _sww
_sww = MetadataWriter(swdb)
ok(_sww.sweep() == {_A}, 'sweep: what was not written before a crash is found again')
_sww.flush()
ok('Avant la panne' in _xw.sidecar_path(swroot / 'A.NEF').read_text(), 'sweep: and written')
# a disk away: kept for later, written once back
swa.caption = 'Disque débranché'; swdb.save_media([swa])
_swaway = Path(tempfile.mkdtemp()); (swroot / 'A.NEF').rename(_swaway / 'A.NEF')
_swd0 = swdb.written_digests()[_A]
_sww.sweep(); _sww.flush()
ok(swdb.written_digests()[_A] == _swd0 and not _sww.unwritten, 'sweep: a file away is not taken as written, nor held')
(_swaway / 'A.NEF').rename(swroot / 'A.NEF')
ok(_sww.sweep() == {_A}, 'sweep: the disk back, the file is written')
_sww.flush()
ok('Disque débranché' in _xw.sidecar_path(swroot / 'A.NEF').read_text() and swdb.written_digests()[_A] != _swd0, 'sweep: and remembered')
# a failure: tried again at the next sweep
swa = swdb.media_by_uuid(_A); swa.caption = 'Échec puis réussite'; swdb.save_media([swa])
_swxmp = _xw.sidecar_path(swroot / 'A.NEF'); _swxmp.unlink(); _swxmp.mkdir()
_swout = []
_sww.request([_A], done=_swout.append); _sww.flush()
_swd1 = swdb.written_digests()[_A]
_swxmp.rmdir()
ok(_swout and _swout[0].errors and _sww.sweep() == {_A}, 'sweep: a file that could not be written is tried again')
_sww.flush()
ok('Échec puis réussite' in _swxmp.read_text() and swdb.written_digests()[_A] != _swd1, 'sweep: and written then')
# already right (written before this was remembered): left as it is
swdb.conn.execute('DELETE FROM metadata_written'); swdb.conn.commit()
_swm = {p: p.stat().st_mtime_ns for p in swroot.iterdir()}
_swagain = _sww.sweep(); _sww.flush()
ok(_swagain == {_A, _B} and {p: p.stat().st_mtime_ns for p in swroot.iterdir()} == _swm and set(swdb.written_digests()) == {_A, _B}, 'sweep: a file that already says it all is not rewritten, only remembered')
# another computer's file (a mirror): never written here
swb = swdb.media_by_uuid(_B); swb.caption = 'Du portable'; swdb.save_media([swb])
_sww.others = lambda uuids: uuids & {_B}
_swm = _xw.sidecar_path(swroot / 'B.JPG').stat().st_mtime_ns
ok(_sww.sweep() == set() and not _sww.unwritten, 'sweep: another computer\'s file is left to it')
_sww.flush()
ok(_xw.sidecar_path(swroot / 'B.JPG').stat().st_mtime_ns == _swm and _sww.sweep() == set(), 'sweep: and not looked at again')
_sww.others = lambda uuids: set()
ok(_sww.sweep() == {_B}, 'sweep: once the other computer no longer has it, written here')
_sww.flush()
from carnet.xmp_watch import file_values as _swfv
ok('Du portable' in _swfv(swroot / 'B.JPG').get('caption', '') if _xw.gexiv2() is not None else True, 'sweep: with what Carnet knows')
# written by hand only: the sweep stays away
swa.caption = 'À la main'; swdb.save_media([swa]); swdb.set_setting('write_metadata_auto', '0')
ok(_sww.sweep() == set(), 'sweep: none when the metadata are written by hand')
swdb.set_setting('write_metadata_auto', '1')
# what a file already says is never written over: taken into Carnet
# first (a colleague's JPEG, darktable's stars), then written
from carnet import xmp_watch as _xwt
kpdb = Database(tmp / 'keep' / 'carnet.db')
kpp = kpdb.save_project(Project(None, 'Garder'))
kproot = Path(tempfile.mkdtemp()); kpdb.set_media_root(kpp.uuid, str(kproot))
kpdb.set_setting('author_name', 'Awa B.')
(kproot / 'D.NEF').write_bytes(b'raw d')
_xw.write_sidecar(kproot / 'D.NEF', _xw.Fields(caption='Déjà là', tags=['Agadez'], rating=2))
kpe = _Media(None, kpp.id, 'photo', 'E.NEF', 'E.NEF', 5, 'kpe', '', '2026-12-02T10:00:01', caption='La mienne', tags=['Moi'])
(kproot / 'E.NEF').write_bytes(b'raw e')
_xw.write_sidecar(kproot / 'E.NEF', _xw.Fields(caption='La leur', tags=['Eux'], place='Zinder'))
kpd = _Media(None, kpp.id, 'photo', 'D.NEF', 'D.NEF', 5, 'kpd', '', '2026-12-02T10:00:00')
kpmedia = [kpd, kpe]
if _xw.gexiv2() is not None:
    _PbW.Pixbuf.new(_PbW.Colorspace.RGB, False, 8, 64, 48).savev(str(kproot / 'F.JPG'), 'jpeg', [], [])
    _xw.write_inside(kproot / 'F.JPG', _xw.Fields(caption='Légende du confrère', tags=['Niamey'], rating=3, people=['Aïcha'], author='Un confrère', rights='© Confrère'))
    kpf = _Media(None, kpp.id, 'photo', 'F.JPG', 'F.JPG', (kproot / 'F.JPG').stat().st_size, 'kpf', med.checksum(kproot / 'F.JPG'), '2026-12-02T10:00:02')
    kpmedia.append(kpf)
kpdb.save_media(kpmedia)
from carnet.metadata_writer import NEW as _NEW
if len(kpmedia) == 3:
    kpdb.set_written({kpf.uuid: _NEW})         # as an import does
    _kpfb = (kproot / 'F.JPG').read_bytes()
_kpw = MetadataWriter(kpdb); _kptold = []
_kpw.on_taken.append(lambda projects, people: _kptold.append((projects, people)))
_kpw.sweep(); _kpw.flush()
kpd, kpe = kpdb.media_by_uuid(kpd.uuid), kpdb.media_by_uuid(kpe.uuid)
ok((kpd.caption, kpd.tags, kpd.rating) == ('Déjà là', ['Agadez'], 2) and 'Déjà là' in _xw.sidecar_path(kproot / 'D.NEF').read_text() and 'Awa B.' in _xw.sidecar_path(kproot / 'D.NEF').read_text(), f'keep: a sidecar already there is taken into Carnet, not written over ({kpd.caption!r}, {kpd.tags})')
ok((kpe.caption, sorted(kpe.tags), kpe.place) == ('La mienne', ['Eux', 'Moi'], 'Zinder') and 'La mienne' in _xw.sidecar_path(kproot / 'E.NEF').read_text(), f'keep: what Carnet has stays, what it lacks is added ({kpe.caption!r}, {kpe.tags}, {kpe.place!r})')
ok(_kptold and kpp.uuid in _kptold[0][0], 'keep: the media page is told, and shows them again')
if _xw.gexiv2() is not None:
    kpf = kpdb.media_by_uuid(kpf.uuid)
    _kpnames = {r['id']: r['name'] for r in kpdb.project_people(kpp.id)}
    _kpfv = _xwt.file_values(kproot / 'F.JPG')
    ok((kpf.caption, kpf.tags, kpf.rating) == ('Légende du confrère', ['Niamey'], 3) and [_kpnames.get(p) for p in kpf.people] == ['Aïcha'], f'keep: a JPEG\'s caption, keywords, stars and people are taken ({kpf.caption!r}, {kpf.tags}, {kpf.rating}, {kpf.people})')
    ok(_kpfv.get('caption') == 'Légende du confrère' and _kpfv.get('people') == ['Aïcha'] and _kpfv.get('author') == 'Awa B.' and (kproot / 'F.JPG').read_bytes() == _kpfb, f'keep: and written beside, the JPEG as it was, signed with the name of the photographer here ({_kpfv})')
_kpm = {p: p.stat().st_mtime_ns for p in kproot.iterdir()}
ok(_kpw.sweep() == set() and {p: p.stat().st_mtime_ns for p in kproot.iterdir()} == _kpm, 'keep: then nothing more to write')
# darktable changes the stars after Carnet wrote: taken, never lost
_kpdt = _xw.darktable_sidecar_path(kproot / 'D.NEF')
_kpdt.write_text(_xw.update_sidecar_text(_kpdt.read_text(), _xw.Fields(caption='Déjà là', tags=['Agadez'], rating=5)))
os.utime(_kpdt, ns=(time.time_ns() + 5 * 10**9,) * 2)
kpdb.set_setting('copyright', '© Awa')        # Carnet writes them all again
ok(_kpw.sweep() >= {kpd.uuid}, 'darktable: a copyright given, the photos are to be written again')
_kpw.flush()
ok(kpdb.media_by_uuid(kpd.uuid).rating == 5 and _xwt.sidecar_fields(_kpdt, True).get('rating') == 5 and _xwt.sidecar_fields(_xw.sidecar_path(kproot / 'D.NEF')).get('rating') == 5 and '© Awa' in _kpdt.read_text(), 'darktable: its five stars are taken first, then everything is written')
# Lightroom changes the stars inside a JPEG Carnet wrote: taken too
if _xw.gexiv2() is not None:
    kpf = kpdb.media_by_uuid(kpf.uuid)
    _lrf = _xw.fields_for(kpf, 'Garder', {p: n for p, n in ((r['id'], r['name']) for r in kpdb.project_people(kpp.id))}, 'Awa B.', '© Awa')
    _lrf.rating = 5
    _xw.write_inside(kproot / 'F.JPG', _lrf); os.utime(kproot / 'F.JPG', ns=(time.time_ns() + 7 * 10**9,) * 2)
    _lrst = {p: m for f in kpdb.written_files().values() for p, m in f.items()}
    _lrseen = {}
    _lrsaid = kpdb.read_inside()
    ok(_lrsaid[kpf.uuid].get('rating') == 3, f'JPEG: what it says inside is noted ({_lrsaid})')
    _lrout = _xwt.look([(kpf, kproot / 'F.JPG')], _lrseen, _lrst, _lrsaid)
    ok(len(_lrout) == 1 and _lrout[0].values == {'rating': 5} and _xwt.look([(kpf, kproot / 'F.JPG')], _lrseen, _lrst, _lrsaid) == [], f'Lightroom: the stars it put inside a JPEG are seen ({[o.values for o in _lrout]})')
    kpdb.set_setting('copyright', '© Clémence Duvernois')
    _kpw.sweep(); _kpw.flush()
    ok(kpdb.media_by_uuid(kpf.uuid).rating == 5 and _xwt.file_values(kproot / 'F.JPG').get('rating') == 5, 'Lightroom: its five stars win over the three of Carnet, then the sidecar is written')
    # changed in Carnet since, the JPEG only touched, moved, or received
    # by another computer: what it still says inside never comes back
    kpf = kpdb.media_by_uuid(kpf.uuid); kpf.rating = 0; kpf.caption = 'Corrigée'; kpdb.save_media([kpf])
    _kpw.sweep(); _kpw.flush()
    os.utime(kproot / 'F.JPG', ns=(time.time_ns() + 9 * 10**9,) * 2)
    _lrst = {p: m for f in kpdb.written_files().values() for p, m in f.items()}
    ok(_xwt.look([(kpdb.media_by_uuid(kpf.uuid), kproot / 'F.JPG')], {}, _lrst, kpdb.read_inside()) == [], 'JPEG: touched only, its old stars are not taken')
    (kproot / 'sub').mkdir(); shutil.move(kproot / 'F.JPG', kproot / 'sub' / 'F.JPG')
    kpdb.set_media_paths({kpf.uuid: str(kproot / 'sub' / 'F.JPG')})
    kpdb.set_setting('copyright', '© A. Diallo'); _kpw.sweep(); _kpw.flush()
    _kpn = kpdb.media_by_uuid(kpf.uuid)
    ok((_kpn.rating, _kpn.caption) == (0, 'Corrigée') and 'Corrigée' in (kproot / 'sub' / 'F.xmp').read_text(), 'JPEG: moved, its old stars are not taken')
    kpdb.conn.execute('DELETE FROM metadata_written'); kpdb.conn.commit()
    (kproot / 'sub' / 'F.xmp').unlink(); _kpw.sweep(); _kpw.flush()
    _kpn = kpdb.media_by_uuid(kpf.uuid)
    ok((_kpn.rating, _kpn.caption) == (0, 'Corrigée') and (kproot / 'sub' / 'F.xmp').is_file(), 'JPEG: received from another computer, its old stars are not taken')
# a RAW and a JPEG of the same name: each its own sidecars
_twr = Path(tempfile.mkdtemp())
for _n in ('T.NEF', 'T.JPG', 'solo.JPG', 'clip.MOV', 'clip.HEIC'):
    (_twr / _n).write_bytes(b'x')
_twn = lambda n, *style: [p.name for p in _xw.sidecar_paths(_twr / n, *style)]
ok(_twn('T.NEF') == ['T.xmp', 'T.NEF.xmp'] and _twn('T.JPG') == ['T.JPG.xmp'] and _twn('T.JPG', _xw.ADOBE) == ['T.JPG.xmp'] and _twn('solo.JPG', _xw.ADOBE) == ['solo.xmp'] and _twn('clip.HEIC') == ['clip.HEIC.xmp'], 'RAW+JPEG: T.xmp is the RAW\'s, T.JPG.xmp the JPEG\'s')
ok(_xw.without_short_name(['a/T.NEF', 'a/T.JPG', 'b/T.JPG']) == {'a/T.JPG'}, 'RAW+JPEG: told from the names in the project too')
twdb = Database(tmp / 'twins' / 'carnet.db'); twp = twdb.save_project(Project(None, 'Paires'))
twdb.set_media_root(twp.uuid, str(_twr)); (_twr / 'T.NEF').rename(_twr / 'later')
twj = _Media(None, twp.id, 'photo', 'T.JPG', 'T.JPG', 1, 'twj', '', '2026-12-02T10:00:00', rating=2)
twn = _Media(None, twp.id, 'photo', 'T.NEF', 'T.NEF', 1, 'twn', '', '2026-12-02T10:00:00', rating=5)
twdb.save_media([twj]); _tww = MetadataWriter(twdb); _tww.sweep(); _tww.flush()
ok((_twr / 'T.xmp').is_file(), 'RAW+JPEG: a JPEG alone has T.xmp')
(_twr / 'later').rename(_twr / 'T.NEF'); time.sleep(_xw.LISTED + 0.1)
twdb.save_media([twn]); _tww.sweep(); _tww.flush(); _tww.sweep(); _tww.flush()
_twv = lambda n: _xw.read_values(_twr / n).get('rating')
ok((_twv('T.xmp'), _twv('T.NEF.xmp'), _twv('T.JPG.xmp')) == (['5'], ['5'], ['2']) and [twdb.media_by_uuid(m.uuid).rating for m in (twj, twn)] == [2, 5] and _tww.sweep() == set(), f'RAW+JPEG: the RAW come later, each has its own stars ({_twv("T.xmp")}, {_twv("T.JPG.xmp")})')
ok((_twr / 'T.JPG').read_bytes() == b'x' and sorted(n for _p, n in vault.project_files(twdb, twp)) == ['T.JPG', 'T.JPG.xmp', 'T.NEF', 'T.NEF.xmp', 'T.xmp'], 'RAW+JPEG: each saved with its own, once')
# the watch of the media page: a sidecar as Carnet wrote it is Carnet's
_kpst = {p: m for f in kpdb.written_files().values() for p, m in f.items()}
_kpold = kpdb.media_by_uuid(kpe.uuid); _kpold.updated_at = '2000-01-01T00:00:00.000Z'
ok(_xwt.look([(_kpold, kproot / 'E.NEF')], {}, _kpst) == [] and str(_xw.sidecar_path(kproot / 'E.NEF')) in _kpst, 'xmp watch: a sidecar as Carnet wrote it is not another program\'s')
_kpold.caption = 'Autre chose'
ok(_xwt.look([(_kpold, kproot / 'E.NEF')], {}, {}) != [], 'xmp watch: without what Carnet wrote, the time still tells')
# taken in RAW+JPEG: one photo, whose two files say the same
from carnet.media import pairs as _pairs, one_each as _one_each
_prdb = Database(tmp / 'pairs' / 'carnet.db'); _prp = _prdb.save_project(Project(None, 'RAW+JPEG'))
_prroot = Path(tempfile.mkdtemp()); _prdb.set_media_root(_prp.uuid, str(_prroot))
_prm = lambda name, at='2026-12-02T10:00:00', **kw: _Media(None, _prp.id, 'photo', name, name, 1, name, '', at, camera='NIKON Z 6', **kw)
_prj = _prm('P.JPG', rating=2, caption='Du JPEG'); _prdb.save_media(_prj)
_prr = _prm('P.NEF', place='Agadez'); ok(_prdb.save_media(_prr) == {_prj.uuid}, 'pair: the JPEG follows the RAW that joins it')
_prg = lambda m: _prdb.media_by_uuid(m.uuid)
ok((_prg(_prr).rating, _prg(_prr).caption, _prg(_prj).place, _prg(_prj).caption) == (2, 'Du JPEG', 'Agadez', 'Du JPEG'), 'pair: joined, each fills what the other lacks')
_prsolo = _prm('Q.JPG', '2026-12-02T10:00:01'); _prother = _prm('P.JPG', '2026-12-05T10:00:00'); _prother.rel_path = 'b/P.JPG'; _prdb.save_media([_prsolo, _prother])
_prall = _prdb.media(_prp.id)
ok(_pairs(_prall) == {_prj.uuid: _prr.uuid} and {m.uuid for m in _one_each(_prall)} == {_prr.uuid, _prsolo.uuid, _prother.uuid}, 'pair: the same name and time; another card, a JPEG alone are not one')
ok(_pairs([*_prall, _prm('P.DNG', uuid='dng')]) == {}, 'pair: two RAWs that fit, nothing is said')
_prw = _prdb.save_person(None, 'Aïcha'); _prdb.link_person(_prp.id, _prw)
_prx = _prg(_prj); _prx.tags = ['seul']; _prdb.save_media([_prx], touch=False)
_prx = _prg(_prr); _prx.rating = 5; _prx.tags = ['marché']; _prx.people = [_prw]; _prdb.save_media([_prx])
_pry = _prg(_prj)
ok((_pry.rating, sorted(_pry.tags), _pry.people, _pry.caption) == (5, ['marché', 'seul'], [_prw], 'Du JPEG'), f'pair: stars, keywords, people of the RAW go to the JPEG, its own stay ({_pry.rating}, {_pry.tags})')
ok(_prdb.person_media_counts(_prp.id) == {_prw: 1}, 'pair: someone in it is in one photo')
_pry.rating = 0; _prdb.save_media([_pry]); ok(_prg(_prr).rating == 0, 'pair: and from the JPEG to the RAW')
_pry = _prg(_prj); _pry.rating = 4; _prdb.save_media([_pry], touch=False); ok(_prg(_prr).rating == 0, 'pair: a synchronisation gives each its own')
_prdb.save_media([_prg(_prr)]); ok(_prg(_prj).rating == 4, 'pair: nothing changed, nothing follows')
for _n in ('P.NEF', 'P.JPG'):
    (_prroot / _n).write_bytes(b'x')
_prx = _prg(_prr); _prx.rating = 3; _prdb.save_media([_prx]); _prmw = MetadataWriter(_prdb); _prmw.sweep(); _prmw.flush()
ok([_xw.read_values(_prroot / n).get('rating') for n in ('P.xmp', 'P.NEF.xmp', 'P.JPG.xmp')] == [['3']] * 3, 'pair: the stars are in the XMP of both files')
# the stars RapidRAW gives to one of the files reach the other
_prs = _prroot / 'P.JPG.xmp'; _prs.write_text(_prs.read_text().replace('>3<', '>1<')); os.utime(_prs, ns=(time.time_ns() + 5 * 10**9,) * 2)
_prmw.request([_prj.uuid]); _prmw.flush()
ok((_prg(_prr).rating, _prg(_prj).rating, _xw.read_values(_prroot / 'P.xmp').get('rating')) == (1, 1, ['1']), 'pair: stars given to the JPEG by another program reach the RAW')
# the disk of the photos plugged in after the first sweep
# (its windows need the compiled resources: only this method is taken)
import ast as _prast
_prsrc = (Path(_xw.__file__).parent / 'application.py').read_text()
_prfn = next(n for n in _prast.walk(_prast.parse(_prsrc)) if isinstance(n, _prast.FunctionDef) and n.name == '_on_mount_added')
_prns = {}; exec(compile(_prast.Module([_prfn], []), 'application.py', 'exec'), _prns)
_prsw = []; _prns['_on_mount_added'](types.SimpleNamespace(db=_prdb, writer=types.SimpleNamespace(sweep_soon=lambda *a: _prsw.append(a)), cloud=None), None, None)
_prns['_on_mount_added'](types.SimpleNamespace(db=None, writer=None, cloud=None), None, None)
from gi.repository import Gio as _prgio
_prsent = []; _prself = types.SimpleNamespace(db=_prdb, writer=None, cloud=types.SimpleNamespace(soon=lambda: _prsent.append(1)))
for _pruri in ('file:///run/media/someone/Disk', 'sftp://nas.invalid/', 'smb://nas.invalid/share'):
    _prns['_on_mount_added'](_prself, None, types.SimpleNamespace(get_root=lambda: _prgio.File.new_for_uri(_pruri)))
ok(len(_prsent) == 1, f'a disk plugged in: what waited for it is sent soon; a server mounted by the sending never starts one ({_prsent})')
from carnet.cloud_service import CloudService as _PrCS
_prran = []; _prcs = type('_C', (_PrCS,), {'run': lambda self, *a, **k: _prran.append((a, k))}).__new__(type('_C', (_PrCS,), {'run': lambda self, *a, **k: _prran.append((a, k))})); _prcs._delay = 0
_prcs._delayed(); ok(_prran == [((), {})], f'a disk plugged in: an automatic sending, not a forced one: « Send automatically » and the network are respected ({_prran})')
_prgone = _prroot.with_name(_prroot.name + '-away'); _prx = _prg(_prr); _prx.rating = 2; _prdb.save_media([_prx]); _prroot.rename(_prgone)
_prmw.sweep(); _prmw.flush(); _prgone.rename(_prroot); _prmw.sweep(); _prmw.flush()
ok(_prsw == [()] and _xw.read_values(_prroot / 'P.JPG.xmp').get('rating') == ['2'], 'XMP: a disk plugged in is looked at, what was sorted without it is written')
from carnet.export_page import ExportCard as _PrExport
from carnet.delivery import Selection as _PrSel, find_developed as _prfind
_prdb.save_media([_prg(_prr)]); _prc = types.SimpleNamespace(db=_prdb, project=_prp, _selection=lambda: _PrSel(), _developed={}, _camera_jpegs={}, with_camera=True)
_prch = {m.uuid: p for m, p in _PrExport.chosen(_prc)}
ok(set(_prch) == {_prr.uuid, _prsolo.uuid, _prother.uuid} and _PrExport._developed_jpegs(_prc, _prr, _prch[_prr.uuid]) == [_prroot / 'P.JPG'], 'pair: delivered once, the JPEG of the camera when none is developed')
# the caption of the PDF is the one delivered, whatever the format
import dataclasses as _dc
from carnet import delivery as _wldel0
_prset, _prcapt = {'author_name': 'Eva', 'caption_language': 'es'}, []
_prm = _dc.replace(_prr, caption='The market opens.', place='Agadez, Niger', captured_at='2026-12-03T07:52:00', people=[7])
_prx2 = types.SimpleNamespace(db=types.SimpleNamespace(get_setting=lambda k, d='': _prset.get(k, d)), project=types.SimpleNamespace(title='Sahel'), window=types.SimpleNamespace(media=types.SimpleNamespace(people_names=lambda: {7: 'Ibrahim'})), deliverable=lambda story=None: [(_prm, _prroot / 'P.JPG')])
_prx2._captioned = types.MethodType(_PrExport._captioned, _prx2)
for _prform in (None, '{CITY}: {caption} ({people})', '{caption}'):
    if _prform: _prset['caption_template'] = _prform
    _pritems, _prcsv, _prfields = _PrExport.prepare(_prx2, _wldel0.delivery_names(_prx2.deliverable()))
    _prcapt.append(([p.caption for p in _PrExport.pitch_photos(_prx2)], [i.media.caption for i in _pritems], [f.caption for f in _prfields.values()]))
ok(all(a == b == c for a, b, c in _prcapt) and _prcapt[0][0][0] == 'The market opens. — Agadez, Niger, 3 dic 2026 (Eva)' and _prcapt[1][0] == ['AGADEZ: The market opens. (Ibrahim)'] and _prcapt[2][0] == ['The market opens.'] and _prm.caption == 'The market opens.', f'captions: the same in the PDF and in the photos delivered, in the format of the Preferences ({_prcapt})')
_prc._developed = {_prr.uuid: [Path('/dev/P-dev.jpg')]}
ok(_PrExport._developed_jpegs(_prc, _prr, _prch[_prr.uuid]) == [Path('/dev/P-dev.jpg')], 'pair: the developed JPEG first')
# the JPEG of the camera is delivered, but never said to be developed
class _CrRow:
    def __init__(self): self.sub, self.seen = '', True
    def set_subtitle(self, text): self.sub = text
    def set_visible(self, seen): self.seen = seen
    def __getattr__(self, _name): return lambda *_a: None
def _crshow(developed, photos, wanted=True):
    card = types.SimpleNamespace(db=_prdb, project=_prp, _expanded=[], _developed=developed, _camera_jpegs={}, with_camera=wanted, _finding=False, _folder=lambda: Path('/'), chosen=lambda *_a: photos, _selection=lambda: _PrSel(),
                                 **{n: _CrRow() for n in ('chosen_row', 'found_row', 'camera_row', 'missing_row')}, card_rows={k: _CrRow() for k in ('deliver', 'pitch', 'agency', 'export')})
    card._developed_jpegs = lambda m, p: _PrExport._developed_jpegs(card, m, p)
    import carnet.export_page as page
    whole, page.Adw = page.Adw, types.SimpleNamespace(ActionRow=lambda **_k: None)
    try:
        _PrExport._show(card)
    finally:
        page.Adw = whole
    _crcard.append(card)
    return [r.sub.split()[0] for r in (card.found_row, card.camera_row, card.missing_row)], card.camera_row.seen
_crcard = []
_crp = [(_Media(None, _prp.id, 'photo', n, n, 1, n, uuid=n), _prroot / n) for n in ('P.JPG', 'P.NEF')]
ok(_crshow({}, _crp) == (['0', '1', '1'], True), f'export: a JPEG of the camera is not called developed ({_crshow({}, _crp)})')
ok(_crshow({'P.JPG': [Path('/dev/P.jpg')]}, _crp) == (['1', '0', '1'], False), 'export: once retouched, it is')
# the wall shows the retouched photo: told once when it changes
_rttold = []
_rtcard = types.SimpleNamespace(_retouched={}, emit=_rttold.append)
for _rtnow in ({}, {'u': (Path('/dev/P.jpg'), 1)}, {'u': (Path('/dev/P.jpg'), 1)}, {'u': (Path('/dev/P.jpg'), 2)}):
    _PrExport._know_retouched(_rtcard, _rtnow)
ok(len(_rttold) == 2 and _PrExport.retouch(_rtcard, 'u') == (Path('/dev/P.jpg'), 2) and _PrExport.retouch(_rtcard, 'v') is None, 'wall: a photo retouched, or exported again, is shown')
# Notes: a voice memo heard from its note, which is not changed
from carnet.richeditor import RichTextView as _VpView
from carnet.memo_player import MemoPlayer as _VpPlayer
from carnet.richtext import load as _vpload, to_markdown as _vpmd
_vpfile = types.SimpleNamespace(name='Memo 2026-12-04 14.32.05.ogg', stored_name='x/memo.ogg')
_vptoasts, _vppath = [], [None]
_vpview = _VpView()
_vpplay = _VpPlayer(_vpview, types.SimpleNamespace(files=lambda _p: [_vpfile], stored_path=lambda _s: _vppath[0]), _vptoasts.append)
_vpbody = _vm.entry(_vw, 42, 'The convoy leaves at six.')
_vpnote = Note(None, 1, '2026-12-04', 'Voice memos', _vpbody, body_format='markdown', role='voice')
def _vpturn(done):
    _end = time.time() + 10
    while not done() and time.time() < _end:
        GLib.MainContext.default().iteration(False); time.sleep(.005)
    return done()
_vpview.set_blocks(_vpload(_vpbody, 'markdown')); _vpplay.show(_vpnote)
ok(_vpturn(lambda: list(_vpview.line_widgets) == [0]) and _vpmd(_vpview.get_blocks()) == _vpbody, 'memo: a button to hear it in the note, whose text is the same')
_vpbutton = _vpview.line_widgets[0]; _vpbutton.emit('clicked')
ok(_vptoasts == ['The recording is not on this computer'] and not _vpplay.playing, 'memo: said when its sound is not here')
_vppath[0] = _vf; _vpbutton.emit('clicked')
ok(_vpplay.stream.get_playing() and _vpbutton.get_icon_name() == 'media-playback-pause-symbolic', 'memo: one click and it is heard')
_vpview.buffer.insert(_vpview.buffer.get_start_iter(), 'Before\n')
ok(_vpturn(lambda: list(_vpview.line_widgets) == [1]) and _vpview.line_widgets[1] is _vpbutton and _vpplay.stream.get_playing(), 'memo: its button follows it, still heard, while the note is written')
_vpbutton.emit('clicked')
ok(not _vpplay.stream.get_playing() and _vpbutton.get_icon_name() == 'media-playback-start-symbolic', 'memo: another click, paused')
_vpbutton.emit('clicked'); _vpplay.show(Note(None, 1, '2026-12-04', 'Mine', _vpbody, body_format='markdown'))
ok(_vpturn(lambda: not _vpview.line_widgets) and not _vpbutton.get_visible() and _vpplay.stream is None, 'memo: silent, and no button, in another note')
_vpplay.show(_vpnote)
ok(_vpturn(lambda: list(_vpview.line_widgets) == [1]) and _vpview.line_widgets[1] is _vpbutton and _vpbutton.get_visible() and len(_vpview._widget_places) == 1, 'memo: back in its note, one button, not one more over the others')
# Notes: who speaks in a memo, named in one go, in that memo only
from carnet.memo_voices import MemoVoices as _VcVoices
_vcview = _VpView(); _vcvoices = _VcVoices(_vcview, lambda: ['Amadou'])
_vcbody = _vm.add_to_body(_vm.entry(_vw, 5, _vctext), _vm.entry(_vw, 5, _vctext))
_vcedits = []; _vcview.connect('edited', lambda _v: _vcedits.append(1))
_vcview.set_blocks(_vpload(_vcbody, 'markdown')); _vcvoices.show(_vpnote)
ok(_vpturn(lambda: list(_vcvoices.names) == [2, 3, 4, 8, 9, 10]) and _vpmd(_vcview.get_blocks()) == _vcbody and not _vcedits, 'memo: its voices found and coloured, the note the same')
_vcvoices.rename(4, ' Amadou: ')
_vcwant = _vcbody.replace('Speaker 1', 'Amadou', 2)
ok(_vpmd(_vcview.get_blocks()) == _vcwant and _vcedits, 'memo: a voice named everywhere in its memo, not in the next one')
_vpturn(lambda: _vcvoices.names[2] == 'Amadou'); _vcvoices.rename(3, 'Amadou', False)
ok(_vpmd(_vcview.get_blocks()) == _vcwant.replace('Speaker 2', 'Amadou', 1), 'memo: one line given to another voice')
_vcview.buffer.undo()
ok(''.join(_vcview.lines()) == ''.join(b.text for b in _vpload(_vcwant, 'markdown')), 'memo: undone, the names back')
_vcvoices.show(Note(None, 1, '2026-12-04', 'Mine', _vcbody, body_format='markdown'))
ok(_vpturn(lambda: not _vcvoices.names), 'memo: no voices in another note')
# Offer to an editor: a change is saved, drawn again, and its page shown
from carnet.pitch_dialog import PitchDialog as _OfDialog
_ofset = {'pitch_email': 'a@example.org'}
_ofcard = types.SimpleNamespace(project=types.SimpleNamespace(id=_prp.id, uuid='of', title='Sahel', pitch_title='', summary='Bref.', start_date='2026-12-02', end_date=''),
                                db=types.SimpleNamespace(get_setting=lambda k, d='': _ofset.get(k, d), set_setting=_ofset.__setitem__, set_pitch=lambda *a: _ofset.__setitem__('pitch', a)),
                                app=types.SimpleNamespace(transcriber=types.SimpleNamespace(models_folder=Path('/nowhere'))), pitch_photos=lambda *_a: [pt.Photo(p) for p in (_pvland, _pvland, _pvup)])
for _ofn in ('make_pitch', 'pitch_layout', 'set_pitch_layout', '_subtitle', '_tell'):
    setattr(_ofcard, _ofn, types.MethodType(getattr(_PrExport, _ofn), _ofcard))
_ofd = _OfDialog(_ofcard)
def _ofpages():
    _end = time.time() + 20
    while time.time() < _end:
        GLib.MainContext.default().iteration(False); time.sleep(.005)
        if not (_ofd.preview._waiting or _ofd.preview._working):
            break
    return [v.label.get_label() for v in _ofd.preview.views]
_ofseen = [_ofpages()]
_ofd.format.buttons[pt.LANDSCAPE].set_active(True); _ofseen.append(_ofpages())
_ofd.captions.buttons[pt.PAGE].set_active(True); _ofseen.append(_ofpages())
ok([len(x) for x in _ofseen] == [4, 5, 6] and _ofseen[2][-1] == 'Captions', f'offer: the preview follows the layout chosen ({_ofseen})')
ok(json.loads(_ofset['pitch_layout:of'])['page'] == pt.LANDSCAPE and all(p.landscape for p in _ofd.cover.pictograms), 'offer: the layout is kept, the pictograms turn with the pages')
# the file: how far it is, then the file made, in the dialog
_offile = out_dir / 'offer.pdf'; _oftoasts = []
_ofcard.app.activity = types.SimpleNamespace(add=lambda *_a: types.SimpleNamespace(update=lambda *_a: None, finish=lambda: None))
_ofcard.window = types.SimpleNamespace(toast=_oftoasts.append, toast_overlay=types.SimpleNamespace(add_toast=lambda t: _oftoasts.append(t.get_title())))
_ofcard._pitched = types.MethodType(_PrExport._pitched, _ofcard)
def _ofsave(target, done):
    _PrExport._on_pitch_target(_ofcard, types.SimpleNamespace(save_finish=lambda _r: types.SimpleNamespace(get_path=lambda: str(target))), None, _ofd)
    _state = _ofd.bar.get_visible_child_name(); _end = time.time() + 20
    while not done() and time.time() < _end:
        GLib.MainContext.default().iteration(False); time.sleep(.005)
    return _state, _ofd.bar.get_visible_child_name()
_ofbar = _ofd.bar
ok(_ofsave(_offile, lambda: _ofbar.get_visible_child_name() == 'made') == ('making', 'made') and _offile.is_file() and _ofbar.open.get_visible() and 'offer.pdf' in _ofbar.title.get_label() and '6 page' in _ofbar.detail.get_label() and not _oftoasts, f'offer: the dialog stays, says how far the PDF is, then offers to open it ({_ofbar.detail.get_label()}, {_oftoasts})')
_ofd.title_row.set_text('Agadez')
ok(_ofbar.get_visible_child_name() == 'ready', 'offer: once something is changed, the PDF is to be made again')
_ofsave(out_dir / 'nowhere' / 'offer.pdf', lambda: _ofbar.get_visible_child_name() == 'made')
ok(not _ofbar.open.get_visible() and _ofbar.detail.get_label(), f'offer: a failure is told in the dialog ({_ofbar.detail.get_label()})')
# from a wall: a text for each chapter, or one for the project
from carnet import wall as _tcwall
_tcch = [_tcwall.Chapter('The town', [_tcwall.Piece('photo', media='a')]), _tcwall.Chapter('Empty'), _tcwall.Chapter('Dawn', [_tcwall.Piece('photo', media='b')], text='The **market** opens.')]
ok(_tcwall.parse(_tcwall.dump(_tcch)) == _tcch and 'text' not in json.loads(_tcwall.dump(_tcch))[0] and _tcwall.parse('[{"title": "x", "text": 3}]')[0].text == '' and _tcwall.places(_tcch) == {'a': 0, 'b': 2}, 'wall: the text of a chapter is kept')
_tcpages = pt.preview(pt.Pitch('T', photos=[pt.Photo(_pvland), pt.Photo(_pvland, chapter=2), pt.Photo(_pvland, chapter=2)], chapters=[(c.title, c.text) for c in _tcch] + [('Words', 'Only words.')]), {})
ok([(p.kind, p.numbers) for p in _tcpages] == [('cover', ()), ('chapter', (1,)), ('photos', (1,)), ('chapter', (3,)), ('photos', (2, 3)), ('chapter', (4,))], f'PDF: each chapter opens with its title and text, photos never share a page across chapters ({[(p.kind, p.numbers) for p in _tcpages]})')
ok(len(pt.preview(pt.Pitch('T', photos=[pt.Photo(_pvland, chapter=n) for n in (0, 1)]), {})) == 2, 'PDF: without texts of chapters, the pages are as before')
_tcset = dict(_ofset); _ofset.pop('pitch_layout:of'); _tckept = []
_tcd = _OfDialog(_ofcard, ['b'], _tcch[2:], None, False)
ok(_tcd.by_chapter and _tcd.content().chapters == [('Dawn', 'The **market** opens.')], 'offer: a chapter alone comes with its own text')
_tcd.emit('closed')
_tcd = _OfDialog(_ofcard, ['a', 'b'], _tcch, lambda texts: _tckept.append(list(texts)))
ok(not _tcd.by_chapter and _tcd.content().summary == 'Bref.', 'offer: the whole wall comes with the text of the project, whatever was chosen before')
_tcd.whose.buttons['chapters'].set_active(True)
ok(_tcd.by_chapter and _tcd.content().summary == '' and _tcd.content().chapters[2] == ('Dawn', 'The **market** opens.'), 'offer: the texts of the chapters, when chosen')
_tcd.chapter.set_selected(2); _tcwas = _tcd.view.get_blocks()[0].runs[0][0]; _tcd.chapter.set_selected(1); _tcd.view.set_blocks(_vpload('Nothing yet', 'markdown')); _tcd.view.emit('edited')
_tcd.whose.buttons['project'].set_active(True)
ok(_tcwas == 'The ' and _tcd.texts[1:] == ['Nothing yet', 'The **market** opens.'] and _tcd.content().chapters == [] and _tcd.content().summary == 'Bref.', 'offer: each chapter keeps its own text, the project keeps its')
_tcd.emit('closed'); ok(_tckept[-1] == _tcd.texts and _ofcard.project.summary == 'Bref.', 'offer: the texts are given back to the wall')
_ofset.clear(); _ofset.update(_tcset); _ofcard.project.pitch_title = ''
_ofd.emit('closed')
_ofsave(_offile, lambda: _oftoasts)
ok(len(_oftoasts) == 1, f'offer: a toast once the dialog is closed ({_oftoasts})')
ok(_ofset['pitch'][1:] == ('Agadez', 'Bref.') and _ofd.preview.closed, 'offer: the title typed is saved when the window closes')
# or left out altogether: said, listed still, and nothing to export
_crout = _crshow({}, _crp, False); _crc = _crcard[-1]
ok(_crout == (['0', '1', '1'], True) and 'not exported' in _crc.camera_row.sub and _PrExport.deliverable(_crc) == [], f'export: the JPEGs of the camera can be left out ({_crout}, {_crc.camera_row.sub})')
_crshow({'P.JPG': [Path('/dev/P.jpg')]}, _crp, False)
ok(_PrExport.deliverable(_crcard[-1]) == [(_crp[0][0], Path('/dev/P.jpg'))], 'export: the developed ones still go')
# an agency can get the RAW files of the photos not developed, untouched
from carnet import agency as _RwAg, agency_send as _RwSend
_rwd = Path(tempfile.mkdtemp()); _rwraw, _rwjpg = _rwd / 'DSC_1.NEF', _rwd / 'DSC_2.jpg'
_rwraw.write_bytes(b'RAW' * 900); _rwjpg.write_bytes((big_.read_bytes()))
_rwm = [_Media(None, _prp.id, 'photo', p.name, p.name, 1, p.name, uuid=p.name, captured_at=f'2026-12-24T10:00:0{i}', rating=5, caption='Une légende') for i, p in enumerate((_rwraw, _rwjpg))]
_rwc = types.SimpleNamespace(chosen=lambda *_a: [(_rwm[0], _rwraw), (_rwm[1], _rwjpg), (_rwm[0], _rwd / 'gone.NEF')], _developed={}, _camera_jpegs={}, with_camera=True)
_rwc._developed_jpegs = lambda m, p: _PrExport._developed_jpegs(_rwc, m, p)
ok(_PrExport.undeveloped_raws(_rwc) == [(_rwm[0], _rwraw)], 'agency: the RAW files not developed, those on this computer')
_rwc._developed = {'DSC_1.NEF': [_rwjpg]}
ok(_PrExport.undeveloped_raws(_rwc) == [], 'agency: never the RAW of a developed photo')
ok(_RwAg.signature('u', _rwraw, 0) == _RwAg.signature('u', _rwraw, 1600) and _RwAg.signature('u', _rwjpg, 0) != _RwAg.signature('u', _rwjpg, 1600), 'agency: another size never sends a RAW again')
_rwftp = Path(tempfile.mkdtemp()) / 'in'; _rwa = _RwAg.Agency('rw', 'Agence', _rwftp.as_uri(), 1600)
_rwitems = _RwAg.agency_names(list(zip(_rwm, (_rwraw, _rwjpg))), 'Sahel'); _rwtoasts, _rwbefore = [], _rwraw.stat().st_mtime_ns
_rwcard = types.SimpleNamespace(db=_prdb, project=_prp, app=types.SimpleNamespace(activity=types.SimpleNamespace(add=lambda *_a: types.SimpleNamespace(update=lambda *_a: None, finish=lambda: None))),
                                window=types.SimpleNamespace(toast=_rwtoasts.append), prepare=lambda items: (items, '', {i.name: _xw.fields_for(_dc.replace(i.media, rating=0), 'Sahel', {}) for i in items}))
_RwSend.send(_rwcard, _rwa, _rwitems, 1600)
_rwend = time.time() + 30
while not _rwtoasts and time.time() < _rwend:
    GLib.MainContext.default().iteration(False); time.sleep(.01)
_rwthere = sorted(p.name for p in _rwftp.iterdir())
ok(_rwthere == ['sahel_DSC_1.nef', 'sahel_DSC_1.xmp', 'sahel_DSC_2.jpg'] and (_rwftp / 'sahel_DSC_1.nef').read_bytes() == _rwraw.read_bytes(), f'agency: the RAW arrives whole, with its sidecar ({_rwthere}, {_rwtoasts})')
_rwside = (_rwftp / 'sahel_DSC_1.xmp').read_text()
ok('Une légende' in _rwside and 'Rating' not in _rwside, 'agency: the caption in the sidecar, never the stars')
ok(_rwraw.stat().st_mtime_ns == _rwbefore and sorted(p.name for p in _rwd.iterdir()) == ['DSC_1.NEF', 'DSC_2.jpg'], 'agency: the RAW of the photographer untouched, nothing beside it')
ok(set(_RwAg.sent(_prdb, _rwa, _prp.uuid)) == {'sahel_DSC_1.nef', 'sahel_DSC_2.jpg'} and '2 photos' in _rwtoasts[0], f'agency: photos counted and remembered, not the sidecars ({_rwtoasts})')
# another program writing the file while Carnet does: its writing stays
_rcp = Path(tempfile.mkdtemp()) / 'R.NEF'; _rcp.write_bytes(b'r')
_rcs = _xw.sidecar_path(_rcp); _rcs.write_text(_xw.update_sidecar_text('', _xw.Fields(rating=1)))
_rcorig = _xw.update_sidecar_text
def _rcracing(existing, fields):
    _xw.update_sidecar_text = _rcorig
    _rcs.write_text(_rcorig(existing, _xw.Fields(rating=4)))
    os.utime(_rcs, ns=(time.time_ns() + 10**9,) * 2)
    return _rcorig(existing, fields)
_xw.update_sidecar_text = _rcracing
try:
    _xw.write_sidecar(_rcp, _xw.Fields(caption='Carnet'), _xw.ADOBE); _rcraised = False
except OSError:
    _rcraised = True
_xw.update_sidecar_text = _rcorig
ok(_rcraised and _xwt.sidecar_fields(_rcs).get('rating') == 4 and 'Carnet' not in _rcs.read_text() and not [x for x in _rcp.parent.iterdir() if x.name.endswith('.part')], 'race: a sidecar another program writes meanwhile is not replaced')
# a rating given in the light table never brings back an old caption
from types import SimpleNamespace as _RnNs
from carnet.media_page import MediaPage as _RnPage
_rnm = kpdb.media_by_uuid(kpe.uuid); _rnitem = _RnNs(media=kpdb.media_by_uuid(kpe.uuid))
_rnm.caption = 'Venue de l\'autre ordinateur'; kpdb.save_media([_rnm])
_RnPage.renew(_RnNs(db=kpdb), [_rnitem])
ok(_rnitem.media.caption == 'Venue de l\'autre ordinateur', 'media page: a media is read again before one of its fields is changed')
# a position and a town given in another program's sidecar are taken
_gpdb = Database(tmp / 'keepgps' / 'carnet.db'); _gpp = _gpdb.save_project(Project(None, 'Lieux'))
_gproot = Path(tempfile.mkdtemp()); _gpdb.set_media_root(_gpp.uuid, str(_gproot))
(_gproot / 'G.NEF').write_bytes(b'raw g')
_xw.write_sidecar(_gproot / 'G.NEF', _xw.Fields(latitude=13.512, longitude=2.1125, city='Niamey', country='Niger'), _xw.DARKTABLE)
_gpt = _xw.darktable_sidecar_path(_gproot / 'G.NEF')
_gpm = _Media(None, _gpp.id, 'photo', 'G.NEF', 'G.NEF', 5, 'gp', '', '2026-12-02T10:00:00'); _gpdb.save_media([_gpm])
_gpw = MetadataWriter(_gpdb); _gpw.sweep(); _gpw.flush()
_gpm = _gpdb.media_by_uuid(_gpm.uuid)
ok(abs((_gpm.latitude or 0) - 13.512) < 1e-5 and abs((_gpm.longitude or 0) - 2.1125) < 1e-5 and 'GPSLatitude' in _gpt.read_text() and _gpm.place == 'Niamey, Niger', f'keep: a position and a town in a sidecar is taken, never removed ({_gpm.latitude}, {_gpm.longitude}, {_gpm.place!r})')
ok(_xwt._coordinate('13,30.72N') == 13.512 and _xwt._coordinate('13,30,43.2S') == -13.512 and _xwt._coordinate('2.5E') == 2.5 and _xwt._coordinate('x') is None, 'keep: XMP coordinates read in their three forms')
from carnet.media import author_name as _aun
_audb = Database(tmp / 'author' / 'carnet.db')
ok(_aun(_audb) == '' and (_audb.set_setting('author_name', ' Awa B. ') or _aun(_audb) == 'Awa B.'), 'author: only the one of the Preferences, nothing taken from the session')
from carnet.media import first_author as _fau
_audb2 = Database(tmp / 'author2' / 'carnet.db')
ok(_aun(_audb2) == '' and _fau(_audb2, ' Clémence Duvernois ') == 'Clémence Duvernois' and _aun(_audb2) == 'Clémence Duvernois' and (_audb2.set_setting('author_name', '') or _fau(_audb2, 'Clémence Duvernois') == '') and _aun(_audb2) == '' and (_audb2.set_setting('author_name', 'E. B.') or _fau(_audb2, 'X') == 'E. B.'), 'author: the session name only fills the first opening of the Preferences, emptied it stays empty')
# two writers of the same sidecar never share their temporary file
import concurrent.futures as _cf
_sc = Path(tempfile.mkdtemp()) / 'X.NEF'; _sc.write_bytes(b'r')
with _cf.ThreadPoolExecutor(8) as _ex:
    def _sc_write(i):
        try:
            return _xw.write_sidecar(_sc, _xw.Fields(caption=f'c{i}'))
        except OSError:         # written meanwhile by another: left to it
            return None
    _res = list(_ex.map(_sc_write, range(40)))
ok(_xw.sidecar_path(_sc).read_text().count('xmpmeta') == 2 and not [x for x in _sc.parent.iterdir() if x.name.endswith('.part')], 'XMP: written at the same time, the sidecar stays whole' + (' (one written)' if any(_res) else ''))
# a vault names where its media come back: never a hidden or system folder
ok(_gd.restorable_folder(Path.home() / 'Images' / 'Carnet') and _gd.restorable_folder('/media/disk/Reportages') and not _gd.restorable_folder(Path.home() / '.config' / 'autostart') and not _gd.restorable_folder('/etc/cron.d') and not _gd.restorable_folder('relative/dir') and not _gd.restorable_folder(Path.home()) and not _gd.restorable_folder(None) and _gd.restorable_folder('/srv/Photos/2026', ['/srv/Photos']) and not _gd.restorable_folder('/srv/Photos/.x', ['/srv/Photos']), 'guards: media come back only into the person\'s folders or a disk')
# a media linked again elsewhere (moved, renamed) goes into the vault
# under its name in the project
vfdb = Database(tmp / 'vfiles' / 'carnet.db'); vfp = vfdb.save_project(Project(None, 'Coffre'))
vfroot = Path(tempfile.mkdtemp()); vfdb.set_media_root(vfp.uuid, str(vfroot))
(vfroot / 'J1').mkdir(); (vfroot / 'J1' / 'a.NEF').write_bytes(b'a'); (vfroot / 'J1' / 'a.xmp').write_bytes(b'x')
vfelse = Path(tempfile.mkdtemp()); (vfelse / 'renamed.NEF').write_bytes(b'b'); (vfelse / 'renamed.NEF.xmp').write_bytes(b'y')
vfa = _Media(None, vfp.id, 'photo', 'J1/a.NEF', 'a.NEF', 1, 'v1', '', '2026-12-02T10:00:00')
vfb = _Media(None, vfp.id, 'photo', 'J1/b.NEF', 'b.NEF', 1, 'v2', '', '2026-12-02T10:00:01')
vfdb.save_media([vfa, vfb]); vfdb.set_media_paths({vfb.uuid: str(vfelse / 'renamed.NEF')})
_vf = sorted((str(p_), n_) for p_, n_ in vault.project_files(vfdb, vfdb.get_project(vfp.id)))
ok(_vf == sorted([(str(vfroot / 'J1' / 'a.NEF'), 'J1/a.NEF'), (str(vfroot / 'J1' / 'a.xmp'), 'J1/a.xmp'), (str(vfelse / 'renamed.NEF'), 'J1/b.NEF'), (str(vfelse / 'renamed.NEF.xmp'), 'J1/b.NEF.xmp')]), f'border: a media linked again elsewhere is in the vault too ({_vf})')
# real RAW files that are not TIFF (CR3, RAF from raw.pixls.us, CC0),
# kept outside the repository: ~/Carnet-demo/RAW-samples
_samples = Path(os.environ.get('CARNET_RAW_SAMPLES', Path.home() / 'Carnet-demo' / 'RAW-samples'))
_expect = {'Canon_EOS_R6.CR3': ('Canon EOS R6', '2021-05-12T12:16:33', (5472, 3648)),
           'Fujifilm_X-T4.RAF': ('Fujifilm X-T4', '2020-05-08T11:18:49', (4416, 2944))}
if all((_samples / n).is_file() for n in _expect):
    from carnet import thumbnails as _th, culling as _cu
    for _n, (_cam, _when, _size) in _expect.items():
        _f = _samples / _n
        _pv = exif.raw_preview(_f); _md = exif.read_metadata(_f)
        ok(_pv is not None and exif._jpeg_size(_pv) == _size and _md['camera'] == _cam and _md['captured_at'] == _when, f'{_f.suffix}: the preview at full size, camera and date ({_md})')
        _tdir = Path(tempfile.mkdtemp())
        ok(_th.make_thumbnail(_f, 'photo', _tdir, 'u' + _n[:5]) is not None and _cu.sharpness(_f) is not None, f'{_f.suffix}: a thumbnail, and a sharpness for the light table')
    # held upright: the orientation is read (CR3: in CMT1; RAF: in the EXIF of its JPEG)
    for _n, _marker in (('Canon_EOS_R6.CR3', b'CMT1'), ('Fujifilm_X-T4.RAF', b'Exif\x00\x00')):
        _copy = Path(tempfile.mkdtemp()) / _n
        _buf = bytearray((_samples / _n).read_bytes())
        _at = _buf.find(_marker) + (4 if _marker == b'CMT1' else 6)
        _t = exif._Tiff(bytes(_buf[_at:_at + 65536])); _i0, _nx = _t.ifd(_t.first)
        _entry = _i0[exif.ORIENTATION][2]
        struct.pack_into(_t.order + 'H', _buf, _at + _entry, 6)
        _copy.write_bytes(bytes(_buf))
        _mu = exif.read_metadata(_copy)
        ok(exif.orientation(_copy) == 6 and _mu['width'] < _mu['height'], f'{_copy.suffix}: a photo held upright is shown upright ({_mu["width"]}x{_mu["height"]})')
else:
    print(f'SKIP real CR3 and RAF files (none in {_samples})')
# a restored project's folder: never one that stays empty
from carnet.media import restored_folder as _rf
_rfdb = Database(tmp / 'restored_folder' / 'carnet.db'); _rfdb.set_setting('default_media_base', '/data/Carnet')
_chosen = Path('/home/x/Restored/Sahel')
ok(_rf(_rfdb, 'Sahel', _chosen, {'photo': Path('/lib/Photos'), 'video': _chosen, 'audio': Path('/lib/Sons')}) == _chosen, 'restore: the folder chosen is the project\'s when a kind comes back into it')
ok(_rf(_rfdb, 'Le Sahel', _chosen, {'photo': Path('/lib/Photos'), 'video': Path('/lib/Videos'), 'audio': Path('/lib/Sons')}) == Path('/data/Carnet') / med.project_slug('Le Sahel'), 'restore: every kind in its folder, the project\'s folder is the one made here for it')
# currencies: wherever one is asked, it is chosen in a list, never typed
import ast as _ast
_INPUTS = {'EntryRow', 'PasswordEntryRow', 'TokenEntryRow', 'Entry', 'SearchEntry', 'Text', 'EditableLabel', 'TextView', 'SpinRow', 'SpinButton', 'ComboRow', 'DropDown', 'CurrencyRow'}
def _widget(call):
    f = call.func
    return f.attr if isinstance(f, _ast.Attribute) else f.id if isinstance(f, _ast.Name) else ''
def _texts(call):
    for arg in [*call.args, *(k.value for k in call.keywords)]:
        for sub in _ast.walk(arg):
            if isinstance(sub, _ast.Constant) and isinstance(sub.value, str):
                yield sub.value
def _target(node):
    return node.attr if isinstance(node, _ast.Attribute) else node.id if isinstance(node, _ast.Name) else ''
_cur_asked = {}   # (file, line): widget
for _py in sorted((Path(__file__).resolve().parent.parent / 'src').glob('*.py')):
    _tree = _ast.parse(_py.read_text(), str(_py))
    for _n in _ast.walk(_tree):
        if isinstance(_n, _ast.Call) and _widget(_n) in _INPUTS and any('currenc' in t.lower() for t in _texts(_n)):
            _cur_asked[(_py.name, _n.lineno)] = _widget(_n)
        if isinstance(_n, _ast.Assign) and isinstance(_n.value, _ast.Call) and _widget(_n.value) in _INPUTS and any('currenc' in _target(t).lower() for t in _n.targets):
            _cur_asked[(_py.name, _n.value.lineno)] = _widget(_n.value)
_cur_typed = sorted(f'{f}:{n} ({w})' for (f, n), w in _cur_asked.items() if w != 'CurrencyRow')
ok(not _cur_typed, 'currencies: never typed, always chosen in a list: ' + ', '.join(_cur_typed))
ok({f for f, _l in _cur_asked} >= {'budget_page.py', 'project_dialog.py', 'preferences.py'} and len(_cur_asked) >= 4, f'currencies: every place that asks for one is found (budget line, reference, project, preferences: {sorted(_cur_asked)})')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gtk
if Gtk.init_check():
    Adw.init()
    from carnet.budget import DEFAULT_CURRENCY as _DC, is_currency as _isc
    from carnet.budget_page import CurrencyRow as _CR, RatesDialog as _RD, TransactionDialog as _TD
    _cr = _CR('Currency', 'xof', first=['USD', 'EUR', 'USD', 'dollar', 'eur'])
    _items = [_cr.get_model().get_string(i) for i in range(_cr.get_model().get_n_items())]
    ok(_cr.code == 'XOF' and [i.split(' – ')[0] for i in _items[:3]] == ['USD', 'EUR', 'AED'], f'currency list: the chosen one selected, those of the project first, then every currency ({_items[:3]})')
    ok(len(_items) > 150 and len(set(_items)) == len(_items) and all(_isc(i.split(' – ')[0]) for i in _items) and 'XOF – ' in _items[_cr.get_selected()], 'currency list: only currencies, each once, with its name')
    ok(all(_isc(_cr._codes[i]) for i in range(len(_items))) and all((_cr.set_selected(i), _cr.code)[1] == _items[i].split(' – ')[0] for i in (0, 1, 50, len(_items) - 1)), 'currency list: whatever is chosen is a currency code')
    _cr.set_code('XOF'); _cr.set_selected(Gtk.INVALID_LIST_POSITION)
    ok(_cr.code == 'XOF', 'currency list: a currency is always chosen, never none')
    _cr.set_code('dollars'); _bad = _cr.code; _cr.set_code(''); _empty = _cr.code; _cr.set_code('xyz')
    ok(_bad == _DC and _empty == _DC and _cr.code == 'XYZ' and _cr.get_model().get_n_items() == len(_items) + 1, 'currency list: what is not a code gives the default, a code iso-codes lacks is kept')
    ok(_cr.get_enable_search() and _cr.get_search_match_mode() == Gtk.StringFilterMatchMode.SUBSTRING, 'currency list: searchable')
    _flt = Gtk.StringFilter.new(_cr.get_expression()); _flt.set_match_mode(_cr.get_search_match_mode()); _flt.set_ignore_case(True)
    def _found(text):
        _flt.set_search(text)
        return [_cr.get_model().get_string(i).split(' – ')[0] for i in range(_cr.get_model().get_n_items()) if _flt.match(_cr.get_model().get_item(i))]
    ok('XOF' in _found('CFA') and 'XAF' in _found('cfa') and _found('xof') == ['XOF'] and 'EUR' in _found('euro'), 'currency list: found by part of its code or of its name')
    _saved = []
    _td = _TD(1, 'expense', date(2026, 12, 2), 'gbp', _saved.append, _saved.append, currencies=['XOF', 'EUR'])
    _td.amount_row.set_text('12,50')
    ok(isinstance(_td.currency_row, _CR) and _td.currency_row.code == 'GBP' and _td.validate() and _td.collect().currency == 'GBP', 'budget line: its currency chosen in the list')
    _td.currency_row.set_code('XOF')
    ok(_td.collect().currency == 'XOF' and _td.currency_row.get_model().get_string(0).startswith('XOF'), 'budget line: the currencies of the project first')
    _rd = _RD('EUR', ['XOF', 'USD'], {}, lambda *a: None)
    ok(isinstance(_rd.reference, _CR) and _rd._ref() == 'EUR', 'reference currency: chosen in the list')
    _rd.reference.set_code('USD')
    ok(_rd._ref() == 'USD', 'reference currency: changed in the list')
    from carnet.project_dialog import ProjectDialog as _PD
    _pdb = Database(tmp / 'currency_dialogs' / 'carnet.db'); _pdb.set_setting('default_currency', 'CHF')
    _pd = _PD(_pdb, lambda p: None)
    ok(isinstance(_pd.currency_row, _CR) and _pd.currency_row.code == 'CHF', 'new project: its currency chosen in the list, the one of Preferences first')
    _pd2 = _PD(_pdb, lambda p: None, project=_pdb.save_project(Project(None, 'Kyiv', currency='UAH')))
    ok(_pd2.currency_row.code == 'UAH', 'edit project: its currency selected in the list')
    # Preferences › General: the folder and names of each kind, apart
    from carnet.preferences import PreferencesDialog as _PrefD
    class _Prefs(_PrefD):       # its General page alone, no service
        def __init__(self, db):
            Adw.PreferencesDialog.__init__(self); self.db, self.app = db, None
            self.add(self._general_page())
    def _under(w, kind):
        c = w.get_first_child()
        while c is not None:
            if isinstance(c, kind):
                yield c
            yield from _under(c, kind)
            c = c.get_next_sibling()
    _gdb = Database(tmp / 'prefs_general' / 'carnet.db'); _gd = _Prefs(_gdb)
    _gk = _gd.kinds_row; _gpage = _gd.get_visible_page()
    ok(_gd.base_row.is_ancestor(_gpage) and _gd.developed_row.is_ancestor(_gpage) and _gk.is_ancestor(_gpage) and len(_gd.default_templates) == 3 and not any(r.is_ancestor(_gpage) for r in _gd.default_templates.values()), 'preferences: folders and names of each kind on a page of their own, the media folder and the exported JPEGs always seen')
    ok([g.get_title() for g in _under(_gd.get_visible_page(), Adw.PreferencesGroup)][-1] == 'Defaults' and _gd.default_currency.is_ancestor(_gpage), 'preferences: the currency at the bottom of General')
    class _Privacy(_PrefD):     # its Safety page alone, no service
        def __init__(self, db):
            Adw.PreferencesDialog.__init__(self); self.db = db
            self.app = types.SimpleNamespace(guard=types.SimpleNamespace(enabled=False), calendar=types.SimpleNamespace(last_error='', last_report={}, target=lambda _k: ''))
            self.add(self._safety_page())
        def _load_calendars(self):
            pass
    _vd = _Privacy(_gdb)
    ok(_vd.calendar_row.is_ancestor(_vd.get_visible_page()) and not _vd.calendar_name.is_ancestor(_vd.get_visible_page()), 'preferences: GNOME Calendar in Safety, on a page of its own')
    ok([g.get_title() for g in _under(_vd.get_visible_page(), Adw.PreferencesGroup)] == ['Lock', 'Online', 'My documents'] and not _vd.change_button.get_visible() and not _vd.screen_row.get_sensitive(), 'preferences: password, internet and documents in Safety')
    _vd._show_calendar('no answer')
    ok(_vd.calendar_row.get_subtitle() == 'no answer' and _vd.calendar_row.has_css_class('error') and _vd._chosen_group.get_visible(), 'preferences: an error of the calendar shows without opening its page')
    _vd._show_calendar(); ok(not _vd.calendar_row.get_subtitle() and not _vd.calendar_row.has_css_class('error'), 'preferences: and goes with it')
    class _Meta(_PrefD):        # its Metadata page alone, no service
        def __init__(self, db):
            Adw.PreferencesDialog.__init__(self); self.db = db
            self.add(self._author_page())
    _md5 = _Meta(_gdb)
    ok(_md5.form_row.get_selected() == 0 and not _md5.template_row.get_visible() and not _md5.fields_row.get_visible(), 'captions: a usual format, its template not shown')
    _md5.form_row.set_selected(3); _md5.template_row.set_text('{caption}, {date}'); _md5.template_row.set_position(3); _md5._insert_field('city')
    ok(_md5.template_row.get_visible() and _md5.template_row.get_text() == '{caption}{city}, {date}', 'captions: one\'s own format: a field put after the one the cursor is in, never inside')
    _md5.template_row.set_text('{caption}')
    ok(_md5.form_row.get_selected() == 3 and _md5.template_row.get_visible(), 'captions: typing a usual format does not hide the template')
    _md5.template_row.set_text('{date}: {caption}'); _md5._keep_template(); _md6 = _Meta(_gdb)
    ok(_md6.form_row.get_selected() == 3 and _md6.template_row.get_text() == '{date}: {caption}', 'captions: one\'s own format found again')
    _md6.form_row.set_selected(2); ok(not _md6.template_row.get_visible() and _gdb.get_setting('caption_template') == '{caption}', 'captions: back to a usual format, kept')
    _md6._set_code('pm', 'Prime Minister'); ok(_md6.codes_row.get_value() == '1' and len(_md6._code_rows) == 1, 'captions: the shortcuts counted on their row')
    from carnet.cloud import short_address as _short
    ok([_short(u) for u in ('sftp://me@home.example/srv/M', 'ftp://ftp.example:2121/in', 'file:///mnt/My%20NAS')] == ['home.example', 'ftp.example:2121', '/mnt/My NAS'], 'cloud: a server told by its name alone')
    # Preferences › AI models: one row for each use
    from carnet import cohere as _mco, gemma as _mgm, models_page as _mpg
    from carnet.transcription_service import TranscriptionService as _MSv
    _mdir = tmp / 'models_page'; _mdir.mkdir()
    _gdb.set_setting('models_folder', str(_mdir)); _gdb.set_setting('whisper_model', 'ggml-small.bin')
    _mask = []; _msv = _MSv(types.SimpleNamespace(db=_gdb)); _msv.download = _mask.append
    _mpage = _mpg.ModelsPage(types.SimpleNamespace(db=_gdb, transcriber=_msv))
    _mrow = {r.use.models.split(' ')[0].strip(','): r for r in _mpage.rows}
    ok([g.get_title() for g in _under(_mpage, Adw.PreferencesGroup)][0] == 'Models' and _mpage.all_button.get_visible() and _mrow['GeoNames'].download.get_visible() and not _mrow['GeoNames'].trash.get_visible(), 'AI models: nothing there, everything offered')
    ok(_mrow['Whisper'].get_subtitle() in ('Whisper · 100 languages', 'Install the package whisper.cpp-tools'), 'AI models: how many languages Whisper knows')
    (_mdir / 'ggml-small.bin').write_bytes(b'lmgg'); _mpage.show_state()
    ok(_mrow['Whisper'].trash.get_visible() and _msv.model_name == 'ggml-small.bin', 'AI models: the Whisper already there is kept, and used as long as Cohere is not there')
    if _mco.available():
        _mkeep = _mco.missing; _mco.missing = lambda _f: []
        ok(_msv.model_name == _mco.MODEL.name, 'AI models: Cohere once there, whatever Whisper was chosen before'); _mco.missing = _mkeep
    _msv.downloads['geonames.db'] = (0.5, threading.Event()); _mpage.show_state()
    ok(_mrow['GeoNames'].bar.get_visible() and 0 < _mrow['GeoNames'].bar.get_fraction() < 1 and not _mrow['GeoNames'].download.get_visible() and [m.title for m in _mrow['GeoNames'].lacking()] == ['Natural Earth'], 'AI models: a use being downloaded shows how far')
    _mrow['GeoNames'].stop.emit('clicked')
    ok(_msv.downloads.pop('geonames.db')[1].is_set(), 'AI models: its download stopped')
    [(_mdir / m.name).write_bytes(b'GGUF') for m in _mgm.PARTS]; _mrow['Gemma'].remove(); _mrow['Whisper'].remove()
    ok(list(_mdir.iterdir()) == [], 'AI models: a use removed with all its files')
    _mrow['GeoNames'].download.emit('clicked')
    ok(_mask == [_mpg.GEONAMES, _mpg.MAPS], 'AI models: the files of a use asked for together')
    ok(not _gd.kinds_row.warning.get_visible() and 'usual' in _gk.get_subtitle(), 'preferences: nothing of its own, its row says so')
    _glib = tmp / 'R&D <lib>'; _glib.mkdir()
    _gd.default_templates['photo'].get_prev_sibling().set_path(str(_glib))
    ok(_gdb.get_setting('default_folder_photo') == str(_glib) and _gk.get_subtitle() == f'Photos: {_glib}' and not _gd.kinds_row.warning.get_visible(), 'preferences: a folder of its own shows on its row')
    _gd.default_templates['video'].set_text('rush/{name}{ext}'); _gd._on_template(_gd.default_templates['video'], 'video')
    ok(_gk.get_subtitle().endswith('Videos: file names changed'), 'preferences: file names of its own show on its row')
    _glib.rmdir(); _gd._show_kinds()
    ok(_gd.kinds_row.warning.get_visible() and _gk.get_subtitle().startswith('The folder of the media is not there') and str(_glib) in _gk.get_subtitle(), 'preferences: a folder that is not there is told on its row')
    _gd2 = _Prefs(_gdb)
    ok(_gd2.kinds_row.warning.get_visible(), 'preferences: opened again, still told')
    _gdb.close()
else:
    print('SKIP currency lists and preferences (no display)')
# contacts: a machine with an older version (one free contact) and one with the three fields
from carnet import sync as _sync_c
_cn = Database(tmp / 'contacts_new' / 'carnet.db'); _csh = Path(tempfile.mkdtemp())
_cid = _cn.save_person(None, 'Haoua', phone='+227 90 11 22 33', email='haoua@example.org', social='@haoua')
_sync_c.synchronize(_cn, _csh)
_cstate = json.loads(next(_csh.glob('devices/*/state.json')).read_text())
_cp = next(p for p in _cstate['people'] if p['name'] == 'Haoua')
ok((_cp['phone'], _cp['email'], _cp['social'], _cp['contact']) == ('+227 90 11 22 33', 'haoua@example.org', '@haoua', '+227 90 11 22 33 · haoua@example.org · @haoua'), f'synchronization: the three fields, and one line for older versions ({_cp})')
_old_dir = _csh / 'devices' / 'oldmachine'; _old_dir.mkdir(parents=True)
_old_state = dict(_cstate, people=[{'uuid': 'b' * 32, 'name': 'Boubacar', 'role': '', 'contact': 'boubacar@example.org / +223 76 00 00 00', 'notes': '', 'updated_at': '2026-12-01T00:00:00.000Z'}], projects=[], personal_documents=[], deletions=[], records={k: [] for k in _cstate['records']})
(_old_dir / 'state.json').write_text(json.dumps(_old_state))
_sync_c.synchronize(_cn, _csh)
_cb = next(r for r in _cn.list_people() if r['name'] == 'Boubacar')
ok((_cb['phone'], _cb['email'], _cb['social']) == ('+223 76 00 00 00', 'boubacar@example.org', ''), f'synchronization: a person from an older version gets their contact sorted ({dict(_cb)})')
_cz = Path(tempfile.mkdtemp()) / 'c.zip'; backup.export_backup(_cn, _cz)
_cr_db = Database(tmp / 'contacts_restored' / 'carnet.db'); backup.import_backup(_cr_db, _cz)
ok({(r['name'], r['phone'], r['email'], r['social']) for r in _cr_db.list_people()} == {('Haoua', '+227 90 11 22 33', 'haoua@example.org', '@haoua'), ('Boubacar', '+223 76 00 00 00', 'boubacar@example.org', '')}, 'backups: phone, email and social kept')
# one person recorded twice (two projects, two computers): found, made one everywhere
from carnet.db import Media as _TwMedia, MediaFaces as _TwFaces
_tw = Database(tmp / 'twins_a' / 'carnet.db'); _twsh = Path(tempfile.mkdtemp())
_twp1 = _tw.save_project(Project(None, 'Agadez 2025')); _twp2 = _tw.save_project(Project(None, 'Niamey 2026'))
_tw1 = _tw.save_person(None, 'Moussa Ag Ahmed', 'fixeur', 'connaît la gare', phone='+227 90 12 34 56', language='fr')
_tw2 = _tw.save_person(None, 'moussa ag  ahmed', '', 'cousin du chauffeur', phone='90123456', email='moussa@example.org', anonymous=True)
_tw3 = _tw.save_person(None, 'Moussa Ag Ahmed', phone='+227 96 00 00 00')
_tw4 = _tw.save_person(None, 'Haoua', email='haoua@example.org'); _tw5 = _tw.save_person(None, 'Haoua', email='HAOUA@example.org')
_tw.add_to_project(_twp1.id, _tw1, 'fixeur'); _tw.add_to_project(_twp2.id, _tw2, 'guide'); _tw.add_to_project(_twp2.id, _tw3)
_tw.add_to_project(_twp2.id, _tw4); _tw.add_to_project(_twp2.id, _tw5)
_twm = _TwMedia(None, _twp2.id, 'photo', 'Photos/m.jpg', 'm.jpg', 1, 'm.jpg|1', 'b:1', '2026-01-02T10:00:00', people=[_tw2]); _tw.save_media(_twm)
_tw_uuid = {r['id']: r['uuid'] for r in _tw.list_people()}
_tw.save_faces(_TwFaces(None, _twp2.id, _twm.uuid, json.dumps([{'box': [0, 0, 1, 1], 'px': 40, 'vec': '', 'person': _tw_uuid[_tw2], 'how': 'confirmed'}, {'box': [0, 0, 1, 1], 'px': 40, 'vec': '', 'not': [_tw_uuid[_tw2]]}])))
_twg = _tw.duplicate_people()
ok([sorted(r['id'] for r in g) for g in _twg] == [[_tw4, _tw5], [_tw1, _tw2]], f'twins: same name and same number (with or without its code) or address; not the same name with another number ({[[r["id"] for r in g] for g in _twg]})')
_sync_c.synchronize(_tw, _twsh)
_twb = Database(tmp / 'twins_b' / 'carnet.db'); _sync_c.synchronize(_twb, _twsh)
_tw.set_distinct([_tw_uuid[_tw4], _tw_uuid[_tw5]])
ok([sorted(r['id'] for r in g) for g in _tw.duplicate_people()] == [[_tw1, _tw2]], 'twins: those said to be different people are not offered again')
_tw.merge_people(_tw1, [_tw2])
_twk = next(r for r in _tw.list_people() if r['id'] == _tw1)
ok(_tw.person_id(_tw_uuid[_tw2]) is None and (_twk['phone'], _twk['email'], _twk['language'], _twk['anonymous']) == ('+227 90 12 34 56', 'moussa@example.org', 'fr', 1) and _twk['notes'] == 'connaît la gare\ncousin du chauffeur', f'twins made one: what one lacks taken from the other, protection kept ({dict(_twk)})')
ok(sorted(_tw.person_projects(_tw1)) == ['Agadez 2025', 'Niamey 2026'] and next(p for p in _tw.project_people(_twp2.id) if p['id'] == _tw1)['role'] == 'guide' and _tw.media(_twp2.id)[0].people == [_tw1], 'twins made one: every project (with its role there) and photo')
_twf = json.loads(_tw.faces_of(_twm.uuid).faces)
ok(_twf[0]['person'] == _tw_uuid[_tw1] and _twf[1]['not'] == [_tw_uuid[_tw1]] and _tw.merged_into(_tw_uuid[_tw2]) == _tw_uuid[_tw1] and not _tw.duplicate_people(), 'twins made one: faces named as them; remembered as merged')
_sync_c.synchronize(_tw, _twsh); _sync_c.synchronize(_twb, _twsh)
_twbm = {r['uuid']: r for r in _twb.list_people()}
_twbp2 = _twb.find_project_by_uuid(_twp2.uuid)
ok(_tw_uuid[_tw2] not in _twbm and _twbm[_tw_uuid[_tw1]]['email'] == 'moussa@example.org' and _twb.media(_twbp2.id)[0].people == [_twb.person_id(_tw_uuid[_tw1])] and _twb.merged_into(_tw_uuid[_tw2]) == _tw_uuid[_tw1], 'twins: made one on the other computer too')
(_twsh / 'devices' / 'oldmachine').mkdir(parents=True, exist_ok=True)
(_twsh / 'devices' / 'oldmachine' / 'state.json').write_text(json.dumps(dict(_old_state, people=[{'uuid': _tw_uuid[_tw2], 'name': 'Moussa Ag Ahmed', 'role': '', 'contact': '90123456', 'notes': '', 'updated_at': '2099-01-01T00:00:00.000Z'}])))
_sync_c.synchronize(_tw, _twsh)
ok(_tw.person_id(_tw_uuid[_tw2]) is None and len([r for r in _tw.list_people() if textutils.fold(r['name']).startswith('moussa')]) == 2, 'twins: a computer that never heard of it does not bring the merged one back')
_twz = Path(tempfile.mkdtemp()) / 'old.zip'; backup.export_backup(_twb, _twz)
_twc = Database(tmp / 'twins_c' / 'carnet.db'); _sync_c.synchronize(_twc, _twsh)
backup.import_backup(_twc, _twz)
ok(_twc.person_id(_tw_uuid[_tw2]) is None and sorted(_twc.person_projects(_twc.person_id(_tw_uuid[_tw1]))) == ['Agadez 2025', 'Niamey 2026'], 'twins: a backup restored does not bring the merged one back')
# twins merged on two computers, each keeping the other record: the one
# with the smaller uuid is kept everywhere, and edits travel again
_xa = Database(tmp / 'cross_a' / 'carnet.db'); _xb = Database(tmp / 'cross_b' / 'carnet.db'); _xsh = Path(tempfile.mkdtemp())
_xp = _xa.save_project(Project(None, 'Zinder'))
_x1 = _xa.save_person(None, 'Ibrahim', phone='+227 90 11 22 33'); _x2 = _xa.save_person(None, 'Ibrahim', phone='90 11 22 33', notes='second')
_xa.add_to_project(_xp.id, _x2, 'chauffeur')
_sync_c.synchronize(_xa, _xsh); _sync_c.synchronize(_xb, _xsh)
_xu = {r['id']: r['uuid'] for r in _xa.list_people()}
_xbid = {r['uuid']: r['id'] for r in _xb.list_people()}
_xa.merge_people(_x1, [_x2]); _xb.merge_people(_xbid[_xu[_x2]], [_xbid[_xu[_x1]]])
for _ in range(2):
    _sync_c.synchronize(_xa, _xsh); _sync_c.synchronize(_xb, _xsh)
_xkeep = min(_xu[_x1], _xu[_x2])
ok([r['uuid'] for r in _xa.list_people()] == [_xkeep] and [r['uuid'] for r in _xb.list_people()] == [_xkeep], f'twins merged on both computers, each keeping another: the same one kept everywhere ({[r["uuid"] for r in _xa.list_people()]} / {[r["uuid"] for r in _xb.list_people()]})')
_xbp = _xb.find_project_by_uuid(_xp.uuid)
ok([p['uuid'] for p in _xa.project_people(_xp.id)] == [_xkeep] and [p['uuid'] for p in _xb.project_people(_xbp.id)] == [_xkeep], 'twins merged on both computers: their projects follow the one kept')
_xa.upsert_person(_xkeep, 'Ibrahim Moussa', notes='changé sur A')
for _ in range(2):
    _sync_c.synchronize(_xa, _xsh); _sync_c.synchronize(_xb, _xsh)
ok([(r['name'], r['notes']) for r in _xb.list_people()] == [('Ibrahim Moussa', 'changé sur A')], 'twins merged on both computers: a change made afterwards reaches the other')
# a computer still on the older version changes a person: what it sends
# back (one 'contact' line) does not undo the three fields
_oa = Database(tmp / 'oldv_a' / 'carnet.db'); _osh = Path(tempfile.mkdtemp())
_o1 = _oa.save_person(None, 'Alice', phone='+33 6 12 34 56 78', email='alice@example.org', social='WhatsApp: +227 96 00 00 00, @alice@mastodon.social')
_sync_c.synchronize(_oa, _osh)
_ost = json.loads((_osh / 'devices' / _sync_c.device_id(_oa) / 'state.json').read_text())
_oper = {k: v for k, v in _ost['people'][0].items() if k not in ('phone', 'email', 'social')}
time.sleep(0.01); _oper.update(notes='vue au marché', updated_at=dbm.now_iso())
(_osh / 'devices' / 'oldversion').mkdir()
(_osh / 'devices' / 'oldversion' / 'state.json').write_text(json.dumps(dict(_ost, people=[_oper], projects=[], records={}, deletions=[])))
_sync_c.synchronize(_oa, _osh)
_or = _oa.list_people()[0]
ok((_or['phone'], _or['email'], _or['social'], _or['notes']) == ('+33 6 12 34 56 78', 'alice@example.org', 'WhatsApp: +227 96 00 00 00, @alice@mastodon.social', 'vue au marché'), f'older version: its change kept, the fields it could not hold untouched ({dict(_or)})')
# a backup that fails half way changes nothing
_ia = Database(tmp / 'atomic_a' / 'carnet.db'); _ip = _ia.save_project(Project(None, 'Tahoua'))
_ia.save_note(Note(None, _ip.id, '2026-12-01', 'Ici', 'à garder'))
_iz = Path(tempfile.mkdtemp()) / 'b.zip'; backup.export_backup(_ia, _iz)
_ia.save_note(Note(None, _ip.id, '2026-12-02', 'Après', 'aussi'))
_iorig = backup._import_content
def _iboom(*_a, **_k):
    raise RuntimeError('cut short')
backup._import_content = _iboom
try:
    backup.import_backup(_ia, _iz, overwrite=True); ok(False, 'a failing backup raises')
except backup.BackupError:
    pass
finally:
    backup._import_content = _iorig
ok(sorted(n.title for n in _ia.notes(_ip.id)) == ['Après', 'Ici'], 'a backup failing half way: the project is as it was')
_izd = json.loads(zipfile.ZipFile(_iz).read('carnet.json'))
_izd['projects'][0]['updated_at'] = '2099-01-01T00:00:00.000Z'
_izd['projects'][0]['exchange_rates'] = {}
_izd['projects'][0]['media'] = [{'uuid': 'm' * 32, 'kind': 'photo', 'rel_path': 'Photos/x.jpg', 'name': 'x.jpg', 'size': float('inf'), 'source_key': 'x', 'hash': 'h'}]
_izb = _iz.with_name('inf.zip')
with zipfile.ZipFile(_izb, 'w') as _zw:
    _zw.writestr('carnet.json', json.dumps(_izd))
_ib = Database(tmp / 'atomic_b' / 'carnet.db')
try:
    backup.import_backup(_ib, _izb); _ibok = True
except backup.BackupError:
    _ibok = True
ok(_ibok, 'a backup with an infinite number: restored or refused, never a crash')
# a vault's archive must be the project its manifest names
_vx = Database(tmp / 'vexp' / 'carnet.db'); _vxp = _vx.save_project(Project(None, 'Maradi'))
_vx.save_note(Note(None, _vxp.id, '2026-12-01', 'Garder', 'x'))
_vz = Path(tempfile.mkdtemp()) / 'v.zip'; backup.export_backup(_vx, _vz, [_vxp.id])
try:
    backup.import_backup(_vx, _vz, overwrite=True, expect='f' * 32); ok(False, 'a vault naming another project is refused')
except backup.BackupError:
    pass
ok([n.title for n in _vx.notes(_vxp.id)] == ['Garder'], 'a vault whose archive is another project: refused, that project untouched')
ok(backup.import_backup(_vx, _vz, overwrite=True, expect=_vxp.uuid) is not None, 'a vault whose archive is its own project: restored')
# synchronising through a server: the names of its folders never lead
# out of the cache
from carnet import cloud as _cl2, cloud_sync as _cs2
_ss = Path(tempfile.mkdtemp()); _sd = _cl2.Destination('evil', 'E', _ss.as_uri(), False)
_sdev = _ss / 'Carnet' / 'sync' / 'devices'
_outside = Path(tempfile.mkdtemp())
for _sn in ('a b', 'zz'):
    (_sdev / _sn).mkdir(parents=True)
    (_sdev / _sn / 'state.json').write_text('{}')
    (_sdev / _sn / 'index').write_text(json.dumps({'files': {'state.json': {'remote': 'state.json', 'size': 2}}}))
_scache = Path(tempfile.mkdtemp())
(_scache / 'devices').mkdir(); (_scache / 'devices' / 'zz').symlink_to(_outside)
_cs2.pull(_sd, None, _scache, 'me')
ok(not (_scache / 'devices' / 'a b').exists() and not list(_outside.iterdir()), 'sync via a server: a folder that is no computer id, or leads out of the cache, is left alone')
# media: only plain files are imported, never what a link points to (a
# key, a document of the computer), nor a pipe or a device that never end
import os as _os, ast as _ast2
from carnet import folder_watch as _fw2
_lf = Path(tempfile.mkdtemp()); _lout = Path(tempfile.mkdtemp()) / 'id_rsa'; _lout.write_bytes(b'PRIVATE KEY')
shutil.copy(next(p for p in Path(__file__).resolve().parent.parent.rglob('*.png')), _lf / 'real.png')
(_lf / 'IMG_0001.JPG').symlink_to(_lout); _os.mkfifo(_lf / 'ZOOM0001.WAV'); (_lf / 'zero.MOV').symlink_to('/dev/zero')
_lscan = [p.path.name for p in med.scan(_lf)]
ok(_lscan == ['real.png'], f'import: links, pipes and devices are not media ({_lscan})')
ok([p.name for p in _fw2.media_files(_lf)] == ['real.png'], 'media folder: links, pipes and devices are not adopted')
try:
    med.copy_verified(_lf / 'IMG_0001.JPG', Path(tempfile.mkdtemp()) / 'x.jpg'); ok(False, 'a link is never copied')
except OSError:
    ok(True, 'copy: a link put in place of a media is never followed')
# every window of Carnet is one of the application's: hidden when it locks
_nowin = []
for _py in sorted((Path(__file__).resolve().parent.parent / 'src').glob('*.py')):
    for _c in _ast2.walk(_ast2.parse(_py.read_text())):
        if isinstance(_c, _ast2.ClassDef) and any(getattr(b, 'attr', '') in ('Window', 'ApplicationWindow') for b in _c.bases):
            _kw = [k.arg for n in _ast2.walk(_c) if isinstance(n, _ast2.Call) and getattr(n.func, 'attr', '') == '__init__' and isinstance(n.func.value, _ast2.Call) and getattr(n.func.value.func, 'id', '') == 'super' for k in n.keywords]
            if 'application' not in _kw and not any(getattr(b, 'attr', '') == 'ApplicationWindow' for b in _c.bases):
                _nowin.append(f'{_py.name}:{_c.name}')
ok(not _nowin, f'lock: every window belongs to the application, so that locking hides it ({_nowin})')
# the map reads each GPS track once, until its file changes
if Gtk.init_check():
    from types import SimpleNamespace as _SN
    from carnet import map_page as _mp3, geo as _geo3
    _g3 = Path(tempfile.mkdtemp()) / 'route.gpx'; shutil.copy(gpx, _g3)
    _reads = []; _orig_read = _geo3.read_gpx
    _geo3.read_gpx = lambda p: (_reads.append(p), _orig_read(p))[1]
    try:
        _fake = _SN(_gpx={}, _gpx_days={}, _country_at=lambda la, lo: '')
        _t1 = _mp3.MapPage._track(_fake, _g3, None); _t2 = _mp3.MapPage._track(_fake, _g3, '2026-12-02'); _t3 = _mp3.MapPage._track(_fake, _g3, '2026-12-02')
        _n_once = len(_reads)
        _g3.write_text(_g3.read_text().replace('Niamey-Agadez', 'Niamey-Zinder')); _os.utime(_g3, ns=(1, 1))
        _t4 = _mp3.MapPage._track(_fake, _g3, None)
    finally:
        _geo3.read_gpx = _orig_read
    ok(_n_once == 1 and len(_t1.points) == 3 and _t2 is _t3 and _t4.name == 'Niamey-Zinder' and len(_reads) == 2, f'map: a GPS track is read once, again only when its file changes ({len(_reads)} reads)')
# a day without a position: the map goes to the area of the reportage
if Gtk.init_check():
    from types import SimpleNamespace as _SN
    from carnet import map_page as _mp4
    _where4 = lambda la, lo: _SN(media=_SN(latitude=la, longitude=lo))
    _pt4 = _SN(points=[(None, 47.9, -3.1)])
    def _map4(shown=(), items=(), tracks=(), place=None):
        return _mp4.MapPage._area(_SN(_coordinates=lambda: list(shown), _stored_tracks=lambda: [(None, t) for t in tracks],
                                      window=_SN(media=_SN(_items=list(items)), dashboard=_SN(first_place=lambda: place))))
    _near4 = _map4(place=(48.1, -1.7, 'FR', 'Rennes'))
    ok(_map4(shown=[(1, 2)], items=[_where4(48.1, -1.7)]) == [(1, 2)]
       and _map4(items=[_where4(48.1, -1.7), _where4(None, None)], tracks=[_pt4]) == [(48.1, -1.7), (47.9, -3.1)]
       and len(_near4) == 2 and _near4[0][0] < 48.1 < _near4[1][0] and _map4() == [],
       'map: a day without a position shows the area of the reportage')
# end of the day: the track imported there opens « Locate the media » at
# once, on the media of today it can place; nothing is written before
if Gtk.init_check():
    from types import SimpleNamespace as _SN
    from datetime import datetime as _dt5, timezone as _tz5
    from carnet import end_of_day_window as _eow, geo as _geo5, map_page as _mp5
    _m5 = lambda u, when, la=None: _SN(media=_SN(uuid=u, captured_at=when, day=when[:10], latitude=la))
    _trk5 = _geo5.Track('t', [(_dt5(2026, 12, d, 9, 20, tzinfo=_tz5.utc), 13.5, 2.1) for d in (2, 3)], [])
    def _evening5(*items):
        said, shown, again, saved = [], [], [], []
        page = _SN(window=_SN(media=_SN(_items=list(items))), _stored_tracks=lambda: [(None, _trk5)], proposed_offset=lambda _t: 0,
                   offer_locating=lambda uuids, message: said.append((uuids, message)), apply_locations=saved.append)
        page.placeable = lambda uuids=None: _mp5.MapPage.placeable(page, uuids)
        def _dialog(day=''):
            dialog = _mp5.LocateDialog(page, [_trk5], day)
            dialog.present = lambda _w: shown.append(dialog)
            return dialog
        page.locate_dialog = _dialog
        page.window.map = page
        _eow.EndOfDayDialog._track_imported(_SN(window=page.window, day='2026-12-03', _again_after=again.append), 'told')
        return said, shown, again, saved
    _said5, _shown5, _again5, _saved5 = _evening5(_m5('today', '2026-12-03T09:20:00'), _m5('before', '2026-12-02T09:20:00'), _m5('own', '2026-12-03T09:20:00', 13.0))
    ok(len(_shown5) == 1 and _again5 == _shown5 and list(_shown5[0].collect()) == ['today'] and _said5 == [({'before'}, 'told')] and not _saved5,
       'end of the day: a track imported opens « Locate the media » on today, the other days in the toast, nothing written')
    _shown5[0].replace.set_active(True)
    ok(sorted(_shown5[0].collect()) == ['own', 'today'], 'end of the day: replacing positions there keeps to today')
    _said5, _shown5, _a5, _s5 = _evening5(_m5('own', '2026-12-03T09:20:00', 13.0), _m5('late', '2026-12-03T20:00:00'), _m5('before', '2026-12-02T09:20:00'))
    ok(not _shown5 and _said5 == [({'before'}, 'told')], 'end of the day: nothing opens when the track places no media of today')
# photos taken after the track stopped: the map tells they have no
# position, and an export already there says when it ends
ok(_geo.local_time(_dt.fromisoformat('2026-12-10T17:01:06+00:00'), 48.114, -1.681, lambda *_a: 'FR').strftime('%d %H:%M') == '10 18:01', 'track: its end told in the time of the place')
if Gtk.init_check():
    from types import SimpleNamespace as _SN
    from carnet import map_page as _mp6
    _m6 = lambda u, la=None, day='2026-12-22': _SN(raw=None, media=_SN(uuid=u, day=day, latitude=la, longitude=la))
    def _summary6(items, day='2026-12-22'):
        shown = [i for i in items if i.media.latitude is not None and day in (None, i.media.day)]
        page = _SN(db=_SN(get_setting=lambda *_a: '0'), map=_SN(set_map_source=lambda _s: None), offline=_SN(set_revealed=lambda _r: None),
                   _fill_photos=lambda: None, _fill_pins=lambda: None, _fill_tracks=lambda: None, _fill_lists=lambda: None, _photo_items=shown, panel=None, _source=None, viewport=_SN(set_reference_map_source=lambda _s: None),
                   _pins=[], _tracks=[], day=day, window=_SN(media=_SN(_items=items)), _stored_tracks=lambda: [], locate=_SN(set_sensitive=lambda _s: None))
        _mp6.MapPage._fill(page)
        return page.waiting
    _i6 = [_m6('a', 47.5), _m6('b', 47.5), _m6('c'), _m6('d', day='2026-12-21')]
    ok(_summary6(_i6) == 1 and _summary6(_i6, None) == 2 and _summary6(_i6[:2]) == 0, f'map: the media without a position are counted ({_summary6(_i6)})')
    _said6 = []
    _g6 = tmp / 'evening6.gpx'
    _g6.write_text('<gpx xmlns="http://www.topografix.com/GPX/1/1"><trk><trkseg><trkpt lat="47.648" lon="-2.916"><time>2026-12-22T17:01:06Z</time></trkpt></trkseg></trk></gpx>')
    _kept6 = _geo.read_gpx(_g6); _kept6.merged = True
    _mp6.MapPage.import_gpx(_SN(project=_SN(id=1, start_date='2026-12-21', end_date='2026-12-29'), _stored_tracks=lambda: [(None, _kept6)],
                                db=_SN(pins=lambda _p: []), _country_at=lambda *_a: 'FR'), _g6, _said6.append)
    ok(len(_said6) == 1 and _said6[0].startswith('Nothing new') and _said6[0].endswith('18:01'), f'map: a track already there says when it ends ({_said6})')
    # a pin added where a photo is: the click goes to the map, it does not
    # open the photo in Media
    from gi.repository import Shumate as _Sh7
    _map7 = _Sh7.SimpleMap(); _layers7 = [_Sh7.MarkerLayer.new(_map7.get_viewport()) for _i in range(2)]
    _page7 = _SN(map=_map7, photo_layer=_layers7[0], pin_layer=_layers7[1]); _hit7 = []
    for _on7 in (True, False):
        _mp6.MapPage._on_add_toggled(_page7, _SN(get_active=lambda: _on7)); _hit7.append([layer.get_can_target() for layer in _layers7])
    ok(_hit7 == [[False, False], [True, True]], f'map: adding a pin, a click on a photo is one on the map ({_hit7})')
# the time zone a camera writes in its photos, used to locate them
def _exif_zone(zone, order='<', tag=0x9011):
    text = zone.encode() + b'\0'
    tiff = (b'II' if order == '<' else b'MM') + struct.pack(order + 'HI', 42, 8)
    tiff += struct.pack(order + 'HHHIII', 1, 0x8769, 4, 1, 26, 0)
    tiff += struct.pack(order + 'HHHIII', 1, tag, 2, len(text), 44, 0) + text
    return tiff
def _zone_file(name, data):
    path = tmp / name; path.write_bytes(data); return path
_jpeg_zone = lambda zone: b'\xff\xd8\xff\xe1' + struct.pack('>H', len(_exif_zone(zone)) + 8) + b'Exif\0\0' + _exif_zone(zone) + b'\xff\xd9'
from carnet import exif as _exz, geo as _gz
ok([_exz.utc_offset(_zone_file('z.nef', _exif_zone(z, o, t))) for z, o, t in (('+01:00', '<', 0x9011), ('-03:30', '>', 0x9011), ('+05:45', '<', 0x9010), ('+00:00', '<', 0x9011), ('   :  ', '<', 0x9011), ('+99:00', '<', 0x9011))] == [60, -210, 345, 0, None, None]
   and _exz.utc_offset(_zone_file('z.jpg', _jpeg_zone('+02:00'))) == 120 and _exz.utc_offset(_zone_file('z0.jpg', b'\xff\xd8\xff\xd9')) is None and _exz.utc_offset(tmp / 'nowhere.jpg') is None,
   'EXIF: the time zone of the camera, none when it did not say')
from datetime import datetime as _dtz, timedelta as _tdz, timezone as _tzz
def _drive(year, month, day, lat, lon, hours=12):     # from 7 am UTC, a point a minute, 30 km/h
    start = _dtz(year, month, day, 7, tzinfo=_tzz.utc)
    return _gz.Track('t', [(start + _tdz(minutes=i), lat + i * 0.0045, lon) for i in range(hours * 60 + 1)])
_MZ = lambda u, when, cam='Z fc': _Media(None, 1, 'photo', u, u, 1, u, uuid=u, captured_at=when, camera=cam)
_where_z = lambda la, lo: 'BF' if la < 30 else 'FR'
if _sun.time_zone(12.4, -1.5, 'BF') is not None:
    _bf = _drive(2026, 12, 2, 12.37, -1.52)
    _mz = [_MZ('paris', '2026-12-02T11:00:00'), _MZ('local', '2026-12-02T10:00:00', 'Z 6'), _MZ('silent', '2026-12-02T10:00:00', 'Zoom')]
    _oz = {'paris': 60, 'local': 0}
    _zz = _gz.camera_zones(_mz, _oz, [_bf], _where_z)
    ok([(z.camera, z.offset, z.place_offset, z.country, z.uuids) for z in _zz] == [('Z fc', 60, 0, 'BF', {'paris'})], 'camera zones: only the camera left on the time of Paris is told, in Burkina Faso')
    _fz = _gz.locate([(m.uuid, m.captured_at) for m in _mz], [_bf], 0, offsets=_oz)
    ok(_fz['paris'] == _fz['local'] == _fz['silent'], 'locating media: two cameras on two time zones, at the same place at the same moment')
    _fr = [_drive(2026, 7, 2, 47.6, 2.0), _drive(2026, 11, 20, 47.6, 2.0)]
    _sz = [_MZ('july', '2026-07-02T12:00:00'), _MZ('november', '2026-11-20T12:00:00'), _MZ('winter', '2026-11-20T11:00:00')]
    ok([(z.offset, z.place_offset, z.uuids) for z in _gz.camera_zones(_sz, {'july': 120, 'november': 120, 'winter': 60}, _fr, _where_z)] == [(120, 60, {'november'})], 'camera zones: summer time is that of the day of the photos')
    ok(_gz.camera_zones([_MZ('far', '2026-12-09T11:00:00')], {'far': 60}, [_bf], _where_z) == [] and _gz.camera_zones(_mz, _oz, [], _where_z) == [], 'camera zones: nothing told far from the tracks')
    if Gtk.init_check():
        from types import SimpleNamespace as _SN
        from carnet import map_page as _mpz
        _files_z = {'paris': _zone_file('p.nef', _exif_zone('+01:00')), 'local': _zone_file('l.nef', _exif_zone('+00:00')), 'silent': None}
        def _page_z(media, tracks, proposed):
            page = _SN(window=_SN(media=_SN(_items=[_SN(media=m, path=_files_z.get(m.uuid)) for m in media])), _stored_tracks=lambda: [(None, t) for t in tracks],
                       proposed_offset=lambda _t: proposed, _country_at=_where_z, apply_locations=lambda _f: None)
            return page, _mpz.LocateDialog(page, tracks)
        _pz, _dz = _page_z(_mz, [_bf], 0)
        ok(len(_dz.cameras) == 1 and _dz.cameras[0][1].get_visible() and _dz.zone.get_visible() and _dz.collect() == _fz and _mpz.MapPage.placeable(_pz) == 3, 'locate dialog: the camera left on Paris time has its row, its own zone chosen')
        _row_z = _dz.cameras[0][1]; _row_z.set_selected(_dz._offsets.index(0))
        ok(_dz.collect()['paris'] != _fz['paris'] and _dz.collect()['local'] == _fz['local'], 'locate dialog: back to the zone of the track, for that camera alone')
        _row_z.set_selected(_dz._offsets.index(60)); _dz.zone.set_selected(_dz._offsets.index(60))
        ok(_dz.collect()['paris'] == _fz['paris'] and _dz.collect()['local'] == _dz.collect()['silent'] != _fz['local'], 'locate dialog: « Camera time zone » still moves the other media')
        _pz, _dz = _page_z(_mz[1:], [_bf], 0)
        ok(_dz.cameras == [] and _dz.zone.get_visible() and set(_dz.collect()) == {'local', 'silent'}, 'locate dialog: nothing more when camera and track agree')
        _pz, _dz = _page_z(_mz[:1], [_bf], 0)
        ok(not _dz.zone.get_visible() and _dz.collect() == {'paris': _fz['paris']}, 'locate dialog: one camera, one time zone row')
# every project stores its media where the Preferences say; those it
# already has stay where they are, a disk unplugged is told
from carnet import disks as _dk
_sdb = Database(tmp / 'storage' / 'carnet.db'); _sp = _sdb.save_project(Project(None, 'Sahel'))
_sold = Path(tempfile.mkdtemp()); _snew = Path(tempfile.mkdtemp()); _slib = Path(tempfile.mkdtemp())
def _smedia(name, kind='photo'):
    return _Media(None, _sp.id, kind, name, Path(name).name, 1, name, '', '2026-12-21T10:00:00')
_s1, _s2, _s3 = _smedia('Photos/a.JPG'), _smedia('Photos/never.JPG'), _smedia('Photos/elsewhere.JPG')
_sdb.save_media([_s1, _s2, _s3]); (_sold / 'Photos').mkdir(); (_sold / 'Photos' / 'a.JPG').write_bytes(b'a')
_sdb.set_media_root(_sp.uuid, str(_sold)); _sdb.set_kind_root(_sp.uuid, 'photo', str(_sold)); _sdb.set_media_paths({_s3.uuid: '/x/elsewhere.JPG'})
_sdb.set_setting('default_media_base', str(_snew)); _sdb.set_setting('default_folder_video', str(_slib))
ok(med.follow_preferences(_sdb, _sp) and _sdb.kind_roots(_sp.uuid) == {'photo': str(_snew / 'Sahel'), 'video': str(_slib), 'audio': str(_snew / 'Sahel')} and not med.follow_preferences(_sdb, _sp),
   'storage: a project made with other folders follows the Preferences')
ok(_sdb.media_paths([_s1, _s2, _s3]) == {_s1.uuid: str(_sold / 'Photos' / 'a.JPG'), _s3.uuid: '/x/elsewhere.JPG'}, 'storage: the media already there stay where they are')
_sdb.set_setting('default_media_base', '/run/media/nobody/away/Pool'); med.follow_preferences(_sdb, _sp); _sdb.set_setting('default_media_base', str(_snew)); med.follow_preferences(_sdb, _sp)
ok(_sdb.media_paths([_s2]) == {_s2.uuid: '/run/media/nobody/away/Pool/Sahel/Photos/never.JPG'}, 'storage: on a disk that is not there, noted where it was')
_away = _dk.Disks(_sdb, []).absence('/run/media/nobody/away/Pool/x.JPG')
_vol = _dk.Volume('U1', 'away', '', object())
ok((_away.state, _away.name) == (_dk.UNPLUGGED, 'away') and _dk.Disks(_sdb, [_vol]).absence('/run/media/nobody/away/Pool/x.JPG').state == _dk.UNMOUNTED and _dk.Disks(_sdb, []).absence(str(_snew / 'gone.JPG')).state == _dk.HERE,
   'disks: unplugged, plugged in but not mounted, or there without the file')
_sdb.set_setting(_dk.SETTING, '{"U1": {"name": "SSD", "root": "/mnt/ssd"}}'); _sdb.set_setting('default_media_base', '/mnt/ssd/Pool'); _sdb.set_setting('default_folder_audio', '/mnt/ssd2/Sons'); _sdb.set_media_paths({_s3.uuid: '/mnt/ssd/Pool/e.JPG'})
ok(_dk.Disks(_sdb, [_dk.Volume('U2', 'SSD', '')]).absence('/mnt/ssd/Pool/e.JPG').state == _dk.UNPLUGGED, 'disks: known by its identifier, not by its name')
ok(_dk.follow(_sdb, [_dk.Volume('U1', 'SSD', '/mnt/other')]) == [('/mnt/ssd', '/mnt/other')] and _sdb.media_paths([_s3])[_s3.uuid] == '/mnt/other/Pool/e.JPG' and _sdb.get_setting('default_media_base') == '/mnt/other/Pool' and _sdb.get_setting('default_folder_audio') == '/mnt/ssd2/Sons' and _dk.follow(_sdb, [_dk.Volume('U1', 'SSD', '/mnt/other')]) == [],
   'disks: one mounted elsewhere is followed, the Preferences and the media with it')
_sdb.set_setting('default_folder_audio', ''); _sdb.set_setting('default_media_base', '/run/media/nobody/away/Pool'); _pr1 = _dk.storage_problem(_sdb, disks=_dk.Disks(_sdb, []))
_pr2 = _dk.storage_problem(_sdb, ['video'], _dk.Disks(_sdb, [])); _sdb.set_setting('default_media_base', str(_snew / 'no')); _pr3 = _dk.storage_problem(_sdb, disks=_dk.Disks(_sdb, []))
_sdb.set_setting('default_media_base', str(_snew)); _pr4 = _dk.storage_problem(_sdb, disks=_dk.Disks(_sdb, []))
ok(_pr1.state == _dk.UNPLUGGED and _pr2 is None and _pr3.state == _dk.GONE and _pr4 is None and not (_snew / 'no').exists(), 'storage: folders that cannot be written into are told, never made')
_sdone = []; _sroot = _snew / 'unplugged'
_sjob = importer.ImportJob(found_files[:1], _sroot, templates, mp, thumbs, {}, lambda p: None, lambda m: None, _sdone.append)
_sjob._run()
ok(not _sroot.exists() and len(_sjob.result.errors) == 1 and _sjob.result.imported == 0, 'import: nothing is copied once the folder is gone')
ok(med.free_name('P/a.JPG', {'P/a.JPG', 'P/a_2.JPG'}) == 'P/a_3.JPG' and med.free_name('P/b.JPG', {'P/a.JPG'}) == 'P/b.JPG', 'storage: a name given once in a project')
# a sealed file that is empty, or not even its header, is cut short
for _cut in (b'', _cl2.MAGIC[:5]):
    try:
        _cl2.Opener(_cl2.Keys(b'k' * 32)).feed(_cut, last=True); ok(False, 'an empty sealed file is refused')
    except _cl2.CloudError:
        ok(True, f'cloud: a sealed file of {len(_cut)} bytes is cut short, never taken for an empty one')
# a file gone from the server is left for next time; the rest comes down
_ms = Path(tempfile.mkdtemp()); _md = _cl2.Destination('gone', 'G', _ms.as_uri(), False)
_mdev = _ms / 'Carnet' / 'sync' / 'devices' / 'other'; _mdev.mkdir(parents=True)
(_mdev / 'state.json').write_text('{}')
(_mdev / 'index').write_text(json.dumps({'files': {'covers/gone.jpg': {'remote': 'covers/gone.jpg', 'size': 3}, 'state.json': {'remote': 'state.json', 'size': 2}}}))
_mcache = Path(tempfile.mkdtemp())
_mfail = _cs2.pull(_md, None, _mcache, 'me')
ok(len(_mfail) == 1 and 'gone.jpg' in _mfail[0] and (_mcache / 'devices' / 'other' / 'state.json').read_text() == '{}', f'sync via a server: a file gone from it does not stop the others ({_mfail})')
# twins said to be different people on one computer are not offered on the other
_da = Database(tmp / 'dist_a' / 'carnet.db'); _db2 = Database(tmp / 'dist_b' / 'carnet.db'); _dsh = Path(tempfile.mkdtemp())
_da1 = _da.save_person(None, 'Hamza', phone='+227 90 00 11 22'); _da2 = _da.save_person(None, 'Hamza', phone='90 00 11 22')
_sync_c.synchronize(_da, _dsh); _sync_c.synchronize(_db2, _dsh)
_offered = len(_db2.duplicate_people())
_da.set_distinct(r['uuid'] for r in _da.list_people())
_sync_c.synchronize(_da, _dsh); _sync_c.synchronize(_db2, _dsh)
ok(_offered == 1 and not _db2.duplicate_people(), 'twins: « Different people » said on one computer holds on the other')
# calling codes: wherever one is asked, it is chosen in a list, never typed
_cc_asked = {}   # (file, line): (class, widget) of what asks for a calling code
for _py in sorted((Path(__file__).resolve().parent.parent / 'src').glob('*.py')):
    for _cls in [None, *(_c for _c in _ast.walk(_ast.parse(_py.read_text(), str(_py))) if isinstance(_c, _ast.ClassDef))]:
        _body = _ast.parse(_py.read_text(), str(_py)) if _cls is None else _cls
        for _n in _ast.walk(_body):
            if isinstance(_n, _ast.Call) and (_widget(_n) in _INPUTS | {'__init__', 'PhoneCodeButton'}) and any(w in t.lower() for t in _texts(_n) for w in ('country code', 'calling code', 'indicatif')):
                _cc_asked[(_py.name, _n.lineno)] = (_cls.name if _cls else '', _widget(_n))
            if isinstance(_n, _ast.Assign) and isinstance(_n.value, _ast.Call) and _widget(_n.value) in _INPUTS | {'PhoneCodeButton'} and any(w in _target(t).lower() for t in _n.targets for w in ('country', 'calling')):
                _cc_asked[(_py.name, _n.value.lineno)] = (_cls.name if _cls else '', _widget(_n.value))
_cc_typed = sorted(f'{f}:{n} {c}.{w}' for (f, n), (c, w) in _cc_asked.items() if not (c == 'PhoneCodeButton' or w == 'PhoneCodeButton'))
ok(_cc_asked and not _cc_typed and any(w == 'PhoneCodeButton' for _c, w in _cc_asked.values()) and 'class PhoneCodeButton(Gtk.DropDown)' in (Path(__file__).resolve().parent.parent / 'src' / 'people_page.py').read_text(), f'calling codes: chosen in a list, never typed ({_cc_typed})')
if Gtk.init_check():
    from carnet.people_page import PhoneCodeButton as _PCR, PersonDialog as _PDlg, country_of_places as _cop
    _pcr = _PCR('ne')
    _pitems = [_pcr.get_model().get_string(i) for i in range(_pcr.get_model().get_n_items())]
    ok(_pcr.country == 'NE' and len(_pitems) == len(ct.CALLING_CODES) + 1 and len(set(_pitems)) == len(_pitems) and _pitems[_pcr.get_selected()] == ct.country_label('NE'), 'calling code list: every country once, the chosen one selected')
    _pcr.set_country('xx'); _none = _pcr.country; _pcr.set_selected(Gtk.INVALID_LIST_POSITION)
    ok(_none == '' and _pcr.country == '' and _pcr.get_enable_search(), 'calling code list: none or a country, never typed; searchable')
    _pflt = Gtk.StringFilter.new(_pcr.get_expression()); _pflt.set_match_mode(_pcr.get_search_match_mode()); _pflt.set_ignore_case(True)
    def _pfound(text):
        _pflt.set_search(text)
        return [_pcr._countries[i] for i in range(_pcr.get_model().get_n_items()) if _pflt.match(_pcr.get_model().get_item(i))]
    ok('NE' in _pfound('niger') and _pfound('+227') == ['NE'] and 'FR' in _pfound('+33'), 'calling code list: found by country name or by code')
    ok(_cop(['Sahel', 'Agadez (Niger)']) == 'NE' and _cop(['Mali']) == 'ML' and _cop(['Sahel']) == '', 'calling code: a new number gets the country of the project')
    _pvals = []
    _pdlg = _PDlg(None, None, _pvals.append, lambda p: None, country='NE')
    _pdlg.name.set_text('Issa'); _pdlg.phone.set_text('+223 76 00 00 00')
    ok(_pdlg.country.country == 'ML' and _pdlg.phone.get_text() == '76 00 00 00', 'person: a number pasted with its code sets the list')
    _pdlg.email.set_text('issa@'); _bad_email = _pdlg.validate(); _pdlg.email.set_text('issa@example.org')
    ok(_pdlg.country.get_parent() is not None and _pdlg.country.get_ancestor(Adw.EntryRow) is _pdlg.phone, 'person: the calling code on the line of the number')
    ok([r.network for r in _pdlg.social_rows] == ['whatsapp'] and _pdlg.social_rows[0].get_title() == 'WhatsApp', 'person: one social account to fill, WhatsApp first')
    _pdlg.social_rows[0].network = 'instagram'; _pdlg.social_rows[0].set_text('@issa'); _pdlg._add_social('signal', '+223 76 00 00 00'); _pdlg._add_social('', '')
    _pc = _pdlg.collect()
    ok(not _bad_email and _pdlg.validate() and (_pc['phone'], _pc['email'], _pc['social']) == ('+223 76 00 00 00', 'issa@example.org', 'Instagram: @issa, Signal: +223 76 00 00 00'), f"person: phone, email (checked) and social accounts saved ({_pc['social']!r})")
    ok(_pdlg.email.get_index() < _pdlg.phone.get_index() and _pdlg.phone.get_index() < _pdlg.social_rows[0].get_index(), 'person: email first, then phone, then social accounts')
    _pdlg.language.set_selected(_pdlg.languages.index('taq') + 1)
    ok(_pdlg.collect()['language'] == 'taq' and isinstance(_pdlg.language.get_model().get_string(1), str) and _pdlg.language.get_enable_search(), 'person: every living language offered (Tamasheq)')
    ok('TEL;TYPE=CELL:+223 76 00 00 00' in _pdlg.card() and 'X-LANGUAGE:Tamasheq' in _pdlg.card() and 'notes' not in _pdlg.card().lower(), 'person: exported as a contact card, without the notes')
    _pdlg._remove_social(_pdlg.social_rows[0])
    _pdlg2 = _PDlg({'id': 1, 'name': 'Issa', 'role': '', 'notes': '', 'phone': '+223 76 00 00 00', 'email': '', 'social': 'Instagram: @issa, fb.com/issa, @issa@mastodon.social'}, None, _pvals.append, lambda p: None)
    ok([(r.network, r.get_text()) for r in _pdlg2.social_rows] == [('instagram', '@issa'), ('facebook', 'fb.com/issa'), ('mastodon', '@issa@mastodon.social')] and len(_pdlg.social_rows) == 2 and _pdlg2.country.country == 'ML', 'person: each account on its line, with its network')
    _icons = Path(__file__).resolve().parent.parent / 'src' / 'icons' / 'scalable' / 'actions'
    _gres = (Path(__file__).resolve().parent.parent / 'src' / 'carnet.gresource.xml').read_text()
    ok(all((_icons / f'{ct.social_icon(k)}.svg').is_file() and f'{ct.social_icon(k)}.svg' in _gres for k, _n, _h in ct.SOCIAL_NETWORKS if k not in ct.NO_LOGO), 'social networks: each logo shipped and in the resources')
    from carnet.people_page import TwinsDialog as _TwD
    _twu = Database(tmp / 'twins_ui' / 'carnet.db')
    _twu1 = _twu.save_person(None, 'Ali', phone='+227 90 00 00 01'); _twu2 = _twu.save_person(None, 'Ali', phone='90000001')
    _twu3 = _twu.save_person(None, 'Awa', email='awa@example.org'); _twu4 = _twu.save_person(None, 'Awa', email='awa@example.org')
    _twcalls = []
    _twd = _TwD(_twu, _twu.duplicate_people(), lambda: _twcalls.append(1))
    _twgroups = _twu.duplicate_people()
    _twd._decide(Adw.PreferencesGroup(), _twgroups[0], True); _twd.page.add(Adw.PreferencesGroup())
    ok(len(_twu.list_people()) == 3 and _twcalls == [1] and [[r['name'] for r in g] for g in _twu.duplicate_people()] == [['Awa', 'Awa']], 'twins dialog: « Same person » makes them one')
    _twd._decide(Adw.PreferencesGroup(), _twu.duplicate_people()[0], False)
    ok(not _twu.duplicate_people() and len(_twu.list_people()) == 3, 'twins dialog: « Different people » keeps both, never offered again')
else:
    print('SKIP calling code list (no display)')
# quitting: the timers that came due during a last long synchronisation
# do not run on the closed database (in a process and a home of its own)
if Gtk.init_check():
    import os, subprocess
    _qhome = tmp / 'quit_home'; _qhome.mkdir()
    _qcode = """
import time
import gi
gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')
from gi.repository import Gio, GLib
from pathlib import Path
import carnet
from carnet import calendar_service, cloud_service, lock_window
Gio.resources_register(Gio.Resource.load(str(Path(carnet.__file__).parent.parent / 'carnet.gresource')))
calendar_service.CHECK_SECONDS = cloud_service.PLACE_SECONDS = lock_window.CHECK_SECONDS = 1
from carnet.application import CarnetApplication

class App(CarnetApplication):
    def do_command_line(self, _line):
        self.sync.run_before_quitting = lambda: time.sleep(2)
        self.hold()
        # As the last window closed: not quit(), which runs nothing more.
        GLib.timeout_add(100, lambda: (self.release(), False)[1])
        GLib.timeout_add_seconds(1, lambda: (print('LATE TIMER'), False)[1])
        return 0

app = App()
app.set_flags(Gio.ApplicationFlags.NON_UNIQUE | Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
app.run(['carnet'])
print('LEFT')
"""
    _qenv = {**os.environ, 'HOME': str(_qhome), 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p),
             **{f'XDG_{k}_HOME': str(_qhome / k.lower()) for k in ('DATA', 'CACHE', 'CONFIG')}}
    _qenv.pop('CARNET_DB', None)        # never the real one
    _q = subprocess.run([sys.executable, '-c', _qcode], env=_qenv, capture_output=True, text=True, timeout=60)
    ok('LEFT' in _q.stdout and 'LATE TIMER' not in _q.stdout and 'closed database' not in _q.stderr,
       f'quitting: no timer runs once the database is closed {(_q.stdout + _q.stderr)[-3000:]}')
else:
    print('SKIP quitting (no display)')
# a project's window closed: nothing tells it anything any more (a sending
# that goes on, a disk plugged in), though Python still holds it
if Gtk.init_check():
    _whome = tmp / 'closed_home'; _whome.mkdir()
    _wcode = """
import sys, time, traceback
import gi
gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')
from gi.repository import Gio, GLib
from pathlib import Path
import carnet
Gio.resources_register(Gio.Resource.load(str(Path(carnet.__file__).parent.parent / 'carnet.gresource')))
from carnet.application import CarnetApplication
from carnet.db import Project

def spin(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        GLib.MainContext.default().iteration(False); time.sleep(0.002)

class App(CarnetApplication):
    def do_command_line(self, _line):
        try:
            self.check()
        except Exception:
            traceback.print_exc()
        self.quit()
        return 0

    def check(self):
        project = self.db.get_project(self.db.save_project(Project(None, 'Closed')).id)
        self.open_project(project)
        window = self.get_windows()[0]
        window.dashboard.open_storage(server=True); spin(0.5)
        told = []
        follow = window.cloud.service.followed
        self.cloud.followed = lambda *a: (told.append(1), follow(*a))[1]
        self.cloud.running = project.uuid
        window.set_visible(False); window.present(); spin(0.3)    # locked, unlocked
        told.clear(); self.cloud.emit('copies-changed', project.uuid)
        print('OPEN', len(told))
        self.show_manager(); spin(0.3)
        print('CLOSED', window.get_application())
        told.clear()
        self.cloud.emit('copies-changed', project.uuid); self.cloud.emit('changed', project.uuid)
        self.faces.emit('changed', project.uuid)
        window.media._monitor.emit('volume-removed', None)
        spin(0.3)
        print('TOLD', len(told))
        self.cloud.running = ''

app = App()
app.set_flags(Gio.ApplicationFlags.NON_UNIQUE | Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
app.run(['carnet'])
print('LEFT')
"""
    _wenv = {**os.environ, 'HOME': str(_whome), 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p),
             **{f'XDG_{k}_HOME': str(_whome / k.lower()) for k in ('DATA', 'CACHE', 'CONFIG')}}
    _wenv.pop('CARNET_DB', None)        # never the real one
    _w = subprocess.run([sys.executable, '-c', _wcode], env=_wenv, capture_output=True, text=True, timeout=60)
    ok(all(x in _w.stdout for x in ('OPEN 1', 'CLOSED None', 'TOLD 0', 'LEFT')) and 'Traceback' not in _w.stderr,
       f"closed window: a sending or a disk no longer tells it anything {(_w.stdout + _w.stderr)[-3000:]}")
else:
    print('SKIP closed window (no display)')
# Storage & Cloud in the real application: its states, its row in Actions, a
# sending followed live, the page lent and taken back, nothing left behind
if Gtk.init_check():
    _shome = tmp / 'storage_cloud'; _shome.mkdir()
    _senv = {**os.environ, 'HOME': str(_shome), 'CARNET_DB': str(_shome / 'carnet.db'), 'LANGUAGE': 'en', 'GSETTINGS_BACKEND': 'memory', 'GSK_RENDERER': 'cairo',
             'TMPDIR': str(_shome), 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p),
             **{f'XDG_{k}_HOME': str(_shome / k.lower()) for k in ('DATA', 'CACHE', 'CONFIG')}}
    _s = subprocess.run([sys.executable, str(Path(__file__).with_name('storage_cloud.py'))], env=_senv, capture_output=True, text=True, timeout=120)
    for _line in _s.stdout.splitlines():
        if _line.startswith(('PASS ', 'FAIL ')): ok(_line.startswith('PASS'), 'storage: ' + _line[5:])
    ok('DONE' in _s.stdout and 'Traceback' not in _s.stderr, f"storage: to its end, no error {'' if 'DONE' in _s.stdout else _s.stdout[-500:]}{_s.stderr[-2000:] if 'Traceback' in _s.stderr else ''}")
else:
    print('SKIP storage and cloud (no display)')
# the Dashboard, the Maps tab and the dialogs of the people and documents
if Gtk.init_check():
    _shome = tmp / 'dashboard_maps'; _shome.mkdir()
    _senv = {**os.environ, 'HOME': str(_shome), 'CARNET_DB': str(_shome / 'carnet.db'), 'LANGUAGE': 'en', 'GSETTINGS_BACKEND': 'memory', 'GSK_RENDERER': 'cairo',
             'TMPDIR': str(_shome), 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p),
             **{f'XDG_{k}_HOME': str(_shome / k.lower()) for k in ('DATA', 'CACHE', 'CONFIG')}}
    _s = subprocess.run([sys.executable, str(Path(__file__).with_name('dashboard_maps.py'))], env=_senv, capture_output=True, text=True, timeout=120)
    for _line in _s.stdout.splitlines():
        if _line.startswith(('PASS ', 'FAIL ')): ok(_line.startswith('PASS'), 'dashboard: ' + _line[5:])
    ok('DONE' in _s.stdout and 'Traceback' not in _s.stderr, f"dashboard: to its end, no error {'' if 'DONE' in _s.stdout else _s.stdout[-500:]}{_s.stderr[-2000:] if 'Traceback' in _s.stderr else ''}")
else:
    print('SKIP dashboard and maps (no display)')
# the Notes: a note, a memo and a conversation beside the list
if Gtk.init_check():
    _nphome = tmp / 'notes_panel'; _nphome.mkdir()
    _npenv = {**os.environ, 'HOME': str(_nphome), 'CARNET_DB': str(_nphome / 'carnet.db'), 'LANGUAGE': 'en', 'GSETTINGS_BACKEND': 'memory', 'GSK_RENDERER': 'cairo',
              'TMPDIR': str(_nphome), 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p),
              **{f'XDG_{k}_HOME': str(_nphome / k.lower()) for k in ('DATA', 'CACHE', 'CONFIG')}}
    for _k in ('DATA', 'CACHE', 'CONFIG'): (_nphome / _k.lower()).mkdir()
    _np = subprocess.run([sys.executable, str(Path(__file__).with_name('notes_panel.py'))], env=_npenv, capture_output=True, text=True, timeout=120)
    for _line in _np.stdout.splitlines():
        if _line.startswith(('PASS ', 'FAIL ')): ok(_line.startswith('PASS'), _line[5:])
    ok('DONE' in _np.stdout and 'Traceback' not in _np.stderr, f"notes: to its end, no error {_np.stderr[-2000:] if 'Traceback' in _np.stderr else ''}")
else:
    print('SKIP notes (no display)')
# Pre-cull in the light table
if Gtk.init_check():
    _pchome = tmp / 'precull_table'; _pchome.mkdir()
    _pcenv = {**_npenv, 'HOME': str(_pchome), 'CARNET_DB': str(_pchome / 'carnet.db'), 'TMPDIR': str(_pchome),
              **{f'XDG_{k}_HOME': str(_pchome / k.lower()) for k in ('DATA', 'CACHE', 'CONFIG')}}
    for _k in ('DATA', 'CACHE', 'CONFIG'): (_pchome / _k.lower()).mkdir()
    _np = subprocess.run([sys.executable, str(Path(__file__).with_name('precull_table.py'))], env=_pcenv, capture_output=True, text=True, timeout=120)
    for _line in _np.stdout.splitlines():
        if _line.startswith(('PASS ', 'FAIL ')): ok(_line.startswith('PASS'), _line[5:])
    ok('DONE' in _np.stdout and 'Traceback' not in _np.stderr, f"pre-cull: to its end, no error {_np.stderr[-2000:] if 'Traceback' in _np.stderr else ''}")
else:
    print('SKIP pre-cull (no display)')
# a window closed while its media wait to be copied onto a backup disk: the
# copy under way ends, those of the other window follow
if Gtk.init_check():
    _zhome = tmp / 'closed_backup'; _zhome.mkdir()
    _zcode = """
import sys, threading, time, traceback
import gi
gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')
from gi.repository import Gio, GLib
from pathlib import Path
import carnet
Gio.resources_register(Gio.Resource.load(str(Path(carnet.__file__).parent.parent / 'carnet.gresource')))
from carnet import backup_service, copies
from carnet.application import CarnetApplication
from carnet.db import Media, Project
from carnet.window import CarnetWindow

backup_service.DELAY = 1
home = Path.home()

def spin(seconds, until=lambda: False):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not until():
        GLib.MainContext.default().iteration(False); time.sleep(0.002)

class App(CarnetApplication):
    def do_command_line(self, _line):
        try:
            self.check()
        except Exception:
            traceback.print_exc()
        self.quit()
        return 0

    def shown(self, name):
        project = self.db.save_project(Project(None, name))
        file = home / f'{name}.NEF'; file.write_bytes(b'photo')
        self.db.save_media([Media(None, project.id, 'photo', file.name, file.name, 5, name, '', '2026-12-01T10:00:00', uuid=name)])
        self.db.set_media_paths({name: str(file)})
        window = CarnetWindow(application=self, project=project); window.present()
        return window

    def check(self):
        (home / 'disk').mkdir()
        disk = copies.new_disk(str(home / 'disk')); copies.save_disks(self.db, [disk])
        there = lambda window: (disk.folder(window.project) / f'{window.project.title}.NEF').is_file()
        gate, begun, real = threading.Event(), threading.Event(), copies.copy_verified
        def slow(*args, **kwargs):
            begun.set(); gate.wait(20)
            return real(*args, **kwargs)
        copies.copy_verified = slow
        first = self.shown('First'); spin(10, begun.is_set)
        self.backup.soon(first)         # changed while it copies
        other = self.shown('Other'); spin(0.5); self.backup.soon(other)
        print('WAITING', list(self.backup._windows) == [first.project.uuid, other.project.uuid])
        first.close(); spin(0.3)
        print('CLOSED', first.get_application())
        print('HELD', first in self.backup._windows.values())
        gate.set(); spin(10, lambda: there(first) and there(other))
        print('COPIED', there(first), there(other))
        spin(10, lambda: not self.backup._jobs and not self.backup._timer)
        # closed before its copy began, then named again
        self.backup.soon(other); other.close(); spin(0.3)
        self.backup.soon(other)
        print('LEFT ALONE', not self.backup._windows)
        spin(1.5)
        print('IDLE', not self.backup._jobs and not self.backup._timer)

app = App()
app.set_flags(Gio.ApplicationFlags.NON_UNIQUE | Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
app.run(['carnet'])
"""
    _zenv = {**os.environ, 'HOME': str(_zhome), 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p),
             **{f'XDG_{k}_HOME': str(_zhome / k.lower()) for k in ('DATA', 'CACHE', 'CONFIG')}}
    _zenv.pop('CARNET_DB', None)        # never the real one
    _z = subprocess.run([sys.executable, '-c', _zcode], env=_zenv, capture_output=True, text=True, timeout=90)
    ok(all(x in _z.stdout for x in ('WAITING True', 'CLOSED None', 'HELD False', 'COPIED True True', 'LEFT ALONE True', 'IDLE True')) and 'Traceback' not in _z.stderr,
       f"closed window: the backup lets go of it, the other copies go on {(_z.stdout + _z.stderr)[-3000:]}")
else:
    print('SKIP closed window, backup (no display)')
# quitting: a server that does not answer is not waited for without end
from carnet import sync_service as _lss
_ldb = dbm.Database(tmp / 'lastsync.db'); _lx = Path(tempfile.mkdtemp())
cl.save_destinations(_ldb, [cl.Destination('ls', 'LS', _lx.as_uri(), False)]); _ldb.set_setting('sync_destination', 'ls')
_lsvc = _lss.SyncService(type('_A', (), {'db': _ldb, 'flush_windows': lambda self: None})())
_lreal, _lwait = _lss.synchronise, _lss.QUIT_WAIT_SECONDS
try:
    _lss.synchronise = lambda db, _d, _p: ('told', db is not _ldb)
    ok(_lsvc.run_before_quitting() == ('told', True), 'quitting: what the last synchronisation brought is returned')
    import threading as _lth
    _lfree = _lth.Event(); _lss.QUIT_WAIT_SECONDS = 0.3; _lss.synchronise = lambda *_a: _lfree.wait(30)
    _lt = time.monotonic(); _lgot = _lsvc.run_before_quitting(); _lt = time.monotonic() - _lt; _lfree.set()
    ok(_lgot is None and _lt < 5, f'quitting: a server that does not answer is given up ({_lt:.1f} s)')
finally:
    _lss.synchronise, _lss.QUIT_WAIT_SECONDS = _lreal, _lwait
# light table: big pictures, read ahead
from carnet import images as _pim, pictures as _ppi
from gi.repository import GdkPixbuf as _PPB, GLib as _PGL
_pd = Path(tempfile.mkdtemp()); _prow = bytes((x * k) % 256 for x in range(900) for k in (3, 5, 7))
_ppix = _PPB.Pixbuf.new_from_bytes(_PGL.Bytes.new(_prow * 601), _PPB.Colorspace.RGB, False, 8, 900, 601, 2700)
_pwant = _ppix.scale_simple(500, 334, _PPB.InterpType.BILINEAR); _pgot = _pim._fit(_ppix, 500)
_pline = lambda p: [bytes(p.get_pixels())[y * p.get_rowstride():y * p.get_rowstride() + p.get_width() * 3] for y in range(p.get_height())]
ok(_pline(_pgot) == _pline(_pwant), 'pictures: downscaled in bands, the very same pixels as in one go')
_seg = lambda m, body: bytes([0xFF, m]) + struct.pack('>H', len(body) + 2) + body
_sof = _seg(0xC0, bytes([8, 0, 9, 0, 9, 3]) + bytes(9))
ok(_pim._is_plain_jpeg(b'\xff\xd8' + _seg(0xE1, b'Exif') + _sof), "pictures: a camera's JPEG goes to GTK")
ok(not _pim._is_plain_jpeg(b'\xff\xd8' + _seg(0xE2, b'ICC_PROFILE\0\1\1xx') + _sof), 'pictures: a JPEG with a colour profile stays with glycin')
ok(not any(map(_pim._is_plain_jpeg, (b'', b'\xff\xd8', b'\x89PNG', b'\xff\xd8' + _seg(0xC0, bytes([8, 0, 9, 0, 9, 4]) + bytes(12))))), 'pictures: anything else too (CMYK, cut, not a JPEG)')
import threading as _pth
_pread, _plog, _pgate, _pready = _ppi.read, [], _pth.Event(), []
def _pslow(path, side):
    _plog.append(path.name); _pgate.wait(10)
    return None if path.name == 'bad' else _ppix
def _pspin(until):
    _pend = time.monotonic() + 10
    while not until() and time.monotonic() < _pend:
        _PGL.MainContext.default().iteration(False); time.sleep(0.002)
try:
    _ppi.read = _pslow
    _pp = _ppi.Pictures(2560, 3, 1, _pready.append); _pw = lambda *n: _pp.want([(x, Path(x)) for x in n])
    _pw('a', 'b'); _pw('c', 'bad', 'd'); _pgate.set(); _pspin(lambda: not _pp._reading and len(_plog) == 4)
    ok(_plog == ['a', 'c', 'bad', 'd'] and _pready == ['a', 'c', 'd'], f'pictures: the most urgent first, what is no longer wanted is not read ({_plog})')
    _pw('d', 'e'); _pspin(lambda: _pp.get('e') is not None)
    ok(_pp.get('a') is None and _pp.get('d') and _plog[4:] == ['e'] and len(_pp._kept) == 3, 'pictures: the last ones kept, not read twice')
    _pw('bad'); _pspin(lambda: not _pp._reading)
    ok(_plog[5:] == ['bad'], 'pictures: one that could not be read is tried again when it comes back')
    _pp.close(); _pw('z')
    ok(not _pp._reading and _pp.get('d') is None, 'pictures: closed, nothing is read or kept')
finally:
    _ppi.read = _pread
# colours: photos taken in Adobe RGB, shown in sRGB
from carnet import colours as _pcol, thumbnails as _pth2
import os as _pos
def _pifd(entries, at, big=False):
    out = struct.pack('<H', len(entries))
    for tag, kind, count, value in entries:
        out += struct.pack('<HHI', tag, kind, count) + (value if isinstance(value, bytes) else struct.pack('<HH' if kind == 3 else '<I', *((value, 0) if kind == 3 else (value,))))
    return out + bytes(4)
def _pexif(space, index=None, note=b''):
    """A TIFF block: IFD0, the EXIF IFD at 26, the interoperability IFD at 80, a maker note at 98."""
    entries = ([(0xA001, 3, 1, space)] if space else []) + ([(0xA005, 4, 1, 80)] if index else []) + ([(0x927C, 7, len(note), 98)] if note else [])
    block = b'II*\0' + struct.pack('<I', 8) + _pifd([(0x8769, 4, 1, 26)], 8)
    block = (block + _pifd(entries, 26)).ljust(80, b'\0')
    return (block + _pifd([(1, 2, 4, (index or 'R98').encode() + b'\0')], 80)).ljust(98, b'\0') + note
def _pjpeg(name, block):
    path = _pd / name; path.write_bytes(b'\xff\xd8' + _seg(0xE1, b'Exif\0\0' + block) + b'\xff\xd9'); return path
def _pnikon(space):
    return b'Nikon\0\2\x11\0\0II*\0' + struct.pack('<I', 8) + _pifd([(0x1E, 3, 1, space)], 8)
ok(exif.is_adobe_rgb(_pjpeg('a.jpg', _pexif(0xFFFF, 'R03'))) and not exif.is_adobe_rgb(_pjpeg('b.jpg', _pexif(1, 'R98'))) and not exif.is_adobe_rgb(_pjpeg('_c.jpg', _pexif(0xFFFF, 'R98'))), 'colours: a JPEG in Adobe RGB is told by its EXIF data')
ok(exif.is_adobe_rgb(_pjpeg('_d.jpg', _pexif(0xFFFF))) and not exif.is_adobe_rgb(_pjpeg('d.jpg', _pexif(0xFFFF))) and not exif.is_adobe_rgb(_pd / 'missing.jpg'), 'colours: else by its name, as cameras name them')
for _pspace, _pname in ((2, 'n2.nef'), (1, 'n1.nef')):
    (_pd / _pname).write_bytes(_pexif(None, None, _pnikon(_pspace)))
ok(exif.is_adobe_rgb(_pd / 'n2.nef') and not exif.is_adobe_rgb(_pd / 'n1.nef'), "colours: a NEF, by Nikon's own data")
if _pcol._library() is None:
    print('SKIP colours: LittleCMS is not installed')
else:
    _pin = bytes([128, 128, 128, 200, 100, 50, 0, 0, 255, 255, 255, 255, 0, 0, 0, 9, 9, 9]) * 5
    _pout = _pcol.adobe_to_srgb(_pin, 2, 5, 18, 3)
    ok(all(abs(a - b) <= 1 for a, b in zip(_pout[:6], (129, 129, 129, 227, 100, 42))) and _pout[:6] == _pout[-18:-12] and len(_pout) == 90, f'colours: Adobe RGB to sRGB, greys kept, in bands ({list(_pout[:6])})')
_pth2.mark_thumbnails(_pd); _pold = _pd / 'old.jpg'; _pold.write_bytes(b'x'); _pos.utime(_pold, (1, 1))
ok(_pth2.is_outdated(_pold, _pd / 'a.jpg', 'photo') and _pth2.is_outdated(_pold, _pd / 'a.jpg', 'photo'), 'colours: the thumbnail of an Adobe RGB photo made before is made again')
ok(not _pth2.is_outdated(_pold, _pd / 'gone.jpg', 'photo') and _pold.stat().st_mtime == 1, 'colours: its photo missing, it is looked at another time')
ok(not _pth2.is_outdated(_pold, _pd / 'b.jpg', 'photo') and not _pth2.is_outdated(_pold, _pd / 'a.jpg', 'photo'), 'colours: any other is looked at once, and kept')
# the times of an event: hours and minutes, typed in one go
if Gtk.init_check():
    Adw.init()
    from carnet.dashboard import AgendaDialog as _AgD
    from carnet.datepicker import TimeRow as _TR
    _tr, _tr2 = _TR('Start time'), _TR('End time')
    _trb = Gtk.ListBox(); _trb.append(_tr); _trb.append(_tr2)
    _trw = Gtk.Window(child=_trb)
    def _type(keys, row=_tr):
        """Type in the row from its hours, as the keyboard would."""
        row.set_value(None); row.hours.grab_focus()
        for key in keys:
            _trw.get_focus().emit('insert-at-cursor', key)
        try:
            return row.value
        except ValueError:
            return 'bad'
    _typed = {k: _type(k) for k in ('1430', '930', '0930', '14:30', '9h30', '1:30', '21.05', '14', '9', '0', '', '2575', '1275', 'abc')}
    ok(_typed == {'1430': '14:30', '930': '09:30', '0930': '09:30', '14:30': '14:30', '9h30': '09:30', '1:30': '01:30', '21.05': '21:05', '14': '14:00', '9': '09:00', '0': '00:00', '': None, '2575': 'bad', '1275': 'bad', 'abc': None}, f'event times: typed in one go ({_typed})')
    ok(_type(['14:30']) == '14:30' and _type(['0930']) == '09:30' and _type(['lunch']) is None, 'event times: a whole time pasted')
    _type('14'); _to_minutes = _trw.get_focus() is _tr.minutes.get_delegate()
    _tr.hours.grab_focus(); _tr.hours.select_region(2, 2); _trw.get_focus().emit('backspace')
    ok(_to_minutes and _tr.hours.get_text() == '1' and _trw.get_focus() is _tr.hours.get_delegate(), 'event times: the minutes take over once the hours are complete, not when they are erased')
    _type('9'); _tr._complete()
    ok((_tr.hours.get_text(), _tr.minutes.get_text()) == ('09', '00'), 'event times: shown in full once left')
    _tr.clear.emit('clicked')
    ok(_tr.value is None and not _tr.clear.get_sensitive(), 'event times: cleared')
    _agsaved = []
    _agd = _AgD(1, 'event', date(2026, 12, 2), _agsaved.append, _agsaved.append)
    _agd.title_row.set_text('Interview')
    ok(_agd.validate() and (_agd.collect().start_time, _agd.collect().end_time) == (None, None), 'event times: none for the whole day')
    _agd.start_row.set_value('14:30'); _agd.end_row.set_value('13:00'); _before = _agd.validate()
    _agd.end_row.set_value('16:00')
    ok(not _before and _agd.save_button.get_sensitive() and (_agd.collect().start_time, _agd.collect().end_time) == ('14:30', '16:00'), 'event times: an end before the start is refused')
    _agi = _agd.collect()
    _agd2 = _AgD(1, 'event', date(2026, 12, 2), _agsaved.append, _agsaved.append, item=_agi)
    ok((_agd2.start_row.value, _agd2.end_row.value) == ('14:30', '16:00'), 'event times: those of an event are shown to edit it')
    _agd2.start_row.set_value(None)
    ok(not _agd2.validate(), 'event times: an end alone is refused')
    _trw.destroy()
# import: the card read is the one chosen under From, however it was opened
if Gtk.init_check():
    Adw.init()
    from carnet import import_dialog as _imd
    _imdb = Database(Path(tempfile.mkdtemp()) / 'import.db')
    _imwin = types.SimpleNamespace(db=_imdb, project=_imdb.save_project(Project(None, 'Import', '2026-12-01')), toast=print)
    _imcard, _imssd, _imdir = (Path(tempfile.mkdtemp()) for _n in range(3))
    _imfound, _imread = _imd.removable_sources, []
    _imselect = _imd.ImportDialog._select_source
    _imd.removable_sources = lambda _library: [('card', _imcard, True), ('ssd', _imssd, False)]
    _imd.ImportDialog._select_source = lambda self, folder: _imread.append(folder) or _imselect(self, folder)
    try:
        def _imopen(source):
            _imread.clear()
            dialog = _imd.ImportDialog(_imwin, print, source=source)
            dialog._scan_cancel.set()
            return [c.get_active() for c in dialog._source_checks], list(_imread), dialog.other_row.get_subtitle()
        _imnone, _imbanner, _imsecond, _imother = (_imopen(s) for s in (None, _imcard, _imssd, _imdir))
    finally:
        _imd.removable_sources, _imd.ImportDialog._select_source = _imfound, _imselect
    ok(_imnone[:2] == _imbanner[:2] == ([True, False, False], [_imcard]) and _imsecond[:2] == ([False, True, False], [_imssd]),
       'import: the card of the banner is shown as chosen, and read once')
    ok(_imother == ([False, False, True], [_imdir], str(_imdir)), 'import: a folder that is no card is shown as the other folder')
    _imd.removable_sources = lambda _library: []
    _imdlg = _imd.ImportDialog(_imwin, print, source=_imdir); _imdlg._scan_cancel.set()
    from carnet.media import SourceFile as _ImF
    _imdlg.days_box.remove_all()
    _imdlg._scanned([_ImF(Path(f'/dev/{d}.NEF'), 'photo', 1, f'2026-12-0{d}T08:00:00') for d in (2, 4, 3)])
    _imd.removable_sources = _imfound
    _imrows = [_imdlg.days_box.get_row_at_index(i).get_title() for i in range(3)]
    ok([('2' in t.split('·')[0], '3' in t.split('·')[0], '4' in t.split('·')[0]) for t in _imrows] == [(False, False, True), (False, True, False), (True, False, False)] and [f.day[-1] for f in _imdlg._selected()] == ['2', '3', '4'], f'import: the last day is shown first, the files are still numbered from the oldest ({_imrows})')
    # a phone: locked at first, then read once it is not
    _imphone = Path(tempfile.mkdtemp())
    _imkeep = _imd.mount_of, _imd.cable_of, _imd.phones.unopened, _imd.phones.open_device, _imd.Gtk.MountOperation
    _imd.Gtk.MountOperation = lambda **_k: None; _imd.phones.open_device = lambda volume, *_a: _imopened.append(volume)
    _imd.mount_of = lambda path: _Phone5(_imphone, 'mtp', 'Galaxy') if path == _imphone else None
    _imd.cable_of = lambda path: 'mtp' if path == _imphone else ''
    _imopened = []; _imvolume = types.SimpleNamespace(get_name=lambda: 'Galaxy')
    _imd.removable_sources = lambda _library: []; _imd.phones.unopened = lambda: [_imvolume]
    def _imwait(test, seconds=10):
        end_ = time.monotonic() + seconds
        while not test() and time.monotonic() < end_:
            GLib.MainContext.default().iteration(False); time.sleep(0.005)
        return test()
    try:
        _imdlg = _imd.ImportDialog(_imwin, print)
        _imclosed = [r.get_title() for r in _imdlg._closed_rows]; _imdlg._closed_rows[0].emit('activated')
        _imd.removable_sources = lambda _library: [('Galaxy', _imphone, True)]; _imd.phones.unopened = lambda: []
        _imdlg._volumes_changed()
        ok(_imclosed == ['Galaxy'] and len(_imopened) == 1 and not _imdlg._closed_rows and _imdlg._source == _imphone and _imdlg._folder_checks[_imphone].get_active(),
           'import: a phone not opened yet is shown, and chosen once it is')
        ok(_imwait(lambda: _imdlg.summary.get_label().startswith('Unlock the phone')) and not _imdlg.eject_row.get_visible(), 'import: a locked phone is said to be')
        (_imphone / 'Internal storage' / 'DCIM').mkdir(parents=True); (_imphone / 'Internal storage' / 'DCIM' / '20261227_143210.jpg').write_bytes(b'x')
        ok(_imwait(lambda: [f.name for f in _imdlg._files] == ['20261227_143210.jpg']) and len(_imdlg._selected()) == 1, 'import: the phone unlocked, its photos are found alone')
        _imd.removable_sources = lambda _library: [('card', _imcard, True)]
        _imdlg._volumes_changed()
        ok(_imdlg._source == _imcard and list(_imdlg._source_rows) == [_imcard] and not _imdlg._selected(), 'import: the phone unplugged, the card put in is read')
        _imdlg._scan_cancel.set()
    finally:
        _imd.mount_of, _imd.cable_of, _imd.phones.unopened, _imd.phones.open_device, _imd.Gtk.MountOperation = _imkeep; _imd.removable_sources = _imfound
# media linked again though none is missing (their storage was moved)
_lkold, _lknew = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
_lkfiles = {'a/DSC_1.NEF': b'one', 'b/DSC_1.NEF': b'two', 'c.NEF': b'three', 'd.NEF': b'four', 'e.NEF': b'five'}
_lkmedia = []
for _lkname, _lkdata in _lkfiles.items():
    (_lkold / _lkname).parent.mkdir(exist_ok=True); (_lkold / _lkname).write_bytes(_lkdata)
    _lkmedia.append(_Media(None, 0, 'photo', _lkname, Path(_lkname).name, len(_lkdata), '', med.checksum(_lkold / _lkname)))
for _lkm in _lkmedia:
    _lkm.uuid = _lkm.rel_path
_lka, _lkb, _lkc, _lkd, _lke = _lkmedia
(_lknew / 'sorted').mkdir(); (_lknew / 'sorted' / 'DSC_1.NEF').write_bytes(b'two')
(_lknew / 'c.NEF').write_bytes(b'three'); (_lknew / 'd.NEF').write_bytes(b'another photo')
_lkplace, _lkfound = med.find_media(_lkmedia, _lknew, same_size=True)
ok(_lkplace == 1 and _lkfound == {_lkb.uuid: _lknew / 'sorted' / 'DSC_1.NEF'}, 'link again: two media of the same name and size are told apart, another file of the same name is not taken')
if Gtk.init_check():
    _lkset, _lktold = {}, []
    _lkpage = types.SimpleNamespace(
        db=types.SimpleNamespace(set_media_paths=_lkset.update), refresh=lambda: None,
        window=types.SimpleNamespace(toast=_lktold.append, get_application=lambda: True),
        _items=[types.SimpleNamespace(media=m, available=m is not _lke) for m in _lkmedia])
    _lkpage._linked = lambda *a: _RnPage._linked(_lkpage, *a)
    def _lkrun(everything):
        _lkset.clear(); _lktold.clear()
        _RnPage.link_in(_lkpage, _lknew, everything)
        _lkend = time.time() + 10
        while len(_lktold) < 2 and time.time() < _lkend:
            GLib.MainContext.default().iteration(False)
        return dict(_lkset)
    ok(_lkrun(True) == {_lkb.uuid: str(_lknew / 'sorted' / 'DSC_1.NEF'), _lkc.uuid: str(_lknew / 'c.NEF')} and _lktold[1].startswith('2 ') and '3 ' in _lktold[1], f'link again: every media found follows, the others stay where they were ({_lktold})')
    ok(_lkrun(False) == {}, 'link again: from the banner, only the missing media are looked for')
    from carnet import disks as _lkdisks0
    # Link media… is greyed while every file is found
    _lkact, _lkbtn = Gio.SimpleAction(name='link'), Gtk.Button()
    _lkgrey = types.SimpleNamespace(_link_action=_lkact, link_button=_lkbtn, missing_banner=Adw.Banner(), _absence=None)
    _lkgrey._allow_link = lambda allowed: _RnPage._allow_link(_lkgrey, allowed)
    _lkstates = []
    for _lkmiss in ([], [types.SimpleNamespace(absence=_lkdisks0.Absence(), linked=True)], []):
        _RnPage._tell_missing(_lkgrey, _lkmiss)
        _lkstates.append((_lkact.get_enabled(), _lkbtn.get_tooltip_text().startswith('All the media')))
    ok(_lkstates == [(False, True), (True, False), (False, True)], f'link again: greyed while every media is found ({_lkstates})')
    # the disk of the Preferences unplugged: asked for only if media are on it
    from carnet import disks as _lkdisks
    _lkbanner = types.SimpleNamespace(set_title=lambda t: None, set_button_label=lambda t: None, set_revealed=lambda v: _lkshown.append(v))
    _lkshown, _lkaway = [], _lkdisks.Absence(_lkdisks.UNPLUGGED, 'SSD')
    def _lkstorage(items, problem=_lkaway, asked=''):
        _lkshown.clear(); _lkproblem = _lkdisks.storage_problem
        _lkdisks.storage_problem = lambda *_a, **_k: problem
        try:
            _RnPage._tell_storage(types.SimpleNamespace(db=None, storage_banners=(_lkbanner,), _absence=_lkdisks.Absence(name=asked), _items=[types.SimpleNamespace(absence=a) for a in items]))
        finally:
            _lkdisks.storage_problem = _lkproblem
        return _lkshown[0]
    _lkhere = _lkdisks.Absence()
    ok(not _lkstorage([_lkhere, _lkhere]) and _lkstorage([_lkhere, _lkaway]) and not _lkstorage([_lkaway], asked='SSD') and _lkstorage([]), 'link again: the disk of the Preferences is no longer asked for once no media is on it')
    ok(_lkstorage([_lkhere], _lkdisks.Absence(_lkdisks.GONE, path='/x')), 'link again: a folder of the Preferences that is gone is still told')
# border mode: the fields of the decoy never vanish while typing
if _ccgui:
    from carnet import border as _bd
    _bddb = Database(Path(tempfile.mkdtemp()) / 'carnet.db')
    _bdp = _bddb.save_project(Project(None, 'Real'))
    _bdwin = types.SimpleNamespace(db=_bddb, project=_bdp)
    ok(not _bd.BorderDialog(_bdwin).decoy_row.get_sensitive(), 'border mode: no decoy without another project')
    _bddb.save_project(Project(None, 'Harmless'))
    _bdd = _bd.BorderDialog(_bdwin)
    _bdrows = (_bdd.decoy_first, _bdd.decoy_again)
    def _bdstate():
        return [(r.get_visible(), r.get_sensitive()) for r in _bdrows]
    _bdbefore = _bdstate()
    _bdd.first.set_text('a long passphrase'); _bdd.again.set_text('a long passphrase')
    ok(_bdbefore == _bdstate() == [(True, False)] * 2 and _bdd.go.get_sensitive(), f'border mode: the decoy passphrase stays there, greyed until a project is chosen ({_bdbefore}, {_bdstate()})')
    _bdd.decoy_row.set_selected(1)
    ok(_bdstate() == [(True, True)] * 2 and not _bdd.go.get_sensitive() and _bdd.decoy_more.get_value() == 'Harmless' and _bdd.decoy_more.get_subtitle(), 'border mode: a project chosen, its passphrase is asked for')
    for _r in _bdrows:
        _r.set_text('the decoy passphrase')
    ok(_bdd.go.get_sensitive() and _bdd._decoy().title == 'Harmless', 'border mode: ready with its decoy')
    _bdd.decoy_row.set_selected(0)
    ok(_bdstate() == [(True, False)] * 2 and _bdd._decoy() is None, 'border mode: no project, no decoy')
    # the synchronisation paused by a vault starts again with the project
    from carnet.cloud import Destination as _BdD, save_destinations as _bdsave
    from carnet.sync_service import SyncService as _BdSync
    _bdone = _BdD('d', 'Home', Path(tempfile.mkdtemp()).as_uri(), False)
    class _BdStill(_BdSync):
        __gtype_name__ = 'CarnetTestStillSync'
        def start(self): pass
    def _bdvault(switched_on, away, back):
        db = Database(Path(tempfile.mkdtemp()) / 'carnet.db')
        _bdsave(db, [_bdone]); db.set_setting('sync_destination', 'd'); db.set_setting('sync_auto', '1' if switched_on else '0')
        service = _BdStill(types.SimpleNamespace(db=db)); told = []
        for name in away:
            db.set_hidden(name, True); service.pause()
        paused = service.automatic
        for name in back:
            db.set_hidden(name, False)
            _bd.resume_sync(types.SimpleNamespace(get_application=lambda: types.SimpleNamespace(sync=service), toast=told.append))
        return paused, service.automatic, len(told)
    ok(_bdvault(True, ['a'], ['a']) == (False, True, 1), 'border mode: the project back, the computers synchronise again')
    ok(_bdvault(False, ['a'], ['a']) == (False, False, 0), 'border mode: a synchronisation switched off by hand stays off')
    ok(_bdvault(True, ['a', 'b'], ['a']) == (False, False, 0) and _bdvault(True, ['a', 'b'], ['a', 'b']) == (False, True, 1), 'border mode: synchronised again only once nothing is put away any more')
    from carnet.cloud_prefs import CloudPrefs as _BdCP
    _bdsync = types.SimpleNamespace(destination=_bdone, automatic=False, running=False, last_error='', run=lambda: None)
    _bdapp = types.SimpleNamespace(sync=_bdsync, cloud=types.SimpleNamespace(destinations=lambda: [_bdone]), db=_bddb)
    _bdcp = _BdCP(types.SimpleNamespace(app=_bdapp, db=_bddb)); _bdcp._sync_group(); _bdcp._show_sync()
    _bdoff = _bdcp.sync_row.get_subtitle(); _bdsync.automatic = True; _bdcp._show_sync()
    ok('still sent' in _bdoff and 'vault' not in _bdoff and 'still sent' not in _bdcp.sync_row.get_subtitle(), 'cloud: synchronisation off, the page says the media are still sent (never a vault)')
    import carnet.cloud_prefs as _bdcps
    from carnet.sync import Device as _BdDevice, host_name as _bdhost
    _bdlist = _bdcps.list_devices; _bdcps.list_devices = lambda *_a: [_BdDevice('x', 'home', '2026-12-29T22:41:00Z')]
    _bdcp.show_status(); _bdcp.show_status(); _bdcps.list_devices = _bdlist
    _bdrows = [r.get_title() for r in _under(_bdcp.sync_group, Adw.PreferencesRow)]
    ok(_bdrows[-3:] == [_bdhost(), 'home', 'Send the thumbnails too'], f'cloud: this computer among the others ({_bdrows})')
    _bdcp.save_name(' bag '); _bdnamed = _bdcp.own_row.get_title(), _bddb.get_setting('device_name'); _bdcp.save_name('')
    ok(_bdnamed == ('bag', 'bag') and _bdcp.own_row.get_title() == _bdhost(), 'cloud: this computer renamed, and its own name again when emptied')
    _bdsync.last_error = 'no route'; _bdcp.show_status()
    ok('no route' in _bdcp.sync_row.get_subtitle() and _bdcp.sync_row.has_css_class('error'), 'cloud: a synchronisation that failed is told on its row')
    _bdsync.last_error = ''
    from carnet.panel_widgets import Preview as _PwPreview, WidthHandle as _PwHandle
    _pwshape = lambda w, h: _PwPreview(paintable=Gdk.Paintable.new_empty(w, h))
    _pwhigh = lambda w, h: _pwshape(w, h).measure(Gtk.Orientation.VERTICAL, 300)[1]
    ok((_pwhigh(6000, 4000), _pwhigh(1920, 1080), _pwhigh(4000, 6000), _pwhigh(1080, 1920), _pwhigh(4000, 3000)) == (200, 169, 225, 225, 225), 'panel: an upright picture is no higher than a level one')
    ok([_pwshape(*s).has_bars() for s in ((4000, 6000), (4000, 3000), (1920, 1080))] == [True, False, False], 'panel: bars only beside an upright picture')
    _pwsplit = Adw.OverlaySplitView(); _bddb.set_setting('media_panel_width', '520')
    _pwh = _PwHandle(_bddb, _pwsplit, Gtk.Label())
    _pwwide = _pwsplit.get_max_sidebar_width(); _pwh.reset()
    ok((_pwwide, _pwsplit.get_max_sidebar_width(), _bddb.get_setting('media_panel_width')) == (520, 380, ''), 'panel: the width chosen is found again, a double click gives the usual one')
    from carnet.media_filter_bar import FilterBar as _PwBar
    _pwbar = _PwBar(lambda: None, lambda: None); _pwleast, _pwall = _pwbar.measure(Gtk.Orientation.HORIZONTAL, -1)[:2]
    ok(_pwleast < 260 < 500 < _pwall, f'media: the filters go on a second line rather than widen the window ({_pwleast}, {_pwall})')
# cameras and lenses named as people write them
from carnet.gear import gear_name as _gn
_gngot = {n: _gn(n) for n in ('samsung Galaxy S24', 'NIKON Z fc', 'NIKON Z 6_3', 'NIKON Z 8', 'NIKON D750', 'Nikon Corporation NIKON D750', 'NIKKOR Z DX 24mm f/1.7', 'Viltrox AF 56/1.7 Z', 'Canon EOS R6m2', 'Sony ILCE-7RM5', 'Sony ILCE-7C', 'Sony ILCE-6700', 'Sony ILCE-7RM4A', 'Olympus Imaging Corp. E-M1', 'Apple iPhone 15 Pro', 'iPhone', 'DJI Air 3', 'H5', 'acme cam', 'NIKONIAN X', '')}
ok(list(_gngot.values()) == ['Samsung Galaxy S24', 'Nikon Z fc', 'Nikon Z6III', 'Nikon Z8', 'Nikon D750', 'Nikon D750', 'Nikkor Z DX 24mm f/1.7', 'Viltrox AF 56/1.7 Z', 'Canon EOS R6 Mark II', 'Sony α7R V', 'Sony α7C', 'Sony α6700', 'Sony ILCE-7RM4A', 'Olympus E-M1', 'Apple iPhone 15 Pro', 'iPhone', 'DJI Air 3', 'H5', 'Acme cam', 'NIKONIAN X', ''], f'gear: names of cameras and lenses ({_gngot})')
# veiled photos, walls and photographed notes: data
from carnet import wall as _wl, photo_notes as _pn, delivery as _wldel, day_report as _wldr, end_of_day as _wleod, sync as _wlsync, backup as _wlbk
from carnet.db import PHOTO, Wall as _Wall, FOUND as _FOUND, NOTE as _NOTE, NOT_NOTE as _NOT_NOTE
_wltmp = Path(tempfile.mkdtemp()); _wldb = Database(_wltmp / 'a' / 'carnet.db'); _wlp = _wldb.save_project(Project(None, 'Wall'))
def _wlm(db, pid, name, at='2026-12-03T10:00:00', **kw):
    one = Media(None, pid, PHOTO, name, name, 5, name + ':5', captured_at=at, **kw); db.save_media(one)
    return db.media_by_uuid(one.uuid)
_wla, _wlb, _wlc = (_wlm(_wldb, _wlp.id, f'P{n}.JPG', f'2026-12-03T1{n}:00:00', rating=3, camera='Z6') for n in range(3))
_wlraw = _wlm(_wldb, _wlp.id, 'R1.NEF', '2026-12-03T15:00:00', camera='Z6'); _wljpg = _wlm(_wldb, _wlp.id, 'R1.JPG', '2026-12-03T15:00:00', camera='Z6')
_wlraw.veiled = True; _wldb.save_media(_wlraw)
ok(_wldb.media_by_uuid(_wljpg.uuid).veiled is True, 'veiled: both files of a RAW+JPEG photo')
_wlb.veiled = True; _wldb.save_media(_wlb)
_wlc.note, _wlc.note_read = _NOTE, _pn.dump(_pn.Read([_pn.Name('Hadiza A.', 'millet', True, 'u1', [_wla.uuid])], [(0.1, 0.1, 0.5, 0.05)])); _wldb.save_media(_wlc)
_wlsel = _wldel.Selection(3)
ok([_wlsel.wants(m) for m in (_wla, _wlb, _wlc)] == [True, True, False], 'deliver: a veiled photo leaves as it is, a note never')
_wlday = _wldr.report('2026-12-03', [_wla, _wlb, _wlc], [], [], {}, [])
ok(_wlday.photos == 2 and _wlday.veiled == 1 and [m.uuid for m in _wlday.best] == [_wla.uuid], 'day report: the veiled photo counted, not shown; the note is no photo')
ok(_wleod.sorting([_wla, _wlb, _wlc], '2026-12-03', 3).photos == 2, 'end of the day: a note is not to sort')
if Gtk.init_check():
    # the report of the day: photos without stars never under « Nothing »
    from carnet import day_report_ui as _lfu, dashboard as _lfd
    def _lfsay(rated, tasks=()):
        card = types.SimpleNamespace(
            items={str(n): types.SimpleNamespace(media=Media(None, 1, PHOTO, f'LF{n}.JPG', f'LF{n}.JPG', 5, f'lf{n}', uuid=f'lf{n}', captured_at=f'2026-12-03T10:0{n}:00', rating=r)) for n, r in enumerate(rated)},
            day='2026-12-03', kept_from=lambda: 3, _undone_tasks=lambda: list(tasks), _light_table=None, _title=_lfu.DayReportCard._title)
        found = []
        def walk(w):
            if isinstance(w, Gtk.Label): found.append(w.get_label())
            c = w.get_first_child()
            while c is not None: walk(c); c = c.get_next_sibling()
        walk(_lfu.DayReportCard._left(card)); return found[1:]
    _lftask = types.SimpleNamespace(title='Call the fixer', kind='task')
    ok(_lfsay([4, 0, 0]) == ['Nothing'], 'day report: sorted, « Nothing » alone, not the photos left without stars')
    ok(_lfsay([0, 0]) == ['2 photos left without stars'], 'day report: photos not sorted are something left')
    ok(_lfsay([4, 0, 0], [_lftask]) == ['Call the fixer', '2 photos left without stars'], 'day report: the photos without stars said beside what is left')
    _lfseen = []
    _lfpage = types.SimpleNamespace(_showing=lambda: True, evening_changed=lambda: _lfseen.append('evening'), report=types.SimpleNamespace(show_day=_lfseen.append),
                                    calendar=types.SimpleNamespace(selected=__import__('datetime').date(2026, 12, 3)))
    _lfd.DashboardPage.shown(_lfpage)
    ok(_lfseen == ['2026-12-03', 'evening'], 'day report: drawn again when the Dashboard is shown')
_wlnames = [d.media.uuid for d in _wldel.delivery_names([(_wla, Path('/P0.JPG')), (_wlb, Path('/P1.JPG'))], story=[_wlb.uuid, _wla.uuid])]
ok(_wlnames == [_wlb.uuid, _wla.uuid] and [d.media.uuid for d in _wldel.delivery_names([(_wlb, Path('/P1.JPG')), (_wla, Path('/P0.JPG'))])] == [_wla.uuid, _wlb.uuid], 'deliver: in the order of the wall, else as taken')
# the wall: read, written, its order
_wlch = [_wl.Chapter('One', [_wl.Piece('photo', 500, 18, 200, 'b'), _wl.Piece('photo', 200, 60, 200, 'a')]), _wl.Chapter('Two', [_wl.Piece('photo', 300, 0, 200, 'c'), _wl.Piece('photo', 600, 0, 200, 'a')])]
ok(_wl.photos(_wlch) == ['a', 'b', 'c'], 'wall: chapters from the top, prints from the left, each once')
_wlback = _wl.parse(_wl.dump(_wlch))
ok([[(p.kind, p.media) for p in c.ordered()] for c in _wlback] == [[('photo', 'a'), ('photo', 'b')], [('photo', 'c'), ('photo', 'a')]], 'wall: kept with its photos')
_wlold = json.dumps([dict(c, items=[*c['items'], {'kind': 'quote', 'x': 400, 'y': 0, 'w': 230, 'media': 'v', 'text': 'Said', 'who': 'Ibrahim', 'start': 1, 'end': 2}, {'kind': 'slip', 'x': 200, 'y': 0, 'w': 180, 'text': 'To do'}]) for c in json.loads(_wl.dump(_wlch))])
ok(_wl.dump(_wl.parse(_wlold)) == _wl.dump(_wl.parse(_wl.dump(_wlch))) and not _wl.only_photos(_wlold) and _wl.only_photos(_wl.dump(_wlch)) and _wl.only_photos('{') and _wl.only_photos('[1, {"items": 3}]'), 'wall: the sentences and papers of the first versions are not kept')
_wlbad = json.dumps([3, {'title': 4, 'items': [{'kind': 'photo'}, {'kind': 'x'}, 7, {'kind': 'photo', 'media': 'm', 'x': -9, 'y': 'no', 'w': 1e99}, {'kind': 'quote', 'media': 'v', 'text': 'a', 'start': 5, 'end': 2}]}])
ok([(p.media, p.x, p.y, p.w) for c in _wl.parse(_wlbad) for p in c.pieces] == [('m', _wl.LEFT, _wl.GAP, _wl.WIDEST)] and _wl.parse('{') == _wl.parse('null') == [], 'wall: what is not well formed is left out')
_wlh = lambda p: 150
_wl.tidy(_wlch[0], _wlh); ok([p.x for p in _wlch[0].ordered()] == [180, 398] and _wl.photos(_wlch)[:2] == ['a', 'b'], 'wall: tidied, in the same order')
# kept tidy: dropped at their place, by hand again
_wtP = _wl.Piece
_wtc = _wl.Chapter('T', [_wtP('photo', 180, 0, 200, 'a'), _wtP('photo', 400, 90, 180, 'c'), _wtP('photo', 900, 9, 100, 'b')])
_wl.tidy(_wtc, _wlh); _wtat = [(p.media, p.x, p.y) for p in _wtc.ordered()]
ok(_wtat == [('a', 180, 30), ('c', 398, 30), ('b', 596, 30)], f'wall: tidied, halfway up ({_wtat})')
_wl.tidy(_wtc, _wlh); ok([(p.media, p.x, p.y) for p in _wtc.ordered()] == _wtat, 'wall: tidied twice, nothing moves')
def _wtmove(name, x, y):
    piece = next(p for p in _wtc.pieces if p.media == name); _wtc.pieces = [p for p in _wtc.pieces if p is not piece]; piece.y = y
    _wl.drop(_wtc, piece, x); _wl.tidy(_wtc, _wlh); return ''.join(p.media for p in _wtc.ordered())
ok([_wtmove('c', 5000, 100), _wtmove('b', -50, 150), _wtmove('a', 5000, 0)] == ['abc', 'bac', 'bca'], 'wall: in a tidy chapter, a piece let go takes its place in the order')
_wto = _wl.parse(json.dumps([{'title': 'Old', 'items': [{'kind': 'photo', 'media': 'a', 'x': 300, 'y': 40, 'w': 200}, {'kind': 'photo', 'media': 'b', 'x': 700, 'y': 5, 'w': 200}]}]))
_wl.tidy(_wto[0], _wlh); _wto = _wl.parse(_wl.dump(_wto)); _wtt = [p.x for p in _wto[0].ordered()]; _wl.keep_tidy(_wto[0], False)
ok(_wto[0].tidy is False and _wtt == [180, 398] and [(p.x, p.y) for p in _wto[0].ordered()] == [(300, 40), (700, 5)] and _wl.parse(_wl.dump(_wto))[0].tidy is False, 'wall: tidy unless told otherwise; laid out by hand again as it was')
_wl.keep_tidy(_wto[0], True); _wl.tidy(_wto[0], _wlh); _wl.drop(_wto[0], _wto[0].pieces.pop(0), 5000); _wl.tidy(_wto[0], _wlh); _wl.keep_tidy(_wto[0], False)
ok([(p.media, p.x) for p in _wto[0].ordered()] == [('b', 180), ('a', 398)], 'wall: the order changed since is kept, never the old places')
# what is not developed is on film, one strip when nothing comes between
_wsp = lambda name, x, pair='': _wl.Piece('photo', x=x, w=200, media=name, pair=pair)
_wsc = _wl.Chapter('A', [_wsp('dev', 180), _wsp('f1', 300), _wsp('f2', 400), _wsp('f3', 500), _wsp('done', 600), _wsp('f4', 700), _wsp('up', 800), _wsp('f5', 900), _wsp('f6', 1000, pair='z'), _wsp('f7', 1100, pair='z')])
_wsfilm = lambda p: p.media.startswith('f')
_wsnames = lambda: [[p.media for p in strip] for strip in _wl.strips(_wsc, _wsfilm)]
ok(_wsnames() == [['f1', 'f2', 'f3']], f'wall: photos to develop on one strip; a print or an upright photo cuts it, a pair keeps to itself ({_wsnames()})')
_wl.tidy(_wsc, _wlh, lambda p: 150, _wl.strips(_wsc, _wsfilm))
ok([round(p.x) for p in _wsc.ordered()][:6] == [180, 348, 498, 648, 816, 984] and _wsnames() == [['f1', 'f2', 'f3']], f'wall: no gap between the frames of a strip ({[round(p.x) for p in _wsc.ordered()]})')
_wsmoved = next(p for p in _wsc.pieces if p.media == 'f3'); _wsc.pieces = [p for p in _wsc.pieces if p is not _wsmoved]; _wl.drop(_wsc, _wsmoved, 400)
ok(_wsnames() == [['f1', 'f3', 'f2']], f'wall: the photos of a strip can be put in another order ({_wsnames()})')
_wsc.tidy = False; ok(_wsnames() == [], 'wall: laid out by hand, each photo keeps its place')
from carnet import wall_paper as _wp
ok(_wp.edges(True, 0.7) == _wp.edges(True, 1.5) == _wp.MARGINS and _wp.edges(False, 0.7) == _wp.edges(False, 1) == _wp.FILM and _wp.edges(False, 1.5) == _wp.FILM_UPRIGHT, 'wall: a print once developed, film until then, turned for an upright photo')
ok(all(abs(_wp.width(e, _wp.height(e, 240, r), r) - 240) < 1e-6 for e in (_wp.MARGINS, _wp.FILM, _wp.FILM_UPRIGHT) for r in (0.5, 0.75, 1.5)), 'wall: the width of a paper and its height agree')
# pairs, what a wall is for, and reading it
_wmP = _wl.Piece
def _wmch(): return [_wl.Chapter('One', [_wmP('photo', 180, 18, 200, 'a'), _wmP('photo', 400, 18, 200, 'b'), _wmP('photo', 620, 30, 100, 'c')]), _wl.Chapter('Two', [_wmP('photo', 180, 18, 200, 'd')], 'Words')]
_wmc = _wmch(); _wl.join(_wmc, _wmc[1].pieces[0], _wmc[0].pieces[0])
ok(_wl.photos(_wmc) == ['a', 'd', 'b', 'c'] and [round(p.x) for p in _wmc[0].ordered()] == [180, 388, 606, 826] and set(_wl.pairs(_wmc)) == {'a', 'd'}, 'wall: two prints made a pair, the others make room')
ok(_wl.dump(_wl.parse(_wl.dump(_wmc))) == _wl.dump(_wmc), 'wall: pairs are kept')
_wmc[0].pieces[1].x = 300; ok(_wl.photos(_wmc)[:2] == ['a', 'd'], 'wall: nothing comes between the two prints of a pair')
_wl.tidy(_wmc[0], _wlh); ok(_wmc[0].ordered()[1].x == 180 + 200 + _wl.PAIR_GAP, 'wall: tidied, a pair stays close')
_wmc[0].pieces = [p for p in _wmc[0].pieces if p.media != 'd']; _wl.mend(_wmc); ok(not _wl.pairs(_wmc), 'wall: a print alone is no longer a pair')
ok(_wl.dump(_wl.parse('[{"title": "A", "for": {"most": 10}, "items": []}]')) == _wl.dump([_wl.Chapter('A')]), 'wall: what a wall had been prepared for is let go')
_wmc = _wmch(); _wl.join(_wmc, _wmc[0].pieces[0], _wmc[0].pieces[1])
ok([(s.chapter, s.text, [p.media for p in s.prints]) for s in _wl.steps(_wmc)] == [(0, '', ['a', 'b']), (0, '', ['c']), (1, 'Words', []), (1, '', ['d'])], 'wall: read step by step')
_wmold = _wl.parse('[{"title": "A", "tidy": true, "items": [{"kind": "photo", "media": "a", "x": 180, "y": 18, "w": 210, "doubt": true}]}]')
ok(_wl.photos(_wmold) == ['a'] and 'doubt' not in _wl.dump(_wmold), 'wall: a photo marked by an older Carnet stays where it was, without its mark')
# the PDF: pairs on one page
_wmpp = lambda photos, page='portrait', **k: [(p.kind, p.numbers) for p in pt.preview(pt.Pitch('T', photos=photos, page=page, **k), {})][1:]
_wmph = lambda pair='', chapter=0, path=None: pt.Photo(path or _pvland, 'Caption', pair=pair, chapter=chapter)
ok(_wmpp([_wmph(), _wmph(), _wmph()]) == [('photos', (1, 2)), ('photos', (3,))], 'PDF: two photos that lie across share a page')
ok(_wmpp([_wmph(), _wmph('x'), _wmph('x'), _wmph()]) == [('photos', (1,)), ('photos', (2, 3)), ('photos', (4,))] and _wmpp([_wmph('x'), _wmph('x')], 'landscape') == [('photos', (1, 2))], 'PDF: a pair shares a page, whatever its direction')
ok(_wmpp([_wmph(chapter=1)], chapters=[('One', ''), ('Two', ''), ('Three', '')]) == [('chapter', (2,)), ('photos', (1,))], 'PDF: a chapter without text nor photos is left out')
_wlw = _wldb.save_wall(_Wall(None, _wlp.id, ' The story ', _wl.dump(_wlch)))
ok([w.title for w in _wldb.walls(_wlp.id)] == ['The story'], 'wall: kept')
# notes: what Gemma answers, and what is kept
_pnn = _pn.names_of('Here it is:\n- PERSON | Ibrahim Moussa | 34 ans, chauffeur\n**Person | Hadiza A.** | vend du mil, pas de photo de face !!\nPERSON | ibrahim moussa | again\nPERSON | Paul | -\nPERSON | Alhassane OUMAROU - Secrétaire général | \nPRODUCT | Mil | 350 F / kg\nPLACE | Agadez\nMil | 350 F\nNONE\n')
ok([(n.name, n.about, n.anonymous) for n in _pnn] == [('Ibrahim Moussa', '34 ans, chauffeur', False), ('Hadiza A.', 'vend du mil, pas de photo de face !!', True), ('Paul', '', False), ('Alhassane OUMAROU', 'Secrétaire général', False)] and _pn.names_of('NONE') == [] == _pn.names_of('PERSON | NONE'), f'notes: names, what is said, who asked for anonymity; goods and places are not people ({_pnn})')
ok([(n.name, n.about, n.anonymous) for n in _pn.names_of('Samir K. | PERSON | Samir K. : ne pas donner son nom\nPERSON | Lea B.: 12 ans')] == [('Samir K.', 'ne pas donner son nom', True), ('Lea B.', '12 ans', False)] and _pn.names_of('PERSON | Nom : Dupont')[0].name == 'Nom : Dupont', 'notes: a request not to be named, written with the name, is seen')
_pnhide = ('ne veut pas être citée', 'ne veut pas apparaître', 'ne veut pas être vue', 'identité à protéger', 'ne pas diffuser', 'sous pseudonyme', 'wants to stay unnamed', 'keep her out of it', 'no quiere que la nombren', 'sin foto', 'sin nombre', 'que no salga su cara', "don't use her name", 'pas de photo de lui', 'anónimo', 'ne pas le mentionner', 'no pictures of the kids', 'cannot be identified, police source', "please don't put her in the paper", 'asked me to change his name', 'cambiar el nombre', 'prefiere que no se sepa quién es', 'voix à modifier', 'préfère rester discrète', 'elle a peur des représailles, prénom seulement', 'de dos uniquement', 'first name only')
_pnfine = ('photographe, 41 ans', 'no phone', 'pas le temps le lundi', 'cité des Lilas, 3e étage', 'vue au marché', 'nombreuse famille', '3 enfants, sans travail', 'no email', 'publiciste', 'sale mil y arroz', 'Head of publishing', 'a pris des photos de la crue', 'ne parle pas français', 'sin trabajo desde enero', 'change de métier en mai', 'vend des journaux', 'met her at the paper mill')
ok([t for t in _pnhide if not _pn.asks_to_hide(t)] == [] == [t for t in _pnfine if _pn.asks_to_hide(t)], f'notes: a request to be hidden, in other words and in Spanish ({[t for t in _pnhide if not _pn.asks_to_hide(t)]}, {[t for t in _pnfine if _pn.asks_to_hide(t)]})')
ok([(n.name, n.about) for n in _pn.names_of('ORGANISATION | OFFICE DES EAUX | \nPERSON | Rokhaya | \nPERSON | BENSALEM-VIDAL | \nOTHER | Ingénieure | ')] == [('Rokhaya BENSALEM-VIDAL', '')] and len(_pn.names_of('PERSON | Paul | 12 ans\nPERSON | MARIE D. | \nPERSON | Awa | \nPERSON | Issa | ')) == 4, 'notes: a name on two lines of a card is one person')
ok(_pn.names_of('PERSON | ÉTIENNE CARVALHO | MÉDECIN 1871 - 1932\nPERSON | Foyer des Pêcheurs | mardi') == [] and len(_pn.names_of('\n'.join(f'PERSON | Nom{chr(65 + n)} Untel | {n} ans' for n in range(20)))) == 20, 'notes: nobody of a plaque, and a long list whole')
ok(_pn.names_of('PERSON | Rue Victor Hugo\nPERSON | École Jean Jaurès | \nPERSON | Martin Luther King Street\nPERSON | Boulevard de la République') == [] and [n.name for n in _pn.names_of('PERSON | Placide Rueda\nPERSON | Hugo Pontier\nPERSON | Victor Street-Hall')] == ['Placide Rueda', 'Hugo Pontier', 'Victor Street-Hall'], 'notes: a street named after someone is not a person')
def _pnids(answer): return [(n.name, n.about) for n in _pn.names_of(answer)]
ok(_pnids('Duvernois | PERSON | Clémence Duvernois | \nDIJON | PLACE | DIJON | Place of birth') == [('Clémence Duvernois', '')], 'notes: an identity card, the text before what it is')
ok(_pnids('DUVERNOIS | PERSON | DUVERNOIS | Nom / Surname\nx | PERSON | Clémence | Prénoms / Given names\nx | PERSON | Odile |\nDIJON | PLACE | DIJON |') == [('Clémence Odile DUVERNOIS', '')], 'notes: the surname and the given names of a card are one person')
ok(_pnids('Duvernois | PERSON | DUVERNOIS | Given names: Clémence; Age: 39; Place of birth: Dijon; Document No: X4RTBPFW4 | None') == [('Clémence DUVERNOIS', '')], 'notes: a card said on one line: one person, its number not kept')
ok(_pnids('Duverno | PERSON | DUVERNOIS | Surname\nx | PERSON | Clémence, Odile, Jeanne\nDIJON | PLACE | DIJON |') == [('Clémence DUVERNOIS', '')], 'notes: a card, the given names without their label')
ok(_pnids('PERSON | Marthe | nom changé\nPERSON | Paul | nommé en 2019') == [('Marthe', 'nom changé'), ('Paul', 'nommé en 2019')] and _pnids('PERSON | Marthe | nom changé\nPERSON | Paul | prénom usuel') == [('Marthe', 'nom changé'), ('Paul', 'prénom usuel')], 'notes: two people of a notebook stay two')
_pncase = {n: _pn.usual_case(n) for n in ('Clémence DUVERNOIS', 'JEAN-MARC LE GOFF', "Aoife O'BRIEN", "Jeanne D'ARC", 'Éléonore DE LA TOUR', 'JP MARTIN', 'Hadiza A.', 'Solenn Kervadec', 'Ian McDonald', 'ÉMILE ZOLA', 'DU PONT Marie', 'Henri IV')}
ok(list(_pncase.values()) == ['Clémence Duvernois', 'Jean-Marc Le Goff', "Aoife O'Brien", "Jeanne d'Arc", 'Éléonore de La Tour', 'JP Martin', 'Hadiza A.', 'Solenn Kervadec', 'Ian McDonald', 'Émile Zola', 'Du Pont Marie', 'Henri IV'], f'notes: names without their capitals ({_pncase})')
ok(all(_pn.asks_to_hide(t) for t in ('visage flouté', 'flouter le visage', 'ne veut pas être reconnue', 'ne pas citer', "ne pas l'identifier", 'pas de prénom', 'ne veut pas être photographiée', 'do not identify', 'off the record', 'photo refusée', "refuse d'être filmé", "don't show")), 'notes: other ways to ask not to be shown')
ok(all(_pn.asks_to_hide(t) for t in ('ne pas nommer', 'veut rester anonyme', 'no name please', 'do not show face', 'sans visage', 'nom changé')) and not any(_pn.asks_to_hide(t) for t in ('photographe, 41 ans', 'no phone', 'pas le temps le lundi', 'sans emploi, photographe', '34 ans, chauffeur, 2 enfants', 'Paris Match', 'nommé en 2019')), 'notes: "no photo", "do not name" are seen, not more')
ok(_pn.clean('{"names": [{"name": 4}, {"name": "A", "photos": ["x", 3]}], "lines": [[0, 0, 2, 1], [0, 0, 1, 1]]}') == '{"names":[{"name":"A","about":"","anonymous":false,"person":"","photos":["x"]}],"lines":[[0.0,0.0,1.0,1.0]]}' and _pn.clean('[') == _pn.dump(_pn.Read()) and _pn.clean('') == '', 'notes: checked when they come from elsewhere')
ok(not _pn.looks_like_note([(0, 0, .9, .1)]) and not _pn.looks_like_note([(0, 0, .1, .02)] * 3) and _pn.looks_like_note([(0, 0, .4, .1)] * 2), 'notes: a sign or a brand is not a note')
ok(_pn.looks_like_note([(0, 0, .07, .04)] * 6) and not _pn.looks_like_note([(0, 0, .07, .04)] * 4) and not _pn.looks_like_note([(0, 0, .02, .01)] * 9), 'notes: an identity card held in the hand, small in the photo')
ok([(n.name, n.anonymous) for n in _pn.names_of('OTHER | Marthe D. - ne pas nommer\nOTHER | Pas de photo\nOTHER | Tomates | 3 €\nPLACE | Doëlan | ne pas citer')] == [('Marthe D.', True)], 'notes: someone who asks not to be named is never passed over')
from carnet import ocr as _oc
def _oclines(*lines): return [_oc.Line([(w, c) for w in t.split()]) for t, c in lines]
_ocid = _oclines(("CARTE NATIONALE D'IDENTITÉ / IDENTITY CARD", 90), ('NOM / Surname', 60), ('DUVERNOIS', 92), ('Ex >', 40), ('Clémence, Odile', 95), ('F FRA 14 03 1987', 90), ('DIJON', 95))
ok(_oc.identity(_ocid) == 'Clémence Odile DUVERNOIS' and _oc.identity(_oclines(('Nom', 90), ('DUVERNOIS', 92), ('Clémence', 95))) == '', 'ocr: the names of an identity card, by their labels, its other label misread')
ok(_oc.identity(_ocid[:4] + _ocid[5:]) == '', 'ocr: the given names misread, the place of birth is not taken for them')
ok(_oc.identity(_oclines(('Passeport', 90), ('Nom : DURAND', 90), ('Prénom(s) : Paul', 90))) == 'Paul DURAND', 'ocr: the names beside their labels')
_octable = _oc.parse('level\tpage\n' + '\n'.join('\t'.join(('5', '1', '1', '1', str(l), str(w), '0', '0', '9', '9', str(c), t)) for l, w, c, t in ((1, 1, 91.5, 'Solenn'), (1, 2, 88, 'Kervadec'), (2, 1, 12, '|'), (3, 1, 40, 'Qmpr'))))
ok([(l.text, l.sure) for l in _octable] == [('Solenn Kervadec', True), ('Qmpr', False)], 'ocr: the table of Tesseract, in lines')
ok(_oc.well_read(_octable[:1], 1) and not _oc.well_read(_octable, 2) and not _oc.well_read(_octable[:1], 4), 'ocr: not trusted when words are unsure or lines passed over')
# the note is looked at; a long printed text is given as it was read
import numpy as _pnnp
_pnasked = []; _pnreal = _gm.ask, _pn.ocr.program, _pn.ocr.languages, _pn.ocr.read
def _pnask(model, request, image, cancel, **options): _pnasked.append((image is not None, options['grammar'] == _pn.GRAMMAR)); return 'PERSON | Awa DIALLO | 41 ans' + ('' if image else '\\nPERSON | Nobody Here')
_gm.ask, _pn.ocr.program, _pn.ocr.languages = _pnask, lambda: 'tesseract', lambda *_a: 'fra'
_pncv = sys.modules.get('cv2'), _pn.writing_only, _pn._contrasted; sys.modules['cv2'] = types.SimpleNamespace(IMWRITE_JPEG_QUALITY=1, imencode=lambda *_a: (True, _pnnp.zeros(3, 'uint8'))); _pn.writing_only, _pn._contrasted = lambda i, _l: i, lambda p: p
def _pnlines(count): return lambda *_a: _oclines(*[('Awa DIALLO 41 ans', 95)] * count)
try:
    _pn.ocr.read = _pnlines(4); _pnshort = _pn.read_names(_pnnp.full((300, 400, 3), 255, 'uint8'), [], Path('m')); _pn.ocr.read = _pnlines(14); _pnlong = _pn.read_names(_pnnp.full((300, 400, 3), 255, 'uint8'), [], Path('m'))
finally:
    _gm.ask, _pn.ocr.program, _pn.ocr.languages, _pn.ocr.read = _pnreal
    _pncv0, _pn.writing_only, _pn._contrasted = _pncv; sys.modules.pop('cv2')
    if _pncv0 is not None: sys.modules['cv2'] = _pncv0
ok(_pnasked == [(True, True), (False, True)] and [n.name for n in _pnshort] == [n.name for n in _pnlong] == ['Awa Diallo'], f'notes: a card is looked at, a long printed text given as read, nobody else kept ({_pnasked})')
_pnnear = _pn.around(_wlc, [_wla, _wlb, _wlc, _wlraw])
ok([(a, [m.uuid for m in r]) for a, r in _pnnear] == [(-7200, [_wla.uuid]), (-3600, [_wlb.uuid]), (10800, [_wlraw.uuid])], 'notes: the photos taken around it')
ok([(m.uuid, n.name) for m, n in _pn.named_by(_wla.uuid, [_wla, _wlc], {'u1'})] == [(_wlc.uuid, 'Hadiza A.')], 'notes: a photo knows the note that named it')
_pnlink = types.SimpleNamespace(uuid='note', is_note=True, note_read=_pn.dump(_pn.Read([_pn.Name('A. Ruis', person='u1', photos=['p1'])])))
ok([len(_pn.named_by(p, [_pnlink], w)) for p, w in (('p1', {'u1'}), ('p2', {'u1', 'u9'}), ('p2', {'u9'}), ('p1', set()))] == [1, 1, 0, 0], 'notes: shown on every photo the linked person is in, and no longer once they are taken off')
# another computer, an older Carnet, a backup
_wldir = _wltmp / 'sync'; _wldir.mkdir(); _wlo = Database(_wltmp / 'b' / 'carnet.db')
_wlsync.synchronize(_wldb, _wldir); _wlsync.synchronize(_wlo, _wldir)
_wlgot = _wlo.media_by_uuid(_wlc.uuid); _wlgp = _wlo.list_projects()[0]
ok(_wlgot.note == _NOTE and _wlgot.note_read == _wlc.note_read and _wlo.media_by_uuid(_wlb.uuid).veiled, 'sync: veils and notes follow')
ok([(w.title, w.content) for w in _wlo.walls(_wlgp.id)] == [('The story', _wl.dump(_wl.parse(_wl.dump(_wlch))))], 'sync: walls follow')
_wldb.save_wall(dataclasses.replace(_wlw, content=_wlold)); _wlsync.synchronize(_wldb, _wldir); _wlsync.synchronize(_wlo, _wldir)
ok([_wl.only_photos(w.content) for w in _wlo.walls(_wlgp.id)] == [True], 'sync: the papers an older Carnet sends are not kept')
_wldb.conn.execute("INSERT OR REPLACE INTO local_settings (key, value) VALUES ('quote_signs:p', 'x')"); _wldb.conn.execute('DROP TABLE stories'); _wldb.conn.execute(f'PRAGMA user_version = {dbm.PHOTO_WALLS - 1}'); _wldb.conn.commit(); _wlwas = _wldb.walls(_wlp.id)[0]
ok('To do' in _wlwas.content, 'migration: a wall with papers, before'); _wldb.conn.close(); _wldb = Database(_wldb.path); _wlnow = _wldb.walls(_wlp.id)[0]
ok(_wlnow.content == _wl.dump(_wl.parse(_wlold)) and _wlnow.updated_at > _wlwas.updated_at and not _wldb.get_setting('quote_signs:p') and b'To do' not in Path(_wldb.path).read_bytes(), 'migration: the papers and sentences of the walls erased, the photos kept')
ok(_wlsync._marks({}, _wlb) == (True, '', '') and _wlsync._marks({}, None) == (False, '', '') and _wlsync._marks({'veiled': 1, 'note': 'x', 'note_read': 3}, _wlb) == (False, '', ''), 'sync: an older Carnet does not lift a veil; unknown values left out')
_wldb.delete_wall(_wlw.id); _wlsync.synchronize(_wldb, _wldir); _wlsync.synchronize(_wlo, _wldir)
ok(_wlo.walls(_wlgp.id) == [], 'sync: a wall deleted is deleted everywhere')
_wlw = _wldb.save_wall(_Wall(None, _wlp.id, 'Again', _wl.dump(_wlch)))
_wlzip = _wltmp / 'b.zip'; _wlbk.export_backup(_wldb, _wlzip); _wlr = Database(_wltmp / 'c' / 'carnet.db'); _wlbk.import_backup(_wlr, _wlzip)
_wlrp = _wlr.list_projects()[0]
ok([(w.title, w.content, w.uuid) for w in _wlr.walls(_wlrp.id)] == [('Again', _wl.dump(_wl.parse(_wlw.content)), _wlw.uuid)] and _wlr.media_by_uuid(_wlc.uuid).note_read == _wlc.note_read and _wlr.media_by_uuid(_wlb.uuid).veiled, 'backup: walls, veils and notes come back')
if Gtk.init_check():
    # the wall in full screen: F11 or F, Escape goes back before closing
    from gi.repository import Gdk as _wfGdk
    from carnet.wall_window import WallWindow as _WfWall
    _wfsaid = []
    _wffake = types.SimpleNamespace(
        full=False, _loupe_uuid='', _selected=[], get_visible_dialog=lambda: None,
        is_fullscreen=lambda: _wffake.full, close=lambda: _wfsaid.append('close'),
        _close_loupe=lambda: (_wfsaid.append('loupe'), setattr(_wffake, '_loupe_uuid', '')),
        fullscreen=lambda: setattr(_wffake, 'full', True),
        unfullscreen=lambda: setattr(_wffake, 'full', False))
    _wffake._toggle_fullscreen = lambda: _WfWall._toggle_fullscreen(_wffake)
    def _wfkey(key):
        _WfWall._on_key(_wffake, None, key, 0, _wfGdk.ModifierType(0))
        return _wffake.full
    _wfstates = [_wfkey(k) for k in (_wfGdk.KEY_F11, _wfGdk.KEY_F11, _wfGdk.KEY_f)]
    _wffake._loupe_uuid = 'x'
    _wfstates += [_wfkey(k) for k in (_wfGdk.KEY_F11, _wfGdk.KEY_F11, _wfGdk.KEY_Escape, _wfGdk.KEY_Escape, _wfGdk.KEY_Escape)]
    ok(_wfstates == [True, False, True, False, True, True, False, False] and _wfsaid == ['loupe', 'close'], f'wall: full screen with F11, left by Escape ({_wfstates}, {_wfsaid})')
    # read: what is taken off the wall leaves the reading, and comes back when undone
    from carnet.wall_reading import Reading as _WrReading
    _wrc = [_wl.Chapter('A', [_wl.Piece('photo', x=180 + 100 * i, media=m) for i, m in enumerate('abc')])]; _wrsaid = []
    def _wroff(pieces):
        _wrc[0].pieces = [p for p in _wrc[0].pieces if not any(p is q for q in pieces)]
    _wrr = types.SimpleNamespace(place=1, _left=lambda: _wrsaid.append('left'), _take_off=_wroff)
    _wrr._read = lambda: (setattr(_wrr, 'steps', _wl.steps(_wrc)), bool(_wrr.steps))[1]
    _wrr.show_step = lambda i: (setattr(_wrr, 'place', i), _wrsaid.append(''.join(p.media for p in _wrr.steps[i].prints)))
    _wrr.again = lambda: _WrReading.again(_wrr); _wrr._read()
    _wrall = _wrc[0].pieces
    _WrReading.take_off(_wrr); _WrReading.take_off(_wrr); _wrc[0].pieces = _wrall[:2]; _wrr.again()
    _wrc[0].pieces = _wrall[:1]; _wrr.again(); _WrReading.take_off(_wrr)
    ok(_wrsaid == ['c', 'a', 'b', 'a', 'left'], f'wall: read, a photo taken off gives way to the next, and is shown again when undone ({_wrsaid})')
    # in a tidy chapter every photo has the same height, upright or not, and all are resized together
    _wzshapes = {'a': (_wp.FILM, 2 / 3), 'b': (_wp.FILM, 0.75), 'c': (_wp.FILM, 2 / 3), 'd': (_wp.MARGINS, 2 / 3), 'u': (_wp.FILM_UPRIGHT, 1.5), 'v': (_wp.MARGINS, 1.5)}
    _wzc = _wl.Chapter('A', [_wl.Piece('photo', x=180 + 10 * i, w=w, media=m) for i, (m, w) in enumerate([('a', 210), ('b', 150), ('c', 210), ('d', 400), ('u', 90), ('v', 100)])])
    _wzw = types.SimpleNamespace(chapters=[_wzc], _items=dict, _new_shape=lambda u, _i: _wzshapes[u], _scale=1, _top=lambda _i: 0, _where=lambda _p: 0, _save=lambda: None)
    for _wzname in ('_shape', '_on_strip', '_measure', '_level', '_alone', '_size', '_put_tidy', '_resize_all', '_tidy'):
        setattr(_wzw, _wzname, types.MethodType(getattr(_WfWall, _wzname), _wzw))
    _wztall = lambda: {round(_wzw._size(p)[1]) for p in _wzc.pieces}
    _wzseen = lambda: {round((_wzw._size(p)[0] - _wzshapes[p.media][0][0] - _wzshapes[p.media][0][2]) * _wzshapes[p.media][1]) for p in _wzc.pieces}
    _wzw._measure()
    ok(_wztall() == {180} and _wzseen() == {148}, f'wall: an upright photo is as high as the others, its picture too ({_wztall()}, {_wzseen()})')
    ok([p.w for p in _wzc.pieces] == [210, 150, 210, 400, 90, 100], 'wall: showing them at one height changes nothing of what is kept')
    _wzw._widgets = {id(p): types.SimpleNamespace(set_size_request=lambda *_a: None) for p in _wzc.pieces}; _wzw.canvas = types.SimpleNamespace(move=lambda *_a: None)
    _wzw._resize_all(_wzc, 132); _wzw._measure()
    ok(_wztall() == {132} and [round(p.x) for p in _wzc.pieces[:3]] == [180, 336, 475], f'wall: one photo resized, the whole chapter is ({[round(p.x) for p in _wzc.pieces[:3]]})')
    _wzkept = _wl.parse(_wl.dump([_wzc, _wl.Chapter('B')]))
    ok([c.tall for c in _wzkept] == [132, 0] and '"tall": 132' in _wl.dump([_wzc]) and 'tall' not in _wl.dump([_wl.Chapter('B')]), 'wall: the height chosen for a chapter is kept')
    ok([c.tall for c in _wl.parse('[{"tidy": true, "tall": 9000}, {"tidy": true, "tall": "x"}]')] == [_wl.TALLEST, 0], 'wall: a height that makes no sense is not taken')
    _wzw._resize_all(_wzc, 9000); ok(_wztall() == {_wl.TALLEST}, 'wall: a photo keeps within its chapter')
    _wzw._resize_all(_wzc, 132); _wzw._tidy(_wzc); _wzw._measure()
    ok(not _wzc.tidy and _wztall() == {132}, 'wall: laid out by hand, the photos stay as large as they were shown')
    _wzc.pieces[4].w = 80; _wzw._measure(); ok(len(_wztall()) == 2, 'wall: laid out by hand, each photo has its own size')
    _wzw._tidy(_wzc); _wzw._measure(); ok(_wzc.tidy and _wztall() == {132}, 'wall: tidy again, one height again')
    # the photos offered under the wall: the choice of the Export card
    from carnet.export_page import ExportCard as _TyE
    from gi.repository import GObject as _TyG
    from carnet.import_dialog import ImportDialog as _TyI
    import threading as _tyth
    _tygone = _tyth.Event(); _tygone.set()
    ok(_TyI._scanned(None, [], _tygone) is False and _TyI._scan_failed(None, 'x', _tygone) is False, 'import: what a source left behind found is not shown')
    _tyset = {'deliver_stars:t': '0', 'deliver_label:t': '2'}
    _tydb = types.SimpleNamespace(get_setting=lambda k, d='': _tyset.get(k, d), set_setting=_tyset.__setitem__, anonymous_people=lambda: {7})
    _tycard = _TyE.__new__(_TyE); _TyG.GObject.__init__(_tycard)
    _tycard.window = types.SimpleNamespace(db=_tydb, project=types.SimpleNamespace(uuid='t'), media=None)
    _tycard._selection_group(); _tycard.camera_check = Gtk.CheckButton(); _tycard._show = lambda: None
    _tyfills = []; _tycard.connect('choice', lambda _c: _tyfills.append(1)); _tycard.load_choice()
    _tywall = types.SimpleNamespace(_exports=_tycard); _typop = _WfWall._choice_popover(_tywall)
    _tylist = _typop.get_child().get_first_child(); _tyrows = [_tylist.get_row_at_index(i) for i in range(3)]
    _tyfirst = (_tyrows[0].get_selected(), _tyrows[1].get_selected(), _tyrows[2].get_active(), _tycard.selection().stars, len(_tycard.selection().labels))
    _tyrows[0].set_selected(4); _tyrows[1].set_selected(0)
    ok(_tyfirst == (0, 2, True, 0, 1) and _tyset['deliver_stars:t'] == '4' and _tycard.selection().stars == 4 and not _tycard.selection().labels, f'wall: the choice made under it is that of Export ({_tyfirst}, {_tyset})')
    _tycard.anonymous_row.set_active(False); _tycard.stars_row.set_selected(1)
    ok(not _tyrows[2].get_active() and _tyrows[0].get_selected() == 1 and len(_tyfills) == 5, f'wall: and the other way round, told each time ({len(_tyfills)})')
    # one day of these photos
    _tdi = [types.SimpleNamespace(raw=None, media=types.SimpleNamespace(uuid=u, day=d, captured_at=d, rel_path=u, veiled=False, caption='')) for u, d in (('a', '2026-12-01'), ('b', '2026-12-02'), ('c', '2026-12-02'), ('n', ''))]
    _tdw = types.SimpleNamespace(chapters=[_wl.Chapter('A')], _unveiled=False, _texture=lambda _i: None, _ratio=lambda _i: 2 / 3, _show_later=lambda *_a: None, _exports=types.SimpleNamespace(selection=lambda: types.SimpleNamespace(wants=lambda _m: True, stars=3, labels=[])),
                                 page=types.SimpleNamespace(_items=_tdi, project=types.SimpleNamespace(start_date='2026-12-01', end_date='2026-12-09')))
    _tdsaid = []; _tdw._tray_says = _tdsaid.append; _tdw._offer_piece = lambda *_a: None; _tdw._choice_popover = Gtk.Popover
    for _tdname in ('_build_tray', '_fill_photos', '_fill_tray_days', '_day_name', '_on_tray_day', '_peek_off'):
        setattr(_tdw, _tdname, types.MethodType(getattr(_WfWall, _tdname), _tdw))
    def _tdrows():
        rows = []
        while (row := _tdw.tray_days.get_row_at_index(len(rows))) is not None: rows.append(row)
        return [(row.day, row.get_child().get_last_child().get_label()) for row in rows]
    _tdbar = _tdw._build_tray(); _tdw._fill_photos()
    ok(_tdrows() == [('', '4'), ('2026-12-01', '1'), ('2026-12-02', '2')] and _tdw.when.get_visible() and list(_tdw._thumbs) == ['n', 'a', 'b', 'c'], f'wall: the days of the photos that wait under it ({_tdrows()})')
    _tdw._on_tray_day(None, _tdw.tray_days.get_row_at_index(2))
    from carnet.widgets import PhotoThumb as _TTh
    _tth = _TTh(72, None, 2 / 3); _tths = [[_tth.measure(o, -1)[1] for o in (Gtk.Orientation.HORIZONTAL, Gtk.Orientation.VERTICAL)]]
    for _tw, _thh in ((20, 30), (60, 20)):
        _tth.set_paintable(Gdk.Paintable.new_empty(_tw, _thh)); _tths.append([_tth.measure(o, -1)[1] for o in (Gtk.Orientation.HORIZONTAL, Gtk.Orientation.VERTICAL)])
    ok(_tths == [[108, 72], [48, 72], [216, 72]], f'thumbnails: whole photos, of one height ({_tths})')
    _tth.widest = 108; ok(_tth.sides() == (108, 36), 'thumbnails: in a list, a panorama is less high')
    ok(list(_tdw._thumbs) == ['b', 'c'] and _tdw.tray_days.get_selected_row().day == '2026-12-02' and _tdw.tray_count.get_label().startswith('Day 2'), f'wall: only those of the day chosen ({_tdw.tray_count.get_label()})')
    _tdw.chapters[0].pieces = [_wl.Piece('photo', media=m) for m in 'bc']; _tdw._fill_photos()
    ok(not _tdw._thumbs and len(_tdsaid) == 1 and _tdrows()[-1] == ('2026-12-02', '0'), f'wall: a day all on the wall is said so, and stays chosen ({_tdrows()})')
    _tdw._on_tray_day(None, _tdw.tray_days.get_row_at_index(0)); ok(list(_tdw._thumbs) == ['n', 'a'], 'wall: every day again')
    # under the pointer, a photo of the tray is seen larger
    _tpseen = []
    for _tpratio, _tpveiled, _tpcaption in ((2 / 3, False, 'Words'), (1.5, True, '')):
        _tpw = types.SimpleNamespace(_ratio=lambda _i: _tpratio, _texture=lambda _i: None, _unveiled=False)
        _tpbox = _WfWall._preview(_tpw, types.SimpleNamespace(media=types.SimpleNamespace(veiled=_tpveiled, caption=_tpcaption)))
        _tppic = _tpbox.get_first_child().get_child(); _tpnext = _tpbox.get_first_child().get_next_sibling()
        _tpseen.append((*_tppic.get_size_request(), _tppic.has_css_class('veiled'), _tpnext and _tpnext.get_label()))
    ok(_tpseen == [(360, 240, False, 'Words'), (240, 360, True, None)], f'wall: a photo of the tray seen larger, a hidden one stays hidden ({_tpseen})')
    # Files: a file shown where it is kept, by the file manager
    from carnet import files_page as _sfp
    _sfsaid, _sfshown = [], []; _sfwhere = [Path(tempfile.mkdtemp()) / 'a.pdf']; _sfwhere[0].write_text('x')
    _sfpage = types.SimpleNamespace(db=types.SimpleNamespace(stored_path=lambda _s: _sfwhere[0]), window=types.SimpleNamespace(toast=_sfsaid.append))
    _sfgtk = _sfp.Gtk; _sfp.Gtk = types.SimpleNamespace(FileLauncher=types.SimpleNamespace(new=lambda f: types.SimpleNamespace(open_containing_folder=lambda *_a: _sfshown.append(f.get_path()))))
    _sfp.FilesPage._show_in_folder(_sfpage, None); _sfwhere[0] = None; _sfp.FilesPage._show_in_folder(_sfpage, None); _sfp.Gtk = _sfgtk
    ok(len(_sfshown) == 1 and _sfshown[0].endswith('a.pdf') and len(_sfsaid) == 1, 'files: shown in its folder, or said to be missing')
    # Media: the filters above it, and the order
    from carnet import media_filters as _mf, media_filter_bar as _mb2
    def _mfm(u, kind='photo', **k): return dbm.Media(None, 1, kind, f'Photos/{u}.jpg', f'{u}.jpg', k.pop('size', 1), u, uuid=u, **k)
    _mfall = [_mfm('a', category='street', people=[1], place='Kalo, Niger', latitude=17.0, longitude=8.0, camera='Nikon Z6III', lens='24-70', rating=3, label='red', captured_at='2026-12-02T10:00:00', size=5),
              _mfm('b', category='portrait', people=[1, 2], place='Bani, Niger', latitude=17.3, longitude=8.0, camera='Nikon Zf', lens='24-70', rating=0, captured_at='2026-12-01T10:00:00', size=9),
              _mfm('c', category='', place='', rating=-1, captured_at='', size=7), _mfm('d', 'video', category='street', place='Kalo, Niger', camera='Nikon Z6III', rating=5, captured_at='2026-12-03T10:00:00', size=2)]
    _mff = _mf.Filters(); _mff.learn(_mfall, {'a': dict(aperture=2.8, shutter=1 / 500, iso=100, focal=24), 'b': dict(aperture=7.1, iso=3200), 'c': {}})
    def _mfs(): return ''.join(m.uuid for m in _mfall if _mff.matches(m))
    _mfgot = [_mfs()]
    for _mfk, _mfv in ((_mf.CATEGORY, 'street'), (_mf.CATEGORY, 'portrait'), (_mf.CAMERA, _mf.fold('Nikon Zf'))): _mff.toggle(_mfk, _mfv); _mfgot.append(_mfs())
    ok(_mfgot == ['abcd', 'ad', 'abd', 'b'], f'filters: values of a kind add up, kinds narrow down ({_mfgot})')
    ok(_mff.counts(_mfall, _mf.CATEGORY) == {'portrait': 1} and _mff.counts(_mfall, _mf.CAMERA) == {_mf.fold('Nikon Z6III'): 2, _mf.fold('Nikon Zf'): 1}, 'filters: what each choice would show, its own kind left aside')
    _mff.clear(); _mff.toggle(_mf.PLACE, _mf.fold('Kalo, Niger')); _mfgot = [_mfs()]; _mff.radius = 10; _mfgot.append(_mfs()); _mff.radius = 50; _mfgot.append(_mfs()); _mff.toggle(_mf.PLACE, _mf.fold('Kalo, Niger'))
    ok(_mfgot == ['ad', 'ad', 'abd'] and _mff.radius == 0 and not _mff.active, f'filters: a place, then around it ({_mfgot})')
    _mfgot = []
    for _mfk, _mfv in ((_mf.PEOPLE, ''), (_mf.PLACE, ''), (_mf.CATEGORY, ''), (_mf.UNRATED, 0), (_mf.UNRATED, -1), (_mf.UNLABELLED, '')): _mff.clear(); _mff.toggle(_mfk, _mfv); _mfgot.append(_mfs())
    ok(_mfgot == ['cd', 'c', 'c', 'b', 'c', 'bcd'], f'filters: those without anyone, a place, a category, stars, a colour; the rejected ({_mfgot})')
    _mff.clear(); _mfall[1].veiled = True; _mff.toggle(_mf.VEILED, True); ok(_mfs() == 'b' and _mff.counts(_mfall, _mf.VEILED) == {True: 1}, 'filters: the hidden ones'); _mfall[1].veiled = False
    _mff.clear(); _mff.toggle(_mf.UNRATED, 0); _mff.set_rating(3); _mfgot = [_mfs()]; _mff.toggle(_mf.UNRATED, 0); _mfgot.append((_mff.rating, _mfs()))
    ok(_mfgot == ['ad', (0, 'b')], 'filters: stars, or not rated, never both')
    _mff.clear(); _mfa = _mf.APERTURE; _mfat = _mfa.nearest
    _mff.set_range('aperture', (_mfat(2.8), _mfat(4))); _mfgot = [_mfs()]; _mff.set_range('aperture', (_mfat(2.8), _mfat(8))); _mfgot.append(_mfs()); _mff.set_range('iso', (_mf.ISO.nearest(100),) * 2); _mfgot.append(_mfs())
    ok(_mfgot == ['a', 'ab', 'a'] and _mff.stop_counts(_mfall, _mfa) == {_mfat(2.8): 1}, f'filters: a range of apertures, then of ISO; those that say nothing are left out ({_mfgot})')
    ok([_mf.click(None, (3, 3)), _mf.click((3, 3), (5, 5)), _mf.click((3, 5), (4, 4)), _mf.click((3, 3), (3, 3)), _mf.click((3, 5), (0, 1))] == [(3, 3), (3, 5), (4, 4), None, (0, 5)], 'filters: one bar, then as far as another')
    _mfw = _mf.bars_of(_mf.SHUTTER, _mf.Counter({_mf.SHUTTER.nearest(1 / s): n for s, n in ((60, 5), (125, 9), (250, 9), (4000, 3), (32000, 1), (1 / 2, 1))}))
    ok(len(_mfw) == 10 and _mfw[0][0] == 0 and _mfw[-1][1] == len(_mf.SHUTTER.stops) - 1 and [b[0] - a[1] for a, b in zip(_mfw, _mfw[1:])] == [1] * 9 and _mf.bars_of(_mfa, _mf.Counter()) == [], f'filters: ten bars, those at the ends hold the rest ({[_mb2.bar_text(_mf.SHUTTER, b) for b in _mfw]})')
    ok([_mb2.range_text(_mfa, (_mfat(2.8), _mfat(5.6))), _mb2.range_text(_mf.ISO, (_mf.ISO.nearest(100),) * 2), _mb2.range_text(_mf.FOCAL, (_mf.FOCAL.nearest(24), _mf.FOCAL.nearest(70))), _mb2.range_text(_mf.SHUTTER, (0, _mf.SHUTTER.nearest(1 / 60)))] == ['f/2.8 – f/5.6', 'ISO 100', '24 – 70 mm', '≤ 1/60'], 'filters: a range, in words')
    _mff.clear(); _mff.toggle(_mf.CATEGORY, 'portrait'); _mfall[1].category = ''; _mff.learn(_mfall, {}); ok(not _mff.active and not _mff.stops, 'filters: a category no media has any more is no longer chosen'); _mfall[1].category = 'portrait'
    def _mfr(*a): r = _mf.ranks(_mfall, *a); return ''.join(sorted(r, key=r.get))
    ok([_mfr('taken', False), _mfr('taken', True), _mfr('rating', True), _mfr('size', False), _mfr('place', True)] == ['badc', 'dabc', 'dabc', 'dacb', 'adbc'], f"order: either way, what is not known last ({[_mfr('taken', False), _mfr('taken', True), _mfr('rating', True), _mfr('size', False), _mfr('place', True)]})")
    _mftold = []; _mfbar = _mb2.FilterBar(lambda: _mftold.append('filter'), lambda: _mftold.append('sort'))
    _mfbar.learn(_mfall, {1: 'Ana', 2: 'Bo'}, {}); _mfbar.look_at(_mfall)
    _mfbar.stars[2].emit('clicked'); _mfbar.dots['red'].emit('clicked'); _mfbar.kinds.set_active_name('photo'); _mfbar.filters.toggle(_mf.PEOPLE, 2); _mfbar.filters.toggle(_mf.PLACE, _mf.fold('Kalo, Niger')); _mfbar.filters.radius = 50; _mfbar.changed()
    ok([t for t, _c, _w in _mfbar.said()] == ['★ 3+', 'Red', 'Bo', 'Kalo · 50 km'] and _mfbar.badge.get_label() == '2' and _mfbar.chips.get_visible() and _mftold == ['filter'] * 4, f'filter bar: what is chosen is said ({[t for t, _c, _w in _mfbar.said()]})')
    [w() for _t, _c, w in _mfbar.said()]; _mfbar.changed(); ok(_mfbar.filters.kind == 'photo' and not _mfbar.said() and not _mfbar.chips.get_visible(), 'filter bar: each taken away; the kind stays')
    _mfbar.clear(); _mfbar.set_sort('rating', True); _mfbar.set_sort('rating', True); ok(_mfbar.kinds.get_active_name() == 'all' and _mftold[-1] == 'sort' and _mftold.count('sort') == 1 and _mfbar._sort_name.get_label() == 'Rating', 'filter bar: cleared; sorted once')
    _mfrows = [_mb2._Option(k, v, n) for k, v, n in ((_mf.CATEGORY, 'street', 'Street'), (_mf.CATEGORY, '', 'No category'), (_mf.UNRATED, 0, 'Not rated'), (_mf.UNLABELLED, '', 'No label'))]
    [_mb2.FilterMenu._header(r, b) for r, b in zip(_mfrows, [None, *_mfrows])]; ok([isinstance(r.get_header(), Gtk.Separator) for r in _mfrows] == [False, True, False, False], 'filter menu: a line before those without a category')
    from carnet.media_page import thumb_size as _mpts, count_text as _mpct
    ok([_mpct(k, n) for k, n in ((None, 4), ('photo', 1), ('video', 4), ('audio', 0))] == ['4 media', '1 photo', '4 videos', '0 sounds'], 'media: the count says what is looked at')
    ok([_mpts(s) for s in ('', '168', 171.0, '90', 900)] == [168, 168, 168, 120, 336], 'media: the size of the thumbnails, within its limits')
    from carnet.gear import gear_icon as _gicon
    _gigot = {n: _gicon(n).removeprefix('carnet-').removesuffix('-symbolic') for n in ('Nikon Z6III', 'Sony α7R V', 'Samsung NX500', 'Apple iPhone 15', 'Google Pixel 8', 'Samsung Galaxy S24', 'SM-S921B', 'Nothing A065', 'GoPro HERO12 Black', 'DJI Osmo Action 4', 'DJI Osmo Pocket 3', 'DJI FC3170', 'Hasselblad L2D-20c', 'Sony ILME-FX3', 'Canon XA40', 'Zoom H5', 'Tascam DR-40X', 'Leica Q3', 'Unknown camera')}
    ok(list(_gigot.values()) == ['camera-photo'] * 3 + ['phone'] * 5 + ['action-camera'] * 2 + ['camera-video', 'drone', 'drone', 'camera-video', 'camera-video', 'audio-input-microphone', 'audio-input-microphone', 'camera-photo', 'camera-photo'], f'gear: an icon for a phone, a drone, an action camera… ({_gigot})')
    # the map of the places; a choice leaves the list as it is
    from carnet import filter_map as _fmap; from carnet.geonames import distance_km as _fmkm
    ok(all(abs(_fmkm(17.0, 8.0, *p) - 50) < 1 for p in _fmap.ring(17.0, 8.0, 50)) and [_fmap.bubble_size(n, 100) for n in (1, 25, 100)] == [24, 30, 38], 'filter map: a circle of so many km; bubbles as big as their media are many')
    ok(abs(_fmap.zoom_level((-1, -90, 1, 90), 256, 256) - 1) < .01 and _fmap.zoom_level((17, 8, 17, 8), 300, 200) == 9, 'filter map: as close as shows all the places')
    ok(sorted(_fmap.most_of([((17.0, 8.0), 34), ((17.3, 7.8), 7), ((16.8, 6.9), 2), ((13.5, 2.1), 7), ((22.8, 5.5), 4)])) == [(17.0, 8.0), (17.3, 7.8)] and _fmap.most_of([]) == [], 'filter map: opened where most of the media are, not those far away')
    _fmgot = []; _fmm = _fmap.FilterMap(_fmgot.append); _fmm.fill([('kalo', 'Kalo, Niger', (17.0, 8.0), 9), ('bani', 'Bani, Niger', (17.3, 8.0), 2)]); _fmm.bubbles['bani'].emit('clicked'); _fmm.show_chosen({'bani', 'nowhere'}, 50)
    ok(_fmgot == ['bani'] and _fmm.bubbles['bani'].has_css_class('chosen') and not _fmm.bubbles['kalo'].has_css_class('chosen') and len(_fmm._rings) == 1 and _fmm.map.get_map_source() is None, 'filter map: a click chooses a place; its circle; nothing asked of the network before it is seen')
    _fmm.show_chosen(set(), 0); ok(not _fmm._rings, 'filter map: no more circle')
    _fmre = []; _mfbar.menu.reload = lambda: _fmre.append(1); _mfbar.look_at(list(_mfall)); _mfbar.look_at(_mfall[:2]); ok(len(_fmre) == 1, 'filter menu: filled again for other media only, not at each choice')
    ok(sorted((c, m.uuid) for c, m in (_mfbar.look_at(_mfall), _mfbar.menu._examples())[1].items()) == [('portrait', 'b'), ('street', 'd')], 'filter menu: the best photo of each category as its picture, never a rejected one')
    # a question asked above the media, in words
    from carnet import media_question as _mq
    from datetime import date as _mqdate
    def _mqm(u, day, hour, kind='photo', **k): return dbm.Media(None, 1, kind, f'{u}.jpg', f'{u}.jpg', 1, u, uuid=u, captured_at=f'{day}T{hour}:15:00', **k)
    _mqall = [_mqm('a', '2026-12-01', '08', people=[1], place='Kalo, Niger', category='portrait', rating=5), _mqm('b', '2026-12-02', '19', people=[1, 2], place='Bani, Niger', rating=3),
              _mqm('c', '2026-12-05', '23', place='Sora, Mali', category='street', caption='Two camels by the well'), _mqm('d', '2026-11-28', '15', kind='video', people=[2], place='Kalo, Niger', rating=-1), _mqm('e', '2025-12-02', '02', kind='audio', people=[3])]
    _mqwho = {1: 'Ana Ruiz', 2: 'Bo Diallo', 3: 'April Stone'}
    def _mqask(q, close=()):
        f = _mq.understand(q, _mqall, _mqwho, _mqdate(2026, 12, 6)); return ''.join(sorted(f.answer(_mqall, lambda m: textutils.fold(m.caption), close)))
    _mqwant = {'photos d’Ana': 'ab', 'Ana et Bo': 'b', 'Ana ou Bo': 'abd', 'photos of Bo without Ana': '', 'sans Ana': 'cde', 'photos sans personne': 'c', 'Bo in Niger': 'bd', 'à Kalo au Niger': 'ad', 'not in Kalo': 'bce',
               'hier': 'c', 'yesterday evening': '', 'hier soir': '', 'les photos du soir': 'b', 'la nuit': 'ce', 'le 2 décembre': 'be', 'December 2nd, 2026': 'b', '2/12/2026': 'b', '2026-12-02': 'b', 'du 1er au 5 décembre 2026': 'abc',
               'between 28 November and 2 December 2026': 'abd', 'depuis le 2 décembre 2026': 'bc', 'avant le 1 décembre 2026': 'de', 'l’après-midi du 28 novembre': 'd', 'en 2025': 'e', 'novembre': 'd', 'la semaine dernière': 'd', 'samedi': 'cd', 'samedi dernier': 'c',
               'après 18h': 'bc', 'before 9 am': 'ae', '3 étoiles': 'ab', 'les meilleures photos': 'a', 'rejected videos': 'd', 'April': 'e', 'photos de rue': 'c', 'portraits': 'a', 'videos and sounds': 'de',
               'où sont les chameaux ?': '', 'show me the camels': 'c', 'camels in Niger': '', 'Montre-moi toutes les photos': 'abc', 'le 3 ou le 5 décembre': 'c', 'last night': 'c'}
    _mqbad = {q: (_mqask(q), want) for q, want in _mqwant.items() if _mqask(q) != want}
    ok(not _mqbad, f'question: who, where, when, what, in French and in English ({_mqbad})')
    ok(_mqask('les chameaux de Sora', {'c', 'a'}) == 'c' and _mq.understand('photos d’Ana avec les chameaux du puits', _mqall, _mqwho).rest == 'les chameaux du puits', 'question: what is near in meaning, only among the media the rest of it asks for')
    ok(_mq.understand('photos d’Ana à Kalo le matin', _mqall, _mqwho).parts == ['Kalo', '05:00 – 12:00', 'Ana Ruiz', 'Photos'], 'question: what was understood is said')
    _mqgot = []; _mqbar = _mb2.FilterBar(lambda: _mqgot.append('filter'), lambda: None, ask=_mqgot.append)
    _mqbar.question.set_text(' Ana '); _mqbar.question.emit('activate'); _mqbar.filters.question = _mq.understand('Ana', _mqall, _mqwho); _mqbar.filters.answer = {'a', 'b'}; _mqbar.changed()
    ok(_mqgot == ['Ana', 'filter'] and [t for t, _c, _w in _mqbar.said()] == ['Ana'] and [m.uuid for m in _mqall if _mqbar.filters.matches(m)] == ['a', 'b'] and _mqbar.filters.active, 'question: a filter like the others')
    _mqbar.said()[0][2](); ok(not _mqbar.filters.active and not _mqbar.question.get_text() and all(_mqbar.filters.matches(m) for m in _mqall), 'question: taken away')
    # how the photos were taken, read once and kept
    from carnet.exposure_service import ExposuresService as _ExS
    _exdb = Database(tmp / 'exposures' / 'carnet.db'); _exp = _exdb.save_project(Project(None, 'Shots')); _exm = _mfm('x'); _exm.project_id = _exp.id; _exdb.save_media(_exm)
    _exs = _ExS(types.SimpleNamespace(db=_exdb)); _exs.ask_unknown(_exp, [_exm]); _exleft = _exs.todo(_exp); _exs._take(_exp, {_exm.uuid: {'iso': 200.0}}); _exs.ask_unknown(_exp, [_exm])
    ok(_exleft == [_exm.uuid] and _exs.todo(_exp) == [] and _exs.found(_exp) == {_exm.uuid: {'iso': 200.0}}, 'exposures: read once, then kept')
    _exs._take(_exp, {_exm.uuid: {}}); ok(_exs.found(_exp) == {_exm.uuid: {}} and _exs.todo(_exp) == [], 'exposures: a photo that says nothing is not read again')
    # opened from Media, the wall and the light table are in full screen
    # (never shown here: `present` only says how they would be)
    from carnet import media_page as _wfmp
    _wfapp = Adw.Application(application_id='org.example.CarnetWalls', flags=Gio.ApplicationFlags.NON_UNIQUE)
    _wfapp.register(None)
    _wfapp.guard = types.SimpleNamespace(watch=lambda _w: None)
    _wfpage = Gtk.Box()
    _wfpage.db, _wfpage.project, _wfpage._items, _wfpage._day = _wldb, _wlp, [], None
    _wfpage.window = Adw.ApplicationWindow(application=_wfapp)
    _wfpage.window.dashboard = types.SimpleNamespace(exports=_tycard)
    _tycard.look_again, _tycard.retouch = lambda: None, lambda _u: None
    _wfpage.people_names = dict
    _wfpage.protected_names = lambda *_a: set()
    _wfopen = []
    def _wfpresent(window): _wfopen.append((type(window).__name__, window.is_fullscreen())); window.close()
    _wftable, _wfitems = _wfmp.LightTable, _wfmp.table_items
    _WfWall.present = _wftable.present = _wfpresent
    _wfmp.table_items = lambda _items: True
    try:
        _wfmp.MediaPage.open_wall(_wfpage); _wfmp.MediaPage.open_light_table(_wfpage)
    finally:
        del _WfWall.present, _wftable.present
        _wfmp.table_items = _wfitems
    _wfpage.window.destroy()
    ok(_wfopen == [('WallWindow', True), ('LightTable', True)], f'wall, light table: opened in full screen ({_wfopen})')
# the project's card of the dashboard: what it holds
from carnet.dashboard import contents_of as _cof
def _ctext(media, files): return ' · '.join(t for _i, t in _cof(media, files))
def _cmedia(kind, name, size):
    return dbm.Media(None, 1, kind, name, name, size, '', captured_at='2026-12-01T10:00:00')
_citems = [_cmedia('photo', 'a.nef', 30_000_000), _cmedia('photo', 'a.jpg', 10_000_000), _cmedia('photo', 'b.jpg', 5_000_000), _cmedia('video', 'c.mov', 900_000_000), _cmedia('audio', 'd.wav', 50_000_000)]
for _cn, _ci in enumerate(_citems):
    _ci.uuid = f'c{_cn}'
_cgot = _ctext(_citems, [types.SimpleNamespace(size=5_000_000)]).replace('\xa0', ' ')
ok(_cgot.startswith('2 photos · 1 video · 1 sound · 1'), f'dashboard: what the project holds, RAW+JPEG once, both weighed ({_cgot})')
ok(_ctext([], []) == '' and 'video' not in _ctext(_citems[:1], []), 'dashboard: nothing said of what the project has none of')
# a note's name: someone of People is chosen in a list, or found by name
if Gtk.init_check():
    from carnet import notes_dialog as _ndm
    from carnet.textutils import fold as _ndfold
    _ndrows = [{'uuid': u, 'name': n, 'role': r, 'anonymous': h} for u, n, r, h in (('u1', 'Ana Ruiz', 'nurse', 0), ('u2', 'Hadiza A.', '', 1), ('u3', 'Old Contact', '', 0))]
    _ndall = {_ndfold(r['name']): r for r in _ndrows}
    _nd = types.SimpleNamespace(everyone=_ndall, people=_ndrows[:2], person_named=lambda n: _ndall.get(_ndfold(n)), names_changed=lambda: None, drop=None,
                                item=types.SimpleNamespace(media=types.SimpleNamespace(uuid='n', captured_at='')), medias=[], items={})
    _ndc = _ndm._NameCard(_nd, _pn.Name('A. Ruis'))
    _ndm_model = _ndc.known_row.get_model()
    ok(_ndc.known_row.get_selected() == 0 and [_ndm_model.get_string(i) for i in range(1, _ndm_model.get_n_items())] == ['Ana Ruiz · nurse', 'Hadiza A.'], 'note: a new person, or someone of the project, no one else')
    _ndc.known_row.set_selected(1)
    ok((_ndc.said().name, _ndc.said().person, _ndc.said().anonymous) == ('A. Ruis', 'u1', False), 'note: the name read is linked to who is chosen, and stays as written')
    _ndc.name_row.set_text('A. Ruiz')
    ok(_ndc.said().person == 'u1', 'note: its spelling corrected, the link stays')
    _ndc.known_row.set_selected(0)
    ok((_ndc.said().name, _ndc.said().person) == ('A. Ruiz', ''), 'note: a new person again')
    _ndc.name_row.set_text('hadiza a.')
    ok(_ndc.known_row.get_selected() == 2 and _ndc.said().person == 'u2' and _ndc.said().anonymous, 'note: a name typed finds the person, and their anonymity')
    _ndc.name_row.set_text('old contact')
    ok(_ndc.known_row.get_selected() == 0 and _ndc.known_row.get_subtitle() != '', 'note: someone of another project only is said to be known')
    ok([_ndm._NameCard(_nd, _pn.Name('X', '', False, u)).said().person for u in ('u1', 'u3', 'gone')] == ['u1', 'u3', ''], 'note: opened again, the link is there')
    from carnet.media_page import MediaPage as _NdPage
    _nddb = Database(tmp / 'notelink' / 'carnet.db'); _ndp = _nddb.save_project(Project(None, 'Link'))
    _ndid = _nddb.save_person(None, 'Ana Ruiz')
    _ndpage = types.SimpleNamespace(db=_nddb, project=_ndp, _people={})
    _ndgot = _NdPage._person_of_note(_ndpage, _pn.Name('A. Ruis', 'nurse', False, _nddb.person_uuid(_ndid)))
    ok(_ndgot[0] == _ndid and [(r['name'], r['notes']) for r in _nddb.list_people()] == [('Ana Ruiz', 'nurse')] and len(_nddb.project_people(_ndp.id)) == 1, 'note: a linked name makes nobody new, and the person keeps their name')
    _ndmedia = [dbm.Media(None, _ndp.id, 'photo', f'{n}.jpg', f'{n}.jpg', 1, n) for n in ('note', 'one', 'two')]
    _nddb.save_media(_ndmedia)
    _nditems = [types.SimpleNamespace(media=m) for m in _ndmedia]; _ndtold = []
    _ndother = _nddb.save_person(None, 'Ana Lopez')
    for _k, _v in dict(_items=_nditems, _anonymous=set(), renew=lambda i: None, save=lambda i: None, set_note=lambda *a: None, _fill_filters=lambda: None,
                       window=types.SimpleNamespace(people_changed=lambda **k: None, toast=_ndtold.append), _person_of_note=lambda n, r=False, f=False: _NdPage._person_of_note(_ndpage, n, r, f)).items():
        setattr(_ndpage, _k, _v)
    _NdPage.use_note(_ndpage, _nditems[0], _pn.Read([_pn.Name('Ana', person=_nddb.person_uuid(_ndid), photos=[_ndmedia[1].uuid]), _pn.Name('Ana', person=_nddb.person_uuid(_ndother), photos=[_ndmedia[2].uuid])]), _pn.Read())
    ok([m.people for m in _ndmedia] == [[], [_ndid], [_ndother]] and _ndtold[0].startswith('Ana Ruiz, Ana Lopez'), f'note: each photo gets who was chosen, even for the same name ({_ndtold})')
    def _ndrename(name, person, hidden=False):
        card = _ndm._NameCard(_nd, _pn.Name(name, '', hidden))
        if person: card.known_row.set_selected(int(person[1]))
        return card.rename_row.get_visible(), card.renames
    ok([_ndrename(*a) for a in (('Ana Ruiz Lopez', 'u1'), ('ANA RUIZ', 'u1'), ('Ana', 'u1'), ('Hadiza Abdou', 'u2'), ('Ana Ruiz Lopez', 'u1', True), ('Someone', ''))]
       == [(True, True), (False, False), (True, False), (True, False), (True, False), (False, False)], 'note: its name goes to People, but not a shorter one, nor that of someone anonymous')
    _ndc = _ndm._NameCard(_nd, _pn.Name('Ana Ruiz Lopez')); _ndc.known_row.set_selected(1); _ndc.rename_row.set_active(False); _ndc.name_row.set_text('Ana Ruiz Lopes')
    ok(not _ndm._NameCard(_nd, _pn.Name('Ana Ruiz Lopez', person='u1')).renames, 'note: accepted before, then renamed in People: never renamed back')
    ok(not _ndc.renames, 'note: refused, the name of People stays, even if the spelling is corrected after')
    _NdPage.use_note(_ndpage, _nditems[0], _pn.Read([_pn.Name('Ana Ruiz Lopez', person=_nddb.person_uuid(_ndid)), _pn.Name('A. Lopez', person=_nddb.person_uuid(_ndother))]), _pn.Read(), {_nddb.person_uuid(_ndid)})
    ok({r['id']: (r['name'], r['notes']) for r in _nddb.list_people()} == {_ndid: ('Ana Ruiz Lopez', 'nurse'), _ndother: ('Ana Lopez', '')}, 'note: only who was accepted is renamed, the rest of the sheet kept')
    _ndc = _ndm._NameCard(_nd, _pn.Name('Ana Ruiz')); _ndfirst = lambda: _ndc.known_row.get_model().get_string(0)
    _ndbefore = _ndc.known_row.get_selected(); _ndc.known_row.set_selected(0)
    ok(_ndbefore == 1 and _ndc.known_row.get_selected() == 0 and _ndc.fresh and _ndc.said().person == '' and _ndfirst() == 'Create “Ana Ruiz”' and _ndc.known_row.get_subtitle(), 'note: someone new can be chosen though the name is known')
    _ndc.name_row.set_text('Ana Ruiz B.'); _ndsame = (_ndfirst(), _ndc.known_row.get_selected()); _ndc.known_row.set_selected(2)
    ok(_ndsame == ('Create “Ana Ruiz B.”', 0) and _ndc.said().person == 'u2' and not _ndc.fresh and _ndc.known_row.get_selected() == 2, 'note: the list says who will be created, and someone else can still be chosen')
    ok(_ndm._NameCard(_nd, _pn.Name('Old Contact')).known_row.get_model().get_string(0) == 'Add “Old Contact” to the project' and _ndm._NameCard(_nd, _pn.Name('')).known_row.get_model().get_string(0) == 'A new person', 'note: someone of another project is added, not created')
    _ndtwin = _pn.Name('Ana Lopez'); _ndcount = len(_nddb.list_people())
    _NdPage.use_note(_ndpage, _nditems[0], _pn.Read([_ndtwin]), _pn.Read(), set(), [_ndtwin])
    ok(len(_nddb.list_people()) == _ndcount + 1 and _ndtwin.person not in ('', _nddb.person_uuid(_ndother)), 'note: someone new of a known name has a sheet of their own')
    from carnet.media_panel import MediaPanel as _NdPanel
    _ndmedia[0].note, _ndmedia[0].note_read = dbm.NOTE, _pn.dump(_pn.Read([_pn.Name('A. Ruis', 'nurse', person=_nddb.person_uuid(_ndid))]))
    _ndpanel = types.SimpleNamespace(page=types.SimpleNamespace(db=_nddb, _items=[types.SimpleNamespace(media=m, raw=None) for m in _ndmedia]), _notes_box=Gtk.Box())
    def _ndshown(media):
        _NdPanel._fill_notes(_ndpanel, types.SimpleNamespace(media=media)); return _ndpanel._notes_box.get_first_child() is not None
    ok([_ndshown(m) for m in _ndmedia[1:]] == [True, False], 'note: its names are shown on a photo the person was put on by hand, not on another')
# the sound of videos and recordings, listened to after an import
from carnet import sound_check as _sc, sound_service as _ss, backup as _scbk, sync as _scsync, found_files as _ff, folder_watch as _scfw
from carnet.media import Cancelled as _ScStopped
from gi.repository import GLib, Gtk
import threading
from carnet.db import MediaSound as _MSound, sound_uuid as _suuid
_scT = _sc.Track
def _scs(duration=100.0, tracks=None, **kw): return _sc.Sound(duration, tracks if tracks is not None else [_scT(-22, -50, -4)], **kw)
_sckinds = lambda s, *a: [p.kind for p in _sc.problems(s, *a)]
ok(_sckinds(_scs()) == [] and _sckinds(_sc.Sound()) == [], 'sound: a good one, and a video without sound, have no problem')
ok(_sckinds(_scs(clipped=[(3, 4, 1)], lost=[(50, 60, 1)])) == ['lost', 'clipped'], 'sound: the worst problem first')
ok(_sckinds(_scs(tracks=[_scT(-44, -62, -20)])) == ['low'] and _sckinds(_scs(tracks=[_scT(-44, -50, -30)])) == [], 'sound: a low voice is told, not the sound of a place')
ok(_sckinds(_scs(tracks=[_scT(-20, -50, -1), _scT(-44, -70, -22)])) == [], 'sound: a safety track recorded lower is no problem')
ok(_sckinds(_scs(tracks=[_scT(-44, -62, -20)]), 'ambience') == [] and _sckinds(_scs(tracks=[_scT(-44, -62, -20)]), '', _sc.Limits(low=-50)) == [], 'sound: too low by category and by the Preferences')
_scmute = _scs(tracks=[_scT(silent=True)])
ok(_sckinds(_scmute) == ['silent'] and _sckinds(_scmute, 'drone') == [] and _sckinds(_scmute, '', _sc.Limits(lost=False)) == [], 'sound: nothing recorded, but for a drone')
_scone = _scs(tracks=[_scT(-22, -50, -4), _scT(silent=True)])
ok(_sckinds(_scone) == [] and _scone.empty_tracks == [2], 'sound: one empty track of two is only said')
ok(_sc.problems(_scs(tracks=[_scT(-22, -50, -4)] * 2, lost=[(5, 9, 2)]))[0].tracks == [2] and _sc.problems(_scs(tracks=[_scT(-22, -50, -4)] * 2, lost=[(5, 9, 2), (5, 8, 1)]))[0].tracks == [], 'sound: the track concerned, when it is not all of them')
_scp = _sc.problems(_scs(lost=[(50, 60, 1)]))[0]
ok([_sc.covers(_scp, *a) for a in ((_scs(200), -20), (_scs(30), 40), (_scs(15), 40), (_scs(200, lost=[(75, 90, 1)]), -20), (_scs(200, lost=[(5, 9, 1)]), -20), (_scmute, 0))] == [True, True, False, False, True, False], 'sound: another recording is good only where this one is not')
_scfull = _scs(clipped=[(1.5, 2, 1)], lost=[(5, 9, 1)], matches=[('m2', -7.3, 0.8)])
ok(_sc.parse(_sc.dump(_scfull)) == _scfull, 'sound: read as it was written')
_scbad = _sc.parse('{"duration": NaN, "tracks": [[1], [-20, -50, -3, 0], "x"], "clipped": [[5, 2, 1], [1, 2, 9], [1, 2, 1]], "lost": 4, "matches": [["a", 1], ["b", 1, true], ["c", 1, 0.5]]}')
ok(_scbad.duration == 0 and len(_scbad.tracks) == 1 and _scbad.clipped == [(1, 2, 1)] and [m[0] for m in _scbad.matches] == ['c'] and _sc.parse('[') == _sc.parse('null') == _sc.Sound(), 'sound: what is not well formed is left out')
# kept, synchronised, saved, forgotten with the media
_sctmp = Path(tempfile.mkdtemp()); _scdb = Database(_sctmp / 'a' / 'carnet.db'); _scpr = _scdb.save_project(Project(None, 'Sounds'))
def _scm(db, pid, name, at, kind='audio', dur=100.0, **kw):
    one = Media(None, pid, kind, name, name, 5, name + ':5', captured_at=at, duration=dur, **kw); db.save_media(one); return one
_sca = _scm(_scdb, _scpr.id, 'A.WAV', '2026-12-28T10:00:00'); _scb = _scm(_scdb, _scpr.id, 'B.WAV', '2026-12-28T13:00:00'); _scc = _scm(_scdb, _scpr.id, 'C.WAV', '2026-12-28T10:00:30')
_scd = lambda s: _sc.dump(_sc.parse(_sc.dump(s)))
_scdb.save_sound(_MSound(None, _scpr.id, _sca.uuid, _scd(_scs(lost=[(50, 60, 1)], matches=[(_scb.uuid, -7.3, 0.8), ('gone', 0, 0.9)]))))
_scdb.save_sound(_MSound(None, _scpr.id, _scb.uuid, _scd(_scs()))); _scdb.set_levels(_sca.uuid, b'\x10\x20')
_sctouched = _scdb.get_project(_scpr.id).updated_at; time.sleep(0.01)
_scdb.save_sound(_MSound(None, _scpr.id, _scc.uuid, _scd(_scs(clipped=[(1, 2, 1)]))), touch=False, stamp=True)
ok(len(_scdb.sounds(_scpr.id)) == 3 and _scdb.get_project(_scpr.id).updated_at == _sctouched and _scdb.sound_of(_sca.uuid).uuid == _suuid(_sca.uuid), 'sound: kept once by media, the project not modified by listening')
_scv = _ss.Overview(_scdb, _scpr.id)
ok(_scv.waiting() == [_scc.uuid, _sca.uuid] and [(m.uuid, o, g) for m, o, g in _scv.others(_sca.uuid)] == [(_scb.uuid, -7.3, True)] and _scv.covered(_sca.uuid) and not _scv.covered(_scc.uuid), 'sounds: those without another good recording first; a media removed is no other recording')
ok([m.uuid for m in _scv.by_clock(_sca.uuid)] == [_scc.uuid], 'sounds: what recorded at that time by the clocks, without the same sound')
_scdb2 = Database(_sctmp / 'b' / 'carnet.db'); _scsh = _sctmp / 'shared'; _scsh.mkdir()
_scr = _scdb.sound_of(_scc.uuid); _scr.state = 'fine'; _scdb.save_sound(_scr)
_scsync.synchronize(_scdb, _scsh); _scsync.synchronize(_scdb2, _scsh); _scp2 = _scdb2.find_project_by_uuid(_scpr.uuid)
ok({r.media_uuid: (r.content, r.state) for r in _scdb2.sounds(_scp2.id)} == {r.media_uuid: (r.content, r.state) for r in _scdb.sounds(_scpr.id)} and _scdb2.levels(_sca.uuid) == b'', 'sounds: heard once for every computer, decisions with them; the levels stay here')
_scbk.export_backup(_scdb, _sctmp / 's.zip'); _scdb3 = Database(_sctmp / 'c' / 'carnet.db'); _scbk.import_backup(_scdb3, _sctmp / 's.zip')
ok(sorted((r.content, r.state) for r in _scdb3.sounds(_scdb3.list_projects()[0].id)) == sorted((r.content, r.state) for r in _scdb.sounds(_scpr.id)), 'sounds: in the backup')
time.sleep(0.01); _scdb.forget_media([_scdb.media_by_uuid(_sca.uuid).id])
ok(_scdb.sound_of(_sca.uuid) is None and _scdb.levels(_sca.uuid) == b'', 'sounds: forgotten with their media')
_scsync.synchronize(_scdb, _scsh); _scsync.synchronize(_scdb2, _scsh)
ok(_scdb2.sound_of(_sca.uuid) is None and _scdb2.sound_of(_scb.uuid) is not None, 'sounds: forgotten on the other computer too')
_scdb.set_levels(_scb.uuid, b'\x01'); _scdb.delete_project(_scpr.id)
ok(_scdb.levels(_scb.uuid) == b'', 'sounds: nothing left of a deleted project')
if _sc.available():
    import numpy as _np, wave as _wave
    _scr8 = 48000; _scrng = _np.random.default_rng(4); _scvoice = _np.zeros(60 * _scr8)
    _scat = 0.5                 # syllables of random lengths and levels
    while _scat < 59:
        _sclen = _scrng.uniform(0.08, 0.35); _sci = int(_scat * _scr8); _scn = int(_sclen * _scr8); _sct = _np.arange(_scn) / _scr8
        _scvoice[_sci:_sci + _scn] += _scrng.uniform(0.05, 0.4) * _np.sin(_np.pi * _np.arange(_scn) / _scn) * _np.sin(2 * _np.pi * _scrng.uniform(120, 220) * _sct + 2 * _np.sin(2 * _np.pi * 400 * _sct))
        _scat += _sclen + _scrng.choice([0.05, 0.1, 0.6, 1.4], p=[.5, .25, .15, .1])
    _scnoise = lambda n, a: _scrng.standard_normal(n) * a
    def _scw(name, *tracks):
        with _wave.open(str(_sctmp / name), 'wb') as f:
            f.setnchannels(len(tracks)); f.setsampwidth(2); f.setframerate(_scr8)
            f.writeframes((_np.clip(_np.stack(tracks, 1), -1, 32767 / 32768) * 32768).astype('<i2').tobytes())
        return _sctmp / name
    _scgood = _scvoice + _scnoise(len(_scvoice), 0.002)
    _sccut = _scgood.copy(); _sccut[20 * _scr8:26 * _scr8] = 0
    _scfiles = {'good': _scw('good.wav', _scgood), 'low': _scw('low.wav', _scgood * 0.03), 'cut': _scw('cut.wav', _sccut), 'mute': _scw('mute.wav', _scgood * 0), 'two': _scw('two.wav', _scgood, _scgood * 0),
                'clip': _scw('clip.wav', _scgood * _np.where(_np.arange(len(_scgood)) // _scr8 // 10 == 3, 12, 1)), 'place': _scw('place.wav', _scnoise(len(_scvoice), 0.004))}
    _schk = {k: _sc.check(p) for k, p in _scfiles.items()}
    _sck = {k: _sckinds(s) for k, (s, _l) in _schk.items()}
    ok(_sck == {'good': [], 'low': ['low'], 'cut': ['lost'], 'mute': ['silent'], 'two': [], 'clip': ['clipped'], 'place': []}, f'sound: each fault found by listening, none in a good one nor in the sound of a place ({_sck})')
    ok(_schk['cut'][0].lost == [(20.0, 26.0, 1)] and _schk['two'][0].empty_tracks == [2] and all(30 <= s and e <= 40 for s, e, _t in _schk['clip'][0].clipped), f"sound: where it is ({_schk['cut'][0].lost}, {_schk['clip'][0].clipped})")
    ok(len(_schk['good'][1]) == 1200 and len(_sc.wave(_schk['good'][1], 80)) == 80 and max(_sc.wave(_schk['good'][1], 80)) > 0.8 > max(_sc.wave(_schk['low'][1], 80)), 'sound: the wave drawn from the levels kept')
    import subprocess as _scsp
    _scsp.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=2', str(_sctmp / 'novoice.mp4')], check=True)
    _scsp.run(['ffmpeg', '-v', 'error', '-i', str(_scfiles['good']), '-i', str(_scfiles['mute']), '-map', '0:a', '-map', '1:a', '-c:a', 'pcm_s16le', str(_sctmp / 'streams.mov')], check=True)
    ok(_sc.check(_sctmp / 'novoice.mp4') == (_sc.Sound(), b'') and _sc.check(_sctmp / 'streams.mov')[0].empty_tracks == [2], 'sound: a video without sound, and one stream for each microphone')
    (_sctmp / 'bad.wav').write_bytes(b'no sound at all' * 50)
    try: _sc.check(_sctmp / 'bad.wav'); _scgot = 'read'
    except _sc.SoundError: _scgot = 'refused'
    _scstop = threading.Event(); _scstop.set()
    try: _sc.check(_scfiles['good'], _scstop); _scgot += ' read'
    except _ScStopped: _scgot += ' stopped'
    ok(_scgot == 'refused stopped', f'sound: a file that is no sound, and a stop ({_scgot})')
    # the same moment by another device, started 7.3 s before, far and noisy
    _scfar = _np.r_[_scnoise(int(7.3 * _scr8), 0.01), _scvoice * 0.2 + _scnoise(len(_scvoice), 0.01)]
    _scfarp = _scw('far.wav', _scfar); _scother = _scw('other.wav', _np.roll(_scvoice[::-1], 9 * _scr8) + _scnoise(len(_scvoice), 0.002))
    _scsh1, _scsh2, _scsh3 = (_sc.shape(_sc.check(p)[1]) for p in (_scfiles['cut'], _scfarp, _scother))
    _scmt = _sc.match(_scsh1, _scsh2)
    ok(_scmt is not None and abs(_scmt[0] + 7.3) <= 0.1 and _sc.match(_scsh1, _scsh3) is None and _sc.shape(b'\x10' * 100) is None, f'sound: the same moment found by the wave, to a tenth of a second; another one is not ({_scmt})')
    _scdb = Database(_sctmp / 'd' / 'carnet.db'); _scpr = _scdb.save_project(Project(None, 'Heard')); _sctold = []
    _scapp = types.SimpleNamespace(db=_scdb, activity=types.SimpleNamespace(add=lambda *a: types.SimpleNamespace(update=lambda *a: None, finish=lambda: None)))
    _scsv = _ss.SoundsService(_scapp); _scsv.connect('changed', lambda _s, u: _sctold.append(u))
    # Clocks three hours apart: the waves still agree.
    _sci = [(_scm(_scdb, _scpr.id, n + '.wav', at, dur=60.0), _sctmp / f'{n}.wav') for n, at in (('cut', '2026-12-28T10:00:00'), ('far', '2026-12-28T13:00:00'), ('other', '2026-12-28T10:00:00'), ('bad', '2026-12-28T11:00:00'))]
    _scsv.ask(_scpr, [m for m, _p in _sci]); _scsv.scan(_scpr, [(m, p if m.rel_path != 'other.wav' else _sctmp / 'away.wav') for m, p in _sci])
    _scctx = GLib.MainContext.default(); _scend = time.monotonic() + 40
    def _scwait():
        while (_scsv._running or _scctx.pending()) and time.monotonic() < _scend: _scctx.iteration(True)
    _scwait()
    ok(_scsv.todo(_scpr) == [_sci[2][0].uuid] and _scsv.failed == {_sci[3][0].uuid} and len(_sctold) == 4 and not _scsv.busy(_scpr), f'sounds: heard in the background; a file away stays to hear, one that cannot be read is told ({_sctold})')
    _scsv.scan(_scpr, _sci); _scwait(); _scv = _ss.Overview(_scdb, _scpr.id)
    ok(_scsv.todo(_scpr) == [] and [(m.rel_path, round(o, 1), g) for m, o, g in _scv.others(_sci[0][0].uuid)] == [('far.wav', _scmt[0], True)] and [(m.rel_path, o) for m, o, _g in _scv.others(_sci[1][0].uuid)] == [('cut.wav', -_scmt[0])], f'sounds: each knows the other recording of its moment ({[(m.rel_path, o, g) for m, o, g in _scv.others(_sci[0][0].uuid)]})')
    _scsv.decide(_scpr, _sci[0][0].uuid, 'other')
    ok(_ss.Overview(_scdb, _scpr.id).waiting() == [], 'sounds: decided, no longer to check')
    _scsv.ask(_scpr, [_sci[0][0]]); _scsv.scan(_scpr, _sci); _scwait()
    ok(_scdb.sound_of(_sci[0][0].uuid).state == 'other', 'sounds: heard again, the decision stays')
else:
    print('SKIP sound: listening (ffmpeg or numpy missing)')
# files added by hand: offered, or never again
_ffdb = Database(_sctmp / 'f' / 'carnet.db'); _ffp = _ffdb.save_project(Project(None, 'Hand')); _ffroot = _sctmp / 'hand'; _ffroot.mkdir()
for _n in ('one.jpg', 'two.jpg'):
    (_ffroot / _n).write_bytes(_n.encode()); os.utime(_ffroot / _n, (1, 1))
_ffnew = lambda: [p.name for p in _scfw.look(_ffroot, [], {}, removed=_ffdb.removed_files(_ffp.uuid) | _ff.left_out(_ffdb, _ffp)).new]
_ffk = _ff.leave_out(_ffdb, _ffp, [_ffroot / 'one.jpg', _ffroot / 'gone.jpg'])
ok(_ffnew() == ['two.jpg'], 'files added by hand: one left out is not offered again')
_ff.take_back(_ffdb, _ffp, _ffk); ok(_ffnew() == ['one.jpg', 'two.jpg'], 'files added by hand: offered again after an undo')
if Gtk.init_check():
    _fftold = []
    _ffd = _ff.FoundFiles([_ffroot / 'one.jpg', _ffroot / 'two.jpg'], lambda p: _fftold.append(('take', p)), lambda p: _fftold.append(('leave', p)))
    _ffevery = _ffd._folders[0][0]; _ffstart = (_ffd.take.get_label(), _ffevery.get_active())
    _ffd._checks[_ffroot / 'two.jpg'].set_active(False)
    ok(_ffstart == ('Import 2 files', True) and _ffd.take.get_label() == 'Import 1 file' and _ffevery.get_inconsistent(), 'files added by hand: all chosen at first, one can be left')
    _ffd.leave.emit('clicked'); ok(_fftold == [('leave', [_ffroot / 'one.jpg'])], 'files added by hand: only those chosen are concerned')
    from carnet.dashboard import AgendaDialog as _ScAgenda
    from carnet import checks_window as _scwin, sound_widgets as _scui
    _scpage = types.SimpleNamespace(people_names=lambda: {1: 'Ana Ruiz'}, project=types.SimpleNamespace(id=7))
    _scmed = types.SimpleNamespace(people=[1], rel_path='a/Z13.WAV', place='Agadez')
    _scitem = _scwin.again_item(_scpage, _scmed, _sc.problems(_scs(400.0, lost=[(250, 324, 1)])), _scs(400.0, lost=[(250, 324, 1)]))
    _scgiven = []; _scdlg = _ScAgenda(7, 'event', date.fromisoformat(_scitem.day), _scgiven.append, lambda _i: None, _scitem); _scdlg.save()
    ok(_scdlg.get_title() == 'New event' and [(i.id, i.title, i.location, i.details) for i in _scgiven] == [(None, 'Record again: Ana Ruiz', 'Agadez', 'Nothing from 4:10 to 5:24 (Z13.WAV)')], f'sounds: recorded again, a new event already filled ({_scgiven})')
    ok(_scui.summary(_sc.problems(_scs(400.0, lost=[(250, 324, 1)]))) == 'Mic lost · 1 min 14 s' and _scui.level_text(-23.4) == '−23 dB', 'sounds: what is said of a problem')
# a sound played from its wave, in the panel of Media
from carnet import checks_window as _lnw
class _LnPlayer:
    made = []
    def __init__(self, path, told, changed):
        self.told, self.changed, self.did, self.playing = told, changed, [], False
        self.stream = types.SimpleNamespace(get_ended=lambda: False); _LnPlayer.made.append(self)
    def play(self, seconds=None): self.playing = True; self.did.append(seconds); self.changed()
    def pause(self): self.playing = False; self.did.append('pause'); self.changed()
    def close(self): self.playing = False; self.did.append('close')
if Gtk.init_check():
    from gi.repository import Adw as _LnAdw
    _lnreal, _lnw.Player = _lnw.Player, _LnPlayer
    try:
        _lnl = _lnw.Listener('u', Path('/a.wav')); _lnsound = types.SimpleNamespace(duration=90.0)
        _lnl.show_sound(b'', _lnsound, []); _lnfirst = len(_LnPlayer.made)
        _lnl.play(30.0); _lnp = _LnPlayer.made[0]; _lnp.told(31.0); _lnl.show_sound(b'', _lnsound, [])
        ok(_lnfirst == 0 and _lnp.did == [30.0] and _lnl.wave.position == 31.0 and 'pause' in _lnl.button.get_icon_name(), 'listener: played from the click, not stopped when drawn again')
        _lnl.toggle(); _lnl.toggle(); _lnl.pause()
        ok(_lnp.did == [30.0, 'pause', None, 'pause'] and len(_LnPlayer.made) == 1 and 'start' in _lnl.button.get_icon_name(), 'listener: paused, then gone on with')
        _lncmp = _lnw.Listener('w', Path('/c.wav'), start=20.0); _lncmp.show_sound(b'', _lnsound, []); _lnheard = []; _lncmp.playing_here = _lnheard.append
        _lncmp.toggle(); _lnown = _LnPlayer.made[-1]; _lnown.told(25.0); _lncmp.compare(Path('/d.wav'), 5.0); _lnother = _LnPlayer.made[-1]; _lnother.told(21.0); _lnthen = _lncmp.wave.position; _lncmp.compare(None)
        ok(_lnown.did == [20.0, 'pause', 'pause', 26.0] and _lnother.did == [20.0, 'pause', 'close'] and _lnthen == 26.0 and set(_lnheard) == {_lncmp}, f'listener: begins where it goes wrong, the same moment heard in another recording, then back ({_lnown.did}, {_lnother.did})')
        from carnet.media_panel import MediaPanel as _LnPanel
        _lnitem = types.SimpleNamespace(path=Path('/b.mov'), available=True, media=types.SimpleNamespace(uuid='v', veiled=True, kind='video'))
        _lnself = types.SimpleNamespace(_shown_veiled=None, _listener=None); _lnself.pause = lambda: _LnPanel.pause(_lnself)
        _lnone = _LnPanel._listen_here(_lnself, _lnitem); _lngroup = _LnAdw.PreferencesGroup(); _lngroup.add(_lnone)
        _lnsame = _LnPanel._listen_here(_lnself, _lnitem); _lnself._shown_veiled = _lnitem; _lnother = _LnPanel._listen_here(_lnself, _lnitem)
        ok(_lnone.path is None and not _lnone.button.get_sensitive() and _lnsame is _lnone and _lnone.get_parent() is None and _lnother.path == Path('/b.mov') and _lnother.button.get_sensitive(), 'listener: a veiled video is heard once shown; the same one otherwise')
        from carnet.media_page import MediaPage as _LnPage
        # « Derush »: once there is a video, something transcribed
        from carnet.db import Transcript as _PbTr
        _pbdb = Database(Path(tempfile.mkdtemp()) / 'pb.db'); _pbp = _pbdb.save_project(Project(None, 'Paper'))
        _pbpg = types.SimpleNamespace(db=_pbdb, project=_pbp, derush_button=Gtk.Button(), _items=[])
        def _pbon(): _LnPage._offer_derush(_pbpg); return _pbpg.derush_button.get_visible()
        _pbsaid = [_pbon()]
        _pbt = _PbTr(None, _pbp.id, 'm', 'en'); _pbt.set_parts([(0, 1000, 'Yes')]); _pbdb.save_transcript(_pbt); _pbsaid.append(_pbon())
        _pbdb.delete_transcript(_pbdb.transcript('m').id); _pbpg._items = [types.SimpleNamespace(media=types.SimpleNamespace(kind='photo'))]; _pbsaid.append(_pbon())
        _pbpg._items.append(types.SimpleNamespace(media=types.SimpleNamespace(kind='video'))); _pbsaid.append(_pbon())
        ok(_pbsaid == [False, True, False, True], f'derush: shown with a video or a transcript ({_pbsaid})')
    finally:
        _lnw.Player = _lnreal
# videos filmed upright: thumbnails and size as they are seen
import shutil as _tvsh, subprocess as _tvsp
if _tvsh.which('ffmpeg'):
    _tvd = Path(tempfile.mkdtemp())
    def _tvff(*args): return _tvsp.run(['ffmpeg', '-v', 'error', '-y', *map(str, args)], capture_output=True).returncode == 0
    _tvok = _tvff('-f', 'lavfi', '-i', 'color=red:s=64x64:r=10:d=1[a];color=blue:s=64x64:r=10:d=1[b];[a][b]hstack', '-c:v', 'mjpeg', '-pix_fmt', 'yuvj420p', _tvd / 'plain.mov') \
        and _tvff('-display_rotation', '90', '-i', _tvd / 'plain.mov', '-c', 'copy', _tvd / 'up.mov')
    if _tvok:
        _tvup, _tvpl = thumbnails.video_frame(_tvd / 'up.mov'), thumbnails.video_frame(_tvd / 'plain.mov')
        def _tvat(pixbuf, x, y): i = y * pixbuf.get_rowstride() + x * 3; r, _g, b = pixbuf.get_pixels()[i:i + 3]; return 'red' if r > b else 'blue'
        _tvsaid = [(_tvup.get_width(), _tvup.get_height()), (_tvpl.get_width(), _tvpl.get_height()), _tvat(_tvup, 32, 10), _tvat(_tvup, 32, 118)]
        ok(_tvsaid == [(64, 128), (128, 64), 'blue', 'red'], f'videos filmed upright: the thumbnail is turned, the others are not ({_tvsaid})')
        _tvinfo = [(i['width'], i['height']) for i in (thumbnails.media_info(_tvd / 'up.mov'), thumbnails.media_info(_tvd / 'plain.mov'))]
        ok(_tvinfo == [(64, 128), (128, 64)], f'videos filmed upright: their size too ({_tvinfo})')
        thumbnails.mark_thumbnails(_tvd); _tvold = _tvd / 'old.jpg'; _tvold.write_bytes(b'x'); os.utime(_tvold, (1, 1))
        _tvasked = [thumbnails.is_outdated(_tvold, _tvd / 'up.mov', 'video'), thumbnails.is_outdated(_tvold, _tvd / 'plain.mov', 'video'), thumbnails.is_outdated(_tvold, _tvd / 'up.mov', 'video')]
        ok(_tvasked == [True, False, False], f'videos filmed upright: a sideways thumbnail is made again, any other looked at once ({_tvasked})')
        # its disk plugged in once Carnet is open: looked at then
        from carnet.media_page import MediaItem as _TvItem, ThumbnailLoader as _TvLoader
        import time as _tvtime
        _tvth = _tvd / 'thumbs'; _tvth.mkdir(); _tvload = _TvLoader(_tvth)
        thumbnails.video_frame(_tvd / 'plain.mov').savev(str(_tvth / 'late.jpg'), 'jpeg', [], []); os.utime(_tvth / 'late.jpg', (1, 1))
        _tvitem = _TvItem(Media(None, 1, 'video', 'late.mov', 'late.mov', 1, 'l', uuid='late'), _tvd / 'late.mov')
        def _tvwait(test):
            end = _tvtime.monotonic() + 15
            while not test() and _tvtime.monotonic() < end: GLib.MainContext.default().iteration(False); _tvtime.sleep(0.01)
        def _tvsize(): return (_tvitem.texture.get_width(), _tvitem.texture.get_height()) if _tvitem.texture else None
        _tvload.request(_tvitem); _tvwait(_tvsize); _tvsizes = [_tvsize()]
        _tvsh.copy(_tvd / 'up.mov', _tvd / 'late.mov'); _tvload.retry(); _tvwait(lambda: _tvsize() == (64, 128)); _tvsizes.append(_tvsize())
        ok(_tvsizes == [(128, 64), (64, 128)], f'videos filmed upright: turned too when their disk comes later ({_tvsizes})')
# a video played from its wave is seen above, in place of its thumbnail
if Gtk.init_check():
    class _TvPlayer(_LnPlayer):
        def __init__(self, path, told, changed):
            super().__init__(path, told, changed); self.wide, self.heard, self.closed = 0, [], False
            self.stream = types.SimpleNamespace(get_ended=lambda: False, get_intrinsic_width=lambda: self.wide, connect=lambda name, call: self.heard.append((name, call)))
        def close(self): self.closed = True
    _lnreal, _lnw.Player = _lnw.Player, _TvPlayer
    try:
        _tvtold = []; _tvl = _lnw.Listener('v', Path('/v.mov'), lambda: _tvtold.append(_tvl.picture is not None))
        _tvsaid = [_tvl.picture]; _tvl.play(4.0); _tvsaid.append(_tvl.picture)
        _tvp = _tvl._player; _tvp.wide = 640; _tvp.heard[0][1](_tvp.stream)
        ok(_tvsaid == [None, None] and _tvtold == [True] and _tvl.picture is _tvp.stream and _tvp.heard[0][0] == 'invalidate-size', 'video: its picture is shown once there is one')
        _tvl.close(); ok(_tvp.closed and _tvl.picture is None, 'video: its file is let go once another media is shown')
    finally:
        _lnw.Player = _lnreal
# videos checked after an import: read to their end, and filmed alike
from carnet import video_check as _vc, video_service as _vcs
import time as _vctime
ok([_vc.families(r) for r in (25, 50, 29.97, 23.976, 120, 28.5)] == [{25}, {25}, {30}, {24}, {24, 30}, set()], 'video check: the rates that go together')
_vceven = [i / 25 for i in range(100)]
ok(not _vc.is_variable(_vceven) and not _vc.is_variable(_vceven[:50] + _vceven[51:]) and not _vc.is_variable([round(i / 60, 3) for i in range(200)]) and _vc.is_variable([i / 30 + (i % 3) * 0.008 for i in range(100)]), 'video check: an uneven rate, not a missing picture nor rounded times')
_vcnew = {'a': _vc.Video(rate=25.0, width=3840, height=2160), 'b': _vc.Video(rate=30.0, width=2160, height=3840), 'c': _vc.Video(rate=50.0, width=1920, height=1080), 'd': _vc.Video(rate=29.8, variable=True, width=3840, height=2160)}
_vcall = {**_vcnew, 'x': _vc.Video(rate=25.0, width=3840, height=2160)}
ok(_vc.other_rates(_vcnew, _vcall) == (25.0, {30.0: ['b']}) and _vc.other_sizes(_vcnew, _vcall) == ((3840, 2160), {(1920, 1080): ['c']}), 'video check: other settings than the rest, held upright or not')
ok(_vc.other_rates(_vcnew, _vcall, 30.0) == (30.0, {25.0: ['a'], 50.0: ['c']}) and _vc.goes_with(59.94, 30) and not _vc.goes_with(24, 25), 'video check: compared to the rate of the edit, once chosen')
_vclong = {'talk': _vc.Video(duration=1800.0, rate=25.0, width=1920, height=1080), **{f'clip{i}': _vc.Video(duration=5.0, rate=30.0, width=1280, height=720) for i in range(6)}}
ok(_vc.other_sizes(_vclong, _vclong)[0] == (1920, 1080) and list(_vc.other_rates(_vclong, _vclong)[1]) == [30.0] and 'talk' not in sum(_vc.other_sizes(_vclong, _vclong)[1].values(), []), 'video check: the usual settings are those of most of the footage, not of most files')
from carnet.media_panel import _details as _vcdet
_vcone = Media(None, 1, 'video', 'v.mov', 'v.mov', 1, 'k')
ok([dict(_vcdet(_vcone, types.SimpleNamespace(texture=None, path=None, copies=[]), _vcnew[u], e)).get('Frame rate') for u, e in (('a', 25.0), ('b', 25.0), ('b', 0.0), ('d', 25.0))] == ['25 fps', '30 fps · you edit at 25 fps', '30 fps', '29.8 fps, variable'], 'video check: the rate in the details')
ok([_vcs.edit_rate(types.SimpleNamespace(get_setting=lambda _k: v)) for v in ('', '25', 'x')] == [0.0, 25.0, 0.0], 'video check: the rate of the edit, or that of most videos')
ok(all(_vcs.edit_rate(types.SimpleNamespace(get_setting=lambda _k: r)) == float(r) and _vcs.edit_rate_name(r).startswith(f'{r} fps · ') for r in _vcs.EDIT_RATES), 'video check: every rate offered has a name, and is used')
ok([[_vc.goes_with(v, e) for v in (24.0, 25.0, 29.97, 50.0, 60.0)] for e in (23.976, 25.0, 50.0, 59.94)] == [[True, False, False, False, False], [False, True, False, True, False], [False, True, False, True, False], [False, False, True, False, True]], 'video check: what goes with the rates of cinema, PAL and NTSC')
ok(_vc.parse(_vc.dump(_vcnew['d'])) == _vcnew['d'] and _vc.parse({'state': 'ok'}) is None and _vc.parse(None) is None, 'video check: kept and read again')
if _vc.available():
    _vcd = Path(tempfile.mkdtemp())
    _tvff('-f', 'lavfi', '-i', 'testsrc=s=320x180:r=25:d=12', '-c:v', 'mjpeg', '-movflags', '+faststart', _vcd / 'good.mov')
    _vcraw = (_vcd / 'good.mov').read_bytes(); _vchalf = len(_vcraw) // 2
    (_vcd / 'half.mov').write_bytes(_vcraw[:_vchalf]); (_vcd / 'zeros.mov').write_bytes(_vcraw[:_vchalf] + bytes(len(_vcraw) - _vchalf)); (_vcd / 'junk.mov').write_bytes(_vcraw[_vchalf:])
    _vcf = {n: _vc.check(_vcd / f'{n}.mov') for n in ('good', 'half', 'zeros', 'junk')}
    ok([_vcf[n].state for n in _vcf] == ['ok', 'cut', 'cut', 'unreadable'] and (_vcf['good'].rate, _vcf['good'].width, _vcf['good'].variable) == (25.0, 320, False) and 3 < _vcf['half'].stops < 9, f'video check: whole, cut short, its end empty, not a video ({_vcf})')
    try:
        _vc.check(_vcd / 'gone.mov'); ok(False, 'video check: gone')
    except _vc.CheckError:
        ok(True, 'video check: nothing is said of a file that is away')
    # the service: what is asked is checked once, a file away waits
    _vcdb = Database(_vcd / 'v.db'); _vcp = _vcdb.save_project(Project(None, 'Videos'))
    _vcm = [Media(None, _vcp.id, k, n, n, 1, n, uuid=n) for k, n in (('video', 'half.mov'), ('video', 'gone.mov'), ('photo', 'p.jpg'))]
    _vcdb.save_media(_vcm)
    _vcs_app = types.SimpleNamespace(db=_vcdb, activity=types.SimpleNamespace(add=lambda _t, _c: types.SimpleNamespace(update=lambda *a: None, finish=lambda: None)))
    _vcsv = _vcs.VideosService(_vcs_app); _vcsv.ask(_vcp, _vcm); _vcasked = _vcsv.todo(_vcp)
    _vcsv.scan(_vcp, [(m, _vcd / m.rel_path) for m in _vcm])
    _vcend = _vctime.monotonic() + 30
    while _vcsv.busy(_vcp) and _vctime.monotonic() < _vcend:
        GLib.MainContext.default().iteration(False); _vctime.sleep(0.01)
    ok(_vcasked == ['half.mov', 'gone.mov'] and _vcsv.todo(_vcp) == ['gone.mov'] and {u: v.state for u, v in _vcsv.found(_vcp).items()} == {'half.mov': 'cut'}, 'video check: in the background, a file away waits for its disk')
    _vcdb.set_setting('video_check', '0'); _vcsv.scan(_vcp, [(_vcm[1], _vcd / 'good.mov')]); _vcoff = _vcsv.busy(_vcp); _vcdb.set_setting('video_check', '1')
    ok(not _vcoff and _vcsv.todo(_vcp) == ['gone.mov'], 'video check: nothing once turned off in the Preferences')
    _vcold = Media(None, _vcp.id, 'video', 'good.mov', 'good.mov', 1, 'g', uuid='good.mov'); _vcsv.ask_unknown(_vcp, [*_vcm, _vcold]); _vcasked = [_vcsv.todo(_vcp)]
    _vcsv._take(_vcp, {'good.mov': None}); _vcsv.ask_unknown(_vcp, [*_vcm, _vcold]); _vcasked.append(_vcsv.todo(_vcp))
    ok(_vcasked == [['gone.mov', 'good.mov'], ['gone.mov']], f'video check: those imported before too, once, not one that failed ({_vcasked})')
    ok(_vcs.explain(_vcsv.found(_vcp)['half.mov']).startswith('Stops at 0:0') and _vcs.problem_name(_vcf['junk']) == 'Unreadable', 'video check: what is said of it')
# the pictures of a video: a few are looked at, more around a bad one only
from carnet import video_look as _vl
ok(_vl.times(12) == [3.0, 9.0] and len(_vl.times(600)) == 20 and len(_vl.times(4 * 3600)) == _vl.MOST, 'video look: a picture here and there, no more for hours than for twenty minutes')
def _vlread(bad, length):
    seen = []
    def judged(at):
        seen.append(at); return next((k for k, s, e in bad if s <= at < e), '')
    return [(k, round(s), round(e)) for k, s, e in _vl.passages(length, judged)], len(seen)
_vlall = _vlread([('black', 200, 330)], 600)
ok(len(_vlall[0]) == 1 and _vlall[0][0][0] == 'black' and 200 <= _vlall[0][0][1] <= 204 and 326 <= _vlall[0][0][2] <= 330 and _vlall[1] <= 30, f'video look: from when to when, to a few seconds ({_vlall})')
ok(_vlread([], 600) == ([], 20) and _vlread([('blurred', 14, 16)], 600)[0] == [] and _vlread([('black', 0, 60)], 60)[0] == [('black', 0, 60)], 'video look: nothing, a passing blur is not told, all along')
ok([k for k, _s, _e in _vlread([('black', 0, 100), ('blurred', 100, 400)], 600)[0]] == ['black', 'blurred'], 'video look: one problem after another')
if _vl.available():
    import numpy as _vlnp
    _vlrng = _vlnp.random.default_rng(3); _vlsharp = _vlnp.kron(_vlrng.integers(40, 220, (45, 80)), _vlnp.ones((16, 16))).astype(_vlnp.uint8)
    _vlkern = _vlnp.exp(-_vlnp.arange(-18, 19) ** 2 / 72.0); _vlkern /= _vlkern.sum()
    _vlsoft = _vlnp.apply_along_axis(lambda r: _vlnp.convolve(r, _vlkern, 'same'), 0, _vlnp.apply_along_axis(lambda r: _vlnp.convolve(r, _vlkern, 'same'), 1, _vlsharp.astype(float)))[20:-20, 20:-20]
    _vlsoft = _vlnp.pad(_vlsoft, 20, mode='edge').astype(_vlnp.uint8); _vlhalf = _vlsoft.copy(); _vlhalf[200:500, 300:800] = _vlsharp[200:500, 300:800]
    _vlnight = _vlnp.full((720, 1280), 12, _vlnp.uint8); _vlnight[300:360, 200:900] = 180
    _vlgot = {n: _vl.judge(g.tobytes(), 1280, 720) for n, g in (('sharp', _vlsharp), ('soft', _vlsoft), ('half', _vlhalf), ('night', _vlnight), ('black', _vlnp.full((720, 1280), 9, _vlnp.uint8)), ('cap', _vlnp.full((720, 1280), 70, _vlnp.uint8)), ('white', _vlnp.full((720, 1280), 255, _vlnp.uint8)), ('fog', _vlnp.full((720, 1280), 190, _vlnp.uint8)))}
    ok(_vlgot == {'sharp': '', 'soft': 'blurred', 'half': '', 'night': '', 'black': 'black', 'cap': 'black', 'white': 'blown', 'fog': ''}, f'video look: only what is plain, not one thing in focus, a night or the fog ({_vlgot})')
if _vl.available() and _vc.available():
    _tvff('-f', 'lavfi', '-i', "testsrc=s=320x180:r=5:d=40,drawbox=color=black:t=fill:enable='between(t,16,40)'", '-c:v', 'mjpeg', _vcd / 'dark.mov')
    _vlv = _vc.check(_vcd / 'dark.mov'); _vlfound = _vl.look(_vcd / 'dark.mov', _vlv)
    ok([k for k, _s, _e in _vlfound] == ['black'] and 16 <= _vlfound[0][1] <= 20 and _vlfound[0][2] == 40, f'video look: a black end ({_vlfound})')
    _vlraw = (_vcd / 'good.mov').read_bytes(); _vlthird = len(_vlraw) // 3; (_vcd / 'hole.mov').write_bytes(_vlraw[:_vlthird] + bytes(_vlthird) + _vlraw[2 * _vlthird:])
    _vlhole = _vl.passages(120, lambda at: 'broken' if 40 < at < 70 else ''); _vlread = lambda: _vl.look(_vcd / 'good.mov', _vc.Video(duration=120.0, width=320, height=180))
    _vlwas = _vl._picture; _vl._picture = lambda _p, at, _s, key=True: (bytes(range(256)) * 225, 40 < at < 70); _vlmid = _vlread(); _vl._picture = lambda _p, at, _s, key=True: (bytes(range(256)) * 225, True); _vlall = _vlread(); _vl._picture = _vlwas
    ok(_vlmid == _vlhole and [k for k, _s, _e in _vlmid] == ['broken'] and _vlall == [], f'video look: damaged where ffmpeg complains, not if it does everywhere ({_vlmid})')
    ok(_vl._picture(_vcd / 'hole.mov', 6.0, (320, 180))[1] and not _vl._picture(_vcd / 'good.mov', 6.0, (320, 180))[1], 'video look: a hole in a file is not passed over')
    try:
        _vlstop = threading.Event(); _vlstop.set(); _vl.look(_vcd / 'dark.mov', _vlv, _vlstop); ok(False, 'video look: stopped')
    except _vl.Cancelled:
        ok(True, 'video look: stopped at once')
    _vldb = Database(_vcd / 'l.db'); _vlp = _vldb.save_project(Project(None, 'Looks')); _vlm = Media(None, _vlp.id, 'video', 'dark.mov', 'dark.mov', 1, 'd', uuid='dark'); _vldb.save_media([_vlm])
    _vls = _vcs.VideosService(types.SimpleNamespace(db=_vldb, activity=_vcs_app.activity)); _vls._keep(_vlp, {'dark': _vc.dump(_vc.Video(duration=40.0, rate=5.0, width=320, height=180))})
    _vls.decide(_vlp, 'dark', True); _vltodo = _vls.todo(_vlp), _vls.fine(_vlp); _vls.scan(_vlp, [(_vlm, _vcd / 'dark.mov')])
    _vcend = _vctime.monotonic() + 30
    while _vls.busy(_vlp) and _vctime.monotonic() < _vcend: GLib.MainContext.default().iteration(False); _vctime.sleep(0.01)
    _vlone = _vls.found(_vlp)['dark']; _vlwas = _vls.fine(_vlp); _vls.decide(_vlp, 'dark', True)
    ok(_vltodo == (['dark'], {'dark'}) and _vls.todo(_vlp) == [] and _vcs.looks_wrong(_vlone) == ['black'] and _vlwas == set() and _vls.fine(_vlp) == {'dark'}, f'video look: one checked before is looked at once; its settings were fine, not its pictures ({_vltodo}, {_vlone})')
    ok(_vc.parse(json.loads(json.dumps(_vc.dump(_vlone)))) == _vlone and _vcs.look_text(_vlone, 'black').endswith('to 0:40'), 'video look: kept, and told')
# one window for the videos and the sounds to check, and the import told in a few lines
from carnet import backup as _ckbk, checks as _ck, sound_check as _cksc, sync as _cksync
_ckdir = Path(tempfile.mkdtemp()); _ckdb = Database(_ckdir / 'c.db'); _ckp = _ckdb.save_project(Project(None, 'Checks'))
_ckm = {n: Media(None, _ckp.id, k, n, n, 1, n, uuid=n, duration=60.0, captured_at=f'2026-12-27T0{i}:00:00') for i, (k, n) in enumerate((('video', 'good.mov'), ('video', 'cut.mov'), ('video', 'both.mov'), ('video', 'slow.mov'), ('audio', 'loud.wav'), ('audio', 'fine.wav'), ('photo', 'p.jpg')))}
_ckdb.save_media(list(_ckm.values()))
_ckv = {'good.mov': _vc.Video(rate=25.0, width=1920, height=1080), 'both.mov': _vc.Video('unreadable'), 'cut.mov': _vc.Video('cut', 60.0, 20.0, 25.0, False, 1920, 1080), 'slow.mov': _vc.Video(rate=30.0, width=1920, height=1080)}
for _ckl in _ckv.values(): _ckl.looks = []
_ckbus = []
_ckvs = _vcs.VideosService(types.SimpleNamespace(db=_ckdb)); _ckvs.connect('changed', lambda _s, u: _ckbus.append(u))
_ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in _ckv.items()})
class _CkView:
    """The sounds, as found: two with a problem."""
    states = {}
    def __init__(self, *_a): self.media = {u: m for u, m in _ckm.items() if m.kind != 'photo'}
    def sound(self, uuid): return _cksc.Sound(60.0)
    def state(self, uuid): return self.states.get(uuid, '')
    def problems(self, uuid): return [_cksc.Problem('clipped', [(1.0, 2.0)])] if uuid in ('both.mov', 'loud.wav') else []
    def waiting(self): return [u for u in ('loud.wav', 'both.mov') if not self.state(u)]
    def covered(self, uuid): return False
    def others(self, uuid): return []
    def by_clock(self, uuid): return []
_ckpage = types.SimpleNamespace(db=_ckdb, project=_ckp, videos=_ckvs, photos=None, broken=set(), items=lambda: [])
_ckone = _ck.Checks(_ckpage, _CkView())
ok(_ckone.waiting() == ['both.mov', 'cut.mov', 'loud.wav', 'slow.mov'], f'checks: damaged videos first, one with both problems once ({_ckone.waiting()})')
ok(_ckone.settings() == ('25 fps', {'slow.mov': '30 fps'}), f'checks: a video filmed with other settings ({_ckone.settings()})')
_ckfour = {**_ckv, 'good.mov': _vc.Video(rate=30.0, width=1280, height=720)}; _ckwas = _ckm['slow.mov'].captured_at, _ckm['good.mov'].captured_at
_ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in _ckfour.items()}); _ckdb.set_setting('edit_rate', '25')
_ckm['slow.mov'].captured_at, _ckm['good.mov'].captured_at = '', '2026-12-29T08:00:00'; _ckorder = [list(_ck.Checks(_ckpage, _CkView()).settings()[1])]
_ckm['slow.mov'].captured_at = '2026-12-28T20:00:00'; _ckorder.append(list(_ck.Checks(_ckpage, _CkView()).settings()[1]))
ok(_ckorder == [['good.mov', 'slow.mov'], ['slow.mov', 'good.mov']], f'checks: other settings by day, those without a date last ({_ckorder})')
_ckm['slow.mov'].captured_at, _ckm['good.mov'].captured_at = _ckwas; _ckdb.set_setting('edit_rate', ''); _ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in _ckv.items()})
_ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in {**_ckv, 'good.mov': _vc.Video(duration=60.0, rate=25.0, width=1920, height=1080, looks=[('blurred', 0.0, 60.0)]), 'slow.mov': _vc.Video(duration=60.0, rate=25.0, width=1920, height=1080, looks=[('broken', 5.0, 9.0)])}.items()}); _ckbad = _ck.Checks(_ckpage, _CkView())
ok(_ckbad.waiting() == ['both.mov', 'cut.mov', 'slow.mov', 'loud.wav', 'good.mov'] and _vcs.look_text(_ckbad.videos['good.mov'], 'blurred') == 'All along', f'checks: damaged pictures with what is damaged, those out of focus after the sounds ({_ckbad.waiting()})')
_ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in _ckv.items()})
_ckvs.decide(_ckp, 'cut.mov', True); _CkView.states['both.mov'] = 'fine'; _cktwo = _ck.Checks(_ckpage, _CkView())
ok(_cktwo.waiting() == ['both.mov', 'loud.wav', 'slow.mov'] and _cktwo.decided('cut.mov') and _cktwo.damaged('cut.mov') is not None and _ckbus == [_ckp.uuid], 'checks: a video said to be fine is no longer to check, the other problem of a media is')
_ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in _ckv.items()}); ok(_ckvs.fine(_ckp) == {'cut.mov'}, 'checks: decided once, checked again or not')
_ckvs.decide(_ckp, 'cut.mov', False); _CkView.states.clear(); ok(_ck.Checks(_ckpage, _CkView()).waiting() == ['both.mov', 'cut.mov', 'loud.wav', 'slow.mov'], 'checks: taken back')
_ckvs.decide_all(_ckp, ['slow.mov', 'good.mov'], True); _ckodd = _ck.Checks(_ckpage, _CkView()); _ckthen = (_ckodd.waiting(), _ckodd.odd('slow.mov'), _ckodd.decided('slow.mov'), len(_ckbus))
_ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in {**_ckv, 'slow.mov': _vc.Video('cut', 60.0, 20.0, 30.0, False, 1920, 1080)}.items()}); _cklater = _ckvs.fine(_ckp)
ok(_ckodd.settled() == ['slow.mov'], f'checks: already checked, only what had a problem ({_ckodd.settled()})')
ok(_ckthen == (['both.mov', 'cut.mov', 'loud.wav'], '', True, 3) and _cklater == {'good.mov'}, f'checks: other settings said to be fine, told once; found cut short later, to check again ({_ckthen}, {_cklater})')
_ckvs._keep(_ckp, {u: _vc.dump(v) for u, v in _ckv.items()}); _ckvs.decide_all(_ckp, ['slow.mov', 'good.mov'], False)
# decided on one computer, known on the other, unless its own copy is worse
_ckid = 'c' * 32; _ckpA = _ckdb.save_project(Project(None, 'Both')); _ckdb.save_media(Media(None, _ckpA.id, 'video', 'cut.mov', 'cut.mov', 1, 'c', uuid=_ckid)); _ckvs._keep(_ckpA, {_ckid: _vc.dump(_ckv['cut.mov'])})
_ckshare = Path(tempfile.mkdtemp()); _ckfar = Database(_ckdir / 'far' / 'c.db')
_ckvs.decide(_ckpA, _ckid, True); _cksync.synchronize(_ckdb, _ckshare); _cksync.synchronize(_ckfar, _ckshare)
_ckp2 = _ckfar.find_project_by_uuid(_ckpA.uuid); _ckvs2 = _vcs.VideosService(types.SimpleNamespace(db=_ckfar)); _cknew = _ckvs2.fine(_ckp2)
def _ckcopy(video): _ckvs2._keep(_ckp2, {_ckid: _vc.dump(video)}); return _ckvs2.fine(_ckp2)
ok(_cknew == {_ckid} and _ckcopy(_vc.Video('cut', 60.0, 19.0)) == {_ckid} and _ckcopy(_vc.Video('cut', 60.0, 9.0)) == set() == _ckcopy(_vc.Video('unreadable')), 'checks: a video said to be fine is on the other computer, but for a copy damaged further')
_ckvs2.decide(_ckp2, _ckid, True); _ckworse = _ckvs2.fine(_ckp2); _ckvs2.decide(_ckp2, _ckid, False); _cksync.synchronize(_ckfar, _ckshare); _cksync.synchronize(_ckdb, _ckshare)
ok(_ckworse == {_ckid} and _ckvs.fine(_ckpA) == set(), 'checks: taken back on the other computer, taken back here')
_ckvs.decide(_ckpA, _ckid, True); _ckzip = _ckshare / 'b.zip'; _ckbk.export_backup(_ckdb, _ckzip); _ckback = Database(_ckdir / 'back' / 'c.db'); _ckbk.import_backup(_ckback, _ckzip)
ok([(x.media_uuid, x.state, x.damage, x.stops) for x in _ckback.videos(_ckback.find_project_by_uuid(_ckpA.uuid).id)] == [(_ckid, 'fine', 'cut', 20.0)], 'checks: what was decided of a video is in the backup')
_ckfar.forget_media([m.id for m in _ckfar.media(_ckp2.id) if m.uuid == _ckid]); ok(_ckfar.videos(_ckp2.id) == [], 'checks: forgotten with its video')
if Gtk.init_check():
    from gi.repository import GObject
    from carnet import import_report as _ckr
    from carnet import sound_widgets as _cksw
    _ckwave = _cksw.SoundWave(); _ckwave.show_sound(b'', _cksc.Sound(24.0), [], _ckv['cut.mov'])
    _ckwas = (_ckwave._duration, _ckwave.stops); _ckwave.show_sound(b'', _cksc.Sound(24.0), [])
    ok(_ckwas == (60.0, 20.0) and (_ckwave._duration, _ckwave.stops) == (24.0, 0.0), 'checks: the wave of a video cut short is as long as it should be, what is lost shown')
    class _CkSounds(GObject.Object):
        __gtype_name__ = 'CarnetTestCheckSounds'
        __gsignals__ = {'changed': (GObject.SignalFlags.RUN_FIRST, None, (str,))}
        left, failed, going = [], set(), False
        def ready(self): return True
        def todo(self, _p): return self.left
        def busy(self, _p): return self.going
    _cksv = _CkSounds(); _ckpage.sounds = _cksv; _ckpage.window = types.SimpleNamespace(thumbnails_dir=_ckdir, get_application=lambda: None); _ckpage.items = lambda: []
    _ckreal, _ckr.Checks = _ckr.Checks, lambda page: _ck.Checks(page, _CkView())
    _ckcull, _ckr.culling.available = _ckr.culling.available, lambda: False
    try:
        _cksv.left, _cksv.going = ['fine.wav', 'loud.wav'], True
        _ckrep = _ckr.ImportReport(_ckpage, list(_ckm.values()))
        def _cksays(rep): return rep._progress.get_label() if rep.going.get_visible() else '', rep.said.get_label() if rep.said.get_visible() else ''
        _ckthen = _cksays(_ckrep); _cksv.left, _cksv.going = [], False; _cksv.emit('changed', _ckp.uuid)
        ok(_ckrep.what.get_label() == '1 photo · 4 videos · 2 sounds' and _ckthen == ('Checking… 4 of 6', '4 to check') and _cksays(_ckrep) == ('', _ckthen[1]), f'import: what came, and what is to check, in a few words ({_ckthen}, {_cksays(_ckrep)})')
        ok(_ckrep.careful.get_visible() and _ckrep.why.get_label() == 'Cannot be shown: p.jpg\nUnreadable: both.mov\nCut short: cut.mov', f'import: why the card must be kept, always said ({_ckrep.why.get_label()!r})')
        _ckrep._soft = 2; _ckrep._show(); ok(_cksays(_ckrep)[1].startswith('2 soft photos\n'), 'import: the soft photos are told'); _ckrep.let_go()
        _ckfine = _ckr.ImportReport(_ckpage, [_ckm['good.mov'], _ckm['fine.wav']]); _ckgood = (_cksays(_ckfine), _ckfine.careful.get_visible()); _ckfine.let_go()
        _cksv.left = ['fine.wav']; _ckstop = _ckr.ImportReport(_ckpage, [_ckm['good.mov'], _ckm['fine.wav']]); _ckhalf = _cksays(_ckstop); _ckstop.let_go(); _cksv.left = []
        ok(_ckgood == (('', 'Nothing to check'), False) and _ckhalf == ('', '1 not checked'), f'import: never said to be well before all was checked ({_ckgood}, {_ckhalf})')
    finally:
        _ckr.Checks, _ckr.culling.available = _ckreal, _ckcull
# photos whose file stops before its end, RAW files included
import struct as _pcst
from carnet import photo_check as _pc, photo_service as _pcs
_pcd = Path(tempfile.mkdtemp()); _pcfill = bytes(range(1, 255)) * 1200
def _pcfile(name, data): (_pcd / name).write_bytes(data); return _pc.check(_pcd / name)
def _pctiff(order='<', tiles=False, sub=True):
    """A RAW file as most are: a small preview, then the picture in a
    sub-directory, in two strips or tiles."""
    head = {'<': b'II*\0', '>': b'MM\0*'}[order]; pack = lambda f, *v: _pcst.pack(order + f, *v)
    half = len(_pcfill) // 2; data = 400; at, size = (324, 325) if tiles else (273, 279)
    first = pack('H', 3) + pack('HHII', 330, 4, 1, 100) + pack('HHII', 513, 4, 1, 300) + pack('HHII', 514, 4, 1, 50) + pack('I', 0)
    second = pack('H', 2) + pack('HHII', at, 4, 2, 200) + pack('HHII', size, 4, 2, 208) + pack('I', 0)
    out = bytearray(data); out[:8] = head + pack('I', 8); out[8:8 + len(first)] = first; out[100:100 + len(second)] = second
    out[200:216] = pack('4I', data, data + half, half, half); out[300:350] = b'\1' * 50
    return bytes(out) + _pcfill
def _pcbox(kind, body): return _pcst.pack('>I4s', 8 + len(body), kind) + body
_pcjpeg = b'\xff\xd8' + b'\xff\xe1' + _pcst.pack('>H', 32) + b'Exif\0\0' + b'\xff\xd9' * 12 + b'\xff\xda' + _pcst.pack('>H', 8) + b'\0' * 6 + _pcfill + b'\xff\xd9'
_pcraf = b'FUJIFILMCCD-RAW '.ljust(84, b'\0') + _pcst.pack('>6I', 200, 40, 300, 40, 400, len(_pcfill)); _pcraf = _pcraf.ljust(400, b'\1') + _pcfill
_pcall = {'a.jpg': _pcjpeg, 'a.nef': _pctiff(), 'b.nef': _pctiff('>'), 'a.dng': _pctiff(tiles=True), 'a.cr3': _pcbox(b'ftyp', b'crx \0\0\0\1') + _pcbox(b'moov', b'\1' * 90) + _pcbox(b'mdat', _pcfill), 'a.raf': _pcraf}
_pcnow = {n: (_pcfile(n, d), _pcfile(n, d[:-150_000]), _pcfile(n, d[:-150_000] + b'\0' * 150_000), _pcfile(n, d[:60])) for n, d in _pcall.items()}
ok(all(v[:3] == ('ok', 'cut', 'cut') and v[3] == 'cut' for v in _pcnow.values()), f'photo check: whole, cut short or ended with zeros, in JPEG and RAW ({_pcnow})')
_pcodd = [_pcfile('m.jpg', _pcjpeg + b'\1' * 900_000), _pcfile('e.jpg', b''), _pcfile('z.nef', b'\0' * 200_000), _pcfile('t.jpg', b'hello' * 50), _pcfile('u.x3f', b'FOVb' + _pcfill), _pcfile('p.png', b'\x89PNG\r\n\x1a\n' + _pcst.pack('>I4s', 0, b'IEND') + b'1234'), _pcfile('q.png', b'\x89PNG\r\n\x1a\n' + _pcst.pack('>I4s', 900, b'IDAT') + b'\1' * 300), _pcfile('w.nef', b'<!DOCTYPE html>\n<html lang="en">' * 90), _pcfile('x.nef', '\ufeff<!DOCTYPE html><title>Désert'.encode() * 90)]
ok(_pcodd == ['ok', 'unreadable', 'unreadable', 'unreadable', 'ok', 'ok', 'cut', 'unreadable', 'unreadable'], f'photo check: what a phone writes after the picture, an empty file, a web page, a format not known ({_pcodd})')
_pcdb = Database(_pcd / 'c.db'); _pcp = _pcdb.save_project(Project(None, 'Photos')); (_pcd / 'cut.nef').write_bytes(_pcall['a.nef'][:-9000]); (_pcd / 'fine.jpg').write_bytes(_pcjpeg)
_pcm = [Media(None, _pcp.id, 'photo', n, n, 1, n, uuid=n, captured_at=f'2026-12-28T0{i}:00:00', note=note, note_read=read) for i, (n, note, read) in enumerate((('fine.jpg', '', ''), ('cut.nef', '', ''), ('card.jpg', 'found', '{"names": [{"name": "Awa"}]}'), ('page.jpg', 'note', ''), ('disk.jpg', '', '')))]; _pcdb.save_media(_pcm)
class _PcTask:
    def update(self, *_a): pass
    def finish(self): pass
_pcv = _pcs.PhotosService(types.SimpleNamespace(db=_pcdb, activity=types.SimpleNamespace(add=lambda *_a: _PcTask()))); _pctold = []; _pcv.connect('changed', lambda _s, u: _pctold.append(u))
_pcv.ask_unknown(_pcp, _pcm[:2]); _pcv.scan(_pcp, [(m, _pcd / m.rel_path) for m in _pcm[:2]])
import time as _pctime
_pcend = _pctime.monotonic() + 20
while _pcv.busy(_pcp) and _pctime.monotonic() < _pcend: GLib.MainContext.default().iteration(False); _pctime.sleep(0.005)
_pcpage = types.SimpleNamespace(db=_pcdb, project=_pcp, videos=None, photos=_pcv, broken={'disk.jpg'}, items=lambda: [types.SimpleNamespace(media=m, raw=None) for m in _pcm])
class _PcView(_CkView):
    def __init__(self): self.media = {}
    def waiting(self): return []
_pcone = _ck.Checks(_pcpage, _PcView())
ok(_pcone.waiting() == ['disk.jpg', 'cut.nef', 'card.jpg'] and _pcone.settings() == ('', {}) and len(_pctold) == 2, f'checks: a file damaged since, a photo cut short, then the notes to check ({_pcone.waiting()}, {_pctold})')
_pcv.decide(_pcp, 'cut.nef', True); _pctwo = _ck.Checks(_pcpage, _PcView())
from carnet import integrity as _pcig
_pcig.note_accepted(_pcdb, _pcp.uuid, 'disk.jpg', _pcig.Accepted('blake2b:first', 1)); _pcpage.broken = set(); _pcthree = _ck.Checks(_pcpage, _PcView()); _pcpage.broken = {'disk.jpg'}; _pcfour = _ck.Checks(_pcpage, _PcView())
ok('disk.jpg' in _pcthree.settled() and _pcthree.decided('disk.jpg') and 'disk.jpg' not in _pcthree.waiting() and 'disk.jpg' not in _pcfour.settled() and _pcfour.waiting()[0] == 'disk.jpg', 'checks: a damaged file accepted is already checked, until it is damaged again')
_pcv.decide(_pcp, 'cut.nef', False); _pcig.note_accepted(_pcdb, _pcp.uuid, 'cut.nef', _pcig.Accepted('x', 1, True)); _pcfive = _ck.Checks(_pcpage, _PcView())
ok('cut.nef' in _pcfive.settled() and 'cut.nef' not in _pcfive.waiting(), 'checks: a file replaced by another one, knowingly, is already checked whatever is found in it')
_pcig.note_accepted(_pcdb, _pcp.uuid, 'cut.nef', None); _pcv.decide(_pcp, 'cut.nef', True)
_pcig.note_accepted(_pcdb, _pcp.uuid, 'disk.jpg', None)
ok(_pctwo.settled() == ['cut.nef', 'page.jpg'] and _pcone.settled() == ['page.jpg'], f'checks: already checked, with the notes read ({_pctwo.settled()}, {_pcone.settled()})')
_pcm[2].note = 'no'; _pcno = _ck.Checks(_pcpage, _PcView()); _pcrefused = _pcno.settled(), _pcno.waiting(); _pcm[2].note = 'found'; _pcagain = _ck.Checks(_pcpage, _PcView())
ok('card.jpg' in _pcrefused[0] and 'card.jpg' not in _pcrefused[1] and 'fine.jpg' not in _pcrefused[0] and 'card.jpg' in _pcagain.waiting() and _pcagain.names('card.jpg') == ['Awa'], f'checks: a photo said not to be a note is already checked, until it is checked again ({_pcrefused[0]}, {_pcrefused[1]})')
ok(_pctwo.waiting() == ['disk.jpg', 'card.jpg'] and _pctwo.decided('cut.nef') and [(r.media_uuid, r.damage) for r in _pcdb.videos(_pcp.id)] == [('cut.nef', 'cut')], 'checks: a photo said to be fine, for every computer')
# the panel of Media: how a photo was taken, a caption as it is delivered
from carnet import exif as _pnex, delivery as _pndl, media_panel as _pnm
import struct as _pnst
def _pnjpeg(iso=200, order='<', extra=()):
    """A JPEG with the EXIF block of a photo at 1/500 s, f/2.8, 35 mm."""
    head = {'<': b'II*\0', '>': b'MM\0*'}[order]; rows = [(0x829A, 5, (1, 500)), (0x829D, 5, (28, 10)), (0x8827, 3, iso), *extra, (0x920A, 5, (350, 10))]
    data = _pnst.pack(order + 'I', 8); start = 8 + 2 + 12 + 4; values = start + 2 + 12 * len(rows) + 4
    body = _pnst.pack(order + 'HHHIII', 1, 0x8769, 4, 1, start, 0); ifd, tail = _pnst.pack(order + 'H', len(rows)), b''
    for tag, kind, value in rows:
        if kind == 5: ifd += _pnst.pack(order + 'HHII', tag, 5, 1, values + len(tail)); tail += _pnst.pack(order + 'II', *value)
        elif kind == 3: ifd += _pnst.pack(order + 'HHIHH', tag, 3, 1, value, 0)
        else: ifd += _pnst.pack(order + 'HHII', tag, 4, 1, value)
    block = b'Exif\0\0' + head + data + body + ifd + bytes(4) + tail
    return b'\xff\xd8\xff\xe1' + _pnst.pack('>H', len(block) + 2) + block + b'\xff\xd9'
_pnd = Path(tempfile.mkdtemp())
def _pnread(data): (_pnd / 'x.jpg').write_bytes(data); return _pnex.read_exposure(_pnd / 'x.jpg')
_pnwant = {'shutter': 0.002, 'aperture': 2.8, 'iso': 200.0, 'focal': 35.0}
ok(_pnread(_pnjpeg()) == _pnwant and _pnread(_pnjpeg(order='>')) == _pnwant, 'exposure: read from the photo, whatever its byte order')
ok(_pnread(_pnjpeg(65535, extra=[(0x8832, 4, 102400)]))['iso'] == 102400 and _pnread(b'\xff\xd8\xff\xd9') == {} and _pnex.read_exposure(_pnd / 'gone.jpg') == {}, 'exposure: a very high ISO, nothing of a photo that says nothing or is away')
ok([_pnm.shutter_text(s) for s in (0.002, 1 / 3, 0.5, 1.0, 2.5)] == ['1/500', '1/3', '0.5 s', '1 s', '2.5 s'], 'exposure: the shutter in words')
_pnph = Media(None, 1, 'photo', 'a.jpg', 'a.jpg', 1, 'k', caption='A market.', place='Agadez, Niger', captured_at='2026-12-27T07:52:14')
ok([q for _v, _t, q in _pnm.shooting(_pnph, _pnwant, None)] == ['1/500 s', 'f/2.8', 'ISO 200', '35 mm'] and _pnm.shooting(_pnph, {}, None) == [], 'exposure: the line under the picture')
_pnvd = Media(None, 1, 'video', 'a.mp4', 'a.mp4', 1, 'k', duration=62.0, width=3840, height=2160)
ok([(v, q) for v, _t, q in _pnm.shooting(_pnvd, {'codec': 'H.264'}, _vc.Video(rate=25.0), True)] == [('1:02', '1:02'), ('25', '25 fps'), ('4K', '2160 × 3840'), ('H.264', '')], 'panel: what is said of a video, as it is seen')
_pnset = {'caption_template': _pndl.SCENE_FIRST, 'author_name': 'Ana', 'caption_language': 'en'}
_pnfake = types.SimpleNamespace(get_setting=lambda k, d='': _pnset.get(k, d))
import dataclasses as _pndc
_pnaround = _pndl.around_caption(_pnfake, _pnph, {}, 'T')
ok(_pnaround[0] == '' and _pnaround[1].startswith('— Agadez, Niger, ') and '2026' in _pnaround[1] and _pndl.around_caption(_pnfake, _pndc.replace(_pnph, caption=''), {}, 'T') == _pnaround, f'caption: what follows it once delivered, written or not ({_pnaround})')
_pnset['caption_template'] = _pndl.DATELINE; _pnaround = _pndl.around_caption(_pnfake, _pnph, {}, 'T')
ok(_pnaround[0].startswith('AGADEZ, Niger — ') and _pnaround[0].endswith(':'), f'caption: and what comes before it ({_pnaround})')
if Gtk.init_check():
    from carnet import panel_widgets as _pnw
    _pntold = []; _pne = _pnw.CaptionEditor({'pm': 'Prime Minister'}, 'Say'); _pne.connect('changed', lambda e: _pntold.append(e.get_text()))
    _pne.set_text('The =p= speaks'); _pne.buffer.place_cursor(_pne.buffer.get_iter_at_offset(6)); _pne.buffer.insert_at_cursor('m'); _pnsoon = _pne.get_text()
    while GLib.MainContext.default().iteration(False): pass
    ok(_pnsoon == _pne._typed() == 'The Prime Minister speaks' and _pne.buffer.props.cursor_position in (18, 17) and _pntold[-1] == _pne.get_text(), f'caption: a shortcut replaced where it is typed ({_pne.get_text()}, {_pne.buffer.props.cursor_position})')
    _pne.set_text(''); _pne.buffer.insert_at_cursor('One\nparagraph')
    while GLib.MainContext.default().iteration(False): pass
    _pnone = _pne._typed(); _pne.insert('Ana Ruiz'); _pne.set_text(''); _pnempty = _pne.placeholder.get_visible(); _pne.insert('Ana')
    ok(_pnone == 'One paragraph' and _pnempty and not _pne.placeholder.get_visible() and _pne.get_text() == 'Ana', 'caption: a single paragraph, a name put in it')
    _pnkinds = {}
    for _pnkind in ('photo', 'video', 'audio'):
        _pned = _pnm.MediaPanel._editor(types.SimpleNamespace(page=types.SimpleNamespace(db=types.SimpleNamespace(get_setting=lambda _k, d='': d))), types.SimpleNamespace(media=types.SimpleNamespace(kind=_pnkind)))
        _pnkinds[_pnkind] = (_pned.has_css_class('plain'), _pned.bar.get_visible())
    ok(_pnkinds == {'photo': (False, True), 'video': (True, False), 'audio': (True, False)}, f'panel: the large caption for a photo only ({_pnkinds})')
    _pnmap = lambda tiles, *spots: _pnm.MediaPanel._small_map(types.SimpleNamespace(page=types.SimpleNamespace(db=types.SimpleNamespace(get_setting=lambda _k, _d='': tiles))), [types.SimpleNamespace(media=types.SimpleNamespace(latitude=a, longitude=o)) for a, o in spots])
    ok(_pnmap('1', (None, None)) == [] and _pnmap('0', (1.0, 2.0)) == [] and _pnmap('1', (1.0, 2.0), (1.00001, 2.0), (3.0, 4.0), (None, None))[0].places == [(1.0, 2.0), (3.0, 4.0)], 'panel: a small map of the located media, none without tiles')
    _pnsaid = []; _pnf = _pnw.NamesField('Tags', [], lambda n, a: _pnsaid.append((n, a))); _pnf.set_names(['one'])
    _pnf.entry.set_text('tw'); _pnhalf = list(_pnf.names); _pnf.entry.set_text('two, thr'); _pnmid = (list(_pnf.names), _pnf.entry.get_text()); _pnf.finish(); _pnf.add('ONE'); _pnf.drop('one')
    ok(_pnhalf == ['one'] and _pnmid == (['one', 'two'], 'thr') and _pnf.names == ['two', 'thr'] and _pnsaid == [('two', True), ('thr', True), ('one', False)], f'names: added once finished, never twice ({_pnf.names}, {_pnsaid})')
    _pnsaid = []; _pnc = _pnw.NamesField('Tags', [], lambda n, a: _pnsaid.append((n, a)), total=3); _pnc.set_names(['all', 'some'], {'all': 3, 'some': 1})
    [_pnc._chip(n).emit('clicked') for n in _pnc.names]
    ok(_pnsaid == [('all', False), ('some', True)], 'names of several: a click gives it to all, or takes it from all')
    _pnsaid = []; _pnr = _pnw.SortingRow(lambda n, v: _pnsaid.append((n, v))); _pnr.show_sorting(3, 'red')
    _pnr.stars[2].emit('clicked'); _pnr.stars[4].emit('clicked'); _pnr.dots['red'].emit('clicked'); _pnr.dots['blue'].emit('clicked')
    ok(_pnsaid == [('rating', 0), ('rating', 5), ('label', ''), ('label', 'blue')] and (_pnr.rating, _pnr.label) == (5, 'blue'), 'sorting: a second click takes the stars or the colour away')
    _pnsaid.clear(); _pnr.reject.emit('clicked'); _pnrej = (_pnr.reject.has_css_class('on'), _pnr.reject.get_tooltip_text()); _pnr.reject.emit('clicked'); _pnr.reject.emit('clicked'); _pnr.stars[1].emit('clicked')
    ok(_pnsaid == [('rating', -1), ('rating', 0), ('rating', -1), ('rating', 2)] and _pnrej == (True, 'Rejected') and not _pnr.reject.has_css_class('on') and _pnr.reject.get_tooltip_text() == 'Reject', 'sorting: rejected by a click, a second one or a star takes it back')
    _pntold = []; _pnt = _pnw.Tabs(_pntold.append); [_pnt.add(n, n, 'x', Gtk.Box()) for n in ('a', 'b')]; _pnt.select('gone'); _pnfirst = _pnt.stack.get_visible_child_name(); _pnt._buttons['b'].set_active(True)
    ok(_pnfirst == 'a' and _pntold == ['b'], 'tabs: the first one when the last open is not there')
    # the next without a caption, from the start again after the last
    _pnits = [types.SimpleNamespace(media=types.SimpleNamespace(caption=c), n=n) for n, c in enumerate(('', 'b', 'c', ''))]
    def _pnnext(at, items=_pnits):
        me = types.SimpleNamespace(_items=[items[at]], page=types.SimpleNamespace(shown_media=lambda: items)); me._around = lambda: _pnm.MediaPanel._around(me); me._neighbour = lambda s: _pnm.MediaPanel._neighbour(me, s)
        found, bare = _pnm.MediaPanel._following(me); return (items.index(found) if found else None, bare)
    ok([_pnnext(i) for i in (0, 1, 3)] == [(3, True), (3, True), (0, True)] and _pnnext(0, _pnits[1:3]) == (1, False) and _pnnext(1, _pnits[1:3]) == (None, False), 'panel: the next media without a caption, else the next one')
# photographed notes read in the background: with the lowest priority, and
# each photo noted as soon as it is looked at
from carnet import notes_service as _nbs, transcription as _nbt
_nbdir = Path(tempfile.mkdtemp())
_nbt._run(['sh', '-c', 'nice'], None, output=_nbdir / 'a'); _nbmany = _nbt.threads_for_model()
with _nbt.in_background():
    _nbt._run(['sh', '-c', 'nice'], None, output=_nbdir / 'b'); _nbfew = _nbt.threads_for_model()
    try:
        _nbt._run(['sh', '-c', 'exit 3'], None); _nberror = ''
    except _nbt.TranscriptionError as _nbfailure:
        _nberror = str(_nbfailure)
ok((_nbdir / 'b').read_text().strip() == '19' and int((_nbdir / 'a').read_text()) < 19 and _nbfew <= min(4, _nbmany) and _nberror.startswith('sh failed') and _nbt.threads_for_model() == _nbmany,
   f'models in the background: lowest priority and few threads, only then ({_nbfew}, {_nbmany}, {_nberror})')
_nbdb = Database(_nbdir / 'n.db'); _nbp = _nbdb.save_project(Project(None, 'Notes'))
_nbapp = types.SimpleNamespace(db=_nbdb, transcriber=types.SimpleNamespace(models_folder=_nbdir, data_dir=_nbdir, translation_model=lambda: None),
                               activity=types.SimpleNamespace(add=lambda *_a: types.SimpleNamespace(update=lambda *_a: None, finish=lambda: None)))
_nbservice = _nbs.NotesService(_nbapp); _nbservice.ready = lambda: True
_nbgate, _nbquiet = threading.Event(), []
_nbkeep = _nbs.photo_notes.Finder, _nbs.photo_notes.read_names, _nbs.faces.load_image
_nbs.photo_notes.Finder = lambda _f: types.SimpleNamespace(lines=lambda _i: [(0, 0, .9, .2)] * 3)
_nbs.faces.load_image = lambda path, _raw: str(path)
def _nbread(image, *_a):
    _nbquiet.append(getattr(_nbt._quiet, 'on', False))
    if image.endswith('2.jpg'): _nbgate.wait(10)
    return []
_nbs.photo_notes.read_names = _nbread
_nbseen = lambda: json.loads(_nbdb.get_setting(f'notes_looked:{_nbp.uuid}') or '[]')
def _nbwait(test):
    until = time.monotonic() + 10
    while not test() and time.monotonic() < until:
        GLib.MainContext.default().iteration(False); time.sleep(0.005)
    return test()
try:
    _nbservice.scan(_nbp, [(types.SimpleNamespace(uuid=f'u{n}', kind='photo', note='', veiled=False), Path(f'/x/{n}.jpg')) for n in (1, 2)])
    _nbfirst = _nbwait(lambda: _nbseen() == ['u1']); _nbgate.set(); _nbboth = _nbwait(lambda: _nbseen() == ['u1', 'u2'] and not _nbservice._running)
finally:
    _nbs.photo_notes.Finder, _nbs.photo_notes.read_names, _nbs.faces.load_image = _nbkeep
ok(_nbfirst and _nbboth and _nbquiet == [True, True], 'photographed notes: a photo looked at is noted before the next one, Carnet closed meanwhile does not begin again')
# Derush: what is chosen in the rushes
from carnet import rushes as _ru
from carnet.db import MediaRush as _MediaRush
_ruk = _ru.keep(_ru.keep([], 5, 8), 8, 10); _ruk = _ru.keep(_ruk, 20, 25)
ok(_ruk == [(5, 8), (8, 10), (20, 25)] and _ru.keep(_ruk, 7, 9) == [(5, 10), (20, 25)] and _ru.keep(_ruk, 5, 8) == _ruk and _ru.drop(_ruk, 6, 21) == [(5, 6), (21, 25)] and _ru.keep(_ruk, 30, 30.1) == _ruk, f'derush: sentences that follow stay two passages, one over them makes one ({_ruk})')
def _ruio(*keys):
    found, begun = [], None
    for at, last in keys: found, begun = _ru.set_end(found, begun, at, last)
    return found, begun
ok(_ruio((1, False), (3, True), (6, False), (8, True)) == ([(1, 3), (6, 8)], None) and _ruio((1, False), (3, True), (6, False)) == ([(1, 3)], 6), 'derush: I and O as many times as wanted')
ok(_ruio((4, True)) == ([(0.0, 4)], None) and _ruio((1, False), (5, True), (2, False), (4, True)) == ([(2, 4)], None) and _ruio((1, False), (3, True), (7, True)) == ([(1, 3)], None), 'derush: inside a passage, I and O move its ends; O alone takes from the start')
ok(_ru.replaced([(1, 3), (6, 8)], 1, 5, 7) == [(1, 3), (5, 7)] and _ru.here([(1, 3), (6, 8)], 7) == 1 and _ru.here([(1, 3)], 4) == -1, 'derush: one passage drawn, the others stay')
_rusd = [_ru.Said(0, 4, 'Early.'), _ru.Said(10, 14, 'One.', 'Awa'), _ru.Said(14, 20, 'Two.'), _ru.Said(95, 99, 'Late.')]
_rubd = _ru.beside(_rusd, _ru.Shift(-5.0, 0.001, True), 60.0)
ok([(round(o.start, 3), round(o.end, 3), o.text) for o in _rubd] == [(5.005, 9.009, 'One.'), (9.009, 15.015, 'Two.')], f'derush: what the recorder heard, at the times of the video ({_rubd})')
ok([o.text for o in _ru.text_of(_rusd, 9.8, 20.1)] == ['One.', 'Two.'] and [o.text for o in _ru.text_of(_rusd, 15, 16)] == ['Two.'] and _ru.text_of(_rusd, 30, 40) == [], 'derush: the text of a passage')
ok(_ru.holds(_ruk, 5, 8) and not _ru.holds(_ruk, 9, 15), 'derush: a sentence is kept when most of it is')
_rur = _ru.Rush('kept', [(1.5, 4.25)], [_ru.Marker(2.0, 'The debt')], {'m2': _ru.Shift(-8.1234, 1.5e-5, True)})
ok(_ru.parse(_ru.dump(_rur), 'kept') == _rur and _ru.Rush().empty and not _rur.empty, 'derush: kept and read again')
ok(_ru.parse('{"passages": [[3, 1], ["a", 2], [1, 2], [NaN, 4]], "markers": [[-1, "x"], [2, 5], [1, "ok"]], "shifts": {"a": [1, 1, true], "b": 3}}', 'odd') == _ru.Rush('', [(1.0, 2.0)], [_ru.Marker(1.0, 'ok')]) and _ru.parse('[') == _ru.Rush(), 'derush: what is not well formed is left out')
ok(_ru.colour_of('b', ['a', 'b', 'a']) == 'purple' and _ru.colour_of('c', ['a', 'b']) == 'blue', 'derush: a colour for each name of marker')
def _rum(uuid, when, kind='video', place='Agadez', **more): return _Media(None, 1, kind, uuid, uuid, 1, uuid, uuid=uuid, captured_at=f'2026-12-28T{when}', place=place, duration=more.pop('duration', 10.0), **more)
_rud = [_rum('c', '10:40:00', category='interview', duration=800), _rum('a', '08:12:00'), _rum('b', '08:20:00'), _rum('z', '10:39:50', 'audio'), _rum('d', '10:55:00'), _rum('e', '10:58:00', place='Market'), _rum('f', '12:30:00', place='Market'), _rum('t', '13:00:00', 'audio', 'Market'), _rum('p', '13:10:00', 'photo')]
ok(_ru.is_interview(_rum('l', '09:00:00', duration=600.0), set()) and not _ru.is_interview(_rum('l', '09:00:00', duration=600.0, category='broll'), {'l'}), 'derush: a long video of no known kind opens like an interview')
ok([([m.uuid for m in x.media], x.interview) for x in _ru.moments(_rud, {'t'}, {'z'})] == [(['a', 'b'], False), (['c'], True), (['d'], False), (['e'], False), (['f'], False), (['t'], True)], 'derush: a day by moments, an interview alone, its recorder with it')
ok(_ru.state_of(_rum('r', '08:00:00', rating=-1), None) == 'left' and _ru.state_of(_rum('r', '08:00:00', rating=-1), _ru.Rush('kept')) == 'kept', 'derush: a rejected media is left, unless kept here')
_rudb = Database(tmp / 'rush-a' / 'carnet.db'); _rup = _rudb.save_project(Project(None, 'Rushes'))
_rudb.save_media([_Media(None, _rup.id, 'video', 'V/a.mov', 'a.mov', 1, 'a', uuid='a' * 32), _Media(None, _rup.id, 'video', 'V/b.mov', 'b.mov', 1, 'b', uuid='b' * 32)])
_rudb.save_rush(_MediaRush(None, _rup.id, 'a' * 32, 'kept', _ru.dump(_rur))); _rudb.save_rush(_MediaRush(None, _rup.id, 'a' * 32, 'left', _ru.dump(_rur)))
ok([r.state for r in _rudb.rushes(_rup.id)] == ['left'], 'derush: one record for a media')
from carnet import sync as _rusync, backup as _rubk
_ruother = Database(tmp / 'rush-b' / 'carnet.db'); _rudir = tmp / 'rush-share'; _rudir.mkdir()
for _db in (_rudb, _ruother): _rusync.synchronize(_db, _rudir)
_ruthere = _ruother.rushes(_ruother.find_project_by_uuid(_rup.uuid).id)
ok([(r.state, _ru.parse(r.content, 'kept')) for r in _ruthere] == [('left', _rur)], f'derush: synchronised ({_ruthere})')
# the stories made from what was kept
from carnet import story as _st
from carnet.db import Story as _Story
_stv = _st.Piece('v', 10.0, 18.0, over=[_st.Shot('s', 0.0, 3.0), _st.Shot('t', 1.0, 9.0)]); _stp = [_st.Part('One', [_stv, _st.Piece('w', 0.0, 4.0)])]
_stv.end = 16.0
ok(_st.parse(_st.dump(_stp)) == _stp and _stv.source == (10.0, 18.0) and _st.dump(_st.parse(_st.dump(_stp))) == _st.dump(_stp), 'story: kept and read again, with the passage it comes from')
ok(_st.parse('[{"title": 3, "pieces": [{"media": "a", "start": 2, "end": 1}, {"media": "a", "start": 0, "end": NaN}, {"media": "", "start": 0, "end": 1}, 4, {"media": "a", "start": 0, "end": 2, "over": [{"media": 1}, 5], "from": "x"}]}, "no"]') == [_st.Part('', [_st.Piece('a', 0.0, 2.0)])] and _st.parse('{') == [] and _st.parse('{"a": 1}') == [], 'story: what is not well formed is left out')
ok([(a, s.media, s.start, s.end) for a, s in _st.covers(_stv)] == [(0.0, 's', 0.0, 3.0), (3.0, 't', 1.0, 4.0)], 'story: the shots over a voice stop with it')
ok([a for a, _p in _st.times(_stp)] == [0.0, 6.0] and _st.length(_stp) == 10.0, 'story: its length')
ok(_st.used(_stp, 'v', 10.0, 18.0) and _st.used(_stp, 's', 0.0, 3.0) and not _st.used(_stp, 'v', 20.0, 25.0), 'story: a passage made shorter is still in the story')
def _stt(parts): return [(p.title, ''.join(x.media for x in p.pieces)) for p in parts]
_stq = []; [_st.add(_stq, _st.Piece(m, 0.0, 1.0)) for m in 'abcd']; _sta = _stq[0].pieces[0]
_st.split(_stq, (0, 2), 'Two'); ok(_stt(_stq) == [('', 'ab'), ('Two', 'cd')], 'story: a part from a place')
_st.move(_stq, _sta, (1, 1)); ok(_stt(_stq) == [('', 'b'), ('Two', 'cad')], 'story: a piece moved to another part')
_st.move(_stq, _sta, (1, 3)); _sto = _stt(_stq); _st.move(_stq, _sta, (1, 2)); ok(_sto == [('', 'b'), ('Two', 'cda')] == _stt(_stq), f'story: moved down in its part, or dropped where it was ({_sto})')
_st.move_part(_stq, _stq[1], 0); _stm = _stt(_stq); _st.move_part(_stq, _stq[0], 2); ok(_stm == [('Two', 'cda'), ('', 'b')] and _stt(_stq) == [('', 'b'), ('Two', 'cda')], 'story: a part moved with all it holds')
_st.join(_stq, _stq[1]); ok(_stt(_stq) == [('', 'bcda')], 'story: without its title, a part follows the one before')
_st.split(_stq, (0, 0), 'All'); ok(_stt(_stq) == [('All', 'bcda')] and _st.cleaned([_st.Part(), _st.Part('x')]) == [_st.Part('x')], 'story: no part without title nor piece')
_stw = _rudb.save_story(_Story(None, _rup.id, ' For AFP ', _st.dump(_stp))); _rusync.synchronize(_rudb, _rudir); _rusync.synchronize(_ruother, _rudir)
_stf = _ruother.stories(_ruother.find_project_by_uuid(_rup.uuid).id)
ok([(s.title, _st.parse(s.content)) for s in _stf] == [('For AFP', _stp)], f'story: synchronised ({_stf})')
_stz = tmp / 'story.zip'; _rubk.export_backup(_rudb, _stz); _str = Database(tmp / 'rush-c' / 'carnet.db'); _rubk.import_backup(_str, _stz)
ok([(x.title, x.content, x.uuid) for x in _str.stories(_str.list_projects()[0].id)] == [('For AFP', _stw.content, _stw.uuid)], 'story: in the backups')
_rudb.delete_story(_stw.id); _rusync.synchronize(_rudb, _rudir); _rusync.synchronize(_ruother, _rudir); ok(not _ruother.stories(_ruother.find_project_by_uuid(_rup.uuid).id), 'story: deleted everywhere')
ok(_ru.beside([_ru.Said(1.0, 2.0, 'Oui.', 'A', 'Yes.')], _ru.Shift(0.5), 10.0)[0].other == 'Yes.', 'derush: the translation follows its sentence')
# a sentence of a transcript, kept: with the others
from carnet.media_page import MediaPage as _RuPage
_rupg = types.SimpleNamespace(db=_rudb, _seen_as=lambda *a: a); _rumb = _rudb.media_by_uuid('b' * 32)
_RuPage.keep_sentence(_rupg, _rumb, 1000, 2000); _RuPage.keep_sentence(_rupg, _rumb, 2000, 3000); _RuPage.keep_sentence(_rupg, _rumb, 9000, 9500)
_rubs = next(r for r in _rudb.rushes(_rup.id) if r.media_uuid == 'b' * 32); _rubr = _ru.parse(_rubs.content, _rubs.state)
ok(_rubr.state == 'kept' and _rubr.passages == [(1.0, 2.0), (2.0, 3.0), (9.0, 9.5)], f'derush: sentences kept from the transcript ({_rubr})')
from carnet.db import Transcript as _RuTr
_rutr = _RuTr(None, _rup.id, 'b' * 32); _rutr.set_parts([(0, 1000, 'No.'), (1000, 2000, 'One.'), (2000, 3000, 'Two.'), (9000, 9500, 'Three.')]); _rutr.set_speakers([0, 1, 0, 1], {0: 'Fatima', 1: 'Awa'})
ok([(c.text, c.who, c.start) for c in _ru.said_in(_rutr, _rubr.passages, ['awa'])] == [('One.', '', 1000), ('Two.', 'Fatima', 2000), ('Three.', '', 9000)], 'derush: the sentences kept, no name of who asked for anonymity')
_rudb.forget_media([_rudb.media_by_uuid('a' * 32).id])
ok([r.media_uuid for r in _rudb.rushes(_rup.id)] == ['b' * 32], 'derush: forgotten with its media')
# the recorder placed to the millisecond, two clocks apart
import shutil as _rush
if _rush.which('ffmpeg'):
    import numpy as _np, wave as _wave
    _rng = _np.random.default_rng(7); _sr = 16000; _n = _sr * 100
    _loud = _np.interp(_np.arange(_n), _np.arange(0, _n, _sr // 80), _rng.random(len(range(0, _n, _sr // 80))) ** 3)
    _scene = _rng.standard_normal(_n) * _loud * 5000
    def _ruwav(name, data):
        with _wave.open(str(tmp / name), 'wb') as f: f.setnchannels(1); f.setsampwidth(2); f.setframerate(_sr); f.writeframes(_np.clip(data, -32000, 32000).astype(_np.int16).tobytes())
        return tmp / name
    _one = _ruwav('cam.wav', _scene[int(5.237 * _sr):int(85.237 * _sr)] * 0.5 + _rng.standard_normal(80 * _sr) * 150)
    _two = _ruwav('zoom.wav', _np.interp(_np.arange(95 * _sr) * 1.00008, _np.arange(_n), _scene))
    _found = _ru.align(_one, _two, -5.2, 80.0, 95.0)
    # at t in the camera, the scene is at t + 5.237, heard by the recorder at that / 1.00008
    _wrong = max(abs((t - _found.at(t)) - (t + 5.237) / 1.00008) for t in (0, 40, 80)) if _found else 9
    ok(_wrong < 0.004 and _found.sure and _ru.frames_adrift(_found, 1000.0, 25.0) in (1, 2, 3), f'derush: the recorder placed, its drift too ({_found}, {_wrong})')
    ok(_ru.align(_one, _ruwav('other.wav', _rng.standard_normal(95 * _sr) * 2000), -5.2, 80.0, 95.0) is None, 'derush: another sound is not placed')
# to DaVinci Resolve (one of our own)
from carnet import resolve_rushes as _rr, derush_send as _ds
class _RItem:
    def __init__(self, path): self.path, self.meta, self.flags, self.markers, self.third = path, {}, [], {}, {}
    def GetClipProperty(self, key): return {'File Path': self.path, 'FPS': '50' if 'C' in Path(self.path).name else ''}.get(key)
    def SetMetadata(self, key, value): self.meta[key] = value; return key != 'Rating'
    def GetMetadata(self, key): return self.meta.get(key, '')
    def SetThirdPartyMetadata(self, key, value): self.third[key] = value; return True
    def GetThirdPartyMetadata(self, key): return self.third.get(key, '')
    def ClearFlags(self, c): self.flags = [f for f in self.flags if f != c]
    def AddFlag(self, c): self.flags.append(c)
    def GetMarkers(self): return self.markers
    def DeleteMarkerAtFrame(self, frame): del self.markers[frame]; return True
    def AddMarker(self, frame, colour, name, note, length, custom): self.markers[frame] = {'color': colour, 'name': name, 'note': note, 'duration': length, 'customData': custom}; return True
class _RFolder:
    def __init__(self, name): self.name, self.subs, self.clips = name, [], []
    def GetName(self): return self.name
    def GetSubFolderList(self): return self.subs
    def GetClipList(self): return self.clips
class _RResolve:
    def __init__(self): self.root, self.folder, self.lines, self.now = _RFolder('Master'), None, [], None
    def GetProjectManager(self): return self
    def GetCurrentProject(self): return self
    def GetMediaPool(self): return self
    def GetSetting(self, _key): return '25'
    def GetTimelineCount(self): return len(self.lines)
    def GetTimelineByIndex(self, i): return self.lines[i - 1]
    def SetCurrentTimeline(self, line): self.now = line; return True
    def GetRootFolder(self): return self.root
    def AddSubFolder(self, parent, name): f = _RFolder(name); parent.subs.append(f); return f
    def SetCurrentFolder(self, f): self.folder = f
    def ImportMedia(self, paths): new = [_RItem(p) for p in paths]; self.folder.clips += new; return new
    def CreateEmptyTimeline(self, name): self.lines.append(name)
    def AppendToTimeline(self, parts): self.lines.append(parts)
_dsm = [_rum('1', '10:00:00', category='interview', people=[1, 2], duration=100.0), _rum('2', '10:00:00', 'audio', duration=200.0), _rum('3', '12:00:00', duration=4.0), _rum('4', '12:01:00')]
_dsf = {m.uuid: Path('/m') / n for m, n in zip(_dsm, ('C1.MOV', 'Z.WAV', 'C3.MOV', 'C4.MOV'))}
_dsr = {'1': _ru.Rush('kept', [(10.0, 14.0)], [_ru.Marker(11.0, 'The debt')], {'2': _ru.Shift(-5.0, 0.0, True)}), '3': _ru.Rush('kept'), '4': _ru.Rush('left')}
_dsw = types.SimpleNamespace(db=types.SimpleNamespace(anonymous_people=lambda: {2}),
    page=types.SimpleNamespace(project=Project(None, 'Agadez', '2026-12-27', ''), people_names=lambda: {1: 'Awa', 2: 'Secret'}),
    items={m.uuid: types.SimpleNamespace(media=m) for m in _dsm}, state=lambda u: _ru.state_of(None, _dsr[u]) if u in _dsr else '', rush=lambda u: _dsr.get(u, _ru.Rush()),
    path_of=_dsf.get, marker_names=lambda: ['The debt'], mate_of=lambda u: (_dsm[1], -5.0) if u == '1' else None, said=lambda u: [_ru.Said(9.0, 9.9, 'Before.', 'Me'), _ru.Said(10.0, 13.9, 'I owe him.', 'Anonymous')] if u == '1' else [])
_dsg = _ds.gather(_dsw); _dsp = _rr.plan(_dsg.project, _dsg.clips)
ok([b['name'][:6] for b in _dsp['bins']] == ['Day 02'] and [Path(c['path']).name for c in _dsp['bins'][0]['clips']] == ['C1.MOV', 'Z.WAV', 'C3.MOV'] and 'Secret' not in json.dumps(_dsp), 'resolve: what was kept and its recorder, no name of who asked for anonymity')
_dsres = _RResolve(); _dssaid = _rr.apply_plan(_dsres, _dsp, lambda _l: None)
ok(_dssaid == {'count': 3, 'refused': [], 'missing': 0} and _dsres.lines == [], f'resolve: the clips kept, no timeline made ({_dssaid})')
_dsc = _dsres.root.subs[0].subs[0].clips[0]
ok([(f, m['color'], m['name'], m['note']) for f, m in sorted(_dsc.markers.items())] == [(500, 'Green', 'Anonymous', 'I owe him.'), (550, 'Sand', 'The debt', '')], f'resolve: the markers, and one over what was kept ({_dsc.markers})')
_dsc.meta['Description'] = 'My own words'; _dsc.markers[7] = {'color': 'Red', 'name': 'Mine', 'note': '', 'duration': 1, 'customData': ''}; _dsr['1'].markers[0].name = 'Money'; _dsm[0].caption = 'Changed'; _dsg = _ds.gather(_dsw)
_dssaid = _rr.apply_plan(_dsres, _rr.plan(_dsg.project, _dsg.clips), lambda _l: None)
ok(_dsres.lines == [] and len(_dsres.root.subs[0].subs) == 1 and len(_dsres.root.subs[0].subs[0].clips) == 3 and _dsc.meta['Description'] == 'My own words' and sorted(m['name'] for m in _dsc.markers.values()) == ['Anonymous', 'Mine', 'Money'], f'resolve: sent again, nothing doubled, what was written there kept ({_dssaid}, {_dsc.markers})')
_dskeep = _rr.connect
def _dsno(): raise _rr.ResolveError('Not running')
_rr.connect = _dsno
try: _dstold = _ds.send(_dsg)
finally: _rr.connect = _dskeep
ok(_dstold.explain.startswith('Not running') and 'Local' in _dstold.explain, 'resolve: not reached, said how')
# Derush: one at a time, decided or only passed
from carnet import derush_player as _dpl, derush_widgets as _dwg, derush_window as _dwi
_DwW = _dwi.DerushWindow
class _DwFake(types.SimpleNamespace):
    settle, turn, beside, _to_see, remember, undo, choose, known_tags, set_tag, set_category, _change, _in, scopes, show_scope, show_only, _listed = (getattr(_DwW, n) for n in ('settle', 'turn', 'beside', '_to_see', 'remember', 'undo', 'choose', 'known_tags', 'set_tag', 'set_category', '_change', '_in', 'scopes', 'show_scope', 'show_only', '_listed'))
    def rush(self, u): return self.rushes[u]
    def state(self, u): return _ru.state_of(self.items[u].media, self.rushes[u])
    def save(self, u): self.did.append(('save', u))
    def say(self): self.did.append('say')
    def open(self, u): self.did.append(u); self.shot = self.page_of(u)
    def page_of(self, u): return types.SimpleNamespace(uuid=u, rush=self.rushes[u], begun=None, finish=lambda: self.did.append('finish'), refresh=lambda: None, show_about=lambda: None, show_undo=lambda: None)
def _dwfake(states, here, media=None):
    w = _DwFake(rushes={u: _ru.Rush(state=v) for u, v in states.items()}, order=list(states), all=list(states), did=[], scope=('', ''), only='', _undo=[], _tags=[], _changing=False,
                items={u: types.SimpleNamespace(media=types.SimpleNamespace(rating=0, category='', tags=[], day='2026-12-28', place='', people=[], **{})) for u in states},
                page=types.SimpleNamespace(project=types.SimpleNamespace(id=1), renew=lambda _i: None, save=lambda _i: None, people_names=lambda: {1: 'Awa', 2: 'Secret'}),
                db=types.SimpleNamespace(media_tags_by_use=lambda _p: ['Street', 'Hands'], anonymous_people=lambda: {2}))
    w.shot = w.page_of(here); return w
_dww = _dwfake({'a': '', 'b': '', 'c': 'kept', 'd': ''}, 'b'); _dww.settle('kept')
ok(_dww.rushes['b'].state == 'kept' and _dww.did == ['finish', ('save', 'b'), 'c'], f'derush: kept, then the next one, seen or not ({_dww.did})')
_dww.turn(1); _dww.settle('left'); ok([_dww.state(u) for u in 'abcd'] == ['', 'kept', 'kept', 'left'] and _dww.did[-1] == 'say' and _dww.shot.uuid == 'd', 'derush: after the last one, it stays there')
_dww.open('a'); _dww.settle('left'); _dww.show_only('kept'); _dwk = _dww.order; _dww.show_only('see'); ok(_dwk == ['b', 'c'] and _dww.order == [] and _dww.shot.uuid == 'b', 'derush: only those kept; none left to see'); _dww.show_only('left'); _dww.undo(); ok(_dww._listed({'a'}) == ['a', 'd'], 'derush: one decided stays in the row'); _dww.only = ''; _dww.order = _dww._listed(); _dww.settle('left')
_dww.undo(); _dww.undo(); ok([_dww.state(u) for u in 'abcd'] == ['', 'kept', 'kept', ''] and _dww.shot.uuid == 'd', 'derush: undone one at a time, and shown')
_dww.undo(); _dww.undo(); ok([_dww.state(u) for u in 'abcd'] == ['', '', 'kept', ''] and _dww._undo == [], 'derush: undone to the first, nothing after it')
_dww = _dwfake({'a': 'left', 'b': '', 'c': 'kept'}, 'b'); [_dww.turn(by) for by in (1, 1, -1, -1, -1)]
ok(_dww.did == ['c', 'b', 'a'] and [_dww.state(u) for u in 'abc'] == ['left', '', 'kept'], f'derush: before and after go through all, seen or not, and decide nothing ({_dww.did})')
_dww.set_category('b', 'broll'); _dwcat = _dww.items['b'].media.category; _dww.set_category('b', 'broll'); ok((_dwcat, _dww.items['b'].media.category) == ('broll', ''), 'derush: a category given, then taken away')
_dww.set_tag('b', ' hands '); _dwtag = _dww.items['b'].media.tags; _dww.set_tag('b', 'Hands'); ok((_dwtag, _dww.items['b'].media.tags) == (['Hands'], []), 'derush: a tag given as it is written elsewhere, then taken away')
_dww.undo(); ok(_dww.items['b'].media.tags == ['Hands'], 'derush: a tag undone')
_dww.db.media_tags_by_use = lambda _p: ['Night', 'Hands', 'Street']; ok(_dww.known_tags() == ['Street', 'Hands', 'Night'], 'derush: a tag never changes of key')
ok([_dwg.digit_of(k, c) for k, c in ((0xe9, 11), (0x31, 10), (0xe0, 19), (0xffb3, 81), (0x70, 33))] == [2, 1, 0, 3, None], 'derush: figures without Shift on a French keyboard')
for _u, _d, _p, _w in (('a', '2026-12-27', 'Agadez', [1]), ('b', '2026-12-28', 'Agadez', [2]), ('c', '2026-12-28', 'Arlit', [1])): vars(_dww.items[_u].media).update(day=_d, place=_p, people=_w)
_dwsc = _dww.scopes(); ok([(t, [s for s, _n in r]) for t, r in _dwsc] == [('', [('', '')]), ('Days', [('day', '2026-12-27'), ('day', '2026-12-28')]), ('Places', [('place', 'Agadez'), ('place', 'Arlit')]), ('People', [('person', 1), ('person', -1)])] and 'Secret' not in str(_dwsc), f'derush: the reportage, its days, places and people, no name of who asked for anonymity ({_dwsc})')
_dwso = []
for _s in (('place', 'Agadez'), ('person', 1), ('person', -1), ('day', '2026-12-28'), ('', '')): _dww.show_scope(_s); _dwso.append(''.join(_dww.order))
ok(_dwso == ['ab', 'ac', 'b', 'bc', 'abc'], f'derush: only what is of the day, the place or the person ({_dwso})')
_dpr = _ru.Rush(); _dps = []
_dpp = types.SimpleNamespace(rush=_dpr, _current=types.SimpleNamespace(start=2.0, end=5.0), _step=_dps.append)
_dpp._choose = lambda p: setattr(_dpr, 'passages', p)
_dpl.ShotPage.keep_sentence(_dpp); _dpk = list(_dpr.passages); _dpl.ShotPage.keep_sentence(_dpp)
ok(_dpk == [(2.0, 5.0)] and _dpr.passages == [] and _dps == [1], 'derush: Enter keeps the sentence and goes on, once more it is not kept')
_dtgot = []; _dtp = types.SimpleNamespace(rush=_ru.Rush(passages=[(1.0, 7.0)]), media=types.SimpleNamespace(kind='video'), _rate=lambda: 25.0, length=20.0, _choose=_dtgot.append, seek=lambda s: _dtgot.append(round(s, 3)))
_dpl.ShotPage._trimmed(_dtp, 0, 1.0, 8.447); _dpl.ShotPage._trimmed(_dtp, 0, 2.013, 7.0); ok(_dtgot == [[(1.0, 8.44)], 8.4, [(2.0, 7.0)], 2.0], f'derush: an end drawn is on a frame, which is seen ({_dtgot})')
# what is said: written, then translated, for a video as for its recorder
_dwjobs = {}; _dwsaid = {'v': types.SimpleNamespace(language='ar', translated=lambda: None), 'r': types.SimpleNamespace(language='ha', translated=lambda: None), 'f': types.SimpleNamespace(language='fr', translated=lambda: None), 't': types.SimpleNamespace(language='ar', translated=lambda: ('fr', []))}
_dwm = {u: types.SimpleNamespace(uuid=u) for u in 'vrftnmc'}; _dwasked = []
_dww = types.SimpleNamespace(app=types.SimpleNamespace(transcriber=types.SimpleNamespace(jobs=_dwjobs, ready=lambda: '', translation_ready=lambda: 'no model', start=lambda m, p: _dwasked.append((m.uuid, p)), translate=None)), items={u: types.SimpleNamespace(media=m) for u, m in _dwm.items()},
                             db=types.SimpleNamespace(transcript=_dwsaid.get), mate_of=lambda u: (_dwm['r'], 0.0) if u == 'm' else None, view=types.SimpleNamespace(sound=lambda u: types.SimpleNamespace(tracks=[1], silent=True) if u == 'c' else None), path_of=lambda u: '/' + u, _reader=lambda: 'fr', toast=_dwasked.append)
_dwgot = {u: (lambda f: f and (f[0].uuid, f[1]))(_dwi.DerushWindow.words_job(_dww, u)) for u in 'vftnmc'}
ok(_dwgot == {'v': ('v', False), 'f': None, 't': None, 'n': ('n', True), 'm': ('r', False), 'c': None}, f'derush: what is said is written or translated where it is not yet ({_dwgot})')
_dww.words_job = lambda u: _dwi.DerushWindow.words_job(_dww, u); [_dwi.DerushWindow.ask_words(_dww, u) for u in 'nvf']; ok(_dwasked == [('n', '/n'), 'no model'], 'derush: asked from the text, or what is missing is told')
# Derush, one frame at a time
_frates = (23.976, 24000 / 1001, 24, 25, 29.97, 30000 / 1001, 50, 59.94, 60, 120)
ok(all(_ru.frame_at(n / r, r) == n == _ru.frame_at((n + 0.5) / r, r) for r in _frates for n in range(0, 20000, 7)), 'derush: the frame seen at a moment, at every rate')
ok([_ru.frame_text(n, r) for n, r in ((0, 25), (24, 25), (25, 25), (1637, 25), (90000, 25), (30, 30000 / 1001), (29, 30000 / 1001))] == ['00:00:00:00', '00:00:00:24', '00:00:01:00', '00:01:05:12', '01:00:00:00', '00:00:01:00', '00:00:00:29'], 'derush: a frame told by its time')
_frio = (_ru.on_frame(3.013, 25, False), _ru.on_frame(3.013, 25, True)); ok(_frio == (3.0, 3.04), f'derush: I at the start of the frame seen, O at its end ({_frio})')
from carnet.checks_window import Player as _FrP
_frst = types.SimpleNamespace(went=[]); _frst.is_seeking = lambda: False; _frst.is_prepared = lambda: True; _frst.pause = lambda: None; _frst.seek = _frst.went.append; _frst.play = lambda: None
_frp = _FrP.__new__(_FrP); _frtold, _frask = [], []; _frp.stream, _frp.frame, _frp.still, _frp._wanted, _frp._gone, _frp._told = _frst, None, None, None, False, _frtold.append; _frp.rests = None
_frp._reader = types.SimpleNamespace(ask=_frask.append, close=lambda: _frask.append('closed')); _frat = 1.0
for _ in range(6): _frp.step(1, 25, _frat, 1.2); _frat = _frtold[-1]
ok(_frp.frame == 29 and _frtold == [1.04, 1.08, 1.12, 1.16, 1.16, 1.16] and round(_frask[-1], 3) == 1.18, f'derush: one frame further each time, not past the end ({_frtold}, {_frask})')
_frp.play(); ok(_frp.frame is None and _frst.went == [1160000] and _frask[-1] == 'closed', f'derush: played again from the frame seen ({_frst.went})')
# moved there, never played; the space bar goes on from there
_frst.went.clear(); _frtold.clear(); _frplayed = []; _frst.play = lambda: _frplayed.append(1); _frp._reader = types.SimpleNamespace(ask=_frask.append, close=lambda: None)
_frp.rest(3.013, 25, 10.0); ok(_frp.frame == 76 and _frtold == [3.04] and not _frplayed, f'derush: a video moved to a sentence stays there, never before it ({_frtold})')
_frp.play(); _frp.rest(4.3, 0, 10.0); _frstay = list(_frtold); _frp._on_time(); ok(_frp.rests == 4.3 and _frtold == _frstay and len(_frplayed) == 1, 'derush: a sound moved stays there, whatever the file says')
_frst.went.clear(); _frp.play(); ok(_frp.rests is None and _frst.went == [4300000], 'derush: played from where it was moved')
# what has a passage is kept
_rum = types.SimpleNamespace(rating=0); _rux = types.SimpleNamespace(rating=dbm.REJECTED)
ok([_ru.state_of(m, _ru.Rush(state=s, passages=p)) for m, s, p in ((_rum, '', []), (_rum, '', [(0, 1)]), (_rum, 'left', [(0, 1)]), (_rux, '', []), (_rux, '', [(0, 1)]))] == ['', 'kept', 'left', 'left', 'kept'], 'derush: a passage makes it kept, unless it was left')
def _duchoose(state, before, after):
    r_ = _ru.Rush(state=state, passages=before); said_ = []
    w_ = types.SimpleNamespace(rush=lambda u: r_, state=lambda u: _ru.state_of(_rum, r_), save=lambda u: said_.append('save'), say=lambda: said_.append('days'))
    _dwi.DerushWindow.choose(w_, 'a', after); return w_.state('a'), said_
ok([_duchoose(*a) for a in (('', [], [(0, 1)]), ('', [(0, 1)], []), ('left', [], [(0, 1)]), ('left', [(0, 1), (2, 3)], [(0, 1)]), ('kept', [(0, 1)], []))] == [('kept', ['save', 'days']), ('', ['save', 'days']), ('kept', ['save', 'days']), ('left', ['save']), ('kept', ['save'])], 'derush: passages set, and without any left it is to see again')
# the keys: the arrows move, P and X choose
from gi.repository import Gdk as _DkGdk
_dkdid = []; _dkp = types.SimpleNamespace(window=types.SimpleNamespace(settle=_dkdid.append, turn=lambda by: _dkdid.append(('turn', by))), category=types.SimpleNamespace(popup=lambda: _dkdid.append('category')), ask_tag=None, nudge=lambda n: _dkdid.append(('frame', n)), seek=lambda s: _dkdid.append(('to', s)), position=lambda: 10.0, _step=lambda by: _dkdid.append(('sentence', by)), toggle=None, keep_sentence=None, mark=None, take_away=None, set_end=None)
for _k, _sh in ((_DkGdk.KEY_Right, False), (_DkGdk.KEY_Left, False), (_DkGdk.KEY_Right, True), (_DkGdk.KEY_Left, True), (_DkGdk.KEY_p, False), (_DkGdk.KEY_X, False), (_DkGdk.KEY_l, False), (_DkGdk.KEY_Up, False), (_DkGdk.KEY_Down, False), (_DkGdk.KEY_Down, True), (_DkGdk.KEY_c, False)): _dpl.ShotPage.on_key(_dkp, _k, _sh)
ok(_dkdid == [('frame', 1), ('frame', -1), ('to', 11.0), ('to', 9.0), 'kept', 'left', ('to', 15.0), ('turn', -1), ('turn', 1), ('sentence', 1), 'category'] and not _dpl.ShotPage.on_key(_dkp, _DkGdk.KEY_comma), f'derush: arrows to move, P and X to choose, C for the category ({_dkdid})')
# the frame seen is the right one, also before a key frame of an open group
from carnet import frame_reader as _fr, speed_stream as _frss
if shutil.which('ffmpeg') and _frss.available():
    import numpy as _frnp, time as _frtime
    from gi.repository import Gdk as _FrGdk
    _frpx = _frnp.zeros((150, 48, 320), _frnp.uint8)
    for _k in range(150):
        for _b in range(8): _frpx[_k, :, _b * 40:_b * 40 + 40] = 235 if _k >> _b & 1 else 16
    _frf = tmp / 'numbered.mp4'
    _frmade = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'gray', '-s', '320x48', '-r', '25', '-i', '-', '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-x264-params', 'keyint=12:min-keyint=12:scenecut=0:open-gop=1:bframes=3', str(_frf)], input=_frpx.tobytes()).returncode == 0
    if _frmade:
        def _frnum(t):
            b, stride = _FrGdk.TextureDownloader.new(t).download_bytes(); b = b.get_data()
            return sum(1 << k for k in range(8) if b[t.get_height() // 2 * stride + (k * 40 + 20) * 4 + 1] > 125)
        _frr = _fr.FrameReader(_frf, lambda _t: None)
        _frgot = [(n, _frnum(_frr.frame((n + 0.5) / 25))) for n in [*range(150), *range(149, -1, -1), 140, 5, 59, 22, 23, 10, 11, 0, 175]]
        ok(all(a == b for a, b in _frgot[:-1]) and _frgot[-1][1] == 149, f'derush: each frame is the one asked, forward, back and far ({[g for g in _frgot if g[0] != g[1]]})'); _frr.close()
        _frseen = []; _frr = _fr.FrameReader(_frf, lambda _t: None); _frr._show = lambda t: _frseen.append(_frnum(t)) if t is not None else None
        _frr.ask(4.02); _frt = _frtime.time()
        while _frseen[-1:] != [100] and _frtime.time() - _frt < 8: _frtime.sleep(0.02)
        _frfirst = list(_frseen); _frseen.clear()
        for _k in range(40): _frr.ask(0.1 + _k * 0.13); _frtime.sleep(0.005)
        while _frseen[-1:] != [129] and _frtime.time() - _frt < 16: _frtime.sleep(0.02)
        ok(len(_frfirst) == 2 and _frfirst[1] == 100 and _frseen[-1:] == [129], f'derush: far away a key frame first, then the one asked; dragged, it ends on the last asked ({_frfirst}, {_frseen})'); _frr.close()
# the accent is Carnet's own, everywhere
_gzcss = (Path(__file__).resolve().parent.parent / 'src' / 'style.css').read_text()
from carnet import widgets as _gzw; from gi.repository import Adw as _GzAdw
ok('@accent' not in _gzcss and all(f'--accent-color: {c};' in _gzcss for c in _gzw.GLAZ) and not any('get_accent_color' in x.read_text() for x in (Path(__file__).resolve().parent.parent / 'src').glob('*.py')), 'glaz: the accent of style.css, never that of the desktop')
_gzdark = _GzAdw.StyleManager.get_default().get_dark()
ok(_gzw.accent().to_string() == ('rgb(91,187,164)' if _gzdark else 'rgb(0,93,102)'), 'glaz: the same for what is drawn')
# packaging: every module of src/ is installed by meson
_mb = (Path(__file__).resolve().parent.parent / 'src' / 'meson.build').read_text()
_mods = sorted(x.name for x in (Path(__file__).resolve().parent.parent / 'src').glob('*.py'))
ok(all(f"'{m}'," in _mb for m in _mods), 'packaging: every module listed in src/meson.build: ' + ', '.join(m for m in _mods if f"'{m}'," not in _mb))
print('ALL OK')
