# Writing a backend

A store implements twenty-two methods, plus [optional ones](#optional-methods). The [Django](/backends/django),
[adorm](/backends/adorm) and [in-memory](/backends/memory) backends are complete implementations;
`allowances/backends/memory.py` is the shortest.

## Methods

```python
from contextlib import AbstractAsyncContextManager

from allowances.types import Wallet, Transaction, FulfillmentRecord, SubjectRef, ObjectRef

class MyStore:
    def unit_of_work(self) -> AbstractAsyncContextManager[None]: ...

    # wallets
    async def lock_wallets(self, wallet_ids) -> list[Wallet]: ...
    async def find_wallets(self, *, subjects, wallet_types, currencies, at, lock=False) -> list[Wallet]: ...
    async def get_wallet(self, wallet_id, *, lock=False) -> Wallet | None: ...
    async def save_wallet(self, wallet) -> None: ...
    async def create_wallet(self, *, subject, wallet_type, currency, balance, **kwargs) -> Wallet: ...
    async def find_scheduled_wallets(self, *, subject, lock=False) -> list[Wallet]: ...
    async def find_expired_wallets(self, *, at, lock=False) -> list[Wallet]: ...
    async def archive_wallet(self, wallet) -> None: ...

    # ledger
    async def sum_transactions(self, *, wallet_id, since, until) -> Decimal: ...
    async def transactions_for_wallet(self, *, wallet_id, since, until) -> list[Transaction]: ...
    async def create_transaction(self, *, wallet_id, kind, amount, actor=None, metadata=None,
                                 **kwargs) -> Transaction: ...
    async def transactions_for_record(self, *, record_guid, lock=False) -> list[Transaction]: ...
    async def attach_object(self, *, transaction_ids, obj) -> None: ...

    # records
    async def get_or_create_record(self, guid=None) -> FulfillmentRecord: ...
    async def get_record(self, guid, *, lock=False) -> FulfillmentRecord | None: ...
    async def records_with_unattached_transactions(self, *, older_than=None) -> list[FulfillmentRecord]: ...

    # memberships
    async def add_membership(self, *, member, group) -> None: ...
    async def remove_membership(self, *, member, group) -> bool: ...
    async def memberships_of(self, *, members) -> list[tuple[SubjectRef, SubjectRef]]: ...
    async def lock_memberships(self) -> None: ...

    # modifiers
    async def find_modifier_factors(self, *, feature, subjects, at) -> list[Decimal]: ...
```

A store inherits no base class. `allowances.store.Store` is a `Protocol`: a class that implements the methods is a
store. It is `runtime_checkable`, so `isinstance(obj, Store)` works.

Methods take and return the frozen dataclasses of `allowances.types`, never storage rows.

Every `Transaction` a read method returns carries `reversed_by_id`, the id of the storno whose `storno_of_id` is the
entry, read in the same query (a correlated subquery on the unique `storno_of` column). A store that leaves it `None`
works with every engine function, but its callers see no entry as reversed.

## Optional methods

```python
    async def transactions_for_object(self, *, obj) -> list[Transaction]: ...
```

Every live transaction whose `obj` equals `obj`, ordered by `(created_at, id)`; answer it with an indexed query on the
object columns. It is not a member of the `Store` protocol, so a store without it still passes `isinstance(obj, Store)`
and serves every engine function except [`transactions_for_object`](/api/core#transactions-for-object), which raises
`UnsupportedOperationError`. The engine adds the stornos of the returned entries itself, through
`transactions_for_record`.

```python
    async def all_transactions_for_record(self, *, record_guid) -> tuple[list[Transaction], list[Transaction]]: ...
    async def restore_wallet(self, *, wallet_id) -> Wallet | None: ...
```

`all_transactions_for_record` returns the live and the archived transactions of the record `record_guid`, stornos
included, each list ordered by `(created_at, id)`, read in one statement (a `UNION ALL` of the live and the archive
table): a transaction moved between the storages by a concurrent archival or restore is then in exactly one list, never
in none. Archived transactions carry the `id`, `wallet_id` and `storno_of_id` they had in live storage; `reversed_by_id`
comes from the record's stornos (a storno belongs to the record and the wallet of the entry it reverses). A live
transaction whose wallet does not exist is left out. [`is_reversed`](/api/core#is-reversed) needs it and raises
`UnsupportedOperationError` without it; [`unfulfill`](/api/core#unfulfill) without it reverses only live entries.

`restore_wallet` moves the archived wallet `wallet_id` and its transactions back to live storage under the ids they had
there (the storno links included), deletes the archived rows and returns the live wallet with `scheduled` empty;
`None` when no archived wallet has that id. It locks the archive row first, so a concurrent call for the wallet waits
until the first one's unit of work ends and then returns `None`; when the first call archived the wallet again, the
wallet has a new archive row, which the next call restores. `unfulfill` calls it inside its unit of work, in its
ascending pass over the wallet ids, and archives the wallet again when its validity has ended. Without it, `unfulfill`
raises `UnsupportedOperationError` when an entry to reverse is on an archived wallet.

```python
    async def find_drained_wallets(self, *, idle_since) -> list[Wallet]: ...
```

Live wallets with `balance <= 0`, a `source` other than `"plan"` and without `reset_config`, `overdraft_limit`,
`allotment` and `scheduled` (`None` or empty) that hold at least one transaction, the newest of which is dated at or
before `idle_since`; ordered by `(created_at, id)`. [`archive_expired_wallets`](/api/core#archive-expired-wallets)
archives them (it calls it before and after locking them); without it, it archives only expired wallets.

```python
    async def transactions_for_subject(self, *, subject, kinds, since, until) -> list[Transaction]: ...
```

The transactions of every live wallet `subject` holds, valid or not, booked in `[since, until]`, of one of `kinds` (a
list of `TransactionKind`; `None`: every kind), ordered by `(created_at, id)`, in one query (a join or subquery on the
wallet's subject columns). [`transactions_for_subject`](/api/core#transactions-for-subject) uses it; without it, the
engine reads the wallets' ids with `subject_wallet_ids` and each wallet with `transactions_for_wallet`, one query per
wallet.

```python
    async def subject_wallet_ids(self, *, subject, actors: bool) -> list[object]: ...
    async def reassign_subject(self, *, old, new, actors: bool) -> None: ...
```

[`reassign_subject`](/api/core#reassign-subject) needs both,
[`transactions_for_subject`](/api/core#transactions-for-subject) needs `subject_wallet_ids` when the store has no
`transactions_for_subject`; without them they raise `UnsupportedOperationError`. `subject_wallet_ids` returns the ids of
every live wallet of `subject`, valid or not, and with `actors` also of every live wallet holding a transaction whose
actor is `subject`; ascending, each once. `reassign_subject` replaces `old` with `new` as the subject of every live and
archived wallet and every modifier, and as member and as group of every membership; a membership that would then exist
twice is deleted and the one `new` already had is kept. With `actors`, it replaces `old` with `new` as the actor of
every live and archived transaction. The engine calls it inside a unit of work, after `lock_subject` for both subjects,
`lock_memberships_of` for both subjects, their transitive groups and the direct members of `old` (without these methods
`lock_memberships`), its own cycle check and the locks of the wallets `subject_wallet_ids` and `archived_wallet_ids`
returned, with `old != new`. With `consolidate=True` the engine also locks the live wallets of `new` and, before the
call, settles and archives the consolidated wallets of `old` through the port's own methods.

```python
    async def archived_wallet_ids(self, *, subject, actors: bool) -> list[object]: ...
    async def lock_archived_wallet(self, *, wallet_id) -> Wallet | None: ...
```

`archived_wallet_ids` returns the ids, as they were in live storage, of every archived wallet of `subject`, and with
`actors` also of every archived wallet holding a transaction whose actor is `subject`; ascending, each once.
`lock_archived_wallet` locks the archive row of the wallet `wallet_id` until the unit of work ends, as `restore_wallet`
does, and returns the archived wallet; `None` when no archived wallet has that id. `reassign_subject` locks the
archived wallets of `old` with them, in its ascending pass, so a concurrent `restore_wallet` waits for the merge and
restores the wallet under `new`; without them it locks only live wallets.

```python
    async def lock_subject(self, *, subject) -> None: ...
    async def lock_memberships_of(self, *, subject) -> None: ...
```

Each serialises its own kind of operation on `subject` until the unit of work ends: a second unit of work that takes
the same lock of the same subject waits, one that takes the other lock or locks another subject does not. A unit of
work that already holds the lock takes it again without waiting, also in a nested unit of work. A nested unit of work
that is rolled back should release the locks first taken in it and keep those its enclosing block holds, as PostgreSQL
does at a rollback to a savepoint; a store that keeps them still serves every function, and a repeated locking pass of
a membership change can then end with a deadlock error.

[`acquire_wallet`](/api/core#acquire-wallet) calls `lock_subject` before it looks the subject's wallet up and
`reassign_subject` for both subjects; `add_member`, `remove_member` and `reassign_subject` call `lock_memberships_of`
for the subjects whose memberships they read or change ([Membership locks](/api/core#membership-locks)), after
`lock_subject`; [`lock_subjects`](/api/core#lock-subjects) calls both. Each call locks in ascending `str(subject)`,
before any wallet. On a relational store each is a row lock on a row per subject and kind (the bundled stores lock
`AllowancesLock` rows) or an advisory lock. Without `lock_subject` these functions take `lock_memberships()` instead,
which serialises every one of them in the store; without `lock_memberships_of` the membership changes do. The engine
calls `lock_memberships_of` only on a store that also has `lock_subject`.

```python
    async def memberships_in(self, *, groups) -> list[tuple[SubjectRef, SubjectRef]]: ...
```

The direct `(member, group)` pairs whose group is any of `groups`, oldest first: `memberships_of` read from the group
side. `add_member` uses it to walk down from the member, which for a member without members of its own reads one level
and locks only the memberships of the member and the group; `reassign_subject` locks the memberships of the direct
members of `old` with it. Without it `add_member` walks up from the group only and locks its transitive groups.

## Execution

Every method except `unit_of_work` is a coroutine function (`async def`). `unit_of_work()` returns an asynchronous
context manager, for example a method decorated with `contextlib.asynccontextmanager`. The engine awaits nothing but
store methods: it starts no tasks and takes no locks of its own, so all concurrency control is the store's.

A store over a synchronous client (a DB-API driver, the Django ORM, `redis`) whose methods call that client directly
and await nothing that suspends serves both APIs: the asynchronous one, and [`allowances.sync`](/guide/synchronous),
which runs the engine's coroutines without an event loop. Such methods block the event loop while they run.

A store over an asynchronous client (asyncpg, `redis.asyncio`, adorm) suspends and serves only the asynchronous API;
`allowances.sync` raises `StoreSuspendedError` for it.

```python
from contextlib import asynccontextmanager


class MyStore:
    @asynccontextmanager
    async def unit_of_work(self):
        with self.connection.transaction():   # a synchronous client: never suspends
            yield

    async def get_wallet(self, wallet_id, *, lock=False):
        row = self.connection.fetch_one(...)
        return None if row is None else to_wallet(row)
```

## Requirements

**Ordering.** `find_wallets` returns oldest-first by `(created_at, id)`. The engine uses that order as the
tie-breaker within a fulfilment step; with an unstable order the same request charges different wallets on different
runs. A storage without a natural ordering keeps an insertion sequence. The in-memory backend does this, so that two
wallets created in the same microsecond sort deterministically.

**Atomicity.** `unit_of_work()` commits everything or nothing, and nests. The engine opens one; a caller may already
have opened another around it. A nested block belongs to the outer transaction, and when it raises, its own writes are
discarded and the outer block's are kept (a savepoint); an independent inner transaction is not correct. With this, an
operation that raises leaves no writes even when the caller catches the error inside its own block.

**Locking.** `lock_wallets` and a locked read (`lock=True` on `get_wallet`, `get_record`,
`transactions_for_record`) must prevent a concurrent operation from changing the same rows until the block ends.
Without it, two concurrent calls each read a balance of 10, each spend 10, and the wallet ends at −10 with no overdraft
configured. Single-threaded tests do not detect this.

**Lock order.** `lock_wallets(wallet_ids)` locks the given live wallets in ascending id order and returns their current
state in that order; a duplicated id comes back once, archived and unknown ids are left out. The engine locks the
wallets of an operation in ascending id, so a backend that takes the locks in that order cannot deadlock two operations
against each other: most operations pass every wallet they use in one call; `unfulfill` and `reassign_subject` lock one
wallet per call, and lock an archived wallet in its place in that order through its archive row (`restore_wallet`,
`lock_archived_wallet`). Wallet ids of one store must be mutually comparable. On a relational store this is `SELECT ...
WHERE id IN (...) ORDER BY id FOR UPDATE`. `attach_object` and `reassign_subject` lock the transactions they change in
ascending id before changing them (`ORDER BY id FOR NO KEY UPDATE`): an `UPDATE` alone locks its rows in scan order, and
two of them over the same rows in different orders deadlock. Across lock kinds the engine keeps one order: subjects
(`lock_subject`; the subjects of one call in ascending `str(subject)`), the memberships of subjects
(`lock_memberships_of`; ascending within one pass), the membership lock, a fulfilment record, wallets, ledger entries
([Lock order](/api/core#lock-order)). The store takes each lock when the engine asks for it and adds no lock of its own
that another operation could hold in the opposite order.

## Further requirements

**Wallets carry `source`, `allotment` and `scheduled`.** `create_wallet` receives all three, and `save_wallet`
persists `allotment` and `scheduled` along with `balance`, `first_overdraft_at`, `valid_from`, `valid_until`,
`overdraft_limit` and `reset_config`. `scheduled` is a JSON-safe dict the engine writes and reads; store it as is.
`find_scheduled_wallets` returns a subject's wallets whose `scheduled` is set, whatever their validity. `find_wallets`
takes `currencies=None` to mean every currency.

**The store filters by validity.** `find_wallets` returns only wallets valid at `at`: `valid_from` null or not after
`at`, `valid_until` null or after `at`. The engine does not re-check. `find_expired_wallets` returns wallets whose
`valid_until` is at or before `at`, so from its `valid_from` on a wallet is either valid or expired, never both.
`find_modifier_factors` uses the same interval: `valid_from` null or not after `at`, `valid_until` null or after `at`.

**`storno_of` must be unique.** A transaction may be reversed at most once. The constraint belongs in storage, not
in application code: a check in application code lets two concurrent reversals of one transaction both succeed and
refund twice. PostgreSQL and SQLite enforce it with a partial unique index; the in-memory backend scans and raises.

**`sum_transactions` runs on every fulfilment** against a [windowed wallet](/guide/sliding-windows). Index by
`(wallet_id, created_at)` or the equivalent.

**`archive_wallet` deletes the live rows.** It copies the wallet and its transactions to the store's archive, then
removes them. The archive format is up to the store; the core names no archive type. It keeps the ids of the wallet
and its transactions, which `all_transactions_for_record` and `restore_wallet` return. When reversing entries
reference the entries they reverse, the reversing rows are deleted first.

**`create_transaction` takes an explicit `at`.** Store it as `created_at` instead of the current time; sliding
windows and backfills depend on it. It also takes `actor`, a `SubjectRef` or `None`; store it and return it on every
`Transaction` read back, archived copies included.

**`create_transaction` takes `metadata`,** the application's `dict` or `None`. Store it unchanged, without reading it,
and return it on every `Transaction` read back, archived copies included; a store that keeps Python objects keeps a
copy, so a later change to the caller's `dict` does not reach the ledger.

**`records_with_unattached_transactions` looks at consumption only.** A record matches when it holds a
`CONSUMPTION` transaction with no object attached. Credits and transfers never make a record match.

**Memberships are direct pairs.** `add_membership` stores `(member, group)` at most once; `remove_membership` returns
whether the pair existed; `memberships_of(members=...)` returns the direct pairs whose member is any of `members`,
oldest first. The engine computes transitive groups and rejects cycles itself. `lock_memberships()` takes one store-wide
lock for the rest of the current unit of work on every database the backend supports: a row or table lock, or nothing
when `unit_of_work` already serialises every writer. The engine takes it in place of `lock_subject` and
`lock_memberships_of` in a store without them; in a store with both, no engine function takes it.

## Unsupported operations

```python
from allowances.errors import UnsupportedOperationError

async def records_with_unattached_transactions(self, *, older_than=None):
    raise UnsupportedOperationError("This store keeps no secondary index over transactions")
```

A method the store cannot implement raises `UnsupportedOperationError`; a no-op cannot be told apart from a working
implementation. Document which operations a partial backend supports.

## Testing a backend

The library's engine tests are written against the port, not against Django, and are coroutines (pytest-asyncio).
The `store` fixture in `tests/conftest.py` runs each of them once per store kind: `memory`, `django`, `django-sync`,
`adorm-django` and `adorm-asyncpg`. A kind added to `ALL_STORES` and to `new_store()` runs the whole suite against
another backend:

```python
def new_store(kind, worker=0):
    if kind == "mine":
        return MyStore()
    ...
```

The tests call the engine through `tests/api.py`, which awaits the asynchronous API. A store that never suspends can
also be tested through `allowances.sync` by wrapping it in `tests.api.ThreadedSyncStore`, as the `django-sync` kind
does.

A backend that passes them behaves like the shipped ones.
