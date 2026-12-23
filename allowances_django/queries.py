"""
The Django ORM queries of both Django stores.

:class:`DjangoQueries` implements every operation of :class:`allowances.store.Store` as a synchronous
method on the Django ORM. :class:`allowances_django.store.DjangoStore` runs these methods on threads for the
asynchronous API; :class:`allowances_django.sync.store.DjangoStore` runs them directly on the calling thread.
"""

from __future__ import annotations

import uuid

from datetime import datetime
from decimal import Decimal
from typing import Sequence

from django.core.exceptions import ValidationError
from django.db import connections, OperationalError, transaction as db_transaction
from django.db.models import BooleanField, F, OuterRef, Q, Subquery, Sum, Value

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
from allowances_django.ledger_rows import RECORD_COLUMNS, record_transactions
from allowances_django.locks import MEMBERSHIP_LOCK_NAME, memberships_lock_name, subject_lock_name
from allowances_django.models import (
    AllowancesLock,
    FulfillmentRecord,
    LicenseModifier,
    Membership,
    Transaction,
    TransactionArchive,
    Wallet,
    WalletArchive,
)
from allowances_django.subjects import resolve


def _validity_q(at: datetime) -> Q:
    """Rows valid at ``at``, as ``Wallet.is_valid_at`` in ``allowances/types.py``: ``[valid_from, valid_until)``."""
    return (Q(valid_from__isnull=True) | Q(valid_from__lte=at)) & (Q(valid_until__isnull=True) | Q(valid_until__gt=at))


def _subject_q(subjects: Sequence[SubjectRef]) -> Q:
    query = Q()
    for subject in subjects:
        query |= Q(subject_type=subject.type, subject_id=subject.id)
    return query


def _wallet_pks(wallet_ids) -> list:
    """The wallet ids as primary-key values (``'5'`` and ``5`` are one id); ids that cannot be one are dropped."""
    field = Wallet._meta.pk
    pks = set()
    for wallet_id in wallet_ids:
        try:
            pks.add(field.to_python(wallet_id))
        except ValidationError:
            continue
    return list(pks)


def _locked(qs):
    """
    Lock the selected rows with ``SELECT ... FOR UPDATE`` where the backend supports it; otherwise
    return the queryset unchanged.

    SQLite relies on its database-wide write lock, taken at ``BEGIN`` with ``transaction_mode:
    "IMMEDIATE"`` (check ``allowances.W001``). Without that mode a concurrent write fails with
    ``database is locked`` instead of waiting.
    """
    return qs.select_for_update() if connections[qs.db].features.has_select_for_update else qs


def _lock_in_id_order(rows) -> None:
    """
    Lock the selected rows with ``FOR NO KEY UPDATE`` in ascending id where the backend supports it. An ``UPDATE``
    alone locks its rows in scan order, and two of them over the same rows in different orders deadlock.
    """
    if connections[rows.db].features.has_select_for_no_key_update:
        list(rows.select_for_update(no_key=True).order_by("id").values_list("pk", flat=True))


def to_wallet(row: Wallet) -> CoreWallet:
    """Row to value object."""
    return CoreWallet(
        id=row.pk,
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


def _with_reversed_by(qs):
    """``qs`` with ``reversed_by_id``, the id of the row's storno, read in the same query."""
    stornos = Transaction.objects.filter(storno_of=OuterRef("pk")).values("pk")[:1]
    return qs.annotate(reversed_by_id=Subquery(stornos))


def to_transaction(row: Transaction, record_guid: uuid.UUID | None = None) -> CoreTransaction:
    """
    Row to value object. A given ``record_guid`` is used instead of following the record foreign key.
    ``reversed_by_id`` comes from the :func:`_with_reversed_by` annotation; ``None`` without it.
    """
    if record_guid is None and row.record_id is not None:
        record_guid = row.record.guid
    return CoreTransaction(
        id=row.pk,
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


def to_record(row: FulfillmentRecord) -> CoreRecord:
    return CoreRecord(guid=row.guid, created_at=row.created_at)


class DjangoQueries:
    """
    The store operations as synchronous methods over the models in ``allowances_django.models``, plus
    :meth:`resolve` and :meth:`live_wallet_ids`, which the Django shortcuts use.

    Holds no connection; caches fulfilment record guid → primary key. Every method uses the connection
    of the calling thread.
    """

    def __init__(self, using: str | None = None):
        #: Database alias of the allowances tables; ``None`` for the default database.
        self.using = using
        self._record_ids: dict[uuid.UUID, int] = {}

    # -- helpers -------------------------------------------------------------------------------

    def _qs(self, model):
        return model.objects.using(self.using) if self.using else model.objects.all()

    def _record_id(self, guid: uuid.UUID | None) -> int | None:
        if guid is None:
            return None
        if guid not in self._record_ids:
            row = self._qs(FulfillmentRecord).filter(guid=guid).first()
            if row is None:
                return None
            self._record_ids[guid] = row.pk
        return self._record_ids[guid]

    # -- transactions / locking ----------------------------------------------------------------

    def atomic(self):
        """A ``transaction.atomic`` block on the store's database."""
        return db_transaction.atomic(using=self.using)

    def lock_wallets(self, wallet_ids: Sequence[object]) -> list[CoreWallet]:
        ids = _wallet_pks(wallet_ids)
        if not ids:
            return []
        # ORDER BY under FOR UPDATE makes PostgreSQL take the row locks in ascending id order.
        qs = _locked(self._qs(Wallet).filter(pk__in=ids).order_by("id"))
        return [to_wallet(row) for row in qs]

    # -- wallets -------------------------------------------------------------------------------

    def find_wallets(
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
            self._qs(Wallet)
            .filter(_subject_q(subjects))
            .filter(wallet_type__in=[str(wallet_type) for wallet_type in wallet_types])
            .filter(_validity_q(at))
            .order_by("created_at", "id")
        )
        if currencies is not None:
            qs = qs.filter(currency__in=list(currencies))
        if lock:
            qs = _locked(qs)
        return [to_wallet(row) for row in qs]

    def get_wallet(self, wallet_id: object, *, lock: bool = False) -> CoreWallet | None:
        qs = self._qs(Wallet).filter(pk=wallet_id)
        if lock:
            qs = _locked(qs)
        row = qs.first()
        return to_wallet(row) if row else None

    def save_wallet(self, wallet: CoreWallet) -> None:
        self._qs(Wallet).filter(pk=wallet.id).update(
            balance=wallet.balance,
            first_overdraft_at=wallet.first_overdraft_at,
            valid_from=wallet.valid_from,
            valid_until=wallet.valid_until,
            overdraft_limit=wallet.overdraft_limit,
            reset_config=wallet.reset_config,
            allotment=wallet.allotment,
            scheduled=wallet.scheduled,
        )

    def create_wallet(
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
        row = Wallet(
            subject_type=subject.type,
            subject_id=subject.id,
            wallet_type=str(wallet_type),
            currency=currency,
            balance=Decimal(str(balance)),
            overdraft_limit=None if overdraft_limit is None else Decimal(str(overdraft_limit)),
            reset_config=reset_config,
            valid_from=valid_from,
            valid_until=valid_until,
            source=source,
            allotment=None if allotment is None else Decimal(str(allotment)),
            scheduled=scheduled,
        )
        row.save(using=self.using)
        return to_wallet(row)

    def find_scheduled_wallets(self, *, subject: SubjectRef, lock: bool = False) -> list[CoreWallet]:
        qs = (
            self._qs(Wallet)
            .filter(subject_type=subject.type, subject_id=subject.id, scheduled__isnull=False)
            .order_by("created_at", "id")
        )
        if lock:
            qs = _locked(qs)
        return [to_wallet(row) for row in qs]

    def find_expired_wallets(self, *, at: datetime, lock: bool = False) -> list[CoreWallet]:
        qs = self._qs(Wallet).filter(valid_until__isnull=False, valid_until__lte=at).order_by("created_at", "id")
        if lock:
            qs = _locked(qs)
        return [to_wallet(row) for row in qs]

    def archive_wallet(self, wallet: CoreWallet) -> None:
        row = self._qs(Wallet).filter(pk=wallet.id).first()
        if row is None:
            return

        archive = WalletArchive(
            original_wallet_id=row.pk,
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
        )
        archive.save(using=self.using)

        transactions = list(row.transactions.order_by("created_at", "id"))
        archived_by_id = {}
        for txn in transactions:
            copy = TransactionArchive(
                original_transaction_id=txn.pk,
                wallet_archive=archive,
                original_wallet_id=row.pk,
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
            )
            copy.save(using=self.using)
            archived_by_id[txn.pk] = copy

        # Storno links between archive rows, set once every archive row exists.
        for txn in transactions:
            if txn.storno_of_id in archived_by_id:
                copy = archived_by_id[txn.pk]
                copy.storno_of = archived_by_id[txn.storno_of_id]
                copy.save(using=self.using, update_fields=["storno_of"])

        # Transaction.storno_of is PROTECT, also within one cascade: delete storno rows before the wallet.
        storno_ids = [txn.pk for txn in transactions if txn.storno_of_id]
        if storno_ids:
            self._qs(Transaction).filter(pk__in=storno_ids).delete()
        row.delete()

    def restore_wallet(self, *, wallet_id: object) -> CoreWallet | None:
        ids = _wallet_pks([wallet_id])
        archive = _locked(self._qs(WalletArchive).filter(original_wallet_id__in=ids).order_by("id")).first()
        if archive is None:
            return None
        row = Wallet(
            pk=archive.original_wallet_id,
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
            created_at=archive.original_created_at,
        )
        row.save(using=self.using, force_insert=True)

        copies = list(
            self._qs(TransactionArchive)
            .filter(original_wallet_id=archive.original_wallet_id)
            .annotate(storno_of_original_id=F("storno_of__original_transaction_id"))
            .order_by("original_created_at", "original_transaction_id")
        )
        self._qs(Transaction).bulk_create(
            [
                Transaction(
                    pk=copy.original_transaction_id,
                    wallet_id=row.pk,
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
        for copy in copies:
            if copy.storno_of_original_id is not None:
                self._qs(Transaction).filter(pk=copy.original_transaction_id).update(
                    storno_of_id=copy.storno_of_original_id
                )

        self._qs(TransactionArchive).filter(pk__in=[copy.pk for copy in copies]).update(storno_of=None)
        self._qs(TransactionArchive).filter(pk__in=[copy.pk for copy in copies]).delete()
        self._qs(WalletArchive).filter(pk=archive.pk).delete()
        return to_wallet(row)

    def find_drained_wallets(self, *, idle_since: datetime) -> list[CoreWallet]:
        newest = Transaction.objects.filter(wallet=OuterRef("pk")).order_by("-created_at").values("created_at")[:1]
        qs = (
            self._qs(Wallet)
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
        return [to_wallet(row) for row in qs]

    # -- ledger --------------------------------------------------------------------------------

    def sum_transactions(self, *, wallet_id: object, since: datetime, until: datetime) -> Decimal:
        total = (
            self._qs(Transaction)
            .filter(wallet_id=wallet_id, created_at__gte=since, created_at__lte=until)
            .aggregate(total=Sum("amount"))["total"]
        )
        return total or Decimal("0")

    def transactions_for_wallet(self, *, wallet_id: object, since: datetime, until: datetime) -> list[CoreTransaction]:
        qs = (
            _with_reversed_by(self._qs(Transaction))
            .filter(wallet_id=wallet_id, created_at__gte=since, created_at__lte=until)
            .select_related("record")
            .order_by("created_at", "id")
        )
        return [to_transaction(row) for row in qs]

    def transactions_for_subject(
        self,
        *,
        subject: SubjectRef,
        kinds: Sequence[TransactionKind] | None,
        since: datetime,
        until: datetime,
    ) -> list[CoreTransaction]:
        qs = _with_reversed_by(self._qs(Transaction)).filter(
            wallet__subject_type=subject.type,
            wallet__subject_id=subject.id,
            created_at__gte=since,
            created_at__lte=until,
        )
        if kinds is not None:
            qs = qs.filter(kind__in=[str(kind) for kind in kinds])
        return [to_transaction(row) for row in qs.select_related("record").order_by("created_at", "id")]

    def create_transaction(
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
        row = Transaction(
            wallet_id=wallet_id,
            record_id=self._record_id(record_guid),
            kind=str(kind),
            amount=Decimal(str(amount)),
            feature=feature,
            storno_of_id=storno_of_id,
            actor_type=actor.type if actor is not None else "",
            actor_id=actor.id if actor is not None else "",
            metadata=metadata,
        )
        if at is not None:
            row.created_at = at
        row.save(using=self.using)
        return to_transaction(row, record_guid=record_guid)

    def transactions_for_record(self, *, record_guid: uuid.UUID, lock: bool = False) -> list[CoreTransaction]:
        record_id = self._record_id(record_guid)
        if record_id is None:
            return []
        # Filter on record_id, not record__guid: no join, so FOR UPDATE locks only transaction rows.
        qs = _with_reversed_by(self._qs(Transaction)).filter(record_id=record_id).order_by("created_at", "id")
        if lock:
            qs = _locked(qs)
        return [to_transaction(row, record_guid=record_guid) for row in qs]

    def all_transactions_for_record(
        self, *, record_guid: uuid.UUID
    ) -> tuple[list[CoreTransaction], list[CoreTransaction]]:
        record_id = self._record_id(record_guid)
        if record_id is None:
            return [], []
        live = (
            self._qs(Transaction)
            .filter(record_id=record_id)
            .annotate(row=F("id"), archived=Value(False, output_field=BooleanField()))
            .values_list("id", "wallet_id", "created_at", *RECORD_COLUMNS)
        )
        archived = (
            self._qs(TransactionArchive)
            .filter(record_id=record_id)
            .annotate(row=F("id"), archived=Value(True, output_field=BooleanField()))
            .values_list("original_transaction_id", "original_wallet_id", "original_created_at", *RECORD_COLUMNS)
        )
        # One statement: a transaction moved between the storages meanwhile is read in exactly one part.
        return record_transactions(list(live.union(archived, all=True)), record_guid)

    def transactions_for_object(self, *, obj: ObjectRef) -> list[CoreTransaction]:
        qs = (
            _with_reversed_by(self._qs(Transaction))
            .filter(object_type=obj.type, object_id=obj.id)
            .select_related("record")
            .order_by("created_at", "id")
        )
        return [to_transaction(row) for row in qs]

    def attach_object(self, *, transaction_ids: Sequence[object], obj: ObjectRef) -> None:
        rows = self._qs(Transaction).filter(pk__in=list(transaction_ids))
        with db_transaction.atomic(using=rows.db, savepoint=False):  # row locks need a transaction
            _lock_in_id_order(rows)
            rows.update(object_type=obj.type, object_id=obj.id)

    # -- fulfilment records -------------------------------------------------------------------

    def get_or_create_record(self, guid: uuid.UUID | None = None) -> CoreRecord:
        if guid is None:
            row = FulfillmentRecord()
            row.save(using=self.using)
        else:
            row, _ = FulfillmentRecord.objects.using(self.using).get_or_create(guid=guid)
        self._record_ids[row.guid] = row.pk
        return to_record(row)

    def get_record(self, guid: uuid.UUID, *, lock: bool = False) -> CoreRecord | None:
        qs = self._qs(FulfillmentRecord).filter(guid=guid)
        if lock and connections[qs.db].features.has_select_for_no_key_update:
            # FOR NO KEY UPDATE: archiving a wallet inserts rows referencing the record, and their
            # foreign-key check (FOR KEY SHARE) must not wait for a lock held across lock_wallets.
            qs = qs.select_for_update(no_key=True)
        elif lock:
            qs = _locked(qs)
        row = qs.first()
        if row is None:
            return None
        self._record_ids[row.guid] = row.pk
        return to_record(row)

    def records_with_unattached_transactions(self, *, older_than: datetime | None = None) -> list[CoreRecord]:
        qs = (
            self._qs(FulfillmentRecord)
            .filter(transactions__kind=str(TransactionKind.CONSUMPTION), transactions__object_type="")
            .distinct()
        )
        if older_than is not None:
            qs = qs.filter(created_at__lte=older_than)
        return [to_record(row) for row in qs.order_by("created_at", "id")]

    # -- modifiers -----------------------------------------------------------------------------

    def find_modifier_factors(self, *, feature: str, subjects: Sequence[SubjectRef], at: datetime) -> list[Decimal]:
        if not subjects:
            return []
        return list(
            self._qs(LicenseModifier)
            .filter(feature=feature)
            .filter(_subject_q(subjects))
            .filter(_validity_q(at))
            .values_list("factor", flat=True)
        )

    # -- memberships ---------------------------------------------------------------------------

    def add_membership(self, *, member: SubjectRef, group: SubjectRef) -> None:
        self._qs(Membership).get_or_create(
            member_type=member.type, member_id=member.id, group_type=group.type, group_id=group.id
        )

    def remove_membership(self, *, member: SubjectRef, group: SubjectRef) -> bool:
        deleted, _ = (
            self._qs(Membership)
            .filter(member_type=member.type, member_id=member.id, group_type=group.type, group_id=group.id)
            .delete()
        )
        return deleted > 0

    def memberships_of(self, *, members: Sequence[SubjectRef]) -> list[tuple[SubjectRef, SubjectRef]]:
        if not members:
            return []
        query = Q()
        for member in members:
            query |= Q(member_type=member.type, member_id=member.id)
        rows = self._qs(Membership).filter(query).order_by("created_at", "id")
        return [(SubjectRef(row.member_type, row.member_id), SubjectRef(row.group_type, row.group_id)) for row in rows]

    def memberships_in(self, *, groups: Sequence[SubjectRef]) -> list[tuple[SubjectRef, SubjectRef]]:
        if not groups:
            return []
        query = Q()
        for group in groups:
            query |= Q(group_type=group.type, group_id=group.id)
        rows = self._qs(Membership).filter(query).order_by("created_at", "id")
        return [(SubjectRef(row.member_type, row.member_id), SubjectRef(row.group_type, row.group_id)) for row in rows]

    def _lock_row(self, name: str) -> None:
        """
        Lock the ``AllowancesLock`` row ``name`` with ``SELECT ... FOR UPDATE`` until the unit of work ends; a missing
        row is inserted in the unit of work (a conflicting insert of a concurrent one is waited for and skipped) and
        locked. No savepoint around the insert: a rollback of the enclosing block releases the row as it releases the
        lock. On SQLite, IMMEDIATE transactions serialise writers and no row is locked. No advisory lock: it exists
        only on PostgreSQL.

        When a concurrent unit of work created the row and the isolation level hides it (REPEATABLE READ,
        SERIALIZABLE), :class:`~django.db.OperationalError` is raised; a retry succeeds.
        """
        rows = self._qs(AllowancesLock).filter(name=name)
        if not connections[rows.db].features.has_select_for_update:
            return
        if list(rows.select_for_update().values_list("pk", flat=True)):
            return
        self._qs(AllowancesLock).bulk_create([AllowancesLock(name=name)], ignore_conflicts=True)
        if not list(rows.select_for_update().values_list("pk", flat=True)):
            raise OperationalError(f"AllowancesLock row {name!r} exists but is not visible in this transaction; retry.")

    def lock_memberships(self) -> None:
        """
        Lock the ``AllowancesLock`` row ``"membership"`` (created by migration 0004) with :meth:`_lock_row`. The engine
        does not call it on this store, which has ``lock_subject`` and ``lock_memberships_of``.
        """
        self._lock_row(MEMBERSHIP_LOCK_NAME)

    def lock_subject(self, *, subject: SubjectRef) -> None:
        """Lock the ``AllowancesLock`` row :func:`subject_lock_name` of ``subject`` with :meth:`_lock_row`."""
        self._lock_row(subject_lock_name(subject))

    def lock_memberships_of(self, *, subject: SubjectRef) -> None:
        """Lock the ``AllowancesLock`` row :func:`memberships_lock_name` of ``subject`` with :meth:`_lock_row`."""
        self._lock_row(memberships_lock_name(subject))

    # -- merging subjects ------------------------------------------------------------------------

    def subject_wallet_ids(self, *, subject: SubjectRef, actors: bool) -> list[object]:
        ids = set(
            self._qs(Wallet).filter(subject_type=subject.type, subject_id=subject.id).values_list("pk", flat=True)
        )
        if actors:
            acted = self._qs(Transaction).filter(actor_type=subject.type, actor_id=subject.id)
            ids.update(acted.values_list("wallet_id", flat=True).distinct())
        return sorted(ids)

    def archived_wallet_ids(self, *, subject: SubjectRef, actors: bool) -> list[object]:
        held = self._qs(WalletArchive).filter(subject_type=subject.type, subject_id=subject.id)
        ids = set(held.values_list("original_wallet_id", flat=True))
        if actors:
            acted = self._qs(TransactionArchive).filter(actor_type=subject.type, actor_id=subject.id)
            ids.update(acted.values_list("original_wallet_id", flat=True).distinct())
        return sorted(ids)

    def lock_archived_wallet(self, *, wallet_id: object) -> CoreWallet | None:
        ids = _wallet_pks([wallet_id])
        rows = list(_locked(self._qs(WalletArchive).filter(original_wallet_id__in=ids).order_by("id")))
        return archived_to_wallet(rows[0]) if rows else None

    def reassign_subject(self, *, old: SubjectRef, new: SubjectRef, actors: bool) -> None:
        # Archive rows first: an update that waits for a concurrent restore_wallet then finds the restored live row.
        for model in (WalletArchive, Wallet, LicenseModifier):
            self._qs(model).filter(subject_type=old.type, subject_id=old.id).update(
                subject_type=new.type, subject_id=new.id
            )

        involving_new = Q(member_type=new.type, member_id=new.id) | Q(group_type=new.type, group_id=new.id)
        taken = set(
            self._qs(Membership).filter(involving_new).values_list("member_type", "member_id", "group_type", "group_id")
        )
        involving_old = Q(member_type=old.type, member_id=old.id) | Q(group_type=old.type, group_id=old.id)
        old_key, new_key = (old.type, old.id), (new.type, new.id)
        for row in self._qs(Membership).filter(involving_old).order_by("created_at", "id"):
            member, group = (row.member_type, row.member_id), (row.group_type, row.group_id)
            pair = (*(new_key if member == old_key else member), *(new_key if group == old_key else group))
            rows = self._qs(Membership).filter(pk=row.pk)
            if pair in taken:
                rows.delete()
                continue
            taken.add(pair)
            rows.update(member_type=pair[0], member_id=pair[1], group_type=pair[2], group_id=pair[3])

        if actors:
            for model in (Transaction, TransactionArchive):
                rows = self._qs(model).filter(actor_type=old.type, actor_id=old.id)
                _lock_in_id_order(rows)
                rows.update(actor_type=new.type, actor_id=new.id)

    # -- Django shortcuts ----------------------------------------------------------------------

    def resolve(self, ref: SubjectRef | ObjectRef):
        """The model instance behind ``ref``, or ``None``; see :func:`allowances_django.subjects.resolve`."""
        return resolve(ref)

    def live_wallet_ids(
        self, *, subject: SubjectRef, wallet_type: WalletType, currency: str, at: datetime
    ) -> list[object]:
        """
        Ids of the live wallets of ``subject`` with this type and currency whose ``valid_until`` is empty or
        after ``at``, wallets not yet valid at ``at`` included. Ascending.
        """
        return sorted(
            self._qs(Wallet)
            .filter(subject_type=subject.type, subject_id=subject.id, wallet_type=str(wallet_type), currency=currency)
            .exclude(valid_until__lte=at)
            .values_list("pk", flat=True)
        )
