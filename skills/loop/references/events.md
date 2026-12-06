# Acting on a wait event

## Auto mode

When `kengash loop status` prints `loop_start: auto`, ask the user nothing while the loop runs. kengash grants tokens, retries failed tickets and merges, and gives a ticket at its loop limit or stall one retry in a fresh session; the next time, it parks the ticket and frees its paths for the others. Do not act on `failed`, `stalled`, `parked` or `awaiting_merge`. A ticket with `gate: hitl` is still the user's to approve.

If a `needs_approval` event has a `loop cap` detail, the user set `loop_at_cap: ask`: put every such ticket in one question, recommend a number, and on yes run `kengash approve <id> --loops N`.

## Otherwise

| Status | What you do |
|---|---|
| `queued: N tickets ready` | run `kengash next` and act on each line as loop step 3 says |
| `session loop n/max: …; take it` | a check failed, a commit was refused or review sent it back: take it again as `references/solo.md` step 6 says (or message its helper, `references/lead.md`) |
| `needs_approval` waiting on a ruling about a disputed finding | run `kengash thread <id>` and show both sides; on the user's ruling, `kengash approve <id> --note "<ruling>"` (upholds the finding) or `--drop F<n>` (withdraws it); plain `approve` is refused here |
| `awaiting_merge` | the detail says why it waits (under `merge.mode: auto`, why kengash could not merge it, such as uncommitted changes in the main working tree); ask the user; on yes, `kengash merge <id>` |
| `needs_approval` | explain the detail (loop or token cap, approval step, or `blocked: <what>`: quote it and ask what the user supplies or decides); on yes, `kengash approve <id>` (`--loops N` for more loops; for a blocked ticket `--note "<the user's answer>"`); an answer that sets a rule for later work is also recorded with `kengash memory add`, as the `# Record` part of `kengash context` says |
| `stalled` | show `kengash ticket show <id>` findings; offer to re-plan with `/kengash:plan` or to retry: a solo or lead ticket with `kengash take <id>` (add `--claim <key>` if this session held it), a team ticket with `kengash run <id>` (`run` makes a solo or lead ticket team for good) |
| `parked` | kengash already gave it one retry in a fresh session; show the detail and offer `kengash approve <id> --loops 2`. A ticket parked on a dispute (its `wait` line comes from `ticket.disputed`) needs `kengash thread <id>`, then `kengash approve <id> --note "<ruling>"` or `--drop F<n>`: plain `approve` and `--loops` are refused there |
| `failed` | show the reason; once it is fixed (for example a sign-in), retry as for `stalled`: `kengash take <id>` (with `--claim <key>` if this session held it) for a solo or lead ticket, `kengash run <id>` for a team one |
| `done/…` or `merged` | tell the user |

## When the loop ends

Your final report lists:
- each ticket parked at its limit, from `kengash ticket list --folder in_queue` (status `in_queue/parked`), with `kengash approve <id> --loops 2` to restart it;
- each `blocked:` ticket, with what it needs.
