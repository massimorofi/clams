"""Claudio's Telegram gateway ships in the docker compose config.

docs/claudio-telegram.md promises a separate ``claudio-gateway`` service
that owns Telegram polling, authorization and delivery; docker-compose.yml
must actually ship it, wired to the shared network and declaring every
env var the real gateway reads. The gateway is the standalone
``claudio-gateway`` image built from the claudio repo — it configures
itself from a TOML file plus ``CLAUDIO_GATEWAY_*`` environment overrides
(env wins for the secrets), NOT from any ``TELEGRAM_*`` surface (the
Clams-side connector reads its own ``CLAMS_CLAUDIO_TELEGRAM_*`` settings,
src/clams/channels/claudio_telegram.py, covered by
tests/unit/test_claudio_telegram_channel.py).

The same ``CLAUDIO_GATEWAY_*`` surface must be documented in .env.example,
with the documented values matching the compose interpolation defaults.
The checkers here are pure functions over the parsed documents so the
drift cases (service removed, env var dropped, a literal secret, a wrong
image default — e.g. the nonexistent ``claudio/gateway:latest`` — a
service left pullable, the status port drifting from the connector's
adapter URL, a missing healthcheck, an adapter stranded on an unshared
network, a missing planner dependency, a gateway var left undocumented,
a documented default drifting from the interpolation default, a documented
var left without its own short comment line) are directly testable.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PATH = ROOT / "docker-compose.yml"
ENV_EXAMPLE_PATH = ROOT / ".env.example"

#: the shipped adapter service, named as docs/claudio-telegram.md names it
GATEWAY_SERVICE = "claudio-gateway"

#: every env var the gateway service interpolates from the host env: the two
#: secrets (env overrides the TOML) and the two in-container paths.
REQUIRED_GATEWAY_ENV = (
    "CLAUDIO_GATEWAY_TELEGRAM_TOKEN",
    "CLAUDIO_GATEWAY_CLAUDIO_TOKEN",
    "CLAUDIO_GATEWAY_CONFIG",
    "CLAUDIO_GATEWAY_DATA_DIR",
)

#: safe defaults: no secrets, the image's own in-container paths
EXPECTED_DEFAULTS = {
    "CLAUDIO_GATEWAY_TELEGRAM_TOKEN": "",
    "CLAUDIO_GATEWAY_CLAUDIO_TOKEN": "",
    "CLAUDIO_GATEWAY_CONFIG": "/etc/claudio-gateway/gateway.toml",
    "CLAUDIO_GATEWAY_DATA_DIR": "/var/lib/claudio-gateway",
}

#: the locally built gateway image — there is no claudio/gateway on any
#: registry, so a fresh checkout without .env overrides must resolve here.
EXPECTED_IMAGE_DEFAULT = "claudio-gateway:local"

#: the port the Clams connector's CLAMS_CLAUDIO_TELEGRAM_ADAPTER_URL points
#: at (http://claudio-gateway:8081 in the host .env) — the service command
#: must bind it on every interface so the connector can reach it.
STATUS_PORT = "8081"

#: host-side vars interpolated outside the environment: block (image name,
#: TOML bind source, build context) — documented, defaults checked below.
HOST_SIDE_VARS = {
    "CLAUDIO_GATEWAY_IMAGE": EXPECTED_IMAGE_DEFAULT,
    "CLAUDIO_GATEWAY_CONFIG_FILE": "./config/claudio-gateway.toml",
    "CLAUDIO_GATEWAY_SRC": "../claudio",
}

_INTERPOLATED_RE = re.compile(r"^\$\{(?P<var>[A-Z0-9_]+):-?(?P<default>.*)\}$")
_DOC_LINE_RE = re.compile(r"^(?P<var>CLAUDIO_GATEWAY_[A-Z0-9_]+)=(?P<value>.*)$")


def load_compose(path: Path = COMPOSE_PATH) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def gateway_service(compose: dict) -> dict | None:
    return (compose.get("services") or {}).get(GATEWAY_SERVICE)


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
    svc = gateway_service(compose)
    if svc is None:
        return ["docker-compose.yml ships no claudio-gateway service"]
    env = svc.get("environment")
    if not isinstance(env, dict):
        return [f"{GATEWAY_SERVICE}: environment must be a mapping of vars"]
    for var in REQUIRED_GATEWAY_ENV:
        if var not in env:
            drift.append(f"{GATEWAY_SERVICE}: missing env var {var}")
            continue
        match = _INTERPOLATED_RE.match(str(env[var]))
        if match is None:
            drift.append(f"{GATEWAY_SERVICE}: {var} must be interpolated from the "
                         f"host env (${{{var}:-...}}), never a literal")
        elif match.group("var") != var:
            drift.append(f"{GATEWAY_SERVICE}: {var} interpolates the wrong host "
                         f"variable {match.group('var')}")
        elif var in EXPECTED_DEFAULTS and \
                match.group("default") != EXPECTED_DEFAULTS[var]:
            drift.append(f"{GATEWAY_SERVICE}: {var} default must stay "
                         f"{EXPECTED_DEFAULTS[var]!r} (safe boot), got "
                         f"{match.group('default')!r}")
    return drift


def check_gateway_image(compose: dict) -> list[str]:
    """The gateway image must default to the locally built
    ``claudio-gateway:local`` and declare ``pull_policy: never`` — the
    nonexistent ``claudio/gateway:latest`` is exactly what broke
    ``clamsctl rebuild`` (``pull --ignore-buildable`` skips it only with
    never, and nothing builds it)."""
    drift: list[str] = []
    svc = gateway_service(compose)
    if svc is None:
        return ["docker-compose.yml ships no claudio-gateway service"]
    raw = str(svc.get("image") or "")
    match = re.match(r"^\$\{[A-Z0-9_]+:-(?P<default>.*)\}$", raw)
    default = match.group("default") if match else raw
    if default != EXPECTED_IMAGE_DEFAULT:
        drift.append(f"{GATEWAY_SERVICE}: image default is {default!r}, must be "
                     f"{EXPECTED_IMAGE_DEFAULT!r} (locally built, no registry)")
    if svc.get("pull_policy") != "never":
        drift.append(f"{GATEWAY_SERVICE}: local image {default!r} needs "
                     f"pull_policy: never")
    return drift


def check_gateway_command_and_healthcheck(compose: dict) -> list[str]:
    """The image's default CMD binds the status port on loopback; the
    service must override it to bind STATUS_PORT on 0.0.0.0 (that is where
    the Clams connector reaches it) and carry the gateway's own healthcheck
    so ``up --wait`` and ``clamsctl status`` see real adapter health."""
    drift: list[str] = []
    svc = gateway_service(compose)
    if svc is None:
        return ["docker-compose.yml ships no claudio-gateway service"]
    cmd = [str(part) for part in (svc.get("command") or [])]
    if f"--status-port{STATUS_PORT}" not in "".join(cmd) or \
            STATUS_PORT not in cmd:
        drift.append(f"{GATEWAY_SERVICE}: command must bind --status-port "
                     f"{STATUS_PORT} (the connector's adapter URL port)")
    if "0.0.0.0" not in cmd:
        drift.append(f"{GATEWAY_SERVICE}: command must bind --status-host "
                     f"0.0.0.0 so the connector can reach it")
    hc = svc.get("healthcheck") or {}
    test = hc.get("test")
    test_str = " ".join(str(t) for t in test) if isinstance(test, list) else str(test or "")
    if "--healthcheck" not in test_str:
        drift.append(f"{GATEWAY_SERVICE}: needs a healthcheck running "
                     f"claudio_gateway --healthcheck")
    return drift


def check_gateway_volumes(compose: dict) -> list[str]:
    """The TOML config is mounted read-only at the in-container path and
    the store lives on the external ``claudio-gateway-data`` volume, so
    receipts and the Telegram offset survive container replacement."""
    drift: list[str] = []
    svc = gateway_service(compose)
    if svc is None:
        return ["docker-compose.yml ships no claudio-gateway service"]
    mounts = [str(m) for m in (svc.get("volumes") or [])]
    if not any(m.endswith(":/etc/claudio-gateway/gateway.toml:ro") for m in mounts):
        drift.append(f"{GATEWAY_SERVICE}: must mount the gateway TOML "
                     f"read-only at /etc/claudio-gateway/gateway.toml")
    if not any(m.startswith("claudio-gateway-data:") and
               m.endswith(":/var/lib/claudio-gateway") for m in mounts):
        drift.append(f"{GATEWAY_SERVICE}: must mount the claudio-gateway-data "
                     f"volume at /var/lib/claudio-gateway")
    top = compose.get("volumes") or {}
    gw_vol = top.get("claudio-gateway-data")
    if not isinstance(gw_vol, dict) or gw_vol.get("external") is not True:
        drift.append("top-level volumes must declare claudio-gateway-data as "
                     "external: true (the standalone deployment created it; "
                     "compose must reuse it, never shadow it)")
    return drift


def check_shared_network(compose: dict) -> list[str]:
    """The adapter must share a network with every other service that
    declares one (services on the implicit default network are exempt)."""
    drift: list[str] = []
    services = compose.get("services") or {}
    svc = gateway_service(compose)
    if svc is None:
        return ["docker-compose.yml ships no claudio-gateway service"]
    tg_nets = networks_of(svc)
    if not tg_nets:
        return [f"{GATEWAY_SERVICE}: declares no networks, so it reaches nothing"]
    for name, other_svc in services.items():
        if name == GATEWAY_SERVICE:
            continue
        other = networks_of(other_svc)
        if other and not (tg_nets & other):
            drift.append(f"{GATEWAY_SERVICE} ({sorted(tg_nets)}) shares no network "
                         f"with {name} ({sorted(other)})")
    return drift


def check_planner_dependency(compose: dict) -> list[str]:
    """The adapter grounds operational answers through the Claudio Planner
    (docs/claudio-telegram.md diagram), so — like claudio-ui's backend
    dependency — it must start only once that planner is healthy."""
    drift: list[str] = []
    svc = gateway_service(compose)
    if svc is None:
        return ["docker-compose.yml ships no claudio-gateway service"]
    depends = svc.get("depends_on")
    planner = depends.get("claudio-planner") if isinstance(depends, dict) else None
    if not isinstance(planner, dict) or planner.get("condition") != "service_healthy":
        drift.append(f"{GATEWAY_SERVICE}: must start after claudio-planner is healthy "
                     "(it grounds operational answers through it)")
    return drift


def check_local_claudio_images_never_pulled(compose: dict) -> list[str]:
    """Every ``claudio/*`` image in this file is locally built — not on any
    registry — so each such service must carry ``pull_policy: never``;
    otherwise ``clamsctl rebuild``'s ``pull --ignore-buildable`` step tries
    to fetch it from the registry and fails (the planner, executor, ui and
    gortex services all follow this convention; the adapter must not be the
    one that drifts)."""
    drift: list[str] = []
    for name, svc in (compose.get("services") or {}).items():
        raw = str(svc.get("image") or "")
        match = re.match(r"^\$\{[A-Z0-9_]+:-(?P<default>.*)\}$", raw)
        default = match.group("default") if match else raw
        if not default.startswith("claudio/"):
            continue
        if svc.get("pull_policy") != "never":
            drift.append(f"{name}: local claudio/* image "
                         f"{default!r} needs pull_policy: never")
    return drift


def compose_gateway_env_defaults(compose: dict) -> dict[str, str]:
    """Every CLAUDIO_GATEWAY_* var the gateway service interpolates -> its
    default."""
    svc = gateway_service(compose)
    if svc is None:
        return {}
    out: dict[str, str] = {}
    for var, raw in (svc.get("environment") or {}).items():
        match = _INTERPOLATED_RE.match(str(raw))
        assert match is not None, f"{GATEWAY_SERVICE}: {var} must be interpolated from the host env"
        assert match.group("var") == var, f"{GATEWAY_SERVICE}: {var} interpolates the wrong host var"
        out[var] = match.group("default")
    return out


def env_example_documented_gateway() -> dict[str, str]:
    """CLAUDIO_GATEWAY_* names documented in .env.example (commented or active)."""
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
    for var, default in {**compose_defaults, **HOST_SIDE_VARS}.items():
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
    """Each documented CLAUDIO_GATEWAY_* var -> the dedicated comment line
    sitting directly above it in .env.example (None when there is none). A
    section header or another documented var line does not count as the
    comment."""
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
    CLAUDIO_GATEWAY_* var must carry its own comment line directly above it."""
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
def test_compose_parses_and_ships_the_claudio_gateway():
    compose = load_compose()
    assert "services" in compose, "docker-compose.yml has no services"
    assert gateway_service(compose) is not None
    assert check_gateway_service(compose) == []


def test_gateway_declares_every_gateway_env_var():
    env = gateway_service(load_compose())["environment"]
    assert set(env) >= set(REQUIRED_GATEWAY_ENV)


def test_gateway_uses_the_locally_built_image_never_pulled():
    assert check_gateway_image(load_compose()) == []


def test_gateway_binds_the_status_port_the_connector_reaches():
    assert check_gateway_command_and_healthcheck(load_compose()) == []


def test_gateway_mounts_its_config_and_persistent_store():
    assert check_gateway_volumes(load_compose()) == []


def test_gateway_shares_a_network_with_every_service():
    assert check_shared_network(load_compose()) == []


def test_gateway_starts_after_the_planner_it_grounds_against():
    assert check_planner_dependency(load_compose()) == []


def test_local_claudio_images_declare_pull_policy_never():
    assert check_local_claudio_images_never_pulled(load_compose()) == []


def test_env_example_documents_every_gateway_var():
    assert check_documentation(compose_gateway_env_defaults(load_compose()),
                               env_example_documented_gateway()) == []


def test_documented_defaults_match_compose_interpolation_defaults():
    documented = env_example_documented_gateway()
    for var, default in {**compose_gateway_env_defaults(load_compose()),
                         **HOST_SIDE_VARS}.items():
        assert var in documented, f"{var} undocumented"
        assert documented[var] == default, (
            f"{var}: example={documented[var]!r} compose default={default!r}")


def test_env_example_gives_every_gateway_var_its_own_short_comment():
    pairs = env_example_comment_pairs()
    assert set(pairs) >= set(REQUIRED_GATEWAY_ENV) | set(HOST_SIDE_VARS)
    assert check_documented_comments(pairs) == []


# ------------------------------------------------------------------- drift
def test_removed_env_var_is_drift():
    compose = load_compose()
    del compose["services"][GATEWAY_SERVICE]["environment"][
        "CLAUDIO_GATEWAY_TELEGRAM_TOKEN"]
    assert any("CLAUDIO_GATEWAY_TELEGRAM_TOKEN" in d
               for d in check_gateway_service(compose))


def test_literal_secret_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["environment"][
        "CLAUDIO_GATEWAY_TELEGRAM_TOKEN"] = "123456:hardcoded-token"
    assert any("interpolated" in d for d in check_gateway_service(compose))


def test_unsafe_default_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["environment"][
        "CLAUDIO_GATEWAY_TELEGRAM_TOKEN"] = "${CLAUDIO_GATEWAY_TELEGRAM_TOKEN:-dev-token}"
    assert any("safe boot" in d for d in check_gateway_service(compose))


def test_nonexistent_registry_image_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["image"] = \
        "${CLAUDIO_GATEWAY_IMAGE:-claudio/gateway:latest}"
    assert any("claudio-gateway:local" in d for d in check_gateway_image(compose))


def test_gateway_without_pull_policy_never_is_drift():
    compose = load_compose()
    del compose["services"][GATEWAY_SERVICE]["pull_policy"]
    assert any("pull_policy" in d for d in check_gateway_image(compose))


def test_wrong_status_port_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["command"] = \
        ["--config", "/etc/claudio-gateway/gateway.toml",
         "--status-port", "9999", "--status-host", "0.0.0.0"]
    assert any("--status-port" in d
               for d in check_gateway_command_and_healthcheck(compose))


def test_missing_healthcheck_is_drift():
    compose = load_compose()
    del compose["services"][GATEWAY_SERVICE]["healthcheck"]
    assert any("healthcheck" in d
               for d in check_gateway_command_and_healthcheck(compose))


def test_missing_store_volume_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["volumes"] = [
        "${CLAUDIO_GATEWAY_CONFIG_FILE:-./config/claudio-gateway.toml}"
        ":/etc/claudio-gateway/gateway.toml:ro"]
    assert any("claudio-gateway-data" in d for d in check_gateway_volumes(compose))


def test_stranded_network_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["networks"] = ["stranded"]
    assert check_shared_network(compose)


def test_missing_planner_dependency_is_drift():
    compose = load_compose()
    del compose["services"][GATEWAY_SERVICE]["depends_on"]
    assert any("claudio-planner" in d for d in check_planner_dependency(compose))


def test_unconditioned_planner_dependency_is_drift():
    compose = load_compose()
    compose["services"][GATEWAY_SERVICE]["depends_on"] = ["claudio-planner"]
    assert check_planner_dependency(compose)


def test_undocumented_var_is_drift():
    documented = env_example_documented_gateway()
    del documented["CLAUDIO_GATEWAY_TELEGRAM_TOKEN"]
    drift = check_documentation(compose_gateway_env_defaults(load_compose()),
                                documented)
    assert any("CLAUDIO_GATEWAY_TELEGRAM_TOKEN" in d for d in drift)


def test_drifted_documented_default_is_drift():
    documented = env_example_documented_gateway()
    documented["CLAUDIO_GATEWAY_CONFIG"] = "/etc/gateway.toml"
    drift = check_documentation(compose_gateway_env_defaults(load_compose()),
                                documented)
    assert any("CLAUDIO_GATEWAY_CONFIG" in d for d in drift)


def test_documented_var_without_comment_is_drift():
    lines = ENV_EXAMPLE_PATH.read_text().splitlines()
    idx = next(i for i, line in enumerate(lines)
               if line.strip() == "# CLAUDIO_GATEWAY_CLAUDIO_TOKEN=")
    del lines[idx - 1]  # drop the dedicated comment above the var
    assert any("CLAUDIO_GATEWAY_CLAUDIO_TOKEN" in d
               for d in check_documented_comments(env_example_comment_pairs(lines)))


def test_paragraph_is_not_a_var_comment():
    # a section header directly above a var is not its own short comment
    lines = ENV_EXAMPLE_PATH.read_text().splitlines()
    idx = next(i for i, line in enumerate(lines)
               if line.strip() == "# CLAUDIO_GATEWAY_CLAUDIO_TOKEN=")
    lines[idx - 1] = "# --- not a real comment -------------------------------"
    assert any("CLAUDIO_GATEWAY_CLAUDIO_TOKEN" in d
               for d in check_documented_comments(env_example_comment_pairs(lines)))
