"""Transmit queued Pi records after a safe, paired heartbeat."""

import localRecordQueue
import pixDeliveryConfirmation
import rwServerPairingSettings
import rwSystemId
import shared_resource
import storageHealth
import uuid
from app_paths import PENDING_EVENTS_FILE, PENDING_TRANSACTIONS_FILE
from server_api_client import post_json


BATCH_SIZE = 50


def prepare_queues():
    for path, fields in (
        (PENDING_TRANSACTIONS_FILE, localRecordQueue.TRANSACTION_FIELDS),
        (PENDING_EVENTS_FILE, localRecordQueue.EVENT_FIELDS),
    ):
        try:
            localRecordQueue.read_batch(path, fields, limit=1)
        except Exception as error:
            storageHealth.note_failure("startup.queue_check", path, error)
    try:
        pixDeliveryConfirmation.read_pending()
    except Exception as error:
        storageHealth.note_failure("startup.queue_check", pixDeliveryConfirmation.PENDING_PIX_DELIVERIES_FILE, error)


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
):
    if not records or _customer_interaction_blocks(
        allow_during_customer_interaction
    ):
        return 0

    response = post_json(
        endpoint,
        {
            "sistema_pag_id": rwSystemId.readSystemId(),
            "records": records,
        },
        rwServerPairingSettings.read_pairing_token(),
        timeout=15,
    )
    accepted = {str(uuid.UUID(str(value))) for value in response.get("accepted_ids", [])}
    if any(str(uuid.UUID(str(record[id_field]))) not in accepted for record in records):
        storageHealth.note_failure("records.acknowledgement", file_path, RuntimeError("Incomplete server acknowledgement"))
    return localRecordQueue.acknowledge_records(
        file_path,
        fieldnames,
        id_field,
        response.get("accepted_ids", []),
    )


def transmit_pending_records(
    allow_during_customer_interaction=False,
    include_pix=True,
):
    """Send one bounded batch of each record type without affecting heartbeat state."""
    if _customer_interaction_blocks(allow_during_customer_interaction):
        return False

    successful = True
    if include_pix:
        try:
            pixDeliveryConfirmation.transmit_pending()
        except Exception as error:
            successful = False
            storageHealth.note_failure("pix.queue_upload", pixDeliveryConfirmation.PENDING_PIX_DELIVERIES_FILE, error)
    for endpoint, path, fields, id_field in (
        ("/transactions/batch", PENDING_TRANSACTIONS_FILE, localRecordQueue.TRANSACTION_FIELDS, "record_id"),
        ("/events/batch", PENDING_EVENTS_FILE, localRecordQueue.EVENT_FIELDS, "event_id"),
    ):
        if _customer_interaction_blocks(allow_during_customer_interaction):
            break
        try:
            records = localRecordQueue.read_batch(path, fields, BATCH_SIZE)
            _send_batch(endpoint, records, id_field, path, fields, allow_during_customer_interaction)
        except Exception as error:
            successful = False
            storageHealth.note_failure("records.upload", path, error)
    if not allow_during_customer_interaction:
        storageHealth.transmit_pending()
    return successful
