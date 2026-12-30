# cloud.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Copies of the projects on a remote server, while the reportage goes on.

A laptop and its disk travel with the reporter, and can be lost, stolen
or seized. Carnet sends each project to a server of the reporter's
(SFTP, FTP, WebDAV such as Nextcloud, Windows/Samba shares, OneDrive
through GNOME's online accounts…): its data first, then the interviews,
the chosen photos, the other photos, the videos.

Servers are reached through GIO (GVfs), which keeps their passwords in
GNOME's keyring. Unless told otherwise, everything is encrypted before
it leaves the computer (AES-256-GCM in authenticated chunks, a key
derived once from a passphrase by scrypt) and the files' names are
replaced by keyed digests: the server learns nothing but sizes.

On the server, under the chosen folder:

    Carnet/key.json             salt and check of the passphrase
    Carnet/<project uuid>/manifest      what was sent (encrypted JSON)
    Carnet/<project uuid>/data/<name>   the project's backup, media, XMP

Without encryption the server is a mirror, readable by people and by
another Carnet: Carnet/<project uuid>/project.zip and media/<the media's
own folders and names>. Another computer told where that folder is
(a NAS, or the very computer receiving it) finds the media there. Over
SSH, that folder is found alone: the Carnet of the computer reached
tells it (`find_told`), else it is the home folder of the account.
That Carnet keeps it hidden at the top of its folder of media
(`MIRROR`: the projects right in it, no Carnet/), and its
synchronisation beside its database; it alone ever makes them
(`require_mirror`: a disk unplugged is never made again from here).
A Carnet that has the mirror among its folders places the media it
receives as it places its own (its folders, its names) and writes down
where (`PLACED`): the computer sending checks them there, and never
makes a folder of theirs either (a disk of theirs unplugged:
unavailable, not lost).

The manifest is read before sending, so that two computers sending to
the same server share it. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:             # Carnet still starts; encryption cannot
    AESGCM = None

    class InvalidTag(Exception):
        pass
from gettext import gettext as _

from gi.repository import Gio, GLib

from .guards import UnsafePath, inside

ROOT = 'Carnet'
# The mirror a Carnet keeps for the computers that reach it over SSH:
# hidden at the top of its folder of media, the projects right in it
# (no Carnet/ inside). Its synchronisation is elsewhere (`Destination.sync`).
MIRROR = '.carnet-mirror'
MAGIC = b'CARNETC1'
CHUNK = 1024 * 1024
MOUNT_TIMEOUT = 60              # seconds
PROBE_TIMEOUT = 20              # seconds, for a mounted server to answer
UNMOUNT_TIMEOUT = 10            # seconds, to let go of one that does not
MANIFEST_GRACE = 5              # seconds, after Stop
SSH_TIMEOUT = 10                # seconds, to reach a server over SSH
N, R, P = 2 ** 15, 8, 1
MINIMUM_PASSPHRASE = 10
CHECK = b'carnet-cloud-check'
# Order of sending: what matters most, and weighs least, first.
PRIORITY = {'project': 0, 'audio': 1, 'chosen': 2, 'sidecar': 3,
            'photo': 4, 'video': 5}


class CloudError(Exception):
    """The server cannot be reached, refuses, or the passphrase is wrong
    (the message says)."""


class ManifestDamaged(CloudError):
    """A project's manifest on its server cannot be read."""


class Cancelled(CloudError):
    """Stopped by the user."""


class ConnectionLost(CloudError):
    """The server does not answer (the computer slept, the network
    went): nothing is known of what it holds, to be tried again."""


class NeedsLogin(CloudError):
    """The server asks for a password GNOME's keyring does not have."""


# -- destinations ---------------------------------------------------------

@dataclass
class Destination:
    """A server folder (a GIO URI) where projects are sent."""

    id: str
    name: str
    uri: str
    encrypt: bool = True
    # The folder (an absolute path on that server) holding sync/, when
    # the Carnet there told one apart from its mirror ('': in `root`).
    sync: str = ''

    @property
    def hidden(self) -> bool:
        """Whether this is the hidden mirror of a Carnet (`MIRROR`): it
        holds the projects itself, and only that Carnet ever creates it."""
        return self.uri.rstrip('/').rsplit('/', 1)[-1] == MIRROR

    @property
    def root(self) -> Gio.File:
        if self.hidden:
            return Gio.File.new_for_uri(self.uri.rstrip('/'))
        return Gio.File.new_for_uri(self.uri.rstrip('/') + '/' + ROOT)


def short_address(uri: str) -> str:
    """The server of an address (the folder, if it is on this
    computer): what is enough to tell it from another."""
    parts = urlsplit(uri)
    if parts.scheme == 'file':
        return unquote(parts.path)
    return parts.netloc.rpartition('@')[2] or uri


def mirror_root(top: Path) -> Path:
    """Where the projects are in a mirror that is a folder of this
    computer: in it if it is a Carnet's hidden one, else in Carnet/."""
    return top if top.name == MIRROR else top / ROOT


def sync_root(destination: Destination) -> Gio.File:
    """The folder holding sync/ on a server."""
    if destination.sync:
        return _at_path(Gio.File.new_for_uri(destination.uri),
                        destination.sync)
    return destination.root


def require_mirror(destination: Destination, cancellable=None,
                   sync: bool = False) -> None:
    """A Carnet's hidden mirror (or, with `sync`, the folder of its
    synchronisation: not on the disk of the media) is never created from
    here: absent, its disk is unplugged or that Carnet has not run yet.
    Then nothing is written, nothing concluded. Raises CloudError, or
    ConnectionLost when that computer does not answer (nothing says then
    that the folder is missing). Other servers create their folder as
    ever."""
    folders = []
    if sync and destination.sync:
        folders.append(sync_root(destination))
    elif destination.hidden:
        folders.append(destination.root)
    for folder in folders:
        if not _is_folder(folder, cancellable):
            raise CloudError(_(
                'The folder of the mirror is missing on that computer '
                '(its disk unplugged?): nothing is sent there until it '
                'is back.'))


def make_uri(scheme: str, host: str, port: int = 0, user: str = '',
             folder: str = '') -> str:
    """'sftp://me@example.org:2222/home/me/backups'."""
    who = f'{quote(user, safe="")}@' if user else ''
    where = host.strip()
    if ':' in where and not where.startswith('['):
        where = f'[{where}]'            # IPv6
    if port:
        where += f':{port}'
    path = '/'.join(quote(part) for part in folder.strip('/').split('/')
                    if part)
    return f'{scheme}://{who}{where}/{path}'


# -- the mirror's folder, found on the other computer -------------------

# A Carnet tells the computers that reach it over SSH where its mirror is
# (the folder that holds Carnet/<project>/media): a small file beside
# its database, which `find_mirror` reads there. Nobody has to type the
# folder of another computer of theirs. That folder is Carnet's own,
# hidden (`mirror` beside the database): the media it receives are then
# placed in that computer's own folders (`PLACED`).
WHEREABOUTS = 'mirror.json'
APP_ID = 'io.github.erwanbr.Carnet'
# Where that file is under a home folder: installed, or in Flatpak.
WHEREABOUTS_PLACES = ('.local/share/carnet',
                      f'.var/app/{APP_ID}/data/carnet')


def write_whereabouts(folder: Path, mirror: str, sync: str = '') -> None:
    """Tell, in `folder` (that of the database), where the mirror is
    on this computer, and where its synchronisation is when elsewhere.
    Never fails: it is only a help to the others."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / WHEREABOUTS
        told = {'mirror': mirror}
        if sync:
            told['sync'] = sync
        data = json.dumps(told, ensure_ascii=False).encode('utf-8')
        if target.exists() and target.read_bytes() == data:
            return
        temporary = folder / (WHEREABOUTS + '.part')
        temporary.write_bytes(data)
        os.replace(temporary, target)
    except OSError:
        pass


def _usable_folder(value) -> str:
    """An absolute folder, without '..', as a string ('' if not)."""
    if not isinstance(value, str) or not value.startswith('/') or \
            '\x00' in value:
        return ''
    parts = [part for part in value.split('/') if part]
    if any(part in ('.', '..') for part in parts):
        return ''
    return '/' + '/'.join(parts)


def read_whereabouts(home: Gio.File, cancellable=None) -> str:
    """The mirror's folder another Carnet tells under its `home` folder
    ('' if none is told there)."""
    return read_told(home, cancellable)[0]


def read_told(home: Gio.File, cancellable=None) -> tuple[str, str]:
    """(the mirror's folder, that of its synchronisation if apart) that
    another Carnet tells under its `home` folder (('', '') if none)."""
    for place in WHEREABOUTS_PLACES:
        file = home.resolve_relative_path(f'{place}/{WHEREABOUTS}')
        try:
            data = _read_all(file, cancellable)
        except Cancelled:
            raise
        except CloudError:
            continue                # unreadable: as if it were not there
        if data is None:
            continue
        try:
            told = json.loads(data.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(told, dict):
            continue
        folder = _usable_folder(told.get('mirror'))
        if folder:
            return folder, _usable_folder(told.get('sync'))
    return '', ''


def remote_path(file: Gio.File) -> str:
    """'/home/me' of 'sftp://me@host/home/me' (the path on the server,
    not that of GVfs on this computer)."""
    from urllib.parse import unquote, urlsplit
    if file.get_uri_scheme() == 'file':
        return file.get_path() or ''
    return unquote(urlsplit(file.get_uri()).path) or '/'


def remote_home(server: Gio.File, cancellable=None) -> Gio.File | None:
    """The home folder of the account on a mounted server (where GVfs
    opens it), or None if the server does not say."""
    try:
        mount = server.find_enclosing_mount(cancellable)
    except GLib.Error:
        return None
    home = mount.get_default_location()
    if home is None or remote_path(home) in ('', '/'):
        return None
    return home


def find_mirror(server: Gio.File, cancellable=None) -> tuple[str, bool]:
    """Where to put a mirror on another computer, reached (and mounted)
    at `server`: (its folder there, whether Carnet runs there and told
    it). The folder of the mirror that Carnet tells; else, a NAS or a
    computer without Carnet, the home folder of the account; ('', False)
    if even that is unknown: then the person says where."""
    folder, told, _sync = find_told(server, cancellable)
    return folder, told


def find_told(server: Gio.File, cancellable=None) -> tuple[str, bool, str]:
    """`find_mirror`, and the folder of the synchronisation the Carnet
    there tells apart from its mirror ('' if none)."""
    home = remote_home(server, cancellable)
    if home is None:
        return '', False, ''
    folder, sync = read_told(home, cancellable)
    if folder:
        return folder, True, sync
    return remote_path(home), False, ''


def follow_mirror(destination: Destination, cancellable=None) -> bool:
    """A mirror over SSH on a computer whose Carnet told its folder
    (`find_told`): when that Carnet moved it, or its synchronisation,
    follow (set in `destination`). Whether anything moved. Blocking."""
    from urllib.parse import urlsplit
    if destination.encrypt or \
            not destination.uri.startswith(('sftp:', 'file:')):
        return False
    server = Gio.File.new_for_uri(destination.uri)
    mount(server, cancellable)
    folder, told, sync = find_told(server, cancellable)
    if not told:
        return False
    moved = False
    if folder != _usable_folder(remote_path(server)):
        parts = urlsplit(destination.uri)
        destination.uri = f'{parts.scheme}://{parts.netloc}/' + '/'.join(
            quote(part) for part in folder.strip('/').split('/') if part)
        moved = True
    if sync != destination.sync:
        destination.sync = sync
        moved = True
    return moved


def with_folder(uri: str, folder: str) -> str:
    """'sftp://me@host/home/me' of 'sftp://me@host/' and '/home/me'."""
    path = '/'.join(quote(part) for part in folder.strip('/').split('/')
                    if part)
    return uri.rstrip('/') + '/' + path


def load_destinations(db) -> list[Destination]:
    try:
        data = json.loads(db.get_setting('cloud_destinations', '[]'))
    except ValueError:
        return []
    found = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get('id') and item.get('uri'):
            found.append(Destination(str(item['id']), str(item.get('name')
                                                          or item['uri']),
                                     str(item['uri']),
                                     bool(item.get('encrypt', True)),
                                     _usable_folder(item.get('sync'))))
    return found


def save_destinations(db, destinations: list[Destination]) -> None:
    db.set_setting('cloud_destinations', json.dumps(
        [asdict(d) for d in destinations], ensure_ascii=False))


# -- encryption -----------------------------------------------------------

class Keys:
    """The key of an encrypted destination, and the one of its names."""

    def __init__(self, key: bytes):
        self.aes = _aes(key)
        self.names = hashlib.blake2b(key, digest_size=32,
                                     person=b'carnet-names').digest()

    @classmethod
    def derive(cls, passphrase: str, salt: bytes, n: int = N, r: int = R,
               p: int = P) -> Keys:
        return cls(hashlib.scrypt(passphrase.encode(), salt=salt, n=n, r=r,
                                  p=p, dklen=32,
                                  maxmem=128 * 1024 * 1024))

    def name(self, relative: str) -> str:
        """The name a file gets on the server."""
        return hashlib.blake2b(relative.encode(), key=self.names,
                               digest_size=20).hexdigest()

    def seal(self, data: bytes) -> bytes:
        out = bytearray()
        sealer = Sealer(self, out.extend)
        sealer.write(data)
        sealer.finish()
        return bytes(out)

    def open(self, data: bytes) -> bytes:
        opener = Opener(self)
        return opener.feed(data, last=True)


class Sealer:
    """Encrypts a stream into authenticated chunks (as the border vault
    does): MAGIC, an 8 byte prefix, then (length, sealed chunk)…"""

    def __init__(self, keys: Keys, write: Callable[[bytes], None]):
        self.keys = keys
        self._write = write
        self._prefix = os.urandom(8)
        self._buffer = bytearray()
        self._number = 0
        write(MAGIC + self._prefix)

    def write(self, data: bytes) -> None:
        self._buffer += data
        while len(self._buffer) > CHUNK:
            self._seal(bytes(self._buffer[:CHUNK]), last=False)
            del self._buffer[:CHUNK]

    def _seal(self, chunk: bytes, last: bool) -> None:
        header = struct.pack('<IB', self._number, int(last))
        nonce = self._prefix + struct.pack('<I', self._number)
        sealed = self.keys.aes.encrypt(nonce, chunk, header)
        self._write(struct.pack('<I', len(sealed)) + sealed)
        self._number += 1

    def finish(self) -> None:
        self._seal(bytes(self._buffer), last=True)
        self._buffer.clear()


def sealed_size(size: int) -> int:
    """The size of a file once sealed."""
    chunks = max(1, -(-size // CHUNK))
    return len(MAGIC) + 8 + size + chunks * (4 + 16)


class Opener:
    """Decrypts what a Sealer wrote, fed in pieces."""

    def __init__(self, keys: Keys):
        self.keys = keys
        self._pending = bytearray()
        self._prefix: bytes | None = None
        self._number = 0
        self.ended = False

    def feed(self, data: bytes, last: bool = False) -> bytes:
        self._pending += data
        out = bytearray()
        if self._prefix is None:
            if len(self._pending) < len(MAGIC) + 8:
                if last:            # empty, or not even its header
                    raise CloudError('the file is cut short')
                return b''
            if not self._pending.startswith(MAGIC):
                raise CloudError('not a file sent by Carnet')
            self._prefix = bytes(self._pending[len(MAGIC):len(MAGIC) + 8])
            del self._pending[:len(MAGIC) + 8]
        while len(self._pending) >= 4 and not self.ended:
            (length,) = struct.unpack('<I', self._pending[:4])
            if length > CHUNK + 16:
                raise CloudError('the file is damaged')
            if len(self._pending) < 4 + length:
                break
            sealed = bytes(self._pending[4:4 + length])
            del self._pending[:4 + length]
            nonce = self._prefix + struct.pack('<I', self._number)
            for final in (False, True):
                header = struct.pack('<IB', self._number, int(final))
                try:
                    out += self.keys.aes.decrypt(nonce, sealed, header)
                except InvalidTag:
                    continue
                self._number += 1
                self.ended = final
                break
            else:
                raise CloudError('wrong passphrase, or a damaged file')
        if last and (not self.ended or self._pending):
            raise CloudError('the file is cut short')
        return bytes(out)


# -- GIO, from a worker thread -------------------------------------------

# What GIO says when the server is no longer reached, as opposed to what
# the server itself answers (not found, refused…).
_LOST = ('NOT_MOUNTED', 'CLOSED', 'TIMED_OUT', 'HOST_UNREACHABLE',
         'NETWORK_UNREACHABLE', 'CONNECTION_REFUSED', 'BROKEN_PIPE',
         'NOT_CONNECTED')


def _is_lost(error: GLib.Error) -> bool:
    return any(error.matches(Gio.io_error_quark(),
                             getattr(Gio.IOErrorEnum, name))
               for name in _LOST)


def _failure(error: GLib.Error) -> CloudError:
    """The CloudError to raise for an error of GIO."""
    if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
        return Cancelled('stopped')
    if _is_lost(error):
        return ConnectionLost(_(
            'The connection to that computer was lost: Carnet tries '
            'again by itself.'))
    return CloudError(error.message)


def _gio(call: Callable, *args):
    try:
        return call(*args)
    except GLib.Error as error:
        raise _failure(error) from error


# One thread at a time looks at a mount and lets go of it: never the
# new one that another thread has just made.
_probing = threading.Lock()


def _answers(file: Gio.File, cancellable=None) -> bool:
    """Whether a mounted server still answers, whatever it says. Never
    waits for more than PROBE_TIMEOUT."""
    own = Gio.Cancellable()
    ended = threading.Event()
    found = {'answers': False}

    def ask() -> None:
        try:
            file.query_info(Gio.FILE_ATTRIBUTE_STANDARD_TYPE,
                            Gio.FileQueryInfoFlags.NONE, own)
            found['answers'] = True
        except GLib.Error as error:
            found['answers'] = not _is_lost(error) and not error.matches(
                Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)
        finally:
            ended.set()

    threading.Thread(target=ask, daemon=True).start()
    until = time.monotonic() + PROBE_TIMEOUT
    while not ended.wait(0.1):
        if cancellable is not None and cancellable.is_cancelled():
            own.cancel()
            raise Cancelled('stopped')
        if time.monotonic() > until:
            own.cancel()
            return False
    return found['answers']


def _let_go(mounted: Gio.Mount) -> None:
    """Unmount a server that no longer answers: what still waits for it
    fails at once, and it can be mounted anew."""
    context = GLib.MainContext.new()
    context.push_thread_default()
    result = {}
    try:
        def done(source, outcome) -> None:
            try:
                source.unmount_with_operation_finish(outcome)
            except GLib.Error:
                pass                # already gone
            result['done'] = True

        def give_up(*_args) -> bool:
            result['done'] = True
            return GLib.SOURCE_REMOVE

        timer = GLib.timeout_source_new(UNMOUNT_TIMEOUT * 1000)
        timer.set_callback(give_up)
        timer.attach(context)
        mounted.unmount_with_operation(Gio.MountUnmountFlags.FORCE, None,
                                       None, done)
        try:
            while 'done' not in result:
                context.iteration(True)
        finally:
            timer.destroy()
    finally:
        context.pop_thread_default()


def still_mounted(file: Gio.File, cancellable=None) -> bool:
    """Whether the server of `file` is mounted and answers. A mount that
    outlived its connection (the computer slept) is let go of: over SSH,
    everything would wait on it for a quarter of an hour. Blocking."""
    while not _probing.acquire(timeout=0.2):
        if cancellable is not None and cancellable.is_cancelled():
            raise Cancelled('stopped')
    try:
        try:
            mounted = file.find_enclosing_mount(cancellable)
        except GLib.Error:
            return False
        if _answers(file, cancellable):
            return True
        _let_go(mounted)
        return False
    finally:
        _probing.release()


def mount(file: Gio.File, cancellable: Gio.Cancellable | None = None,
          operation: Gio.MountOperation | None = None) -> None:
    """Mount the server of `file` if needed (blocking, any thread).

    Without an `operation`, nothing is asked: the password must be in
    GNOME's keyring (saved when connecting from the preferences).
    """
    if file.get_uri_scheme() == 'file':
        return
    if still_mounted(file, cancellable):
        return
    context = GLib.MainContext.new()
    context.push_thread_default()
    result = {}
    try:
        if operation is None:
            operation = Gio.MountOperation()
            operation.connect('ask-password', _refuse)
            operation.connect('ask-question', _refuse)

        def done(source, outcome) -> None:
            try:
                source.mount_enclosing_volume_finish(outcome)
            except GLib.Error as error:
                if not error.matches(Gio.io_error_quark(),
                                     Gio.IOErrorEnum.ALREADY_MOUNTED):
                    result['error'] = error
            result['done'] = True

        # Never waited on for good: given up after MOUNT_TIMEOUT, or as
        # soon as the caller's `cancellable` is (Stop).
        own = Gio.Cancellable()
        started = time.monotonic()

        def watch() -> bool:
            if (cancellable is not None and cancellable.is_cancelled()) \
                    or time.monotonic() - started > MOUNT_TIMEOUT:
                own.cancel()
                # Not waited for: a stuck server may never answer, even
                # to its cancelling.
                result['given_up'] = True
                result['done'] = True
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        watcher = GLib.timeout_source_new(250)
        watcher.set_callback(lambda *_a: watch())
        watcher.attach(context)
        file.mount_enclosing_volume(Gio.MountMountFlags.NONE, operation,
                                    own, done)
        try:
            while 'done' not in result:
                context.iteration(True)
        finally:
            watcher.destroy()
    finally:
        context.pop_thread_default()
    if cancellable is not None and cancellable.is_cancelled():
        raise Cancelled('stopped')
    if result.get('given_up'):
        raise ConnectionLost('the server did not answer')
    error = result.get('error')
    if error is not None:
        if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED) \
                or error.matches(Gio.io_error_quark(),
                                 Gio.IOErrorEnum.FAILED_HANDLED):
            raise NeedsLogin('connect to this server once from the '
                             'preferences, saving its password')
        raise ConnectionLost(error.message)


def _refuse(operation: Gio.MountOperation, *_args) -> None:
    operation.reply(Gio.MountOperationResult.ABORTED)


def _make_dirs(folder: Gio.File, cancellable) -> None:
    try:
        folder.make_directory_with_parents(cancellable)
    except GLib.Error as error:
        if not error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.EXISTS):
            raise _failure(error) from error


def _read_all(file: Gio.File, cancellable=None) -> bytes | None:
    """A small remote file, or None if it does not exist."""
    try:
        _ok, data, _etag = file.load_contents(cancellable)
    except GLib.Error as error:
        if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND):
            return None
        raise _failure(error) from error
    return bytes(data)


def _write_all(file: Gio.File, data: bytes, cancellable=None) -> None:
    _gio(lambda: file.replace_contents(
        data, None, False, Gio.FileCreateFlags.REPLACE_DESTINATION,
        cancellable))


class Throttle:
    """Keeps a speed limit (bytes a second, 0 for none)."""

    def __init__(self, limit: int):
        self.limit = limit
        self._start = time.monotonic()
        self._sent = 0

    def spent(self, count: int, cancel: threading.Event | None) -> None:
        self._sent += count
        if not self.limit:
            return
        ahead = self._sent / self.limit - (time.monotonic() - self._start)
        if ahead > 0 and cancel is not None:
            cancel.wait(min(ahead, 5))


# -- the content checked over SSH ---------------------------------------

class SumUnavailable(Exception):
    """The server cannot tell the sum of a file: the size alone."""


@dataclass
class SumCheck:
    """Over SSH, each file sent is checked by its content before it
    gets its name: the server computes the SHA-256 of what it holds
    (`sha256sum`), compared with that of the bytes as they left. Only
    the sum comes back: nothing is downloaded. Other servers: the size
    alone (a disk here, WebDAV over HTTPS). Not said on the page."""

    reason: str = ''        # why the content cannot be checked ('': it is)
    checked: int = 0        # files whose content was compared, this round
    digest: str = ''        # of the file last sent, if it was compared


def sum_check(destination: Destination) -> SumCheck | None:
    """How what is sent to `destination` is checked, None if by its
    size alone."""
    if urlsplit(destination.uri).scheme != 'sftp':
        return None
    return SumCheck()


def ssh_sum_command(file: Gio.File) -> list[str]:
    """The command asking the SSH server of `file` (sftp://…) for its
    SHA-256. Never asks for a password: a key or an agent."""
    parts = urlsplit(file.get_uri())
    if parts.scheme != 'sftp' or not parts.hostname:
        raise SumUnavailable('not a server reached over SSH')
    command = ['ssh', '-o', 'BatchMode=yes',
               '-o', f'ConnectTimeout={SSH_TIMEOUT}']
    if parts.port:
        command += ['-p', str(parts.port)]
    if parts.username:
        command += ['-l', unquote(parts.username)]
    return command + ['--', parts.hostname,
                      f'sha256sum -- {shlex.quote(remote_path(file))}']


def remote_sha256(file: Gio.File,
                  cancellable: Gio.Cancellable | None = None) -> str:
    """The SHA-256 (hex) of a file, computed by its SSH server.
    Raises SumUnavailable when it cannot tell (no key, no sha256sum…),
    Cancelled on Stop."""
    command = ssh_sum_command(file)
    try:
        process = Gio.Subprocess.new(
            command, Gio.SubprocessFlags.STDOUT_PIPE
            | Gio.SubprocessFlags.STDERR_PIPE)
    except GLib.Error as error:
        raise SumUnavailable(
            f'ssh cannot be run: {error.message}') from error
    try:
        _ok, out, err = process.communicate_utf8(None, cancellable)
    except GLib.Error as error:
        process.force_exit()
        if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
            raise Cancelled('stopped') from error
        raise SumUnavailable(error.message) from error
    status = process.get_exit_status() if process.get_if_exited() else -1
    found = re.match(r'([0-9a-f]{64})\b', out or '')
    if status == 0 and found:
        return found.group(1)
    said = (err or '').strip().splitlines()
    said = said[-1][:200] if said else ''
    if status == 255:
        raise SumUnavailable(f'the SSH connection failed ({said})')
    if status == 127:
        raise SumUnavailable('sha256sum missing on the server')
    raise SumUnavailable(said or 'sha256sum failed on the server')


def send_file(source: Path, target: Gio.File, keys: Keys | None,
              cancel: threading.Event | None = None,
              progress: Callable[[int], None] = lambda _n: None,
              throttle: Throttle | None = None,
              cancellable: Gio.Cancellable | None = None,
              sums: SumCheck | None = None) -> int:
    """Send a local file (sealed if `keys`) under a temporary name, then
    give it its name once its size is checked, and its content with
    `sums` (over SSH, see `SumCheck`). Returns its size there.
    `cancellable` (cancelled by Stop) interrupts even a blocked write.
    """
    partial = target.get_parent().get_child(f'.{target.get_basename()}.part')
    out = _gio(partial.replace, None, False,
               Gio.FileCreateFlags.REPLACE_DESTINATION, cancellable)
    written = 0
    digest = hashlib.sha256()       # of the bytes as they leave
    if sums is not None:
        sums.digest = ''

    def write(data: bytes) -> None:
        nonlocal written
        if cancel is not None and cancel.is_set():
            raise Cancelled('stopped')
        _gio(out.write_all, data, cancellable)
        digest.update(data)
        written += len(data)
        if throttle is not None:
            throttle.spent(len(data), cancel)

    try:
        with open(source, 'rb') as handle:
            sealer = Sealer(keys, write) if keys is not None else None
            while chunk := handle.read(CHUNK):
                if sealer is not None:
                    sealer.write(chunk)
                else:
                    write(chunk)
                progress(len(chunk))
            if sealer is not None:
                sealer.finish()
        _gio(out.close, cancellable)
        size = _gio(partial.query_info, Gio.FILE_ATTRIBUTE_STANDARD_SIZE,
                    Gio.FileQueryInfoFlags.NONE, cancellable).get_size()
        if size != written:
            raise CloudError(f'{source.name} arrived incomplete')
        if sums is not None and not sums.reason:
            try:
                there = remote_sha256(partial, cancellable)
            except SumUnavailable as why:
                sums.reason = str(why)  # the size alone, this round
            else:
                sums.checked += 1
                if there != digest.hexdigest():
                    raise CloudError(f'{source.name} arrived damaged')
                sums.digest = there
        _gio(partial.move, target, Gio.FileCopyFlags.OVERWRITE,
             cancellable, None)
    except BaseException:
        try:
            out.close(None)
        except GLib.Error:
            pass
        try:
            partial.delete(None)
        except GLib.Error:
            pass
        raise
    return written


def fetch_file(source: Gio.File, target: Path, keys: Keys | None,
               cancel: threading.Event | None = None,
               progress: Callable[[int], None] = lambda _n: None,
               cancellable: Gio.Cancellable | None = None) -> None:
    """Bring a file back (opened if `keys`), never over an existing one.
    `cancellable` (cancelled by Stop) interrupts even a blocked read.
    """
    cancellable = cancellable or Gio.Cancellable()
    stream = _gio(source.read, cancellable)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f'.{target.name}.part')
    opener = Opener(keys) if keys is not None else None
    try:
        with open(partial, 'wb') as out:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled('stopped')
                data = _gio(stream.read_bytes, CHUNK, cancellable).get_data()
                if not data:
                    break
                progress(len(data))
                out.write(opener.feed(data) if opener else data)
            if opener is not None:
                out.write(opener.feed(b'', last=True))
            out.flush()
            os.fsync(out.fileno())      # on the disk before its name
        if target.exists():
            raise CloudError(f'{target} already exists')
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
        stream.close(None)


# -- the passphrase -------------------------------------------------------

def open_keys(destination: Destination, passphrase: str,
              create: bool = False) -> Keys | None:
    """The keys of a destination (None if it is not encrypted), checked
    against the server's key.json, made there with `create`."""
    if not destination.encrypt:
        return None
    if len(passphrase) < MINIMUM_PASSPHRASE:
        raise CloudError('the passphrase is too short')
    root = destination.root
    mount(root)
    data = _read_all(root.get_child('key.json'))
    if data is None:
        if not create:
            raise CloudError('nothing was ever sent to this folder')
        salt = os.urandom(16)
        keys = Keys.derive(passphrase, salt)
        _make_dirs(root, None)
        _write_all(root.get_child('key.json'), json.dumps({
            'format': 'carnet-cloud', 'version': 1, 'salt': salt.hex(),
            'n': N, 'r': R, 'p': P, 'check': keys.seal(CHECK).hex(),
        }).encode())
        return keys
    try:
        info = json.loads(data)
        n, r, p = int(info['n']), int(info['r']), int(info['p'])
        if n > 2 ** 20 or r > 32 or p > 16:
            raise ValueError
        keys = Keys.derive(passphrase, bytes.fromhex(info['salt']), n, r, p)
        check = bytes.fromhex(info['check'])
    except (ValueError, KeyError, TypeError) as error:
        raise CloudError('key.json is damaged') from error
    try:
        if keys.open(check) != CHECK:
            raise CloudError('wrong passphrase')
    except CloudError as error:
        raise CloudError('wrong passphrase for this server') from error
    return keys


# -- what to send ---------------------------------------------------------

@dataclass
class Item:
    """A file to have on the server."""

    key: str            # 'project', a media uuid, '<uuid>.xmp'
    path: Path
    relative: str       # its path in the project (media/…)
    kind: str           # a PRIORITY key
    size: int
    signature: str      # changes when the file changes
    # The unplugged disk the file is on: it cannot be sent now.
    away: str = ''

    @property
    def priority(self) -> tuple:
        return (PRIORITY.get(self.kind, 9), self.size)


# In a manifest entry: the computer that sent the file no longer has it.
GONE = 'gone'


def signature_of(path: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return ''
    return f'{stat.st_size}:{stat.st_mtime_ns}'


def same_signature(noted, current: str) -> bool:
    """Whether a file is as it was noted. Earlier versions noted the
    time to the second: such a note still stands for the same file, to
    the nanosecond now (two writes of one size in one second were taken
    for one). Less than a microsecond apart is the same time: a file back
    from a border vault made by an earlier version."""
    if not isinstance(noted, str):
        return False
    if noted == current:
        return True
    old, _sep, seconds = noted.partition(':')
    size, _sep, nanoseconds = current.partition(':')
    if old != size or not seconds.isdigit() or not nanoseconds.isdigit() \
            or len(nanoseconds) <= 15:
        return False
    if len(seconds) < 13:
        return int(nanoseconds) // 1_000_000_000 == int(seconds)
    return len(seconds) > 15 and abs(int(nanoseconds) - int(seconds)) < 1000


@dataclass
class Manifest:
    """What a server holds of a project."""

    project: str
    title: str = ''
    updated_at: str = ''
    media_root: str = ''
    files: dict[str, dict] = field(default_factory=dict)
    # Written by an earlier version: the folder, beside Carnet/, where
    # the media were sent ('' : under Carnet/<project>/media).
    media_folder: str = ''
    # Earlier backups of the project kept on the server (`VERSIONS`),
    # the newest first: {'remote': name, 'at': ISO time, 'size': bytes}.
    versions: list[dict] = field(default_factory=list)

    def to_json(self) -> bytes:
        return json.dumps({'format': 'carnet-cloud-project', 'version': 1,
                           **asdict(self)}, ensure_ascii=False).encode()

    @classmethod
    def from_json(cls, data: bytes, project: str) -> Manifest:
        try:
            info = json.loads(data)
        except ValueError as error:
            raise ManifestDamaged('the manifest is damaged') from error
        if not isinstance(info, dict):
            raise ManifestDamaged('the manifest is damaged')
        files = info.get('files')
        if not isinstance(files, dict):
            files = {}
        return cls(project, str(info.get('title') or ''),
                   str(info.get('updated_at') or ''),
                   str(info.get('media_root') or ''),
                   {str(k): v for k, v in (files or {}).items()
                    if isinstance(v, dict) and v.get('remote')},
                   _usable_name(info.get('media_folder')),
                   _versions(info.get('versions')))

    def has(self, item: Item) -> bool:
        entry = self.files.get(item.key)
        return entry is not None and same_signature(
            entry.get('signature'), item.signature)


# Backups of a project kept on its server before a new one replaces
# them: one a day at most, the last ones.
VERSIONS = 7
VERSION_EVERY = 24 * 3600       # seconds


def _versions(value) -> list[dict]:
    found = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict) and isinstance(item.get('remote'), str) \
                and isinstance(item.get('at'), str):
            found.append({'remote': item['remote'], 'at': item['at'],
                          'size': item.get('size') if isinstance(
                              item.get('size'), int) else 0})
    return found[:VERSIONS]


def _keep_version(folder: Gio.File, manifest: Manifest, cancellable=None
                  ) -> None:
    """Before a new backup of the project replaces the one on the
    server, keep that one (renamed there, nothing sent), if the newest
    kept is a day old; the oldest beyond `VERSIONS` go."""
    entry = manifest.files.get('project')
    if entry is None:
        return
    import calendar
    now = time.time()
    if manifest.versions:
        try:
            newest = calendar.timegm(time.strptime(
                manifest.versions[0]['at'], '%Y-%m-%dT%H:%M:%SZ'))
        except (ValueError, OverflowError):
            newest = 0
        if now - newest < VERSION_EVERY:
            return
    remote = str(entry['remote'])
    if '/' not in remote and len(remote) == 40:
        remote = 'data/' + remote       # older manifests
    kept = f'{remote}.{time.strftime("%Y%m%dT%H%M%S", time.gmtime(now))}' \
        f'{int(now * 1000) % 1000:03d}'
    try:
        _child(folder, remote).move(_child(folder, kept),
                                    Gio.FileCopyFlags.NONE, cancellable,
                                    None)
    except GLib.Error:
        return                      # not there (checked away…): sent anew
    manifest.versions.insert(0, {
        'remote': kept,
        'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)),
        'size': entry.get('size') if isinstance(entry.get('size'), int)
        else 0})
    for old in manifest.versions[VERSIONS:]:
        try:
            remote_file(folder, old['remote']).delete(cancellable)
        except (GLib.Error, CloudError):
            pass
    del manifest.versions[VERSIONS:]


def remote_name(item_relative: str, keys: Keys | None) -> str:
    """Encrypted: a keyed digest under data/. Mirror: the file's own path
    in the project (media/Photos/…, project.zip)."""
    if keys is None:
        parts = [p for p in item_relative.split('/') if p not in ('', '.',
                                                                  '..')]
        return '/'.join(parts) or 'x'
    return 'data/' + keys.name(item_relative)


def remote_file(folder: Gio.File, name: str) -> Gio.File:
    """The file of a manifest entry ('data/…' or a mirror's path), under
    the project's folder (older manifests: bare names under data/)."""
    if '/' not in name and len(name) == 40:
        name = 'data/' + name
    return _child(folder, name)


def entry_file(folder: Gio.File, manifest: Manifest, name: str,
               key: str = '', placed: dict | None = None) -> Gio.File:
    """The file of a manifest entry: where the Carnet there placed it
    (`placed`), else a media's is in the manifest's `media_folder`
    (beside Carnet/) when it has one."""
    if placed and key in placed:
        return _at_path(folder, placed[key])
    if manifest.media_folder and name.startswith('media/'):
        top = folder.get_parent().get_parent()
        return _child(top.get_child(manifest.media_folder),
                      name[len('media/'):])
    return remote_file(folder, name)


def _child(folder: Gio.File, name: str) -> Gio.File:
    parts = name.split('/')
    if not name or name.startswith('/') or '\\' in name or \
            '\x00' in name or any(p in ('', '.', '..') for p in parts):
        raise CloudError(f'not a file of the project: {name[:200]!r}')
    return folder.resolve_relative_path(name)


# A media folder beside Carnet/ (earlier versions) says which project it
# belongs to.
MARKER = '.carnet-project'


def _usable_name(value) -> str:
    """A folder name fit to stand beside Carnet/ ('' if not)."""
    if not isinstance(value, str):
        return ''
    name = ' '.join(value.replace('/', ' ').replace('\\', ' ')
                    .replace('\x00', ' ').split())
    if name in ('', '.', '..', ROOT) or name.startswith('.'):
        return ''
    return name


# Where the Carnet of the computer that has a mirror put the media it
# received, in its own folders and names (key -> absolute path there):
# written by that computer only, beside the manifest, read by the one
# sending, which checks them there and sends a new version there.
PLACED = 'placed'


def _placed_from(data: bytes | None) -> dict[str, str]:
    try:
        told = json.loads(data) if data else {}
    except ValueError:
        return {}
    if not isinstance(told, dict):
        return {}
    return {str(key): path for key, path in told.items()
            if isinstance(path, str) and _usable_folder(path) == path}


def read_placed(folder: Gio.File, cancellable=None) -> dict[str, str]:
    """Where the computer there placed a project's media."""
    try:
        return _placed_from(_read_all(folder.get_child(PLACED),
                                      cancellable))
    except (Cancelled, ConnectionLost):
        raise
    except CloudError:
        return {}


def read_placed_here(folder: Path) -> dict[str, str]:
    """The same, of a mirror that is a folder of this computer."""
    try:
        return _placed_from((folder / PLACED).read_bytes())
    except OSError:
        return {}


def write_placed_here(folder: Path, placed: dict[str, str]) -> None:
    temporary = folder / (PLACED + '.part')
    temporary.write_text(json.dumps(placed, ensure_ascii=False,
                                    sort_keys=True), 'utf-8')
    os.replace(temporary, folder / PLACED)


def _at_path(near: Gio.File, path: str) -> Gio.File:
    """The file at an absolute `path` on the server of `near`."""
    from urllib.parse import urlsplit, urlunsplit
    if near.get_uri_scheme() == 'file':
        return Gio.File.new_for_path(path)
    parts = urlsplit(near.get_uri())
    return Gio.File.new_for_uri(urlunsplit(
        (parts.scheme, parts.netloc, quote(path), '', '')))


def local_media_folder(top: Path, project: str) -> Path:
    """Where a mirror that is a folder of this computer holds a project's
    media: the folder its manifest names (earlier versions, beside
    Carnet/), else <projects>/<project>/media (`mirror_root`)."""
    folder = mirror_root(top) / project
    try:
        info = json.loads((folder / 'manifest').read_bytes())
    except (OSError, ValueError):
        info = None
    name = _usable_name(info.get('media_folder')) \
        if isinstance(info, dict) else ''
    beside = mirror_root(top).parent
    if name and (beside / name).is_dir():
        return beside / name
    return folder / 'media'


def read_manifest(folder: Gio.File, project: str, keys: Keys | None,
                  repair: bool = False, cancellable=None) -> Manifest:
    """What the server holds of a project. A manifest that cannot be
    read (cut short, damaged) raises ManifestDamaged, or with `repair`
    is set aside as manifest.bad-<time> and an empty one is returned:
    everything is then sent again, under the same names."""
    file = folder.get_child('manifest')
    data = _read_all(file, cancellable)
    if data is None:
        return Manifest(project)
    try:
        manifest = Manifest.from_json(keys.open(data) if keys else data,
                                      project)
    except (CloudError, ValueError) as error:
        if not repair:
            raise ManifestDamaged(f'the manifest is damaged: {error}') \
                from error
        aside = folder.get_child(
            'manifest.bad-' + time.strftime('%Y%m%dT%H%M%S'))
        _gio(file.move, aside, Gio.FileCopyFlags.OVERWRITE, cancellable,
             None)
        manifest = Manifest(project)
    _find_versions(folder, manifest, keys, cancellable)
    return manifest


# How a kept backup is named after the project's own file: .<UTC time>
# and its milliseconds.
_STAMP = re.compile(r'\.(\d{8}T\d{6})(\d{3})')


def _find_versions(folder: Gio.File, manifest: Manifest, keys: Keys | None,
                   cancellable=None) -> None:
    """Kept backups the manifest does not name (written meanwhile by a
    Carnet of before them, or set aside damaged) are found again on the
    server: their files are the project's own name and a time."""
    entry = manifest.files.get('project')
    remote = str(entry['remote']) if entry else \
        remote_name('project.zip', keys)
    if '/' not in remote and len(remote) == 40:
        remote = 'data/' + remote       # older manifests
    parent, _slash, base = remote.rpartition('/')
    try:
        where = _child(folder, parent) if parent else folder
        listing = where.enumerate_children(
            'standard::name,standard::size',
            Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, cancellable)
    except (GLib.Error, CloudError):
        return
    known = {v['remote'] for v in manifest.versions}
    found = []
    try:
        for info in listing:
            name = info.get_name()
            if not name.startswith(base):
                continue
            stamp = _STAMP.fullmatch(name[len(base):])
            kept = f'{parent}/{name}' if parent else name
            if stamp is None or kept in known:
                continue
            try:
                at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.strptime(
                    stamp.group(1), '%Y%m%dT%H%M%S'))
            except ValueError:
                continue
            found.append({'remote': kept, 'at': at,
                          'size': info.get_size()})
    except GLib.Error:
        return
    if found:
        # newest first, by the name's own time (milliseconds included);
        # beyond `VERSIONS`, the next one kept removes them
        manifest.versions = sorted(
            manifest.versions + found, reverse=True,
            key=lambda v: v['remote'].rpartition('.')[2])


def write_manifest(folder: Gio.File, manifest: Manifest,
                   keys: Keys | None, cancellable=None) -> None:
    data = manifest.to_json()
    _write_all(folder.get_child('manifest'),
               keys.seal(data) if keys else data, cancellable)


@dataclass
class Report:
    sent: list[str] = field(default_factory=list)       # item keys
    present: list[str] = field(default_factory=list)    # already there
    failed: dict[str, str] = field(default_factory=dict)
    bytes: int = 0
    full: bool = False          # stopped: the disk there is nearly full
    lost: str = ''              # stopped: the connection was lost (says so)
    sums: SumCheck | None = None    # the content checked (over SSH)


def send_project(destination: Destination, keys: Keys | None,
                 manifest_info: Manifest, items: list[Item],
                 cancel: threading.Event | None = None,
                 progress: Callable[[str, int], None] = lambda _k, _n: None,
                 limit: int = 0,
                 cancellable: Gio.Cancellable | None = None,
                 gone: set[str] | None = None,
                 arrived: Callable[[list[str], bool], None]
                 = lambda _k, _l: None) -> Report:
    """Send what the server lacks of a project, most important first.

    `manifest_info` carries the project's title and dates; the server's
    manifest is read (set aside if damaged: all is sent again), completed
    after each file, and written back. `gone`: the media whose file this
    computer no longer has, said in the manifest (`GONE`): the computer
    that placed them writes their metadata itself from then on.
    `arrived` is told, as it goes, the files that are there (each one
    checked, under its own name) and whether the server's manifest lists
    them already.
    """
    report = Report()
    root = destination.root
    mount(root, cancellable)
    require_mirror(destination, cancellable)
    folder = root.get_child(manifest_info.project)
    _make_dirs(folder.get_child('data') if keys else folder, cancellable)
    free = free_space(folder, cancellable)
    manifest = read_manifest(folder, manifest_info.project, keys,
                             repair=True, cancellable=cancellable)
    manifest.title = manifest_info.title
    manifest.updated_at = manifest_info.updated_at
    manifest.media_root = manifest_info.media_root or manifest.media_root
    placed = read_placed(folder, cancellable) if keys is None else {}
    if gone is not None:
        for key, entry in manifest.files.items():
            if key.split(':')[0] in gone:
                entry[GONE] = True
            else:
                entry.pop(GONE, None)
    throttle = Throttle(limit)
    report.sums = sum_check(destination)
    pending = []
    for item in sorted(items, key=lambda i: i.priority):
        if manifest.has(item):
            report.present.append(item.key)
        else:
            pending.append(item)
    arrived(list(report.present), True)
    unlisted = []
    written_since = 0
    failures = 0
    for item in pending:
        if cancel is not None and cancel.is_set():
            break
        name = remote_name(item.relative, keys)
        target = entry_file(folder, manifest, name, item.key, placed)
        if free is not None and item.size + FREE_MARGIN > free:
            report.full = True      # never fills the disk there
            break
        try:
            if item.key in placed and not _is_folder(target.get_parent(),
                                                     cancellable):
                # Placed on a disk of that computer that is not there
                # now: its folders are never made from here.
                report.failed[item.key] = 'unavailable'
                continue
            if item.kind == 'project':
                _keep_version(folder, manifest, cancellable)
            if keys is None and item.kind == 'sidecar' and \
                    item.key in placed:
                _merge_there(item, target, manifest.files.get(item.key),
                             cancellable)
            digest = _digest(item.path.read_bytes()) \
                if item.kind == 'sidecar' else ''
            _make_dirs(target.get_parent(), cancellable)
            size = send_file(item.path, target, keys, cancel,
                             lambda n, k=item.key: progress(k, n), throttle,
                             cancellable, report.sums)
        except (Cancelled, NeedsLogin):
            break
        except (SyntaxError, UnicodeDecodeError) as error:
            # Our sidecar cannot be read: theirs is never replaced by it.
            report.failed[item.key] = f'not merged: {error}'
            continue
        except ConnectionLost as error:     # no fault of this file
            report.lost = str(error)
            break
        except (CloudError, OSError) as error:
            report.failed[item.key] = str(error)
            failures += 1
            if failures >= 3:       # the connection is gone: later
                break
            continue
        failures = 0
        manifest.files[item.key] = {     # here again: not gone
            'path': item.relative, 'remote': name, 'kind': item.kind,
            'size': item.size, 'stored': size,
            'signature': item.signature}
        if digest:
            manifest.files[item.key]['digest'] = digest
        if report.sums is not None and report.sums.digest:
            manifest.files[item.key]['sha256'] = report.sums.digest
        report.sent.append(item.key)
        unlisted.append(item.key)
        arrived([item.key], False)
        report.bytes += size
        written_since += size
        if free is not None:
            free -= size
        if item.kind == 'project' or written_since > 50 * CHUNK:
            write_manifest(folder, manifest, keys, cancellable)
            arrived(unlisted, True)
            unlisted = []
            written_since = 0
    # What was sent is written down even after Stop (a few seconds at
    # most: Stop must stop).
    write_manifest(folder, manifest, keys, _deadline(MANIFEST_GRACE))
    return report


def _digest(data: bytes) -> str:
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def _changed_there(entry: dict | None, data: bytes) -> bool:
    """Whether a sidecar placed on the computer there is no longer what
    was sent (unknown: taken as changed)."""
    if entry is None:
        return True
    if entry.get('digest'):
        return _digest(data) != entry['digest']
    return len(data) != entry.get('stored')


def _merge_there(item: Item, target: Gio.File, entry: dict | None,
                 cancellable=None) -> None:
    """A sidecar that the computer there placed and changed since (a
    darktable history…): what Carnet writes, as this one says it, goes
    into that version, here too, before it is sent: nothing of either
    is lost. Theirs damaged: ours replaces it."""
    import xml.etree.ElementTree as ET
    from . import xmp
    there = _read_all(target, cancellable)
    if there is None or not _changed_there(entry, there):
        return
    try:
        theirs = there.decode('utf-8')
        ET.fromstring(theirs.strip())
    except (ET.ParseError, UnicodeDecodeError):
        return
    before = item.path.stat().st_mtime_ns
    merged = xmp.merge_sidecar_text(item.path.read_text('utf-8'), theirs)
    xmp.replace_text(item.path, merged, before)
    item.size = item.path.stat().st_size
    item.signature = signature_of(item.path)


# Left free on the disk of a server, always.
FREE_MARGIN = 2 * 1024 ** 3


def free_space(folder: Gio.File, cancellable=None) -> int | None:
    """The bytes free on the disk of a server's folder (None if the
    server does not say)."""
    try:
        info = folder.query_filesystem_info(
            Gio.FILE_ATTRIBUTE_FILESYSTEM_FREE, cancellable)
    except GLib.Error:
        return None
    if not info.has_attribute(Gio.FILE_ATTRIBUTE_FILESYSTEM_FREE):
        return None
    return info.get_attribute_uint64(Gio.FILE_ATTRIBUTE_FILESYSTEM_FREE)


def _is_folder(folder: Gio.File, cancellable=None) -> bool:
    """Whether a folder is there. Raises ConnectionLost (or Cancelled)
    when the server does not say."""
    try:
        info = folder.query_info(Gio.FILE_ATTRIBUTE_STANDARD_TYPE,
                                 Gio.FileQueryInfoFlags.NONE, cancellable)
    except GLib.Error as error:
        failure = _failure(error)
        if isinstance(failure, (ConnectionLost, Cancelled)):
            raise failure from error
        return False
    return info.get_file_type() == Gio.FileType.DIRECTORY


def _deadline(seconds: float) -> Gio.Cancellable:
    """A cancellable that cancels itself after `seconds`."""
    cancellable = Gio.Cancellable()
    timer = threading.Timer(seconds, cancellable.cancel)
    timer.daemon = True
    timer.start()
    return cancellable


# -- checking what the server holds --------------------------------------

@dataclass
class Check:
    """What a check of a project on its server found."""

    checked: int = 0
    listed: set[str] = field(default_factory=set)  # in its manifest
    missing: list[str] = field(default_factory=list)    # item keys
    wrong: list[str] = field(default_factory=list)      # size differs
    # Placed by the Carnet there on a disk it does not have now.
    unavailable: list[str] = field(default_factory=list)

    @property
    def bad(self) -> list[str]:
        return self.missing + self.wrong


def check_project(destination: Destination, keys: Keys | None,
                  project: str,
                  cancel: threading.Event | None = None,
                  cancellable: Gio.Cancellable | None = None) -> Check:
    """Is each file of the server's manifest there, at its size? One
    listing a folder, nothing downloaded. The files missing or of another
    size leave the manifest (and are sent again by the next sending).
    Raises CloudError when the server cannot be read: then nothing is
    concluded."""
    root = destination.root
    mount(root, cancellable)
    require_mirror(destination, cancellable)    # absent: nothing concluded
    folder = root.get_child(project)
    manifest = read_manifest(folder, project, keys, repair=True,
                             cancellable=cancellable)
    placed = read_placed(folder, cancellable) if keys is None else {}
    by_folder: dict[str, tuple[Gio.File, list]] = {}
    gone = []
    for key, entry in manifest.files.items():
        if entry.get(GONE):
            # No longer on this computer: the one that placed it writes
            # into it now (its size changes), never sent again from here.
            gone.append(key)
            continue
        target = entry_file(folder, manifest, str(entry['remote']), key,
                            placed)
        parent = target.get_parent()
        by_folder.setdefault(parent.get_uri(), (parent, []))[1].append(
            (key, target.get_basename(), entry))
    report = Check(listed=set(manifest.files) - set(gone))
    for parent, entries in by_folder.values():
        if cancel is not None and cancel.is_set():
            raise Cancelled('stopped')
        if any(key in placed for key, _name, _entry in entries) and \
                not _is_folder(parent, cancellable):
            # Placed on a disk of that computer that is unplugged:
            # unavailable, not lost (never sent again from here).
            report.unavailable += [key for key, _n, _e in entries]
            continue
        sizes = _sizes(parent, cancellable)
        for key, name, entry in entries:
            report.checked += 1
            stored = entry.get('stored')
            if name not in sizes:
                report.missing.append(key)
            elif isinstance(stored, int) and sizes[name] != stored and \
                    not (key in placed and entry.get('kind') == 'sidecar'):
                # (A sidecar placed there and changed there: merged at
                # its next sending, never replaced.)
                report.wrong.append(key)
    if report.bad:
        for key in report.bad:
            manifest.files.pop(key, None)
        write_manifest(folder, manifest, keys, cancellable)
    return report


def _sizes(folder: Gio.File,
           cancellable: Gio.Cancellable | None = None) -> dict[str, int]:
    """Name -> size of the files of a server's folder ({} if the folder
    is not there; CloudError if it cannot be read)."""
    try:
        listing = folder.enumerate_children(
            'standard::name,standard::size,standard::type',
            Gio.FileQueryInfoFlags.NONE, cancellable)
    except GLib.Error as error:
        if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND):
            return {}
        raise _failure(error) from error
    found = {}
    try:
        for info in listing:
            if info.get_file_type() == Gio.FileType.REGULAR:
                found[info.get_name()] = info.get_size()
    except GLib.Error as error:
        raise _failure(error) from error
    finally:
        listing.close(None)
    return found


# -- bringing a project back ----------------------------------------------

def list_projects(destination: Destination,
                  keys: Keys | None) -> list[Manifest]:
    """The projects a server holds."""
    root = destination.root
    mount(root)
    require_mirror(destination)
    try:
        children = root.enumerate_children(
            Gio.FILE_ATTRIBUTE_STANDARD_NAME, Gio.FileQueryInfoFlags.NONE,
            None)
    except GLib.Error as error:
        if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND):
            return []
        raise CloudError(error.message) from error
    found = []
    for info in children:
        name = info.get_name()
        if len(name) != 32 or not all(c in '0123456789abcdef'
                                      for c in name):
            continue
        try:
            manifest = read_manifest(root.get_child(name), name, keys)
        except ManifestDamaged:
            continue            # the others can still be brought back
        if manifest.files:
            found.append(manifest)
    return sorted(found, key=lambda m: m.updated_at, reverse=True)


def fetch_project(destination: Destination, keys: Keys | None,
                  manifest: Manifest, backup_target: Path,
                  media_root: Path | Callable[[str], Path] | None,
                  cancel: threading.Event | None = None,
                  progress: Callable[[int], None] = lambda _n: None,
                  cancellable: Gio.Cancellable | None = None,
                  version: str = '') -> list[str]:
    """Bring back a project's backup (to `backup_target`; `version`: one
    kept before, its name on the server) and its media (under
    `media_root`, if given, or where that function of their path puts
    each; existing files are kept). Returns what could not be brought
    back."""
    mount(destination.root, cancellable)
    folder = destination.root.get_child(manifest.project)
    placed = read_placed(folder, cancellable) if keys is None else {}
    failed = []
    place = (lambda relative: inside(media_root, relative)) \
        if isinstance(media_root, Path) else media_root
    entries = sorted(manifest.files.items(),
                     key=lambda pair: PRIORITY.get(pair[1].get('kind'), 9))
    for key, entry in entries:
        relative = str(entry.get('path') or '')
        if key == 'project':
            target = backup_target
        elif place is None or not relative.startswith('media/'):
            continue
        else:
            try:
                target = place(relative[len('media/'):])
            except UnsafePath:
                failed.append(f'{relative[:200]}: not a path in the '
                              'project')
                continue
            if target.exists():
                continue
        try:
            if key == 'project' and version:
                if version not in [v['remote'] for v in manifest.versions]:
                    raise CloudError('no such version of the project')
                source = remote_file(folder, version)
            else:
                source = entry_file(folder, manifest, entry['remote'], key,
                                    placed)
            fetch_file(source, target, keys,
                       cancel, progress, cancellable)
        except Cancelled:
            raise
        except (CloudError, OSError) as error:
            if key == 'project':
                raise CloudError(f'the project itself: {error}') from error
            failed.append(f'{relative}: {error}')
    return failed


def available() -> bool:
    """Whether encryption works (the `cryptography` module is there)."""
    return AESGCM is not None


def _aes(key: bytes):
    if AESGCM is None:
        raise CloudError('the Python module cryptography is not '
                         'installed (package python3-cryptography)')
    return AESGCM(key)
