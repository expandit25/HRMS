"""Private Neon Object Storage (S3-compatible) adapter for persistent HRMS files.

PostgreSQL stores only object keys (under `hrms/`) and metadata; file bytes live
in the private Neon Object Storage bucket (`expandit-hrms-documents`).
Local-filesystem fallback under `STORAGE_DIR` is permitted ONLY outside
production so local development and unit tests work without live S3 credentials.
In production (`ENVIRONMENT=production`), missing or partial S3 configuration
fails closed with `StorageConfigurationError`.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterator, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


OBJECT_KEY_ROOT = "hrms/"
MAX_PRESIGNED_TTL_SECONDS = 900


class StorageConfigurationError(RuntimeError):
    """Raised when production object storage is missing or only partly configured."""


def _storage_values() -> Optional[dict[str, str]]:
    names = (
        "AWS_ENDPOINT_URL_S3",
        "AWS_REGION",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "S3_BUCKET_NAME",
    )
    values = {name: os.getenv(name, "").strip() for name in names}
    present = [bool(value) for value in values.values()]

    if not any(present):
        if os.getenv("ENVIRONMENT", "development").strip().lower() == "production":
            raise StorageConfigurationError(
                "Neon Object Storage is required in production but is not configured."
            )
        return None

    if not all(present):
        missing = [name for name, value in values.items() if not value]
        # Report variable names only; never expose credential values.
        raise StorageConfigurationError(
            "Neon Object Storage configuration is incomplete. Missing: " + ", ".join(missing)
        )

    if not values["AWS_ENDPOINT_URL_S3"].startswith("https://"):
        raise StorageConfigurationError("Neon Object Storage endpoint must use HTTPS.")
    return values


def object_storage_enabled() -> bool:
    """Return True when all Neon Object Storage environment variables are configured."""
    return _storage_values() is not None


@lru_cache(maxsize=1)
def _s3_client_and_bucket():
    values = _storage_values()
    if values is None:
        return None, None

    client = boto3.client(
        "s3",
        region_name=values["AWS_REGION"],
        endpoint_url=values["AWS_ENDPOINT_URL_S3"],
        aws_access_key_id=values["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=values["AWS_SECRET_ACCESS_KEY"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 3, "mode": "standard"},
            request_checksum_calculation="when_required",
        ),
    )
    return client, values["S3_BUCKET_NAME"]


def is_object_key(storage_ref: Optional[str]) -> bool:
    return isinstance(storage_ref, str) and storage_ref.startswith(OBJECT_KEY_ROOT)


def _validate_key(key: str) -> str:
    if not isinstance(key, str) or not key.startswith(OBJECT_KEY_ROOT):
        raise ValueError("Object key must be inside the hrms/ prefix.")
    if "\\" in key:
        raise ValueError("Object key must use forward slashes.")
    path = PurePosixPath(key)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("Invalid object key.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise ValueError("Object key contains an invalid control character.")
    if len(key.encode("utf-8")) > 1024:
        raise ValueError("Object key exceeds the storage key limit.")
    return key


def _local_path_for_key(key: str) -> str:
    from app.config import settings

    safe_key = _validate_key(key)
    root = os.path.abspath(settings.STORAGE_DIR)
    path = os.path.abspath(os.path.join(root, *PurePosixPath(safe_key).parts))
    if os.path.commonpath([root, path]) != root:
        raise ValueError("Storage key escaped the configured local storage directory.")
    return path


def _is_not_found_client_error(exc: ClientError) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"404", "NoSuchKey", "NotFound"} or status_code == 404


def write_storage_object(
    content: bytes,
    object_key: str,
    content_type: str = "application/octet-stream",
    metadata: Optional[Dict[str, str]] = None,
) -> str:
    """Write bytes to Neon Object Storage and return the stored database reference.

    Outside production (when S3 env vars are unset), writes under STORAGE_DIR and
    returns an absolute local path. In production, refuses local fallback.
    """
    key = _validate_key(object_key)
    if not isinstance(content, (bytes, bytearray, memoryview)):
        raise TypeError("Storage content must be bytes-like.")
    data = bytes(content)
    client, bucket = _s3_client_and_bucket()
    if client is None:
        path = _local_path_for_key(key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    put_kwargs: Dict[str, Any] = {
        "Bucket": bucket,
        "Key": key,
        "Body": data,
        "ContentType": content_type or "application/octet-stream",
    }
    if metadata:
        put_kwargs["Metadata"] = {str(k): str(v) for k, v in metadata.items() if v is not None}
    client.put_object(**put_kwargs)
    return key


def read_storage_ref(storage_ref: str, allowed_local_root: Optional[str] = None) -> bytes:
    """Read bytes from a Neon object key or a legacy local path."""
    if not storage_ref:
        raise FileNotFoundError("Storage reference is empty.")

    if is_object_key(storage_ref):
        client, bucket = _s3_client_and_bucket()
        if client is None:
            path = _local_path_for_key(storage_ref)
            if not os.path.isfile(path):
                raise FileNotFoundError(storage_ref)
            with open(path, "rb") as handle:
                return handle.read()
        try:
            response = client.get_object(Bucket=bucket, Key=_validate_key(storage_ref))
        except ClientError as exc:
            if _is_not_found_client_error(exc):
                raise FileNotFoundError(storage_ref) from exc
            raise
        body = response.get("Body")
        if body is None:
            raise FileNotFoundError(storage_ref)
        try:
            return body.read()
        finally:
            body.close()

    # Legacy local-path backward compatibility (with optional root containment guard)
    path = os.path.abspath(storage_ref)
    if allowed_local_root:
        root = os.path.abspath(allowed_local_root)
        try:
            if os.path.commonpath([root, path]) != root:
                raise FileNotFoundError("Legacy path is outside allowed storage root.")
        except ValueError as exc:
            raise FileNotFoundError("Legacy path is outside allowed storage root.") from exc
    if not os.path.isfile(path):
        raise FileNotFoundError(storage_ref)
    with open(path, "rb") as handle:
        return handle.read()


def storage_ref_exists(storage_ref: Optional[str]) -> bool:
    if not storage_ref:
        return False

    if is_object_key(storage_ref):
        client, bucket = _s3_client_and_bucket()
        if client is None:
            return os.path.isfile(_local_path_for_key(storage_ref))
        try:
            client.head_object(Bucket=bucket, Key=_validate_key(storage_ref))
            return True
        except ClientError as exc:
            if _is_not_found_client_error(exc):
                return False
            raise

    return os.path.isfile(os.path.abspath(storage_ref))


def head_storage_object(storage_ref: str) -> Dict[str, Any]:
    """Return size and content-type metadata for an object key or local file."""
    if not storage_ref:
        raise FileNotFoundError("Storage reference is empty.")

    if is_object_key(storage_ref):
        client, bucket = _s3_client_and_bucket()
        if client is None:
            path = _local_path_for_key(storage_ref)
            if not os.path.isfile(path):
                raise FileNotFoundError(storage_ref)
            return {"size": os.path.getsize(path), "content_type": "application/octet-stream", "storage": "local"}
        try:
            resp = client.head_object(Bucket=bucket, Key=_validate_key(storage_ref))
        except ClientError as exc:
            if _is_not_found_client_error(exc):
                raise FileNotFoundError(storage_ref) from exc
            raise
        return {
            "size": int(resp.get("ContentLength", 0)),
            "content_type": resp.get("ContentType") or "application/octet-stream",
            "etag": resp.get("ETag"),
            "storage": "neon_s3",
        }

    path = os.path.abspath(storage_ref)
    if not os.path.isfile(path):
        raise FileNotFoundError(storage_ref)
    return {"size": os.path.getsize(path), "content_type": "application/octet-stream", "storage": "legacy_local"}


def verify_storage_checksum(storage_ref: str, expected_sha256: str) -> bool:
    """Download object bytes and verify SHA-256 matches expected_sha256."""
    if not expected_sha256:
        return False
    data = read_storage_ref(storage_ref)
    actual = hashlib.sha256(data).hexdigest().lower()
    return actual == expected_sha256.strip().lower()


def generate_presigned_download_url(
    storage_ref: str,
    expires_in: int = 300,
    filename: Optional[str] = None,
    inline: bool = False,
) -> Optional[str]:
    """Generate a short-lived private presigned GET URL when S3 storage is active."""
    if not is_object_key(storage_ref):
        return None
    client, bucket = _s3_client_and_bucket()
    if client is None:
        return None

    ttl = max(30, min(int(expires_in), MAX_PRESIGNED_TTL_SECONDS))
    params: Dict[str, Any] = {"Bucket": bucket, "Key": _validate_key(storage_ref)}
    if filename:
        safe_name = re.sub(r'[^A-Za-z0-9._ -]', "_", os.path.basename(filename))
        disp = "inline" if inline else "attachment"
        params["ResponseContentDisposition"] = f'{disp}; filename="{safe_name}"'

    return client.generate_presigned_url(
        "get_object",
        Params=params,
        ExpiresIn=ttl,
    )


def delete_storage_ref(storage_ref: Optional[str], ignore_missing_legacy: bool = True) -> None:
    """Delete one owned object; legacy local paths are constrained to STORAGE_DIR."""
    if not storage_ref:
        return

    if is_object_key(storage_ref):
        client, bucket = _s3_client_and_bucket()
        if client is None:
            path = _local_path_for_key(storage_ref)
            if os.path.isfile(path):
                os.remove(path)
            return
        client.delete_object(Bucket=bucket, Key=_validate_key(storage_ref))
        return

    from app.config import settings

    root = os.path.abspath(settings.STORAGE_DIR)
    path = os.path.abspath(storage_ref)
    try:
        inside_root = os.path.commonpath([root, path]) == root
    except ValueError:
        inside_root = False
    if not inside_root:
        if ignore_missing_legacy and not os.path.isfile(path):
            return
        raise ValueError("Refusing to delete a file outside STORAGE_DIR.")
    if os.path.isfile(path):
        os.remove(path)


def list_storage_keys(prefix: str) -> list[str]:
    """List keys under a fixed HRMS prefix (e.g., authority signature manifests)."""
    if not prefix.startswith(OBJECT_KEY_ROOT):
        raise ValueError("Storage list prefix must be inside hrms/.")
    client, bucket = _s3_client_and_bucket()
    if client is None:
        base = _local_path_for_key(prefix.rstrip("/"))
        if not os.path.isdir(base):
            return []
        from app.config import settings

        root = os.path.abspath(settings.STORAGE_DIR)
        result = []
        for path in Path(base).rglob("*"):
            if path.is_file():
                result.append(Path(path).relative_to(root).as_posix())
        return sorted(result)

    paginator = client.get_paginator("list_objects_v2")
    keys: list[str] = []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item.get("Key")
            if key:
                keys.append(key)
    return sorted(keys)


@contextmanager
def materialize_storage_ref(storage_ref: str, suffix: str = "") -> Iterator[str]:
    """Yield a short-lived local file path for DOCX/PDF processing and always clean up."""
    if not storage_ref:
        raise FileNotFoundError("Storage reference is empty.")

    if not is_object_key(storage_ref):
        path = os.path.abspath(storage_ref)
        if not os.path.isfile(path):
            raise FileNotFoundError(storage_ref)
        yield path
        return

    data = read_storage_ref(storage_ref)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(prefix="hrms_", suffix=suffix, delete=False) as handle:
            handle.write(data)
            handle.flush()
            temp_name = handle.name
        yield temp_name
    finally:
        if temp_name and os.path.isfile(temp_name):
            try:
                os.remove(temp_name)
            except OSError:
                pass
