"""Bounded upload diagnostics sent independently of the CSV queues."""

import csv
import json
import os
import shutil
import sys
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
REPORT_REVISION = 2
BINARY_SAMPLE_BYTES = 256 * 1024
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
    if isinstance(error, csv.Error):
        # The CSV parser reports syntax/size failures without echoing row values.
        description += ": " + str(error)[:120]
    if isinstance(error, UnicodeDecodeError):
        description += f": {error.reason}; decoder_buffer_offset={error.start}"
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
    size = None
    header_status = "unknown"
    reader = None
    parsed = malformed = 0
    first_date = ""
    metadata = ""
    try:
        file_stat = os.stat(path)
        size = file_stat.st_size
        metadata = (
            f"; mtime={datetime.fromtimestamp(file_stat.st_mtime).astimezone().isoformat(timespec='seconds')}"
            f",uid={getattr(file_stat, 'st_uid', '?')},gid={getattr(file_stat, 'st_gid', '?')}"
            f",mode={oct(file_stat.st_mode & 0o777)}"
        )
        if size == 0:
            return f"{label}:bytes=0,empty" + metadata
        with open(path, newline="", encoding="utf-8") as csv_file:
            reader = csv.DictReader(csv_file)
            header_ok = tuple(reader.fieldnames or ()) in supported_headers
            header_status = "ok" if header_ok else "unexpected"
            for row in islice(reader, limit):
                parsed += 1
                malformed += None in row or any(value is None for value in row.values())
                if parsed == 1 and label == "tx":
                    try:
                        first_date = ",first=" + datetime.fromisoformat(row["datetime"]).isoformat()
                    except (ValueError, KeyError, TypeError):
                        first_date = ",first=invalid"
        return (
            f"{label}:bytes={size},header={'ok' if header_ok else 'unexpected'},"
            f"next={parsed},bad={malformed}{first_date}; limit={limit},parser_line={reader.reader.line_num}"
            + metadata
        )
    except FileNotFoundError:
        return f"{label}:missing"
    except Exception as error:
        line = reader.reader.line_num if reader is not None else 0
        return (
            f"{label}:bytes={size},header={header_status},unreadable({describe_error(error)}); "
            f"parsed_before_error={parsed},bad={malformed},parser_line={line}{first_date}"
            + metadata
        )


def _binary_sample(path):
    """Inspect at most 512 KiB per file; never upload the sampled contents."""
    try:
        with open(path, "rb") as binary_file:
            size = os.fstat(binary_file.fileno()).st_size
            samples = [(0, binary_file.read(BINARY_SAMPLE_BYTES))]
            tail_start = max(BINARY_SAMPLE_BYTES, size - BINARY_SAMPLE_BYTES)
            if tail_start < size:
                binary_file.seek(tail_start)
                samples.append((tail_start, binary_file.read(BINARY_SAMPLE_BYTES)))
        sampled = sum(len(data) for _, data in samples)
        nulls = sum(data.count(b"\x00") for _, data in samples)
        offsets = [start + data.index(b"\x00") for start, data in samples if b"\x00" in data]
        ranges = "|".join(f"{start}:{len(data)}" for start, data in samples)
        return (
            f"sample_bytes={sampled}/{size},ranges(offset:length)={ranges},"
            f"NUL_sampled={nulls},first_NUL_sampled={min(offsets) if offsets else 'none'}"
        )
    except Exception as error:
        return "binary_check=" + describe_error(error)


def _snapshot(transaction_path, event_path):
    environment = [
        f"python={sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        f"csv_field_limit={csv.field_size_limit()}",
        f"euid={os.geteuid() if hasattr(os, 'geteuid') else '?'}",
    ]
    try:
        environment.append(f"free_MB={shutil.disk_usage(LOGS_DIR).free // (1024 * 1024)}")
    except OSError as error:
        environment.append("storage=" + describe_error(error))
    queues = (
        ("transactions", "tx", transaction_path, (
            localRecordQueue.TRANSACTION_FIELDS,
            localRecordQueue.DELIVERY_TRANSACTION_FIELDS,
            localRecordQueue.PRE_DELIVERY_TRANSACTION_FIELDS,
            localRecordQueue.LEGACY_TRANSACTION_FIELDS,
        ), 50),
        ("events", "events", event_path, (localRecordQueue.EVENT_FIELDS,), 50),
    )
    parts = []
    for kind, label, path, headers, limit in queues:
        # Binary findings precede metadata so NUL evidence survives truncation.
        parts.append((kind, _binary_sample(path) + "; " + _queue_snapshot(label, path, headers, limit)))
    environment.append(_queue_snapshot(
        "pix", pixDeliveryConfirmation.PENDING_PIX_DELIVERIES_FILE,
        (pixDeliveryConfirmation.DELIVERY_FIELDS,), 10,
    ))
    parts.append(("environment", "; ".join(environment)))
    return parts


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
            and state.get("report_revision") == REPORT_REVISION
            and now - float(state.get("last_sent", 0)) < REPEATED_FAILURE_INTERVAL_SECONDS
        ):
            return
        kind = "record_upload.failure"
    elif not state.get("initial_sent") or state.get("report_revision") != REPORT_REVISION:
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
    message = f"stage={stage}; {problem}; {counts}"
    system_id = rwSystemId.readSystemId()
    # Stable within an hour if a response is lost, including across app restarts.
    event_id = str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"{system_id}:diagnostic-v{REPORT_REVISION}:{kind}:{signature}:{int(now // 3600)}"
    ))
    timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
    version = rwSystemVersion.readVersion()[:100]
    parts = [(kind, message)] + [
        ("record_upload." + label, detail) for label, detail in _snapshot(transaction_path, event_path)
    ]
    records = [
        {
            "event_id": str(uuid.uuid5(uuid.UUID(event_id), code)),
            "datetime": timestamp,
            "component": "recordTransmissionProcess",
            "error_code": code,
            "short_message": (f"report={event_id[:12]}; part={index}/4; " + detail)[:MESSAGE_LIMIT],
            "version": version,
        }
        for index, (code, detail) in enumerate(parts, 1)
    ]
    state["last_attempt"] = now
    if not _save_state(state):
        records[0]["short_message"] = (
            f"report={event_id[:12]}; part=1/4; diagnostic_state_write_failed; " + message
        )[:MESSAGE_LIMIT]
    if shared_resource.customer_interaction_active.is_set():
        return
    response = post_json(
        "/events/batch", {"sistema_pag_id": system_id, "records": records},
        rwServerPairingSettings.read_pairing_token(), timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if {record["event_id"] for record in records}.issubset(
        {str(value) for value in response.get("accepted_ids", [])}
    ):
        state.update(initial_sent=True, signature=signature, last_sent=now, report_revision=REPORT_REVISION)
        _save_state(state)
