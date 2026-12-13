"""``[remote]`` in ``.helmraiser/project.toml``: ref pattern validation."""

from pathlib import Path

import pytest

from helmraiser.task.project import load_project_defaults


def write_project(project: Path, text: str) -> Path:
    path = project / ".helmraiser" / "project.toml"
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8")
    return path


def test_project_remote_refs_preserve_order(tmp_path: Path):
    write_project(tmp_path, '[remote]\nrefs = ["refs/remotes/origin/release/*", "refs/tags/*"]\n')

    assert load_project_defaults(tmp_path).remote_refs == (
        "refs/remotes/origin/release/*",
        "refs/tags/*",
    )


@pytest.mark.parametrize("text", [None, "[defaults]\n", "[remote]\n", "[remote]\nrefs = []\n"])
def test_project_remote_refs_default_empty(tmp_path: Path, text: str | None):
    if text is not None:
        write_project(tmp_path, text)

    assert load_project_defaults(tmp_path).remote_refs == ()


@pytest.mark.parametrize(
    ("pattern", "toml_pattern"),
    [
        ("refs/tags/v1", "refs/tags/v1"),
        ("refs/heads/*", "refs/heads/*"),
        ("refs/helmraiser/*", "refs/helmraiser/*"),
        ("refs/remotes/*/release/*", "refs/remotes/*/release/*"),
        ("refs/tags/v*/release", "refs/tags/v*/release"),
        ("refs/tags/bad.lock/*", "refs/tags/bad.lock/*"),
        ("refs/tags/bad\0/*", r"refs/tags/bad\u0000/*"),
    ],
)
def test_invalid_project_remote_ref_pattern(tmp_path: Path, pattern: str, toml_pattern: str):
    path = write_project(tmp_path, f'[remote]\nrefs = ["refs/tags/*", "{toml_pattern}"]\n')

    with pytest.raises(ValueError) as exc:
        load_project_defaults(tmp_path)

    assert str(exc.value).startswith(f"{path}: remote.refs[1] ")
    assert repr(pattern) in str(exc.value)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('remote = "refs/tags/*"\n', "[remote] must be a table"),
        ('[remote]\nrefs = "refs/tags/*"\n', "remote.refs must be a list of strings"),
        ('[remote]\nrefs = ["refs/tags/*", 1]\n', "remote.refs must be a list of strings"),
    ],
)
def test_invalid_project_remote_refs(tmp_path: Path, text: str, message: str):
    path = write_project(tmp_path, text)

    with pytest.raises(ValueError) as exc:
        load_project_defaults(tmp_path)

    assert str(exc.value) == f"{path}: {message}"
