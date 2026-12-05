"""Which CLI runs a role: its `cli`, then each `fallback` (SP3 spec decision 7)."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import cache

from kengash_ai import adapters
from kengash_ai.model import NeedsSetup, ProviderStatus, Settings, split_cli
from kengash_ai.store.paths import StorePaths


@dataclass(frozen=True)
class Pick:
    role: str
    provider: str
    model: str | None
    fallback: bool

    @property
    def cli(self) -> str:
        return f"{self.provider}/{self.model}" if self.model else self.provider


def pick(
    resolved: Settings,
    role: str,
    status: Callable[[str], ProviderStatus],
    *,
    skip: Collection[str] = (),
    importance: str | None = None,
    loop: int = 1,
) -> Pick:
    """The first usable CLI of the role's chain that is not in `skip` (a provider, or one
    provider/model); NeedsSetup if none. The chain is the CLI for the ticket's `importance`,
    the agent's CLI, then its fallbacks; from loop 2 on, `escalate` comes first (SP20)."""
    first_problem: str | None = None
    chain, first = _chain(resolved, role, importance, loop)
    for cli in chain:
        provider, model = split_cli(cli)
        if provider in skip or cli in skip:
            continue
        if provider == "shell":
            return Pick(role, provider, None, False)
        found = problem(provider, status) or _no_model(provider, model, status)
        if found is None:
            return Pick(role, provider, model, cli not in first)
        first_problem = first_problem or found
    raise NeedsSetup(f"{role} cannot run: {first_problem or 'no other provider to fall back to'}")


def pick_on(
    resolved: Settings, role: str, provider: str, *, importance: str | None, loop: int
) -> Pick:
    """What runs the role on `provider`, a session's own (SP23 spec §6.1): the first CLI of
    `pick`'s chain on that provider, else the provider's default model. Nothing is detected:
    the session runs on that provider already."""
    chain, first = _chain(resolved, role, importance, loop)
    for cli in chain:
        on, model = split_cli(cli)
        if on == provider:
            return Pick(role, provider, model, cli not in first)
    return Pick(role, provider, None, False)


def _chain(
    resolved: Settings, role: str, importance: str | None, loop: int
) -> tuple[list[str], tuple[str, ...]]:
    """The role's CLIs in the order they are tried: the CLI for the ticket's `importance`, the
    agent's CLI, then its fallbacks, with `escalate` first from loop 2 (SP20); and the CLIs
    that are not a fallback."""
    agent = resolved.agents[role]
    climb = (
        [agent.escalate[min(loop - 2, len(agent.escalate) - 1)]]
        if loop > 1 and agent.escalate
        else []
    )
    normal = [agent.cli_for(importance), agent.cli, *agent.fallback]
    return list(dict.fromkeys([*climb, *normal])), (*climb, normal[0])


def detector(paths: StorePaths) -> Callable[[str], ProviderStatus]:
    """Detect each provider once for the caller's lifetime."""

    @cache
    def detect(name: str) -> ProviderStatus:
        return adapters.get(name, runtime=paths.runtime).detect()

    return detect


def _no_model(
    provider: str, model: str | None, status: Callable[[str], ProviderStatus]
) -> str | None:
    """Why `model` cannot run, by the CLI's own list; aliases and an empty list say nothing."""
    found = status(provider)
    if model and found.live_models and found.models and model not in found.models:
        return f"{provider} has no model {model}; pick one on the Agents page"
    return None


def problem(provider: str, status: Callable[[str], ProviderStatus]) -> str | None:
    """Why `provider` cannot run now, or None when it can."""
    found = status(provider)
    if not found.installed:
        return f"{provider} not installed; {found.hint}"
    if not found.signed_in:
        return f"{provider} signed out; {found.hint}"
    return None
