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
    """A file object that encrypts what is written to it."""

    def __init__(self, target, passphrase: str):
        super().__init__()
        self._target = target
        salt = os.urandom(16)
        self._prefix = os.urandom(8)
        self._aes = _aes(_key(passphrase, salt, N, R, P))
        self._buffer = bytearray()
        self._number = 0
        target.write(MAGIC + salt + struct.pack('<III', N, R, P)
                     + self._prefix)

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
    """A file object that decrypts a vault as it is read."""

    def __init__(self, source, passphrase: str):
        super().__init__()
        self._source = source
        head = source.read(len(MAGIC) + 16 + 12 + 8)
        if len(head) < len(MAGIC) + 36 or not head.startswith(MAGIC):
            raise VaultError('not a Carnet vault')
        salt = head[8:24]
        n, r, p = struct.unpack('<III', head[24:36])
        if n > 2 ** 20 or r > 32 or p > 16:
            raise VaultError('not a Carnet vault')
        self._prefix = head[36:44]
        self._aes = _aes(_key(passphrase, salt, n, r, p))
        self._buffer = b''
        self._number = 0
        self._ended = False

    def readable(self) -> bool:
        return True

    def _next(self) -> None:
        size = self._source.read(4)
        if len(size) < 4:
            raise VaultError('the vault is cut short')
        (length,) = struct.unpack('<I', size)
        sealed = self._source.read(length)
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
            if last and self._source.read(1):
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


def write_vault(target: Path, passphrase: str, content: VaultContent,
                progress: Callable[[int], None] = lambda _n: None) -> dict:
    """Write and check a vault; returns its manifest.

    The vault is written as a hidden part file, then read back and
    decrypted entirely, every file compared with its original, before it
    takes its name. Raises VaultError or OSError.
    """
    if len(passphrase) < MINIMUM_PASSPHRASE:
        raise VaultError('the passphrase is too short')
    manifest = {
        'format': 'carnet-vault', 'version': 1,
        'project': content.project_uuid, 'media_root': content.media_root,
        'kind_roots': content.kind_roots,
        'files': {name: _digest(path) for path, name in content.files},
        'backup': _digest(content.backup),
    }
    partial = target.with_name(f'.{target.name}.part')
    try:
        with open(partial, 'wb') as raw:
            writer = _Writer(raw, passphrase)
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
            raw.flush()
            os.fsync(raw.fileno())
        check_vault(partial, passphrase, manifest, progress)
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return manifest


def _members(source: Path, passphrase: str):
    with open(source, 'rb') as raw:
        reader = io.BufferedReader(_Reader(raw, passphrase), CHUNK)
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
    Returns the manifest. Existing files are never overwritten.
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
            relative = member.name[6:]
            if relative.startswith('/') or '..' in relative.split('/'):
                continue
            destination = place(relative)
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            _copy(handle, destination)
            progress(member.size)
    if manifest is None:
        raise VaultError('not a Carnet vault')
    return manifest


def placing(target: Target) -> Callable[[str], Path] | None:
    """Where each file goes, from a folder or a function."""
    if target is None or callable(target):
        return target
    return lambda relative: Path(target) / relative


def _copy(handle, destination: Path) -> None:
    partial = destination.with_name(f'.{destination.name}.part')
    with open(partial, 'wb') as out:
        while chunk := handle.read(CHUNK):
            out.write(chunk)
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
        for sidecar in (path.with_suffix('.xmp'),
                        path.with_name(path.name + '.xmp')):
            if sidecar.is_file():
                name = str(Path(relative).parent / sidecar.name)
                if (sidecar, name) not in found:
                    found.append((sidecar, name))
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
