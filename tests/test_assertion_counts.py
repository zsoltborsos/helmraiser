import subprocess
from pathlib import Path

import pytest

OLD_TEST = "tests/test_numbers.py"
NEW_TEST = "tests/test_sequences.py"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def rename_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Probe")
    _git(tmp_path, "config", "user.email", "probe@example.invalid")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _git(tmp_path, "config", "core.hooksPath", "/dev/null")
    _git(tmp_path, "config", "diff.renames", "true")

    (tmp_path / "tests").mkdir()
    (tmp_path / OLD_TEST).write_text(
        "def test_numbers():\n"
        "    numbers = list(range(21))\n"
        + "".join(f"    assert numbers[{i}] == {i}\n" for i in range(1, 21))
        + '    assert "assert" not in str(numbers)\n'
        "    assert (\n        numbers[0] == 0\n    )\n"
        "    assertion_total = len(numbers)\n"
    )
    (tmp_path / "notes.py").write_text("assert True\n")
    _git(tmp_path, "add", "--", OLD_TEST, "notes.py")
    _git(tmp_path, "commit", "-qm", "Baseline")
    return tmp_path, _git(tmp_path, "rev-parse", "HEAD")


def _run_guard(repo: Path, base: str, *revs: str) -> subprocess.CompletedProcess[str]:
    guard = Path(__file__).resolve().parents[1] / "scripts/assertion-counts.sh"
    return subprocess.run(
        ["bash", str(guard), base, *revs],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("explicit_head", [False, True], ids=["worktree", "head"])
def test_detects_assertion_drop_in_renamed_test_file(rename_repo, explicit_head):
    repo, base = rename_repo
    _git(repo, "mv", "--", OLD_TEST, NEW_TEST)
    new_test = repo / NEW_TEST
    original = new_test.read_text()
    new_test.write_text(original.replace("    assert numbers[1] == 1\n", ""))
    (repo / "notes.py").write_text("# Not a test file\n")

    if explicit_head:
        _git(repo, "add", "--", NEW_TEST, "notes.py")
        _git(repo, "commit", "-qm", "Rename test and remove an assertion")
        new_test.write_text(original)  # Only the explicit HEAD should show a drop.
        result = _run_guard(repo, base, _git(repo, "rev-parse", "HEAD"))
    else:
        result = _run_guard(repo, base)

    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout == f"{NEW_TEST} 22 -> 21  DROPPED\n"


@pytest.mark.parametrize("explicit_head", [False, True], ids=["worktree", "head"])
def test_unchanged_renamed_test_file(rename_repo, explicit_head):
    repo, base = rename_repo
    _git(repo, "mv", "--", OLD_TEST, NEW_TEST)

    if explicit_head:
        _git(repo, "commit", "-qm", "Rename test")
        result = _run_guard(repo, base, _git(repo, "rev-parse", "HEAD"))
    else:
        result = _run_guard(repo, base)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == f"{NEW_TEST} 22 -> 22\n"


def test_ignores_non_test_file_changes(rename_repo):
    repo, base = rename_repo
    (repo / "notes.py").write_text("# Not a test file\n")

    result = _run_guard(repo, base)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "no test files changed\n"
