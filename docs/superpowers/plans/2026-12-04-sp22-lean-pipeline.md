# SP22 Lean Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut ticket lead time by removing the waits the journal measured: human gates at caps, permission denials, dead model names, and per-ticket double planning. Make `kengash stats` show where lead time goes, and rewrite the skills against the defects reviewers kept finding.

**Architecture:** All changes sit inside existing units: `ops.stats` and `ops.steps` (measurement), `adapters` and `ops.hygiene` (models, permissions), the seeded `SETTINGS.md`, `ops.prompts` and the `implement` role skill (one-session build), and `workflow` with `ops.steps` and `ops.controls` (escalate, then park). No new module, no new dependency, no daemon.

**Tech Stack:** Python 3.12–3.14, Typer, Pydantic v2, pytest with the fake CLIs in `tests/fakes/`, uv, import-linter.

**Spec:** `docs/superpowers/specs/2026-12-04-sp22-lean-pipeline-design.md`

## Global Constraints

- The main spec `docs/superpowers/specs/2026-10-22-kengash-design.md` is the contract: Task 1 changes it before any code changes a contract (AGENTS.md hard rule 1).
- A change to `src/kengash_ai/<module>` updates `docs/modules/<module>/README.md` in the same commit (hard rule 2; `make docs` enforces it).
- Only `kengash` writes store files; `doctor --fix` edits settings through `configure.save_settings`, which keeps comments.
- Providers run only through their official binaries; never `claude --bare`; worker environments still strip API-key variables.
- No always-on daemon (hard rule 7).
- AGENTS.md ≤ 100 lines; files under `docs/` ≤ 150 lines (specs and plans exempt).
- New values from the spec: handoff cap **40** lines; `skill.max_lines` **150**, `skill.max_words` **1200**; seeded workflows `simple: [implement, review_code]`, `standard: [implement, review_code]`, `critical: [plan, review_plan, implement, review_code, security]`; `providers.claude.permission: auto`; `loop_at_cap: escalate`; Claude Code auto mode minimum **2.1.283**.
- Every new test goes in `tests/test_sp22_lean.py` unless a task names another file. `make check` stays green after every task.

## Review Focus

1. **A user's own workflows under `doctor --fix`.** Only `simple` and `standard` workflows whose steps begin with the old seeded `plan` (and `review_plan`) lose those steps. A custom step, a `hotfix` workflow and `critical` are untouched. Test in Task 5.
2. **agy not signed in.** `agy models` returns an empty list, so a model check would wrongly call every agy model dead. An empty live list is reported as nothing. Test in Task 3.
3. **Claude Code older than auto mode.** Doctor names the version and the two ways out, instead of letting workers fail on an unknown `--permission-mode auto`. Test in Task 4.
4. **A ticket parked after escalation must not hold others.** Its path claims and slot are released, so an independent ticket is still runnable. Test in Task 6.
5. **A quota wait whose worker died.** There is a `step.quota_wait` with no `step.quota_resume`. `stats` neither crashes nor counts those minutes as quota. Test in Task 2.

---

### Task 1: Contract update (spec first)

**Files:**
- Create: `docs/superpowers/specs/2026-12-04-sp22-lean-pipeline-design.md` (already drafted), this plan
- Modify: `docs/superpowers/specs/2026-10-22-kengash-design.md` §4.4 (line 207 and table line 230: Handoff "at most 40 lines"), §4.6 seed block (skill caps 150/1200, the three workflows, `loop_at_cap: escalate` replacing `loop_ask_at_cap`, `providers.claude.permission: auto`), §5 (cap behaviour: escalate once, then park), §7.2 claude row (editing steps: `--permission-mode auto` with inline `autoMode.environment`; `allowlist` keeps `acceptEdits`), §8.3 line 479 ("At most 150 lines and 1,200 words; installed skills aim for 200 words")
- Modify: `docs/conventions/skills.md:23-24` (80 → 150, 400 → 1200)

- [ ] **Step 1: Edit the main spec sections above.** Each edit names SP22 in parentheses, as earlier SPs did.
- [ ] **Step 2: Run `make docs`.** Expected: exit 0.
- [ ] **Step 3: Commit**

```bash
git add docs/superpowers/specs/2026-12-04-sp22-lean-pipeline-design.md docs/superpowers/plans/2026-12-04-sp22-lean-pipeline.md docs/superpowers/specs/2026-10-22-kengash-design.md docs/conventions/skills.md
git commit -m "docs(sp22): lean pipeline spec, plan and contract changes"
```

### Task 2: Lead time in `stats`, and the missing quota resume

**Files:**
- Modify: `src/kengash_ai/ops/steps.py:608-622` (`_wait_quota`)
- Modify: `src/kengash_ai/ops/stats.py`
- Modify: `src/kengash_ai/cli.py:759-` (`show_stats`)
- Modify: `docs/modules/ops/README.md`, `docs/modules/cli/README.md`
- Test: `tests/test_sp22_lean.py`

**Interfaces:**
- Produces: the journal event `step.quota_resume` with field `step`, written after the sleep and before the status goes back.
- Produces: in `ops/stats.py`, `@dataclass class LeadTime: tickets: int = 0; median_min: int = 0; work_min: int = 0; gate_min: int = 0; quota_min: int = 0; other_min: int = 0`, with `def shares(self) -> dict[str, int]` returning keys `work`, `gates`, `quota`, `other` (each `round(100 * part / total)`, all 0 when total is 0). Also `Stats.lead: LeadTime` and `def _lead(events: list[Event]) -> LeadTime`.
- Produces: the CLI line `lead time: median <m> min per merged ticket; work <a>%, gates <b>%, quota <c>%, other <d>%`, printed after the `tickets:` line and only when `lead.tickets > 0`. `--json` adds `"lead": {...}`, which is `asdict(LeadTime)` plus `"shares"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_quota_wait_journals_its_resume(engine, fake_clis, store_paths, monkeypatch):
    monkeypatch.setattr(steps, "sleep", lambda s: None)
    monkeypatch.setattr(steps, "utc_now", lambda: QUOTA_RESET - timedelta(seconds=30))
    write_settings(store_paths, "fallback_on_error: false\n")
    fake_clis.queue("claude", fixture="claude/usage_limit.json")
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    steps.run_job("7b55e0c1", steps=1)
    kinds = [e.type for e in journal.read(store_paths)]
    assert kinds.index("step.quota_resume") > kinds.index("step.quota_wait")


def test_lead_time_splits_work_gates_quota_and_other(monkeypatch, store_paths):
    # a: claimed 10:00, works 10:00-10:20, gate 10:20-11:20, quota 11:20-11:50,
    #    works 11:50-12:00, merged 12:10  → 130 min: work 30, gates 60, quota 30, other 10
    ...
    found = stats.compute(store_paths, "app", 7)
    assert (found.lead.tickets, found.lead.median_min) == (1, 130)
    assert found.lead.shares() == {"work": 23, "gates": 46, "quota": 23, "other": 8}


def test_a_wait_with_no_resume_is_not_quota(monkeypatch, store_paths):  # Review Focus 5
    # step.start, step.quota_wait, then nothing for that ticket
    found = stats.compute(store_paths, "app", 7)
    assert found.quota_minutes == 0 and found.lead.tickets == 0


def test_stats_prints_the_lead_line(monkeypatch, store_paths):
    result = CliRunner().invoke(app, ["stats", "-p", "app"])
    assert "lead time: median 130 min per merged ticket; work 23%, gates 46%" in result.output
```

Build the events with the `event()` helper pattern from `tests/test_sp20_balance.py:160`, and patch `journal.read` as that file does. `QUOTA_RESET` and `write_settings` come from `tests/test_ops_steps.py`; import them or move them to `conftest.py`.

- [ ] **Step 2: Run them.** `uv run pytest tests/test_sp22_lean.py -k "quota or lead" -v`. Expected: FAIL (no `step.quota_resume`, no `Stats.lead`).
- [ ] **Step 3: Implement.** In `_wait_quota`, call `_journal(job, "step.quota_resume", step=ready.step)` after the sleep loop. In `_lead`, walk the events once. For each ticket that has a `ticket.merged` in the window, the span runs from its first `ticket.claimed` (else `ticket.created`) to the merge. Work is the sum of its `step.end.duration_s`. Gates run from each `ticket.needs_approval` (or `ticket.stalled`) to that ticket's next `ticket.approved`/`ticket.moved`/`ticket.claimed`. Quota runs from each `step.quota_wait` to its `step.quota_resume`. Other is the span minus the three, floored at 0. The median uses `statistics.median` over spans, rounded to minutes.
- [ ] **Step 4: Run them.** Same command. Expected: PASS. Then `uv run pytest tests/test_sp20_balance.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sp22): lead time in stats; journal quota resume`

### Task 3: Dead model names are caught before and during a run

**Files:**
- Modify: `src/kengash_ai/model/steps.py:11` (`ErrorKind` gains `"model"`)
- Modify: `src/kengash_ai/adapters/base.py` (`MODEL_ERROR` pattern; `classify` checks it first)
- Modify: `src/kengash_ai/adapters/claude.py:196` (`_error_kind` returns `"model"` when `MODEL_ERROR` matches, before the status checks)
- Modify: `src/kengash_ai/ops/steps.py:73` (`FALLBACK_ON` gains `"model"`)
- Modify: `src/kengash_ai/ops/hygiene.py` (`model_notes`, called from `checks`), `src/kengash_ai/ops/providers.py` (`statuses`), `src/kengash_ai/ops/projects.py:300`
- Create: `tests/fakes/fixtures/claude/unknown_model.json` (copy `auth_error.json`; `api_error_status: 404`; `result`: "There's an issue with the selected model (opus-4-6-thinking). It may not exist or you may not have access to it.")
- Modify: `docs/modules/{model,adapters,ops}/README.md`

**Interfaces:**
- Produces: `MODEL_ERROR = re.compile(r"(?i)not recognized as a known model|issue with the selected model|unknown model|invalid model|model\b.{0,40}\b(not found|does not exist)")` in `adapters/base.py`.
- Produces: `def model_notes(paths: StorePaths, statuses: Mapping[str, ProviderStatus]) -> list[Note]` in `ops/hygiene.py`. For each scope (defaults, then each project, a project naming only what its own settings add), every switched-on agent's `cli`, `fallback[*]`, `escalate[*]` and `by_importance` values are parsed as `provider[/model]`. A note is produced when claude's model is neither in `Claude.MODELS` nor matching `^claude-[a-z0-9.-]+$`, or when a provider with `live_models` and a non-empty `models` list lacks it. Note text: `<scope>: <role> <field> <provider/model>: <cli> does not list this model (it lists <first 4, comma-separated>)`, `warning=True`.
- Produces: `def statuses(paths: StorePaths) -> dict[str, ProviderStatus]` in `ops/providers.py`, which maps each provider any agent uses to `_detect(paths, name)`. `hygiene.checks(paths, *, fix: bool, statuses: Mapping[str, ProviderStatus] | None = None)` calls `model_notes` only when `statuses` is given. `ops/projects.py:300` passes `providers.statuses(paths)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_doctor_names_a_model_the_cli_does_not_list(store_paths, registered_repo):
    write_settings(
        store_paths,
        "agents:\n  implementer: {on: true, cli: claude/sonnet, skill: implement, fallback: [antigravity/claude-opus-4-6-thinking]}\n",
    )
    notes = hygiene.model_notes(
        store_paths,
        {"antigravity": agy_status(["gemini-4-hydrogen-high"]), "claude": claude_status()},
    )
    assert any(
        "antigravity/claude-opus-4-6-thinking" in n.message
        and "gemini-4-hydrogen-high" in n.message
        for n in notes
    )


def test_an_empty_live_list_proves_nothing(store_paths):  # Review Focus 2
    assert (
        hygiene.model_notes(store_paths, {"antigravity": agy_status([]), "claude": claude_status()})
        == []
    )


@pytest.mark.parametrize(
    ("cli", "dead"),
    [("claude/opus", False), ("claude/claude-opus-5-5", False), ("claude/opus-4-6-thinking", True)],
)
def test_claude_takes_aliases_and_full_ids(store_paths, cli, dead): ...


def test_escalate_and_by_importance_are_checked(store_paths): ...  # both fields produce notes


def test_an_unknown_model_falls_back(engine, fake_clis):
    fake_clis.queue("claude", fixture="claude/unknown_model.json")
    fake_clis.queue("codex", fixture="codex/work_resume.jsonl")  # the engine's fallback
    end = steps.run_job("7b55e0c1", steps=1)
    assert end.status != "in_process/failed"


def test_classify_knows_an_agy_model_error():
    assert (
        base.classify(
            'invalid model selection (--model "x"): model x is not recognized as a known model'
        )
        == "model"
    )
```

`agy_status(models)` builds `ProviderStatus(name="antigravity", installed=True, signed_in=True, models=models, live_models=True)`. `claude_status()` uses `models=list(Claude.MODELS)` and `live_models=False`. Check the engine fixture's fallback chain in `tests/conftest.py` and queue whichever CLI it names.

- [ ] **Step 2: Run them.** `uv run pytest tests/test_sp22_lean.py -k "model" -v`. Expected: FAIL.
- [ ] **Step 3: Implement** per the Interfaces block. `doctor` prints model notes as warnings (the loop skill already shows `doctor --quiet` problems).
- [ ] **Step 4: Run them.** Expected: PASS. Then `uv run pytest tests/test_adapters_claude.py tests/test_adapters_antigravity.py tests/test_ops_hygiene.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sp22): catch dead model names in doctor and fall back past them`

### Task 4: Claude editing steps run in auto mode

**Files:**
- Modify: `src/kengash_ai/model/settings.py:255` (`ProviderOptions.permission`)
- Modify: `src/kengash_ai/model/steps.py:230` (`StepRequest.permission`)
- Modify: `src/kengash_ai/adapters/claude.py` (`_profile`, `AUTO_ENVIRONMENT`)
- Modify: `src/kengash_ai/ops/steps.py:637-716` (`_request` passes `options.permission`)
- Modify: `src/kengash_ai/ops/hygiene.py` (`auto_mode_note`)
- Modify: `src/kengash_ai/store/defaults/SETTINGS.md` (`claude: {allow_api_key: false, user_config: false, permission: auto}`, with the comment `# permission: auto lets Claude Code's classifier approve routine commands in editing steps; allowlist runs only the named checks`)
- Modify: `docs/modules/{model,adapters,ops,store}/README.md`

**Interfaces:**
- Produces: `ProviderOptions.permission: Literal["auto", "allowlist"] = "auto"`, and `StepRequest.permission: Literal["auto", "allowlist"] = "allowlist"` (the request default stays conservative; `_request` sets it from the provider options).
- Produces: `AUTO_ENVIRONMENT = "This ticket's git worktree is {cwd}: editing its files, running the project's own scripts, tests and linters, and local git that neither pushes nor deletes branches are routine there."`
- Produces: `AUTO_MIN_VERSION = (2, 1, 283)` and `def auto_mode_note(status: ProviderStatus, permission: str) -> Note | None` in `ops/hygiene.py`. When `permission == "auto"` and the installed version is older, the text is `Claude Code <v> is older than 2.1.283, which auto mode needs: update Claude Code or set providers.claude.permission: allowlist`. `hygiene.checks` calls it once per scope whose resolved `providers.claude.permission` is `auto`, when `statuses` holds `claude` (the `statuses` parameter comes from Task 3).
- `_profile(req)` for `edit_worktree` and `permission == "auto"` returns `["--permission-mode", "auto", "--settings", json.dumps({"autoMode": {"environment": ["$defaults", AUTO_ENVIRONMENT.format(cwd=req.cwd)]}}), "--allowedTools", *READ_TOOLS, *commands]`. The `--allowedTools` group stays last. `read_only` and `bypass` are unchanged.

- [ ] **Step 1: Write the failing tests** (in `tests/test_sp22_lean.py`)

```python
def test_editing_steps_use_auto_mode(tmp_path):
    argv = Claude().command(
        request(tmp_path, profile="edit_worktree", permission="auto", test_cmd="uv run pytest")
    )
    assert argv[argv.index("--permission-mode") + 1] == "auto" and "acceptEdits" not in argv
    env = json.loads(argv[argv.index("--settings") + 1])["autoMode"]["environment"]
    assert env[0] == "$defaults" and str(tmp_path) in env[1]
    assert "Bash(uv run pytest:*)" in argv


def test_allowlist_keeps_accept_edits(tmp_path): ...  # "acceptEdits" in argv, no "--settings"
def test_read_only_ignores_permission(tmp_path): ...  # "dontAsk" in argv
def test_bypass_still_wins(tmp_path): ...  # "--dangerously-skip-permissions" in argv


def test_a_worker_asks_for_auto_mode_by_default(engine, fake_clis):
    fake_clis.queue("claude", fixture="claude/work_resume.json")
    steps.run_job("7b55e0c1", steps=1)  # pick a ticket whose step is claude-run and editing
    argv = fake_clis.calls("claude")[0]["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "auto"


@pytest.mark.parametrize(("version", "noted"), [("2.1.200", True), ("2.1.336", False)])
def test_doctor_warns_when_claude_is_too_old_for_auto_mode(version, noted):  # Review Focus 3
    status = ProviderStatus(name="claude", installed=True, signed_in=True, version=version)
    assert (hygiene.auto_mode_note(status, "auto") is not None) is noted
```

`request()` builds a `StepRequest` with the minimal required fields (role, cwd, prompt, output, profile, timeout_s, log). If the engine's default implementer is not claude, set the role's CLI to `claude/sonnet` with `write_settings` in that test.

- [ ] **Step 2: Run them.** `uv run pytest tests/test_sp22_lean.py -k "auto or allowlist or bypass or read_only" -v`. Expected: FAIL.
- [ ] **Step 3: Implement** per the Interfaces block. Parse the version by taking the first `\d+\.\d+\.\d+` of `ProviderStatus.version`; an unparsable version gives no note.
- [ ] **Step 4: Run them, then `uv run pytest tests/test_adapters_claude.py -q`.** Expected: PASS. Update an older argv assertion only where it pinned `acceptEdits` for the default settings.
- [ ] **Step 5: Commit** `feat(sp22): claude editing steps run in auto mode`

### Task 5: Simple and standard tickets plan and build in one session

**Files:**
- Modify: `src/kengash_ai/store/defaults/SETTINGS.md:47,79-84` (`skill.max_lines: 150`, `skill.max_words: 1200`, the three workflows from Global Constraints)
- Modify: `src/kengash_ai/model/settings.py:144-145` (`SkillCaps` defaults 150, 1200)
- Modify: `src/kengash_ai/ops/prompts.py:28` (`HANDOFF_LINES = 40`), `:527` (docstring), `new_prompt` (`PLAN_FIRST`)
- Modify: `src/kengash_ai/roles/implement/SKILL.md`
- Modify: `src/kengash_ai/ops/hygiene.py` (`old_defaults`, `fix_old_defaults`)
- Modify: `docs/modules/{model,ops,roles,store}/README.md`

**Interfaces:**
- Produces: `PLAN_FIRST = "The Handoff holds no plan: read the code the Scope touches, then begin your handoff with `Plan:` lines (files, interfaces with signatures, the test for each Acceptance line) before you build."` `new_prompt` appends it after the instruction when the step's kind is `edit`, the step is `implement`, and `sections.get("Handoff", "").strip()` is empty.
- Produces: in `roles/implement/SKILL.md`, a new rule 1 before the current rule 1, with later rules renumbered: "When the Handoff holds no plan, you are also the planner: read the code the Scope touches until you can name the files, functions and tests; keep every `Provides` line exactly; then build. Start the handoff with `Plan: <path>: <change>` lines." The handoff block in rule 9 gains `Plan:` before `Changed:`, and "at most 15 lines" becomes "at most 40 lines".
- Produces: `old_defaults` also reports `skill.max_lines` (when exactly 80), `skill.max_words` (when exactly 400), and `workflows.simple` / `workflows.standard` when their `steps` start with `["plan", "implement"]` or `["plan", "review_plan", "implement"]`. `fix_old_defaults` writes 150, 1200, and each such workflow with `plan` and `review_plan` removed from `steps` and from `on_fail` (keys and values).

- [ ] **Step 1: Write the failing tests**

```python
def test_seeded_workflows_build_in_one_session(store_paths):
    resolved = settings.load(store_paths, None)
    assert resolved.workflows["simple"].steps == ["implement", "review_code"]
    assert resolved.workflows["standard"].steps == ["implement", "review_code"]
    assert resolved.workflows["critical"].steps == [
        "plan",
        "review_plan",
        "implement",
        "review_code",
        "security",
    ]


def test_an_implementer_with_no_plan_plans_first(
    ticket,
): ...  # PLAN_FIRST in new_prompt(..., Handoff "")
def test_an_implementer_with_a_plan_just_builds(
    ticket,
): ...  # PLAN_FIRST not in prompt when Handoff set
def test_the_handoff_keeps_forty_lines():
    assert len(prompts.handoff_text("\n".join(f"l{i}" for i in range(50))).splitlines()) == 40


def test_role_skills_fit_the_new_caps():
    caps = Settings().skill
    assert (caps.max_lines, caps.max_words) == (150, 1200)
    assert not skills.lint([skills.roles_dir()], commands=set(), caps=caps)


def test_doctor_fix_drops_seeded_plan_steps_only(store_paths):  # Review Focus 1
    write_settings(store_paths, STANDARD_WITH_RUN_TESTS + CRITICAL_SEED + HOTFIX_CUSTOM)
    hygiene.fix_old_defaults(store_paths, None)
    flows = settings.scope_layer(store_paths, None)["workflows"]
    assert flows["standard"] == {
        "steps": ["implement", "run_tests", "review_code"],
        "on_fail": {"review_code": "implement", "run_tests": "implement"},
    }
    assert flows["critical"] == CRITICAL_SEED_DICT and flows["hotfix"] == HOTFIX_DICT


def test_doctor_fix_updates_only_the_old_skill_caps(store_paths): ...  # 80→150, 400→1200; 120 kept
```

`STANDARD_WITH_RUN_TESTS` is the shape in chess-samurai's own `SETTINGS.md`: `[plan, review_plan, implement, run_tests, review_code]` with `on_fail: {review_plan: plan, review_code: implement, run_tests: implement}`. If `skills.lint` needs the role-skill command set, pass the one `kengash skills lint` passes for role skills.

- [ ] **Step 2: Run them.** `uv run pytest tests/test_sp22_lean.py -k "workflow or plan or handoff or caps or fix" -v`. Expected: FAIL.
- [ ] **Step 3: Implement** per the Interfaces block. Keep `implement/SKILL.md` under the new caps; run `uv run kengash skills lint`.
- [ ] **Step 4: Run them, then `uv run pytest -q -x`.** Expected: PASS. Tests that pinned the old seeded workflows change to the new ones; tests that need a planner step set their own workflow with `write_settings`.
- [ ] **Step 5: Commit** `feat(sp22): simple and standard tickets plan and build in one session`

### Task 6: Escalate once, then park; never wait at a cap

**Files:**
- Modify: `src/kengash_ai/model/settings.py:313` (`loop_at_cap`; legacy mapping)
- Modify: `src/kengash_ai/model/runtime.py:109` (`TicketState.escalated`)
- Modify: `src/kengash_ai/workflow.py` (`Progress.escalated`, `Run.fresh`, `_at_cap` used by `_failed` and `_out_of_tries`)
- Modify: `src/kengash_ai/ops/lifecycle.py:89-107` (load and store `escalated`)
- Modify: `src/kengash_ai/ops/steps.py` (on `Run.fresh`: forget the target role's session, journal `ticket.escalated`)
- Modify: `src/kengash_ai/ops/controls.py:139-` (`approve_ticket` accepts `in_queue/parked` with `approval == "loop_cap"`)
- Modify: `src/kengash_ai/ops/notify.py:19` (`GATES["ticket.parked"] = ("is parked after escalation", "kengash approve {id} --loops 2")`)
- Modify: `src/kengash_ai/store/defaults/SETTINGS.md` (`loop_at_cap: escalate   # escalate | ask | park: at a loop cap or stall, retry once fresh on the escalate model, then park`), and `ops/hygiene.py` `old_defaults`/`fix_old_defaults` (a scope's `loop_ask_at_cap: true` becomes `loop_at_cap: escalate`; `false` becomes `park`)
- Modify: `skills/loop/references/events.md` (Auto mode: ask nothing; list parked and `blocked:` tickets in the final report with `kengash approve <id> --loops N` as the way to restart)
- Modify: `docs/modules/{model,workflow,ops,store}/README.md`, `skills/README.md` if its loop line mentions the loop-limit question

**Interfaces:**
- Produces: `Settings.loop_at_cap: Literal["escalate", "ask", "park"] = "escalate"`. A `model_validator(mode="before")` maps input that has `loop_ask_at_cap: false` and no `loop_at_cap` to `"park"`. `loop_ask_at_cap` stays readable for one release.
- Produces: `Progress.escalated: bool = False`, `Run.fresh: bool = False`, `TicketState.escalated: bool = False`.
- Produces: `def _at_cap(settings: Settings, progress: Progress, step: str, reason: str) -> Routed` in `workflow.py`:
  - `escalate`, not yet escalated: returns `Run(target, progress.loop + 1, fresh=True)`, where target is `on_fail.get(step, step)`. Progress becomes `loop_max + settings.loop_grant`, `escalated=True`, `plan_rounds=0`, and that step's streak cleared.
  - `escalate`, already escalated: returns `Halt(PARKED, f"parked after escalation: {reason}", "loop_cap")`.
  - `park`: returns `Halt(PARKED, reason, "loop_cap")`.
  - `ask`: today's behaviour, exactly. That is SP21's Auto-mode question in Auto mode, else `NEEDS_APPROVAL` at the cap and `STALLED` for stalls.

- [ ] **Step 1: Write the failing tests**

```python
def test_the_cap_escalates_once_in_a_fresh_session():
    routed = workflow.after(SETTINGS, at_cap("review_code"), Outcome("fail", ("f1",)))
    assert routed.decision == Run("implement", 5, fresh=True)
    assert routed.progress.escalated and routed.progress.loop_max == 4 + SETTINGS.loop_grant

def test_the_second_cap_parks():
    routed = workflow.after(SETTINGS, replace(at_cap("review_code"), escalated=True), Outcome("fail", ("f1",)))
    assert routed.decision == Halt(workflow.PARKED, "parked after escalation: loop cap: 4 of 4", "loop_cap")

def test_a_stall_escalates(): ...                     # repeated fingerprint → Run(..., fresh=True)
def test_plan_review_out_of_rounds_escalates(): ...   # critical workflow → Run("plan", ..., fresh=True)
def test_ask_is_unchanged(): ...                      # mirrors tests/test_sp21_quiet_auto.py cases with loop_at_cap="ask"
def test_park_parks_at_once(): ...
@pytest.mark.parametrize(("legacy", "mode"), [(False, "park"), (True, "escalate")])
def test_legacy_loop_ask_at_cap(legacy, mode):
    assert Settings.model_validate({"loop_ask_at_cap": legacy}).loop_at_cap == mode

def test_an_escalated_step_starts_a_fresh_session(engine, fake_clis, store_paths):
    # ticket at its cap with a kept implementer session; the failing review sends it back
    ...
    argv = fake_clis.calls("claude")[-1]["argv"]
    assert "--resume" not in argv
    assert "ticket.escalated" in [e.type for e in journal.read(store_paths)]

def test_escalation_without_an_escalate_model_reuses_the_cli(engine, fake_clis): ...  # same --model, fresh session

def test_a_parked_ticket_frees_independent_work(...):  # Review Focus 4; pattern: tests/test_sp21_quiet_auto.py:148
    ...

def test_approve_restarts_a_ticket_parked_at_the_cap(engine):
    # status in_queue/parked, state.approval == "loop_cap", loop_max 6
    controls.approve_ticket("7b55e0c1", loops=2, ...)
    assert engine.ticket().meta.loop_max == 8 and engine.ticket().meta.status != "in_queue/parked"
```

`SETTINGS` is the default `Settings()`, and `at_cap(step)` builds `Progress(workflow="standard", hitl=False, step=step, loop=4, loop_max=4, tokens=0, tokens_max=10**6)`. Use the real `approve_ticket` keyword names from `ops/controls.py:139`.

- [ ] **Step 2: Run them.** `uv run pytest tests/test_sp22_lean.py -k "cap or escalat or park or legacy" -v`. Expected: FAIL.
- [ ] **Step 3: Implement** per the Interfaces block. `_failed` and `_out_of_tries` both end in `_at_cap`. In `steps.py`, where a `Run` decision is applied (around line 240 and line 1059), a `fresh` run calls `_forget_session` for the role of `decision.step` and journals `ticket.escalated` with `step`, `reason` and `loop_max`.
- [ ] **Step 4: Run them, then `uv run pytest tests/test_workflow.py tests/test_sp21_quiet_auto.py tests/test_sp20_balance.py -q`.** Expected: PASS. SP21 tests that relied on the old default set `loop_at_cap: ask` explicitly.
- [ ] **Step 5: Commit** `feat(sp22): escalate once at a cap, then park; never wait`

### Task 7: Skills rewritten from the review evidence

**Files:**
- Modify: `src/kengash_ai/roles/{implement,plan,review-code,review-plan}/SKILL.md`
- Modify: `skills/grill/SKILL.md`, `skills/ticket/SKILL.md`, `skills/ticket/references/width.md` (only if the prefactor rule fits better there)
- Modify: `docs/conventions/skills.md` (a "Writing" section with the rules of spec §3.6, at most 15 lines)
- Modify: `docs/modules/roles/README.md`
- Test: `tests/test_sp22_lean.py` (structural checks); wording micro-tests run from the plan workspace (not committed)

**Interfaces:**
- Consumes: `prompts.HANDOFF_LINES == 40` and `PLAN_FIRST` (Task 5); the caps of 150 lines and 1,200 words (Task 5).
- Produces: the `implement` handoff template, in this order: `Plan:` (only when this session planned), `Changed:`, `Callers:` (each changed name with the callers updated, or `none outside this change`), `Checked:`, `Left:`. The `plan` handoff template, in this order: `Authority:`, `Files:`, `Interfaces:` (marked `new` where they do not exist yet), `Callers:`, `Tests:` (setup → expected value and its source), `Risks:`.

- [ ] **Step 1: Write the failing structural tests**

```python
def test_the_implementer_handoff_has_its_slots():
    text = (ROLES / "implement" / "SKILL.md").read_text()
    for slot in ("Plan:", "Changed:", "Callers:", "Checked:", "Left:"):
        assert slot in text
    assert "at most 40 lines" in text


def test_the_planner_handoff_has_its_slots(): ...  # Authority:, Files:, Interfaces:, Callers:, Tests:, Risks:
def test_reviewers_verify_findings_and_read_repo_rules(): ...  # review-code names AGENTS.md and CLAUDE.md and says to open each finding's line
def test_skills_soften_emphasis():
    for path in [*ROLES.glob("*/SKILL.md"), *SKILLS.glob("*/SKILL.md")]:
        assert not re.search(r"\b(CRITICAL|MUST|NEVER EVER|ALWAYS)\b", path.read_text()), path
```

`ROLES = Path(kengash_ai.__file__).parent / "roles"` and `SKILLS = Path(__file__).parents[1] / "skills"`.

- [ ] **Step 2: Run them.** `uv run pytest tests/test_sp22_lean.py -k "slots or verify or emphasis" -v`. Expected: FAIL (no `Callers:`, no `Authority:`, no repo-rules axis).
- [ ] **Step 3: RED wording micro-tests on the current skills.** In the plan workspace, write two scenarios:
  - (a) a code-review prompt built by `prompts.new_prompt` for a `review_code` step, with an inline diff holding a test that recomputes its expected value with the code under test, a changed function whose second caller was not updated, and `/home/dev/.local/bin/uv` in a test;
  - (b) an implement prompt with an empty Handoff, an Acceptance that names `design/spec/values.json` as the authority, and two callers of the changed function, asking for the handoff's plan lines only (dry run).

  For each, run 5 fresh `claude -p --model sonnet --tools "" --setting-sources project --strict-mcp-config --append-system-prompt "<role skill body>" "<prompt>" < /dev/null` samples with the current skill. Score by hand: (a) how many of the 3 defects are flagged as high or medium; (b) whether the plan names the authority file and both callers. Record the scores in the ledger.
- [ ] **Step 4: Rewrite the skills** per spec §3.6 and the Interfaces block. Use positive recipes and template slots, a one-clause reason where a rule is not obvious, and no capitalised emphasis. Stay within 150 lines and 1,200 words. Run `uv run kengash skills lint`. Expected: no problems.
- [ ] **Step 5: GREEN micro-tests.** Rerun Step 3's samples with the new skills. Expected: (a) at least 3 of 5 runs flag all three defects, and no run is worse than the control's best; (b) 5 of 5 name the authority file and both callers. When not met, tighten the wording (form before words) and rerun. Record the scores.
- [ ] **Step 6: Run the structural tests and `uv run pytest -q`.** Expected: PASS.
- [ ] **Step 7: Commit** `feat(sp22): role and conductor skills rewritten from review evidence`

### Task 8: Land it

**Files:**
- Modify: `docs/architecture.md` (SP22 row in Sub-projects; `ops` status mentions lead time and model checks)
- Modify: `CHANGELOG.md` (`[Unreleased]`: one line per spec section, plus "Upgrading: run `kengash doctor --fix`")
- Modify: `tests/live/test_live_smoke.py` (one auto-mode probe)

- [ ] **Step 1: Add the live probe.** `test_claude_auto_mode_runs_project_scripts`, marked like the other live tests. It runs a temporary repo with a branch `side` and a `tools/x.py` that writes `ran.txt`. A `claude -p` call, built by `Claude().command(...)` with the `edit_worktree` profile and `permission="auto"`, is asked to run `python3 tools/x.py` and `git merge --no-edit side`. Assert that `ran.txt` exists and that `git log` holds `side`'s commit.
- [ ] **Step 2: Run `make check`.** Expected: exit 0.
- [ ] **Step 3: Run `make live` (spends quota).** Expected: the auto-mode probe passes, or it is reported with its log. When the classifier refuses there, set the seeded `permission` back to `allowlist`, note why in the spec §3.3, and keep the option.
- [ ] **Step 4: Run `make evals` for the loop scenarios (spends quota).** Expected: green on claude and agy.
- [ ] **Step 5: Commit** `docs(sp22): architecture, changelog and auto-mode live probe`

After landing, the user runs these (auto mode blocks Claude from changing `~/.claude` and the installed tool):
`uv tool install --force --reinstall '.[ui]'`, then `kengash doctor --fix`, then `kengash skills install --global --yes`, then fix the dead fallback models that `kengash doctor` names in chess-samurai's `SETTINGS.md`.
