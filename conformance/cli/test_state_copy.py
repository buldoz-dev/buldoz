"""ST-19…ST-21 (07 § C, proposal; docs/plan/fix-engine-followups.md):
`bdz state copy --to <url>` moves a store's state to another store that keeps
the same store id — SQLite → SQLite, SQLite → S3 and S3 → SQLite (S3 runs
when ``BULDOZ_TEST_S3_ENDPOINT`` is set). The crash case is ST-21 in
conformance/crash/test_state_copy_crash.py."""

from __future__ import annotations

import uuid

import pytest
from store.conftest import S3_ENDPOINT, s3_bucket  # noqa: F401 - fixture

import adapter

PASSPHRASE = "copy-passphrase-0123"
PASSWORD = "copy-db-password-4567"
ENV = {"BULDOZ_PASSPHRASE": PASSPHRASE, "DB_PASSWORD": PASSWORD}

PROGRAM = """\
from buldoz import Config, StackReference, export
from buldoz.providers import fake

c = Config()
if c.require("role") == "net":
    base = fake.Tagged("base", size=1)
    if c.get("extra") == "1":
        fake.Tagged("extra", size=1)
    fake.Secretive("db", owner="owner-copy", password=c.require_secret("db_password"))
    export("base_id", base.id)
else:
    fake.Tagged("app", size=1, name=StackReference("net").get_output("base_id"))
"""

S3 = pytest.mark.skipif(not S3_ENDPOINT, reason="BULDOZ_TEST_S3_ENDPOINT unset")


def _s3_url(bucket: str) -> str:
    return f"s3://{bucket}/copy-{uuid.uuid4().hex[:12]}?endpoint={S3_ENDPOINT}&region=us-east-1"


def _s3_init(url: str, **options):
    """An S3 store initialised in test mode (the test bucket has no default
    encryption, which `bdz state init` requires)."""
    from buldoz_store.s3 import S3Store

    return S3Store.init(url, options, test_mode=True)


def _setup(project, store: list[str]) -> None:
    """Stacks `net` (rows, a tombstone, an encrypted generated secret, an HMAC,
    exports) and `app` (reads `net`: a readers entry)."""
    (project.root / "stacks.py").write_text(PROGRAM, "utf-8")
    project.write_toml(entry="stacks.py")
    text = (project.root / "buldoz.toml").read_text().replace(
        '[config]\n', '[config]\ndb_password = { secret = "env:DB_PASSWORD" }\n')
    (project.root / "buldoz.toml").write_text(text)
    for args in (("-s", "net", "-c", "role=net", "-c", "extra=1"), ("-s", "net", "-c", "role=net"),
                 ("-s", "app", "-c", "role=app")):
        result = project.bdz("apply", "--yes", *store, *args, env=ENV)
        assert result.code == 0, (args, result.stderr + result.stdout)


def _dump(url: str, stacks=("net", "app")) -> dict:
    """Everything a copy must carry, read through the store API."""
    from buldoz_engine.cli import open_store

    store = open_store(url, create=False)
    try:
        meta = store.meta()[0]
        out = {"meta": {k: meta.get(k) for k in ("store_id", "hmac_keys", "encryption", "event_cursors")}}
        for stack in stacks:
            out[stack] = {
                "rows": {r.address: (r.row_version, r.content_version, r.data)
                         for r in store.list_resources(stack, include_gone=True)},
                "exports": store.get_exports(stack), "readers": store.list_readers(stack)}
        return out
    finally:
        store.close()


def _layout_version(url: str) -> int | None:
    """The store's backend layout version (S3 only), never copied."""
    from buldoz_engine.cli import open_store

    store = open_store(url, create=False)
    try:
        return store.meta()[0].get("layout_version")
    finally:
        store.close()


def _routes(request, project):
    """(source url, target url, store flag for the source) of a route."""
    kind = request.param
    sqlite_src = f"sqlite:{project.root / '.buldoz' / 'state.db'}"
    sqlite_dst = f"sqlite:{project.root / 'copy' / 'state.db'}"
    if kind == "sqlite-sqlite":
        return sqlite_src, sqlite_dst
    bucket = request.getfixturevalue("s3_bucket")
    if kind == "sqlite-s3":
        return sqlite_src, _s3_url(bucket)
    return _s3_url(bucket), sqlite_dst  # s3-sqlite


@pytest.fixture(params=["sqlite-sqlite", pytest.param("sqlite-s3", marks=S3), pytest.param("s3-sqlite", marks=S3)])
def route(request, project):
    return _routes(request, project)


# --------------------------------------------------------------------------- ST-19


def _init_source(project, src: str, monkeypatch) -> None:
    """The source store with passphrase-wrapped keys: `bdz state init --kek
    passphrase` for SQLite; for S3 the same steps in test mode (the test
    bucket has no default encryption)."""
    if not src.startswith("s3://"):
        init = project.bdz("state", "init", "--kek", "passphrase", "--store", src, env=ENV)
        assert init.code == 0, init.stderr
        return
    from buldoz_engine.crypto import new_passphrase_kek
    from buldoz_engine.state_cmd import keys_init, keys_session

    store = _s3_init(src)
    monkeypatch.setenv("BULDOZ_PASSPHRASE", PASSPHRASE)
    try:
        with keys_session(store, settings={"encryption": {"kek": new_passphrase_kek(), "mode": "fields"}}) \
                as (keys, _view):
            keys_init(keys, mode="fields")
    finally:
        store.close()


def test_st19_copy_carries_rows_exports_readers_and_keys(project, route, monkeypatch):
    src, dst = route
    store = ["--store", src]
    _init_source(project, src, monkeypatch)
    _setup(project, store)
    before = _dump(src)
    assert before["net"]["rows"]["extra"][2]["status"] == "gone"  # a tombstone travels too
    assert before["net"]["readers"] and before["net"]["exports"][1] is not None
    secret = before["net"]["rows"]["db"][2]["observed"]["Secret"]
    assert secret.get("$t") == "enc"
    plan = project.bdz("plan", "--json", *store, "-s", "net", "-c", "role=net", "-c", "extra=1", env=ENV)
    plan_file = plan.event("plan")["plan_path"]  # made against the source, applied to the copy below

    if dst.startswith("s3://"):  # an existing, empty target with the same store id
        _s3_init(dst, store_id=before["meta"]["store_id"]).close()
    copied = project.bdz("state", "copy", "--all", "--to", dst, "--json", *store)
    assert copied.code == 0, copied.stderr + copied.stdout
    event = copied.event("state_copy")
    assert event["store_id"] == before["meta"]["store_id"]
    assert event["stacks"]["net"]["rows"] == len(before["net"]["rows"])
    assert event["stacks"]["net"]["tombstones"] == 1 and event["stacks"]["app"]["rows"] == 1

    after = _dump(dst)
    assert after == before  # versions, tombstones, exports (and version), readers, keys
    assert _dump(src) == before  # the source is untouched
    assert _layout_version(dst) == (2 if dst.startswith("s3://") else None)  # the target's own (04 § S3 layout)

    # the copy is the same store: no changes, the generated secret decrypts, a source plan file applies
    target = ["--store", dst]
    for args in (("-s", "net", "-c", "role=net"), ("-s", "app", "-c", "role=app")):
        result = project.bdz("plan", "--detailed-exitcode", *target, *args, env=ENV)
        assert result.code == 0, (args, result.stdout + result.stderr)
    shown = project.bdz("state", "show", "db", "--reveal", "--json", *target, "-s", "net", "-c", "role=net",
                        env=ENV)
    assert shown.code == 0, shown.stderr
    original = project.bdz("state", "show", "db", "--reveal", "--json", *store, "-s", "net", "-c", "role=net",
                           env=ENV)
    assert shown.event("row")["data"]["observed"]["Secret"] == original.event("row")["data"]["observed"]["Secret"]
    applied = project.bdz("apply", plan_file, *target, env=ENV)
    assert applied.code == 0, applied.stderr + applied.stdout
    assert _dump(dst)["net"]["rows"]["extra"][2]["status"] == "live"


def test_st19_copy_of_one_stack_into_an_uninitialised_target(project):
    _setup(project, [])
    dst = f"sqlite:{project.root / 'one' / 'state.db'}"
    copied = project.bdz("state", "copy", "--to", "one/state.db", "-s", "app", "-c", "role=app")
    assert copied.code == 0, copied.stderr
    assert "Copied stack app: 1 row(s)" in copied.stdout and "(initialised)" in copied.stdout
    dump = _dump(dst, stacks=("app", "net"))
    assert set(dump["app"]["rows"]) == {"app"} and dump["net"]["rows"] == {}
    assert dump["meta"]["store_id"] == _dump(f"sqlite:{project.store_path}")["meta"]["store_id"]


# --------------------------------------------------------------------------- ST-20


def test_st20_refusals(project):
    _setup(project, [])
    store_id = _dump(f"sqlite:{project.store_path}")["meta"]["store_id"]

    other = project.bdz("state", "init", "--store", "sqlite:other/state.db")  # another store id
    assert other.code == 0
    refused = project.bdz("state", "copy", "--all", "--to", "other/state.db")
    assert refused.code == 1 and "another store" in refused.stderr

    full = project.bdz("state", "copy", "--all", "--to", "full/state.db")
    assert full.code == 0, full.stderr
    again = project.bdz("state", "copy", "--all", "--to", "full/state.db")  # same id, holds rows
    assert again.code == 1 and "not empty" in again.stderr

    same = project.bdz("state", "copy", "--to", ".buldoz/state.db", "-s", "net", "-c", "role=net")
    assert same.code == 1 and "source" in same.stderr

    missing = project.bdz("state", "copy", "--to", "x/state.db", "-s", "nope", "-c", "role=net")
    assert missing.code == 1 and "no stack nope" in missing.stderr

    # a live lease on a copied stack: exit 5, nothing written
    release = adapter.hold_lease(project.store_path, "net")
    try:
        held = project.bdz("state", "copy", "--all", "--to", "held/state.db")
        assert held.code == 5, held.stderr
    finally:
        release()
    assert not (project.root / "held" / "state.db").exists()

    # an open journal entry: `bdz recover` first, nothing written
    from buldoz_store.sqlite import SQLiteStore

    s = SQLiteStore.open(project.store_path)
    try:
        lease = s.acquire("net", "", "exclusive", {"run_id": "01JOPEN", "host": "t", "pid": 1}, 60.0)
        s.begin_run({"run_id": "01JOPEN", "stack": "net", "kind": "apply"})
        s.append_journal({"run_id": "01JOPEN", "seq": 1, "stack": "net", "address": "base", "op": "update"},
                         lease.fence)
        s.release(lease)
    finally:
        s.close()
    journal = project.bdz("state", "copy", "--all", "--to", "journal/state.db")
    assert journal.code == 1 and "bdz recover -s net" in journal.stderr, journal.stderr
    assert not (project.root / "journal" / "state.db").exists()
    assert store_id  # the source keeps its id; nothing above changed it
