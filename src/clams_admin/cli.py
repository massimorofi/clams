"""``clams-admin`` command line interface (argparse, stdlib only).

Subcommands: ``configure``, ``validate``, ``preview``, ``apply``.

Two configuration documents are understood, and the right one is picked
automatically:

* the **deployment document** (``<root>/.clams-admin/config.json`` by default)
  drives the whole compose topology: ``validate`` runs :mod:`clams_admin.validate`,
  ``preview`` shows the redacted settings plus the file list and the compose
  service/port diff, and ``apply`` writes ``.env``, ``.env.claudio-planner``,
  ``.env.claudio-executor-N``, the generated agent configs, the effective
  ``docker-compose.yml`` and ``.clams-admin/state.json`` in one atomic,
  rollback-able step. The effective Compose is always regenerated from the
  default preserved at ``<root>/.clams-admin/base/docker-compose.yml`` plus the
  current config - never from the file already on disk. If that file has been
  edited, or the tracked default no longer matches the preserved one, apply
  stops with a unified diff and offers ``--reset-to-default`` / ``--rebase-base``.
  ``apply`` runs ``docker compose config`` as a validation hook when the docker
  binary is available, and prints the skip explicitly when it is not.
* the legacy **settings document** (``<root>/config/admin.toml``) keeps the
  original behaviour for roots that predate the deployment document.

Shared flags: ``--config PATH``, ``--root PATH``, ``--non-interactive``,
``--yes``. All flags are accepted before *or* after the subcommand.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, Sequence

from . import __version__
from .errors import AdminError, ConfirmationRequired, format_error

__all__ = ["build_parser", "main", "run", "resolve_target"]

SUBCOMMANDS = ("configure", "validate", "preview", "apply")

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 2
EXIT_CONFIRM = 3

#: display-only hints for the recovery flags (resolved by :mod:`clams_admin.state`)
COMPOSE_HINT = "docker-compose.yml"
BASE_COMPOSE_HINT = ".clams-admin/base/docker-compose.yml"

#: Keys that mark a document as a deployment document. Deliberately excludes
#: ``planner``/``admin`` because the legacy settings document has sections with
#: those exact names.
DEPLOYMENT_KEYS = frozenset(
    {"schema_version", "clams", "executors", "executor_defaults", "ui"}
)

_EPILOG = """\
examples:
  clams-admin configure --non-interactive --yes
  clams-admin configure --set api_port=9000 --non-interactive --yes
  clams-admin validate --config .clams-admin/config.json
  clams-admin preview  --root /srv/clams --set clams.api_port=8200
  clams-admin apply    --yes --non-interactive
  clams-admin apply    --yes --reset-to-default   # recovery: restore the default
  clams-admin apply    --yes --rebase-base        # recovery: adopt the new default

exit codes:
  0 success          1 validation failed
  2 config/usage error
  3 confirmation required (re-run with --yes)
  4 compose drift (manual edit or base mismatch)
  6 docker compose config rejected the generated Compose

notes:
  apply never brings the stack up; it prints the ./clamsctl commands to run next.
  The optional `docker compose config` hook runs only when docker is installed.
"""


def _add_shared_flags(parser: argparse.ArgumentParser) -> None:
    """Flags shared by the top level parser and every subcommand.

    ``default=argparse.SUPPRESS`` keeps a value set on the parent parser from
    being clobbered by the subparser (and vice versa).
    """
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="admin config file (default: <root>/.clams-admin/config.json, "
             "falling back to <root>/config/admin.toml)",
    )
    parser.add_argument(
        "--root",
        metavar="PATH",
        default=argparse.SUPPRESS,
        help="repository root used to resolve relative paths (default: cwd)",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        default=argparse.SUPPRESS,
        help="never prompt; use defaults plus any --set overrides",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        default=argparse.SUPPRESS,
        help="assume yes and skip confirmation prompts",
    )


def _add_target_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--set",
        metavar="KEY=VALUE",
        action="append",
        default=argparse.SUPPRESS,
        help="override one setting (repeatable), e.g. --set api_port=9000",
    )


def _shared_parent() -> argparse.ArgumentParser:
    """A parent parser carrying only the shared flags (no automatic --help)."""
    global _PARENT_CACHE
    if _PARENT_CACHE is None:
        parent = argparse.ArgumentParser(add_help=False)
        _add_shared_flags(parent)
        _PARENT_CACHE = parent
    return _PARENT_CACHE


_PARENT_CACHE: Optional[argparse.ArgumentParser] = None


def build_parser() -> argparse.ArgumentParser:
    """Build the full argument parser."""
    parser = argparse.ArgumentParser(
        prog="clams-admin",
        description="Configure, validate and apply CLAMS runtime settings.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}",
        help="show the version and exit",
    )
    _add_shared_flags(parser)

    subparsers = parser.add_subparsers(
        dest="command",
        metavar="{configure,validate,preview,apply}",
        description="run `clams-admin <command> --help` for command specific options",
    )

    configure = subparsers.add_parser(
        "configure",
        parents=[_shared_parent()],
        help="create or update the admin config file (7-section wizard)",
        description="Interactively (or non-interactively) write the admin config file.",
    )
    _add_target_flags(configure)

    validate = subparsers.add_parser(
        "validate",
        parents=[_shared_parent()],
        help="check the config file against the schema; writes nothing",
        description="Validate an existing config file. Exits 1 when invalid.",
    )
    validate.add_argument(
        "--strict", action="store_true", default=argparse.SUPPRESS,
        help="require every schema setting to be present in the file",
    )

    preview = subparsers.add_parser(
        "preview",
        parents=[_shared_parent()],
        help="show the effective settings, planned files and compose diff (writes nothing)",
        description="Render the effective settings and the diff apply would perform.",
    )
    _add_target_flags(preview)
    preview.add_argument(
        "--template-root", metavar="PATH", default=argparse.SUPPRESS,
        help="directory holding config/agents/<role>/config.yaml templates",
    )

    apply_ = subparsers.add_parser(
        "apply",
        parents=[_shared_parent()],
        help="validate then write env files, agent configs, compose and state",
        description="Validate and apply settings atomically (a .bak is kept, partial "
                    "writes are rolled back). Docker is never invoked.",
    )
    _add_target_flags(apply_)
    apply_.add_argument(
        "--template-root", metavar="PATH", default=argparse.SUPPRESS,
        help="directory holding config/agents/<role>/config.yaml templates",
    )
    apply_.add_argument(
        "--dry-run", action="store_true", default=argparse.SUPPRESS,
        help="validate and report what would be written without writing",
    )
    apply_.add_argument(
        "--reset-to-default", action="store_true", default=argparse.SUPPRESS,
        help=f"recovery: overwrite {COMPOSE_HINT} with the preserved default Compose "
             f"({BASE_COMPOSE_HINT}); requires confirmation (--yes)",
    )
    apply_.add_argument(
        "--rebase-base", action="store_true", default=argparse.SUPPRESS,
        help=f"recovery: adopt the current {COMPOSE_HINT} as the new preserved "
             f"default in {BASE_COMPOSE_HINT}",
    )

    return parser


def _normalise(args: argparse.Namespace) -> SimpleNamespace:
    """Fill in defaults for SUPPRESSed flags and return a plain namespace."""
    return SimpleNamespace(
        command=getattr(args, "command", None),
        config=getattr(args, "config", None),
        root=getattr(args, "root", None),
        non_interactive=bool(getattr(args, "non_interactive", False)),
        yes=bool(getattr(args, "yes", False)),
        set=list(getattr(args, "set", []) or []),
        strict=bool(getattr(args, "strict", False)),
        template_root=getattr(args, "template_root", None),
        dry_run=bool(getattr(args, "dry_run", False)),
        reset_to_default=bool(getattr(args, "reset_to_default", False)),
        rebase_base=bool(getattr(args, "rebase_base", False)),
    )


# --------------------------------------------------------------------------
# which config document are we talking about?
# --------------------------------------------------------------------------
def _looks_like_deployment(data: Any) -> bool:
    return isinstance(data, dict) and bool(DEPLOYMENT_KEYS & set(data))


def _sniff(path: Path) -> str:
    """``deployment`` or ``settings`` for an existing/non-existent path."""
    if path.is_file():
        try:
            from .serialization import load_document

            return "deployment" if _looks_like_deployment(load_document(path)) else "settings"
        except Exception:
            pass
        return "settings"
    return "deployment" if path.suffix.lower() == ".json" else "settings"


def resolve_target(args: SimpleNamespace) -> tuple[Path, Path, str]:
    """Return ``(root, config_path, flavour)`` for the current invocation."""
    root = Path(args.root).resolve() if args.root else Path.cwd().resolve()
    if args.config:
        given = Path(args.config)
        path = given if given.is_absolute() else root / given
        return root, path, _sniff(path)

    from . import adminconfig

    deployment_path = adminconfig.config_path(root)
    if deployment_path.is_file():
        return root, deployment_path, "deployment"

    from .settings import resolve_config_path

    legacy_path = resolve_config_path(None, root)
    if legacy_path.is_file():
        return root, legacy_path, "settings"
    return root, legacy_path, "settings"


def _parse_deployment_overrides(pairs: Sequence[str]) -> list[tuple[str, str]]:
    """Validate ``--set key=value`` pairs against the deployment document shape."""
    from .model import Deployment

    known = set(Deployment.__dataclass_fields__)  # type: ignore[attr-defined]
    known |= {"admin", "clams", "planner", "executor_defaults", "executors", "ui"}
    parsed: list[tuple[str, str]] = []
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise AdminError(
                f"invalid --set expression: {pair!r}",
                setting=key.strip() or None,
                corrective_action="use --set section.key=value",
            )
        key = key.strip()
        if key.split(".", 1)[0] not in known:
            raise AdminError(
                f"unknown setting: {key}",
                setting=key,
                corrective_action="run `clams-admin configure --help` to list valid settings",
            )
        parsed.append((key, value.strip()))
    return parsed


def _apply_deployment_overrides(data: dict[str, Any], pairs: Sequence[str]) -> dict[str, Any]:
    from .wizard import set_path

    for key, raw in _parse_deployment_overrides(pairs):
        set_path(data, key, _guess_type(raw))
    return data


def _guess_type(raw: str) -> Any:
    lowered = raw.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if lowered in {"none", "null", ""}:
        return "" if lowered == "" else None
    if raw.isdigit():
        return int(raw)
    if "," in raw:
        return [part.strip() for part in raw.split(",") if part.strip()]
    return raw


def _console(args: SimpleNamespace) -> Any:
    from .commands import Console

    return Console(interactive=not args.non_interactive)


# --------------------------------------------------------------------------
# deployment-document commands
# --------------------------------------------------------------------------
def _validate_deployment(root: Path, path: Path) -> list:
    from . import validate
    from .preview import load_deployment_file

    deployment = load_deployment_file(path)
    errors = validate.validate_deployment(
        deployment,
        config_file=str(path),
        env_file=str(Path(deployment.admin.env_file or ".env").name),
    )
    return errors


def cmd_validate_deployment(args: SimpleNamespace, root: Path, path: Path) -> int:
    """Validate the deployment document. Prints actionable errors, writes nothing."""
    from . import validate

    errors = _validate_deployment(root, path)
    if errors:
        print(f"{len(errors)} problem(s) in {path}:", file=sys.stderr)
        print(validate.format_errors(errors), file=sys.stderr)
        print(
            "fix: edit "
            f"{path} (or run `clams-admin configure --config {path}`)",
            file=sys.stderr,
        )
        return EXIT_INVALID
    print(f"OK: {path} is valid")
    return EXIT_OK


def cmd_preview_deployment(args: SimpleNamespace, root: Path, path: Path) -> int:
    """Redacted summary + planned files + compose diff. Writes nothing."""
    from . import validate
    from .preview import build_plan, describe, load_deployment_file

    deployment = load_deployment_file(path)
    errors = validate.validate_deployment(deployment, config_file=str(path))
    if errors:
        print(f"{len(errors)} problem(s) in {path}:", file=sys.stderr)
        print(validate.format_errors(errors), file=sys.stderr)
        return EXIT_INVALID

    console = _console(args)
    console.rule(f"clams-admin preview - {deployment.name or 'clams'}")
    try:
        console.print(describe(deployment, root, template_root=args.template_root))
    except AdminError as exc:
        from .preview import redacted_summary, render_summary_table

        console.print_err(format_error(exc))
        console.print("Effective settings (secrets redacted)")
        console.print(render_summary_table(redacted_summary(deployment)))
    console.print("")
    console.print("preview wrote nothing; run `clams-admin apply` to write these files.")
    return EXIT_OK


def _confirm_apply(args: SimpleNamespace, console: Any) -> None:
    """Ask for confirmation only when stdin is a TTY; --yes/--non-interactive skip it."""
    if args.yes or args.non_interactive:
        return
    if not sys.stdin.isatty():
        raise ConfirmationRequired(
            "apply needs confirmation but stdin is not a terminal",
            corrective_action="re-run with --yes (or --non-interactive) to apply unattended",
        )
    if not console.confirm("Apply these changes?", default=False):
        raise AdminError(
            "cancelled by operator",
            corrective_action="re-run `clams-admin apply` and answer yes",
            exit_code=EXIT_CONFIRM,
        )


def _confirm_destructive(args: SimpleNamespace, console: Any, what: str) -> None:
    """Recovery actions always need an explicit ``--yes`` (or a typed yes)."""
    if args.yes:
        return
    if not sys.stdin.isatty():
        raise ConfirmationRequired(
            f"{what} needs confirmation but stdin is not a terminal",
            corrective_action="re-run with --yes to confirm",
        )
    if not console.confirm(f"{what}?", default=False):
        raise AdminError(
            "cancelled by operator",
            corrective_action="re-run and confirm, or pass --yes",
            exit_code=EXIT_CONFIRM,
        )


def _recovery_action(args: SimpleNamespace, root: Path, console: Any) -> Optional[int]:
    """Handle ``--reset-to-default`` / ``--rebase-base``; ``None`` = not requested."""
    if not (args.reset_to_default or args.rebase_base):
        return None
    from . import state as state_store

    if args.reset_to_default and args.rebase_base:
        raise AdminError(
            "--reset-to-default and --rebase-base are mutually exclusive",
            corrective_action="pick one: restore the default, or adopt the current file",
        )
    current = state_store.load(root)
    if args.reset_to_default:
        _confirm_destructive(args, console, f"overwrite {COMPOSE_HINT} with the preserved default")
        text = state_store.reset_to_default(root, current)
        console.print(
            f"reset to default: restored {COMPOSE_HINT} from {BASE_COMPOSE_HINT} "
            f"({len(text.encode('utf-8'))} B)"
        )
        return EXIT_OK
    _confirm_destructive(args, console, f"adopt the current {COMPOSE_HINT} as the preserved default")
    state_store.rebase_base(root, current)
    console.print(
        f"rebase base: the current {COMPOSE_HINT} is now the preserved default "
        f"in {BASE_COMPOSE_HINT}"
    )
    return EXIT_OK


def _rollback(report: Any, console: Any) -> None:
    """Undo a completed write: restore every backup, remove every new file."""
    import shutil as _shutil

    for written in reversed(list(getattr(report, "written", []))):
        try:
            if written.backup is not None and Path(written.backup).is_file():
                _shutil.copy2(written.backup, written.path)
            elif written.created and Path(written.path).exists():
                Path(written.path).unlink()
        except OSError:  # pragma: no cover - best effort
            console.print(f"  could not restore {written.path}")


def _compose_validation_hook(root: Path, report: Any, console: Any) -> None:
    """Optional ``docker compose config`` check of the file that was just written.

    When the docker binary is missing the skip is announced explicitly - a check
    that silently did not run is worse than no check. When it rejects the
    document, every file this run wrote is rolled back, so the prior Compose
    stays on disk (and in its ``.bak``).
    """
    from . import state as state_store

    status, detail = state_store.validate_compose(state_store.compose_path(root), root)
    if status == "skipped":
        console.print(f"note: {state_store.DOCKER_SKIP_MESSAGE}")
        return
    if status == "ok":
        console.print(f"note: {state_store.DOCKER_OK_MESSAGE}")
        return
    _rollback(report, console)
    raise state_store.ComposeValidationError(
        "docker compose config rejected the generated Compose; every file written "
        "by this apply has been rolled back",
        file=str(state_store.compose_path(root)),
        details=[line for line in (detail or "").splitlines() if line][:20],
        corrective_action="fix the config (or the preserved default) and re-run apply",
    )


def cmd_apply_deployment(args: SimpleNamespace, root: Path, path: Path) -> int:
    """Validate, confirm, then write everything atomically with rollback."""
    from . import state as state_store
    from . import validate
    from .preview import apply_plan, build_plan, load_deployment_file, save_deployment_file

    console = _console(args)
    recovery = _recovery_action(args, root, console)
    if recovery is not None:
        return recovery

    deployment = load_deployment_file(path)
    if args.set:
        from .model import Deployment

        data = _apply_deployment_overrides(deployment.to_dict(include_secrets=True), args.set)
        deployment = Deployment.from_dict(data)

    errors = validate.validate_deployment(deployment, config_file=str(path))
    if errors:
        print(f"{len(errors)} problem(s) in {path}:", file=sys.stderr)
        print(validate.format_errors(errors), file=sys.stderr)
        return EXIT_INVALID

    _confirm_apply(args, console)

    # The canonical default is preserved *before the first transformation*, and
    # only if it is not already there; then the Compose on disk is checked
    # against what this tool last generated. Both happen before any write, so a
    # drift stop leaves every file untouched.
    previous_state = state_store.load(root)
    if not args.dry_run:
        state_store.preserve_base(root, deployment=deployment)
    state_store.check_drift(root, previous_state, deployment)

    if args.set and not args.dry_run:
        save_deployment_file(path, deployment)

    plan, _bundle = build_plan(deployment, root, template_root=args.template_root)
    report = apply_plan(plan, overwrite=True, dry_run=args.dry_run)
    verb = "would write" if report.dry_run else "wrote"
    console.print(f"{verb} {len(report.written)} file(s):")
    for written in report.written:
        console.print(f"  {written.summary(root)}")
    if not report.dry_run:
        _compose_validation_hook(root, report, console)
    console.print("")
    console.print("Next steps (clams-admin never runs docker to bring these up):")
    console.print("  ./clamsctl rebuild")
    console.print("  ./clamsctl status")
    return EXIT_OK


def cmd_configure_deployment(args: SimpleNamespace, root: Path, path: Path) -> int:
    """Run the wizard (or write defaults non-interactively) and save the document."""
    from .model import Deployment
    from .preview import load_deployment_file, save_deployment_file
    from .wizard import ensure_tokens, run_wizard, sync_executors

    console = _console(args)
    interactive = not args.non_interactive
    if interactive and not sys.stdin.isatty() and not args.config:
        raise AdminError(
            "the configure wizard needs a terminal (stdin is not a TTY)",
            corrective_action=(
                "re-run with --non-interactive to accept defaults, or pass --config PATH "
                "to write a specific file"
            ),
        )

    if path.is_file():
        deployment = load_deployment_file(path)
    else:
        from .adminconfig import default_deployment

        deployment = default_deployment(root)

    if interactive and (sys.stdin.isatty() or args.config):
        def _preview(current: Deployment) -> str:
            from .preview import describe

            try:
                return describe(current, root, template_root=args.template_root)
            except AdminError as exc:
                return format_error(exc)

        action, deployment = run_wizard(deployment, console, preview_fn=_preview)
        if action != "apply":
            console.print("configure cancelled; nothing was written.")
            return EXIT_OK

    data = deployment.to_dict(include_secrets=True)
    if args.set:
        _apply_deployment_overrides(data, args.set)
    sync_executors(data)
    ensure_tokens(data)
    written = save_deployment_file(path, Deployment.from_dict(data))
    console.print(f"config written: {written}")
    console.print("next: clams-admin preview && clams-admin apply --yes")
    return EXIT_OK


# --------------------------------------------------------------------------
# dispatch
# --------------------------------------------------------------------------
_DEPLOYMENT_HANDLERS = {
    "configure": cmd_configure_deployment,
    "validate": cmd_validate_deployment,
    "preview": cmd_preview_deployment,
    "apply": cmd_apply_deployment,
}


def run(args: SimpleNamespace) -> int:
    """Dispatch one parsed command to the right flow."""
    root, path, flavour = resolve_target(args)
    if flavour == "deployment":
        return _DEPLOYMENT_HANDLERS[args.command](args, root, path)

    from .commands import cmd_apply, cmd_configure, cmd_preview, cmd_validate

    legacy = {
        "configure": cmd_configure,
        "validate": cmd_validate,
        "preview": cmd_preview,
        "apply": cmd_apply,
    }
    return legacy[args.command](args)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point used by ``python -m clams_admin`` and the console script."""
    parser = build_parser()
    try:
        parsed = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:  # --help / --version / argparse errors
        return int(exc.code or 0)

    args = _normalise(parsed)
    if not args.command:
        parser.print_help()
        return EXIT_OK

    try:
        return run(args)
    except AdminError as exc:
        print(format_error(exc), file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        print("interrupted", file=sys.stderr)
        return 130
    except OSError as exc:
        print(format_error(AdminError(str(exc), corrective_action="check file permissions")),
              file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
