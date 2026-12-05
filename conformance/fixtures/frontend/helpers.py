from buldoz.providers import fake


def make_queue(name):
    return _inner(name)


def _inner(name):
    return fake.Tagged(name, name=name)
