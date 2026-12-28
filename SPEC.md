# Mini cloud: v1 spec

A small, AWS-compatible cloud that runs on one Linux machine: object storage, identity, functions, PostgreSQL databases and long-running containers.

It is meant to be used, not only tested: services on the machine will depend on it and keep real data in it. Until milestone 10, long-running services run outside it, under systemd or Docker, and use it through the AWS APIs. [Milestone 10](#10-databases) brings in PostgreSQL, and [milestones 11 to 14](#gap-analysis-running-this-machines-services) web apps in containers. Programs that depend on the local network or on hardware stay outside.

## Finish line

One acceptance test, using unmodified `boto3` with only the endpoint, region and credentials set:

1. An admin creates a user, a function role, and two buckets, `photos` and `thumbnails`.
2. The admin deploys a Python function and configures `photos` to trigger it on upload.
3. The user uploads an image to `photos`.
4. Within 30 seconds, a thumbnail made by the function appears in `thumbnails`.
5. The user is refused when writing to `thumbnails`, and the function is refused when writing to `photos`.

This must pass from a clean checkout, and still pass after the server is restarted between steps 2 and 3. v1 is done when it does and milestones 1 to 8 are complete.

## Architecture

| Component | Owns |
|---|---|
| **Gateway** | HTTP, request signatures, routing, turning errors into AWS responses |
| **Identity** | Users, access keys, roles, policies, allow/deny decisions |
| **Storage** | Buckets, objects, multipart uploads, notification settings |
| **Functions** | Function code, containers, invocation, logs |
| **Events** | Durable queue between storage and functions, with retries, and schedules |
| **Console** | Web pages for looking after the other components |
| **Databases** | Database instances, their containers, ports, passwords and storage limits |
| **Parameters** | Settings and secrets for services |
| **Registry** | Container images built on the machine |
| **Services** | Task definitions, services, their containers and volumes |

The databases component, and what this section says about databases, arrive with milestone 10. Parameters arrive with milestone 11, the registry with 12 and services with 13.

- Mini cloud is one process with two ports, and one more for each database. The API port serves only AWS requests. The management port serves the health check, the console and the doc site, because any path on the API port, such as `/console`, could be a bucket.
- Components are separate Python packages, so they can be split out later.
- A component calls another only through that component's public interface. It never reads another's tables or files.
- The gateway authenticates every request and asks identity for a decision before calling a component. The console does the same for its own requests.
- The gateway routes on the service name in the signature's credential scope: `s3`, `iam`, `lambda`, `scheduler`, `rds`, `ssm`, `ecr` or `ecs`. Docker's registry protocol isn't signed, so the gateway recognises it by its path, `/v2/`. That can't be a bucket, because their names have at least three characters.
- Metadata lives in SQLite. Object data, function code, images, volumes and each database's files live on the filesystem. Everything sits under one data directory.

## Requirements for every milestone

- **Compatibility:** AWS's documentation and `boto3`'s behaviour are the reference. Any deliberate difference is listed under "Differences from AWS".
- **Terraform and OpenTofu:** from milestone 9 on, everything that can be managed through the AWS APIs also works with both, through the unmodified `hashicorp/aws` provider. For each resource that a milestone adds or changes, create, update and destroy work, and a second plan shows no changes. A milestone that adds an API lists the provider's resources it supports. Anything the provider needs but we leave out is listed under "Differences from AWS".
- **Errors:** return AWS's error code and HTTP status, so `boto3` raises the usual exception.
- **Authentication:** on the API port, Signature Version 4 in the `Authorization` header. Reject unsigned requests, bad signatures and clocks more than 15 minutes out.
- **Durability:** an acknowledged write survives killing the process. A failed or interrupted write never leaves a partial object visible.
- **Memory:** object bodies are streamed. Memory use doesn't grow with object size.
- **Paths:** bucket names, keys and function names never become filesystem paths directly.
- **Network:** both ports listen on `127.0.0.1` by default. Neither is safe to expose to the internet. Database ports listen only on `127.0.0.1`, whatever `--host` says.
- **Logs:** one structured line per request, with a request ID. Never log secrets, signatures or object contents.
- **Upgrades:** the database records its schema version. A newer server upgrades an older data directory without losing data. An older server refuses to open a newer one.
- **Documentation:** Markdown in this repository, updated in the same milestone as the behaviour it describes. It covers getting started, operating the server, and which operations are supported. Milestone 8 builds a site from the same files, so they are the only copy.

## Milestones

Each one starts with acceptance tests, reviewed by a human before implementation begins.

### 1. Object storage

- Create, head, list and delete buckets.
- Put, get, head and delete objects, including content type, content encoding, user metadata and byte ranges.
- DeleteObjects, for up to 1,000 keys at once.
- ListObjectsV2 and the older ListObjects, with prefix, delimiter and pagination.
- One admin access key, supplied by configuration.

**Done when:** objects round-trip byte for byte, including empty objects and keys with spaces, Unicode and `../`. Wrong credentials are refused. Data survives a restart. A 1 GB upload and download stays under 200 MB of server memory.

### 2. Multipart uploads

- Create, upload part, list parts, complete and abort.
- List a bucket's unfinished uploads, with prefix and pagination but not delimiter, so that abandoned ones can be found and aborted.
- GetObject with `If-Match`, which `download_file` needs.
- The schema version described under "Upgrades". A data directory from milestone 1 has none, and must still open.
- A `README.md` with a quickstart and the supported operations.

**Done when:** `upload_file` and `download_file` work on a 100 MB file with `boto3`'s default settings. An aborted upload leaves nothing on disk. Every abandoned upload can be found and aborted after a restart. A data directory written by milestone 1 opens with its objects intact, and one with a newer schema version is refused unchanged. The quickstart works from a clean checkout.

### 3. Identity

- Create, get, list and delete users, access keys and roles.
- Inline policies on users and roles: `Effect`, `Action` and `Resource`, with `*` wildcards.
- Explicit deny beats allow, and no match means deny.
- The configured admin key remains, for setup only.

**Done when:** a table of policy cases passes, and a deleted access key stops working immediately. A policy containing an unsupported element is rejected, not ignored.

### 4. Deployment

- A systemd unit that runs the server as its own user, starts it at boot and restarts it after a crash.
- A health check on the management port. It needs no credentials and reveals nothing but whether the server is working.
- A backup command that works while the server is running, and a restore command that only writes to an empty data directory.
- Uploads are refused before the disk is completely full. Reading and deleting still work.
- An operations guide: installing, configuring, upgrading, backing up, restoring and finding problems in the logs.

A plain copy of a running server's data directory is not a safe backup, because the database and the object files may not match. Startup also deletes object files that the database doesn't mention, so an older database put beside newer files would lose the newer objects. The operations guide must warn about both. A backup contains secret keys, so only its owner may read it.

**Done when:** a backup taken during uploads and deletes restores to a server where every listed object can be read and matches its checksum. Restoring over existing data is refused. The server comes back after being killed and after a reboot. Following the guide on a clean machine gives a working service.

### 5. Functions

- Create, get, list, update the code of, delete and synchronously invoke functions.
- Python handlers deployed as zip files, one container per invocation.
- Environment variables set on the function. They may hold secrets, so they are never logged.
- Limits on time, memory, CPU and process count. Not root, and no access to the host filesystem.
- Temporary credentials for the function's role, and an endpoint setting so `boto3` works inside the handler.
- Containers can reach the API port, but not the management port or the internet. Milestone 10 adds the database ports.

**Done when:** a handler can read a bucket its role allows and not one it doesn't. An infinite loop, a memory hog and a crash each return the right error and leave no container behind.

### 6. Events

- Bucket notifications for `s3:ObjectCreated:*`, with prefix and suffix filters.
- The event is recorded durably with the object write, then delivered at least once.
- Three attempts with increasing delays. After that, the event is kept and marked failed.

**Done when:** the finish line test passes, and an event queued before the server is killed is delivered after it restarts.

### 7. Schedules

- Invoke a function at a fixed interval or at set times, through EventBridge Scheduler's API.
- Create, get, list, update and delete schedules, with `rate`, `cron` and `at` expressions and time zones.
- Each schedule has a role, which must allow it to invoke its function.
- Scheduled invocations use the same queue, retries and failure handling as other events.

**Done when:** a schedule created with `boto3` invokes its function on time, continues after a restart, and stops when deleted. What happens to runs missed while the server was down is documented and tested.

### 8. Console and doc site

The console is kept very simple: a few plain pages, not a copy of the AWS console.

- Sign in with an access key. Every action is allowed or refused by the same policies as in the API.
- Browse buckets, and upload, download and delete objects.
- View users, roles and functions, and a function's recent logs.
- View failed events, and retry or delete them.
- HTML rendered on the server, with no JavaScript build step.
- A static doc site, built from the Markdown docs by one command, served on the management port and linked from the console. It works without internet access.

Object contents are untrusted. They are always downloaded, never displayed, so that an uploaded HTML file can't act as the person signed in. Requests that change something are protected against cross-site request forgery. Secret keys are never shown or put in a cookie.

**Done when:** each task above works in a real browser. A user sees and does only what their policies allow, and is signed out when their access key is deleted. An uploaded HTML file doesn't run, and a forged cross-site request is refused. The doc site builds from a clean checkout with every page included, and the build fails on a broken internal link.

## After v1

Milestones here follow the same rules, but v1 is complete without them.

### 9. OpenTofu and Terraform

Manage buckets, users, roles, functions and schedules with OpenTofu or Terraform and the unmodified `hashicorp/aws` provider, and keep their state in a bucket.

Resources:

- `aws_s3_bucket`, `aws_s3_object` and `aws_s3_bucket_notification`.
- `aws_iam_user`, `aws_iam_access_key`, `aws_iam_user_policy`, `aws_iam_role` and `aws_iam_role_policy`.
- `aws_lambda_function`, with its code in a local zip file.
- `aws_scheduler_schedule`.

New operations:

- UpdateAssumeRolePolicy. The new policy follows the same rules as in CreateRole and takes effect immediately.
- UpdateFunctionConfiguration, for the handler, role, timeout, memory and environment variables. Settings that are left out keep their values. A new role needs `iam:PassRole` and must trust Lambda, as in CreateFunction. An invocation that has started keeps the settings it started with.
- PutObject with `If-None-Match: *`, which writes only if the key doesn't exist, and otherwise returns 412 `PreconditionFailed`. The tools lock their state with it, so of several simultaneous writers exactly one may succeed.
- PutObject with a SHA-256 checksum, verified before the write is acknowledged.

Operations that only report what this server doesn't have:

- ListAttachedRolePolicies, ListInstanceProfilesForRole and ListGroupsForUser return empty lists.
- ListVersionsByFunction returns only `$LATEST`.
- GetFunctionCodeSigningConfig reports that there is none.

Settings accepted only with the value that asks for what happens anyway. Any other value is still refused:

- CreateBucket with the ACL `private`, and PutObject and CreateMultipartUpload with the storage class `STANDARD`.
- CreateUser and CreateRole with the path `/`, and CreateRole with a `MaxSessionDuration` of 3600, which is then also returned.
- The query parameter `x-id`, when it names the operation that the rest of the request asks for.

Documentation: a guide with a complete configuration. It must say that:

- the server needs `MINICLOUD_REGION` set to the name of a real AWS region, because the provider doesn't work with `home-1`;
- changing the region of a server in use changes its ARNs, so policies that name the old region stop matching;
- the state contains secrets in plain text, such as the secrets of access keys, so only those who may see them should be able to read its bucket.

Not included: tags, managed policies, STS, bucket settings such as versioning, `force_destroy`, and state locking with DynamoDB. Modules written for AWS that need these won't work.

Tests: `boto3` tests cover each operation and setting above, as in every milestone. The same configurations also run through both OpenTofu and Terraform, with fixed versions of the tools and the provider.

**Done when:** the setup of the finish line, written as a configuration with its state in a bucket, is created by one `apply`, and an uploaded image then gets its thumbnail. With both tools, a second `plan` shows no changes, also after the server is restarted. Changing a function's timeout, its code and a role's trust policy updates them in place. While one `apply` holds the lock, another is refused. `destroy` removes everything it created.

### 10. Databases

Mini cloud runs PostgreSQL, managed through part of the RDS API. The cost is that it becomes responsible for programs that must keep running. Without databases, a restart interrupts requests for a few seconds. With them, it also disconnects every client of every database.

- Create, describe, modify, delete, start, stop and reboot PostgreSQL instances through the RDS API.
- One container and one port on `127.0.0.1` for each instance. Any PostgreSQL client can connect with the master user's name and password.
- Modify changes the master password, the instance class and the allocated storage. Storage can only grow.
- Limits on memory, CPU and process count from the instance class, and on disk space from the allocated storage.
- Instances that were running start again with the server. One that crashes is restarted.
- Functions can connect to an instance at the same address and port as programs on the machine.
- The backup command includes every instance, whether it is running or stopped.
- The `vector` extension, from pgvector. RDS has it, but PostgreSQL's own image doesn't. The master user can install it with `CREATE EXTENSION`. recipe-store needs it.
- Without Podman, everything else still works, as with functions.
- `aws_db_instance` works with OpenTofu and Terraform. The [guide](docs/databases.md#with-opentofu-or-terraform) has an example, which must say that:
  - `skip_final_snapshot` has to be `true`, or `destroy` is refused;
  - `apply_immediately` has to be `true` to change the class or storage;
  - `engine_version` should be `18`, not a minor version, or a newer image shows up as a change in every plan;
  - the state contains the master password in plain text, unless the configuration uses `password_wo`.
- The operations guide, `upgrade.sh` and `offsite-backup.sh` work on a machine with databases. An upgrade disconnects their clients.

**Done when:**

- An instance created with `boto3` becomes available through the usual waiter, and an ordinary PostgreSQL client can use it.
- A committed transaction survives killing the server, and killing the database's own container.
- A backup taken during writes restores to a server where every instance starts, and has every transaction committed before the backup began.
- A function can read and write a table.
- The master user can run `CREATE EXTENSION vector`, and make an `hnsw` index. A dump of a PostgreSQL 17 database that uses both can be restored.
- A database that uses too much memory or disk space doesn't affect objects, functions or other databases.
- The server doesn't put the master password in the data directory, a backup, a log or any program's arguments. A Terraform state that someone keeps in a bucket can still contain it.
- Deleting an instance leaves no container, port or file behind. Deleting one without `SkipFinalSnapshot` is refused.
- With both OpenTofu and Terraform, one `apply` creates an instance. A second `plan` shows no changes, also after the server is restarted. Changing the password, class and storage updates the instance in place. `destroy` removes it, whether it is running or stopped.
- `upgrade.sh` and `offsite-backup.sh` succeed while an instance is running, and the backups they make include it.

#### Supported operations

| Operation | Parameters |
|---|---|
| CreateDBInstance | `DBInstanceIdentifier`, `DBInstanceClass`, `Engine` (`postgres`), `EngineVersion`, `AllocatedStorage`, `MasterUsername`, `MasterUserPassword`, `DBName`, `Port`, `BackupRetentionPeriod` (only 0), `PubliclyAccessible`, `CopyTagsToSnapshot`, `DeletionProtection` and `StorageEncrypted` (only false), `AutoMinorVersionUpgrade` (only true), `StorageType` (only `gp3`) |
| DescribeDBInstances | `DBInstanceIdentifier`, `Filters` (only `dbi-resource-id`), `MaxRecords`, `Marker` |
| ModifyDBInstance | `DBInstanceIdentifier`, `MasterUserPassword`, `DBInstanceClass`, `AllocatedStorage`, `ApplyImmediately`, `DeletionProtection` (only false) |
| DeleteDBInstance | `DBInstanceIdentifier`, `SkipFinalSnapshot` (only true), `DeleteAutomatedBackups` (only true) |
| StartDBInstance, StopDBInstance, RebootDBInstance | `DBInstanceIdentifier` |

Any other parameter or value returns an error. As in milestone 9, some are accepted only with the value that asks for what happens anyway, because the `hashicorp/aws` provider always sends them. An empty `DBName` or `EngineVersion` counts as left out, for the same reason.

Policies use the usual actions, such as `rds:CreateDBInstance`, on `arn:aws:rds:REGION:000000000000:db:NAME`. They control the API only. Inside a database, PostgreSQL's own roles decide.

| Instance class | Memory | CPUs |
|---|---|---|
| `db.t4g.micro` | 1 GiB | 2 |
| `db.t4g.small` | 2 GiB | 2 |
| `db.t4g.medium` | 4 GiB | 2 |

### Gap analysis: running this machine's services

The machine that Mini cloud was built for runs four services in Docker and a virtual machine. The goal of milestones 11 to 14 is that one of them, recipe-store, runs in Mini cloud instead. It is a web app with a database, which is what AWS is for. This is what it needs, as of 27 December 2026:

| Needed | What there is | Gap | Milestone |
|---|---|---|---|
| PostgreSQL with pgvector | Databases are specified, but without `vector` | The extension | 10 |
| API keys and the database's password | Environment variables of a function | Somewhere to keep them outside a task definition, which anyone who may describe it can read | 11 |
| An image built on the machine | One image, built by `build-runtime` | Any image, and somewhere to keep it | 12 |
| Containers that keep running | Functions, which end after each invocation, and databases, with a fixed image | Restarts, updates, and several containers that work together | 13 |
| The internet, for two APIs and for recipes on web pages | Containers have no network | A way out that doesn't lead to the management port | 13 |
| A volume for photos | Objects, and files of databases | Volumes that outlive a container, also in backups | 13 |
| HTTPS and a name of its own | None. Out of scope | None. It keeps its Tailscale sidecar, which has both | 13 |
| Its existing data | Restoring a whole backup | Importing a volume and a database | 14 |

The other three stay where they are. All need the network of the machine itself, because they look for devices around them. Mini cloud would have to leave its virtual machine, and their containers could reach the management port and every database. Little would be gained: their devices, automations and schedules live in their own data, not in anything that Terraform could manage.

| Service | Why it stays outside |
|---|---|
| **Home Assistant** | As a container it has no add-ons, now called apps, and no updates with one click. Its documentation recommends Home Assistant OS, which it runs today, and runs the container with `--privileged`. An upgrade of Mini cloud would stop its automations |
| **UpSnap** | It can't scan the network without the capability `CAP_NET_RAW`, which rootless Podman can't give it there. It is small, and works as it is |
| **Omada** | The closest call, because its image can run without root. But its database can be damaged unless it is stopped cleanly, and moving it would only change what starts the container |

Two other virtual machines also stay outside. `devbox` exists to keep untrusted programs away from everything else here, and `win10` is switched off.

### 11. Parameters

Keep settings and secrets in Systems Manager's Parameter Store, so that a task definition can refer to them.

- Put, get, describe and delete parameters of the types `String` and `SecureString`.
- Names can be paths, such as `/recipe-store/anthropic-api-key`.
- `aws_ssm_parameter` works with OpenTofu and Terraform. The guide recommends `value_wo`, which keeps the value out of the state.

| Operation | Parameters |
|---|---|
| PutParameter | `Name`, `Value`, `Type` (`String` or `SecureString`), `Overwrite`, `Description`, `Tier` (only `Standard`), `DataType` (only `text`), `AllowedPattern` (only empty) |
| GetParameter | `Name`, `WithDecryption` |
| GetParameters | `Names`, `WithDecryption` |
| DescribeParameters | `ParameterFilters` (only `Name` with `Equals`), `MaxResults`, `NextToken` |
| DeleteParameter | `Name` |
| ListTagsForResource | `ResourceType` (only `Parameter`), `ResourceId`. The list is always empty |

**Done when:** a value survives a restart and a backup. It never appears in a log, an error or the console, nor in GetParameter's answer for a `SecureString` without `WithDecryption`. A user reads only the parameters that their policies allow. With both tools, a second `plan` shows no changes, and changing a value updates the parameter in place.

### 12. Image registry

Keep images that were built on the machine, such as recipe-store's, through part of ECR's API.

- Create, describe and delete repositories. List and delete images.
- GetAuthorizationToken, whose password works with `docker login` and `podman login` for 12 hours. It has the permissions of whoever asked for it, and stops working when their access key is deleted.
- Push and pull with unmodified Docker and Podman, through the registry protocol at `/v2/` on the API port.
- Layers are streamed to the disk, checked against their digest, and stored once per repository. A push that would leave too little free space is refused.
- Layers that no image uses any more are removed, but never while a push may still need them.
- `aws_ecr_repository` works with OpenTofu and Terraform, including `force_delete`.

| Operation | Parameters |
|---|---|
| All that name a repository | `registryId` (only that of the account) |
| CreateRepository | `repositoryName`, `imageTagMutability` (only `MUTABLE`), `imageScanningConfiguration` (only with `scanOnPush` false), `tags` (only empty) |
| DescribeRepositories | `repositoryNames`, `maxResults`, `nextToken` |
| DeleteRepository | `repositoryName`, `force` |
| ListImages, DescribeImages | `repositoryName`, `imageIds` (only DescribeImages), `maxResults`, `nextToken` |
| BatchDeleteImage | `repositoryName`, `imageIds` |
| GetAuthorizationToken | None |
| ListTagsForResource | `resourceArn`. The list is always empty |

**Done when:** an image of 1 GB pushed by Docker is pulled by Podman with the same digest, while the server uses less than 200 MB of memory. A push that is interrupted leaves no image, and can be repeated. A user who may only pull can't push. Deleting an image frees its space, but not layers that another one uses. Images are in backups. With both tools, a second `plan` shows no changes.

### 13. Services

Run containers that keep running, through part of the ECS API. This milestone is finished when recipe-store can run in Mini cloud.

- Register, describe, list and deregister task definitions, with one or more containers each.
- Create, describe, list, update and delete clusters and services. A service keeps one task running, or none.
- A container that exits takes its task down if it is `essential`, and the service starts a new task. If that keeps happening, the delay grows to at most 5 minutes, and it never gives up.
- Updating a service stops the old task before it starts the new one, because both would need the same volume and ports.
- Images come from public registries or from [milestone 12](#12-image-registry). A restart uses the image that is already there, so it works without the internet. A new deployment looks for a newer one.
- The network mode `awsvpc`. The containers of a task share one network of their own, and so reach each other on `127.0.0.1`. They can reach the internet, the API port and the database ports, but not the management port. Nothing outside can connect to them, except through a sidecar such as Tailscale's.
- Named volumes that outlive tasks, and others that are removed with their task. Shared volumes are in backups.
- Environment variables, and secrets from [milestone 11](#11-parameters), read with the permissions of the task's execution role.
- Limits on memory for each container, and on all services together with `--max-service-memory`, 1 GiB by default.
- Services that were running start again with the server, after the databases have started.
- The console shows services, why their last tasks stopped, and the end of each container's log.
- `aws_ecs_cluster`, `aws_ecs_task_definition` and `aws_ecs_service` work with OpenTofu and Terraform.
- The operations guide says how to update an image, go back to the previous task definition, and remove a volume.

| Operation | Parameters |
|---|---|
| CreateCluster | `clusterName` |
| DescribeClusters, ListClusters, DeleteCluster | `clusters`, `include`, or `cluster` |
| RegisterTaskDefinition | `family`, `networkMode` (only `awsvpc`), `containerDefinitions`, `volumes`, `executionRoleArn`, `requiresCompatibilities` (only `EC2`) |
| DescribeTaskDefinition, DeregisterTaskDefinition, ListTaskDefinitions | `taskDefinition`, `include`, `familyPrefix`, `status` |
| CreateService | `cluster`, `serviceName`, `taskDefinition`, `desiredCount` (0 or 1), `deploymentConfiguration` (only a minimum of 0% and a maximum of 100%), `launchType` (only `EC2`), `schedulingStrategy` (only `REPLICA`), `clientToken`, `enableECSManagedTags` and `enableExecuteCommand` (only false) |
| UpdateService | `cluster`, `service`, `taskDefinition`, `desiredCount`, `forceNewDeployment`, `deploymentConfiguration` (as above) |
| DescribeServices, ListServices, DeleteService | `cluster`, `services`, `include`, or `service` and `force` |
| ListTasks, DescribeTasks, StopTask | `cluster`, `serviceName`, `desiredStatus`, `tasks`, or `task` and `reason` |

| Part of a task definition | Settings |
|---|---|
| Container | `name`, `image`, `essential`, `memory` (required), `cpu`, `entryPoint`, `command`, `environment`, `secrets`, `mountPoints`, `stopTimeout`, `user`, `workingDirectory`, `portMappings` |
| Volume | `name`, `dockerVolumeConfiguration` with `scope` (`shared` or `task`), `autoprovision` (only true, for `shared`) and `driver` (only `local`) |

**Done when:**

- A web app with a database, a secret, a volume and a sidecar runs from one `apply`. With both tools, a second `plan` shows no changes, also after the server is restarted. A new image or setting replaces the task, and `destroy` removes everything but the shared volumes.
- The service comes back after killing its container, the server, or the machine, with its volume as it was.
- A container that uses too much memory is stopped, and nothing else is affected.
- A task can't reach the management port, by any address of the machine, or read a parameter that its execution role doesn't allow.
- A secret isn't in the answers of the ECS API, the console, a log, or any program's arguments.
- A backup taken while a container writes to SQLite in its volume restores to a volume where SQLite finds no damage, and every transaction committed before the backup began.
- The real recipe-store image starts, applies its migrations, and finds recipes by similarity.

#### Tried first

On 27 December 2026, with Podman 5.7.0, pasta of 20 January 2026 and version 6.75.0 of the provider:

1. **The management port.** With pasta's options `--map-host-loopback none` and `--map-guest-addr none`, a container can't reach the machine's `127.0.0.1`, but still reaches its other addresses, such as Tailscale's. An `unreachable` route for each of them in the task's network stops that, for IPv4 addresses written as IPv6 too, and the internet still works. The containers of the task can't remove the route, because they don't have the capability `NET_ADMIN`.
2. **A shared network.** A container of ours holds the network of a task. It sets those routes, for which it alone has `NET_ADMIN`, and passes on connections to ports on `127.0.0.1` through Unix sockets. The others join with `--network=container:NAME`.
3. **Volumes.** Copying 1 GB took 1.2 seconds on ext4, while a program that was writing to SQLite was stopped with SIGSTOP. SQLite found no damage in the copy. `podman pause` works only for a container that has a control group.
4. **The provider.** With both tools, a second `plan` shows no changes if the API returns the containers and volumes as they were sent.

### 14. Moving recipe-store in

Move recipe-store from Docker Compose, with a way back.

- `python -m minicloud import-volume NAME FILE` creates a shared volume from a tar file, and keeps the owners of its files. It refuses to replace one that exists.
- A guide for moving a web app from Docker Compose, with a complete configuration as an example. It says how to push an image and restore a database when Mini cloud runs in a virtual machine. Database ports are only on `127.0.0.1` there, and Docker refuses plain HTTP to any other address, so both go through SSH.

| Data | How it moves |
|---|---|
| Database | `pg_dump` and `pg_restore`, because its files are from PostgreSQL 17 and Mini cloud runs 18 |
| Photos | `import-volume` |
| Tailscale sidecar | `import-volume`, so that it keeps its name. The old and new one must never run at once |

Mini cloud stays in its virtual machine, which keeps its mistakes away from the rest of the host. That has 2 GiB of memory, and needs more: the smallest database alone may use 1 GiB, and services another. The host is short of memory too, so measure before choosing.

**Done when:** recipe-store has run in Mini cloud for a week, at the same address as before, with all its recipes and photos. A backup made off-site has been restored on another machine, and recipe-store started from it. The old containers are then removed.

## Out of scope

Virtual machines, services that need the machine's own network or its devices, editing users, policies or functions in the console, dashboards and metrics, multiple machines, multiple accounts, HTTPS, presigned URLs, bucket policies and ACLs, versioning, encryption settings, policy conditions, managed policies, function versions and layers, warm containers, and languages other than Python.

For databases: other engines, Aurora, snapshots, automated backups, point-in-time restore, read replicas, Multi-AZ, parameter and option groups, subnet and security groups, IAM database authentication, Secrets Manager, TLS, encryption settings, tags, maintenance windows, major version upgrades, connections from other machines, also through Tailscale, and databases in the console.

For parameters, images and services: Secrets Manager, encryption keys, versions and labels of parameters, `StringList`, image scanning, immutable tags, lifecycle and repository policies, images for other processors, Fargate, more than one task for a service, rolling and blue/green deployments, circuit breakers, load balancers, service discovery, autoscaling, RunTask, ECS Exec, roles for tasks, the network modes `bridge` and `host`, devices, health checks, dependencies between containers, limits on open files, publishing ports, bind mounts, added capabilities, privileged containers, GPUs, CloudWatch Logs, tags, and starting or changing services in the console.

An unsupported operation or setting returns an error. It never silently succeeds.

## Differences from AWS

- There is one account, `000000000000`.
- There is one region, `home-1` by default, which is not an AWS region.
- CreateBucket without a location creates the bucket in that region. AWS takes a missing location to mean `us-east-1`.
- A request signed for another region gets AWS's `AuthorizationHeaderMalformed` error without its `Region` element. Given that element, `boto3` silently retries S3 calls with the right region, which would hide the mistake.
- CreateBucket returns `/bucket` as the location. Outside `us-east-1`, AWS returns a URL on `amazonaws.com`.
- CompleteMultipartUpload returns `/bucket/key`, URL-encoded, as the location. AWS returns a full URL.
- A multipart upload with a composite checksum may have gaps between its part numbers. AWS returns a 500 error.
- Responses to multipart requests leave out a key that XML can't represent, such as one with a control character, so that the client can still read the upload ID. AWS doesn't say what it does.
- An upload that would leave too little free space on the disk gets a 507 `InsufficientStorage` error. S3 never runs out of space.
- A bucket can trigger any function in the account without a separate Lambda permission.
- The configured admin is not an IAM user, and may do everything. IAM requests that leave out `UserName` mean the caller, so from the admin they get a `ValidationError`. AWS answers them for the account's root user.
- Users and roles have no paths other than `/`, tags, permissions boundaries, descriptions or session durations other than the default of an hour. Access keys are always active. Asking for any of these returns `NotImplemented`, which is not an IAM error in AWS.
- User, role and policy names must be given in the case they were created with. AWS doesn't say whether it finds them in another case.
- A role can be trusted only by `lambda.amazonaws.com`, `scheduler.amazonaws.com` and, from milestone 13, `ecs-tasks.amazonaws.com`, because nothing else can use one. Any other trust policy is refused as malformed.
- Valid policies that use `Condition`, `NotAction`, `NotResource` or a policy variable, such as `${aws:username}`, are refused as malformed.
- A wildcard in a policy's ARN never matches past a colon, except in the last part of the ARN. AWS says that one at the end of any part can. That would let a key in one bucket be named so that it matches a policy meant for another.
- PutObject checks a SHA-256 checksum, but GetObject and HeadObject don't return it later, as they do a CRC32. Other operations don't accept one.
- `If-None-Match` works only for PutObject, and not for CompleteMultipartUpload. When uploads and deletions happen at once, AWS can return a 409 `ConditionalRequestConflict`. We never do, because they are strictly one after the other.
- What the `hashicorp/aws` provider can't do here, because it needs something that we don't have: any region that isn't one of AWS's, renaming a user, tags, descriptions of roles and functions, managed policies, `force_destroy`, separate resources for settings of a bucket, `aws_lambda_permission`, code for functions in S3, and data sources that use STS.
- Functions run only on `python3.14`, and their code must be in the request rather than in S3. GetFunction doesn't return a link to download it.
- Functions have no descriptions, tags, layers, versions, aliases or revision IDs. ListVersionsByFunction lists only `$LATEST`. Asking for any of these, or for an asynchronous or dry-run invocation, returns `NotImplemented`, which is not a Lambda error in AWS.
- A function gets at most one CPU, whatever its memory. AWS gives more CPU to functions with more memory.
- A function may have 256 processes and threads. AWS allows 1,024.
- Files in `/tmp` count towards a function's memory.
- A function's credentials stop working when the invocation ends. In AWS they last for hours.
- The environment variables `LAMBDA_RUNTIME_DIR` and `PYTHONPATH`, and those for X-Ray, are not set.
- A function's log has no `START`, `END` and `REPORT` lines, and only its last 4 KB is returned or kept.
- A function whose modules take more than 10 seconds to import fails. AWS tries again, with the function's own timeout.
- A zip file may have 50,000 entries, which may only be files and directories, not symbolic links. They must be stored or compressed with deflate, as nearly all zip files are, because Python can't safely limit the memory that other methods use.
- Buckets can trigger only functions, and only for `s3:ObjectCreated:*`. Topics, queues, EventBridge, other event types and skipping the check that a function exists return `NotImplemented`.
- Events leave out `x-amz-id-2`, because responses don't have it either. For the admin, `principalId` is the account's ID. For a function, it is the ID of its role, without a session name.
- An event waits for as long as it takes. AWS drops events that have waited for hours.
- When many functions are running, waiting events can keep Invoke from getting a turn. AWS doesn't say how it chooses.
- An asynchronous event that fails for the last time is kept. AWS drops it unless the function has somewhere to send it.
- Schedules can invoke only functions. Other targets, start and end dates, flexible time windows, retry policies, dead-letter queues, encryption keys, tags and schedule groups return `NotImplemented`, which is not a Scheduler error in AWS. The group `default` is the only one.
- A scheduled run gets the same three attempts as any other event. AWS lets each schedule set its own number, up to 185.
- A scheduled run that fails for the last time is kept, like any other event. AWS sends it to the schedule's dead-letter queue, if it has one.
- `cron` expressions can't have ranges that wrap around, such as `FRI-MON`, or `LW`. AWS doesn't say whether it accepts them.
- After the server has been down, a schedule that missed any runs makes up for them with one. See "Decisions made".
- IAM requests must be a POST with the parameters in the body. AWS also accepts them in the URL.

For databases:

- An instance's address is always `127.0.0.1`. Instances share it, so each needs its own port. Without `Port`, one gets the first free port from 5432. In AWS it is always 5432.
- `BackupRetentionPeriod` is 0 by default, because there are no automated backups. AWS's default is 1.
- `PubliclyAccessible` is false by default. In AWS, that depends on the subnet group.
- `AllocatedStorage` is from 20 to 399 GiB. AWS allows 65,536. Its larger ones come with settings for performance, such as `Iops`, which don't exist here.
- An instance that can't start because `--max-database-memory` was lowered has the status `insufficient-capacity`. AWS has that status too, but for a lack of its own machines.
- `FinalDBSnapshotIdentifier` and every other parameter that isn't in the table of milestone 10 returns `NotImplemented`, which is not an RDS error in AWS.
- There are no snapshots, so DeleteDBInstance needs `SkipFinalSnapshot=True`. Without it, the request is refused rather than deleting data that the caller expected to keep.
- There is no maintenance window. Changing the class or storage needs `ApplyImmediately=True`. AWS would otherwise wait for the window.
- The allocated storage is checked regularly, not enforced on each write, so an instance can briefly exceed it. One that does is stopped, with the status `storage-full`, until its storage is increased.
- A stopped instance stays stopped. AWS starts it again after seven days.
- Connections aren't encrypted. RDS requires TLS by default from PostgreSQL 15.
- An instance has no `DBSubnetGroup`, security groups, parameter groups or tags in answers, because they don't exist here.
- The master user isn't a member of `rds_superuser`, which doesn't exist here. It can create databases and roles, and install only `vector` and the extensions that PostgreSQL trusts.
- Restarting Mini cloud restarts every database.
- CreateDBInstance is authorised only on the instance, not on parameter, option or subnet groups.

For parameters, images and services:

- A `SecureString` isn't encrypted on the disk, like the secret keys of users. Its `KeyId` in answers is `alias/aws/ssm`, but there is no such key. Without `WithDecryption`, its value in answers is a text that says so. AWS returns the encrypted value.
- Only the newest version of a parameter is kept, and its number can't be used to read it. `StringList`, tags, `KeyId`, policies, other tiers and data types, an `AllowedPattern` and filters other than `Name` with `Equals` return `NotImplemented`, which is not a Systems Manager error in AWS.
- DescribeParameters leaves out `LastModifiedUser`.
- The address of a repository is `127.0.0.1:9000/NAME`, or whatever `--host` and `--port` say. In AWS it is on `amazonaws.com`, and uses HTTPS. Docker accepts plain HTTP only from `127.0.0.0/8`. For any other address, it must be told to.
- An immutable tag, scanning, encryption settings, tags, filters and every other operation of ECR return `NotImplemented`, which is not an ECR error in AWS. A repository's `encryptionConfiguration` is left out of answers.
- Docker's protocol can't delete images, list tags or repositories, or mount a layer from another repository. The first three are `UNSUPPORTED`, and clients send the layer instead. Only SHA-256 digests work.
- Docker's protocol can't list what is attached to an image, such as a signature. The answer is 404, which makes clients keep the list under a tag of its own.
- An image that is in a list, such as one for several processors, can be deleted together with that list, in one request.
- Layers that no image uses are removed an hour after the last push to their repository, or whatever `--unused-layer-delay` says. AWS doesn't say when it does so.
- A push that would leave too little free space gets the error `DENIED`, because clients show its message and don't try again.
- `awsvpc` tasks have no network interface, subnets or security groups. AWS requires a `networkConfiguration` for them. Here it is refused, because it would have no effect.
- A task definition must name its network mode. AWS's default is `bridge`, which doesn't exist here.
- `deploymentConfiguration` must ask for a minimum of 0% and a maximum of 100%. AWS's defaults, 100% and 200%, start the new task before stopping the old one.
- A task that can't start because of the memory limit waits, and an event of the service says why.
- `memory` is required for each container. AWS also accepts `memoryReservation`, or a limit for the whole task.
- Tasks have no role of their own, so `taskRoleArn` is refused. A program that uses the API needs a user's access key, as a secret.
- A shared volume belongs to the whole machine, as on an EC2 instance. No API lists or deletes them, so there is a command for it.
- Restarting Mini cloud restarts every service.
- The server pulls images with permissions of its own, as an EC2 instance does, so a task needs no `executionRoleArn` for them.
- Stopped tasks, events and logs of services are kept in memory: the last 10 tasks and 100 events of each service, until the server stops or the service is deleted. AWS keeps stopped tasks for about an hour.
- A task is described with fewer states than AWS has: `PENDING`, `RUNNING`, `STOPPING` and `STOPPED`.
- Health checks in a task definition return `NotImplemented`, and one in an image is ignored.
- Volumes have no limit on their size, and the server doesn't stop services when the disk is nearly full.
- `wait_for_steady_state` isn't supported in `aws_ecs_service`. It needs ListServiceDeployments and DescribeServiceDeployments.

## Facts to build on

Observed from `boto3` 1.45.8 against a plain HTTP endpoint on `localhost`:

- S3 requests use path-style URLs (`/bucket/key`).
- S3 requests send the body's real SHA-256 in `X-Amz-Content-SHA256`, so the signature protects the body. Verify it before acknowledging the write. Over HTTPS, `boto3` can send `UNSIGNED-PAYLOAD` instead.
- After a refusal sent before the body is read, `boto3` reuses the connection unless the response has `Connection: close`, and its next request fails.
- `put_object` sends an `x-amz-checksum-crc32` header by default. Verify it before acknowledging the write.
- `put_object` sends `Expect: 100-continue`.
- `delete_objects` sends `x-amz-checksum-crc32`, not the `Content-MD5` that AWS's documentation asks for. Accept either.
- `bucket.objects.all()` uses ListObjects, and `.delete()` on it uses DeleteObjects.
- `upload_file` splits files of 8 MiB or more into 8 MiB parts, and sends several at once. It creates the upload with `x-amz-checksum-algorithm: CRC32`, and lists each part's CRC32 when completing it. `create_multipart_upload` called directly asks for no checksum, but `upload_part` still sends a CRC32.
- `download_file` fetches large objects as several ranges, each with `If-Match` set to the ETag from HeadObject.
- IAM uses form-encoded POST requests. Lambda uses REST paths with JSON.
- IAM requests don't send `X-Amz-Content-SHA256`, but the signature still covers the body's SHA-256. The server must read the whole body before it can check the signature, so its size is limited.

Observed from OpenTofu 1.13.13 with version 6.75.0 of the `hashicorp/aws` provider:

- With the region `home-1`, the provider signs IAM and Lambda requests for `us-east-1`, and refuses ARNs that contain `home-1`. With `eu-west-2` or `us-east-1`, it signs them for that region.
- S3 requests for objects have an `x-id` query parameter, such as `x-id=PutObject`.
- After creating a bucket, the provider reads its policy, ACL, versioning, encryption and similar settings. It accepts `NotImplemented` as the answer to all of them. For IAM and Lambda, it doesn't.
- State is uploaded with `x-amz-checksum-sha256`, unless `skip_s3_checksum` is set. Terraform 1.17.3 uploads a state of more than 5 MB in parts, whose SHA-256 checksums we don't support, so the guide sets `skip_s3_checksum`. OpenTofu uploads it in one piece. With `use_lockfile`, the lock is an object written with `If-None-Match`.

Signature Version 4 needs the original secret key, so access keys can't be stored as hashes. Restrict the data directory to the server's user.

For databases, from the RDS service description in `boto3`, and from the documentation of AWS and PostgreSQL. None has been tried against real RDS:

- RDS uses form-encoded POST requests and XML answers, like IAM. The version is `2014-10-31`.
- The identifier is stored in lower case and isn't case-sensitive. The password has 8 to 128 printable ASCII characters, without `/`, `"` or `@`.
- Creating an instance is asynchronous. The `db_instance_available` waiter asks every 30 seconds, up to 60 times. It gives up at once on the status `failed`.
- A missing instance is `DBInstanceNotFound` (404). A duplicate is `DBInstanceAlreadyExists` (400), and an operation in the wrong state is `InvalidDBInstanceState` (400).
- PostgreSQL accepts a password that is already a SCRAM verifier, and stores it as it is.
- `pg_basebackup` copies a whole running server, not single databases. PostgreSQL's data files can't be used by another major version.
- PostgreSQL 18 is supported until November 2030, and 19 came out in November 2026.

For databases, from the source of version 6.75.0 of the `hashicorp/aws` provider, and from using it against this server:

- `aws_db_instance` always sends `AutoMinorVersionUpgrade`, `BackupRetentionPeriod`, `CopyTagsToSnapshot`, `DBName`, `DeletionProtection`, `EngineVersion`, `PubliclyAccessible` and `StorageEncrypted` when it creates an instance, and `DeleteAutomatedBackups` when it deletes one. `DBName` and `EngineVersion` are empty if the configuration leaves them out.
- It finds an instance by its `DbiResourceId`, with the filter `dbi-resource-id`. The ID must be `db-` followed by letters and digits, and must never change.
- It sends `ApplyImmediately` and `DeletionProtection` with every change, both false by default. Changing only `apply_immediately` in a configuration sends a ModifyDBInstance that changes nothing, which must succeed.
- `StorageType` must be `gp3` in answers, as is AWS's default. With any other, the provider sends `Iops` with every change of storage.
- `EngineVersion` in answers is the full version, such as `18.1`. The provider then sees no difference from `18`.
- After creating or changing an instance, it waits a minute, and then for the status `available` three times in a row, 10 seconds apart. It accepts `storage-full` while it waits, but gives up on `stopped` and `failed`.
- After deleting one, it gives up on the status `stopped`, `failed` or `rebooting`. So the status must be `deleting` as soon as DeleteDBInstance has answered.

For parameters, images and services, from the service descriptions in `boto3` and the documentation of AWS and Docker. None has been tried against real AWS:

- All three APIs are JSON 1.1 over POST, with the operation in `X-Amz-Target`. The prefixes are `AmazonSSM`, `AmazonEC2ContainerRegistry_V20150921` and `AmazonEC2ContainerServiceV20141113`.
- ECS reads secrets only when a task starts. A changed one needs a new deployment.
- ECS uses the health check in the task definition, and ignores one in the image.
- The password from GetAuthorizationToken is for the user name `AWS`, and is valid for 12 hours.

For the same, from the source of version 6.75.0 of the `hashicorp/aws` provider. None of this has been observed yet:

- For ECS, it also sends `configuredAtLaunch` (false) for each volume, empty lists of `capacityProviderStrategy` and `vpcLatticeConfigurations` with CreateService, and `include` with `TAGS`, `CONFIGURATIONS` and `SETTINGS` when it describes something.
- `aws_ecs_service` always sends `clientToken`, `deploymentConfiguration`, `desiredCount`, `enableECSManagedTags`, `enableExecuteCommand` and `schedulingStrategy`. The defaults for the percentages are AWS's, so every configuration has to set `deployment_minimum_healthy_percent = 0` and `deployment_maximum_percent = 100`. The default for `desired_count` is 0.
- To delete a service, it first sets the desired count to 0. Afterwards it waits for the status `INACTIVE`, so a deleted service must stay visible for a while.
- A missing service is an answer with a failure whose reason is `MISSING`, not an error.
- After creating a cluster, it waits 10 seconds, and then for the status `ACTIVE`.
- Every change to a task definition registers a new one and deregisters the old.
- `aws_ssm_parameter` always sends `AllowedPattern`, which is empty if left out, and `Overwrite`. It reads the value with `WithDecryption`, then the rest with DescribeParameters, and then the tags with ListTagsForResource. When it changes a parameter, it sends the description only if that has changed.
- `aws_ecr_repository` always sends `imageTagMutability`, and `registryId` when it deletes one. After that it asks until the repository is gone.

## Decisions made

- **HTTP framework: Starlette on uvicorn.** uvicorn sends `100 Continue` only when the app starts reading the body, so a bad signature can be refused before the upload. Both are small and pure Python, and the ASGI interface lets the server be replaced. Route on `raw_path`, because Starlette's normal path is already decoded.
- **Region: `home-1`, configurable.** There is only one region, so its name should say where it is. `boto3` accepts any name for S3, IAM and Lambda, but clients must set it. `MINICLOUD_REGION` changes it, which OpenTofu and Terraform need. Requests signed for another region are rejected. Where AWS treats `us-east-1` specially, follow the other regions: re-creating a bucket you own returns 409 `BucketAlreadyOwnedByYou`.
- **Schema version: SQLite's `user_version`.** It is stored in the database file itself and can be read before touching any table. A database from milestone 1 has the value 0.

- **IAM error codes:** AWS's documentation disagrees with itself. The IAM reference lists `UnrecognizedClientException` and `AccessDeniedException`, while the AWS CLI's documentation shows `InvalidClientTokenId` for an unknown key. We return `InvalidClientTokenId` and `AccessDenied`. For a clock that is wrong, the IAM reference has `RequestExpired` and the user guide describes a failed signature check. We return `SignatureDoesNotMatch`. None of these has been checked against real AWS.
- **Nearly full disk: 507 `InsufficientStorage`.** S3 has no such limit, and its list of errors has nothing for it. The closest are `ServiceUnavailable` and `SlowDown`, but both are 503, which `boto3` retries, sending the whole upload again each time. It doesn't retry 507.
- **A backup is one tar file, with a list of SHA-256 checksums at the end.** One that was cut short or changed is recognised, and restoring it is refused. It appears under its name only when it is complete.
- **The server doesn't remove object files during a backup.** The backup command is a separate process, and holds a lock on the data directory. Files that would have been removed wait until it is released. A server from milestone 3 would ignore the lock, so milestone 4 raises the schema version.
- **Containers: rootless Podman.** Access to the Docker socket is equivalent to root on the host, so someone who took over the server would have the whole machine. Rootless Docker avoids that, but its documentation says that it can't run as a system service. Podman has no daemon, and runs as the server's own user. It has three costs:
  - The systemd unit can't have `NoNewPrivileges` or an empty `CapabilityBoundingSet`. Podman needs `newuidmap`, which is a setuid program.
  - In a system service, Podman silently ignores the limits on memory and processes unless the unit has `Delegate=yes` and `DelegateSubgroup=`. The server must check that limits work, and refuse to run functions if they don't.
  - Functions need more installation steps than the rest of the server, so they are optional. Without Podman, everything else still works.
- **A supervisor in each container.** It is the container's first process, and starts the handler in another. It stops the handler after the timeout, keeps the end of its log, and relays API requests from a local port, because `boto3` can't use a Unix socket. It also checks that the limits apply before the handler starts. The server passes its source to the container, so the image holds only Python and `boto3`, and rarely needs rebuilding.
- **Secrets reach a container as input.** Any user of the machine can read a program's arguments, and Podman stores a container's environment variables on the disk.
- **Lambda error codes and types:** AWS's documentation doesn't say what a wrong signature, a damaged zip file, a reserved environment variable or an unusable handler gives. We return `InvalidSignatureException`, `InvalidParameterValueException` for the next two, and the types `Runtime.ImportModuleError`, `Runtime.HandlerNotFound` and `Runtime.MarshalError`. Running out of memory is a `Runtime.ExitError` with `signal: killed`. None of these has been checked against real AWS.
- **Containers have no network.** They reach the API port through a Unix socket, which is the only thing from the host that is mounted besides the function's code. Podman's own networks reach the internet, or need a recent version to block it.
- **How many functions run at once:** 10 by default, changed with `--max-functions`. Invocations and events share the limit. Above it, Invoke returns AWS's 429 `TooManyRequestsException`, and events wait in the queue, which doesn't count as an attempt.
- **Delays between attempts:** one minute, then two, as in Lambda. `--retry-delay` changes the first, and the second is always twice as long.
- **Seeing failed events without the console:** a command, `python -m minicloud failed-events --data-dir DIR`, prints one JSON object for each. AWS has no API for this. The console can also retry and delete them.
- **An attempt cut short because the server stopped** doesn't count as one of the three, because it says nothing about the function.
- **Only `s3:ObjectCreated:*` can be asked for.** Narrower types, such as `s3:ObjectCreated:Put`, are refused with `NotImplemented`. The event itself still says which operation it was.
- **An attempt that fails because this machine can't run functions** doesn't count either, such as when Podman is missing or the disk is full. The event is tried again after the first delay, for as long as it takes. No other event starts a function for up to 5 seconds, so that a long queue doesn't keep the machine busy with attempts that can't succeed.
- **Notification errors: `InvalidArgument`** for filters that overlap, a function that doesn't exist and an ID used twice. AWS says that these are refused, but not with which error. This has not been checked against real S3.
- **Events cross from storage to the queue in two steps.** Storage records an event in the same transaction as the object. The events component copies it to its own database, and only then does storage forget it. That keeps each component's tables to itself, and a crash in between leaves the event in both, which its ID reveals. A backup copies storage first and then the queue, so that no event is lost. It leaves out events that are newer than its copy of storage, because their objects aren't in it.
- **Schedules: EventBridge Scheduler, not EventBridge rules.** AWS calls scheduled rules "a legacy feature" and recommends Scheduler. It has time zones and one-time schedules, and one request creates a schedule. A rule needs a second request for its target, and a Lambda permission, which we don't have.
- **Missed runs: one, as soon as the server is back.** AWS says nothing about this, because Scheduler isn't meant to be down. However many runs a schedule missed, it runs once, for the latest of them, and then continues at its usual times. Skipping them all could lose a nightly job because of a short restart. Running them all could start hundreds at once. `<aws.scheduler.scheduled-time>` in the input tells the function when the run was due. A one-time schedule that was missed runs late. A disabled schedule misses nothing.
- **An `at` time that has already passed runs at once.** AWS says only that this "may" happen when a schedule is enabled again after its time.
- **A schedule's role is checked at every run**, so that taking away a permission works immediately. A refusal counts as a failed attempt. A role that is missing or doesn't trust `scheduler.amazonaws.com` is refused with `ValidationException` when the schedule is stored, and a function's role must trust `lambda.amazonaws.com`. AWS doesn't document the first error, which has not been checked against real AWS.
- **A schedule's function isn't checked** when the schedule is stored, because AWS doesn't mention such a check. If it doesn't exist, the runs end up among the failed events.
- **A schedule and the queue share a database**, so that queuing a run and moving the schedule on to the next time are one transaction. A crash can't lose or repeat a run between the two.
- **Time zones come from the machine's own database**, through Python's `zoneinfo`. This avoids a new dependency, but the machine needs its `tzdata` package.

- **HTML: Jinja2 templates.** It escapes every value by default. Names of objects and logs are untrusted, and with our own escaping one forgotten call would let them run scripts.
- **Uploads in the console: an ordinary form, read with python-multipart.** The console then works without JavaScript. The file must be streamed into storage as it arrives, not first copied to a temporary file.
- **Browser tests: Playwright, with Chromium in a Podman container.** The tests already need Podman, and nothing has to be installed as root. Both are needed only for development.
- **Doc site: MkDocs 1.6, needed only for building.** Its strict mode fails on broken links. MkDocs 2 is an incompatible rewrite, so the version is limited to 1.x. The Markdown files stay ordinary Markdown, so that another tool could replace it.
- **Addresses:** the console is at `/console/` and the doc site at `/docs/`, both on the management port. `/` remains a 404.
- **The site is built by `make docs`** into `site/`, which git ignores. The server finds it with `--docs-dir DIR`. Without that option, `/docs/` is a 404. The operations guide builds the site as part of "Installing".
- **Which Markdown files are in the site:** `README.md`, `SPEC.md`, `PROGRESS.md`, `CLAUDE.md` and everything in `docs/`. The README links to all of the others, and a link to a missing page fails the build.
- **Sessions are kept in memory**, so restarting the server signs everyone out. The cookie holds only a random ID, and scripts and other sites can't use it. A session ends after 12 hours, when the person signs out, or as soon as its access key is deleted.
- **Only long-term access keys can sign in**, which are the admin's and those of users. A function's temporary ones can't.
- **The console needs the same permission as the API** for what a page shows or does, such as `s3:ListAllMyBuckets` for the list of buckets. Buttons are shown to everyone, and a refusal is a 403 page that names the missing action. If only part of a page is refused, the rest is shown.
- **Logs and failed events have no API here**, so these use the actions of CloudWatch Logs. The log group of a function is `/aws/lambda/NAME`, as in AWS.

  | To | Action | Resource |
  |---|---|---|
  | View a function's logs and its failed events | `logs:FilterLogEvents` | `arn:aws:logs:REGION:000000000000:log-group:/aws/lambda/NAME` |
  | Retry a failed event | `lambda:InvokeFunction` | The function |
  | Delete a failed event | `logs:DeleteLogStream` | `arn:aws:logs:REGION:000000000000:log-group:/aws/lambda/NAME:log-stream:EVENT-ID` |

  The list of failed events leaves out those of functions whose logs the person may not view.
- **Recent logs: the last 4 KB of each of a function's last 50 invocations**, whether they came from Invoke or an event. They are kept across restarts, and deleted with the function. More than 4 KB would need a different way to get logs out of a container.
- **The value of an environment variable is never shown**, only its name, because it may be a secret.
- **Retrying an event gives it three new attempts.** It leaves the list at once, and comes back if they all fail.
- **Deleting an object or a failed event asks for confirmation** on a page of its own, because neither can be undone.
- **A form is accepted only from the console's own pages**, which its `Origin` header shows. A cookie that is limited to the same site isn't enough, because browsers count every port of a machine as one site. A bucket or another program there could then act for the person who is signed in.
- **Nothing that is downloaded is displayed.** Every object is sent as an unknown type and as a file to save. Otherwise, a page stored in a bucket could act for whoever opens it.

For databases:

- **PostgreSQL in rootless Podman**, for the same reasons as functions. The code that runs Podman is a shared module, because components can't use each other's internals.
- **Databases stop and start with the server.** The alternative is a systemd unit for each, which survives restarts of Mini cloud. That needs a way for an unprivileged server to manage units, and wouldn't work when it is run by hand. On a normal stop, PostgreSQL gets time to shut down cleanly, so the unit's `TimeoutStopSec` allows 45 seconds for it. `upgrade.sh` waits up to a minute for the health check, so that must not wait for the databases to start.
- **Database ports stay on `127.0.0.1`**, also when `--host` is a Tailscale address. Connections aren't encrypted by PostgreSQL, and the firewall rules cover only the ports of the server. Programs on other machines can forward a port through SSH.
- **Never two servers on one database.** After a crash, the old container must be gone before a new one starts on the same files, or they could be corrupted. PostgreSQL's own lock file can't be relied on between containers, so every container first takes a `flock` on a file beside the data, and keeps it for as long as any of its processes lives. The container's name is also always the same for a data directory, so Podman refuses a second one. Database containers need a label of their own, because functions remove every container with theirs at startup.
- **Database containers have no network either.** PostgreSQL listens on a Unix socket in a mounted directory, and the server passes connections on from the port. In a function's container, the supervisor does the same, as it does for the API. This keeps databases off the internet, but all traffic goes through Python. With `pgbench` on this machine, one client's transactions took 0.153 ms instead of 0.073 ms, and 16 clients together were no slower than without it.
- **The password is never stored.** The server works out the SCRAM verifier when the request arrives, and keeps only that. Python's standard library is enough.
- **Functions can reach every database port**, but still need a password. AWS would use security groups.
- **Backups use `pg_basebackup`** for running instances, and a copy of the files for stopped ones. The backup command can't find the server's containers, so it asks the server for each copy, through a Unix socket in the data directory. An instance is one tar file in the backup. The server unpacks it when it next starts the instance. An instance that is still being created is left out. The copy is written beside the backup first, because the archive needs to know its size, so a backup temporarily needs more space. The operations guide says how much, also for off-site backups.
- **One major version: 18.** 19 is only weeks old. Minor updates come with a newer image, which `build-runtime --update` fetches. `upgrade.sh` doesn't use `--update`, so it builds only images that are missing. A later Mini cloud that moves to another major version must still run 18, or refuse to start those instances. It must never open their files with the wrong version.
- **A limit on total memory**, set with `--max-database-memory` and 2 GiB by default. Beyond it, creating, starting or enlarging an instance returns `InsufficientDBInstanceCapacity`.
- **A nearly full disk stops databases** before it is completely full, with the status `storage-full`. They stop at half of `--min-free-mib` and start again at three quarters, so that uploads, which stop at all of it, can't stop databases. Making them read-only isn't enough, because any client can turn that off.
- **A database that keeps crashing** is restarted after 1, 2, 4 and 8 seconds. After five failures in a row its status is `failed`. Its files are kept, and it is tried again when the server next starts.
- **pgvector is part of the database image, and marked as trusted** in its control file. That is PostgreSQL's own way to let someone who isn't a superuser install an extension. RDS uses `rds_superuser` instead.
- **The files belong to one of the container's own users**, and to the server's group, which may read but not change them. Mapping that user to the server's own would be simpler, but would give an attacker who escapes the container everything that the server has. Deleting the files needs `podman unshare`.
- **The server's own role is `rdsadmin`**, as in RDS. Only processes inside the container can use it, without a password. Everyone else needs one. It connects to a database of its own, also called `rdsadmin`. The owner of a database can change what names in it mean, so in one of its own, the master user could make the server run anything.
- **RDS errors that AWS doesn't document:** a port that is taken is `InvalidParameterValue`. A delete without `SkipFinalSnapshot`, a change of the class or storage without `ApplyImmediately`, and an unknown version are `InvalidParameterCombination`. A missing permission is `AccessDenied`, and a wrong signature or unknown key is the same as in IAM. None of these has been checked against real AWS.
- **`aws_rds_instance_state` isn't supported.** Judging by its source, version 6.75.0 of the provider can stop an instance but not start it again, because it first waits for the instance to be available.
- **Test clients: psycopg and pg8000**, only for development. The second is written in Python alone, so it works in a function. The server itself uses `psql` in the container.

For parameters, images and services, before any of it was built:

- **ECS, not EC2.** recipe-store is a container already. EC2's API comes with networks, subnets, security groups, disks and images, all of which the provider reads, and the server would need control over virtual machines, which through libvirt amounts to root.
- **Rootless Podman here too**, for the same reasons as functions and databases.
- **Only services that suit it.** Home Assistant, UpSnap and Omada were considered, and stay outside. The [gap analysis](#gap-analysis-running-this-machines-services) says why. Taking them in would mean giving containers the machine's own network, which breaks the isolation that everything else here relies on.
- **Parameter Store, not Secrets Manager.** ECS accepts both. Parameter Store's API is smaller, and also holds settings that aren't secret.
- **Errors of parameters where AWS's documentation doesn't name one.** Names that aren't valid get `ValidationException`, also when reading. LocalStack's tests, which are checked against AWS, expect that for `//`. So do values that are empty, too long or have `{{` and `}}`, and a new parameter without a type. This has not been checked against real AWS.
- **A parameter's type can change** with `Overwrite`, as the user guide says and the provider needs, although `HierarchyTypeMismatchException` in the API reference suggests otherwise. A description that is left out stays.
- **GetParameters refuses the whole request** if one of the parameters isn't allowed. AWS says only that it checks each of them.
- **`a` and `/a` are two parameters with one ARN,** because AWS leaves out the `/` there. A policy can't tell them apart, and the ARN finds `a` if both exist.
- **A registry of our own, not GitHub's.** Otherwise, deploying a program built on this machine needs the internet and an account elsewhere. It is also the part that could most easily be left out: recipe-store is the only service that needs it.
- **The registry's passwords aren't stored.** Each names its access key and when it expires, and has an HMAC made with that key's secret. So it survives a restart, and stops working when the key is deleted.
- **Uploads of layers that aren't finished are forgotten in a restart.** Docker and Podman never continue them from another connection, but start the layer again.
- **Errors of ECR that AWS doesn't document:** a wrong signature is `InvalidSignatureException`, as in Lambda. A `maxResults` together with names, and an `imageId` without a tag and digest, are `InvalidParameterException`. None has been checked against real AWS.
- **Tailscale stays a sidecar**, as it is today. It gives each service a name and a certificate, so Mini cloud needs neither HTTPS nor a load balancer. Its configuration file is written by the container's command from an environment variable, because there are no bind mounts.
- **Services stop and start with the server**, like databases. `TimeoutStopSec` allows for the longest `stopTimeout`, 120 seconds, and is 180 seconds in all.
- **Volumes are copied while their task is paused.** No program can write in the meantime, so the copy is what the disk would hold after a power cut, from which SQLite recovers. Stopping the service would interrupt it for longer.
- **An image is looked up only for a new deployment.** With tags such as `latest`, a restart could otherwise change the version by surprise, or fail while the internet is down.
- **Logs: the last 1 MB of each container**, in the console only, with the same permissions as those of functions. The log group is `/ecs/FAMILY`.
- **AccessDeniedException is 400 for ECS.** The pages of its operations say so, and that of the common errors says 403. Other errors that AWS doesn't document for a case: a taken name of a service, deleting a service that still has a desired count without `force`, and a task that doesn't exist are `InvalidParameterException`, and a bad or unknown task definition is `ClientException`. None has been checked against real AWS.
- **The addresses of the machine are looked up every 5 seconds,** and blocked in the network of each task. For that long, a task could reach a new address, which matters only if the server listens on all of them. All ports of the machine are closed, not only the management port, because nothing in a task needs the others.
- **Logs and stopped tasks of services stay in memory.** Writing every line to the disk would wear it out for something that is only looked at when a service fails.
- **Secrets go through `podman secret`,** because what is in the environment of `podman create` could be read in its arguments or with `podman inspect`. Podman keeps them in a file that only the server's user may read until the task ends.
- **A new volume starts with what the image has in its place,** and the same owner, as in Docker. Otherwise, a program that doesn't run as root couldn't write to it.
- **Backups of a stopped server read volumes with `podman unshare`** and a new, empty storage for Podman, since their files belong to users of the containers. The command has no access to the server's own containers. `unshare` doesn't work on Ubuntu, which restricts it with AppArmor. If the server was killed and hasn't started again, its containers may still be writing, and nothing notices.
- **The systemd unit gives Podman `/run/user/65535`** for the files that it needs while it runs. Ubuntu's AppArmor profile for pasta, which connects services to the internet, only allows networks in directories such as that one. No user can have this number. The directory has to be a real one, not only one that the service sees, because commands such as `build-runtime` run outside it and share a namespace with the server's Podman. Changing the profile would need another step on each machine, again after its updates.
- **`remove-volume` is a command of its own,** because no API of AWS would do it. It moves the volume away first, so it can work while the server runs.
- **`import-volume` only checks the file and copies it.** It gives the volume the name that a restored backup has, so the first task to use it unpacks it, and backups before then contain it. A container has to unpack it, because the files belong to users of the containers. What could fail then is refused at once: devices, owners above 65,535, paths that lead outside, and a file that was cut short. It is also refused while a service that should be running names the volume, because that would create it with other files.
- **No bind mounts, added capabilities or privileged containers.** Each would let whoever may register a task definition go around the other limits.

For deployment:

- **Someone runs one command on the server.** GitHub gets no access to it. A self-hosted runner could be used by anyone who opens a pull request, because the repository is public. A timer on the server could be added later, but would stop everything and change the format of the data while nobody is there.
- **Each version has a directory of its own, and `/opt/minicloud` is a link.** So a new version is complete before the old one stops, and going back needs no installation and no internet. Replacing the files in place left a time in which systemd could start a version that was only partly installed.
- **Going back is automatic only if the format of the data is unchanged.** `check-upgrade` compares every component's version, and the list of components. Milestones 10 to 13 added components without raising any version, so an older server would open the data and leave them out of its backups.
- **The new version's own script does most of the work,** so a new step applies to the release that brings it.
- **The smoke test is tried before the upgrade too.** What didn't work then can't fail the upgrade, so a broken server can still be repaired by a newer version.
- **No staging copy.** It would need as much space again, and would deliver real events, run real schedules and start real services.
