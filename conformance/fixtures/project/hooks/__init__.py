"""The sample project provider of the conformance suite (19 § Conformance):
one observable type with ``tags`` ownership and a sensitive input
(``Webhook``), one not-observable type (``Marker``: no read), one observable
``state_only`` type with a sensitive generated output (``ApiKey``).

Its "remote API" is a JSON file per type under ``PP_STORE`` — the
provider's own store, which tests edit out of band (PP-08 drift). Test
hooks, all through environment variables the declaration's ``env`` sets:

- ``PP_RAN_DIR``: one file per worker start (PP-01 "worker started once",
  PP-04 "no worker spawned");
- ``PP_CALLS``: one JSON line per operation ``{op, type, phase}`` (PP-07's
  call log: a not-observable type is never read);
- ``PP_STORE/inject.json``: ``{"<op>:<type>": "<error class>"}`` — the next
  such operation raises that taxonomy class (CF-02 error classes);
- ``PP_STORE/crash.json``: ``{"<op>:<type>": true}`` — the next such
  operation does its work, then the worker dies before answering (C2);
- ``PP_STORE/env-<pid>.json``: the names of the worker's environment
  variables, written at import (PP-11);
- ``PP_SECRET_SHA``: the sha256 of a secret value; each call log line then
  says whether that value was among the call's arguments (``secret``,
  PP-09: it reaches the worker only in the apply call).

PP-09 also has it print and log a sensitive input (``Webhook.create``):
the worker's output must come out redacted.

It writes only under ``PP_STORE``, ``PP_RAN_DIR`` and ``PP_CALLS`` — what
its declaration allows (19 § Allowances: deny-all by default).
"""

import fcntl
import hashlib
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from buldoz_provider import project

_ran = os.environ.get("PP_RAN_DIR")
if _ran:
    Path(_ran).mkdir(parents=True, exist_ok=True)
    (Path(_ran) / f"{os.getpid()}-{time.time_ns()}").touch()

if os.environ.get("PP_STORE"):
    Path(os.environ["PP_STORE"]).mkdir(parents=True, exist_ok=True)
    (Path(os.environ["PP_STORE"]) / f"env-{os.getpid()}.json").write_text(json.dumps(sorted(os.environ)), "utf-8")

_ERRORS = {cls.error_class: cls for cls in (
    project.Transient, project.Throttled, project.AlreadyExists, project.PreconditionFailed,
    project.DependencyViolation, project.OperationInProgress, project.NotFound, project.Invalid,
    project.Forbidden, project.QuotaExceeded, project.Fatal)}


def _store_dir() -> Path:
    path = Path(os.environ.get("PP_STORE") or "/nonexistent-pp-store")
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _locked():
    with open(_store_dir() / ".lock", "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _load(name: str) -> dict:
    file = _store_dir() / name
    return json.loads(file.read_text("utf-8")) if file.is_file() else {}


def _save(name: str, data: dict) -> None:
    file = _store_dir() / name
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), "utf-8")
    os.replace(tmp, file)


def _log(op: str, type_name: str, phase: str, **extra) -> None:
    calls = os.environ.get("PP_CALLS")
    if calls:
        with open(calls, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"op": op, "type": type_name, "phase": phase, **extra}) + "\n")


def _strings(value) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []


def _record(op: str, ctx, args=()) -> None:
    probe = os.environ.get("PP_SECRET_SHA")
    extra = {}
    if probe:
        extra["secret"] = any(hashlib.sha256(s.encode()).hexdigest() == probe for s in _strings(list(args)))
    _log(op, ctx.type, ctx.phase, **extra)


def _hooks(op: str, ctx, *args) -> None:
    """Log the call (and whether the PP-09 secret was among ``args``); raise
    an injected error (one shot)."""
    _record(op, ctx, args)
    key = f"{op}:{ctx.type}"
    with _locked():
        inject = _load("inject.json")
        error = inject.pop(key, None)
        if error is not None:
            _save("inject.json", inject)
    if error is not None:
        raise _ERRORS[error](f"injected {error} on {key}", code=f"Injected{error}")


def _maybe_crash(op: str, ctx) -> None:
    """The work is done; die before answering when asked to (C2, one shot)."""
    key = f"{op}:{ctx.type}"
    with _locked():
        crash = _load("crash.json")
        if not crash.pop(key, None):
            return
        _save("crash.json", crash)
    os._exit(17)


class _Stored:
    """CRUD over ``PP_STORE/<Type>.json``; ``ID`` names the identifier output."""

    ID = ""

    @classmethod
    def _file(cls) -> str:
        return f"{cls.__name__}.json"

    def _put(self, ident: str, values: dict) -> None:
        with _locked():
            data = _load(self._file())
            data[ident] = values
            _save(self._file(), data)

    def _get(self, ident: str):
        with _locked():
            return _load(self._file()).get(ident)

    def _drop(self, ident: str) -> None:
        with _locked():
            data = _load(self._file())
            data.pop(ident, None)  # idempotent: absent is done
            _save(self._file(), data)


class Webhook(_Stored, project.Resource):
    """A webhook registered on an internal API (observable, tags ownership)."""

    ID = "hook_id"
    schema_version = 1
    ownership = "tags"
    url: project.Input[str]
    token: project.Input[str] = project.input(sensitive=True, required=False)
    labels: project.Input[dict] = project.input(required=False, tags=True)
    hook_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx):
        _hooks("create", ctx, desired)
        if desired.get("token"):  # PP-09: printed and logged, it must come out redacted
            print(f"webhook token {desired['token']}")
            ctx.log.info("creating a webhook with token %s", desired["token"])
        ident = "wh-" + uuid.uuid4().hex[:10]
        self._put(ident, {**desired, "hook_id": ident})
        _maybe_crash("create", ctx)
        return {"hook_id": ident}

    def read(self, identifier, ctx):
        _hooks("read", ctx, identifier)
        values = self._get(identifier["hook_id"])
        return None if values is None else {k: v for k, v in values.items() if k != "token"}

    def list(self, ctx):
        _hooks("list", ctx)
        with _locked():
            return [{k: v for k, v in values.items() if k != "token"} for values in _load(self._file()).values()]

    def update(self, identifier, desired, prior, ctx):
        _hooks("update", ctx, identifier, desired, prior)
        if self._get(identifier["hook_id"]) is None:
            raise project.NotFound(f"no webhook {identifier['hook_id']}")
        self._put(identifier["hook_id"], {**desired, "hook_id": identifier["hook_id"]})
        _maybe_crash("update", ctx)

    def delete(self, identifier, prior, ctx):
        _hooks("delete", ctx, identifier, prior)
        self._drop(identifier["hook_id"])
        _maybe_crash("delete", ctx)


class Marker(_Stored, project.Resource):
    """No read: not observable (19 § Not observable resources). Every call
    is kept in the store's history so tests see what ran."""

    ID = "marker_id"
    note: project.Input[str]
    slot: project.Input[str] = project.input(required=False, create_only=True)
    marker_id: project.Output[str] = project.output(identifier=True)

    def _history(self, op: str, values: dict) -> None:
        with _locked():
            history = _load("Marker.history.json").get("calls", [])
            history.append({"op": op, **values})
            _save("Marker.history.json", {"calls": history})

    def create(self, desired, ctx):
        _hooks("create", ctx, desired)
        ident = "mk-" + uuid.uuid4().hex[:10]
        self._put(ident, {**desired, "marker_id": ident})
        self._history("create", {"marker_id": ident, "note": desired.get("note")})
        _maybe_crash("create", ctx)
        return {"marker_id": ident}

    def update(self, identifier, desired, prior, ctx):
        _hooks("update", ctx, identifier, desired, prior)
        self._put(identifier["marker_id"], {**desired, "marker_id": identifier["marker_id"]})
        self._history("update", {"marker_id": identifier["marker_id"], "note": desired.get("note"),
                                 "prior_note": prior.get("note")})
        _maybe_crash("update", ctx)

    def delete(self, identifier, prior, ctx):
        """Idempotent (19): the identifier may be unknown (an interrupted
        create); ``prior`` carries what was applied."""
        _hooks("delete", ctx, identifier, prior)
        ident = (identifier or {}).get("marker_id")
        if ident:
            self._drop(ident)
        self._history("delete", {"marker_id": ident, "note": prior.get("note")})
        _maybe_crash("delete", ctx)


class ApiKey(_Stored, project.Resource):
    """An API key (observable, state_only): the secret is generated by the
    create and never readable again."""

    ID = "key_id"
    name: project.Input[str]
    key_id: project.Output[str] = project.output(identifier=True)
    secret: project.Output[str] = project.output(sensitive=True)

    def create(self, desired, ctx):
        _hooks("create", ctx, desired)
        ident = "key-" + uuid.uuid4().hex[:10]
        self._put(ident, {**desired, "key_id": ident})
        return {"key_id": ident, "secret": "sk-" + uuid.uuid4().hex}

    def read(self, identifier, ctx):
        _hooks("read", ctx, identifier)
        return self._get(identifier["key_id"])

    def delete(self, identifier, prior, ctx):
        _hooks("delete", ctx, identifier, prior)
        self._drop(identifier["key_id"])
