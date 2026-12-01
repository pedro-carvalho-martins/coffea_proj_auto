"""Bounded upload diagnostics sent independently of the CSV queues."""

import csv
import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime
from itertools import islice
from urllib.error import HTTPError, URLError

import localRecordQueue
import pixDeliveryConfirmation
import rwServerPairingSettings
import rwSystemId
import rwSystemVersion
import shared_resource
from app_paths import LOGS_DIR, RECORD_UPLOAD_DIAGNOSTICS_FILE, ensure_parent_dir
from server_api_client import post_json


MIN_ATTEMPT_INTERVAL_SECONDS = 900
REPEATED_FAILURE_INTERVAL_SECONDS = 3600
REQUEST_TIMEOUT_SECONDS = 3
MESSAGE_LIMIT = 500
_lock = threading.Lock()
_memory_state = {}


def describe_error(error):
    """Keep locations and validation reasons, never raw request/response values."""
    cause = error.__cause__
    if isinstance(cause, HTTPError):
        description = f"HTTP {cause.code}"
        if cause.code == 422:
            try:
                details = json.loads(str(error).split(": ", 1)[1]).get("detail", [])
                for item in details[:2]:
                    location = ".".join(str(part) for part in item["loc"])[:80]
                    description += f" field={location} type={str(item['type'])[:40]}"
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        return description
    source = cause or error
    if isinstance(source, URLError) and isinstance(source.reason, BaseException):
        source = source.reason
    description = type(error).__name__
    if source is not error:
        description += "/" + type(source).__name__
    if isinstance(source, OSError):
        description += f" errno={source.errno}"
    if str(error) in (
        "Unexpected pending CSV header",
        "Unexpected Pix delivery CSV header",
    ):
        description += ": " + str(error)
    traceback = error.__traceback__
    if traceback is not None:
        while traceback.tb_next is not None:
            traceback = traceback.tb_next
        description += (
            f" at {os.path.basename(traceback.tb_frame.f_code.co_filename)}"
            f":{traceback.tb_lineno}"
        )
    return description[:220]


def _queue_snapshot(label, path, supported_headers, limit):
    try:
        size = os.stat(path).st_size
        if size == 0:
            return f"{label}:bytes=0,empty"
        with open(path, newline="", encoding="utf-8") as csv_file:
            reader = csv.DictReader(csv_file)
            header_ok = tuple(reader.fieldnames or ()) in supported_headers
            rows = list(islice(reader, limit))
        malformed = sum(
            None in row or any(value is None for value in row.values())
            for row in rows
        )
        first_date = ""
        if rows and label == "tx":
            try:
                first_date = ",first=" + datetime.fromisoformat(rows[0]["datetime"]).isoformat()
            except (ValueError, KeyError, TypeError):
                first_date = ",first=invalid"
        return (
            f"{label}:bytes={size},header={'ok' if header_ok else 'unexpected'},"
            f"next={len(rows)},bad={malformed}{first_date}"
        )
    except FileNotFoundError:
        return f"{label}:missing"
    except Exception as error:
        return f"{label}:unreadable({describe_error(error)})"


def _snapshot(transaction_path, event_path):
    parts = []
    try:
        parts.append(f"free_MB={shutil.disk_usage(LOGS_DIR).free // (1024 * 1024)}")
    except OSError as error:
        parts.append("storage=" + describe_error(error))
    queues = (
        ("tx", transaction_path, (
            localRecordQueue.TRANSACTION_FIELDS,
            localRecordQueue.DELIVERY_TRANSACTION_FIELDS,
            localRecordQueue.PRE_DELIVERY_TRANSACTION_FIELDS,
            localRecordQueue.LEGACY_TRANSACTION_FIELDS,
        ), 50),
        ("pix", pixDeliveryConfirmation.PENDING_PIX_DELIVERIES_FILE,
         (pixDeliveryConfirmation.DELIVERY_FIELDS,), 10),
        ("events", event_path, (localRecordQueue.EVENT_FIELDS,), 50),
    )
    for label, path, headers, limit in queues:
        parts.append(_queue_snapshot(label, path, headers, limit))
    return "; ".join(parts)


def _load_state():
    try:
        with open(RECORD_UPLOAD_DIAGNOSTICS_FILE, encoding="utf-8") as state_file:
            state = json.loads(state_file.read(4096))
        if (
            isinstance(state, dict)
            and float(state.get("last_attempt", 0)) > float(_memory_state.get("last_attempt", 0))
        ):
            _memory_state.update(state)
    except (OSError, ValueError):
        pass
    return dict(_memory_state)


def _save_state(state):
    _memory_state.update(state)
    try:
        ensure_parent_dir(RECORD_UPLOAD_DIAGNOSTICS_FILE)
        temporary_path = RECORD_UPLOAD_DIAGNOSTICS_FILE + ".tmp"
        with open(temporary_path, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file)
            state_file.flush()
            os.fsync(state_file.fileno())
        os.replace(temporary_path, RECORD_UPLOAD_DIAGNOSTICS_FILE)
        return True
    except OSError:
        return False


def report(progress, error, transaction_path, event_path):
    """Never propagate diagnostic failures or report inside a customer flow."""
    if shared_resource.customer_interaction_active.is_set() or not _lock.acquire(False):
        return
    try:
        _report(progress, error, transaction_path, event_path)
    except Exception:
        # A diagnostic failure must not become another queued error or retry loop.
        pass
    finally:
        _lock.release()


def _report(progress, error, transaction_path, event_path):
    now = time.time()
    state = _load_state()
    if now - float(state.get("last_attempt", 0)) < MIN_ATTEMPT_INTERVAL_SECONDS:
        return
    problem = describe_error(error) if error is not None else progress.get("warning", "")
    if problem:
        stage = progress["stage"] if error is not None else progress["warning_stage"]
        signature = stage + ":" + problem
        if (
            state.get("signature") == signature
            and now - float(state.get("last_sent", 0)) < REPEATED_FAILURE_INTERVAL_SECONDS
        ):
            return
        kind = "record_upload.failure"
    elif not state.get("initial_sent"):
        stage, signature, kind = progress["stage"], "", "record_upload.snapshot"
    elif state.get("signature"):
        # Empty queues alone do not prove that the stalled records were delivered.
        prior_stage = state["signature"].split(":", 1)[0]
        count_key = (
            "transactions_removed" if prior_stage.startswith("transactions")
            else "events_removed" if prior_stage.startswith("events")
            else "pix_confirmed"
        )
        if not progress.get(count_key, 0):
            return
        stage, signature, kind = progress["stage"], "", "record_upload.recovery"
    else:
        return

    counts = "; ".join(
        f"{label}(sent/ack/removed)=" + "/".join(
            str(progress.get(prefix + "_" + field, "-"))
            for field in ("submitted", "accepted", "removed")
        )
        for label, prefix in (("tx", "transactions"), ("ev", "events"))
    )
    if "pix_confirmed" in progress:
        counts += f"; pix_ack={progress['pix_confirmed']}"
    if progress.get("transactions_first"):
        try:
            counts += "; tx_first=" + datetime.fromisoformat(progress["transactions_first"]).isoformat()
        except (ValueError, TypeError):
            counts += "; tx_first=invalid"
    message = f"stage={stage}; {problem}; {counts}; " + _snapshot(transaction_path, event_path)
    system_id = rwSystemId.readSystemId()
    # Stable within an hour if a response is lost, including across app restarts.
    event_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"{system_id}:{kind}:{signature}:{int(now // 3600)}"
    ))
    record = {
        "event_id": event_id,
        "datetime": datetime.now().astimezone().isoformat(timespec="seconds"),
        "component": "recordTransmissionProcess",
        "error_code": kind,
        "short_message": message[:MESSAGE_LIMIT],
        "version": rwSystemVersion.readVersion()[:100],
    }
    state["last_attempt"] = now
    if not _save_state(state):
        record["short_message"] = ("diagnostic_state_write_failed; " + message)[:MESSAGE_LIMIT]
    if shared_resource.customer_interaction_active.is_set():
        return
    response = post_json(
        "/events/batch", {"sistema_pag_id": system_id, "records": [record]},
        rwServerPairingSettings.read_pairing_token(), timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if event_id in {str(value) for value in response.get("accepted_ids", [])}:
        state.update(initial_sent=True, signature=signature, last_sent=now)
        _save_state(state)
