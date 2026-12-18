"""Project co-change rule parsing and matching."""

import pytest

from helmraiser.task.cochange import CoChangeMatch, CoChangeRule, match_co_change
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


def test_co_change_matches_tracked_directory_and_new_literal():
    yaml = CoChangeRule("workflows/*.yaml", ("tests/test_pins.py",))
    nested = CoChangeRule("workflows/nested/*.json", ("tests/test_json.py",))
    rules = (nested, yaml)
    tracked = {"workflows/ci.yaml", "workflows/build.yaml", "workflows/nested/skip.yaml"}
    paths = ("workflows/", "workflows/ci.yaml", "workflows/new.yaml")
    assert match_co_change(paths, rules, tracked) == (
        CoChangeMatch(
            yaml, ("workflows/build.yaml", "workflows/ci.yaml", "workflows/new.yaml"), yaml.add
        ),
    )
    assert match_co_change(("workflows/c?.yaml",), rules, tracked) == (
        CoChangeMatch(yaml, ("workflows/ci.yaml",), yaml.add),
    )
    assert match_co_change(("workflows/n??.yaml",), rules, tracked) == ()
    assert match_co_change(("README.md",), rules, tracked) == ()
    assert match_co_change(None, rules, tracked) == ()
    assert match_co_change((), rules, tracked) == ()


def test_co_change_coverage_and_no_chaining():
    pin = "tests/test_pins.py"
    docs = "docs/changelog.md"
    workflow = CoChangeRule(
        "workflows/*.yaml",
        ("README.md", "docs/reference.md", "docs/**", pin, "docs/*.md"),
    )
    followup = CoChangeRule(pin, (docs,), "warn")
    paths = ("workflows/new.yaml", "docs/**", "README.md")
    rules = (workflow, followup)
    assert match_co_change(paths, rules, {pin}) == (
        CoChangeMatch(workflow, ("workflows/new.yaml",), (pin, "docs/*.md")),
    )
    assert match_co_change((*paths, pin), rules, {pin}) == (
        CoChangeMatch(workflow, ("workflows/new.yaml",), ("docs/*.md",)),
        CoChangeMatch(followup, (pin,), ()),
    )


def test_co_change_stamped_paths_cover_companions_but_do_not_trigger():
    workflow = "workflows/ci.yaml"
    pin = "tests/test_pins.py"
    docs = "docs/new.md"
    initial = CoChangeRule("workflows/*.yaml", ("tests/**", pin, docs, "docs/other.md"))
    pin_rule = CoChangeRule("tests/*.py", ("extra-pins.md",))
    docs_rule = CoChangeRule("docs/*.md", ("extra-docs.md",))
    rules = (initial, pin_rule, docs_rule)
    paths = ("workflows/", "tests/**", docs)
    tracked = {workflow, pin}
    stamped = {"tests/**", docs}

    assert match_co_change(paths, rules, tracked, intake_added=stamped) == (
        CoChangeMatch(initial, (workflow,), ("docs/other.md",)),
    )
    assert match_co_change((*paths, "tests/"), rules, tracked, intake_added=stamped) == (
        CoChangeMatch(initial, (workflow,), ("docs/other.md",)),
        CoChangeMatch(pin_rule, (pin,), ("extra-pins.md",)),
    )
