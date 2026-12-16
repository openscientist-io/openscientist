"""Authentication routes for OAuth login/logout."""

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID as _UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from openscientist.admin.approvals import auto_approves
from openscientist.admin_settings import current_admin_settings
from openscientist.database.models import Administrator, OAuthAccount, Session, User
from openscientist.settings import get_settings

logger = logging.getLogger(__name__)


def _normalize_email(email: str) -> str:
    """Normalize email for exact matching."""
    return email.strip().lower()


class UnverifiedEmailError(Exception):
    """Raised when a sign-in presents an email the provider has not verified."""


class AccountRejectedError(Exception):
    """Raised when a sign-in reaches an account an admin rejected."""


async def _maybe_bootstrap_admin(
    db: AsyncSession,
    user: User,
    email: str,
    email_verified: bool | None,
    auth_provider: str | None,
) -> bool:
    """Grant bootstrap admin privileges from BOOTSTRAP_ADMIN_EMAILS.

    Returns True if the user is in the allowlist, whether newly granted or
    already admin.
    """
    allowlist = get_settings().auth.bootstrap_admin_emails_set
    if not allowlist:
        return False

    normalized_email = _normalize_email(email)
    if normalized_email not in allowlist:
        return False

    if email_verified is not True:
        logger.warning(
            "Bootstrap admin match denied for %s (provider=%s): email not verified",
            normalized_email,
            auth_provider or "unknown",
        )
        return False

    stmt = select(Administrator).where(Administrator.user_id == user.id)
    result = await db.execute(stmt)
    existing_admin = result.scalar_one_or_none()

    # Bootstrap admins are always approved to start jobs.
    user.mark_approved()

    if existing_admin:
        logger.info(
            "Bootstrap admin matched existing admin user %s (%s)",
            user.id,
            normalized_email,
        )
        return True

    notes = (
        "Auto-granted via BOOTSTRAP_ADMIN_EMAILS during OAuth login "
        f"(provider={auth_provider or 'unknown'})"
    )
    db.add(Administrator(user_id=user.id, notes=notes))
    logger.info("Bootstrap admin granted to user %s (%s)", user.id, normalized_email)
    return True


async def _maybe_auto_approve(user: User, email: str, email_verified: bool | None) -> None:
    """Approve a pending account whose verified email is in an auto-approve
    domain, unless an admin removed its approval or rejected it."""
    if user.is_approved or user.approval_removed_at is not None or user.rejected_at is not None:
        return
    domains = (await current_admin_settings()).auto_approve_email_domains
    if auto_approves(email, email_verified, domains):
        user.mark_approved()
        logger.info("Auto-approved user %s by email domain", user.id)


async def create_or_update_user(
    db: AsyncSession,
    provider: str,
    provider_user_id: str,
    email: str,
    name: str,
    access_token: str,
    refresh_token: str | None = None,
    email_verified: bool | None = None,
    auth_provider: str | None = None,
    email_optional: bool = False,
) -> User:
    """Create or update a user from OAuth data.

    With ``email_optional`` a new identity without a verified email gets an
    account of its own under the provider's placeholder address.

    Raises:
        UnverifiedEmailError: the provider did not verify a required email.
        AccountRejectedError: an admin rejected the account, unless the
            sign-in made it a bootstrap admin.
    """
    # Eager load the user to avoid a lazy load in async
    oauth_stmt = (
        select(OAuthAccount)
        .options(selectinload(OAuthAccount.user))
        .where(
            OAuthAccount.provider == provider,
            OAuthAccount.provider_user_id == provider_user_id,
        )
    )
    oauth_result = await db.execute(oauth_stmt)
    oauth_account = oauth_result.scalar_one_or_none()

    if oauth_account:
        oauth_account.access_token = access_token
        oauth_account.refresh_token = refresh_token
        oauth_account.email = email
        oauth_account.name = name
        await db.flush()
        user = oauth_account.user
        logger.info("Updated OAuth account for user %s (provider=%s)", user.id, provider)
    else:
        # A new identity is linked to an existing user by email only when the
        # provider verified the address, so an unverified one impersonates no one
        if email_verified is True:
            user_stmt = select(User).where(User.email == email)
            existing_user = (await db.execute(user_stmt)).scalar_one_or_none()
        elif email_optional:
            existing_user = None
        else:
            logger.warning(
                "Refused %s sign-in for %s: email not verified by the provider",
                provider,
                provider_user_id,
            )
            raise UnverifiedEmailError(
                f"{provider} did not verify the email address for {provider_user_id}"
            )

        if not existing_user:
            user = User(
                email=email,
                name=name,
            )
            db.add(user)
            await db.flush()  # Get user.id
            logger.info("Created new user: %s (%s)", user.email, user.id)
        else:
            user = existing_user

        oauth_account = OAuthAccount(
            user_id=user.id,
            provider=provider,
            provider_user_id=provider_user_id,
            email=email,
            name=name,
            access_token=access_token,
            refresh_token=refresh_token,
        )
        db.add(oauth_account)
        logger.info("Linked %s OAuth account to user %s", provider, user.id)

    await _maybe_bootstrap_admin(
        db,
        user=user,
        email=email,
        email_verified=email_verified,
        auth_provider=auth_provider or provider,
    )
    await _maybe_auto_approve(user, email=email, email_verified=email_verified)

    await db.commit()
    await db.refresh(user)
    if user.rejected_at is not None:
        logger.info("Refused %s sign-in for rejected user %s", provider, user.id)
        raise AccountRejectedError(f"user {user.id} was rejected by an admin")
    return user


async def create_session(db: AsyncSession, user_id: str) -> tuple[Session, str]:
    """Create a session and return its row and plaintext cookie."""
    admin = await current_admin_settings()
    expires_at = datetime.now(UTC) + timedelta(days=admin.session_duration_days)

    session, token = Session.issue(
        user_id=_UUID(user_id) if isinstance(user_id, str) else user_id,
        expires_at=expires_at,
    )
    db.add(session)
    await db.commit()

    logger.info("Created session for user %s, expires %s", user_id, expires_at)
    return session, token
