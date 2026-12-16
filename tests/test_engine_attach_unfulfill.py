"""``attach`` and ``unfulfill``: linking a fulfilment to its object, and reversing one."""

import uuid

from datetime import timedelta
from decimal import Decimal

import pytest

import allowances

from allowances.backends import MemoryStore
from allowances.errors import RecordNotFoundError, UnsupportedOperationError
from allowances.types import ObjectRef, TransactionKind
from allowances.windows import utcnow
from tests.api import archive_expired_wallets, attach, fulfill, is_reversed, unfulfill
from tests.conftest import open_wallet
from tests.helpers import (
    archived_transaction_amounts,
    archived_wallet_balance,
    archived_wallet_ids,
    StoreWithout,
    transaction_count,
    transactions_for_wallet,
)

EMAIL = ObjectRef("mail.message", 1001)
OTHER_EMAIL = ObjectRef("mail.message", 2002)


async def test_attach_marks_every_transaction_under_the_guid(store, alice, provider):
    await open_wallet(store, alice, balance="10")
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider)

    await attach(store, result.guid, EMAIL)

    attached = await store.transactions_for_record(record_guid=result.guid)
    assert [t.obj for t in attached] == [EMAIL]


async def test_attach_spans_several_fulfill_calls_sharing_one_guid(store, alice, provider):
    await open_wallet(store, alice, balance="100")
    guid = uuid.uuid4()
    await fulfill(store, "send_email", 2, {"device": alice}, provider, guid=guid)
    await fulfill(store, "send_email", 3, {"device": alice}, provider, guid=guid)

    await attach(store, guid, EMAIL)

    assert all(t.obj == EMAIL for t in await store.transactions_for_record(record_guid=guid))


async def test_attach_leaves_already_attached_transactions_alone(store, alice, provider):
    await open_wallet(store, alice, balance="10")
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider)
    await attach(store, result.guid, EMAIL)

    await attach(store, result.guid, OTHER_EMAIL)

    assert [t.obj for t in await store.transactions_for_record(record_guid=result.guid)] == [EMAIL]


async def test_attach_on_an_unknown_guid_raises(store):
    with pytest.raises(RecordNotFoundError):
        await attach(store, uuid.uuid4(), EMAIL)


async def test_unfulfill_gives_the_balance_back(store, alice, provider):
    wallet = await open_wallet(store, alice, balance="10")
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider)
    assert (await store.get_wallet(wallet.id)).balance == Decimal("7")

    await unfulfill(store, result.guid)

    assert (await store.get_wallet(wallet.id)).balance == Decimal("10")
    storno = [t for t in await transactions_for_wallet(store, wallet.id) if t.kind == TransactionKind.STORNO]
    assert len(storno) == 1
    assert storno[0].storno_of_id == result.transactions[0].id
    assert storno[0].amount == Decimal("3")


async def test_unfulfill_keeps_the_original_entry_rather_than_deleting_it(store, alice, provider):
    wallet = await open_wallet(store, alice, balance="10")
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider)

    await unfulfill(store, result.guid)

    kinds = sorted(str(t.kind) for t in await transactions_for_wallet(store, wallet.id))
    assert kinds == ["consumption", "storno"]


async def test_unfulfill_is_idempotent(store, alice, provider):
    wallet = await open_wallet(store, alice, balance="10")
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider)

    await unfulfill(store, result.guid)
    await unfulfill(store, result.guid)

    assert (await store.get_wallet(wallet.id)).balance == Decimal("10")
    storno = [t for t in await transactions_for_wallet(store, wallet.id) if t.kind == TransactionKind.STORNO]
    assert len(storno) == 1


async def test_unfulfill_reverses_every_wallet_a_request_touched(store, alice, bob):
    from tests.conftest import CREDITS, provider_with

    first = await open_wallet(store, alice, balance="2", overdraft_limit=Decimal("0"))
    second = await open_wallet(store, bob, balance="5")
    provider = provider_with(
        features={
            "send_email": {
                "consumable": {"currencies": ["credits"]},
                "subjects": {"device", "team"},
                "fulfillment_order": [("consumable", "device"), ("consumable", "team")],
            }
        },
        currencies=CREDITS,
    )
    result = await fulfill(store, "send_email", 4, {"device": alice, "team": bob}, provider)

    await unfulfill(store, result.guid)

    assert (await store.get_wallet(first.id)).balance == Decimal("2")
    assert (await store.get_wallet(second.id)).balance == Decimal("5")


async def test_unfulfill_on_an_unknown_guid_raises(store):
    with pytest.raises(RecordNotFoundError):
        await unfulfill(store, uuid.uuid4())


async def test_unfulfill_restores_an_archived_wallet_that_is_still_valid_with_the_refund(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="3", valid_until=now + timedelta(days=60), source="pack")
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider, at=now)
    assert await archive_expired_wallets(store, at=now + timedelta(days=40)) == 1

    await unfulfill(store, result.guid, at=now + timedelta(days=41))
    await unfulfill(store, result.guid, at=now + timedelta(days=42))

    assert (await store.get_wallet(wallet.id)).balance == Decimal("3")
    assert await archived_wallet_ids(store) == []
    assert [(t.kind, t.amount) for t in await transactions_for_wallet(store, wallet.id)] == [
        (TransactionKind.CONSUMPTION, Decimal("-3")),
        (TransactionKind.STORNO, Decimal("3")),
    ]
    assert (await fulfill(store, "send_email", 3, {"device": alice}, provider, at=now + timedelta(days=43))).satisfied


async def test_unfulfill_writes_the_storno_of_an_expired_archived_wallet_into_the_archive(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="10", valid_until=now + timedelta(days=1))
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider, at=now)
    assert await archive_expired_wallets(store, at=now + timedelta(days=2)) == 1

    await unfulfill(store, result.guid, at=now + timedelta(days=2))

    assert await store.get_wallet(wallet.id) is None
    assert await archived_wallet_ids(store) == [wallet.id]
    assert await archived_wallet_balance(store, wallet.id) == Decimal("10")
    assert sorted(await archived_transaction_amounts(store, wallet.id)) == [Decimal("-3"), Decimal("3")]
    assert await is_reversed(store, result.guid) is True
    await unfulfill(store, result.guid, at=now + timedelta(days=3))
    assert len(await archived_transaction_amounts(store, wallet.id)) == 2


async def test_unfulfill_of_an_archived_entry_on_a_store_that_cannot_restore_raises_and_writes_nothing(alice, provider):
    store = MemoryStore()
    now = utcnow()
    live = await open_wallet(store, alice, balance="10")
    drained = await open_wallet(store, alice, balance="2", valid_until=now + timedelta(days=1))
    result = await fulfill(store, "send_email", 5, {"device": alice}, provider, at=now)
    assert await archive_expired_wallets(store, at=now + timedelta(days=2)) == 1

    with pytest.raises(UnsupportedOperationError):
        await allowances.unfulfill(StoreWithout(store, "restore_wallet"), result.guid)

    assert (await store.get_wallet(live.id)).balance == Decimal("7")
    assert await archived_wallet_ids(store) == [drained.id]
    assert await transaction_count(store) == 1
