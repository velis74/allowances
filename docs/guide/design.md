---
description: 'What allowances is for, what it leaves to the application, and the main design decisions with links to the decision log.'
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

Each design rule is recorded with its rationale in
[DECISIONS.md](https://github.com/velis74/allowances/blob/main/DECISIONS.md).

- **Dependency-free core with a storage port.** The engine imports only the standard library and reaches storage
  through the `Store` interface; Django is one backend
  ([packaging](https://github.com/velis74/allowances/blob/main/DECISIONS.md#one-distribution-with-optional-extras),
  [archival](https://github.com/velis74/allowances/blob/main/DECISIONS.md#archival-has-two-triggers-and-its-format-belongs-to-the-store)).
- **Async-first, with a driven synchronous API.** Engine functions and store methods are coroutines; `allowances.sync`
  runs them to completion without an event loop on a store that never suspends
  ([async core](https://github.com/velis74/allowances/blob/main/DECISIONS.md#the-core-is-async-first-the-synchronous-api-drives-the-coroutines),
  [async Django store](https://github.com/velis74/allowances/blob/main/DECISIONS.md#the-asynchronous-django-store-runs-a-unit-of-work-on-a-thread-of-its-own),
  [adorm store](https://github.com/velis74/allowances/blob/main/DECISIONS.md#the-adorm-store-runs-over-the-django-tables-with-committed-generated-models)).
- **Definitions in configuration, state in the store.** Features and currencies are names read from a provider;
  wallets and transactions are rows
  ([definitions](https://github.com/velis74/allowances/blob/main/DECISIONS.md#definitions-are-names-in-configuration-state-is-rows)).
- **Append-only ledger with storno.** A reversal is a new storno entry; no ledger entry is edited
  ([ledger](https://github.com/velis74/allowances/blob/main/DECISIONS.md#the-ledger-is-append-only-a-reversal-is-a-storno-entry)).
- **Sliding windows without reset jobs.** A windowed balance is the allotment plus the ledger entries inside the
  current window
  ([windows](https://github.com/velis74/allowances/blob/main/DECISIONS.md#windowed-wallets-compute-their-balance-from-the-ledger)).
- **One global lock order.** Every operation locks all the wallets it uses in one call, in ascending id order
  ([lock order](https://github.com/velis74/allowances/blob/main/DECISIONS.md#one-global-lock-order)).
- **Membership expansion.** A subject draws on the wallets of every group it belongs to, after its own; cycles are
  rejected on write
  ([fulfilment order](https://github.com/velis74/allowances/blob/main/DECISIONS.md#fulfilment-order-walks-steps-over-expanded-subjects),
  [membership](https://github.com/velis74/allowances/blob/main/DECISIONS.md#membership-is-acyclic-and-its-changes-are-serialised)).
- **Permissions as rate-0 grants.** A right is a grant wallet at conversion rate 0; each use is a zero-amount ledger
  entry, and Django permissions are `perm:` features held this way
  ([rights](https://github.com/velis74/allowances/blob/main/DECISIONS.md#a-rate-0-grant-is-a-right-each-use-is-a-zero-amount-entry),
  [Django permissions](https://github.com/velis74/allowances/blob/main/DECISIONS.md#django-permissions-are-perm-features-over-effective_allowances)).
