"""
Ledger rows read by the Django and the adorm store alike, as value objects. Imports no models, so the adorm store
uses it without the Django ORM.
"""

from __future__ import annotations

import uuid

from allowances.types import ObjectRef, SubjectRef, Transaction, TransactionKind

#: Columns of a record's rows after ``id``, ``wallet_id`` and ``created_at``; ``row`` is the row's own id in its table.
RECORD_COLUMNS = (
    "kind",
    "amount",
    "feature",
    "storno_of_id",
    "object_type",
    "object_id",
    "actor_type",
    "actor_id",
    "metadata",
    "row",
    "archived",
)


def record_transactions(rows, record_guid: uuid.UUID) -> tuple[list[Transaction], list[Transaction]]:
    """
    The live and the archived transactions of the record ``record_guid`` from its live and archived rows (``id``,
    ``wallet_id``, ``created_at``, then ``RECORD_COLUMNS``; archived rows with the ids they had in live storage). A
    storno and the entry it reverses belong to one record and one wallet, so the rows link them; an archived row's
    ``storno_of_id`` names an archive row.
    """
    parts: tuple[list, list] = ([], [])
    for row in rows:
        parts[bool(row[-1])].append(row)
    result = []
    for archived, part in enumerate(parts):
        original_of = {row[-2]: row[0] for row in part}
        storno_of = {row[0]: original_of.get(row[6]) if archived else row[6] for row in part}
        reversed_by = {target: pk for pk, target in storno_of.items() if target is not None}
        transactions = [
            Transaction(
                id=row[0],
                wallet_id=row[1],
                kind=TransactionKind(row[3]),
                amount=row[4],
                created_at=row[2],
                record_guid=record_guid,
                feature=row[5],
                storno_of_id=storno_of[row[0]],
                obj=ObjectRef(row[7], row[8]) if row[7] else None,
                actor=SubjectRef(row[9], row[10]) if row[9] else None,
                metadata=row[11],
                reversed_by_id=reversed_by.get(row[0]),
            )
            for row in part
        ]
        result.append(sorted(transactions, key=lambda t: (t.created_at, t.id)))
    return result[0], result[1]
