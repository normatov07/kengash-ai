"""In-session steps (SP23 spec §6.3): a solo or lead session takes a ticket's read or edit
step (`take`), works it in the ticket's worktree and hands its reply to `done`, which checks
it at once; a detached `done` job runs the checks, the commit and the next step (`complete`),
so no agent's shell timeout matters. Review and shell steps stay on workers."""

import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from kengash_ai import adapters, gitops, settings, workflow
from kengash_ai.model import (
    Checked,
    Doc,
    Event,
    Folder,
    NeedsSetup,
    Running,
    SessionHold,
    Settings,
    SlotEntry,
    StepOutput,
    StepRequest,
    StepResult,
    ThreadEntry,
    Ticket,
    TicketState,
    Usage,
    UserError,
    WorkerRecord,
    WorkOutput,
    parse_output,
    split_cli,
    utc_now,
)
from kengash_ai.ops import (
    agents,
    calls,
    checks,
    conductors,
    controls,
    jobs,
    leases,
    lifecycle,
    prompts,
    queue,
    records,
    skills,
    slots,
    steps,
    thread,
)
from kengash_ai.ops.workspace import GATES
from kengash_ai.store import documents, links, runtime
from kengash_ai.store.files import atomic_write
from kengash_ai.store.locks import locked
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.redact import redact
from kengash_ai.store.registry import load_registry

KEY_BYTES = 6  # a claim key is 12 hex digits
SUBMITTED = "submitted; run: kengash wait"
NOTHING = "nothing to take; run: kengash wait"
NOT_YOURS = "not your claim"
CHECKS_FAILED = "checks failed"
COMMIT_REFUSED = "commit refused"
HOOK_LINES = 20  # the end of a refused commit's output the session is shown
FENCE = re.compile(r"```[A-Za-z]*\s*\n(.*?)```", re.DOTALL)


@dataclass
class Taken:
    """What `kengash take` claimed: the brief to work from, or `wait` while a worker runs
    the ticket's step."""

    id: str
    project: str
    step: str
    worktree: str
    key: str
    model: str | None
    brief: str
    next: Literal["work", "wait"]
    scope: str = ""  # what a `take` with no id looked through: a slug or "all"


@dataclass
class Done:
    """Where a session's reply left the ticket: `wait` for a worker or the `done` job,
    `take` its next step, `fix` what the checks or the commit hook refused, or a merge or
    a gate."""

    id: str
    status: str
    next: Literal["wait", "take", "fix", "merged", "awaiting_merge", "gate"]
    detail: str


@dataclass
class Thread:
    """A ticket's review thread for `kengash thread`."""

    id: str
    project: str
    entries: list[ThreadEntry]
    lines: list[str]


@dataclass(frozen=True)
class _Claimed:
    """A session step claimed under the project lock: what the brief needs."""

    step: str
    model: str | None
    key: str
    again: str  # the check or hook output a hand-back left, shown first


def take(
    ticket_id: str | None,
    *,
    project: str | None,
    take_over: bool = False,
    claim: str | None = None,
    keep_lease: bool = False,
) -> Taken:
    """Claim a solo or lead ticket's read or edit step for the calling session and build its
    brief; with no id, the first ticket `next` offers a session in scope. A ticket a live
    session holds needs its `claim` key or `take_over`. A ticket whose next step is a
    review, a shell step or a solo escalation round starts its worker instead. With
    `keep_lease` (a scope from the folder), a bare take looks through the conductor's loop
    lease's scope (ruling R24)."""
    paths = StorePaths.default()
    me = conductors.conductor()
    if ticket_id is None and keep_lease:
        project = leases.loop_scope(paths, project, me)
    if (missing := skills.grant_missing(me.agent)) is not None:
        # a grant in the ticket's own repo (project or local settings) counts too (ruling R21)
        try:
            found = ticket_id or _first(paths, project)
            where = records.locate_ticket(paths, found, project)[0]
            repo = load_registry(paths).projects[where].path
        except (UserError, KeyError):
            repo = None
        if repo is None or skills.grant_missing(me.agent, project=repo) is not None:
            raise NeedsSetup(missing)  # before anything is claimed
    bare = ticket_id is None
    if ticket_id is None:
        ticket_id = _first(paths, project)
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    claimed = _claim(paths, slug, ticket_id, me, take_over=take_over, claim=claim)
    worktree = str(paths.worktree(slug, ticket_id))
    if isinstance(claimed, str):
        taken = Taken(ticket_id, slug, claimed, worktree, "", None, "", "wait")
    else:
        text = brief(paths, slug, ticket_id, key=claimed.key, again=claimed.again)
        taken = Taken(
            ticket_id, slug, claimed.step, worktree, claimed.key, claimed.model, text, "work"
        )
    taken.scope = (project or "all") if bare else slug
    return taken


def _first(paths: StorePaths, project: str | None) -> str:
    """The first runnable ticket a session takes: a session or helper line, or a resume,
    that no live session holds, this pid's included (a lead's helpers share it)."""
    for item in queue.next_tickets(project).runnable:
        if not (item.session or item.resume):
            continue
        hold = runtime.load_hold(paths, item.id)
        if hold is None or not lifecycle.pid_alive(hold.pid):
            return item.id
    raise UserError(NOTHING)


def _claim(
    paths: StorePaths,
    slug: str,
    ticket_id: str,
    me: conductors.Conductor,
    *,
    take_over: bool,
    claim: str | None,
) -> _Claimed | str:
    """Under the project lock, claim the ticket's step for `me` as `controls._claim` claims
    it for a worker; the step's name when a worker runs it instead (started here, or running
    already)."""
    with locked(steps.project_lock(paths, slug)):
        doc = _load(paths, slug, ticket_id)
        ticket = doc.meta
        if jobs.alive(paths, ticket_id) is not None:  # a worker or the `done` job has it
            return ticket.step or ""
        resolved = settings.load(paths, slug)
        if lifecycle.mode_of(resolved, ticket) == "team":
            raise UserError(f"team ticket: use kengash run {ticket_id}")
        hold = runtime.load_hold(paths, ticket_id)
        mine = hold is not None and claim is not None and same_key(claim, hold.key)
        if hold is not None and lifecycle.pid_alive(hold.pid) and not (mine or take_over):
            if claim is not None:
                raise UserError(NOT_YOURS)
            held = f"held by {hold.agent} pid {hold.pid}"  # a pid proves nothing: helpers share it
            raise UserError(f"{held}; take it with --claim KEY or --take-over")
        held_step = hold is not None and hold.step == ticket.step
        at_step = ticket.step is not None and ticket.status == lifecycle.step_status(
            resolved, ticket.step
        )
        if ticket.status not in controls.RESUMABLE and not (held_step and at_step):
            raise UserError(f"{ticket_id} is {ticket.status}; nothing to take")
        if runtime.pause_state(paths).covers(slug):
            raise UserError(f"{slug} is paused; run: kengash resume")
        if ticket.workflow not in resolved.workflows:
            raise UserError(f"settings have no workflow {ticket.workflow!r}")
        state = runtime.load_ticket_state(paths, ticket_id)
        if ticket.status == workflow.STALLED:  # a restart counts stalls afresh, as `run` does
            state.streaks, state.plan_rounds = {}, 0
        step = _step_of(resolved, ticket, state)
        if lifecycle.session_step(resolved, ticket, step) and not state.worker_round:
            key = hold.key if hold is not None and mine else None  # its holder keeps the key
            return _claim_session(paths, slug, doc, state, resolved, step, me, key=key)
        if hold is not None:  # the step is a worker's: no session holds it
            runtime.drop_hold(paths, ticket_id)
    return _to_worker(slug, ticket_id)


def same_key(given: str, key: str) -> bool:
    """A claim key matches, in constant time; compared as UTF-8 bytes, so a non-ASCII key is
    refused as not the holder's instead of raising."""
    return secrets.compare_digest(given.encode(), key.encode())


def _step_of(resolved: Settings, ticket: Ticket, state: TicketState) -> str:
    """The step a claim starts, as `controls._claim` finds it."""
    routed = workflow.before(resolved, lifecycle.progress_for(resolved, ticket, state)).decision
    if isinstance(routed, workflow.Run):
        return routed.step
    if isinstance(routed, workflow.Halt) and routed.approval == "approve_step":
        return "approve"
    raise UserError(routed.reason if isinstance(routed, workflow.Halt) else "every step passed")


def _to_worker(slug: str, ticket_id: str) -> str:
    """Start the worker of a step no session runs; the step's name."""
    result = controls.run_tickets([ticket_id], project=slug, by="session", handover=False)
    if not result.started:
        raise UserError(result.skipped.get(ticket_id, f"{ticket_id} could not start"))
    return result.started[0].step


def _claim_session(
    paths: StorePaths,
    slug: str,
    doc: Doc[Ticket],
    state: TicketState,
    resolved: Settings,
    step: str,
    me: conductors.Conductor,
    *,
    key: str | None,
) -> _Claimed:
    """Claim `step` for the session (the caller holds the project lock): its paths, a slot on
    the conductor's provider under the conductor's pid, the worktree, the ticket's mode, a
    hold (under `key`, else a new one), and `ticket.claimed` and `step.start` by `session`."""
    ticket = doc.meta
    clash = controls.path_clash(paths, slug, resolved, ticket, step)
    if clash is not None:
        raise UserError(f"touches overlap {clash}; run: kengash wait")
    role = resolved.role_of(step) or ""
    importance = ticket.importance.value
    provider = _provider(resolved, role, importance, me.agent)
    pick = agents.pick_on(resolved, role, provider, importance=importance, loop=ticket.loop)
    slots.release(paths, ticket.id)  # a dead holder's slot goes; this session takes its own
    slot = SlotEntry(provider=provider, project=slug, ticket=ticket.id, step=step, pid=me.pid)
    if not slots.reserve(paths, slot) or not slots.acquire(paths, slot):
        slots.release(paths, ticket.id)
        raise UserError(f"no free {provider} slot; run: kengash wait")
    job = steps.job_for(paths, slug, ticket.id)
    try:
        with locked(paths.locks / f"repo-{slug}.lock"):
            gitops.ensure_worktree(job.repo, job.worktree, f"kg/{ticket.id}", job.base)
    except UserError:
        slots.release(paths, ticket.id)
        raise
    links.ensure_excluded(job.repo)  # a reply left in `.kengash/` is never committed
    before = ticket.status
    again = doc.sections.get("Check output", "") if before == lifecycle.SESSION else ""
    ticket.mode = lifecycle.mode_of(resolved, ticket)
    ticket.branch = f"kg/{ticket.id}"
    ticket.step = step
    ticket.status = lifecycle.step_status(resolved, step)
    ticket.updated = utc_now()
    if resolved.kind_of(step) == "edit":
        steps.catch_up(job)
        state.start_commit = gitops.head(job.worktree)  # agent commits fold into the step's
    key = key or secrets.token_hex(KEY_BYTES)
    hold = SessionHold(
        ticket=ticket.id,
        project=slug,
        key=key,
        pid=me.pid,
        agent=me.agent,
        command=me.command,
        step=step,
    )
    runtime.save_hold(paths, hold)
    documents.save_ticket(paths.project(slug), doc)
    runtime.save_ticket_state(paths, ticket.id, state)
    took = f"{me.agent} pid {me.pid} took {step}"
    thread.event(paths, slug, ticket, "taken", took, by=steps.by_of(pick))
    model = pick.model or "default"
    base = {"project": slug, "ticket": ticket.id, "step": step, "provider": provider}
    claimed = Event.model_validate({"type": "ticket.claimed", **base, "by": "session"})
    claimed = claimed.model_copy(update={"from": before})
    started = Event.model_validate(
        {
            "type": "step.start",
            **base,
            "role": role,
            "model": model,
            "loop": ticket.loop,
            "by": "session",
        }
    )
    records.record(paths, f"kengash: take {ticket.id}", claimed, started)
    return _Claimed(step, pick.model, key, again)


def _provider(resolved: Settings, role: str, importance: str, agent: str) -> str:
    """The provider a session runs on: the conductor's own, else (a terminal) the role's."""
    found = conductors.provider_of(agent)
    if found is not None:
        return found
    provider, _ = split_cli(resolved.agents[role].cli_for(importance))
    return provider


def brief(paths: StorePaths, slug: str, ticket_id: str, *, key: str, again: str = "") -> str:
    """What the session works from (SP23 spec §6.3): `RETRY_NOTE` over uncommitted work, the
    check or hook output a hand-back left, the step's prompt as a worker's new session gets
    it (thread, checks, prior attempts), then where to work, the role skill to load, the
    files, the reply's shape and the command that hands it back. Entries shown are marked
    seen, as a worker's prompt marks them."""
    job = steps.job_for(paths, slug, ticket_id)
    doc = _load(paths, slug, ticket_id)
    ticket = doc.meta
    step = ticket.step or ""
    resolved = settings.load(paths, slug)
    state = runtime.load_ticket_state(paths, ticket_id)
    role = resolved.role_of(step) or ""
    ready = steps.Ready(doc, state, resolved, step)
    talk, prior = steps.thread_block(job, ready, role)
    sections = dict(doc.sections)
    if again:
        sections["Check output"] = ""  # shown first instead
    prompt = prompts.new_prompt(
        ticket,
        sections,
        steps.goal(job, ticket),
        role=role,
        step=step,
        diff_stat="",
        instruction=prompts.instruction(resolved, step),
        feedback=steps.feedback(resolved, step, state.sent_back),
        memory=steps.memory_digest(job, ticket),
        review=False,
        thread=talk,
        prior_attempts=prior,
    )
    editing = resolved.kind_of(step) == "edit"
    parts: list[str] = []
    if editing and not state.conflicts and gitops.changed_files(job.worktree):
        parts.append(prompts.RETRY_NOTE)
    if again:
        parts.append(f"## Check output\n{again.strip()}")
    entries = thread.load(paths, slug, ticket_id)
    example = _example(prompts.output_kind(step, resolved), thread.open_ids(entries))
    parts += [
        prompt,
        f"Work in: {job.worktree}",
        f"Load your role: kengash skills show --role {resolved.agents[role].skill} -p {slug}",
        f"Files: {', '.join(ticket.touches) or 'none named; the Scope says where'}",
        f"Write your reply JSON to {reply_file(job.worktree)} (kengash never commits it), "
        f"like this:\n```json\n{example}\n```",
        f"Finish with: kengash done {ticket_id} --claim {key}",
        f"Handed back (failing checks, a refused commit)? Take it again with: "
        f"kengash take {ticket_id} --claim {key}",
    ]
    return "\n\n".join(parts)


def _example(kind: str, open_ids: list[str]) -> str:
    """The reply's shape for a work or plan step, one reply per open finding."""
    data: dict[str, Any] = {
        "summary": "one line: what this step did",
        "handoff": "what the next step needs; a line `BLOCKED: <question>` asks the user",
        "decisions": [],
        "replies": [
            {"finding": found, "status": "fixed", "note": "what changed, or why you dispute it"}
            for found in open_ids
        ],
        "comment": "",
    }
    if kind == "plan":
        data |= {"files": ["path/to/file.py"], "parts": []}
    return json.dumps(data, indent=2)


def reply_file(worktree: Path) -> Path:
    """Where a session writes its reply: inside the granted worktree, and `/.kengash` is in
    the repo's info/exclude, so it is never committed."""
    return worktree / ".kengash" / "reply.json"


def done(
    ticket_id: str,
    *,
    claim: str,
    reply: str | None = None,
    stdin: Callable[[], str | None] | None = None,
    project: str | None,
) -> Done:
    """Check a session's reply at once (claim, schema, a reply to every open finding), save
    it and start the detached `done` job; the checks, the commit and the next step run there,
    whatever the agent's shell timeout. The reply is `reply`, else the worktree's reply file
    (removed once saved; a rejected one stays for a fix), else what `stdin` gives."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    resolved = settings.load(paths, slug)
    with locked(steps.project_lock(paths, slug)):
        doc = _load(paths, slug, ticket_id)
        ticket = doc.meta
        hold = _own_hold(paths, ticket, claim)
        running = lifecycle.step_status(resolved, hold.step)
        if ticket.status not in (running, lifecycle.SESSION):
            raise UserError(f"{ticket_id} is {ticket.status}; nothing to submit")
        if jobs.alive(paths, ticket_id) is not None:
            raise UserError(f"{ticket_id} is already submitted; run: kengash wait")
        file = reply_file(steps.job_for(paths, slug, ticket_id).worktree)
        from_file = reply is None and file.is_file()
        if reply is None:
            reply = file.read_text(encoding="utf-8") if from_file else (stdin or _none)()
        if not reply or not reply.strip():
            raise UserError(f"no reply: write your reply JSON to {file}, then run done again")
        try:
            output = _parse(prompts.output_kind(hold.step, resolved), reply)
        except UserError as exc:
            raise UserError(f"{exc} ({file})") if from_file else exc from None
        if (
            resolved.kind_of(hold.step) == "edit"
            and isinstance(output, WorkOutput)
            and not prompts.blocked_line(output.handoff)
        ):
            missing = thread.missing_replies(thread.load(paths, slug, ticket_id), output)
            if missing:
                raise UserError(f"answer every open finding: {', '.join(missing)}")
        atomic_write(_reply_path(paths, ticket_id), output.model_dump_json(indent=2) + "\n")
        if from_file:
            file.unlink(missing_ok=True)
        if ticket.status != running:  # a fix handed back: the step runs again
            ticket.status = running
            ticket.updated = utc_now()
            documents.save_ticket(paths.project(slug), doc)
        pid = jobs.spawn(paths, ["done", ticket_id, "--project", slug], ticket_id)
        record = WorkerRecord(id=ticket_id, project=slug, pid=pid, job="done", step=hold.step)
        runtime.save_worker(paths, record)
        records.record(paths, f"kengash: done {ticket_id}")
    return Done(ticket_id, ticket.status, "wait", SUBMITTED)


def _none() -> None:
    return None


def _own_hold(paths: StorePaths, ticket: Ticket, claim: str) -> SessionHold:
    """The hold `claim` names on the ticket's current step; `not your claim` otherwise."""
    hold = runtime.load_hold(paths, ticket.id)
    if (
        hold is None
        or not same_key(hold.key, claim)
        or hold.step != ticket.step
        or ticket.folder is not Folder.in_process
    ):
        raise UserError(NOT_YOURS)
    return hold


def _parse(kind: Any, reply: str) -> StepOutput:
    """A reply as the step's output: a JSON object, bare or in a ```json fence."""
    fenced = FENCE.search(reply)
    text = fenced.group(1) if fenced else reply
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise UserError(f"reply rejected: not JSON ({exc.msg}, line {exc.lineno})") from None
    if not isinstance(data, dict):
        raise UserError("reply rejected: expected a JSON object")
    try:
        return parse_output(kind, data)
    except ValidationError as exc:
        raise UserError(f"reply rejected: {records.describe(exc)}") from None


def _reply_path(paths: StorePaths, ticket_id: str) -> Path:
    return paths.runtime / "replies" / f"{ticket_id}.json"


def complete(ticket_id: str, *, project: str | None) -> Done:
    """The `done` job: run the checks once (unless the reply is BLOCKED), commit, write the
    step's result and route it. Failing checks or a refused commit while `checks.turns`
    remain hand the step back to the session at SESSION, its hold kept (a refused commit
    past them fails the ticket); then the next step waits for a session, starts its
    worker, or the ticket merges or stops at a gate."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    job = steps.job_for(paths, slug, ticket_id)
    resolved = settings.load(paths, slug)
    with locked(steps.project_lock(paths, slug)):
        doc = _load(paths, slug, ticket_id)
        state = runtime.load_ticket_state(paths, ticket_id)
        hold = runtime.load_hold(paths, ticket_id)
        saved = _reply_path(paths, ticket_id)
        if not saved.exists() or hold is None:
            raise UserError(f"{ticket_id} has no reply to complete")
        step = hold.step
        kind = prompts.output_kind(step, resolved)
        output = parse_output(kind, json.loads(saved.read_text(encoding="utf-8")))
    ticket = doc.meta
    if ticket.folder is not Folder.in_process or ticket.step != step:
        saved.unlink(missing_ok=True)
        return Done(ticket_id, ticket.status, "gate", "changed while the step ran")
    role = resolved.role_of(step) or ""
    importance = ticket.importance.value
    provider = _provider(resolved, role, importance, hold.agent)
    pick = agents.pick_on(resolved, role, provider, importance=importance, loop=ticket.loop)
    spent = (utc_now() - hold.since).total_seconds()
    request = StepRequest(
        role=role,
        cwd=job.worktree,
        prompt="",
        output=kind,
        profile=prompts.profile(step, resolved),
        timeout_s=calls.step_timeout(resolved),
        log=paths.logs / f"{ticket_id}.log",
    )
    result = StepResult(output=output, duration_s=spent)
    ran = steps.Ran(pick, request, result, Usage(), ticket.loop, by="session")
    ready = steps.Ready(doc, state, resolved, step)
    if resolved.kind_of(step) == "edit":
        back = _check(job, ready, ran)
        if back is not None:
            return back
        try:
            failed = steps.commit_step(job, ready, ran, repair=False)
        except gitops.CommitFailed as exc:
            return _commit_refused(job, ready, exc)
        if failed is not None:
            return Done(ticket_id, failed.status, "gate", failed.reason)
        _committed(job, step, ran)
    end = steps.finish_step(job, ready, ran)
    saved.unlink(missing_ok=True)
    return _next(job, resolved, end)


def _check(job: steps.Job, ready: steps.Ready, ran: steps.Ran) -> Done | None:
    """Run the project's checks once through the shell adapter, as a worker's step does; a
    failure while fix turns remain hands the step back. None: go on to the commit."""
    resolved, step, ticket = ready.resolved, ready.step, ready.doc.meta
    output = ran.result.output
    blocked = isinstance(output, WorkOutput) and prompts.blocked_line(output.handoff)
    if blocked or not checks.wanted(resolved, ticket, step):
        return None
    turn = runtime.load_ticket_state(job.paths, job.ticket_id).session_turns
    shell = adapters.get("shell", runtime=job.paths.runtime)
    log = steps.next_log(job)
    before = set(gitops.untracked_files(job.worktree))
    steps.set_running(job, step, Running(role="test-runner", provider="shell", log=log))
    try:  # `ps` and the Live tab follow the checks, as a worker's (SP23)
        with checks.turn(job.paths, resolved):
            result = shell.run(checks.request(resolved, job.worktree, log))
    finally:
        steps.set_running(job, step, None)
    gitops.drop_untracked(job.worktree, keep=before)  # what the checks wrote is no work
    verdict, summary = checks.outcome(result)
    if not steps.record_check(job, step, turn, result, (verdict, summary), log):
        return _moved(job)
    if verdict == "pass":
        ran.checked = summary
        return None
    if verdict != "fail" or turn >= resolved.checks.turns:
        return None  # out of fix turns, or checks that could not run: the step goes on
    headline = redact(result.check_output).split("\n", 1)[0].strip() or summary
    return _hand_back(job, step, f"{CHECKS_FAILED}: {headline}", turns=turn + 1)


def _commit_refused(job: steps.Job, ready: steps.Ready, exc: gitops.CommitFailed) -> Done:
    """A refused commit goes back to the session with the hook's last lines while fix turns
    remain (one `checks.turns` budget with failing checks); then the ticket fails, as a
    worker's does, and its hold goes."""
    paths, ticket_id = job.paths, job.ticket_id
    lines = exc.output.strip().splitlines()
    reason = f"{COMMIT_REFUSED}: {lines[-1] if lines else exc}"
    turn = runtime.load_ticket_state(paths, ticket_id).session_turns
    if turn < ready.resolved.checks.turns:
        shown = "\n".join(lines[-HOOK_LINES:])
        output = redact(f"{reason}\n```text\n{shown}\n```")
        return _hand_back(job, ready.step, reason, turns=turn + 1, output=output)
    _reply_path(paths, ticket_id).unlink(missing_ok=True)
    status = steps.fail_ticket(paths, job.slug, ticket_id, reason)  # its hold goes there
    if status == workflow.FAILED:
        with locked(steps.project_lock(paths, job.slug)):
            state = runtime.load_ticket_state(paths, ticket_id)
            state.session_turns = 0
            runtime.save_ticket_state(paths, ticket_id, state)
    return Done(ticket_id, status, "gate", reason)


def _hand_back(
    job: steps.Job, step: str, reason: str, *, turns: int | None = None, output: str = ""
) -> Done:
    """Put the step back at SESSION with `reason` (`ticket.session`); the hold and slot stay
    with the session that fixes it, and the reply is spent."""
    paths = job.paths
    _reply_path(paths, job.ticket_id).unlink(missing_ok=True)
    with locked(steps.project_lock(paths, job.slug)):
        doc = _load(paths, job.slug, job.ticket_id)
        ticket = doc.meta
        if ticket.folder is not Folder.in_process or ticket.step != step:
            return Done(job.ticket_id, ticket.status, "gate", "changed while the step ran")
        if turns is not None:
            state = runtime.load_ticket_state(paths, job.ticket_id)
            state.session_turns = turns
            runtime.save_ticket_state(paths, job.ticket_id, state)
        if output:
            doc.sections["Check output"] = output
        before = ticket.status
        ticket.status = lifecycle.SESSION
        ticket.updated = utc_now()
        documents.save_ticket(paths.project(job.slug), doc)
        thread.event(paths, job.slug, ticket, "handed_back", reason, by="kengash")
        event = lifecycle.status_event(job.slug, ticket, before, reason)
        records.record(paths, f"kengash: {job.ticket_id} back to the session", event)
    return Done(job.ticket_id, lifecycle.SESSION, "fix", reason)


def _moved(job: steps.Job) -> Done:
    _reply_path(job.paths, job.ticket_id).unlink(missing_ok=True)
    status = _load(job.paths, job.slug, job.ticket_id).meta.status
    return Done(job.ticket_id, status, "gate", "changed while the step ran")


def _committed(job: steps.Job, step: str, ran: steps.Ran) -> None:
    """After the commit: checks that passed on it (so `run_tests` can reuse them) and no
    stale hook output."""
    paths = job.paths
    with locked(steps.project_lock(paths, job.slug)):
        doc = _load(paths, job.slug, job.ticket_id)
        shown = doc.sections.get("Check output", "")
        if shown.startswith(COMMIT_REFUSED):
            doc.sections["Check output"] = ""
            documents.save_ticket(paths.project(job.slug), doc)
        if ran.checked is not None:
            state = runtime.load_ticket_state(paths, job.ticket_id)
            head = gitops.head(job.worktree)
            state.checked = Checked(commit=head, step=step, summary=ran.checked)
            runtime.save_ticket_state(paths, job.ticket_id, state)


def _next(job: steps.Job, resolved: Settings, end: steps.JobEnd | None) -> Done:
    """After the step's result: the hold goes, the fix turns reset, and the ticket merges,
    stops at a gate, waits for a session at its next step, or starts that step's worker."""
    paths, ticket_id = job.paths, job.ticket_id
    with locked(steps.project_lock(paths, job.slug)):
        runtime.drop_hold(paths, ticket_id)
        state = runtime.load_ticket_state(paths, ticket_id)
        state.session_turns = 0
        runtime.save_ticket_state(paths, ticket_id, state)
        if end is None:
            return _route(job, resolved)
    end = steps.merge_now(job, end)
    if end.status == "done/merged":
        return Done(ticket_id, end.status, "merged", end.reason)
    if end.status == workflow.AWAITING_MERGE:
        return Done(ticket_id, end.status, "awaiting_merge", end.reason)
    return Done(ticket_id, end.status, "gate", end.reason)


def _route(job: steps.Job, resolved: Settings) -> Done:
    """The routed next step (the caller holds the project lock): a session step waits at
    SESSION; any other step, a solo escalation round or a wait for paths starts its worker."""
    paths, slug, ticket_id = job.paths, job.slug, job.ticket_id
    doc = _load(paths, slug, ticket_id)
    ticket = doc.meta
    step = ticket.step or ""
    worker_round = runtime.load_ticket_state(paths, ticket_id).worker_round
    if (
        ticket.status != steps.WAITING_PATHS
        and lifecycle.session_step(resolved, ticket, step)
        and not worker_round
    ):
        before = ticket.status
        ticket.status = lifecycle.SESSION
        ticket.updated = utc_now()
        documents.save_ticket(paths.project(slug), doc)
        reason = f"next step {step}"
        event = lifecycle.status_event(slug, ticket, before, reason)
        records.record(paths, f"kengash: {ticket_id} waits for a session", event)
        return Done(ticket_id, lifecycle.SESSION, "take", reason)
    controls.start_worker(paths, slug, ticket)
    records.record(paths, f"kengash: {ticket_id} {step} starts")
    return Done(ticket_id, ticket.status, "wait", f"{step} runs on a worker")


def release(ticket_id: str, *, claim: str, project: str | None) -> str:
    """Give the step back: the hold and its slot go, and the ticket waits at SESSION for any
    session to take."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    with locked(steps.project_lock(paths, slug)):
        doc = _load(paths, slug, ticket_id)
        ticket = doc.meta
        hold = _own_hold(paths, ticket, claim)
        if jobs.alive(paths, ticket_id) is not None:
            raise UserError(f"{ticket_id} is already submitted; run: kengash wait")
        runtime.drop_hold(paths, ticket_id)
        slots.release(paths, ticket_id)
        wait = lifecycle.SESSION_WAIT.format(id=ticket_id)
        if ticket.status != lifecycle.SESSION and ticket.sub_status not in GATES:
            before = ticket.status
            ticket.status = lifecycle.SESSION
            ticket.updated = utc_now()
            documents.save_ticket(paths.project(slug), doc)
            event = lifecycle.status_event(slug, ticket, before, f"released by {hold.agent}")
            records.record(paths, f"kengash: release {ticket_id}", event)
    return f"{ticket_id} released; {wait}"


def thread_of(ticket_id: str, *, project: str | None, open_only: bool = False) -> Thread:
    """A ticket's thread for `kengash thread`; `open_only` keeps unresolved findings'."""
    paths = StorePaths.default()
    slug, _ = records.locate_ticket(paths, ticket_id, project)
    entries = thread.load(paths, slug, ticket_id)
    keep = {item.id for item in thread.unresolved(entries)}
    shown = [e for e in entries if not open_only or e.finding in keep]
    return Thread(ticket_id, slug, shown, thread.history_lines(entries, open_only=open_only))


def _load(paths: StorePaths, slug: str, ticket_id: str) -> Doc[Ticket]:
    path = documents.find_ticket(paths.project(slug), ticket_id)
    if path is None:
        raise UserError(f"unknown ticket: {ticket_id}")
    return documents.load_ticket(path)
