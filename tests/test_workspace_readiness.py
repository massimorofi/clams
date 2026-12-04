"""Unit tests for clams.workspace_readiness."""
from __future__ import annotations

from clams.workspace_readiness import (
    WorkspaceReadiness,
    WorkspaceStatus,
    check_workspace_readiness,
)


class TestMissing:
    def test_nonexistent_path_is_missing(self, tmp_path):
        target = tmp_path / "does-not-exist"
        result = check_workspace_readiness(target)
        assert result.status == WorkspaceStatus.MISSING

    def test_missing_result_carries_path(self, tmp_path):
        target = tmp_path / "does-not-exist"
        result = check_workspace_readiness(target)
        assert result.path == str(target)
        assert result.is_ready is False

    def test_missing_accepts_str_path(self, tmp_path):
        target = str(tmp_path / "nope")
        result = check_workspace_readiness(target)
        assert result.status == "missing"
        assert result.path == target


class TestEmpty:
    def test_empty_directory_is_empty(self, tmp_path):
        target = tmp_path / "checkout"
        target.mkdir()
        result = check_workspace_readiness(target)
        assert result.status == WorkspaceStatus.EMPTY

    def test_empty_result_carries_path(self, tmp_path):
        target = tmp_path / "checkout"
        target.mkdir()
        result = check_workspace_readiness(target)
        assert result.path == str(target)
        assert result.is_ready is False

    def test_non_directory_path_is_empty(self, tmp_path):
        target = tmp_path / "not-a-dir"
        target.write_text("squatting file")
        result = check_workspace_readiness(target)
        assert result.status == "empty"


class TestReady:
    def test_populated_directory_is_ready(self, tmp_path):
        target = tmp_path / "checkout"
        target.mkdir()
        (target / "file.txt").write_text("content")
        result = check_workspace_readiness(target)
        assert result.status == WorkspaceStatus.READY

    def test_directory_with_hidden_entry_is_ready(self, tmp_path):
        target = tmp_path / "checkout"
        target.mkdir()
        (target / ".git").mkdir()
        result = check_workspace_readiness(target)
        assert result.status == "ready"
        assert result.is_ready is True

    def test_ready_result_carries_path(self, tmp_path):
        target = tmp_path / "checkout"
        target.mkdir()
        (target / "file.txt").write_text("content")
        result = check_workspace_readiness(target)
        assert result.path == str(target)


class TestResultShape:
    def test_result_is_frozen_dataclass(self, tmp_path):
        result = check_workspace_readiness(tmp_path)
        assert isinstance(result, WorkspaceReadiness)
        assert {field for field in vars(result)} == {"status", "path"}

    def test_status_values_are_the_documented_strings(self):
        assert WorkspaceStatus.READY == "ready"
        assert WorkspaceStatus.MISSING == "missing"
        assert WorkspaceStatus.EMPTY == "empty"
