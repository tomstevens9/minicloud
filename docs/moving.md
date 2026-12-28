# Moving a web app from Docker Compose

This moves a web app with a PostgreSQL database, a volume and [Tailscale](https://tailscale.com/) from Docker Compose to Mini cloud. It keeps its data and its address, and the old containers stay until you are sure.

**The app is down from step 4 to step 6**, usually for a few minutes. Try the steps once with a copy of the data before you rely on them.

## What becomes what

| Docker Compose | Mini cloud |
|---|---|
| The PostgreSQL container | A [database](databases.md), with PostgreSQL 18 |
| A password or key in `.env` | A [parameter](parameters.md) |
| `build` | An [image](images.md) that you push |
| The other containers | One [service](services.md), in which they reach each other on `127.0.0.1` |
| A named volume | A shared volume with the same files |
| A directory of the machine that is mounted | A shared volume too. Services can't use the machine's own files |
| `ports` | Nothing. [Only the containers of a service can reach it](services.md#what-a-container-can-reach), so Tailscale has to be one of them |
| `depends_on` and `healthcheck` | Nothing. A container that ends because something isn't ready yet is started again |
| `restart: unless-stopped` | What services do anyway |

This is the example:

```yaml
services:
  db:
    image: pgvector/pgvector:pg17
    environment:
      POSTGRES_USER: recipes
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: recipes
    volumes:
      - database:/var/lib/postgresql/data
  web:
    build: .
    command: sh -c "alembic upgrade head && uvicorn app:app --host 0.0.0.0 --port 8000"
    environment:
      DATABASE_URL: postgresql://recipes:${POSTGRES_PASSWORD}@db:5432/recipes
      API_KEY: ${API_KEY}
      UPLOAD_DIR: /data/uploads
    volumes:
      - photos:/data/uploads
  tailscale:
    image: tailscale/tailscale:stable
    hostname: recipes
    environment:
      TS_AUTHKEY: ${TS_AUTHKEY}
      TS_STATE_DIR: /var/lib/tailscale
    volumes:
      - tailscale:/var/lib/tailscale
volumes:
  database:
  photos:
  tailscale:
```

## 1. Prepare

[Install the server](operations.md#installing), with [what containers need](operations.md#running-functions). It can be on the same machine as Docker, or in a virtual machine.

**Measure the memory** while the app is in use, because each container gets a fixed limit, and is stopped if it needs more:

```bash
docker stats --no-stream
```

- Give each container of the app its share in `memory` below, with room to spare. If they need more than 1,024 MiB together, [set](operations.md#configuring) `--max-service-memory`.
- The smallest database, `db.t4g.micro`, may use up to 1 GiB. The server and its system need a few hundred MiB more. A virtual machine with 2 GiB is too small for all of it.

**If the server is on another machine, or in a virtual one,** forward its ports, and leave this running until you have finished:

```
ssh -N -L 9000:127.0.0.1:9000 -L 9001:127.0.0.1:9001 -L 15432:127.0.0.1:5432 YOU@THE-MACHINE
```

Docker, OpenTofu and Terraform then work as if the server were on your own machine. Without this, Docker would refuse to push, because it accepts plain HTTP only from `127.0.0.1`, and databases accept no connections from other machines. The database is on port 15432 here, in case the old one uses 5432.

## 2. Describe the app

Follow [Using OpenTofu or Terraform](terraform.md) first, for the `terraform` and `provider` blocks. Then add this:

```hcl
variable "running" {
  description = "Whether the app runs here. Its old containers must be stopped first."
  type        = bool
  default     = false
}

variable "image" {
  default = "127.0.0.1:9000/recipe-store:1"
}

variable "tailscale_image" {
  default = "docker.io/tailscale/tailscale:stable"
}

variable "password" {
  type      = string
  sensitive = true
}

variable "api_key" {
  type      = string
  sensitive = true
}

resource "aws_ecr_repository" "recipe_store" {
  name = "recipe-store"
}

resource "aws_db_instance" "recipes" {
  identifier          = "recipes"
  engine              = "postgres"
  engine_version      = "18"
  instance_class      = "db.t4g.micro"
  allocated_storage   = 20
  db_name             = "recipes"
  username            = "recipes"
  password            = var.password
  port                = 5432
  skip_final_snapshot = true
  apply_immediately   = true
}

resource "aws_ssm_parameter" "database_url" {
  name             = "/recipe-store/database-url"
  type             = "SecureString"
  value_wo         = "postgresql://recipes:${var.password}@127.0.0.1:${aws_db_instance.recipes.port}/recipes"
  value_wo_version = 1
}

resource "aws_ssm_parameter" "api_key" {
  name             = "/recipe-store/api-key"
  type             = "SecureString"
  value_wo         = var.api_key
  value_wo_version = 1
}

resource "aws_iam_role" "recipe_store" {
  name = "recipe-store"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "recipe_store" {
  name = "secrets"
  role = aws_iam_role.recipe_store.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "ssm:GetParameters"
      Resource = [aws_ssm_parameter.database_url.arn, aws_ssm_parameter.api_key.arn]
    }]
  })
}

resource "aws_ecs_cluster" "home" {
  name = "home"
}

resource "aws_ecs_task_definition" "recipe_store" {
  family                   = "recipe-store"
  network_mode             = "awsvpc"
  requires_compatibilities = ["EC2"]
  execution_role_arn       = aws_iam_role.recipe_store.arn

  container_definitions = jsonencode([
    {
      name        = "web"
      image       = var.image
      essential   = true
      memory      = 512
      command     = ["sh", "-c", "alembic upgrade head && exec uvicorn app:app --host 127.0.0.1 --port 8000"]
      environment = [{ name = "UPLOAD_DIR", value = "/data/uploads" }]
      secrets = [
        { name = "DATABASE_URL", valueFrom = aws_ssm_parameter.database_url.arn },
        { name = "API_KEY", valueFrom = aws_ssm_parameter.api_key.arn },
      ]
      mountPoints = [{ sourceVolume = "photos", containerPath = "/data/uploads" }]
    },
    {
      name       = "tailscale"
      image      = var.tailscale_image
      essential  = true
      memory     = 128
      entryPoint = ["sh", "-c"]
      command    = ["printf %s \"$SERVE_CONFIG\" > /tmp/serve.json && exec /usr/local/bin/containerboot"]
      environment = [
        { name = "TS_HOSTNAME", value = "recipes" },
        { name = "TS_STATE_DIR", value = "/var/lib/tailscale" },
        { name = "TS_USERSPACE", value = "true" },
        { name = "TS_SERVE_CONFIG", value = "/tmp/serve.json" },
        { name = "SERVE_CONFIG", value = jsonencode({
          TCP = { "443" = { HTTPS = true } }
          Web = { "$${TS_CERT_DOMAIN}:443" = { Handlers = { "/" = { Proxy = "http://127.0.0.1:8000" } } } }
        }) },
      ]
      mountPoints = [{ sourceVolume = "tailscale", containerPath = "/var/lib/tailscale" }]
    },
  ])

  volume {
    name = "photos"
    docker_volume_configuration {
      scope         = "shared"
      autoprovision = true
    }
  }

  volume {
    name = "tailscale"
    docker_volume_configuration {
      scope         = "shared"
      autoprovision = true
    }
  }
}

resource "aws_ecs_service" "recipe_store" {
  name            = "recipe-store"
  cluster         = aws_ecs_cluster.home.id
  task_definition = aws_ecs_task_definition.recipe_store.arn
  launch_type     = "EC2"
  desired_count   = var.running ? 1 : 0

  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  depends_on = [aws_iam_role_policy.recipe_store]
}
```

- **Serve what was served before.** This serves the app with HTTPS at `https://recipes.YOUR-TAILNET.ts.net`. If its address was `http://recipes:8000` until now, use `TCP = { "8000" = { HTTP = true } }` and the name `"$${TS_CERT_DOMAIN}:8000"` instead.
- Tailscale needs no key, because it keeps its old state. That is only so if the old container had `TS_STATE_DIR` in a volume. If not, it needs a new key, as in the [guide to services](services.md#a-web-app-with-a-database), and gets another name until you remove the old device.
- Keep `running` as `false` for now. The app would otherwise start without its data, and create the volumes itself.

Set `TF_VAR_password` and `TF_VAR_api_key` in the environment, and create everything:

```bash
tofu init
tofu apply
```

## 3. Push the image

[Sign in](images.md#pushing-and-pulling) with Docker, and then:

```bash
docker build --tag 127.0.0.1:9000/recipe-store:1 .
docker push 127.0.0.1:9000/recipe-store:1
```

## 4. Stop the old app and copy its data

Run this where Docker is, in the directory of `compose.yaml`. Everything but the database stops first, so that nothing changes any more:

```bash
umask 077
docker compose stop web tailscale
docker compose exec -T db pg_dump --username=recipes --format=custom --no-owner --no-acl recipes > recipes.dump
for volume in photos tailscale; do
  docker run --rm --volume "$(basename "$PWD")_$volume:/volume:ro" postgres:18 \
    tar --create --numeric-owner --directory=/volume . > "$volume.tar"
done
```

Compose puts the project's name in front of a volume's, which is that of the directory unless you have set another. **If the name is wrong, Docker creates an empty volume** without a warning, so look at what is in the files:

```bash
tar --list --verbose --file photos.tar | head
tar --list --verbose --file tailscale.tar
```

The second one should have `tailscaled.state`. `tailscale.tar` lets whoever has it take the place of the app in your network.

## 5. Bring the data in

**The database.** The image of PostgreSQL has `pg_restore`. Leave out `15432` if you didn't forward the port, and use `5432`:

```bash
PGPASSWORD="$TF_VAR_password" docker run --rm --interactive --network=host --env PGPASSWORD postgres:18 \
  pg_restore --host=127.0.0.1 --port=15432 --username=recipes --dbname=recipes \
  --no-owner --no-acl --exit-on-error --single-transaction < recipes.dump
```

If anything goes wrong, this changes nothing, and can be repeated.

**The volumes.** Copy the files to the machine that the server runs on:

```
scp photos.tar tailscale.tar YOU@THE-MACHINE:
```

There, as root, in the directory that has them now:

```bash
for volume in photos tailscale; do
  install -o minicloud -g minicloud -m 600 "$volume.tar" "/var/lib/minicloud/$volume.tar"
  (cd / && runuser -u minicloud -- /opt/minicloud/.venv/bin/python -m minicloud import-volume --data-dir /var/lib/minicloud "$volume" "/var/lib/minicloud/$volume.tar")
  rm "/var/lib/minicloud/$volume.tar"
done
```

- The names are those in the task definition. Each file keeps its owner, by number.
- **A volume that exists already isn't replaced.** If you try again, [remove it](operations.md#removing-a-volume) first.
- The file mustn't be compressed. It needs twice its size on the disk until the app has started.

## 6. Start it

**The old Tailscale container must be stopped,** because two with the same state disturb each other. Then:

```bash
tofu apply -var=running=true
```

Make `true` the default of `running` afterwards, or the next `apply` stops the app. The page of the service in the [console](../README.md#console) shows whether it runs, and what its containers have written. Open the app at its old address, and compare: how many entries there are, the newest one, and a few photos.

Remove the copies in both places, because they contain secrets:

```bash
rm recipes.dump photos.tar tailscale.tar
```

## Going back

The old containers and volumes are still there. Stop the new app, and start them again:

```bash
tofu apply -var=running=false
docker compose start
```

**Whatever was added since then is only in Mini cloud.** To keep it, enter it again, or copy the data back in the same way. That needs `pg_dump` of PostgreSQL 18, and an older server may not accept everything in the result.

## Once you are sure

1. [Set up off-site backups](operations.md#backing-up-off-site), and [restore one](operations.md#restoring) on another machine. **Stop the app here first, or disconnect that machine,** because the copy has the same Tailscale state and would take its place.
2. Use the app for a week or so.
3. Remove the old containers with `docker compose down`. Their volumes stay. `docker compose down --volumes` deletes them too, for good.
