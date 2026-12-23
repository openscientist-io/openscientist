"""Shared API helper utilities."""

from typing import Annotated
from uuid import UUID

from fastapi import HTTPException, Query, status

DEFAULT_PAGE_LIMIT = 100

PageLimit = Annotated[int, Query(ge=1, le=1000, description="Most items to return")]
"""The page size a list endpoint takes, defaulting to ``DEFAULT_PAGE_LIMIT``."""

PageOffset = Annotated[int, Query(ge=0, description="Number of items to skip")]


def parse_uuid(value: str, field_name: str) -> UUID:
    """Parse a UUID string and raise an HTTP 400 for invalid values."""
    try:
        return UUID(value)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {field_name} format",
        ) from e
