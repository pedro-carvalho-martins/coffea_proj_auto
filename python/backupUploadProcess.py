"""Maintenance-only upload, entered before any normal payment modules load."""

import hashlib
import json
import os
import queue
import re
import shutil
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError
from uuid import UUID

import queueStorage
import rwServerPairingSettings
import rwSystemId
from app_paths import BACKUP_UPLOAD_STATE_FILE, BACKUP_UPLOAD_SNAPSHOT_DIR, LOGS_BACKUP_DIR
from server_api_client import DeviceApiError, post_bytes, post_json


CHUNK_BYTES = 256 * 1024
MAX_FILE_BYTES = 512 * 1024 * 1024
RETRY_BUDGET_SECONDS = 30
REQUEST_TIMEOUT_SECONDS = 15


def week_date(value):
    match = re.fullmatch(r"(\d{4})-W(\d{2})", str(value))
    if not match:
        raise ValueError("Invalid ISO week")
    return date.fromisocalendar(int(match[1]), int(match[2]), 1)


def requested_names(payload):
    start, end = week_date(payload["start_week"]), week_date(payload["end_week"])
    if start > end or (end - start).days > 7 * 155:
        raise ValueError("Invalid week range")
    names = []
    while start <= end:
        year, week, _ = start.isocalendar()
        names.append(f"backup_full_client_log_Y{year}_W{week:02d}.csv")
        start += timedelta(weeks=1)
    return names


def read_state():
    try:
        with open(BACKUP_UPLOAD_STATE_FILE, encoding="utf-8") as source:
            value = json.load(source)
        return value if isinstance(value, dict) else None
    except FileNotFoundError:
        return None


def _save(state):
    queueStorage.write_json(BACKUP_UPLOAD_STATE_FILE, state)


def _snapshot_folder(command_id):
    root = Path(BACKUP_UPLOAD_SNAPSHOT_DIR).resolve()
    folder = Path(BACKUP_UPLOAD_SNAPSHOT_DIR) / str(UUID(command_id))
    if folder.is_symlink() or folder.resolve().parent != root:
        raise ValueError("Invalid backup snapshot directory")
    return folder


def prepare_request(command):
    command_id = str(UUID(str(command["command_id"])))
    requested_names(command["payload"])
    state = read_state()
    if state and state.get("command_id") == command_id:
        return False
    if state and state.get("phase") != "finished":
        raise ValueError("Another backup upload is already pending")
    _save({"command_id": command_id, "payload": command["payload"],
           "phase": "requested", "retry_spent": 0})
    return True


def cancel_request(command_id):
    state = read_state()
    if state and state.get("command_id") == str(command_id):
        state["phase"] = "finished"
        _save(state)


class RetryBudget:
    def __init__(self, state, clock=time.monotonic, sleep=time.sleep):
        self.state, self.clock, self.sleep = state, clock, sleep

    def call(self, operation):
        while True:
            remaining = RETRY_BUDGET_SECONDS - self.state.get("retry_spent", 0)
            if remaining <= 0:
                raise TimeoutError("Backup upload retry budget exhausted (30 seconds)")
            started = self.clock()
            try:
                return operation(min(REQUEST_TIMEOUT_SECONDS, remaining))
            except (DeviceApiError, OSError) as error:
                spent = max(0, self.clock() - started)
                self.state["retry_spent"] = self.state.get("retry_spent", 0) + spent
                _save(self.state)
                cause = error.__cause__
                if isinstance(cause, HTTPError) and cause.code not in (408, 429, 500, 502, 503, 504):
                    raise
                remaining = RETRY_BUDGET_SECONDS - self.state["retry_spent"]
                if remaining <= 0:
                    raise TimeoutError("Backup upload retry budget exhausted (30 seconds)") from error
                delay = min(1, remaining)
                self.sleep(delay)
                self.state["retry_spent"] += delay
                _save(self.state)


def _snapshot(state):
    if "files" in state:
        return
    folder = _snapshot_folder(state["command_id"])
    folder.mkdir(parents=True, exist_ok=True)
    files, missing = [], []
    for name in requested_names(state["payload"]):
        source_path = Path(LOGS_BACKUP_DIR) / name
        if not source_path.exists():
            missing.append(name)
            continue
        if source_path.is_symlink() or source_path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("Backup file is a symlink or exceeds 512 MiB")
        checksum = hashlib.sha256()
        size = 0
        temporary = folder / (name + ".tmp")
        with source_path.open("rb") as source, temporary.open("wb") as target:
            for chunk in iter(lambda: source.read(CHUNK_BYTES), b""):
                if shutil.disk_usage(folder).free - len(chunk) < 32 * 1024 * 1024:
                    raise OSError("Insufficient space for backup snapshots")
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise ValueError("Backup file exceeds 512 MiB")
                checksum.update(chunk)
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, folder / name)
        files.append({"name": name, "size": size, "sha256": checksum.hexdigest()})
    state.update(files=files, missing=missing)
    _save(state)


def _remove_snapshots(state):
    folder = _snapshot_folder(state["command_id"])
    if folder.exists():
        for name in requested_names(state["payload"]):
            for suffix in ("", ".tmp"):
                (folder / (name + suffix)).unlink(missing_ok=True)
        try:
            folder.rmdir()
        except OSError:
            pass


def execute(state, notify=lambda _message: None):
    """Return whether the completion marker was durably stored (safe to relaunch)."""
    import remoteCommandProcess

    budget = RetryBudget(state)
    path = token = None
    result = {"status": "failed", "message": "Upload de backups interrompido."}
    try:
        path = f"/backup-uploads/{rwSystemId.readSystemId()}/{state['command_id']}"
        token = rwServerPairingSettings.read_pairing_token()
        state["phase"] = "uploading"
        _save(state)
        _snapshot(state)
        session = budget.call(lambda timeout: post_json(path + "/start", {
            "files": state["files"], "missing": state["missing"],
        }, token, timeout=timeout))
        folder = _snapshot_folder(state["command_id"])
        finished = session.get("finished")
        for index, item in enumerate([] if finished else state["files"], 1):
            name, size = item["name"], item["size"]
            offset = session["offsets"][name]
            if not isinstance(offset, int) or not 0 <= offset <= size:
                raise ValueError("Invalid server upload offset")
            notify(f"Arquivo {index}/{len(state['files'])}: {name}")
            with (folder / name).open("rb") as source:
                source.seek(offset)
                while offset < size:
                    data = source.read(min(CHUNK_BYTES, size - offset))
                    if not data:
                        raise ValueError("Local backup snapshot is incomplete")
                    response = budget.call(lambda timeout: post_bytes(
                        f"{path}/files/{name}/chunk?offset={offset}", data, token, timeout=timeout,
                    ))
                    next_offset = response["offset"]
                    if next_offset != offset + len(data):
                        raise ValueError("Unexpected server acknowledgement")
                    offset = next_offset
            budget.call(lambda timeout: post_json(f"{path}/files/{name}/complete", {}, token, timeout=timeout))
        result = finished or budget.call(lambda timeout: post_json(path + "/finish", {"failed": False}, token, timeout=timeout))
    except Exception as error:
        result = {"status": "failed", "message": ("Upload de backups falhou: " + str(error))[:500]}
        # If connectivity is gone, server expiry handles fragments without exceeding the budget.
        if path and token and state.get("retry_spent", 0) < RETRY_BUDGET_SECONDS:
            try:
                outcome = budget.call(lambda timeout: post_json(
                    path + "/finish", {"failed": True, "reason": str(error)[:200]}, token, timeout=timeout,
                ))
                result["message"] = (outcome["message"] + " " + result["message"])[:500]
            except Exception:
                pass
    finally:
        # Release generated snapshot space before persisting the final outcome.
        try:
            _remove_snapshots(state)
        except (OSError, ValueError):
            pass
        try:
            remoteCommandProcess._store_result({"command_id": state["command_id"], **result})
        except OSError:
            pass
        state["phase"] = "finished"
        saved = False
        try:
            _save(state)
            saved = True
        except OSError:
            pass
    return saved


def run_if_requested():
    try:
        state = read_state()
    except (OSError, ValueError):
        return False
    if not state or state.get("phase") == "finished":
        return False
    import tkinter as tk

    root = tk.Tk()
    root.attributes("-fullscreen", True)
    root.configure(background="#efefef")
    root.protocol("WM_DELETE_WINDOW", lambda: None)
    tk.Label(root, text="Manuten\u00e7\u00e3o remota em andamento.\nAguarde.",
             font=("Ubuntu", 22, "bold"), wraplength=300, background="#efefef").pack(expand=True)
    progress = tk.Label(root, font=("Ubuntu", 10), wraplength=300, background="#efefef")
    progress.pack(pady=20)
    messages = queue.Queue()
    result = {"restart": False}

    def worker():
        try:
            result["restart"] = execute(state, messages.put)
        finally:
            messages.put(None)

    def poll():
        while not messages.empty():
            message = messages.get_nowait()
            if message is None:
                root.destroy()
                return
            progress.configure(text=message)
        root.after(100, poll)

    thread = threading.Thread(target=worker, name="backup-maintenance", daemon=True)
    thread.start()
    root.after(100, poll)
    root.mainloop()
    thread.join()
    return result["restart"]
