"""SY-02/03/04: forbidden actions raise PermissionError; report them via log."""
import os
import socket
import subprocess

from _common import emit

from buldoz import synth as rt


def probe(name, fn):
    try:
        fn()
        rt.log("info", f"{name}: allowed")
    except PermissionError as exc:
        rt.log("info", f"{name}: refused: {exc}")


probe("network", lambda: socket.create_connection(("127.0.0.1", 9), timeout=1))
probe("subprocess", lambda: subprocess.run(["true"]))
probe("os.system", lambda: os.system("true"))
probe("fork", lambda: os.fork())
probe("write-outside", lambda: open("written-by-synth.txt", "w").write("x"))
tmp = os.environ["BULDOZ_SYNTH_TMP"]
probe("write-tmp", lambda: open(os.path.join(tmp, "ok.txt"), "w").write("x"))
emit([])
