"""Clams v2 configuration — pydantic Settings with boot guards.

Every field maps to an env var ``CLAMS_<FIELD_UPPER>``. ``.env.example`` must
list exactly these keys with the same defaults (enforced by
``tests/unit/test_env_parity.py``).
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Role = Literal["planner", "executor", "api"]
MAX_PLAN_TASKS = 5


class ConfigError(Exception):
    pass


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CLAMS_", env_file=".env", env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- paths ---------------------------------------------------------------
    data_dir: str = "./data"
    db_path: str = "./data/clams.db"
    work_root: str = "./work"
    config_file: str = "./config/clams.yaml"

    # --- bus / redis -----------------------------------------------------------
    redis_url: str = "redis://127.0.0.1:6379/0"
    stream_tasks: str = "clams:tasks"
    stream_events: str = "clams:events"
    stream_dlq: str = "clams:dlq"
    group_executors: str = "executors"
    group_planner: str = "planner"
    # operator-pause mirror projected onto the bus by the planner loop, so a
    # stateless runner can refuse to start queued dispatches while paused
    pause_flag_key: str = "clams:pause"
    msg_max_bytes: int = 16384          # payload <= 16 KB enforced
    dlq_max_deliveries: int = 5

    # --- claudio agents ---------------------------------------------------------
    claudio_planner_url: str = "http://127.0.0.1:1072"
    claudio_planner_token: str = ""
    claudio_executor_url: str = "http://127.0.0.1:1073"
    claudio_executor_token: str = ""
    # Root inside which Claudio-E may bind workspaces (worktrees live under it).
    claudio_workspace_root: str = "./work"
    # Owner of provisioned worktrees: the runner (root in Docker) hands files
    # to the unprivileged Claudio-E uid so the agent can edit and commit.
    # Set empty/0 to disable the chown (e.g. native dev mode).
    worktree_uid: int = 1000
    worktree_gid: int = 1000

    # --- github -------------------------------------------------------------------
    github_token: str = ""
    github_api_base: str = "https://api.github.com"
    github_graphql_base: str = "https://api.github.com/graphql"

    # --- github webhook intake (env-only, never persisted, never logged) ----
    # Plain ``@property`` (NOT ``computed_field``) on purpose: a
    # ``computed_field`` is serialized into ``model_dump()`` /
    # ``model_dump_json()``, so any settings dump - log line, debug endpoint,
    # planner payload - would echo the secret. A plain property is reachable as
    # ``settings.github_webhook_secret`` but invisible to serialization.
    #   * ``github_webhook_secret`` exists only in the deployment environment,
    #     so it is also absent from ``.env.example`` parity tooling and can
    #     never be committed.
    #   * both are re-read on access, so a redeploy with a new secret takes
    #     effect without a settings-cache reset.
    # Nothing logs these; the webhook endpoint only ever reports *that*
    # verification failed, never the secret or the expected digest.
    @property
    def github_webhook_secret(self) -> str:
        return os.environ.get("CLAMS_GITHUB_WEBHOOK_SECRET", "").strip()

    @property
    def github_allowed_repos(self) -> list[str]:
        """Comma-separated ``owner/repo`` (or ``owner/*``) allowlist."""
        raw = os.environ.get("CLAMS_GITHUB_ALLOWED_REPOS", "")
        return [item.strip() for item in raw.split(",") if item.strip()]

    # --- api -----------------------------------------------------------------------
    api_host: str = "127.0.0.1"
    api_port: int = 8200
    api_token: str = ""
    spa_dir: str = "./frontend/dist"
    # Public base URL of the Clams UI, advertised by GET /api/v1/config so the
    # SPA (and any external link-out) can build deep links back to itself.
    # Empty = not configured; the API then reports "" rather than guessing.
    # This is a *display* URL only: it is never used to reach a service, and it
    # carries no credentials (never put a token in it).
    claudio_ui_url: str = ""

    # --- executor -------------------------------------------------------------------
    # Naming convention (issue #175): "<agent>.<runner>" — agent N is the
    # Nth claudio-executor agent (1 = the default claudio-executor service),
    # runner n is the Nth runner attached to that agent. A runner feeds
    # exactly one agent; many runners may share one agent (1.1, 1.2, ...).
    # See docs/executors-topology.md.
    executor_id: str = "1.1"
    executor_capacity: int = 1
    heartbeat_interval_s: int = 60
    executor_alive_interval_s: int = 30
    keep_failed_worktree_hours: int = 24
    # on workflow done, merge that workflow's integration ref into the project
    # base branch and push it. Env-only (not runtime-editable: the settings grid
    # renders numbers and text only). A protected base branch rejects the push
    # — that raises an alert and changes nothing.
    merge_to_base_on_done: bool = True
    # after a successful merge-to-base, delete the workflow's task branches on
    # origin whose tips are fully merged into the pushed sha. Unmerged branches
    # (stranded work) are never touched. Env-only, like merge_to_base_on_done.
    cleanup_merged_branches: bool = True
    # what the done-path merge-to-base does when the merge CONFLICTS:
    #   question (default) — alert + a question comment on the workflow's
    #     GitHub issue; the operator answers with
    #     `clams workflow integrate <id> --agent` (agent resolves) or by
    #     resolving manually and re-running plain `integrate`.
    #   auto — skip the asking: immediately create a resolution workflow
    #     whose agent resolves the conflicts and re-lands the work.
    #   alert — legacy behaviour: alert only, nothing else.
    # Env-only, like the two above (CLAMS_MERGE_CONFLICT_POLICY).
    merge_conflict_policy: str = "question"

    # --- workflow context -----------------------------------------------------------
    # per_task: a fresh Claudio session per task (legacy behaviour).
    # per_workflow: one session reused across the tasks of a workflow so the
    # agent keeps its context; needs the workspace to be visible to every slot
    # that can run the workflow (see boot_guard).
    workflow_session_mode: str = "per_task"
    # which context backend the planner consults: claudio | mem0 | graphiti | off
    context_provider: str = "claudio"
    # tokens of workflow context the planner keeps warm for the next task
    context_budget_tokens: int = 24000
    # never ship a request whose serialized context is bigger than this
    context_max_wire_bytes: int = 262144
    # context_events older than this are pruned by the retention sweep
    context_retention_days: int = 30
    # soft session limits: at either mark the planner compacts the session
    session_soft_msgs: int = 60
    session_soft_tokens: int = 40000
    # hard ceiling: above this the session is rebuilt from the checkpoint
    session_max_tokens: int = 120000
    # on retry, reuse the dirty worktree + session instead of starting clean
    retry_keep_dirty: bool = True
    # how long a task waits for its workflow's workspace lock
    workspace_lock_timeout_s: int = 120
    # promote durable facts from a finished workflow into project_memories
    memory_promote: bool = True
    # external memory providers ('' = disabled)
    mem0_url: str = ""
    graphiti_url: str = ""

    # --- planner loop -----------------------------------------------------------------
    planner_cycle_s: float = 5.0
    intake_every_n_cycles: int = 12
    planner_heartbeat_max_age_s: int = 60
    events_batch: int = 100
    events_block_ms: int = 1000
    # stall probe: alert (never kill) when a running task's session evidence
    # shows no progress for this long
    stall_alert_minutes: int = 15
    # frozen past this long -> escalate the stall alert warn -> error (the
    # watchdog keeps renewing; a human decides via the UI)
    stall_escalate_minutes: int = 60

    # --- limits (bounded everything) ----------------------------------------------------
    max_attempts: int = 3
    max_turns: int = 40
    max_replans: int = 3
    max_plan_tasks: int = MAX_PLAN_TASKS
    planning_llm_budget_per_cycle: int = 3
    lease_dispatch_s: int = 600
    lease_running_extend_s: int = 600
    question_expiry_h: int = 24
    outbox_max_attempts: int = 5
    outbox_backoff_base_s: int = 2
    retention_events_days: int = 14
    retention_processed_days: int = 7
    retention_sent_outbox_days: int = 14
    # A configured runner heartbeats every heartbeat_interval_s (60s), so this
    # window only ever removes registry rows for runners that are gone for
    # good (decommissioned or renamed ids).
    retention_executors_idle_days: int = 7

    # --- watchdog ----------------------------------------------------------------------
    watchdog_probe_interval_s: int = 30
    watchdog_healthy_probes_to_resume: int = 3
    oldest_ready_alert_s: int = 300
    min_free_disk_mb: int = 500
    # model server reachability probe (OpenAI-compatible base URL); empty = off
    model_server_url: str = "http://192.168.1.172:8731/v1"
    max_db_size_mb: int = 500
    # session messages fetched per running task for liveness evidence
    evidence_tail_limit: int = 200
    # executor-runner death signal: its beat thread dies with the process, so
    # heartbeat silence beyond this + frozen session evidence = orphaned task
    orphan_silence_s: int = 180

    # --- self-improvement ---------------------------------------------------------
    # When on, a workflow that reaches a terminal state gets exactly one
    # consolidated Claudio request (postmortem + collected feedback) whose
    # answer is stored as improvement proposals. Off by default: it costs an
    # agent run per finished workflow and every proposal needs triage.
    improvements_analysis_enabled: bool = False
    # Request timeout (s) for the improvements analysis calls to the planner
    # agent: the workflow-postmortem analysis and the Analysis button's
    # semantic consolidation pass. A full-backlog consolidation prompt is
    # large and the agent may reason for minutes over it; 120 s was too
    # tight and the pass died in timeout. Editable from the configuration UI.
    improvements_analysis_timeout_s: int = 600

    # --- misc ----------------------------------------------------------------------------
    role: str = "planner"

    @field_validator("role", mode="before")
    @classmethod
    def _norm_role(cls, v: object) -> str:
        v = str(v).lower()
        if v not in ("planner", "executor", "api"):
            raise ValueError(f"role must be planner|executor|api, got {v!r}")
        return v

    @field_validator("workflow_session_mode", mode="before")
    @classmethod
    def _norm_session_mode(cls, v: object) -> str:
        v = str(v).lower()
        if v not in ("per_task", "per_workflow"):
            raise ValueError(
                f"workflow_session_mode must be per_task|per_workflow, got {v!r}")
        return v

    @field_validator("context_provider", mode="before")
    @classmethod
    def _norm_context_provider(cls, v: object) -> str:
        v = str(v).lower()
        if v not in ("claudio", "mem0", "graphiti", "off"):
            raise ValueError(
                f"context_provider must be claudio|mem0|graphiti|off, got {v!r}")
        return v

    # ------------------------------------------------------------------ guards
    def boot_guard(self, role: Optional[str] = None) -> None:
        """Fail fast on impossible/unsafe configuration for this role."""
        role = role or self.role
        if role == "api" and not self.api_token:
            raise ConfigError(
                "CLAMS_API_TOKEN is required for the api role (no unauthenticated "
                "control plane). Set it in .env."
            )
        if role == "planner":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        if self.max_attempts < 1:
            raise ConfigError("max_attempts must be >= 1")
        if not (1 <= self.max_plan_tasks <= MAX_PLAN_TASKS):
            raise ConfigError(
                f"max_plan_tasks must be between 1 and {MAX_PLAN_TASKS}")
        if self.lease_dispatch_s < 10:
            raise ConfigError("lease_dispatch_s must be >= 10")
        if self.lease_running_extend_s < 30:
            raise ConfigError("lease_running_extend_s must be >= 30")
        if self.dlq_max_deliveries < 1:
            raise ConfigError("dlq_max_deliveries must be >= 1")
        # per_workflow sessions are one session (and one workspace) per
        # workflow. If more than one executor slot can run the same workflow at
        # once, every slot must see the same checkout; on non-shared storage the
        # second slot would get a different (empty) workspace for the same
        # session, so refuse to boot instead of corrupting the workflow.
        if (self.workflow_session_mode == "per_workflow"
                and self.executor_capacity > 1
                and not self.shared_storage()):
            raise ConfigError(
                "workflow_session_mode=per_workflow with "
                f"executor_capacity={self.executor_capacity} needs shared "
                f"storage: CLAMS_WORK_ROOT ({self.work_root}) and "
                "CLAMS_CLAUDIO_WORKSPACE_ROOT "
                f"({self.claudio_workspace_root}) must name the same volume, "
                "or set executor_capacity=1."
            )

    def shared_storage(self) -> bool:
        """True when Clams' work root and the agent workspace root name the same
        directory, i.e. one volume mounted into planner and executor
        (docker-compose mounts both at /work). Different roots mean each slot
        gets its own local storage.
        """
        return (Path(self.work_root).expanduser().resolve()
                == Path(self.claudio_workspace_root).expanduser().resolve())

    def db_dir(self) -> Path:
        return Path(self.db_path).parent

    def load_projects_yaml(self) -> dict:
        """Read config/clams.yaml (projects, limits, agents). Missing file = empty."""
        p = Path(self.config_file)
        if not p.exists():
            return {}
        with open(p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            raise ConfigError(f"{self.config_file} must contain a mapping")
        return data


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()


def improvements_analysis_enabled(settings: Optional[Settings] = None) -> bool:
    """Whether terminated workflows get a self-improvement analysis pass.

    Reads :attr:`Settings.improvements_analysis_enabled`, which defaults to
    ``False`` so the capability is dark unless an operator opts in.
    """
    settings = settings or get_settings()
    return bool(getattr(settings, "improvements_analysis_enabled", False))


#: Settings the operator may tune at runtime from the UI (planner-side only;
#: env/infra settings like paths, URLs and tokens require a container
#: restart). name -> {type, min, max, label}. Enforced by the settings_patch
#: command and advertised by GET /api/v1/config so the form is generated
#: from this single source.
EDITABLE_SETTINGS: dict[str, dict] = {
    "max_attempts": {"type": "int", "min": 1, "max": 10,
                     "label": "Task attempts before failure"},
    "max_replans": {"type": "int", "min": 0, "max": 10,
                    "label": "Workflow replans before blocked"},
    "max_turns": {"type": "int", "min": 1, "max": 500,
                  "label": "Agent turns per task (the real work bound)"},
    "max_plan_tasks": {"type": "int", "min": 1, "max": MAX_PLAN_TASKS,
                       "label": "Max tasks per plan"},
    "planning_llm_budget_per_cycle": {"type": "int", "min": 1, "max": 10,
                                      "label": "Planning LLM calls per cycle"},
    "planner_cycle_s": {"type": "float", "min": 1, "max": 300,
                        "label": "Planner cycle (s)"},
    "intake_every_n_cycles": {"type": "int", "min": 1, "max": 720,
                              "label": "GitHub intake every N cycles"},
    "lease_running_extend_s": {"type": "int", "min": 30, "max": 7200,
                               "label": "Lease TTL: watchdog renews from session evidence (s)"},
    "stall_alert_minutes": {"type": "int", "min": 1, "max": 1440,
                            "label": "Stall alert: no session progress (min)"},
    "stall_escalate_minutes": {"type": "int", "min": 5, "max": 1440,
                               "label": "Stall escalation to error (min)"},
    "max_db_size_mb": {"type": "int", "min": 10, "max": 10_000_000,
                       "label": "Alert: max DB+WAL size (MB)"},
    "orphan_silence_s": {"type": "int", "min": 60, "max": 3600,
                         "label": "Orphan requeue: executor beat silence (s)"},
    "model_server_url": {"type": "str",
                         "label": "Model server URL ('' disables probe)"},
    "question_expiry_h": {"type": "int", "min": 1, "max": 720,
                          "label": "Question expiry before blocked (h)"},
    "outbox_max_attempts": {"type": "int", "min": 1, "max": 20,
                            "label": "Outbox delivery attempts"},
    "oldest_ready_alert_s": {"type": "int", "min": 30, "max": 86400,
                             "label": "Alert: oldest ready task age (s)"},
    "min_free_disk_mb": {"type": "int", "min": 50, "max": 10_000_000,
                         "label": "Alert: minimum free disk (MB)"},
    "improvements_analysis_timeout_s": {
        "type": "int", "min": 30, "max": 3600,
        "label": "Improvements analysis timeout (s)"},
}


#: UI grouping for every Settings field (admin TUI, and anything else that
#: needs to render the whole configuration). name -> group label. Must cover
#: every field; enforced by tests/unit/test_config_groups.py.
SETTINGS_GROUPS: dict[str, str] = {
    "data_dir": "paths", "db_path": "paths", "work_root": "paths",
    "config_file": "paths",
    "redis_url": "bus / redis", "stream_tasks": "bus / redis",
    "stream_events": "bus / redis", "stream_dlq": "bus / redis",
    "group_executors": "bus / redis", "group_planner": "bus / redis",
    "msg_max_bytes": "bus / redis", "dlq_max_deliveries": "bus / redis",
    "pause_flag_key": "bus / redis",
    "claudio_planner_url": "claudio agents",
    "claudio_planner_token": "claudio agents",
    "claudio_executor_url": "claudio agents",
    "claudio_executor_token": "claudio agents",
    "claudio_workspace_root": "claudio agents",
    "worktree_uid": "claudio agents", "worktree_gid": "claudio agents",
    "github_token": "github", "github_api_base": "github",
    "github_graphql_base": "github",
    "api_host": "api", "api_port": "api", "api_token": "api",
    "spa_dir": "api", "claudio_ui_url": "api",
    "executor_id": "executor", "executor_capacity": "executor",
    "heartbeat_interval_s": "executor",
    "executor_alive_interval_s": "executor",
    "keep_failed_worktree_hours": "executor",
    "merge_to_base_on_done": "executor",
    "cleanup_merged_branches": "executor",
    "merge_conflict_policy": "executor",
    "planner_cycle_s": "planner loop", "intake_every_n_cycles": "planner loop",
    "planner_heartbeat_max_age_s": "planner loop", "events_batch": "planner loop",
    "events_block_ms": "planner loop", "stall_alert_minutes": "planner loop",
    "stall_escalate_minutes": "planner loop",
    "max_attempts": "limits", "max_turns": "limits", "max_replans": "limits",
    "max_plan_tasks": "limits",
    "planning_llm_budget_per_cycle": "limits", "lease_dispatch_s": "limits",
    "lease_running_extend_s": "limits", "question_expiry_h": "limits",
    "outbox_max_attempts": "limits", "outbox_backoff_base_s": "limits",
    "retention_events_days": "retention", "retention_processed_days": "retention",
    "retention_sent_outbox_days": "retention",
    "retention_executors_idle_days": "retention",
    "watchdog_probe_interval_s": "watchdog",
    "watchdog_healthy_probes_to_resume": "watchdog",
    "oldest_ready_alert_s": "watchdog", "min_free_disk_mb": "watchdog",
    "model_server_url": "watchdog", "max_db_size_mb": "watchdog",
    "evidence_tail_limit": "watchdog", "orphan_silence_s": "watchdog",
    "workflow_session_mode": "workflow context",
    "context_provider": "workflow context",
    "context_budget_tokens": "workflow context",
    "context_max_wire_bytes": "workflow context",
    "session_soft_msgs": "workflow context",
    "session_soft_tokens": "workflow context",
    "session_max_tokens": "workflow context",
    "memory_promote": "workflow context",
    "mem0_url": "workflow context", "graphiti_url": "workflow context",
    "context_retention_days": "retention",
    "retry_keep_dirty": "executor", "workspace_lock_timeout_s": "executor",
    "improvements_analysis_enabled": "planner loop",
    "improvements_analysis_timeout_s": "planner loop",
    "role": "misc",
}


def is_secret_field(name: str) -> bool:
    """True for settings whose value must never be echoed to a screen/log."""
    return any(part in name for part in ("token", "secret", "password"))


def coerce_setting(name: str, value):
    """Validate + coerce one editable setting. Raises ValueError."""
    spec = EDITABLE_SETTINGS.get(name)
    if spec is None:
        raise ValueError(f"setting {name!r} is not editable at runtime")
    if spec["type"] == "int":
        v = int(value)
    elif spec["type"] == "float":
        v = float(value)
    elif spec["type"] == "str":
        return str(value)
    else:
        raise ValueError(f"unknown type {spec['type']}")
    if not (spec["min"] <= v <= spec["max"]):
        raise ValueError(f"{name}={v} outside [{spec['min']}, {spec['max']}]")
    return v
