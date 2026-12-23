# Upgrading

## Upgrading to 0.6

### `lock_memberships` no longer excludes membership changes

`add_member`, `remove_member` and `reassign_subject` do not take `Store.lock_memberships()` on a store with
`lock_subject` and `lock_memberships_of`, which every bundled store has. Code that writes memberships itself
(`store.add_membership`, `store.remove_membership`) under `lock_memberships()` no longer excludes the engine's
membership changes and can let them form a cycle together with its writes. Lock the member and the group of each
membership it writes with [`lock_subjects`](/api/core#lock-subjects) (or the store's `lock_memberships_of`) in the same
unit of work, before the writes and before any wallet lock.

### Membership changes lock the memberships of subjects, not the membership lock

`add_member`, `remove_member` and `reassign_subject` lock the memberships of the subjects they read or change with the
store's `lock_memberships_of` instead of taking `Store.lock_memberships()`, so a long unit of work that changes
memberships of one tenant no longer blocks membership changes of the others
([Membership locks](/api/core#membership-locks)). Nothing to migrate: the bundled stores create a subject's
`AllowancesLock` rows on their first use.

A unit of work that makes several calls which lock subjects locks them call by call. Two such units of work over
common subjects in different orders (two imports adding the same members) can end with a deadlock error. Call
[`lock_subjects`](/api/core#lock-subjects) first in such a unit of work, with the subjects of all its calls; without it,
retry on a deadlock error. A unit of work that calls `acquire_wallet` before its membership changes, as recommended for
0.5.3, needs no change.

Custom backends: a store with `lock_subject` and the new optional `lock_memberships_of(*, subject)` gets the new
locking; one without them keeps the membership lock. The new optional `memberships_in(*, groups)` lets `add_member` lock
only the member and the group when the member has no members of its own. See
[Writing a backend](/backends/writing-a-backend).

### Switch every process at once

A 0.5 process locks membership changes with the membership lock (the `AllowancesLock` row `"membership"`), a 0.6
process with the per-subject rows `"memberships:..."`; the two do not exclude each other. While processes of both
versions change memberships of one database, two concurrent additions, one from each version, can together store a
membership cycle. Switch every process that writes memberships (web, workers, scheduled jobs) to 0.6 at once, or stop
membership changes until no 0.5 process runs. `acquire_wallet` of both versions locks the same `"subject:..."` row and
needs no such care.

## Upgrading to 0.5

### Django: run the migration

```sh
python manage.py migrate allowances
```

`0005_transaction_metadata` adds the nullable JSON column `metadata` to `Transaction` and `TransactionArchive` (`NULL`
on existing rows).

### 0.5.3: drained wallets stay live for a refund window

A wallet drained to zero is no longer archived by the draw: `archive_expired_wallets` archives it once its last ledger
entry is `refund_window` old (default 30 days; Django: `settings.ALLOWANCES_REFUND_WINDOW`). Until then
`effective_allowances` lists it with balance `0`, `acquire_wallet` returns it, and `credit` and `transfer` accept it.
`unfulfill` restores an archived wallet to write a storno, instead of skipping the entry or raising for a transfer.
`overdraft_limit=Decimal("0")` set only to keep a wallet from being archived when drained is no longer needed.

0.5.2 archived a drained plan wallet with `valid_until` empty. When a plan switch has opened a newer plan wallet of the
same type and currency since, `unfulfill` of an entry on the archived one closes it at the newer wallet's opening time
and archives it again, so the refund stays expired and the subject keeps one valid plan wallet. See
[Reversing entries of archived wallets](/guide/reversals#reversing-entries-of-archived-wallets).

Custom backends: `has_unreversed_archived_entries` is replaced by the optional `all_transactions_for_record`,
`restore_wallet` and `find_drained_wallets`; `reassign_subject` also uses the optional `archived_wallet_ids` and
`lock_archived_wallet`. See [Writing a backend](/backends/writing-a-backend).

### Custom backends: `create_transaction` takes `metadata`

The engine passes `metadata` (a `dict` or `None`) to every `create_transaction` call; a store without the parameter
raises `TypeError` on the first ledger entry. Add `metadata: dict | None = None`, persist it unchanged and return it on
every `Transaction` read back, archived copies included. See
[Writing a backend](/backends/writing-a-backend#further-requirements).

## Upgrading to 0.4

### The API is asynchronous

Every engine function and every Django shortcut is a coroutine function with the same name and signature. Code on an
event loop awaits the calls:

```python
from allowances_django.shortcuts import fulfill

result = await fulfill("send_email", 1, {"user": user})
```

Synchronous code keeps its calls unchanged and changes only the imports:

| 0.3 | 0.4, synchronous code |
| --- | --- |
| `from allowances import fulfill, SubjectRef` | `from allowances.sync import fulfill, SubjectRef` |
| `from allowances.engine import fulfill` | `from allowances.sync import fulfill` |
| `from allowances_django.shortcuts import fulfill` | `from allowances_django.sync.shortcuts import fulfill` |
| `from allowances_django.permissions import grant_permission` | `from allowances_django.sync.permissions import grant_permission` |
| `with store.unit_of_work():` | `with allowances.sync.unit_of_work(store):` |
| `DjangoStore()` passed to the synchronous API | `allowances_django.sync.store.DjangoStore()` |

`allowances.sync` re-exports the types, errors and definitions, so one import line serves. A `transaction.atomic()`
block around synchronous shortcuts works as before. See [Synchronous API](/guide/synchronous).

`allowances_django.store.DjangoStore` is now the store of the asynchronous API: it runs its queries on threads and
raises `StoreSuspendedError` when called without an event loop. Synchronous code that constructed it, for example for
`store=` or `using=`, uses `allowances_django.sync.store.DjangoStore` with the same arguments. Code that called its
methods directly awaits them. `AllowancesBackend` subclasses that override `get_store()` for the synchronous checks
override `get_sync_store()` as well.

The settings `ALLOWANCES_STORE` and `ALLOWANCES_SYNC_STORE` choose the default stores; their defaults are the two
Django stores. See [Choosing the stores](/backends/django#choosing-the-stores).

### Django: run the migration

```sh
python manage.py migrate allowances
```

`0003_actor_transfer_membership` adds `actor_type` and `actor_id` to `Transaction` and `TransactionArchive` (empty on
existing rows) and creates the `Membership` table. `0004_allowanceslock` creates the `AllowancesLock` table.

### Several modifiers: the smallest factor applies

Where several [modifiers](/guide/concepts#modifier) apply to one request, the smallest factor is used. A request that
had both a discount (factor below 1) and a larger factor now costs the discounted amount.

### Validity: `valid_until` is exclusive

A wallet is valid from `valid_from` (inclusive) until `valid_until` (exclusive): at its `valid_until` it no longer
funds requests and is expired. A wallet closed at an instant and one opened at the same instant are never valid
together. Modifiers use the same interval. A custom backend's `find_wallets` and `find_modifier_factors` return rows
with `valid_until` after `at`, and its `find_expired_wallets` wallets with `valid_until` at or before `at`.

### Custom backends

Every store method except `unit_of_work` is a coroutine function (`async def`), and `unit_of_work()` returns an
asynchronous context manager. A store over a synchronous client keeps its method bodies and adds `async` to each `def`;
its `unit_of_work` becomes an `asynccontextmanager`. Such a store never suspends and serves `allowances.sync` as well.
See [Writing a backend](/backends/writing-a-backend#execution).

The store port gains required methods:

- `lock_wallets(wallet_ids)`: locks the given live wallets in ascending id order and returns them in that order, without
  archived or unknown ids. Wallet ids of one store must be mutually comparable.
- `add_membership(*, member, group)`, `remove_membership(*, member, group) -> bool`, `memberships_of(*, members)`
  (direct `(member, group)` pairs, oldest first) and `lock_memberships()`.
- `create_transaction` takes `actor: SubjectRef | None = None` and the returned `Transaction` carries it.
- `records_with_unattached_transactions` returns only records holding an unattached `consumption` entry.

The engine calls `find_wallets`, `find_scheduled_wallets` and `find_expired_wallets` without `lock=True`. It locks
several wallets through `lock_wallets`, and a single wallet (`credit`, `adjust_wallet`) through
`get_wallet(..., lock=True)`. See [Writing a backend](/backends/writing-a-backend).

### The recovery sweep

`find_unattached_fulfillment_records` reports only records with an unattached `consumption` entry. A record holding only
a `credit(..., guid=...)` without `obj` is no longer reported, so a sweep that relied on it to reverse unconfirmed
credits needs its own list of those guids.

### Rate-0 grants

A wallet whose effective rate for a feature is 0 covers the whole request when its balance is positive, and `fulfill`
writes a `consumption` entry of amount 0 for it. A feature whose section lists a currency at rate 0 therefore succeeds
where it raised `InsufficientBalanceError` before; the zero entries take part in `attach`, `unfulfill` and the recovery
sweep like any other consumption. See [Rights and permissions](/guide/permissions).

### Ledger reports

Transfers write `TransactionKind.TRANSFER` entries (negative on the source, positive on the target). A report that
treats every positive entry as a credit or every negative one as consumption needs to filter by `kind`, or use
`consumed()`, which ignores transfers.

### Django shortcuts' default provider

The shortcuts default to `PermissionProvider(SettingsProvider())`, which serves any feature or currency named
`perm:<app_label>.<codename>` that `settings.ALLOWANCES` does not define. Other names resolve exactly as before.

## Upgrading to 0.3

### Django: run the migration

```sh
python manage.py migrate allowances
```

`0002_wallet_source_allotment_scheduled` adds `source`, `allotment` and `scheduled` to `Wallet`, and `source` and
`allotment` to `WalletArchive`. Every existing row gets `source="plan"` and `allotment=NULL`, which keeps `plan_switch`
closing and opening them exactly as before.

### Wallets you opened outside a plan

`plan_switch` now closes only wallets with `source="plan"`. A wallet your application opened directly through
`store.create_wallet` (e.g. a purchased credit pack) is `"plan"` after the migration and is still closed by the next
switch. To keep it out of plan switches, give it its own source in a data migration:

```python
def mark_purchases(apps, schema_editor):
    Wallet = apps.get_model("allowances", "Wallet")
    Wallet.objects.filter(pk__in=purchased_wallet_ids()).update(source="purchase")
```

New wallets of that kind are opened with `open_wallet(..., source="purchase")` and funded with `credit`.

### Plan wallets and switch policies

Specs default to `SwitchPolicy.REPLACE`, so existing `plan_switch` calls behave as before. A spec with `ADJUST` or
`TOP_UP` keeps a current plan wallet only when that wallet has an `allotment`; wallets opened before the upgrade have
none and are replaced on the first such switch, without carrying their balance. To carry balances from the first switch,
set the allotment of the existing wallets to the amount their plan gave:

```python
Wallet.objects.filter(source="plan", currency="credits", valid_until__isnull=True).update(allotment=1000)
```

Wallets with an allotment are no longer archived when drained; see [Switch
policies](/guide/plans-and-archival#switch-policies).

A switch with a future `effective_date` now records what it changes on each affected wallet (`Wallet.scheduled`), can be
cancelled with `cancel_scheduled_switch`, and is cancelled by the next switch for the same subject. Switches scheduled
before the upgrade carry no such record: they still take effect on their date, but they cannot be cancelled and a later
switch does not undo them.

### Draw order within a step

Within a `fulfillment_order` step, wallets were drawn oldest first. They are now drawn soonest `valid_until` first,
wallets without one last, equal expiries oldest first. A subject whose wallets in one step have different expiries may
be charged from a different wallet than before. To keep oldest-first order, use a callable `fulfillment_order`:

```python
def oldest_first(wallets):
    return sorted(wallets, key=lambda w: (w.created_at, w.id))
```

### Ledger reports

`TransactionKind.GRANT` entries are now written: by `credit` (positive) and by a plan switch or `adjust_wallet` that
changes a stored balance (either sign). A report that sums every transaction of a wallet as consumption needs to filter
by `kind`, or use `consumed()`.

### Custom backends

The store port changes:

- `create_wallet` takes `source` (default `"plan"`), `allotment` and `scheduled` (both default `None`), and the returned
  `Wallet` carries all three.
- `save_wallet` also persists `overdraft_limit`, `reset_config`, `allotment` and `scheduled`.
- `find_wallets` accepts `currencies=None` for every currency.
- `close_wallets` is removed; the engine closes wallets through `save_wallet`.
- New methods `find_scheduled_wallets(*, subject, lock=False)` and `transactions_for_wallet(*, wallet_id, since,
  until)`, both ordered by `(created_at, id)`.

An archive should keep `source` and `allotment` along with the other wallet fields. See [Writing a
backend](/backends/writing-a-backend).
