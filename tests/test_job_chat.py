"""
Tests for job chat functionality.

Tests chat message creation, conversation history, context loading,
and executor error handling.
"""

import asyncio
import json
import os
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from openscientist.agent.base import AbstractAgent, AgentConfig, IterationResult, TurnOutcome
from openscientist.artifact_packager import artifact_file
from openscientist.database.models import CostRecord, Job, JobChatMessage, JobDataFile, User
from openscientist.database.rls import set_current_user
from openscientist.exceptions import BudgetExceededError
from openscientist.job_chat import (
    ChatAdmissionError,
    _build_chat_request,
    _chat_turn_files,
    _load_chat_context,
    _send_message_via_container,
    get_chat_history,
    has_older_chat_message,
    run_chat_turn_async,
    send_chat_message,
)
from openscientist.job_container.db_login import AGENT_LOGIN_LABEL
from openscientist.providers.base import Provider
from tests.admin_row import reset_admin_settings_row, set_admin_settings_row
from tests.helpers import StubClaudeProvider as _ChatProvider
from tests.helpers import enable_rls


def _sender(job: Job) -> UUID:
    """The job's owner, who sends the chat turns of these tests."""
    assert job.owner_id is not None
    return job.owner_id


def _build_agent_recorder(
    captured: dict[str, AgentConfig], result: IterationResult
) -> Callable[[AgentConfig, Provider], AbstractAgent[Provider]]:
    """Build the real chat agent, record its configuration, and mock `run_iteration`."""
    from openscientist.agent import factory

    real_build_agent = factory.build_agent

    def _build(config: AgentConfig, provider: Provider) -> AbstractAgent[Provider]:
        captured["config"] = config
        agent = real_build_agent(config, provider)
        agent.run_iteration = AsyncMock(return_value=result)  # type: ignore[method-assign]
        return agent

    return _build


@contextmanager
def _chat_runner_writing(response):
    """Run the chat turn against a fake container that writes the given response
    file, with a stubbed provider for building the request."""

    def _run(job_id, job_dir, chat_turn, *, user_id, timeout=300):
        _chat_turn_files(Path(job_dir), chat_turn)[1].write_text(json.dumps(response))

    runner = MagicMock()
    runner.run_chat_turn.side_effect = _run
    with (
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=runner),
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
    ):
        yield


@contextmanager
def _chat_runner_failing(exc):
    """Chat turn against a fake container whose run_chat_turn raises."""
    runner = MagicMock()
    runner.run_chat_turn.side_effect = exc
    with (
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=runner),
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
    ):
        yield


@contextmanager
def _chat_runner_writing_sparse(apparent: int):
    """Chat turn against a fake container whose response file is a sparse
    file of ``apparent`` bytes, past the web's read cap."""

    def _run(job_id, job_dir, chat_turn, *, user_id, timeout=300):
        response = _chat_turn_files(Path(job_dir), chat_turn)[1]
        response.write_bytes(b"")
        os.truncate(response, apparent)

    runner = MagicMock()
    runner.run_chat_turn.side_effect = _run
    with (
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=runner),
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
    ):
        yield


@contextmanager
def _chat_launcher():
    from openscientist.job_container.runner import JobContainerRunner

    runner = JobContainerRunner()
    client = MagicMock()
    runner._client = client
    started = threading.Event()
    release = threading.Event()

    def launch(**request):
        handle = client.create_agent(request)
        _chat_turn_files(request["job_dir"], request["chat_turn"])[1].write_text(
            json.dumps({"output": "ok"})
        )
        return handle, {AGENT_LOGIN_LABEL: "chat-login"}

    def wait(ref, *, timeout_seconds):
        started.set()
        if client.create_agent.call_count == 1:
            assert release.wait(10), f"Chat container {ref} was not released"
        return {"exit_code": 0, "timeout": False}

    client.create_agent.return_value = {"id": "chat-test", "name": "chat-test"}
    client.wait.side_effect = wait
    with (
        patch.object(runner, "_start_agent_container", side_effect=launch),
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=runner),
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
    ):
        try:
            yield client, started, release
        finally:
            release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_job", [True, False], ids=["same-job", "global-cap"])
async def test_chat_admission_refuses_concurrent_launch(
    db_session: AsyncSession,
    test_job: Job,
    temp_jobs_dir: Path,
    same_job: bool,
    monkeypatch: pytest.MonkeyPatch,
):
    from openscientist.settings import get_settings

    monkeypatch.setattr(get_settings(), "max_concurrent_chats", 2 if same_job else 1)
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()
    second_job = test_job
    if not same_job:
        second_job = Job(owner_id=test_job.owner_id, research_question="Another job")
        db_session.add(second_job)
        await db_session.commit()
        await db_session.refresh(second_job)
    assert db_session.bind is not None
    sessions = async_sessionmaker(db_session.bind, expire_on_commit=False)
    with _chat_launcher() as (client, started, release):
        first = asyncio.create_task(
            send_chat_message(db_session, test_job.id, "first", job_dir, _sender(test_job))
        )
        try:
            assert await asyncio.to_thread(started.wait, 10)
            async with sessions() as other:
                message = "already running" if same_job else "All chat slots are busy"
                with pytest.raises(ChatAdmissionError, match=message):
                    await send_chat_message(
                        other, second_job.id, "second", job_dir, _sender(test_job)
                    )
            assert client.create_agent.call_count == 1
        finally:
            release.set()
            await asyncio.wait_for(first, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "launch-error", "container-error", "timeout"])
async def test_chat_admission_releases_after_completion(
    db_session: AsyncSession,
    test_job: Job,
    temp_jobs_dir: Path,
    outcome: str,
):
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()
    with _chat_launcher() as (client, _started, release):
        release.set()
        if outcome == "launch-error":
            client.create_agent.side_effect = RuntimeError("launch failed")
        elif outcome != "success":
            client.wait.side_effect = None
            client.wait.return_value = {"exit_code": 1, "timeout": outcome == "timeout"}
        if outcome == "success":
            assert (
                await send_chat_message(
                    db_session, test_job.id, "first", job_dir, _sender(test_job)
                )
                == "ok"
            )
        else:
            match = {
                "launch-error": "launch failed",
                "container-error": "exited with code 1",
                "timeout": "did not finish",
            }[outcome]
            with pytest.raises(RuntimeError, match=match):
                await send_chat_message(
                    db_session, test_job.id, "first", job_dir, _sender(test_job)
                )
        client.create_agent.side_effect = None
        client.wait.side_effect = None
        client.wait.return_value = {"exit_code": 0, "timeout": False}
        assert (
            await send_chat_message(db_session, test_job.id, "retry", job_dir, _sender(test_job))
            == "ok"
        )
        assert client.create_agent.call_count == 2
        assert list(job_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_chat_admission_holds_cancelled_worker_until_container_exits(
    db_session: AsyncSession,
    test_job: Job,
    temp_jobs_dir: Path,
):
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()
    with _chat_launcher() as (client, started, release):
        first = asyncio.create_task(
            send_chat_message(db_session, test_job.id, "first", job_dir, _sender(test_job))
        )
        assert await asyncio.to_thread(started.wait, 10)
        chat_turn = client.create_agent.call_args.args[0]["chat_turn"]
        context_path = job_dir / f".chat_context_{chat_turn}.json"
        context = json.dumps({"findings": [{"title": "The effect persists"}]})
        context_path.write_text(context)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        try:
            with pytest.raises(ChatAdmissionError, match="already running"):
                await send_chat_message(
                    db_session, test_job.id, "second", job_dir, _sender(test_job)
                )
            assert client.create_agent.call_count == 1
            assert list(job_dir.glob(".chat_request_*"))
            assert context_path.read_text() == context
        finally:
            release.set()
            async with asyncio.timeout(10):
                while list(job_dir.glob(".chat_request_*")):
                    await asyncio.sleep(0.01)
        assert not context_path.exists()
        assert (
            await send_chat_message(db_session, test_job.id, "retry", job_dir, _sender(test_job))
            == "ok"
        )
        assert client.create_agent.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("preparation failed"), asyncio.CancelledError()])
async def test_chat_admission_releases_after_preparation_failure(
    db_session: AsyncSession,
    test_job: Job,
    temp_jobs_dir: Path,
    error: BaseException,
):
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()
    with _chat_launcher() as (client, _started, release):
        release.set()
        with patch("openscientist.job_chat._build_chat_request", side_effect=error):
            with pytest.raises(type(error)):
                await send_chat_message(
                    db_session, test_job.id, "first", job_dir, _sender(test_job)
                )
        client.create_agent.assert_not_called()
        assert (
            await send_chat_message(db_session, test_job.id, "retry", job_dir, _sender(test_job))
            == "ok"
        )
        client.create_agent.assert_called_once()


@pytest.mark.asyncio
async def test_create_chat_message(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Test creating a chat message."""
    _ = test_user
    message = JobChatMessage(
        job_id=test_job.id,
        role="user",
        content="What are the main findings?",
    )
    db_session.add(message)
    await db_session.commit()
    await db_session.refresh(message)

    assert isinstance(message.id, UUID)
    assert message.job_id == test_job.id
    assert message.role == "user"
    assert message.content == "What are the main findings?"
    assert isinstance(message.created_at, datetime)


@pytest.mark.asyncio
async def test_chat_conversation_flow(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Test a full conversation flow with user and assistant messages."""
    _ = test_user
    # User asks a question
    user_msg = JobChatMessage(
        job_id=test_job.id,
        role="user",
        content="Can you explain the first hypothesis?",
    )
    db_session.add(user_msg)
    await db_session.commit()

    # Assistant responds
    assistant_msg = JobChatMessage(
        job_id=test_job.id,
        role="assistant",
        content="The first hypothesis suggests...",
    )
    db_session.add(assistant_msg)
    await db_session.commit()

    # Query conversation
    stmt = (
        select(JobChatMessage)
        .where(JobChatMessage.job_id == test_job.id)
        .order_by(JobChatMessage.created_at)
    )
    result = await db_session.execute(stmt)
    messages = result.scalars().all()

    assert len(messages) == 2
    assert messages[0].role == "user"
    assert messages[1].role == "assistant"


@pytest.mark.asyncio
async def test_get_chat_history(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Test retrieving chat history."""
    _ = test_user
    # Create multiple messages
    messages = [
        JobChatMessage(
            job_id=test_job.id,
            role="user",
            content=f"Question {i}",
        )
        for i in range(5)
    ]

    for msg in messages:
        db_session.add(msg)
    await db_session.commit()

    # Retrieve history
    history = await get_chat_history(db_session, test_job.id, limit=10)

    assert len(history) == 5
    assert all(msg.job_id == test_job.id for msg in history)

    # Should be chronologically ordered
    for i in range(len(history) - 1):
        assert history[i].created_at <= history[i + 1].created_at


@pytest.mark.asyncio
async def test_chat_history_limit(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Test that chat history respects limit parameter."""
    _ = test_user
    # Create 20 messages
    for i in range(20):
        msg = JobChatMessage(
            job_id=test_job.id,
            role="user" if i % 2 == 0 else "assistant",
            content=f"Message {i}",
        )
        db_session.add(msg)
    await db_session.commit()

    # Retrieve with limit
    history = await get_chat_history(db_session, test_job.id, limit=10)

    assert len(history) == 10


async def _insert_numbered_messages(
    db_session: AsyncSession, job: Job, count: int
) -> list[JobChatMessage]:
    """Committed messages 'Message 0' to 'Message count - 1', one per second."""
    base = datetime.now(UTC)
    messages = [
        JobChatMessage(
            job_id=job.id,
            role="user" if i % 2 == 0 else "assistant",
            content=f"Message {i}",
            created_at=base + timedelta(seconds=i),
        )
        for i in range(count)
    ]
    db_session.add_all(messages)
    await db_session.commit()
    return messages


@pytest.mark.asyncio
async def test_get_chat_history_returns_the_newest_messages(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """With more messages than the limit, the newest ones come back,
    oldest of them first."""
    _ = test_user
    await _insert_numbered_messages(db_session, test_job, 30)

    history = await get_chat_history(db_session, test_job.id, limit=10)

    assert [msg.content for msg in history] == [f"Message {i}" for i in range(20, 30)]


@pytest.mark.asyncio
async def test_get_chat_history_before_pages_older_messages(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """A page loaded before a message holds the messages older than it."""
    _ = test_user
    await _insert_numbered_messages(db_session, test_job, 30)

    newest = await get_chat_history(db_session, test_job.id, limit=10)
    older = await get_chat_history(db_session, test_job.id, limit=10, before=newest[0])

    assert [msg.content for msg in older] == [f"Message {i}" for i in range(10, 20)]


@pytest.mark.asyncio
async def test_get_chat_history_after_holds_the_strictly_newer_messages(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """A page loaded after a message holds the messages strictly newer than
    it, oldest of them first."""
    _ = test_user
    messages = await _insert_numbered_messages(db_session, test_job, 30)

    newer = await get_chat_history(db_session, test_job.id, limit=10, after=messages[19])

    assert [msg.content for msg in newer] == [f"Message {i}" for i in range(20, 30)]


@pytest.mark.asyncio
async def test_has_older_chat_message(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """The chat holds an older message when one exists before the boundary."""
    _ = test_user
    messages = await _insert_numbered_messages(db_session, test_job, 30)

    assert await has_older_chat_message(db_session, test_job.id, messages[19])
    assert not await has_older_chat_message(db_session, test_job.id, messages[0])


@pytest.mark.asyncio
async def test_build_chat_request_carries_the_recent_history(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """A chat turn's prompt carries the newest ten messages of a longer chat,
    in order."""
    _ = test_user
    await _insert_numbered_messages(db_session, test_job, 30)

    with patch("openscientist.providers.get_provider", return_value=_ChatProvider()):
        request = await _build_chat_request(db_session, test_job.id, "What next?")

    prompt = request["prompt"]
    assert prompt is not None
    for i in range(20, 30):
        assert f"Message {i}" in prompt
    assert "Message 19" not in prompt
    assert "Message 0" not in prompt
    assert prompt.index("Message 20") < prompt.index("Message 29")


@pytest.mark.asyncio
async def test_chat_messages_per_job(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Test that chat messages are isolated per job."""
    # Create second job
    job2 = Job(
        owner_id=test_user.id,
        research_question="Second Job",
        description="Another job",
        status="running",
    )
    db_session.add(job2)
    await db_session.commit()
    await db_session.refresh(job2)

    # Add messages to each job
    msg1 = JobChatMessage(
        job_id=test_job.id,
        role="user",
        content="Message for job 1",
    )
    msg2 = JobChatMessage(
        job_id=job2.id,
        role="user",
        content="Message for job 2",
    )

    db_session.add_all([msg1, msg2])
    await db_session.commit()

    # Verify isolation
    history1 = await get_chat_history(db_session, test_job.id)
    history2 = await get_chat_history(db_session, job2.id)

    assert len(history1) == 1
    assert len(history2) == 1
    assert history1[0].content == "Message for job 1"
    assert history2[0].content == "Message for job 2"


@pytest.mark.asyncio
async def test_cascade_delete_chat_messages(
    db_session: AsyncSession,
    test_user: User,
):
    """Test that deleting a job deletes its chat messages."""
    # Create job with messages
    job = Job(
        owner_id=test_user.id,
        research_question="Job with Chat",
        description="Will be deleted",
        status="completed",
    )
    db_session.add(job)
    await db_session.commit()
    await db_session.refresh(job)

    # Add chat messages
    messages = [
        JobChatMessage(
            job_id=job.id,
            role="user",
            content=f"Message {i}",
        )
        for i in range(3)
    ]

    for msg in messages:
        db_session.add(msg)
    await db_session.commit()

    job_id = job.id

    # Delete job
    await db_session.delete(job)
    await db_session.commit()

    # Verify messages are deleted
    stmt = select(JobChatMessage).where(JobChatMessage.job_id == job_id)
    result = await db_session.execute(stmt)
    remaining_messages = result.scalars().all()

    assert len(remaining_messages) == 0


@pytest.mark.asyncio
async def test_load_job_context_empty_dir():
    """Test loading context when no knowledge state exists in the DB."""
    job_id = "not-a-valid-uuid"

    context = (await _load_chat_context(job_id, AsyncMock()))[0]

    # Should return empty or minimal context
    assert isinstance(context, str)
    # Missing DB record means no context loaded, but function shouldn't crash


@pytest.mark.asyncio
async def test_load_job_context_with_knowledge_state_config():
    """Test loading context with research question in knowledge state."""
    from openscientist.knowledge_state import KnowledgeState

    job_id = "test_job_456"

    ks = KnowledgeState(job_id, "What is the crystal structure?", 10)

    with patch(
        "openscientist.job_chat.KnowledgeState.load_from_database",
        AsyncMock(return_value=ks),
    ):
        context = (await _load_chat_context(job_id, AsyncMock()))[0]

    assert "What is the crystal structure?" in context
    assert "Research Question" in context


@pytest.mark.asyncio
async def test_load_job_context_with_knowledge_state():
    """Test loading context with knowledge state including findings."""
    from openscientist.knowledge_state import KnowledgeState

    job_id = "test_job_789"

    ks = KnowledgeState(job_id, "Protein analysis?", 10)
    ks.data["findings"] = [
        {
            "content": "The protein shows high binding affinity",
            "importance": "high",
            "confidence": "strong",
            "evidence": ["Data point 1", "Data point 2"],
        },
        {
            "content": "Secondary structure is alpha-helical",
            "importance": "medium",
            "confidence": "moderate",
            "evidence": ["Observation 1"],
        },
    ]
    ks.data["hypotheses"] = [
        {
            "hypothesis": "The binding site is at position X",
            "status": "active",
            "rationale": "Based on structural analysis",
        },
    ]
    ks.data["literature"] = [
        {
            "title": "Crystal Structures of Proteins",
        },
    ]
    ks.data["iteration_summaries"] = [
        {
            "iteration": 1,
            "strapline": "Initial analysis",
            "summary": "Started with basic structure analysis",
        },
    ]

    with patch(
        "openscientist.job_chat.KnowledgeState.load_from_database",
        AsyncMock(return_value=ks),
    ):
        context = (await _load_chat_context(job_id, AsyncMock()))[0]

    # Check findings are included
    assert "The protein shows high binding affinity" in context
    assert "high" in context
    assert "Evidence:" in context

    # Check hypotheses
    assert "The binding site is at position X" in context
    assert "active" in context

    # Check literature
    assert "Crystal Structures of Proteins" in context

    # Check iteration summaries
    assert "Initial analysis" in context


@pytest.mark.asyncio
async def test_load_job_context_supports_modern_knowledge_state_keys():
    """Context rendering should support modern finding/hypothesis key names."""
    from openscientist.knowledge_state import KnowledgeState

    job_id = "test_job_modern_keys"

    ks = KnowledgeState(job_id, "Q?", 10)
    ks.data["findings"] = [
        {
            "title": "Modern finding title",
            "importance": "high",
            "confidence": "strong",
        }
    ]
    ks.data["hypotheses"] = [
        {
            "statement": "Modern hypothesis statement",
            "status": "supported",
        }
    ]

    with patch(
        "openscientist.job_chat.KnowledgeState.load_from_database",
        AsyncMock(return_value=ks),
    ):
        context = (await _load_chat_context(job_id, AsyncMock()))[0]
    assert "Modern finding title" in context
    assert "Modern hypothesis statement" in context


@pytest.mark.asyncio
async def test_chat_message_role_validation(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Test that chat messages have proper role values."""
    _ = test_user
    # Create user message
    user_msg = JobChatMessage(
        job_id=test_job.id,
        role="user",
        content="User question",
    )
    db_session.add(user_msg)
    await db_session.commit()

    # Create assistant message
    assistant_msg = JobChatMessage(
        job_id=test_job.id,
        role="assistant",
        content="Assistant response",
    )
    db_session.add(assistant_msg)
    await db_session.commit()

    # Query and verify
    stmt = (
        select(JobChatMessage)
        .where(JobChatMessage.job_id == test_job.id)
        .order_by(JobChatMessage.created_at)
    )
    result = await db_session.execute(stmt)
    messages = result.scalars().all()

    assert messages[0].role == "user"
    assert messages[1].role == "assistant"


@pytest.mark.asyncio
async def test_chat_access_with_rls(
    db_session: AsyncSession,
    test_user: User,
    test_user2: User,
):
    """Test that chat messages respect RLS policies."""
    # Create job for test_user
    job = Job(
        owner_id=test_user.id,
        research_question="Private Job",
        description="Test RLS",
        status="running",
    )
    db_session.add(job)
    await db_session.commit()
    await db_session.refresh(job)

    # Add chat message
    message = JobChatMessage(
        job_id=job.id,
        role="user",
        content="Private message",
    )
    db_session.add(message)
    await db_session.commit()

    # Enable RLS before setting user context (superuser bypasses RLS)
    await enable_rls(db_session)

    # Try to access as test_user2 (should fail with RLS)
    await set_current_user(db_session, test_user2.id)

    # Since job is not visible, chat messages won't be either
    stmt = select(JobChatMessage).where(JobChatMessage.job_id == job.id)
    result = await db_session.execute(stmt)
    messages = result.scalars().all()

    # RLS should prevent access (assuming chat messages inherit job access)
    # Actual behavior depends on RLS policy implementation
    assert len(messages) == 0


@pytest.mark.asyncio
async def test_send_chat_message_success(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
    temp_jobs_dir: Path,
):
    """send_chat_message runs the turn in a container and stores both messages."""
    _ = test_user
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()

    with _chat_runner_writing({"output": "The main findings indicate..."}):
        response = await send_chat_message(
            db_session, test_job.id, "What are the main findings?", job_dir, _sender(test_job)
        )

    assert response == "The main findings indicate..."
    history = await get_chat_history(db_session, test_job.id)
    assert len(history) == 2
    assert history[0].role == "user"
    assert history[0].content == "What are the main findings?"
    assert history[1].role == "assistant"
    assert history[1].content == "The main findings indicate..."


@pytest.mark.asyncio
async def test_send_chat_message_cleans_up_ipc_files(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
    temp_jobs_dir: Path,
):
    """The request and response files are removed after the turn."""
    _ = test_user
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()

    with _chat_runner_writing({"output": "ok"}):
        await send_chat_message(db_session, test_job.id, "hi", job_dir, _sender(test_job))

    assert list(job_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_send_chat_message_raises_on_container_failure(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
    temp_jobs_dir: Path,
):
    """A failed container raises and stores no messages."""
    _ = test_user
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()

    with _chat_runner_failing(RuntimeError("Chat container exited with code 1")):
        with pytest.raises(RuntimeError, match="exited with code 1"):
            await send_chat_message(db_session, test_job.id, "hi", job_dir, _sender(test_job))

    history = await get_chat_history(db_session, test_job.id)
    assert len(history) == 0


@pytest.mark.asyncio
async def test_send_chat_message_raises_on_error_response(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
    temp_jobs_dir: Path,
):
    """An error reply in the response file raises and stores no messages."""
    _ = test_user
    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()

    with _chat_runner_writing({"error": "Chat executor returned no output"}):
        with pytest.raises(RuntimeError, match="Chat executor returned no output"):
            await send_chat_message(db_session, test_job.id, "hi", job_dir, _sender(test_job))

    history = await get_chat_history(db_session, test_job.id)
    assert len(history) == 0


@pytest.mark.asyncio
async def test_send_chat_message_refuses_an_oversized_response(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
    temp_jobs_dir: Path,
):
    """A response file past the size cap is refused with a clear error, not
    read into the web's memory, and stores no messages."""
    _ = test_user
    from openscientist.artifact_packager import MAX_ARTIFACT_FILE_SIZE_BYTES
    from openscientist.job_chat import ChatResponseTooLargeError
    from tests.helpers import bounded_peak

    job_dir = temp_jobs_dir / str(test_job.id)
    job_dir.mkdir()

    with (
        _chat_runner_writing_sparse(MAX_ARTIFACT_FILE_SIZE_BYTES * 4),
        bounded_peak(),
    ):
        with pytest.raises(ChatResponseTooLargeError, match="too large"):
            await send_chat_message(db_session, test_job.id, "hi", job_dir, _sender(test_job))

    history = await get_chat_history(db_session, test_job.id)
    assert len(history) == 0
    assert list(job_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_build_chat_request_keeps_system_prompt_small(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Job context goes in the prompt, never the system prompt (which the claude
    CLI passes as an arg subject to ARG_MAX)."""
    _ = test_user
    from openscientist.knowledge_state import KnowledgeState

    large_ks = KnowledgeState(str(test_job.id), "Q?", 10)
    large_ks.data["findings"] = [{"content": "x" * 50000}]

    with (
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
        patch(
            "openscientist.job_chat.KnowledgeState.load_from_database",
            AsyncMock(return_value=large_ks),
        ),
    ):
        request = await _build_chat_request(db_session, test_job.id, "Summarize findings")

    system_prompt = request["system_prompt"]
    prompt = request["prompt"]
    assert system_prompt is not None
    assert prompt is not None
    assert len(system_prompt) < 10000
    assert "x" * 1000 not in system_prompt
    assert "x" * 1000 not in prompt
    assert "x" * 50000 in (request["knowledge_state"] or "")


@pytest.mark.asyncio
async def test_build_chat_request_codex_folds_guidance(
    db_session: AsyncSession,
    test_user: User,
    test_job: Job,
):
    """Codex has no model override and folds the chat guidance into the system
    prompt (delivered via AGENTS.md, not the Claude-only CLAUDE.md)."""
    _ = test_user
    from tests.helpers import StubCodexProvider

    with patch("openscientist.providers.get_provider", return_value=StubCodexProvider()):
        request = await _build_chat_request(db_session, test_job.id, "hi")

    system_prompt = request["system_prompt"]
    assert request["model_override"] is None
    assert system_prompt is not None
    assert "OpenScientist Job Chat Assistant" in system_prompt


@pytest.mark.asyncio
async def test_run_chat_turn_async_writes_reply(temp_jobs_dir: Path):
    """The container-side turn reads the request, runs the agent with the
    request's system prompt, and writes the reply."""
    job_dir = temp_jobs_dir / "chat-turn"
    job_dir.mkdir()
    request_path, response_path = _chat_turn_files(job_dir, "t1")
    request_path.write_text(
        json.dumps(
            {
                "system_prompt": "You are helpful.",
                "model_override": None,
                "prompt": "hi",
                "data_files": [],
            }
        )
    )

    captured: dict[str, AgentConfig] = {}
    result = IterationResult(
        outcome=TurnOutcome.COMPLETED, output="reply", tool_calls=0, transcript=[]
    )
    with (
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
        patch("openscientist.agent.factory.build_agent", _build_agent_recorder(captured, result)),
    ):
        status = await run_chat_turn_async(job_dir, "t1", "00000000-0000-0000-0000-000000000001")

    assert status["status"] == "completed"
    response = json.loads(response_path.read_text())
    assert response["output"] == "reply"
    assert captured["config"].system_prompt == "You are helpful."
    assert captured["config"].chat
    assert not (job_dir / ".claude" / "CLAUDE.md").exists()


@pytest.mark.asyncio
async def test_chat_tools_receive_the_job_data_files(
    db_session: AsyncSession, test_job: Job, tmp_path: Path
) -> None:
    """The chat agent's tools get the job's uploads, the first as the loaded
    `data`, as the discovery agent's do."""
    job_dir = tmp_path / str(test_job.id)
    (job_dir / "data").mkdir(parents=True)
    uploads = [job_dir / "data" / "cohort.csv", job_dir / "data" / "counts.tsv"]
    for upload in uploads:
        upload.write_text("sample,value\ns1,1\n")
        db_session.add(
            JobDataFile(
                job_id=test_job.id,
                filename=upload.name,
                file_path=f"data/{upload.name}",
                file_type=upload.suffix.lstrip("."),
                file_size=upload.stat().st_size,
            )
        )
    await db_session.commit()
    await enable_rls(db_session)
    await set_current_user(db_session, _sender(test_job))

    tool_env: dict[str, str] = {}
    result = IterationResult(
        outcome=TurnOutcome.COMPLETED, output="reply", tool_calls=0, transcript=[]
    )
    build = _build_agent_recorder({}, result)

    def build_recording_tool_env(
        config: AgentConfig, provider: Provider
    ) -> AbstractAgent[Provider]:
        agent = build(config, provider)
        tool_env.update(agent._job_env_overlay(config.job_dir))
        return agent

    with (
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
        patch("openscientist.agent.factory.build_agent", build_recording_tool_env),
    ):
        request = await _build_chat_request(db_session, test_job.id, "Plot value by sample.")
        request_path, _response_path = _chat_turn_files(job_dir, "data")
        request_path.write_text(json.dumps(request))
        status = await run_chat_turn_async(job_dir, "data", str(test_job.id))

    assert status["status"] == "completed"
    assert tool_env["OPENSCIENTIST_DATA_FILE"] == str(uploads[0])
    assert tool_env["OPENSCIENTIST_DATA_FILES"] == os.pathsep.join(map(str, uploads))


@pytest.mark.asyncio
async def test_no_chat_turn_file_is_downloadable_while_the_turn_runs(temp_jobs_dir: Path):
    """The request, the knowledge snapshot and the response of a running chat
    turn sit in the job directory, so no reader may download any of them."""
    job_dir = temp_jobs_dir / "chat-turn"
    job_dir.mkdir()
    request_path, _response_path = _chat_turn_files(job_dir, "t1")
    request_path.write_text(
        json.dumps(
            {
                "system_prompt": "You are helpful.",
                "model_override": None,
                "prompt": "hi",
                "knowledge_state": json.dumps({"data_summary": {"files": ["cohort.csv"]}}),
                "data_files": [],
            }
        )
    )
    result = IterationResult(
        outcome=TurnOutcome.COMPLETED, output="reply", tool_calls=0, transcript=[]
    )
    downloadable: dict[str, tuple[bool, bool]] = {}

    async def run_iteration(prompt: str, reset_session: bool = False) -> IterationResult:
        for path in job_dir.iterdir():
            if path.name.startswith(".chat_"):
                downloadable[path.name] = (
                    artifact_file(job_dir, path.name) is not None,
                    artifact_file(job_dir, path.name, public_reader=True) is not None,
                )
        return result

    captured: dict[str, AgentConfig] = {}
    build = _build_agent_recorder(captured, result)

    def build_with_inspection(config: AgentConfig, provider: Provider) -> AbstractAgent[Provider]:
        agent = build(config, provider)
        agent.run_iteration = run_iteration  # type: ignore[method-assign]
        return agent

    with (
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
        patch("openscientist.agent.factory.build_agent", build_with_inspection),
    ):
        status = await run_chat_turn_async(job_dir, "t1", "00000000-0000-0000-0000-000000000001")

    assert status["status"] == "completed"
    assert {".chat_request_t1.json", ".chat_context_t1.json"} <= downloadable.keys()
    assert downloadable == dict.fromkeys(downloadable, (False, False))


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude_code", "codex", "omp"])
async def test_chat_harness_receives_writing_style(
    db_session: AsyncSession,
    test_job: Job,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    from openscientist.prompts.common import WRITING_STYLE
    from tests.agent.fake_anthropic_api import Say, serving
    from tests.agent.test_codex_agent import _patch_codex, _turn
    from tests.agent.test_omp_agent import _STREAM, _write_stub
    from tests.helpers import StubCodexProvider

    prior_reply = "The analysis was nuanced \u2014 it shed light on the findings."
    db_session.add(JobChatMessage(job_id=test_job.id, role="assistant", content=prior_reply))
    await db_session.commit()

    job_dir = tmp_path / str(test_job.id)
    job_dir.mkdir()
    provider = StubCodexProvider() if harness == "codex" else _ChatProvider()
    with (
        patch("openscientist.providers.get_provider", return_value=provider),
        patch("openscientist.agent.factory._resolve_harness", return_value=harness),
    ):
        request = await _build_chat_request(db_session, test_job.id, "What did the analysis find?")
        prompt = request["prompt"]
        assert prompt is not None
        assert WRITING_STYLE in prompt
        assert prompt.index(prior_reply) < prompt.index(WRITING_STYLE)
        assert prompt.index(WRITING_STYLE) < prompt.index("## The user's new message")
        request_path, response_path = _chat_turn_files(job_dir, "style")
        request_path.write_text(json.dumps(request))

        if harness == "claude_code":
            home = tmp_path / "home"
            home.mkdir()
            monkeypatch.setenv("HOME", str(home))
            monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
            monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
            monkeypatch.setenv("DISABLE_TELEMETRY", "1")
            monkeypatch.setenv("DISABLE_AUTOUPDATER", "1")
            for name in (
                "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_USE_BEDROCK",
            ):
                monkeypatch.delenv(name, raising=False)
            with serving(lambda _body: Say("The analysis found an association.")) as (url, api):
                monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
                status = await asyncio.wait_for(
                    run_chat_turn_async(job_dir, "style", str(test_job.id)), timeout=90
                )
            assert not (job_dir / ".claude" / "CLAUDE.md").exists()
            delivered = "\n".join(json.dumps(body, ensure_ascii=False) for body in api.requests)
            assert json.dumps(prompt, ensure_ascii=False)[1:-1] in delivered
            assert "Never use the em dash character (U+2014)" in delivered
            assert all(
                json.dumps(rule, ensure_ascii=False)[1:-1] in delivered
                for rule in WRITING_STYLE.splitlines()
                if rule.startswith("-")
            )
        elif harness == "codex":
            codex, thread = _patch_codex(_turn(final="The analysis found an association."))
            with patch("openscientist.agent.codex_agent.AsyncCodex", codex):
                status = await run_chat_turn_async(job_dir, "style", str(test_job.id))
            assert codex.call_args.args[0].cwd == str(job_dir)
            assert thread.turn.call_args.args[0].endswith(request["prompt"])
            delivered = (job_dir / "AGENTS.md").read_text()
            assert WRITING_STYLE in delivered
        else:
            binary = tmp_path / "fake_omp"
            argv_path = tmp_path / "argv.txt"
            _write_stub(binary, _STREAM)
            monkeypatch.setenv("OPENSCIENTIST_OMP_BIN", str(binary))
            monkeypatch.setenv("OMP_STUB_ARGV_OUT", str(argv_path))
            status = await run_chat_turn_async(job_dir, "style", str(test_job.id))
            args = argv_path.read_text().splitlines()
            turn_path = next(arg[1:] for arg in args if arg.startswith("@"))
            assert Path(turn_path).read_text().endswith(prompt)
            prompt_path = next(
                arg.removeprefix("--system-prompt=")
                for arg in args
                if arg.startswith("--system-prompt=")
            )
            delivered = Path(prompt_path).read_text()
            assert WRITING_STYLE in delivered

    assert status["status"] == "completed", response_path.read_text()
    assert "Never use the em dash character (U+2014)" in delivered


@pytest.mark.asyncio
async def test_run_chat_turn_async_records_error(temp_jobs_dir: Path):
    """A failed turn is captured as an error in the response file, not raised."""
    job_dir = temp_jobs_dir / "chat-turn-err"
    job_dir.mkdir()
    request_path, response_path = _chat_turn_files(job_dir, "t1")
    request_path.write_text(
        json.dumps(
            {"system_prompt": "SP", "model_override": None, "prompt": "hi", "data_files": []}
        )
    )

    captured: dict[str, AgentConfig] = {}
    result = IterationResult(
        outcome=TurnOutcome.FAILED, output="", tool_calls=0, transcript=[], error="boom"
    )
    with (
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
        patch("openscientist.agent.factory.build_agent", _build_agent_recorder(captured, result)),
    ):
        status = await run_chat_turn_async(job_dir, "t1", "00000000-0000-0000-0000-000000000001")

    assert status["status"] == "failed"
    response = json.loads(response_path.read_text())
    assert response["error"] == "boom"


@pytest.mark.asyncio
async def test_overlapping_jobs_each_get_their_own_reply(
    temp_jobs_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """Concurrent jobs receive their own replies."""
    from openscientist.settings import get_settings

    monkeypatch.setattr(get_settings(), "max_concurrent_chats", 2)
    job_dir = temp_jobs_dir / "overlap"
    job_dir.mkdir()
    both_requested = threading.Barrier(2, timeout=10)
    both_replied = threading.Barrier(2, timeout=10)

    def _container(job_id, job_dir, chat_turn, *, user_id, timeout=300):
        both_requested.wait()
        asyncio.run(run_chat_turn_async(Path(job_dir), chat_turn, job_id))
        both_replied.wait()

    from openscientist.agent import factory

    real_build_agent = factory.build_agent

    def _build_agent_answering(config: AgentConfig, provider: Provider):
        agent = real_build_agent(config, provider)

        async def _answer(prompt, **kwargs):
            return IterationResult(
                outcome=TurnOutcome.COMPLETED,
                output=f"answer to {prompt}",
                tool_calls=0,
                transcript=[],
            )

        agent.run_iteration = _answer  # type: ignore[method-assign]
        return agent

    async def _request(session, job_id, message):
        return {"system_prompt": "SP", "model_override": None, "prompt": message, "data_files": []}

    runner = MagicMock()
    runner.run_chat_turn.side_effect = _container
    with (
        patch("openscientist.job_container.runner.JobContainerRunner", return_value=runner),
        patch("openscientist.providers.get_provider", return_value=_ChatProvider()),
        patch("openscientist.job_chat._build_chat_request", _request),
        patch("openscientist.agent.factory.build_agent", _build_agent_answering),
    ):
        session = MagicMock(spec=AsyncSession)
        replies = await asyncio.gather(
            _send_message_via_container(session, UUID(int=1), "question A", job_dir, UUID(int=9)),
            _send_message_via_container(session, UUID(int=2), "question B", job_dir, UUID(int=9)),
        )

    assert replies == ["answer to question A", "answer to question B"]
    assert [p.name for p in job_dir.iterdir() if p.name.startswith(".chat")] == []


@pytest.mark.asyncio
async def test_send_chat_message_refused_at_the_job_cap(
    test_engine: AsyncEngine, temp_jobs_dir: Path
) -> None:
    """A job at its cost cap is refused before the container starts, and no
    chat row is written."""
    async with async_sessionmaker(test_engine, expire_on_commit=False)() as session:
        owner = User(email=f"chat-budget-{uuid4().hex[:12]}@example.com", name="Owner")
        session.add(owner)
        await session.commit()
        await session.refresh(owner)
        job = Job(
            owner_id=owner.id,
            research_question="Chat budget",
            llm_provider="bedrock",
            llm_config={"model": "claude-sonnet-4-6"},
            status="running",
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        session.add(
            CostRecord(
                job_id=job.id,
                operation_type="chat",
                provider="bedrock",
                model="claude-sonnet-4-6",
                input_tokens=1,
                output_tokens=1,
                cost_usd=100.0,
            )
        )
        await session.commit()
        job_id = job.id

    job_dir = temp_jobs_dir / str(job_id)
    job_dir.mkdir()
    with (
        patch(
            "openscientist.job_chat._send_message_via_container", new_callable=AsyncMock
        ) as container,
        pytest.raises(BudgetExceededError, match=r"Job cost limit of \$100\.00"),
    ):
        await set_admin_settings_row(test_engine, max_job_cost_usd=100.0)
        try:
            async with async_sessionmaker(test_engine, expire_on_commit=False)() as call_session:
                await send_chat_message(call_session, job_id, "hi", job_dir, owner.id)
        finally:
            await reset_admin_settings_row(test_engine)

    container.assert_not_awaited()
    async with async_sessionmaker(test_engine, expire_on_commit=False)() as session:
        count = await session.scalar(select(func.count()).where(JobChatMessage.job_id == job_id))
        assert count == 0
        await session.execute(delete(CostRecord).where(CostRecord.job_id == job_id))
        await session.execute(delete(Job).where(Job.id == job_id))
        await session.execute(delete(User).where(User.email == owner.email))
        await session.commit()
