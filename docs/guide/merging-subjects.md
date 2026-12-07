# Merging duplicate subjects

When one person or entity has been recorded as two subjects (a user registered twice, two organisation records for
one club), `reassign_subject` moves everything bound to the duplicate to the subject that stays.

```python
from allowances import reassign_subject, SubjectRef

await reassign_subject(store, SubjectRef("auth.user", 42), SubjectRef("auth.user", 7))
```

The Django shortcut takes model instances:

```python
from allowances_django.shortcuts import reassign_subject

await reassign_subject(duplicate_user, kept_user)
duplicate_user.delete()
```

`allowances.sync` and `allowances_django.sync.shortcuts` have the same function for synchronous code.

## What moves

| Bound to `old` | After the merge |
|---|---|
| Wallets, live (open or closed) and archived | Held by `new`, with the same id, balance and ledger entries |
| Modifiers | Apply to `new` |
| Memberships with `old` as member or as group | Name `new`; a membership `new` already has is kept once |
| Ledger entries with `actor` `old`, live and archived (`actors=True`) | `actor` is `new` |

No ledger entry is written: balances are not transferred, the wallets change holder. A negative balance moves like any
other, so a debt follows the subject. The ids, amounts, fulfilment records and attached objects of the ledger stay as
they are; `actor` is the only ledger field the merge changes, and `actors=False` leaves it too.

## Operations made under the old subject

The wallets keep their ids, so every operation recorded before the merge finishes on the moved wallets:

- `unfulfill(guid)` of a fulfilment made under `old` writes its stornos to the moved wallets and returns the amount
  to `new`'s balance;
- `attach(guid, obj)` of a fulfilment made under `old` attaches its entries, and `find_unattached_fulfillment_records`
  no longer lists it;
- `credit(wallet_id, ...)` and `transfer(...)` with an id of a moved wallet add to or draw from it;
- an `unfulfill` of a transfer out of `old` returns the amount to the moved wallet.

A `peek` or `fulfill` that names `old` after the merge finds no wallet of `old`: the subject holds nothing.

## Memberships

Every membership of `old` is moved to `new`. When `old` and `new` were both members of a group, `new` stays a member
once; when a subject was a member of both, it stays a member of `new` once.

A merge whose memberships would form a cycle raises `MembershipCycleError` and changes nothing: `old` is a member of
`new` (directly or through other groups), or `new` of `old`. Remove that membership first.

## Concurrent operations

`reassign_subject` runs in one unit of work. It takes the membership lock (`Store.lock_memberships()`), then locks
every live wallet of `old`, and with `actors=True` every live wallet holding an entry whose actor is `old`, in one
`Store.lock_wallets` call, in ascending id, the [lock order](/api/core#lock-order) of every other operation:

- An operation that holds one of those wallets (`credit`, `fulfill`, `transfer`, `unfulfill`, `close_wallet`, archival)
  completes first; the merge then moves the wallet with its result.
- An operation that addresses wallets or records by id waits while the merge holds them, then acts on the moved
  wallets: `credit`, `transfer`, `unfulfill` and `close_wallet` with an id of a moved wallet or a guid of a record
  made under `old`, and a `fulfill` naming `old` that chose its wallets before the merge committed. A credit to the
  wallet id lands in the wallet `new` now holds.
- An operation that looks wallets up by subject and names `old` acts on `old` as it is when it reads it.
  `plan_switch` and `cancel_scheduled_switch` lock the wallets they found, wait for the merge, read `old`'s wallets
  again under the locks and find none: `plan_switch` closes nothing and opens the new plan's wallets for `old`, while
  the moved plan wallets stay open with `new`; `cancel_scheduled_switch` cancels nothing. `open_wallet` naming `old`
  opens a wallet for `old`. A repeated `reassign_subject` moves what they created to `new`.
- `add_member` and `remove_member` wait for the merge and then see the moved memberships.

The merge moves the rows committed before it updates them: under READ COMMITTED, the isolation level of PostgreSQL and
Django, the update reads the rows anew, so a wallet opened for `old` while the merge waits for its locks is moved too. A
wallet opened for `old`, or a ledger entry written with the actor `old`, by a unit of work that commits after the
merge's update stays with `old`. Stop creating wallets for `old` first (for example, deactivate the duplicate account),
or call `reassign_subject` again: a repeated merge moves what is left and changes nothing else.

## Stores

`reassign_subject` uses two optional store methods, `subject_wallet_ids` and `reassign_subject`; every store shipped
with the library implements them. A custom store without them raises `UnsupportedOperationError` for this function
only; see [Writing a backend](/backends/writing-a-backend#optional-methods).
