"""The Improvements screen: every record listed, filtered, status shown.

Renders ``GET /improvements/ui`` over a seeded mix of improvement records —
three proposals (two targeting ``clams`` — one ``enhancement``, one
``bugfix`` — and one ``claudio`` ``enhancement``) and three learnings (one
``pending``, one ``blocked`` carrying a ``block_reason``, one ``done``) —
and asserts:

* every record renders with its status, and the blocked learning shows
  its ``block_reason`` (the task-2 record field);
* selecting the **target** filter narrows the rendered list to exactly the
  records with that target, and selecting the **type** filter narrows it
  to exactly the records of that type (each filter alone, and both
  combined);
* the filter bar offers every value present in the listing and keeps the
  current selection visible.
"""
from __future__ import annotations

from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate, repo_improvements, repo_learnings

TOKEN = "test-token"
UI = "/improvements/ui"
BLOCK_REASON = "waiting for the GitHub token rotation"


class ScreenParser(HTMLParser):
    """Collects the rendered improvement rows and the filter selects."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self.selects: dict[str, dict] = {}
        self._item: dict | None = None
        self._select: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "li" and "improvement" in classes:
            self._item = {"attrs": a, "text": "", "buttons": [],
                          "project_selects": 0, "block_reason": None}
            self.items.append(self._item)
        elif tag == "select":
            self._select = {"name": a.get("name"), "options": [],
                            "selected": None}
            if a.get("name") in ("target", "type"):
                self.selects[a["name"]] = self._select
            if self._item is not None and a.get("name") == "project":
                self._item["project_selects"] += 1
        elif tag == "option" and self._select is not None:
            self._select["options"].append(a.get("value"))
            if "selected" in a:
                self._select["selected"] = a.get("value")
        elif self._item is not None:
            if tag == "button" and a.get("name") == "action":
                self._item["buttons"].append(a.get("value"))
            elif tag == "span" and "block-reason" in classes:
                self._item["block_reason"] = a.get("data-block-reason")

    def handle_endtag(self, tag):
        if tag == "li":
            self._item = None
        elif tag == "select":
            self._select = None

    def handle_data(self, data):
        if self._item is not None:
            self._item["text"] += data


def parse(html_text: str) -> ScreenParser:
    parser = ScreenParser()
    parser.feed(html_text)
    return parser


def key(item: dict) -> tuple[str, str]:
    """(record kind, id) — proposal ids and learning ids collide by design."""
    return (item["attrs"].get("data-record"), item["attrs"].get("data-id"))


def item_by_id(items: list[dict], record: str, record_id: int) -> dict:
    for item in items:
        if key(item) == (record, str(record_id)):
            return item
    raise AssertionError(f"{record} {record_id} not rendered")


@pytest.fixture()
def env(tmp_path):
    """Migrated DB with the seeded record mix and an authenticated client."""
    path = str(tmp_path / "improvements-screen.db")
    conn = connect(path)
    migrate(conn)
    repo_improvements.ensure_schema(conn)
    repo_learnings.ensure_schema(conn)

    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(settings)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield client, conn
    conn.close()


def seed(conn) -> dict[str, int]:
    """Three proposals + three learnings: the full mixed listing."""
    ids = {}
    ids["enh_clams"] = repo_improvements.insert_proposal(
        conn, "Add retry to the flaky gate check", "enhancement", "clams",
        source="wf-alpha", created_at="2026-05-01T00:00:00.000Z")
    ids["bug_clams"] = repo_improvements.insert_proposal(
        conn, "Fix the parser crash on empty diffs", "bugfix", "clams",
        source="wf-beta", created_at="2026-05-02T00:00:00.000Z")
    ids["enh_claudio"] = repo_improvements.insert_proposal(
        conn, "Speed up the planner review pass", "enhancement", "claudio",
        source="wf-gamma", created_at="2026-05-03T00:00:00.000Z")
    ids["learn_pending"] = repo_learnings.insert_learning(
        conn, "executor", "Rerun the failing command before closing",
        status="pending", created_at="2026-05-04T00:00:00.000Z")
    blocked = repo_learnings.insert_learning(
        conn, "planner", "Token rotation blocks the issue filing",
        status="pending", created_at="2026-05-05T00:00:00.000Z")
    assert repo_learnings.block_learning(conn, blocked, BLOCK_REASON)
    ids["learn_blocked"] = blocked
    ids["learn_done"] = repo_learnings.insert_learning(
        conn, "executor", "Always escape rendered operator text",
        status="done", created_at="2026-05-06T00:00:00.000Z")
    return ids


def get_items(client, **params) -> list[dict]:
    r = client.get(UI, params=params)
    assert r.status_code == 200, r.text
    return parse(r.text).items


# ------------------------------------------------------- the full listing

def test_screen_lists_every_record_with_its_status(env):
    """All six improvement records render, each carrying its status."""
    client, conn = env
    ids = seed(conn)

    items = get_items(client)
    assert len(items) == 6
    assert {key(item) for item in items} == {
        ("proposal", str(ids["enh_clams"])),
        ("proposal", str(ids["bug_clams"])),
        ("proposal", str(ids["enh_claudio"])),
        ("learning", str(ids["learn_pending"])),
        ("learning", str(ids["learn_blocked"])),
        ("learning", str(ids["learn_done"])),
    }

    by_key = {key(item): item for item in items}
    assert by_key[("learning", str(ids["learn_pending"]))][
        "attrs"]["data-status"] == "pending"
    assert by_key[("learning", str(ids["learn_blocked"]))][
        "attrs"]["data-status"] == "blocked"
    assert by_key[("learning", str(ids["learn_done"]))][
        "attrs"]["data-status"] == "done"
    for name in ("enh_clams", "bug_clams", "enh_claudio"):
        proposal = by_key[("proposal", str(ids[name]))]
        assert proposal["attrs"]["data-status"] == "pending"
        assert "pending" in proposal["text"]

    # every row exposes the attributes the filters work on
    for item in items:
        assert item["attrs"]["data-target"] in ("clams", "claudio")
        assert item["attrs"]["data-type"] in ("enhancement", "bugfix",
                                              "learning")

    # the done learning renders in its done state
    done_item = by_key[("learning", str(ids["learn_done"]))]
    assert "done" in done_item["attrs"]["class"].split()
    assert "Done" in done_item["text"]


def test_blocked_improvement_shows_its_block_reason(env):
    """The blocked learning renders its block_reason; others show none."""
    client, conn = env
    ids = seed(conn)

    items = get_items(client)
    blocked = item_by_id(items, "learning", ids["learn_blocked"])
    assert blocked["attrs"]["data-status"] == "blocked"
    assert blocked["block_reason"] == BLOCK_REASON
    assert BLOCK_REASON in blocked["text"]

    for item in items:
        if item is not blocked:
            assert item["block_reason"] is None


# ---------------------------------------------------------- the filters

def test_target_filter_narrows_the_list_to_matching_records(env):
    """Selecting a target keeps exactly the records targeting it."""
    client, conn = env
    ids = seed(conn)
    assert len(get_items(client)) == 6

    clams = get_items(client, target="clams")
    assert len(clams) < 6
    assert {key(item) for item in clams} == {
        ("proposal", str(ids["enh_clams"])),
        ("proposal", str(ids["bug_clams"]))}
    assert all(item["attrs"]["data-target"] == "clams" for item in clams)

    claudio = get_items(client, target="claudio")
    assert len(claudio) < 6
    assert {key(item) for item in claudio} == {
        ("proposal", str(ids["enh_claudio"])),
        ("learning", str(ids["learn_pending"])),
        ("learning", str(ids["learn_blocked"])),
        ("learning", str(ids["learn_done"]))}
    assert all(item["attrs"]["data-target"] == "claudio"
               for item in claudio)


def test_type_filter_narrows_the_list_to_matching_records(env):
    """Selecting a type keeps exactly the records of that type."""
    client, conn = env
    ids = seed(conn)
    assert len(get_items(client)) == 6

    enhancements = get_items(client, type="enhancement")
    assert len(enhancements) < 6
    assert {key(item) for item in enhancements} == {
        ("proposal", str(ids["enh_clams"])),
        ("proposal", str(ids["enh_claudio"]))}
    assert all(item["attrs"]["data-type"] == "enhancement"
               for item in enhancements)

    bugfixes = get_items(client, type="bugfix")
    assert {key(item) for item in bugfixes} == {
        ("proposal", str(ids["bug_clams"]))}

    learnings = get_items(client, type="learning")
    assert len(learnings) < 6
    assert {key(item) for item in learnings} == {
        ("learning", str(ids["learn_pending"])),
        ("learning", str(ids["learn_blocked"])),
        ("learning", str(ids["learn_done"]))}
    assert all(item["attrs"]["data-type"] == "learning"
               for item in learnings)


def test_target_and_type_filters_combine(env):
    """Both filters at once keep only the records matching both."""
    client, conn = env
    ids = seed(conn)

    both = get_items(client, target="clams", type="bugfix")
    assert [key(item) for item in both] == [
        ("proposal", str(ids["bug_clams"]))]

    none = get_items(client, target="claudio", type="bugfix")
    assert none == []


def test_filter_bar_offers_present_values_and_keeps_selection(env):
    """The selects list every present value plus all, and keep the choice."""
    client, conn = env
    seed(conn)

    selects = parse(client.get(UI).text).selects
    assert selects["target"]["options"] == ["", "clams", "claudio"]
    assert selects["target"]["selected"] == ""
    assert selects["type"]["options"] == ["", "bugfix", "enhancement",
                                          "learning"]
    assert selects["type"]["selected"] == ""

    selects = parse(client.get(UI, params={"target": "clams",
                                           "type": "learning"}).text).selects
    assert selects["target"]["selected"] == "clams"
    assert selects["type"]["selected"] == "learning"


def test_filter_matching_nothing_renders_empty_list(env):
    """A filter combination with no matches narrows the list to empty."""
    client, conn = env
    seed(conn)

    r = client.get(UI, params={"target": "nonexistent"})
    assert r.status_code == 200
    assert parse(r.text).items == []
    assert "No improvements match these filters." in r.text


# ------------------------------------------------- untouched behaviour

def test_pending_learnings_keep_their_actions_under_a_filter(env):
    """Filtering to learnings keeps the action controls rendering."""
    client, conn = env
    ids = seed(conn)

    learnings = get_items(client, type="learning")
    pending = item_by_id(learnings, "learning", ids["learn_pending"])
    assert sorted(pending["buttons"]) == ["create_issue", "create_skill"]
    assert pending["project_selects"] == 1
