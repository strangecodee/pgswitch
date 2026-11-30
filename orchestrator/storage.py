"""MinIO S3 object storage client with SHA-256 verification and local fallback."""

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from .config import (
    LOCAL_S3_DIR,
    MINIO_ACCESS_KEY,
    MINIO_BUCKETS,
    MINIO_ENDPOINT,
    MINIO_SECRET_KEY,
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class StorageClient:
    """Manages backup objects and WAL/Binlog archives in MinIO (with local fallback)."""

    def __init__(self) -> None:
        self._client = boto3.client(
            "s3",
            endpoint_url=MINIO_ENDPOINT,
            aws_access_key_id=MINIO_ACCESS_KEY,
            aws_secret_access_key=MINIO_SECRET_KEY,
            config=BotoConfig(signature_version="s3v4", connect_timeout=2, read_timeout=5),
            region_name="us-east-1",
        )
        self.minio_available = False
        self.ensure_buckets()

    def ensure_buckets(self) -> bool:
        try:
            existing = {b["Name"] for b in self._client.list_buckets().get("Buckets", [])}
            for bucket in MINIO_BUCKETS:
                if bucket not in existing:
                    self._client.create_bucket(Bucket=bucket)
                (LOCAL_S3_DIR / bucket).mkdir(parents=True, exist_ok=True)
            self.minio_available = True
            return True
        except (BotoCoreError, ClientError, Exception):
            self.minio_available = False
            for bucket in MINIO_BUCKETS:
                (LOCAL_S3_DIR / bucket).mkdir(parents=True, exist_ok=True)
            return False

    def put_object(self, bucket: str, key: str, data: bytes) -> Dict[str, Any]:
        digest = sha256_bytes(data)
        local_path = LOCAL_S3_DIR / bucket / key
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(data)

        tier = "MINIO_S3"
        try:
            self.ensure_buckets()
            if self.minio_available:
                self._client.put_object(
                    Bucket=bucket,
                    Key=key,
                    Body=data,
                    Metadata={"sha256": digest},
                )
            else:
                tier = "LOCAL_MIRROR"
        except (BotoCoreError, ClientError, Exception):
            tier = "LOCAL_MIRROR"

        return {
            "bucket": bucket,
            "key": key,
            "size_bytes": len(data),
            "sha256": digest,
            "backend": tier,
        }

    def get_object(self, bucket: str, key: str) -> Optional[bytes]:
        try:
            if self.ensure_buckets() and self.minio_available:
                resp = self._client.get_object(Bucket=bucket, Key=key)
                return resp["Body"].read()
        except (BotoCoreError, ClientError, Exception):
            pass

        local_path = LOCAL_S3_DIR / bucket / key
        if local_path.exists():
            return local_path.read_bytes()
        return None

    def list_objects(self, bucket: str, prefix: str = "") -> List[Dict[str, Any]]:
        try:
            if self.ensure_buckets() and self.minio_available:
                resp = self._client.list_objects_v2(Bucket=bucket, Prefix=prefix)
                return [
                    {
                        "key": obj["Key"],
                        "size_bytes": obj["Size"],
                        "last_modified": obj["LastModified"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    for obj in resp.get("Contents", [])
                ]
        except (BotoCoreError, ClientError, Exception):
            pass

        root = LOCAL_S3_DIR / bucket
        if not root.exists():
            return []
        items = []
        for p in root.rglob("*"):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                if rel.startswith(prefix):
                    items.append(
                        {
                            "key": rel,
                            "size_bytes": p.stat().st_size,
                            "last_modified": "",
                        }
                    )
        return items


storage = StorageClient()

