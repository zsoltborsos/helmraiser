"""Inspect subscription usage and control cap enforcement and provider holds."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from helmraiser.cli.commands import EXIT_VALIDATION, _fail
from helmraiser.config import load_config
from helmraiser.ledger.db import Ledger, default_data_dir, default_db_path
from helmraiser.loop.spend import WINDOWS, caps_payload, subscription_warnings, subscriptions
from helmraiser.loop.status import write_status

console = Console()
caps_app = typer.Typer(help="Inspect and control subscription usage")


def _ledger(data_dir: Path | None) -> Ledger:
    base = data_dir.expanduser() if data_dir is not None else default_data_dir()
    return Ledger(default_db_path(base))


def _percent(fraction: Any) -> str:
    return f"{float(fraction):.0%}"


def _usage_text(values: dict[str, Any]) -> str:
    """Effective usage with the estimate kept, e.g. ``7% (est 13%)``."""
    effective = _percent(values["fraction"])
    if values.get("source") == "live":
        estimate = values.get("estimate_fraction")
        return f"{effective} (est {_percent(estimate)})" if estimate is not None else effective
    return f"{effective} (est)"


def _resets_text(resets_at: Any) -> str:
    if resets_at is None:
        return "unknown"
    return datetime.fromtimestamp(float(resets_at), tz=UTC).strftime("%a %H:%M UTC")


def _show(payload: dict[str, Any], config: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload))
        return
    state = "on" if payload["enforced"] else "off"
    typer.echo(f"caps enforcement: {state} ({payload['source']})")
    table = Table(title="Subscription usage", box=None, padding=(0, 1), collapse_padding=True)
    table.add_column("provider")
    table.add_column("window")
    table.add_column("usage")
    table.add_column("elapsed")
    table.add_column("headroom")
    table.add_column("spend")
    table.add_column("resets")
    table.add_column("warn")
    table.add_column("stop")
    subs = config.get("subscriptions") or {}
    for name, windows in payload["usage"].items():
        sub = subs.get(name) or {}
        stop_at = sub.get("stop_at")
        for window in ("5h", "week", "month"):
            values = windows.get(window)
            if values is None:
                continue
            routing = (
                (payload.get("routing") or {}).get("headroom", {}).get(name, {}).get(window, {})
            )
            elapsed = routing.get("elapsed")
            headroom = routing.get("headroom")
            table.add_row(
                name,
                window,
                _usage_text(values),
                _percent(elapsed) if elapsed is not None else "-",
                f"{float(headroom) * 100:+.0f} pts" if headroom is not None else "unknown",
                f"${values['spend_usd']:.4f}",
                _resets_text(values["resets_at"]),
                _percent(values["warn_at"]) if values.get("warn_at") is not None else "-",
                _percent(stop_at) if stop_at is not None else "-",
            )
    console.print(table)
    spend = payload["spend"]
    spendable = [name for name in spend if name not in payload["usage"]]
    for name in sorted(spendable):
        typer.echo(
            f"{name} spend: "
            + " ".join(f"${spend[name][window]:.4f}/{window}" for window in WINDOWS)
        )
    for line in subscription_warnings(config, payload["usage"]):
        typer.echo(line)


@caps_app.callback(invoke_without_command=True)
def caps_default(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    refresh: bool = typer.Option(False, "--refresh", help="Force a live usage refresh"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Show subscription usage and dollar spend."""
    if ctx.invoked_subcommand is None:
        config = load_config()
        ledger = _ledger(data_dir)
        _show(caps_payload(ledger, config, time.time(), refresh=refresh), config, as_json)


def _set_switch(value: str | None, as_json: bool, data_dir: Path | None) -> None:
    config = load_config()
    ledger = _ledger(data_dir)
    ledger.set_caps_switch(value)
    write_status(ledger, Path(ledger.db_path).parent)
    _show(caps_payload(ledger, config, time.time()), config, as_json)


@caps_app.command("on")
def caps_on(
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Enable cap enforcement until reset."""
    _set_switch("on", as_json, data_dir)


@caps_app.command("off")
def caps_off(
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Disable cap enforcement until reset."""
    _set_switch("off", as_json, data_dir)


@caps_app.command("reset")
def caps_reset(
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Clear the switch and use configured enforcement."""
    _set_switch(None, as_json, data_dir)


def _require_subscription(provider: str, config: dict[str, Any], *, as_json: bool) -> None:
    names = sorted(subscriptions(config))
    if provider not in names:
        configured = (
            f"configured subscriptions: {', '.join(names)}"
            if names
            else "no subscriptions configured"
        )
        _fail(
            f"unknown subscription: {provider}; {configured}", as_json=as_json, code=EXIT_VALIDATION
        )


def _resolve_hold_until(
    ledger: Ledger, config: dict[str, Any], provider: str, when: str, now: float
) -> float:
    if when == "reset":
        windows = caps_payload(ledger, config, now)["usage"].get(provider) or {}
        resets_at = (windows.get("week") or {}).get("resets_at")
        if resets_at is None:
            raise ValueError(f"weekly reset for {provider} is unknown; give an explicit --until")
        until = float(resets_at)
    else:
        try:
            if duration := re.fullmatch(r"([0-9]+)([mhd])", when):
                amount, unit = duration.groups()
                until = now + int(amount) * {"m": 60, "h": 3600, "d": 86400}[unit]
            else:
                timestamp = datetime.fromisoformat(when)
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=UTC)
                until = timestamp.timestamp()
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError(
                "invalid --until; use a duration (e.g. 90m, 12h, 3d), an ISO-8601 time, or reset"
            ) from exc
    if not now < until <= now + 31 * 86400:
        raise ValueError("--until must be in the future and no more than 31 days ahead")
    return until


@caps_app.command("hold")
def caps_hold(
    provider: str = typer.Argument(..., help="Configured subscription name"),
    until: str = typer.Option("reset", "--until", help="Duration, ISO-8601 time, or weekly reset"),
    reason: str | None = typer.Option(None, "--reason", help="Why the subscription is held"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Hold a subscription until a chosen time."""
    config = load_config()
    _require_subscription(provider, config, as_json=as_json)
    ledger = _ledger(data_dir)
    try:
        deadline = _resolve_hold_until(ledger, config, provider, until, time.time())
    except (ValueError, OverflowError) as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    ledger.hold_provider(provider, deadline, reason, manual=True)
    write_status(ledger, Path(ledger.db_path).parent)
    if as_json:
        typer.echo(
            json.dumps({"provider": provider, "until": deadline, "reason": reason, "manual": True})
        )
    else:
        typer.echo(f"{provider} held until {datetime.fromtimestamp(deadline):%Y-%m-%d %H:%M}")


@caps_app.command("release")
def caps_release(
    provider: str = typer.Argument(..., help="Configured subscription name"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Release a subscription's manual or automatic hold."""
    _require_subscription(provider, load_config(), as_json=as_json)
    ledger = _ledger(data_dir)
    released = ledger.clear_provider_hold(provider)
    if released:
        write_status(ledger, Path(ledger.db_path).parent)
    if as_json:
        typer.echo(json.dumps({"provider": provider, "released": released}))
    elif released:
        typer.echo(f"{provider} hold released")
    else:
        typer.echo(f"{provider} had no hold")
