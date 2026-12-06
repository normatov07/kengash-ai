"""Probe files (SP24 spec §5): `evals/<skill>/probes/*.yaml` and `evals/roles/<role>/probes/*.yaml`,
each proving one rule of a skill. This part loads and lints them and lists the rules none covers."""

from pathlib import Path

from pydantic import ValidationError

from kengash_ai.model import Probe, UserError
from kengash_ai.ops import evals, records, rules, skills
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
    file, _, name = test.partition("::")
    target = Path(file)
    if not target.is_absolute():
        target = Path(evals.EVALS_DIR).parent / file
    if not name or not target.is_file():
        return f"test {test}: no such test file"
    if f"def {name.split('[')[0]}" not in target.read_text(encoding="utf-8"):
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
