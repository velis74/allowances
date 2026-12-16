"""The ``reassign_subject`` shortcut takes model instances as subjects, once per flavour (``dj``)."""

from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.test import override_settings

from allowances.types import TransactionKind, WalletSpec, WalletType
from allowances_django.models import Transaction, Wallet

CONFIG = {
    "features": {
        "send_email": {
            "consumable": {"currencies": ["credits"]},
            "subjects": {"user"},
            "fulfillment_order": [("consumable", "user")],
        }
    },
    "currencies": {"credits": {"general": True, "round_fn": None}},
}


@override_settings(ALLOWANCES=CONFIG)
def test_shortcut_moves_the_duplicate_user_s_wallets_memberships_and_actors(dj):
    duplicate, kept = User.objects.create(username="ana-2"), User.objects.create(username="ana")
    editors = Group.objects.create(name="editors")
    wallet = dj.open_wallet(duplicate, WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("10")), source="budget")
    result = dj.fulfill("send_email", 3, {"user": duplicate})
    dj.add_member(duplicate, editors)

    dj.reassign_subject(duplicate, kept)
    dj.unfulfill(result.guid, actor=kept)

    row = Wallet.objects.get(pk=wallet.id)
    assert (row.subject_type, row.subject_id, row.balance) == ("auth.user", str(kept.pk), Decimal("10"))
    assert dj.groups_of(kept) == [editors]
    assert dj.groups_of(duplicate) == []
    entries = Transaction.objects.filter(wallet_id=wallet.id).order_by("id")
    assert [(t.kind, t.actor_id) for t in entries] == [
        (TransactionKind.CONSUMPTION, str(kept.pk)),
        (TransactionKind.STORNO, str(kept.pk)),
    ]


@override_settings(ALLOWANCES=CONFIG)
def test_shortcut_keeps_actors_when_asked(dj):
    duplicate, kept = User.objects.create(username="ana-2"), User.objects.create(username="ana")
    wallet = dj.open_wallet(duplicate, WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("10")), source="budget")
    dj.fulfill("send_email", 3, {"user": duplicate})

    dj.reassign_subject(duplicate, kept, actors=False)

    assert [t.actor_id for t in Transaction.objects.filter(wallet_id=wallet.id)] == [str(duplicate.pk)]
    assert Wallet.objects.get(pk=wallet.id).subject_id == str(kept.pk)


@override_settings(ALLOWANCES=CONFIG)
def test_shortcut_consolidates_the_duplicate_user_s_wallets_when_asked(dj):
    duplicate, kept = User.objects.create(username="ana-2"), User.objects.create(username="ana")
    spec = WalletSpec(WalletType.CONSUMABLE, "credits", Decimal("10"))
    target = dj.open_wallet(kept, spec, source="budget")
    dj.open_wallet(duplicate, spec, source="budget")

    dj.reassign_subject(duplicate, kept, consolidate=True)

    assert [(w.pk, w.balance) for w in Wallet.objects.all()] == [(target.id, Decimal("20"))]
