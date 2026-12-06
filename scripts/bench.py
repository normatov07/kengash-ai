"""The benchmark (SP24 spec §5.2): fixed tickets run through the real pipeline in a sandbox
store, scored by hidden checks, so two versions of the role skills can be compared.

Repo-only, never shipped: `make bench REF=… CASES=… REPS=…` and `make bench-compare A=… B=…`.
It spends subscription quota and never runs in `make check`; the unit tests drive it with the
fake CLIs. Each case is `bench/cases/<name>/` (see bench/README.md).
"""

import argparse
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NoReturn

from pydantic import ConfigDict, ValidationError
from pydantic.dataclasses import dataclass as checked

from kengash_ai import journal, settings
from kengash_ai.model import KengashError, ReviewOutput, UserError
from kengash_ai.model.settings import split_cli
from kengash_ai.ops import evals, probes, records, skills
from kengash_ai.store import documents
from kengash_ai.store.paths import StorePaths
from kengash_ai.store.registry import load_registry
from kengash_ai.store.yamlio import load_yaml

REPO = Path(__file__).resolve().parents[1]
CASES_DIR = REPO / "bench" / "cases"
RESULTS_DIR = REPO / "bench" / "results"
# under every case's own settings: no memory harvest spends quota after a merge
BASE_SETTINGS = "memory.harvest: off\n"
READY = "in_queue/ready"
WAIT_S = 300  # one `kengash wait`
HIDDEN_S = 900  # the hidden checks
NEAR = 3  # a finding this many lines from a seeded line finds it
# review-call errors the skill under test can cause: a failed case, not an error (ruling R7c)
SKILL_ERRORS = ("schema", "empty")
TAIL = 400


@checked(frozen=True)
class Seeded:
    file: str
    line: int
    label: str


@checked(config=ConfigDict(extra="forbid"))
class Case:
    name: str
    kind: Literal["loop", "review"]
    needs: list[str] = field(default_factory=list)  # binaries on PATH, else the case is skipped
    settings: str = ""  # the project's SETTINGS.md
    plan: str = ""  # the plan's prompt
    tickets: str = ""  # the YAML list for `kengash ticket add`
    hidden: str = ""  # a shell command, run in a fresh checkout of main with hidden/ copied in
    allowed: list[str] = field(default_factory=list)  # globs a surgical change stays within
    reference_lines: int = 0  # lines a hand-written solution adds
    timeout_min: int = 40
    step: list[str] = field(default_factory=lambda: ["review_code", "security"])
    seeded: list[Seeded] = field(default_factory=list)


@dataclass
class CaseResult:
    name: str
    skipped: str = ""
    passed: bool = False
    status: str = ""
    rounds: int = 0
    outside: list[str] = field(default_factory=list)
    added_lines: int = 0
    tokens: int = 0
    seconds: float = 0.0
    recall: float | None = None
    false_positives: int | None = None
    # why the case could not be measured: a review call's error that is not the skill's (auth,
    # rate_limit, network, timeout, crash, stuck, model), or a loop ticket left waiting for
    # quota; `compare` leaves that run out, as a skipped case (rulings R7, R7a, R7b)
    error: str = ""


@dataclass
class Sandbox:
    """A case's store, project and scratch repo, its tickets added."""

    paths: StorePaths
    slug: str
    repo: Path
    env: dict[str, str]
    ids: list[str]
    base: str  # main before any ticket


def case_names() -> list[str]:
    """Every case, but those named `_…` (the unit tests' own)."""
    found = (path.parent.name for path in CASES_DIR.glob("*/case.yaml"))
    return sorted(name for name in found if not name.startswith("_"))


def load_case(name: str) -> Case:
    """`bench/cases/<name>/case.yaml`; a problem names the case."""
    path = CASES_DIR / name / "case.yaml"
    if not path.is_file():
        raise UserError(f"no benchmark case {name} in {CASES_DIR}")
    source = f"{name}/case.yaml"
    data = load_yaml(path.read_text(encoding="utf-8"), source)
    if not isinstance(data, dict):
        raise UserError(f"{source}: expected key: value lines")
    if "name" in data:
        raise UserError(f"{source}: name comes from the folder")
    try:
        case = Case(name=name, **data)
    except ValidationError as exc:
        raise UserError(f"{source}: {records.describe(exc)}") from exc
    wanted = ("plan", "tickets", "hidden") if case.kind == "loop" else ("plan", "tickets", "seeded")
    missing = [key for key in wanted if not getattr(case, key)]
    if missing:
        raise UserError(f"{source}: a {case.kind} case needs {', '.join(missing)}")
    if case.kind == "review" and not (CASES_DIR / name / "change").is_dir():
        raise UserError(f"{name}: a review case needs change/")
    return case


def store_of(work: Path) -> StorePaths:
    """The sandbox store of a case's work folder."""
    return StorePaths(work / "home" / ".kengash")


def roles_at(ref: str, folder: Path) -> Path:
    """Every role skill as it was at `ref`, written to `folder/<role>/SKILL.md`."""
    for role in skills.ROLES:
        spec = f"{ref}:src/kengash_ai/roles/{role}/SKILL.md"
        shown = subprocess.run(
            ["git", "show", spec], cwd=REPO, capture_output=True, text=True, check=False
        )
        if shown.returncode != 0:
            raise UserError(f"git show {spec} failed: {_tail(shown.stderr)}")
        (folder / role).mkdir(parents=True, exist_ok=True)
        (folder / role / "SKILL.md").write_text(shown.stdout, encoding="utf-8")
    return folder


def run(
    cases: Sequence[str] | None, *, ref: str | None, reps: int, out: Path, keep: bool = False
) -> Path:
    """Each case `reps` times, on the role skills of `ref` (the working tree's without one);
    the results file in `out`, rewritten after each case. `complete` is false when a case
    timed out or errored, or the run was interrupted; leftover workers are stopped either way.
    The sandboxes live in one temporary folder outside any repo, so no worker loads a repo's
    CLAUDE.md or AGENTS.md (ruling R9); it is removed at the end unless `keep`."""
    loaded = [load_case(name) for name in (cases or case_names())]
    if not loaded:
        raise UserError(f"no benchmark cases in {CASES_DIR}")
    out = out.resolve()  # sandboxes run commands from their repo: no relative paths
    label = ref or "worktree"
    stem = f"{date.today().isoformat()}-{re.sub(r'[^A-Za-z0-9._-]+', '-', label)}"
    path = out / f"{stem}.json"
    results: list[CaseResult] = []
    complete = False
    before = os.environ.get(skills.ROLES_ENV)
    base = Path(tempfile.mkdtemp(prefix="kengash-bench-"))
    print(f"sandboxes: {base}", flush=True)
    try:
        if ref:
            os.environ[skills.ROLES_ENV] = str(roles_at(ref, base / "roles"))
        else:
            os.environ.pop(skills.ROLES_ENV, None)
        skills.roles_dir()  # a swapped folder missing a role stops here, named
        for case in loaded:
            for rep in range(1, reps + 1):
                work = base / f"{case.name}-{rep}"
                try:
                    result = run_case(case, work=work)
                finally:
                    evals.stop_workers(store_of(work))
                results.append(result)
                _write(path, label, False, results)
                if result.skipped:
                    break  # a missing toolchain is missing on every rep
        complete = not any(r.status.startswith("timeout") or r.error for r in results)
    except KeyboardInterrupt:
        print("interrupted: the results are partial", file=sys.stderr)
    finally:
        if before is None:
            os.environ.pop(skills.ROLES_ENV, None)
        else:
            os.environ[skills.ROLES_ENV] = before
        _write(path, label, complete, results)
        if keep:
            print(f"kept: {base}", flush=True)
        else:
            shutil.rmtree(base, ignore_errors=True)
    return path


def _write(path: Path, ref: str, complete: bool, results: list[CaseResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "ref": ref,
        "date": date.today().isoformat(),
        "complete": complete,
        "results": [asdict(result) for result in results],
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def run_case(case: Case, *, work: Path) -> CaseResult:
    """One case in a fresh sandbox under `work`; skipped when a needed binary is missing."""
    missing = [binary for binary in case.needs if shutil.which(binary) is None]
    if missing:
        return CaseResult(case.name, skipped=f"needs {', '.join(missing)}")
    shutil.rmtree(work, ignore_errors=True)
    box = _sandbox(case, work)
    return _loop(case, box, work) if case.kind == "loop" else _review(case, box, work)


def _sandbox(case: Case, work: Path) -> Sandbox:
    """A store and scratch repo as evals build them: `init` in team mode, the case's settings,
    then its plan (`--mode quick`) and tickets."""
    paths = store_of(work)
    repo = work / "repo"
    env = evals.sandbox_env("bench", paths.home, work)
    evals.scratch_repo(repo, _files(CASES_DIR / case.name / "repo"), env)
    _ok(evals.kengash(["init", str(repo), "--mode", "team"], env, repo), "init")
    slug = next(iter(load_registry(paths).projects))
    (paths.defaults / "SETTINGS.md").write_text(BASE_SETTINGS, encoding="utf-8")
    paths.project(slug).settings.write_text(case.settings, encoding="utf-8")
    title = ["--title", f"bench {case.name}"]
    plan = evals.kengash(
        ["plan", "new", "--mode", "quick", *title, "--json"], env, repo, stdin=case.plan
    )
    plan_id = json.loads(_ok(plan, "plan new"))["id"]
    added = evals.kengash(
        ["ticket", "add", "--plan", plan_id, "--json"], env, repo, stdin=case.tickets
    )
    ids = [ticket["id"] for ticket in json.loads(_ok(added, "ticket add"))["tickets"]]
    return Sandbox(paths, slug, repo, env, ids, _git(repo, env, "rev-parse", "HEAD").strip())


def _loop(case: Case, box: Sandbox, work: Path) -> CaseResult:
    started = time.monotonic()
    statuses, why = _drive(box, started + case.timeout_min * 60)
    seconds = round(time.monotonic() - started, 1)
    tickets = records.project_tickets(box.paths, box.slug)
    changed = _git(box.repo, box.env, "diff", "--name-only", f"{box.base}..main").split()
    numstat = _git(box.repo, box.env, "diff", "--numstat", f"{box.base}..main")
    added = sum(
        int(n) for n, *_ in (row.split("\t") for row in numstat.splitlines()) if n.isdigit()
    )
    merged = _merged(statuses)
    status = ", ".join(sorted(set(statuses.values()))) or "no tickets"
    # a ticket asleep until the quota resets says nothing about the skills (ruling R7b)
    quota = sorted(ticket for ticket, now in statuses.items() if now.endswith("/waiting_quota"))
    error = f"rate_limit: {', '.join(quota)} waiting_quota" if quota else ""
    return CaseResult(
        case.name,
        passed=not error and merged and _hidden(case, box, work),
        status=f"{why}: {status}" if why else status,
        rounds=sum(event.type == "ticket.recirculated" for event in journal.read(box.paths)),
        outside=[p for p in changed if not any(fnmatch.fnmatchcase(p, g) for g in case.allowed)],
        added_lines=added,
        tokens=sum(doc.meta.tokens for doc in tickets.values()),
        seconds=seconds,
        error=error,
    )


def _drive(box: Sandbox, deadline: float) -> tuple[dict[str, str], str]:
    """`kengash run` the tickets, then `kengash wait` until each has ended, nothing runs or
    can start (`stuck`), or the deadline passes (`timeout`); a ticket that turns ready (a
    dependency merged, a merge conflict sent it back) is started, as a conductor would."""
    evals.kengash(["run", *box.ids], box.env, box.repo)
    while True:
        statuses = _statuses(box)
        if all(_ended(status) for status in statuses.values()):
            return statuses, ""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return statuses, "timeout"
        wait_s = max(1, int(min(WAIT_S, remaining)))
        argv = ["wait", "--json", "--timeout", str(wait_s)]
        done = evals.kengash(argv, box.env, box.repo, timeout=wait_s + 60)
        if done.returncode not in (0, 3):  # 3: the wait timed out
            raise UserError(f"kengash wait failed: {_tail(done.stderr or done.stdout)}")
        idle = bool(json.loads(done.stdout).get("idle"))
        ready = [ticket for ticket, status in _statuses(box).items() if status == READY]
        if ready:
            evals.kengash(["run", *ready], box.env, box.repo)
        elif idle:
            statuses = _statuses(box)
            ended = all(_ended(status) for status in statuses.values())
            return statuses, "" if ended else "stuck"


def _statuses(box: Sandbox) -> dict[str, str]:
    """Every ticket of the sandbox project, split parts included."""
    tickets = records.project_tickets(box.paths, box.slug)
    return {ticket: doc.meta.status for ticket, doc in tickets.items()}


def _ended(status: str) -> bool:
    """No worker moves the ticket on: done, parked, or waiting for the user's approval."""
    return status.startswith("done/") or status.split("/")[-1] in ("parked", "needs_approval")


def _merged(statuses: Mapping[str, str]) -> bool:
    """Every ticket merged; a closed one (split into parts) does not count."""
    kept = [status for status in statuses.values() if status != "done/closed"]
    return bool(kept) and all(status == "done/merged" for status in kept)


def _hidden(case: Case, box: Sandbox, work: Path) -> bool:
    """The hidden checks pass in a fresh checkout of main, `hidden/` copied in."""
    check = work / "check"
    _git(work, box.env, "clone", "-q", "--branch", "main", str(box.repo), str(check))
    hidden = CASES_DIR / case.name / "hidden"
    if hidden.is_dir():
        shutil.copytree(hidden, check, dirs_exist_ok=True)
    try:
        done = subprocess.run(
            ["sh", "-c", case.hidden],
            cwd=check,
            env=box.env,
            capture_output=True,
            text=True,
            timeout=HIDDEN_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        (work / "hidden.out").write_text(f"timed out after {HIDDEN_S} s\n", encoding="utf-8")
        return False
    (work / "hidden.out").write_text(done.stdout + done.stderr, encoding="utf-8")
    return done.returncode == 0


def _review(case: Case, box: Sandbox, work: Path) -> CaseResult:
    """The case's `change/` as the ticket's `kg(<id>)` commit, then each review step as one
    real worker call on the CLI the case's settings give its role (ruling R2)."""
    if len(box.ids) != 1:
        raise UserError(f"{case.name}: a review case adds one ticket, not {len(box.ids)}")
    ticket_id = box.ids[0]
    path = documents.find_ticket(box.paths.project(box.slug), ticket_id)
    if path is None:
        raise UserError(f"{case.name}: ticket {ticket_id} is not in the store")
    ticket = documents.load_ticket(path).meta
    for name, text in _files(CASES_DIR / case.name / "change").items():
        (box.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (box.repo / name).write_text(text, encoding="utf-8")
    _git(box.repo, box.env, "add", "-A")
    _git(box.repo, box.env, "commit", "-q", "-m", f"kg({ticket_id}) {ticket.title}")
    stat = _git(box.repo, box.env, "diff", "--stat", "HEAD~1", "HEAD")
    resolved = settings.load(box.paths, box.slug)
    findings: list[dict[str, Any]] = []
    verdicts: list[str] = []
    tokens = 0
    started = time.monotonic()
    for step in case.step:
        role = resolved.role_of(step)
        if role is None or resolved.kind_of(step) != "review" or role not in resolved.agents:
            raise UserError(f"{case.name}: {step} is not a review step of its settings")
        agent = resolved.agents[role]
        provider, model = split_cli(agent.cli_for(ticket.importance.value))
        body = skills.role_text(box.paths, box.slug, agent.skill)
        if body is None:
            raise UserError(f"{case.name}: no role skill {agent.skill}")
        result = probes.run_role(
            provider, model, role=role, step=step, body=body, ticket=path, goal=case.plan,
            repo=box.repo, log=work / "logs" / f"{step}.out", diff_stat=stat,
        )  # fmt: skip
        tokens += result.usage.tokens
        seconds = round(time.monotonic() - started, 1)
        output = result.output if isinstance(result.output, ReviewOutput) else None
        if result.error in SKILL_ERRORS or (not result.error and output is None):
            why = f"{result.error}: {result.detail}" if result.error else "schema: no review output"
            status = " ".join(f"failed at {step}: {why}".split())[:TAIL]
            return CaseResult(case.name, status=status, tokens=tokens, seconds=seconds)
        if result.error or output is None:
            error = " ".join(f"{result.error}: {result.detail}".split())[:TAIL]
            status = f"error at {step}"
            return CaseResult(case.name, status=status, tokens=tokens, seconds=seconds, error=error)
        verdicts.append(f"{step} {output.verdict}")
        for finding in output.findings:
            found = finding.model_dump()
            found["file"] = _relative(finding.file, box.repo)
            findings.append(found)
    recall, false_positives = score_review(case.seeded, findings)
    return CaseResult(
        case.name,
        passed=recall == 1.0 and false_positives <= 1,
        status=", ".join(verdicts),
        tokens=tokens,
        seconds=round(time.monotonic() - started, 1),
        recall=recall,
        false_positives=false_positives,
    )


def score_review(
    seeded: Sequence[Seeded], findings: Sequence[Mapping[str, Any]]
) -> tuple[float, int]:
    """(recall, false positives): the share of seeded lines with a finding of any severity in
    the same file within NEAR lines, and the high and medium findings near no seeded line."""

    def near(finding: Mapping[str, Any], seed: Seeded) -> bool:
        same = _posix(str(finding.get("file") or "")) == _posix(seed.file)
        return same and abs(int(finding.get("line") or 0) - seed.line) <= NEAR

    found = sum(any(near(finding, seed) for finding in findings) for seed in seeded)
    recall = found / len(seeded) if seeded else 0.0
    false_positives = sum(
        finding.get("severity") in ("high", "medium")
        and not any(near(finding, seed) for seed in seeded)
        for finding in findings
    )
    return recall, false_positives


def compare(a: Path, b: Path) -> tuple[str, bool]:
    """The table of two results files, and whether B meets the acceptance rule: no case that
    passed in A fails in B, the passing runs total no lower, and B ran every case A ran.

    An errored run (ruling R7) is dropped, never counted as a fail (R7a): a case passes when
    most of its valid runs pass. A case skipped on either side, or with no valid run on one
    side, is not compared: never a regression, never a pass. A case is in the totals only
    when both sides have as many valid runs."""
    sides = [_load(a), _load(b)]
    named = [_by_case(side) for side in sides]
    names = list(dict.fromkeys([*named[0], *named[1]]))
    lines = [f"{'case':<18} {'A':<9} {'B':<9} {'tokens':<17} {'rounds':<9} note"]
    totals = [0, 0]
    compared = 0
    regressions: list[str] = []
    lacking: list[str] = []
    for name in names:
        runs = [side.get(name, []) for side in named]
        skipped = [next((r["skipped"] for r in side if r.get("skipped")), "") for side in runs]
        valid = [[r for r in side if not r.get("skipped") and not r.get("error")] for side in runs]
        errors = [list(dict.fromkeys(r["error"] for r in side if r.get("error"))) for side in runs]
        cells = [
            _cell(ok_runs, skip, bool(errs))
            for ok_runs, skip, errs in zip(valid, skipped, errors, strict=True)
        ]
        notes: list[str] = []
        if any(skipped):
            notes.append(f"not compared: {' / '.join(dict.fromkeys(s for s in skipped if s))}")
        elif not runs[0] or not runs[1]:
            notes.append(f"not compared: not run in {'B' if not runs[1] else 'A'}")
            if not runs[1]:
                lacking.append(name)
        elif not valid[0] or not valid[1]:
            notes.append(f"not compared: {' / '.join(dict.fromkeys(errors[0] + errors[1]))}")
        else:
            passes = [sum(bool(r.get("passed")) for r in side) for side in valid]
            held = [n * 2 > len(side) for n, side in zip(passes, valid, strict=True)]
            if held[0] and not held[1]:
                notes.append("regression")
                regressions.append(name)
            elif held[1] and not held[0]:
                notes.append("fixed")
            if len(valid[0]) == len(valid[1]):
                compared += 1
                totals = [total + n for total, n in zip(totals, passes, strict=True)]
            else:
                counts = f"{len(valid[0])} valid runs in A, {len(valid[1])} in B"
                notes.append(f"out of the totals: {counts}")
            notes += [
                f"{label} errors: {' / '.join(errs)}"
                for label, errs in zip("AB", errors, strict=True)
                if errs
            ]
            notes += [part for part in (_review_note(valid), _failed_note(valid)) if part]
        tokens = "→".join(_mean(side, "tokens") for side in valid)
        rounds = "→".join(_mean(side, "rounds") for side in valid)
        note = "; ".join(notes)
        lines.append(f"{name:<18} {cells[0]:<9} {cells[1]:<9} {tokens:<17} {rounds:<9} {note}")
    for label, side in zip("AB", sides, strict=True):
        if not side.get("complete"):
            lines.append(f"{label} is incomplete: interrupted, or a case timed out or errored")
    noun = "case" if compared == 1 else "cases"
    lines.append(f"total: A {totals[0]}, B {totals[1]} passing over {compared} compared {noun}")
    reasons = [f"regression in {', '.join(regressions)}"] if regressions else []
    reasons += ["lower total"] if totals[1] < totals[0] else []
    reasons += [f"B lacks {', '.join(lacking)}"] if lacking else []
    ok = not reasons
    lines.append("acceptance: met" if ok else f"acceptance: not met ({'; '.join(reasons)})")
    return "\n".join(lines), ok


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UserError(f"{path}: not a results file: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise UserError(f"{path}: not a results file")
    return data


def _by_case(data: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for result in data["results"]:
        found.setdefault(str(result["name"]), []).append(result)
    return found


def _cell(valid: list[dict[str, Any]], skipped: str, errored: bool) -> str:
    """`skipped`, `error` (no valid run), `pass`/`fail` (one run), else `<passes>/<valid runs>`."""
    if skipped:
        return "skipped"
    if not valid:
        return "error" if errored else "-"
    passes = sum(bool(result.get("passed")) for result in valid)
    if len(valid) == 1 and not errored:
        return "pass" if passes else "fail"
    return f"{passes}/{len(valid)}"


def _mean(runs: list[dict[str, Any]], key: str) -> str:
    values = [float(result.get(key) or 0) for result in runs]
    return f"{sum(values) / len(values):.0f}" if values else "-"


def _review_note(runs: list[list[dict[str, Any]]]) -> str:
    """Recall and false positives, A→B, for a review case."""
    recall = [[r["recall"] for r in side if r.get("recall") is not None] for side in runs]
    if not all(recall):
        return ""
    wrong = [[r.get("false_positives") or 0 for r in side] for side in runs]
    shown = "→".join(f"{sum(side) / len(side):.2f}" for side in recall)
    fps = "→".join(f"{sum(side) / len(side):.1f}" for side in wrong)
    return f"recall {shown}, false positives {fps}"


def _failed_note(runs: list[list[dict[str, Any]]]) -> str:
    """Why a review case failed without findings to score (its skill's `schema` or `empty`
    reply: ruling R7c), A then B."""
    found = [
        f"{label}: {status}"
        for label, side in zip("AB", runs, strict=True)
        for status in dict.fromkeys(str(r.get("status") or "") for r in side)
        if status.startswith("failed at ")
    ]
    return "; ".join(found)


def _files(folder: Path) -> dict[str, str]:
    if not folder.is_dir():
        return {}
    return {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def _git(cwd: Path, env: Mapping[str, str], *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=dict(env), capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise UserError(f"git {' '.join(args)} failed: {_tail(done.stderr)}")
    return done.stdout


def _ok(done: subprocess.CompletedProcess[str], what: str) -> str:
    if done.returncode != 0:
        raise UserError(f"kengash {what} failed: {_tail(done.stderr or done.stdout)}")
    return done.stdout


def _posix(file: str) -> str:
    return str(PurePosixPath(file.removeprefix("./")))


def _relative(file: str, repo: Path) -> str:
    """A finding's file relative to the repo, when a reviewer gave its absolute path."""
    path = Path(file)
    if path.is_absolute():
        for root in (repo, repo.resolve()):
            if path.is_relative_to(root):
                return path.relative_to(root).as_posix()
    return file


def _tail(text: str) -> str:
    return " ".join(text.strip().splitlines()[-3:])[-TAIL:]


def _summary(data: Mapping[str, Any]) -> str:
    lines = []
    for result in data["results"]:
        if result.get("skipped") or result.get("error"):
            why = f"skipped: {result['skipped']}" if result.get("skipped") else result["error"]
            lines.append(f"{result['name']:<18} {why}")
            continue
        verdict = "pass" if result.get("passed") else "fail"
        line = f"{result['name']:<18} {verdict:<5} {result.get('status', '')}"
        line += f"; {result.get('tokens', 0)} tokens, {result.get('seconds', 0):.0f} s"
        if result.get("recall") is not None:
            line += f"; recall {result['recall']:.2f}, {result['false_positives']} false positives"
        lines.append(line)
    return "\n".join(lines)


def _terminated(signum: int, frame: object) -> NoReturn:
    raise KeyboardInterrupt  # a killed run writes its partial results, as Ctrl-C does


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bench.py", description="The Kengash benchmark: run its cases, or compare two runs."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("run", help="run the cases; spends subscription quota")
    one.add_argument("--ref", default="", help="take the role skills from this git ref")
    one.add_argument("--cases", default="", help="case names, comma-separated; default: all")
    one.add_argument("--reps", type=int, default=1, help="runs of each case")
    one.add_argument("--out", type=Path, default=RESULTS_DIR, help="the results folder")
    one.add_argument(
        "--keep", action="store_true", help="keep the sandboxes (stores, repos, worker logs)"
    )
    two = commands.add_parser("compare", help="the table of two results files")
    two.add_argument("a", type=Path)
    two.add_argument("b", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "compare":
            table, ok = compare(args.a, args.b)
            print(table)
            return 0 if ok else 1
        if args.reps < 1:
            raise UserError("--reps must be at least 1")
        signal.signal(signal.SIGTERM, _terminated)
        names = [name for name in re.split(r"[,\s]+", args.cases) if name] or None
        path = run(names, ref=args.ref or None, reps=args.reps, out=args.out, keep=args.keep)
    except KengashError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    data = json.loads(path.read_text(encoding="utf-8"))
    print(_summary(data))
    print(f"results: {path}")
    return 0 if data["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
