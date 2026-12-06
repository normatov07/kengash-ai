# Working a `→session` ticket yourself

You do the step in this session, one ticket at a time.

1. Run `kengash take <id>` (bare `kengash take` takes the first `next` offers). It prints a brief: the role skill, the worktree, the files, the reply shape, a claim key, and any open review findings. With no free slot it refuses (`no free <provider> slot; run: kengash wait`): run `kengash wait`, then take again.
2. Load the role skill the brief names: `kengash skills show --role <skill> -p <slug>`, and follow it.
3. Edit only inside the worktree the brief prints; run no `git commit`, `merge` or `checkout`, because kengash does those.
4. Write the reply JSON to the file the brief names (`.kengash/reply.json` in the worktree, never committed). Give a `replies` entry to every open finding in the brief.
5. Run `kengash done <id> --claim <key>` (no redirect; it reads and removes that file), also when a check command was denied or you could not run the checks: the background job runs them and hands back what fails. It prints `<id> submitted; run: kengash wait` at once; checks, the commit and the next step run in the background.
6. Run `kengash wait`. A ticket sent back arrives as `<id> session loop n/max: …; take it: kengash take <id>`, naming why (`checks failed: …`, a refused commit, or `sent back by review_code`):
   - fix: `kengash take <id> --claim <key>` reprints the brief with the failure and open findings; fix them and run `done` again (steps 4 and 5);
   - the next step is another session step: `kengash take <id>`;
   - after a merge, the next ticket is new: go back to step 1 for it.

If you must stop, `kengash release <id> --claim <key>` hands the ticket back. `--take-over` steals a ticket another live session holds: use it only when the user says so.
