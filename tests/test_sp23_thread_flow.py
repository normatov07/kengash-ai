"""Workers write and read the review thread (SP23 spec §6.7): findings get ids, replies and
verdicts are asked for, a twice-upheld dispute goes to the user, and `approve` rules on it."""

import json
import os
import shutil
import subprocess
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Engine, FakeClis, write_settings
from test_ops_steps import checks_settings
from typer.testing import CliRunner

from kengash_ai import journal, settings
from kengash_ai.cli import app
from kengash_ai.model import (
    ReviewOutput,
    SessionRef,
    ThreadEntry,
    TicketState,
    UserError,
    parse_output,
)
from kengash_ai.ops import controls, prompts, steps, thread
from kengash_ai.store import documents, runtime

NODE = shutil.which("node")  # found before the fake-CLI fixture narrows PATH
STATIC = Path(__file__).parents[1] / "src" / "kengash_ai" / "ui" / "static"
TICKET = "7b55e0c1"
SLUG = "payments-api"
WHY = "two clients retry in step"
FIX = "add random jitter to the backoff"
LINE = f"- F1 · medium · retry.py:1 · no jitter · why: {WHY} · fix: {FIX} · open"
SCOPE = (
    "Review scope: give a verdict on every open finding; raise new blocking findings only "
    "in these files, or as high:"
)
NOW = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
runner = CliRunner()


@pytest.fixture(autouse=True)
def no_workers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[str] = []

    def spawn(paths: Any, slug: str, ticket_id: str, steps: Any) -> int:
        started.append(ticket_id)
        return os.getpid()

    monkeypatch.setattr(controls, "spawn_worker", spawn)
    return started


def finding(*, why: str = WHY, fix: str = FIX, severity: str = "medium") -> dict[str, Any]:
    return {
        "severity": severity,
        "file": "retry.py",
        "line": 1,
        "issue": "no jitter",
        "fix": fix,
        "why": why,
    }


def review(
    fake_clis: FakeClis,
    verdict: str = "fail",
    findings: Iterable[dict[str, Any]] = (),
    verdicts: Iterable[dict[str, Any]] = (),
) -> None:
    output = {
        "verdict": verdict,
        "summary": "Reviewed.",
        "findings": list(findings),
        "verdicts": list(verdicts),
        "comment": "",
    }
    fake_clis.queue("claude", stdout=fake_clis.claude_output(output))


def ruled(status: str, note: str = "", finding_id: str = "F1") -> dict[str, str]:
    return {"finding": finding_id, "status": status, "note": note}


def work(
    fake_clis: FakeClis,
    replies: Iterable[dict[str, str]] = (),
    edits: dict[str, str] | None = None,
) -> None:
    output = {
        "summary": "Changed the retry.",
        "handoff": "Retry changed.",
        "decisions": [],
        "replies": list(replies),
        "comment": "",
    }
    fake_clis.queue("codex", stdout=fake_clis.codex_output(output), edits=edits)


def at_implement(engine: Engine, loop_max: int = 3) -> None:
    doc = engine.ticket()
    doc.meta.step, doc.meta.status = "implement", "in_process/under_implementation"
    doc.meta.loop_max = loop_max
    documents.save_ticket(engine.paths.project(SLUG), doc)


def running_again(engine: Engine) -> None:
    """What `kengash run` does to a ticket a step budget paused."""
    doc = engine.ticket()
    doc.meta.status = "in_process/under_implementation"
    documents.save_ticket(engine.paths.project(SLUG), doc)


def entries(engine: Engine) -> list[ThreadEntry]:
    return thread.load(engine.paths, SLUG, TICKET)


def first_round(engine: Engine, fake_clis: FakeClis) -> None:
    """Implement, then a review that fails with F1; the ticket waits at implement, loop 2."""
    at_implement(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    steps.run_job(TICKET, steps=2)


def test_review_fail_writes_findings_with_ids_to_the_thread(
    engine: Engine, fake_clis: FakeClis
) -> None:
    first_round(engine, fake_clis)
    [entry] = entries(engine)
    assert (entry.kind, entry.finding, entry.status) == ("finding", "F1", "open")
    assert (entry.why, entry.fix, entry.step, entry.loop) == (WHY, FIX, "review_code", 1)
    assert entry.by.startswith("code-reviewer")
    doc = engine.ticket()
    assert (doc.meta.step, doc.meta.loop) == ("implement", 2)
    assert doc.sections["Findings"] == LINE


def test_findings_section_survives_a_pass_in_the_thread(
    engine: Engine, fake_clis: FakeClis
) -> None:
    at_implement(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    work(fake_clis, [ruled("fixed", "jitter added")], edits={"retry.py": "retries = 3\nj = 1\n"})
    review(fake_clis, "pass", verdicts=[ruled("addressed", "jitter is there")])
    end = steps.run_job(TICKET)
    assert end.status == "in_process/awaiting_merge"
    assert engine.ticket().sections.get("Findings", "") == ""
    found = entries(engine)
    assert thread.states(found)["F1"].state == "resolved"
    assert [(e.kind, e.status) for e in found] == [
        ("finding", "open"),
        ("reply", "fixed"),
        ("verdict", "addressed"),
    ]


def test_implementer_prompt_carries_open_findings_and_new_comments(
    engine: Engine, fake_clis: FakeClis
) -> None:
    first_round(engine, fake_clis)
    thread.comment(TICKET, "reuse the shared backoff helper", project=None, by="user")
    running_again(engine)
    work(fake_clis, [ruled("fixed", "jitter added")], edits={"retry.py": "retries = 3\nj = 1\n"})
    steps.run_job(TICKET, steps=1)
    prompt = fake_clis.calls("codex")[1]["argv"][-1]
    assert "Open findings" in prompt and LINE in prompt
    assert "New since your last turn" in prompt and "reuse the shared backoff helper" in prompt
    assert f"kengash thread {TICKET}" in prompt
    assert engine.state().thread_seen["implementer"] == 2
    assert [(e.kind, e.status) for e in entries(engine)][-1] == ("reply", "fixed")


def test_reviewer_that_skips_a_verdict_gets_one_repair_turn(
    engine: Engine, fake_clis: FakeClis
) -> None:
    at_implement(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    work(fake_clis, [ruled("fixed", "jitter added")], edits={"retry.py": "retries = 3\nj = 1\n"})
    review(fake_clis, "pass")  # no verdict on F1
    review(fake_clis, "pass", verdicts=[ruled("addressed", "jitter is there")])
    end = steps.run_job(TICKET)
    assert end.status == "in_process/awaiting_merge"
    calls = fake_clis.calls("claude")
    assert len(calls) == 3
    assert "Answer every open finding before you finish: F1." in calls[2]["argv"][1]
    verdicts = [(e.finding, e.status) for e in entries(engine) if e.kind == "verdict"]
    assert verdicts == [("F1", "addressed")]


def test_weak_finding_gets_a_repair_turn(engine: Engine, fake_clis: FakeClis) -> None:
    at_implement(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding(why="", fix="add jitter")])
    review(fake_clis, findings=[finding()])
    steps.run_job(TICKET, steps=2)
    calls = fake_clis.calls("claude")
    assert len(calls) == 2
    repair = calls[1]["argv"][1]
    assert "retry.py:1 no jitter: needs why and a fix of 3+ words" in repair
    [entry] = entries(engine)
    assert (entry.finding, entry.why, entry.fix) == ("F1", WHY, FIX)


def disputed_twice(engine: Engine, fake_clis: FakeClis, loop_max: int = 5) -> steps.JobEnd:
    at_implement(engine, loop_max=loop_max)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    work(fake_clis, [ruled("disputed", "the helper jitters already")])
    review(fake_clis, verdicts=[ruled("not_addressed", "the helper is not called here")])
    work(fake_clis, [ruled("disputed", "it is called in send()")])
    review(fake_clis, verdicts=[ruled("not_addressed", "send() bypasses it on 503")])
    return steps.run_job(TICKET)


def test_second_upheld_dispute_needs_approval(engine: Engine, fake_clis: FakeClis) -> None:
    end = disputed_twice(engine, fake_clis)
    assert end.status == "in_process/needs_approval"
    assert end.reason.startswith("F1 disputed twice")
    assert "implementer: it is called in send()" in end.reason
    assert "reviewer: send() bypasses it on 503" in end.reason
    assert engine.state().approval == "dispute"
    assert engine.ticket().meta.step == "review_code"
    types = [e.type for e in journal.read(engine.paths)]
    assert "ticket.disputed" in types and types[-1] == "ticket.needs_approval"


def test_a_dispute_reaches_its_gate_under_default_settings(
    engine: Engine, fake_clis: FakeClis
) -> None:
    """stall_repeat 2 and loop_at_cap escalate: an upheld finding in dispute is no stall, so
    the second uphold reaches the gate instead of an escalation (ruling R9)."""
    end = disputed_twice(engine, fake_clis, loop_max=3)
    assert end.status == "in_process/needs_approval"
    assert end.reason.startswith("F1 disputed twice") and engine.state().approval == "dispute"
    types = [e.type for e in journal.read(engine.paths)]
    assert "ticket.escalated" not in types and "ticket.stalled" not in types
    assert all(call["argv"][:2] == ["exec", "resume"] for call in fake_clis.calls("codex")[1:])


def test_dispute_parks_in_auto_mode(engine: Engine, fake_clis: FakeClis) -> None:
    settings.set_values(engine.paths, SLUG, {"loop_start": "auto"})
    end = disputed_twice(engine, fake_clis)
    assert end.status == "in_queue/parked" and end.reason.startswith("F1 disputed twice")
    assert engine.state().approval == "dispute"
    assert "ticket.disputed" in [e.type for e in journal.read(engine.paths)]


def test_escalation_prompt_names_prior_attempts(engine: Engine, fake_clis: FakeClis) -> None:
    at_implement(engine, loop_max=1)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    work(fake_clis, [ruled("fixed", "jitter added")], edits={"retry.py": "retries = 3\nj = 1\n"})
    steps.run_job(TICKET, steps=3)
    fresh = fake_clis.calls("codex")[1]["argv"]
    assert "resume" not in fresh
    assert (
        "A prior implementer attempted this 1 times; you own it now. "
        f"Run `kengash thread {TICKET}` for what was tried." in fresh[-1]
    )
    assert engine.state().prior_attempts == 0


def test_rereview_prompt_names_the_fix_diff(engine: Engine, fake_clis: FakeClis) -> None:
    at_implement(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    fixed = {"retry.py": "retries = 3\nj = 1\n", "backoff.py": "jitter = 1\n"}
    work(fake_clis, [ruled("fixed", "jitter added")], edits=fixed)
    review(fake_clis, "pass", verdicts=[ruled("addressed", "jitter is there")])
    steps.run_job(TICKET)
    again = fake_clis.calls("claude")[1]["argv"]
    assert "--resume" in again
    [scope] = [line for line in again[1].splitlines() if line.startswith("Review scope:")]
    assert scope.startswith(SCOPE) and "retry.py" in scope and "backoff.py" in scope
    assert "Open findings" in again[1] and "#2" in again[1] and "jitter added" in again[1]


def test_a_fix_turn_keeps_the_replies(engine: Engine, fake_clis: FakeClis) -> None:
    write_settings(engine.paths, checks_settings("test ! -f broken.txt"))
    at_implement(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    steps.run_job(TICKET, steps=3)  # implement, run_tests, review_code
    running_again(engine)
    work(fake_clis, [ruled("fixed", "jitter added")], edits={"broken.txt": "x\n"})
    fake_clis.queue(
        "codex",
        stdout=fake_clis.codex_output({"summary": "Fixed the check.", "handoff": "ok"}),
        shell="rm -f broken.txt",
    )
    steps.run_job(TICKET, steps=1)
    assert len(fake_clis.calls("codex")) == 3  # the step, then one fix turn
    last = entries(engine)[-1]
    assert (last.kind, last.finding, last.status, last.text) == (
        "reply",
        "F1",
        "fixed",
        "jitter added",
    )


def test_an_answer_turn_keeps_the_first_replys_findings(
    engine: Engine, fake_clis: FakeClis
) -> None:
    at_implement(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\n"})
    review(fake_clis, findings=[finding()])
    work(fake_clis, [ruled("fixed", "jitter added")], edits={"retry.py": "retries = 3\nj = 1\n"})
    capped = {**finding(), "line": 2, "issue": "no retry cap"}
    review(fake_clis, findings=[capped])  # a new finding, no verdict on F1
    review(fake_clis, "pass", verdicts=[ruled("addressed", "jitter is there")])  # verdicts only
    steps.run_job(TICKET, steps=4)
    calls = fake_clis.calls("claude")
    assert len(calls) == 3 and prompts.WHOLE_REPLY in calls[2]["argv"][1]
    found = entries(engine)
    assert [(e.finding, e.status) for e in found if e.kind == "finding"] == [
        ("F1", "open"),
        ("F2", "open"),
    ]
    assert [(e.finding, e.status) for e in found if e.kind == "verdict"] == [("F1", "addressed")]
    doc = engine.ticket()
    assert (doc.meta.step, doc.meta.loop) == ("implement", 3)
    assert "F2 · medium · retry.py:2 · no retry cap" in doc.sections["Findings"]


def test_an_answer_turn_keeps_the_handoff(engine: Engine, fake_clis: FakeClis) -> None:
    first_round(engine, fake_clis)
    running_again(engine)
    work(fake_clis, edits={"retry.py": "retries = 3\nj = 1\n"})  # no reply to F1
    terse = {"summary": "", "handoff": "", "replies": [ruled("fixed", "jitter added")]}
    fake_clis.queue("codex", stdout=fake_clis.codex_output(terse))
    steps.run_job(TICKET, steps=1)
    assert len(fake_clis.calls("codex")) == 3
    assert engine.ticket().sections["Handoff"] == "Retry changed."
    assert [(e.kind, e.status) for e in entries(engine)][-1] == ("reply", "fixed")


def test_a_resumed_first_review_gets_no_scope(engine: Engine, fake_clis: FakeClis) -> None:
    """A reviewer session kept from a failed call has seen no head yet: its review is a first
    review, every new finding counts, and its prompt sets no scope."""
    doc = engine.ticket()
    doc.meta.step, doc.meta.status = "review_code", "in_process/under_review"
    doc.meta.sessions["code-reviewer"] = SessionRef(provider="claude", model="opus", id="s-1")
    documents.save_ticket(engine.paths.project(SLUG), doc)
    (engine.worktree / "retry.py").write_text("retries = 3\n", encoding="utf-8")
    review(fake_clis, findings=[finding()])
    steps.run_job(TICKET, steps=1)
    [call] = fake_clis.calls("claude")
    assert "--resume" in call["argv"] and "Review scope:" not in call["argv"][1]
    assert [(e.finding, e.status) for e in entries(engine)] == [("F1", "open")]


def test_a_fail_may_uphold_an_earlier_finding_alone() -> None:
    upheld = {
        "verdict": "fail",
        "summary": "F1 stands.",
        "findings": [],
        "verdicts": [ruled("not_addressed", "still slow")],
    }
    assert isinstance(parse_output("review", upheld), ReviewOutput)
    with pytest.raises(ValueError, match="a failing verdict needs findings"):
        parse_output("review", {**upheld, "verdicts": [ruled("addressed")]})


def entry(n: int, kind: str, **fields: Any) -> ThreadEntry:
    return ThreadEntry.model_validate(
        {"n": n, "ts": NOW, "kind": kind, "by": "x", "loop": 1, **fields}
    )


def at_dispute_gate(engine: Engine) -> None:
    """F1 upheld after its second dispute; the ticket waits at review_code, loop 3."""
    found = entry(
        1,
        "finding",
        finding="F1",
        severity="medium",
        file="retry.py",
        line=1,
        issue="no jitter",
        why=WHY,
        fix=FIX,
        status="open",
    )
    rounds = [
        entry(2, "reply", finding="F1", status="disputed", text="cheap"),
        entry(3, "verdict", finding="F1", status="not_addressed", text="4 ms"),
        entry(4, "reply", finding="F1", status="disputed", text="still cheap"),
        entry(5, "verdict", finding="F1", status="not_addressed", text="profile it"),
    ]
    thread.add(engine.paths, SLUG, TICKET, [found, *rounds])
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.loop = "in_process/needs_approval", "review_code", 3
    doc.meta.loop_max = 5
    doc.sections["Findings"] = thread.findings_section(entries(engine))
    documents.save_ticket(engine.paths.project(SLUG), doc)
    runtime.save_ticket_state(engine.paths, TICKET, TicketState(approval="dispute"))


def test_approve_drop_withdraws_the_finding(engine: Engine, no_workers: list[str]) -> None:
    at_dispute_gate(engine)
    approved = controls.approve_ticket(
        TICKET, loops=None, tokens=None, project=None, by="user", drop=["F1"]
    )
    last = entries(engine)[-1]
    assert (last.kind, last.finding, last.status, last.by) == ("ruling", "F1", "withdrawn", "user")
    assert thread.states(entries(engine))["F1"].state == "withdrawn"
    doc = engine.ticket()
    assert approved.status == "in_process/awaiting_merge" == doc.meta.status
    assert doc.sections.get("Findings", "") == "" and engine.state().approval is None


def test_approve_note_upholds_the_finding(engine: Engine, no_workers: list[str]) -> None:
    at_dispute_gate(engine)
    controls.approve_ticket(
        TICKET, loops=None, tokens=None, project=None, by="user", note="keep the jitter"
    )
    last = entries(engine)[-1]
    assert (last.kind, last.finding, last.status, last.text) == (
        "ruling",
        "F1",
        "upheld",
        "keep the jitter",
    )
    state = thread.states(entries(engine))["F1"]
    assert (state.state, state.disputes, state.upheld) == ("open", 0, 0)
    doc = engine.ticket()
    assert (doc.meta.step, doc.meta.loop) == ("implement", 4) and no_workers == [TICKET]
    sent = engine.state().sent_back
    assert sent is not None and (sent.step, sent.summary) == ("user", "keep the jitter")


def test_plain_approve_at_a_dispute_gate_is_refused(engine: Engine) -> None:
    at_dispute_gate(engine)
    with pytest.raises(UserError, match="--note") as raised:
        controls.approve_ticket(TICKET, loops=None, tokens=None, project=None, by="user")
    assert "--drop" in str(raised.value)
    with pytest.raises(UserError, match="F9"):
        controls.approve_ticket(
            TICKET, loops=None, tokens=None, project=None, by="user", drop=["F9"]
        )
    assert len(entries(engine)) == 5  # a refused approval writes nothing


def test_cli_approve_drops_a_finding(engine: Engine) -> None:
    at_dispute_gate(engine)
    result = runner.invoke(app, ["approve", TICKET, "--drop", "F1", "--note", "not worth it"])
    assert result.exit_code == 0, result.output
    last = entries(engine)[-1]
    assert (last.kind, last.finding, last.status, last.text) == (
        "ruling",
        "F1",
        "withdrawn",
        "not worth it",
    )


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_ticket_screen_reads_both_findings_formats() -> None:
    ticket = (STATIC / "views" / "ticket.js").as_uri()
    text = json.dumps(f"{LINE}\n- high · -:0 · `make test` exit 1 · fix the test")
    script = f"import {{ findings }} from '{ticket}';console.log(JSON.stringify(findings({text})));"
    assert NODE is not None
    done = subprocess.run(
        [NODE, "--input-type=module", "-e", script], capture_output=True, text=True, check=True
    )
    new, old = json.loads(done.stdout)
    assert (new["id"], new["where"], new["issue"], new["why"], new["fix"]) == (
        "F1",
        "retry.py:1",
        "no jitter",
        WHY,
        FIX,
    )
    assert new["label"] == "MED" and new["state"] == "open"
    assert (old["id"], old["where"], old["issue"], old["fix"]) == (
        "",
        "-:0",
        "`make test` exit 1",
        "fix the test",
    )


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_ticket_screen_names_thread_events_by_what_happened() -> None:
    ticket = (STATIC / "views" / "ticket.js").as_uri()
    entries = [
        {"kind": "event", "status": status, "by": "kengash", "text": "why"}
        for status in ("escalated", "parked", "taken", "handed_back")
    ]
    entries.append({"kind": "comment", "to": "implement", "by": "user", "text": "hi"})
    script = (
        f"import {{ noteLabel }} from '{ticket}';"
        f"console.log(JSON.stringify({json.dumps(entries)}.map(noteLabel)));"
    )
    assert NODE is not None
    done = subprocess.run(
        [NODE, "--input-type=module", "-e", script], capture_output=True, text=True, check=True
    )
    assert json.loads(done.stdout) == [
        "escalated",
        "parked",
        "taken",
        "handed back",
        "comment for implement",
    ]
