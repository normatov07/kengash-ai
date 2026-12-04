"""Lean pipeline: lead time, model checks, auto mode, one-session builds, escalation (SP22)."""

from datetime import timedelta
from typing import Any

import pytest
from conftest import Engine, FakeClis, write_settings
from test_ops_steps import QUOTA_RESET
from typer.testing import CliRunner

from kengash_ai import journal
from kengash_ai.cli import app
from kengash_ai.model import Event
from kengash_ai.ops import stats, steps
from kengash_ai.store import StorePaths

# --- §3.1 lead time and the quota counter ---


def event(kind: str, ticket: str, at: str, **extra: Any) -> Event:
    data = {"type": kind, "project": "app", "ticket": ticket, "ts": f"2026-11-09T{at}:00Z", **extra}
    return Event.model_validate(data)


def lead_events() -> list[Event]:
    """Ticket a: claimed 10:00, works 20 min, waits 60 at a gate, 30 for quota, works 10,
    merged 12:10. 130 min in all: work 30, gates 60, quota 30, other 10."""
    return [
        event("ticket.claimed", "a", "10:00"),
        event("step.start", "a", "10:00", step="implement"),
        event("step.end", "a", "10:20", step="implement", role="implementer", duration_s=1200),
        event("ticket.needs_approval", "a", "10:20", reason="loop cap: 4 of 4"),
        event("ticket.approved", "a", "11:20"),
        event("step.start", "a", "11:20", step="implement"),
        event("step.quota_wait", "a", "11:20", step="implement"),
        event("step.quota_resume", "a", "11:50", step="implement"),
        event("step.end", "a", "12:00", step="implement", role="implementer", duration_s=600),
        event("ticket.merged", "a", "12:10", loop=2),
    ]


def test_a_quota_wait_journals_its_resume(
    engine: Engine,
    fake_clis: FakeClis,
    store_paths: StorePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(steps, "sleep", lambda seconds: None)
    monkeypatch.setattr(steps, "utc_now", lambda: QUOTA_RESET - timedelta(seconds=30))
    write_settings(store_paths, "fallback_on_error: false\n")
    fake_clis.queue("claude", fixture="claude/usage_limit.json")
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    steps.run_job("7b55e0c1", steps=1)
    kinds = [e.type for e in journal.read(store_paths)]
    assert kinds.index("step.quota_resume") > kinds.index("step.quota_wait")


def test_lead_time_splits_work_gates_quota_and_other(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(lead_events()))
    found = stats.compute(store_paths, "app", 7)
    assert (found.lead.tickets, found.lead.median_min) == (1, 130)
    assert (found.lead.work_min, found.lead.gate_min, found.lead.quota_min) == (30, 60, 30)
    assert found.lead.shares() == {"work": 23, "gates": 46, "quota": 23, "other": 8}


def test_a_wait_with_no_resume_is_not_quota(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    events = [
        event("ticket.claimed", "b", "10:00"),
        event("step.start", "b", "10:00", step="implement"),
        event("step.quota_wait", "b", "10:05", step="implement"),
    ]
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(events))
    found = stats.compute(store_paths, "app", 7)
    assert found.quota_minutes == 0
    assert found.lead.tickets == 0 and found.lead.shares()["work"] == 0


def test_stats_prints_the_lead_line(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(lead_events()))
    monkeypatch.setattr(stats.StorePaths, "default", staticmethod(lambda: store_paths))
    result = CliRunner().invoke(app, ["stats"])
    assert result.exit_code == 0, result.output
    expected = (
        "lead time: median 130 min per merged ticket; work 23%, gates 46%, quota 23%, other 8%"
    )
    assert expected in result.output


def test_lead_time_starts_at_the_claim_not_the_creation(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    events = [event("ticket.created", "a", "08:00"), *lead_events()]
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(events))
    assert stats.compute(store_paths, "app", 7).lead.median_min == 130
