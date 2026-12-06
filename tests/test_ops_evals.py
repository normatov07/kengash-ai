"""Skill evals: scenarios, headless conductor runs, expectations (SP4 spec decisions 11-13)."""

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClis

from kengash_ai import journal
from kengash_ai.model import EvalScenario, Event, Expect, UserError
from kengash_ai.ops import evals, lifecycle
from kengash_ai.store import StorePaths

SCENARIO = """\
skill: plan
description: a direct plan from a short prompt
files:
  calc.py: "def sub(a, b):\\n    return a - b\\n"
settings: "plan.review_max: 0\\n"
setup:
  - args: [plan, new, --mode, direct, --title, Seed]
    stdin: "Seed prompt."
    save: seed
turns:
  - "/plan Add add(a, b) to calc.py"
expect:
  journal: [plan.created]
  absent: [plan.approved]
  plans: {min: 1, fields: {mode: direct}}
"""


def write(folder: Path, name: str, text: str) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_load_reads_a_scenario(tmp_path: Path) -> None:
    scenario = evals.load(write(tmp_path, "plan/direct.yaml", SCENARIO))
    assert isinstance(scenario, EvalScenario)
    assert (scenario.skill, scenario.setup[0].save, scenario.timeout_s) == ("plan", "seed", 900)
    assert scenario.expect.plans is not None and scenario.expect.plans.fields == {"mode": "direct"}


def test_load_names_the_file_and_the_bad_key(tmp_path: Path) -> None:
    path = write(tmp_path, "plan/typo.yaml", SCENARIO.replace("absent:", "absnet:"))
    with pytest.raises(UserError, match=r"typo\.yaml: .*absnet"):
        evals.load(path)


def test_scenarios_lists_one_skill_or_all(tmp_path: Path) -> None:
    write(tmp_path, "plan/b.yaml", SCENARIO)
    write(tmp_path, "plan/a.yaml", SCENARIO)
    write(tmp_path, "ticket/one.yaml", SCENARIO.replace("plan", "ticket"))
    assert [name for name, _ in evals.scenarios(tmp_path, "plan")] == ["plan/a", "plan/b"]
    assert len(evals.scenarios(tmp_path, None)) == 3
    with pytest.raises(UserError, match="no eval scenarios for loop"):
        evals.scenarios(tmp_path, "loop")


def test_fill_replaces_known_names_only() -> None:
    assert evals.fill("/ticket {plan} {other}", {"plan": "a1b2c3d4"}) == (
        "/ticket a1b2c3d4 {other}"
    )


PLAN_NEW = "kengash plan new --mode direct --title Probe <<'EOF'\nAdd add(a, b).\nEOF"


def claude_reply(session: str = "s-1", result: str = "Planned it.") -> str:
    return json.dumps(
        {"type": "result", "is_error": False, "session_id": session, "result": result}
    )


def scenario(**fields: Any) -> EvalScenario:
    data: dict[str, Any] = {
        "skill": "plan",
        "turns": ["/plan Add add(a, b)"],
        "expect": {
            "journal": ["plan.created"],
            "plans": {"count": 1, "fields": {"mode": "direct"}},
        },
    }
    return EvalScenario.model_validate(data | fields)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    folder = tmp_path / "skills"
    write(folder, "plan/SKILL.md", "---\nname: plan\ndescription: Use when.\n---\nPlan.\n")
    return folder


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("HARNESS_HOME", raising=False)
    return tmp_path / "work"


def run(work: Path, source: Path, case: EvalScenario, agent: str = "claude", **kw: Any) -> Any:
    return evals.run_scenario(
        "plan/probe", case, agent, work=work, model="haiku", source=source, **kw
    )


def test_a_scenario_passes_when_the_conductor_does_the_work(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    result = run(work, source, scenario(expect={"journal": ["plan.created"], "reply": ["Planned"]}))
    assert (result.passed, result.failure) == (True, "")
    (call,) = fake_clis.calls("claude")
    argv = call["argv"]
    assert argv[:2] == ["-p", "/plan Add add(a, b)"] and call["cwd"] == str(work / "repo")
    assert argv[argv.index("--model") + 1] == "haiku" and "dontAsk" in argv
    assert argv[argv.index("--allowedTools") + 1 :][:4] == [
        "Read",
        "Grep",
        "Glob",
        "Bash(kengash:*)",
    ]
    assert call["env"]["KENGASH_AGENT"] == "claude" and "CLAUDECODE" not in call["env"]
    assert (work / "repo/.claude/skills/kengash/skills/plan/SKILL.md").is_file()


def test_later_turns_resume_the_session(work: Path, source: Path, fake_clis: FakeClis) -> None:
    fake_clis.queue("claude", stdout=claude_reply(result="Which title?"))
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    case = scenario(turns=["/plan Add add(a, b)", "Call it Probe."])
    assert run(work, source, case).passed
    second = fake_clis.calls("claude")[1]["argv"]
    assert second[:2] == ["-p", "Call it Probe."] and second[second.index("--resume") + 1] == "s-1"


@pytest.mark.parametrize(
    ("expect", "failure"),
    [
        ({"journal": ["plan.saved"]}, "journal has no plan.saved"),
        ({"absent": ["plan.created"]}, "journal has plan.created"),
        ({"plans": {"count": 2}}, "plans: 1, expected 2"),
        ({"plans": {"min": 2}}, "plans: 1, expected at least 2"),
        (
            {"plans": {"fields": {"mode": "grill"}}},
            r"plan [0-9a-f]{8}: mode is direct, expected grill",
        ),
        ({"tickets": {"min": 1}}, "tickets: 0, expected at least 1"),
        ({"memory": ["likes tea"]}, 'MEMORY.md lacks "likes tea"'),
        ({"reply": ["Nope"]}, 'the reply lacks "Nope"'),
    ],
)
def test_each_failed_expectation_is_named(
    work: Path, source: Path, fake_clis: FakeClis, expect: dict[str, Any], failure: str
) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    result = run(work, source, scenario(expect=expect))
    assert not result.passed and re.fullmatch(failure, result.failure), result.failure


def test_setup_saves_ids_for_later_steps(work: Path, source: Path, fake_clis: FakeClis) -> None:
    setup = [
        {
            "args": ["plan", "new", "--mode", "direct", "--title", "Seed"],
            "stdin": "Seed.",
            "save": "plan",
        },
        {
            "args": ["plan", "save", "{plan}"],
            "stdin": "## Goal\nShip it.\n## Lasting decisions\nnone\n",
        },
    ]
    fake_clis.queue("claude", stdout=claude_reply())
    case = scenario(
        setup=setup,
        turns=["/plan {plan}"],
        expect={"journal": ["plan.saved"], "plans": {"count": 1, "fields": {"id": "{plan}"}}},
    )
    result = run(work, source, case)
    assert result.passed, result.failure
    turn = fake_clis.calls("claude")[0]["argv"][1]
    assert re.fullmatch(r"/plan [0-9a-f]{8}", turn)


def test_baseline_runs_install_no_skills(work: Path, source: Path, fake_clis: FakeClis) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    assert run(work, source, scenario(), baseline=True).passed
    assert not (work / "repo" / ".claude" / "skills").exists()  # only the sandbox grant is there


def test_agy_conductors_may_run_kengash_and_read_only(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    # like claude's `Bash(kengash:*)`: no sandbox, whose read-only ~/.gemini stopped every
    # agy that kengash starts (the sign-in check, workers), and no blanket permission skip
    reply = json.dumps({"conversation_id": "c-1", "status": "SUCCESS", "response": "Planned."})
    fake_clis.queue("agy", stdout=reply, shell=PLAN_NEW)
    result = run(work, source, scenario(), agent="antigravity")
    assert result.passed, result.failure
    argv = fake_clis.calls("agy")[0]["argv"]
    assert "--sandbox" not in argv and "--dangerously-skip-permissions" not in argv
    allowed = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
    assert allowed == list(evals.AGY_ALLOW) and allowed[0] == "command(kengash)"
    assert not [rule for rule in allowed if rule.startswith(("command(rm", "command(find"))]
    assert (work / "repo/.agents/skills/kengash-plan/SKILL.md").is_file()


def test_a_hanging_turn_times_out(work: Path, source: Path, fake_clis: FakeClis) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), sleep=30)
    result = run(work, source, scenario(timeout_s=1))
    assert (result.passed, result.failure) == (False, "turn 1 timed out after 1 s")


def test_parse_turn_reads_each_agent() -> None:
    assert evals.parse_turn("claude", claude_reply()) == ("s-1", "Planned it.")
    agy = json.dumps({"conversation_id": "c-1", "response": "Done."})
    assert evals.parse_turn("antigravity", agy) == ("c-1", "Done.")
    codex = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Hi."}},
        )
    )
    assert evals.parse_turn("codex", codex) == ("t-1", "Hi.")
    assert evals.parse_turn("claude", "not json") == (None, "not json")


def test_settings_and_turns_get_the_agent_placeholders(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    case = scenario(settings="plan.reviewer: {cli}\n", turns=["/plan on {agent} {model}"])
    assert run(work, source, case).passed
    settings = (work / "home" / ".kengash" / "defaults" / "SETTINGS.md").read_text()
    assert settings == "plan.reviewer: claude/haiku\n"
    assert fake_clis.calls("claude")[0]["argv"][1] == "/plan on claude haiku"
    assert evals.agent_values("codex", None) == {
        "agent": "codex",
        "model": "",
        "cli": "codex",
        "kg": "$kengash-",
    }


def test_a_clean_expectation_names_changed_files(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=f"{PLAN_NEW}\necho x > notes.md")
    result = run(work, source, scenario(expect={"clean": True}))
    assert (result.passed, result.failure) == (False, "the repo has changes: notes.md")


# A stand-in server started as `kengash ui open` starts one: in a session of its own from
# the moment it runs, so the conductor's process group ending cannot take it down (a
# backgrounded process that calls setsid itself loses that race on slow starts, as on macOS),
# and recorded only once it is detached. Its streams go to /dev/null so the conductor's
# output closes when the conductor ends.
UI_STANDIN = (
    "import json, os, subprocess; "
    "quiet = subprocess.DEVNULL; "
    'home = os.environ["KENGASH_HOME"]; '
    'server = subprocess.Popen(["sleep", "60"], start_new_session=True, '
    "stdin=quiet, stdout=quiet, stderr=quiet); "
    'os.makedirs(home + "/runtime", exist_ok=True); '
    'record = {"pid": server.pid, "port": 1, "token": "t"}; '
    'json.dump(record, open(home + "/runtime/ui.json", "w")); '
    'open(home + "/../ui.pid", "w").write(str(server.pid))'
)
START_UI = f"'{sys.executable}' -c '{UI_STANDIN}'"


def test_a_ui_expectation_needs_a_running_server(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    fake_clis.queue("claude", stdout=claude_reply())
    result = run(work, source, scenario(expect={"ui": True}))
    assert (result.passed, result.failure) == (False, "the UI server is not running")


def test_a_ui_the_conductor_starts_is_stopped_after_the_run(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=START_UI)
    result = run(work, source, scenario(expect={"ui": True}))
    assert (result.passed, result.failure) == (True, "")
    record = work / "home" / ".kengash" / "runtime" / "ui.json"
    pid = int((work / "home" / "ui.pid").read_text())
    assert not record.exists() and not lifecycle.pid_alive(pid)
    (call,) = fake_clis.calls("claude")
    assert call["env"]["BROWSER"] == "true"  # `kengash ui open` opens no window in an eval


def test_agent_values_spell_each_cli() -> None:
    spelled = {
        agent: evals.agent_values(agent, None)["kg"] for agent in ("claude", "codex", "antigravity")
    }
    assert spelled == {"claude": "/kengash:", "codex": "$kengash-", "antigravity": "/kengash-"}


def test_claude_conductor_loads_the_plugin_dir(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    assert run(work, source, scenario(turns=["{kg}plan Add add(a, b)"])).passed
    argv = fake_clis.calls("claude")[0]["argv"]
    assert argv[1] == "/kengash:plan Add add(a, b)"
    assert argv[argv.index("--plugin-dir") + 1] == str(work / "repo/.claude/skills/kengash")


def test_agy_conductors_stream_so_a_denied_command_shows_in_the_transcript(tmp_path: Path) -> None:
    argv = evals.conductor_argv("antigravity", "/kengash-plan", model=None, session=None)
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    init = {"event": "init", "conversation_id": "c-1"}
    tool = {
        "event": "step_update",
        "step_update": {"step_type": "tool", "tool_name": "run_command", "state": "DONE"},
    }
    result = {"event": "result", "result": {"conversation_id": "c-1", "response": "Done."}}
    stream = "".join(json.dumps(event) + "\n" for event in (init, tool, result))
    assert evals.parse_turn("antigravity", stream) == ("c-1", "Done.")
    assert evals.parse_turn("antigravity", json.dumps(init) + "\n") == ("c-1", "")


def test_agy_runs_tell_the_conductor_its_shell_runs_kengash_only(
    work: Path, source: Path, fake_clis: FakeClis
) -> None:
    # headless agy ends its turn, replyless, on the first denied command (live 2026-11-07:
    # `ls`, then `find`); claude is told of a denial and goes on, and has no shell besides
    reply = json.dumps({"conversation_id": "c-1", "status": "SUCCESS", "response": "Planned."})
    fake_clis.queue("agy", stdout=reply, shell=PLAN_NEW)
    clean = scenario(expect={"journal": ["plan.created"], "clean": True})
    result = run(work, source, clean, agent="antigravity")
    assert result.passed, result.failure  # the rule file is the runner's: the repo is clean
    rule = (work / "repo" / "AGENTS.md").read_text(encoding="utf-8")
    assert "read_file" in rule and "kengash" in rule and "find" in rule


def test_claude_runs_get_no_agy_rule(work: Path, source: Path, fake_clis: FakeClis) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    assert run(work, source, scenario()).passed
    assert not (work / "repo" / "AGENTS.md").exists()


def test_a_reply_may_say_it_either_way(work: Path, source: Path, fake_clis: FakeClis) -> None:
    fake_clis.queue("claude", stdout=claude_reply(), shell=PLAN_NEW)
    expect = {"journal": ["plan.created"], "reply": ["Nope | Planned"]}
    result = run(work, source, scenario(expect=expect))
    assert result.passed, result.failure


# --- final review I7: a journal expectation may match fields, not only the event type ---


def _ended(paths: StorePaths, by: str) -> None:
    data = {"type": "step.end", "project": "app", "ticket": "7b55e0c1", "by": by, "loop": 2}
    journal.append(paths, Event.model_validate(data))


def test_a_journal_expectation_may_name_fields(store_paths: StorePaths) -> None:
    _ended(store_paths, "worker")
    wanted = Expect.model_validate(
        {"journal": ["step.end", {"type": "step.end", "by": "session", "loop": 2}]}
    )
    assert evals.check(wanted, store_paths, "app", {}, "") == (
        "journal has no step.end with by: session, loop: 2"
    )
    _ended(store_paths, "session")
    assert evals.check(wanted, store_paths, "app", {}, "") is None
    banned = Expect.model_validate({"absent": [{"type": "step.end", "by": "worker"}]})
    assert evals.check(banned, store_paths, "app", {}, "") == "journal has step.end with by: worker"
    filled = Expect.model_validate({"journal": [{"type": "step.end", "ticket": "{ticket}"}]})
    assert evals.check(filled, store_paths, "app", {"ticket": "7b55e0c1"}, "") is None


def test_a_field_match_needs_its_event_type(tmp_path: Path) -> None:
    text = SCENARIO.replace("journal: [plan.created]", "journal: [{by: session}]")
    with pytest.raises(UserError, match=r"typeless\.yaml: .*needs a type"):
        evals.load(write(tmp_path, "plan/typeless.yaml", text))


def test_the_solo_eval_proves_the_session_did_the_step() -> None:
    root = Path(__file__).parents[1] / "evals" / "loop"
    solo = evals.load(root / "solo.yaml")
    assert "ticket.session" not in solo.expect.journal  # a clean solo run never journals it
    assert {"type": "step.end", "by": "session"} in solo.expect.journal
    lead = evals.load(root / "lead.yaml")
    assert "covers the `kengash run` fallback" in " ".join(lead.notes.split())


# --- SP23 follow-up: a solo or lead loop eval proves the user's grant is enough ---


def test_a_grant_only_conductor_gets_no_kengash_rule_of_its_own(tmp_path: Path) -> None:
    argv = evals.conductor_argv(
        "claude",
        "/kengash:loop",
        model=None,
        session=None,
        worktrees=tmp_path / "worktrees",
        grant_only=True,
    )
    allowed = argv[argv.index("--allowedTools") + 1 :]
    assert allowed == ["Read", "Grep", "Glob"]


@pytest.mark.parametrize(
    ("skill", "mode", "broad"),
    [
        ("loop", "solo", False),
        ("loop", "lead", False),
        ("loop", "team", True),
        ("plan", "solo", True),
    ],
)
def test_only_solo_and_lead_loop_scenarios_run_on_the_grant_alone(
    work: Path, source: Path, fake_clis: FakeClis, skill: str, mode: str, broad: bool
) -> None:
    write(source, "loop/SKILL.md", "---\nname: loop\ndescription: Use when.\n---\nLoop.\n")
    fake_clis.queue("claude", stdout=claude_reply())
    case = scenario(skill=skill, settings=f"mode: {mode}\n", expect={"reply": ["Planned"]})
    run(work, source, case)
    (call,) = fake_clis.calls("claude")
    assert ("Bash(kengash:*)" in call["argv"]) is broad


def test_solo_and_lead_turns_name_no_reply_folder() -> None:
    root = Path(__file__).parent.parent / "evals" / "loop"
    for name in ("solo.yaml", "lead.yaml"):
        assert "reply_dir" not in (root / name).read_text(encoding="utf-8")
