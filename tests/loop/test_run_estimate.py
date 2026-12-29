"""Run estimates are fixed at first start and compared with landed-run costs."""

from dataclasses import replace

import pytest

from helmraiser.task.loader import render_task
from tests.loop.test_planned_runs import REVIEW
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter


def _save_task(task, ledger):
    text = render_task(task)
    task.source_path.write_text(text, encoding="utf-8")
    ledger.upsert_task(task, text)


def _passing_adapter(filename="done.txt"):
    return ScriptedPiAdapter(
        {
            "implement": PiScript(files=[(filename, "ok\n")]),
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
