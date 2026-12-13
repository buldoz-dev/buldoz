"""Resources and providers (12 § A2, § A6, § B2, § B4, § B6).

Resource classes are built at runtime from the registry bundle the engine
names in ``hello`` (``_bundle.py``): one class per type, keyword arguments in
snake_case mapped through the entry's ``names`` (JSON Pointer → snake name),
validated at construction with the caller's origin. The IR node is built at
construction too, so errors point at the user's line.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping
from typing import Any

from ._program import BuldozError, arm, program
from .options import Alias, CustomTimeouts, ResourceOptions
from .origin import node_origin
from .output import Output, is_sensitive, to_ir

__all__ = ["Provider", "Resource", "address_segment"]

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_KEY = re.compile(r"^[A-Za-z0-9_.@+=-]+$")
_CREDENTIAL_ARGS = {
    "profile", "access_key", "secret_key", "token", "assume_role", "assume_roles", "shared_credentials_files",
    "shared_config_files", "assume_role_with_web_identity", "credentials",
}
_DEFAULT_PARTITION = {"aws": "aws"}


def address_segment(name: Any, key: Any, origin: dict[str, Any]) -> str:
    if not isinstance(name, str) or not _NAME.match(name):
        raise BuldozError(
            f"invalid resource name {name!r}: use letters, digits, '_', '.', '-' and start with a letter or digit "
            "(12 § A2; names are never rewritten)",
            origin,
        )
    if key is None:
        return name
    if not isinstance(key, str) or not _KEY.match(key):
        raise BuldozError(f"invalid key {key!r}: allowed characters are letters, digits and _.@+=- (01)", origin)
    return f"{name}:{key}"


def _check_no_token(value: Any, what: str, origin: dict[str, Any]) -> None:
    from .output import END, START

    if isinstance(value, Output) or (isinstance(value, str) and (START in value or END in value)):
        raise BuldozError(f"{what} cannot depend on a value known only at apply (12 § A3)", origin)


# ============================================================================ providers


class Provider:
    """A backend instance of one namespace (12 § B6); emitted as IR backend ``<ns>.<name>``."""

    ns: str = ""

    def __init__(self, resource_name: str, opts: ResourceOptions | None = None, **config: Any):
        origin = node_origin()
        _check_no_token(resource_name, "a provider name", origin)
        address_segment(resource_name, None, origin)
        for arg in sorted(set(config) & _CREDENTIAL_ARGS):
            raise BuldozError(
                f"{self.ns}.Provider({arg}=…): credentials are not part of the program; configure them per "
                "phase in buldoz.toml (10, 12 § B6)",
                origin,
            )
        default_tags = config.pop("default_tags", None) or {}
        if isinstance(default_tags, Mapping) and set(default_tags) == {"tags"}:
            default_tags = default_tags["tags"]
        allowed = config.pop("allowed_account_ids", None)
        if allowed is not None:
            if not isinstance(allowed, (list, tuple)) or len(allowed) != 1:
                raise BuldozError(
                    "allowed_account_ids must name exactly one account (it becomes the backend's account)", origin
                )
            config.setdefault("account", allowed[0])
        for key, value in config.items():
            _check_no_token(value, f"provider config {key!r}", origin)
        config.setdefault("partition", _DEFAULT_PARTITION.get(self.ns, self.ns))
        self.backend_id = f"{self.ns}.{resource_name}"
        self.config = dict(config)
        self.default_tags = dict(default_tags)
        self.origin = origin
        state = program()
        if self.backend_id in state.providers:
            raise BuldozError(f"provider {self.backend_id} is declared twice", origin)
        state.providers[self.backend_id] = self
        arm()

    def ir(self) -> dict[str, Any]:
        return {"kind": self.ns, "config": dict(sorted(self.config.items()))}


def _default_provider(ns: str, origin: dict[str, Any]) -> Provider:
    from .config import Config

    state = program()
    default_id = f"{ns}.default"
    if default_id in state.providers:
        return state.providers[default_id]
    config = Config(ns)
    region, account = config.get("region"), config.get("account")
    if region is not None or account is not None:
        provider_cls = type("Provider", (Provider,), {"ns": ns})
        values = {k: v for k, v in (("region", region), ("account", account)) if v is not None}
        partition = config.get("partition")
        if partition is not None:
            values["partition"] = partition
        tags = config.get_object("default_tags")
        if tags:
            values["default_tags"] = tags
        provider = provider_cls.__new__(provider_cls)
        Provider.__init__(provider, "default", **values)
        return provider
    declared = [p for p in state.providers.values() if p.ns == ns]
    if len(declared) == 1:
        return declared[0]
    if not declared:
        raise BuldozError(
            f"no {ns} provider: declare {ns}.Provider(...) or set config keys {ns}:region/{ns}:account (12 § B6)",
            origin,
        )
    raise BuldozError(
        f"several {ns} providers ({', '.join(sorted(p.backend_id for p in declared))}) and no default "
        f"({ns}:region / {ns}:account): pass opts=ResourceOptions(provider=…) (12 § B6)",
        origin,
    )


# ============================================================================ schema helpers


class _TypeInfo:
    """Facts about one registry type the front-end needs."""

    def __init__(self, type_name: str, entry: dict[str, Any]):
        self.type_name = type_name
        self.ns = type_name.split(":", 1)[0]
        self.entry = entry
        self.schema = entry.get("schema", {})
        self.names: dict[str, str] = entry.get("names", {})
        self.read_only = {tuple(p) for p in entry.get("read_only", [])}
        self.meta: dict[str, dict[str, Any]] = entry.get("properties", {})
        ownership = entry.get("ownership", {})
        tag_property = ownership.get("tag_property")
        self.tag_property: str | None = tag_property[0] if tag_property else None
        self.tag_format: str | None = ownership.get("tag_format")
        self.primary = [p[0] for p in entry.get("identity", {}).get("primary", []) if p]
        top = self.schema.get("properties", {})
        # snake -> registry name, top level
        self.top: dict[str, str] = {}
        for prop in top:
            snake = self.names.get(f"/{prop}")
            if snake:
                self.top[snake] = prop
        self.aliases: dict[str, str] = {}
        for pointer, meta in self.meta.items():
            if pointer.count("/") == 1:
                for alias in meta.get("classic_aliases", []):
                    self.aliases[alias] = pointer[1:]

    # pointer helpers ---------------------------------------------------------

    @staticmethod
    def pointer(path: list[Any]) -> str:
        return "".join("/" + ("*" if isinstance(p, int) else str(p)) for p in path)

    def child_name(self, path: list[Any], snake: str) -> str | None:
        prefix = self.pointer(path) + "/"
        for pointer, name in self.names.items():
            if name == snake and pointer.startswith(prefix) and "/" not in pointer[len(prefix):]:
                return pointer[len(prefix):]
        return None

    def resolve(self, schema: dict[str, Any]) -> dict[str, Any]:
        seen = 0
        while "$ref" in schema and seen < 32:
            ref = schema["$ref"]
            node: Any = self.schema
            for part in ref.lstrip("#/").split("/"):
                node = node.get(part, {})
            schema = node
            seen += 1
        return schema

    def snake_path(self, dotted: str, origin: dict[str, Any]) -> list[Any]:
        """``"redrive_policy.max_receive_count"`` → registry path list."""
        path: list[Any] = []
        for part in dotted.split("."):
            if part.isdigit():
                path.append(int(part))
                continue
            name = self.child_name(path, part)
            if name is None:
                schema = self.schema_at(path)
                if part in schema.get("properties", {}):
                    name = part
                else:
                    raise BuldozError(f"{self.type_name}: no property {dotted!r} (at {part!r})", origin)
            path.append(name)
        return path

    def schema_at(self, path: list[Any]) -> dict[str, Any]:
        schema = self.resolve(self.schema)
        for part in path:
            if isinstance(part, int):
                schema = self.resolve(schema.get("items", {}))
            else:
                schema = self.resolve(schema.get("properties", {}).get(part, {}))
        return schema


def _suggest(word: str, candidates: list[str]) -> str:
    match = difflib.get_close_matches(word, candidates, n=1, cutoff=0.6)
    return f"; did you mean {match[0]!r}?" if match else ""


def _check_literal(info: _TypeInfo, schema: dict[str, Any], value: Any, path: list[Any], origin: Any) -> None:
    """Literal checks of the schema subset (12 § B2): type, enum, pattern,
    lengths, bounds. Values that are not literals at synth are skipped."""
    from .output import END, START

    if isinstance(value, dict) and "$t" in value:
        return
    where = "/".join(str(p) for p in path)
    expected = schema.get("type")
    kinds = {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "array": lambda v: isinstance(v, list),
        "object": lambda v: isinstance(v, dict),
    }
    if isinstance(expected, str) and expected in kinds and not kinds[expected](value):
        raise BuldozError(f"{info.type_name}: {where} must be {expected}, got {type(value).__name__}", origin)
    if "enum" in schema and value not in schema["enum"]:
        raise BuldozError(f"{info.type_name}: {where} must be one of {schema['enum']}, got {value!r}", origin)
    if isinstance(value, str) and not (START in value or END in value):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise BuldozError(f"{info.type_name}: {where} {value!r} does not match {schema['pattern']}", origin)
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise BuldozError(f"{info.type_name}: {where} is longer than {schema['maxLength']}", origin)
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise BuldozError(f"{info.type_name}: {where} is shorter than {schema['minLength']}", origin)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "maximum" in schema and value > schema["maximum"]:
            raise BuldozError(f"{info.type_name}: {where} must be <= {schema['maximum']}", origin)
        if "minimum" in schema and value < schema["minimum"]:
            raise BuldozError(f"{info.type_name}: {where} must be >= {schema['minimum']}", origin)


def _convert(info: _TypeInfo, value: Any, path: list[Any], origin: Any) -> Any:
    """IR value with snake keys mapped to registry names, checked against the schema."""
    schema = info.schema_at(path)
    if isinstance(value, Mapping) and "$t" not in value:
        declared = schema.get("properties", {})
        closed = schema.get("additionalProperties") is False and declared
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = info.child_name(path, key)
            if name is None and key in declared:
                name = key
            if name is None:
                if closed:
                    candidates = [n for p, n in info.names.items() if p.startswith(info.pointer(path) + "/")]
                    raise BuldozError(
                        f"{info.type_name}: unknown key {key!r} at /{'/'.join(map(str, path))}"
                        + _suggest(key, candidates),
                        origin,
                    )
                name = key
            out[name] = _convert(info, item, [*path, name], origin)
        for required in schema.get("required", []) if path else []:
            if required not in out:
                raise BuldozError(
                    f"{info.type_name}: missing {required!r} at /{'/'.join(map(str, path))}", origin
                )
        return out
    if isinstance(value, list):
        return [_convert(info, item, [*path, i], origin) for i, item in enumerate(value)]
    _check_literal(info, schema, value, path, origin)
    return value


# ============================================================================ resources


class Resource:
    """Base of every resource class (``buldoz.providers.<ns>.<Type>``)."""

    _info: _TypeInfo

    def __init__(
        self,
        resource_name: str,
        args: Any = None,
        opts: ResourceOptions | None = None,
        *,
        key: str | None = None,
        sinks: Mapping[str, str] | None = None,
        **props: Any,
    ):
        origin = node_origin()
        info = self._info
        state = program()
        _check_no_token(resource_name, "a resource name", origin)
        _check_no_token(key, "a key", origin)
        if opts is not None and not isinstance(opts, ResourceOptions):
            raise BuldozError("opts must be a ResourceOptions", origin)
        opts = opts or ResourceOptions()

        from .components import components_of, parent_of, providers_of

        segment = address_segment(resource_name, key, origin)
        parent = parent_of(opts)
        prefix = _prefix_of(parent)
        chain = components_of(parent)
        if chain:
            origin = {**origin, "components": chain}
        address = f"{prefix}/{segment}" if prefix else segment
        if len(address) > 256:
            raise BuldozError(f"address {address!r} is longer than 256 characters", origin)
        if address in state.resources:
            first = state.resources[address]._origin
            raise BuldozError(
                f"address {address!r} is declared twice (first at {first.get('file')}:{first.get('line')})", origin
            )
        self._name, self._key, self._address, self._origin = resource_name, key, address, origin

        given: dict[str, Any] = {}
        if args is not None:
            given.update(args if isinstance(args, Mapping) else {k: v for k, v in vars(args).items()
                                                                 if v is not None})
        given.update(props)

        provider = opts.provider
        if provider is None:
            provider = providers_of(parent).get(info.ns) or _default_provider(info.ns, origin)
        if not isinstance(provider, Provider) or provider.ns != info.ns:
            raise BuldozError(f"provider of {info.type_name} must be a {info.ns}.Provider", origin)

        properties: dict[str, Any] = {}
        sensitive_paths: list[list[Any]] = []
        tags = None
        for snake, value in given.items():
            name = info.top.get(snake)
            if name is None and snake in info.schema.get("properties", {}):
                name = snake
            if name is None:
                hint = ""
                if snake in info.aliases:
                    hint = f"; did you mean {info.names.get('/' + info.aliases[snake])!r}? (Pulumi-classic name)"
                else:
                    hint = _suggest(snake, sorted(info.top))
                raise BuldozError(f"{info.type_name} has no property {snake!r}{hint}", origin)
            if (name,) in info.read_only:
                raise BuldozError(f"{info.type_name}.{snake} is read-only (assigned by the provider)", origin)
            if name == info.tag_property:
                tags = value
                continue
            if is_sensitive(value):
                sensitive_paths.append([name])
            properties[name] = _convert(info, to_ir(value, (name,)), [name], origin)

        if info.tag_property:
            merged = _merge_tags(provider.default_tags, tags, origin)
            if merged:
                properties[info.tag_property] = (
                    [{"Key": k, "Value": v} for k, v in sorted(merged.items())]
                    if info.tag_format == "list_kv" else dict(sorted(merged.items()))
                )
        elif tags is not None:
            raise BuldozError(f"{info.type_name} has no tags", origin)

        for pointer, meta in info.meta.items():  # 12 § A5: omitted naming property → autoname
            if "autoname" in meta and pointer.count("/") == 1 and pointer[1:] not in properties:
                properties[pointer[1:]] = autoname_value(resource_name, meta["autoname"], origin)

        for required in info.schema.get("required", []):
            if required not in properties and f"/{required}" not in _autonamed(info):
                raise BuldozError(
                    f"{info.type_name}: missing required property {info.names.get('/' + required, required)!r}",
                    origin,
                )

        node: dict[str, Any] = {
            "address": address,
            "type": info.type_name,
            "backend": provider.backend_id,
            "properties": dict(sorted(properties.items())),
            "origin": origin,
        }
        lifecycle = _lifecycle(info, opts, origin)
        if lifecycle:
            node["lifecycle"] = lifecycle
        aliases = _aliases(opts.aliases, resource_name, key, prefix, origin)
        aliases += _implicit_aliases(address, aliases)
        if aliases:
            node["aliases"] = aliases
        if opts.import_ is not None:
            node["adopt"] = _adopt(info, opts.import_, origin)
        for snake in opts.additional_secret_outputs:
            sensitive_paths.append(info.snake_path(snake, origin))
        if sensitive_paths:
            node["sensitive_paths"] = sorted(sensitive_paths, key=str)
        if sinks:
            node["sinks"] = {".".join(map(str, info.snake_path(k, origin))): uri for k, uri in sorted(sinks.items())}
        self._node = node
        self._provider = provider
        state.resources[address] = self
        state.registries_used.add(info.ns)
        arm()

    # ------------------------------------------------------------------ attributes

    def _ref(self, path: list[Any]) -> dict[str, Any]:
        info = self._info

        def names(current: list[Any], snake: str) -> str:
            name = info.child_name(current, snake)
            return name if name is not None else snake

        return {"$t": "ref", "address": self._address, "path": list(path), "_names": names}

    def __getattr__(self, snake: str) -> Output:
        if snake.startswith("_"):
            raise AttributeError(snake)
        info = self._info
        name = info.top.get(snake)
        if name is None and snake in info.schema.get("properties", {}):
            name = snake
        if name is None:
            if snake == "id":
                return Output(self._ref([]), known=False)
            raise AttributeError(f"{info.type_name} has no attribute {snake!r}{_suggest(snake, sorted(info.top))}")
        return Output(self._ref([name]), known=False)

    @property
    def address(self) -> str:
        return self._address

    def __repr__(self) -> str:
        return f"<{self._info.type_name} {self._address}>"


def _autonamed(info: _TypeInfo) -> set[str]:
    return {p for p, meta in info.meta.items() if "autoname" in meta}


def autoname_value(name: str, spec: Mapping[str, Any], origin: Any) -> dict[str, Any]:
    """``{"$t": "autoname", "prefix", "suffix_len"}`` (01, 12 § A5).

    The prefix is the logical name sanitized to the naming property's rules:
    case applied, characters outside ``charset`` replaced by ``-`` (or dropped
    when ``-`` is not allowed), truncated so that ``prefix + "-" + suffix
    [+ ending]`` fits ``max_len`` — the prefix is cut, never the suffix. Room
    for ``ending`` (``.fifo``) is always reserved when the registry declares
    one: its CEL ``when`` is evaluated by the engine at plan, and a prefix one
    ending shorter than possible is always valid. The engine resolves the full
    name (``prefix-<suffix>[ending]``) at plan."""
    charset = re.compile(spec["charset"])
    case = spec.get("case", "any")
    suffix_len = int(spec.get("suffix_len", 7))
    ending = len(spec["ending"]["text"]) if isinstance(spec.get("ending"), Mapping) else 0
    text = name.lower() if case == "lower" else name.upper() if case == "upper" else name
    dash = "-" if charset.fullmatch("-") else ""
    prefix = "".join(c if charset.fullmatch(c) else dash for c in text)
    if dash:
        prefix = re.sub("-{2,}", "-", prefix)
    room = int(spec["max_len"]) - suffix_len - len(dash) - ending
    prefix = prefix[: max(room, 0)].strip("-_.")
    if not prefix:
        raise BuldozError(
            f"cannot autoname from {name!r}: nothing left after sanitizing to {spec['charset']} "
            f"(max {spec['max_len']}); set the name explicitly",
            origin,
        )
    return {"$t": "autoname", "prefix": prefix, "suffix_len": suffix_len}


def _prefix_of(parent: Any) -> str:
    if parent is None:
        return ""
    prefix = getattr(parent, "_address_prefix", None)  # ComponentResource (6c)
    return prefix or ""


def _merge_tags(defaults: Mapping[str, Any], given: Any, origin: Any) -> dict[str, Any]:
    tags: dict[str, Any] = dict(defaults or {})
    if isinstance(given, Mapping):
        tags.update(given)
    elif isinstance(given, list):
        for item in given:
            if not isinstance(item, Mapping):
                raise BuldozError("tags must be a mapping or a list of {key, value}", origin)
            k = item.get("key", item.get("Key"))
            v = item.get("value", item.get("Value"))
            tags[k] = v
    elif given is not None:
        raise BuldozError("tags must be a mapping", origin)
    for k in tags:
        _check_no_token(k, "a tag key", origin)
        if not isinstance(k, str) or k.startswith(("buldoz:", "buldoz-")):
            raise BuldozError(
                f"tag key {k!r}: buldoz: / buldoz- tags are ownership markers managed by the engine (03)", origin
            )
    return {k: to_ir(v, ("Tags", k)) for k, v in tags.items()}


def _lifecycle(info: _TypeInfo, opts: ResourceOptions, origin: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if opts.protect:
        out["protect"] = True
    if opts.retain_on_delete:
        out["retain_on_delete"] = True
    if opts.ignore_changes:
        out["ignore_changes"] = [info.snake_path(p, origin) for p in opts.ignore_changes]
    if opts.replace_on_changes:
        out["replace_on_paths"] = [info.snake_path(p, origin) for p in opts.replace_on_changes]
    if opts.replacement_trigger is not None:
        out["replace_on"] = [to_ir(opts.replacement_trigger, ("lifecycle", "replace_on"))]
    if opts.delete_before_replace:
        out["create_before_destroy"] = False
    if opts.depends_on:
        addresses = []
        for dep in opts.depends_on:
            if not isinstance(dep, Resource):
                raise BuldozError("depends_on takes resources", origin)
            addresses.append(dep.address)
        out["depends_on"] = sorted(set(addresses))
    if opts.custom_timeouts is not None:
        timeouts = opts.custom_timeouts
        if isinstance(timeouts, Mapping):
            timeouts = CustomTimeouts(**timeouts)
        ir = timeouts.to_ir()
        if ir:
            out["timeouts"] = ir
    return out


def _aliases(aliases: list[Any], name: str, key: str | None, prefix: str, origin: Any) -> list[dict[str, Any]]:
    out = []
    for alias in aliases:
        if isinstance(alias, str):
            out.append({"address": alias})
            continue
        if not isinstance(alias, Alias):
            raise BuldozError("aliases take Alias(...) or address strings", origin)
        alias_prefix = _prefix_of(alias.parent) if alias.parent is not None else prefix
        segment = address_segment(alias.name or name, alias.key if alias.key is not None else key, origin)
        entry = {"address": f"{alias_prefix}/{segment}" if alias_prefix else segment}
        if alias.stack is not None:
            entry["stack"] = alias.stack
        out.append(entry)
    return out


def _implicit_aliases(address: str, explicit: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aliases from ``group(moved_from=)`` and the engine's ``previous_stacks``
    (a stack rename, 14 § Declaring a move), after the explicit ones."""
    from .components import moved_from_aliases
    from .synth import runtime

    seen = {(a.get("stack"), a["address"]) for a in explicit}
    out = []
    renamed = [{"stack": s, "address": address} for s in runtime.hello().get("previous_stacks") or []]
    for alias in moved_from_aliases(address) + renamed:
        if (alias["stack"], alias["address"]) not in seen:
            seen.add((alias["stack"], alias["address"]))
            out.append(alias)
    return out


def _adopt(info: _TypeInfo, import_: Any, origin: Any) -> dict[str, Any]:
    from .options import Adopt

    extra: dict[str, Any] = {}
    if isinstance(import_, Adopt):
        if import_.if_missing not in ("fail", "create"):
            raise BuldozError(f"Adopt(if_missing={import_.if_missing!r}): use 'fail' or 'create'", origin)
        if import_.if_missing != "fail":
            extra["if_missing"] = import_.if_missing
        if import_.takeover:
            extra["takeover"] = True
        import_ = import_.identifier
    if isinstance(import_, Mapping):
        identifier = {info.top.get(k, k): v for k, v in import_.items()}
    elif len(info.primary) == 1:
        identifier = {info.primary[0]: import_}
    else:
        raise BuldozError(
            f"{info.type_name} has a composite identifier {info.primary}: pass import_ as a dict", origin
        )
    _check_no_token(identifier, "import_", origin)
    return {"identifier": identifier, **extra}


def resource_class(type_name: str, entry: dict[str, Any]) -> type[Resource]:
    class_name = re.split(r"[:/]", type_name)[-1].split("@")[0]
    info = _TypeInfo(type_name, entry)
    doc = entry.get("description") or f"{type_name} (built from the registry)."
    return type(class_name, (Resource,), {"_info": info, "__doc__": doc, "__module__": f"buldoz.providers.{info.ns}"})
