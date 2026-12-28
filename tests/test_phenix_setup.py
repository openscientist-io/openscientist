"""Tests for phenix_setup module."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from openscientist import settings as settings_module
from openscientist.phenix_setup import PhenixConfigError, setup_phenix_env
from openscientist.settings import TOOLS_ENV, clear_settings_cache


@pytest.fixture
def tools_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A tools mount the launcher lists ``phenix`` in, without an install yet."""
    monkeypatch.setattr(settings_module, "TOOLS_MOUNT", str(tmp_path))
    monkeypatch.setenv(TOOLS_ENV, "other,phenix")
    clear_settings_cache()
    yield tmp_path
    clear_settings_cache()


def _install(tools_mount: Path) -> Path:
    phenix = tools_mount / "phenix"
    (phenix / "bin").mkdir(parents=True)
    (phenix / "bin" / "phenix.about").write_text("phenix 2.x")
    return phenix


class TestSetupPhenixEnv:
    """Tests for Phenix 2.x environment setup."""

    def test_phenix_not_offered_returns_none(self, tools_mount: Path, monkeypatch):
        _install(tools_mount)
        monkeypatch.setenv(TOOLS_ENV, "other")
        clear_settings_cache()
        assert setup_phenix_env() is None

    def test_missing_phenix_about_returns_none(self, tools_mount: Path):
        """Install without bin/phenix.about is treated as not-a-Phenix-2.x install."""
        (tools_mount / "phenix" / "bin").mkdir(parents=True)
        assert setup_phenix_env() is None

    def test_missing_phenix_about_raises_with_flag(self, tools_mount: Path):
        (tools_mount / "phenix" / "bin").mkdir(parents=True)
        with pytest.raises(PhenixConfigError) as exc_info:
            setup_phenix_env(raise_on_error=True)
        assert "phenix.about" in str(exc_info.value)

    def test_valid_2x_install_sets_path_and_prefix(self, tools_mount: Path):
        phenix = _install(tools_mount)
        env = setup_phenix_env()
        assert env is not None
        assert env["PATH"].startswith(f"{phenix}/bin:")
        assert env["PHENIX"] == str(phenix)
        assert env["PHENIX_PREFIX"] == str(phenix)

    def test_job_id_is_stripped_from_env(self, tools_mount: Path, monkeypatch):
        """JOB_ID must not leak into Phenix env (Phenix SGE utils parse it as int)."""
        _install(tools_mount)
        monkeypatch.setenv("JOB_ID", "abc-uuid")
        env = setup_phenix_env()
        assert env is not None
        assert "JOB_ID" not in env

    def test_empty_path_does_not_add_trailing_colon(self, tools_mount: Path, monkeypatch):
        """Empty PATH must not yield 'bin_dir:' (trailing colon implies CWD in PATH)."""
        phenix = _install(tools_mount)
        monkeypatch.setenv("PATH", "")
        env = setup_phenix_env()
        assert env is not None
        assert env["PATH"] == f"{phenix}/bin"
