"""#519/#517 static half: exactly one classification module, no second copy.

``test_taxonomy.py`` pins the invariant at runtime (the gate path's
``classify_gate_failure`` IS the taxonomy function). This module pins the
same acceptance-criteria grep statically, over source text and the AST, so a
future re-inline of any classification symbol — not just the three the
runtime identity check covers — fails the suite instead of silently
re-splitting the taxonomy:

* every classification symbol is *defined* in exactly one module
  (``clams.taxonomy``) across all of ``src/clams``;
* both consumer paths (the gate path and the postmortem path) *import* that
  one module — no consumer imports classification names from anywhere else;
* no shell script under ``scripts/`` re-derives the exit-137 /
  command-not-found classification in code;
* no gate/postmortem module compares against a bare ``127``/``137`` literal —
  decision sites must name the taxonomy constants, not re-type their values.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from clams import taxonomy

SRC = Path(__file__).resolve().parents[2] / "src" / "clams"
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

#: symbols that make up the env/infra-vs-task classification API; each must
#: have exactly one definition site in the whole package
CLASSIFICATION_SYMBOLS = (
    "FAILURE_CODE",
    "FAILURE_ENVIRONMENT",
    "FAILURE_INCONCLUSIVE",
    "FAILURE_CLASSES",
    "ENV_EXIT_CODE",
    "HARNESS_KILL_EXIT",
    "MISSING_TOOL_RE",
    "is_environment_failure",
    "classify_harness_kill",
    "classify_gate_failure",
    "classify_postmortem_failure",
    "detect_infra_kind",
    "classify_provider_error",
    "register_failure_mode",
)


def _definition_sites() -> dict[str, list[str]]:
    """Map each classification symbol to the files that define it (AST-level).

    Imports and references do not count as definitions — only module-level
    ``def``/``class``/assignment targets and ``__all__``-style bindings.
    """
    sites: dict[str, list[str]] = {name: [] for name in CLASSIFICATION_SYMBOLS}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            names: list[str] = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.append(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.append(node.target.id)
            for name in names:
                if name in sites:
                    sites[name].append(path.name)
    return sites


def test_taxonomy_single_source_every_symbol_defined_once():
    sites = _definition_sites()
    offenders = {name: files for name, files in sites.items() if files != ["taxonomy.py"]}
    assert not offenders, (
        "classification symbols must be defined exactly once, in "
        f"src/clams/taxonomy.py; offenders: {offenders}"
    )


def test_taxonomy_single_source_gate_and_postmortem_import_the_one_module():
    """Both consumer paths import classification from ``clams.taxonomy`` only.

    The gate path reaches it through ``executor/evidence.py`` (which
    re-exports for ``gate_verdict`` and the runner); the postmortem path
    imports the module directly. Neither may import these names from any
    other module — that would be a second source of truth.
    """
    gate = (SRC / "executor" / "evidence.py").read_text(encoding="utf-8")
    postmortem = (SRC / "postmortem" / "report.py").read_text(encoding="utf-8")

    def imported_from(source: str) -> dict[str, str]:
        found: dict[str, str] = {}
        for node in ast.parse(source).body:
            if isinstance(node, ast.ImportFrom):
                module = ("." * node.level) + (node.module or "")
                for alias in node.names:
                    if alias.name in CLASSIFICATION_SYMBOLS:
                        found[alias.name] = module
                    elif alias.name == "taxonomy" and module == "..":
                        # ``from .. import taxonomy`` — the module object
                        # itself, resolved to clams.taxonomy
                        found["taxonomy"] = "clams.taxonomy"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "taxonomy" or alias.name.endswith(".taxonomy"):
                        found[alias.name] = "clams.taxonomy"
        return found

    gate_imports = imported_from(gate)
    pm_imports = imported_from(postmortem)

    # the gate path imports its classification names from ..taxonomy
    assert gate_imports, "gate path imports no classification symbols"
    assert set(gate_imports.values()) == {"..taxonomy"}, gate_imports
    # the postmortem path imports the shared module itself
    assert "taxonomy" in pm_imports or any(
        v == "clams.taxonomy" for v in pm_imports.values()
    ), pm_imports
    # and the module both resolve to is the one object
    assert taxonomy.__name__ == "clams.taxonomy"


def test_taxonomy_single_source_no_scripts_rederive_classification():
    """No shell script re-derives the exit-137 / missing-tool classification.

    #529 generalized ``pre-gate-semantics.sh``; scripts may *reference* the
    taxonomy in messages but must not carry a second code copy of the
    classification (a bare ``137`` in prose is fine; a comparison is not).
    """
    code_re = re.compile(r"(?:-eq\s+137|==\s*137|\b137\s*-eq|\bexit[_ ]?code\s*(?:-eq|==)\s*137)")
    offenders = []
    for sh in sorted(SCRIPTS.glob("*.sh")):
        text = sh.read_text(encoding="utf-8", errors="replace")
        # strip comment lines before scanning for code
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        if code_re.search(code):
            offenders.append(sh.name)
    assert not offenders, f"scripts re-deriving exit-137 classification: {offenders}"


#: the gate and postmortem paths — the acceptance-criteria grep scope. A bare
#: exit-127/137 comparison here is a second inline copy of the taxonomy even
#: when it names no classification symbol, so decision sites must import
#: ``ENV_EXIT_CODE`` / ``HARNESS_KILL_EXIT`` instead of re-typing the values.
CLASSIFICATION_CONSUMERS = (
    "executor/evidence.py",
    "executor/runner.py",
    "gate_verdict.py",
    "gate_env_setup.py",
    "gate_add_tests.py",
    "gate_baseline.py",
    "gate_changed_since.py",
    "postmortem/report.py",
    "db/repo_tasks.py",
    "db/repo_attempts.py",
)


def test_taxonomy_single_source_no_bare_exit_literals_at_decision_sites():
    offenders: list[str] = []
    for rel in CLASSIFICATION_CONSUMERS:
        path = SRC / rel
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                if any(isinstance(o, ast.Constant) and o.value in (127, 137)
                       for o in operands):
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "bare exit-127/137 literals at decision sites are a second inline "
        "copy of the taxonomy; import ENV_EXIT_CODE/HARNESS_KILL_EXIT from "
        f"clams.taxonomy instead; offenders: {offenders}"
    )
