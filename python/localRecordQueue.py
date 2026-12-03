"""Small durable CSV queues for records awaiting HTTPS ingestion."""

import threading
import time
import uuid
import queueStorage
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from app_paths import PENDING_EVENTS_FILE, PENDING_TRANSACTIONS_FILE
from shared_resource import file_lock


LEGACY_TRANSACTION_FIELDS = (
    "record_id",
    "datetime",
    "valor_centavos",
    "metodo_pag",
    "status",
)
PRE_DELIVERY_TRANSACTION_FIELDS = LEGACY_TRANSACTION_FIELDS + (
    "datetime_conclusao",
    "identificador_pagamento",
    "cartao_ultimos_quatro",
    "moderninha_reference",
    "host_nsu",
    "card_brand",
    "card_bin",
    "moderninha_return_code",
    "moderninha_message",
)
DELIVERY_TRANSACTION_FIELDS = PRE_DELIVERY_TRANSACTION_FIELDS + (
    "pulsos_esperados",
    "pulsos_concluidos",
    "pulsos_retentados",
    "erro_entrega",
)
TRANSACTION_FIELDS = DELIVERY_TRANSACTION_FIELDS + (
    "modo_comunicacao",
)
EVENT_FIELDS = (
    "event_id",
    "datetime",
    "component",
    "error_code",
    "short_message",
    "version",
)
ERROR_COOLDOWN_SECONDS = 900
EVENT_MESSAGE_MAX_LENGTH = 500

_error_state_lock = threading.Lock()
_last_error_times = {}
_connection_state_lock = threading.Lock()
_connection_offline_since = None
_connection_failed_attempts = 0


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _append_row(file_path, fieldnames, row):
    with file_lock:
        queueStorage.append_locked(file_path, fieldnames, row, _validate_row, _supported_headers(fieldnames))


def _supported_headers(fields):
    if tuple(fields) == TRANSACTION_FIELDS:
        return (LEGACY_TRANSACTION_FIELDS, PRE_DELIVERY_TRANSACTION_FIELDS, DELIVERY_TRANSACTION_FIELDS)
    return ()


def _validate_row(row):
    if any(value is None or "\x00" in str(value) for value in row.values()):
        raise ValueError("Invalid CSV value")
    datetime.fromisoformat(str(row["datetime"]))
    if "event_id" in row:
        uuid.UUID(str(row["event_id"]))
        for field in ("component", "error_code", "version", "short_message"):
            if not row[field] or len(str(row[field])) > (500 if field == "short_message" else 100):
                raise ValueError("Invalid event field")
        return
    uuid.UUID(str(row["record_id"]))
    if int(row["valor_centavos"]) <= 0 or row["metodo_pag"] not in ("D\u00e9bito", "Cr\u00e9dito", "Voucher"):
        raise ValueError("Invalid transaction")
    if row["status"] not in ("pendente", "concluida", "falha", "pago_aguardando_confirmacao_entrega", "pago_entrega_nao_confirmada"):
        raise ValueError("Invalid transaction status")
    if row.get("datetime_conclusao"):
        datetime.fromisoformat(row["datetime_conclusao"])
    if row.get("cartao_ultimos_quatro") and (len(row["cartao_ultimos_quatro"]) != 4 or not row["cartao_ultimos_quatro"].isascii() or not row["cartao_ultimos_quatro"].isdigit()):
        raise ValueError("Invalid card suffix")
    if row.get("modo_comunicacao") not in (None, "", "pulso", "mdb"):
        raise ValueError("Invalid communication mode")
    for field in ("pulsos_esperados", "pulsos_concluidos", "pulsos_retentados"):
        if row.get(field) not in (None, "") and not 0 <= int(row[field]) <= 100000:
            raise ValueError("Invalid pulse count")
    if row.get("moderninha_return_code") not in (None, ""):
        int(row["moderninha_return_code"])
    for field, limit in (
        ("identificador_pagamento", 100), ("moderninha_reference", 50),
        ("host_nsu", 50), ("card_brand", 50), ("card_bin", 20),
        ("moderninha_message", 500), ("erro_entrega", 500),
    ):
        if len(row.get(field, "")) > limit:
            raise ValueError("Transaction field exceeds API limit")


def _value_to_centavos(value):
    try:
        normalized = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid transaction value") from exc
    if normalized < 0:
        raise ValueError("Transaction value cannot be negative")
    return int(normalized * 100)


def record_transaction(value, payment_method, status, file_path=None, record_id=None, **metadata):
    record_id = str(record_id or uuid.uuid4())
    _append_row(
        file_path or PENDING_TRANSACTIONS_FILE,
        TRANSACTION_FIELDS,
        {
            "record_id": record_id,
            "datetime": _now_iso(),
            "valor_centavos": _value_to_centavos(value),
            "metodo_pag": str(payment_method)[:40],
            "status": str(status)[:60],
            "datetime_conclusao": str(metadata.get("datetime_conclusao", ""))[:40],
            "identificador_pagamento": str(metadata.get("identificador_pagamento", ""))[:100],
            "cartao_ultimos_quatro": str(metadata.get("cartao_ultimos_quatro", ""))[-4:],
            "moderninha_reference": str(metadata.get("moderninha_reference", ""))[:10],
            "host_nsu": str(metadata.get("host_nsu", ""))[:20],
            "card_brand": str(metadata.get("card_brand", ""))[:40],
            "card_bin": str(metadata.get("card_bin", ""))[:6],
            "moderninha_return_code": str(metadata.get("moderninha_return_code", ""))[:20],
            "moderninha_message": str(metadata.get("moderninha_message", ""))[:200],
            "pulsos_esperados": str(metadata.get("pulsos_esperados", ""))[:10],
            "pulsos_concluidos": str(metadata.get("pulsos_concluidos", ""))[:10],
            "pulsos_retentados": str(metadata.get("pulsos_retentados", ""))[:10],
            "erro_entrega": str(metadata.get("erro_entrega", ""))[:300],
            "modo_comunicacao": str(
                metadata.get("modo_comunicacao", "")
            )[:10],
        },
    )
    return record_id


def update_transaction(record_id, status, file_path=None, **metadata):
    file_path = file_path or PENDING_TRANSACTIONS_FILE
    with file_lock:
        rows = queueStorage.read_locked(file_path, TRANSACTION_FIELDS, _validate_row, _supported_headers(TRANSACTION_FIELDS))

        target = next(
            (row for row in rows if row.get("record_id") == str(record_id)),
            None,
        )
        if target is None:
            return False

        target["status"] = str(status)[:60]
        if "datetime_conclusao" in metadata:
            target["datetime_conclusao"] = str(
                metadata["datetime_conclusao"]
            )[:40]
        elif str(status) != "pendente":
            target["datetime_conclusao"] = _now_iso()[:40]
        for field, limit in (
            ("identificador_pagamento", 100),
            ("moderninha_reference", 10),
            ("host_nsu", 20),
            ("card_brand", 40),
            ("card_bin", 6),
            ("moderninha_return_code", 20),
            ("moderninha_message", 200),
            ("pulsos_esperados", 10),
            ("pulsos_concluidos", 10),
            ("pulsos_retentados", 10),
            ("erro_entrega", 300),
            ("modo_comunicacao", 10),
        ):
            if field in metadata and metadata[field] is not None:
                target[field] = str(metadata[field])[:limit]
        if metadata.get("cartao_ultimos_quatro") is not None:
            target["cartao_ultimos_quatro"] = str(
                metadata["cartao_ultimos_quatro"]
            )[-4:]

        queueStorage.write_locked(file_path, TRANSACTION_FIELDS, rows, _validate_row)
        return True


def should_record_error(component, error_code, message, now=None):
    current_time = time.monotonic() if now is None else now
    key = (str(component)[:100], str(error_code)[:100], str(message)[:300])
    with _error_state_lock:
        previous_time = _last_error_times.get(key)
        if previous_time is not None and current_time - previous_time < ERROR_COOLDOWN_SECONDS:
            return False
        _last_error_times[key] = current_time
    return True


def format_event_message(message, value="", payment_method="", communication_mode=""):
    details = " ".join(str(message).split())
    context = []
    if value not in ("", None):
        context.append("valor=" + str(value)[:20])
    if payment_method:
        context.append("metodo=" + str(payment_method)[:40])
    if communication_mode:
        context.append("modo=" + str(communication_mode)[:10])
    if not context:
        return details[:EVENT_MESSAGE_MAX_LENGTH]
    prefix = "; ".join(context) + "; detalhe="
    return (prefix + details)[:EVENT_MESSAGE_MAX_LENGTH]


def record_event(component, error_code, message, version, file_path=None):
    event_id = str(uuid.uuid4())
    _append_row(
        file_path or PENDING_EVENTS_FILE,
        EVENT_FIELDS,
        {
            "event_id": event_id,
            "datetime": _now_iso(),
            "component": str(component)[:100],
            "error_code": str(error_code)[:100],
            "short_message": str(message)[:EVENT_MESSAGE_MAX_LENGTH],
            "version": str(version)[:100],
        },
    )
    return event_id


def note_connection_failure(now=None):
    global _connection_offline_since, _connection_failed_attempts

    current_time = time.monotonic() if now is None else now
    with _connection_state_lock:
        first_failure = _connection_offline_since is None
        if first_failure:
            _connection_offline_since = current_time
        _connection_failed_attempts += 1
    return first_failure


def note_connection_restored(now=None):
    global _connection_offline_since, _connection_failed_attempts

    current_time = time.monotonic() if now is None else now
    with _connection_state_lock:
        if _connection_offline_since is None:
            return None
        duration_seconds = max(0, int(current_time - _connection_offline_since))
        failed_attempts = _connection_failed_attempts
        _connection_offline_since = None
        _connection_failed_attempts = 0
    return {
        "duration_seconds": duration_seconds,
        "failed_attempts": failed_attempts,
    }


def read_batch(file_path, fieldnames, limit=50):
    if limit <= 0:
        return []
    with file_lock:
        return queueStorage.read_locked(file_path, fieldnames, _validate_row, _supported_headers(fieldnames), limit)


def acknowledge_records(file_path, fieldnames, id_field, accepted_ids):
    accepted = {str(uuid.UUID(str(record_id))) for record_id in accepted_ids}
    if not accepted:
        return 0

    with file_lock:
        rows = queueStorage.read_locked(file_path, fieldnames, _validate_row, _supported_headers(fieldnames))

        remaining = [row for row in rows if str(uuid.UUID(row[id_field])) not in accepted]
        removed = len(rows) - len(remaining)
        if removed:
            queueStorage.write_locked(file_path, fieldnames, remaining, _validate_row)
        return removed


def reset_runtime_state_for_tests():
    global _connection_offline_since, _connection_failed_attempts
    with _error_state_lock:
        _last_error_times.clear()
    with _connection_state_lock:
        _connection_offline_since = None
        _connection_failed_attempts = 0
