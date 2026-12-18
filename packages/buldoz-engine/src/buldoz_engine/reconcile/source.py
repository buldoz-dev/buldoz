"""The reconciled source: a git repository's ref, resolved to a commit at
each iteration and checked out by revision (17 § Enrollment: "Source
fetches are cached by revision").

Local implementation with the ``git`` command: one bare mirror per
repository URL under the cache directory, fetched under a file lock (several
workers on one machine share it), and one exported tree per revision
(``git archive``), written once and then only read."""

from __future__ import annotations

import fcntl
import hashlib
import io
import os
import shutil
import subprocess
import tarfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["Checkout", "SourceError", "default_cache_dir", "fetch"]

_GIT_TIMEOUT = 300.0


class SourceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Checkout:
    revision: str  # the commit reconciled
    root: Path  # the repository tree at that commit
    program: Path  # root / source.path: where buldoz.toml is


def default_cache_dir() -> Path:
    base = os.environ.get("BULDOZ_RECONCILE_CACHE")
    if base:
        return Path(base)
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "buldoz" / "reconcile"


def _git(*args: str, cwd: Path | None = None, binary: bool = False) -> Any:
    # no prompt for credentials, no user/system config deciding what runs
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, timeout=_GIT_TIMEOUT)
    except FileNotFoundError:
        raise SourceError("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise SourceError(f"git {args[0]}: timed out after {_GIT_TIMEOUT:.0f}s") from None
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise SourceError(f"git {args[0]}: {message[-1] if message else f'exit {proc.returncode}'}")
    return proc.stdout if binary else proc.stdout.decode("utf-8", "replace")


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _repo_dir(cache: Path, url: str) -> Path:
    return cache / "sources" / hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]


def fetch(source: Mapping[str, Any], cache: Path | None = None) -> Checkout:
    """Resolve ``source.ref`` to the commit at its head now and return that
    revision's tree (fetched once per revision)."""
    if source.get("credentials"):
        raise SourceError("source credentials (secret refs) come with the AWS runtime (M6.6): a local "
                          "reconciler uses the machine's git credentials")
    url, ref, path = str(source["git"]), str(source["ref"]), str(source.get("path") or ".")
    base = _repo_dir(Path(cache or default_cache_dir()), url)
    mirror = base / "repo.git"
    with _locked(base / "lock"):
        if not (mirror / "HEAD").is_file():
            shutil.rmtree(mirror, ignore_errors=True)
            _git("init", "--quiet", "--bare", str(mirror))
        # the ref's head now: a branch, else a tag (peeled to its commit)
        _git("fetch", "--quiet", "--no-tags", "--force", url, f"+{ref}:refs/buldoz/source", cwd=mirror)
        revision = _git("rev-parse", "--verify", "refs/buldoz/source^{commit}", cwd=mirror).strip()
        tree = base / "trees" / revision
        if not (tree / ".buldoz-complete").is_file():
            shutil.rmtree(tree, ignore_errors=True)
            partial = base / "trees" / f".{revision}.partial"
            shutil.rmtree(partial, ignore_errors=True)
            partial.mkdir(parents=True)
            archive = _git("archive", "--format=tar", revision, cwd=mirror, binary=True)
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
                tar.extractall(partial, filter="data")
            (partial / ".buldoz-complete").write_text(revision + "\n", "utf-8")
            partial.rename(tree)
    program = tree if path == "." else tree / path
    if not program.resolve().is_relative_to(tree.resolve()):
        raise SourceError(f"source path {path!r} leaves the repository")
    if not program.is_dir():
        raise SourceError(f"source path {path!r} does not exist at {revision[:12]}")
    return Checkout(revision, tree, program)
