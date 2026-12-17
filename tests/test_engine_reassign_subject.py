"""``reassign_subject``: merging a duplicated subject into another moves its wallets, memberships, modifiers and actors."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

import allowances
import allowances.sync

from allowances.backends import MemoryStore
from allowances.errors import InsufficientBalanceError, MembershipCycleError, UnsupportedOperationError
from allowances.types import ObjectRef, PLAN_SOURCE, SubjectRef, TransactionKind, WalletSpec, WalletType
from allowances.windows import utcnow
from tests.api import (
    add_member,
    archive_expired_wallets,
    attach,
    close_wallet,
    credit,
    effective_allowances,
    find_unattached_fulfillment_records,
    fulfill,
    groups_of,
    peek,
    plan_switch,
    raw,
    reassign_subject,
    transactions_for_object,
    transfer,
    unfulfill,
)
from tests.conftest import CREDITS, open_wallet, provider_with
from tests.helpers import (
    add_modifier,
    archived_transaction_actors,
    archived_transaction_amounts,
    archived_wallet_balance,
    archived_wallet_subject,
    transaction_count,
    transactions_for_wallet,
    wallets_for_subject,
)

OLD = SubjectRef("auth.user", 1)
NEW = SubjectRef("auth.user", 2)
TEAM = SubjectRef("team", 1)
CLUB = SubjectRef("club", 1)
DEVICE = SubjectRef("device", 1)
EMAIL = ObjectRef("mail.message", 1001)


def _provider(overdraft=False):
    return provider_with(
        features={
            "send_email": {
                "consumable": {"currencies": ["credits"]},
                "subjects": {"user", "team"},
                "fulfillment_order": [("consumable", "user"), ("consumable", "team")],
                "overdraft": overdraft,
            }
        },
        currencies=CREDITS,
    )


def _ledger(entries):
    return [(t.id, t.kind, t.amount, t.record_guid) for t in entries]


async def test_wallets_move_with_their_balances_and_ledger(store):
    provider = _provider()
    spending = await open_wallet(store, OLD, balance="10")
    await fulfill(store, "send_email", 3, {"user": OLD}, provider)
    indebted = await open_wallet(store, OLD, balance="-5")
    closed = await open_wallet(store, OLD, balance="4")
    await close_wallet(store, closed.id)
    other = await open_wallet(store, NEW, balance="1")
    ledger = _ledger(await transactions_for_wallet(raw(store), spending.id))
    entries = await transaction_count(raw(store))

    await reassign_subject(store, OLD, NEW)

    held = {w.id: w for w in await wallets_for_subject(raw(store), NEW)}
    assert await wallets_for_subject(raw(store), OLD) == []
    assert sorted(held) == sorted([spending.id, indebted.id, closed.id, other.id])
    assert held[spending.id].balance == Decimal("7")
    assert held[indebted.id].balance == Decimal("-5")
    assert held[closed.id].valid_until is not None
    assert _ledger(await transactions_for_wallet(raw(store), spending.id)) == ledger
    assert await transaction_count(raw(store)) == entries
    assert {a.wallet.id: a.balance for a in await effective_allowances(store, NEW)} == {
        spending.id: Decimal("7"),
        indebted.id: Decimal("-5"),
        other.id: Decimal("1"),
    }
    assert await effective_allowances(store, OLD) == []


async def test_archived_wallets_and_their_actors_move(store):
    now = utcnow()
    expired = await open_wallet(store, OLD, balance="10", valid_until=now + timedelta(seconds=1))
    await fulfill(store, "send_email", 2, {"user": OLD}, _provider(), at=now)
    assert await archive_expired_wallets(store, now + timedelta(seconds=1)) == 1

    await reassign_subject(store, OLD, NEW)

    assert await archived_wallet_subject(raw(store), expired.id) == NEW
    assert await archived_transaction_actors(raw(store), expired.id) == [NEW]


async def test_unfulfill_of_an_earlier_fulfilment_lands_in_the_moved_wallet(store):
    wallet = await open_wallet(store, OLD, balance="10")
    result = await fulfill(store, "send_email", 3, {"user": OLD}, _provider())

    await reassign_subject(store, OLD, NEW)
    await unfulfill(store, result.guid)

    (moved,) = await wallets_for_subject(raw(store), NEW)
    assert moved.id == wallet.id
    assert moved.balance == Decimal("10")
    assert [(t.kind, t.amount) for t in await transactions_for_wallet(raw(store), wallet.id)] == [
        (TransactionKind.CONSUMPTION, Decimal("-3")),
        (TransactionKind.STORNO, Decimal("3")),
    ]


async def test_a_fulfilment_held_under_the_old_subject_is_settled_after_the_merge(store):
    wallet = await open_wallet(store, OLD, balance="10")
    held = await fulfill(store, "send_email", 4, {"user": OLD}, _provider())

    await reassign_subject(store, OLD, NEW)
    await attach(store, held.guid, EMAIL)

    assert await find_unattached_fulfillment_records(store) == []
    assert [(t.wallet_id, t.amount, t.actor) for t in await transactions_for_object(store, EMAIL)] == [
        (wallet.id, Decimal("-4"), NEW)
    ]
    assert (await wallets_for_subject(raw(store), NEW))[0].balance == Decimal("6")


async def test_a_transfer_from_the_old_subject_is_reversed_into_the_moved_wallet(store):
    source = await open_wallet(store, OLD, balance="10")
    target = await open_wallet(store, TEAM, balance="0")
    moved = await transfer(store, source.id, target.id, Decimal("4"), actor=OLD)

    await reassign_subject(store, OLD, NEW)
    await unfulfill(store, moved.guid)

    assert {w.id: w.balance for w in await wallets_for_subject(raw(store), NEW)} == {source.id: Decimal("10")}
    assert (await wallets_for_subject(raw(store), TEAM))[0].balance == Decimal("0")


async def test_a_credit_after_the_merge_lands_in_the_moved_wallet(store):
    wallet = await open_wallet(store, OLD, balance="10")

    await reassign_subject(store, OLD, NEW)
    await credit(store, wallet.id, Decimal("5"))

    assert {w.id: w.balance for w in await wallets_for_subject(raw(store), NEW)} == {wallet.id: Decimal("15")}


async def test_memberships_move_and_duplicates_collapse(store):
    await add_member(store, OLD, TEAM)
    await add_member(store, NEW, TEAM)
    await add_member(store, OLD, CLUB)
    await add_member(store, DEVICE, OLD)
    await add_member(store, DEVICE, NEW)

    await reassign_subject(store, OLD, NEW)

    assert await groups_of(store, NEW) == [TEAM, CLUB]
    assert await groups_of(store, OLD) == []
    assert await groups_of(store, DEVICE) == [NEW, TEAM, CLUB]
    assert await store.memberships_of(members=[NEW]) == [(NEW, TEAM), (NEW, CLUB)]
    assert await store.memberships_of(members=[DEVICE]) == [(DEVICE, NEW)]


async def test_a_member_of_the_old_group_joins_the_new_group(store):
    await add_member(store, DEVICE, OLD)
    await add_member(store, OLD, TEAM)

    await reassign_subject(store, OLD, NEW)

    assert await groups_of(store, DEVICE) == [NEW, TEAM]


@pytest.mark.parametrize(
    "memberships",
    [[(OLD, NEW)], [(NEW, OLD)], [(OLD, TEAM), (TEAM, NEW)], [(NEW, TEAM), (TEAM, CLUB), (CLUB, OLD)]],
    ids=["old in new", "new in old", "old in new transitively", "new in old transitively"],
)
async def test_a_merge_that_would_form_a_membership_cycle_raises_and_changes_nothing(store, memberships):
    wallet = await open_wallet(store, OLD, balance="10")
    for member, group in memberships:
        await add_member(store, member, group)
    before = [await store.memberships_of(members=[s]) for s in (OLD, NEW, TEAM, CLUB)]

    with pytest.raises(MembershipCycleError):
        await reassign_subject(store, OLD, NEW)

    assert [w.id for w in await wallets_for_subject(raw(store), OLD)] == [wallet.id]
    assert [await store.memberships_of(members=[s]) for s in (OLD, NEW, TEAM, CLUB)] == before


async def test_actors_move_on_entries_of_other_subjects_wallets(store):
    team_wallet = await open_wallet(store, TEAM, balance="10")
    result = await fulfill(store, "send_email", 2, {"team": TEAM}, _provider(), actor=OLD)
    await credit(store, team_wallet.id, Decimal("1"), actor=OLD)

    await reassign_subject(store, OLD, NEW)
    await unfulfill(store, result.guid, actor=NEW)

    assert [t.actor for t in await transactions_for_wallet(raw(store), team_wallet.id)] == [NEW, NEW, NEW]


async def test_actors_stay_when_not_asked_to_move(store):
    team_wallet = await open_wallet(store, TEAM, balance="10")
    await fulfill(store, "send_email", 2, {"team": TEAM}, _provider(), actor=OLD)
    own = await open_wallet(store, OLD, balance="10")

    await reassign_subject(store, OLD, NEW, actors=False)

    assert [t.actor for t in await transactions_for_wallet(raw(store), team_wallet.id)] == [OLD]
    assert [w.id for w in await wallets_for_subject(raw(store), NEW)] == [own.id]


async def test_modifiers_move(store):
    await open_wallet(store, OLD, balance="10")
    await add_modifier(raw(store), subject=OLD, feature="send_email", factor="0.5")

    await reassign_subject(store, OLD, NEW)

    assert (await peek(store, "send_email", 1, {"user": NEW}, _provider())).modifier_applied == Decimal("0.5")
    assert (await peek(store, "send_email", 1, {"user": OLD}, _provider())).modifier_applied is None


async def test_a_fulfilment_for_the_old_subject_after_the_merge_finds_nothing(store):
    await open_wallet(store, OLD, balance="10")

    await reassign_subject(store, OLD, NEW)

    assert not (await peek(store, "send_email", 1, {"user": OLD}, _provider())).satisfied
    assert (await peek(store, "send_email", 1, {"user": NEW}, _provider())).satisfied


async def test_merging_a_subject_into_itself_changes_nothing(store):
    wallet = await open_wallet(store, OLD, balance="10")
    await add_member(store, OLD, TEAM)
    await fulfill(store, "send_email", 1, {"user": OLD}, _provider())

    await reassign_subject(store, OLD, SubjectRef("auth.user", "1"))

    assert [(w.id, w.balance) for w in await wallets_for_subject(raw(store), OLD)] == [(wallet.id, Decimal("9"))]
    assert await groups_of(store, OLD) == [TEAM]
    assert [t.actor for t in await transactions_for_wallet(raw(store), wallet.id)] == [OLD]


async def test_a_subject_without_records_merges_without_error(store):
    other = await open_wallet(store, NEW, balance="3", wallet_type=WalletType.GRANT)

    await reassign_subject(store, OLD, NEW)

    assert [w.id for w in await wallets_for_subject(raw(store), NEW)] == [other.id]


def _credits(**kwargs):
    return {"source": "credits", "overdraft_limit": Decimal("0"), **kwargs}


async def test_consolidation_settles_each_wallet_into_the_oldest_matching_wallet_of_the_new_subject(store):
    kept = await open_wallet(store, NEW, balance="2", **_credits())
    later = await open_wallet(store, NEW, balance="1", **_credits())
    spending = await open_wallet(store, OLD, balance="10", **_credits())
    indebted = await open_wallet(store, OLD, balance="-15", **_credits())
    empty = await open_wallet(store, OLD, balance="0", **_credits())

    await reassign_subject(store, OLD, NEW, actors=False, consolidate=True)

    held = {w.id: w for w in await wallets_for_subject(raw(store), NEW)}
    assert {wallet_id: w.balance for wallet_id, w in held.items()} == {kept.id: Decimal("-3"), later.id: Decimal("1")}
    assert held[kept.id].first_overdraft_at is not None
    assert await wallets_for_subject(raw(store), OLD) == []
    assert [(t.kind, t.amount, t.actor) for t in await transactions_for_wallet(raw(store), kept.id)] == [
        (TransactionKind.TRANSFER, Decimal("10"), NEW),
        (TransactionKind.TRANSFER, Decimal("-15"), NEW),
    ]
    for wallet, amounts in ((spending, [Decimal("-10")]), (indebted, [Decimal("15")]), (empty, [])):
        assert await archived_wallet_subject(raw(store), wallet.id) == NEW
        assert await archived_wallet_balance(raw(store), wallet.id) == Decimal("0")
        assert await archived_transaction_amounts(raw(store), wallet.id) == amounts
    assert await transactions_for_wallet(raw(store), later.id) == []


async def test_consolidation_moves_wallets_without_a_wallet_of_the_same_kind_unchanged(store):
    now = utcnow()
    target = await open_wallet(store, NEW, balance="5", **_credits())
    unmatched = [
        await open_wallet(store, OLD, balance="1", **_credits(currency="eur")),
        await open_wallet(store, OLD, balance="2", **_credits(currency="eur")),
        await open_wallet(store, OLD, balance="3", **_credits(source="budget")),
        await open_wallet(store, OLD, balance="4", **_credits(wallet_type=WalletType.GRANT)),
        await open_wallet(store, OLD, balance="5", **_credits(overdraft_limit=Decimal("3"))),
        await open_wallet(store, OLD, balance="6", **_credits(valid_until=now + timedelta(days=1))),
        await open_wallet(store, OLD, balance="7", **_credits(reset_config={"time": "00:00:00"})),
        await open_wallet(store, OLD, balance="8", **_credits(allotment=Decimal("8"))),
    ]
    closed = await open_wallet(store, OLD, balance="9", **_credits())
    await close_wallet(store, closed.id)
    entries = await transaction_count(raw(store))

    await reassign_subject(store, OLD, NEW, consolidate=True)

    held = {w.id: w.balance for w in await wallets_for_subject(raw(store), NEW)}
    assert held == {target.id: Decimal("5"), closed.id: Decimal("9"), **{w.id: w.balance for w in unmatched}}
    assert await transaction_count(raw(store)) == entries


async def test_consolidation_moves_plan_wallets_unchanged_and_the_next_plan_switch_closes_them(store):
    kept = await open_wallet(store, NEW, balance="2", source=PLAN_SOURCE)
    moved = await open_wallet(store, OLD, balance="10", source=PLAN_SOURCE)
    result = await fulfill(store, "send_email", 3, {"user": OLD}, _provider())
    entries = await transaction_count(raw(store))

    await reassign_subject(store, OLD, NEW, consolidate=True)

    assert {w.id: w.balance for w in await wallets_for_subject(raw(store), NEW)} == {
        kept.id: Decimal("2"),
        moved.id: Decimal("7"),
    }
    assert await transaction_count(raw(store)) == entries

    (opened,) = await plan_switch(store, {"user": NEW}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("5"))])
    await unfulfill(store, result.guid)

    now = utcnow()
    held = {w.id: w for w in await wallets_for_subject(raw(store), NEW)}
    assert held[moved.id].balance == Decimal("10")
    assert [w.id for w in held.values() if w.is_valid_at(now)] == [opened.id]


async def test_a_fulfilment_drawn_from_a_consolidated_wallet_is_refunded_into_that_wallet_restored(store):
    target = await open_wallet(store, NEW, balance="2", **_credits())
    source = await open_wallet(store, OLD, balance="10", **_credits())
    result = await fulfill(store, "send_email", 3, {"user": OLD}, _provider())

    await reassign_subject(store, OLD, NEW, consolidate=True)
    await unfulfill(store, result.guid)

    assert {w.id: w.balance for w in await wallets_for_subject(raw(store), NEW)} == {
        target.id: Decimal("9"),
        source.id: Decimal("3"),
    }


async def test_a_consolidated_debt_beyond_the_overdraft_limit_is_kept_and_refuses_further_overdraft(store):
    limit = _credits(overdraft_limit=Decimal("100"))
    target = await open_wallet(store, NEW, balance="-80", **limit)
    await open_wallet(store, OLD, balance="-50", **limit)
    provider = _provider(overdraft=True)

    await reassign_subject(store, OLD, NEW, consolidate=True)

    assert {w.id: w.balance for w in await wallets_for_subject(raw(store), NEW)} == {target.id: Decimal("-130")}
    with pytest.raises(InsufficientBalanceError):
        await fulfill(store, "send_email", 1, {"user": NEW}, provider)
    await credit(store, target.id, "31")
    await fulfill(store, "send_email", 1, {"user": NEW}, provider)
    with pytest.raises(InsufficientBalanceError):
        await fulfill(store, "send_email", 1, {"user": NEW}, provider)


async def test_a_consolidated_debt_keeps_the_earlier_first_overdraft_at(store):
    now = utcnow()
    target = await open_wallet(store, NEW, balance="-10", **_credits(overdraft_limit=Decimal("100")))
    source = await open_wallet(store, OLD, balance="-50", **_credits(overdraft_limit=Decimal("100")))
    await store.save_wallet(replace(target, first_overdraft_at=now - timedelta(days=1)))
    await store.save_wallet(replace(source, first_overdraft_at=now - timedelta(days=30)))

    await reassign_subject(store, OLD, NEW, consolidate=True)

    (merged,) = await wallets_for_subject(raw(store), NEW)
    assert (merged.balance, merged.first_overdraft_at) == (Decimal("-60"), now - timedelta(days=30))


class _StoreWithoutReassign:
    """A store that implements every method of the port but the optional ``reassign_subject``."""

    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        if name == "reassign_subject":
            raise AttributeError(name)
        return getattr(self._store, name)


async def test_a_store_without_reassign_raises_unsupported_operation():
    with pytest.raises(UnsupportedOperationError):
        await allowances.reassign_subject(_StoreWithoutReassign(MemoryStore()), OLD, NEW)


def test_a_store_without_reassign_raises_unsupported_operation_through_the_sync_api():
    with pytest.raises(UnsupportedOperationError):
        allowances.sync.reassign_subject(_StoreWithoutReassign(MemoryStore()), OLD, NEW)
