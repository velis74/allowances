# Changelog

## 0.6.0 — 2026-12-23

### Breaking

- `Store.lock_memberships()` no longer excludes membership changes on a store with `lock_subject` and
  `lock_memberships_of` (every bundled store): the engine does not take it there. Code that writes memberships itself
  (`add_membership`, `remove_membership`) under `lock_memberships()` locks the member and the group with
  `lock_subjects` (or the store's `lock_memberships_of`) instead.
- Membership changes of 0.5 and 0.6 processes do not exclude each other: switch every process that writes memberships
  at once, or stop membership changes during the switch (see the upgrading guide).

### Added

- `lock_subjects(store, subjects)` (also in `allowances.sync` and both Django shortcut modules): locks `subjects` as
  `acquire_wallet` and the membership changes lock them, each kind in one ascending pass, for the rest of the caller's
  unit of work. A unit of work that composes several calls which lock subjects calls it first; the calls then find
  their locks held.
- Store port: optional method `lock_memberships_of(*, subject)`, a lock per subject for membership changes, separate
  from `lock_subject`. `MemoryStore`, both Django stores and `AdormStore` implement it; the Django and adorm stores lock
  the `AllowancesLock` row `"memberships:<type>:<id>"` (`allowances_django.locks.memberships_lock_name`).
- Store port: optional method `memberships_in(*, groups)`, the direct `(member, group)` pairs whose group is any of
  `groups`, oldest first. `MemoryStore`, both Django stores and `AdormStore` implement it.

### Changed

- `add_member`, `remove_member` and `reassign_subject` no longer take the membership lock on a store with
  `lock_subject` and `lock_memberships_of`; they lock the memberships of the subjects they read or change with
  `lock_memberships_of`. `add_member` locks the member, the group and the subjects its cycle check reads: walking down
  from the member (its transitive members, with `memberships_in`) or up from the group (its transitive groups),
  advancing the walk that has reached fewer subjects and using the first one that ends; a member without members of
  its own locks only itself and the group, a team joining a club locks the club's transitive groups, not the team's
  members. `remove_member` locks the member and the group; `reassign_subject` locks `old` and `new` with
  `lock_subject`, then the memberships of `old`, `new`, their transitive groups and the direct members of `old`. The
  subjects are locked in ascending `str(subject)`; when a membership change commits between the check's read and its
  locks, the locks are taken again in a nested unit of work after rolling the first pass back. Concurrent additions
  still cannot form a cycle together, and membership changes in unconnected parts of the membership graph (other
  tenants) no longer wait for each other. A unit of work that calls `acquire_wallet` and then `add_member` does not
  wait in a cycle with one that does the same for another subject of the membership. A store without `lock_subject`
  or `lock_memberships_of` keeps the membership lock.
- The Django and adorm stores insert a missing `AllowancesLock` row without a savepoint, ignoring a conflicting insert,
  so a rolled-back nested unit of work releases the row as well as its lock. Under REPEATABLE READ or SERIALIZABLE, a
  row a concurrent transaction committed after the snapshot raises `OperationalError` as before.

## 0.5.3 — 2026-12-16

### Added

- `reassign_subject(..., consolidate=False)`: with `consolidate=True` a wallet of `old` valid now is settled into the
  oldest wallet of `new` valid now with the same wallet type, currency, `source`, `overdraft_limit` and `valid_until`:
  its balance, negative too, moves there as a pair of `TRANSFER` entries under one fulfilment record with the actor
  `new` (a target that becomes negative keeps the earlier `first_overdraft_at` of the two wallets, or gets now; it may
  end below `-overdraft_limit` and then takes no further overdraft until its balance is back above the limit), and the
  emptied wallet is archived with its validity unchanged, so `unfulfill` of an earlier entry on it restores it.
  Plan wallets (`source == "plan"`; the next `plan_switch` of `new` closes them), windowed wallets, wallets with an
  `allotment`, and closed or expired wallets are not settled and move unchanged. The live wallets of `new` are locked
  together with `old`'s, in ascending id. Also in `allowances.sync` and the Django shortcuts.
- `acquire_wallet(store, subject, spec, *, source)` (also in `allowances.sync` and the Django shortcuts): the oldest
  wallet of `subject` valid now with the type and currency of `spec` and with `source`, or a wallet opened from `spec`.
  Concurrent calls for one subject return the same wallet. Works inside the caller's unit of work. Raises `ValueError`
  when `spec.valid_until` is not in the future.
- `transactions_for_wallet(store, wallet_id, *, since=None, until=None)`,
  `transactions_for_subject(store, subject, *, kinds=None, since=None, until=None)` and
  `is_reversed(store, guid, *, lock=False)` (with `allowances.sync` twins and Django shortcuts): read a wallet's or a
  subject's ledger without pairing stornos by hand, and check, optionally under the record lock, whether every entry
  under a guid, live or archived, has been reversed.
- `Transaction.reversed_by_id`: the id of the storno that reverses the entry. The bundled stores fill it on every entry
  they read, in the same query. A custom store that leaves it `None` shows no entry as reversed.
- Store port: optional method `lock_subject(*, subject)`, not a member of the `Store` protocol. `MemoryStore`, both
  Django stores and `AdormStore` implement it (the Django and adorm stores lock an `AllowancesLock` row per subject,
  created on first use). Without it `acquire_wallet` takes `lock_memberships()` instead.
- Store port: optional methods `all_transactions_for_record(*, record_guid)` (the live and the archived entries of a
  record, archived ones with their live ids, read in one statement; needed by `is_reversed`, read by `unfulfill`),
  `restore_wallet(*, wallet_id)` (moves an archived wallet and its entries back to live storage under their ids; needed
  by `unfulfill` for an entry of an archived wallet), `find_drained_wallets(*, idle_since)` (read by
  `archive_expired_wallets`), `archived_wallet_ids(*, subject, actors)` and `lock_archived_wallet(*, wallet_id)`
  (`reassign_subject` locks archived wallets of `old` with them, so a concurrent reversal restores such a wallet under
  `new`) and
  `transactions_for_subject(*, subject, kinds, since, until)` (one read for `transactions_for_subject`; without it the
  engine reads wallet by wallet through `subject_wallet_ids`). `MemoryStore`, both Django stores and `AdormStore`
  implement them.
- `archive_expired_wallets(..., refund_window=DEFAULT_REFUND_WINDOW)`: also archives drained wallets (balance zero or
  below, at least one ledger entry, no `reset_config`, `overdraft_limit`, `allotment` or scheduled plan switch, a
  `source` other than `"plan"`: a plan switch closes a plan wallet, and it is archived once expired) whose
  last ledger entry is `refund_window` or more before `at`. `DEFAULT_REFUND_WINDOW` (30 days) is exported by
  `allowances` and `allowances.sync`; the Django shortcuts take `refund_window=` and default to
  `settings.ALLOWANCES_REFUND_WINDOW`.
- `reassign_subject` locks both subjects (`lock_subject`, ascending `str(subject)`) before the membership lock and its
  wallets, so an `acquire_wallet` for either subject waits for the merge and a unit of work that calls `acquire_wallet`
  and then `add_member` does not deadlock with it. The lock order across subjects, the membership lock, fulfilment
  records, wallets and ledger entries is documented as one global order (API reference, "Lock order").

### Changed

- A wallet drained to zero is no longer archived by the draw that drains it; it stays live (listed by
  `effective_allowances`, returned by `acquire_wallet`, accepted by `credit` and `transfer`) until
  `archive_expired_wallets` archives it after the refund window.

### Fixed

- `unfulfill` writes the storno of an entry whose wallet has been archived (drained, expired, or settled by a
  consolidating merge) instead of skipping it, and reverses a transfer whose source or target has been archived instead
  of raising `WalletNotFoundError` or `InsufficientBalanceError`. The wallet is restored to live storage with its
  ledger; when it is still valid at the reversal it stays live and the refunded amount can be spent again, otherwise it
  is archived again with the storno. The check that a transfer's target still holds the amount uses the restored
  wallet's balance. The record's live and archived entries are read in one statement and its wallets are taken one at a
  time in ascending id (a live one locked, an archived one restored), so concurrent reversals, archival and fulfilments
  over the same wallets neither skip nor repeat a storno nor deadlock.
  A restored plan wallet without `valid_until` (a drained plan wallet archived by 0.5.2) whose holder has a plan
  wallet of the same type and currency opened after it is closed at that wallet's opening time and archived again, so
  the refund stays expired and the holder keeps one valid plan wallet.
- `InsufficientBalanceError.result.modifier_applied` from `fulfill` is the applied modifier factor, as `peek` reports
  it, instead of always `None`.
- `overdraft_limit` bounds the wallet's balance: the overdraft pass of `fulfill` and `peek` takes at most
  `balance + overdraft_limit`. Before, every call could take the full limit again and leave the balance below
  `-overdraft_limit`.

## 0.5.2 — 2026-12-07

### Added

- `reassign_subject(store, old, new, *, actors=True)` (also in `allowances.sync`): moves everything bound to `old` to
  `new`, for one person or entity recorded as two subjects. Live and archived wallets change holder with their ids,
  balances and ledger entries unchanged (no entry is written); modifiers and memberships (as member and as group) are
  moved, a duplicate membership is kept once, and a merge that would form a membership cycle raises
  `MembershipCycleError` without changing anything. With `actors=True` the actor of every live and archived ledger
  entry made on behalf of `old` becomes `new`. Runs in one unit of work under the membership lock and the locks of
  `old`'s live wallets (with `actors=True` also of the live wallets holding an entry made by `old`), taken in
  ascending id. The entries whose actor changes are locked in ascending id, and `attach` locks the entries it
  changes in the same order (store port: `attach_object` and `reassign_subject` lock them so), so the two do not
  deadlock.
- Django: shortcut `reassign_subject(old, new, *, actors=True)` in `allowances_django.shortcuts` and
  `allowances_django.sync.shortcuts`.
- Store port: optional methods `subject_wallet_ids(*, subject, actors)` and `reassign_subject(*, old, new, actors)`, not
  members of the `Store` protocol. `MemoryStore`, both Django stores and `AdormStore` implement them; with a store
  that lacks them, `reassign_subject` raises `UnsupportedOperationError`.
- Guide page "Merging duplicate subjects".

## 0.5.1 — 2026-11-26

### Added

- `transactions_for_object(store, obj)` (also in `allowances.sync`): the ledger entries of one domain object, oldest
  first — every live entry attached to it by `attach`, `credit(obj=)` or `transfer(obj=)`, and the stornos that reverse
  them. Summing their `amount` gives the object's net effect on the ledger.
- Django: shortcut `transactions_for_object(obj)` in `allowances_django.shortcuts` and
  `allowances_django.sync.shortcuts`.
- Store port: optional method `transactions_for_object(*, obj)`, not a member of the `Store` protocol. `MemoryStore`,
  both Django stores and `AdormStore` implement it; with a store that lacks it, `transactions_for_object` raises
  `UnsupportedOperationError`.

## 0.5.0 — 2026-11-26

Upgrade steps: [Upgrading to 0.5](https://docs.velis.si/allowances/guide/upgrading#upgrading-to-0-5).

### Added

- `Transaction.metadata`: the application's own JSON-serialisable `dict` recorded with a ledger entry; the library
  neither prescribes nor reads its keys. `fulfill` records `metadata=` on every consumption entry of the call, `credit`
  on its grant entry and `transfer` on both legs; `unfulfill` copies the reversed entry's metadata onto each storno.
  Archival keeps it.
- Django: `metadata` (`JSONField`, null) on `Transaction` and `TransactionArchive`, migration
  `0005_transaction_metadata`; `metadata=` on the shortcuts `fulfill`, `credit` and `transfer`. The adorm store and
  its generated models carry the column.

### Changed

- Store port (breaking for custom stores): `create_transaction` takes `metadata: dict | None = None`, which the engine
  passes on every call.

## 0.4.0 — 2026-11-23

Upgrade steps: [Upgrading to 0.4](https://docs.velis.si/allowances/guide/upgrading#upgrading-to-0-4).

### Added

- `allowances.sync`: every engine function of `allowances` as a plain function with the same signature, run to
  completion without an event loop, plus `unit_of_work(store)` as a synchronous context manager and the re-exported
  types, errors and definitions. `allowances.sync.driver.run()` and `synchronous()`. `StoreSuspendedError`, raised when
  a call through `allowances.sync` suspends.
- Django: `allowances_django.sync.shortcuts`, `allowances_django.sync.permissions` and
  `allowances_django.sync.store.DjangoStore`, the synchronous API over a store that runs the ORM on the calling thread.
- Django settings `ALLOWANCES_STORE` (default `"allowances_django.store.DjangoStore"`) and `ALLOWANCES_SYNC_STORE`
  (default `"allowances_django.sync.store.DjangoStore"`): the default stores of the asynchronous and the synchronous
  shortcuts, permissions and permission checks. `AllowancesBackend.get_sync_store()`.
- `allowances_adorm.store.AdormStore` (extra `allowances[adorm]`): the store port on adorm, over the
  `allowances_django` tables, on adorm's Django driver and on its native asyncpg driver. Generated adorm models in
  `allowances_adorm.models`.
- Guide page "Synchronous API" and backend page "adorm".
- Rights: a wallet whose effective rate for a feature is 0 and whose balance is positive covers the
  whole request at cost 0. `peek` checks it; `fulfill` records the use as a `consumption` entry of
  amount 0; `unfulfill` reverses it with `storno` entries of amount 0.
- `close_wallet()`: ends a wallet at a given instant without a ledger entry (revoking a right,
  closing a budget).
- `transfer()`: moves an amount between two wallets of the same currency as two `transfer` entries
  under one fulfillment record; `unfulfill` reverses both legs, and raises without writing anything
  when the target would end below zero or the source is archived. `TransactionKind.TRANSFER`.
- `Transaction.actor`: the subject on whose behalf an entry was made. `fulfill`, `credit`,
  `transfer` and `unfulfill` take `actor=`; `fulfill` defaults it to the only subject when
  `subjects` holds exactly one.
- Membership: `add_member()`, `remove_member()`, `groups_of()`. Groups are ordinary subjects and may
  be nested; a membership that would form a cycle raises `MembershipCycleError`. `peek` and `fulfill`
  expand every subject with its groups under the same key.
- Django: `allowances_django.permissions` with `AllowancesBackend` (an authentication backend that
  authenticates nobody and answers `has_perm` from grant wallets of the user and its groups), `PermissionProvider`,
  `grant_permission()`, `revoke_permission()` and `permission_feature()`.
- Django shortcuts `transfer`, `close_wallet`, `add_member`, `remove_member`, `groups_of`; `actor=` on
  `fulfill`, `unfulfill` and `credit`.
- Django: `Membership` model, `actor_type` / `actor_id` on `Transaction` and `TransactionArchive`,
  migration `0003_actor_transfer_membership`. The admin lists memberships and shows the actor of
  every transaction.
- Django: `AllowancesLock` model, migration `0004_allowanceslock`. `DjangoStore.lock_memberships`
  locks its row `"membership"` with `SELECT ... FOR UPDATE`, which serialises membership changes on
  every database with row locks; SQLite's `IMMEDIATE` transactions serialise them there. Migration
  0004 creates the row; a missing row is created on demand.
- Django setting `ALLOWANCES_ADMIN_READ_ONLY` (default `False`): when true, every allowances model is
  view-only in the admin.
- Store port methods `lock_wallets`, `add_membership`, `remove_membership`, `memberships_of`,
  `lock_memberships`; `create_transaction` takes `actor=`.
- `effective_allowances()` and `Allowance`: every live wallet of a subject and of its groups, of any
  currency and wallet type, with its holder, depth and effective balance. A snapshot: nothing is
  locked or written.
- Django: `shortcuts.effective_allowances()`, and `permissions.effective_permissions()`, which maps the
  Django permissions among a list of allowances to the allowances conferring them.
  `AllowancesBackend` computes its permission set with both.
- Guide pages "Rights and permissions", with a comparison with `django.contrib.auth`, and
  "Permissions quick start"; section "What a subject holds" in "Concepts".

### Changed

- The API is asynchronous (breaking): every engine function of `allowances`, every shortcut of
  `allowances_django.shortcuts` and `grant_permission` / `revoke_permission` are coroutine functions with unchanged
  names and signatures. Synchronous code imports them from `allowances.sync`, `allowances_django.sync.shortcuts` and
  `allowances_django.sync.permissions`.
- Store port (breaking for custom backends): every method is a coroutine function and `unit_of_work()` returns an
  asynchronous context manager. `MemoryStore` follows it and never suspends.
- Django: `allowances_django.store.DjangoStore` is the store of the asynchronous API. Outside a unit of work its calls
  run through `sync_to_async`; a unit of work runs on one thread of its own with its own connection. Without a running
  event loop it raises `StoreSuspendedError`. The ORM queries of both Django stores are in
  `allowances_django.queries.DjangoQueries`.
- `AllowancesBackend`: `has_perm`, `get_all_permissions` and `has_module_perms` use the synchronous API and
  `get_sync_store()`; `ahas_perm`, `aget_all_permissions` and `ahas_module_perms` use the asynchronous API and
  `get_store()`. Both share the per-user cache.
- Store port (breaking for custom backends): the five new methods above and the `actor` keyword of
  `create_transaction` are required. Wallet ids of one store must be mutually comparable.
- `find_unattached_fulfillment_records` and `Store.records_with_unattached_transactions` consider only
  `consumption` entries. A record holding only a `credit(guid=...)` without `obj`, or a transfer, is no
  longer reported.
- `fulfill`, `unfulfill`, `transfer`, `close_wallet`, `plan_switch`, `cancel_scheduled_switch` and
  `archive_expired_wallets` lock all the wallets they use in one `lock_wallets` call, in ascending id
  order, before reading balances. `fulfill`, `credit` and `transfer` given an existing `guid` lock its
  fulfillment record before any wallet, as `unfulfill` does.
- `consumed()` counts a positive storno only when it reverses a consumption.
- `plan_switch` and `cancel_scheduled_switch` switch a subject given under several keys once.
- `unfulfill` reads the record's transactions without row locks; the record lock serialises reversals.
- The Django shortcuts' default provider is `PermissionProvider(SettingsProvider())`: features and
  currencies named `perm:<app_label>.<codename>` are served without configuration.

### Fixed

- A grant wallet with a conversion rate of 0 never satisfied `peek` or `fulfill`.
- Where several modifiers apply, the smallest factor is used, the one most favourable to the
  subject; the largest was used.
- A wallet whose `valid_until` equals `at` was both valid and expired at `at`. Validity is now
  `valid_from <= at < valid_until`: at its `valid_until` a wallet no longer funds requests, so a wallet
  closed at an instant and one opened at it (`close_wallet`, `plan_switch`) are never valid together.
  Modifiers use the same interval.
- Concurrent `fulfill` calls whose fulfillment orders walk the same wallets in different orders, and
  `fulfill` against `unfulfill`, could deadlock on PostgreSQL: wallets were locked step by step in walk
  or transaction order.
- A nested `MemoryStore.unit_of_work()` block that raised kept its writes when the outer block went on:
  an operation refused inside a caller's block (e.g. `transfer` raising `InsufficientBalanceError`)
  left an empty fulfillment record behind. A nested block now discards its own writes, as a nested
  `atomic()` does; the Store port requires this of every backend.

## 0.3.0 — 2026-11-05

Upgrade steps: [Upgrading to 0.3](https://docs.velis.si/allowances/guide/upgrading).

### Added

- `credit()`: adds to a wallet's balance as a `grant` ledger entry, attached to the paying object;
  with a `guid` it is reversible by `unfulfill`.
- `open_wallet()`: opens one wallet with a `source`. Wallets whose source is not `"plan"` (purchased
  credits, budgets) are never closed or adjusted by `plan_switch`.
- `WalletSpec.on_switch` with `SwitchPolicy.REPLACE` (default), `ADJUST` and `TOP_UP`: a plan switch
  can keep a plan wallet and move its balance by the difference between the old and the new
  allotment.
- `adjust_wallet()`: changes the allotment of a wallet opened with `ADJUST` or `TOP_UP`.
- `consumed()`: net consumption of a wallet in a period, for billing postpaid budgets.
- `fulfillment_order` steps take an optional third element, `source`.
- Scheduled plan switches (future `effective_date`) support every switch policy, are cancelled by
  `cancel_scheduled_switch()` until they take effect, and are replaced by the next switch for the same
  subject.
- `Wallet.source`, `Wallet.allotment` and `Wallet.scheduled`; Django migration
  `0002_wallet_source_allotment_scheduled`.
- `WalletNotFoundError`, `UnsuitableWalletError`.
- Guide page "Credits and budgets" with recipes for prepaid credits, monthly plan credits and
  postpaid budgets.

### Changed

- `plan_switch` closes only wallets with `source == "plan"`. Existing wallets default to `"plan"`.
- Within a `fulfillment_order` step, wallets are drawn soonest `valid_until` first, wallets without
  one last; equal expiries keep oldest-first order.
- Wallets with an `allotment` are not archived when drained.
- `credit()` refuses a wallet that is not yet valid.
- Store port (breaking for custom backends): `create_wallet` takes `source`, `allotment` and
  `scheduled`; `save_wallet` also persists `overdraft_limit`, `reset_config`, `allotment` and
  `scheduled`; `find_wallets` accepts `currencies=None`; `close_wallets` is removed; new methods
  `find_scheduled_wallets` and `transactions_for_wallet`.

### Fixed

- `allowances.__version__` matches the package version.
