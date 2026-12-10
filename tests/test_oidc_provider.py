"""The OpenID Connect provider maps a Keycloak-style ID token to the user it signs in."""

from collections.abc import Mapping

import pytest

from openscientist.auth.providers.oidc import OidcProvider


class UserinfoEndpoint:
    """The issuer's userinfo endpoint, answering with fixed claims."""

    def __init__(self, claims: Mapping[str, object]) -> None:
        self.claims = claims
        self.calls = 0

    async def userinfo(self, *, token: Mapping[str, object]) -> Mapping[str, object]:
        self.calls += 1
        return self.claims


ISSUER = "https://sso.lab.example/realms/science"


def _token(iss: str = ISSUER, **claims: object) -> dict[str, object]:
    return {"access_token": "kc-access", "userinfo": {"iss": iss, "sub": "f3c9-kc-uuid", **claims}}


@pytest.mark.asyncio
async def test_a_verified_id_token_email_signs_in_without_the_userinfo_endpoint() -> None:
    endpoint = UserinfoEndpoint({})
    result = await OidcProvider.get_user_info(
        _token(email="ada@lab.example", email_verified=True, name="Ada Lovelace"), endpoint
    )

    assert result == {
        "provider_user_id": f"{ISSUER} f3c9-kc-uuid",
        "email": "ada@lab.example",
        "name": "Ada Lovelace",
        "email_verified": True,
    }
    assert endpoint.calls == 0


@pytest.mark.asyncio
async def test_the_same_subject_from_another_issuer_is_another_identity() -> None:
    first = await OidcProvider.get_user_info(
        _token(email="alice@old.example", email_verified=True), UserinfoEndpoint({})
    )
    second = await OidcProvider.get_user_info(
        _token(iss="https://sso.other.example", email="mallory@new.example", email_verified=True),
        UserinfoEndpoint({}),
    )

    assert first["provider_user_id"] != second["provider_user_id"]


@pytest.mark.asyncio
async def test_the_name_falls_back_to_the_username_then_the_email() -> None:
    endpoint = UserinfoEndpoint({})
    with_username = await OidcProvider.get_user_info(
        _token(email="ada@lab.example", email_verified=True, preferred_username="ada"), endpoint
    )
    without_username = await OidcProvider.get_user_info(
        _token(email="ada@lab.example", email_verified=True), endpoint
    )

    assert with_username["name"] == "ada"
    assert without_username["name"] == "ada@lab.example"


@pytest.mark.asyncio
async def test_an_unverified_email_is_reported_unverified() -> None:
    result = await OidcProvider.get_user_info(
        _token(email="ada@lab.example", email_verified=False), UserinfoEndpoint({})
    )

    assert result["email"] == "ada@lab.example"
    assert result["email_verified"] is False


@pytest.mark.asyncio
async def test_an_id_token_without_email_takes_it_from_the_userinfo_endpoint() -> None:
    endpoint = UserinfoEndpoint(
        {"sub": "f3c9-kc-uuid", "email": "ada@lab.example", "email_verified": True}
    )
    result = await OidcProvider.get_user_info(_token(name="Ada Lovelace"), endpoint)

    assert result["email"] == "ada@lab.example"
    assert result["email_verified"] is True
    assert result["name"] == "Ada Lovelace"
    assert endpoint.calls == 1


@pytest.mark.asyncio
async def test_userinfo_for_another_subject_is_refused() -> None:
    endpoint = UserinfoEndpoint(
        {"sub": "someone-else", "email": "eve@lab.example", "email_verified": True}
    )
    with pytest.raises(ValueError, match="subject"):
        await OidcProvider.get_user_info(_token(), endpoint)


@pytest.mark.asyncio
async def test_no_email_anywhere_gets_an_unverified_placeholder() -> None:
    endpoint = UserinfoEndpoint({"sub": "f3c9-kc-uuid"})
    result = await OidcProvider.get_user_info(_token(), endpoint)

    assert result["email"] == "f3c9-kc-uuid@oidc.invalid"
    assert result["email_verified"] is False


@pytest.mark.asyncio
async def test_a_token_without_a_validated_id_token_is_refused() -> None:
    with pytest.raises(ValueError, match="ID token"):
        await OidcProvider.get_user_info({"access_token": "kc-access"}, UserinfoEndpoint({}))
