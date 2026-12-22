# credentials.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Content credentials (C2PA): who signed a photo or a video, with what,
and whether it was changed since.

Recent cameras (Leica, Sony, Nikon…) and some programs sign what they
make with a C2PA manifest, kept inside the file (a JUMBF box) or beside
it (name.c2pa). Carnet notices one by itself, reading a few bytes; to
check it — the signature, the certificate, the hash of the picture — it
runs c2patool (contentauth/c2pa-rs, MIT/Apache), downloaded into the
models' folder like the other tools, or `CARNET_C2PATOOL`. Nothing is
sent anywhere. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .transcription import Model

VERSION = 'v0.27.23'
FOLDER = 'c2patool'                 # in the models' folder
GZIP = b'\x1f\x8b'
_ARCHIVES = {'x86_64': 11_366_973}
# What the release publishes; an archive that differs is never run.
SHA256 = '7b8a09f85eeb4c8fe96ce00ffb6985209ebbb05fc39d6c13224a8b33547ba2a4'
EDGE = 4 * 1024 * 1024              # bytes read at each end of a file
# A C2PA manifest store inside a file: a JUMBF description box whose
# type (a UUID) starts with the bytes "c2pa".
_MARK = b'jumdc2pa'

# A photo may name a server where its credentials would be: never asked.
OFFLINE = {'version': 1, 'verify': {'remote_manifest_fetch': False,
                                    'ocsp_fetch': False}}
# The authorities of C2PA's lists, that make a signer known.
TRUST = Path(__file__).with_name('c2pa-trust.pem')

# Trusted: intact, signed by a certificate of a trust list; intact:
# unchanged since it was signed, the signer not checked; invalid: changed
# since, or a broken signature.
TRUSTED, INTACT, INVALID = 'trusted', 'intact', 'invalid'


def tool_model() -> Model | None:
    """c2patool's archive for this computer (None: not published)."""
    machine = platform.machine().lower()
    size = _ARCHIVES.get(machine)
    if size is None:
        return None
    name = f'c2patool-{VERSION}-{machine}-unknown-linux-gnu.tar.gz'
    return Model(name, 'c2patool', size,
                 'https://github.com/contentauth/c2pa-rs/releases/download/'
                 f'c2patool-{VERSION}/{name}', GZIP)


def unpack(folder: Path, archive: Path) -> None:
    with open(archive, 'rb') as handle:
        found = hashlib.file_digest(handle, 'sha256').hexdigest()
    if found != SHA256:
        archive.unlink(missing_ok=True)
        raise OSError('this is not the expected c2patool')
    target = Path(folder) / FOLDER
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, 'r:gz') as tar:
        tar.extractall(target, filter='data')
    archive.unlink(missing_ok=True)


def program(folder: Path) -> Path | None:
    """c2patool: CARNET_C2PATOOL, the one Carnet downloaded, or one
    installed."""
    override = os.environ.get('CARNET_C2PATOOL')
    if override:
        return Path(override) if os.access(override, os.X_OK) else None
    for found in sorted((Path(folder) / FOLDER).rglob('c2patool')):
        if found.is_file() and os.access(found, os.X_OK):
            return found
    found = shutil.which('c2patool')
    return Path(found) if found else None


def sidecar(path: Path) -> Path:
    return path.with_suffix('.c2pa')


def has_manifest(path: Path) -> bool:
    """Whether a file carries content credentials (or has them beside
    it): a JUMBF box of type c2pa near its start or its end."""
    if sidecar(path).is_file():
        return True
    try:
        size = path.stat().st_size
        with open(path, 'rb') as handle:
            parts = [handle.read(EDGE)]
            if size > 2 * EDGE:
                handle.seek(size - EDGE)
                parts.append(handle.read(EDGE))
    except OSError:
        return False
    return any(_MARK in part for part in parts)


@dataclass
class Credentials:
    """What a manifest says, and whether it holds."""

    state: str                  # TRUSTED, INTACT or INVALID
    issuer: str = ''            # who signed (the certificate's owner)
    signed_at: str = ''         # when (ISO), if said
    generator: str = ''         # the camera or program that signed
    actions: list[str] = field(default_factory=list)   # created, edited…
    problems: list[str] = field(default_factory=list)  # why not valid


def parse_report(text: str) -> Credentials | None:
    """c2patool's JSON report -> Credentials (None: no manifest)."""
    try:
        report = json.loads(text)
    except ValueError:
        return None
    if not isinstance(report, dict):
        return None
    manifests = report.get('manifests') or {}
    active = manifests.get(report.get('active_manifest') or '') or (
        next(iter(manifests.values())) if manifests else None)
    if not isinstance(active, dict):
        return None
    signature = active.get('signature_info') or {}
    generator = active.get('claim_generator') or ''
    info = active.get('claim_generator_info')
    if not generator and isinstance(info, list) and info:
        generator = ' '.join(str(info[0].get(k, ''))
                             for k in ('name', 'version')).strip()
    actions = []
    for assertion in active.get('assertions') or []:
        if str(assertion.get('label', '')).startswith('c2pa.actions'):
            for action in (assertion.get('data') or {}).get('actions', []):
                name = str(action.get('action', ''))
                name = name.removeprefix('c2pa.')
                if name and name not in actions:
                    actions.append(name)
    statuses = list(report.get('validation_status') or [])
    results = report.get('validation_results') or {}
    active_results = results.get('activeManifest') or {}
    statuses += list(active_results.get('failure') or [])
    problems = list(dict.fromkeys(  # c2patool says some of them twice
        str(s['code']) for s in statuses
        if isinstance(s, dict) and s.get('code')))
    serious = [code for code in problems
               if not code.startswith('signingCredential.untrusted')]
    said = str(report.get('validation_state', '')).lower()
    if said == 'invalid' or serious:
        state = INVALID
    elif said == 'trusted':
        state = TRUSTED
    else:
        state = INTACT
    return Credentials(state, str(signature.get('issuer', '')),
                       str(signature.get('time', '')), generator, actions,
                       problems)


def checking() -> dict:
    """c2patool's settings to check a file: offline, with the
    authorities C2PA trusts."""
    try:
        return OFFLINE | {'trust': {'trust_anchors': TRUST.read_text()}}
    except OSError:
        return OFFLINE              # every signer is then unknown


def check(path: Path, folder: Path) -> Credentials | None:
    """Check the credentials of a file with c2patool (None: none, or
    the tool is missing)."""
    tool = program(folder)
    if tool is None or not has_manifest(path):
        return None
    try:
        with tempfile.TemporaryDirectory(prefix='carnet-c2pa-') as aside:
            settings = Path(aside) / 'settings.json'
            settings.write_text(json.dumps(checking()))
            result = subprocess.run(
                [str(tool), str(path), '--settings', str(settings)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_report(result.stdout)
