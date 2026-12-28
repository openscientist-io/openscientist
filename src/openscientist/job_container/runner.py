"""
JobContainerRunner — launches and manages per-job agent containers through the
container launcher.

Each agent job runs in its own ephemeral Docker container for security
isolation. The container:
- Runs the openscientist-agent image (contains claude-agent-sdk + Node.js)
- Mounts the job directory as /agent/jobs/<job_id>
- Receives provider credentials via env vars
- Communicates status back to the web server via PostgreSQL only, through its
  own database login (see ``db_login``)

The web holds no Docker client: every container operation goes through the
launcher, the only holder of the Docker socket, which builds the container
from its agent template and answers a uniform 404 for anything it did not
create itself.

Usage::

    runner = JobContainerRunner()
    handle = runner.launch(job_id, job_dir)
    # ... later ...
    runner.cleanup(job_id)
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from uuid import UUID

from openscientist.admin_settings import AdminSettingsValues, current_admin_settings_sync
from openscientist.agent.skills import RUN_SKILLS_FILE
from openscientist.artifact_packager import AGENT_CONTAINER_LOG_FILE
from openscientist.async_tasks import run_sync
from openscientist.database.retry import CONTAINER_DB_RETRY_SECONDS
from openscientist.datasets import run_datasets
from openscientist.exceptions import ChatStoppedError, MissingImageError
from openscientist.exec_broker_client import (
    EXEC_BROKER_URL_ENV,
    EXEC_TOKEN_ENV,
    EXECUTOR_TIMEOUT_ENV,
    container_broker_base_url,
)
from openscientist.job_container.db_login import (
    AGENT_LOGIN_LABEL,
    close_agent_login,
    open_agent_login,
)
from openscientist.job_container.identity import apply_job_ownership
from openscientist.job_container.launcher_client import (
    ContainerEntry,
    CreateAgentResponse,
    LauncherClient,
    LauncherError,
    LauncherImageMissingError,
    LauncherNotFoundError,
    LauncherStorageError,
)
from openscientist.job_container.run_home import (
    RUN_HOME_LABEL,
    create_run_home,
    remove_run_home,
)
from openscientist.job_container.secrets import (
    RunCredentials,
    RunKind,
    derive_job_secret,
    held_run_roles,
    held_run_roles_of,
    issue_run_credentials,
)
from openscientist.job_container.utils import HostPathSettings, to_container_path, to_host_path
from openscientist.job_files import write_job_file
from openscientist.llm_proxy import container_proxy_base_url
from openscientist.prior_jobs import export_run_prior_jobs, prior_job_skill
from openscientist.providers import get_provider
from openscientist.settings import Settings, get_settings

logger = logging.getLogger(__name__)

#: Seconds a stopped agent gets, after SIGTERM, to write the cost of the
#: iteration in progress before the launcher's stop turns into a kill.
_STOP_GRACE_SECONDS = 10

#: Seconds between the tries of a teardown's container lookup while the
#: launcher call fails, about three seconds in all.
_LOOKUP_RETRY_DELAYS = (1.0, 2.0)

#: The kinds of run an agent container does, the ones a job's teardown ends.
_AGENT_RUN_KINDS: tuple[RunKind, ...] = ("discovery", "report")

AGENT_APP_DIR = "/agent"

#: Held from resolving a run's datasets until its container exists, and while
#: a removal looks for the runs mounting a dataset, so it never misses a run
#: being launched.
DATASET_LAUNCH_LOCK = threading.Lock()
#: Why a chat turn was stopped, by its database login, for the sender to read.
_chat_stop_reasons: dict[str, str] = {}


class ContainerGone(Enum):
    """The answer of :meth:`JobContainerRunner.get_exit_code` when the agent
    container ended without an exit code."""

    #: The launcher has no agent container for the job.
    GONE = "gone"
    #: The run ended before its container started, or lost it, as a pod
    #: that never scheduled or whose node went away.
    DEAD = "dead"
    #: The node cannot pull the agent image.
    IMAGE_MISSING = "image_missing"


class JobContainerRunner:
    """Launches and stops per-job agent containers through the launcher."""

    def __init__(self) -> None:
        self._client: LauncherClient | None = None

    @property
    def client(self) -> LauncherClient:
        """The launcher client, built on first use."""
        if self._client is None:
            self._client = LauncherClient()
        return self._client

    @staticmethod
    def _build_container_environment(
        settings: Settings,
        *,
        job_id: str,
        job_mount: str,
        provider_env: dict[str, str],
        database_url: str,
        exec_token: str,
        airgapped: bool,
        executor_timeout_seconds: int,
        run_mode: str = "discovery",
    ) -> dict[str, str]:
        """Build the environment variables for the agent container."""
        cs = settings.container
        # Inject a per-job derived secret, never the master key (untrusted container).
        env: dict[str, str] = {
            "JOB_ID": job_id,
            "JOB_DIR": job_mount,
            # The container's own login, never the web's.
            "DATABASE_URL": database_url,
            # A short database outage should not end the job.
            "OPENSCIENTIST_DB_CONNECT_RETRY_SECONDS": str(CONTAINER_DB_RETRY_SECONDS),
            "OPENSCIENTIST_SECRET_KEY": derive_job_secret(settings.secret_key, job_id),
            # This run's execution credential the broker verifies, plus the broker URL.
            EXEC_TOKEN_ENV: exec_token,
            EXEC_BROKER_URL_ENV: container_broker_base_url(),
            EXECUTOR_TIMEOUT_ENV: str(executor_timeout_seconds),
            **provider_env,
        }
        # Only set the run-mode override when it diverges from the default so
        # ordinary discovery launches keep a clean env. The entrypoint reads
        # OPENSCIENTIST_RUN_MODE. "report_only" re-runs just the report phase.
        if run_mode != "discovery":
            env["OPENSCIENTIST_RUN_MODE"] = run_mode
        # Forward the per-turn Codex timeout so the agent (CodexAgent reads
        # OPENSCIENTIST_CODEX_TURN_TIMEOUT at import) can be tuned for slow
        # local backends. Without this the agent always uses the 900s default.
        turn_timeout = os.environ.get("OPENSCIENTIST_CODEX_TURN_TIMEOUT")
        if turn_timeout:
            env["OPENSCIENTIST_CODEX_TURN_TIMEOUT"] = turn_timeout
        if cs.host_project_dir:
            env["OPENSCIENTIST_HOST_PROJECT_DIR"] = cs.host_project_dir
            env["OPENSCIENTIST_CONTAINER_APP_DIR"] = AGENT_APP_DIR
        # Air-gapped mode routes the tools subprocess to the local PubMed corpus.
        if airgapped:
            env["OPENSCIENTIST_AIRGAPPED"] = "1"
        if settings.phenix.phenix_host_path:
            env["PHENIX_PATH"] = "/opt/phenix"
        return env

    @staticmethod
    def _provider_environment(settings: Settings, credentials: RunCredentials) -> dict[str, str]:
        """The provider's env for the container, plus the self-hosted window."""
        provider = get_provider()
        routing_error = provider.prelaunch_routing_error()
        if routing_error is not None:
            raise RuntimeError(routing_error)
        env = provider.proxied_container_env(
            proxy_base_url=container_proxy_base_url(),
            placeholder=credentials.llm_placeholder,
        )
        # Resolve a self-hosted model's window app-side and pass it in, since the
        # proxied container cannot probe a root path like llama.cpp's /props.
        env.update(provider.prelaunch_model_context_env())
        return env

    @staticmethod
    def _egress_allow(settings: Settings, airgapped: bool) -> list[str]:
        """The structured host:port entries the launcher formats into the
        firewall allow list."""
        from openscientist.job_container.egress import (
            derive_egress_allowlist,
            derive_restricted_egress_allowlist,
        )

        if airgapped:
            posture = get_provider().airgap_egress()
            entries = derive_egress_allowlist(settings, posture)
        else:
            # The agent logs in to Postgres, so its allow-list keeps it.
            entries = derive_restricted_egress_allowlist(settings)
        return [f"{host}:{port}" for host, port in entries]

    def launch(
        self,
        job_id: str,
        job_dir: Path,
        *,
        run_mode: str = "discovery",
        user_id: UUID | None = None,
    ) -> CreateAgentResponse:
        """
        Launch an agent container for the given job.

        The container runs docker/agent-entrypoint.py which calls
        run_discovery_async(job_dir), or regenerate_report_async(job_dir) when
        run_mode is "report_only".

        Args:
            job_id: Job UUID string
            job_dir: Absolute path to the job directory on the web's side
            run_mode: "discovery" (full loop) or "report_only" (report phase
                only, against the already-persisted findings)
            user_id: The job's owner, whose granted datasets the run mounts

        Returns:
            The launcher's handle of the created container: id, short_id,
            name and status

        Raises:
            MissingImageError: If the launcher's agent image is not on the host
        """
        handle, _ = self._start_agent_container(
            job_id=job_id,
            job_dir=job_dir,
            run_mode=run_mode,
            lifetime_seconds=current_admin_settings_sync().agent_timeout_seconds,
            user_id=user_id,
        )
        logger.info("Launched agent container %s for job %s", handle["short_id"], job_id)
        return handle

    def _start_agent_container(
        self,
        *,
        job_id: str,
        job_dir: Path,
        run_mode: str,
        lifetime_seconds: int,
        user_id: UUID | None,
        chat_turn: str | None = None,
    ) -> tuple[CreateAgentResponse, dict[str, str]]:
        """Create one agent or chat container through the launcher, and return
        its handle with the labels the launcher will set on it.

        The run mounts the job's datasets that ``user_id`` is granted now, and a
        discovery or report run writes their skills for its agent.

        The container gets a database login of its own, created here and named
        in its labels, so whoever removes the container can drop the login. A
        harness with a home gets one for this run alone, outside the job
        directory, named in the labels too, and removed with the login."""
        settings: Settings = get_settings()
        admin = current_admin_settings_sync()

        # The launcher derives the job mount from the job id alone and
        # validates it against the host's jobs root.
        job_dir_resolved = job_dir.resolve()
        from openscientist.agent.factory import agent_class_for_provider_id

        agent_class = agent_class_for_provider_id(settings.provider.provider_id)
        login = open_agent_login(job_id, lifetime_seconds=lifetime_seconds)
        run_home: Path | None = None
        try:
            if agent_class.RUN_HOME:
                run_home = create_run_home(job_dir_resolved.parent, login.role)
                agent_class.provision_run_home(settings, run_home)
            # Ended with the login, when the container goes. The kind records
            # the run's work so the proxy can attribute its forwarded calls,
            # and the posture is the one this run's firewall is built with.
            run_kind: RunKind = (
                "chat"
                if run_mode == "chat"
                else "report"
                if run_mode == "report_only"
                else "discovery"
            )
            prior_jobs = run_sync(export_run_prior_jobs(job_id, user_id, job_dir_resolved.parent))
            with DATASET_LAUNCH_LOCK:
                mounted = run_sync(run_datasets(job_id, user_id))
                skills_file = job_dir_resolved / RUN_SKILLS_FILE
                run_skills = [skill for _, skill in mounted]
                run_skills += [prior_job_skill(prior) for prior in prior_jobs]
                if run_mode != "chat" and not run_skills:
                    skills_file.unlink(missing_ok=True)
                elif run_mode != "chat":
                    skills = json.dumps(
                        [
                            {
                                "category": skill.category,
                                "slug": skill.slug,
                                "name": skill.name,
                                "description": skill.description,
                                "content": skill.content,
                            }
                            for skill in run_skills
                        ]
                    )
                    write_job_file(job_dir_resolved, RUN_SKILLS_FILE, skills)
                    apply_job_ownership(skills_file)
                credentials = issue_run_credentials(
                    job_id,
                    login.role,
                    run_kind,
                    airgapped=admin.airgapped,
                    user_id=user_id,
                    datasets=tuple(dataset for dataset, _ in mounted),
                    prior_jobs=tuple(prior.id for prior in prior_jobs),
                )
                handle, labels = self._run_container(
                    settings,
                    admin,
                    job_id=job_id,
                    run_mode=run_mode,
                    lifetime_seconds=lifetime_seconds,
                    chat_turn=chat_turn,
                    database_url=login.database_url,
                    login_role=login.role,
                    credentials=credentials,
                    run_home=run_home,
                )
            return handle, labels
        except BaseException:
            if run_home is not None:
                remove_run_home(run_home)
            close_agent_login(login.role)
            raise

    def _run_container(
        self,
        settings: Settings,
        admin: AdminSettingsValues,
        *,
        job_id: str,
        run_mode: str,
        lifetime_seconds: int,
        chat_turn: str | None,
        database_url: str,
        login_role: str,
        credentials: RunCredentials,
        run_home: Path | None,
    ) -> tuple[CreateAgentResponse, dict[str, str]]:
        """Build the agent request the launcher validates, and create the
        container from its template. The name, mounts, network and firewall
        overrides are the launcher's to choose."""
        cs = settings.container
        env = self._build_container_environment(
            settings,
            job_id=job_id,
            job_mount=f"{AGENT_APP_DIR}/jobs/{job_id}",
            provider_env=self._provider_environment(settings, credentials),
            database_url=database_url,
            exec_token=credentials.exec_token,
            airgapped=admin.airgapped,
            executor_timeout_seconds=admin.executor_timeout_seconds,
            run_mode=run_mode,
        )
        labels: dict[str, str] = {
            "openscientist.job_id": job_id,
            "openscientist.type": "chat" if run_mode == "chat" else "agent",
            AGENT_LOGIN_LABEL: login_role,
        }
        request: dict[str, object] = {
            "job_id": job_id,
            "mode": run_mode,
            "lifetime_seconds": lifetime_seconds,
            "env": env,
            "db_login": login_role,
            "phenix": bool(settings.phenix.phenix_host_path),
            "memory_mib": admin.agent_memory_mib,
            "cpu": admin.agent_cpu,
            "pids_limit": cs.agent_pids_limit,
            "airgapped": admin.airgapped,
        }
        # The container starts behind the firewall in both postures, so the
        # launcher always gets the endpoints to keep open.
        request["egress_allow"] = self._egress_allow(settings, admin.airgapped)
        if chat_turn is not None:
            request["chat_turn"] = chat_turn
        if credentials.datasets:
            request["datasets"] = [
                {"key": dataset.key, "slug": dataset.slug} for dataset in credentials.datasets
            ]
        if credentials.prior_jobs:
            request["prior_jobs"] = [str(prior) for prior in credentials.prior_jobs]
        if run_home is not None:
            host_home = to_host_path(run_home, cs)
            labels[RUN_HOME_LABEL] = str(host_home)
            request["run_home"] = {"path": str(host_home)}
        try:
            self._remove_stale_agent(job_id, cs)
            return self.client.create_agent(request), labels
        except LauncherImageMissingError as error:
            raise MissingImageError(cs.agent_image) from error

    def run_chat_turn(
        self,
        job_id: str,
        job_dir: Path,
        chat_turn: str,
        *,
        user_id: UUID | None,
        timeout: int = 300,
    ) -> None:
        """Run one chat turn for ``user_id`` in an ephemeral hardened container
        and wait for it.

        Inherits the job launch posture, and mounts the job's datasets the
        sender is granted. Prompt and reply cross through the turn's files in
        job_dir, not the database. Raises on storage errors, timeout or
        non-zero exit, with the reason when a removed dataset stopped it, and
        the container is always removed."""
        handle, labels = self._start_agent_container(
            job_id=job_id,
            job_dir=job_dir,
            run_mode="chat",
            lifetime_seconds=timeout,
            user_id=user_id,
            chat_turn=chat_turn,
        )
        ref = handle["id"]
        role = labels[AGENT_LOGIN_LABEL]
        try:
            try:
                outcome = self.client.wait(ref, timeout_seconds=timeout)
            except LauncherStorageError:
                raise
            except LauncherImageMissingError as error:
                # Kubernetes pulls after the create, so a missing image surfaces here.
                raise MissingImageError(get_settings().container.agent_image) from error
            except LauncherError as error:
                raise RuntimeError(f"Chat turn did not finish within {timeout}s") from error
            if outcome["timeout"]:
                raise RuntimeError(f"Chat turn did not finish within {timeout}s")
            exit_code = outcome["exit_code"]
            if exit_code is None:
                raise RuntimeError("Chat container ended without an exit code")
            if exit_code != 0:
                stopped = _chat_stop_reasons.get(role)
                if stopped is not None:
                    raise ChatStoppedError(stopped)
                logs = self.client.logs(ref)
                raise RuntimeError(f"Chat container exited with code {exit_code}: {logs[-2000:]}")
        finally:
            _chat_stop_reasons.pop(role, None)
            try:
                # A turn cut at the time limit writes its cost when stopped, so
                # a forced removal would lose it.
                self.client.stop(ref, timeout_seconds=_STOP_GRACE_SECONDS)
            except LauncherNotFoundError:
                pass
            except LauncherError as error:
                logger.warning("Failed to stop chat container %s: %s", handle["name"], error)
            try:
                self.client.remove(ref)
            except LauncherNotFoundError:
                pass
            except LauncherError as error:
                logger.warning("Failed to remove chat container %s: %s", handle["name"], error)
            self._end_run_of(labels, get_settings().container)

    def stop_chat_turn(self, role: str, reason: str) -> None:
        """Stop the chat container whose database login is ``role``, so its
        sender reads ``reason``."""
        _chat_stop_reasons[role] = reason
        for entry in self.client.list_containers([f"{AGENT_LOGIN_LABEL}={role}"]):
            try:
                self.client.stop(entry["id"], timeout_seconds=_STOP_GRACE_SECONDS)
            except LauncherNotFoundError:
                pass

    @staticmethod
    def _end_run_of(labels: Mapping[str, str], cs: HostPathSettings) -> None:
        """Remove the run's home and drop its database login, both named in the
        container's labels. The home is the launcher's host path, so it comes
        back to the web's side before removal."""
        home = labels.get(RUN_HOME_LABEL)
        if home:
            remove_run_home(to_container_path(Path(home), cs))
        role = labels.get(AGENT_LOGIN_LABEL)
        if role:
            close_agent_login(role)

    def _remove_stale_agent(self, job_id: str, cs: HostPathSettings) -> None:
        """Remove the exited agent container a missed teardown left holding the
        job's deterministic name, before the relaunch's container takes it.

        The daemon answers a conflict to the relaunch while the name is in use.
        The login and run home named in the container's labels are given back
        with it. A running container is left alone, and the launcher lists only
        the containers of its own instance."""
        try:
            entry = self._find_container(job_id)
        except LauncherError as error:
            # The relaunch goes ahead, and its create call answers for the
            # launcher: a stale container holding the name makes it a conflict.
            logger.warning("Could not look up a stale agent container of job %s: %s", job_id, error)
            return
        if entry is None or entry["status"] not in ("exited", "dead"):
            return
        try:
            self.client.remove(entry["id"])
        except LauncherNotFoundError:
            return
        except LauncherError as error:
            logger.warning(
                "Failed to remove the stale agent container of job %s: %s", job_id, error
            )
            return
        logger.info("Removed the stale agent container of job %s", job_id)
        self._end_run_of(entry["labels"], cs)

    def stop(self, job_id: str, timeout: int = _STOP_GRACE_SECONDS) -> None:
        """Stop the container for a job (graceful, then a kill).

        Raises the launcher's error when the container could not be looked up."""
        entry = self._find_container(job_id)
        if entry:
            try:
                self.client.stop(entry["id"], timeout_seconds=timeout)
                logger.info("Stopped container for job %s", job_id)
            except LauncherNotFoundError:
                return
            except LauncherError as error:
                logger.warning("Failed to stop container for job %s: %s", job_id, error)

    def cleanup(self, job_id: str, log_dir: Path | None = None) -> None:
        """Stop the container for a job, giving it the same grace as :meth:`stop`,
        then save its logs if asked, remove it and drop its database login.

        When the launcher cannot be asked even after a few tries, the logins of
        the job's agent runs this process holds are dropped all the same, and
        the login reaper removes the container once the launcher answers."""
        try:
            entry = self._find_container_retrying(job_id)
        except LauncherError as error:
            logger.error(
                "Could not look up the agent container of job %s, so it is left to "
                "the login reaper: %s",
                job_id,
                error,
            )
            for role in held_run_roles_of(job_id, _AGENT_RUN_KINDS):
                close_agent_login(role)
            return
        if entry:
            self._tear_down(entry, log_dir)

    def _tear_down(self, entry: ContainerEntry, log_dir: Path | None = None) -> None:
        """Stop one agent or chat container with grace, save its logs if asked,
        remove it and end its run."""
        job_id = entry["labels"].get("openscientist.job_id")
        try:
            # The agent writes the cost of the iteration in progress when it
            # is stopped, so a forced removal would lose it.
            try:
                self.client.stop(entry["id"], timeout_seconds=_STOP_GRACE_SECONDS)
            except LauncherNotFoundError:
                pass
            except LauncherError as error:
                logger.warning("Failed to stop container for job %s: %s", job_id, error)
            if log_dir is not None:
                try:
                    logs = self.client.logs(entry["id"])
                    write_job_file(log_dir, AGENT_CONTAINER_LOG_FILE, logs)
                except (LauncherError, OSError) as error:
                    if not isinstance(error, LauncherNotFoundError):
                        logger.warning(
                            "Failed to save container logs for job %s: %s", job_id, error
                        )
            self.client.remove(entry["id"])
            logger.info("Removed container for job %s", job_id)
        except LauncherNotFoundError:
            pass
        except LauncherError as error:
            logger.warning("Failed to remove container for job %s: %s", job_id, error)
        # Done even when removal failed, so a container that lingers loses its
        # database access and its copy of the operator's login, and the login
        # reaper removes it.
        self._end_run_of(entry["labels"], get_settings().container)

    def remove_unheld_containers(self) -> None:
        """Tear down every listed agent and chat container whose run this
        process no longer holds.

        A run's credentials are issued before its container is created and
        revoked only after it is removed, so such a container belongs to a run
        whose teardown could not finish, or to a run a web restart ended."""
        try:
            entries = self.client.list_containers([AGENT_LOGIN_LABEL])
        except LauncherError as error:
            logger.warning("Failed to list agent containers: %s", error)
            return
        held = held_run_roles()
        for entry in entries:
            if entry["labels"].get(AGENT_LOGIN_LABEL) not in held:
                self._tear_down(entry)

    def get_exit_code(self, job_id: str) -> int | ContainerGone | None:
        """
        Return the exit code of the agent container if it has stopped, a
        :class:`ContainerGone` member if it ended without one, else None.

        Returns None if the container is still running or the launcher cannot be asked.
        """
        try:
            entry = self._find_container(job_id)
        except LauncherError as error:
            logger.warning("Failed to find container for job %s: %s", job_id, error)
            return None
        if entry is None:
            return ContainerGone.GONE
        try:
            result = self.client.inspect(entry["id"])
        except LauncherNotFoundError:
            return ContainerGone.GONE
        except LauncherImageMissingError:
            return ContainerGone.IMAGE_MISSING
        except LauncherStorageError:
            raise
        except LauncherError as error:
            logger.warning("Failed to get exit code for job %s: %s", job_id, error)
            return None
        if result["status"] in ("exited", "dead"):
            exit_code = result["exit_code"]
            if isinstance(exit_code, int):
                return exit_code
            if exit_code is not None:
                try:
                    return int(exit_code)
                except (TypeError, ValueError):
                    logger.warning(
                        "Unexpected non-integer exit code for job %s: %r",
                        job_id,
                        exit_code,
                    )
            elif result["status"] == "dead":
                return ContainerGone.DEAD
        return None

    def _listed_labels(self) -> list[dict[str, str]] | None:
        """Labels of every agent and chat container the launcher lists, running
        or exited, or None when the launcher cannot be asked."""
        try:
            entries = self.client.list_containers([AGENT_LOGIN_LABEL])
        except LauncherError as error:
            logger.warning("Failed to list agent containers: %s", error)
            return None
        return [entry["labels"] for entry in entries]

    def live_login_roles(self) -> set[str] | None:
        """Database logins of every agent and chat container the launcher lists,
        running or exited, or None when the launcher cannot be asked."""
        listed = self._listed_labels()
        if listed is None:
            return None
        return {role for labels in listed if (role := labels.get(AGENT_LOGIN_LABEL))}

    def live_job_ids(self) -> set[str] | None:
        """Jobs of every agent and chat container the launcher lists, running or
        exited, or None when the launcher cannot be asked."""
        listed = self._listed_labels()
        if listed is None:
            return None
        return {job for labels in listed if (job := labels.get("openscientist.job_id"))}

    def _find_container(self, job_id: str) -> ContainerEntry | None:
        """The launcher's entry of the agent container for a job, or None when
        the launcher lists none. A failed call raises the launcher's error."""
        entries = self.client.list_containers(
            [f"openscientist.job_id={job_id}", "openscientist.type=agent"]
        )
        return entries[0] if entries else None

    def _find_container_retrying(self, job_id: str) -> ContainerEntry | None:
        """:meth:`_find_container`, tried again after each delay in
        ``_LOOKUP_RETRY_DELAYS`` while the launcher call fails."""
        for delay in _LOOKUP_RETRY_DELAYS:
            try:
                return self._find_container(job_id)
            except LauncherError as error:
                logger.warning(
                    "Looking up the agent container of job %s failed, retrying in %gs: %s",
                    job_id,
                    delay,
                    error,
                )
            time.sleep(delay)
        return self._find_container(job_id)
