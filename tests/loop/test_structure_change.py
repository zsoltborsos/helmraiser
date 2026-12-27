from __future__ import annotations

import json
from collections import OrderedDict
from pathlib import Path

import pytest

from helmraiser.loop import script_imports, structure_change
from helmraiser.loop.architecture import MAP_PATH
from helmraiser.loop.progress import ProgressProjectError
from helmraiser.loop.structure_change import compare_structure
from tests.loop.test_architecture import PART, SECOND, _commit_map, _put
from tests.loop.test_progress import NOW, _commit_at

EMPTY = {
    "files_added": [],
    "files_removed": [],
    "links_added": [],
    "links_removed": [],
    "dependencies_added": [],
}
FIRST = {"id": "first", "name": "First"}
SECOND_REF = {"id": "second", "name": "Second"}
INVALID_MANIFEST = {"unavailable": "invalid committed pyproject.toml"}
INVALID_PACKAGE = {"unavailable": "invalid committed package.json"}
INVALID_MAP = {"unavailable": "invalid committed architecture map"}


def test_link_changes(tmp_project: Path) -> None:
    mapping = "\n".join(
        f'[parts.{part}]\nname = "Part {part}"\nsummary = "Fixture"\nat = [{i}, 0, 1]\n'
        f'files = ["src/{part}/**"]\n'
        for i, part in enumerate("abcd")
    )
    before = _commit_map(
        tmp_project,
        mapping,
        {
            "src/a/main.py": "import src.b.main\nimport src.c.main\n",
            "src/a/extra.py": "pass\n",
            "src/b/main.py": "import src.c.main\n",
            "src/c/main.py": "import src.b.main\n",
            "src/d/main.py": "pass\n",
        },
    )
    _put(tmp_project, "src/a/main.py", "import src.b.main\n")
    _put(tmp_project, "src/a/extra.py", "import src.b.main\n")
    _put(tmp_project, "src/b/main.py", "import src.a.main\nimport src.c.main\n")
    _put(tmp_project, "src/d/main.py", "import src.a.main\n")
    after = _commit_at(tmp_project, "Change imports", NOW)
    a, b, c, d = ({"id": part, "name": f"Part {part}"} for part in "abcd")
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "links_added": [
            {"from": b, "to": a, "mutual": True},
            {"from": d, "to": a, "mutual": False},
        ],
        "links_removed": [{"from": a, "to": c}],
    }


def test_shared_script_blob_is_scanned_once(tmp_project: Path, monkeypatch) -> None:
    shared = 'import "./sub/target";'
    old = "export const value = 1;"
    new = "export const value = 2;"
    before = _commit_map(
        tmp_project,
        PART.replace('"src/pkg/a.py"', '"src/pkg/a.py", "src/pkg/a.js"') + SECOND,
        {"src/pkg/a.py": "pass\n", "src/pkg/a.js": shared, "src/pkg/sub/target.ts": old},
    )
    _put(tmp_project, "src/pkg/a.py", "# Trigger comparison\n")
    _put(tmp_project, "src/pkg/sub/target.ts", new)
    after = _commit_at(tmp_project, "Update source", NOW)
    scanned = []
    scan = script_imports.scan_imports

    def spy(text):
        scanned.append(text)
        return scan(text)

    monkeypatch.setattr(script_imports, "_scan_cache", OrderedDict())
    monkeypatch.setattr(script_imports, "scan_imports", spy)
    assert compare_structure(tmp_project, before, after) is None
    assert scanned == [shared, old, new]


def test_script_scan_cache_evicts_least_recently_used(monkeypatch) -> None:
    monkeypatch.setattr(script_imports, "_scan_cache", OrderedDict())
    monkeypatch.setattr(script_imports, "_SCAN_CACHE_SIZE", 2)
    first = b'import "./a";'
    invalid = b"\xff"
    assert script_imports.scan_blob("a", first) == ("./a",)
    assert script_imports.scan_blob("b", invalid) is None
    assert script_imports.scan_blob("a", first) == ("./a",)
    assert script_imports.scan_blob("c", b"") == ()
    assert list(script_imports._scan_cache.items()) == [("a", ("./a",)), ("c", ())]


def test_file_changes_use_the_last_map(tmp_project: Path) -> None:
    before = _commit_map(
        tmp_project,
        PART.replace('"src/pkg/a.py"', '"src/pkg/a.py", "src/pkg/gone.py"') + SECOND,
        {
            "src/pkg/a.py": "import src.pkg.sub.stable\n",
            "src/pkg/gone.py": "pass\n",
            "src/pkg/sub/old.py": "pass\n",
            "src/pkg/sub/stable.py": "pass\n",
        },
    )
    _put(tmp_project, "tests/test_new.py", "pass\n")
    test_only = _commit_at(tmp_project, "Add a test outside the source roots", NOW - 1)
    assert compare_structure(tmp_project, before, test_only) is None

    (tmp_project / "src/pkg/gone.py").unlink()
    (tmp_project / "src/pkg/sub/old.py").rename(tmp_project / "src/pkg/sub/renamed.py")
    after = _commit_map(
        tmp_project,
        PART.replace("parts.first", "parts.renamed")
        .replace('"First"', '"Renamed"')
        .replace('"src/pkg/a.py"', '"src/pkg/a.py", "src/pkg/new.py"')
        + SECOND.replace('"Second"', '"Other"'),
        {"src/pkg/new.py": "pass\n", "src/pkg/unclaimed.py": "pass\n"},
    )
    other = {"id": "second", "name": "Other"}
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "files_added": [
            {"path": "src/pkg/new.py", "part": {"id": "renamed", "name": "Renamed"}},
            {"path": "src/pkg/sub/renamed.py", "part": other},
            {"path": "src/pkg/unclaimed.py", "part": None},
        ],
        "files_removed": [
            {"path": "src/pkg/gone.py", "part": None},
            {"path": "src/pkg/sub/old.py", "part": other},
        ],
    }


def test_script_file_and_link_changes(tmp_project: Path) -> None:
    before = _commit_map(
        tmp_project,
        PART.replace("a.py", "a.js") + SECOND,
        {"src/pkg/a.js": "export {};", "src/pkg/sub/worker.ts": 'import "../a";'},
    )
    _put(tmp_project, "src/pkg/a.js", 'import "./sub/new.js";')
    _put(tmp_project, "src/pkg/sub/worker.ts", "export {};")
    _put(tmp_project, "src/pkg/sub/new.tsx", "export {};")
    after = _commit_at(tmp_project, "Change script file and imports", NOW)
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "files_added": [{"path": "src/pkg/sub/new.tsx", "part": SECOND_REF}],
        "links_added": [{"from": FIRST, "to": SECOND_REF, "mutual": False}],
        "links_removed": [{"from": SECOND_REF, "to": FIRST}],
    }


@pytest.mark.parametrize("config", ["tsconfig.app.json", "jsconfig.json"])
def test_alias_only_changes_links(tmp_project: Path, config: str) -> None:
    third = SECOND.replace("second", "third").replace("Second", "Third")
    third = third.replace("[2, 0, 1]", "[3, 0, 1]").replace("src/pkg/sub/**", "src/pkg/other/**")
    before = _commit_map(
        tmp_project,
        PART.replace("a.py", "a.ts") + SECOND + third,
        {
            "src/pkg/a.ts": 'export * from "choice";',
            "src/pkg/sub/worker.ts": "export {};",
            "src/pkg/other/worker.ts": "export {};",
            config: '{"compilerOptions":{"paths":{"choice":["src/pkg/sub/worker"]}}}',
        },
    )
    _put(tmp_project, config, '{"compilerOptions":{"paths":{"choice":["src/pkg/other/worker"]}}}')
    after = _commit_at(tmp_project, "Redirect alias", NOW)
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "links_added": [{"from": FIRST, "to": {"id": "third", "name": "Third"}, "mutual": False}],
        "links_removed": [{"from": FIRST, "to": SECOND_REF}],
    }


def test_first_map_and_missing_map(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(tmp_project, "src/pkg/a.py", "import src.pkg.sub.b\n")
    _put(tmp_project, "src/pkg/sub/b.py", "pass\n")
    before = _commit_at(tmp_project, "Establish baseline source", NOW - 2)
    first_map = _commit_map(tmp_project, PART + SECOND, {"src/pkg/sub/new.py": "pass\n"})
    assert compare_structure(tmp_project, before, first_map) == {
        **EMPTY,
        "files_added": [{"path": "src/pkg/sub/new.py", "part": SECOND_REF}],
    }

    (tmp_project / MAP_PATH).unlink()
    _put(tmp_project, "src/pkg/sub/new.py", "import src.pkg.a\n")
    _put(tmp_project, "pyproject.toml", "not valid TOML")
    after = _commit_at(tmp_project, "Remove map and edit source", NOW - 1)
    _put(tmp_project, MAP_PATH, PART + SECOND)
    real_read = structure_change._read_tree
    reads = []

    def read_newer(repo: Path, commit: str) -> dict[str, tuple[bytes, str]]:
        reads.append(commit)
        return real_read(repo, commit)

    monkeypatch.setattr(structure_change, "_read_tree", read_newer)
    assert compare_structure(tmp_project, first_map, after) is None
    assert reads == [after]


def test_dependency_names(tmp_project: Path) -> None:
    before = _commit_map(
        tmp_project,
        PART,
        {"pyproject.toml": '[project]\ndependencies = ["same__name>=1", "Moving"]\n'},
    )
    _put(
        tmp_project,
        "pyproject.toml",
        '[project]\ndependencies = ["Same.Name>=2", "Some..._API[cli] @ https://example.test/a"]\n'
        '[project.optional-dependencies]\ncheck = ["New_Opt (>=1); python_version > \'3.0\'", "moving"]\n',
    )
    after = _commit_at(tmp_project, "Add dependencies", NOW - 1)
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "dependencies_added": ["new-opt", "some-api"],
    }
    manifest = tmp_project / "pyproject.toml"
    manifest.write_text(manifest.read_text().replace("Name>=2", "Name>=3"))
    version_only = _commit_at(tmp_project, "Update dependency version", NOW)
    assert compare_structure(tmp_project, after, version_only) is None


def test_nested_poetry_dependency_names(tmp_project: Path) -> None:
    manifest = "backend/pyproject.toml"
    before = _commit_map(
        tmp_project,
        PART.replace("src/pkg/a.py", "backend/src/main.py"),
        {
            "backend/src/main.py": "pass\n",
            manifest: '[project]\ndependencies = ["same__name>=1"]\n',
        },
    )
    _put(
        tmp_project,
        manifest,
        """[project]
        dependencies = ["PEP_Package"]
        [tool.poetry.dependencies]
        Python = ">=3.12"
        "Same.Name" = "^2"
        Main_Lib = [{version = "^1"}, {version = "^2"}]
        [tool.poetry.dev-dependencies]
        Dev_Lib = "^1"
        [tool.poetry.group.lint.dependencies]
        "Lint.Lib" = {version = "^1"}
        [tool.poetry.group.test.dependencies]
        Test_Lib = "^1"
        """,
    )
    after = _commit_at(tmp_project, "Add Poetry dependencies", NOW)
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "dependencies_added": ["dev-lib", "lint-lib", "main-lib", "pep-package", "test-lib"],
    }


def test_package_dependency_names(tmp_project: Path) -> None:
    package = {"dependencies": {"moving": "1", "script-already": "1"}}
    before = _commit_map(
        tmp_project,
        PART,
        {
            "package.json": json.dumps(package),
            "pyproject.toml": '[project]\ndependencies = ["python-already"]',
        },
    )
    package = {
        "dependencies": {
            "@scope/Name_With.Dots": "1",
            "script-already": "1",
            "python-already": "1",
        },
        "devDependencies": {"Tools_Kit": "1", "moving": "2"},
        "optionalDependencies": {"opt": "1"},
        "peerDependencies": {"peer": "1"},
        "bundledDependencies": ["not-counted"],
    }
    _put(tmp_project, "package.json", json.dumps(package))
    _put(
        tmp_project,
        "pyproject.toml",
        '[project]\ndependencies = ["python-already", "Script.Already"]',
    )
    after = _commit_at(tmp_project, "Add dependencies in both manifests", NOW - 1)
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "dependencies_added": [
            "@scope/Name_With.Dots",
            "Tools_Kit",
            "opt",
            "peer",
            "python-already",
            "script-already",
        ],
    }
    package["devDependencies"] = {"Tools_Kit": "2"}
    package["peerDependencies"] = {"peer": "1", "moving": "3"}
    _put(tmp_project, "package.json", json.dumps(package))
    version_only = _commit_at(tmp_project, "Change dependency versions and groups", NOW)
    assert compare_structure(tmp_project, after, version_only) is None


@pytest.mark.parametrize(
    "invalid",
    [
        b"\xff",
        "{",
        "[]",
        '{"ignored":NaN}',
        '{"dependencies":[]}',
        '{"devDependencies":null}',
        '{"optionalDependencies":"lib"}',
        '{"peerDependencies":0}',
    ],
)
def test_unavailable_package_manifest(tmp_project: Path, invalid: str | bytes) -> None:
    before = _commit_map(tmp_project, PART)
    _put(tmp_project, "package.json", invalid)
    bad = _commit_at(tmp_project, "Invalid package manifest", NOW - 1)
    _put(tmp_project, "package.json", '{"dependencies":{"valid":"1"}}')
    fixed = _commit_at(tmp_project, "Repair package manifest", NOW)
    assert compare_structure(tmp_project, before, bad) == INVALID_PACKAGE
    assert compare_structure(tmp_project, bad, fixed) == INVALID_PACKAGE


def test_nested_manifests_above_placed_and_unplaced_sources_count(tmp_project: Path) -> None:
    before = _commit_map(
        tmp_project,
        PART.replace("src/pkg/a.py", "backend/src/missing.py")
        + SECOND.replace("src/pkg/sub/**", "phone/src/**"),
        {
            "backend/src/worker.py": "pass\n",
            "phone/src/view.ts": "export {};\n",
            "backend/pyproject.toml": '[project]\ndependencies = ["existing"]\n',
            "phone/package.json": "{}\n",
        },
    )
    _put(tmp_project, "backend/pyproject.toml", '[project]\ndependencies = ["Existing", "A_Py"]\n')
    _put(tmp_project, "phone/package.json", '{"dependencies":{"z-js":"1"}}\n')
    after = _commit_at(tmp_project, "Add nested dependencies", NOW)
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "dependencies_added": ["a-py", "z-js"],
    }


@pytest.mark.parametrize(
    "manifest",
    ["outside/package.json", "empty/package.json", "phone/node_modules/lib/package.json"],
)
def test_nested_manifest_outside_scope_is_ignored(tmp_project: Path, manifest: str) -> None:
    before = _commit_map(
        tmp_project,
        PART.replace('"src/pkg/a.py"', '"src/pkg/a.py", "empty/**", "phone/node_modules/**"'),
        {
            "src/pkg/a.py": "pass\n",
            "outside/source.ts": "export {};\n",
            "phone/node_modules/lib/src/view.ts": "export {};\n",
            manifest: "{}\n",
        },
    )
    _put(tmp_project, manifest, "{")
    after = _commit_at(tmp_project, "Break a manifest outside the scope", NOW)
    assert compare_structure(tmp_project, before, after) is None


def test_dependencies_already_used_by_another_subproject_are_not_new(tmp_project: Path) -> None:
    before = _commit_map(
        tmp_project,
        PART.replace('"src/pkg/a.py"', '"web/**", "phone/**"'),
        {
            "web/view.ts": "export {};\n",
            "phone/view.ts": "export {};\n",
            "web/package.json": '{"dependencies":{"moving":"1","shared":"1"}}',
            "phone/package.json": "{}",
        },
    )
    _put(tmp_project, "web/package.json", '{"dependencies":{"shared":"1"}}')
    _put(tmp_project, "phone/package.json", '{"dependencies":{"moving":"1","shared":"2"}}')
    after = _commit_at(tmp_project, "Move one dependency and share another", NOW)
    assert compare_structure(tmp_project, before, after) is None


def test_manifest_scope_uses_each_endpoints_sources_with_the_last_map(tmp_project: Path) -> None:
    before = _commit_map(
        tmp_project,
        PART,
        {
            "old/view.ts": "export {};\n",
            "old/package.json": '{"dependencies":{"shared":"1"}}',
            "new/package.json": '{"dependencies":{"shared":"1","new-only":"1"}}',
        },
    )
    (tmp_project / "old/view.ts").unlink()
    after = _commit_map(
        tmp_project,
        PART.replace("src/pkg/a.py", "old/**") + SECOND.replace("src/pkg/sub/**", "new/**"),
        {"new/view.ts": "export {};\n"},
    )
    assert compare_structure(tmp_project, before, after) == {
        **EMPTY,
        "files_added": [{"path": "new/view.ts", "part": SECOND_REF}],
        "files_removed": [{"path": "old/view.ts", "part": FIRST}],
        "dependencies_added": ["new-only"],
    }


def test_invalid_nested_manifests_are_reported_in_path_order(tmp_project: Path) -> None:
    before = _commit_map(
        tmp_project,
        PART.replace('"src/pkg/a.py"', '"a/**", "z/**"'),
        {"a/view.ts": "export {};\n", "z/worker.py": "pass\n"},
    )
    (tmp_project / "z/pyproject.toml").symlink_to("target.toml")
    older = _commit_at(tmp_project, "Add symlink manifest", NOW - 1)
    assert compare_structure(tmp_project, before, older) == {
        "unavailable": "invalid committed z/pyproject.toml"
    }

    (tmp_project / "z/pyproject.toml").unlink()
    _put(tmp_project, "a/package.json", "{")
    newer = _commit_at(tmp_project, "Add malformed manifest in a different project", NOW)
    assert compare_structure(tmp_project, older, newer) == {
        "unavailable": "invalid committed a/package.json"
    }


@pytest.mark.parametrize(
    "invalid",
    [
        b"\xff",
        "[project",
        "project = []",
        '[project]\ndependencies = "abc"',
        '[project]\ndependencies = ["abc", 1]',
        '[project]\ndependencies = ["abc-", "def"]',
        '[project]\ndependencies = ["éxample"]',
        '[project]\ndependencies = ["abc/def"]',
        '[project]\noptional-dependencies = ["abc"]',
        '[project.optional-dependencies]\ntest = "abc"',
        'tool = "bad"',
        "[tool]\npoetry = []",
        '[tool.poetry]\ndependencies = "abc"',
        "[tool.poetry]\ndev-dependencies = []",
        "[tool.poetry]\ngroup = []",
        "[tool.poetry.group]\nlint = false",
        '[tool.poetry.group.lint]\ndependencies = "abc"',
    ],
)
def test_unavailable_manifest(tmp_project: Path, invalid: str | bytes) -> None:
    before = _commit_map(tmp_project, PART)
    _put(tmp_project, "pyproject.toml", invalid)
    bad = _commit_at(tmp_project, "Invalid manifest", NOW - 1)
    _put(tmp_project, "pyproject.toml", '[project]\ndependencies = ["valid"]')
    fixed = _commit_at(tmp_project, "Repair manifest", NOW)
    assert compare_structure(tmp_project, before, bad) == INVALID_MANIFEST
    assert compare_structure(tmp_project, bad, fixed) == INVALID_MANIFEST


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (MAP_PATH, INVALID_MAP),
        ("pyproject.toml", INVALID_MANIFEST),
        ("package.json", INVALID_PACKAGE),
    ],
)
def test_metadata_directory_is_relevant(tmp_project: Path, path: str, expected: dict) -> None:
    before = _commit_map(tmp_project, PART)
    (tmp_project / path).unlink(missing_ok=True)
    _put(tmp_project, f"{path}/non-source.txt", "pass\n")
    after = _commit_at(tmp_project, "Replace metadata with a directory", NOW)
    assert compare_structure(tmp_project, before, after) == expected


def test_unavailable_structure(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _commit_map(tmp_project, PART)
    bad = _commit_map(tmp_project, "not valid TOML")
    assert compare_structure(tmp_project, "1" * 40, bad) == {
        "unavailable": "cannot read run commit range"
    }
    assert compare_structure(tmp_project, before, bad) == INVALID_MAP
    # The older map is never parsed, even if it is invalid.
    fixed = _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    assert compare_structure(tmp_project, bad, fixed) == {
        **EMPTY,
        "files_added": [{"path": "src/pkg/a.py", "part": FIRST}],
    }

    def fail_read(*args: object) -> None:
        raise ProgressProjectError("fixture read failure")

    monkeypatch.setattr(structure_change, "_read_source_blobs", fail_read)
    assert compare_structure(tmp_project, bad, fixed) == {
        "unavailable": "cannot read committed trees or files"
    }


def test_script_tests_skip_comparison(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _commit_map(tmp_project, PART.replace("a.py", "a.ts") + SECOND)
    for path in (
        "src/pkg/sub/add.test.ts",
        "src/pkg/sub/new.spec.jsx",
        "src/pkg/sub/__tests__/only.mjs",
        "src/pkg/sub/__mocks__/fake.cjs",
        "src/pkg/sub/ambient.d.ts",
    ):
        _put(tmp_project, path, "export {};")
    after = _commit_at(tmp_project, "Add excluded script files", NOW)
    monkeypatch.setattr(structure_change, "_compare_relevant", lambda *a: pytest.fail("compared"))
    assert compare_structure(tmp_project, before, after) is None


def test_docs_only_skips_comparison(tmp_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    _put(tmp_project, "src/pkg/a.py", "# comment\npass\n")
    source_only = _commit_at(tmp_project, "Edit Python comment", NOW - 1)
    assert compare_structure(tmp_project, before, source_only) is None
    _put(tmp_project, "README.md", "Updated docs\n")
    docs_only = _commit_at(tmp_project, "Edit docs", NOW)
    real_git = structure_change._git
    calls = []

    def spy(repo: Path, *args: str) -> bytes | None:
        calls.append((repo, *args))
        return real_git(repo, *args)

    monkeypatch.setattr(structure_change, "_git", spy)
    monkeypatch.setattr(structure_change, "_compare_relevant", lambda *a: pytest.fail("compared"))
    assert compare_structure(tmp_project, source_only, docs_only) is None
    assert calls == [
        (
            tmp_project,
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
            f"{source_only}^{{commit}}",
            f"{docs_only}^{{commit}}",
            "--",
        )
    ]
