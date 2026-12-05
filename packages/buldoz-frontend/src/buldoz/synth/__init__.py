"""Synth API used by programs and by the front-end (06-synth-rpc.md).

    python -I -m buldoz.synth <entry.py>       # run by the engine, fd 3 = channel
"""

from .runtime import NotInSynth, RpcError, call, emit, emitted, hello, log

__all__ = ["NotInSynth", "RpcError", "call", "emit", "emitted", "hello", "log"]
