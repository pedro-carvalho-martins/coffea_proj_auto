"""Transmit queued Pi records after a safe, paired heartbeat."""

import localRecordQueue
import pixDeliveryConfirmation
import recordUploadDiagnostics
import rwServerPairingSettings
import rwSystemId
import shared_resource
from app_paths import PENDING_EVENTS_FILE, PENDING_TRANSACTIONS_FILE
from server_api_client import post_json


BATCH_SIZE = 50


def _customer_interaction_blocks(allow_during_customer_interaction):
    return (
        shared_resource.customer_interaction_active.is_set()
        and not allow_during_customer_interaction
    )


def _send_batch(
    endpoint,
    records,
    id_field,
    file_path,
    fieldnames,
    allow_during_customer_interaction=False,
    progress=None,
    label="transactions",
):
    if not records or _customer_interaction_blocks(
        allow_during_customer_interaction
    ):
        return 0

    if progress is not None:
        progress["stage"] = label + ".upload"
        progress[label + "_submitted"] = len(records)
        if label == "transactions":
            progress["transactions_first"] = records[0].get("datetime")
    response = post_json(
        endpoint,
        {
            "sistema_pag_id": rwSystemId.readSystemId(),
            "records": records,
        },
        rwServerPairingSettings.read_pairing_token(),
        timeout=15,
    )
    if progress is not None:
        accepted = {str(value) for value in response.get("accepted_ids", [])}
        progress[label + "_accepted"] = sum(
            str(record[id_field]) in accepted for record in records
        )
        if progress[label + "_accepted"] < len(records):
            progress.setdefault("warning", "Server did not acknowledge the complete batch")
            progress.setdefault("warning_stage", label + ".upload")
        progress["stage"] = label + ".acknowledge"
    removed = localRecordQueue.acknowledge_records(
        file_path,
        fieldnames,
        id_field,
        response.get("accepted_ids", []),
    )
    if progress is not None:
        progress[label + "_removed"] = removed
        if removed < progress[label + "_accepted"]:
            progress.setdefault("warning", "Acknowledged records were not all removed locally")
            progress.setdefault("warning_stage", label + ".acknowledge")
    return removed


def transmit_pending_records(
    allow_during_customer_interaction=False,
    include_pix=True,
):
    """Send one bounded batch of each record type without affecting heartbeat state."""
    if _customer_interaction_blocks(allow_during_customer_interaction):
        return False

    progress = {"stage": "pix.confirmations"}
    failure = None
    try:
        if include_pix:
            progress["pix_confirmed"] = pixDeliveryConfirmation.transmit_pending()

        if _customer_interaction_blocks(allow_during_customer_interaction):
            return True

        progress["stage"] = "transactions.read"
        transactions = localRecordQueue.read_batch(
            PENDING_TRANSACTIONS_FILE,
            localRecordQueue.TRANSACTION_FIELDS,
            BATCH_SIZE,
        )
        _send_batch(
            "/transactions/batch",
            transactions,
            "record_id",
            PENDING_TRANSACTIONS_FILE,
            localRecordQueue.TRANSACTION_FIELDS,
            allow_during_customer_interaction,
            progress,
            "transactions",
        )

        if _customer_interaction_blocks(allow_during_customer_interaction):
            return True

        progress["stage"] = "events.read"
        events = localRecordQueue.read_batch(
            PENDING_EVENTS_FILE,
            localRecordQueue.EVENT_FIELDS,
            BATCH_SIZE,
        )
        _send_batch(
            "/events/batch",
            events,
            "event_id",
            PENDING_EVENTS_FILE,
            localRecordQueue.EVENT_FIELDS,
            allow_during_customer_interaction,
            progress,
            "events",
        )
        progress["stage"] = "complete"
        return True
    except Exception as error:
        failure = error
        return False
    finally:
        # Recovery uploads inside a customer flow retain their existing timing.
        if not allow_during_customer_interaction:
            recordUploadDiagnostics.report(
                progress, failure, PENDING_TRANSACTIONS_FILE, PENDING_EVENTS_FILE,
            )
