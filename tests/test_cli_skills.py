"""`kengash skills lint|install` (SP4 spec §4)."""

import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from conftest import FakeClis
from typer.testing import CliRunner

from kengash_ai.cli import app
from kengash_ai.ops import skills
from kengash_ai.store import StorePaths

runner = CliRunner()
UV = shutil.which("uv")  # found before the fake-CLI fixture narrows PATH


def test_cli_lint_is_clean_on_the_repo(store_paths: StorePaths) -> None:  # no real store
    result = runner.invoke(app, ["skills", "lint"])
    assert (result.exit_code, result.stdout) == (0, ""), result.output


def test_cli_lint_names_an_unknown_command(tmp_path: Path, store_paths: StorePaths) -> None:
    folder = tmp_path / "typo"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: typo\ndescription: Use when testing.\n---\n"
        "0. Run `kengash --version`.\n1. Run `kengash plan reveiw <id>`.\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["skills", "lint", str(folder)])
    assert result.exit_code == 1
    assert result.stdout == f"{folder / 'SKILL.md'}: unknown command: kengash plan reveiw\n"


def test_cli_install_exits_5_until_yes(
    tmp_path: Path, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source" / "alpha"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: alpha\ndescription: Use when.\n---\nv1\n")
    monkeypatch.setattr(skills, "packaged", lambda: tmp_path / "source")
    repo = tmp_path / "repo"
    repo.mkdir()
    first = runner.invoke(app, ["skills", "install", "--agent", "claude", "--path", str(repo)])
    folder = repo / ".claude" / "skills" / "kengash" / "skills" / "alpha"
    note = "note: " + skills.TRUST_NOTE
    assert (first.exit_code, first.stdout) == (0, f"claude alpha: installed → {folder}\n{note}\n")
    (folder / "SKILL.md").write_text("---\nname: alpha\ndescription: Use when.\n---\nmine\n")
    held = runner.invoke(app, ["skills", "install", "--agent", "claude", "--path", str(repo)])
    assert held.exit_code == 5 and "-mine\n+v1\n" in held.stdout
    assert "rerun with --yes" in held.stderr
    done = runner.invoke(
        app, ["skills", "install", "--agent", "claude", "--path", str(repo), "--yes"]
    )
    assert done.exit_code == 0 and done.stdout == f"claude alpha: updated → {folder}\n{note}\n"


@pytest.mark.skipif(UV is None, reason="uv is not installed")
def test_the_wheel_carries_skills_and_roles(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    build = [str(UV), "build", "--wheel", "--quiet", "-o", str(tmp_path)]
    subprocess.run(build, cwd=root, check=True)
    (wheel,) = tmp_path.glob("*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    assert {"kengash_ai/skills/README.md", "kengash_ai/roles/plan/SKILL.md"} <= names


PROBE = """\
skill: probe
turns: ["/probe"]
expect: {journal: [plan.created]}
"""
PLAN_NEW = "kengash plan new --mode direct --title Probe <<'EOF'\nAdd add(a, b).\nEOF"


def test_cli_eval_prints_one_line_per_run(
    tmp_path: Path, fake_clis: FakeClis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HARNESS_HOME", raising=False)
    (tmp_path / "evals" / "probe").mkdir(parents=True)
    (tmp_path / "evals" / "probe" / "one.yaml").write_text(PROBE, encoding="utf-8")
    reply = json.dumps({"session_id": "s-1", "result": "ok", "is_error": False})
    fake_clis.queue("claude", stdout=reply, shell=PLAN_NEW)
    fake_clis.queue("claude", stdout=reply)  # the second run does no work: it fails
    args = ["skills", "eval", "probe", "--agent", "claude", "--dir", str(tmp_path / "evals")]
    passed = runner.invoke(app, [*args, "--keep", str(tmp_path / "keep")])
    assert (passed.exit_code, passed.stdout.splitlines()[0]) == (0, "probe/one claude: pass")
    failed = runner.invoke(app, args)
    assert failed.exit_code == 1
    assert failed.stdout.splitlines()[0] == "probe/one claude: fail: journal has no plan.created"


def test_cli_eval_needs_the_named_agent(tmp_path: Path, fake_clis: FakeClis) -> None:
    (tmp_path / "evals" / "probe").mkdir(parents=True)
    (tmp_path / "evals" / "probe" / "one.yaml").write_text(PROBE, encoding="utf-8")
    fake_clis.hide("agy")
    result = runner.invoke(
        app, ["skills", "eval", "probe", "--agent", "agy", "--dir", str(tmp_path / "evals")]
    )
    assert result.exit_code == 4 and "antigravity not installed" in result.stderr


def test_cli_install_names_the_agy_fallback(
    tmp_path: Path, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source" / "alpha"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: alpha\ndescription: Use when.\n---\nv1\n")
    monkeypatch.setattr(skills, "packaged", lambda: tmp_path / "source")
    monkeypatch.setattr(skills, "_run", lambda argv: 1)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    result = runner.invoke(app, ["skills", "install", "--agent", "agy", "--path", str(repo)])
    folder = repo / ".agents" / "skills" / "kengash-alpha"
    note = "agy plugin install failed; copies instead"
    assert result.stdout == f"antigravity alpha: installed → {folder} ({note})\n"


def test_cli_show_renders_for_the_named_agent() -> None:
    shown = runner.invoke(app, ["skills", "show", "ticket", "--agent", "codex"])
    assert shown.exit_code == 0 and "`$kengash-loop`" in shown.stdout
    missing = runner.invoke(app, ["skills", "show", "nope"])
    assert missing.exit_code == 1 and missing.stderr.startswith("unknown skill: nope; known:")


def test_cli_lint_coverage_prints_unprobed_rules(tmp_path: Path, store_paths: StorePaths) -> None:
    result = runner.invoke(app, ["skills", "lint", "--coverage", "--dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert (
        "roles/implement: unprobed:" in result.stdout
        and "\nplan: unprobed:" in "\n" + result.stdout
    )


def test_cli_lint_names_a_broken_probe(tmp_path: Path, store_paths: StorePaths) -> None:
    folder = tmp_path / "roles" / "implement" / "probes"
    folder.mkdir(parents=True)
    (folder / "t.md").write_text("t", encoding="utf-8")
    (folder / "p.yaml").write_text(
        "skill: roles/implement\nrule: zzz nothing\nstep: implement\nticket: t.md\n"
        "expect: {contains: [x]}\n",
        encoding="utf-8",
    )
    result = runner.invoke(app, ["skills", "lint", "--dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "is in no rule" in result.stdout


def test_cli_lint_json_with_coverage_is_one_object(tmp_path: Path, store_paths: StorePaths) -> None:
    plain = runner.invoke(app, ["skills", "lint", "--json", "--dir", str(tmp_path)])
    assert json.loads(plain.stdout) == []
    result = runner.invoke(app, ["skills", "lint", "--json", "--coverage", "--dir", str(tmp_path)])
    data = json.loads(result.stdout)
    assert data["problems"] == []
    assert {"roles/implement", "plan"} <= {item["skill"] for item in data["unprobed"]}
    assert all(set(item) == {"skill", "rule"} for item in data["unprobed"])


def _session_probe(root: Path, name: str, rule: str) -> None:
    folder = root / "plan" / "probes"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.yaml").write_text(
        f"skill: plan\nrule: {rule!r}\nkind: session\nturn: go\nreps: 1\n"
        "expect: {contains: [kengash plan]}\n",
        encoding="utf-8",
    )


def _plan_rule() -> str:
    from kengash_ai.ops import probes, rules

    return rules.rules(probes.skill_body(probes.skill_path("plan")))[0].text


def _reply(fake_clis: FakeClis, text: str) -> None:
    fake_clis.queue("claude", stdout=json.dumps({"result": text, "session_id": "s"}))


def test_skills_probe_prints_rows_and_exit_status(tmp_path: Path, fake_clis: FakeClis) -> None:
    _session_probe(tmp_path, "a", _plan_rule())
    _session_probe(tmp_path, "b", _plan_rule())
    for text in ("kengash plan", "nothing", "kengash plan", "kengash plan"):
        _reply(fake_clis, text)
    result = runner.invoke(
        app, ["skills", "probe", "plan", "--ablate", "--dir", str(tmp_path), "--reps", "1"]
    )
    assert result.exit_code == 1, result.output
    rows = result.stdout.splitlines()
    assert rows[0].startswith("plan/a  ") and "with 1/1  without 0/1  proven" in rows[0]
    assert "with 1/1  without 1/1  inert" in rows[1]
    assert rows[-1] == "1 proven, 1 inert, 0 failing, 0 error"
    argv = fake_clis.calls("claude")[0]["argv"]
    assert argv[argv.index("--model") + 1] == "haiku"


def test_skills_probe_passes_without_ablation_and_runs_outside_the_repo(
    tmp_path: Path, fake_clis: FakeClis, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_probe(tmp_path, "a", _plan_rule())
    _reply(fake_clis, "kengash plan")
    from kengash_ai.ops import probes

    seen: list[Path] = []
    real = probes.run_probe

    def spy(*args: object, **kw: object):  # type: ignore[no-untyped-def]
        seen.append(kw["work"])  # type: ignore[arg-type]
        return real(*args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(probes, "run_probe", spy)
    result = runner.invoke(app, ["skills", "probe", "plan", "--dir", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["verdict"] == "pass"
    repo = Path(__file__).resolve().parents[1]
    assert not seen[0].resolve().is_relative_to(repo)
    assert "kengash-probe-" in str(seen[0])


def test_skills_probe_refuses_other_agents_for_session_probes(
    tmp_path: Path, fake_clis: FakeClis
) -> None:
    _session_probe(tmp_path, "a", _plan_rule())
    result = runner.invoke(
        app, ["skills", "probe", "plan", "--agent", "codex", "--dir", str(tmp_path)]
    )
    assert result.exit_code == 1 and "session probes run on claude" in result.stderr


def test_skills_probe_needs_the_agent_and_a_probe(tmp_path: Path, fake_clis: FakeClis) -> None:
    _session_probe(tmp_path, "a", _plan_rule())
    fake_clis.hide("claude")
    missing = runner.invoke(app, ["skills", "probe", "plan", "--dir", str(tmp_path)])
    assert missing.exit_code == 4
    none = runner.invoke(app, ["skills", "probe", "ticket", "--dir", str(tmp_path)])
    assert none.exit_code == 1 and "no probes" in none.stderr
