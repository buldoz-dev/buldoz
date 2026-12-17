"""A user data source module (SY-08). Runs in the worker, outside the sandbox:
it opens a local socket to prove network access is allowed there.

The local ``data_source`` stands in for ``buldoz.data_source``: the engine
only needs a top-level function decorated with something named
``data_source`` that sets the marker (06 § User data sources)."""
import socket


def data_source(function):
    function.__buldoz_data_source__ = True
    return function


@data_source
def office_cidrs(site):
    with socket.socket() as s:  # would raise PermissionError inside synth
        s.bind(("127.0.0.1", 0))
    return {"paris": ["198.51.100.0/24"]}[site]


def undecorated(site):
    return ["203.0.113.0/24"]


def looks_decorated(site):
    return ["203.0.113.0/24"]


looks_decorated.__buldoz_data_source__ = True
