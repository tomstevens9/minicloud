# Progress

Where the work stands, for whoever picks it up next. `SPEC.md` says what to build, and git has the
history. Keep this file short: replace what is out of date, don't add a diary.

## Milestones

| Milestone | State |
|---|---|
| 1. Object storage | Done, reviewed and merged into `main` |
| 2. Multipart uploads | Done, reviewed and merged into `main` |
| 3. Identity | Done, reviewed and merged into `main` |
| 4. Deployment | Done on `milestone-4-deployment`, waiting for review and merge |
| 5. Functions | **Next.** Not started |
| 6. Events | Not started |
| 7. Schedules | Not started |
| 8. Console and doc site | Not started |

## Next step

1. Review `milestone-4-deployment` with the `review-branch` skill, and merge it.
2. On a new branch, change the current milestone in `CLAUDE.md` to 5.
3. Decide between Docker and rootless Podman. See "Decisions still open" in `SPEC.md`. The service
   has `NoNewPrivileges`, which may stop rootless Podman from working inside it.
4. Write the acceptance tests for milestone 5, and stop for a human to review them.

## Known gaps

- The health check doesn't notice a disk that can be read but not written. systemd doesn't use it
  either: it restarts the server only when it exits.
- The free space limit applies to uploads. IAM requests and new buckets are still accepted, because
  they need so little.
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
