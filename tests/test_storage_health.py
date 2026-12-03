import csv
import glob
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import localRecordQueue as queue
import queueStorage as storage
import recordTransmissionProcess as transmission
import rwSystemId
import rwSystemVersion
import rwServerPairingSettings
import server_api_client
import shared_resource
import storageHealth as health


class StorageHealthTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.recovery = os.path.join(self.folder, "recovery")
        self.alerts = os.path.join(self.folder, "alerts")
        for module, attribute, value in (
            (storage, "QUEUE_RECOVERY_DIR", self.recovery),
            (health, "QUEUE_RECOVERY_DIR", self.recovery),
            (health, "STORAGE_ALERTS_DIR", self.alerts),
        ):
            self.stack.enter_context(patch.object(module, attribute, value))
        self.stack.enter_context(patch.object(rwSystemId, "readSystemId", return_value="605204c2-914b-4770-96da-93afe7475524"))
        self.stack.enter_context(patch.object(rwSystemVersion, "readVersion", return_value="test"))
        self.stack.enter_context(patch.object(rwServerPairingSettings, "read_pairing_token", return_value="token"))
        self.clock = self.stack.enter_context(patch.object(health.time, "time", return_value=10000))
        self.post = self.stack.enter_context(patch.object(server_api_client, "post_json", side_effect=self.accept))
        storage._checked.clear()
        health._last_notes.clear()
        health._memory_notices.clear()
        health._last_attempts.clear()
        shared_resource.customer_interaction_active.clear()
        self.addCleanup(health._memory_notices.clear)
        self.addCleanup(health._last_notes.clear)
        self.addCleanup(health._last_attempts.clear)
        self.addCleanup(shared_resource.customer_interaction_active.clear)

    @staticmethod
    def accept(_endpoint, payload, _token, timeout):
        return {"accepted_ids": [record["event_id"] for record in payload["records"]]}

    def test_quarantine_notice_is_sent_once_and_survives_restart(self):
        path = os.path.join(self.folder, "pending_transactions.csv")
        with open(path, "wb") as target:
            target.write((",".join(queue.TRANSACTION_FIELDS) + "\r\n").encode() + b"\x00\r\n")
        self.assertEqual(queue.read_batch(path, queue.TRANSACTION_FIELDS), [])
        health.transmit_pending()
        self.post.assert_called_once()
        endpoint, payload, _token = self.post.call_args.args
        record = payload["records"][0]
        self.assertEqual(endpoint, "/events/batch")
        self.assertEqual(record["error_code"], "storage.queue_quarantined")
        self.assertIn("trechos=1, bytes=3", record["short_message"])
        self.assertIn("log_files/recovery/", record["short_message"])
        self.assertLessEqual(len(record["short_message"]), 500)
        health._last_notes.clear()
        storage._checked.clear()
        self.clock.return_value += 7200
        queue.read_batch(path, queue.TRANSACTION_FIELDS)
        health.transmit_pending()
        self.post.assert_called_once()

    def test_offline_notice_retries_later_with_same_identity(self):
        health.note_failure("queue.write", "transactions.csv", PermissionError(13, "secret"))
        self.post.side_effect = TimeoutError("offline")
        health.transmit_pending()
        first_id = self.post.call_args.args[1]["records"][0]["event_id"]
        health._last_notes.clear()
        health.transmit_pending()
        self.post.assert_called_once()
        self.clock.return_value += 901
        self.post.side_effect = self.accept
        health.transmit_pending()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.post.call_args.args[1]["records"][0]["event_id"], first_id)
        self.assertNotIn("secret", self.post.call_args.args[1]["records"][0]["short_message"])

    def test_active_sale_defers_notice_and_does_not_consume_attempt(self):
        health.note_failure("queue.write", "transactions.csv", OSError())
        shared_resource.customer_interaction_active.set()
        health.transmit_pending()
        self.post.assert_not_called()
        shared_resource.customer_interaction_active.clear()
        health.transmit_pending()
        self.post.assert_called_once()

    def test_read_only_storage_can_still_send_in_memory_notice(self):
        with patch.object(storage, "write_json", side_effect=PermissionError(13, "denied")):
            health.note_failure("queue.write", "transactions.csv", PermissionError(13, "denied"))
            health.transmit_pending()
        self.post.assert_called_once()
        self.assertEqual(health._memory_notices, {})

    def test_existing_notice_is_sent_even_if_attempt_metadata_cannot_be_written(self):
        health.note_failure("queue.write", "transactions.csv", OSError())
        with patch.object(storage, "write_json", side_effect=PermissionError(13, "denied")):
            health.transmit_pending()
            health.transmit_pending()
        self.post.assert_called_once()

    def test_card_upload_continues_when_pix_processing_fails(self):
        path = os.path.join(self.folder, "transactions.csv")
        record_id = queue.record_transaction(2, "Voucher", "concluida", path)
        with patch.object(transmission, "PENDING_TRANSACTIONS_FILE", path), patch.object(
            transmission, "PENDING_EVENTS_FILE", os.path.join(self.folder, "events.csv"),
        ), patch.object(transmission.pixDeliveryConfirmation, "transmit_pending", side_effect=ValueError("bad file")), patch.object(
            transmission, "post_json", return_value={"accepted_ids": [record_id]},
        ) as normal_upload:
            self.assertFalse(transmission.transmit_pending_records())
        normal_upload.assert_called_once()
        self.assertEqual(normal_upload.call_args.args[0], "/transactions/batch")
        self.assertEqual(queue.read_batch(path, queue.TRANSACTION_FIELDS), [])
        self.post.assert_called_once()

    def test_repeated_failures_do_not_generate_a_notice_per_sale(self):
        for _ in range(100):
            health.note_failure("queue.write", "transactions.csv", PermissionError(13, "denied"))
        self.assertEqual(len(glob.glob(os.path.join(self.alerts, "*.json"))), 1)
        health.transmit_pending()
        self.post.assert_called_once()
        self.assertEqual(len(self.post.call_args.args[1]["records"]), 1)


if __name__ == "__main__":
    unittest.main()
