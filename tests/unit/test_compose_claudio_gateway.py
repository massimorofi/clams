"""Claudio's Telegram adapter ships in the docker compose config.

docs/claudio-telegram.md promises a separate ``claudio-gateway`` service
that owns Telegram polling, authorization and delivery; docker-compose.yml
must actually ship it, wired to the shared network and declaring every
env var it needs (bot token, allowlists, enable flag, slash-command
allowlist). The same TELEGRAM_* surface must be documented in
.env.example, with the documented values matching the compose
interpolation defaults. The checkers here are pure functions over the
parsed documents so the drift cases (service removed, env var dropped,
adapter stranded on an unshared network, command allowlist drifting from
the connector's fixed ``SLASH_COMMANDS`` table, a gateway var left
undocumented, a documented default drifting from the interpolation
default, a documented var left without its own short comment line) are
directly testable.

The env vars on the service are the *adapter-side* contract
(``TELEGRAM_*``); the Clams-side connector reads its own
``CLAMS_CLAUDIO_TELEGRAM_*`` surface
(src/clams/channels/claudio_telegram.py) and is covered by
tests/unit/test_claudio_telegram_channel.py.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from clams.channels.claudio_telegram import SLASH_COMMANDS

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PATH = ROOT / "docker-compose.yml"
ENV_EXAMPLE_PATH = ROOT / ".env.example"

#: the shipped adapter service, named as docs/claudio-telegram.md names it
GATEWAY_SERVICE = "claudio-gateway"

#: every env var the adapter needs: enable flag, bot token, the chat/sender
#: allowlists, the question target chat, the shared connector bearer token,
#: and the in-chat slash-command allowlist.
REQUIRED_TELEGRAM_ENV = (
    "TELEGRAM_ENABLED",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_CHAT_IDS",
    "TELEGRAM_ALLOWED_USER_IDS",
    "TELEGRAM_QUESTION_CHAT_ID",
    "TELEGRAM_ADAPTER_TOKEN",
    "TELEGRAM_SLASH_COMMANDS",
)

#: safe defaults: disabled, no secret, deny-by-default allowlists
EXPECTED_DEFAULTS = {
    "TELEGRAM_ENABLED": "false",
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_ALLOWED_CHAT_IDS": "",
    "TELEGRAM_ALLOWED_USER_IDS": "",
    "TELEGRAM_QUESTION_CHAT_ID": "0",
}

_INTERPOLATED_RE = re.compile(r"^\$\{(?P<var>[A-Z0-9_]+):-?(?P<default>.*)\}$")
_DOC_LINE_RE = re.compile(r"^(?P<var>TELEGRAM_[A-Z0-9_]+)=(?P<value>.*)$")


def load_compose(path: Path = COMPOSE_PATH) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def telegram_services(compose: dict) -> dict[str, dict]:
    """Services whose name or definition references telegram."""
    services = compose.get("services") or {}
    return {name: svc for name, svc in services.items()
            if "telegram" in (str(name) + str(svc)).lower()}


def networks_of(svc: dict) -> set[str]:
    nets = svc.get("networks")
    if nets is None:
        return set()
    if isinstance(nets, dict):
        return {str(n) for n in nets}
    return {str(n) for n in nets}


def check_gateway_service(compose: dict) -> list[str]:
    """Return a list of drift messages; empty means the adapter ships right."""
    drift: list[str] = []
    tg = telegram_services(compose)
    if not tg:
        return ["docker-compose.yml ships no Telegram adapter service"]
    for name, svc in tg.items():
        env = svc.get("environment")
        if not isinstance(env, dict):
            drift.append(f"{name}: environment must be a mapping of vars")
            continue
        for var in REQUIRED_TELEGRAM_ENV:
            if var not in env:
                drift.append(f"{name}: missing env var {var}")
                continue
            match = _INTERPOLATED_RE.match(str(env[var]))
            if match is None:
                drift.append(f"{name}: {var} must be interpolated from the "
                             f"host env (${{{var}:-...}}), never a literal")
            elif match.group("var") != var:
                drift.append(f"{name}: {var} interpolates the wrong host "
                             f"variable {match.group('var')}")
            elif var in EXPECTED_DEFAULTS and \
                    match.group("default") != EXPECTED_DEFAULTS[var]:
                drift.append(f"{name}: {var} default must stay "
                             f"{EXPECTED_DEFAULTS[var]!r} (safe boot), got "
                             f"{match.group('default')!r}")
    return drift


def check_shared_network(compose: dict) -> list[str]:
    """The adapter must share a network with every other service that
    declares one (services on the implicit default network are exempt)."""
    drift: list[str] = []
    services = compose.get("services") or {}
    tg = telegram_services(compose)
    if not tg:
        return ["docker-compose.yml ships no Telegram adapter service"]
    tg_name, tg_svc = next(iter(tg.items()))
    tg_nets = networks_of(tg_svc)
    if not tg_nets:
        return [f"{tg_name}: declares no networks, so it reaches nothing"]
    for name, svc in services.items():
        if name in tg:
            continue
        other = networks_of(svc)
        if other and not (tg_nets & other):
            drift.append(f"{tg_name} ({sorted(tg_nets)}) shares no network "
                         f"with {name} ({sorted(other)})")
    return drift


def check_planner_dependency(compose: dict) -> list[str]:
    """The adapter grounds operational answers through the Claudio Planner
    (docs/claudio-telegram.md diagram), so — like claudio-ui's backend
    dependency — it must start only once that planner is healthy."""
    drift: list[str] = []
    tg = telegram_services(compose)
    if not tg:
        return ["docker-compose.yml ships no Telegram adapter service"]
    name, svc = next(iter(tg.items()))
    depends = svc.get("depends_on")
    planner = depends.get("claudio-planner") if isinstance(depends, dict) else None
    if not isinstance(planner, dict) or planner.get("condition") != "service_healthy":
        drift.append(f"{name}: must start after claudio-planner is healthy "
                     "(it grounds operational answers through it)")
    return drift


def _image_default(svc: dict) -> str:
    """Image string with ``${VAR:-default}`` interpolation resolved to the
    default (what a fresh checkout without .env overrides actually pulls)."""
    raw = str(svc.get("image") or "")
    match = re.match(r"^\$\{[A-Z0-9_]+:-(?P<default>.*)\}$", raw)
    return match.group("default") if match else raw


def check_local_claudio_images_never_pulled(compose: dict) -> list[str]:
    """Every ``claudio/*`` image in this file is locally built — not on any
    registry — so each such service must carry ``pull_policy: never``;
    otherwise ``clamsctl rebuild``'s ``pull --ignore-buildable`` step tries
    to fetch it from the registry and fails (the planner, executor, ui and
    gortex services all follow this convention; the adapter must not be the
    one that drifts)."""
    drift: list[str] = []
    for name, svc in (compose.get("services") or {}).items():
        if not _image_default(svc).startswith("claudio/"):
            continue
        if svc.get("pull_policy") != "never":
            drift.append(f"{name}: local claudio/* image "
                         f"{_image_default(svc)!r} needs pull_policy: never")
    return drift


def check_slash_allowlist_matches_connector(compose: dict) -> list[str]:
    """The adapter's advertised command allowlist must be exactly the
    commands the Clams connector intercepts (its fixed SLASH_COMMANDS
    table) — a command in the compose default that the connector does not
    recognize would be advertised to operators and then dropped."""
    drift: list[str] = []
    tg = telegram_services(compose)
    if not tg:
        return ["docker-compose.yml ships no Telegram adapter service"]
    _, svc = next(iter(tg.items()))
    raw = str((svc.get("environment") or {}).get("TELEGRAM_SLASH_COMMANDS", ""))
    match = _INTERPOLATED_RE.match(raw)
    if match is None:
        return ["TELEGRAM_SLASH_COMMANDS missing or not interpolated"]
    listed = [c.strip() for c in match.group("default").split(",") if c.strip()]
    expected = list(SLASH_COMMANDS)
    if listed != expected:
        drift.append("TELEGRAM_SLASH_COMMANDS default is "
                     f"{listed}, connector SLASH_COMMANDS is {expected}")
    return drift


def compose_gateway_env_defaults(compose: dict) -> dict[str, str]:
    """Every TELEGRAM_* var the gateway service interpolates -> its default."""
    tg = telegram_services(compose)
    if not tg:
        return {}
    name, svc = next(iter(tg.items()))
    out: dict[str, str] = {}
    for var, raw in (svc.get("environment") or {}).items():
        match = _INTERPOLATED_RE.match(str(raw))
        assert match is not None, f"{name}: {var} must be interpolated from the host env"
        assert match.group("var") == var, f"{name}: {var} interpolates the wrong host var"
        out[var] = match.group("default")
    return out


def env_example_documented_telegram() -> dict[str, str]:
    """TELEGRAM_* names documented in .env.example (commented or active)."""
    out: dict[str, str] = {}
    for line in ENV_EXAMPLE_PATH.read_text().splitlines():
        line = line.strip()
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        match = _DOC_LINE_RE.match(line)
        if match:
            out[match.group("var")] = match.group("value")
    return out


def check_documentation(compose_defaults: dict[str, str],
                        documented: dict[str, str]) -> list[str]:
    """Drift messages; empty means every gateway var is documented as shipped."""
    drift: list[str] = []
    for var, default in compose_defaults.items():
        if var not in documented:
            drift.append(f".env.example does not document {var}")
        elif documented[var] != default:
            drift.append(f".env.example documents {var}={documented[var]!r}, "
                         f"compose interpolation default is {default!r}")
    return drift


_SECTION_HEADER_RE = re.compile(r"^#\s*-{3,}")

#: a "short comment" gets generous headroom, but a paragraph is not a comment
_MAX_COMMENT_LEN = 100


def env_example_comment_pairs(lines: list[str] | None = None
                              ) -> dict[str, str | None]:
    """Each documented TELEGRAM_* var -> the dedicated comment line sitting
    directly above it in .env.example (None when there is none). A section
    header or another documented var line does not count as the comment."""
    if lines is None:
        lines = ENV_EXAMPLE_PATH.read_text().splitlines()
    pairs: dict[str, str | None] = {}
    for i, line in enumerate(lines):
        match = _DOC_LINE_RE.match(line.strip().lstrip("#").strip())
        if match is None:
            continue
        comment: str | None = None
        if i > 0:
            prev = lines[i - 1].strip()
            is_own_comment = (prev.startswith("# ")
                              and not _SECTION_HEADER_RE.match(prev)
                              and _DOC_LINE_RE.match(prev.lstrip("#").strip()) is None)
            if is_own_comment:
                comment = prev
        pairs[match.group("var")] = comment
    return pairs


def check_documented_comments(pairs: dict[str, str | None]) -> list[str]:
    """The task requires a short comment per variable: every documented
    TELEGRAM_* var must carry its own comment line directly above it."""
    drift: list[str] = []
    for var, comment in pairs.items():
        if not comment:
            drift.append(f".env.example documents {var} without a dedicated "
                         f"comment line directly above it")
        elif len(comment) > _MAX_COMMENT_LEN:
            drift.append(f".env.example comment for {var} is "
                         f"{len(comment)} chars, not short "
                         f"(max {_MAX_COMMENT_LEN})")
    return drift


# ------------------------------------------------------------------- tests
def test_compose_parses_and_ships_the_claudio_telegram_adapter():
    compose = load_compose()
    assert "services" in compose, "docker-compose.yml has no services"
    assert GATEWAY_SERVICE in telegram_services(compose)
    assert check_gateway_service(compose) == []


def test_gateway_declares_every_telegram_env_var():
    env = telegram_services(load_compose())[GATEWAY_SERVICE]["environment"]
    assert set(env) >= set(REQUIRED_TELEGRAM_ENV)


def test_gateway_shares_a_network_with_every_service():
    assert check_shared_network(load_compose()) == []


def test_slash_command_allowlist_matches_the_connector_table():
    assert check_slash_allowlist_matches_connector(load_compose()) == []


def test_gateway_starts_after_the_planner_it_grounds_against():
    assert check_planner_dependency(load_compose()) == []


def test_local_claudio_images_declare_pull_policy_never():
    assert check_local_claudio_images_never_pulled(load_compose()) == []


def test_env_example_documents_every_gateway_telegram_var():
    assert check_documentation(compose_gateway_env_defaults(load_compose()),
                               env_example_documented_telegram()) == []


def test_documented_defaults_match_compose_interpolation_defaults():
    documented = env_example_documented_telegram()
    for var, default in compose_gateway_env_defaults(load_compose()).items():
        assert var in documented, f"{var} undocumented"
        assert documented[var] == default, (
            f"{var}: example={documented[var]!r} compose default={default!r}")


def test_env_example_gives_every_telegram_var_its_own_short_comment():
    pairs = env_example_comment_pairs()
    assert set(pairs) >= set(REQUIRED_TELEGRAM_ENV)
    assert check_documented_comments(pairs) == []


# ------------------------------------------------------------------- drift
def test_removed_env_var_is_drift():
    compose = load_compose()
    del compose["services"][GATEWAY_SERVICE]["environment"]["TELEGRAM_BOT_TOKEN"]
    assert any("TELEGRAM_BOT_TOKEN" in d for d in check_gateway_service(compose))


def test_literal_secret_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["environment"]["TELEGRAM_BOT_TOKEN"] = \
        "123456:hardcoded-token"
    assert any("interpolated" in d for d in check_gateway_service(compose))


def test_unsafe_default_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["environment"]["TELEGRAM_ENABLED"] = \
        "${TELEGRAM_ENABLED:-true}"
    assert any("safe boot" in d for d in check_gateway_service(compose))


def test_stranded_network_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["networks"] = ["stranded"]
    assert check_shared_network(compose)


def test_allowlist_drift_from_connector_table_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["environment"]["TELEGRAM_SLASH_COMMANDS"] = \
        "${TELEGRAM_SLASH_COMMANDS:-/status,/reboot-everything}"
    assert check_slash_allowlist_matches_connector(compose)


def test_missing_planner_dependency_is_drift():
    compose = load_compose()
    del compose["services"][GATEWAY_SERVICE]["depends_on"]
    assert any("claudio-planner" in d for d in check_planner_dependency(compose))


def test_unconditioned_planner_dependency_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["depends_on"] = ["claudio-planner"]
    assert check_planner_dependency(compose)


def test_gateway_without_pull_policy_never_is_drift():
    compose = load_compose()
    del compose["services"][GATEWAY_SERVICE]["pull_policy"]
    assert any("claudio-gateway" in d
               for d in check_local_claudio_images_never_pulled(compose))


def test_undocumented_var_is_drift():
    documented = env_example_documented_telegram()
    del documented["TELEGRAM_BOT_TOKEN"]
    drift = check_documentation(compose_gateway_env_defaults(load_compose()),
                                documented)
    assert any("TELEGRAM_BOT_TOKEN" in d for d in drift)


def test_drifted_documented_default_is_drift():
    documented = env_example_documented_telegram()
    documented["TELEGRAM_ENABLED"] = "true"
    drift = check_documentation(compose_gateway_env_defaults(load_compose()),
                                documented)
    assert any("TELEGRAM_ENABLED" in d for d in drift)


def test_documented_var_without_comment_is_drift():
    lines = ENV_EXAMPLE_PATH.read_text().splitlines()
    idx = next(i for i, line in enumerate(lines)
               if line.strip() == "# TELEGRAM_BOT_TOKEN=")
    del lines[idx - 1]  # drop the dedicated comment above the var
    assert any("TELEGRAM_BOT_TOKEN" in d
               for d in check_documented_comments(env_example_comment_pairs(lines)))


def test_paragraph_is_not_a_var_comment():
    # a section header directly above a var is not its own short comment
    lines = ENV_EXAMPLE_PATH.read_text().splitlines()
    idx = next(i for i, line in enumerate(lines)
               if line.strip() == "# TELEGRAM_ADAPTER_TOKEN=")
    lines[idx - 1] = "# --- not a real comment -------------------------------"
    assert any("TELEGRAM_ADAPTER_TOKEN" in d
               for d in check_documented_comments(env_example_comment_pairs(lines)))
