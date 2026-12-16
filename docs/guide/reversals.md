# Reversals and recovery

`fulfill` runs before the business operation: the quota is consumed, then the email is sent. When the operation fails,
the consumed quota has to be returned.

Three functions handle this: `attach` records success, `unfulfill` reverses a failure, and
`find_unattached_fulfillment_records` finds fulfilments that have neither.

## Attach: recording what it paid for

```python
result = await fulfill("send_email", 1, {"user": user})
message = send_the_email()
await attach(result.guid, message)
```

`attach` points every not-yet-attached transaction under that guid at the object. It leaves already-attached ones
unchanged, so calling it again with a different object changes nothing.

The recovery sweep treats a consumption entry without an attached object as a possibly failed operation.

## Unfulfill

```python
await unfulfill(result.guid)
```

Nothing is deleted and nothing is edited. Each original entry gets a matching `storno` entry of the opposite sign,
pointing back at the entry it reverses. The ledger shows both that 3 credits were taken and that 3 credits were given
back.

Properties:

**It is idempotent.** A transaction that already has its storno is skipped. A second call writes nothing.

**The database enforces it.** `storno_of` has a unique constraint: a second storno of the same entry, for example from
two concurrent calls, fails with an integrity error.

**All entries under the guid are reversed together**, across every `fulfill` call that shared the guid and every
wallet they drew from.

**An unknown guid raises** `RecordNotFoundError`.

**Credits reverse the same way.** A [`credit`](/guide/credits-and-budgets) filed under a guid gets a negative storno,
which takes the amount back out of the wallet, below zero if part of it has been spent.

**Archived wallets are skipped**, except the wallets of a [transfer](#reversing-a-transfer). If a wallet was drained to
zero and [archived](/guide/plans-and-archival), it is no longer in live storage; the call succeeds and writes no storno
for it.

**The storno records who reversed it.** `unfulfill(guid, actor=support_agent)` puts that actor on every storno entry;
the original entries keep theirs. Each storno carries a copy of the reversed entry's
[metadata](/guide/concepts#transaction), so a reversal shows the reason or ticket of the use it gives back.

## Reversing a transfer

A [`transfer`](/guide/credits-and-budgets#moving-money-between-wallets) writes its debit and credit under one record,
and `unfulfill(result.guid)` reverses both: the amount goes back to the source and comes out of the target.

The target has to still hold the amount. The check nets every storno of the record on the target, so consumption paid
from the transferred amount under the same guid is given back first. When the target's balance
(`max(effective_balance, 0)`) plus that net change is below zero (part of the amount has been spent under another
guid), or the target has been archived, `unfulfill` raises `InsufficientBalanceError` and writes nothing, for that
transfer and for everything else under the same guid. To return the unspent part, make a new `transfer` in the
opposite direction.

The source has to still exist. When it has been archived since (drained to zero by later consumption), `unfulfill`
raises `WalletNotFoundError` and writes nothing.

::: warning Reversing across a window boundary
For a [sliding-window](/guide/sliding-windows) wallet, a reversal inside the same window cancels the consumption. After
the window has passed, the original consumption no longer counts, so the storno is a positive entry in the current
window and raises its balance above the allotment. Reverse within the window to avoid it.
:::

## Entries of an object

`transactions_for_object` returns the ledger entries of one domain object, oldest first: the entries attached to it
(by `attach`, `credit(obj=)` or `transfer(obj=)`) and the stornos that reverse them. The sum of their amounts is what
the object cost, net of reversals:

```python
entries = await transactions_for_object(store, ObjectRef("mail.message", message.pk))
for entry in entries:
    print(entry.created_at, entry.kind, entry.amount, entry.actor)
net = sum((entry.amount for entry in entries), Decimal("0"))   # -3 after the use, 0 after its reversal
```

The Django shortcut takes the model instance: `await transactions_for_object(message)`.

Stornos are found through the entries they reverse, so a reversal shows up under the object even though `attach` ran
before it. Entries of [archived](/guide/plans-and-archival) wallets are no longer in live storage and are not returned.

## Reading the ledger

`transactions_for_wallet` returns a wallet's entries and `transactions_for_subject` those of every wallet a subject
holds, both optionally limited to `[since, until]`; `transactions_for_subject` also by kind. Every entry names its
counterpart in both directions: a storno its original in `storno_of_id`, an original its storno in `reversed_by_id`.
A statement lists each transfer with its state without pairing entries by hand:

```python
legs = await transactions_for_subject(store, club, kinds=[TransactionKind.TRANSFER])
for leg in legs:
    print(leg.created_at, leg.amount, leg.actor, "reversed" if leg.reversed_by_id else "")
```

`is_reversed(store, guid)` tells whether every entry under a guid, live or archived, has been reversed. With `lock=True`
inside the caller's unit of work it serialises with `unfulfill` of the same guid, so a settlement that replaces a
reservation decides once:

```python
async with store.unit_of_work():
    if not await is_reversed(store, guid, lock=True):
        await unfulfill(store, guid)
        await fulfill(store, "send_sms", actual, subjects, provider, metadata=metadata)
```

Archiving a wallet after the reversal does not change the answer. An entry of a wallet archived before it was reversed
(the reservation drained the wallet to zero, the wallet expired, or a [consolidating
merge](/guide/merging-subjects#consolidating-wallets) settled it) never gets a storno: `unfulfill` skips it, the amount
is not returned, and `is_reversed` stays `False` for its guid. A settlement of such a reservation charges the actual
use in addition to it, and a repeated settlement charges it again; settle reservations before a consolidating merge.

## Recovery sweep

A consumption entry with no attached object is a fulfilment whose business operation may have failed. Credits and
transfers are complete when written and are not listed:

```python
from datetime import timedelta

from django.utils import timezone

from allowances_django.shortcuts import find_unattached_fulfillment_records, unfulfill

# Records unattached for over an hour count as failed.
cutoff = timezone.now() - timedelta(hours=1)

for record in await find_unattached_fulfillment_records(older_than=cutoff):
    await unfulfill(record.guid)
```

`older_than` excludes operations still in progress; set it above the longest duration of the operation.

Run it from a periodic job. A cutoff shorter than an operation reverses the consumption of operations that succeed; a
longer one delays returning the quota of failed ones.

::: tip `attach` and the recovery sweep
Without `attach`, every fulfilment is returned by this query. For operations with no natural object, attach a stable
object instead (the record they belong to, a log row), or exclude those features from the sweep.
:::

## Downgrades

When a subject's entitlement shrinks (a plan downgrade from 10 seats to 3), the library does not select the objects
over the new limit; the application chooses them.

Use `peek` to check what still fits, decide which domain objects to drop, and `unfulfill` the fulfilment records
belonging to them. `attach` links each object to the fulfilment record of its quota.
