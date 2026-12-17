"""
Concurrent ``acquire_wallet`` calls for one subject return one wallet, with and without the store's ``lock_subject``,
a call for the subject a merge moves wallets to waits for the merge, and a merge waiting for a unit of work that
acquires a wallet and then changes memberships does not deadlock with it. Each test runs once per store that keeps its
data in the database (``store_factory``).
"""

import asyncio

from decimal import Decimal

import pytest

from django.db import connection

from allowances.types import SubjectRef, WalletSpec, WalletType
from allowances_django.models import Wallet
from tests.api import acquire_wallet, add_member, reassign_subject
from tests.django.test_concurrency_reassign_subject import _first_then_second, _open, BLOCKED_FOR

pytestmark = pytest.mark.skipif(
    not connection.features.has_select_for_update, reason="needs row locks (SELECT ... FOR UPDATE)"
)

OLD, NEW = SubjectRef("auth.user", 1), SubjectRef("auth.user", 2)
TEAM = SubjectRef("team", 1)
SPEC = WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("0"))


class _WithoutLockSubject:
    """The store without its optional ``lock_subject``."""

    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        if name == "lock_subject":
            raise AttributeError(name)
        return getattr(self._store, name)


@pytest.mark.parametrize("lock_subject", [True, False], ids=["lock_subject", "membership lock"])
async def test_concurrent_calls_for_one_subject_return_one_wallet(store_factory, lock_subject):
    first, second = store_factory(1), store_factory(2)
    if not lock_subject:
        first, second = _WithoutLockSubject(first), _WithoutLockSubject(second)
    acquired = []

    async def acquire_first():
        acquired.append(await acquire_wallet(first, NEW, SPEC, source="credits"))

    later = await _first_then_second(first, acquire_first, lambda: acquire_wallet(second, NEW, SPEC, source="credits"))

    assert later.id == acquired[0].id
    assert [w.pk async for w in Wallet.objects.all()] == [later.id]


async def test_a_call_for_the_new_subject_waits_for_the_merge_and_returns_the_moved_wallet(store_factory):
    moved = await _open(store_factory(), OLD)
    await Wallet.objects.filter(pk=moved.id).aupdate(source="credits")
    merging, acquiring = store_factory(1), store_factory(2)

    acquired = await _first_then_second(
        merging,
        lambda: reassign_subject(merging, OLD, NEW),
        lambda: acquire_wallet(acquiring, NEW, SPEC, source="credits"),
    )

    assert acquired.id == moved.id
    assert [w.pk async for w in Wallet.objects.all()] == [moved.id]


async def test_a_call_waiting_for_the_subject_returns_the_wallet_opened_while_it_waited(store_factory):
    holding, waiting = store_factory(1), store_factory(2)
    locked, release = asyncio.Event(), asyncio.Event()
    opened = []

    async def hold():
        async with holding.unit_of_work():
            await holding.lock_subject(subject=NEW)
            locked.set()
            await asyncio.wait_for(release.wait(), 30)
            opened.append(await acquire_wallet(holding, NEW, SPEC, source="credits"))

    holder = asyncio.create_task(hold())
    await asyncio.wait_for(locked.wait(), 30)
    second = asyncio.create_task(acquire_wallet(waiting, NEW, SPEC, source="credits"))
    await asyncio.sleep(BLOCKED_FOR)
    assert not second.done(), "the second call did not wait for the subject's lock"
    release.set()
    await asyncio.wait_for(holder, 30)

    assert (await asyncio.wait_for(second, 30)).id == opened[0].id


async def test_a_merge_waits_for_a_unit_of_work_that_acquires_a_wallet_and_then_adds_a_membership(store_factory):
    onboarding, merging = store_factory(1), store_factory(2)
    acquired, release = asyncio.Event(), asyncio.Event()
    wallets = []

    async def onboard():
        async with onboarding.unit_of_work():
            wallets.append(await acquire_wallet(onboarding, OLD, SPEC, source="credits"))
            acquired.set()
            await asyncio.wait_for(release.wait(), 30)
            await add_member(onboarding, OLD, TEAM)

    holder = asyncio.create_task(onboard())
    await asyncio.wait_for(acquired.wait(), 30)
    merge = asyncio.create_task(reassign_subject(merging, OLD, NEW))
    await asyncio.sleep(BLOCKED_FOR)
    assert not merge.done(), "the merge did not wait for the subject's lock"
    release.set()
    await asyncio.wait_for(asyncio.gather(holder, merge), 30)

    assert await merging.memberships_of(members=[OLD, NEW]) == [(NEW, TEAM)]
    assert [(w.pk, w.subject_id) async for w in Wallet.objects.all()] == [(wallets[0].id, "2")]
