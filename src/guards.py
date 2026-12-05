"""Checks on what comes from elsewhere before it can name a file.

Another computer's state, a backup, a vault or a server's manifest is
read as data, never trusted: an identifier becomes a folder name
(`files/personal/<uuid>`, `files/<project>/…`) and a relative path
becomes a file on this disk. A forged "../.." or "/home/…" must never
reach `shutil.rmtree` or an `open(…, 'wb')`.
"""

import re
from pathlib import Path

# Every identifier Carnet writes is 32 hexadecimal digits; the demo
# projects use readable ones. A slash, a dot or a space is never one.
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')

# The keys whose text names a record (a project, a media, a folder…).
ID_KEYS = ('uuid', 'project', 'project_uuid', 'media_uuid', 'parent',
           'folder', 'receipt', 'avatar')


class UnsafePath(ValueError):
    """A path from elsewhere that would leave the folder it belongs in."""


def valid_id(text: object) -> bool:
    """Whether `text` can be an identifier (and so a folder name)."""
    return isinstance(text, str) and _ID.fullmatch(text) is not None


def clean_records(value: object, dropped: list[str] | None = None
                  ) -> object:
    """A copy of JSON data from elsewhere, without the records (dicts)
    whose identifiers are not identifiers; their description is added
    to `dropped`. Nested lists and dicts are cleaned the same way."""
    if isinstance(value, list):
        kept = []
        for item in value:
            if isinstance(item, dict) and not _ids_valid(item):
                if dropped is not None:
                    dropped.append(_describe(item))
                continue
            kept.append(clean_records(item, dropped))
        return kept
    if isinstance(value, dict):
        return {key: clean_records(item, dropped)
                for key, item in value.items()}
    return value


def _ids_valid(record: dict) -> bool:
    for key in ID_KEYS:
        text = record.get(key)
        if isinstance(text, str) and text and not valid_id(text):
            return False
    return True


def _describe(record: dict) -> str:
    for key in ID_KEYS:
        text = record.get(key)
        if isinstance(text, str) and text and not valid_id(text):
            return f'{key} {text[:80]!r}'
    return 'record'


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
