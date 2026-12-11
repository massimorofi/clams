"""Cumulative transcript budget per executor session.

The spill work bounds *one* ``run:`` command's transcript entry
(``OUTPUT_TAIL_LIMIT`` chars kept, the rest spilled to an artifact file);
this module bounds the *session*. It tracks the cumulative transcript usage
of each executor session — every chat exchange the runner has on that
session plus every command output the evidence gate records — and, once the
total crosses a configured warning threshold (before the practical size
budget is reached), produces a warning the runner injects into the
executor's prompt: the transcript is near budget, so keep command output
compact or redirect large output to files. The warning fires once per
crossing — a session that stays near budget is not nagged on every prompt.

Spilled output is accounted at its full size, not the bounded excerpt: the
transcript entry keeps only ``OUTPUT_TAIL_LIMIT`` chars, but the session
still *produced* all of it, and the warning exists precisely to curb the
volume of output the executor generates. ``EvidenceGate._record_output``
records the full length as ``output_chars`` on a spilled entry, so the
accounting sees the true size; entries without the field (normal-sized
output, or evidence predating the field) contribute their excerpt length,
which for un-spilled output is the full length.

Configuration: the runner reads ``transcript_budget_chars`` and
``transcript_warn_fraction`` off its settings when present (getattr, so no
migration of .env.example is implied) and falls back to the defaults below.
A non-positive budget disables the warning entirely.
"""
from __future__ import annotations

from typing import Any, Optional

#: Default practical size budget for one executor session's cumulative
#: transcript, in characters. Large enough that a normal task never notices
#: it, small enough that a runaway-output session warns while the agent can
#: still adapt mid-workflow.
DEFAULT_TRANSCRIPT_BUDGET_CHARS = 250_000

#: Fraction of the budget at which the warning is injected: the executor is
#: told the transcript is *near* budget, not past it, so there is room left
#: to finish the task with leaner output.
DEFAULT_WARN_FRACTION = 0.8

#: First line of the injected warning; tests and the runner key off it.
WARNING_HEADER = "TRANSCRIPT BUDGET WARNING"


def budget_warning_text(used: int, budget: int, threshold: int) -> str:
    """The warning block injected into the executor's prompt."""
    pct = int(100 * used / budget) if budget > 0 else 100
    return (
        f"{WARNING_HEADER}: this executor session's cumulative transcript "
        f"usage ({used} chars) has crossed the warning threshold "
        f"({threshold} chars) and is near its practical size budget "
        f"({budget} chars, {pct}% used). Keep command output compact (quiet "
        "flags, head/tail, targeted greps) and redirect large output to "
        "files instead of printing it; oversized output is spilled to an "
        "artifact and only a bounded excerpt reaches the transcript.")


def evidence_output_chars(evidence: Optional[dict[str, Any]]) -> int:
    """Transcript chars one gate run contributed, spilled output at full size.

    A spilled entry keeps a bounded ``output_tail`` but records the complete
    length as ``output_chars``; the budget counts the complete length, so a
    session that printed megabytes warns even though the transcript only
    kept the excerpts.
    """
    total = 0
    for c in (evidence or {}).get("checks") or []:
        if not isinstance(c, dict) or c.get("check") != "run":
            continue
        full = c.get("output_chars")
        if isinstance(full, (int, float)) and int(full) > 0:
            total += int(full)
        else:
            total += len(str(c.get("output_tail") or ""))
    return total


class TranscriptBudget:
    """Cumulative transcript usage per executor session, with a warn mark.

    Keyed by ``session_ref``: each executor session accumulates on its own,
    and a rolled-over session (new ref, empty transcript) starts from zero.
    ``warning_for`` returns the injection block once usage has *crossed*
    (reached) the threshold — ``budget * warn_fraction`` — and the budget
    itself has not been configured away. It warns **once per crossing**:
    the first call after a session crosses the threshold returns the block
    and marks the crossing; later calls stay silent while usage remains at
    or above the threshold. A fresh crossing re-arms the warning — either
    usage falling back below the threshold, or a rolled-over session (new
    ref, zero usage), which is why the warn mark is tracked per session.
    """

    def __init__(self, budget_chars: int = DEFAULT_TRANSCRIPT_BUDGET_CHARS,
                 warn_fraction: float = DEFAULT_WARN_FRACTION) -> None:
        self.budget_chars = int(budget_chars)
        self.warn_fraction = float(warn_fraction)
        self._usage: dict[str, int] = {}
        self._warned: set[str] = set()

    @classmethod
    def from_settings(cls, settings: Any) -> "TranscriptBudget":
        """Build from a Settings-like object; absent attributes use defaults."""
        return cls(
            int(getattr(settings, "transcript_budget_chars",
                        DEFAULT_TRANSCRIPT_BUDGET_CHARS)),
            float(getattr(settings, "transcript_warn_fraction",
                          DEFAULT_WARN_FRACTION)))

    @property
    def enabled(self) -> bool:
        return self.budget_chars > 0 and 0 < self.warn_fraction <= 1

    @property
    def threshold(self) -> int:
        return int(self.budget_chars * self.warn_fraction)

    def add(self, session_ref: str, chars: int) -> int:
        """Accumulate ``chars`` onto the session's transcript usage."""
        key = str(session_ref or "")
        total = self._usage.get(key, 0) + max(0, int(chars))
        self._usage[key] = total
        return total

    def usage(self, session_ref: str) -> int:
        return self._usage.get(str(session_ref or ""), 0)

    def is_near_budget(self, session_ref: str) -> bool:
        if not self.enabled:
            return False
        return self.usage(session_ref) >= self.threshold

    def warning_for(self, session_ref: str) -> str:
        """The warning block to inject, or '' when not near budget.

        Once per crossing: the first call after the session's usage crosses
        the threshold returns the block (naming the threshold and the
        current output size) and marks the crossing as warned; later calls
        return '' while usage stays at or above the threshold. Falling back
        below it re-arms the warning for a future crossing.
        """
        key = str(session_ref or "")
        if not self.is_near_budget(key):
            self._warned.discard(key)
            return ""
        if key in self._warned:
            return ""
        self._warned.add(key)
        return budget_warning_text(self.usage(key),
                                   self.budget_chars, self.threshold)
