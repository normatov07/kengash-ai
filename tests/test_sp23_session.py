"""In-session steps (SP23 spec §6.3): a solo or lead session takes a ticket's read or edit
step, hands its reply to `kengash done`, and a detached `done` job runs the checks, the commit
and the next step; reviews stay workers."""

import json
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import Engine, Events, FakeClis, git, write_settings
from fastapi.testclient import TestClient
from test_ops_steps import REVIEW_FAIL, checks_settings
from typer.testing import CliRunner

from kengash_ai import journal, settings
from kengash_ai.cli import app
from kengash_ai.model import (
    Event,
    SessionHold,
    SlotEntry,
    SlotTable,
    ThreadEntry,
    UserError,
    utc_now,
)
from kengash_ai.ops import (
    conductors,
    controls,
    jobs,
    prompts,
    queue,
    session,
    slots,
    stats,
    steps,
    thread,
    tickets,
    waiting,
)
from kengash_ai.store import StorePaths, documents, runtime
from kengash_ai.ui import app as ui_app
from kengash_ai.worker import __main__ as worker

SLUG = "payments-api"
TICKET = "7b55e0c1"
SESSION = "in_process/session"
IMPLEMENTING = "in_process/under_implementation"
REVIEWING = "in_process/under_review"
SUBMITTED = "submitted; run: kengash wait"
WAITING = f"waiting for a session: kengash take {TICKET}"
HELD = "take it with --claim KEY or --take-over"
ME = conductors.Conductor(pid=os.getpid(), agent="claude", command="python", detected=True)
WORK = {
    "summary": "Added retry with backoff.",
    "handoff": "Retries 3 times.",
    "decisions": [],
    "replies": [],
    "comment": "",
}
FIXED = "test -f fixed.txt || { echo 'error: fixed.txt missing'; exit 1; }"
SIMPLE = {"steps": ["implement", "review_code"], "on_fail": {"review_code": "implement"}}
TOKEN = "t" * 43
PORT = 47123
BASE = f"http://127.0.0.1:{PORT}"
runner = CliRunner()


@pytest.fixture
def solo(engine: Engine, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """The engine's ticket ready in a solo project whose `simple` workflow is implement and
    review_code, with this test process as the conductor, a claude session."""
    settings.set_values(store_paths, SLUG, {"mode": "solo", "workflows.simple": SIMPLE})
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.touches = "in_queue/ready", None, ["retry.py"]
    documents.save_ticket(store_paths.project(SLUG), doc)
    monkeypatch.setattr(conductors, "conductor", lambda: ME)
    return engine


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every detached job started: its worker arguments; the pid is this live process."""
    started: list[list[str]] = []

    def spawn(paths: StorePaths, args: list[str], log_name: str) -> int:
        started.append(list(args))
        return os.getpid()

    monkeypatch.setattr(jobs, "spawn", spawn)
    return started


@pytest.fixture
def stranger() -> Iterator[int]:
    """A live process that is not this one: another session's conductor."""
    process = subprocess.Popen(["sleep", "60"])
    yield process.pid
    process.kill()
    process.wait()


def _dead_pid() -> int:
    done = subprocess.Popen(["true"])
    done.wait()
    return done.pid


def _hold(paths: StorePaths, pid: int, agent: str = "codex") -> None:
    hold = SessionHold(
        ticket=TICKET, project=SLUG, key="0123456789ab", pid=pid, agent=agent, step="implement"
    )
    runtime.save_hold(paths, hold)


def _at(engine: Engine, status: str, step: str = "implement") -> None:
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.mode = status, step, "solo"
    documents.save_ticket(engine.paths.project(SLUG), doc)


def _submit(engine: Engine, taken: session.Taken, reply: dict[str, Any] = WORK) -> session.Done:
    return session.done(TICKET, claim=taken.key, reply=json.dumps(reply), project=None)


def _no_worker(paths: StorePaths) -> None:
    """The worker a test started by hand has ended: its record goes, as `jobs.forget` does."""
    runtime.drop_worker(paths, TICKET)


def _types(events: Events, kind: str) -> list[dict[str, Any]]:
    return [e for e in events() if e["type"] == kind]


def test_take_claims_and_prints_the_brief(
    solo: Engine, store_paths: StorePaths, journal_events: Events
) -> None:
    result = runner.invoke(app, ["take", TICKET])
    assert result.exit_code == 0, result.output
    hold = runtime.load_hold(store_paths, TICKET)
    assert hold is not None and re.fullmatch(r"[0-9a-f]{12}", hold.key)
    assert (hold.pid, hold.agent, hold.step) == (os.getpid(), "claude", "implement")
    brief = result.stdout
    assert f"Work in: {solo.worktree}" in brief
    assert f"Finish with: kengash done {TICKET} --claim {hold.key}" in brief
    assert "<" not in brief.split("Finish with:")[1].splitlines()[0]
    assert f"Write your reply JSON to {solo.worktree / '.kengash' / 'reply.json'}" in brief
    assert "reply.json outside" not in brief
    assert f"Take it again with: kengash take {TICKET} --claim {hold.key}" in brief
    assert "Load your role: kengash skills show --role implement" in brief
    assert "Files: retry.py" in brief and "## Acceptance\n- [ ] retries 3 times" in brief
    assert '"handoff":' in brief and prompts.RETRY_NOTE not in brief
    meta = solo.ticket().meta
    assert (meta.status, meta.step, meta.mode) == (IMPLEMENTING, "implement", "solo")
    [slot] = runtime.load_slots(store_paths).held
    assert (slot.provider, slot.ticket, slot.pid) == ("claude", TICKET, os.getpid())
    [claimed] = _types(journal_events, "ticket.claimed")
    [started] = _types(journal_events, "step.start")
    assert (claimed["by"], started["by"], started["provider"]) == ("session", "session", "claude")
    assert started["model"] == "sonnet"  # the implementer's fallback on claude
    with pytest.raises(UserError, match=rf"^held by claude pid {os.getpid()}; {HELD}$"):
        session.take(TICKET, project=None)  # the same pid proves nothing: helpers share it
    with pytest.raises(UserError, match=r"^not your claim$"):
        session.take(TICKET, project=None, claim="000000000000")
    again = session.take(TICKET, project=None, claim=hold.key)  # its holder takes it again
    assert (again.next, again.model, again.key) == ("work", "sonnet", hold.key)


def test_take_refuses_a_team_ticket(solo: Engine, store_paths: StorePaths) -> None:
    settings.set_values(store_paths, SLUG, {"mode": "team"})
    with pytest.raises(UserError, match=f"^team ticket: use kengash run {TICKET}$"):
        session.take(TICKET, project=None)
    result = runner.invoke(app, ["take", TICKET])
    assert result.exit_code == 1 and "team ticket" in result.stderr
    assert solo.ticket().meta.status == "in_queue/ready"
    with pytest.raises(UserError, match="nothing to take"):
        session.take(None, project=SLUG)


def test_take_refuses_a_held_ticket_and_take_over_wins(
    solo: Engine, store_paths: StorePaths, stranger: int
) -> None:
    _at(solo, SESSION)
    _hold(store_paths, stranger)
    with pytest.raises(UserError, match=f"^held by codex pid {stranger}; {HELD}$"):
        session.take(TICKET, project=None)
    with pytest.raises(UserError, match="nothing to take"):
        session.take(None, project=SLUG)  # another session's ticket is not on offer
    taken = session.take(TICKET, project=None, take_over=True)
    assert taken.next == "work"
    hold = runtime.load_hold(store_paths, TICKET)
    assert hold is not None and (hold.pid, hold.key) == (os.getpid(), taken.key)


def test_dead_holder_frees_the_ticket(solo: Engine, store_paths: StorePaths) -> None:
    _at(solo, IMPLEMENTING)
    _hold(store_paths, _dead_pid())
    [line] = queue.compute(store_paths, SLUG).runnable
    assert (line.id, line.resume, line.provider) == (TICKET, True, "session")
    taken = session.take(None, project=SLUG)
    assert (taken.id, taken.step, taken.next) == (TICKET, "implement", "work")
    hold = runtime.load_hold(store_paths, TICKET)
    assert hold is not None and hold.pid == os.getpid()


def test_take_keeps_uncommitted_work_and_says_so(solo: Engine, store_paths: StorePaths) -> None:
    session.take(TICKET, project=None)
    (solo.worktree / "retry.py").write_text("retries = 3\n", encoding="utf-8")
    _hold(store_paths, _dead_pid(), agent="claude")  # the conductor crashed mid-edit
    taken = session.take(TICKET, project=None)
    assert taken.brief.startswith(prompts.RETRY_NOTE)
    assert (solo.worktree / "retry.py").read_text(encoding="utf-8") == "retries = 3\n"


def test_done_rejects_a_bad_claim_and_a_bad_reply(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    with pytest.raises(UserError, match=r"^not your claim$"):
        session.done(TICKET, claim="000000000000", reply=json.dumps(WORK), project=None)
    with pytest.raises(UserError, match=r"^reply rejected: "):
        session.done(TICKET, claim=taken.key, reply="all done!", project=None)
    with pytest.raises(UserError, match=r"^reply rejected: handoff: "):
        session.done(TICKET, claim=taken.key, reply='{"summary": "x"}', project=None)
    result = runner.invoke(app, ["done", TICKET, "--claim", taken.key], input="[]")
    assert result.exit_code == 1 and result.stderr.startswith("reply rejected: ")
    assert spawned == [] and solo.ticket().meta.status == IMPLEMENTING


def test_done_accepts_fenced_json(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    reply = f"Here is my reply:\n```json\n{json.dumps(WORK, indent=2)}\n```\n"
    done = session.done(TICKET, claim=taken.key, reply=reply, project=None)
    assert done == session.Done(TICKET, IMPLEMENTING, "wait", SUBMITTED)


def test_done_requires_replies_to_open_findings(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    finding = ThreadEntry(
        n=1, ts=utc_now(), kind="finding", by="code-reviewer claude/sonnet", loop=1,
        step="review_code", finding="F1", severity="medium", file="retry.py", line=1,
        issue="no jitter", why="clients retry in step", fix="add random jitter", status="open",
    )  # fmt: skip
    thread.add(store_paths, SLUG, TICKET, [finding])
    taken = session.take(TICKET, project=None)
    assert "F1" in taken.brief and '"finding": "F1"' in taken.brief
    with pytest.raises(UserError, match=r"^answer every open finding: F1$"):
        _submit(solo, taken)
    blocked = WORK | {"handoff": "BLOCKED: which backoff base?"}
    assert _submit(solo, taken, blocked).next == "wait"  # blocked: the user answers first
    _no_worker(store_paths)
    answered = WORK | {"replies": [{"finding": "F1", "status": "fixed", "note": "jitter"}]}
    assert _submit(solo, taken, answered).next == "wait"


def test_done_saves_the_reply_and_starts_the_done_job(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    result = runner.invoke(app, ["done", TICKET, "--claim", taken.key], input=json.dumps(WORK))
    assert result.exit_code == 0, result.output
    assert result.stdout == f"{TICKET} submitted; run: kengash wait\n"
    saved = store_paths.runtime / "replies" / f"{TICKET}.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["summary"] == WORK["summary"]
    assert spawned == [["done", TICKET, "--project", SLUG]]
    record = runtime.load_worker(store_paths, TICKET)
    assert record is not None and (record.job, record.pid, record.step) == (
        "done",
        os.getpid(),
        "implement",
    )
    with pytest.raises(UserError, match="already submitted"):
        _submit(solo, taken)
    job_id, _, _ = worker._job(worker._parser().parse_args(["done", TICKET, "--project", SLUG]))
    assert job_id == TICKET


def _settings_with_checks(paths: StorePaths, turns: int) -> None:
    write_settings(paths, checks_settings(FIXED, turns=turns) + "mode: solo\n")
    flow = {
        "steps": ["implement", "run_tests", "review_code"],
        "on_fail": {"run_tests": "implement", "review_code": "implement"},
    }
    settings.set_values(paths, SLUG, {"workflows.simple": flow})


def _check_runs(events: Events) -> list[tuple[int, str]]:
    return [(e["turn"], e["verdict"]) for e in _types(events, "checks.end")]


def test_complete_hands_back_failing_checks_then_goes_on_after_the_turns(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]], journal_events: Events
) -> None:
    _settings_with_checks(store_paths, turns=1)
    taken = session.take(TICKET, project=None)
    (solo.worktree / "a.txt").write_text("a\n", encoding="utf-8")
    _submit(solo, taken)
    back = session.complete(TICKET, project=None)
    headline = f"`{FIXED}` exit 1: error: fixed.txt missing"
    assert back == session.Done(TICKET, SESSION, "fix", f"checks failed: {headline}")
    doc = solo.ticket()
    assert (doc.meta.status, doc.meta.step, solo.state().session_turns) == (SESSION, "implement", 1)
    assert doc.sections["Check output"].startswith(headline)
    assert runtime.load_hold(store_paths, TICKET) is not None  # kept for the fix
    [handed] = _types(journal_events, "ticket.session")
    assert handed["reason"] == f"checks failed: {headline}"
    _no_worker(store_paths)
    again = session.take(TICKET, project=None, claim=taken.key)
    assert again.brief.startswith(f"{prompts.RETRY_NOTE}\n\n## Check output\n{headline}")
    _submit(solo, again)
    went_on = session.complete(TICKET, project=None)  # no fix turn left: on to run_tests
    assert (went_on.status, went_on.next) == ("in_process/under_test", "wait")
    assert _check_runs(journal_events) == [(0, "fail"), (1, "fail")]
    assert solo.state().session_turns == 0
    assert runtime.load_hold(store_paths, TICKET) is None
    assert spawned[-1] == ["ticket", TICKET, "--project", SLUG]  # the run_tests worker
    assert "a.txt" in git(solo.worktree, "show", "--name-only", "--format=", "HEAD").split()


def test_complete_hands_back_a_refused_commit(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    hook = solo.repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ntest -f fixed || { echo 'lint: add fixed'; exit 1; }\n")
    hook.chmod(0o755)
    taken = session.take(TICKET, project=None)
    (solo.worktree / "retry.py").write_text("retries = 3\n", encoding="utf-8")
    _submit(solo, taken)
    back = session.complete(TICKET, project=None)
    assert back == session.Done(TICKET, SESSION, "fix", "commit refused: lint: add fixed")
    assert runtime.load_hold(store_paths, TICKET) is not None
    assert solo.state().session_turns == 1  # a refusal spends a fix turn, as checks do
    _no_worker(store_paths)
    with pytest.raises(UserError, match=r"^nothing to take; run: kengash wait$"):
        session.take(None, project=SLUG)  # a sibling helper is not offered the held ticket
    again = session.take(TICKET, project=None, claim=taken.key)
    assert "## Check output\ncommit refused: lint: add fixed" in again.brief
    (solo.worktree / "fixed").write_text("ok\n", encoding="utf-8")
    _submit(solo, again)
    assert session.complete(TICKET, project=None).next == "wait"
    assert solo.ticket().sections.get("Check output", "") == ""


def test_refused_commits_share_the_fix_turns_then_fail_the_ticket(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]], journal_events: Events
) -> None:
    _settings_with_checks(store_paths, turns=1)
    hook = solo.repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\ntest -f fixed || { echo 'lint: add fixed'; exit 1; }\n")
    hook.chmod(0o755)
    taken = session.take(TICKET, project=None)
    _submit(solo, taken)
    assert session.complete(TICKET, project=None).next == "fix"  # failing checks: the one turn
    _no_worker(store_paths)
    (solo.worktree / "fixed.txt").write_text("ok\n", encoding="utf-8")  # the checks pass now
    _submit(solo, session.take(TICKET, project=None, claim=taken.key))
    failed = session.complete(TICKET, project=None)  # the hook refuses: no turn left
    reason = "commit refused: lint: add fixed"
    assert failed == session.Done(TICKET, "in_process/failed", "gate", reason)
    assert solo.ticket().meta.status == "in_process/failed"
    assert (solo.state().session_turns, runtime.load_hold(store_paths, TICKET)) == (0, None)
    assert runtime.load_slots(store_paths).held == []
    assert not (store_paths.runtime / "replies" / f"{TICKET}.json").exists()
    failures = [e["reason"] for e in journal_events() if e.get("status") == "in_process/failed"]
    assert failures == [reason]


def test_complete_commits_and_starts_the_review_worker(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]], journal_events: Events
) -> None:
    taken = session.take(TICKET, project=None)
    (solo.worktree / "retry.py").write_text("retries = 3\n", encoding="utf-8")
    _submit(solo, taken)
    done = session.complete(TICKET, project=None)
    assert done == session.Done(TICKET, REVIEWING, "wait", "review_code runs on a worker")
    doc = solo.ticket()
    assert (doc.meta.status, doc.meta.step) == (REVIEWING, "review_code")
    assert doc.sections["Handoff"] == WORK["handoff"]
    record = runtime.load_worker(store_paths, TICKET)
    assert record is not None and record.job == "ticket"
    assert spawned[-1] == ["ticket", TICKET, "--project", SLUG]
    log = git(solo.worktree, "log", "-1", "--format=%s%n%(trailers:only,unfold)")
    assert "kg(7b55e0c1): loop 1 implement: Added retry with backoff." in log
    assert "Kengash-Step: implement" in log and "Kengash-Model: claude/sonnet" in log
    [ended] = _types(journal_events, "step.end")
    assert (ended["by"], ended["provider"], ended["files"]) == ("session", "claude", 1)
    assert runtime.load_hold(store_paths, TICKET) is None
    assert not (store_paths.runtime / "replies" / f"{TICKET}.json").exists()
    assert runtime.load_slots(store_paths).held == []


def test_review_fail_hands_back_to_the_session(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]], fake_clis: FakeClis
) -> None:
    taken = session.take(TICKET, project=None)
    (solo.worktree / "retry.py").write_text("retries = 3\n", encoding="utf-8")
    _submit(solo, taken)
    session.complete(TICKET, project=None)
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    assert steps.run_job(TICKET) == steps.JobEnd(SESSION, WAITING)  # the review worker
    _no_worker(store_paths)
    meta = solo.ticket().meta
    assert (meta.status, meta.step, meta.loop) == (SESSION, "implement", 2)
    again = session.take(None, project=SLUG)
    assert again.id == TICKET and "F1" in again.brief and "no jitter" in again.brief
    assert '"finding": "F1"' in again.brief


def test_complete_merges_when_the_last_step_passes(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    flow = {"steps": ["implement"], "on_fail": {}}
    settings.set_values(store_paths, SLUG, {"workflows.simple": flow, "merge.mode": "auto"})
    taken = session.take(TICKET, project=None)
    (solo.worktree / "retry.py").write_text("retries = 3\n", encoding="utf-8")
    _submit(solo, taken)
    done = session.complete(TICKET, project=None)
    assert (done.status, done.next) == ("done/merged", "merged")
    assert (solo.repo / "retry.py").read_text(encoding="utf-8") == "retries = 3\n"
    assert runtime.load_hold(store_paths, TICKET) is None


def test_thread_and_comment_commands(solo: Engine, store_paths: StorePaths) -> None:
    finding = ThreadEntry(
        n=1, ts=utc_now(), kind="finding", by="code-reviewer claude/sonnet", loop=1,
        step="review_code", finding="F1", severity="medium", file="retry.py", line=1,
        issue="no jitter", why="clients retry in step", fix="add random jitter", status="open",
    )  # fmt: skip
    thread.add(store_paths, SLUG, TICKET, [finding])
    said = runner.invoke(app, ["comment", TICKET, "keep the base at 2s", "--to", "implementer"])
    assert said.exit_code == 0, said.output
    assert said.stdout == f"comment #2 on {TICKET} to implementer\n"
    shown = runner.invoke(app, ["thread", TICKET])
    assert shown.exit_code == 0, shown.output
    lines = shown.stdout.splitlines()
    assert len(lines) == 2
    assert "code-reviewer claude/sonnet finding F1 open: no jitter" in lines[0]
    assert lines[1].endswith("user comment: keep the base at 2s")
    opened = runner.invoke(app, ["thread", TICKET, "--open"]).stdout.splitlines()
    assert len(opened) == 1 and "F1" in opened[0]
    data = json.loads(runner.invoke(app, ["thread", TICKET, "--json"]).stdout)
    assert [(e["n"], e["kind"]) for e in data["entries"]] == [(1, "finding"), (2, "comment")]
    assert data["id"] == TICKET and data["project"] == SLUG
    empty = runner.invoke(app, ["comment", TICKET, "  "])
    assert empty.exit_code == 1 and "comment is empty" in empty.stderr


def test_stats_shows_dash_for_session_tokens(
    inside_registered_repo: Path, store_paths: StorePaths
) -> None:
    def step_end(provider: str, model: str, by: str, tokens: int) -> Event:
        return Event.model_validate(
            {
                "type": "step.end", "project": SLUG, "ticket": TICKET, "step": "implement",
                "role": "implementer", "provider": provider, "model": model, "by": by,
                "verdict": "pass", "tokens": {"in": tokens, "out": 0},
            }
        )  # fmt: skip

    journal.append(store_paths, step_end("codex", "default", "worker", 1000))
    journal.append(store_paths, step_end("claude", "sonnet", "session", 500))
    found = stats.compute(store_paths, SLUG, 7)
    assert found.tokens == 1000
    result = runner.invoke(app, ["stats"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "implementer codex/default: 1 runs, 1,000 tokens, next review passed 0 of 0" in lines
    assert "implementer claude/sonnet (session): 1 runs, - tokens, next review passed 0 of 0" in (
        lines
    )


# --- beyond the brief's list: worker steps, paused tickets, a dead done job, release ---


def test_take_starts_the_worker_of_a_review_or_escalation_round(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    _at(solo, "in_process/failed", step="review_code")
    taken = session.take(TICKET, project=None)
    assert (taken.next, taken.step, taken.brief) == ("wait", "review_code", "")
    assert spawned == [["ticket", TICKET, "--project", SLUG]]
    assert runner.invoke(app, ["take", TICKET]).stdout == (
        f"wait: {TICKET} review_code runs on a worker\n"
    )
    _no_worker(store_paths)
    _at(solo, "in_process/failed")
    state = runtime.load_ticket_state(store_paths, TICKET)
    state.worker_round = True  # a solo escalation round runs on the escalate model
    runtime.save_ticket_state(store_paths, TICKET, state)
    taken = session.take(TICKET, project=None)
    assert (taken.next, taken.step) == ("wait", "implement")
    assert runtime.load_hold(store_paths, TICKET) is None


def test_take_accepts_a_paused_ticket_at_a_session_step(
    solo: Engine, store_paths: StorePaths
) -> None:
    _at(solo, "in_process/paused")
    taken = session.take(TICKET, project=None)
    assert (taken.next, solo.ticket().meta.status) == ("work", IMPLEMENTING)
    _at(solo, "in_process/needs_approval")
    with pytest.raises(UserError, match="needs_approval; nothing to take"):
        session.take(TICKET, project=None, claim=taken.key)


def test_a_dead_done_job_fails_the_ticket_for_a_new_take(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    _submit(solo, taken)
    record = runtime.load_worker(store_paths, TICKET)
    assert record is not None
    runtime.save_worker(store_paths, record.model_copy(update={"pid": _dead_pid()}))
    assert waiting.check_workers(store_paths) == [TICKET]
    assert solo.ticket().meta.status == "in_process/failed"
    assert session.take(TICKET, project=None, claim=taken.key).next == "work"


def test_take_waits_for_a_free_slot_on_the_conductors_provider(
    solo: Engine, store_paths: StorePaths
) -> None:
    limits = {"claude": 1, "codex": 3, "antigravity": 2}
    settings.set_values(store_paths, SLUG, {"sessions.per_provider": limits})
    busy = SlotEntry(provider="claude", project=SLUG, ticket="a91b3d07", step="review_code", pid=1)
    assert slots.reserve(store_paths, busy) and slots.acquire(store_paths, busy)
    with pytest.raises(UserError, match=r"^no free claude slot; run: kengash wait$"):
        session.take(TICKET, project=None)
    meta = solo.ticket().meta
    assert (meta.status, runtime.load_hold(store_paths, TICKET)) == ("in_queue/ready", None)
    slots.release(store_paths, "a91b3d07")
    assert session.take(TICKET, project=None).next == "work"


def test_release_hands_the_ticket_back(solo: Engine, store_paths: StorePaths) -> None:
    taken = session.take(TICKET, project=None)
    with pytest.raises(UserError, match=r"^not your claim$"):
        session.release(TICKET, claim="000000000000", project=None)
    result = runner.invoke(app, ["release", TICKET, "--claim", taken.key])
    assert result.exit_code == 0, result.output
    assert result.stdout == f"{TICKET} released; {WAITING}\n"
    assert solo.ticket().meta.status == SESSION
    assert runtime.load_hold(store_paths, TICKET) is None
    assert runtime.load_slots(store_paths).held == []
    assert controls.RESUMABLE[-1] == SESSION


def test_a_helpers_bare_take_skips_a_held_ticket_and_the_key_takes_it_again(
    solo: Engine, store_paths: StorePaths
) -> None:
    taken = session.take(None, project=SLUG)  # one helper of a lead session
    assert taken.id == TICKET
    with pytest.raises(UserError, match=r"^nothing to take; run: kengash wait$"):
        session.take(None, project=SLUG)  # its sibling, under the same pid
    refused = runner.invoke(app, ["take", TICKET])
    assert refused.exit_code == 1 and HELD in refused.stderr
    again = runner.invoke(app, ["take", TICKET, "--claim", taken.key])
    assert again.exit_code == 0, again.output
    assert f"kengash done {TICKET} --claim {taken.key}\n" in again.stdout
    assert "< reply.json" not in again.stdout
    hold = runtime.load_hold(store_paths, TICKET)
    assert hold is not None and hold.key == taken.key


def test_take_with_no_id_names_its_scope_first(solo: Engine, store_paths: StorePaths) -> None:
    result = runner.invoke(app, ["take", "--project", SLUG])
    assert result.exit_code == 0, result.output
    first, rest = result.stdout.split("\n", 1)
    assert first == f"scope: {SLUG}" and f"Work in: {solo.worktree}" in rest
    hold = runtime.load_hold(store_paths, TICKET)
    assert hold is not None
    session.release(TICKET, claim=hold.key, project=None)
    data = json.loads(runner.invoke(app, ["take", "--all", "--json"]).stdout)
    assert (data["scope"], data["id"], data["next"]) == ("all", TICKET, "work")
    by_id = runner.invoke(app, ["take", TICKET, "--claim", data["key"], "--json"])
    assert json.loads(by_id.stdout)["scope"] == SLUG
    text = runner.invoke(app, ["take", TICKET, "--claim", data["key"]]).stdout
    assert not text.startswith("scope:")


def test_a_dead_sessions_slot_is_free_again(solo: Engine, store_paths: StorePaths) -> None:
    limits = {"claude": 1, "codex": 3, "antigravity": 2}
    settings.set_values(store_paths, SLUG, {"sessions.per_provider": limits})
    gone = SlotEntry(
        provider="claude", project=SLUG, ticket="a91b3d07", step="implement", pid=_dead_pid()
    )
    runtime.save_slots(store_paths, SlotTable(held=[gone]))  # its session died holding it
    assert session.take(TICKET, project=None).next == "work"
    assert [slot.ticket for slot in runtime.load_slots(store_paths).held] == [TICKET]


# --- final review I4 (ruling R25): a park, a move or a failure drops the session's hold ---


def _let_go(store_paths: StorePaths) -> None:
    """The session's hold and its slot are gone."""
    assert runtime.load_hold(store_paths, TICKET) is None
    assert runtime.load_slots(store_paths).held == []


def test_a_park_drops_the_session_hold(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    session.take(TICKET, project=None)  # this live session holds it
    controls.park_ticket(TICKET, "later", project=None, by="user")
    assert solo.ticket().meta.status == "in_queue/parked"
    _let_go(store_paths)
    tickets.move_ticket(TICKET, "in_queue", "requeue", project=None, by="user")
    assert session.take(None, project=SLUG).id == TICKET  # a bare take offers it again


def test_a_move_drops_the_session_hold(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    session.take(TICKET, project=None)
    tickets.move_ticket(TICKET, "in_queue", "not now", project=None, by="user")
    _let_go(store_paths)
    result = runner.invoke(app, ["run", TICKET])  # the user's run hands it to workers
    assert result.exit_code == 0, result.output
    assert spawned == [["ticket", TICKET, "--project", SLUG]]


def test_a_failure_drops_the_session_hold(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    _submit(solo, taken)
    record = runtime.load_worker(store_paths, TICKET)
    assert record is not None
    runtime.save_worker(store_paths, record.model_copy(update={"pid": _dead_pid()}))
    assert waiting.check_workers(store_paths) == [TICKET]  # its `done` job died
    assert solo.ticket().meta.status == "in_process/failed"
    _let_go(store_paths)
    assert session.take(TICKET, project=None).next == "work"  # no key needed any more
    hold = runtime.load_hold(store_paths, TICKET)
    assert hold is not None
    steps.fail_ticket(store_paths, SLUG, TICKET, "stopped")  # as `kengash stop` fails it
    _let_go(store_paths)
    client = TestClient(ui_app.create_app(token=TOKEN, port=PORT), base_url=BASE)
    assert client.get(f"/?token={TOKEN}", follow_redirects=False).status_code == 303
    answer = client.post(f"/api/tickets/{TICKET}/run", json={}, headers={"X-Kengash": "1"})
    assert answer.status_code == 200, answer.text  # the UI's Run starts it
    assert answer.json()["started"][0]["id"] == TICKET


# --- final review I6: takes and hand-backs are `event` entries of the thread ---


def test_the_thread_records_takes_hand_backs_and_parks(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    _settings_with_checks(store_paths, turns=1)
    taken = session.take(TICKET, project=None)
    _submit(solo, taken)
    back = session.complete(TICKET, project=None)  # the failing checks hand it back
    _no_worker(store_paths)
    controls.park_ticket(TICKET, "not now", project=None, by="user")
    shown = runner.invoke(app, ["thread", TICKET, "--json"])
    assert shown.exit_code == 0, shown.output
    events = [e for e in json.loads(shown.stdout)["entries"] if e["kind"] == "event"]
    assert [(e["status"], e["by"], e["step"], e["loop"]) for e in events] == [
        ("taken", "implementer claude/sonnet", "implement", 1),
        ("handed_back", "kengash", "implement", 1),
        ("parked", "user", "implement", 1),
    ]
    assert events[0]["text"] == f"claude pid {os.getpid()} took implement"
    assert (events[1]["text"], events[2]["text"]) == (back.detail, "not now")


def test_a_wrong_non_ascii_claim_is_not_yours(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    for verb in (["take", TICKET], ["done", TICKET], ["release", TICKET]):
        refused = runner.invoke(app, [*verb, "--claim", "ключ"], input=json.dumps(WORK))
        assert (refused.exit_code, refused.stderr) == (1, "not your claim\n"), verb
    assert session.take(TICKET, project=None, claim=taken.key).key == taken.key


# --- SP23 follow-up: done reads the reply from the worktree, so the grant covers it ---


def _write_reply(solo: Engine, text: str) -> Path:
    file = session.reply_file(solo.worktree)
    file.parent.mkdir(exist_ok=True)
    file.write_text(text, encoding="utf-8")
    return file


def test_the_reply_file_is_in_the_worktrees_kengash_folder(solo: Engine) -> None:
    assert session.reply_file(solo.worktree) == solo.worktree / ".kengash" / "reply.json"


def test_done_with_no_stdin_reads_and_removes_the_worktree_file(
    solo: Engine, store_paths: StorePaths, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    file = _write_reply(solo, json.dumps(WORK))
    result = runner.invoke(app, ["done", TICKET, "--claim", taken.key])
    assert result.exit_code == 0, result.output
    assert result.stdout == f"{TICKET} submitted; run: kengash wait\n"
    assert not file.exists()
    saved = store_paths.runtime / "replies" / f"{TICKET}.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["summary"] == WORK["summary"]
    assert spawned == [["done", TICKET, "--project", SLUG]]


def test_an_invalid_reply_file_stays_and_the_error_names_it(
    solo: Engine, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    file = _write_reply(solo, "all done!")
    result = runner.invoke(app, ["done", TICKET, "--claim", taken.key])
    assert result.exit_code == 1 and result.stderr.startswith("reply rejected: ")
    assert str(file) in result.stderr
    assert file.exists() and spawned == []
    file.write_text(json.dumps(WORK), encoding="utf-8")  # fixed: done again
    assert runner.invoke(app, ["done", TICKET, "--claim", taken.key]).exit_code == 0
    assert not file.exists()


def test_done_with_neither_file_nor_stdin_names_the_file_to_write(solo: Engine) -> None:
    taken = session.take(TICKET, project=None)
    result = runner.invoke(app, ["done", TICKET, "--claim", taken.key])
    assert result.exit_code == 1
    assert str(session.reply_file(solo.worktree)) in result.stderr


def test_done_with_piped_stdin_still_works_and_leaves_no_file(
    solo: Engine, spawned: list[list[str]]
) -> None:
    taken = session.take(TICKET, project=None)
    result = runner.invoke(app, ["done", TICKET, "--claim", taken.key], input=json.dumps(WORK))
    assert result.exit_code == 0, result.output
    assert spawned == [["done", TICKET, "--project", SLUG]]


def test_take_excludes_kengash_once_and_git_never_shows_the_reply(solo: Engine) -> None:
    first = session.take(TICKET, project=None)
    session.take(TICKET, project=None, claim=first.key)  # again: still one line
    exclude = Path(
        git(
            solo.worktree, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"
        ).strip()
    )
    assert exclude.read_text(encoding="utf-8").splitlines().count("/.kengash") == 1
    _write_reply(solo, json.dumps(WORK))
    assert ".kengash" not in git(solo.worktree, "status", "--porcelain")
