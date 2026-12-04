"""Provider and repo-trust checks for `kengash doctor` (SP3 spec §10)."""

import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from kengash_ai import adapters, settings
from kengash_ai.model import (
    PROVIDERS,
    KengashError,
    ProviderStatus,
    Settings,
    UserError,
    split_cli,
)
from kengash_ai.store import runtime
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.registry import load_registry

SUBSCRIPTION = "claude.ai"


@dataclass
class ProviderCheck:
    provider: str
    users: list[str]
    blocking: bool
    message: str


@dataclass(frozen=True)
class _Use:
    """Who needs a provider: a role or the compactor, with its providers in fallback order."""

    label: str
    chain: tuple[str, ...]
    required: bool = True  # an escalate chain is not: when it fails, the agent's own runs


def check_providers(
    paths: StorePaths, found: Mapping[str, ProviderStatus] | None = None
) -> list[ProviderCheck]:
    """Providers that enabled agents or the compactor need and cannot use as things stand.

    Scopes whose SETTINGS.md does not validate are skipped; `kengash settings check`
    reports them.
    """
    scopes: list[Settings] = []
    for slug in [None, *sorted(load_registry(paths).projects)]:
        try:
            scopes.append(settings.load(paths, slug))
        except UserError:
            continue
    if not scopes:
        return []
    uses = [use for scope in scopes for use in _uses(scope)]
    names = [name for name in PROVIDERS if any(name in use.chain for use in uses)]
    known = found if found is not None else {}
    statuses = {name: known[name] if name in known else _detect(paths, name) for name in names}
    checks: list[ProviderCheck] = []
    for name, status in statuses.items():
        users = list(dict.fromkeys(use.label for use in uses if name in use.chain))
        used_by = ", ".join(users)
        if not status.installed:
            message = f"{name}: not installed; used by {used_by}; {status.hint}"
        elif not status.signed_in:
            message = f"{name}: signed out; used by {used_by}; {status.hint}"
        else:
            method = status.auth_method
            billed = name == "claude" and method not in (None, SUBSCRIPTION)
            if billed and not scopes[0].provider("claude").allow_api_key:
                message = (
                    f"claude: signed in with {method}, not a claude.ai subscription; "
                    "workers will bill it"
                )
                checks.append(ProviderCheck(name, users, False, message))
            continue
        stuck = [
            use
            for use in uses
            if use.required
            and use.chain[0] == name
            and not any(statuses[p].usable for p in use.chain)
        ]
        checks.append(ProviderCheck(name, users, bool(stuck), message))
    return checks


def cli_clash() -> str | None:
    """A warning when the first `kengash` on PATH is another tool (system spec §12): skills
    then need `--cli-name` set to this one's full path. None when it is ours, or none."""
    found = shutil.which("kengash")
    if found is None:
        return None
    if Path(found).resolve().parent == Path(sys.executable).resolve().parent:
        return None  # the environment running this kengash: ours
    try:
        result = subprocess.run(
            [found, "--version"], capture_output=True, text=True, timeout=10, check=False
        )
        output = result.stdout
    except (OSError, subprocess.TimeoutExpired):
        output = ""
    if output.startswith("kengash-ai "):
        return None
    return (
        f"the first kengash on PATH ({found}) is not kengash-ai; put kengash-ai's first on "
        "PATH, or install skills with --cli-name set to its full path"
    )


def trust_notice(paths: StorePaths, slug: str, repo: Path) -> str | None:
    """A warning when the repo ships agent hooks or MCP config; once until those files change."""
    found: list[str] = []
    contents: list[bytes] = []
    claude_settings = repo / ".claude" / "settings.json"
    if claude_settings.is_file():
        raw = claude_settings.read_bytes()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("hooks"):
            found.append(".claude/settings.json hooks")
            contents.append(raw)
    mcp = repo / ".mcp.json"
    if mcp.is_file():
        found.append(".mcp.json")
        contents.append(mcp.read_bytes())
    trust = runtime.load_trust(paths)
    if not found:
        if trust.seen.pop(slug, None) is not None:
            runtime.save_trust(paths, trust)
        return None
    digest = hashlib.sha256(b"".join(contents)).hexdigest()
    if trust.seen.get(slug) == digest:
        return None
    trust.seen[slug] = digest
    runtime.save_trust(paths, trust)
    return f"repo ships {' and '.join(found)}; workers run them without a trust prompt"


def statuses(paths: StorePaths) -> dict[str, ProviderStatus]:
    """Each provider any scope's agents name, detected once (SP22 spec §3.2)."""
    names: set[str] = set()
    registry = load_registry(paths)
    for scope in [None, *sorted(registry.projects)]:
        try:
            resolved = settings.load(paths, scope)
        except (KengashError, UserError):  # broken settings are reported elsewhere
            continue
        names |= {name for use in _uses(resolved) for name in use.chain}
    return {name: _detect(paths, name) for name in sorted(names) if name in PROVIDERS}


def _uses(scope: Settings) -> list[_Use]:
    uses = [
        _Use(
            role,
            tuple(
                split_cli(cli)[0]
                for cli in dict.fromkeys(
                    (agent.cli, *agent.by_importance.values(), *agent.fallback)
                )
            ),
        )
        for role, agent in scope.agents.items()
        if agent.on and split_cli(agent.cli)[0] != "shell"
    ]
    uses += [
        _Use(
            f"{role} (escalate)",
            tuple(dict.fromkeys(split_cli(c)[0] for c in agent.escalate)),
            False,
        )
        for role, agent in scope.agents.items()
        if agent.on and agent.escalate
    ]
    uses.append(_Use("compactor", (split_cli(scope.memory.compactor)[0],)))
    return uses


def _detect(paths: StorePaths, name: str) -> ProviderStatus:
    return adapters.get(name, runtime=paths.runtime).detect()
