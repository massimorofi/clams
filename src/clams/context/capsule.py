"""The context capsule: the budgeted prompt block the planner ships per task (§8.2).

``render(events, budget_tokens)`` turns the durable context of a workflow into
one fixed-order block::

    ## Workflow                      (default budget 150 tokens)
    ## Completed tasks                (default budget 600 tokens)
    ## Decisions and conventions      (default budget 500 tokens)
    ## Current task                   (default budget 400 tokens)
    ## Previous failure               (default budget 400 tokens)
    ## Advisory (not authoritative)   (default budget 300 tokens)

Every rule here is mechanical. The module does no I/O, reads no clock, calls no
model and never touches the network, so two renders of the same event list are
**byte-identical** — which is what makes a prompt replayable (and testable).

The rules, in one place:

* **Fixed section order.** :data:`SECTION_ORDER` is the order; a section with
  nothing to say is omitted rather than rendered empty.
* **Per-section budgets.** :data:`DEFAULT_SECTION_BUDGETS` (150/600/500/400/400/
  300) overridable through ``settings.context_section_budgets``, a mapping of
  section name -> token budget. Unknown keys are ignored, missing keys keep the
  default.
* **Total cap.** The rendered capsule never exceeds ``budget_tokens``.
* **Overflow marker.** When a section cannot fit all of its lines, the ones that
  did not fit are replaced by exactly one line
  ``- ... N more (truncated)``.
* **Drop order.** When the *whole* capsule is over ``budget_tokens`` entries are
  dropped oldest-first, starting with the completed-task ledger (the biggest and
  most compressible section), then advisory, decisions, failure, current and
  finally the workflow header.
* **Decision dedup.** Decisions and conventions are deduplicated by key
  (``payload["key"]``, else the normalized title) and the **newest** occurrence
  wins.
* **Attribution.** Every content line ends with its provenance: ``(tN)`` for a
  workflow event, ``(attempt N)`` for a failure, ``(advisory)`` for an advisory
  memory. The overflow marker is the only line without provenance — it *is* the
  absence of provenance.
* **Advisory is not authoritative.** The advisory section appears only when
  advisory memories are supplied, and its header says so out loud.

Token counting is a deterministic heuristic (:func:`count_tokens`, ~4 chars per
token, at least 1 per word) rather than a model tokenizer: a real tokenizer
would be an external dependency and would make the budget depend on a shipped
artifact. The heuristic is additive over lines, so section budgets and the
total cap are checked with the same number the tests assert on.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from .events import ContextEvent, scrub_text

__all__ = [
    "SECTION_ORDER",
    "SECTION_TITLES",
    "DEFAULT_SECTION_BUDGETS",
    "DROP_ORDER",
    "TRUNCATION_MARKER",
    "Capsule",
    "render",
    "build_capsule",
    "count_tokens",
    "truncate_to_tokens",
    "section_budgets",
]

#: The fixed section order of a capsule (§8.2). Never reorder this.
SECTION_ORDER: tuple[str, ...] = (
    "workflow",
    "ledger",
    "decisions",
    "current",
    "failure",
    "advisory",
)

#: Header line rendered above each section. The advisory header carries the
#: "not authoritative" label so a model reading the capsule cannot mistake a
#: hint for an instruction.
SECTION_TITLES: dict[str, str] = {
    "workflow": "## Workflow",
    "ledger": "## Completed tasks",
    "decisions": "## Decisions and conventions",
    "current": "## Current task",
    "failure": "## Previous failure",
    "advisory": "## Advisory (not authoritative)",
}

#: Per-section token budgets (§8.2). Overridable via
#: ``settings.context_section_budgets``.
DEFAULT_SECTION_BUDGETS: dict[str, int] = {
    "workflow": 150,
    "ledger": 600,
    "decisions": 500,
    "current": 400,
    "failure": 400,
    "advisory": 300,
}

#: Which section gives up its entries first when the capsule is over budget.
#: The ledger is oldest-first-droppable by design: a stale "already done" line
#: costs less than losing the failure that is being retried right now.
DROP_ORDER: tuple[str, ...] = (
    "ledger",
    "advisory",
    "decisions",
    "failure",
    "current",
    "workflow",
)

#: The single line that replaces everything a section could not fit.
TRUNCATION_MARKER = "- ... {n} more (truncated)"

#: ~4 characters per token, the same ratio ``ContextEvent.approx_tokens`` uses.
_TOKEN_CHARS = 4

_WS = re.compile(r"\s+")
_TRAILING_DIGITS = re.compile(r"(\d+)\s*$")
_MARKER_RE = re.compile(r"^- \.\.\. \d+ more \(truncated\)$")


# ------------------------------------------------------------------- tokens
def count_tokens(text: Any) -> int:
    """Deterministic token estimate: >=1 per word, ~4 chars per token.

    Additive over lines (newlines are just whitespace), which is what lets the
    per-section budgets and the total cap share one number.
    """
    if text is None:
        return 0
    total = 0
    for word in _WS.split(str(text).strip()):
        if not word:
            continue
        total += max(1, -(-len(word) // _TOKEN_CHARS))
    return total


def _take_words(line: str, max_tokens: int) -> str:
    """The leading words of ``line`` that fit in ``max_tokens``."""
    kept: list[str] = []
    used = 0
    for word in _WS.split(line.strip()):
        cost = max(1, -(-len(word) // _TOKEN_CHARS))
        if used + cost > max_tokens:
            break
        kept.append(word)
        used += cost
    return " ".join(kept)


def truncate_to_tokens(text: Any, max_tokens: int) -> str:
    """The longest prefix of ``text`` whose :func:`count_tokens` <= max_tokens."""
    if not text or max_tokens <= 0:
        return ""
    out: list[str] = []
    used = 0
    for line in str(text).split("\n"):
        cost = count_tokens(line)
        if used + cost <= max_tokens:
            out.append(line)
            used += cost
            continue
        room = max_tokens - used
        if room > 0:
            clipped = _take_words(line, room)
            if clipped:
                out.append(clipped)
        break
    return "\n".join(out)


# -------------------------------------------------------------- attribution
def _one_line(text: Any, limit: int = 160) -> str:
    """Collapse whitespace and clip to ``limit`` chars (single rendered line)."""
    flat = " ".join(str(text or "").split())
    if len(flat) > limit:
        flat = flat[:limit].rstrip() + "..."
    return flat


def _task_ordinals(events: Sequence[ContextEvent]) -> dict[str, int]:
    """task_id -> 1-based ordinal, in order of first appearance."""
    ordinals: dict[str, int] = {}
    for ev in events:
        key = "" if ev.task_id is None else str(ev.task_id)
        if key and key not in ordinals:
            ordinals[key] = len(ordinals) + 1
    return ordinals


def _task_attr(event: ContextEvent, ordinals: dict[str, int]) -> str:
    """``(tN)`` for an event.

    A task id that already ends in a number ("t3", "task-2", "4") keeps that
    number so the capsule agrees with the planner's own task numbering; any
    other id falls back to its first-appearance ordinal.
    """
    key = "" if event.task_id is None else str(event.task_id)
    if not key:
        return "(t1)"
    match = _TRAILING_DIGITS.search(key)
    if match:
        return f"(t{int(match.group(1))})"
    return f"(t{ordinals.get(key, 1)})"


def _attempt_attr(event: ContextEvent) -> str:
    """``(attempt N)`` for a failure event."""
    payload = event.payload or {}
    for field in ("attempt", "attempt_no", "attempt_number", "n"):
        value = payload.get(field)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return f"(attempt {value})"
        if isinstance(value, str) and value.strip().isdigit():
            return f"(attempt {int(value.strip())})"
    return "(attempt 1)"


def _advisory_attr() -> str:
    return "(advisory)"


def _detail(event: ContextEvent) -> str:
    """: title, then a one-line body snippet when there is a body."""
    title = _one_line(event.title)
    body = _one_line(event.body)
    if event.body_truncated and body and not body.endswith("..."):
        body += "..."
    return f"{title}: {body}" if body else title


def _line(text: str, attribution: str) -> str:
    return f"- {text} {attribution}"


def _decision_key(event: ContextEvent) -> str:
    """Dedup key: ``payload["key"]`` when present, else the normalized title."""
    payload = event.payload or {}
    key = payload.get("key") or payload.get("decision_key")
    if key:
        return " ".join(str(key).split()).casefold()
    return " ".join(str(event.title or "").split()).casefold()


def _dedup_newest_first(entries: Sequence[tuple[str, int, str]]) -> list[str]:
    """Keep the newest entry per key, emit survivors in original order.

    ``entries`` is ``(key, index, rendered_line)`` in oldest-first order. The
    newest occurrence of a key wins; the surviving lines stay in the order of
    their (winning) occurrence so the render is stable.
    """
    newest: dict[str, int] = {}
    for key, index, _ in entries:
        newest[key] = max(newest.get(key, -1), index)
    return [line for key, index, line in entries if newest.get(key) == index]


# --------------------------------------------------------- section builders
#: Which section each durable kind belongs to (§8.2).
KIND_SECTIONS: dict[str, str] = {
    "objective": "workflow",
    "change": "ledger",
    "checkpoint": "ledger",
    "decision": "decisions",
    "convention": "decisions",
    "question": "decisions",
    "answer": "decisions",
    "plan": "current",
    "failure": "failure",
}


def _memory_parts(memory: Any) -> tuple[str, str]:
    """``(title, body)`` from a memory-ish object (event, mapping or string)."""
    if isinstance(memory, ContextEvent):
        return scrub_text(memory.title), scrub_text(memory.body)
    if isinstance(memory, Mapping):
        title = memory.get("title") or memory.get("key") or memory.get("name") or ""
        body = memory.get("body") or memory.get("text") or memory.get("value") or ""
        return str(title), str(body)
    return str(memory or ""), ""


def _section_lines(events: Sequence[ContextEvent],
                   ordinals: dict[str, int]) -> dict[str, list[str]]:
    """The un-trimmed content lines of every section, in oldest-first order."""
    buckets: dict[str, list[str]] = {name: [] for name in SECTION_ORDER}
    decisions: list[tuple[str, int, str]] = []

    for index, ev in enumerate(events):
        section = KIND_SECTIONS.get(ev.kind)
        if section is None:
            continue
        attr = _attempt_attr(ev) if section == "failure" else _task_attr(ev, ordinals)
        line = _line(_detail(ev), attr)
        if section == "decisions":
            decisions.append((_decision_key(ev), index, line))
            continue
        buckets[section].append(line)

    buckets["decisions"] = _dedup_newest_first(decisions)
    return buckets


def _workflow_identity(events: Sequence[ContextEvent],
                       workflow_id: Optional[str]) -> list[str]:
    """The header lines that name the workflow (attributed to the first task)."""
    wid = workflow_id or next((e.workflow_id for e in events if e.workflow_id), "")
    return [f"- workflow: {wid} (t1)"] if wid else []


def _advisory_lines(memories: Optional[Iterable[Any]]) -> list[str]:
    lines: list[str] = []
    for memory in memories or []:
        if memory is None:
            continue
        title, body = _memory_parts(memory)
        text = _one_line(title)
        snippet = _one_line(body)
        if text and snippet:
            text = f"{text}: {snippet}"
        elif not text:
            text = snippet
        if not text:
            continue
        lines.append(_line(text, _advisory_attr()))
    return lines


# --------------------------------------------------------------- budget math
def section_budgets(settings: Any = None) -> dict[str, int]:
    """Per-section budgets with ``settings.context_section_budgets`` applied.

    ``settings`` may be a Settings-like object, a mapping carrying the key, or
    the mapping of budgets itself. Unknown section names are ignored; a section
    that is absent keeps its default.
    """
    budgets = dict(DEFAULT_SECTION_BUDGETS)
    override: Any = None
    if settings is not None:
        if isinstance(settings, Mapping):
            override = settings.get("context_section_budgets", None)
            if override is None and all(k in budgets for k in settings):
                override = settings
        else:
            override = getattr(settings, "context_section_budgets", None)
    if isinstance(override, Mapping):
        for name, value in override.items():
            if name in budgets and value is not None:
                budgets[name] = max(0, int(value))
    return budgets


def _marker(dropped: int) -> str:
    return TRUNCATION_MARKER.format(n=dropped)


def _section_cost(name: str, lines: Sequence[str], dropped: int) -> int:
    total = count_tokens(SECTION_TITLES[name]) + sum(count_tokens(l) for l in lines)
    if dropped:
        total += count_tokens(_marker(dropped))
    return total


def _fit_section(name: str, lines: Sequence[str],
                 budget: int) -> tuple[list[str], int]:
    """Trim a section to its own budget, keeping the **newest** lines.

    Returns ``(kept_lines, dropped)``. Whatever did not fit is represented by a
    single ``- ... N more (truncated)`` line, and that line is itself paid for
    out of the section budget.
    """
    header = SECTION_TITLES[name]
    header_cost = count_tokens(header)
    if not lines:
        return [], 0
    if budget <= header_cost:
        # No room for content at all; the section renders nothing.
        return [], len(lines)

    avail = budget - header_cost
    kept: list[str] = []
    used = 0
    dropped = 0
    reversed_lines = list(reversed(list(lines)))
    for offset, line in enumerate(reversed_lines):
        cost = count_tokens(line)
        if used + cost > avail:
            # Everything older than this point goes: the kept set is always a
            # contiguous newest suffix, never a swiss-cheese subset.
            dropped = len(lines) - offset
            break
        kept.append(line)
        used += cost
    kept.reverse()

    if dropped:
        # The marker has to fit too; give up older lines until it does.
        while kept and used + count_tokens(_marker(dropped)) > avail:
            used -= count_tokens(kept.pop(0))
            dropped += 1
        if used + count_tokens(_marker(dropped)) > avail:
            # Not even header + marker fit: the section is dropped whole.
            return [], len(lines)
    return kept, dropped


# ------------------------------------------------------------------ capsule
@dataclass(frozen=True)
class Capsule:
    """One rendered, budgeted context capsule.

    ``text`` is what goes into the prompt; the rest is what the planner (and
    the tests) need to reason about the render without re-parsing it:
    ``sections`` maps section name -> rendered lines (marker included),
    ``tokens`` is :func:`count_tokens` of ``text``, ``truncated`` says whether
    anything was dropped, and ``dropped_entries`` counts them.
    """

    text: str
    sections: tuple[tuple[str, tuple[str, ...]], ...] = ()
    tokens: int = 0
    budget_tokens: int = 0
    section_budgets: tuple[tuple[str, int], ...] = ()
    truncated: bool = False
    dropped_entries: int = 0

    @property
    def section_names(self) -> tuple[str, ...]:
        """The sections that were rendered, in capsule order."""
        return tuple(name for name, _ in self.sections)

    def lines(self, name: str) -> tuple[str, ...]:
        """The rendered content lines of one section ("" when absent)."""
        for section, lines in self.sections:
            if section == name:
                return lines
        return ()

    def has_section(self, name: str) -> bool:
        return any(section == name for section, _ in self.sections)

    @property
    def within_budget(self) -> bool:
        return self.tokens <= self.budget_tokens

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.text


def _render_blocks(kept: dict[str, list[str]],
                   dropped: dict[str, int]) -> list[str]:
    blocks: list[str] = []
    for name in SECTION_ORDER:
        lines = kept[name]
        if not lines:
            continue
        block = [SECTION_TITLES[name], *lines]
        if dropped[name]:
            block.append(_marker(dropped[name]))
        blocks.append("\n".join(block))
    return blocks


def _total(kept: dict[str, list[str]], dropped: dict[str, int]) -> int:
    return sum(_section_cost(name, kept[name], dropped[name])
               for name in SECTION_ORDER if kept[name])


def build_capsule(events: Iterable[ContextEvent], budget_tokens: int,
                  *, settings: Any = None,
                  memories: Optional[Iterable[Any]] = None,
                  workflow_id: Optional[str] = None) -> Capsule:
    """Build the :class:`Capsule` for ``events`` under ``budget_tokens``.

    Pure: same inputs -> byte-identical output. ``events`` is taken in the
    order given (the provider returns them oldest-first) and is never mutated.
    """
    ordered = [ev for ev in (events or ()) if ev is not None]
    budget = 0 if budget_tokens is None else max(0, int(budget_tokens))
    budgets = section_budgets(settings)
    if budget <= 0:
        # Nothing fits, so nothing is rendered: an empty capsule is the only
        # render that can never break the total cap.
        return Capsule(text="", tokens=0, budget_tokens=0,
                       section_budgets=tuple((n, budgets[n])
                                             for n in SECTION_ORDER))
    ordinals = _task_ordinals(ordered)

    raw = _section_lines(ordered, ordinals)
    if raw["workflow"]:
        raw["workflow"] = _workflow_identity(ordered, workflow_id) + raw["workflow"]
    raw["advisory"] = _advisory_lines(memories)

    kept: dict[str, list[str]] = {}
    dropped: dict[str, int] = {}
    for name in SECTION_ORDER:
        kept[name], dropped[name] = _fit_section(name, raw[name], budgets[name])

    # Total cap: drop oldest-first, ledger first, until the capsule fits.
    if budget > 0:
        for name in DROP_ORDER:
            while kept[name] and _total(kept, dropped) > budget:
                if _section_cost(name, kept[name], dropped[name]) <= 0:
                    break
                kept[name].pop(0)
                dropped[name] += 1
                while (kept[name] and _section_cost(name, kept[name],
                                                    dropped[name]) > budgets[name]):
                    kept[name].pop(0)
                    dropped[name] += 1

    blocks = _render_blocks(kept, dropped)
    text = "\n\n".join(blocks)

    # Last resort: a budget so small that even the headers do not fit.
    if count_tokens(text) > budget:
        leftover = sum(len(kept[n]) for n in SECTION_ORDER) + sum(
            dropped.values())
        marker = _marker(max(1, leftover))
        marker_cost = count_tokens(marker)
        if marker_cost > budget:
            # Even the marker alone is over budget: clip it so the cap holds.
            text = truncate_to_tokens(marker, budget)
        else:
            text = truncate_to_tokens(text, budget - marker_cost)
            text = f"{text}\n{marker}" if text else marker
        for name in SECTION_ORDER:
            dropped[name] += len(kept[name])
            kept[name] = []

    sections = tuple((name, tuple(kept[name] +
                                  ([_marker(dropped[name])] if dropped[name]
                                   else [])))
                     for name in SECTION_ORDER if kept[name])
    return Capsule(
        text=text,
        sections=sections,
        tokens=count_tokens(text),
        budget_tokens=budget,
        section_budgets=tuple((n, budgets[n]) for n in SECTION_ORDER),
        truncated=any(dropped.values()),
        dropped_entries=sum(dropped.values()),
    )


def render(events: Iterable[ContextEvent], budget_tokens: int, *,
           settings: Any = None, memories: Optional[Iterable[Any]] = None,
           workflow_id: Optional[str] = None) -> str:
    """Render the §8.2 capsule for ``events`` capped at ``budget_tokens``."""
    return build_capsule(events, budget_tokens, settings=settings,
                         memories=memories, workflow_id=workflow_id).text
