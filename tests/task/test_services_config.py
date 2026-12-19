"""``[[services]]`` and ``[[verify]]`` in ``.helmraiser/project.toml``."""

from __future__ import annotations

from pathlib import Path

import pytest

from helmraiser.task.loader import parse_task
from helmraiser.task.model import VerifyStep
from helmraiser.task.project import ServiceSpec, effective_verify, load_project_defaults

POSTGRES = """
[[services]]
name = "postgres"
image = "postgres:16"
env = { POSTGRES_PASSWORD = "helmraiser", POSTGRES_DB = "$DB_NAME" }
port = 5432
command = ["postgres", "-c", "fsync=off"]
ready_timeout = 90
ready = ["pg_isready", "-U", "postgres"]
provides = { DATABASE_URL = "postgresql://postgres:helmraiser@{host}:{port}/app" }

[[services]]
name = "qdrant"
image = "qdrant/qdrant:latest"
port = 6333
provides = { QDRANT_URL = "http://{host}:{port}" }
"""


def write(project: Path, text: str) -> None:
    path = project / ".helmraiser" / "project.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_services_are_parsed_in_order(tmp_path: Path):
    write(tmp_path, POSTGRES)

    services = load_project_defaults(tmp_path).services

    assert services == (
        ServiceSpec(
            name="postgres",
            image="postgres:16",
            port=5432,
            env={"POSTGRES_PASSWORD": "helmraiser", "POSTGRES_DB": "$DB_NAME"},
            command=("postgres", "-c", "fsync=off"),
            ready_timeout=90,
            provides={"DATABASE_URL": "postgresql://postgres:helmraiser@{host}:{port}/app"},
            ready=("pg_isready", "-U", "postgres"),
        ),
        ServiceSpec(
            name="qdrant",
            image="qdrant/qdrant:latest",
            port=6333,
            provides={"QDRANT_URL": "http://{host}:{port}"},
        ),
    )
    assert services[1].ready_timeout == 60 and services[1].command == ()
    assert services[1].ready == ()


def test_no_services_by_default(tmp_path: Path):
    write(tmp_path, "[defaults]\nsetup = 'true'\n")
    assert load_project_defaults(tmp_path).services == ()


BASE = 'name = "db"\nimage = "postgres:16"\nport = 5432\n'


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (BASE + "volume = 'x'\n", "unknown key(s) volume"),
        ('image = "postgres:16"\nport = 5432\n', "name must be a slug"),
        ('name = "Postgres"\nimage = "x"\nport = 1\n', "name must be a slug"),
        ('name = "db-"\nimage = "x"\nport = 1\n', "name must be a slug"),
        ('name = "' + "a" * 33 + '"\nimage = "x"\nport = 1\n', "name must be a slug"),
        ('name = "db"\nimage = " "\nport = 1\n', "services.db.image must be a non-empty string"),
        ('name = "db"\nport = 1\n', "services.db.image must be a non-empty string"),
        ('name = "db"\nimage = "x"\nport = 0\n', "port must be an integer from 1 to 65535"),
        ('name = "db"\nimage = "x"\nport = 65536\n', "port must be an integer from 1 to 65535"),
        ('name = "db"\nimage = "x"\nport = "5432"\n', "port must be an integer from 1 to 65535"),
        ('name = "db"\nimage = "x"\nport = true\n', "port must be an integer from 1 to 65535"),
        ('name = "db"\nimage = "x"\n', "port must be an integer from 1 to 65535"),
        (BASE + "host_port = 0\n", "host_port must be an integer from 1 to 65535"),
        (BASE + 'host_port = "55440"\n', "host_port must be an integer from 1 to 65535"),
        (BASE + 'command = "postgres"\n', "command must be a list of strings"),
        (BASE + "command = [1]\n", "command must be a list of strings"),
        (BASE + "ready_timeout = 0\n", "ready_timeout must be a positive integer"),
        (BASE + "ready_timeout = 1.5\n", "ready_timeout must be a positive integer"),
        (BASE + 'ready = "pg_isready"\n', "ready must be a non-empty list of strings"),
        (BASE + "ready = []\n", "ready must be a non-empty list of strings"),
        (BASE + "ready = [1]\n", "ready must be a non-empty list of strings"),
        (BASE + 'ready = [" "]\n', "ready must be a non-empty list of strings"),
        (BASE + 'env = "X=1"\n', "services.db.env must be a table"),
        (BASE + "env = { X = 1 }\n", "services.db.env.X must be a string"),
        (BASE + 'env = { "1X" = "1" }\n', "'1X' is not a valid environment variable name"),
        (BASE + 'provides = { URL = "{port" }\n', "services.db.provides.URL"),
        (BASE + 'provides = { URL = "{user}:{port}" }\n', "unknown placeholder 'user'"),
        (BASE + 'provides = { URL = "{0}" }\n', "unknown placeholder '0'"),
        (BASE + "provides = { URL = 5 }\n", "services.db.provides.URL must be a string"),
    ],
)
def test_invalid_service_is_rejected(tmp_path: Path, body: str, message: str):
    write(tmp_path, "[[services]]\n" + body)
    with pytest.raises(ValueError, match="project.toml") as info:
        load_project_defaults(tmp_path)
    assert message in str(info.value)


def test_services_must_be_an_array_of_tables(tmp_path: Path):
    write(tmp_path, "[services]\nname = 'db'\n")
    with pytest.raises(ValueError, match=r"array of tables \(\[\[services\]\]\)"):
        load_project_defaults(tmp_path)


def test_names_are_unique(tmp_path: Path):
    write(tmp_path, f"[[services]]\n{BASE}\n[[services]]\n{BASE}")
    with pytest.raises(ValueError, match="duplicate service name db"):
        load_project_defaults(tmp_path)


def test_a_fixed_host_port_is_parsed_and_unique(tmp_path: Path):
    write(tmp_path, f"[[services]]\n{BASE}host_port = 55440\n")
    (service,) = load_project_defaults(tmp_path).services
    assert service.host_port == 55440
    write(
        tmp_path,
        f"[[services]]\n{BASE}host_port = 55440\n"
        "[[services]]\nname = 'cache'\nimage = 'redis:7'\nport = 6379\nhost_port = 55440\n",
    )
    with pytest.raises(ValueError, match="duplicate host_port 55440"):
        load_project_defaults(tmp_path)


def test_a_variable_is_provided_by_one_service_only(tmp_path: Path):
    write(
        tmp_path,
        f"[[services]]\n{BASE}provides = {{ URL = '{{port}}' }}\n"
        "[[services]]\nname = 'cache'\nimage = 'redis:7'\nport = 6379\n"
        "provides = { URL = '{port}' }\n",
    )
    with pytest.raises(ValueError, match="duplicate provided variable URL"):
        load_project_defaults(tmp_path)


def test_project_verify_parses_in_order_and_allows_approved_host(tmp_path: Path):
    write(
        tmp_path,
        """[defaults]
require_approval = true
[[verify]]
name = "lint"
run = "  make lint  "
[[verify]]
name = "Lint"
run = "make host-lint"
timeout = 12
sandbox = "host"
""",
    )

    assert load_project_defaults(tmp_path).verify == (
        VerifyStep("lint", "  make lint  ", timeout=300),
        VerifyStep("Lint", "make host-lint", timeout=12, sandbox="host"),
    )


def test_project_verify_is_empty_by_default(tmp_path: Path):
    assert load_project_defaults(tmp_path).verify == ()
    write(tmp_path, "[defaults]\nsetup = 'true'\n")
    assert load_project_defaults(tmp_path).verify == ()


VERIFY = '[[verify]]\nname = "lint"\nrun = "make lint"\n'


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("[verify]\n", "verify must be an array of tables ([[verify]])"),
        ("verify = [1]\n", "verify[0] must be a table"),
        ('[[verify]]\nrun = "true"\n', "verify[0].name must be a non-empty string"),
        (VERIFY.replace('"lint"', '" "'), "verify[0].name must be a non-empty string"),
        (VERIFY.replace('"lint"', "1"), "verify[0].name must be a non-empty string"),
        ('[[verify]]\nname = "lint"\n', "verify[0].run must be a non-empty string"),
        (VERIFY.replace('"make lint"', '" "'), "verify[0].run must be a non-empty string"),
        (VERIFY.replace('"make lint"', "true"), "verify[0].run must be a non-empty string"),
        (VERIFY + 'other = "x"\n', "verify[0]: unknown key(s) other"),
        (VERIFY + "red_on_base = true\n", "verify[0]: unknown key(s) red_on_base"),
        (VERIFY + 'red_output = "expected"\n', "verify[0]: unknown key(s) red_output"),
        *[
            (VERIFY + f"timeout = {value}\n", "verify[0].timeout must be a positive integer")
            for value in ("0", "-1", "1.5", '"10"', "true")
        ],
        (VERIFY + VERIFY, "verify[1]: duplicate verify step name 'lint'"),
        (VERIFY.replace('"lint"', '"task-paths"'), "verify[0].name 'task-paths' is reserved"),
        (VERIFY + 'sandbox = "process"\n', 'verify[0].sandbox must be "host"'),
        (
            VERIFY + 'sandbox = "host"\n',
            'verify[0].sandbox = "host" requires defaults.require_approval = true',
        ),
    ],
)
def test_project_verify_rejects_invalid_entries(tmp_path: Path, body: str, message: str):
    write(tmp_path, body)
    with pytest.raises(ValueError) as exc:
        load_project_defaults(tmp_path)
    assert str(exc.value).startswith(f"{tmp_path / '.helmraiser/project.toml'}: {message}")


def test_project_verify_merge_keeps_task_steps_and_order(tmp_path: Path):
    write(tmp_path, VERIFY + VERIFY.replace("lint", "types") + VERIFY.replace("lint", "Lint"))
    defaults = load_project_defaults(tmp_path)
    frontmatter = f"---\nid: demo\nproject: {tmp_path}\n"
    task = parse_task(
        frontmatter + "verify:\n- {name: lint, run: make task-lint, timeout: 10}\n"
        "- {name: test, run: make test, red_on_base: true, red_output: failed}\n---\n",
        tmp_path / "task.md",
        {},
    )
    empty_task = parse_task(frontmatter + "---\n", tmp_path / "task.md", {})
    task_steps = (
        VerifyStep("lint", "make task-lint", timeout=10),
        VerifyStep("test", "make test", red_on_base=True, red_output="failed"),
    )

    assert effective_verify(task, defaults) == (
        *task_steps,
        VerifyStep("types", "make types"),
        VerifyStep("Lint", "make Lint"),
    )
    assert effective_verify(empty_task, defaults) == defaults.verify
    assert task.verify == task_steps
