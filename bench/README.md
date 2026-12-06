# Benchmark

Fixed tickets run through the real Kengash pipeline, each scored by checks the agents never see (SP24 spec §5.2). It measures role skills: run it before and after a role-skill change and compare the two runs. It is repo-only and never shipped.

It spends subscription quota, so `make check` never runs it. `tests/test_bench.py` drives the runner with the fake CLIs, on the `_smoke` case.

## Running

```bash
make bench                      # every case, on the working tree's role skills
make bench REF=main             # the role skills as they are at main; everything else from the working tree
make bench CASES=py-callers,plan-trap REPS=3
make bench-compare A=bench/results/<a>.json B=bench/results/<b>.json
```

- `REF` swaps only `src/kengash_ai/roles/`. Each `<role>/SKILL.md` at that ref is written to a temporary folder that `KENGASH_ROLES_DIR` names, and every worker reads its role skill from there. The installed skills (`skills/`) are not swapped, because the benchmark drives workers and workers use only role skills.
- Results go to `bench/results/<date>-<ref>.json` (`worktree` without a ref), rewritten after each case. Each case's sandbox stays under `bench/results/work/<date>-<ref>/<case>-<rep>/`, holding its store, repo, worker logs and `hidden.out`. The folder is git-ignored.
- A case whose `needs` are not on PATH is skipped, and the reason is recorded once: `needs go`.
- A run that is interrupted (Ctrl-C or SIGTERM), or in which a case timed out or errored, writes `"complete": false`. Either way it stops every worker the sandbox store still lists.
- `bench-compare` exits 0 when B meets the acceptance rule:
  - no case that passed in A fails in B;
  - B's total of passing runs is no lower than A's;
  - B ran every case that A ran.

  A case skipped or errored on either side is "not compared": it is never a regression and never a pass, and it counts in neither total. A quota hit must never look like a skill regression. With `REPS`, a case passes when most of its runs pass.

## A case

`bench/cases/<name>/`, where the folder name is the case name. Names that start with `_` are left out of a full run.

| Path | What |
|---|---|
| `case.yaml` | the case, below |
| `repo/` | the fixture: every file is committed to `main` of a scratch repo |
| `hidden/` | the hidden checks, copied into a fresh checkout of `main` only after the loop |
| `change/` | review cases only: the change under review, committed on top as `kg(<ticket id>) <title>` |

### `case.yaml`

| Key | Default | Meaning |
|---|---|---|
| `kind` | (required) | `loop`: the ticket runs through the whole pipeline; `review`: only review steps run, on `change/` |
| `needs` | `[]` | binaries that must be on PATH, else the case is skipped |
| `settings` | `""` | the project's `SETTINGS.md` |
| `plan` | (required) | the plan's prompt, created with `kengash plan new --mode quick` |
| `tickets` | (required) | the YAML list for `kengash ticket add` |
| `hidden` | (loop: required) | a shell command run in the checkout; exit 0 passes |
| `allowed` | `[]` | globs (`fnmatch`) that the merged change should stay within |
| `reference_lines` | `0` | lines a hand-written solution adds, to set against `added_lines` |
| `timeout_min` | `40` | the loop's time limit |
| `step` | `[review_code, security]` | review cases: the review steps to run, in order |
| `seeded` | `[]` | review cases (required): `{file, line, label}` for each planted defect |

Settings rules:
- A loop case sets `mode: team` and `merge.mode: auto`, so the run ends with no conductor.
- It also puts every role on one CLI and model, and keeps them the same across runs being compared.
- The bench writes `memory.harvest: off` into the sandbox's defaults, so no harvest spends quota after a merge.
- A review case leaves `loop_start` at `ask`, so that adding its ticket starts no worker.

## How a case runs

Every case gets the same setup, as `kengash skills eval` builds a sandbox:
- a temporary store with a scratch repo built from `repo/`;
- `kengash init --mode team`;
- the settings;
- the plan;
- the tickets.

**Loop case.**
- `kengash run <ids>`, then `kengash wait --json --timeout 300` again and again. A ticket that turns ready, such as a dependent ticket after a merge, is started again, as a conductor would start it.
- The loop ends when one of these happens:
  - every ticket is `done/…`, parked or waiting for approval;
  - nothing runs and nothing can start (`stuck: …`);
  - `timeout_min` passes (`timeout: …`).
- Scoring:
  - `passed`: every ticket merged (a ticket closed by a split does not count), and `hidden` exits 0;
  - `rounds`: the number of `ticket.recirculated` events;
  - `outside`: changed paths that match no `allowed` glob;
  - `added_lines`: from `git diff --numstat` of `main` against the fixture;
  - `tokens`: the tickets' `tokens`;
  - `seconds`: the time from `run` to the end.

**Review case.**
- One ticket, with `change/` committed as its `kg(<id>)` commit.
- Each `step` is one real worker call (`probes.run_role`). The role and its CLI and model come from the case's own `settings` agents block (`code-reviewer: {cli: claude/opus, skill: review-code}`). The role skill is the one the run uses (`KENGASH_ROLES_DIR`), and the call gets the commit's diff stat.
- Scoring, over the findings of all the steps:
  - `recall`: the share of seeded lines that have a finding in the same file within 3 lines, at any severity;
  - `false_positives`: high and medium findings near no seeded line;
  - `passed`: recall is 1.0 and there is at most 1 false positive.
- A call that errors (`rate_limit`, `network`, `auth`, `crash`, `schema`) stops the case unscored: `error` holds the kind and detail, `passed` is false, and the run is not complete. Re-run the case.
