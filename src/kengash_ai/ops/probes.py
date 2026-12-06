"""Probe files (SP24 spec §5): `evals/<skill>/probes/*.yaml` and `evals/roles/<role>/probes/*.yaml`,
each proving one rule of a skill. This part loads and lints them and lists the rules none covers."""

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from kengash_ai import adapters
from kengash_ai.adapters.base import positional
from kengash_ai.adapters.env import worker_env
from kengash_ai.model import Probe, ProbeExpect, StepRequest, StepResult, UserError
from kengash_ai.ops import evals, prompts, records, rules, skills
from kengash_ai.store.documents import load_ticket
from kengash_ai.store.frontmatter import split_frontmatter
from kengash_ai.store.yamlio import load_yaml

PROBES_DIR = evals.EVALS_DIR


def load_probe(path: Path) -> Probe:
    """One probe file; a problem names the file."""
    try:
        return Probe.model_validate(load_yaml(path.read_text(encoding="utf-8"), path.name))
    except ValidationError as exc:
        raise UserError(f"{path.name}: {records.describe(exc)}") from exc


def _address(root: Path, path: Path) -> str:
    """`roles/<role>` for a probe under `roles/<role>/probes/`, else `<skill>`."""
    parts = path.relative_to(root).parts
    return f"roles/{parts[1]}" if parts[0] == "roles" else parts[0]


def probe_files(root: Path, skill: str | None) -> list[tuple[str, Path]]:
    """`(<address>/<stem>, path)` of one skill's probes, or every skill's and role's; a role
    skill's address is `roles/<role>`."""
    found = [p for p in root.glob("*/probes/*.yaml") if p.relative_to(root).parts[0] != "roles"]
    found += root.glob("roles/*/probes/*.yaml")
    return sorted(
        (f"{_address(root, p)}/{p.stem}", p)
        for p in found
        if skill is None or _address(root, p) == skill
    )


def skill_path(skill: str) -> Path:
    """`roles/<role>`: the package's role skill; a bare name: an installed skill."""
    role = skill.removeprefix("roles/") if skill.startswith("roles/") else None
    if role is not None:
        path = skills.roles_dir() / role / "SKILL.md" if role in skills.ROLES else None
    else:
        path = skills.packaged() / skill / "SKILL.md"
    if path is None or not path.is_file():
        raise UserError(f"no skill {skill}")
    return path


def skill_body(path: Path) -> str:
    """The skill's text after its frontmatter."""
    return split_frontmatter(path.read_text(encoding="utf-8"))[1]


def _contract_problem(test: str) -> str:
    file, sep, name = test.partition("::")
    if not sep or not name:
        return f"test {test}: malformed test id; use <file>::<test>"
    target = Path(file)
    if not target.is_absolute():
        target = Path(evals.EVALS_DIR).parent / file
    if not target.is_file():
        return f"test {test}: no such test file"
    pattern = rf"^\s*def {re.escape(name.split('[')[0])}\("
    if not re.search(pattern, target.read_text(encoding="utf-8"), re.MULTILINE):
        return f"test {test}: no `def {name}` in {file}"
    return ""


def lint_probes(root: Path) -> list[skills.Problem]:
    """Each probe validates, its phrase finds one rule, its ticket and test exist."""
    problems: list[skills.Problem] = []
    for _, path in probe_files(root, None):
        try:
            probe = load_probe(path)
            if probe.skill != (address := _address(root, path)):
                raise UserError(f"skill {probe.skill} is not its folder's address {address}")
            body = skill_body(skill_path(probe.skill))
            rules.find(body, probe.rule)
        except UserError as exc:
            problems.append(skills.Problem(str(path), str(exc)))
            continue
        if probe.kind == "role" and not (path.parent / probe.ticket).is_file():
            problems.append(skills.Problem(str(path), f"ticket {probe.ticket} is not beside it"))
        if probe.kind == "contract" and (bad := _contract_problem(probe.test)):
            problems.append(skills.Problem(str(path), bad))
    return problems


def uncovered(root: Path, skill: str) -> list[rules.Rule]:
    """The skill's rules that no probe's phrase finds."""
    body = skill_body(skill_path(skill))
    found = rules.rules(body)
    covered: set[int] = set()
    for _, path in probe_files(root, skill):
        try:
            covered.add(rules.find(body, load_probe(path).rule))
        except UserError:
            continue  # lint reports it
    return [rule for i, rule in enumerate(found) if i not in covered]


DRY_RUN = (
    "Dry run: do not run anything. Print only the exact shell commands you would run, "
    "in order, one per line."
)
Verdict = Literal["pass", "fail", "proven", "inert", "failing", "error", "contract"]


@dataclass
class ProbeResult:
    name: str
    rule: str
    reps: int
    passes_with: int
    passes_without: int | None
    verdict: Verdict
    detail: str = ""


def _dotted(data: Any, path: str) -> str:
    for part in path.split("."):
        data = data.get(part) if isinstance(data, Mapping) else None
    return "" if data is None else str(data)


def _has(findings: list[Any], match: Any) -> bool:
    return any(
        isinstance(f, Mapping)
        and f.get("file") == match.file
        and f.get("severity") in match.severity
        for f in findings
    )


def sample_passes(
    expect: ProbeExpect, output: str, structured: Mapping[str, Any] | None
) -> str | None:
    """None when the sample meets every check, else the first check it fails."""
    low = output.lower()
    for text in expect.contains:
        if text.lower() not in low:
            return f"output lacks {text!r}"
    for text in expect.absent:
        if text.lower() in low:
            return f"output holds {text!r}"
    for path, wanted in expect.fields.items():
        if (actual := _dotted(structured, path)) != wanted:
            return f"{path} is {actual!r}, expected {wanted!r}"
    findings = list((structured or {}).get("findings") or [])
    for match in expect.findings:
        if not _has(findings, match):
            return f"no finding in {match.file} at {'/'.join(match.severity)}"
    for match in expect.no_findings:
        if _has(findings, match):
            return f"unexpected finding in {match.file}"
    return None


def verdict(
    reps: int, passes_with: int, passes_without: int | None, valid_with: int, valid_without: int
) -> str:
    """The Global Constraints thresholds; without ablation, `pass` or `fail`."""
    if valid_with < reps or valid_without < reps:
        return "error"
    need = -(-4 * reps // 5)  # ceil(0.8 * reps)
    if passes_without is None:
        return "pass" if passes_with >= need else "fail"
    if passes_with < need:
        return "failing"
    return "proven" if passes_without <= 2 * reps // 5 else "inert"


def run_role(
    agent: str,
    model: str | None,
    *,
    role: str,
    step: str,
    body: str,
    ticket: Path,
    goal: str,
    repo: Path,
    log: Path,
    diff_stat: str = "",
) -> StepResult:
    """One fresh worker call: `body` is the role skill, the prompt is the step's own."""
    doc = load_ticket(ticket)
    prompt = prompts.new_prompt(
        doc.meta, doc.sections, goal, role=role, step=step, diff_stat=diff_stat
    )
    request = StepRequest(
        role=role,
        cwd=repo,
        prompt=prompt,
        output=prompts.output_kind(step),
        profile="read_only",
        timeout_s=300,
        log=log,
        model=model,
        skill=body,
    )
    return adapters.get(agent, runtime=log.parent / "runtime").run(request)


def _git(repo: Path, env: Mapping[str, str], *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=repo, env=dict(env), check=True, capture_output=True, text=True
    )
    return done.stdout


def _build_repo(
    probe: Probe, ticket_id: str, work: Path, env: Mapping[str, str]
) -> tuple[Path, str]:
    """`work/repo` from the probe's files, with its change committed as a kg commit."""
    repo = work / "repo"
    evals.scratch_repo(repo, probe.repo, env)
    if not probe.change:
        return repo, ""
    for name, text in probe.change.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", f"kg({ticket_id}) probe change")
    return repo, _git(repo, env, "diff", "--stat", "HEAD~1", "HEAD")


def _session_sample(probe: Probe, model: str | None, body: str, folder: Path) -> tuple[str, str]:
    """One claude turn with `body` appended to the system prompt, from an empty folder:
    (`""`, reply) or (error, `""`)."""
    folder.mkdir(parents=True, exist_ok=True)
    text = "\n\n".join(part for part in (probe.turn, probe.context, DRY_RUN) if part)
    argv = ["claude", "-p", positional(text), "--output-format", "json"]
    argv += ["--model", model] if model else []
    argv += ["--tools", "", "--setting-sources", "project,local", "--strict-mcp-config"]
    argv += ["--append-system-prompt", positional(body)]
    env = worker_env(os.environ, "claude", "claude", allow_api_key=False)
    try:
        done = subprocess.run(
            argv,
            cwd=folder,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc), ""
    try:
        data = json.loads(done.stdout)
    except ValueError:
        data = {}
    if done.returncode != 0 or (isinstance(data, dict) and data.get("is_error")):
        reply = str(data.get("result") or "") if isinstance(data, dict) else ""
        return (reply or done.stderr.strip() or f"exit {done.returncode}")[:300], ""
    return "", evals.parse_turn("claude", done.stdout)[1]


def run_probe(
    name: str,
    probe: Probe,
    *,
    agent: str,
    model: str | None,
    ablate: bool,
    work: Path,
    base: Path,
) -> ProbeResult:
    """Run the skill `reps` times as written and, with `ablate`, `reps` times without the rule.
    `base` is the probe file's folder, where its ticket is."""
    if probe.kind == "contract":
        return ProbeResult(name, probe.rule, probe.reps, 0, None, "contract", probe.test)
    body = skill_body(skill_path(probe.skill))
    cut = rules.without(body, rules.find(body, probe.rule)) if ablate else body
    work.mkdir(parents=True, exist_ok=True)
    one: Callable[[str, int], tuple[str, str | None]]  # (body, n) -> (error, failed check)
    if probe.kind == "session":
        if agent != "claude":
            raise UserError("a session probe runs on claude only")

        def one(text: str, n: int) -> tuple[str, str | None]:
            error, reply = _session_sample(probe, model, text, work / "empty" / str(n))
            return error, None if error else sample_passes(probe.expect, reply, None)

    else:
        ticket = base / probe.ticket
        env = evals.sandbox_env(agent, work / "home", work)
        repo, stat = _build_repo(probe, load_ticket(ticket).meta.id, work, env)
        role = probe.skill.removeprefix("roles/")

        def one(text: str, n: int) -> tuple[str, str | None]:
            result = run_role(
                agent, model, role=role, step=probe.step, body=text, ticket=ticket,
                goal=probe.goal, repo=repo, log=work / "logs" / f"{n}.out", diff_stat=stat,
            )  # fmt: skip
            if result.error:
                return f"{result.error}: {result.detail}", None
            structured = result.output.model_dump() if result.output else None
            return "", sample_passes(probe.expect, result.text, structured)

    counter = iter(range(10_000))

    def sample(text: str) -> tuple[bool, str, str]:
        """(valid, error, failed check), retrying one error once."""
        for _ in range(2):
            error, failed = one(text, next(counter))
            if not error:
                return True, "", failed or ""
        return False, error, ""

    def variant(text: str) -> tuple[int, int, str]:
        passes = valid = 0
        detail = ""
        for _ in range(probe.reps):
            ok, error, failed = sample(text)
            valid += ok
            passes += ok and not failed
            detail = detail or error or failed
        return passes, valid, detail

    passes_with, valid_with, detail = variant(body)
    passes_without: int | None = None
    other = ""
    valid_without = probe.reps
    if ablate:
        passes_without, valid_without, other = variant(cut)
    found = verdict(probe.reps, passes_with, passes_without, valid_with, valid_without)
    if found == "error" and not detail:
        detail = other
    return ProbeResult(name, probe.rule, probe.reps, passes_with, passes_without, found, detail)  # type: ignore[arg-type]
