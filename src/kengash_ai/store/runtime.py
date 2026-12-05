"""Engine bookkeeping under runtime/ (SP3 spec §4): slots, claims, flags, workers, ticket
state, conductor pings and wait cursors, repo trust, loop leases (SP11)."""

import threading
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from kengash_ai.model import (
    Claims,
    ConductorPing,
    HarvestCursors,
    HarvestEntry,
    JournalCursor,
    KengashError,
    LoopLease,
    RelayIntent,
    SessionHold,
    SlotTable,
    TicketState,
    Trust,
    UiRecord,
    ViewerRecord,
    WorkerRecord,
    utc_now,
)
from kengash_ai.store.files import atomic_write
from kengash_ai.store.paths import StorePaths

PAUSE = "pause"
PARK = "park"
_WORKER_LOCK = threading.Lock()  # the heartbeat thread and the step loop share a record


@dataclass(frozen=True)
class Pause:
    """Pause flags: `everything`, or single projects."""

    everything: bool = False
    projects: frozenset[str] = frozenset()

    def covers(self, slug: str) -> bool:
        return self.everything or slug in self.projects


def load_slots(paths: StorePaths) -> SlotTable:
    return _load(paths.slots, SlotTable)


def save_slots(paths: StorePaths, table: SlotTable) -> None:
    _save(paths.slots, table)


def load_relay(paths: StorePaths) -> RelayIntent:
    return _load(paths.relay, RelayIntent)


def save_relay(paths: StorePaths, intent: RelayIntent) -> None:
    _save(paths.relay, intent)


def harvest_entries(paths: StorePaths) -> list[tuple[str, HarvestEntry]]:
    """Text waiting for the harvest job, oldest first; an unreadable file is left out."""
    found: list[tuple[str, HarvestEntry]] = []
    for path in sorted(paths.harvest.glob("*.json")) if paths.harvest.is_dir() else []:
        try:
            found.append((path.stem, HarvestEntry.model_validate_json(path.read_bytes())))
        except (OSError, ValidationError):
            continue
    return found


def save_harvest(paths: StorePaths, name: str, entry: HarvestEntry) -> None:
    _save(paths.harvest / f"{name}.json", entry)


def drop_harvest(paths: StorePaths, name: str) -> None:
    (paths.harvest / f"{name}.json").unlink(missing_ok=True)


def load_harvest_cursors(paths: StorePaths) -> HarvestCursors:
    return _load(paths.harvest_cursors, HarvestCursors)


def save_harvest_cursors(paths: StorePaths, cursors: HarvestCursors) -> None:
    _save(paths.harvest_cursors, cursors)


def load_claims(paths: StorePaths) -> Claims:
    return _load(paths.claims, Claims)


def save_claims(paths: StorePaths, claims: Claims) -> None:
    _save(paths.claims, claims)


def load_trust(paths: StorePaths) -> Trust:
    return _load(paths.trust, Trust)


def save_trust(paths: StorePaths, trust: Trust) -> None:
    _save(paths.trust, trust)


def load_worker(paths: StorePaths, worker_id: str) -> WorkerRecord | None:
    path = paths.workers / f"{worker_id}.json"
    return _load(path, WorkerRecord) if path.exists() else None


def load_workers(paths: StorePaths) -> list[WorkerRecord]:
    if not paths.workers.is_dir():
        return []
    return [_load(path, WorkerRecord) for path in sorted(paths.workers.glob("*.json"))]


def save_worker(paths: StorePaths, record: WorkerRecord) -> None:
    with _WORKER_LOCK:
        _save(paths.workers / f"{record.id}.json", record)


def drop_worker(paths: StorePaths, worker_id: str) -> None:
    with _WORKER_LOCK:
        (paths.workers / f"{worker_id}.json").unlink(missing_ok=True)


def load_hold(paths: StorePaths, ticket_id: str) -> SessionHold | None:
    """The session hold on a ticket (SP23); None when there is none or it cannot be read."""
    return _hold(paths.holds / f"{ticket_id}.json")


def _hold(path: Path) -> SessionHold | None:
    if not path.exists():
        return None
    try:
        return _load(path, SessionHold)
    except (KengashError, OSError):  # a hold nobody can read holds no ticket
        return None


def load_holds(paths: StorePaths) -> list[SessionHold]:
    if not paths.holds.is_dir():
        return []
    found = [_hold(path) for path in sorted(paths.holds.glob("*.json"))]
    return [hold for hold in found if hold is not None]


def save_hold(paths: StorePaths, hold: SessionHold) -> None:
    _save(paths.holds / f"{hold.ticket}.json", hold)  # atomic_write makes the file 0600


def drop_hold(paths: StorePaths, ticket_id: str) -> None:
    (paths.holds / f"{ticket_id}.json").unlink(missing_ok=True)


def load_viewer(paths: StorePaths, key: str) -> ViewerRecord | None:
    """A viewer tab's record (SP13); None when missing or unreadable."""
    path = paths.viewers / f"{key}.json"
    try:
        return _load(path, ViewerRecord) if path.exists() else None
    except (OSError, KengashError):  # a damaged record holds no tab
        return None


def save_viewer(paths: StorePaths, record: ViewerRecord) -> None:
    _save(paths.viewers / f"{record.key}.json", record)


def drop_viewer(paths: StorePaths, key: str) -> None:
    (paths.viewers / f"{key}.json").unlink(missing_ok=True)


def beat(paths: StorePaths, worker_id: str) -> None:
    """Refresh a worker's heartbeat; nothing happens when it has no record."""
    _update_worker(paths, worker_id, heartbeat=utc_now())


def set_worker_step(paths: StorePaths, worker_id: str, step: str | None) -> None:
    _update_worker(paths, worker_id, step=step)


def load_ticket_state(paths: StorePaths, ticket_id: str) -> TicketState:
    return _load(paths.ticket_states / f"{ticket_id}.json", TicketState)


def save_ticket_state(paths: StorePaths, ticket_id: str, state: TicketState) -> None:
    _save(paths.ticket_states / f"{ticket_id}.json", state)


def drop_ticket_state(paths: StorePaths, ticket_id: str) -> None:
    (paths.ticket_states / f"{ticket_id}.json").unlink(missing_ok=True)


def set_park(paths: StorePaths, ticket_id: str, *, on: bool) -> None:
    """Ask a running worker to park its ticket before the next step, or take that back."""
    flag = paths.flags / f"{PARK}-{ticket_id}"
    if on:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    else:
        flag.unlink(missing_ok=True)


def park_requested(paths: StorePaths, ticket_id: str) -> bool:
    return (paths.flags / f"{PARK}-{ticket_id}").exists()


def save_ping(paths: StorePaths, ping: ConductorPing) -> None:
    _save(paths.conductors / f"{ping.pid}.json", ping)


def load_pings(paths: StorePaths) -> list[ConductorPing]:
    """Every conductor ping on record, newest first."""
    if not paths.conductors.is_dir():
        return []
    pings = [
        _load(path, ConductorPing)
        for path in paths.conductors.glob("*.json")
        if not path.name.startswith("cursor-")
    ]
    return sorted(pings, key=lambda ping: ping.time, reverse=True)


def load_lease(paths: StorePaths, pid: int) -> LoopLease | None:
    """The lease on `pid`; None when there is none or its file cannot be read."""
    return _lease(paths.loops / f"{pid}.json")


def load_leases(paths: StorePaths) -> list[LoopLease]:
    """Every readable loop lease, by pid. A damaged or newer-format file is skipped: a lease
    nobody can read holds no loop, and it must not stop every loop command (SP11)."""
    if not paths.loops.is_dir():
        return []
    found = [_lease(path) for path in paths.loops.glob("*.json")]
    return sorted((lease for lease in found if lease is not None), key=lambda lease: lease.pid)


def _lease(path: Path) -> LoopLease | None:
    if not path.exists():
        return None
    try:
        return _load(path, LoopLease)
    except (KengashError, OSError):
        return None


def save_lease(paths: StorePaths, lease: LoopLease) -> None:
    _save(paths.loops / f"{lease.pid}.json", lease)


def drop_lease(paths: StorePaths, pid: int) -> None:
    (paths.loops / f"{pid}.json").unlink(missing_ok=True)


def load_ui(paths: StorePaths) -> UiRecord | None:
    return _load(paths.ui_file, UiRecord) if paths.ui_file.exists() else None


def save_ui(paths: StorePaths, record: UiRecord) -> None:
    """Save the UI record readable by the user only: it holds the run's token."""
    _save(paths.ui_file, record)
    paths.ui_file.chmod(0o600)


def drop_ui(paths: StorePaths) -> None:
    paths.ui_file.unlink(missing_ok=True)


def load_cursor(paths: StorePaths, scope: str) -> JournalCursor | None:
    path = paths.conductors / f"cursor-{scope}.json"
    return _load(path, JournalCursor) if path.exists() else None


def save_cursor(paths: StorePaths, scope: str, cursor: JournalCursor) -> None:
    _save(paths.conductors / f"cursor-{scope}.json", cursor)


def pause_state(paths: StorePaths) -> Pause:
    """`flags/pause` pauses everything; `flags/pause-<slug>` pauses one project."""
    if not paths.flags.is_dir():
        return Pause()
    names = {flag.name for flag in paths.flags.iterdir()}
    prefix = f"{PAUSE}-"
    projects = frozenset(name.removeprefix(prefix) for name in names if name.startswith(prefix))
    return Pause(PAUSE in names, projects)


def set_pause(paths: StorePaths, slug: str | None, *, on: bool) -> None:
    """Pause or resume one project, or everything when `slug` is None."""
    flag = paths.flags / (PAUSE if slug is None else f"{PAUSE}-{slug}")
    if on:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    else:
        flag.unlink(missing_ok=True)


def _update_worker(paths: StorePaths, worker_id: str, **changes: object) -> None:
    with _WORKER_LOCK:
        path = paths.workers / f"{worker_id}.json"
        if not path.exists():
            return
        record = _load(path, WorkerRecord).model_copy(update=changes)
        _save(path, record)


def _load[M: BaseModel](path: Path, model: type[M]) -> M:
    if not path.exists():
        return model()
    try:
        return model.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        problem = exc.errors()[0]["msg"]
        raise KengashError(f"{path}: damaged runtime file ({problem}); delete it to reset") from exc


def _save(path: Path, data: BaseModel) -> None:
    atomic_write(path, data.model_dump_json(indent=2) + "\n")
