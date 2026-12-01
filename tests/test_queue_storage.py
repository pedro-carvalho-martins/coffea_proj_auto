import csv
import glob
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import localRecordQueue as queue
import pixDeliveryConfirmation as pix
import queueStorage as storage
import storageHealth as health


def encoded_rows(fields, rows, header=True):
    text = io.StringIO(newline="")
    writer = csv.DictWriter(text, fieldnames=fields)
    if header:
        writer.writeheader()
    writer.writerows(rows)
    return text.getvalue().encode("utf-8")


class QueueStorageTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.path = os.path.join(self.folder, "transactions.csv")
        self.recovery = os.path.join(self.folder, "recovery")
        self.stack.enter_context(patch.object(storage, "QUEUE_RECOVERY_DIR", self.recovery))
        self.stack.enter_context(patch.object(health, "STORAGE_ALERTS_DIR", os.path.join(self.folder, "alerts")))
        storage._checked.clear()

    def row(self, status="pendente"):
        row = dict.fromkeys(queue.TRANSACTION_FIELDS, "")
        row.update(record_id=str(uuid.uuid4()), datetime="2026-10-21T20:25:00-03:00",
                   valor_centavos="150", metodo_pag="Voucher", status=status)
        return row

    def write(self, data):
        with open(self.path, "wb") as target:
            target.write(data)

    def read(self):
        return queue.read_batch(self.path, queue.TRANSACTION_FIELDS)

    def manifest(self):
        paths = glob.glob(os.path.join(self.recovery, "*", "recovery_summary.json"))
        self.assertEqual(len(paths), 1)
        with open(paths[0], encoding="utf-8") as source:
            return paths[0], json.load(source)

    def test_nul_records_are_quarantined_without_changing_valid_statuses_or_ids(self):
        first, second = self.row(), self.row("concluida")
        header = encoded_rows(queue.TRANSACTION_FIELDS, [])
        damaged = b"\x00" * 229 + b"\r\n"
        original = header + damaged + encoded_rows(queue.TRANSACTION_FIELDS, [first, second], False)
        self.write(original)
        self.assertEqual(self.read(), [first, second])
        manifest_path, summary = self.manifest()
        self.assertEqual(summary["retained_records"], 2)
        self.assertEqual(summary["quarantined_bytes"], len(damaged))
        self.assertTrue(summary["applied"])
        folder = os.path.dirname(manifest_path)
        with open(os.path.join(folder, "transactions.original.csv"), "rb") as source:
            self.assertEqual(source.read(), original)
        with open(os.path.join(folder, "transactions.quarantine.bin"), "rb") as source:
            self.assertEqual(source.read(), damaged)
        storage._checked.clear()
        self.assertEqual(self.read(), [first, second])
        self.manifest()

    def test_invalid_money_is_quarantined_and_never_guessed(self):
        invalid, valid = self.row(), self.row()
        invalid["valor_centavos"] = "1\x0050"
        self.write(encoded_rows(queue.TRANSACTION_FIELDS, [invalid, valid]))
        self.assertEqual(self.read(), [valid])
        self.assertEqual(self.manifest()[1]["quarantined_sections"], 1)

    def test_unclosed_quote_keeps_entire_ambiguous_tail(self):
        first, later = self.row(), self.row()
        tail = b'"unfinished\r\n' + encoded_rows(queue.TRANSACTION_FIELDS, [later], False)
        self.write(encoded_rows(queue.TRANSACTION_FIELDS, [first]) + tail)
        self.assertEqual(self.read(), [first])
        self.assertEqual(self.manifest()[1]["quarantined_bytes"], len(tail))

    def test_valid_multiline_quoted_record_is_preserved(self):
        row = self.row()
        row["moderninha_message"] = "line one\nline two"
        self.write(encoded_rows(queue.TRANSACTION_FIELDS, [row]))
        self.assertEqual(self.read(), [row])
        self.assertFalse(os.path.exists(self.recovery))

    def test_invalid_uuid_and_truncated_record_do_not_block_later_valid_record(self):
        bad, valid = self.row(), self.row()
        bad["record_id"] = "not-a-uuid"
        self.write(encoded_rows(queue.TRANSACTION_FIELDS, [bad, valid]) + b"truncated,row\r\n")
        self.assertEqual(self.read(), [valid])
        self.assertEqual(self.manifest()[1]["quarantined_sections"], 2)

    def test_untrusted_header_is_preserved_and_clean_queue_can_accept_new_sales(self):
        original = b"wrong,header\r\nunknown,sale\r\n"
        self.write(original)
        self.assertEqual(self.read(), [])
        record_id = queue.record_transaction(2, "Voucher", "pendente", self.path)
        self.assertEqual(self.read()[0]["record_id"], record_id)
        self.assertEqual(self.manifest()[1]["quarantined_bytes"], len(original))

    def test_failed_original_verification_leaves_active_queue_untouched(self):
        original = encoded_rows(queue.TRANSACTION_FIELDS, []) + b"\x00\r\n"
        self.write(original)
        real_digest = storage.digest
        def incorrect_digest(path):
            return "wrong" if path.endswith(".original.csv.tmp") else real_digest(path)
        with patch.object(storage, "digest", side_effect=incorrect_digest):
            with self.assertRaises(OSError):
                self.read()
        with open(self.path, "rb") as source:
            self.assertEqual(source.read(), original)

    def test_failure_after_replacement_is_resumed_before_new_append(self):
        valid = self.row()
        self.write(encoded_rows(queue.TRANSACTION_FIELDS, [valid]) + b"\x00\r\n")
        real_write = storage.write_json
        def interrupt(path, value):
            if value.get("applied"):
                raise OSError("simulated interruption")
            real_write(path, value)
        with patch.object(storage, "write_json", side_effect=interrupt):
            with self.assertRaises(OSError):
                self.read()
        self.assertFalse(self.manifest()[1]["applied"])
        storage._checked.clear()
        queue.record_transaction(3, "Voucher", "pendente", self.path)
        self.assertTrue(self.manifest()[1]["applied"])
        self.assertEqual(len(self.read()), 2)

    def test_appends_use_cache_and_sync_without_rescanning_healthy_queue(self):
        queue.record_transaction(2, "Voucher", "pendente", self.path)
        with patch.object(storage, "_records", side_effect=AssertionError("unexpected full scan")), patch.object(storage.os, "fsync") as sync:
            queue.record_transaction(3, "Voucher", "pendente", self.path)
        self.assertTrue(sync.called)

    def test_existing_record_can_be_completed_after_runtime_corruption(self):
        first = queue.record_transaction(2, "Voucher", "pendente", self.path)
        with open(self.path, "ab") as target:
            target.write(b"\x00\r\n")
        self.assertTrue(queue.update_transaction(first, "concluida", self.path))
        self.assertEqual(self.read()[0]["record_id"], first)
        self.assertEqual(self.read()[0]["status"], "concluida")

    def test_server_acknowledgement_handles_equivalent_uuid_spelling(self):
        row = self.row()
        row["record_id"] = row["record_id"].upper()
        self.write(encoded_rows(queue.TRANSACTION_FIELDS, [row]))
        removed = queue.acknowledge_records(self.path, queue.TRANSACTION_FIELDS, "record_id", [row["record_id"].lower()])
        self.assertEqual(removed, 1)
        self.assertEqual(self.read(), [])

    def test_append_adds_separator_to_valid_final_record_without_newline(self):
        first = self.row()
        self.write(encoded_rows(queue.TRANSACTION_FIELDS, [first]).rstrip(b"\r\n"))
        queue.record_transaction(3, "Voucher", "pendente", self.path)
        self.assertEqual(len(self.read()), 2)
        self.assertFalse(os.path.exists(self.recovery))

    def test_pix_confirmation_corruption_is_isolated_without_inventing_delivery(self):
        valid = {"txid": "existing-txid", "outcome": "incerta", "pulsos_esperados": "6",
                 "pulsos_concluidos": "3", "pulsos_retentados": "0", "erro_entrega": "",
                 "datetime": "2026-10-21T20:25:00-03:00"}
        self.write(encoded_rows(pix.DELIVERY_FIELDS, []) + b"\x00\r\n" + encoded_rows(pix.DELIVERY_FIELDS, [valid], False))
        self.assertEqual(pix.read_pending(self.path), [valid])

    def test_event_queue_uses_same_recovery_and_preserves_event_identity(self):
        event = {"event_id": str(uuid.uuid4()), "datetime": "2026-10-21T20:25:00-03:00",
                 "component": "payment", "error_code": "test.error", "short_message": "original detail",
                 "version": "1.7.4"}
        self.write(encoded_rows(queue.EVENT_FIELDS, []) + b"\x00\r\n" + encoded_rows(queue.EVENT_FIELDS, [event], False))
        self.assertEqual(queue.read_batch(self.path, queue.EVENT_FIELDS), [event])
        self.assertEqual(self.manifest()[1]["retained_records"], 1)

    def test_unavailable_backup_directory_prevents_any_replacement(self):
        original = encoded_rows(queue.TRANSACTION_FIELDS, []) + b"\x00\r\n"
        self.write(original)
        with patch.object(storage.os, "makedirs", side_effect=PermissionError(13, "denied")):
            with self.assertRaises(PermissionError):
                self.read()
        with open(self.path, "rb") as source:
            self.assertEqual(source.read(), original)


if __name__ == "__main__":
    unittest.main()
