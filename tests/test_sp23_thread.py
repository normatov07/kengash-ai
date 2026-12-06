"""SP23 thread logic: finding states, the entries steps add, and the prompt block."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import Engine

from kengash_ai.model import (
    Finding,
    FindingReply,
    FindingVerdict,
    ReviewOutput,
    ThreadEntry,
    UserError,
    WorkOutput,
)
from kengash_ai.ops import thread
from kengash_ai.ops.thread import (
    dispute_gate,
    findings_section,
    history_lines,
    missing_replies,
    missing_verdicts,
    open_ids,
    prompt_block,
    record_review,
    record_work,
    states,
    unresolved,
    weak_findings,
)

NOW = datetime(2026, 12, 4, 10, 30, tzinfo=UTC)


def entry(kind: str, **fields: Any) -> ThreadEntry:
    return ThreadEntry.model_validate(
        {"n": fields.pop("n", 1), "ts": NOW, "kind": kind, "by": "x", "loop": 1, **fields}
    )


def numbered(items: list[ThreadEntry]) -> list[ThreadEntry]:
    return [e.model_copy(update={"n": i}) for i, e in enumerate(items, 1)]


def finding(fid: str, **fields: Any) -> ThreadEntry:
    base = {
        "finding": fid,
        "severity": "high",
        "file": "a.py",
        "line": 3,
        "issue": "bad",
        "status": "open",
        "why": "because",
        "fix": "do the thing",
    }
    return entry("finding", **(base | fields))


def reply(fid: str, status: str, text: str = "") -> ThreadEntry:
    return entry("reply", finding=fid, status=status, text=text)


def verdict(fid: str, status: str, text: str = "") -> ThreadEntry:
    return entry("verdict", finding=fid, status=status, text=text)


def ruling(fid: str, status: str) -> ThreadEntry:
    return entry("ruling", finding=fid, status=status, by="user")


def comment(text: str, to: str = "") -> ThreadEntry:
    return entry("comment", text=text, to=to)


def f(severity: str, **fields: Any) -> Finding:
    base = {
        "severity": severity,
        "file": "a.py",
        "line": 1,
        "issue": "bad",
        "why": "because",
        "fix": "do the thing now",
    }
    return Finding.model_validate(base | fields)


def v(fid: str, status: str, note: str = "") -> FindingVerdict:
    return FindingVerdict(finding=fid, status=status, note=note)


def review(
    findings: list[Finding] | None = None, verdicts: list[FindingVerdict] | None = None
) -> ReviewOutput:
    findings = findings or []
    return ReviewOutput(
        verdict="fail" if findings else "pass",
        summary="s",
        findings=findings,
        verdicts=verdicts or [],
    )


def test_new_findings_get_sequential_ids_and_blocking_status() -> None:
    out = review(findings=[f("high"), f("low")])
    got = record_review(
        [],
        out,
        by="r",
        loop=1,
        step="review_code",
        block_on=["high", "medium"],
        fresh=None,
        now=NOW,
    )
    assert [(e.finding, e.status) for e in got] == [("F1", "open"), ("F2", "deferred")]
    assert [e.n for e in got] == [1, 2]


def test_rereview_outside_fix_diff_defers_unless_high() -> None:
    out = review(
        findings=[f("medium", file="b.py"), f("high", file="c.py")], verdicts=[v("F1", "addressed")]
    )
    got = record_review(
        [finding("F1")],
        out,
        by="r",
        loop=2,
        step="review_code",
        block_on=["high", "medium"],
        fresh={"a.py"},
        now=NOW,
    )
    assert [(e.finding, e.status) for e in got if e.kind == "finding"] == [
        ("F2", "deferred"),
        ("F3", "open"),
    ]
    assert got[0].kind == "verdict" and got[0].n == 2


def test_missing_and_unknown_verdicts() -> None:
    entries = [finding("F1"), finding("F2")]
    out = review(verdicts=[v("F1", "addressed"), v("F99", "addressed"), v("F1", "withdrawn")])
    assert missing_verdicts(entries, out) == ["F2"]
    got = record_review(
        entries, out, by="r", loop=2, step="review_code", block_on=["high"], fresh=set(), now=NOW
    )
    assert [(e.finding, e.status) for e in got if e.kind == "verdict"] == [
        ("F1", "addressed"),
        ("F2", "not_addressed"),
    ]
    assert got[1].text == "no verdict given"


def test_review_comment_is_recorded_last() -> None:
    out = review(findings=[f("high")]).model_copy(update={"comment": "note"})
    got = record_review([], out, by="r", loop=1, step="s", block_on=["high"], fresh=None, now=NOW)
    assert [e.kind for e in got] == ["finding", "comment"] and got[1].text == "note"


def test_dispute_twice_upheld_opens_the_gate() -> None:
    entries = [
        finding("F1"),
        reply("F1", "disputed", "cheap"),
        verdict("F1", "not_addressed", "4 ms"),
        reply("F1", "disputed", "still cheap"),
        verdict("F1", "not_addressed", "profile"),
    ]
    assert dispute_gate(entries) == "F1 disputed twice: implementer: still cheap; reviewer: profile"
    assert dispute_gate(entries[:3]) is None


def test_dispute_gate_ignores_findings_no_longer_in_dispute() -> None:
    upheld = [
        finding("F1"),
        reply("F1", "disputed", "a"),
        verdict("F1", "not_addressed", "b"),
        reply("F1", "disputed", "c"),
        verdict("F1", "not_addressed", "d"),
    ]
    assert dispute_gate(upheld) is not None
    assert dispute_gate([*upheld, ruling("F1", "withdrawn")]) is None
    assert dispute_gate([*upheld, verdict("F1", "addressed")]) is None


def test_user_ruling_withdraws_or_resets() -> None:
    gate = [finding("F1"), reply("F1", "disputed", "x"), verdict("F1", "not_addressed", "y")]
    assert states([*gate, ruling("F1", "withdrawn")])["F1"].state == "withdrawn"
    after = states([*gate, ruling("F1", "upheld")])["F1"]
    assert (after.state, after.disputes, after.upheld) == ("open", 0, 0)


def test_state_transitions() -> None:
    entries = [
        finding("F1"),
        finding("F2"),
        finding("F3", status="deferred"),
        finding("F4"),
        reply("F1", "fixed"),
        reply("F2", "disputed", "no"),
        verdict("F4", "addressed"),
        reply("F99", "fixed"),
    ]
    got = {k: s.state for k, s in states(entries).items()}
    assert got == {"F1": "fixed", "F2": "disputed", "F3": "deferred", "F4": "resolved"}
    assert states(entries)["F2"].disputes == 1
    assert [s.id for s in unresolved(entries)] == ["F1", "F2"]
    assert open_ids(entries) == []
    assert states([*entries, verdict("F1", "withdrawn")])["F1"].state == "withdrawn"
    assert states([*entries, verdict("F1", "not_addressed")])["F1"].state == "open"


def test_record_work_replies_to_open_findings_only() -> None:
    entries = [finding("F1"), finding("F2"), verdict("F2", "addressed")]
    out = WorkOutput(
        summary="s",
        handoff="h",
        replies=[
            FindingReply(finding="F1", status="fixed", note="done"),
            FindingReply(finding="F2", status="fixed", note="late"),
            FindingReply(finding="F9", status="fixed", note="?"),
        ],
        comment="hi",
    )
    got = record_work(numbered(entries), out, by="i", loop=2, step="implement", now=NOW)
    assert [(e.kind, e.finding, e.status, e.n) for e in got] == [
        ("reply", "F1", "fixed", 4),
        ("comment", "", "", 5),
    ]
    skipped = WorkOutput(summary="s", handoff="h")
    assert missing_replies(entries, skipped) == ["F1"]
    assert missing_replies(entries, out) == []


def test_weak_findings_need_why_and_a_real_fix() -> None:
    out = review(
        findings=[
            f("high", why="", fix="fix it"),
            f("low", fix="x"),
            f("high", file="DECISIONS", fix="-"),
        ]
    )
    got = weak_findings(out, ["high", "medium"])
    assert got == ["a.py:1 bad: needs why and a fix of 3+ words"]


def test_findings_section_lists_unresolved_only() -> None:
    entries = [finding("F1", line=120), finding("F2"), verdict("F2", "addressed")]
    assert findings_section(entries) == (
        "- F1 · high · a.py:120 · bad · why: because · fix: do the thing · open"
    )
    assert findings_section([]) == ""


def test_prompt_block_shows_only_new_entries_as_new() -> None:
    entries = numbered(
        [
            finding("F1"),
            comment("use the cache", to="implementer"),
            comment("for review", to="code-reviewer"),
        ]
    )
    text, last = prompt_block(entries, since=1, role="implementer", ticket_id="abcd1234")
    assert "use the cache" in text and "for review" not in text and last == 3
    assert "kengash thread abcd1234" in text
    assert text.startswith("Open findings")
    assert prompt_block([], since=4, role="implementer", ticket_id="x") == ("", 4)


def test_history_lines_format_and_open_only() -> None:
    entries = numbered([finding("F1"), finding("F2"), verdict("F2", "addressed", "ok")])
    lines = history_lines(entries, open_only=False)
    assert lines[0] == "#1 12-04 10:30 x finding F1 open: bad"
    assert lines[2] == "#3 12-04 10:30 x verdict F2 addressed: ok"
    assert [ln[:2] for ln in history_lines(entries, open_only=True)] == ["#1"]


def test_comment_defaults_to_the_current_steps_role(
    engine: Engine, journal_events: Callable[[], list[dict[str, Any]]]
) -> None:
    got = thread.comment(engine.ticket_id, "use the cache", project=None, by="user")
    step = engine.ticket().meta.step
    assert got.kind == "comment" and got.by == "user" and got.n == 1
    assert got.to and step
    assert thread.load(engine.paths, engine.slug, engine.ticket_id) == [got]
    assert journal_events()[-1]["type"] == "thread.comment"
    second = thread.comment(engine.ticket_id, "to all", to="reviewer", project=None, by="user")
    assert (second.n, second.to) == (2, "reviewer")
    with pytest.raises(UserError):
        thread.comment(engine.ticket_id, "  ", project=None, by="user")
