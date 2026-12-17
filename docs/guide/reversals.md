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

**Archived wallets get their stornos too**; see [Reversing entries of archived
wallets](#reversing-entries-of-archived-wallets).

**The storno records who reversed it.** `unfulfill(guid, actor=support_agent)` puts that actor on every storno entry;
the original entries keep theirs. Each storno carries a copy of the reversed entry's
[metadata](/guide/concepts#transaction), so a reversal shows the reason or ticket of the use it gives back.

## Reversing a transfer

A [`transfer`](/guide/credits-and-budgets#moving-money-between-wallets) writes its debit and credit under one record,
and `unfulfill(result.guid)` reverses both: the amount goes back to the source and comes out of the target.

The target has to still hold the amount. The check nets every storno of the record on the target, so consumption paid
from the transferred amount under the same guid is given back first. When the target's balance
(`max(effective_balance, 0)`) plus that net change is below zero (part of the amount has been spent under another
guid), `unfulfill` raises `InsufficientBalanceError` and writes nothing, for that transfer and for everything else
under the same guid. To return the unspent part, make a new `transfer` in the opposite direction.

An archived source or target is restored like any [archived wallet](#reversing-entries-of-archived-wallets); the check
uses the restored target's balance, so an expired target gives back what it had left when it expired.

## Reversing entries of archived wallets

A storno is always written to the wallet of the entry it reverses. When that wallet has been
[archived](/guide/plans-and-archival#archival) (drained, expired, or settled by a [consolidating
merge](/guide/merging-subjects#consolidating-wallets)), `unfulfill` restores it to live storage with its ledger, under
the same id, and writes the storno there:

- A wallet still valid at the reversal (`valid_until` empty or later) stays live, and the refunded amount can be spent
  again. A drained wallet is archived again by a later sweep, once it is drained and idle for the refund window.
- A wallet whose validity has ended is archived again in the same unit of work, storno included. The ledger shows the
  reversal; the amount stays expired.
- A plan wallet (`source="plan"`) without `valid_until` whose holder has a plan wallet of the same type and currency
  opened after it, valid at the reversal, has been replaced by a plan switch. It is closed at that wallet's opening
  time, as the switch closes a plan wallet, and archived again like an expired wallet: the refund stays expired.
  Wallets drained and archived by 0.5.2 and earlier are such wallets.

Entries of archived wallets are read with the store's optional `all_transactions_for_record`, and a wallet is
restored with its optional `restore_wallet` (both in every bundled store). A custom store without
`all_transactions_for_record` reverses only live entries; a store without `restore_wallet` raises
`UnsupportedOperationError` when an entry to reverse is on an archived wallet, and writes nothing.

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
before it. Entries of [archived](/guide/plans-and-archival#archival) wallets are no longer in live storage and are not
returned.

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

Archiving a wallet does not change the answer: an entry of an archived wallet counts until `unfulfill` writes its
storno, which it does also on [archived wallets](#reversing-entries-of-archived-wallets).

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
