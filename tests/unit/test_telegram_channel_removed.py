"""Regression guard: Clams' bespoke Telegram channel code stays removed.

The bespoke user-account channel — the package under ``src/clams/telegram/``,
its supervisor loop, the question-answering consumer, the compose services,
the CLI subcommands and the docs — was deleted so the Claudio Telegram
channel can take its place. This test pins the deletion so a stray re-add
(or a dangling import/wiring left behind) fails loudly.

The replacement itself — the Claudio Telegram connector under
``src/clams/channels/`` and its docs — is a different channel and is not
what this guard pins; see ``tests/unit/test_claudio_telegram_channel.py``
for the tests that pin the new channel.
"""
from __future__ import annotations

import importlib.util
import inspect
import pathlib
import re

import yaml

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


def test_compose_has_no_bespoke_telegram_services():
    # The bespoke channel's compose services stay deleted (the user-account
    # consumer and the botapi docs reference). The Claudio Telegram adapter
    # that replaced them (docs/claudio-telegram.md) ships as
    # ``claudio-gateway`` and is a different service — this guard pins the
    # bespoke artifacts, not the word "telegram". The removed bespoke
    # service identifier itself is pinned repo-wide by
    # test_gateway_identifiers_absent_repo_wide below.
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "telegram-consumer" not in compose
    assert "telegram-botapi" not in compose.lower()
    services = (yaml.safe_load(compose) or {}).get("services") or {}
    tg = [n for n, s in services.items()
          if "telegram" in (str(n) + str(s)).lower()]
    assert tg == ["claudio-gateway"]


def test_open_question_no_longer_pushes_to_the_channel():
    from clams.db import repo_questions
    assert not hasattr(repo_questions, "_push_telegram")
    params = inspect.signature(repo_questions.open_question).parameters
    assert "bus" not in params


def test_docs_no_longer_reference_the_deleted_channel():
    # The bespoke channel's own docs and login helper stay deleted. The
    # Claudio Telegram channel that replaced it is documented separately
    # (docs/claudio-telegram.md) and is not the deleted channel, so the
    # pin here is on references to the *deleted artifacts* by name. The
    # removed service identifier itself is pinned repo-wide by
    # test_gateway_identifiers_absent_repo_wide below — not spelled out
    # here, so neither this file nor its compiled .pyc (constant folding
    # would merge any concatenation) can match the pattern that test pins.
    assert not list((ROOT / "docs").glob("telegram-*.md"))
    assert not (ROOT / "scripts" / "telegram_login.py").exists()
    removed_refs = ("telegram-botapi", "telegram_login")
    for doc in (ROOT / "README.md", ROOT / "docs" / "index.md"):
        text = doc.read_text(encoding="utf-8").lower()
        for ref in removed_refs:
            assert ref not in text, f"{doc.name} still references {ref!r}"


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
    identifiers (the pattern below, covering the hyphenated, underscored and
    CamelCase spellings) over source, tests, config and docs must find
    nothing anywhere in the tree."""
    pattern = re.compile(r"telegram[-_]?gateway", re.IGNORECASE)
    skip = {".git", "node_modules", "dist", "build", ".venv",
               "__pycache__"}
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
