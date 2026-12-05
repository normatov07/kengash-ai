"""What the engine's use cases share: step statuses and their events, workflow progress
on tickets, and whether a worker is alive."""

import contextlib
import os
from dataclasses import replace

from kengash_ai import scheduler, workflow
from kengash_ai.model import Doc, Event, Folder, Gate, Mode, Settings, Ticket, TicketState

DEAD_AFTER_S = 120  # a worker heartbeats every 15 s
# a solo or lead ticket waits here for a session to `kengash take` its read or edit step; it
# holds its paths and is not a user gate (SP23 spec §6.3)
SESSION = "in_process/session"
SESSION_WAIT = "waiting for a session: kengash take {id}"  # the reason a ticket waits there
PARKED = workflow.PARKED
SESSION_KINDS = ("read", "edit")  # the step kinds a solo or lead session runs itself

EVENT_TYPES = {
    "needs_approval": "ticket.needs_approval",
    "stalled": "ticket.stalled",
    "failed": "ticket.failed",
    "awaiting_merge": "ticket.awaiting_merge",
    "paused": "ticket.paused",
    "merged": "ticket.merged",
    "session": "ticket.session",
}


# in_process sub-statuses whose ticket lets its paths go: no worker writes its branch now
RELEASED = ("needs_approval", "stalled", "failed", "paused", "waiting_paths")


def path_policy(resolved: Settings) -> scheduler.PathPolicy:
    """What this scope lets two editing tickets share (SP17 spec §3.5)."""
    return scheduler.PathPolicy(tuple(resolved.paths.shared), resolved.paths.max_overlap)


def holds_paths(resolved: Settings, ticket: Ticket) -> bool:
    """The ticket keeps other writers off its `touches` (SP16 spec §3.7): it is in_process in
    its workflow's editing phase and not at a gate, or it is awaiting its merge."""
    if ticket.folder is not Folder.in_process:
        return False
    if ticket.sub_status == "awaiting_merge":
        return True
    if ticket.sub_status in RELEASED:
        return False
    hitl = ticket.gate is Gate.hitl
    return workflow.edit_phase(resolved, ticket.workflow, ticket.step, hitl=hitl)


def mode_of(resolved: Settings, ticket: Ticket) -> Mode:
    """How the ticket runs: the mode it recorded at its first claim, else the scope's."""
    return ticket.mode or resolved.mode


def session_step(resolved: Settings, ticket: Ticket, step: str) -> bool:
    """`step` runs in a session, not a worker: a solo or lead ticket's read or edit step."""
    return mode_of(resolved, ticket) in ("solo", "lead") and resolved.kind_of(step) in SESSION_KINDS


def park(ticket: Ticket) -> None:
    """Park the ticket: it gives up its mode, so its next claim takes the scope's mode then
    (SP23: a ticket keeps its mode until it merges or is parked)."""
    ticket.status = PARKED
    ticket.mode = None


def worker_round(resolved: Settings, ticket: Ticket, step: str) -> bool:
    """A fresh round of `step` at a cap runs on a worker: the solo session cannot change its
    model to the role's `escalate` models (SP23 spec §6.4). The caller sets
    `TicketState.worker_round` from it on every routed run, so the flag lives one round."""
    agent = resolved.agents.get(resolved.role_of(step) or "")
    solo_edit = mode_of(resolved, ticket) == "solo" and resolved.kind_of(step) == "edit"
    return solo_edit and agent is not None and bool(agent.escalate)


def step_status(resolved: Settings, step: str) -> str:
    """The sub-status shown while `step` runs (`status.names`)."""
    return f"in_process/{resolved.status.names.get(step, step)}"


def status_event(
    slug: str,
    ticket: Ticket,
    before: str,
    reason: str,
    *,
    by: str = "kengash",
    kind: str | None = None,
    approval: str | None = None,
) -> Event:
    """The journal event for the status `ticket` just reached; `kengash wait` reads it.
    `approval` names what a gate waits for (`dispute`), so a notice can say how to rule."""
    kind = kind or EVENT_TYPES.get(ticket.sub_status, "ticket.moved")
    data: dict[str, object] = {
        "type": kind,
        "project": slug,
        "ticket": ticket.id,
        "status": ticket.status,
        "loop": ticket.loop,
        "loop_max": ticket.loop_max,
        "reason": reason,
        "by": by,
    }
    if approval is not None:
        data["approval"] = approval
    if kind == "ticket.moved":
        data |= {"from": before, "to": ticket.status, "why": reason}
    return Event.model_validate(data)


def pid_alive(pid: int) -> bool:
    """True while `pid` runs; a child of this process that exited is reaped first."""
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def progress_for(resolved: Settings, ticket: Ticket, state: TicketState) -> workflow.Progress:
    return replace(
        progress_of(resolved, ticket),
        streaks=state.streaks,
        plan_rounds=state.plan_rounds,
        escalated=state.escalated,
    )


def apply_progress(
    resolved: Settings, doc: Doc[Ticket], state: TicketState, progress: workflow.Progress
) -> None:
    """Store a routed progress on the ticket and its engine state."""
    ticket = doc.meta
    ticket.step = progress.step
    ticket.loop = progress.loop
    ticket.loop_max = progress.loop_max
    if progress.tokens_max != (ticket.tokens_max or resolved.tokens.per_ticket_max):
        ticket.tokens_max = progress.tokens_max
    state.streaks = {step: dict(counts) for step, counts in progress.streaks.items()}
    state.plan_rounds = progress.plan_rounds
    state.escalated = progress.escalated


def progress_of(resolved: Settings, ticket: Ticket) -> workflow.Progress:
    """The ticket's place in its workflow; a ticket that never ran starts at the first step."""
    hitl = ticket.gate is Gate.hitl
    first = workflow.first_step(resolved, ticket.workflow, hitl=hitl)
    return workflow.Progress(
        workflow=ticket.workflow,
        hitl=hitl,
        step=ticket.step or first,
        loop=ticket.loop,
        loop_max=ticket.loop_max,
        tokens=ticket.tokens,
        tokens_max=ticket.tokens_max or resolved.tokens.per_ticket_max,
    )
