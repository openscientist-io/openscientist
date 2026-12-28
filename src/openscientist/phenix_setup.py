"""Phenix environment setup for structural biology tools."""

import os
import sys
from typing import Any

from openscientist.settings import get_settings, phenix_installation_ok


class PhenixConfigError(ValueError):
    """Raised when Phenix configuration is invalid."""


def setup_phenix_env(*, raise_on_error: bool = False) -> dict[str, Any] | None:
    """
    Build an environment dict for invoking Phenix 2.x tools.

    Phenix 2.x dispatchers in ``bin/`` are self-relocating via
    ``shellrealpath $0``, so we only need to put ``bin/`` on PATH and set
    ``PHENIX`` / ``PHENIX_PREFIX`` (required by tools like ``phenix.list``).

    Args:
        raise_on_error: If True, raise PhenixConfigError when the launcher
                       mounted Phenix but it is no Phenix 2.x install.
                       If False (default), print a warning and return None.

    Returns:
        dict: Environment variables with Phenix paths, or None when the
        launcher did not mount Phenix or the install is invalid.

    Raises:
        PhenixConfigError: If raise_on_error=True and the install is invalid.
    """
    phenix_path = get_settings().phenix.phenix_path
    if phenix_path is None:
        return None

    if not phenix_installation_ok(phenix_path):
        msg = (
            f"Phenix installation at {phenix_path} is missing bin/phenix.about. "
            f"Expected a Phenix 2.x install layout."
        )
        if raise_on_error:
            raise PhenixConfigError(msg)
        print(f"Warning: {msg}", file=sys.stderr)
        return None

    bin_dir = os.path.join(phenix_path, "bin")
    phenix_env = os.environ.copy()  # env-ok
    existing_path = phenix_env.get("PATH", "")
    phenix_env["PATH"] = f"{bin_dir}:{existing_path}" if existing_path else bin_dir
    phenix_env["PHENIX"] = phenix_path
    phenix_env["PHENIX_PREFIX"] = phenix_path
    # Phenix's SGE queue utilities parse JOB_ID as an int at tool startup and
    # crash when it's a UUID (see libtbx.queuing_system_utils.sge_utils). We
    # set JOB_ID=<uuid> in the agent container, which would otherwise break
    # any phenix.* dispatcher that calls print_programs_start_header (e.g.
    # phenix.superpose_pdbs). Strip it from the env we pass to Phenix.
    phenix_env.pop("JOB_ID", None)
    return phenix_env
