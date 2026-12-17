"""Archival: wallets move out of live storage once they can no longer fund a request and a refund window has passed."""

from datetime import timedelta
from decimal import Decimal

import allowances

from allowances.backends import MemoryStore
from allowances.engine import DEFAULT_REFUND_WINDOW
from allowances.types import WalletSpec, WalletType
from allowances.windows import utcnow
from tests.api import archive_expired_wallets, credit, effective_allowances, fulfill, plan_switch, unfulfill
from tests.conftest import CREDITS, open_wallet, provider_with
from tests.helpers import archived_transaction_amounts, archived_wallet_balance, archived_wallet_ids, StoreWithout


async def test_a_drained_wallet_stays_live_until_the_refund_window_has_passed(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="5", source="pack")

    await fulfill(store, "send_email", 5, {"device": alice}, provider, at=now)

    assert (await store.get_wallet(wallet.id)).balance == Decimal("0")
    assert await archive_expired_wallets(store, at=now + DEFAULT_REFUND_WINDOW - timedelta(seconds=1)) == 0
    assert await archive_expired_wallets(store, at=now + DEFAULT_REFUND_WINDOW) == 1
    assert await store.get_wallet(wallet.id) is None
    assert await archived_wallet_ids(store) == [wallet.id]
    assert await archived_wallet_balance(store, wallet.id) == Decimal("0")
    assert await archived_transaction_amounts(store, wallet.id) == [Decimal("-5")]


async def test_the_refund_window_counts_from_the_last_ledger_entry(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="5", source="pack")
    await fulfill(store, "send_email", 2, {"device": alice}, provider, at=now)
    await fulfill(store, "send_email", 3, {"device": alice}, provider, at=now + timedelta(days=5))

    assert await archive_expired_wallets(store, at=now + timedelta(days=6), refund_window=timedelta(days=2)) == 0
    assert await archive_expired_wallets(store, at=now + timedelta(days=7), refund_window=timedelta(days=2)) == 1
    assert await archived_wallet_ids(store) == [wallet.id]


async def test_a_drained_wallet_credited_again_is_not_archived(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="5", source="pack")
    await fulfill(store, "send_email", 5, {"device": alice}, provider, at=now)
    await credit(store, wallet.id, "2", at=now)

    assert await archive_expired_wallets(store, at=now + timedelta(days=1), refund_window=timedelta(0)) == 0
    assert (await store.get_wallet(wallet.id)).balance == Decimal("2")


async def test_an_empty_wallet_that_was_never_drawn_on_is_not_archived(store, alice):
    wallet = await open_wallet(store, alice, balance="0", source="pack")

    assert await archive_expired_wallets(store, at=utcnow() + timedelta(days=365), refund_window=timedelta(0)) == 0
    assert await store.get_wallet(wallet.id) is not None


async def test_a_store_without_a_drained_wallet_query_archives_only_expired_wallets(alice, provider):
    store = MemoryStore()
    now = utcnow()
    drained = await open_wallet(store, alice, balance="5", source="pack")
    expired = await open_wallet(store, alice, balance="5", currency="sms", valid_until=now)
    await fulfill(store, "send_email", 5, {"device": alice}, provider, at=now - timedelta(seconds=1))
    assert (await store.get_wallet(drained.id)).balance == Decimal("0")

    custom = StoreWithout(store, "find_drained_wallets")
    assert await allowances.archive_expired_wallets(custom, at=now, refund_window=timedelta(0)) == 1
    assert await archived_wallet_ids(store) == [expired.id]
    assert await store.get_wallet(drained.id) is not None


async def test_a_wallet_with_balance_left_stays_put(store, alice, provider):
    wallet = await open_wallet(store, alice, balance="10", source="pack")

    await fulfill(store, "send_email", 5, {"device": alice}, provider)

    assert await store.get_wallet(wallet.id) is not None
    assert await archived_wallet_ids(store) == []


async def test_a_drained_wallet_with_overdraft_headroom_stays_put(store, alice):
    wallet = await open_wallet(store, alice, balance="5", overdraft_limit=Decimal("10"), source="pack")
    provider = provider_with(
        features={
            "send_email": {
                "consumable": {"currencies": ["credits"]},
                "subjects": {"device"},
                "fulfillment_order": [("consumable", "device")],
                "overdraft": True,
            }
        },
        currencies=CREDITS,
    )

    await fulfill(store, "send_email", 5, {"device": alice}, provider)
    await archive_expired_wallets(store, at=utcnow() + timedelta(days=1), refund_window=timedelta(0))

    # Zero balance but still able to fund the next request, so it is not spent out.
    assert await store.get_wallet(wallet.id) is not None
    assert await archived_wallet_ids(store) == []


async def test_a_drained_wallet_without_a_window_whose_reset_config_is_empty_is_archived(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="5", source="pack", reset_config={})
    await fulfill(store, "send_email", 5, {"device": alice}, provider, at=now)

    assert await archive_expired_wallets(store, at=now, refund_window=timedelta(0)) == 1
    assert await archived_wallet_ids(store) == [wallet.id]


async def test_a_drained_plan_wallet_stays_live_until_a_plan_switch_closes_it(store, alice, provider):
    """A refund after the switch stays expired, as it does for a plan wallet that was never drained."""
    (drained,) = await plan_switch(
        store, {"device": alice}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("5"))]
    )
    now = utcnow()
    spent = await fulfill(store, "send_email", 5, {"device": alice}, provider, at=now)
    assert await archive_expired_wallets(store, at=now + timedelta(days=40)) == 0

    (current,) = await plan_switch(
        store, {"device": alice}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("100"))]
    )
    assert await archive_expired_wallets(store) == 1
    await unfulfill(store, spent.guid)

    assert await store.get_wallet(drained.id) is None
    assert await archived_wallet_balance(store, drained.id) == Decimal("5")
    assert [a.wallet.id for a in await effective_allowances(store, alice)] == [current.id]


async def _archive_now(store, wallet_id):
    """Archive a live wallet as the draw of 0.5.2 archived a drained one: validity unchanged."""
    async with store.unit_of_work():
        await store.archive_wallet(await store.get_wallet(wallet_id, lock=True))


async def test_a_plan_wallet_archived_drained_by_0_5_2_and_replaced_by_a_plan_switch_stays_expired_after_a_refund(
    store, alice, provider
):
    (drained,) = await plan_switch(
        store, {"device": alice}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("3"))]
    )
    spent = await fulfill(store, "send_email", 3, {"device": alice}, provider)
    await _archive_now(store, drained.id)
    (current,) = await plan_switch(
        store, {"device": alice}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("10"))]
    )

    await unfulfill(store, spent.guid)

    assert [(a.wallet.id, a.balance) for a in await effective_allowances(store, alice)] == [(current.id, Decimal("10"))]
    assert await store.get_wallet(drained.id) is None
    assert await archived_wallet_ids(store) == [drained.id]
    assert await archived_wallet_balance(store, drained.id) == Decimal("3")
    assert sorted(await archived_transaction_amounts(store, drained.id)) == [Decimal("-3"), Decimal("3")]


async def test_a_plan_wallet_archived_drained_by_0_5_2_without_a_later_plan_is_restored_with_the_refund(
    store, alice, provider
):
    (drained,) = await plan_switch(
        store, {"device": alice}, [WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("3"))]
    )
    spent = await fulfill(store, "send_email", 3, {"device": alice}, provider)
    await _archive_now(store, drained.id)

    await unfulfill(store, spent.guid)

    assert [(a.wallet.id, a.balance) for a in await effective_allowances(store, alice)] == [(drained.id, Decimal("3"))]
    assert (await store.get_wallet(drained.id)).valid_until is None
    assert await archived_wallet_ids(store) == []


async def test_expired_wallets_are_swept_up_even_though_nothing_ever_touched_them(store, alice):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="7", valid_until=now - timedelta(days=1))

    archived = await archive_expired_wallets(store, at=now)

    assert archived == 1
    assert await store.get_wallet(wallet.id) is None
    assert await archived_wallet_balance(store, wallet.id) == Decimal("7")


async def test_the_sweep_leaves_active_wallets_alone(store, alice):
    wallet = await open_wallet(store, alice, balance="7")

    assert await archive_expired_wallets(store) == 0
    assert await store.get_wallet(wallet.id) is not None


async def test_the_sweep_leaves_wallets_that_expire_in_the_future_alone(store, alice):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="7", valid_until=now + timedelta(days=1))

    assert await archive_expired_wallets(store, at=now) == 0
    assert await store.get_wallet(wallet.id) is not None


async def test_a_wallet_is_still_valid_just_before_its_valid_until(store, alice, provider):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="7", valid_until=now)
    before = now - timedelta(microseconds=1)

    assert await store.find_expired_wallets(at=before) == []
    assert await archive_expired_wallets(store, at=before) == 0
    assert (await fulfill(store, "send_email", 2, {"device": alice}, provider, at=before)).satisfied is True
    assert (await store.get_wallet(wallet.id)).balance == Decimal("5")


async def test_a_wallet_does_not_fund_a_request_at_its_valid_until(store, alice, provider):
    now = utcnow()
    await open_wallet(store, alice, balance="7", valid_until=now)

    result = await fulfill(store, "send_email", 2, {"device": alice}, provider, at=now, allow_partial=True)

    assert result.satisfied is False
    assert result.granted == Decimal("0")


async def test_a_wallet_is_archived_at_its_valid_until(store, alice):
    now = utcnow()
    wallet = await open_wallet(store, alice, balance="7", valid_until=now)

    assert [w.id for w in await store.find_expired_wallets(at=now)] == [wallet.id]
    assert await archive_expired_wallets(store, at=now) == 1
    assert await store.get_wallet(wallet.id) is None


async def test_a_wallet_closed_at_an_instant_and_one_opened_at_it_never_overlap(store, alice, provider):
    """At every instant exactly one of the two wallets is valid."""
    from tests.api import close_wallet

    now = utcnow()
    old = await open_wallet(store, alice, balance="7")
    await close_wallet(store, old.id, at=now)
    new = await open_wallet(store, alice, balance="3", valid_from=now)

    for at in (now - timedelta(microseconds=1), now, now + timedelta(microseconds=1)):
        valid = [w.id for w in (await store.get_wallet(old.id), await store.get_wallet(new.id)) if w.is_valid_at(at)]
        assert valid == ([old.id] if at < now else [new.id])


async def test_archiving_carries_the_whole_transaction_history_along(store, alice, provider):
    from dataclasses import replace

    from tests.api import unfulfill

    now = utcnow()
    # Positive balance: archived only by expiry.
    wallet = await open_wallet(store, alice, balance="10")
    result = await fulfill(store, "send_email", 3, {"device": alice}, provider)
    await unfulfill(store, result.guid)

    await store.save_wallet(replace(await store.get_wallet(wallet.id), valid_until=now - timedelta(seconds=1)))
    archived = await archive_expired_wallets(store, at=now)

    assert archived == 1
    assert sorted(await archived_transaction_amounts(store, wallet.id)) == [Decimal("-3"), Decimal("3")]


async def test_find_wallets_uses_the_half_open_validity_interval(store, alice):
    now = utcnow()
    start, end = now + timedelta(days=1), now + timedelta(days=2)
    wallet = await open_wallet(store, alice, balance="7", valid_from=start, valid_until=end)
    micro = timedelta(microseconds=1)

    async def found(at):
        return [
            w.id
            for w in await store.find_wallets(
                subjects=[alice], wallet_types=[WalletType.CONSUMABLE], currencies=None, at=at
            )
        ]

    assert await found(start - micro) == []
    assert await found(start) == [wallet.id]
    assert await found(end - micro) == [wallet.id]
    assert await found(end) == []


async def test_a_modifier_does_not_apply_at_its_valid_until(store, alice, provider):
    from tests.helpers import add_modifier

    now = utcnow()
    await open_wallet(store, alice, balance="100")
    await add_modifier(store, subject=alice, feature="send_email", factor="0.5", valid_until=now)

    from tests.api import peek

    assert (
        await peek(store, "send_email", 1, {"device": alice}, provider, at=now - timedelta(microseconds=1))
    ).modifier_applied == Decimal("0.5")
    assert (await peek(store, "send_email", 1, {"device": alice}, provider, at=now)).modifier_applied is None
