"""Project hygiene (SP12 spec §5): detected test and lint commands, a checks step that
runs them, and settings still at an old package default; `init` and `doctor` use it."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kengash_ai import settings
from kengash_ai.adapters.claude import Claude
from kengash_ai.model import KengashError, ProviderStatus, Settings, UserError, split_cli
from kengash_ai.ops import configure
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.registry import load_registry
from kengash_ai.workflow import PLANNING

BY = "kengash"
CHECKED = ("standard", "critical")  # the workflows a detected project gets `run_tests` in
NEW_TOKEN_CAP = 3_000_000
OLD_TOKEN_CAPS = (250_000, 1_000_000)
# SP22: skills got room for checklists and examples; seeded workflows lost their own plan step
OLD_SKILL_CAPS = {"max_lines": (80, 150), "max_words": (400, 1200)}
ONE_SESSION = ("simple", "standard")
FALLBACK = ["claude/sonnet"]


@dataclass
class Note:
    """One doctor line: a problem, a fix made, or information."""

    message: str
    slug: str | None = None
    fixed: bool = False
    warning: bool = True
    info: bool = False


def detect_commands(repo: Path) -> tuple[str, str]:
    """`(test_cmd, lint_cmd)` for the project kind found in `repo`; empty when unknown."""
    pubspec = repo / "pubspec.yaml"
    if pubspec.is_file():
        flutter = "flutter" in pubspec.read_text(encoding="utf-8", errors="replace")
        tool = "flutter" if flutter else "dart"
        return f"{tool} test", f"{tool} analyze"
    if (repo / "uv.lock").is_file():
        pyproject = repo / "pyproject.toml"
        text = (
            pyproject.read_text(encoding="utf-8", errors="replace") if pyproject.is_file() else ""
        )
        ruff = (
            "[tool.ruff" in text
            or (repo / "ruff.toml").is_file()
            or (repo / ".ruff.toml").is_file()
        )
        return "uv run pytest -q", "uv run ruff check" if ruff else ""
    package = repo / "package.json"
    if package.is_file():
        try:
            scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts") or {}
        except (json.JSONDecodeError, AttributeError):
            scripts = {}
        test = str(scripts.get("test") or "")
        real = bool(test) and "no test specified" not in test  # npm init's placeholder fails
        return ("npm test" if real else ""), ("npm run lint" if "lint" in scripts else "")
    if (repo / "go.mod").is_file():
        return "go test ./...", "go vet ./..."
    if (repo / "Cargo.toml").is_file():
        return "cargo test", "cargo clippy"
    return "", ""


def check_changes(paths: StorePaths, slug: str, test: str, lint: str) -> dict[str, Any]:
    """What `apply_checks` would write: empty commands filled, the test-runner switched on,
    `run_tests` after `implement` in CHECKED workflows that lack it; {} when nothing."""
    resolved = settings.load(paths, slug)
    changes: dict[str, Any] = {}
    if test and not resolved.project.test_cmd:
        changes["project.test_cmd"] = test
    if lint and not resolved.project.lint_cmd:
        changes["project.lint_cmd"] = lint
    has_checks = bool(changes or resolved.project.test_cmd or resolved.project.lint_cmd)
    runner = resolved.agents.get("test-runner")
    if not has_checks or runner is None:
        return changes
    if not runner.on:
        changes["agents.test-runner.on"] = True
    for name in CHECKED:
        flow = resolved.workflows.get(name)
        if flow is None or "run_tests" in flow.steps or "implement" not in flow.steps:
            continue
        steps = list(flow.steps)
        steps.insert(steps.index("implement") + 1, "run_tests")
        changes[f"workflows.{name}"] = {
            "steps": steps,
            "on_fail": {**flow.on_fail, "run_tests": "implement"},
        }
    routed, _ = route_fixes(resolved)
    return {**routed, **changes}


def route_fixes(resolved: Settings) -> tuple[dict[str, Any], list[str]]:
    """Workflows whose check steps run after a review of the code they check, or have no
    `on_fail` way back to the edit step before them: the fixed workflows, and one line per
    workflow (SP14 spec §2.3). A check with no edit step before it is left alone."""
    changes: dict[str, Any] = {}
    found: list[str] = []
    for name, flow in resolved.workflows.items():
        steps, on_fail, said = list(flow.steps), dict(flow.on_fail), []
        for check in [step for step in flow.steps if resolved.kind_of(step) == "check"]:
            at = steps.index(check)
            edits = [n for n, step in enumerate(steps[:at]) if resolved.kind_of(step) == "edit"]
            if not edits:
                continue
            edit = steps[edits[-1]]
            reviews = [s for s in steps[edits[-1] + 1 : at] if resolved.kind_of(s) == "review"]
            if reviews:
                said.append(f"runs {check} after {', '.join(reviews)}")
                steps.remove(check)
                steps.insert(steps.index(edit) + 1, check)
            if check not in on_fail:
                said.append(f"{'' if reviews else f'runs {check} '}with no way back to {edit}")
                on_fail[check] = edit
        if said:
            changes[f"workflows.{name}"] = {**flow.model_dump(), "steps": steps, "on_fail": on_fail}
            found.append(f"workflow {name} " + " ".join(said))
    return changes, found


def apply_checks(paths: StorePaths, slug: str, test: str, lint: str) -> list[str]:
    """Write `check_changes` in one validated save; the keys that changed."""
    changes = check_changes(paths, slug, test, lint)
    return configure.save_settings(changes, project=slug, by=BY).keys if changes else []


def old_defaults(paths: StorePaths, slug: str | None) -> list[str]:
    """Keys in one scope's own file that still hold an old package default."""
    own = settings.scope_layer(paths, slug)
    found: list[str] = []
    if (own.get("tokens") or {}).get("per_ticket_max") in OLD_TOKEN_CAPS:
        found.append("tokens.per_ticket_max")
    if "fallback_on_rate_limit" in own:
        found.append("fallback_on_rate_limit")
    if "loop_ask_at_cap" in own:
        found.append("loop_ask_at_cap")
    skill = own.get("skill") or {}
    found += [f"skill.{k}" for k, (old, _) in OLD_SKILL_CAPS.items() if skill.get(k) == old]
    flows = own.get("workflows") or {}
    found += [f"workflows.{name}" for name in ONE_SESSION if _plans_first(flows.get(name))]
    writer = (own.get("agents") or {}).get("doc-writer")
    if not isinstance(writer, dict):
        return found
    seeded = writer.get("cli") == "antigravity" and writer.get("skill") == "sync-docs"
    if seeded and "fallback" not in writer:
        found.append("agents.doc-writer.fallback")  # the old seed line, not a user's agent
    return found


def _stale(name: str, key: str, hint: str) -> str:
    """Doctor's line for one old default; a workflow line says what `--fix` drops."""
    if key.startswith("workflows."):
        flow = key.removeprefix("workflows.")
        drops = "drops plan and review_plan; the implementer plans"
        return f"{name}: workflow {flow} still plans in its own step; {hint} ({drops})"
    return f"{name} still has the old default {key}; {hint}"


def _plans_first(flow: object) -> bool:
    """The pre-SP22 seed shape: `simple` or `standard` opening with its own plan step."""
    steps = flow.get("steps") if isinstance(flow, dict) else None
    if not isinstance(steps, list):
        return False
    return steps[:2] == ["plan", "implement"] or steps[:3] == ["plan", "review_plan", "implement"]


def _one_session(flow: dict[str, Any]) -> dict[str, Any]:
    """The workflow without its plan steps, nor the routes into or out of them."""
    on_fail = flow.get("on_fail") or {}
    return {
        **flow,
        "steps": [step for step in flow["steps"] if step not in PLANNING],
        "on_fail": {k: v for k, v in on_fail.items() if k not in PLANNING and v not in PLANNING},
    }


def fix_old_defaults(paths: StorePaths, slug: str | None) -> list[str]:
    """Replace exactly the old defaults of one scope, keeping its comments."""
    own = settings.scope_layer(paths, slug)
    changes: dict[str, Any] = {}
    for key in old_defaults(paths, slug):
        if key == "tokens.per_ticket_max":
            changes[key] = NEW_TOKEN_CAP
        elif key == "fallback_on_rate_limit":
            changes["fallback_on_error"] = bool(own["fallback_on_rate_limit"])
        elif key == "loop_ask_at_cap":  # SP22: ask became escalate, its off became park
            if "loop_at_cap" not in own:
                changes["loop_at_cap"] = "escalate" if own[key] is not False else "park"
            changes[key] = None
        elif key.startswith("skill."):
            changes[key] = OLD_SKILL_CAPS[key.removeprefix("skill.")][1]
        elif key.startswith("workflows."):
            changes[key] = _one_session(own["workflows"][key.removeprefix("workflows.")])
        else:
            changes[key] = FALLBACK
    return configure.save_settings(changes, project=slug, by=BY).keys if changes else []


def checks(
    paths: StorePaths, *, fix: bool, statuses: Mapping[str, ProviderStatus] | None = None
) -> list[Note]:
    """Doctor's lines: projects without a test command or a checks step, old defaults,
    switched-on agents without a fallback (information), and, given the providers' states,
    models a CLI does not take (SP22)."""
    notes: list[Note] = []
    registry = load_registry(paths)
    for scope in [None, *sorted(registry.projects)]:
        name = scope or "defaults"
        stale = old_defaults(paths, scope)
        if stale and fix:
            fix_old_defaults(paths, scope)
            notes += [Note(f"{name}: {key} updated", scope, fixed=True) for key in stale]
        else:
            hint = "run: kengash doctor --fix"
            notes += [Note(_stale(name, key, hint), scope) for key in stale]
    for slug, entry in sorted(registry.projects.items()):
        notes += _project(paths, slug, entry.path, fix)
    notes += _fallbacks(paths, registry.projects)
    if statuses is not None:
        notes += model_notes(paths, statuses)
        notes += _auto_mode(paths, statuses)
    return notes


def _auto_mode(paths: StorePaths, statuses: Mapping[str, ProviderStatus]) -> list[Note]:
    """At most one auto-mode warning: the first scope that asks for it is enough."""
    claude = statuses.get("claude")
    if claude is None or not claude.installed:
        return []
    for scope in [None, *sorted(load_registry(paths).projects)]:
        try:
            resolved = settings.load(paths, scope)
        except (KengashError, UserError):
            continue
        note = auto_mode_note(claude, resolved.provider("claude").permission)
        if note is not None:
            return [note]
    return []


AUTO_MIN_VERSION = (2, 1, 283)  # the first Claude Code whose `-p` takes `--permission-mode auto`
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def auto_mode_note(status: ProviderStatus, permission: str) -> Note | None:
    """A warning when editing steps ask for auto mode from a Claude Code too old for it."""
    found = _VERSION.search(status.version or "")
    if permission != "auto" or found is None:
        return None
    version = tuple(int(part) for part in found.groups())
    if version >= AUTO_MIN_VERSION:
        return None
    need = ".".join(map(str, AUTO_MIN_VERSION))
    return Note(
        f"Claude Code {found.group(0)} is older than {need}, which auto mode needs: install "
        "a newer Claude Code, or switch providers.claude.permission to allowlist"
    )


CLAUDE_ID = re.compile(r"^claude-[a-z0-9.-]+$")  # a full model id, which `--model` also takes
CLAUDE_MORE = ("opusplan", "default")  # aliases beyond Claude.MODELS; any takes a `[1m]` suffix


def model_notes(paths: StorePaths, statuses: Mapping[str, ProviderStatus]) -> list[Note]:
    """One warning per model a switched-on agent names in `cli`, `fallback`, `escalate` or
    `by_importance` that its CLI does not take (SP22 spec §3.2). Claude takes its aliases
    and full ids; a CLI with a live list must list the model; an empty list proves nothing.
    A project names only what its own settings add."""
    notes: list[Note] = []
    seen: set[tuple[str, str, str]] = set()
    for scope in [None, *sorted(load_registry(paths).projects)]:
        try:
            resolved = settings.load(paths, scope)
        except (KengashError, UserError):
            continue
        for role, agent in sorted(resolved.agents.items()):
            if not agent.on:
                continue
            named = [
                ("cli", agent.cli),
                *(("fallback", cli) for cli in agent.fallback),
                *(("escalate", cli) for cli in agent.escalate),
                *((f"by_importance.{k}", cli) for k, cli in sorted(agent.by_importance.items())),
            ]
            for field, cli in named:
                if (role, field, cli) in seen:
                    continue
                seen.add((role, field, cli))
                problem = _unknown_model(cli, statuses)
                if problem:
                    message = f"{scope or 'defaults'}: {role} {field} {cli}: {problem}"
                    notes.append(Note(message, scope))
    return notes


def _unknown_model(cli: str, statuses: Mapping[str, ProviderStatus]) -> str | None:
    provider, model = split_cli(cli)
    if model is None:
        return None  # the CLI's default model
    if provider == "claude":
        base = model.removesuffix("[1m]")
        if base in (*Claude.MODELS, *CLAUDE_MORE) or CLAUDE_ID.match(base):
            return None
        return f"claude does not know this model (it takes {', '.join(Claude.MODELS)} or a full id)"
    status = statuses.get(provider)
    if status is None or not status.live_models or not status.models or model in status.models:
        return None
    listed = ", ".join(status.models[:4])
    return f"{provider} does not list this model (it lists {listed})"


def _project(paths: StorePaths, slug: str, repo: Path, fix: bool) -> list[Note]:
    try:
        resolved = settings.load(paths, slug)
    except KengashError:
        return []  # broken settings are reported elsewhere
    test, lint = detect_commands(repo) if repo.is_dir() else ("", "")
    if not resolved.project.test_cmd:
        if not test:
            message = f"project {slug} has no test command; set project.test_cmd"
            return [Note(message, slug, warning=False, info=True)]
        if fix:
            apply_checks(paths, slug, test, lint)
            return [Note(f"project {slug}: test command set to {test}", slug, fixed=True)]
        hint = "run: kengash doctor --fix"
        return [Note(f"project {slug} has no test command; detected: {test}; {hint}", slug)]
    if not check_changes(paths, slug, "", ""):
        return []
    _, routes = route_fixes(resolved)
    if fix:
        apply_checks(paths, slug, "", "")
        fixed = [f"project {slug}: {line}: fixed" for line in routes]
        return [Note(m, slug, fixed=True) for m in fixed or [f"project {slug}: checks step added"]]
    hint = "run: kengash doctor --fix"
    if routes:
        return [Note(f"project {slug}: {line}; {hint}", slug) for line in routes]
    return [Note(f"project {slug} runs no checks step; {hint}", slug)]


def _fallbacks(paths: StorePaths, registered: dict[str, Any]) -> list[Note]:
    """One information line per scope: switched-on agents without a fallback; a project
    names only those its own settings add to the defaults' list."""
    notes: list[Note] = []
    base: set[str] = set()
    for scope in [None, *sorted(registered)]:
        try:
            resolved = settings.load(paths, scope)
        except (KengashError, UserError):
            continue
        bare = {
            role
            for role, agent in resolved.agents.items()
            if agent.on and not agent.fallback and not agent.cli.startswith("shell")
        }
        shown = sorted(bare if scope is None else bare - base)
        if scope is None:
            base = bare
        if shown:
            message = f"{scope or 'defaults'}: agents without a fallback: {', '.join(shown)}"
            notes.append(Note(message, scope, warning=False, info=True))
    return notes
