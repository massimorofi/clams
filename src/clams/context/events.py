"""ContextEvent — the single unit of durable workflow context (§ context plan).

One event is one thing worth remembering about a workflow: the objective, a
decision that was taken, a change that landed, a failure, a convention learned,
a question and its answer, a checkpoint, or a plan. Events are appended to an
append-only log; nothing here mutates or deletes them (retention is the
provider's ``purge``).

Validation is deliberately strict and cheap, because every planner cycle
appends:

``kind``      one of :data:`KINDS` (anything else is a programming error).
``title``     single line, <= :data:`TITLE_MAX_CHARS`. Multi-line or
              over-length titles are **rejected** — a title is an index entry
              that the planner ships verbatim, so a truncated title would be a
              silently wrong summary.
``body``      <= :data:`BODY_MAX_CHARS`. Over-length bodies are **truncated**
              to the cap by default (``on_overflow="truncate"``) and the event
              records ``body_truncated=True`` so the planner can show that the
              text was clipped; ``on_overflow="raise"`` rejects instead.
``payload``   free-form extras, stored as ``payload_json``.

``scrub()`` redacts secret-looking substrings before anything is persisted,
reusing the same rules Clams already applies to logs and remotes (URL
credentials are stripped from git remotes in
``clams.executor.worktree.WorktreeManager._scrub_remote``; the token shapes
below are the ones that show up in agent output). A secret that reaches
``context_events`` would be replayed into every later prompt of the workflow,
so scrubbing is applied by the provider on append, not left to callers.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import re
from typing import Any, Iterable, Optional

__all__ = [
    "KINDS",
    "TITLE_MAX_CHARS",
    "BODY_MAX_CHARS",
    "REDACTED",
    "SECRET_PATTERNS",
    "ContextEventError",
    "ContextEvent",
    "scrub_text",
    "normalize_title",
    "normalize_body",
]

#: The vocabulary of durable context. ``objective`` is set once per workflow,
#: ``plan``/``checkpoint`` are the replay anchors, ``decision``/``change``/
#: ``failure``/``convention`` are what later tasks need as background, and
#: ``question``/``answer`` carry the human-in-the-loop exchanges.
KINDS: tuple[str, ...] = (
    "objective",
    "decision",
    "change",
    "failure",
    "convention",
    "question",
    "answer",
    "checkpoint",
    "plan",
)

TITLE_MAX_CHARS = 200
BODY_MAX_CHARS = 2000

#: Replacement marker for a redacted secret. Short and unmistakable so a human
#: reading a replayed context knows something was removed (and does not mistake
#: the marker for part of the credential).
REDACTED = "***"


def _c(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns))


#: (pattern, replacement) pairs applied in order by :func:`scrub_text`.
#:
#: Mirrors the credential-stripping rule already used on git remotes
#: (``https://user:token@`` -> ``https://user:***@``) plus the token shapes that
#: appear in agent/tool output: GitHub, OpenAI-style, Slack, AWS, bearer
#: headers, PEM private keys and ``<name>_token|secret|password = value`` pairs.
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # scheme://user:password@host  ->  keep the user, drop the password
    (re.compile(r"(?i)\b(https?|ssh|git)://([^\s/:@]{1,64}:)([^\s/@]{1,256})@"),
     r"\1\2" + REDACTED + "@"),
    # provider-prefixed access tokens
    (_c(r"\bgh[pousr]_[A-Za-z0-9]{6,255}",
        r"\bgithub_pat_[A-Za-z0-9_]{6,255}",
        r"\bsk-[A-Za-z0-9_\-]{6,255}",
        r"\bxox[baprs]-[A-Za-z0-9\-]{6,255}",
        r"\bAKIA[0-9A-Z]{6,32}",
        r"\bglpat-[A-Za-z0-9_\-]{6,255}"),
     REDACTED),
    # Authorization: Bearer <token>
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)?[a-z0-9_\-]*bearer[a-z0-9_]*"
                r"\s*[:=]?\s+([A-Za-z0-9\-_\.=~\/\+]{6,}={0,3})"),
     "bearer " + REDACTED),
    # PEM private key material (whole block, may span lines)
    (re.compile(r"-----BEGIN[A-Z ]*PRIVATE KEY-----[\s\S]{0,4096}?"
                r"-----END[A-Z ]*PRIVATE KEY-----"),
     REDACTED),
    # key = value / key: value for anything that looks like a credential field
    (re.compile(r"(?i)\b([a-z0-9]*(?:token|secret|password|passwd|pwd|apikey|"
                r"api[_-]?key|access[_-]?key|credential|cookie|session)[a-z0-9]*)"
                r"(\s*[:=]\s*)(['\"]?)([^\s'\";,)]{4,})(\3)"),
     r"\1\2\3" + REDACTED + r"\5"),
)


def scrub_text(text: Optional[str]) -> str:
    """Redact every secret-looking substring of ``text`` (None -> "")."""
    if not text:
        return ""
    out = str(text)
    for pattern, repl in SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _scrub_value(value: Any) -> Any:
    """Recursively scrub strings inside payload extras."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, list):
        return [_scrub_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(v) for v in value)
    if isinstance(value, dict):
        return {k: _scrub_value(v) for k, v in value.items()}
    return value


def normalize_title(title: Any, *, limit: int = TITLE_MAX_CHARS) -> str:
    """Single-line, length-capped title. Raises :class:`ContextEventError`."""
    text = "" if title is None else str(title)
    text = text.replace("\r\n", "\n").strip()
    if not text:
        raise ContextEventError("title is required")
    if "\n" in text or "\r" in text:
        raise ContextEventError(
            f"title must be a single line ({len(text)} chars, "
            "contains a newline)")
    if len(text) > limit:
        raise ContextEventError(
            f"title is {len(text)} chars, over the {limit}-char cap")
    return text


def normalize_body(body: Any, *, limit: int = BODY_MAX_CHARS,
                   on_overflow: str = "truncate") -> tuple[str, bool]:
    """Return ``(body, truncated)``. ``on_overflow`` is ``truncate|raise``."""
    if on_overflow not in ("truncate", "raise"):
        raise ContextEventError(
            f"on_overflow must be truncate|raise, got {on_overflow!r}")
    text = "" if body is None else str(body)
    if len(text) <= limit:
        return text, False
    if on_overflow == "raise":
        raise ContextEventError(
            f"body is {len(text)} chars, over the {limit}-char cap")
    # Keep the head and mark the cut so a reader (and the planner's budget math)
    # knows the text was clipped rather than complete.
    return text[:limit], True



class ContextEventError(ValueError):
    """Invalid context event (bad kind, multi-line / over-length title, ...)."""


@dataclasses.dataclass
class ContextEvent:
    """One append-only entry of workflow context.

    Constructing an event validates it: ``kind`` must be in :data:`KINDS`,
    ``title`` must be a single line of at most :data:`TITLE_MAX_CHARS`, and
    ``body`` is capped at :data:`BODY_MAX_CHARS` (truncated by default,
    rejected when built with ``on_overflow="raise"``).
    """

    kind: str
    title: str
    body: str = ""
    workflow_id: str = ""
    task_id: Optional[str] = None
    payload: dict[str, Any] = dataclasses.field(default_factory=dict)
    seq: Optional[int] = None
    created_at: Optional[str] = None
    body_truncated: bool = False

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ContextEventError(
                f"unknown context kind {self.kind!r}, "
                f"expected one of {'|'.join(KINDS)}")
        self.title = normalize_title(self.title)
        self.body, truncated = normalize_body(self.body)
        self.body_truncated = self.body_truncated or truncated
        if self.payload is None:
            self.payload = {}
        if not isinstance(self.payload, dict):
            raise ContextEventError(
                f"payload must be a mapping, got {type(self.payload).__name__}")
        if self.workflow_id is None:
            self.workflow_id = ""

    # ------------------------------------------------------------- constructors
    @classmethod
    def build(cls, kind: str, title: str, body: str = "", *,
              workflow_id: str = "", task_id: Optional[str] = None,
              payload: Optional[dict[str, Any]] = None,
              seq: Optional[int] = None, created_at: Optional[str] = None,
              on_overflow: str = "truncate") -> "ContextEvent":
        """Validating constructor. ``on_overflow="raise"`` rejects a body that
        is longer than :data:`BODY_MAX_CHARS` instead of clipping it."""
        text, truncated = normalize_body(body, on_overflow=on_overflow)
        return cls(kind=kind, title=title, body=text, workflow_id=workflow_id,
                   task_id=task_id, payload=dict(payload or {}), seq=seq,
                   created_at=created_at, body_truncated=truncated)

    # ------------------------------------------------------------------ secrets
    def scrub(self) -> "ContextEvent":
        """Return a copy with every secret-looking substring redacted.

        Applied to title, body and the payload extras (the payload can carry a
        failing command's stderr, which is exactly where a token shows up).
        """
        return ContextEvent(
            kind=self.kind,
            title=scrub_text(self.title),
            body=scrub_text(self.body),
            workflow_id=self.workflow_id,
            task_id=self.task_id,
            payload=_scrub_value(copy.deepcopy(self.payload)),
            seq=self.seq,
            created_at=self.created_at,
            body_truncated=self.body_truncated,
        )

    def contains_secret(self) -> bool:
        return scrub_text(self.title + "\n" + self.body) != (self.title +
                                                             "\n" + self.body)

    # ------------------------------------------------------------------ extras
    @property
    def payload_json(self) -> Optional[str]:
        """The extras as stored in the DB (None when there are none)."""
        if not self.payload:
            return None
        return json.dumps(self.payload, sort_keys=True, default=str)

    @staticmethod
    def loads_payload(payload_json: Optional[str]) -> dict[str, Any]:
        if not payload_json:
            return {}
        try:
            data = json.loads(payload_json)
        except (TypeError, ValueError):
            return {"raw": payload_json}
        return data if isinstance(data, dict) else {"value": data}

    @property
    def approx_tokens(self) -> int:
        """Cheap token estimate (~4 chars/token) for budget accounting."""
        chars = len(self.title) + len(self.body) + len(self.payload_json or "")
        return max(1, chars // 4)

    # -------------------------------------------------------------------- rows
    def to_row(self) -> dict[str, Any]:
        """Column mapping for an INSERT into the event log."""
        return {
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "title": self.title,
            "body": self.body,
            "tokens": self.approx_tokens,
            "payload_json": self.payload_json,
            "created_at": self.created_at,
        }

    @classmethod
    def from_row(cls, row: Any) -> "ContextEvent":
        """Rebuild from a ``sqlite3.Row`` (or any mapping) of the event log."""
        get = row.get if hasattr(row, "get") else dict(row).__getitem__
        payload: Any = get("payload_json")
        if isinstance(payload, dict):
            extras = payload
        else:
            extras = cls.loads_payload(payload)
        return cls(
            kind=get("kind"),
            title=get("title") or "",
            body=get("body") or "",
            workflow_id=get("workflow_id") or "",
            task_id=get("task_id"),
            payload=extras,
            seq=get("seq"),
            created_at=get("created_at"),
        )

    def as_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        if not d.get("payload"):
            d.pop("payload", None)
        return {k: v for k, v in d.items() if v not in (None, False)}


def summarize(events: Iterable["ContextEvent"], limit: int = 20) -> str:
    """One-line-per-event digest for the planner's prompt."""
    lines = [f"- [{e.kind}] {e.title}" for e in list(events)[:limit]]
    return "\n".join(lines)
