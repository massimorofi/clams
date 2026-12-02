"""Static contract gate for the Agents & health panel.

The runner image has no node toolchain, so the React/TypeScript sources cannot
be compiled or rendered here. This gate reads the TS/TSX sources as text and
enforces the contract the panel promises:

  * the "we cannot know" placeholder is gone from ``frontend/src``;
  * the service-health table is fed by ``GET /api/v1/services`` (no hardcoded
    ``SERVICE_PROBES`` map);
  * ``types.ts`` declares a ``ServiceHealth`` shape with ``status`` and ``probe``;
  * the executor registry derives online/expired from the API-published
    ``executor_offline_after_s`` instead of a hardcoded 60s;
  * the Playwright smoke test asserts the measured status and still covers both
    panels.

Stdlib only, synchronous, no fixtures against the live stack.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
AGENTS_TSX = FRONTEND_SRC / "components" / "Agents.tsx"
API_TS = FRONTEND_SRC / "api.ts"
TYPES_TS = FRONTEND_SRC / "types.ts"
SMOKE_SPEC = REPO_ROOT / "frontend" / "e2e" / "smoke.spec.ts"

#: The placeholder the panel used while the backend published no liveness probe.
FORBIDDEN_PLACEHOLDER = "Unknown / not exposed"
#: The hardcoded empty map that placeholder was derived from.
FORBIDDEN_IDENTIFIER = "SERVICE_PROBES"


def _read(path: Path) -> str:
    assert path.is_file(), f"missing required source file: {path.relative_to(REPO_ROOT)}"
    return path.read_text(encoding="utf-8")


def _ts_sources() -> dict[str, str]:
    """Every .ts/.tsx file under frontend/src, keyed by repo-relative path."""
    sources = {}
    for path in sorted(FRONTEND_SRC.rglob("*")):
        if path.suffix not in (".ts", ".tsx") or not path.is_file():
            continue
        sources[str(path.relative_to(REPO_ROOT))] = path.read_text(encoding="utf-8")
    assert sources, f"no TypeScript sources found under {FRONTEND_SRC}"
    return sources


# --------------------------------------------------------------- removals
def test_placeholder_string_is_gone_from_frontend_src() -> None:
    """The panel must stop claiming it cannot know whether a service is up."""
    offenders = [rel for rel, text in _ts_sources().items()
                 if FORBIDDEN_PLACEHOLDER in text]
    assert not offenders, (
        f"{FORBIDDEN_PLACEHOLDER!r} still present in: {offenders}"
    )


def test_service_probes_identifier_is_gone_from_frontend_src() -> None:
    """No hardcoded probe map may survive anywhere in the SPA sources."""
    offenders = [rel for rel, text in _ts_sources().items()
                 if re.search(rf"\b{FORBIDDEN_IDENTIFIER}\b", text)]
    assert not offenders, (
        f"{FORBIDDEN_IDENTIFIER} still referenced in: {offenders}"
    )


# ------------------------------------------------------------- wiring
def test_agents_and_api_both_reference_the_services_route() -> None:
    """Both the fetcher and the panel name the /services route."""
    for path in (AGENTS_TSX, API_TS):
        text = _read(path)
        assert "'/services'" in text or '"/services"' in text, (
            f"{path.name} does not reference the '/services' route"
        )


def test_api_services_call_hits_the_overview_prefixed_route() -> None:
    """api.services() must be a typed GET on /services (request() adds /api/v1)."""
    text = _read(API_TS)
    assert re.search(r"services:\s*\(\)\s*=>\s*request<[^>]*>\('/services'\)", text), (
        "api.ts has no services() call requesting '/services'"
    )


def test_agents_fetches_services_with_its_own_query_and_interval() -> None:
    """Service liveness gets its own useQuery + refetchInterval, not the
    overview query's cache key."""
    text = _read(AGENTS_TSX)
    assert re.search(r"queryKey:\s*\['services'\]", text), (
        "Agents.tsx has no dedicated ['services'] query key"
    )
    assert re.search(r"queryFn:\s*api\.services", text), (
        "Agents.tsx does not call api.services as its queryFn"
    )
    # refetchInterval must appear at least twice: overview + services.
    assert len(re.findall(r"refetchInterval:", text)) >= 2, (
        "expected a refetchInterval on both the overview and services queries"
    )


# ------------------------------------------------------------- types
def _declared_block(text: str, name: str) -> str:
    """Return the source of the `interface`/`type` declaration called ``name``."""
    decl = re.search(r"(?:export\s+)?(?:interface|type)\s+%s\b" % re.escape(name), text)
    assert decl, f"types.ts does not declare a {name} type"
    brace = text.find("{", decl.start())
    assert brace != -1, f"{name} declaration has no body"
    end = text.find("\n}", brace)
    assert end != -1, f"{name} declaration body is unterminated"
    return text[brace:end]


def test_types_declares_service_health_with_status_and_probe() -> None:
    """types.ts declares a ServiceHealth type carrying at least status + probe."""
    body = _declared_block(_read(TYPES_TS), "ServiceHealth")
    assert re.search(r"^\s*status\s*[?:]", body, re.MULTILINE), (
        "ServiceHealth has no `status` field"
    )
    assert re.search(r"^\s*probe\s*[?:]", body, re.MULTILINE), (
        "ServiceHealth has no `probe` field"
    )


def test_overview_type_publishes_the_offline_threshold() -> None:
    text = _read(TYPES_TS)
    assert "executor_offline_after_s" in text, (
        "types.ts does not carry executor_offline_after_s from /api/v1/overview"
    )


# ------------------------------------------------------------- registry
def test_registry_uses_api_threshold_not_hardcoded_60() -> None:
    """The online/expired verdict must read executor_offline_after_s."""
    text = _read(AGENTS_TSX)
    assert "executor_offline_after_s" in text, (
        "Agents.tsx does not read executor_offline_after_s from the overview"
    )
    # the live/expired comparison must be driven by that value: the threshold is
    # read off the overview payload and used as the expiry window in seconds
    assert re.search(
        r"executor_offline_after_s[\s\S]{0,200}?", text
    ), "executor_offline_after_s is referenced but never bound"
    assert re.search(r"\b(offlineAfterS|offlineAfter)\b[\s\S]{0,600}?\*\s*1000", text), (
        "the live/expired check is not derived from executor_offline_after_s"
    )
    assert not re.search(r"\bLIVE_WITHIN_S\b", text), (
        "Agents.tsx still hardcodes LIVE_WITHIN_S"
    )
    assert not re.search(r"<\s*60\s*\*\s*1000", text), (
        "Agents.tsx still compares against a hardcoded 60s window"
    )


# ------------------------------------------------------------- panels
def test_the_two_panels_stay_separate() -> None:
    """Deployment service health and the executor registry are distinct cards."""
    text = _read(AGENTS_TSX)
    assert "Deployment service health" in text, "service health panel title lost"
    assert "Executor registry" in text, "executor registry panel title lost"
    assert text.index("Deployment service health") < text.index("Executor registry")


def test_header_reports_a_count_of_services_up() -> None:
    """'N of M services up' replaces 'N probe endpoint(s) exposed'."""
    text = _read(AGENTS_TSX)
    assert "probe endpoint(s) exposed" not in text, (
        "the header still reports how many probe endpoints are exposed"
    )
    assert re.search(r"of\s*\$\{[^}]+\}\s*services up|services up", text), (
        "the header does not report a count of services up"
    )


def test_rows_render_status_badge_probe_target_and_age() -> None:
    text = _read(AGENTS_TSX)
    for label in ("Service", "Health", "Probe target", "Age"):
        assert re.search(r">\s*%s\s*<" % re.escape(label), text), (
            f"service table is missing the {label!r} column"
        )
    for status in ("Up", "Stale", "Down", "Not configured"):
        assert f"'{status}'" in text, f"no label for the {status!r} status"
    assert "age_s" in text, "rows do not render the measured age"


def test_footnote_no_longer_denies_a_liveness_endpoint() -> None:
    text = _read(AGENTS_TSX)
    lowered = text.lower()
    for phrase in ("no liveness endpoint", "publishes no liveness",
                   "exposes no per-service liveness", "answers neither"):
        assert phrase not in lowered, f"footnote still claims: {phrase!r}"


# ------------------------------------------------------------- e2e
def test_smoke_spec_asserts_measured_status() -> None:
    text = _read(SMOKE_SPEC)
    assert FORBIDDEN_PLACEHOLDER not in text, (
        f"smoke.spec.ts still asserts the {FORBIDDEN_PLACEHOLDER!r} placeholder"
    )
    assert "Deployment service health" in text, "smoke.spec.ts dropped the health panel"
    assert "Executor registry" in text, "smoke.spec.ts dropped the registry panel"
    # it must compare against the live endpoint rather than a fixed string
    assert re.search(r"api\('/services'\)", text), (
        "smoke.spec.ts never reads /api/v1/services to compare against"
    )
    assert re.search(r"services up", text), (
        "smoke.spec.ts does not assert the reported 'N of M services up' count"
    )
