"""FE-11: using one type reads one registry entry."""
from buldoz import _bundle
from buldoz.providers import fake
from buldoz.synth import log

fake.Parent("p")
log("info", f"entries-read: {sorted(_bundle.bundle('fake')._entries)}")
