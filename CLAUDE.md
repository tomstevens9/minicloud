# Mini cloud

AWS-compatible object storage, identity and functions in Python. `SPEC.md` defines the scope and milestones. Read the current milestone before starting work. `PROGRESS.md` says where the work stands and what comes next. Read it first, and update it when a milestone, the next step or a known gap changes.

**Current milestone: 14, Moving recipe-store in**

## Commands

- `make setup`: install dependencies
- `make check`: formatting, lint, types, dead code, GitHub workflows, shell scripts and all tests
- `make quick`: the same static checks and nearly all unit tests, in about 2 minutes. No acceptance tests
- `make fix`: apply formatting and safe lint fixes
- `make acceptance`: only the tests with real clients
- `make coverage`: which lines of `src` the unit tests run, also in servers that they start. For others, `make coverage TESTS=path/to/tests`. There is no minimum
- `make crash SECONDS=60`: kill servers at random points, and look for lost or inconsistent data. `OPTIONS="--seed SEED"` repeats a search, and `tests/unit/crashing` says how it works
- `uv run pytest path/to/test.py -k name`: one test

While working, run `make quick` and the acceptance tests of what you changed, not all of `make check`: it takes about 45 minutes.

Work is finished only when everything in `make check` passes, here or in CI on the pull request, which runs the same checks and tests in about 7 minutes. Until then, say that it hasn't passed yet. If it can't pass, say so and show the failure.

## Rules

- `tests/acceptance/` is the contract. Once a human has approved a test there, don't edit, skip or weaken it. If one looks wrong, stop and explain why, citing AWS's documentation.
- Acceptance tests use real `boto3` clients against a real running server, and OpenTofu and Terraform with the unmodified provider. No mocks, and no special client settings to work around our bugs.
- Don't use `botocore`, `moto`, LocalStack or similar in `src/`. Sharing code with the client would hide mistakes.
- Check AWS's documentation for API behaviour instead of relying on memory.
- All new work must also be compatible with Terraform and OpenTofu, through the unmodified `hashicorp/aws` provider. `boto3` working isn't enough: the provider sends other parameters and reads back more. See "Requirements for every milestone" in `SPEC.md`.
- Components use each other only through their public interfaces.
- Don't silence a check with `noqa`, `type: ignore` or a config change without asking. Fix the code instead if it can be fixed.
- Every `noqa` names its rule, and has a comment beside it that says why this code can't meet the rule. "Needed here" is not a reason: say what would go wrong. The same goes for `type: ignore`.
- Add what people who run or use the server will notice to "Unreleased" in `CHANGELOG.md`. `docs/releasing.md` says how, and what counts as a breaking change.
- Ask before adding a runtime dependency or going beyond the current milestone.

## Working style

- For anything touching more than one component, propose a short plan first.
- For a bug, write a failing test before the fix.
- After three failed attempts at the same problem, stop and summarise what you've learned.
