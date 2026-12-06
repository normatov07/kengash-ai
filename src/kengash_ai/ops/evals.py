"""Skill evals (SP4 spec decisions 11 to 13): scenarios replayed headless against a
temporary store and scratch repo, on each agent, with their expectations checked."""

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

import kengash_ai
from kengash_ai import journal, settings
from kengash_ai.adapters import stream
from kengash_ai.adapters.base import positional
from kengash_ai.adapters.env import worker_env
from kengash_ai.adapters.process import run_process
from kengash_ai.model import (
    EvalScenario,
    Event,
    Expect,
    JournalMatch,
    NeedsSetup,
    RecordsExpect,
    UserError,
)
from kengash_ai.ops import agents, lifecycle, records, skills
from kengash_ai.store import runtime
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.registry import load_registry
from kengash_ai.store.yamlio import load_yaml

EVALS_DIR = Path(kengash_ai.__file__).resolve().parents[2] / "evals"
PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
HEX8 = re.compile(r"\b[0-9a-f]{8}\b")
CHEAPEST: dict[str, str | None] = {
    "claude": "haiku",
    "codex": None,
    "antigravity": "gemini-4-hydrogen-low",  # agy retired gemini-3.8 (SP22)
}
# beyond the user's grant (`skills.install_grant`, in the sandbox's settings.local.json): a
# headless run cannot answer a prompt, and plan, ticket and memory scenarios run write verbs
CLAUDE_TOOLS = ("Read", "Grep", "Glob", "Bash(kengash:*)")
# agy's allow-rules for the same, plus the read-only commands agy reaches for to look
# around (a denied command ends a headless agy turn with no reply). agy checks each part of
# a chained or redirected command line, so `ls && touch x` and `ls > x` stay denied.
AGY_ALLOW = (
    "command(kengash)",
    "command(ls)",
    "command(pwd)",
    "command(git status)",
    "command(git diff)",
    "command(git log)",
    "read_file(*)",
)
# Headless agy ends its turn, with no reply, on the first command these rules deny; claude
# is told of a denial and goes on. agy reads a workspace AGENTS.md, so its runs get this.
AGY_RULE = """\
# Eval session rules

The shell here runs only `kengash`, `ls`, `pwd`, `git status`, `git diff` and `git log`.
Any other command is denied and ends your turn with no reply. Look at files with your file
tools (`read_file`, `list_dir`, `grep_search`), never with `find`, `cat` or `grep` in the
shell, and run each `kengash` command as its own call.
"""
BIN = Path(sys.executable).parent  # this interpreter's console scripts, kengash among them
TAIL = 400


AGENTS = ("claude", "codex", "antigravity")


@dataclass
class EvalRun:
    name: str
    agent: str
    passed: bool
    failure: str
    work: Path


def load(path: Path) -> EvalScenario:
    """One scenario file; a problem names the file."""
    try:
        return EvalScenario.model_validate(load_yaml(path.read_text(encoding="utf-8"), path.name))
    except ValidationError as exc:
        raise UserError(f"{path.name}: {records.describe(exc)}") from exc


def scenarios(root: Path, skill: str | None) -> list[tuple[str, Path]]:
    """`(<skill>/<scenario>, path)` for one skill's scenarios, or every skill's."""
    pattern = f"{skill}/*.yaml" if skill else "*/*.yaml"
    found = sorted(root.glob(pattern))
    if not found:
        raise UserError(f"no eval scenarios for {skill or 'any skill'} in {root}")
    return [(f"{path.parent.name}/{path.stem}", path) for path in found]


def _fields(event: Event) -> dict[str, str]:
    """An event's fields as text, its extra fields included, for a journal match."""
    return {key: _text(value) for key, value in event.model_dump(mode="json").items()}


def _text(value: object) -> str:
    return json.dumps(value) if isinstance(value, bool) or value is None else str(value)


def _wanted(match: JournalMatch, values: Mapping[str, str]) -> dict[str, str]:
    """A journal expectation as the fields an event must carry: an event type alone, or a
    type with fields (each `{name}` filled)."""
    if isinstance(match, str):
        return {"type": match}
    return {key: fill(_text(value), values) for key, value in match.items()}


def _matches(event: dict[str, str], match: JournalMatch, values: Mapping[str, str]) -> bool:
    return all(event.get(key) == value for key, value in _wanted(match, values).items())


def _said(match: JournalMatch, values: Mapping[str, str]) -> str:
    """`step.end`, or `step.end with by: session, loop: 2`."""
    wanted = _wanted(match, values)
    kind = wanted.pop("type")
    rest = ", ".join(f"{key}: {value}" for key, value in wanted.items())
    return f"{kind} with {rest}" if rest else kind


def fill(text: str, values: Mapping[str, str]) -> str:
    """`text` with each `{name}` that `values` knows replaced."""
    return PLACEHOLDER.sub(lambda match: values.get(match.group(1), match.group(0)), text)


def run_evals(
    skill: str | None,
    *,
    agents_: Sequence[str] | None,
    model: str | None,
    baseline: bool,
    root: Path = EVALS_DIR,
    keep: Path | None = None,
) -> tuple[list[EvalRun], Path]:
    """Every scenario of `skill` (or of every skill) on each agent; the runs and the
    folder that holds their transcripts."""
    named = scenarios(root, skill)
    chosen = _agents(agents_)
    base = keep or Path(tempfile.mkdtemp(prefix="kengash-eval-"))
    runs: list[EvalRun] = []
    for name, path in named:
        scenario = load(path)
        for agent in chosen:
            work = base / f"{name.replace('/', '-')}-{agent}"
            used = model or CHEAPEST[agent]
            runs.append(
                run_scenario(name, scenario, agent, work=work, model=used, baseline=baseline)
            )
    return runs, base


def _agents(named: Sequence[str] | None) -> list[str]:
    """The named agents, each installed and signed in; by default every usable one."""
    with tempfile.TemporaryDirectory() as scratch:
        detect = agents.detector(StorePaths(Path(scratch)))
        if named is None:
            usable = [agent for agent in AGENTS if detect(agent).usable]
            if not usable:
                raise NeedsSetup("no agent CLI is installed and signed in")
            return usable
        chosen: list[str] = []
        for raw in named:
            agent = skills.ALIASES.get(raw.strip(), raw.strip())
            if agent not in AGENTS:
                raise UserError(f"unknown agent {agent}; use claude, codex or antigravity")
            problem = agents.problem(agent, detect)
            if problem is not None:
                raise NeedsSetup(problem)
            chosen.append(agent)
        return chosen


def agent_values(agent: str, model: str | None) -> dict[str, str]:
    """`{agent}`, `{model}` and `{cli}` (`<agent>/<model>`, or the agent alone), so a
    scenario can put workers and reviewers on the conductor's own CLI and model, and `{kg}`,
    how that agent types a kengash command (`/kengash:`, `$kengash-` or `/kengash-`)."""
    kg = skills.SPELLING.get(agent, f"/{skills.PLUGIN}:")  # agy evals install copies
    cli = f"{agent}/{model}" if model else agent
    return {"agent": agent, "model": model or "", "cli": cli, "kg": kg}


def conductor_argv(
    agent: str,
    turn: str,
    *,
    model: str | None,
    session: str | None,
    plugin_dir: Path | None = None,
    worktrees: Path | None = None,
    reply_dir: Path | None = None,
    store: Path | None = None,
    grant_only: bool = False,
) -> list[str]:
    """One headless conductor turn (SP4 spec §5): a new session, or `session` resumed;
    claude loads the installed plugin with `--plugin-dir`, since `-p` skips project plugins.
    With `grant_only` (a solo or lead loop) claude gets no kengash rule of its own: only the
    user's grant in the sandbox's settings.local.json, so a pass proves that grant suffices."""
    text = positional(turn)
    if agent == "claude":
        argv = ["claude", "-p", text, "--output-format", "json"]
        argv += ["--resume", session] if session else []
        argv += ["--model", model] if model else []
        argv += ["--plugin-dir", str(plugin_dir)] if plugin_dir else []
        argv += ["--setting-sources", "project,local", "--strict-mcp-config"]
        tools = [tool for tool in CLAUDE_TOOLS if not (grant_only and tool.startswith("Bash("))]
        deny: list[str] = []
        if worktrees is not None:  # a solo or lead session edits the sandbox's worktrees
            # under the user's own grant (`grant_sandbox`), and writes its reply.json outside
            # them and the repo: that folder is the one edit the eval adds
            if reply_dir is not None:
                tools.append(skills.edit_rule(reply_dir))
            # deny wins and the worktrees live in the store, so deny each other entry of it:
            # the conductor never edits plans, tickets or the journal (hard rule 4)
            if store is not None and store.is_dir():
                deny = [skills.edit_rule(e) for e in sorted(store.iterdir()) if e != worktrees]
        argv += ["--permission-mode", "dontAsk", "--allowedTools", *tools]
        return [*argv, "--disallowedTools", *deny] if deny else argv
    if agent == "antigravity":
        # stream-json: the transcript shows each tool call, a denied command among them
        argv = ["agy", "-p", text, "--output-format", "stream-json"]
        argv += ["--conversation", session] if session else []
        argv += ["--model", model] if model else []
        # no --sandbox: it mounts ~/.gemini read-only, so every agy that kengash starts
        # (its sign-in check, agy workers) failed; a denied action ends the turn headless
        allow = {"permissions": {"allow": list(AGY_ALLOW)}}
        return [*argv, "--settings", json.dumps(allow, separators=(",", ":"))]
    if agent == "codex":
        flags = ["--json", "--ignore-user-config", "--dangerously-bypass-approvals-and-sandbox"]
        flags += ["-m", model] if model else []
        if session:
            return ["codex", "exec", "resume", *flags, session, text]
        return ["codex", "exec", *flags, text]
    raise UserError(f"unknown agent {agent}; use claude, codex or antigravity")


def parse_turn(agent: str, stdout: str) -> tuple[str | None, str]:
    """The session id and the reply text of one turn's output."""
    if agent == "codex":
        session, reply = None, ""
        for line in stdout.splitlines():
            with contextlib.suppress(ValueError):
                event = json.loads(line)
                if event.get("type") == "thread.started":
                    session = event.get("thread_id")
                item = event.get("item") or {}
                if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                    reply = str(item.get("text", ""))
        return session, reply
    if agent == "antigravity":
        event = stream.result(stdout, key="event", value="result")
        data = event.get("result") if event and event.get("event") == "result" else event
        if isinstance(data, dict):
            return data.get("conversation_id"), str(data.get("response") or "")
        init = stream.first(stdout, key="event", value="init")
        if init is not None:  # the turn ended without a result: no reply
            return init.get("conversation_id"), ""
        return None, stdout.strip()[-TAIL:]
    try:
        data = json.loads(stdout)
    except ValueError:
        return None, stdout.strip()[-TAIL:]
    if agent == "claude":
        return data.get("session_id"), str(data.get("result") or "")
    return data.get("conversation_id"), str(data.get("response") or "")


def run_scenario(
    name: str,
    scenario: EvalScenario,
    agent: str,
    *,
    work: Path,
    model: str | None,
    baseline: bool = False,
    source: Path | None = None,
) -> EvalRun:
    """Build the sandbox, run every turn headless, stop leftover workers, check."""
    home, repo = work / "home" / ".kengash", work / "repo"
    paths = StorePaths(home)
    env = _env(agent, home, work)

    def failed(reason: str) -> EvalRun:
        return EvalRun(name, agent, False, reason, work)

    _scratch_repo(repo, scenario.files, env)
    values = agent_values(agent, model)
    (work / "reply").mkdir(exist_ok=True)  # the one folder outside worktrees a session may write
    values["reply_dir"] = str(work / "reply")
    init = _kengash(["init", str(repo)], env, repo)
    if init.returncode != 0:
        return failed(f"kengash init failed: {_tail(init.stderr)}")
    slug = next(iter(load_registry(paths).projects))
    if scenario.settings:
        for target in (paths.defaults / "SETTINGS.md", paths.project(slug).settings):
            target.write_text(fill(scenario.settings, values), encoding="utf-8")
    for number, step in enumerate(scenario.setup, 1):
        args = [fill(arg, values) for arg in step.args]
        done = _kengash(args, env, repo, stdin=fill(step.stdin, values))
        if done.returncode != 0:
            return failed(f"setup step {number} failed: {_tail(done.stderr or done.stdout)}")
        if step.save:
            found = HEX8.search(done.stdout)
            if found is None:
                return failed(f"setup step {number} printed no id to save")
            values[step.save] = found.group(0)
    if agent == "claude":  # solo and lead sessions edit the sandbox's worktrees (ruling R21)
        grant_sandbox(repo, paths)
    if not baseline:
        # agy has no per-session plugin flag: copies keep the user's agy plugins untouched
        skills.install([agent], root=repo, source=source, agy_plugin=False)
    if agent == "antigravity":  # before the turns: the clean check leaves it out
        (repo / "AGENTS.md").write_text(AGY_RULE, encoding="utf-8")
    try:
        return _turns(name, scenario, agent, work, model, values, paths, slug, repo, env)
    finally:
        _stop_ui(paths)  # a UI the conductor started never outlives the run


def grant_sandbox(repo: Path, paths: StorePaths) -> None:
    """Give Claude Code the user's grant over the sandbox store's worktrees (the folder, the
    session's commands and edits inside it: `skills.install_grant`, the same helper) in the
    scratch repo's `.claude/settings.local.json` (loaded by `--setting-sources
    project,local`), and keep that file out of git, so no commit or worktree carries it.
    Done for every claude scenario: a team one never edits there."""
    skills.install_grant(repo / ".claude" / "settings.local.json", paths.worktrees)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    seen = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    line = ".claude/settings.local.json"
    if line not in seen.splitlines():
        exclude.write_text(f"{seen}{line}\n", encoding="utf-8")


def _turns(
    name: str,
    scenario: EvalScenario,
    agent: str,
    work: Path,
    model: str | None,
    values: dict[str, str],
    paths: StorePaths,
    slug: str,
    repo: Path,
    env: dict[str, str],
) -> EvalRun:
    def failed(reason: str) -> EvalRun:
        return EvalRun(name, agent, False, reason, work)

    session: str | None = None
    reply = ""
    folder = repo / skills.AGENT_DIRS["claude"] / skills.PLUGIN
    plugin = folder if folder.is_dir() else None  # none in a baseline run
    before = _changes(repo)  # installed skills are the runner's, not the conductor's
    # a solo or lead loop is the session path the user's grant is for: test it on that alone
    grant_only = scenario.skill == "loop" and settings.load(paths, slug).mode in ("solo", "lead")
    try:
        for number, turn in enumerate(scenario.turns, 1):
            argv = conductor_argv(
                agent,
                fill(turn, values),
                model=model,
                session=session,
                plugin_dir=plugin,
                worktrees=paths.worktrees,
                reply_dir=work / "reply",
                store=paths.home,
                grant_only=grant_only,
            )
            log = work / f"turn-{number}.out"
            result = run_process(argv, cwd=repo, env=env, timeout_s=scenario.timeout_s, log=log)
            if result.timed_out:
                return failed(f"turn {number} timed out after {scenario.timeout_s} s")
            if result.exit_code != 0:
                return failed(f"turn {number} exit {result.exit_code}: {_tail(result.stderr)}")
            found_session, reply = parse_turn(agent, result.stdout)
            session = found_session or session
    finally:
        _stop_workers(paths)
    problem = check(scenario.expect, paths, slug, values, reply)
    if problem is None and scenario.expect.clean:
        changed = sorted(_changes(repo) - before)
        problem = f"the repo has changes: {', '.join(changed)}" if changed else None
    return EvalRun(name, agent, problem is None, problem or "", work)


def check(
    expect: Expect, paths: StorePaths, slug: str, values: Mapping[str, str], reply: str
) -> str | None:
    """The first expectation the store, the journal or the reply misses, or None."""
    events = [_fields(event) for event in journal.read(paths)] if paths.journal.is_dir() else []
    for match in expect.journal:
        if not any(_matches(event, match, values) for event in events):
            return f"journal has no {_said(match, values)}"
    for match in expect.absent:
        if any(_matches(event, match, values) for event in events):
            return f"journal has {_said(match, values)}"
    plans = [
        doc.meta.model_dump(mode="json") for doc in records.project_plans(paths, slug).values()
    ]
    tickets = [
        doc.meta.model_dump(mode="json") for doc in records.project_tickets(paths, slug).values()
    ]
    for noun, wanted, found in (("plan", expect.plans, plans), ("ticket", expect.tickets, tickets)):
        problem = _records(noun, wanted, found, values)
        if problem:
            return problem
    for file, texts in (("MEMORY.md", expect.memory), ("DECISIONS.md", expect.decisions)):
        content = (paths.memory / file).read_text(encoding="utf-8") if texts else ""
        for text in texts:
            if fill(text, values) not in content:
                return f'{file} lacks "{text}"'
    if expect.ui:
        record = runtime.load_ui(paths)
        if record is None or not lifecycle.pid_alive(record.pid):
            return "the UI server is not running"
    for text in expect.reply:  # `a | b`: either wording will do
        if not any(word.strip() in reply for word in fill(text, values).split(" | ")):
            return f'the reply lacks "{text}"'
    return None


def _records(
    noun: str, wanted: RecordsExpect | None, found: list[dict[str, Any]], values: Mapping[str, str]
) -> str | None:
    if wanted is None:
        return None
    if wanted.count is not None and len(found) != wanted.count:
        return f"{noun}s: {len(found)}, expected {wanted.count}"
    if wanted.min is not None and len(found) < wanted.min:
        return f"{noun}s: {len(found)}, expected at least {wanted.min}"
    for record in found:
        for field, expected in wanted.fields.items():
            actual = _dotted(record, field)
            if actual != fill(expected, values):
                return (
                    f"{noun} {record['id']}: {field} is {actual}, expected {fill(expected, values)}"
                )
    return None


def _dotted(record: Mapping[str, Any], field: str) -> str:
    value: Any = record
    for part in field.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    return "" if value is None else str(value)


def _env(agent: str, home: Path, work: Path) -> dict[str, str]:
    """The conductor's environment: no API keys or conductor markers, its own store and
    git identity, and this interpreter's `kengash` first on PATH."""
    work.mkdir(parents=True, exist_ok=True)
    config = work / "gitconfig"
    config.write_text("[user]\n\tname = Eval\n\temail = eval@example.com\n", encoding="utf-8")
    env = worker_env(os.environ, agent, agent, allow_api_key=False)
    env |= {"KENGASH_HOME": str(home), "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
    env.pop("HARNESS_HOME", None)  # the sandbox store, whatever the caller set
    env["PATH"] = os.pathsep.join([str(BIN), env.get("PATH", "")])
    env["BROWSER"] = "true"  # `kengash ui open` opens no window on the user's desktop
    env["KENGASH_WATCH"] = "off"  # nor a viewer tab or a notification (SP13)
    return env


def _scratch_repo(repo: Path, files: Mapping[str, str], env: Mapping[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for name, text in {"README.md": "scratch\n", **files}.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "scratch"]):
        subprocess.run(["git", *args], cwd=repo, env=dict(env), check=True, capture_output=True)


def _kengash(
    args: list[str], env: Mapping[str, str], cwd: Path, *, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(BIN / "kengash"), *args],
        cwd=cwd,
        env=dict(env),
        input=stdin,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _changes(repo: Path) -> set[str]:
    """Paths `git status` reports in the scratch repo (its store link is excluded)."""
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    return {line[3:] for line in status.stdout.splitlines() if line.strip()}


def _stop_ui(paths: StorePaths) -> None:
    """End the sandbox store's UI server, if the conductor started one."""
    record = runtime.load_ui(paths)
    if record is None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(record.pid, signal.SIGTERM)
    for _ in range(50):
        if not lifecycle.pid_alive(record.pid):
            break
        time.sleep(0.05)
    runtime.drop_ui(paths)


def _stop_workers(paths: StorePaths) -> None:
    """End the process group of every worker the conductor left running."""
    for record in runtime.load_workers(paths):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(record.pid, signal.SIGTERM)


def _tail(text: str) -> str:
    return " ".join(text.strip().splitlines()[-3:])[-TAIL:]
