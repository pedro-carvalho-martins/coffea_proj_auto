"""Durable CSV storage with conservative recovery. Call queue methods under file_lock."""

import csv
import glob
import errno
import hashlib
import json
import os
from functools import wraps
from datetime import datetime

from app_paths import QUEUE_RECOVERY_DIR, ensure_parent_dir


MAX_RECORD_BYTES = 64 * 1024
_checked = {}


def _report_failures(operation):
    def decorate(function):
        @wraps(function)
        def guarded(path, *args, **kwargs):
            try:
                return function(path, *args, **kwargs)
            except Exception as error:
                import storageHealth
                storageHealth.note_failure(operation, path, error)
                raise
        return guarded
    return decorate


def sync_directory(path):
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    except OSError as error:
        if error.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(descriptor)


def write_json(path, value):
    ensure_parent_dir(path)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as target:
        json.dump(value, target, ensure_ascii=True)
        target.flush()
        os.fsync(target.fileno())
    os.replace(temporary, path)
    sync_directory(os.path.dirname(path))


def fingerprint(path):
    try:
        info = os.stat(path)
        return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except FileNotFoundError:
        return None


def mark_checked(path):
    _checked[path] = fingerprint(path)


def digest(path):
    result = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(64 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


class _RecordLines:
    def __init__(self, source):
        self.source = source
        self.start = 0
        self.raw = bytearray()

    def begin(self):
        self.start = self.source.tell()
        self.raw.clear()

    def __iter__(self):
        return self

    def __next__(self):
        remaining = MAX_RECORD_BYTES - len(self.raw)
        chunk = self.source.readline(remaining + 1)
        if not chunk:
            raise StopIteration
        self.raw.extend(chunk)
        if len(self.raw) > MAX_RECORD_BYTES:
            raise csv.Error("record exceeds safety limit")
        # Only for framing: a NUL-containing record is always quarantined intact.
        return chunk.decode("utf-8").replace("\x00", "\ufffd")


def _records(path, fields, validator, supported_headers=()):
    """Yield (row, raw bytes, offset, issue); an ambiguous CSV tail is one issue."""
    with open(path, "rb") as source:
        lines = _RecordLines(source)
        reader = csv.reader(lines, strict=True)
        lines.begin()
        try:
            header = tuple(next(reader))
            if b"\x00" in lines.raw or header not in (tuple(fields), *supported_headers):
                raise csv.Error("unsupported or damaged header")
        except (csv.Error, UnicodeError, StopIteration):
            source.seek(0)
            yield None, source, 0, "header cannot be trusted; entire file retained"
            return
        while True:
            lines.begin()
            try:
                values = next(reader)
            except StopIteration:
                return
            except (csv.Error, UnicodeError):
                source.seek(lines.start)
                yield None, source, lines.start, "CSV boundary uncertain; remaining bytes retained"
                return
            raw = bytes(lines.raw)
            issue = ""
            row = None
            if b"\x00" in raw:
                issue = "NUL bytes in record"
            elif len(values) != len(header):
                issue = "unexpected column count"
            else:
                original = dict(zip(header, values))
                row = {field: original.get(field, "") for field in fields}
                try:
                    validator(row)
                except (ValueError, TypeError, KeyError, OverflowError):
                    issue = "record validation failed"
            yield row, raw, lines.start, issue


@_report_failures("queue.write")
def write_locked(path, fields, rows, validator):
    ensure_parent_dir(path)
    temporary = path + ".tmp"
    with open(temporary, "w", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(target, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            validator(row)
            writer.writerow(row)
        target.flush()
        os.fsync(target.fileno())
    os.replace(temporary, path)
    sync_directory(os.path.dirname(path))
    mark_checked(path)


def _recover_locked(path, fields, validator, supported_headers):
    before = fingerprint(path)
    checksum = digest(path)
    incident_id = hashlib.sha256((os.path.abspath(path) + checksum + repr(before)).encode()).hexdigest()[:20]
    folder = os.path.join(QUEUE_RECOVERY_DIR, incident_id)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    sync_directory(os.path.dirname(folder))
    basename = os.path.basename(path)
    original = os.path.join(folder, basename.replace(".csv", ".original.csv"))
    if not os.path.exists(original):
        temporary = original + ".tmp"
        with open(path, "rb") as source, open(temporary, "wb") as target:
            for chunk in iter(lambda: source.read(64 * 1024), b""):
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        if digest(temporary) != checksum or fingerprint(path) != before:
            raise OSError("Queue changed while preserving original")
        os.replace(temporary, original)
        sync_directory(folder)
    if digest(original) != checksum:
        raise OSError("Original backup verification failed")

    candidate = os.path.join(folder, "candidate.csv")
    quarantine = os.path.join(folder, basename.replace(".csv", ".quarantine.bin"))
    kept = damaged = quarantined_bytes = 0
    sections = []
    with open(candidate, "w", newline="", encoding="utf-8") as target, open(quarantine, "wb") as rejected:
        writer = csv.DictWriter(target, fieldnames=fields)
        writer.writeheader()
        for row, raw, offset, issue in _records(original, fields, validator, supported_headers):
            if not issue:
                writer.writerow(row)
                kept += 1
                continue
            damaged += 1
            count = 0
            if isinstance(raw, bytes):
                rejected.write(raw)
                count = len(raw)
            else:
                for chunk in iter(lambda: raw.read(64 * 1024), b""):
                    rejected.write(chunk)
                    count += len(chunk)
            quarantined_bytes += count
            if len(sections) < 100:
                sections.append({"offset": offset, "bytes": count, "reason": issue})
        for output in (target, rejected):
            output.flush()
            os.fsync(output.fileno())
    summary = {
        "incident_id": incident_id, "file": path, "original_sha256": checksum,
        "candidate_sha256": digest(candidate), "retained_records": kept,
        "quarantined_sections": damaged, "quarantined_bytes": quarantined_bytes,
        "sections": sections, "section_details_truncated": damaged > len(sections),
        "datetime": datetime.now().astimezone().isoformat(timespec="seconds"),
        "applied": False, "notified": False,
    }
    if digest(original) != checksum:
        raise OSError("Original backup verification failed")
    summary_path = os.path.join(folder, "recovery_summary.json")
    write_json(summary_path, summary)
    if fingerprint(path) != before:
        raise OSError("Queue changed during recovery; original left untouched")
    os.replace(candidate, path)
    sync_directory(os.path.dirname(path))
    sync_directory(folder)
    summary["applied"] = True
    write_json(summary_path, summary)
    mark_checked(path)


def ensure_locked(path, fields, validator, supported_headers=()):
    stamp = fingerprint(path)
    if stamp is None or stamp == _checked.get(path):
        return
    # Finish a committed replacement before new appends can change its checksum.
    for manifest in glob.iglob(os.path.join(QUEUE_RECOVERY_DIR, "*", "recovery_summary.json")):
        try:
            with open(manifest, encoding="utf-8") as source:
                summary = json.load(source)
        except (OSError, ValueError):
            continue
        if not isinstance(summary, dict):
            continue
        if summary.get("file") == path and not summary.get("applied"):
            if digest(path) == summary.get("candidate_sha256"):
                summary["applied"] = True
                try:
                    write_json(manifest, summary)
                except OSError as error:
                    import storageHealth
                    storageHealth.note_failure("recovery.summary", manifest, error)
    if stamp[1] == 0:
        mark_checked(path)
        return
    iterator = _records(path, fields, validator, supported_headers)
    try:
        for _row, _raw, _offset, issue in iterator:
            if issue:
                iterator.close()
                _recover_locked(path, fields, validator, supported_headers)
                return
    finally:
        iterator.close()
    with open(path, newline="", encoding="utf-8") as source:
        header = tuple(next(csv.reader(source)))
    if header != tuple(fields):
        write_locked(path, fields, (row for row, *_rest in _records(path, fields, validator, supported_headers)), validator)
    mark_checked(path)


@_report_failures("queue.read")
def read_locked(path, fields, validator, supported_headers=(), limit=None, _retried=False):
    ensure_locked(path, fields, validator, supported_headers)
    if fingerprint(path) is None or os.path.getsize(path) == 0:
        return []
    rows = []
    iterator = _records(path, fields, validator)
    try:
        for row, _raw, _offset, issue in iterator:
            if issue:
                # A change after the initial check is recovered once, never blindly retried.
                iterator.close()
                if _retried:
                    raise ValueError("Queue changed again after recovery")
                _recover_locked(path, fields, validator, supported_headers)
                return read_locked(path, fields, validator, limit=limit, _retried=True)
            rows.append(row)
            if limit is not None and len(rows) >= limit:
                break
    finally:
        iterator.close()
    return rows


@_report_failures("queue.append")
def append_locked(path, fields, row, validator, supported_headers=()):
    validator(row)
    ensure_locked(path, fields, validator, supported_headers)
    ensure_parent_dir(path)
    new_file = not os.path.exists(path)
    needs_newline = False
    if not new_file and os.path.getsize(path):
        with open(path, "rb") as source:
            source.seek(-1, os.SEEK_END)
            needs_newline = source.read(1) not in (b"\n", b"\r")
    with open(path, "a", newline="", encoding="utf-8") as target:
        writer = csv.DictWriter(target, fieldnames=fields)
        if target.tell() == 0:
            writer.writeheader()
        elif needs_newline:
            target.write("\r\n")
        writer.writerow(row)
        target.flush()
        os.fsync(target.fileno())
    if new_file:
        sync_directory(os.path.dirname(path))
    mark_checked(path)
