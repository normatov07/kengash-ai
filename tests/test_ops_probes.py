"""Probe files, their lint and rule coverage (SP24 spec §5)."""

import json
import subprocess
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


# --- the runner (task 3) ---

from collections.abc import Callable  # noqa: E402

from conftest import FakeClis  # noqa: E402

from kengash_ai.model import TICKET_SECTIONS, Doc, FindingMatch, ProbeExpect, Ticket  # noqa: E402
from kengash_ai.store.frontmatter import render  # noqa: E402

_REVIEW = {
    "verdict": "fail",
    "summary": "seeded",
    "findings": [
        {"severity": "high", "file": "a.py", "line": 1, "issue": "i", "fix": "f", "why": ""}
    ],
    "verdicts": [],
    "comment": "",
}


def _ticket_file(folder: Path, make_ticket: Callable[..., Doc[Ticket]]) -> Path:
    doc = make_ticket()
    meta = doc.meta.model_dump(mode="json", exclude_none=True)
    return _write(folder / "t.md", render(meta, doc.sections, TICKET_SECTIONS))


def _runner_probe(extra: str = "", rule_index: int = 0) -> Probe:
    return Probe.model_validate(
        {
            "skill": "roles/implement",
            "rule": _phrase(rule_index),
            "step": "review_code",
            "ticket": "t.md",
            "expect": {"contains": ["seeded"]},
            "reps": 2,
        }
        | ({"change": {"a.py": "x = 1\n"}} if extra == "change" else {})
    )


def _run(probe: Probe, tmp_path: Path, make_ticket: Callable[..., Doc[Ticket]], **kw: object):  # type: ignore[no-untyped-def]
    _ticket_file(tmp_path / "probe", make_ticket)
    return probes.run_probe(
        "roles/implement/t",
        probe,
        agent="claude",
        model="haiku",
        ablate=bool(kw.get("ablate", False)),
        work=tmp_path / "work",
        base=tmp_path / "probe",
    )


def test_sample_passes_checks_contains_absent_fields_and_findings() -> None:
    out = {"verdict": "fail", "findings": [{"file": "a.py", "severity": "high"}]}
    ok = ProbeExpect(
        contains=["HELLO"],
        absent=["nope"],
        fields={"verdict": "fail"},
        findings=[FindingMatch(file="a.py")],
        no_findings=[FindingMatch(file="b.py")],
    )
    assert probes.sample_passes(ok, "say hello", out) is None
    assert "lacks" in str(probes.sample_passes(ProbeExpect(contains=["x"]), "y", None))
    assert "holds" in str(probes.sample_passes(ProbeExpect(absent=["y"]), "y", None))
    assert "verdict" in str(probes.sample_passes(ProbeExpect(fields={"verdict": "pass"}), "", out))
    assert "no finding" in str(
        probes.sample_passes(ProbeExpect(findings=[FindingMatch(file="b.py")]), "", out)
    )
    low = ProbeExpect(findings=[FindingMatch(file="a.py", severity=["low"])])
    assert probes.sample_passes(low, "", out) is not None
    assert "unexpected" in str(
        probes.sample_passes(ProbeExpect(no_findings=[FindingMatch(file="a.py")]), "", out)
    )


def test_verdict_thresholds() -> None:
    assert probes.verdict(5, 4, 2, 5, 5) == "proven"
    assert probes.verdict(5, 4, 3, 5, 5) == "inert"
    assert probes.verdict(5, 3, 0, 5, 5) == "failing"
    assert probes.verdict(5, 5, 0, 4, 5) == "error"
    assert probes.verdict(5, 4, None, 5, 5) == "pass"
    assert probes.verdict(5, 3, None, 5, 5) == "fail"


def test_run_probe_ablates_by_sending_the_skill_without_the_rule(
    fake_clis: FakeClis, tmp_path: Path, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    for _ in range(4):
        fake_clis.queue("claude", stdout=fake_clis.claude_output(_REVIEW))
    result = _run(_runner_probe(), tmp_path, make_ticket, ablate=True)
    assert (result.passes_with, result.passes_without, result.verdict) == (2, 2, "inert")
    body, found = _role_rules()
    sent = [
        c["argv"][c["argv"].index("--append-system-prompt") + 1] for c in fake_clis.calls("claude")
    ]
    assert len(sent) == 4
    assert [found[0].text in text for text in sent] == [True, True, False, False]
    assert all(found[1].text in text for text in sent)  # every other rule stays
    assert sent[2].strip() == rules.without(body, 0).strip()
    assert all("--resume" not in c["argv"] for c in fake_clis.calls("claude"))


def _queue(fake_clis: FakeClis, *replies: str) -> None:
    for reply in replies:
        if reply == "limit":
            fake_clis.queue("claude", fixture="claude/usage_limit.json", exit=1)
        else:
            fake_clis.queue("claude", stdout=fake_clis.claude_output(_REVIEW))


def test_an_errored_sample_is_retried_once_then_invalid(
    fake_clis: FakeClis, tmp_path: Path, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    _queue(fake_clis, "limit", "limit", "ok", "ok")
    result = _run(_runner_probe(), tmp_path, make_ticket)
    # sample 1: error, retry, error -> invalid (2 calls); sample 2: one call
    assert len(fake_clis.calls("claude")) == 3
    assert result.verdict == "error" and "rate_limit" in result.detail


def test_an_error_followed_by_a_success_counts_as_valid(
    fake_clis: FakeClis, tmp_path: Path, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    _queue(fake_clis, "limit", "ok", "ok")
    result = _run(_runner_probe(), tmp_path, make_ticket)
    assert len(fake_clis.calls("claude")) == 3
    assert (result.verdict, result.passes_with) == ("pass", 2)


def test_a_review_probe_sees_the_change_as_a_kg_commit(
    fake_clis: FakeClis, tmp_path: Path, make_ticket: Callable[..., Doc[Ticket]]
) -> None:
    for _ in range(2):
        fake_clis.queue("claude", stdout=fake_clis.claude_output(_REVIEW))
    result = _run(_runner_probe("change"), tmp_path, make_ticket)
    assert result.verdict == "pass", result.detail
    log = subprocess.run(
        ["git", "log", "--format=%s"],
        cwd=tmp_path / "work" / "repo",
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert log[0] == "kg(7b55e0c1) probe change"
    assert "a.py" in fake_clis.calls("claude")[0]["argv"][1]


def test_a_contract_probe_is_never_run(tmp_path: Path) -> None:
    probe = Probe.model_validate(
        {"skill": "roles/implement", "rule": _phrase(0), "kind": "contract", "test": "x::y"}
    )
    result = probes.run_probe(
        "c", probe, agent="claude", model=None, ablate=True, work=tmp_path, base=tmp_path
    )
    assert (result.verdict, result.passes_with, result.passes_without) == ("contract", 0, None)


def test_a_session_probe_runs_claude_without_tools(fake_clis: FakeClis, tmp_path: Path) -> None:
    fake_clis.queue("claude", stdout=json.dumps({"result": "kengash plan", "session_id": "s"}))
    probe = Probe.model_validate(
        {
            "skill": "plan",
            "rule": "x",
            "kind": "session",
            "turn": "do it",
            "expect": {"contains": ["kengash plan"]},
            "reps": 1,
        }
    )
    sample = probes._session_sample(probe, "haiku", "BODY", tmp_path / "e")
    assert sample == ("", "kengash plan")
    argv = fake_clis.calls("claude")[0]["argv"]
    assert argv[argv.index("--tools") + 1] == ""
    assert probes.DRY_RUN in argv[1] and argv[argv.index("--append-system-prompt") + 1] == "BODY"


def test_a_contract_test_name_must_match_a_whole_def(tmp_path: Path) -> None:
    test = _write(tmp_path / "test_x.py", "def test_yy() -> None:\n    pass\n")
    folder = tmp_path / "roles" / "implement" / "probes"
    for name, node in (("prefix", f"{test}::test_y"), ("noid", str(test))):
        _write(
            folder / f"{name}.yaml",
            f"skill: roles/implement\nrule: {_phrase(0)!r}\nkind: contract\ntest: {node!r}\n",
        )
    said = {Path(p.path).stem: p.message for p in probes.lint_probes(tmp_path)}
    assert "no `def test_y`" in said["prefix"]
    assert "malformed test id" in said["noid"]
