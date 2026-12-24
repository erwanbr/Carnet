# vault.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Border mode: a project put away in an encrypted vault, and back.

Before a border or a checkpoint, a project (its data, documents, and if
wanted its photos and videos with their XMP files) is written into one
file encrypted with a passphrase, read back entirely to check it, then
removed from this computer. Opening the vault brings it back.

The vault is a tar stream (`manifest.json`, `project.zip`: a Carnet
backup, `media/<path>`), encrypted with AES-256-GCM in chunks of one
megabyte, each authenticated with its number and whether it is the last
(so that no chunk can be removed, swapped or cut off), under a key
derived from the passphrase by scrypt. Nothing readable is written on
the disk while the vault is made, but the backup archive, briefly.
This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import struct
import tarfile
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:             # Carnet still starts; encryption cannot
    AESGCM = None

    class InvalidTag(Exception):
        pass

from .guards import UnsafePath, inside
from .xmp import sidecar_paths

MAGIC = b'CARNETV1'
CHUNK = 1024 * 1024
N, R, P = 2 ** 15, 8, 1
MINIMUM_PASSPHRASE = 10
SUFFIX = '.carnetvault'

# Where a vault's media go: a folder, or a function of their path.
Target = Path | Callable[[str], Path] | None


class VaultError(Exception):
    """Wrong passphrase, damaged or foreign file (the message says)."""


def _key(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=n, r=r, p=p,
                          dklen=32, maxmem=128 * 1024 * 1024)


class _Writer(io.RawIOBase):
    """A file object that encrypts what is written to it (one stream:
    its chunks, under `key`)."""

    def __init__(self, target, key: bytes, prefix: bytes):
        super().__init__()
        self._target = target
        self._prefix = prefix
        self._aes = _aes(key)
        self._buffer = bytearray()
        self._number = 0

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        self._buffer += data
        while len(self._buffer) >= CHUNK:
            self._seal(bytes(self._buffer[:CHUNK]), last=False)
            del self._buffer[:CHUNK]
        return len(data)

    def _seal(self, chunk: bytes, last: bool) -> None:
        header = struct.pack('<IB', self._number, int(last))
        nonce = self._prefix + struct.pack('<I', self._number)
        sealed = self._aes.encrypt(nonce, chunk, header)
        self._target.write(struct.pack('<I', len(sealed)) + sealed)
        self._number += 1

    def finish(self) -> None:
        self._seal(bytes(self._buffer), last=True)
        self._buffer.clear()


class _Reader(io.RawIOBase):
    """A file object that decrypts a stream as it is read; `length` (the
    bytes of the stream) or, without it, the end of the file ends it."""

    def __init__(self, source, key: bytes, prefix: bytes,
                 length: int | None = None):
        super().__init__()
        self._source = source
        self._prefix = prefix
        self._aes = _aes(key)
        self._left = length
        self._buffer = b''
        self._number = 0
        self._ended = False

    def readable(self) -> bool:
        return True

    def _read(self, size: int) -> bytes:
        if self._left is not None:
            size = min(size, self._left)
        data = self._source.read(size)
        if self._left is not None:
            self._left -= len(data)
        return data

    def _next(self) -> None:
        size = self._read(4)
        if len(size) < 4:
            raise VaultError('the vault is cut short')
        (length,) = struct.unpack('<I', size)
        sealed = self._read(length)
        if len(sealed) < length or length > CHUNK + 16:
            raise VaultError('the vault is damaged')
        nonce = self._prefix + struct.pack('<I', self._number)
        for last in (False, True):
            header = struct.pack('<IB', self._number, int(last))
            try:
                self._buffer += self._aes.decrypt(nonce, sealed, header)
            except InvalidTag:
                continue
            self._number += 1
            self._ended = last
            if last and (self._left if self._left is not None
                         else len(self._source.read(1))):
                raise VaultError('the vault is damaged')
            return
        raise VaultError('wrong passphrase, or a damaged vault'
                         if self._number == 0 else 'the vault is damaged')

    def readinto(self, target) -> int:
        while not self._buffer and not self._ended:
            self._next()
        size = min(len(target), len(self._buffer))
        target[:size] = self._buffer[:size]
        self._buffer = self._buffer[size:]
        return size


# -- the two compartments (version 2) ---------------------------------------
#
# MAGIC2, scrypt's N, R, P, then two slots: salt (16), nonce (12), and
# sealed by the key of a passphrase: the stream's key (32), nonce prefix
# (8), offset and length (8 + 8). Then the two streams, in an order drawn
# at random. Without a decoy the second stream holds random data, sealed
# the same way: no one can tell a vault with a decoy from one without.

MAGIC2 = b'CARNETV2'
SLOT = 16 + 12 + 56 + 16
HEADER2 = len(MAGIC2) + 12 + 2 * SLOT


def _slot(passphrase: str, key: bytes, prefix: bytes, offset: int,
          length: int) -> bytes:
    salt, nonce = os.urandom(16), os.urandom(12)
    sealed = _aes(_key(passphrase, salt, N, R, P)).encrypt(
        nonce, key + prefix + struct.pack('<QQ', offset, length), MAGIC2)
    return salt + nonce + sealed


def _stream(raw, passphrase: str):
    """A reader of the stream `passphrase` opens (version 1 or 2)."""
    magic = raw.read(len(MAGIC))
    if magic == MAGIC:                  # one stream, the key from it
        head = raw.read(16 + 12 + 8)
        if len(head) < 36:
            raise VaultError('not a Carnet vault')
        n, r, p = struct.unpack('<III', head[16:28])
        if n > 2 ** 20 or r > 32 or p > 16:
            raise VaultError('not a Carnet vault')
        return _Reader(raw, _key(passphrase, head[:16], n, r, p),
                       head[28:36])
    if magic != MAGIC2:
        raise VaultError('not a Carnet vault')
    head = raw.read(12 + 2 * SLOT)
    if len(head) < 12 + 2 * SLOT:
        raise VaultError('not a Carnet vault')
    n, r, p = struct.unpack('<III', head[:12])
    if n > 2 ** 20 or n < 2 or n & (n - 1) or not 0 < r <= 32 or \
            not 0 < p <= 16:
        raise VaultError('not a Carnet vault')
    for index in range(2):
        slot = head[12 + index * SLOT:12 + (index + 1) * SLOT]
        try:
            opened = _aes(_key(passphrase, slot[:16], n, r, p)).decrypt(
                slot[16:28], slot[28:], MAGIC2)
        except InvalidTag:
            continue
        key, prefix = opened[:32], opened[32:40]
        offset, length = struct.unpack('<QQ', opened[40:56])
        raw.seek(offset)
        return _Reader(raw, key, prefix, length)
    raise VaultError('wrong passphrase, or a damaged vault')


@dataclass
class VaultContent:
    """What goes into a vault."""

    project_uuid: str
    backup: Path                    # a Carnet backup of the project
    media_root: str = ''
    # (path on disk, path in the vault under media/)
    files: list[tuple[Path, str]] = field(default_factory=list)
    kind_roots: dict[str, str] = field(default_factory=dict)  # own ones


def _digest(path: Path) -> str:
    digest = hashlib.blake2b()
    with open(path, 'rb') as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest(content: VaultContent) -> dict:
    return {
        'format': 'carnet-vault', 'version': 2,
        'project': content.project_uuid, 'media_root': content.media_root,
        'kind_roots': content.kind_roots,
        'files': {name: _digest(path) for path, name in content.files},
        # To the nanosecond: the tar keeps them as a float.
        'times': {name: path.stat().st_mtime_ns
                  for path, name in content.files},
        'backup': _digest(content.backup),
    }


def _write_tar(writer: _Writer, content: VaultContent, manifest: dict,
               progress: Callable[[int], None]) -> None:
    with tarfile.open(fileobj=writer, mode='w|') as tar:
        data = json.dumps(manifest).encode()
        info = tarfile.TarInfo('manifest.json')
        info.size = len(data)
        tar.add(content.backup, 'project.zip')
        tar.addfile(info, io.BytesIO(data))
        for path, name in content.files:
            tar.add(path, f'media/{name}')
            progress(path.stat().st_size)
    writer.finish()


def _write_noise(writer: _Writer) -> None:
    """A compartment of random data (no decoy), of a plausible size."""
    left = (1 + secrets.randbelow(8)) * CHUNK + secrets.randbelow(CHUNK)
    while left > 0:
        size = min(left, CHUNK)
        writer.write(os.urandom(size))
        left -= size
    writer.finish()


def write_vault(target: Path, passphrase: str, content: VaultContent,
                progress: Callable[[int], None] = lambda _n: None,
                decoy: tuple[str, VaultContent] | None = None) -> dict:
    """Write and check a vault; returns its manifest.

    `decoy`: another passphrase and what it opens instead (a harmless
    project), to give under pressure. The vault is written as a hidden
    part file, then read back and decrypted entirely, every file
    compared with its original, before it takes its name. Raises
    VaultError or OSError.
    """
    if len(passphrase) < MINIMUM_PASSPHRASE:
        raise VaultError('the passphrase is too short')
    if decoy is not None and (len(decoy[0]) < MINIMUM_PASSPHRASE
                              or decoy[0] == passphrase):
        raise VaultError('the decoy passphrase is too short, or the same')
    manifest = _manifest(content)
    parts = [(passphrase, content, manifest)]
    if decoy is not None:
        parts.append((decoy[0], decoy[1], _manifest(decoy[1])))
    else:
        parts.append((secrets.token_urlsafe(24), None, None))   # noise
    order = [0, 1]
    if secrets.randbelow(2):
        order.reverse()
    partial = target.with_name(f'.{target.name}.part')
    try:
        with open(partial, 'wb') as raw:
            raw.write(bytes(HEADER2))           # the slots, written last
            slots = [b'', b'']
            for index in order:
                words, what, its_manifest = parts[index]
                key, prefix = os.urandom(32), os.urandom(8)
                offset = raw.tell()
                writer = _Writer(raw, key, prefix)
                if what is None:
                    _write_noise(writer)
                else:
                    _write_tar(writer, what, its_manifest,
                               progress if index == 0 else lambda _n: None)
                slots[index] = _slot(words, key, prefix, offset,
                                     raw.tell() - offset)
            if secrets.randbelow(2):
                slots.reverse()
            raw.seek(0)
            raw.write(MAGIC2 + struct.pack('<III', N, R, P) + slots[0]
                      + slots[1])
            raw.flush()
            os.fsync(raw.fileno())
        check_vault(partial, passphrase, manifest, progress)
        if decoy is not None:
            check_vault(partial, decoy[0], parts[1][2])
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return manifest


def compartment(source: Path, passphrase: str) -> tuple[int, int]:
    """Where the stream a passphrase opens is in the file (offset,
    length); the whole file after its header for a version 1 vault."""
    with open(source, 'rb') as raw:
        reader = _stream(raw, passphrase)
        offset = raw.tell()
        length = reader._left if reader._left is not None \
            else source.stat().st_size - offset
    return offset, length


def _members(source: Path, passphrase: str):
    with open(source, 'rb') as raw:
        reader = io.BufferedReader(_stream(raw, passphrase), CHUNK)
        try:
            with tarfile.open(fileobj=reader, mode='r|') as tar:
                for member in tar:
                    yield tar, member
        except tarfile.TarError as error:
            raise VaultError(f'the vault is damaged: {error}') from error


def check_vault(source: Path, passphrase: str, manifest: dict,
                progress: Callable[[int], None] = lambda _n: None) -> None:
    """Decrypt a whole vault and compare its files with the manifest."""
    seen = set()
    for tar, member in _members(source, passphrase):
        if not member.isfile():
            continue
        digest = hashlib.blake2b()
        handle = tar.extractfile(member)
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
        if member.name.startswith('media/'):
            name = member.name[6:]
            if manifest['files'].get(name) != digest.hexdigest():
                raise VaultError(f'{name} differs in the vault')
            progress(member.size)
            seen.add(name)
        elif member.name == 'project.zip' and \
                digest.hexdigest() != manifest['backup']:
            raise VaultError('the project differs in the vault')
    if seen != set(manifest['files']):
        raise VaultError('files are missing in the vault')


def open_vault(source: Path, passphrase: str, backup_target: Path,
               media_target: Callable[[dict], Target],
               progress: Callable[[int], None] = lambda _n: None) -> dict:
    """Decrypt a vault: the project's backup to `backup_target`, its
    media where `media_target(manifest)` says: under a folder, or where
    a function of their relative path puts each (nowhere if None).
    Returns the manifest. Existing files are never overwritten; those
    written have the time they had when put away (what is sent to a
    server is recognised by it: nothing is sent again).
    """
    manifest = None
    place = None
    for tar, member in _members(source, passphrase):
        if not member.isfile():
            continue
        handle = tar.extractfile(member)
        if member.name == 'manifest.json':
            manifest = json.loads(handle.read(1024 * 1024))
            place = placing(media_target(manifest))
        elif member.name == 'project.zip':
            _copy(handle, backup_target)
        elif member.name.startswith('media/') and place is not None:
            try:
                destination = place(member.name[6:])
            except UnsafePath:
                continue                # never out of its folder
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            _copy(handle, destination, _time_of(member, manifest))
            progress(member.size)
    if manifest is None:
        raise VaultError('not a Carnet vault')
    return manifest


def placing(target: Target) -> Callable[[str], Path] | None:
    """Where each file goes, from a folder or a function."""
    if target is None or callable(target):
        return target
    return lambda relative: inside(target, relative)


def _time_of(member: tarfile.TarInfo, manifest: dict) -> int:
    """When a media was last written (ns): as the manifest says, else
    (an earlier vault) as the tar does, some hundred ns off."""
    times = manifest.get('times')
    noted = times.get(member.name[6:]) if isinstance(times, dict) else None
    if isinstance(noted, int) and not isinstance(noted, bool):
        return noted
    return round(member.mtime * 1_000_000_000)


def _copy(handle, destination: Path, time_ns: int | None = None) -> None:
    partial = destination.with_name(f'.{destination.name}.part')
    with open(partial, 'wb') as out:
        while chunk := handle.read(CHUNK):
            out.write(chunk)
    if time_ns is not None:
        try:
            os.utime(partial, ns=(time_ns, time_ns))
        except (OSError, OverflowError):
            pass                    # only sent again
    os.replace(partial, destination)


def media_files(root: Path, relative_paths: Iterable[str],
                ) -> list[tuple[Path, str]]:
    """The media files present under `root`, with their XMP sidecars."""
    found = []
    for relative in relative_paths:
        path = root / relative
        if not path.is_file():
            continue
        found.append((path, relative))
        for sidecar in sidecar_paths(path):
            if sidecar.is_file():
                name = str(Path(relative).parent / sidecar.name)
                if (sidecar, name) not in found:
                    found.append((sidecar, name))
    return found


def project_files(db, project) -> list[tuple[Path, str]]:
    """The project's media files on this computer (and their XMP), with
    their name in the vault: from the folder of each kind, or where a
    media was linked again (moved, renamed) — it comes back under its
    name in the project."""
    items = db.media(project.id)
    roots = db.kind_roots(project.uuid)
    paths = db.media_paths(items)
    found: list[tuple[Path, str]] = []
    for item in items:
        path = db.locate(item, roots, paths)
        if path is None or not path.is_file():
            continue
        relative = item.rel_path
        named = [(path, relative)]
        for sidecar in sidecar_paths(path):
            name = relative + '.xmp' if sidecar.name == path.name + '.xmp' \
                else str(Path(relative).with_suffix('.xmp'))
            if sidecar.is_file():
                named.append((sidecar, name))
        found += [entry for entry in named if entry not in found]
    return found


def temporary_dir(near: Path) -> tempfile.TemporaryDirectory:
    """A private temporary folder next to Carnet's data."""
    near.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=near, prefix='.vault-')


def available() -> bool:
    """Whether encryption works (the `cryptography` module is there)."""
    return AESGCM is not None


def _aes(key: bytes):
    if AESGCM is None:
        raise VaultError('the Python module cryptography is not '
                         'installed (package python3-cryptography)')
    return AESGCM(key)
