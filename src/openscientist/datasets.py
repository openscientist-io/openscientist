"""Registering datasets, their versions and grants, and reading them back.

The writers take the admin session, which the admin pages open only after a
recheck. Every reader takes the id of the user it reads for and reads under
RLS, which alone decides who sees which dataset. The admin login reads only
source keys, for versions RLS already returned.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Select, String, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.agent.skills import DATASET_SKILL_CATEGORY, render_skill_md
from openscientist.database.models import (
    Administrator,
    Dataset,
    DatasetDownload,
    DatasetGrant,
    DatasetVersion,
    Job,
    JobDataset,
    Skill,
    User,
)
from openscientist.database.models.dataset import (
    AGENT_NOTES_MAX_LENGTH,
    DESCRIPTION_MAX_LENGTH,
    NAME_MAX_LENGTH,
    SLUG_PATTERN,
)
from openscientist.database.paging import count_rows
from openscientist.database.search import contains
from openscientist.database.session import thread_safe_admin_session, thread_safe_user_session
from openscientist.job_container.launcher_client import CatalogEntry, DatasetMeasureResponse
from openscientist.job_container.secrets import RunDataset
from openscientist.sizes import format_size

_SLUG = re.compile(SLUG_PATTERN)
#: A trailing year, date or version marker of a source directory name.
_VERSION_SUFFIX = re.compile(r"(?:-(?:(?:19|20)\d{2}(?:-\d{1,2}){0,2}|v\d+(?:-\d+)*))+$")


class DatasetError(Exception):
    """A refused change, whose message the admin reads."""


class UnavailableDatasetsError(DatasetError):
    """Picked datasets that RLS no longer shows the owner."""

    def __init__(self, dataset_ids: set[UUID]) -> None:
        super().__init__("A picked dataset is no longer available to you")
        self.dataset_ids = dataset_ids


@dataclass(frozen=True)
class DatasetText:
    """What an admin writes about a dataset."""

    name: str
    description: str
    agent_notes: str

    def problem(self) -> str | None:
        """Why the text cannot be saved, or None."""
        if not self.name.strip() or len(self.name.strip()) > NAME_MAX_LENGTH:
            return f"The name must have 1 to {NAME_MAX_LENGTH} characters"
        if not self.description.strip() or len(self.description.strip()) > DESCRIPTION_MAX_LENGTH:
            return f"The description must have 1 to {DESCRIPTION_MAX_LENGTH} characters"
        if len(self.agent_notes) > AGENT_NOTES_MAX_LENGTH:
            return f"The notes for the agent must have at most {AGENT_NOTES_MAX_LENGTH} characters"
        return None


@dataclass(frozen=True)
class DatasetRow:
    """One live dataset with its latest version, as the tables list it."""

    id: UUID
    slug: str
    name: str
    description: str
    version: int
    size_bytes: int
    #: The grants on the dataset the reader sees, all of them for an admin.
    users: int


def slug_problem(slug: str) -> str | None:
    """Why ``slug`` cannot be a path name, or None."""
    if _SLUG.match(slug):
        return None
    return (
        "The path name must have 1 to 64 lowercase letters, digits and hyphens, "
        "starting and ending with a letter or digit"
    )


def suggested_slug(source_key: str) -> str:
    """A path name derived from a source directory name without its trailing
    year or version, which later versions share. Possibly empty."""
    slug = re.sub(r"[^a-z0-9]+", "-", source_key.lower()).strip("-")
    slug = _VERSION_SUFFIX.sub("", slug) or slug
    return slug[:64].rstrip("-")


def _refusal(exc: IntegrityError) -> DatasetError:
    text = str(exc)
    if "uq_datasets_live_slug" in text:
        return DatasetError("Another dataset already uses this path name")
    if "uq_dataset_versions_held_source" in text:
        return DatasetError("Another dataset version already uses this directory")
    if "uq_dataset_grants_user" in text:
        return DatasetError("The user already has access")
    raise exc


async def version_directories(
    session: AsyncSession, version_ids: Sequence[UUID]
) -> dict[UUID, str]:
    """The source directory of each of ``version_ids``, which RLS already showed the reader."""
    found = await session.execute(
        select(DatasetVersion.id, DatasetVersion.source_key).where(
            DatasetVersion.id.in_(version_ids)
        )
    )
    return dict(found.tuples().all())


async def held_source_keys(session: AsyncSession) -> set[str]:
    """The source directories a live version holds."""
    held = await session.scalars(
        select(DatasetVersion.source_key).where(DatasetVersion.holds_source)
    )
    return set(held)


def _version(
    dataset_id: UUID, number: int, measure: DatasetMeasureResponse, admin_id: UUID | None
) -> DatasetVersion:
    return DatasetVersion(
        dataset_id=dataset_id,
        number=number,
        source_key=measure["key"],
        size_bytes=measure["size_bytes"],
        file_count=measure["file_count"],
        entries=measure["entries"],
        registered_by=admin_id,
    )


async def register_dataset(
    session: AsyncSession,
    *,
    slug: str,
    text: DatasetText,
    measure: DatasetMeasureResponse,
    admin_id: UUID,
) -> Dataset:
    """A new dataset whose version 1 is the measured source directory."""
    try:
        dataset, _ = await _new_dataset(session, slug, text, measure, admin_id)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _refusal(exc) from exc
    return dataset


async def _new_dataset(
    session: AsyncSession,
    slug: str,
    text: DatasetText,
    measure: DatasetMeasureResponse,
    admin_id: UUID | None,
) -> tuple[Dataset, DatasetVersion]:
    """Flush a new dataset and its version 1, leaving the commit to the caller."""
    problem = slug_problem(slug) or text.problem()
    if problem:
        raise DatasetError(problem)
    dataset = Dataset(
        slug=slug,
        name=text.name.strip(),
        description=text.description.strip(),
        agent_notes=text.agent_notes,
        created_by=admin_id,
    )
    session.add(dataset)
    await session.flush()
    version = _version(dataset.id, 1, measure, admin_id)
    session.add(version)
    await session.flush()
    return dataset, version


async def _live_dataset(session: AsyncSession, dataset_id: UUID) -> Dataset:
    """The dataset, locked for the transaction, unless deleted."""
    dataset = await session.scalar(
        select(Dataset).where(Dataset.id == dataset_id).with_for_update()
    )
    if dataset is None or dataset.deleted_at is not None:
        raise DatasetError("The dataset was deleted")
    return dataset


async def add_version(
    session: AsyncSession, dataset_id: UUID, measure: DatasetMeasureResponse, admin_id: UUID
) -> int:
    """Add the measured source directory as the dataset's next version, and return its number."""
    await _live_dataset(session, dataset_id)
    try:
        version = await _next_version(session, dataset_id, measure, admin_id)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _refusal(exc) from exc
    return version.number


async def _next_version(
    session: AsyncSession,
    dataset_id: UUID,
    measure: DatasetMeasureResponse,
    admin_id: UUID | None,
) -> DatasetVersion:
    """Flush the next version of a dataset the transaction already locked."""
    latest = await session.scalar(
        select(func.max(DatasetVersion.number)).where(DatasetVersion.dataset_id == dataset_id)
    )
    version = _version(dataset_id, (latest or 0) + 1, measure, admin_id)
    session.add(version)
    await session.flush()
    return version


@dataclass(frozen=True)
class CatalogRegistration:
    """The dataset version a catalog entry is registered as."""

    version_id: UUID
    name: str
    number: int
    added: bool


async def register_catalog_entry(
    session: AsyncSession,
    entry: CatalogEntry,
    measure: DatasetMeasureResponse,
    admin_id: UUID | None,
) -> CatalogRegistration:
    """Register a downloaded catalog entry and mark its running request registered.

    A version already holding the entry's directory is kept and nothing is
    added. Otherwise the entry becomes the next version of the live dataset
    with its path name, or a new dataset from its text with no grants.
    """
    claimed = list(
        await session.scalars(
            update(DatasetDownload)
            .where(
                DatasetDownload.catalog_key == entry["key"],
                DatasetDownload.state == "running",
            )
            .values(state="registered", finished_at=func.now(), error=None)
            .returning(DatasetDownload.id)
        )
    )
    try:
        registration = await _held_registration(session, entry["key"])
        if registration is None:
            registration = await _add_catalog_version(session, entry, measure, admin_id)
        if claimed:
            await session.execute(
                update(DatasetDownload)
                .where(DatasetDownload.id.in_(claimed))
                .values(dataset_version_id=registration.version_id)
            )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _refusal(exc) from exc
    except DatasetError:
        await session.rollback()
        raise
    return registration


async def _held_registration(session: AsyncSession, source_key: str) -> CatalogRegistration | None:
    found = (
        await session.execute(
            select(DatasetVersion.id, Dataset.name, DatasetVersion.number)
            .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
            .where(DatasetVersion.source_key == source_key, DatasetVersion.holds_source)
        )
    ).one_or_none()
    if found is None:
        return None
    return CatalogRegistration(found.id, found.name, found.number, added=False)


async def _add_catalog_version(
    session: AsyncSession,
    entry: CatalogEntry,
    measure: DatasetMeasureResponse,
    admin_id: UUID | None,
) -> CatalogRegistration:
    dataset = await session.scalar(
        select(Dataset)
        .where(Dataset.slug == entry["slug"], Dataset.deleted_at.is_(None))
        .with_for_update()
    )
    if dataset is None:
        text = DatasetText(
            name=entry["name"], description=entry["description"], agent_notes=entry["agent_notes"]
        )
        dataset, version = await _new_dataset(session, entry["slug"], text, measure, admin_id)
    else:
        version = await _next_version(session, dataset.id, measure, admin_id)
    dataset.kind = entry["kind"]
    return CatalogRegistration(version.id, dataset.name, version.number, added=True)


async def update_dataset(session: AsyncSession, dataset_id: UUID, text: DatasetText) -> None:
    """Save the name, description and notes for the agent."""
    problem = text.problem()
    if problem:
        raise DatasetError(problem)
    dataset = await _live_dataset(session, dataset_id)
    dataset.name = text.name.strip()
    dataset.description = text.description.strip()
    dataset.agent_notes = text.agent_notes
    await session.commit()


async def grant_dataset(
    session: AsyncSession, dataset_id: UUID, user_id: UUID, admin_id: UUID
) -> None:
    """Give ``user_id`` access to the dataset."""
    await _live_dataset(session, dataset_id)
    try:
        session.add(DatasetGrant(dataset_id=dataset_id, user_id=user_id, granted_by=admin_id))
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise _refusal(exc) from exc


async def revoke_dataset(session: AsyncSession, dataset_id: UUID, user_id: UUID) -> None:
    """Remove ``user_id``'s access to the dataset."""
    await _live_dataset(session, dataset_id)
    grant = await session.scalar(
        select(DatasetGrant).where(
            DatasetGrant.dataset_id == dataset_id, DatasetGrant.user_id == user_id
        )
    )
    if grant is None:
        raise DatasetError("The user no longer has access")
    await session.delete(grant)
    await session.commit()


async def delete_dataset(session: AsyncSession, dataset_id: UUID, admin_id: UUID) -> None:
    """Mark the dataset deleted and release its directories. Its grants stay."""
    dataset = await _live_dataset(session, dataset_id)
    dataset.deleted_at = datetime.now(UTC)
    dataset.deleted_by = admin_id
    await session.execute(
        update(DatasetVersion)
        .where(DatasetVersion.dataset_id == dataset_id)
        .values(holds_source=False)
    )
    await session.commit()


@dataclass(frozen=True)
class Holder:
    """A user granted a dataset."""

    user_id: UUID
    name: str
    email: str
    since: datetime


def _holders(dataset_id: UUID, search: str) -> Select[tuple[UUID, str, str, datetime]]:
    listed = (
        select(User.id, User.name, User.email, DatasetGrant.created_at)
        .join(DatasetGrant, DatasetGrant.user_id == User.id)
        .where(DatasetGrant.dataset_id == dataset_id)
    )
    if search:
        listed = listed.where(contains(User.name, search) | contains(User.email, search))
    return listed


async def dataset_holders(
    user_id: UUID, dataset_id: UUID, search: str, offset: int, limit: int
) -> tuple[list[Holder], int]:
    """One page of the users granted the dataset whom ``user_id`` sees, by
    name, whose name or email holds ``search``, and the total."""
    listed = _holders(dataset_id, search)
    async with thread_safe_user_session(user_id) as session:
        page = await session.execute(
            listed.order_by(User.name, User.email, User.id).offset(offset).limit(limit)
        )
        total = await count_rows(session, listed)
    return [Holder(*row) for row in page.tuples()], total


async def holders_among(
    user_id: UUID, dataset_id: UUID, holder_ids: Collection[str]
) -> list[Holder]:
    """The users among ``holder_ids`` granted the dataset whom ``user_id`` sees, by name."""
    async with thread_safe_user_session(user_id) as session:
        found = await session.execute(
            _holders(dataset_id, "")
            .where(User.id.cast(String).in_(holder_ids))
            .order_by(User.name, User.email, User.id)
        )
        return [Holder(*row) for row in found.tuples()]


async def holder_count(user_id: UUID, dataset_id: UUID) -> int:
    """The number of users granted the dataset whom ``user_id`` sees."""
    async with thread_safe_user_session(user_id) as session:
        return await count_rows(session, _holders(dataset_id, ""))


@dataclass(frozen=True)
class Candidate:
    """A user who may be given access to a dataset."""

    user_id: UUID
    name: str
    email: str


def _grantable(dataset_id: UUID, search: str) -> Select[tuple[UUID, str, str]]:
    listed = select(User.id, User.name, User.email).where(
        User.id.not_in(select(DatasetGrant.user_id).where(DatasetGrant.dataset_id == dataset_id)),
        User.id.not_in(select(Administrator.user_id)),
    )
    if search:
        listed = listed.where(contains(User.name, search) | contains(User.email, search))
    return listed


async def grantable_among(
    user_id: UUID, dataset_id: UUID, candidate_ids: Collection[str]
) -> list[Candidate]:
    """The users among ``candidate_ids`` whom ``grantable_users`` lists, by name."""
    async with thread_safe_user_session(user_id) as session:
        found = await session.execute(
            _grantable(dataset_id, "")
            .where(User.id.cast(String).in_(candidate_ids))
            .order_by(User.name, User.email, User.id)
        )
        return [Candidate(*row) for row in found.tuples()]


async def grantable_users(
    user_id: UUID, dataset_id: UUID, search: str, offset: int, limit: int
) -> tuple[list[Candidate], int]:
    """One page of the users ``user_id`` sees who are no admin and have no
    access to the dataset yet, by name, whose name or email holds ``search``,
    and the total."""
    listed = _grantable(dataset_id, search)
    async with thread_safe_user_session(user_id) as session:
        page = await session.execute(
            listed.order_by(User.name, User.email, User.id).offset(offset).limit(limit)
        )
        total = await count_rows(session, listed)
    return [Candidate(*row) for row in page.tuples()], total


def _matching(search: str) -> Select[tuple[UUID]]:
    """The datasets whose name, path name or description holds ``search``."""
    listed = select(Dataset.id)
    if search:
        listed = listed.where(
            contains(Dataset.name, search)
            | contains(Dataset.slug, search)
            | contains(Dataset.description, search)
        )
    return listed


async def _dataset_rows(
    session: AsyncSession, matching: Select[tuple[UUID]], offset: int, limit: int
) -> tuple[list[DatasetRow], int]:
    """One page of ``matching`` by name with each latest version, and the total.

    Reads only the columns a user session may read.
    """
    latest = (
        select(DatasetVersion.dataset_id, DatasetVersion.number, DatasetVersion.size_bytes)
        .distinct(DatasetVersion.dataset_id)
        .order_by(DatasetVersion.dataset_id, DatasetVersion.number.desc())
        .subquery()
    )
    users = (
        select(func.count())
        .where(DatasetGrant.dataset_id == Dataset.id)
        .correlate(Dataset)
        .scalar_subquery()
    )
    page = await session.execute(
        select(
            Dataset.id,
            Dataset.slug,
            Dataset.name,
            Dataset.description,
            latest.c.number,
            latest.c.size_bytes,
            users,
        )
        .join(latest, latest.c.dataset_id == Dataset.id)
        .where(Dataset.id.in_(matching))
        .order_by(Dataset.name, Dataset.id)
        .offset(offset)
        .limit(limit)
    )
    total = await count_rows(session, matching)
    return [DatasetRow(*row) for row in page.tuples()], total


async def dataset_rows(
    user_id: UUID, search: str, offset: int, limit: int
) -> tuple[list[DatasetRow], int]:
    """One page of the datasets RLS shows ``user_id``, and the total."""
    async with thread_safe_user_session(user_id) as session:
        return await _dataset_rows(session, _matching(search), offset, limit)


@dataclass(frozen=True)
class PickerDataset:
    id: UUID
    slug: str
    name: str
    description: str
    version: int
    size_bytes: int
    last_used: datetime | None


async def picked_dataset_ids(user_id: UUID, slugs: Sequence[str]) -> list[UUID]:
    """Resolve visible dataset path names, refusing any unavailable name."""
    async with thread_safe_user_session(user_id) as session:
        found = dict(
            (await session.execute(select(Dataset.slug, Dataset.id).where(Dataset.slug.in_(slugs))))
            .tuples()
            .all()
        )
    missing = set(slugs) - found.keys()
    if missing:
        raise DatasetError(f"No dataset available to you is named {', '.join(sorted(missing))}")
    return [found[slug] for slug in dict.fromkeys(slugs)]


async def picker_datasets(
    user_id: UUID,
    search: str,
    offset: int,
    limit: int,
    *,
    sort: str = "recent",
    picked: Sequence[UUID] | None = None,
) -> tuple[list[PickerDataset], int]:
    """One visible page ordered by the owner's last use, name or latest size."""
    latest = (
        select(DatasetVersion.dataset_id, DatasetVersion.number, DatasetVersion.size_bytes)
        .distinct(DatasetVersion.dataset_id)
        .order_by(DatasetVersion.dataset_id, DatasetVersion.number.desc())
        .subquery()
    )
    used = (
        select(DatasetVersion.dataset_id, func.max(Job.created_at).label("last_used"))
        .join(JobDataset, JobDataset.dataset_version_id == DatasetVersion.id)
        .join(Job, Job.id == JobDataset.job_id)
        .where(Job.owner_id == user_id)
        .group_by(DatasetVersion.dataset_id)
        .subquery()
    )
    matching = select(Dataset.id)
    if search:
        matching = matching.where(
            contains(Dataset.name, search) | contains(Dataset.description, search)
        )
    if picked is not None:
        matching = matching.where(Dataset.id.in_(picked))
    statement = (
        select(
            Dataset.id,
            Dataset.slug,
            Dataset.name,
            Dataset.description,
            latest.c.number,
            latest.c.size_bytes,
            used.c.last_used,
        )
        .join(latest, latest.c.dataset_id == Dataset.id)
        .outerjoin(used, used.c.dataset_id == Dataset.id)
        .where(Dataset.id.in_(matching))
    )
    if sort == "recent":
        statement = statement.order_by(used.c.last_used.desc().nulls_last())
    elif sort == "size":
        statement = statement.order_by(latest.c.size_bytes.desc())
    statement = statement.order_by(func.lower(Dataset.name), Dataset.id)
    async with thread_safe_user_session(user_id) as session:
        total = await count_rows(session, matching)
        rows = await session.execute(statement.offset(offset).limit(limit))
    return [PickerDataset(*row) for row in rows.tuples()], total


@dataclass(frozen=True)
class VersionRow:
    id: UUID
    number: int
    registered_at: datetime
    size_bytes: int
    file_count: int


@dataclass(frozen=True)
class VersionView(VersionRow):
    entries: list[str]


@dataclass(frozen=True)
class DatasetView:
    """A dataset as its page shows it, with its latest version."""

    slug: str
    name: str
    description: str
    agent_notes: str
    latest: VersionView

    @property
    def mount_path(self) -> str:
        return f"/datasets/{self.slug}"


async def dataset_view(user_id: UUID, slug: str) -> DatasetView | None:
    """The dataset ``slug`` if RLS shows it to ``user_id``, or None."""
    async with thread_safe_user_session(user_id) as session:
        found = (
            await session.execute(
                select(
                    Dataset.id, Dataset.slug, Dataset.name, Dataset.description, Dataset.agent_notes
                ).where(Dataset.slug == slug)
            )
        ).first()
        if found is None:
            return None
        latest = (
            await session.execute(
                select(
                    DatasetVersion.id,
                    DatasetVersion.number,
                    DatasetVersion.created_at,
                    DatasetVersion.size_bytes,
                    DatasetVersion.file_count,
                    DatasetVersion.entries,
                )
                .where(DatasetVersion.dataset_id == found.id)
                .order_by(DatasetVersion.number.desc())
                .limit(1)
            )
        ).one()
    return DatasetView(
        slug=found.slug,
        name=found.name,
        description=found.description,
        agent_notes=found.agent_notes,
        latest=VersionView(*latest),
    )


async def dataset_versions(
    user_id: UUID, slug: str, offset: int, limit: int
) -> tuple[list[VersionRow], int]:
    """One page of the versions of the dataset ``slug`` RLS shows ``user_id``,
    latest first, and the total."""
    listed = (
        select(
            DatasetVersion.id,
            DatasetVersion.number,
            DatasetVersion.created_at,
            DatasetVersion.size_bytes,
            DatasetVersion.file_count,
        )
        .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
        .where(Dataset.slug == slug)
    )
    async with thread_safe_user_session(user_id) as session:
        page = await session.execute(
            listed.order_by(DatasetVersion.number.desc()).offset(offset).limit(limit)
        )
        total = await count_rows(session, listed)
    return [VersionRow(*row) for row in page.tuples()], total


def dataset_skill(
    *, slug: str, name: str, description: str, agent_notes: str, version: VersionView
) -> Skill:
    """The unsaved skill a job using ``version`` of the dataset gives its agent."""
    mount_path = f"/datasets/{slug}"
    lines = [
        f"# {name}",
        "",
        f"Mounted read-only at `{mount_path}`, version {version.number} "
        f"registered {version.registered_at:%Y-%m-%d}, {format_size(version.size_bytes)} "
        f"in {version.file_count} files. A run for someone without access to the "
        "dataset does not have it mounted.",
    ]
    if agent_notes.strip():
        lines += ["", agent_notes.strip()]
    if version.entries:
        lines += ["", "## Top-level entries", ""]
        lines += [f"- `{mount_path}/{entry}`" for entry in version.entries]
    return Skill(
        category=DATASET_SKILL_CATEGORY,
        slug=slug,
        name=name,
        description=description,
        content="\n".join(lines),
    )


def dataset_skill_document(view: DatasetView) -> str:
    """The ``SKILL.md`` a new job using the dataset gives its agent."""
    return render_skill_md(
        dataset_skill(
            slug=view.slug,
            name=view.name,
            description=view.description,
            agent_notes=view.agent_notes,
            version=view.latest,
        )
    )


async def record_job_datasets(
    job_id: UUID, owner_id: UUID, picked: Sequence[UUID] | None = None
) -> None:
    """Record the latest visible versions, restricted to ``picked`` when supplied."""
    async with thread_safe_user_session(owner_id) as session:
        statement = (
            select(DatasetVersion.dataset_id, DatasetVersion.id)
            .distinct(DatasetVersion.dataset_id)
            .order_by(DatasetVersion.dataset_id, DatasetVersion.number.desc())
        )
        if picked is not None:
            statement = statement.where(DatasetVersion.dataset_id.in_(picked))
        versions = dict((await session.execute(statement)).tuples().all())
    if picked is not None:
        missing = set(picked) - versions.keys()
        if missing:
            raise UnavailableDatasetsError(missing)
    latest = versions.values()
    if not latest:
        return
    async with thread_safe_admin_session() as session:
        session.add_all(JobDataset(job_id=job_id, dataset_version_id=version) for version in latest)
        await session.commit()


async def datasets_lacking(viewer_id: UUID, job_id: UUID, recipient_id: UUID) -> list[str]:
    """The names of the job's datasets, deleted ones included, ``recipient_id``
    holds no grant on, read only when RLS shows ``viewer_id`` the job.

    The admin session reads the names, as RLS hides deleted datasets, and a
    session acting as the recipient reads its grants. An admin lacks none.
    """
    async with thread_safe_user_session(viewer_id) as session:
        if await session.scalar(select(Job.id).where(Job.id == job_id)) is None:
            return []
    async with thread_safe_admin_session() as session:
        rows = await session.execute(
            select(Dataset.id, Dataset.name)
            .join(DatasetVersion, DatasetVersion.dataset_id == Dataset.id)
            .join(JobDataset, JobDataset.dataset_version_id == DatasetVersion.id)
            .where(JobDataset.job_id == job_id)
        )
        held = {dataset_id: name for dataset_id, name in rows.tuples()}
    if not held:
        return []
    async with thread_safe_user_session(recipient_id) as session:
        if await session.scalar(select(func.current_user_is_admin())):
            return []
        granted = set(
            await session.scalars(
                select(DatasetGrant.dataset_id).where(
                    DatasetGrant.user_id == recipient_id, DatasetGrant.dataset_id.in_(held)
                )
            )
        )
    return sorted(name for dataset_id, name in held.items() if dataset_id not in granted)


@dataclass(frozen=True)
class JobDatasetRow:
    """A dataset version a job uses, as its page lists it."""

    slug: str
    name: str
    kind: str | None
    version: int
    latest: int


async def job_dataset_rows(
    user_id: UUID, job_id: UUID, offset: int, limit: int
) -> tuple[list[JobDatasetRow], int]:
    """One page by name of the dataset versions the job uses that RLS shows
    ``user_id``, and the total."""
    latest = (
        select(func.max(DatasetVersion.number))
        .where(DatasetVersion.dataset_id == Dataset.id)
        .correlate(Dataset)
        .scalar_subquery()
    )
    listed = (
        select(Dataset.slug, Dataset.name, Dataset.kind, DatasetVersion.number, latest)
        .join(DatasetVersion, DatasetVersion.dataset_id == Dataset.id)
        .join(JobDataset, JobDataset.dataset_version_id == DatasetVersion.id)
        .where(JobDataset.job_id == job_id)
    )
    async with thread_safe_user_session(user_id) as session:
        page = await session.execute(
            listed.order_by(Dataset.name, Dataset.slug).offset(offset).limit(limit)
        )
        total = await count_rows(session, listed)
    return [JobDatasetRow(*row) for row in page.tuples()], total


async def run_datasets(job_id: str, user_id: UUID | None) -> list[tuple[RunDataset, Skill]]:
    """The job's dataset versions RLS shows ``user_id`` now, which a run for
    ``user_id`` mounts, each with the skill its agent reads."""
    if user_id is None:
        return []
    async with thread_safe_user_session(user_id) as session:
        rows = (
            await session.execute(
                select(
                    DatasetVersion.id.label("version_id"),
                    Dataset.id,
                    Dataset.slug,
                    Dataset.name,
                    Dataset.description,
                    Dataset.agent_notes,
                    DatasetVersion.number,
                    DatasetVersion.created_at,
                    DatasetVersion.size_bytes,
                    DatasetVersion.file_count,
                    DatasetVersion.entries,
                )
                .join(DatasetVersion, DatasetVersion.dataset_id == Dataset.id)
                .join(JobDataset, JobDataset.dataset_version_id == DatasetVersion.id)
                .where(JobDataset.job_id == UUID(job_id))
                .order_by(Dataset.slug)
            )
        ).all()
    if not rows:
        return []
    async with thread_safe_admin_session() as session:
        keys = await version_directories(session, [row.version_id for row in rows])
    return [
        (
            RunDataset(dataset_id=row.id, name=row.name, key=keys[row.version_id], slug=row.slug),
            dataset_skill(
                slug=row.slug,
                name=row.name,
                description=row.description,
                agent_notes=row.agent_notes,
                version=VersionView(
                    row.version_id,
                    row.number,
                    row.created_at,
                    row.size_bytes,
                    row.file_count,
                    row.entries,
                ),
            ),
        )
        for row in rows
    ]


async def still_visible(
    datasets: tuple[RunDataset, ...], user_id: UUID | None
) -> tuple[RunDataset, ...]:
    """The ``datasets`` RLS shows ``user_id`` now."""
    if not datasets or user_id is None:
        return ()
    async with thread_safe_user_session(user_id) as session:
        visible = set(
            await session.scalars(
                select(Dataset.id).where(
                    Dataset.id.in_([dataset.dataset_id for dataset in datasets])
                )
            )
        )
    return tuple(dataset for dataset in datasets if dataset.dataset_id in visible)
