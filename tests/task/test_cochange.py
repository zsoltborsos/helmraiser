"""Project co-change rule parsing and matching."""

import pytest

from helmraiser.task.cochange import CoChangeRule
from helmraiser.task.project import PROJECT_FILE, load_project_defaults

GOOD_RULE = '{ when = "workflows/*.yaml", add = ["tests/test_workflow_pins.py"] }'


def _project_toml(project, text):
    path = project / PROJECT_FILE
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_co_change_loads_rules_in_order(tmp_project):
    assert load_project_defaults(tmp_project).co_change == ()
    _project_toml(tmp_project, "[defaults]\nbase = 'main'\n")
    assert load_project_defaults(tmp_project).co_change == ()
    _project_toml(
        tmp_project,
        "[[co_change]]\n"
        'when = "./.vscode/**"\n'
        'add = ["docs//reference.md", "./tests/test_citations.py"]\n'
        'mode = "warn"\n'
        "[[co_change]]\n"
        'when = "workflows/*.yaml"\n'
        'add = ["tests/test_workflow_pins.py"]\n',
    )
    assert load_project_defaults(tmp_project).co_change == (
        CoChangeRule("./.vscode/**", ("docs//reference.md", "./tests/test_citations.py"), "warn"),
        CoChangeRule("workflows/*.yaml", ("tests/test_workflow_pins.py",), "add"),
    )


@pytest.mark.parametrize(
    ("bad_rule", "field"),
    [
        ('"not a table"', "must be a table"),
        ('{ add = ["test.py"] }', ".when"),
        ('{ when = "src/*.py" }', ".add"),
        ('{ when = ["src/*.py"], add = ["test.py"] }', ".when"),
        ('{ when = "/src/*.py", add = ["test.py"] }', ".when"),
        ('{ when = "src/*.py", add = ["test.py"], typo = true }', "unknown key(s) typo"),
        ('{ when = "src/*.py", add = ["test.py"], mode = "skip" }', ".mode"),
        ('{ when = "src/*.py", add = ["test.py"], mode = ["add"] }', ".mode"),
        ('{ when = "src/*.py", add = [] }', ".add"),
        ('{ when = "src/*.py", add = ["/test.py"] }', ".add"),
        ('{ when = "src/*.py", add = ["docs/../test.py"] }', ".add"),
        ('{ when = "src/*.py", add = ["sub/.vscode/settings.json"] }', ".add"),
        ('{ when = "src/*.py", add = [".gitconfig"], mode = "warn" }', ".add"),
    ],
)
def test_co_change_rejects_invalid_rules(tmp_project, bad_rule, field):
    path = _project_toml(tmp_project, f"co_change = [{GOOD_RULE}, {bad_rule}]\n")
    with pytest.raises(ValueError) as exc:
        load_project_defaults(tmp_project)
    assert f"{path}: co_change[1]" in str(exc.value)
    assert field in str(exc.value)


def test_co_change_requires_array_of_tables(tmp_project):
    path = _project_toml(tmp_project, f"co_change = {GOOD_RULE}\n")
    with pytest.raises(ValueError) as exc:
        load_project_defaults(tmp_project)
    assert f"{path}: co_change must be an array of tables" in str(exc.value)


def test_co_change_does_not_relax_top_level_keys(tmp_project):
    path = _project_toml(tmp_project, f"co_change = [{GOOD_RULE}]\nscuot = []\n")
    with pytest.raises(ValueError) as exc:
        load_project_defaults(tmp_project)
    assert f"{path}: unknown key(s) scuot" in str(exc.value)
