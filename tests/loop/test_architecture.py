from __future__ import annotations

import re
from itertools import pairwise
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import architecture
from helmraiser.loop.architecture import (
    MAP_PATH,
    ArchitectureMapError,
    ArchitectureMapMissing,
    read_architecture,
    with_architecture_activity,
)
from helmraiser.loop.architecture_html import _text_width, render_architecture_html
from helmraiser.loop.progress import ProgressProjectError, _iso
from tests.loop.test_progress import (
    NOW,
    _append_event_at,
    _commit_at,
    _git,
    _seed_iteration_commits,
    _seed_run,
    _seed_task,
)

PART = """[parts.first]
name = "First"
summary = "First part"
at = [0, 0, 2]
files = ["src/pkg/a.py"]
"""
SECOND = """[parts.second]
name = "Second"
summary = "Second part"
at = [2, 0, 1]
files = ["src/pkg/sub/**"]
"""
FLOW = """[[flows]]
from = "first"
to = "second"
label = "runs"
"""


def _put(repo: Path, path: str, text: str | bytes) -> None:
    dest = repo / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(text.encode() if isinstance(text, str) else text)


def _commit_map(
    repo: Path, mapping: str | bytes, files: dict[str, str | bytes] | None = None
) -> str:
    _put(repo, MAP_PATH, mapping)
    for path, text in (files or {}).items():
        _put(repo, path, text)
    _git(repo, "add", "--all")
    _git(repo, "commit", "-qm", "Architecture fixture")
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("mapping", "key"),
    [
        (b"\xff", None),
        ("[parts", None),
        ("bogus = 1\n" + PART, "bogus"),
        ("flows = []", "parts"),
        ("parts = []", "parts"),
        ("[parts]", "parts"),
        ("\n".join(PART.replace(".first]", f".p{i}]") for i in range(17)), "parts"),
        ("[parts]\nfirst = 1", "parts.first"),
        (PART.replace(".first]", '."invalid id"]'), "parts.invalid id"),
        (PART.replace(".first]", "." + "x" * 49 + "]"), "parts." + "x" * 49),
        (PART + "extra = true", "parts.first.extra"),
        (PART + '"extra\\nkey" = true', r"parts.first.extra\x0akey"),
        (PART.replace('name = "First"\n', ""), "parts.first.name"),
        (PART.replace('summary = "First part"\n', ""), "parts.first.summary"),
        (PART.replace("at = [0, 0, 2]\n", ""), "parts.first.at"),
        (PART.replace('files = ["src/pkg/a.py"]\n', ""), "parts.first.files"),
        (PART.replace('"First"', "true"), "parts.first.name"),
        (PART.replace('"First"', '"   "'), "parts.first.name"),
        (PART.replace('"First"', '"a\\nb"'), "parts.first.name"),
        (PART.replace('First"', "x" * 65 + '"'), "parts.first.name"),
        (PART.replace("First part", "x" * 161), "parts.first.summary"),
        (PART + "shared = 1", "parts.first.shared"),
        (PART.replace("[0, 0, 2]", "[true, 0, 2]"), "parts.first.at"),
        (PART.replace("[0, 0, 2]", "[0, 2]"), "parts.first.at"),
        (PART.replace("[0, 0, 2]", "[-1, 0, 2]"), "parts.first.at"),
        (PART.replace("[0, 0, 2]", "[0, -1, 2]"), "parts.first.at"),
        (PART.replace("[0, 0, 2]", "[0, 0, 0]"), "parts.first.at"),
        (PART.replace("[0, 0, 2]", "[3, 0, 2]"), "parts.first.at"),
        (PART + SECOND.replace("[2, 0, 1]", "[1, 0, 1]"), "parts.second.at"),
        (PART.replace('["src/pkg/a.py"]', '"src/pkg/a.py"'), "parts.first.files"),
        (PART.replace('["src/pkg/a.py"]', "[]"), "parts.first.files"),
        (PART.replace('"src/pkg/a.py"', "37"), "parts.first.files[0]"),
        *[
            (PART.replace("src/pkg/a.py", path), "parts.first.files[0]")
            for path in (
                "/a.py",
                "src//a.py",
                "./a.py",
                "src/../a.py",
                r"src\\a.py",
                "src/*.py",
                "src/a?.py",
                "src/[ab].py",
                "src/**/*.py",
                "/**",
                "src/a.txt",
                "x" * 510 + ".py",
            )
        ],
        ("flows = 1\n" + PART, "flows"),
        (PART + SECOND + FLOW * 25, "flows"),
        ("flows = [3]\n" + PART, "flows[0]"),
        (PART + SECOND + FLOW + "odd = 1", "flows[0].odd"),
        (PART + SECOND + FLOW.replace('from = "first"\n', ""), "flows[0].from"),
        (PART + SECOND + FLOW.replace('to = "second"\n', ""), "flows[0].to"),
        (PART + SECOND + FLOW.replace('"first"', '"unknown"'), "flows[0].from"),
        (PART + SECOND + FLOW.replace('"second"', "[]"), "flows[0].to"),
        (PART + FLOW, "flows[0].to"),
        (PART + SECOND + FLOW.replace('"runs"', '"\\u007F"'), "flows[0].label"),
        (PART + SECOND + FLOW.replace("runs", "x" * 65), "flows[0].label"),
        (PART + SECOND.replace("src/pkg/sub/**", "src/pkg/a.py"), "parts.second.files"),
        (PART.replace("src/pkg/a.py", "src/**") + SECOND, "parts.second.files"),
    ],
)
def test_map_validation(tmp_project: Path, mapping: str | bytes, key: str | None) -> None:
    _commit_map(tmp_project, mapping, {"src/pkg/a.py": "pass\n", "src/pkg/sub/b.py": "pass\n"})
    with pytest.raises(ArchitectureMapError) as err:
        read_architecture(tmp_project)
    assert str(err.value).startswith(
        f"{MAP_PATH}: " + (f"{key}: " if key else "expected UTF-8 TOML")
    )


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_non_regular_map_is_invalid(tmp_project: Path, kind: str) -> None:
    path = tmp_project / MAP_PATH
    path.parent.mkdir(parents=True)
    if kind == "directory":
        _put(tmp_project, f"{MAP_PATH}/file", PART)
    else:
        path.symlink_to("target.toml")
    _git(tmp_project, "add", "--all")
    _git(tmp_project, "commit", "-qm", "Non-regular map")
    with pytest.raises(ArchitectureMapError, match="expected a regular file"):
        read_architecture(tmp_project)


def test_read_errors_distinguish_missing_map_and_revision(tmp_project: Path) -> None:
    with pytest.raises(ArchitectureMapMissing, match="No committed docs/architecture/map.toml"):
        read_architecture(tmp_project)
    with pytest.raises(ProgressProjectError, match="cannot resolve Git revision"):
        read_architecture(tmp_project, revision="--help")


def test_architecture_reads_only_the_requested_commit(tmp_project: Path, monkeypatch) -> None:
    old = _commit_map(tmp_project, PART, {"src/pkg/a.py": "value = 1\n"})
    new = _commit_map(tmp_project, PART.replace("First", "New"), {"src/pkg/b.py": "value = 1\n"})
    _put(tmp_project, MAP_PATH, "staged map")
    (tmp_project / "src/pkg/a.py").unlink()
    _git(tmp_project, "add", "--all")
    _put(tmp_project, MAP_PATH, "unstaged map")
    _put(tmp_project, "src/pkg/c.py", "untracked source")
    batch_requests = []
    real_git = architecture._git

    def spy(repo, *args, input_data=None):
        if args[:2] == ("cat-file", "--batch"):
            batch_requests.append(input_data.splitlines())
        return real_git(repo, *args, input_data=input_data)

    monkeypatch.setattr(architecture, "_git", spy)
    current = read_architecture(tmp_project / "src")
    assert current["revision"] == new
    assert current["parts"]["first"]["name"] == "New"
    assert current["parts"]["first"]["files"] == ["src/pkg/a.py"]
    assert current["unplaced"] == ["src/pkg/b.py"]
    previous = read_architecture(tmp_project, revision="HEAD~1")
    assert previous["revision"] == old
    assert previous["parts"]["first"]["name"] == "First"
    assert previous["unplaced"] == []
    # The map and two file paths share a single batch, with identical blob IDs sent once.
    assert len(batch_requests) == 2
    for request in batch_requests:
        assert len(request) == len(set(request)) == 2


def test_architecture_places_files_and_reports_gaps(tmp_project: Path) -> None:
    _commit_map(
        tmp_project,
        PART.replace('"src/pkg/a.py"', '"src/pkg/sub/a spaced.py", "src/pkg/lost.py", "gone/**"')
        + SECOND,
        {
            "src/pkg/sub/a spaced.py": "pass\n",
            "src/pkg/sub_extra/outside.py": "pass\n",
            "src/pkg/unplaced.py": "pass\n",
            "src/outside.py": "pass\n",
        },
    )
    data = read_architecture(tmp_project)
    assert data["parts"]["first"]["files"] == ["src/pkg/sub/a spaced.py"]
    assert data["parts"]["second"]["files"] == []  # Shadowed, but not stale.
    assert data["stale"] == ["gone/**", "src/pkg/lost.py"]
    assert data["unplaced"] == ["src/pkg/sub_extra/outside.py", "src/pkg/unplaced.py"]


def test_architecture_reads_mixed_sources(tmp_project: Path) -> None:
    mapping = PART.replace(
        '"src/pkg/a.py"',
        '"src/pkg/a.py", "src/pkg/a.ts", "src/pkg/a.test.ts", "src/pkg/ambient.d.ts"',
    ) + SECOND.replace('"src/pkg/sub/**"', '"src/pkg/sub/**", "src/pkg/shadow.js"')
    commit = _commit_map(
        tmp_project,
        mapping,
        {
            "src/pkg/a.py": "from .sub import worker, entry\n",
            "src/pkg/a.ts": (
                'import "@/entry.js"; import "./sub/entry"; '
                'import "./sub/worker.py"; import "./shadow.js"; '
                'import "./sub/entry.spec"; import "./ambient.d.ts";'
            ),
            "src/pkg/a.test.ts": 'import "@/entry.js";',
            "src/pkg/ambient.d.ts": 'import "@/entry.js";',
            "src/pkg/shadow.ts": 'import "./sub/entry";',
            "src/pkg/shadow.js": "export {};",
            "src/pkg/sub/entry.tsx": "export {};",
            "src/pkg/sub/entry.spec.js": 'import "../a";',
            "src/pkg/sub/__tests__/only.mjs": "export {};",
            "src/pkg/sub/__mocks__/fake.cjs": "module.exports = {};",
            "src/pkg/sub/ambient.d.mts": "export {};",
            "src/pkg/sub/ambient.d.cts": "export {};",
            "src/pkg/sub/worker.py": "pass\n",
            "tsconfig.app.json": '{"compilerOptions":{"paths":{"@/*":["src/pkg/sub/*"]}}}',
        },
    )
    _put(tmp_project, "tsconfig.app.json", "{}")
    (tmp_project / "src/pkg/sub/entry.tsx").unlink()
    _git(tmp_project, "add", "--all")
    _put(tmp_project, "src/pkg/sub/entry.ts", 'import "../a";')
    data = read_architecture(tmp_project, revision=commit)
    assert data["parts"]["first"]["files"] == ["src/pkg/a.py", "src/pkg/a.ts"]
    assert data["parts"]["second"]["files"] == [
        "src/pkg/shadow.js",
        "src/pkg/sub/entry.tsx",
        "src/pkg/sub/worker.py",
    ]
    assert data["imports"] == [{"from": "first", "to": "second", "count": 2}]
    assert data["unplaced"] == ["src/pkg/shadow.ts"]
    assert data["stale"] == ["src/pkg/a.test.ts", "src/pkg/ambient.d.ts"]
    assert data["unparsed"] == []


def test_root_file_pattern_names_repository_root(tmp_project: Path) -> None:
    _commit_map(
        tmp_project,
        PART.replace("src/pkg/a.py", "root.py"),
        {"root.py": "pass\n", "nested/extra.py": "pass\n"},
    )
    assert read_architecture(tmp_project)["unplaced"] == ["nested/extra.py"]


def test_architecture_counts_directed_file_links(tmp_project: Path) -> None:
    package = PART.replace("src/pkg/a.py", "src/pkg/__init__.py").replace(".first]", ".package]")
    modules = SECOND.replace("src/pkg/sub/**", "src/pkg/modules/**").replace(
        ".second]", ".modules]"
    )
    callers = """[parts.callers]
name = "Callers"
summary = "Call into modules"
at = [3, 0, 1]
files = ["src/pkg/a.py", "src/pkg/nested/**", "pkg/**"]
"""
    _commit_map(
        tmp_project,
        package + modules + callers,
        {
            "src/pkg/__init__.py": "from .modules.one import ExportedName\n",
            "src/pkg/a.py": (
                "def load():\n"
                "    import pkg.modules.one\n"
                "    from pkg.modules import one, two\n"
                "    from pkg import ExportedName\n"
                "    from pkg import *\n"
                "    from ..pkg.modules import one\n"
                "    import external.modules\n"
                "    import pkg.nested.call\n"
                "    import pkg.unplaced\n"
            ),
            "src/pkg/modules/one.py": "class ExportedName: pass\n",
            "src/pkg/modules/two.py": "from .. import ExportedName\n",
            "src/pkg/nested/call.py": "from ..modules import two\nfrom .....src.pkg.modules import one\n",
            "src/pkg/unplaced.py": "import pkg.a\n",
            "pkg/__init__.py": "pass\n",
            "pkg/nested/call.py": "import pkg\n",
        },
    )
    data = read_architecture(tmp_project)
    assert data["imports"] == [
        {"from": "callers", "to": "modules", "count": 3},
        {"from": "callers", "to": "package", "count": 1},
        {"from": "modules", "to": "package", "count": 1},
        {"from": "package", "to": "modules", "count": 1},
    ]
    assert data["unplaced"] == ["src/pkg/unplaced.py"]
    assert data["unparsed"] == []


@pytest.mark.parametrize(
    "reexport",
    ["from .run import run", "from .run import entry as run", "from . import run"],
)
def test_architecture_prefers_explicit_package_reexports_over_submodules(
    tmp_project: Path, reexport: str
) -> None:
    package = PART.replace("src/pkg/a.py", "pkg/__init__.py").replace(".first]", ".package]")
    modules = SECOND.replace('"src/pkg/sub/**"', '"pkg/run.py", "pkg/tools.py"').replace(
        ".second]", ".modules]"
    )
    callers = """[parts.callers]
name = "Callers"
summary = "Call into the package"
at = [3, 0, 1]
files = ["caller.py", "direct.py"]
"""
    _commit_map(
        tmp_project,
        package + modules + callers,
        {
            "pkg/__init__.py": f"{reexport}\n\ndef local():\n    from . import tools\n",
            "pkg/run.py": "def run(): pass\nentry = run\n",
            "pkg/tools.py": "pass\n",
            "caller.py": "from pkg import run, tools\n",
            "direct.py": "import pkg.run\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "callers", "to": "modules", "count": 2},  # tools and the direct import of run
        {"from": "callers", "to": "package", "count": 1},  # from pkg import run
        {"from": "package", "to": "modules", "count": 2},  # exports run and uses tools locally
    ]


def test_architecture_resolves_relative_and_absolute_imports_in_src_package(
    tmp_project: Path,
) -> None:
    callers = PART.replace('"src/pkg/a.py"', '"src/cli.py", "src/absolute.py", "src/__init__.py"')
    workers = SECOND.replace("src/pkg/sub/**", "src/worker.py")
    _commit_map(
        tmp_project,
        callers + workers,
        {
            "src/__init__.py": "pass\n",
            "src/cli.py": "from . import worker\n",
            "src/absolute.py": "import src.worker\n",
            "src/worker.py": "pass\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "second", "count": 2},
    ]


def test_architecture_indexes_src_namespace_and_source_root(tmp_project: Path) -> None:
    callers = PART.replace(
        '"src/pkg/a.py"', '"main.py", "direct.py", "conventional.py", "src/relative.py"'
    )
    workers = SECOND.replace("src/pkg/sub/**", "src/worker.py")
    _commit_map(
        tmp_project,
        callers + workers,
        {
            "main.py": "from src import worker\n",
            "direct.py": "import src.worker\n",
            "conventional.py": "import worker\n",
            "src/relative.py": "from . import worker\n",
            "src/worker.py": "pass\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "second", "count": 4},
    ]


def test_architecture_resolves_relative_imports_in_nested_src_namespace(tmp_project: Path) -> None:
    callers = PART.replace('"src/pkg/a.py"', '"main.py", "src/web/page.py"')
    workers = SECOND.replace('"src/pkg/sub/**"', '"src/store.py", "store.py"')
    _commit_map(
        tmp_project,
        callers + workers,
        {
            "main.py": "import src.web.page\n",
            "src/web/page.py": "from ..store import load\nfrom ....store import load\n",
            "src/store.py": "def load(): pass\n",
            "store.py": "def load(): pass\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "second", "count": 1},
    ]


def test_architecture_uses_nested_import_root_before_top_level_roots(tmp_project: Path) -> None:
    callers = PART.replace(
        '"src/pkg/a.py"', '"backend/src/app/a.py", "backend/src/app/__init__.py"'
    )
    workers = SECOND.replace("src/pkg/sub/**", "backend/src/app/b.py")
    outside = """[parts.outside]
name = "Outside"
summary = "Fallback source roots"
at = [3, 0, 1]
files = ["app/b.py", "src/app/b.py", "src/app/missing.py", "src/elsewhere/fallback.py"]
"""
    _commit_map(
        tmp_project,
        callers + workers + outside,
        {
            "backend/src/app/__init__.py": "pass\n",
            "backend/src/app/a.py": "import app.b\nfrom elsewhere import fallback\nfrom app import missing\n",
            "backend/src/app/b.py": "pass\n",
            "app/b.py": "pass\n",
            "src/app/b.py": "pass\n",
            "src/app/missing.py": "pass\n",
            "src/elsewhere/fallback.py": "pass\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "outside", "count": 1},
        {"from": "first", "to": "second", "count": 1},
    ]


@pytest.mark.parametrize(
    ("caller", "inner_initializer"),
    [
        ("backend/src/api/users.py", False),
        ("backend/src/api/v1/users.py", False),
        ("backend/src/api/v1/users.py", True),
    ],
)
def test_architecture_uses_outermost_package_across_namespace_dirs(
    tmp_project: Path, caller: str, inner_initializer: bool
) -> None:
    core = "backend/src/core/db.py"
    files = {
        "backend/src/__init__.py": "",
        caller: "from src.core.db import x\n",
        core: "x = 1\n",
    }
    if inner_initializer:
        files["backend/src/api/v1/__init__.py"] = ""
    _commit_map(
        tmp_project,
        PART.replace("src/pkg/a.py", caller) + SECOND.replace("src/pkg/sub/**", core),
        files,
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "second", "count": 1},
    ]


def test_architecture_resolves_script_neighbours_without_a_package(tmp_project: Path) -> None:
    runner, helper = "tools/jobs/runner.py", "tools/jobs/helper.py"
    _commit_map(
        tmp_project,
        PART.replace("src/pkg/a.py", runner) + SECOND.replace("src/pkg/sub/**", helper),
        {runner: "import helper\n", helper: "pass\n"},
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "second", "count": 1},
    ]


def test_architecture_does_not_resolve_bare_import_inside_namespace_dir(
    tmp_project: Path,
) -> None:
    client, redis = "backend/src/core/client.py", "backend/src/core/redis.py"
    _commit_map(
        tmp_project,
        PART.replace("src/pkg/a.py", client) + SECOND.replace("src/pkg/sub/**", redis),
        {"backend/src/__init__.py": "", client: "import redis\n", redis: "import redis\n"},
    )
    data = read_architecture(tmp_project)
    assert data["imports"] == []
    assert data["unparsed"] == []


def test_architecture_keeps_from_import_in_one_source_root(tmp_project: Path) -> None:
    callers = PART.replace(
        '"src/pkg/a.py"', '"backend/src/app/a.py", "backend/src/app/__init__.py"'
    )
    local = SECOND.replace("src/pkg/sub/**", "backend/src/config.py")
    outside = """[parts.outside]
name = "Outside"
summary = "An unrelated package"
at = [3, 0, 1]
files = ["config/__init__.py", "config/settings.py", "config/options.py"]
"""
    _commit_map(
        tmp_project,
        callers + local + outside,
        {
            "backend/src/app/__init__.py": "pass\n",
            "backend/src/app/a.py": "from config import settings, options\n",
            "backend/src/config.py": "settings = {}\noptions = {}\n",
            "config/__init__.py": "pass\n",
            "config/settings.py": "pass\n",
            "config/options.py": "pass\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "second", "count": 1},
    ]


@pytest.mark.parametrize("statement", ["from app import worker", "import app.worker"])
@pytest.mark.parametrize(
    ("app_files", "from_target", "dotted_target"),
    [
        pytest.param(
            ("tests/app/placeholder.py", "src/app/__init__.py", "src/app/worker.py"),
            "source",
            "source",
            id="namespace-without-child",
        ),
        pytest.param(
            ("tests/app/worker.py", "src/app/__init__.py", "src/app/worker.py"),
            "source",
            "source",
            id="namespace-with-decoy-child",
        ),
        pytest.param(("tests/app/worker.py",), "namespace", "namespace", id="namespace-only"),
        pytest.param(
            ("tests/app.py", "tests/app/worker.py", "src/app/__init__.py", "src/app/worker.py"),
            "module",
            None,
            id="earlier-module",
        ),
    ],
)
def test_architecture_prefers_regular_import_base_over_namespace(
    tmp_project: Path,
    statement: str,
    app_files: tuple[str, ...],
    from_target: str,
    dotted_target: str | None,
) -> None:
    parts = {
        "callers": "tests/conftest.py",
        "namespace": "tests/app/**",
        "source": "src/app/**",
        "module": "tests/app.py",
    }
    mapping = "".join(
        f'[parts.{part}]\nname = "{part}"\nsummary = "Part {part}"\n'
        f'at = [{i}, 0, 1]\nfiles = ["{pattern}"]\n'
        for i, (part, pattern) in enumerate(parts.items())
    )
    _commit_map(
        tmp_project,
        mapping,
        {"tests/conftest.py": f"{statement}\n", **dict.fromkeys(app_files, "pass\n")},
    )
    target = from_target if statement.startswith("from ") else dotted_target
    expected = [{"from": "callers", "to": target, "count": 1}] if target else []
    assert read_architecture(tmp_project)["imports"] == expected


@pytest.mark.parametrize("statement", ["import app.worker", "from app.worker import run"])
@pytest.mark.parametrize("earlier_file", ["placeholder.py", "__init__.py"])
def test_architecture_dotted_import_checks_later_namespace_root(
    tmp_project: Path, earlier_file: str, statement: str
) -> None:
    callers = PART.replace('"src/pkg/a.py"', '"tests/conftest.py", "tests/app/**"')
    workers = SECOND.replace("src/pkg/sub/**", "src/app/**")
    _commit_map(
        tmp_project,
        callers + workers,
        {
            "tests/conftest.py": f"{statement}\n",
            f"tests/app/{earlier_file}": "pass\n",
            "src/app/worker.py": "def run(): pass\n",
        },
    )
    # An initialized package prevents fallback even when it lacks the requested child.
    links = read_architecture(tmp_project)["imports"]
    if earlier_file == "__init__.py":
        assert links == []
    else:
        assert links == [{"from": "first", "to": "second", "count": 1}]


@pytest.mark.parametrize("statement", ["import app.tools.worker", "from app.tools import worker"])
def test_architecture_prefers_initialized_package_inside_namespace(
    tmp_project: Path, statement: str
) -> None:
    callers = PART.replace('"src/pkg/a.py"', '"tests/conftest.py", "tests/app/**"')
    workers = SECOND.replace("src/pkg/sub/**", "src/app/tools/worker.py")
    _commit_map(
        tmp_project,
        callers + workers,
        {
            "tests/conftest.py": f"{statement}\n",
            "tests/app/tools/worker.py": "pass\n",
            "src/app/tools/__init__.py": "pass\n",
            "src/app/tools/worker.py": "pass\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "first", "to": "second", "count": 1},
    ]


def test_architecture_resolves_relative_imports_and_reexports_at_repo_root(
    tmp_project: Path,
) -> None:
    package = PART.replace("src/pkg/a.py", "__init__.py")
    workers = SECOND.replace("src/pkg/sub/**", "worker.py")
    callers = """[parts.callers]
name = "Callers"
summary = "Call the worker"
at = [3, 0, 1]
files = ["client.py", "nested/call.py"]
"""
    _commit_map(
        tmp_project,
        package + workers + callers,
        {
            "__init__.py": "from . import worker\n",
            "worker.py": "def run(): pass\n",
            "client.py": "from . import worker\n",
            "nested/call.py": "from ..worker import run\n",
        },
    )
    assert read_architecture(tmp_project)["imports"] == [
        {"from": "callers", "to": "first", "count": 1},  # The root re-exports worker.
        {"from": "callers", "to": "second", "count": 1},
        {"from": "first", "to": "second", "count": 1},
    ]


@pytest.mark.filterwarnings("error::SyntaxWarning")
def test_architecture_lists_unparsed_files(tmp_project: Path) -> None:
    _commit_map(
        tmp_project,
        PART + SECOND,
        {
            "src/pkg/a.py": b'# coding: latin-1\n# Caf\xe9\nfrom .sub import valid\npattern = "\\d"\n',
            "src/pkg/sub/bad.py": "def broken(:\n",
            "src/pkg/sub/encoding.py": b"# coding: not-an-encoding\n",
            "src/pkg/sub/valid.py": "pass\n",
            "src/pkg/unplaced.py": b"\xff",
        },
    )
    data = read_architecture(tmp_project)
    assert data["unparsed"] == [
        "src/pkg/sub/bad.py",
        "src/pkg/sub/encoding.py",
        "src/pkg/unplaced.py",
    ]
    assert data["imports"] == [{"from": "first", "to": "second", "count": 1}]


def test_architecture_reports_unreadable_script_inputs(tmp_project: Path, monkeypatch) -> None:
    _commit_map(
        tmp_project,
        PART.replace("a.py", "a.ts") + SECOND,
        {
            "src/pkg/a.ts": 'import "entry";',
            "src/pkg/bad.ts": b"\xff",
            "src/pkg/sub/entry.tsx": "export {};",
            "src/pkg/unplaced/no-imports.js": "// no imports here",
            "src/pkg/unplaced/tsconfig.json": "broken config",
            "src/tsconfig.json": "unreadable config",
            "src/tsconfig.app.json": '{"compilerOptions":{"paths":{"entry":["pkg/sub/entry"]}}}',
            "elsewhere/jsconfig.json": "unconsulted config",
        },
    )
    unreadable = _git(tmp_project, "rev-parse", "HEAD:src/tsconfig.json")
    read_blobs = architecture._read_blobs

    def without_config(repo, oids):
        if unreadable in oids:
            raise ProgressProjectError("missing config blob")
        return read_blobs(repo, oids)

    monkeypatch.setattr(architecture, "_read_blobs", without_config)
    data = read_architecture(tmp_project)
    assert data["imports"] == [{"from": "first", "to": "second", "count": 1}]
    assert data["unparsed"] == [
        "src/pkg/bad.ts",
        "src/pkg/unplaced/tsconfig.json",
        "src/tsconfig.json",
    ]


def test_architecture_lists_parser_memory_error_and_continues(
    tmp_project: Path, monkeypatch
) -> None:
    _commit_map(
        tmp_project,
        PART + SECOND,
        {
            "src/pkg/a.py": "from .sub import worker\n",
            "src/pkg/sub/deep.py": "pass\n",
            "src/pkg/sub/worker.py": "pass\n",
        },
    )
    parse = architecture.ast.parse

    def parse_source(source, filename="<unknown>", *args, **kwargs):
        if filename.endswith("/deep.py"):
            raise MemoryError("source too deeply nested")
        return parse(source, filename, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(architecture.ast, "parse", parse_source)
        data = read_architecture(tmp_project)
    assert data["unparsed"] == ["src/pkg/sub/deep.py"]
    assert data["imports"] == [{"from": "first", "to": "second", "count": 1}]


def test_architecture_activity_ignores_script_tests(ledger: Ledger, tmp_project: Path) -> None:
    base = _commit_map(
        tmp_project,
        PART.replace("a.py", "a.ts") + SECOND,
        {"src/pkg/a.ts": "export {};", "src/pkg/sub/view.spec.jsx": "// test"},
    )
    _put(tmp_project, "src/pkg/a.ts", "export const value = 2;")
    _put(tmp_project, "src/pkg/sub/view.spec.jsx", "// updated test")
    end = _commit_at(tmp_project, "Script source and test", NOW - 1)
    _seed_run(
        ledger,
        tmp_project,
        "script",
        _seed_task(ledger, tmp_project, "script"),
        base_commit=base,
        head_commit=end,
        ended_at=NOW,
    )
    data = with_architecture_activity(
        read_architecture(tmp_project), ledger, tmp_project, project_key=str(tmp_project), now=NOW
    )
    assert data["parts"]["first"]["busy"] == 1
    assert data["parts"]["second"]["busy"] == 0


def test_architecture_counts_run_ranges_in_the_landing_window(
    ledger: Ledger, tmp_project: Path, tmp_path: Path, monkeypatch
) -> None:
    cutoff = NOW - 7 * 86400
    third = """[parts.third]
name = "Third"
summary = "Unrelated and historical files"
at = [3, 0, 1]
files = ["src/pkg/extra.py", "src/pkg/sub/nested/**"]
"""
    base = _commit_map(
        tmp_project,
        PART.replace('"src/pkg/a.py"', '"src/pkg/a.py", "src/pkg/b.py"') + SECOND + third,
        dict.fromkeys(
            [
                "src/pkg/a.py",
                "src/pkg/b.py",
                "src/pkg/extra.py",
                "src/pkg/sub/stays.py",
                "src/pkg/sub/deleted.py",
                "src/pkg/sub/nested/ambiguous.py",
            ],
            "value = 1\n",
        ),
    )
    for path in ("src/pkg/a.py", "src/pkg/b.py"):
        _put(tmp_project, path, "value = 2\n")
    reviewed = _commit_at(tmp_project, "Reviewed changes", cutoff - 10)
    _put(tmp_project, "src/pkg/extra.py", "value = 3\n")
    landed = _commit_at(tmp_project, "Additional, unrelated landing change", cutoff - 9)
    for path in ("src/pkg/sub/deleted.py", "src/pkg/sub/nested/ambiguous.py"):
        (tmp_project / path).unlink()
    end = _commit_at(tmp_project, "Remove files in the second part", cutoff - 8)
    task = _seed_task(ledger, tmp_project, "work")
    _seed_run(
        ledger,
        tmp_project,
        "boundary-pr",
        task,
        base_commit=base,
        head_commit=landed,
        delivery="pr",
    )
    _seed_iteration_commits(ledger, "boundary-pr", reviewed, None)
    _append_event_at(ledger, "boundary-pr", cutoff, "land", result="merged")
    for name, start, tip, at in (
        ("delete", landed, end, NOW),
        ("too-old", base, end, cutoff - 1),
        ("future", base, end, NOW + 1),
        ("empty-diff", end, end, NOW - 1),
        ("failed-diff", "7" * 40, end, NOW - 1),
        ("missing-range", None, end, NOW - 1),
    ):
        _seed_run(ledger, tmp_project, name, task, base_commit=start, head_commit=tip, ended_at=at)
    _seed_run(
        ledger,
        tmp_project,
        "undelivered",
        task,
        base_commit=base,
        head_commit=end,
        delivery="pr",
        ended_at=NOW,
    )
    other = tmp_path / "other"
    _seed_run(
        ledger,
        other,
        "other-project",
        _seed_task(ledger, other, "work"),
        base_commit=base,
        head_commit=end,
        ended_at=NOW,
    )
    data = read_architecture(tmp_project)
    assert data["revision"] == end
    assert data["activity"] is None
    real_git = architecture._git

    def without_snapshot(repo, *args, **kwargs):
        assert not ledger._get_conn().in_transaction
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(architecture, "_git", without_snapshot)
    enriched = with_architecture_activity(
        data, ledger, tmp_project, project_key=str(tmp_project), now=NOW
    )
    assert {key: part["busy"] for key, part in enriched["parts"].items()} == {
        "first": 1,
        "second": 1,
        "third": 0,
    }
    assert enriched["activity"] == {
        "from": _iso(cutoff),
        "to": _iso(NOW),
        "landed_runs": 5,
        "unavailable_runs": 2,
    }
    assert data["activity"] is None
    assert all(part["busy"] == 0 for part in data["parts"].values())


def _svg(html: str) -> ET.Element:
    return ET.fromstring(
        html[html.index('<svg class="architecture-map"') : html.index("</svg>") + 6]
    )


@pytest.mark.parametrize(
    ("text", "measured_width"),
    [
        # Whole-string measurements at 13 px: Chromium for Liberation and Noto,
        # and the regular font file for DejaVu (rounded down to a tenth).
        pytest.param("enqueue", 50.6, id="Liberation Sans enqueue"),
        pytest.param("enqueue", 54.1, id="Noto Sans enqueue"),
        pytest.param("runs commands in", 113.8, id="Noto Sans runs commands in"),
        pytest.param("change", 44.9, id="Noto Sans change"),
        pytest.param("enqueue", 56.9, id="DejaVu Sans enqueue"),
        pytest.param("runs commands in", 120.3, id="DejaVu Sans runs commands in"),
    ],
)
def test_architecture_regular_text_covers_measured_advances(
    text: str, measured_width: float
) -> None:
    assert _text_width(text, 13) >= measured_width


def test_helmraiser_own_committed_map_keeps_labelled_gutter_arrows() -> None:
    data = read_architecture(Path(__file__).resolve().parents[2])
    svg = _svg(render_architecture_html(data, project="Helmraiser"))
    arrows = svg.findall('.//path[@class="architecture-arrow"]')
    for title in (
        "Scouts → Intake and checks: drafts",
        "Intake and checks → Runs: tasks",
        "Runs → Landing: change",
        "Experiments → Models: tests",
    ):
        matches = [arrow for arrow in arrows if arrow.findtext("title") == title]
        assert len(matches) == 1, title
        points = re.fullmatch(r"M(\d+) (\d+) L(\d+) (\d+)", matches[0].attrib["d"])
        assert points is not None, title
        x1, y1, x2, y2 = points.groups()
        assert y1 == y2 and x1 != x2, title


def test_architecture_html_escapes_values(tmp_project: Path) -> None:
    mapping = (
        PART.replace('"First"', "'<script>&\"'").replace("First part", "Uses `a<b` & Python")
        + SECOND
        + FLOW.replace('"runs"', "'<use href=\"https://example.test\">'")
    )
    _commit_map(
        tmp_project,
        mapping,
        {"src/pkg/a.py": "from .sub import worker\n", "src/pkg/<bad>&.py": "def (\n"},
    )
    data = read_architecture(tmp_project)
    data["parts"]["second"]["busy"] = 3
    data["activity"] = {
        "from": _iso(NOW - 7 * 86400),
        "to": _iso(NOW + 0.123456),
        "landed_runs": 5,
        "unavailable_runs": 2,
    }
    project = '<img src="https://example.test">&'
    html = render_architecture_html(data, project=project)
    svg = _svg(html)
    assert svg.get("aria-label") == f"Architecture map of {project}"
    assert svg.findtext(".//g/title") == '<script>&" — Uses `a<b` & Python'
    assert (
        svg.findtext('.//text[@class="architecture-label"]') == '<use href="https://example.test">'
    )
    assert "&lt;img src=&quot;https://example.test&quot;&gt;&amp; architecture</title>" in html
    assert "&lt;script&gt;&amp;&quot;" in html
    assert "Uses <code>a&lt;b</code> &amp; Python" in html
    assert "<code>src/pkg/&lt;bad&gt;&amp;.py</code>" in html
    assert all(title in html for title in ("Unplaced files", "Stale patterns", "Could not parse"))
    assert "ending Sunday 15 June 2025 at 15:06 UTC touched that part." in html
    assert "15:06:40" not in html
    revision = data["revision"]
    assert f'<code title="{revision}">{revision[:12]}</code>' in html
    assert "Git ranges were unavailable for 2" in html
    assert "Imported by:" in html and "Imports:" in html
    assert html.index("<strong>Second</strong>") < html.index("<strong>&lt;script&gt;")
    assert html.count('<details class="architecture-part">') == 2
    assert "<details open" not in html
    assert 'tabindex="0"' in html and "min-width: 900px" in html
    for forbidden in ("<script", "<img", "<use", "<link", "Structure change", "Worth a look"):
        assert forbidden not in html


def test_architecture_svg_crossing_flows_have_distinct_vertical_tracks(tmp_project: Path) -> None:
    mapping = (
        "".join(
            f'[parts.{key}]\nname = "{key}"\nsummary = "Part {key}"\n'
            f'at = [{i % 2}, {i // 2}, 1]\nfiles = ["{key}.py"]\n'
            for i, key in enumerate("abcd")
        )
        + '[[flows]]\nfrom = "a"\nto = "d"\n[[flows]]\nfrom = "b"\nto = "c"\n'
    )
    _commit_map(tmp_project, mapping, {f"{key}.py": "pass\n" for key in "abcd"})
    svg = _svg(render_architecture_html(read_architecture(tmp_project), project="Project"))
    tracks = []
    for arrow in svg.findall('.//path[@class="architecture-arrow"]'):
        points = [tuple(map(int, point.split())) for point in arrow.attrib["d"][1:].split("L")]
        tracks.append({x for (x, y), (x2, y2) in pairwise(points) if x == x2 and y != y2})
    assert len(tracks) == 2
    assert len(tracks[0]) == len(tracks[1]) == 2
    assert tracks[0].isdisjoint(tracks[1])


def _rect(node: ET.Element) -> tuple[int, int, int, int]:
    return (
        int(node.attrib["x"]),
        int(node.attrib["y"]),
        int(node.attrib["width"]),
        int(node.attrib["height"]),
    )


@pytest.mark.parametrize(
    ("name", "advances"),
    [
        # Reference advances at 17 px, measured with Noto Sans Bold and Liberation Sans Bold.
        ("Background job processing", {"Background": 103, "job": 27, "processing": 93, " ": 4}),
        ("!" * 40, {"!": 6}),
    ],
)
def test_architecture_svg_bold_name_fits_rightmost_box(
    tmp_project: Path, name: str, advances: dict[str, int]
) -> None:
    _commit_map(
        tmp_project,
        PART.replace('name = "First"', f'name = "{name}"').replace("[0, 0, 2]", "[3, 0, 1]"),
        {"src/pkg/a.py": "pass\n"},
    )
    svg = _svg(render_architecture_html(read_architecture(tmp_project), project="Project"))
    box = svg.find('./g[@class="architecture-box"]/rect')
    assert box is not None
    x, _, width, _ = _rect(box)
    headings = svg.findall('./g/text[@class="architecture-name"]')
    assert len(headings) > 1
    assert (" " if " " in name else "").join(node.text or "" for node in headings) == name
    for node in headings:
        advance = sum(advances[token] for token in re.findall(r"[A-Za-z]+|.", node.text or ""))
        assert int(node.attrib["x"]) + advance <= x + width - 14


def test_architecture_svg_routes_around_boxes(tmp_project: Path) -> None:
    parts = [
        ("a", (0, 0, 1), False),
        ("b", (1, 0, 2), False),
        ("c", (2, 1, 2), False),
        ("d", (0, 6, 1), False),
        ("e", (3, 6, 1), False),
        ("f", (1, 6, 1), False),
        ("shared", (0, 1, 2), True),
    ]
    flows = [
        ("a", "b", "drafts"),
        ("b", "a", "tasks"),
        ("a", "b", "W" * 64),  # Too wide for the gutter.
        ("b", "c", "starts"),
        ("c", "b", "returns"),
        ("c", "e", "A long vertical label to the left of the line"),
        ("a", "d", "distant"),
        ("e", "b", "distant reverse"),
        ("d", "f", "change"),
        ("d", "e", "past F"),  # Another box is in the way.
        ("d", "d", "self"),
        ("f", "d", "a label that is too wide for its free gutter"),
        ("a", "shared", "hidden"),
        ("shared", "e", "also hidden"),
    ]
    mapping = "".join(
        f'[parts.{key}]\nname = "{key if key != "a" else "W" * 64}"\nsummary = "{"long summary " * 11}"\n'
        f'at = {list(at)}\nshared = {str(shared).lower()}\nfiles = ["src/{key}.py"]\n'
        for key, at, shared in parts
    ) + "".join(
        f'[[flows]]\nfrom = "{source}"\nto = "{target}"\nlabel = "{label}"\n'
        for source, target, label in flows
    )
    _commit_map(tmp_project, mapping, {f"src/{key}.py": "pass\n" for key, _, _ in parts})
    data = read_architecture(tmp_project)
    html = render_architecture_html(data, project="Project")
    svg = _svg(html)
    arrows = svg.findall('.//path[@class="architecture-arrow"]')
    rects = [_rect(rect) for rect in svg.findall('./g[@class="architecture-box"]/rect')]
    assert len(rects) == 7 and len(arrows) == 12
    assert rects[-1][1] > max(y + h for _, y, _, h in rects[:-1])
    width, height = (int(value) for value in svg.attrib["viewBox"].split()[2:])
    labels = svg.findall('./text[@class="architecture-label"]')
    assert [label.text for label in labels] == [flow[2] for flow in flows[:-2]] + [
        "Shared parts · connections listed below"
    ]
    assert all(
        "textLength" not in node.attrib and "lengthAdjust" not in node.attrib
        for node in svg.iter("text")
    )
    box = svg.find('./g[@class="architecture-box"]')
    assert box is not None
    name = box.findall('./text[@class="architecture-name"]')
    summary = box.findall('./text[@class="architecture-summary"]')
    assert len(name) > 1 and "".join(node.text or "" for node in name) == "W" * 64
    assert (
        len(summary) > 1
        and " ".join(node.text or "" for node in summary) == ("long summary " * 11).strip()
    )

    incoming, leaving = set(), set()
    for i, arrow in enumerate(arrows):
        points = [
            tuple(map(int, point.strip().split())) for point in arrow.attrib["d"][1:].split("L")
        ]
        leaving.add(points[0])
        incoming.add(points[-1])
        assert all(0 <= x <= width and 0 <= y <= height for x, y in points)
        for (x1, y1), (x2, y2) in pairwise(points):
            assert x1 == x2 or y1 == y2
            for x, y, w, h in rects:
                if x1 == x2:
                    assert not (x < x1 < x + w and max(y1, y2) > y and min(y1, y2) < y + h)
                else:
                    assert not (y < y1 < y + h and max(x1, x2) > x and min(x1, x2) < x + w)
        start_x, start_y = points[0]
        end_x, end_y = points[-1]
        label = labels[i]
        label_x, label_y = int(label.attrib["x"]), int(label.attrib["y"])
        if i in (0, 1, 8):  # Across a gutter, both directions, including a wide part.
            assert len(points) == 2 and start_y == end_y
            assert 40 <= abs(start_x - end_x) <= 56
            assert (end_x < start_x) == (i == 1)
            assert abs(label_x - (start_x + end_x) / 2) <= 2 and label_y < start_y
            if i == 8:
                _, top, _, h = rects[3]
                assert start_y == top + h // 2
        elif i in (3, 4, 5):
            assert len(points) == 2 and start_x == end_x
            assert (end_y < start_y) == (i == 4)
            assert min(start_y, end_y) < label_y < max(start_y, end_y)
            if i == 5:
                assert label.attrib["text-anchor"] == "end" and label_x == start_x - 8
            else:
                assert label.attrib["text-anchor"] == "start" and label_x == start_x + 8
        else:
            assert len(points) in (4, 6)
            if i in (2, 9, 11):
                assert points[1][1] > max(start_y, end_y)  # Below the row.
    assert len(leaving) == len(incoming) == len(arrows)

    occupied = rects.copy()
    for label in labels:
        clip_id = label.attrib["clip-path"].removeprefix("url(#").removesuffix(")")
        slot = svg.find(f'./defs/clipPath[@id="{clip_id}"]/rect')
        assert slot is not None
        x, y, w, h = _rect(slot)
        assert 0 < x < x + w < width and 0 < y < y + h < height
        assert x <= int(label.attrib["x"]) <= x + w and y < int(label.attrib["y"]) < y + h
        assert all(
            x + w <= a or b + bh <= y or a + aw <= x or y + h <= b for a, b, aw, bh in occupied
        )
        occupied.append((x, y, w, h))
    assert "Activity unavailable" in html
