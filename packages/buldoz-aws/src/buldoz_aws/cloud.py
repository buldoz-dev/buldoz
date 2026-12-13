"""``AwsCloud``: the fake daemon's ``cloud.*`` operation API (buldoz_fake
PROTOCOL.md), served by botocore against AWS (or Floci).

The registry-driven provider surfaces of buldoz_fake (``Extension``,
plain ``Provider``) call a narrow set of operations — ``create``, ``read``,
``update``, ``delete``, ``tag``, ``untag``, ``list``, ``whoami``, ``config``,
``put_secret``, ``secret_meta`` — and act on *views*::

    {pid, type, identifier, properties, etag, created_at, status}

This module implements exactly those operations on top of per-type drivers
(types/), so the AWS provider reuses the whole extension and tfplugin6 logic
(tags on create vs after, foreign-tag preservation, composite steps, recover
candidates, plain-mode plans). See docs/plan/m2-aws.md.

Endpoint and credentials are botocore's usual ones: ``AWS_ENDPOINT_URL``
(Floci), ``AWS_ACCESS_KEY_ID``/profiles/SSO/web identity… Per-phase
credentials handed by the engine (``UpdateCredentials``) take precedence when
they carry access keys.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any
from urllib.parse import quote, unquote

import botocore.session
from botocore.config import Config

from buldoz_fake.client import CloudError
from buldoz_fake.registry import FakeRegistry, TypeSpec

from . import cloudcontrol
from .errors import cloud_error, from_botocore
from .types import DRIVERS
from .types.base import Ctx, Driver, Found, tags_of

MARKER_PREFIXES = ("buldoz:", "buldoz-")
_READ_AFTER_WRITE_TRIES = 6  # eventual consistency right after a create (≈3 s in total)


def local_type(type_name: str) -> str:
    """``aws:AWS::SQS::Queue`` → ``AWS::SQS::Queue`` (the pid's ``<type>``, 03)."""
    return type_name.split(":", 1)[1]


def pid_for(spec: TypeSpec, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
    """03 § pid, ``aws`` row: ``aws/<partition>/<account>/<region|->/<type>/<primary>``.
    The primary values are URL-encoded and joined by ``|`` in sorted key order."""
    region = "-" if spec.global_location else instance["region"]
    ident = "|".join(quote(str(identifier[k]), safe="") for k in sorted(identifier))
    return f"aws/{instance.get('partition', 'aws')}/{instance['account']}/{region}/{local_type(spec.name)}/{ident}"


def identifier_from_pid(spec: TypeSpec, pid: str) -> dict[str, Any]:
    """Inverse of ``pid_for``: the primary identifier from a pid's last segment."""
    values = [unquote(v) for v in pid.rsplit("/", 1)[1].split("|")]
    return dict(zip(sorted(spec.primary), values, strict=True))


class _Guarded:
    """A botocore client whose calls raise ``CloudError`` (05 class) instead of
    botocore exceptions, paginators included: drivers test ``error_class``."""

    def __init__(self, client: Any):
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if name == "get_paginator":
            return lambda op: _GuardedPaginator(attr(op))
        if not callable(attr) or name.startswith("_") or name in ("can_paginate",):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            try:
                return attr(*args, **kwargs)
            except CloudError:
                raise
            except Exception as exc:
                raise from_botocore(exc) from exc

        return call


class _GuardedPaginator:
    def __init__(self, paginator: Any):
        self._paginator = paginator

    def paginate(self, **params: Any) -> Any:
        try:
            yield from self._paginator.paginate(**params)
        except CloudError:
            raise
        except Exception as exc:
            raise from_botocore(exc) from exc


class Clients:
    """botocore clients for one instance (region) and one credential set, created lazily."""

    def __init__(self, session: botocore.session.Session, region: str, credentials: dict[str, Any] | None):
        self._session = session
        self._region = region
        self._credentials = credentials or {}
        self._clients: dict[str, Any] = {}
        self._lock = threading.Lock()

    def get(self, service: str) -> Any:
        with self._lock:
            client = self._clients.get(service)
            if client is None:
                endpoint = os.environ.get("AWS_ENDPOINT_URL")
                config = Config(
                    retries={"total_max_attempts": 1},  # the engine retries (05 § error taxonomy, AIMD)
                    connect_timeout=10, read_timeout=60,
                    s3={"addressing_style": "path"} if endpoint else None,
                )
                keys = {}
                if self._credentials.get("access_key_id"):
                    keys = {"aws_access_key_id": self._credentials["access_key_id"],
                            "aws_secret_access_key": self._credentials.get("secret_access_key"),
                            "aws_session_token": self._credentials.get("session_token")}
                region = "us-east-1" if service in ("iam",) else self._region
                client = self._clients[service] = _Guarded(self._session.create_client(
                    service, region_name=region, config=config, **keys))
            return client


class AwsCloud:
    """Implements the fake daemon's ``cloud.*`` operations against AWS."""

    def __init__(self, registry: FakeRegistry):
        self._registry = registry
        self._session = botocore.session.Session()
        self._clients: dict[tuple[str, str], Clients] = {}
        self._credentials: dict[str, dict[str, Any]] = {}  # credential set name → material
        self._lock = threading.Lock()
        self._local = threading.local()  # credential set of the operation running on this thread

    # -- plumbing ------------------------------------------------------------------

    def set_credentials(self, name: str, credentials: dict[str, Any] | None) -> None:
        with self._lock:
            self._credentials[name] = credentials or {}
            self._clients = {k: v for k, v in self._clients.items() if k[1] != name}

    def _use_auth(self, auth: dict[str, Any] | None) -> None:
        """10 § Phases, step 12: the credentials the engine handed for this
        call's (backend, phase) via UpdateCredentials. Key material selects a
        credential set (named by a digest, never logged); none = ambient."""
        material = (auth or {}).get("credentials") or {}
        if not material.get("access_key_id"):
            self._local.credentials = ""
            return
        name = "set-" + hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:16]
        with self._lock:
            known = self._credentials.get(name) == material
        if not known:
            self.set_credentials(name, material)
        self._local.credentials = name

    def clients(self, instance: dict[str, Any], credentials: str | None = None) -> Clients:
        if credentials is None:
            credentials = getattr(self._local, "credentials", "")
        key = (instance.get("region", ""), credentials)
        with self._lock:
            clients = self._clients.get(key)
            if clients is None:
                clients = self._clients[key] = Clients(self._session, instance.get("region") or "us-east-1",
                                                       self._credentials.get(credentials))
            return clients

    def _driver(self, type_name: str) -> tuple[TypeSpec, Driver]:
        try:
            spec = self._registry.get(type_name)
        except KeyError:
            raise cloud_error("Invalid", "UnknownType", f"unknown type {type_name!r}") from None
        driver = DRIVERS.get(type_name)
        if driver is None:
            raise cloud_error("Invalid", "NoDriver", f"{type_name} has no AWS driver")
        return spec, driver

    def _ctx(self, instance: dict[str, Any], type_name: str) -> tuple[Ctx, Driver]:
        spec, driver = self._driver(type_name)
        return Ctx(self.clients(instance), instance, spec), driver

    def view(self, ctx: Ctx, found: Found) -> dict[str, Any]:
        return {
            "pid": pid_for(ctx.spec, ctx.instance, found.identifier),
            "type": ctx.spec.name,
            "identifier": dict(found.identifier),
            "properties": found.properties,
            "etag": "",  # AWS control planes have no entity tags for these types
            "created_at": found.created_at,
            "status": "ready",
        }

    def cloud(self, op: str, /, **params: Any) -> Any:
        """Same calling convention as ``FakeCloudClient.cloud``; failures are ``CloudError``."""
        handler = getattr(self, "op_" + op, None)
        if handler is None:
            raise cloud_error("Invalid", "UnsupportedOperation", f"operation {op!r} is not served by the AWS provider")
        self._use_auth(params.pop("auth", None))
        try:
            return handler(**params)
        except CloudError:
            raise
        except Exception as exc:  # botocore → 05 taxonomy
            raise from_botocore(exc) from exc

    # -- operations ----------------------------------------------------------------

    def op_config(self, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"extension": True, "profile": "aws"}

    def op_whoami(self, credentials: dict[str, Any] | None = None) -> dict[str, Any]:
        credentials = credentials or {}
        name = "whoami"
        self.set_credentials(name, credentials if credentials.get("access_key_id") else None)
        sts = self.clients({"region": credentials.get("region") or "us-east-1"}, name).get("sts")
        who = sts.get_caller_identity()
        arn = who["Arn"]
        return {"principal": arn, "identity": {"partition": arn.split(":")[1], "account": who["Account"]}}

    def op_read(self, instance: dict[str, Any], type: str, identifier: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        ctx, driver = self._ctx(instance, type)
        return self.view(ctx, driver.read(ctx, identifier))

    def _read_back(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any]) -> Found:
        """Read right after a write: AWS reads are eventually consistent."""
        delay = 0.1
        for attempt in range(_READ_AFTER_WRITE_TRIES):
            try:
                return driver.read(ctx, identifier)
            except CloudError as exc:
                if exc.error_class != "NotFound" or attempt == _READ_AFTER_WRITE_TRIES - 1:
                    raise
            time.sleep(delay)
            delay *= 2
        raise AssertionError("unreachable")

    def op_create(self, instance: dict[str, Any], type: str, properties: dict[str, Any],  # noqa: A002
                  client_token: str | None = None) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        props = dict(properties)
        tag_prop = ctx.spec.tag_property
        tags = tags_of({"Tags": props.pop(tag_prop)}) if tag_prop and tag_prop in props else None
        unknown = set(props) - ctx.spec.properties
        if unknown:
            raise cloud_error("Invalid", "UnknownProperty", f"{type}: unknown properties {sorted(unknown)}")
        if cloudcontrol.mode(instance, type) == "cloudcontrol":
            return self._cc_create(ctx, driver, props, tags, client_token)
        identifier = driver.create(ctx, props, tags, client_token)
        return {"done": {**self.view(ctx, self._read_back(ctx, driver, identifier)), "generated": {}}}

    # -- Cloud Control (M3, cloudcontrol.py) -------------------------------------------

    def _cc_create(self, ctx: Ctx, driver: Driver, props: dict[str, Any], tags: dict[str, str] | None,
                   client_token: str | None) -> dict[str, Any]:
        params: dict[str, Any] = {"TypeName": local_type(ctx.spec.name),
                                  "DesiredState": json.dumps(driver.cc_desired(ctx, props, tags), sort_keys=True)}
        if client_token:
            params["ClientToken"] = client_token
        event = ctx.client("cloudcontrol").create_resource(**params)["ProgressEvent"]
        return self._cc_progress(ctx, driver, event, "create", None, tags)

    def _cc_progress(self, ctx: Ctx, driver: Driver, event: dict[str, Any], op: str,
                     identifier: dict[str, Any] | None, tags: dict[str, str] | None = None) -> dict[str, Any]:
        """One ProgressEvent → ``pending`` (still running) or ``done``; FAILED raises."""
        status = event.get("OperationStatus")
        if status in cloudcontrol.IN_PROGRESS:
            known = identifier
            if known is None and event.get("Identifier"):
                known = cloudcontrol.identifier_of(ctx.spec.primary, event["Identifier"])
            token = cloudcontrol.encode_token(ctx.instance, op, ctx.spec.name, event["RequestToken"], identifier)
            return {"pending": {"token": token, "identifier": known}}
        if status == "FAILED":
            raise cloudcontrol.failure(event)
        if status != "SUCCESS":
            raise cloud_error("Fatal", "CloudControlStatus", f"unexpected Cloud Control status {status!r}")
        if op == "delete":
            return {"done": {"pid": pid_for(ctx.spec, ctx.instance, identifier or {}), "deleted": True}}
        found = self._read_back(ctx, driver, cloudcontrol.identifier_of(ctx.spec.primary, event["Identifier"]))
        # A create that "succeeds" on an existing object (SQS: same name, same
        # attributes) must not claim a foreign one: our own create carries our markers.
        wanted = {k: v for k, v in (tags or {}).items() if k.startswith(MARKER_PREFIXES)}
        have = tags_of(found.properties)
        if wanted and any(have.get(k) != v for k, v in wanted.items()):
            raise cloud_error("AlreadyExists", "AlreadyExists",
                              f"{local_type(ctx.spec.name)} {event['Identifier']} already exists and is not "
                              "owned by this address")
        return {"done": {**self.view(ctx, found), "generated": {}}}

    def _cc_delete(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any]) -> dict[str, Any]:
        event = ctx.client("cloudcontrol").delete_resource(
            TypeName=local_type(ctx.spec.name),
            Identifier=cloudcontrol.cc_identifier(ctx.spec.primary, identifier))["ProgressEvent"]
        return self._cc_progress(ctx, driver, event, "delete", identifier)

    def _changes(self, ctx: Ctx, patch: dict[str, Any], current: Found) -> dict[str, Any]:
        """Keys of ``patch`` whose value differs from the current object (``None``
        compares as the registry default). A create-only change is refused: the
        planner replaces instead (03 § replace)."""
        out = {}
        for key, value in patch.items():
            want = value if value is not None else ctx.spec.meta(key).get("default")
            have = current.properties.get(key)
            if want == have or (want is None and have in (None, [], {})):
                continue
            if key in ctx.spec.create_only:
                raise cloud_error("Invalid", "CreateOnly", f"{ctx.spec.name}.{key} cannot change after create")
            out[key] = value
        return out

    def op_update(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                  properties: dict[str, Any], step: str | None = None, etag: str | None = None) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        current = driver.read(ctx, identifier)
        if ctx.spec.steps:
            if not step:
                raise cloud_error("Invalid", "StepRequired", f"{type} is composite: an update names its step")
            driver.update_step(ctx, identifier, step, properties, current)
        else:
            patch = {k: v for k, v in properties.items() if k != ctx.spec.tag_property}
            changes = self._changes(ctx, patch, current)
            if changes:
                driver.update(ctx, identifier, changes, current)
        return {"done": self.view(ctx, self._read_back(ctx, driver, identifier))}

    def op_delete(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                  step: str | None = None) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        pid = pid_for(ctx.spec, instance, identifier)
        if step:
            driver.delete_step(ctx, identifier, step)
            return {"done": {"pid": pid, "emptied": True}}
        if cloudcontrol.mode(instance, type) == "cloudcontrol":
            return self._cc_delete(ctx, driver, identifier)
        driver.delete(ctx, identifier)
        return {"done": {"pid": pid, "deleted": True}}

    def op_tag(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
               tags: list[dict[str, str]]) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        driver.tag(ctx, identifier, tags_of({"Tags": tags}))
        return {"done": self.view(ctx, self._read_back(ctx, driver, identifier))}

    def op_untag(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                 keys: list[str]) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        driver.untag(ctx, identifier, list(keys))
        return {"done": self.view(ctx, self._read_back(ctx, driver, identifier))}

    def op_list(self, instance: dict[str, Any], type: str, selector: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        ctx, driver = self._ctx(instance, type)
        if len(selector) != 1:
            raise cloud_error("Invalid", "BadSelector", f"exactly one selector, got {sorted(selector)}")
        (kind, value), = selector.items()
        if kind not in ctx.spec.selectors and kind != "inventory":
            raise cloud_error("Invalid", "UnsupportedSelector", f"{type} does not support {kind}")
        absent: list[dict[str, Any]] = []
        if kind == "by_ids":
            found, absent = driver.read_many(ctx, list(value))
        elif kind == "by_owner":
            found = list(driver.list_tagged(ctx, dict(value["tags"])))
        elif kind == "by_natural_key":
            keys = [dict(k) for k in value]
            found = [f for f in driver.list_all(ctx)
                     if any(all(f.properties.get(p) == v for p, v in key.items()) for key in keys)]
        elif kind == "children_of":
            found = list(driver.children(ctx, str(value["parent_id"])))
        elif kind == "inventory":
            # 06 `inventory` (step 12): existing resources managed by no stack,
            # optionally narrowed by identifiers or tags; served under resolve credentials.
            value = value or {}
            wanted = [dict(i) for i in value.get("by_ids", [])]
            want_tags = dict(value.get("tags", {}))
            pool = driver.read_many(ctx, wanted)[0] if wanted else list(driver.list_all(ctx))
            found = [f for f in pool
                     if not any(k.startswith(MARKER_PREFIXES) for k in tags_of(f.properties))
                     and all(tags_of(f.properties).get(k) == v for k, v in want_tags.items())]
        elif kind == "unowned_since":
            since = float(value.get("since") or 0)
            prefixes = tuple(value.get("marker_prefixes") or MARKER_PREFIXES)
            found = [f for f in driver.list_all(ctx)
                     if not any(k.startswith(prefixes) for k in tags_of(f.properties))
                     and (f.created_at is None or f.created_at >= since)]
        else:
            raise cloud_error("Invalid", "UnsupportedSelector", f"selector {kind} is not served by the AWS provider")
        return {"items": [self.view(ctx, f) for f in found], "absent": absent, "done": True}

    def op_poll(self, token: str) -> dict[str, Any]:
        """05 `poll`: a Cloud Control LRO token (cloudcontrol.encode_token). An
        unknown request token is NotFound (``recover`` then identifies instead)."""
        lro = cloudcontrol.decode_token(token)
        ctx, driver = self._ctx(lro["instance"], lro["type"])
        try:
            event = ctx.client("cloudcontrol").get_resource_request_status(
                RequestToken=lro["request_token"])["ProgressEvent"]
        except CloudError as exc:
            if exc.code == "RequestTokenNotFoundException":
                raise cloud_error("NotFound", exc.code, f"Cloud Control request {lro['request_token']} is unknown") \
                    from None
            raise
        return self._cc_progress(ctx, driver, event, lro["op"], lro["identifier"])

    def op_find_by_token(self, instance: dict[str, Any], type: str, client_token: str) -> dict[str, Any]:  # noqa: A002
        return {"items": []}  # no client-token type in this slice

    # -- secret sinks (15 § Sinks): SSM SecureString ------------------------------------

    @staticmethod
    def _ssm_name(uri: str) -> str:
        scheme, _, name = uri.partition(":")
        if scheme != "ssm" or not name:
            raise cloud_error("Invalid", "UnsupportedSink", f"sink {uri!r}: only ssm:<parameter name> is supported")
        return name

    def op_put_secret(self, uri: str, value: str, tags: dict[str, str] | None = None,
                      instance: dict[str, Any] | None = None) -> dict[str, Any]:
        ssm = self.clients(instance or {}).get("ssm")
        name = self._ssm_name(uri)
        out = ssm.put_parameter(Name=name, Value=value, Type="SecureString", Overwrite=True)
        if tags:
            ssm.add_tags_to_resource(ResourceType="Parameter", ResourceId=name,
                                     Tags=[{"Key": k, "Value": v} for k, v in sorted(tags.items())])
        return {"version": out["Version"]}

    def op_secret_meta(self, uri: str, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        ssm = self.clients(instance or {}).get("ssm")
        name = self._ssm_name(uri)
        try:
            param = ssm.get_parameter(Name=name, WithDecryption=False)["Parameter"]  # never the value
        except Exception as exc:
            if from_botocore(exc).error_class == "NotFound":
                return {"exists": False}
            raise
        tags = ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=name).get("TagList") or []
        return {"exists": True, "version": param.get("Version"),
                "tags": {t["Key"]: t["Value"] for t in tags}}

    def op_get_secret(self, uri: str, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        """10 § Phases (`secrets`), step 12: ``ssm:<parameter>`` (SecureString,
        decrypted) or ``secretsmanager:<secret id>`` (SecretString)."""
        scheme, _, name = uri.partition(":")
        if scheme == "ssm" and name:
            param = self.clients(instance or {}).get("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]
            return {"value": param["Value"], "version": str(param.get("Version", ""))}
        if scheme == "secretsmanager" and name:
            out = self.clients(instance or {}).get("secretsmanager").get_secret_value(SecretId=name)
            if "SecretString" not in out:
                raise cloud_error("Invalid", "BinarySecret", f"{uri}: binary secrets are not supported")
            return {"value": out["SecretString"], "version": out.get("VersionId", "")}
        raise cloud_error("Invalid", "UnsupportedSecretRef", f"secret ref {uri!r}: ssm:<name> or secretsmanager:<id>")
