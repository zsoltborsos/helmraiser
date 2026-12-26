"""Compare a landed run's committed structure using its last map at both endpoints."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import TypedDict

from helmraiser.loop.architecture import (
    _REGULAR,
    MAP_PATH,
    Architecture,
    ArchitectureMapError,
    ArchitectureMapMissing,
    _architecture_from_tree,
    _assign_files,
    _map_blob_oid,
    _parse_map,
    _read_blobs,
    _read_source_blobs,
    _read_tree,
)
from helmraiser.loop.progress import ProgressProjectError, _git, _run_git
from helmraiser.loop.script_imports import _reject_json_constant, is_script_config, source_kind

_PYPROJECT = "pyproject.toml"
_PACKAGE = "package.json"
_MANIFEST_PATHS = (_PYPROJECT, _PACKAGE)
_METADATA_PATHS = tuple(path.encode() for path in (MAP_PATH, *_MANIFEST_PATHS))
_REQUIREMENT_NAME = re.compile(
    r"\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?=\Z|[\[(@;<>]|~=|!=|==)"
)
_NAME_SEPARATORS = re.compile(r"[-_.]+")


class _PartRef(TypedDict):
    id: str
    name: str


class _PartSummary(_PartRef):
    summary: str


class _FileChange(TypedDict):
    path: str
    part: _PartRef | None


_LinkChange = TypedDict("_LinkChange", {"from": _PartRef, "to": _PartRef})


class _AddedLink(_LinkChange):
    mutual: bool


class StructureChange(TypedDict):
    files_added: list[_FileChange]
    files_removed: list[_FileChange]
    links_added: list[_AddedLink]
    links_removed: list[_LinkChange]
    dependencies_added: list[str]


class StructureUnavailable(TypedDict):
    unavailable: str


StructureResult = StructureChange | StructureUnavailable | None
StructureCache = dict[tuple[Path, str, str], StructureResult]


def _file_changes(
    before: Architecture, after: Architecture
) -> tuple[list[_FileChange], list[_FileChange]]:
    def source_files(arch: Architecture) -> dict[str, _PartRef | None]:
        # _assign_files splits the map's source files into claimed and unplaced paths.
        files: dict[str, _PartRef | None] = dict.fromkeys(arch["unplaced"])
        for part_id, part in arch["parts"].items():
            ref = _PartRef(id=part_id, name=part["name"])
            files.update((path, ref) for path in part["files"])
        return files

    older, newer = source_files(before), source_files(after)
    return (
        [_FileChange(path=path, part=newer[path]) for path in sorted(newer.keys() - older.keys())],
        [_FileChange(path=path, part=older[path]) for path in sorted(older.keys() - newer.keys())],
    )


def _link_changes(
    before: Architecture, after: Architecture
) -> tuple[list[_AddedLink], list[_LinkChange]]:
    refs = {key: _PartRef(id=key, name=part["name"]) for key, part in after["parts"].items()}
    older = {(link["from"], link["to"]) for link in before["imports"]}
    newer = {(link["from"], link["to"]) for link in after["imports"]}
    return (
        [
            {"from": refs[a], "to": refs[b], "mutual": (b, a) in newer}
            for a, b in sorted(newer - older)
        ],
        [{"from": refs[a], "to": refs[b]} for a, b in sorted(older - newer)],
    )


class _ManifestError(ValueError):
    """The committed manifest cannot supply dependency names."""


def _manifest_oid(tree: dict[str, tuple[bytes, str]], path: str) -> str | None:
    entry = tree.get(path)
    if entry is None:
        return None
    mode, oid = entry
    if mode not in _REGULAR:
        raise _ManifestError(f"invalid committed {path}")
    return oid


def _dependency_names(raw: bytes) -> set[str]:
    try:
        manifest = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise _ManifestError from exc
    project = manifest.get("project", {})
    if not isinstance(project, dict):
        raise _ManifestError
    optional = project.get("optional-dependencies", {})
    if not isinstance(optional, dict):
        raise _ManifestError
    names = set()
    for group in (project.get("dependencies", []), *optional.values()):
        if not isinstance(group, list):
            raise _ManifestError
        for requirement in group:
            match = _REQUIREMENT_NAME.match(requirement) if isinstance(requirement, str) else None
            if match is None:
                raise _ManifestError
            names.add(_NAME_SEPARATORS.sub("-", match[1].lower()))
    return names


def _package_dependency_names(raw: bytes) -> set[str]:
    try:
        manifest = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise _ManifestError from exc
    if not isinstance(manifest, dict):
        raise _ManifestError
    names: set[str] = set()
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        group = manifest.get(key, {})
        if not isinstance(group, dict):
            raise _ManifestError
        names.update(group)
    return names


def _manifest_names(oids: dict[str, str], blobs: dict[str, bytes]) -> dict[str, set[str]]:
    names: dict[str, set[str]] = {}
    for path in _MANIFEST_PATHS:
        oid = oids.get(path)
        parse = _dependency_names if path == _PYPROJECT else _package_dependency_names
        try:
            names[path] = parse(blobs[oid]) if oid else set()
        except _ManifestError as exc:
            raise _ManifestError(f"invalid committed {path}") from exc
    return names


def _compare_relevant(repo: Path, before: str, after: str) -> StructureResult:
    after_tree = _read_tree(repo, after)
    try:
        map_oid = _map_blob_oid(repo, after, after_tree)
    except ArchitectureMapMissing:
        return None

    before_tree = _read_tree(repo, before)
    before_manifests = {
        path: oid
        for path in _MANIFEST_PATHS
        if (oid := _manifest_oid(before_tree, path)) is not None
    }
    after_manifests = {
        path: oid
        for path in _MANIFEST_PATHS
        if (oid := _manifest_oid(after_tree, path)) is not None
    }
    before_blobs = _read_source_blobs(repo, before_tree, *before_manifests.values())
    after_blobs = _read_source_blobs(repo, after_tree, map_oid, *after_manifests.values())
    map_blob = after_blobs[map_oid]
    before_arch = _architecture_from_tree(before, before_tree, before_blobs, map_blob)
    after_arch = _architecture_from_tree(after, after_tree, after_blobs, map_blob)
    files_added, files_removed = _file_changes(before_arch, after_arch)
    links_added, links_removed = _link_changes(before_arch, after_arch)
    before_names = _manifest_names(before_manifests, before_blobs)
    after_names = _manifest_names(after_manifests, after_blobs)
    change = StructureChange(
        files_added=files_added,
        files_removed=files_removed,
        links_added=links_added,
        links_removed=links_removed,
        dependencies_added=sorted(
            {name for path in _MANIFEST_PATHS for name in after_names[path] - before_names[path]}
        ),
    )
    return change if any(change.values()) else None


def _changed_paths(repo: Path, before: str, after: str) -> list[bytes] | None:
    raw = _git(
        repo,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        f"{before}^{{commit}}",
        f"{after}^{{commit}}",
        "--",
    )
    return None if raw is None else raw.split(b"\0")


def compare_structure(repo: Path, before: str, after: str) -> StructureResult:
    """Return structure facts, no change, or a reason the range could not be compared."""
    paths = _changed_paths(repo, before, after)
    if paths is None:
        return {"unavailable": "cannot read run commit range"}
    if not any(
        source_kind(decoded := os.fsdecode(path)) is not None
        or is_script_config(decoded)
        or any(path == metadata or path.startswith(metadata + b"/") for metadata in _METADATA_PATHS)
        for path in paths
    ):
        return None
    try:
        return _compare_relevant(repo, before, after)
    except ArchitectureMapError:
        return {"unavailable": "invalid committed architecture map"}
    except ProgressProjectError:
        return {"unavailable": "cannot read committed trees or files"}
    except _ManifestError as exc:
        return {"unavailable": str(exc)}


def _exact_pathspec(path: str) -> str:
    # Force glob matching even for plain names: a literal pathspec also matches
    # descendants when a file at that path is replaced by a directory.
    stem, dot, extension = path.rpartition(".")
    assert dot and (source_kind(path) is not None or path in _MANIFEST_PATHS)
    escaped = re.sub(r"([\\*?\[\]])", r"\\\1", stem)
    return f":(top,glob){escaped}[.]{extension}"


def structure_note_material(
    repo: Path, before: str, after: str
) -> tuple[list[_PartSummary], bytes]:
    """Read part summaries and the selected patch from the same trees as the facts."""
    after_tree = _read_tree(repo, after)
    before_tree = _read_tree(repo, before)
    map_oid = _map_blob_oid(repo, after, after_tree)
    parts, _ = _parse_map(_read_blobs(repo, [map_oid])[map_oid])
    before_files, _, _ = _assign_files(before_tree, parts)
    after_files, _, _ = _assign_files(after_tree, parts)
    scope = before_files.keys() | after_files.keys() | set(_MANIFEST_PATHS)
    changed = _changed_paths(repo, before, after)
    if changed is None:
        raise ProgressProjectError("cannot read run commit range")
    pathspecs = [_exact_pathspec(path) for raw in changed if (path := os.fsdecode(raw)) in scope]
    patches = []
    for i in range(0, len(pathspecs), 16):
        try:
            patch = _run_git(
                repo,
                f"--attr-source={after}",
                "diff",
                "--patch",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--no-relative",
                "--submodule=short",
                "--ignore-submodules=none",
                before,
                after,
                "--",
                *pathspecs[i : i + 16],
            )
        except subprocess.CalledProcessError as exc:
            if (exc.stderr or b"").startswith(b"unknown option: --attr-source="):
                raise ProgressProjectError(
                    "cannot read run patch: upgrade Git to a version that supports --attr-source "
                    "so the patch uses committed attributes"
                ) from None
            raise ProgressProjectError("cannot read run patch") from None
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ProgressProjectError("cannot read run patch") from None
        patches.append(patch)
    summaries = [
        _PartSummary(id=key, name=part["name"], summary=part["summary"])
        for key, part in parts.items()
    ]
    return summaries, b"".join(patches)
