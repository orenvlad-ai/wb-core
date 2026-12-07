"""Module-only quiesce handshake: primary HTTP and the cycle remain alive."""

from pathlib import Path
import json
import time
import uuid
from packages.application.search_cluster_cleaner_authority import _atomic
from packages.application.search_cluster_cleaner_admission import process_identity

REQUEST = "cleaner-legacy-quiesce.json"
RECEIPT = "cleaner-legacy-quiesced.json"


def requested(runtime):
    path = Path(runtime) / REQUEST
    if not path.exists():
        return None
    value = json.loads(path.read_text())
    if value.get("version") != 1 or not value.get("request_id"):
        raise ValueError("invalid cleaner quiesce request")
    return value


def acknowledge(runtime):
    request = requested(runtime)
    if not request:
        raise ValueError("quiesce request missing")
    value = dict(
        version=1,
        request_id=request["request_id"],
        owner=process_identity(),
        listener_released=True,
        acknowledged_at=time.time(),
    )
    _atomic(Path(runtime) / RECEIPT, value)
    return value


def request_quiesce(runtime, *, evidence, timeout=15):
    if not evidence:
        raise ValueError("quiesce evidence required")
    value = requested(runtime)
    if not value:
        value = dict(
            version=1,
            request_id=uuid.uuid4().hex,
            evidence=evidence,
            requested_at=time.time(),
        )
        _atomic(Path(runtime) / REQUEST, value)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        receipt = Path(runtime) / RECEIPT
        if receipt.exists():
            result = json.loads(receipt.read_text())
            if result.get("request_id") == value["request_id"] and result.get(
                "listener_released"
            ):
                return result
        time.sleep(0.1)
    raise TimeoutError("legacy cleaner has not acknowledged quiesce")


def parent_released(runtime, identity):
    try:
        request = requested(runtime)
        receipt = json.loads((Path(runtime) / RECEIPT).read_text())
        return bool(
            request
            and receipt.get("request_id") == request["request_id"]
            and receipt.get("owner") == identity
            and receipt.get("listener_released") is True
        )
    except (OSError, ValueError, TypeError):
        return False
