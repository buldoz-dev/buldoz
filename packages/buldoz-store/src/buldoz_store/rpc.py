"""store-rpc server: the state store driven over stdin/stdout (PROTOCOL.md).

    python -m buldoz_store.rpc --store sqlite:<path>|s3://<bucket>/<prefix>?endpoint=... [--test-mode]
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import time
from pathlib import Path
from typing import Any, BinaryIO

from .api import RPC_METHODS, Lease, Row, StoreError
from .s3 import S3Store
from .sqlite import SQLiteStore

TEST_METHODS = ("_test.advance_clock", "_test.set_clock_offset", "_test.raw_put_resource")


class BadRequest(Exception):
    code = "BadRequest"


class Server:
    def __init__(self, url: str, test_mode: bool = False):
        if not url.startswith(("sqlite:", "s3://")):
            raise SystemExit(f"unsupported store url {url!r} (sqlite:<path> or s3://<bucket>/<prefix>)")
        self.url = url
        self.test_mode = test_mode
        self.clock_offset = 0.0
        self.store: SQLiteStore | S3Store | None = None

    def clock(self) -> float:
        return time.time() + self.clock_offset

    def _open(self, auto_init: bool = False) -> SQLiteStore | S3Store:
        if self.url.startswith("s3://"):
            return S3Store.open(
                self.url, auto_init=auto_init, test_mode=self.test_mode, clock_offset=lambda: self.clock_offset
            )
        return SQLiteStore.open(Path(self.url.removeprefix("sqlite:")), auto_init=auto_init, clock=self.clock)

    def _init(self, options: dict[str, Any] | None) -> SQLiteStore | S3Store:
        if self.url.startswith("s3://"):
            return S3Store.init(
                self.url, options, test_mode=self.test_mode, clock_offset=lambda: self.clock_offset
            )
        return SQLiteStore.init(Path(self.url.removeprefix("sqlite:")), options, clock=self.clock)

    def _opened(self) -> SQLiteStore | S3Store:
        if self.store is None:
            self.store = self._open()
        return self.store

    # ------------------------------------------------------------------ dispatch

    def handle(self, method: str, params: dict[str, Any]) -> Any:
        if method.startswith("_test."):
            if not self.test_mode or method not in TEST_METHODS:
                raise BadRequest(f"unknown method {method!r}")
            return self._test(method, params)
        if method not in RPC_METHODS:
            raise BadRequest(f"unknown method {method!r}")
        if method == "methods":
            return list(RPC_METHODS) + (list(TEST_METHODS) if self.test_mode else [])
        if method == "init":
            if self.store is not None:
                self.store.close()
            self.store = self._init(params.get("options"))
            return {"store_id": self.store.meta()[0]["store_id"]}
        if method == "open":
            if self.store is None:
                self.store = self._open(auto_init=bool(params.get("auto_init")))
            return {"store_id": self.store.meta()[0]["store_id"]}

        store = self._opened()
        if method in ("renew", "release"):
            params = {**params, "lease": Lease.from_wire(params["lease"])}
        result = getattr(store, method)(**params)
        return self._shape(method, result)

    @staticmethod
    def _shape(method: str, result: Any) -> Any:
        if isinstance(result, Row) or isinstance(result, Lease):
            return result.to_wire()
        if isinstance(result, list) and result and isinstance(result[0], Row):
            return [r.to_wire() for r in result]
        if method == "meta":
            return {"meta": result[0], "version": result[1]}
        if method == "get_journal":
            return {"entry": result[0], "version": result[1]}
        if method == "get_exports":
            return {"exports": result[0], "version": result[1]}
        if method == "get_doc":
            return {"doc": result[0], "version": result[1]}
        if method in ("put_meta", "append_journal", "update_journal", "put_exports", "put_doc"):
            return {"version": result}
        return result

    def _test(self, method: str, params: dict[str, Any]) -> Any:
        if method == "_test.advance_clock":
            self.clock_offset += float(params["seconds"])
            return {"clock_offset": self.clock_offset}
        if method == "_test.set_clock_offset":
            self.clock_offset = float(params["seconds"])
            return {"clock_offset": self.clock_offset}
        return self._opened().raw_put_resource(**params).to_wire()

    # ------------------------------------------------------------------ loop

    def serve(self, inp: BinaryIO, out: BinaryIO) -> None:
        while True:
            header = inp.read(4)
            if len(header) < 4:
                break
            (length,) = struct.unpack(">I", header)
            request = json.loads(inp.read(length))
            reply: dict[str, Any] = {"id": request.get("id")}
            try:
                reply["result"] = self.handle(request["method"], request.get("params") or {})
            except StoreError as exc:
                reply["error"] = {"code": exc.code, "message": str(exc), "details": exc.details}
            except (BadRequest, TypeError, KeyError, ValueError) as exc:
                reply["error"] = {"code": "BadRequest", "message": f"{type(exc).__name__}: {exc}", "details": {}}
            payload = json.dumps(reply, ensure_ascii=False, default=str).encode("utf-8")
            out.write(struct.pack(">I", len(payload)) + payload)
            out.flush()
        if self.store is not None:
            self.store.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="store-rpc", description=__doc__)
    parser.add_argument("--store", required=True, help="sqlite:<path>")
    parser.add_argument("--test-mode", action="store_true", help="enable _test.* methods (never in production)")
    args = parser.parse_args(argv)
    Server(args.store, test_mode=args.test_mode).serve(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
