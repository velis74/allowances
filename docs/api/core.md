# Core API

Everything in `allowances`. It depends only on the standard library.

Every engine function takes `store` first and is a coroutine function: its call is awaited. The engine awaits nothing
but store methods. Types, definitions, errors and `window_start` are plain. On Django,
[the shortcuts](/api/django#shortcuts) supply the store and the provider. [`allowances.sync`](#allowances-sync) has
every engine function as a plain function.

## Engine

### `peek`

```python
async def peek(store, feature, quantity, subjects, provider, at=None) -> FulfillmentResult
```

Whether a request could be met. Runs the same planning walk as `fulfill`, with `subjects` expanded by their groups, and
writes nothing — no transactions, no fulfilment record, no balance changes. A [right](/guide/permissions) held by any
expanded subject makes the answer satisfied.

`peek` reserves nothing: a concurrent call can spend the balance it reports as available.

### `fulfill`

```python
async def fulfill(store, feature, quantity, subjects, provider,
                  guid=None, allow_partial=False, at=None, *, actor=None,
                  metadata: dict | None = None) -> FulfillmentResult
```

Consume the licence, writing one transaction per wallet drawn from. A wallet whose effective rate is 0 and whose balance
is positive covers the rest of the request; its use is a `CONSUMPTION` entry of amount 0 and its balance is unchanged.

| | |
| --- | --- |
| `feature` | Name of a feature the provider knows. |
| `quantity` | How many units. Anything `Decimal(str(...))` accepts. |
| `subjects` | `{name: SubjectRef}`. The names are what `fulfillment_order` refers to. Each subject is expanded with its transitive groups under the same name — see [Memberships](/guide/fulfillment-order#memberships). |
| `guid` | Group this call with earlier ones under one record. `None` creates a fresh one. |
| `allow_partial` | Keep whatever was available instead of raising. |
| `at` | Treat this instant as "now" — validity windows, sliding windows, timestamps. |
| `actor` | `SubjectRef` recorded on every entry. `None` records the only subject of `subjects` when it holds exactly one, otherwise no actor. The actor is the caller's subject, never a group it was expanded to. |
| `metadata` | The application's data recorded on every consumption entry of this call, e.g. `{"reason": "newsletter", "ticket": 123}`. Stored as given, JSON-serialisable; the library does not read it. |

Every candidate wallet is locked in one `lock_wallets` call before balances are read; an existing record named by `guid`
is locked first. See [Lock order](#lock-order).

Raises `InsufficientBalanceError` when the request cannot be met in full and `allow_partial` is false. The whole call
rolls back; the exception carries the result the call would have returned.

### `attach`

```python
async def attach(store, guid, obj: ObjectRef) -> None
```

Point every not-yet-attached transaction under `guid` at the domain object it paid for. Already-attached transactions
are left alone. Raises `RecordNotFoundError` for an unknown guid.

### `unfulfill`

```python
async def unfulfill(store, guid, at=None, *, actor=None) -> None
```

Reverse everything under `guid` — consumption, credits and transfers — by writing matching storno entries, each recorded
with `actor` (who reversed it) and a copy of the reversed entry's `metadata`. Nothing is deleted or edited. A storno of
a zero entry is zero.

Idempotent — an already-reversed transaction is skipped. An unknown guid raises `RecordNotFoundError`.

A storno goes to the wallet of the entry it reverses, also when that wallet is archived: the wallet is restored to live
storage with its ledger and keeps its id. A wallet still valid at `at` stays live and the refunded amount can be spent
again; a wallet whose `valid_until` is at or before `at` is archived again with the storno, and the amount stays
expired. A restored plan wallet without `valid_until` whose holder has a later plan wallet of the same type and currency
is closed at that wallet's opening time and archived again. See [Reversing entries of archived wallets](/guide/reversals#reversing-entries-of-archived-wallets).

Reversing a transfer takes the amount back from its target. The check nets all of the record's stornos on the target, so
consumption of the transferred amount under the same guid is given back first. When the target would end below zero
(`max(effective_balance, 0)` plus that net change is negative; a restored target's balance counts),
`InsufficientBalanceError` is raised and nothing is written.

The record is locked first. Its live and archived entries are read in one statement, with the store's optional
`all_transactions_for_record` (without it only live entries are reversed). Then the wallets of the entries to reverse
are taken one at a time, in ascending id: a live wallet is locked with `lock_wallets`, an archived one is restored with
the optional `restore_wallet`. A wallet that a concurrent operation moved between live and archived storage meanwhile
is taken from where it is now. Without `restore_wallet`, `UnsupportedOperationError` is raised when an entry to reverse
is on an archived wallet, and nothing is written. An entry whose wallet is neither live nor archived is not reversed.

### `plan_switch`

```python
async def plan_switch(store, subjects, open_wallets: Sequence[WalletSpec],
                      effective_date=None) -> list[Wallet]
```

Move these subjects onto the plan described by `open_wallets`, atomically. Only wallets with `source == "plan"` take
part. A spec with `on_switch` `ADJUST` or `TOP_UP` keeps the subject's current plan wallet of the same type and currency
and adjusts it; every other current plan wallet is closed at `effective_date` and the remaining specs are opened. Each
spec is applied once per subject. Returns the resulting wallets, kept or opened, per subject in spec order.

A future `effective_date` schedules the switch: closing and opening take effect through validity dates, adjustments
apply from that date. A pending switch for the same subject is cancelled first. See [Plan
switch](/guide/plans-and-archival#plan-switch) and [Switch policies](/guide/plans-and-archival#switch-policies).

### `cancel_scheduled_switch`

```python
async def cancel_scheduled_switch(store, subjects) -> int
```

Cancel the not-yet-effective switch of these subjects: closed wallets get their previous `valid_until` back, scheduled
adjustments are dropped, wallets it would have opened end before they begin. Returns how many subjects had a switch
cancelled.

### `open_wallet`

```python
async def open_wallet(store, subject: SubjectRef, spec: WalletSpec, *, source: str,
                      effective_date=None) -> Wallet
```

Open one wallet, valid from `effective_date` (default now). `source` is stored on it; a wallet whose source is not
`"plan"` is never closed or adjusted by `plan_switch`. A spec with `on_switch` `ADJUST` or `TOP_UP` records its balance
as the wallet's `allotment`.

### `acquire_wallet`

```python
async def acquire_wallet(store, subject: SubjectRef, spec: WalletSpec, *, source: str) -> Wallet
```

The wallet of `subject` for one purpose, opened on first use: the oldest live wallet of `subject` valid now (by
`(created_at, id)`) with the `wallet_type` and `currency` of `spec` and with `source`. When there is none, a wallet is
opened from `spec`, valid from now, as by `open_wallet`. The other fields of `spec` (balance, `overdraft_limit`,
`reset_config`, `valid_until`) apply only to an opened wallet. The returned wallet is not locked. Raises `ValueError`
when `spec.valid_until` is now or earlier: a wallet opened from it would never be valid, and every call would open
another one.

Runs in a unit of work, also inside the caller's. It first locks `subject` with the store's optional `lock_subject`, so
concurrent calls for one subject run one after another and return the same wallet; a store without `lock_subject`
takes the membership lock instead (`Store.lock_memberships()`), which serialises them with every other such call and
every membership change. `lock_subject` is not a membership lock: a unit of work that acquires the wallet of a group
and then adds a member to it does not wait for one that acquires the member's wallet and adds the same membership. In
a unit of work of the caller, call it before membership changes and before anything that locks wallets, or call
[`lock_subjects`](#lock-subjects) first (see [Lock order](#lock-order)).

### `credit`

```python
async def credit(store, wallet_id, amount, *, guid=None, obj: ObjectRef | None = None,
                 actor: SubjectRef | None = None, at=None,
                 metadata: dict | None = None) -> Transaction
```

Add a positive `amount` to a wallet's balance, as a `GRANT` transaction recorded with `actor` and `metadata`. `obj`
attaches it to whatever paid for it. `guid` files it under a fulfilment record so `unfulfill(guid)` reverses it; an
existing record is locked before the wallet.

Raises `WalletNotFoundError` for an unknown or archived wallet, `UnsuitableWalletError` for a windowed wallet or one not
valid at `at`, `ValueError` for an amount that is not positive.

### `transfer`

```python
async def transfer(store, from_wallet_id, to_wallet_id, amount, *, guid=None,
                   obj: ObjectRef | None = None, actor: SubjectRef | None = None,
                   at=None, metadata: dict | None = None) -> FulfillmentResult
```

Move a positive `amount` from one wallet to another of the same currency. Writes two `TRANSFER` transactions under one
fulfilment record (`guid`, or a new one): a debit of `-amount` on the source and a credit of `amount` on the target,
both recorded with `actor` and `metadata` and attached to `obj` when given. The wallet types may differ. A windowed
wallet's stored allotment is not changed; the entries count in its window like any other.

The source must hold the amount — `max(effective_balance, 0) >= amount`; overdraft is never used. Both wallets are
locked in one `lock_wallets` call; an existing record named by `guid` is locked first.

Returns a `FulfillmentResult` with `requested == granted == amount`, `satisfied=True`, `transactions=[debit, credit]`
and the record's `guid`. `unfulfill(guid)` reverses both legs.

Raises `ValueError` for an amount that is not positive, `WalletNotFoundError` for an unknown or archived wallet,
`UnsuitableWalletError` for the same wallet on both sides, different currencies or a wallet not valid at `at`, and
`InsufficientBalanceError` when the source does not hold the amount (its `result.granted` is what the source holds).
Nothing is written when it raises.

### `close_wallet`

```python
async def close_wallet(store, wallet_id, *, at=None) -> Wallet
```

End a wallet at `at` (default now) — revoke a right, close a budget. A scheduled plan-switch change already due at `at`
is applied first. `valid_until` becomes `at` unless the wallet already ends earlier, and a scheduled switch record not
yet effective is dropped. No ledger entry is written and the balance is unchanged; `archive_expired_wallets` archives
the wallet later. Returns the closed wallet. Raises `WalletNotFoundError` for an unknown or archived wallet.

### `adjust_wallet`

```python
async def adjust_wallet(store, wallet_id, allotment, *, at=None) -> Wallet
```

Give a wallet that has an `allotment` a new one, with `ADJUST` arithmetic: a windowed wallet gets the new per-window
allotment, a stored balance moves by the difference (booked as a `GRANT` transaction, possibly negative). Raises
`WalletNotFoundError` or, for a wallet without an allotment, `UnsuitableWalletError`.

### `consumed`

```python
async def consumed(store, wallet_id, since, until) -> Decimal
```

Net amount drawn from a wallet in `[since, until]`: consumption minus reversals of consumption booked in that interval.
Credits, transfers, adjustments and their reversals are not counted. The figure to bill for a [postpaid
budget](/guide/credits-and-budgets#postpaid-budget).

### `archive_expired_wallets`

```python
async def archive_expired_wallets(store, at=None, *, refund_window=DEFAULT_REFUND_WINDOW) -> int
```

Move into the archive the wallets whose `valid_until` is at or before `at` (a wallet is valid until, not including, its
`valid_until`) and the drained wallets whose last ledger entry is dated at or before `at - refund_window`. Returns how
many. `DEFAULT_REFUND_WINDOW` (in `allowances` and `allowances.sync`) is 30 days.

A drained wallet has a balance of zero or below, at least one ledger entry, no `reset_config`, no `overdraft_limit`, no
`allotment`, no scheduled plan switch and a `source` other than `"plan"`. A drained plan wallet stays live until a plan
switch closes it, as an undrained one does, and is archived once expired. Drained wallets are found with the store's
optional `find_drained_wallets`; without it only expired wallets are archived. Expired wallets do not wait for the
refund window. Run it from a periodic job: fulfilment ignores expired wallets and leaves drained wallets live. See
[Archival](/guide/plans-and-archival#archival).

### `find_unattached_fulfillment_records`

```python
async def find_unattached_fulfillment_records(store, older_than=None) -> list[FulfillmentRecord]
```

Records holding a `CONSUMPTION` transaction without an attached object; the operation that consumed it may have failed.
Credit and transfer entries never make a record match. `older_than` limits the result to records created at or before
that instant, which excludes operations still in progress.

### `transactions_for_object`

```python
async def transactions_for_object(store, obj) -> list[Transaction]
```

The ledger entries of one domain object (`ObjectRef`), oldest first: every live entry attached to it by `attach`,
`credit(obj=)` or `transfer(obj=)`, and every storno that reverses one of them. Stornos carry no object of their own;
they are found through `storno_of_id` within the entries' fulfilment records. The sum of `amount` over the result is the
object's net effect on the ledger: consumption is negative, its storno gives it back. See [Entries of an
object](/guide/reversals#entries-of-an-object).

A storno that reverses an entry of another object is left out. Entries of archived wallets are not returned. An unknown
object gives `[]`. Raises `UnsupportedOperationError` when the store does not implement the optional
`transactions_for_object` (see [Store](#store)).

### `transactions_for_wallet`

```python
async def transactions_for_wallet(store, wallet_id, *, since=None, until=None) -> list[Transaction]
```

The ledger entries of a live wallet booked in `[since, until]`, stornos included, ordered by `(created_at, id)`; `None`
leaves a bound open. Each entry carries `storno_of_id` and `reversed_by_id`, so an entry reversed after `until` still
names its storno. An archived or unknown wallet gives `[]`. See [Reading the ledger](/guide/reversals#reading-the-ledger).

### `transactions_for_subject`

```python
async def transactions_for_subject(store, subject: SubjectRef, *, kinds=None, since=None,
                                   until=None) -> list[Transaction]
```

The ledger entries of every live wallet `subject` holds, valid or not, booked in `[since, until]` (`None` leaves a bound
open), ordered by `(created_at, id)`. `kinds` (a list of `TransactionKind`) limits the result to those kinds. Wallets of
the subject's groups and archived wallets are not included. Read in one store call with the optional
`transactions_for_subject`; a store without it is read wallet by wallet through `subject_wallet_ids`. Raises
`UnsupportedOperationError` when the store implements neither (see [Store](#store)).

### `is_reversed`

```python
async def is_reversed(store, guid, *, lock=False) -> bool
```

Whether every entry of the fulfilment record `guid`, live and archived, is a storno or has one, as after
`unfulfill(guid)`; `True` for a record without entries. An entry added under the guid after the reversal makes it
`False` again. Archiving a wallet does not change the answer; `unfulfill` writes the stornos of entries of archived
wallets too.
`lock=True` locks the record as `unfulfill` does, until the caller's unit of work ends, so a reversal or replacement
decided on the answer within that unit of work does not race another one. Raises `RecordNotFoundError` for an unknown
`guid`, and `UnsupportedOperationError` when the store does not implement the optional
`all_transactions_for_record` (see [Store](#store)).

### `add_member`

```python
async def add_member(store, member: SubjectRef, group: SubjectRef) -> None
```

Make `member` a direct member of `group`. A group is any subject; groups may be members of groups. An existing
membership is left as it is. Raises `MembershipCycleError` when `member` is `group` or `group` is already, directly or
transitively, a member of `member`.

The cycle check runs under the membership locks of `member`, `group` and the subjects it reads, so two concurrent
additions cannot form a cycle together, and additions in unconnected parts of the membership graph (other tenants) do
not wait for each other; see [Membership locks](#membership-locks).

### `remove_member`

```python
async def remove_member(store, member: SubjectRef, group: SubjectRef) -> bool
```

Remove the direct membership of `member` in `group`. Returns whether it existed. Memberships through other groups are
unaffected. Locks the memberships of `member` and `group` ([Membership locks](#membership-locks)).

### `lock_subjects`

```python
async def lock_subjects(store, subjects: Iterable[SubjectRef]) -> None
```

Lock `subjects` for the rest of the caller's unit of work as `acquire_wallet` and the membership changes lock them:
every subject with the store's optional `lock_subject`, then the memberships of every subject with
`lock_memberships_of`, each in ascending `str(subject)` (a store without them: the membership lock). A later call in the
unit of work that locks one of them again does not wait for it, also inside a nested unit of work that is rolled back.
Called outside a unit of work of the caller, the locks end when it returns.

A unit of work that makes several calls which lock subjects (`acquire_wallet`, `add_member`, `remove_member`,
`reassign_subject`) calls it first with the subjects of all of them:

```python
async with store.unit_of_work():
    await lock_subjects(store, [alice, bob, editors, staff])
    await add_member(store, alice, editors)
    await add_member(store, bob, staff)
```

Two such units of work over common subjects then cannot wait for each other in a cycle. The subjects a cycle check of
`add_member` reads beyond its member and group (see [Membership locks](#membership-locks)) are still locked by the call
itself; a unit of work that waits for a concurrent membership change of one of them can end with a deadlock error, which
a retry resolves.

### `groups_of`

```python
async def groups_of(store, subject: SubjectRef) -> list[SubjectRef]
```

Every group `subject` belongs to, directly or through other groups: breadth-first, each group once. Direct groups come
first, in membership creation order; each further depth lists the groups of the previous depth's members in that depth's
order, each member's groups in creation order. `subject` itself is not included. Terminates on cyclic data.

### `reassign_subject`

```python
async def reassign_subject(store, old: SubjectRef, new: SubjectRef, *, actors=True,
                           consolidate=False) -> None
```

Moves everything bound to `old` to `new`, for one person or entity recorded as two subjects. See [Merging duplicate
subjects](/guide/merging-subjects).

- Every wallet held by `old`, live (open or closed) and archived, is held by `new`, with its id, balance (a negative one
  too) and ledger entries unchanged, except the wallets consolidated with `consolidate=True` (below). Without
  `consolidate=True` no ledger entry is written.
- With `consolidate=True`, a wallet of `old` valid now is first settled into the oldest wallet of `new` valid now of the
  same wallet type, currency, `source`, `overdraft_limit` and `valid_until`: its balance, negative too, moves there as a
  pair of `TRANSFER` entries with the actor `new` (the target may end below `-overdraft_limit`), and the emptied wallet
  is archived with its validity unchanged; `unfulfill` of an earlier entry on it restores it, held by `new`. Plan
  wallets (`source == "plan"`; the next `plan_switch` of `new` closes them), windowed wallets and wallets with an
  `allotment` are not settled. See [Consolidating wallets](/guide/merging-subjects#consolidating-wallets).
- Every modifier of `old` applies to `new`.
- Every membership names `new` instead of `old`, as member and as group; a membership `new` already has is kept once.
- With `actors=True`, every ledger entry, live and archived, whose `actor` is `old` has the actor `new`.

`old == new` changes nothing. Raises `MembershipCycleError` when the merged memberships would form a cycle (`old` is a
direct or transitive group of `new`, or the other way round), and `UnsupportedOperationError` when the store does not
implement the optional `subject_wallet_ids` and `reassign_subject` (see [Store](#store)). Nothing is changed when it
raises.

Runs in one unit of work: it locks `old` and `new` with `lock_subject`, the memberships of `old`, `new`, their
transitive groups and the direct members of `old` with `lock_memberships_of` (in ascending `str(subject)`; see
[Membership locks](#membership-locks)), then locks the wallets of
`old`, with `actors=True` the wallets holding an entry whose actor is `old`, and with `consolidate=True` the live
wallets of `new`, one at a time in ascending id (a live wallet with `Store.lock_wallets`, an archived one with the
store's optional `archived_wallet_ids` and `lock_archived_wallet`), then moves the rows. An `unfulfill` that restores an
archived wallet of `old` meanwhile waits for the merge and restores it held by `new`. An operation that holds one of
those wallets completes first and its effect is moved with the wallet; one that reaches them later waits, then works on
the moved wallets. A wallet or ledger entry of `old` committed after the merge has updated the rows stays with `old`;
see [Concurrent operations](/guide/merging-subjects#concurrent-operations).

### `effective_balance`

```python
async def effective_balance(store, wallet, at=None) -> Decimal
```

The balance that governs decisions. For an ordinary wallet, its stored balance. For a [windowed](/guide/sliding-windows)
one, the allotment plus every transaction inside the current window.

### `effective_allowances`

```python
async def effective_allowances(store, subject: SubjectRef, *, at=None, wallet_types=None,
                               currencies=None) -> list[Allowance]
```

What `subject` holds at `at` (default now): every live wallet of the subject and of every group in `groups_of(subject)`,
of any currency and wallet type, each as an [`Allowance`](#allowance) with its holder, depth and effective balance. See
[What a subject holds](/guide/concepts#what-a-subject-holds).

| | |
| --- | --- |
| `wallet_types` | Iterable of `WalletType`. `None` reads both `GRANT` and `CONSUMABLE`. |
| `currencies` | Iterable of currency names. `None` reads every currency. |

The wallets of all those subjects are read in one `find_wallets` call, and only wallets valid at `at` are kept. A wallet
with a scheduled plan-switch change due at `at` is returned with the change applied, without writing it. Wallets of
every balance are listed, zero and negative included; filter on `balance` to keep what is held. The list is ordered by
`depth`, then by the holder's position in `groups_of`, then in the store's wallet order.

Locks nothing and writes nothing; like `peek`, it reserves nothing.

### Lock order

Every operation takes its locks in one global order:

1. subjects (`lock_subject`), in ascending `str(subject)` within one call: `acquire_wallet`, `reassign_subject` and
   `lock_subjects`;
2. the memberships of subjects (`lock_memberships_of`), in ascending `str(subject)` within one pass: `add_member`,
   `remove_member`, `reassign_subject` and `lock_subjects` (see [Membership locks](#membership-locks));
3. the membership lock (`Store.lock_memberships()`): these functions on a store without `lock_subject` or
   `lock_memberships_of`;
4. a fulfilment record;
5. wallets, in ascending wallet id, before reading the balances an operation relies on: `fulfill`, `transfer`,
   `close_wallet`, `plan_switch`, `cancel_scheduled_switch` and `archive_expired_wallets` lock every wallet they use in
   one `Store.lock_wallets` call, which takes the locks in ascending id; `credit` and `adjust_wallet` lock their one
   wallet with `get_wallet(..., lock=True)`. `unfulfill` and `reassign_subject` also take archived wallets and lock one
   wallet at a time in ascending id: a live wallet with `lock_wallets`, an archived one through its archive row
   (`restore_wallet`, `lock_archived_wallet`). A wallet that the operation they waited for moved between live and
   archived storage is taken again from where it is now;
6. ledger entries: `attach` and `reassign_subject` lock the entries they change in ascending id.

No operation takes a lock of an earlier step after one of a later step. Several calls in one unit of work of the
caller hold their locks until it ends, so the caller keeps the same order across them: `acquire_wallet` before the
membership changes, and both before any call that locks wallets. Subjects are locked call by call: two units of work
that each make several calls which lock subjects, over common subjects in different orders (two imports adding the same
members, an `add_member` followed by an `acquire_wallet` of its group), can wait in a cycle, and so can a unit of work
that calls `fulfill` and then `acquire_wallet` with a concurrent `reassign_subject` or `acquire_wallet`; the database
aborts one of them with a deadlock error, and a retry succeeds. A unit of work that composes several such calls calls
[`lock_subjects`](#lock-subjects) first with all their subjects, which takes steps 1 and 2 for all of them in one
ascending pass each; the calls that follow find those locks held.

#### Membership locks

Membership changes lock the memberships of subjects with the store's optional `lock_memberships_of`, a lock per
subject separate from `lock_subject`. `add_member(member, group)` locks the memberships of `member`, `group` and the
subjects of one of two walks through the memberships:

- down from `member`: its direct and transitive members, read with the store's optional `memberships_in`; the
  membership forms a cycle when `group` is among them;
- up from `group`: its direct and transitive groups; the membership forms a cycle when `member` is among them.

The walks advance one level at a time, always the one that has reached fewer subjects (the downward one on a tie), and
the first one to end is used: a member without members of its own (a user) locks only itself and `group`, and a team of
500 users joining a club of a federation locks the team, the club and the federation. A store without `memberships_in`
walks up only.
`remove_member` locks the memberships of `member` and `group`. `reassign_subject` locks those of `old`, `new`, their
transitive groups (read by its cycle check) and, with `memberships_in`, the direct members of `old`, whose memberships
it rewrites. Below, "locks a subject" means locks its memberships.

The walk is read before the locks, which are then taken in one ascending pass, and read again under them. When the
second read names a subject the pass did not lock (a membership change committed between the reads), a new pass locks
both sets. Each pass runs in a nested unit of work, rolled back before the next one: on PostgreSQL the rollback to the
savepoint releases the pass's row locks, so no pass waits while it holds a lock out of ascending order. On MySQL, where
InnoDB keeps the row locks of a rolled-back savepoint, a repeated pass can end with a deadlock error, which a retry
resolves.

Concurrent additions cannot form a cycle together:

1. every membership write locks the member and the group of each membership it adds, removes or rewrites;
2. a walk up reads the groups of the subjects it holds, a walk down the members of the subjects it holds, and the check
   uses the read made while every one of them is locked;
3. a write that changes what a check read changes a membership whose member (walk up) or group (walk down) the check
   holds, so one of the two waits until the unit of work of the other ends;
4. locks are held until the unit of work ends, so the committed operations have the effect of running one after
   another in the order of their commits, and each check reads the memberships every operation before it committed;
5. a sequence of additions, each refused when it would close a cycle, never stores one.

A membership change locks only subjects connected to its member or group through memberships. Changes in parts of the
graph with no membership between them, such as the tenants of a multi-tenant application, lock different rows and do not
wait for each other; on MySQL and MariaDB under REPEATABLE READ the first lock of a subject's row can wait for the first
lock of another subject's row and end with a deadlock error ([Django backend](/backends/django#concurrency)). Within one
part, two changes wait for each other only when they share a locked subject: two members joining one group do, two
members joining two teams of one club do not. The checks read the memberships committed when each statement starts (READ
COMMITTED, the default of PostgreSQL); under REPEATABLE READ a check reads the snapshot its transaction took and can
miss a membership committed while it waited for a lock.

The row update of `reassign_subject` also locks every wallet of `old` committed after its wallet locks. Such a
wallet has a higher id than the locked ones unless its id was assigned before theirs and it committed later. Only then
can two operations wait for each other: one that holds that wallet and waits for a wallet the merge holds (a `fulfill`
or `transfer` over both). The database detects the cycle and aborts one of the two units of work with a deadlock
error; it can be retried. Apart from this case, two operations never wait for each other in a cycle.

## Types

All frozen dataclasses, from `allowances.types`.

### `SubjectRef`

```python
SubjectRef(type: str, id) -> SubjectRef
SubjectRef.parse("auth.user:42")
```

The holder of a wallet. `id` is converted to `str`; integer, UUID and slug primary keys are supported. `type` is an
opaque string a backend maps back to a real object; the Django adapter uses `"app_label.modelname"`.

### `ObjectRef`

Same shape, for the object a fulfilment paid for.

### `Wallet`

`id`, `subject`, `wallet_type`, `currency`, `balance`, `created_at`, `valid_from`, `valid_until`, `overdraft_limit`,
`first_overdraft_at`, `reset_config`, `source` (default `"plan"`, the value of `PLAN_SOURCE`), `allotment` (`None`
unless opened with an `ADJUST` or `TOP_UP` policy), `scheduled` (what a not-yet-effective plan switch changes on it;
written by the engine).

`is_valid_at(at)` — whether fulfilment can see it.

### `Transaction`

`id`, `wallet_id`, `kind`, `amount` (signed), `created_at`, `record_guid`, `feature`, `storno_of_id`, `obj`, `actor`,
`metadata`, `reversed_by_id`.

`storno_of_id` is the id of the entry a storno reverses. `reversed_by_id` is the id of the storno that reverses the
entry, `None` while it is not reversed; the stores shipped with the library fill it on every entry they read.

`amount` is negative for consumption and for the debit leg of a transfer, positive for a grant and for the credit leg of
a transfer, zero for the use of a right; a storno carries the negated amount of the entry it reverses. `actor` is the
`SubjectRef` on whose behalf the entry was made, or `None`. `metadata` is the application's `dict` given to `fulfill`,
`credit` or `transfer`, or `None`; a storno carries a copy of the reversed entry's, and plan adjustments carry none. The
library neither prescribes nor reads its keys and does not validate it. It must be JSON-serialisable: the Django and
adorm stores keep it in a JSON column. `MemoryStore` keeps a deep copy, so changing the caller's `dict` afterwards does
not change the entry.

### `WalletSpec`

```python
WalletSpec(wallet_type, currency, balance=Decimal("0"),
           overdraft_limit=None, reset_config=None, valid_until=None,
           on_switch=SwitchPolicy.REPLACE)
```

A wallet to open, without saying for whom. Used by `plan_switch` and `open_wallet`. `on_switch` is what a plan switch
does with the subject's existing plan wallet of the same type and currency.

### `SwitchPolicy`

`REPLACE` closes the existing wallet and opens a new one. `ADJUST` keeps it and moves its balance by *new − old
allotment*, possibly below zero. `TOP_UP` keeps it and adds only a positive difference; both record the new allotment.
On a windowed wallet `ADJUST` and `TOP_UP` both set the per-window allotment to the new amount. A wallet without an
allotment, or one whose windowed-ness differs from the spec's, is replaced.

### `Allowance`

One wallet a subject holds, directly or through a group, as `effective_allowances` returns it.

| Field | Type | |
| --- | --- | --- |
| `wallet` | `Wallet` | the wallet as it is at `at`, with a due scheduled change applied |
| `holder` | `SubjectRef` | the wallet's owner: the queried subject or one of its groups |
| `depth` | `int` | 0 for the subject itself, 1 for a direct group, 2 for a group of a direct group, … |
| `balance` | `Decimal` | `effective_balance` of the wallet at `at`; for a windowed wallet, the balance left in the current window |

### `FulfillmentResult`

`requested`, `granted`, `satisfied`, `transactions`, `guid`, `modifier_applied`.

`modifier_applied` is the factor used, the smallest of the modifiers that apply; `None` when no modifier changed the
cost.

### `WalletType` / `TransactionKind`

`WalletType.GRANT` / `CONSUMABLE`. `TransactionKind.GRANT` / `CONSUMPTION` / `TRANSFER` / `STORNO`. String enums, so
they compare equal to their values. A `GRANT` transaction is a credit or a balance change made by a plan adjustment; a
`TRANSFER` transaction is one leg of `transfer`.

## Definitions

### `DefinitionProvider`

```python
class DefinitionProvider(abc.ABC):
    def get_feature(self, name: str) -> FeatureDefinition: ...
    def get_currency(self, name: str) -> CurrencyDefinition: ...
```

An implementation may read definitions from a dict, a settings module or a remote service.

### `DictProvider`

```python
DictProvider(config: dict | None = None)
```

Reads the [configuration shape](/guide/concepts) from a dict. The Django adapter's `SettingsProvider` subclasses this to
read `settings.ALLOWANCES`.

### `FeatureDefinition`

`name`, `grant`, `consumable`, `subjects`, `fulfillment_order`, `overdraft`.

`fulfillment_order` is a list of `(wallet_type, subject_name, source)` steps — `DictProvider` parses two-element steps
and bare strings into this shape with `None` for the missing parts — or a callable.

`section_for(wallet_type)` returns the matching `FeatureSection` or `None`.

### `FeatureSection`

`currencies` — a tuple of `CurrencySpec`. `rate_for(currency)` returns the conversion rate or `None`; `currency_names`
lists them.

### `CurrencyDefinition`

`name`, `general`, `round_fn`.

## Store

The storage port. See [How the port works](/backends/) for the obligations, including the lock order and comparable
wallet ids, and [Writing a backend](/backends/writing-a-backend) for the full method list.

`allowances.store.Store` is a `runtime_checkable` `Protocol` — there is nothing to inherit. Every method except
`unit_of_work` is a coroutine function; `unit_of_work()` returns an asynchronous context manager
(`async with store.unit_of_work():`). A store whose methods never suspend also serves `allowances.sync`.

`transactions_for_object(*, obj)`, `all_transactions_for_record(*, record_guid)`, `restore_wallet(*, wallet_id)`,
`find_drained_wallets(*, idle_since)`, `transactions_for_subject(*, subject, kinds, since, until)`,
`subject_wallet_ids(*, subject, actors)`, `archived_wallet_ids(*, subject, actors)`, `lock_archived_wallet(*,
wallet_id)`, `reassign_subject(*, old, new, actors)`, `lock_subject(*, subject)`, `lock_memberships_of(*, subject)` and
`memberships_in(*, groups)` are optional store methods, not members of the protocol, so `isinstance(store, Store)` does
not depend on them. Without `transactions_for_object`, the engine function
[`transactions_for_object`](#transactions-for-object) raises `UnsupportedOperationError`; without
`all_transactions_for_record`, [`is_reversed`](#is-reversed) does and [`unfulfill`](#unfulfill) reverses only live
entries; without `restore_wallet`, `unfulfill` raises it when an entry to reverse is on an archived wallet; without
`find_drained_wallets`, [`archive_expired_wallets`](#archive-expired-wallets) archives only expired wallets; without
both `transactions_for_subject` and `subject_wallet_ids`, [`transactions_for_subject`](#transactions-for-subject) does;
without `subject_wallet_ids` or the store's `reassign_subject`, [`reassign_subject`](#reassign-subject) does, and
without `archived_wallet_ids` or `lock_archived_wallet` it locks only live wallets. Without `lock_subject`,
[`acquire_wallet`](#acquire-wallet), [`add_member`](#add-member), [`remove_member`](#remove-member),
[`reassign_subject`](#reassign-subject) and [`lock_subjects`](#lock-subjects) serialise through the membership lock;
without `lock_memberships_of`, the membership changes do; without `memberships_in`, `add_member` walks up only (see
[Membership locks](#membership-locks)). Every other function works. All stores shipped with the library implement them.

## `allowances.sync`

The synchronous API; see [Synchronous API](/guide/synchronous).

Every engine function above, with the same name, signature and docstring, as a plain function that returns what the
coroutine returns: `acquire_wallet`, `add_member`, `adjust_wallet`, `archive_expired_wallets`, `attach`, `cancel_scheduled_switch`,
`close_wallet`, `consumed`, `credit`, `effective_allowances`, `effective_balance`,
`find_unattached_fulfillment_records`, `fulfill`, `groups_of`, `is_reversed`, `lock_subjects`, `open_wallet`, `peek`,
`plan_switch`,
`reassign_subject`, `remove_member`, `transactions_for_object`, `transactions_for_subject`, `transactions_for_wallet`,
`transfer`, `unfulfill`. The types, definitions,
errors, `Store` and `window_start` are re-exported, the same objects as in `allowances`.

The store passed must never suspend; a call that suspends raises `StoreSuspendedError`.

### `unit_of_work`

```python
with unit_of_work(store): ...
```

The store's `unit_of_work()` as a synchronous context manager. Every call inside the block runs in its transaction;
blocks nest with the store's savepoint semantics.

### `allowances.sync.driver`

```python
run(coroutine) -> T
synchronous(function, module="allowances.sync") -> Callable
```

`run` runs a coroutine to completion on the calling thread, without an event loop, and returns its result; an exception
raised by the coroutine propagates unchanged. A coroutine that suspends is closed and `StoreSuspendedError` is raised.
`synchronous(function, module)` returns a plain function with the signature and docstring (`functools.wraps`) of the
coroutine function `function`, whose call runs the coroutine with `run`. Its `__module__` is `module`: a wrapper bound
under the coroutine function's name in that module is found by `pickle`, so it can be passed to a process pool.

## Errors

| | |
| --- | --- |
| `AllowancesError` | Base class for everything below. |
| `InsufficientBalanceError` | `fulfill` cannot cover the request, a `transfer` source does not hold the amount, or `unfulfill` cannot take a transfer back from its target. Carries `.result`. |
| `DefinitionNotFoundError` | Unknown feature or currency. Also a `KeyError`. |
| `RecordNotFoundError` | No fulfilment record with that guid. Also a `LookupError`. |
| `WalletNotFoundError` | No live wallet with that id. Also a `LookupError`. |
| `UnsuitableWalletError` | The wallet does not accept the operation: `credit` on a windowed wallet or one not valid now, `adjust_wallet` without an allotment, `transfer` between different currencies, from a wallet to itself, or with a wallet not valid now. Also a `ValueError`. |
| `MembershipCycleError` | `add_member` would make a subject a member of itself, directly or through other groups. |
| `UnsupportedOperationError` | The backend does not implement this operation. Also a `NotImplementedError`. |
| `StoreSuspendedError` | A call through `allowances.sync` suspended: the store awaited something that yields to an event loop. Also a `RuntimeError`. `allowances_django.store.DjangoStore` raises it when called without a running event loop. |

## Windows

```python
window_start(reset_config: dict, at: datetime) -> datetime
```

When the window containing `at` began. See [Sliding windows](/guide/sliding-windows) for the config shapes.
