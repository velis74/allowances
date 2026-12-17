# Plans and archival

## Plan switch

`plan_switch` closes the subject's current plan wallets and opens the new plan's wallets in one transaction.

```python
from allowances_django.shortcuts import plan_switch

await plan_switch(
    {"user": user},
    [
        WalletSpec(WalletType.CONSUMABLE, "email_send", Decimal("2000")),
        WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("500")),
        WalletSpec(WalletType.GRANT, "api_access", Decimal("1")),
    ],
)
```

Every plan wallet the subject holds gets `valid_until` set, except those kept by an `adjust` or `top_up`
[spec](#switch-policies), and the new wallets are opened with a matching `valid_from`. One transaction, all or nothing.

**Only plan wallets take part.** `plan_switch` opens wallets with `source="plan"` and closes only those. A wallet opened
with [`open_wallet`](/guide/credits-and-budgets) under another source (a purchased credit pack, a spending budget)
keeps its balance and validity through every plan change.

**Every spec is opened once per subject.** Two subjects and three specs open six wallets.

**Already-closed wallets keep their original end date.** A wallet that expired last week keeps its `valid_until`.

**A future `effective_date` schedules the switch:**

```python
await plan_switch({"user": user}, specs, effective_date=next_billing_date)
```

The old wallets stay valid until then, the new ones are not visible before it, and a kept wallet's
[adjustment](#switch-policies) applies from that instant. No job runs on the day. A downgrade or a cancellation at the
end of a paid period is a scheduled switch; a cancellation is a switch to an empty plan:

```python
await plan_switch({"user": user}, [], effective_date=period_end)
```

**A scheduled switch can be cancelled** until it takes effect:

```python
from allowances_django.shortcuts import cancel_scheduled_switch

await cancel_scheduled_switch({"user": user})   # returns how many subjects had one
```

Wallets it would have closed get their previous `valid_until` back, adjustments it scheduled are dropped, and wallets
it would have opened end before they begin (`archive_expired_wallets` archives them). A switch that has taken effect is
not cancelled; switch again instead.

**A new switch replaces a scheduled one.** Calling `plan_switch` for a subject with a pending switch cancels the
pending one first, whether the new switch is immediate or scheduled.

A scheduled switch records what it changes on each wallet it affects (`Wallet.scheduled`). An adjustment is applied
lazily: `peek` and `effective_balance` see it from its effective date on, and the first operation that writes to the
wallet after that date books it, dated on the effective date.

## Switch policies

Each `WalletSpec` sets with `on_switch` what happens to an existing plan wallet:

| Policy | The subject's current plan wallet of the same type and currency | Fits |
| --- | --- | --- |
| `SwitchPolicy.REPLACE` (default) | Closed with whatever was left in it; a new wallet opens with the spec's balance. A later reversal of earlier consumption goes back to the closed wallet. | Monthly quotas that start over with the new plan; boolean grants. |
| `SwitchPolicy.ADJUST` | Kept; its balance moves by *new allotment − old allotment*, which may be negative. | Capacities (storage, seats) where usage must carry over to the new plan; rate quotas. |
| `SwitchPolicy.TOP_UP` | Kept; it receives only a positive difference. | Plan credits: an upgrade adds the difference to the larger plan, a downgrade takes nothing away. |

```python
from allowances import SwitchPolicy

await plan_switch({"user": user}, [
    WalletSpec(WalletType.CONSUMABLE, "storage_gb", Decimal("100"), on_switch=SwitchPolicy.ADJUST),
    WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("3000"), on_switch=SwitchPolicy.TOP_UP),
    WalletSpec(WalletType.GRANT, "api_access", Decimal("1")),
])
```

A user on 10 GB with 8 GB in use who moves to 100 GB has 92 GB left; a reversal of an upload made before the switch
(deleting the file) frees space in the same wallet. A user with 300 of 1000 plan credits left who moves to the 3000
plan has 2300.

The calculation needs the old plan's amount, so a wallet opened under `adjust` or `top_up` records it as `allotment`:

- `adjust` sets the allotment to the new amount. On a downgrade below current usage the balance goes negative: the
  subject is over the limit and `fulfill` refuses until usage drops back below it.
- `top_up` also sets the allotment to the new amount, but leaves the balance unchanged on a downgrade: the remaining
  balance stays until it is spent or the wallet expires. A later upgrade adds the difference against the downgraded
  plan, as the upgrade is paid for again.
- On a [windowed](/guide/sliding-windows) wallet both set the per-window allotment to the new amount. The window's
  entries stay, so a plan switch does not start a new window.
- A kept wallet is never archived as drained; the next switch adjusts it.

The current wallet is replaced rather than kept when it has no allotment (it was opened under `replace`), or when one
of the two is windowed and the other is not. A current plan wallet that no spec matches is closed.

A scheduled `adjust` or `top_up` computes its difference on the effective date, against the allotment the wallet has
then, so usage and `adjust_wallet` calls in between are included.

## Archival

`archive_expired_wallets` moves expired and drained wallets out of live storage. Nothing is deleted: the wallet and its
whole transaction history are copied into archive tables first.

```python
from allowances_django.shortcuts import archive_expired_wallets

await archive_expired_wallets()   # returns how many were archived
```

Run it periodically: a Celery beat task, a cron job, a management command. Running it repeatedly is safe. A Celery task
or a management command is synchronous and imports it from
[`allowances_django.sync.shortcuts`](/guide/synchronous#django).

### Expiry

A wallet whose `valid_until` is at or before the sweep's `at` is archived. An expired wallet is not drawn from. Closed
wallets left by `plan_switch` stay in live storage until the sweep runs.

### Drained wallets

A drained wallet stays live while it can still receive a refund. The sweep archives it once its last ledger entry is a
refund window old (`refund_window`, default `DEFAULT_REFUND_WINDOW`, 30 days; the Django shortcut reads
`settings.ALLOWANCES_REFUND_WINDOW`, a `timedelta`):

```python
from datetime import timedelta

ALLOWANCES_REFUND_WINDOW = timedelta(days=90)   # settings.py
```

A drained wallet has a balance of zero or below, at least one ledger entry, and none of: an `overdraft_limit`
(including `0`), a [sliding window](/guide/sliding-windows) (the window restores its balance), an `allotment` (the next
plan switch or `adjust_wallet` funds it again), a scheduled plan switch, the source `"plan"`. A wallet opened empty and
never used is not drained. A plan wallet is not archived as drained: the next plan switch closes it, as it does an
undrained one, and the sweep archives it once expired, so a refund after the switch stays expired whether or not the
wallet ran dry. Until it is archived, a drained wallet is listed by `effective_allowances` with balance `0`, and
`credit` and `transfer` accept it.

An expired wallet does not wait for the refund window: a refund into it is [kept in the
archive](/guide/reversals#reversing-entries-of-archived-wallets) and cannot be spent.

A custom store without the optional `find_drained_wallets` keeps drained wallets live; the sweep archives only expired
ones.

### What the archive holds

`WalletArchive` keeps the wallet's final state, when it was originally created, and when it was archived.
`TransactionArchive` keeps its entries, including the `storno_of` links between them, rebuilt to point at the archived
copies, and each entry's actor and metadata.

`original_wallet_id` is a plain id, not a foreign key: the live row no longer exists.

Archives are registered read-only in the Django admin. `unfulfill` moves a wallet back to live storage when it reverses
one of its entries; see [Reversing entries of archived
wallets](/guide/reversals#reversing-entries-of-archived-wallets).
