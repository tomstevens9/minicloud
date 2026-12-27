# Parameters

Mini cloud keeps settings and secrets for programs, such as API keys, through part of AWS Systems Manager's Parameter Store. Each parameter has a name and a value, and [policies](../README.md#users-and-permissions) decide who may read which.

## Storing and reading one

While the server from the [quickstart](../README.md#quickstart) runs, save this as `parameter.py`, and run it like `example.py`:

```python
import os

import boto3

ssm = boto3.client(
    "ssm",
    endpoint_url="http://127.0.0.1:9000",
    region_name="home-1",
    aws_access_key_id=os.environ["MINICLOUD_ADMIN_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["MINICLOUD_ADMIN_SECRET_ACCESS_KEY"],
)

ssm.put_parameter(
    Name="/recipe-store/api-key", Value="a secret", Type="SecureString", Overwrite=True
)
got = ssm.get_parameter(Name="/recipe-store/api-key", WithDecryption=True)
print(got["Parameter"]["Value"], got["Parameter"]["Version"])
```

It prints `a secret`, and how often the parameter has been stored.

- **Use `SecureString` for secrets,** and `String` for everything else. The value of a `SecureString` is returned only with `WithDecryption=True`. Without it, the answer has a text that says so in its place.
- `put_parameter` changes a parameter only with `Overwrite=True`. Its description and type stay as they are if you leave them out.
- A name can be a path, such as `/recipe-store/api-key`. It then has to start with a `/`, and can have 15 levels. Names can't start with `aws` or `ssm`.
- A value can have 4 KB, but not be empty, or contain text between `{{` and `}}`.
- `describe_parameters` lists the names, types and descriptions of all parameters, but never their values.

## Permissions

This statement in a policy lets a program read everything below `/recipe-store/`, and nothing else:

```json
{
  "Effect": "Allow",
  "Action": ["ssm:GetParameter", "ssm:GetParameters"],
  "Resource": "arn:aws:ssm:home-1:000000000000:parameter/recipe-store/*"
}
```

- `ssm:GetParameters` needs a permission of its own. If a request asks for several parameters and one of them isn't allowed, all of it is refused.
- **Anyone who may read a `SecureString` can also see its value.** AWS can demand a second permission for the encryption key, but there are no such keys here.
- `ssm:DescribeParameters` works only with `*` as its `Resource`, and shows the names of all parameters.

## With OpenTofu or Terraform

Follow [Using OpenTofu or Terraform](terraform.md) first, for the `terraform` and `provider` blocks. Then add this:

```hcl
variable "api_key" {
  type      = string
  sensitive = true
  ephemeral = true
}

resource "aws_ssm_parameter" "api_key" {
  name             = "/recipe-store/api-key"
  type             = "SecureString"
  value_wo         = var.api_key
  value_wo_version = 1
}

resource "aws_ssm_parameter" "language" {
  name           = "/recipe-store/language"
  description    = "What recipes are translated into"
  type           = "String"
  insecure_value = "en"
}
```

`TF_VAR_api_key` in the environment sets the secret.

- **Use `value_wo` for secrets.** It keeps the value out of the state and out of plans. The tools can't notice that it has changed, so increase `value_wo_version` whenever it has. This needs version 1.11 or later of either tool.
- With `value` in place of `value_wo`, the state contains the secret in plain text.
- `insecure_value` is for what isn't secret, and plans show it. The provider refuses it for a `SecureString`.

Tags, `key_id`, `allowed_pattern`, the type `StringList` and the tier `Advanced` don't work.

## Looking after them

- **Values aren't encrypted on the disk,** like the secret keys of users. Only the server's user can read the data directory. Its [backups](operations.md#backing-up) contain every value too, so encrypt any copies that leave the machine.
- Values never appear in the log, in errors or in the console.
- Only the newest value is kept. Changing or deleting a parameter can't be undone, except by restoring a backup. Older backups still have the old value, so replace a secret that has leaked at its source too.
