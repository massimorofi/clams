#!/usr/bin/env python3
"""Generate and validate the Gortex decoupling build plan.

Default mode writes a plan JSON object to gortex_decoupling_plan.json in the
current directory. ``--validate <file>`` loads a plan file and exits non-zero
with a descriptive error on any structural violation.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PLAN_FILENAME = "gortex_decoupling_plan.json"
MIN_TASKS = 1
MAX_TASKS = 5


def build_plan() -> dict:
    tasks = [
        {
            "title": "Inventory Gortex coupling points",
            "objective": (
                "Enumerate every module that imports or calls Gortex APIs so the "
                "decoupling surface is fully mapped before any code moves."
            ),
            "acceptance": (
                "A coupling report lists each import site, the API used and the "
                "owning subsystem; no direct Gortex import remains unaccounted for."
            ),
            "run": [
                "python3 -m gortex_analyze --export-coupling reports/gortex_coupling.json",
                "grep -rn 'import gortex' src/ | tee reports/gortex_imports.txt",
            ],
            "writable": ["reports/gortex_coupling.json", "reports/gortex_imports.txt"],
            "forbidden": ["src/", "migrations/"],
            "depends_on": [],
        },
        {
            "title": "Introduce a Gortex adapter interface",
            "objective": (
                "Define a thin internal adapter layer that exposes only the Gortex "
                "capabilities the codebase actually needs."
            ),
            "acceptance": (
                "src/clams/gortex_adapter.py defines the interface, has unit tests, "
                "and no other module imports Gortex directly after the seam lands."
            ),
            "run": [
                "python3 -m pytest tests/test_gortex_adapter.py",
            ],
            "writable": ["src/clams/gortex_adapter.py", "tests/test_gortex_adapter.py"],
            "forbidden": ["migrations/", "docker-compose.yml"],
            "depends_on": [1],
        },
        {
            "title": "Migrate call sites behind the adapter",
            "objective": (
                "Rewrite every inventoried call site to go through the adapter "
                "instead of touching Gortex APIs directly."
            ),
            "acceptance": (
                "All call sites from the coupling report use the adapter; the full "
                "test suite passes with no direct Gortex imports outside the adapter."
            ),
            "run": [
                "python3 -m pytest tests/",
                "grep -rn 'import gortex' src/ | grep -v 'gortex_adapter' && exit 1 || true",
            ],
            "writable": ["src/"],
            "forbidden": ["migrations/", ".env", "docker-compose.yml"],
            "depends_on": [2],
        },
        {
            "title": "Remove direct Gortex dependencies",
            "objective": (
                "Drop Gortex from runtime dependencies of the core package so it is "
                "an optional extra wired only through the adapter."
            ),
            "acceptance": (
                "pyproject.toml lists Gortex only under an optional extra; the core "
                "test suite passes with Gortex uninstalled."
            ),
            "run": [
                "python3 -m pytest tests/ -m 'not gortex'",
            ],
            "writable": ["pyproject.toml"],
            "forbidden": ["src/", "migrations/"],
            "depends_on": [3],
        },
        {
            "title": "Add a decoupling regression guard",
            "objective": (
                "Prevent regressions by failing CI when a direct Gortex import "
                "reappears outside the adapter module."
            ),
            "acceptance": (
                "A guard script exits non-zero on any new direct Gortex import and "
                "is wired into the pre-commit checks."
            ),
            "run": [
                "python3 scripts/check_gortex_decoupling.py",
            ],
            "writable": ["scripts/check_gortex_decoupling.py"],
            "forbidden": ["src/", "migrations/"],
            "depends_on": [4],
        },
    ]
    return {"tasks": tasks}


def _non_empty_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_plan(plan) -> list:
    errors = []
    if not isinstance(plan, dict):
        return ["plan must be a JSON object"]
    tasks = plan.get("tasks")
    if not isinstance(tasks, list):
        return ["plan must contain a 'tasks' array"]
    if not MIN_TASKS <= len(tasks) <= MAX_TASKS:
        errors.append(
            f"task count {len(tasks)} outside allowed range {MIN_TASKS}-{MAX_TASKS}"
        )

    seen_titles = {}
    for i, task in enumerate(tasks, 1):
        prefix = f"task {i}"
        if not isinstance(task, dict):
            errors.append(f"{prefix}: must be an object")
            continue
        title = task.get("title")
        if not _non_empty_str(title):
            errors.append(f"{prefix}: title must be a non-empty string")
        elif title in seen_titles:
            errors.append(
                f"{prefix}: duplicate title {title!r} (first seen at task {seen_titles[title]})"
            )
        else:
            seen_titles[title] = i

        for field in ("objective", "acceptance"):
            if not _non_empty_str(task.get(field)):
                errors.append(f"{prefix}: {field} must be a non-empty string")

        for field in ("run", "writable"):
            value = task.get(field)
            if not isinstance(value, list) or not value:
                errors.append(f"{prefix}: {field} must be a non-empty list")

        if not isinstance(task.get("forbidden"), list):
            errors.append(f"{prefix}: forbidden must be a list")

        deps = task.get("depends_on")
        if not isinstance(deps, list):
            errors.append(f"{prefix}: depends_on must be a list")
            continue
        for dep in deps:
            if not _is_int(dep):
                errors.append(f"{prefix}: depends_on entry {dep!r} is not an integer")
            elif dep == i:
                errors.append(f"{prefix}: depends_on references its own index {dep}")
            elif dep > i:
                errors.append(f"{prefix}: depends_on references later index {dep}")
            elif dep < 1:
                errors.append(f"{prefix}: depends_on entry {dep} is not a valid 1-based index")

    errors.extend(_detect_cycles(tasks))
    return errors


def _detect_cycles(tasks) -> list:
    graph = {}
    for i, task in enumerate(tasks, 1):
        if isinstance(task, dict) and isinstance(task.get("depends_on"), list):
            graph[i] = [d for d in task["depends_on"] if _is_int(d)]
        else:
            graph[i] = []

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {node: WHITE for node in graph}
    errors = []

    def visit(node, stack):
        color[node] = GRAY
        for dep in graph.get(node, []):
            if dep not in graph:
                continue
            if color[dep] == GRAY:
                cycle = stack[stack.index(dep):] + [dep] if dep in stack else [dep, node]
                errors.append(
                    "dependency cycle detected: " + " -> ".join(str(x) for x in cycle)
                )
            elif color[dep] == WHITE:
                visit(dep, stack + [dep])
        color[node] = BLACK

    for node in graph:
        if color[node] == WHITE:
            visit(node, [node])
    return errors


def cmd_generate(output_path: Path) -> int:
    plan = build_plan()
    errors = validate_plan(plan)
    if errors:
        for err in errors:
            print(f"generated plan is invalid: {err}", file=sys.stderr)
        return 1
    output_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(plan['tasks'])} task plan to {output_path}")
    return 0


def cmd_validate(path: Path) -> int:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read plan file {path}: {exc}", file=sys.stderr)
        return 1
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"plan file {path} is not valid JSON: {exc}", file=sys.stderr)
        return 1
    errors = validate_plan(plan)
    if errors:
        for err in errors:
            print(f"invalid plan: {err}", file=sys.stderr)
        return 1
    print(f"plan {path} is valid ({len(plan['tasks'])} tasks)")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate or validate the Gortex decoupling build plan."
    )
    parser.add_argument(
        "--validate",
        metavar="FILE",
        help="validate an existing plan file instead of generating one",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=PLAN_FILENAME,
        help=f"output path for generated plan (default: {PLAN_FILENAME})",
    )
    args = parser.parse_args(argv)
    if args.validate:
        return cmd_validate(Path(args.validate))
    return cmd_generate(Path(args.output))


if __name__ == "__main__":
    sys.exit(main())
