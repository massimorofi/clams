"""``claudio_learnings``: the Claudio learnings raised by the two agents.

The improvements listing is a *data source* over these learnings: every
learning the Claudio Executor or the Claudio Planner recorded must show up
there, whichever agent produced it. It used to aggregate neither source and
returned an empty list even when learnings existed (the reported case: 6
executor + 4 planner learnings, listing empty). :func:`aggregate_improvements`
is the fixed source: it merges both agent sources into one newest-first list
where every item exposes ``id``, ``source`` (``executor`` | ``planner``),
``text`` and ``status`` (``pending`` | ``done``).

The table is created by :func:`ensure_schema` (the same in-code DDL pattern
:mod:`clams.db.repo_improvements` uses as its fallback), so a database that
predates the learnings feature grows the table on first API boot.

Each recorded learning may also retain **how it was earned**: the original
failing ``invocation`` (the command that failed and produced the learning)
and the ``settings`` learned with it. Those two fields exist so the action
flow can *verify before closing*: :func:`mark_done_verified` reruns the
saved invocation and only marks the learning ``done`` when that rerun
succeeds. A failed rerun leaves the learning exactly as it was — still
``pending`` — and records the verification outcome in ``verification`` so
the operator can see why the action did not close.

A validated learning may additionally carry **applicability context** in the
``applicability`` column: where the lesson applies (affected ``paths`` and
``symbols``), which ``tool``/``command`` it was earned under, and the
``failure_kind`` it guards against. :func:`applicability_matches` decides
whether one learning's context fits a candidate task's context, and
:func:`select_applicable_learnings` runs that match over the store so
retrieval can offer only the learnings that actually apply to a task
(a learning without applicability context matches no task).

Write helpers deliberately do **not** commit: connections are opened with
``isolation_level=None`` (autocommit), and callers may run inside a larger
transaction where a stray COMMIT would break atomicity.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Optional

TABLE = "claudio_learnings"

#: The two Claudio agents that record learnings.
SOURCE_EXECUTOR = "executor"
SOURCE_PLANNER = "planner"
SOURCES = (SOURCE_EXECUTOR, SOURCE_PLANNER)

#: A learning awaits action while ``pending``; ``done`` once it has been applied.
STATUS_PENDING = "pending"
STATUS_DONE = "done"
STATUSES = (STATUS_PENDING, STATUS_DONE)

#: The dedupe half is kept verbatim in sync with
#: ``migrations/026_learnings_external_id.sql``: ``UNIQUE(source, external_id)``
#: is the dedupe guard for externally-sourced learnings, and SQLite UNIQUE
#: treats NULLs as distinct, so rows with a NULL ``external_id`` (every row
#: predating the column, and any internal learning) are never deduped against
#: each other. The verification columns (``invocation``, ``settings``,
#: ``verification``) and the applicability column (``applicability``) are
#: added on top of migration 026 by :func:`_ensure_columns`, so a table
#: rebuilt by the migration self-heals on the next helper call.
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL CHECK (source IN ('{SOURCE_EXECUTOR}', '{SOURCE_PLANNER}')),
    external_id TEXT,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '{STATUS_PENDING}'
             CHECK (status IN ('{STATUS_PENDING}', '{STATUS_DONE}')),
    created_at TEXT NOT NULL,
    invocation TEXT,
    settings TEXT,
    verification TEXT,
    applicability TEXT,
    UNIQUE(source, external_id)
)
"""

#: Columns added after migration 026; appended to any pre-existing table by
#: :func:`_ensure_columns` (SQLite ``ALTER TABLE ADD COLUMN`` is metadata-only,
#: so existing rows keep their data and get NULLs here).
_LATER_COLUMNS = (
    ("invocation", "TEXT"),     # the original failing invocation, rerun to verify
    ("settings", "TEXT"),       # learned settings (JSON) applied on the rerun
    ("verification", "TEXT"),   # last verification outcome (JSON)
    ("applicability", "TEXT"),  # where the lesson applies (JSON context)
)

_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS {TABLE}_status ON {TABLE}(status, id DESC)",
    f"CREATE INDEX IF NOT EXISTS {TABLE}_source ON {TABLE}(source, id DESC)",
)

#: Outcomes recorded in ``verification`` by :func:`rerun_invocation`.
VERIFICATION_PASSED = "passed"
VERIFICATION_FAILED = "failed"
VERIFICATION_NO_INVOCATION = "no_invocation"

#: Module-level injection point for rerunning a saved invocation (same
#: convention as ``improvements.actions.client_factory``): ``None`` means
#: "run it in a subprocess at call time", tests assign a stub here.
invocation_runner: Optional[Callable[[str, Any], Any]] = None

#: Seconds the default subprocess runner waits before calling the rerun failed.
INVOCATION_TIMEOUT_S = 120


def now_s() -> str:
    """UTC timestamp, millisecond precision, comparable as text."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the learnings table/indexes if they are missing.

    Statement-by-statement (never ``executescript``) so it is safe to call
    inside an open transaction.
    """
    conn.execute(SCHEMA)
    for ddl in _INDEXES:
        conn.execute(ddl)
    _ensure_columns(conn)


def _table_columns(conn: sqlite3.Connection) -> list[str]:
    """Column names of the learnings table; empty when the table is absent."""
    return [row[1] for row in
            conn.execute(f"PRAGMA table_info({TABLE})").fetchall()]


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Append the post-026 verification columns to a pre-existing table.

    Idempotent and cheap (one PRAGMA when nothing is missing), and a no-op
    when the table does not exist yet — creating it is ``ensure_schema``'s
    job. Every read/write helper calls this first so a table that was built
    by migration 026 (or by an older release) self-heals before use.
    """
    existing = set(_table_columns(conn))
    if not existing:
        return
    for name, sql_type in _LATER_COLUMNS:
        if name not in existing:
            conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {sql_type}")


def _norm_invocation(invocation: Optional[str]) -> Optional[str]:
    invocation = str(invocation).strip() if invocation is not None else ""
    return invocation or None


def _norm_settings(settings: Any) -> Optional[str]:
    """Store learned settings as JSON text; ``None``/empty stays NULL."""
    if settings is None:
        return None
    if isinstance(settings, str):
        settings = settings.strip()
        return settings or None
    if isinstance(settings, (dict, list, tuple)):
        if not settings:
            return None
        return json.dumps(list(settings) if isinstance(settings, tuple)
                          else settings)
    return json.dumps(settings)


def _load_json(value: Any) -> Any:
    """Parse a stored JSON column back to Python; raw text when not JSON."""
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


# ------------------------------------------------------- applicability context

#: List-valued dimensions of an applicability context: where the lesson applies.
_APPLICABILITY_LIST_KEYS = ("paths", "symbols")

#: Scalar dimensions: which tool/command earned the lesson, and what kind of
#: failure it guards against.
_APPLICABILITY_TEXT_KEYS = ("tool", "command", "failure_kind")

#: Every dimension a stored applicability context may carry.
APPLICABILITY_KEYS = _APPLICABILITY_LIST_KEYS + _APPLICABILITY_TEXT_KEYS


def _norm_path(value: Any) -> str:
    """Canonical form of one path/glob entry for comparison."""
    return str(value or "").strip().replace("\\", "/").rstrip("/")


def _norm_applicability(applicability: Any) -> Optional[str]:
    """Normalise an applicability context to JSON text for storage.

    Accepts a dict (or a JSON object string) carrying any of
    :data:`APPLICABILITY_KEYS`: ``paths``/``symbols`` are lists of strings,
    ``tool``/``command``/``failure_kind`` single strings. Empty entries and
    unknown keys are dropped; ``None``/empty stays NULL.
    """
    if applicability is None:
        return None
    if isinstance(applicability, str):
        applicability = _load_json(applicability)
    if not isinstance(applicability, dict):
        return None
    clean: dict[str, Any] = {}
    for key in _APPLICABILITY_LIST_KEYS:
        values = applicability.get(key)
        if values is None or isinstance(values, str):
            values = [values] if values else []
        items = []
        for item in values:
            text = str(item or "").strip()
            if text and text not in items:
                items.append(text)
        if items:
            clean[key] = items
    for key in _APPLICABILITY_TEXT_KEYS:
        text = str(applicability.get(key) or "").strip()
        if text:
            clean[key] = text
    return json.dumps(clean) if clean else None


def applicability_of(learning: Any) -> dict:
    """The applicability context of a learning row (``{}`` when it has none).

    Accepts a row dict (``applicability`` column, JSON text or already
    parsed) or a bare applicability dict/string.
    """
    if isinstance(learning, dict) and "applicability" in learning:
        value = learning.get("applicability")
    else:
        value = learning
    parsed = _load_json(value)
    if isinstance(parsed, dict):
        return {k: v for k, v in parsed.items() if k in APPLICABILITY_KEYS}
    return {}


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    return [str(v).strip() for v in value if str(v or "").strip()]


def _path_matches(learning_path: str, task_path: str) -> bool:
    """One learning path/glob applies to one task path/glob.

    Equal, glob-matching in either direction, or a directory prefix on a
    path-segment boundary (``src/db`` applies to ``src/db/repo.py``).
    """
    import fnmatch

    a, b = _norm_path(learning_path), _norm_path(task_path)
    if not a or not b:
        return False
    if a == b or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a):
        return True
    return a.startswith(b + "/") or b.startswith(a + "/")


def _command_matches(learning_command: str, task_command: str) -> bool:
    """The learning's command applies to the task's command.

    Equal after whitespace normalisation, or the learning's command tokens
    all appear in the task's command (``pytest tests/unit`` fits
    ``python -m pytest tests/unit -q``).
    """
    a = str(learning_command or "").split()
    b = str(task_command or "").split()
    if not a or not b:
        return False
    return a == b or set(a) <= set(b) or set(b) <= set(a)


def applicability_matches(applicability: Any, task_context: Any) -> bool:
    """True when a learning's applicability context fits a candidate task.

    ``task_context`` is a dict with any of :data:`APPLICABILITY_KEYS` (see
    :func:`clams.planner.patch_classifier.task_applicability_context`).
    Each dimension the *learning* declares must be satisfied: when the task
    also declares that dimension they must intersect (paths glob/prefix,
    symbols overlap, tool/failure_kind equal case-insensitively, command
    token overlap); when the task leaves it out the dimension is
    unconstrained and passes. A learning with **no** applicability context
    matches no task — there is nothing to match it on.
    """
    context = applicability_of(applicability)
    if not context:
        return False
    task = task_context if isinstance(task_context, dict) else {}

    task_paths = _as_list(task.get("paths"))
    if task_paths:
        learn_paths = _as_list(context.get("paths"))
        if learn_paths and not any(
                _path_matches(lp, tp)
                for lp in learn_paths for tp in task_paths):
            return False
    task_symbols = _as_list(task.get("symbols"))
    if task_symbols:
        learn_symbols = _as_list(context.get("symbols"))
        if learn_symbols and not set(learn_symbols) & set(task_symbols):
            return False
    task_tool = str(task.get("tool") or "").strip().lower()
    learn_tool = str(context.get("tool") or "").strip().lower()
    if task_tool and learn_tool and task_tool != learn_tool:
        return False
    task_command = str(task.get("command") or "").strip()
    learn_command = str(context.get("command") or "").strip()
    if task_command and learn_command and not _command_matches(
            learn_command, task_command):
        return False
    task_kind = str(task.get("failure_kind") or "").strip().lower()
    learn_kind = str(context.get("failure_kind") or "").strip().lower()
    if task_kind and learn_kind and task_kind != learn_kind:
        return False
    return True


def _validate(source: str, status: str, text: str) -> tuple[str, str, str]:
    source = str(source or "").strip().lower()
    if source not in SOURCES:
        raise ValueError(f"unknown learning source {source!r}: "
                         f"expected one of {list(SOURCES)}")
    status = str(status or "").strip().lower()
    if status not in STATUSES:
        raise ValueError(f"unknown learning status {status!r}: "
                         f"expected one of {list(STATUSES)}")
    text = str(text or "").strip()
    if not text:
        raise ValueError("learning text must not be empty")
    return source, status, text


def _norm_external_id(external_id: Optional[str]) -> Optional[str]:
    external_id = str(external_id).strip() if external_id is not None else ""
    return external_id or None


def insert_learning(conn: sqlite3.Connection, source: str, text: str,
                    status: str = STATUS_PENDING,
                    created_at: Optional[str] = None,
                    external_id: Optional[str] = None,
                    invocation: Optional[str] = None,
                    settings: Any = None,
                    applicability: Any = None) -> int:
    """Record one learning from one of the two Claudio agents; returns its id.

    ``external_id`` is the caller's external dedupe key: a repeat of the same
    ``(source, external_id)`` pair raises ``sqlite3.IntegrityError`` (the
    ``UNIQUE(source, external_id)`` constraint). A NULL/empty ``external_id``
    never conflicts, so internal learnings stay undeduped.

    ``invocation`` and ``settings`` retain how the learning was earned — the
    original failing invocation and the settings learned with it — so the
    action flow can rerun them before closing the learning out.

    ``applicability`` attaches the context the lesson applies to (affected
    ``paths``/``symbols``, ``tool``/``command``, ``failure_kind``) so
    retrieval can match the learning to candidate tasks.
    """
    source, status, text = _validate(source, status, text)
    _ensure_columns(conn)
    cur = conn.execute(
        f"INSERT INTO {TABLE}(source, external_id, text, status, created_at,"
        " invocation, settings, applicability) VALUES(?,?,?,?,?,?,?,?)",
        (source, _norm_external_id(external_id), text, status,
         created_at or now_s(), _norm_invocation(invocation),
         _norm_settings(settings), _norm_applicability(applicability)))
    return int(cur.lastrowid)


def insert_learning_once(conn: sqlite3.Connection, source: str, text: str,
                         external_id: str, status: str = STATUS_PENDING,
                         created_at: Optional[str] = None,
                         invocation: Optional[str] = None,
                         settings: Any = None,
                         applicability: Any = None) -> Optional[int]:
    """Deduplicated insert: ``ON CONFLICT(source, external_id) DO NOTHING``.

    Returns the new row's id, or ``None`` when a learning with the same
    ``(source, external_id)`` already exists (nothing was inserted).
    ``external_id`` is required: NULL external ids never conflict, so a
    dedupe insert without one would silently degrade to a plain insert.
    ``invocation``/``settings``/``applicability`` are retained exactly as by
    :func:`insert_learning` when a row is actually inserted.
    """
    source, status, text = _validate(source, status, text)
    external_id = _norm_external_id(external_id)
    if external_id is None:
        raise ValueError("external_id is required for a deduplicated insert")
    _ensure_columns(conn)
    cur = conn.execute(
        f"INSERT INTO {TABLE}(source, external_id, text, status, created_at,"
        " invocation, settings, applicability) VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(source, external_id) DO NOTHING",
        (source, external_id, text, status, created_at or now_s(),
         _norm_invocation(invocation), _norm_settings(settings),
         _norm_applicability(applicability)))
    return int(cur.lastrowid) if cur.rowcount else None


def record_applicability(conn: sqlite3.Connection, learning_id: int,
                         applicability: Any) -> bool:
    """Attach applicability context to a recorded learning; ``False`` when
    the id is unknown.

    Lets a learning be validated first and completed with its context later
    (the paths/symbols a lesson applies to are often only known once the
    fix has landed). Passing ``None``/empty clears the stored context.
    """
    _ensure_columns(conn)
    cur = conn.execute(
        f"UPDATE {TABLE} SET applicability=? WHERE id=?",
        (_norm_applicability(applicability), int(learning_id)))
    return cur.rowcount > 0


def record_invocation(conn: sqlite3.Connection, learning_id: int,
                      invocation: Optional[str],
                      settings: Any = None) -> bool:
    """Attach the original failing invocation and learned settings to a
    recorded learning; ``False`` when the id is unknown.

    Lets a learning be recorded first and completed with its provenance later
    (the invocation is often only known once the failure has been reproduced).
    Passing ``None``/empty clears the stored invocation; ``settings=None``
    leaves the stored settings untouched.
    """
    _ensure_columns(conn)
    cur = conn.execute(
        f"UPDATE {TABLE} SET invocation=?, settings=COALESCE(?, settings)"
        " WHERE id=?",
        (_norm_invocation(invocation), _norm_settings(settings),
         int(learning_id)))
    return cur.rowcount > 0


def get_learning(conn: sqlite3.Connection, learning_id: int) -> Optional[dict]:
    """One learning by id, or ``None`` when it does not exist."""
    _ensure_columns(conn)
    row = conn.execute(
        f"SELECT id, source, external_id, text, status, created_at,"
        f" invocation, settings, verification, applicability"
        f" FROM {TABLE} WHERE id=?",
        (int(learning_id),)).fetchone()
    return dict(row) if row is not None else None


def set_status(conn: sqlite3.Connection, learning_id: int,
               status: str) -> bool:
    """Move one learning to ``status``; False when the id is unknown.

    Unguarded status write. The *verified* close-out path is
    :func:`mark_done_verified`, which reruns the saved invocation first.
    """
    status = str(status or "").strip().lower()
    if status not in STATUSES:
        raise ValueError(f"unknown learning status {status!r}: "
                         f"expected one of {list(STATUSES)}")
    cur = conn.execute(f"UPDATE {TABLE} SET status=? WHERE id=?",
                       (status, int(learning_id)))
    return cur.rowcount > 0


# ------------------------------------------------- verify-before-done reruns

def _default_invocation_runner(invocation: str, settings: Any) -> int:
    """Run the saved invocation in a subprocess; returns its exit code.

    Scalar entries of the learned ``settings`` are exported into the child
    environment (upper-cased keys), so a rerun reproduces the conditions the
    learning was earned under. Replaced wholesale by
    :data:`invocation_runner` in tests.
    """
    import os
    import subprocess

    env = os.environ.copy()
    if isinstance(settings, dict):
        for key, value in settings.items():
            if isinstance(value, (str, int, float, bool)):
                env[str(key).upper()] = str(value)
    proc = subprocess.run(str(invocation), shell=True, env=env,
                          capture_output=True, text=True,
                          timeout=INVOCATION_TIMEOUT_S)
    return int(proc.returncode)


def _interpret_runner_outcome(outcome: Any) -> tuple[bool, Optional[int]]:
    """``(passed, exit_code)`` from what the runner returned.

    Accepted shapes: ``None`` (ran without error -> passed), ``bool``, an
    object with ``returncode`` (a ``subprocess.CompletedProcess``), or an
    ``int`` exit code. Anything else counts as a failed verification.
    """
    if outcome is None:
        return True, None
    if isinstance(outcome, bool):
        return outcome, (0 if outcome else 1)
    returncode = getattr(outcome, "returncode", None)
    if returncode is not None:
        return int(returncode) == 0, int(returncode)
    if isinstance(outcome, int):
        return outcome == 0, outcome
    return False, None


def _store_verification(conn: sqlite3.Connection, learning_id: int,
                        verification: dict) -> None:
    conn.execute(f"UPDATE {TABLE} SET verification=? WHERE id=?",
                 (json.dumps(verification), int(learning_id)))


def rerun_invocation(conn: sqlite3.Connection, learning_id: int,
                     *, runner: Optional[Callable[[str, Any], Any]] = None
                     ) -> dict:
    """Rerun the invocation saved on one learning and record the outcome.

    Returns the verification dict ``{status, exit_code, detail, invocation,
    verified_at}`` (also stored in the row's ``verification`` column):
    ``passed`` when the rerun succeeded, ``failed`` when it exited non-zero
    or raised, ``no_invocation`` when the learning saved nothing to rerun.
    The status of the learning itself is *not* touched here — that is
    :func:`mark_done_verified`'s decision.
    """
    learning = get_learning(conn, learning_id)
    if learning is None:
        raise ValueError(f"learning {learning_id} not found")
    invocation = learning.get("invocation")
    verification: dict[str, Any] = {
        "status": VERIFICATION_NO_INVOCATION,
        "exit_code": None,
        "detail": "",
        "invocation": invocation,
        "verified_at": now_s(),
    }
    if invocation:
        run = runner if runner is not None else (
            invocation_runner or _default_invocation_runner)
        settings = _load_json(learning.get("settings"))
        try:
            passed, exit_code = _interpret_runner_outcome(
                run(str(invocation), settings))
            verification["status"] = (VERIFICATION_PASSED if passed
                                      else VERIFICATION_FAILED)
            verification["exit_code"] = exit_code
            if not passed:
                verification["detail"] = f"rerun of saved invocation failed " \
                                         f"(exit code {exit_code})"
        except Exception as exc:  # a raising rerun is a failed verification
            verification["status"] = VERIFICATION_FAILED
            verification["exit_code"] = None
            verification["detail"] = (
                f"rerun of saved invocation raised "
                f"{type(exc).__name__}: {exc}")
    _store_verification(conn, learning_id, verification)
    return verification


def mark_done_verified(conn: sqlite3.Connection, learning_id: int,
                       *,
                       runner: Optional[Callable[[str, Any], Any]] = None
                       ) -> dict:
    """Close one learning action out, but only after its rerun proves it.

    The saved original failing invocation is rerun first
    (:func:`rerun_invocation`, which also records the outcome on the row):

    * rerun **passed** (or the learning saved no invocation to rerun) ->
      the learning moves to ``done``;
    * rerun **failed** -> the learning is left exactly as it was (still
      ``pending``) and the failed verification outcome is recorded, so the
      action can be retried once the fix really works.

    Returns ``{learning_id, marked_done, status, verification}``. Raises
    ``ValueError`` for an unknown id. An already-``done`` learning is a no-op:
    nothing is rerun and nothing is rewritten.
    """
    _ensure_columns(conn)
    learning = get_learning(conn, learning_id)
    if learning is None:
        raise ValueError(f"learning {learning_id} not found")
    if learning.get("status") == STATUS_DONE:
        return {"learning_id": int(learning_id), "marked_done": False,
                "status": STATUS_DONE,
                "verification": _load_json(learning.get("verification"))}

    verification = rerun_invocation(conn, learning_id, runner=runner)
    if verification["status"] == VERIFICATION_FAILED:
        # failed rerun: the action stays not-done, outcome recorded on the row
        return {"learning_id": int(learning_id), "marked_done": False,
                "status": learning.get("status") or STATUS_PENDING,
                "verification": verification}

    if not set_status(conn, learning_id, STATUS_DONE):  # pragma: no cover
        raise ValueError(f"learning {learning_id} could not be marked done")
    return {"learning_id": int(learning_id), "marked_done": True,
            "status": STATUS_DONE, "verification": verification}


def list_learnings(conn: sqlite3.Connection, status: Optional[str] = None,
                   source: Optional[str] = None,
                   limit: Optional[int] = None) -> list[dict]:
    """Learnings newest first; ``status``/``source`` ``None`` means no filter."""
    _ensure_columns(conn)
    sql = f"SELECT id, source, external_id, text, status, created_at," \
          f" invocation, settings, verification, applicability" \
          f" FROM {TABLE}"
    clauses: list[str] = []
    params: list[object] = []
    if status:
        clauses.append("status=?")
        params.append(str(status))
    if source:
        clauses.append("source=?")
        params.append(str(source))
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def aggregate_improvements(conn: sqlite3.Connection,
                           status: Optional[str] = None) -> list[dict]:
    """The improvements data source: every learning from *both* agents.

    Merges the executor and the planner learnings into one newest-first list
    of ``{id, source, text, status, created_at}`` items. ``status=None``
    means every status; pass ``pending`` or ``done`` to filter.
    """
    items: list[dict] = []
    for agent_source in SOURCES:
        items.extend(list_learnings(conn, status=status, source=agent_source))
    items.sort(key=lambda d: (str(d.get("created_at") or ""), int(d["id"])),
               reverse=True)
    return items


def select_applicable_learnings(conn: sqlite3.Connection,
                                task_context: dict,
                                *,
                                source: Optional[str] = None,
                                status: str = STATUS_DONE,
                                limit: Optional[int] = None) -> list[dict]:
    """Validated learnings whose applicability context matches ``task_context``.

    Retrieval half of the applicability feature: given the context of a
    candidate task (paths/symbols it touches, tool/command it runs, failure
    kind it addresses — see
    :func:`clams.planner.patch_classifier.task_applicability_context`),
    return the learnings that actually apply to it, newest first.

    ``status`` defaults to ``done`` — only *validated* learnings are offered,
    a pending lesson has not proven itself yet. A learning with no
    applicability context matches nothing and is never returned. ``source``
    restricts to one agent; ``limit`` caps the result size.
    """
    candidates = list_learnings(conn, status=status, source=source)
    matched = [row for row in candidates
               if applicability_matches(row.get("applicability"),
                                        task_context)]
    return matched[:int(limit)] if limit else matched
