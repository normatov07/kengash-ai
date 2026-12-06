"""Tickets keep the mode they were claimed in; workers hand solo and lead read and edit steps
to a session, and the relay leaves them there (SP23 spec §6.1, §6.4, §6.5, §6.10)."""

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import test_sp22_lean as lean
from conftest import Engine, FakeClis, git
from test_ops_steps import REVIEW_FAIL
from typer.testing import CliRunner

from kengash_ai import journal, settings
from kengash_ai.cli import app
from kengash_ai.model import Doc, SessionHold, Ticket, UserError
from kengash_ai.ops import agents, controls, merging, queue, relay, slots, steps, tickets, views
from kengash_ai.store import StorePaths, documents, runtime

SLUG = "payments-api"
TICKET = "7b55e0c1"
SESSION = "in_process/session"
PARKED = "in_queue/parked"
WAITING = f"waiting for a session: kengash take {TICKET}"
IMPLEMENTING = "in_process/under_implementation"
FIXED = {
    "summary": "Added jitter.",
    "handoff": "Jitter added.",
    "decisions": [],
    "replies": [{"finding": "F1", "status": "fixed", "note": "jitter added"}],
    "comment": "",
}
STILL = {
    "verdict": "fail",
    "summary": "Still no jitter.",
    "findings": [],
    "verdicts": [{"finding": "F1", "status": "not_addressed", "note": "jitter is constant"}],
}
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


def _escalation_round(engine: Engine, fake_clis: FakeClis) -> None:
    """The escalation round runs on a worker on the escalate model, its review fails again,
    and the next, ordinary implement round waits for the session."""
    fake_clis.queue(
        "claude", stdout=fake_clis.claude_output(FIXED), edits={"retry.py": "jitter = 1\n"}
    )
    fake_clis.queue("claude", stdout=fake_clis.claude_output(STILL))
    assert steps.run_job(TICKET) == steps.JobEnd(SESSION, WAITING)
    meta = engine.ticket().meta
    assert (meta.step, meta.loop, meta.mode) == ("implement", 3, "solo")
    assert not engine.state().worker_round
    implement = fake_clis.calls("claude")[-2]["argv"]
    assert implement[implement.index("--model") + 1] == "opus"  # the escalate model


def _requeue(paths: StorePaths) -> None:
    tickets.move_ticket(TICKET, "in_queue", "requeue", project=SLUG, by="user")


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
    result = controls.run_tickets([TICKET], by="relay", handover=False)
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
    assert skipped == {TICKET: WAITING} and spawned == []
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
    _escalation_round(engine, fake_clis)
    kinds = [e.type for e in journal.read(store_paths)]
    assert [k for k in kinds if k in ("ticket.escalated", "ticket.session")] == [
        "ticket.escalated",
        "ticket.session",
    ]


# --- fix round 1: resume, worker rounds, `run`, parking ---


def test_resume_puts_a_paused_session_step_at_session(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    _at_review(engine)
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    steps.run_job(TICKET, steps=1)  # the step budget pauses it before implement
    assert (engine.ticket().meta.status, engine.ticket().meta.step) == (
        "in_process/paused",
        "implement",
    )
    resumed = controls.resume(None, by="user")
    assert (resumed.started, resumed.skipped, spawned) == ([], {TICKET: WAITING}, [])
    meta = engine.ticket().meta
    assert (meta.status, meta.step, meta.mode) == (SESSION, "implement", "solo")
    said = [e for e in journal.read(store_paths) if e.type == "ticket.session"]
    assert [(e.model_extra or {}).get("reason") for e in said] == [WAITING]
    [found] = queue.compute(store_paths, SLUG).runnable
    assert (found.id, found.provider, found.resume) == (TICKET, "session", True)


def test_auto_retry_of_a_failed_solo_ticket_waits_at_session(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    settings.set_values(store_paths, SLUG, {"mode": "solo", "loop_start": "auto"})
    failed = _simple(
        make_ticket, status="in_process/failed", step="implement", mode="solo", touches=["a"]
    )
    _save(store_paths, failed)
    relay.note_claim(store_paths, SLUG)
    assert relay.advance(store_paths) == [] and spawned == []
    assert _meta(store_paths).status == SESSION
    assert runtime.load_ticket_state(store_paths, TICKET).auto_retries == 1
    relay.advance(store_paths)  # a ticket already at SESSION is left as it is
    kinds = [e.type for e in journal.read(store_paths)]
    assert kinds.count("ticket.session") == 1


def test_a_park_during_the_cap_review_keeps_the_escalation_round_for_a_worker(
    engine: Engine,
    fake_clis: FakeClis,
    store_paths: StorePaths,
    spawned: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mode(store_paths, "solo")
    _implementer(store_paths, escalate=["claude/opus"])
    _at_review(engine, loop_max=1)
    real, parked = steps._call, [False]

    def call(job: Any, ready: Any, pick: Any) -> Any:
        if not parked[0]:  # `kengash park` while the review runs
            runtime.set_park(store_paths, TICKET, on=True)
            parked[0] = True
        return real(job, ready, pick)

    monkeypatch.setattr(steps, "_call", call)
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    assert steps.run_job(TICKET).status == "in_queue/parked"
    assert (engine.ticket().meta.mode, engine.state().worker_round) == (None, True)
    _requeue(store_paths)
    started = controls.run_tickets([TICKET], by="relay", handover=False).started
    assert [s.step for s in started] == ["implement"] and spawned == [TICKET]
    _escalation_round(engine, fake_clis)


def test_a_crashed_escalation_round_retries_on_a_worker(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    _implementer(store_paths, escalate=["claude/opus"])
    _at_review(engine, loop_max=1)
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    steps.run_job(TICKET, steps=1)
    doc = engine.ticket()  # its worker started the round, then died
    doc.meta.status = IMPLEMENTING
    _save(store_paths, doc)
    steps.fail_ticket(store_paths, SLUG, TICKET, "worker died")
    assert engine.state().worker_round
    started = controls.run_tickets([TICKET], by="relay", handover=False).started
    assert [s.step for s in started] == ["implement"] and spawned == [TICKET]
    assert engine.ticket().meta.mode == "solo"
    _escalation_round(engine, fake_clis)


def test_a_merge_send_back_at_the_cap_gives_the_round_to_a_worker(
    engine: Engine, store_paths: StorePaths
) -> None:
    _mode(store_paths, "solo")
    _implementer(store_paths, escalate=["claude/opus"])
    doc = engine.ticket()
    doc.meta.mode = "solo"
    _save(store_paths, doc)
    lean.capped_conflict(engine, escalated=False)
    with pytest.raises(UserError, match="sent back to implement in a fresh session"):
        merging.merge_ticket(TICKET, project=None, by="user")
    assert engine.state().worker_round and engine.ticket().meta.mode == "solo"


def test_kengash_run_records_team_from_a_review_step(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    failed = _simple(make_ticket, status="in_process/failed", step="review_code", touches=["a"])
    _save(store_paths, failed)
    started = controls.run_tickets([TICKET], by="user").started
    assert [s.step for s in started] == ["review_code"] and _meta(store_paths).mode == "team"


def test_a_parked_ticket_takes_the_project_mode_at_its_next_claim(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    failed = _simple(
        make_ticket, status="in_process/failed", step="implement", mode="solo", touches=["a"]
    )
    _save(store_paths, failed)
    controls.park_ticket(TICKET, "later", project=None, by="user")
    assert (_meta(store_paths).status, _meta(store_paths).mode) == ("in_queue/parked", None)
    _mode(store_paths, "team")
    _requeue(store_paths)
    started = controls.run_tickets([TICKET], by="relay", handover=False).started
    assert [s.step for s in started] == ["implement"] and _meta(store_paths).mode == "team"


def test_a_merge_park_gives_up_the_mode(engine: Engine, store_paths: StorePaths) -> None:
    doc = engine.ticket()
    doc.meta.mode = "solo"
    _save(store_paths, doc)
    lean.capped_conflict(engine, escalated=True)
    with pytest.raises(UserError, match="parked after escalation"):
        merging.merge_ticket(TICKET, project=None, by="user")
    meta = engine.ticket().meta
    assert (meta.status, meta.mode) == ("in_queue/parked", None)


# --- final review I2: a ticket with no recorded mode keeps running as it started ---


def test_a_ticket_claimed_before_modes_stays_on_workers(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    _at_review(engine, mode=None)  # in flight at the upgrade: claimed before modes existed
    _mode(store_paths, "solo")  # what `doctor` suggests, done while it runs
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    fake_clis.queue(
        "codex", stdout=fake_clis.codex_output(FIXED), edits={"retry.py": "jitter = 1\n"}
    )
    end = steps.run_job(TICKET, steps=2)  # the failing review, then the implement round
    assert end == steps.JobEnd("in_process/paused", "step budget spent")
    meta = engine.ticket().meta
    assert (meta.step, meta.loop, meta.mode) == ("review_code", 2, "team")
    assert len(fake_clis.calls("codex")) == 1  # a worker ran implement; no SESSION halt
    assert "ticket.session" not in [e.type for e in journal.read(store_paths)]


@pytest.mark.parametrize("mode", ["solo", "team"])
def test_approve_out_of_park_records_the_project_mode(
    engine: Engine, store_paths: StorePaths, spawned: list[str], mode: str
) -> None:
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.loop, doc.meta.loop_max = PARKED, "implement", 6, 6
    doc.meta.mode = None  # parking gave its mode up
    _save(store_paths, doc)
    state = engine.state()
    state.approval = "loop_cap"
    runtime.save_ticket_state(store_paths, TICKET, state)
    _mode(store_paths, mode)
    controls.approve_ticket(TICKET, loops=2, tokens=None, project=None, by="user")
    meta = engine.ticket().meta
    assert (meta.mode, meta.loop_max, spawned) == (mode, 8, [TICKET])  # its re-claim


# --- final review I5: `run` says when it hands a solo or lead ticket to workers ---


def test_kengash_run_says_it_makes_a_solo_ticket_team(
    inside_registered_repo: Path, store_paths: StorePaths, make_ticket: Make, spawned: list[str]
) -> None:
    _mode(store_paths, "solo")
    _save(store_paths, _simple(make_ticket, touches=["a"]))
    _save(store_paths, _simple(make_ticket, "a91b3d07", touches=["b"], mode="team"))
    result = runner.invoke(app, ["run", TICKET, "a91b3d07"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert f"{TICKET} mode: team (was solo; workers run all its steps now)" in lines
    assert not any(line.startswith("a91b3d07 mode:") for line in lines)  # team already
    assert spawned == [TICKET, "a91b3d07"]


def test_the_loop_skill_retries_solo_and_lead_tickets_with_take() -> None:
    events = (Path(__file__).parents[1] / "skills/loop/references/events.md").read_text(
        encoding="utf-8"
    )
    rows = {line.split("|")[1].strip(): line for line in events.splitlines() if line[:3] == "| `"}
    for status in ("`stalled`", "`failed`"):
        row = rows[status]
        assert "kengash take <id>" in row and "--claim <key>" in row, status
        assert "kengash run <id>" in row and "team" in row, status


# --- final review I6: escalations and parks are `event` entries of the thread ---


def _events(paths: StorePaths) -> list[dict[str, Any]]:
    """The thread's event entries, as `kengash thread <id> --json` prints them."""
    shown = runner.invoke(app, ["thread", TICKET, "--json"])
    assert shown.exit_code == 0, shown.output
    return [e for e in json.loads(shown.stdout)["entries"] if e["kind"] == "event"]


def test_the_thread_records_an_escalation(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    _mode(store_paths, "solo")
    _implementer(store_paths, escalate=["claude/opus"])
    _at_review(engine, loop_max=1)
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))  # fails at the cap
    _escalation_round(engine, fake_clis)
    [escalated] = _events(store_paths)
    assert (escalated["status"], escalated["by"], escalated["step"]) == (
        "escalated",
        "kengash",
        "implement",
    )
    said = "review_code failed again; implement runs in a fresh session, loop 2 of "
    assert escalated["text"].startswith(said)
    lines = runner.invoke(app, ["thread", TICKET]).stdout.splitlines()
    assert any("kengash event escalated: review_code failed" in line for line in lines)


def test_the_thread_records_a_park(engine: Engine, store_paths: StorePaths) -> None:
    runtime.set_park(store_paths, TICKET, on=True)  # `kengash park` while a worker runs it
    assert steps.run_job(TICKET).status == PARKED
    [parked] = _events(store_paths)
    assert (parked["status"], parked["by"], parked["text"]) == (
        "parked",
        "kengash",
        "parked on request",
    )
    _requeue(store_paths)
    tickets.move_ticket(TICKET, PARKED, "later", project=SLUG, by="user")
    assert [(e["status"], e["by"], e["text"]) for e in _events(store_paths)][1:] == [
        ("parked", "user", "later")
    ]
