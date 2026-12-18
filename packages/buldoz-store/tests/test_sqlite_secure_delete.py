"""SQLite secure delete (15, ◆ review of 12-18): a row value a write
replaces is zeroed, not left in the page's free space — a row re-scrubbed by
a migration (DX audit E1) or resealed by `state rekey` keeps no copy of the
plaintext it held."""

from __future__ import annotations

from buldoz_store.sqlite import SQLiteStore

SECRET = "s3cret-password-0123456789"


def test_a_replaced_value_leaves_no_trace_in_the_files(tmp_path):
    path = tmp_path / "state.db"
    store = SQLiteStore.init(path)
    lease = store.acquire("s", "", "exclusive", {"run_id": "r", "host": "h", "pid": 1}, 30.0)
    row = store.put_resource("s", "a", {"pid": "p", "status": "live",
                                        "observed": {"Env": {"P": SECRET}, "pad": "x" * 400}}, None, lease.fence)
    # a shorter value: without secure delete, the old cell bytes stay in the page
    store.put_resource("s", "a", {"pid": "p", "status": "live", "observed": {"Env": {"P": {"$t": "hmac"}}}},
                       row.row_version, lease.fence)
    store.release(lease)
    store.close()
    blob = b"".join(f.read_bytes() for f in tmp_path.glob("state.db*"))
    assert SECRET.encode() not in blob
