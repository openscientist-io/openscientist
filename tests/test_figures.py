"""Tests for the report figure inventory and its prompt."""

import json
from pathlib import Path

from openscientist.report.figures import (
    FigureCard,
    build_figure_inventory,
    format_figure_inventory_prompt,
)


def _plot(provenance: Path, stem: str, metadata: object) -> None:
    (provenance / f"{stem}.png").write_bytes(b"png")
    (provenance / f"{stem}.json").write_text(json.dumps(metadata), encoding="utf-8")


def test_inventory_reads_only_well_typed_metadata_from_agent_written_files(
    tmp_path: Path,
) -> None:
    """The agent can write any JSON next to a plot, so a value of the wrong type
    is dropped instead of reaching the sort or the prompt."""
    provenance = tmp_path / "provenance"
    provenance.mkdir()
    _plot(provenance, "plot_1", {"iteration": 2, "description": "Fold changes"})
    _plot(provenance, "agent_a", {"iteration": "1", "description": "Agent plot"})
    _plot(
        provenance,
        "agent_b",
        {"iteration": "final", "description": ["not", "text"], "finding_ids": "F1"},
    )
    _plot(provenance, "agent_c", {"iteration": True, "finding_ids": ["F2", 3]})

    cards = build_figure_inventory(tmp_path)

    assert [(card.filename, card.iteration) for card in cards] == [
        ("agent_a.png", 1),
        ("plot_1.png", 2),
        ("agent_b.png", None),
        ("agent_c.png", None),
    ]
    assert [card.description for card in cards] == ["Agent plot", "Fold changes", "", ""]
    assert [card.finding_ids for card in cards] == [[], [], [], []]
    assert "(iteration 1)" in format_figure_inventory_prompt(cards)


def test_a_plot_without_metadata_is_titled_after_its_file(tmp_path: Path) -> None:
    provenance = tmp_path / "provenance"
    provenance.mkdir()
    (provenance / "pca_of_RNA.png").write_bytes(b"png")

    [card] = build_figure_inventory(tmp_path)

    assert card.description == "Pca of RNA"


def test_empty_inventory_is_blank() -> None:
    assert format_figure_inventory_prompt([]) == ""


def test_inventory_mandates_embedding() -> None:
    """The report model must be told embedding is required, not optional, so it
    does not leave generated figures orphaned out of the report."""
    card = FigureCard(
        figure_id="fig1",
        filename="plot_1.png",
        path=Path("/tmp/plot_1.png"),
        iteration=1,
        description="Top 5 metabolite fold changes",
        finding_ids=["F1"],
    )
    prompt = format_figure_inventory_prompt([card])
    assert "MUST embed" in prompt
    assert "may embed" not in prompt
    assert "incomplete" in prompt
    assert "plot_1.png" in prompt
    # The prompt shows the embed placeholder id, without pinning its example sentence
    assert "{{figure:filename.png|caption=" in prompt


def test_inventory_lets_the_report_leave_out_an_unreadable_figure() -> None:
    card = FigureCard(figure_id="p", filename="plot_1.png", path=Path("/tmp/plot_1.png"))
    prompt = format_figure_inventory_prompt([card])
    assert ".figure_views/" in prompt
    assert "Leave out a figure" in prompt
