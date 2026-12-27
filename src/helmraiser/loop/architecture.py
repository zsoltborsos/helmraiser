"""Read a project's declared architecture and source code from one commit."""

from __future__ import annotations

import ast
import os
import re
import tomllib
import warnings
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TypedDict

from helmraiser.ledger.db import Ledger
from helmraiser.loop.progress import (
    _LANDING_EVENTS,
    ProgressProjectError,
    _git,
    _iso,
    _landed_at,
    _last_iteration_commit,
    _oid,
    _own_commit_range,
    _RunCommits,
)
from helmraiser.loop.script_imports import (
    ScriptResolver,
    is_script_config,
    scan_blob,
    source_kind,
)

MAP_PATH = "docs/architecture/map.toml"
_PART_ID = re.compile(r"[A-Za-z0-9_-]{1,48}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REGULAR = (b"100644", b"100755")


class ArchitectureMapMissing(ValueError):
    """The selected commit does not contain a map."""


class ArchitectureMapError(ValueError):
    """The committed map does not follow the map format."""


class Part(TypedDict):
    name: str
    summary: str
    at: tuple[int, int, int]
    shared: bool
    patterns: list[str]
    files: list[str]
    busy: int


Flow = TypedDict("Flow", {"from": str, "to": str, "label": str})
ImportCount = TypedDict("ImportCount", {"from": str, "to": str, "count": int})
Activity = TypedDict(
    "Activity", {"from": str, "to": str, "landed_runs": int, "unavailable_runs": int}
)


class Architecture(TypedDict):
    revision: str
    parts: dict[str, Part]
    flows: list[Flow]
    imports: list[ImportCount]
    activity: Activity | None
    unplaced: list[str]
    stale: list[str]
    unparsed: list[str]


def _read_tree(repo: Path, commit: str) -> dict[str, tuple[bytes, str]]:
    raw = _git(repo, "ls-tree", "-r", "-t", "--full-tree", "-z", commit)
    if raw is not None:
        try:
            entries = {}
            for record in raw.removesuffix(b"\0").split(b"\0") if raw else ():
                header, path = record.split(b"\t", 1)
                mode, _, oid = header.split(b" ")
                if not path or _oid(oid.decode("ascii")) is None:
                    break
                entries[os.fsdecode(path)] = (mode, oid.decode("ascii"))
            else:
                return entries
        except ValueError:
            pass
    raise ProgressProjectError(f"cannot read Git tree for {repo} at {commit}")


def _read_blobs(repo: Path, oids: list[str]) -> dict[str, bytes]:
    raw = _git(repo, "cat-file", "--batch", input_data=("\n".join(oids) + "\n").encode("ascii"))
    if raw is not None:
        result = {}
        cursor = 0
        for oid in oids:
            end = raw.find(b"\n", cursor)
            if end < 0:
                break
            header = raw[cursor:end].split(b" ")
            if len(header) != 3 or header[:2] != [oid.encode("ascii"), b"blob"]:
                break
            start = end + 1
            try:
                size = int(header[2])
            except ValueError:
                break
            cursor = start + size
            if size < 0 or raw[cursor : cursor + 1] != b"\n":
                break
            result[oid] = raw[start:cursor]
            cursor += 1
        else:
            if cursor == len(raw):
                return result
    raise ProgressProjectError(f"cannot read committed architecture files for {repo}")


def _error(key: str, message: str) -> ArchitectureMapError:
    key = _CONTROL.sub(lambda match: f"\\x{ord(match[0]):02x}", key)
    where = f"{MAP_PATH}: {key}" if key else MAP_PATH
    return ArchitectureMapError(f"{where}: {message}")


def _table(value: Any, key: str, required: tuple[str, ...], optional: tuple[str, ...]) -> None:
    if not isinstance(value, dict):
        raise _error(key, "expected a table")
    prefix = f"{key}." if key else ""
    for field in value:
        if field not in required + optional:
            raise _error(prefix + field, "unknown key")
    for field in required:
        if field not in value:
            raise _error(prefix + field, "required key")


def _display(value: Any, key: str, limit: int, *, required: bool = True) -> str:
    if (
        not isinstance(value, str)
        or len(value) > limit
        or _CONTROL.search(value)
        or (required and not value.strip())
    ):
        raise _error(key, f"expected text of at most {limit} characters without control characters")
    return value


def _pattern(value: Any, key: str) -> str:
    pattern = _display(value, key, 512)
    path = pattern.removesuffix("/**")
    if (
        any(piece in ("", ".", "..") for piece in path.split("/"))
        or any(char in path for char in "\\*?[]")
        or (path == pattern and source_kind(path, include_excluded_scripts=True) is None)
    ):
        raise _error(key, "expected a repo-relative source file path or a directory ending in /**")
    return pattern


def _parse_map(raw: bytes) -> tuple[dict[str, Part], list[Flow]]:
    try:
        mapping = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _error("", "expected UTF-8 TOML") from None
    _table(mapping, "", ("parts",), ("flows",))
    if not isinstance(mapping["parts"], dict) or not 1 <= len(mapping["parts"]) <= 16:
        raise _error("parts", "expected between 1 and 16 parts")
    parts: dict[str, Part] = {}
    occupied: set[tuple[int, int]] = set()
    for part_id, fields in mapping["parts"].items():
        key = f"parts.{part_id}"
        if not _PART_ID.fullmatch(part_id):
            raise _error(
                key, "expected an ID of 1–48 ASCII letters, digits, underscores or hyphens"
            )
        _table(fields, key, ("name", "summary", "at", "files"), ("shared",))
        name = _display(fields["name"], f"{key}.name", 64)
        summary = _display(fields["summary"], f"{key}.summary", 160)
        at = fields["at"]
        if not isinstance(at, list) or len(at) != 3 or any(type(n) is not int for n in at):
            raise _error(f"{key}.at", "expected [column, row, width] in the four-column grid")
        col, row, width = at
        if col < 0 or row < 0 or width <= 0 or col + width > 4:
            raise _error(f"{key}.at", "position is outside the four-column grid")
        cells = {(c, row) for c in range(col, col + width)}
        if occupied & cells:
            raise _error(f"{key}.at", "overlaps another part")
        occupied.update(cells)
        files = fields["files"]
        if not isinstance(files, list) or not files:
            raise _error(f"{key}.files", "expected a nonempty array of file patterns")
        shared = fields.get("shared", False)
        if type(shared) is not bool:
            raise _error(f"{key}.shared", "expected a boolean")
        parts[part_id] = Part(
            name=name,
            summary=summary,
            at=(col, row, width),
            shared=shared,
            patterns=[_pattern(value, f"{key}.files[{i}]") for i, value in enumerate(files)],
            files=[],
            busy=0,
        )
    flows: list[Flow] = []
    values = mapping.get("flows", [])
    if not isinstance(values, list) or len(values) > 24:
        raise _error("flows", "expected an array of at most 24 flows")
    for i, fields in enumerate(values):
        key = f"flows[{i}]"
        _table(fields, key, ("from", "to"), ("label",))
        for field in ("from", "to"):
            if not isinstance(fields[field], str) or fields[field] not in parts:
                raise _error(f"{key}.{field}", "expected an existing part ID")
        label = _display(fields.get("label", ""), f"{key}.label", 64, required=False)
        flows.append({"from": fields["from"], "to": fields["to"], "label": label})
    return parts, flows


def _match_file(path: str, parts: dict[str, Part], matched: set[str] | None = None) -> str | None:
    claims: dict[bool, str] = {}  # True is an exact path, False is a directory.
    for part_id, part in parts.items():
        for pattern in part["patterns"]:
            exact = not pattern.endswith("/**")
            if not (path == pattern if exact else path.startswith(pattern[:-2])):
                continue
            if matched is not None:
                matched.add(pattern)
            if exact in claims and claims[exact] != part_id:
                raise _error(
                    f"parts.{part_id}.files",
                    f"{path!r} is also claimed by parts.{claims[exact]}.files",
                )
            claims[exact] = part_id
    return claims.get(True, claims.get(False))


def _assign_files(
    tree: dict[str, tuple[bytes, str]], parts: dict[str, Part]
) -> tuple[dict[str, str], list[str], list[str]]:
    patterns = {pattern for part in parts.values() for pattern in part["patterns"]}
    roots = {
        pattern[:-2] if pattern.endswith("/**") else pattern.rpartition("/")[0] + "/"
        for pattern in patterns
    }
    prefixes = ("",) if "/" in roots else tuple(roots)
    sources: dict[str, str] = {}
    unplaced = []
    matched: set[str] = set()
    for path, (mode, oid) in sorted(tree.items()):
        if mode not in _REGULAR or not path.startswith(prefixes) or source_kind(path) is None:
            continue
        sources[path] = oid
        part_id = _match_file(path, parts, matched)
        if part_id is None:
            unplaced.append(path)
        else:
            parts[part_id]["files"].append(path)
    return sources, unplaced, sorted(patterns - matched)


def _module_index(sources: dict[str, str]) -> dict[tuple[str, ...], str]:
    # Keep repository-relative names, including () for the root package. A package
    # takes precedence over a same-named .py file, regardless of iteration order.
    index: dict[tuple[str, ...], str] = {}
    for path in sources:
        pieces = tuple(path.removesuffix(".py").split("/"))
        if pieces[-1] == "__init__":
            index[pieces[:-1]] = path
        else:
            index.setdefault(pieces, path)
    return index


def _parse_source(content: bytes, path: str) -> ast.Module | None:
    try:
        # Parser warnings are not parse failures and should not escape into report output.
        with warnings.catch_warnings(action="ignore", category=SyntaxWarning):
            return ast.parse(content, filename=path)
    except (ValueError, SyntaxError, RecursionError, MemoryError):
        return None


def _package_exports(tree: ast.Module) -> set[str]:
    """Find explicit import bindings in package scope, not local names or wildcards."""
    exports: set[str] = set()
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            exports.update(
                alias.asname or alias.name.partition(".")[0]
                for alias in node.names
                if alias.name != "*"
            )
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            pending.extend(ast.iter_child_nodes(node))
    return exports


def _import_targets(
    tree: ast.AST,
    path: str,
    index: dict[tuple[str, ...], str],
    module_names: set[tuple[str, ...]],
    exports: dict[str, set[str]],
    package_dirs: set[tuple[str, ...]],
) -> Iterator[str]:
    package = tuple(path.split("/")[:-1])
    import_root = package
    # Namespace directories can sit below an initialized package.
    for depth in range(len(package) + 1):
        if package[:depth] in package_dirs:
            import_root = package[: max(depth - 1, 0)]
            break
    roots = [import_root, ()]
    # Without src/__init__.py both `import src.worker` (namespace package)
    # and `import worker` (src layout) can refer to src/worker.py.
    if ("src",) not in package_dirs:
        roots.insert(1 if path.startswith("src/") else 2, ("src",))

    def absolute(name: tuple[str, ...]) -> tuple[str, ...] | None:
        parents = roots
        for depth, component in enumerate(name, start=1):
            # Keep all namespace directories unless a package or module wins this component.
            directories = []
            for parent in parents:
                candidate = (*parent, component)
                if candidate in package_dirs:
                    directories = [candidate]
                    break
                if candidate in index:
                    # A module shadows later roots but cannot have children.
                    return candidate if depth == len(name) else None
                if candidate in module_names:
                    directories.append(candidate)
            if not directories:
                return None
            parents = directories
        # All aliases in a from-import share the first complete matching base.
        return parents[0]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                qualified = absolute(tuple(alias.name.split(".")))
                if qualified is not None and qualified in index:
                    yield index[qualified]
        elif isinstance(node, ast.ImportFrom):
            base = tuple(node.module.split(".")) if node.module else ()
            if node.level:
                up = node.level - 1
                if up > len(package):
                    continue
                base = package[: len(package) - up] + base
            else:
                qualified = absolute(base)
                if qualified is None:
                    continue
                base = qualified
            base_path = index.get(base)
            is_package = base in package_dirs or base_path is None
            # Within the initializer itself, `from . import child` still links to the child
            # that supplies the export; only consumers see the initializer as the target.
            explicit = (
                exports.get(base_path) if base_path is not None and base_path != path else None
            )
            for alias in node.names:
                target = base_path
                if (
                    is_package
                    and alias.name != "*"
                    and (explicit is None or alias.name not in explicit)
                ):
                    target = index.get((*base, alias.name)) or base_path
                if target is not None:
                    yield target


def _count_imports(
    sources: dict[str, str],
    blobs: dict[str, bytes],
    parts: dict[str, Part],
    tree_entries: dict[str, tuple[bytes, str]],
) -> tuple[list[ImportCount], list[str]]:
    # Package boundaries matter even when the map doesn't cover the initializer.
    package_dirs = {
        tuple(path.split("/")[:-1])
        for path, (mode, _) in tree_entries.items()
        if mode in _REGULAR and path.rpartition("/")[2] == "__init__.py"
    }
    python_sources = {path: oid for path, oid in sources.items() if source_kind(path) == "python"}
    index = _module_index(python_sources)
    # Prefixes with no initializer can still be importable namespace packages.
    module_names = {name[:depth] for name in index for depth in range(1, len(name) + 1)}
    initializers = {
        path: _parse_source(blobs[oid], path)
        for path, oid in python_sources.items()
        if path.rpartition("/")[2] == "__init__.py"
    }
    exports = {
        path: _package_exports(tree) for path, tree in initializers.items() if tree is not None
    }
    owners = {path: part_id for part_id, part in parts.items() for path in part["files"]}
    counts: Counter[tuple[str, str]] = Counter()
    unparsed = []
    for path, oid in python_sources.items():
        tree = initializers.pop(path) if path in initializers else _parse_source(blobs[oid], path)
        if tree is None:
            unparsed.append(path)
            continue
        if path not in owners:
            continue
        source = owners[path]
        targets = _import_targets(tree, path, index, module_names, exports, package_dirs)
        for target in set(targets):
            if target in owners and owners[target] != source:
                counts[source, owners[target]] += 1
    scripts = {path: oid for path, oid in sources.items() if path not in python_sources}
    if scripts:
        unparsed.extend(_add_script_imports(scripts, blobs, tree_entries, owners, counts))
    links: list[ImportCount] = [
        {"from": source, "to": target, "count": count}
        for (source, target), count in sorted(counts.items())
    ]
    return links, sorted(unparsed)


def _add_script_imports(
    sources: dict[str, str],
    blobs: dict[str, bytes],
    tree: dict[str, tuple[bytes, str]],
    owners: dict[str, str],
    counts: Counter[tuple[str, str]],
) -> set[str]:
    resolver = ScriptResolver(
        {
            path
            for path, (mode, _) in tree.items()
            if mode in _REGULAR and source_kind(path) == "script"
        },
        {
            path: blobs.get(oid) if mode in _REGULAR else None
            for path, (mode, oid) in tree.items()
            if is_script_config(path)
        },
    )
    unparsed = set()
    for path, oid in sources.items():
        specifiers = scan_blob(oid, blobs[oid])
        if specifiers is None:
            unparsed.add(path)
        targets = set(resolver.targets(path, specifiers or ()))
        if path in owners:
            source = owners[path]
            for target in targets:
                if target in owners and owners[target] != source:
                    counts[source, owners[target]] += 1
    return unparsed | resolver.unparsed


def _map_blob_oid(repo: Path, commit: str, tree: dict[str, tuple[bytes, str]]) -> str:
    if MAP_PATH not in tree:
        raise ArchitectureMapMissing(f"No committed {MAP_PATH} in {repo} at {commit[:12]}.")
    mode, map_oid = tree[MAP_PATH]
    if mode not in _REGULAR:
        raise _error("", "expected a regular file")
    return map_oid


def _read_source_blobs(
    repo: Path, tree: dict[str, tuple[bytes, str]], *extra_oids: str
) -> dict[str, bytes]:
    oids = dict.fromkeys(extra_oids)
    has_scripts = False
    for path, (mode, oid) in tree.items():
        if mode in _REGULAR and (kind := source_kind(path)) is not None:
            oids[oid] = None
            has_scripts |= kind == "script"
    blobs = _read_blobs(repo, list(oids)) if oids else {}
    if has_scripts:
        configs = list(
            dict.fromkeys(
                oid
                for path, (mode, oid) in tree.items()
                if mode in _REGULAR
                and oid not in blobs
                and is_script_config(path)
                and "node_modules" not in path.split("/")
            )
        )
        if configs:
            try:
                blobs.update(_read_blobs(repo, configs))
            except ProgressProjectError:
                # Configs are optional; a bad blob should not suppress readable siblings.
                for oid in configs:
                    try:
                        blobs.update(_read_blobs(repo, [oid]))
                    except ProgressProjectError:
                        continue
    return blobs


def _architecture_from_tree(
    commit: str, tree: dict[str, tuple[bytes, str]], blobs: dict[str, bytes], map_blob: bytes
) -> Architecture:
    parts, flows = _parse_map(map_blob)
    sources, unplaced, stale = _assign_files(tree, parts)
    imports, unparsed = _count_imports(sources, blobs, parts, tree)
    return Architecture(
        revision=commit,
        parts=parts,
        flows=flows,
        imports=imports,
        activity=None,
        unplaced=unplaced,
        stale=stale,
        unparsed=unparsed,
    )


def read_architecture(repo: Path, *, revision: str = "HEAD") -> Architecture:
    """Read a map and source files at the same committed revision, not the index."""
    repo = repo.expanduser()
    raw = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    commit = _oid(raw.decode("ascii", errors="replace").strip()) if raw is not None else None
    if commit is None:
        raise ProgressProjectError(f"cannot resolve Git revision {revision!r} for {repo}")
    tree = _read_tree(repo, commit)
    map_oid = _map_blob_oid(repo, commit, tree)
    blobs = _read_source_blobs(repo, tree, map_oid)
    return _architecture_from_tree(commit, tree, blobs, blobs[map_oid])


def _changed_source_paths(repo: Path, commits: _RunCommits) -> list[str] | None:
    endpoints = _own_commit_range(repo, commits)
    if endpoints is None:
        return None
    raw = _git(
        repo,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        *endpoints,
        "--",
    )
    if raw is None:
        return None
    return [path for item in raw.split(b"\0") if source_kind(path := os.fsdecode(item)) is not None]


def with_architecture_activity(
    data: Architecture, ledger: Ledger, repo: Path, *, project_key: str, now: float
) -> Architecture:
    """Count landings that touched each part once per run in the last seven days."""
    cutoff = now - 7 * 86400
    ranges = []
    with ledger.read_snapshot():
        for run in ledger.list_runs(project=project_key, status="landed"):
            run_id = run["run_id"]
            at = _landed_at(run, ledger.events(run_id, types=_LANDING_EVENTS))
            if at is not None and cutoff <= at <= now:
                ranges.append(
                    _RunCommits(
                        _oid(run["base_commit"]),
                        _oid(run["head_commit"]),
                        _last_iteration_commit(ledger, run_id),
                    )
                )

    parts = data["parts"]
    counts: Counter[str] = Counter()
    unavailable = 0
    for commits in ranges:
        paths = _changed_source_paths(repo, commits)
        if paths is None:
            unavailable += 1
            continue
        touched = set()
        for path in paths:
            try:
                part_id = _match_file(path, parts)
            except ArchitectureMapError:
                # A path absent at the map revision can have ambiguous historical ownership.
                continue
            if part_id is not None:
                touched.add(part_id)
        counts.update(touched)
    activity: Activity = {
        "from": _iso(cutoff),
        "to": _iso(now),
        "landed_runs": len(ranges),
        "unavailable_runs": unavailable,
    }
    enriched: Architecture = {
        **data,
        "activity": activity,
        "parts": {part_id: {**part, "busy": counts[part_id]} for part_id, part in parts.items()},
    }
    return enriched
