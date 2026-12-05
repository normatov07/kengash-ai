"""SP23 model types: modes, review threads, verdicts and replies, leases."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from kengash_ai.model import (
    OUTPUT_SCHEMAS,
    FindingReply,
    LoopLease,
    ReviewOutput,
    Settings,
    ThreadEntry,
    Ticket,
)


@pytest.fixture
def ticket_data() -> dict[str, Any]:
    now = datetime(2026, 12, 4, tzinfo=UTC)
    return {
        "id": "7b55e0c1",
        "uuid": uuid4(),
        "project": "payments-api",
        "plan": "a1b2c3d4",
        "title": "Rotate keys",
        "importance": "standard",
        "workflow": "standard",
        "status": "in_queue/ready",
        "loop_max": 6,
        "created": now,
        "updated": now,
    }


def test_settings_mode_defaults_to_team() -> None:
    assert Settings().mode == "team"


def test_ticket_mode_is_optional_and_validated(ticket_data: dict[str, Any]) -> None:
    assert Ticket.model_validate(ticket_data).mode is None
    with pytest.raises(ValidationError):
        Ticket.model_validate({**ticket_data, "mode": "swarm"})


def test_review_output_takes_verdicts_and_old_outputs_still_parse() -> None:
    old = {"verdict": "pass", "summary": "s", "findings": []}
    assert ReviewOutput.model_validate(old).verdicts == []
    new = {**old, "verdicts": [{"finding": "F1", "status": "addressed", "note": ""}]}
    assert ReviewOutput.model_validate(new).verdicts[0].finding == "F1"


def test_reply_needs_a_note() -> None:
    with pytest.raises(ValidationError):
        FindingReply.model_validate({"finding": "F1", "status": "disputed", "note": ""})


def test_output_schemas_require_why_verdicts_and_replies() -> None:
    assert "why" in OUTPUT_SCHEMAS["review"]["properties"]["findings"]["items"]["required"]
    assert "verdicts" in OUTPUT_SCHEMAS["review"]["required"]
    assert "replies" in OUTPUT_SCHEMAS["work"]["required"]
    assert "replies" in OUTPUT_SCHEMAS["plan"]["required"]


def test_thread_entry_ignores_unknown_fields() -> None:
    entry = ThreadEntry.model_validate(
        {
            "n": 1,
            "ts": "2026-12-04T00:00:00Z",
            "kind": "comment",
            "by": "user",
            "loop": 1,
            "text": "hi",
            "later": 1,
        }
    )
    assert entry.text == "hi"


def test_old_lease_without_projects_reads() -> None:
    assert LoopLease.model_validate({"pid": 1, "agent": "claude"}).projects == []
