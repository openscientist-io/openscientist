"""The providers' billed spend, read once per billing account however many
model profiles share it."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from openscientist.providers import provider_for
from openscientist.providers.base import BillingAccount, CostInfo
from openscientist.settings import get_settings

logger = logging.getLogger(__name__)

#: An account and its bill stay fresh for this long. The ledger is read live.
BILLING_TTL_SECONDS = 600


@dataclass(frozen=True)
class AccountBill:
    """One account's bill and the registry profiles on it. ``billed`` is None
    while the bill could not be read, with ``error`` saying why."""

    key: tuple[str, ...]
    provider_name: str
    profile_ids: tuple[str, ...]
    billed: CostInfo | None
    error: str | None = None

    @property
    def shared(self) -> bool:
        return len(self.profile_ids) > 1


@dataclass(frozen=True)
class UnbilledProfile:
    """A registry profile no bill reports on, and why."""

    profile_id: str
    provider_name: str
    reason: str


@dataclass(frozen=True)
class Billing:
    """The bills of the registry's profiles, one per distinct account."""

    accounts: tuple[AccountBill, ...] = ()
    unbilled: tuple[UnbilledProfile, ...] = ()

    def account_of(self, profile_id: str) -> AccountBill | None:
        return next(
            (account for account in self.accounts if profile_id in account.profile_ids), None
        )


#: Each profile's account and when it was looked up, None for a profile without one.
_accounts: dict[str, tuple[BillingAccount | None, float]] = {}
#: Each account's bill and when it was read.
_bills: dict[tuple[str, ...], tuple[CostInfo, float]] = {}


async def read_billing() -> Billing:
    """Every registry profile's account and each account's bill. An account
    inside a wider one another profile is on is read as the wider one. A
    failed lookup or read is retried at the next call, so it is never cached."""
    now = time.monotonic()
    resolved: list[tuple[str, BillingAccount, str]] = []
    unbilled: list[UnbilledProfile] = []
    for profile in get_settings().model_profiles:
        provider_name = profile.settings.provider_id
        try:
            provider = provider_for(profile.settings)
            provider_name = provider.display_name
            account = await _account(profile.id, provider.billing_account, now)
        except Exception as e:
            logger.warning(
                "Could not identify the billing account of profile %s: %s", profile.id, e
            )
            unbilled.append(
                UnbilledProfile(
                    profile.id, provider_name, f"Could not identify its billing account: {e}"
                )
            )
            continue
        if account is None:
            unbilled.append(
                UnbilledProfile(
                    profile.id,
                    provider_name,
                    "No bill is read for it, so its spend is the ledger's.",
                )
            )
            continue
        resolved.append((profile.id, account, provider_name))

    in_use = {account.key for _, account, _ in resolved}
    groups: dict[tuple[str, ...], tuple[BillingAccount, str, list[str]]] = {}
    for profile_id, account, provider_name in resolved:
        if account.enclosing is not None and account.enclosing.key in in_use:
            account = account.enclosing
        groups.setdefault(account.key, (account, provider_name, []))[2].append(profile_id)
    return Billing(
        tuple(
            [
                await _bill(account, provider_name, tuple(profile_ids), now)
                for account, provider_name, profile_ids in groups.values()
            ]
        ),
        tuple(unbilled),
    )


async def _account(
    profile_id: str, lookup: Callable[[], BillingAccount | None], now: float
) -> BillingAccount | None:
    cached = _accounts.get(profile_id)
    if cached is not None and now - cached[1] < BILLING_TTL_SECONDS:
        return cached[0]
    account = await asyncio.to_thread(lookup)
    _accounts[profile_id] = (account, now)
    return account


async def _bill(
    account: BillingAccount, provider_name: str, profile_ids: tuple[str, ...], now: float
) -> AccountBill:
    cached = _bills.get(account.key)
    if cached is not None and now - cached[1] < BILLING_TTL_SECONDS:
        return AccountBill(account.key, cached[0].provider_name, profile_ids, cached[0])
    try:
        info = await asyncio.to_thread(account.provider.get_cost_info)
    except Exception as e:
        logger.warning("Could not read the bill of %s, counting the ledger: %s", provider_name, e)
        return AccountBill(account.key, provider_name, profile_ids, None, str(e))
    if info.month_spend_usd is None and info.recent_spend_usd is None:
        return AccountBill(
            account.key,
            info.provider_name,
            profile_ids,
            None,
            info.data_lag_note or "The provider reported no spend figure.",
        )
    _bills[account.key] = (info, now)
    return AccountBill(account.key, info.provider_name, profile_ids, info)
