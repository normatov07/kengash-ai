"""The current folder picks the scope of next, wait, status, ps, watch, stats and loop (SP23)."""

import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from kengash_ai.cli import app
from kengash_ai.model import UserError
from kengash_ai.ops import conductors, workspace
from kengash_ai.ops.conductors import Conductor, process_name
from kengash_ai.ops.projects import init_project
from kengash_ai.store import StorePaths, runtime
from kengash_ai.store.registry import load_registry

runner = CliRunner()


@pytest.fixture(autouse=True)
def _terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller is a terminal, not an agent CLI that holds a loop lease (the suite may run
    under one): the folder alone picks the scope. A test that needs a conductor sets one."""
    plain = Conductor(os.getppid(), "unknown", "", False)
    monkeypatch.setattr(conductors, "conductor", lambda: plain)


def run_in(monkeypatch: pytest.MonkeyPatch, folder: Path, args: list[str]) -> Result:
    monkeypatch.chdir(folder)
    return runner.invoke(app, args)


@pytest.fixture
def places(registered_repo: Path, store_paths: StorePaths, tmp_path: Path) -> dict[str, Path]:
    sub = registered_repo / "sub"
    sub.mkdir()
    worktree = store_paths.worktrees / "payments-api" / "kg-aaaa1111"
    worktree.parent.mkdir(parents=True)
    subprocess.run(
        ["git", "-C", str(registered_repo), "worktree", "add", "-q", "-b", "wt", str(worktree)],
        check=True,
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    subprocess.run(["git", "-C", str(outside), "init", "-q"], check=True)
    not_git = tmp_path / "not_git"
    not_git.mkdir()
    return {
        "repo": registered_repo,
        "repo/sub": sub,
        "worktree": worktree,
        "outside": outside,
        "not_git": not_git,
    }


@pytest.mark.parametrize(
    ("where", "flags", "expected"),
    [
        ("repo", [], "payments-api"),
        ("repo/sub", [], "payments-api"),
        ("worktree", [], "payments-api"),
        ("outside", [], None),
        ("not_git", [], None),
        ("repo", ["--all"], None),
        ("outside", ["-p", "payments-api"], "payments-api"),
    ],
)
def test_scope_table(
    monkeypatch: pytest.MonkeyPatch,
    places: dict[str, Path],
    where: str,
    flags: list[str],
    expected: str | None,
) -> None:
    project = "payments-api" if "-p" in flags else None
    result = workspace.scope_for(project, "--all" in flags, places[where])
    assert result == expected


def test_project_and_all_together_are_refused(places: dict[str, Path]) -> None:
    with pytest.raises(UserError, match="use --project or --all, not both"):
        workspace.scope_for("payments-api", True, places["repo"])


def test_scope_outside_without_a_registry_is_every_project(tmp_path: Path) -> None:
    paths = StorePaths(tmp_path / "empty-home")
    assert workspace.scope_for(None, False, tmp_path, paths) is None
    assert workspace.scope_label(paths, None) == "scope: all (0 projects)"


@pytest.mark.parametrize("command", ["next", "status", "ps", "wait", "stats", "watch"])
def test_text_output_starts_with_the_scope(
    monkeypatch: pytest.MonkeyPatch, places: dict[str, Path], command: str
) -> None:
    args = [command, "--timeout", "0"] if command == "wait" else [command]
    if command == "watch":
        args.append("--once")
    inside = run_in(monkeypatch, places["repo"], args)
    assert inside.stdout.splitlines()[0] == "scope: payments-api"
    outside = run_in(monkeypatch, places["not_git"], args)
    assert outside.stdout.splitlines()[0] == "scope: all (1 project)"


def test_loop_commands_print_the_scope_first(
    monkeypatch: pytest.MonkeyPatch, places: dict[str, Path]
) -> None:
    status = run_in(monkeypatch, places["repo"], ["loop", "status"])
    assert status.stdout.splitlines()[0] == "scope: payments-api"
    claim = run_in(monkeypatch, places["outside"], ["loop", "claim"])
    first, second = claim.stdout.splitlines()[:2]
    assert first == "scope: all (1 project)"
    assert second.startswith("loop claimed: payments-api")


def test_next_outside_any_project_counts_every_registered_project(
    monkeypatch: pytest.MonkeyPatch,
    places: dict[str, Path],
    tmp_path: Path,
    run_git: Callable[..., str],
) -> None:
    other = tmp_path / "code" / "Other"
    other.mkdir(parents=True)
    run_git(other, "init", "-q", "-b", "main")
    run_git(other, "commit", "-q", "--allow-empty", "-m", "init")
    init_project(other)
    result = run_in(monkeypatch, places["not_git"], ["next"])
    assert result.stdout.splitlines()[0] == "scope: all (2 projects)"


def test_all_flag_inside_a_project_covers_every_project(
    monkeypatch: pytest.MonkeyPatch, places: dict[str, Path]
) -> None:
    result = run_in(monkeypatch, places["repo"], ["next", "--all"])
    assert result.stdout.splitlines()[0] == "scope: all (1 project)"


def test_project_and_all_together_exit_one(
    monkeypatch: pytest.MonkeyPatch, places: dict[str, Path]
) -> None:
    result = run_in(monkeypatch, places["repo"], ["next", "-p", "payments-api", "--all"])
    assert result.exit_code == 1


@pytest.mark.parametrize(
    ("command", "extra"),
    [
        (["next"], []),
        (["status"], []),
        (["wait"], ["--timeout", "0"]),
        (["stats"], []),
        (["watch"], []),
        (["loop", "status"], []),
    ],
)
def test_json_results_carry_the_scope(
    monkeypatch: pytest.MonkeyPatch, places: dict[str, Path], command: list[str], extra: list[str]
) -> None:
    here = run_in(monkeypatch, places["repo"], [*command, *extra, "--json"])
    assert json.loads(here.stdout)["scope"] == "payments-api"
    anywhere = run_in(monkeypatch, places["not_git"], [*command, *extra, "--json"])
    assert json.loads(anywhere.stdout)["scope"] == "all"


def test_a_deleted_current_folder_scopes_to_every_project(
    monkeypatch: pytest.MonkeyPatch, places: dict[str, Path], tmp_path: Path
) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    result = runner.invoke(app, ["next"])
    assert result.exit_code == 0
    assert result.stdout.splitlines()[0] == "scope: all (1 project)"
    assert workspace.scope_for(None, False, gone) is None


def test_wait_in_a_worktree_keeps_a_global_lease(
    monkeypatch: pytest.MonkeyPatch,
    places: dict[str, Path],
    tmp_path: Path,
    run_git: Callable[..., str],
    store_paths: StorePaths,
) -> None:
    other = tmp_path / "code" / "Other"
    other.mkdir(parents=True)
    run_git(other, "init", "-q", "-b", "main")
    run_git(other, "commit", "-q", "--allow-empty", "-m", "init")
    init_project(other)
    both = sorted(load_registry(store_paths).projects)
    me = Conductor(os.getpid(), "claude", process_name(os.getpid()) or "", True)
    monkeypatch.setattr(conductors, "conductor", lambda: me)
    claimed = run_in(monkeypatch, places["not_git"], ["loop", "claim"])
    assert claimed.exit_code == 0, claimed.output
    # a session working a ticket `cd`s into its worktree; its loop goes on over both projects
    for args in (["wait", "--timeout", "0"], ["next"]):
        found = run_in(monkeypatch, places["worktree"], args)
        assert found.stdout.splitlines()[0] == "scope: all (2 projects)", args
        lease = runtime.load_lease(store_paths, me.pid)
        assert lease is not None and (lease.project, sorted(lease.projects)) == (None, both)
    data = json.loads(
        run_in(monkeypatch, places["worktree"], ["wait", "--timeout", "0", "--json"]).stdout
    )
    assert data["scope"] == "all"
    # display-only commands keep the folder's scope (spec §6.8)
    shown = run_in(monkeypatch, places["worktree"], ["status"])
    assert shown.stdout.splitlines()[0] == "scope: payments-api"


def test_an_explicit_scope_moves_the_lease(
    monkeypatch: pytest.MonkeyPatch,
    places: dict[str, Path],
    tmp_path: Path,
    run_git: Callable[..., str],
    store_paths: StorePaths,
) -> None:
    other = tmp_path / "code" / "Other"
    other.mkdir(parents=True)
    run_git(other, "init", "-q", "-b", "main")
    run_git(other, "commit", "-q", "--allow-empty", "-m", "init")
    init_project(other)
    both = sorted(load_registry(store_paths).projects)
    me = Conductor(os.getpid(), "claude", process_name(os.getpid()) or "", True)
    monkeypatch.setattr(conductors, "conductor", lambda: me)
    assert run_in(monkeypatch, places["not_git"], ["loop", "claim"]).exit_code == 0
    # `-p` is the user's word: the loop narrows to that project (ruling R24, adjusted)
    for args in (["wait", "--timeout", "0", "-p", "payments-api"], ["next", "-p", "payments-api"]):
        found = run_in(monkeypatch, places["worktree"], args)
        assert found.stdout.splitlines()[0] == "scope: payments-api", args
        lease = runtime.load_lease(store_paths, me.pid)
        assert lease is not None and (lease.project, lease.projects) == (
            "payments-api",
            ["payments-api"],
        )
    # with no flag a held lease is kept, however narrow, wherever the command runs
    kept = run_in(monkeypatch, places["not_git"], ["wait", "--timeout", "0"])
    assert kept.stdout.splitlines()[0] == "scope: payments-api"
    # `--all` widens it again, even inside one project's worktree
    for args in (["wait", "--timeout", "0", "--all"], ["next", "--all"]):
        found = run_in(monkeypatch, places["worktree"], args)
        assert found.stdout.splitlines()[0] == "scope: all (2 projects)", args
        lease = runtime.load_lease(store_paths, me.pid)
        assert lease is not None and (lease.project, sorted(lease.projects)) == (None, both)
