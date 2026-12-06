"""Probe files, their lint and rule coverage (SP24 spec §5)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from kengash_ai.model import Probe, UserError
from kengash_ai.ops import probes, rules, skills


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _role_rules() -> tuple[str, list[rules.Rule]]:
    body = probes.skill_body(probes.skill_path("roles/implement"))
    return body, rules.rules(body)


def _phrase(index: int = 0) -> str:
    return _role_rules()[1][index].text


def _probe(root: Path, name: str, rule: str, extra: str = "") -> Path:
    folder = root / "roles" / "implement" / "probes"
    _write(folder / "t.md", "ticket")
    return _write(
        folder / f"{name}.yaml",
        f"skill: roles/implement\nrule: {rule!r}\nstep: implement\nticket: t.md\n"
        f"expect: {{contains: [x]}}\n{extra}",
    )


def test_a_probe_whose_phrase_left_the_skill_fails_lint(tmp_path: Path) -> None:
    _probe(tmp_path, "gone", "a phrase no rule holds, zzz")
    problems = probes.lint_probes(tmp_path)
    assert len(problems) == 1
    assert "is in no rule" in problems[0].message


def test_a_probe_that_finds_its_rule_lints_clean(tmp_path: Path) -> None:
    _probe(tmp_path, "ok", _phrase(0))
    assert probes.lint_probes(tmp_path) == []


def test_a_role_probe_needs_step_and_ticket() -> None:
    with pytest.raises(ValidationError, match="a role probe needs step and ticket"):
        Probe(skill="roles/implement", rule="x")
    with pytest.raises(ValidationError, match="a session probe needs turn"):
        Probe(skill="plan", rule="x", kind="session")


def test_a_contract_probe_needs_a_test_and_nothing_else() -> None:
    probe = Probe(skill="plan", rule="x", kind="contract", test="tests/a.py::test_b")
    assert probe.step == ""
    with pytest.raises(ValidationError, match="a contract probe needs test"):
        Probe(skill="plan", rule="x", kind="contract")


def test_a_contract_probe_lints_its_test(tmp_path: Path) -> None:
    body, found = _role_rules()
    test = _write(tmp_path / "test_x.py", "def test_y() -> None:\n    pass\n")
    folder = tmp_path / "roles" / "implement" / "probes"
    for name, node in (
        ("ok", f"{test}::test_y"),
        ("nofn", f"{test}::test_z"),
        ("nofile", f"{tmp_path}/nope.py::test_y"),
    ):
        _write(
            folder / f"{name}.yaml",
            f"skill: roles/implement\nrule: {found[0].text!r}\nkind: contract\ntest: {node!r}\n",
        )
    bad = {Path(p.path).stem for p in probes.lint_probes(tmp_path)}
    assert bad == {"nofn", "nofile"}
    assert body


def test_a_missing_ticket_fixture_fails_lint(tmp_path: Path) -> None:
    path = _probe(tmp_path, "t", _phrase(0))
    (path.parent / "t.md").unlink()
    assert "ticket t.md" in probes.lint_probes(tmp_path)[0].message


def test_probe_files_finds_role_and_installed_probes(tmp_path: Path) -> None:
    role = _write(tmp_path / "roles" / "implement" / "probes" / "a.yaml", "x: 1")
    installed = _write(tmp_path / "plan" / "probes" / "b.yaml", "x: 1")
    _write(tmp_path / "plan" / "scenario.yaml", "x: 1")
    assert probes.probe_files(tmp_path, None) == [
        ("plan/b", installed),
        ("roles/implement/a", role),
    ]
    assert probes.probe_files(tmp_path, "plan") == [("plan/b", installed)]


def test_skill_path_resolves_roles_and_installed_skills() -> None:
    assert probes.skill_path("roles/implement") == skills.roles_dir() / "implement" / "SKILL.md"
    assert probes.skill_path("memory") == skills.packaged() / "memory" / "SKILL.md"
    for bad in ("nope", "roles/x", "implement"):  # `implement` is a role, not an installed skill
        with pytest.raises(UserError, match=f"no skill {bad}"):
            probes.skill_path(bad)


def test_uncovered_lists_rules_without_a_probe(tmp_path: Path) -> None:
    _, found = _role_rules()
    assert len(probes.uncovered(tmp_path, "roles/implement")) == len(found)
    _probe(tmp_path, "one", found[0].text)
    left = probes.uncovered(tmp_path, "roles/implement")
    assert len(left) == len(found) - 1
    assert found[0] not in left


def test_a_contract_probe_covers_its_rule(tmp_path: Path) -> None:
    _, found = _role_rules()
    _write(
        tmp_path / "roles" / "implement" / "probes" / "c.yaml",
        f"skill: roles/implement\nrule: {found[1].text!r}\nkind: contract\ntest: a.py::test_b\n",
    )
    assert found[1] not in probes.uncovered(tmp_path, "roles/implement")


def test_plan_role_and_plan_skill_are_distinct() -> None:
    role, skill = probes.skill_path("roles/plan"), probes.skill_path("plan")
    assert role == skills.roles_dir() / "plan" / "SKILL.md"
    assert skill == skills.packaged() / "plan" / "SKILL.md"
    assert role != skill


def test_a_probe_skill_must_equal_its_folder_address(tmp_path: Path) -> None:
    phrase = _phrase(0)
    folder = tmp_path / "roles" / "implement" / "probes"
    _write(folder / "t.md", "t")
    _write(
        folder / "bare.yaml",
        f"skill: implement\nrule: {phrase!r}\nstep: s\nticket: t.md\nexpect: {{contains: [x]}}\n",
    )
    [problem] = probes.lint_probes(tmp_path)
    assert "roles/implement" in problem.message


def test_a_role_probe_needs_a_non_empty_expect() -> None:
    with pytest.raises(ValidationError, match="a role probe needs an expect"):
        Probe(skill="roles/implement", rule="x", step="s", ticket="t")
    with pytest.raises(ValidationError, match="a session probe needs an expect"):
        Probe(skill="plan", rule="x", kind="session", turn="t", expect={"contains": []})
