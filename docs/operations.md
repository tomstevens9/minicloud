# Operating Mini cloud

How to run Mini cloud as a service on a Linux machine with systemd, and look after it. To try it out without installing anything, follow the quickstart in the [README](../README.md) instead.

Run all commands as root.

## Installing

You need `curl`, and a copy of this repository in `/opt/minicloud`, owned by root. For example, use `git clone` or copy the files there.

Install [uv](https://docs.astral.sh/uv/), and use it to install Python and the server's dependencies where the service can read them:

```bash
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
cd /opt/minicloud
UV_PYTHON_INSTALL_DIR=/opt/minicloud-python uv sync --locked --no-dev --managed-python --compile-bytecode
UV_PYTHON_INSTALL_DIR=/opt/minicloud-python uv run --locked --isolated --only-group docs --managed-python mkdocs build --strict
```

The last command builds the doc site, which is this guide and the other documents as web pages, in `/opt/minicloud/site`.

Create the user that the server runs as:

```bash
useradd --system --home-dir /var/lib/minicloud --shell /usr/sbin/nologin minicloud
```

Create the settings, with a random secret for the admin. Only root can read them:

```bash
mkdir -p /etc/minicloud
(umask 077; cat > /etc/minicloud/minicloud.env <<END
MINICLOUD_ADMIN_ACCESS_KEY_ID=admin
MINICLOUD_ADMIN_SECRET_ACCESS_KEY=$(head -c 32 /dev/urandom | sha256sum | cut -c 1-64)
END
)
```

Start the service now and whenever the machine boots:

```bash
cp /opt/minicloud/deploy/minicloud.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now minicloud
```

After a moment, `curl http://127.0.0.1:9001/health` prints `ok`. The server is at `http://127.0.0.1:9000`, and the admin's key and secret are in `/etc/minicloud/minicloud.env`. Create a user with fewer permissions for each program that uses it, as the [README](../README.md#users-and-permissions) shows.

## Running functions

This is optional. Without it, everything but invoking functions works. It needs systemd 254 or later, which `systemctl --version` shows.

Install [Podman](https://podman.io/docs/installation), which runs each function in a container of its own. You need version 5 or later, which `podman --version` shows. Older ones, such as the one in Ubuntu 24.04, are untested. On Debian or Ubuntu:

```bash
apt-get update
apt-get install -y --no-install-recommends podman uidmap passt tzdata
```

`tzdata` has the time zones that [schedules](../README.md#schedules) can use. Without it, they can only be in UTC.

Give the `minicloud` user a range of user IDs that nothing else on the machine has. Containers run as those, not as `minicloud`. This adds a line to `/etc/subuid` and `/etc/subgid`, unless there is one already:

```bash
bash /opt/minicloud/deploy/add-user-ids.sh
```

Build the image that functions run in. This downloads Python and `boto3`, and takes about a minute:

```bash
runuser -u minicloud -- env HOME=/var/lib/minicloud-containers XDG_RUNTIME_DIR=/run/minicloud TMPDIR=/var/lib/minicloud-containers /opt/minicloud/.venv/bin/python -m minicloud build-runtime
```

The service must be running, because it owns those directories. It doesn't need a restart. The [README](../README.md#functions) shows how to deploy a function.

To get security updates for Python later, run the last command again with `--update` at the end. This also removes the image that it replaces, or does so the next time if a function is still using it.

Up to 10 functions run at once. If their `MemorySize` together could be more than the machine has to spare, set a lower `--max-functions`, as [Configuring](#configuring) shows. Read the [limitations](../README.md#limitations) too before you rely on functions.

### Failed events

When a new object or a schedule triggers a function and the function fails three times, the event is kept until someone deals with it. Once the function works, open "Failed events" in the [console](#using-the-console), and retry the event or delete it. Retrying gives it three new attempts.

This prints each one as a line of JSON, with the function, the name of the schedule if there is one, the event, the error and the end of the function's log. It works whether or not the server is running:

```
cd /
runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud failed-events --data-dir /var/lib/minicloud
```

The log is whatever the function wrote, so treat it as confidential.

## Using the console

The console is at `http://127.0.0.1:9001/console/`, and the doc site at `http://127.0.0.1:9001/docs/`. The [README](../README.md#console) says what the console can do, and which permissions it needs.

Both can only be opened on the machine itself. To use them from another one, forward the port through SSH, and open the same addresses there while this runs:

```
ssh -N -L 9001:127.0.0.1:9001 YOU@THE-MACHINE
```

Restarting the server signs everyone out of the console.

## Configuring

The [README](../README.md#settings) lists all the settings. Change them in `/etc/minicloud/minicloud.env`:

- Set those that start with `MINICLOUD_` directly, one on each line.
- Put command line options in `MINICLOUD_OPTIONS`, such as `MINICLOUD_OPTIONS=--port 9100 --min-free-mib 5000`.

Then run `systemctl restart minicloud`. Requests and invocations that are running get about 5 seconds to finish. Functions that are running for an event are stopped, and run again after the restart.

Neither port is safe to expose to the internet. Traffic isn't encrypted, including what you type to sign in to the console, and the health check and the doc site answer anyone.

### Free disk space

Uploads of objects that would leave less than `--min-free-mib` free (1,024 MiB by default) get a 507 `InsufficientStorage` error. Reading, listing and deleting still work, and the health check still says `ok`. To make space, delete objects or [abort abandoned uploads](../README.md#cleaning-up-abandoned-uploads).

### Health check

`GET /health` on the management port returns 200 and `ok`, or 503 and `unavailable` if the server can't use its databases. The reason is in the log. systemd restarts the server if it exits, but doesn't use the health check.

## Upgrading

A newer server upgrades the data when it starts, and older servers refuse it from then on. The only way back is a backup.

1. [Make a backup](#backing-up) with the version that is running now. Milestone 3 and earlier can't do this: run `systemctl stop minicloud`, and copy the whole of `/var/lib/minicloud` instead.
2. Replace the files in `/opt/minicloud` with the new version. Keep `.venv`.
3. Run the last two commands of the first step in [Installing](#installing), which start with `UV_PYTHON_INSTALL_DIR`, from `/opt/minicloud`.
4. If you [run functions](#running-functions), run the command there that builds the image. It does nothing if the image is still the right one.
5. Copy the service file again, and run `systemctl daemon-reload` and `systemctl restart minicloud`.
6. Check that `curl http://127.0.0.1:9001/health` prints `ok`.

To go back, install the old version in the same way, and [restore](#restoring) the backup. Anything written since the backup is lost.

## Backing up

Create a directory for backups, once:

```bash
install -d -o minicloud -g minicloud -m 700 /var/backups/minicloud
```

This makes a backup while the server keeps running:

```bash
cd /
runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud backup --data-dir /var/lib/minicloud "/var/backups/minicloud/$(date +%Y-%m-%d-%H%M%S).tar"
```

- **A backup contains secret keys**, as well as all the objects, functions with their environment variables and recent logs, schedules, and events that are waiting or have failed. After restoring, waiting events are delivered, so functions may run again for objects that they had already dealt with. Schedules make up for the time since the backup with one run each, and any that were deleted since then are back. Only its owner can read it. Keep it that way for any copies, and encrypt those that leave the machine.
- **Copy backups to another machine.** One on the same disk doesn't help when the disk fails.
- **Back up `/etc/minicloud/minicloud.env` too.** It has the admin's secret, which isn't in the data.
- Every backup is complete, so it takes as much space as the objects do. Old ones are not removed for you.
- A backup on the same disk as the data is refused if it would leave less than 1,024 MiB free, so that the server can keep working. If you change `--min-free-mib` for the server, add the same option to this command.
- Objects and functions' code deleted during a backup take up space until it finishes.
- The image that functions run in isn't included. On a new machine, follow [Running functions](#running-functions).
- The file appears under its name only once it is complete. If the command is killed, it can leave a hidden directory next to it, which you can remove.

**Don't copy `/var/lib/minicloud` while the server is running.** The database and the object files may not match, and nothing tells you so. A copy made while the server is stopped is safe if it has everything.

## Restoring

Restoring only writes to an empty directory, so this restores to a new one, and then puts it in place of the current data. It uses the newest backup. To use another, change the second line:

```bash
(
backup=$(ls /var/backups/minicloud/*.tar | tail -n 1)
set -e
cd /
install -d -o minicloud -g minicloud -m 700 /var/lib/minicloud.restored
runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud restore --data-dir /var/lib/minicloud.restored "$backup"
systemctl stop minicloud
if [ -e /var/lib/minicloud ]; then mv /var/lib/minicloud "/var/lib/minicloud.before-$(date +%Y-%m-%d-%H%M%S)"; fi
mv /var/lib/minicloud.restored /var/lib/minicloud
systemctl start minicloud
)
```

The server keeps running until the backup has been restored. If the backup is damaged, or there isn't one, the commands stop there, and the service and its data are left as they were. Anything written since the backup was made is only in `/var/lib/minicloud.before-…`. Check that everything you need is there before you remove that directory.

If restoring is interrupted, remove `/var/lib/minicloud.restored` and start again. The server refuses to start on data that was only partly restored.

**Never put an older database beside newer object files.** When the server starts, it deletes every object file that the database doesn't mention, so newer objects would be lost. Always restore a whole backup.

On a new machine, follow [Installing](#installing) first. Then put the backup in `/var/backups/minicloud`, readable by the `minicloud` user, and your old settings in `/etc/minicloud/minicloud.env`.

## Finding problems

`systemctl status minicloud` says whether the server is running, and `journalctl -u minicloud` shows its log. To follow it as it happens:

```bash
journalctl -u minicloud -f -o cat
```

Each request is one line of JSON. The most useful fields are:

| Field | Meaning |
|---|---|
| `request_id` | The same ID that the client got. `boto3` has it in `ResponseMetadata.RequestId`, including on errors |
| `status` | The HTTP status |
| `error` | The AWS error code, if the request was refused |
| `refused` | The permission that someone was missing in the console |
| `exception` | What went wrong inside the server. This is a bug, or a problem with the disk |
| `disconnected` | The client went away before the response was finished |
| `milliseconds` | How long the request took |

A line with `schedule` and `exception` means that the next run of that schedule couldn't be worked out, most likely because its time zone is gone. The server tries again every minute.

Each attempt to deliver an event to a function has a line too, with `event`, `function`, `attempt` and `result`. The result is `succeeded`, `retrying` if there will be another attempt, `failed` if that was the last, or `postponed` if this machine couldn't run the function. The reason for the last is its `exception`, and it doesn't count as an attempt. The line is written once the queue has stored the result. If it can't, for example because the disk is full, there are lines with only `event` and `exception` until it can. The function doesn't run again in the meantime, unless the server is restarted.

To find the lines about one request, or all failures inside the server:

```bash
journalctl -u minicloud -o cat | grep THE_REQUEST_ID
journalctl -u minicloud -o cat | grep '"exception"'
```

| Problem | What to do |
|---|---|
| `another server is already using` | Stop the other one. Only one server can use a data directory |
| `was written by a newer version` | Install that version, or restore a backup made by this one |
| `restoring to … was interrupted` | Empty the directory, and restore again |
| `/docs/` says that there is no doc site | Run the last command of the first step in [Installing](#installing) |
| The console says that a request came from another site | Open it at the address that the server sees. A proxy in between must pass on the `Host` header unchanged |
| `can't listen on port` | Another program has the port. Stop it, or [change the port](#configuring) |
| `InsufficientStorage` | [Free some disk space](#free-disk-space) |
| `RequestTimeTooSkewed` | The clocks of the client and the server differ by more than 15 minutes |
| The health check says `unavailable` | Look for the last line with an `exception`. Check that the disk isn't full or failing |
| Invoking a function gives a `ServiceException` | The line has the reason as its `exception`. Follow [Running functions](#running-functions) if something is missing |
| Uploads don't trigger a function | Look for lines with its name as `function`, and [failed events](#failed-events) |
| A schedule doesn't run its function | Check its `State` and time zone with `get_schedule`. Look for lines with the function's name as `function`, and [failed events](#failed-events). `AccessDeniedException` means that the schedule's role doesn't allow it |
| Invoking a function gives a `TooManyRequestsException` | As many are running as `--max-functions` allows |
| `Podman ignores the limits` | Copy the service file again. If you changed it, it needs `Delegate=yes` and `DelegateSubgroup=server` |
| `could not remove a file` | Harmless. The server tries again when it next starts |
