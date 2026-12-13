"""Unit tests for the hotspot merge driver (hotspot_merge.py).

Covers the acceptance behaviors of the package.json hotspot merge:
  * disjoint dependency additions merge as a union,
  * same-key different-version collisions resolve to the higher semver,
  * output dependency keys are sorted,
  * swapping ours/theirs yields the same dependency set (and bytes),
  * no conflict markers appear in the output,
plus the CLI wrapper contract git relies on.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:  # allow bare `pytest` from any cwd
    sys.path.insert(0, str(REPO_ROOT))

import hotspot_merge  # noqa: E402

DRIVER = REPO_ROOT / "hotspot_merge.py"


def _pkg(**sections: dict) -> str:
    return json.dumps({k: v for k, v in sections.items()})


def test_disjoint_dependency_additions_merge_as_union():
    base = _pkg(dependencies={"left-pad": "^1.0.0"})
    ours = _pkg(dependencies={"left-pad": "^1.0.0", "ours-only": "^2.1.0"})
    theirs = _pkg(dependencies={"left-pad": "^1.0.0", "theirs-only": "~0.5.2"})

    merged = json.loads(hotspot_merge.merge_texts(base, ours, theirs))

    assert merged["dependencies"] == {
        "left-pad": "^1.0.0",
        "ours-only": "^2.1.0",
        "theirs-only": "~0.5.2",
    }


def test_same_key_different_version_resolves_to_higher_semver():
    base = _pkg(dependencies={"react": "^18.0.0"})
    ours = _pkg(dependencies={"react": "^18.2.0"})
    theirs = _pkg(dependencies={"react": "^18.10.0"})

    merged = json.loads(hotspot_merge.merge_texts(base, ours, theirs))

    # 18.10.0 > 18.2.0 numerically, not lexicographically.
    assert merged["dependencies"]["react"] == "^18.10.0"


def test_higher_semver_wins_regardless_of_which_side_has_it():
    base = _pkg(devDependencies={"vitest": "^3.0.0"})
    ours_low = _pkg(devDependencies={"vitest": "^3.2.4"})
    theirs_high = _pkg(devDependencies={"vitest": "^4.0.1"})

    forward = json.loads(hotspot_merge.merge_texts(base, ours_low, theirs_high))
    backward = json.loads(hotspot_merge.merge_texts(base, theirs_high, ours_low))

    assert forward["devDependencies"]["vitest"] == "^4.0.1"
    assert backward["devDependencies"]["vitest"] == "^4.0.1"


def test_output_dependency_keys_are_sorted():
    base = _pkg()
    ours = _pkg(
        dependencies={"zeta": "^1.0.0", "alpha": "^2.0.0", "mid": "^0.1.0"},
        devDependencies={"tools": "^9.0.0"},
    )
    theirs = _pkg(
        dependencies={"beta": "^3.0.0"},
        devDependencies={"runner": "^1.0.0", "assert": "^0.2.0"},
    )

    merged_text = hotspot_merge.merge_texts(base, ours, theirs)
    pairs = json.loads(merged_text, object_pairs_hook=list)
    sections = dict(pairs)

    for section in ("dependencies", "devDependencies"):
        keys = [key for key, _ in dict(sections[section]).items()]
        assert keys == sorted(keys), f"{section} keys not sorted: {keys}"


def test_swapping_sides_yields_same_dependency_set_and_bytes():
    base = _pkg(dependencies={"shared": "^1.0.0"}, devDependencies={"dev-a": "^1.0.0"})
    ours = _pkg(
        dependencies={"shared": "^1.4.0", "ours-extra": "^0.3.1"},
        devDependencies={"dev-a": "^1.0.0", "ours-dev": "^2.0.0"},
    )
    theirs = _pkg(
        dependencies={"shared": "^1.7.2", "theirs-extra": "^0.9.0"},
        devDependencies={"dev-a": "^1.2.0"},
    )

    forward = hotspot_merge.merge_texts(base, ours, theirs)
    backward = hotspot_merge.merge_texts(base, theirs, ours)

    assert json.loads(forward)["dependencies"] == json.loads(backward)["dependencies"]
    assert json.loads(forward)["devDependencies"] == json.loads(backward)["devDependencies"]
    # Stable serialization: byte-identical output for swapped directions.
    assert forward == backward


def test_no_conflict_markers_in_output():
    base = _pkg(dependencies={"pkg": "^1.0.0"})
    ours = _pkg(dependencies={"pkg": "^1.2.0", "ours-only": "^0.1.0"})
    theirs = _pkg(dependencies={"pkg": "^2.0.0", "theirs-only": "^0.2.0"})

    merged_text = hotspot_merge.merge_texts(base, ours, theirs)

    for marker in ("<<<<<<<", "=======", ">>>>>>>"):
        assert marker not in merged_text
    # Output is valid JSON, which structurally cannot hold conflict markers.
    json.loads(merged_text)


def test_other_top_level_keys_preserved_from_theirs():
    base = json.dumps({"name": "clams", "version": "1.0.0", "private": False})
    ours = json.dumps({"name": "clams", "version": "1.1.0", "private": True})
    theirs = json.dumps({"name": "clams", "version": "2.0.0", "private": True, "extra": "kept"})

    merged = json.loads(hotspot_merge.merge_texts(base, ours, theirs))

    assert merged["version"] == "2.0.0"  # theirs wins for non-dependency keys
    assert merged["extra"] == "kept"


def test_cli_wrapper_writes_merged_result_to_ours_file(tmp_path):
    base = tmp_path / "base.json"
    ours = tmp_path / "ours.json"
    theirs = tmp_path / "theirs.json"
    base.write_text(_pkg(dependencies={"shared": "^1.0.0"}))
    ours.write_text(_pkg(dependencies={"shared": "^1.0.0", "ours-only": "^1.0.0"}))
    theirs.write_text(_pkg(dependencies={"shared": "^1.3.0", "theirs-only": "^2.0.0"}))

    result = subprocess.run(
        [sys.executable, str(DRIVER), str(ours), str(base), str(theirs)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    merged = json.loads(ours.read_text())
    assert merged["dependencies"] == {
        "shared": "^1.3.0",
        "ours-only": "^1.0.0",
        "theirs-only": "^2.0.0",
    }


def test_cli_wrapper_reports_conflict_on_invalid_json(tmp_path):
    base = tmp_path / "base.json"
    ours = tmp_path / "ours.json"
    theirs = tmp_path / "theirs.json"
    base.write_text(_pkg())
    ours.write_text("{not json")
    theirs.write_text(_pkg())

    result = subprocess.run(
        [sys.executable, str(DRIVER), str(ours), str(base), str(theirs)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "hotspot_merge" in result.stderr
