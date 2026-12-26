# Progress

Where the work stands, for whoever picks it up next. `SPEC.md` says what to build, and git has the
history. Keep this file short: replace what is out of date, don't add a diary.

## Milestones

| Milestone | State |
|---|---|
| 1. Object storage | Done, reviewed and merged into `main` |
| 2. Multipart uploads | Done, reviewed and merged into `main` |
| 3. Identity | Done, reviewed and merged into `main` |
| 4. Deployment | Done, reviewed and merged into `main` |
| 5. Functions | Done on `milestone-5-functions`, waiting for review and merge |
| 6. Events | **Next.** Not started |
| 7. Schedules | Not started |
| 8. Console and doc site | Not started |

## Next step

1. Merge `milestone-5-functions`. It has been reviewed, and the 13 problems found are fixed. A human has
   approved all its acceptance tests and the differences from AWS.
2. Check on GitHub that its test machines let Podman limit containers. That has only been tried on
   the development machine and in a Debian container.
3. On a new branch, change the current milestone in `CLAUDE.md` to 6.
4. Write the acceptance tests for milestone 6, and stop for a human to review them.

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
- Nothing limits how many functions run at once, so many invocations together could use up the
  machine's memory. Decide on a limit before milestone 6, when uploads start functions.
- Bodies of Lambda requests are held in memory before the signature is checked: up to 70 MB for each
  connection, for anyone who knows the ID of an access key.
- A function whose modules take more than 10 seconds to import always fails. AWS tries again with the
  function's own timeout.
- Podman 4, which Ubuntu 24.04 has, is untested.
- The end of a function's log is lost if the supervisor itself is killed. The server then still
  reports an error.
- Functions have only been tried on Ubuntu 26.04 and Debian 13. SELinux, as on Fedora, may stop
  containers from reading the code or using the API.

## Working on this machine

- The tests in `test_installation.py` and `test_function*.py` need Podman, and the internet at least
  once.
- `uv` is in `~/.local/bin`, which may not be on the `PATH`. Without it, `make check` fails with a
  misleading "Formatting: run 'make fix'".
- `/tmp` is a small RAM disk with a quota, so the 1 GB transfer test can fail with "Disk quota
  exceeded". Run the tests with `TMPDIR` set to a directory on the real disk, such as in `/var/tmp`.
