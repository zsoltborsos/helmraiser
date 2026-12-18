"""Manage the remote host registry and project opt-ins."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

import typer

from helmraiser import config, hosts

host_app = typer.Typer(help="Manage and check remote hosts")


def _emit(as_json: bool, payload: Mapping[str, object], text: str) -> None:
    typer.echo(json.dumps(dict(payload)) if as_json else text)


def _error(as_json: bool, message: str) -> NoReturn:
    if as_json:
        typer.echo(json.dumps({"error": message}))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)


def _load_registry(
    as_json: bool,
) -> tuple[dict[str, Any], dict[str, hosts.Host], dict[str, dict[str, list[str]]]]:
    try:
        data = config.load_config()
        return data, hosts.load_hosts(data), hosts.load_remote_projects(data)
    except (OSError, ValueError) as exc:
        _error(as_json, str(exc))


def _canonical_remote_projects(
    projects: dict[str, dict[str, list[str]]],
) -> dict[str, list[str] | dict[str, list[str]]]:
    result: dict[str, list[str] | dict[str, list[str]]] = {}
    for project, by_stage in projects.items():
        if by_stage["verify"] == by_stage["evidence"]:
            if by_stage["verify"]:
                result[project] = by_stage["verify"]
        else:
            result[project] = {stage: by_stage[stage] for stage in hosts.STAGES if by_stage[stage]}
    return result


def _save(as_json: bool, data: dict[str, Any]) -> None:
    try:
        config.save_config(data)
    except OSError as exc:
        _error(as_json, str(exc))


def _find_host(as_json: bool, registry: dict[str, hosts.Host], name: str) -> hosts.Host:
    if name not in registry:
        _error(as_json, f"unknown host {name!r}")
    return registry[name]


def _project_git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode:
        raise ValueError(f"{path}: {result.stderr.strip() or f'git exit {result.returncode}'}")
    return result.stdout


def _project_root(project_dir: Path) -> Path:
    path = project_dir.expanduser().resolve()
    directory = _project_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = Path(directory.removesuffix("\n")).resolve()
    primary = common.parent
    error = f"{path}: repository has no primary checkout"
    # Validate the candidate as a checkout rooted here that uses the common Git
    # directory directly. A linked checkout can be non-bare even if its common repo is bare.
    try:
        actual = _project_git(primary, "rev-parse", "--absolute-git-dir", "--show-toplevel")
    except ValueError as exc:
        raise ValueError(error) from exc
    if actual != f"{common}\n{primary}\n":
        raise ValueError(error)
    return primary


@host_app.command("add")
def host_add(
    name: str,
    ssh: str = typer.Option(..., metavar="USER@ADDRESS"),
    port: int = typer.Option(22),
    slots: int = typer.Option(1),
    root: str | None = typer.Option(
        None, help="Remote directory (default: /home/<user>/helmraiser-host)"
    ),
    identity: str | None = typer.Option(None, help="Local SSH private-key path"),
    replace: bool = typer.Option(False, "--replace"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Register a remote host."""
    data, registry, _ = _load_registry(as_json)
    if name in registry and not replace:
        _error(as_json, f"host {name!r} already exists; use --replace to update it")
    entry = {
        "ssh": ssh,
        "port": port,
        "slots": slots,
        "root": f"/home/{ssh.split('@', 1)[0]}/helmraiser-host" if root is None else root,
        "identity": identity,
    }
    data["hosts"][name] = entry
    try:
        host = hosts.load_hosts(data)[name]
    except ValueError as exc:
        _error(as_json, str(exc))
    fields = host.as_dict()
    del fields["name"]
    data["hosts"][name] = fields
    _save(as_json, data)
    _emit(as_json, {"host": host.as_dict()}, f"Registered host {name} ({host.ssh}).")


@host_app.command("remove")
def host_remove(name: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Remove a host and its project opt-ins."""
    data, registry, projects = _load_registry(as_json)
    _find_host(as_json, registry, name)
    del data["hosts"][name]
    for by_stage in projects.values():
        for stage, names in by_stage.items():
            by_stage[stage] = [host for host in names if host != name]
    data["remote_projects"] = _canonical_remote_projects(projects)
    _save(as_json, data)
    _emit(as_json, {"name": name, "removed": True}, f"Removed host {name}.")


@host_app.command("list")
def host_list(as_json: bool = typer.Option(False, "--json")) -> None:
    """List hosts and the projects that use them."""
    _, registry, projects = _load_registry(as_json)
    entries = []
    lines = []
    for name, host in registry.items():
        stages_by_project: dict[str, list[str]] = {}
        for project, by_stage in projects.items():
            stages = [stage for stage in hosts.STAGES if name in by_stage[stage]]
            if stages:
                stages_by_project[project] = stages
        entries.append(
            {**host.as_dict(), "projects": list(stages_by_project), "stages": stages_by_project}
        )
        lines.append(f"{name}: {host.ssh} (port {host.port}, slots {host.slots})")
        lines.append(f"  root: {host.root}")
        lines.append(f"  identity: {host.identity or '(default)'}")
        labels = [
            f"{project} ({stages[0]})" if len(stages) == 1 else project
            for project, stages in stages_by_project.items()
        ]
        lines.append(f"  projects: {', '.join(labels) or '(none)'}")
    _emit(as_json, {"hosts": entries}, "\n".join(lines) or "No remote hosts configured.")


def _set_enabled(name: str, project_dir: Path, *, stage: str, enabled: bool, as_json: bool) -> None:
    if stage not in (*hosts.STAGES, "both"):
        _error(as_json, f"invalid --stage {stage!r}: expected verify, evidence or both")
    stages = list(hosts.STAGES) if stage == "both" else [stage]
    data, registry, projects = _load_registry(as_json)
    _find_host(as_json, registry, name)
    try:
        project = str(_project_root(project_dir))
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        _error(as_json, str(exc))

    by_stage = projects.setdefault(project, {key: [] for key in hosts.STAGES})
    for stage in stages:
        names = by_stage[stage]
        if enabled:
            if name not in names:
                names.append(name)
        else:
            by_stage[stage] = [host for host in names if host != name]
    data["remote_projects"] = _canonical_remote_projects(projects)
    _save(as_json, data)
    verb = "Enabled" if enabled else "Disabled"
    _emit(
        as_json,
        {"name": name, "project": project, "enabled": enabled, "stages": stages},
        f"{verb} host {name} for {project}.",
    )


@host_app.command("enable")
def host_enable(
    name: str,
    project_dir: Path,
    stage: str = typer.Option("both", help="Stage to enable: verify, evidence or both"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Opt a project in to using a remote host."""
    _set_enabled(name, project_dir, stage=stage, enabled=True, as_json=as_json)


@host_app.command("disable")
def host_disable(
    name: str,
    project_dir: Path,
    stage: str = typer.Option("both", help="Stage to disable: verify, evidence or both"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Opt a project out of using a remote host."""
    _set_enabled(name, project_dir, stage=stage, enabled=False, as_json=as_json)


def _show_check(report: hosts.HostCheck) -> str:
    lines = [
        f"{field}: {value if value is not None else '(unavailable)'}"
        for field, value in report.items()
        if field not in {"tools", "problems"}
    ]
    lines.append("tools:")
    lines.extend(f"  {tool}: {path or '(missing)'}" for tool, path in report["tools"].items())
    lines.append("problems:" if report["problems"] else "problems: (none)")
    lines.extend(f"  {problem}" for problem in report["problems"])
    return "\n".join(lines)


@host_app.command("check")
def host_check(name: str, as_json: bool = typer.Option(False, "--json")) -> None:
    """Probe a remote host and sync the running Helmraiser code."""
    _, registry, _ = _load_registry(as_json)
    host = _find_host(as_json, registry, name)
    try:
        commit, repo = hosts.code_commit()
    except RuntimeError as exc:
        _error(as_json, str(exc))
    report = hosts.check_host(host, commit=commit, repo=repo)
    _emit(as_json, report, _show_check(report))
    if not report["ok"]:
        raise typer.Exit(1)
