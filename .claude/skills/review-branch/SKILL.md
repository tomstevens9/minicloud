---
name: review-branch
description: Review a minicloud branch against this project's own rules - SPEC.md, the current milestone, the acceptance-test contract, AWS compatibility, durability and component boundaries. Use whenever someone asks to review a branch, PR, milestone or set of acceptance tests in this repository, or asks whether one is ready to merge. Reports findings only and never fixes them. For general bug hunting unrelated to the project's rules, use /code-review.
argument-hint: "[branch, defaults to the current one]"
---

# Review a branch

Find where the branch breaks this project's promises, and report it to the person who decides
whether to merge. `CLAUDE.md` and `SPEC.md` define those promises. This file says how to check
them, and doesn't repeat them, so read both first.

**Report only.** Don't edit, commit, push or post comments, even for a one-line fix. A reviewer who
changes the code ends up reviewing their own work. Say what is wrong and stop there. If asked to
fix something, finish the report first and treat the fix as a separate task.

## 1. Set up

- The target is the branch named in the arguments, or the current one. Compare it with where it
  left `origin/main`: `git diff origin/main...BRANCH`. Fetch first, so that neither is out of date.
  Don't use the local `main`, which isn't updated when a pull request is merged.
- Leave the user's checkout as it is. If the branch isn't checked out, or there are uncommitted
  changes, work in a temporary `git worktree` outside the repository and remove it afterwards.
  Mention uncommitted changes, since they aren't part of the review.
- Read the commits in order as well as the final diff. A test that was approved and later changed
  looks new in the diff, and only the history shows the change.
- Judge the branch by the rules on `origin/main`. If the branch edits `CLAUDE.md`, `SPEC.md`, the
  `Makefile` or tool settings, those edits are themselves under review.

Run `make check` early (after `make setup` in a new worktree), and quote any failure. If it can't
run, say so. Passing is the minimum, not evidence that the branch is right.

If the branch only adds acceptance tests, go to "Reviewing acceptance tests" and skip step 3.

## 2. Check what needs a human decision

The project reserves some choices for a person, and a reviewer can't tell from the code whether
they agreed. List each one with its commit, and let the user confirm it. These aren't defects.

- **Changed acceptance tests.** Any edit, deletion, skip or loosened assertion in
  `tests/acceptance/` after the commit that introduced the test:
  `git log --reverse -p origin/main..BRANCH -- tests/acceptance`. Include `conftest.py`, where one change
  can weaken every test. Say what the test no longer proves, and whether AWS's documentation
  supports the change.
- **Silenced checks.** New `noqa`, `type: ignore`, ignored rules or relaxed settings, including in
  `pyproject.toml`.
- **New runtime dependencies**, and anything beyond the current milestone.
- **Edits to `SPEC.md`**: wider or narrower scope, new "Differences from AWS", or decisions made.
  A new "difference" can be a bug that was written down instead of fixed.

If a commit message or `SPEC.md` records the decision, quote it. The user can then confirm it at a
glance.

## 3. Review the implementation

Read every changed file in `src/` in full, not only the changed lines. Then try to break each
promise below. Each question names a way that code like this tends to fail while its tests pass.

**Milestone.** Take each bullet and each part of "Done when" in the current milestone. Which code
does it, and which test would fail if it didn't? A missing test is a finding.

**AWS behaviour.** For each operation, compare the error code, status, headers, defaults, limits
and edge cases with AWS's documentation. Don't rely on memory, because a plausible wrong answer is
the likeliest mistake here for both author and reviewer. If the site can't be reached, botocore's
service model holds AWS's API reference text:
`.venv/lib/python*/site-packages/botocore/data/s3/*/service-2.json.gz`. It lacks the user guide and
most error codes. The rule against botocore covers `src/`, not reviewing. A deliberate difference
belongs in "Differences from AWS"; an unlisted one is a finding.

**Durability.** Follow a write from the first byte to the response. For each step, ask what is left
if the process is killed, the task is cancelled (as at shutdown), the disk is full or the call
raises, just before or just after it.
- Is anything acknowledged before it has been flushed and committed?
- Can cleanup delete data that a committed row already refers to? Look closely at work in threads,
  which continues after the task waiting for it is cancelled.
- Can an overwrite lose the old object without storing the new one?

**Hostile input.** Every byte of a request is untrusted, including before authentication. Look for
input that causes a 500 rather than an AWS error, memory use that grows with the request, names
that reach the filesystem, and secrets, signatures or object contents in logs or tracebacks.

**Authentication.** Is every request authenticated, then authorised, before any component is
called? Is the resource passed to identity the one that will be acted on? A check that always
passes today becomes a hole when the identity milestone arrives.

**Unsupported requests.** Send a parameter, header or XML element the server doesn't know. It must
be refused, not ignored.

**Boundaries.** Does a component import another's internal modules, or read its tables or files?
Does `src/` import a package the rules forbid?

**Tests.** Would each new test fail without the code it covers? Do any use mocks, or client settings
that hide a server bug? Settings that create the bad request being tested are fine.

## Reviewing acceptance tests

Use this when the branch adds or changes acceptance tests. Implementation is judged by them, so a
wrong test costs more than a wrong line of code.

- Map every bullet and "Done when" item of the milestone to a test. List the gaps.
- Check each expected value against AWS's documentation, not against what the server returns.
- Look for tests that pass for the wrong reason: a broad `raises`, an assertion that can't fail, or
  a "changes nothing" test that never checks the state afterwards.
- Look for tests that demand more than AWS promises, such as exact message text.

## 4. Prove each finding

Try to disprove each suspicion before reporting it. Look for code elsewhere that already handles
it, and for a decision in `SPEC.md` that allows it.

Then reproduce it if you can. Start a real server on a temporary data directory, as
`tests/acceptance/conftest.py` does, and use `boto3`, a raw signed request or a short script. Keep
scripts outside the repository and stop any server you started. For a
fault you can't cause, such as a disk error, simulate it from outside the code and say that you did.
If you can't reproduce it, give the exact sequence of events and mark it "by reading". If the attempt
shows that it can't happen, drop it: convincing races often turn out to be impossible.

Leave out style preferences, anything `make check` enforces, and problems the branch didn't cause.
A few findings that hold up are worth more than a long list the user has to sift.

## 5. Report

Reply in this form, leaving out empty sections:

```markdown
## Review of BRANCH (N commits, SHORT_SHA)

**Verdict:** Ready | Ready once the decisions are confirmed | Not ready: the main reason in a sentence
**`make check`:** the result

### Needs your decision
1. What changed, in which commit, and what confirming it means.

### Findings
#### 1. [Blocker | Should fix | Minor] The problem in one sentence
`path/file.py:123` · reproduced | simulated | by reading
What triggers it, what happens, and what should happen, with the SPEC.md rule or AWS link.

### Couldn't verify
- What wasn't checked, and why.

### Checked
One or two lines on what was examined and held up.
```

- **Blocker:** data lost, corrupted or exposed in normal use or by a crash, a way past
  authentication, a "Done when" item that isn't met, or a failing `make check`.
- **Should fix:** wrong behaviour that a normal client could meet, a broken project rule, or data
  loss that needs a rarer fault, such as a disk error.
- **Minor:** wrong behaviour that needs unusual input and does little harm.

"Not ready" means there is at least one Blocker or Should fix. Describe the correct behaviour, but
don't write the patch.

