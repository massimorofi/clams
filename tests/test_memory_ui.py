"""Contract gate for the Memory panel (UI of the memory-management spec).

The panel is React/TypeScript; this gate reads the TS/TSX sources as text and
enforces the contract the mockup (GitHub issue #231, memory_mockup.html) and
the UI design section of ``todo/memory_management_specs.md`` define:

  * ``frontend/src/components/Memory.tsx`` renders the mockup's key sections
    (stats strip, project chips, toolbar, memory table with confidence bars /
    decay ghosts / tombstone states, compact modal with preview->apply gating
    and the undo-disabled-after-purge rule, distinct empty states);
  * every call goes through ``frontend/src/api.ts`` against the
    ``/api/v1/memory/*`` endpoints;
  * the panel is routed at ``#/memory`` and sits in the sidebar between
    Improvements and Activity;
  * the panel subscribes to the existing SSE stream and refreshes on
    ``scope="memory"`` events.

Stdlib only, synchronous, no fixtures against the live stack — same pattern as
``tests/unit/test_agents_panel_contract.py``.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
MEMORY_TSX = FRONTEND_SRC / "components" / "Memory.tsx"
API_TS = FRONTEND_SRC / "api.ts"
APP_TSX = FRONTEND_SRC / "App.tsx"
SIDEBAR_TSX = FRONTEND_SRC / "components" / "Sidebar.tsx"
SPEC_MD = REPO_ROOT / "todo" / "memory_management_specs.md"


def _read(path: Path) -> str:
    assert path.is_file(), f"missing required source file: {path.relative_to(REPO_ROOT)}"
    return path.read_text(encoding="utf-8")


# ------------------------------------------------------------------- seed
def test_memory_spec_document_is_present() -> None:
    """The spec the panel implements is in the repo and has a UI design section."""
    text = _read(SPEC_MD)
    assert "## UI design" in text, "the spec has no UI design section"


def test_memory_component_exists() -> None:
    """frontend/src/components/Memory.tsx is the panel's component."""
    text = _read(MEMORY_TSX)
    assert "export function MemoryView" in text, "Memory.tsx does not export MemoryView"


# ------------------------------------------------------- backend endpoints
def test_api_ts_calls_the_memory_endpoints() -> None:
    """Every /api/v1/memory/* route from the previous task has an api.ts call."""
    text = _read(API_TS)
    for route in (
        "'/memory/projects'",
        "'/memory/stats'",
        "/memory/list",
        "'/memory/release'",
        "'/memory/compact'",
        "/pin",
        "/unpin",
        "/restore",
    ):
        assert route in text, f"api.ts never references {route}"


def test_api_memory_calls_are_under_the_versioned_prefix() -> None:
    """Memory calls go through request() (which prefixes /api/v1), not raw fetch."""
    text = _read(API_TS)
    for fn in ("memoryProjects", "memoryStats", "memoryList", "memoryRelease",
               "memoryCompact", "memoryPin", "memoryUnpin", "memoryRestore"):
        assert re.search(rf"\b{fn}\b", text), f"api.ts has no {fn}()"
    assert re.search(r"memoryCompact:.*?request<MemoryCompactResponse>\('/memory/compact'",
                     text, re.DOTALL), "memoryCompact must POST via request()"


def test_dry_run_first_on_release_and_compact() -> None:
    """The UI's happy path is the API's: preview with dry_run=true, write with false."""
    text = _read(API_TS)
    assert re.search(r"memoryRelease:.*?dry_run", text, re.DOTALL)
    assert re.search(r"memoryCompact:.*?dry_run", text, re.DOTALL)
    memory = _read(MEMORY_TSX)
    assert "dry_run: true" in memory, "Memory.tsx never sends a dry_run preview"
    assert "dry_run: false" in memory, "Memory.tsx never sends the applied write"


# ------------------------------------------------------------- routing/nav
def test_sidebar_has_memory_between_improvements_and_activity() -> None:
    text = _read(SIDEBAR_TSX)
    assert "'memory'" in text, "Sidebar has no memory view id"
    assert re.search(r"\{ id: 'memory', label: 'Memory'", text), \
        "Sidebar has no Memory nav entry"
    nav = text[text.index("NAV_ITEMS"):]
    assert nav.index("'improvements'") < nav.index("'memory'") < nav.index("'activity'"), \
        "Memory must sit between Improvements and Activity"


def test_app_routes_hash_memory_to_the_view() -> None:
    """Route #/memory: the hash drives the view and renders MemoryView."""
    text = _read(APP_TSX)
    assert "MemoryView" in text, "App.tsx does not render MemoryView"
    assert "view === 'memory'" in text, "App.tsx has no memory view branch"
    assert "location.hash" in text, "App.tsx does not read the hash route"
    assert "hashchange" in text, "App.tsx does not follow hash navigation"
    assert re.search(r"#/\$\{view\}|`#/", text), "App.tsx does not build #/<view> hashes"


# ------------------------------------------------------------- stats strip
def test_stats_strip_sections() -> None:
    """live+released, tokens, DB share % with warning above 5%, last compaction."""
    text = _read(MEMORY_TSX)
    assert "live memories" in text
    assert "released" in text
    assert "tokens stored" in text
    assert "DB_SHARE_WARN = 0.05" in text, "DB share warning threshold must be 5%"
    assert "shareWarn" in text, "DB share card has no warning tone"
    assert "last compaction" in text, "no last-compaction card"


def test_last_compaction_from_scope_memory_audit_event() -> None:
    """The last-compaction card is fed by the newest scope=memory compact event."""
    text = _read(MEMORY_TSX)
    assert "memory_compacted" in text, "compact audit events are not consumed"
    assert "CompactionInfo" in text


# --------------------------------------------------------------- chips/toolbar
def test_project_chips_from_get_projects() -> None:
    text = _read(MEMORY_TSX)
    assert "api.memoryProjects" in text, "chips are not fed by GET /memory/projects"
    assert ">All<" in text or "'All'" in text or "All\n" in text, "no All chip"
    assert "released" in text
    assert re.search(r"project_key", text), "chips do not render per-project counts"


def test_toolbar_controls() -> None:
    text = _read(MEMORY_TSX)
    assert re.search(r"setTimeout\(", text), "search is not debounced"
    assert "Search" in text
    assert "All kinds" in text, "no kind filter"
    assert "show released" in text, "no show-released toggle"
    for label in ("Sort: confidence", "Sort: size", "Sort: age"):
        assert label in text, f"toolbar has no {label!r} sort option"
    assert "Select" in text
    assert "Compact…" in text, "no Compact… button"


# ------------------------------------------------------------------- table
def test_table_columns_and_states() -> None:
    text = _read(MEMORY_TSX)
    for column in ("Kind", "Memory", "Confidence", "Tokens", "Untouched"):
        assert re.search(r">\s*%s\s*<" % re.escape(column), text), \
            f"table is missing the {column!r} column"
    # kind badge + bold key + truncated expandable value
    assert "font-semibold" in text and "expand" in text
    # confidence bar with decay ghost marker
    assert "confidenceTone" in text, "confidence bar has no threshold coloring"
    assert "Decay ghost" in text or "decay ghost" in text.lower(), "no decay ghost marker"
    assert "decayed_confidence" in text
    # would_drop rows render strikethrough
    assert "line-through" in text and "would_drop" in text
    assert "will drop" in text
    # tombstoned rows: dimmed + released date + Restore
    assert "opacity-50" in text, "tombstoned rows are not dimmed"
    assert "released " in text and "Restore" in text
    # pin star toggle
    assert "★" in text and "☆" in text, "no pin star toggle"
    assert "memoryPin" in text and "memoryUnpin" in text
    # days untouched
    assert "days_untouched" in text


# -------------------------------------------------------------- compact modal
def test_compact_modal_ops_and_params() -> None:
    text = _read(MEMORY_TSX)
    for op in ("decay_prune", "dedupe", "purge_tombstones"):
        assert op in text, f"compact modal has no {op} op"
    for param in ("factor", "every_days", "drop_below", "older_than_days"):
        assert param in text, f"compact modal has no per-op {param} param"
    assert "Dry-run preview" in text


def test_compact_preview_gates_apply() -> None:
    """Apply is disabled until a preview exists for the *current* params."""
    text = _read(MEMORY_TSX)
    assert re.search(r"preview\.sig !== sig", text), \
        "Apply is not gated on a preview of the current params"
    assert re.search(r"setPreview\(null\)", text), \
        "changing params must invalidate the preview"
    assert "Apply compaction" in text


def test_compact_undo_rules() -> None:
    """Undo restores the ids returned by the apply response; disabled after purge."""
    text = _read(MEMORY_TSX)
    assert "applied.ids" in text or "applied?.ids" in text, \
        "Undo does not use the ids from the apply response"
    assert "memoryRestore" in text, "Undo does not call the restore endpoint"
    assert re.search(r"applied\.ops\.includes\('purge_tombstones'\)", text), \
        "Undo is not disabled when purge_tombstones was applied"
    assert "undoDisabled" in text


# ---------------------------------------------------------------- empty states
def test_empty_states_are_distinct() -> None:
    text = _read(MEMORY_TSX)
    # "no project has memories yet"
    assert "No project has memories yet" in text
    assert "CLAMS_MEMORY_PROMOTE" in text
    assert "docs/workflow-memory.md" in text
    assert "Refresh" in text
    # "all released" with a restore-all preview
    assert "All memories here are released" in text
    assert "Preview restore all" in text
    assert "Restore all" in text


# ---------------------------------------------------------------------- SSE
def test_sse_refresh_on_scope_memory() -> None:
    """The panel subscribes to the existing events stream and refreshes on
    scope=memory events, so CLI-side prunes update the UI."""
    text = _read(MEMORY_TSX)
    assert "EventSource" in text, "no SSE subscription"
    assert "/api/v1/events" in text, "SSE subscription is not the existing events stream"
    assert re.search(r"scope\s*!==\s*'memory'", text), "no scope=memory filter"
    assert "invalidateQueries" in text, "memory events do not trigger a refresh"


# ------------------------------------------------------------- api wiring
def test_component_calls_only_through_api_ts() -> None:
    """Memory.tsx must not fetch() the backend directly: everything via api.ts."""
    text = _read(MEMORY_TSX)
    assert not re.search(r"\bfetch\(", text), \
        "Memory.tsx calls fetch() directly instead of frontend/src/api.ts"
    for call in ("api.memoryStats", "api.memoryProjects", "api.memoryList",
                 "api.memoryRelease", "api.memoryCompact", "api.memoryPin",
                 "api.memoryUnpin", "api.memoryRestore"):
        assert call in text, f"Memory.tsx never calls {call}"
