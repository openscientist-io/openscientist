"""The Python in the built-in skills follows the job prompt's figure and path rules."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

BUILTIN_SKILLS_DIR = Path(__file__).parent.parent / "skills"
PYTHON_BLOCK = re.compile(r"```python\n(.*?)```", re.DOTALL)
FORBIDDEN_CALLS = {"savefig", "tight_layout", "close"}
FILE_READERS = {"open", "read_csv", "read_table", "read_excel", "read_parquet", "read_h5ad"}
COLOUR_KEYWORDS = {"c", "color", "colors", "facecolor", "edgecolor"}


def _python_blocks() -> list[object]:
    return [
        pytest.param(block, id=f"{path.relative_to(BUILTIN_SKILLS_DIR)}:{number}")
        for path in sorted(BUILTIN_SKILLS_DIR.rglob("*.md"))
        for number, block in enumerate(PYTHON_BLOCK.findall(path.read_text()), 1)
    ]


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _violations(block: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(block)):
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node)
        if name in FORBIDDEN_CALLS:
            found.append(f"calls {name}")
        if (
            name in FILE_READERS
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.append(f"reads the typed path {node.args[0].value!r}")
        for keyword in node.keywords:
            if (
                keyword.arg in COLOUR_KEYWORDS
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
                and not re.fullmatch(r"C\d", keyword.value.value)
            ):
                found.append(f"names the colour {keyword.value.value!r}")
    return found


@pytest.mark.parametrize("block", _python_blocks())
def test_skill_code_follows_the_figure_and_path_rules(block: str) -> None:
    assert _violations(block) == []
