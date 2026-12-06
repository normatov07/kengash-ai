"""`wait`, `ps` and `status` show tickets that wait for a session (SP23 spec §6.3, §6.9)."""

import os
import time
from typing import Any

import pytest
from conftest import Engine, Events, write_settings
from test_ops_steps import checks_settings
from test_sp23_session import FIXED, ME, SIMPLE, SLUG, TICKET, _submit
from typer.testing import CliRunner

from kengash_ai import settings
from kengash_ai.cli import _wait_line, app
from kengash_ai.model import Event, SessionHold, utc_now
from kengash_ai.ops import (
    checks,
    conductors,
    lifecycle,
    notify,
    progress,
    records,
    session,
    waiting,
)
from kengash_ai.store import StorePaths, documents, runtime

runner = CliRunner()
SESSION = lifecycle.SESSION


@pytest.fixture
def solo(engine: Engine, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch) -> Engine:
    settings.set_values(store_paths, SLUG, {"mode": "solo", "workflows.simple": SIMPLE})
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.touches = "in_queue/ready", None, ["retry.py"]
    documents.save_ticket(store_paths.project(SLUG), doc)
    monkeypatch.setattr(conductors, "conductor", lambda: ME)
    monkeypatch.chdir(engine.repo)
    return engine


def _at_session(engine: Engine, *, held: bool, pid: int | None = None) -> None:
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.mode = SESSION, "implement", "solo"
    documents.save_ticket(engine.paths.project(SLUG), doc)
    runtime.drop_hold(engine.paths, TICKET)
    if held:
        hold = SessionHold(
            ticket=TICKET, project=SLUG, key="0123456789ab", pid=pid or os.getpid(),
            agent="claude", step="implement",
        )  # fmt: skip
        runtime.save_hold(engine.paths, hold)


def _journal(engine: Engine, kind: str, **fields: Any) -> None:
    event = Event.model_validate(
        {"type": kind, "project": SLUG, "ticket": TICKET, "loop": 1, "loop_max": 3, **fields}
    )
    records.record(engine.paths, "test", event)


def test_wait_reports_a_session_handback(solo: Engine) -> None:
    _at_session(solo, held=True)
    waiting.wait(None, timeout=0.1)  # sets the cursor
    _journal(solo, "ticket.session", status=SESSION, reason="checks failed: exit 1")
    _journal(solo, "ticket.session", status=SESSION, reason="sent back by review_code")
    _journal(solo, "ticket.session", status=SESSION, reason="next step review_code")
    result = waiting.wait(None, timeout=1)
    assert [_wait_line(event) for event in result.events] == [
        f"{TICKET} session loop 1/3: checks failed: exit 1; take it: kengash take {TICKET}",
        f"{TICKET} session loop 1/3: sent back by review_code; take it: kengash take {TICKET}",
        f"{TICKET} session loop 1/3: next step review_code; take it: kengash take {TICKET}",
    ]


def test_wait_reports_a_dispute_once(solo: Engine) -> None:
    waiting.wait(None, timeout=0.1)
    reason = "F1 upheld after two disputes"
    _journal(solo, "ticket.disputed", finding="F1", reason=reason)
    _journal(
        solo, "ticket.needs_approval", status="in_process/needs_approval", reason=reason,
        approval="dispute",
    )  # fmt: skip
    result = waiting.wait(None, timeout=1)
    assert [_wait_line(event) for event in result.events] == [
        f"{TICKET} needs_approval loop 1/3: {reason}"
    ]


def test_wait_lists_unheld_session_tickets_on_first_call(solo: Engine) -> None:
    _at_session(solo, held=False)
    first = waiting.wait(None, timeout=1)
    assert [_wait_line(e) for e in first.events] == [
        f"{TICKET} session loop 1/3: {solo.ticket().meta.title}; take it: kengash take {TICKET}"
    ]


def test_a_session_ticket_does_not_block_wait(solo: Engine) -> None:
    _at_session(solo, held=False)
    waiting.wait(None, timeout=1)  # the first call lists it
    started = time.monotonic()
    again = waiting.wait(None, timeout=30, poll_s=0.1)
    assert again.idle and time.monotonic() - started < 5


def test_a_session_ticket_a_live_session_holds_is_neither_listed_nor_blocking(
    solo: Engine,
) -> None:
    _at_session(solo, held=True)
    started = time.monotonic()
    first = waiting.wait(None, timeout=30, poll_s=0.1)
    assert first.idle and not first.events and time.monotonic() - started < 5


def test_ps_lists_session_holds(solo: Engine) -> None:
    _at_session(solo, held=True)
    stamp = utc_now().astimezone().strftime("%H:%M")
    lines = runner.invoke(app, ["ps"]).stdout.splitlines()
    assert f"{TICKET} {SLUG} implement session claude pid {os.getpid()} since {stamp}" in lines
    _at_session(solo, held=True, pid=2**22 + 9)  # a dead session is no session
    assert "session claude" not in runner.invoke(app, ["ps"]).stdout


def test_status_lists_session_tickets(solo: Engine) -> None:
    _at_session(solo, held=False)
    title = solo.ticket().meta.title
    out = runner.invoke(app, ["status"]).stdout.splitlines()
    assert f"- {TICKET} session: {title} ({SLUG})" in out


def test_dispute_gates_hint_how_to_rule() -> None:
    def hint(kind: str, **fields: object) -> str:
        event = Event.model_validate({"type": kind, "project": SLUG, "ticket": TICKET, **fields})
        line = notify.argv(event, platform="linux", which=lambda name: name)
        assert line is not None
        return line[-1]

    for kind in ("ticket.needs_approval", "ticket.parked"):
        body = hint(kind, reason="F2 upheld", approval="dispute")
        assert f"kengash thread {TICKET}" in body
        assert f'kengash approve {TICKET} --note "<ruling>"' in body and "--drop F<n>" in body
        assert "--loops" not in body
    assert hint("ticket.needs_approval", reason="x").endswith(f"kengash approve {TICKET}")
    assert hint("ticket.parked", reason="x").endswith(f"kengash approve {TICKET} --loops 2")
    assert (
        notify.argv(
            Event.model_validate({"type": "ticket.session", "project": SLUG, "ticket": TICKET}),
            platform="linux",
            which=lambda name: name,
        )
        is None
    )  # a handback is the conductor's, not the user's: no notice


def test_the_done_job_names_its_checks_while_they_run(
    solo: Engine,
    store_paths: StorePaths,
    monkeypatch: pytest.MonkeyPatch,
    journal_events: Events,
) -> None:
    write_settings(store_paths, checks_settings(FIXED, turns=1) + "mode: solo\n")
    flow = {
        "steps": ["implement", "run_tests", "review_code"],
        "on_fail": {"run_tests": "implement", "review_code": "implement"},
    }
    settings.set_values(store_paths, SLUG, {"workflows.simple": flow})
    taken = session.take(TICKET, project=None)
    (solo.worktree / "a.txt").write_text("a\n", encoding="utf-8")
    _submit(solo, taken)
    seen: list[Any] = []
    real = checks.request

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append((solo.state().running, progress.snapshot(None)))
        return real(*args, **kwargs)

    monkeypatch.setattr(checks, "request", spy)
    session.complete(TICKET, project=None)
    running, shown = seen[0]
    assert running is not None and running.provider == "shell"
    assert [item.id for item in shown] == [TICKET]
    assert solo.state().running is None  # cleared when the checks end
