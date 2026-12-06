"""Loop leases: at most one live loop covers a project (SP11 spec §4, SP23).

A lease names the conductor running a loop and the projects it holds (`projects`); a claim
over every project takes the free ones and skips those another live loop holds. A lease
from before SP23 has no `projects`: with `project=None` it covers every project. It is live
while its process runs under the name it had at claim time and was seen within
LOOP_STALE_S; `wait` and `next` refresh it. Writes happen under `locks/loops.lock`, so a
claim and a release are ordered."""

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime

from kengash_ai import journal
from kengash_ai.model import Event, KengashError, LoopBusy, LoopLease, utc_now
from kengash_ai.ops import lifecycle, records
from kengash_ai.ops.conductors import Conductor, process_name
from kengash_ai.store import runtime
from kengash_ai.store.locks import locked
from kengash_ai.store.paths import StorePaths

LOOP_STALE_S = 3600  # a conductor silent this long may be taken over
LOCK = "loops.lock"


def scope_name(project: str | None) -> str:
    """How messages name a lease's scope."""
    return project or "all projects"


def is_live(lease: LoopLease, now: datetime) -> bool:
    """Seen within LOOP_STALE_S, and its process still runs under the recorded name."""
    if (now - lease.seen).total_seconds() >= LOOP_STALE_S:
        return False
    if not lifecycle.pid_alive(lease.pid):
        return False
    return not lease.command or process_name(lease.pid) == lease.command


def live(paths: StorePaths) -> list[LoopLease]:
    """Every live lease, the most recently seen first; writes nothing."""
    now = utc_now()
    found = [lease for lease in runtime.load_leases(paths) if is_live(lease, now)]
    return sorted(found, key=lambda lease: lease.seen, reverse=True)


def describe(lease: LoopLease, now: datetime) -> str:
    """`<agent> pid <pid> on <scope>, seen <age>`."""
    seconds = (now - lease.seen).total_seconds()
    age = "just now" if seconds < 60 else f"{int(seconds // 60)} min ago"
    return f"{lease.agent} pid {lease.pid} on {scope_name(lease.project)}, seen {age}"


@contextmanager
def guarded(paths: StorePaths) -> Iterator[None]:
    """Hold the lease lock: claims, releases and refreshes never interleave."""
    with locked(paths.locks / LOCK):
        yield


@dataclass
class LeaseClaim:
    new: bool  # False: the conductor's own lease, refreshed with the same projects
    held: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (slug, `describe(holder)`)


def covers(lease: LoopLease) -> list[str] | None:
    """The projects `lease` holds; None for a lease from before SP23 over every project."""
    if lease.projects:
        return list(lease.projects)
    return [lease.project] if lease.project else None


def holder(paths: StorePaths, slug: str, me: Conductor) -> LoopLease | None:
    """Another conductor's live lease covering `slug`, the most recently seen first."""
    return _holder(runtime.load_leases(paths), slug, me, utc_now())


def check(paths: StorePaths, project: str | None, me: Conductor) -> None:
    """Raise LoopBusy when another conductor's live lease holds every project of `project`'s
    scope."""
    now = utc_now()
    found = runtime.load_leases(paths)
    holders = [_holder(found, slug, me, now) for slug in records.scope(paths, project)]
    first = next((one for one in holders if one is not None), None)
    if first is not None and all(holders):
        raise _busy(first)


def claim(
    paths: StorePaths, project: str | None, me: Conductor, *, take_over: bool = False
) -> LeaseClaim:
    """Take or refresh `me`'s lease over every free project of `project`'s scope (None:
    every project). Leases that are not live go first, journaled `gone`; a project another
    conductor's live lease holds is skipped, or with `take_over` moved off that lease
    (journaled `taken_over` when it is left with none). LoopBusy only when nothing is free.
    `new` is True when the lease is new or holds a different set (journaled `loop.started`)."""
    with guarded(paths):
        now = utc_now()
        for lease in runtime.load_leases(paths):
            if lease.pid != me.pid and not is_live(lease, now):
                ended(paths, lease, "gone")
        found = runtime.load_leases(paths)
        held: list[str] = []
        skipped: list[tuple[str, str]] = []
        first: LoopLease | None = None
        for slug in records.scope(paths, project):
            other = _holder(found, slug, me, now)
            if other is None or take_over:
                if other is not None:
                    _take(paths, other, slug)
                    found = runtime.load_leases(paths)
                held.append(slug)
            else:
                first = first or other
                skipped.append((slug, describe(other, now)))
        if not held and first is not None:
            raise _busy(first)
        own = _own(paths, me)
        stale = runtime.load_lease(paths, me.pid)
        if own is None and stale is not None:
            ended(paths, stale, "gone")  # our pid once belonged to another program
        was = covers(own) if own is not None else None
        same = (
            own is not None and own.project == project and was is not None and sorted(was) == held
        )
        started = own.started if own is not None and same else now
        lease = LoopLease(
            pid=me.pid,
            agent=me.agent,
            command=me.command,
            project=project,
            projects=held,
            started=started,
            seen=now,
        )
        runtime.save_lease(paths, lease)
        if not same:
            event = {
                "type": "loop.started",
                "project": project,
                "projects": held,
                "pid": me.pid,
                "agent": me.agent,
            }
            journal.append(paths, Event.model_validate(event))
        return LeaseClaim(not same, held, skipped)


def refresh(paths: StorePaths, me: Conductor) -> None:
    """Mark `me`'s lease seen now, and add the projects of its scope that became free or
    were registered since; nothing happens without a lease (one taken over stays gone)."""
    with guarded(paths):
        own = _own(paths, me)
        if own is None:
            return
        update: dict[str, object] = {"seen": utc_now()}
        if own.projects:
            now = utc_now()
            found = runtime.load_leases(paths)
            with suppress(KengashError):  # a removed project: keep what is held
                free = [
                    slug
                    for slug in records.scope(paths, own.project)
                    if slug not in own.projects and _holder(found, slug, me, now) is None
                ]
                update["projects"] = sorted([*own.projects, *free])
        runtime.save_lease(paths, own.model_copy(update=update))


def loop_scope(paths: StorePaths, project: str | None, me: Conductor) -> str | None:
    """What a detected conductor's `wait`, `next` and bare `take` cover when no `-p` or
    `--all` names a scope (ruling R24): its own lease's scope, whatever folder it runs in,
    so a session that `cd`s into a ticket's worktree never narrows its loop. A named scope
    is the user's word and is used as given. Any other caller gets `project`."""
    own = _own(paths, me) if me.detected else None
    return project if own is None else own.project


def own_lease(paths: StorePaths, me: Conductor) -> LoopLease | None:
    """`me`'s lease, if it holds one."""
    return _own(paths, me)


def ended(paths: StorePaths, lease: LoopLease, reason: str) -> None:
    """Drop `lease` and journal `loop.ended` with `reason`; the caller holds the lock."""
    runtime.drop_lease(paths, lease.pid)
    _ended(paths, lease, reason)


def _busy(lease: LoopLease) -> LoopBusy:
    """The refusal naming the conductor that holds the scope, and how to free a dead one."""
    return LoopBusy(
        f"loop running: {describe(lease, utc_now())}; "
        "if that loop has ended: kengash loop claim --take-over"
    )


def _own(paths: StorePaths, me: Conductor) -> LoopLease | None:
    """The lease on `me`'s pid, unless that pid belonged to another program then."""
    lease = runtime.load_lease(paths, me.pid)
    if lease is None or (lease.command and me.command and lease.command != me.command):
        return None
    return lease


def _holder(found: list[LoopLease], slug: str, me: Conductor, now: datetime) -> LoopLease | None:
    """The most recently seen live lease of another conductor that covers `slug`."""
    holders = [
        lease
        for lease in found
        if lease.pid != me.pid
        and is_live(lease, now)
        and ((held := covers(lease)) is None or slug in held)
    ]
    return max(holders, key=lambda lease: lease.seen, default=None)


def _take(paths: StorePaths, lease: LoopLease, slug: str) -> None:
    """Move `slug` off `lease`; a lease left with no project, or one over every project
    from before SP23, ends."""
    held = covers(lease)
    if held is None or len(held) <= 1:
        ended(paths, lease, "taken_over")
    else:
        left = [one for one in held if one != slug]
        runtime.save_lease(paths, lease.model_copy(update={"projects": left}))


def _ended(paths: StorePaths, lease: LoopLease, reason: str) -> None:
    event = {
        "type": "loop.ended",
        "project": lease.project,
        "pid": lease.pid,
        "agent": lease.agent,
        "reason": reason,
    }
    journal.append(paths, Event.model_validate(event))
