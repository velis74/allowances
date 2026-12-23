"""
Names of the ``AllowancesLock`` rows. Shared by the Django and adorm stores, so both lock the same row; imports no
Django module.
"""

from __future__ import annotations

import hashlib

from allowances.types import SubjectRef

#: Name of the ``AllowancesLock`` row of the store-wide membership lock (``Store.lock_memberships``).
MEMBERSHIP_LOCK_NAME = "membership"

#: Length of the ``AllowancesLock.name`` column (``allowances_django.models.NAME_MAX_LENGTH``).
LOCK_NAME_MAX_LENGTH = 100


def _scoped_name(prefix: str, subject: SubjectRef) -> str:
    name = f"{prefix}:{subject}"
    if len(name) <= LOCK_NAME_MAX_LENGTH:
        return name
    return f"{prefix}:{hashlib.sha256(name.encode()).hexdigest()}"


def subject_lock_name(subject: SubjectRef) -> str:
    """
    Name of the ``AllowancesLock`` row of ``subject``: ``"subject:<type>:<id>"``, or ``"subject:"`` and the SHA-256 of
    that name when it is longer than the column.
    """
    return _scoped_name("subject", subject)


def memberships_lock_name(subject: SubjectRef) -> str:
    """
    Name of the ``AllowancesLock`` row of the memberships of ``subject``: ``"memberships:<type>:<id>"``, or
    ``"memberships:"`` and the SHA-256 of that name when it is longer than the column.
    """
    return _scoped_name("memberships", subject)
