"""Regression guard for the executor seed template header comment.

``config/agents/executor/config.yaml`` is the tracked seed template that
``clams-admin`` renders into ``config/agents/generated/executor-N/config.yaml``.
Its three-line header comment explaining that was accidentally deleted and
restored per the human's explicit grant of ``config/`` write access
(commit 73a635f). This test pins the header so the comment cannot silently
disappear again: deleting or altering any of the three lines fails the suite.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXECUTOR_TEMPLATE = ROOT / "config" / "agents" / "executor" / "config.yaml"

EXPECTED_HEADER_LINES = [
    "# Clams executor agent config - tracked seed template.",
    "# Rendered by `clams-admin` into config/agents/generated/executor-N/config.yaml;",
    "# edit this file and re-render rather than editing the generated output.",
]


def _leading_lines(path: Path) -> list[str]:
    return path.read_text().splitlines()[: len(EXPECTED_HEADER_LINES)]


def test_executor_seed_template_keeps_its_header_comment():
    assert _leading_lines(EXECUTOR_TEMPLATE) == EXPECTED_HEADER_LINES


def test_executor_seed_template_header_is_followed_by_yaml_content():
    # The header must stay a comment block above the first YAML key, not be
    # pushed below it or merged into the document body.
    lines = EXECUTOR_TEMPLATE.read_text().splitlines()
    assert lines[len(EXPECTED_HEADER_LINES)] == "server:"


def test_guard_detects_a_stripped_header(tmp_path: Path) -> None:
    # Drift case: prove the comparison bites when the header is removed.
    stripped = tmp_path / "config.yaml"
    stripped.write_text("server:\n  host: 0.0.0.0\n", encoding="utf-8")
    assert _leading_lines(stripped) != EXPECTED_HEADER_LINES
