"""Clams v2 message + plan + brief contracts (pydantic, schema_version=1).

Two streams only:
  clams:tasks   (Planner -> Executors): task.dispatch, task.cancel
  clams:events  (Executors -> Planner): task.started, task.heartbeat,
                task.question, task.result, executor.alive

Every message: ``{schema_version:1, msg_id:uuid, type, ts, ...}``.
Payload <= 16 KB (enforced by ``envelope_size_ok``).
"""
from __future__ import annotations

import json
import re
import shlex
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = 1
MAX_PAYLOAD_BYTES = 16 * 1024

TaskOutcome = Literal["success", "failed", "needs_input"]

# ------------------------------------------------------------- landing states
# First-class landing states of the workflow status vocabulary. A gate-green
# workflow whose tasks produced changes is persisted in one of these instead
# of the unqualified 'done' success: 'landed' once its work is proven on the
# base branch (the merge commit is recorded), 'needs_landing' while it is not
# (a conflicted merge, or a planner with no git access to prove one). The
# merge step that produces them lives in ``clams.landing``; the states are
# mirrored into the status contract enforced by
# ``clams.db.repo_workflows.set_status`` (``WF_STATUSES``).
WORKFLOW_LANDED = "landed"
WORKFLOW_NEEDS_LANDING = "needs_landing"
WORKFLOW_LANDING_STATUSES = (WORKFLOW_LANDED, WORKFLOW_NEEDS_LANDING)

#: The three green outcomes of a workflow, in landing order: plain ``done``
#: (nothing was produced, so there is nothing to land), ``landed`` (the work
#: is proven on the base branch, merge commit recorded) and ``needs_landing``
#: (green but unmerged — the work is stranded on the integration ref). All
#: three are successes; only their landing state differs.
WORKFLOW_SUCCESS_STATUSES = ("done", WORKFLOW_LANDED, WORKFLOW_NEEDS_LANDING)


def workflow_status_payload(status: str,
                            landing_info: Optional[dict] = None) -> dict:
    """Serialize a workflow's status for the reporting payload.

    The three green outcomes stay distinguishable downstream: the payload
    carries the status verbatim plus one boolean per landing state
    (``landed`` / ``needs_landing``) and the aggregate ``success`` flag, so a
    consumer never re-derives "is this work actually on main?" from a bare
    status string. When the landing record names conflicting paths (the
    aborted merge's unmerged index, under either the completion path's
    ``conflicts`` key or the merge-conflict handler's ``conflicted`` key)
    they ride along as ``conflicting_paths`` — the scope the landing
    follow-up (:func:`clams.planner.dispatch.landing_followup_plan`) is
    limited to.
    """
    info = landing_info if isinstance(landing_info, dict) else {}
    payload: dict = {
        "status": status,
        "success": status in WORKFLOW_SUCCESS_STATUSES,
        "landed": status == WORKFLOW_LANDED,
        "needs_landing": status == WORKFLOW_NEEDS_LANDING,
    }
    conflicts = info.get("conflicts") or info.get("conflicted")
    if conflicts:
        payload["conflicting_paths"] = [str(p) for p in conflicts]
    if info.get("merge_commit"):
        payload["merge_commit"] = str(info["merge_commit"])
    if info.get("base_ref"):
        payload["base_ref"] = str(info["base_ref"])
    if info.get("ancestry"):
        # #638: the planner's pre-dispatch ancestry verdict
        # (ready / already_landed / stale / unknown) rides along so the
        # follow-up's contract is auditable from the event alone
        payload["ancestry"] = str(info["ancestry"])
    return payload


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_msg_id() -> str:
    return str(uuid.uuid4())


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = SCHEMA_VERSION
    msg_id: str = Field(default_factory=new_msg_id)
    ts: str = Field(default_factory=_now_iso)

    @field_validator("schema_version")
    @classmethod
    def _known_version(cls, v: int) -> int:
        if v != SCHEMA_VERSION:
            raise ValueError(f"unknown schema_version {v}")
        return v


# --------------------------------------------------------------------------- brief
class Brief(BaseModel):
    """Immutable per-attempt task brief carried inside task.dispatch.

    extra="ignore": stored brief_json rows may predate contract changes
    (e.g. the removed max_wall_s) — an old row must never wedge dispatch.
    Migrations still strip known-obsolete keys.
    """
    model_config = ConfigDict(extra="ignore")

    schema_version: int = SCHEMA_VERSION
    objective: str
    acceptance: str
    run: list[str] = Field(min_length=1)          # verify commands, all must pass
    # toolchain binaries the run commands need (issue #315). The gate
    # preflights these *before* executing any check: a declared tool that is
    # absent and not provisionable aborts the run with an env-class
    # prerequisite error instead of burning an attempt on exit 127.
    toolchain: list[str] = Field(default_factory=list)
    writable: list[str] = Field(min_length=1)     # globs the agent may touch
    forbidden: list[str] = Field(default_factory=list)
    repo: str                                     # owner/name
    base_ref: str = "main"
    max_turns: int = 40
    answer: Optional[str] = None                  # set when resuming after question
    session_ref: Optional[str] = None             # set when resuming a session
    # --- workflow context (set by the planner at dispatch time) -------------
    # Generation of ``session_ref``: bumped by the session registry on every
    # rollover, so a stale ref from an older generation is recognisable.
    session_gen: int = 0
    # the workspace the session is bound to (``wf-<workflow_id>`` in
    # per_workflow mode). A session keeps its bound workspace on resume, so
    # shipping the wrong one silently runs the agent in the wrong tree.
    workspace: Optional[str] = None
    # the commit the workflow context is consistent with. The evidence gate
    # diffs against this instead of ``base_ref``, so task N is measured only on
    # what task N changed rather than on everything its predecessors landed.
    checkpoint_sha: Optional[str] = None
    # rendered, budget-capped context capsule for the session (tier-2 cache of
    # the append-only context event log). Injected into the prompt so a task
    # that reuses the workflow session is not told the whole history twice.
    context_capsule: Optional[str] = None
    # opaque pointer to the capsule/context record the planner shipped
    context_ref: Optional[str] = None
    # operator-edited executor prompt template (clams.prompts), injected by
    # the planner at dispatch time so the bus-only executor needs no DB read
    prompt_template: Optional[str] = None
    # compact summary of why the previous attempt failed the gate, injected
    # at dispatch time for attempt > 1 (retry work reuse)
    prior_failure: Optional[str] = None
    # elements the agent's final summary must contain (the #607 summary
    # requirement). Declared => the gate checks them; a run where every
    # required command passed but the summary tripped is classified
    # summary_only, which arms the retry fast path. Empty => no summary
    # requirement, behavior unchanged.
    summary_required: list[str] = Field(default_factory=list)
    # the failure classification the prior attempt's gate recorded
    # ("summary_only" | "substantive", #607), shipped at dispatch for
    # attempt > 1 so the retry fast path can decide without the bus-only
    # executor reading the DB
    prior_failure_classification: Optional[str] = None
    # what kind of work the task is: "patch" (modifies existing working code)
    # or "greenfield" (creates new files). Absent means "infer from the tree".
    # Drives Recorded Learnings injection (clams.commands).
    task_kind: Optional[str] = None
    # --- declared deliverables (#431) ----------------------------------------
    # The pre-dispatch already-done detector (clams.executor.pre_dispatch)
    # checks these against the current HEAD before the first attempt is
    # dispatched: a task whose declared deliverables are already present is
    # completed without paying for a session. Empty groups are never declared
    # and never satisfied, so a brief that omits them behaves exactly as before.
    expected_files: list[str] = Field(default_factory=list)
    expected_commits: list[str] = Field(default_factory=list)
    expected_test_suites: list[str] = Field(default_factory=list)
    # files the spec requires the task to create or modify. The pre-dispatch
    # writable-glob gate (clams.planner.deliverable_scope) refuses a dispatch
    # whose writable globs cannot cover them; absent means nothing is declared
    # and nothing is checked.
    deliverables: list[str] = Field(default_factory=list)
    # the test file the task is required to produce (#435). Counts as a
    # required deliverable for the writable-glob gate even when the spec did
    # not also list it under ``deliverables``. The task contract requires it
    # at the single focused-test location, ``tests/unit/`` (#494) — see
    # :data:`FOCUSED_TEST_DIR`; the gate prints the expected path on failure.
    test_file: Optional[str] = None
    # rendered "Recorded Learnings" section the planner ships at dispatch time,
    # so the bus-only executor never reads the learnings store itself
    learnings_block: Optional[str] = None
    # current excerpt of the prompt paragraph a src/clams/prompts.py-targeting
    # task hardens, shipped at dispatch time with a replace-in-place
    # instruction (clams.planner.prompt_excerpt) so the executor edits the
    # existing paragraph instead of appending parallel text
    prompt_excerpt: Optional[str] = None

    @field_validator("schema_version")
    @classmethod
    def _known_version(cls, v: int) -> int:
        if v != SCHEMA_VERSION:
            raise ValueError(f"unknown brief schema_version {v}")
        return v

    @field_validator("deliverables", mode="before")
    @classmethod
    def _deliverables_as_list(cls, v: Any) -> Any:
        # a spec that names one deliverable may write it bare; the gate and
        # the wire contract both see a list either way
        return [v] if isinstance(v, str) else v


# --------------------------------------------------- focused tests (#494, #506)

#: The single required location for task-focused tests (#494). The gate's
#: default run collects ``tests/unit`` (pytest ``testpaths``); a focused
#: test dropped anywhere else — the ``tests/`` root especially — is invisible
#: to the verdict that is supposed to prove it, which is exactly how
#: 6b12b4f5 attempt 1 failed: the focused tests lived at
#: ``tests/test_budget_warning.py`` while the gate looked elsewhere. The
#: task contract states this location, the gate prints the expected path on
#: failure, and duplicate basenames across locations (the
#: ``test_budget_warning.py`` collection collision) cannot arise when there
#: is only one location.
FOCUSED_TEST_DIR = "tests/unit"


def focused_test_path(filename: str) -> str:
    """The required path for a focused test file: ``tests/unit/<name>.py``.

    Accepts a bare filename or a path and returns the canonical focused-test
    location for it — what the gate prints when a task's focused test is
    not where the contract requires it (#494). The basename is routed
    through the #506 slug sanitizer, so a hyphenated, slug-derived name
    (``test-budget-warning.py``) is expected back with underscores: the
    expected path the gate prints is always an importable module name.
    """
    name = str(filename or "").strip().replace("\\", "/")
    name = name.rsplit("/", 1)[-1]
    if name.endswith(".py"):
        name = name[:-len(".py")]
    stem = _slug_to_module_stem(name)
    if not stem:
        return FOCUSED_TEST_DIR + "/"
    return f"{FOCUSED_TEST_DIR}/{stem}.py"


def is_focused_test_location(path: str) -> bool:
    """True when ``path`` is inside the single required focused-test dir."""
    p = str(path or "").strip().replace("\\", "/").lstrip("./")
    return p.startswith(FOCUSED_TEST_DIR + "/")


def _slug_to_module_stem(slug: str) -> str:
    """Slug/filename stem sanitized to a valid Python module stem (#506).

    Hyphens are illegal in Python module names — a hyphenated file cannot
    be imported and is silently skipped by unittest discovery — so every
    character outside ``[A-Za-z0-9_]`` becomes ``_`` and runs of underscores
    collapse: ``"task-prompt-requirements"`` -> ``"task_prompt_requirements"``.
    """
    s = re.sub(r"[^A-Za-z0-9_]", "_", str(slug or "").strip())
    return re.sub(r"_{2,}", "_", s).strip("_")


def python_test_filename(slug: str) -> str:
    """A valid Python test module filename derived from a task slug (#506).

    Slug-to-filename conversion routes through :func:`_slug_to_module_stem`
    (``-`` and any other non-identifier character -> ``_``) and guarantees
    the ``test_`` prefix and ``.py`` suffix:
    ``"task-prompt-requirements"`` -> ``"test_task_prompt_requirements.py"``.
    """
    s = _slug_to_module_stem(slug)
    if not s:
        return ""
    if not s.startswith("test_"):
        s = "test_" + s
    return s + ".py"


# ------------------------------------------------------------------ clams:tasks
class TaskDispatch(_Base):
    type: Literal["task.dispatch"] = "task.dispatch"
    task_id: str
    workflow_id: str
    attempt: int = Field(ge=1)
    lease_token: str
    brief: Brief


class TaskCancel(_Base):
    type: Literal["task.cancel"] = "task.cancel"
    task_id: str
    attempt: int = Field(ge=1)
    lease_token: str
    # Cancellation carryover (executor.carryover): the runner needs the repo
    # and workflow to locate the cancelled task's worktree and file its
    # partial diff under the right scope. Optional with defaults so cancel
    # messages already in flight before these fields existed still parse.
    workflow_id: str = ""
    repo: str = ""


def integration_branch(workflow_id: str) -> str:
    """The per-workflow ref the executor advances as each task succeeds.

    Single spelling on purpose: the planner names it when asking for the merge
    and the executor names it when seeding a retry, and if those ever drift the
    merge silently becomes a no-op."""
    return f"clams/wf/{workflow_id}"


class WorkflowIntegrate(_Base):
    """Planner -> executor, when a workflow reaches done: merge the workflow's
    integration ref into the project base branch and push it.

    The planner has no git access at all (no /work volume, no credentials), so
    it can only ask the executor to do it. See executor.worktree.merge_to_base.
    """
    type: Literal["workflow.integrate"] = "workflow.integrate"
    workflow_id: str
    repo: str
    integration_branch: str
    base_ref: str = "main"


# ----------------------------------------------------------------- clams:events
class _ContextEmission(_Base):
    """Context/usage fields shared by task.started and task.result.

    The executor is bus-only, so this is the *only* channel through which the
    planner learns which session a task actually ran on, which checkpoint it
    started and ended on, and what the chat call cost. Without it the planner
    cannot write ``context_usage`` and a discarded ``ChatResponse.usage`` is
    unrecoverable after the fact.
    """
    session_ref: str = ""
    session_gen: int = 0
    checkpoint_before: str = ""
    checkpoint_after: str = ""
    context_tokens: int = 0
    usage: dict[str, Any] = Field(default_factory=dict)
    # 1 when this task had to start on a freshly rolled session (the previous
    # ref was gone), i.e. the agent began cold. Mirrors the context_usage column
    # so the planner can tell a warm continuation from a rebuilt session.
    cold_start: int = 0


class TaskStarted(_ContextEmission):
    type: Literal["task.started"] = "task.started"
    task_id: str
    attempt: int = Field(ge=1)
    lease_token: str
    executor_id: str
    session_ref: str


class TaskHeartbeat(_Base):
    type: Literal["task.heartbeat"] = "task.heartbeat"
    task_id: str
    attempt: int = Field(ge=1)
    lease_token: str
    turns_used: int = 0
    elapsed_s: int = 0


class TaskQuestion(_Base):
    type: Literal["task.question"] = "task.question"
    task_id: str
    attempt: int = Field(ge=1)
    lease_token: str
    question: str
    options: list[str] = Field(default_factory=list)
    idempotency_key: str
    # True when the executor also removed the worktree the asking session is
    # bound to (per-task needs-input cleanup). The session is then unresumable:
    # the consumer drops the stored ref so the answer resumes on a fresh
    # session instead of livelocking on a 409 "workspace is gone"
    # (live finding, claudio#256).
    workspace_removed: bool = False


class TaskSessionRolled(_Base):
    """Executor reports it rolled a dead session mid-dispatch and is now
    running on the new ref. Without this the rolled ref lived only in the
    runner's memory: every redelivery re-picked the dead ref from the row and
    the task livelocked (live finding, claudio#256)."""
    type: Literal["task.session_rolled"] = "task.session_rolled"
    task_id: str
    attempt: int = Field(ge=1)
    lease_token: str
    session_ref: str
    session_gen: int = 0


class Evidence(BaseModel):
    model_config = ConfigDict(extra="allow")
    checks: list[dict[str, Any]] = Field(default_factory=list)
    passed: bool = False
    reason: str = ""


class MergeFileResolution(BaseModel):
    """How one conflicted file was resolved by a merge-landing task."""
    file: str
    approach: str


class MergeResolutionReport(BaseModel):
    """Structured evidence a merge-landing conflict-resolution task records.

    The merge-landing workflow (clams.planner.review) creates a single-task
    resolution workflow whose agent performs the conflicted merge as ordinary
    gate-checked task work. The task result must record, alongside the gate
    evidence: (a) the files that actually conflicted — the list recovered from
    the failed merge is the *expected* one; the agent reports reality, which
    can differ; (b) the resolution approach applied to each conflicted file;
    and (c) the verification commands it ran after resolving (e.g. re-running
    the landed features' tests).

    The executor parses the agent's ``MERGE_RESOLUTION:`` line into this
    schema (clams.executor.runner.parse_merge_resolution) and stores the
    result under the ``merge_resolution`` key of the task result's evidence,
    so it persists in ``tasks.result_json["evidence"]["merge_resolution"]``
    together with the rest of the result.
    """
    conflicted_files: list[str] = Field(default_factory=list)
    resolutions: list[MergeFileResolution] = Field(default_factory=list)
    verification_commands: list[str] = Field(default_factory=list)


class TaskResult(_ContextEmission):
    type: Literal["task.result"] = "task.result"
    task_id: str
    attempt: int = Field(ge=1)
    lease_token: str
    outcome: TaskOutcome
    evidence: dict[str, Any] = Field(default_factory=dict)
    commit_sha: str = ""
    branch: str = ""
    changed_files: list[str] = Field(default_factory=list)
    log_tail: str = ""
    session_ref: str = ""
    # structured failure class (see executor.runner ERROR_* codes): lets the
    # planner distinguish retryable failures from config-class ones that
    # would burn every attempt identically (e.g. claudio:auth)
    error_code: str = ""


class WorkflowIntegrated(_Base):
    """Executor -> planner: the outcome of a ``workflow.integrate`` request.

    The executor has no DB access, so an unsuccessful merge (a conflict, or a
    protected base branch rejecting the push) has to travel back this way to
    become an alert instead of dying in a runner log line.
    """
    type: Literal["workflow.integrated"] = "workflow.integrated"
    workflow_id: str
    base_ref: str = ""
    ok: bool = False
    detail: str = ""


class ExecutorAlive(_Base):
    type: Literal["executor.alive"] = "executor.alive"
    executor_id: str
    capacity: int = 1
    version: str = ""


Message = Union[
    TaskDispatch, TaskCancel, WorkflowIntegrate,
    TaskStarted, TaskHeartbeat, TaskQuestion, TaskResult, ExecutorAlive,
    WorkflowIntegrated, TaskSessionRolled,
]

_MESSAGE_TYPES: dict[str, type[BaseModel]] = {
    "task.dispatch": TaskDispatch,
    "task.cancel": TaskCancel,
    "workflow.integrate": WorkflowIntegrate,
    "task.started": TaskStarted,
    "task.heartbeat": TaskHeartbeat,
    "task.question": TaskQuestion,
    "task.session_rolled": TaskSessionRolled,
    "task.result": TaskResult,
    "executor.alive": ExecutorAlive,
    "workflow.integrated": WorkflowIntegrated,
}

TASK_STREAM_TYPES = {"task.dispatch", "task.cancel", "workflow.integrate"}
EVENT_STREAM_TYPES = set(_MESSAGE_TYPES) - TASK_STREAM_TYPES


class ContractError(Exception):
    pass


def parse_message(raw: Union[str, bytes, dict]) -> Message:
    """Parse + validate one bus message. Raises ContractError on anything invalid."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ContractError(f"not json: {exc}") from exc
    if not isinstance(raw, dict):
        raise ContractError("message must be an object")
    mtype = raw.get("type")
    model = _MESSAGE_TYPES.get(mtype)
    if model is None:
        raise ContractError(f"unknown message type {mtype!r}")
    try:
        return model.model_validate(raw)  # type: ignore[return-value]
    except Exception as exc:
        raise ContractError(f"invalid {mtype}: {exc}") from exc


def envelope_size_ok(msg: _Base) -> bool:
    return len(msg.model_dump_json().encode("utf-8")) <= MAX_PAYLOAD_BYTES


def dump_message(msg: _Base) -> str:
    if not envelope_size_ok(msg):
        raise ContractError(
            f"message {msg.type} exceeds {MAX_PAYLOAD_BYTES} bytes payload cap")
    return msg.model_dump_json()


# ------------------------------------------------------------------- plan schema
class PlanTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1)
    objective: str = Field(min_length=1)
    acceptance: str = Field(min_length=1)
    run: list[str] = Field(min_length=1)
    writable: list[str] = Field(min_length=1)
    forbidden: list[str] = Field(default_factory=list)
    depends_on: list[int] = Field(default_factory=list)  # sequence_index values


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[PlanTask]


class PlanValidationError(Exception):
    pass


class VacuousCheckError(PlanValidationError):
    """A run command is vacuous — a weak verification the planner wrote, not
    a structurally invalid plan. Subclass of ``PlanValidationError`` so
    generic handlers keep catching it, while the planner loop can tell the
    two apart and repair the plan instead of blocking the workflow (#325)."""
    pass


#: A verification command that can exit zero without proving the feature
#: works: a tree-wide string search (``grep -r``, a grep over a directory or
#: glob), a tool-existence guard (``command -v``), or an ``if ...; then ...;
#: fi`` wrapper whose status is zero even when the check never ran. These
#: are the checks that let clams#272 report "implemented" while the served
#: UI had no Analysis button — the greps matched the agent's own new files,
#: and the go-build guard skipped entirely because the container has no Go
#: toolchain. Deliberately anchored on command position, so legitimate
#: patterns do not match: ``! grep`` (asserting a regression marker is
#: absent — the deterministic resolution plan relies on it), ``git log
#: --grep=``, a negation prefix, or a compound that ends in real work
#: (``go build ./... && go test ./...``). A grep scoped to explicit plain
#: file paths is honest verification — it fails when the file or its
#: content is missing — and is accepted (#325); see
#: :func:`_grep_segment_is_scoped`.
_VACUOUS_LEAD_RE = re.compile(
    r"(?:^|[;&(]\s*)(grep\b|command\s+-v\b|if\s)")

#: ``cmd || true`` / ``|| :`` / ``|| echo`` / ``|| exit 0`` swallow the
#: check's failure, so the compound exits zero whatever the check finds.
#: Matters now that a scoped grep can otherwise pass validation.
_FAILURE_SWALLOW_RE = re.compile(r"\|\|\s*(?:true|:|echo\b|exit\s+0)\b")

#: long options that make a grep walk the tree or inject the pattern from
#: elsewhere — the positional operands can no longer be trusted as file
#: paths, so the check stays vacuous (fail-closed).
_GREP_UNSAFE_LONG = {"--recursive", "--include", "--exclude", "--exclude-dir",
                     "--exclude-from", "--include-from", "--regexp",
                     "--file"}


def _cmd_segment(c: str, start: int) -> str:
    """The command segment of ``c`` starting at ``start``, up to the next
    shell separator (``;``, ``&``, ``|``, newline)."""
    end = len(c)
    for i in range(start, len(c)):
        if c[i] in ";&|\n":
            end = i
            break
    return c[start:end]


def _grep_segment_is_scoped(seg: str) -> bool:
    """True when a grep invocation reads explicit plain file paths.

    A grep on named files exits non-zero when the file or its content is
    missing, so it can serve as honest verification and as a file-existence
    precondition (#325). Everything that could still pass vacuously fails
    closed: recursive/tree-walking flags, ``-e``/``-f`` pattern injection
    (operands stop being plain file lists), stdin (no file operand), and
    directory/glob/``.`` operands.
    """
    try:
        toks = shlex.split(seg)
    except ValueError:
        return False
    positional: list[str] = []
    end_of_opts = False
    for t in toks[1:]:
        if end_of_opts:
            positional.append(t)
        elif t == "--":
            end_of_opts = True
        elif t.startswith("--"):
            if t.split("=", 1)[0] in _GREP_UNSAFE_LONG:
                return False
        elif t.startswith("-") and len(t) > 1:
            # r/R: recursive; e: pattern arg; f: patterns from file.
            # (Upper-case -F is fixed-strings, a legitimate flag.)
            if any(ch in "rRef" for ch in t[1:]):
                return False
        else:
            positional.append(t)
    if len(positional) < 2:
        return False  # pattern only: reads stdin
    return all(f and f not in (".", "..") and not f.endswith("/")
               and not any(ch in f for ch in "*?[")
               for f in positional[1:])

#: A ``grep`` in pipe position is judged by polarity instead of being banned
#: outright (claudio#283): ``go test ... | grep -q -- '--- PASS: TestX'``
#: fails whenever the test is missing or failing — the marker is emitted only
#: by a passing run — so it is honest verification and must not block
#: planning. The test is the presence of a success marker (PASS/passed/OK/
#: SUCCESS) in the piped segment; ``cmd | grep -q FAILED`` has none and stays
#: vacuous, since asserting a failure marker passes exactly when the run is
#: broken. A failure-word exclusion would misfire on honest test names
#: (``--- PASS: TestErrorHandling``), so the success marker alone decides.
_VACUOUS_PIPE_RE = re.compile(r"\|\s*(?:command\s+-v\b|if\s|grep\b)")
_PIPED_GREP_RE = re.compile(r"\|\s*grep\b")
_SUCCESS_MARKER_RE = re.compile(
    r"\bpass(?:ed|es|ing)?\b|\bok\b|\bsuccess(?:ful)?\b", re.IGNORECASE)


def is_vacuous_check(cmd: str) -> bool:
    """True when ``cmd`` can pass without demonstrating the feature works."""
    c = cmd or ""
    if _FAILURE_SWALLOW_RE.search(c):
        return True
    for m in _VACUOUS_LEAD_RE.finditer(c):
        if m.group(1).startswith("grep") and _grep_segment_is_scoped(
                _cmd_segment(c, m.start(1))):
            continue  # grep on explicit plain files: can fail, honest
        return True
    for m in _VACUOUS_PIPE_RE.finditer(c):
        if _PIPED_GREP_RE.match(m.group(0)) and _SUCCESS_MARKER_RE.search(
                c[m.start():]):
            continue  # piped grep asserting a success marker: sound
        return True
    return False


def validate_plan(plan: Plan, max_tasks: int = 7) -> None:
    """Raise PlanValidationError unless the plan is structurally sound.

    Rules (§8): 1..max_tasks tasks, unique titles, contiguous sequence_index
    (implicit by list order, 1-based), depends_on acyclic and referencing
    earlier tasks only, every task has >=1 run command and writable globs,
    and no run command is a vacuous check (see ``is_vacuous_check``).
    Vacuous checks raise :class:`VacuousCheckError` — a planner mistake to
    repair, not a reason to block the workflow (#325).
    """
    if not (1 <= len(plan.tasks) <= max_tasks):
        raise PlanValidationError(
            f"plan must have 1..{max_tasks} tasks, got {len(plan.tasks)}")
    titles = [t.title for t in plan.tasks]
    if len(set(titles)) != len(titles):
        raise PlanValidationError("task titles must be unique")
    n = len(plan.tasks)
    for i, t in enumerate(plan.tasks, start=1):
        for dep in t.depends_on:
            if dep >= i:
                raise PlanValidationError(
                    f"task {i} ({t.title!r}) depends on {dep}: depends_on must "
                    "reference earlier tasks only (acyclic by construction)")
            if dep < 1:
                raise PlanValidationError(f"task {i} has invalid depends_on {dep}")
        if not t.run or not all(r.strip() for r in t.run):
            raise PlanValidationError(f"task {i} needs >=1 non-empty run command")
        for r in t.run:
            if is_vacuous_check(r):
                raise VacuousCheckError(
                    f"task {i} ({t.title!r}) has a verification command that "
                    f"can pass without proving the feature works: {r!r}. A "
                    "tree-wide grep, a `command -v` guard, or an "
                    "`if ...; then ...; fi` wrapper can exit zero even when "
                    "the feature is absent or the toolchain is missing "
                    "(clams#272). Replace it with a command that fails when "
                    "the feature is missing or broken: run the project's "
                    "tests or build, or assert a regression marker is "
                    "absent with `! grep ...`. When the deliverable is text "
                    "(a doc, guidance line, or prompt), assert its content "
                    "in a runnable check instead of grepping for it, e.g. "
                    '`python -c "assert \'exact sentence\' in '
                    'pathlib.Path(\'docs/guide.md\').read_text()"` or a '
                    "pytest that reads the file.")
        if not t.writable or not all(g.strip() for g in t.writable):
            raise PlanValidationError(f"task {i} needs >=1 writable glob")
    # explicit cycle guard (defence in depth; earlier-only refs already forbid cycles)
    _assert_acyclic(plan)


def _assert_acyclic(plan: Plan) -> None:
    deps = {i + 1: set(t.depends_on) for i, t in enumerate(plan.tasks)}
    seen: set[int] = set()
    stack: set[int] = set()

    def visit(node: int) -> None:
        if node in stack:
            raise PlanValidationError(f"dependency cycle at task {node}")
        if node in seen:
            return
        stack.add(node)
        for d in deps.get(node, set()):
            visit(d)
        stack.discard(node)
        seen.add(node)

    for node in deps:
        visit(node)
