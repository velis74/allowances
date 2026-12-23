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
| Wallets, live (open or closed) and archived | Held by `new`, with the same id, balance and ledger entries; a [consolidated](#consolidating-wallets) wallet is emptied and archived first |
| Modifiers | Apply to `new` |
| Memberships with `old` as member or as group | Name `new`; a membership `new` already has is kept once |
| Ledger entries with `actor` `old`, live and archived (`actors=True`) | `actor` is `new` |

Without [consolidation](#consolidating-wallets) no ledger entry is written: balances are not transferred, the wallets
change holder. A negative balance moves like any other, so a debt follows the subject. The ids, amounts, fulfilment
records and attached objects of the ledger stay as they are; `actor` is the only ledger field the merge changes, and
`actors=False` leaves it too.

## Consolidating wallets

With `consolidate=True` the merge first settles each wallet of `old` into a wallet `new` already holds, so the merged
subject holds one wallet of each kind instead of two:

```python
await reassign_subject(store, duplicate, kept, consolidate=True)
```

A wallet of `old` is settled when it and a wallet of `new` are both valid now and have the same wallet type, currency,
`source`, `overdraft_limit` and `valid_until`. Its balance, positive or negative, moves to that wallet as a pair of
`TRANSFER` entries under one fulfilment record, with the actor `new`: a debt of `old` reduces `new`'s balance and may
make it negative, also below `-overdraft_limit`. The settlement merges existing debt and is not limited by the
`overdraft_limit`; a later `fulfill` takes nothing from that wallet in the [overdraft
pass](/guide/overdraft#below-the-limit) until its balance is above `-overdraft_limit` again. A target that is negative
after the settlement has `first_overdraft_at` the earlier of its own and the settled wallet's, or now when neither has
one. The emptied wallet keeps its validity and is archived, and its archive is held by `new`. Grant wallets are settled
like consumable ones.

- Several wallets of `old` of one kind are all settled into the same wallet of `new`.
- When `new` holds several wallets of that kind, the oldest one (by `(created_at, id)`) receives them; the others stay
  as they are.
- Not settled, and moved unchanged: plan wallets (`source == "plan"`; the next [plan
  switch](/guide/plans-and-archival#plan-switch) of `new` closes them), windowed wallets (their balance is a per-window
  allotment), wallets with an `allotment` (a plan switch adjusts them), closed and expired wallets, and wallets without
  a wallet of the same kind at `new`. Two such wallets of `old` are not merged with each other.

The settled wallets are archived, so an operation recorded on them before the merge behaves as on any [archived
wallet](/guide/reversals#reversing-entries-of-archived-wallets): `unfulfill` of an earlier fulfilment or transfer
restores the wallet, held by `new`, and writes its stornos there, so `new` then holds a second wallet of that kind with
the refunded amount. `credit` or `transfer` with its id raises `WalletNotFoundError`. The default,
`consolidate=False`, keeps every wallet and writes no ledger entry.

## Operations made under the old subject

Without consolidation the wallets keep their ids, so every operation recorded before the merge finishes on the moved wallets:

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

`reassign_subject` runs in one unit of work. It locks `old` and `new` (`lock_subject`, in ascending `str(subject)`), so
an `acquire_wallet` for either subject waits for the merge, and the memberships of `old`, `new`, their transitive groups
and the direct members of `old` (`lock_memberships_of`; see [Membership locks](/api/core#membership-locks)), so a
membership change that reads or changes their memberships waits too. Then it locks every wallet of `old`, live or
archived, with `actors=True` every wallet
holding an entry whose actor is `old`, and with `consolidate=True` every live wallet of `new`, one at a time in
ascending id, the [lock order](/api/core#lock-order) of every other operation:

- An operation that holds one of those wallets (`credit`, `fulfill`, `transfer`, `unfulfill`, `close_wallet`, archival)
  completes first; the merge then moves the wallet with its result. A wallet that an `unfulfill` restores from the
  archive while the merge waits for it is moved after the restore; one that the merge reaches first is restored after
  the merge, held by `new`.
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

`reassign_subject` uses two optional store methods, `subject_wallet_ids` and `reassign_subject`, and locks archived
wallets with two more, `archived_wallet_ids` and `lock_archived_wallet`; every store shipped with the library
implements them. A custom store without them raises `UnsupportedOperationError` for this function
only; see [Writing a backend](/backends/writing-a-backend#optional-methods).
