"""Short-lived, message-scoped connection failures for the local delivery lab."""

import re
import time
from dataclasses import dataclass

CREATE_MESSAGE = re.compile(r"/api/v1/accounts/([1-9][0-9]*)/conversations/([1-9][0-9]*)/messages")


@dataclass
class DeliveryFault:
    expires: float
    duration: int
    attempts: int = 0


_faults: dict[tuple[int, int, str], DeliveryFault] = {}


def arm(account: int, conversation: int, marker: str, duration: int = 30) -> DeliveryFault:
    now = time.monotonic()
    for key in [key for key, candidate in _faults.items() if candidate.expires <= now]:
        del _faults[key]
    key = (account, conversation, marker)
    if key not in _faults:
        if len(_faults) >= 16:
            raise ValueError("Too many active delivery lab faults")
        _faults[key] = DeliveryFault(expires=now + 105, duration=duration)
    return _faults[key]


def state(account: int, conversation: int, marker: str, *, restore: bool = False) -> dict:
    key = (account, conversation, marker)
    fault = _faults.pop(key, None) if restore else _faults.get(key)
    remaining = max(0.0, fault.expires - time.monotonic()) if fault and not restore else 0.0
    return {
        "active": remaining > 0,
        "attempts": fault.attempts if fault else 0,
        "remaining": remaining if fault and fault.attempts else 0.0,
    }


def blocks(method: str, path: str, payload: dict | None) -> bool:
    if not _faults or method.upper() != "POST" or not payload or payload.get("message_type") != "incoming":
        return False
    marker = payload.get("content")
    if not isinstance(marker, str):
        return False
    match = CREATE_MESSAGE.fullmatch(path)
    if match is None:
        return False
    fault = _faults.get((int(match[1]), int(match[2]), marker))
    now = time.monotonic()
    if fault is None or fault.expires <= now:
        return False
    if not fault.attempts:
        fault.expires = now + fault.duration
    fault.attempts += 1
    return True
