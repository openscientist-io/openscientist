"""Two migrations written from the same parent each pass on their own branch,
but once both are merged ``alembic upgrade head`` refuses to run."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

_ROOT = Path(__file__).parent.parent


def test_migrations_have_a_single_head() -> None:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "src/openscientist/database/migrations"))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, (
        f"Alembic has {len(heads)} heads {sorted(heads)}, point one down_revision at the other"
    )
