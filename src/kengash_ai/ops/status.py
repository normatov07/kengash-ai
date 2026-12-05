"""Board summary: tickets per folder for each project, and the gates waiting on the user."""

from collections import Counter
from dataclasses import dataclass, field

from kengash_ai.model import Folder
from kengash_ai.ops import lifecycle, records
from kengash_ai.ops.workspace import OpenGate, open_gates
from kengash_ai.store.paths import StorePaths


@dataclass
class ProjectStatus:
    project: str
    folders: dict[str, int]
    statuses: dict[str, int]
    gates: list[OpenGate] = field(default_factory=list)


@dataclass
class Board:
    projects: list[ProjectStatus]
    scope: str = ""  # the slug covered, or `all` (SP23)


def board(project: str | None = None) -> Board:
    """Every registered project, or only the named one."""
    paths = StorePaths.default()
    found: list[ProjectStatus] = []
    for slug in records.scope(paths, project):
        statuses = Counter(doc.meta.status for doc in records.project_tickets(paths, slug).values())
        folders = {
            folder.value: sum(
                count for name, count in statuses.items() if name.startswith(f"{folder.value}/")
            )
            for folder in Folder
        }
        waiting = [  # tickets waiting for a session to take their step (SP23)
            OpenGate(doc.meta.id, lifecycle.SESSION.partition("/")[2], doc.meta.title)
            for doc in records.project_tickets(paths, slug).values()
            if doc.meta.status == lifecycle.SESSION
        ]
        gates = [*open_gates(paths, slug), *waiting]
        found.append(ProjectStatus(slug, folders, dict(sorted(statuses.items())), gates))
    return Board(found)
