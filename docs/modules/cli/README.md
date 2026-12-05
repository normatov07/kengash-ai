# cli

## Purpose

Typer command surface for `kengash` (0.1.0's `harness` and `hrn` warned through 0.2.x and are gone in 0.3.0): parses arguments and formats output. From sub-project 2 on, every action is delegated to `ops`. From SP23, `next`, `wait`, `status`, `ps`, `watch`, `stats`, `loop claim` and `loop status` take their scope from the current folder (the project of the repo, subfolder or kengash worktree holding it, else every project), `-p` or `--all/-A` overriding (both: exit 1); each prints `scope: <slug>` or `scope: all (N projects)` first (inside the 5-line cap; `ps --line` stays one line) and sets `scope` on its `--json` (`ps --json` stays a list). Every `--project/-p` takes a project name or a folder inside a registered repo; one option callback (`workspace.project_slug`) turns it into the slug before a command runs, and a folder no project holds exits 4 naming `kengash init` (SP9).

## Interface

- `stats [-p PROJECT] [--days N]` (SP20 spec §3.4); a session's implementer row reads `implementer <cli> (session): N runs, - tokens, …` (SP23).
- SP23 in-session steps: `take [ID] [-p P] [--all] [--take-over] [--claim KEY] [--json]` prints the brief, or `wait: <id> <step> runs on a worker`, after `scope: …` when no ID is given (`--json` carries `scope`: the slug, `all`, or the ticket's project); a ticket a live session holds needs `--claim KEY` (its holder) or `--take-over`; `done ID --claim KEY [-p P] [--json]` reads the reply on stdin and prints `<id> submitted; run: kengash wait` (exit 1 with the reason when it is rejected); `release ID --claim KEY` (`<id> released; waiting for a session: kengash take <id>`); `thread ID [--open] [--json]` (`#<n> <mm-dd HH:MM> <by> <kind> [<finding> <status>]: <text>` per entry); `comment ID TEXT [--to ROLE] [--by WHO]` (`comment #<n> on <id> to <role>`); `skills show NAME --role [-p P]` prints a role skill.
- `memory harvest [--hook|--plan ID]`, `memory forget TEXT`, `ticket add --check` (SP18).
- `kengash --version` prints `kengash-ai <version>` and exits 0. Skills use this line to confirm the right binary is on PATH; `doctor` also accepts an older install's `super-harness <version>`.
- `kengash --help` lists commands and options.
- `run ID... [--steps N]` (`started <id> <step>→<provider>` / `skipped <id>: <reason>`; a solo or lead ticket it starts becomes `team` whatever its first step, SP23; exit 1 when none started, 4 when a provider needs setup), `approve ID [--loops N] [--tokens N] [--note TEXT] [--drop F3]...` (`--note` answers a BLOCKED line or upholds a disputed finding; `--drop` withdraws a finding; a dispute gate needs one of them; SP23), `park ID --why W`, `stop ID`, `pause` and `resume` (`--project`), `ticket changes ID [--diff]` (`<path> +a -r  loop n <step> <provider>/<model>`), `ticket attach ID [--role R]` (the resume command), `wait [--timeout 300]` (`<id> <status> loop n/max: <detail>`, `plan <id> round r/max: <verdict>, <summary>` for plan reviews, `<id> queued loop n/max: <title>` for a ticket that became ready, `idle`, exit 3 on timeout after one `progress.line` per running ticket, exit 6 under another conductor's loop); `ps [-p] [--line]` (progress lines or `nothing running`; `--line`: `kg: N running · <id> <step>→<provider> <elapsed> <action>` for a status bar), `logs ID [-f]` (`HH:MM:SS <activity>` per worker action; `-f` follows until the ticket stops), `merge ID` (`merged <id>: N commits into <base>`; exit 1 when the main tree is dirty or off base, or on a conflict), each with `--json` (SP3 spec §10).
- `kengash init [PATH] [--mode solo|lead|team]` (SP23: a new project on a terminal is asked the mode, default 1 = solo; without one it gets solo and a `mode: solo (change: ...)` line; an initialized project prints `ok <slug>: already initialized (mode: <mode>)`), `doctor [--fix] [--quiet] [--scan DIR]`, `link SLUG NEW_PATH`, `adopt PATH`, each with `--json` (SP2 spec §3). `doctor` prints warnings as `[<slug>: ]warning: <message>`; it exits 1 only for problems that are neither fixed nor warnings.
- `kengash settings show|get KEY|check`, `settings set KEY VALUE [-p PROJECT | --global]` (SP23: default the project of the current folder, exit 4 `not a kengash project` outside one; VALUE read as a YAML scalar; prints `set <key>: <value> (<scope>)`), `memory add TEXT --why WHY [--section S|--decision [--rejected R]] [--by NAME]`, `memory show [--decisions]`, `memory compact [--timeout 540]` (`MEMORY.md N → M lines`; exit 1 with the reason when the result is kept out, 3 on timeout), `context`; all take `--project/-p` (default: the project containing the current folder) and `--json`. `settings get` prints strings plain and other values as JSON; `settings check` prints problems only.
- `kengash plan new --title T --mode grill|direct|quick` (prompt on stdin), `plan save ID` (`## Section` Markdown on stdin), `plan show ID`, `plan review ID [--timeout 540]` (`plan <id> round r: pass|fail, N findings`, a `warning:` line when the review ran on the conductor's provider, then the findings; exit 3 on timeout, 5 once the rounds are used up), `plan approve ID [--skip-review]`, `plan reject ID --why W`; id commands take `--project/-p` to narrow the search.
- `kengash ticket add --plan ID [--file F]` (YAML or JSON list, else stdin), `ticket show ID`, `ticket list [--folder F]`, `ticket find TEXT`, `ticket set ID KEY=VALUE…`, `ticket move ID FOLDER[/SUB] --why W`, `status [--project P]`; `list` and `find` cover the project here, else every project; `status` prints at most 5 lines.
- `kengash next [--project P]`: tickets that can start now, one `<id> <project> <importance> <step>→<provider> <mode> <title>` line each, at most 5 (SP23: `<provider>` is `session` for a solo session step and `<provider>/<model>` for a lead helper, `default` when the role names no model on that provider; a claimed ticket a session takes again ends in ` (resume)`); otherwise why nothing can run (`--json`: everything, reasons included).
- `kengash agent new ROLE --kind read|edit|review --does TEXT [--cli P[/M]] [--step S] [--workflow W]… [--after STEP] [--send-back STEP] [--fallback P[/M],…] [--skill NAME | --instructions-file PATH|-] [-p SLUG] [--by] [--json]`: `added <role>: step <step> in <workflows>[; skill roles/<role>/SKILL.md]`; `kengash agent remove ROLE [-p SLUG]`: `removed <role>`; without `-p` both act on the defaults (SP6).
- `kengash agent edit ROLE [--cli] [--fallback] [--on|--off] [--blocking|--no-blocking] [--bypass-permissions|--no-bypass-permissions] [--kind] [--does] [--skill | --instructions-file PATH|-] [-p] [--json]`: `edited <role>: <keys>[; instructions roles/<role>/SKILL.md]`; a built-in agent refuses kind, does, skill and instructions. `kengash agent copy SOURCE NEW`: `copied <source> to <new>: step <step>`. `kengash agent show ROLE [--json]`: `<role> · built-in|yours · <kind> · step <step> · on|off`, then cli and fallbacks, switches, skill, `used in: <workflow> #<position>, …`, `does:`, a blank line and the instructions (SP10).
- `kengash workflow new NAME [--from W]` (`added workflow <name>`), `rename OLD NEW`, `remove NAME`, `route IMPORTANCE WORKFLOW` (`<importance> tickets run <workflow>`), `set NAME --steps a,b,c [--on-fail STEP=TARGET]…` (`set workflow <name>: a → b → c`); each takes `-p` and `--json` (SP10).
- `kengash skills lint [PATH…]`: one `<path>: <problem>` line per problem, exit 1 when any; default targets are the packaged installed and role skills; the command tree comes from the Typer app (SP4 spec decision 7). `make lint` runs it. `kengash skills install --agent A,… [--global] [--path DIR] [--cli-name N] [--yes]`: `<agent> <name>: installed|updated|unchanged|differs → <folder>[ (<note>)]` per skill, or `antigravity kengash (plugin): …` (capped), then the diffs of skills that differ; exit 5 until `--yes`. `kengash skills eval [SKILL] [--all] [--agent A,…] [--model M] [--baseline] [--dir D] [--keep D]`: `<skill>/<scenario> <agent>: pass|fail: <reason>` per run, then `transcripts: <folder>`; exit 1 on a failure, 4 when a named agent is missing or signed out. `make evals` runs every scenario. `kengash skills show NAME [--agent A]`: the skill as installed for the calling agent (default: the detected conductor), its references appended; exit 1 for an unknown name (SP11).
- `kengash ui open [--no-browser]` prints `http://127.0.0.1:<port>/?token=<token>` (exit 4 with the install line without the `[ui]` extra); `kengash ui stop` prints `stopped` or `not running`.
- Commands that change state take `--by NAME` (default `$HARNESS_AGENT`); stdin must be piped, never a terminal.

## Invariants

- Status and action commands print at most 5 lines by default; `--json` gives full output (spec §6).
- `loop claim [-p] [--take-over]` (`loop claimed: <held projects, comma-separated>`, then `skipped <slug>: <holder>` for each project another loop holds; exit 6 only when none is free: `loop running: <agent> pid <pid> on <scope>, seen <age>; if that loop has ended: kengash loop claim --take-over`), `loop release [--force]` (`loop released: <scope>`, `no loop held here`, exit 1 `not released: N runnable; run: kengash next` or `not released: N ready, waiting for a slot; run: kengash wait`), `loop status [-p]` (a line per live lease, `loop running: …` or `this session holds the loop on <scope>`, else `no loop running`; then `loop_start: ask|auto`), each with `--json` (SP11 spec §4.8).
- Exit codes: 0 ok · 1 error · 2 usage · 3 wait timeout · 4 setup needed · 5 user decision needed · 6 another loop covers the scope.
- `cli` imports only `ops` and `model` (spec §3.1).

## Changes

- 2026-11-09: `context` prints `loop_start: auto` when the project is in Auto mode (SP21).
- 2026-11-09: `stats` prints the minutes spent waiting for subscription limits (SP20).
- 2026-11-09: `stats`; `ticket add`, `move` and `set` advance the relay (SP20).
- 2026-11-09: harvest and forget commands; `next` prints what is stuck; `ticket add` prints the graph (SP18).
- 2026-11-08: `approve` and `resume` run the relay; `loop status` adds `relay on: <scopes>` (SP17 review).
- 2026-11-08: `kengash agent edit --model-for IMPORTANCE=PROVIDER[/MODEL]` (`IMPORTANCE=` clears it), `agent show` lists them; `kengash merge` then runs the relay; `loop claim` and `loop release` record the relay intent (SP17).
- 2026-11-07: `kengash resume` prints `skipped <id>: <reason>` for each ticket it could not restart (SP16 review).
- 2026-11-07: `kengash merge` adds `DECISIONS.md +N lines` when the ticket's decisions were recorded (SP16).
- 2026-11-07: `kengash plan approve` adds `DECISIONS.md +N lines` and any `warning:` lines (SP16).
- 2026-11-07: `kengash memory add --process` (not with `--decision`, `--rejected` or `--section`); `kengash context` ends with `# Record` and the when-to-record hint (SP16).
- 2026-11-07: `approve --note TEXT` answers a ticket's BLOCKED line; on any other gate it is refused (SP15).
- 2026-11-07: `doctor` prints a line it fixed without `warning:` (SP14).
- 2026-11-07: `forget PROJECT [--yes] [--by]`: asks for the project name on a terminal, exit 5 off one without `--yes`; prints `forgot <slug>: N plans, N tickets, N worktrees removed; the store's git history keeps them` (SP14).
- 2026-11-07: `watch [-p] [--once] [--json]`: the board redrawn every `REFRESH_S` on the alternate screen (rich `Live`), plain lines with `--once` or off a terminal; viewer commands name their tab and exit cleanly on SIGTERM or SIGHUP (SP13 M2).
- 2026-11-07: `run`, `approve` and `loop claim` end their line with `(watch: <tab or command>)`; `logs ID --watch` (follows through gates until done, names its tab, registers as the ticket's viewer, waits for Enter at the end on a terminal); `ticket attach ID --tab` (SP13 M1).
- 2026-11-06: `doctor` prints `note: …` information lines (not with `--quiet`); they never fail it (SP12 M3).
- 2026-11-06: `logs -f` skips the activity stream's heartbeats (SP12 M2).
- 2026-11-06: `wait` defaults to 300 s and prints progress on a timeout; `ps`, `logs` (SP12 M2).
- 2026-11-06 (final review): `wait` folds queued events into `queued: N tickets ready; run: kengash next` and points capped lines at `kengash status`.
- 2026-11-06: `loop claim|release|status`; exit 6; `wait` prints `queued` lines; `skills show` (SP11 M1).
- 2026-10-30: 0.3.0 drops the `harness` and `hrn` console scripts and `cli.legacy`, as 0.2.0 announced.
- 2026-10-30 (final review): `skills install` prints `note: …` lines (Claude Code's trust dialog for a project install); an `--instructions-file` that cannot be read exits 1 naming it.
- 2026-10-30: `agent edit|copy|show`, `agent new --fallback --skill --instructions-file`, the `workflow` group; help texts say `PROVIDER or PROVIDER/MODEL`, since Rich read `[/MODEL]` as markup and `agent new --help` crashed (SP10 M2).
- 2026-10-30: `skills install` prints a note after an entry, such as the agy plugin fallback (SP10 M1).
- 2026-10-27: `--project/-p` takes a project name or folder on every command (SP9).
- 2026-10-26: `skills install --cli-name` defaults to `kengash` and prints `removed` for an obsolete skill of ours (SP8).
- 2026-10-26: the command is `kengash` (0.2.0); `harness` and `hrn` run `cli.legacy`, which prints `harness is now kengash; the harness and hrn names stop working in 0.3.0` on stderr and runs the same app; `--by` reads `KENGASH_AGENT`, then `HARNESS_AGENT` (SP8).
- 2026-10-26: `init` and `link` print the `.kengash` link (SP8).
- 2026-10-26: every run first moves a 0.1.0 store once and prints the note on stderr (SP8).
- 2026-10-26: the package is `kengash_ai` (the app is Kengash AI, distributed as `kengash-ai`; SP7 spec decision 16).
- 2026-10-26: on native Windows every command exits 4 with "kengash runs on Linux and macOS; on Windows use WSL" (SP7).
- 2026-12-04: `stats` prints the lead-time line: median minutes per merged ticket and its split (SP22).
- 2026-12-04: `stats --json` carries `lead.shares` (SP22 review).
- 2026-12-05: `approve --drop F3` (repeatable) withdraws findings of the ticket's thread; `--note` also rules on a disputed finding (SP23).
- 2026-12-05: scoped commands print their scope first and take `--all/-A` (SP23).
- 2026-12-05: a deleted current folder (a merged ticket's worktree) scopes to every project (SP23).
- 2026-12-05: `loop claim` prints the held projects and a `skipped <slug>: <holder>` line per skip (SP23).
- 2026-12-05: `next` lines carry the mode, `session` or a lead helper's `<provider>/<model>`, and ` (resume)`; `run` hands solo and lead tickets to workers (SP23).
- 2026-12-05: `resume` leaves a paused solo or lead ticket waiting for a session (`skipped <id>: waiting for a session: kengash take <id>`), listed by `next` as resume (SP23 review).
- 2026-12-05: `take`, `done`, `release`, `thread`, `comment`, `skills show --role`; `stats` shows session tokens as `-` (SP23).
- 2026-12-05: `take` with no ID prints its scope first and sets `scope` on `--json`; `take ID --claim KEY` takes a held ticket again (SP23 review).
- 2026-12-06: `wait` prints `<id> session loop n/max: <reason>; take it: kengash take <id>` and one `needs_approval` line per dispute; `ps` adds `<id> <project> <step> session <agent> pid <pid> since <hh:mm>` per live hold; `status` lists `- <id> session: <title> (<project>)` (SP23).
