"""#493: docs-consistency check for docs/claudio-telegram.md.

The deleted bespoke package shipped tests/unit/test_telegram_docs_consistency.py;
this is its replacement for the Claudio channel: the documented config
table, env prefix, channel name, CLI subcommand and test entry points must
match what src/clams/channels/claudio_telegram.py actually wires. The
checker is a pure function over the doc text so the drift cases are
directly testable — a wrong default, a removed row, an undocumented
setting or a stale prefix each make it report drift.
"""
from __future__ import annotations

import re
from pathlib import Path

from clams.channels import load_builtin_channels
from clams.channels.claudio_telegram import CHANNEL_NAME, CHANNEL
from clams.channels.claudio_telegram import ClaudioTelegramSettings

ROOT = Path(__file__).resolve().parents[2]
DOC_PATH = ROOT / "docs" / "claudio-telegram.md"
SCRIPT_PATH = ROOT / "scripts" / "test_claudio_telegram.sh"
TEST_PATH = ROOT / "tests" / "unit" / "test_claudio_telegram_channel.py"
CLI_PATH = ROOT / "src" / "clams" / "cli" / "_cli.py"


def _render_default(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def parse_doc_table(text: str) -> dict[str, str]:
    """Return {ENV_VAR: documented default} from the config table."""
    rows: dict[str, str] = {}
    for line in text.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [c.strip().strip("`") for c in line.split("|")[1:-1]]
        if len(cells) < 2:
            continue
        rows[cells[0]] = cells[1]
    return rows


def check_docs_consistency(text: str) -> list[str]:
    """Return a list of drift messages; empty means docs match the code."""
    drift: list[str] = []
    settings_cls = ClaudioTelegramSettings
    prefix = settings_cls.model_config.get("env_prefix", "")

    # 1. the documented env prefix is the one the settings class reads
    if prefix and prefix not in text:
        drift.append(f"docs never mention the env prefix {prefix!r}")

    # 2. the config table mirrors the settings fields exactly (the table
    # lists the suffix after the documented env prefix)
    table = parse_doc_table(text)
    expected = {name.upper(): _render_default(f.default)
                for name, f in settings_cls.model_fields.items()}
    for var, default in expected.items():
        env_var = f"{prefix}{var}"
        if var not in table:
            drift.append(f"{env_var} is a setting but has no docs row")
        elif table[var] != default:
            drift.append(f"{env_var} default is {table[var]!r} in docs, "
                         f"code says {default!r}")
    for var in table:
        if var not in expected:
            drift.append(f"docs row {var!r} matches no setting field")

    # 3. channel name and registry wiring the docs describe
    if CHANNEL_NAME not in text:
        drift.append(f"docs never name the channel {CHANNEL_NAME!r}")
    if CHANNEL_NAME not in load_builtin_channels():
        drift.append(f"channel {CHANNEL_NAME!r} is not registered")
    if CHANNEL.name != CHANNEL_NAME:
        drift.append("CHANNEL instance name does not match CHANNEL_NAME")

    # 4. the CLI subcommand and the test entry points the docs promise
    if f"clams {CHANNEL_NAME}" not in text:
        drift.append(f"docs do not document the `clams {CHANNEL_NAME}` "
                     "subcommand")
    if CHANNEL_NAME not in CLI_PATH.read_text():
        drift.append(f"the `clams` CLI does not expose {CHANNEL_NAME!r}")
    for path in (SCRIPT_PATH, TEST_PATH):
        rel = path.relative_to(ROOT)
        if str(rel) not in text:
            drift.append(f"docs do not reference {rel}")
        if not path.exists():
            drift.append(f"{rel} referenced by docs does not exist")

    # 5. guards named in the docs exist on the settings class
    for attr in ("boot_guard", "redacted", "is_allowed"):
        if f"`{attr}" in text and not hasattr(settings_cls, attr):
            drift.append(f"docs describe {attr}() but the settings class "
                         "has no such method")
    return drift


def test_claudio_telegram_docs_match_the_wired_behavior():
    drift = check_docs_consistency(DOC_PATH.read_text())
    assert drift == [], "docs/claudio-telegram.md drifted:\n" + "\n".join(drift)


def test_changed_default_is_drift():
    text = DOC_PATH.read_text().replace(
        "| `POLL_INTERVAL_S` | `5` |", "| `POLL_INTERVAL_S` | `9` |")
    assert any("POLL_INTERVAL_S default" in d
               for d in check_docs_consistency(text))


def test_removed_row_is_drift():
    text = re.sub(r"^\| `DENY_UNLISTED`.*\n", "", DOC_PATH.read_text(),
                  flags=re.MULTILINE)
    assert any("DENY_UNLISTED" in d for d in check_docs_consistency(text))


def test_unknown_documented_setting_is_drift():
    text = DOC_PATH.read_text().replace(
        "| `ENABLED` |", "| `NOT_A_SETTING` | `x` | credentials | nope |\n"
        "| `ENABLED` |", 1)
    assert any("NOT_A_SETTING" in d for d in check_docs_consistency(text))


def test_stale_env_prefix_is_drift():
    text = DOC_PATH.read_text().replace("CLAMS_CLAUDIO_TELEGRAM_",
                                        "CLAMS_TGLEGACY_")
    assert any("prefix" in d for d in check_docs_consistency(text))


def test_changed_command_name_is_drift():
    """Renaming the documented `clams claudio-telegram` subcommand without
    touching the code must fail the consistency check."""
    text = DOC_PATH.read_text().replace("clams claudio-telegram",
                                        "clams telegrambot")
    assert any("subcommand" in d for d in check_docs_consistency(text))


def test_ci_wires_the_telegram_script():
    """#492: scripts/test_claudio_telegram.sh must be invoked from CI."""
    workflows = list((ROOT / ".github" / "workflows").glob("*.yml")) + \
        list((ROOT / ".github" / "workflows").glob("*.yaml"))
    assert workflows, "no GitHub Actions workflows exist"
    invoked = [wf.name for wf in workflows
               if "scripts/test_claudio_telegram.sh" in wf.read_text()]
    assert invoked, "no CI workflow invokes scripts/test_claudio_telegram.sh"
