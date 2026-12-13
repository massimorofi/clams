"""The ``configure`` wizard: seven sections that build a deployment document.

Sections (in order, with a progress indicator):

1. Deployment   - name and the published host ports
2. Clams        - the CLAMS API/queue endpoints
3. Planner      - the planner agent role
4. Executors    - how many executors and their shared defaults
5. Claudio UI   - the web UI service
6. Advanced     - logging, profiles, retention, workspace paths
7. Review       - Back/Edit, Preview, Apply, Cancel

The wizard never writes anything while it is running: it returns an *action* and
the edited deployment, and only the ``apply`` action makes the CLI persist the
document. Cancelling therefore leaves no partial output.

Prompts use ``questionary``/``rich`` when they are importable and fall back to
``input()`` / ``getpass()`` from the standard library otherwise.
"""
from __future__ import annotations

import getpass
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .errors import AdminError
from .model import Deployment
from .preview import docs_reverification_step, redacted_summary, render_summary_table
from .render_env import TokenBundle

__all__ = ["Question", "SECTIONS", "REVIEW_CHOICES", "run_wizard", "ensure_tokens",
           "sync_executors", "set_path", "coerce_answer", "question_count",
           "review_summary"]

TOTAL_STEPS = 7


@dataclass(frozen=True)
class Question:
    """One wizard prompt."""

    path: str
    prompt: str
    help: str = ""
    example: str = ""
    choices: tuple[str, ...] = ()
    secret: bool = False
    kind: str = "str"  # str | int | bool | list
    optional: bool = False


SECTIONS: tuple[tuple[str, tuple[Question, ...]], ...] = (
    ("Deployment", (
        Question("name", "Deployment name", help="Used for the compose project name.",
                 example="clams"),
        Question("api_port", "CLAMS API host port", kind="int",
                 help="Port published on the docker host for the CLAMS API.",
                 example="1075"),
        Question("planner_port", "Planner agent host port", kind="int",
                 help="Port published on the docker host for the planner agent.",
                 example="1072"),
    )),
    ("Clams", (
        Question("clams.redis_url", "Redis URL",
                 help="Message bus used for tasks and events.",
                 example="redis://redis:6379/0"),
        Question("clams.api_host", "API bind address (inside the container)",
                 example="0.0.0.0"),
        Question("clams.api_port", "API container port", kind="int", example="8200"),
        Question("clams.claudio_planner_url", "Planner agent base URL",
                 example="http://claudio-planner:8100"),
        Question("clams.claudio_executor_url", "Executor agent base URL",
                 example="http://claudio-executor:8100"),
        Question("clams.github_api_base", "GitHub REST base URL",
                 example="https://api.github.com"),
        Question("clams.github_graphql_base", "GitHub GraphQL base URL",
                 example="https://api.github.com/graphql"),
    )),
    ("Planner", (
        Question("planner.approval_mode", "Planner approval mode",
                 choices=("off", "on-request", "on-failure"),
                 help="'off' lets the planner run unattended."),
        Question("planner.llm_model", "Planner model", example="claude-sonnet-4-5",
                 optional=True),
        Question("planner.llm_base_url", "Planner LLM base URL", optional=True,
                 example="https://api.anthropic.com"),
        Question("planner.llm_api_key", "Planner LLM API key", secret=True, optional=True,
                 help="Leave empty to inherit the host environment."),
    )),
    ("Executors", (
        Question("executor_count", "Number of executors", kind="int", optional=True,
                 help="One env file and one generated config is written per executor.",
                 example="1"),
        Question("executor_debug_port_base", "First executor debug host port", kind="int",
                 help="Instance N gets base + (N-1).", example="1073", optional=True),
        Question("executor_capacity", "Executor capacity (concurrent tasks)", kind="int",
                 example="1", optional=True),
        Question("executor_approval_mode", "Executor approval mode",
                 choices=("off",), help="Executors run unattended, so only 'off' is valid.",
                 optional=True),
        Question("executor_max_turns", "Max turns per executor run", kind="int", example="60",
                 optional=True),
    )),
    ("Claudio UI", (
        Question("ui.port", "UI host port", kind="int", example="1076"),
        Question("ui.container_port", "UI container port", kind="int", example="8080"),
        Question("ui.image", "UI image", example="claudio/web:latest"),
        Question("ui.backend_url", "UI backend URL", optional=True,
                 example="http://api:8200"),
    )),
    ("Advanced", (
        Question("admin.log_level", "Log level", optional=True,
                 choices=("DEBUG", "INFO", "WARNING", "ERROR")),
        Question("admin.enabled_profiles", "Enabled profiles (comma separated)",
                 kind="list", example="github_issue, code_review", optional=True),
        Question("admin.executor_env_file", "Executor env file name", optional=True,
                 example=".env.claudio-executor"),
        Question("clams.data_dir", "Data directory (inside the container)", optional=True,
                 example="/var/lib/clams"),
        Question("clams.retention_events_days", "Event retention (days)", kind="int",
                 example="14", optional=True),
    )),
)

REVIEW_CHOICES = ("Back/Edit", "Preview", "Apply", "Cancel")


# --------------------------------------------------------------------------
# answers -> document
# --------------------------------------------------------------------------
def set_path(data: dict[str, Any], dotted: str, value: Any) -> None:
    """Set ``a.b.c`` inside a nested dict, creating intermediate dicts."""
    parts = dotted.split(".")
    cursor: dict[str, Any] = data
    for part in parts[:-1]:
        nxt = cursor.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cursor[part] = nxt
        cursor = nxt
    cursor[parts[-1]] = value


def coerce_answer(question: Question, raw: str) -> Any:
    """Turn a typed answer into the value stored in the document."""
    text = (raw or "").strip()
    if question.kind == "int":
        try:
            return int(text)
        except ValueError:
            raise AdminError(
                f"{question.prompt}: {text!r} is not a whole number",
                setting=question.path,
                corrective_action=f"enter an integer, for example {question.example or '1'}",
            )
    if question.kind == "bool":
        lowered = text.lower()
        if lowered in {"y", "yes", "true", "1", "on"}:
            return True
        if lowered in {"n", "no", "false", "0", "off"}:
            return False
        raise AdminError(f"{question.prompt}: {text!r} is not yes/no", setting=question.path,
                         corrective_action="answer yes or no")
    if question.kind == "list":
        return [part.strip() for part in text.split(",") if part.strip()]
    return text


def sync_executors(data: dict[str, Any]) -> None:
    """Resize ``executors`` to ``admin.executor_count`` and renumber the ports."""
    admin = data.setdefault("admin", {})
    defaults = data.setdefault("executor_defaults", {})
    try:
        count = int(admin.get("executor_count") or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, count)
    admin["executor_count"] = count

    existing = data.get("executors") or []
    base_port = defaults.get("debug_port_base") or (
        existing[0].get("debug_port") if existing else 1073)
    try:
        base_port = int(base_port or 1073)
    except (TypeError, ValueError):
        base_port = 1073
    defaults.pop("debug_port_base", None)

    instances: list[dict[str, Any]] = []
    for index in range(1, count + 1):
        previous = existing[index - 1] if index <= len(existing) else {}
        agent = dict(previous.get("agent") or {})
        agent.setdefault("role", "executor")
        instances.append({
            "executor_id": previous.get("executor_id") or f"executor-{index}",
            "debug_port": base_port + (index - 1),
            "capacity": previous.get("capacity") or defaults.get("executor_capacity") or 1,
            "agent": agent,
        })
    data["executors"] = instances


def ensure_tokens(data: dict[str, Any]) -> TokenBundle:
    """Fill in any missing bearer token so the document validates after configure."""
    bundle = TokenBundle.for_deployment(Deployment.from_dict(data))
    clams = data.setdefault("clams", {})
    clams.setdefault("api_token", bundle.api_token)
    clams.setdefault("claudio_planner_token", bundle.planner_token)
    clams.setdefault("claudio_executor_token", bundle.executor_token)
    if not clams.get("api_token"):
        clams["api_token"] = bundle.api_token
    if not clams.get("claudio_planner_token"):
        clams["claudio_planner_token"] = bundle.planner_token
    if not clams.get("claudio_executor_token"):
        clams["claudio_executor_token"] = bundle.executor_token

    planner = data.setdefault("planner", {})
    if not planner.get("auth_token"):
        planner["auth_token"] = bundle.planner_token
    executor_defaults = data.setdefault("executor_defaults", {})
    agent = executor_defaults.setdefault("agent", {})
    if not agent.get("auth_token"):
        agent["auth_token"] = bundle.executor_token
    for instance in data.get("executors") or []:
        inst_agent = instance.setdefault("agent", {})
        if not inst_agent.get("auth_token"):
            inst_agent["auth_token"] = bundle.executor_token
    return bundle


# --------------------------------------------------------------------------
# prompting
# --------------------------------------------------------------------------
def _default_for(data: dict[str, Any], question: Question) -> str:
    cursor: Any = data
    for part in question.path.split("."):
        if not isinstance(cursor, dict) or part not in cursor:
            cursor = None
            break
        cursor = cursor[part]
    if cursor is None:
        return ""
    if isinstance(cursor, (list, tuple)):
        return ", ".join(str(item) for item in cursor)
    return str(cursor)


def _hint(question: Question, default: str) -> str:
    if question.choices:
        return " [" + "|".join(question.choices) + "]"
    if default:
        return f" [{default}]"
    if question.example:
        return f" (e.g. {question.example})"
    return ""


def ask_question(console: Any, data: dict[str, Any], question: Question) -> Optional[str]:
    """Ask one question. Returns ``None`` when the operator just pressed enter."""
    default = _default_for(data, question)
    while True:
        if question.secret:
            try:
                raw = getpass.getpass(f"{question.prompt}{_hint(question, '')}: ")
            except (EOFError, KeyboardInterrupt):
                raise AdminError("no input available on stdin",
                                 corrective_action="pass --non-interactive to run unattended")
        else:
            raw = console.ask(f"{question.prompt}{_hint(question, default)}")
        if raw is None:
            return default or None
        text = str(raw).strip()
        if text == "?":
            if question.help:
                console.print(f"  help: {question.help}")
            if question.example:
                console.print(f"  example: {question.example}")
            continue
        if not text:
            if default or question.optional:
                return default or ""
            console.print_err("  a value is required (enter ? for help)")
            continue
        return text


def question_count() -> int:
    """Number of prompts before the review step (used by tests and by ``--help``)."""
    return sum(len(questions) for _, questions in SECTIONS)


_SPECIAL_PATHS = {
    "executor_count": ("admin", "executor_count"),
    "executor_debug_port_base": ("executor_defaults", "debug_port_base"),
    "executor_capacity": ("executor_defaults", "executor_capacity"),
    "executor_approval_mode": ("executor_defaults", "approval_mode"),
    "executor_max_turns": ("executor_defaults", "max_turns"),
}


def _store(data: dict[str, Any], question: Question, value: Any) -> None:
    if question.path in _SPECIAL_PATHS:
        section, key = _SPECIAL_PATHS[question.path]
        data.setdefault(section, {})[key] = value
        return
    set_path(data, question.path, value)


def run_section(console: Any, data: dict[str, Any], index: int) -> None:
    """Ask every question of one section and store the answers in ``data``."""
    title, questions = SECTIONS[index]
    console.rule(f"[{index + 1}/{TOTAL_STEPS}] {title}")
    for question in questions:
        answer = ask_question(console, data, question)
        if answer is None or (answer == "" and question.optional):
            continue
        if question.choices and answer not in question.choices:
            console.print_err(f"  {answer!r} is not one of {', '.join(question.choices)}")
            continue
        _store(data, question, coerce_answer(question, answer) if answer else answer)
    if title == "Executors":
        sync_executors(data)


def review_summary(deployment: Deployment) -> str:
    return render_summary_table(redacted_summary(deployment))


def run_wizard(
    deployment: Deployment,
    console: Any,
    *,
    preview_fn: Optional[Callable[[], str]] = None,
    conflicts: Optional[Iterable[Path | str]] = None,
) -> tuple[str, Deployment]:
    """Run the seven sections. Returns ``(action, deployment)``.

    ``action`` is ``"apply"`` or ``"cancel"``. Nothing is written here.

    ``conflicts`` optionally carries the landing's conflict set; when it
    co-conflicts source and documentation the Review step surfaces an
    explicit ``Docs re-verification`` step listing the affected doc paths.
    """
    data = deployment.to_dict(include_secrets=True)
    sync_executors(data)

    index = 0
    while index < len(SECTIONS):
        run_section(console, data, index)
        index += 1

    while True:
        console.rule(f"[{TOTAL_STEPS}/{TOTAL_STEPS}] Review")
        console.print(review_summary(Deployment.from_dict(data)))
        step = docs_reverification_step(conflicts)
        if step:
            console.print("\n".join(step))
        answer = console.ask(
            "Review",
            choices=list(REVIEW_CHOICES),
            default="Cancel",
        )
        choice = (answer or "").strip().lower()
        if choice in {"4", "cancel", "c", "q", "quit", ""}:
            return "cancel", Deployment.from_dict(data)
        if choice in {"3", "apply", "a", "yes", "y"}:
            ensure_tokens(data)
            return "apply", Deployment.from_dict(data)
        if choice in {"2", "preview", "p"}:
            current = Deployment.from_dict(data)
            console.print(preview_fn(current) if preview_fn else "(preview unavailable)")
            continue
        if choice in {"1", "back", "edit", "e", "b"}:
            target = (
                console.ask(
                    "Edit which section? (1-%d, blank to redo all)" % len(SECTIONS)
                )
                or ""
            ).strip()
            if not target:
                for every_index in range(len(SECTIONS)):
                    run_section(console, data, every_index)
                continue
            if target.isdigit() and 1 <= int(target) <= len(SECTIONS):
                run_section(console, data, int(target) - 1)
                continue
            console.print_err("  unknown section")
            continue
