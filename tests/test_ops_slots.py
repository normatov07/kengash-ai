"""Provider slots: claims queue, workers take freed slots in arrival order (SP3 decision 17)."""

import subprocess
from pathlib import Path

from conftest import write_settings

from kengash_ai.model import SlotEntry, SlotTable
from kengash_ai.ops import slots
from kengash_ai.scheduler import Held
from kengash_ai.store import StorePaths, runtime


def entry(ticket: str, provider: str = "claude") -> SlotEntry:
    return SlotEntry(provider=provider, project="payments-api", ticket=ticket, step="plan", pid=1)


def test_waiters_take_freed_slots_in_arrival_order(
    registered_repo: Path, store_paths: StorePaths
) -> None:
    write_settings(store_paths, "sessions.per_provider: {claude: 1, codex: 1}\n")
    slots.queue_slot(store_paths, entry("aaaaaaaa"))
    slots.queue_slot(store_paths, entry("bbbbbbbb"))
    assert not slots.acquire(store_paths, entry("bbbbbbbb"))  # aaaaaaaa came first
    assert slots.acquire(store_paths, entry("cccccccc", "codex"))  # another provider is free
    assert slots.acquire(store_paths, entry("aaaaaaaa"))
    assert slots.acquire(store_paths, entry("aaaaaaaa"))  # holding already
    assert not slots.acquire(store_paths, entry("bbbbbbbb"))
    slots.release(store_paths, "aaaaaaaa")
    assert slots.acquire(store_paths, entry("bbbbbbbb"))
    table = runtime.load_slots(store_paths)
    assert [e.ticket for e in table.held] == ["cccccccc", "bbbbbbbb"] and table.waiting == []


def test_occupied_counts_held_and_queued(registered_repo: Path, store_paths: StorePaths) -> None:
    slots.queue_slot(store_paths, entry("aaaaaaaa"))
    slots.acquire(store_paths, entry("bbbbbbbb"))
    assert len(slots.occupied(store_paths)) == 2
    assert slots.occupied(store_paths, exclude="aaaaaaaa") == [Held("payments-api", "claude")]


def test_a_dead_holders_slot_goes_and_a_starting_worker_keeps_its_own(
    registered_repo: Path, store_paths: StorePaths
) -> None:
    write_settings(store_paths, "sessions.per_provider: {claude: 1, codex: 1}\n")
    done = subprocess.Popen(["true"])
    done.wait()
    dead = entry("aaaaaaaa").model_copy(update={"pid": done.pid})  # its session died
    starting = entry("bbbbbbbb", "codex").model_copy(update={"pid": 0})
    runtime.save_slots(store_paths, SlotTable(held=[dead, starting]))
    assert slots.reserve(store_paths, entry("cccccccc"))
    assert slots.acquire(store_paths, entry("cccccccc"))
    assert not slots.reserve(store_paths, entry("dddddddd", "codex"))  # pid 0 still counts
    held = runtime.load_slots(store_paths).held
    assert [e.ticket for e in held] == ["bbbbbbbb", "cccccccc"]
