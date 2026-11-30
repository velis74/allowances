---
description: 'What allowances is for, what it leaves to the application, and the rationale of its main design rules.'
---

# Scope and design

## What it is for

An application that sells or grants limited use of its features checks the same things in many places: whether a
subject may use a feature, whether it can afford it, which budget pays, and what the use cost. Without a shared
component each feature gets its own counter, its own reset job and its own idea of a refund.

`allowances` puts those checks behind one call. `peek` answers whether an operation is covered, `fulfill` charges it
and writes a ledger entry, `unfulfill` reverses it. Grants, consumable budgets, conversion between currencies,
sliding-window quotas, overdraft and inherited group rights are resolved by the same engine, and every charge is
recorded on one ledger.

## What it does not do

- **Payments.** The library has no invoices, card charges or payment-provider integration. Units are abstract;
  mapping a cost to a price or a payment provider belongs to the application.
- **Feature flags.** A flag changes behaviour for every subject at once; the library holds per-subject state.
- **Object-level authorisation.** It has no per-object permissions and no deny rules.
- **User interface.** It has no UI for granting rights, funding wallets or showing balances. `grant_permission`,
  `credit`, `plan_switch` and `add_member` are the API for changing state.

The consuming application provides:

- the feature and currency definitions, as a settings dict or through its own `DefinitionProvider`;
- the decision when to grant, fund, switch or revoke, and the calls that do it;
- the UI that shows wallets, balances and the ledger to its users;
- the mapping of costs to real prices and payment providers.

## Design decisions

Each rule is stated in a comment where the code applies it; this section gives the rationale that does not fit a
comment.

- **Dependency-free core with a storage port.** The engine imports only the standard library and reaches storage
  through the `Store` interface (`allowances/store.py`); Django and adorm are backends. The archive format belongs
  to the backend: the port has only `archive_wallet`.
- **One distribution with optional extras.** The `allowances` distribution ships the packages `allowances` (no
  dependencies), `allowances_django` (extra `[django]`) and `allowances_adorm` (extra `[adorm]`). `pip install
  allowances` installs nothing else, and the packages that are always released together need no second release
  process or compatibility matrix.
- **The name.** An allowance is a permitted quantity (baggage allowance, tax allowance), which covers both a boolean
  grant and a consumable budget. The library has no invoices or payments, so `billing` does not fit.
- **Async-first, with a driven synchronous API.** Engine functions and store methods are coroutines; `allowances.sync`
  runs them to completion without an event loop on a store that never suspends. One engine source serves both APIs.
  A second synchronous engine, one generated from the asynchronous source, or a synchronous core wrapped in
  `sync_to_async` keeps two code paths or adds a thread hop to every call. The asynchronous Django store runs each
  unit of work on a thread of its own; asynchronous I/O is the adorm store's job.
- **Definitions in configuration, state in the store.** Features and currencies are names read from a provider;
  wallets and transactions are rows. A wallet's currency is a name, not a foreign key, so a provider can read
  definitions from anywhere.
- **Append-only ledger with storno.** A reversal is a new storno entry; no ledger entry is edited.
- **Sliding windows without reset jobs.** A windowed balance is the allotment plus the ledger entries inside the
  current window.
- **One global lock order.** Every operation locks all the wallets it uses in one call, in ascending id order.
- **Membership expansion.** A subject draws on the wallets of every group it belongs to, after its own; cycles are
  rejected on write.
- **Permissions as rate-0 grants.** A right is a grant wallet at conversion rate 0; each use is a zero-amount ledger
  entry, and Django permissions are `perm:` features held this way.
