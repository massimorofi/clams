"""ContextEvent: kind vocabulary, title/body caps, secret scrubbing, extras."""
from __future__ import annotations

import json

import pytest

from clams.context.events import (BODY_MAX_CHARS, KINDS, TITLE_MAX_CHARS,
                                  ContextEvent, ContextEventError,
                                  normalize_body, normalize_title, scrub_text)


def make(**kw):
    kw.setdefault("kind", "decision")
    kw.setdefault("title", "Chose SQLite over Postgres")
    kw.setdefault("body", "One writer, no network hop.")
    kw.setdefault("workflow_id", "wf-1")
    return ContextEvent(**kw)


# ------------------------------------------------------------------- kinds
def test_every_declared_kind_is_accepted():
    assert KINDS == ("objective", "decision", "change", "failure",
                     "convention", "question", "answer", "checkpoint", "plan")
    for kind in KINDS:
        assert make(kind=kind).kind == kind


def test_unknown_kind_is_rejected():
    with pytest.raises(ContextEventError):
        make(kind="turn")          # the old migration-017 vocabulary
    with pytest.raises(ContextEventError):
        make(kind="")


# ------------------------------------------------------------------- title
def test_title_at_the_cap_is_kept():
    title = "x" * TITLE_MAX_CHARS
    assert make(title=title).title == title


def test_over_length_title_is_rejected():
    with pytest.raises(ContextEventError, match="over the 200-char cap"):
        make(title="x" * (TITLE_MAX_CHARS + 1))


def test_multi_line_title_is_rejected():
    with pytest.raises(ContextEventError, match="single line"):
        make(title="first line\nsecond line")


def test_title_is_stripped_and_required():
    assert make(title="  padded  ").title == "padded"
    with pytest.raises(ContextEventError):
        make(title="   ")


# -------------------------------------------------------------------- body
def test_body_at_the_cap_is_kept():
    body = "y" * BODY_MAX_CHARS
    ev = make(body=body)
    assert len(ev.body) == BODY_MAX_CHARS
    assert ev.body_truncated is False


def test_over_length_body_is_truncated_to_the_cap():
    ev = make(body="z" * (BODY_MAX_CHARS + 500))
    assert len(ev.body) == BODY_MAX_CHARS
    assert ev.body_truncated is True


def test_over_length_body_can_be_rejected_instead():
    with pytest.raises(ContextEventError, match="over the 2000-char cap"):
        ContextEvent.build("change", "changed", "z" * (BODY_MAX_CHARS + 1),
                           on_overflow="raise")


def test_normalize_helpers_agree_with_the_dataclass():
    assert normalize_body("short") == ("short", False)
    text, cut = normalize_body("q" * 3000)
    assert (len(text), cut) == (BODY_MAX_CHARS, True)
    assert normalize_title(" one line ") == "one line"
    with pytest.raises(ContextEventError):
        normalize_body("q" * 3000, on_overflow="raise")


# ------------------------------------------------------------------ scrub
def test_secret_looking_body_is_scrubbed():
    ev = make(body="pushed using token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345")
    clean = ev.scrub()
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" not in clean.body
    assert "***" in clean.body
    # the original is untouched: scrub() returns a copy
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345" in ev.body


@pytest.mark.parametrize("raw, leak", [
    ("clone https://octocat:ghp_SUPERSECRETVALUE@github.com/o/r.git",
     "ghp_SUPERSECRETVALUE"),
    ("login with password=hunter2secretwork", "hunter2secretwork"),
    ("Authorization: Bearer abcdef.ghijkl.mnopqrst", "abcdef.ghijkl.mnopqrst"),
    ("export OPENAI_API_KEY=sk-proj-abcdefghijklmnop", "sk-proj-abcdefghijklmnop"),
    ("aws key AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ("slack xoxb-1234567890-abcdefghij", "xoxb-1234567890-abcdefghij"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEA\n"
     "-----END OPENSSH PRIVATE KEY-----", "b3BlbnNzaC1rZXktdjEA"),
])
def test_scrub_covers_the_log_secret_patterns(raw, leak):
    out = scrub_text(raw)
    assert leak not in out
    assert "***" in out


def test_scrub_leaves_ordinary_prose_alone():
    text = ("Fixed the retry loop so a stalled lease is requeued once, "
            "not twice. See tests/unit/test_planner_reaper.py.")
    assert scrub_text(text) == text


def test_scrub_reaches_the_title_and_the_payload_extras():
    ev = make(title="rotate ghp_ABCDEFGHIJKLMNOPQRSTUVWX now",
              payload={"stderr": "auth failed with password=Sup3rSecretPass",
                       "attempt": 3,
                       "nested": {"token": "ghp_ZZZYYYYXXXXWWWWVVVV"}})
    clean = ev.scrub()
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWX" not in clean.title
    assert "Sup3rSecretPass" not in clean.payload["stderr"]
    assert "ghp_ZZZYYYYXXXXWWWWVVVV" not in clean.payload["nested"]["token"]
    assert clean.payload["attempt"] == 3


def test_scrub_is_idempotent():
    once = scrub_text("token ghp_ABCDEFGHIJKLMNOPQRSTUVWX")
    assert scrub_text(once) == once


# ---------------------------------------------------------------- payload
def test_payload_json_roundtrips_the_extras():
    ev = make(payload={"pr": 42, "files": ["a.py", "b.py"], "ok": True})
    assert json.loads(ev.payload_json) == {"pr": 42,
                                           "files": ["a.py", "b.py"],
                                           "ok": True}
    back = ContextEvent.from_row({
        "kind": ev.kind, "title": ev.title, "body": ev.body,
        "workflow_id": ev.workflow_id, "task_id": ev.task_id,
        "payload_json": ev.payload_json, "seq": 7,
        "created_at": "2026-01-01 00:00:00"})
    assert back.payload == {"pr": 42, "files": ["a.py", "b.py"], "ok": True}
    assert back.seq == 7


def test_empty_payload_has_no_payload_json():
    assert make(payload={}).payload_json is None
    assert make(payload=None).payload == {}


def test_payload_must_be_a_mapping():
    with pytest.raises(ContextEventError):
        make(payload=["not", "a", "mapping"])


def test_non_string_payload_values_survive_serialisation():
    ev = make(payload={"when": 1.5, "ids": [1, 2], "none": None})
    assert json.loads(ev.payload_json)["ids"] == [1, 2]


def test_to_row_carries_the_columns_the_provider_inserts():
    row = make(seq=3).to_row()
    assert set(row) >= {"workflow_id", "task_id", "kind", "title", "body",
                        "tokens", "payload_json", "created_at"}
    assert row["workflow_id"] == "wf-1"
    assert row["tokens"] >= 1
