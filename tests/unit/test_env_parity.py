"""CI check: .env.example must equal the code defaults exactly."""
from __future__ import annotations

import warnings
from pathlib import Path

from clams.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def _parse_env_example() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def _expected_env_defaults() -> dict[str, str]:
    s = Settings(_env_file=None)
    # model_fields is a class attribute; reading it off the instance is
    # deprecated since Pydantic 2.11 (PydanticDeprecatedSince211) and will
    # break in V3, so access it from the class.
    return {f"CLAMS_{f.upper()}": str(getattr(s, f))
            for f in Settings.model_fields}


def test_env_example_parity():
    env = _parse_env_example()
    expected = _expected_env_defaults()
    assert set(env) == set(expected), (
        f"missing={set(expected) - set(env)} extra={set(env) - set(expected)}")
    for k, v in expected.items():
        assert env[k] == v, f"{k}: example={env[k]!r} default={v!r}"


def test_env_example_parity_emits_no_deprecation_warnings():
    # The parity check must not lean on deprecated Pydantic APIs: the one
    # warning this suite carried was the V3 removal arriving early as a
    # silent break. Record (never filter) warnings and require none.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _expected_env_defaults()
    deprecations = [w for w in caught
                    if issubclass(w.category, DeprecationWarning)]
    assert not deprecations, (
        "building the expected env defaults emitted deprecations: "
        + ", ".join(f"{w.category.__name__}: {w.message}" for w in deprecations))
