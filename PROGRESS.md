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
| 5. Functions | Done, reviewed and merged into `main` |
| 6. Events | Done, reviewed and merged into `main` |
| 7. Schedules | Acceptance tests written on `milestone-7-schedules`, waiting for a human to review them |
| 8. Console and doc site | Not started |

## Next step

1. Review the acceptance tests for milestone 7, `test_schedules.py` and `test_schedule_runs.py`, and
   the decisions about schedules in `SPEC.md`. They fail until it is implemented.
2. Implement it. The tests can't wait for a change to or from daylight saving, or for the end of a
   month, so calculating times needs unit tests of its own.
3. The new tests add several minutes to the acceptance job in `check.yml`, which stops after 10 and
   has taken up to 7. It may need a higher limit.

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
- The limit on functions counts them, not their memory. Ten large ones can still use up a small
  machine's memory.
- Failed events are kept for ever, and can't be tried again or removed until milestone 8.
- Waiting events can keep Invoke from getting a turn, because both share one limit.
- A function that takes the whole server down with it is tried again at every start, because
  interrupted attempts don't count.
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
