"""
The storage port.

The persistence interface of the engine. Implementations shipped with the library:
:class:`allowances.backends.memory.MemoryStore`, ``allowances_django.store.DjangoStore`` (Django ORM, for the
asynchronous API), ``allowances_django.sync.store.DjangoStore`` (Django ORM, never suspends) and
``allowances_adorm.store.AdormStore`` (adorm).

Every implementation guarantees:

**Ordering.** Wallets are returned oldest first, by ``(created_at, id)``. The engine uses this order
as the tie-breaker within one ``fulfillment_order`` step; an unstable order makes draws
non-deterministic.

**Locking.** ``unit_of_work()`` must make everything inside it atomic, and a locked read must
prevent a concurrent operation from changing the same rows until the block ends. Without both, two
concurrent ``fulfill()`` calls can read the same balance and overdraw it. A backend that cannot
lock states this limitation in its documentation.

**Lock order.** An engine operation locks every wallet it changes before reading the balances it relies on, in
ascending wallet id, so two operations never wait for each other in a cycle. Wallet ids of one store must therefore
be mutually comparable. Most operations lock all their wallets in one :meth:`Store.lock_wallets` call, which takes the
locks in ascending id. ``unfulfill`` and ``reassign_subject`` also take archived wallets, and lock one wallet at a time
in ascending id: the live wallet with ``lock_wallets``, otherwise the archived one with ``restore_wallet`` or
``lock_archived_wallet``, both of which lock the wallet's archive row. A wallet found in neither storage was moved by
the operation they waited for, and is taken again from where it is now.
Subjects (``lock_subject``, ascending ``str(subject)`` within one call) are locked before the memberships of subjects
(``lock_memberships_of``, ascending ``str(subject)`` within one pass), these before the membership lock
(``lock_memberships``, taken only by a store without them), all of them before a fulfilment record, and a fulfilment
record before its wallets. ``add_member``, ``remove_member`` and ``reassign_subject`` lock the memberships of the
subjects whose memberships they read or change; a membership change committed between their read and their locks adds
a further pass (see the lock order in the API reference).
``attach_object`` and ``reassign_subject`` lock the transactions they change in ascending id before changing them.

**Execution.** Every method except ``unit_of_work`` is a coroutine function; ``unit_of_work`` returns an
asynchronous context manager. A store whose methods and context manager never suspend (their bodies await
nothing that yields to the event loop) also serves the synchronous API, :mod:`allowances.sync`, which runs
the engine's coroutines without an event loop. A store that suspends works only with the asynchronous API.

**Reversal link.** Every :class:`~allowances.types.Transaction` a read method returns carries ``reversed_by_id``, the
id of the storno whose ``storno_of_id`` is the entry, read in the same query. A store that leaves it ``None`` serves
every engine function; its callers see no entry as reversed.

A backend raises :class:`allowances.errors.UnsupportedOperationError` for an operation it does not
support.

**Optional methods.** A store may also implement the methods below. They are not members of the
:class:`Store` protocol, so ``isinstance(store, Store)`` does not depend on them. The engine looks each one
up on the store; the function that needs a missing one raises
:class:`~allowances.errors.UnsupportedOperationError`, every other function works. A missing ``lock_subject`` or
``lock_memberships_of`` raises nothing: the functions that use it take ``lock_memberships`` instead. A missing
``memberships_in`` raises nothing: ``add_member`` then reads only upward.

``async def transactions_for_object(self, *, obj: ObjectRef) -> list[Transaction]``
    Every live transaction whose ``obj`` equals ``obj``, ordered by ``(created_at, id)``. Used by
    :func:`allowances.engine.transactions_for_object`.

``async def all_transactions_for_record(self, *, record_guid: uuid.UUID) -> tuple[list[Transaction], list[Transaction]]``
    The live and the archived transactions of the record ``record_guid``, storno rows included, each list ordered by
    ``(created_at, id)``, read in one statement, so a transaction moved between the storages meanwhile is in exactly
    one of the lists. Archived transactions carry the ``id``, ``wallet_id`` and ``storno_of_id`` they had in live
    storage; ``reversed_by_id`` of both lists comes from the record's stornos. A live transaction whose wallet does
    not exist is left out. Used by :func:`allowances.engine.is_reversed` and :func:`allowances.engine.unfulfill`.

``async def restore_wallet(self, *, wallet_id: object) -> Wallet | None``
    Move the archived wallet ``wallet_id`` and its transactions back to live storage under the ids they had there,
    delete the archived rows and return the live wallet (``scheduled`` empty); ``None`` when no archived wallet has
    that id. The archive row is locked first: a concurrent call for the wallet waits until the unit of work of the
    first ends, and then returns ``None`` (archived again, the wallet has a new archive row, which a next call
    restores). Used by :func:`allowances.engine.unfulfill` inside a unit of work, in its ascending pass over wallet
    ids.

``async def find_drained_wallets(self, *, idle_since: datetime) -> list[Wallet]``
    Live wallets with ``balance <= 0``, a ``source`` other than ``"plan"`` and without ``reset_config``,
    ``overdraft_limit``, ``allotment`` and ``scheduled`` (``None`` or empty) that hold at least one transaction, the
    newest of which is dated at or before ``idle_since``; ordered by ``(created_at, id)``. Used by
    :func:`allowances.engine.archive_expired_wallets`.

``async def transactions_for_subject(self, *, subject: SubjectRef, kinds: Sequence[TransactionKind] | None, since: datetime, until: datetime) -> list[Transaction]``
    The transactions of every live wallet ``subject`` holds, valid or not, booked in ``[since, until]``, of one of
    ``kinds`` (``None``: every kind), ordered by ``(created_at, id)``, in one read. Used by
    :func:`allowances.engine.transactions_for_subject`, which without it reads wallet by wallet.

``async def subject_wallet_ids(self, *, subject: SubjectRef, actors: bool) -> list[object]``
    Ids of every live wallet of ``subject``, valid or not, and with ``actors`` also of every live wallet holding a
    transaction whose actor is ``subject``; ascending, each once. Used by :func:`allowances.engine.reassign_subject`,
    together with ``reassign_subject``, and by :func:`allowances.engine.transactions_for_subject` without the store's
    ``transactions_for_subject``.

``async def reassign_subject(self, *, old: SubjectRef, new: SubjectRef, actors: bool) -> None``
    Replace ``old`` with ``new`` as the subject of every live and archived wallet and every modifier, and as member
    and as group of every membership; a membership that would then exist twice is deleted, the one ``new`` already
    had is kept. With ``actors``, replace ``old`` with ``new`` as the actor of every live and archived transaction.
    The engine calls it inside a unit of work, after ``lock_subject`` for both subjects, ``lock_memberships_of`` for
    both subjects, their transitive groups and the direct members of ``old`` (without these methods
    ``lock_memberships``), a cycle check and the locks of the wallets ``subject_wallet_ids`` and
    ``archived_wallet_ids`` returned (with consolidation also of ``new``'s live wallets, whose matching wallets have
    then received the balances of ``old``'s archived ones); ``old`` and ``new`` differ and their merged memberships
    form no cycle.

``async def archived_wallet_ids(self, *, subject: SubjectRef, actors: bool) -> list[object]``
    Ids, as they were in live storage, of every archived wallet of ``subject``, and with ``actors`` also of every
    archived wallet holding a transaction whose actor is ``subject``; ascending, each once.

``async def lock_archived_wallet(self, *, wallet_id: object) -> Wallet | None``
    Lock the archive row of the wallet ``wallet_id`` until the unit of work ends, as ``restore_wallet`` does, and
    return the archived wallet; ``None`` when no archived wallet has that id. Used with ``archived_wallet_ids`` by
    :func:`allowances.engine.reassign_subject`, which without them locks only live wallets.

``async def lock_subject(self, *, subject: SubjectRef) -> None``
    Serialise ``acquire_wallet`` and ``reassign_subject`` on ``subject`` until the unit of work ends. Used by
    :func:`allowances.engine.acquire_wallet`, :func:`allowances.engine.reassign_subject` (both subjects, in ascending
    ``str(subject)``) and :func:`allowances.engine.lock_subjects`, before any other lock. Without it these functions
    take ``lock_memberships`` instead.

``async def lock_memberships_of(self, *, subject: SubjectRef) -> None``
    Serialise the membership changes that read or change the memberships of ``subject`` until the unit of work ends;
    a lock of its own, independent of ``lock_subject``. Used, only on a store that also has ``lock_subject``, by
    :func:`allowances.engine.add_member`, :func:`allowances.engine.remove_member`,
    :func:`allowances.engine.reassign_subject` and :func:`allowances.engine.lock_subjects`, after ``lock_subject`` and
    before any wallet, in ascending ``str(subject)`` within one pass. Without it these functions take
    ``lock_memberships`` instead.

``async def memberships_in(self, *, groups: Sequence[SubjectRef]) -> list[tuple[SubjectRef, SubjectRef]]``
    Direct ``(member, group)`` pairs whose group is any of ``groups``, ordered by creation, oldest first. Used by
    :func:`allowances.engine.add_member` to walk down from the member (see the walk choice in the API reference) and
    by :func:`allowances.engine.reassign_subject`, which locks the memberships of the direct members of ``old``.
"""

from __future__ import annotations

import uuid

from contextlib import AbstractAsyncContextManager
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable, Sequence

from allowances.types import (
    FulfillmentRecord,
    ObjectRef,
    PLAN_SOURCE,
    SubjectRef,
    Transaction,
    TransactionKind,
    Wallet,
    WalletType,
)


@runtime_checkable
class Store(Protocol):
    """The persistence operations the engine uses."""

    # -- transactions / locking ----------------------------------------------------------------

    def unit_of_work(self) -> AbstractAsyncContextManager[None]:
        """
        An asynchronous context manager (``async with store.unit_of_work():``) that makes everything
        inside the block atomic: it all commits, or none of it does. Blocks nest: the engine opens one,
        possibly inside a block the caller opened. A nested block that raises discards its own writes and
        leaves the outer block's intact.
        """
        ...

    # -- wallets -------------------------------------------------------------------------------

    async def find_wallets(
        self,
        *,
        subjects: Sequence[SubjectRef],
        wallet_types: Sequence[WalletType],
        currencies: Sequence[str] | None,
        at: datetime,
        lock: bool = False,
    ) -> list[Wallet]:
        """
        Wallets belonging to any of ``subjects``, of any of ``wallet_types``, in any of
        ``currencies`` (``None``: every currency), valid at ``at`` — ordered by ``(created_at, id)``.

        "Valid at" means ``valid_from`` is null or ``<= at``, and ``valid_until`` is null or ``> at``.
        """
        ...

    async def lock_wallets(self, wallet_ids: Sequence[object]) -> list[Wallet]:
        """
        Lock the given live wallets in ascending id order and return their current state in that
        order. Ids of archived or unknown wallets are omitted; a duplicated id is returned once.
        """
        ...

    async def get_wallet(self, wallet_id: object, *, lock: bool = False) -> Wallet | None:
        """
        Fetch one wallet by id; ``None`` for an archived or unknown wallet.
        """
        ...

    async def save_wallet(self, wallet: Wallet) -> None:
        """
        Persist a wallet's mutable fields: ``balance``, ``first_overdraft_at``, ``valid_from``,
        ``valid_until``, ``overdraft_limit``, ``reset_config``, ``allotment`` and ``scheduled``.
        """
        ...

    async def create_wallet(
        self,
        *,
        subject: SubjectRef,
        wallet_type: WalletType,
        currency: str,
        balance: Decimal,
        overdraft_limit: Decimal | None = None,
        reset_config: dict | None = None,
        valid_from: datetime | None = None,
        valid_until: datetime | None = None,
        source: str = PLAN_SOURCE,
        allotment: Decimal | None = None,
        scheduled: dict | None = None,
    ) -> Wallet:
        """Open a new wallet and return it, with ``id`` and ``created_at`` filled in."""
        ...

    async def find_scheduled_wallets(self, *, subject: SubjectRef, lock: bool = False) -> list[Wallet]:
        """
        Every wallet of ``subject`` whose ``scheduled`` is set, valid or not, ordered by
        ``(created_at, id)``.
        """
        ...

    async def find_expired_wallets(self, *, at: datetime, lock: bool = False) -> list[Wallet]:
        """Wallets whose ``valid_until`` is set and ``<= at``, ordered by ``(created_at, id)``."""
        ...

    async def archive_wallet(self, wallet: Wallet) -> None:
        """
        Move a wallet and its transactions to the backend's archive and delete the live rows. The
        archive format is backend-specific; it keeps the wallet's and the transactions' ids, which
        the optional ``restore_wallet`` and ``all_transactions_for_record`` return.
        """
        ...

    # -- ledger --------------------------------------------------------------------------------

    async def sum_transactions(self, *, wallet_id: object, since: datetime, until: datetime) -> Decimal:
        """
        Sum of ``amount`` over the wallet's transactions in ``[since, until]``, or zero if there
        are none. Runs on every fulfilment against a windowed wallet; implementations answer it with
        an indexed query.
        """
        ...

    async def transactions_for_wallet(
        self, *, wallet_id: object, since: datetime, until: datetime
    ) -> list[Transaction]:
        """The wallet's transactions in ``[since, until]``, ordered by ``(created_at, id)``."""
        ...

    async def create_transaction(
        self,
        *,
        wallet_id: object,
        kind: TransactionKind,
        amount: Decimal,
        record_guid: uuid.UUID | None = None,
        feature: str = "",
        storno_of_id: object = None,
        at: datetime | None = None,
        actor: SubjectRef | None = None,
        metadata: dict | None = None,
    ) -> Transaction:
        """
        Append a ledger entry. ``amount`` is signed; ``actor`` is the subject on whose behalf the
        entry is made.

        ``metadata`` is the application's JSON-serialisable data for the entry. The store persists it
        unchanged and returns it on every :class:`~allowances.types.Transaction` it reads.

        A transaction is stornoed at most once; the backend enforces this with a uniqueness
        constraint on ``storno_of_id``. Without it, two concurrent reversals refund twice.
        """
        ...

    async def transactions_for_record(self, *, record_guid: uuid.UUID, lock: bool = False) -> list[Transaction]:
        """
        Every transaction under one fulfilment record, storno rows included, ordered by
        ``(created_at, id)``.
        """
        ...

    async def attach_object(self, *, transaction_ids: Sequence[object], obj: ObjectRef) -> None:
        """Set ``obj`` on the given transactions, locking them in ascending id first."""
        ...

    # -- fulfilment records -------------------------------------------------------------------

    async def get_or_create_record(self, guid: uuid.UUID | None = None) -> FulfillmentRecord:
        """
        Fetch the record with this ``guid``, creating it if absent. ``guid=None`` always creates a
        new record with a new guid.
        """
        ...

    async def get_record(self, guid: uuid.UUID, *, lock: bool = False) -> FulfillmentRecord | None:
        """
        Fetch a record, or ``None``. ``lock=True`` serialises concurrent operations on the record,
        so two concurrent ``unfulfill()`` calls cannot reverse the same transaction twice.
        """
        ...

    async def records_with_unattached_transactions(
        self, *, older_than: datetime | None = None
    ) -> list[FulfillmentRecord]:
        """
        Records holding at least one ``CONSUMPTION`` transaction without an attached domain object
        (the business operation may have failed before ``attach()``). Transactions of other kinds
        (grants, transfers) do not make a record match.
        """
        ...

    # -- memberships ---------------------------------------------------------------------------

    async def add_membership(self, *, member: SubjectRef, group: SubjectRef) -> None:
        """Record that ``member`` is a direct member of ``group``. The pair is stored at most once."""
        ...

    async def remove_membership(self, *, member: SubjectRef, group: SubjectRef) -> bool:
        """Remove the direct membership of ``member`` in ``group``. Returns whether it existed."""
        ...

    async def memberships_of(self, *, members: Sequence[SubjectRef]) -> list[tuple[SubjectRef, SubjectRef]]:
        """
        Direct ``(member, group)`` pairs whose member is any of ``members``, ordered by creation,
        oldest first.
        """
        ...

    async def lock_memberships(self) -> None:
        """
        Take the store-wide membership lock for the rest of the current unit of work, on every database the backend
        supports: a second unit of work that takes it waits. The engine takes it in place of the optional
        ``lock_subject`` and ``lock_memberships_of`` on a store without them; on a store with both, no engine function
        takes it, so it does not exclude membership changes or ``acquire_wallet``.
        """
        ...

    # -- modifiers -----------------------------------------------------------------------------

    async def find_modifier_factors(
        self, *, feature: str, subjects: Sequence[SubjectRef], at: datetime
    ) -> list[Decimal]:
        """
        Factors of every modifier for ``feature`` that applies to any of ``subjects`` at ``at``: ``valid_from``
        null or ``<= at``, ``valid_until`` null or ``> at``.
        """
        ...
