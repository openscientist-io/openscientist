"""The bills read once per billing account, whatever profiles share it."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from openscientist import billed_spend
from openscientist.exceptions import ProviderError
from openscientist.providers.base import BillingAccount, CostInfo


@dataclass
class _Provider:
    """A provider whose account and bill the test sets, counting each read."""

    display_name: str = "Stub"
    key: tuple[str, ...] | None = ("stub", "1")
    enclosing: BillingAccount | None = None
    month: float | None = 10.0
    lookup_error: Exception | None = None
    bill_error: Exception | None = None
    lookups: int = 0
    bills: int = 0
    settings: Any = field(default=None)

    def billing_account(self) -> BillingAccount | None:
        self.lookups += 1
        if self.lookup_error is not None:
            raise self.lookup_error
        if self.key is None:
            return None
        return BillingAccount(self.key, self, self.enclosing)  # type: ignore[arg-type]

    def get_cost_info(self, lookback_hours: int = 24) -> CostInfo:
        self.bills += 1
        if self.bill_error is not None:
            raise self.bill_error
        return CostInfo(
            provider_name=self.display_name,
            month_spend_usd=self.month,
            recent_spend_usd=None if self.month is None else self.month / 10,
            recent_period_hours=lookback_hours,
            data_lag_note=None if self.month is not None else "no figure from the API",
        )


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def fresh_caches(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(billed_spend, "time", SimpleNamespace(monotonic=clock.monotonic))
    return clock


def _registry(monkeypatch: pytest.MonkeyPatch, providers: dict[str, _Provider]) -> None:
    """The registry holds one profile per entry, each built into its provider."""
    profiles = tuple(
        SimpleNamespace(id=profile_id, settings=SimpleNamespace(provider_id=profile_id))
        for profile_id in providers
    )
    monkeypatch.setattr(
        billed_spend, "get_settings", lambda: SimpleNamespace(model_profiles=profiles)
    )
    monkeypatch.setattr(
        billed_spend, "provider_for", lambda settings: providers[settings.provider_id]
    )


async def test_profiles_on_one_account_read_its_bill_once(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _Provider(), _Provider()
    _registry(monkeypatch, {"a": first, "b": second})

    billing = await billed_spend.read_billing()

    [account] = billing.accounts
    assert account.profile_ids == ("a", "b")
    assert account.shared
    assert account.billed is not None and account.billed.month_spend_usd == 10.0
    assert first.bills + second.bills == 1
    assert billing.account_of("b") is account


async def test_profiles_on_distinct_accounts_each_read_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = (
        _Provider(key=("stub", "1"), month=10.0),
        _Provider(key=("stub", "2"), month=3.0),
    )
    _registry(monkeypatch, {"a": first, "b": second})

    billing = await billed_spend.read_billing()

    assert [(a.profile_ids, a.billed and a.billed.month_spend_usd) for a in billing.accounts] == [
        (("a",), 10.0),
        (("b",), 3.0),
    ]
    assert not any(account.shared for account in billing.accounts)


async def test_an_account_inside_one_in_use_is_read_as_the_wider_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resource group's profile beside a subscription-wide one in the same
    subscription reads one bill, the subscription's."""
    subscription = _Provider(key=("foundry", "sub"), month=50.0)
    wide_reader = _Provider(month=50.0)
    group = _Provider(
        key=("foundry", "sub", "rg"),
        month=5.0,
        enclosing=BillingAccount(("foundry", "sub"), wide_reader),  # type: ignore[arg-type]
    )
    _registry(monkeypatch, {"grouped": group, "wide": subscription})

    billing = await billed_spend.read_billing()

    [account] = billing.accounts
    assert account.key == ("foundry", "sub")
    assert account.profile_ids == ("grouped", "wide")
    assert account.billed is not None and account.billed.month_spend_usd == 50.0
    assert group.bills == 0


async def test_an_account_inside_one_nobody_uses_is_read_on_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wide_reader = _Provider(month=50.0)
    group = _Provider(
        key=("foundry", "sub", "rg"),
        month=5.0,
        enclosing=BillingAccount(("foundry", "sub"), wide_reader),  # type: ignore[arg-type]
    )
    _registry(monkeypatch, {"grouped": group})

    [account] = (await billed_spend.read_billing()).accounts

    assert account.key == ("foundry", "sub", "rg")
    assert account.billed is not None and account.billed.month_spend_usd == 5.0
    assert wide_reader.bills == 0


async def test_a_profile_without_an_account_is_unbilled(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, {"keyless": _Provider(display_name="AWS Bedrock", key=None)})

    billing = await billed_spend.read_billing()

    assert billing.accounts == ()
    [unbilled] = billing.unbilled
    assert (unbilled.profile_id, unbilled.provider_name) == ("keyless", "AWS Bedrock")
    assert billing.account_of("keyless") is None


async def test_a_failed_account_lookup_is_unbilled_and_looked_up_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _Provider(lookup_error=ProviderError("STS refused the key"))
    _registry(monkeypatch, {"aws": provider})

    for _ in range(2):
        billing = await billed_spend.read_billing()
        [unbilled] = billing.unbilled
        assert "STS refused the key" in unbilled.reason
    assert provider.lookups == 2


@pytest.mark.parametrize(
    "provider",
    [_Provider(bill_error=ProviderError("billing API down")), _Provider(month=None)],
    ids=["raises", "no-figure"],
)
async def test_a_bill_that_cannot_be_read_is_read_again_at_the_next_check(
    monkeypatch: pytest.MonkeyPatch, provider: _Provider
) -> None:
    _registry(monkeypatch, {"a": provider})

    for _ in range(2):
        [account] = (await billed_spend.read_billing()).accounts
        assert account.billed is None
        assert account.error
    assert provider.bills == 2


async def test_a_bill_and_its_account_are_reused_for_10_minutes(
    monkeypatch: pytest.MonkeyPatch, fresh_caches: _Clock
) -> None:
    provider = _Provider()
    _registry(monkeypatch, {"a": provider})

    await billed_spend.read_billing()
    fresh_caches.now += 599
    await billed_spend.read_billing()
    assert (provider.lookups, provider.bills) == (1, 1)

    fresh_caches.now += 2
    await billed_spend.read_billing()
    assert (provider.lookups, provider.bills) == (2, 2)
