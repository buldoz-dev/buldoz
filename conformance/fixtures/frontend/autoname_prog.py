"""FE-16 (front-end half): omitted naming properties become autoname values."""
from buldoz.providers import fake

fake.Tagged("Orders_Queue.v2")                  # lower, [a-z0-9-], max 63, suffix 7
fake.Tagged("x" * 80)                           # prefix truncated to 63 - 7 - 1 = 55
fake.Named("Role.Main")                         # any case, [A-Za-z0-9_-], max 64
fake.Tagged("given", name="explicit-name")      # given: no autoname
