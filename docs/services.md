# Services

Mini cloud keeps containers running, through part of Amazon ECS's API. A service is one program, such as a web app, with everything that has to run beside it. It starts with the server, and starts again if it fails.

It needs what [Running functions](operations.md#running-functions) in the operations guide installs. On your own machine, install Podman, and run this once:

```bash
uv run python -m minicloud build-runtime
```

## The parts

| Part | What it is |
|---|---|
| Task definition | The containers that belong together: their images, memory, variables, secrets and volumes. Each change makes a new revision |
| Service | Keeps one task running from a task definition, or none |
| Task | The containers while they run. They share a network of their own, and reach each other on `127.0.0.1` |
| Cluster | A name for a group of services |

To move an app that runs in Docker Compose already, see [Moving a web app](moving.md).

## A web app with a database

Follow [Using OpenTofu or Terraform](terraform.md) first, for the `terraform` and `provider` blocks. This runs a web app with a [database](databases.md), a [secret](parameters.md), a volume for its photos, and [Tailscale](https://tailscale.com/) beside it, which gives it a name and a certificate in your own network:

```hcl
variable "image" {
  default = "127.0.0.1:9000/recipe-store:latest"
}

variable "tailscale_image" {
  default = "docker.io/tailscale/tailscale:stable"
}

variable "language" {
  default = "en"
}

variable "password" {
  type      = string
  sensitive = true
}

variable "tailscale_key" {
  type      = string
  sensitive = true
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

resource "aws_ssm_parameter" "tailscale_key" {
  name             = "/recipe-store/tailscale-key"
  type             = "SecureString"
  value_wo         = var.tailscale_key
  value_wo_version = 1
}

# What may read the secrets when a task starts. The program itself has no permissions.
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
      Resource = [aws_ssm_parameter.database_url.arn, aws_ssm_parameter.tailscale_key.arn]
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
      memory      = 256
      environment = [{ name = "LANGUAGE", value = var.language }]
      secrets     = [{ name = "DATABASE_URL", valueFrom = aws_ssm_parameter.database_url.arn }]
      mountPoints = [{ sourceVolume = "photos", containerPath = "/data" }]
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
      secrets     = [{ name = "TS_AUTHKEY", valueFrom = aws_ssm_parameter.tailscale_key.arn }]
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
  desired_count   = 1

  # The old task has to stop before a new one can use the same volumes.
  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100

  depends_on = [aws_iam_role_policy.recipe_store]
}
```

[Push the image](images.md#pushing-and-pulling) before `tofu apply`, and set `TF_VAR_password` and `TF_VAR_tailscale_key` in the environment. `apply` doesn't wait for the task to run. If something is wrong with it, the page of the service in the [console](../README.md#console) says what, and has the logs.

**The state contains the database's password in plain text.** [Databases](databases.md#with-opentofu-or-terraform) says how to keep it out.

## What a container can reach

- The other containers of its task, on `127.0.0.1`.
- This server's API on `127.0.0.1:9000`, or whatever `--port` says, and databases on `127.0.0.1` with their own ports.
- The internet, and other machines in your network.
- Not this machine: none of its addresses, and so not the console.

Nothing outside the task can connect to it, not even programs on this machine. That is why the example has Tailscale beside the web app. A `portMappings` is accepted, but only describes the container.

A program that uses the API needs a user's [access key](../README.md#users-and-permissions), as secrets, and `AWS_ENDPOINT_URL=http://127.0.0.1:9000`. `taskRoleArn` isn't supported.

## Images

- Names without an address, such as `postgres:18`, are Docker's own. Images from this server start with its address, as in [Images](images.md).
- **A new deployment looks for a newer image,** and every restart of the task after that uses the same one, also without the internet. If the registry can't be reached, a deployment uses the image that is already on the machine, and an event of the service says so.
- **To run a newer image with the same tag,** such as `latest`, ask for a new deployment, because neither tool can see the difference. With the client `ecs`, made like the one in [Images](images.md#creating-a-repository):

```python
ecs.update_service(cluster="home", service="recipe-store", forceNewDeployment=True)
```

- With a tag for each version, change `var.image` instead. The tools then make a new revision.
- **To go back,** deploy the older version in the same way: apply the old tag, or name the older image by its digest, as in `127.0.0.1:9000/recipe-store@sha256:…`.
- Replaced images stay on the machine until you [remove them](operations.md#services).

## Volumes

- **A volume with `scope = "shared"` stays** when its task, its service and everything else is deleted. All services on the machine that use the same name share the files. It is in [backups](operations.md#backing-up). The operations guide says [how to create one from files](operations.md#importing-a-volume), and [how to remove one](operations.md#removing-a-volume).
- Any other volume is new for each task, and removed with it. So is whatever a container writes outside its volumes.
- A new volume starts with what the image has in its place, with the same owner, as in Docker.
- Volumes have no limit on their size, and can fill the disk.
- Files and directories of the machine can't be mounted. The example shows how to pass a file in a variable instead.

## When something fails

- If an `essential` container ends, the whole task stops, and the service starts a new one. It waits a second before the first time, then twice as long after each failure, and never more than 5 minutes. A task that has worked for a minute starts this from the beginning.
- A container that needs more than its `memory` is stopped, with the exit code 137.
- All containers together may have 1,024 MiB of memory. [Set](operations.md#configuring) `--max-service-memory` to change this. A task that would need more waits, and an event of its service says so.
- The console shows the last 10 tasks of each service, why they stopped, and the last 1 MB that each container has written. **These are forgotten when the server stops.**
- When a task stops, each container gets SIGTERM, and `stopTimeout` seconds, 30 by default, to end by itself.

## Limitations

- A service has one task or none, and no load balancer. While a new version starts, the old one has stopped already.
- **Restarting the server restarts every service.** They start after the databases.
- Health checks, scheduled tasks, `docker exec` through the API, tags, and waiting with `wait_for_steady_state` don't work.
- Someone who may register task definitions and create services can run any program on the machine, with the limits above.
- "Differences from AWS" in [SPEC.md](../SPEC.md#differences-from-aws) has the full list.
