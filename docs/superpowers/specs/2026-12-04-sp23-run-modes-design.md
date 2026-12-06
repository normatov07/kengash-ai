# SP23: Run modes, scope from the folder, and review threads

Status: draft 2026-12-04, from the user's request: three modes picked at `kengash init` and changeable in the UI ("only apply for new opened context, current running agents can run old status"), agents that "conversation like real peoples" so a failed review reaches the previous agent "in its context" with why and how to fix, one session that works every project ("if I open non inited project it work all project"), and "analyse our past experiences and fix them properly". The user picked approach 1 (§5). Decisions marked *(call)* are the builder's; the user may veto any of them.

## 1. Intent

One developer, many projects, the subscriptions they already have. Today every ticket step is a separate headless worker. That is right for big parallel work, but since 2026-11-12 the user has closed tickets inside their own session instead, because it is cheaper and nothing gets lost between cold sessions. SP23 makes that a supported mode, adds a middle mode (one lead session with its own parallel helpers), and fixes the biggest loss in the worker mode: review feedback that the next agent cannot see.

Success: the user picks a mode once per project; one session started anywhere works the right set of projects; a reviewer's comment reaches the implementer with what, where, why and how to fix; no round repeats a point already settled; a ticket's whole conversation is readable after it merges.

## 2. Evidence from past runs

Source: `~/.kengash/journal` 2026-11-06 → 2026-12-04, the chess-samurai ticket files, and SP22 §1.

| Problem | Evidence | Fixed here by |
|---|---|---|
| Feedback is lost between rounds | 244385a8, ef72ed0e, 1d0123a6 went review → implement 3–4 times, 0.8M–1.6M implementer tokens per round; each review overwrites `## Findings`, a pass empties it, done tickets keep none | the thread (§6.7) |
| Repeated review rounds | review_code failed and resent 10+ times; review_plan stalled twice at 2 rounds | verdicts per finding, scoped re-review, disputes (§6.7) |
| Headless denials reach the user again and again | e17a7ae0 asked 4× about the same `git merge` and generator commands | solo runs in the user's session, where prompts reach them live; helpers and workers get the one-folder grant (§6.3) |
| Parallel workers share one 5-hour window | one ticket polled quota 30× over ~7.5 h (11-11); three workers waited ~4 h (11-09) | solo and lead run one conductor; global loops share the existing caps (§6.10) |
| The user stopped using loops | 2026-11-12: 5 tickets closed "implemented and verified in-session (no workers)" | solo mode (§6.4) |

SP12–SP22 already fixed dead model names, network resumes, check loops and escalate-then-park; SP23 builds on them.

## 3. Research that shapes the design

| Source | What we take |
|---|---|
| obra/superpowers `subagent-driven-development` | Fresh subagent per task, separate reviewer; fix rounds send open findings verbatim to the same implementer, then a fresh implementer one tier up with "a prior implementer attempted this N times"; the re-review covers only the fix diff and marks each finding ADDRESSED or NOT ADDRESSED; minor findings are logged and never start a round; progress lives in a file, not the chat; "turn count beats token price" |
| multica-ai/multica (daemon prompts, squads docs) | One thread per issue; a run's prompt carries the new comment ("focus on the comment below; earlier comments are context") and a CLI to list the thread and reply, so history is pulled, not pasted; loop breakers: back to the leader after 3 rounds between the same two members, 20 handoffs a day, a failure, or a reply that names no next owner; a new comment never stops a running run |
| affaan-m/ECC `team-agent-orchestration` | Every work item has an owner, scope, state, evidence and a merge gate; "invisible work" (output only in a chat transcript) is a failure mode |
| aihero.dev skills (Matt Pocock) | Gates between stages, fresh session per stage; acceptance names the observation that would show it false; "no instruction makes an agent comply 100% of the time", so kengash checks outputs |
| andrej-karpathy-skills | Surface assumptions, simplest change, surgical edits, verifiable goals; feeds the role skills (SP24) and the reviewer's "concrete fix" rule here |
| Cognition, Anthropic (SP22 §2) | One writer per worktree; a clean-context reviewer; agent teams and subagents do not run under `claude -p`, so in-session helpers need the user's interactive session |
| git, kubectl, Docker Compose | Scope from the current folder (walk up), `-A`/`--all` for everything, the folder names the project |

## 4. Goals, non-goals, anti-goals

Goals: three modes per project, chosen at init and in the UI, applied per ticket when it starts; one review path and one thread for every mode; scope from the folder; one session running many projects, mixed modes included.

Non-goals: rewriting the role and installed skills beyond what the modes need (SP24); Multica's ideas and the UI redesign (SP25); quota-aware routing; free agent-to-agent chat outside a ticket's thread; building subagents for providers that have none.

Anti-goals (a failure even if it works): a settings change that alters a running ticket; an agent writing store files; a session reviewing its own code; feedback history lost at a pass or a merge; a command that silently works on another project than the user expects; new knobs where an existing setting fits.

## 5. Approaches

1. **The user's session runs solo and lead; workers run team** *(picked)*. Kengash verbs (`take`, `done`) keep every mechanical step and state change in the CLI; reviews always run as fresh workers. Cheapest, in front of the user, permission prompts reach them live. Needs the session open; quality held by kengash checks, not by prose alone.
2. Detached workers for every mode (one long worker for solo, a lead worker told to use subagents). Survives a closed terminal, uniform monitoring. Rejected: not "all in one place", headless denials hit every mode, a long session fills its context, subagents under `claude -p` are hard to watch; team mode already covers "close the terminal".
3. Modes as presets of existing settings. Rejected: solo would still open a session per step; lead cannot be built.

## 6. Design

### 6.1 Modes and where they live

- `mode: solo | lead | team` in SETTINGS.md, in the defaults and per project. The names are the user-facing names too: **Solo** (one session, one ticket at a time), **Lead** (one session leads, helpers work tickets in parallel), **Team** (a worker per step, many in parallel).
- A ticket records its mode in its state when it is first claimed and keeps it until it merges or is parked. A ticket a worker runs with no mode was claimed before SP23 and records `team`; one approved out of a park records the scope's mode then (its re-claim). A change of `mode` affects only tickets not yet claimed; `status`, the board and the ticket page show each ticket's mode. `kengash run <id>` on a solo or lead ticket hands it to workers, records `team` for that ticket and prints `<id> mode: team (was <mode>; workers run all its steps now)`.
- Projects registered before SP23 have no `mode`; they read as `team`, their behaviour today, and `doctor` says how to change it *(call)*. The seeded default for new projects is `solo` *(call; cheapest, matches the user's practice)*.
- Who runs each step kind:

| Step kind | solo | lead | team |
|---|---|---|---|
| read, edit (plan, implement, custom) | the conductor session, one ticket at a time | a helper subagent per ticket | a detached worker |
| review (review_plan, review_code, security, custom review) | a detached worker in the reviewer's own session | same | same |
| shell, checks | kengash | kengash | kengash |

Reviews stay workers in every mode, so nobody reviews their own code and every review writes the same thread. A reviewer's session is resumed across rounds as today (`sessions.reuse`); it is never the implementer's.

- In solo and lead, the conductor's own provider runs the editing steps (the user: "one code agent for example claude runs all tasks"). The model is the role's model for the ticket's importance when that entry names the conductor's provider (`by_importance`, then `cli`, then `fallback`, in order); otherwise the session's own model in solo, and the provider's default for a lead helper *(call)*. Reviews, shell steps and `plan.reviewer: different-provider` follow settings unchanged. `next` prints `→session` for a solo step and `→<provider>/<model>` for a helper; a helper counts against its provider's `sessions.per_provider` cap.

### 6.2 `kengash init` asks for the mode

- `kengash init [PATH] [--mode solo|lead|team]`. In a terminal with no `--mode`, it asks with three numbered choices, one line each, Solo first and marked recommended. With no terminal and no `--mode`, it uses the default and prints `mode: solo (change: kengash settings set mode team, or in the UI)`. On an initialized project it prints the current mode; `--mode` there sets it.
- Installed skills that offer to register a folder (exit 4) ask the user the mode in chat, then pass `--mode`.
- `kengash settings set <key> <value> [-p <project> | --global]` is new (the UI already writes settings through `ops.configure`; the CLI gains the same comment-preserving write).

### 6.3 In-session steps: `kengash take` and `kengash done`

- `kengash take [<id>]` claims the next runnable solo/lead ticket in scope (or `<id>`), records the holder (the conductor's pid and agent, as loop leases do), creates the worktree, holds paths as an editing worker does, and prints the brief: step, worktree path, the role skill to load (`kengash skills show <role>`), the memory digest, the plan's file pack, the open thread entries (§6.7) and the reply format. It refuses a team ticket (`use kengash run`).
- `kengash done <id> --claim <key>` reads the step's reply as JSON from `<worktree>/.kengash/reply.json` (the session writes it there; `take` puts `/.kengash` in the repo's `info/exclude`, so it is never committed, and the grant's worktree edit rule covers it; the file is removed once the reply is saved, a rejected one stays; piped stdin is read when no file exists) (the same schema as the worker's, with `replies`, §6.7) and validates it at once (claim, schema, a reply to every open finding). It saves the reply and hands the checks (with the existing fix-turn rules), the commit with the usual trailers and the next step to a detached `kengash worker done <id>` job, then returns "submitted; run: kengash wait". A check failure while check turns remain, or a refused commit, sends the ticket back to `in_process/session` with a `ticket.session` event naming why; the agent then `take`s it again *(call)*.
- Where in-session edits happen (the user's choice): worktrees stay in `~/.kengash/worktrees/`. `kengash skills install --global`, which the user runs, adds that folder to Claude Code's `permissions.additionalDirectories` in `~/.claude/settings.json` and to its `permissions.allow` the session's own commands, one prefix rule each (`Bash(kengash take:*)` and likewise `done`, `release`, `next`, `wait`, `status`, `ps`, `thread`, `comment`, `run`, `loop`, `skills show`, `doctor`, `context`, `logs`, the read-only `ticket list` and `ticket show`, plus `Bash(kengash --version)`), and `Edit(//<abs worktrees>/**)`, which pre-approves edits (Write included) inside `~/.kengash/worktrees` only. So sessions started anywhere, and background helpers that cannot ask, work tickets without prompts; every other verb (`settings set`, `approve`, `merge`, `memory add`, `init`, `skills install`, `agent`, `workflow`, plan and ticket commands) asks the user as before (the user's ruling on review I1, I7b). The install never removes a user's rule; when the user allows `Bash(kengash:*)` it says that rule still lets every kengash verb run unasked. `kengash doctor` reports a missing grant with the command to fix it, and `take` refuses with the same line when the conductor is Claude and the grant is missing: the folder, the worktrees `Edit` rule and `Bash(kengash take:*)` (or the broad rule) must all be listed, across the user's `~/.claude/settings.json` and the ticket's repo's `.claude/settings.json` and `.claude/settings.local.json`, which Claude Code merges (R21; the eval sandbox grants itself that way, with the same helper, and a solo or lead loop eval's conductor gets no kengash rule beyond that grant, so a pass proves the grant suffices). Codex gets the matching writable-root setting; the builder checks agy's equivalent with the subagent check (§6.5).
- `take` prints a claim key; `done` and `kengash release <id>` need `--claim <key>`. A lead's helpers share the lead's process, so the key, not the pid, tells them apart *(call)*. A holder whose process is gone loses the ticket at once, as a dead loop lease does: `next` lists it as `resume`, and any session can `take` it; the worktree, thread and handoff carry the state. A live holder keeps it however quiet it is, until another session runs `take <id> --take-over`, or the ticket is parked, moved or failed: that ends the hold and frees its slot (ruling R25). A helper that fails is re-dispatched by its lead with the same key (`take <id> --claim <key>`); a bare `take` never offers a held ticket, the same pid included. Journal: `step.start`/`step.end` with `by: session`; tokens are not measured in-session and show as `-` in `stats` *(call)*.

### 6.4 Solo

The loop skill takes one solo ticket at a time: `take` → load the role skill → work in the worktree → `done` → `wait` for the review → on a send-back, `take` again (it reprints the open findings). The session cannot change its own model, so in solo the role's `escalate` models are used only for the SP22 escalation round at a cap: that one round runs as a detached worker on the escalate model, the ticket stays solo, and the next `take` returns it to the session *(call)*. After a merge the skill tells the agent to treat the next ticket as new; nothing it needs lives only in its context, so a compaction or a new session loses nothing.

### 6.5 Lead

- The lead runs `kengash next` and, for each runnable lead ticket up to the caps, starts one helper subagent in the background with a short brief: the worktree, "run `kengash take <id>`, follow it, finish with `kengash done <id>`, reply in at most 10 lines". It names the model explicitly: the implementer's model for the ticket's importance, from settings. The caps are the workers' caps, `sessions.max` and `sessions.per_provider` *(call)*.
- The lead never edits code itself; it coordinates, waits on helpers and reviews, and brings decisions to the user (superpowers: the controller's context stays clean).
- Each round's helper model comes from the same choice as a worker's (`ops.agents.pick`, so SP20's `escalate` models apply from loop 2). A fix round resumes the same helper when the picked model is the helper's and the agent can message it (Claude Code `SendMessage`); otherwise a fresh helper starts with the thread. The SP22 escalation round is always a fresh helper.
- Providers without in-session subagents run the lead's parallel tickets as `kengash run` workers on the same provider. `kengash skills show loop` tells each agent which it is. The builder checks Codex and agy (`agy agents`, `--agent`) before planning and records the result in the provider table of `docs/modules/adapters/README.md`.

### 6.6 Team

As today, plus the thread: workers read open entries in their prompt and write findings, verdicts and replies through their step output.

### 6.7 The review thread

- One file per ticket, `projects/<slug>/threads/<id>.jsonl`, append-only, written only by kengash, committed with the store, and kept after the merge. Entries: `finding`, `verdict`, `reply`, `comment`, `ruling`, `event` (escalated, parked, taken, handed back); each has `n`, `ts`, `by` (role, agent and model, or `user`) and `loop`.
- A finding gets an id per ticket (`F1`, `F2`…) and a required `why` next to `severity`, `file`, `line`, `issue`, `fix`. `fix` names a concrete change; the review role skill and a schema check reject a `fix` shorter than a few words *(call: 3 words)*.
- The reviewer's reply adds `verdicts`: one per open finding, `addressed | not_addressed | withdrawn` with a note. Kengash rejects a reply that skips an open finding. The re-review sees the open findings and the diff since the head the last review saw; new blocking findings must be in that diff or `high` *(call)*. Other new findings are written as `deferred`: they show on the ticket and in the merge report and never start a round.
- The implementer's reply adds `replies`: one per open finding, `fixed | disputed` with a note (what changed, or why not). Kengash rejects a reply that skips one.
- A disputed finding: the next review must uphold it (with a reason) or withdraw it. Upheld after a second dispute: a gate with both sides quoted, `needs_approval`, or park in Auto mode. The user's answer (`approve --note`, a UI comment) is a `ruling` entry.
- Rounds use the existing limits: `loop_max` per importance, `loop_at_cap: escalate`, `agents.<role>.escalate`. Rounds before the escalation resume the implementer's session. The escalation round is a fresh session whose prompt starts "A prior implementer attempted this N times; you own it now. Run `kengash thread <id>` for what was tried."
- Prompts carry the open findings verbatim and the entries new since that session last spoke, marked new ("focus on these; the rest is context"). The full history is `kengash thread <id> [--open] [--json]`. The ticket's `## Findings` section is generated from the open findings, for existing readers.
- `kengash comment <id> [--to <role>] TEXT` adds a `comment` from the user, or from an agent in its reply. It reaches the next session of that role (default: the next step's), and never stops a running step.

### 6.8 Scope from the folder

| Where a command runs | Scope |
|---|---|
| Inside a registered repo, a subfolder, or one of its worktrees | that project |
| Anywhere else | every project |
| `-p <name or folder>` | that project |
| `--all` / `-A` | every project, even inside one |

- Applies to `next`, `run`, `take`, `wait`, `status`, `ps`, `watch`, `stats`, `loop claim|release|status`. Commands that create or change one project's records (`plan`, `ticket add`, `settings set`, `memory add` without `--global`) keep needing one project; in an unregistered folder they exit 4 as today, and the skills ask whether to register the folder (with its mode) or which project to use.
- Every scoped command prints `scope: <slug>` or `scope: all (N projects)` as its first line; `--json` carries `scope` *(call)*.
- This changes plain `kengash next`, `wait` and `status` inside a project from every project to that project. CHANGELOG and the skills say so.

### 6.9 Loop locks per project

- A loop lease covers one project. Claiming a scope takes each free project in it and prints the ones it skipped with their holder; a refresh takes projects that became free or were registered later. `--take-over` works per project. A global loop and a project loop can run side by side.
- Leases written before SP23 with no project are read as covering every project until they go stale *(call)*.
- A conductor's lease is never narrowed by the folder: once a detected conductor holds a lease, a plain `wait`, `next` or bare `take` (no `-p`, no `--all`) covers the lease's projects wherever it runs, a ticket's worktree included. An explicit `-p` or `--all` is honoured: it claims or extends the lease for that scope as before, and LoopBusy applies when another conductor holds it (ruling R24). Display-only commands keep the folder's scope (§6.8).

### 6.10 Many projects in one session

- `next` lines add the mode: `<id> <project> <importance> <step>→<provider> <mode> <title>`.
- The loop skill dispatches team tickets (`kengash run`) and lead tickets (helpers) first. A session that leads helpers never edits code, so its solo tickets go to one helper at a time; a session with no lead tickets in scope works its solo tickets itself while team workers run. Solo means one ticket at a time across the scope, not one per project *(call)*.
- The existing caps (`sessions.max`, `sessions.per_provider`) count workers and helpers together across projects, so a global loop cannot multiply quota use. Order is the scheduler's: importance, critical path, fairness between projects.

### 6.11 UI

Current UI style (the redesign is SP25):

- Settings: "Run mode", three choices with one line each, and "Applies to tickets started after the change; running tickets keep their mode."
- Overview: the loop line names the modes in scope. Board cards: a mode chip and the count of open findings.
- Ticket: the mode next to the status; a **Thread** tab, opened first when findings are open:

```
Thread · 3 open · 1 deferred                                  [Show resolved]
F3  HIGH  lib/game.dart:120                                         OPEN
    Move list is rebuilt on every frame.
    Why: 60 rebuilds a second drop the phone below 30 fps.
    Fix: cache moves in GameState and rebuild only on a move.
    └ implementer (gemini) · disputed: rebuild is cheap, measured 0.2 ms
    └ code-reviewer (opus) · upheld: profile shows 4 ms on the V2027
───────────────────────────────────────────────────────────────────────────
[ Comment for the next agent…                                ] [Send]
```

- The composer posts `comment`; a comment on a parked ticket offers "Comment and retry".

### 6.12 Skills

- `loop`: the mode branches, within the conductor-facing size caps; details in `references/solo.md` and `references/lead.md`. The init question in every skill that registers a folder.
- Role skills `implement` and `review-code`, `review-plan`, `review-security`: answer every open finding; findings with why and a concrete fix; a verdict on every open finding; the re-review scope. The wider rewrite from the karpathy, superpowers and aihero research is SP24.

## 7. Contracts changed

The main spec (`2026-10-22-kengash-design.md`) changes first (hard rule 1): modes and who runs each step kind, the scope rule, loop leases per project, the thread file, the ticket's mode, `take`/`done`/`thread`/`comment`. `docs/conventions/memory-files.md` gains the thread format; each touched module's README changes in the same commit (hard rule 2).

## 8. Testing

- Unit: the scope table (registered repo, subfolder, worktree, outside, `-p`, `--all`); per-project leases (skip, pick up, old leases); the mode recorded at claim and unchanged by a later settings change; thread append and read; replies and verdicts that skip an open finding are rejected; deferred findings never start a round; dispute → uphold → gate, and park in Auto mode; prompts carry only open and new entries.
- Integration with fake CLIs: a team ticket through three rounds and an escalation with the thread intact; `take`/`done` with failing checks and a fix turn; a global loop over two projects in different modes.
- Evals: the loop skill in solo and lead on claude; lead's worker fallback on agy.
- Live (`make live`): one solo ticket on real claude.
- UI: the Thread tab, the comment post, the Run mode setting; axe clean.

## 9. Left to the builder

The exact verb names if `take`/`done` clash with something; Codex and agy subagent support (§6.5); the thread's on-disk field names; how `done` reports long checks.

## 10. Roadmap

SP24 Skills (karpathy, superpowers, ECC, aihero; backend, frontend, mobile and reverse-engineering skills with REA's MCP server). SP25 Multica's ideas and the UI rebuilt from its patterns in our own code and brand: the Multica License requires any UI derived from its UI code to keep showing Multica's logo, name and copyright. Then the SP22 roadmap: quota-aware routing, parallel review, bench and retro, one branch per plan.

## 11. Sources

obra/superpowers `skills/subagent-driven-development` (SKILL.md, references/fix-loop.md); multica-ai/multica `server/internal/daemon/prompt_*.go`, LICENSE, multica.ai/docs (agents, squads, assigning-issues, chat, skills, autopilots); affaan-m/ECC `skills/team-agent-orchestration`, `skills/security-review`; aihero.dev/skills; multica-ai/andrej-karpathy-skills; SP22 spec §2.
