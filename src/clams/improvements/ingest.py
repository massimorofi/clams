"""Ingest Claudio's learning feeds into ``claudio_learnings``.

The improvements queue is only as good as its data source, and the source of
truth for learnings is the two Claudio agents: the Executor and the Planner
each expose ``GET /api/v1/learning`` through
:meth:`clams.claudio_client.ClaudioClient.learning`. This module pulls both
feeds into Clams' own table (:mod:`clams.db.repo_learnings`) so the
improvements listing — and everything downstream of it — sees every learning
whichever agent recorded it.

One sync pass maps each upstream item onto a row:

* ``source``      -> ``executor`` | ``planner`` (the client's key),
* ``external_id`` -> the Claudio learning ``id``: the dedupe key that makes
  re-syncing idempotent (``UNIQUE(source, external_id)``),
* ``text``        -> the learning ``title``, with ``root_cause`` and
  ``fix_applied`` appended when the agent recorded them,
* ``status``      -> ``pending`` for every *new* row,
* ``created_at``  -> the Claudio ``created_at`` verbatim.

Claudio's learning API is **read-only**: Clams cannot write anything back
there, so the only place a learning's ``done`` state can live is Clams' own
table. That is why sync is insert-if-absent
(:func:`clams.db.repo_learnings.insert_learning_once`,
``ON CONFLICT(source, external_id) DO NOTHING``) and never updates an
existing row: a re-sync must never resurrect a ``done`` row back to
``pending``, and a conflict-update would risk exactly that. Once Clams marks
a learning done, only Clams' action flow moves it again.

Everything is best-effort, mirroring :mod:`clams.improvements.analyzer`: an
unreachable or raising agent is logged, recorded in the result and skipped —
one dead agent must never block the other source, and nothing here
propagates an exception to the caller.

External clients are resolved through the module-level :data:`client_factory`
injection point (same convention as :mod:`clams.improvements.actions`), so
importing this module needs no network and tests can stub the whole feed.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from ..db import repo_learnings

log = logging.getLogger("clams.improvements.ingest")

#: Module-level injection point, same convention as
#: :mod:`clams.improvements.actions`: ``None`` means "build the production
#: clients at call time", tests assign a stub here returning the
#: ``{source: client}`` map.
client_factory: Optional[Callable[[Any], Any]] = None

#: Bound of items fetched per agent per pass (the client's own default).
DEFAULT_LIMIT = 200


def build_clients(settings: Any) -> dict[str, Any]:
    """The ``{source: ClaudioClient}`` map :func:`sync_learnings` consumes.

    :data:`client_factory` wins when set (tests). Otherwise one client per
    agent whose URL is configured; a source without a URL is simply absent
    and :func:`sync_learnings` records it as skipped, never as a crash.
    """
    if client_factory is not None:
        return dict(client_factory(settings) or {})
    from ..claudio_client import ClaudioClient

    clients: dict[str, Any] = {}
    for source, url_attr, token_attr in (
        (repo_learnings.SOURCE_EXECUTOR, "claudio_executor_url",
         "claudio_executor_token"),
        (repo_learnings.SOURCE_PLANNER, "claudio_planner_url",
         "claudio_planner_token"),
    ):
        url = str(getattr(settings, url_attr, "") or "")
        if not url:
            continue
        token = str(getattr(settings, token_attr, "") or "")
        clients[source] = ClaudioClient(url, token)
    return clients


def _text_of(item: dict) -> str:
    """Row text for one upstream learning: title plus recorded cause/fix."""
    parts: list[str] = []
    title = " ".join(str(item.get("title") or "").split())
    if title:
        parts.append(title)
    root_cause = " ".join(str(item.get("root_cause") or "").split())
    if root_cause:
        parts.append(f"Root cause: {root_cause}")
    fix_applied = " ".join(str(item.get("fix_applied") or "").split())
    if fix_applied:
        parts.append(f"Fix applied: {fix_applied}")
    return "\n".join(parts)


def sync_source(conn: Any, source: str, client: Any,
                *, limit: int = DEFAULT_LIMIT) -> dict:
    """Fetch one agent's learnings and insert the unseen ones. Never raises.

    Returns ``{source, fetched, created, duplicates, skipped, error}``;
    ``error`` is ``''`` on a clean pass. Existing rows are never touched, so
    a ``done`` learning stays ``done`` across any number of re-syncs.
    """
    out = {"source": source, "fetched": 0, "created": 0, "duplicates": 0,
           "skipped": 0, "error": ""}
    if source not in repo_learnings.SOURCES:
        out["error"] = f"unknown source {source!r}"
        log.warning("learning sync skipped: %s", out["error"])
        return out

    try:
        try:
            items = client.learning(limit=limit)
        except TypeError:
            items = client.learning()
    except Exception as exc:  # unreachable agent: log, record, move on
        out["error"] = f"learning fetch failed: {exc}"
        log.warning("learning sync skipped %s: %s", source, exc)
        return out
    if not isinstance(items, (list, tuple)):
        out["error"] = "learning fetch returned no list"
        log.warning("learning sync skipped %s: %s", source, out["error"])
        return out

    out["fetched"] = len(items)
    for item in items:
        if not isinstance(item, dict):
            out["skipped"] += 1
            continue
        external_id = str(item.get("id") or "").strip()
        text = _text_of(item)
        if not external_id or not text:
            out["skipped"] += 1
            continue
        created_at = str(item.get("created_at") or "").strip() or None
        try:
            new_id = repo_learnings.insert_learning_once(
                conn, source, text, external_id,
                status=repo_learnings.STATUS_PENDING, created_at=created_at)
        except Exception as exc:  # one malformed row must not sink the feed
            out["skipped"] += 1
            log.warning("learning %s/%s could not be stored: %s",
                        source, external_id, exc)
            continue
        if new_id is None:
            out["duplicates"] += 1
        else:
            out["created"] += 1
    return out


def sync_learnings(conn: Any, clients: dict[str, Any],
                   *, limit: int = DEFAULT_LIMIT) -> dict:
    """Sync both agents' learning feeds into ``claudio_learnings``.

    ``clients`` maps ``executor``/``planner`` to an object exposing
    ``learning()`` (a :class:`clams.claudio_client.ClaudioClient` in
    production, a stub in tests). Per source, unseen learnings are inserted
    as ``pending``; already-known ones are left exactly as they are, so the
    pass is idempotent and a ``done`` row can never be resurrected.

    Best-effort: a missing, unreachable or raising client is logged and
    recorded under ``errors`` for that source; the other source still syncs
    and no exception reaches the caller. Returns the aggregate::

        {fetched, created, duplicates, skipped,
         sources: {source: sync_source result}, errors: {source: message}}
    """
    repo_learnings.ensure_schema(conn)
    result: dict[str, Any] = {"fetched": 0, "created": 0, "duplicates": 0,
                              "skipped": 0, "sources": {}, "errors": {}}
    clients = clients or {}
    for source in repo_learnings.SOURCES:
        client = clients.get(source)
        if client is None:
            result["errors"][source] = "no client configured"
            log.info("learning sync: no client for %s, skipped", source)
            continue
        try:
            source_result = sync_source(conn, source, client, limit=limit)
        except Exception as exc:  # pragma: no cover - defensive
            source_result = {"source": source, "fetched": 0, "created": 0,
                             "duplicates": 0, "skipped": 0,
                             "error": f"unexpected failure: {exc}"}
            log.exception("learning sync crashed for %s", source)
        result["sources"][source] = source_result
        for key in ("fetched", "created", "duplicates", "skipped"):
            result[key] += source_result[key]
        if source_result["error"]:
            result["errors"][source] = source_result["error"]
    log.info("learning sync: %d fetched, %d created, %d duplicate, "
             "%d skipped, errors: %s", result["fetched"], result["created"],
             result["duplicates"], result["skipped"],
             ", ".join(sorted(result["errors"])) or "none")
    return result
