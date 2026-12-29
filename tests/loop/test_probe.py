"""Probe uses real detached Git worktrees and the preflight execution path."""

import os
import shlex
import stat
import subprocess
from pathlib import Path

import pytest

from helmraiser.isolation import relay
from helmraiser.isolation.process import ProcessIsolation
from helmraiser.loop import preflight, probe, services
from helmraiser.loop.verify import VerifyResult
from tests.loop.test_preflight import (
    SERVICE,
    _assert_remote_check_removed,
    _no_local_worktree,
    git,
    project_toml,
)
from tests.loop.test_preflight import config as config
from tests.loop.test_preflight import remote_check_config as remote_check_config
from tests.loop.test_remote_steps import _fake_ssh_fixture, batch, ssh_log  # noqa: F401
from tests.loop.test_remote_steps import remote_host as remote_host
from tests.mocks.fake_srt import FakeSrt


def commit(repo, **files):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "test revision")
    return git(repo, "rev-parse", "HEAD")


def run_row(repo, base, head):
    return {
        "project": str(repo),
        "run_id": "recorded-run",
        "task_id": "recorded-task",
        "base_commit": base,
        "head_commit": head,
    }


@pytest.fixture
def revisions(tmp_project, monkeypatch):
    base = commit(tmp_project, marker="base")
    head = commit(tmp_project, marker="head")
    commit(tmp_project, marker="newer")
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)
    return run_row(tmp_project, base, head)


def test_compares_numbered_commands(tmp_project, tmp_path, revisions, config, monkeypatch):
    commands = [
        "check",
        "regressed",
        "repaired",
        "broken",
        "slow",
        "launch",
        "lost",
        "check",
        "unstarted",
    ]
    base_codes = [0, 0, 3, 5, 0, 0, None, 2, 0]
    head_codes = [0, 1, 0, 6, None, -1, 0, 0, 1]
    seen = []

    def run_step(step, cwd, run_id, tail, env, wrap):
        side = (cwd / "marker").read_text()
        index = int(step.name.removeprefix("command-")) - 1
        code = (base_codes if side == "base" else head_codes)[index]
        seen.append((side, git(cwd, "rev-parse", "HEAD"), step.name))
        assert step.run == commands[index]
        assert step.timeout == 17
        error = "could not start" if code == -1 else None
        if side == "head" and step.run == "unstarted":
            error = "the sandbox did not start"
        return VerifyResult(
            step.name,
            code == 0,
            code,
            0.25,
            f"hidden line\n{side} last line",
            timed_out=side == "head" and index == 4,
            error=error,
        )

    monkeypatch.setattr(preflight, "run_step", run_step)
    payload = probe.run_probe(
        tmp_project, revisions, commands, config=config, data_dir=tmp_path, timeout=17, tail=1
    )

    assert seen == [
        (side, revisions[f"{side}_commit"], f"command-{n}")
        for side in ("base", "head")
        for n in range(1, len(commands) + 1)
    ]
    assert payload["ok"] is False
    assert [row["command"] for row in payload["commands"]] == commands
    assert [row["result"] for row in payload["commands"]] == [
        "passes",
        "regression",
        "fixed",
        "fails_on_both",
        "unknown",
        "unknown",
        "unknown",
        "fixed",
        "unknown",
    ]
    assert payload["commands"][0]["base"] == {
        "command": "check",
        "exit_code": 0,
        "passed": True,
        "timed_out": False,
        "error": None,
        "seconds": 0.25,
        "sandbox": "none",
        "tail": "base last line",
        "hints": [],
    }
    assert payload["commands"][4]["head"]["timed_out"] is True
    assert payload["commands"][5]["head"]["error"] == "could not start"
    assert payload["commands"][-1]["head"]["exit_code"] == 1
    assert payload["commands"][-1]["head"]["error"] == "the sandbox did not start"


@pytest.mark.parametrize("listening", [False, True], ids=["relay-failed", "command-exited-125"])
def test_relay_startup_and_command_can_fail_with_identical_output_and_status(
    tmp_project, tmp_path, revisions, config, monkeypatch, fake_docker, listening
):
    project_toml(tmp_project, SERVICE + "host_port = 56379\n")
    monkeypatch.setattr(services, "port_ready", lambda port: True)
    monkeypatch.setattr(relay, "RELAY_WAIT_TRIES", 1)
    # Run the real bootstrap without opening sockets. Fake its /proc/net/tcp check.
    tools = tmp_path / "tools"
    FakeSrt(tools, tmp_path / "unused", failures=0)
    (tools / "socat").symlink_to("/bin/true")
    (tools / "grep").symlink_to("/bin/true" if listening else "/bin/false")
    monkeypatch.setenv("PATH", str(tools), prepend=os.pathsep)
    monkeypatch.setenv("HTTP_PROXY", "http://user:token@localhost:3128")
    config["isolation"] = {"tmpdir": str(tmp_path / "sandbox")}
    message = "[helmraiser] service relay: relay for 127.0.0.1:56379 did not start"
    started = tmp_path / "started"
    command = f"echo ran >> {shlex.quote(str(started))}; echo {shlex.quote(message)} >&2; exit 125"

    payload = probe.run_probe(tmp_project, revisions, [command], config=config, data_dir=tmp_path)

    (comparison,) = payload["commands"]
    assert comparison["result"] == ("fails_on_both" if listening else "unknown")
    assert payload["ok"] is listening
    for side in ("base", "head"):
        result = comparison[side]
        assert result["exit_code"] == 125 and result["tail"] == message
        assert result["error"] == (None if listening else "the service relay did not start")
    assert (started.read_text() if started.exists() else "") == ("ran\nran\n" if listening else "")
    assert not list((tmp_path / "sandbox").glob("*.marker"))
    assert fake_docker.containers() == {}


@pytest.mark.parametrize("raised", [False, True])
def test_head_runs_after_base_setup_error(
    tmp_project, tmp_path, revisions, config, monkeypatch, raised
):
    if raised:
        run_preflight_steps = probe.run_preflight_steps

        def fail_base(repo, steps, *, ref, **kwargs):
            if ref == revisions["base_commit"]:
                raise preflight.PreflightError("isolation unavailable on base")
            return run_preflight_steps(repo, steps, ref=ref, **kwargs)

        monkeypatch.setattr(probe, "run_preflight_steps", fail_base)
    else:
        project_toml(
            tmp_project,
            "[defaults]\nrequire_approval = true\n"
            "setup = 'cat marker; test \"$(cat marker)\" = head'\n"
            "[setup]\nsandbox = 'host'\n",
        )

    def run_step(step, cwd: Path, *args):
        assert (cwd / "marker").read_text() == "head"
        return VerifyResult(step.name, True, 0, 1.0, "head passed")

    monkeypatch.setattr(preflight, "run_step", run_step)
    payload = probe.run_probe(tmp_project, revisions, ["check"], config=config, data_dir=tmp_path)

    assert payload["ok"] is False
    assert payload["base"]["error"] == (
        "isolation unavailable on base" if raised else "setup: exit 1"
    )
    if raised:
        assert payload["base"]["setup"] is None
    else:
        assert payload["base"]["setup"]["ok"] is False
        assert payload["base"]["setup"]["tail"] == "base"
        assert payload["head"]["setup"]["ok"] is True
    assert payload["head"]["error"] is None
    assert payload["commands"][0]["result"] == "unknown"
    assert payload["commands"][0]["base"] is None
    assert payload["commands"][0]["head"]["tail"] == "head passed"


def test_overlays_both_commits(tmp_project, tmp_path, config, monkeypatch):
    repo = tmp_project
    spaced = " :check [head] \t "
    fallback = "bin/old"
    (repo / "bin").mkdir()
    (repo / fallback).touch(mode=0o755)
    (repo / "demoted").touch(mode=0o755)
    base = commit(
        repo,
        **{"marker": "base", spaced: "base copy", ".gitattributes": "demoted filter=example\n"},
    )
    (repo / fallback).unlink()
    (repo / spaced).chmod(0o755)
    (repo / "demoted").chmod(0o644)
    head = commit(
        repo, **{"marker": "head", spaced: "head copy", "tests/new": "old", "demoted": "head text"}
    )
    git(repo, "config", "commit.gpgSign", "true")
    git(repo, "config", "--unset", "user.name")
    git(repo, "config", "--unset", "user.email")
    git(repo, "config", "user.useConfigOnly", "true")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    ident = subprocess.run(
        ["git", "config", "--get-regexp", r"^user\.(name|email)$"],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    assert ident.returncode == 1 and not ident.stdout
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 89\n")
    hook.chmod(0o755)
    sentinel = tmp_path / "overlay-index-hook-ran"
    config_hook = tmp_path / "index-hook"
    config_hook.write_text(
        '#!/bin/sh\ncase "$GIT_INDEX_FILE" in\n'
        f"  *helmraiser-probe-index-*) touch {shlex.quote(str(sentinel))} ;;\n"
        "esac\n"
    )
    config_hook.chmod(0o755)
    git(repo, "config", "hook.probe-test.event", "post-index-change")
    git(repo, "config", "hook.probe-test.command", shlex.quote(str(config_hook)))
    (repo / "staged").write_text("already staged")
    git(repo, "add", "staged")
    (repo / spaced).write_text("dirty checkout copy")
    (tmp_path / "binary=source").write_bytes(b"probe\0\xff\r\n")
    (tmp_path / "binary=source").chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)

    def state():
        return (
            git(repo, "show-ref"),
            git(repo, "symbolic-ref", "HEAD"),
            git(repo, "rev-parse", "HEAD"),
            (repo / ".git/index").read_bytes(),
            git(repo, "--no-optional-locks", "status", "--porcelain"),
            git(repo, "worktree", "list", "--porcelain"),
        )

    before = state()
    seen = []

    def run_step(step, cwd, *args):
        expected = {
            spaced: (b"head copy", "100755"),
            fallback: (b"probe\0\xff\r\n", "100755"),
            "tests/new": (b"probe\0\xff\r\n", "100644"),
            ":(top)new": (b"probe\0\xff\r\n", "100644"),
            "demoted": (b"head text", "100644"),
        }
        for path, (data, mode) in expected.items():
            assert (cwd / path).read_bytes() == data
            assert git(cwd, "--literal-pathspecs", "ls-tree", "HEAD", "--", path).split()[0] == mode
            assert bool((cwd / path).stat().st_mode & stat.S_IXUSR) == (mode == "100755")
        sha, parent = git(cwd, "rev-list", "--parents", "-1", "HEAD").split()
        assert sha != parent
        seen.append((parent, (cwd / "marker").read_text()))
        return VerifyResult(step.name, True, 0, 0.1, "ok")

    monkeypatch.setattr(preflight, "run_step", run_step)
    payload = probe.run_probe(
        repo,
        run_row(repo, base, head),
        ["check"],
        config=config,
        data_dir=tmp_path,
        files=[
            "./tests//new=binary=source",
            spaced,
            f"{fallback}=binary=source",
            ":(top)new=binary=source",
            "demoted",
        ],
    )

    assert payload["ok"] is True
    assert payload["files"] == ["tests/new", spaced, fallback, ":(top)new", "demoted"]
    assert payload["base"]["commit"] == base
    assert payload["head"]["commit"] == head
    assert seen == [(base, "base"), (head, "head")]
    assert state() == before
    assert not sentinel.exists()


INVALID_FILES = [
    (["=local"], "invalid --file destination"),
    ([".=local"], "invalid --file destination"),
    (["/absolute=local"], "/absolute"),
    (["dst/=local"], "dst/"),
    (["a/../dst=local"], "a/../dst"),
    (["x/.GiT/config=local"], "x/.GiT/config"),
    ([".git/config=local"], "'.git/config'"),
    (["new=local", "./new=local"], "duplicate --file destination 'new'"),
    (["new/child=local", "new=local"], "overlapping --file destinations 'new' and 'new/child'"),
    (["base-dir=local"], "directory on base"),
    (["head-dir=local"], "directory on head"),
    (["base-leaf/new=local"], "non-directory 'base-leaf' on base"),
    (["link/new=local"], "non-directory 'link' on head"),
    (["valid=local", "missing"], "'missing' is not a regular file on head"),
    (["link"], "'link' is not a regular file on head"),
    (["dst="], "--file source ''"),
    (["dst=local-dir"], "source 'local-dir'"),
    (["dst=missing-local"], "source 'missing-local'"),
    (["dst=unreadable"], "source 'unreadable'"),
    (["dst=local-fifo"], "source 'local-fifo'"),
    (["dst=local-link"], "source 'local-link'"),
]


@pytest.fixture
def invalid_file_sources(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "local").touch()
    (tmp_path / "unreadable").touch()
    (tmp_path / "local-dir").mkdir()
    os.mkfifo(tmp_path / "local-fifo")
    (tmp_path / "local-link").symlink_to("local")
    actual_open = os.open

    def deny_open(path, flags, *args, **kwargs):
        if path == "unreadable":
            raise PermissionError("test permission denied")
        return actual_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_open)


@pytest.mark.parametrize(("files", "message"), INVALID_FILES)
@pytest.mark.usefixtures("invalid_file_sources")
def test_invalid_files_never_create_worktrees(
    tmp_project, tmp_path, config, monkeypatch, files, message
):
    repo = tmp_project
    base = commit(repo, **{"base-dir/file": "base", "base-leaf": "base"})
    git(repo, "rm", "-r", "base-dir", "base-leaf")
    (repo / "link").symlink_to("README.md")
    head = commit(repo, **{"head-dir/file": "head"})
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)
    monkeypatch.setattr(preflight, "create_throwaway_worktree", _no_local_worktree)
    with pytest.raises(probe.ProbeValidationError) as fail:
        probe.run_probe(
            repo,
            run_row(repo, base, head),
            ["check"],
            config=config,
            data_dir=tmp_path,
            files=files,
        )
    assert message in str(fail.value)


@pytest.mark.parametrize("interrupt", [False, True])
def test_overlay_index_cleanup(tmp_project, tmp_path, revisions, config, monkeypatch, interrupt):
    actual_git = probe._git
    indexes = []

    def check_git(repo, *args, **kwargs):
        if "read-tree" in args:
            index = Path(kwargs["env"]["GIT_INDEX_FILE"])
            assert not index.exists()
            assert stat.S_IMODE(index.parent.stat().st_mode) == 0o700
            indexes.append(index)
        if "write-tree" in args and len(indexes) == 1:
            assert indexes[0].is_file()
            if interrupt:
                raise KeyboardInterrupt
            raise probe._GitError("test index failure")
        return actual_git(repo, *args, **kwargs)

    def run():
        return probe.run_probe(
            tmp_project,
            revisions,
            ["check"],
            files=["marker"],
            config=config,
            data_dir=tmp_path,
        )

    monkeypatch.setattr(probe, "_git", check_git)
    monkeypatch.setattr(
        preflight,
        "run_step",
        lambda step, *args: VerifyResult(step.name, True, 0, 0.0, "head passed"),
    )
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            run()
        assert len(indexes) == 1
    else:
        payload = run()
        assert len(indexes) == 2
        assert payload["base"]["error"] == "could not build file overlay: test index failure"
        assert payload["commands"][0]["base"] is None
        assert payload["commands"][0]["head"]["passed"] is True
        assert not payload["ok"]
    assert all(not index.parent.exists() for index in indexes)
    assert os.environ.get("GIT_INDEX_FILE") not in {str(index) for index in indexes}


def test_verify_host_receives_overlays(remote_host, remote_check_config, tmp_path, monkeypatch):
    remote = remote_host
    repo = remote.batch.project
    base = commit(repo, marker="base")
    head = commit(repo, marker="head", **{"head.txt": "from head"})
    source = tmp_path / "local.txt"
    source.write_text("from local")
    monkeypatch.setattr(preflight, "create_throwaway_worktree", _no_local_worktree)
    payload = probe.run_probe(
        repo,
        run_row(repo, base, head),
        ['printf "%s\\n" "$HELMRAISER_WORKTREE"; paste -d : marker head.txt local.txt; echo'],
        config=remote_check_config,
        data_dir=remote.data_dir,
        files=["head.txt", f"local.txt={source}"],
    )

    assert payload["ok"] is True
    (command,) = payload["commands"]
    for side in ("base", "head"):
        assert payload[side]["host"]["name"] == "lab"
        worktree, output = command[side]["tail"].splitlines()
        assert output == f"{side}:from head:from local"
        assert Path(worktree).is_relative_to(remote.host.root / "worktrees")
        _assert_remote_check_removed(remote, remote_check_config, Path(worktree).name)
