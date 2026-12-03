import ast
import importlib.util
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import backupUploadProcess as upload
import remoteCommandProcess
from server_api_client import DeviceApiError


class BackupUploadProcessTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.backups = self.folder / "backups"
        self.backups.mkdir()
        self.snapshots = self.folder / "snapshots"
        self.stack.enter_context(patch.object(upload, "BACKUP_UPLOAD_STATE_FILE", str(self.folder / "state.json")))
        self.stack.enter_context(patch.object(upload, "BACKUP_UPLOAD_SNAPSHOT_DIR", str(self.snapshots)))
        self.stack.enter_context(patch.object(upload, "LOGS_BACKUP_DIR", str(self.backups)))
        self.stack.enter_context(patch.object(upload.rwSystemId, "readSystemId", return_value=str(uuid4())))
        self.stack.enter_context(patch.object(upload.rwServerPairingSettings, "read_pairing_token", return_value="token"))
        self.result = self.stack.enter_context(patch.object(remoteCommandProcess, "_store_result"))
        server_path = Path(__file__).resolve().parents[3] / "coffea_pag_server" / "backup_uploads.py"
        if not server_path.exists():
            self.skipTest("Cross-repository upload tests require the sibling server checkout")
        spec = importlib.util.spec_from_file_location("backup_store_for_pi_test", server_path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"app_paths": SimpleNamespace(DEVICE_BACKUP_UPLOAD_DIR=self.folder / "server")}):
            spec.loader.exec_module(module)
        self.store = module.BackupUploadStore(self.folder / "server")
        self.command = {"command_id": str(uuid4()), "type": "backup_upload",
                        "payload": {"start_week": "2026-W43", "end_week": "2026-W43"}}
        self.name = "backup_full_client_log_Y2026_W43.csv"
        self.data = b"original;csv\r\nNUL\x00preserved\r\n"
        self.stack.enter_context(patch.object(upload, "CHUNK_BYTES", 8))
        self.post = self.stack.enter_context(patch.object(upload, "post_json", side_effect=self.json_request))
        self.binary = self.stack.enter_context(patch.object(upload, "post_bytes", side_effect=self.binary_request))
        self.time = 0
        original_budget = upload.RetryBudget
        self.stack.enter_context(patch.object(upload, "RetryBudget", side_effect=lambda state: original_budget(state, self.now, self.sleep)))

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.time += seconds

    def json_request(self, path, body, token, timeout):
        parts = path.split("/")
        system, command = parts[2:4]
        if parts[-1] == "start":
            return self.store.start(system, command, self.command["payload"], body["files"], body["missing"])
        if parts[-1] == "complete":
            return self.store.complete_file(system, command, parts[-2])
        if parts[-1] == "finish":
            return self.store.finish(system, command, body["failed"], body.get("reason", ""))
        raise AssertionError(path)

    def binary_request(self, path, data, token, timeout):
        base, query = path.split("?")
        parts = base.split("/")
        return self.store.chunk(parts[2], parts[3], parts[5], int(query.split("=")[1]), data)

    def test_exact_backups_reach_server_in_chunks_and_original_is_unchanged(self):
        source = self.backups / self.name
        source.write_bytes(self.data)
        upload.prepare_request(self.command)
        self.assertTrue(upload.execute(upload.read_state()))
        final = self.store.directory(upload.rwSystemId.readSystemId(), self.command["command_id"]) / self.name
        self.assertEqual(final.read_bytes(), self.data)
        self.assertEqual(source.read_bytes(), self.data)
        self.assertGreater(self.binary.call_count, 1)
        self.assertEqual(self.result.call_args.args[0]["status"], "completed")
        self.assertEqual(upload.read_state()["phase"], "finished")
        self.assertFalse(upload.prepare_request(self.command))

    def test_missing_file_finishes_failed_and_returns_to_normal_flow(self):
        upload.prepare_request(self.command)
        self.assertTrue(upload.execute(upload.read_state()))
        self.assertEqual(self.result.call_args.args[0]["status"], "failed")
        self.assertFalse(upload.run_if_requested())
        self.binary.assert_not_called()

    def test_restart_after_server_finished_does_not_repeat_upload(self):
        (self.backups / self.name).write_bytes(self.data)
        upload.prepare_request(self.command)
        self.assertTrue(upload.execute(upload.read_state()))
        state = upload.read_state()
        state["phase"] = "uploading"
        upload._save(state)
        self.binary.reset_mock()
        self.assertTrue(upload.execute(state))
        self.binary.assert_not_called()
        self.assertEqual(self.result.call_args.args[0]["status"], "completed")

    def test_low_local_storage_fails_cleanly_and_preserves_backup(self):
        source = self.backups / self.name
        source.write_bytes(self.data)
        upload.prepare_request(self.command)
        with patch.object(upload.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            self.assertTrue(upload.execute(upload.read_state()))
        self.assertEqual(self.result.call_args.args[0]["status"], "failed")
        self.assertEqual(source.read_bytes(), self.data)
        self.assertEqual(upload.read_state()["phase"], "finished")

    def test_lost_acknowledgement_repeats_same_chunk_without_duplicate_bytes(self):
        (self.backups / self.name).write_bytes(self.data)
        original = self.binary_request
        lost = [False]
        def lose_once(path, data, token, timeout):
            response = original(path, data, token, timeout)
            if not lost[0]:
                lost[0] = True
                raise DeviceApiError("lost acknowledgement")
            return response
        self.binary.side_effect = lose_once
        upload.prepare_request(self.command)
        self.assertTrue(upload.execute(upload.read_state()))
        final = self.store.directory(upload.rwSystemId.readSystemId(), self.command["command_id"]) / self.name
        self.assertEqual(final.read_bytes(), self.data)

    def test_retry_budget_counts_failures_and_waits_but_not_successful_transfer_time(self):
        state = {"retry_spent": 0}
        budget = upload.RetryBudget(state)
        def long_success(timeout):
            self.time += 120
            return "ok"
        self.assertEqual(budget.call(long_success), "ok")
        self.assertEqual(state["retry_spent"], 0)
        timeouts = []
        def failure(timeout):
            timeouts.append(timeout)
            self.time += timeout
            raise TimeoutError("offline")
        with self.assertRaises(TimeoutError):
            budget.call(failure)
        self.assertEqual(timeouts, [15, 14])
        self.assertEqual(state["retry_spent"], 30)

    def test_maintenance_entry_precedes_all_payment_initialization(self):
        tree = ast.parse((Path(upload.__file__).parent / "main.py").read_text())
        self.assertIsInstance(tree.body[0], ast.Import)
        self.assertEqual(tree.body[0].names[0].name, "backupUploadProcess")
        self.assertIsInstance(tree.body[1], ast.If)
        self.assertIn("raise SystemExit(0)", ast.unparse(tree.body[1]))

    def test_command_does_not_reboot_again_after_delivery_is_repeated(self):
        with patch.object(remoteCommandProcess, "_request_reboot") as reboot:
            self.assertTrue(remoteCommandProcess.process_command_if_safe(self.command))
            self.assertTrue(remoteCommandProcess.process_command_if_safe(self.command))
        reboot.assert_called_once()
        self.result.assert_not_called()


if __name__ == "__main__":
    unittest.main()
