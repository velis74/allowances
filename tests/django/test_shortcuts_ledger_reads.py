"""
The ``transactions_for_wallet``, ``transactions_for_subject`` and ``is_reversed`` shortcuts take model instances,
once per flavour (``dj``).
"""

from decimal import Decimal

import pytest

from django.contrib.auth.models import User

from allowances.types import TransactionKind, WalletSpec, WalletType


@pytest.fixture
def club():
    return User.objects.create(username="club")


@pytest.fixture
def member():
    return User.objects.create(username="member")


def _opened(dj, subject, balance):
    return dj.open_wallet(subject, WalletSpec(WalletType.CONSUMABLE, "credits", Decimal(balance)), source="budget")


def test_shortcuts_read_a_reversed_transfer_by_wallet_row_and_by_subject_instance(dj, club, member):
    funds, own = _opened(dj, club, "0"), _opened(dj, member, "100")
    kept = dj.transfer(own, funds, "10", actor=member)
    taken_back = dj.transfer(own, funds, "4", actor=member)
    dj.unfulfill(taken_back.guid, actor=member)

    by_wallet = dj.transactions_for_wallet(funds)
    by_subject = dj.transactions_for_subject(club, kinds=[TransactionKind.TRANSFER])

    assert [(t.kind, t.amount) for t in by_wallet] == [
        (TransactionKind.TRANSFER, Decimal("10")),
        (TransactionKind.TRANSFER, Decimal("4")),
        (TransactionKind.STORNO, Decimal("-4")),
    ]
    assert by_wallet[1].reversed_by_id == by_wallet[2].id
    assert [(t.amount, t.reversed_by_id is not None) for t in by_subject] == [
        (Decimal("10"), False),
        (Decimal("4"), True),
    ]
    assert dj.is_reversed(kept.guid) is False
    assert dj.is_reversed(taken_back.guid, lock=True) is True
