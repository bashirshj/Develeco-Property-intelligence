import asyncio
import gzip
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Barrier, get_ident
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import boto3
import pytest
from botocore.stub import ANY, Stubber

from real_estate_crawler.fetching import S3RawResponseStore, storage
from real_estate_crawler.fetching.errors import RawStorageError
from real_estate_crawler.fetching.storage import LocalRawResponseStore, RawResponseStore


async def test_s3_store_writes_compressed_content_addressed_object() -> None:
    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    content = b"<html>listing</html>"
    digest = sha256(content).hexdigest()
    job_id = UUID("00000000-0000-0000-0000-000000000004")
    stubber = Stubber(client)
    stubber.add_response(
        "put_object",
        {},
        {
            "Bucket": "crawler-raw",
            "Key": ANY,
            "Body": ANY,
            "ContentType": "application/octet-stream",
            "ContentEncoding": "gzip",
            "Metadata": {"sha256": digest, "source-id": "example"},
        },
    )
    store = S3RawResponseStore(client, bucket="crawler-raw")

    with stubber:
        reference = await store.put(content, source_id="example", job_id=job_id)

    assert reference.sha256 == digest
    assert reference.original_size_bytes == len(content)
    assert reference.stored_size_bytes == len(gzip.compress(content, mtime=0))
    assert reference.uri.startswith("s3://crawler-raw/raw-responses/example/")
    assert reference.uri.endswith(f"/{digest}.bin.gz")


@pytest.mark.parametrize("content", [b"<html>listing</html>", b"", bytes(range(256))])
async def test_local_store_round_trip(tmp_path: Path, content: bytes) -> None:
    directory = tmp_path / "raw responses #1" / "nested"
    store: RawResponseStore = LocalRawResponseStore(directory)
    job_id = UUID(int=4)
    digest = sha256(content).hexdigest()

    reference = await store.put(content, source_id="example", job_id=job_id)

    destination = directory / "example" / str(job_id) / f"{digest}.bin.gz"
    compressed = destination.read_bytes()
    assert gzip.decompress(compressed) == content
    assert reference.uri == destination.resolve().as_uri()
    assert reference.sha256 == digest
    assert reference.original_size_bytes == len(content)
    assert reference.stored_size_bytes == len(compressed)
    assert list(destination.parent.iterdir()) == [destination]


async def test_local_store_is_deterministic_and_idempotent(tmp_path: Path) -> None:
    content = b"listing"
    job_id = UUID(int=4)
    store = LocalRawResponseStore(tmp_path)
    destination = tmp_path / "example" / str(job_id) / f"{sha256(content).hexdigest()}.bin.gz"

    first = await store.put(content, source_id="example", job_id=job_id)
    original = destination.read_bytes()
    second = await store.put(content, source_id="example", job_id=job_id)
    third = await LocalRawResponseStore(tmp_path).put(content, source_id="example", job_id=job_id)

    assert first == second == third
    assert destination.read_bytes() == original == gzip.compress(content, mtime=0)
    assert list(destination.parent.iterdir()) == [destination]


@pytest.mark.parametrize("same_content", [True, False])
async def test_local_store_concurrent_writes_are_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_content: bool
) -> None:
    contents = [b"listing"] * 4 if same_content else [str(index).encode() for index in range(4)]
    job_id = UUID(int=4)
    destination_directory = tmp_path / "example" / str(job_id)
    barrier = Barrier(len(contents))
    temporary_paths: list[Path] = []
    named_temporary_file = NamedTemporaryFile
    replace = Path.replace

    @contextmanager
    def synchronized_temporary_file(*args: Any, **kwargs: Any) -> Iterator[Any]:
        with named_temporary_file(*args, **kwargs) as temporary_file:
            path = Path(temporary_file.name)
            temporary_paths.append(path)
            yield temporary_file
        assert path.parent == destination_directory
        assert gzip.decompress(path.read_bytes()) in contents
        assert not list(destination_directory.glob("*.bin.gz"))
        # All writes must finish in distinct temporary files before any is published.
        barrier.wait(timeout=10)

    def checked_replace(path: Path, target: Path) -> Path:
        assert path.parent == target.parent == destination_directory
        assert path != target
        assert gzip.decompress(path.read_bytes()) in contents
        if target.exists():
            assert gzip.decompress(target.read_bytes()) in contents
        return replace(path, target)

    monkeypatch.setattr(storage, "NamedTemporaryFile", synchronized_temporary_file)
    monkeypatch.setattr(Path, "replace", checked_replace)
    references = await asyncio.gather(
        *(
            LocalRawResponseStore(tmp_path).put(content, source_id="example", job_id=job_id)
            for content in contents
        )
    )

    assert len(set(temporary_paths)) == len(contents)
    destinations = set()
    for content, reference in zip(contents, references, strict=True):
        digest = sha256(content).hexdigest()
        destination = destination_directory / f"{digest}.bin.gz"
        destinations.add(destination)
        assert gzip.decompress(destination.read_bytes()) == content
        assert reference.uri == destination.as_uri()
        assert reference.sha256 == digest
        assert reference.original_size_bytes == len(content)
        assert reference.stored_size_bytes == destination.stat().st_size
    assert set(destination_directory.iterdir()) == destinations


@pytest.mark.parametrize(
    "source_id",
    [
        "",
        ".",
        "..",
        "../outside",
        r"..\outside",
        "/outside",
        r"\outside",
        "C:/outside",
        r"C:\outside",
        "C:outside",
        "//server/share",
        r"\\server\share",
        "nested/../../outside",
        r"nested\..\..\outside",
        ".. ",
        "example.",
        "example:stream",
        "bad\0name",
    ],
)
async def test_local_store_rejects_unsafe_source_ids(tmp_path: Path, source_id: str) -> None:
    store = LocalRawResponseStore(tmp_path / "raw")

    with pytest.raises(ValueError, match="source_id"):
        await store.put(b"listing", source_id=source_id, job_id=UUID(int=4))

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("link_level", ["source", "job", "object"])
async def test_local_store_rejects_symlink_escape(tmp_path: Path, link_level: str) -> None:
    directory = tmp_path / "raw"
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_bytes(b"keep")
    job_id = UUID(int=4)
    content = b"listing"
    source = directory / "example"
    job = source / str(job_id)
    destination = job / f"{sha256(content).hexdigest()}.bin.gz"
    link = {"source": source, "job": job, "object": destination}[link_level]
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(
            sentinel if link_level == "object" else outside,
            target_is_directory=link_level != "object",
        )
    except OSError as exc:
        pytest.skip(f"symlinks are not available: {exc}")

    with pytest.raises(ValueError, match="storage directory"):
        await LocalRawResponseStore(directory).put(content, source_id="example", job_id=job_id)

    assert sentinel.read_bytes() == b"keep"
    assert list(outside.iterdir()) == [sentinel]
    assert not list(directory.rglob("*.tmp"))


@pytest.mark.parametrize("failure_stage", ["mkdir", "temporary_file", "write", "replace"])
async def test_local_store_io_failure_cleans_only_its_own_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_stage: str
) -> None:
    store = LocalRawResponseStore(tmp_path)
    job_id = UUID(int=4)
    content = b"listing"
    digest = sha256(content).hexdigest()
    await store.put(content, source_id="example", job_id=job_id)
    destination = tmp_path / "example" / str(job_id) / f"{digest}.bin.gz"
    original = destination.read_bytes()
    other_temporary_file = destination.parent / f".{digest}.other-writer.tmp"
    other_temporary_file.write_bytes(b"another writer's data")
    failure = OSError("simulated disk failure")
    temporary_paths: list[Path] = []
    named_temporary_file = NamedTemporaryFile

    def create_temporary_file(*args: Any, **kwargs: Any) -> Any:
        temporary_file = named_temporary_file(*args, **kwargs)
        temporary_paths.append(Path(temporary_file.name))
        if failure_stage == "write":

            def fail_write(data: bytes) -> int:
                temporary_file.file.write(data[:1])
                raise failure

            monkeypatch.setattr(temporary_file, "write", fail_write)
        return temporary_file

    monkeypatch.setattr(storage, "NamedTemporaryFile", create_temporary_file)
    if failure_stage == "mkdir":
        monkeypatch.setattr(Path, "mkdir", Mock(side_effect=failure))
    elif failure_stage == "temporary_file":
        monkeypatch.setattr(storage, "NamedTemporaryFile", Mock(side_effect=failure))
    elif failure_stage == "replace":
        monkeypatch.setattr(Path, "replace", Mock(side_effect=failure))

    with pytest.raises(RawStorageError, match="simulated disk failure") as caught:
        await store.put(content, source_id="example", job_id=job_id)

    assert caught.value.__cause__ is failure
    assert len(temporary_paths) == (1 if failure_stage in {"write", "replace"} else 0)
    assert all(not path.exists() for path in temporary_paths)
    assert destination.read_bytes() == original
    assert other_temporary_file.read_bytes() == b"another writer's data"
    assert set(destination.parent.iterdir()) == {destination, other_temporary_file}


async def test_local_store_runs_blocking_work_in_a_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event_loop_thread = get_ident()
    compress = gzip.compress
    resolve = Path.resolve
    worker_threads: list[int] = []

    def check_compress(data: bytes, *, mtime: int) -> bytes:
        worker_threads.append(get_ident())
        return compress(data, mtime=mtime)

    def check_resolve(path: Path, strict: bool = False) -> Path:
        worker_threads.append(get_ident())
        return resolve(path, strict=strict)

    with monkeypatch.context() as patch:
        patch.setattr(gzip, "compress", check_compress)
        patch.setattr(Path, "resolve", check_resolve)
        await LocalRawResponseStore(tmp_path).put(
            b"listing", source_id="example", job_id=UUID(int=4)
        )

    assert len(worker_threads) >= 3
    assert event_loop_thread not in worker_threads
    assert len(set(worker_threads)) == 1
