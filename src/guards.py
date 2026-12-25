"""Checks on what comes from elsewhere before it can name a file.

Another computer's state, a backup, a vault or a server's manifest is
read as data, never trusted: an identifier becomes a folder name
(`files/personal/<uuid>`, `files/<project>/…`) and a relative path
becomes a file on this disk. A forged "../.." or "/home/…" must never
reach `shutil.rmtree` or an `open(…, 'wb')`.
"""

import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Every identifier Carnet writes is 32 hexadecimal digits; the demo
# projects use readable ones. A slash, a dot or a space is never one.
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')

# The keys whose text names a record (a project, a media, a folder…).
ID_KEYS = ('uuid', 'project', 'project_uuid', 'media_uuid', 'parent',
           'folder', 'receipt', 'avatar')
# The times that decide which version wins, or that a record is gone.
STAMP_KEYS = ('updated_at', 'deleted_at', 'meta_updated_at')
# A time as Carnet writes them: UTC, to the millisecond.
_STAMP = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z')
CLOCK_TOLERANCE = timedelta(days=1)


class UnsafePath(ValueError):
    """A path from elsewhere that would leave the folder it belongs in."""


def valid_id(text: object) -> bool:
    """Whether `text` can be an identifier (and so a folder name)."""
    return isinstance(text, str) and _ID.fullmatch(text) is not None


def valid_stamp(stamp: object) -> bool:
    """Whether `stamp` is a time as Carnet writes them, and not more
    than a day ahead (a clock gone mad would win every merge)."""
    if not isinstance(stamp, str) or _STAMP.fullmatch(stamp) is None:
        return False
    ahead = datetime.now(timezone.utc) + CLOCK_TOLERANCE
    return stamp <= ahead.isoformat(timespec='milliseconds').replace(
        '+00:00', 'Z')


def clean_records(value: object, dropped: list[str] | None = None,
                  stamps: bool = False) -> object:
    """A copy of JSON data from elsewhere, without the records (dicts)
    whose identifiers are not identifiers, or (`stamps`) whose times
    are not times; their description is added to `dropped`. Nested
    lists and dicts are cleaned the same way."""
    if isinstance(value, list):
        kept = []
        for item in value:
            if isinstance(item, dict):
                fault = _fault(item, stamps)
                if fault:
                    if dropped is not None:
                        dropped.append(fault)
                    continue
            kept.append(clean_records(item, dropped, stamps))
        return kept
    if isinstance(value, dict):
        return {key: clean_records(item, dropped, stamps)
                for key, item in value.items()}
    return value


def _fault(record: dict, stamps: bool) -> str:
    """What is wrong with a record ('' if nothing)."""
    for key in ID_KEYS:
        text = record.get(key)
        if isinstance(text, str) and text and not valid_id(text):
            return f'{key} {text[:80]!r}'
    if stamps:
        for key in STAMP_KEYS:
            if key in record and record[key] not in ('', None) and \
                    not valid_stamp(record[key]):
                return f'{key} {str(record[key])[:80]!r}'
    return ''


def inside(root: Path | str, relative: str) -> Path:
    """`root / relative`, for a relative path read from elsewhere;
    raises UnsafePath unless the result stays under `root` (no
    absolute path, no '..', no empty part, no backslash or NUL), even
    once its links are followed."""
    if not isinstance(relative, str) or not relative or \
            '\x00' in relative or '\\' in relative or \
            relative.startswith('/'):
        raise UnsafePath(repr(relative)[:200])
    parts = relative.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise UnsafePath(repr(relative)[:200])
    return within(root, Path(root).joinpath(*parts))


def within(root: Path | str, path: Path | str) -> Path:
    """`path` itself, once sure it is `root` or under it (links
    followed); raises UnsafePath otherwise."""
    base = Path(root).resolve()
    target = Path(path)
    resolved = target.resolve()
    if resolved != base and not resolved.is_relative_to(base):
        raise UnsafePath(str(path)[:200])
    return target


# Where media may come back from a vault or a server: the person's own
# folders and external disks, never a hidden folder (~/.config…) nor
# the system's.
RESTORE_PLACES = ('/media', '/run/media', '/mnt')


def restorable_folder(path: Path | str,
                      trusted: Iterable[Path | str] = ()) -> bool:
    """Whether a folder named by a vault (read from elsewhere, perhaps
    forged) may receive its media: absolute, under the home folder, an
    external disk or a folder this computer already uses for media
    (`trusted`), with no hidden part."""
    if not isinstance(path, (str, Path)) or not str(path) or \
            '\x00' in str(path):
        return False
    path = Path(path)
    if not path.is_absolute():
        return False
    resolved = path.resolve()
    for base in (Path.home(), *map(Path, RESTORE_PLACES),
                 *(Path(t) for t in trusted if t)):
        base = base.resolve()
        if resolved != base and resolved.is_relative_to(base):
            parts = resolved.relative_to(base).parts
            return not any(part.startswith('.') for part in parts)
    return False
