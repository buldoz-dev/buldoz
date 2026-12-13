"""Unit checks of the store contract helpers (behaviour is in conformance/store)."""

import pytest

from buldoz_store.api import JOURNAL_TERMINAL, JOURNAL_TRANSITIONS, Lease, covers, overlaps


@pytest.mark.parametrize(
    ("subtree", "address", "expected"),
    [
        ("", "anything/at:all", True),
        ("net", "net", True),
        ("net", "net/vpc", True),
        ("net", "net/subnet:a", True),
        ("net", "network", False),
        ("net", "network/vpc", False),
        ("net/vpc", "net", False),
        ("net:a", "net:a/x", True),
    ],
)
def test_covers_is_segment_wise(subtree, address, expected):
    assert covers(subtree, address) is expected


def test_overlap_is_symmetric():
    assert overlaps("net", "net/vpc") and overlaps("net/vpc", "net")
    assert not overlaps("net", "network")


def test_terminal_states_have_no_way_out():
    for status in JOURNAL_TERMINAL:
        assert JOURNAL_TRANSITIONS[status] == frozenset()
    assert "intent" not in JOURNAL_TRANSITIONS["pending"]  # never backwards


def test_lease_wire_round_trip():
    lease = Lease("demo", "net", "exclusive", 7, {"run_id": "01X"}, 1.5, 60.0)
    assert Lease.from_wire(lease.to_wire()) == lease


def test_read_only_store_denies_every_write_and_passes_reads():
    from buldoz_store.api import Denied, ReadOnlyStore

    class Fake:
        closed = False

        def meta(self):
            return {"store_id": "s"}, 1

        def put_resource(self, *args, **kwargs):  # pragma: no cover - must never be reached
            raise AssertionError("write reached the store")

        def close(self):
            self.closed = True

    inner = Fake()
    store = ReadOnlyStore(inner)
    assert store.meta() == ({"store_id": "s"}, 1)
    for name in ("put_meta", "put_resource", "delete_resource", "append_journal", "update_journal", "acquire",
                 "renew", "release", "begin_run", "end_run", "put_exports", "put_readers"):
        with pytest.raises(Denied):
            getattr(store, name)()
    store.close()
    assert inner.closed
