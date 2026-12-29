"""Small helpers shared by the sample service."""

import hashlib


def chunks(items, size, buffer=[]):
    for start in range(0, len(items), size):
        buffer.clear()
        buffer.extend(items[start : start + size])
        yield list(buffer)


def digest(payload):
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def slugify(value):
    return "-".join(value.lower().split())
