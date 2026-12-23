"""
Concurrent membership changes lock only the subjects they read or change: additions that together would form a cycle
cannot both commit, and changes in unconnected parts of the membership graph (other tenants) do not wait for each
other. Each test runs once per store that keeps its data in the database (``store_factory``).
"""

import asyncio

import pytest

from django.db import connection

from allowances.errors import MembershipCycleError
from allowances.types import SubjectRef
from allowances_django.models import Membership
from tests.api import add_member, reassign_subject, remove_member
from tests.django.test_concurrency import run_concurrently
from tests.django.test_concurrency_reassign_subject import _first_then_second, BLOCKED_FOR

pytestmark = pytest.mark.skipif(
    not connection.features.has_select_for_update, reason="needs row locks (SELECT ... FOR UPDATE)"
)

ROUNDS = 5

#: Seconds a change in an unconnected part of the graph may take while the other unit of work holds its locks.
NOT_BLOCKED_WITHIN = 10


class _Without:
    """The store without the optional methods ``names``."""

    def __init__(self, store, *names):
        self._store = store
        self._names = names

    def __getattr__(self, name):
        if name in self._names:
            raise AttributeError(name)
        return getattr(self._store, name)


VARIANTS = {
    "scoped": (),
    "upward only": ("memberships_in",),
    "membership lock": ("lock_subject",),
}


def _g(name, round_):
    return SubjectRef("group", f"{name}{round_}")


def _two_closing_additions(round_):
    """
    ``b`` in ``x`` and ``y`` in ``a`` exist; ``a`` joining ``b`` and ``x`` joining ``y`` close the cycle
    ``a → b → x → y → a``, and no subject is the member or the group of both additions.
    """
    a, b, x, y = (_g(name, round_) for name in "abxy")
    return [(b, x), (y, a)], [(a, b), (x, y)]


def _two_closing_additions_with_deep_members(round_):
    """As above, with chains of members under ``a`` and ``x``: both additions walk up from their group."""
    existing, additions = _two_closing_additions(round_)
    a, x = _g("a", round_), _g("x", round_)
    for top, name in ((a, "p"), (x, "q")):
        chain = [_g(f"{name}{level}", round_) for level in range(3)]
        existing += [(chain[0], chain[1]), (chain[1], chain[2]), (chain[2], top)]
    return existing, additions


def _three_closing_additions(round_):
    """``a`` joining ``b``, ``b`` joining ``c`` and ``c`` joining ``a``, with no memberships before."""
    a, b, c = (_g(name, round_) for name in "abc")
    return [], [(a, b), (b, c), (c, a)]


SHAPES = {
    "two additions": _two_closing_additions,
    "two additions over deep members": _two_closing_additions_with_deep_members,
    "three additions": _three_closing_additions,
}


@pytest.mark.parametrize("variant", list(VARIANTS))
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_additions_that_together_form_a_cycle_do_not_all_commit(store_factory, shape, variant):
    seeding = store_factory()
    for round_ in range(ROUNDS):
        existing, additions = SHAPES[shape](round_)
        for member, group in existing:
            await add_member(seeding, member, group)
        stores = [_Without(store_factory(index), *VARIANTS[variant]) for index in range(len(additions))]

        async def join(index, additions=additions):
            await add_member(stores[index], *additions[index])

        outcomes = await run_concurrently(join, count=len(additions))

        assert all(o is None or isinstance(o, MembershipCycleError) for o in outcomes), [str(o) for o in outcomes]
        assert any(isinstance(o, MembershipCycleError) for o in outcomes), outcomes
        added = [pair for pair, outcome in zip(additions, outcomes, strict=True) if outcome is None]
        assert len(added) == len(additions) - 1
        groups = {group for _member, group in existing + additions}
        stored = Membership.objects.filter(group_type="group", group_id__in=[g.id for g in groups])
        assert await stored.acount() == len(existing) + len(added)


TEAM_A, CLUB_A, FEDERATION_A = SubjectRef("team", "a"), SubjectRef("club", "a"), SubjectRef("federation", "a")
OTHER_TEAM_A = SubjectRef("team", "a2")
TEAM_B = SubjectRef("team", "b")
USER_A, USER_A2, USER_B = SubjectRef("auth.user", 1), SubjectRef("auth.user", 2), SubjectRef("auth.user", 3)
DUPLICATE_A = SubjectRef("auth.user", 4)


async def _seed(store):
    """Two tenants: ``DUPLICATE_A`` in ``TEAM_A`` and both teams of tenant a in ``CLUB_A``; ``TEAM_B`` alone."""
    for member, group in ((TEAM_A, CLUB_A), (OTHER_TEAM_A, CLUB_A), (DUPLICATE_A, TEAM_A)):
        await add_member(store, member, group)
    # Creates the lock rows of the other subjects: a row created in a unit of work is held until it commits.
    for member, group in ((USER_A, USER_A2), (USER_B, TEAM_B), (FEDERATION_A, USER_A)):
        await add_member(store, member, group)
        await remove_member(store, member, group)


UNCONNECTED = {
    "member of a team, member of another tenant's team": (
        lambda s: add_member(s, USER_A, TEAM_A),
        lambda s: add_member(s, USER_B, TEAM_B),
    ),
    "member of a team, member of another team of the same club": (
        lambda s: add_member(s, USER_A, TEAM_A),
        lambda s: add_member(s, USER_A2, OTHER_TEAM_A),
    ),
    "club of a federation, member of another tenant's team": (
        lambda s: add_member(s, CLUB_A, FEDERATION_A),
        lambda s: add_member(s, USER_B, TEAM_B),
    ),
    "team of a federation, member of another team of the same club": (
        lambda s: add_member(s, TEAM_A, FEDERATION_A),
        lambda s: add_member(s, USER_A2, OTHER_TEAM_A),
    ),
    "merge, member of another tenant's team": (
        lambda s: reassign_subject(s, DUPLICATE_A, USER_A),
        lambda s: add_member(s, USER_B, TEAM_B),
    ),
    "removal, member of another tenant's team": (
        lambda s: remove_member(s, DUPLICATE_A, TEAM_A),
        lambda s: add_member(s, USER_B, TEAM_B),
    ),
}


@pytest.mark.parametrize("case", list(UNCONNECTED))
async def test_a_change_does_not_wait_for_an_open_unit_of_work_in_an_unconnected_part_of_the_graph(store_factory, case):
    await _seed(store_factory())
    first, second = UNCONNECTED[case]
    holding, other = store_factory(1), store_factory(2)
    changed, release = asyncio.Event(), asyncio.Event()

    async def hold():
        async with holding.unit_of_work():
            await first(holding)
            changed.set()
            await asyncio.wait_for(release.wait(), 30)

    holder = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(changed.wait(), 30)
        # Waiting for the holder's locks would not end before ``release``.
        await asyncio.wait_for(second(other), NOT_BLOCKED_WITHIN)
    finally:
        release.set()
        await asyncio.wait_for(holder, 30)


async def test_a_member_joining_a_group_waits_for_an_open_addition_to_that_group(store_factory):
    await _seed(store_factory())
    holding, waiting = store_factory(1), store_factory(2)

    await _first_then_second(
        holding,
        lambda: add_member(holding, USER_A, TEAM_A),
        lambda: add_member(waiting, USER_A2, TEAM_A),
    )

    assert await Membership.objects.filter(group_type="team", group_id="a").acount() == 3


class _PausedBeforeLocking:
    """The store; its first ``lock_subject`` call waits for ``go``, after setting ``read``."""

    def __init__(self, store):
        self._store = store
        self.read, self.go = asyncio.Event(), asyncio.Event()

    def __getattr__(self, name):
        return getattr(self._store, name)

    async def lock_subject(self, *, subject):
        if not self.read.is_set():
            self.read.set()
            await asyncio.wait_for(self.go.wait(), 30)
        await self._store.lock_subject(subject=subject)


@pytest.mark.skipif(connection.vendor != "postgresql", reason="needs row locks released at a rollback to a savepoint")
async def test_an_addition_whose_read_grew_waits_for_the_new_subject_without_holding_its_first_locks(store_factory):
    """
    ``a`` joins ``b`` between the read and the locks of ``b`` joining ``c``; the read under the locks names ``a``, held
    by another unit of work, and the second pass waits for it holding neither ``b`` nor ``c``.
    """
    a, b, c, d = (SubjectRef("group", name) for name in "abcd")
    seeding = store_factory()
    await add_member(seeding, c, d)  # the walk up from c is not shorter than the one down from b
    await add_member(seeding, a, b)
    await remove_member(seeding, a, b)
    joining = _PausedBeforeLocking(store_factory(1))
    holding, probing = store_factory(2), store_factory(3)
    held, release = asyncio.Event(), asyncio.Event()

    async def hold_a():
        async with holding.unit_of_work():
            await holding.lock_subject(subject=a)
            held.set()
            await asyncio.wait_for(release.wait(), 30)

    addition = asyncio.create_task(add_member(joining, b, c))
    holder = None
    try:
        await asyncio.wait_for(joining.read.wait(), 30)
        await add_member(seeding, a, b)
        holder = asyncio.create_task(hold_a())
        await asyncio.wait_for(held.wait(), 30)
        joining.go.set()
        await asyncio.sleep(BLOCKED_FOR)
        assert not addition.done(), "the addition did not wait for a"
        for subject in (b, c):
            async with probing.unit_of_work():
                await asyncio.wait_for(probing.lock_subject(subject=subject), NOT_BLOCKED_WITHIN)
    finally:
        release.set()
        if holder is not None:
            await asyncio.wait_for(holder, 30)

    await asyncio.wait_for(addition, 30)
    assert await Membership.objects.filter(group_type="group", group_id__in=["a", "b", "c", "d"]).acount() == 3
