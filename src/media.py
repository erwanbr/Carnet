# media.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Media files: scanning a memory card, naming, verified copies, re-linking.

Nothing here writes to the source: files are opened read only, and copies
are written next to their destination before being renamed into place,
once their checksum matches the source. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import string
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from gettext import gettext as _
from pathlib import Path

from . import exif
from .dates import day_number
from .db import AUDIO, PHOTO, VIDEO, Media


def N_(message: str) -> str:  # noqa: N802
    """Mark a string for translation without translating it yet."""
    return message


RAW_EXTENSIONS = frozenset({
    '.nef', '.nrw', '.cr2', '.cr3', '.crw', '.arw', '.srf', '.sr2', '.dng',
    '.raf', '.orf', '.rw2', '.pef', '.srw', '.x3f', '.3fr', '.iiq', '.erf',
    '.kdc', '.mrw', '.mos'})
PHOTO_EXTENSIONS = RAW_EXTENSIONS | {
    '.jpg', '.jpeg', '.png', '.tif', '.tiff', '.heic', '.heif', '.hif',
    '.webp', '.avif'}
VIDEO_EXTENSIONS = frozenset({
    '.mov', '.mp4', '.m4v', '.avi', '.mts', '.m2ts', '.mkv', '.mxf', '.3gp',
    '.mpg', '.mpeg', '.wmv', '.webm', '.insv', '.360'})
AUDIO_EXTENSIONS = frozenset({
    '.wav', '.bwf', '.mp3', '.m4a', '.aac', '.flac', '.ogg', '.opus',
    '.aif', '.aiff', '.wma'})

# Translators: default folders of imported media; keep the {fields}.
DEFAULT_TEMPLATES = {
    PHOTO: N_('Photos/{date}/{name}{ext}'),
    VIDEO: N_('Videos/{date}/{name}{ext}'),
    AUDIO: N_('Audio/{date}/{name}{ext}'),
}
DATE_FIELDS = ('date', 'time', 'year', 'month', 'day')
FIELDS = (*DATE_FIELDS, 'name', 'ext', 'camera', 'reportage_day', 'project',
          'counter')
CHUNK = 4 * 1024 * 1024


class TemplateError(ValueError):
    """A naming template that cannot be used (the message says why)."""


class Cancelled(Exception):
    """The person stopped the import."""


class VerifyError(OSError):
    """The copy does not match the original."""


def kind_of(name: str) -> str | None:
    """PHOTO, VIDEO or AUDIO from a file name; None for other files."""
    extension = os.path.splitext(name)[1].lower()
    if extension in PHOTO_EXTENSIONS:
        return PHOTO
    if extension in VIDEO_EXTENSIONS:
        return VIDEO
    if extension in AUDIO_EXTENSIONS:
        return AUDIO
    return None


def is_raw(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in RAW_EXTENSIONS


def source_key(name: str, size: int) -> str:
    """What identifies a file of a memory card, wherever it is copied.

    The name and size: camera counters wrap, but compressed photos and
    videos are never the same size to the byte. Times are left out, as
    they depend on the time zone of the computer reading the card.
    """
    return f'{name.lower()}|{size}'


# -- scanning a card ------------------------------------------------------

@dataclass
class SourceFile:
    """A media file found on a memory card (or any folder)."""

    path: Path
    kind: str
    size: int
    captured_at: str            # 'YYYY-MM-DDTHH:MM:SS'
    meta: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def key(self) -> str:
        return source_key(self.path.name, self.size)

    @property
    def day(self) -> str:
        return self.captured_at[:10]


def wav_info(path: str | Path) -> dict:
    """Recording time and recorder of a broadcast WAV file (bext chunk).

    Field recorders (Zoom, Tascam, Sound Devices…) write when the take
    started and their own name. Keys: captured_at ('' if absent) and
    camera (the recorder).
    """
    found = {'captured_at': '', 'camera': ''}
    data = b''
    try:
        with open(path, 'rb') as handle:
            header = handle.read(12)
            if header[:4] not in (b'RIFF', b'RF64', b'BW64') or \
                    header[8:12] != b'WAVE':
                return found
            for _index in range(64):
                chunk = handle.read(8)
                if len(chunk) < 8:
                    break
                name, size = chunk[:4], int.from_bytes(chunk[4:], 'little')
                if name == b'bext':
                    data = handle.read(min(size, 602))
                    break
                if name == b'data' and size in (0, 0xFFFFFFFF):
                    break      # RF64 data size elsewhere: stop looking
                handle.seek(size + (size & 1), os.SEEK_CUR)
            else:
                return found
    except OSError:
        return found
    if len(data) < 338:
        return found
    found['camera'] = data[256:288].split(b'\0')[0].decode(
        'latin-1').strip()
    day = data[320:330].decode('latin-1').replace(':', '-').replace('/', '-')
    time = data[330:338].decode('latin-1').replace('-', ':').replace('.',
                                                                     ':')
    try:
        found['captured_at'] = datetime.fromisoformat(
            f'{day}T{time}').isoformat(timespec='seconds')
    except ValueError:
        pass
    return found


def recording_time(tag: str, file_time: datetime, duration: float) -> str:
    """When a video or sound started, by the clock of the camera (ISO).

    Photos are dated by the camera's own clock (EXIF), so videos must be
    too. Their container date (QuickTime/MP4) is precise but usually UTC,
    and some cameras write their local time there instead. The file's
    date on the card, written by the camera's clock when the take ended,
    tells which: the gap between the two, rounded to a quarter of an hour,
    is the camera's time zone. When the card's date is unusable (more than
    14 hours away), the container date is shown in this computer's time
    zone. A date without time zone is taken as is; '' if unusable.
    """
    try:
        moment = datetime.fromisoformat(tag)
    except ValueError:
        return ''
    if moment.year < 1980:          # clock never set: 1904, 1970…
        return ''
    naive = moment.replace(tzinfo=None)
    if moment.tzinfo is None:
        return naive.isoformat(timespec='seconds')
    utc = moment.astimezone(timezone.utc).replace(tzinfo=None)
    gap = (file_time - (utc + timedelta(seconds=duration))).total_seconds()
    quarters = round(gap / 900)
    if abs(quarters) <= 14 * 4:
        start = utc + timedelta(minutes=15 * quarters)
    else:
        start = moment.astimezone().replace(tzinfo=None)
    return start.isoformat(timespec='seconds')


def scan(folder: str | Path, cancelled: Callable[[], bool] = lambda: False,
         read_info: Callable[[Path], dict] | None = None,
         ) -> list[SourceFile]:
    """Every photo, video and sound under `folder`, oldest first.

    Hidden files and folders are skipped. Each file is dated as the
    device recorded it: EXIF data of photos, the recorder's date of WAV
    files, the container's date of videos and sounds (`read_info`, which
    reads it with GStreamer, also gives their duration and size) and, when
    the file says nothing, its date on the card. Never the day of the
    import.
    """
    found = []
    for directory, folders, names in os.walk(folder):
        folders[:] = sorted(f for f in folders if not f.startswith('.'))
        for name in sorted(names):
            if cancelled():
                raise Cancelled
            kind = kind_of(name)
            if kind is None or name.startswith('.'):
                continue
            path = Path(directory) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            file_time = datetime.fromtimestamp(stat.st_mtime)
            if kind == PHOTO:
                meta = exif.read_metadata(path)
            else:
                meta = wav_info(path) if name.lower().endswith(
                    ('.wav', '.bwf')) else {'captured_at': '', 'camera': ''}
                if read_info is not None:
                    info = read_info(path)
                    for key in ('duration', 'width', 'height'):
                        meta[key] = info.get(key, 0)
                    if not meta['captured_at'] and info.get('recorded'):
                        meta['captured_at'] = recording_time(
                            info['recorded'], file_time,
                            info.get('duration', 0))
            captured = meta.get('captured_at') or file_time.isoformat(
                timespec='seconds')
            found.append(SourceFile(path, kind, stat.st_size, captured,
                                    meta))
    found.sort(key=lambda f: (f.captured_at, str(f.path)))
    return found


def looks_like_card(folder: str | Path, limit: int = 2000) -> bool:
    """Whether a disk holds media: a camera's DCIM folder, or photos,
    videos or sounds near its top (a sound recorder, a drone…)."""
    folder = Path(folder)
    if (folder / 'DCIM').is_dir():
        return True
    seen = 0
    for directory, folders, names in os.walk(folder):
        depth = len(Path(directory).relative_to(folder).parts)
        folders[:] = [f for f in folders if not f.startswith('.')
                      and depth < 3]
        for name in names:
            if kind_of(name) is not None and not name.startswith('.'):
                return True
            seen += 1
            if seen > limit:
                return False
    return False


# -- naming ---------------------------------------------------------------

def template_values(source: SourceFile, title: str, start_date: str | None,
                    counter: int) -> dict:
    """The values `render` needs for a file of a card."""
    captured = datetime.fromisoformat(source.captured_at)
    stem, dot, extension = source.name.rpartition('.')
    if not dot:
        stem, extension = source.name, ''
    return {
        'captured': captured,
        'name': stem,
        'ext': f'.{extension}' if extension else '',
        'camera': source.meta.get('camera', ''),
        'reportage_day': day_number(captured.date(), start_date),
        'project': project_slug(title),
        'counter': counter,
    }


def default_template(kind: str) -> str:
    return _(DEFAULT_TEMPLATES[kind])


def _parse(template: str) -> list[tuple[str, str | None, str]]:
    """(literal text, field, format) parts; raises TemplateError."""
    try:
        parts = list(string.Formatter().parse(template))
    except ValueError as error:
        raise TemplateError(_('Unbalanced braces')) from error
    result = []
    for literal, name, spec, conversion in parts:
        if name is not None:
            if conversion or name not in FIELDS:
                raise TemplateError(_('Unknown field: {%s}') % name)
        result.append((literal, name, spec or ''))
    return result


def check_template(template: str) -> None:
    """Raise TemplateError if a naming template cannot be used."""
    template = template.strip()
    if not template:
        raise TemplateError(_('The template is empty'))
    if template.startswith('/') or '\\' in template:
        raise TemplateError(_('Use a path relative to the media folder'))
    parts = _parse(template)
    names = {name for _literal, name, _spec in parts}
    if not names & {'name', 'counter'}:
        raise TemplateError(_('Use {name} or {counter} in the file name'))
    if any(part == '..' for part in template.split('/')):
        raise TemplateError(_('“..” is not allowed'))
    render(template, {'captured': datetime(2026, 12, 2, 14, 5, 9),
                      'name': 'DSC_0001', 'ext': '.NEF', 'camera': 'Z 6',
                      'reportage_day': 1, 'project': 'Project',
                      'counter': 1})


def _clean_part(part: str) -> str:
    """A folder or file name usable on any common file system."""
    part = ''.join('_' if ch in '<>:"|?*\\' or ord(ch) < 32 else ch
                   for ch in part)
    return part.strip().lstrip('.').rstrip(' .')


def render(template: str, values: dict) -> str:
    """The relative path given by a template.

    `values` holds `captured` (a datetime), `name` (the original name
    without extension), `ext` (its extension, with the dot), `camera`,
    `reportage_day` (a number or None), `project` and `counter`. Date
    fields take strftime formats ({date:%Y/%m} makes two folders); other
    values never add folders.
    """
    captured: datetime = values['captured']
    out = []
    for literal, name, spec in _parse(template):
        out.append(literal)
        if name is None:
            continue
        if name in DATE_FIELDS:
            text = captured.strftime(spec) if spec else {
                'date': captured.strftime('%Y-%m-%d'),
                'time': captured.strftime('%H-%M-%S'),
                'year': f'{captured.year:04d}',
                'month': f'{captured.month:02d}',
                'day': f'{captured.day:02d}'}[name]
        else:
            value = values.get(name)
            if name in ('counter', 'reportage_day'):
                value = value or 0
                spec = spec or ('04d' if name == 'counter' else '02d')
            else:
                value = str(value or '')
            try:
                text = format(value, spec)
            except ValueError as error:
                raise TemplateError(
                    _('Bad format for {%s}') % name) from error
            text = text.replace('/', '-')
        out.append(text)
    parts = [_clean_part(part) for part in ''.join(out).split('/')]
    parts = [part for part in parts if part]
    if not parts or '..' in parts:
        raise TemplateError(_('The template gives an empty name'))
    return '/'.join(parts)


def unique_path(root: Path, relative: str, taken: set[str]) -> str:
    """`relative`, or 'name_2.ext'… if a file (or a planned one) has it."""
    candidate = relative
    stem, dot, extension = relative.rpartition('.')
    if not dot or '/' in extension:
        stem, extension = relative, ''
    number = 2
    while candidate in taken or (root / candidate).exists():
        candidate = f'{stem}_{number}' + (f'.{extension}' if extension
                                          else '')
        number += 1
    return candidate


# -- verified copies ------------------------------------------------------

def checksum(path: str | Path, progress: Callable[[int], None] | None = None,
             cancelled: Callable[[], bool] = lambda: False) -> str:
    """'blake2b:…' of a file's content."""
    digest = hashlib.blake2b()
    with open(path, 'rb') as handle:
        while chunk := handle.read(CHUNK):
            if cancelled():
                raise Cancelled
            digest.update(chunk)
            if progress:
                progress(len(chunk))
    return f'blake2b:{digest.hexdigest()}'


def _drop_cache(handle) -> None:
    """Ask the system to forget a file's pages, so that reading it again
    reads the disk and not the copy in memory."""
    try:
        os.posix_fadvise(handle.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


def copy_verified(source: Path, target: Path,
                  progress: Callable[[int], None] | None = None,
                  cancelled: Callable[[], bool] = lambda: False) -> str:
    """Copy a file, check the copy against the original, return its sum.

    `progress` hears of every chunk read: each byte twice (copy, check).

    The copy is written as a hidden '.part' file, flushed to the disk,
    read back and compared, then renamed: `target` only ever appears
    complete and verified. The source is only read. Raises VerifyError if
    the copy differs, Cancelled if `cancelled()` became true.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f'.{target.name}.part')
    digest = hashlib.blake2b()
    try:
        with open(source, 'rb') as reader, open(partial, 'wb') as writer:
            while chunk := reader.read(CHUNK):
                if cancelled():
                    raise Cancelled
                digest.update(chunk)
                writer.write(chunk)
                if progress:
                    progress(len(chunk))
            writer.flush()
            os.fsync(writer.fileno())
            _drop_cache(writer)
        stat = source.stat()
        os.utime(partial, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        expected = f'blake2b:{digest.hexdigest()}'
        if checksum(partial, progress, cancelled) != expected:
            raise VerifyError(f'the copy of {source} differs from it')
        if target.exists():
            raise FileExistsError(f'{target} appeared during the copy')
        os.rename(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return expected


# -- finding media again --------------------------------------------------

def find_media(items: Iterable[Media], folder: str | Path,
               cancelled: Callable[[], bool] = lambda: False,
               ) -> tuple[int, dict[str, Path]]:
    """Look for media in `folder` (a new disk, a NAS…).

    Returns how many are where the folder would put them as a media
    folder (`folder/rel_path`), and the uuid -> path of the others found
    elsewhere under it, by name and size (and checksum when several
    files have the same name and size).
    """
    folder = Path(folder)
    items = list(items)
    in_place = 0
    wanted: dict[str, list[Media]] = {}
    for item in items:
        if (folder / item.rel_path).is_file():
            in_place += 1
        else:
            key = source_key(Path(item.rel_path).name, item.size)
            wanted.setdefault(key, []).append(item)
            original = source_key(item.original_name, item.size)
            if original != key:
                wanted.setdefault(original, []).append(item)
    found: dict[str, Path] = {}
    if not wanted:
        return in_place, found
    candidates: dict[str, list[Path]] = {}
    for directory, folders, names in os.walk(folder):
        folders[:] = [f for f in folders if not f.startswith('.')]
        for name in names:
            if cancelled():
                raise Cancelled
            path = Path(directory) / name
            try:
                key = source_key(name, path.stat().st_size)
            except OSError:
                continue
            if key in wanted:
                candidates.setdefault(key, []).append(path)
    for key, paths in candidates.items():
        for item in wanted[key]:
            if item.uuid in found:
                continue
            free = [p for p in paths if p not in found.values()]
            if len(free) == 1 or (free and not item.checksum):
                found[item.uuid] = free[0]
                continue
            for path in free:
                if checksum(path, cancelled=cancelled) == item.checksum:
                    found[item.uuid] = path
                    break
    return in_place, found


def day_groups(files: Iterable[SourceFile]) -> dict[str, list[SourceFile]]:
    """Files by the day they were taken, oldest day first."""
    groups: dict[str, list[SourceFile]] = {}
    for item in sorted(files, key=lambda f: f.captured_at):
        groups.setdefault(item.day, []).append(item)
    return groups


_SLUG_RE = re.compile(r'[\s/\\]+')


def project_slug(title: str) -> str:
    """A project title fit for a folder name."""
    return _SLUG_RE.sub(' ', title).strip()


# Kinds of shots, to sort media (key -> label). Keys are stored: never
# rename one.
CATEGORIES = {
    'portrait': N_('Portrait'),
    'reportage': N_('Reportage'),
    'street': N_('Street'),
    'event': N_('Event'),
    'detail': N_('Detail'),
    'landscape': N_('Landscape'),
    'cityscape': N_('Cityscape'),
    'illustration': N_('Illustration'),
    'behind': N_('Behind the Scenes'),
    'interview': N_('Interview'),
    'broll': N_('B-roll'),
    'sequence': N_('Sequence'),
    'standup': N_('Stand-up'),
    'drone': N_('Drone'),
    'recording': N_('Field Recording'),
    'ambience': N_('Ambience'),
    'roomtone': N_('Room Tone'),
    'voiceover': N_('Voice-over'),
    'music': N_('Music'),
    'archive': N_('Archive'),
    'other': N_('Other'),
}
# The categories offered for each kind of media, in this order (the
# reporter's own, set in the Preferences, come before Archive and Other).
KIND_CATEGORIES = {
    PHOTO: ('portrait', 'reportage', 'street', 'event', 'detail',
            'ambience', 'landscape', 'cityscape', 'illustration', 'behind',
            'archive', 'other'),
    VIDEO: ('interview', 'reportage', 'broll', 'sequence', 'standup',
            'event', 'ambience', 'drone', 'illustration', 'archive',
            'other'),
    AUDIO: ('interview', 'recording', 'ambience', 'roomtone', 'voiceover',
            'music', 'archive', 'other'),
}


def custom_categories(db) -> dict[str, list[str]]:
    """The reporter's own categories, by kind of media (this computer's
    setting 'custom_categories')."""
    try:
        data = json.loads(db.get_setting('custom_categories', '{}'))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {kind: [str(n) for n in names if str(n).strip()]
            for kind, names in data.items()
            if kind in KIND_CATEGORIES and isinstance(names, list)}


def categories_for(kinds, custom: dict[str, list[str]] | None = None,
                   ) -> list[str]:
    """The categories that fit media of these kinds (all of them), the
    reporter's own included."""
    keys = []
    for kind in (PHOTO, VIDEO, AUDIO):
        if kind not in set(kinds):
            continue
        builtin = list(KIND_CATEGORIES[kind])
        own = [n for n in (custom or {}).get(kind, [])
               if n not in builtin]
        before = builtin.index('archive')
        for key in builtin[:before] + own + builtin[before:]:
            if key not in keys:
                keys.append(key)
    return keys


def category_label(key: str) -> str:
    label = CATEGORIES.get(key)
    return _(label) if label else key


def duration_text(seconds: float) -> str:
    """'1:05', '1:02:03'."""
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f'{hours}:{minutes:02d}:{seconds:02d}'
    return f'{minutes}:{seconds:02d}'


# -- defaults of this machine -------------------------------------------------

def template_default(db, kind: str) -> str:
    """The template new projects use (Preferences), or the built-in one."""
    return db.get_setting(f'default_template_{kind}') or default_template(
        kind)


def effective_template(db, project, kind: str) -> str:
    """The naming template of a project for a kind of media."""
    return project.template(kind) or template_default(db, kind)


def base_directory(db) -> str:
    """Where new projects get their media folder: the Preferences' Base
    Directory, else Carnet in the computer's Pictures folder."""
    base = db.get_setting('default_media_base')
    if base:
        return base
    from gi.repository import GLib
    pictures = GLib.get_user_special_dir(
        GLib.UserDirectory.DIRECTORY_PICTURES) or str(Path.home())
    return str(Path(pictures) / 'Carnet')


def suggested_media_folder(db, project) -> str:
    """This machine's media folder for a project, or a folder named after
    it in the Base Directory."""
    root = db.media_root(project.uuid) if project.uuid else ''
    if root:
        return root
    base = base_directory(db)
    if base and project.title.strip():
        return str(Path(base) / project_slug(project.title))
    return ''


# Typical files of each kind, to show what a template makes of them.
_EXAMPLES = {PHOTO: ('DSC_0042.NEF', 'NIKON Z 6'),
             VIDEO: ('DSC_0043.MOV', 'NIKON Z 6'),
             AUDIO: ('ZOOM0007.WAV', 'ZOOM H6')}


def example_path(template: str, kind: str, title: str = '',
                 start_date: str | None = None) -> str:
    """What a template makes of a typical file (to check what is typed).

    The example is taken on the second day of the reportage (or today),
    at 09:15. Raises TemplateError if the template cannot be used.
    """
    check_template(template)
    name, camera = _EXAMPLES[kind]
    day = datetime.now().replace(hour=9, minute=15, second=0,
                                 microsecond=0)
    if start_date:
        try:
            day = datetime.fromisoformat(start_date).replace(
                hour=9, minute=15) + timedelta(days=1)
        except ValueError:
            pass
    stem, _dot, extension = name.rpartition('.')
    return render(template.strip(), {
        'captured': day, 'name': stem, 'ext': f'.{extension}',
        'camera': camera,
        'reportage_day': day_number(day.date(), start_date) or 2,
        'project': project_slug(title) or _('Project'), 'counter': 42})


def waveform_peaks(samples, columns: int) -> list[float]:
    """The loudness of each column of a waveform (0 to 1), from 16-bit
    samples. Scaled to the loudest moment, so quiet takes stay visible."""
    count = len(samples)
    if count == 0 or columns <= 0:
        return [0.0] * max(0, columns)
    peaks = []
    for column in range(columns):
        start = column * count // columns
        end = max(start + 1, (column + 1) * count // columns)
        chunk = samples[start:end]
        peaks.append(max(max(chunk), -min(chunk)))
    loudest = max(peaks) or 1
    return [peak / loudest for peak in peaks]
