"""
Tests for skill ingestion service.

Tests SkillParser for markdown parsing, GitHubSkillIngester for API interactions
(with mocking), and LocalSkillIngester.
"""

import io
import re
import tarfile
import tempfile
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openscientist.database.models import Skill, SkillSource
from openscientist.skill_ingestion import (
    GitHubSkillIngester,
    LocalSkillIngester,
    SkillParseError,
    SkillParser,
)

# Resolved path to the real skills/ directory at project root
BUILTIN_SKILLS_DIR = Path(__file__).parent.parent / "skills"


def build_repo_tarball(files: Mapping[str, str | bytes], root: str = "owner-repo-sha") -> bytes:
    """Build an in-memory tarball matching GitHub's tarball layout."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=f"{root}/{path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def skill_markdown(name: str, *, category: str | None = None, slug: str | None = None) -> str:
    """A SKILL.md whose category and slug come from its directory unless given."""
    front = [f"name: {name}"]
    if category:
        front.append(f"category: {category}")
    if slug:
        front.append(f"slug: {slug}")
    return "---\n" + "\n".join(front) + f"\n---\n\n# {name}\n"


async def sync_github_files(
    db_session: AsyncSession, source: SkillSource, files: Mapping[str, str | bytes], commit_sha: str
) -> dict[str, int]:
    """Sync ``source`` against a repository holding ``files`` at ``commit_sha``."""
    tarball = build_repo_tarball(files)

    def respond(url: str, **_kwargs: object) -> MagicMock:
        response = MagicMock()
        response.raise_for_status = MagicMock()
        if "commits" in url:
            response.json.return_value = {"sha": commit_sha}
        else:
            response.content = tarball
        return response

    ingester = GitHubSkillIngester()
    with patch.object(ingester, "_get_client") as get_client:
        client = AsyncMock()
        client.get.side_effect = respond
        get_client.return_value = client
        try:
            return await ingester.sync_source(db_session, source)
        finally:
            await ingester.close()


async def github_source(db_session: AsyncSession, name: str, skills_path: str) -> SkillSource:
    source = SkillSource(
        name=name,
        source_type="github",
        url="https://github.com/K-Dense-AI/scientific-agent-skills",
        branch="main",
        skills_path=skills_path,
        is_enabled=True,
    )
    db_session.add(source)
    await db_session.commit()
    await db_session.refresh(source)
    return source


async def source_skills(db_session: AsyncSession, source: SkillSource) -> dict[str, Skill]:
    result = await db_session.execute(
        select(Skill).where(Skill.source_id == source.id).execution_options(populate_existing=True)
    )
    return {skill.slug: skill for skill in result.scalars().all()}


def skill_directory(root: str, reference: str) -> dict[str, str | bytes]:
    """A lakehouse skill with a reference, a script, a binary asset and a nested skill."""
    return {
        f"{root}/lake/SKILL.md": skill_markdown("lake", category="domain"),
        f"{root}/lake/references/databases.md": reference,
        f"{root}/lake/scripts/query.sh": '#!/bin/sh\ncurl "$1"\n',
        f"{root}/lake/assets/logo.png": b"\x89PNG\r\n\x1a\n\x00\x00\xff",
        f"{root}/lake/kbase/SKILL.md": skill_markdown("kbase", category="domain"),
        f"{root}/lake/kbase/references/api.md": "# API",
    }


SHIPPED_LAKE_FILES = {
    "references/databases.md": "# GOLD",
    "scripts/query.sh": '#!/bin/sh\ncurl "$1"\n',
}


class TestSkillParser:
    """Tests for SkillParser."""

    def test_parse_valid_skill(self, sample_skill_markdown: str):
        """Test parsing a valid skill markdown file."""
        parser = SkillParser()
        parsed = parser.parse_content(sample_skill_markdown, "skills/testing/test-skill.md")

        assert parsed.name == "Test Skill"
        assert parsed.category == "testing"
        assert parsed.description == "A skill for testing purposes"
        assert parsed.tags == ["test", "example"]
        assert "# Test Skill" in parsed.content
        assert parsed.slug == "test-skill"  # Derived from filename
        assert len(parsed.content_hash) == 64  # SHA256 hex

    def test_parse_missing_frontmatter(self):
        """Test parsing fails without frontmatter."""
        parser = SkillParser()
        content = "# Just Markdown\n\nNo frontmatter here."

        with pytest.raises(SkillParseError, match="Missing or malformed YAML frontmatter"):
            parser.parse_content(content, "test.md")

    def test_parse_missing_name(self):
        """Test parsing fails without name field."""
        parser = SkillParser()
        content = """---
category: testing
---

# Content
"""

        with pytest.raises(SkillParseError, match="Missing 'name'"):
            parser.parse_content(content, "test.md")

    def test_parse_missing_category_no_path(self):
        """Test parsing fails without category when path has no parent directory."""
        parser = SkillParser()
        content = """---
name: Test Skill
---

# Content
"""
        # Single-component path can't derive category from parent directory
        with pytest.raises(SkillParseError, match="cannot derive from path"):
            parser.parse_content(content, "test.md")

    def test_derive_category_from_path(self):
        """Test category is derived from parent directory when not in frontmatter."""
        parser = SkillParser()
        content = """---
name: BioPython Analysis
---

# BioPython Analysis

Skill content here.
"""
        # Path: scientific-skills/biopython/SKILL.md -> category = "biopython"
        parsed = parser.parse_content(content, "scientific-skills/biopython/SKILL.md")
        assert parsed.category == "biopython"

    def test_derive_slug_from_directory_for_skill_md(self):
        """Test slug is derived from parent directory for SKILL.md files."""
        parser = SkillParser()
        content = """---
name: PubChem Tools
category: pubchem
---

# PubChem Tools

Skill content.
"""
        # For SKILL.md files, slug should come from parent directory
        parsed = parser.parse_content(content, "scientific-skills/pubchem/SKILL.md")
        assert parsed.slug == "pubchem"

        # For regular filenames, slug should come from filename
        parsed2 = parser.parse_content(content, "scientific-skills/pubchem/analysis.md")
        assert parsed2.slug == "analysis"

    def test_parse_invalid_yaml(self):
        """Test parsing fails with invalid YAML."""
        parser = SkillParser()
        content = """---
name: Test Skill
category: [invalid yaml
---

# Content
"""

        with pytest.raises(SkillParseError, match="Invalid YAML"):
            parser.parse_content(content, "test.md")

    def test_parse_custom_slug(self):
        """Test parsing with custom slug in frontmatter."""
        parser = SkillParser()
        content = """---
name: Test Skill
category: testing
slug: custom-slug
---

# Content
"""
        parsed = parser.parse_content(content, "different-name.md")
        assert parsed.slug == "custom-slug"

    def test_parse_file(self, tmp_path: Path, sample_skill_markdown: str):
        """Test parsing from file."""
        skill_file = tmp_path / "test-skill.md"
        skill_file.write_text(sample_skill_markdown)

        parser = SkillParser()
        parsed = parser.parse_file(skill_file)

        assert parsed.name == "Test Skill"
        assert parsed.slug == "test-skill"

    def test_content_hash_deterministic(self):
        """Test that content hash is deterministic."""
        parser = SkillParser()
        content = """---
name: Test
category: test
---

Content
"""
        parsed1 = parser.parse_content(content, "test.md")
        parsed2 = parser.parse_content(content, "test.md")

        assert parsed1.content_hash == parsed2.content_hash

    def test_content_hash_changes_with_content(self):
        """Test that content hash changes when content changes."""
        parser = SkillParser()
        content1 = """---
name: Test
category: test
---

Content 1
"""
        content2 = """---
name: Test
category: test
---

Content 2
"""
        parsed1 = parser.parse_content(content1, "test.md")
        parsed2 = parser.parse_content(content2, "test.md")

        assert parsed1.content_hash != parsed2.content_hash


class TestGitHubSkillIngester:
    """Tests for GitHubSkillIngester with mocked HTTP."""

    def test_parse_github_url(self):
        """Test parsing GitHub URLs."""
        ingester = GitHubSkillIngester()

        # Standard URL
        owner, repo = ingester._parse_github_url("https://github.com/owner/repo")
        assert owner == "owner"
        assert repo == "repo"

        # URL with .git suffix
        owner, repo = ingester._parse_github_url("https://github.com/owner/repo.git")
        assert owner == "owner"
        assert repo == "repo"

        # URL with trailing slash
        owner, repo = ingester._parse_github_url("https://github.com/owner/repo/")
        assert owner == "owner"
        assert repo == "repo"

    def test_parse_invalid_github_url(self):
        """Test parsing invalid GitHub URLs."""
        ingester = GitHubSkillIngester()

        with pytest.raises(ValueError, match="Invalid GitHub URL"):
            ingester._parse_github_url("https://gitlab.com/owner/repo")

        with pytest.raises(ValueError, match="Invalid GitHub URL"):
            ingester._parse_github_url("not-a-url")

    @pytest.mark.asyncio
    async def test_get_latest_commit(self):
        """Test getting latest commit SHA."""
        ingester = GitHubSkillIngester()

        with patch.object(ingester, "_get_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.json.return_value = {"sha": "abc123def456"}
            mock_response.raise_for_status = MagicMock()
            mock_client.get.return_value = mock_response
            mock_get_client.return_value = mock_client

            sha = await ingester.get_latest_commit("owner", "repo", "main")

            assert sha == "abc123def456"
            mock_client.get.assert_called_once()

        await ingester.close()

    @pytest.mark.asyncio
    async def test_github_get_sleeps_between_requests(self):
        """Test that GitHub requests are paced with a minimum delay."""
        ingester = GitHubSkillIngester()
        ingester._last_request_at = 100.0

        with (
            patch.object(ingester, "_get_client") as mock_get_client,
            patch("openscientist.skill_ingestion.time.monotonic", return_value=100.25),
            patch(
                "openscientist.skill_ingestion.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            mock_response = MagicMock(status_code=200, headers={})
            mock_client.get.return_value = mock_response
            mock_get_client.return_value = mock_client

            response = await ingester._github_get("https://api.github.com/test")

            assert response is mock_response
            mock_sleep.assert_awaited_once_with(0.75)

        await ingester.close()

    @pytest.mark.asyncio
    async def test_github_get_retries_after_429(self):
        """Test that GitHub requests honor Retry-After on 429 responses."""
        ingester = GitHubSkillIngester()

        with (
            patch.object(ingester, "_get_client") as mock_get_client,
            patch("openscientist.skill_ingestion.time.monotonic", side_effect=[1.0, 2.0]),
            patch(
                "openscientist.skill_ingestion.asyncio.sleep", new_callable=AsyncMock
            ) as mock_sleep,
        ):
            mock_client = AsyncMock()
            rate_limited = MagicMock(status_code=429, headers={"Retry-After": "2"})
            success = MagicMock(status_code=200, headers={})
            mock_client.get.side_effect = [rate_limited, success]
            mock_get_client.return_value = mock_client

            response = await ingester._github_get("https://api.github.com/test")

            assert response is success
            assert mock_client.get.call_count == 2
            mock_sleep.assert_awaited_once_with(2.0)

        await ingester.close()

    def test_extract_skill_files_from_archive(self):
        """Test filtering SKILL.md files out of a repository tarball."""
        ingester = GitHubSkillIngester()
        archive_bytes = build_repo_tarball(
            {
                "scientific-skills/biopython/SKILL.md": "---\nname: BioPython\n---\n",
                "scientific-skills/biopython/examples.md": "example",
                "scientific-skills/pubchem/SKILL.md": "---\nname: PubChem\n---\n",
                "README.md": "repo readme",
            }
        )

        files = ingester._extract_skill_files_from_archive(archive_bytes, "scientific-skills")

        assert [(skill.path, skill.files) for skill in files] == [
            ("scientific-skills/biopython/SKILL.md", {"examples.md": "example"}),
            ("scientific-skills/pubchem/SKILL.md", {}),
        ]

    @pytest.mark.asyncio
    async def test_github_ingester_end_to_end_with_kdense_format(
        self,
        db_session: AsyncSession,
    ):
        """Test end-to-end GitHub skill ingestion with K-Dense format.

        Verifies that:
        - Mocked GitHub API returns a tarball with SKILL.md files
        - Parser correctly derives category and slug from directory structure
        - Skills are created in database with correct fields
        - Reference files (non-SKILL.md) are filtered out
        """
        ingester = GitHubSkillIngester()

        # Mock skill file contents (K-Dense format: no category in frontmatter)
        biopython_content = """---
name: BioPython Analysis
description: Analyze biological sequences with BioPython
tags:
  - biology
  - sequences
---

# BioPython Analysis

Use BioPython for sequence analysis.
"""
        pubchem_content = """---
name: PubChem Tools
description: Query chemical compound data from PubChem
tags:
  - chemistry
  - compounds
---

# PubChem Tools

Access PubChem compound data.
"""
        tarball_bytes = build_repo_tarball(
            {
                "scientific-skills/biopython/SKILL.md": biopython_content,
                "scientific-skills/pubchem/SKILL.md": pubchem_content,
                "scientific-skills/biopython/examples.md": "not a skill",
            }
        )

        def mock_get_response(url, **_kwargs):
            """Return appropriate mock response based on URL."""
            response = MagicMock()
            response.raise_for_status = MagicMock()

            if "commits" in url:
                response.json.return_value = {"sha": "abc123def456"}
            elif "tarball" in url:
                response.content = tarball_bytes
            else:
                response.content = b""

            return response

        # Create source
        source = SkillSource(
            name="K-Dense Scientific Skills",
            source_type="github",
            url="https://github.com/K-Dense-AI/claude-scientific-skills",
            branch="main",
            skills_path="scientific-skills",
            is_enabled=True,
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)

        with patch.object(ingester, "_get_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get.side_effect = mock_get_response
            mock_get_client.return_value = mock_client

            stats = await ingester.sync_source(db_session, source)

            # Verify stats
            assert stats["created"] == 2
            assert stats["errors"] == 0
            requested_urls = [call.args[0] for call in mock_client.get.call_args_list]
            assert all("raw.githubusercontent.com" not in url for url in requested_urls)

            # Verify skills were created with correct fields
            stmt = select(Skill).where(Skill.source_id == source.id)
            result = await db_session.execute(stmt)
            skills = {s.slug: s for s in result.scalars().all()}

            assert len(skills) == 2

            # Check biopython skill
            assert "biopython" in skills
            biopython = skills["biopython"]
            assert biopython.name == "BioPython Analysis"
            assert biopython.category == "biopython"  # Derived from directory
            assert biopython.description == "Analyze biological sequences with BioPython"
            assert "biology" in biopython.tags

            # Check pubchem skill
            assert "pubchem" in skills
            pubchem = skills["pubchem"]
            assert pubchem.name == "PubChem Tools"
            assert pubchem.category == "pubchem"  # Derived from directory
            assert pubchem.description == "Query chemical compound data from PubChem"

        await ingester.close()

    @pytest.mark.asyncio
    async def test_sync_skips_when_commit_sha_unchanged(
        self,
        db_session: AsyncSession,
    ):
        """Test that sync short-circuits when commit SHA is unchanged."""
        ingester = GitHubSkillIngester()

        source = SkillSource(
            name="Cached Source",
            source_type="github",
            url="https://github.com/owner/repo",
            branch="main",
            skills_path="skills",
            is_enabled=True,
            last_commit_sha="abc123def456",
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)

        with patch.object(ingester, "_get_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_response = MagicMock()
            mock_response.json.return_value = {"sha": "abc123def456"}
            mock_response.raise_for_status = MagicMock()
            mock_client.get.return_value = mock_response
            mock_get_client.return_value = mock_client

            stats = await ingester.sync_source(db_session, source)

            assert stats["skipped_reason"] == "commit_unchanged"
            assert stats["created"] == 0
            assert stats["updated"] == 0
            # Only 1 API call (commit check), no tree listing or file downloads
            assert mock_client.get.call_count == 1

        await ingester.close()

    @pytest.mark.asyncio
    async def test_sync_force_bypasses_sha_check(
        self,
        db_session: AsyncSession,
    ):
        """Test that force=True bypasses the commit SHA short-circuit."""
        ingester = GitHubSkillIngester()

        source = SkillSource(
            name="Forced Source",
            source_type="github",
            url="https://github.com/owner/repo",
            branch="main",
            skills_path="skills",
            is_enabled=True,
            last_commit_sha="abc123def456",
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)

        tarball_bytes = build_repo_tarball({})  # Empty archive, no skill files

        def mock_get_response(url, **_kwargs):
            response = MagicMock()
            response.raise_for_status = MagicMock()
            if "commits" in url:
                response.json.return_value = {"sha": "abc123def456"}
            elif "tarball" in url:
                response.content = tarball_bytes
            return response

        with patch.object(ingester, "_get_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get.side_effect = mock_get_response
            mock_get_client.return_value = mock_client

            stats = await ingester.sync_source(db_session, source, force=True)

            assert "skipped_reason" not in stats
            # 2 API calls: commit check + tarball fetch
            assert mock_client.get.call_count == 2

        await ingester.close()

    @pytest.mark.asyncio
    async def test_sync_proceeds_when_commit_sha_changed(
        self,
        db_session: AsyncSession,
    ):
        """Test that sync proceeds when commit SHA differs from stored."""
        ingester = GitHubSkillIngester()

        source = SkillSource(
            name="Changed Source",
            source_type="github",
            url="https://github.com/owner/repo",
            branch="main",
            skills_path="skills",
            is_enabled=True,
            last_commit_sha="old_sha_000",
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)

        tarball_bytes = build_repo_tarball({})  # Empty archive, no skill files

        def mock_get_response(url, **_kwargs):
            response = MagicMock()
            response.raise_for_status = MagicMock()
            if "commits" in url:
                response.json.return_value = {"sha": "new_sha_999"}
            elif "tarball" in url:
                response.content = tarball_bytes
            return response

        with patch.object(ingester, "_get_client") as mock_get_client:
            mock_client = AsyncMock()
            mock_client.get.side_effect = mock_get_response
            mock_get_client.return_value = mock_client

            stats = await ingester.sync_source(db_session, source)

            assert "skipped_reason" not in stats
            # 2 API calls: commit check + tarball fetch
            assert mock_client.get.call_count == 2

        await ingester.close()

    @pytest.mark.asyncio
    async def test_sync_ships_the_text_files_of_each_skill_directory(
        self, db_session: AsyncSession
    ):
        source = await github_source(db_session, "Skill Files", "skills")
        escaping: dict[str, str | bytes] = {
            "skills/lake/references/../../../escape.md": "outside the skill"
        }
        await sync_github_files(
            db_session, source, skill_directory("skills", "# GOLD") | escaping, "sha-1"
        )

        skills = await source_skills(db_session, source)
        assert skills["lake"].files == SHIPPED_LAKE_FILES
        assert skills["kbase"].files == {"references/api.md": "# API"}

        stats = await sync_github_files(
            db_session, source, skill_directory("skills", "# GOLD and IMG"), "sha-2"
        )

        assert stats["updated"] == 1
        skills = await source_skills(db_session, source)
        assert skills["lake"].files["references/databases.md"] == "# GOLD and IMG"

    @pytest.mark.asyncio
    async def test_a_renamed_skills_path_moves_existing_skills_in_place(
        self, db_session: AsyncSession
    ):
        source = await github_source(db_session, "Renamed Path", "scientific-skills")
        names = {"biopython": "BioPython", "pubchem": "PubChem"}
        await sync_github_files(
            db_session,
            source,
            {f"scientific-skills/{d}/SKILL.md": skill_markdown(n) for d, n in names.items()},
            "sha-before-rename",
        )
        ids = {slug: skill.id for slug, skill in (await source_skills(db_session, source)).items()}

        source.skills_path = "skills"
        source.last_commit_sha = None
        await db_session.commit()
        stats = await sync_github_files(
            db_session,
            source,
            {f"skills/{d}/SKILL.md": skill_markdown(n) for d, n in names.items()},
            "sha-after-rename",
        )

        assert (stats["created"], stats["updated"], stats["errors"]) == (0, 2, 0)
        skills = await source_skills(db_session, source)
        assert {slug: skill.id for slug, skill in skills.items()} == ids
        assert {skill.source_path for skill in skills.values()} == {
            "skills/biopython/SKILL.md",
            "skills/pubchem/SKILL.md",
        }
        assert {(skill.is_enabled, skill.version) for skill in skills.values()} == {(True, 1)}
        assert source.last_commit_sha == "sha-after-rename"

    @pytest.mark.asyncio
    async def test_an_edited_skill_updates_in_place_with_a_new_version(
        self, db_session: AsyncSession
    ):
        source = await github_source(db_session, "Edited Source", "skills")
        await sync_github_files(
            db_session, source, {"skills/rdkit/SKILL.md": skill_markdown("RDKit")}, "sha-1"
        )
        before = (await source_skills(db_session, source))["rdkit"]
        before_id = before.id

        stats = await sync_github_files(
            db_session, source, {"skills/rdkit/SKILL.md": skill_markdown("RDKit 2")}, "sha-2"
        )

        assert (stats["updated"], stats["unchanged"]) == (1, 0)
        after = (await source_skills(db_session, source))["rdkit"]
        assert (after.id, after.name, after.version, after.commit_sha) == (
            before_id,
            "RDKit 2",
            2,
            "sha-2",
        )

    @pytest.mark.asyncio
    async def test_a_colliding_file_is_an_error_and_the_rest_still_sync(
        self, db_session: AsyncSession
    ):
        other = await github_source(db_session, "Other Source", "skills")
        await sync_github_files(
            db_session, other, {"skills/pubchem/SKILL.md": skill_markdown("PubChem")}, "sha-other"
        )
        source = await github_source(db_session, "Colliding Source", "skills")

        stats = await sync_github_files(
            db_session,
            source,
            {
                "skills/biopython/SKILL.md": skill_markdown("BioPython"),
                "skills/pubchem/SKILL.md": skill_markdown("PubChem again"),
                "skills/rdkit/SKILL.md": skill_markdown("RDKit"),
            },
            "sha-collision",
        )

        assert (stats["created"], stats["errors"]) == (2, 1)
        assert set(await source_skills(db_session, source)) == {"biopython", "rdkit"}
        assert (await source_skills(db_session, other))["pubchem"].name == "PubChem"
        assert source.last_commit_sha == "sha-collision"

    @pytest.mark.asyncio
    async def test_two_files_naming_one_skill_never_trade_the_row(self, db_session: AsyncSession):
        source = await github_source(db_session, "Duplicate Names", "skills")
        files = {
            "skills/a/SKILL.md": skill_markdown("First", category="tools", slug="shared"),
            "skills/b/SKILL.md": skill_markdown("Second", category="tools", slug="shared"),
        }

        first = await sync_github_files(db_session, source, files, "sha-1")
        owner = (await source_skills(db_session, source))["shared"]
        second = await sync_github_files(db_session, source, files, "sha-2")

        assert (first["created"], first["errors"]) == (1, 1)
        assert (second["updated"], second["errors"]) == (0, 1)
        after = (await source_skills(db_session, source))["shared"]
        assert (after.id, after.source_path) == (owner.id, owner.source_path)

    @pytest.mark.asyncio
    async def test_a_skill_gone_from_the_commit_is_disabled_until_it_returns(
        self, db_session: AsyncSession
    ):
        source = await github_source(db_session, "Shrinking Source", "skills")
        everything = {
            "skills/biopython/SKILL.md": skill_markdown("BioPython"),
            "skills/pubchem/SKILL.md": skill_markdown("PubChem"),
            "skills/rdkit/SKILL.md": skill_markdown("RDKit"),
        }
        await sync_github_files(db_session, source, everything, "sha-all")
        ids = {slug: skill.id for slug, skill in (await source_skills(db_session, source)).items()}

        await sync_github_files(
            db_session,
            source,
            {
                "skills/biopython/SKILL.md": skill_markdown("BioPython"),
                "skills/rdkit/SKILL.md": "no frontmatter, so this file fails to parse",
            },
            "sha-without-pubchem",
        )
        enabled = {
            slug: s.is_enabled for slug, s in (await source_skills(db_session, source)).items()
        }
        assert enabled == {"biopython": True, "pubchem": False, "rdkit": True}

        await sync_github_files(db_session, source, everything, "sha-all-again")
        skills = await source_skills(db_session, source)
        assert {slug: (s.id, s.is_enabled) for slug, s in skills.items()} == {
            slug: (skill_id, True) for slug, skill_id in ids.items()
        }


class TestLocalSkillIngester:
    """Tests for LocalSkillIngester."""

    @pytest.mark.asyncio
    async def test_sync_local_source(
        self,
        db_session: AsyncSession,
        sample_skill_markdown: str,
    ):
        """Test syncing skills from local directory."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create skill files (must be SKILL.md in subdirectory)
            skills_dir = Path(tmpdir) / "skills"
            skill_subdir = skills_dir / "testing"
            skill_subdir.mkdir(parents=True)

            (skill_subdir / "SKILL.md").write_text(sample_skill_markdown)

            # Create source
            source = SkillSource(
                name="Local Test",
                source_type="local",
                path=tmpdir,
                skills_path="skills",
                is_enabled=True,
            )
            db_session.add(source)
            await db_session.commit()
            await db_session.refresh(source)

            # Sync
            ingester = LocalSkillIngester()
            stats = await ingester.sync_source(db_session, source)

            assert stats["created"] == 1
            assert stats["updated"] == 0
            assert stats["unchanged"] == 0
            assert stats["errors"] == 0

            # Verify skill was created
            stmt = select(Skill).where(Skill.source_id == source.id)
            result = await db_session.execute(stmt)
            skills = list(result.scalars().all())

            assert len(skills) == 1
            assert skills[0].name == "Test Skill"
            assert skills[0].category == "testing"

    @pytest.mark.asyncio
    async def test_sync_local_source_update(
        self,
        db_session: AsyncSession,
        sample_skill_markdown: str,
    ):
        """Test updating skills on re-sync."""
        with tempfile.TemporaryDirectory() as tmpdir:
            skills_dir = Path(tmpdir) / "skills"
            skill_subdir = skills_dir / "testing"
            skill_subdir.mkdir(parents=True)
            skill_file = skill_subdir / "SKILL.md"
            skill_file.write_text(sample_skill_markdown)

            # Create source
            source = SkillSource(
                name="Local Test",
                source_type="local",
                path=tmpdir,
                skills_path="skills",
                is_enabled=True,
            )
            db_session.add(source)
            await db_session.commit()
            await db_session.refresh(source)

            # Initial sync
            ingester = LocalSkillIngester()
            stats1 = await ingester.sync_source(db_session, source)
            assert stats1["created"] == 1

            # Sync again without changes
            stats2 = await ingester.sync_source(db_session, source)
            assert stats2["unchanged"] == 1

            # Modify file and sync
            new_content = sample_skill_markdown.replace(
                "This is the skill content.",
                "Updated content here.",
            )
            skill_file.write_text(new_content)

            stats3 = await ingester.sync_source(db_session, source)
            assert stats3["updated"] == 1

    @pytest.mark.asyncio
    async def test_sync_ships_the_text_files_of_each_skill_directory(
        self, db_session: AsyncSession, tmp_path: Path
    ):
        def lay_out(reference: str) -> None:
            for path, content in skill_directory("skills", reference).items():
                (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, str):
                    (tmp_path / path).write_text(content)
                else:
                    (tmp_path / path).write_bytes(content)

        lay_out("# GOLD")
        source = SkillSource(
            name="Local Skill Files",
            source_type="local",
            path=str(tmp_path),
            skills_path="skills",
            is_enabled=True,
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)
        ingester = LocalSkillIngester()

        await ingester.sync_source(db_session, source)

        skills = await source_skills(db_session, source)
        assert skills["lake"].files == SHIPPED_LAKE_FILES
        assert skills["kbase"].files == {"references/api.md": "# API"}

        lay_out("# GOLD and IMG")
        stats = await ingester.sync_source(db_session, source)

        assert stats["updated"] == 1
        skills = await source_skills(db_session, source)
        assert skills["lake"].files["references/databases.md"] == "# GOLD and IMG"

    @pytest.mark.asyncio
    async def test_sync_invalid_source_type(self, db_session: AsyncSession):
        """Test that syncing with wrong source type raises error."""
        source = SkillSource(
            name="GitHub Source",
            source_type="github",  # Wrong type for LocalSkillIngester
            url="https://github.com/test/repo",
            is_enabled=True,
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)

        ingester = LocalSkillIngester()

        with pytest.raises(ValueError, match="not a local source"):
            await ingester.sync_source(db_session, source)


class TestBuiltinSkillsIngestion:
    """Integration tests for loading the real built-in skills from skills/."""

    @pytest.mark.asyncio
    async def test_builtin_skills_load(self, db_session: AsyncSession):
        """Test that all built-in SKILL.md files ingest successfully."""
        assert BUILTIN_SKILLS_DIR.is_dir(), f"skills dir not found: {BUILTIN_SKILLS_DIR}"

        source = SkillSource(
            name="Built-in Skills Integration Test",
            source_type="local",
            path=str(BUILTIN_SKILLS_DIR),
            is_enabled=True,
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)

        ingester = LocalSkillIngester()
        stats = await ingester.sync_source(db_session, source)

        assert stats["errors"] == 0
        assert stats["created"] == 12

        # Verify all expected slugs are present
        stmt = select(Skill).where(Skill.source_id == source.id)
        result = await db_session.execute(stmt)
        skills = {s.slug: s for s in result.scalars().all()}

        expected_slugs = {
            "data-science",
            "genomics",
            "jgi-lakehouse",
            "kbase-query",
            "metabolomics",
            "phenix-tools-reference",
            "hypothesis-generation",
            "null-first",
            "prioritization",
            "report-rules",
            "result-interpretation",
            "stopping-criteria",
        }
        assert set(skills.keys()) == expected_slugs

        # Verify 6 domain + 6 workflow category split
        domain_skills = [s for s in skills.values() if s.category == "domain"]
        workflow_skills = [s for s in skills.values() if s.category == "workflow"]
        assert len(domain_skills) == 6
        assert len(workflow_skills) == 6

        # Spot-check one skill's metadata
        genomics = skills["genomics"]
        assert genomics.name == "genomics"
        assert genomics.description == "Genomics and transcriptomics analysis strategies"

        phenix_reference = skills["phenix-tools-reference"]
        assert phenix_reference.name == "phenix-tools-reference"
        assert (
            phenix_reference.description
            == "Reference of available Phenix commands for structural biology analysis"
        )

    @pytest.mark.asyncio
    async def test_every_builtin_file_reaches_the_agent(self, db_session: AsyncSession):
        source = SkillSource(
            name="Built-in Skill Files",
            source_type="local",
            path=str(BUILTIN_SKILLS_DIR),
            is_enabled=True,
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)

        await LocalSkillIngester().sync_source(db_session, source)

        skills = (await db_session.scalars(select(Skill).where(Skill.source_id == source.id))).all()
        shipped = {
            (Path(skill.source_path or "").parent / relative).as_posix()
            for skill in skills
            for relative in [*skill.files, "SKILL.md"]
        }
        on_disk = {
            path.relative_to(BUILTIN_SKILLS_DIR).as_posix()
            for path in BUILTIN_SKILLS_DIR.rglob("*")
            if path.is_file()
        }
        assert on_disk == shipped
        for skill in skills:
            for link in re.findall(r"\]\(((?:references|scripts)/[^)]+)\)", skill.content):
                assert link in skill.files, (skill.slug, link)
