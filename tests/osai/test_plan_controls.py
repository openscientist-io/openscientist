"""What a plan commits to, against the real database."""

# The world fixture is test_launch's, and each test takes it as an argument.
# ruff: noqa: F811

from __future__ import annotations

from openscientist.osai.launch import (
    launch_ready_runs,
    plan_commitment,
    plan_jobs,
)
from tests.osai.plans import plan, run
from tests.osai.test_launch import (
    World,
    _children,
    _finish,
    _planned,
    _run_key,
    _save,
    world,  # noqa: F401
)

_THREE_RUNS = (
    run("lit-a"),
    run("lit-b", max_iterations=2),
    run("synthesis", agent="synthesizer", depends_on=["lit-a", "lit-b"], max_iterations=6),
)


async def test_the_commitment_counts_the_iterations_of_the_runs_not_launched(
    world: World,
) -> None:
    plan_id = await _planned(world, plan(*_THREE_RUNS))
    saved = await _save(world, plan_id)

    before = plan_commitment(saved, await plan_jobs(plan_id, world.owner))
    assert (before.runs, before.iterations) == (3, 11)
    assert before.text == "3 runs to launch, 11 iterations in all"

    await launch_ready_runs(world.manager, plan_id, world.owner)
    after = plan_commitment(saved, await plan_jobs(plan_id, world.owner))
    assert after.text == "1 run to launch, 6 iterations in all"

    jobs = {_run_key(job): str(job.id) for job in await _children(world, plan_id)}
    for job_id in jobs.values():
        await _finish(world, job_id)
    await launch_ready_runs(world.manager, plan_id, world.owner)
    assert plan_commitment(saved, await plan_jobs(plan_id, world.owner)).text == ""
