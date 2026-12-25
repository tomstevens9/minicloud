# Progress

Where the work stands, for whoever picks it up next. `SPEC.md` says what to build, and git has the
history. Keep this file short: replace what is out of date, don't add a diary.

## Milestones

| Milestone | State |
|---|---|
| 1. Object storage | Done, reviewed and merged into `main` |
| 2. Multipart uploads | Done, reviewed and merged into `main` |
| 3. Identity | Done on `milestone-3-identity`, waiting for review and merge |
| 4. Deployment | **Next.** Not started |
| 5. Functions | Not started |
| 6. Events | Not started |
| 7. Schedules | Not started |
| 8. Console and doc site | Not started |

## Next step

1. Review `milestone-3-identity` with the `review-branch` skill, and merge it.
2. On a new branch, change the current milestone in `CLAUDE.md` to 4.
3. Decide which error an upload gets when the disk is nearly full. See "Decisions still open" in
   `SPEC.md`.
4. Write the acceptance tests for milestone 4, and stop for a human to review them.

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

- `uv` is in `~/.local/bin`, which may not be on the `PATH`. Without it, `make check` fails with a
  misleading "Formatting: run 'make fix'".
- `/tmp` is a small RAM disk with a quota, so the 1 GB transfer test can fail with "Disk quota
  exceeded". Run the tests with `TMPDIR` set to a directory on the real disk, such as in `/var/tmp`.
