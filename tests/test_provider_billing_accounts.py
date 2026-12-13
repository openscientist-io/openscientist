"""The billing account each provider reads its bill from."""

from __future__ import annotations

from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest

from openscientist.providers.bedrock import BedrockProvider
from openscientist.providers.cborg import CborgProvider
from openscientist.providers.foundry import FoundryProvider
from openscientist.providers.vertex import VertexProvider
from openscientist.settings import ProviderSettings
from tests.test_provider_vertex import write_service_account

_FOUNDRY = {
    "anthropic_foundry_resource": "resource",
    "anthropic_foundry_api_key": "foundry-key",
    "azure_subscription_id": "sub-1",
    "azure_tenant_id": "tenant",
    "azure_client_id": "client",
    "azure_client_secret": "secret",
}


def _settings(provider_id: str, **fields: Any) -> ProviderSettings:
    return ProviderSettings.model_construct(provider_id=provider_id, **fields)


class TestFoundry:
    def test_a_profile_without_a_resource_group_bills_its_subscription(self) -> None:
        account = FoundryProvider(_settings("foundry", **_FOUNDRY)).billing_account()
        assert account is not None
        assert account.key == ("foundry", "sub-1")
        assert account.enclosing is None

    def test_a_resource_group_sits_inside_its_subscription(self) -> None:
        settings = _settings("foundry", **_FOUNDRY, azure_resource_group="rg-1")
        account = FoundryProvider(settings).billing_account()
        assert account is not None
        assert account.key == ("foundry", "sub-1", "rg-1")
        assert account.enclosing is not None
        assert account.enclosing.key == ("foundry", "sub-1")
        # The wider account reads the whole subscription.
        assert account.enclosing.provider.settings.azure_resource_group is None
        assert account.provider.settings.azure_resource_group == "rg-1"

    def test_without_the_cost_reader_there_is_no_account(self) -> None:
        settings = _settings("foundry", **{**_FOUNDRY, "azure_client_secret": None})
        assert FoundryProvider(settings).billing_account() is None


class TestVertex:
    def test_the_account_is_the_billing_account_and_project(self, tmp_path) -> None:
        write_service_account(tmp_path / "sa.json")
        settings = _settings(
            "vertex",
            anthropic_vertex_project_id="project-1",
            cloud_ml_region="us-east5",
            google_application_credentials=str(tmp_path / "sa.json"),
            gcp_billing_account_id="0000-AAAA",
        )
        account = VertexProvider(settings).billing_account()
        assert account is not None
        assert account.key == ("vertex", "0000-AAAA", "project-1")


class TestCborg:
    @staticmethod
    def _account(token: str) -> tuple[str, ...]:
        settings = _settings(
            "cborg", anthropic_auth_token=token, anthropic_base_url="https://api.cborg.lbl.gov"
        )
        account = CborgProvider(settings).billing_account()
        assert account is not None
        return account.key

    def test_one_key_is_one_account_and_the_key_stays_out_of_it(self) -> None:
        assert self._account("token-a") == self._account("token-a")
        assert self._account("token-a") != self._account("token-b")
        assert "token-a" not in "".join(self._account("token-a"))


class _FakeAws:
    """boto3.Session stand-in recording the credentials each client uses."""

    def __init__(self, calls: list[tuple[str, str]]) -> None:
        self.calls = calls

    def __call__(self, *, botocore_session: Any) -> _FakeAws:
        self.access_key = botocore_session.get_credentials().access_key
        return self

    def client(self, name: str, **_kwargs: Any) -> _FakeAws:
        self.calls.append((name, self.access_key))
        return self

    def get_caller_identity(self) -> dict[str, str]:
        return {"Account": f"account-of-{self.access_key}"}

    def get_cost_and_usage(self, **_kwargs: Any) -> dict[str, Any]:
        return {"ResultsByTime": [{"Total": {"UnblendedCost": {"Amount": "2.5"}}}]}


class TestBedrock:
    @pytest.fixture
    def aws(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
        calls: list[tuple[str, str]] = []
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AMBIENTAK")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "AMBIENTSK")
        monkeypatch.setattr(boto3, "Session", _FakeAws(calls))
        return calls

    @staticmethod
    def _keyed() -> BedrockProvider:
        return BedrockProvider(
            _settings(
                "bedrock",
                aws_region="us-east-1",
                aws_access_key_id="PROFILEAK",
                aws_secret_access_key="PROFILESK",
            )
        )

    def test_the_account_is_the_one_the_profiles_keys_belong_to(
        self, aws: list[tuple[str, str]]
    ) -> None:
        account = self._keyed().billing_account()
        assert account is not None
        assert account.key == ("bedrock", "account-of-PROFILEAK")
        assert aws == [("sts", "PROFILEAK")]

    def test_the_bill_is_read_with_the_profiles_keys(self, aws: list[tuple[str, str]]) -> None:
        info = self._keyed().get_cost_info()
        assert info.recent_spend_usd == 2.5
        assert aws == [("ce", "PROFILEAK")]

    def test_an_api_key_profile_has_no_account_and_reads_no_bill(
        self, aws: list[tuple[str, str]]
    ) -> None:
        provider = BedrockProvider(
            _settings("bedrock", aws_region="us-east-1", aws_bearer_token_bedrock="bedrock-key")
        )
        assert provider.billing_account() is None
        info = provider.get_cost_info()
        assert info.month_spend_usd is None and info.recent_spend_usd is None
        assert aws == []
