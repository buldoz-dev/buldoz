"""emit of an invalid IR is refused with diagnostics."""
from _common import emit, node

emit([node("Bad Address")])
