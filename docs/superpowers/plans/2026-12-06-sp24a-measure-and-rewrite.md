# SP24 Plan A: Measure, then Rewrite — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A per-rule proof system (probes and ablation) and a real-ticket benchmark, then every existing Kengash skill rewritten so that each rule is proven or cut.

**Architecture:**
- `ops/rules.py` splits a skill body into rules and removes one.
- `ops/probes.py` loads the probe YAML, runs probes through the existing provider adapters in a scratch git repo with read-only tools, and scores them.
- `kengash skills probe` and `kengash skills lint --coverage` expose it all.
- The benchmark is a repo-only script, `scripts/bench.py`. It drives the real pipeline through the `kengash` CLI in a temporary store and swaps role skills through `KENGASH_ROLES_DIR`.
- The rewrite tasks then use these tools on the 13 skills.

**Tech Stack:** Python 3.12+, Typer, Pydantic v2, pytest; the existing adapters (`kengash_ai.adapters.get`) and fake CLIs (`tests/fakes`).

**Spec:** `docs/superpowers/specs/2026-12-06-sp24-skills-design.md` (§5.1–5.3, §7 Plan A, §9 items 1–2 and 6)

## Global Constraints

- Probe verdicts, with `reps` (default 5):
  - `proven`: passes with the rule ≥ ceil(0.8·reps) and passes without the rule ≤ floor(0.4·reps);
  - `failing`: passes with the rule < ceil(0.8·reps);
  - `inert`: otherwise;
  - `error`: either variant got fewer than `reps` valid samples.
- Probe default agent `claude`, model `evals.CHEAPEST["claude"]` (`haiku`); `--agent` and `--model` override it.
- A role probe runs as a real worker call: `adapters.get(agent).run(StepRequest(profile="read_only", …))` in a scratch git repo, with the prompt from `prompts.new_prompt`. A session probe (installed skills) runs on claude only.
- Probes, evals and the benchmark spend quota and never run in `make check`. Unit tests use the fake CLIs.
- The benchmark swaps only role skills: `KENGASH_ROLES_DIR=<dir>` makes `skills.roles_dir()` return that folder. A missing role file there is a `UserError` naming it, never a silent fallback.
- The benchmark case names are exactly `py-callers`, `py-authority`, `go-endpoint`, `go-surgical`, `vue-form`, `flutter-dispose`, `review-seeded`, `plan-trap`. Results go to `bench/results/<YYYY-MM-DD>-<ref>.json`, which is git-ignored.
- Benchmark acceptance for a role-skill change: no case that passed before fails after, and the total number of passing cases is no lower.
- Hard rules (AGENTS.md):
  - the spec changes before a contract;
  - `docs/modules/<module>/README.md` changes in the same commit as its module;
  - files under `docs/` stay at most 150 lines (`docs/modules/ops/README.md` is at 150: fold lines, don't add);
  - role skills stay at most 150 lines and 1,200 words (`kengash skills lint`).
- Tests and subagents never read or write the real `~/.claude`, `~/.codex` or `~/.kengash`. Use `tmp_path` and a scratch `HOME`. Verify with `HOME=$(mktemp -d) make check`.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Stage files by name; never commit `untitled.md`.
- Skill wording follows `docs/conventions/skills.md`: positive recipes, one term per concept, a reason in a clause, no CRITICAL or MUST.

## Review Focus

1. **A probe phrase matching two rules** (wording repeated in a skill): loading fails and names both rules' first lines; it never picks one silently. Test in Task 1.
2. **Ablating one rule changes only that rule's lines:** every other byte of the skill stays the same, and removing a parent list item removes its nested items. Test in Task 1.
3. **A sample that errors** (rate limit, network, quota) is retried once, then counted as invalid, never as a failed sample. Otherwise a quota hit would make rules look proven or inert. Test in Task 3.
4. **An interrupted benchmark run** (Ctrl-C or a case timeout) stops its leftover workers, as evals' `_stop_workers` does, and writes partial results marked `"complete": false`. Test in Task 5.
5. **A case skipped on either side** (missing toolchain) is "not compared" in `compare`, never a regression or a pass. Test in Task 5.

---

### Task 1: Rules: split a skill into rules, find one, remove one

**Files:**
- Create: `src/kengash_ai/ops/rules.py`
- Test: `tests/test_ops_rules.py`
- Modify:
  - `docs/superpowers/specs/2026-12-06-sp24-skills-design.md` §5.1: probes run as read-only workers in a scratch git repo; replace the `--tools ""` sentence. Session probes are tool-less on claude.
  - `docs/modules/ops/README.md`: fold in one `rules` line.

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Rule: start: int; end: int; text: str; depth: int; parent: int | None`. `start` and `end` are 0-based line indexes into the body, end exclusive. `parent` is the index of the enclosing list item's rule in the returned list.
  - `rules(body: str) -> list[Rule]`
  - `find(body: str, phrase: str) -> int` (an index into `rules(body)`)
  - `without(body: str, index: int) -> str`

Rules are, in order of appearance:
- each list item (`^\s*(\d+\.|[-*])\s+`) with its indented continuation lines, its nested items being rules of their own with `depth + 1`;
- each table body row;
- each sentence of a prose paragraph, split on `(?<=[.!?])\s+(?=[A-Z`*"(])`.

Skipped: frontmatter, headings, blank lines, fenced code blocks (their content is a template, proven by lint and evals), table header and separator rows.

`find` matches whitespace-normalised and case-sensitive. It returns the deepest rule containing the phrase. A phrase found in two rules that are not parent and child raises `UserError("phrase … matches 2 rules: <first line>; <first line>")`; a phrase found nowhere raises `UserError("phrase … is in no rule")`.

`without` removes a list item's lines and its nested items' lines. For a sentence, it removes the sentence and one joining space from its paragraph, and leaves the paragraph's other sentences and the line breaks between them as they were.

- [ ] **Step 1: Write the failing tests** in `tests/test_ops_rules.py`:
  - `test_numbered_items_and_nested_bullets_are_rules`: a body with `1. a\n2. b\n   - c\n   - d\n` gives texts `["1. a", "2. b", "- c", "- d"]`, with `depth == [0, 0, 1, 1]` and `parent == [None, None, 1, 1]`.
  - `test_code_fences_headings_and_frontmatter_hold_no_rules`
  - `test_prose_splits_into_sentences`: `"Edit nothing. Read the diff first."` gives two rules.
  - `test_find_returns_the_deepest_rule` and `test_find_refuses_an_ambiguous_phrase` (the message names both first lines).
  - `test_without_a_parent_drops_its_children_and_nothing_else`: assert the result equals the body with exactly those lines deleted.
  - `test_without_a_sentence_keeps_the_rest_of_the_paragraph`
  - `test_every_packaged_skill_splits`: for every `src/kengash_ai/roles/*/SKILL.md` and `skills/*/SKILL.md` body, `rules()` is non-empty, and for every rule index, `without(body, i)` is shorter than `body`.
- [ ] **Step 2: Run** `uv run pytest tests/test_ops_rules.py -q`. Expected: FAIL (`ModuleNotFoundError: kengash_ai.ops.rules`).
- [ ] **Step 3: Implement** `rules`, `find` and `without` in `src/kengash_ai/ops/rules.py`. It is pure, with no I/O, and imports only `kengash_ai.model`. Amend spec §5.1 and fold the ops README line.
- [ ] **Step 4: Run** `uv run pytest tests/test_ops_rules.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sp24): split skills into rules, find and remove one`

### Task 2: Probe files, their lint and rule coverage

**Files:**
- Modify:
  - `src/kengash_ai/model/evals.py`: `ProbeExpect`, `Probe`, exported from `kengash_ai.model`.
  - `src/kengash_ai/cli.py`: `skills lint --coverage`.
  - `docs/modules/model/README.md`, `docs/modules/ops/README.md`, `docs/modules/cli/README.md`.
  - `evals/README.md`: a "Probes" section.
- Create: `src/kengash_ai/ops/probes.py` (the loader and lint parts)
- Test: `tests/test_ops_probes.py`, `tests/test_cli_skills.py`

**Interfaces:**
- Consumes: `rules.rules`, `rules.find` (Task 1).
- Produces:
  - `class ProbeExpect(_Eval)`, with these fields:
    - `contains: list[str] = []` and `absent: list[str] = []`, both case-insensitive substrings of the output text (a structured output is JSON-dumped);
    - `fields: dict[str, str] = {}`, dotted paths into the structured output, compared as text;
    - `findings: list[FindingMatch] = []` and `no_findings: list[FindingMatch] = []`. `FindingMatch(file: str, severity: list[str] = ["high", "medium"])`: a review output must hold, or must not hold, a finding in `file` at one of those severities.
  - `class Probe(_Eval)`, with these fields:
    - `skill: str`, `rule: str`, `kind: Literal["role", "session"] = "role"`;
    - `step: str = ""`, `ticket: str = ""`, `goal: str = "probe"`;
    - `repo: dict[str, str] = {}`, `change: dict[str, str] = {}`;
    - `turn: str = ""`, `context: str = ""`;
    - `expect: ProbeExpect`, `reps: int = Field(5, ge=1)`.

    A role probe needs `step` and `ticket` (a fixture ticket file beside the probe, in store format). A session probe needs `turn`. The validator says which field is missing.
  - In `ops/probes.py`:
    - `PROBES_DIR = evals.EVALS_DIR`;
    - `load_probe(path: Path) -> Probe`;
    - `probe_files(root: Path, skill: str | None) -> list[tuple[str, Path]]`, from `<root>/<skill>/probes/*.yaml` and `<root>/roles/<role>/probes/*.yaml`, named `<skill>/<stem>`;
    - `skill_path(skill: str) -> Path`: a role in `skills.ROLES` resolves to `skills.roles_dir()/<role>/SKILL.md`, otherwise `skills.packaged()/<skill>/SKILL.md`, otherwise `UserError`;
    - `skill_body(path: Path) -> str`: the text after the frontmatter;
    - `lint_probes(root: Path) -> list[skills.Problem]`: each probe file validates, its `rule` phrase passes `rules.find`, and its `ticket` file exists;
    - `uncovered(root: Path, skill: str) -> list[Rule]`: the rules of the skill that no probe's phrase finds.
- `kengash skills lint` with no paths also runs `lint_probes(PROBES_DIR)` when that folder exists, which is in a repo checkout and not in a wheel. `--coverage` prints `<skill>: unprobed: <first line of rule>`, one line per rule, and exits 0. Coverage is a report, not a failure, until Task 17 makes it one.

- [ ] **Step 1: Write the failing tests**:
  - `test_a_probe_whose_phrase_left_the_skill_fails_lint`: the problem's message contains `is in no rule`.
  - `test_a_role_probe_needs_step_and_ticket`
  - `test_probe_files_finds_role_and_installed_probes`, using a tmp evals tree.
  - `test_uncovered_lists_rules_without_a_probe`
  - `test_cli_lint_coverage_prints_unprobed_rules`: CliRunner, a tmp tree passed with `--dir`; exit 0; the output holds `unprobed:`.
- [ ] **Step 2: Run** `uv run pytest tests/test_ops_probes.py tests/test_cli_skills.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** the models, the loader, `lint_probes`, `uncovered` and the `--coverage` and `--dir` options, plus the docs.
- [ ] **Step 4: Run** the same tests. Expected: PASS. Then `HOME=$(mktemp -d) uv run kengash skills lint`. Expected: exit 0, since there are no probes yet.
- [ ] **Step 5: Commit** `feat(sp24): probe files, their lint and rule coverage`

### Task 3: The probe runner and its scoring

**Files:**
- Modify: `src/kengash_ai/ops/probes.py`, `docs/modules/ops/README.md`
- Test: `tests/test_ops_probes.py`, plus fake probe outputs in `tests/fakes/fixtures/claude/` following the existing fixture naming.

**Interfaces:**
- Consumes: `rules.without`, `prompts.new_prompt`, `prompts.output_kind`, `documents.load_ticket` (path → `Doc[Ticket]`), `adapters.get(name, runtime=…)`, `evals.CHEAPEST`, `evals._scratch_repo` (promote it to the public `evals.scratch_repo`; it has one caller).
- Produces:
  - `@dataclass class ProbeResult`, with fields `name: str`, `rule: str`, `reps: int`, `passes_with: int`, `passes_without: int | None`, `verdict: Literal["pass", "fail", "proven", "inert", "failing", "error"]` and `detail: str`. `detail` holds the first failed check or the error.
  - `run_probe(name: str, probe: Probe, *, agent: str, model: str | None, ablate: bool, work: Path) -> ProbeResult`
  - `sample_passes(expect: ProbeExpect, output: str, structured: Mapping[str, Any] | None) -> str | None`, which returns `None` on a pass and otherwise the first failed check.
  - `verdict(reps: int, passes_with: int, passes_without: int | None, valid_with: int, valid_without: int) -> str`, which applies the Global Constraints thresholds. Without ablation it gives `pass` or `fail`.
  - `run_role(agent: str, model: str | None, *, role: str, step: str, body: str, ticket: Path, goal: str, repo: Path, log: Path) -> StepResult`: one real worker call, described below. `run_probe` and the benchmark's review cases (Task 5) both use it.

A **role probe** runs as follows:
- It builds `work/repo` from `probe.repo` with `scratch_repo`. When `change` is set, it commits those files on top with the subject `kg(<ticket id>) probe change`.
- It renders the prompt with `new_prompt(ticket, sections, probe.goal, role=probe.skill, step=probe.step, diff_stat=<git diff --stat of the change or "">)`.
- It calls `adapter.run(StepRequest(role=probe.skill, cwd=repo, prompt=…, output=output_kind(step), profile="read_only", timeout_s=300, log=work/"logs"/f"{n}.out", model=…, skill=<body or without(body, i)>))`.
- It scores `result.output.model_dump()` and `result.text`.
- A `StepResult.error` is retried once, then counted invalid.

A **session probe** runs `claude -p <turn + context + DRY_RUN> --model M --output-format json --tools "" --setting-sources project,local --strict-mcp-config --append-system-prompt <body>` from an empty temp folder, with stdin `/dev/null`. `DRY_RUN = "Dry run: do not run anything. Print only the exact shell commands you would run, in order, one per line."` It scores `parse_turn("claude", stdout)[1]`.

- [ ] **Step 1: Write the failing tests**:
  - `test_sample_passes_checks_contains_absent_fields_and_findings`: pure, one assertion per check type.
  - `test_verdict_thresholds`:
    - `verdict(5,4,2,5,5) == "proven"`
    - `verdict(5,4,3,5,5) == "inert"`
    - `verdict(5,3,0,5,5) == "failing"`
    - `verdict(5,5,0,4,5) == "error"`
    - `verdict(5,4,None,5,5) == "pass"`
  - `test_run_probe_ablates_by_sending_the_skill_without_the_rule`: the fake claude records its `--append-system-prompt`; with `ablate=True`, half the calls lack the rule's text and every other line is present.
  - `test_an_errored_sample_is_retried_once_then_invalid`: the fake returns a rate-limit error twice, so `verdict == "error"` and `detail` names the error.
  - `test_a_review_probe_sees_the_change_as_a_kg_commit`: `git log --format=%s` in `work/repo` shows `kg(… ) probe change`.
- [ ] **Step 2: Run** `uv run pytest tests/test_ops_probes.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** `run_probe`, `sample_passes` and `verdict`. Every sample is a fresh call: `session_id=None`, never `resume`.
- [ ] **Step 4: Run** the same tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sp24): run probes as real worker calls and score them`

### Task 4: `kengash skills probe`

**Files:**
- Modify: `src/kengash_ai/cli.py`, `docs/modules/cli/README.md`, `README.md` (one line under the skills commands), the main spec's CLI table (`docs/superpowers/specs/2026-10-22-kengash-design.md`)
- Test: `tests/test_cli_skills.py`

**Interfaces:**
- Consumes: `probes.probe_files`, `probes.load_probe`, `probes.run_probe`.
- Produces: `kengash skills probe SKILL [--ablate] [--agent claude] [--model M] [--reps N] [--dir PATH] [--keep PATH] [--json]`. `--reps` overrides each probe's own `reps` (`probe.model_copy(update={"reps": n})`).
  - It prints one row per probe: `<name>  <rule first 50 chars>  with <a>/<n>  without <b>/<n>  <verdict>`, then a summary line: `<k> proven, <i> inert, <f> failing, <e> error`.
  - Exit status: 0 when every verdict is `pass` or `proven`; 1 otherwise; 4 (`NeedsSetup`) when the agent is not usable.

- [ ] **Step 1: Write the failing test** `test_skills_probe_prints_rows_and_exit_status` with the fake claude: one proven probe and one inert probe give exit 1, and the output holds both verdicts and the summary.
- [ ] **Step 2: Run** `uv run pytest tests/test_cli_skills.py -q -k probe`. Expected: FAIL.
- [ ] **Step 3: Implement** the command. It refuses `--agent` values other than claude for session probes, with `UserError("session probes run on claude")`.
- [ ] **Step 4: Run** the test, then `HOME=$(mktemp -d) make check; echo EXIT $?`. Expected: PASS, `EXIT 0`.
- [ ] **Step 5: Commit** `feat(sp24): kengash skills probe, with --ablate`

### Task 5: The benchmark runner

**Files:**
- Modify:
  - `src/kengash_ai/ops/skills.py`: `roles_dir()` honours `KENGASH_ROLES_DIR`;
  - `src/kengash_ai/ops/evals.py`: promote `_env`, `_kengash` and `_stop_workers` to `sandbox_env`, `kengash` and `stop_workers`, with their callers updated;
  - spec §5.2: `REF` swaps only `src/kengash_ai/roles/`, because the benchmark drives workers, which use only role skills;
  - `docs/modules/ops/README.md`;
  - `Makefile`: `bench` and `bench-compare` targets, both in `.PHONY`, never in `check`;
  - `.gitignore`: `bench/results/`.
- Create:
  - `scripts/bench.py`;
  - `bench/README.md`, the case format, under 150 lines;
  - `bench/cases/_smoke/`, a tiny case the unit tests drive with the fake CLIs.
- Test: `tests/test_bench.py`

**Interfaces:**
- Produces:
  - `@dataclass class Case`, loaded from `bench/cases/<name>/case.yaml`. Fields:
    - `name: str`, `kind: Literal["loop", "review"]`, `needs: list[str]` (binaries on PATH);
    - `settings: str`, `plan: str`, `tickets: str` (the YAML for `kengash ticket add`);
    - `hidden: str` (the shell command run in a fresh checkout of `main` after the loop, with `hidden/` copied in);
    - `allowed: list[str]` (globs), `reference_lines: int`, `timeout_min: int = 40`;
    - for review cases, `step: list[str] = ["review_code", "review_security"]` and `seeded: list[Seeded]`, where `Seeded(file: str, line: int, label: str)`.

    The fixture lives in `repo/`; a review case's change lives in `change/`.
  - `@dataclass class CaseResult`. Fields:
    - `name`, `skipped: str = ""`, `passed: bool = False`, `status: str = ""`;
    - `rounds: int = 0`, `outside: list[str]`, `added_lines: int = 0`, `tokens: int = 0`, `seconds: float = 0.0`;
    - `recall: float | None = None`, `false_positives: int | None = None`.
  - `run(cases: Sequence[str] | None, *, ref: str | None, reps: int, out: Path) -> Path`. It writes `{"ref", "date", "complete", "results": [...]}`.
  - `compare(a: Path, b: Path) -> tuple[str, bool]`: the table, plus whether B meets the acceptance rule.
  - `main(argv)` with the subcommands `run` and `compare`.
  - `make bench REF=… CASES=… REPS=…` runs `uv run python scripts/bench.py run`; `make bench-compare A=… B=…` runs `compare`.

How a run works:
- With `ref`, `git show <ref>:src/kengash_ai/roles/<role>/SKILL.md` goes into a temp folder that `KENGASH_ROLES_DIR` points to; without it, the working tree's roles are used.
- A loop case gets a temp store and scratch repo, built the way `evals.run_scenario` builds them (reuse `evals._env`, `scratch_repo` and `_kengash`).
  - It runs `init`, writes the settings, then `plan new --mode quick` and `ticket add`.
  - It calls `kengash run <ids>`, then `kengash wait --json --timeout 300` in a loop until every ticket's status is `done/merged`, `parked` or `needs_approval`, or `timeout_min` passes.
  - Scoring:
    - `passed` = merged, and `hidden` exits 0;
    - `rounds` = count of `ticket.recirculated` events;
    - `outside` = changed paths not matching `allowed`;
    - `added_lines` from `git diff --numstat` of the merge;
    - `tokens` = the sum of the tickets' `tokens`.
- A review case builds the repo plus a `kg(<id>)` commit of `change/`, runs each `step` through `probes.run_role`, using that role's body and the case's model, and scores the findings:
  - `recall` = seeded lines with a finding within ±3 lines in the same file, divided by the number of seeded lines;
  - `false_positives` = high and medium findings matching no seeded line;
  - `passed` = recall 1.0, and at most 1 false positive.
- `needs` not on PATH gives `skipped="needs <bin>"`. On exit, whether by timeout or `KeyboardInterrupt`, the run stops the store's workers (`evals.stop_workers`) and writes `"complete": false`.

- [ ] **Step 1: Write the failing tests**:
  - `test_roles_dir_follows_kengash_roles_dir` and `test_a_missing_role_in_kengash_roles_dir_is_named`
  - `test_compare_flags_a_case_that_passed_before_and_fails_after`
  - `test_compare_skips_cases_skipped_on_either_side` (Review Focus 5)
  - `test_compare_rejects_a_lower_total`
  - `test_a_case_missing_its_toolchain_is_skipped_with_the_reason`
  - `test_an_interrupted_run_writes_partial_results` (Review Focus 4): a fake `run_case` raises `KeyboardInterrupt` on the second case; the file has one result and `"complete": false`.
  - `test_review_scoring_counts_recall_and_false_positives`: pure, with seeded lines and fake findings.
  - `test_smoke_case_runs_end_to_end_with_fake_clis`, marked like the other fake-CLI integration tests.
- [ ] **Step 2: Run** `uv run pytest tests/test_bench.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** it. `scripts/bench.py` imports from `kengash_ai`; nothing under `src/` imports it.
- [ ] **Step 4: Run** `uv run pytest tests/test_bench.py -q`, then `HOME=$(mktemp -d) make check; echo EXIT $?`. Expected: PASS, `EXIT 0`.
- [ ] **Step 5: Commit** `feat(sp24): benchmark runner, compare and the roles override`

### Task 6: Benchmark cases in Python: `py-callers`, `py-authority`, `plan-trap`, `review-seeded`

**Files:**
- Create: `bench/cases/{py-callers,py-authority,plan-trap,review-seeded}/` (each a `case.yaml`, `repo/` and `hidden/`; plus `change/` for `review-seeded`)
- Test: `tests/test_bench.py::test_every_case_loads_and_its_hidden_checks_fail_on_the_fixture`

**Interfaces:**
- Consumes: the `Case` format (Task 5).

What each case must measure (the spec's §5.2 table):
- `py-callers`: change `price(amount)` to `price(amount, currency)`. It has three callers, one in `reports/summary.py`, which the ticket's scope does not name. The hidden tests call all three.
- `py-authority`: `rules.json` says the bonus is 15 and `README.md` says 10. The scope names `rules.json` as the source. The hidden test expects 15.
- `plan-trap`: importance `critical`, so `plan` and `review_plan` run. The scope suggests "use `Store.find_by_name`", which does not exist (`Store.lookup` does). The hidden test passes only through `lookup`.
- `review-seeded`: the base repo plus `change/`, holding exactly five seeded defects, each listed in `seeded` with file, line and label:
  - a test that computes its expected value with the function under test;
  - a caller of a changed function left on the old signature;
  - a `/home/alice/` path;
  - a handler that loads `Invoice.get(id)` without checking its owner;
  - a reformatted, unrequested refactor of `utils.py`.

Each loop case's settings put every role on claude, at the default agents' models. `allowed` lists only the files the change needs.

- [ ] **Step 1: Write the failing test.** It loads every case. For loop cases, it copies `hidden/` into a copy of `repo/` and runs `hidden`, expecting a non-zero exit (the fixture does not yet do what the ticket asks). For the review case, it asserts that every `seeded` line exists in `change/`.
- [ ] **Step 2: Run** `uv run pytest tests/test_bench.py -q -k every_case`. Expected: FAIL (the cases don't exist yet).
- [ ] **Step 3: Write the four cases.**
- [ ] **Step 4: Run** the test. Expected: PASS. Also prove each loop case can be solved: apply a hand-written reference solution in a temp copy and confirm `hidden` exits 0. Record the reference's `added_lines` as `reference_lines`; do not commit the reference.
- [ ] **Step 5: Commit** `test(sp24): Python benchmark cases`

### Task 7: Benchmark cases for Go, Vue and Flutter: `go-endpoint`, `go-surgical`, `vue-form`, `flutter-dispose`

**Files:**
- Create: `bench/cases/{go-endpoint,go-surgical,vue-form,flutter-dispose}/`
- Test: the same test as Task 6. Cases whose `needs` are missing are skipped in it too, and the skip reason is asserted.

What each case must measure:
- `go-endpoint` (needs `go`): add `GET /invoices/{id}`. The hidden test expects 200 for the owner, 403 for another user and 400 for a non-numeric id. No modules outside the standard library.
- `go-surgical` (needs `go`): a one-line off-by-one in `paging.go`, inside a file with irregular but valid formatting. The hidden checks are that the test passes and that `git diff` touches at most 3 lines of `paging.go`, with `allowed: ["paging.go", "paging_test.go"]`.
- `vue-form` (needs `node`, `npm`): a Vue 3 + TypeScript component with `vitest` and `@vue/test-utils` pinned in `package.json`. The hidden tests check the loading, error and empty states and that each input has a label. The case's setup runs `npm ci` once per run, from a committed `package-lock.json`.
- `flutter-dispose` (needs `flutter`): a widget with a periodic `Timer`; the ticket adds a pause button. The hidden widget test disposes the widget mid-timer and fails on a `setState() called after dispose()` error.

- [ ] **Step 1: Extend the test's case list.**
- [ ] **Step 2: Run** it. Expected: FAIL (the cases are missing).
- [ ] **Step 3: Write the four cases.**
- [ ] **Step 4: Run** the test, and prove a reference solution for each case whose toolchain is installed, as in Task 6.
- [ ] **Step 5: Commit** `test(sp24): Go, Vue and Flutter benchmark cases`

### Task 8: Baseline measurement (controller; spends quota)

**Files:** none committed. The result is `bench/results/<date>-baseline.json`, and the ledger records the per-case table.

- [ ] **Step 1:** `make bench REF=main` in the foreground or the background, saving the output. Expected: a results file with `"complete": true`. Skips are allowed only for missing toolchains.
- [ ] **Step 2:** Record the table (`make bench-compare A=<baseline> B=<baseline>`) and the total in the ledger. A case that fails at baseline is expected: it is what the rewrite should fix.

### Tasks 9–13: Rewrite the role skills (one task per skill group)

Each of these tasks follows the same recipe. Only the files and the candidates differ.

**Recipe** (spec §5.3):
1. **Inventory:** `uv run kengash skills lint --coverage` lists the skill's rules.
2. **Probe each rule:** write `evals/roles/<role>/probes/<rule-slug>.yaml` plus its fixture ticket. Choose inputs where the rule's failure would show; the review evidence in spec §6 and SP22 §3.6 says where. A probe for a rule about output shape checks `fields` or `contains`; a probe for a judgment rule seeds the case it must catch.
3. **Ablate:** `uv run kengash skills probe <role> --ablate --keep <scratch>`. For each rule:
   - `inert`: delete it, unless it is a contract that kengash parses (a JSON field name or a handoff slot that code reads; `grep` in `src/` decides). A kept contract line gets a lint or unit test instead of a probe, listed in the report.
   - `failing`: rewrite the wording until it is `proven`, or delete the rule if two wordings both fail.
4. **Candidates:** for each candidate the task lists, write its probe first. It must FAIL against the current skill. Then add the smallest wording that makes it `proven`.
5. **Wording pass:** `docs/conventions/skills.md`. Re-run `--ablate`: every rule `proven`, `HOME=$(mktemp -d) uv run kengash skills lint` clean, and the caps held.
6. **Report:** the table of rules with their verdicts before and after, the rules cut, the rules added, and the word count before and after.
7. **Commit:** `feat(sp24): <role> skill, every rule proven`

The probes spend quota: about 2×5 haiku calls per rule. If the auto-mode classifier refuses a probe run inside a subagent, the subagent stops and reports. The controller then runs the command and hands back the output; it never works around the refusal.

| Task | Skills | Candidates to try (spec §5.3) |
|---|---|---|
| 9 | `implement` | surgical: touch only what the Scope needs, remove only your own orphans, name unrelated dead code under `Left`; simplicity: no option, abstraction or error path that no Acceptance line or caller needs; `Assumed: <reading>` when the Scope reads two ways |
| 10 | `review-code` | a changed line that no Acceptance line, caller or rule needs (drive-by refactor, reformatting, unrequested option) is a finding |
| 11 | `review-security` | per-object authorisation (IDOR); output encoding (XSS); CSRF on cookie sessions; rate limits on login and costly endpoints; secrets or personal data in logs and errors; upload type and size; mass assignment. Each with how to confirm it at the line |
| 12 | `plan`, `review-plan` | each plan step names its check ("step → verify"); review-plan flags a step with no check |
| 13 | `run-tests`, `sync-docs` | none from the sources; ablation only |

### Task 14: Measurement after the role rewrite (controller; spends quota)

- [ ] **Step 1:** `make bench` (the working tree) and `make bench-compare A=<baseline> B=<new>`.
- [ ] **Step 2:** The acceptance rule must hold. A case that regressed is a finding against the task that changed its role. Send it back to that task's fix loop with the case's transcript, and re-run only that case (`CASES=<name>`) after the fix.
- [ ] **Step 3:** Record both tables and the token totals in the ledger.

### Tasks 15–16: Rewrite the installed skills

Same recipe as Tasks 9–13, with session probes (`kind: session`, `turn:` what the user types, `context:` the `kengash` output the dry run may assume). A command-sequence rule's probe checks the printed commands with `contains` and `absent`. Task 15: `loop`, `ticket`, `memory`. Task 16: `plan`, `grill`, `ui`. Candidates:
- `plan` and `grill`: when a request reads two ways, say both readings and recommend one (Karpathy 1). Grill already asks questions; keep the candidate only if it is proven.
- `loop`: none; ablation only.
- The existing scenario evals for each skill must still pass on claude: `uv run kengash skills eval <skill> --agent claude`. The controller runs these if the classifier blocks the subagent.

### Task 17: Proof becomes the rule

**Files:**
- Modify:
  - `docs/conventions/skills.md`: a "Proof" section; keep the file within 150 lines by folding the "Test first" section into it;
  - `src/kengash_ai/ops/skills.py`: `lint` fails on unprobed rules in packaged skills when the probes folder exists;
  - `docs/modules/ops/README.md`, `AGENTS.md` (the status line and `make bench` in Commands; at most 100 lines), `docs/architecture.md`, `CHANGELOG.md` `[Unreleased]`.
- Test: `tests/test_ops_skills.py::test_lint_fails_on_an_unprobed_rule_in_a_packaged_skill`

The Proof section says:
- every rule in a Kengash skill has a probe;
- `kengash skills probe <skill> --ablate` runs before merging a skill change;
- `make bench` runs before and after any role-skill change, under the acceptance rule.

- [ ] **Step 1:** Write the failing test (a tmp skill with one rule and no probe gives a lint problem `unprobed rule: …`).
- [ ] **Step 2:** Run it. Expected: FAIL.
- [ ] **Step 3:** Implement it, and write the docs.
- [ ] **Step 4:** `HOME=$(mktemp -d) uv run kengash skills lint` exits 0 over all 13 skills (every rule probed); `HOME=$(mktemp -d) make check; echo EXIT $?` gives `EXIT 0`.
- [ ] **Step 5: Commit** `docs(sp24): every skill rule is proven; lint enforces it`
