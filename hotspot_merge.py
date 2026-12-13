#!/usr/bin/env python3
"""Hotspot merge driver for known hotspot files (package.json manifests).

Registered as a named git merge driver (``merge.clams-json``) and mapped in
``.gitattributes`` so git invokes this module as an external merge driver for
files that land on every branch and collide constantly:

    git config merge.clams-json.name "Clams hotspot JSON merge driver"
    git config merge.clams-json.driver \
        "python3 <repo>/hotspot_merge.py %A %O %B"

CLI contract (git external merge driver):
    hotspot_merge.py <A> <O> <B>
        <A>  ours / current version  — also the output file; the merged
             result is written back here
        <O>  base / common ancestor
        <B>  theirs / other version
    Exit 0  -> merge succeeded, <A> holds the result.
    Exit 1  -> unresolvable (bad JSON, non-object document); git falls back
               to its normal conflict handling.

Merge semantics for JSON manifests:
  * The four npm dependency maps (dependencies, devDependencies,
    peerDependencies, optionalDependencies) are unioned across base/ours/
    theirs.
  * A same-key version collision is resolved deterministically by semver
    comparison (the higher version wins), never by side preference: swapping
    ours and theirs yields the same result.
  * All other top-level keys are preserved from theirs.
  * Output is serialized with sorted keys and fixed formatting, so the same
    inputs always produce byte-identical output regardless of merge
    direction.

Prerelease/build metadata and exotic ranges (``file:``, ``workspace:*``) are
compared on their numeric core; ties fall back to a lexicographic tiebreak,
which keeps the result deterministic and direction-independent.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

#: Top-level keys whose values are dependency maps to union.
DEPENDENCY_SECTIONS = (
    "dependencies",
    "devDependencies",
    "peerDependencies",
    "optionalDependencies",
)

#: Conflict markers git would emit if the builtin merge ran instead.
CONFLICT_MARKERS = ("<<<<<<<", "=======", ">>>>>>>")

_SEMVER_CORE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def version_key(version: object) -> tuple:
    """Return a deterministic sort key for a version/range string.

    Parseable versions sort by their numeric ``(major, minor, patch)`` core;
    unparseable strings sort below any parseable version. The raw string is
    the final tiebreak, so the ordering is total and independent of which side
    a version came from.
    """
    text = str(version)
    match = _SEMVER_CORE.search(text)
    if match:
        major = int(match.group(1))
        minor = int(match.group(2) or 0)
        patch = int(match.group(3) or 0)
        return (1, major, minor, patch, text)
    return (0, 0, 0, 0, text)


def higher_semver(left: str, right: str) -> str:
    """Return whichever of ``left``/``right`` has the higher semver core.

    Symmetric: ``higher_semver(a, b) == higher_semver(b, a)`` for all inputs.
    """
    return left if version_key(left) >= version_key(right) else right


def merge_dependency_maps(
    base: dict, ours: dict, theirs: dict
) -> dict:
    """Three-way union of dependency maps with deterministic collision rules.

    For each package name mentioned by any side:
      * both sides agree (or only one side has it and it matches base) -> that
        value;
      * one side deleted it and the other left it at base -> deleted;
      * one side changed it and the other left it at base -> the change;
      * both sides changed it to different versions -> the higher semver.
    """
    merged: dict = {}
    names = set(base) | set(ours) | set(theirs)
    for name in sorted(names):
        b = base.get(name)
        o = ours.get(name)
        t = theirs.get(name)
        if o is not None and t is not None:
            if o == t or t == b:
                merged[name] = o
            elif o == b:
                merged[name] = t
            else:
                merged[name] = higher_semver(o, t)
        elif o is not None:
            # theirs deleted it: keep ours only if ours changed it from base
            if o != b:
                merged[name] = o
        elif t is not None:
            if t != b:
                merged[name] = t
        # both absent -> deleted on both sides
    return merged


def _dependency_map(document: dict, section: str) -> dict:
    value = document.get(section)
    return value if isinstance(value, dict) else {}


def merge_package_json(base: dict, ours: dict, theirs: dict) -> dict:
    """Merge three parsed package.json documents into one dict.

    Other top-level keys are preserved from ``theirs``; dependency maps are
    unioned with deterministic collision resolution.
    """
    merged = dict(theirs)
    for section in DEPENDENCY_SECTIONS:
        present = any(section in doc for doc in (base, ours, theirs))
        if not present:
            continue
        section_merged = merge_dependency_maps(
            _dependency_map(base, section),
            _dependency_map(ours, section),
            _dependency_map(theirs, section),
        )
        if section_merged:
            merged[section] = section_merged
        else:
            merged.pop(section, None)
    return merged


def serialize(document: dict) -> str:
    """Stable serialization: sorted keys, 2-space indent, trailing newline.

    Byte-identical for the same inputs regardless of merge direction.
    """
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def merge_texts(base_text: str, ours_text: str, theirs_text: str) -> str:
    """Parse three JSON texts and return the merged, serialized text."""
    base = json.loads(base_text)
    ours = json.loads(ours_text)
    theirs = json.loads(theirs_text)
    for name, document in (("base", base), ("ours", ours), ("theirs", theirs)):
        if not isinstance(document, dict):
            raise ValueError(f"{name} is not a JSON object")
    return serialize(merge_package_json(base, ours, theirs))


def main(argv: list[str] | None = None) -> int:
    """CLI wrapper: ``hotspot_merge.py <A> <O> <B>`` (git merge-driver order)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) not in (3, 4):  # 4th arg may be git's %P path (ignored)
        print(
            "usage: hotspot_merge.py <ours-file> <base-file> <theirs-file> [path]",
            file=sys.stderr,
        )
        return 2
    ours_path, base_path, theirs_path = (Path(p) for p in args[:3])
    try:
        merged_text = merge_texts(
            base_path.read_text(encoding="utf-8"),
            ours_path.read_text(encoding="utf-8"),
            theirs_path.read_text(encoding="utf-8"),
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"hotspot_merge: refusing to merge ({exc})", file=sys.stderr)
        return 1
    ours_path.write_text(merged_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
