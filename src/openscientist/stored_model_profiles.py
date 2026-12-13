"""Load the model profiles an admin created in the admin page into the registry."""

import json

from sqlalchemy import select

from openscientist.database.crypto import EncryptionError, decrypt
from openscientist.database.models.admin_settings import AdminModelProfile
from openscientist.database.session import get_admin_session
from openscientist.settings import (
    ModelProfile,
    declared_model_profile,
    get_settings,
    set_stored_model_profiles,
)

#: Why the deployment refuses every stored profile.
FLOOR_REASON = "Profiles created here are locked by OPENSCIENTIST_ADMIN_MODEL_PROFILES=false."

_unavailable: dict[str, str] = {}


class ModelProfileIdConflictError(RuntimeError):
    """A stored profile holds an id the operator also declares."""


def unavailable_stored_profiles() -> dict[str, str]:
    """Each stored profile the registry does not hold, with the reason."""
    return dict(_unavailable)


def _stored_profile(row: AdminModelProfile) -> ModelProfile:
    """The profile ``row`` stores, validated like a profiles file table."""
    try:
        values = json.loads(decrypt(row.values_ciphertext))
    except EncryptionError:
        raise ValueError(
            "Its credentials cannot be decrypted with this OPENSCIENTIST_SECRET_KEY."
        ) from None
    table = {**values, "label": row.label, "models": list(row.models)}
    return declared_model_profile("stored profile", row.id, table, source="admin")


async def load_stored_model_profiles() -> None:
    """Load every stored profile into the registry after the operator's.

    A profile that cannot be decrypted or validated stays out with its reason,
    and with OPENSCIENTIST_ADMIN_MODEL_PROFILES=false every one does.

    Raises:
        ModelProfileIdConflictError: A stored profile holds an id the operator declares.
    """
    settings = get_settings()
    async with get_admin_session() as session:
        rows = (
            (
                await session.execute(
                    select(AdminModelProfile).order_by(AdminModelProfile.created_at)
                )
            )
            .scalars()
            .all()
        )
    operator_ids = {profile.id for profile in settings.model_profiles}
    if conflicts := sorted(row.id for row in rows if row.id in operator_ids):
        raise ModelProfileIdConflictError(
            f"Model profile {', '.join(conflicts)} is declared by the operator and stored in "
            "the admin page. Rename the operator's profile, or delete the stored one."
        )
    profiles: list[ModelProfile] = []
    unavailable: dict[str, str] = {}
    for row in rows:
        if not settings.admin_model_profiles:
            unavailable[row.id] = FLOOR_REASON
            continue
        try:
            profiles.append(_stored_profile(row))
        except ValueError as error:
            unavailable[row.id] = str(error)
    set_stored_model_profiles(tuple(profiles))
    global _unavailable  # noqa: PLW0603
    _unavailable = unavailable
