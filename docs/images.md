# Images

Mini cloud keeps container images that you build yourself, through part of Amazon ECR's API. Docker and Podman push and pull them as with any other registry. Each repository has the versions of one image, and [policies](../README.md#users-and-permissions) decide who may use which.

## Creating a repository

While the server from the [quickstart](../README.md#quickstart) runs, save this as `images.py`:

```python
import base64
import os
import sys

import boto3

ecr = boto3.client(
    "ecr",
    endpoint_url="http://127.0.0.1:9000",
    region_name="home-1",
    aws_access_key_id=os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
)

if sys.argv[1] == "create":
    created = ecr.create_repository(repositoryName=sys.argv[2])
    print(created["repository"]["repositoryUri"])
elif sys.argv[1] == "password":
    [data] = ecr.get_authorization_token()["authorizationData"]
    print(base64.b64decode(data["authorizationToken"]).decode().removeprefix("AWS:"))
```

This creates a repository, and prints `127.0.0.1:9000/recipe-store`, which is what its images are called:

```bash
. ./.env && uv run python images.py create recipe-store
```

## Pushing and pulling

Sign in first, as the user `AWS` with a password from the server. With the AWS CLI, `aws ecr get-login-password` prints one too.

```bash
. ./.env && uv run python images.py password | docker login --username AWS --password-stdin 127.0.0.1:9000
```

Then build an image, push it, and pull it again:

```bash
docker build --tag 127.0.0.1:9000/recipe-store:latest .
docker push 127.0.0.1:9000/recipe-store:latest
docker pull 127.0.0.1:9000/recipe-store:latest
```

For Podman, replace `docker` with `podman`, and add `--tls-verify=false` to `login`, `push` and `pull`. The server uses plain HTTP, which Docker accepts only from addresses that start with `127.`.

- **A password works for 12 hours.** It has the permissions of the access key that asked for it, and stops working when that key is deleted.
- A push that was interrupted leaves no image. Push again, and layers that had arrived completely aren't sent again.
- If the disk is nearly full, a push is refused, and the client shows why.
- A tag moves to the image that was last pushed with it. The older image stays, without a tag, until you delete it.

## Permissions

These statements in a policy let a program pull from one repository, and nothing else:

```json
[
  {
    "Effect": "Allow",
    "Action": "ecr:GetAuthorizationToken",
    "Resource": "*"
  },
  {
    "Effect": "Allow",
    "Action": [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer"
    ],
    "Resource": "arn:aws:ecr:home-1:000000000000:repository/recipe-store"
  }
]
```

Pushing also needs `ecr:InitiateLayerUpload`, `ecr:UploadLayerPart`, `ecr:CompleteLayerUpload` and `ecr:PutImage`.

## Deleting old images

**Nothing deletes images by itself.** With the client from above, this deletes all that no longer have a tag:

```python
pages = ecr.get_paginator("describe_images").paginate(repositoryName="recipe-store")
images = [image for page in pages for image in page["imageDetails"]]
old = [{"imageDigest": image["imageDigest"]} for image in images if "imageTags" not in image]
for start in range(0, len(old), 100):
    ecr.batch_delete_image(repositoryName="recipe-store", imageIds=old[start : start + 100])
```

An image that belongs to a list, such as one for several processors, stays as long as the list does.

The space is free again once nothing has been pushed to the repository for an hour, because a push may still need the layers. `--unused-layer-delay` changes that time. A push that pauses for longer can fail, and must then be repeated. Deleting the whole repository with `force=True` frees its space at once.

## With OpenTofu or Terraform

Follow [Using OpenTofu or Terraform](terraform.md) first, for the `terraform` and `provider` blocks. Then add this:

```hcl
resource "aws_ecr_repository" "recipe_store" {
  name         = "recipe-store"
  force_delete = true
}

output "recipe_store" {
  value = aws_ecr_repository.recipe_store.repository_url
}
```

With `force_delete`, destroying the repository deletes its images too. Without it, that fails while there are any.

`IMMUTABLE` tags, scanning, encryption settings, tags of the repository, and lifecycle and repository policies don't work.

## Looking after them

- Images are in [backups](operations.md#backing-up), so each one makes every backup larger. Layers that several images of one repository share are stored once.
- The address in the name of an image is the one that the server was started with. If you change `--port`, sign in and tag your images again.
- The console doesn't show images.
