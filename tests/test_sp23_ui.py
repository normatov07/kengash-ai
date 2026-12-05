"""SP23 in the UI: the run mode, the review thread on the ticket, its comment endpoint, and
the dispute gate's note and drop (spec §6.7, §6.11)."""

import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Engine
from fastapi.testclient import TestClient
from test_sp23_thread_flow import at_dispute_gate

from kengash_ai import settings
from kengash_ai.model import Doc, ThreadEntry, Ticket
from kengash_ai.ops import controls, thread, views
from kengash_ai.store import StorePaths, documents
from kengash_ai.ui import app as ui_app

TOKEN = "t" * 43
PORT = 47123
POST = {"X-Kengash": "1"}
SLUG = "payments-api"
TICKET = "7b55e0c1"
NOW = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


@pytest.fixture
def client(registered_repo: Path) -> TestClient:
    found = TestClient(
        ui_app.create_app(token=TOKEN, port=PORT), base_url=f"http://127.0.0.1:{PORT}"
    )
    assert found.get(f"/?token={TOKEN}", follow_redirects=False).status_code == 303
    return found


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[str] = []

    def spawn(paths: Any, slug: str, ticket_id: str, steps: Any) -> int:
        started.append(ticket_id)
        return os.getpid()

    monkeypatch.setattr(controls, "spawn_worker", spawn)
    return started


def entry(n: int, kind: str, **fields: Any) -> ThreadEntry:
    return ThreadEntry.model_validate(
        {"n": n, "ts": NOW, "kind": kind, "by": "reviewer", "loop": 1, **fields}
    )


def found(n: int, finding: str, **fields: Any) -> ThreadEntry:
    base = {
        "finding": finding,
        "severity": "high",
        "file": "lib/game.dart",
        "line": 120,
        "issue": "rebuilt every frame",
        "why": "drops below 30 fps",
        "fix": "cache moves in GameState",
        "status": "open",
    }
    return entry(n, "finding", **(base | fields))


def threaded(
    store_paths: StorePaths, make_ticket: Callable[..., Doc[Ticket]], **fields: Any
) -> None:
    documents.save_ticket(store_paths.project(SLUG), make_ticket(**fields))
    thread.add(
        store_paths,
        SLUG,
        TICKET,
        [
            found(1, "F1"),
            found(2, "F2", status="deferred"),
            entry(3, "reply", finding="F1", status="disputed", text="cheap", by="implementer"),
            found(4, "F3", issue="old"),
            entry(5, "verdict", finding="F3", status="addressed", text="ok"),
        ],
    )


def test_ticket_view_carries_thread_and_mode(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    threaded(store_paths, make_ticket, mode="solo")
    view = views.ticket_view(ticket_id=TICKET, project=None)
    assert view.mode == "solo" and view.open_findings == 1 and view.dispute is False
    assert [(e["kind"], e["finding"], e["state"]) for e in view.thread] == [
        ("finding", "F1", "disputed"),
        ("finding", "F2", "deferred"),
        ("reply", "F1", "disputed"),
        ("finding", "F3", "resolved"),
        ("verdict", "F3", "resolved"),
    ]
    assert view.thread[0]["fix"] == "cache moves in GameState"


def test_a_ticket_without_a_mode_shows_the_project_mode(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    documents.save_ticket(store_paths.project(SLUG), make_ticket())
    settings.set_values(store_paths, SLUG, {"mode": "lead"})
    view = views.ticket_view(ticket_id=TICKET, project=None)
    assert view.mode == "lead" and view.thread == [] and view.open_findings == 0


def test_card_counts_unresolved_findings(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    threaded(store_paths, make_ticket, mode="lead")
    cards = [c for col in views.board().columns for c in col.cards]
    assert [(c.id, c.findings, c.mode) for c in cards] == [(TICKET, 1, "lead")]


def test_overview_names_each_projects_mode(registered_repo: Path, store_paths: StorePaths) -> None:
    assert views.overview().modes == {SLUG: "team"}
    settings.set_values(store_paths, SLUG, {"mode": "solo"})
    assert views.overview().modes == {SLUG: "solo"}


def test_settings_saves_mode(client: TestClient, store_paths: StorePaths) -> None:
    saved = client.post(
        f"/api/settings?project={SLUG}", json={"changes": {"mode": "solo"}}, headers=POST
    ).json()
    assert saved["values"]["mode"] == "solo" and "mode" in saved["set_here"]
    refused = client.post(
        f"/api/settings?project={SLUG}", json={"changes": {"mode": "swarm"}}, headers=POST
    )
    assert refused.status_code == 400


def test_comment_endpoint_appends_and_retries(
    client: TestClient,
    store_paths: StorePaths,
    make_ticket: Callable[..., Doc[Ticket]],
    spawned: list[str],
) -> None:
    documents.save_ticket(store_paths.project(SLUG), make_ticket(status="in_process/failed"))
    plain = client.post(
        f"/api/tickets/{TICKET}/comment",
        json={"text": "use the cache", "to": "implementer"},
        headers=POST,
    )
    assert plain.status_code == 200
    last = thread.load(store_paths, SLUG, TICKET)[-1]
    assert (last.kind, last.by, last.text, last.to) == (
        "comment",
        "ui",
        "use the cache",
        "implementer",
    )
    kept = client.post(
        f"/api/tickets/{TICKET}/comment", json={"text": "and log it", "retry": True}, headers=POST
    )
    assert kept.status_code == 200 and kept.json()["retried"] is False  # failed: comment only
    empty = client.post(f"/api/tickets/{TICKET}/comment", json={"text": "  "}, headers=POST)
    assert empty.status_code == 400


def test_comment_retry_on_a_parked_ticket_approves_it(
    client: TestClient,
    store_paths: StorePaths,
    make_ticket: Callable[..., Doc[Ticket]],
    spawned: list[str],
) -> None:
    from kengash_ai.model import TicketState
    from kengash_ai.store import runtime

    doc = make_ticket(status="in_queue/parked", step="implement", loop=3, loop_max=3)
    documents.save_ticket(store_paths.project(SLUG), doc)
    runtime.save_ticket_state(store_paths, TICKET, TicketState(approval="loop_cap"))
    answer = client.post(
        f"/api/tickets/{TICKET}/comment",
        json={"text": "try the cache", "retry": True},
        headers=POST,
    )
    assert answer.status_code == 200 and answer.json()["retried"] is True
    assert thread.load(store_paths, SLUG, TICKET)[-1].text == "try the cache"
    assert runtime.load_ticket_state(store_paths, TICKET).approval is None


def test_comment_retry_at_a_dispute_gate_is_the_ruling(
    client: TestClient, engine: Engine, spawned: list[str]
) -> None:
    at_dispute_gate(engine)
    shown = client.get(f"/api/tickets/{TICKET}").json()
    assert shown["dispute"] is True and shown["open_findings"] == 1
    plain = client.post(f"/api/tickets/{TICKET}/approve", json={}, headers=POST)
    assert plain.status_code == 400
    answer = client.post(
        f"/api/tickets/{TICKET}/comment",
        json={"text": "the reviewer is right\nfix it", "retry": True},
        headers=POST,
    )
    assert answer.status_code == 200 and answer.json()["retried"] is True
    kinds = [(e.kind, e.status, e.by) for e in thread.load(engine.paths, SLUG, TICKET)][-1]
    assert kinds == ("ruling", "upheld", "user")
    assert engine.state().approval is None


def test_approve_drop_from_the_ui_withdraws_a_finding(
    client: TestClient, engine: Engine, spawned: list[str]
) -> None:
    at_dispute_gate(engine)
    answer = client.post(f"/api/tickets/{TICKET}/approve", json={"drop": ["F1"]}, headers=POST)
    assert answer.status_code == 200
    states = thread.states(thread.load(engine.paths, SLUG, TICKET))
    assert states["F1"].state == "withdrawn"


def test_approve_note_from_the_ui_rules_on_a_dispute(
    client: TestClient, engine: Engine, spawned: list[str]
) -> None:
    at_dispute_gate(engine)
    answer = client.post(f"/api/tickets/{TICKET}/approve", json={"note": "keep it"}, headers=POST)
    assert answer.status_code == 200
    assert thread.load(engine.paths, SLUG, TICKET)[-1].text == "keep it"


def test_run_from_the_ui_hands_a_solo_ticket_to_workers(
    client: TestClient,
    store_paths: StorePaths,
    make_ticket: Callable[..., Doc[Ticket]],
    spawned: list[str],
) -> None:
    settings.set_values(store_paths, SLUG, {"mode": "solo"})
    doc = make_ticket(status="in_process/failed", step="review_code", touches=["a"], mode="solo")
    documents.save_ticket(store_paths.project(SLUG), doc)
    answer = client.post(f"/api/tickets/{TICKET}/run", json={}, headers=POST)
    assert answer.status_code == 200 and spawned == [TICKET]
    path = documents.find_ticket(store_paths.project(SLUG), TICKET)
    assert path is not None and documents.load_ticket(path).meta.mode == "team"


def test_retry_is_offered_only_when_an_approval_is_pending(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    from kengash_ai.model import TicketState
    from kengash_ai.store import runtime

    documents.save_ticket(store_paths.project(SLUG), make_ticket(status="in_queue/parked"))
    assert views.ticket_view(ticket_id=TICKET, project=None).can_retry is False  # user-parked
    runtime.save_ticket_state(store_paths, TICKET, TicketState(approval="loop_cap"))
    assert views.ticket_view(ticket_id=TICKET, project=None).can_retry is True  # cap-parked


def test_a_dispute_gated_card_carries_the_dispute_chip(engine: Engine) -> None:
    at_dispute_gate(engine)
    cards = [c for col in views.board().columns for c in col.cards]
    assert [(c.id, c.chip) for c in cards] == [(TICKET, "dispute")]
    assert views.ticket_view(ticket_id=TICKET, project=None).can_retry is True
