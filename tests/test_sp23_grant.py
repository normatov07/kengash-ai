"""The folder grant (SP23 spec §6.3): `kengash skills install --global` lets a Claude Code or
Codex session edit kengash worktrees, `take` refuses a Claude conductor without it, and doctor
warns."""

import json
from pathlib import Path

import pytest
from test_sp23_session import solo  # noqa: F401

from kengash_ai import settings
from kengash_ai.model import NeedsSetup
from kengash_ai.ops import projects, session, skills
from kengash_ai.store import StorePaths

REAL = skills.grant_missing
ALLOW = "Bash(kengash:*)"
MISSING = (
    "Claude Code cannot edit kengash worktrees without asking; run: kengash skills install --global"
)


def _read(path: Path) -> dict[str, object]:
    data: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    return data


def test_grant_adds_folder_and_allow_rule_once(tmp_path: Path) -> None:
    target, worktrees = tmp_path / ".claude" / "settings.json", tmp_path / "wt"
    assert skills.install_grant(target, worktrees) != ""
    permissions = _read(target)["permissions"]
    assert permissions == {"additionalDirectories": [str(worktrees)], "allow": [ALLOW]}
    assert skills.install_grant(target, worktrees) == ""
    assert _read(target)["permissions"] == permissions


def test_grant_keeps_existing_permissions(tmp_path: Path) -> None:
    target, worktrees = tmp_path / "settings.json", tmp_path / "wt"
    target.write_text(
        json.dumps(
            {
                "model": "opus",
                "permissions": {
                    "allow": ["Bash(ls:*)", ALLOW],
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
        "allow": ["Bash(ls:*)", ALLOW],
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
