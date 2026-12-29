"""Run estimates are fixed at first start and compared with landed-run costs."""

import json
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, commands, monitor
from helmraiser.loop import stats
from helmraiser.loop.runner import GovernedRun
from helmraiser.pi.protocol import Usage
from helmraiser.task.loader import load_task, render_task
from tests.cli.test_status_report_log import seed_run
from tests.loop.test_planned_runs import REVIEW
from tests.loop.test_stats import NOW, _pick_pair, build
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter


def _save_task(task, ledger):
    text = render_task(task)
    task.source_path.write_text(text, encoding="utf-8")
    ledger.upsert_task(task, text)


def _passing_adapter(filename="done.txt", *, cost=0.0):
    return ScriptedPiAdapter(
        {
            "implement": PiScript(files=[(filename, "ok\n")], usage=Usage(cost_usd=cost)),
            "review": PiScript(final_text=REVIEW),
        }
    )


@pytest.mark.parametrize(
    ("extra", "size", "source"),
    [
        ({"size": "S"}, "S", "manual"),
        ({"size": "M", "source": "scout-findings"}, "M", "scout"),
        ({"source": "scout-findings", "queued_by": "helmraiser"}, None, "auto"),
    ],
)
async def test_run_start_records_estimate(make_task, make_run, ledger, extra, size, source):
    task = replace(make_task(max_cost_usd=3.0), extra=extra)
    _save_task(task, ledger)
    run, _ = make_run(task, _passing_adapter())

    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.pending_approval == "merge"
    (start,) = ledger.events(run.run_id, types=("run_start",))
    assert start["payload"]["estimate"] == {"cost_usd": 3.0, "size": size, "source": source}


def test_stats_estimates_count_only_landed_runs_in_window(ledger, make_task):
    task_id = make_task().task_id

    def record(rid, size, source, estimate):
        ledger.append_event(
            rid,
            "helmraiser",
            "run_start",
            {"estimate": {"cost_usd": estimate, "size": size, "source": source}},
        )

    for rid, size, source, estimate, cost in (
        ("winner", "S", "manual", 4, 1),
        ("exact", "S", "scout", 4, 4),
        ("over", "S", "scout", 4, 6),
        ("zero", None, "auto", 0, 2),
        ("medium", "M", "manual", 8, 4),
    ):
        seed_run(ledger, task_id, rid, "landed", started_at=NOW - 100, ended_at=NOW, cost=cost)
        record(rid, size, source, estimate)

    seed_run(ledger, task_id, "legacy", "landed", started_at=NOW - 100, ended_at=NOW, cost=90)
    ledger.append_event("legacy", "helmraiser", "run_start", {})
    record("legacy", "L", "manual", 100)  # A later start cannot fill in an old estimate.
    for i, (rid, status, start, end, reason) in enumerate(
        [
            ("failed", "failed", NOW - 100, NOW, "budget:iterations"),
            ("unfinished", "running", NOW - 100, None, None),
            ("loser", "failed", NOW - 100, NOW, "rejected"),
            ("older", "landed", NOW - 8 * 86400, NOW, None),
        ]
    ):
        seed_run(
            ledger,
            task_id,
            rid,
            status,
            started_at=start,
            ended_at=end,
            cost=200 + i,
            failure_reason=reason,
        )
        record(rid, "L", "manual", 100 + i)
    experiment = ledger.start_experiment("estimate", {"A": {}, "B": {}}, quota_brake=0.8)
    _pick_pair(ledger, experiment, task_id, "winner", "loser")

    data = build(ledger, since="7d")

    assert data["runs"]["overall"]["landed"] == 6
    assert data["runs"]["overall"]["pair_rejected"] == 1
    estimates = data["estimates"]
    assert estimates["not_recorded"] == 1
    assert list(estimates["by_size"]) == ["M", "S", "none"]
    assert list(estimates["by_source"]) == ["auto", "manual", "scout"]

    def row(runs, estimate, cost, over, median, p90):
        return {
            "runs": runs,
            "estimated_usd": estimate,
            "cost_usd": cost,
            "over_estimate": over,
            "cost_to_estimate": {"median": median, "p90": p90},
        }

    zero = row(1, 0, 2, 1, None, None)
    assert estimates == {
        "overall": row(5, 20, 17, 2, 0.75, pytest.approx(1.35)),
        "by_size": {
            "M": row(1, 8, 4, 0, 0.5, 0.5),
            "S": row(3, 12, 11, 1, 1.0, pytest.approx(1.4)),
            "none": zero,
        },
        "by_source": {
            "auto": zero,
            "manual": row(2, 12, 5, 0, 0.375, pytest.approx(0.475)),
            "scout": row(2, 8, 10, 1, 1.25, pytest.approx(1.45)),
        },
        "not_recorded": 1,
    }
    lines = stats.render_stats(data).splitlines()
    assert "Estimates: (not recorded=1)" in lines
    assert (
        "    S: runs=3, estimated=$12.00, cost=$11.00, median 100% of estimate (p90 140%), over=1"
        in lines
    )
    assert "    none: runs=1, estimated=$0.00, cost=$2.00, ratio unavailable, over=1" in lines


async def test_rework_keeps_first_estimate_in_show_and_stats(
    make_task, make_run, ledger, data_dir, config, monkeypatch
):
    for module in (commands, monitor, stats):
        monkeypatch.setattr(module, "load_config", lambda: config)
    cli = CliRunner()

    def invoke(*args):
        result = cli.invoke(app, [*args, "--json", "--data-dir", str(data_dir)])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    task = replace(make_task(max_cost_usd=3.0, delivery="merge"), extra={"size": "S"})
    _save_task(task, ledger)
    run, _ = make_run(task, _passing_adapter(cost=0.50))
    first = await run.run()
    assert first.pending_approval == "merge" and first.cost_usd == 0.50
    (start,) = ledger.events(run.run_id, types=("run_start",))

    changed = replace(task, budget=replace(task.budget, max_cost_usd=9.0))
    task.source_path.write_text(render_task(changed), encoding="utf-8")
    rework = invoke("rework", run.run_id, "--note", "Add another file")
    assert (rework["reworked"], rework["status"]) == ("merge", "resuming")
    assert load_task(run.rundir.task_md, config).budget.max_cost_usd == 9.0

    adapter = _passing_adapter("reworked.txt", cost=0.75)
    resumed = GovernedRun.resume(
        run.run_id,
        config=config,
        ledger=ledger,
        data_dir=data_dir,
        adapter_factory=lambda state, isolation: adapter,
        pi_version="0.87.1",
        auth_check=lambda model: None,
    )
    assert resumed.claim_resume()
    second = await resumed.run()
    assert second.status == "awaiting_approval", second.failure_reason
    assert second.pending_approval == "merge"
    assert invoke("approve", run.run_id)["status"] == "landed"
    assert ledger.get_run(run.run_id)["status"] == "landed"
    (resume,) = ledger.events(run.run_id, types=("run_resume",))
    assert (resume["payload"]["from"], resume["payload"]["rework_round"]) == ("rework", 1)
    assert ledger.events(run.run_id, types=("run_start",)) == [start]

    cost = invoke("show", run.run_id)["limits"]["cost_usd"]
    assert (cost["used"], cost["estimate"]) == (1.25, 3.0)
    row = {
        "runs": 1,
        "estimated_usd": 3.0,
        "cost_usd": 1.25,
        "cost_to_estimate": {"median": 1.25 / 3.0, "p90": 1.25 / 3.0},
        "over_estimate": 0,
    }
    assert invoke("stats", "--since", "all")["estimates"] == {
        "overall": row,
        "by_size": {"S": row},
        "by_source": {"manual": row},
        "not_recorded": 0,
    }
