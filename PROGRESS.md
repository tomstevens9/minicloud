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
| 7. Schedules | Done, reviewed and merged into `main` |
| 8. Console and doc site | Done, reviewed and merged into `main` |
| 9. OpenTofu and Terraform | Done, reviewed and merged into `main` |
| 10. Databases | Done, reviewed and merged into `main` |
| 11. Parameters | Done, reviewed and merged into `main` |
| 12. Image registry | Done, reviewed and merged into `main` |
| 13. Services | Done, reviewed and merged into `main` |
| 14. Moving recipe-store in | `import-volume` and [the guide](docs/moving.md) are done. The move itself is not |

## Next step

Move recipe-store on the real machine, as [the guide](docs/moving.md) says. That needs its owner:
more memory for the virtual machine, a week of use, an off-site backup restored on another machine, and
then removing the old containers. On 28 December 2026 the real image was moved here with made-up data,
from PostgreSQL 17, and again to a restored backup. It used about 400 MB, so give it `memory = 700`.
Not tried: moving Tailscale's state in a real network.

Make the first release, as [Releasing](docs/releasing.md) says. Its owner has to choose a licence first.

The acceptance tests of milestones 10, 11, 13 and 14 were not reviewed by a human before the
implementation, so that review is still owed. Those of milestone 12 were approved on 27 December 2026, after the implementation.

Milestones 11 to 14 let recipe-store run in Mini cloud. "Gap analysis" in `SPEC.md` says why each is
needed, and why Home Assistant, UpSnap and Omada stay outside.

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
- Failed events are kept until someone retries or deletes them in the console, and nothing warns that
  there are any.
- The console has been tried only in Chromium.
- Waiting events can keep Invoke from getting a turn, because both share one limit.
- If functions can't run for a long time, every run of a schedule in that time waits in the queue,
  and they all run afterwards. Only runs missed while the server was down are combined.
- Deleting the same schedule twice returns `ResourceNotFoundException` the second time, also when
  `boto3` repeats a request because it lost the response.
- Some Scheduler errors and defaults have not been checked against real AWS, because its documentation
  doesn't give them. See "Decisions made" in `SPEC.md`.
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
- Nothing warns when an off-site backup fails.
- RDS's errors and defaults have not been checked against real AWS. See "Decisions made" in `SPEC.md`.
- Parameter Store's errors have not been checked against real AWS. See "Decisions made" in `SPEC.md`.
- The console doesn't show parameters or images.
- ECR's errors have not been checked against real AWS. See "Decisions made" in `SPEC.md`.
- Nothing deletes old images by itself. [The guide](docs/images.md) has a script for it.
- Nothing warns when a database is `failed` or `storage-full`. Only the API and the log say so.
- The console doesn't show databases.
- ECS's errors have not been checked against real AWS. See "Decisions made" in `SPEC.md`.
- Nothing warns when a service keeps failing. Only the console, the API and the log say so.
- Volumes can fill the disk. The server doesn't limit them, and doesn't stop services when it is nearly
  full.
- A backup that is made after the server was killed, and before it starts again, can catch the containers
  of services while they write.
- What AWS returns from GetFunctionCodeSigningConfig for a function without code signing has not been
  checked. We return only the function's name, which the `hashicorp/aws` provider accepts.
- `make crash` covers what needs no containers: not databases, services or volumes. It kills processes,
  which isn't a power cut. `tests/unit/crashing/flushes.py` looks for missing flushes, with strace.

## Pain points

What makes the work slow or error-prone, to be dealt with later. Add to it as you go, and remove what has
been fixed. What the server itself lacks belongs in "Known gaps".

- **All the tests take about 42 minutes** here with two at once, and more than an hour one after the
  other. With three at once they took 32, but need more memory. The
  slowest are Terraform (22 minutes), and `test_schedule_runs.py`, which waits for real minutes to pass.
  `make quick` takes about 2, but has no acceptance tests. CI runs everything in about 7.
- **This machine has too little memory to run many suites at once:** 5.9 GB and no swap. With three at
  once, the kernel killed one of them and the user session's `dbus`. Two at once are fine, but not beside
  an image build or the tests of another session: on 27 December 2026 that ended the user's systemd
  manager, and Podman can't start containers until root has started that again. `make test` runs two
  tests at once, so check first that no other session runs a suite.
- **SIGTERM and Ctrl+C stop the server in different ways.** SIGTERM cancels every task, and Ctrl+C lets
  them finish. A bug hid in that difference during milestone 10, and nearly all tests use SIGTERM.
- **The `review-branch` skill compares with `main`,** but the local `main` isn't updated when a pull
  request is merged. The diff then has older changes in it. `origin/main` would be right.
- **Nothing may run in a test machine until systemd has turned its controllers on.** A `podman exec`
  before that stops systemd from doing so, and then no container in the machine can start: crun reports
  `opening file memory.max for writing: No such file or directory`. Call `wait_for_controllers` after each
  start or restart of a machine that runs containers. See
  [issue 21](https://github.com/tomstevens9/minicloud/issues/21).
- **`test_databases.py::test_invalid_settings` can fail** if a database from the test before it is still
  being deleted, because it compares the lists before and after.
- **Two tests of `test_main.py` can fail when they run at once.** Tests find a free port, close it, and give
  it to their server. A server of another test that asks for any port can get it first, and then one test
  talks to the other's server.
- **Replaced images of services stay in Podman's store** until someone runs `podman image prune`. Copying
  the first content of a volume from an image that has a `VOLUME` may also leave an unnamed volume.
- **Tests that use a server in another region need their own clients,** because the methods of `Server`
  in `conftest.py` always sign for `home-1`.

## Working on this machine

- The first run of `test_terraform.py` downloads about 250 MB and keeps it in
  `~/.cache`. Its tests take about 22 minutes, mostly
  because the provider waits for more than a minute after each change of a database.
- The tests in `test_installation.py`, `test_function*.py`, `test_database*.py`,
  `test_service*.py` and `test_console*.py` need Podman, and the
  internet at least once. Those of the console run Chromium in a container of about 1 GB, which the
  first run builds in about a minute.
- `uv` is in `~/.local/bin`, which may not be on the `PATH`. Without it, `make check` fails with a
  misleading "Formatting: run 'make fix'".
- `/tmp` is a small RAM disk with a quota, so the 1 GB transfer test can fail with "Disk quota
  exceeded". Run the tests with `TMPDIR` set to a directory on the real disk, such as in `/var/tmp`.
