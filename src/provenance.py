# provenance.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Signing the delivered photos (C2PA): what was done to a photo, by
whom, sealed so that any change made afterwards shows.

A camera signs its own files; the JPEG developed from a RAW is a new
file, which that signature cannot cover. At delivery, once the metadata
are written, Carnet signs the copy with the photographer's certificate.
The manifest (C2PA 2.4, claim version 2) says no more than Carnet knows:

- the file the photo comes from (its parent): the developed JPEG when
  the editing program signed it; else the RAW, but only when the JPEG
  names it or has both its name and its time; else the JPEG itself. A
  signature the parent has comes along and stays verifiable;
- what Carnet did: metadata written, picture made smaller;
- whether that is all that was done (`allActionsIncluded`): not when the
  parent is a RAW, developed in a program Carnet did not watch;
- the caption, credit, place and date written in the file, signed too;
- the name and the SHA-256 of the parent when it is not signed: whoever
  keeps the RAW can show, later, that it is the one that was meant.

A signature proves that the file did not change since, and which
certificate signed it. It does not prove that the scene is true, nor,
with a certificate made here, who holds it: verifiers then say that the
signer is not known.

The private key never leaves Carnet: kept encrypted in its data folder,
its passphrase in the session's keyring, never synchronised; c2patool
(see `credentials`) is given the bytes' signature through a socket (see
`Signer`), never the key. This module does not import GTK.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from .credentials import has_manifest, program
from .xmp import Fields, xmp_coordinate

FOLDER = 'signing'
KEY = 'signing-key.pem'
CHAIN = 'signing-chain.pem'
VERSION = '0.1.0'               # of Carnet
SPEC_VERSION = '2.4'            # of C2PA, that the manifests follow
OWN_ROOT = ' (Carnet root)'      # ends the name of a root made here
SOURCE = 'io.github.erwanbr.carnet.source'     # an assertion of ours
# Dates the signatures (RFC 3161), free and without an account. It is
# given the hash of a signature, nothing of the photo nor of its caption.
STAMP = 'http://timestamp.digicert.com'
SURE = 4                        # `delivery.score`: this RAW, for sure


class SigningError(Exception):
    """No certificate, no c2patool, or the signing failed."""


@dataclass
class Identity:
    key: Path
    chain: Path
    name: str = ''              # whom the certificate names
    expires: str = ''           # ISO date
    own: bool = False           # made here: its signer is known to nobody

    @property
    def expired(self) -> bool:
        today = datetime.datetime.now(datetime.timezone.utc).date()
        return bool(self.expires) and self.expires < today.isoformat()


# -- the passphrase of the key, in the session's keyring -------------------

def _schema():
    import gi
    gi.require_version('Secret', '1')
    from gi.repository import Secret
    return Secret, Secret.Schema.new(
        'io.github.erwanbr.Carnet.Signing', Secret.SchemaFlags.NONE,
        {'folder': Secret.SchemaAttributeType.STRING})


def store_passphrase(folder: Path, passphrase: str) -> None:
    from gi.repository import GLib
    try:
        module, schema = _schema()
        kept = module.password_store_sync(
            schema, {'folder': str(folder)}, module.COLLECTION_DEFAULT,
            'Carnet: signing key', passphrase, None)
    except (GLib.Error, ImportError, ValueError) as error:
        raise SigningError(f'the keyring is not available: {error}') \
            from error
    if not kept:
        raise SigningError('the keyring did not keep the passphrase')


def lookup_passphrase(folder: Path) -> str:
    from gi.repository import GLib
    try:
        module, schema = _schema()
        return module.password_lookup_sync(
            schema, {'folder': str(folder)}, None) or ''
    except (GLib.Error, ImportError, ValueError):
        return ''


def clear_passphrase(folder: Path) -> None:
    from gi.repository import GLib
    try:
        module, schema = _schema()
        module.password_clear_sync(schema, {'folder': str(folder)}, None)
    except (GLib.Error, ImportError, ValueError):
        pass


def folder_of(data_dir: Path) -> Path:
    return Path(data_dir) / FOLDER


def identity(data_dir: Path) -> Identity | None:
    """The certificate of this computer, if there is one."""
    folder = folder_of(data_dir)
    key, chain = folder / KEY, folder / CHAIN
    if not key.is_file() or not chain.is_file():
        return None
    name, expires, own = '', '', False
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        certificates = x509.load_pem_x509_certificates(chain.read_bytes())
        first = certificates[0]
        names = first.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        name = names[0].value if names else ''
        expires = first.not_valid_after_utc.date().isoformat()
        roots = certificates[-1].subject.get_attributes_for_oid(
            NameOID.COMMON_NAME)
        own = bool(roots) and str(roots[0].value).endswith(OWN_ROOT)
    except (ImportError, ValueError, IndexError):
        pass
    return Identity(key, chain, str(name), expires, own)


def _write_private(path: Path, data: bytes) -> None:
    partial = path.with_name(f'.{path.name}.part')
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                         0o600)
    with os.fdopen(descriptor, 'wb') as out:
        out.write(data)
    os.replace(partial, path)


def make_certificate(data_dir: Path, name: str,
                     years: int = 3) -> Identity:
    """A root of one's own and, under it, a certificate to sign with
    (ECDSA P-256, as C2PA asks: digital signature, email protection)."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except ImportError as error:
        raise SigningError('the Python module cryptography is missing') \
            from error
    name = name.strip() or 'Carnet'
    now = datetime.datetime.now(datetime.timezone.utc)
    root_key = ec.generate_private_key(ec.SECP256R1())
    root_name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, f'{name}{OWN_ROOT}'),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, name)])
    root = (x509.CertificateBuilder()
            .subject_name(root_name).issuer_name(root_name)
            .public_key(root_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365 * 10))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0),
                           critical=True)
            .add_extension(x509.KeyUsage(
                digital_signature=False, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(
                root_key.public_key()), critical=False)
            .sign(root_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([
                x509.NameAttribute(NameOID.COMMON_NAME, name),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, name)]))
            .issuer_name(root_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=365 * years))
            .add_extension(x509.BasicConstraints(ca=False,
                                                 path_length=None),
                           critical=True)
            .add_extension(x509.KeyUsage(
                digital_signature=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=False, crl_sign=False,
                encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(
                key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                root_key.public_key()), critical=False)
            .sign(root_key, hashes.SHA256()))
    return _keep(data_dir, key, leaf.public_bytes(serialization.Encoding.PEM)
                 + root.public_bytes(serialization.Encoding.PEM))


def _keep(data_dir: Path, key, chain_pem: bytes) -> Identity:
    """Keep a certificate and its key, encrypted: its passphrase first,
    a key nobody could open again is never written."""
    from cryptography.hazmat.primitives import serialization
    folder = folder_of(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    passphrase = secrets.token_urlsafe(32)
    store_passphrase(folder, passphrase)
    _write_private(folder / KEY, key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(passphrase.encode())))
    _write_private(folder / CHAIN, chain_pem)
    return identity(data_dir)


def load_key(identity_: Identity):
    """The private key, opened with the passphrase of the keyring."""
    from cryptography.hazmat.primitives import serialization
    data = identity_.key.read_bytes()
    folder = identity_.key.parent
    if b'ENCRYPTED' not in data:        # kept in clear by an older Carnet
        key = serialization.load_pem_private_key(data, None)
        _keep(folder.parent, key, identity_.chain.read_bytes())
        return key
    passphrase = lookup_passphrase(folder)
    if not passphrase:
        raise SigningError('the passphrase of the signing key is not in '
                           'the keyring')
    try:
        return serialization.load_pem_private_key(data, passphrase.encode())
    except ValueError as error:
        raise SigningError('the signing key cannot be opened') from error


class PasswordNeeded(SigningError):
    """The file of a certificate is protected (or the password is not
    the right one)."""


def open_certificate(files: list[bytes], password: str = ''):
    """The private key and the chain (PEM, the signing certificate
    first) of what an authority gave: one PKCS #12 file (.p12, .pfx), or
    the key and the certificates in PEM. Raises PasswordNeeded."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12
    secret = password.encode() or None
    pem = b'\n'.join(data for data in files if b'-----BEGIN' in data)
    packed = [data for data in files if b'-----BEGIN' not in data]
    try:
        if packed:
            key, first, others = pkcs12.load_key_and_certificates(
                packed[0], secret)
            found = ([first] if first else []) + list(others)
        else:
            if b'PRIVATE KEY' not in pem or b'CERTIFICATE' not in pem:
                raise SigningError('a private key and its certificates are '
                                   'needed (PEM, or one .p12 file)')
            from cryptography import x509
            found = x509.load_pem_x509_certificates(pem)
            begin = pem.rindex(b'-----BEGIN', 0, pem.index(b'PRIVATE KEY'))
            key = serialization.load_pem_private_key(pem[begin:], secret)
    except TypeError as error:          # protected, no password given
        raise PasswordNeeded(str(error)) from error
    except ValueError as error:
        if packed and packed[0][:1] == b'\x30' or b'ENCRYPTED' in pem:
            raise PasswordNeeded(str(error)) from error
        raise SigningError(f'unreadable key or certificate: {error}') \
            from error
    if key is None or not found:
        raise SigningError('a private key and its certificates are needed '
                           '(PEM, or one .p12 file)')
    form = (serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
    public = key.public_key().public_bytes(*form)
    chain = [c for c in found if c.public_key().public_bytes(*form)
             == public][:1]
    if not chain:
        raise SigningError('this private key is not that of the '
                           'certificate')
    while chain[-1].issuer != chain[-1].subject:    # then who issued it
        above = next((c for c in found if c not in chain
                      and c.subject == chain[-1].issuer), None)
        if above is None:
            break
        chain.append(above)
    return key, b''.join(c.public_bytes(serialization.Encoding.PEM)
                         for c in chain)


# What a certificate must be made for, to sign with C2PA: its own
# purpose, e-mail or documents.
PURPOSES = ('1.3.6.1.4.1.62558.2.1', '1.3.6.1.5.5.7.3.4',
            '1.3.6.1.5.5.7.3.36')


def suits(certificate) -> None:
    """Raises SigningError if C2PA refuses this certificate (that of a
    web site, for example)."""
    from cryptography import x509

    def extension(kind):
        try:
            return certificate.extensions.get_extension_for_class(kind).value
        except x509.ExtensionNotFound:
            return None
    now = datetime.datetime.now(datetime.timezone.utc)
    if certificate.not_valid_after_utc < now:
        raise SigningError('this certificate has expired')
    usage = extension(x509.KeyUsage)
    constraints = extension(x509.BasicConstraints)
    purposes = [p.dotted_string
                for p in extension(x509.ExtendedKeyUsage) or ()]
    if constraints is not None and constraints.ca or usage is None or \
            not usage.digital_signature or \
            not any(p in PURPOSES for p in purposes) or \
            '2.5.29.37.0' in purposes:      # good for anything: refused
        raise SigningError('this certificate is not made to sign '
                           'documents: C2PA would refuse it')


def import_certificate(data_dir: Path, files: list[bytes],
                       password: str = '') -> Identity:
    """Keep a certificate made elsewhere (see `open_certificate`)."""
    from cryptography import x509
    key, chain = open_certificate(files, password)
    suits(x509.load_pem_x509_certificates(chain)[0])
    algorithm(key)                      # one C2PA accepts
    return _keep(data_dir, key, chain)


def public_certificate(identity_: Identity) -> bytes:
    """What to give to whoever wants to check one's signatures: the
    certificates only, made again one by one, never the key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    return b''.join(
        c.public_bytes(serialization.Encoding.PEM) for c in
        x509.load_pem_x509_certificates(identity_.chain.read_bytes()))


def forget(data_dir: Path) -> None:
    folder = folder_of(data_dir)
    for name in (KEY, CHAIN):
        (folder / name).unlink(missing_ok=True)
    clear_passphrase(folder)


# -- signing for c2patool, the key staying here ----------------------------

def algorithm(key) -> str:
    """The C2PA name of what a key signs with."""
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
    if isinstance(key, ec.EllipticCurvePrivateKey):
        found = {256: 'es256', 384: 'es384', 521: 'es512'}.get(
            key.curve.key_size)
        if found and key.curve.name.startswith('secp') and \
                not key.curve.name.endswith('k1'):
            return found
    elif isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048:
        return 'ps256'
    elif isinstance(key, ed25519.Ed25519PrivateKey):
        return 'ed25519'
    raise SigningError('C2PA does not accept this kind of key')


def raw_signature(key, data: bytes) -> bytes:
    """The signature of `data` as COSE wants it (ECDSA: r then s)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    from cryptography.hazmat.primitives.asymmetric.utils import (
        decode_dss_signature)
    name = algorithm(key)
    if name == 'ed25519':
        return key.sign(data)
    if name == 'ps256':
        return key.sign(data, padding.PSS(
            padding.MGF1(hashes.SHA256()), hashes.SHA256().digest_size),
            hashes.SHA256())
    digest = {'es256': hashes.SHA256, 'es384': hashes.SHA384,
              'es512': hashes.SHA512}[name]()
    r, s = decode_dss_signature(key.sign(data, ec.ECDSA(digest)))
    size = (key.curve.key_size + 7) // 8
    return r.to_bytes(size, 'big') + s.to_bytes(size, 'big')


# What c2patool runs: it knows nothing but the way to Carnet's socket.
_HELPER = '''import socket, sys
info = '--signer-info' in sys.argv
data = b'' if info else sys.stdin.buffer.read()
with socket.socket(socket.AF_UNIX) as link:
    link.connect(sys.argv[1])
    link.sendall((b'I' if info else b'S') + data)
    link.shutdown(socket.SHUT_WR)
    said = b''.join(iter(lambda: link.recv(65536), b''))
if said[:1] != b'+':
    sys.exit(said[1:].decode() or 'Carnet did not answer')
sys.stdout.buffer.write(said[1:])
'''


class Signer:
    """Signs what c2patool asks for, while open: `command` is what it
    runs (`--signer-path`). The socket is in a folder only this user can
    enter, removed when done. `stamp`: the address of a time-stamping
    authority, that c2patool asks to date each signature ('': none)."""

    def __init__(self, key, chain_pem: bytes, stamp: str = ''):
        self.key, self.chain, self.stamp = key, chain_pem, stamp
        self.name = algorithm(key)

    @property
    def info(self) -> bytes:
        said = {'alg': self.name, 'sign_cert': self.chain.decode()}
        if self.stamp:
            said['tsa_url'] = self.stamp
        return json.dumps(said).encode()

    def __enter__(self) -> Signer:
        # c2patool cuts its command at the spaces: a path without any.
        place = os.environ.get('XDG_RUNTIME_DIR', '')
        if not os.path.isdir(place) or ' ' in place:
            place = '/tmp'
        self._folder = tempfile.TemporaryDirectory(prefix='carnet-sign-',
                                                   dir=place)
        folder = Path(self._folder.name)
        (folder / 'signer.py').write_text(_HELPER)
        self._socket = socket.socket(socket.AF_UNIX)
        self._socket.bind(str(folder / 's'))
        self._socket.listen()
        python = sys.executable or '/usr/bin/python3'
        self.command = f'{python} -I {folder}/signer.py {folder}/s'
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        while True:
            try:
                link, _address = self._socket.accept()
            except OSError:
                return                  # closed
            with link:
                try:
                    asked = b''.join(iter(lambda: link.recv(65536), b''))
                    if asked[:1] == b'I':
                        answer = b'+' + self.info
                    elif asked[:1] == b'S' and len(asked) > 1:
                        answer = b'+' + raw_signature(self.key, asked[1:])
                    else:
                        continue
                except Exception as error:  # noqa: BLE001 - told to it
                    answer = b'-' + str(error).encode()
                try:
                    link.sendall(answer)
                except OSError:
                    continue

    def __exit__(self, *_exc) -> None:
        try:                            # wakes the thread waiting in accept
            self._socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._socket.close()
        self._thread.join(5)
        self._folder.cleanup()


# -- what is signed --------------------------------------------------------

def parent_of(source: Path, original: Path | None, sure: int) -> Path:
    """The file a delivered photo is said to come from. `source`: the
    JPEG that is delivered; `original`: the photo of the project it was
    matched with, `sure`: how surely (`delivery.score`)."""
    if original is None or not original.is_file() or sure < SURE or \
            has_manifest(source):
        return source
    return original


def _size(path: Path) -> tuple[int, int]:
    """Width and height, the shorter first (turned upright or not)."""
    import gi
    gi.require_version('GdkPixbuf', '2.0')
    from gi.repository import GdkPixbuf
    _kind, width, height = GdkPixbuf.Pixbuf.get_file_info(str(path))
    return min(width, height), max(width, height)


class Signing:
    """Signs the copies of one delivery, one after another (work
    thread). `originals`: media uuid -> its file in the project. Made in
    the main thread, which may have to open the keyring: raises
    SigningError. `failed`: the copies left unsigned, and why;
    `undated`: how many were signed without the time stamp wanted."""

    def __init__(self, identity_: Identity, models_folder: Path,
                 originals: dict[str, Path | None], stamp: str = ''):
        if identity_.expired:
            raise SigningError(f'the certificate expired on '
                               f'{identity_.expires}')
        self.folder, self.originals = models_folder, originals
        self.failed: list[tuple[str, str]] = []
        self.undated, self._stamp = 0, stamp
        self._signer = Signer(load_key(identity_),
                              identity_.chain.read_bytes(), stamp)
        self._open = False

    def __call__(self, item, copy: Path, fields: Fields | None) -> None:
        """Sign the copy of a `delivery.Delivered`, its metadata
        (`fields`) written in it; None: they could not be."""
        from . import delivery
        try:
            if fields is None:
                raise SigningError('its metadata could not be written')
            if not self._open:
                self._signer.__enter__()
                self._open = True
            original = self.originals.get(item.media.uuid)
            parent = parent_of(item.source, original, delivery.score(
                item.media, delivery.read_exported(item.source)))
            sign(copy, self.folder, self._signer, manifest(
                copy.name, fields, _size(copy) != _size(item.source),
                parent == item.source, source_assertion(parent)), parent)
            if self._stamp and not self._signer.stamp:
                self.undated += 1
        except Exception as error:  # noqa: BLE001 - the photo still goes
            print(f'carnet: {copy.name} not signed: {error}',
                  file=sys.stderr)
            self.failed.append((copy.name, str(error)))

    def close(self) -> None:
        if self._open:
            self._signer.__exit__()
            self._open = False


def metadata_assertion(fields: Fields) -> dict:
    """The metadata as written in the file, in the words of the IPTC
    (`cawg.metadata`): nothing that the file itself does not say."""
    data: dict[str, object] = {
        'dc:description': fields.caption, 'dc:creator':
        [fields.author] if fields.author else [], 'dc:rights': fields.rights,
        'dc:subject': list(fields.tags),
        'photoshop:Headline': fields.headline,
        'photoshop:Credit': fields.credit,
        'photoshop:Source': fields.source, 'photoshop:City': fields.city,
        'photoshop:Country': fields.country,
        'photoshop:DateCreated': fields.created,
        'Iptc4xmpCore:Location': fields.place,
        'Iptc4xmpExt:PersonInImage': list(fields.people)}
    if fields.latitude is not None and fields.longitude is not None:
        data['exif:GPSLatitude'] = xmp_coordinate(fields.latitude, 'N', 'S')
        data['exif:GPSLongitude'] = xmp_coordinate(fields.longitude,
                                                   'E', 'W')
    data = {key: value for key, value in data.items() if value}
    if not data:
        return {}
    spaces = {'dc': 'http://purl.org/dc/elements/1.1/',
              'photoshop': 'http://ns.adobe.com/photoshop/1.0/',
              'exif': 'http://ns.adobe.com/exif/1.0/',
              'Iptc4xmpCore':
              'http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/',
              'Iptc4xmpExt': 'http://iptc.org/std/Iptc4xmpExt/2008-02-29/'}
    used = {key.partition(':')[0] for key in data}
    return {'@context': {name: url for name, url in spaces.items()
                         if name in used}, **data}


def source_assertion(parent: Path) -> dict:
    """The parent told by its content: a manifest only gives the type of
    a file that is not signed. Empty for a signed one, whose manifest
    comes along."""
    if has_manifest(parent):
        return {}
    with open(parent, 'rb') as handle:
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
    return {'name': parent.name, 'sha256': digest}


def manifest(title: str, fields: Fields | None = None,
             resized: bool = False, whole: bool = False,
             source: dict | None = None) -> dict:
    """What c2patool signs. `whole`: Carnet did all that was done since
    the parent. c2patool adds by itself, first, that the parent was
    opened."""
    actions = [{'action': 'c2pa.edited.metadata',
                'description': 'Caption, credit, place and date written '
                               '(IPTC, XMP)'}]
    if resized:
        actions.append({'action': 'c2pa.resized.proportional'})
    assertions = [{'label': 'c2pa.actions.v2', 'created': True,
                   'data': {'actions': actions,
                            'allActionsIncluded': whole}}]
    said = metadata_assertion(fields) if fields is not None else {}
    if said:
        assertions.append({'label': 'cawg.metadata', 'data': said})
    if source:
        assertions.append({'label': SOURCE, 'created': True,
                           'data': source})
    return {'claim_generator_info': [{'name': 'Carnet', 'version': VERSION,
                                      'specVersion': SPEC_VERSION}],
            'title': title, 'assertions': assertions}


# Nothing asked of the network but the time stamp, and no preview of the parent kept: it
# would show what was cropped out of the photo, or blurred in it.
SETTINGS = {'version': 1,
            'verify': {'remote_manifest_fetch': False, 'ocsp_fetch': False,
                       'verify_after_sign': True},
            # The parent, opened, must be said on the same side as the
            # action that names it: by the signer.
            'builder': {'thumbnail': {'enabled': False},
                        'created_assertion_labels': ['c2pa.ingredient']}}


def sign(path: Path, models_folder: Path, signer: Signer, definition: dict,
         parent: Path) -> None:
    """Sign a delivered copy in place; `parent`: see `parent_of`. The
    copy is replaced only by a signed photo. Raises SigningError.

    No time stamp to be had (no network): signed without one, and the
    signer asks for no more, rather than waiting at each photo."""
    tool = program(models_folder)
    if tool is None:
        raise SigningError('c2patool is missing (Preferences › Metadata)')
    if signer.stamp:
        wanted = signer.stamp
        try:
            _sign(tool, path, signer, definition, parent, 30)
            return
        except SigningError as error:
            signer.stamp = ''
            try:
                _sign(tool, path, signer, definition, parent)
            except SigningError:
                signer.stamp = wanted       # it was not the stamp
                raise
            print(f'carnet: no time stamp from {wanted}: {error}',
                  file=sys.stderr)
            return
    _sign(tool, path, signer, definition, parent)


def _sign(tool: Path, path: Path, signer: Signer, definition: dict,
          parent: Path, patience: int = 120) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent,
                                     prefix='.carnet-sign-') as folder:
        said = Path(folder) / 'manifest.json'
        said.write_text(json.dumps(definition))
        settings = Path(folder) / 'settings.json'
        settings.write_text(json.dumps(SETTINGS))
        signed = Path(folder) / path.name
        command = [str(tool), str(path), '--settings', str(settings),
                   '-m', str(said), '-p', str(parent),
                   '--signer-path', signer.command, '-o', str(signed), '-f']
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True,
                                    timeout=patience)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SigningError(str(error)) from error
        if result.returncode != 0 or not signed.is_file():
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise SigningError(detail[-1] if detail else 'c2patool failed')
        if not has_manifest(signed):
            raise SigningError('c2patool left the photo unsigned')
        os.replace(signed, path)
