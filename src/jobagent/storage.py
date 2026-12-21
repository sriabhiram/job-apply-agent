"""Neon Object Storage (S3-compatible). Branch-scoped; private bucket, access via presigned URLs.

Neon requires SigV4 and path-style addressing. Store the object *key* in Postgres, not the bytes.
"""

from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from jobagent.settings import Settings


class ObjectStore:
    def __init__(self, settings: Settings):
        missing = [
            name
            for name in ("s3_endpoint_url", "s3_region", "s3_access_key_id", "s3_secret_access_key")
            if not getattr(settings, name)
        ]
        if missing:
            raise RuntimeError(f"Object storage is not configured: missing {', '.join(missing)}")
        self.bucket = settings.s3_bucket
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    def put(self, key: str, body: bytes, content_type: str = "application/octet-stream") -> None:
        self._client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)

    def get(self, key: str) -> bytes:
        return self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise
        return True

    def list_keys(self, prefix: str = "") -> list[str]:
        resp = self._client.list_objects_v2(Bucket=self.bucket, Prefix=prefix)
        return [obj["Key"] for obj in resp.get("Contents", [])]

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=key)

    def presigned_url(self, key: str, expires_in: int = 3600) -> str:
        return self._client.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_in
        )
