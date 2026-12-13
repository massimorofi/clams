"""The Claudio Telegram channel — Clams' side of the operator chat.

Per ``telegram-claudio-spec.md`` the Telegram transport, polling,
authorization, session routing and delivery all live in the separate
``claudio-gateway`` service; Clams never talks to Telegram itself. This
module is the thin Clams-side connector that:

* exposes the configuration the spec requires — credentials for reaching
  the claudio-gateway service and the least-privilege read-only Clams API
  credential the Claudio Planner grounds operational answers in
  (*credentials*); the chat/sender allowlists and the question target chat
  (*targets*); the poll/health cadence and the degradation bound
  (*monitoring*); and the question-push / answer behavior
  (*question-answering*);
* monitors the connection to the service (:meth:`
  ClaudioTelegramChannel.health`, :meth:`ClaudioTelegramChannel.run_once`);
* pushes open executor questions to the service so an operator can answer
  them from the Telegram chat (:meth:`
  ClaudioTelegramChannel.push_open_questions`), rendering each question's
  text with its answer options as numbered choices plus matching inline
  keyboard buttons (:func:`format_question_text`,
  :func:`question_reply_markup`);
* turns an operator reply in the question chat back into an answer for the
  pending question (:meth:`ClaudioTelegramChannel.handle_inbound` with a
  ``conn``): a reply matching an option — by number or by option text — is
  queued and confirmed in the chat so the workflow resumes; a reply that
  matches no option is rejected with guidance and leaves the question
  pending (:func:`match_question_option`);
* queues operator answers through the sanctioned command-intake path —
  ``INSERT INTO commands`` via :mod:`clams.db.repo_commands`, applied by
  the planner — never a direct domain-table write. This preserves Clams'
  invariant that the planner is the sole domain-state writer;
* intercepts operator slash commands *before* the planner agent
  (:meth:`ClaudioTelegramChannel.handle_inbound`): a recognized command
  (``/status``, ``/tasks``, ``/workflows``, ``/logs``) maps to a fixed
  ``clamsctl`` argv executed directly — the LLM is never invoked — and its
  output is returned to the chat; ``/help`` and unknown slash commands are
  answered with the command list; free text flows to the planner unchanged.

Every field maps to an env var ``CLAMS_CLAUDIO_TELEGRAM_<FIELD_UPPER>``.
Like the deleted bespoke channel's settings this is a deliberately
*separate* settings surface from ``clams.config.Settings``: the connector
may run in its own process, and keeping its keys out of the core
``Settings`` preserves the ``.env.example`` parity contract
(tests/unit/test_env_parity.py), which this module may not touch.

Secrets (``adapter_token``, ``clams_api_token``) must never be echoed to
logs or serialization — use :meth:`ClaudioTelegramSettings.redacted` for
anything printable. Boot-guard errors name the missing variable only,
never its value.

Importing this module registers :data:`CHANNEL` in the channel registry
(:mod:`clams.channels`); the CLI subcommand ``clams claudio-telegram`` is
the startup wiring that runs it.
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Callable, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import register_channel

log = logging.getLogger("clams.channels.claudio_telegram")

#: Stable registry name of this channel (also the CLI subcommand name).
CHANNEL_NAME = "claudio-telegram"

#: Telegram hard limit for a single message, in characters.
TELEGRAM_MAX_MESSAGE_LENGTH = 4096

#: settings whose values must never appear in logs / dumps
SECRET_FIELDS = ("adapter_token", "clams_api_token")

#: supervisor exit codes (mirrors the deleted bespoke channel's contract)
EXIT_OK = 0
EXIT_CONFIG = 2


def _parse_id_list(raw: str) -> set[int]:
    """Parse a comma-separated list of numeric ids; blanks are ignored."""
    out: set[int] = set()
    for item in raw.split(","):
        item = item.strip()
        if item:
            out.add(int(item))
    return out


class ClaudioTelegramConfigError(Exception):
    pass


class ClaudioTelegramSettings(BaseSettings):
    """Configuration for the Claudio Telegram channel.

    Read from the environment with prefix ``CLAMS_CLAUDIO_TELEGRAM_``.
    Defaults are safe: the channel is disabled, deny-by-default on access,
    and every secret is empty (never checked in).
    """

    model_config = SettingsConfigDict(
        env_prefix="CLAMS_CLAUDIO_TELEGRAM_", env_file=".env",
        env_file_encoding="utf-8", extra="ignore",
    )

    # --- master switch -----------------------------------------------------
    enabled: bool = False

    # --- credentials ---------------------------------------------------------
    #: base URL of the claudio-gateway service (the Claudio Telegram adapter)
    adapter_url: str = ""
    #: bearer token Clams uses to reach that service. Never log it.
    adapter_token: str = ""
    #: Clams API base the Claudio Planner grounds operational answers in
    clams_api_url: str = ""
    #: least-privilege *read-only* Clams API credential handed to the
    #: planner skill. The spec requires this boundary be real, not just a
    #: prompt instruction — this token must not be able to call mutations.
    clams_api_token: str = ""

    # --- targets ---------------------------------------------------------------
    #: comma-separated numeric chat ids allowed to talk to Clams. Empty
    #: means the ``deny_unlisted`` policy decides.
    allowed_chat_ids: str = ""
    #: per-sender allowlist; even inside an allowlisted group a sender must
    #: be individually listed (spec: deny by default).
    allowed_user_ids: str = ""
    #: secure default: with an empty allowlist nothing is admitted.
    deny_unlisted: bool = True
    #: chat that receives executor-question pushes. ``0`` = not configured.
    question_chat_id: int = 0

    # --- monitoring ------------------------------------------------------------
    monitor_enabled: bool = True
    #: seconds between poll+deliver cycles of the connector loop
    poll_interval_s: int = 5
    #: seconds between health probes of the claudio-gateway service
    health_interval_s: int = 30
    #: consecutive transport failures after which the connector degrades
    max_consecutive_errors: int = 5

    # --- question-answering ------------------------------------------------------
    #: push open executor questions to the operator chat
    question_push_enabled: bool = True
    #: accept an operator answer only while the question is still open and
    #: younger than this (seconds); stale answers create no command
    answer_expiry_s: int = 86400
    #: mutations require an explicit operator confirmation in-chat first
    confirm_required: bool = True
    #: answers longer than this are rejected rather than truncated
    max_answer_length: int = TELEGRAM_MAX_MESSAGE_LENGTH

    @field_validator("poll_interval_s", "health_interval_s", mode="before")
    @classmethod
    def _check_intervals(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 1:
            raise ValueError(f"interval must be >= 1, got {v}")
        return v

    @field_validator("max_consecutive_errors", mode="before")
    @classmethod
    def _check_consec(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 1:
            raise ValueError(f"max_consecutive_errors must be >= 1, got {v}")
        return v

    @field_validator("question_chat_id", mode="before")
    @classmethod
    def _check_question_chat(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 0:
            raise ValueError(f"question_chat_id must be >= 0, got {v}")
        return v

    @field_validator("answer_expiry_s", mode="before")
    @classmethod
    def _check_expiry(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if v < 1:
            raise ValueError(f"answer_expiry_s must be >= 1, got {v}")
        return v

    @field_validator("max_answer_length", mode="before")
    @classmethod
    def _check_answer_len(cls, v: object) -> int:
        v = int(v)  # type: ignore[arg-type]
        if not (1 <= v <= TELEGRAM_MAX_MESSAGE_LENGTH):
            raise ValueError(
                "max_answer_length must be between 1 and "
                f"{TELEGRAM_MAX_MESSAGE_LENGTH}, got {v}")
        return v

    # ------------------------------------------------------------------ helpers
    def allowed_chats(self) -> set[int]:
        """Parsed chat allowlist from ``allowed_chat_ids``."""
        return _parse_id_list(self.allowed_chat_ids)

    def allowed_users(self) -> set[int]:
        """Parsed sender allowlist from ``allowed_user_ids``."""
        return _parse_id_list(self.allowed_user_ids)

    def is_allowed(self, chat_id: int, user_id: Optional[int] = None) -> bool:
        """Admission policy for one inbound (chat, sender) pair.

        Deny by default: the chat must be allowlisted (or the allowlist be
        empty with ``deny_unlisted`` off) *and*, when a sender is given and
        a sender allowlist is configured, the sender must be listed too —
        even inside an allowlisted group.
        """
        chats = self.allowed_chats()
        if chats:
            if chat_id not in chats:
                return False
        elif self.deny_unlisted:
            return False
        if user_id is not None:
            users = self.allowed_users()
            if users and user_id not in users:
                return False
        return True

    def redacted(self) -> dict[str, Any]:
        """Printable view: secrets replaced by a fixed marker, never echoed."""
        data = self.model_dump()
        for name in SECRET_FIELDS:
            if data.get(name):
                data[name] = "***"
        return data

    # ------------------------------------------------------------------ guards
    def boot_guard(self) -> None:
        """Fail fast when the channel is enabled but unusable.

        Error messages name the missing/invalid variable only — never a
        secret value.
        """
        if not self.enabled:
            return
        url = self.adapter_url.strip()
        if not url:
            raise ClaudioTelegramConfigError(
                "CLAMS_CLAUDIO_TELEGRAM_ADAPTER_URL is required when the "
                "channel is enabled (base URL of the claudio-gateway "
                "service).")
        if not url.startswith(("http://", "https://")):
            raise ClaudioTelegramConfigError(
                "CLAMS_CLAUDIO_TELEGRAM_ADAPTER_URL must start with http:// "
                f"or https://, got {url!r}.")
        if not self.adapter_token.strip():
            raise ClaudioTelegramConfigError(
                "CLAMS_CLAUDIO_TELEGRAM_ADAPTER_TOKEN is required when the "
                "channel is enabled (bearer token for the claudio-gateway "
                "service).")
        if self.question_push_enabled and self.question_chat_id <= 0:
            raise ClaudioTelegramConfigError(
                "CLAMS_CLAUDIO_TELEGRAM_QUESTION_CHAT_ID must be a positive "
                "chat id when question push is enabled.")
        try:
            self.allowed_chats()
        except ValueError:
            raise ClaudioTelegramConfigError(
                "CLAMS_CLAUDIO_TELEGRAM_ALLOWED_CHAT_IDS must be a "
                "comma-separated list of numeric chat ids.") from None
        try:
            self.allowed_users()
        except ValueError:
            raise ClaudioTelegramConfigError(
                "CLAMS_CLAUDIO_TELEGRAM_ALLOWED_USER_IDS must be a "
                "comma-separated list of numeric user ids.") from None


@lru_cache(maxsize=1)
def get_claudio_telegram_settings() -> ClaudioTelegramSettings:
    return ClaudioTelegramSettings()


def reset_claudio_telegram_settings_cache() -> None:
    get_claudio_telegram_settings.cache_clear()


def is_secret_field(name: str) -> bool:
    """True for settings whose value must never be logged."""
    return name in SECRET_FIELDS


# ------------------------------------------------------------- slash commands
#: Recognized in-chat slash commands and the fixed ``clamsctl`` argv each maps
#: to. This table *is* the allowlist: message text never reaches argv, so no
#: free-form input can influence what is executed. Commands outside the table
#: are answered with :func:`command_help_text`, never forwarded to the planner.
#:
#: Every second argv word must be a subcommand the repo-root ``clamsctl``
#: script actually implements (its ``case`` labels) — clamsctl is outside this
#: module's writable scope, so the mapping adapts to the CLI, never the
#: reverse. ``clamsctl`` has no ``tasks``/``workflows`` subcommands; the
#: task/workflow views come from the two read-only reports that do exist:
#: ``monitor`` (ready backlog, running/dispatched tasks, gate failures) and
#: ``status`` (container health plus the planner snapshot with workflow and
#: task counts by status). The contract is pinned by
#: tests/unit/test_telegram_slash_commands.py against the real script.
SLASH_COMMANDS: dict[str, tuple[str, ...]] = {
    "/status": ("clamsctl", "status"),
    "/tasks": ("clamsctl", "monitor"),
    "/workflows": ("clamsctl", "status"),
    "/logs": ("clamsctl", "logs"),
}

#: One-line descriptions for the in-chat help list (every
#: :data:`SLASH_COMMANDS` key plus ``/help`` itself). ``command_help_text``
#: appends the actual clamsctl subcommand run, so the help never advertises
#: a command that does not exist.
SLASH_COMMAND_HELP = {
    "/status": "container + planner status",
    "/tasks": "task backlog and running/dispatched tasks",
    "/workflows": "workflow counts by status",
    "/logs": "recent service logs",
    "/help": "show this command list",
}

#: Wall-clock budget for one clamsctl run before the child is killed.
COMMAND_TIMEOUT_S = 30.0

#: Raw command output is capped at this many bytes before formatting; the
#: reply is separately bounded to :data:`TELEGRAM_MAX_MESSAGE_LENGTH` chars.
COMMAND_MAX_OUTPUT_BYTES = 65536


def command_help_text() -> str:
    """The command list returned for ``/help`` and unknown slash commands."""
    lines = ["Available commands:"]
    for name in list(SLASH_COMMANDS) + ["/help"]:
        argv = SLASH_COMMANDS.get(name)
        suffix = f" (clamsctl {argv[1]})" if argv else ""
        lines.append(f"{name} — {SLASH_COMMAND_HELP[name]}{suffix}")
    return "\n".join(lines)


#: A Telegram command word: ``/`` + letters/digits/underscore, optionally
#: followed by an ``@botname`` mention (how bots receive commands in groups).
_SLASH_COMMAND_RE = re.compile(r"^/([a-z0-9_]+)(?:@[a-z0-9_]+)?")


def parse_slash_command(text: Optional[str]):
    """Classify one inbound message as a slash command or free text.

    Returns ``None`` when the message is not a slash command (it must flow
    to the planner unchanged). Otherwise returns ``(name, argv)`` where
    ``name`` is the normalized command word (leading ``/word`` extracted
    Telegram-style — lower-cased, ``@botname`` mention suffix stripped —
    so trailing argument text can never steer it) and ``argv`` is the
    fixed clamsctl argv from :data:`SLASH_COMMANDS`, or ``None`` for
    ``/help`` and for commands outside the table. A message that starts
    with ``/`` but carries no command word parses as ``("/", None)``.
    """
    stripped = (text or "").strip().lower()
    if not stripped.startswith("/"):
        return None
    match = _SLASH_COMMAND_RE.match(stripped)
    if match is None:
        return ("/", None)
    name = "/" + match.group(1)
    if name == "/help":
        return ("/help", None)
    return (name, SLASH_COMMANDS.get(name))


def run_clamsctl_command(argv, *, timeout: float = COMMAND_TIMEOUT_S,
                         max_output_bytes: int = COMMAND_MAX_OUTPUT_BYTES) -> dict:
    """Execute one fixed clamsctl argv directly — no shell, bounded output.

    Mirrors the sanctioned ops-runner contract (:mod:`clams.ops_runner`):
    argv always comes from the fixed :data:`SLASH_COMMANDS` table, the
    process is launched with ``shell=False``, output is capped and
    secret-redacted, and the child is killed past ``timeout``. Returns
    ``{"output": str, "exit_code": Optional[int]}`` and never raises.
    """
    import subprocess

    from ..ops_runner import redact_secrets
    note = ""
    exit_code: Optional[int]
    try:
        proc = subprocess.run(
            list(argv), shell=False,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, timeout=timeout)
        raw = (proc.stdout or b"")[:max_output_bytes]
        exit_code = proc.returncode
    except subprocess.TimeoutExpired as exc:
        raw = (exc.output or b"")[:max_output_bytes]
        exit_code = None
        note = f"[command timed out after {timeout:g}s]\n"
    except FileNotFoundError:
        return {"output": f"program not found: {argv[0]}", "exit_code": None}
    except OSError as exc:
        return {"output": f"could not run command: {exc.strerror or exc}",
                "exit_code": None}
    return {"output": note + redact_secrets(
        raw.decode("utf-8", "replace")), "exit_code": exit_code}


def _format_command_reply(result: dict) -> str:
    """Render one runner result as a chat reply, bounded to the Telegram limit."""
    output = ((result.get("output") or "").strip()) or "(no output)"
    exit_code = result.get("exit_code")
    if exit_code not in (None, 0):
        output = f"{output}\n[exit {exit_code}]"
    if len(output) > TELEGRAM_MAX_MESSAGE_LENGTH:
        output = output[:TELEGRAM_MAX_MESSAGE_LENGTH - 1] + "…"
    return output


# ---------------------------------------------------------- question replies
def format_question_text(question: str, options: list[str], *,
                         question_id: Optional[int] = None,
                         task_id: Optional[str] = None,
                         attempt: Optional[int] = None) -> str:
    """Render one open question for the chat: the question text followed by
    its answer options as numbered choices and the reply instruction.

    The question text and every option appear verbatim, so the pushed message
    alone tells the operator what is asked and what they may answer.
    """
    ident: list[str] = []
    if question_id is not None:
        ident.append(f"#{question_id}")
    if task_id:
        ident.append(f"task {task_id}")
    if attempt is not None:
        ident.append(f"attempt {attempt}")
    header = f"Question ({', '.join(ident)})" if ident else "Question"
    lines = [header, "", (question or "").strip()]
    if options:
        lines.append("")
        lines.extend(f"{i}. {opt}" for i, opt in enumerate(options, 1))
        lines.append("")
        lines.append(f"Reply with the number (1-{len(options)}) or the "
                     "exact option text.")
    else:
        lines.append("")
        lines.append("Reply with your answer.")
    return "\n".join(lines)


def question_reply_markup(options: list[str]) -> Optional[dict[str, Any]]:
    """Inline keyboard for a pushed question: one button per option, each
    labeled with its number. ``None`` when the question has no options."""
    if not options:
        return None
    return {"inline_keyboard": [[{"text": f"{i}. {opt}"}]
                                for i, opt in enumerate(options, 1)]}


def match_question_option(text: Optional[str],
                          options: list[str]) -> Optional[str]:
    """Resolve one chat reply against a question's answer options.

    A bare number selects the option at that position (1-based); otherwise
    the reply must equal an option's text (case-insensitive, surrounding
    whitespace ignored). Returns the matched option verbatim, or ``None``
    when the reply matches no option (including an out-of-range number).
    """
    t = (text or "").strip()
    if not t or not options:
        return None
    if t.isdigit():
        n = int(t)
        return options[n - 1] if 1 <= n <= len(options) else None
    low = t.lower()
    for opt in options:
        if str(opt).strip().lower() == low:
            return opt
    return None


def _parse_options(raw: Any) -> list[str]:
    """Options column is JSON text; corrupt values degrade to no options."""
    try:
        return json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return []


class ClaudioTelegramChannel:
    """Clams' connector to the Claudio Telegram channel.

    All runtime seams (the HTTP client, the clock, the sleeper, the command
    runner, the planner forwarder and the delivery callback) are injectable
    so the connector is testable offline; nothing here opens a network
    connection at import or construction time.
    """

    name = CHANNEL_NAME

    def __init__(self,
                 settings: Optional[ClaudioTelegramSettings] = None,
                 *,
                 client: Any = None,
                 clock: Callable[[], float] = time.time,
                 command_runner: Optional[Callable[[tuple], dict]] = None,
                 planner: Optional[Callable[[str], Any]] = None,
                 deliver: Optional[Callable[[Optional[int], str], Any]] = None,
                 ) -> None:
        self._settings = settings
        self._client = client
        self._clock = clock
        self._command_runner = command_runner
        self._planner = planner
        self._deliver = deliver
        self.consecutive_errors = 0

    @property
    def settings(self) -> ClaudioTelegramSettings:
        return self._settings if self._settings is not None \
            else get_claudio_telegram_settings()

    @classmethod
    def from_settings(cls,
                      settings: Optional[ClaudioTelegramSettings] = None,
                      **kw: Any) -> "ClaudioTelegramChannel":
        return cls(settings or get_claudio_telegram_settings(), **kw)

    # ------------------------------------------------------------------ surface
    def describe(self) -> dict[str, Any]:
        """Redacted, printable description of the channel and its config."""
        s = self.settings
        return {
            "name": self.name,
            "enabled": s.enabled,
            "credentials": {
                "adapter_url": s.adapter_url,
                "adapter_token": "***" if s.adapter_token else "",
                "clams_api_url": s.clams_api_url,
                "clams_api_token": "***" if s.clams_api_token else "",
            },
            "targets": {
                "allowed_chat_ids": sorted(s.allowed_chats()),
                "allowed_user_ids": sorted(s.allowed_users()),
                "deny_unlisted": s.deny_unlisted,
                "question_chat_id": s.question_chat_id,
            },
            "monitoring": {
                "monitor_enabled": s.monitor_enabled,
                "poll_interval_s": s.poll_interval_s,
                "health_interval_s": s.health_interval_s,
                "max_consecutive_errors": s.max_consecutive_errors,
            },
            "question_answering": {
                "question_push_enabled": s.question_push_enabled,
                "answer_expiry_s": s.answer_expiry_s,
                "confirm_required": s.confirm_required,
                "max_answer_length": s.max_answer_length,
            },
        }

    # ------------------------------------------------------------------ http
    def _http(self):
        """Lazily build the HTTP client toward the claudio-gateway service."""
        if self._client is None:
            import httpx
            s = self.settings
            self._client = httpx.Client(
                base_url=s.adapter_url.rstrip("/"),
                headers={"Authorization": f"Bearer {s.adapter_token}"},
                timeout=10.0)
        return self._client

    def health(self) -> dict[str, Any]:
        """Probe the claudio-gateway service; degrade after too many faults."""
        try:
            resp = self._http().get("/healthz")
            ok = resp.status_code == 200
        except Exception as exc:  # transport fault, not a config error
            self.consecutive_errors += 1
            return {"ok": False, "error": type(exc).__name__,
                    "degraded": self.consecutive_errors
                    >= self.settings.max_consecutive_errors}
        if ok:
            self.consecutive_errors = 0
        else:
            self.consecutive_errors += 1
        return {"ok": ok, "status_code": getattr(resp, "status_code", 0),
                "degraded": self.consecutive_errors
                >= self.settings.max_consecutive_errors}

    # ---------------------------------------------------------- question flows
    def push_open_questions(self, conn) -> list[dict[str, Any]]:
        """Push each open executor question to the operator chat.

        Read-only against Clams state; the outbound POST is at-least-once
        (an ambiguous send may duplicate — never described as exactly-once).
        Returns one receipt per pushed question.
        """
        from ..db import repo_questions
        s = self.settings
        if not (s.question_push_enabled and s.question_chat_id > 0):
            return []
        receipts: list[dict[str, Any]] = []
        for row in repo_questions.list_open(conn):
            options = _parse_options(row["options"])
            payload = {
                "chat_id": s.question_chat_id,
                "question_id": row["question_id"],
                "task_id": row["task_id"],
                "question": row["question"],
                "options": options,
                # rendered chat message: question text + numbered choices
                "text": format_question_text(
                    row["question"], options,
                    question_id=row["question_id"],
                    task_id=row["task_id"], attempt=row["attempt"]),
                # and the same options as inline keyboard buttons
                "reply_markup": question_reply_markup(options),
            }
            resp = self._http().post("/notify/question", json=payload)
            resp.raise_for_status()
            receipts.append({"question_id": row["question_id"],
                             "delivered": True})
        return receipts

    def queue_answer(self, conn, question_id: int, answer_text: str, *,
                     issued_by: str = CHANNEL_NAME,
                     idempotency_key: Optional[str] = None) -> dict[str, Any]:
        """Queue an operator answer through the sanctioned command path.

        The question must still be open and within ``answer_expiry_s``;
        stale/invalid answers create no command. A retried confirmation
        carrying the same ``idempotency_key`` never creates a duplicate
        command. The planner — the sole domain-state writer — applies it.
        """
        from ..db import repo_commands
        s = self.settings
        answer_text = (answer_text or "").strip()
        if not answer_text:
            return {"status": "rejected",
                    "reason": "answer text must not be empty"}
        if len(answer_text) > s.max_answer_length:
            return {"status": "rejected",
                    "reason": f"answer exceeds {s.max_answer_length} chars"}
        q = conn.execute(
            "SELECT * FROM questions WHERE question_id=?",
            (question_id,)).fetchone()
        if q is None:
            return {"status": "rejected",
                    "reason": f"unknown question {question_id}"}
        if q["status"] != "open":
            # Race-safe: the question may have been answered/expired/cancelled
            # elsewhere (e.g. the UI) between listing and answering.
            return {"status": "rejected",
                    "reason": f"question {question_id} already {q['status']}"}
        if not self._within_answer_window(q):
            return {"status": "rejected",
                    "reason": f"question {question_id} is too old to answer"}
        try:
            options = json.loads(q["options"]) if q["options"] else []
        except (ValueError, TypeError):
            options = []
        answer = answer_text
        if answer_text.isdigit() and options:
            n = int(answer_text)
            if 1 <= n <= len(options):
                answer = options[n - 1]
            else:
                return {"status": "rejected",
                        "reason": f"question {question_id} has "
                                  f"{len(options)} option(s); choose "
                                  f"1-{len(options)} or answer in free text"}
        if idempotency_key:
            dup = conn.execute(
                "SELECT command_id FROM commands WHERE kind='answer' "
                "AND status='new' "
                "AND json_extract(payload, '$.idempotency_key') = ?",
                (idempotency_key,)).fetchone()
            if dup is not None:
                return {"status": "duplicate",
                        "command_id": dup["command_id"]}
        payload: dict[str, Any] = {"question_id": question_id,
                                   "answer": answer}
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        cid = repo_commands.insert_command(
            conn, "answer", payload, issued_by, target=str(question_id))
        conn.commit()
        return {"status": "queued", "command_id": cid}

    def _within_answer_window(self, q) -> bool:
        asked_at = q["asked_at"] if "asked_at" in q.keys() else None
        if not asked_at:
            return True
        try:
            dt = datetime.strptime(str(asked_at), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return True
        age = self._clock() - dt.replace(tzinfo=timezone.utc).timestamp()
        return age <= self.settings.answer_expiry_s

    def _question_reply(self, conn, text: str,
                        chat_id: Optional[int]) -> Optional[dict[str, Any]]:
        """Interpret a free-text reply in the question chat as an answer.

        Only applies while question push is configured and ``chat_id`` is the
        question chat with at least one open question: the most recent open
        question is the one being answered. A reply matching an option (by
        number or exact option text) is queued through the sanctioned
        command-intake path and confirmed in the chat, so the planner resumes
        the workflow; a reply matching no option is rejected with guidance
        and leaves the question open. Returns ``None`` when the message is
        not a question-answer context (wrong chat, push disabled, no open
        question, or empty text on a free-text question), so it flows to the
        planner unchanged.
        """
        from ..db import repo_questions
        s = self.settings
        if not (s.question_push_enabled and s.question_chat_id > 0):
            return None
        if chat_id is None or chat_id != s.question_chat_id:
            return None
        rows = repo_questions.list_open(conn)
        if not rows:
            return None
        row = rows[-1]  # most recent open question
        qid = row["question_id"]
        options = _parse_options(row["options"])
        if options:
            matched = match_question_option(text, options)
            if matched is None:
                reply = (
                    f"I could not match that to an option for question "
                    f"#{qid}. Valid options:\n"
                    + "\n".join(f"{i}. {opt}"
                                for i, opt in enumerate(options, 1))
                    + f"\n\nReply with the number (1-{len(options)}) or the "
                      "exact option text.")
                self._deliver_reply(chat_id, reply)
                return {"routed": "question_unmatched", "command": None,
                        "argv": None, "reply": reply, "exit_code": None,
                        "question_id": qid}
            answer_text = matched
        else:
            answer_text = (text or "").strip()
            if not answer_text:
                return None
        res = self.queue_answer(
            conn, qid, answer_text,
            issued_by=f"{CHANNEL_NAME}:chat:{chat_id}")
        if res["status"] in ("queued", "duplicate"):
            reply = (f"Answer recorded for question #{qid}: {answer_text}. "
                     "The workflow will resume.")
            self._deliver_reply(chat_id, reply)
            return {"routed": "question_answered", "command": None,
                    "argv": None, "reply": reply, "exit_code": None,
                    "question_id": qid, "answer": answer_text,
                    "command_id": res.get("command_id")}
        reply = (f"Could not record your answer for question #{qid}: "
                 f"{res.get('reason', 'rejected')}")
        self._deliver_reply(chat_id, reply)
        return {"routed": "question_rejected", "command": None, "argv": None,
                "reply": reply, "exit_code": None, "question_id": qid}

    # ------------------------------------------------------- inbound routing
    def handle_inbound(self, text: str, *, chat_id: Optional[int] = None,
                       user_id: Optional[int] = None,
                       conn=None) -> dict[str, Any]:
        """Route one inbound operator message, intercepting slash commands.

        This is the fast path that runs *before* the planner agent:

        * a recognized slash command (:data:`SLASH_COMMANDS`: ``/status``,
          ``/tasks``, ``/workflows``, ``/logs``) executes its fixed
          clamsctl argv directly — the LLM is never invoked — and the
          captured output is returned to the chat;
        * ``/help`` and unknown slash commands are answered with the
          command list;
        * when ``conn`` is given and an executor question is open, a reply
          in the question chat is treated as an answer attempt: matching
          an option (by number or option text) queues the answer through
          the sanctioned command-intake path and confirms it in the chat
          so the planner resumes the workflow; a reply matching no option
          is rejected with guidance and leaves the question pending;
        * anything else is forwarded to the planner unchanged.

        When ``chat_id`` is given the message must first pass the channel's
        deny-by-default admission (:meth:`
        ClaudioTelegramSettings.is_allowed`) — the gateway authorizes
        upstream, this is the connector's own second layer. Returns the
        routing decision ``{routed, command, argv, reply, exit_code}``
        where ``routed`` is one of ``command``, ``help``,
        ``unknown_command``, ``question_answered``, ``question_rejected``,
        ``question_unmatched``, ``planner`` or ``denied``.
        """
        if chat_id is not None and not self.settings.is_allowed(chat_id,
                                                                user_id):
            log.warning("claudio-telegram: inbound from unlisted chat %s "
                        "dropped", chat_id)
            return {"routed": "denied", "command": None, "argv": None,
                    "reply": None, "exit_code": None}
        parsed = parse_slash_command(text)
        if parsed is None:
            if conn is not None:
                outcome = self._question_reply(conn, text, chat_id)
                if outcome is not None:
                    return outcome
            # free text: unchanged pass-through to the planner agent
            if self._planner is not None:
                self._planner(text)
            return {"routed": "planner", "command": None, "argv": None,
                    "reply": None, "exit_code": None}
        name, argv = parsed
        if argv is None:
            # /help and unknown slash commands both get the command list
            reply = command_help_text()
            self._deliver_reply(chat_id, reply)
            kind = "help" if name == "/help" else "unknown_command"
            return {"routed": kind, "command": name, "argv": None,
                    "reply": reply, "exit_code": None}
        runner = self._command_runner or run_clamsctl_command
        result = runner(argv)
        reply = _format_command_reply(result)
        self._deliver_reply(chat_id, reply)
        return {"routed": "command", "command": name, "argv": argv,
                "reply": reply, "exit_code": result.get("exit_code")}

    def _deliver_reply(self, chat_id: Optional[int], text: str) -> None:
        """Return a command reply to the chat (delivery seam is injectable)."""
        if self._deliver is not None:
            self._deliver(chat_id, text)
        elif chat_id:
            resp = self._http().post("/notify/message",
                                      json={"chat_id": chat_id, "text": text})
            resp.raise_for_status()

    # ------------------------------------------------------------------ loop
    def run_once(self, conn=None) -> dict[str, Any]:
        """One monitoring cycle: health probe + question push."""
        report: dict[str, Any] = {"channel": self.name,
                                  "health": self.health()}
        if conn is not None:
            report["questions_pushed"] = self.push_open_questions(conn)
        return report

    def main(self, argv: Optional[list[str]] = None, *,
             sleep: Callable[[float], None] = time.sleep) -> int:
        """Supervisor entry for ``clams claudio-telegram``.

        * disabled -> exit 0, nothing touched;
        * config error (boot guard) -> exit 2, operator must fix the env;
        * otherwise loop health probes + question pushes until SIGTERM.
        """
        import argparse
        parser = argparse.ArgumentParser(prog="clams claudio-telegram")
        parser.add_argument("--once", action="store_true",
                            help="run one cycle and exit (healthcheck)")
        args = parser.parse_args(argv or [])

        s = self.settings
        try:
            s.boot_guard()
        except ClaudioTelegramConfigError as exc:
            log.error("claudio-telegram config error: %s", exc)
            return EXIT_CONFIG
        if not s.enabled:
            log.info("claudio-telegram channel disabled; nothing to do")
            return EXIT_OK

        stop = {"now": False}

        def _handle(signum, frame):  # pragma: no cover - signal path
            stop["now"] = True

        signal.signal(signal.SIGTERM, _handle)
        signal.signal(signal.SIGINT, _handle)

        conn = self._connect_db()
        try:
            while not stop["now"]:
                report = self.run_once(conn)
                log.info("claudio-telegram cycle: %s", report["health"])
                if args.once:
                    break
                sleep(s.poll_interval_s)
        finally:
            conn.close()
        return EXIT_OK

    @staticmethod
    def _connect_db():
        """Open Clams' SQLite (read for questions, command-intake writes)."""
        from ..config import Settings
        from ..db import connect
        return connect(Settings().db_path)


#: The default connector instance, registered at import time so the channel
#: is discoverable through :mod:`clams.channels` as soon as this module is
#: imported (which is what the CLI startup wiring does).
CHANNEL = register_channel(ClaudioTelegramChannel())
