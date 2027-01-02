"""Tests for openscientist.artifact_packager module."""

import json
import stat
import zipfile

import pytest

from openscientist.artifact_packager import (
    EXCLUDED_FILES_MANIFEST,
    MAX_ARTIFACT_FILE_SIZE_BYTES,
    PROVENANCE_FILE,
    artifact_file,
    create_artifacts_zip_file,
)


def _open_zip(job_dir) -> zipfile.ZipFile:
    archive_path = job_dir / "artifacts.zip"
    create_artifacts_zip_file(job_dir, archive_path, "j1")
    return zipfile.ZipFile(archive_path)


class TestCreateArtifactsZipFile:
    def test_creates_valid_zip(self, tmp_path):
        (tmp_path / "report.md").write_text("# Report")
        (tmp_path / "config.json").write_text('{"job_id": "j1"}')
        archive_path = tmp_path / "artifacts.zip"

        written = create_artifacts_zip_file(tmp_path, archive_path, "j1")

        assert written == 1
        assert archive_path.exists()
        with zipfile.ZipFile(archive_path) as zf:
            names = zf.namelist()
            assert "report.md" in names
            assert "config.json" not in names

    def test_excludes_git_and_pycache(self, tmp_path):
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main")
        (tmp_path / "__pycache__").mkdir()
        (tmp_path / "__pycache__" / "mod.pyc").write_bytes(b"\x00")
        (tmp_path / "keep.txt").write_text("keep")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
            assert "keep.txt" in names
            assert not any(".git" in n for n in names)
            assert not any("__pycache__" in n for n in names)

    def test_excludes_codex_runtime_state(self, tmp_path):
        codex_home = tmp_path / ".codex"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text('OPENSCIENTIST_SECRET_KEY = "placeholder"')
        (codex_home / "auth.json").write_text('{"tokens": "placeholder"}')
        (tmp_path / "report.md").write_text("# Report")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
            assert "report.md" in names
            assert not any(name == ".codex" or name.startswith(".codex/") for name in names)

    def test_excludes_omp_runtime_state_and_credential_vault(self, tmp_path):
        """The omp harness writes its MCP config and a copy of the credential
        vault into the job dir, so neither may reach a downloadable archive."""
        omp_dir = tmp_path / ".omp"
        omp_dir.mkdir()
        (omp_dir / "mcp.json").write_text('{"env": {"OPENSCIENTIST_EXEC_TOKEN": "job-1.tok"}}')
        (omp_dir / "session").mkdir()
        (omp_dir / "session" / "turn.jsonl").write_text("{}")
        vault = tmp_path / ".omp-home"
        vault.mkdir()
        (vault / "agent.db").write_bytes(b"SQLite format 3\x00")
        (tmp_path / "report.md").write_text("# Report")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
        assert "report.md" in names
        assert not any(n == ".omp" or n.startswith(".omp/") for n in names)
        assert not any(n == ".omp-home" or n.startswith(".omp-home/") for n in names)

    def test_no_skill_directory_of_any_backend_reaches_the_archive(self, tmp_path):
        from openscientist.agent.claude_code_agent import ClaudeCodeAgent
        from openscientist.agent.codex_agent import CodexAgent
        from openscientist.agent.omp_agent import OmpAgent

        written = []
        for agent_class in (ClaudeCodeAgent, CodexAgent, OmpAgent):
            assert agent_class.skills_subdir is not None
            path = f"{agent_class.skills_subdir}/domain--lake/references/databases.md"
            (tmp_path / path).parent.mkdir(parents=True)
            (tmp_path / path).write_text("# Databases")
            written.append(path)
        (tmp_path / "report.md").write_text("# Report")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
        assert names == ["report.md"]
        for path in written:
            assert artifact_file(tmp_path, path) is None

    def test_chat_turn_files_never_reach_the_archive(self, tmp_path):
        """A chat turn's request and response carry the owner's conversation, so
        neither the archive nor the single-file route may ship them."""
        (tmp_path / ".chat_request_ab12cd34.json").write_text('{"history": ["secret"]}')
        (tmp_path / ".chat_response_ab12cd34.json").write_text('{"output": "secret"}')
        (tmp_path / "report.md").write_text("# Report")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
        assert "report.md" in names
        assert not any(n.startswith(".chat_") for n in names)
        assert artifact_file(tmp_path, ".chat_request_ab12cd34.json") is None
        assert artifact_file(tmp_path, ".chat_response_ab12cd34.json") is None

    def test_no_excluded_directory_ever_reaches_the_archive(self, tmp_path):
        """Guards the denylist itself: every entry must actually be pruned, so a
        future harness cannot add a directory here and leave it unenforced."""
        from openscientist.artifact_packager import _EXCLUDE_DIRS

        for name in _EXCLUDE_DIRS:
            excluded = tmp_path / name
            excluded.mkdir()
            (excluded / "secret.txt").write_text("credential")
        (tmp_path / "report.md").write_text("# Report")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
        assert "report.md" in names
        for name in _EXCLUDE_DIRS:
            assert not any(n == name or n.startswith(f"{name}/") for n in names), name

    def test_excludes_symlinks_to_runtime_state(self, tmp_path):
        codex_home = tmp_path / ".codex"
        codex_home.mkdir()
        auth_file = codex_home / "auth.json"
        auth_file.write_text('{"tokens": "placeholder"}')
        linked_artifact = tmp_path / "result.json"
        try:
            linked_artifact.symlink_to(auth_file)
        except OSError:
            pytest.skip("symlink creation is not available on this platform")

        with _open_zip(tmp_path) as zf:
            assert "result.json" not in zf.namelist()

    def test_excludes_directory_symlinks_to_runtime_state(self, tmp_path):
        codex_home = tmp_path / ".codex"
        codex_home.mkdir()
        (codex_home / "auth.json").write_text('{"tokens": "placeholder"}')
        linked_artifact_dir = tmp_path / "results"
        try:
            linked_artifact_dir.symlink_to(codex_home, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlink creation is not available on this platform")

        with _open_zip(tmp_path) as zf:
            assert not any(name.startswith("results/") for name in zf.namelist())

    def test_excludes_pytest_cache_and_node_modules(self, tmp_path):
        (tmp_path / ".pytest_cache").mkdir()
        (tmp_path / ".pytest_cache" / "v").write_text("data")
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "pkg").write_text("pkg")
        (tmp_path / "data.csv").write_text("a,b")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
            assert "data.csv" in names
            assert not any(".pytest_cache" in n for n in names)
            assert not any("node_modules" in n for n in names)

    def test_relative_paths_in_archive(self, tmp_path):
        sub = tmp_path / "data"
        sub.mkdir()
        (sub / "file.csv").write_text("x,y")
        (tmp_path / "report.md").write_text("# R")

        with _open_zip(tmp_path) as zf:
            names = zf.namelist()
            assert "data/file.csv" in names
            assert "report.md" in names
            assert not any(n.startswith("/") for n in names)

    def test_empty_directory(self, tmp_path):
        with _open_zip(tmp_path) as zf:
            assert zf.namelist() == []

    def test_unreadable_file_skipped(self, tmp_path):
        good = tmp_path / "good.txt"
        good.write_text("good")
        bad = tmp_path / "bad.txt"
        bad.write_text("bad")
        bad.chmod(0o000)

        try:
            with _open_zip(tmp_path) as zf:
                names = zf.namelist()
                assert "good.txt" in names
        finally:
            bad.chmod(stat.S_IRUSR | stat.S_IWUSR)


class TestOversizedFileExclusion:
    def test_oversized_file_excluded_small_file_kept(self, tmp_path):
        sub = tmp_path / "data"
        sub.mkdir()
        small = sub / "small.csv"
        small.write_text("a,b\n1,2\n")
        huge = sub / "huge_reference_data.jsonl"
        with open(huge, "wb") as f:
            f.seek(MAX_ARTIFACT_FILE_SIZE_BYTES + 1024)
            f.write(b"\0")
        archive_path = tmp_path / "artifacts.zip"

        written = create_artifacts_zip_file(tmp_path, archive_path, "j1")

        assert written == 1
        with zipfile.ZipFile(archive_path) as zf:
            names = zf.namelist()
            assert "data/small.csv" in names
            assert "data/huge_reference_data.jsonl" not in names
            assert EXCLUDED_FILES_MANIFEST in names
            manifest = zf.read(EXCLUDED_FILES_MANIFEST).decode()
            assert "data/huge_reference_data.jsonl" in manifest

    def test_manifest_names_the_missing_pdf_and_the_oversized_files(self, tmp_path):
        with open(tmp_path / "huge.bin", "wb") as f:
            f.seek(MAX_ARTIFACT_FILE_SIZE_BYTES + 1024)
            f.write(b"\0")
        archive_path = tmp_path / "artifacts.zip"

        create_artifacts_zip_file(
            tmp_path, archive_path, "j1", report_pdf_problem="The report took too long to render."
        )

        with zipfile.ZipFile(archive_path) as zf:
            assert zf.namelist() == [EXCLUDED_FILES_MANIFEST]
            manifest = zf.read(EXCLUDED_FILES_MANIFEST).decode()
        assert "final_report.pdf was left out" in manifest
        assert "The report took too long to render." in manifest
        assert "huge.bin" in manifest

    def test_no_manifest_when_nothing_excluded(self, tmp_path):
        (tmp_path / "report.md").write_text("# Report")

        with _open_zip(tmp_path) as zf:
            assert EXCLUDED_FILES_MANIFEST not in zf.namelist()

    def test_file_at_exactly_the_limit_is_kept(self, tmp_path):
        exact = tmp_path / "exact.bin"
        with open(exact, "wb") as f:
            f.seek(MAX_ARTIFACT_FILE_SIZE_BYTES - 1)
            f.write(b"\0")

        with _open_zip(tmp_path) as zf:
            assert "exact.bin" in zf.namelist()


class TestManifestNameCollision:
    def test_preexisting_file_with_manifest_name_is_not_bundled(self, tmp_path):
        (tmp_path / EXCLUDED_FILES_MANIFEST).write_text("not the real manifest")
        huge = tmp_path / "huge.bin"
        with open(huge, "wb") as f:
            f.seek(MAX_ARTIFACT_FILE_SIZE_BYTES + 1024)
            f.write(b"\0")

        with _open_zip(tmp_path) as zf:
            assert zf.namelist().count(EXCLUDED_FILES_MANIFEST) == 1
            manifest = zf.read(EXCLUDED_FILES_MANIFEST).decode()
            assert "huge.bin" in manifest
            assert "not the real manifest" not in manifest


class TestRunProvenance:
    """The archive carries the environment the run recorded, from the database."""

    _RECORDED = {"openscientist_commit": "abc123def456", "agent_harness": "omp"}

    def test_the_zip_carries_the_recorded_environment(self, tmp_path):
        (tmp_path / "report.md").write_text("# Report")
        archive_path = tmp_path / "artifacts.zip"
        create_artifacts_zip_file(tmp_path, archive_path, "j1", version_info=self._RECORDED)
        with zipfile.ZipFile(archive_path) as zf:
            assert json.loads(zf.read(PROVENANCE_FILE)) == self._RECORDED

    def test_a_run_that_recorded_nothing_adds_no_provenance(self, tmp_path):
        (tmp_path / "report.md").write_text("# Report")
        with _open_zip(tmp_path) as zf:
            assert PROVENANCE_FILE not in zf.namelist()

    def test_a_provenance_file_the_agent_wrote_is_not_shipped(self, tmp_path):
        """The job directory is agent-writable, so only the database's record counts."""
        (tmp_path / PROVENANCE_FILE).write_text('{"openscientist_commit": "forged"}')
        archive_path = tmp_path / "artifacts.zip"
        create_artifacts_zip_file(tmp_path, archive_path, "j1", version_info=self._RECORDED)
        with zipfile.ZipFile(archive_path) as zf:
            assert zf.namelist().count(PROVENANCE_FILE) == 1
            assert json.loads(zf.read(PROVENANCE_FILE)) == self._RECORDED
        with _open_zip(tmp_path) as zf:
            assert PROVENANCE_FILE not in zf.namelist()
        assert artifact_file(tmp_path, PROVENANCE_FILE) is None
