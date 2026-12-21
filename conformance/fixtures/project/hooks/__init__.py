"""The sample project provider of the conformance suite (19 § Conformance):
one observable type (with a sensitive input) and one not-observable one.
``PP_RAN_DIR`` records every worker start (one file per import), so tests
can count process launches (PP-01's "worker started once", PP-04's "no
worker spawned" later)."""

import os
import time
from pathlib import Path

from buldoz_provider import project

_ran = os.environ.get("PP_RAN_DIR")
if _ran:
    Path(_ran).mkdir(parents=True, exist_ok=True)
    (Path(_ran) / f"{os.getpid()}-{time.time_ns()}").touch()


class Webhook(project.Resource):
    """A webhook registered on an internal API (observable)."""

    schema_version = 1
    url: project.Input[str]
    token: project.Input[str] = project.input(sensitive=True, required=False)
    hook_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx): ...

    def read(self, identifier, ctx): ...

    def update(self, identifier, desired, prior, ctx): ...

    def delete(self, identifier, prior, ctx): ...


class Marker(project.Resource):
    """No read: not observable (19 § Not observable resources)."""

    note: project.Input[str]
    marker_id: project.Output[str] = project.output(identifier=True)

    def create(self, desired, ctx): ...
