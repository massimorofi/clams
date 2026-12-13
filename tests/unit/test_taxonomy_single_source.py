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
* the gate and postmortem modules never compare an exit code against a
  bare ``127``/``137`` literal — the taxonomy symbols are the only source
  of those values at a decision site;
* the error-code vocabulary (``gate:missing_tool``, ``claudio:*``,
  ``infra:*``, the env root-cause prefix) is inlined in no consumer module —
  the gate path, the executor runner and the dispatch DB layer import the
  taxonomy's names instead of re-declaring the strings;
* the coarse infra/config failure-class names (``"infra"``, ``"config"``)
  are inlined at no decision site — the postmortem's attempt scan and the
  dispatch-time producer both use the taxonomy's
  ``POSTMORTEM_INFRA_FAILURE_CLASSES`` / ``FAILURE_CLASS_*`` constants.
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
    # error-code vocabulary (#519): the strings the classification matches on
    "ERROR_CODE_GATE_MISSING_TOOL",
    "ERROR_CODE_GATE_INCONCLUSIVE",
    "ERROR_CODE_CLAUDIO_CONFIG",
    "ERROR_CODE_INFRA_CONFIG",
    "ERROR_CODE_BUDGET_LIMIT",
    "ERROR_CODE_UNAVAILABLE",
    "ERROR_CODE_AUTH",
    "ERROR_CODE_GENERIC",
    "ENV_ROOT_CAUSE_PREFIX",
    "CONFIG_CLASS_ERRORS",
    "INFRA_ERROR_CODES",
    "ENV_CLASS_ERRORS",
    "FAILURE_CLASS_INFRA",
    "FAILURE_CLASS_CONFIG",
    "POSTMORTEM_INFRA_FAILURE_CLASSES",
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


def test_taxonomy_single_source_every_gate_and_postmortem_module_imports_from_the_one_module():
    """The acceptance grep pinned across *all* gate/postmortem modules.

    ``test_taxonomy_single_source_gate_and_postmortem_import_the_one_module``
    checks the two primary consumers (``executor/evidence.py``,
    ``postmortem/report.py``). This pins the same rule for every module the
    acceptance grep spans: a gate or postmortem module may import
    classification names only from ``clams.taxonomy`` — or, for
    ``gate_verdict``, through the documented re-export chain in
    ``executor/evidence`` (which itself imports from the taxonomy). An
    import from any other module is a second source of truth the
    definition-site scan cannot see: the other module would *import* the
    name, not define it, and pass every other pin while silently becoming
    the place the classification is routed through.
    """
    offenders: list[tuple[str, str, str]] = []
    gate_importers: set[str] = set()
    postmortem_importers: set[str] = set()
    for path in GATE_AND_POSTMORTEM_MODULES:
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            side = (postmortem_importers if rel.startswith("postmortem/")
                    else gate_importers)
            if isinstance(node, ast.ImportFrom):
                module = ("." * node.level) + (node.module or "")
                for alias in node.names:
                    if alias.name == "taxonomy" and module in (".", ".."):
                        # ``from .. import taxonomy`` — the module object
                        side.add(rel)
                    elif alias.name in CLASSIFICATION_SYMBOLS:
                        from_taxonomy = module in (
                            "..taxonomy", ".taxonomy", "clams.taxonomy")
                        via_evidence = (rel == "gate_verdict.py"
                                        and module == ".executor.evidence")
                        if not (from_taxonomy or via_evidence):
                            offenders.append((rel, alias.name, module))
                        elif not via_evidence:
                            side.add(rel)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "clams.taxonomy" or alias.name.endswith(".taxonomy"):
                        (postmortem_importers if rel.startswith("postmortem/")
                         else gate_importers).add(rel)
    assert not offenders, (
        "gate/postmortem modules importing classification names from a "
        f"module other than clams.taxonomy: {offenders}"
    )
    # the acceptance half that names both sides: each path imports the one
    # module (directly or through the documented evidence re-export)
    assert gate_importers, "no gate-path module imports clams.taxonomy"
    assert postmortem_importers, "no postmortem-path module imports clams.taxonomy"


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


#: the modules the acceptance-criteria grep covers — the gate path and the
#: postmortem path. They classify through taxonomy symbols, never bare
#: exit-code literals.
GATE_AND_POSTMORTEM_MODULES = (
    SRC / "executor" / "evidence.py",
    SRC / "gate_verdict.py",
    SRC / "gate_env_setup.py",
    SRC / "gate_baseline.py",
    SRC / "gate_add_tests.py",
    SRC / "pre_gate_semantics.py",
    SRC / "fixgate.py",
    *sorted((SRC / "postmortem").glob("*.py")),
)


def test_taxonomy_single_source_no_bare_exit_code_literals_in_gate_modules():
    """Gate/postmortem decision sites use taxonomy symbols, not bare literals.

    A bare ``127``/``137`` comparison in a gate module is a second inline
    copy of the classification logic: the symbol is defined once, but the
    value is re-inlined at the decision site, so a taxonomy change would
    silently fail to propagate. Scanned over the AST so comments and
    docstrings that quote the numbers as prose do not trip the pin.
    """
    classification_codes = (taxonomy.ENV_EXIT_CODE, taxonomy.HARNESS_KILL_EXIT)
    offenders = []
    for path in GATE_AND_POSTMORTEM_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            for operand in (node.left, *node.comparators):
                if (isinstance(operand, ast.Constant)
                        and type(operand.value) is int
                        and operand.value in classification_codes):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, (
        "gate/postmortem modules must compare exit codes through "
        "taxonomy.ENV_EXIT_CODE / taxonomy.HARNESS_KILL_EXIT, not bare "
        f"literals: {sorted(set(offenders))}"
    )


#: the dispatch DB layer binds ``ENV_EXIT_CODE`` from the taxonomy (#519)
#: instead of mirroring the value, so its decision sites are held to the
#: same no-bare-literals rule as the gate path.
DB_LAYER_MODULES = (
    SRC / "db" / "repo_tasks.py",
    SRC / "db" / "repo_attempts.py",
)


def test_taxonomy_single_source_no_bare_exit_code_literals_in_db_layer():
    """The DB layer compares exit codes through the taxonomy, not bare values.

    ``repo_tasks.py`` used to define ``ENV_EXIT_CODE = 127`` as a
    hand-maintained mirror of the gate's value; it now imports the symbol
    from :mod:`clams.taxonomy`. The definition scan above already forbids
    re-defining the symbol anywhere else — this pin forbids the subtler
    regression of re-inlining the *value* at a DB decision site, where a
    taxonomy change would silently fail to propagate.
    """
    classification_codes = (taxonomy.ENV_EXIT_CODE, taxonomy.HARNESS_KILL_EXIT)
    offenders = []
    for path in DB_LAYER_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            for operand in (node.left, *node.comparators):
                if (isinstance(operand, ast.Constant)
                        and type(operand.value) is int
                        and operand.value in classification_codes):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, (
        "db-layer modules must compare exit codes through "
        "taxonomy.ENV_EXIT_CODE / taxonomy.HARNESS_KILL_EXIT, not bare "
        f"literals: {sorted(set(offenders))}"
    )


def test_taxonomy_single_source_db_layer_imports_the_one_module():
    """``db/repo_tasks.py`` binds ENV_EXIT_CODE from clams.taxonomy directly.

    Absence of a bare literal is not enough: the module must actually take
    the value from the single shared source, so the root-cause sentence it
    renders can never drift from what the gate recorded.
    """
    tree = ast.parse((SRC / "db" / "repo_tasks.py").read_text(encoding="utf-8"),
                     filename=str(SRC / "db" / "repo_tasks.py"))
    imported: set[str] = set()
    for node in tree.body:
        if (isinstance(node, ast.ImportFrom) and node.module == "taxonomy"
                and node.level == 2):  # ``from ..taxonomy import ...``
            imported.update(alias.name for alias in node.names)
    assert "ENV_EXIT_CODE" in imported, (
        "db/repo_tasks.py must import ENV_EXIT_CODE from ..taxonomy; "
        f"imports from ..taxonomy: {sorted(imported)}"
    )


#: modules that consume the error-code vocabulary: the gate path, the
#: executor runner, and the dispatch DB layer. Each must import the
#: taxonomy's names, never re-inline the strings.
ERROR_CODE_CONSUMERS = (
    SRC / "executor" / "evidence.py",
    SRC / "executor" / "runner.py",
    SRC / "db" / "repo_attempts.py",
    SRC / "db" / "repo_tasks.py",
)

#: the vocabulary strings that must have exactly one definition site
#: (taxonomy.py) and zero inline copies in the consumer modules
ERROR_CODE_VOCABULARY = (
    taxonomy.ERROR_CODE_GATE_MISSING_TOOL,
    taxonomy.ERROR_CODE_GATE_INCONCLUSIVE,
    taxonomy.ERROR_CODE_CLAUDIO_CONFIG,
    taxonomy.ERROR_CODE_INFRA_CONFIG,
    taxonomy.ERROR_CODE_BUDGET_LIMIT,
    taxonomy.ERROR_CODE_UNAVAILABLE,
    taxonomy.ERROR_CODE_AUTH,
    taxonomy.ERROR_CODE_GENERIC,
    taxonomy.ENV_ROOT_CAUSE_PREFIX,
)


def test_taxonomy_single_source_error_code_vocabulary_defined_once():
    """Every error-code string is defined exactly once, in ``taxonomy.py``."""
    sites = _definition_sites()
    for name in ("ERROR_CODE_GATE_MISSING_TOOL",
                 "ERROR_CODE_GATE_INCONCLUSIVE", "ERROR_CODE_CLAUDIO_CONFIG",
                 "ERROR_CODE_INFRA_CONFIG", "ERROR_CODE_BUDGET_LIMIT",
                 "ERROR_CODE_UNAVAILABLE", "ERROR_CODE_AUTH",
                 "ERROR_CODE_GENERIC", "ENV_ROOT_CAUSE_PREFIX",
                 "CONFIG_CLASS_ERRORS", "INFRA_ERROR_CODES",
                 "ENV_CLASS_ERRORS"):
        assert sites[name] == ["taxonomy.py"], (
            f"{name} must be defined exactly once, in src/clams/taxonomy.py; "
            f"found in: {sites[name]}")


def test_taxonomy_single_source_no_inline_error_code_strings_in_consumers():
    """No consumer module re-inlines an error-code vocabulary string.

    A bare ``"gate:missing_tool"`` (or any other vocabulary string) in a
    consumer is a second inline copy of the classification vocabulary: the
    taxonomy would silently stop propagating if a code ever changed. Scanned
    over the AST so prose that *quotes* a code inside a longer sentence does
    not trip the pin — only a string constant exactly equal to a vocabulary
    value is an offender.
    """
    offenders = []
    for path in ERROR_CODE_CONSUMERS:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant)
                    and type(node.value) is str
                    and node.value in ERROR_CODE_VOCABULARY):
                offenders.append(f"{path.name}:{node.lineno} {node.value!r}")
    assert not offenders, (
        "error-code vocabulary must be imported from clams.taxonomy, never "
        f"re-inlined: {sorted(set(offenders))}"
    )


#: the modules that store or match the coarse infra/config failure classes:
#: the gate and postmortem paths plus the dispatch-time producer. None may
#: re-inline the class names — the taxonomy's constants are the one source.
FAILURE_CLASS_CONSUMERS = (
    *GATE_AND_POSTMORTEM_MODULES,
    SRC / "db" / "repo_attempts.py",
)


def test_taxonomy_single_source_no_inline_failure_class_literals():
    """No decision site re-inlines the bare ``"infra"``/``"config"`` names.

    ``("infra", "config")`` is the env/infra half of the classification:
    the postmortem's attempt scan matched it inline while ``detect_infra_kind``
    matched it again inside the taxonomy — two copies of one decision, free
    to drift. Both now use ``taxonomy.POSTMORTEM_INFRA_FAILURE_CLASSES``,
    and ``repo_attempts.classify_failure`` (the producer of the stored
    values) returns the taxonomy's ``FAILURE_CLASS_*`` constants. Scanned
    over the AST: only a string constant *exactly* equal to a class name is
    an offender, so prose and longer codes (``"infra:config"``) pass.
    """
    class_names = {taxonomy.FAILURE_CLASS_INFRA, taxonomy.FAILURE_CLASS_CONFIG}
    offenders = []
    for path in FAILURE_CLASS_CONSUMERS:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant)
                    and type(node.value) is str
                    and node.value in class_names):
                offenders.append(f"{path.name}:{node.lineno} {node.value!r}")
    assert not offenders, (
        "infra/config failure-class names must come from clams.taxonomy "
        "(POSTMORTEM_INFRA_FAILURE_CLASSES / FAILURE_CLASS_*), never be "
        f"re-inlined: {sorted(set(offenders))}"
    )


def test_taxonomy_postmortem_infra_classes_value_and_consumers():
    """Runtime half: the tuple's value and the postmortem scan agree with it.

    ``detect_infra_kind``'s fallback and the postmortem report's attempt scan
    must classify a row whose stored class is ``infra`` or ``config`` as
    infra, and nothing else by class alone — the behavior both sites relied
    on when the tuple was inlined, pinned against the shared constant.
    """
    assert taxonomy.POSTMORTEM_INFRA_FAILURE_CLASSES == ("infra", "config")
    for cls in taxonomy.POSTMORTEM_INFRA_FAILURE_CLASSES:
        assert taxonomy.detect_infra_kind(failure_class=cls) \
            == taxonomy.INFRA_KIND_OTHER
    for cls in ("gate", "exec", "needs_input", "code", ""):
        assert taxonomy.detect_infra_kind(failure_class=cls) is None
    # the producer returns exactly the names the consumers match
    from clams.db.repo_attempts import classify_failure
    assert classify_failure("failed", True, "claudio:config") \
        == taxonomy.FAILURE_CLASS_CONFIG
    assert classify_failure("failed", True, "claudio:unavailable") \
        == taxonomy.FAILURE_CLASS_INFRA


def test_taxonomy_postmortem_report_infra_classes_is_the_taxonomy_constant():
    """Binding half: the regressed site reads the taxonomy tuple *itself*.

    The base-ref red that made ``python -m pytest -q tests/unit`` exit 1 on
    main was this file's literal scan failing on ``report.py`` line 87, which
    inlined ``("infra", "config")`` until 7961550 routed the match through
    ``taxonomy.POSTMORTEM_INFRA_FAILURE_CLASSES``. The literal scan proves no
    bare names return and the value test proves the tuple's contents, but
    neither pins the binding at that site: a rebuilt copy under different
    names (``INFRA_CLASSES = ("infra",) + ("config",)`` or a renamed
    mirror) would slip past both. Pin identity so the one source is the
    object the postmortem scan actually uses.
    """
    from clams.postmortem import report
    assert report.INFRA_CLASSES is taxonomy.POSTMORTEM_INFRA_FAILURE_CLASSES
