"""The step loop of a ticket job (SP3 spec §5; system spec §7.1).

A job runs steps until a gate, the end, a pause or park request, or its step budget.
Ticket and state writes happen under the project lock; CLI calls happen outside it.
"""

import contextlib
import os
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from kengash_ai import adapters, gitops, journal, memory, scheduler, settings, workflow
from kengash_ai.adapters.base import MAX_PROMPT_BYTES
from kengash_ai.model import (
    Checked,
    Doc,
    Event,
    Finding,
    Folder,
    Gate,
    KengashError,
    NeedsSetup,
    PlanOutput,
    ProviderOptions,
    ProviderStatus,
    ReviewOutput,
    Running,
    SentBack,
    SessionRef,
    Settings,
    SlotEntry,
    StepOutput,
    StepRequest,
    StepResult,
    Ticket,
    TicketState,
    Usage,
    UserError,
    WorkOutput,
    utc_now,
)
from kengash_ai.ops import (
    agents,
    calls,
    checks,
    context,
    lifecycle,
    merging,
    prompts,
    records,
    slots,
    thread,
    tickets,
)
from kengash_ai.ops.workspace import GATES
from kengash_ai.store import documents, runtime
from kengash_ai.store.locks import locked
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.redact import redact
from kengash_ai.store.registry import load_registry

SLOT_POLL_S = 5
OVERLAP_SHOWN = 20
PATH_POLL_S = 5  # a job waiting for another ticket's paths looks again this often (SP16)
WAITING_PATHS = "in_process/waiting_paths"
MERGING = merging.MERGING
MERGING_EVENT = merging.MERGING_EVENT
PARKED_EVENT = merging.PARKED_EVENT  # parked at a cap: a gate, unlike `kengash park` (SP22)
QUOTA_WAIT_S = 900
PROMPT_MARGIN = 2048  # room the CLI's own additions to the prompt may take
CRASH_WAIT_S = 20  # a passing CLI fault gets this long before its one retry (SP17)
FALLBACK_ON = ("rate_limit", "network", "crash", "stuck", "timeout", "model")
sleep = time.sleep


@dataclass
class JobEnd:
    status: str
    reason: str


@dataclass
class Job:
    paths: StorePaths
    slug: str
    ticket_id: str
    repo: Path
    base: str
    detect: Callable[[str], ProviderStatus]
    merge_pending: bool = False  # every step passed under merge.mode: auto
    parked: bool = False  # the last step parked the ticket at its cap (SP22)
    split: bool = False  # the last step added tickets that may start now (SP17 spec §3.6)
    on_new_tickets: Callable[[], object] | None = None

    @property
    def worktree(self) -> Path:
        return self.paths.worktree(self.slug, self.ticket_id)


@dataclass
class Ready:
    """A step that passed its checks and is about to run."""

    doc: Doc[Ticket]
    state: TicketState
    resolved: Settings
    step: str
    # the thread's `since` and the escalation's prior attempts the step's first prompt used,
    # so a retried or fallback prompt shows the same (SP23)
    talked: tuple[int, int] | None = None


@dataclass
class Ran:
    """A step's successful CLI call, the request that made it, and what it committed."""

    pick: agents.Pick
    request: StepRequest
    result: StepResult
    usage: Usage
    loop: int
    commit: str | None = None
    files: list[gitops.FileChange] | None = None
    checked: str | None = None  # the summary of in-step checks whose last run passed (SP15)
    hook_repaired: bool = False  # a commit-hook repair turn changed files after the checks
    steered: int = 0  # corrections this step needed (SP17 spec §3.1)
    by: str = "worker"  # or `session`: a conductor's session ran it (SP23)


def run_job(
    ticket_id: str,
    *,
    project: str | None = None,
    steps: int | None = None,
    on_new_tickets: Callable[[], object] | None = None,
) -> JobEnd:
    """Run the ticket's steps until a gate, the end, a flag, or `steps` steps; a split calls
    `on_new_tickets`, so a part that can start need not wait for this job's end."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    job = job_for(paths, slug, ticket_id)
    job.on_new_tickets = on_new_tickets
    _recover(job)
    done = 0
    while True:
        began = begin(job, budget_left=steps is None or done < steps)
        if isinstance(began, _WaitPaths):
            runtime.beat(paths, ticket_id)
            sleep(PATH_POLL_S)
            continue
        if isinstance(began, JobEnd):
            return merge_now(job, began)
        ended = _step(job, began)
        done += 1
        if job.split:
            job.split = False
            if job.on_new_tickets is not None:
                job.on_new_tickets()
        if ended is not None:
            return merge_now(job, ended)


def job_for(paths: StorePaths, slug: str, ticket_id: str) -> Job:
    """The job of one ticket of a registered project."""
    entry = load_registry(paths).projects[slug]
    return Job(paths, slug, ticket_id, entry.path, entry.base, agents.detector(paths))


def merge_now(job: Job, end: JobEnd) -> JobEnd:
    """After the lock is released: merge a ticket whose last step passed under `auto`."""
    if not job.merge_pending:
        return end
    status = merging.merge_if_clean(job.paths, job.slug, job.ticket_id, by="kengash")
    return JobEnd(status, "merged" if status == "done/merged" else end.reason)


def fail_job(ticket_id: str, *, project: str | None, reason: str) -> str:
    """Fail a ticket whose worker hit an unexpected error."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    return fail_ticket(paths, slug, ticket_id, reason)


def fail_ticket(
    paths: StorePaths,
    slug: str,
    ticket_id: str,
    reason: str,
    *,
    kind: str | None = None,
    tokens: int = 0,
) -> str:
    """Mark a running ticket failed, adding `tokens` its failed calls used, and drop a
    session's hold on it; a ticket at a gate, waiting for a session or outside in_process
    keeps its status. Returns the ticket's status afterwards."""
    with locked(project_lock(paths, slug)):
        doc = _load(paths, slug, ticket_id)
        ticket = doc.meta
        waits = ticket.sub_status in GATES or ticket.status == lifecycle.SESSION
        if ticket.folder is not Folder.in_process or waits:
            return ticket.status
        ticket.tokens += tokens
        event = _set_status(paths, slug, doc, "in_process/failed", reason, kind=kind)
        slots.release(paths, ticket_id)
        records.record(paths, f"kengash: {ticket_id} failed", event)
        return ticket.status


@dataclass(frozen=True)
class _WaitPaths:
    """The next step edits, and another ticket holds overlapping paths (SP16 spec §3.8)."""

    holder: str


def begin(job: Job, *, budget_left: bool) -> Ready | JobEnd | _WaitPaths:
    """Under the project lock: honour flags and caps, then pick the step to run."""
    paths = job.paths
    with locked(project_lock(paths, job.slug)):
        doc = _load(paths, job.slug, job.ticket_id)
        ticket = doc.meta
        idle = ticket.sub_status in (*GATES, "paused") or ticket.status == lifecycle.SESSION
        if ticket.folder is not Folder.in_process or idle:  # SESSION: a session's to take
            return JobEnd(ticket.status, "not running")
        resolved = settings.load(paths, job.slug)
        if ticket.mode is None:  # running with no mode: claimed before SP23, so it stays team
            ticket.mode = "team"
        if runtime.park_requested(paths, job.ticket_id):
            runtime.set_park(paths, job.ticket_id, on=False)
            return _halt(job, doc, workflow.PARKED, "parked on request")
        if runtime.pause_state(paths).covers(job.slug):
            return _halt(job, doc, "in_process/paused", "paused")
        if not budget_left:
            return _halt(job, doc, "in_process/paused", "step budget spent")
        state = runtime.load_ticket_state(paths, job.ticket_id)
        routed = workflow.before(resolved, lifecycle.progress_for(resolved, ticket, state))
        lifecycle.apply_progress(resolved, doc, state, routed.progress)
        decision = routed.decision
        if isinstance(decision, workflow.Halt):
            state.approval = decision.approval
            runtime.save_ticket_state(paths, job.ticket_id, state)
            return _halt(job, doc, decision.status, decision.reason)
        if isinstance(decision, workflow.Merge):
            runtime.save_ticket_state(paths, job.ticket_id, state)
            job.merge_pending = True
            return _halt(job, doc, workflow.AWAITING_MERGE, MERGING, kind=MERGING_EVENT)
        if ticket.status == WAITING_PATHS:
            holder = _holder(paths, job.slug, resolved, ticket)
            if holder is not None:
                if state.waiting_on != holder:  # journaled once per holder
                    state.waiting_on = holder
                    runtime.save_ticket_state(paths, job.ticket_id, state)
                    _journal(
                        job,
                        "ticket.waiting",
                        step=decision.step,
                        holder=holder,
                        reason=f"touches overlap {holder}",
                    )
                return _WaitPaths(holder)
            state.waiting_on = ""
        # a session takes the step (SP23 spec §6.3), unless it is a solo escalation round
        if lifecycle.session_step(resolved, ticket, decision.step) and not state.worker_round:
            runtime.save_ticket_state(paths, job.ticket_id, state)
            wait = lifecycle.SESSION_WAIT.format(id=job.ticket_id)
            return _halt(job, doc, lifecycle.SESSION, wait)
        ticket.status = lifecycle.step_status(resolved, decision.step)
        ticket.updated = utc_now()
        documents.save_ticket(paths.project(job.slug), doc)
        runtime.save_ticket_state(paths, job.ticket_id, state)
        runtime.set_worker_step(paths, job.ticket_id, decision.step)
        return Ready(doc, state, resolved, decision.step)


def _split(
    job: Job, resolved: Settings, doc: Doc[Ticket], state: TicketState, output: PlanOutput
) -> tuple[str, list[Event]]:
    """A planner's `parts` applied (SP17 spec §3.6): the Log note and the new tickets' events.
    A refused split leaves the ticket whole, and says why."""
    if not output.parts:
        return "", []
    problem = (
        "this ticket has already split"
        if state.split
        else tickets.split_problem(doc.meta, doc.sections, output.parts, resolved)
    )
    if problem:
        return f"split refused: {problem}", []
    created = tickets.split(job.paths, job.slug, doc, output.parts, by="kengash")
    state.split = job.split = True
    return f"split into {len(output.parts)} parts", created


def _narrow(resolved: Settings, ticket: Ticket, step: str, files: list[str]) -> int:
    """Narrow the ticket's touches to a planning step's files; the new count, or 0 when the
    touches stay (SP16 spec §3.12)."""
    hitl = ticket.gate is Gate.hitl
    paths = prompts.narrowed(files)
    if paths is None or workflow.edit_phase(resolved, ticket.workflow, step, hitl=hitl):
        return 0
    ticket.touches = paths
    return len(paths)


def _claim_edits(job: Job, resolved: Settings, ticket: Ticket) -> tuple[int, str | None]:
    """Files the branch changed outside the ticket's claim join it, so later tickets wait for
    them (SP18 spec §3.7): how many, and a ticket that now overlaps. A claim on the whole repo
    holds them already."""
    if not ticket.touches:
        return 0, None
    policy = lifecycle.path_policy(resolved)
    try:
        changed = gitops.branch_files(job.worktree, job.base)
    except gitops.GitError:
        return 0, None
    extra = [name for name in changed if scheduler.needs_claim(name, ticket.touches, policy)]
    if not extra:
        return 0, None
    ticket.touches = [*ticket.touches, *extra]
    holder = _holder(job.paths, job.slug, resolved, ticket)
    if holder is not None:
        _journal(job, "ticket.overlap", holder=holder, files=extra[:OVERLAP_SHOWN])
    return len(extra), holder


def catch_up(job: Job) -> None:
    """Start an edit from the newest base when the branch has no work yet (SP16 spec §3.11);
    a git error leaves the worktree as it is."""
    with locked(job.paths.locks / f"repo-{job.slug}.lock"), contextlib.suppress(gitops.GitError):
        gitops.catch_up(job.worktree, job.base)


def _freshen(job: Job) -> None:
    """Rebase a branch whose base moved, so review sees current code (SP19 spec §3.4). A
    conflict changes nothing here: the merge settles it."""
    with locked(job.paths.locks / f"repo-{job.slug}.lock"), contextlib.suppress(gitops.GitError):
        if gitops.contains(job.worktree, job.base, "HEAD") or gitops.changed_files(job.worktree):
            return
        if not gitops.rebase(job.worktree, job.base):
            _journal(job, "ticket.rebased", base=job.base)


def _holder(paths: StorePaths, slug: str, resolved: Settings, ticket: Ticket) -> str | None:
    """Another ticket of the project that holds paths overlapping this one's, if any."""
    for other in records.project_tickets(paths, slug).values():
        meta = other.meta
        if meta.id == ticket.id or not lifecycle.holds_paths(resolved, meta):
            continue
        if scheduler.clash(meta.touches, ticket.touches, lifecycle.path_policy(resolved)):
            return meta.id
    return None


def _step(job: Job, ready: Ready) -> JobEnd | None:
    """Run one step's CLI call, commit its edits, then write and route its result."""
    role = ready.resolved.role_of(ready.step)
    if role is None:  # the approve step halts in begin, so only a broken workflow lands here
        return _fail(job, f"step {ready.step} has no role")
    try:
        pick = agents.pick(
            ready.resolved,
            role,
            job.detect,
            importance=ready.doc.meta.importance.value,
            loop=ready.doc.meta.loop,
        )
    except NeedsSetup as exc:
        return _fail(job, str(exc))
    if pick.provider != "shell":
        _take_slot(job, ready, pick)
    if ready.resolved.kind_of(ready.step) == "edit":
        catch_up(job)
    elif ready.resolved.kind_of(ready.step) == "review" and ready.step != "review_plan":
        _freshen(job)
    ran = _call(job, ready, pick)
    if isinstance(ran, JobEnd):
        return ran
    if ready.resolved.kind_of(ready.step) == "edit":
        _verify(job, ready, ran)
        committed = commit_step(job, ready, ran)
        if isinstance(committed, JobEnd):
            return committed
        _remember_checks(job, ready, ran)
    return finish_step(job, ready, ran)


def _take_slot(job: Job, ready: Ready, pick: agents.Pick) -> None:
    entry = SlotEntry(
        provider=pick.provider,
        project=job.slug,
        ticket=job.ticket_id,
        step=ready.step,
        pid=os.getpid(),
    )
    if slots.acquire(job.paths, entry):
        return
    _update(job, ready.step, lambda doc, state: _status(doc, "in_process/waiting_slot"))
    while not slots.acquire(job.paths, entry):
        runtime.beat(job.paths, job.ticket_id)
        sleep(SLOT_POLL_S)
    step_status = lifecycle.step_status(ready.resolved, ready.step)
    _update(job, ready.step, lambda doc, state: _status(doc, step_status))


def _call(job: Job, ready: Ready, pick: agents.Pick) -> Ran | JobEnd:
    """Run the step's CLI: a stuck call is corrected (SP17), a timeout resumed with a
    correction once, schema errors and denied actions get one repair turn, a network error
    one resumed turn, a crash one retry; what stays broken falls back (or a rate limit waits
    for the quota), other errors fail the ticket, keeping the session the CLI opened (SP3
    spec §5 item 5; SP12 spec §3.4, §3.5; SP17 spec §3.1, §3.3)."""
    request = _prepare(job, ready, pick)
    reused = _reused(job, ready, pick)
    if reused is not None:
        return Ran(pick, request, reused, Usage(), ready.doc.meta.loop)
    usage = Usage()
    tried = {pick.cli}
    timed_out = repaired = unblocked = reconnected = crashed = False
    steered = corrected = 0
    asked: Ran | None = None  # a valid reply sent back once to answer the thread (SP23)
    rewrite = False  # that turn also rewrites weak findings, so its findings replace the first's
    while True:
        with checks.turn(job.paths, ready.resolved) if pick.provider == "shell" else nullcontext():
            result = adapters.get(pick.provider, runtime=job.paths.runtime).run(request)
        usage = calls.plus(usage, result.usage)
        error = result.error
        if asked is not None:
            return _answered(asked, request, result, usage, findings=not rewrite)
        if error is None:
            ran = Ran(pick, request, result, usage, ready.doc.meta.loop, steered=corrected)
            unanswered, rewrite = _unanswered(job, ready, result)
            if not unanswered:
                return ran
            asked = ran
            request = _repair(job, request, result, unanswered)
            continue
        if error == "stuck" and steered < ready.resolved.steering.turns and result.session_id:
            steered += 1
            corrected += 1
            request = _steer(job, ready, request, result)
            continue
        if error == "timeout" and not timed_out:
            timed_out = True
            request = _after_timeout(job, ready, request, result)
            continue
        if error == "schema" and not repaired:
            repaired = True
            request = _repair(job, request, result, result.detail)
            continue
        problem = calls.denied(result)
        if problem is not None and not unblocked:
            unblocked = True
            request = _repair(job, request, result, problem)
            continue
        if error == "network" and not reconnected:
            reconnected = True
            request = _resume(job, request, result, prompts.NETWORK_PROMPT)
            continue
        if error == "crash" and not crashed:
            crashed = True
            sleep(CRASH_WAIT_S)
            request = _resume(job, request, result, prompts.NETWORK_PROMPT)
            continue
        if error in FALLBACK_ON:
            fallback = _fallback(job, ready, pick, tried)
            if fallback is not None:
                pick = fallback
                tried.add(pick.cli)
                slots.release(job.paths, job.ticket_id)
                _take_slot(job, ready, pick)
                request = _prepare(job, ready, pick, fresh=True)
                reconnected = timed_out = crashed = False
                steered = 0
                continue
        if error == "rate_limit":
            _wait_quota(job, ready, result)
            request = _again(job, request, result)
            continue
        return _call_failed(job, ready, pick, request, result, usage)


def _call_failed(
    job: Job,
    ready: Ready,
    pick: agents.Pick,
    request: StepRequest,
    result: StepResult,
    usage: Usage,
) -> JobEnd:
    """Fail the ticket over a failed CLI call: keep the session it opened (else forget one
    that never started) and name the work left in the worktree (SP12 §3.5)."""
    if _never_started(request, result):
        _forget_session(job, ready.step, pick.role, str(request.session_id))
    elif result.session_id or request.resume:  # a retry that died early keeps the first's
        _keep_session(job, ready.step, pick, result.session_id or str(request.session_id))
    reason = calls.failure(
        pick.provider, request, result, worktree=job.worktree, changed=_changed(job, ready)
    )
    return _fail(job, reason, usage)


def _unanswered(job: Job, ready: Ready, result: StepResult) -> tuple[str, bool]:
    """What a valid reply leaves unanswered (SP23 spec §6.7): open findings a review gave no
    verdict on, blocking findings with no why or no real fix, or open findings an editing
    step did not reply to (one it is blocked on waits for the user); "" when nothing. The
    flag says the answer turn rewrites findings."""
    kind, output = ready.resolved.kind_of(ready.step), result.output
    problems: list[str] = []
    weak: list[str] = []
    if kind == "review" and isinstance(output, ReviewOutput):
        entries = thread.load(job.paths, job.slug, job.ticket_id)
        missing = thread.missing_verdicts(entries, output)
        if missing:
            problems.append(prompts.answer_prompt(missing))
        kept = output.model_copy(update={"findings": _kept(job, ready.step, output.findings)})
        weak = thread.weak_findings(kept, ready.resolved.review.block_on)
        if weak:
            problems.append(prompts.weak_prompt(weak))
    elif (
        kind == "edit"
        and isinstance(output, WorkOutput)
        and not prompts.blocked_line(output.handoff)
    ):
        entries = thread.load(job.paths, job.slug, job.ticket_id)
        missing = thread.missing_replies(entries, output)
        if missing:
            problems.append(prompts.answer_prompt(missing))
    if not problems:
        return "", False
    return "\n".join([*problems, prompts.WHOLE_REPLY]), bool(weak)


def _answered(
    asked: Ran, request: StepRequest, result: StepResult, usage: Usage, *, findings: bool
) -> Ran:
    """The reply to the answer turn, keeping what the first reply said and this one left out
    (its findings too unless this turn rewrote them), or, when the turn failed, the first."""
    session = result.session_id or asked.result.session_id
    if result.error is None:
        output = _carried(asked.result.output, result.output, findings=findings)
        done = result.model_copy(update={"session_id": session, "output": output})
        return Ran(asked.pick, request, done, usage, asked.loop, steered=asked.steered)
    totals = result.total_usage or asked.result.total_usage
    asked.result = asked.result.model_copy(update={"session_id": session, "total_usage": totals})
    asked.usage = usage
    return asked


def _carried(
    before: StepOutput | None, after: StepOutput | None, *, findings: bool = False
) -> StepOutput | None:
    """A later reply of the same step (an answer or fix turn), keeping what the earlier reply
    said and this one leaves out (SP23): answers to findings, a handoff, summary, decisions or
    comment it leaves empty, and with `findings` the earlier findings it does not repeat."""
    if isinstance(before, WorkOutput) and isinstance(after, WorkOutput):
        given = {r.finding for r in after.replies}
        update: dict[str, Any] = {
            "replies": [*after.replies, *(r for r in before.replies if r.finding not in given)],
            "handoff": after.handoff if after.handoff.strip() else before.handoff,
            "decisions": after.decisions or before.decisions,
        }
    elif isinstance(before, ReviewOutput) and isinstance(after, ReviewOutput):
        given = {v.finding for v in after.verdicts}
        update = {
            "verdicts": [*after.verdicts, *(v for v in before.verdicts if v.finding not in given)]
        }
        if findings:
            said = {workflow.fingerprint(f.file, f.issue) for f in after.findings}
            earlier = [
                f for f in before.findings if workflow.fingerprint(f.file, f.issue) not in said
            ]
            update["findings"] = [*after.findings, *earlier]
    else:
        return after
    summary = after.summary if after.summary.strip() else before.summary
    return after.model_copy(
        update={**update, "summary": summary, "comment": after.comment or before.comment}
    )


def _kept(job: Job, step: str, findings: list[Finding]) -> list[Finding]:
    """A review's findings without the Decisions lines it strikes, checked against the
    worktree (a plan's findings name its sections, so they stand)."""
    kept, _ = prompts.decision_findings(findings)
    return kept if step == "review_plan" else prompts.checked_findings(kept, job.worktree)


def _changed(job: Job, ready: Ready) -> int:
    """How many files an editing step left changed in the worktree; 0 for other steps."""
    editing = ready.resolved.kind_of(ready.step) == "edit"
    return len(gitops.changed_files(job.worktree)) if editing else 0


def _prepare(job: Job, ready: Ready, pick: agents.Pick, *, fresh: bool = False) -> StepRequest:
    """Start or resume the role's session on `pick` and build the step's request."""
    ticket, step, resolved = ready.doc.meta, ready.step, ready.resolved
    role = pick.role
    ref = ticket.sessions.get(role)
    resume = (
        not fresh and resolved.sessions.reuse and ref is not None and ref.provider == pick.provider
    )
    session_id = ref.id if resume and ref is not None else None
    if pick.provider == "claude" and not resume:
        session_id = str(uuid4())  # known before the step ends, so a killed step can resume
    start = gitops.head(job.worktree) if resolved.kind_of(step) == "edit" else None
    log = next_log(job)

    def started(doc: Doc[Ticket], state: TicketState) -> None:
        state.running = Running(role=role, provider=pick.provider, model=pick.model, log=log)
        if start is not None:
            state.start_commit = start
        if pick.provider == "claude" and not resume and session_id is not None:
            doc.meta.sessions[role] = SessionRef(
                provider=pick.provider, model=pick.model or "default", id=session_id
            )

    _update(job, step, started)
    ready.state = runtime.load_ticket_state(job.paths, job.ticket_id)
    model = None if pick.provider == "shell" else pick.model or "default"
    _journal(
        job,
        "step.start",
        step=step,
        role=role,
        provider=pick.provider,
        model=model,
        loop=ticket.loop,
    )
    if pick.provider != "shell":
        kind = "session.resumed" if resume else "session.created"
        _journal(job, kind, role=role, provider=pick.provider, session=session_id)
    return _request(job, ready, pick, session_id=session_id, resume=resume, log=log)


def memory_digest(job: Job, ticket: Ticket) -> str:
    """The memory digest for a new session; "" when the store cannot give one."""
    try:
        return memory.digest(job.paths, job.slug, root=job.worktree, touches=ticket.touches)
    except KengashError:
        return ""


def _never_started(request: StepRequest, result: StepResult) -> bool:
    """A new claude session whose CLI failed before creating it (no id, no timeout)."""
    fresh = not request.resume and request.session_id is not None
    return fresh and not result.session_id and result.error != "timeout"


def _forget_session(job: Job, step: str, role: str, session_id: str) -> None:
    """Drop the session id stored before the call, so the next run starts a new one."""

    def forget(doc: Doc[Ticket], state: TicketState) -> None:
        ref = doc.meta.sessions.get(role)
        if ref is not None and ref.id == session_id:
            del doc.meta.sessions[role]

    _update(job, step, forget)


def _keep_session(job: Job, step: str, pick: agents.Pick, session_id: str) -> None:
    """Store the session a failed call opened, so `kengash run` resumes it (SP12 §3.5)."""

    def keep(doc: Doc[Ticket], state: TicketState) -> None:
        ref = doc.meta.sessions.get(pick.role)
        if ref is None or ref.id != session_id:
            doc.meta.sessions[pick.role] = SessionRef(
                provider=pick.provider, model=pick.model or "default", id=session_id
            )

    _update(job, step, keep)


def _resume(job: Job, request: StepRequest, result: StepResult, prompt: str) -> StepRequest:
    return calls.resume(request, result, prompt, next_log(job))


def _wrap_s(ready: Ready) -> int:
    return ready.resolved.steering.wrap_min * 60


def _steer(job: Job, ready: Ready, request: StepRequest, result: StepResult) -> StepRequest:
    """Resume a stuck call with why it was stopped; what follows has a shorter limit."""
    _journal(job, "step.steered", step=ready.step, reason=result.detail, role=request.role)
    prompt = prompts.steer_prompt(result.detail, _changed(job, ready))
    return _resume(job, request, result, prompt).model_copy(update={"soft_s": _wrap_s(ready)})


def _after_timeout(job: Job, ready: Ready, request: StepRequest, result: StepResult) -> StepRequest:
    """A session that reached the hard limit is told so; with none, the request runs again."""
    if not result.session_id:
        return _again(job, request, result)
    prompt = prompts.timeout_prompt(_changed(job, ready))
    return _resume(job, request, result, prompt).model_copy(update={"soft_s": _wrap_s(ready)})


def _again(job: Job, request: StepRequest, result: StepResult | None = None) -> StepRequest:
    return calls.again(request, result, next_log(job))


def _repair(job: Job, request: StepRequest, result: StepResult, problem: str) -> StepRequest:
    return calls.repair(request, result, problem, next_log(job))


def _fallback(job: Job, ready: Ready, pick: agents.Pick, tried: set[str]) -> agents.Pick | None:
    if pick.provider == "shell" or not ready.resolved.fallback_on_error:
        return None  # a check has nothing to fall back to, and no slot to wait for
    try:
        meta = ready.doc.meta
        return agents.pick(
            ready.resolved,
            pick.role,
            job.detect,
            skip=tried,
            importance=meta.importance.value,
            loop=meta.loop,
        )
    except NeedsSetup:
        return None


def _wait_quota(job: Job, ready: Ready, result: StepResult) -> None:
    """Show `waiting_quota` and sleep until the reset time (15 minutes when unknown)."""
    _update(job, ready.step, lambda doc, state: _status(doc, "in_process/waiting_quota"))
    _journal(job, "step.quota_wait", step=ready.step)  # `stats` counts this as no work (SP20)
    if result.retry_after is not None:
        remaining = max((result.retry_after - utc_now()).total_seconds(), 0.0)
    else:
        remaining = float(QUOTA_WAIT_S)
    while remaining > 0:
        nap = min(remaining, 60.0)
        sleep(nap)
        runtime.beat(job.paths, job.ticket_id)
        remaining -= nap
    _journal(job, "step.quota_resume", step=ready.step)  # `stats` closes the wait here (SP22)
    step_status = lifecycle.step_status(ready.resolved, ready.step)
    _update(job, ready.step, lambda doc, state: _status(doc, step_status))


def next_log(job: Job) -> Path:
    """Count one more CLI call for the ticket and name its raw-output file."""
    with locked(project_lock(job.paths, job.slug)):
        state = runtime.load_ticket_state(job.paths, job.ticket_id)
        state.calls += 1
        log = job.paths.logs / f"{job.ticket_id}-{state.calls}.out"
        if state.running is not None:  # progress reads the attempt that runs now (SP12)
            state.running = state.running.model_copy(update={"log": log})
        runtime.save_ticket_state(job.paths, job.ticket_id, state)
    return log


def _request(
    job: Job,
    ready: Ready,
    pick: agents.Pick,
    *,
    session_id: str | None,
    resume: bool,
    log: Path,
) -> StepRequest:
    ticket, sections, resolved, step = (
        ready.doc.meta,
        ready.doc.sections,
        ready.resolved,
        ready.step,
    )
    review = resolved.kind_of(step) == "review"
    told = prompts.instruction(resolved, step)
    diff_stat = gitops.diff(job.worktree, job.base, stat=True) if review else ""
    told_back = feedback(resolved, step, ready.state.sent_back)
    talk, prior = ("", 0) if pick.provider == "shell" else thread_block(job, ready, pick.role)
    if resume:
        seen = ready.state.seen.get(pick.role)
        changed = _changed_since(job, seen)
        rereview = review and step != "review_plan" and seen is not None  # as `fresh` is
        prompt = prompts.resumed_prompt(
            ticket,
            sections,
            step=step,
            diff_stat=diff_stat,
            instruction=told,
            review=review,
            feedback=told_back,
            changed=changed,
            thread=talk,
            review_scope=changed if rereview else None,
        )
        skill = None
    else:
        prompt = prompts.new_prompt(
            ticket,
            sections,
            goal(job, ticket),
            role=pick.role,
            step=step,
            diff_stat=diff_stat,
            instruction=told,
            feedback=told_back,
            memory=memory_digest(job, ticket),
            review=review,
            thread=talk,
            prior_attempts=prior,
        )
        skill = prompts.role_skill(job.paths, job.slug, resolved.agents[pick.role].skill)
        if resolved.kind_of(step) == "edit":
            prompt = _with_files(job, ready, ticket, prompt, skill or "")
    if (
        resolved.kind_of(step) == "edit"
        and not ready.state.conflicts  # those changes are the replay its Findings describe
        and gitops.changed_files(job.worktree)
    ):
        prompt = f"{prompts.RETRY_NOTE}\n\n{prompt}"  # a failed attempt left its changes
    options = ProviderOptions() if pick.provider == "shell" else resolved.provider(pick.provider)
    steering = resolved.steering
    return StepRequest(
        role=pick.role,
        cwd=job.worktree,
        prompt=prompt,
        output=prompts.output_kind(step, resolved),
        profile=prompts.profile(step, resolved),
        timeout_s=calls.step_timeout(resolved),
        log=log,
        model=pick.model,
        session_id=session_id,
        resume=resume,
        skill=skill,
        test_cmd=resolved.project.test_cmd,
        lint_cmd=resolved.project.lint_cmd,
        commands=resolved.project.allowed,
        allow_api_key=options.allow_api_key,
        user_config=options.user_config,
        bypass=resolved.agents[pick.role].bypass_permissions,
        permission=options.permission,
        prior_usage=ready.state.totals.get(pick.role) if resume else None,
        soft_s=None if pick.provider == "shell" else steering.soft_min * 60,
        poll_max=steering.poll_max,
        full_runs_max=steering.full_runs_max,
    )


def thread_block(job: Job, ready: Ready, role: str) -> tuple[str, int]:
    """The thread's open findings and what is new to `role`, for its prompt, and the prior
    attempts an escalation's prompt names; the entries shown are marked seen and the
    escalation's note is spent (SP23 spec §6.7). A retry or fallback of the step shows the
    same as its first prompt."""
    if ready.talked is None:
        ready.talked = (ready.state.thread_seen.get(role, 0), ready.state.prior_attempts)
    since, prior = ready.talked
    entries = thread.load(job.paths, job.slug, job.ticket_id)
    text, last = thread.prompt_block(entries, since=since, role=role, ticket_id=job.ticket_id)
    if last != ready.state.thread_seen.get(role, 0) or ready.state.prior_attempts:

        def seen(doc: Doc[Ticket], state: TicketState) -> None:
            state.thread_seen[role] = last
            state.prior_attempts = 0

        _update(job, ready.step, seen)
    return text, prior


def _changed_since(job: Job, seen: str | None) -> list[str]:
    """Files that moved since this role's session last spoke (SP17 spec §3.8)."""
    head = gitops.head(job.worktree)
    return gitops.changed_between(job.worktree, seen, head) if seen and seen != head else []


def _with_files(job: Job, ready: Ready, ticket: Ticket, prompt: str, skill: str) -> str:
    """The prompt with the plan's files inline, within the budget and the prompt limit."""
    resolved = ready.resolved
    limit = MAX_PROMPT_BYTES - PROMPT_MARGIN - len(prompt.encode()) - len(skill.encode())
    budget = min(resolved.context.max_kib * 1024, limit)
    if budget <= 0 or not ticket.touches:
        return prompt
    pack = context.file_pack(
        job.worktree,
        ticket.touches,
        commit=gitops.head(job.worktree)[:10],
        shared=resolved.paths.shared,
        budget=budget,
    )
    return f"{prompt}\n\n## Files\n{pack}" if pack else prompt


def _verify(job: Job, ready: Ready, ran: Ran) -> None:
    """Run the project's checks after an editing step's reply; while they fail and fix turns
    remain, resume the step's session with what failed (SP15 spec §3.1). Fix turns only add
    chances: running out of them, a timeout, an unusable reply, a park request or a moved
    ticket ends the checks, and the step goes on as before. A reply that says it is BLOCKED
    goes straight to the user instead."""
    resolved, step = ready.resolved, ready.step
    output = ran.result.output
    blocked = isinstance(output, WorkOutput) and prompts.blocked_line(output.handoff)
    if blocked or not checks.wanted(resolved, ready.doc.meta, step):
        return
    if ran.result.session_id:  # a worker killed during the checks keeps the session
        _keep_session(job, step, ran.pick, ran.result.session_id)
    try:
        _check_and_fix(job, ready, ran)
    finally:
        pick = ran.pick
        working = Running(
            role=pick.role, provider=pick.provider, model=pick.model, log=ran.request.log
        )
        set_running(job, step, working)


def _check_and_fix(job: Job, ready: Ready, ran: Ran) -> None:
    resolved, step = ready.resolved, ready.step
    turns = resolved.checks.turns
    shell = adapters.get("shell", runtime=job.paths.runtime)
    for turn in range(turns + 1):
        log = next_log(job)
        set_running(job, step, Running(role="test-runner", provider="shell", log=log))
        before = set(gitops.untracked_files(job.worktree))
        with checks.turn(job.paths, resolved):
            result = shell.run(checks.request(resolved, job.worktree, log))
        gitops.drop_untracked(job.worktree, keep=before)  # what the checks wrote is no work
        verdict, summary = checks.outcome(result)
        if not record_check(job, step, turn, result, (verdict, summary), log):
            return  # the user moved the ticket: their status stands
        if verdict == "pass":
            ran.checked = summary
            return
        if verdict != "fail" or turn == turns or runtime.park_requested(job.paths, job.ticket_id):
            return
        prompt = prompts.fix_prompt(redact(result.check_output), turn=turn + 1, turns=turns)
        if not _fix_turn(job, ready, ran, prompt):
            return


def set_running(job: Job, step: str, running: Running | None) -> None:
    """Name the call in flight (None: it ended), so `kengash ps`, `logs -f` and the Live tab
    follow it."""

    def put(doc: Doc[Ticket], state: TicketState) -> None:
        state.running = running

    _update(job, step, put)


def record_check(
    job: Job, step: str, turn: int, result: StepResult, said: tuple[str, str], log: Path
) -> bool:
    """Write a check run's Log line and Check output and journal `checks.end`; False when
    the user moved the ticket off the step. `said` is the run's verdict and summary."""
    verdict, summary = said

    def write(doc: Doc[Ticket], state: TicketState) -> None:
        doc.sections["Check output"] = redact(result.check_output) if verdict == "fail" else ""
        line = prompts.check_log_line(utc_now(), verdict, summary)
        doc.sections["Log"] = "\n".join(filter(None, [doc.sections.get("Log", "").strip(), line]))

    if not _update(job, step, write):
        return False
    event = Event.model_validate(
        {
            "type": "checks.end",
            "project": job.slug,
            "ticket": job.ticket_id,
            "step": step,
            "turn": turn,
            "verdict": verdict,
            "summary": summary,
            "duration_s": result.duration_s,
            "log": str(log),
        }
    )
    records.record(job.paths, f"kengash: {job.ticket_id} checks", event)
    return True


def _fix_turn(job: Job, ready: Ready, ran: Ran, prompt: str) -> bool:
    """One resumed turn telling the session what the checks found; True once it replied
    validly (its reply replaces `ran`'s). Any other end keeps the last valid reply, because a
    fix turn only adds a chance: a `network` error gets one resumed turn, then any error ends
    the fix turns, carrying the CLI's usage totals so the next resume counts from them."""
    pick = ran.pick
    working = Running(role=pick.role, provider=pick.provider, model=pick.model, log=ran.request.log)
    set_running(job, ready.step, working)
    provider = adapters.get(pick.provider, runtime=job.paths.runtime)
    request = _resume(job, ran.request, ran.result, prompt)
    request = request.model_copy(update={"soft_s": _wrap_s(ready)})
    result = provider.run(request)
    ran.usage = calls.plus(ran.usage, result.usage)
    if result.error == "network":
        request = _resume(job, request, result, prompts.NETWORK_PROMPT)
        result = provider.run(request)
        ran.usage = calls.plus(ran.usage, result.usage)
    session = result.session_id or ran.result.session_id
    if result.error is not None:
        totals = result.total_usage or ran.result.total_usage
        ran.result = ran.result.model_copy(update={"session_id": session, "total_usage": totals})
        return False
    output = _carried(ran.result.output, result.output)
    ran.request = request
    ran.result = result.model_copy(update={"session_id": session, "output": output})
    return True


def _remember_checks(job: Job, ready: Ready, ran: Ran) -> None:
    """After the commit: checks that passed on exactly this commit, for `run_tests` (SP15)."""
    if ran.checked is None or ran.hook_repaired:
        return
    record = Checked(commit=gitops.head(job.worktree), step=ready.step, summary=ran.checked)

    def put(doc: Doc[Ticket], state: TicketState) -> None:
        state.checked = record

    _update(job, ready.step, put)


def _reused(job: Job, ready: Ready, pick: agents.Pick) -> StepResult | None:
    """A shell check step's pass, taken from in-step checks that passed on the worktree's
    HEAD with nothing changed since; None means run the checks (SP15 spec §3.6)."""
    if pick.provider != "shell" or ready.resolved.kind_of(ready.step) != "check":
        return None
    checked = ready.state.checked
    if checked is None or checked.commit != gitops.head(job.worktree):
        return None
    if gitops.changed_files(job.worktree):
        return None
    summary = f"{checked.summary} (in {checked.step}, same commit)"
    return StepResult(output=ReviewOutput(verdict="pass", summary=summary, findings=[]))


def feedback(resolved: Settings, step: str, sent: SentBack | None) -> prompts.Feedback:
    """The checks, and why the step runs again, for its prompt (SP15 spec §3.4)."""
    project = resolved.project
    return prompts.Feedback(
        checks=prompts.checks_block(project.test_cmd, project.lint_cmd, project.allowed),
        sent_back=prompts.sent_back_line(sent, check=resolved.kind_of(sent.step) == "check")
        if sent is not None
        else "",
        user=sent is not None and sent.step == "user",
        editing=resolved.kind_of(step) == "edit",
    )


def commit_step(job: Job, ready: Ready, ran: Ran, *, repair: bool = True) -> JobEnd | None:
    """Fold any commits the agent made, then commit the step's changes with trailers; a
    failing hook gets one repair turn on the step's session (SP3 spec decision 12). Without
    `repair` a refused commit raises `gitops.CommitFailed` (SP23: a session fixes it)."""
    ticket = ready.doc.meta
    output = ran.result.output
    summary = output.summary if isinstance(output, WorkOutput) else ""
    first = summary.strip().splitlines()[0] if summary.strip() else ready.step
    subject = f"kg({ticket.id}): loop {ran.loop} {ready.step}: {first}"
    trailers = {
        f"{gitops.TRAILER}Ticket": str(ticket.uuid),
        f"{gitops.TRAILER}Step": ready.step,
        f"{gitops.TRAILER}Loop": str(ran.loop),
        f"{gitops.TRAILER}Agent": ran.pick.role,
        f"{gitops.TRAILER}Model": f"{ran.pick.provider}/{ran.pick.model or 'default'}",
    }
    for attempt in (1, 2):
        _fold(job)
        try:
            marked = gitops.with_markers(job.worktree, ready.state.conflicts)
            if marked:  # conflict markers never reach a commit (SP19 spec §3.1)
                raise gitops.CommitFailed(
                    "conflict markers left",
                    f"these files still hold conflict markers: {', '.join(marked)}",
                )
            ran.commit = gitops.commit_all(job.worktree, subject, trailers)
            break
        except gitops.CommitFailed as exc:
            if not repair:
                raise
            lines = exc.output.strip().splitlines()
            if ran.result.session_id:  # `kengash run` resumes the step's session
                _keep_session(job, ready.step, ran.pick, ran.result.session_id)
            if attempt == 2:
                last = lines[-1] if lines else str(exc)
                kept = calls.work_kept(job.worktree, _changed(job, ready))
                return _fail(job, f"commit failed: {last}{kept}", ran.usage)
            what = "the commit was refused" if ready.state.conflicts else "the commit hook failed"
            problem = f"{what}:\n" + "\n".join(lines[-20:])
            ran.hook_repaired = True
            request = _repair(job, ran.request, ran.result, problem)
            provider = adapters.get(ran.pick.provider, runtime=job.paths.runtime)
            result = provider.run(request)
            ran.usage = calls.plus(ran.usage, result.usage)
            if result.error == "network":  # one resumed turn, as for the step itself
                request = _resume(job, request, result, prompts.NETWORK_PROMPT)
                result = provider.run(request)
                ran.usage = calls.plus(ran.usage, result.usage)
            if result.error is not None:
                return _call_failed(job, ready, ran.pick, request, result, ran.usage)
            session = result.session_id or ran.result.session_id
            ran.result = ran.result.model_copy(update={"session_id": session})
    ran.files = gitops.commit_files(job.worktree, ran.commit) if ran.commit else []
    return None


def _fold(job: Job) -> None:
    """Undo commits the agent made during the step, keeping their changes staged."""
    start = runtime.load_ticket_state(job.paths, job.ticket_id).start_commit
    if start is not None and gitops.head(job.worktree) != start:
        gitops.reset_soft(job.worktree, start)


def finish_step(job: Job, ready: Ready, ran: Ran) -> JobEnd | None:
    """Under the project lock: write the step's result, route, and record it."""
    paths, step, resolved = job.paths, ready.step, ready.resolved
    pick, result = ran.pick, ran.result
    with locked(project_lock(paths, job.slug)):
        doc = _load(paths, job.slug, job.ticket_id)
        ticket = doc.meta
        if ticket.folder is not Folder.in_process or ticket.step != step:
            slots.release(paths, job.ticket_id)  # the user moved it: their status stands
            return JobEnd(ticket.status, "changed while the step ran")
        state = runtime.load_ticket_state(paths, job.ticket_id)
        state.sent_back = None  # this step's prompt carried it
        if resolved.kind_of(step) == "edit":
            state.conflicts = []  # `commit_step` refused any file that still held a marker
        output = result.output
        fingerprints: tuple[str, ...] = ()
        blocked = ""
        narrowed = 0
        split_note = ""
        quiet = 0  # findings a review made that do not block (SP17 spec §3.9)
        events_after: list[Event] = []
        disputed: str | None = None  # a finding upheld after its second dispute (SP23)
        if isinstance(output, ReviewOutput):
            findings, struck = prompts.decision_findings(output.findings)
            if struck:  # the reviewer's veto on proposed decisions (SP16 spec §3.3)
                doc.sections["Decisions"] = prompts.strike(
                    doc.sections.get("Decisions", ""), struck
                )
            if resolved.kind_of(step) == "review":  # the thread decides (SP23 spec §6.7)
                kept = output.model_copy(update={"findings": _kept(job, step, output.findings)})
                said = _record_review(job, ready, ran, state, kept)
                verdict, fingerprints, quiet, disputed = (
                    said.verdict,
                    said.fingerprints,
                    said.quiet,
                    said.disputed,
                )
                doc.sections["Findings"] = said.section
            else:  # a check step: its failing command is the finding, as before SP23
                verdict = output.verdict if findings or output.verdict == "pass" else "pass"
                failing = findings if verdict == "fail" else []
                doc.sections["Findings"] = prompts.findings_text(failing)
                fingerprints = tuple(workflow.fingerprint(f.file, f.issue) for f in failing)
                doc.sections["Check output"] = redact(result.check_output) if failing else ""
                if verdict == "pass":  # the merge recheck skips this commit (SP16 §3.9)
                    head = gitops.head(job.worktree)
                    state.checked = Checked(commit=head, step=step, summary=output.summary)
        else:
            verdict = "pass"
            if isinstance(output, WorkOutput):
                doc.sections["Handoff"] = prompts.handoff_text(output.handoff)
                blocked = prompts.blocked_line(output.handoff)
                _record_work(job, ran, step, doc, output)
                if isinstance(output, PlanOutput):
                    split_note, created = _split(job, resolved, doc, state, output)
                    events_after += created
                    if split_note and not created:  # the plan may cover only its first part
                        doc.sections["Handoff"] = prompts.split_refused(
                            split_note, doc.sections["Handoff"]
                        )
                    planned = output.parts[0].files if created else output.files
                    narrowed = _narrow(resolved, ticket, step, planned)
                if output.decisions:  # recorded only when the ticket merges (SP16 §3.3)
                    existing = doc.sections.get("Decisions", "")
                    doc.sections["Decisions"] = prompts.decision_lines(existing, output.decisions)
        claimed, overlaps = 0, None
        if resolved.kind_of(step) == "edit":
            claimed, overlaps = _claim_edits(job, resolved, ticket)
        tokens = ran.usage.tokens
        ticket.tokens += tokens
        line = prompts.log_line(
            utc_now(), step, pick.role, pick.provider, pick.model, verdict, tokens
        )
        if narrowed:
            line += f" · touches narrowed to {narrowed} files"
        if claimed:
            line += f" · claimed {claimed} more files"
        if overlaps:
            line += f" · overlaps {overlaps}"
        if split_note:
            line += f" · {split_note}"
        if quiet:
            line += f" · {quiet} non-blocking finding{'s' if quiet > 1 else ''}"
        if ran.steered:
            line += f" · steered {ran.steered}x"
        if result.warning:  # the CLI's error after a valid output (SP12 spec §3.1)
            line += f" · warning: {result.warning.strip().splitlines()[0][:160]}"
        doc.sections["Log"] = "\n".join(filter(None, [doc.sections.get("Log", "").strip(), line]))
        if pick.provider != "shell" and result.session_id:
            ticket.sessions[pick.role] = SessionRef(
                provider=pick.provider, model=pick.model or "default", id=result.session_id
            )
        if pick.provider != "shell":  # what a resumed session is told changed (SP17 spec §3.8)
            state.seen[pick.role] = gitops.head(job.worktree)
        if result.total_usage is not None:
            state.totals[pick.role] = result.total_usage
        state.running = None
        events = [_step_end(job, step, ran, verdict, fingerprints), *events_after]
        if disputed is not None:
            gate = _disputed(job, doc, state, resolved, disputed, events)
            runtime.save_ticket_state(paths, job.ticket_id, state)
            slots.release(paths, job.ticket_id)
            records.record(paths, f"kengash: {job.ticket_id} {step}", *events)
            return gate
        routed = workflow.after(
            resolved,
            lifecycle.progress_for(resolved, ticket, state),
            workflow.Outcome(verdict, fingerprints, blocked),
        )
        lifecycle.apply_progress(resolved, doc, state, routed.progress)
        if verdict == "fail" and isinstance(output, ReviewOutput) and routed.progress.step != step:
            state.sent_back = SentBack(step=step, summary=output.summary)  # also at a cap
        decision = routed.decision
        end: JobEnd | None = None
        if isinstance(decision, workflow.Run):
            # a solo session cannot switch to the escalate model: a worker runs that one fresh
            # round, and the next routed run clears the flag (SP23 spec §6.4)
            state.worker_round = decision.fresh and lifecycle.worker_round(
                resolved, ticket, decision.step
            )
            if ticket.loop > ran.loop:
                events.append(_recirculated(job, ticket, step, decision.step))
            if decision.fresh:  # one retry in a new session, not the one that went nowhere
                ticket.sessions.pop(resolved.role_of(decision.step) or "", None)
                events.append(_escalated(job, ticket, step, decision.step))
                if resolved.kind_of(decision.step) == "edit":  # its prompt says so (SP23)
                    state.prior_attempts = ticket.loop - 1
            ticket.status = lifecycle.step_status(resolved, decision.step)
            hitl = ticket.gate is Gate.hitl
            if not workflow.edit_phase(
                resolved, ticket.workflow, step, hitl=hitl
            ) and workflow.edit_phase(resolved, ticket.workflow, decision.step, hitl=hitl):
                ticket.status = WAITING_PATHS  # takes its paths in begin, under the lock
            ticket.updated = utc_now()
            documents.save_ticket(paths.project(job.slug), doc)
        else:
            if isinstance(decision, workflow.Halt):
                status, reason = decision.status, decision.reason
                state.approval = decision.approval
                if status == workflow.PARKED:  # a gate the user is told about (SP22)
                    job.parked = True
            else:
                status, reason = workflow.AWAITING_MERGE, MERGING
                job.merge_pending = True
            kind = MERGING_EVENT if job.merge_pending else None  # not a gate: kengash merges
            kind = PARKED_EVENT if job.parked else kind
            events.append(_set_status(paths, job.slug, doc, status, reason, kind=kind))
            end = JobEnd(status, reason)
        runtime.save_ticket_state(paths, job.ticket_id, state)
        slots.release(paths, job.ticket_id)
        records.record(paths, f"kengash: {job.ticket_id} {step}", *events)
    return end


@dataclass(frozen=True)
class _Reviewed:
    """A review step's result once the thread has it (SP23 spec §6.7)."""

    verdict: workflow.Verdict
    section: str  # the ticket's `## Findings`: the unresolved findings
    fingerprints: tuple[str, ...]
    quiet: int  # new findings that do not block
    disputed: str | None  # the gate reason when a finding was upheld after a second dispute


def by_of(pick: agents.Pick) -> str:
    """Who a thread entry is by: role, provider and model."""
    return f"{pick.role} {pick.provider}/{pick.model or 'default'}"


def _record_review(
    job: Job, ready: Ready, ran: Ran, state: TicketState, output: ReviewOutput
) -> _Reviewed:
    """Append a review's verdicts and findings to the thread (the caller holds the project
    lock). New blocking findings of a re-review count only in the files changed since this
    role's last review, or as high; the step fails while any finding is open."""
    seen = state.seen.get(ran.pick.role)  # before this step updates it
    fresh = None if seen is None or ready.step == "review_plan" else _changed_since(job, seen)
    entries = thread.load(job.paths, job.slug, job.ticket_id)
    added = thread.record_review(
        entries,
        output,
        by=by_of(ran.pick),
        loop=ran.loop,
        step=ready.step,
        block_on=ready.resolved.review.block_on,
        fresh=fresh,
        now=utc_now(),
    )
    thread.add(job.paths, job.slug, job.ticket_id, added)
    everything = [*entries, *added]
    open_now = [s for s in thread.states(everything).values() if s.state == "open"]
    return _Reviewed(
        verdict="fail" if open_now else "pass",
        section=redact(thread.findings_section(everything)),
        # a finding in dispute is a conversation, not a loop going nowhere (ruling R9)
        fingerprints=tuple(
            workflow.fingerprint(s.entry.file, s.entry.issue) for s in open_now if not s.disputes
        ),
        quiet=sum(e.kind == "finding" and e.status == "deferred" for e in added),
        disputed=thread.dispute_gate(everything),
    )


def _record_work(job: Job, ran: Ran, step: str, doc: Doc[Ticket], output: WorkOutput) -> None:
    """Append a work step's replies and comment to the thread (the caller holds the project
    lock); `## Findings` then shows the replied findings' new state."""
    entries = thread.load(job.paths, job.slug, job.ticket_id)
    added = thread.record_work(
        entries, output, by=by_of(ran.pick), loop=ran.loop, step=step, now=utc_now()
    )
    thread.add(job.paths, job.slug, job.ticket_id, added)
    if any(e.kind == "reply" for e in added):
        section = doc.sections.get("Findings", "")
        doc.sections["Findings"] = thread.refreshed(section, [*entries, *added])


def _disputed(
    job: Job,
    doc: Doc[Ticket],
    state: TicketState,
    resolved: Settings,
    reason: str,
    events: list[Event],
) -> JobEnd:
    """A finding upheld after its second dispute goes to the user, both sides quoted: a gate,
    or parked in Auto mode. The ticket stays at its review until `kengash approve` rules
    (SP23 spec §6.7); the caller holds the project lock and records `events`."""
    state.approval = "dispute"
    status = workflow.PARKED if resolved.loop_start == "auto" else workflow.NEEDS_APPROVAL
    job.parked = status == workflow.PARKED
    found = reason.split(" ", 1)[0]
    data = {"type": "ticket.disputed", "project": job.slug, "ticket": job.ticket_id}
    events.append(Event.model_validate({**data, "finding": found, "reason": reason}))
    kind = PARKED_EVENT if job.parked else None
    gate = _set_status(job.paths, job.slug, doc, status, reason, kind=kind, approval="dispute")
    events.append(gate)
    return JobEnd(status, reason)


def _halt(
    job: Job, doc: Doc[Ticket], status: str, reason: str, *, kind: str | None = None
) -> JobEnd:
    """Stop the job at `status` (caller holds the project lock)."""
    event = _set_status(job.paths, job.slug, doc, status, reason, kind=kind)
    slots.release(job.paths, job.ticket_id)
    records.record(job.paths, f"kengash: {job.ticket_id} {doc.meta.sub_status}", event)
    return JobEnd(status, reason)


def _fail(job: Job, reason: str, usage: Usage | None = None) -> JobEnd:
    tokens = usage.tokens if usage is not None else 0
    status = fail_ticket(job.paths, job.slug, job.ticket_id, reason, tokens=tokens)
    with locked(project_lock(job.paths, job.slug)):  # the worker ends the call: nothing runs
        state = runtime.load_ticket_state(job.paths, job.ticket_id)
        if state.running is not None:
            state.running = None
            runtime.save_ticket_state(job.paths, job.ticket_id, state)
    return JobEnd(status, reason)


def _set_status(
    paths: StorePaths,
    slug: str,
    doc: Doc[Ticket],
    status: str,
    reason: str,
    *,
    kind: str | None = None,
    approval: str | None = None,
) -> Event:
    ticket = doc.meta
    before = ticket.status
    ticket.status = status
    if status != lifecycle.SESSION:  # a gate, a failure or a park: no session holds it now
        slots.drop_hold(paths, ticket.id)
    if status == workflow.PARKED:
        lifecycle.park(ticket)
        thread.event(paths, slug, ticket, "parked", reason, by="kengash")
    if ticket.folder is Folder.done:
        ticket.step = None
    ticket.updated = utc_now()
    documents.save_ticket(paths.project(slug), doc)
    return lifecycle.status_event(slug, ticket, before, reason, kind=kind, approval=approval)


def _status(doc: Doc[Ticket], status: str) -> None:
    doc.meta.status = status
    doc.meta.updated = utc_now()


def _update(job: Job, step: str, change: Callable[[Doc[Ticket], TicketState], None]) -> bool:
    """Reload the ticket and its state under the project lock, change both, save both;
    nothing changes once the user has moved the ticket off `step` (decision 26), and then
    the answer is False."""
    with locked(project_lock(job.paths, job.slug)):
        doc = _load(job.paths, job.slug, job.ticket_id)
        if doc.meta.folder is not Folder.in_process or doc.meta.step != step:
            return False
        state = runtime.load_ticket_state(job.paths, job.ticket_id)
        change(doc, state)
        documents.save_ticket(job.paths.project(job.slug), doc)
        runtime.save_ticket_state(job.paths, job.ticket_id, state)
        return True


def _recover(job: Job) -> None:
    """A worker that died mid-call left `state.running`: keep the session its CLI printed."""
    with locked(project_lock(job.paths, job.slug)):
        state = runtime.load_ticket_state(job.paths, job.ticket_id)
        running = state.running
        if running is None:
            return
        doc = _load(job.paths, job.slug, job.ticket_id)
        if running.role not in doc.meta.sessions and running.provider != "shell":
            provider = adapters.get(running.provider, runtime=job.paths.runtime)
            session = provider.recover_session(running.log)
            if session is not None:
                doc.meta.sessions[running.role] = SessionRef(
                    provider=running.provider, model=running.model or "default", id=session
                )
                documents.save_ticket(job.paths.project(job.slug), doc)
        state.running = None
        runtime.save_ticket_state(job.paths, job.ticket_id, state)


def goal(job: Job, ticket: Ticket) -> str:
    try:
        _, path = records.locate_plan(job.paths, ticket.plan, job.slug)
    except UserError:  # a missing plan only costs the prompt its Goal
        return ""
    return records.load_plan(path).sections.get("Goal", "")


def _step_end(job: Job, step: str, ran: Ran, verdict: str, fingerprints: tuple[str, ...]) -> Event:
    files = ran.files or []
    usage = ran.usage
    data: dict[str, Any] = {
        "type": "step.end",
        "project": job.slug,
        "ticket": job.ticket_id,
        "step": step,
        "role": ran.pick.role,
        "provider": ran.pick.provider,
        "model": ran.pick.model or "default",
        "session": ran.result.session_id,
        "loop": ran.loop,
        "verdict": verdict,
        "by": ran.by,
        **({"warning": ran.result.warning} if ran.result.warning else {}),
        "tokens": {
            "in": usage.input,
            "out": usage.output,
            "cache_read": usage.cache_read,
            "cache_write": usage.cache_write,
        },
        "duration_s": ran.result.duration_s,
        "files": len(files),
        "added": sum(f.added or 0 for f in files),
        "removed": sum(f.removed or 0 for f in files),
        "commit": ran.commit[:7] if ran.commit else None,
        "fingerprints": list(fingerprints),
    }
    return Event.model_validate(data)


def _escalated(job: Job, ticket: Ticket, failed: str, target: str) -> Event:
    """The one fresh retry a ticket gets at a cap or stall (SP22 spec §3.5): its event, and
    an `event` entry in the thread, which the fresh session is sent to (caller holds the
    project lock)."""
    said = (
        f"{failed} failed again; {target} runs in a fresh session, "
        f"loop {ticket.loop} of {ticket.loop_max}"
    )
    thread.event(job.paths, job.slug, ticket, "escalated", said, by="kengash")
    return Event.model_validate(
        {
            "type": "ticket.escalated",
            "project": job.slug,
            "ticket": job.ticket_id,
            "from": failed,
            "step": target,
            "loop": ticket.loop,
            "loop_max": ticket.loop_max,
        }
    )


def _recirculated(job: Job, ticket: Ticket, failed: str, target: str) -> Event:
    return Event.model_validate(
        {
            "type": "ticket.recirculated",
            "project": job.slug,
            "ticket": job.ticket_id,
            "from": failed,
            "to": target,
            "loop": ticket.loop,
            "loop_max": ticket.loop_max,
        }
    )


def _journal(job: Job, kind: str, **fields: Any) -> None:
    event = Event.model_validate(
        {"type": kind, "project": job.slug, "ticket": job.ticket_id, **fields}
    )
    journal.append(job.paths, event)


def project_lock(paths: StorePaths, slug: str) -> Path:
    return paths.locks / f"{slug}.lock"


def _load(paths: StorePaths, slug: str, ticket_id: str) -> Doc[Ticket]:
    path = documents.find_ticket(paths.project(slug), ticket_id)
    if path is None:
        raise UserError(f"unknown ticket: {ticket_id}")
    return documents.load_ticket(path)
