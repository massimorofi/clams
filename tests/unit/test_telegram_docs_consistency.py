"""Docs/code consistency guard for the Telegram gateway documentation.

The README carries a step-by-step tutorial for connecting a Telegram account,
and docs/telegram-gateway.md documents the full configuration surface. Both
must describe the configuration the gateway code *actually* reads.

The schema is no longer hard-coded to a single class: the guard enumerates
every pydantic settings class that backs telegram configuration — the
primary class (``clams.telegram.config.TelegramSettings``, env prefix
``CLAMS_TELEGRAM_``) plus any companion settings classes defined in the
``clams.telegram`` package — and asserts every key of every class is
documented. A companion class is therefore first-class schema: adding one
(or adding a key to one) only requires documenting the keys in the telegram
settings docs, instead of forcing the keys into an env-read-property
workaround outside ``model_fields`` to dodge an exact set-equality check.

The guards fail when:

* the README tutorial heading is missing;
* the tutorial has no ordered steps (numbered ``1. 2. 3. …``, contiguous);
* the tutorial omits a key of any telegram settings class;
* docs/telegram-gateway.md omits a key of any telegram settings class.

Negative self-tests below feed the validators deliberately-broken markdown
(and a synthetic companion settings class) so this file cannot pass
vacuously.
"""
from __future__ import annotations

import importlib
import pkgutil
import re
from pathlib import Path

import pytest
from pydantic_settings import BaseSettings, SettingsConfigDict

import clams.telegram as telegram_package
from clams.telegram.config import TelegramSettings

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
GATEWAY_DOC = ROOT / "docs" / "telegram-gateway.md"

TUTORIAL_HEADING = "## Tutorial: connect your Telegram account"
MIN_STEPS = 3

_ENV_KEY = re.compile(r"CLAMS_TELEGRAM_[A-Z0-9]+(?:_[A-Z0-9]+)*")
_ORDERED_STEP = re.compile(r"^(\d+)\.\s+\S", re.MULTILINE)
_NEXT_H2 = re.compile(r"^## ", re.MULTILINE)


def telegram_settings_classes() -> list[type[BaseSettings]]:
    """Every settings class that backs telegram configuration.

    The primary class plus its companion classes: all pydantic
    ``BaseSettings`` subclasses *defined* in the ``clams.telegram`` package.
    Discovery is dynamic on purpose — a new companion class is covered by
    the docs guard automatically, with no key list to update here.
    """
    found: dict[str, type[BaseSettings]] = {}
    for info in pkgutil.walk_packages(telegram_package.__path__,
                                      prefix="clams.telegram."):
        module = importlib.import_module(info.name)
        for value in vars(module).values():
            if (isinstance(value, type)
                    and issubclass(value, BaseSettings)
                    and value is not BaseSettings
                    and value.__module__ == module.__name__):
                found[f"{value.__module__}.{value.__qualname__}"] = value
    classes = [found[name] for name in sorted(found)]
    assert TelegramSettings in classes, (
        "primary telegram settings class TelegramSettings was not "
        "discovered — the enumeration itself is broken")
    return classes


def class_env_keys(cls: type[BaseSettings]) -> set[str]:
    """The env-var names one settings class reads, from its own fields."""
    prefix = cls.model_config.get("env_prefix", "")
    return {f"{prefix}{field.upper()}" for field in cls.model_fields}


def schema_env_keys(
        classes: list[type[BaseSettings]] | None = None) -> set[str]:
    """The gateway's real configuration schema as env-var names.

    The union over every enumerated telegram settings class.
    """
    classes = telegram_settings_classes() if classes is None else classes
    return {key for cls in classes for key in class_env_keys(cls)}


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


def validate_tutorial(
        markdown: str,
        classes: list[type[BaseSettings]] | None = None) -> None:
    """Raise AssertionError unless the README tutorial is complete."""
    steps = tutorial_steps(markdown)
    assert len(steps) >= MIN_STEPS, (
        f"Telegram tutorial must have at least {MIN_STEPS} ordered steps, "
        f"found {len(steps)}")
    assert steps == list(range(1, len(steps) + 1)), (
        f"tutorial steps must be a contiguous 1..N ordered list, got {steps}")
    classes = telegram_settings_classes() if classes is None else classes
    documented = tutorial_env_keys(markdown)
    for cls in classes:
        missing = sorted(class_env_keys(cls) - documented)
        assert not missing, (
            f"tutorial omits gateway configuration keys from "
            f"{cls.__name__}: {missing}")


def validate_gateway_doc(
        markdown: str,
        classes: list[type[BaseSettings]] | None = None) -> None:
    """Raise AssertionError unless the settings doc covers every class key."""
    classes = telegram_settings_classes() if classes is None else classes
    documented = set(_ENV_KEY.findall(markdown))
    for cls in classes:
        missing = sorted(class_env_keys(cls) - documented)
        assert not missing, (
            f"docs page omits keys from {cls.__name__}: {missing}")


# ------------------------------------------------------------------- guards
def test_telegram_docs_guard_enumerates_primary_and_companion_classes():
    """The guard iterates settings classes; the primary class is covered."""
    classes = telegram_settings_classes()
    assert TelegramSettings in classes
    for cls in classes:
        assert class_env_keys(cls), (
            f"settings class {cls.__name__} contributed no keys — the "
            "enumeration would pass vacuously for it")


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
    validate_gateway_doc(GATEWAY_DOC.read_text(encoding="utf-8"))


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


def test_telegram_docs_guard_fails_on_missing_key():
    actual = sorted(schema_env_keys())
    assert len(actual) >= MIN_STEPS
    broken = (f"{TUTORIAL_HEADING}\n\n"
              + "\n".join(f"{i}. set {k}"
                          for i, k in enumerate(actual[:-1], 1))
              + "\n\n## Tests\n")
    with pytest.raises(AssertionError, match="omits"):
        validate_tutorial(broken)


def test_telegram_docs_guard_fails_when_gateway_doc_drops_a_key():
    """Removing a documented key from the settings docs must fail the guard."""
    page = GATEWAY_DOC.read_text(encoding="utf-8")
    dropped = sorted(schema_env_keys())[0]
    broken = page.replace(dropped, "REMOVED")
    assert dropped not in broken
    with pytest.raises(AssertionError, match="omits"):
        validate_gateway_doc(broken)


class _CompanionTelegramSettings(BaseSettings):
    """Synthetic companion class used by the self-tests below.

    Stands in for a real companion settings class: the guard must catch an
    undocumented key on it without any key list being edited here.
    """
    model_config = SettingsConfigDict(env_prefix="CLAMS_TELEGRAM_")

    companion_new_key: int = 0


def test_telegram_docs_guard_fails_on_undocumented_companion_key():
    page = GATEWAY_DOC.read_text(encoding="utf-8")
    # Control: the same page passes for the primary class alone.
    validate_gateway_doc(page, [TelegramSettings])
    with pytest.raises(AssertionError, match="omits"):
        validate_gateway_doc(page,
                             [TelegramSettings, _CompanionTelegramSettings])
    with pytest.raises(AssertionError, match="omits"):
        validate_tutorial(README.read_text(encoding="utf-8"),
                          [TelegramSettings, _CompanionTelegramSettings])


def test_telegram_docs_guard_passes_when_companion_key_is_documented():
    page = (GATEWAY_DOC.read_text(encoding="utf-8")
            + "\n| `companion_new_key` | CLAMS_TELEGRAM_COMPANION_NEW_KEY "
            "| int | `0` | synthetic companion key |\n")
    validate_gateway_doc(page, [TelegramSettings, _CompanionTelegramSettings])
