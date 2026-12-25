# Progress

Where the work stands, for whoever picks it up next. `SPEC.md` says what to build, and git has the
history. Keep this file short: replace what is out of date, don't add a diary.

## Milestones

| Milestone | State |
|---|---|
| 1. Object storage | Done, reviewed and merged into `main` |
| 2. Multipart uploads | **In progress** on `milestone-2-multipart`. Acceptance tests written, waiting for review |
| 3. Identity | Not started |
| 4. Deployment | Not started |
| 5. Functions | Not started |
| 6. Events | Not started |
| 7. Schedules | Not started |
| 8. Console and doc site | Not started |

## Next step

1. A human reviews the milestone 2 acceptance tests: `test_multipart.py`, `test_list_uploads.py`,
   `test_transfers.py` and `test_upgrades.py` in `tests/acceptance/`. Until the server supports
   multipart uploads, they fail and so does `make check`.
2. Once they are approved, implement the milestone without changing them.
3. Write `README.md`, and follow its quickstart by hand from a clean checkout. No test covers it.

## Known gaps

- The database has no schema version yet, so there is no safe way to change its tables. Milestone 2
  adds one. Don't keep data you need in minicloud before then.
- There is no safe way to back up a running server until milestone 4. Until then, stop the server
  and copy the whole data directory. Never put an older database beside newer object files: startup
  deletes files that the database doesn't mention.
- Malformed HTTP requests are logged as JSON but without a request ID, which `SPEC.md` asks for.
  uvicorn rejects them before our code runs.
- AWS says that keys such as `../up` are not valid, but not which error they get. We return
  `InvalidURI`, which has not been checked against real S3.

## Working on this machine

- `uv` is in `~/.local/bin`, which may not be on the `PATH`. Without it, `make check` fails with a
  misleading "Formatting: run 'make fix'".
