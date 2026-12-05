"""Fixtures for the ST-* suite: one store per test, parametrized over
implementations. Step 3 adds an ``s3`` param (MinIO)."""

from __future__ import annotations

import pytest
from store_client import StoreProcess

STORE_KINDS = ["sqlite"]


def _url(kind: str, tmp_path) -> str:
    if kind == "sqlite":
        return f"sqlite:{tmp_path / 'state.db'}"
    raise ValueError(kind)


@pytest.fixture(params=STORE_KINDS)
def store_url(request, tmp_path) -> str:
    """URL of a fresh, *uninitialized* store."""
    return _url(request.param, tmp_path)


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
