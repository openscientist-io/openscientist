"""OpenID Connect provider implementation, for Keycloak and any other issuer."""

from collections.abc import Mapping
from typing import Protocol


class UserinfoClient(Protocol):
    """The registered client's call to the issuer's userinfo endpoint."""

    async def userinfo(self, *, token: Mapping[str, object]) -> Mapping[str, object]: ...


class OidcProvider:
    """OpenID Connect provider implementation."""

    @staticmethod
    async def get_user_info(
        token: Mapping[str, object], client: UserinfoClient
    ) -> dict[str, str | bool]:
        """The user an OpenID Connect token signs in.

        authlib leaves the validated ID token claims in ``token["userinfo"]``.
        An issuer that keeps the email out of the ID token serves it from its
        userinfo endpoint."""
        claims = token.get("userinfo")
        if not isinstance(claims, Mapping):
            raise ValueError("No validated ID token in the token response")
        subject = str(claims["sub"])

        if "email" not in claims:
            endpoint_claims = await client.userinfo(token=token)
            if endpoint_claims.get("sub") != subject:
                raise ValueError("The userinfo endpoint answered for another subject")
            claims = {**endpoint_claims, **claims}

        email = claims.get("email")
        if isinstance(email, str) and email:
            email_verified = claims.get("email_verified") is True
        else:
            email = f"{subject}@oidc.invalid"
            email_verified = False

        name = claims.get("name") or claims.get("preferred_username") or email
        return {
            "provider_user_id": f"{claims['iss']} {subject}",
            "email": email,
            "name": str(name),
            "email_verified": email_verified,
        }
