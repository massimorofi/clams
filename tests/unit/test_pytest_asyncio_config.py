"""Static pin: the pytest config sets asyncio_default_fixture_loop_scope.

Every gate rejection on the gate/test-contract track ended its output tail on
pytest-asyncio's ``PytestDeprecationWarning`` about the unset default fixture
loop scope (emitted from ``pytest_configure`` before any test runs). The fix
is to state the scope explicitly in ``[tool.pytest.ini_options]`` — not to
silence warnings. These pins keep the option set and keep the silencing
route closed.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"

#: scopes pytest-asyncio accepts for asyncio_default_fixture_loop_scope;
#: "fixture-scope" is its sentinel for the legacy match-the-fixture behavior.
VALID_SCOPES = {"function", "class", "module", "package", "session", "fixture-scope"}


def _ini_options() -> dict:
    with PYPROJECT.open("rb") as fh:
        return tomllib.load(fh)["tool"]["pytest"]["ini_options"]


def test_asyncio_default_fixture_loop_scope_is_set():
    ini = _ini_options()
    assert "asyncio_default_fixture_loop_scope" in ini, (
        "asyncio_default_fixture_loop_scope must be set explicitly: unset, "
        "pytest-asyncio warns on every run and a future release will flip "
        "the default to 'function' scope silently"
    )


def test_asyncio_default_fixture_loop_scope_is_a_valid_scope():
    scope = _ini_options()["asyncio_default_fixture_loop_scope"]
    assert scope in VALID_SCOPES, f"invalid fixture loop scope {scope!r}"


def test_no_blanket_warning_filter_in_pytest_config():
    # The deprecation was fixed by naming the scope, not by filtering
    # warnings away; a blanket filterwarnings in the ini options would
    # silence every warning in every suite run.
    assert "filterwarnings" not in _ini_options()
