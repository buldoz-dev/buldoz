"""Project configuration: ``buldoz.toml`` resolved with environments and
precedence (13, step 18, docs/plan/step18-cli.md).

Precedence, for every setting that has a flag or a variable:
CLI flag > environment variable > ``[env.<name>]`` > top level > default.
``[env.<name>]`` overlays the top level key by key (a leaf replaces, tables
merge). ``project.stack`` and ``project.previous_stacks`` are templated with
the resolved config values (``"demo-{stage}"``).

``load_project`` only reads files and the environment; nothing here starts a
provider or opens a store. ``Project.providers()`` resolves the
``[providers]`` table into what ``run(providers=…)`` takes, installing plain
Terraform providers from their registry on first use.

Errors are ``ConfigError`` (the CLI exits 1 with the message).
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import site
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from buldoz_core.ir import ir_schema

from .environment import default_pass_env, select
from .observe import parse_duration

__all__ = ["ConfigError", "Project", "load_project", "deep_merge", "CONFIG_FILE"]

CONFIG_FILE = "buldoz.toml"
DEFAULT_STORE = "sqlite:.buldoz/state.db"
_KIND = re.compile(r"^[a-z][a-z0-9]*$")
_TEMPLATE = re.compile(r"\{([^{}]+)\}")
# [project] runtime -> the entry suffixes it runs (12 § A1; synth.runtime_of) and its default entry
_ENTRY_SUFFIXES = {"python": (".py",), "deno": (".ts", ".mts", ".js", ".mjs")}
_DEFAULT_ENTRY = {"python": "main.py", "deno": "main.ts"}
_SECTIONS = {"project", "config", "store", "registries", "providers", "refresh", "synth", "credentials", "env",
             "reconcile",  # [reconcile]: read by the reconciler (17)
             "permissions"}  # [permissions]: the pre-apply check, documents (18, M7.3)


class ConfigError(ValueError):
    """``buldoz.toml`` or a flag/variable is invalid."""


def deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Tables merge key by key, any other value (leaf, list) replaces (13)."""
    out = copy.deepcopy(dict(base))
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def parse_value(raw: str) -> Any:
    """``-c key=value`` / ``BULDOZ_CONFIG_*`` values are text, like Pulumi's:
    programs convert with ``get_int``/``get_bool``… (an account id such as
    ``123456789012`` must not turn into a number). Only an inline TOML array or
    table (``["a"]``, ``{ secret = "env:X" }``) is parsed **(proposal)**."""
    text = raw.strip()
    if text.startswith(("[", "{")):
        try:
            return tomllib.loads(f"v = {text}")["v"]
        except tomllib.TOMLDecodeError:
            pass
    return raw


def _env_config_key(name: str, known: Mapping[str, Any]) -> str:
    """``BULDOZ_CONFIG_AWS__REGION`` → ``aws:region`` **(proposal)**: lower
    case, ``__`` stands for ``:``; an existing key spelled differently (case)
    keeps its spelling."""
    key = name.lower().replace("__", ":")
    for existing in known:
        if existing.lower() == key:
            return existing
    return key


@dataclass
class Project:
    root: Path
    env: str | None
    name: str
    runtime: str
    entry: Path
    stack: str
    previous_stacks: list[str]
    config: dict[str, Any]
    store_url: str
    registries: dict[str, str]  # ns -> bundle directory
    registry_versions: dict[str, str]  # ns -> requested version (or path)
    provider_specs: dict[str, dict[str, Any]]  # kind -> [providers] entry
    refresh: dict[str, Any]
    synth_timeout: float
    credentials: dict[str, Any]
    locked: bool
    raw: dict[str, Any] = field(default_factory=dict)  # merged document
    permissions: dict[str, Any] = field(default_factory=dict)  # [permissions] (18 § CLI, M7.3)
    # [project] adopt (01 § Adopt, tf-import): this stack's adoption file, templated
    adopt_file: Path | None = None

    @property
    def lock_path(self) -> Path:
        return self.root / "buldoz.lock"

    @property
    def plans_dir(self) -> Path:
        return self.root / ".buldoz" / "plans"

    @property
    def mode(self) -> str:
        return "strict" if self.locked else "resolve"

    def settings(self) -> dict[str, Any]:
        """The ``settings`` a run takes from the configuration (the ad-hoc run
        settings of steps 11–15 now come from here)."""
        out: dict[str, Any] = {}
        if self.refresh:
            out["refresh"] = copy.deepcopy(self.refresh)
        if self.credentials:
            out["credentials"] = copy.deepcopy(self.credentials)
        keks = (self.raw.get("store") or {}).get("keks")
        if keks:
            out["encryption"] = {"allowed_keks": list(keks)}
        if self.previous_stacks:
            out["previous_stacks"] = list(self.previous_stacks)
        if self.permissions:
            out["permissions"] = copy.deepcopy(self.permissions)
        if self.adopt_file is not None:
            out["adopt_file"] = str(self.adopt_file)
        return out

    def secret_refs(self) -> list[str]:
        """Secret refs the configuration declares (``{ secret = "…" }`` values)."""
        return sorted({v["secret"] for v in self.config.values()
                       if isinstance(v, Mapping) and isinstance(v.get("secret"), str)})

    def providers(self, *, plan_file: bool = False) -> dict[str, Any]:
        """``[providers]`` → ``run(providers=…)``: kind → ``{command, env, binary?}``.

        ``plan_file``: for ``bdz apply <plan>`` — a project provider is only
        fingerprinted (its bundle is the plan's embedded entries): no worker
        starts and the lock is not touched before the plan's pin is checked
        (19 § Fingerprint and lock, plan→apply refusal).

        ``env`` is what the provider gets besides the engine's allowlist
        (13 § Provider environment, ``environment.provider_env``): the
        variables ``pass_env`` names (default ``AWS_*`` for an ``aws``
        provider), then the entry's ``env`` values.

        - ``command = [...]`` (+ ``env``): a local command **(proposal)**: for
          development providers and tests.
        - ``source = "buldoz/<name>"``: a Buldoz provider distributed as the
          Python package ``buldoz_<name>`` (``python -m buldoz_<name>.provider``)
          **(proposal)** until binaries are published. Its ``PYTHONPATH`` is
          the ``sys.path`` entry the engine found the package under, unless
          a site directory or set by ``env``/``pass_env`` (``_import_root``):
          the process runs the package, and the bundle, the engine resolved.
        - ``source = "<registry host>/<ns>/<name>"`` + exact ``version``: a plain
          Terraform provider, installed on first use and verified
          (``buldoz_provider.install``: archive hash, signed SHA256SUMS
          against a pinned key or the entry's ``signing_keys``) against the
          ``providers`` pin of ``buldoz.lock``: strict mode (``--locked``)
          refuses a kind the lock does not pin, or a pin for another
          source/version or without this platform; resolve mode records
          the pin (13 § Providers). ``pin`` (and ``schema_key``): this
          platform's zip hash, what a plan pins for the kind."""
        out: dict[str, Any] = {}
        lock = None
        for kind, spec in self.provider_specs.items():
            pass_env = [*default_pass_env(spec.get("source")), *spec.get("pass_env", [])]
            env = {**select(pass_env), **{k: str(v) for k, v in (spec.get("env") or {}).items()}}
            if "project" in spec:
                if lock is None:
                    lock = _load_lock(self.lock_path)
                out[kind] = self._project_provider(kind, spec, env, lock, plan_file=plan_file)
                continue
            # 05 § Plain-provider overlay: the entry's own, else BULDOZ_PLAIN_OVERLAYS (#40)
            overlay = {"plain_overlay": spec["plain_overlay"]} if spec.get("plain_overlay") else {}
            if "command" in spec:
                command = [str(c) for c in spec["command"]]
                if command and command[0] in ("python", "python3"):
                    command[0] = sys.executable
                item: dict[str, Any] = {"command": command, "env": env, **overlay}
                if spec.get("binary"):
                    item["binary"] = str(self.root / spec["binary"])
                out[kind] = item
                continue
            source = str(spec["source"])
            if source.startswith("buldoz/"):
                module = f"buldoz_{source.split('/', 1)[1].replace('-', '_')}.provider"
                found = importlib.util.find_spec(module.split(".")[0])
                if found is None or not found.submodule_search_locations:
                    raise ConfigError(f"[providers] {kind}: {source} is not installed (no Python package "
                                      f"{module.split('.')[0]})")
                entry = _import_root(found)
                if entry is not None:
                    env.setdefault("PYTHONPATH", entry)
                out[kind] = {"command": [sys.executable, "-m", module], "env": env}
                continue
            if lock is None:
                lock = _load_lock(self.lock_path)
            path, zip_hash = self._install(kind, spec, lock)
            # this platform's zip hash in the lock names the binary: for the plain-provider schema cache
            # (tf-aws.md § Design 2) and as the plan's pin, the installer having checked the executable
            # against it (no per-run hash of the executable, 13 § Providers)
            out[kind] = {"command": [str(path)], "env": env, "binary": str(path), "schema_key": zip_hash,
                         "pin": zip_hash, **overlay}
        if lock is not None and lock.changed:
            lock.save()
        return out

    def _project_provider(self, kind: str, spec: Mapping[str, Any], env: dict[str, str], lock: Any, *,
                          plan_file: bool = False) -> dict[str, Any]:
        """A ``project =`` provider (19, PP1): fingerprint the declared code,
        generate (or reuse) its bundle, pin the lock, and hand ``run`` the
        worker command. The namespace's bundle goes into ``self.registries``
        (the kind is the namespace), so the front-end builds its classes and
        the IR pins the root like any other (19 § Types and the registry);
        ``pin`` is the fingerprint, what a plan pins for the kind
        (19 § Fingerprint and lock)."""
        from . import project_providers

        entry = project_providers.lock_entry(kind, spec, self.root)
        declaration = project_providers.write_declaration(kind, spec, self.root)
        # the worker: the Python SDK's host, or (PP5) `deno run <flags> @buldoz-dev/buldoz/provider-host`,
        # the Deno provider process itself, sandboxed by the flags `allow` gives (19 § The worker)
        if spec.get("runtime") == "deno":
            command, env = project_providers.deno_command(kind, spec, self.root, env, declaration)
        else:
            command = [sys.executable, "-P", "-m", "buldoz_provider.host", str(declaration)]
        if plan_file:  # only a cached bundle (outputs shown after the apply); never a worker, never the lock
            bundle_dir = project_providers.cached_bundle(kind, entry, lock)
        else:
            bundle_dir, _ = project_providers.ensure_bundle(kind, entry, lock, locked=self.locked,
                                                            command=command, env=env)
        if bundle_dir is not None:
            self.registries[kind] = bundle_dir
            self.registry_versions[kind] = entry["fingerprint"]
        # the code dirs, absolute: the front-end checks a bdz.Command callable lies under one (hello, PP4)
        return {"command": command, "env": env, "pin": entry["fingerprint"],
                "project": str(spec["project"]), "code": [str(self.root / str(c)) for c in spec.get("code") or []]}

    def _install(self, kind: str, spec: Mapping[str, Any], lock: Any) -> tuple[Path, str]:
        """Install a plain Terraform provider against its ``buldoz.lock`` pin:
        its executable and this platform's zip hash (``sha256:<hex>``)."""
        from buldoz_provider.install import InstallError, current_platform, install

        source, version = str(spec["source"]), str(spec["version"])
        pin = lock.provider_pin(kind)
        if pin is not None and (pin.get("source"), pin.get("version")) != (source, version):
            if self.locked:
                raise ConfigError(f"[providers] {kind}: buldoz.lock pins {pin.get('source')} {pin.get('version')}, "
                                  f"buldoz.toml asks for {source} {version} (run without --locked to re-pin)")
            pin = None
        platform_key = "_".join(current_platform())
        if self.locked and (pin is None or platform_key not in (pin.get("hashes") or {})):
            what = "is not pinned" if pin is None else f"has no {platform_key} hash"
            raise ConfigError(f"[providers] {kind}: {source} {version} {what} in buldoz.lock "
                              "(run without --locked to pin it)")
        try:
            path, installed = install(source, version, expected=pin,
                                      signing_keys=[str(k) for k in spec.get("signing_keys") or []])
        except InstallError as exc:
            raise ConfigError(f"[providers] {kind}: {exc}") from None
        if not self.locked:
            merged = dict(installed)
            if pin is not None:  # same source and version: keep what other platforms recorded
                merged["hashes"] = {**pin.get("hashes", {}), **installed.get("hashes", {})}
                merged["executables"] = {**(pin.get("executables") or {}), **(installed.get("executables") or {})}
            lock.pin_provider(kind, merged)
        return Path(path), str((installed.get("hashes") or {}).get(platform_key) or "")


def _import_root(spec: Any) -> str | None:
    """The ``sys.path`` entry a package was found under, for the
    ``PYTHONPATH`` of its provider process (13 § Provider environment): the
    engine may have found it through its own ``PYTHONPATH`` (not passed) or
    another ``sys.path`` entry, and the process must import the same copy
    (05 § describe: the registry entries it implements are checked). None
    for the interpreter's site directories, which the process searches
    anyway (on ``PYTHONPATH`` they would come before the standard library)."""
    root = Path(list(spec.submodule_search_locations)[0]).resolve().parent
    sites = [*site.getsitepackages(), site.getusersitepackages()]
    if any(root == Path(s).resolve() for s in sites):
        return None
    return str(root)


def _load_lock(path: Path) -> Any:
    from .lock import LockError, LockFile

    try:
        return LockFile.load(path)
    except LockError as exc:
        raise ConfigError(f"{path}: {exc}") from None


def _find_root(start: Path) -> Path:
    for candidate in [start, *start.parents]:
        if (candidate / CONFIG_FILE).is_file():
            return candidate
    raise ConfigError(f"no {CONFIG_FILE} in {start} or its parents (run `bdz init`)")


def load_project(
    root: str | Path | None = None,
    *,
    env: str | None = None,
    config: Mapping[str, str] | None = None,
    stack: str | None = None,
    store: str | None = None,
    locked: bool | None = None,
    environ: Mapping[str, str] | None = None,
    search: bool = True,
) -> Project:
    """Resolve the project at ``root`` (``-C``; else the current directory
    and its parents). Keyword arguments are the CLI flags (None: not given)."""
    environ = os.environ if environ is None else environ
    start = Path(root or ".").resolve()
    base = _find_root(start) if search else start
    path = base / CONFIG_FILE
    if not path.is_file():
        raise ConfigError(f"no {CONFIG_FILE} in {base} (run `bdz init`)")
    try:
        doc = tomllib.loads(path.read_text("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        # duplicate keys land here too: a [providers] kind used twice (13)
        raise ConfigError(f"{path}: {exc}") from None
    unknown = sorted(set(doc) - _SECTIONS)
    if unknown:
        raise ConfigError(f"{path}: unknown section(s): {', '.join(unknown)}")

    # ---- environment overlay
    env_name = env if env is not None else (environ.get("BULDOZ_ENV") or None)
    envs = doc.get("env") or {}
    merged = {k: v for k, v in doc.items() if k != "env"}
    if env_name is not None:
        if env_name not in envs:
            known = ", ".join(sorted(envs)) or "none"
            raise ConfigError(f"environment {env_name!r} is not defined in {CONFIG_FILE} (defined: {known})")
        overlay = envs[env_name]
        bad = sorted(set(overlay) - (_SECTIONS - {"env"}))
        if bad:
            raise ConfigError(f"[env.{env_name}]: unknown section(s): {', '.join(bad)}")
        merged = deep_merge(merged, overlay)

    proj = merged.get("project") or {}
    # ---- config values: [config] < BULDOZ_CONFIG_* < -c
    values: dict[str, Any] = dict(merged.get("config") or {})
    for name in sorted(environ):
        if name.startswith("BULDOZ_CONFIG_") and len(name) > len("BULDOZ_CONFIG_"):
            values[_env_config_key(name[len("BULDOZ_CONFIG_"):], values)] = parse_value(environ[name])
    for key, raw in (config or {}).items():
        values[key] = parse_value(raw)

    def template(text: str, what: str) -> str:
        def sub(match: re.Match[str]) -> str:
            key = match[1]
            if key not in values:
                raise ConfigError(f"{what} {text!r}: config value {key!r} is not set")
            value = values[key]
            if isinstance(value, (Mapping, list)):
                raise ConfigError(f"{what} {text!r}: config value {key!r} is not a scalar")
            return str(value).lower() if isinstance(value, bool) else str(value)
        return _TEMPLATE.sub(sub, text)

    stack_pattern = re.compile(ir_schema()["$defs"]["stack"]["pattern"])

    def valid_stack(name: str, what: str) -> str:
        if not stack_pattern.match(name):
            raise ConfigError(f"{what} {name!r} is not a valid stack name (01)")
        return name

    if stack is not None:
        stack_name = valid_stack(stack, "stack (-s)")
    elif environ.get("BULDOZ_STACK"):
        stack_name = valid_stack(environ["BULDOZ_STACK"], "stack (BULDOZ_STACK)")
    elif proj.get("stack"):
        stack_name = valid_stack(template(str(proj["stack"]), "project.stack"), "project.stack")
    else:
        raise ConfigError("no stack: set project.stack in buldoz.toml, BULDOZ_STACK or -s")
    previous = [valid_stack(template(str(p), "project.previous_stacks"), "project.previous_stacks")
                for p in proj.get("previous_stacks") or []]
    # [project] adopt: "{stack}" is the stack's name, other {key}s config values
    adopt_file = None
    if proj.get("adopt") is not None:
        if not isinstance(proj["adopt"], str) or not proj["adopt"]:
            raise ConfigError("project.adopt: a path, e.g. \"tf-import/{stack}.json\" (01 § Adopt)")
        adopt_file = base / template(str(proj["adopt"]).replace("{stack}", stack_name), "project.adopt")

    # ---- store
    keks = (merged.get("store") or {}).get("keks", [])
    if not isinstance(keks, list) or not all(isinstance(k, str) and ":" in k for k in keks):
        raise ConfigError("[store] keks is a list of KEK URIs (kms:[<backend>@]<key>, passphrase:…)")
    store_url = store or environ.get("BULDOZ_STORE") or (merged.get("store") or {}).get("url") or DEFAULT_STORE
    store_url = _absolute_store(str(store_url), base)

    # ---- strict lock file
    if locked is None:
        locked = environ.get("BULDOZ_LOCKED", "") not in ("", "0", "false", "no")

    runtime = str(proj.get("runtime", "python"))
    if runtime not in _ENTRY_SUFFIXES:
        raise ConfigError(f"project.runtime {runtime!r}: use python or deno (12 § A1)")
    entry = base / str(proj.get("entry", _DEFAULT_ENTRY[runtime]))
    if not entry.name.endswith(_ENTRY_SUFFIXES[runtime]):  # the synth host picks the runtime by suffix
        raise ConfigError(f"project.entry {entry.name!r}: a {runtime} entry ends in "
                          f"{' / '.join(_ENTRY_SUFFIXES[runtime])} (13)")

    registries, versions = _registries(merged.get("registries") or {}, base)
    providers = _providers(merged.get("providers") or {}, base, runtime)

    refresh = dict(merged.get("refresh") or {})
    try:
        if "max_age" in refresh:
            parse_duration(refresh["max_age"])
        for type_name, conf in (refresh.get("types") or {}).items():
            if not isinstance(conf, Mapping):
                raise ConfigError(f"[refresh.types.{type_name!r}] must be a table")
            if "max_age" in conf:
                parse_duration(conf["max_age"])
        synth_timeout = parse_duration((merged.get("synth") or {}).get("timeout", "PT2M"))
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    return Project(
        root=base, env=env_name, name=str(proj.get("name") or base.name), runtime=runtime, entry=entry,
        stack=stack_name, previous_stacks=previous, config=values, store_url=store_url,
        registries=registries, registry_versions=versions, provider_specs=providers, refresh=refresh,
        synth_timeout=synth_timeout, credentials=dict(merged.get("credentials") or {}), locked=bool(locked),
        raw=merged, permissions=_permissions(merged.get("permissions") or {}), adopt_file=adopt_file,
    )


_PERMISSION_CHOICES = {"check": ("off", "warn", "enforce"), "unknown": ("warn", "fail"),
                       "check_with": ("resolve", "observe", "secrets", "apply")}
_PERMISSION_FLAGS = ("record", "scope_tags", "guard_markers", "include_contingent")


def _permissions(table: Mapping[str, Any]) -> dict[str, Any]:
    """``[permissions]`` (18 § CLI, M7.3): ``check``, ``unknown``,
    ``check_with``, the render flags, ``principals.<backend>.<phase>``
    (provider-native identities) and ``render.<kind>`` (provider options,
    passed through)."""
    if not isinstance(table, Mapping):
        raise ConfigError("[permissions] must be a table")
    known = {*_PERMISSION_CHOICES, *_PERMISSION_FLAGS, "principals", "render"}
    unknown = sorted(set(table) - known)
    if unknown:
        raise ConfigError(f"[permissions]: unknown key(s): {', '.join(unknown)}")
    for key, choices in _PERMISSION_CHOICES.items():
        if key in table and table[key] not in choices:
            raise ConfigError(f"[permissions] {key} = {table[key]!r}: one of {', '.join(choices)}")
    for key in _PERMISSION_FLAGS:
        if key in table and not isinstance(table[key], bool):
            raise ConfigError(f"[permissions] {key} must be true or false")
    for backend, phases in (table.get("principals") or {}).items():
        if not isinstance(phases, Mapping) or not all(
                p in _PERMISSION_CHOICES["check_with"] and isinstance(v, str) and v for p, v in phases.items()):
            raise ConfigError(f"[permissions.principals.{backend!r}]: phase = \"<principal>\" (phases resolve, "
                              "observe, secrets, apply)")
    for kind, options in (table.get("render") or {}).items():
        if not isinstance(options, Mapping):
            raise ConfigError(f"[permissions.render.{kind}] must be a table")
    return copy.deepcopy(dict(table))


def _absolute_store(url: str, base: Path) -> str:
    """A relative SQLite path is relative to the project root."""
    if url.startswith("s3://"):
        return url
    path = Path(url.removeprefix("sqlite:"))
    if not path.is_absolute():
        path = base / path
    return f"sqlite:{path}"


def _bundle_version(directory: Path) -> str | None:
    try:
        return json.loads((directory / "manifest.json").read_text("utf-8")).get("version")
    except (OSError, ValueError):
        return None


def _registries(table: Mapping[str, Any], base: Path) -> tuple[dict[str, str], dict[str, str]]:
    """``[registries]`` ns → bundle directory. A value is a path (``{ path =
    "…" }``, or a string naming an existing directory) **(proposal)**, or a
    version: the bundle shipped by the provider package ``buldoz_<ns>``
    (manifest version equal or starting with ``<version>.``), else
    ``~/.cache/buldoz/registries/<ns>/<version>``."""
    dirs: dict[str, str] = {}
    versions: dict[str, str] = {}
    for ns, value in table.items():
        if ns == "buldoz":  # 20: the built-in functions bundle ships with the engine
            raise ConfigError("[registries] buldoz: reserved, the built-in functions bundle is the engine's own")
        if isinstance(value, Mapping):
            if "path" not in value:
                raise ConfigError(f"[registries] {ns}: a table needs `path`")
            directory = (base / str(value["path"])).resolve()
            if not (directory / "manifest.json").is_file():
                raise ConfigError(f"[registries] {ns}: {directory} is not a registry bundle")
            dirs[ns], versions[ns] = str(directory), str(value["path"])
            continue
        text = str(value)
        candidate = (base / text)
        if (candidate / "manifest.json").is_file():
            dirs[ns], versions[ns] = str(candidate.resolve()), text
            continue
        found = None
        spec = importlib.util.find_spec(f"buldoz_{ns}")
        if spec is not None and spec.submodule_search_locations:
            shipped = Path(list(spec.submodule_search_locations)[0]) / "bundle"
            version = _bundle_version(shipped)
            if version is not None and (version == text or version.startswith(text + ".")):
                found = shipped
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "buldoz" / "registries" / ns / text
        if found is None and (cache / "manifest.json").is_file():
            found = cache
        if found is None:
            raise ConfigError(f"[registries] {ns} = {text!r}: no bundle found (not a directory, not shipped by "
                              f"buldoz_{ns}, not in {cache})")
        dirs[ns], versions[ns] = str(found), text
    return dirs, versions


def _providers(table: Mapping[str, Any], base: Path, runtime: str) -> dict[str, dict[str, Any]]:
    """``[providers]``: the key is the backend kind (13 § Providers)."""
    out: dict[str, dict[str, Any]] = {}
    seen_sources: dict[tuple[str, str], str] = {}
    for kind, spec in table.items():
        if not _KIND.match(kind):
            raise ConfigError(f"[providers] {kind!r}: a backend kind is lower-case letters and digits")
        if kind == "buldoz":
            raise ConfigError("[providers] buldoz: reserved for the engine's built-in functions provider "
                              "(20 § The built-in buldoz functions provider)")
        if not isinstance(spec, Mapping):
            raise ConfigError(f"[providers] {kind}: expected a table ({{ source = …, version = … }})")
        if sum(key in spec for key in ("source", "command", "project")) != 1:
            raise ConfigError(f"[providers] {kind}: exactly one of `source`, `command` or `project` (13, 19)")
        pass_env = spec.get("pass_env", [])
        if not isinstance(pass_env, list) or not all(isinstance(p, str) and p for p in pass_env):
            raise ConfigError(f"[providers] {kind}: `pass_env` is a list of variable names or prefixes (`AWS_*`)")
        if not isinstance(spec.get("env", {}), Mapping):
            raise ConfigError(f"[providers] {kind}: `env` is a table of variable values")
        overlay = spec.get("plain_overlay")
        if overlay is not None:
            if "project" in spec or not isinstance(overlay, str) or not overlay:
                raise ConfigError(f"[providers] {kind}: `plain_overlay` is the path of a plain-provider overlay "
                                  "(05), for a `source` or `command` provider")
            spec = {**spec, "plain_overlay": str((base / overlay).expanduser().resolve())}
        if "project" in spec:
            # the worker's runtime, resolved (19 § Declaration: default `[project] runtime`)
            out[kind] = {**spec, "runtime": _check_project_provider(kind, spec, base, runtime)}
            continue
        if "command" in spec:
            if not isinstance(spec["command"], list) or not spec["command"]:
                raise ConfigError(f"[providers] {kind}: `command` is a non-empty list")
        else:
            source = str(spec["source"])
            if not source.startswith("buldoz/"):
                if source.count("/") != 2:
                    raise ConfigError(f"[providers] {kind}: source {source!r} is `buldoz/<name>` or "
                                      "`<registry host>/<namespace>/<name>`")
                if "version" not in spec:
                    raise ConfigError(f"[providers] {kind}: a Terraform provider needs an exact `version`")
                keys = spec.get("signing_keys", [])
                if not isinstance(keys, list) or not all(isinstance(k, str) and k for k in keys):
                    raise ConfigError(f"[providers] {kind}: `signing_keys` is a list of OpenPGP key fingerprints")
                key = (source, str(spec["version"]))
                if key in seen_sources:
                    # one binary, two kinds: its resources would be split between two namespaces
                    raise ConfigError(f"[providers] {kind}: {source} {spec['version']} is already declared as "
                                      f"{seen_sources[key]!r} (one kind per provider)")
                seen_sources[key] = kind
        out[kind] = dict(spec)
    return out


_ALLOW_KEYS = ("run", "net", "read", "write", "env")  # 19 § Allowances


def _check_project_provider(kind: str, spec: Mapping[str, Any], base: Path, runtime: str) -> str:
    """A ``project =`` entry (19 § Declaration): the boundary stays under the
    project root; ``runtime``, ``code`` and ``allow`` are shaped as declared.
    Fingerprinting and the worker are ``Project.providers()``'s
    (project_providers.py): nothing here hits the disk beyond the path check.
    Returns the worker's runtime: ``runtime``, else ``[project] runtime``;
    always ``python`` for an SDK built-in (its code is the Python SDK's, PP5)."""
    project = spec["project"]
    if not isinstance(project, str) or not project:
        raise ConfigError(f"[providers] {kind}: `project` is a directory under the project root, or "
                          "`buldoz:<name>` for an SDK built-in (19 § Declaration)")
    allow = spec.get("allow", {})
    if project.startswith("buldoz:"):
        # an SDK built-in (19 § bdz.Command, PP4): its code ships with the provider SDK
        from buldoz_provider.builtins import BuiltinError, builtin

        try:
            found = builtin(project)
        except BuiltinError as exc:
            raise ConfigError(f"[providers] {kind}: {exc} (19 § Declaration)") from None
        assert found is not None
        if isinstance(allow, Mapping):
            for key, value in found.allow.items():
                if key in allow and allow[key] != value:
                    raise ConfigError(f"[providers] {kind}: {project} implies `allow.{key} = "
                                      f"{str(value).lower()}`; drop `{key}` from its `allow` (19 § bdz.Command)")
    else:
        boundary = (base / project).resolve()
        if Path(project).is_absolute() or not boundary.is_relative_to(base.resolve()) or boundary == base.resolve():
            raise ConfigError(f"[providers] {kind}: project {project!r} is outside the project root "
                              "(the boundary is a directory under it, 19 § Declaration)")
    worker_runtime = str(spec.get("runtime", runtime))
    if worker_runtime not in ("python", "deno"):
        raise ConfigError(f"[providers] {kind}: runtime {worker_runtime!r}: use python or deno (19)")
    if project.startswith("buldoz:"):
        if spec.get("runtime", "python") != "python":
            raise ConfigError(f"[providers] {kind}: {project} is a built-in of the Python provider SDK: it runs "
                              "on python whatever the program's runtime; drop `runtime` (19 § Declaration)")
        worker_runtime = "python"
    code = spec.get("code", [])
    if not isinstance(code, list) or not all(isinstance(c, str) and c for c in code):
        raise ConfigError(f"[providers] {kind}: `code` is a list of directories under the project root (19)")
    for extra in code:
        resolved = (base / extra).resolve()
        if Path(extra).is_absolute() or not resolved.is_relative_to(base.resolve()):
            raise ConfigError(f"[providers] {kind}: code directory {extra!r} is outside the project root (19)")
    if not isinstance(allow, Mapping) or not set(allow) <= set(_ALLOW_KEYS):
        raise ConfigError(f"[providers] {kind}: `allow` keys are {', '.join(_ALLOW_KEYS)} (19 § Allowances)")
    if "run" in allow and not isinstance(allow["run"], bool):
        raise ConfigError(f"[providers] {kind}: `allow.run` is true or false (19 § Allowances)")
    if "net" in allow and allow["net"] is not True and not _string_list(allow["net"]):
        raise ConfigError(f"[providers] {kind}: `allow.net` is true or a list of hosts (19 § Allowances)")
    for key in ("read", "write", "env"):
        if key in allow and not _string_list(allow[key]):
            raise ConfigError(f"[providers] {kind}: `allow.{key}` is a list of strings (19 § Allowances)")
    return worker_runtime


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)
