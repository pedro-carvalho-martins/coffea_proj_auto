"""Small durable storage alerts, independent of the normal event CSV."""

import glob
import csv
import hashlib
import json
import os
import threading
import time
import uuid
from urllib.error import HTTPError
from datetime import datetime

import queueStorage
import shared_resource
from app_paths import QUEUE_RECOVERY_DIR, STORAGE_ALERTS_DIR


COOLDOWN_SECONDS = 900
MAX_ALERTS_PER_SYNC = 5
_lock = threading.Lock()
_last_notes = {}
_memory_notices = {}
_last_attempts = {}


def note_failure(operation, path, error, record_id=None):
    """Record only failure metadata; never interfere with a payment result."""
    try:
        key = operation + ":" + os.path.basename(path) + ":" + type(error).__name__
        now = time.time()
        with _lock:
            if now - _last_notes.get(key, 0) < COOLDOWN_SECONDS:
                return
            filename = os.path.join(STORAGE_ALERTS_DIR, hashlib.sha256(key.encode()).hexdigest()[:20] + ".json")
            previous = _read(filename)
            if now - previous.get("noted_at", 0) < COOLDOWN_SECONDS:
                return
            _last_notes[key] = now
            # An unsent notice must survive repeated failures unchanged.
            if previous and not previous.get("notified"):
                return
            detail = type(error).__name__
            if isinstance(error.__cause__, HTTPError):
                detail += f" HTTP={error.__cause__.code}"
            if isinstance(error, OSError):
                detail += f" errno={error.errno}"
            if isinstance(error, csv.Error) or str(error) in (
                "Original backup verification failed", "Queue changed while preserving original",
                "Queue changed during recovery; original left untouched",
                "Queue changed again after recovery", "Incomplete server acknowledgement",
            ):
                detail += ": " + str(error)[:120]
            message = f"operation={operation}; file={os.path.basename(path)}; {detail}"
            if record_id:
                try:
                    message += "; transaction_uuid=" + str(uuid.UUID(str(record_id)))
                except ValueError:
                    pass
            notice = {
                "event_id": str(uuid.uuid4()), "code": "storage.operation_failed",
                "message": message[:500], "noted_at": now,
                "datetime": datetime.now().astimezone().isoformat(timespec="seconds"),
                "notified": False,
            }
            try:
                queueStorage.write_json(filename, notice)
            except OSError:
                _memory_notices[filename] = notice
    except Exception:
        pass


def _read(path):
    try:
        with open(path, encoding="utf-8") as source:
            value = json.load(source)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def transmit_pending():
    if shared_resource.customer_interaction_active.is_set() or not _lock.acquire(False):
        return
    try:
        _transmit_pending()
    except Exception:
        pass
    finally:
        _lock.release()


def _transmit_pending():
    import rwSystemId
    import rwSystemVersion
    import rwServerPairingSettings
    from server_api_client import post_json

    now = time.time()
    notices = []
    for value in _memory_notices.values():
        if now - value.get("last_attempt", 0) >= COOLDOWN_SECONDS:
            value["last_attempt"] = now
            notices.append((None, value))
        if len(notices) >= MAX_ALERTS_PER_SYNC:
            break
    paths = (
        glob.iglob(os.path.join(QUEUE_RECOVERY_DIR, "*", "recovery_summary.json")),
        glob.iglob(os.path.join(STORAGE_ALERTS_DIR, "*.json")),
    )
    for group in paths:
        if len(notices) >= MAX_ALERTS_PER_SYNC:
            break
        for path in group:
            value = _read(path)
            if not value or value.get("notified"):
                continue
            if "incident_id" in value:
                required = ("file", "candidate_sha256", "retained_records", "quarantined_sections",
                            "quarantined_bytes", "sections", "datetime")
                if any(key not in value for key in required):
                    continue
                if not value.get("applied"):
                    # Resume a crash between replacing the queue and committing its summary.
                    try:
                        if queueStorage.digest(value["file"]) != value["candidate_sha256"]:
                            continue
                    except OSError:
                        continue
                    value["applied"] = True
                incident = value["incident_id"]
                value["event_id"] = str(uuid.uuid5(
                    uuid.NAMESPACE_URL, "queue-recovery:" + rwSystemId.readSystemId() + ":" + incident,
                ))
                value["code"] = "storage.queue_quarantined"
                value["message"] = (
                    f"Fila {os.path.basename(value['file'])} recuperada; "
                    f"preservados={value['retained_records']}; quarentena: "
                    f"trechos={value['quarantined_sections']}, bytes={value['quarantined_bytes']}; "
                    f"motivo={value['sections'][0]['reason'] if value['sections'] else 'unknown'}; "
                    f"original preservado em log_files/recovery/{incident}/"
                )[:500]
            if any(key not in value for key in ("event_id", "code", "message", "datetime")):
                continue
            if now - max(value.get("last_attempt", 0), _last_attempts.get(value["event_id"], 0)) < COOLDOWN_SECONDS:
                continue
            value["last_attempt"] = now
            _last_attempts[value["event_id"]] = now
            try:
                queueStorage.write_json(path, value)
            except OSError:
                pass
            notices.append((path, value))
            if len(notices) >= MAX_ALERTS_PER_SYNC:
                break
        if len(notices) >= MAX_ALERTS_PER_SYNC:
            break
    if not notices or shared_resource.customer_interaction_active.is_set():
        return
    try:
        version = rwSystemVersion.readVersion().strip()[:100] or "unknown"
    except (OSError, ValueError):
        version = "unknown"
    records = [{
        "event_id": value["event_id"], "datetime": value["datetime"],
        "component": "local_storage", "error_code": value["code"],
        "short_message": value["message"], "version": version,
    } for _path, value in notices]
    response = post_json("/events/batch", {
        "sistema_pag_id": rwSystemId.readSystemId(), "records": records,
    }, rwServerPairingSettings.read_pairing_token(), timeout=3)
    acknowledged = {str(item) for item in response.get("accepted_ids", [])}
    for path, value in notices:
        if value["event_id"] in acknowledged:
            value["notified"] = True
            if path is not None:
                try:
                    queueStorage.write_json(path, value)
                except OSError:
                    pass
    for key in list(_memory_notices):
        if _memory_notices[key].get("notified"):
            del _memory_notices[key]
