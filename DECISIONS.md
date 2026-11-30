# DECISIONS.md — allowances

Design rules of the library. Each entry states the rule, what it protects, and where relevant the alternatives that
do not fit.

## Storage model

### Ledger amounts are Decimal 20/6; modifier factors are Decimal 10/6

Every ledger amount (`Wallet.balance`, `Wallet.overdraft_limit`, `Wallet.allotment`, `Transaction.amount` and their
archive copies) is a `DecimalField(max_digits=20, decimal_places=6)`. `LicenseModifier.factor` is
`DecimalField(max_digits=10, decimal_places=6)`.

Six decimal places hold fine-grained consumables and conversion rates (per second, per byte); 20 digits leave 14
integer digits for balances. A factor is a multiplier near 1 and needs no wide integer part. Widening
`decimal_places` on a populated ledger needs a data migration, so the precision is set generously from the start.

### Definitions are names in configuration; state is rows

Currencies and features are defined by a `DefinitionProvider` (settings or the application's own provider).
`Wallet.currency` and `Transaction.feature` are plain `CharField`s holding a name, with no foreign key and no
database-level validation; the engine resolves names through the provider.

A currency table with a foreign key would put definitions into the database and tie wallet rows to it, which a
provider that reads definitions from elsewhere cannot serve.

### Subjects, objects and actors are references of two strings

A subject is stored as `subject_type` (`"app_label.modelname"`) and `subject_id` (the primary key as text); domain
objects (`object_type` / `object_id`), actors and membership pairs use the same shape. `allowances_django.subjects`
converts model instances to `SubjectRef` / `ObjectRef` and back; `resolve()` returns `None` for a deleted subject.

The core imports no framework, so it cannot hold a `ContentType` foreign key. Text ids also accept UUID and slug
primary keys. No table references `django_content_type`, so a schema-per-tenant deployment with `allowances_django`
in its tenant apps works with a shared `contenttypes` table: a foreign key from a tenant schema to the shared table
makes PostgreSQL refuse to `TRUNCATE` it. The cost: `select_related` cannot follow a subject, and the database does
not detect a dangling reference; `resolve()` returning `None` lets admin and reporting render an orphaned row.

### Wallet type selects draw priority, not spending mechanics

`Wallet.wallet_type` is `grant` or `consumable` and states which section of a feature definition the wallet serves.
`fulfillment_order` steps select wallets by type, subject and source. Both types are spent identically: the same
balance arithmetic and a `CONSUMPTION` entry per draw.

The type orders funding sources ("free grants before paid budget"); it never changes how a draw works. A boolean
entitlement is a rate-0 grant (see [A rate-0 grant is a right](#a-rate-0-grant-is-a-right-each-use-is-a-zero-amount-entry)),
not a non-decrementing wallet type.

### The ledger is append-only; a reversal is a storno entry

Transaction kinds are `grant` (funding: `credit`, plan adjustments), `consumption`, `storno` and `transfer`. No entry
is edited or deleted by the engine: `unfulfill` writes a `storno` entry with `storno_of` pointing at the original,
the negated amount and a copy of the original's metadata. A unique constraint on `storno_of` (where not null) allows
one storno per entry; a storno is never reversed.

The ledger is the audit trail and the source of windowed balances and `consumed()` figures; editing an entry would
change history that other figures were computed from. The unique constraint is the database-level guarantee that
no entry is refunded twice.

### Archive tables hold copies, not foreign keys to live rows

`WalletArchive` and `TransactionArchive` copy the live columns; `original_wallet_id` and `original_transaction_id`
are plain integers. `TransactionArchive` has foreign keys only to `WalletArchive` and to `FulfillmentRecord`, which
is never archived.

Archival deletes the live rows. A foreign key back to them would either dangle or, with `CASCADE`, delete archive
history together with the live row.

### Every write takes its timestamp from the operation's `at`

Engine functions take `at` (default now) and pass it to the store; wallets, transactions and records are written
with that timestamp. The Django models use `default=timezone.now`, not `auto_now_add`, and the adorm store writes
timestamps explicitly.

`at` has one meaning end to end: windowed balances, validity and scheduled switches are evaluated at it, and history
can be backfilled at real timestamps. The store does not validate the timestamp a caller passes.

## Fulfilment

### Fulfilment order walks steps over expanded subjects

`peek` and `fulfill` expand every caller-supplied subject under its own key into the subject followed by its
transitive groups, breadth-first. A list `fulfillment_order` is walked in declaration order: a step
`(type, key, source)` walks that key's expanded subjects, a step without a key walks all of them, and a step with a
source takes only wallets of that source. Within one subject, wallets expiring soonest come first, wallets without
`valid_until` last, ties in store order (`created_at`, `id`). A wallet appears once in the candidate list.

A callable `fulfillment_order` receives one `list[Wallet]` of every valid candidate of every expanded subject and
returns them in draw order; it may also filter.

Expansion under the caller's key keeps a configured order meaningful: the user's own wallets come before the
groups', and without memberships nothing changes. Expiry ordering spends expiring plan credits before permanent
purchased ones. A list works with every store and is testable without a database; a `QuerySet` works only with the
Django backend.

### Several modifiers combine as the smallest factor

Where several valid modifiers apply to a request, the effective factor is `min(factors)`; with none it is 1.

A modifier is a cost multiplier, so the smallest factor is the one most favourable to the subject. With `max`, a
discount would be lost whenever any other modifier applied.

### Overdraft needs the feature flag and a wallet limit

When the ordinary pass leaves part of a request uncovered and the feature has `overdraft: true`, a second pass runs
over the same candidates. In it only wallets with a non-null `overdraft_limit` take part, with capacity
`max(balance, 0) + overdraft_limit`. `first_overdraft_at` records when a balance first went negative.

The feature decides whether overdraft is allowed for that use, the wallet how far it may go: a wallet shared by
several features can carry a limit that a feature without overdraft never uses.

### Windowed wallets compute their balance from the ledger

A wallet without `reset_config` has its stored `balance` as its effective balance. A wallet with a non-empty
`reset_config` has `balance` as the per-window allotment, never changed by draws, and its effective balance is the
allotment plus the sum of its entries since the window start. The shapes are daily `{"time"}`, weekly
`{"day_of_week", "time"}`, monthly `{"day_of_month", "time"}` (clamped to the month's last day) and rolling
`{"window_seconds"}`; a dict with none of these keys is a 24-hour rolling window. All arithmetic is in UTC.

A window starts over without a scheduled job: nothing has to run at a reset, and a missed job cannot leave a stale
balance.

### A rate-0 grant is a right; each use is a zero-amount entry

A wallet whose effective rate (rate × modifier factor) is 0 and whose effective balance is positive covers the whole
remaining quantity at cost 0; a balance of 0 or less means the right is not held. Rate-0 wallets never take part in
the overdraft pass. `fulfill` writes a `CONSUMPTION` entry of amount 0 and does not save or archive the wallet;
`unfulfill` writes stornos of amount 0. A permanent right is a grant wallet at rate 0 with balance 1 and no
`valid_until`; `close_wallet` revokes it.

A right needs no wallet type or table of its own: validity, fulfilment order, membership expansion, attach,
unfulfill and the sweep apply unchanged, and the zero entry records the use, its actor and its object on the ledger.
A modifier factor of 0 makes a paid wallet cover a request for free by the same rule.

### The `general` currency flag has no engine behaviour

`CurrencyDefinition.general` is parsed and exposed. The engine draws only from currencies a feature section lists;
it adds no general-purpose currency implicitly.

An implicit fallback would need a conversion rate the feature never declared.

### The actor defaults to the only subject passed

Every ledger entry carries `actor` (a `SubjectRef` or `None`). `fulfill(actor=None)` records the single value of
`subjects` when it holds exactly one, taken before membership expansion, otherwise `None`. `credit`, `transfer` and
`unfulfill` record the actor as given; a storno carries the actor who reversed it.

Once a group's wallet can pay for a member's use, the wallet's subject no longer says who acted. With one subject the
actor is unambiguous; with several only the caller knows it. Taking it before expansion keeps a group from appearing
as the actor of a member's use.

### Transfer is its own kind; its reversal needs the target to hold the amount

`transfer(from, to, amount)` writes two `TRANSFER` entries, debit and credit, under one fulfilment record. Both
wallets hold the same currency and differ; the amount is positive; the wallet types may differ. The source must hold
the amount (`max(effective_balance, 0)`); overdraft is never used. `unfulfill` reverses both legs and writes nothing
when the target would end below zero (it is archived, or its balance plus the record's net change is negative:
`InsufficientBalanceError`) or when the source is archived (`WalletNotFoundError`). `consumed()` and
`find_unattached_fulfillment_records` count only consumption and its reversals.

A transfer is not consumption, so it stays out of billing figures and the abandoned-fulfilment sweep, and one record
makes it reversible as a unit. Writing it as a consumption plus a `credit` would count it as consumption and split it
over two records. Refusing a reversal the target cannot cover keeps the source from being refunded an amount already
spent; returning an unspent part is a new transfer the other way.

### Unknown guids raise `RecordNotFoundError`

`attach` and `unfulfill` raise `RecordNotFoundError` (a `LookupError`) for a guid with no fulfilment record. A second
`unfulfill` of the same record writes nothing.

Idempotence covers repeating a reversal; an unknown guid is a caller error and is reported.

## Archival

### Archival has two triggers, and its format belongs to the store

`fulfill` archives a wallet right after drawing from it when its stored balance is 0 or less and it has no
`reset_config`, no `overdraft_limit` and no `allotment`. `archive_expired_wallets(at)` archives wallets whose
`valid_until` is at or before `at`; the application runs it periodically. The store port has `archive_wallet(wallet)`
only: what an archive is, and how it is read, is the backend's concern, and a backend without one raises
`UnsupportedOperationError`.

`fulfill` sees only the wallets it draws from; scanning for expired wallets on every request would cost every
request. A windowed wallet refills each window, a wallet with an overdraft limit can still be drawn, and a wallet
with an allotment must stay live for plan adjustments and for `unfulfill` to free capacity in it. Archive value
types in the core would impose one relational shape on every backend.

## Plans and funding

### Wallets have a source; `plan_switch` touches only plan wallets

`Wallet.source` is a free string, default `"plan"`. `plan_switch` opens wallets with that source and closes or
adjusts only those; `open_wallet(..., source=...)` opens wallets that no plan switch changes. `credit()` adds to an
existing non-windowed wallet as a `GRANT` entry, optionally attached to the paying object and filed under a guid
that `unfulfill` reverses. `plan_switch` applies every spec to every distinct subject: N subjects and M specs give
N × M wallets.

Purchased credits survive plan changes. A free string lets an application name its own origins (`"purchase"`,
`"budget"`, `"promo"`); only `"plan"` has meaning to the engine. A wallet has exactly one subject, so a plan for
several subjects is a copy per subject.

### Switch policies: `REPLACE`, `ADJUST`, `TOP_UP`

`WalletSpec.on_switch` defaults to `REPLACE`: the old plan wallet is closed and a new one opened. `ADJUST` and
`TOP_UP` keep the subject's plan wallet of the same type and currency (and the same windowed or non-windowed shape)
and move its balance by the difference against its stored `allotment`; `TOP_UP` ignores a negative difference. Both
store the new amount as the allotment. A windowed wallet gets the new per-window allotment and keeps its window's
history. A wallet without an allotment, or of the other shape, is replaced. `adjust_wallet()` applies the `ADJUST`
arithmetic outside a switch.

A capacity wallet (storage, seats) holds limit minus usage: replacing it would hand out the full new limit while
usage persists, and a later `unfulfill` would credit the closed wallet. Commercial terms such as "an upgrade adds the
difference" need the old wallet too. Storing the allotment keeps the port free of kind-filtered ledger aggregates.
An upgrade after a downgrade adds the difference against the downgraded amount; whether that is charged is the
application's concern.

### Scheduled switches are recorded on the wallets and applied lazily

A switch with a future `effective_date` writes `Wallet.scheduled` on each wallet it affects: `close` (with the
previous `valid_until`), `open`, or `adjust` (target allotment, policy and spec fields). Closing and opening take
effect through validity dates. An adjustment is seen by readers from its date on and written by the first locked
operation on the wallet, as a `GRANT` entry dated on the effective date. `cancel_scheduled_switch` reverts records
not yet effective; `plan_switch` cancels a subject's pending switch first, so a subject has at most one.

Nothing has to run on the effective date. A stored balance has no future-dated form, so an adjustment needs a record;
keeping it on the wallet keeps the port small and the record next to the state it changes.

### Postpaid budgets are a recipe, not a feature

Overage billing is assembled from existing parts: a `"budget"`-source wallet with an `ADJUST` allotment as the limit,
source-filtered `fulfillment_order` steps, `adjust_wallet()` for limit changes, and `consumed(wallet, since, until)`
as the billed figure (`docs/guide/credits-and-budgets.md`).

Invoicing and payment providers are the application's responsibility; the library supplies the consumption figure.

## Concurrency

### One global lock order

`Store.lock_wallets(ids)` locks the given live wallets in ascending id order and returns them in that order. An
operation finds its wallets without locks, locks all of them in one call before reading the balances it relies on,
and locks no wallet afterwards; it re-reads state under the lock. A fulfilment record is locked before its wallets
(`unfulfill`, and `fulfill`, `credit`, `transfer` with an existing guid). Wallet ids of one store are mutually
comparable.

A single total order over all locks rules out lock cycles between operations that use the same wallets in different
orders; ascending primary key is an order every store has. Locking the record serialises concurrent reversals of one
record, which otherwise both read the same unreversed set; the unique `storno_of` constraint remains the backstop.

### Membership is acyclic and its changes are serialised

A group is an ordinary subject; groups may nest. `add_member` takes `lock_memberships`, rejects `member == group` or a
group that is already transitively a member of the member with `MembershipCycleError`, and leaves an existing
membership as it is. `groups_of` is breadth-first, deduplicated and terminates on cyclic data. The Django stores
implement `lock_memberships` as `SELECT ... FOR UPDATE` on the `AllowancesLock` row `"membership"`, inserted in the
caller's transaction when missing; on SQLite the `IMMEDIATE` write lock serialises writers.

Two concurrent additions can each pass the cycle check and together form a cycle; the lock prevents that. A row lock
works on every database with `FOR UPDATE` and serialises only membership writers; an advisory lock exists only on
PostgreSQL. Creating the row on demand keeps the lock working after the table is emptied; a race in that case ends
in an `OperationalError` that a retry resolves, never in an unlocked change. Tolerating cycles on read keeps corrupted
data from hanging a request.

### SQLite is a supported engine

The Django stores apply `select_for_update()` when the database supports it and leave the query unlocked otherwise;
they do not name an engine. On SQLite the write lock serialises units of work, provided `atomic()` takes it at
`BEGIN`: the system check `allowances.W001` warns about an SQLite database whose `transaction_mode` is not
`IMMEDIATE` or `EXCLUSIVE`. Without it a conflicting write fails with `database is locked`; no stale balance is
committed.

The guarantee is that no concurrent unit of work reads a balance this one is about to change; one database-wide
write lock meets it more strictly than row locks. Partial unique constraints work on SQLite. SQLite stores decimals
as floats: amounts are exact to about fifteen significant digits (up to `999999999.999999`), beyond which low digits
are lost; PostgreSQL is the engine for larger amounts and for concurrent writers across processes.

### Validity is the half-open interval `[valid_from, valid_until)`

A wallet or modifier is valid at `at` when `valid_from` is null or `<= at` and `valid_until` is null or `> at`.
`archive_expired_wallets` archives wallets with `valid_until <= at`.

A half-open interval tiles time: a wallet closed at an instant and its successor opened at that instant cover every
instant exactly once. Inclusive bounds make both valid at the switch instant; shifting one bound by a fixed step
leaves an instant at which neither is.

## Django permissions

### Django permissions are `perm:` features over `effective_allowances`

Permission `"app_label.codename"` is held as a grant wallet in currency `"perm:app_label.codename"`, which is also
the feature name (`permission_feature`). `PermissionProvider(base)` serves every `perm:` name its base does not
define: a currency, and a feature whose grant section accepts it at rate 0 with order `[("grant", None, None)]`.
`grant_permission` opens a balance-1 grant wallet with source `"permission"`; `revoke_permission` closes the
subject's live wallets of that currency. The core `effective_allowances(store, subject)` returns every valid wallet
of the subject and its groups with holder, depth and effective balance; `effective_permissions()` filters it to
grant wallets in a `perm:` currency with a positive balance. `AllowancesBackend` builds the user's permission set
from that filter, gives an active superuser every `Permission`, and caches the set on the user object; it does not
subclass `BaseBackend`, so importing the shortcuts does not require `django.contrib.auth`.

The prefix is its own reverse mapping, so listing permissions is one wallet read with no index built at startup; a
`perm:` name defined in settings still wins. A grant-only check has no side effects, which `has_perm` needs because
templates and admin call it on every render. One general read serves budgets, credits and permissions for any
subject, and the permission view cannot disagree with what the engine sees.

## Packaging and runtime

### Package name: `allowances`

The distribution and core package are `allowances`. "Allowance" is a permitted quantity, which covers both a boolean
grant and a consumable budget. `licensing` and `billing` are taken on PyPI, and the library has no invoices or
payments; the singular `allowance` is taken by an active package.

### One distribution with optional extras

The `allowances` distribution ships three packages: `allowances` (no dependencies), `allowances_django` (extra
`[django]`) and `allowances_adorm` (extra `[adorm]`). Importing a backend package without its framework raises
`ImportError`.

`pip install allowances` installs nothing else and `import allowances` imports no framework, without a second
release process or a compatibility matrix between packages that are always released together. The module boundary
is where a distribution boundary would go.

### Supported Django versions: 5.2 to 6.x

`Django>=5.2,<7` and `requires-python = ">=3.11"`. CI runs the suite on Django 5.2 (Python 3.11), 6.0 (3.12) and 6.1
(3.13) against PostgreSQL, and on SQLite for 5.2 and 6.1.

The floor is the current LTS; the ceiling covers only versions in the CI matrix. Django 6 requires Python 3.12, so
each Django is paired with the oldest Python that runs it.

### The core is async-first; the synchronous API drives the coroutines

Every engine function and store method is a coroutine with a plain name, and the engine awaits nothing but store
methods. `allowances.sync` exposes the same names as wrappers that run the coroutine to completion on the calling
thread without an event loop (`send(None)` once, the result from `StopIteration`); a coroutine that suspends is
closed and `StoreSuspendedError` is raised. A store whose methods never suspend (`MemoryStore`,
`allowances_django.sync.store.DjangoStore`) serves both APIs.

One engine source serves both APIs with no generated module that can drift; a separate synchronous engine, one
generated by unasync, or a synchronous core wrapped in `sync_to_async` keeps two code paths or adds a thread hop to
every call. Synchronous callers get no extra thread, and a suspending store is detected at its first suspension
instead of deadlocking.

### The asynchronous Django store runs a unit of work on a thread of its own

`allowances_django.store.DjangoStore` runs the queries of the synchronous store (`DjangoQueries`). Outside a unit of
work a call goes through `sync_to_async` like Django's asynchronous ORM. The outermost `store.unit_of_work()` starts a
single-thread executor held in a context variable; `atomic()` is entered and exited on it, every store call inside
the block runs there, and the thread's connections are closed when the block ends.

A transaction needs one connection and a connection belongs to one thread. Django's shared thread-sensitive executor
would serialise every unit of work in the process and share an atomic block with unrelated code. The cost is a
connection per unit of work (cheap with a pool) and parallelism bounded by threads; asynchronous I/O is the adorm
store's job.

### The adorm store runs over the Django tables with committed generated models

`allowances_adorm.store.AdormStore` implements the port with adorm querysets over models generated from
`allowances_django.models` into `allowances_adorm/models/`, committed and checked in CI with `adorm generate --check`.
Tables and migrations are `allowances_django`'s. The store runs on a given or the current adorm session, so it joins
the caller's `adorm.atomic()` block, on adorm's Django driver and on its asyncpg driver.

One schema is owned by Django migrations, and the generated models cannot drift from it unnoticed. The native driver
runs no Django model code, so the store writes timestamps itself.

### Every engine test runs against every store

The engine tests use one `store` fixture parametrised over `memory`, `django`, `django-sync`, `adorm-django` and
`adorm-asyncpg` (PostgreSQL only). Backend-specific behaviour (reference conversion, shortcuts, constraints, archive
tables, permissions) is tested in `tests/django/`.

A behavioural difference between stores fails a test, and a new backend is verified by adding one parameter.
