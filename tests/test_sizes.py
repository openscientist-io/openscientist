"""Byte counts as the web pages show them."""

from __future__ import annotations

import pytest

from openscientist.sizes import format_size


@pytest.mark.parametrize(
    ("size_bytes", "shown"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KB"),
        (1024**2 - 1, "1.0 MB"),
        (4_200_000, "4.0 MB"),
        (1000 * 1024**2, "1000.0 MB"),
        (int(6.5 * 1024**3), "6.5 GB"),
        (1200 * 1024**3, "1.2 TB"),
        (5000 * 1024**4, "5000.0 TB"),
    ],
)
def test_a_size_shows_in_the_largest_unit_that_keeps_it_at_least_one(
    size_bytes: int, shown: str
) -> None:
    """Units step by 1024, as the per-file upload limit in MB does."""
    assert format_size(size_bytes) == shown
