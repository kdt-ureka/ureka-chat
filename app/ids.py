import secrets
import time
from uuid import UUID


def new_id() -> str:
    timestamp = int(time.time() * 1000)
    value = (timestamp << 80) | (7 << 76) | (secrets.randbits(12) << 64)
    return str(UUID(int=value | (2 << 62) | secrets.randbits(62)))
