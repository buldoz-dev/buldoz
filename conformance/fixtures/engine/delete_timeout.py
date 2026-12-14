"""EN-39: `lifecycle.timeouts.delete` of a resource removed from the program.
Config `delete_timeout` (a Go duration) sets the timeout without touching
any property; `gone=slow` removes the resource."""
from buldoz import Config, CustomTimeouts, ResourceOptions
from buldoz.providers import fake

config = Config()
timeout = config.get("delete_timeout")
if config.get("gone") != "slow":
    fake.Slow("slow", name="slow-t", opts=ResourceOptions(
        custom_timeouts=CustomTimeouts(delete=timeout) if timeout else None))
fake.Tagged("anchor", name="anchor-t")  # keeps the program non-empty when `slow` is gone
