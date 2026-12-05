"""SY-08: a user data source runs in the engine's worker and is locked."""
from _common import emit, locked, node

cidrs = locked("data", {"name": "mydata:office_cidrs", "args": {"site": "paris"}})
emit([node("sg:office", Cidrs=cidrs)])
