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
import os
import re
import stat as _stat
import string
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from gettext import gettext as _
from pathlib import Path

from . import exif
from .dates import day_number
from .db import AUDIO, PHOTO, VIDEO, Media
from .guards import inside


def N_(message: str) -> str:  # noqa: N802
    """Mark a string for translation without translating it yet."""
    return message


RAW_EXTENSIONS = frozenset({
    '.nef', '.nrw', '.cr2', '.cr3', '.crw', '.arw', '.srf', '.sr2', '.dng',
    '.raf', '.orf', '.rw2', '.pef', '.srw', '.x3f', '.3fr', '.iiq', '.erf',
    '.kdc', '.mrw', '.mos', '.gpr'})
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


# What a camera writes beside its RAW.
CAMERA_COPIES = frozenset({'.jpg', '.jpeg', '.heic', '.heif', '.hif'})


def pairs(media: Iterable[Media]) -> dict[str, str]:
    """The photos taken in RAW+JPEG, of the media of a project: uuid of
    the JPEG (or HEIF) -> that of its RAW. The two have the same name on
    the card, the same time and the same camera; with two RAWs that fit,
    nothing is said."""
    groups: dict[tuple[str, str], tuple[list, list]] = {}
    for item in media:
        if item.kind != PHOTO or not item.captured_at:
            continue
        stem, extension = os.path.splitext(os.path.basename(
            item.original_name or item.rel_path).lower())
        raws, copies = groups.setdefault((stem, item.captured_at[:19]),
                                         ([], []))
        if extension in RAW_EXTENSIONS:
            raws.append(item)
        elif extension in CAMERA_COPIES:
            copies.append(item)
    found = {}
    for raws, copies in groups.values():
        if len(raws) != 1:
            continue
        camera = raws[0].camera.strip().lower()
        for item in copies:
            other = item.camera.strip().lower()
            if not camera or not other or camera == other:
                found[item.uuid] = raws[0].uuid
    return found


def one_each(media: Iterable[Media]) -> list[Media]:
    """The media, a photo taken in RAW+JPEG once (its RAW)."""
    media = list(media)
    hidden = pairs(media)
    return [item for item in media if item.uuid not in hidden]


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
    # Only listed (see `phones.scan`): read when it is imported.
    unread: bool = False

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


def _off_quarter(seconds: float) -> float:
    """How far from a whole number of quarters of an hour."""
    return abs(seconds - 900 * round(seconds / 900))


def recording_time(tag: str, file_time: datetime, duration: float) -> str:
    """When a video or sound started, by the clock of the camera (ISO).

    Photos are dated by the camera's own clock (EXIF), so videos must be
    too. Their container date (QuickTime/MP4) is precise but usually UTC,
    and some cameras write their local time there instead. The file's
    date on the card, written by the camera's clock when the take ended,
    tells which: the gap between the two, rounded to a quarter of an hour,
    is the camera's time zone. Some action cameras date the file from the
    start of the take instead: used when it is the one that fits. When the card's date is unusable (more than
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
    since_start = (file_time - utc).total_seconds()
    gap = since_start - duration
    if _off_quarter(gap) > 30 and _off_quarter(since_start) <= 5:
        gap = since_start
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
            if kind_of(name) is None or name.startswith('.'):
                continue
            source = source_file(Path(directory) / name, read_info)
            if source is not None:
                found.append(source)
    found.sort(key=lambda f: (f.captured_at, str(f.path)))
    return found


def is_plain_file(path: Path) -> bool:
    """Whether `path` is a file of its own: not a link (that could lead
    anywhere on the computer), a pipe or a device (that never end)."""
    try:
        return _stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def source_file(path: Path,
                read_info: Callable[[Path], dict] | None = None,
                ) -> SourceFile | None:
    """One media file, dated as `scan` does (None if unreadable, or if
    it is no plain file, see `is_plain_file`)."""
    kind = kind_of(path.name)
    if kind is None or not is_plain_file(path):
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    file_time = datetime.fromtimestamp(stat.st_mtime)
    if kind == PHOTO:
        meta = exif.read_metadata(path)
    else:
        meta = wav_info(path) if path.name.lower().endswith(
            ('.wav', '.bwf')) else {'captured_at': '', 'camera': ''}
        if read_info is not None:
            info = read_info(path)
            for key in ('duration', 'width', 'height'):
                meta[key] = info.get(key, 0)
            if not meta['captured_at'] and info.get('recorded'):
                meta['captured_at'] = recording_time(
                    info['recorded'], file_time, info.get('duration', 0))
    captured = meta.get('captured_at') or file_time.isoformat(
        timespec='seconds')
    return SourceFile(path, kind, stat.st_size, captured, meta)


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


def free_name(relative: str, taken: Iterable[str]) -> str:
    """`relative`, or 'name_2.ext'… if a media has that name."""
    path, number, found = Path(relative), 2, relative
    while found in taken:
        found = path.with_name(f'{path.stem}_{number}{path.suffix}') \
            .as_posix()
        number += 1
    return found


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
    # Never through a link, nor from a pipe or a device, even one put in
    # its place since it was found.
    handle = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not _stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise OSError(f'{source} is not a plain file')
    os.set_blocking(handle, True)
    try:
        with open(handle, 'rb') as reader, open(partial, 'wb') as writer:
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

def in_folder(item: Media, folder: Path, same_size: bool = False) -> bool:
    """Whether a media is where `folder` would put it as a media folder;
    with `same_size`, another file of that name is not taken for it."""
    try:
        path = folder / item.rel_path
        return path.is_file() and (not same_size
                                   or path.stat().st_size == item.size)
    except OSError:
        return False


def find_media(items: Iterable[Media], folder: str | Path,
               cancelled: Callable[[], bool] = lambda: False,
               same_size: bool = False) -> tuple[int, dict[str, Path]]:
    """Look for media in `folder` (a new disk, a NAS…).

    Returns how many are where the folder would put them as a media
    folder (`folder/rel_path`), and the uuid -> path of the others found
    elsewhere under it, by name and size (and checksum when several
    files, or several media, have the same name and size). `same_size`:
    see `in_folder`.
    """
    folder = Path(folder)
    items = list(items)
    in_place = 0
    wanted: dict[str, list[Media]] = {}
    for item in items:
        if in_folder(item, folder, same_size):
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
            if free and (not item.checksum
                         or len(free) == len(wanted[key]) == 1):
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
    'behind': N_('Behind the scenes'),
    'interview': N_('Interview'),
    'broll': N_('B-roll'),
    'sequence': N_('Sequence'),
    'standup': N_('Stand-up'),
    'drone': N_('Drone'),
    'recording': N_('Field recording'),
    'ambience': N_('Ambience'),
    'roomtone': N_('Room tone'),
    'voiceover': N_('Voice-over'),
    'music': N_('Music'),
    'archive': N_('Archive'),
    'other': N_('Other'),
}
# The categories offered for each kind of media, in this order.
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


def categories_for(kinds) -> list[str]:
    """The categories that fit media of these kinds (all of them)."""
    keys = []
    for kind in (PHOTO, VIDEO, AUDIO):
        if kind in set(kinds):
            keys += [k for k in KIND_CATEGORIES[kind] if k not in keys]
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
    """The naming template for a kind of media: the one of Preferences ›
    General (a project's own, of earlier versions, is no longer used:
    one setting, in one place)."""
    return template_default(db, kind)


def author_name(db) -> str:
    """Who signs the photos: the Preferences' Author, and only it (left
    empty, nothing is taken from elsewhere: no author is written)."""
    return db.get_setting('author_name').strip()


def first_author(db, session_name: str | None = None) -> str:
    """The Author, filled the first time the Preferences open with the
    name of the session (never before: the person may then change it or
    empty it, and that stays, the session name is not taken again)."""
    if db.get_setting('author_name', None) is None:
        if session_name is None:
            from gi.repository import GLib
            session_name = GLib.get_real_name()
        name = session_name.strip()
        db.set_setting('author_name', '' if name == 'Unknown' else name)
    return author_name(db)


def base_directory(db) -> str:
    """Where projects have their media folder: the Preferences' Base
    Directory, else Carnet in the computer's Pictures folder."""
    base = db.get_setting('default_media_base')
    if base:
        return base
    from gi.repository import GLib
    pictures = GLib.get_user_special_dir(
        GLib.UserDirectory.DIRECTORY_PICTURES) or str(Path.home())
    return str(Path(pictures) / 'Carnet')


def default_kind_root(db, kind: str) -> str:
    """The folder of this computer where a kind of media goes ('': in the project's media folder), Preferences › General."""
    return db.get_setting(f'default_folder_{kind}')


def follow_preferences(db, project) -> bool:
    """Every project stores its media where Preferences › General say,
    always: the folders noted for it are made those (before an import,
    and whenever its media are looked at). The media it already has stay
    where they are, which is noted for each. Whether anything changed."""
    from .disks import offline
    root = project_folder(db, project)
    kinds = {kind: folder for kind, folder
             in default_kind_roots(db).items() if folder}
    if db.media_root(project.uuid) == root and \
            db.own_kind_roots(project.uuid) == kinds:
        return False
    former = db.kind_roots(project.uuid)
    away = {folder: offline(db, folder)
            for folder in set(former.values()) if folder}
    media = db.media(project.id) if project.id is not None else []
    known = db.media_paths(media)
    stay = {}
    for item in media:
        path = db.locate(item, former) if item.uuid not in known else None
        if path is not None and (path.is_file() or away[former[item.kind]]):
            stay[item.uuid] = str(path)
    db.set_media_paths(stay)
    db.set_media_root(project.uuid, root)
    for kind in (PHOTO, VIDEO, AUDIO):
        db.set_kind_root(project.uuid, kind, kinds.get(kind, ''))
    return True


def default_kind_roots(db) -> dict[str, str]:
    """`default_kind_root` of every kind."""
    return {kind: default_kind_root(db, kind)
            for kind in (PHOTO, VIDEO, AUDIO)}


def restore_roots(defaults: dict[str, str], folder: Path,
                  own: dict[str, str] | None = None) -> dict[str, Path]:
    """Where a project's media come back on this computer, by kind: the
    project's own folder for the kind when it was put away (`own`) if it
    is still here, else the folder of Preferences › General
    (`defaults`), else `folder`."""
    roots = {}
    for kind in (PHOTO, VIDEO, AUDIO):
        mine = (own or {}).get(kind, '')
        if mine and Path(mine).is_dir():
            roots[kind] = Path(mine)
        else:
            roots[kind] = Path(defaults.get(kind) or folder)
    return roots


def set_restored_roots(db, project_uuid: str, folder: Path,
                       roots: dict[str, Path]) -> None:
    """Remember where a restored project's media came back, each of them
    too: the project then follows the Preferences for the next ones."""
    db.set_media_root(project_uuid, str(folder))
    for kind in (PHOTO, VIDEO, AUDIO):
        root = roots.get(kind, folder)
        db.set_kind_root(project_uuid, kind,
                         '' if root == folder else str(root))
    project = db.find_project_by_uuid(project_uuid)
    back = {item.uuid: Path(roots.get(item.kind, folder)) / item.rel_path
            for item in (db.media(project.id) if project else [])}
    db.set_media_paths({uuid: str(path) for uuid, path in back.items()
                        if path.is_file()})


def restored_folder(db, title: str, folder: Path,
                    roots: dict[str, Path]) -> Path:
    """The folder noted as a restored project's: `folder` if a kind of
    media comes back into it; else (every kind into its folder of the
    Preferences) the one a project of that title gets when made here,
    as `<Base directory>/<title>`: never a folder that stays empty."""
    if any(Path(root) == Path(folder) for root in roots.values()):
        return Path(folder)
    base = base_directory(db)
    if base and title.strip():
        return Path(base) / project_slug(title)
    return Path(folder)


class Placement:
    """Where each restored file goes (`relative` to a project's media
    folder): into the folder of its kind. An XMP goes with its media."""

    def __init__(self, roots: dict[str, Path], relatives: Iterable[str]):
        self.roots = roots
        self.stems: dict[tuple[str, str], str] = {}
        for relative in relatives:
            kind = kind_of(relative)
            if kind is not None:
                path = Path(relative)
                self.stems.setdefault((str(path.parent), path.stem), kind)

    def kind(self, relative: str) -> str:
        """The kind of media a restored file belongs to."""
        kind = kind_of(relative)
        if kind is None and relative.lower().endswith('.xmp'):
            media = Path(relative[:-4])     # x.NEF.xmp, else x.xmp
            kind = kind_of(media.name) or self.stems.get(
                (str(media.parent), media.name))
        return kind or PHOTO

    def __call__(self, relative: str) -> Path:
        """Raises UnsafePath for a path that would leave its folder."""
        return inside(self.roots[self.kind(relative)], relative)


def developed_folder(db, project_uuid: str) -> str:
    """Where this computer finds the developed photos of a project: its
    own folder if one was chosen, else the one of every project
    (Preferences › General); '' if none."""
    return (db.get_setting(f'developed_folder:{project_uuid}')
            or db.get_setting('developed_folder'))


def project_folder(db, project) -> str:
    """The media folder of a project: <Base Directory>/<title>, as the
    Preferences say, whatever it was before."""
    from .cloud import MARKER
    folder = Path(base_directory(db)) / (project_slug(project.title)
                                         or _('Project'))
    if (folder / MARKER).exists():      # media sent by an earlier version
        folder = folder.with_name(folder.name + ' (2)')
    return str(folder)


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


# -- caption shortcuts ------------------------------------------------------

CODE = re.compile(r'=([\w\-]+)=')


def caption_codes(db) -> dict[str, str]:
    """The shortcuts of this computer: 'pm' -> 'Prime Minister'
    (Preferences › Metadata), typed =pm= in a caption."""
    import json
    try:
        data = json.loads(db.get_setting('caption_codes', '{}'))
    except ValueError:
        return {}
    return {str(k).casefold(): str(v) for k, v in data.items()} \
        if isinstance(data, dict) else {}


def set_caption_codes(db, codes: dict[str, str]) -> None:
    import json
    db.set_setting('caption_codes', json.dumps(
        {k.casefold(): v for k, v in codes.items() if k and v},
        ensure_ascii=False, sort_keys=True))


def expand_codes(text: str, codes: dict[str, str]) -> str:
    """=pm= becomes 'Prime Minister'; an unknown code stays as typed."""
    if '=' not in text or not codes:
        return text
    return CODE.sub(lambda m: codes.get(m.group(1).casefold(), m.group(0)),
                    text)
