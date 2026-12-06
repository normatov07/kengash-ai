"""The folder grant (SP23 spec §6.3): `kengash skills install --global` lets a Claude Code or
Codex session edit kengash worktrees, `take` refuses a Claude conductor without it, and doctor
warns."""

import json
import tomllib
from pathlib import Path

import pytest
from conftest import git
from test_sp23_session import solo  # noqa: F401
from typer.testing import CliRunner

from kengash_ai import settings
from kengash_ai.cli import app
from kengash_ai.model import NeedsSetup
from kengash_ai.ops import projects, session, skills
from kengash_ai.store import StorePaths

REAL = skills.grant_missing
BROAD = "Bash(kengash:*)"  # what an earlier SP23 build allowed: every kengash command
# the user's ruling (SP23 review I1): a session's own commands only; every other verb asks
SESSION = [
    "Bash(kengash take:*)",
    "Bash(kengash done:*)",
    "Bash(kengash release:*)",
    "Bash(kengash next:*)",
    "Bash(kengash wait:*)",
    "Bash(kengash status:*)",
    "Bash(kengash ps:*)",
    "Bash(kengash thread:*)",
    "Bash(kengash comment:*)",
    "Bash(kengash run:*)",
    "Bash(kengash loop:*)",
    "Bash(kengash skills show:*)",
    "Bash(kengash doctor:*)",
    "Bash(kengash context:*)",
    "Bash(kengash logs:*)",
    "Bash(kengash ticket list:*)",
    "Bash(kengash ticket show:*)",
    "Bash(kengash --version)",
]
MISSING = (
    "Claude Code cannot edit kengash worktrees without asking; run: kengash skills install --global"
)


def _read(path: Path) -> dict[str, object]:
    data: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _edit(folder: Path) -> str:
    return f"Edit(/{folder}/**)"  # `//` marks an absolute path in a Claude Code rule


def _granted(
    target: Path, worktrees: Path, *, folders: list[str] | None = None, allow: list[str]
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    listed = {"additionalDirectories": folders or [str(worktrees)], "allow": allow}
    target.write_text(json.dumps({"permissions": listed}), encoding="utf-8")


def test_grant_adds_folder_session_commands_and_worktree_edits_once(tmp_path: Path) -> None:
    target, worktrees = tmp_path / ".claude" / "settings.json", tmp_path / "wt"
    note = skills.install_grant(target, worktrees)
    assert note.startswith(f"worktrees: granted {worktrees}") and "removed" not in note
    permissions = _read(target)["permissions"]
    assert permissions == {
        "additionalDirectories": [str(worktrees)],
        "allow": [*SESSION, _edit(worktrees)],
    }
    assert skills.install_grant(target, worktrees) == ""
    assert _read(target)["permissions"] == permissions


def test_grant_keeps_the_users_broad_rule_and_says_what_it_allows(
    tmp_path: Path,
) -> None:
    # no released build wrote `Bash(kengash:*)`: one in the file is the user's own, so it stays
    target, worktrees = tmp_path / "settings.json", tmp_path / "wt"
    mine = ["Bash(ls:*)", BROAD, "Bash(kengash approve:*)", "Read(~/notes/**)", "Bash(kengash *)"]
    _granted(target, worktrees, allow=mine)
    note = skills.install_grant(target, worktrees)
    assert "removed" not in note
    assert f"{BROAD} in {target} still lets every kengash command run unasked" in note
    assert _read(target)["permissions"] == {
        "additionalDirectories": [str(worktrees)],
        "allow": [*mine, *SESSION, _edit(worktrees)],
    }
    assert skills.install_grant(target, worktrees) == ""  # a second run changes nothing


# the verbs the loop skill shows that must still ask the user (the user's ruling, SP23 I1)
ASKS = {("approve",), ("merge",), ("memory", "add"), ("init",)}


def test_every_command_the_loop_skill_runs_is_granted_or_asks_on_purpose() -> None:
    granted = {tuple(verb.split()) for verb in skills.SESSION_VERBS}
    root = Path(__file__).parent.parent / "skills" / "loop"
    unlisted: set[tuple[str, ...]] = set()
    for page in sorted(root.rglob("*.md")):
        for words in skills.mentions(page.read_text(encoding="utf-8")):
            if not words:
                continue  # `kengash --version` and the like: no command word
            if not any(tuple(words[: len(g)]) == g for g in granted | ASKS):
                unlisted.add(tuple(words))
    assert unlisted == set(), f"neither granted nor asking on purpose: {sorted(unlisted)}"


def test_the_grant_is_missing_without_its_edit_rule_or_take_rule(
    store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "h"
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    target, worktrees = home / ".claude" / "settings.json", store_paths.worktrees
    take, edit = "Bash(kengash take:*)", _edit(worktrees)
    _granted(target, worktrees, allow=[BROAD])  # what an earlier SP23 build wrote
    assert skills.grant_missing("claude") == MISSING  # it re-runs `skills install --global`
    _granted(target, worktrees, allow=[take])
    assert skills.grant_missing("claude") == MISSING
    _granted(target, worktrees, allow=[edit])
    assert skills.grant_missing("claude") == MISSING
    _granted(target, worktrees, folders=[str(tmp_path / "x")], allow=[take, edit])
    assert skills.grant_missing("claude") == MISSING
    for broad_or_take in (take, BROAD):  # either rule lets `take` run unasked
        _granted(target, worktrees, allow=[broad_or_take, edit])
        assert skills.grant_missing("claude") is None, broad_or_take


def test_the_edit_rule_is_read_like_the_folder(
    store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "h"
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    monkeypatch.setenv("HOME", str(home))
    worktrees = store_paths.worktrees
    worktrees.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(worktrees)
    target = home / ".claude" / "settings.json"
    forms = [_edit(worktrees), _edit(link), _edit(worktrees.parent), f"Edit(/{worktrees}/)"]
    if worktrees.is_relative_to(home):
        forms.append(f"Edit(~/{worktrees.relative_to(home)}/**)")
    for form in forms:
        _granted(target, worktrees, allow=["Bash(kengash take:*)", form])
        assert skills.grant_missing("claude") is None, form
    for form in (_edit(tmp_path / "other"), "Edit(wt/**)", f"Write(/{worktrees}/**)"):
        _granted(target, worktrees, allow=["Bash(kengash take:*)", form])
        assert skills.grant_missing("claude") == MISSING, form


def test_the_grant_may_span_the_users_and_the_projects_settings(
    store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, project = tmp_path / "h", tmp_path / "proj"
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    worktrees = store_paths.worktrees
    _granted(home / ".claude" / "settings.json", worktrees, allow=["Bash(kengash take:*)"])
    local = project / ".claude" / "settings.local.json"
    _granted(local, worktrees, folders=[str(tmp_path / "x")], allow=[_edit(worktrees)])
    assert skills.grant_missing("claude", project=project) is None  # Claude Code merges them
    assert skills.grant_missing("claude") == MISSING


def test_grant_keeps_existing_permissions(tmp_path: Path) -> None:
    target, worktrees = tmp_path / "settings.json", tmp_path / "wt"
    target.write_text(
        json.dumps(
            {
                "model": "opus",
                "permissions": {
                    "allow": ["Bash(ls:*)", *SESSION],
                    "deny": ["Bash(rm:*)"],
                    "additionalDirectories": ["/data"],
                },
            }
        ),
        encoding="utf-8",
    )
    skills.install_grant(target, worktrees)
    data = _read(target)
    assert data["model"] == "opus"
    assert data["permissions"] == {
        "allow": ["Bash(ls:*)", *SESSION, _edit(worktrees)],
        "deny": ["Bash(rm:*)"],
        "additionalDirectories": ["/data", str(worktrees)],
    }


def test_grant_leaves_unreadable_settings(tmp_path: Path) -> None:
    target = tmp_path / "settings.json"
    target.write_text("{not json", encoding="utf-8")
    note = skills.install_grant(target, tmp_path / "wt")
    assert str(target) in note and "could not be read" in note
    assert target.read_text(encoding="utf-8") == "{not json"
    target.write_text('{"permissions": []}', encoding="utf-8")
    assert "could not be read" in skills.install_grant(target, tmp_path / "wt")
    assert target.read_text(encoding="utf-8") == '{"permissions": []}'


def test_codex_grant_appends_table_or_returns_line(tmp_path: Path) -> None:
    config, worktrees = tmp_path / "config.toml", tmp_path / "wt"
    assert skills.codex_grant(config, worktrees) == ""
    assert not config.exists()
    config.write_text('model = "gpt-5"\n', encoding="utf-8")
    skills.codex_grant(config, worktrees)
    text = config.read_text(encoding="utf-8")
    assert text.startswith('model = "gpt-5"\n')
    assert f'[sandbox_workspace_write]\nwritable_roots = ["{worktrees}"]' in text
    config.write_text("[sandbox_workspace_write]\nnetwork_access = true\n", encoding="utf-8")
    line = skills.codex_grant(config, worktrees)
    assert f'writable_roots = ["{worktrees}"]' in line
    assert (
        config.read_text(encoding="utf-8") == "[sandbox_workspace_write]\nnetwork_access = true\n"
    )


@pytest.mark.usefixtures("solo")
def test_take_refuses_without_grant_for_claude(
    store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "bare-home"
    home.mkdir()
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    with pytest.raises(NeedsSetup, match="kengash skills install --global"):
        session.take(None, project=None)
    skills.install_grant(home / ".claude" / "settings.json", store_paths.worktrees)
    assert skills.grant_missing("claude") is None
    assert session.take(None, project=None).key != ""
    assert skills.grant_missing("codex") is None


def test_doctor_warns_when_solo_and_no_grant(
    store_paths: StorePaths, registered_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "bare-home"
    home.mkdir()
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    settings.set_values(store_paths, "payments-api", {"mode": "solo"})
    assert skills.grant_missing("claude") == MISSING
    warnings = [p.message for p in projects.doctor().problems if p.warning]
    assert MISSING in warnings
    skills.install_grant(home / ".claude" / "settings.json", store_paths.worktrees)
    assert MISSING not in [p.message for p in projects.doctor().problems]


def test_codex_grant_writes_valid_toml_for_awkward_paths(tmp_path: Path) -> None:
    config, worktrees = tmp_path / "config.toml", tmp_path / 'we"ird\\dir'
    config.write_text("model = 'x'\n", encoding="utf-8")
    skills.codex_grant(config, worktrees)
    table = tomllib.loads(config.read_text(encoding="utf-8"))["sandbox_workspace_write"]
    assert table["writable_roots"] == [str(worktrees)]
    assert skills.codex_grant(config, worktrees) == ""  # granted: nothing to do


@pytest.mark.parametrize(
    "text",
    [
        "sandbox_workspace_write = { network_access = true }\n",
        "sandbox_workspace_write.network_access = true\n",
        "# " + "/wt" + "\n[sandbox_workspace_write]\nnetwork_access = true\n",
    ],
)
def test_codex_grant_leaves_other_forms_alone(tmp_path: Path, text: str) -> None:
    config, worktrees = tmp_path / "config.toml", Path("/wt")
    config.write_text(text, encoding="utf-8")
    assert 'writable_roots = ["/wt"]' in skills.codex_grant(config, worktrees)
    assert config.read_text(encoding="utf-8") == text


def test_codex_grant_leaves_unreadable_config(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    for raw in (b"\xff\xfe\x00bad", b"model = = 1\n"):
        config.write_bytes(raw)
        assert "could not be read" in skills.codex_grant(config, tmp_path / "wt")
        assert config.read_bytes() == raw


def test_grant_check_normalises_listed_folders(
    store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "h"
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    monkeypatch.setenv("HOME", str(home))
    store_paths.worktrees.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(store_paths.worktrees)
    settings_file = home / ".claude" / "settings.json"
    settings_file.parent.mkdir(parents=True)
    forms = [
        f"{store_paths.worktrees}/",
        f"{link}",
        str(store_paths.worktrees.parent),
        str(store_paths.worktrees.parent) + "/../" + store_paths.worktrees.parent.name,
    ]
    if store_paths.worktrees.is_relative_to(home):
        forms.append("~/" + str(store_paths.worktrees.relative_to(home)))
    rules = ["Bash(kengash take:*)", _edit(store_paths.worktrees)]
    for form in forms:
        _granted(settings_file, store_paths.worktrees, folders=[form], allow=rules)
        assert skills.grant_missing("claude") is None, form
    _granted(settings_file, store_paths.worktrees, folders=[str(tmp_path / "other")], allow=rules)
    assert skills.grant_missing("claude") == MISSING


def test_tilde_form_counts_as_granted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "h"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KENGASH_HOME", str(home / ".kengash"))
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    target = home / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    rules = ["Bash(kengash take:*)", "Edit(~/.kengash/worktrees/**)"]
    _granted(target, home / ".kengash" / "worktrees", folders=["~/.kengash/worktrees"], allow=rules)
    assert skills.grant_missing("claude") is None


@pytest.mark.usefixtures("solo")
def test_cli_take_without_grant_exits_4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skills, "home_folder", lambda: tmp_path / "bare")
    monkeypatch.setattr(skills, "grant_missing", REAL)
    result = CliRunner().invoke(app, ["take", "7b55e0c1"])
    assert result.exit_code == 4
    assert "kengash skills install --global" in result.output + (result.stderr or "")


def test_doctor_survives_a_project_with_invalid_settings(
    store_paths: StorePaths, registered_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(skills, "home_folder", lambda: tmp_path / "bare")
    monkeypatch.setattr(skills, "grant_missing", REAL)
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    projects.init_project(other)
    settings.set_values(store_paths, "other", {"mode": "solo"})
    broken = store_paths.project("payments-api").settings  # registered first: read first
    broken.write_text("mode: bogus\n", encoding="utf-8")
    messages = [p.message for p in projects.doctor().problems]
    assert MISSING in messages


def test_project_local_settings_grant_counts(
    store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "bare-home"
    home.mkdir()
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    assert skills.grant_missing("claude", project=project) == MISSING
    skills.install_grant(project / ".claude" / "settings.local.json", store_paths.worktrees)
    assert skills.grant_missing("claude", project=project) is None
    assert skills.grant_missing("claude") == MISSING  # user settings still lack it


def test_eval_sandbox_grant_is_local_and_ignored(
    store_paths: StorePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from kengash_ai.ops import evals

    repo = tmp_path / "scratch"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    home = tmp_path / "bare-home"
    home.mkdir()
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    evals.grant_sandbox(repo, store_paths)
    evals.grant_sandbox(repo, store_paths)  # twice: one exclude line
    assert skills.grant_missing("claude", project=repo) is None
    ignored = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert "!! .claude/" in ignored and "?? " not in ignored
    exclude = (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert exclude.count(".claude/settings.local.json") == 1


def test_eval_conductor_edits_only_worktrees_and_reply_folder(
    store_paths: StorePaths, tmp_path: Path
) -> None:
    from kengash_ai.ops import evals

    plain = evals.conductor_argv("claude", "/kengash:loop", model=None, session=None)
    assert not any(a.startswith("Edit(") for a in plain)
    store = tmp_path / "home" / ".kengash"
    for name in ("journal", "projects", "worktrees"):
        (store / name).mkdir(parents=True)
    (store / "registry.yaml").write_text("x")
    argv = evals.conductor_argv(
        "claude",
        "/kengash:loop",
        model=None,
        session=None,
        worktrees=store / "worktrees",
        reply_dir=tmp_path / "reply",
        store=store,
    )
    allowed = argv[argv.index("--allowedTools") + 1 : argv.index("--disallowedTools")]
    # the worktrees' edits come from the user's grant in settings.local.json, as for a user
    assert [a for a in allowed if a.startswith("Edit(")] == [f"Edit(/{tmp_path / 'reply'}/**)"]
    repo = tmp_path / "scratch"
    (repo / ".git" / "info").mkdir(parents=True)
    evals.grant_sandbox(repo, store_paths)
    local = _read(repo / ".claude" / "settings.local.json")["permissions"]
    assert local["allow"] == [*SESSION, _edit(store_paths.worktrees)]  # type: ignore[index]
    denied = argv[argv.index("--disallowedTools") + 1 :]
    assert denied == [f"Edit(/{store / n}/**)" for n in ("journal", "projects", "registry.yaml")]


# --- final review, cheap fixes: odd paths and keys never crash ---


def test_codex_grant_writes_a_path_outside_the_bmp_as_valid_toml(tmp_path: Path) -> None:
    config, worktrees = tmp_path / "config.toml", tmp_path / "wt-\U0001f600"
    config.write_text("model = 'x'\n", encoding="utf-8")
    skills.codex_grant(config, worktrees)
    table = tomllib.loads(config.read_text(encoding="utf-8"))["sandbox_workspace_write"]
    assert table["writable_roots"] == [str(worktrees)]
    assert skills.codex_grant(config, worktrees) == ""


def test_an_unknown_users_folder_is_compared_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert skills._normal("~nosuchuser-kg/x") == Path("~nosuchuser-kg/x")
    home = tmp_path / "h"
    monkeypatch.setattr(skills, "home_folder", lambda: home)
    monkeypatch.setattr(skills, "grant_missing", REAL)
    target = home / ".claude" / "settings.json"
    target.parent.mkdir(parents=True)
    listed = {"additionalDirectories": ["~nosuchuser-kg/x"]}
    target.write_text(json.dumps({"permissions": listed}), encoding="utf-8")
    assert skills.grant_missing("claude") == MISSING
