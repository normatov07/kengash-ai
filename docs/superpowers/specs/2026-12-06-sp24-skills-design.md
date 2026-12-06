# SP24: Skills that prove every line — design

Status: draft for the user's review, 2026-12-06. Part B of the 2026-12-04 request (A = SP23 run modes, done in 0.9.0; C+D = SP25 Multica).

## 1. Intent

The user wants every agent Kengash drives to work at top quality, with instructions that are "clear and detailed but not too long". Their rule for every skill, in their words: "if I remove one line of skill and it does not change quality, it should be removed; if I add one line and it increases quality, it should be added". So this sub-project is as much about measuring skills as about writing them: a line stays only when a test shows the agent does worse without it.

The request also names sources to learn from and beat (Karpathy's guidelines, which the user asked to study deeply; superpowers; ECC; aihero; awesome-claude-skills; the MCP servers repo; REA), and new skills: reverse engineering (modelled on REA, but lean), backend, frontend and mobile.

## 2. Goals, non-goals, anti-goals

Goals:
1. Every instruction in every Kengash skill (6 installed, 7 role skills, and the new ones) has a test that fails without it, or is cut.
2. A benchmark of real tickets shows the rewritten role skills do at least as well as today's on every case, and better overall.
3. A `reverse` skill, installed with the current skills, plus a few `kengash re` tools that do the mechanical steps.
4. Optional `backend`, `frontend` and `mobile` skills the user installs on purpose; once installed, the agent loads them when a task needs them, like any other skill.

Non-goals:
- Bundling or reimplementing REA (the user: "too advanced… gets too complicated"). Our skill uses REA's tools when the user has them installed, and nothing else depends on it.
- Kengash injecting domain skills into prompts, or loading them into background workers. User's decision (2026-12-06, option B): workers keep skipping the user's skills unless `providers.<agent>.user_config: true`, as today.
- Changing workflows, steps, run modes or the UI.
- SP25 (Multica ideas and UI).

Anti-goals (a failure even if everything "works"):
- Skills that grow longer without proof, or rules that restate what models already do unprompted.
- Domain skills that read like a framework tutorial, or that lock their main text to one framework.
- Reverse-engineering tools that run the target, or that make copying third-party code or assets easy. Rebuilding is clean-room: describe behaviour and design, write our own code.

## 3. Decisions taken with the user

| # | Decision | When |
|---|---|---|
| D1 | REA is too advanced to adopt whole: write the skill and a few important tools, with minimal changes to Kengash | 2026-12-06 |
| D2 | `reverse` installs automatically with the current skills; `backend`, `frontend` and `mobile` are optional, installed by the user, chosen by the agent like any other skill. This keeps Kengash open to other libraries' skills | 2026-12-06 |
| D3 | Proof: per-rule probes, an ablation command, and a real-ticket benchmark (option iii); the user accepts its quota cost (about 16 ticket runs per measurement, 3–4 measurements) | 2026-12-06 |
| D4 | Background workers do not load installed skills by default (option B); `user_config: true` remains the only way | 2026-12-06 |

## 4. Approaches considered

**How domain skills reach agents.** (A) Kengash detects the stack and injects a guide into implement and review prompts: reliable on every agent and mode, but hidden from the user's own choices. (B) Installed skills the agent loads by description: open to other skill libraries, cheap, but loading depends on the description. (C) Both from one source. The user chose B for backend, frontend and mobile, with `reverse` always installed (D2).

**How to prove each line.** (i) Judgment only: cheap, unproven. (ii) A probe per rule plus ablation: cheap (cheapest model, tool-less), proves wording, but not that real tickets get better. (iii) (ii) plus a benchmark of real tickets through the real pipeline: the only way to show role skills improve on real work. The user chose (iii) (D3).

**RE tooling.** (a) Adopt REA (Node, about 200 MB, many engines): rejected by D1. (b) Scripts inside the skill folder: paths differ per agent and install route, and each agent asks permission for `python3 <path>`. (c) `kengash re` verbs: one tested implementation, the same spelling on every agent, checked by `kengash skills lint`, and in line with the architecture (skills conduct, the CLI does mechanical steps). **Chosen: (c)**, my call.

## 5. Design

### 5.1 Probes and ablation (the per-line proof)

A **rule** is one instruction: a numbered or bulleted item, or a sentence in prose that tells the agent to do something. Headings, output templates and command spellings are proven by lint and evals instead.

A **probe** proves one rule. Probes live in `evals/<skill>/probes/<name>.yaml` for installed skills and `evals/roles/<role>/probes/<name>.yaml` for role skills:

```yaml
skill: implement                 # or a role name; roles resolve to src/kengash_ai/roles/
rule: "Every caller of a changed name"   # an exact phrase of the rule; lint fails when it is gone
prompt: probes/callers.md        # the input: a worker prompt or a user turn, with fixture files inlined
expect:                          # deterministic checks on each sample's output
  json: {"handoff": {contains: ["Callers:", "billing.py", "report.py"]}}
  absent: ["none outside this change"]
reps: 5                          # fresh samples per variant
```

- Each sample is one fresh call through the existing adapters, so a probe costs cents, not a ticket run. A role probe runs as a read-only worker call (`profile="read_only"`) in a scratch git repo; a session probe (an installed skill) is tool-less on claude. The default is claude's cheapest model (haiku); `--agent` and `--model` override it. A rule that only a weaker model needs is still a rule, so the default stays cheap.
- A role probe's input is the real worker prompt: kengash's own prompt builder renders it from a fixture ticket (Scope, Acceptance, Handoff, Findings, Files) named in the probe, so a probe tests the skill in the context workers really see. An installed skill's probe sends a user turn and asks for a dry run that prints the commands it would run, as the SP22 micro-tests did.
- **Proven**: the rule passes in at least 4 of 5 samples with the skill as written and in at most 2 of 5 without the rule. **Inert**: no such difference. An inert rule is cut unless the benchmark shows a loss without it.
- New verb `kengash skills probe <skill> [--ablate] [--agent A] [--reps N]`. Without `--ablate` it runs every probe against the skill as written. With `--ablate` it also runs each probe with its rule removed (the list item, or the sentence holding the phrase), and prints one row per rule: rule, passes with, passes without, and the verdict `proven`, `inert` or `failing`.
- `kengash skills lint` (no quota) fails when a probe's `rule` phrase no longer appears in its skill. With `--coverage` it lists the rules that have no probe.
- Like evals, probes and the benchmark spend quota and never run in `make check`. Unit tests cover the runner, the ablation cut and the scoring with a fake adapter.

### 5.2 Benchmark (real tickets, before and after)

`bench/` at the repo root is not shipped. Each case is `bench/cases/<case>/case.yaml`, a fixture repo `bench/cases/<case>/repo/`, and hidden checks `bench/cases/<case>/hidden/` (a review case's change is `change/`). The hidden checks are copied in only after the run, as SWE-bench does, so an agent cannot write to them.

- A run creates a temporary store, registers the fixture as a project in team mode, creates the case's ticket (or, for review cases, a prepared branch) and runs the loop headless on the agents and models in the case's settings.
- It scores each case:
  - hidden checks pass;
  - merged or parked;
  - review rounds;
  - files changed outside the case's `allowed` globs (surgical changes);
  - lines added against the reference size;
  - tokens and wall time.
  
  Review cases score findings at their seeded lines (recall) and findings anywhere else (false positives).
- `make bench REF=<git ref>` runs the working tree's kengash with only the role skills (`src/kengash_ai/roles/`) taken from that ref, through `KENGASH_ROLES_DIR`, so a comparison measures skills and nothing else. Installed skills (`skills/`) are not swapped: the benchmark drives workers, which use only role skills. The default is the working tree's skills. Results go to `bench/results/<date>-<ref>.json` (git-ignored). `make bench-compare A=<file> B=<file>` prints the table. A case whose toolchain is missing (Flutter, Node, Go) is skipped with the reason, as live tests skip codex.
- Acceptance rule for any role-skill change: no case whose hidden checks passed before fails after, and the total across cases is no worse. Tokens and rounds are reported next to it. Each case runs once per variant by default (`REPS=` to repeat), so the benchmark catches real gains and losses, while keep-or-cut decisions for single rules come from probes.

Cases (8; the builder may swap one for an equal test of the same defect class). Each names the defect class it measures, from the review evidence (SP22 spec §3.6) or a new source:

| Case | Stack | Measures |
|---|---|---|
| `py-callers` | Python | a signature change with three callers, one in a module the ticket does not mention |
| `py-authority` | Python | values in a JSON spec that README prose contradicts |
| `go-endpoint` | Go | a new endpoint with input validation and per-object authorisation (a hidden check expects 403 for another user's object) |
| `go-surgical` | Go | a one-line bug in a messily styled file (hidden check: nothing reformatted, no drive-by refactor) |
| `vue-form` | Vue 3 + TS | a form with loading, error and empty states and labelled inputs (vitest hidden checks) |
| `flutter-dispose` | Flutter | a feature on a widget with a timer (hidden check: no `setState` after dispose) |
| `review-seeded` | Python | review steps only, on a branch with seeded defects: a tautological test, a missed caller, a home-directory path, an IDOR, an unrequested refactor |
| `plan-trap` | Python | plan and plan review on a ticket whose obvious plan calls a method that does not exist |

A baseline measurement of today's skills runs before any rewrite. Then there is one measurement after each skill batch (§7), and a final one.

### 5.3 Rewrite of the existing skills

For each of the 13 skills, in this order: implement, review-code, review-security, plan, review-plan, run-tests, sync-docs; then loop, ticket, plan, grill, memory, ui.

1. Inventory its rules and write a probe for each. RED: the probe must fail with the rule removed, or the rule is marked inert.
2. `kengash skills probe <skill> --ablate`; cut inert rules, then confirm on the benchmark.
3. Try the candidate additions below, each test-first: write its probe, watch it fail against the current skill, add the smallest wording that passes, and keep it only when it is proven.
4. Tighten wording by the rules in `docs/conventions/skills.md`: positive recipes, one term per concept, a reason in a clause, and no CRITICAL or MUST.

Candidate additions, taken from the sources (§6). Each is a hypothesis until its probe and the benchmark prove it:

| Skill | Candidate | Source |
|---|---|---|
| implement | Touch only what the Scope needs: no reformatting, renaming or refactoring it did not ask for; remove only the orphans your change made; name unrelated dead code under `Left` | Karpathy 3 |
| implement | No option, abstraction or error path that no Acceptance line or caller needs | Karpathy 2 |
| implement | When the Scope reads two ways, build the one the Acceptance tests and write `Assumed: <reading>` in the handoff (Auto mode never stops to ask) | Karpathy 1, adapted |
| review-code | A changed line that no Acceptance line, caller or rule needs (a drive-by refactor, reformatting, an unrequested option) is a finding | Karpathy 2–3 |
| plan | Each step names the check that proves it ("step → verify") | Karpathy 4 |
| review-security | Per-object authorisation (IDOR), output encoding (XSS), CSRF on cookie sessions, rate limits on login and costly endpoints, secrets or personal data in logs and errors, upload type and size, mass assignment; each with how to confirm it at the line | ECC security-review |
| review-security | Rate by what an attacker gains, and confirm before reporting (ours already does both; keep only if proven) | ours |

Expected outcome: shorter role skills with every rule proven. The benchmark must hold or improve.

### 5.4 The `reverse` skill and `kengash re`

`skills/reverse/SKILL.md` is model-invoked (no `disable-model-invocation`), installed by `kengash skills install` with the six current skills, and lands in the `kengash` plugin. It targets 200 words, with references loaded per target type:

- **Its description** says when to use it: understanding how a shipped app, site, binary or file format works without its source, or rebuilding a feature seen elsewhere. A complete source repository uses normal repository tools instead.
- **Method, from REA:**
  - route the target first with `kengash re identify`;
  - static evidence before runtime; run a target only when static evidence cannot answer, and only with the user's go-ahead;
  - summary first, then focused follow-ups, never repeating an identical analysis;
  - keep each conclusion as observed, inferred or unknown, with its evidence (file and offset, URL and selector, or command output);
  - before finishing, mark each question of the request as answered, partly answered or open.
- **Limits:**
  - analyse only targets the user owns or may study;
  - rebuild clean-room, describing behaviour and design and never copying code, assets or brand (the Multica licence rule, which SP25 will rely on);
  - never send the target or findings to outside services.
- **Engines:** when REA's tools are connected, use them for decompilation; otherwise use the system's own tools when present (`file`, `strings`, `objdump`, `jadx`, `apktool`), then `kengash re`.
- **References:** `references/native.md`, `references/apps.md` (Electron, APK, JS bundles), `references/web.md` (sites and UI study), each read only for its target type.

`kengash re` (new module `src/kengash_ai/re/`; Python standard library only; never executes the target):

| Verb | Does |
|---|---|
| `re identify PATH [--json]` | the format from magic bytes (ELF, PE and .NET, Mach-O including fat files, APK/AAB/JAR/DEX/class, ASAR, ZIP, WASM, SQLite, shebang scripts, minified JS); architecture and bitness; size; sha256; an entropy hint for packing; the next command to run |
| `re strings PATH [--min N] [--grep RE] [--json]` | ASCII and UTF-16LE strings with offsets, tagged url, path, key-like or version |
| `re unpack PATH OUT` | zip-family and ASAR extraction. Guards: path traversal, links, a size and file-count budget (zip bombs). Lists entry points (manifest, main bundle). Recovers original sources from source maps, inline or beside the bundle, into `OUT/sources/` |
| `re style URL_OR_FILE [--json]` | a site's design tokens from its HTML and linked CSS: custom properties, colour palette with counts, font families, sizes and weights, spacing, radii, shadows, breakpoints and z-index layers. http(s) only, with a timeout, a byte budget, no cookies and a generic user agent |

The `kengash skills install --global` grant gains `Bash(kengash re identify:*)` and `Bash(kengash re strings:*)`, which only read local files. `re unpack` (writes files) and `re style` (fetches a URL, which a misled agent could use to send data out in the URL) keep asking.

### 5.5 Optional skills: `backend`, `frontend`, `mobile`

These live outside `skills/` so that neither the default install nor the `kengash` marketplace plugin includes them: `extras/<name>/SKILL.md` plus `references/<stack>.md`, with layout and manifests left to the builder.

- **Install:** `kengash skills install --agent A --with backend,frontend,mobile` installs the chosen ones, with or without `--global`. Each is also offered in Claude Code's marketplace as its own plugin, so each stays optional. `kengash skills install --list` shows what is available and what is installed. All of them are model-invoked.
- **Content rule:** add only what models get wrong in that domain.
  - The main text is stack-neutral: the defect classes the domain produces, and the check that catches each (for example: frontend checks in a real browser and reads the console; backend tests at the HTTP boundary against the real database engine; mobile checks lifecycle and slow or no network).
  - Stack specifics live in references, one per stack the user's projects use:
    - backend: `go.md`, `python.md`;
    - frontend: `vue.md` (Vue 3 + TypeScript + Tailwind), `vanilla.md`;
    - mobile: `flutter.md`, `android.md` (Kotlin).
  - Other stacks are left to other libraries' skills (D2).
- **Caps:** main text at most 300 words; each reference at most 500. These are my calls; probes decide the final length.
- **Proof:** probes like any skill, plus trigger evals. Each skill must load on a task that needs it (a Go handler ticket loads `backend`) and stay out of one that does not (a README fix loads none).

## 6. Sources: what we take and what we leave

| Source | Take | Leave |
|---|---|---|
| Karpathy guidelines (studied in full) | The four principles as testable checks: "every changed line traces to the request", "would a senior engineer call this overcomplicated", step → verify; anti-pattern pairs as probe material | "If unsure, stop and ask": Auto mode asks nothing, so it becomes `Assumed:` or `BLOCKED:` |
| superpowers, aihero (adopted in SP22) | Test-first skills, scripts over prose, fresh contexts, grilling | Already in; no change unless a probe shows a gap |
| ECC (328 skills) | The security classes and "how to verify" per class; FAIL/PASS pairs as probe material | 1,600-word framework-locked bodies, unrelated sections (Solana) |
| REA | Observed / inferred / unknown; evidence per claim; question ledger; summary-first; static before runtime | The MCP server, engines and 4,300-word skill (D1) |
| awesome-claude-skills, MCP servers | Pointers: Playwright-style browser checks for frontend, read-only database access patterns | Hosted integrations, app automations |
| Our journal (146 review findings, SP22 §3.6, plus later runs) | The defect classes the benchmark cases seed | — |

## 7. Order and delivery

Two plans, each ending in a mergeable PR:
- **Plan A, measuring and rewrite:** probe runner, ablation and lint; the benchmark and its 8 cases; the baseline measurement; the rewrite of the 7 role skills (one measurement after); the rewrite of the 6 installed skills; and `docs/conventions/skills.md` gaining a Proof section (every rule has a probe; ablate before merging; benchmark before and after any role-skill change).
- **Plan B, new skills:** `kengash re` and the `reverse` skill with its evals; the three optional skills with install `--with`, marketplace entries, probes and trigger evals; then the final measurement.

Hard rules hold: the spec changes before any contract (rule 1); module READMEs change with their modules (rule 2); docs stay within caps (rule 8). AGENTS.md and `docs/architecture.md` record the new `re` module and the optional skills.

## 8. Left to the builder

- The probe file details beyond §5.1's fields, and how a probe inlines fixture files.
- The benchmark's settings per case (which agent and model per role), as long as before and after use the same ones. My default: claude for every role, at the models the default agents use.
- How fixtures get their dependencies (Go modules, npm packages, Flutter packages), and the toolchain check that skips a case.
- The `extras/` layout and the per-plugin marketplace manifests.
- The exact `re` output formats, under the guards in §5.4.
- The wording of every rule, which the probes decide.

## 9. Acceptance

1. `kengash skills lint --coverage` lists no unprobed rule (7 installed skills including `reverse`, 7 role skills, 3 optional) in any Kengash skill; `kengash skills probe <skill> --ablate` reports no inert rule left in any of them.
2. The final benchmark: no case that passed at baseline fails; the total score is at or above the baseline; tokens per merged ticket are reported.
3. `kengash re identify|strings|unpack|style` pass their unit tests on generated fixtures with no network. `unpack` refuses traversal, links and over-budget archives.
4. `kengash skills install --agent claude` installs `reverse` with the six; `--with backend` adds `backend` only; `--list` shows both groups.
5. Trigger evals: each optional skill loads on its matching task and not on an unrelated one, on claude, and on codex and antigravity when installed.
6. `make check` passes; probes, evals and the benchmark stay outside it.
