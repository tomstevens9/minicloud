# Progress

Where the work stands, for whoever picks it up next. `SPEC.md` says what to build, and git has the
history. Keep this file short: replace what is out of date, don't add a diary.

## Milestones

| Milestone | State |
|---|---|
| 1. Object storage | Done, reviewed and merged into `main` |
| 2. Multipart uploads | **Next.** Not started |
| 3. Identity | Not started |
| 4. Functions | Not started |
| 5. Events | Not started |

## Next step

1. On a new branch, change the current milestone in `CLAUDE.md` to 2.
2. Write the acceptance tests for milestone 2, checking expected behaviour against AWS's documentation.
3. Stop for a human to review them before writing any server code.

## Known gaps

- Malformed HTTP requests are logged as JSON but without a request ID, which `SPEC.md` asks for.
  uvicorn rejects them before our code runs.
- AWS says that keys such as `../up` are not valid, but not which error they get. We return
  `InvalidURI`, which has not been checked against real S3.

## Working on this machine

- `uv` is in `~/.local/bin`, which may not be on the `PATH`. Without it, `make check` fails with a
  misleading "Formatting: run 'make fix'".
