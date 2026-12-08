"""The substring match every table search runs in the database."""

from __future__ import annotations

from sqlalchemy import ColumnElement, SQLColumnExpression


def contains(expression: SQLColumnExpression[str | None], text: str) -> ColumnElement[bool]:
    """Whether ``expression`` holds ``text``, ignoring case. ``%``, ``_`` and
    ``\\`` in ``text`` match themselves, and a trigram index on ``expression``
    serves the match."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return expression.ilike(f"%{escaped}%")
