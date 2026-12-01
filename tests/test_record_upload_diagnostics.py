import csv
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import recordUploadDiagnostics as diagnostics
import recordTransmissionProcess
import shared_resource
from server_api_client import DeviceApiError


class RecordUploadDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.state_file = os.path.join(self.directory, "diagnostic_state.json")
        self.transactions = os.path.join(self.directory, "pending_transactions.csv")
        self.events = os.path.join(self.directory, "pending_events.csv")
        self.pix = os.path.join(self.directory, "pending_pix_deliveries.csv")
        self.stack.enter_context(patch.object(diagnostics, "RECORD_UPLOAD_DIAGNOSTICS_FILE", self.state_file))
        self.stack.enter_context(patch.object(diagnostics, "LOGS_DIR", self.directory))
        self.stack.enter_context(patch.object(diagnostics.pixDeliveryConfirmation, "PENDING_PIX_DELIVERIES_FILE", self.pix))
        self.stack.enter_context(patch.object(diagnostics.rwSystemId, "readSystemId", return_value="605204c2-914b-4770-96da-93afe7475524"))
        self.stack.enter_context(patch.object(diagnostics.rwSystemVersion, "readVersion", return_value="diagnostic-test"))
        self.stack.enter_context(patch.object(diagnostics.rwServerPairingSettings, "read_pairing_token", return_value="secret-token"))
        self.clock = self.stack.enter_context(patch.object(diagnostics.time, "time", return_value=10000))
        self.post = self.stack.enter_context(patch.object(diagnostics, "post_json", side_effect=self.accept))
        diagnostics._memory_state.clear()
        shared_resource.customer_interaction_active.clear()
        self.addCleanup(diagnostics._memory_state.clear)
        self.addCleanup(shared_resource.customer_interaction_active.clear)

    @staticmethod
    def accept(_endpoint, payload, _token, timeout):
        return {"accepted_ids": [payload["records"][0]["event_id"]]}

    def report(self, progress=None, error=None):
        diagnostics.report(progress or {"stage": "complete"}, error, self.transactions, self.events)

    def test_initial_snapshot_is_direct_bounded_and_only_sent_once(self):
        self.report()
        endpoint, payload, _token = self.post.call_args.args
        record = payload["records"][0]
        self.assertEqual(endpoint, "/events/batch")
        self.assertEqual(record["error_code"], "record_upload.snapshot")
        self.assertIn("tx:missing", record["short_message"])
        self.assertIn("pix:missing", record["short_message"])
        self.assertIn("events:missing", record["short_message"])
        self.assertIn("free_MB=", record["short_message"])
        self.assertLessEqual(len(record["short_message"]), 500)
        self.assertEqual(self.post.call_args.kwargs["timeout"], 3)
        self.assertFalse(os.path.exists(self.transactions))
        diagnostics._memory_state.clear()
        self.clock.return_value += 7200
        self.report()
        self.post.assert_called_once()

    def test_corrupted_queue_is_preserved_and_reported_outside_that_queue(self):
        contents = b"wrong,header\nbroken,data\n"
        with open(self.transactions, "wb") as queue:
            queue.write(contents)
        self.report({"stage": "transactions.read"}, ValueError("Unexpected pending CSV header"))
        record = self.post.call_args.args[1]["records"][0]
        self.assertEqual(record["error_code"], "record_upload.failure")
        self.assertIn("header=unexpected", record["short_message"])
        self.assertIn("stage=transactions.read", record["short_message"])
        with open(self.transactions, "rb") as queue:
            self.assertEqual(queue.read(), contents)

    def test_real_uploader_reports_corrupted_header_via_independent_request(self):
        with open(self.transactions, "w", encoding="utf-8") as queue:
            queue.write("wrong,header\nbroken,data\n")
        with patch.object(recordTransmissionProcess, "PENDING_TRANSACTIONS_FILE", self.transactions), patch.object(
            recordTransmissionProcess, "PENDING_EVENTS_FILE", self.events,
        ), patch.object(recordTransmissionProcess, "post_json") as normal_upload:
            result = recordTransmissionProcess.transmit_pending_records(include_pix=False)
        self.assertFalse(result)
        normal_upload.assert_not_called()
        self.post.assert_called_once()
        message = self.post.call_args.args[1]["records"][0]["short_message"]
        self.assertIn("Unexpected pending CSV header", message)
        self.assertIn("header=unexpected", message)

    def test_failure_is_throttled_across_restarts_then_repeated_hourly(self):
        progress = {"stage": "pix.confirmations"}
        error = ValueError("Unexpected Pix delivery CSV header")
        self.report(progress, error)
        diagnostics._memory_state.clear()
        self.clock.return_value += 901
        self.report(progress, error)
        self.post.assert_called_once()
        self.clock.return_value += 2700
        self.report(progress, error)
        self.assertEqual(self.post.call_count, 2)

    def test_failed_reporting_is_throttled_and_does_not_create_queue_entries(self):
        self.post.side_effect = TimeoutError("sensitive response text")
        self.report()
        diagnostics._memory_state.clear()
        self.clock.return_value += 60
        self.report()
        self.post.assert_called_once()
        self.assertFalse(os.path.exists(self.events))

    def test_empty_queues_do_not_claim_recovery(self):
        self.report({"stage": "transactions.read"}, ValueError("Unexpected pending CSV header"))
        self.clock.return_value += 901
        self.report({"stage": "complete", "transactions_removed": 0})
        self.post.assert_called_once()
        self.report({"stage": "complete", "transactions_removed": 2})
        self.assertEqual(self.post.call_args.args[1]["records"][0]["error_code"], "record_upload.recovery")

    def test_active_sale_prevents_all_diagnostic_work(self):
        shared_resource.customer_interaction_active.set()
        with patch.object(diagnostics, "_snapshot") as snapshot:
            self.report()
        self.post.assert_not_called()
        snapshot.assert_not_called()
        self.assertFalse(os.path.exists(self.state_file))

    def test_validation_diagnostics_exclude_input_values_and_credentials(self):
        detail = {"detail": [{
            "loc": ["body", "records", 0, "status"],
            "type": "literal_error", "input": "private-card-data",
        }]}
        error = DeviceApiError("HTTP 422: " + json.dumps(detail))
        error.__cause__ = HTTPError("https://example.test", 422, "secret-token", {}, None)
        self.report({"stage": "transactions.upload"}, error)
        message = self.post.call_args.args[1]["records"][0]["short_message"]
        self.assertIn("HTTP 422 field=body.records.0.status type=literal_error", message)
        self.assertNotIn("private-card-data", message)
        self.assertNotIn("secret-token", message)

    def test_unwritable_state_uses_memory_throttle_and_still_reports(self):
        with patch.object(diagnostics.os, "replace", side_effect=PermissionError(13, "denied")):
            self.report()
            self.clock.return_value += 60
            self.report()
        self.post.assert_called_once()
        message = self.post.call_args.args[1]["records"][0]["short_message"]
        self.assertIn("diagnostic_state_write_failed", message)

    def test_snapshot_reads_only_the_next_batch_and_never_transaction_values(self):
        fields = diagnostics.localRecordQueue.TRANSACTION_FIELDS
        with open(self.transactions, "w", encoding="utf-8", newline="") as queue:
            writer = csv.DictWriter(queue, fieldnames=fields)
            writer.writeheader()
            for index in range(60):
                writer.writerow({
                    "record_id": "private-record-id",
                    "datetime": "2026-10-21T20:25:00-03:00",
                    "moderninha_message": "private-payment-message",
                })
        summary = diagnostics._queue_snapshot("tx", self.transactions, (fields,), 50)
        self.assertIn("next=50,bad=0,first=2026-10-21T20:25:00-03:00", summary)
        self.assertNotIn("private", summary)

    def test_long_exception_report_still_respects_message_limit(self):
        error = DeviceApiError("HTTP 422: " + json.dumps({"detail": [
            {"loc": ["body", "records", 0, "x" * 100], "type": "y" * 100},
            {"loc": ["body", "records", 1, "z" * 100], "type": "y" * 100},
        ]}))
        error.__cause__ = HTTPError("https://example.test", 422, "invalid", {}, None)
        self.report({"stage": "transactions.upload", "transactions_submitted": 50}, error)
        message = self.post.call_args.args[1]["records"][0]["short_message"]
        self.assertLessEqual(len(message), 500)
        self.assertTrue(message.startswith("stage=transactions.upload; HTTP 422"))


if __name__ == "__main__":
    unittest.main()
