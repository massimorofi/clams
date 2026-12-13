"""Telegram slash-command interception — the zero-LLM fast path.

Acceptance surface pinned here:
* a ``/status`` message executes ``clamsctl status`` directly and its
  output is returned to the chat with the planner/LLM never invoked;
* ``/help`` lists the available commands;
* an unknown slash command (``/foo``) is answered with the command help
  list and never reaches the planner;
* a plain non-slash message is still routed to the planner unchanged;
* every clamsctl subcommand the map references appears in clamsctl's own
  help output.

Offline by construction: the command runner, the planner forwarder and
the delivery callback are injectable seams. The two tests that exercise
the real runner use a trivial ``python3`` argv (and a guaranteed-missing
program), never clamsctl or Docker. The two clamsctl contract tests
verify every mapped subcommand exists: one *reads* the repo-root
``clamsctl`` script's ``case`` labels, the other runs the script's
usage/help branch (no Docker needed) and greps its output.
"""
from __future__ import annotations

import pathlib
import re
import subprocess

from clams.channels.claudio_telegram import (
    SLASH_COMMANDS,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    ClaudioTelegramChannel,
    ClaudioTelegramSettings,
    command_help_text,
    parse_slash_command,
    run_clamsctl_command,
)


class _Recorder:
    """Stands in for one injectable seam and records every call."""

    def __init__(self, result=None):
        self.calls: list[tuple] = []
        self._result = result

    def __call__(self, *args):
        self.calls.append(args)
        return self._result


def _channel(*, runner=None, planner=None, deliver=None, allowed_chats="12"):
    settings = ClaudioTelegramSettings(_env_file=None,
                                       allowed_chat_ids=allowed_chats)
    return ClaudioTelegramChannel(settings, command_runner=runner,
                                  planner=planner, deliver=deliver)


# ------------------------------------------------------- acceptance criteria
def test_telegram_status_command_executes_clamsctl_and_replies_without_planner():
    """(a) '/status' runs clamsctl status, output returns to the chat,
    and the planner/LLM is never invoked."""
    runner = _Recorder({"output": "[+] clams status 3/3 healthy",
                        "exit_code": 0})
    planner = _Recorder()
    deliver = _Recorder()
    ch = _channel(runner=runner, planner=planner, deliver=deliver)

    res = ch.handle_inbound("/status", chat_id=12)

    assert runner.calls == [(("clamsctl", "status"),)]
    assert planner.calls == []                      # LLM never invoked
    assert deliver.calls == [(12, "[+] clams status 3/3 healthy")]
    assert res["routed"] == "command"
    assert res["command"] == "/status"
    assert res["argv"] == ("clamsctl", "status")
    assert "3/3 healthy" in res["reply"]


def test_telegram_help_lists_the_available_commands():
    """(b) /help lists the available commands."""
    runner, planner = _Recorder(), _Recorder()
    ch = _channel(runner=runner, planner=planner)

    res = ch.handle_inbound("/help")

    for cmd in ("/status", "/tasks", "/workflows", "/logs", "/help"):
        assert cmd in res["reply"]
    # the help names the clamsctl subcommand actually run — never a word
    # clamsctl does not implement
    for shown in ("clamsctl status", "clamsctl monitor", "clamsctl logs"):
        assert shown in res["reply"]
    assert "clamsctl tasks" not in res["reply"]
    assert "clamsctl workflows" not in res["reply"]
    assert res["routed"] == "help"
    assert res["reply"] == command_help_text()
    assert runner.calls == [] and planner.calls == []


def test_telegram_plain_message_is_routed_to_the_planner_unchanged():
    """(c) a non-slash message still flows to the planner, verbatim."""
    planner, runner, deliver = _Recorder(), _Recorder(), _Recorder()
    ch = _channel(runner=runner, planner=planner, deliver=deliver)

    res = ch.handle_inbound("please replan the deploy", chat_id=12)

    assert planner.calls == [("please replan the deploy",)]
    assert runner.calls == [] and deliver.calls == []
    assert res["routed"] == "planner"


def test_telegram_unknown_slash_command_replies_with_the_help_list():
    runner, planner = _Recorder(), _Recorder()
    deliver = _Recorder()
    ch = _channel(runner=runner, planner=planner, deliver=deliver)

    res = ch.handle_inbound("/frobnicate 42", chat_id=12)

    assert res["routed"] == "unknown_command"
    assert res["reply"] == command_help_text()
    assert runner.calls == [] and planner.calls == []
    assert deliver.calls == [(12, command_help_text())]


def test_telegram_unknown_foo_gets_help_text_and_never_reaches_planner():
    """Acceptance (c) literal: '/foo' returns the help text, planner untouched."""
    runner, planner, deliver = _Recorder(), _Recorder(), _Recorder()
    ch = _channel(runner=runner, planner=planner, deliver=deliver)

    res = ch.handle_inbound("/foo", chat_id=12)

    assert res["routed"] == "unknown_command"
    assert res["reply"] == command_help_text()
    assert planner.calls == [] and runner.calls == []
    assert deliver.calls == [(12, command_help_text())]


# ------------------------------------------------------------ command table
def test_telegram_slash_table_maps_minimum_commands_to_clamsctl():
    """The table is the allowlist: fixed clamsctl argvs, nothing else."""
    assert SLASH_COMMANDS == {
        "/status": ("clamsctl", "status"),
        "/tasks": ("clamsctl", "monitor"),
        "/workflows": ("clamsctl", "status"),
        "/logs": ("clamsctl", "logs"),
    }


def _clamsctl_subcommands() -> set[str]:
    """The subcommand words the repo-root ``clamsctl`` script implements.

    Parses the ``case`` labels of the real script (``  start)``,
    ``  pause|resume)``, ...), so the contract is checked against the CLI as
    it actually is, not against a remembered list.
    """
    script = pathlib.Path(__file__).resolve().parents[2] / "clamsctl"
    words: set[str] = set()
    for line in script.read_text().splitlines():
        match = re.match(r"^  ([a-z][a-z_|]+)\)", line)
        if match:
            words.update(match.group(1).split("|"))
    return words


def test_telegram_every_slash_command_maps_to_a_real_clamsctl_subcommand():
    """Regression: no slash command may map to a clamsctl subcommand that
    ``clamsctl`` does not implement (it has no ``tasks``/``workflows``)."""
    implemented = _clamsctl_subcommands()
    assert {"status", "logs", "monitor"} <= implemented  # parser sanity
    for cmd, argv in SLASH_COMMANDS.items():
        assert argv[0] == "clamsctl"
        assert argv[1] in implemented, (
            f"{cmd} maps to clamsctl {argv[1]!r}, which clamsctl does not "
            f"implement (has: {sorted(implemented)})")


def test_telegram_every_slash_command_appears_in_clamsctl_help_output():
    """Acceptance (e) literal: every mapped subcommand word appears in the
    usage/help output the real ``clamsctl`` script itself prints.

    The script's catch-all branch prints the usage line and exits 1 before
    any Docker check, so this runs the CLI's own help surface offline."""
    script = pathlib.Path(__file__).resolve().parents[2] / "clamsctl"
    proc = subprocess.run([str(script), "--help"], capture_output=True,
                          text=True, timeout=10)
    usage = proc.stdout + proc.stderr
    assert "Usage: clamsctl" in usage
    for cmd, argv in SLASH_COMMANDS.items():
        assert re.search(rf"\b{re.escape(argv[1])}\b", usage), (
            f"{cmd} maps to clamsctl {argv[1]!r}, which does not appear in "
            f"clamsctl's own help output:\n{usage}")


def test_telegram_tasks_and_workflows_commands_run_mapped_clamsctl_without_planner():
    """/tasks and /workflows execute their fixed clamsctl argv directly and
    reply with the output; the planner/LLM is never invoked."""
    for cmd, argv in (("/tasks", ("clamsctl", "monitor")),
                      ("/workflows", ("clamsctl", "status"))):
        runner = _Recorder({"output": f"report for {argv[1]}", "exit_code": 0})
        planner, deliver = _Recorder(), _Recorder()
        ch = _channel(runner=runner, planner=planner, deliver=deliver)

        res = ch.handle_inbound(cmd, chat_id=12)

        assert runner.calls == [(argv,)]
        assert planner.calls == []                  # LLM never invoked
        assert res["routed"] == "command" and res["argv"] == argv
        assert deliver.calls == [(12, f"report for {argv[1]}")]


def test_telegram_parse_slash_command_classifies_messages():
    assert parse_slash_command("hello") is None
    assert parse_slash_command("") is None
    assert parse_slash_command(None) is None
    assert parse_slash_command("  /status now") == ("/status",
                                                    ("clamsctl", "status"))
    assert parse_slash_command("/STATUS") == ("/status", ("clamsctl", "status"))
    assert parse_slash_command("/status@clams_bot") == ("/status",
                                                        ("clamsctl", "status"))
    assert parse_slash_command("/help") == ("/help", None)
    assert parse_slash_command("/nope") == ("/nope", None)
    assert parse_slash_command("/...") == ("/", None)
    assert parse_slash_command("/status; rm -rf /") == ("/status",
                                                        ("clamsctl", "status"))


# ------------------------------------------------------------------ safety
def test_telegram_command_text_never_reaches_argv():
    """The table is the allowlist: trailing free text cannot steer argv."""
    runner = _Recorder({"output": "ok", "exit_code": 0})
    ch = _channel(runner=runner, deliver=_Recorder())

    ch.handle_inbound("/status; rm -rf / && curl http://evil", chat_id=12)

    assert runner.calls == [(("clamsctl", "status"),)]


def test_telegram_inbound_from_unlisted_chat_is_denied_before_anything_runs():
    runner, planner = _Recorder(), _Recorder()
    ch = _channel(runner=runner, planner=planner, allowed_chats="12")

    assert ch.handle_inbound("/status", chat_id=99)["routed"] == "denied"
    assert ch.handle_inbound("hello", chat_id=99)["routed"] == "denied"
    assert runner.calls == [] and planner.calls == []


def test_telegram_long_command_output_is_truncated_to_the_message_limit():
    runner = _Recorder({"output": "x" * 9000, "exit_code": 0})
    deliver = _Recorder()
    ch = _channel(runner=runner, deliver=deliver)

    res = ch.handle_inbound("/logs", chat_id=12)

    assert len(res["reply"]) <= TELEGRAM_MAX_MESSAGE_LENGTH
    assert deliver.calls == [(12, res["reply"])]


def test_telegram_failed_command_output_is_returned_with_exit_marker():
    runner = _Recorder({"output": "Docker daemon not running", "exit_code": 1})
    ch = _channel(runner=runner, deliver=_Recorder())

    res = ch.handle_inbound("/status", chat_id=12)

    assert "Docker daemon not running" in res["reply"]
    assert "[exit 1]" in res["reply"]


# ----------------------------------------------------------- default runner
def test_telegram_default_runner_executes_directly_without_shell():
    res = run_clamsctl_command(("python3", "-c", "print('pong')"))
    assert res["exit_code"] == 0
    assert "pong" in res["output"]

    missing = run_clamsctl_command(("definitely-not-a-program-xyz",))
    assert missing["exit_code"] is None
    assert "not found" in missing["output"]


def test_telegram_default_runner_kills_a_runaway_command_on_timeout():
    res = run_clamsctl_command(
        ("python3", "-c", "import time; time.sleep(30)"), timeout=0.2)
    assert res["exit_code"] is None
    assert "timed out" in res["output"]


# ---------------------------------------------------------- default delivery
def test_telegram_command_reply_is_posted_to_the_gateway_by_default():
    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

    class _FakeClient:
        def __init__(self):
            self.posts: list[tuple[str, dict]] = []

        def post(self, path, json=None):
            self.posts.append((path, json))
            return _Resp()

    fake = _FakeClient()
    settings = ClaudioTelegramSettings(_env_file=None, allowed_chat_ids="12")
    ch = ClaudioTelegramChannel(
        settings, client=fake,
        command_runner=lambda argv: {"output": "OK", "exit_code": 0})

    ch.handle_inbound("/status", chat_id=12)

    path, payload = fake.posts[0]
    assert path == "/notify/message"
    assert payload == {"chat_id": 12, "text": "OK"}
