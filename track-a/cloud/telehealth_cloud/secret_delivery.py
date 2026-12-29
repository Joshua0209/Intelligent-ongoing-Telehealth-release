"""Hand a freshly issued token to AWS Secrets Manager instead of printing it.

On AWS the `admin` task's stdout goes to CloudWatch Logs, so a token printed there is readable by whoever can read that
log group for as long as it is retained. The task writes the token into a new secret instead and prints only where it
is. The task role may only create secrets under one name prefix and cannot read any (deploy/aws/iam.tf), so the
operator reads the value with their own credentials and then deletes the secret.

boto3 is imported when a token is delivered: the local stack never does.
"""

from __future__ import annotations

from collections.abc import Callable

# (secret id, value, description); the description is shown next to the secret, so it must not hold the value.
SecretWriter = Callable[[str, str, str], None]


class DeliveryError(Exception):
    """The secret could not be written. The message holds the secret id and an error code, never the value."""


def put_secret(secret_id: str, value: str, description: str) -> None:
    """Create `secret_id` holding `value`. It never overwrites: an id that exists is an error, so a mistyped or
    repeated id cannot replace another secret."""
    import boto3
    from botocore.exceptions import ClientError

    try:
        boto3.client("secretsmanager").create_secret(Name=secret_id, SecretString=value, Description=description)
    except ClientError as error:
        # The service's free-form message is left out: it is text we do not control and it goes to a log.
        code = error.response.get("Error", {}).get("Code")
        request_id = error.response.get("ResponseMetadata", {}).get("RequestId")
        raise DeliveryError(f"Secrets Manager refused secret {secret_id!r}: {code} (request {request_id})") from None
    except Exception as error:  # noqa: BLE001 - whatever the SDK raises, the operator needs the cause and not the value
        raise DeliveryError(f"could not write {secret_id!r}: {type(error).__name__}") from None
