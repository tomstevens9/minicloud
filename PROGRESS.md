# Progress

Where the work stands, for whoever picks it up next. `SPEC.md` says what to build, and git has the
history. Keep this file short: replace what is out of date, don't add a diary.

## Milestones

| Milestone | State |
|---|---|
| 1. Object storage | Done, reviewed and merged into `main` |
| 2. Multipart uploads | Done, reviewed and merged into `main` |
| 3. Identity | Done, reviewed and merged into `main` |
| 4. Deployment | **In progress** on `milestone-4-deployment`. Acceptance tests written, waiting for human review |
| 5. Functions | Not started |
| 6. Events | Not started |
| 7. Schedules | Not started |
| 8. Console and doc site | Not started |

## Next step

1. A human reviews the acceptance tests for milestone 4: `test_health.py`, `test_full_disk.py`,
   `test_backup.py`, `test_installation.py`, and the new options in `conftest.py`. The server doesn't
   accept those options yet, so every acceptance test fails until they are added.
2. Implement the milestone: the management port, the free space limit, backup and restore, then the
   systemd unit and `docs/operations.md`.

## Known gaps

- There is no safe way to back up a running server until milestone 4. Until then, stop the server
  and copy the whole data directory. Never put an older database beside newer object files: startup
  deletes files that the database doesn't mention.
- Completing the same multipart upload twice returns `NoSuchUpload` the second time, as AWS documents.
  If `boto3` retries after losing the first response, it reports a failure although the object
  exists. This has not been checked against real S3.
- Malformed HTTP requests are logged as JSON but without a request ID, which `SPEC.md` asks for.
  uvicorn rejects them before our code runs.
- AWS says that keys such as `../up` are not valid, but not which error they get. We return
  `InvalidURI`, which has not been checked against real S3.
- Some IAM error codes have not been checked against real AWS. See "Decisions made" in `SPEC.md`.
- A role's policies are stored and checked, but nothing uses them until milestone 5.

## Working on this machine

- The tests in `test_installation.py` need Podman and the internet.
- `uv` is in `~/.local/bin`, which may not be on the `PATH`. Without it, `make check` fails with a
  misleading "Formatting: run 'make fix'".
- `/tmp` is a small RAM disk with a quota, so the 1 GB transfer test can fail with "Disk quota
  exceeded". Run the tests with `TMPDIR` set to a directory on the real disk, such as in `/var/tmp`.
