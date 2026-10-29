import asyncio
import gzip
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from real_estate_crawler.fetching.errors import RawStorageError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


@dataclass(frozen=True)
class RawObjectReference:
    uri: str
    sha256: str
    original_size_bytes: int
    stored_size_bytes: int


class RawResponseStore(Protocol):
    async def put(self, content: bytes, *, source_id: str, job_id: UUID) -> RawObjectReference: ...


class LocalRawResponseStore:
    # Windows path resolution can race with directory creation and atomic replacement.
    _filesystem_lock = Lock()

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    async def put(self, content: bytes, *, source_id: str, job_id: UUID) -> RawObjectReference:
        try:
            return await asyncio.to_thread(self._put, content, source_id=source_id, job_id=job_id)
        except OSError as exc:
            raise RawStorageError(f"could not store raw response: {exc}") from exc

    def _put(self, content: bytes, *, source_id: str, job_id: UUID) -> RawObjectReference:
        # Reject both POSIX and Windows path syntax, including Windows name normalization.
        if (
            not source_id
            or source_id in {".", ".."}
            or any(character in source_id for character in "/\\:\0")
            or source_id.endswith((" ", "."))
        ):
            raise ValueError("source_id must be a single safe directory name")

        digest = sha256(content).hexdigest()
        compressed = gzip.compress(content, mtime=0)
        with self._filesystem_lock:
            root = self._directory.resolve()
            destination = (root / source_id / str(job_id) / f"{digest}.bin.gz").resolve()
            if not destination.is_relative_to(root):
                raise ValueError("raw response path must stay within the storage directory")
            destination.parent.mkdir(parents=True, exist_ok=True)

        temporary_path: Path | None = None
        try:
            with NamedTemporaryFile(
                dir=destination.parent, prefix=f".{digest}.", suffix=".tmp", delete=False
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                temporary_file.write(compressed)
            # Close the temporary file before replacing the destination on Windows.
            with self._filesystem_lock:
                temporary_path.replace(destination)
            temporary_path = None
        finally:
            if temporary_path is not None:
                # Preserve the original failure if cleanup is also denied.
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)

        return RawObjectReference(
            uri=destination.as_uri(),
            sha256=digest,
            original_size_bytes=len(content),
            stored_size_bytes=len(compressed),
        )


class S3RawResponseStore:
    def __init__(self, client: "S3Client", *, bucket: str, prefix: str = "raw-responses") -> None:
        if not bucket:
            raise ValueError("bucket is required")
        self._client = client
        self._bucket = bucket
        self._prefix = prefix.strip("/")

    async def put(self, content: bytes, *, source_id: str, job_id: UUID) -> RawObjectReference:
        digest = sha256(content).hexdigest()
        compressed = gzip.compress(content, mtime=0)
        date_prefix = datetime.now(UTC).strftime("%Y/%m/%d")
        key_parts = (self._prefix, source_id, str(job_id), date_prefix, f"{digest}.bin.gz")
        key = "/".join(part for part in key_parts if part)
        try:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=compressed,
                ContentType="application/octet-stream",
                ContentEncoding="gzip",
                Metadata={"sha256": digest, "source-id": source_id},
            )
        except (BotoCoreError, ClientError) as exc:
            raise RawStorageError(f"could not store raw response: {exc}") from exc

        return RawObjectReference(
            uri=f"s3://{self._bucket}/{key}",
            sha256=digest,
            original_size_bytes=len(content),
            stored_size_bytes=len(compressed),
        )
