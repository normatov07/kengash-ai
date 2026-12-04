# SP22: Lean pipeline (stop waiting, plan once, measure lead time)

Status: draft 2026-12-04, from the user's request for a critical review ("why our harness is too weak and developing with this tool takes too long", "we can accept the best practices even by breaking our current rules", "make our app use multiple agents together with best practices"). Decisions marked *(call)* are the builder's; the user may veto any of them.

## 1. Evidence: where the time goes

Source: `~/.kengash/journal` (2026-11-06 → 2026-12-03, 1,259 events, mostly chess-samurai), `kengash stats --days 40`, and the code.

| Measure | Value |
|---|---|
| Tickets merged | 21; 6 passed every step on the first loop (29%) |
| Active step time | ~877 worker-minutes; implement steps are 80% of it |
| Waiting on the user at gates | ~2,510 min (42 h): token cap 1,295, `blocked:` 911, loop cap 304 |
| Waiting on a subscription limit | ~3,160 min (53 h), two tickets; `kengash stats` reports **0** (bug, §3.1) |
| Claim → merge, median ticket | 49 min, with 10 min to 35 min of real work; tails of 500–1,393 min |
| Per-ticket planning on opus | plan + review_plan = 79 min and 15.2M tokens, 62% of the Claude tokens workers spent; review_plan failed 11 of 32 |
| Implementer gemini-3.8-flash-high | 37 runs, median 386 s, 398M tokens (10.8M per run), next review passed 10 of 24 |
| Implementer claude/sonnet | 5 runs, median 191 s, 4.6M tokens, next review passed 5 of 5 |
| Crashes from dead model names | 4 (`claude-opus-4-6-thinking`, `gemini-3.8-flash-high`); `agy models` now lists only `gemini-4-hydrogen-*`, so chess-samurai's fallback still points at a model that does not exist |
| `blocked:` from denied commands | e17a7ae0 blocked 3× because the worker could not run `git merge` and `python3 tools/design/gen_dart.py` |
| Outcome | 2026-11-12: the user closed 5 tickets as "implemented and verified in-session (no workers)" and has not run a loop since |

Already fixed, not in scope: run_tests failures (27 on 11-07, 1 after SP15's checks inside editing steps) and long `awaiting_merge` waits (before `merge.mode: auto`).

Diagnosis. Work is a small share of the lead time. The waits are human gates, the subscription limit, and handoff losses between cold sessions. Theory of Constraints (Goldratt, *The Goal*) and Reinertsen's *Principles of Product Development Flow* both say to fix the queue in front of the bottleneck before speeding up the work. Here the bottleneck is the absent user and the shared 5-hour window.

## 2. Research that shapes the design

| Source | Finding we use |
|---|---|
| Cognition, "Don't build multi-agents" (2025) and "Multi-agents: what's actually working" (2026-04) | Share context; actions carry implicit decisions. Writes stay single-threaded. What works: a clean-context reviewer, read-only helpers, a stronger "smart friend" on escalation |
| Anthropic, "Harness design for long-running apps" (2026-03) | Keep the planner for the whole job and an independent, skeptical evaluator. On stronger models, drop per-sprint ceremony. "Every component encodes an assumption about what the model can't do"; remove one at a time and measure |
| Anthropic, "Effective harnesses for long-running agents" (2025-11) | One feature per fresh session, with progress files and git as the handoff. A reset beats compaction for a stuck agent |
| Anthropic, "Harnessing Claude's intelligence" (2026-04) | Ask what the harness can stop doing. Use a classifier (auto mode) instead of a long list of hand-made permission rules |
| Anthropic, multi-agent research system (2025) | Token use explains most of the quality variance; multi-agent runs cost ~15× chat. Spend tokens where they buy quality (review), not on repeated cold starts |
| Specification Gap (arXiv 2603.24284) | Two agents fell from 58% to 25% as the spec thinned; one agent from 89% to 56%. Exact contracts matter; a 15-line plan handoff is a thin spec |
| MAST (arXiv 2503.13657, NeurIPS 2025) | 14 multi-agent failure modes in 3 groups: specification, inter-agent misalignment, verification. Most are system-design faults, not prompt faults |
| Superpowers 6 (blog.fsck.com, 2026-06) | Scripts beat prose (a pre-built review package saved ~10% tokens and time). Combine reviewers. Pick the model per task, and count turns: "the cheapest models routinely take 2-3× the turns". Rulings, not stalls: a running plan never waits on a human |
| Matt Pocock's skills (github.com/mattpocock/skills) | Grill first; tickets as tracer-bullet slices that fit one fresh context, with blocking edges and a frontier; TDD at seams agreed up front, one vertical slice at a time; a whole spec on one integration branch |
| Claude Code docs: agent teams, auto mode, costs | Teams do not run under `claude -p`, so workers cannot use them. `claude -p --permission-mode auto` works headless, with inline `autoMode.environment`. Narrow allow rules still apply; teams use ~7× tokens |
| Aider architect/editor results | A planner/editor split helps only some model pairs, and costs latency |

What this means for "multiple agents together": parallelism stays at the ticket level (one writer per worktree, path claims), and within a ticket the extra agents add judgment (independent review, escalation), not more writers. Kengash already does the first. SP22 removes the cold-session handoffs and human waits. SP24 adds parallel reviewers.

### 2.1 Superpowers and Matt Pocock: what to keep and what to beat

Superpowers does well: fresh context per task, scripts for briefs and review packages, a ledger that survives compaction, explicit models per subagent, a fix-loop cap that escalates a tier, and rulings over stalls. Its weak points: one writer at a time by rule, everything inside one interactive session and its 5-hour window, ceremony that costs more than the work on small tasks (one user measured 1.48M tokens vs 588k), and process held by prose discipline rather than code.

Matt Pocock's skills do well: grilling, tracer-bullet tickets, seams-first TDD, small composable skills, deep modules. Their weak points: no execution engine, state or quota awareness, and a human in every loop.

Kengash already wins on deterministic state (the CLI and the store), worktrees, cross-provider fallback, path claims, a merge queue and shared memory. It loses on ceremony per ticket and on stopping for people.

## 3. Design

### 3.1 Measure lead time, and fix the quota counter

- The worker journals `step.quota_resume` when a quota wait ends, and only then (a wait for a provider slot is no quota wait). Today it never does, so `stats` reports 0 quota minutes, and the step's later work time is lost. A step that starts again closes a wait its dead worker left open, with no minutes.
- `kengash stats` adds one line per window: `lead time: median <m> min per merged ticket; work <a>%, gates <b>%, quota <c>%, other <d>%`. It is computed per merged ticket from its first `ticket.claimed` to `ticket.merged`. Work is each step's time from `step.start` to `step.end` (its fix turns and checks included) less its quota wait; gates are `needs_approval`, `stalled` or `parked` until the next move; quota is quota wait until resume. `--json` carries the same numbers as `lead`, with the percentages as `shares`. A park counts as the gate `parked`.

### 3.2 Catch dead models before they crash a ticket

- `kengash doctor` checks every model a switched-on agent names in `cli`, `fallback`, `escalate` and `by_importance`. Claude takes its aliases (`opusplan` and `default` too) or a full `claude-…` id, each with an optional `[1m]` suffix. A CLI with a live list (`agy models`) must list the model. An empty live list (not signed in) proves nothing and is not reported. A provider that only an `escalate` list names is a warning when it cannot run, never a block: the agent's own chain runs instead. Doctor detects each provider once for both checks.
- At run time, an "unknown model" reply is the error kind `model`. The fallback chain moves past it, like `rate_limit`, instead of failing the ticket.

### 3.3 Workers run routine commands without asking: Claude auto mode

- `providers.claude.permission: auto | allowlist`, default `auto` *(call)*. Editing steps run `claude -p --permission-mode auto`, with the narrow allow rules kept (they skip the classifier) and an inline `--settings` whose `autoMode.environment` keeps `$defaults` and adds the ticket's worktree as trusted: editing, the project's scripts, and git that reads, stages, commits or merges into the current branch are routine; switching branches, reset, rebase, stash, deleting a branch and push are not. Read-only steps keep `dontAsk` with the read tools.
- `bypass_permissions` stays opt-in. `doctor` warns when Claude Code is older than 2.1.283.
- Codex and agy are unchanged; agy keeps its `command(...)` rules.

### 3.4 Plan once: simple and standard tickets build in one session

- New seeded workflows *(call)*: `simple: [implement, review_code]`, `standard: [implement, review_code]`, `critical: [plan, review_plan, implement, review_code, security]`. The whole-plan review (`kengash plan review`) and the ticket's `provides` contracts stay the spec. The implementer reads the code, plans, and builds in one session, so no handoff loses context.
- When the Handoff holds no plan, the implementer writes its plan as the first lines of its handoff (`Plan:` files, interfaces, tests) and then implements, tests first.
- The handoff cap rises from 15 to 40 lines. Role skills may be 150 lines and 1,200 words; `skill.max_lines` and `skill.max_words` default to 150 and 1,200. The rule that conductor-facing text stays short is unchanged: installed skills keep their present size. *(call; Anthropic's ceiling is 500 lines / 5k tokens.)*
- `doctor --fix` updates the old seeded values in a scope's own file: `skill.max_lines: 80`, `skill.max_words: 400`, and `simple`/`standard` workflows that start with the old `plan` (and `review_plan`) steps. It drops only those steps and their `on_fail` entries, and keeps the rest (such as `run_tests`). Doctor's note says so before `--fix`. An open ticket left at a dropped `plan` or `review_plan` step starts at its workflow's first step, where the implementer plans.

### 3.5 Rulings, not stalls: escalate, then park

- `loop_at_cap: escalate | ask | park`, default `escalate` in every mode *(call; reverses SP21's one remaining question)*. The legacy `loop_ask_at_cap: false` means `park`. `true` was the seed, so it means the default.
- `escalate` applies at the loop cap, a stall, plan review out of rounds, or a merge send-back (a failing check or a conflict) at the loop cap, once per ticket. Kengash adds `loop_grant` loops and routes to the failing step's `on_fail` target with its counters cleared, in a **fresh session** for that role (a context reset). The role's `escalate` model runs it when one is set. Journal: `ticket.escalated`.
- The second time a ticket hits one of these limits, it is parked (`in_queue/parked`, with `approval: loop_cap` kept) and the user is notified. Its paths and slot are released, so independent tickets go on. `kengash approve <id> --loops N` restarts a ticket parked this way.
- `kengash wait` reports `ticket.parked`. The loop skill in Auto mode asks nothing; in every mode it lists parked and `blocked:` tickets in its final report. The Ticket screen offers `Grant +N loops` on a ticket parked at its cap, and its timeline shows `ticket.escalated` and `ticket.parked`.

### 3.6 Skills rewritten from the review evidence

The user asked for a deep rewrite of our skills ("analyse deeply, determine missing and weak points, implement using best practices"). Evidence: the 146 findings of failing reviews in `~/.kengash/runtime/logs`. The same defect classes recur, and no role skill names them:

| Defect class (example tickets) | Skill gap |
|---|---|
| Built against the wrong source of truth; the tests asserted the same wrong source (b5a304e1: GDD prose instead of `design/spec/captures.json`) | implement and plan never ask which file is the authority |
| Tautological or self-fulfilling tests: a test regenerates the files it then checks, rewrites tracked PNGs, hardcodes `/home/<user>/…` (b5a304e1, 285cda47, 244385a8) | "write the tests first" says nothing about what a good test is |
| An Acceptance line only claimed in the handoff, with no test (38ea90ec, e17a7ae0) | no rule ties each Acceptance line to a test or a named check |
| Callers of a changed interface left behind (ef72ed0e puzzle arena, e17a7ae0 `Camera3D`) | no "find every caller" step |
| Plans calling methods that do not exist, and planned tests that cannot pass by construction (38ea90ec, 8b62176e) | the planner and plan reviewer do not check test setup against the code path |
| Units mixed, state not reset, async callbacks after dispose (6baf1f3a, 38ea90ec) | nothing points the reviewer at lifecycle and units |

Writing rules adopted: Anthropic's skill-authoring guide (add only what the model lacks; low freedom for fragile command sequences, high freedom for judgment; checkable steps; templates for machine-read output; one term per concept) and its prompting guide (say what to do, not what to avoid; give the reason in a clause; soften "CRITICAL/MUST" emphasis, which newer models over-apply; ask for general solutions, not ones hard-coded to tests; "never speculate about code you have not opened"). Also Matt Pocock's `tdd`, `code-review`, `grilling` and `writing-for-agents` (tests through public interfaces with independent expected values; two review axes, spec and standards; a question frontier whose questions are worded so "yes" accepts the recommendation), the Claude Code `code-review` recipe (verify each finding before reporting; pre-existing, linter and style issues are not findings), and Superpowers' "match the form to the failure" (a recipe or a required template slot beats a prohibition list).

Changes:
- `implement`: the plan-first rule (§3.4), and the authority file named and used. Each Acceptance line is proved by a test or a named check. Tests go through public interfaces, take expected values from the authority (never recomputed by the code under test), write no tracked file, and carry no machine-specific path. Every caller of a changed name is found and updated. The solution is general, not shaped to the tests; a wrong test is reported, not bent around. After a second send-back, build a reproducer first, then change one thing at a time. The handoff template gains `Plan:` and `Callers:` slots.
- `plan` (critical tickets now): the authority file; each test's setup must reach the code path it proves, with independent expected values; new interfaces marked `new`; a `Callers:` line.
- `review-code`: two axes, Acceptance and contracts, and the repo's own rules (`AGENTS.md`, `CLAUDE.md`), quoted. A skeptical stance. Each finding is verified at its line before it is reported. A checklist of the defect classes above. Pre-existing, linter-caught and style issues are not findings.
- `review-plan`: planned tests can pass by construction; every named symbol exists or is marked `new`; callers are covered.
- `grill`: questions whose prerequisites are settled come first, each worded so "yes" accepts the recommendation; facts are looked up, never asked.
- `ticket`: a prefactor slice comes first when the change needs one ("make the change easy, then make the easy change"); each Acceptance line names the value or file that proves it.
- `docs/conventions/skills.md` gains these writing rules.

Tests: pytest checks of the required slots (`Plan:`, `Callers:`, the 40-line handoff) and of the lint caps. Wording micro-tests (5 reps against the old skill as control, one fresh `claude -p` sample per call) on two seeded scenarios: a reviewer given a diff holding a tautological test, a missed caller and a hardcoded home path; and an implementer's dry-run plan for a change with two callers and an authority file. `make evals` for the conductor skills.

## 4. Non-goals

Parallel reviewers, review packets, `--effort` per role, quota-aware routing, an integration branch per plan, a conductor-free loop, and the replay benchmark: see §6. Codex changes. A daemon (hard rule 7 stands).

## 5. Testing

Unit tests per section in `tests/test_sp22_lean.py`. Live checks (spends quota, `make live`): one `claude -p --permission-mode auto` editing call in a temporary git worktree, which must run `python3 tools/x.py` and `git merge --no-edit <branch>`. `make evals` covers the loop skill's Auto-mode wording.

## 6. Roadmap after SP22 (each gets its own spec)

| SP | Name | Contents | Evidence |
|---|---|---|---|
| 23 | Quota-aware routing | `--effort` per role and importance; the reviewer's model by importance; implementer choice from `stats` first-pass rates; spread work to another provider when a 5-hour window runs low; a per-plan budget forecast | 53 h of quota waits; review is <2% of tokens |
| 24 | Parallel review | `review_code` and `security` run at once in clean contexts; kengash writes one review packet file (diff, acceptance, handoff, contracts) that reviewers read in one call | Superpowers 6 (−10%); Cognition clean-context reviewer |
| 25 | Bench and retro | A `make bench` replay of 5 fixed tickets on a fixture repo, with stats before and after; one-component-at-a-time ablations; a `/kengash:retro` skill that turns `stats` and review findings into settings changes | Anthropic ablation advice; Superpowers autoresearch; Matt Pocock `retro` |
| 26 | One branch per plan | Merges land on `kengash/<plan>`; one PR per plan; the loop runs through the relay with no conductor polling and reports once | Matt Pocock `implement-spec`; conductor tokens share the 5-hour window |

## 7. Sources

platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices · github.com/mattpocock/skills (tdd, code-review, grilling, writing-for-agents, implement-spec, diagnosing-bugs) · Claude Code `code-review` plugin · anthropic.com/engineering/effective-harnesses-for-long-running-agents · anthropic.com/engineering/harness-design-long-running-apps · claude.com/resources/articles/harnessing-claudes-intelligence · anthropic.com/engineering/multi-agent-research-system · cognition.com/blog/dont-build-multi-agents · cognition.com/blog/multi-agents-working · arxiv.org/abs/2603.24284 · arxiv.org/abs/2503.13657 · blog.fsck.com/2026/06/15/Superpowers-6/ · github.com/mattpocock/skills · code.claude.com/docs/en/agent-teams · code.claude.com/docs/en/auto-mode · code.claude.com/docs/en/costs · platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices · aider.chat/2024/09/26/architect.html · Goldratt, *The Goal* · Reinertsen, *The Principles of Product Development Flow* · Forsgren, Humble, Kim, *Accelerate* · Ousterhout, *A Philosophy of Software Design*
