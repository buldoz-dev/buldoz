"""The fake's permissions (18 § Conformance, proposal; M7.2): one action
vocabulary for both sides — the provider's ``Permissions`` answers and the
fake cloud's enforcement of documents (``control.enforce_permissions``).

- **Actions** ``fake:<Op>`` come from the type's registry ``api_calls``, per
  call of the cloud operation API: ``create`` → the first ``create`` action,
  ``read`` and ``poll`` → ``read``, ``update`` → a composite step's actions
  (its ``reset`` action when every covered property is unset, the others
  when one is set) or every ``update:<key>`` but tags of a non-composite,
  ``tag`` / ``untag`` → ``update:tags`` [0] / [1], ``delete`` (and its steps)
  → ``delete`` / ``delete:<step>``, ``list`` → ``observe`` [0] (``by_owner``:
  every ``observe`` action, the client-side tag reads included). ◆ A call no
  ``api_calls`` key names (an update of ``fake:Parent``, which lists none)
  gets ``fake:<Verb><Type>``.
- **Resources** ``fake:<account>:<Type>/<primary identifier values…>``; lists
  have none (only ``any`` covers them); secrets and keys are their URIs.
- **Conditions**: the ownership markers on tagged types (the SDK's
  ``marker_conditions``), and ``native fake:EncryptionContext/<key>`` on KMS
  calls.
- **Documents** (``fake-document``): ``{"version": 1, "statements": [...]}``,
  each statement a neutral requirement's ``action``, ``resource`` and
  ``conditions``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from buldoz_provider.permissions import known

FORMAT = "fake-document"
MEDIA_TYPE = "application/vnd.buldoz.fake-document+json"
CONDITION_KINDS = ("request_tag", "resource_tag", "request_tag_keys", "native")
CONTEXT_KEY = "fake:EncryptionContext/"
TAG_KINDS = frozenset({"request_tag", "resource_tag", "request_tag_keys"})
PHASE_ORDER = ("resolve", "observe", "secrets", "apply")

# calls on no registry type
UNTYPED = {"owned_types": "fake:GetResources", "events": "fake:ListEvents", "get_secret": "fake:GetSecretValue",
           "put_secret": "fake:PutSecretValue", "secret_meta": "fake:DescribeSecret", "kms_wrap": "fake:Encrypt",
           "kms_unwrap": "fake:Decrypt", "simulate": "fake:SimulatePrincipalPolicy",
           "check_permissions": "fake:SimulatePrincipalPolicy"}  # the SDK's call for the engine's check (M7.3)


def type_short(spec: Any) -> str:
    return spec.name.split(":", 1)[1]


def resource_name(spec: Any, account: str, identifier: Mapping[str, Any]) -> str:
    return f"fake:{account}:{type_short(spec)}/" + "/".join(str(identifier.get(p, "*")) for p in spec.primary)


def type_pattern(spec: Any, account: str) -> str:
    return f"fake:{account}:{type_short(spec)}/*"


def actions(spec: Any, op: str, *, step: str | None = None, selector: str | None = None,
            values: Mapping[str, Any] | None = None) -> list[tuple[str, str]]:
    """``[(action, when)]`` for one call; ``when`` names the value an action
    depends on when ``values`` do not tell (else ``""``)."""
    api: Mapping[str, list[str]] = spec.entry.get("api_calls") or {}
    short = type_short(spec)

    def first(key: str, default: str) -> list[tuple[str, str]]:
        listed = api.get(key) or [default]
        return [(listed[0], "")]

    if op == "create":
        return first("create", f"fake:Create{short}")
    if op in ("read", "poll"):
        return first("read", f"fake:Get{short}")
    if op == "delete":
        return first(f"delete:{step}" if step else "delete", f"fake:Delete{short}")
    if op in ("tag", "untag"):
        listed = api.get("update:tags") or ["fake:TagResource", "fake:UntagResource"]
        return [(listed[0] if op == "tag" or len(listed) == 1 else listed[1], "")]
    if op in ("list", "find_by_token"):
        listed = api.get("observe") or [f"fake:List{short}s"]
        return [(a, "") for a in (listed if op == "list" and selector == "by_owner" else listed[:1])]
    if op == "update":
        steps = (spec.entry.get("composite") or {}).get("steps") or []
        if steps:
            listed = api.get(f"update:{step}") or [f"fake:Update{short}"]
            step_spec = next((s for s in steps if s.get("name") == step), {})
            reset = step_spec.get("reset")
            if not reset or reset not in listed:
                return [(a, "") for a in listed]
            covered = [str(p[0]) for p in step_spec.get("covers") or []]
            states = [known((values or {}).get(p)) for p in covered]
            if all(ok for ok, _ in states):
                unset = all(v is None for _, v in states)
                return [(a, "") for a in listed if (a == reset) == unset]
            when = f"when {', '.join(covered)} is set"
            return [(a, f"when {', '.join(covered)} is unset" if a == reset else when) for a in listed]
        keys = sorted(k for k in api if k.startswith("update:") and k != "update:tags")
        return [(a, "") for k in keys for a in api[k]] or [(f"fake:Update{short}", "")]
    if op in UNTYPED:
        return [(UNTYPED[op], "")]
    raise ValueError(f"no fake action for {op}")


def identity_pattern(spec: Any, account: str, identifier: Mapping[str, Any] | None,
                     desired: Mapping[str, Any] | None) -> dict[str, Any]:
    """The object's selector from what a query knows: its identifier, or a
    derived identity's values (an autoname: ``<prefix><sep>*``); ``*`` for
    the rest."""
    parts = []
    for prop in spec.primary:
        if identifier and prop in identifier:
            parts.append(str(identifier[prop]))
            continue
        value = (desired or {}).get(prop) if spec.assigned == "derived" else None
        ok, concrete = known(value)
        if ok and isinstance(concrete, (str, int, float)) and not isinstance(concrete, bool):
            parts.append(str(concrete))
        elif isinstance(value, Mapping) and value.get("$t") == "autoname":
            charset = ((spec.meta(prop).get("autoname") or {}).get("charset")) or "[-]"
            sep = "-" if re.fullmatch(charset, "-") else ""
            parts.append(f"{value.get('prefix', '')}{sep}*")
        else:
            parts.append("*")
    text = f"fake:{account}:{type_short(spec)}/" + "/".join(parts)
    return {"pattern": text} if "*" in text else {"exact": text}


# --------------------------------------------------------------------------- documents


def statement(req: Mapping[str, Any], *, scope_tags: bool = True) -> dict[str, Any]:
    conditions = [dict(c) for c in req.get("conditions") or [] if scope_tags or c.get("kind") not in TAG_KINDS]
    return {"action": req["action"], "resource": dict(req.get("resource") or {"any": True}),
            "conditions": conditions}


def guarded(stmt: dict[str, Any], labels: Sequence[str], guard_keys: Sequence[str]) -> list[dict[str, Any]]:
    """The marker guard (18 § Ownership conditions, render ``guard_markers``)
    on one statement: a tagging statement with nothing on the request side
    (an ordinary tag diff: not a create, adopt, move or release) may touch
    the ownership marker keys (``guard_keys``: managed-by and stack; the
    address marker is no boundary) only to write the values the object
    already has. The fake's documents only allow, so the guard is two
    allows: the request's keys disjoint from the marker keys, or the request
    carrying the object's own marker values."""
    conditions = stmt["conditions"]
    if not guard_keys or "tagging" not in labels or any(
            c.get("kind") in ("request_tag", "request_tag_keys") for c in conditions):
        return [stmt]
    out = [{**stmt, "conditions": [*conditions, {"kind": "request_tag_keys", "keys": sorted(guard_keys),
                                                 "op": "disjoint"}]}]
    own = {c["key"]: c["values"] for c in conditions if c.get("kind") == "resource_tag"
           and c.get("op", "equals") == "equals" and c.get("key") in guard_keys}
    if set(own) == set(guard_keys):
        out.append({**stmt, "conditions": [*conditions, *({"kind": "request_tag", "key": k, "values": list(v)}
                                                          for k, v in sorted(own.items()))]})
    return out


def _size(value: Any) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def render(requirements: Sequence[Mapping[str, Any]], *, name_prefix: str = "", scope_tags: bool = True,
           max_size: int = 0, guard_keys: Sequence[str] = ()) -> dict[str, Any]:
    """``fake-document`` documents, one set per phase, statements bin-packed
    in order into documents of at most ``max_size`` characters (0: no
    limit); a statement larger than that alone is ``not_rendered``.
    ``guard_keys``: the marker keys to guard (``guarded``), with
    ``scope_tags`` only."""
    empty = _size({"version": 1, "statements": []})
    by_phase: dict[str, list[int]] = {}
    for index, req in enumerate(requirements):
        by_phase.setdefault(str(req.get("phase") or "apply"), []).append(index)
    documents: list[dict[str, Any]] = []
    not_rendered: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    order = {p: i for i, p in enumerate(PHASE_ORDER)}
    for phase in sorted(by_phase, key=lambda p: (order.get(p, len(order)), p)):
        bins: list[tuple[list[dict[str, Any]], list[int], int]] = []
        for index in by_phase[phase]:
            req = requirements[index]
            stmt = guarded(statement(req, scope_tags=scope_tags), req.get("labels") or [],
                           guard_keys if scope_tags else ())
            size = sum(_size(s) + 1 for s in stmt)
            if max_size and empty + size > max_size:
                not_rendered.append({"requirement_index": index, "reason": (
                    f"statement of {size + empty} characters exceeds max_document_size {max_size}")})
                continue
            if not bins or (max_size and bins[-1][2] + size > max_size):
                bins.append(([], [], empty))
            stmts, indexes, used = bins[-1]
            stmts.extend(stmt)
            indexes.append(index)
            bins[-1] = (stmts, indexes, used + size)
        prefix = name_prefix or "fake"
        for n, (stmts, indexes, _) in enumerate(bins, 1):
            content = json.dumps({"version": 1, "statements": stmts}, sort_keys=True, separators=(",", ":"))
            documents.append({"name": f"{prefix}-{phase}-{n}", "media_type": MEDIA_TYPE,
                              "content": content, "requirement_indexes": indexes})
        if len(bins) > 1:
            warnings.append({"code": "split", "message": f"phase {phase}: {len(bins)} documents",
                             "requirement_indexes": [i for _, idx, _ in bins for i in idx]})
    return {"documents": documents, "not_rendered": not_rendered, "warnings": warnings}


def statements_of(document: Any) -> list[dict[str, Any]]:
    """The statements of what ``control.enforce_permissions`` is given: a
    rendered document (its content, decoded or not), a list of them, or a
    list of neutral requirements."""
    if document is None:
        return []
    if isinstance(document, (str, bytes)):
        document = json.loads(document)
    if isinstance(document, Mapping):
        if "content" in document:
            return statements_of(document["content"])
        if "statements" in document:
            return [statement(s) for s in document["statements"]]
        return [statement(document)]
    out: list[dict[str, Any]] = []
    for item in document:
        out.extend(statements_of(item))
    return out
