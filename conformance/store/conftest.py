"""Fixtures for the ST-* suite: one store per test, parametrized over
implementations.

The ``s3`` param runs when ``BULDOZ_TEST_S3_ENDPOINT`` points at an S3
server that makes ``If-None-Match`` atomic (VersityGW in CI and locally:
``podman run -p 19200:7070 -e ROOT_ACCESS_KEY=buldoz
-e ROOT_SECRET_KEY=buldoz-secret versity/versitygw posix /tmp``).
Credentials: ``BULDOZ_TEST_S3_ACCESS_KEY`` / ``..._SECRET_KEY``."""

from __future__ import annotations

import os
import uuid

import pytest

from store_client import StoreProcess

S3_ENDPOINT = os.environ.get("BULDOZ_TEST_S3_ENDPOINT")
S3_BUCKET = os.environ.get("BULDOZ_TEST_S3_BUCKET", "buldoz-test")
STORE_KINDS = ["sqlite", pytest.param("s3", marks=pytest.mark.skipif(not S3_ENDPOINT, reason="BULDOZ_TEST_S3_ENDPOINT unset"))]


@pytest.fixture(scope="session")
def s3_bucket():
    """Credentials in the environment (inherited by store-rpc processes) and the test bucket."""
    import boto3
    from botocore.exceptions import ClientError

    os.environ.setdefault("AWS_ACCESS_KEY_ID", os.environ.get("BULDOZ_TEST_S3_ACCESS_KEY", "buldoz"))
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", os.environ.get("BULDOZ_TEST_S3_SECRET_KEY", "buldoz-secret"))
    client = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1")
    try:
        client.create_bucket(Bucket=S3_BUCKET)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise
    return S3_BUCKET


def _url(kind: str, tmp_path, request) -> str:
    if kind == "sqlite":
        return f"sqlite:{tmp_path / 'state.db'}"
    if kind == "s3":
        bucket = request.getfixturevalue("s3_bucket")
        return f"s3://{bucket}/st-{uuid.uuid4().hex[:12]}?endpoint={S3_ENDPOINT}&region=us-east-1"
    raise ValueError(kind)


@pytest.fixture(params=STORE_KINDS)
def store_kind(request) -> str:
    return request.param


@pytest.fixture
def store_url(store_kind, tmp_path, request) -> str:
    """URL of a fresh, *uninitialized* store."""
    return _url(store_kind, tmp_path, request)


class Spawner:
    """Starts store-rpc processes on one store and closes them at teardown."""

    def __init__(self, url: str):
        self.url = url
        self.procs: list[StoreProcess] = []

    def __call__(self, *, test_mode: bool = True) -> StoreProcess:
        proc = StoreProcess(self.url, test_mode=test_mode)
        self.procs.append(proc)
        return proc

    def close(self) -> None:
        for proc in self.procs:
            proc.close()


@pytest.fixture
def spawn(store_url):
    """Factory of processes on an uninitialized store."""
    spawner = Spawner(store_url)
    yield spawner
    spawner.close()


@pytest.fixture
def store(spawn):
    """Factory of processes on an initialized store (``store()`` → process)."""
    first = spawn()
    first.call("init")
    yield spawn
