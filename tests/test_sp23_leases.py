"""Loop locks per project: a global claim takes the free projects (SP23)."""

import os
from datetime import date
from pathlib import Path

import pytest

from kengash_ai import journal
from kengash_ai.model import Event, LoopBusy, LoopLease, ProjectEntry, Registry
from kengash_ai.ops import conductors, leases, queue, relay, waiting
from kengash_ai.ops.conductors import Conductor, process_name
from kengash_ai.ops.queue import Queue
from kengash_ai.store import StorePaths, runtime
from kengash_ai.store.registry import load_registry, save_registry


def _me(pid: int, agent: str = "claude") -> Conductor:
    return Conductor(pid, agent, process_name(pid) or "", True)


ME = _me(os.getpid())
OTHER = _me(os.getppid(), "codex")  # alive for the whole test run


def _register(paths: StorePaths, *slugs: str) -> None:
    registry = load_registry(paths)
    for slug in slugs:
        registry.projects[slug] = ProjectEntry(path=Path("/nowhere") / slug, added=date.today())
    save_registry(paths, Registry(projects=registry.projects))


def _hold(
    paths: StorePaths, who: Conductor, project: str | None, projects: list[str] | None = None
) -> None:
    lease = LoopLease(
        pid=who.pid,
        agent=who.agent,
        command=who.command,
        project=project,
        projects=projects if projects is not None else ([project] if project else []),
    )
    runtime.save_lease(paths, lease)


@pytest.fixture
def two(store_paths: StorePaths) -> StorePaths:
    _register(store_paths, "p1", "p2")
    return store_paths


def test_global_claim_skips_a_project_another_loop_holds(two: StorePaths) -> None:
    _hold(two, OTHER, "p1")
    result = leases.claim(two, None, ME)
    assert result.new and result.held == ["p2"]
    assert result.skipped[0][0] == "p1" and "codex" in result.skipped[0][1]
    own = runtime.load_lease(two, ME.pid)
    assert own is not None and (own.project, own.projects) == (None, ["p2"])


def test_claim_with_nothing_free_is_busy(two: StorePaths) -> None:
    _hold(two, OTHER, "p1")
    with pytest.raises(LoopBusy) as caught:
        leases.claim(two, "p1", ME)
    assert caught.value.exit_code == 6
    _hold(two, OTHER, None, ["p1", "p2"])
    with pytest.raises(LoopBusy):
        leases.claim(two, None, ME)
    with pytest.raises(LoopBusy):
        leases.check(two, None, ME)
    assert runtime.load_lease(two, ME.pid) is None


def test_refresh_picks_up_a_freed_project(two: StorePaths) -> None:
    _hold(two, OTHER, "p1")
    leases.claim(two, None, ME)
    runtime.drop_lease(two, OTHER.pid)
    leases.refresh(two, ME)
    own = runtime.load_lease(two, ME.pid)
    assert own is not None and sorted(own.projects) == ["p1", "p2"]


def test_refresh_picks_up_a_newly_registered_project(two: StorePaths) -> None:
    leases.claim(two, None, ME)
    _register(two, "p3")
    leases.refresh(two, ME)
    own = runtime.load_lease(two, ME.pid)
    assert own is not None and sorted(own.projects) == ["p1", "p2", "p3"]


def test_take_over_moves_one_project(two: StorePaths) -> None:
    _hold(two, OTHER, None, ["p1", "p2"])
    result = leases.claim(two, "p1", ME, take_over=True)
    assert result.held == ["p1"] and result.skipped == []
    other = runtime.load_lease(two, OTHER.pid)
    assert other is not None and other.projects == ["p2"]
    leases.claim(two, "p2", ME, take_over=True)  # the last one ends the other lease
    assert runtime.load_lease(two, OTHER.pid) is None


def test_old_all_lease_still_covers_every_project(two: StorePaths) -> None:
    old = LoopLease(pid=OTHER.pid, agent="codex", command=OTHER.command, project=None)
    runtime.save_lease(two, old)
    assert leases.covers(old) is None
    assert leases.holder(two, "p1", ME) is not None
    with pytest.raises(LoopBusy):
        leases.claim(two, "p2", ME)
    result = leases.claim(two, "p2", ME, take_over=True)
    assert result.held == ["p2"] and runtime.load_lease(two, OTHER.pid) is None


def test_wait_reports_only_held_projects(two: StorePaths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conductors, "conductor", lambda: ME)
    _hold(two, OTHER, "p1")
    assert waiting.wait(None, timeout=0.1).idle  # claims p2, sets the cursor
    for slug in ("p1", "p2"):
        event = {"type": "ticket.awaiting_merge", "project": slug, "ticket": "7b55e0c1"}
        journal.append(two, Event.model_validate({**event, "status": "awaiting_merge"}))
    found = waiting.wait(None, timeout=1, poll_s=0.05).events
    assert [event.project for event in found] == ["p2"]


def test_relay_covers_per_project_leases(two: StorePaths, monkeypatch: pytest.MonkeyPatch) -> None:
    _hold(two, OTHER, None, ["p1"])
    seen: list[str | None] = []

    def compute(paths: StorePaths, project: str | None) -> Queue:
        seen.append(project)
        return Queue()

    monkeypatch.setattr(queue, "compute", compute)
    relay.advance(two)
    assert seen == ["p1"]
    relay.note_claim(two, "p1")
    relay.note_claim(two, "p2")
    relay.forget_unleased(two)
    assert runtime.load_relay(two).scopes == ["p1"]


def test_relay_all_intent_stays_out_of_a_project_another_loop_holds(
    two: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime.save_lease(
        two, LoopLease(pid=OTHER.pid, agent="codex", command=OTHER.command, projects=["p1"])
    )
    relay.note_claim(two, None)
    seen: list[tuple[str, str | None]] = []

    def compute(paths: StorePaths, project: str | None) -> Queue:
        seen.append(("compute", project))
        return Queue()

    monkeypatch.setattr(queue, "compute", compute)
    monkeypatch.setattr(relay, "_recover", lambda paths, project: seen.append(("recover", project)))
    relay.advance(two)
    assert ("compute", None) not in seen and ("recover", None) not in seen
    assert ("compute", "p2") in seen and ("recover", "p2") in seen
    # p1 is reached only through the holder's own lease, never through the `all` intent
    assert relay._work(two, ["all"]) == [("all", "p2"), ("p1", "p1")]


def test_relay_covers_a_project_freed_by_the_other_loop_after_refresh(two: StorePaths) -> None:
    _hold(two, OTHER, "p1")
    leases.claim(two, None, ME)
    relay.note_claim(two, None)
    assert ("p1", "p1") in relay._work(two, ["all"])  # A's own lease
    runtime.drop_lease(two, OTHER.pid)
    assert ("all", "p1") in relay._work(two, ["all"])  # free: the intent covers it
    leases.refresh(two, ME)
    assert ("p1", "p1") in relay._work(two, ["all"])  # now held by B's lease
