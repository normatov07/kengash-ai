"""Lean pipeline: lead time, model checks, auto mode, one-session builds, escalation (SP22)."""

import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import test_sp19_landing as landing
import test_workflow
from conftest import SIMPLE_PLANNED, SIMPLE_SP22, Engine, FakeClis, write_settings
from test_ops_steps import QUOTA_RESET, REVIEW_FAIL, REVIEW_PASS
from test_workflow import fail as wf_fail
from test_workflow import progress as wf_progress
from test_workflow import settings as wf_settings
from typer.testing import CliRunner

import kengash_ai
from kengash_ai import journal, settings, workflow
from kengash_ai.adapters import base
from kengash_ai.adapters.claude import Claude
from kengash_ai.cli import _command_tree, app
from kengash_ai.model import Event, ProviderStatus, SessionRef, Settings, StepRequest, UserError
from kengash_ai.model.settings import SkillCaps
from kengash_ai.ops import (
    controls,
    hygiene,
    merging,
    notify,
    projects,
    prompts,
    providers,
    queue,
    skills,
    slots,
    stats,
    steps,
    views,
    waiting,
)
from kengash_ai.store import StorePaths, documents, runtime
from kengash_ai.store.seed import package_default
from kengash_ai.workflow import NEEDS_APPROVAL, PARKED, STALLED, Halt, Progress, Run

# --- §3.1 lead time and the quota counter ---


def event(kind: str, ticket: str, at: str, **extra: Any) -> Event:
    data = {"type": kind, "project": "app", "ticket": ticket, "ts": f"2026-11-09T{at}:00Z", **extra}
    return Event.model_validate(data)


def lead_events() -> list[Event]:
    """Ticket a: claimed 10:00, works 20 min, waits 60 at a gate, 30 for quota, works 10,
    merged 12:10. 130 min in all: work 30, gates 60, quota 30, other 10."""
    return [
        event("ticket.claimed", "a", "10:00"),
        event("step.start", "a", "10:00", step="implement"),
        event("step.end", "a", "10:20", step="implement", role="implementer", duration_s=1200),
        event("ticket.needs_approval", "a", "10:20", reason="loop cap: 4 of 4"),
        event("ticket.approved", "a", "11:20"),
        event("step.start", "a", "11:20", step="implement"),
        event("step.quota_wait", "a", "11:20", step="implement"),
        event("step.quota_resume", "a", "11:50", step="implement"),
        event("step.end", "a", "12:00", step="implement", role="implementer", duration_s=600),
        event("ticket.merged", "a", "12:10", loop=2),
    ]


def test_a_quota_wait_journals_its_resume(
    engine: Engine,
    fake_clis: FakeClis,
    store_paths: StorePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(steps, "sleep", lambda seconds: None)
    monkeypatch.setattr(steps, "utc_now", lambda: QUOTA_RESET - timedelta(seconds=30))
    write_settings(store_paths, "fallback_on_error: false\n")
    fake_clis.queue("claude", fixture="claude/usage_limit.json")
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    steps.run_job("7b55e0c1", steps=1)
    kinds = [e.type for e in journal.read(store_paths)]
    assert kinds.index("step.quota_resume") > kinds.index("step.quota_wait")


def test_lead_time_splits_work_gates_quota_and_other(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(lead_events()))
    found = stats.compute(store_paths, "app", 7)
    assert (found.lead.tickets, found.lead.median_min) == (1, 130)
    assert (found.lead.work_min, found.lead.gate_min, found.lead.quota_min) == (30, 60, 30)
    assert found.lead.shares == {"work": 23, "gates": 46, "quota": 23, "other": 8}


def test_a_wait_with_no_resume_is_not_quota(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    events = [
        event("ticket.claimed", "b", "10:00"),
        event("step.start", "b", "10:00", step="implement"),
        event("step.quota_wait", "b", "10:05", step="implement"),
    ]
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(events))
    found = stats.compute(store_paths, "app", 7)
    assert found.quota_minutes == 0
    assert found.lead.tickets == 0 and found.lead.shares["work"] == 0


def test_stats_prints_the_lead_line(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(lead_events()))
    monkeypatch.setattr(StorePaths, "default", staticmethod(lambda: store_paths))
    result = CliRunner().invoke(app, ["stats"])
    assert result.exit_code == 0, result.output
    expected = (
        "lead time: median 130 min per merged ticket; work 23%, gates 46%, quota 23%, other 8%"
    )
    assert expected in result.output


def test_lead_time_starts_at_the_claim_not_the_creation(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    events = [event("ticket.created", "a", "08:00"), *lead_events()]
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(events))
    assert stats.compute(store_paths, "app", 7).lead.median_min == 130


# --- §3.2 dead model names ---


def agy_status(models: list[str]) -> ProviderStatus:
    return ProviderStatus(
        name="antigravity", installed=True, signed_in=True, models=models, live_models=True
    )


def claude_status(version: str = "2.1.336 (Claude Code)") -> ProviderStatus:
    return ProviderStatus(
        name="claude", installed=True, signed_in=True, version=version, models=list(Claude.MODELS)
    )


def implementer(line: str) -> str:
    return f"agents:\n  implementer: {{on: true, cli: claude/sonnet, skill: implement, {line}}}\n"


def model_messages(store_paths: StorePaths, agy: list[str]) -> list[str]:
    found = hygiene.model_notes(
        store_paths, {"antigravity": agy_status(agy), "claude": claude_status()}
    )
    return [note.message for note in found]


def test_doctor_names_a_model_the_cli_does_not_list(
    store_paths: StorePaths, registered_repo: Path
) -> None:
    write_settings(store_paths, implementer("fallback: [antigravity/claude-opus-4-6-thinking]"))
    (message,) = model_messages(store_paths, ["gemini-4-hydrogen-high"])
    assert "implementer fallback antigravity/claude-opus-4-6-thinking" in message
    assert "gemini-4-hydrogen-high" in message


def test_an_empty_live_list_proves_nothing(store_paths: StorePaths, registered_repo: Path) -> None:
    write_settings(store_paths, implementer("fallback: [antigravity/claude-opus-4-6-thinking]"))
    assert model_messages(store_paths, []) == []


@pytest.mark.parametrize(
    ("cli", "dead"),
    [
        ("claude/opus", False),
        ("claude/claude-opus-5-5", False),
        ("claude/opus[1m]", False),
        ("claude/opusplan", False),
        ("claude/opus-4-6-thinking", True),
    ],
)
def test_claude_takes_aliases_and_full_ids(
    store_paths: StorePaths, registered_repo: Path, cli: str, dead: bool
) -> None:
    write_settings(store_paths, implementer(f'fallback: ["{cli}"]'))
    assert settings.load(store_paths, None).agents["implementer"].fallback == [cli]
    assert bool(model_messages(store_paths, ["gemini-4-hydrogen-high"])) is dead


def test_escalate_and_by_importance_are_checked(
    store_paths: StorePaths, registered_repo: Path
) -> None:
    line = "escalate: [claude/opus-9], by_importance: {critical: antigravity/gone-model}"
    write_settings(store_paths, implementer(line))
    found = model_messages(store_paths, ["gemini-4-hydrogen-high"])
    assert any("implementer escalate claude/opus-9" in m for m in found)
    assert any("implementer by_importance.critical antigravity/gone-model" in m for m in found)


def test_classify_knows_an_agy_model_error() -> None:
    text = 'invalid model selection (--model "x"): model x is not recognized as a known model'
    assert base.classify(text) == "model"


def test_an_unknown_model_falls_back(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    write_settings(
        store_paths,
        "agents:\n"
        "  planner: {on: true, cli: claude/opus, skill: plan, fallback: [claude/sonnet]}\n",
    )
    fake_clis.queue("claude", fixture="claude/unknown_model.json")
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    end = steps.run_job("7b55e0c1", steps=1)
    assert end.status != "in_process/failed"
    argv = fake_clis.calls("claude")[-1]["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet"


# --- §3.3 claude editing steps in auto mode ---


def request(tmp_path: Path, **fields: Any) -> StepRequest:
    base_fields: dict[str, Any] = {
        "role": "implementer",
        "cwd": tmp_path,
        "prompt": "p",
        "output": "work",
        "profile": "edit_worktree",
        "timeout_s": 60,
        "log": tmp_path / "log",
    }
    return StepRequest(**{**base_fields, **fields})


def test_editing_steps_use_auto_mode(tmp_path: Path) -> None:
    argv = Claude().command(request(tmp_path, permission="auto", test_cmd="uv run pytest"))
    assert argv[argv.index("--permission-mode") + 1] == "auto" and "acceptEdits" not in argv
    environment = json.loads(argv[argv.index("--settings") + 1])["autoMode"]["environment"]
    assert environment[0] == "$defaults" and str(tmp_path) in environment[1]
    assert "Bash(uv run pytest:*)" in argv and argv[-1] == "Bash(uv run pytest:*)"


def test_allowlist_keeps_accept_edits(tmp_path: Path) -> None:
    argv = Claude().command(request(tmp_path, permission="allowlist"))
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits" and "--settings" not in argv


def test_read_only_ignores_permission(tmp_path: Path) -> None:
    argv = Claude().command(request(tmp_path, profile="read_only", permission="auto"))
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"


def test_bypass_still_wins(tmp_path: Path) -> None:
    argv = Claude().command(request(tmp_path, permission="auto", bypass=True))
    assert argv[-1] == "--dangerously-skip-permissions" and "--permission-mode" not in argv


def test_a_worker_asks_for_auto_mode_by_default(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    write_settings(
        store_paths,
        "agents:\n  implementer: {on: true, cli: claude/sonnet, skill: implement}\n"
        "workflows:\n"
        "  simple: {steps: [implement, review_code], on_fail: {review_code: implement}}\n",
    )
    ticket = engine.ticket()
    ticket.meta.step, ticket.meta.status = "implement", "in_process/under_implementation"
    documents.save_ticket(store_paths.project("payments-api"), ticket)
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    steps.run_job("7b55e0c1", steps=1)
    argv = fake_clis.calls("claude")[0]["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "auto"


@pytest.mark.parametrize(
    ("version", "noted"), [("2.1.200 (Claude Code)", True), ("2.1.336", False)]
)
def test_doctor_warns_when_claude_is_too_old_for_auto_mode(version: str, noted: bool) -> None:
    status = claude_status(version)
    assert (hygiene.auto_mode_note(status, "auto") is not None) is noted
    assert hygiene.auto_mode_note(status, "allowlist") is None


# --- §3.4 one-session builds ---

OLD_STANDARD = (
    "  standard: {steps: [plan, review_plan, implement, run_tests, review_code],\n"
    "             on_fail: {review_plan: plan, review_code: implement, run_tests: implement}}\n"
)
OLD_SIMPLE = (
    "  simple:   {steps: [plan, implement, review_code], on_fail: {review_code: implement}}\n"
)
CRITICAL = (
    "  critical: {steps: [plan, review_plan, implement, review_code, security],\n"
    "             on_fail: {review_plan: plan, review_code: implement, security: implement}}\n"
)
HOTFIX = "  hotfix:   {steps: [plan, implement], on_fail: {}}\n"


def test_seeded_workflows_build_in_one_session(
    store_paths: StorePaths, registered_repo: Path
) -> None:
    flows = settings.load(store_paths, None).workflows
    assert flows["simple"].steps == ["implement", "review_code"]
    assert flows["standard"].steps == ["implement", "review_code"]
    assert flows["critical"].steps == [
        "plan",
        "review_plan",
        "implement",
        "review_code",
        "security",
    ]


def implement_prompt(ticket: Any, handoff: str) -> str:
    sections = {"Scope": "Rotate keys.", "Acceptance": "- [ ] rotates", "Handoff": handoff}
    return prompts.new_prompt(
        ticket.meta, sections, "Goal", role="implementer", step="implement", diff_stat=""
    )


def test_an_implementer_with_no_plan_plans_first(make_ticket: Any) -> None:
    assert prompts.PLAN_FIRST in implement_prompt(make_ticket(), "")


def test_an_implementer_with_a_plan_just_builds(make_ticket: Any) -> None:
    assert prompts.PLAN_FIRST not in implement_prompt(make_ticket(), "Files: a.py: rotate")


def test_the_handoff_keeps_forty_lines() -> None:
    text = "\n".join(f"line {n}" for n in range(50))
    assert len(prompts.handoff_text(text).splitlines()) == 40


def test_role_skills_fit_the_new_caps() -> None:
    caps = SkillCaps()
    assert (caps.max_lines, caps.max_words) == (150, 1200)
    assert not skills.lint([skills.roles_dir()], commands=_command_tree(), caps=caps)


def test_doctor_fix_drops_seeded_plan_steps_only(
    store_paths: StorePaths, registered_repo: Path
) -> None:
    write_settings(store_paths, "workflows:\n" + OLD_SIMPLE + OLD_STANDARD + CRITICAL + HOTFIX)
    assert {"workflows.simple", "workflows.standard"} <= set(
        hygiene.old_defaults(store_paths, None)
    )
    hygiene.fix_old_defaults(store_paths, None)
    flows = settings.scope_layer(store_paths, None)["workflows"]
    assert flows["simple"] == {
        "steps": ["implement", "review_code"],
        "on_fail": {"review_code": "implement"},
    }
    assert flows["standard"] == {
        "steps": ["implement", "run_tests", "review_code"],
        "on_fail": {"review_code": "implement", "run_tests": "implement"},
    }
    assert flows["critical"]["steps"] == [
        "plan",
        "review_plan",
        "implement",
        "review_code",
        "security",
    ]
    assert flows["hotfix"] == {"steps": ["plan", "implement"], "on_fail": {}}


def test_doctor_fix_updates_only_the_old_skill_caps(
    store_paths: StorePaths, registered_repo: Path
) -> None:
    write_settings(store_paths, "skill.max_lines: 80\nskill.max_words: 600\n")
    hygiene.fix_old_defaults(store_paths, None)
    own = settings.scope_layer(store_paths, None)
    assert own["skill"]["max_lines"] == 150 and own["skill"]["max_words"] == 600


# --- §3.5 escalate once, then park ---


def at_cap(**fields: Any) -> Progress:
    return wf_progress(**({"loop": 4} | fields))


def test_the_cap_escalates_once_in_a_fresh_session() -> None:
    routed = workflow.after(wf_settings(loop_at_cap="escalate"), at_cap(), wf_fail("f1"))
    assert routed.decision == Run("implement", 5, fresh=True)
    now = routed.progress
    assert (now.escalated, now.loop_max, now.step) == (True, 4 + Settings().loop_grant, "implement")
    assert now.streaks["review_code"] == {}


def test_the_second_cap_parks() -> None:
    routed = workflow.after(
        wf_settings(loop_at_cap="escalate"), at_cap(escalated=True), wf_fail("f1")
    )
    reason = "parked after escalation: loop cap: 4 of 4"
    assert routed.decision == Halt(PARKED, reason, "loop_cap")
    assert routed.progress.step == "implement"  # an approval goes on from the fix


def test_a_stall_escalates() -> None:
    seen = wf_progress(streaks={"review_code": {"a1": 1}})
    routed = workflow.after(wf_settings(loop_at_cap="escalate"), seen, wf_fail("a1"))
    assert routed.decision == Run("implement", 2, fresh=True)
    assert routed.progress.streaks["review_code"] == {} and routed.progress.escalated


def test_plan_review_out_of_rounds_escalates() -> None:
    rounds = wf_progress("review_plan", plan_rounds=1)
    routed = workflow.after(
        wf_settings(loop_at_cap="escalate", plan={"review_max": 2}), rounds, wf_fail("p1")
    )
    assert routed.decision == Run("plan", 2, fresh=True)
    assert routed.progress.plan_rounds == 0


def test_ask_is_unchanged() -> None:
    ask = wf_settings(loop_at_cap="ask")
    capped = workflow.after(ask, at_cap(), wf_fail("f1"))
    assert capped.decision == Halt(NEEDS_APPROVAL, "loop cap: 4 of 4", "loop_cap")
    seen = wf_progress(streaks={"review_code": {"a1": 1}})
    stalled = workflow.after(ask, seen, wf_fail("a1"))
    assert stalled.decision == Halt(STALLED, "same finding failed 2 loops in a row: a1")
    auto = workflow.after(wf_settings(loop_at_cap="ask", loop_start="auto"), seen, wf_fail("a1"))
    reason = "loop cap: same finding failed 2 loops in a row: a1"
    assert auto.decision == Halt(NEEDS_APPROVAL, reason, "loop_cap")


def test_park_parks_at_once() -> None:
    park = wf_settings(loop_at_cap="park")
    capped = workflow.after(park, at_cap(), wf_fail("f1"))
    assert capped.decision == Halt(PARKED, "loop cap: 4 of 4", "loop_cap")
    seen = wf_progress(streaks={"review_code": {"a1": 1}})
    stalled = workflow.after(park, seen, wf_fail("a1"))
    assert stalled.decision == Halt(PARKED, "same finding failed 2 loops in a row: a1", "loop_cap")


@pytest.mark.parametrize(("legacy", "mode"), [(False, "park"), (True, "escalate")])
def test_legacy_loop_ask_at_cap(legacy: bool, mode: str) -> None:
    assert Settings().loop_at_cap == "escalate"
    assert Settings.model_validate({"loop_ask_at_cap": legacy}).loop_at_cap == mode
    both = {"loop_ask_at_cap": legacy, "loop_at_cap": "ask"}
    assert Settings.model_validate(both).loop_at_cap == "ask"


def test_an_escalated_step_starts_a_fresh_session(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    doc = engine.ticket()
    doc.meta.loop_max = 1
    documents.save_ticket(store_paths.project("payments-api"), doc)
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    fake_clis.queue("codex", fixture="codex/work_resume.jsonl", edits={"retry.py": "retries = 3\n"})
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    fake_clis.queue("codex", fixture="codex/work_resume.jsonl", edits={"retry.py": "retries = 4\n"})
    steps.run_job("7b55e0c1", steps=4)
    again = fake_clis.calls("codex")[1]["argv"]
    assert "resume" not in again
    escalated = [e for e in journal.read(store_paths) if e.type == "ticket.escalated"]
    assert [(e.model_extra or {}).get("step") for e in escalated] == ["implement"]
    meta = engine.ticket().meta
    assert (meta.loop, meta.loop_max) == (2, 1 + Settings().loop_grant)


def test_a_ticket_parked_at_the_cap_frees_independent_work(
    store_paths: StorePaths, registered_repo: Path, make_ticket: Any
) -> None:
    project = store_paths.project("payments-api")
    parked = make_ticket(status="in_queue/parked", step="implement", touches=["a/x.py"])
    behind = make_ticket(
        "a0000001", status="in_queue/blocked", depends_on=["7b55e0c1"], touches=["b/y.py"]
    )
    free = make_ticket("a0000002", touches=["a/x.py"])
    for doc in (parked, behind, free):
        documents.save_ticket(project, doc)
    found = queue.compute(store_paths, "payments-api")
    assert [item.id for item in found.runnable] == ["a0000002"]


def test_approve_restarts_a_ticket_parked_at_the_cap(
    engine: Engine, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []
    monkeypatch.setattr(
        controls, "_start_worker", lambda paths, slug, ticket, steps: started.append(ticket.id)
    )
    doc = engine.ticket()
    doc.meta.status, doc.meta.step, doc.meta.loop, doc.meta.loop_max = (
        "in_queue/parked",
        "implement",
        6,
        6,
    )
    documents.save_ticket(store_paths.project("payments-api"), doc)
    state = engine.state()
    state.approval = "loop_cap"
    runtime.save_ticket_state(store_paths, "7b55e0c1", state)
    controls.approve_ticket("7b55e0c1", loops=2, tokens=None, project=None, by="user")
    meta = engine.ticket().meta
    assert meta.loop_max == 8 and meta.status != "in_queue/parked" and started == ["7b55e0c1"]


def test_a_park_at_the_cap_notifies() -> None:
    event = Event.model_validate(
        {
            "type": "ticket.parked",
            "project": "app",
            "ticket": "7b55e0c1",
            "ts": "2026-12-04T10:00:00Z",
            "reason": "parked after escalation: loop cap: 6 of 6",
        }
    )
    argv = notify.argv(event, platform="linux", which=lambda name: f"/usr/bin/{name}")
    assert argv is not None and "kengash approve 7b55e0c1 --loops 2" in argv[-1]


# --- §3.6 skills rewritten from the review evidence ---

ROLES = Path(kengash_ai.__file__).parent / "roles"
SKILLS = Path(__file__).parents[1] / "skills"


def role(name: str) -> str:
    return (ROLES / name / "SKILL.md").read_text(encoding="utf-8")


def test_the_implementer_handoff_has_its_slots() -> None:
    text = role("implement")
    block = text[text.index("```\nPlan:") :]
    slots = ["Plan:", "Changed:", "Callers:", "Checked:", "Left:"]
    assert [block.index(slot) for slot in slots] == sorted(block.index(slot) for slot in slots)
    assert "at most 40 lines" in text
    assert "authority" in text.lower()


def test_the_planner_handoff_has_its_slots() -> None:
    text = role("plan")
    slots = ["Authority:", "Files:", "Interfaces:", "Callers:", "Tests:", "Risks:"]
    found = [text.index(slot) for slot in slots]
    assert found == sorted(found)
    assert "`new`" in text


def test_reviewers_verify_findings_and_read_repo_rules() -> None:
    code = role("review-code")
    assert "AGENTS.md" in code and "CLAUDE.md" in code
    assert "open" in code.lower() and "line" in code
    assert "pre-existing" in code.lower()
    plan = role("review-plan")
    assert "by construction" in plan and "`new`" in plan and "caller" in plan.lower()


def test_skills_soften_emphasis() -> None:
    paths = [*ROLES.glob("*/SKILL.md"), *SKILLS.glob("*/SKILL.md")]
    assert len(paths) >= 10
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(CRITICAL|MUST|NEVER EVER|ALWAYS)\b", text), path


def test_grill_and_ticket_carry_the_new_rules() -> None:
    grill = (SKILLS / "grill" / "SKILL.md").read_text(encoding="utf-8")
    assert '"yes"' in grill
    ticket = (SKILLS / "ticket" / "SKILL.md").read_text(encoding="utf-8")
    assert "prefactor" in ticket.lower()


@pytest.mark.parametrize(("legacy", "mode"), [("false", "park"), ("true", "escalate")])
def test_doctor_fix_moves_loop_ask_at_cap(
    store_paths: StorePaths, registered_repo: Path, legacy: str, mode: str
) -> None:
    write_settings(store_paths, f"loop_ask_at_cap: {legacy}\n", slugs=(None,))
    assert "loop_ask_at_cap" in hygiene.old_defaults(store_paths, None)
    assert settings.load(store_paths, None).loop_at_cap == mode  # read the same before the fix
    hygiene.fix_old_defaults(store_paths, None)
    own = settings.scope_layer(store_paths, None)
    assert own == {"loop_at_cap": mode}
    assert settings.load(store_paths, None).loop_at_cap == mode


# --- final review fixes ---


def test_work_is_the_step_span_not_the_last_call(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    events = [
        event("ticket.claimed", "a", "10:00"),
        event("step.start", "a", "10:00", step="implement"),
        # a fix turn replaced the step's result: duration_s is the last call's 5 minutes
        event("step.end", "a", "10:20", step="implement", role="implementer", duration_s=300),
        event("ticket.merged", "a", "10:20", loop=1),
    ]
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(events))
    assert stats.compute(store_paths, "app", 7).lead.work_min == 20


def test_a_dead_workers_wait_is_closed_by_the_next_start(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    events = [
        event("ticket.claimed", "a", "10:00"),
        event("step.start", "a", "10:00", step="implement"),
        event("step.quota_wait", "a", "10:05", step="implement"),  # the worker died here
        event("step.start", "a", "14:00", step="implement"),
        event("step.quota_resume", "a", "14:01", step="implement"),  # an old slot-wait line
        event("step.end", "a", "14:10", step="implement", role="implementer", duration_s=600),
        event("ticket.merged", "a", "14:10", loop=1),
    ]
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(events))
    found = stats.compute(store_paths, "app", 7)
    assert (found.quota_minutes, found.lead.quota_min) == (0, 0)


def test_a_slot_wait_journals_no_quota_resume(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries = iter([False, True])
    real = slots.acquire
    monkeypatch.setattr(
        slots, "acquire", lambda paths, entry: next(tries, True) and real(paths, entry)
    )
    monkeypatch.setattr(steps, "sleep", lambda seconds: None)
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    steps.run_job("7b55e0c1", steps=1)
    assert "step.quota_resume" not in [e.type for e in journal.read(store_paths)]


def test_stats_json_carries_the_shares(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(lead_events()))
    monkeypatch.setattr(StorePaths, "default", staticmethod(lambda: store_paths))
    result = CliRunner().invoke(app, ["stats", "--json"])
    lead = json.loads(result.output)["lead"]
    assert lead["shares"] == {"work": 23, "gates": 46, "quota": 23, "other": 8}


def capped_conflict(engine: Engine, *, escalated: bool) -> None:
    landing.set_values(engine, merge__conflict_turns=0)
    doc = engine.ticket()
    doc.meta.loop = doc.meta.loop_max
    doc.meta.sessions["implementer"] = SessionRef(provider="codex", model="default", id="s-1")
    documents.save_ticket(engine.paths.project(engine.slug), doc)
    state = engine.state()
    state.escalated = escalated
    runtime.save_ticket_state(engine.paths, "7b55e0c1", state)
    landing.conflict(engine)


def test_a_merge_send_back_at_the_cap_escalates(engine: Engine, store_paths: StorePaths) -> None:
    capped_conflict(engine, escalated=False)
    with pytest.raises(UserError, match="sent back to implement in a fresh session"):
        merging.merge_ticket("7b55e0c1", project=None, by="user")
    meta = engine.ticket().meta
    assert (meta.status, meta.step, meta.loop) == ("in_queue/ready", "implement", 4)
    assert meta.loop_max == 3 + Settings().loop_grant and "implementer" not in meta.sessions
    assert engine.state().escalated
    assert "ticket.escalated" in [e.type for e in journal.read(store_paths)]


def test_a_second_merge_send_back_at_the_cap_parks(engine: Engine, store_paths: StorePaths) -> None:
    capped_conflict(engine, escalated=True)
    with pytest.raises(UserError, match="parked after escalation"):
        merging.merge_ticket("7b55e0c1", project=None, by="user")
    assert engine.ticket().meta.status == "in_queue/parked"
    assert engine.state().approval == "loop_cap"
    assert "ticket.parked" in [e.type for e in journal.read(store_paths)]


def test_auto_mode_keeps_history_changing_git_out_of_routine(tmp_path: Path) -> None:
    argv = Claude().command(request(tmp_path, permission="auto"))
    told = json.loads(argv[argv.index("--settings") + 1])["autoMode"]["environment"][1]
    routine, _, not_routine = told.partition("Not routine")
    assert "merges another branch into the current one" in routine
    for risky in ("switching branches", "reset", "rebase", "stash", "push"):
        assert risky in not_routine, risky


def test_a_ticket_left_at_a_dropped_plan_step_starts_at_the_first_step() -> None:
    one_session = {"steps": ["implement", "review_code"], "on_fail": {"review_code": "implement"}}
    flows = {**test_workflow.WORKFLOWS, "standard": one_session}
    resolved = wf_settings(workflows=flows)
    routed = workflow.before(resolved, wf_progress("review_plan", loop=2))
    assert routed.decision == Run("implement", 2)
    gone = workflow.before(resolved, wf_progress("perf_review", loop=2))
    assert gone.decision == Halt(workflow.FAILED, "workflow standard has no step perf_review")


def test_doctor_says_what_fix_drops_from_a_workflow(
    store_paths: StorePaths, registered_repo: Path
) -> None:
    write_settings(store_paths, "workflows:\n" + OLD_SIMPLE, slugs=(None,))
    messages = [note.message for note in hygiene.checks(store_paths, fix=False)]
    expected = (
        "defaults: workflow simple still plans in its own step; "
        "run: kengash doctor --fix (drops plan and review_plan; the implementer plans)"
    )
    assert expected in messages


def test_wait_reports_a_ticket_parked_at_its_cap(engine: Engine) -> None:
    waiting.wait(None, timeout=1)  # the conductor's cursor starts here
    capped_conflict(engine, escalated=True)
    with pytest.raises(UserError):
        merging.merge_ticket("7b55e0c1", project=None, by="user")
    found = waiting.wait(None, timeout=1)
    assert [(e.id, e.status) for e in found.events] == [("7b55e0c1", "in_queue/parked")]


def test_every_loop_reports_parked_tickets() -> None:
    events = (Path(__file__).parents[1] / "skills/loop/references/events.md").read_text(
        encoding="utf-8"
    )
    sections = dict(part.split("\n", 1) for part in events.split("\n## ")[1:])
    assert "in_queue/parked" in sections["When the loop ends"]
    assert "`parked`" in sections["Otherwise"]  # an interactive loop is told at once


def test_parked_and_escalated_show_on_the_timeline(
    registered_repo: Path, store_paths: StorePaths, make_ticket: Any
) -> None:
    project = store_paths.project("payments-api")
    documents.save_ticket(project, make_ticket("ccccccc2", status="in_queue/parked"))
    for kind, reason in (
        ("ticket.escalated", "review failed"),
        ("ticket.parked", "parked after escalation: loop cap: 6 of 6"),
    ):
        event = {"type": kind, "project": "payments-api", "ticket": "ccccccc2", "reason": reason}
        journal.append(store_paths, Event.model_validate(event))
    found = views.ticket_view(store_paths, "ccccccc2", project="payments-api")
    assert [(row.kind, row.note) for row in found.timeline] == [
        ("ticket.escalated", "review failed"),
        ("ticket.parked", "parked after escalation: loop cap: 6 of 6"),
    ]


def test_stats_count_a_park_as_a_gate(
    monkeypatch: pytest.MonkeyPatch, store_paths: StorePaths
) -> None:
    events = [event("ticket.parked", "a", "10:00", reason="parked after escalation: loop cap")]
    monkeypatch.setattr(journal, "read", lambda paths, since: iter(events))
    assert stats.compute(store_paths, "app", 7).gates == {"parked": 1}


def test_the_ticket_screen_grants_loops_to_a_parked_ticket() -> None:
    ticket = (Path(__file__).parents[1] / "src/kengash_ai/ui/static/views/ticket.js").read_text()
    assert 'meta.status === "in_queue/parked" && data.parked_at_cap' in ticket


def test_only_a_ticket_parked_at_its_cap_is_offered_loops(engine: Engine) -> None:
    doc = engine.ticket()
    doc.meta.status = "in_queue/parked"
    documents.save_ticket(engine.paths.project(engine.slug), doc)
    assert not views.ticket_view(engine.paths, "7b55e0c1", project=engine.slug).parked_at_cap
    state = engine.state()
    state.approval = "loop_cap"
    runtime.save_ticket_state(engine.paths, "7b55e0c1", state)
    assert views.ticket_view(engine.paths, "7b55e0c1", project=engine.slug).parked_at_cap


def test_the_shipped_seed_builds_a_simple_ticket_in_one_session(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "package_default", package_default)  # undo keep_planner
    for own in [store_paths.defaults / "SETTINGS.md", *store_paths.projects.glob("*/SETTINGS.md")]:
        text = own.read_text(encoding="utf-8").replace(SIMPLE_PLANNED, SIMPLE_SP22)
        own.write_text(text, encoding="utf-8")
    resolved = settings.load(store_paths, "payments-api")
    assert workflow.first_step(resolved, "simple", hitl=False) == "implement"
    doc = engine.ticket()
    doc.meta.status, doc.meta.step = "in_process/under_implementation", "implement"
    documents.save_ticket(store_paths.project("payments-api"), doc)
    fake_clis.queue("codex", fixture="codex/work_resume.jsonl", edits={"retry.py": "retries = 3\n"})
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_PASS))
    steps.run_job("7b55e0c1", steps=2)
    assert engine.ticket().meta.status == "in_process/awaiting_merge"
    assert prompts.PLAN_FIRST[:40] in json.dumps(fake_clis.calls("codex")[0])
    assert len(fake_clis.calls("claude")) == 1  # the code reviewer; no planner ran


# --- review minors: coverage the final review asked for ---


def test_doctor_names_an_old_claude_and_both_ways_out(
    registered_repo: Path, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = providers._detect
    monkeypatch.setattr(
        providers,
        "_detect",
        lambda paths, name: (
            claude_status("2.1.200 (Claude Code)") if name == "claude" else real(paths, name)
        ),
    )
    report = projects.doctor(paths=store_paths)
    expected = (
        "Claude Code 2.1.200 is older than 2.1.283, which auto mode needs: install a newer "
        "Claude Code, or switch providers.claude.permission to allowlist"
    )
    assert expected in [problem.message for problem in report.problems]


def test_doctor_reports_a_dead_fallback_model(
    registered_repo: Path, store_paths: StorePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = providers._detect
    monkeypatch.setattr(
        providers,
        "_detect",
        lambda paths, name: (
            agy_status(["gemini-4-hydrogen"]) if name == "antigravity" else real(paths, name)
        ),
    )
    write_settings(store_paths, implementer("fallback: [antigravity/gemini-3.8-flash-high]"))
    report = projects.doctor(paths=store_paths)
    assert any("gemini-3.8-flash-high" in problem.message for problem in report.problems)


def test_a_worker_parks_an_escalated_ticket_at_its_cap(
    engine: Engine, fake_clis: FakeClis, store_paths: StorePaths
) -> None:
    doc = engine.ticket()
    doc.meta.loop_max = 1
    documents.save_ticket(store_paths.project("payments-api"), doc)
    state = engine.state()
    state.escalated = True  # its one fresh retry is spent
    runtime.save_ticket_state(store_paths, "7b55e0c1", state)
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    fake_clis.queue("codex", fixture="codex/work_resume.jsonl", edits={"retry.py": "retries = 3\n"})
    fake_clis.queue("claude", stdout=fake_clis.claude_output(REVIEW_FAIL))
    steps.run_job("7b55e0c1", steps=4)
    assert engine.ticket().meta.status == "in_queue/parked"
    assert engine.state().approval == "loop_cap"
    assert "ticket.parked" in [e.type for e in journal.read(store_paths)]
    assert slots.occupied(store_paths) == []  # its slot is free for other tickets
    assert len(fake_clis.calls("codex")) == 1  # no further implement turn after the park
