# Operating Mini cloud

How to run Mini cloud as a service on a Linux machine with systemd, and look after it. To try it out without installing anything, follow the quickstart in the [README](../README.md) instead.

Run all commands as root.

## Installing

You need `curl`, and a copy of this repository in `/opt/minicloud`, owned by root. For example, use `git clone` or copy the files there. To install a [release](https://github.com/tomstevens9/minicloud/releases) instead of the newest changes, add `--branch v0.1.0` to `git clone`, with the version that you want.

If the machine is a virtual one, made from Debian 13's cloud image and booting with BIOS, give it a virtual video card. Without one, that image restarts for ever as soon as it boots.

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

This is optional, and [databases](#databases) and [services](#services) need it too. Without it, everything but invoking functions and running databases and services works. It needs systemd 254 or later, which `systemctl --version` shows.

Install [Podman](https://podman.io/docs/installation), which runs functions, databases and services in containers. You need version 5 or later, which `podman --version` shows. Older ones, such as the one in Ubuntu 24.04, are untested. On Debian or Ubuntu:

```bash
apt-get update
apt-get install -y --no-install-recommends podman uidmap passt tzdata
```

`tzdata` has the time zones that [schedules](../README.md#schedules) can use. Without it, they can only be in UTC.

Give the `minicloud` user a range of user IDs that nothing else on the machine has. Containers run as those, not as `minicloud`. This adds a line to `/etc/subuid` and `/etc/subgid`, unless there is one already:

```bash
bash /opt/minicloud/deploy/add-user-ids.sh
```

Build the images that functions and databases run in, and the one that services need besides their own. This downloads Python, `boto3` and PostgreSQL, and takes a few minutes:

```bash
runuser -u minicloud -- env HOME=/var/lib/minicloud-containers XDG_RUNTIME_DIR=/run/user/65535 TMPDIR=/var/lib/minicloud-containers /opt/minicloud/.venv/bin/python -m minicloud build-runtime
```

The service must be running, because it owns those directories. It doesn't need a restart. The [README](../README.md#functions) shows how to deploy a function.

To get security updates for Python and PostgreSQL later, run the last command again with `--update` at the end. This also removes the images that it replaces, or does so the next time if something is still using one.

Up to 10 functions run at once. If their `MemorySize` together could be more than the machine has to spare, set a lower `--max-functions`, as [Configuring](#configuring) shows. Read the [limitations](../README.md#limitations) too before you rely on functions.

### Failed events

When a new object or a schedule triggers a function and the function fails three times, the event is kept until someone deals with it. Once the function works, open "Failed events" in the [console](#using-the-console), and retry the event or delete it. Retrying gives it three new attempts.

This prints each one as a line of JSON, with the function, the name of the schedule if there is one, the event, the error and the end of the function's log. It works whether or not the server is running:

```
cd /
runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud failed-events --data-dir /var/lib/minicloud
```

The log is whatever the function wrote, so treat it as confidential.

## Databases

The guide to [databases](databases.md) shows how to create one. They need what [Running functions](#running-functions) installs.

- **Databases stop and start with the service.** Restarting it, which an [upgrade](#upgrading) does too, disconnects all of their clients. Stopping can take up to a minute.
- All running databases together may have 2,048 MiB of memory. [Set](#configuring) `--max-database-memory` to change this, if the machine has enough. If you lower it below what the running ones need, the newest don't start with the server, and have the status `insufficient-capacity`.
- To get security updates for PostgreSQL, [build the images again](#running-functions) with `--update`, and then reboot each database, with `reboot_db_instance`, or restart the service.
- A database that crashes is started again, a little later each time. After five failures in a row, its status is `failed`, and it is tried again when the service starts. The log has the reason, on lines with `database` and `problem`.
- Their files are in `/var/lib/minicloud/databases`, and belong to users that exist only in containers. Don't change them. To remove a whole data directory, such as one that [restoring](#restoring) has put aside, use `rm` as root.

## Services

The guide to [services](services.md) shows how to run one. They need what [Running functions](#running-functions) installs.

- **Services stop and start with the server,** like databases. Each container gets the `stopTimeout` of its task definition to end, 30 seconds by default. systemd waits 180 seconds for everything together, which is enough for the longest one that is possible.
- All containers of services together may have 1,024 MiB of memory. [Set](#configuring) `--max-service-memory` to change this, if the machine has enough. A task that doesn't fit waits, and an event of its service says so.
- When a task fails, the log has the reason, on lines with `service` and `problem`. The [console](#using-the-console) shows it too, with the end of what each container has written.

This runs a newer image with the same tag. If something is wrong with it, deploy the previous version again: [Images](services.md#images) in the guide says how to do both.

```
ecs.update_service(cluster="home", service="recipe-store", forceNewDeployment=True)
```

The images that this replaces stay on the disk, without a tag. Remove them with:

```
cd /
runuser -u minicloud -- env HOME=/var/lib/minicloud-containers XDG_RUNTIME_DIR=/run/user/65535 TMPDIR=/var/lib/minicloud-containers podman image prune --force
```

If each version has a tag of its own, list the images with `podman images` instead of the last two words, and remove one with `podman rmi NAME:TAG`.

### Importing a volume

This creates the shared volume `photos` with the files in `photos.tar`, such as those of a volume of Docker. Each file keeps its owner. It works whether or not the server is running:

```
cd /
install -o minicloud -g minicloud -m 600 /root/photos.tar /var/lib/minicloud/photos.tar
runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud import-volume --data-dir /var/lib/minicloud photos /var/lib/minicloud/photos.tar
rm /var/lib/minicloud/photos.tar
```

- It is refused if the volume exists, or if a service that should be running uses it, because that would create it.
- Until a service first uses the volume, it takes twice the space. It is refused if that would leave less than `--min-free-mib` of the disk free, which is 1,024 here too unless you add the option.
- [Moving a web app from Docker Compose](moving.md) says how to make such a file, and what else to move.

### Removing a volume

Shared volumes stay when their service is deleted. They are in `/var/lib/minicloud/services/volumes`, and their files belong to users that exist only in containers. This lists them:

```
ls /var/lib/minicloud/services/volumes
```

This removes the volume `photos` **with everything in it, for good**. [Make a backup](#backing-up) first. It is refused while a service that should be running uses the volume, and works whether or not the server is running:

```
cd /
runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud remove-volume --data-dir /var/lib/minicloud photos
```

## Using the console

The console is at `http://127.0.0.1:9001/console/`, and the doc site at `http://127.0.0.1:9001/docs/`. The [README](../README.md#console) says what the console can do, and which permissions it needs.

Both can only be opened on the machine itself. To use them from another one, [use Tailscale](#using-it-through-tailscale), or forward the port through SSH and open the same addresses there while this runs:

```
ssh -N -L 9001:127.0.0.1:9001 YOU@THE-MACHINE
```

Restarting the server signs everyone out of the console.

## Configuring

The [README](../README.md#settings) lists all the settings. Change them in `/etc/minicloud/minicloud.env`:

- Set those that start with `MINICLOUD_` directly, one on each line.
- Put command line options in `MINICLOUD_OPTIONS`, such as `MINICLOUD_OPTIONS=--port 9100 --min-free-mib 5000`.

Then run `systemctl restart minicloud`. Requests and invocations that are running get about 5 seconds to finish. Databases and services are restarted, which disconnects their clients. Functions that are running for an event are stopped, and run again after the restart.

Neither port is safe to expose to the internet. Traffic isn't encrypted, including what you type to sign in to the console, and the health check and the doc site answer anyone.

### Free disk space

Uploads of objects that would leave less than `--min-free-mib` free (1,024 MiB by default) get a 507 `InsufficientStorage` error. Reading, listing and deleting still work, and the health check still says `ok`. Below half of that, databases stop, with the status `storage-full`, and start again once three quarters are free. To make space, delete objects or [abort abandoned uploads](../README.md#cleaning-up-abandoned-uploads).

### Health check

`GET /health` on the management port returns 200 and `ok`, or 503 and `unavailable` if the server can't use its databases. The reason is in the log. systemd restarts the server if it exits, but doesn't use the health check.

## Using it through Tailscale

[Tailscale](https://tailscale.com/) connects your own devices in a private network, and encrypts everything between them. This makes Mini cloud available there, and nowhere else.

Install Tailscale on the machine, and turn off key expiry for it in Tailscale's admin console. Otherwise it drops out of the network after some months. Don't use Tailscale Funnel, which would expose the server to the internet.

Find the machine's address with `tailscale ip -4`, and set it in `/etc/minicloud/minicloud.env`, together with any other options:

```
MINICLOUD_OPTIONS=--host 100.64.0.1
```

Then run `systemctl restart minicloud`. From now on `127.0.0.1` doesn't answer, so use the Tailscale address wherever this guide has `127.0.0.1`. When the machine boots, the server may start before the address exists. It then fails, and systemd tries again every 2 seconds.

Linux accepts traffic for any of its addresses on every network interface. So another machine on the same local network can still reach the server, if it sends traffic for the Tailscale address to this machine. These firewall rules prevent that. If you changed the ports, change them in `/etc/minicloud-firewall.nft` too:

```bash
apt-get update
apt-get install -y --no-install-recommends nftables
cp /opt/minicloud/deploy/minicloud-firewall.nft /etc/
cp /opt/minicloud/deploy/minicloud-firewall.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now minicloud-firewall
```

## Upgrading

The [changelog](../CHANGELOG.md) says what each release changes, and whether you have to do anything. This prints the version that is installed. The log has the one that is running, on the last line with `starting`:

```
/opt/minicloud/.venv/bin/python -m minicloud --version
```

If `/opt/minicloud` is a git clone, this changes to version 0.2.0. Run it where it isn't interrupted if your connection drops, such as in `tmux`:

```
bash /opt/minicloud/deploy/upgrade.sh 0.2.0
```

Without a version, it installs the newest version of the branch that is installed, which can have changes that haven't been released. `upgrade.sh main` changes from a release to the branch `main`.

### What the script does

While the old version keeps running, it:

1. Checks that the release is published on GitHub, and installs it in a directory of its own, `/opt/minicloud-releases/v0.2.0`. It also builds the images for containers that are missing.
2. Checks that the new version accepts the settings and the data. It upgrades copies of the metadata databases, and says if the format of the data changes. If you run it in a terminal, it then asks whether to continue.
3. Checks that nobody has edited the service files that it would replace. Use `systemctl edit minicloud` for your own changes, which it leaves alone. It shows new firewall rules, but never installs them.
4. Tries the smoke test on the old version, and notes which databases and services are running.
5. Makes a backup in `/var/backups/minicloud`, such as `2026-12-28-120000-before-v0.2.0.tar`.

Then it stops the server, points `/opt/minicloud` to the new version, updates the service files that are installed, and starts the server. Databases and services are down for as long as this takes. Afterwards it:

1. Waits until the health check says `ok`, and still does 15 seconds later.
2. Runs the smoke test: it creates a bucket, stores and reads an object, and runs a function if this machine can. Then it removes them again. It uses the admin's key for this. The databases and services from before must be running again too. What didn't work before the upgrade doesn't have to work now.
3. Removes older versions and backups. It keeps this version and the two before, and the last three backups that it made itself.

It refuses to start while an [off-site backup](#backing-up-off-site) or another upgrade is running.

### When an upgrade fails

- **Before the server is stopped,** nothing changes. The old version is still running.
- **After that, the script puts the old version back** and starts it, with everything that was written in the meantime. It does the same if you press Ctrl+C.
- **If the new version was started and changes the format of the data,** the old one can't be used without a backup. **Everything written since that backup would be lost,** so the script leaves this to you, and prints the commands for it.
- **If the machine lost power,** run the script again. It first finishes or undoes what was interrupted.

`/var/log/minicloud-deployments.jsonl` has a line for each attempt, with the time, both versions, the result, the reason and the backup.

### The first upgrade

An installation that follows this guide starts as a git clone. The first upgrade with this script replaces it by a link to `/opt/minicloud-releases/VERSION`, and moves the clone to `/opt/minicloud.before-releases`. Paths in service files and commands stay the same. It does this even if there is no newer version, so you can move first and upgrade later.

This puts the clone back, with the version that it had. It keeps the data, so it only works if the format of the data hasn't changed since then:

```
systemctl stop minicloud
rm /opt/minicloud
mv /opt/minicloud.before-releases /opt/minicloud
cp /opt/minicloud/deploy/minicloud.service /etc/systemd/system/
systemctl daemon-reload
systemctl start minicloud
```

Don't use the clone while it is in the other place, because its `.venv` works only in `/opt/minicloud`. Once you are happy with the new version, remove `/opt/minicloud.before-releases`.

### Without a git clone

1. [Make a backup](#backing-up) with the version that is running now. Milestone 3 and earlier can't do this: run `systemctl stop minicloud`, and copy the whole of `/var/lib/minicloud` instead.
2. Replace the files in `/opt/minicloud` with the new version. Keep `.venv`.
3. Run the last two commands of the first step in [Installing](#installing), which start with `UV_PYTHON_INSTALL_DIR`, from `/opt/minicloud`.
4. If you [run functions](#running-functions), databases or services, run the command there that builds the images. It does nothing if they are still the right ones.
5. Copy the service file again, and run `systemctl daemon-reload` and `systemctl restart minicloud`.
6. Check that `curl http://127.0.0.1:9001/health` prints `ok`.

### Going back

`upgrade.sh` can also change to an older release, and keeps the data. This works only if both versions use the same format for the data, as releases do that differ only in their last number. The script checks this first, and otherwise changes nothing. The two versions before the current one are still there, so going back to one of those releases doesn't need the internet.

A newer server upgrades the format when it starts, and an older one can't use the data from then on. The only way back is then a backup that the older version made, such as the one that `upgrade.sh` made before the upgrade. **Everything written since that backup is lost.**

1. Install the older version, without restarting the server:

    ```
    bash /opt/minicloud/deploy/upgrade.sh 0.1.0 --before-restoring
    ```

2. Follow [Restoring](#restoring) right away, but change the second line to the backup from before the upgrade. The newest one is not the right one, because the newer version has just made it.

Without a git clone, follow the steps above with the older version, but restore the backup instead of restarting the server.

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

- **A backup contains secret keys**, as well as all the objects, functions with their environment variables and recent logs, schedules, [parameters](parameters.md) with their values, databases, [images](images.md), [services](services.md) with their shared volumes, and events that are waiting or have failed. It doesn't contain the master passwords of databases, but does contain hashes of them. After restoring, waiting events are delivered, so functions may run again for objects that they had already dealt with. Schedules make up for the time since the backup with one run each, and any that were deleted since then are back. Only its owner can read it. Keep it that way for any copies, and encrypt those that leave the machine.
- **Copy backups to another machine.** One on the same disk doesn't help when the disk fails. [Backing up off-site](#backing-up-off-site) does this every night.
- **Back up `/etc/minicloud/minicloud.env` too.** It has the admin's secret, which isn't in the data.
- Every backup is complete, so it takes as much space as the objects, images and databases do. Old ones are not removed for you, except for those that [`upgrade.sh`](#what-the-script-does) made.
- A backup on the same disk as the data is refused if it would leave less than 1,024 MiB free, so that the server can keep working. If you change `--min-free-mib` for the server, add the same option to this command.
- **Databases and volumes need twice the space while a backup is made,** because each is first copied beside the backup. Changes made during the copy are in it too, and take up more. A database can be used in the meantime. If one is just starting or stopping, the backup waits for up to 5 minutes, and then fails.
- Each database is copied at a slightly different time, and before the objects. So a program that stores something in a database and a bucket at once can find an object that its database doesn't know about.
- **Services pause while each of their volumes is copied,** which takes about a second for each gigabyte on a fast disk. No program can write in the meantime, so the copy is as good as what a power cut would leave, from which databases such as SQLite recover. If the server was killed and hasn't started again, its containers may still be writing, so start it before you make a backup.
- Objects, images and functions' code deleted during a backup take up space until it finishes.
- The images that functions, databases and services run in aren't included, except those in the server's own [registry](images.md). The others are pulled again. On a new machine, follow [Running functions](#running-functions).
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

## Backing up off-site

This sends a backup to another place every night, and keeps 7 daily, 4 weekly and 6 monthly ones. It uses [restic](https://restic.net/), which encrypts everything before it leaves the machine, and can store it in Backblaze B2, Amazon S3 and [many other places](https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html). Each backup includes the settings, with the admin's secret.

Install restic, and create a random password for the backups:

```bash
apt-get update
apt-get install -y --no-install-recommends restic
install -d -m 700 /etc/minicloud-offsite
(umask 077; set -o noclobber; head -c 32 /dev/urandom | base64 > /etc/minicloud-offsite/password)
```

**Keep a copy of `/etc/minicloud-offsite/password` somewhere else, such as in a password manager.** Without it, nobody can read the backups.

Create a private bucket for the backups, and a key that can only use that bucket. It must be allowed to delete, or old backups can't be removed. Then create `/etc/minicloud-offsite/env`, which only root may read. For Backblaze B2, with the key's ID and the key as the last two:

```
RESTIC_REPOSITORY=s3:https://ENDPOINT/BUCKET
RESTIC_PASSWORD_FILE=/etc/minicloud-offsite/password
AWS_ACCESS_KEY_ID=KEY_ID
AWS_SECRET_ACCESS_KEY=KEY
```

Create the repository, make the first backup, and turn on the nightly ones:

```bash
chmod 600 /etc/minicloud-offsite/env
(set -a; . /etc/minicloud-offsite/env; restic init)
cp /opt/minicloud/deploy/minicloud-offsite-backup.* /etc/systemd/system/
systemctl daemon-reload
systemctl start minicloud-offsite-backup.service
systemctl enable --now minicloud-offsite-backup.timer
```

- Nothing tells you when a backup fails. `systemctl status minicloud-offsite-backup` shows the last one, and `journalctl -u minicloud-offsite-backup` those before.
- The disk needs room for one more copy of the data while a backup is made, and for two more of the databases and volumes.
- Someone who takes over this machine can delete the off-site backups too, because the key is on it.

To restore, fetch the newest one:

```bash
(
set -ea
. /etc/minicloud-offsite/env
umask 077
restic restore latest --tag minicloud --target /root/minicloud-offsite
install -d -o minicloud -g minicloud -m 700 /var/backups/minicloud
install -o minicloud -g minicloud -m 600 /root/minicloud-offsite/var/backups/minicloud-offsite/minicloud.tar "/var/backups/minicloud/$(date +%Y-%m-%d-%H%M%S).tar"
)
```

Then follow [Restoring](#restoring), which uses the newest file in `/var/backups/minicloud`. On a new machine, follow [Installing](#installing) first and create `/etc/minicloud-offsite` again, with the old password. The old settings are in `/root/minicloud-offsite/etc/minicloud/minicloud.env`. Remove `/root/minicloud-offsite` afterwards, because it contains secrets.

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

A line with `database` and `problem` says why a database isn't running, or was restarted.

To find the lines about one request, or all failures inside the server:

```bash
journalctl -u minicloud -o cat | grep THE_REQUEST_ID
journalctl -u minicloud -o cat | grep '"exception"'
```

| Problem | What to do |
|---|---|
| `another server is already using` | Stop the other one. Only one server can use a data directory |
| `was written by a newer version` | Install that version, or [go back](#going-back) with a backup made by this one |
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
| Creating a database gives an `InternalFailure` | The line has the reason as its `exception`. Follow [Running functions](#running-functions) if something is missing |
| A database stays in `creating` or `starting`, or is `failed` | Look for lines with its name as `database` |
| A database is `storage-full` | Increase its `AllocatedStorage` with `modify_db_instance`, or [free some disk space](#free-disk-space) |
| A database is `insufficient-capacity` | Set a higher `--max-database-memory`, or stop another database and restart the service |
| `could not remove a file` | Harmless. The server tries again when it next starts |
