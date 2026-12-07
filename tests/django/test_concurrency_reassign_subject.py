"""
``reassign_subject`` alongside an operation on a wallet of the old subject: whichever locks the wallet first completes
first, and the other then sees its result. Each test runs once per store that keeps its data in the database
(``store_factory``).
"""

import asyncio

from decimal import Decimal

import pytest

from django.db import connection

from allowances.types import SubjectRef
from allowances_django.models import Transaction, Wallet
from tests.api import add_member, credit, reassign_subject

pytestmark = pytest.mark.skipif(
    not connection.features.has_select_for_update, reason="needs row locks (SELECT ... FOR UPDATE)"
)

OLD, NEW = SubjectRef("auth.user", 1), SubjectRef("auth.user", 2)
TEAM = SubjectRef("team", 1)

#: Seconds the second caller is given to finish while the first holds its lock; it must still be waiting after it.
BLOCKED_FOR = 0.5


async def _open(store, subject, balance="10"):
    return await store.create_wallet(
        subject=subject, wallet_type="consumable", currency="credits", balance=Decimal(balance)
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
