# Changelog

What changes for people who run or use Mini cloud. [Releasing](docs/releasing.md) says what the version numbers mean, and the operations guide says [how to upgrade](docs/operations.md#upgrading).

## Unreleased

The first release. Mini cloud runs on one Linux machine, and works with unmodified AWS tools: `boto3`, and OpenTofu and Terraform with the `hashicorp/aws` provider. The [README](README.md#supported-operations) lists the supported operations. It must not be exposed to the internet.

### What it can do

- **Object storage (S3):** buckets and objects, multipart uploads, conditional writes, and checksums. Uploads are refused before the disk is full.
- **Identity (IAM):** users, access keys, roles and inline policies, which every other service checks.
- **Functions (Lambda):** Python functions, each invocation in a container of its own, with limits on time, memory and network. New objects and [schedules](README.md#schedules) (EventBridge Scheduler) can trigger them, with retries. Events that still fail are kept.
- **[Databases](docs/databases.md) (RDS):** PostgreSQL 18, with pgvector.
- **[Parameters](docs/parameters.md) (Parameter Store):** settings and secrets for programs.
- **[Images](docs/images.md) (ECR):** a registry that Docker and Podman can push to and pull from.
- **[Services](docs/services.md) (ECS):** containers that keep running, with volumes, secrets and sidecars. [A guide](docs/moving.md) shows how to move a web app from Docker Compose.
- **[Console](README.md#console):** a small web console for objects, users, functions, failed events and services. The documentation is next to it.

### Running it

- [A systemd service](docs/operations.md), with a health check and structured logs.
- Backups while the server runs, and restoring them. Optionally, encrypted off-site backups every night.
- `deploy/upgrade.sh` changes to [a release that you choose](docs/operations.md#upgrading), or to the newest version. It prepares and checks everything while the old version runs, makes a backup, and tries the new version. If that doesn't work, it puts the old one back, unless the format of the data has changed.
- `python -m minicloud --version` shows the version, and so does the log at each start.

### If you installed it before this release

Data from every earlier version is upgraded when the server starts, and older versions may then refuse it or leave parts of it out of their backups. Run `deploy/upgrade.sh` once without a version, because older copies of the script ignore the one you give. After that, `deploy/upgrade.sh 0.1.0` changes from the branch to this release. It also moves the installation to [a directory for each version](docs/operations.md#the-first-upgrade).

`upgrade.sh` no longer overwrites a service file that you have edited. It stops before changing anything, and says how to keep your changes.
