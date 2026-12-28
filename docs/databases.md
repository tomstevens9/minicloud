# Databases

Mini cloud runs PostgreSQL 18, managed through part of Amazon RDS's API. Each database instance has a container and a port of its own on `127.0.0.1`. Any PostgreSQL client can use it.

## Creating one

You need [Podman](https://podman.io/docs/installation) 5 or later, and the image that databases run in. If you haven't built it for [functions](../README.md#functions) already, build it once. On a machine where the server runs as a service, follow [Running functions](operations.md#running-functions) instead.

```bash
uv run python -m minicloud build-runtime
```

While the server from the [quickstart](../README.md#quickstart) runs, this creates an instance and waits until it can be used. Save it as `database.py`, and run it like `example.py`:

```python
import os
import secrets

import boto3

rds = boto3.client(
    "rds",
    endpoint_url="http://127.0.0.1:9000",
    region_name="home-1",
    aws_access_key_id=os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
)
password = secrets.token_urlsafe(24)
rds.create_db_instance(
    DBInstanceIdentifier="recipes",
    DBInstanceClass="db.t4g.micro",
    Engine="postgres",
    AllocatedStorage=20,
    MasterUsername="recipes",
    MasterUserPassword=password,
    DBName="recipes",
)
rds.get_waiter("db_instance_available").wait(DBInstanceIdentifier="recipes")
[instance] = rds.describe_db_instances(DBInstanceIdentifier="recipes")["DBInstances"]
port = instance["Endpoint"]["Port"]
print(f"postgresql://recipes:{password}@127.0.0.1:{port}/recipes")
```

It prints an address with the password, which `psql` and most other clients accept. The server keeps only a hash of the password, so it can't show it again.

- **The class sets the limits.** All of them have two CPUs:

    | Class | Memory | Connections |
    |---|---|---|
    | `db.t4g.micro` | 1 GiB | 112 |
    | `db.t4g.small` | 2 GiB | 225 |
    | `db.t4g.medium` | 4 GiB | 450 |

- **All running instances together may have 2 GiB of memory,** unless you set `--max-database-memory`. Beyond that, creating or starting one returns `InsufficientDBInstanceCapacity`.
- `AllocatedStorage` is from 20 to 399 GiB. It is a limit, and nothing is reserved. An instance that exceeds it is stopped, with the status `storage-full`, until you increase it. It can't be reduced.
- Without `Port`, an instance gets the first free one from 5432. Set it if the port must not depend on what else is running.
- The master user can create databases and roles, and install the extensions that PostgreSQL trusts, but isn't a superuser. `CREATE EXTENSION vector` installs [pgvector](https://github.com/pgvector/pgvector).
- Someone who may use the API needs permissions such as `rds:CreateDBInstance` on `arn:aws:rds:home-1:000000000000:db:recipes`. Inside a database, only PostgreSQL's own roles count.

## Using it from a function

A function connects to the same address and port as a program on this machine. Put a client that is written in Python alone in its zip file, such as `pg8000` with what it depends on, and the password in its environment variables. Anyone who may use `lambda:GetFunction` can read those.

## With OpenTofu or Terraform

Follow [Using OpenTofu or Terraform](terraform.md) first, for the `terraform` and `provider` blocks. Then add this:

```hcl
variable "password" {
  type      = string
  sensitive = true
}

resource "aws_db_instance" "recipes" {
  identifier     = "recipes"
  engine         = "postgres"
  engine_version = "18"
  instance_class = "db.t4g.micro"

  allocated_storage = 20

  db_name  = "recipes"
  username = "recipes"
  password = var.password
  port     = 5432

  skip_final_snapshot = true
  apply_immediately   = true
}
```

`TF_VAR_password` in the environment sets the password.

- **`skip_final_snapshot` must be `true`,** because there are no snapshots. Otherwise `destroy` is refused. **`destroy` deletes the data for good.** Make a [backup](operations.md#backing-up) first.
- **`apply_immediately` must be `true`** to change the class or the storage, because there is no maintenance window. Changing the class restarts the database.
- **`engine_version` should be `18`,** not a minor version such as `18.7`. Otherwise, a newer image shows up as a change in every plan.
- **The state contains the password in plain text.** To keep it out, replace `password` with `password_wo = var.password` and `password_wo_version = 1`, and increase the version whenever you change the password. This needs version 1.11 or later of either tool, and `ephemeral = true` in the variable.
- The provider waits for more than a minute after each change, even if the database is ready sooner.

`aws_rds_instance_state`, snapshots, replicas, parameter groups, subnet groups and tags don't work.

## Looking after it

- `modify_db_instance` changes `MasterUserPassword`, `DBInstanceClass` and `AllocatedStorage`. The last two need `ApplyImmediately=True`. AWS's rule applies here too: storage grows by at least 10%.
- `stop_db_instance` stops an instance until you start it again. It then uses no memory.
- `delete_db_instance` needs `SkipFinalSnapshot=True`, and deletes the data for good.
- **Restarting the server restarts every database,** which disconnects its clients. They should connect again by themselves.
- The [backup command](operations.md#backing-up) includes every database. It copies whole instances, which only the same major version of PostgreSQL can read. `pg_dump` works too.
- [Databases](operations.md#databases) in the operations guide says how to get security updates, and what to do when one doesn't start.

## Moving a database in

`pg_dump` and `pg_restore` move a database from another PostgreSQL, also an older one. Leave out who owns what, because those roles don't exist here:

```
pg_dump --format=custom --no-owner --no-acl --file=recipes.dump THE-OLD-DATABASE
pg_restore --no-owner --no-acl --dbname=postgresql://recipes:PASSWORD@127.0.0.1:5432/recipes recipes.dump
```

[Moving a web app from Docker Compose](moving.md) shows this without installing PostgreSQL, and with the server in a virtual machine.

## Limitations

- **Connections aren't encrypted,** and are possible only from the machine itself and from functions. To use a database from another machine, forward its port with `ssh -N -L 5432:127.0.0.1:5432 YOU@THE-MACHINE`.
- **Any function can reach every database's port,** as can any program on the machine. The password is what protects it.
- Storage is checked every 10 seconds, so an instance can briefly exceed its limit.
- If the disk is nearly full, all databases stop until there is space again. This happens at half of `--min-free-mib`, so uploads are refused first.
- "Differences from AWS" in [SPEC.md](../SPEC.md#differences-from-aws) has the full list.
