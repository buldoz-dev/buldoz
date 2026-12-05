"""A user data source module (SY-08). Runs in the worker, outside the sandbox:
it opens a local socket to prove network access is allowed there."""
import socket


def office_cidrs(site):
    with socket.socket() as s:  # would raise PermissionError inside synth
        s.bind(("127.0.0.1", 0))
    return {"paris": ["198.51.100.0/24"]}[site]
