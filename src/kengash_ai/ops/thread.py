"""Review threads (SP23): the state of each finding from its entries, what a review or an
implementer must answer, the entries a step adds, and the thread text a prompt carries."""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from kengash_ai import settings
from kengash_ai.model import (
    Event,
    ReviewOutput,
    ThreadEntry,
    Ticket,
    UserError,
    WorkOutput,
    utc_now,
)
from kengash_ai.ops import records
from kengash_ai.store import documents, threads
from kengash_ai.store.locks import locked
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.redact import redact

State = Literal["open", "fixed", "disputed", "resolved", "withdrawn", "deferred"]
UNRESOLVED: tuple[State, ...] = ("open", "fixed", "disputed")
MIN_FIX_WORDS = 3
DECISIONS_FILE = "DECISIONS"
LINE = re.compile(r"^- F[0-9]+ · ")  # a `## Findings` line made from the thread
WITHDRAWN = "withdrawn by the user"


@dataclass
class FindingState:
    id: str
    entry: ThreadEntry
    state: State
    disputes: int = 0
    upheld: int = 0


def _number(finding_id: str) -> int:
    digits = finding_id[1:]
    return int(digits) if digits.isdigit() else 0


def states(entries: list[ThreadEntry]) -> dict[str, FindingState]:
    """Each finding's state, from the entries in order; entries naming an unknown id are ignored."""
    found: dict[str, FindingState] = {}
    for entry in entries:
        if entry.kind == "finding":
            state: State = "deferred" if entry.status == "deferred" else "open"
            found[entry.finding] = FindingState(entry.finding, entry, state)
            continue
        current = found.get(entry.finding)
        if current is None:
            continue
        if entry.kind == "reply" and entry.status == "fixed":
            current.state = "fixed"
        elif entry.kind == "reply" and entry.status == "disputed":
            current.state = "disputed"
            current.disputes += 1
        elif entry.kind == "verdict" and entry.status == "addressed":
            current.state = "resolved"
        elif entry.kind == "verdict" and entry.status == "withdrawn":
            current.state = "withdrawn"
        elif entry.kind == "verdict" and entry.status == "not_addressed":
            if current.state == "disputed":
                current.upheld += 1
            current.state = "open"
        elif entry.kind == "ruling" and entry.status == "withdrawn":
            current.state = "withdrawn"
        elif entry.kind == "ruling" and entry.status == "upheld":
            current.state = "open"
            current.disputes = current.upheld = 0
    return found


def unresolved(entries: list[ThreadEntry]) -> list[FindingState]:
    """What a review must give a verdict on."""
    return [s for s in states(entries).values() if s.state in UNRESOLVED]


def open_ids(entries: list[ThreadEntry]) -> list[str]:
    """What an implementer must reply to."""
    return [s.id for s in states(entries).values() if s.state == "open"]


def _next_n(entries: list[ThreadEntry]) -> int:
    return entries[-1].n + 1 if entries else 1


def _entry(entries: list[ThreadEntry], now: datetime, **fields: object) -> ThreadEntry:
    return ThreadEntry.model_validate({"n": _next_n(entries), "ts": now, **fields})


def _first_by_id[T](items: list[T], key: str) -> dict[str, T]:
    kept: dict[str, T] = {}
    for item in items:
        kept.setdefault(getattr(item, key), item)
    return kept


def record_review(
    entries: list[ThreadEntry],
    output: ReviewOutput,
    *,
    by: str,
    loop: int,
    step: str,
    block_on: Collection[str],
    fresh: Collection[str] | None,
    now: datetime,
) -> list[ThreadEntry]:
    """The entries a review adds: a verdict per unresolved finding, then its new findings,
    then its comment."""
    added: list[ThreadEntry] = []

    def add(**fields: object) -> None:
        added.append(_entry([*entries, *added], now, by=by, loop=loop, step=step, **fields))

    given = _first_by_id(output.verdicts, "finding")
    for item in unresolved(entries):
        verdict = given.get(item.id)
        status, note = (
            (verdict.status, verdict.note) if verdict else ("not_addressed", "no verdict given")
        )
        add(kind="verdict", finding=item.id, status=status, text=note)
    number = max([_number(e.finding) for e in entries if e.kind == "finding"], default=0)
    for found in output.findings:
        number += 1
        blocking = found.severity in block_on and (
            fresh is None or found.file in fresh or found.severity == "high"
        )
        add(
            kind="finding",
            finding=f"F{number}",
            severity=found.severity,
            file=found.file,
            line=found.line,
            issue=found.issue,
            why=found.why,
            fix=found.fix,
            status="open" if blocking else "deferred",
        )
    if output.comment:
        add(kind="comment", text=output.comment)
    return added


def record_work(
    entries: list[ThreadEntry],
    output: WorkOutput,
    *,
    by: str,
    loop: int,
    step: str,
    now: datetime,
) -> list[ThreadEntry]:
    """The entries a work step adds: a reply per open finding it answered, then its comment."""
    added: list[ThreadEntry] = []

    def add(**fields: object) -> None:
        added.append(_entry([*entries, *added], now, by=by, loop=loop, step=step, **fields))

    replies = _first_by_id(output.replies, "finding")
    for finding_id in open_ids(entries):
        reply = replies.get(finding_id)
        if reply is not None:
            add(kind="reply", finding=finding_id, status=reply.status, text=reply.note)
    if output.comment:
        add(kind="comment", text=output.comment)
    return added


def _sorted(ids: Collection[str]) -> list[str]:
    return sorted(ids, key=_number)


def missing_verdicts(entries: list[ThreadEntry], output: ReviewOutput) -> list[str]:
    given = {v.finding for v in output.verdicts}
    return _sorted({s.id for s in unresolved(entries)} - given)


def missing_replies(entries: list[ThreadEntry], output: WorkOutput) -> list[str]:
    given = {r.finding for r in output.replies}
    return _sorted(set(open_ids(entries)) - given)


def weak_findings(output: ReviewOutput, block_on: Collection[str]) -> list[str]:
    """Blocking findings that give no reason or no real fix, as lines to send back."""
    lines = []
    for found in output.findings:
        if found.severity not in block_on or found.file == DECISIONS_FILE:
            continue
        if not found.why.strip() or len(found.fix.split()) < MIN_FIX_WORDS:
            lines.append(
                f"{found.file}:{found.line} {found.issue}: needs why and a fix of "
                f"{MIN_FIX_WORDS}+ words"
            )
    return lines


def _last(entries: list[ThreadEntry], kind: str, finding_id: str) -> str:
    texts = [e.text for e in entries if e.kind == kind and e.finding == finding_id]
    return texts[-1] if texts else ""


def dispute_gate(entries: list[ThreadEntry]) -> str | None:
    """The gate reason for the first finding the reviewer upheld twice over the implementer."""
    for item in states(entries).values():
        if item.state in UNRESOLVED and item.upheld >= 2:
            return (
                f"{item.id} disputed twice: implementer: {_last(entries, 'reply', item.id)}; "
                f"reviewer: {_last(entries, 'verdict', item.id)}"
            )
    return None


def _line(item: FindingState) -> str:
    e = item.entry
    return (
        f"- {item.id} · {e.severity} · {e.file}:{e.line} · {e.issue} · why: {e.why} · "
        f"fix: {e.fix} · {item.state}"
    )


def findings_section(entries: list[ThreadEntry]) -> str:
    return "\n".join(_line(item) for item in unresolved(entries))


def refreshed(section: str, entries: list[ThreadEntry]) -> str:
    """A ticket's `## Findings` with the thread's lines made anew from `entries`, redacted;
    lines a check or a merge wrote there stay."""
    others = [line for line in section.splitlines() if line.strip() and not LINE.match(line)]
    return redact("\n".join([*findings_section(entries).splitlines(), *others]))


def rulings(
    entries: list[ThreadEntry],
    *,
    drop: Sequence[str],
    note: str | None,
    dispute: bool,
    loop: int,
    step: str,
    now: datetime,
) -> list[ThreadEntry]:
    """The user's rulings at a gate: each dropped finding withdrawn (with the note, if any); a
    note alone upholds the finding in dispute at a dispute gate, and elsewhere is a ruling on
    no finding."""
    made: list[ThreadEntry] = []

    def add(**fields: object) -> None:
        made.append(
            _entry([*entries, *made], now, kind="ruling", by="user", loop=loop, step=step, **fields)
        )

    for finding_id in dict.fromkeys(drop):
        add(finding=finding_id, status="withdrawn", text=note or WITHDRAWN)
    if note and not drop:
        found = states(entries).values()
        disputed = [s.id for s in found if s.state in UNRESOLVED and s.upheld >= 2]
        for finding_id in disputed if dispute else []:
            add(finding=finding_id, status="upheld", text=note)
        if not (dispute and disputed):
            add(text=note)
    return made


def _said(entry: ThreadEntry) -> str:
    what = f"{entry.kind} {entry.status}".strip()
    return f"  - #{entry.n} {entry.by} {what}: {entry.text}".rstrip(": ")


def prompt_block(
    entries: list[ThreadEntry], *, since: int, role: str, ticket_id: str
) -> tuple[str, int]:
    """The thread text for a prompt and the last entry number it covers."""
    last = entries[-1].n if entries else since
    parts: list[str] = []
    open_findings = unresolved(entries)
    if open_findings:
        lines = []
        for item in open_findings:
            lines.append(_line(item))
            lines += [
                _said(e)
                for e in entries
                if e.finding == item.id and e.kind in ("reply", "verdict", "ruling")
            ]
        parts.append("Open findings\n" + "\n".join(lines))
    new = [
        e
        for e in entries
        if e.n > since
        and (
            (e.kind == "comment" and e.to in ("", role)) or e.kind in ("ruling", "reply", "verdict")
        )
    ]
    if new:
        parts.append(
            "New since your last turn (focus on these; the rest is context)\n"
            + "\n".join(_said(e) if e.finding else f"- #{e.n} {e.by}: {e.text}" for e in new)
        )
    if not parts:
        return "", since
    parts.append(f"Full history: kengash thread {ticket_id}")
    return "\n\n".join(parts), last


def history_lines(entries: list[ThreadEntry], *, open_only: bool) -> list[str]:
    """One line per entry for the CLI; `open_only` keeps entries of unresolved findings."""
    keep = {item.id for item in unresolved(entries)}
    lines = []
    for e in entries:
        if open_only and e.finding not in keep:
            continue
        head = " ".join(p for p in (e.by, e.kind, e.finding, e.status) if p)
        lines.append(f"#{e.n} {e.ts:%m-%d %H:%M} {head}: {e.text or e.issue}")
    return lines


def load(paths: StorePaths, slug: str, ticket_id: str) -> list[ThreadEntry]:
    return threads.read(paths.project(slug).thread(ticket_id))


TEXT_FIELDS = ("issue", "why", "fix", "text")


def add(paths: StorePaths, slug: str, ticket_id: str, entries: list[ThreadEntry]) -> None:
    """Append entries, secrets redacted; the caller holds the project lock."""
    if entries:
        kept = [
            e.model_copy(update={name: redact(getattr(e, name)) for name in TEXT_FIELDS})
            for e in entries
        ]
        threads.append(paths.project(slug).thread(ticket_id), kept)


def event(paths: StorePaths, slug: str, ticket: Ticket, status: str, text: str, *, by: str) -> None:
    """Append an `event` entry (spec §6.7: escalated, parked, taken or handed back) with its
    reason, at the ticket's loop and step; the caller holds the project lock."""
    entry = _entry(
        load(paths, slug, ticket.id),
        utc_now(),
        kind="event",
        by=by,
        loop=ticket.loop,
        step=ticket.step or "",
        status=status,
        text=text,
    )
    add(paths, slug, ticket.id, [entry])


def comment(
    ticket_id: str, text: str, *, to: str = "", project: str | None = None, by: str = "user"
) -> ThreadEntry:
    """Add a comment to a ticket's thread; `to` defaults to the role of its current step."""
    body = text.strip()
    if not body:
        raise UserError("comment is empty")
    paths = StorePaths.default()
    slug, path = records.locate_ticket(paths, ticket_id, project)
    with locked(paths.locks / f"{slug}.lock"):
        ticket = documents.load_ticket(path).meta
        role = settings.load(paths, slug).role_of(ticket.step) if ticket.step else None
        entries = load(paths, slug, ticket_id)
        entry = _entry(
            entries,
            utc_now(),
            kind="comment",
            by=by,
            loop=ticket.loop,
            step=ticket.step or "",
            text=body,
            to=to or role or "",
        )
        add(paths, slug, ticket_id, [entry])
        records.record(
            paths,
            f"kengash: comment on {ticket_id}",
            Event(type="thread.comment", project=slug, ticket=ticket_id, by=by, to=entry.to),
        )
    return entry
