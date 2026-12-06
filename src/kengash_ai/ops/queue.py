"""What can start now: ready tickets that pass the scheduler's rules (SP3 spec §7)."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache

from kengash_ai import scheduler, settings, workflow
from kengash_ai.model import Doc, Folder, Gate, Mode, ProviderStatus, Settings, Ticket, split_cli
from kengash_ai.ops import agents, conductors, leases, lifecycle, records, slots, waiting
from kengash_ai.ops.workspace import GATES
from kengash_ai.store import runtime
from kengash_ai.store.paths import StorePaths

SESSION = "session"  # the provider of a solo ticket's read or edit step: the conductor itself
# run_tests steps, the user's approval and a solo session's step take no worker slot
NO_SLOT = ("shell", "user", SESSION)
STUCK_MIN = 3


@dataclass
class NextTicket:
    id: str
    project: str
    importance: str
    step: str
    provider: str  # a worker's provider, `session`, or a lead helper's provider (SP23)
    title: str
    mode: Mode = "team"
    model: str | None = None  # a lead helper's model; None: its provider's default
    resume: bool = False  # claimed already: a session takes it (again)
    session: bool = False  # a session runs the step: the conductor (solo) or a helper (lead)


@dataclass(frozen=True)
class Stuck:
    """A ticket at a gate or parked with many unfinished tickets behind it (SP18 spec §3.8)."""

    id: str
    project: str
    status: str
    behind: int


@dataclass
class Queue:
    runnable: list[NextTicket] = field(default_factory=list)
    held_back: dict[str, str] = field(default_factory=dict)
    blocked: int = 0
    running: int = 0
    gates: int = 0
    paused: int = 0
    stuck: list[Stuck] = field(default_factory=list)
    scope: str = ""  # the slug covered, or `all` (SP23)


def stuck(docs: Mapping[str, Doc[Ticket]], slug: str) -> list[Stuck]:
    """Tickets that need someone and hold at least STUCK_MIN others back, most first."""
    unfinished = {key: doc.meta for key, doc in docs.items() if doc.meta.folder is not Folder.done}
    graph = {key: list(meta.depends_on) for key, meta in unfinished.items()}
    waiting = scheduler.behind(graph)
    found = [
        Stuck(key, slug, meta.status, len(waiting[key]))
        for key, meta in unfinished.items()
        if len(waiting[key]) >= STUCK_MIN and _needs_someone(meta)
    ]
    return sorted(found, key=lambda item: (-item.behind, item.id))


def _needs_someone(ticket: Ticket) -> bool:
    if ticket.folder is Folder.in_process:
        return ticket.sub_status in GATES
    return ticket.status == "in_queue/parked"


def next_tickets(project: str | None = None, *, keep_lease: bool = False) -> Queue:
    """Tickets to start now, in start order: of every project, or of the named one; with
    `keep_lease` (a scope from the folder), a conductor that holds a loop lease gets its
    lease's scope (ruling R24). Dead workers are failed first and the conductor is pinged."""
    paths = StorePaths.default()
    waiting.check_workers(paths)
    me = conductors.conductor()
    if keep_lease:
        project = leases.loop_scope(paths, project, me)
    waiting.ping(paths, project, me)
    found = compute(paths, project)
    found.scope = project or "all"
    return found


def compute(paths: StorePaths, project: str | None) -> Queue:
    """What `next_tickets` lists, read without side effects: no worker check, no ping, so
    it runs safely under the lease lock (SP11 spec §4.6)."""
    machine = settings.load(paths)
    pause = runtime.pause_state(paths)
    found = Queue()
    candidates: list[scheduler.Candidate] = []
    busy: list[scheduler.Busy] = []
    limits: dict[str, scheduler.Limits] = {}
    starts: dict[str, NextTicket] = {}
    resumed: list[NextTicket] = []
    helper = cache(_conductor_provider)  # asked only for a lead ticket's session step
    for slug in records.scope(paths, project):
        resolved = settings.load(paths, slug)
        limits[slug] = _limits(resolved)
        docs = records.project_tickets(paths, slug)
        found.stuck += stuck(docs, slug)
        weights = scheduler.chain_weights(
            {
                doc.meta.id: doc.meta.depends_on
                for doc in docs.values()
                if doc.meta.folder is not Folder.done
            }
        )
        for doc in docs.values():
            ticket = doc.meta
            if ticket.folder is Folder.in_process:
                if lifecycle.holds_paths(resolved, ticket):
                    busy.append(scheduler.Busy(ticket.id, slug, tuple(ticket.touches)))
                _count(found, ticket.sub_status)
                if ticket.step is not None and _resumable(paths, resolved, ticket):
                    if pause.covers(slug):
                        found.held_back[ticket.id] = "paused"
                    else:
                        line = _line(resolved, ticket, slug, ticket.step, helper)
                        line.resume = True
                        resumed.append(line)
            elif ticket.status == "in_queue/blocked":
                found.blocked += 1
            elif ticket.status == "in_queue/ready":
                step, problem = _start(resolved, ticket, paused=pause.covers(slug))
                if step is None:
                    found.held_back[ticket.id] = problem
                    continue
                line = _line(resolved, ticket, slug, step, helper)
                starts[ticket.id] = line
                slot = None if line.provider in NO_SLOT else line.provider
                touches = tuple(ticket.touches)
                hitl = ticket.gate is Gate.hitl
                editing = workflow.edit_phase(resolved, ticket.workflow, step, hitl=hitl)
                candidates.append(
                    scheduler.Candidate(
                        ticket.id,
                        slug,
                        ticket.importance,
                        ticket.created,
                        touches,
                        slot,
                        editing,
                        weights.get(ticket.id, 0),
                    )
                )
    table = runtime.load_slots(paths)  # a dead session's slot holds nothing back (SP23)
    held = [scheduler.Held(e.project, e.provider) for e in table.held if not slots.gone(e)]
    claims = runtime.load_claims(paths).last
    selection = scheduler.select(candidates, busy, held, _limits(machine), limits, claims)
    found.held_back |= selection.held_back
    found.runnable = [*resumed, *(starts[candidate.id] for candidate in selection.chosen)]
    return found


def _resumable(paths: StorePaths, resolved: Settings, ticket: Ticket) -> bool:
    """A claimed ticket a session takes (SP23 spec §6.3): one waiting at SESSION, or one at a
    session step whose holder's process is gone."""
    if ticket.status == lifecycle.SESSION:
        return True
    if ticket.sub_status in (*GATES, "paused") or ticket.step is None:
        return False
    if not lifecycle.session_step(resolved, ticket, ticket.step):
        return False
    hold = runtime.load_hold(paths, ticket.id)
    return hold is not None and not lifecycle.pid_alive(hold.pid)


def _line(
    resolved: Settings,
    ticket: Ticket,
    slug: str,
    step: str,
    helper: Callable[[], str | None],
) -> NextTicket:
    """What `next` lists for a ticket starting `step`: the worker's provider; `session` for a
    solo session step; for a lead one the helper's provider and model, on the conductor's own
    provider (SP23 spec §6.1), or as a worker would pick when the caller runs no agent."""
    importance = ticket.importance.value
    mode = lifecycle.mode_of(resolved, ticket)
    line = NextTicket(ticket.id, slug, importance, step, "", ticket.title, mode)
    role = resolved.role_of(step)
    if role is None or not lifecycle.session_step(resolved, ticket, step):
        line.provider = _provider(resolved, step, importance)
    elif mode == "solo":
        line.provider, line.session = SESSION, True
    else:
        line.session = True
        on = helper()
        found = (
            agents.pick_on(resolved, role, on, importance=importance, loop=ticket.loop)
            if on is not None
            else agents.pick(resolved, role, _usable, importance=importance, loop=ticket.loop)
        )
        line.provider, line.model = found.provider, found.model
    return line


def _conductor_provider() -> str | None:
    return conductors.provider_of(conductors.conductor().agent)


def _usable(provider: str) -> ProviderStatus:
    """Every provider as usable: `next` detects no CLI (a worker checks at its start)."""
    return ProviderStatus(name=provider, installed=True, signed_in=True)


def _start(resolved: Settings, ticket: Ticket, *, paused: bool) -> tuple[str | None, str]:
    """The step a claim would start with, or None and the reason the ticket waits."""
    if paused:
        return None, "paused"
    if ticket.workflow not in resolved.workflows:
        return None, f"settings have no workflow {ticket.workflow!r}"
    decision = workflow.before(resolved, lifecycle.progress_of(resolved, ticket)).decision
    if isinstance(decision, workflow.Run):
        return decision.step, ""
    if isinstance(decision, workflow.Halt) and decision.approval == "approve_step":
        return "approve", ""
    return None, decision.reason if isinstance(decision, workflow.Halt) else "every step passed"


def _provider(resolved: Settings, step: str, importance: str | None = None) -> str:
    """The CLI a step runs on: a provider, `shell`, or `user` for the approval step."""
    role = resolved.role_of(step)
    if role is None:
        return "user"
    provider, _ = split_cli(resolved.agents[role].cli_for(importance))
    return provider


def _limits(resolved: Settings) -> scheduler.Limits:
    return scheduler.Limits(
        resolved.sessions.max, resolved.sessions.per_provider, lifecycle.path_policy(resolved)
    )


def _count(found: Queue, sub_status: str) -> None:
    if sub_status in GATES:
        found.gates += 1
    elif sub_status == "paused":
        found.paused += 1
    else:
        found.running += 1
