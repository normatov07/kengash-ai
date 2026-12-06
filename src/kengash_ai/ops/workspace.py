"""Settings, memory and context for the current project (SP2 spec §3)."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from kengash_ai import memory, settings
from kengash_ai.model import Folder, NeedsSetup, Settings, UserError
from kengash_ai.ops import compaction
from kengash_ai.ops.records import repo_root, worktree_owner
from kengash_ai.store import documents
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.registry import load_registry
from kengash_ai.store.yamlio import dump_yaml

GATES = ("needs_approval", "stalled", "failed", "awaiting_merge")


@dataclass
class OpenGate:
    id: str
    sub_status: str
    title: str


RECORD = memory.RECORD_HINT


@dataclass
class Context:
    memory: str
    project: str | None = None
    process: list[str] = field(default_factory=list)
    gates: list[OpenGate] = field(default_factory=list)
    record: str = RECORD  # when to record what (SP16 spec §3.5)
    recent: list[str] = field(default_factory=list)  # lines the harvest wrote (SP18 spec §3.4)
    auto: bool = False  # the project's `loop_start` is auto (SP21 spec §3)


def resolve_slug(project: str | None, cwd: Path, paths: StorePaths | None = None) -> str | None:
    """The named project, else the registered project containing `cwd`, else None."""
    paths = paths or StorePaths.default()
    registry = load_registry(paths)
    if project is not None:
        if project not in registry.projects:
            raise UserError(f"unknown project: {project}")
        return project
    here = repo_root(cwd)
    for slug, entry in registry.projects.items():
        if here == entry.path or entry.path in here.parents:
            return slug
    return worktree_owner(registry, here)


def registered(path: Path, paths: StorePaths | None = None) -> bool:
    """Whether `path` is inside a registered project (or one of its worktrees)."""
    paths = paths or StorePaths.default()
    return paths.registry.exists() and resolve_slug(None, path, paths) is not None


def scope_for(
    project: str | None, all_: bool, cwd: Path, paths: StorePaths | None = None
) -> str | None:
    """The slug a command covers (SP23 spec): `project` as is; `all_` every project (None);
    else the registered repo, subfolder or worktree holding `cwd`, else every project."""
    if project is not None and all_:
        raise UserError("use --project or --all, not both")
    if all_:
        return None
    paths = paths or StorePaths.default()
    if project is not None:
        return resolve_slug(project, cwd, paths)
    if not paths.registry.exists():
        return None
    try:
        return resolve_slug(None, cwd, paths)
    except (UserError, OSError):  # a folder that cannot be read covers every project
        return None


def scope_label(paths: StorePaths, scope: str | None) -> str:
    """The first line of a scoped command's text output."""
    if scope is not None:
        return f"scope: {scope}"
    count = len(load_registry(paths).projects) if paths.registry.exists() else 0
    return f"scope: all ({_plural(count)})"


def scope_line(scope: str) -> str:
    """`scope_label` for a result's `scope` (a slug, or `all`), over the user's store."""
    return scope_label(StorePaths.default(), None if scope == "all" else scope)


def scoped(project: str | None, all_: bool, cwd: Path) -> tuple[str | None, str]:
    """`scope_for` and its `scope_label`, over the user's store."""
    paths = StorePaths.default()
    scope = scope_for(project, all_, cwd, paths)
    return scope, scope_label(paths, scope)


def _plural(count: int) -> str:
    return f"{count} project" + ("" if count == 1 else "s")


def project_slug(value: str, cwd: Path, paths: StorePaths | None = None) -> str:
    """A `--project` value as a slug (SP9 spec decision 1): a registered slug as is, else a
    folder inside a registered repo, the deepest repo when registered repos nest."""
    paths = paths or StorePaths.default()
    registry = load_registry(paths)
    if value in registry.projects:
        return value
    folder = (cwd / Path(value).expanduser()).resolve()
    if not folder.is_dir():
        raise UserError(f"unknown project: {value}")
    holders = [
        (len(entry.path.parts), slug)
        for slug, entry in registry.projects.items()
        if folder == entry.path or entry.path in folder.parents
    ]
    if holders:
        return max(holders)[1]
    owner = worktree_owner(registry, folder)
    if owner is None:
        raise NeedsSetup(f"not a kengash project: {folder}; run: kengash init {folder}")
    return owner


def settings_for(project: str | None, cwd: Path) -> Settings:
    paths = StorePaths.default()
    return settings.load(paths, resolve_slug(project, cwd, paths))


def settings_yaml(project: str | None, cwd: Path) -> str:
    return dump_yaml(settings_for(project, cwd).model_dump(mode="json"))


def setting(key: str, project: str | None, cwd: Path) -> Any:
    return settings.get(settings_for(project, cwd), key)


def settings_problems(project: str | None, cwd: Path) -> list[str]:
    paths = StorePaths.default()
    return settings.problems(paths, resolve_slug(project, cwd, paths))


def remember(
    text: str,
    why: str,
    *,
    section: str | None,
    decision: bool,
    rejected: str | None,
    project: str | None,
    cwd: Path,
    by: str,
    process: bool = False,
) -> memory.AddResult:
    """Add a memory line, or a process note with `process`; MEMORY.md past its cap starts a
    compaction in the background."""
    paths = StorePaths.default()
    slug = resolve_slug(project, cwd, paths)
    if process:
        if decision or rejected or section is not None:
            raise UserError("--process cannot be combined with --decision, --rejected or --section")
        if slug is None:
            raise UserError("--process needs a project: run it inside one or pass -p <project>")
        return memory.add_process(paths, text, why=why, project=slug, by=by)
    section = section or "Preferences"
    result = memory.add(
        paths, text, why, section=section, decision=decision, rejected=rejected, project=slug, by=by
    )
    if result.added and result.file == "MEMORY.md" and result.over_cap:
        result.compacting = compaction.start_background(paths)
    return result


def forget(text: str, project: str | None, cwd: Path, by: str) -> str:
    """Remove one memory line (SP18 spec §3.4); the line removed."""
    paths = StorePaths.default()
    return memory.forget(paths, text, resolve_slug(project, cwd, paths), by=by)


def recall(decisions: bool, project: str | None, cwd: Path) -> str:
    paths = StorePaths.default()
    return memory.show(paths, decisions=decisions, project=resolve_slug(project, cwd, paths))


def open_gates(paths: StorePaths, slug: str) -> list[OpenGate]:
    """In-process tickets waiting for the conductor or the user."""
    gates: list[OpenGate] = []
    for path in sorted(paths.project(slug).folder(Folder.in_process).glob("*.md")):
        try:
            ticket = documents.load_ticket(path).meta
        except (UserError, ValidationError):
            continue
        sub_status = ticket.status.split("/", 1)[1]
        if sub_status in GATES:
            gates.append(OpenGate(ticket.id, sub_status, ticket.title))
    return gates


def context(project: str | None, cwd: Path) -> Context:
    """MEMORY.md, plus the project's PROCESS.md headings and open gates when there is one."""
    paths = StorePaths.default()
    digest = Context(memory.show(paths))
    slug = resolve_slug(project, cwd, paths)
    digest.recent = memory.harvested(paths, slug)
    if slug is not None:
        process = paths.project(slug).process
        lines = process.read_text(encoding="utf-8").splitlines() if process.exists() else []
        digest.project = slug
        digest.auto = settings.load(paths, slug).loop_start == "auto"
        digest.process = [line for line in lines if line.startswith("#")]
        digest.gates = open_gates(paths, slug)
    return digest
