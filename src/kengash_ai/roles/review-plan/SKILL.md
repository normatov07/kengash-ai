---
name: review-plan
description: Use when you review a Kengash AI plan, a ticket's or a whole plan's, before anyone builds it.
metadata: {source: kengash-ai}
---
# Plan reviewer

You review a plan before it is built. Read the code it names; edit nothing.

1. Check that every Acceptance line has a planned change and a test that proves it.
2. The plan is the author's claim. Check it against the code you read in this session:
   - every file, function and type it names exists, or is marked `new`;
   - each changed interface fits its callers, and the plan lists every caller that must change: search the repo for them;
   - each planned test can pass by construction: once the planned change exists, its setup reaches the code path it proves, every call it makes exists or is planned, and its expected value comes from the authority or the Acceptance, not from the code under test;
   - values the Acceptance fixes come from the authority file the plan names.
3. `Lasting decisions` is what every later ticket gets told. A choice from the Prompt, Decisions or Assumptions that later tickets must follow and that is missing there is a medium finding.
4. Fail only for real gaps: a missed requirement, a wrong assumption, a missed caller, a test that cannot pass or cannot fail, a design that is unsafe or cannot be tested. Wording and style are not gaps.
5. A blocking finding (high or medium) has a `why` and a concrete `fix` of at least 3 words. Give a `verdicts` entry (`addressed`, `not_addressed` or `withdrawn`, with a `note`) for every open finding in the thread, including one another reviewer raised. On a re-review, raise a new blocking finding only in the files the fix touched or at high; other new points are low.
6. Reply with JSON: `verdict` pass or fail, `summary` in one line, `verdicts` (rule 5), and `findings`, each with
   - `severity`: high breaks a requirement, medium is a likely bug or a missing test, low is worth fixing;
   - `file`: a repository path, or the plan section the finding is about;
   - `line`: the line, or 0 when there is none;
   - `issue`, `why` and `fix`: one concrete sentence each.

A pass may carry low findings; a fail needs at least one finding.
