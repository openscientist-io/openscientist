"""The plan endpoints of the REST API, against the real database.

No container starts: the admin row allows no running job, so every job the
endpoints create waits in the queue.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch
from uuid import UUID

from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert, select, update

from openscientist.database.models import Job, JobShare, User
from openscientist.database.session import get_session_ctx
from openscientist.osai.store import record_proposed_plan
from tests.admin_row import set_admin_settings_row
from tests.osai import test_launch as launch_tests
from tests.osai.plans import plan, run
from tests.osai.test_launch import World, _finish
from tests.test_job_public_visibility import _api_app

world = launch_tests.world

# The header of a 64-bit x86 ELF executable, which the upload check refuses.
_ELF_EXECUTABLE = (
    b"\x7fELF\x02\x01\x01"
    + b"\0" * 9
    + (2).to_bytes(2, "little")
    + (0x3E).to_bytes(2, "little")
    + (1).to_bytes(4, "little")
    + b"\0" * 40
)


@asynccontextmanager
async def _client(world: World, user_id: UUID) -> AsyncIterator[AsyncClient]:
    """An API client signed in as ``user_id``, on a request session as the app opens it."""
    async with world.engine.connect() as conn:
        user = (await conn.execute(select(User).where(User.id == user_id))).one()
    async with get_session_ctx() as session:
        app = _api_app(session, User(id=user.id, email=user.email, name=user.name))
        with patch("openscientist.web_app.get_job_manager", return_value=world.manager):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield client


async def _finished_plan(world: World, client: AsyncClient, proposal: Any) -> str:
    """A plan job started through the API, which OSAI finished with ``proposal``."""
    created = await client.post(
        "/api/v1/plans", json={"goal": "How do gut microbes change anxiety in adult mice?"}
    )
    assert created.status_code == 201, created.text
    job_id: str = created.json()["id"]
    assert await record_proposed_plan(UUID(job_id), proposal)
    await _finish(world, job_id, report=None)
    return job_id


async def test_the_owner_creates_reads_edits_and_launches_a_plan(world: World) -> None:
    async with _client(world, world.owner) as client:
        created = await client.post(
            "/api/v1/plans",
            data={"goal": "How do gut microbes change anxiety in adult mice?"},
            files={"data_files": ("behaviour.csv", b"mouse,time\n1,12\n", "text/csv")},
        )
        assert created.status_code == 201, created.text
        assert created.json()["kind"] == "plan"
        job_id = created.json()["id"]

        waiting = (await client.get(f"/api/v1/plans/{job_id}")).json()
        assert waiting["proposed"] is None and waiting["runs"] == []
        assert waiting["catalog"]["data_files"] == ["behaviour.csv"]
        assert "literature-scout" in {agent["key"] for agent in waiting["catalog"]["agents"]}

        assert await record_proposed_plan(UUID(job_id), plan(run("lit-a"), run("lit-b")))
        await _finish(world, job_id, report=None)
        read = await client.get(f"/api/v1/plans/{job_id}")
        assert read.status_code == 200, read.text
        body = read.json()
        assert body["edited"] is None
        assert [item["key"] for item in body["proposed"]["runs"]] == ["lit-a", "lit-b"]
        assert [(item["key"], item["state"], item["jobs"]) for item in body["runs"]] == [
            ("lit-a", "Ready to launch", []),
            ("lit-b", "Ready to launch", []),
        ]

        edited = {**body["proposed"], "runs": [body["proposed"]["runs"][0]]}
        saved = await client.put(
            f"/api/v1/plans/{job_id}", json={"plan": edited, "version": body["version"]}
        )
        assert saved.status_code == 200, saved.text
        assert [item["key"] for item in saved.json()["edited"]["runs"]] == ["lit-a"]
        assert saved.json()["version"] != body["version"]

        launched = await client.post(f"/api/v1/plans/{job_id}/launch-ready")
        assert launched.status_code == 200, launched.text
        assert launched.json()["refused"] == {}
        [started] = launched.json()["started"]
        assert (started["parent_job_id"], started["status"]) == (job_id, "queued")

        again = await client.post(f"/api/v1/plans/{job_id}/runs/lit-a/launch")
        assert again.status_code == 409
        assert "already under way" in again.json()["detail"]
        after = (await client.get(f"/api/v1/plans/{job_id}")).json()
        assert [job["id"] for job in after["runs"][0]["jobs"]] == [started["id"]]
        assert after["runs"][0]["can_launch"] is False


async def test_a_run_launches_alone_once_the_plan_is_saved(world: World) -> None:
    async with _client(world, world.owner) as client:
        job_id = await _finished_plan(world, client, plan(run("lit-a"), run("lit-b")))
        body = (await client.get(f"/api/v1/plans/{job_id}")).json()
        unsaved = await client.post(f"/api/v1/plans/{job_id}/runs/lit-a/launch")
        assert unsaved.status_code == 409
        assert "Save the plan" in unsaved.json()["detail"]
        await client.put(
            f"/api/v1/plans/{job_id}", json={"plan": body["proposed"], "version": body["version"]}
        )

        launched = await client.post(f"/api/v1/plans/{job_id}/runs/lit-a/launch")
        unknown = await client.post(f"/api/v1/plans/{job_id}/runs/no-such-run/launch")

    assert launched.status_code == 201, launched.text
    assert (launched.json()["kind"], launched.json()["parent_job_id"]) == ("discovery", job_id)
    assert unknown.status_code == 409, unknown.text
    assert len(await _children_of(world, job_id)) == 1


async def test_a_plan_refuses_a_file_over_the_size_limit_or_an_executable(
    world: World,
) -> None:
    await set_admin_settings_row(
        world.engine, max_concurrent_jobs=0, osai_enabled=True, max_file_size_mb=1
    )
    goal = "How do gut microbes change anxiety in adult mice?"
    async with _client(world, world.owner) as client:
        too_big = await client.post(
            "/api/v1/plans",
            data={"goal": goal},
            files={"data_files": ("big.csv", b"a," * (1024 * 1024), "text/csv")},
        )
        executable = await client.post(
            "/api/v1/plans",
            data={"goal": goal},
            files={"data_files": ("tool.exe", _ELF_EXECUTABLE, "text/csv")},
        )

    assert too_big.status_code == 413, too_big.text
    assert executable.status_code == 400, executable.text
    async with world.engine.connect() as conn:
        started = (await conn.execute(select(Job.id).where(Job.owner_id == world.owner))).all()
    assert started == []


async def test_no_plan_starts_while_an_administrator_has_switched_osai_off(
    world: World,
) -> None:
    async with _client(world, world.owner) as client:
        job_id = await _finished_plan(world, client, plan(run("lit-a")))
        await set_admin_settings_row(world.engine, max_concurrent_jobs=0, osai_enabled=False)
        refused = await client.post(
            "/api/v1/plans", json={"goal": "How do gut microbes change anxiety in adult mice?"}
        )
        read = await client.get(f"/api/v1/plans/{job_id}")

    assert refused.status_code == 409
    assert "switched research planning off" in refused.json()["detail"]
    assert read.status_code == 200, read.text


async def test_a_stale_version_or_a_plan_with_problems_is_not_saved(world: World) -> None:
    async with _client(world, world.owner) as client:
        job_id = await _finished_plan(world, client, plan(run("lit-a")))
        body = (await client.get(f"/api/v1/plans/{job_id}")).json()
        first = await client.put(
            f"/api/v1/plans/{job_id}", json={"plan": body["proposed"], "version": body["version"]}
        )
        assert first.status_code == 200, first.text
        stale = await client.put(
            f"/api/v1/plans/{job_id}", json={"plan": body["proposed"], "version": body["version"]}
        )
        unknown_agent = {
            **body["proposed"],
            "runs": [{**body["proposed"]["runs"][0], "agent": "no-such-agent"}],
        }
        broken = await client.put(
            f"/api/v1/plans/{job_id}",
            json={"plan": unknown_agent, "version": first.json()["version"]},
        )
        unparsable = await client.put(
            f"/api/v1/plans/{job_id}",
            json={"plan": {"title": "No"}, "version": first.json()["version"]},
        )

    assert stale.status_code == 409
    assert broken.status_code == 422
    assert any("no-such-agent" in problem for problem in broken.json()["detail"]["problems"])
    assert unparsable.status_code == 422
    assert unparsable.json()["detail"]["problems"]


async def test_a_plan_too_large_to_store_is_refused_with_the_problem(world: World) -> None:
    """Regression: the size constraint of the column answered 500."""
    async with _client(world, world.owner) as client:
        job_id = await _finished_plan(world, client, plan(run("lit-a")))
        body = (await client.get(f"/api/v1/plans/{job_id}")).json()
        # Each field is within its length in characters, and four bytes a character.
        wide = "\U0001f9a0"
        runs = [
            run(f"lit-{n}", research_question=wide * 4000, objective=wide * 6000) for n in range(8)
        ]
        too_large = await client.put(
            f"/api/v1/plans/{job_id}",
            json={"plan": {**body["proposed"], "runs": runs}, "version": body["version"]},
        )
        after = (await client.get(f"/api/v1/plans/{job_id}")).json()

    assert too_large.status_code == 422, too_large.text
    assert too_large.json()["detail"]["problems"] == [
        "The plan takes 317 KiB and may take at most 256 KiB. Shorten its longest texts."
    ]
    assert after["edited"] is None and after["version"] == body["version"]


async def test_a_plan_with_a_nul_character_is_refused_with_the_problem(world: World) -> None:
    """Regression: jsonb cannot hold a NUL character, and the save answered 500."""
    async with _client(world, world.owner) as client:
        job_id = await _finished_plan(world, client, plan(run("lit-a")))
        body = (await client.get(f"/api/v1/plans/{job_id}")).json()
        refused = await client.put(
            f"/api/v1/plans/{job_id}",
            json={
                "plan": {**body["proposed"], "summary": "Before\u0000after"},
                "version": body["version"],
            },
        )
        after = (await client.get(f"/api/v1/plans/{job_id}")).json()

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["problems"] == [
        "The plan holds a NUL character, which cannot be stored. Remove it."
    ]
    assert after["edited"] is None


async def test_a_goal_of_blanks_starts_no_plan(world: World) -> None:
    """Regression: the length was checked before the blanks were cut."""
    async with _client(world, world.owner) as client:
        blank = await client.post("/api/v1/plans", json={"goal": " " * 14})
        padded = await client.post("/api/v1/plans", json={"goal": "   Mice     "})
        form = await client.post("/api/v1/plans", data={"goal": "\n" * 12})
        kept = await client.post(
            "/api/v1/plans", json={"goal": "  How do gut microbes change anxiety?\n"}
        )

    assert (blank.status_code, padded.status_code, form.status_code) == (422, 422, 422)
    assert kept.status_code == 201, kept.text
    assert kept.json()["research_question"] == "How do gut microbes change anxiety?"
    async with world.engine.connect() as conn:
        started = (await conn.execute(select(Job.id).where(Job.owner_id == world.owner))).all()
    assert len(started) == 1


async def test_a_run_reads_as_launchable_only_once_a_launch_would_be_accepted(
    world: World,
) -> None:
    """Regression: a run of OSAI's unsaved proposal read as launchable, and the
    launch then answered that the plan must be saved first."""
    async with _client(world, world.owner) as client:
        created = await client.post(
            "/api/v1/plans", json={"goal": "How do gut microbes change anxiety in adult mice?"}
        )
        job_id = created.json()["id"]
        assert await record_proposed_plan(UUID(job_id), plan(run("lit-a")))
        planning = (await client.get(f"/api/v1/plans/{job_id}")).json()
        await _finish(world, job_id, report=None)
        unsaved = (await client.get(f"/api/v1/plans/{job_id}")).json()
        refused = await client.post(f"/api/v1/plans/{job_id}/runs/lit-a/launch")
        saved = await client.put(
            f"/api/v1/plans/{job_id}",
            json={"plan": unsaved["proposed"], "version": unsaved["version"]},
        )
        launched = await client.post(f"/api/v1/plans/{job_id}/runs/lit-a/launch")

    assert [item["can_launch"] for item in planning["runs"]] == [False]
    assert [(item["state"], item["can_launch"]) for item in unsaved["runs"]] == [
        ("Ready to launch", False)
    ]
    assert refused.status_code == 409
    assert [item["can_launch"] for item in saved.json()["runs"]] == [True]
    assert launched.status_code == 201, launched.text


async def test_a_share_reads_the_plan_and_a_public_reader_does_not(world: World) -> None:
    async with _client(world, world.owner) as client:
        job_id = await _finished_plan(world, client, plan(run("lit-a")))
        body = (await client.get(f"/api/v1/plans/{job_id}")).json()
        await client.put(
            f"/api/v1/plans/{job_id}", json={"plan": body["proposed"], "version": body["version"]}
        )
        made_public = await client.put(
            f"/api/v1/jobs/{job_id}/visibility", json={"is_public": True}
        )
        assert made_public.status_code == 200, made_public.text

    async with _client(world, world.other) as client:
        assert (await client.get(f"/api/v1/jobs/{job_id}")).status_code == 200
        public_read = await client.get(f"/api/v1/plans/{job_id}")
        public_launch = await client.post(f"/api/v1/plans/{job_id}/launch-ready")
    assert (public_read.status_code, public_launch.status_code) == (404, 404)

    async with world.engine.begin() as conn:
        await conn.execute(
            insert(JobShare).values(
                job_id=UUID(job_id), shared_with_user_id=world.other, permission_level="edit"
            )
        )
    async with _client(world, world.other) as client:
        read = await client.get(f"/api/v1/plans/{job_id}")
        edit = await client.put(
            f"/api/v1/plans/{job_id}",
            json={"plan": body["proposed"], "version": read.json()["version"]},
        )
        launch_one = await client.post(f"/api/v1/plans/{job_id}/runs/lit-a/launch")
        launch_ready = await client.post(f"/api/v1/plans/{job_id}/launch-ready")

    assert read.status_code == 200, read.text
    assert read.json()["edited"]["runs"][0]["key"] == "lit-a"
    assert read.json()["runs"][0]["can_launch"] is False
    assert {edit.status_code, launch_one.status_code, launch_ready.status_code} == {403}
    async with world.engine.connect() as conn:
        children = (
            await conn.execute(select(Job.id).where(Job.parent_job_id == UUID(job_id)))
        ).all()
    assert children == []


async def test_a_discovery_job_is_not_a_plan(world: World) -> None:
    async with _client(world, world.owner) as client:
        created = await client.post(
            "/api/v1/jobs", json={"research_question": "What changes anxiety in adult mice?"}
        )
        assert created.status_code == 201, created.text
        response = await client.get(f"/api/v1/plans/{created.json()['id']}")
        short_goal = await client.post("/api/v1/plans", json={"goal": "Mice"})
    assert response.status_code == 404
    assert short_goal.status_code == 422


async def test_an_account_awaiting_approval_cannot_start_a_plan(world: World) -> None:
    async with world.engine.begin() as conn:
        await conn.execute(update(User).where(User.id == world.other).values(is_approved=False))
    async with _client(world, world.other) as client:
        refused = await client.post(
            "/api/v1/plans", json={"goal": "How do gut microbes change anxiety in adult mice?"}
        )
    assert refused.status_code == 403
    assert "pending administrator approval" in refused.json()["detail"]


async def _saved_plan(
    world: World, client: AsyncClient, proposal: Any
) -> tuple[str, dict[str, Any]]:
    """A finished plan job whose owner saved OSAI's proposal, and the plan as GET reads it."""
    job_id = await _finished_plan(world, client, proposal)
    body = (await client.get(f"/api/v1/plans/{job_id}")).json()
    saved = await client.put(
        f"/api/v1/plans/{job_id}", json={"plan": body["proposed"], "version": body["version"]}
    )
    assert saved.status_code == 200, saved.text
    return job_id, saved.json()


async def _children_of(world: World, job_id: str) -> list[Any]:
    async with world.engine.connect() as conn:
        return list(
            (await conn.execute(select(Job.id).where(Job.parent_job_id == UUID(job_id)))).all()
        )


async def test_an_account_awaiting_approval_launches_nothing_from_a_plan(world: World) -> None:
    async with _client(world, world.owner) as client:
        job_id, _ = await _saved_plan(world, client, plan(run("lit-a"), run("lit-b")))
    async with world.engine.begin() as conn:
        await conn.execute(update(User).where(User.id == world.owner).values(is_approved=False))
    async with _client(world, world.owner) as client:
        codes = [
            (await client.post(f"/api/v1/plans/{job_id}/runs/lit-a/launch")).status_code,
            (await client.post(f"/api/v1/plans/{job_id}/launch-ready")).status_code,
        ]

    assert codes == [403, 403]
    assert await _children_of(world, job_id) == []
