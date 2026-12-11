"""Regression guard: Clams' bespoke Telegram channel code stays removed.

The bespoke user-account channel — the package under ``src/clams/telegram/``,
its supervisor loop, the question-answering consumer, the compose services,
the CLI subcommands and the docs — was deleted so the Claudio Telegram
channel can take its place. This test pins the deletion so a stray re-add
(or a dangling import/wiring left behind) fails loudly.
"""
from __future__ import annotations

import importlib.util
import inspect
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_telegram_package_is_gone():
    assert importlib.util.find_spec("clams.telegram") is None
    assert not (ROOT / "src" / "clams" / "telegram").exists()


def test_no_core_module_imports_the_telegram_package():
    offenders = []
    for path in (ROOT / "src").rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        for needle in ("clams.telegram", "from ..telegram", "from .telegram"):
            if needle in src:
                offenders.append(f"{path}: {needle}")
    assert offenders == []


def test_cli_has_no_telegram_subcommands():
    text = (ROOT / "src" / "clams" / "cli" / "_cli.py").read_text(
        encoding="utf-8")
    assert '"telegram"' not in text
    assert '"telegram-consumer"' not in text


def test_compose_has_no_telegram_services():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "telegram" not in compose.lower()


def test_open_question_no_longer_pushes_to_the_channel():
    from clams.db import repo_questions
    assert not hasattr(repo_questions, "_push_telegram")
    params = inspect.signature(repo_questions.open_question).parameters
    assert "bus" not in params


def test_docs_no_longer_reference_the_deleted_channel():
    assert not list((ROOT / "docs").glob("telegram-*.md"))
    assert not (ROOT / "scripts" / "telegram_login.py").exists()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "telegram" not in readme.lower()
    index = (ROOT / "docs" / "index.md").read_text(encoding="utf-8")
    assert "telegram" not in index.lower()


def test_channel_test_files_are_gone():
    gone = [
        "tests/test_botapi_transport.py",
        "tests/test_telegram_transport_config.py",
        "tests/test_telegram_transport_selection.py",
        "tests/unit/test_telegram_config.py",
        "tests/unit/test_telegram_consumer.py",
        "tests/unit/test_telegram_consumer_answer.py",
        "tests/unit/test_telegram_docs_consistency.py",
        "tests/unit/test_telegram_question_push.py",
        "tests/unit/test_telegram_supervisor.py",
        "tests/unit/test_telegram_telethon_transport.py",
        "tests/unit/test_tg_question_push.py",
        "tests/unit/test_question_flow_e2e.py",
    ]
    assert [p for p in gone if (ROOT / p).exists()] == []


def test_gateway_named_paths_are_gone():
    # Globbed rather than spelled out so this file cannot match the
    # identifier pattern it pins.
    assert not list(ROOT.glob("docs/telegram-*gateway.md"))
    assert not list(ROOT.rglob("test_telegram*gateway*.py"))


def test_gateway_identifiers_absent_repo_wide():
    """Acceptance gate: a case-insensitive search for the bespoke gateway
    identifiers (the pattern below, covering the spaced, underscored and
    CamelCase spellings) over source, tests, config and docs must find
    nothing anywhere in the tree."""
    pattern = re.compile(r"telegram[\s_-]?gateway", re.IGNORECASE)
    skip = {".git", "node_modules", "dist", "build", ".venv"}
    offenders = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if skip.intersection(rel.parts[:-1]):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if pattern.search(text):
            offenders.append(str(rel))
    assert offenders == []
