from pathlib import Path

import pytest
from conftest import write_settings
from typer.testing import CliRunner

from kengash_ai.cli import app
from kengash_ai.ops import projects
from kengash_ai.store import StorePaths

runner = CliRunner()


def _mode(paths: StorePaths) -> str:
    return runner.invoke(app, ["settings", "get", "mode", "-p", "payments-api"]).stdout.strip()


def test_init_new_project_writes_mode_solo_without_terminal(
    store_paths: StorePaths, repo: Path
) -> None:
    result = runner.invoke(app, ["init", str(repo)])
    assert result.exit_code == 0
    assert "mode: solo (change: kengash settings set mode team, or in the UI)" in result.stdout
    assert "mode: solo" in store_paths.project("payments-api").settings.read_text()
    assert projects.init_project(repo).mode == "solo"


def test_init_mode_flag_wins(store_paths: StorePaths, repo: Path) -> None:
    result = runner.invoke(app, ["init", str(repo), "--mode", "team"])
    assert result.exit_code == 0
    assert _mode(store_paths) == "team"


def test_init_prompt_picks_lead(
    store_paths: StorePaths, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kengash_ai.cli._interactive", lambda: True)
    result = runner.invoke(app, ["init", str(repo)], input="2\n")
    assert result.exit_code == 0
    assert "How should agents work on this project?" in result.stdout
    assert "2) Lead: one session leads; helpers work tickets in parallel" in result.stdout
    assert _mode(store_paths) == "lead"


def test_init_existing_project_reports_mode(store_paths: StorePaths, repo: Path) -> None:
    runner.invoke(app, ["init", str(repo), "--mode", "lead"])
    again = runner.invoke(app, ["init", str(repo)])
    assert again.stdout == "ok payments-api: already initialized (mode: lead)\n"
    changed = runner.invoke(app, ["init", str(repo), "--mode", "team"])
    assert "(mode: team)" in changed.stdout
    assert _mode(store_paths) == "team"


def test_settings_set_mode_in_project_folder(
    store_paths: StorePaths, repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner.invoke(app, ["init", str(repo)])
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["settings", "set", "mode", "lead"])
    assert (result.exit_code, result.stdout) == (0, "set mode: lead (payments-api)\n")
    assert _mode(store_paths) == "lead"
    other = runner.invoke(app, ["settings", "set", "mode", "team", "--global"])
    assert other.stdout == "set mode: team (global)\n"
    monkeypatch.chdir(tmp_path)
    outside = runner.invoke(app, ["settings", "set", "mode", "solo"])
    assert outside.exit_code == 4
    assert "not a kengash project" in outside.output


def test_settings_set_rejects_unknown_mode(
    store_paths: StorePaths, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner.invoke(app, ["init", str(repo)])
    monkeypatch.chdir(repo)
    result = runner.invoke(app, ["settings", "set", "mode", "swarm"])
    assert result.exit_code == 1
    assert "solo, lead, team" in result.output


def test_doctor_notes_projects_without_mode(store_paths: StorePaths, repo: Path) -> None:
    projects.init_project(repo)
    assert projects.doctor().problems == []
    write_settings(store_paths, "loop_max.simple: 3\n", slugs=("payments-api",))
    [problem] = projects.doctor().problems
    assert problem.warning
    assert problem.message == (
        "payments-api: mode: team (projects before 0.9.0 default to team); "
        "change with kengash settings set mode solo -p payments-api"
    )
