"""RG-07, RG-08: one fake:Tagged whose `Mode` the fake can respell."""
from buldoz import Config
from buldoz.providers import fake

config = Config()
fake.Tagged("app", name="app-1", size=1, mode=config.get("mode") or "fast")
