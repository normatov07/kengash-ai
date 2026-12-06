# roles

## Purpose

Role skills, data only (system spec §8.2; SP4 spec decision 3): the instructions a worker session gets for its step. `plan`, `review-plan`, `implement`, `review-code`, `review-security`, `run-tests`, `sync-docs`, each `roles/<role>/SKILL.md` with Agent Skills frontmatter (`name`, `description`, `metadata: {source: kengash-ai}`).

## Interface

- A new session gets the body, without its frontmatter: claude through `--append-system-prompt`, other CLIs prepended to the prompt (`ops.prompts.role_skill`).
- Lookup: `projects/<slug>/roles/<role>/SKILL.md` → `defaults/roles/<role>/SKILL.md` → the package (`ops.skills.role_text`).
- `kengash init` seeds every package role missing from `defaults/roles/` and never overwrites one (`store.seed`).

## Invariants

- Never installed into agents; only workers read them.
- Each stays within the skill caps (80 lines, 400 words) and ends on the JSON reply its step's schema expects.
- `name` equals the folder.

## Changes

- 2026-12-06: `implement` answers every open finding in `replies` (`fixed` or `disputed`) and adds a `comment` only for what the next agent must know; `review-*` give `why` and a 3-word-plus `fix` on blocking findings, a `verdicts` entry for every open finding in the ticket's thread, and on a re-review raise new blocking findings only in the fix's files or at high (SP23).
- 2026-11-09: the planner keeps and the reviewer checks `Provides` lines (SP20).
- 2026-11-09: the plan reviewer checks Lasting decisions; worker decisions stay under 20 words (SP18).
- 2026-11-08: `implement` runs checks when its tools allow and never writes `BLOCKED` for a refused command (eval `loop/parallel`); `review-security`, like `review-code`, uses `line` 0 for something missing (SP17 review).
- 2026-11-08: `implement`: works from `## Files`, runs only its own test files in the foreground, never polls; `plan`: names only paths it has seen, fills `parts` over the file limit; `review-code` and `review-plan`: the handoff or plan is the author's claim, findings name what was read; low findings never fail a review (SP17).
- 2026-11-07: review-code strikes a proposed decision with a low finding whose `file` is `DECISIONS` and `line` its number (SP16 review).
- 2026-11-07: plan replies name `files` (they narrow the ticket's touches) and `decisions`; implement replies may propose `decisions`; review-code makes a Decisions line that is not lasting, or contradicts the Memory, a finding (SP16).
- 2026-11-07: `implement` and `plan` templates no longer carry a `BLOCKED: <…>` placeholder line, which invited `BLOCKED: none` (SP15 review).
- 2026-11-07: `implement` runs the prompt's Checks before replying, fixes what Check output names when sent back, reports `Checked:` honestly (`checks not run`), and writes `BLOCKED: <what>` for what only the user can give; `plan` adds a `BLOCKED:` line for work that cannot be done without the user (SP15; haiku dry runs: old skill 0/3 gate lines and one claimed check, new 3/3 and 0/3 on a feasible fix).
- 2026-10-26: role skills say kengash commits after the step (SP8).
- 2026-10-26: reviewers read `kg(<ticket id>)` commit subjects (`hrn(` before 0.2.0) (SP8).
- 2026-10-26: the package is `kengash_ai` (the app is Kengash AI, distributed as `kengash-ai`; SP7 spec decision 16).
- 2026-10-23: the seven role skills (SP4 M1).
- 2026-12-04: `implement` plans first when the Handoff holds no plan, and its handoff opens with `Plan:` lines, at most 40 lines (SP22).
- 2026-12-04: `implement`, `plan`, `review-code` and `review-plan` rewritten from the review evidence: authority file, tests with independent expected values, callers found and listed (`Callers:` slot), reviewers on two axes (Acceptance and the repo's `AGENTS.md`/`CLAUDE.md`) who verify each finding at its line, planned tests checked to pass by construction (SP22 spec §3.6).
- 2026-12-04: `implement` keeps to the plan's files and the callers it finds, and stays on the ticket's branch with its work uncommitted; `review-code` checks callers in any file and calls pre-existing only what the branch did not cause (SP22 review).
