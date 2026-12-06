# super-harness: System Design and Foundation Spec

> Renamed **Kengash AI** on 2026-10-26 (SP7 spec decision 16; distribution `kengash-ai`, package `kengash_ai`). From 0.2.0 (SP8 spec) every user-facing name follows: read `harness …` commands here as `kengash …`, `~/.harness` as `~/.kengash`, the `.harness` link as `.kengash`, `HARNESS_*` variables as `KENGASH_*`, `hrn(`/`hrn/` as `kg(`/`kg/` and `Harness-*` trailers as `Kengash-*`. File formats and settings keys are unchanged.

- Date: 2026-10-22
- Status: draft, awaiting user review
- Scope: system-wide contracts for all five sub-projects, plus the full design of sub-project 1 (Foundation). Sub-projects 2–5 each get their own spec, which must conform to the contracts here.
- Requirements: `full prompt of app.md`. Where it conflicts with this spec, this spec wins (see §2).
- UI source of truth: Claude Design canvas https://claude.ai/artifact/JiMGMkbaw8qhafeaNbqU7d

## 1. Goal and success criteria

One developer runs many projects at once with only subscription coding-agent CLIs (Claude Code, Codex, Antigravity `agy`), never API keys. A prompt becomes an approved plan, the plan becomes tickets, tickets run through importance-based agent loops, and a local UI monitors and controls everything. Open source, installable into any agent that supports Agent Skills.

| # | Success criterion | Verified by |
|---|---|---|
| S1 | From Claude Code, Codex or agy, `/to-plan` → `/to-ticket` → `/to-loop` takes a ticket to done using only CLI subscriptions | live smoke test per provider (SP3, SP4) |
| S2 | Tickets of two or more projects run at once; within a project, tickets with disjoint `touches` run in parallel and overlapping ones run one by one | scheduler unit tests, integration test |
| S3 | No ticket runs past `loop_max` or its token budget without an explicit user grant | workflow unit tests |
| S4 | Every step records provider, model, session id, tokens, duration and verdict; every code change carries the ticket uuid in git trailers, findable after merge | integration test |
| S5 | A ticket×role session is created once and resumed on every later loop | adapter contract tests |
| S6 | Conductor overhead stays small: status and action commands print at most 5 lines by default; installed skills stay within 80 lines and 400 words | `harness skills lint`, output tests |
| S7 | The UI implements all seven canvas screens with live updates | SP5 parity checklist |
| S8 | Every state change is atomic; a dead worker or a broken link is detected and repairable | store tests, `harness doctor` tests |

Non-goals for v1: API-key billing; remote or cloud execution; a multi-user server; the SQLite index and vector recall (the canvas marks both "planned"); native Windows (WSL works); the Antigravity IDE (only the `agy` CLI).

## 2. Decisions

| # | Decision | Rejected alternatives, and why |
|---|---|---|
| D1 | Five layered sub-projects built in order 1→5, each spec → plan → build → critical review | thin vertical slice first (more rework); UI first (CLI risks surface late) |
| D2 | The user's interactive agent is the conductor; a deterministic `harness` CLI does every mechanical step; no always-on daemon | always-on engine daemon (user wants their agent in control and nothing extra to run); LangGraph or ACP framework (second source of truth, heavy dependencies) |
| D3 | The `~/.harness` store is canonical; one directory symlink per project | per-file hard links (cannot link directories; status moves and atomic saves split them; same disk only); project-local canonical store (moving a project breaks the index; personal memory leaks into team repos) |
| D4 | One plan file per request and one file per ticket, linked by id; the plan holds the verbatim prompt | one file holding all tickets (status folders lose meaning; lock contention); prompt copied into every ticket (token waste; copies drift) |
| D5 | Ship as Agent Skills (`skills/<name>/SKILL.md`) plus the `harness` CLI; `harness` injects role skills into worker sessions | installing role skills into every agent (fills every session's skill list; workers would depend on per-agent install state) |
| D6 | Planning: grill rounds of up to 3 questions, each with a recommended answer; plan review by a different provider, at most 2 rounds; user approval before ticketing | strict one question per round (more round trips; still available as `grill.round_size: 1`) |
| D7 | Worker sessions are reused by resuming the CLI session id at every step | long-lived `stream-json` processes (later optimisation behind the same adapter interface); tmux-driven interactive TUIs (brittle output scraping) |
| D8 | One detached worker process per job; the conductor waits with `harness wait` | conductor driving every step (context growth); one blocking call per ticket (agent tool timeouts of about 10 minutes) |
| D9 | One git worktree and branch per ticket; harness commits after each implement step with `Harness-*` trailers | agents committing (trailers unreliable); one shared working tree (collisions) |
| D10 | Providers claude, codex and antigravity; Antigravity serves Google's subscription plans (SP7 spec decision 15) | a Gemini CLI provider (consumer plans moved to Antigravity CLI on 2026-06-18) |

## 3. Architecture

```
You ──prompt──▶ CONDUCTOR: your interactive agent (claude | codex | agy) running installed skills
                 /to-plan-with-grill · /to-plan · /to-ticket · /to-loop · /open-ui
                      │ shell calls; compact text out
                      ▼
                 harness CLI (Python, deterministic)
                      │ starts detached workers
                      ▼
                 WORKER: python -m super_harness.worker <job>   (ticket steps | plan review | compaction)
                      │ one CLI session per ticket×role, resumed every loop
                      ▼
                 claude -p · codex exec · agy -p        (official binaries, the user's own login)

UI: harness ui → FastAPI + SSE on 127.0.0.1 → same use-case layer as the CLI
```

### 3.1 Units

| Unit (`super_harness.*`) | Responsibility | May import |
|---|---|---|
| `model` | Pydantic schemas: Plan, Ticket, Settings, Event, StepRequest, StepResult, Verdict | — |
| `store` | Paths, frontmatter, atomic writes, locks, status moves, registry, links, store git commits, runtime files | model |
| `settings` | Seed, load, validate and resolve settings; comment-preserving edits | model, store |
| `memory` | MEMORY/DECISIONS/PROCESS writes and caps; journals every write | model, store, journal, settings |
| `journal` | Append-only JSONL events, follow, usage aggregates | model, store |
| `scheduler` | Runnable set: dependencies, `touches` overlap, provider slots, fairness | model |
| `workflow` | Step graph per importance, routing, loop and budget caps, stall detection | model |
| `adapters` | One driver per provider CLI behind the `Provider` protocol | model |
| `gitops` | Worktrees, commits with trailers, diffs, rebase, merge | model |
| `ops` | Use cases shared by CLI, UI and workers: plan and ticket actions, run, step execution, approve, park, stop, pause, move, merge, settings edits, memory compaction | all units above; starts workers as processes, never imports them |
| `worker` | Runs one job through `ops`; heartbeats; handles signals | `ops`, `model` |
| `cli` | Typer command surface and output formatting | `ops`, `model` |
| `ui` | FastAPI app, SSE, static assets | `ops`, `model` |
| `roles` | Packaged role skill files (data only) | — |

Import-linter contracts enforce this table in CI. `adapters` and `gitops` never touch the store.

## 4. Store

### 4.1 Layout

```
$HARNESS_HOME (default ~/.harness, mode 0700, a git repo)
├── registry.yaml                    slug → repo path, base branch, added date
├── memory/
│   ├── MEMORY.md                    global brain (§4.5)
│   ├── DECISIONS.md                 global decision log (§4.5)
│   └── archive/                     compacted-out entries; never loaded automatically
├── defaults/
│   ├── SETTINGS.md                  seed for new projects; the UI's "Defaults" scope
│   ├── PROCESS.md                   seed
│   └── roles/<role>/SKILL.md        the user's own role skills (SP10: built-ins stay in the package)
├── projects/<slug>/
│   ├── SETTINGS.md                  copied from defaults once, never overwritten
│   ├── PROCESS.md
│   ├── roles/<role>/SKILL.md        the user's role skills for this project
│   ├── memory -> ../../memory       directory symlink
│   ├── plans/<id8>.md
│   ├── threads/<id8>.jsonl          review thread per ticket, append-only, kept after merge (SP23)
│   └── tasks/{in_queue,in_process,done}/<id8>.md
├── journal/YYYY-MM-DD.jsonl         events (§6.1)
├── worktrees/<slug>/hrn-<id8>/      ticket worktrees                          (git-ignored)
└── runtime/                         locks, pids, heartbeats, conductor pings, logs  (git-ignored)
    ├── loops/<pid>.json             loop leases, one per conductor; locks/loops.lock guards them (SP11)
    └── viewers/<key>.json           viewer tabs: one per ticket (`ticket-<id>`) or loop scope (`watch-<scope>`); locks/viewers.lock (SP13)

<repo>/.harness -> $HARNESS_HOME/projects/<slug>     listed in <repo>/.git/info/exclude
```

Settings values and role skills resolve project → defaults → package built-ins.

### 4.2 Links

| Command | Behaviour |
|---|---|
| `harness init [path]` | Idempotent. Registers the repo (slug = folder name, deduplicated as `-2`, `-3`), seeds missing SETTINGS.md and PROCESS.md, creates the `.harness` symlink and adds it to `.git/info/exclude`. Registering is the user's explicit trust of that repo. |
| `harness doctor [--fix] [--quiet] [--scan DIR]` | Checks every registry entry: repo exists, link points at the right store directory, no dead workers, frontmatter valid. `--fix` repairs links; `--quiet` prints problems only; `--scan` finds real `.harness/` folders the store does not know. |
| `harness link <slug> <new-path>` | Re-points a moved project. |
| `harness adopt <path>` | Imports a real `.harness/` folder: plans and tickets merge by uuid (on conflict the newer `updated` wins and the other copy goes to `archive/`), then the folder is replaced by the symlink. |

**Why one directory symlink, not hard links.** The original request asks for memory and tasks "hard linked" into each project "so we may work in both places at once", and for a broken link, or a project folder that kept its own copy, to be linked back "both sides". Those goals are the contract; the mechanism is chosen to meet them:

| Goal | Per-file hard links | One directory symlink per project |
|---|---|---|
| One canonical store the OS can reach | yes | yes |
| Both paths show the same files, new ones included | no: directories cannot be hard-linked, so new plans and tickets never reach the repo | yes: the repo path is the store directory |
| Edits from either side survive | no: atomic saves (write, then rename) and status moves (`in_queue/` → `in_process/`) give the store file a new inode while the repo keeps the old one | yes: both paths resolve to the same file |
| Repos on another disk | no: hard links cannot cross filesystems | yes |
| Repair and recovery both ways | relink every file by hand | `doctor --fix` re-creates the link, `harness link` follows a moved repo, `adopt` merges a project's own `.harness/` folder into the store and links it |

Also rejected: bind mounts (root, not persistent), a two-way sync daemon (hard rule 7; two copies drift), and a store that points into the repos (moving a repo would break the store). Two links make the whole view: `<repo>/.harness -> <store>/projects/<slug>` and, inside it, `memory -> ../../memory` for the global MEMORY.md and DECISIONS.md; `doctor` checks and repairs both. `git clean -x` removes the repo link, never the store's files. Windows needs symlink rights (developer mode) or a directory junction; it is not a supported host yet. User-facing text calls them folder links.

### 4.3 Write discipline

- Only harness writes store files. Agents change state through harness commands, or by returning JSON that harness records.
- Every write goes to a temp file in the same real directory, is fsynced, then `os.replace`d. Status moves are `os.rename` within one filesystem. Both are atomic, and both work through the project symlink because it links the directory, not the file.
- A per-project lock (`runtime/locks/<slug>.lock`, `filelock`) guards each read-modify-write. A global lock guards the registry and the slot table. A per-repo lock serialises `git worktree` and merge operations.
- After each state-changing command, harness commits the store (`harness: <command> <ids>`), so MEMORY.md, DECISIONS.md, plans and tickets keep full history.

### 4.4 Plan and ticket files

Ids are `uuid4`. The first 8 hex characters are the short id and the file name; uuid4 (not uuid7) keeps short ids from colliding within one batch. A collision within a project re-rolls the id.

Plan, `plans/<id8>.md`:

```markdown
---
id: a1b2c3d4
uuid: a1b2c3d4-…
project: payments-api
title: Rotatable webhook signing keys
mode: grill            # grill (/to-plan-with-grill) | direct (/to-plan) | quick (/to-ticket "<prompt>")
status: approved       # grilling | draft | in_review | approved | ticketed | rejected
review: {round: 2, max: 2, verdict: pass, reviewer: codex, session: {…}}   # reviewer verdict; approval is the user's act
milestone: 1           # milestone currently ticketed
tickets: [7b55e0c1, a91b3d07]
created: 2026-10-22T09:30:00Z
updated: 2026-10-22T09:40:00Z
---
## Prompt         the user's prompt, verbatim
## Goal           1–3 lines: outcome and why
## Decisions      one line each: question → answer
## Assumptions    one line each: unasked decision → default chosen, and why
## Scope
## Out of scope
## Design         modules, interfaces, data; no code
## Acceptance     checkable list; becomes ticket acceptance criteria
## Test seams
## Risks
## Milestones
## Review log     one line per finding per round, with its resolution
```

Ticket, `tasks/<folder>/<id8>.md`:

```markdown
---
id: 7b55e0c1
uuid: 7b55e0c1-3d42-4ab9-9f07-c81e2a6d5f10
project: payments-api
plan: a1b2c3d4
title: Rotate payment webhook signing keys
importance: critical            # simple | standard | critical
workflow: critical              # key into SETTINGS workflows
status: in_process/under_security_review
step: security                  # step running or next; empty before the first claim and once done
gate: afk                       # afk | hitl
loop: 6
loop_max: 6
tokens: 148600                  # input + output tokens of every step
tokens_max:                     # empty = tokens.per_ticket_max; approvals raise it
depends_on: [a91b3d07]
touches: [services/webhooks]    # repo path prefixes; empty = whole repo; a planner's `files` narrow them (SP16)
tags: [payments, security]
mode: team                      # solo | lead | team; set at first claim, kept until merge or park (SP23)
branch: hrn/7b55e0c1
sessions:
  implementer: {provider: codex, model: default, id: 019a…}
  code-reviewer: {provider: claude, model: opus, id: 3f2c…}
created: 2026-10-22T09:41:00Z
updated: 2026-10-22T12:05:00Z
---
## Scope          what this slice delivers, end to end
## Acceptance     - [ ] checkable criteria
## Handoff        latest step's notes for the next agent; replaced each step; at most 40 lines (SP22; was 15)
## Findings       generated from the thread's unresolved findings: F<n> · severity · file:line · issue · why: … · fix: … · state (SP23); a check or merge failure: severity · file:line · issue · fix
## Decisions      lasting choices workers proposed: `- <decision>. why: … rejected: ….`; at most 6; recorded in DECISIONS.md when the ticket merges (SP16)
## Check output   the last failing check's digest (headline, fenced excerpt); cleared when checks pass; at most 62 lines (SP15)
## Log            one line per step: time · step · role · provider/model · verdict · tokens
```

Statuses, written `<folder>/<sub_status>`:

| Folder | Sub-statuses |
|---|---|
| `in_queue` | `ready`, `blocked` (a dependency is not merged or closed), `parked` |
| `in_process` | one per workflow step (from `status.names`, e.g. `under_implementation`), `waiting_slot`, `waiting_quota`, `needs_approval`, `stalled`, `failed`, `paused`, `awaiting_merge` |
| `done` | `merged`, `branch_ready`, `closed` (force-moved by the user) |

### 4.5 Memory and instruction files

| File | Scope | Read by | Written by | Cap |
|---|---|---|---|---|
| MEMORY.md | global | conductor at the start of every command (via `harness context`); every new worker session in its `## Memory` block (SP16) | `harness memory add` | 200 lines |
| DECISIONS.md | global; entries tagged `[project]` | conductor; every new worker session (`[project]` and `[global]` lines, newest kept) | `harness memory add --decision`; `plan approve` (the plan's `## Lasting decisions`); `merge` (the ticket's `## Decisions`) (SP16) | 300 lines, then the oldest move to `archive/` |
| PROCESS.md | project | every new worker session of that project (its head) | user, conductor (`harness memory add --process`, SP16) | 100 lines |
| SETTINGS.md | project | harness only; agents never parse it | user, UI | schema-validated |
| Ticket `## Handoff` | ticket | the next worker | harness, from worker JSON | 40 lines (SP22) |

One fact per line, about 20 words at most:

```
MEMORY.md     sections: ## Working style · ## Goals · ## Preferences · ## Turned down
              - ships small, reviews hard; wants the diff, not prose
DECISIONS.md  - 2026-10-22 [payments-api] keyring over single secret, 48h overlap. why: zero-downtime rotation. rejected: one env var
```

When a file passes its cap, `ops` runs a compaction job: a one-shot worker on the cheapest configured model merges duplicates and drops stale lines. Harness accepts the result only if it is under the cap and keeps every line marked `(pin)`. The previous version stays in the store's git history.

### 4.6 SETTINGS.md

The whole file is YAML; `#` lines are YAML comments that read as Markdown headings. Harness validates it against the `Settings` schema and rejects unknown keys with a "did you mean" hint. UI edits use round-trip YAML (`ruamel.yaml`) so comments survive. The package default:

```yaml
# SETTINGS.md: harness settings for this project. YAML. Harness never overwrites this file.
version: 1

# project
project.test_cmd: ""          # e.g. "uv run pytest -q"; run_tests runs it, then lint_cmd (SP12); reviewers see both;
                              # kengash init detects both for Flutter, Dart, uv, Node, Go and Rust projects
project.lint_cmd: ""

# loops
loop_max.simple: 3
loop_max.standard: 4
loop_max.critical: 6
loop_grant: 2                 # loops added per approval
loop_at_cap: escalate         # SP22: escalate | ask | park; at a loop cap or stall: one more round fresh on the
                              # escalate model, then park (old key loop_ask_at_cap: false means park)
loop_count_rejected_review: true   # false: plan-review rejections count only toward plan.review_max
stall_repeat: 2               # the same finding fails this many loops in a row → stalled
loop_start: ask              # auto: start the loop as soon as tickets are added (Auto mode, SP11)
checks.turns: 2              # fix turns an editing step gets when kengash's checks fail after it; 0 = off (SP15)
watch: {tabs: auto, terminal: "", notify: true}   # SP13: a tab per worker and a dashboard per loop (Orca, tmux, gnome-terminal or the template); desktop notifications at gates

# planning
grill.round_size: 3
plan.review_max: 2            # 0 = no plan review
plan.reviewer: different-provider   # or provider[/model]

# sessions and limits
sessions.reuse: true          # resume each ticket×role session across loops
sessions.max: 8
sessions.per_provider: {claude: 3, codex: 3, antigravity: 2, gemini: 0}
tokens.per_ticket_max: 1000000   # SP12: was 250000; doctor --fix updates the old value
step_timeout_min: 30          # a step running longer is killed and retried once
fallback_on_error: true      # SP12: rate limits and network errors use the role's fallback (old key fallback_on_rate_limit is read)

# token discipline
skill.max_lines: 150           # SP22: was 80; doctor --fix updates the old value
skill.max_words: 1200          # SP22: was 400
memory.compact_at_lines: 200
memory.compactor: claude/haiku   # provider/model that compacts MEMORY.md
review.diff_only: true

# providers: allow_api_key keeps API-key variables in worker environments;
# user_config lets workers load your own hooks, plugins and MCP servers
providers:
  claude:      {allow_api_key: false, user_config: false, permission: auto}   # SP22: auto | allowlist
  codex:       {allow_api_key: false, user_config: false}
  antigravity: {allow_api_key: false, user_config: false}

# agents: role → CLI; an omitted model means the CLI's default model;
# bypass_permissions: true adds the CLI's permission-bypass flag (off by default)
agents:
  planner:           {on: true,  cli: claude/opus,   skill: plan}
  plan-reviewer:     {on: true,  cli: codex,         skill: review-plan}
  implementer:       {on: true,  cli: codex,         skill: implement, fallback: [claude/sonnet]}
  code-reviewer:     {on: true,  cli: claude/opus,   skill: review-code}
  security-reviewer: {on: true,  cli: claude/sonnet, skill: review-security, blocking: true}
  test-runner:       {on: false, cli: shell,         skill: run-tests}
  doc-writer:        {on: false, cli: antigravity,   skill: sync-docs, fallback: [claude/sonnet]}

# workflows: steps run in order; on_fail routes a failing verdict back and adds a loop
workflows:
  simple:   {steps: [implement, review_code], on_fail: {review_code: implement}}   # SP22: plan and build in one session
  standard: {steps: [implement, review_code], on_fail: {review_code: implement}}
  critical: {steps: [plan, review_plan, implement, review_code, security],
             on_fail: {review_plan: plan, review_code: implement, security: implement}}

# steps (SP6): your own steps; kind read, edit or review behaves like plan, implement or
# review_code; `harness agent new` writes the agent, the step and the workflow entries
# steps.perf_review: {role: perf-reviewer, kind: review, does: Flag N+1 queries.}

# routing (SP10): the workflow a new ticket of each importance runs; an importance left out
# runs the workflow of its own name; any other workflow is picked per ticket
# routing: {simple: simple, standard: standard, critical: hotfix}

# sub-status shown while a step runs
status.names: {plan: under_planning, review_plan: under_plan_review, implement: under_implementation,
               review_code: under_review, security: under_security_review, run_tests: under_test,
               docs: under_docs, approve: needs_approval}

# SP23: solo | lead | team; who runs editing steps (§6); old projects without it read as team
mode: team                    # the seeded default for new projects is solo
# merge: ask | auto | branch
merge.mode: auto              # ask: the user merges each ticket (SP16 changed the default)
```

## 5. Loop semantics

Workflow names match `[a-z][a-z0-9_-]{0,30}`; a workflow holds each step once, and an `on_fail` edge sends a review step back to an earlier step. A built-in role's skill is fixed (`planner: plan`, `plan-reviewer: review-plan`, `implementer: implement`, `code-reviewer: review-code`, `security-reviewer: review-security`, `test-runner: run-tests`, `doc-writer: sync-docs`); copying the agent is how its behaviour changes (SP10 spec §4).

Steps map to roles: `plan` → planner, `review_plan` → plan-reviewer, `implement` → implementer, `review_code` → code-reviewer, `security` → security-reviewer, `run_tests` → test-runner (shell, no model), `docs` → doc-writer, `approve` → the user. A step whose role is switched off is skipped; if that role is `blocking`, the ticket fails with a message instead.

- `loop` starts at 1. A failing verdict follows the step's `on_fail` edge and adds 1 to `loop`.
- If a failing verdict arrives when `loop` already equals `loop_max`, `loop_at_cap` decides (SP22). `escalate` (the default): once per ticket, `loop_max` grows by `loop_grant` and the failing step's `on_fail` target runs in a fresh session, on the role's `escalate` model when one is set (`ticket.escalated`); the next cap parks the ticket (`in_queue/parked`, approval `loop_cap`). `park` parks at once; `ask` goes to `needs_approval`. A stall, or plan review out of rounds, takes the same path. `harness approve <id> [--loops N]` raises `loop_max` by N (default `loop_grant`) for a ticket waiting at the cap or parked there, and the recirculation proceeds.
- Before every step, `tokens ≥ tokens_max` (empty: `tokens.per_ticket_max`) also sends the ticket to `needs_approval`. A step adds its input and output tokens; cache reads and writes are journaled only.
- Review steps return schema-validated JSON: `{verdict: pass|fail, findings: [{severity, file, line, issue, fix}], summary}`. Each finding gets a fingerprint (normalised file plus issue text). The same fingerprint failing `stall_repeat` loops in a row → `stalled`. Planner and plan reviewer disagreeing beyond `plan.review_max` rounds → `stalled`; the same limit applies to plan-level reviews (`harness plan review`) and to tickets' `review_plan` steps.
- Work steps reply `{summary, handoff, decisions}`; read (planning) steps reply `{summary, handoff, files, decisions}`. `files` (1–40 repo-relative paths, none absolute or climbing out) replace the ticket's `touches`; `decisions` (`decision`, `why`, `rejected`) go to the ticket's `## Decisions`, at most 3 per reply and 6 per ticket, near-duplicates dropped (SP16).
- A plan or edit step whose Handoff has a line starting `BLOCKED:` commits its work and goes to `needs_approval` (approval `blocked`, reason `blocked: <text>`) without adding a loop; `kengash approve <id> [--note TEXT]` runs an editing step again in the same loop, or moves a plan step on, and the next prompt carries the user's answer (SP15).
- `gate: hitl` tickets add an `approve` step after `plan` (first, when the workflow has no `plan` step) and always require approval before merge, whatever `merge.mode` says.
- After the last step: `merge.mode: auto` (the default since SP16) → merge at once if the repo's main working tree is clean and on the base branch, journaling `ticket.merging`, not a gate, meanwhile; a merge that cannot finish (a dirty or off-base working tree, checks that cannot run, a busy queue) leaves `awaiting_merge` and journals that gate with why; `ask` → `awaiting_merge`; `branch` → `done/branch_ready`.
- `harness merge <id>` takes the project's merge queue (`merge-<slug>.lock`, one merge at a time), rebases the ticket branch onto the base branch inside its worktree (a conflict sends the ticket back to `implement` with loop + 1), reruns the project's checks when the rebase moved the branch and the workflow has a check step (a fail sends it back the same way, with `## Check output`), runs `git merge --ff-only` in the main working tree (refused unless it is clean and on the base branch), removes the worktree, deletes the branch, moves the ticket to `done/merged` and records its `## Decisions`. Harness never pushes.
- Every new worker session's prompt starts with `## Memory`: the head of PROCESS.md, the newest project and global decisions, the newest MEMORY.md lines, each capped, newest winning (SP16).

## 6. Conductor contract

Status and action commands print at most 5 lines; `context` and `show` print the content asked for; `--json` gives full machine output everywhere. Exit codes: 0 ok · 1 error · 2 usage · 3 wait timeout · 4 setup needed (missing install, sign-in or init) · 5 a user decision is needed · 6 another loop covers this scope (SP11).

| Command | Purpose |
|---|---|
| `harness context [project]` | Digest for the conductor: MEMORY.md, the project's PROCESS.md headings, open gates |
| `harness plan new\|save\|show\|review\|approve\|reject` | Plan lifecycle. `review` starts the reviewer job and waits up to `--timeout 540`. `approve` is refused until the review is finished, unless `plan.review_max: 0`. `quick` plans skip review: the user's check of the ticket list is their approval. |
| `harness ticket add\|show\|list\|find\|set\|move\|changes\|attach` | Ticket lifecycle. `add --plan <id>` validates the schema, acyclic `depends_on` and caps, and is refused unless the plan is approved. `changes` lists per-file diffs with the model and loop that wrote them. `attach` prints the command that opens a role's session. |
| `harness next [project]` | Runnable tickets |
| `harness run <id>… [--steps N]` | Claim tickets (→ `in_process`), start detached workers, return at once |
| `harness wait [project] [--timeout 300]` | Block until a ticket or plan needs the conductor: `done`, `needs_approval`, `stalled`, `failed`, `awaiting_merge`, plan review finished, or `queued` (a ticket became ready: added, or unblocked by a merge); on timeout (exit 3) one progress line per running ticket (SP12) |
| `kengash ps [project] [--line]` | One progress line per running ticket: step, CLI and model, elapsed, last activity, files changed, last action (SP12) |
| `kengash logs ID [-f\|--watch]` | The ticket's workers' actions as readable lines, parsed from their stream logs; `-f` follows until the ticket stops (SP12); `--watch` follows through gates until it is done, as the ticket's viewer tab (SP13) |
| `kengash forget PROJECT [--yes]` | Remove a project: its registry entry, store folder, ticket worktrees and states, and its repo's `.kengash` link; refused while a worker or a loop of its runs; asks for the name unless `--yes` (exit 5 off a terminal); the store's git history keeps every removed file (SP14) |
| `kengash watch [project] [--once]` | One live dashboard: loops, slots and tokens per CLI, running workers, tickets that need the user, the latest actions (SP13) |
| `kengash loop claim [project] [--take-over]\|release [--force]\|status [project]` | The loop lease (SP11 spec §4): one live loop per project |
| `harness approve\|park\|stop\|pause\|resume\|merge` | Gates and controls; `pause` and `resume` act on one project or on everything; `approve --note TEXT` answers a BLOCKED line (SP15) |
| `harness memory add\|compact\|show` | Memory writes, attributed in the journal |
| `harness status [project]` | Board summary; how a fresh conductor picks up where another stopped |
| `harness init\|doctor\|link\|adopt` | Links and repair (§4.2); `init` detects test and lint commands and adds a `run_tests` step; `doctor` names projects without a test command and settings still at an old default, and `--fix` updates them (SP12) |
| `harness skills install\|lint\|eval\|probe\|show` | Packaging (§8); `probe <skill> [--ablate]` runs a skill's rule probes, proving each rule changes behaviour (SP24); `show <name>` prints a skill rendered for the calling agent, how one skill hands over to the next (SP11) |
| `harness ui [open\|stop]` | Local UI (§9) |

Every `--project`/`-p` takes a project name or a folder inside a registered repo (SP9 spec decision 1). `harness next` orders round-robin across projects, then by the longest chain of waiting dependents, then by importance (critical first), then by age (SP16). A ticket is runnable when every `depends_on` ticket is merged or closed and its next step's provider has a free slot within `sessions.max` and `sessions.per_provider`; a ticket whose next step is in its workflow's editing phase (the first `edit`-kind step and after) must also not overlap a ticket holding its paths (two paths overlap when one is a prefix of the other, compared segment by segment, so `services/web` and `services/webhooks` do not; empty `touches` overlaps everything). A ticket holds its paths while in_process in its editing phase and not at `needs_approval`, `stalled`, `failed`, `paused` or `waiting_paths`, or while `awaiting_merge`; planning edits nothing, so it holds and checks nothing. A job reaching the editing phase while another ticket holds an overlapping path waits as `in_process/waiting_paths` (SP16). Workers take slots per step, not per ticket.

`next` and `wait` record a conductor ping in `runtime/conductors/` (process id, agent if detectable, project filter); the UI shows these as live conductors.

Projects and worktrees (SP14): a folder inside a git worktree of a registered repo (an Orca workspace, `git worktree add`, a ticket's worktree) belongs to that repo's project, and `kengash init` there registers nothing. `doctor` names a workflow whose check step (`run_tests`) runs after a review of the code it checks or has no `on_fail` way back to the edit step before it, and `doctor --fix` moves it after that edit step and routes it back.

Viewer tabs (SP13 spec §3): starting a ticket's worker (`run`, an approval, `resume`) opens a tab running `kengash logs <id> --watch`, and a new loop lease opens one running `kengash watch`, in Orca, tmux, gnome-terminal or `watch.terminal`; one tab per key (`runtime/viewers`); `run`, `approve` and `loop claim` end their line with `(watch: <tab or command>)`; `ticket attach --tab` opens a role's session in a tab while no worker drives it. A gate event (`ticket.needs_approval`, `stalled`, `failed`, `awaiting_merge`) or `plan.reviewed` sends one desktop notification from `records.record` (`watch.notify`). `KENGASH_WATCH=off` turns tabs and notifications off.

Run modes (SP23 spec §6.1): `mode` is solo, lead or team and decides who runs each step kind.

| Step kind | solo | lead | team |
|---|---|---|---|
| read, edit (plan, implement, custom) | the conductor session, one ticket at a time | a helper subagent per ticket | a detached worker |
| review (review_plan, review_code, security, custom review) | a detached worker in the reviewer's own session | same | same |
| shell, checks | kengash | kengash | kengash |

A ticket records its mode at first claim; one a worker runs with no mode (claimed before SP23) records `team`, and one approved out of a park records the scope's mode then, its re-claim. `kengash take <id>` claims a solo or lead ticket for the session and prints the step prompt, the role skill to load (`kengash skills show --role <skill>`, which prints a role skill as a worker gets it) and a claim key; `kengash take` with no id takes the first one `next` offers that no live session holds and prints its scope line first. A ticket a live session holds, under any pid (a lead's helpers share the lead's), is taken again only with `kengash take <id> --claim <key>` by its holder or `--take-over`; the session does the work and writes its reply to `<worktree>/.kengash/reply.json` (`/.kengash` is in the repo's `info/exclude`, so it is never committed, and the grant covers it; ruling R27), then `kengash done <id> --claim <key>` (no redirect; it reads and removes that file, else piped stdin; a rejected file stays) validates its reply at once (claim, schema, a reply to every open finding), saves it, hands checks, commit and the next step to a detached `kengash worker done <id>` job and returns "submitted; run: kengash wait"; a check failure or a refused commit while check turns remain (one budget, `checks.turns`) sends the ticket back to `in_process/session` with a `ticket.session` event naming why, and a refused commit after them fails the ticket (`commit refused: <last hook line>`); a held slot whose process is gone counts for nothing; a park, a move or a failure (a dead `done` job included) ends the hold and frees its slot, so `run`, a bare `take` and the UI's Run start the ticket again (ruling R25); `kengash release <id> --claim <key>` hands it back. `kengash thread <id> [--open] [--json]` prints the review thread and `kengash comment <id> [--to <role>] TEXT` adds a user comment for the next session of that role (SP23 spec §6.7). `kengash run <id>` on a solo or lead ticket makes it `team` and says so (`<id> mode: team (was solo; …)`). The thread gets an `event` entry when a ticket escalates to a fresh session, is parked, is taken by a session or is handed back to one, its text the reason.

Scope (SP23 spec §6.8): `next`, `run`, `take`, `wait`, `status`, `ps`, `watch`, `stats` and `loop claim|release|status` take their scope from the folder.

| Where a command runs | Scope |
|---|---|
| Inside a registered repo, a subfolder, or one of its worktrees | that project |
| Anywhere else | every project |
| `-p <name or folder>` | that project |
| `--all` / `-A` | every project, even inside one |

The first output line is `scope: <slug>` or `scope: all (N projects)`. Commands that change one project's records (`plan`, `ticket add`, `settings set`, `memory add` without `--global`) still need one project (exit 4 elsewhere).

Loop leases are per project (SP23 spec §6.9): claiming a scope takes each free project in it and prints the ones skipped with their holder; `--take-over` works per project; a global loop and a project loop run side by side. A lease written before SP23 with no project covers every project until it goes stale. A detected conductor that holds a lease keeps its scope when no flag names one: a plain `wait`, `next` or bare `take` covers the lease's projects wherever it runs (a session in a ticket's worktree included), so the folder never narrows a loop; an explicit `-p` or `--all` is the user's word and claims or extends the lease for that scope as before, LoopBusy included (ruling R24). Display-only commands (`status`, `ps`, `watch`, `stats`, `loop status`) keep the folder's scope.

Loop leases (SP11 spec §4): `runtime/loops/<pid>.json` records the conductor running a loop over one project or every project. A lease is live while its process runs under the same name and was seen within an hour; `wait` and `next` refresh it. `kengash loop claim` and a detected agent's `wait` take a lease, refused with exit 6 while another conductor's live lease overlaps the scope (every project overlaps any project) unless `--take-over`. `kengash loop release` refuses while `next` would list runnable tickets in the lease's scope, or while its ready tickets wait for a slot a live worker holds, so tickets added while a loop winds down are never left unrun. `wait` folds `queued` events into one line and is not `idle` while ready tickets wait on a held slot.

### 6.1 Journal events

One JSON object per line in `journal/YYYY-MM-DD.jsonl`:

```json
{"ts":"2026-10-22T12:04:11Z","type":"step.end","project":"payments-api","ticket":"4f2a1b7c","step":"implement","role":"implementer","provider":"codex","model":"default","session":"019a…","loop":2,"verdict":"pass","tokens":{"in":12000,"out":3400,"cache_read":80000},"duration_s":252,"files":3,"added":128,"removed":14,"commit":"abc1234"}
```

Types: `plan.created`, `plan.saved`, `plan.reviewed`, `plan.approved`, `plan.rejected`, `ticket.created`, `ticket.claimed`, `step.start`, `step.end`, `ticket.recirculated`, `ticket.needs_approval`, `ticket.approved`, `ticket.stalled`, `ticket.failed`, `ticket.awaiting_merge`, `ticket.merged`, `ticket.moved`, `ticket.updated`, `ticket.paused`, `ticket.resumed`, `ticket.stopped`, `memory.write`, `memory.compacted`, `session.created`, `session.resumed`, `worker.started`, `worker.exited`, `settings.changed`, `link.broken`, `link.repaired`, `link.adopted`, `loop.started`, `loop.ended` (reason `released`, `taken_over` or `gone`; SP11), `project.forgotten` (SP14), `checks.end` (`step`, `turn`, `verdict` pass, fail, timeout or error, `summary`, `duration_s`, `log`; SP15; step `merge` for the recheck of a moved base, SP16), `ticket.waiting` (`step`, `holder`, `reason`: a job waits for another ticket's paths; SP16), `ticket.merging` (every step passed under `merge.mode: auto` and kengash merges; not a gate; SP16), `ticket.session` (a solo or lead ticket was taken, finished or released by a session; SP23), `thread.comment` (a user or agent comment on a ticket's thread; SP23), `ticket.disputed` (a finding disputed twice and upheld: a gate with both sides quoted; SP23). Secrets are redacted before writing.

## 7. Workers and provider adapters

### 7.1 Worker lifecycle

A worker runs one job: a ticket's steps, a plan review, or a memory compaction. `harness run` claims a ticket under the project lock, moves it to `in_process`, creates or reuses its worktree `worktrees/<slug>/hrn-<id8>` on branch `hrn/<id8>` (every step of the ticket runs there), and starts `python -m super_harness.worker <job>` in a new session (`setsid`), logging to `runtime/logs/<id>.log`. For a ticket job, each step:

1. Checks pause and stop flags, then the loop and token caps (§5).
2. Takes a provider slot, or waits as `waiting_slot`.
3. Before an editing step (`implement`, `docs`): records the start commit.
4. Builds the prompt. A new session gets the role skill (Claude: `--append-system-prompt`; others: prepended to the prompt), the step instruction, the ticket's Scope, Acceptance, Handoff and open Findings and the plan's Goal inline, and the output schema; agents never read store files. A resumed session gets only the delta, e.g. "loop 2: fix these findings".
5. Calls the adapter; records session id, usage and verdict; writes `## Handoff`, `## Findings` and `## Log`; emits `step.end`.
6. After an editing step whose workflow has a check step after it: kengash runs `test_cmd` and `lint_cmd` in the worktree; while they fail and `checks.turns` remain, it resumes the step's session with the failing command's digest, then checks again (no loop added; an error in a fix turn keeps the last valid reply; a park request, a moved ticket or a `BLOCKED:` reply ends them; files the checks leave untracked are removed; SP15). Then: if the agent committed, `git reset --soft <start>`; harness commits all changes with trailers. A shell `run_tests` on the commit those checks passed on, with a clean worktree, passes from them without running.
7. Routes (pass → next step; fail → `on_fail` target with loop + 1) and releases the slot.
8. At a gate or at the end: sets the status, emits the event, exits.

SP23: a ticket in solo or lead mode halts at `in_process/session` before a read or edit step; the worker exits and a session takes the step with `kengash take` (§6). Review, shell and check steps still run here.

The worker heartbeats every 15 seconds. With no heartbeat for 2 minutes, the dead-worker check (part of `harness doctor`, and also run inside `next` and `wait`) marks the ticket `failed` with "worker died"; `harness run <id>` resumes it, and its sessions resume by id.

Commit trailers:

```
hrn(7b55e0c1): loop 2 implement: retry webhook delivery with backoff

Harness-Ticket: 7b55e0c1-3d42-4ab9-9f07-c81e2a6d5f10
Harness-Step: implement
Harness-Loop: 2
Harness-Agent: implementer
Harness-Model: codex/default
```

Merges are fast-forward, so the trailers survive and `git log --grep "Harness-Ticket: <uuid>"` finds a ticket's changes long after it is done.

### 7.2 Provider protocol

```python
class Provider(Protocol):
    name: str

    def detect(self) -> ProviderStatus: ...  # installed, version, signed-in state
    def run(self, req: StepRequest) -> StepResult: ...
    def attach_command(self, session_id: str) -> list[str]: ...  # run in the worktree
    def recover_session(self, log: Path) -> str | None: ...  # id from a killed step's output
```

- `StepRequest`: cwd, prompt, role skill text, raw-output log path, the session's previous usage totals (agy), model, session id (`None` = new session), JSON schema, permission profile (`read_only` | `edit_worktree`), timeout.
- `StepResult`: session id, ok, structured output, text, usage (input, output, cache read and write, cost when reported), duration, and an error kind (`auth`, `rate_limit`, `timeout`, `empty`, `schema`, `crash`) with an optional `retry_after`, and the session's new usage totals (agy).
- Signed-in state comes from each CLI's own status command where one exists, otherwise from the last run's `auth` error. Token files are never read.

| Provider | New session | Resume | Notes |
|---|---|---|---|
| claude | `claude -p … --output-format stream-json --verbose --json-schema … --session-id <uuid>` (SP12; the last `result` event) | `--resume <id>` | permission profile → `--permission-mode` plus `--allowedTools`; editing steps use `--permission-mode auto` with an inline `autoMode.environment` naming the worktree when `providers.claude.permission: auto` (SP22), `acceptEdits` under `allowlist`; workers skip the user's settings, plugins and MCP (`--setting-sources project,local --strict-mcp-config`); never `--bare` |
| codex | `codex exec --json --output-schema <file> -s <sandbox> …` | `codex exec resume --json --output-schema <file> -c sandbox_mode=… <id> "…"` | never `--ephemeral`; workers run with `--ignore-user-config`; full mapping in the SP3 spec §8 |
| antigravity | `agy -p … --output-format stream-json --json-schema … --mode <mode>` (SP12; `init` carries the session, the last `result` event the output) | `--conversation <id>` | empty stdout with exit 0 is an `empty` error: recover from the transcript, otherwise fail |
| gemini | — | — | removed: Antigravity replaces it (SP7 spec decision 15) |
| shell | `project.test_cmd`, then `project.lint_cmd` | — | `run_tests` steps; both exit 0 = pass (SP12) |

Errors: `auth` stops the ticket with "sign in to <cli> interactively"; `model` (SP22: the CLI does not know the model) moves to the next fallback; `rate_limit` switches to the role's `fallback` when `fallback_on_error` is on, otherwise waits as `waiting_quota` until `retry_after`; `network` (SP12: connection resets, 5xx, DNS) resumes the session once, then switches to the fallback when `fallback_on_error` is on, otherwise fails; `timeout` retries once; `schema` retries once with a "return valid JSON" repair prompt; anything else → `failed`. A failure is one line naming the log and, for an editing step, the worktree and its changed files. A CLI that reports an error after returning a structured output that passes the schema has succeeded; its error is kept as a warning (SP12).

## 8. Skills

### 8.1 Installed skills

| Skill | Invoked by | Steps |
|---|---|---|
| `grill` | user | `harness context` → `harness plan new` → look up facts yourself (code, docs, memory; a subagent if the host has one) → grill rounds of at most `grill.round_size` questions, each with a recommended answer, using the host's multiple-choice tool if it has one, until nothing is left to ask and nothing is silently assumed → restate the shared understanding; the user confirms → `harness plan save` → `harness plan review` → show open findings → the user approves, edits or rejects → `harness plan approve` → `kengash skills show ticket`, followed for the plan (SP11) |
| `plan` | user | the same without grilling; every unasked decision becomes an `## Assumptions` line; approval also hands over to `ticket` |
| `ticket` | user | an approved plan id, or a short prompt (creates a `quick` plan) → vertical slices: end to end, verifiable alone, one fresh context window each; wide refactors split expand → migrate → contract → importance by rubric → numbered list (title · importance · blockers · touches); a quick plan waits for the user's yes, an approved plan does not (SP11) → `harness ticket add --plan <id>`, each scope 3–8 lines → `kengash loop status`: a covering loop runs → stop; else `loop_start: auto` → follow `kengash skills show loop`, `ask` → ask once |
| `loop` | user | `harness doctor --quiet` → `kengash loop claim` (exit 6: another loop covers the scope → stop) → loop: `harness next` → `harness run` → `harness wait` (each `started` line ends `(watch: …)`: a tab shows the worker, else run `kengash logs <id> -f` in the background; SP13) → act on each event (`queued` first: next and run; ask the user to grant loops, re-plan stalled tickets, approve merges) until nothing is runnable → `kengash loop release`, or the user stops → `release --force` |
| `ui` | user | `harness ui open`; on exit 4, ask to install the UI extra, install it, open |
| `memory` | model | triggered when the user states a lasting preference or goal, rejects an approach, or a design decision is made → `harness memory add` |

Users type them as `/kengash:<name>` (Claude Code and Antigravity load them as the `kengash` plugin) or `$kengash-<name>` (Codex, which gets prefixed copies); before SP10 they were `to-plan-with-grill`, `to-plan`, `to-ticket`, `to-loop`, `open-ui` and `kengash-memory` (SP10 spec §3).

The planning skills, `ticket` and `loop` take an optional project name or folder after their argument and pass it on as `-p`; a folder no project holds is registered only on the user's yes (SP9 spec decision 2).

Importance rubric (`ticket/references/importance.md`): critical when the slice touches auth, secrets, payments, data migrations, infrastructure or anything irreversible; standard when it spans modules or changes a public interface; simple otherwise.

Every skill's step 0 runs `harness --version`. If the command is missing or is not super-harness, the skill prints the install line and stops.

### 8.2 Role skills

`plan`, `review-plan`, `implement`, `review-code`, `review-security`, `run-tests`, `sync-docs`. They ship in `kengash_ai/roles/` and always load from there: a built-in agent's behaviour is fixed, and copying the agent (`kengash agent copy`) gives an agent of the user's own whose skill lives in the store's `roles/` (defaults, or per project). Workers get the body injected; role skills are never installed into agents (SP10 spec §4.1–4.2).

### 8.3 Writing standard

`harness skills lint` enforces these in CI and at install time:

- Valid Agent Skills frontmatter; `name` equals the folder name.
- `description` starts with "Use when", lists triggers only (never the steps), and stays within 500 characters.
- At most 150 lines and 1,200 words (`skill.max_lines`, `skill.max_words`; SP22, was 80 and 400); installed skills aim for 200 words, role skills for what the work needs.
- Every `harness …` command a skill mentions exists in the CLI, so skills and CLI cannot drift apart.
- References sit one level deep and are named by their trigger, e.g. "read `references/importance.md` when assigning importance".
- Each step ends on a checkable condition; output shapes are given as templates, not as lists of don'ts.

Skills are built test-first (superpowers `writing-skills`): a scenario must fail without the skill, then the smallest skill that makes it pass is written. `harness skills eval <skill> --agent claude,codex,antigravity` replays `evals/*.yaml` scenarios headless against a temporary store and asserts on store state and journal events.

### 8.4 Distribution

```
super-harness/
├── skills/<name>/SKILL.md          installable set (§8.1)
├── .claude-plugin/                 Claude plugin marketplace manifest
└── src/super_harness/              harness CLI and role skills
```

- `uv tool install super-harness && harness skills install --agent claude,codex,antigravity [--global]`, with no Node needed.
- Claude Code's plugin marketplace (`/plugin install kengash@kengash-ai`), for auto-update. `kengash skills install` writes the plugin into `.claude/skills/kengash/` for Claude Code, runs `agy plugin install` for Antigravity and copies `kengash-<name>` skills for Codex (SP10 spec §3.2). With `--global` it also grants Claude Code the worktrees folder: the folder, the session's own commands (`Bash(kengash take:*)`, `done`, `wait` and the rest of SP23 spec §6.3's list) and `Edit(//<abs worktrees>/**)`, so edits are pre-approved inside `~/.kengash/worktrees` only and every other kengash verb asks the user; it removes no rule of the user's, and names a `Bash(kengash:*)` it finds, since that rule still lets every verb run unasked.

## 9. UI

`harness ui open` starts or reuses a detached FastAPI server on 127.0.0.1 with a random per-run token, opens the browser and prints the URL. The server serves prebuilt static assets, REST endpoints over `ops`, and SSE from the journal tail. It implements the seven canvas screens: Overview, Task board, Ticket detail, Workflow editor, Agents, Settings, Memory. The canvas's "loop engine running" becomes "live conductors" (§6). The frontend stack, component structure and canvas parity checklist belong to the SP5 spec.

## 10. Security

- **Credentials:** only official binaries run, under the user's login. Token files are never read and `claude --bare` is never used. `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CODEX_API_KEY`, `GEMINI_API_KEY` and `GOOGLE_API_KEY` are removed from worker environments unless `providers.<p>.allow_api_key: true`, so work is billed to the subscription.
- **Trust:** workers run only in registered repos. `harness doctor` warns once when a repo ships agent hooks or MCP config (`.claude/settings.json` hooks, `.mcp.json`), because `claude -p` runs them without a trust prompt.
- **Least privilege:** planners and reviewers get `read_only`. Implementers get `edit_worktree`: their worktree, plus `project.test_cmd`, `project.lint_cmd` and read-only git. Permission-bypass flags (`--dangerously-skip-permissions` and equivalents) are off by default and need an explicit per-agent setting.
- **Git:** local fast-forward merges only; harness never pushes; `merge.mode: auto` by default since SP16 (a merge onto a moved base is tested first); `ask` keeps every merge for the user.
- **Secrets:** journal, memory and Handoff text pass through a redactor (common key and token patterns) before they are written.
- **UI:** bound to 127.0.0.1; per-run token; Host and Origin checks against DNS rebinding and CSRF; no CORS.
- **Store and skills:** `~/.harness` is mode 0700. Skills are plain text and fetch nothing from the network; updates show a diff before install.

## 11. Testing

| Layer | How |
|---|---|
| Unit | model validation; store atomicity, locks, moves, links and adopt; scheduler (dependencies, overlap, slots, fairness); workflow routing (loops, caps, stalls, hitl) |
| Adapter contract | fake `claude`, `codex` and `agy` executables on PATH replay recorded JSON fixtures, so CI uses no subscription |
| Integration | temporary `HARNESS_HOME` and git repo; full lifecycle with fakes: plan → implement → review fails → implement → pass → merge |
| Live smoke (opt-in, `-m live`) | one simple ticket per real provider on a scratch repo; catches CLI flag drift |
| Skills | `harness skills lint` in CI; `harness skills eval` live, opt-in |
| UI | API tests with FastAPI TestClient; frontend tests in SP5 |

Test commands are quiet on success and print only failures.

## 12. Sub-project 1: Foundation

### 12.1 Deliverables

```
super-harness/
├── AGENTS.md                 canonical agent instructions, router style, at most 100 lines
├── CLAUDE.md                 the /init prefix plus "@AGENTS.md"
├── GEMINI.md                 "@AGENTS.md"
├── README.md                 for humans: what it is, install, quick start; grows with each sub-project
├── LICENSE                   MIT
├── pyproject.toml            uv, hatchling, Python ≥3.12, Typer; console scripts harness and hrn
├── Makefile                  setup · fmt · lint · type · test · docs · check
├── .pre-commit-config.yaml   ruff, docs sync, Markdown caps
├── .github/workflows/ci.yml  make check on push and pull request
├── src/super_harness/
│   ├── __init__.py           __version__
│   └── cli.py                Typer app: --version, --help
├── tests/test_cli.py
├── scripts/
│   ├── check_docs_sync.py    fails when a module changes without its doc
│   └── check_md_caps.py      enforces instruction-file and doc caps
└── docs/
    ├── README.md             index: one line per doc, plus when to read it
    ├── architecture.md       system map, kept current
    ├── conventions/
    │   ├── instruction-files.md
    │   ├── skills.md
    │   └── memory-files.md
    ├── modules/<module>/README.md   one per module
    └── superpowers/{specs,plans}/
```

- The current CLAUDE.md content moves into AGENTS.md and `docs/architecture.md`; CLAUDE.md keeps only the prefix and the import.
- `hrn` is an alias for `harness`, for machines where another `harness` (e.g. Harness.io's CLI) comes first on PATH. `harness skills install --cli-name hrn` rewrites the skills' command prefix, and `harness doctor` reports the clash.
- Module docs (`docs/modules/<m>/README.md`) have four sections: Purpose · Interface · Invariants · Changes (newest first, at most 20 lines). `check_docs_sync.py` fails when `src/super_harness/<m>/` or `<m>.py` changes in a commit range while its doc does not. A module gets its doc when it is created, so Foundation ships only the `cli` doc.
- Codex reads AGENTS.md natively. Foundation checks which context file `agy` reads and adds a pointer only if it does not read AGENTS.md.

### 12.2 Conventions to write

- `instruction-files.md`: entry files are routers (at most 100 lines and 15 hard rules; each link says when to read it); topic docs run 50–150 lines; every non-obvious rule says why and when it applies; nothing repeats what code or config already says; instructions are phrased positively; referenced commands are quiet on success.
- `skills.md`: §8.3.
- `memory-files.md`: the §4.5 table and line formats, including who writes what.

`scripts/check_md_caps.py` enforces AGENTS.md ≤ 100 lines and docs ≤ 150 lines; specs and plans are exempt.

### 12.3 Acceptance

- [x] `make setup && make check` passes on a fresh clone on Linux and macOS. (Linux: fresh clone of `main` at c7c6419 on 2026-10-26, 534 passed; macOS: CI's fresh checkout on macos-latest, Python 3.12–3.14, green from run #12 on.)
- [x] `uv run harness --version` and `uv run hrn --version` print the version (`super-harness 0.1.0`, same run).
- [ ] AGENTS.md has at most 100 lines; CLAUDE.md and GEMINI.md import it; a Codex session and an `agy` session started in the repo both see its rules (manual check, recorded in the plan). (agy 1.4.5 on 2026-10-22, see `docs/architecture.md`; Codex rests on its documentation until the CLI is installed.)
- [x] `check_docs_sync.py` fails on a deliberate undocumented module change and passes once the doc is updated (`tests/test_check_docs_sync.py::test_base_mode_fails_until_the_doc_lands`).
- [x] `check_md_caps.py` fails on an oversized doc (`tests/test_check_md_caps.py`).
- [x] CI runs `make check` and is green (run #18 on `main`, 2026-10-26: ubuntu and macOS × 3.12/3.13/3.14, package and audit jobs all passed).

## 13. Roadmap

| Sub-project | Scope | Exit criteria |
|---|---|---|
| 2 Store + CLI | `model`, `store`, `settings`, `memory`, `journal`, `ops` (store-only use cases); init, doctor, link, adopt; plan, ticket, memory, status and context commands | plans and tickets fully manageable from the CLI; links survive project moves; adopt merges correctly |
| 3 Engine | `adapters`, `workflow`, `scheduler`, `gitops`, `worker`; next, run, wait, approve, park, stop, pause, resume, merge; plan review and compaction jobs | integration lifecycle green with fakes; live smoke green per installed provider |
| 4 Skills | five installed skills (`open-ui` ships with SP5), seven role skills, installer, plugin manifests, lint, eval | evals pass on claude, codex and agy |
| 5 UI | FastAPI, SSE, seven screens; the `open-ui` skill | canvas parity checklist complete; live updates; every action goes through `ops` |
| 6 Custom agents | custom steps in SETTINGS.md, `harness agent new\|remove`, the New agent dialog, CI on GitHub, canvas follow-ups (`2026-10-26-sp6-custom-agents-design.md`) | a custom step runs like the built-in step of its kind; CI green |
| 7 Production readiness | speed on large stores, hardening, packaging, release and community docs (`2026-10-26-sp7-production-design.md`) | views under 1 s warm on 1,500 tickets; clean artifacts; CI, package and audit green |
| 8 Kengash naming | every user-facing name follows Kengash AI, with a compatible upgrade from 0.1.0 (`2026-10-26-sp8-kengash-naming-design.md`) | a 0.1.0 store upgrades untouched; old names warn until 0.3.0 |
| 9 Completion audit | what the 2026-10-27 audit found open against the original request: a project name or folder for `--project` and the skills, tags on board cards, names SP8 missed (`2026-10-27-sp9-completion-audit-design.md`) | `make check` and the live end-to-end smoke green on claude and agy |
| 10 Agents and workflows | skills as the `kengash` plugin, built-in agents fixed, agents and workflows fully editable in the UI and the CLI, `routing` per importance (`2026-10-30-sp10-agents-workflows-design.md`) | evals green; Agents and Workflow screens match the chosen mock-ups from 360 px |
| 11 Auto flow | an approved plan becomes tickets at once and the loop follows (Auto mode `loop_start`, else one question); loop leases keep one live loop per project; `wait` reports `queued` (`2026-11-06-sp11-auto-flow-design.md`) | evals green on claude for the hand-off, Auto mode and a refused second loop |
| 12 Worker reliability and visibility | a valid output survives a late CLI error; `network` resumes, then falls back; stream-json workers; `kengash ps`, `logs -f`, `wait` progress, the UI Live tab; detected test and lint commands with a checks step; doctor fixes old defaults (`2026-11-06-sp12-worker-reliability-design.md`) | the chess-samurai failure reproduced in tests and fixed; live smoke green on claude and agy |
