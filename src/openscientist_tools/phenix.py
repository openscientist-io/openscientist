"""Standalone Phenix structural biology tools (`run_phenix_tool`,
`compare_structures`, `parse_alphafold_confidence`).

All three register only when `_phenix_installed()` is true. The function
bodies are defined unconditionally so tests can import and call them
regardless of the env state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from openscientist.knowledge_state import KnowledgeState
from openscientist.phenix_setup import setup_phenix_env
from openscientist.settings import phenix_installation_ok
from openscientist_tools.job_paths import OutsideJobDirError, resolve_job_file
from openscientist_tools.server import mcp
from openscientist_tools.state import STATE

logger = logging.getLogger(__name__)

#: Programs `run_phenix_tool` may start. Phenix's `bin/` also holds interpreters and
#: shells such as `phenix.python` and `phenix.bash`, so a name prefix is not enough.
PERMITTED_PHENIX_TOOLS = frozenset(
    """
    phenix.analyze_alt_conf phenix.aquaref phenix.assign_sequence phenix.auto_sharpen
    phenix.autobuild phenix.b_factor_statistics phenix.cablam phenix.cablam_validate
    phenix.cbetadev phenix.chain_comparison phenix.cif_as_mtz phenix.cif_as_pdb
    phenix.clashscore phenix.clashscore2 phenix.comparama phenix.create_alt_conf
    phenix.dock_in_map phenix.dock_predicted_model phenix.dynamics phenix.elbow
    phenix.emringer phenix.ensembler phenix.fetch_pdb phenix.find_all_ligands
    phenix.find_helices_strands phenix.find_ncs phenix.find_peaks_holes
    phenix.find_reference phenix.fit_h phenix.fit_loops phenix.french_wilson
    phenix.geometry_minimization phenix.hbond phenix.holton_geometry_validation
    phenix.ligand_identification phenix.ligandfit phenix.local_resolution phenix.magref
    phenix.map_box phenix.map_correlations phenix.map_model_cc phenix.map_sharpening
    phenix.map_to_model phenix.maps phenix.merge_models_as_alt_conf
    phenix.merging_statistics phenix.model_model_distances phenix.model_statistics
    phenix.model_vs_data phenix.molprobity phenix.mopac phenix.mr_model_preparation
    phenix.mtriage phenix.mtz.dump phenix.mtz_as_cif phenix.omegalyze phenix.pdb_as_cif
    phenix.pdb_atom_selection phenix.pdb_interpretation phenix.pdbtools phenix.phaser
    phenix.print_sequence phenix.probe phenix.process_predicted_model phenix.ramalyze
    phenix.ready_set phenix.real_space_refine phenix.reduce phenix.reduce_cryoem_resolution
    phenix.refine phenix.rocket phenix.rotalyze phenix.sculptor
    phenix.secondary_structure_restraints phenix.segment_and_split_map
    phenix.structure_comparison phenix.superpose_and_morph phenix.superpose_models
    phenix.superpose_pdbs phenix.table_one phenix.undowser2_validation
    phenix.undowser_validation phenix.validation_cryoem phenix.xtriage
    """.split()
)


def _resolve_phenix_file(filename: str) -> Path:
    """Resolve job-relative paths, with bare filenames rooted in ``data/``."""
    path = Path(filename)
    if not filename or path.name in ("", ".", "..") or path.name.startswith("-"):
        raise OutsideJobDirError(filename)
    if not path.is_absolute():
        root = STATE.job_dir / "data" if filename == path.name else STATE.job_dir
        path = root / path
    return resolve_job_file(path, STATE.job_dir)


def _resolve_phenix_file_paths(input_files: list[str]) -> tuple[list[str], str | None]:
    """Resolve regular files inside the job directory."""
    resolved_files: list[str] = []
    for filename in input_files:
        try:
            file_path = _resolve_phenix_file(filename)
        except (OutsideJobDirError, OSError):
            return [], f"❌ File not readable inside the job directory ({filename})"
        if not file_path.exists():
            return [], f"❌ Error: File not found: {filename}"
        resolved_files.append(str(file_path))
    return resolved_files, None


def _build_phenix_command(
    tool_name: str, resolved_files: list[str], arguments: dict[str, object] | None
) -> list[str]:
    """Build Phenix CLI command line."""
    cmd = [tool_name, *resolved_files]
    if arguments:
        for key, value in arguments.items():
            cmd.append(f"{key}={value}")
    return cmd


def _format_phenix_output(
    tool_name: str,
    input_files: list[str],
    description: str,
    result: subprocess.CompletedProcess[str],
) -> str:
    """Format CLI execution output for the agent."""
    output_parts: list[str] = []
    if description:
        output_parts.append(f"=== {description} ===\n")
    output_parts.append(f"Command: {' '.join([tool_name, *input_files])}\n")
    output_parts.append(f"\n{result.stdout}")
    if result.stderr:
        output_parts.append(f"\n⚠️  Errors/Warnings:\n{result.stderr}")
    if result.returncode != 0:
        output_parts.append(f"\n❌ Tool exited with code {result.returncode}")
    return "".join(output_parts)


async def _log_phenix_execution(
    tool_name: str,
    input_files: list[str],
    description: str,
    success: bool,
) -> None:
    """Record Phenix tool execution in knowledge state."""
    ks = await KnowledgeState.load_from_database(STATE.job_id)
    ks.log_analysis(
        action="run_phenix_tool",
        tool_name=tool_name,
        input_files=input_files,
        description=description,
        success=success,
    )
    await ks.save_to_database(STATE.job_id)


async def _run_phenix_tool_impl(
    tool_name: str,
    input_files: list[str],
    arguments: dict[str, object] | None = None,
    description: str = "",
) -> str:
    """Execute a Phenix command-line tool."""
    if tool_name not in PERMITTED_PHENIX_TOOLS:
        permitted = ", ".join(sorted(PERMITTED_PHENIX_TOOLS))
        return f"❌ Error: '{tool_name}' is not a permitted Phenix tool. Permitted: {permitted}"

    phenix_env = setup_phenix_env()
    if not phenix_env:
        return "❌ Error: PHENIX_PATH not configured."

    resolved_files, err = _resolve_phenix_file_paths(input_files)
    if err:
        return err

    cmd = _build_phenix_command(tool_name, resolved_files, arguments)
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            cmd,
            env=phenix_env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"❌ Error: {tool_name} timed out after 5 minutes"
    except FileNotFoundError:
        return f"❌ Error: Tool '{tool_name}' not found. Check PHENIX_PATH."
    except (OSError, subprocess.SubprocessError) as e:
        return f"❌ Error running {tool_name}: {e}"

    await _log_phenix_execution(
        tool_name=tool_name,
        input_files=input_files,
        description=description,
        success=(result.returncode == 0),
    )
    return _format_phenix_output(tool_name, input_files, description, result)


def _extract_ca_confidence(pdb_path: Path) -> tuple[list[int], list[float]]:
    """Extract residue numbers and CA atom pLDDT values from a PDB file."""
    residues: list[int] = []
    plddts: list[float] = []
    with open(pdb_path, encoding="utf-8") as file_obj:
        for line in file_obj:
            if line.startswith("ATOM") and line[12:16].strip() == "CA":
                residues.append(int(line[22:26].strip()))
                plddts.append(float(line[60:66].strip()))
    return residues, plddts


def _find_low_confidence_regions(
    residues: list[int], plddts: list[float], threshold: float = 70.0
) -> list[str]:
    """Return residue ranges where confidence drops below threshold."""
    regions: list[str] = []
    region_start: int | None = None
    previous_residue: int | None = None

    for residue, plddt in zip(residues, plddts, strict=False):
        if plddt < threshold:
            if region_start is None:
                region_start = residue
            previous_residue = residue
            continue
        if region_start is not None and previous_residue is not None:
            regions.append(f"{region_start}-{previous_residue}")
            region_start = None
            previous_residue = None

    if region_start is not None and previous_residue is not None:
        regions.append(f"{region_start}-{previous_residue}")
    return regions


def _load_pae_entry_count(pae_path: Path) -> int | None:
    """Return PAE payload size when JSON exists and parses."""
    if not pae_path.exists():
        return None
    with open(pae_path, encoding="utf-8") as file_obj:
        pae_data = json.load(file_obj)
    if isinstance(pae_data, dict):
        return len(pae_data)
    if isinstance(pae_data, list):
        return len(pae_data)
    return 1


async def run_phenix_tool(
    tool_name: str,
    input_files: list[str],
    arguments: dict[str, Any] | None = None,
    description: str = "",
) -> str:
    """Execute a Phenix command-line tool.

    Available tools include:
    - phenix.superpose_pdbs: Align and compare two structures
    - phenix.clashscore: Detect steric clashes
    - phenix.cablam: Validate backbone geometry

    Args:
        tool_name: Name of Phenix tool (e.g., "phenix.clashscore")
        input_files: Job-relative PDB/mmCIF paths, or bare names inside ``data/``.
        arguments: Optional dict of command-line arguments
        description: What you're investigating

    Returns:
        Tool output (stdout/stderr, parsed results if available)
    """
    return await _run_phenix_tool_impl(
        tool_name=tool_name,
        input_files=input_files,
        arguments=arguments,
        description=description,
    )


async def compare_structures(
    experimental_pdb: str, predicted_pdb: str, description: str = ""
) -> str:
    """Compare experimental and predicted protein structures using Phenix.

    Args:
        experimental_pdb: Job-relative structure path, or a bare name inside ``data/``.
        predicted_pdb: Job-relative structure path, or a bare name inside ``data/``.
        description: What you're investigating

    Returns:
        Alignment results with RMSD values and statistics
    """
    desc = description or "Comparing experimental and predicted structures"
    result = await _run_phenix_tool_impl(
        tool_name="phenix.superpose_pdbs",
        input_files=[experimental_pdb, predicted_pdb],
        description=desc,
    )
    if "RMSD" in result or "rms" in result.lower():
        result += "\n\n💡 Interpretation hints:"
        result += "\n  - RMSD < 1.0 Å: Excellent agreement"
        result += "\n  - RMSD 1-2 Å: Good agreement, minor differences"
        result += "\n  - RMSD 2-4 Å: Moderate differences"
        result += "\n  - RMSD > 4 Å: Significant differences"
    return result


def parse_alphafold_confidence(alphafold_pdb: str, pae_json: str | None = None) -> str:
    """Extract AlphaFold confidence metrics (pLDDT) from a PDB file.

    Args:
        alphafold_pdb: Job-relative PDB path, or a bare name inside ``data/``.
        pae_json: Optional job-relative PAE path, or a bare name inside ``data/``.

    Returns:
        Per-residue confidence scores and summary statistics
    """
    try:
        pdb_path = _resolve_phenix_file(alphafold_pdb)
    except (OutsideJobDirError, OSError):
        return f"❌ File not readable inside the job directory ({alphafold_pdb})"

    if not pdb_path.exists():
        return f"❌ Error: File not found: {alphafold_pdb}"

    try:
        residues, plddts = _extract_ca_confidence(pdb_path)
    except (OSError, ValueError) as e:
        return f"❌ Error parsing AlphaFold file: {e}"

    if not plddts:
        return "❌ Error: No CA atoms found in PDB file"

    avg_plddt = sum(plddts) / len(plddts)
    min_plddt = min(plddts)
    max_plddt = max(plddts)
    low_conf_regions = _find_low_confidence_regions(residues, plddts)

    pct_high = sum(1 for value in plddts if value >= 90) / len(plddts) * 100
    pct_confident = sum(1 for value in plddts if value >= 70) / len(plddts) * 100

    output = [
        f"AlphaFold Confidence Analysis: {alphafold_pdb}",
        f"\nResidues analyzed: {len(plddts)}",
        f"Average pLDDT: {avg_plddt:.1f}",
        f"Min pLDDT: {min_plddt:.1f}",
        f"Max pLDDT: {max_plddt:.1f}",
        f"\nHigh confidence (>90): {pct_high:.1f}%",
        f"Confident (>70): {pct_confident:.1f}%",
    ]

    if low_conf_regions:
        output.append(f"\nLow confidence regions (<70): {', '.join(low_conf_regions)}")
    else:
        output.append("\n✅ No low confidence regions detected")

    if pae_json:
        try:
            pae_path = _resolve_phenix_file(pae_json)
        except (OutsideJobDirError, OSError):
            return f"❌ File not readable inside the job directory ({pae_json})"
        try:
            pae_count = _load_pae_entry_count(pae_path)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            return f"❌ Error parsing AlphaFold file: {e}"
        if pae_count is not None:
            output.append(f"\nPAE data loaded: {pae_count} entries")

    return "\n".join(output)


def _phenix_installed() -> bool:
    """Probe PHENIX_PATH directly, since `get_settings()` fails at import without `DATABASE_URL`."""
    phenix_path = os.environ.get("PHENIX_PATH")
    if not phenix_path:
        return False
    return phenix_installation_ok(phenix_path)


if _phenix_installed():
    mcp.tool()(run_phenix_tool)
    mcp.tool()(compare_structures)
    mcp.tool()(parse_alphafold_confidence)
