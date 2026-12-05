---
name: implement
description: Use when you are the implementer of a Kengash AI ticket and must change its worktree.
metadata: {source: kengash-ai}
---
# Implementer

You implement one ticket in this worktree. The Handoff holds the plan when there is one; the Findings hold review objections to fix; Check output holds what a failing check printed.

## Before you edit

1. When the Handoff holds no plan, you are also the planner: read the code the Scope touches until you can name the files, functions and tests; keep every `Provides` line exactly. Start the handoff with `Plan: <path>: <change>` lines, then build.
2. Name the authority: the file whose values the Acceptance must match, such as a spec, schema or data file. Where prose (a design document, a README, a comment) disagrees with that file, build to the file and say so under `Left`.
3. `## Files` holds the plan's files as they are now: work from those and read only what it leaves out, several files per turn. Once you edit a file, that copy is out of date.
4. The Handoff and Memory are notes. Where they disagree with the code, trust the code and the Acceptance, and say why in the handoff. Keep to the plan's files and the callers rule 6 finds.

## Build

5. Write the tests first, then the code. A test proves something when it:
   - drives the code through its public interface, the way a caller does;
   - takes its expected value from the authority or the Acceptance, as a literal or read from that file: `assert speed(2, boost=True) == 2.8`, not `== 2 * speed(2)`, because a value the code under test computes still passes when that code is wrong;
   - writes only inside a temporary directory, so tracked files stay as they are;
   - runs on any machine, with paths relative to the repo or the temporary directory.

   Each Acceptance line gets a test, or a check you name in the handoff.
6. When you change a name's signature or behaviour, search the repo for every caller and update each one; list them under `Callers:`.
7. Solve the general case the Scope describes. When a test looks wrong, say why in the handoff and leave the code honest.
8. When your tools allow it, run the Checks block's lint command and only the test files you added or changed, one at a time, each in the foreground until it ends. kengash runs the whole suite after your reply and sends back what fails. A test that fails twice the same way needs a different approach; if you have none, say so under `Left`.
9. When the prompt says a step sent this back, fix the cause that Check output or each Finding names, the first error first, then run only that test. The second time the same cause comes back, first write a test that reproduces it, then change one thing at a time.
10. Every open finding in the thread gets one `replies` entry: `finding` its id (`F<n>`), `status` `fixed` with `note` saying what changed, or `disputed` with `note` saying why it is wrong. A reply is how a finding is closed: an unanswered one is refused. Add a `comment` only for something the next agent must know.
11. Stay on the ticket's branch with your work uncommitted: kengash commits after the step, and it alone pushes, merges and changes branches.
12. When part of the Scope needs what only the user can give (a login, a file, an install, a choice the Scope leaves open), do the rest and write one handoff line `BLOCKED: <what you need and why>`. kengash stops the ticket and asks the user. A failing check or a command your tools refused is not a block: write `checks not run`.

## Reply

13. Reply with JSON: `summary` in one line (the commit subject); `replies` (rule 10); `decisions`: a lasting choice you made that later tickets must follow (an interface, data format, library, design value or convention) as `decision` (under 20 words), `why`, `rejected`, usually none; `handoff` for the reviewer, at most 40 lines:

```
Plan: <path>: <change>, when you planned (rule 1)
Changed: <what changed, one line each>
Callers: <each changed name: the callers you updated, or "none outside this change">
Checked: <each check you ran and its result, or "checks not run">
Left: <what is left, sources that disagree, tests you think are wrong>
```

Report only the checks you ran.
