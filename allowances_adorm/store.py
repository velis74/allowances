"""
The adorm implementation of :class:`allowances.store.Store`.

Every method runs its queries through adorm on the event loop: on adorm's Django driver (the Django ORM on a thread
of a pool slot) or on its native PostgreSQL driver (asyncpg, no threads). The models are
:mod:`allowances_adorm.models`, generated from ``allowances_django.models``; the tables and migrations are
``allowances_django``'s.

The methods suspend, so the store serves only the asynchronous API (:mod:`allowances`), not :mod:`allowances.sync`.
"""

from __future__ import annotations

import uuid

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import AsyncIterator, Sequence

import adorm

from adorm import F, OuterRef, Q, Subquery, Sum, Value
from adorm.settings import profiles

from allowances.types import (
    FulfillmentRecord as CoreRecord,
    ObjectRef,
    PLAN_SOURCE,
    SubjectRef,
    Transaction as CoreTransaction,
    TransactionKind,
    Wallet as CoreWallet,
    WalletType,
)
from allowances_adorm.models.allowances import (
    AllowancesLock,
    FulfillmentRecord,
    LicenseModifier,
    Membership,
    Transaction,
    TransactionArchive,
    Wallet,
    WalletArchive,
)
from allowances_django.ledger_rows import RECORD_COLUMNS, record_transactions
from allowances_django.locks import MEMBERSHIP_LOCK_NAME, memberships_lock_name, subject_lock_name

_NO_KEY_LOCK = "clause.select_for_update.no_key"


# The asyncpg driver runs no Django field defaults, so the store sets timestamps.
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _validity_q(at: datetime) -> Q:
    """Rows valid at ``at``, as ``Wallet.is_valid_at`` in ``allowances/types.py``: ``[valid_from, valid_until)``."""
    return (Q(valid_from__isnull=True) | Q(valid_from__lte=at)) & (Q(valid_until__isnull=True) | Q(valid_until__gt=at))


def _subject_q(subjects: Sequence[SubjectRef]) -> Q:
    query = Q()
    for subject in subjects:
        query |= Q(subject_type=subject.type, subject_id=subject.id)
    return query


def _wallet_pks(wallet_ids) -> list[int]:
    """The wallet ids as primary-key values (``'5'`` and ``5`` are one id); ids that cannot be one are dropped."""
    pks = set()
    for wallet_id in wallet_ids:
        if isinstance(wallet_id, bool):
            continue
        try:
            pks.add(int(wallet_id))
        except (TypeError, ValueError):
            continue
    return list(pks)


def _decimal(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def to_wallet(row: Wallet) -> CoreWallet:
    """Row to value object."""
    return CoreWallet(
        id=row.id,
        subject=SubjectRef(row.subject_type, row.subject_id),
        wallet_type=WalletType(row.wallet_type),
        currency=row.currency,
        balance=row.balance,
        created_at=row.created_at,
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        overdraft_limit=row.overdraft_limit,
        first_overdraft_at=row.first_overdraft_at,
        reset_config=row.reset_config,
        source=row.source,
        allotment=row.allotment,
        scheduled=row.scheduled,
    )


def to_transaction(row: Transaction, record_guid: uuid.UUID | None) -> CoreTransaction:
    """
    Row to value object; ``record_guid`` is the guid of the row's fulfilment record. ``reversed_by_id`` comes from
    the :meth:`AdormStore._transactions` annotation; ``None`` without it.
    """
    return CoreTransaction(
        id=row.id,
        wallet_id=row.wallet_id,
        kind=TransactionKind(row.kind),
        amount=row.amount,
        created_at=row.created_at,
        record_guid=record_guid,
        feature=row.feature,
        storno_of_id=row.storno_of_id,
        obj=ObjectRef(row.object_type, row.object_id) if row.object_type else None,
        actor=SubjectRef(row.actor_type, row.actor_id) if row.actor_type else None,
        metadata=row.metadata,
        reversed_by_id=getattr(row, "reversed_by_id", None),
    )


def archived_to_wallet(row: WalletArchive) -> CoreWallet:
    """Archive row to value object, with the id the wallet had in live storage."""
    return CoreWallet(
        id=row.original_wallet_id,
        subject=SubjectRef(row.subject_type, row.subject_id),
        wallet_type=WalletType(row.wallet_type),
        currency=row.currency,
        balance=row.final_balance,
        created_at=row.original_created_at,
        valid_from=row.valid_from,
        valid_until=row.valid_until,
        overdraft_limit=row.overdraft_limit,
        first_overdraft_at=row.first_overdraft_at,
        reset_config=row.reset_config,
        source=row.source,
        allotment=row.allotment,
    )


def to_record(row: FulfillmentRecord) -> CoreRecord:
    return CoreRecord(guid=row.guid, created_at=row.created_at)


class AdormStore:
    """
    A Store over the adorm models in :mod:`allowances_adorm.models`.

    ``using`` names the adorm connection profile. Without it, each call runs on adorm's current session
    (``adorm.current_session()``), so the store's work joins an ``adorm.atomic()`` block the caller has open on that
    session. With it, the store runs on the session ``(using, session_name)``.

    Holds no connection; caches fulfilment record guid → primary key.
    """

    def __init__(self, using: str | None = None, *, session_name: str = "default"):
        #: The adorm profile; ``None`` for the current session.
        self.using = using
        self._session = None if using is None else adorm.create_session(using, session_name)
        self._record_ids: dict[uuid.UUID, int] = {}

    # -- helpers -------------------------------------------------------------------------------

    def session(self) -> adorm.Session:
        """The adorm session the next call runs on."""
        return self._session if self._session is not None else adorm.current_session()

    def _m(self, model):
        return self.session().bind(model)

    async def _has(self, construct: str) -> bool:
        """Whether the session's profile supports ``construct`` (an adorm construct name)."""
        profile = await profiles.resolve(self.session().using)
        return construct in profile.get_driver().capabilities_for(profile).constructs

    async def _lock_in_id_order(self, rows) -> None:
        """
        Lock the selected rows with ``FOR NO KEY UPDATE`` in ascending id where the profile supports it. An
        ``UPDATE`` alone locks its rows in scan order, and two of them over the same rows in different orders deadlock.
        """
        if await self._has(_NO_KEY_LOCK):
            [pk async for pk in rows.select_for_update(no_key=True).order_by("id").values_list("id", flat=True)]

    async def _record_id(self, guid: uuid.UUID | None) -> int | None:
        if guid is None:
            return None
        if guid not in self._record_ids:
            pk = await self._m(FulfillmentRecord).filter(guid=guid).values_list("id", flat=True).first()
            if pk is None:
                return None
            self._record_ids[guid] = pk
        return self._record_ids[guid]

    async def _record_guids(self, record_ids) -> dict[int, uuid.UUID]:
        ids = {record_id for record_id in record_ids if record_id is not None}
        if not ids:
            return {}
        rows = self._m(FulfillmentRecord).filter(id__in=list(ids)).values_list("id", "guid")
        return {pk: guid async for pk, guid in rows}

    def _transactions(self):
        """Transaction rows with ``reversed_by_id``, the id of the row's storno, read in the same query."""
        stornos = Transaction.objects.filter(storno_of_id=OuterRef("id")).values("id")[:1]
        return self._m(Transaction).annotate(reversed_by_id=Subquery(stornos))

    async def _wallets(self, qs) -> list[CoreWallet]:
        return [to_wallet(row) async for row in qs]

    # -- transactions / locking ----------------------------------------------------------------

    @asynccontextmanager
    async def unit_of_work(self) -> AsyncIterator[None]:
        """An ``adorm.atomic()`` block on the session; a nested block is a savepoint."""
        async with self.session().atomic():
            yield

    async def lock_wallets(self, wallet_ids: Sequence[object]) -> list[CoreWallet]:
        ids = _wallet_pks(wallet_ids)
        if not ids:
            return []
        # ORDER BY under FOR UPDATE makes PostgreSQL take the row locks in ascending id order.
        return await self._wallets(self._m(Wallet).filter(id__in=ids).order_by("id").select_for_update())

    # -- wallets -------------------------------------------------------------------------------

    async def find_wallets(
        self,
        *,
        subjects: Sequence[SubjectRef],
        wallet_types: Sequence[WalletType],
        currencies: Sequence[str] | None,
        at: datetime,
        lock: bool = False,
    ) -> list[CoreWallet]:
        if not subjects or not wallet_types or (currencies is not None and not currencies):
            return []
        qs = (
            self._m(Wallet)
            .filter(_subject_q(subjects))
            .filter(wallet_type__in=[str(wallet_type) for wallet_type in wallet_types])
            .filter(_validity_q(at))
            .order_by("created_at", "id")
        )
        if currencies is not None:
            qs = qs.filter(currency__in=list(currencies))
        if lock:
            qs = qs.select_for_update()
        return await self._wallets(qs)

    async def get_wallet(self, wallet_id: object, *, lock: bool = False) -> CoreWallet | None:
        ids = _wallet_pks([wallet_id])
        if not ids:
            return None
        qs = self._m(Wallet).filter(id=ids[0])
        if lock:
            qs = qs.select_for_update()
        row = await qs.first()
        return to_wallet(row) if row else None

    async def save_wallet(self, wallet: CoreWallet) -> None:
        await (
            self._m(Wallet)
            .filter(id=wallet.id)
            .update(
                balance=wallet.balance,
                first_overdraft_at=wallet.first_overdraft_at,
                valid_from=wallet.valid_from,
                valid_until=wallet.valid_until,
                overdraft_limit=wallet.overdraft_limit,
                reset_config=wallet.reset_config,
                allotment=wallet.allotment,
                scheduled=wallet.scheduled,
                updated_at=_now(),
            )
        )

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
    ) -> CoreWallet:
        now = _now()
        row = await self._m(Wallet).create(
            subject_type=subject.type,
            subject_id=subject.id,
            wallet_type=str(wallet_type),
            currency=currency,
            balance=_decimal(balance),
            overdraft_limit=_decimal(overdraft_limit),
            reset_config=reset_config,
            valid_from=valid_from,
            valid_until=valid_until,
            source=source,
            allotment=_decimal(allotment),
            scheduled=scheduled,
            created_at=now,
            updated_at=now,
        )
        return to_wallet(row)

    async def find_scheduled_wallets(self, *, subject: SubjectRef, lock: bool = False) -> list[CoreWallet]:
        qs = (
            self._m(Wallet)
            .filter(subject_type=subject.type, subject_id=subject.id, scheduled__isnull=False)
            .order_by("created_at", "id")
        )
        if lock:
            qs = qs.select_for_update()
        return await self._wallets(qs)

    async def find_expired_wallets(self, *, at: datetime, lock: bool = False) -> list[CoreWallet]:
        qs = self._m(Wallet).filter(valid_until__isnull=False, valid_until__lte=at).order_by("created_at", "id")
        if lock:
            qs = qs.select_for_update()
        return await self._wallets(qs)

    async def archive_wallet(self, wallet: CoreWallet) -> None:
        ids = _wallet_pks([wallet.id])
        row = await self._m(Wallet).filter(id=ids[0]).first() if ids else None
        if row is None:
            return

        archive = await self._m(WalletArchive).create(
            original_wallet_id=row.id,
            subject_type=row.subject_type,
            subject_id=row.subject_id,
            wallet_type=row.wallet_type,
            currency=row.currency,
            final_balance=row.balance,
            valid_from=row.valid_from,
            valid_until=row.valid_until,
            overdraft_limit=row.overdraft_limit,
            first_overdraft_at=row.first_overdraft_at,
            reset_config=row.reset_config,
            source=row.source,
            allotment=row.allotment,
            original_created_at=row.created_at,
            archived_at=_now(),
        )

        transactions = [txn async for txn in self._m(Transaction).filter(wallet_id=row.id).order_by("created_at", "id")]
        archived_at = _now()
        copies = await self._m(TransactionArchive).bulk_create(
            [
                TransactionArchive(
                    original_transaction_id=txn.id,
                    wallet_archive_id=archive.id,
                    original_wallet_id=row.id,
                    record_id=txn.record_id,
                    kind=txn.kind,
                    amount=txn.amount,
                    feature=txn.feature,
                    object_type=txn.object_type,
                    object_id=txn.object_id,
                    actor_type=txn.actor_type,
                    actor_id=txn.actor_id,
                    metadata=txn.metadata,
                    original_created_at=txn.created_at,
                    archived_at=archived_at,
                )
                for txn in transactions
            ]
        )
        archived_by_id = {txn.id: copy for txn, copy in zip(transactions, copies)}

        # Storno links between archive rows, set once every archive row exists.
        for txn in transactions:
            if txn.storno_of_id in archived_by_id:
                await (
                    self._m(TransactionArchive)
                    .filter(id=archived_by_id[txn.id].id)
                    .update(storno_of_id=archived_by_id[txn.storno_of_id].id)
                )

        # Transaction.storno_of is PROTECT, also within one cascade: delete storno rows before the wallet.
        storno_ids = [txn.id for txn in transactions if txn.storno_of_id]
        if storno_ids:
            await self._m(Transaction).filter(id__in=storno_ids).delete()
        await self._m(Wallet).filter(id=row.id).delete()

    async def restore_wallet(self, *, wallet_id: object) -> CoreWallet | None:
        ids = _wallet_pks([wallet_id])
        if not ids:
            return None
        archive = await (
            self._m(WalletArchive).filter(original_wallet_id=ids[0]).order_by("id").select_for_update().first()
        )
        if archive is None:
            return None
        now = _now()
        row = await self._m(Wallet).create(
            id=archive.original_wallet_id,
            subject_type=archive.subject_type,
            subject_id=archive.subject_id,
            wallet_type=archive.wallet_type,
            currency=archive.currency,
            balance=archive.final_balance,
            valid_from=archive.valid_from,
            valid_until=archive.valid_until,
            overdraft_limit=archive.overdraft_limit,
            first_overdraft_at=archive.first_overdraft_at,
            reset_config=archive.reset_config,
            source=archive.source,
            allotment=archive.allotment,
            scheduled=None,
            created_at=archive.original_created_at,
            updated_at=now,
        )

        copies = [
            copy
            async for copy in self._m(TransactionArchive)
            .filter(original_wallet_id=archive.original_wallet_id)
            .order_by("original_created_at", "original_transaction_id")
        ]
        if copies:
            await self._m(Transaction).bulk_create(
                [
                    Transaction(
                        id=copy.original_transaction_id,
                        wallet_id=row.id,
                        record_id=copy.record_id,
                        kind=copy.kind,
                        amount=copy.amount,
                        feature=copy.feature,
                        object_type=copy.object_type,
                        object_id=copy.object_id,
                        actor_type=copy.actor_type,
                        actor_id=copy.actor_id,
                        metadata=copy.metadata,
                        created_at=copy.original_created_at,
                    )
                    for copy in copies
                ]
            )
            # Storno links, set once every original row exists.
            original_of = {copy.id: copy.original_transaction_id for copy in copies}
            for copy in copies:
                if copy.storno_of_id in original_of:
                    await (
                        self._m(Transaction)
                        .filter(id=copy.original_transaction_id)
                        .update(storno_of_id=original_of[copy.storno_of_id])
                    )
            copy_rows = self._m(TransactionArchive).filter(id__in=list(original_of))
            await copy_rows.update(storno_of_id=None)
            await copy_rows.delete()
        await self._m(WalletArchive).filter(id=archive.id).delete()
        return to_wallet(row)

    async def find_drained_wallets(self, *, idle_since: datetime) -> list[CoreWallet]:
        newest = Transaction.objects.filter(wallet_id=OuterRef("id")).order_by("-created_at").values("created_at")[:1]
        qs = (
            self._m(Wallet)
            .filter(
                Q(reset_config__isnull=True) | Q(reset_config={}),
                Q(scheduled__isnull=True) | Q(scheduled={}),
                balance__lte=0,
                overdraft_limit__isnull=True,
                allotment__isnull=True,
            )
            .exclude(source=PLAN_SOURCE)
            .annotate(last_entry_at=Subquery(newest))
            .filter(last_entry_at__lte=idle_since)
            .order_by("created_at", "id")
        )
        return await self._wallets(qs)

    # -- ledger --------------------------------------------------------------------------------

    async def sum_transactions(self, *, wallet_id: object, since: datetime, until: datetime) -> Decimal:
        result = await (
            self._m(Transaction)
            .filter(wallet_id=wallet_id, created_at__gte=since, created_at__lte=until)
            .aggregate(total=Sum("amount"))
        )
        return result["total"] or Decimal("0")

    async def transactions_for_wallet(
        self, *, wallet_id: object, since: datetime, until: datetime
    ) -> list[CoreTransaction]:
        rows = [
            row
            async for row in self._transactions()
            .filter(wallet_id=wallet_id, created_at__gte=since, created_at__lte=until)
            .order_by("created_at", "id")
        ]
        guids = await self._record_guids(row.record_id for row in rows)
        return [to_transaction(row, guids.get(row.record_id)) for row in rows]

    async def transactions_for_subject(
        self,
        *,
        subject: SubjectRef,
        kinds: Sequence[TransactionKind] | None,
        since: datetime,
        until: datetime,
    ) -> list[CoreTransaction]:
        held = Wallet.objects.filter(subject_type=subject.type, subject_id=subject.id).values("id")
        qs = self._transactions().filter(wallet_id__in=held, created_at__gte=since, created_at__lte=until)
        if kinds is not None:
            qs = qs.filter(kind__in=[str(kind) for kind in kinds])
        rows = [row async for row in qs.order_by("created_at", "id")]
        guids = await self._record_guids(row.record_id for row in rows)
        return [to_transaction(row, guids.get(row.record_id)) for row in rows]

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
    ) -> CoreTransaction:
        record_id = await self._record_id(record_guid)
        row = await self._m(Transaction).create(
            wallet_id=wallet_id,
            record_id=record_id,
            kind=str(kind),
            amount=_decimal(amount),
            feature=feature,
            storno_of_id=storno_of_id,
            actor_type=actor.type if actor is not None else "",
            actor_id=actor.id if actor is not None else "",
            metadata=metadata,
            created_at=at if at is not None else _now(),
        )
        return to_transaction(row, record_guid)

    async def transactions_for_record(self, *, record_guid: uuid.UUID, lock: bool = False) -> list[CoreTransaction]:
        record_id = await self._record_id(record_guid)
        if record_id is None:
            return []
        # Filter on record_id, not record__guid: no join, so FOR UPDATE locks only transaction rows.
        qs = self._transactions().filter(record_id=record_id).order_by("created_at", "id")
        if lock:
            qs = qs.select_for_update()
        return [to_transaction(row, record_guid) async for row in qs]

    async def all_transactions_for_record(
        self, *, record_guid: uuid.UUID
    ) -> tuple[list[CoreTransaction], list[CoreTransaction]]:
        record_id = await self._record_id(record_guid)
        if record_id is None:
            return [], []
        live = (
            self._m(Transaction)
            .filter(record_id=record_id)
            .annotate(row=F("id"), archived=Value(False))
            .values_list("id", "wallet_id", "created_at", *RECORD_COLUMNS)
        )
        archived = (
            self._m(TransactionArchive)
            .filter(record_id=record_id)
            .annotate(row=F("id"), archived=Value(True))
            .values_list("original_transaction_id", "original_wallet_id", "original_created_at", *RECORD_COLUMNS)
        )
        # One statement: a transaction moved between the storages meanwhile is read in exactly one part.
        return record_transactions([row async for row in live.union(archived, all=True)], record_guid)

    async def transactions_for_object(self, *, obj: ObjectRef) -> list[CoreTransaction]:
        rows = [
            row
            async for row in self._transactions()
            .filter(object_type=obj.type, object_id=obj.id)
            .order_by("created_at", "id")
        ]
        guids = await self._record_guids(row.record_id for row in rows)
        return [to_transaction(row, guids.get(row.record_id)) for row in rows]

    async def attach_object(self, *, transaction_ids: Sequence[object], obj: ObjectRef) -> None:
        ids = list(transaction_ids)
        if ids:
            rows = self._m(Transaction).filter(id__in=ids)
            async with self.session().atomic():  # row locks need a transaction
                await self._lock_in_id_order(rows)
                await rows.update(object_type=obj.type, object_id=obj.id)

    # -- fulfilment records -------------------------------------------------------------------

    async def get_or_create_record(self, guid: uuid.UUID | None = None) -> CoreRecord:
        now = _now()
        if guid is None:
            row = await self._m(FulfillmentRecord).create(guid=uuid.uuid4(), created_at=now, updated_at=now)
        else:
            row, _ = await self._m(FulfillmentRecord).get_or_create(
                guid=guid, defaults={"created_at": now, "updated_at": now}
            )
        self._record_ids[row.guid] = row.id
        return to_record(row)

    async def get_record(self, guid: uuid.UUID, *, lock: bool = False) -> CoreRecord | None:
        qs = self._m(FulfillmentRecord).filter(guid=guid)
        if lock and await self._has(_NO_KEY_LOCK):
            # FOR NO KEY UPDATE: archiving a wallet inserts rows referencing the record, and their
            # foreign-key check (FOR KEY SHARE) must not wait for a lock held across lock_wallets.
            qs = qs.select_for_update(no_key=True)
        elif lock:
            qs = qs.select_for_update()
        row = await qs.first()
        if row is None:
            return None
        self._record_ids[row.guid] = row.id
        return to_record(row)

    async def records_with_unattached_transactions(self, *, older_than: datetime | None = None) -> list[CoreRecord]:
        qs = (
            self._m(FulfillmentRecord)
            .filter(transactions__kind=str(TransactionKind.CONSUMPTION), transactions__object_type="")
            .distinct()
        )
        if older_than is not None:
            qs = qs.filter(created_at__lte=older_than)
        return [to_record(row) async for row in qs.order_by("created_at", "id")]

    # -- modifiers -----------------------------------------------------------------------------

    async def find_modifier_factors(
        self, *, feature: str, subjects: Sequence[SubjectRef], at: datetime
    ) -> list[Decimal]:
        if not subjects:
            return []
        qs = (
            self._m(LicenseModifier)
            .filter(feature=feature)
            .filter(_subject_q(subjects))
            .filter(_validity_q(at))
            .values_list("factor", flat=True)
        )
        return [factor async for factor in qs]

    # -- memberships ---------------------------------------------------------------------------

    async def add_membership(self, *, member: SubjectRef, group: SubjectRef) -> None:
        await self._m(Membership).get_or_create(
            member_type=member.type,
            member_id=member.id,
            group_type=group.type,
            group_id=group.id,
            defaults={"created_at": _now()},
        )

    async def remove_membership(self, *, member: SubjectRef, group: SubjectRef) -> bool:
        deleted, _ = await (
            self._m(Membership)
            .filter(member_type=member.type, member_id=member.id, group_type=group.type, group_id=group.id)
            .delete()
        )
        return deleted > 0

    async def memberships_of(self, *, members: Sequence[SubjectRef]) -> list[tuple[SubjectRef, SubjectRef]]:
        if not members:
            return []
        query = Q()
        for member in members:
            query |= Q(member_type=member.type, member_id=member.id)
        rows = self._m(Membership).filter(query).order_by("created_at", "id")
        return [
            (SubjectRef(row.member_type, row.member_id), SubjectRef(row.group_type, row.group_id)) async for row in rows
        ]

    async def memberships_in(self, *, groups: Sequence[SubjectRef]) -> list[tuple[SubjectRef, SubjectRef]]:
        if not groups:
            return []
        query = Q()
        for group in groups:
            query |= Q(group_type=group.type, group_id=group.id)
        rows = self._m(Membership).filter(query).order_by("created_at", "id")
        return [
            (SubjectRef(row.member_type, row.member_id), SubjectRef(row.group_type, row.group_id)) async for row in rows
        ]

    # -- merging subjects ------------------------------------------------------------------------

    async def subject_wallet_ids(self, *, subject: SubjectRef, actors: bool) -> list[object]:
        held = self._m(Wallet).filter(subject_type=subject.type, subject_id=subject.id).values_list("id", flat=True)
        ids = {pk async for pk in held}
        if actors:
            acted = (
                self._m(Transaction)
                .filter(actor_type=subject.type, actor_id=subject.id)
                .values_list("wallet_id", flat=True)
                .distinct()
            )
            ids |= {pk async for pk in acted}
        return sorted(ids)

    async def archived_wallet_ids(self, *, subject: SubjectRef, actors: bool) -> list[object]:
        held = (
            self._m(WalletArchive)
            .filter(subject_type=subject.type, subject_id=subject.id)
            .values_list("original_wallet_id", flat=True)
        )
        ids = {pk async for pk in held}
        if actors:
            acted = (
                self._m(TransactionArchive)
                .filter(actor_type=subject.type, actor_id=subject.id)
                .values_list("original_wallet_id", flat=True)
                .distinct()
            )
            ids |= {pk async for pk in acted}
        return sorted(ids)

    async def lock_archived_wallet(self, *, wallet_id: object) -> CoreWallet | None:
        ids = _wallet_pks([wallet_id])
        if not ids:
            return None
        rows = self._m(WalletArchive).filter(original_wallet_id=ids[0]).order_by("id").select_for_update()
        found = [row async for row in rows]
        return archived_to_wallet(found[0]) if found else None

    async def reassign_subject(self, *, old: SubjectRef, new: SubjectRef, actors: bool) -> None:
        # Archive rows first: an update that waits for a concurrent restore_wallet then finds the restored live row.
        for model in (WalletArchive, Wallet, LicenseModifier):
            await (
                self._m(model)
                .filter(subject_type=old.type, subject_id=old.id)
                .update(subject_type=new.type, subject_id=new.id)
            )

        involving_new = Q(member_type=new.type, member_id=new.id) | Q(group_type=new.type, group_id=new.id)
        taken = {
            pair
            async for pair in self._m(Membership)
            .filter(involving_new)
            .values_list("member_type", "member_id", "group_type", "group_id")
        }
        involving_old = Q(member_type=old.type, member_id=old.id) | Q(group_type=old.type, group_id=old.id)
        old_key, new_key = (old.type, old.id), (new.type, new.id)
        rows = [row async for row in self._m(Membership).filter(involving_old).order_by("created_at", "id")]
        for row in rows:
            member, group = (row.member_type, row.member_id), (row.group_type, row.group_id)
            pair = (*(new_key if member == old_key else member), *(new_key if group == old_key else group))
            same = self._m(Membership).filter(id=row.id)
            if pair in taken:
                await same.delete()
                continue
            taken.add(pair)
            await same.update(member_type=pair[0], member_id=pair[1], group_type=pair[2], group_id=pair[3])

        if actors:
            for model in (Transaction, TransactionArchive):
                rows = self._m(model).filter(actor_type=old.type, actor_id=old.id)
                await self._lock_in_id_order(rows)
                await rows.update(actor_type=new.type, actor_id=new.id)

    # -- Django shortcuts ----------------------------------------------------------------------

    async def resolve(self, ref: SubjectRef | ObjectRef):
        """The Django model instance behind ``ref``, or ``None``; see :func:`allowances_django.subjects.resolve`."""
        from asgiref.sync import sync_to_async

        from allowances_django.subjects import resolve

        return await sync_to_async(resolve)(ref)

    async def live_wallet_ids(
        self, *, subject: SubjectRef, wallet_type: WalletType, currency: str, at: datetime
    ) -> list[object]:
        """
        Ids of the live wallets of ``subject`` with this type and currency whose ``valid_until`` is empty or
        after ``at``, wallets not yet valid at ``at`` included. Ascending.
        """
        rows = (
            self._m(Wallet)
            .filter(subject_type=subject.type, subject_id=subject.id, wallet_type=str(wallet_type), currency=currency)
            .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=at))
            .order_by("id")
            .values_list("id", flat=True)
        )
        return [pk async for pk in rows]

    async def _locked_rows(self, name: str) -> list[str]:
        rows = self._m(AllowancesLock).filter(name=name).select_for_update()
        return [found async for found in rows.values_list("name", flat=True)]

    async def _lock_row(self, name: str) -> None:
        """
        Lock the ``AllowancesLock`` row ``name`` with ``SELECT ... FOR UPDATE`` until the unit of work ends. On SQLite
        the transaction holds the database's write lock from ``BEGIN IMMEDIATE`` on.

        A missing row is inserted in the unit of work (a conflicting insert of a concurrent one is waited for and
        skipped) and locked. No savepoint around the insert: a rollback of the enclosing block releases the row as it
        releases the lock. When a concurrent unit of work created it and the isolation level hides it (REPEATABLE
        READ, SERIALIZABLE), :class:`adorm.OperationalError` is raised; a retry succeeds.
        """
        if await self._locked_rows(name):
            return
        await self._m(AllowancesLock).bulk_create([AllowancesLock(name=name)], ignore_conflicts=True)
        if not await self._locked_rows(name):
            raise adorm.OperationalError(
                f"AllowancesLock row {name!r} exists but is not visible in this transaction; retry."
            )

    async def lock_memberships(self) -> None:
        """Lock the ``AllowancesLock`` row ``"membership"`` with :meth:`_lock_row`."""
        await self._lock_row(MEMBERSHIP_LOCK_NAME)

    async def lock_subject(self, *, subject: SubjectRef) -> None:
        """Lock the ``AllowancesLock`` row :func:`subject_lock_name` of ``subject`` with :meth:`_lock_row`."""
        await self._lock_row(subject_lock_name(subject))

    async def lock_memberships_of(self, *, subject: SubjectRef) -> None:
        """Lock the ``AllowancesLock`` row :func:`memberships_lock_name` of ``subject`` with :meth:`_lock_row`."""
        await self._lock_row(memberships_lock_name(subject))
