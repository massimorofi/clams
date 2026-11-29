"""Textual app for the admin TUI (docs/admin-tui-spec.md).

Browse the live configuration (default < .env < runtime override), edit
fields, stage changes, then apply: runtime-editable fields go through the
audited ``settings_patch`` command path; env-only fields are written into
``.env`` in place and the tool offers ``docker compose up -d``.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Optional

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (Button, DataTable, Footer, Header, Input,
                             Label, OptionList, Static)
from textual.widgets.option_list import Option

from clams.config import coerce_setting

from .client import Client
from .model import ConfigModel, FieldRow, build_model

DRIFT_GROUP = "⚠ drift"


def _env_text(value: Any) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def validate_input(row: FieldRow, raw: str) -> Any:
    """Coerce a typed string to the field's value. Raises ValueError."""
    if row.editable:
        return coerce_setting(row.name, raw)
    if row.typ is bool:
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        raise ValueError("expected true/false")
    if row.typ is int:
        return int(raw.strip())
    if row.typ is float:
        return float(raw.strip())
    return raw


# --------------------------------------------------------------- modals
class EditScreen(ModalScreen[Optional[tuple[str, Any]]]):
    """One-field editor. Secrets are never prefilled or echoed."""

    def __init__(self, row: FieldRow) -> None:
        super().__init__()
        self.row = row

    CSS = """
    EditScreen { align: middle center; }
    #edit-box { padding: 1 2; border: round $accent; background: $surface;
                min-width: 64; }
    #edit-err { color: $text-error; height: 1; }
    """

    def compose(self) -> ComposeResult:
        r = self.row
        title = f"{r.name}  ({r.label})" if r.label != r.name else r.name
        hint = ("runtime-editable — applies on the next planner cycle"
                if r.editable else "env-only — writes .env, restart required")
        with Vertical(id="edit-box"):
            yield Label(f"[bold]{title}[/bold]")
            yield Label(f"[dim]{hint}[/dim]")
            yield Input(
                value="" if r.secret else str(r.value),
                placeholder="(unchanged — type new value)" if r.secret
                else "",
                password=r.secret, id="edit-val")
            yield Static("", id="edit-err")
            with Horizontal():
                yield Button("Stage", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#edit-val", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        raw = self.query_one("#edit-val", Input).value
        if self.row.secret and raw == "":
            self.dismiss(None)
            return
        try:
            typed = validate_input(self.row, raw)
        except ValueError as exc:
            self.query_one("#edit-err", Static).update(f"invalid: {exc}")
            return
        self.dismiss((self.row.name, typed))

    def on_key(self, event) -> None:
        if event.key == "escape":
            self.dismiss(None)


class DiffScreen(ModalScreen[bool]):
    """Staged changes + routing, one confirmation."""

    def __init__(self, model: ConfigModel, staged: dict[str, Any]) -> None:
        super().__init__()
        self.model = model
        self.staged = staged

    CSS = """
    DiffScreen { align: middle center; }
    #diff-box { padding: 1 2; border: round $accent; background: $surface;
                min-width: 72; max-height: 80%; }
    """

    def compose(self) -> ComposeResult:
        rows = {r.name: r for r in self.model.rows}
        with Vertical(id="diff-box"):
            yield Label("[bold]Apply these changes?[/bold]")
            for name, new in self.staged.items():
                r = rows[name]
                old = "••••••" if r.secret else r.display
                route = ("→ runtime (settings_patch command)" if r.editable
                         else f"→ {r.env_key} in .env (restart required)")
                yield Label(f"  {name}: {old} → {new}  [dim]{route}[/dim]")
            with Horizontal():
                yield Button("Apply", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "ok")


class RestartScreen(ModalScreen[bool]):
    CSS = """
    RestartScreen { align: middle center; }
    #rs-box { padding: 1 2; border: round $warning; background: $surface;
              min-width: 64; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="rs-box"):
            yield Label("[bold].env changed — restart containers now?[/bold]")
            yield Label("[dim]docker compose up -d[/dim]")
            with Horizontal():
                yield Button("Restart", variant="warning", id="ok")
                yield Button("Later", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "ok")


# ------------------------------------------------------------------- app
class ConfigTui(App):
    TITLE = "clams-admin"
    SUB_TITLE = "live configuration"

    CSS = """
    #status { padding: 0 1; height: 1; }
    #body { height: 1fr; }
    #groups { width: 26; margin-right: 1; }
    #table { width: 1fr; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("enter", "edit", "Edit"),
        Binding("x", "unstage", "Unstage"),
        Binding("a", "apply", "Apply"),
        Binding("d", "diff", "Diff"),
        Binding("r", "reload", "Reload"),
    ]

    def __init__(self, root: Optional[Path] = None) -> None:
        super().__init__()
        self.root = Path(root) if root else Path.cwd()
        self.client = Client(self.root)
        self.model: Optional[ConfigModel] = None
        self.staged: dict[str, Any] = {}

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Static("loading…", id="status")
        with Horizontal(id="body"):
            yield OptionList(id="groups")
            yield DataTable(id="table")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#table", DataTable)
        table.cursor = "row"
        table.add_columns("Field", "Value", "Source", "Edit", "●")
        self._load()

    # ------------------------------------------------------------- loading
    @work(thread=True, group="load", exclusive=True)
    def _load(self) -> None:
        cfg, ovw, err = self.client.fetch()
        model = build_model(self.root, api_config=cfg, api_overview=ovw,
                            api_url=self.client.base_url, api_error=err)
        self.call_from_thread(self._render, model)

    def _render(self, model: ConfigModel) -> None:
        self.model = model
        self.staged = {k: v for k, v in self.staged.items()
                       if k in {r.name for r in model.rows}}
        ol = self.query_one("#groups", OptionList)
        ol.clear_options()
        names = list(model.groups)
        if model.drift:
            names.append(DRIFT_GROUP)
        ol.add_options(Option(n, id=n) for n in names)
        ol.highlighted = 0
        self._update_status()
        self._fill_table()
        self.query_one("#table", DataTable).focus()

    def _selected_group(self) -> str:
        ol = self.query_one(OptionList)
        idx = ol.highlighted
        if idx is None:
            return self.model.groups[0] if self.model and self.model.groups \
                else DRIFT_GROUP
        return str(ol.get_option_at_index(idx).id)

    def _fill_table(self) -> None:
        table = self.query_one("#table", DataTable)
        table.clear()
        if self.model is None:
            return
        group = self._selected_group()
        if group == DRIFT_GROUP:
            for line in self.model.drift:
                table.add_row("⚠", line, "", "", "", key=f"drift:{line}")
            return
        for r in self.model.rows_for(group):
            staged = r.name in self.staged
            value = str(self.staged[r.name]) if staged else r.display
            source = "staged" if staged else r.source
            edit = "yes" if r.editable else "restart"
            table.add_row(r.name, value, source, edit,
                          "●" if staged else "", key=r.name)

    def _update_status(self) -> None:
        assert self.model is not None
        extra = f" · {len(self.staged)} staged" if self.staged else ""
        self.query_one("#status", Static).update(
            self.model.status.summary() + extra)

    # ------------------------------------------------------------- actions
    def on_option_list_option_selected(
            self, event: OptionList.OptionSelected) -> None:
        self._fill_table()
        self.query_one("#table", DataTable).focus()

    def _current_row(self) -> Optional[FieldRow]:
        if self.model is None or self._selected_group() == DRIFT_GROUP:
            return None
        table = self.query_one("#table", DataTable)
        if table.row_count == 0:
            return None
        key = list(table.rows)[table.cursor_row]
        return next((r for r in self.model.rows if r.name == key), None)

    def action_edit(self) -> None:
        row = self._current_row()
        if row is None:
            return

        def done(result: Optional[tuple[str, Any]]) -> None:
            if result is None:
                return
            name, typed = result
            self.staged[name] = typed
            self._fill_table()
            self._update_status()

        self.push_screen(EditScreen(row), done)

    def action_unstage(self) -> None:
        row = self._current_row()
        if row and row.name in self.staged:
            del self.staged[row.name]
            self._fill_table()
            self._update_status()

    def action_reload(self) -> None:
        self.staged = {}
        self._load()

    def action_diff(self) -> None:
        if not self.staged or self.model is None:
            self.notify("nothing staged", severity="warning")
            return
        self.push_screen(DiffScreen(self.model, dict(self.staged)),
                         self._after_diff)

    def action_apply(self) -> None:
        self.action_diff()

    def _after_diff(self, confirmed: bool) -> None:
        if confirmed:
            self._apply_worker(dict(self.staged))

    # -------------------------------------------------------------- apply
    @work(thread=True, group="apply", exclusive=True)
    def _apply_worker(self, staged: dict[str, Any]) -> None:
        assert self.model is not None
        rows = {r.name: r for r in self.model.rows}
        runtime = {k: v for k, v in staged.items() if rows[k].editable}
        envch = {k: v for k, v in staged.items() if not rows[k].editable}
        msgs: list[str] = []
        if runtime:
            try:
                cid = self.client.settings_patch(runtime)
                res = self.client.wait_command(cid)
                status = res.get("status")
                if status == "applied":
                    msgs.append(f"runtime settings applied (command {cid})")
                else:
                    msgs.append(f"runtime command {status}: "
                                f"{res.get('result')}")
            except Exception as exc:  # noqa: BLE001
                msgs.append(f"runtime apply FAILED: {exc}")
        if envch:
            try:
                self.client.apply_env({k: _env_text(v)
                                       for k, v in envch.items()})
                msgs.append(f".env updated: {', '.join(envch)}")
            except Exception as exc:  # noqa: BLE001
                msgs.append(f".env apply FAILED: {exc}")
        self.call_from_thread(self._apply_done, msgs, bool(envch))

    def _apply_done(self, msgs: list[str], env_changed: bool) -> None:
        for m in msgs:
            self.notify(m, severity="error" if "FAIL" in m else
                        "information")
        self.staged = {}
        self._load()
        if env_changed:
            self.push_screen(RestartScreen(), self._after_restart)

    def _after_restart(self, yes: bool) -> None:
        if yes:
            self._restart_worker()

    @work(thread=True, group="restart", exclusive=True)
    def _restart_worker(self) -> None:
        try:
            proc = subprocess.run(
                ["docker", "compose", "up", "-d"], cwd=str(self.root),
                capture_output=True, text=True, timeout=600)
            if proc.returncode == 0:
                self.call_from_thread(self.notify,
                                      "containers restarted", timeout=6)
            else:
                tail = (proc.stderr or proc.stdout or "").strip()[-300:]
                self.call_from_thread(
                    self.notify, f"restart failed: {tail}",
                    severity="error", timeout=10)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self.notify, f"restart failed: {exc}",
                                  severity="error", timeout=10)
        self.call_from_thread(self._load)
