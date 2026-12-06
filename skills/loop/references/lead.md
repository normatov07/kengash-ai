# Leading helpers on `→<provider>/<model>` tickets

You start the helpers and work no ticket yourself. A helper is a background subagent; the line's `<model>` is the model it runs on.

1. When your agent has no background subagent tool (Codex and agy: only Claude Code is verified to have one), run `kengash run <id>` for each line instead; the ticket becomes a team ticket. Then go to step 4 of the loop.
2. For each line, up to the lines `next` printed, start one background subagent on the line's model. Its brief is at most 10 lines: the ticket id; `run kengash take <id>`; follow its brief, writing its reply to the file it names; finish with `kengash done <id> --claim <key>`, also when a check command was denied, since kengash runs the checks; if `take` refuses (`no free <provider> slot; run: kengash wait`), reply with that line and stop, since the lead waits and starts you again; reply in at most 10 lines that end with `claim: <key>`.
3. Go on to `kengash wait` without waiting for the helpers: they report to you when done, and `wait` reports the tickets.
4. A send-back arrives from `wait` as `take it: kengash take <id>`. Message the same helper when the model is unchanged and your agent can. Otherwise start a fresh helper with the same brief plus the key from the first helper's reply: it runs `kengash take <id> --claim <key>`, because a bare `take` never takes a ticket a live session holds.
5. A helper that stops without `done` leaves the ticket held: run `kengash release <id> --claim <key>` and start another, or `--take-over` when the user says so.
