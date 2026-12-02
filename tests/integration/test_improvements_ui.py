"""The improvements UI: every learning rendered, actionable, and done after.

Drives ``GET /improvements/ui`` with ten seeded Claudio learnings (six
executor + four planner — every item the improvements API aggregates) and
asserts each one renders with both action controls (``create_skill`` and
``create_issue``) and a Claudio/Clams project selector. Then it triggers
the task-2 action endpoint for one learning and asserts the re-rendered
view shows that item in its done state; the no-JS form route
(``POST /improvements/ui/action``) must produce the same visible result.
"""
from __future__ import annotations

from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from clams.api import create_app
from clams.config import Settings
from clams.db import connect, migrate, repo_learnings
from clams.improvements import actions

TOKEN = "test-token"
UI = "/improvements/ui"


class FakeGitHub:
    """Stands in for the GitHub client: records calls, never hits the network."""

    def __init__(self):
        self.issues: list[dict] = []
        self.files: list[dict] = []

    def create_issue(self, repo, title, body, labels):
        self.issues.append({"repo": repo, "title": title, "body": body,
                            "labels": list(labels)})
        return {"number": 42, "html_url": f"https://github.com/{repo}/issues/42"}

    def create_file(self, repo, path, content, message, branch=None):
        self.files.append({"repo": repo, "path": path, "content": content,
                           "message": message})
        return {"content": {"sha": "blob-sha"},
                "commit": {"sha": "commit-sha", "html_url": "https://gh/c"}}


class ImprovementsUiParser(HTMLParser):
    """Collects one record per rendered improvement item."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self._item: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "li" and "improvement" in classes:
            self._item = {"attrs": a, "buttons": [], "selects": [],
                          "options": [], "done": False, "text": ""}
            return
        if self._item is None:
            return
        if tag == "button" and a.get("name") == "action":
            self._item["buttons"].append(a.get("value"))
        elif tag == "select" and a.get("name") == "project":
            self._item["selects"].append(a.get("name"))
        elif tag == "option":
            self._item["options"].append(a.get("value"))
        elif tag == "span" and "done-state" in classes:
            self._item["done"] = True

    def handle_endtag(self, tag):
        if tag == "li" and self._item is not None:
            self.items.append(self._item)
            self._item = None

    def handle_data(self, data):
        if self._item is not None:
            self._item["text"] += data


def parse_ui(html_text: str) -> list[dict]:
    parser = ImprovementsUiParser()
    parser.feed(html_text)
    return parser.items


def item_by_id(items: list[dict], learning_id: int) -> dict:
    for item in items:
        if item["attrs"].get("data-id") == str(learning_id):
            return item
    raise AssertionError(f"improvement {learning_id} not rendered")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Migrated DB, a stubbed GitHub client and an authenticated client."""
    path = str(tmp_path / "improvements-ui.db")
    conn = connect(path)
    migrate(conn)
    repo_learnings.ensure_schema(conn)

    fake = FakeGitHub()
    monkeypatch.setattr(actions, "client_factory", lambda settings: fake)

    settings = Settings(_env_file=None, db_path=path, api_token=TOKEN)
    app = create_app(settings)
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield client, conn, fake
    conn.close()


def seed_ten(conn) -> list[int]:
    """Six executor + four planner learnings: the full aggregated listing."""
    ids = []
    for index in range(1, 11):
        source = "executor" if index <= 6 else "planner"
        ids.append(repo_learnings.insert_learning(
            conn, source, f"Learning number {index}: always verify the fix",
            status="pending",
            created_at=f"2026-03-{index:02d}T00:00:00.000Z"))
    return ids


# ------------------------------------------------- the ten-item rendering

def test_improvements_ui_renders_every_learning_with_both_actions_and_selector(env):
    """All 10 learnings render, each with create-skill + create-issue and a
    Claudio/Clams project selector."""
    client, conn, _ = env
    ids = seed_ten(conn)

    r = client.get(UI)
    assert r.status_code == 200, r.text
    assert "text/html" in r.headers["content-type"]

    items = parse_ui(r.text)
    assert len(items) == 10
    assert {item["attrs"]["data-id"] for item in items} == {str(i) for i in ids}

    for item in items:
        assert item["attrs"]["data-status"] == "pending"
        assert "done" not in item["attrs"]["class"].split()
        assert sorted(item["buttons"]) == ["create_issue", "create_skill"]
        assert item["selects"] == ["project"]
        assert item["options"] == ["Claudio", "Clams"]
        assert "Create skill" in item["text"]
        assert "Create issue" in item["text"]

    # both agent sources are present, with their text
    texts = " ".join(item["text"] for item in items)
    for index in range(1, 11):
        assert f"Learning number {index}" in texts
    assert any("executor" in item["text"] for item in items)
    assert any("planner" in item["text"] for item in items)


# ------------------------------------------- done state after an action

def test_improvements_ui_item_renders_done_after_action(env):
    """Triggering the action endpoint flips the item to its done state."""
    client, conn, fake = env
    ids = seed_ten(conn)
    target = ids[0]

    r = client.post("/api/improvements/actions",
                    json={"id": target, "action": "create_issue",
                          "project": "Claudio"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"

    items = parse_ui(client.get(UI).text)
    assert len(items) == 10

    done_item = item_by_id(items, target)
    assert done_item["attrs"]["data-status"] == "done"
    assert "done" in done_item["attrs"]["class"].split()
    assert done_item["done"] is True
    assert "Done" in done_item["text"]
    assert done_item["buttons"] == []
    assert done_item["selects"] == []

    still_pending = [item for item in items
                     if item["attrs"]["data-id"] != str(target)]
    assert len(still_pending) == 9
    assert all(item["attrs"]["data-status"] == "pending"
               and sorted(item["buttons"]) == ["create_issue", "create_skill"]
               for item in still_pending)


def test_improvements_ui_form_action_marks_item_done(env):
    """No-JS path: the form POST runs the same action and the view re-renders
    the item as done."""
    client, conn, fake = env
    ids = seed_ten(conn)
    target = ids[3]

    r = client.post("/improvements/ui/action",
                    data={"id": str(target), "action": "create_skill",
                          "project": "Clams"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert len(fake.files) == 1
    assert fake.files[0]["repo"] == "massimorofi/clams"

    followed = client.get(r.headers["location"])
    assert followed.status_code == 200
    done_item = item_by_id(parse_ui(followed.text), target)
    assert done_item["attrs"]["data-status"] == "done"
    assert done_item["done"] is True
    assert done_item["buttons"] == []


def test_improvements_ui_shows_already_done_learning_as_done(env):
    """A learning that was already actioned renders in the done state,
    without live controls."""
    client, conn, _ = env
    pending_ids = seed_ten(conn)
    done_id = repo_learnings.insert_learning(
        conn, "planner", "Already actioned long ago", status="done",
        created_at="2026-04-01T00:00:00.000Z")

    items = parse_ui(client.get(UI).text)
    assert len(items) == 11

    done_item = item_by_id(items, done_id)
    assert done_item["attrs"]["data-status"] == "done"
    assert done_item["done"] is True
    assert done_item["buttons"] == []
    for item in items:
        if item["attrs"]["data-id"] != str(done_id):
            assert sorted(item["buttons"]) == ["create_issue", "create_skill"]
    assert pending_ids


# ------------------------------------------------------------------ auth

def test_improvements_ui_requires_auth(tmp_path):
    path = str(tmp_path / "improvements-ui-auth.db")
    conn = connect(path)
    migrate(conn)
    repo_learnings.ensure_schema(conn)
    conn.close()
    app = create_app(Settings(_env_file=None, db_path=path, api_token=TOKEN))
    with TestClient(app) as anon:
        assert anon.get(UI).status_code == 401
        assert anon.post("/improvements/ui/action",
                         data={"id": "1", "action": "create_issue",
                               "project": "Claudio"}).status_code == 401
        # the browser path: the operator token as a query parameter
        assert anon.get(f"{UI}?token={TOKEN}").status_code == 200
