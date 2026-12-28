# Using OpenTofu or Terraform

[OpenTofu](https://opentofu.org/docs/intro/install/) and [Terraform](https://developer.hashicorp.com/terraform/install) can manage what is on the server from configuration files, with AWS's usual provider, `hashicorp/aws`. The commands below are for OpenTofu. For Terraform, replace `tofu` with `terraform`.

This is tested with OpenTofu 1.13.13, Terraform 1.17.3 and version 6.75.0 of the provider.

## Choosing a region

The provider works only with the names of real AWS regions, not with the server's default, `home-1`. Start the server with another one, such as `eu-west-2`:

```bash
. ./.env && MINICLOUD_REGION=eu-west-2 uv run python -m minicloud --data-dir data
```

For a server that runs as a service, add `MINICLOUD_REGION=eu-west-2` to `/etc/minicloud/minicloud.env` and restart it. The name has no other meaning, and nothing is sent to AWS.

If the server is already in use, changing its region also changes the ARNs of its functions, schedules, databases, parameters and repositories. Afterwards, policies that name the old region no longer match, and clients must use the new region.

## Connecting

The tools read the server's address, the region and an access key from the environment, so that no secret has to be in a file with the configuration:

```bash
. ./.env
export AWS_ENDPOINT_URL=http://127.0.0.1:9000
export AWS_REGION=eu-west-2
export AWS_ACCESS_KEY_ID="$MINICLOUD_ADMIN_ACCESS_KEY_ID"
export AWS_SECRET_ACCESS_KEY="$MINICLOUD_ADMIN_SECRET_ACCESS_KEY"
```

Without `AWS_ENDPOINT_URL`, they would talk to AWS itself. AWS doesn't know the access key, so it would refuse it.

Both tools remember what they have created in a file called the state. This example keeps it in a bucket, which has to exist first. With `boto3` and the client from the [quickstart](../README.md#quickstart), in the new region, `s3.create_bucket(Bucket="state", CreateBucketConfiguration={"LocationConstraint": "eu-west-2"})` creates it.

The backend needs `skip_s3_checksum`. Without it, Terraform can't save a state of more than about 5 MB, because it uploads one in parts with checksums that the server doesn't support. The server still verifies every upload, because its signature covers the contents.

**The state contains secrets in plain text**, such as the secrets of access keys and the passwords of databases. Only people who may see all of them should be able to read that bucket.

## An example

This makes a thumbnail of every image that is uploaded to the bucket `photos`, and creates a user who may upload them. Save it as `main.tf` in a new directory:

```hcl
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }

  backend "s3" {
    bucket       = "state"
    key          = "thumbnails.tfstate"
    use_lockfile = true

    use_path_style              = true
    skip_credentials_validation = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_s3_checksum            = true
  }
}

provider "aws" {
  s3_use_path_style           = true
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
}

resource "aws_s3_bucket" "photos" {
  bucket = "photos"
}

resource "aws_s3_bucket" "thumbnails" {
  bucket = "thumbnails"
}

resource "aws_iam_role" "thumbnails" {
  name = "thumbnails"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "thumbnails" {
  name = "photos-to-thumbnails"
  role = aws_iam_role.thumbnails.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.photos.arn}/*" },
      { Effect = "Allow", Action = "s3:PutObject", Resource = "${aws_s3_bucket.thumbnails.arn}/*" },
    ]
  })
}

resource "aws_lambda_function" "thumbnails" {
  function_name    = "thumbnails"
  role             = aws_iam_role.thumbnails.arn
  runtime          = "python3.14"
  handler          = "main.handler"
  timeout          = 20
  filename         = "function.zip"
  source_code_hash = filebase64sha256("function.zip")
}

resource "aws_s3_bucket_notification" "photos" {
  bucket = aws_s3_bucket.photos.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.thumbnails.arn
    events              = ["s3:ObjectCreated:*"]
  }
}

resource "aws_iam_user" "photographer" {
  name = "photographer"
}

resource "aws_iam_user_policy" "photographer" {
  name = "upload-photos"
  user = aws_iam_user.photographer.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "s3:PutObject", Resource = "${aws_s3_bucket.photos.arn}/*" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:ListBucket"], Resource = "*" },
    ]
  })
}

resource "aws_iam_access_key" "photographer" {
  user = aws_iam_user.photographer.name
}

output "photographer_key" {
  value     = [aws_iam_access_key.photographer.id, aws_iam_access_key.photographer.secret]
  sensitive = true
}
```

Beside it, put `function.zip`, with a file `main.py` that has a function called `handler`. The [README](../README.md#functions) shows how to write one, and what it needs to run.

Then create everything, and show the user's new access key and secret:

```bash
tofu init
tofu apply
tofu output -json photographer_key
```

After a change to the configuration or `function.zip`, `tofu apply` changes only what differs. `tofu destroy` deletes everything it created, but a bucket only once it is empty.

## What works

| Resource | Notes |
|---|---|
| `aws_s3_bucket` | Its other settings, such as versioning and encryption, are resources of their own, and don't work |
| `aws_s3_object` | |
| `aws_s3_bucket_notification` | Only `lambda_function`, and only for `s3:ObjectCreated:*` |
| `aws_iam_user`, `aws_iam_user_policy`, `aws_iam_access_key` | |
| `aws_iam_role`, `aws_iam_role_policy` | |
| `aws_lambda_function` | Only with `filename`. Set `source_code_hash` too, or a change to the code goes unnoticed |
| `aws_db_instance` | Only PostgreSQL. [Databases](databases.md#with-opentofu-or-terraform) has an example, and the settings that it needs |
| `aws_ssm_parameter` | Only the types `String` and `SecureString`. [Parameters](parameters.md#with-opentofu-or-terraform) has an example, which keeps secrets out of the state |
| `aws_ecr_repository` | Only with `name`, `force_delete`, and the defaults of `image_tag_mutability` and `image_scanning_configuration`. [Images](images.md#with-opentofu-or-terraform) has an example |
| `aws_ecs_cluster`, `aws_ecs_task_definition`, `aws_ecs_service` | Only with the network mode `awsvpc`, the launch type `EC2`, one task at most, and the percentages 0 and 100. [Services](services.md#a-web-app-with-a-database) has an example |
| `aws_scheduler_schedule` | Only for functions, and with `flexible_time_window` set to `OFF` |

These don't work, so modules written for AWS that need them fail with `NotImplemented`:

- tags, including the provider's `default_tags`, and descriptions of roles and functions
- renaming an `aws_iam_user`. The tools delete the user's access keys before they find out, so an `apply` that fails like this leaves the user without them. To replace the user instead, add `-replace` with its address, such as `tofu apply -replace=aws_iam_user.photographer`
- managed policies: `aws_iam_policy` and the resources that attach one
- `force_destroy`
- `aws_lambda_permission`, which isn't needed, because a bucket can trigger any function
- data sources that ask who is signed in, such as `aws_caller_identity`
- locking the state with DynamoDB. Use `use_lockfile` instead

If an `apply` is interrupted, the state can stay locked. The next one then says so and shows the lock's ID. Make sure that no other is running, and remove the lock with `tofu force-unlock ID`.
