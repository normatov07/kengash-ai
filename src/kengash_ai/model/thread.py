"""Review thread entries: `projects/<slug>/threads/<id8>.jsonl`, one per line (SP23)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

EntryKind = Literal["finding", "verdict", "reply", "comment", "ruling", "event"]


class ThreadEntry(BaseModel):
    # A newer kengash may add fields; an older reader skips them.
    model_config = ConfigDict(extra="ignore")

    n: int = Field(ge=1)
    ts: datetime
    kind: EntryKind
    by: str
    loop: int
    step: str = ""
    finding: str = ""
    severity: Literal["high", "medium", "low"] | None = None
    file: str = ""
    line: int = 0
    issue: str = ""
    why: str = ""
    fix: str = ""
    status: str = ""
    text: str = ""
    to: str = ""
