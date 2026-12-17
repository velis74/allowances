"""``acquire_wallet``: a subject's wallet of one kind and source, opened on first use."""

from datetime import timedelta
from decimal import Decimal

import pytest

from allowances.backends import MemoryStore
from allowances.types import WalletSpec, WalletType
from allowances.windows import utcnow
from tests.api import acquire_wallet, credit, raw, transfer
from tests.conftest import open_wallet
from tests.helpers import wallets_for_subject

SPEC = WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("0"), overdraft_limit=Decimal("0"))


async def test_the_first_call_opens_the_wallet_and_later_calls_return_it(store, alice):
    opened = await acquire_wallet(store, alice, SPEC, source="credits")
    await credit(store, opened.id, Decimal("5"))

    again = await acquire_wallet(
        store, alice, WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("9")), source="credits"
    )

    assert (opened.subject, opened.source, opened.overdraft_limit, opened.balance) == (
        alice,
        "credits",
        Decimal("0"),
        Decimal("0"),
    )
    assert (again.id, again.balance) == (opened.id, Decimal("5"))
    assert [w.id for w in await wallets_for_subject(raw(store), alice)] == [opened.id]


async def test_the_oldest_wallet_of_the_kind_and_source_valid_now_is_returned(store, alice, bob):
    now = utcnow()
    await open_wallet(store, alice, balance="1", source="credits", valid_until=now)
    await open_wallet(store, alice, balance="2", source="budget")
    await open_wallet(store, alice, balance="3", source="credits", currency="eur")
    await open_wallet(store, alice, balance="4", source="credits", wallet_type=WalletType.GRANT)
    await open_wallet(store, bob, balance="5", source="credits")
    oldest = await open_wallet(store, alice, balance="6", source="credits")
    await open_wallet(store, alice, balance="7", source="credits")

    assert (await acquire_wallet(store, alice, SPEC, source="credits")).id == oldest.id


async def test_a_spec_that_has_expired_raises_and_opens_nothing(store, alice):
    expired = WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("0"), valid_until=utcnow() - timedelta(days=1))

    with pytest.raises(ValueError):
        await acquire_wallet(store, alice, expired, source="credits")

    assert await wallets_for_subject(raw(store), alice) == []


async def test_a_wallet_acquired_in_a_unit_of_work_is_funded_in_it(store, alice, bob):
    source = await open_wallet(store, alice, balance="15", source="credits")

    async with store.unit_of_work():
        target = await acquire_wallet(store, bob, SPEC, source="credits")
        await transfer(store, source.id, target.id, "10")

    assert [(w.id, w.balance) for w in await wallets_for_subject(raw(store), bob)] == [(target.id, Decimal("10"))]


class _StoreWithoutLockSubject:
    """A store that implements every method of the port but the optional ``lock_subject``."""

    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        if name == "lock_subject":
            raise AttributeError(name)
        return getattr(self._store, name)


async def test_a_store_without_lock_subject_serves_acquire_wallet(alice):
    store = _StoreWithoutLockSubject(MemoryStore())

    opened = await acquire_wallet(store, alice, SPEC, source="credits")

    assert (await acquire_wallet(store, alice, SPEC, source="credits")).id == opened.id
