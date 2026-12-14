"""EN-36…38: lifecycle-only changes. Config keys switch `protect`,
`retain_on_delete` and `depends_on` without touching any property; `gone`
lists the resources removed from the program."""
from buldoz import Config, ResourceOptions
from buldoz.providers import fake

config = Config()
gone = set((config.get("gone") or "").split(","))


def flag(key: str) -> bool:
    return config.get(key) == "1"


if "guarded" not in gone:
    fake.Tagged("guarded", name="guarded-1", opts=ResourceOptions(protect=flag("protect")))

if "kept" not in gone:
    fake.Tagged("kept", name="kept-1", opts=ResourceOptions(retain_on_delete=flag("retain")))

# "app" depends on "db" only through depends_on (no property ref)
db = fake.Tagged("db", name="db-1") if "db" not in gone else None
if "app" not in gone:
    fake.Tagged("app", name="app-1", opts=ResourceOptions(depends_on=[db] if db and flag("dep") else []))
