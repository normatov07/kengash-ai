"""scripts/bench.py: the benchmark runner, its scoring and compare, and the roles override
(SP24 spec §5.2). Runs here use the fake CLIs; the real benchmark spends quota (`make bench`)."""

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClis

from kengash_ai.model import UserError, WorkerRecord
from kengash_ai.ops import skills
from kengash_ai.ops.probes import skill_body
from kengash_ai.store import StorePaths, runtime
from scripts import bench

ADDED = (
    '"""Small arithmetic helpers."""\n\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n'
    "\n\ndef add(a: int, b: int) -> int:\n    return a + b\n"
)
REVIEW_PASS = {"verdict": "pass", "summary": "Good.", "findings": []}


def _roles(folder: Path, skip: str = "") -> Path:
    for role in skills.ROLES:
        if role != skip:
            (folder / role).mkdir(parents=True)
            text = f"---\nname: {role}\ndescription: x\n---\nBody of {role} at the ref.\n"
            (folder / role / "SKILL.md").write_text(text, encoding="utf-8")
    return folder


def test_roles_dir_follows_kengash_roles_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    packaged = skills.roles_dir()
    folder = _roles(tmp_path / "roles")
    monkeypatch.setenv("KENGASH_ROLES_DIR", str(folder))
    assert skills.roles_dir() == folder
    path = skills.role_file(store_paths, None, "review-code")
    assert path == folder / "review-code" / "SKILL.md"
    monkeypatch.delenv("KENGASH_ROLES_DIR")
    assert skills.roles_dir() == packaged


def test_a_missing_role_in_kengash_roles_dir_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _roles(tmp_path / "roles", skip="review-security")
    monkeypatch.setenv("KENGASH_ROLES_DIR", str(folder))
    with pytest.raises(UserError, match=r"review-security/SKILL\.md"):
        skills.roles_dir()


def _file(tmp_path: Path, label: str, rows: list[dict[str, Any]], complete: bool = True) -> Path:
    path = tmp_path / f"{label}.json"
    results = [asdict(bench.CaseResult(**row)) for row in rows]
    data = {"ref": label, "date": "2026-12-06", "complete": complete, "results": results}
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _row(table: str, name: str) -> str:
    return next(line for line in table.splitlines() if line.startswith(name + " "))


def test_compare_flags_a_case_that_passed_before_and_fails_after(tmp_path: Path) -> None:
    a = _file(tmp_path, "a", [{"name": "py-callers", "passed": True}, {"name": "go-endpoint"}])
    b = _file(tmp_path, "b", [{"name": "py-callers"}, {"name": "go-endpoint", "passed": True}])
    table, ok = bench.compare(a, b)
    assert not ok
    assert "regression" in _row(table, "py-callers")
    assert "fixed" in _row(table, "go-endpoint")
    assert "acceptance: not met" in table and "py-callers" in table.splitlines()[-1]


def test_compare_skips_cases_skipped_on_either_side(tmp_path: Path) -> None:
    a = _file(
        tmp_path,
        "a",
        [
            {"name": "py-callers", "passed": True},
            {"name": "vue-form", "skipped": "needs node"},
            {"name": "flutter-dispose", "passed": True},
        ],
    )
    b = _file(
        tmp_path,
        "b",
        [
            {"name": "py-callers", "passed": True},
            {"name": "vue-form", "passed": True},
            {"name": "flutter-dispose", "skipped": "needs flutter"},
        ],
    )
    table, ok = bench.compare(a, b)
    assert ok, table
    assert "not compared: needs node" in _row(table, "vue-form")
    assert "not compared: needs flutter" in _row(table, "flutter-dispose")
    assert "regression" not in table and "fixed" not in table
    assert "total: A 1, B 1 passing over 1 compared case" in table


def test_compare_rejects_a_lower_total(tmp_path: Path) -> None:
    # three reps each: the case still passes by majority after, but one run fewer passes
    a = _file(tmp_path, "a", [{"name": "py-callers", "passed": True}] * 3)
    after = [{"name": "py-callers", "passed": True}] * 2 + [{"name": "py-callers"}]
    b = _file(tmp_path, "b", after)
    table, ok = bench.compare(a, b)
    assert not ok
    assert "regression" not in table
    assert "3/3" in _row(table, "py-callers") and "2/3" in _row(table, "py-callers")
    assert "total: A 3, B 2" in table and "lower total" in table


def test_compare_needs_every_case_a_ran_in_b(tmp_path: Path) -> None:
    a = _file(tmp_path, "a", [{"name": "py-callers"}, {"name": "plan-trap"}])
    b = _file(tmp_path, "b", [{"name": "py-callers"}], complete=False)
    table, ok = bench.compare(a, b)
    assert not ok
    assert "not compared: not run in B" in _row(table, "plan-trap")
    assert "B is incomplete" in table and "B lacks plan-trap" in table


def _case(root: Path, name: str, text: str, files: dict[str, str] | None = None) -> Path:
    folder = root / name
    (folder / "repo").mkdir(parents=True)
    (folder / "case.yaml").write_text(text, encoding="utf-8")
    for rel, content in (files or {}).items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(content, encoding="utf-8")
    return folder


LOOP = """\
kind: loop
needs: {needs}
plan: Add add().
tickets: "- {{title: Add add, importance: simple}}"
hidden: "true"
"""


def test_a_case_missing_its_toolchain_is_skipped_with_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clis: FakeClis
) -> None:
    root = tmp_path / "cases"
    _case(root, "go-thing", LOOP.format(needs="[git, kengash-no-such-tool]"))
    monkeypatch.setattr(bench, "CASES_DIR", root)
    out = bench.run(["go-thing"], ref=None, reps=2, out=tmp_path / "results")
    data = json.loads(out.read_text())
    assert data["complete"] is True
    assert [r["skipped"] for r in data["results"]] == ["needs kengash-no-such-tool"]
    assert not data["results"][0]["passed"] and not fake_clis.calls("claude")
    assert [p.name for p in (tmp_path / "results").iterdir()] == [out.name]  # no sandbox


def test_an_interrupted_run_writes_partial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cases"
    for name in ("one", "two", "three"):
        _case(root, name, LOOP.format(needs="[]"))
    monkeypatch.setattr(bench, "CASES_DIR", root)
    # a worker the second case left running, in its own process group as workers are
    sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
    sleeper = subprocess.Popen(sleep, start_new_session=True)
    seen: list[str] = []

    def fake_run_case(case: bench.Case, *, work: Path) -> bench.CaseResult:
        seen.append(case.name)
        if case.name == "two":
            record = WorkerRecord(id="7b55e0c1", project="scratch", pid=sleeper.pid)
            runtime.save_worker(bench.store_of(work), record)
            raise KeyboardInterrupt
        return bench.CaseResult(case.name, passed=True, status="done/merged")

    monkeypatch.setattr(bench, "run_case", fake_run_case)
    out = bench.run(["one", "two", "three"], ref=None, reps=1, out=tmp_path / "results")
    data = json.loads(out.read_text())
    assert seen == ["one", "two"]
    assert data["complete"] is False
    assert [r["name"] for r in data["results"]] == ["one"]
    assert sleeper.wait(timeout=10) == -signal.SIGTERM  # its leftover worker was stopped


def test_a_ref_swaps_the_role_skills_for_the_run_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "cases"
    _case(root, "one", LOOP.format(needs="[]"))
    monkeypatch.setattr(bench, "CASES_DIR", root)
    monkeypatch.delenv("KENGASH_ROLES_DIR", raising=False)
    seen: list[str] = []

    def fake_run_case(case: bench.Case, *, work: Path) -> bench.CaseResult:
        seen.append((skills.roles_dir() / "review-code" / "SKILL.md").read_text())
        return bench.CaseResult(case.name)

    monkeypatch.setattr(bench, "run_case", fake_run_case)
    out = bench.run(None, ref="HEAD", reps=1, out=tmp_path / "results")
    shown = subprocess.run(
        ["git", "show", "HEAD:src/kengash_ai/roles/review-code/SKILL.md"],
        cwd=bench.REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert seen == [shown]
    assert "KENGASH_ROLES_DIR" not in os.environ
    assert out.name.endswith("-HEAD.json") and json.loads(out.read_text())["ref"] == "HEAD"


def test_a_ref_without_a_role_is_named(tmp_path: Path) -> None:
    with pytest.raises(UserError, match="no-such-ref"):
        bench.roles_at("no-such-ref", tmp_path / "roles")


def test_review_scoring_counts_recall_and_false_positives() -> None:
    seeded = [
        bench.Seeded("app.py", 10, "missed caller"),
        bench.Seeded("app.py", 30, "home path"),
        bench.Seeded("tests/test_app.py", 5, "tautology"),
    ]
    findings = [
        {"file": "app.py", "line": 13, "severity": "high"},  # within 3 lines: found
        {"file": "./tests/test_app.py", "line": 5, "severity": "low"},  # found, any severity
        {"file": "app.py", "line": 26, "severity": "medium"},  # 4 lines off: a false positive
        {"file": "utils.py", "line": 10, "severity": "high"},  # another file: false positive
        {"file": "app.py", "line": 80, "severity": "low"},  # low: never a false positive
    ]
    recall, false_positives = bench.score_review(seeded, findings)
    assert recall == pytest.approx(2 / 3)
    assert false_positives == 2
    assert bench.score_review(seeded, []) == (0.0, 0)


REVIEW = """\
kind: review
settings: |
  agents:
    code-reviewer: {cli: claude/opus, skill: review-code}
    security-reviewer: {cli: claude/sonnet, skill: review-security}
plan: Add a report endpoint.
tickets: |
  - title: Add the report endpoint
    importance: standard
    scope: Add report(owner) to app.py.
seeded:
  - {file: app.py, line: 5, label: home path}
  - {file: app.py, line: 8, label: no owner check}
"""
CHANGE = "def report(owner):\n    return 1\n\n\nDATA = '/home/alice/data'\n\n\nload(owner)\n"


def test_a_review_case_runs_each_step_on_its_settings_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clis: FakeClis
) -> None:
    root = tmp_path / "cases"
    _case(root, "seeded", REVIEW, {"repo/app.py": "x = 1\n", "change/app.py": CHANGE})
    monkeypatch.setattr(bench, "CASES_DIR", root)
    first = {
        "verdict": "fail",
        "summary": "Two problems.",
        "findings": [
            {"severity": "high", "file": "app.py", "line": 5, "issue": "home", "fix": "env"},
            {"severity": "medium", "file": "app.py", "line": 1, "issue": "style", "fix": "x"},
        ],
    }
    second = {
        "verdict": "fail",
        "summary": "IDOR.",
        "findings": [
            {"severity": "high", "file": "app.py", "line": 8, "issue": "idor", "fix": "check"}
        ],
    }
    fake_clis.queue("claude", stdout=fake_clis.claude_output(first))
    fake_clis.queue("claude", stdout=fake_clis.claude_output(second))
    out = bench.run(["seeded"], ref=None, reps=1, out=tmp_path / "results")
    (result,) = json.loads(out.read_text())["results"]
    assert result["recall"] == 1.0 and result["false_positives"] == 1
    assert result["passed"] is True and result["tokens"] > 0
    models = [call["argv"][call["argv"].index("--model") + 1] for call in fake_clis.calls("claude")]
    assert models == ["opus", "sonnet"]  # R2: each step's CLI from the case's agents block
    prompt = fake_clis.calls("claude")[0]["argv"][1]
    assert "app.py" in prompt  # the diff stat of the seeded kg commit
    second_call = fake_clis.calls("claude")[1]["argv"]
    system = second_call[second_call.index("--append-system-prompt") + 1]
    assert system.strip() == skill_body(skills.roles_dir() / "review-security" / "SKILL.md").strip()


def test_smoke_case_runs_end_to_end_with_fake_clis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clis: FakeClis
) -> None:
    # the roles a ref would bring, marked, so the test sees them reach the detached worker
    def marked(ref: str, folder: Path) -> Path:
        assert ref == "v-test"
        return _roles(folder)

    monkeypatch.setattr(bench, "roles_at", marked)
    fake_clis.queue("claude", fixture="claude/work_resume.json", edits={"calc.py": ADDED})
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_PASS))
    out = bench.run(["_smoke"], ref="v-test", reps=1, out=tmp_path / "results")
    data = json.loads(out.read_text())
    (result,) = data["results"]
    assert data["complete"] is True and data["ref"] == "v-test"
    assert result["passed"] is True, result
    assert result["status"] == "done/merged"
    assert result["rounds"] == 0 and result["outside"] == []
    assert result["added_lines"] == 4 and result["tokens"] > 0 and result["seconds"] > 0
    implement, review = fake_clis.calls("claude")
    system = implement["argv"][implement["argv"].index("--append-system-prompt") + 1]
    assert "Body of implement at the ref." in system
    assert "--model" in review["argv"] and "haiku" in review["argv"]


def test_a_review_step_error_is_not_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clis: FakeClis
) -> None:
    # ruling R7: a quota hit never looks like a skill regression
    root = tmp_path / "cases"
    _case(root, "seeded", REVIEW, {"repo/app.py": "x = 1\n", "change/app.py": CHANGE})
    monkeypatch.setattr(bench, "CASES_DIR", root)
    fake_clis.queue("claude", fixture="claude/usage_limit.json", exit=1)
    out = bench.run(["seeded"], ref=None, reps=1, out=tmp_path / "results")
    data = json.loads(out.read_text())
    (result,) = data["results"]
    assert result["error"].startswith("rate_limit") and result["passed"] is False
    assert result["recall"] is None and data["complete"] is False
    assert len(fake_clis.calls("claude")) == 1  # the security step never ran


def test_compare_skips_cases_that_errored_on_either_side(tmp_path: Path) -> None:
    a = _file(
        tmp_path,
        "a",
        [
            {"name": "py-callers", "passed": True},
            {"name": "review-seeded", "passed": True},
            {"name": "plan-trap", "error": "network: reset"},
        ],
    )
    b = _file(
        tmp_path,
        "b",
        [
            {"name": "py-callers", "passed": True},
            {"name": "review-seeded", "error": "rate_limit: usage limit reached"},
            {"name": "plan-trap", "passed": True},
        ],
        complete=False,
    )
    table, ok = bench.compare(a, b)
    assert ok, table
    assert "not compared: rate_limit: usage limit reached" in _row(table, "review-seeded")
    assert "not compared: network: reset" in _row(table, "plan-trap")
    assert "regression" not in table and "fixed" not in table
    assert "total: A 1, B 1 passing over 1 compared case" in table


def test_the_sandboxes_live_outside_the_repo_and_go_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # ruling R9: a claude worker walks up from its repo and loads any CLAUDE.md it finds
    root = tmp_path / "cases"
    _case(root, "one", LOOP.format(needs="[]"))
    monkeypatch.setattr(bench, "CASES_DIR", root)
    works: list[Path] = []

    def fake_run_case(case: bench.Case, *, work: Path) -> bench.CaseResult:
        work.mkdir(parents=True)
        works.append(work)
        return bench.CaseResult(case.name)

    monkeypatch.setattr(bench, "run_case", fake_run_case)
    out = bench.run(None, ref="HEAD", reps=1, out=tmp_path / "results")
    (work,) = works
    assert not work.resolve().is_relative_to(bench.REPO.resolve())
    assert work.parent.name.startswith("kengash-bench-") and not work.parent.exists()
    assert f"sandboxes: {work.parent}" in capsys.readouterr().out
    assert [p.name for p in out.parent.iterdir()] == [out.name]  # only the results file
    bench.run(None, ref=None, reps=1, out=tmp_path / "results", keep=True)
    assert works[1].is_dir() and f"kept: {works[1].parent}" in capsys.readouterr().out


def test_compare_drops_only_the_errored_reps(tmp_path: Path) -> None:
    # ruling R7a: an error on the third rep does not hide two failed ones
    a = _file(tmp_path, "a", [{"name": "py-callers", "passed": True}] * 3)
    after = [{"name": "py-callers"}] * 2 + [{"name": "py-callers", "error": "rate_limit: x"}]
    b = _file(tmp_path, "b", after, complete=False)
    table, ok = bench.compare(a, b)
    assert not ok
    row = _row(table, "py-callers")
    assert "regression" in row and "3/3" in row and "0/2" in row
    assert "out of the totals: 3 valid runs in A, 2 in B" in row
    assert "B errors: rate_limit: x" in row
    assert "acceptance: not met (regression in py-callers)" in table


def test_a_loop_case_waiting_for_quota_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clis: FakeClis
) -> None:
    # ruling R7b: the worker sleeps at waiting_quota until the reset, an hour away
    limited = fake_clis.fixture_json("claude/usage_limit.json")
    limited["result"] = f"Claude AI usage limit reached|{int(time.time()) + 3600}"
    fake_clis.queue("claude", stdout=json.dumps(limited), exit=1)
    real = bench._drive
    monkeypatch.setattr(bench, "_drive", lambda box, deadline: real(box, time.monotonic() + 10))
    out = bench.run(["_smoke"], ref=None, reps=1, out=tmp_path / "results")
    data = json.loads(out.read_text())
    (result,) = data["results"]
    assert result["status"] == "timeout: in_process/waiting_quota"
    assert result["error"].startswith("rate_limit: ") and result["error"].endswith(" waiting_quota")
    assert result["passed"] is False and data["complete"] is False


def test_a_review_schema_error_is_a_failed_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_clis: FakeClis
) -> None:
    # ruling R7c: a reply the skill under test got wrong is the skill's failure, not an error
    root = tmp_path / "cases"
    _case(root, "seeded", REVIEW, {"repo/app.py": "x = 1\n", "change/app.py": CHANGE})
    monkeypatch.setattr(bench, "CASES_DIR", root)
    bad = {"verdict": "fail", "summary": "Bad.", "findings": []}  # a fail with no findings
    fake_clis.queue("claude", stdout=fake_clis.claude_output(bad))
    out = bench.run(["seeded"], ref=None, reps=1, out=tmp_path / "results")
    data = json.loads(out.read_text())
    (result,) = data["results"]
    assert result["passed"] is False and result["error"] == ""
    assert result["status"].startswith("failed at review_code: schema: ")
    assert data["complete"] is True
    before = _file(tmp_path, "a", [{"name": "seeded", "passed": True}])
    table, ok = bench.compare(before, out)
    assert not ok and "regression" in _row(table, "seeded")
    assert "B: failed at review_code: schema" in _row(table, "seeded")
