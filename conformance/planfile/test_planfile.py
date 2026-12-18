"""PL-01…06, PL-08, PL-09, PL-12…15 (07 § D, step 10): plan files applied in
a fresh process with nothing but the store, the providers and the secrets."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from backend.conftest import REGISTRY
from engine.conftest import SECRETS, project_registry, timeouts_overlay

from buldoz_core import canonicalize, digest
from buldoz_engine.planfile import write_plan
from buldoz_store.sqlite import SQLiteStore


def outcomes(out: dict) -> dict[str, dict]:
    return {o["address"]: o for o in out["outcomes"].values()}


def kinds(out: dict) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in out["actions"]}


def rewrite(path: Path, change) -> Path:
    """Change the artifact, write it back under its new name (a plan file a
    tool or person modified and re-hashed)."""
    artifact = json.loads(path.read_bytes())
    change(artifact)
    return write_plan(artifact, path.parent)


# --------------------------------------------------------------------------- PL-01, PL-13


def test_pl01_pl13_apply_without_program_lock_or_bundle(pf):
    assert pf.apply()["status"] == "finished"
    path, planned = pf.plan_file(size=2, csize=3)
    assert path.name == f"demo.{planned['plan_hash'].split(':')[1][:12]}.bdz-plan"
    assert kinds(planned) == {"a": "update", "b": "update", "c": "update"}
    # Nothing of the program is left: sources, lock file, registry bundle.
    shutil.rmtree(pf.program_dir)
    shutil.rmtree(pf.registry)
    code, out, err = pf.apply_file(path, "--expect-hash", planned["plan_hash"])
    assert code == 0, (out, err[-3000:])
    assert {a: o["status"] for a, o in outcomes(out).items()} == {"a": "done", "b": "done", "c": "done"}
    assert out["plan_hash"] == planned["plan_hash"]
    # Same result as in process: the program (restored) plans nothing.
    shutil.copytree(Path(__file__).parents[1] / "fixtures" / "planfile", pf.program_dir)
    shutil.copytree(Path(__file__).parents[2] / "docs" / "specs" / "m0" / "fake-registry", pf.registry)
    again = pf.apply(size=2, csize=3)
    assert again["actions"] == [], again["actions"]
    state = pf.state()
    assert (state["a"]["data"]["applied_inputs"]["Size"], state["c"]["data"]["applied_inputs"]["Size"]) == (2, 3)
    assert pf.info(out["run_id"])["run"]["plan_hash"] == planned["plan_hash"]


def test_pl13_tampered_embedded_entry_is_refused(pf):
    pf.apply()
    path, _ = pf.plan_file(size=2)

    def tamper(artifact):
        entry = artifact["registry"]["fake:Tagged"]["entry"]
        entry["properties"]["/Size"]["default"] = 2

    tampered = rewrite(path, tamper)
    since = pf.last_call()
    code, out, _ = pf.apply_file(tampered)
    assert (code, out["status"], out["code"]) == (1, "refused", "planfile.registry")
    assert pf.control.control("calls", since=since) == []


# --------------------------------------------------------------------------- PL-02


def test_pl02_tampered_byte_and_expect_hash(pf):
    pf.apply()
    path, planned = pf.plan_file(size=2)
    raw = path.read_bytes()
    since = pf.last_call()
    code, out, _ = pf.apply_file(path, "--expect-hash", "sha256:" + "0" * 64)
    assert (code, out["code"]) == (1, "planfile.hash_mismatch")
    path.write_bytes(raw.replace(b'"Size":2', b'"Size":7', 1))  # one byte
    code, out, _ = pf.apply_file(path)
    assert (code, out["code"]) == (1, "planfile.hash_mismatch")
    path.write_bytes(raw + b" ")
    code, out, _ = pf.apply_file(path)
    assert (code, out["code"]) == (1, "planfile.not_canonical")
    assert pf.control.control("calls", since=since) == []
    path.write_bytes(raw)
    code, out, _ = pf.apply_file(path, "--expect-hash", planned["plan_hash"])
    assert code == 0


def test_pl02b_rewritten_plan_needs_its_auth_or_a_reviewed_hash(pf):
    """08 § Apply step 1 ◆: renaming a rewritten plan after its new hash is
    not enough; the `.auth` sidecar is an HMAC under the store's key."""
    pf.apply()
    path, planned = pf.plan_file(size=2)
    auth = path.with_name(path.name + ".auth")
    record = json.loads(auth.read_bytes())
    assert record["plan_hash"] == planned["plan_hash"] and auth.stat().st_mode & 0o777 == 0o600

    def bigger(artifact):
        next(a for a in artifact["actions"] if a["address"] == "a")["after"]["Size"] = 9

    tampered = rewrite(path, bigger)
    tampered_hash = digest(json.loads(tampered.read_bytes()))
    since = pf.last_call()
    code, out, _ = pf.apply_file(tampered)
    assert (code, out["status"], out["code"]) == (1, "refused", "planfile.unauthenticated")
    # the old sidecar copied next to it: made with the store's key, it does not match
    shutil.copy(auth, tampered.with_name(tampered.name + ".auth"))
    for extra in ((), ("--expect-hash", tampered_hash)):
        code, out, _ = pf.apply_file(tampered, *extra)
        assert (code, out["code"]) == (1, "planfile.auth_invalid")
    assert pf.mutations(since) == []
    # without a sidecar, a reviewed hash vouches for the plan
    tampered.with_name(tampered.name + ".auth").unlink()
    code, out, _ = pf.apply_file(tampered, "--expect-hash", tampered_hash)
    assert code == 0 and pf.state()["a"]["data"]["applied_inputs"]["Size"] == 9


# --------------------------------------------------------------------------- PL-03, PL-06, PL-15


def test_pl03_any_row_changed_aborts_before_the_first_call(pf):
    pf.apply()
    path, planned = pf.plan_file(csize=2)
    assert kinds(planned) == {"c": "update"}
    assert pf.apply(bsize=5)["status"] == "finished"  # b: a row the plan does not touch
    since = pf.last_call()
    code, out, _ = pf.apply_file(path)
    assert (code, out["status"]) == (4, "stale")
    assert [c["address"] for c in out["execution"]["changed"]] == ["b"]
    assert pf.mutations(since) == []
    assert pf.state()["c"]["data"]["applied_inputs"]["Size"] == 1


def test_pl06_same_plan_twice_is_refused(pf):
    pf.apply()
    path, _ = pf.plan_file(size=2)
    assert pf.apply_file(path)[0] == 0
    since = pf.last_call()
    code, out, _ = pf.apply_file(path)
    assert (code, out["status"]) == (4, "already_applied")
    assert "already applied" in out["message"]
    assert pf.mutations(since) == []


def test_pl06_a_run_that_never_got_its_lease_did_not_apply_the_plan(pf, monkeypatch):
    """08 § Apply step 2: the run record is made before the leases; a run
    that gave up waiting for them (Locked, exit 5: another run took the stack
    between recover and the executor) did nothing, so the same plan file
    applies once the lease is free."""
    import buldoz_engine.execute
    from buldoz_engine.apply import apply_plan
    from buldoz_store.api import Locked

    pf.apply()
    path, _ = pf.plan_file(size=2)

    def held(*args, **kwargs):
        raise Locked("demo/* is held by run someone-else", holder={"run_id": "someone-else"})

    since = pf.last_call()
    with monkeypatch.context() as patch:
        patch.setattr(buldoz_engine.execute, "acquire_ordered", held)
        store = SQLiteStore.open(pf.store_path)
        try:
            with pytest.raises(Locked):
                apply_plan(path, store=store, providers=pf.providers, secrets=SECRETS)
        finally:
            store.close()
    assert pf.mutations(since) == []
    code, out, err = pf.apply_file(path)
    assert code == 0, (out, err[-3000:])
    assert pf.state()["a"]["data"]["applied_inputs"]["Size"] == 2


def test_pl15_refresh_does_not_stale_the_plan_but_a_changed_object_stops_its_action(pf):
    pf.apply()
    path, _ = pf.plan_file(size=2, csize=2)
    state = pf.state()
    # Out-of-band change of `a`, then a refresh writes it to a's row (observation only).
    changed = pf.control.control("mutate", pid=state["a"]["data"]["pid"], patch={"Mode": "fast"})
    for address in ("a", "c"):
        observed = {**state[address]["data"]["observed"]}
        if address == "a":
            observed = {k: changed["properties"][k] for k in observed if k in changed["properties"]}
        _refresh(pf.store_path, address, observed)
    after = pf.state()
    assert after["a"]["content_version"] == state["a"]["content_version"]
    assert after["a"]["row_version"] > state["a"]["row_version"]
    code, out, _ = pf.apply_file(path)
    assert code == 6, out  # not stale (exit 4): the observation check stops `a` only
    got = outcomes(out)
    assert got["a"]["status"] == "stale" and "changed since plan" in got["a"]["error"]["message"]
    assert got["b"]["status"] == "blocked"
    assert got["c"]["status"] == "done"


def _refresh(store_path: str, address: str, observed: dict) -> None:
    """What `bdz refresh` (step 11) writes: an observation-only row write."""
    from buldoz_store.sqlite import SQLiteStore

    store = SQLiteStore.open(store_path)
    try:
        lease = store.acquire("demo", "", "exclusive", {"run_id": "refresh"}, 30)
        row = store.get_resource("demo", address)
        store.put_resource("demo", address, {**row.data, "observed": observed}, row.row_version, lease.fence,
                           observation_only=True)
        store.release(lease)
    finally:
        store.close()


# --------------------------------------------------------------------------- PL-04


def test_pl04_out_of_band_change_stops_that_action_and_its_dependents(pf):
    pf.apply()
    path, planned = pf.plan_file(size=2, csize=2)
    by_addr = {a["address"]: a for a in planned["actions"]}
    assert by_addr["a"]["id"] in by_addr["b"]["after_actions"]
    pid = pf.state()["a"]["data"]["pid"]
    pf.control.control("mutate", pid=pid, patch={"Mode": "fast"})
    since = pf.last_call()
    code, out, _ = pf.apply_file(path)
    assert code == 6
    got = outcomes(out)
    assert (got["a"]["status"], got["b"]["status"], got["c"]["status"]) == ("stale", "blocked", "done")
    assert {c["type"] for c in pf.mutations(since)} == {"fake:Tagged"}
    assert [c["op"] for c in pf.mutations(since)] == ["update"]  # c only
    assert pf.state()["a"]["data"]["applied_inputs"]["Size"] == 1


# --------------------------------------------------------------------------- PL-05, PL-12


def test_pl05_pl12_secret_changed_stops_its_users_and_is_never_written(pf):
    pf.apply()
    path, planned = pf.plan_file(rev=2, csize=2)
    assert kinds(planned) == {"s": "update", "c": "update"}
    generated = [o["all_properties"]["Secret"] for o in pf.control.control("objects", type="fake:Secretive")]
    # PL-12: no secret plaintext anywhere in the artifact.
    raw = path.read_bytes()
    for plain in [*SECRETS.values(), *generated]:
        assert plain.encode() not in raw
    new = "rotated-password-9876543210"
    since = pf.last_call()
    code, out, err = pf.apply_file(path, secrets={ref: new for ref in SECRETS})
    assert code == 6
    got = outcomes(out)
    assert got["s"]["status"] == "stale" and "changed since plan" in got["s"]["error"]["message"]
    assert got["c"]["status"] == "done"
    assert [c["type"] for c in pf.mutations(since)] == ["fake:Tagged"]
    for text in (json.dumps(out), err, Path(pf.store_path).read_bytes().decode("latin-1")):
        assert new not in text and SECRETS["env:DB_PASSWORD"] not in text


# --------------------------------------------------------------------------- PL-14


def test_pl14_provider_binary_replaced_is_refused_before_it_starts(pf):
    pf.apply()
    path, _ = pf.plan_file(size=2)
    pf.binary.write_text(pf.binary.read_text() + "# rebuilt\n")
    since = pf.last_call()
    code, out, _ = pf.apply_file(path)
    assert (code, out["code"]) == (1, "planfile.provider_changed")
    assert pf.control.control("calls", since=since) == []


# --------------------------------------------------------------------------- EN-54


def test_en54_plan_file_of_a_project_layer_applies_with_its_entries(pf, tmp_path):
    """The plan embeds the project-layered fake:Tagged entry; the apply hands
    the provider the plan's entries (no bundle on disk, no provider setting):
    it applies. A provider set to another bundle (an explicit
    ``BULDOZ_FAKE_REGISTRY`` wins) is refused before any call (05 § describe)."""
    pf.registry = project_registry(tmp_path, "en54-plan", [timeouts_overlay("fake:Tagged")])
    assert pf.apply()["status"] == "finished"
    path, _ = pf.plan_file(size=2)
    own = pf.providers
    pf.providers = {"fake": {**own["fake"], "env": {**own["fake"]["env"], "BULDOZ_FAKE_REGISTRY": str(REGISTRY)}}}
    since = pf.last_call()
    code, out, _ = pf.apply_file(path)
    assert (code, out["status"]) == (1, "refused"), out
    assert "provider fake serves registry entry" in out["message"] and "for fake:Tagged" in out["message"]
    assert pf.control.control("calls", since=since) == []
    pf.providers = own
    code, out, _ = pf.apply_file(path)
    assert code == 0, out
    assert pf.state()["a"]["data"]["applied_inputs"]["Size"] == 2


# --------------------------------------------------------------------------- PL-08, PL-09


def test_pl08_may_change_value_that_does_not_narrows_to_noop(pf):
    pf.control.control("stable_computed", type="fake:Tagged")
    assert pf.apply(case="computed8")["status"] == "finished"
    path, planned = pf.plan_file(case="computed8", srcsize=2)
    dst = next(a for a in planned["actions"] if a["address"] == "dst")
    assert dst["kind"] == "update" and dst["envelope"] == "update"
    [unknown] = [u for u in json.loads(path.read_bytes())["unknowns"] if u["value"]["address"] == "src"]
    assert unknown["flows_into"][0]["certain"] is False
    since = pf.last_call()
    code, out, _ = pf.apply_file(path)
    assert code == 0, out
    got = outcomes(out)
    assert got["src"]["status"] == "done"
    assert got["dst"]["status"] == "narrowed" and got["dst"]["note"].startswith("noop")
    assert got["dst"]["calls"] == 0
    assert [c["type"] for c in pf.mutations(since)] == ["fake:Tagged"]  # src's update only
    assert out["execution"]["narrowed"][0]["address"] == "dst"


@pytest.mark.parametrize("narrowed_by_hand", [True, False], ids=["envelope-update", "envelope-replace"])
def test_pl09_value_requiring_replace_exceeds_the_plan(pf, narrowed_by_hand):
    """The planner shows the possible replace (envelope `replace`); the guard
    must hold whatever the artifact says, so the first case narrows the
    envelope to `update` by hand (PL-09 as written). Either way apply stops
    the action — an update action cannot carry out a replace — and blocks its
    dependents; no replace call is made."""
    assert pf.apply(case="computed9")["status"] == "finished"
    path, planned = pf.plan_file(case="computed9", srcsize=2)
    named = next(a for a in planned["actions"] if a["address"] == "named")
    assert (named["kind"], named["envelope"]) == ("update", "replace")
    if narrowed_by_hand:
        def narrow(artifact):
            next(a for a in artifact["actions"] if a["address"] == "named")["envelope"] = "update"
        path = rewrite(path, narrow)
    since = pf.last_call()
    # a hand-edited plan is not authenticated (PL-02b): the reviewer vouches for its hash
    code, out, _ = pf.apply_file(path, "--expect-hash", digest(json.loads(path.read_bytes())))
    assert code == 6
    got = outcomes(out)
    assert got["src"]["status"] == "done"
    assert got["named"]["status"] == "exceeded" and "re-plan needed" in got["named"]["error"]["message"]
    assert got["after"]["status"] == "blocked"
    assert "re-plan needed" in out["execution"]["message"]
    assert [c for c in pf.mutations(since) if c["type"] == "fake:Named"] == []
    assert len(pf.control.control("objects", type="fake:Named")) == 1


def test_plan_file_refuses_sensitive_literals(tmp_path):
    from buldoz_engine.planfile import PlanFileError

    artifact = {"stack": "demo", "actions": [{"address": "x", "after": {
        "Password": {"$t": "hmac", "k": "plan", "v": "00"}, "Ok": {"$t": "hmac", "k": "plan", "v": "00", "ref": "env:X"}}}]}
    with pytest.raises(PlanFileError) as exc:
        write_plan(artifact, tmp_path)
    assert exc.value.code == "planfile.sensitive_literal" and "x Password" in exc.value.message
    assert digest(artifact) and canonicalize(artifact)


def test_lifecycle_only_record_applies_from_a_plan_file(pf):
    """fix-lifecycle-only: a protect-only change is a state-only `record`;
    applied from a plan file (no program), the row takes the node's
    lifecycle from the plan's `nodes`, with no cloud call."""
    assert pf.apply()["status"] == "finished"
    path, planned = pf.plan_file(cprotect=1)
    [action] = planned["actions"]
    assert (action["address"], action["kind"], action["reason"]) == ("c", "record", "lifecycle change")
    since = pf.last_call()
    code, out, _ = pf.apply_file(path)
    assert code == 0, out
    assert outcomes(out)["c"]["status"] == "done"
    assert pf.mutations(since) == []
    assert pf.state()["c"]["data"]["lifecycle"] == {"protect": True}


# --------------------------------------------------------------------------- keyless stores (security review)


def _hmacs(value):
    if isinstance(value, dict):
        if value.get("$t") == "hmac":
            yield value
        for v in value.values():
            yield from _hmacs(v)
    elif isinstance(value, list):
        for v in value:
            yield from _hmacs(v)


def test_keyless_store_hmacs_with_its_own_random_key(pf):
    """A store without store keys HMACs secrets with its own random key
    (meta.dev_hmac_key, made at init), not a public constant: rows and plan
    files no longer let anyone test guesses offline."""
    from buldoz_engine.crypto import LEGACY_HMAC
    from buldoz_engine.knowledge import hmac_value

    pf.apply()
    store = SQLiteStore.open(pf.store_path)
    try:
        key = store.meta()[0]["dev_hmac_key"]
    finally:
        store.close()
    found = [h for row in pf.state().values() for h in _hmacs(row["data"].get("applied_inputs"))]
    assert found and {h["k"] for h in found} == {key["key_id"]}
    public = hmac_value(*LEGACY_HMAC, SECRETS["env:DB_PASSWORD"])["v"]
    assert public not in {h["v"] for h in found}
    path, _ = pf.plan_file(rev=2)
    assert public.encode() not in path.read_bytes() and key["key_id"].encode() in path.read_bytes()


def test_providers_are_stopped_when_the_store_keys_fail_to_load(pf, monkeypatch):
    """Review of 12-18, finding 14: an error loading the store keys while
    applying a plan file left the started provider processes running."""
    import buldoz_engine.apply
    from buldoz_engine.backend import BackendClient

    assert pf.apply()["status"] == "finished"
    path, _ = pf.plan_file(size=2)
    started, closed = [], []
    start, close = BackendClient.start, BackendClient.close
    monkeypatch.setattr(BackendClient, "start", lambda self: (started.append(self), start(self))[1])
    monkeypatch.setattr(BackendClient, "close", lambda self: (closed.append(self), close(self))[1])

    def failing(*args, **kwargs):
        raise RuntimeError("injected: the KEK cannot be unwrapped")

    monkeypatch.setattr(buldoz_engine.apply, "run_keys", failing)
    store = SQLiteStore.open(pf.store_path)
    try:
        with pytest.raises(RuntimeError, match="KEK"):
            buldoz_engine.apply._apply_plan(path, store=store, providers=pf.providers, secrets=SECRETS)
    finally:
        store.close()
    assert started and all(c in closed for c in started)
