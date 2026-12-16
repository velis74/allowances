"""``transactions_for_wallet``, ``transactions_for_subject`` and ``is_reversed``: the ledger as an application reads it."""

import uuid

from datetime import timedelta
from decimal import Decimal

import pytest

import allowances
import allowances.sync

from allowances.backends import MemoryStore
from allowances.errors import RecordNotFoundError, UnsupportedOperationError
from allowances.types import SubjectRef, TransactionKind
from allowances.windows import utcnow
from tests.api import (
    add_member,
    archive_expired_wallets,
    credit,
    fulfill,
    is_reversed,
    reassign_subject,
    transactions_for_subject,
    transactions_for_wallet,
    transfer,
    unfulfill,
)
from tests.conftest import open_wallet

TEAM = SubjectRef("auth.group", 7)


async def test_a_reversed_entry_and_its_storno_name_each_other(store, alice, provider):
    wallet = await open_wallet(store, alice, balance="10")
    kept = await fulfill(store, "send_email", 1, {"device": alice}, provider)
    reversed_ = await fulfill(store, "send_email", 3, {"device": alice}, provider)

    await unfulfill(store, reversed_.guid)

    entries = await transactions_for_wallet(store, wallet.id)
    assert [(t.kind, t.amount) for t in entries] == [
        (TransactionKind.CONSUMPTION, Decimal("-1")),
        (TransactionKind.CONSUMPTION, Decimal("-3")),
        (TransactionKind.STORNO, Decimal("3")),
    ]
    unreversed, original, storno = entries
    assert unreversed.id == kept.transactions[0].id
    assert (unreversed.storno_of_id, unreversed.reversed_by_id) == (None, None)
    assert (original.storno_of_id, original.reversed_by_id) == (None, storno.id)
    assert (storno.storno_of_id, storno.reversed_by_id) == (original.id, None)


async def test_an_entry_names_its_storno_also_when_the_storno_is_outside_the_interval(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="10")
    spent = await fulfill(store, "send_email", 3, {"device": alice}, provider, at=now)
    await unfulfill(store, spent.guid, at=now + timedelta(hours=2))

    entries = await transactions_for_wallet(store, wallet.id, until=now + timedelta(hours=1))

    assert [(t.kind, t.reversed_by_id is not None) for t in entries] == [(TransactionKind.CONSUMPTION, True)]


async def test_since_and_until_bound_the_entries_inclusively(store, alice):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="10")
    for hours in range(4):
        await credit(store, wallet.id, hours + 1, at=now + timedelta(hours=hours))

    def amounts(entries):
        return [t.amount for t in entries]

    assert amounts(await transactions_for_wallet(store, wallet.id, since=now + timedelta(hours=1))) == [2, 3, 4]
    assert amounts(await transactions_for_wallet(store, wallet.id, until=now + timedelta(hours=2))) == [1, 2, 3]
    assert amounts(
        await transactions_for_wallet(store, wallet.id, since=now + timedelta(hours=1), until=now + timedelta(hours=2))
    ) == [2, 3]


async def test_an_archived_or_unknown_wallet_has_no_entries(store, alice):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="10", valid_until=now + timedelta(days=1))
    await credit(store, wallet.id, "5", at=now)
    assert await archive_expired_wallets(store, at=now + timedelta(days=2)) == 1

    assert await transactions_for_wallet(store, wallet.id) == []
    assert await transactions_for_wallet(store, 987654) == []


async def test_a_subject_s_entries_span_its_wallets_in_booking_order(store, alice, bob):
    now = utcnow()
    first = await open_wallet(store, alice, balance="0")
    expired = await open_wallet(store, alice, balance="0", currency="sms", valid_until=now + timedelta(hours=3))
    foreign = await open_wallet(store, bob, balance="0")
    await credit(store, expired.id, "2", at=now + timedelta(hours=2))
    await credit(store, first.id, "1", at=now + timedelta(hours=1))
    await credit(store, foreign.id, "9", at=now + timedelta(hours=1))
    await credit(store, first.id, "3", at=now + timedelta(hours=4))

    entries = await transactions_for_subject(store, alice)

    assert [(t.wallet_id, t.amount) for t in entries] == [
        (first.id, Decimal("1")),
        (expired.id, Decimal("2")),
        (first.id, Decimal("3")),
    ]
    assert [t.amount for t in await transactions_for_subject(store, alice, since=now + timedelta(hours=2))] == [2, 3]
    assert [t.amount for t in await transactions_for_subject(store, alice, until=now + timedelta(hours=2))] == [1, 2]


async def test_a_group_s_wallets_are_not_its_member_s(store, alice):
    await add_member(store, alice, TEAM)
    team_wallet = await open_wallet(store, TEAM, balance="0")
    await credit(store, team_wallet.id, "5")

    assert await transactions_for_subject(store, alice) == []
    assert [t.amount for t in await transactions_for_subject(store, TEAM)] == [Decimal("5")]


async def test_kinds_limits_the_entries_and_a_reversed_transfer_leg_names_its_storno(store, alice, bob):
    club = await open_wallet(store, alice, balance="0")
    member = await open_wallet(store, bob, balance="100")
    kept = await transfer(store, member.id, club.id, "10", actor=bob)
    taken_back = await transfer(store, member.id, club.id, "4", actor=bob)
    await credit(store, club.id, "1")
    await unfulfill(store, taken_back.guid)

    legs = await transactions_for_subject(store, alice, kinds=[TransactionKind.TRANSFER])

    assert [(t.record_guid, t.amount, t.reversed_by_id is not None) for t in legs] == [
        (kept.guid, Decimal("10"), False),
        (taken_back.guid, Decimal("4"), True),
    ]
    stornos = await transactions_for_subject(store, alice, kinds=["storno"])
    assert [(t.amount, t.id) for t in stornos] == [(Decimal("-4"), legs[1].reversed_by_id)]


async def test_a_record_is_reversed_once_every_entry_has_its_storno(store, alice, provider):
    await open_wallet(store, alice, balance="10")
    guid = uuid.uuid4()
    await fulfill(store, "send_email", 3, {"device": alice}, provider, guid=guid)
    assert await is_reversed(store, guid) is False

    await unfulfill(store, guid)
    assert await is_reversed(store, guid) is True

    await fulfill(store, "send_email", 2, {"device": alice}, provider, guid=guid)
    assert await is_reversed(store, guid) is False


async def test_an_unreversed_entry_of_an_archived_wallet_keeps_its_record_unreversed(store, alice, bob, provider):
    await open_wallet(store, alice, balance="3")
    drained = await fulfill(store, "send_email", 3, {"device": alice}, provider)
    await open_wallet(store, bob, balance="10", source="credits")
    await open_wallet(store, alice, balance="10", source="credits")
    consolidated = await fulfill(store, "send_email", 4, {"device": alice}, provider)
    await reassign_subject(store, alice, bob, consolidate=True)

    assert await transactions_for_subject(store, alice) == []
    assert await is_reversed(store, drained.guid) is False
    assert await is_reversed(store, consolidated.guid) is False


async def test_a_reversal_counts_after_its_wallet_is_archived(store, alice, provider):
    now = utcnow()
    await open_wallet(store, alice, balance="10", valid_until=now + timedelta(days=1))
    spent = await fulfill(store, "send_email", 3, {"device": alice}, provider, at=now)
    await unfulfill(store, spent.guid, at=now)
    assert await archive_expired_wallets(store, at=now + timedelta(days=2)) == 1

    assert await is_reversed(store, spent.guid) is True


async def test_a_record_without_entries_counts_as_reversed(store):
    record = await store.get_or_create_record()

    assert await is_reversed(store, record.guid) is True


async def test_an_unknown_record_raises_record_not_found(store):
    with pytest.raises(RecordNotFoundError):
        await is_reversed(store, uuid.uuid4())


async def test_a_locked_check_lets_the_caller_reverse_in_the_same_unit_of_work(store, alice, provider):
    wallet = await open_wallet(store, alice, balance="10")
    spent = await fulfill(store, "send_email", 3, {"device": alice}, provider)

    async with store.unit_of_work():
        if not await is_reversed(store, spent.guid, lock=True):
            await unfulfill(store, spent.guid)

    assert await is_reversed(store, spent.guid) is True
    assert (await store.get_wallet(wallet.id)).balance == Decimal("10")


class _StoreWithout:
    """A store that implements every method of the port but the optional ones named in ``missing``."""

    def __init__(self, store, *missing):
        self._store = store
        self._missing = missing

    def __getattr__(self, name):
        if name in self._missing:
            raise AttributeError(name)
        return getattr(self._store, name)


async def test_a_store_without_a_subject_read_gives_the_same_entries_wallet_by_wallet(alice, bob):
    store = MemoryStore()
    now = utcnow()
    first = await open_wallet(store, alice, balance="0")
    second = await open_wallet(store, alice, balance="0", currency="sms")
    foreign = await open_wallet(store, bob, balance="0")
    await credit(store, second.id, "2", at=now + timedelta(hours=2))
    await credit(store, first.id, "1", at=now + timedelta(hours=1))
    await credit(store, foreign.id, "9", at=now + timedelta(hours=1))
    third = await open_wallet(store, alice, balance="0")
    await transfer(store, first.id, third.id, "1", at=now + timedelta(hours=3))

    custom = _StoreWithout(store, "transactions_for_subject")
    for kwargs in ({}, {"kinds": ["transfer"]}, {"since": now + timedelta(hours=2)}):
        assert await allowances.transactions_for_subject(custom, alice, **kwargs) == (
            await allowances.transactions_for_subject(store, alice, **kwargs)
        )


async def test_a_store_without_subject_reads_raises_unsupported_operation(alice):
    store = _StoreWithout(MemoryStore(), "transactions_for_subject", "subject_wallet_ids")
    with pytest.raises(UnsupportedOperationError):
        await allowances.transactions_for_subject(store, alice)


def test_a_store_without_subject_reads_raises_unsupported_operation_through_the_sync_api(alice):
    store = _StoreWithout(MemoryStore(), "transactions_for_subject", "subject_wallet_ids")
    with pytest.raises(UnsupportedOperationError):
        allowances.sync.transactions_for_subject(store, alice)


async def test_is_reversed_on_a_store_without_archived_reads_raises_unsupported_operation(alice, provider):
    store = MemoryStore()
    await open_wallet(store, alice, balance="10")
    spent = await fulfill(store, "send_email", 3, {"device": alice}, provider)

    with pytest.raises(UnsupportedOperationError):
        await allowances.is_reversed(_StoreWithout(store, "has_unreversed_archived_entries"), spent.guid)
