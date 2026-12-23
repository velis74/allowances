"""
The fulfilment engine: ``peek``, ``fulfill``, ``attach``, ``unfulfill``, ``credit``, ``transfer``,
``open_wallet``, ``acquire_wallet``, ``adjust_wallet``, ``close_wallet``, ``consumed``, ``effective_balance``,
``plan_switch``, ``cancel_scheduled_switch``, ``effective_allowances``, ``archive_expired_wallets``,
``find_unattached_fulfillment_records``, the ledger reads ``transactions_for_object``, ``transactions_for_wallet``,
``transactions_for_subject`` and ``is_reversed``, the membership functions
``add_member``, ``remove_member`` and ``groups_of``, and ``reassign_subject``.

The module contains no storage code. It operates on a :class:`~allowances.store.Store` and a
:class:`~allowances.definitions.DefinitionProvider` and runs against any ``Store`` implementation
(Django ORM, adorm, in-memory).

Every function takes ``store`` first and is a coroutine. A coroutine awaits only store methods: no sleeps,
locks, tasks or other event-loop primitives. With a store whose methods never suspend, a call therefore
runs to completion without an event loop, which is how :mod:`allowances.sync` drives it.

Ledger entries are dated with the call's ``at`` (default now).
"""

from __future__ import annotations

import copy
import uuid

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Awaitable, Callable, Iterable, Sequence

from allowances.definitions import DefinitionProvider, FeatureDefinition
from allowances.errors import (
    InsufficientBalanceError,
    MembershipCycleError,
    RecordNotFoundError,
    UnsuitableWalletError,
    UnsupportedOperationError,
    WalletNotFoundError,
)
from allowances.rounding import apply_round
from allowances.store import Store
from allowances.types import (
    Allowance,
    FulfillmentResult,
    ObjectRef,
    PLAN_SOURCE,
    SubjectRef,
    SwitchPolicy,
    Transaction,
    TransactionKind,
    Wallet,
    WalletSpec,
    WalletType,
)
from allowances.windows import utcnow, window_start


@dataclass
class _Draw:
    """One planned withdrawal: take ``cost`` units of currency out of ``wallet`` to cover ``qty``
    units of the feature being requested."""

    wallet: Wallet
    cost: Decimal
    qty: Decimal


_ZERO = Decimal("0")

# Bounds of an open ``since`` / ``until``, a day inside ``datetime``'s range so a conversion to a database's time
# zone stays in range.
_EARLIEST = datetime(1, 1, 2, tzinfo=timezone.utc)
_LATEST = datetime(9999, 12, 30, tzinfo=timezone.utc)


def _metadata(metadata: dict | None) -> dict | None:
    """A copy of ``metadata`` for one ledger entry, so entries never share a ``dict`` with the caller or each other."""
    return copy.deepcopy(metadata)


def _negated(amount: Decimal) -> Decimal:
    """``-amount``, with zero kept positive."""
    return _ZERO - amount


def _same_id(a: object, b: object) -> bool:
    return a == b or str(a) == str(b)


async def _lock(store: Store, wallet_ids: Iterable[object]) -> dict:
    """Lock the wallets in one :meth:`~allowances.store.Store.lock_wallets` call; their state by id."""
    ids = list(dict.fromkeys(wallet_ids))
    if not ids:
        return {}
    return {wallet.id: wallet for wallet in await store.lock_wallets(ids)}


async def _hold(
    store: Store,
    wallet_ids: Iterable[object],
    take_archived: Callable[[object], Awaitable[Wallet | None]] | None,
    gone: Callable[[object], Awaitable[bool]],
) -> tuple[dict, dict]:
    """
    Lock the wallets ``wallet_ids`` one at a time, in ascending id: the live wallet with
    :meth:`~allowances.store.Store.lock_wallets`, otherwise the archived one with ``take_archived`` (``None``: archived
    wallets are skipped). A wallet found in neither storage was moved between them by an operation this one waited
    for, and is tried again unless ``gone(wallet_id)``. Returns the live and the archived wallets held, by id.
    """
    live: dict = {}
    archived: dict = {}
    for wallet_id in sorted(dict.fromkeys(wallet_ids)):
        while True:
            wallet = (await _lock(store, [wallet_id])).get(wallet_id)
            if wallet is not None:
                live[wallet_id] = wallet
                break
            if take_archived is None:
                break
            wallet = await take_archived(wallet_id)
            if wallet is not None:
                archived[wallet_id] = wallet
                break
            if await gone(wallet_id):
                break
    return live, archived


# -------------------------------------------------------------------------------------------------
# Balances
# -------------------------------------------------------------------------------------------------


async def effective_balance(store: Store, wallet: Wallet, at: datetime | None = None) -> Decimal:
    """
    The balance available at ``at`` (default now).

    Without a ``reset_config`` it is the stored balance. With one, the stored balance is the
    per-window allotment, and the sum of the transactions in the current window (consumption is
    negative) is added to it. Transactions before the window start do not count.
    """
    at = at or utcnow()
    wallet = _view(wallet, at)
    if not wallet.reset_config:
        return wallet.balance
    since = window_start(wallet.reset_config, at)
    return wallet.balance + await store.sum_transactions(wallet_id=wallet.id, since=since, until=at)


# -------------------------------------------------------------------------------------------------
# Planning
# -------------------------------------------------------------------------------------------------


async def _expand(store: Store, subjects: dict) -> dict[str, list[SubjectRef]]:
    """
    Each caller-supplied subject with its transitive groups, under the same key: the subject, then
    its direct groups, then theirs, breadth-first and deduplicated per key.
    """
    expanded = {key: [subject] for key, subject in subjects.items()}
    seen = {key: {subject} for key, subject in subjects.items()}
    frontiers = {key: [subject] for key, subject in subjects.items()}
    while any(frontiers.values()):
        members = list(dict.fromkeys(m for frontier in frontiers.values() for m in frontier))
        groups_by_member: dict[SubjectRef, list[SubjectRef]] = {}
        for member, group in await store.memberships_of(members=members):
            groups_by_member.setdefault(member, []).append(group)
        for key, frontier in frontiers.items():
            following = []
            for member in frontier:
                for group in groups_by_member.get(member, []):
                    if group not in seen[key]:
                        seen[key].add(group)
                        expanded[key].append(group)
                        following.append(group)
            frontiers[key] = following
    return expanded


def _all_subjects(expanded: dict[str, list[SubjectRef]]) -> list[SubjectRef]:
    return list(dict.fromkeys(subject for refs in expanded.values() for subject in refs))


async def _ordered_wallets(store: Store, feature_def: FeatureDefinition, expanded: dict, at: datetime) -> list[Wallet]:
    """
    Expand ``fulfillment_order`` into a concrete, deduplicated list of candidate wallets in the
    order they should be drawn from, as they are at ``at``. Nothing is locked or written.

    A callable ``fulfillment_order`` gets one flat list of every plausible candidate of every
    expanded subject and decides the order itself. A list of steps is walked in declaration order;
    a step naming a key walks that key's subjects in expansion order, a step without one walks
    every expanded subject. Within one subject, wallets that expire soonest come first, wallets
    without ``valid_until`` last, and equal expiries oldest-first.
    """
    subject_refs = _all_subjects(expanded)
    if not subject_refs:
        return []

    def current(found: list[Wallet]) -> list[Wallet]:
        wallets = [_view(w, at) for w in found]
        return [w for w in wallets if w.is_valid_at(at)]

    if callable(feature_def.fulfillment_order):
        wallet_types = [wt for wt in (WalletType.GRANT, WalletType.CONSUMABLE) if feature_def.section_for(wt)]
        if not wallet_types:
            return []
        currencies: set[str] = set()
        for wallet_type in wallet_types:
            currencies.update(feature_def.section_for(wallet_type).currency_names)
        candidates = current(
            await store.find_wallets(
                subjects=subject_refs,
                wallet_types=wallet_types,
                currencies=sorted(currencies),
                at=at,
            )
        )
        return list(feature_def.fulfillment_order(candidates))

    seen: set = set()
    ordered: list[Wallet] = []
    for step in feature_def.fulfillment_order:
        step_type, step_subject, step_source = (*step, None)[:3]
        wallet_types = [step_type] if step_type is not None else [WalletType.GRANT, WalletType.CONSUMABLE]
        # A step whose subject key is not in ``subjects`` is skipped.
        if step_subject is None:
            step_subjects = subject_refs
        else:
            step_subjects = expanded.get(step_subject, [])
        for wallet_type in wallet_types:
            section = feature_def.section_for(wallet_type)
            if section is None or not step_subjects:
                continue
            for subject in step_subjects:
                found = current(
                    await store.find_wallets(
                        subjects=[subject],
                        wallet_types=[wallet_type],
                        currencies=section.currency_names,
                        at=at,
                    )
                )
                for wallet in sorted(found, key=_expiry_key):
                    if step_source is not None and wallet.source != step_source:
                        continue
                    if wallet.id not in seen:
                        seen.add(wallet.id)
                        ordered.append(wallet)
    return ordered


async def _locked_candidates(store: Store, candidates: list[Wallet], at: datetime) -> list[Wallet]:
    """
    Lock every candidate in one pass and return their current state in draw order, with a plan
    switch that has come due written, and without wallets no longer valid at ``at``.
    """
    locked = await _lock(store, [w.id for w in candidates])
    result = []
    for wallet in candidates:
        fresh = locked.get(wallet.id)
        if fresh is None:
            continue
        fresh = await _settle(store, fresh, at)
        if fresh.is_valid_at(at):
            result.append(fresh)
    return result


def _expiry_key(wallet: Wallet):
    """Soonest ``valid_until`` first, wallets that never expire last. ``sorted`` keeps store order for ties."""
    return (wallet.valid_until is None, wallet.valid_until or datetime.min)


async def _consume(
    store: Store,
    wallets: Iterable[Wallet],
    feature_def: FeatureDefinition,
    remaining: Decimal,
    modifier_factor: Decimal,
    provider: DefinitionProvider,
    at: datetime,
    use_overdraft: bool,
    pending: dict,
) -> tuple[list[_Draw], Decimal]:
    """
    Walk the candidates once, planning draws until the request is covered. Nothing is persisted
    here.

    ``pending`` carries in-flight draws per wallet id across calls, so the overdraft pass sees what
    the ordinary pass already took and doesn't spend the same balance twice.

    A wallet whose effective rate is zero is a right: with a positive balance it covers the whole
    remainder at cost zero, and it never takes part in the overdraft pass.
    """
    drawn: list[_Draw] = []
    for wallet in wallets:
        if remaining <= 0:
            break
        section = feature_def.section_for(wallet.wallet_type)
        rate = section.rate_for(wallet.currency) if section else None
        if rate is None:
            continue

        already = pending.get(wallet.id, Decimal("0"))
        balance = await effective_balance(store, wallet, at) - already
        effective_rate = rate * modifier_factor

        if effective_rate == 0:
            if not use_overdraft and balance > 0:
                drawn.append(_Draw(wallet=wallet, cost=_ZERO, qty=remaining))
                remaining = _ZERO
            continue

        if use_overdraft:
            # Only wallets that were given an explicit overdraft limit take part in the second pass.
            if wallet.overdraft_limit is None:
                continue
            # The limit bounds the balance, not each call: a wallet already in debt has only the rest of it.
            capacity = balance + wallet.overdraft_limit
        else:
            capacity = max(balance, Decimal("0"))
        if capacity <= 0:
            continue

        qty_from_wallet = min(remaining, capacity / effective_rate)
        if qty_from_wallet <= 0:
            continue

        cost = apply_round(qty_from_wallet * effective_rate, provider.get_currency(wallet.currency).round_fn)
        if cost <= 0:
            continue
        if cost > capacity:
            # Rounding can exceed capacity: cap the cost at capacity; the draw then covers less quantity.
            cost = capacity

        qty_covered = min(cost / effective_rate, remaining)

        drawn.append(_Draw(wallet=wallet, cost=cost, qty=qty_covered))
        pending[wallet.id] = already + cost
        remaining -= qty_covered

    return drawn, remaining


async def _modifier_factor(store: Store, feature: str, subjects: list[SubjectRef], at: datetime) -> Decimal:
    """The factor of the modifiers that apply; where several apply, the smallest (cheapest) factor is used."""
    if not subjects:
        return Decimal("1")
    factors = await store.find_modifier_factors(feature=feature, subjects=subjects, at=at)
    return min(factors) if factors else Decimal("1")


def _applied(factor: Decimal) -> Decimal | None:
    """``FulfillmentResult.modifier_applied`` for ``factor``: ``None`` when no modifier changed the cost."""
    return factor if factor != Decimal("1") else None


async def _plan(
    store: Store,
    feature_def: FeatureDefinition,
    feature: str,
    quantity: Decimal,
    subjects: dict,
    provider: DefinitionProvider,
    at: datetime,
    lock: bool,
) -> tuple[list[_Draw], Decimal, Decimal]:
    """
    Plan the whole request: ordinary balances first, and only if something is still uncovered and
    the feature permits it, a second pass over wallets with overdraft headroom.

    ``subjects`` are expanded with their groups. With ``lock`` every candidate wallet is locked in
    one pass before any balance is read, and a plan switch that has come due is written.

    The overdraft pass needs the feature's ``overdraft`` flag; a wallet's ``overdraft_limit`` sets how far it goes.
    """
    pending: dict = {}
    expanded = await _expand(store, subjects)
    candidates = await _ordered_wallets(store, feature_def, expanded, at)
    if lock:
        candidates = await _locked_candidates(store, candidates, at)
    factor = await _modifier_factor(store, feature, _all_subjects(expanded), at)

    drawn, remaining = await _consume(store, candidates, feature_def, quantity, factor, provider, at, False, pending)
    if remaining > 0 and feature_def.overdraft:
        more, remaining = await _consume(store, candidates, feature_def, remaining, factor, provider, at, True, pending)
        drawn = drawn + more
    return drawn, remaining, factor


# -------------------------------------------------------------------------------------------------
# Archival
# -------------------------------------------------------------------------------------------------


DEFAULT_REFUND_WINDOW = timedelta(days=30)
"""How long :func:`archive_expired_wallets` keeps a drained wallet live after its last ledger entry."""


def _drained(wallet: Wallet) -> bool:
    """
    Whether ``wallet`` can fund nothing more and only a reversal changes it: a stored balance of zero or less, no
    ``overdraft_limit``, no ``allotment`` (a plan switch adjusts it), no plan switch scheduled, and a ``source`` other
    than ``"plan"`` (a plan switch closes it).
    """
    return (
        wallet.source != PLAN_SOURCE
        and wallet.balance <= 0
        and not wallet.reset_config
        and wallet.overdraft_limit is None
        and wallet.allotment is None
        and not wallet.scheduled
    )


async def archive_expired_wallets(
    store: Store, at: datetime | None = None, *, refund_window: timedelta = DEFAULT_REFUND_WINDOW
) -> int:
    """
    Archive wallets whose ``valid_until`` is at or before ``at`` (a wallet is not valid at its ``valid_until``), and
    drained wallets whose last ledger entry is ``refund_window`` or more before ``at``. Returns how many were
    archived.

    A drained wallet has a stored balance of zero or less, no ``reset_config``, no ``overdraft_limit``, no
    ``allotment``, no scheduled plan switch, a ``source`` other than ``"plan"`` and at least one ledger entry. It stays
    live for ``refund_window`` after its last entry, so a reversal in that time refunds into a live wallet; a reversal
    after archival restores it (see :func:`unfulfill`). A drained plan wallet stays live until a plan switch closes it,
    as it would if it were not drained, and is archived once expired. An expired wallet is archived without waiting: a
    refund to it is not usable either way. Drained wallets are found with the store's optional
    ``find_drained_wallets``; without it only expired wallets are archived.

    Fulfilment does not draw from or archive expired wallets. Call this periodically (Celery beat, cron, a management
    command). A scheduled plan-switch adjustment due at ``at`` is written before the wallet is checked and archived.
    """
    at = at or utcnow()
    idle_since = at - refund_window
    find_drained = getattr(store, "find_drained_wallets", None)
    archived = 0
    async with store.unit_of_work():
        found = await store.find_expired_wallets(at=at)
        if find_drained is not None:
            found += await find_drained(idle_since=idle_since)
        locked = await _lock(store, [w.id for w in found])
        # Read again under the locks: an entry written since the first read keeps the wallet live.
        drained = {w.id for w in await find_drained(idle_since=idle_since)} if find_drained is not None else set()
        for wallet_id in dict.fromkeys(w.id for w in found):
            wallet = locked.get(wallet_id)
            if wallet is None:
                continue
            wallet = await _settle(store, wallet, at)
            expired = wallet.valid_until is not None and wallet.valid_until <= at
            if expired or (wallet.id in drained and _drained(wallet)):
                await store.archive_wallet(wallet)
                archived += 1
    return archived


# -------------------------------------------------------------------------------------------------
# Core API
# -------------------------------------------------------------------------------------------------


async def peek(
    store: Store,
    feature: str,
    quantity,
    subjects: dict,
    provider: DefinitionProvider,
    at: datetime | None = None,
) -> FulfillmentResult:
    """
    Report how much of the request the subjects' wallets could cover at ``at``, without writing or
    locking anything.

    No transactions, no fulfilment record, no balance changes. The result reserves nothing: a
    concurrent caller can spend the balance it reported as available.
    ``subjects`` are expanded with their groups, as in :func:`fulfill`.
    """
    feature_def = provider.get_feature(feature)
    at = at or utcnow()
    quantity = Decimal(str(quantity))
    subjects = subjects or {}

    _, remaining, factor = await _plan(store, feature_def, feature, quantity, subjects, provider, at, lock=False)
    return FulfillmentResult(
        requested=quantity,
        granted=quantity - remaining,
        satisfied=remaining <= 0,
        transactions=[],
        guid=None,
        modifier_applied=_applied(factor),
    )


async def fulfill(
    store: Store,
    feature: str,
    quantity,
    subjects: dict,
    provider: DefinitionProvider,
    guid: uuid.UUID | None = None,
    allow_partial: bool = False,
    at: datetime | None = None,
    *,
    actor: SubjectRef | None = None,
    metadata: dict | None = None,
) -> FulfillmentResult:
    """
    Consume ``quantity`` of ``feature`` from the subjects' wallets, writing one ``CONSUMPTION`` entry
    per draw (a wallet can be drawn on both the ordinary and the overdraft pass).

    With ``allow_partial=False`` (the default) a request that cannot be met in full raises
    :class:`~allowances.errors.InsufficientBalanceError` and nothing is written. With ``allow_partial=True`` whatever was available is
    consumed and ``result.satisfied`` reports whether that was enough.

    Passing a ``guid`` groups this call with earlier ones under a single fulfilment record, so one
    business operation spanning several features can be reversed as a unit.

    Every subject in ``subjects`` is expanded with its transitive groups under the same key (see
    :func:`groups_of`). A wallet with an effective rate of zero and a positive balance (a right)
    covers the rest of the request; its use is recorded as a consumption entry of amount zero.

    ``actor`` is recorded on every entry. Without one, the actor is the single subject of
    ``subjects`` when it holds exactly one, else ``None``. ``metadata`` (JSON-serialisable, not read by
    the library) is recorded on every consumption entry of this call.

    Every candidate wallet is locked in one pass, in ascending id order, before balances are read.
    """
    feature_def = provider.get_feature(feature)
    at = at or utcnow()
    quantity = Decimal(str(quantity))
    subjects = subjects or {}
    if actor is None and len(subjects) == 1:
        # Taken before group expansion, so a group is never the actor.
        actor = next(iter(subjects.values()))

    async with store.unit_of_work():
        record = await _record(store, guid)
        drawn, remaining, factor = await _plan(store, feature_def, feature, quantity, subjects, provider, at, lock=True)
        satisfied = remaining <= 0
        granted = quantity - remaining

        if not satisfied and not allow_partial:
            raise InsufficientBalanceError(
                FulfillmentResult(
                    requested=quantity,
                    granted=granted,
                    satisfied=False,
                    transactions=[],
                    guid=record.guid,
                    modifier_applied=_applied(factor),
                )
            )

        created: list[Transaction] = []
        # A wallet can be drawn twice, on the ordinary and on the overdraft pass; the second draw
        # starts from the wallet state after the first.
        current: dict = {}
        for draw in drawn:
            wallet = current.get(draw.wallet.id, draw.wallet)
            created.append(
                await store.create_transaction(
                    wallet_id=wallet.id,
                    kind=TransactionKind.CONSUMPTION,
                    amount=_negated(draw.cost),
                    record_guid=record.guid,
                    feature=feature,
                    at=at,
                    actor=actor,
                    metadata=_metadata(metadata),
                )
            )
            if draw.cost == 0:
                continue

            if not wallet.reset_config:
                balance = wallet.balance - draw.cost
                first_overdraft = wallet.first_overdraft_at
                if balance < 0 and first_overdraft is None:
                    first_overdraft = at
                wallet = replace(wallet, balance=balance, first_overdraft_at=first_overdraft)
                await store.save_wallet(wallet)
            elif wallet.first_overdraft_at is None and await effective_balance(store, wallet, at) < 0:
                # Windowed wallet: the stored balance is unchanged; record when the effective balance
                # first goes negative.
                wallet = replace(wallet, first_overdraft_at=at)
                await store.save_wallet(wallet)

            current[wallet.id] = wallet

        return FulfillmentResult(
            requested=quantity,
            granted=granted,
            satisfied=satisfied,
            transactions=created,
            guid=record.guid,
            modifier_applied=_applied(factor),
        )


async def _record(store: Store, guid: uuid.UUID | None):
    """The record for ``guid`` (a new one for ``None``); an existing record is locked."""
    record = await store.get_or_create_record(guid)
    if guid is not None:
        await store.get_record(record.guid, lock=True)
    return record


async def attach(store: Store, guid: uuid.UUID, obj: ObjectRef) -> None:
    """
    Attach ``obj``, the domain object the fulfilment paid for, to every entry of the record ``guid``
    that has no object yet.

    A record whose consumption entries stay unattached is returned by
    :func:`find_unattached_fulfillment_records`. Raises :class:`~allowances.errors.RecordNotFoundError`
    for an unknown ``guid``.
    """
    async with store.unit_of_work():
        if await store.get_record(guid) is None:
            raise RecordNotFoundError(f"No fulfillment record with guid {guid}")
        pending = [t.id for t in await store.transactions_for_record(record_guid=guid) if t.obj is None]
        if pending:
            await store.attach_object(transaction_ids=pending, obj=obj)


def _unreversed(transactions: Iterable[Transaction]) -> list[Transaction]:
    """The entries of ``transactions`` that are not stornos and have no storno among them, each once."""
    unique = list({t.id: t for t in transactions}.values())
    reversed_ids = {t.storno_of_id for t in unique if t.storno_of_id is not None}
    return [t for t in unique if t.kind != TransactionKind.STORNO and t.id not in reversed_ids]


def _opened(wallet: Wallet) -> datetime:
    """When ``wallet`` became valid: its ``valid_from``, otherwise its creation time."""
    return wallet.valid_from or wallet.created_at


async def _close_superseded(store: Store, wallet: Wallet, at: datetime) -> Wallet:
    """
    Close the restored plan wallet ``wallet`` without ``valid_until`` when its holder has a plan wallet of the same type
    and currency, valid at ``at``, opened after it: a plan switch has replaced it. ``valid_until`` becomes the opening
    time of the earliest such wallet, as the switch would have set it. Other wallets are returned unchanged.

    The holder's plan wallets are read without locks; only ``wallet``, already held, is written.
    """
    if wallet.source != PLAN_SOURCE or wallet.valid_until is not None:
        return wallet
    newer = [
        _opened(w)
        for w in await store.find_wallets(
            subjects=[wallet.subject], wallet_types=[wallet.wallet_type], currencies=[wallet.currency], at=at
        )
        if w.id != wallet.id and w.source == PLAN_SOURCE and _opened(w) > _opened(wallet)
    ]
    if not newer:
        return wallet
    wallet = replace(wallet, valid_until=min(newer))
    await store.save_wallet(wallet)
    return wallet


async def unfulfill(
    store: Store, guid: uuid.UUID, at: datetime | None = None, *, actor: SubjectRef | None = None
) -> None:
    """
    Reverse everything recorded under one fulfilment record: consumption, credits and transfers.

    Nothing is deleted or edited: each original gets a matching storno entry carrying ``actor`` (who
    reversed it) and a copy of the original's ``metadata``; the original stays in the ledger next to its
    storno. A transaction that already has its storno is skipped, so a second call writes nothing.

    The storno goes to the original's wallet, also when that wallet is archived: the wallet is restored to live
    storage with its ledger. When it is still valid at ``at`` (``valid_until`` empty or later) it stays live and the
    refunded amount can be spent again; otherwise it is archived again with the storno, and the amount stays expired.
    A restored plan wallet (``source="plan"``) without ``valid_until`` whose holder has a later plan wallet of the
    same type and currency was replaced by a plan switch: it is closed at the later wallet's opening time and archived
    again, as an expired wallet.

    Reversing a transfer takes the amount back from its target. The check nets every storno of the
    record on that wallet, so a consumption of the transferred amount under the same guid is given
    back first. When ``max(effective_balance, 0)`` of the target plus the record's net change is negative,
    :class:`~allowances.errors.InsufficientBalanceError` is raised and nothing is written.

    The record is locked first. Its live and archived entries are read in one statement, then the wallets of the
    entries to reverse are taken one at a time in ascending id: a live wallet is locked, an archived one restored. A
    wallet another operation moved meanwhile is taken from the storage it is in now. Raises
    :class:`~allowances.errors.RecordNotFoundError` for an unknown ``guid``. Entries of archived wallets are read with
    the store's optional ``all_transactions_for_record``; without it only live entries are reversed. Restoring needs
    the store's optional ``restore_wallet``; without it :class:`~allowances.errors.UnsupportedOperationError` is
    raised when an entry to reverse is on an archived wallet. An entry whose wallet is neither live nor archived is
    not reversed.
    """
    at = at or utcnow()
    read_all = getattr(store, "all_transactions_for_record", None)
    restore = getattr(store, "restore_wallet", None)
    async with store.unit_of_work():
        # The record lock serialises concurrent reversals; without it both read the same unreversed set
        # and each writes a storno. It also fixes the record's entries: only their storage can change.
        if await store.get_record(guid, lock=True) is None:
            raise RecordNotFoundError(f"No fulfillment record with guid {guid}")

        async def read() -> tuple[list[Transaction], list[Transaction]]:
            # One statement: an entry moving between live and archived storage is seen in exactly one of them.
            if read_all is None:
                return await store.transactions_for_record(record_guid=guid), []
            return await read_all(record_guid=guid)

        live_entries, archived_entries = await read()
        archived_ids = {t.wallet_id for t in archived_entries}
        restored: set = set()

        async def take_archived(wallet_id: object) -> Wallet | None:
            if restore is None:
                if wallet_id in archived_ids:
                    raise UnsupportedOperationError(f"{type(store).__name__} does not implement restore_wallet")
                return None
            wallet = await restore(wallet_id=wallet_id)
            if wallet is not None:
                restored.add(wallet_id)
            return wallet

        async def gone(wallet_id: object) -> bool:
            live_now, archived_now = await read()
            archived_ids.clear()
            archived_ids.update(t.wallet_id for t in archived_now)
            return all(t.wallet_id != wallet_id for t in [*live_now, *archived_now])

        wanted = [t.wallet_id for t in _unreversed([*live_entries, *archived_entries])]
        live, back = await _hold(store, wanted, take_archived, gone)
        wallets = {**live, **back}
        wallets = {wallet_id: await _settle(store, wallet, at) for wallet_id, wallet in wallets.items()}
        for wallet_id in sorted(restored):
            wallets[wallet_id] = await _close_superseded(store, wallets[wallet_id], at)
        # Read again under the wallet locks: every entry to reverse is now in live storage and stays there.
        originals = [
            t for t in _unreversed(await store.transactions_for_record(record_guid=guid)) if t.wallet_id in wallets
        ]

        net: dict = {}
        owed: dict = {}
        for original in originals:
            net[original.wallet_id] = net.get(original.wallet_id, _ZERO) - original.amount
            if original.kind == TransactionKind.TRANSFER and original.amount > 0:
                owed[original.wallet_id] = owed.get(original.wallet_id, _ZERO) + original.amount
        for wallet_id in owed:
            available = max(await effective_balance(store, wallets[wallet_id], at), _ZERO)
            if available + net[wallet_id] < 0:
                raise InsufficientBalanceError(
                    FulfillmentResult(
                        requested=_negated(net[wallet_id]),
                        granted=available,
                        satisfied=False,
                        transactions=[],
                        guid=guid,
                    )
                )

        for original in originals:
            wallet = wallets[original.wallet_id]
            amount = _negated(original.amount)
            await store.create_transaction(
                wallet_id=wallet.id,
                kind=TransactionKind.STORNO,
                amount=amount,
                record_guid=guid,
                feature=original.feature,
                storno_of_id=original.id,
                at=at,
                actor=actor,
                metadata=_metadata(original.metadata),
            )
            if not wallet.reset_config and amount != 0:
                wallet = replace(wallet, balance=wallet.balance + amount)
                await store.save_wallet(wallet)
                wallets[original.wallet_id] = wallet

        for wallet_id in sorted(restored):
            wallet = wallets[wallet_id]
            if wallet.valid_until is not None and wallet.valid_until <= at:
                await store.archive_wallet(wallet)


async def credit(
    store: Store,
    wallet_id: object,
    amount,
    *,
    guid: uuid.UUID | None = None,
    obj: ObjectRef | None = None,
    actor: SubjectRef | None = None,
    at: datetime | None = None,
    metadata: dict | None = None,
) -> Transaction:
    """
    Add ``amount`` to a wallet's balance, as a ``GRANT`` ledger entry recorded with ``actor``.

    ``obj`` attaches the entry to the domain object that paid for it (a payment, an order). ``guid``
    files the entry under a fulfilment record, so :func:`unfulfill` can reverse it. ``metadata``
    (JSON-serialisable, not read by the library) is recorded on the entry.

    Raises :class:`~allowances.errors.WalletNotFoundError` for an unknown or archived wallet,
    :class:`~allowances.errors.UnsuitableWalletError` for a windowed one or one not valid at ``at``, and
    ``ValueError`` for an amount that is not positive.
    """
    at = at or utcnow()
    amount = Decimal(str(amount))
    if amount <= 0:
        raise ValueError(f"A credit must be positive, got {amount}")
    async with store.unit_of_work():
        record_guid = (await _record(store, guid)).guid if guid is not None else None
        wallet = await store.get_wallet(wallet_id, lock=True)
        if wallet is None:
            raise WalletNotFoundError(f"No live wallet with id {wallet_id!r}")
        wallet = await _settle(store, wallet, at)
        if wallet.reset_config:
            raise UnsuitableWalletError(f"Wallet {wallet_id!r} is windowed; its balance is a per-window allotment")
        if not wallet.is_valid_at(at):
            raise UnsuitableWalletError(f"Wallet {wallet_id!r} is not valid at {at.isoformat()}")

        txn = await store.create_transaction(
            wallet_id=wallet.id,
            kind=TransactionKind.GRANT,
            amount=amount,
            record_guid=record_guid,
            at=at,
            actor=actor,
            metadata=_metadata(metadata),
        )
        if obj is not None:
            await store.attach_object(transaction_ids=[txn.id], obj=obj)
            txn = replace(txn, obj=obj)
        await store.save_wallet(replace(wallet, balance=wallet.balance + amount))
    return txn


async def transfer(
    store: Store,
    from_wallet_id: object,
    to_wallet_id: object,
    amount,
    *,
    guid: uuid.UUID | None = None,
    obj: ObjectRef | None = None,
    actor: SubjectRef | None = None,
    at: datetime | None = None,
    metadata: dict | None = None,
) -> FulfillmentResult:
    """
    Move ``amount`` from one wallet to another of the same currency.

    Writes two ``TRANSFER`` entries under one fulfilment record (``guid``, or a new one): a debit
    on the source and a credit on the target, both recorded with ``actor`` and ``metadata``
    (JSON-serialisable, not read by the library) and attached to ``obj`` when given. The wallet types
    may differ. A windowed wallet's stored allotment is not changed; the entries count in its window
    like any other. :func:`unfulfill` reverses both legs.

    The source must hold the amount (``max(effective_balance, 0) >= amount``); overdraft is never
    used. Both wallets are locked in one pass, in ascending id order.

    Raises ``ValueError`` for an amount that is not positive,
    :class:`~allowances.errors.WalletNotFoundError` for an unknown or archived wallet,
    :class:`~allowances.errors.UnsuitableWalletError` for the same wallet on both sides, different
    currencies, or a wallet not valid at ``at``, and
    :class:`~allowances.errors.InsufficientBalanceError` when the source does not hold the amount.
    Nothing is written when it raises.
    """
    at = at or utcnow()
    amount = Decimal(str(amount))
    if amount <= 0:
        raise ValueError(f"A transfer must be positive, got {amount}")
    if _same_id(from_wallet_id, to_wallet_id):
        raise UnsuitableWalletError(f"Cannot transfer from wallet {from_wallet_id!r} to itself")

    async with store.unit_of_work():
        record = await _record(store, guid)
        locked = await store.lock_wallets([from_wallet_id, to_wallet_id])
        source = next((w for w in locked if _same_id(w.id, from_wallet_id)), None)
        target = next((w for w in locked if _same_id(w.id, to_wallet_id)), None)
        for wallet, wallet_id in ((source, from_wallet_id), (target, to_wallet_id)):
            if wallet is None:
                raise WalletNotFoundError(f"No live wallet with id {wallet_id!r}")
        source = await _settle(store, source, at)
        target = await _settle(store, target, at)
        if source.currency != target.currency:
            raise UnsuitableWalletError(
                f"Wallet {from_wallet_id!r} holds {source.currency!r}, wallet {to_wallet_id!r} {target.currency!r}"
            )
        for wallet in (source, target):
            if not wallet.is_valid_at(at):
                raise UnsuitableWalletError(f"Wallet {wallet.id!r} is not valid at {at.isoformat()}")

        available = max(await effective_balance(store, source, at), _ZERO)
        if available < amount:
            raise InsufficientBalanceError(
                FulfillmentResult(
                    requested=amount,
                    granted=available,
                    satisfied=False,
                    transactions=[],
                    guid=record.guid,
                )
            )

        legs = []
        for wallet, delta in ((source, _negated(amount)), (target, amount)):
            legs.append(
                await store.create_transaction(
                    wallet_id=wallet.id,
                    kind=TransactionKind.TRANSFER,
                    amount=delta,
                    record_guid=record.guid,
                    at=at,
                    actor=actor,
                    metadata=_metadata(metadata),
                )
            )
            if not wallet.reset_config:
                await store.save_wallet(replace(wallet, balance=wallet.balance + delta))
        if obj is not None:
            await store.attach_object(transaction_ids=[t.id for t in legs], obj=obj)
            legs = [replace(t, obj=obj) for t in legs]

    return FulfillmentResult(
        requested=amount,
        granted=amount,
        satisfied=True,
        transactions=legs,
        guid=record.guid,
    )


async def _open(
    store: Store,
    subject: SubjectRef,
    spec: WalletSpec,
    source: str,
    valid_from: datetime,
    scheduled: dict | None = None,
) -> Wallet:
    return await store.create_wallet(
        subject=subject,
        wallet_type=spec.wallet_type,
        currency=spec.currency,
        balance=spec.balance,
        overdraft_limit=spec.overdraft_limit,
        reset_config=spec.reset_config,
        valid_from=valid_from,
        valid_until=spec.valid_until,
        source=source,
        allotment=None if spec.on_switch == SwitchPolicy.REPLACE else spec.balance,
        scheduled=scheduled,
    )


async def open_wallet(
    store: Store,
    subject: SubjectRef,
    spec: WalletSpec,
    *,
    source: str,
    effective_date: datetime | None = None,
) -> Wallet:
    """
    Open one wallet for ``subject`` from ``spec``, valid from ``effective_date`` (default now).

    ``source`` is stored on the wallet. A wallet whose ``source`` is not ``"plan"`` (e.g. a purchased
    credit pack) is never closed or adjusted by :func:`plan_switch`.
    """
    async with store.unit_of_work():
        return await _open(store, subject, spec, source, effective_date or utcnow())


async def _lock_subjects(store: Store, subjects: Iterable[SubjectRef]) -> None:
    """
    Lock ``subjects`` with the store's optional ``lock_subject``, in ascending ``str(subject)``; without it, take the
    membership lock, which serialises every caller.
    """
    lock = getattr(store, "lock_subject", None)
    if lock is None:
        await store.lock_memberships()
        return
    for subject in sorted(set(subjects), key=str):
        await lock(subject=subject)


def _membership_lock(store: Store) -> Callable[..., Awaitable[None]] | None:
    """The store's optional ``lock_memberships_of``, used only together with ``lock_subject``; else ``None``."""
    if getattr(store, "lock_subject", None) is None:
        return None
    return getattr(store, "lock_memberships_of", None)


async def _lock_memberships_of(store: Store, subjects: Iterable[SubjectRef]) -> None:
    """
    Lock the memberships of ``subjects`` with :func:`_membership_lock`, in ascending ``str(subject)``; without it, take
    the membership lock.
    """
    lock = _membership_lock(store)
    if lock is None:
        await store.lock_memberships()
        return
    for subject in sorted(set(subjects), key=str):
        await lock(subject=subject)


async def lock_subjects(store: Store, subjects: Iterable[SubjectRef]) -> None:
    """
    Lock ``subjects`` for the rest of the caller's unit of work as :func:`acquire_wallet` and the membership changes
    lock them: every subject with ``lock_subject``, then the memberships of every subject with
    ``lock_memberships_of``, each in ascending ``str(subject)``. A later call in the unit of work that locks one of
    them again does not wait. Outside a unit of work of the caller the locks end when it returns.

    A unit of work that makes several calls which lock subjects (``acquire_wallet``, ``add_member``,
    ``remove_member``, ``reassign_subject``) calls it first with the subjects of all of them, so two such units of
    work over common subjects cannot wait for each other in a cycle.
    """
    subjects = set(subjects)
    async with store.unit_of_work():
        await _lock_subjects(store, subjects)
        await _lock_memberships_of(store, subjects)


async def acquire_wallet(store: Store, subject: SubjectRef, spec: WalletSpec, *, source: str) -> Wallet:
    """
    The oldest wallet of ``subject`` valid now with the type and currency of ``spec`` and with ``source``; when there
    is none, a wallet opened from ``spec``, valid from now.

    Concurrent calls for one subject are serialised by the store's ``lock_subject`` (without it, by the membership
    lock), so they return the same wallet. The returned wallet is not locked.

    Raises :class:`ValueError` when ``spec.valid_until`` is now or earlier: a wallet opened from it would never be
    valid, and every call would open another one.
    """
    if spec.valid_until is not None and spec.valid_until <= utcnow():
        raise ValueError(f"WalletSpec.valid_until {spec.valid_until.isoformat()} is not in the future")
    async with store.unit_of_work():
        await _lock_subjects(store, [subject])
        # Read after the lock: a wallet a call before this one opened is valid from that call's time.
        at = utcnow()
        found = await store.find_wallets(
            subjects=[subject], wallet_types=[spec.wallet_type], currencies=[spec.currency], at=at
        )
        wallet = next((w for w in found if w.source == source), None)
        return wallet if wallet is not None else await _open(store, subject, spec, source, at)


def _keepable(wallet: Wallet, spec: WalletSpec) -> bool:
    return (
        wallet.allotment is not None
        and wallet.wallet_type == spec.wallet_type
        and wallet.currency == spec.currency
        and bool(wallet.reset_config) == bool(spec.reset_config)
    )


def _reallotted(wallet: Wallet, new_amount: Decimal, top_up: bool, **changes) -> tuple[Wallet, Decimal]:
    """
    A wallet with a new allotment, and the change to its stored balance. A windowed wallet's balance
    is the allotment; a stored balance moves by the difference (``top_up``: only a positive one).
    """
    if changes.get("reset_config", wallet.reset_config):
        return replace(wallet, balance=new_amount, allotment=new_amount, **changes), Decimal("0")
    delta = new_amount - wallet.allotment
    if top_up:
        delta = max(delta, Decimal("0"))
    return replace(wallet, balance=wallet.balance + delta, allotment=new_amount, **changes), delta


async def _reallot(store: Store, wallet: Wallet, new_amount: Decimal, top_up: bool, at: datetime, **changes) -> Wallet:
    """Persist :func:`_reallotted`, booking the balance change as a ``GRANT`` entry dated ``at``."""
    adjusted, delta = _reallotted(wallet, new_amount, top_up, **changes)
    if delta != 0:
        await store.create_transaction(wallet_id=wallet.id, kind=TransactionKind.GRANT, amount=delta, at=at)
    await store.save_wallet(adjusted)
    return adjusted


# -- scheduled plan switches ------------------------------------------------------------------------
#
# A switch with a future effective date records on each wallet it affects what it changes:
#   {"kind": "close", "at": ..., "valid_until": <the wallet's previous valid_until>}
#   {"kind": "open", "at": ...}
#   {"kind": "adjust", "at": ..., "allotment": ..., "top_up": ..., <spec fields>}
# "close" and "open" take effect through the validity dates. "adjust" is applied on read from its date
# on and written by the first locked operation on the wallet.


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _from_iso(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _scheduled_at(wallet: Wallet) -> datetime:
    return datetime.fromisoformat(wallet.scheduled["at"])


def _adjust_marker(spec: WalletSpec, at: datetime) -> dict:
    return {
        "kind": "adjust",
        "at": at.isoformat(),
        "allotment": str(spec.balance),
        "top_up": spec.on_switch == SwitchPolicy.TOP_UP,
        "overdraft_limit": None if spec.overdraft_limit is None else str(spec.overdraft_limit),
        "reset_config": spec.reset_config,
        "valid_until": _iso(spec.valid_until),
    }


def _marker_args(marker: dict) -> tuple[Decimal, bool, dict]:
    changes = {
        "overdraft_limit": None if marker["overdraft_limit"] is None else Decimal(marker["overdraft_limit"]),
        "reset_config": marker["reset_config"],
        "valid_until": _from_iso(marker["valid_until"]),
    }
    return Decimal(marker["allotment"]), marker["top_up"], changes


def _due_adjustment(wallet: Wallet, at: datetime) -> bool:
    return bool(wallet.scheduled) and wallet.scheduled["kind"] == "adjust" and _scheduled_at(wallet) <= at


def _view(wallet: Wallet, at: datetime) -> Wallet:
    """The wallet as it is at ``at``, with a scheduled adjustment that has come due applied, unsaved."""
    if not _due_adjustment(wallet, at):
        return wallet
    amount, top_up, changes = _marker_args(wallet.scheduled)
    return _reallotted(replace(wallet, scheduled=None), amount, top_up, **changes)[0]


async def _settle(store: Store, wallet: Wallet, at: datetime) -> Wallet:
    """Write a scheduled adjustment that has come due, dated on its effective date."""
    if not _due_adjustment(wallet, at):
        return wallet
    amount, top_up, changes = _marker_args(wallet.scheduled)
    return await _reallot(store, replace(wallet, scheduled=None), amount, top_up, _scheduled_at(wallet), **changes)


async def _revert(store: Store, wallet: Wallet, now: datetime) -> None:
    """Undo what a not-yet-effective switch recorded on ``wallet``."""
    kind = wallet.scheduled["kind"]
    if kind == "close":
        await store.save_wallet(replace(wallet, valid_until=_from_iso(wallet.scheduled["valid_until"]), scheduled=None))
    elif kind == "open":
        # valid_until = now precedes valid_from: never valid; archive_expired_wallets archives it.
        await store.save_wallet(replace(wallet, valid_until=now, scheduled=None))
    else:
        await store.save_wallet(replace(wallet, scheduled=None))


async def _resolve_scheduled(store: Store, wallets: Iterable[Wallet], now: datetime, cancel: bool) -> bool:
    """
    Settle the switch records on ``wallets`` (locked by the caller) that have come due; with
    ``cancel``, revert the ones that have not. Returns whether anything was reverted.
    """
    reverted = False
    for wallet in wallets:
        if not wallet.scheduled:
            continue
        if _scheduled_at(wallet) > now:
            if cancel:
                await _revert(store, wallet, now)
                reverted = True
        elif wallet.scheduled["kind"] == "adjust":
            await _settle(store, wallet, now)
        else:
            await store.save_wallet(replace(wallet, scheduled=None))
    return reverted


async def _adjust(store: Store, wallet: Wallet, spec: WalletSpec, at: datetime) -> Wallet:
    return await _reallot(
        store,
        wallet,
        Decimal(str(spec.balance)),
        spec.on_switch == SwitchPolicy.TOP_UP,
        at,
        overdraft_limit=spec.overdraft_limit,
        reset_config=spec.reset_config,
        valid_until=spec.valid_until,
    )


async def adjust_wallet(store: Store, wallet_id: object, allotment, *, at: datetime | None = None) -> Wallet:
    """
    Change the allotment of a wallet that has one, e.g. a spending limit raised or lowered within a
    period.

    Same arithmetic as :attr:`~allowances.types.SwitchPolicy.ADJUST`: a windowed wallet gets the new
    per-window allotment, a stored balance moves by the difference, which may be negative.

    Raises :class:`~allowances.errors.WalletNotFoundError` for an unknown or archived wallet and
    :class:`~allowances.errors.UnsuitableWalletError` for a wallet without an ``allotment``.
    """
    at = at or utcnow()
    async with store.unit_of_work():
        wallet = await store.get_wallet(wallet_id, lock=True)
        if wallet is None:
            raise WalletNotFoundError(f"No live wallet with id {wallet_id!r}")
        wallet = await _settle(store, wallet, at)
        if wallet.allotment is None:
            raise UnsuitableWalletError(f"Wallet {wallet_id!r} has no allotment to adjust")
        return await _reallot(store, wallet, Decimal(str(allotment)), False, at)


async def close_wallet(store: Store, wallet_id: object, *, at: datetime | None = None) -> Wallet:
    """
    End a wallet at ``at`` (default now), e.g. to revoke a right or close a budget.

    A scheduled plan-switch adjustment already due at ``at`` is applied first. The wallet's
    ``valid_until`` becomes ``at`` unless it already ends earlier, and a scheduled switch record not
    yet effective is dropped. No ledger entry is written and the balance is unchanged;
    :func:`archive_expired_wallets` archives the wallet later. Returns the closed wallet.

    Raises :class:`~allowances.errors.WalletNotFoundError` for an unknown or archived wallet.
    """
    at = at or utcnow()
    async with store.unit_of_work():
        locked = await store.lock_wallets([wallet_id])
        if not locked:
            raise WalletNotFoundError(f"No live wallet with id {wallet_id!r}")
        wallet = await _settle(store, locked[0], at)
        valid_until = wallet.valid_until if wallet.valid_until is not None and wallet.valid_until <= at else at
        wallet = replace(wallet, valid_until=valid_until, scheduled=None)
        await store.save_wallet(wallet)
        return wallet


async def consumed(store: Store, wallet_id: object, since: datetime, until: datetime) -> Decimal:
    """
    Net amount drawn from a wallet in ``[since, until]``: consumption minus the reversals of
    consumption booked in that interval. Credits, transfers, plan adjustments and their reversals do
    not count.
    """
    total = Decimal("0")
    kinds: dict = {}
    for txn in await store.transactions_for_wallet(wallet_id=wallet_id, since=since, until=until):
        if txn.kind == TransactionKind.CONSUMPTION:
            total -= txn.amount
        elif txn.kind == TransactionKind.STORNO and txn.amount > 0:
            # A positive storno reverses a consumption or a transfer debit; only the first counts.
            if txn.record_guid is not None and txn.record_guid not in kinds:
                kinds[txn.record_guid] = {
                    t.id: t.kind for t in await store.transactions_for_record(record_guid=txn.record_guid)
                }
            original_kind = kinds.get(txn.record_guid, {}).get(txn.storno_of_id, TransactionKind.CONSUMPTION)
            if original_kind == TransactionKind.CONSUMPTION:
                total -= txn.amount
    return total


async def plan_switch(
    store: Store,
    subjects: dict,
    open_wallets: Sequence[WalletSpec],
    effective_date: datetime | None = None,
) -> list[Wallet]:
    """
    Move subjects onto a different plan, atomically.

    Only wallets with ``source == "plan"`` take part. For each spec with ``on_switch`` ``ADJUST`` or
    ``TOP_UP``, the subject's plan wallet of the same type and currency is kept and adjusted (see
    :class:`~allowances.types.SwitchPolicy`); every other plan wallet valid at ``effective_date`` is
    closed then, and the remaining specs are opened from then.

    A future ``effective_date`` schedules the switch: closing and opening take effect through the
    wallets' validity dates, an adjustment applies on that date. A scheduled switch can be cancelled
    with :func:`cancel_scheduled_switch` until it takes effect, and a new switch for the same
    subject replaces it.

    Each spec is applied once per subject (one wallet each), also when the same subject is given under
    several keys.
    Returns the resulting wallets, kept or opened, per subject in spec order.

    Every wallet of the subjects that the switch may change is locked in one pass, in ascending id
    order, before any is changed.
    """
    now = utcnow()
    effective_date = effective_date or now
    scheduled = effective_date > now
    both_types = [WalletType.GRANT, WalletType.CONSUMABLE]

    # A subject given under several keys is switched once.
    unique_subjects = list(dict.fromkeys(subjects.values()))
    result: list[Wallet] = []
    async with store.unit_of_work():
        pending = {subject: await store.find_scheduled_wallets(subject=subject) for subject in unique_subjects}
        candidate_ids = [w.id for wallets in pending.values() for w in wallets]
        for subject in unique_subjects:
            candidate_ids += [
                w.id
                for w in await store.find_wallets(
                    subjects=[subject], wallet_types=both_types, currencies=None, at=effective_date
                )
            ]
        locked = await _lock(store, candidate_ids)

        for subject in unique_subjects:
            # Read under the locks; a wallet found only after locking was not locked and is left alone.
            scheduled_now = [w for w in await store.find_scheduled_wallets(subject=subject) if w.id in locked]
            await _resolve_scheduled(store, scheduled_now, now, cancel=True)
            current = [
                wallet
                for wallet in await store.find_wallets(
                    subjects=[subject], wallet_types=both_types, currencies=None, at=effective_date
                )
                if wallet.source == PLAN_SOURCE and wallet.id in locked
            ]
            kept: dict[int, Wallet] = {}
            for index, spec in enumerate(open_wallets):
                if spec.on_switch == SwitchPolicy.REPLACE:
                    continue
                taken = {wallet.id for wallet in kept.values()}
                match = next((w for w in current if w.id not in taken and _keepable(w, spec)), None)
                if match is not None:
                    kept[index] = match

            kept_ids = {wallet.id for wallet in kept.values()}
            for wallet in current:
                if wallet.id in kept_ids:
                    continue
                marker = (
                    {"kind": "close", "at": effective_date.isoformat(), "valid_until": _iso(wallet.valid_until)}
                    if scheduled
                    else None
                )
                await store.save_wallet(replace(wallet, valid_until=effective_date, scheduled=marker))

            for index, spec in enumerate(open_wallets):
                if index in kept and scheduled:
                    wallet = replace(kept[index], scheduled=_adjust_marker(spec, effective_date))
                    await store.save_wallet(wallet)
                    result.append(wallet)
                elif index in kept:
                    result.append(await _adjust(store, kept[index], spec, effective_date))
                else:
                    marker = {"kind": "open", "at": effective_date.isoformat()} if scheduled else None
                    result.append(await _open(store, subject, spec, PLAN_SOURCE, effective_date, scheduled=marker))
    return result


async def cancel_scheduled_switch(store: Store, subjects: dict) -> int:
    """
    Cancel the plan switch scheduled for these subjects that has not yet taken effect: closed wallets
    get their previous ``valid_until`` back, scheduled adjustments are dropped, and wallets it would
    have opened get ``valid_until`` = now, so they are never valid. Returns how many subjects had a switch cancelled.
    """
    now = utcnow()
    cancelled = 0
    async with store.unit_of_work():
        unique_subjects = list(dict.fromkeys(subjects.values()))
        found = [w.id for subject in unique_subjects for w in await store.find_scheduled_wallets(subject=subject)]
        locked = await _lock(store, found)
        for subject in unique_subjects:
            # Read under the locks; a wallet found only after locking was not locked and is left alone.
            wallets = [w for w in await store.find_scheduled_wallets(subject=subject) if w.id in locked]
            if await _resolve_scheduled(store, wallets, now, cancel=True):
                cancelled += 1
    return cancelled


async def effective_allowances(
    store: Store,
    subject: SubjectRef,
    *,
    at: datetime | None = None,
    wallet_types: Sequence[WalletType] | None = None,
    currencies: Sequence[str] | None = None,
) -> list[Allowance]:
    """
    Every wallet valid at ``at`` (default now) of ``subject`` and of the groups it belongs to,
    directly or transitively, with its holder, depth and effective balance.

    ``wallet_types`` defaults to both types, ``currencies`` ``None`` to every currency. Wallets are
    listed whatever their balance, zero and negative included. Ordered by depth, then by holder in
    :func:`groups_of` order, then by the store's wallet order. Nothing is locked or written.
    """
    at = at or utcnow()
    levels = await _levels(store, subject)
    holders = [holder for level in levels for holder in level]
    depths = {holder: depth for depth, level in enumerate(levels) for holder in level}
    position = {holder: index for index, holder in enumerate(holders)}
    found = await store.find_wallets(
        subjects=holders,
        wallet_types=list(wallet_types) if wallet_types is not None else [WalletType.GRANT, WalletType.CONSUMABLE],
        currencies=None if currencies is None else list(currencies),
        at=at,
    )
    wallets = [w for w in (_view(w, at) for w in found) if w.is_valid_at(at)]
    wallets.sort(key=lambda w: (depths[w.subject], position[w.subject]))
    return [
        Allowance(wallet=w, holder=w.subject, depth=depths[w.subject], balance=await effective_balance(store, w, at))
        for w in wallets
    ]


async def find_unattached_fulfillment_records(store: Store, older_than: datetime | None = None):
    """
    Fulfilment records with at least one consumption entry that has no attached object, limited to
    records created at or before ``older_than`` when given. Credit and transfer entries never make a record
    appear here.
    """
    return await store.records_with_unattached_transactions(older_than=older_than)


async def transactions_for_object(store: Store, obj: ObjectRef) -> list[Transaction]:
    """
    The ledger entries of one domain object, oldest first: every live entry attached to ``obj``
    (by :func:`attach`, or ``obj=`` of :func:`credit` and :func:`transfer`) and every storno that
    reverses one of them. The sum of their ``amount`` is the object's net effect on the ledger.

    A storno that reverses an entry of another object is left out, even when it is attached to
    ``obj``. Entries of archived wallets are not returned; an unknown object gives an empty list.

    Raises :class:`~allowances.errors.UnsupportedOperationError` when the store has no
    ``transactions_for_object``.
    """
    find = getattr(store, "transactions_for_object", None)
    if find is None:
        raise UnsupportedOperationError(f"{type(store).__name__} does not implement transactions_for_object")
    async with store.unit_of_work():
        attached = await find(obj=obj)
        originals = {t.id for t in attached if t.kind != TransactionKind.STORNO}
        entries = [t for t in attached if t.kind != TransactionKind.STORNO or t.storno_of_id in originals]
        seen = {t.id for t in entries}
        guids = list(dict.fromkeys(t.record_guid for t in attached if t.record_guid is not None))
        for guid in guids:
            for txn in await store.transactions_for_record(record_guid=guid):
                if txn.storno_of_id in originals and txn.id not in seen:
                    entries.append(txn)
                    seen.add(txn.id)
    return sorted(entries, key=lambda t: (t.created_at, t.id))


async def transactions_for_wallet(
    store: Store, wallet_id: object, *, since: datetime | None = None, until: datetime | None = None
) -> list[Transaction]:
    """
    The ledger entries of a live wallet booked in ``[since, until]``, stornos included, oldest first; ``None`` leaves
    a bound open. An archived or unknown wallet gives an empty list.
    """
    return await store.transactions_for_wallet(
        wallet_id=wallet_id,
        since=_EARLIEST if since is None else since,
        until=_LATEST if until is None else until,
    )


async def transactions_for_subject(
    store: Store,
    subject: SubjectRef,
    *,
    kinds: Sequence[TransactionKind] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[Transaction]:
    """
    The ledger entries of every live wallet ``subject`` holds, valid or not, booked in ``[since, until]`` (``None``
    leaves a bound open), ordered by ``(created_at, id)``. ``kinds`` limits the entries to those kinds. Wallets of
    the subject's groups and archived wallets are not included.

    Reads them with the store's optional ``transactions_for_subject`` in one call; without it, wallet by wallet.
    Raises :class:`~allowances.errors.UnsupportedOperationError` when the store has neither ``transactions_for_subject``
    nor ``subject_wallet_ids``.
    """
    wanted = None if kinds is None else list(dict.fromkeys(TransactionKind(kind) for kind in kinds))
    since = _EARLIEST if since is None else since
    until = _LATEST if until is None else until
    read = getattr(store, "transactions_for_subject", None)
    if read is not None:
        return await read(subject=subject, kinds=wanted, since=since, until=until)
    wallet_ids = getattr(store, "subject_wallet_ids", None)
    if wallet_ids is None:
        raise UnsupportedOperationError(f"{type(store).__name__} does not implement transactions_for_subject")
    entries = []
    async with store.unit_of_work():
        for wallet_id in await wallet_ids(subject=subject, actors=False):
            entries += await store.transactions_for_wallet(wallet_id=wallet_id, since=since, until=until)
    if wanted is not None:
        entries = [t for t in entries if t.kind in wanted]
    return sorted(entries, key=lambda t: (t.created_at, t.id))


async def is_reversed(store: Store, guid: uuid.UUID, *, lock: bool = False) -> bool:
    """
    Whether every entry of the fulfilment record ``guid``, in live and archived storage, is a storno or has one;
    ``True`` for a record without entries.

    ``lock=True`` locks the record as :func:`unfulfill` does, until the caller's unit of work ends, so a reversal or
    replacement decided on the answer is not raced by another one. Raises
    :class:`~allowances.errors.RecordNotFoundError` for an unknown ``guid`` and
    :class:`~allowances.errors.UnsupportedOperationError` when the store has no ``all_transactions_for_record``.
    """
    read_all = getattr(store, "all_transactions_for_record", None)
    if read_all is None:
        raise UnsupportedOperationError(f"{type(store).__name__} does not implement all_transactions_for_record")
    async with store.unit_of_work():
        if await store.get_record(guid, lock=lock) is None:
            raise RecordNotFoundError(f"No fulfillment record with guid {guid}")
        live, archived = await read_all(record_guid=guid)
        return not _unreversed([*live, *archived])


# -------------------------------------------------------------------------------------------------
# Membership
# -------------------------------------------------------------------------------------------------


async def groups_of(store: Store, subject: SubjectRef) -> list[SubjectRef]:
    """
    Every group ``subject`` is a member of, directly or through other groups: direct groups first,
    then their groups, breadth-first, each group once. Terminates on cyclic data; ``subject`` itself
    is never included.
    """
    return [group for level in (await _levels(store, subject))[1:] for group in level]


async def _levels(store: Store, subject: SubjectRef) -> list[list[SubjectRef]]:
    """``subject``, then its direct groups, then theirs, one list per level, each group once."""
    seen = {subject}
    levels = [[subject]]
    while True:
        groups_by_member: dict[SubjectRef, list[SubjectRef]] = {}
        for member, group in await store.memberships_of(members=levels[-1]):
            groups_by_member.setdefault(member, []).append(group)
        following = []
        for member in levels[-1]:
            for group in groups_by_member.get(member, []):
                if group not in seen:
                    seen.add(group)
                    following.append(group)
        if not following:
            return levels
        levels.append(following)


class _Walk:
    """
    ``starts`` and every subject reached from them by ``step`` (one call per level: a level's subjects in, their
    neighbours out), each once. ``returns`` is set once a step reaches one of ``starts``.
    """

    def __init__(
        self, starts: Sequence[SubjectRef], step: Callable[[list[SubjectRef]], Awaitable[list[SubjectRef]]]
    ) -> None:
        self.subjects = list(dict.fromkeys(starts))
        self.returns = False
        self._starts = set(self.subjects)
        self._seen = set(self.subjects)
        self._frontier = list(self.subjects)
        self._step = step

    @property
    def done(self) -> bool:
        return not self._frontier

    async def advance(self) -> None:
        following = []
        for subject in await self._step(self._frontier):
            self.returns = self.returns or subject in self._starts
            if subject not in self._seen:
                self._seen.add(subject)
                following.append(subject)
        self.subjects.extend(following)
        self._frontier = following

    async def finish(self) -> list[SubjectRef]:
        while not self.done:
            await self.advance()
        return self.subjects


def _upward(store: Store) -> Callable[[list[SubjectRef]], Awaitable[list[SubjectRef]]]:
    async def step(members: list[SubjectRef]) -> list[SubjectRef]:
        return [group for _member, group in await store.memberships_of(members=members)]

    return step


def _downward(store: Store) -> Callable[[list[SubjectRef]], Awaitable[list[SubjectRef]]] | None:
    """The step to the direct members, with the store's optional ``memberships_in``; ``None`` without it."""
    memberships_in = getattr(store, "memberships_in", None)
    if memberships_in is None:
        return None

    async def step(groups: list[SubjectRef]) -> list[SubjectRef]:
        return [member for member, _group in await memberships_in(groups=groups)]

    return step


class _ReadGrew(Exception):
    """Raised inside the savepoint of a locking pass whose read names a subject the pass did not lock."""

    def __init__(self, subjects: set[SubjectRef]) -> None:
        super().__init__()
        self.subjects = subjects


async def _lock_membership_graph(store: Store, read: Callable[[], Awaitable[tuple[set[SubjectRef], object]]]) -> object:
    """
    Run ``read()`` -> ``(subjects, value)``, lock the memberships of the subjects it names (:func:`_membership_lock`)
    in ascending ``str(subject)``, read again and return that read's ``value``. When the read under the locks names a
    subject not yet locked, the pass runs again over both sets; each pass runs in a nested unit of work, rolled back
    before the next one, so on PostgreSQL no pass waits while holding a lock out of ascending order. Without
    ``_membership_lock``: the membership lock, then one read. Correctness: "Membership locks" in the API reference.
    """
    lock = _membership_lock(store)
    if lock is None:
        await store.lock_memberships()
        return (await read())[1]
    wanted, value = await read()
    while True:
        try:
            async with store.unit_of_work():
                for subject in sorted(wanted, key=str):
                    await lock(subject=subject)
                subjects, value = await read()
                if not subjects <= wanted:
                    raise _ReadGrew(subjects)
        except _ReadGrew as grew:
            wanted |= grew.subjects
            continue
        return value


async def _cycle_read(store: Store, member: SubjectRef, group: SubjectRef) -> tuple[set[SubjectRef], bool]:
    """
    The subjects a cycle check of ``member`` joining ``group`` reads, with ``member`` and ``group``, and whether the
    membership would form a cycle. Walks down from ``member`` (its transitive members, with the store's
    ``memberships_in``) and up from ``group`` (its transitive groups), one level at a time, always advancing the walk
    that has reached fewer subjects (the downward one on a tie), and uses the first walk that ends: a member without
    members of its own reads one level, a team of many members joining a club reads up from the club.
    """
    up = _Walk([group], _upward(store))
    downward = _downward(store)
    down = _Walk([member], downward) if downward is not None else None
    while True:
        if down is not None and len(down.subjects) <= len(up.subjects):
            await down.advance()
            if down.done:
                return {*down.subjects, group}, group in down.subjects
        else:
            await up.advance()
            if up.done:
                return {*up.subjects, member}, member in up.subjects


async def add_member(store: Store, member: SubjectRef, group: SubjectRef) -> None:
    """
    Make ``member`` a direct member of ``group``. An existing membership is left as it is.

    Raises :class:`~allowances.errors.MembershipCycleError` when ``member`` is ``group`` or ``group`` is already,
    directly or transitively, a member of ``member``. The check runs under the membership locks
    (``lock_memberships_of``) of ``member``, ``group`` and the subjects it reads (the transitive members of ``member``
    or the transitive groups of ``group``), so two concurrent additions cannot form a cycle together, and additions in
    unconnected parts of the membership graph do not wait for each other. A store without ``lock_subject`` and
    ``lock_memberships_of`` takes the membership lock instead.
    """
    if member == group:
        raise MembershipCycleError(f"{member} cannot become a member of {group}: it would form a cycle")
    async with store.unit_of_work():

        async def read() -> tuple[set[SubjectRef], bool]:
            return await _cycle_read(store, member, group)

        if await _lock_membership_graph(store, read):
            raise MembershipCycleError(f"{member} cannot become a member of {group}: it would form a cycle")
        if (member, group) in await store.memberships_of(members=[member]):
            return
        await store.add_membership(member=member, group=group)


async def remove_member(store: Store, member: SubjectRef, group: SubjectRef) -> bool:
    """
    Remove the direct membership of ``member`` in ``group``. Returns whether it existed. Locks the memberships of
    ``member`` and ``group`` (a store without ``lock_subject`` and ``lock_memberships_of``: the membership lock).
    """
    async with store.unit_of_work():
        await _lock_memberships_of(store, [member, group])
        return await store.remove_membership(member=member, group=group)


# -------------------------------------------------------------------------------------------------
# Merging subjects
# -------------------------------------------------------------------------------------------------


async def _merge_read(store: Store, old: SubjectRef, new: SubjectRef) -> tuple[set[SubjectRef], bool]:
    """
    The subjects a merge of ``old`` into ``new`` locks and whether ``old`` and ``new`` taken as one subject would be,
    directly or transitively, a group of itself. The subjects are ``old``, ``new``, their transitive groups (read by
    the cycle check) and, with the store's ``memberships_in``, the direct members of ``old``, whose memberships the
    merge rewrites.
    """
    up = _Walk([old, new], _upward(store))
    subjects = set(await up.finish())
    downward = _downward(store)
    if downward is not None:
        subjects.update(await downward([old]))
    return subjects, up.returns


def _consolidable(wallet: Wallet, at: datetime) -> bool:
    """
    Whether ``wallet`` takes part in consolidation: valid at ``at``, with a stored balance, no allotment and a
    ``source`` other than ``"plan"`` (a plan switch closes it; an archived plan wallet keeps a validity no switch ends).
    """
    return (
        wallet.source != PLAN_SOURCE and wallet.is_valid_at(at) and not wallet.reset_config and wallet.allotment is None
    )


def _same_kind(a: Wallet, b: Wallet) -> bool:
    return (a.wallet_type, a.currency, a.source, a.overdraft_limit, a.valid_until) == (
        b.wallet_type,
        b.currency,
        b.source,
        b.overdraft_limit,
        b.valid_until,
    )


async def _consolidate(store: Store, old: SubjectRef, new: SubjectRef, locked: dict, at: datetime) -> None:
    """
    Settle each consolidable wallet of ``old`` into the oldest consolidable wallet of ``new`` of the same kind and
    archive it. ``locked`` holds the locked wallets of both subjects by id.
    """
    wallets = [await _settle(store, w, at) for w in locked.values() if w.subject in (old, new)]
    wallets = sorted((w for w in wallets if _consolidable(w, at)), key=lambda w: (w.created_at, w.id))
    targets = [w for w in wallets if w.subject == new]
    record = None
    for source in (w for w in wallets if w.subject == old):
        index = next((i for i, target in enumerate(targets) if _same_kind(source, target)), None)
        if index is None:
            continue
        target = targets[index]
        if source.balance != 0:
            record = record or await store.get_or_create_record()
            for wallet, amount in ((source, _negated(source.balance)), (target, source.balance)):
                await store.create_transaction(
                    wallet_id=wallet.id,
                    kind=TransactionKind.TRANSFER,
                    amount=amount,
                    record_guid=record.guid,
                    at=at,
                    actor=new,
                )
            balance = target.balance + source.balance
            first_overdraft = target.first_overdraft_at
            if balance < 0:
                dates = [d for d in (target.first_overdraft_at, source.first_overdraft_at) if d is not None]
                first_overdraft = min(dates, default=at)
            target = replace(target, balance=balance, first_overdraft_at=first_overdraft)
            await store.save_wallet(target)
            targets[index] = target
        # The emptied wallet keeps its validity: a reversal of an entry on it restores it with the refund.
        emptied = replace(source, balance=_ZERO)
        await store.save_wallet(emptied)
        await store.archive_wallet(emptied)


async def reassign_subject(
    store: Store, old: SubjectRef, new: SubjectRef, *, actors: bool = True, consolidate: bool = False
) -> None:
    """
    Move every wallet, modifier and membership of ``old`` to ``new``, and with ``actors`` the actor of every ledger
    entry made by ``old``, in one unit of work. ``old == new`` changes nothing.

    With ``consolidate``, a wallet of ``old`` valid now is first settled into the oldest wallet of ``new`` of the same
    type, currency, source, ``overdraft_limit`` and ``valid_until``: its balance, negative too, moves there as a pair of
    ``TRANSFER`` entries with the actor ``new``, and the emptied wallet is archived with its validity unchanged, so
    :func:`unfulfill` of an earlier entry on it restores it under ``new``. Plan wallets (``source == "plan"``), windowed
    wallets and wallets with an ``allotment`` are not consolidated; they move like the others, and the next
    :func:`plan_switch` of ``new`` closes the plan wallets.

    ``old`` and ``new`` are locked with ``lock_subject``, then the memberships of ``old``, ``new``, their transitive
    groups and the direct members of ``old`` with ``lock_memberships_of``. The wallets of ``old`` (with ``actors`` also
    those holding an entry made by ``old``, with ``consolidate`` also the live wallets of ``new``) are locked one at a
    time in ascending id, archived ones with the store's optional ``archived_wallet_ids`` and ``lock_archived_wallet``,
    so an :func:`unfulfill` that restores an archived wallet of ``old`` waits for the merge and restores it under
    ``new``.

    Raises :class:`~allowances.errors.MembershipCycleError` when the merged memberships would form a cycle, and
    :class:`~allowances.errors.UnsupportedOperationError` when the store has no ``subject_wallet_ids`` or
    ``reassign_subject``; nothing is changed then.
    """
    if old == new:
        return
    wallet_ids = getattr(store, "subject_wallet_ids", None)
    reassign = getattr(store, "reassign_subject", None)
    if wallet_ids is None or reassign is None:
        raise UnsupportedOperationError(f"{type(store).__name__} does not implement reassign_subject")
    async with store.unit_of_work():
        await _lock_subjects(store, [old, new])

        async def read() -> tuple[set[SubjectRef], bool]:
            return await _merge_read(store, old, new)

        if await _lock_membership_graph(store, read):
            raise MembershipCycleError(f"{old} cannot be merged into {new}: their memberships would form a cycle")
        read_archived = getattr(store, "archived_wallet_ids", None)
        take_archived = getattr(store, "lock_archived_wallet", None)

        async def held_by_old() -> list[object]:
            ids = await wallet_ids(subject=old, actors=actors)
            if read_archived is not None and take_archived is not None:
                ids = [*ids, *await read_archived(subject=old, actors=actors)]
            return ids

        async def gone(wallet_id: object) -> bool:
            return wallet_id not in await held_by_old()

        ids = await held_by_old()
        if consolidate:
            ids = [*ids, *await wallet_ids(subject=new, actors=False)]
        # Archived wallets are locked with the live ones, in one ascending pass, so a concurrent unfulfill does not
        # restore one under ``old`` while the merge runs.
        locked, _ = await _hold(
            store,
            ids,
            (lambda wallet_id: take_archived(wallet_id=wallet_id)) if take_archived is not None else None,
            gone,
        )
        if consolidate:
            await _consolidate(store, old, new, locked, utcnow())
        await reassign(old=old, new=new, actors=actors)
