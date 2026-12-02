# lock.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The password that locks Carnet (stored as a scrypt hash, never as is).

Locking hides the windows until the password is typed: it keeps people
who use the computer out of Carnet. It does not encrypt the data on the
disk; full-disk encryption does that. This module does not import GTK.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

N, R, P = 2 ** 14, 8, 1
MINIMUM_LENGTH = 6


def hash_password(password: str) -> str:
    """'scrypt$N$r$p$salt$hash' of a password (salted, slow to guess)."""
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P,
                            dklen=32)
    encode = base64.b64encode
    return (f'scrypt${N}${R}${P}${encode(salt).decode()}$'
            f'{encode(digest).decode()}')


def check_password(password: str, stored: str) -> bool:
    """Whether `password` is the one `stored` was made from."""
    try:
        name, n, r, p, salt, digest = stored.split('$')
        if name != 'scrypt':
            return False
        found = hashlib.scrypt(password.encode(),
                               salt=base64.b64decode(salt), n=int(n),
                               r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(found, base64.b64decode(digest))


def wait_after(failures: int) -> int:
    """Seconds to wait before the next try, growing after 5 failures."""
    return 0 if failures < 5 else min(300, 2 ** (failures - 4))
