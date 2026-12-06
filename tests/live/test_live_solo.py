"""Live solo smoke (SP23 spec §6.3): a solo ticket taken into a scripted session, handed back
with `kengash done`, and reviewed by a real Claude worker.

Opt in with `uv run pytest -m live` (or `make live`); `make check` never runs this. Skipped when
claude is not installed or not signed in. The session is scripted (no agent CLI is the
conductor), so only the review spends quota, on claude's cheapest model.
"""

import json
import os
import time
from pathlib import Path

import pytest
from conftest import git, write_settings
from typer.testing import CliRunner

from kengash_ai import adapters
from kengash_ai.cli import app
from kengash_ai.ops import projects, records
from kengash_ai.store import StorePaths

pytestmark = [pytest.mark.live, pytest.mark.timeout(0)]  # a real CLI takes minutes
runner = CliRunner()
TEST_CMD = "python3 -c 'import calc; assert calc.add(2, 3) == 5'"
DONE_STATES = ("in_process/awaiting_merge", "done/merged")
STUCK = ("parked", "blocked", "failed")
REPLY = {
    "summary": "Added add(a, b) to calc.py.",
    "handoff": "calc.add returns a + b.",
    "decisions": [],
    "replies": [],
    "comment": "",
}


@pytest.fixture
def fake_clis() -> None:
    """Replaces the autouse fakes: this test runs the real claude on the real PATH."""


@pytest.fixture
def solo_repo(store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A registered scratch repo in solo mode whose code reviewer is claude's cheapest model."""
    if not adapters.get("claude", runtime=tmp_path / "runtime").detect().usable:
        pytest.skip("claude is not usable")
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = Live\n\temail = live@example.com\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("KENGASH_AGENT", "scripted")  # a plain terminal: no folder grant needed
    monkeypatch.delenv("HARNESS_AGENT", raising=False)
    repo = tmp_path / "calc"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "calc.py").write_text(
        '"""Small arithmetic helpers."""\n\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n',
        encoding="utf-8",
    )
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    projects.init_project(repo)
    model = os.environ.get("KENGASH_LIVE_CLAUDE_MODEL", "haiku")
    write_settings(
        store_paths,
        "mode: solo\nmerge.mode: ask\nstep_timeout_min: 10\n"
        f"project.test_cmd: {json.dumps(TEST_CMD)}\n"
        "workflows.simple: {steps: [implement, review_code], on_fail: {review_code: implement}}\n"
        f"agents:\n  code-reviewer: {{cli: claude/{model}, skill: review-code, fallback: []}}\n",
        slugs=(None, "calc"),
    )
    monkeypatch.chdir(repo)
    return repo


def test_live_solo_ticket_on_claude(solo_repo: Path, store_paths: StorePaths) -> None:
    made = runner.invoke(
        app,
        ["plan", "new", "--title", "Add add()", "--mode", "quick"],
        input="Add an add(a, b) function to calc.py.\n",
    )
    plan_id = made.stdout.split()[1]
    batch = [
        {
            "title": "Add add(a, b) to calc.py",
            "importance": "simple",
            "touches": ["calc.py"],
            "scope": "Add add(a: int, b: int) -> int to calc.py; it returns a + b.",
            "acceptance": ["calc.add(2, 3) == 5"],
        }
    ]
    added = runner.invoke(app, ["ticket", "add", "--plan", plan_id], input=json.dumps(batch))
    assert added.exit_code == 0, added.output
    ticket_id = added.stdout.split(": ")[1].split()[0]

    taken = runner.invoke(app, ["take", ticket_id, "--json"])
    assert taken.exit_code == 0, taken.output
    held = json.loads(taken.stdout)
    assert held["next"] == "work" and held["step"] == "implement", held

    worktree = Path(held["worktree"])  # the scripted edit stands in for the session's work
    with (worktree / "calc.py").open("a", encoding="utf-8") as handle:
        handle.write("\n\ndef add(a: int, b: int) -> int:\n    return a + b\n")
    handed = runner.invoke(
        app, ["done", ticket_id, "--claim", held["key"]], input=json.dumps(REPLY)
    )
    assert handed.exit_code == 0, handed.output

    _, path = records.locate_ticket(store_paths, ticket_id, None)
    deadline = time.monotonic() + 1800
    status = ""
    while time.monotonic() < deadline:  # checks, commit and the real review run detached
        runner.invoke(app, ["wait", "--timeout", "120"])
        status = records.load_ticket(path).meta.status
        if status in DONE_STATES or any(word in status for word in STUCK):
            break
    doc = records.load_ticket(path)
    log = (store_paths.logs / f"{ticket_id}.log").read_text(encoding="utf-8")[-3000:]
    assert doc.meta.status in DONE_STATES, f"{status}\n{doc.sections.get('Log')}\n{log}"

    entries = json.loads(runner.invoke(app, ["thread", ticket_id, "--json"]).stdout)["entries"]
    # a clean pass may add no findings; whatever the review wrote is its own entries
    assert all(e["by"] != "implementer" for e in entries if e["kind"] in ("finding", "verdict"))
    assert "code-reviewer" in doc.meta.sessions, doc.meta.sessions
    assert git(solo_repo, "log", "--format=%s", "-n", "1", "main").strip()
