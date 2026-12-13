"""``python -m buldoz_faultproxy --upstream http://127.0.0.1:19566 --port 0 --port-file p``.

Runs until SIGTERM/SIGINT. With ``--port-file`` the bound URL is written there
once the proxy listens (tests start it as a subprocess and read the file).
"""

from __future__ import annotations

import argparse
import os
import signal
import threading

from .proxy import FaultProxy


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="bdz-faultproxy")
    parser.add_argument("--upstream", required=True, help="http://host:port of the real endpoint")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--port-file", help="write the proxy URL here once listening")
    args = parser.parse_args(argv)

    proxy = FaultProxy(args.upstream, host=args.host, port=args.port).start()
    if args.port_file:
        tmp = f"{args.port_file}.tmp"
        with open(tmp, "w") as f:
            f.write(proxy.url)
        os.replace(tmp, args.port_file)
    else:
        print(proxy.url, flush=True)
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    done.wait()
    proxy.stop()


if __name__ == "__main__":
    main()
