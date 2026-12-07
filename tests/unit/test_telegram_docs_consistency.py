"""Docs/code consistency guard for the Telegram gateway documentation.

The README carries a step-by-step tutorial for connecting a Telegram account,
and docs/telegram-gateway.md documents the full configuration surface. Both
must describe the configuration the gateway code *actually* reads:
``clams.telegram.config.TelegramSettings`` (env prefix ``CLAMS_TELEGRAM_``).

The guards fail when:

* the README tutorial heading is missing;
* the tutorial has no ordered steps (numbered ``1. 2. 3. …``, contiguous);
* a documented ``CLAMS_TELEGRAM_*`` key does not exist in the schema, or a
  schema key is not documented (exact set equality, both directions);
* docs/telegram-gateway.md drifts from the schema the same way.

Negative self-tests below feed the validators deliberately-broken markdown so
this file cannot pass vacuously.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from clams.telegram.config import TelegramSettings

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
GATEWAY_DOC = ROOT / "docs" / "telegram-gateway.md"

TUTORIAL_HEADING = "## Tutorial: connect your Telegram account"
MIN_STEPS = 3

_ENV_KEY = re.compile(r"CLAMS_TELEGRAM_[A-Z0-9]+(?:_[A-Z0-9]+)*")
_ORDERED_STEP = re.compile(r"^(\d+)\.\s+\S", re.MULTILINE)
_NEXT_H2 = re.compile(r"^## ", re.MULTILINE)


def schema_env_keys() -> set[str]:
    """The gateway's real configuration schema as env-var names."""
    return {f"CLAMS_TELEGRAM_{field.upper()}"
            for field in TelegramSettings.model_fields}


def tutorial_section(markdown: str) -> str:
    """The tutorial body, from its heading to the next level-2 heading."""
    idx = markdown.find(TUTORIAL_HEADING)
    assert idx != -1, (
        f"README.md is missing the tutorial heading {TUTORIAL_HEADING!r}")
    body = markdown[idx + len(TUTORIAL_HEADING):]
    nxt = _NEXT_H2.search(body)
    if nxt:
        body = body[:nxt.start()]
    assert body.strip(), "Telegram tutorial section is empty"
    return body


def tutorial_steps(markdown: str) -> list[int]:
    """The numbers of the tutorial's ordered-list items, in order."""
    return [int(n) for n in _ORDERED_STEP.findall(tutorial_section(markdown))]


def tutorial_env_keys(markdown: str) -> set[str]:
    """Every ``CLAMS_TELEGRAM_*`` key mentioned inside the tutorial."""
    return set(_ENV_KEY.findall(tutorial_section(markdown)))


def validate_tutorial(markdown: str) -> None:
    """Raise AssertionError unless the README tutorial is complete and exact."""
    steps = tutorial_steps(markdown)
    assert len(steps) >= MIN_STEPS, (
        f"Telegram tutorial must have at least {MIN_STEPS} ordered steps, "
        f"found {len(steps)}")
    assert steps == list(range(1, len(steps) + 1)), (
        f"tutorial steps must be a contiguous 1..N ordered list, got {steps}")
    documented = tutorial_env_keys(markdown)
    actual = schema_env_keys()
    missing = sorted(actual - documented)
    invented = sorted(documented - actual)
    assert not missing, (
        f"tutorial omits gateway configuration keys: {missing}")
    assert not invented, (
        f"tutorial documents keys the gateway does not read: {invented}")


# ------------------------------------------------------------------- guards
def test_telegram_docs_readme_tutorial_is_present_and_linked():
    readme = README.read_text(encoding="utf-8")
    assert TUTORIAL_HEADING in readme
    assert "docs/telegram-gateway.md" in readme, (
        "README must link the Telegram gateway reference doc")
    assert GATEWAY_DOC.is_file(), "docs/telegram-gateway.md is missing"


def test_telegram_docs_readme_tutorial_has_ordered_steps():
    steps = tutorial_steps(README.read_text(encoding="utf-8"))
    assert len(steps) >= MIN_STEPS, (
        f"expected >= {MIN_STEPS} ordered steps, got {steps}")
    assert steps == list(range(1, len(steps) + 1)), (
        f"steps must be contiguous 1..N, got {steps}")


def test_telegram_docs_readme_tutorial_keys_match_gateway_schema():
    validate_tutorial(README.read_text(encoding="utf-8"))


def test_telegram_docs_gateway_doc_keys_match_schema():
    page = GATEWAY_DOC.read_text(encoding="utf-8")
    documented = set(_ENV_KEY.findall(page))
    actual = schema_env_keys()
    assert actual <= documented, (
        f"docs page omits keys: {sorted(actual - documented)}")
    assert not (documented - actual), (
        f"docs page invents keys: {sorted(documented - actual)}")


# ------------------------------------------------- negative self-tests
def test_telegram_docs_guard_fails_when_tutorial_missing():
    broken = "# Clams\n\n## Tests\n\nnothing here\n"
    with pytest.raises(AssertionError, match="tutorial heading"):
        validate_tutorial(broken)


def test_telegram_docs_guard_fails_without_ordered_steps():
    broken = (f"{TUTORIAL_HEADING}\n\nprose only, no numbered steps\n\n"
              "## Tests\n")
    with pytest.raises(AssertionError, match="ordered steps"):
        validate_tutorial(broken)


def test_telegram_docs_guard_fails_on_non_contiguous_steps():
    broken = (f"{TUTORIAL_HEADING}\n\n1. one\n2. two\n4. four\n\n## Tests\n")
    with pytest.raises(AssertionError, match="contiguous"):
        validate_tutorial(broken)


def test_telegram_docs_guard_fails_on_invented_key():
    keys = sorted(schema_env_keys() | {"CLAMS_TELEGRAM_API_KEY"})
    broken = (f"{TUTORIAL_HEADING}\n\n"
              + "\n".join(f"{i}. set {k}" for i, k in enumerate(keys, 1))
              + "\n\n## Tests\n")
    with pytest.raises(AssertionError, match="does not read"):
        validate_tutorial(broken)


def test_telegram_docs_guard_fails_on_missing_key():
    actual = sorted(schema_env_keys())
    assert len(actual) >= MIN_STEPS
    broken = (f"{TUTORIAL_HEADING}\n\n"
              + "\n".join(f"{i}. set {k}"
                          for i, k in enumerate(actual[:-1], 1))
              + "\n\n## Tests\n")
    with pytest.raises(AssertionError, match="omits"):
        validate_tutorial(broken)
