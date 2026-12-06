"""Claim tickets and steer running ones (SP3 spec decisions 8, 18, 21, 22)."""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from kengash_ai import gitops, journal, scheduler, settings, workflow
from kengash_ai.model import (
    Doc,
    Event,
    Folder,
    Gate,
    NeedsSetup,
    ProviderStatus,
    SentBack,
    Settings,
    SlotEntry,
    ThreadEntry,
    Ticket,
    TicketState,
    UserError,
    WorkerRecord,
    utc_now,
)
from kengash_ai.ops import (
    agents,
    harvest,
    jobs,
    lifecycle,
    merging,
    prompts,
    records,
    slots,
    steps,
    thread,
    watch,
)
from kengash_ai.store import documents, runtime, storegit
from kengash_ai.store.locks import locked
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.registry import load_registry

WAITING_PATHS = steps.WAITING_PATHS
RESUMABLE = (
    "in_queue/ready",
    "in_process/failed",
    "in_process/stalled",
    "in_process/paused",
    lifecycle.SESSION,  # `kengash run` hands a ticket waiting for a session to workers
)
NO_SLOT = ("shell", "user")
SANDBOXED = (
    "kengash run cannot start workers inside a network-less codex sandbox; "
    "run it outside the sandbox"
)


@dataclass
class Started:
    id: str
    project: str
    step: str
    provider: str
    watch: str = field(default="", compare=False)  # its tab, or the command to watch it
    # the solo or lead mode the user's `run` took it from: it is `team` now (SP23 review I5)
    handed_from: str = field(default="", compare=False)


@dataclass
class RunResult:
    started: list[Started] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


@dataclass
class Approved:
    id: str
    project: str
    status: str
    watch: str = field(default="", compare=False)  # set when the approval restarted the worker


@dataclass
class Commented:
    id: str
    n: int  # the comment's (or the ruling's) place in the thread
    retried: bool = False  # the comment also approved the ticket
    approved: Approved | None = None


@dataclass
class Parked:
    id: str
    project: str
    deferred: bool


@dataclass
class Paused:
    project: str | None
    running: int


@dataclass
class Resumed:
    started: list[str]
    skipped: dict[str, str] = field(default_factory=dict)


@dataclass
class _Skip:
    reason: str
    setup: bool = False


def run_tickets(
    ids: Sequence[str],
    *,
    steps: int | None = None,
    project: str | None = None,
    by: str,
    handover: bool = True,
) -> RunResult:
    """Claim each ticket and start its worker; a ticket that cannot start says why. With
    `handover` (the user's `kengash run`) a solo or lead ticket goes to workers for good: it
    records `team`. Without it (the relay, `resume`) a step a session runs is left to one: a
    ready ticket stays ready, a paused, failed or stalled one waits at SESSION (SP23)."""
    if os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1":
        raise NeedsSetup(SANDBOXED)
    paths = StorePaths.default()
    detect = agents.detector(paths)
    result = RunResult()
    setup: str | None = None
    for ticket_id in ids:
        try:
            slug, _ = records.locate_ticket(paths, ticket_id, project)
        except UserError as exc:
            result.skipped[ticket_id] = str(exc)
            continue
        outcome = _claim(
            paths, slug, ticket_id, steps=steps, by=by, detect=detect, handover=handover
        )
        if isinstance(outcome, Started):
            result.started.append(outcome)
            continue
        result.skipped[ticket_id] = outcome.reason
        if outcome.setup and setup is None:
            setup = outcome.reason
    if result.started:
        storegit.commit_store(paths, f"kengash: run {' '.join(s.id for s in result.started)}")
    elif setup is not None:
        raise NeedsSetup(setup)
    for started in result.started:  # outside every lock: a terminal may take seconds
        started.watch = watch.open_ticket(paths, started.project, started.id)
    return result


def spawn_worker(paths: StorePaths, slug: str, ticket_id: str, steps: int | None) -> int:
    """Start the ticket's worker detached, logging to runtime/logs/<id>.log."""
    args = ["ticket", ticket_id, *(["--steps", str(steps)] if steps else []), "--project", slug]
    return jobs.spawn(paths, args, ticket_id)


RESOLVED = "the user resolved what you were blocked on"
RULE = (
    "{id} waits for your ruling on a disputed finding: --note TEXT upholds it, "
    "--drop <finding> withdraws it"
)
PARKABLE = ("loop_cap", "dispute")  # what a ticket parked in Auto mode may wait for


def approve_ticket(
    ticket_id: str,
    *,
    loops: int | None,
    tokens: int | None,
    project: str | None,
    by: str,
    note: str | None = None,
    drop: Sequence[str] = (),
) -> Approved:
    """Open an approval gate: more loops, more tokens, the approve step passed, a blocked step
    going on with the user's `note` in its next prompt (SP15 spec §3.8), or the user's ruling
    on a disputed finding. `note` and each finding in `drop` are rulings in the ticket's
    thread: `drop` withdraws a finding, a note alone at a dispute gate upholds the finding in
    dispute (SP23 spec §6.7)."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    resolved = settings.load(paths, slug)
    with locked(_lock(paths, slug)):
        doc = _load(paths, slug, ticket_id)
        ticket = doc.meta
        state = runtime.load_ticket_state(paths, ticket_id)
        approval = state.approval
        capped = ticket.status == workflow.PARKED and approval in PARKABLE  # SP22, SP23
        if (ticket.status != workflow.NEEDS_APPROVAL and not capped) or approval is None:
            raise UserError(f"{ticket_id} is not waiting for approval")
        if approval == "dispute" and note is None and not drop:
            raise UserError(RULE.format(id=ticket_id))
        if note is not None and approval not in ("blocked", "dispute"):
            raise UserError("--note answers a blocked ticket or a disputed finding")
        said = records.one_line(note, "note") if note is not None else None
        entries = _rule(paths, slug, doc, approval, said, drop)
        answer: str | None = None
        if approval == "blocked":
            answer = said if said is not None else RESOLVED
            state.sent_back = SentBack(step="user", summary=answer)
            line = prompts.sent_back_line(state.sent_back, check=False)
            # the Handoff keeps the answer for every later step, not only the next one
            handoff = doc.sections.get("Handoff", "").rstrip("\n")
            doc.sections["Handoff"] = f"{handoff}\n{line}" if handoff else line
        progress = lifecycle.progress_for(resolved, ticket, state)
        if approval == "dispute":
            answer = said
            routed, upheld = _ruled(resolved, progress, entries)
            if said is not None and upheld:  # the next editing step reads the user's answer
                state.sent_back = SentBack(step="user", summary=said)
        else:
            routed = workflow.approve(resolved, progress, approval, loops=loops, tokens=tokens)
        lifecycle.apply_progress(resolved, doc, state, routed.progress)
        state.approval = None
        decision = routed.decision
        before = ticket.status
        events: list[Event] = []
        restart = isinstance(decision, workflow.Run)
        if isinstance(decision, workflow.Run):
            ticket.mode = lifecycle.mode_of(resolved, ticket)  # its re-claim after a park (SP23)
            fresh = decision.fresh  # a solo escalation round runs on a worker (SP23)
            state.worker_round = fresh and lifecycle.worker_round(resolved, ticket, decision.step)
            if decision.fresh:  # a ruling that leaves the ticket at its cap escalates
                ticket.sessions.pop(resolved.role_of(decision.step) or "", None)
                if resolved.kind_of(decision.step) == "edit":
                    state.prior_attempts = ticket.loop - 1
            ticket.status = lifecycle.step_status(resolved, decision.step)
            if path_clash(paths, slug, resolved, ticket, decision.step) is not None:
                ticket.status = WAITING_PATHS  # its job takes the paths when free (SP16)
        elif isinstance(decision, workflow.Halt):
            ticket.status = decision.status
            state.approval = decision.approval
            events.append(lifecycle.status_event(slug, ticket, before, decision.reason))
        else:  # merge.mode auto: kengash merges below; no gate unless that cannot finish
            ticket.status = workflow.AWAITING_MERGE
            event = lifecycle.status_event(
                slug, ticket, before, merging.MERGING, kind=merging.MERGING_EVENT
            )
            events.append(event)
        ticket.updated = utc_now()
        documents.save_ticket(paths.project(slug), doc)
        runtime.save_ticket_state(paths, ticket_id, state)
        approved = _event(
            "ticket.approved",
            slug,
            ticket,
            approval=approval,
            loops=loops,
            tokens=tokens,
            note=answer,
            dropped=list(dict.fromkeys(drop)),
            status=ticket.status,
            by=by,
        )
        if restart:
            start_worker(paths, slug, ticket, steps=None)
        records.record(paths, f"kengash: approve {ticket_id}", approved, *events)
    if note is not None and answer is not None:
        harvest.submit(paths, f"ticket {ticket_id} answer", slug, f"USER: {answer}", answer)
    if isinstance(decision, workflow.Merge):
        return Approved(ticket_id, slug, merging.merge_if_clean(paths, slug, ticket_id, by=by))
    shown = watch.open_ticket(paths, slug, ticket_id) if restart else ""
    return Approved(ticket_id, slug, ticket.status, shown)


def _rule(
    paths: StorePaths,
    slug: str,
    doc: Doc[Ticket],
    approval: str,
    note: str | None,
    drop: Sequence[str],
) -> list[ThreadEntry]:
    """Write the user's rulings to the ticket's thread and refresh its `## Findings`; the
    thread afterwards. A finding the thread does not hold, or a dispute the rulings leave
    open, is refused before anything is written (the caller holds the project lock)."""
    ticket = doc.meta
    entries = thread.load(paths, slug, ticket.id)
    unknown = [found for found in drop if found not in thread.states(entries)]
    if unknown:
        raise UserError(f"{ticket.id} has no finding {', '.join(unknown)}")
    made = thread.rulings(
        entries,
        drop=drop,
        note=note,
        dispute=approval == "dispute",
        loop=ticket.loop,
        step=ticket.step or "",
        now=utc_now(),
    )
    everything = [*entries, *made]
    still = thread.dispute_gate(everything) if approval == "dispute" else None
    if still is not None:
        found = still.split(" ", 1)[0]
        raise UserError(f"{found} is still disputed: --drop {found} withdraws it")
    if made:
        thread.add(paths, slug, ticket.id, made)
        doc.sections["Findings"] = thread.refreshed(doc.sections.get("Findings", ""), everything)
    return everything


def _ruled(
    resolved: Settings, progress: workflow.Progress, entries: list[ThreadEntry]
) -> tuple[workflow.Routed, bool]:
    """The disputed review's outcome once the user ruled, and whether a finding stays open:
    then it fails (back to its `on_fail` step), else it passes."""
    open_now = [item for item in thread.states(entries).values() if item.state == "open"]
    fingerprints = tuple(workflow.fingerprint(i.entry.file, i.entry.issue) for i in open_now)
    outcome = workflow.Outcome("fail" if open_now else "pass", fingerprints)
    return workflow.after(resolved, progress, outcome), bool(open_now)


def comment_ticket(
    ticket_id: str,
    text: str,
    *,
    to: str = "",
    retry: bool = False,
    project: str | None,
    by: str,
) -> Commented:
    """Comment on a ticket's thread. With `retry` on a ticket at a dispute gate the comment is
    the user's ruling; on any other parked or `needs_approval` ticket that waits for an
    approval it adds the comment and approves; elsewhere it only adds the comment (SP23)."""
    paths = StorePaths.default()
    slug, path = records.locate_ticket(paths, ticket_id, project)
    status = documents.load_ticket(path).meta.status
    approval = runtime.load_ticket_state(paths, ticket_id).approval
    waiting = status in (workflow.NEEDS_APPROVAL, workflow.PARKED) and approval is not None
    if not (retry and waiting):
        return Commented(ticket_id, thread.comment(ticket_id, text, to=to, project=slug, by=by).n)
    if approval == "dispute":
        said = " ".join(text.split())  # a ruling is one line
        approved = approve_ticket(
            ticket_id, loops=None, tokens=None, project=slug, by=by, note=said
        )
    else:
        entry = thread.comment(ticket_id, text, to=to, project=slug, by=by)
        approved = approve_ticket(ticket_id, loops=None, tokens=None, project=slug, by=by)
        return Commented(ticket_id, entry.n, True, approved)
    return Commented(ticket_id, len(thread.load(paths, slug, ticket_id)), True, approved)


def park_ticket(ticket_id: str, why: str, *, project: str | None, by: str) -> Parked:
    """Park a ticket now, or after its running step."""
    reason = records.one_line(why, "why")
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    with locked(_lock(paths, slug)):
        if _live(paths, ticket_id):
            runtime.set_park(paths, ticket_id, on=True)
            return Parked(ticket_id, slug, deferred=True)
        doc = _load(paths, slug, ticket_id)
        ticket = doc.meta
        if ticket.folder is Folder.done:
            raise UserError(f"{ticket_id} is {ticket.status}; only open tickets park")
        before = ticket.status
        lifecycle.park(ticket)
        ticket.updated = utc_now()
        documents.save_ticket(paths.project(slug), doc)
        slots.drop_hold(paths, ticket_id)  # a session holding it lets it go (ruling R25)
        slots.release(paths, ticket_id)
        thread.event(paths, slug, ticket, "parked", reason, by=by)
        event = lifecycle.status_event(slug, ticket, before, reason, by=by)
        records.record(paths, f"kengash: park {ticket_id}", event)
    return Parked(ticket_id, slug, deferred=False)


def stop_ticket(ticket_id: str, *, project: str | None, by: str) -> str:
    """Kill the ticket's worker now, then mark the ticket failed "stopped"."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    if not jobs.end(paths, ticket_id):
        raise UserError(f"{ticket_id} has no running worker")
    return steps.fail_ticket(paths, slug, ticket_id, "stopped", kind="ticket.stopped")


def pause(project: str | None, *, by: str) -> Paused:
    """Start nothing new in scope; running workers finish their step, then pause."""
    paths = StorePaths.default()
    scope = records.scope(paths, project)
    runtime.set_pause(paths, project, on=True)
    running = sum(
        1
        for record in runtime.load_workers(paths)
        if record.project in scope and _live(paths, record.id)
    )
    return Paused(project, running)


def resume(project: str | None, *, by: str) -> Resumed:
    """Clear the pause (every pause when `project` is None) and restart paused tickets."""
    paths = StorePaths.default()
    scope = records.scope(paths, project)
    runtime.set_pause(paths, project, on=False)
    if project is None:
        for slug in load_registry(paths).projects:
            runtime.set_pause(paths, slug, on=False)
    paused = [
        doc.meta.id
        for slug in scope
        for doc in records.project_tickets(paths, slug).values()
        if doc.meta.status == "in_process/paused"
    ]
    if not paused:
        return Resumed([])
    # a resume restarts workers; it hands no solo or lead ticket to them (SP23)
    result = run_tickets(sorted(paused), project=project, by=by, handover=False)
    return Resumed([started.id for started in result.started], result.skipped)


def path_clash(
    paths: StorePaths, slug: str, resolved: Settings, ticket: Ticket, step: str
) -> str | None:
    """The path holder a ticket starting at `step` would overlap: only a start in the editing
    phase checks paths, and only against holders (SP16 spec §3.7)."""
    hitl = ticket.gate is Gate.hitl
    if not workflow.edit_phase(resolved, ticket.workflow, step, hitl=hitl):
        return None
    for other in records.project_tickets(paths, slug).values():
        meta = other.meta
        holder = meta.id != ticket.id and lifecycle.holds_paths(resolved, meta)
        if holder and scheduler.clash(
            meta.touches, ticket.touches, lifecycle.path_policy(resolved)
        ):
            return meta.id
    return None


def _claim(
    paths: StorePaths,
    slug: str,
    ticket_id: str,
    *,
    steps: int | None,
    by: str,
    detect: Callable[[str], ProviderStatus],
    handover: bool = True,
) -> Started | _Skip:
    """Check the ticket against SP3 spec §7 under the locks, then claim it. Its first claim
    records the scope's mode on it (SP23 spec §6.1)."""
    entry = load_registry(paths).projects[slug]
    with locked(_lock(paths, slug)):
        doc = _load(paths, slug, ticket_id)
        ticket = doc.meta
        if _live(paths, ticket_id):
            return _Skip("already running")
        if ticket.status not in RESUMABLE:
            return _Skip(f"status {ticket.status}")
        hold = runtime.load_hold(paths, ticket_id)
        if hold is not None and lifecycle.pid_alive(hold.pid):
            return _Skip(f"held by {hold.agent} pid {hold.pid}")
        if runtime.pause_state(paths).covers(slug):
            return _Skip("paused")
        resolved = settings.load(paths, slug)
        if ticket.workflow not in resolved.workflows:
            return _Skip(f"settings have no workflow {ticket.workflow!r}")
        state = runtime.load_ticket_state(paths, ticket_id)
        if ticket.status == workflow.STALLED:
            # resuming a stalled ticket restarts its stall counting (SP3 spec decision 34)
            state.streaks, state.plan_rounds = {}, 0
        decision = workflow.before(resolved, lifecycle.progress_for(resolved, ticket, state))
        if isinstance(decision.decision, workflow.Run):
            step = decision.decision.step
        elif (
            isinstance(decision.decision, workflow.Halt)
            and decision.decision.approval == "approve_step"
        ):
            step = "approve"
        else:
            halt = decision.decision
            return _Skip(halt.reason if isinstance(halt, workflow.Halt) else "every step passed")
        clash = path_clash(paths, slug, resolved, ticket, step)
        # a session runs the step, unless it is a solo escalation round (SP23 spec §6.4)
        session = lifecycle.session_step(resolved, ticket, step) and not state.worker_round
        if session and not handover:
            return _for_session(paths, slug, doc, state, resolved, step, clash, by=by)
        if clash is not None and ticket.folder is not Folder.in_process:
            return _Skip(f"touches overlap {clash}")  # stays ready; `next` lists it again
        role = resolved.role_of(step)
        provider = "user"
        if role is not None:
            try:
                provider = agents.pick(
                    resolved, role, detect, importance=ticket.importance.value
                ).provider
            except NeedsSetup as exc:
                return _Skip(str(exc), setup=True)
        if provider not in NO_SLOT:
            slot = SlotEntry(provider=provider, project=slug, ticket=ticket_id, step=step, pid=0)
            if not slots.reserve(paths, slot):
                return _Skip(f"no free {provider} slot")
        branch = f"kg/{ticket_id}"
        try:
            with locked(paths.locks / f"repo-{slug}.lock"):
                gitops.ensure_worktree(
                    entry.path, paths.worktree(slug, ticket_id), branch, entry.base
                )
        except UserError as exc:
            slots.release(paths, ticket_id)
            return _Skip(str(exc))
        before = ticket.status
        # the user's `kengash run` hands a solo or lead ticket to workers for good (SP23)
        was = lifecycle.mode_of(resolved, ticket)
        ticket.mode = "team" if handover else was
        if hold is not None:  # its holder is gone: the ticket is the worker's now
            runtime.drop_hold(paths, ticket_id)
        ticket.branch = branch
        ticket.step = step
        ticket.status = lifecycle.step_status(resolved, step)
        if clash is not None:  # a paused, failed or stalled editor waits in its job (SP16)
            ticket.status = WAITING_PATHS
        events = [_event("ticket.claimed", slug, ticket, step=step, provider=provider, by=by)]
        events[0] = events[0].model_copy(update={"from": before})
        if step == "approve":  # the user's step: no worker until `kengash approve`
            ticket.status = workflow.NEEDS_APPROVAL
            state.approval = "approve_step"
            reason = "waiting for the user's approval"
            events.append(lifecycle.status_event(slug, ticket, before, reason))
        ticket.updated = utc_now()
        documents.save_ticket(paths.project(slug), doc)
        runtime.save_ticket_state(paths, ticket_id, state)
        if step != "approve":
            start_worker(paths, slug, ticket, steps=steps)
        with locked(paths.locks / "claims.lock"):
            claims = runtime.load_claims(paths)
            claims.last[slug] = utc_now()
            runtime.save_claims(paths, claims)
        for event in events:
            journal.append(paths, event)
    handed = was if handover and was != "team" else ""
    return Started(ticket_id, slug, step, provider, handed_from=handed)


def _for_session(
    paths: StorePaths,
    slug: str,
    doc: Doc[Ticket],
    state: TicketState,
    resolved: Settings,
    step: str,
    clash: str | None,
    *,
    by: str,
) -> _Skip:
    """A ticket whose next step a session runs, met without `handover` (the caller holds the
    project lock): a ready one stays for `kengash take`; a paused, failed or stalled one waits
    at SESSION with its step and paths, where `next` lists it to resume (SP23)."""
    ticket = doc.meta
    if ticket.folder is not Folder.in_process:
        return _Skip(f"needs a session: kengash take {ticket.id}")
    wait = lifecycle.SESSION_WAIT.format(id=ticket.id)
    if ticket.status == lifecycle.SESSION:
        return _Skip(wait)
    if clash is not None:  # it would hold paths another ticket holds
        return _Skip(f"touches overlap {clash}")
    before = ticket.status
    ticket.mode = lifecycle.mode_of(resolved, ticket)
    ticket.step = step
    ticket.status = lifecycle.SESSION
    ticket.updated = utc_now()
    documents.save_ticket(paths.project(slug), doc)
    runtime.save_ticket_state(paths, ticket.id, state)
    event = lifecycle.status_event(slug, ticket, before, wait, by=by)
    records.record(paths, f"kengash: {ticket.id} waits for a session", event)
    return _Skip(wait)


def start_worker(paths: StorePaths, slug: str, ticket: Ticket, *, steps: int | None = None) -> None:
    """Spawn the ticket's worker and record it (the caller holds the project lock)."""
    pid = spawn_worker(paths, slug, ticket.id, steps)
    runtime.save_worker(paths, WorkerRecord(id=ticket.id, project=slug, pid=pid, step=ticket.step))


def _live(paths: StorePaths, ticket_id: str) -> bool:
    """A worker record whose process runs and whose heartbeat is fresh."""
    record = runtime.load_worker(paths, ticket_id)
    if record is None:
        return False
    fresh = (utc_now() - record.heartbeat).total_seconds() < lifecycle.DEAD_AFTER_S
    return fresh and lifecycle.pid_alive(record.pid)


def _event(kind: str, slug: str, ticket: Ticket, **fields: object) -> Event:
    data: dict[str, object] = {"type": kind, "project": slug, "ticket": ticket.id, **fields}
    return Event.model_validate(data)


def _lock(paths: StorePaths, slug: str) -> Path:
    return paths.locks / f"{slug}.lock"


def _load(paths: StorePaths, slug: str, ticket_id: str) -> Doc[Ticket]:
    path = documents.find_ticket(paths.project(slug), ticket_id)
    if path is None:
        raise UserError(f"unknown ticket: {ticket_id}")
    return documents.load_ticket(path)
