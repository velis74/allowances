"""
``reassign_subject`` alongside an operation on a wallet of the old subject: whichever locks the wallet first completes
first, and the other then sees its result. Each test runs once per store that keeps its data in the database
(``store_factory``).
"""

import asyncio
import uuid

from contextlib import contextmanager
from decimal import Decimal

import pytest

from django.db import connection

from allowances.types import ObjectRef, SubjectRef, WalletSpec, WalletType
from allowances_django.models import Transaction, TransactionArchive, Wallet
from tests.api import (
    add_member,
    archive_expired_wallets,
    attach,
    close_wallet,
    credit,
    fulfill,
    plan_switch,
    reassign_subject,
)
from tests.conftest import CREDITS, provider_with

pytestmark = pytest.mark.skipif(
    not connection.features.has_select_for_update, reason="needs row locks (SELECT ... FOR UPDATE)"
)

OLD, NEW = SubjectRef("auth.user", 1), SubjectRef("auth.user", 2)
TEAM = SubjectRef("team", 1)

postgresql_only = pytest.mark.skipif(connection.vendor != "postgresql", reason="holds row locks over a raw connection")

#: Seconds the second caller is given to finish while the first holds its lock; it must still be waiting after it.
BLOCKED_FOR = 0.5


async def _open(store, subject, balance="10", **kwargs):
    return await store.create_wallet(
        subject=subject, wallet_type="consumable", currency="credits", balance=Decimal(balance), **kwargs
    )


async def _first_then_second(first_store, first, second):
    """
    Run ``first()`` inside a unit of work of ``first_store`` and keep it open; start ``second()``, check it waits, then
    commit the unit of work and return the result of ``second()``.
    """
    done_first, release = asyncio.Event(), asyncio.Event()

    async def hold():
        async with first_store.unit_of_work():
            await first()
            done_first.set()
            await asyncio.wait_for(release.wait(), 30)

    holder = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(done_first.wait(), 30)
        waiting = asyncio.create_task(second())
        await asyncio.sleep(BLOCKED_FOR)
        assert not waiting.done(), "the second caller did not wait for the first one's lock"
    finally:
        release.set()
        await asyncio.wait_for(holder, 30)
    return await asyncio.wait_for(waiting, 30)


async def test_a_credit_that_locks_first_is_moved_with_its_wallet(store_factory):
    wallet = await _open(store_factory(), OLD)
    crediting, merging = store_factory(1), store_factory(2)

    await _first_then_second(
        crediting,
        lambda: credit(crediting, wallet.id, Decimal("5")),
        lambda: reassign_subject(merging, OLD, NEW),
    )

    row = await Wallet.objects.aget(pk=wallet.id)
    assert (row.subject_id, row.balance) == (NEW.id, Decimal("15"))
    assert await Transaction.objects.filter(wallet_id=wallet.id).acount() == 1


async def test_a_credit_that_waits_for_the_merge_lands_in_the_moved_wallet(store_factory):
    wallet = await _open(store_factory(), OLD)
    crediting, merging = store_factory(1), store_factory(2)

    await _first_then_second(
        merging,
        lambda: reassign_subject(merging, OLD, NEW),
        lambda: credit(crediting, wallet.id, Decimal("5")),
    )

    row = await Wallet.objects.aget(pk=wallet.id)
    assert (row.subject_id, row.balance) == (NEW.id, Decimal("15"))


async def test_a_credit_to_the_new_subject_s_wallet_that_locks_first_is_kept_by_consolidation(store_factory):
    target = await _open(store_factory(), NEW, "2", source="credits")
    duplicate = await _open(store_factory(), OLD, "10", source="credits")
    crediting, merging = store_factory(1), store_factory(2)

    await _first_then_second(
        crediting,
        lambda: credit(crediting, target.id, Decimal("5")),
        lambda: reassign_subject(merging, OLD, NEW, consolidate=True),
    )

    assert [(w.pk, w.balance) async for w in Wallet.objects.filter(subject_id=NEW.id)] == [(target.id, Decimal("17"))]
    assert not await Wallet.objects.filter(pk=duplicate.id).aexists()


async def test_a_membership_change_waits_for_the_merge(store_factory):
    await add_member(store_factory(), OLD, TEAM)
    joining, merging = store_factory(1), store_factory(2)

    await _first_then_second(
        merging,
        lambda: reassign_subject(merging, OLD, NEW),
        lambda: add_member(joining, NEW, TEAM),
    )

    pairs = await merging.memberships_of(members=[OLD, NEW])
    assert pairs == [(NEW, TEAM)]


def _raw_connection():
    """A separate PostgreSQL connection to the test database, outside Django and the stores."""
    import psycopg

    settings = connection.settings_dict
    return psycopg.connect(
        dbname=settings["NAME"],
        user=settings["USER"],
        password=settings["PASSWORD"],
        host=settings["HOST"],
        port=settings["PORT"],
    )


@contextmanager
def _row_held(table, pk):
    """Hold ``FOR UPDATE`` on one row of ``table`` from a separate connection until the block ends."""
    with _raw_connection() as raw:
        raw.execute(f"SELECT id FROM {table} WHERE id = %s FOR UPDATE", [pk])  # noqa: S608
        yield


@postgresql_only
async def test_an_attach_and_a_merge_over_the_same_entries_do_not_deadlock(store_factory):
    store = store_factory()
    provider = provider_with(
        features={
            "send_email": {
                "consumable": {"currencies": ["credits"]},
                "subjects": {"user"},
                "fulfillment_order": [("consumable", "user")],
            }
        },
        currencies=CREDITS,
    )
    wallet = await _open(store, OLD, "100")
    other = await _open(store, SubjectRef("auth.user", 3), "100")
    guid = uuid.uuid4()
    first = (await fulfill(store, "send_email", 1, {"user": OLD}, provider, guid=guid)).transactions[0].id
    # Rows of another actor, so the planner reads ``id IN (...)`` through the primary key index, in id order.
    await Transaction.objects.abulk_create(
        [Transaction(wallet_id=other.id, kind="grant", amount=Decimal("1")) for _ in range(5000)]
    )
    await fulfill(store, "send_email", 1, {"user": OLD}, provider, guid=guid)
    with _raw_connection() as raw:
        raw.autocommit = True
        # A new row version of the first entry lies behind the second one, so a sequential scan meets the second first.
        raw.execute("UPDATE allowances_transaction SET feature = feature WHERE id = %s", [first])
        raw.execute("ANALYZE allowances_transaction")

    attaching, merging = store_factory(1), store_factory(2)
    with _row_held("allowances_transaction", first):
        attached = asyncio.create_task(attach(attaching, guid, ObjectRef("mail.message", 1)))
        await asyncio.sleep(BLOCKED_FOR)
        merged = asyncio.create_task(reassign_subject(merging, OLD, NEW))
        await asyncio.sleep(BLOCKED_FOR)

    await asyncio.wait_for(asyncio.gather(attached, merged), 30)
    assert (await Wallet.objects.aget(pk=wallet.id)).subject_id == NEW.id
    entries = [(t.actor_id, t.object_id) async for t in Transaction.objects.filter(record__guid=guid).order_by("id")]
    assert entries == [(NEW.id, "1"), (NEW.id, "1")]


@postgresql_only
async def test_archival_waits_for_a_merge_that_moves_actors_of_the_wallet(store_factory):
    store = store_factory()
    archived = await _open(store, TEAM, "0")
    await credit(store, archived.id, Decimal("1"), actor=OLD)
    await close_wallet(store, archived.id)
    assert await archive_expired_wallets(store) == 1
    archived_entry = await TransactionArchive.objects.filter(original_wallet_id=archived.id).aget()
    closed = await _open(store, TEAM, "0")
    await credit(store, closed.id, Decimal("1"), actor=OLD)
    await close_wallet(store, closed.id)

    merging, archiving = store_factory(1), store_factory(2)
    # The merge waits at the archived entries with the team's wallet locked, archival waits for that wallet.
    with _row_held("allowances_transactionarchive", archived_entry.pk):
        merged = asyncio.create_task(reassign_subject(merging, OLD, NEW))
        await asyncio.sleep(BLOCKED_FOR)
        archival = asyncio.create_task(archive_expired_wallets(archiving))
        await asyncio.sleep(BLOCKED_FOR)
        assert not archival.done(), "archival did not wait for the merge"

    _, count = await asyncio.wait_for(asyncio.gather(merged, archival), 30)
    assert count == 1
    actors = [
        (row.actor_type, row.actor_id)
        async for row in TransactionArchive.objects.filter(original_wallet_id__in=[archived.id, closed.id])
    ]
    assert actors == [(NEW.type, NEW.id), (NEW.type, NEW.id)]


@postgresql_only
async def test_a_wallet_committed_while_the_merge_waits_for_its_locks_is_moved(store_factory):
    first = await _open(store_factory(), OLD)

    with _row_held("allowances_wallet", first.id):
        merged = asyncio.create_task(reassign_subject(store_factory(1), OLD, NEW))
        await asyncio.sleep(BLOCKED_FOR)
        later = await _open(store_factory(2), OLD)
        assert not merged.done(), "the merge did not wait for the held wallet"

    await asyncio.wait_for(merged, 30)
    held = [row.subject_id async for row in Wallet.objects.filter(pk__in=[first.id, later.id]).order_by("id")]
    assert held == [NEW.id, NEW.id]


async def test_a_plan_switch_naming_the_old_subject_after_the_merge_opens_wallets_for_it(store_factory):
    store = store_factory()
    await plan_switch(store, {"user": OLD}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("10"))])
    merging, switching = store_factory(1), store_factory(2)

    await _first_then_second(
        merging,
        lambda: reassign_subject(merging, OLD, NEW),
        lambda: plan_switch(switching, {"user": OLD}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("20"))]),
    )

    held = [(w.subject_id, w.balance, w.valid_until) async for w in Wallet.objects.order_by("id")]
    assert held == [(NEW.id, Decimal("10"), None), (OLD.id, Decimal("20"), None)]
    await reassign_subject(store, OLD, NEW)
    assert [w.subject_id async for w in Wallet.objects.order_by("id")] == [NEW.id, NEW.id]
