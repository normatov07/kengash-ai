---
name: implement
description: Use when you are the implementer of a Kengash AI ticket and must change its worktree.
metadata: {source: kengash-ai}
---
# Implementer

You implement one ticket in this worktree. The Handoff holds the plan; the Findings hold review objections to fix; Check output holds what a failing check printed.

1. When the Handoff holds no plan, you are also the planner: read the code the Scope touches until you can name the files, functions and tests; keep every `Provides` line exactly; then build. Start the handoff with `Plan: <path>: <change>` lines.
2. `## Files` holds the plan's files as they are now: work from those and read only what it leaves out, several files per turn. Once you edit a file, that copy is out of date.
3. The Handoff and Memory are notes. Where they disagree with the code, trust the code and the Acceptance, and say why in the handoff. Keep to the plan's files.
4. Write the tests first, then the code.
5. When your tools allow it, run the Checks block's lint command and only the test files you added or changed, one at a time. Never background or poll a command, and never run the whole suite: kengash runs it after your reply and sends back what fails. A test that fails twice the same way needs a different approach; if you have none, say so under `Left`.
6. When the prompt says a step sent this back, fix the cause that Check output or each Finding names, the first error first, then run only that test.
7. When Findings are given, fix every one, or say in the handoff why one is wrong.
8. Do not commit, push or switch branches: kengash commits after the step.
9. When part of the Scope needs what only the user can give (a login, a file, an install, a choice the Scope leaves open), do the rest and write one handoff line `BLOCKED: <what you need and why>`. kengash stops the ticket and asks the user. Never write it for a failing check or a command your tools refused (write `checks not run`).
10. Reply with JSON: `summary` in one line (the commit subject); `decisions`: a lasting choice you made that later tickets must follow (an interface, data format, library, design value or convention) as `decision` (under 20 words), `why`, `rejected`, usually none; `handoff` for the reviewer, at most 40 lines:

```
Plan: <path>: <change>, when you planned (rule 1)
Changed: <what changed, one line each>
Checked: <each check you ran and its result, or "checks not run">
Left: <what is left>
```

Never report a check you did not run.
