# provenance.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Signing the delivered photos (C2PA): a chain of provenance from the
camera to the photographer.

A camera signs its RAW; the JPEG developed from it is a new file, which
the camera's signature cannot cover. At delivery, once the caption is
written, Carnet signs the copy with the photographer's certificate:
the RAW is its "ingredient" (its own manifest, the camera's, comes along
and stays verifiable), the actions say what was done (developed,
resized), the author is named. A verifier shows: taken with that camera,
developed by that photographer.

The certificate is the photographer's: one from an authority of the
C2PA trust lists, or one Carnet makes (a root of one's own and a signing
certificate under it: the chain holds, the signer is shown as not in a
trust list). Kept in Carnet's data folder of this computer only (the key
readable by its owner only), never synchronised. Signing is done by
c2patool (see `credentials`). This module does not import GTK.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .credentials import program

FOLDER = 'signing'
KEY = 'signing-key.pem'
CHAIN = 'signing-chain.pem'


class SigningError(Exception):
    """No certificate, no c2patool, or the signing failed."""


@dataclass
class Identity:
    key: Path
    chain: Path
    name: str = ''              # whom the certificate names
    expires: str = ''           # ISO date


def folder_of(data_dir: Path) -> Path:
    return Path(data_dir) / FOLDER


def identity(data_dir: Path) -> Identity | None:
    """The certificate of this computer, if there is one."""
    folder = folder_of(data_dir)
    key, chain = folder / KEY, folder / CHAIN
    if not key.is_file() or not chain.is_file():
        return None
    name, expires = '', ''
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        first = x509.load_pem_x509_certificates(chain.read_bytes())[0]
        names = first.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        name = names[0].value if names else ''
        expires = first.not_valid_after_utc.date().isoformat()
    except (ImportError, ValueError, IndexError):
        pass
    return Identity(key, chain, str(name), expires)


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
        x509.NameAttribute(NameOID.COMMON_NAME, f'{name} (Carnet root)'),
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
    folder = folder_of(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    _write_private(folder / KEY, key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    (folder / CHAIN).write_bytes(
        leaf.public_bytes(serialization.Encoding.PEM)
        + root.public_bytes(serialization.Encoding.PEM))
    return identity(data_dir)


def import_certificate(data_dir: Path, key_pem: bytes,
                       chain_pem: bytes) -> Identity:
    """Keep a certificate given by an authority (its chain, the signing
    certificate first, and its private key, both PEM)."""
    if b'PRIVATE KEY' not in key_pem or b'CERTIFICATE' not in chain_pem:
        raise SigningError('a PEM private key and a PEM certificate chain '
                           'are needed')
    folder = folder_of(data_dir)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    _write_private(folder / KEY, key_pem)
    (folder / CHAIN).write_bytes(chain_pem)
    return identity(data_dir)


def forget(data_dir: Path) -> None:
    for name in (KEY, CHAIN):
        (folder_of(data_dir) / name).unlink(missing_ok=True)


def manifest(identity_: Identity, title: str, author: str,
             resized: bool = False, parent: bool = False) -> dict:
    """What c2patool signs: who, what was done."""
    # With a parent, c2patool says itself that it was opened (linked to
    # the ingredient: one written here would not be).
    actions = []
    actions.append({'action': 'c2pa.edited',
                    'description': 'developed, captioned (IPTC/XMP)'})
    if resized:
        actions.append({'action': 'c2pa.resized'})
    assertions = [{'label': 'c2pa.actions', 'data': {'actions': actions}}]
    if author:
        assertions.append({
            'label': 'stds.schema-org.CreativeWork',
            'data': {'@context': 'https://schema.org',
                     '@type': 'CreativeWork',
                     'author': [{'@type': 'Person', 'name': author}]}})
    return {'claim_generator_info': [{'name': 'Carnet', 'version': '0.1'}],
            'title': title, 'alg': 'es256',
            'private_key': str(identity_.key),
            'sign_cert': str(identity_.chain),
            'assertions': assertions}


def sign(path: Path, models_folder: Path, identity_: Identity, author: str,
         parent: Path | None = None, resized: bool = False) -> None:
    """Sign a delivered copy in place; `parent`: the RAW it was
    developed from (its own credentials come along). Raises
    SigningError."""
    tool = program(models_folder)
    if tool is None:
        raise SigningError('c2patool is missing (Preferences › Metadata)')
    with tempfile.TemporaryDirectory(dir=path.parent,
                                     prefix='.carnet-sign-') as folder:
        definition = Path(folder) / 'manifest.json'
        definition.write_text(json.dumps(manifest(
            identity_, path.name, author, resized,
            parent is not None and parent.is_file())))
        signed = Path(folder) / path.name
        command = [str(tool), str(path), '-m', str(definition),
                   '-o', str(signed), '-f']
        if parent is not None and parent.is_file():
            command += ['-p', str(parent)]
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True,
                                    timeout=120)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SigningError(str(error)) from error
        if result.returncode != 0 or not signed.is_file():
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise SigningError(detail[-1] if detail else 'c2patool failed')
        os.replace(signed, path)
