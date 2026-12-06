"""Review thread files: `projects/<slug>/threads/<id8>.jsonl`, append-only (SP23).

Callers hold the project lock while they append."""

import os
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from kengash_ai.model import ThreadEntry


def read(path: Path) -> list[ThreadEntry]:
    """Every entry in file order; a missing file reads empty, a cut or foreign line is skipped."""
    if not path.exists():
        return []
    entries: list[ThreadEntry] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            entries.append(ThreadEntry.model_validate_json(line))
        except ValidationError:
            continue
    return entries


def append(path: Path, entries: Sequence[ThreadEntry]) -> None:
    """Add one JSON line per entry, then fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(entry.model_dump_json() + "\n" for entry in entries)
    with path.open("ab+") as handle:
        size = handle.seek(0, os.SEEK_END)
        if size:
            handle.seek(size - 1)
            if handle.read(1) != b"\n":  # a crash cut the last line: end it, keep ours whole
                text = "\n" + text
        handle.seek(0, os.SEEK_END)
        handle.write(text.encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())
