"""Tickets keep the mode they were claimed in; workers hand solo and lead read and edit steps
to a session, and the relay leaves them there (SP23 spec §6.1, §6.4, §6.5, §6.10)."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import Engine, FakeClis, git
from test_ops_steps import REVIEW_FAIL
from typer.testing import CliRunner

from kengash_ai import journal, settings
from kengash_ai.cli import app
from kengash_ai.model import Doc, SessionHold, Ticket
from kengash_ai.ops import agents, controls, queue, relay, slots, steps, views
from kengash_ai.store import StorePaths, documents, runtime

SLUG = "payments-api"
TICKET = "7b55e0c1"
SESSION = "in_process/session"
WAITING = f"waiting for a session: kengash take {TICKET}"
IMPLEMENTING = "in_process/under_implementation"
runner = CliRunner()
Make = Callable[..., Doc[Ticket]]


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[str] = []

    def spawn(paths: StorePaths, slug: str, ticket_id: str, steps: int | None) -> int:
        started.append(ticket_id)
        return os.getpid()  # a live pid, as a real worker's would be

    monkeypatch.setattr(controls, "spawn_worker", spawn)
    return started


def _mode(paths: StorePaths, mode: str) -> None:
    settings.set_values(paths, SLUG, {"mode": mode})


def _implementer(paths: StorePaths, **extra: Any) -> None:
    agent = {"on": True, "cli": "codex", "skill": "implement", "fallback": ["claude/sonnet"]}
    settings.set_values(paths, SLUG, {"agents.implementer": agent | extra})


def _save(paths: StorePaths, doc: Doc[Ticket]) -> None:
    documents.save_ticket(paths.project(SLUG), doc)


def _meta(paths: StorePaths, ticket_id: str = TICKET) -> Ticket:
    path = documents.find_ticket(paths.project(SLUG), ticket_id)
    assert path is not None
    return documents.load_ticket(path).meta


def _simple(make_ticket: Make, ticket_id: str = TICKET, **fields: Any) -> Doc[Ticket]:
    return make_ticket(ticket_id, importance="simple", workflow="simple", loop_max=3, **fields)


def _at_review(engine: Engine, **fields: Any) -> None:
    """The engine's solo ticket at review_code, with the retry.py its review names."""
    (engine.worktree / "retry.py").write_text("retries = 3\n", encoding="utf-8")
    git(engine.worktree, "add", "retry.py")
    git(engine.worktree, "commit", "-q", "-m", "retry")
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.mode = "in_process/under_review", "review_code", "solo"
    for name, value in fields.items():
        setattr(doc.meta, name, value)
    documents.save_ticket(engine.paths.project(SLUG), doc)


def _dead_pid() -> int:
    done = subprocess.Popen(["true"])
    done.wait()
    return done.pid


def test_first_claim_records_the_project_mode(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "lead")
    failed = _simple(make_ticket, status="in_process/failed", step="review_code", touches=["a"])
    _save(store_paths, failed)
    result = controls.run_tickets([TICKET], by="user")
    assert [(s.id, s.step) for s in result.started] == [(TICKET, "review_code")]
    assert _meta(store_paths).mode == "lead" and spawned == [TICKET]  # a review: a worker
    _mode(store_paths, "team")
    _save(store_paths, _simple(make_ticket, "a91b3d07", touches=["b"]))
    controls.run_tickets(["a91b3d07"], by="user")
    assert (_meta(store_paths).mode, _meta(store_paths, "a91b3d07").mode) == ("lead", "team")


def test_mode_change_leaves_a_claimed_ticket_alone(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    waiting = _simple(make_ticket, status=SESSION, step="implement", mode="solo", touches=["a"])
    _save(store_paths, waiting)
    _mode(store_paths, "team")
    [found] = queue.compute(store_paths, SLUG).runnable
    assert (found.id, found.step, found.provider, found.mode, found.resume) == (
        TICKET,
        "implement",
        "session",
        "solo",
        True,
    )
    skipped = controls.run_tickets([TICKET], by="relay", handover=False).skipped
    assert skipped == {TICKET: f"needs a session: kengash take {TICKET}"} and spawned == []
    assert (_meta(store_paths).status, _meta(store_paths).mode) == (SESSION, "solo")


def test_worker_halts_before_a_solo_edit_step(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    _mode(store_paths, "solo")
    _at_review(engine)
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    end = steps.run_job(TICKET)
    assert end == steps.JobEnd(SESSION, WAITING)
    meta = engine.ticket().meta
    assert (meta.status, meta.step, meta.loop) == (SESSION, "implement", 2)
    said = [e for e in journal.read(store_paths) if e.type == "ticket.session"]
    assert [(e.model_extra or {}).get("reason") for e in said] == [WAITING]
    assert fake_clis.calls("codex") == [] and slots.occupied(store_paths) == []
    columns = {c.key: c for c in views.board(store_paths, project=SLUG).columns}
    [card] = columns["implement"].cards
    assert card.chip == "waiting for a session"


def test_next_line_shows_mode_and_session(
    inside_registered_repo: Path, store_paths: StorePaths, make_ticket: Make
) -> None:
    _mode(store_paths, "solo")
    _save(store_paths, _simple(make_ticket, touches=["a"]))
    waiting = _simple(
        make_ticket,
        "a91b3d07",
        status=SESSION,
        step="implement",
        mode="solo",
        touches=["b"],
        title="Fix retries",
    )
    _save(store_paths, waiting)
    orphan = _simple(
        make_ticket,
        "3c9d0e11",
        status="in_process/under_implementation",
        step="implement",
        mode="solo",
        touches=["c"],
        title="Add jitter",
    )
    _save(store_paths, orphan)
    hold = SessionHold(
        ticket="3c9d0e11", project=SLUG, key="0123456789ab", pid=_dead_pid(), agent="claude",
        step="implement",
    )  # fmt: skip
    runtime.save_hold(store_paths, hold)
    result = runner.invoke(app, ["next"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        f"scope: {SLUG}",
        "3c9d0e11 payments-api simple implement→session solo Add jitter (resume)",
        "a91b3d07 payments-api simple implement→session solo Fix retries (resume)",
        f"{TICKET} payments-api simple implement→session solo Rotate keys",
    ]


def test_next_lead_line_names_helper_model(
    inside_registered_repo: Path,
    store_paths: StorePaths,
    make_ticket: Make,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KENGASH_AGENT", "claude")
    _implementer(store_paths, by_importance={"standard": "claude/sonnet"})
    _mode(store_paths, "lead")
    _save(store_paths, make_ticket(importance="standard", workflow="standard", loop_max=4))
    result = runner.invoke(app, ["next"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[1:] == [
        f"{TICKET} payments-api standard implement→claude/sonnet lead Rotate keys"
    ]
    [found] = queue.compute(store_paths, SLUG).runnable
    assert (found.provider, found.model, found.mode, found.resume) == (
        "claude",
        "sonnet",
        "lead",
        False,
    )


def test_lead_on_a_provider_without_an_entry_uses_its_default(
    inside_registered_repo: Path,
    store_paths: StorePaths,
    make_ticket: Make,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KENGASH_AGENT", "agy")
    _implementer(store_paths, escalate=["claude/opus"])
    _mode(store_paths, "lead")
    _save(store_paths, make_ticket(importance="standard", workflow="standard", loop_max=4))
    result = runner.invoke(app, ["next"])
    assert result.stdout.splitlines()[1:] == [
        f"{TICKET} payments-api standard implement→antigravity/default lead Rotate keys"
    ]
    resolved = settings.load(store_paths, SLUG)
    on = agents.pick_on
    assert on(resolved, "implementer", "antigravity", importance="standard", loop=1) == (
        agents.Pick("implementer", "antigravity", None, False)
    )
    assert on(resolved, "implementer", "claude", importance="standard", loop=1).model == "sonnet"
    assert on(resolved, "implementer", "claude", importance="standard", loop=2).model == "opus"


def test_lead_without_a_known_conductor_shows_the_workers_pick(
    inside_registered_repo: Path,
    store_paths: StorePaths,
    make_ticket: Make,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KENGASH_AGENT", "bash")  # a plain terminal: no provider (ruling R4)
    _mode(store_paths, "lead")
    _save(store_paths, make_ticket(importance="standard", workflow="standard", loop_max=4))
    result = runner.invoke(app, ["next"])
    assert result.stdout.splitlines()[1:] == [
        f"{TICKET} payments-api standard implement→codex/default lead Rotate keys"
    ]


def test_relay_skips_session_steps(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    _save(store_paths, _simple(make_ticket, touches=["a"]))
    _save(store_paths, _simple(make_ticket, "a91b3d07", touches=["b"], mode="team"))
    relay.note_claim(store_paths, SLUG)
    assert relay.advance(store_paths) == ["a91b3d07"]
    assert spawned == ["a91b3d07"]
    assert (_meta(store_paths).status, _meta(store_paths).mode) == ("in_queue/ready", None)


def test_kengash_run_hands_a_solo_ticket_to_team(
    inside_registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    _save(store_paths, _simple(make_ticket, touches=["a"]))
    result = runner.invoke(app, ["run", TICKET])
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith(f"started {TICKET} implement→codex")
    meta = _meta(store_paths)
    assert (meta.mode, meta.status, spawned) == ("team", IMPLEMENTING, [TICKET])


def test_kengash_run_hands_over_a_ticket_waiting_for_a_session(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    waiting = _simple(make_ticket, status=SESSION, step="implement", mode="solo", touches=["a"])
    _save(store_paths, waiting)
    live = SessionHold(
        ticket=TICKET, project=SLUG, key="0123456789ab", pid=os.getpid(), agent="claude",
        step="implement",
    )  # fmt: skip
    runtime.save_hold(store_paths, live)
    held = controls.run_tickets([TICKET], by="user").skipped
    assert held == {TICKET: f"held by claude pid {os.getpid()}"} and spawned == []
    runtime.save_hold(store_paths, live.model_copy(update={"pid": _dead_pid()}))
    assert [s.step for s in controls.run_tickets([TICKET], by="user").started] == ["implement"]
    meta = _meta(store_paths)
    assert (meta.mode, meta.status, spawned) == ("team", IMPLEMENTING, [TICKET])
    assert runtime.load_hold(store_paths, TICKET) is None


def test_solo_escalation_round_runs_on_a_worker(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    _mode(store_paths, "solo")
    _implementer(store_paths, escalate=["claude/opus"])
    _at_review(engine, loop_max=1)
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))  # fails at the cap
    fixed = {
        "summary": "Added jitter.",
        "handoff": "Jitter added.",
        "decisions": [],
        "replies": [{"finding": "F1", "status": "fixed", "note": "jitter added"}],
        "comment": "",
    }
    fake_clis.queue(
        "claude", stdout=fake_clis.claude_output(fixed), edits={"retry.py": "jitter = 1\n"}
    )
    again = {
        "verdict": "fail",
        "summary": "Still no jitter.",
        "findings": [],
        "verdicts": [{"finding": "F1", "status": "not_addressed", "note": "jitter is constant"}],
    }
    fake_clis.queue("claude", stdout=fake_clis.claude_output(again))
    end = steps.run_job(TICKET)
    assert end == steps.JobEnd(SESSION, WAITING)
    meta = engine.ticket().meta
    assert (meta.step, meta.loop, meta.mode) == ("implement", 3, "solo")
    assert not engine.state().worker_round
    implement = fake_clis.calls("claude")[1]["argv"]
    assert implement[implement.index("--model") + 1] == "opus"  # the escalate model
    kinds = [e.type for e in journal.read(store_paths)]
    assert [k for k in kinds if k in ("ticket.escalated", "ticket.session")] == [
        "ticket.escalated",
        "ticket.session",
    ]
