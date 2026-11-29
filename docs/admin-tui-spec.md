# Spec: `clams-admin` TUI — see, change and apply the *live* configuration

Status: approved & implemented (2026-11-29). Decisions taken in §9:
Textual; keep the generator; API-first with DB fallback; offered restart.

## 1. What was wrong with the old admin

`clams-admin` (`src/clams_admin/`, doc `docs/clams-admin.md`) is a
**deployment-document generator**, not a configuration admin:

1. **It reads a document that does not exist here.** `resolve_target()` looks
   for `<root>/.clams-admin/config.json`, then the legacy `config/admin.toml`.
   Neither exists in this deployment, so `validate`/`preview`/`apply` operate
   on a phantom config.
2. **It never reads the live system.** The real effective configuration is a
   three-layer merge it knows nothing about: code defaults
   (`src/clams/config.py`) < deployment env (root `.env`) < runtime overrides
   (`runtime_state.settings_overrides` in the planner DB, applied by the
   planner every cycle).
3. **Its `apply` writes files, not state.** Run against a live deployment it
   would overwrite the hand-tuned `.env`.
4. **No terminal UI** — argparse one-shots and a wizard only.
5. **It ignores the existing safe change path**: `settings_patch` command →
   `coerce_setting` against `EDITABLE_SETTINGS` → planner `_apply_overrides`
   (what the web Config page uses).

Side finding: `.env` may contain `CLAMS_*` keys that are not `Settings`
fields (e.g. `CLAMS_MAX_WALL_S`) — silently ignored; the TUI surfaces them.

## 2. Goal

`./clams-admin` (no args) opens a **text terminal UI** that:

* **shows** the complete current configuration with the *source* of every
  value (default / `.env` / override) and flags drift;
* **changes** values with the same validation the planner enforces;
* **applies** each change through the correct path — live for runtime-editable
  settings, `.env` + restart for the rest — with confirmation and audit.

Non-goals: replacing `clamsctl`, replacing the web UI, multi-host management,
editing `config/clams.yaml` projects (future).

## 3. Read model

| Layer | Source | Read via |
| --- | --- | --- |
| defaults | `Settings.model_fields` | import `clams.config` |
| labels/bounds | `EDITABLE_SETTINGS` | import `clams.config` |
| env values | root `.env` (comments preserved) | `clams_admin.envfile.EnvFile` |
| runtime overrides | `GET /api/v1/config` → `overrides` | httpx |
| liveness | `GET /api/v1/overview` (paused, executors) | httpx |

`effective = default ← .env ← settings_overrides` — same layering the API and
planner use, so the TUI cannot disagree with the running system.

## 4. Screens

Status bar (API url, planner running/paused, live executors, override count,
staged count) · left group list (`SETTINGS_GROUPS` in `clams.config`, plus a
drift panel) · table: Field | Value | Source | Edit | ● staged · edit modal
(validates; secrets never prefilled/echoed) · diff modal (one confirmation)
· restart offer after env writes. Keys: enter edit, x unstage, a apply,
d diff, r reload, q quit.

## 5. Apply paths

1. **Runtime-editable**: `coerce_setting` client-side, then `settings_patch`
   command `issued_by="clams-admin-tui"` — `POST /api/v1/commands` first,
   direct `repo_commands.insert_command` on `CLAMS_ADMIN_DB_PATH` as fallback;
   poll the command row until `applied`/`rejected`.
2. **Env-only**: `EnvFile.set` in place (comments/order preserved), then offer
   `docker compose up -d` behind confirmation.
3. **Drift**: unknown `CLAMS_*` keys listed in the drift panel.

## 6. Safety

Only DB write is a `commands` row (planner stays sole state writer); reads are
read-only; secrets masked everywhere; every apply confirmed and auditable.

## 7. Entry points

`./clams-admin` (no args) → TUI; with args → generator subcommands unchanged.
Module form `python -m clams_admin.tui`. `textual` is the optional `tui` extra.

## 8. Tests

`tests/unit/test_tui_model.py` (layering, masking, drift, offline),
`test_tui_apply.py` (validation, .env in-place, API-first + DB fallback,
command polling), `test_tui_app.py` (headless Textual `run_test` smoke).
Placed under `tests/unit` (not `tests_admin`) because the TUI imports
pydantic/httpx/textual while `tests_admin` is stdlib-only by contract.

## 9. Decisions (taken)

1. Toolkit: **Textual** (optional extra `clams[tui]`).
2. Generator `configure/validate/preview/apply`: **kept** for greenfield.
3. Apply transport: **API-first**, direct-DB fallback.
4. Restart after env edits: **offered**, confirmed, via `docker compose up -d`.
