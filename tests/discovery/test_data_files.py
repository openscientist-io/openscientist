"""The job's uploads as the discovery agent receives them, read from a real database."""

from __future__ import annotations

from uuid import UUID, uuid4

from openscientist.database.models import JobDataFile
from openscientist.orchestrator.discovery import _load_runtime_context
from tests.discovery.conftest import DiscoveryRun, committed


async def test_uploads_saved_together_keep_their_id_order(run: DiscoveryRun) -> None:
    """Uploads saved in one transaction share one timestamp, so their ids decide
    which is first and becomes the primary data file, whatever order the rows
    were written in."""
    first_id, second_id = sorted([uuid4(), uuid4()])
    async with committed(run.engine) as session:
        for row_id, name in [(second_id, "counts.tsv"), (first_id, "cohort.csv")]:
            session.add(
                JobDataFile(
                    id=row_id,
                    job_id=UUID(run.job_id),
                    filename=name,
                    file_path=f"data/{name}",
                    file_type=name.rsplit(".", 1)[1],
                    file_size=1,
                )
            )
            await session.flush()
        await session.commit()

    runtime = await _load_runtime_context(run.job_dir)

    assert runtime["data_files"] == [
        str(run.job_dir / "data" / name) for name in ["cohort.csv", "counts.tsv"]
    ]
