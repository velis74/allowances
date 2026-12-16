"""
Reversals that restore archived wallets alongside other reversals, archival, fulfilment and merges: every entry gets
exactly one storno, nothing deadlocks, and a merge reaches a wallet restored meanwhile. A hook around one store method
holds an operation at the step where the other one has to run. Each test runs once per store that keeps its data in
the database (``store_factory``).
"""

import asyncio

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from django.db import connection

from allowances.types import SubjectRef
from allowances_django.models import Wallet
from tests.api import archive_expired_wallets, fulfill, is_reversed, reassign_subject, unfulfill
from tests.conftest import CREDITS, provider_with

pytestmark = pytest.mark.skipif(
    not connection.features.has_select_for_update, reason="needs row locks (SELECT ... FOR UPDATE)"
)

PROVIDER = provider_with(
    features={
        "use": {
            "consumable": {"currencies": ["credits"]},
            "subjects": {"user"},
            "fulfillment_order": [("consumable", "user")],
        }
    },
    currencies=CREDITS,
)
USER, OTHER = SubjectRef("auth.user", 1), SubjectRef("auth.user", 2)
NOW = datetime.now(timezone.utc)
#: Seconds a hook holds its operation after the step, long enough for the other operation to reach its lock wait.
HOLD = 0.5


class Hooked:
    """Delegates to ``store``; ``hooks[name](method, *args, **kwargs)`` runs in place of the method ``name``."""

    def __init__(self, store, **hooks):
        self._store = store
        self._hooks = hooks

    def __getattr__(self, name):
        attr = getattr(self._store, name)
        hook = self._hooks.get(name)
        if hook is None:
            return attr

        async def hooked(*args, **kwargs):
            return await hook(attr, *args, **kwargs)

        return hooked


def after(step: asyncio.Event, resume: asyncio.Event | None = None, *, once=True):
    """A hook that runs the method, sets ``step`` and then waits for ``resume`` (or :data:`HOLD` seconds)."""
    calls = []

    async def hook(method, *args, **kwargs):
        result = await method(*args, **kwargs)
        if once and calls:
            return result
        calls.append(result)
        step.set()
        if resume is None:
            await asyncio.sleep(HOLD)
        else:
            await asyncio.wait_for(resume.wait(), 30)
        return result

    return hook


async def _wallet(store, balance, subject=USER, **kwargs):
    return await store.create_wallet(
        subject=subject, wallet_type="consumable", currency="credits", balance=Decimal(balance), source="pack", **kwargs
    )


async def _gather(*calls):
    outcomes = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), 30)
    errors = [o for o in outcomes if isinstance(o, Exception)]
    assert not errors, errors
    return outcomes


async def test_two_reversals_on_one_expired_archived_wallet_each_write_their_storno(store_factory):
    """The first restores the wallet and archives it again; the second waits for it and restores it after it."""
    store = store_factory()
    await _wallet(store, "10", valid_from=NOW - timedelta(days=2), valid_until=NOW - timedelta(days=1))
    at = NOW - timedelta(days=1, hours=12)
    first_guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER, at=at)).guid
    second_guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER, at=at)).guid
    assert await archive_expired_wallets(store, at=NOW) == 1
    restored = asyncio.Event()

    async def second():
        await restored.wait()
        await unfulfill(store_factory(2), second_guid)

    await _gather(unfulfill(Hooked(store_factory(1), restore_wallet=after(restored)), first_guid), second())

    assert await is_reversed(store, first_guid)
    assert await is_reversed(store, second_guid)
    assert not await Wallet.objects.filter(source="pack").aexists()


async def test_a_reversal_finds_an_entry_whose_wallet_another_reversal_restores_meanwhile(store_factory):
    store = store_factory()
    wallet = await _wallet(store, "2")
    first_guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER)).guid
    second_guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER)).guid
    assert await archive_expired_wallets(store, refund_window=timedelta(0)) == 1
    read, restored = asyncio.Event(), asyncio.Event()

    async def first():
        await read.wait()
        await unfulfill(store_factory(1), first_guid)
        restored.set()

    second_store = Hooked(store_factory(2), all_transactions_for_record=after(read, restored))
    await _gather(unfulfill(second_store, second_guid), first())

    assert await is_reversed(store, second_guid)
    assert (await Wallet.objects.aget(pk=wallet.id)).balance == Decimal("2")


async def test_a_reversal_reverses_once_an_entry_whose_wallet_is_archived_while_it_reads(store_factory):
    store = store_factory()
    wallet = await _wallet(store, "1")
    guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER, at=NOW - timedelta(days=40))).guid
    read, archived = asyncio.Event(), asyncio.Event()

    async def sweep():
        await read.wait()
        assert await archive_expired_wallets(store_factory(1)) == 1
        archived.set()

    reverser = Hooked(store_factory(2), all_transactions_for_record=after(read, archived))
    await _gather(unfulfill(reverser, guid), sweep())

    assert await is_reversed(store, guid)
    assert (await Wallet.objects.aget(pk=wallet.id)).balance == Decimal("1")


async def test_a_reversal_that_waits_for_a_restore_and_a_fulfilment_do_not_deadlock(store_factory):
    """
    A reversal over an archived wallet with a low id and a live one with a high id waits for another reversal that
    restores the low one; a fulfilment over both wallets starts once its restore finds nothing. All three complete.
    """
    store = store_factory()
    low = await _wallet(store, "2")
    await _wallet(store, "10")
    first_guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER)).guid
    second_guid = (await fulfill(store, "use", 2, {"user": USER}, PROVIDER)).guid
    assert await archive_expired_wallets(store, refund_window=timedelta(0)) == 1
    assert not await Wallet.objects.filter(pk=low.id).aexists()
    restored, reversed_first, drawn = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def first():
        await unfulfill(Hooked(store_factory(1), restore_wallet=after(restored)), first_guid)
        reversed_first.set()

    async def gap_after_a_restore_that_found_nothing(method, *args, **kwargs):
        result = await method(*args, **kwargs)
        if result is None:
            drawn.set()
            await asyncio.sleep(HOLD)
        return result

    async def second():
        await restored.wait()
        await unfulfill(Hooked(store_factory(2), restore_wallet=gap_after_a_restore_that_found_nothing), second_guid)

    async def draw():
        await reversed_first.wait()
        await drawn.wait()
        return await fulfill(store_factory(3), "use", 5, {"user": USER}, PROVIDER)

    outcomes = await _gather(first(), second(), draw())

    assert outcomes[2].granted == Decimal("5")
    assert await is_reversed(store, first_guid)
    assert await is_reversed(store, second_guid)


async def test_a_merge_during_a_restore_moves_the_restored_wallet(store_factory):
    store = store_factory()
    wallet = await _wallet(store, "1")
    guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER, at=NOW - timedelta(days=40))).guid
    assert await archive_expired_wallets(store) == 1
    restored = asyncio.Event()

    async def merge():
        await restored.wait()
        await reassign_subject(store_factory(2), USER, OTHER)

    await _gather(unfulfill(Hooked(store_factory(1), restore_wallet=after(restored)), guid), merge())

    row = await Wallet.objects.aget(pk=wallet.id)
    assert (row.subject_type, row.subject_id, row.balance) == (OTHER.type, OTHER.id, Decimal("1"))


async def test_a_restore_during_a_merge_restores_the_wallet_under_the_new_subject(store_factory):
    store = store_factory()
    wallet = await _wallet(store, "1")
    guid = (await fulfill(store, "use", 1, {"user": USER}, PROVIDER, at=NOW - timedelta(days=40))).guid
    assert await archive_expired_wallets(store) == 1
    locked = asyncio.Event()

    async def reverse():
        await locked.wait()
        await unfulfill(store_factory(2), guid)

    merger = Hooked(store_factory(1), lock_archived_wallet=after(locked))
    await _gather(reassign_subject(merger, USER, OTHER), reverse())

    row = await Wallet.objects.aget(pk=wallet.id)
    assert (row.subject_type, row.subject_id, row.balance) == (OTHER.type, OTHER.id, Decimal("1"))
