"""Confirmed FF expense receipts and their bounded, query-only operation journal.

Preview requests remain previews. A confirmation owns a frozen source receipt;
posting and dated accounting publication remain separately evidenced effects.
"""
from __future__ import annotations

from packages import procedure_journal as journal_log

from contextlib import closing, nullcontext, contextmanager
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import sqlite3

from packages.application.sqlite_contention import connect_sqlite

TABLE = "sheet_vitrina_v1_ff_pool_overhead_confirmations"
CANCELLATIONS = "sheet_vitrina_v1_ff_pool_overhead_cancellations"
REPLACEMENTS = "sheet_vitrina_v1_ff_pool_overhead_replacements"
PREFIX = "/v1/sheet-vitrina-v1/operations"
NATIVE = "/v1/sheet-vitrina-v1/warehouses/ff/facility-pools/requests/"
COMPLETION_REQUEST_COLUMNS = 'request_id,document_kind,request_payload_json,idempotency_epoch,business_date,source_revision,source_sha256,request_identity,posted_document_id,posted_manifest_sha256,actor,recovery_operation_id'
COMPLETION_PROOF_BUDGET_SECONDS = 1800

STATES = ("accepted", "processing", "completed", "delayed", "needs_attention", "cancelled")


def ensure_schema(conn):
    conn.executescript(f"""
        CREATE TABLE IF NOT EXISTS {TABLE}(
            request_id TEXT PRIMARY KEY REFERENCES sheet_vitrina_v1_ff_pool_document_requests(request_id),
            source_json TEXT NOT NULL CHECK(json_valid(source_json)),
            source_digest TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('accepted','processing','completed','delayed','needs_attention')),
            updated_at TEXT NOT NULL,
            reason_code TEXT NOT NULL DEFAULT '',
            receipt_json TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid(receipt_json))
        );
        CREATE INDEX IF NOT EXISTS ff_overhead_confirmations_by_time ON {TABLE}(accepted_at,request_id);
        CREATE TABLE IF NOT EXISTS {CANCELLATIONS}(
            request_id TEXT PRIMARY KEY REFERENCES {TABLE}(request_id),
            cancellation_id TEXT NOT NULL,
            command_digest TEXT NOT NULL,
            source_digest TEXT NOT NULL,
            cancelled_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL,
            maintenance_window_id TEXT NOT NULL,
            native_state_before TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ff_overhead_cancellations_by_operation ON {CANCELLATIONS}(cancellation_id);
        CREATE TRIGGER IF NOT EXISTS ff_overhead_cancellation_no_update
        BEFORE UPDATE ON {CANCELLATIONS}
        BEGIN SELECT RAISE(ABORT,'FF overhead cancellation is immutable'); END;
        CREATE TRIGGER IF NOT EXISTS ff_overhead_cancellation_no_delete
        BEFORE DELETE ON {CANCELLATIONS}
        BEGIN SELECT RAISE(ABORT,'FF overhead cancellation is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS ff_overhead_cancellation_unposted_guard
        BEFORE INSERT ON {CANCELLATIONS}
        WHEN NOT EXISTS(SELECT 1 FROM {TABLE} c
            JOIN sheet_vitrina_v1_ff_pool_document_requests r USING(request_id)
            WHERE c.request_id=NEW.request_id AND c.source_digest=NEW.source_digest
              AND r.document_kind='pool_overhead' AND r.state IN ('accepted','ready','blocked','error')
              AND r.posted_document_id='' AND r.posted_at='' AND r.posted_manifest_sha256='' AND r.recovery_operation_id=''
              AND NOT EXISTS(SELECT 1 FROM sheet_vitrina_v1_ff_pool_documents d WHERE d.request_id=r.request_id))
        BEGIN SELECT RAISE(ABORT,'FF overhead cancellation requires an exact unposted source'); END;
        CREATE TRIGGER IF NOT EXISTS ff_overhead_cancelled_cannot_post
        BEFORE INSERT ON sheet_vitrina_v1_ff_pool_documents
        WHEN EXISTS(SELECT 1 FROM {CANCELLATIONS} WHERE request_id=NEW.request_id)
        BEGIN SELECT RAISE(ABORT,'cancelled FF overhead cannot post'); END;
        CREATE TABLE IF NOT EXISTS {REPLACEMENTS}(
            predecessor_request_id TEXT PRIMARY KEY REFERENCES {CANCELLATIONS}(request_id),
            successor_request_id TEXT NOT NULL UNIQUE REFERENCES sheet_vitrina_v1_ff_pool_document_requests(request_id),
            anchor_request_id TEXT NOT NULL,
            replacement_id TEXT NOT NULL UNIQUE,
            command_digest TEXT NOT NULL,
            created_at TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL,
            CHECK(predecessor_request_id<>successor_request_id)
        );
        CREATE TRIGGER IF NOT EXISTS ff_overhead_replacement_no_update
        BEFORE UPDATE ON {REPLACEMENTS}
        BEGIN SELECT RAISE(ABORT,'FF overhead replacement is immutable'); END;
        CREATE TRIGGER IF NOT EXISTS ff_overhead_replacement_no_delete
        BEFORE DELETE ON {REPLACEMENTS}
        BEGIN SELECT RAISE(ABORT,'FF overhead replacement is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS ff_overhead_replacement_source_guard
        BEFORE INSERT ON {REPLACEMENTS}
        WHEN NOT EXISTS(SELECT 1 FROM {CANCELLATIONS} c
            JOIN sheet_vitrina_v1_ff_pool_document_requests p ON p.request_id=c.request_id
            JOIN sheet_vitrina_v1_ff_pool_document_requests s ON s.request_id=NEW.successor_request_id
            JOIN sheet_vitrina_v1_ff_pool_overhead_payment_evidence e ON e.request_id=NEW.anchor_request_id
            WHERE c.request_id=NEW.predecessor_request_id
              AND e.payment_fingerprint=json_extract(p.request_payload_json,'$.payment_evidence.payment_fingerprint')
              AND json_extract(p.request_payload_json,'$.scope')='both' AND json_extract(s.request_payload_json,'$.scope')='FBS'
              AND json_extract(p.request_payload_json,'$.source_mode')='payment_order_pdf'
              AND json_remove(p.request_payload_json,'$.scope')=json_remove(s.request_payload_json,'$.scope')
              AND p.source_file_blob=s.source_file_blob AND p.source_sha256=s.source_sha256
              AND p.idempotency_epoch=s.idempotency_epoch AND p.business_date<=s.business_date
              AND s.document_kind='pool_overhead' AND s.posted_document_id='' AND s.recovery_operation_id=''
              AND p.posted_document_id='' AND p.recovery_operation_id=''
              AND NOT EXISTS(SELECT 1 FROM sheet_vitrina_v1_ff_pool_overhead_payment_renewals r WHERE r.predecessor_request_id=p.request_id))
        BEGIN SELECT RAISE(ABORT,'FF overhead replacement requires the exact cancelled PDF and FBS scope'); END;
        CREATE TRIGGER IF NOT EXISTS ff_overhead_superseded_preview_cannot_confirm
        BEFORE INSERT ON {TABLE}
        WHEN EXISTS(SELECT 1 FROM sheet_vitrina_v1_ff_pool_overhead_payment_renewals WHERE predecessor_request_id=NEW.request_id)
        BEGIN SELECT RAISE(ABORT,'superseded overhead preview cannot confirm'); END;

        CREATE TRIGGER IF NOT EXISTS ff_overhead_confirmation_source_immutable
        BEFORE UPDATE ON {TABLE}
        WHEN NEW.request_id<>OLD.request_id OR NEW.source_json<>OLD.source_json
          OR NEW.source_digest<>OLD.source_digest OR NEW.accepted_at<>OLD.accepted_at OR NEW.actor<>OLD.actor
        BEGIN SELECT RAISE(ABORT,'confirmed FF overhead source is immutable'); END;
        CREATE TRIGGER IF NOT EXISTS ff_overhead_confirmation_no_delete
        BEFORE DELETE ON {TABLE}
        BEGIN SELECT RAISE(ABORT,'confirmed FF overhead source is append-only'); END;
    """)
    conn.executescript(f"""
        CREATE TRIGGER IF NOT EXISTS ff_overhead_confirmed_request_source_immutable
        BEFORE UPDATE ON sheet_vitrina_v1_ff_pool_document_requests
        WHEN EXISTS(SELECT 1 FROM {TABLE} WHERE request_id=OLD.request_id)
         AND (NEW.request_id IS NOT OLD.request_id OR NEW.request_payload_json IS NOT OLD.request_payload_json
          OR NEW.request_identity IS NOT OLD.request_identity OR NEW.business_date IS NOT OLD.business_date
          OR NEW.source_revision IS NOT OLD.source_revision OR NEW.source_sha256 IS NOT OLD.source_sha256
          OR NEW.source_file_blob IS NOT OLD.source_file_blob OR NEW.source_filename IS NOT OLD.source_filename
          OR NEW.source_content_type IS NOT OLD.source_content_type OR NEW.source_id IS NOT OLD.source_id
          OR NEW.source_type IS NOT OLD.source_type OR NEW.source_system IS NOT OLD.source_system
          OR NEW.idempotency_epoch IS NOT OLD.idempotency_epoch OR NEW.actor IS NOT OLD.actor
          OR NEW.document_kind IS NOT OLD.document_kind)
        BEGIN SELECT RAISE(ABORT,'confirmed FF overhead request source is immutable'); END;
    """)


def readonly(db_path):
    conn = connect_sqlite(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return conn
    except BaseException:
        conn.close()
        raise


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def confirmed_manual_payment(conn, fingerprint, invoice_number=""):
    """The immutable confirmation reserves a reviewed manual payment, never a draft or PDF blob."""
    if not _exists(conn):
        return None
    row = conn.execute(f"""SELECT request_id FROM {TABLE}
        WHERE json_extract(source_json,'$.manifest.source_mode')='manual'
          AND (json_extract(source_json,'$.manifest.manual_payment_reference.payment_fingerprint')=?
            OR json_extract(source_json,'$.manifest.manual_payment_reference.invoice_number')=?)
        LIMIT 1""", (fingerprint or None, invoice_number or None)).fetchone()
    return row[0] if row else None


def invoice_in_text(number, text):
    """Short numbers also occur in dates, amounts, order IDs and source keys."""
    if not number:
        return False
    token = re.escape(number) + r"(?!\w|[.,/-]\d)"
    label = r"(?:сч[её]т(?:а|у|е|ом)?|invoice(?:[ _]number)?)(?:\s*[:=])?"
    sign = r"(?:№|номер|no?\.?|#)"
    prefix = rf"{label}(?:\s*{sign})?"
    if number.isdecimal():
        if len(number) >= 6:
            if re.search(r"(?<!\w)" + token, text):
                return True
            prefix = rf"(?:{prefix}|{sign})"
        # Treat underscores as file-name separators only with an explicit
        # invoice label. Digits in SKU_123456 or [source_123456_tag] stay bound.
        text = text.replace("_", " ")
    return bool(re.search(r"(?<!\w)" + prefix + r"\s*" + token, text, re.IGNORECASE))


def source_key_in_comment(manifest, comment):
    key = manifest.get("manual_source_key")
    return bool(key and f"[{key}]" in comment)


def payment_in_comment(manifest, comment):
    """Check a free-text basis against a structured reference, never infer proof from text."""
    payment = manifest.get("manual_payment_reference") or manifest.get("payment_evidence")
    if not payment or not comment:
        return False
    digest = (payment.get("payment_fingerprint") or "").removeprefix("sha256:")
    invoice = payment.get("invoice_number") or (payment.get("invoice_reference") or {}).get("number")
    return bool(digest and digest in comment.lower()) or invoice_in_text(invoice, comment)


def _cancellation(conn, identity):
    # Read-only callers can inspect databases from before the additive migration.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (CANCELLATIONS,)).fetchone():
        return None
    return conn.execute(f"SELECT * FROM {CANCELLATIONS} WHERE request_id=?", (identity,)).fetchone()


def _uncancelled_sql(conn, alias="c"):
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (CANCELLATIONS,)).fetchone()
    return f"NOT EXISTS(SELECT 1 FROM {CANCELLATIONS} cancelled WHERE cancelled.request_id={alias}.request_id)" if exists else "1"


def _operational_target(db_path, runtime_dir):
    from packages.application.storage_registry import StoreRegistry
    registry = StoreRegistry(Path(runtime_dir))
    authority = registry.load()
    if registry.resolve("operational", manifest=authority) != Path(db_path).resolve():
        raise ValueError("overhead_command_storage_target_changed")
    return registry, authority


def assert_not_cancelled(conn, identity):
    from packages.application.ff_pool_documents import FfPoolDocumentError
    if _cancellation(conn, identity):
        raise FfPoolDocumentError("overhead_confirmation_cancelled", "Подтверждение расхода отменено. Проведение запрещено.")


def _resolve(conn, identity):
    row = conn.execute("SELECT request_id FROM sheet_vitrina_v1_ff_pool_document_request_aliases WHERE client_request_id=?", (identity,)).fetchone()
    return str(row[0]) if row else identity


def _public(conn, row):
    from packages.contracts.ff_pool_documents import OVERHEAD_EXPENSE_CATEGORY_LABELS_RU
    from packages.application.ff_pool_documents import REQUESTS_TABLE, _pool_overhead_publication_state

    source = json.loads(row["source_json"])
    manifest = source["manifest"]
    request = conn.execute(f"SELECT posted_document_id,state FROM {REQUESTS_TABLE} WHERE request_id=?", (row["request_id"],)).fetchone()
    doc_id = str(request["posted_document_id"] or "") if request else ""
    publication = _pool_overhead_publication_state(conn, document_id=doc_id) if doc_id else None
    if publication:
        publication = {k:v for k,v in publication.items() if k not in {"error", "affected_nm_ids"}}
    cancelled = _cancellation(conn, row["request_id"])
    replacements_exist = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (REPLACEMENTS,)).fetchone()
    replacement = conn.execute(f"SELECT predecessor_request_id,successor_request_id,replacement_id,created_at,actor,reason FROM {REPLACEMENTS} WHERE predecessor_request_id=? OR successor_request_id=?", (row["request_id"], row["request_id"])).fetchone() if replacements_exist else None
    state = "cancelled" if cancelled else row["state"]
    labels = {"accepted": "Принято", "processing": "Обрабатывается", "completed": "Обработано",
              "delayed": "Обработка отложена", "needs_attention": "Требует внимания", "cancelled": "Отменено"}
    reasons = {
        "": "Документ принят. Повторный ввод не требуется.",
        "warehouse_busy": "Складской расчёт занят. Документ сохранён для следующего цикла.",
        "accounting_unavailable": "Ожидает доступного расчёта себестоимости за дату документа.",
        "native_post_pending": "Документ сохранён. Проведение ожидает следующего цикла.",
        "closed_accounting_day": "Дата документа уже закрыта в учёте. Требуется разбор без изменения даты.",
        "source_changed": "Сохранённый источник изменился. Требуется разбор.",
        "posting_blocked": "Проведение заблокировано. Документ сохранён и требует разбора.",
        "publication_pending": "Документ проведён. Ожидает подтверждения расчёта себестоимости.",
    }
    summary = {key: manifest.get(key, "") for key in ("facility_id", "scope", "amount_rub", "category", "comment", "source_mode")}
    summary.update(facility_name=source["facility_name"], category_label_ru=OVERHEAD_EXPENSE_CATEGORY_LABELS_RU.get(manifest["category"], ""))
    return {"durable_saved": True, "operation_id": row["request_id"], "request_id": row["request_id"],
        "accepted_at": row["accepted_at"], "state": state, "label_ru": labels[state],
        "reason_ru": "Подтверждение отменено до проведения. Расход не учтён." if cancelled else reasons.get(row["reason_code"], reasons["posting_blocked"]),
        "reason_code": "overhead_confirmation_cancelled" if cancelled else row["reason_code"],
        "business_date": source["business_date"], "summary": summary,
        "source_document": {"request_id": row["request_id"], "source_sha256": source["source_sha256"],
            "source_revision": source["source_revision"], "filename": source["filename"], "source_mode": manifest["source_mode"]},
        "document": {"document_id": doc_id, "posted": True} if doc_id else None,
        "publication": publication, "processing_receipt": json.loads(row["receipt_json"]),
        "cancellation": dict(cancelled) if cancelled else None,
        "replacement": dict(replacement) if replacement else None,
        "journal_path": "/sheet-vitrina-v1/operations?operation_id=" + row["request_id"],
        "detail_path": PREFIX + "/" + row["request_id"], "native_detail_path": NATIVE + row["request_id"]}


def read_acceptance(db_path, identity):
    """Exact native ID or saved client alias. No bootstrap, resume or writes."""
    with closing(readonly(db_path)) as conn:
        if not _exists(conn):
            return None
        row = conn.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (_resolve(conn, identity),)).fetchone()
        return _public(conn, row) if row else None


def journal(db_path, *, page=1, limit=25):
    if isinstance(page, bool) or isinstance(limit, bool) or not 1 <= page <= 100000 or not 1 <= limit <= 100:
        raise ValueError("invalid_operation_journal_page")
    with closing(readonly(db_path)) as conn:
        total = int(conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0]) if _exists(conn) else 0
        rows = conn.execute(f"SELECT * FROM {TABLE} ORDER BY accepted_at DESC,request_id DESC LIMIT ? OFFSET ?", (limit, (page-1)*limit)).fetchall() if total else []
        items = [_public(conn, row) for row in rows]
    return {"contract_name": "operator_operations_v1", "status": "ready", "items": items,
            "page": page, "limit": limit, "total": total, "has_more": page * limit < total}


def confirm_source(db_path, identity, *, now, current_day, actor=None, runtime_dir=None, timestamp_factory=None,
                   confirmation_guard=None):
    """Commit intrinsic source validation and the final confirmation together.

    Existing requests already own the original bytes. The immutable snapshot
    below binds those exact bytes/metadata to final intent in one transaction.
    No allocation preview or warehouse publication is a prerequisite.
    """
    from packages.application.ff_pool_documents import (
        REQUESTS_TABLE, _connect, _writer_epoch, _facility, _scope, _money_cents,
        _overhead_metadata, _fingerprint, FfPoolDocumentError,
    )
    from packages.application.warehouse_domain_write_guard import assert_warehouse_domain_write_allowed

    with closing(_connect(db_path)) as conn:
        conn.execute("PRAGMA busy_timeout=2000")
        conn.execute("BEGIN IMMEDIATE")
        assert_warehouse_domain_write_allowed(conn, writer="ff_overhead_confirmation")
        canonical = _resolve(conn, identity)
        existing = conn.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (canonical,)).fetchone()
        if existing is not None:
            conn.rollback()
            return canonical
        request = conn.execute(f"SELECT * FROM {REQUESTS_TABLE} WHERE request_id=?", (canonical,)).fetchone()
        if request is None or request["document_kind"] != "pool_overhead":
            raise FfPoolDocumentError("overhead_request_not_found", "Сохранённый источник расхода не найден")
        manifest = json.loads(request["request_payload_json"])
        if "manual_payment_reference" in manifest and confirmation_guard is None:
            raise FfPoolDocumentError("manual_payment_guard_required",
                "Для ручной привязки оплаты требуется проверка исходной операции")
        if "manual_source_key" in manifest and confirmation_guard is None:
            raise FfPoolDocumentError("manual_source_guard_required",
                "Для ручной привязки основания требуется проверка исходной операции")
        if manifest.get("comment"):
            # Ordinary operator drafts have no typed payment fields. Check the
            # actual basis against claims committed before this transaction.
            for owner, saved in conn.execute(f"SELECT request_id,source_json FROM {TABLE}"):
                prior = json.loads(saved)["manifest"]
                if source_key_in_comment(prior, manifest["comment"]):
                    raise FfPoolDocumentError("overhead_source_duplicate",
                        "Основание содержит ключ уже подтверждённого расхода ФФ",
                        details={"request_id": owner})
                if manifest["source_mode"] == "manual" and payment_in_comment(prior, manifest["comment"]):
                    raise FfPoolDocumentError("overhead_payment_duplicate",
                        "Основание содержит оплату уже подтверждённого расхода ФФ",
                        details={"request_id": owner})
        epoch = _writer_epoch(conn)
        if epoch != request["idempotency_epoch"]:
            raise FfPoolDocumentError("feature_epoch_changed", "Складской режим изменился после проверки")
        facility = _facility(conn, manifest["facility_id"], require_active=True)
        from packages.application.ff_pool_surfaces import _business_date_in_timezone
        timezone_name = conn.execute("SELECT display_timezone FROM sheet_vitrina_v1_ff_facilities WHERE facility_id=?", (facility,)).fetchone()[0]
        # Clock is sampled after obtaining the source transaction, never before a lock wait.
        now = timestamp_factory() if timestamp_factory is not None else now
        current_day = _business_date_in_timezone(now, timezone_name)
        _scope(manifest["scope"])
        _overhead_metadata(conn, request=request, manifest=manifest,
            amount_cents=_money_cents(manifest["amount_rub"], field="overhead amount", positive=True))
        if request["business_date"] != current_day:
            if manifest["source_mode"] == "payment_order_pdf":
                raise FfPoolDocumentError("overhead_unconfirmed_payment_prior_day", stale_payment_reason(request["business_date"]))
            raise FfPoolDocumentError("overhead_business_date_stale", "Дата выбранного склада изменилась после проверки. Выполните проверку заново.")
        if runtime_dir is not None and _closed_day(runtime_dir, request["business_date"]):
            raise FfPoolDocumentError("closed_accounting_day", "Дата документа уже закрыта в учёте")
        name = conn.execute("SELECT name FROM sheet_vitrina_v1_ff_facilities WHERE facility_id=?", (facility,)).fetchone()[0]
        source = {"manifest": manifest, "business_date": request["business_date"], "facility_name": name,
                  "source_revision": request["source_revision"], "source_sha256": request["source_sha256"],
                  "filename": request["source_filename"], "feature_epoch": epoch,
                  "request_identity": request["request_identity"]}
        serialized = json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if confirmation_guard is not None:
            # Production Apply rechecks its reviewed source and competing claims
            # under this same writer transaction, before the only confirmation.
            confirmation_guard(conn, request, now)
        conn.execute(f"INSERT INTO {TABLE}(request_id,source_json,source_digest,accepted_at,actor,state,updated_at) VALUES(?,?,?,?,?,'accepted',?)",
                     (canonical, serialized, _fingerprint(source), now, actor or request["actor"], now))
        conn.commit()
    journal_log.event("receipt", "overhead_source", "accepted", receipt_id=canonical, day=current_day)
    return canonical


@contextmanager
def _held_cancellation_window(runtime_dir, *, window_id, systemd, activity_reader, proc_root):
    from apps.business_data_maintenance import _ExclusiveRestoreLock
    from packages.application import business_data_maintenance_pause as pause
    from packages.application.business_data_write_barrier import barrier_status
    runtime_dir = Path(runtime_dir).resolve()
    with _ExclusiveRestoreLock(runtime_dir):
        state = pause.load_state(runtime_dir)
        barrier = barrier_status(runtime_dir)
        if (not state or state["phase"] != "held" or state["window_id"] != window_id
                or not barrier.get("active") or not barrier.get("hold_confirmed")
                or barrier.get("window_kind") != "maintenance_pause" or barrier.get("window_id") != window_id
                or barrier.get("plan_fingerprint") != state["plan_fingerprint"]):
            raise RuntimeError("exact held maintenance window is required for overhead cancellation")
        current = pause.readback(runtime_dir, systemd=systemd, activity_reader=activity_reader, proc_root=proc_root)
        pause._unchanged(state, current)
        if not current["quiet"]:
            raise RuntimeError("maintenance writers have not drained for overhead cancellation")
        yield


def cancel_sources(db_path, runtime_dir, candidates, *, cancellation_id, actor, reason, now,
        maintenance_window_id, systemd, activity_reader, proc_root=Path("/proc")):
    """Cancel an exact unposted cohort atomically; retry the same command ID.

    Candidates contain canonical request_id and the confirmation source_digest.
    Native posting ownership precedes the warehouse writer, exactly as in drain.
    Original confirmations, source bytes, payment evidence and aliases survive.
    """
    from packages.application.ff_pool_documents import REQUESTS_TABLE, DOCUMENTS_TABLE, _connect, _fingerprint, FfPoolDocumentError
    from packages.application.warehouse_domain_write_guard import assert_warehouse_domain_write_allowed
    from packages.application.warehouse_functional_lock import warehouse_functional_write_lock, WarehouseFunctionalBusyError
    if (not isinstance(cancellation_id, str) or not 1 <= len(cancellation_id.strip()) <= 120
            or not isinstance(actor, str) or not 1 <= len(actor.strip()) <= 160
            or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000
            or not candidates or len(candidates) > 100):
        raise ValueError("invalid_overhead_cancellation_command")
    exact = sorted((dict(request_id=c["request_id"], source_digest=c["source_digest"]) for c in candidates), key=lambda c: c["request_id"])
    if len({c["request_id"] for c in exact}) != len(exact):
        raise ValueError("duplicate_overhead_cancellation_candidate")
    digest = _fingerprint(dict(candidates=exact, actor=actor, reason=reason, maintenance_window_id=maintenance_window_id))
    _operational_target(db_path, runtime_dir)
    with _held_cancellation_window(runtime_dir, window_id=maintenance_window_id, systemd=systemd,
            activity_reader=activity_reader, proc_root=proc_root), (Path(runtime_dir) / ".ff-pool-document-posting.lock").open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WarehouseFunctionalBusyError("native FF posting owner is active") from exc
        try:
            with warehouse_functional_write_lock(runtime_dir, timeout_seconds=5), closing(_connect(db_path)) as conn:
                registry, authority = _operational_target(db_path, runtime_dir)
                conn.execute("BEGIN IMMEDIATE")
                assert_warehouse_domain_write_allowed(conn, writer="ff_overhead_cancellation")
                previous = conn.execute(f"SELECT request_id,command_digest FROM {CANCELLATIONS} WHERE cancellation_id=? ORDER BY request_id", (cancellation_id,)).fetchall()
                if previous:
                    if [r["request_id"] for r in previous] != [c["request_id"] for c in exact] or any(r["command_digest"] != digest for r in previous):
                        raise FfPoolDocumentError("overhead_cancellation_identity_conflict", "Операция отмены уже сохранена с другими параметрами")
                else:
                    rows = []
                    for candidate in exact:
                        identity = candidate["request_id"]
                        source = conn.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (identity,)).fetchone()
                        request = conn.execute(f"SELECT * FROM {REQUESTS_TABLE} WHERE request_id=?", (identity,)).fetchone()
                        if source is None or request is None or request["document_kind"] != "pool_overhead":
                            raise FfPoolDocumentError("overhead_request_not_found", "Подтверждённый расход не найден")
                        frozen = json.loads(source["source_json"])
                        if (source["source_digest"] != candidate["source_digest"] or _fingerprint(frozen) != source["source_digest"]
                                or json.loads(request["request_payload_json"]) != frozen["manifest"]
                                or request["idempotency_epoch"] != frozen["feature_epoch"]
                                or any(request[key] != frozen[key] for key in ("business_date", "source_revision", "source_sha256", "request_identity"))):
                            raise FfPoolDocumentError("overhead_cancellation_source_changed", "Источник отмены не совпадает")
                        if _cancellation(conn, identity):
                            raise FfPoolDocumentError("overhead_already_cancelled", "Расход уже отменён другой операцией")
                        recovery_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sheet_vitrina_v1_recovery_operations'").fetchone()
                        recovery = conn.execute("SELECT 1 FROM sheet_vitrina_v1_recovery_operations WHERE json_extract(target_scope_json,'$.request_id')=? LIMIT 1", (identity,)).fetchone() if recovery_exists else None
                        if (request["state"] not in {"accepted", "ready", "blocked", "error"}
                                or any(request[key] for key in ("posted_document_id", "posted_at", "posted_manifest_sha256", "recovery_operation_id"))
                                or conn.execute(f"SELECT 1 FROM {DOCUMENTS_TABLE} WHERE request_id=?", (identity,)).fetchone() or recovery):
                            raise FfPoolDocumentError("overhead_cancellation_not_unposted", "Проведение уже начато. Отмена подтверждения запрещена")
                        rows.append((identity, source["source_digest"], request["state"]))
                    for identity, source_digest, native_state in rows:
                        conn.execute(f"INSERT INTO {CANCELLATIONS} VALUES(?,?,?,?,?,?,?,?,?)",
                            (identity, cancellation_id, digest, source_digest, now, actor, reason, maintenance_window_id, native_state))
                        conn.execute(f"UPDATE {REQUESTS_TABLE} SET state='blocked',updated_at=?,error_code='overhead_confirmation_cancelled',error_details_json=? WHERE request_id=?",
                            (now, json.dumps(dict(cancellation_id=cancellation_id), ensure_ascii=False), identity))
                if registry.load() != authority:
                    raise ValueError("overhead_command_storage_target_changed")
                conn.commit()
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return [read_acceptance(db_path, c["request_id"]) for c in exact]


def source_confirmable(db_path, identity):
    """Read intrinsic guards only; failed derived allocation is not rejection."""
    from packages.application.ff_pool_documents import REQUESTS_TABLE, _writer_epoch, _facility, _scope, _money_cents, _overhead_metadata
    try:
        with closing(readonly(db_path)) as conn:
            row = conn.execute(f"SELECT * FROM {REQUESTS_TABLE} WHERE request_id=?", (_resolve(conn, identity),)).fetchone()
            if row is None or row["document_kind"] != "pool_overhead" or row["posted_document_id"]:
                return False
            manifest = json.loads(row["request_payload_json"])
            if _writer_epoch(conn) != row["idempotency_epoch"]:
                return False
            _facility(conn, manifest["facility_id"], require_active=True)
            _scope(manifest["scope"])
            _overhead_metadata(conn, request=row, manifest=manifest,
                amount_cents=_money_cents(manifest["amount_rub"], field="overhead amount", positive=True))
            return True
    except (ValueError, RuntimeError):
        return False


def replace_cancelled_scope_with_fbs(db_path, runtime_dir, identity, *, source_digest,
        cancellation_id, replacement_id, actor, reason, timestamp_factory=None):
    """Save a new FBS source from one cancelled 'both' PDF, without confirming.

    No upload, payment-evidence reassignment or original-source mutation occurs.
    This explicit correction is the only path that can change a frozen scope.
    """
    from packages.application.ff_pool_documents import (REQUESTS_TABLE, OVERHEAD_PAYMENT_EVIDENCE_TABLE,
        _connect, _fingerprint, _json, _document_request_identity, _payment_fingerprint_from_manifest,
        _active_overhead_payment_request, _writer_epoch, _facility, _overhead_metadata, _money_cents,
        FfPoolDocumentError, FfPoolDocumentService)
    from packages.contracts.ff_pool_documents import DocumentIdentity
    from packages.application.ff_pool_surfaces import _business_date_in_timezone
    from packages.application.warehouse_domain_write_guard import assert_warehouse_domain_write_allowed
    from packages.application.warehouse_functional_lock import warehouse_functional_write_lock
    from packages.application.business_data_procedure_admission import admitted_write
    if (not isinstance(replacement_id, str) or not 1 <= len(replacement_id.strip()) <= 120
            or not isinstance(actor, str) or not 1 <= len(actor.strip()) <= 160
            or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000):
        raise ValueError("invalid_overhead_replacement_command")
    command = _fingerprint(dict(request_id=identity, source_digest=source_digest,
        cancellation_id=cancellation_id, replacement_id=replacement_id, actor=actor, reason=reason, scope="FBS"))
    _operational_target(db_path, runtime_dir)
    with admitted_write(runtime_dir), warehouse_functional_write_lock(runtime_dir, timeout_seconds=5), closing(_connect(db_path)) as conn:
        registry, authority = _operational_target(db_path, runtime_dir)
        conn.execute("BEGIN IMMEDIATE")
        assert_warehouse_domain_write_allowed(conn, writer="ff_overhead_scope_replacement")
        previous = conn.execute(f"SELECT * FROM {REPLACEMENTS} WHERE predecessor_request_id=? OR replacement_id=?", (identity, replacement_id)).fetchone()
        if previous:
            if previous["command_digest"] != command:
                raise FfPoolDocumentError("overhead_replacement_identity_conflict", "Исправление уже сохранено с другими параметрами")
            successor = previous["successor_request_id"]
        else:
            cancellation = _cancellation(conn, identity)
            source = conn.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (identity,)).fetchone()
            request = conn.execute(f"SELECT * FROM {REQUESTS_TABLE} WHERE request_id=?", (identity,)).fetchone()
            if (not cancellation or not source or not request or cancellation["cancellation_id"] != cancellation_id
                    or source["source_digest"] != source_digest):
                raise FfPoolDocumentError("overhead_replacement_cancelled_source_required", "Требуется точный отменённый источник")
            manifest = json.loads(request["request_payload_json"])
            if manifest.get("source_mode") != "payment_order_pdf" or manifest.get("scope") != "both":
                raise FfPoolDocumentError("overhead_replacement_scope_not_supported", "Исправление поддерживает только область FBS для отменённого PDF с областью FBS + FBO")
            payment = _payment_fingerprint_from_manifest(manifest)
            evidence = conn.execute(f"SELECT request_id FROM {OVERHEAD_PAYMENT_EVIDENCE_TABLE} WHERE payment_fingerprint=?", (payment,)).fetchone()
            if not evidence or _active_overhead_payment_request(conn, evidence[0]) != identity:
                raise FfPoolDocumentError("overhead_replacement_payment_owner_changed", "У платежа уже другой действующий источник")
            _overhead_metadata(conn, request=request, manifest=manifest,
                amount_cents=_money_cents(manifest["amount_rub"], field="overhead amount", positive=True))
            epoch = _writer_epoch(conn)
            if epoch != request["idempotency_epoch"]:
                raise FfPoolDocumentError("feature_epoch_changed", "Складской режим изменился")
            facility = _facility(conn, manifest["facility_id"], require_active=True)
            timezone_name = conn.execute("SELECT display_timezone FROM sheet_vitrina_v1_ff_facilities WHERE facility_id=?", (facility,)).fetchone()[0]
            now = timestamp_factory() if timestamp_factory else datetime.now(timezone.utc).isoformat()
            day = _business_date_in_timezone(now, timezone_name)
            if _closed_day(runtime_dir, day):
                raise FfPoolDocumentError("closed_accounting_day", "Дата документа уже закрыта в учёте")
            manifest = {**manifest, "scope": "FBS"}
            revision = _fingerprint(dict(cancelled_predecessor=identity, replacement_id=replacement_id,
                business_date=day, manifest=manifest))
            native_identity = DocumentIdentity(request_id=replacement_id, source_system=request["source_system"],
                source_type=request["source_type"], source_id=request["source_id"], source_revision=revision,
                idempotency_epoch=epoch, actor=actor, business_date=day)
            request_identity = _document_request_identity(native_identity, "pool_overhead", manifest,
                request["source_sha256"], request["template_fingerprint"])
            successor = "ffpdr_" + request_identity.removeprefix("sha256:")[:28]
            conn.execute(f"""INSERT INTO {REQUESTS_TABLE}(request_id,request_identity,client_request_id,document_kind,state,
                source_system,source_type,source_id,source_revision,idempotency_epoch,actor,business_date,
                source_filename,source_content_type,source_sha256,source_file_blob,template_fingerprint,request_payload_json,accepted_at,updated_at)
                VALUES(?,?,?,'pool_overhead','accepted',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (successor, request_identity, replacement_id, request["source_system"], request["source_type"], request["source_id"],
                 revision, epoch, actor, day, request["source_filename"], request["source_content_type"], request["source_sha256"],
                 request["source_file_blob"], request["template_fingerprint"], _json(manifest), now, now))
            conn.execute("INSERT INTO sheet_vitrina_v1_ff_pool_document_request_aliases VALUES(?,?,?,?)", (replacement_id, successor, request_identity, now))
            conn.execute(f"INSERT INTO {REPLACEMENTS} VALUES(?,?,?,?,?,?,?,?)",
                (identity, successor, evidence[0], replacement_id, command, now, actor, reason))
        if registry.load() != authority:
            raise ValueError("overhead_command_storage_target_changed")
        conn.commit()
        service = FfPoolDocumentService(db_path=Path(db_path), runtime_dir=Path(runtime_dir), resume=False, bootstrap=False,
            timestamp_factory=timestamp_factory)
        return service.process_request(successor, overhead_source_only=True)


def assert_day_can_close(conn, day):
    """This same pinned source transaction must see every accepted day's intent."""
    if _exists(conn) and conn.execute(f"""SELECT 1 FROM {TABLE} c
            JOIN sheet_vitrina_v1_ff_pool_document_requests r USING(request_id)
            WHERE json_extract(c.source_json,'$.business_date')<=?
              AND {_uncancelled_sql(conn)}
              AND r.posted_document_id='' LIMIT 1""", (day,)).fetchone():
        raise ValueError("confirmed_overhead_day_pending")


def _update(db_path, identity, state, reason, receipt=None, *, guard=None):
    if guard is not None: guard()
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri()+"?mode=rw", uri=True, timeout=2)) as conn, conn:
        conn.row_factory=sqlite3.Row
        if guard is not None:
            guard.prepare_connection(conn,stage='S5')
            initial_changes=conn.total_changes
            conn.execute("BEGIN IMMEDIATE")
            transaction=guard(conn,begin=True,initial_changes=initial_changes)
        previous=conn.execute(f'SELECT receipt_json FROM {TABLE} WHERE request_id=?',(identity,)).fetchone()
        retained=json.loads(previous[0]).get('native_completion') if previous else None
        if retained and not (receipt or {}).get('native_completion'):
            receipt={**(receipt or {}),'native_completion':retained}
        conn.execute(f"UPDATE {TABLE} SET state=?,reason_code=?,updated_at=?,receipt_json=? WHERE request_id=?",
                     (state, reason, datetime.now(timezone.utc).isoformat(), json.dumps(receipt or {}, ensure_ascii=False), identity))
        if guard is not None: guard(conn,transaction=transaction)


def _closed_day(runtime_dir, day):
    from packages.application.fbs_accounting_runtime import load
    book, _version = load(runtime_dir)
    if not book or not book["active"]:
        return False
    closed = [d for d,p in book["state"]["periods"].items() if p["status"] == "closed"]
    return bool(closed and day <= max(closed))


def drain(db_path, runtime_dir, *, limit=100, timestamp_factory=None):
    """One consumer, native idempotent post, frozen source, retryable derived state.

    A technical legacy plan is refreshed under the native posting owner. It is
    never the daily accounting allocation: the latter consumes dated header
    facility/scope/amount and publishes its own operand/receipt.
    """
    from packages.application.ff_pool_documents import (FfPoolDocumentService, REQUESTS_TABLE,
        _connect, _writer_epoch, _build_posting_plan, _pool_overhead_plan_preview, _fingerprint, FfPoolDocumentError)
    from packages.application.warehouse_functional_lock import (warehouse_functional_write_lock, WarehouseFunctionalBusyError)
    runtime_dir = Path(runtime_dir)
    from packages.application.warehouse_functional_lock import require_warehouse_job_owner
    require_warehouse_job_owner(runtime_dir)
    with closing(readonly(db_path)) as conn:
        if not _exists(conn):
            return {"processed_count": 0}
        rows = conn.execute(f"""SELECT c.* FROM {TABLE} c JOIN sheet_vitrina_v1_ff_pool_document_requests r USING(request_id)
            WHERE c.state NOT IN ('completed','needs_attention')
              AND {_uncancelled_sql(conn)}
            ORDER BY (r.posted_document_id!=''),c.accepted_at,c.request_id LIMIT ?""", (limit,)).fetchall()
    # Match native posting lock order: posting owner, then warehouse writer.
    with (runtime_dir / ".ff-pool-document-posting.lock").open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"processed_count": 0, "status": "busy"}
        processed = 0
        try:
            service = FfPoolDocumentService(db_path=Path(db_path), runtime_dir=runtime_dir, resume=False, bootstrap=False, timestamp_factory=timestamp_factory)
            for row in rows:
                identity = row["request_id"]
                try:
                    with warehouse_functional_write_lock(runtime_dir, timeout_seconds=5):
                        source = json.loads(row["source_json"])
                        with closing(_connect(Path(db_path), query_only=True)) as conn:
                            # Rows were selected before posting ownership; cancellation may have won.
                            if _cancellation(conn, identity):
                                continue
                            request = conn.execute(f"SELECT * FROM {REQUESTS_TABLE} WHERE request_id=?", (identity,)).fetchone()
                            if (_fingerprint(source) != row["source_digest"] or request is None
                                    or json.loads(request["request_payload_json"]) != source["manifest"]
                                    or any(request[key] != source[key] for key in ("business_date", "source_revision", "source_sha256", "request_identity"))):
                                _update(db_path, identity, "needs_attention", "source_changed")
                                continue
                            if not request["posted_document_id"]:
                                if _closed_day(runtime_dir, source["business_date"]):
                                    _update(db_path, identity, "needs_attention", "closed_accounting_day")
                                    continue
                                epoch = _writer_epoch(conn)
                                if epoch != source["feature_epoch"]:
                                    raise FfPoolDocumentError("feature_epoch_changed", "Confirmed source belongs to another epoch")
                                plan = _build_posting_plan(conn, request=request, manifest=source["manifest"], epoch=epoch)
                                preview = {**source["manifest"], "posting_plan_preview": _pool_overhead_plan_preview(plan=plan, epoch=epoch)}
                            else:
                                preview = None
                        _update(db_path, identity, "processing", "native_post_pending")
                        if preview is not None:
                            with closing(_connect(Path(db_path))) as conn, conn:
                                conn.execute(f"UPDATE {REQUESTS_TABLE} SET state='ready',preview_manifest_json=?,error_code='',error_details_json='null' WHERE request_id=? AND posted_document_id=''",
                                             (json.dumps(preview, ensure_ascii=False), identity))
                            # Already hold both owners; native method retains every posting guard/T1 recovery.
                            service._post_once_under_writer_lock(identity, defer_confirmed_overhead_projection=True)
                        with closing(_connect(Path(db_path), query_only=True)) as conn:
                            request = conn.execute(f"SELECT posted_document_id FROM {REQUESTS_TABLE} WHERE request_id=?", (identity,)).fetchone()
                        if not request[0]:
                            raise ValueError("native_post_missing")
                    _update(db_path, identity, "processing", "publication_pending", {"document_id": request[0], "native_posted": True})
                    processed += 1
                except WarehouseFunctionalBusyError:
                    _update(db_path, identity, "delayed", "warehouse_busy")
                except Exception as exc:
                    code = getattr(exc, "code", "")
                    permanent = code in {"feature_epoch_changed", "feature_writer_disabled", "unknown_or_inactive_facility", "overhead_amount_mismatch", "overhead_payment_evidence_mismatch", "overhead_payment_order_not_eligible"}
                    _update(db_path, identity, "needs_attention" if permanent else "delayed", "posting_blocked" if permanent else "accounting_unavailable", {"error_code": code or type(exc).__name__})
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return {"processed_count": processed, "status": "ready"}


def reconcile(runtime, *, now=None):
    """Complete exact publications only after native readback and T1 retention."""
    from packages.application.fbs_overhead_presentation import OverheadAccountingView
    from packages.application.fbs_accounting_runtime import current_publication_receipt
    from packages.application.warehouse_functional_lock import require_warehouse_job_owner
    require_warehouse_job_owner(runtime.runtime_dir)
    view = OverheadAccountingView(runtime.runtime_dir, runtime.db_path, now=now)
    with closing(readonly(runtime.db_path)) as conn:
        if not _exists(conn):
            return {"processed_count": 0}
        rows = conn.execute(f"SELECT c.* FROM {TABLE} c WHERE state IN ('accepted','processing','delayed') AND {_uncancelled_sql(conn)} ORDER BY accepted_at,request_id LIMIT 100").fetchall()
        receipts = [_public(conn, row) for row in rows]
    count = 0
    for acceptance in receipts:
        if requires_current_completion(runtime.db_path,acceptance["request_id"]): continue
        document = acceptance["document"]
        if not document:
            continue
        allocation = view.resolve(acceptance["summary"], day=acceptance["business_date"], document_id=document["document_id"], posted=True)
        native = acceptance["publication"] or {}
        try:
            publication = current_publication_receipt(runtime, now=now)
        except (ValueError, sqlite3.Error):
            publication = None
        if (allocation and allocation["allocation_status"] == "published" and publication
                and allocation["accounting_version"] == publication["accounting_version"]
                and native.get("status") == "complete"):
            try:
                recovery = _finalize_confirmed(runtime, acceptance)
            except Exception as exc:
                # Retain/native completion may commit before a lost response.
                # Leave the intent retryable; the native finalizer is idempotent
                # and never posts this confirmed overhead source again.
                _update(runtime.db_path, acceptance["request_id"], "delayed", "accounting_unavailable",
                        {"error_code": getattr(exc, "code", "") or type(exc).__name__})
                continue
            _update(runtime.db_path, acceptance["request_id"], "completed", "", {
                "document_id": document["document_id"], "native_posted": True,
                "business_date": acceptance["business_date"], "canonical_allocation": {k:v for k,v in allocation.items() if k != "lines"},
                "accounting_publication": publication, "native_publication": native,
                "native_state": "complete", "native_recovery": recovery})
            count += 1
    return {"processed_count": count}


def _finalize_confirmed(runtime, acceptance, *, prepare_guard=None, finish=None):
    """Retain only this posted source, under the same owners as native posting."""
    from packages.application.ff_pool_documents import FfPoolDocumentService, REQUESTS_TABLE, _fingerprint
    from packages.application.warehouse_functional_lock import require_warehouse_job_owner, warehouse_functional_write_lock
    require_warehouse_job_owner(runtime.runtime_dir)
    identity = acceptance["request_id"]
    if prepare_guard is None and requires_current_completion(runtime.db_path,identity):
        raise ValueError("overhead_completion_current_guard_required")
    from packages.application.storage_registry import generation_pin
    with generation_pin(runtime.runtime_dir), (Path(runtime.runtime_dir) / ".ff-pool-document-posting.lock").open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with warehouse_functional_write_lock(runtime.runtime_dir, timeout_seconds=5):
                from packages.application.fbs_accounting_runtime import writer_lock
                with (writer_lock(runtime.runtime_dir) if prepare_guard else nullcontext()):
                    guard = prepare_guard() if prepare_guard else None
                    with closing(readonly(runtime.db_path)) as conn:
                        request = conn.execute(f"SELECT {COMPLETION_REQUEST_COLUMNS} FROM {REQUESTS_TABLE} WHERE request_id=?", (identity,)).fetchone()
                        assert_native_confirmation(conn, request)
                        if request["posted_document_id"] != acceptance["document"]["document_id"]:
                            raise ValueError("confirmed_overhead_document_changed")
                    service = FfPoolDocumentService(db_path=runtime.db_path, runtime_dir=runtime.runtime_dir,
                                                   resume=False, bootstrap=False)
                    service._finalize_posted(identity, **({"completion_guard": guard} if guard else {}))
                    readback = service._verify_posted_readback(identity)
                    with closing(readonly(runtime.db_path)) as conn:
                        row = conn.execute(f"""SELECT r.state,recovery.operation_id,recovery.lifecycle_state,recovery.after_digest
                            FROM {REQUESTS_TABLE} r LEFT JOIN sheet_vitrina_v1_recovery_operations recovery
                            ON recovery.operation_id=r.recovery_operation_id WHERE r.request_id=?""", (identity,)).fetchone()
                        if (row["state"] != "complete" or row["lifecycle_state"] != "retained"
                                or row["after_digest"] != _fingerprint(readback)):
                            raise ValueError("confirmed_overhead_native_not_terminal")
                        recovery = {"operation_id": row["operation_id"], "lifecycle": row["lifecycle_state"],
                                "after_digest": row["after_digest"]}
                    if finish is not None: finish(recovery, guard)
                    return recovery
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def assert_book_closure(conn, book):
    """Check only closing-day dependencies inside the source commit transaction.

    New current-day confirmations after this cycle's cutoff belong to the next
    cycle and do not invalidate its current publication. The source transaction
    also excludes a racing acceptance while a closed book is committed.
    """
    if not conn.in_transaction:
        raise ValueError("overhead_closure_requires_source_transaction")
    if book and book.get("active"):
        closed = [d for d,p in book["state"]["periods"].items() if p["status"] == "closed"]
        if closed:
            assert_day_can_close(conn, max(closed))


def assert_native_confirmation(conn, request):
    """Private cycle exception requires the exact immutable accepted command."""
    from packages.application.ff_pool_documents import _fingerprint, FfPoolDocumentError
    assert_not_cancelled(conn, request["request_id"])
    row = conn.execute(f"SELECT * FROM {TABLE} WHERE request_id=?", (request["request_id"],)).fetchone()
    source = json.loads(row["source_json"]) if row else {}
    if (row is None or request["document_kind"] != "pool_overhead"
            or _fingerprint(source) != row["source_digest"]
            or json.loads(request["request_payload_json"]) != source["manifest"]
            or request["idempotency_epoch"] != source["feature_epoch"]
            or any(request[key] != source[key] for key in ("business_date", "source_revision", "source_sha256", "request_identity"))):
        raise FfPoolDocumentError("confirmed_overhead_source_required", "Exact confirmed overhead source required")


def stale_payment_reason(day):
    return (f"Этот платёж уже загружали {day}, но не подтвердили. "
            "Загрузите этот PDF ещё раз с прежними параметрами расхода, чтобы проверить и подтвердить его текущей датой учёта склада.")


def _completion_source(conn, identity):
    """Original posted operands, including the deterministic queue, never today's pools."""
    from decimal import Decimal
    import hashlib
    from packages.application.ff_pool_documents import REQUESTS_TABLE, DOCUMENTS_TABLE, TARGETED_RECALC_QUEUE_TABLE, _fingerprint, _json
    row = conn.execute(f'SELECT * FROM {TABLE} WHERE request_id=?', (identity,)).fetchone()
    request = conn.execute(f'SELECT {COMPLETION_REQUEST_COLUMNS} FROM {REQUESTS_TABLE} WHERE request_id=?', (identity,)).fetchone()
    if row is None or request is None or not request['posted_document_id']:
        raise ValueError('overhead_completion_source_missing')
    assert_native_confirmation(conn, request)
    document = conn.execute(f'SELECT * FROM {DOCUMENTS_TABLE} WHERE document_id=? AND request_id=?',
                            (request['posted_document_id'], identity)).fetchone()
    if document is None:
        raise ValueError('overhead_completion_document_missing')
    posted = json.loads(document['posted_manifest_json'])
    plan_manifest={k:posted[k] for k in ('contract_name','request_id','document_kind','business_date','source','feature_epoch','primary_document_id','root_document_id','documents','domain')}
    domain = posted['domain']; source = json.loads(row['source_json'])
    if (_fingerprint(posted) != document['posted_manifest_sha256']
            or request['posted_manifest_sha256'] != _fingerprint(plan_manifest)
            or posted['request_id'] != identity or posted['business_date'] != request['business_date']
            or posted['document_id'] != document['document_id']
            or row['actor'] != request['actor'] or document['actor'] != request['actor']
            or Decimal(domain['amount_rub']) != Decimal(source['manifest']['amount_rub'])
            or domain['facility_id'] != source['manifest']['facility_id'] or domain['scope'] != source['manifest']['scope']):
        raise ValueError('overhead_completion_posted_source_changed')
    lines = posted['lines']; nm_ids = sorted({int(l['nm_id']) for l in lines})
    pools = sorted({str(l['pool']) for l in lines})
    revision = _fingerprint(dict(contract='pool_overhead_targeted_publication_v1',document_id=document['document_id'],
        request_source_revision=request['source_revision'],facility_id=domain['facility_id'],pools=pools,nm_ids=nm_ids,
        basis_digest=domain['basis_digest'],amount_rub=domain['amount_rub'],posted_manifest_sha256=_fingerprint(plan_manifest)))
    stable = 'pool_overhead:' + document['document_id']
    queue_id = 'whrq_' + hashlib.sha256(_json(dict(stable_source_id=stable,source_revision=revision)).encode()).hexdigest()[:24]
    queue = conn.execute(f'SELECT * FROM {TARGETED_RECALC_QUEUE_TABLE} WHERE queue_id=?', (queue_id,)).fetchone()
    source_queues=conn.execute(f'SELECT queue_id FROM {TARGETED_RECALC_QUEUE_TABLE} WHERE stable_source_id=?',(stable,)).fetchall()
    if (len(source_queues)!=1 or queue is None or queue['status'] != 'complete' or queue['stable_source_id'] != stable
            or queue['source_revision'] != revision or queue['effective_date'] != request['business_date']
            or json.loads(queue['affected_nm_ids_json']) != nm_ids):
        raise ValueError('overhead_completion_queue_identity_changed')
    # Bind native material rows too; immutability is not replaced by a public flag.
    materials = {}
    for table in ('sheet_vitrina_v1_ff_pool_document_lines','sheet_vitrina_v1_ff_pool_document_expense_lines'):
        materials[table] = [dict(r) for r in conn.execute(f'SELECT * FROM {table} WHERE document_id=? ORDER BY rowid', (document['document_id'],))]
    if sum(Decimal(r['amount_rub']) for r in materials['sheet_vitrina_v1_ff_pool_document_expense_lines']) != Decimal(domain['amount_rub']):
        raise ValueError('overhead_completion_money_changed')
    recovery = conn.execute('SELECT * FROM sheet_vitrina_v1_recovery_operations WHERE operation_id=?', (request['recovery_operation_id'],)).fetchone()
    scope = json.loads(recovery['target_scope_json']) if recovery else {}
    if (not recovery or recovery['tier'] != 'T1' or recovery['operation_kind'] != 'ff_pool_document_posting'
            or recovery['source_digest'] != request['request_identity'] or scope.get('request_id') != identity
            or scope.get('document_kind') != 'pool_overhead' or recovery['lifecycle_state'] not in ('mutation_running','retained')
            or not str(recovery['checkpoint_digest']).startswith('sha256:')):
        raise ValueError('overhead_completion_recovery_unbound')
    expected_after=_fingerprint(dict(document_id=document['document_id'],root_document_id=document['root_document_id'],
        operation_id=document['operation_id'],manifest_sha256=document['posted_manifest_sha256']))
    if recovery['lifecycle_state']=='retained' and recovery['after_digest']!=expected_after:
        raise ValueError('overhead_completion_retained_digest_changed')
    native_state=conn.execute(f'SELECT state FROM {REQUESTS_TABLE} WHERE request_id=?',(identity,)).fetchone()[0]
    if native_state not in ('posted','replay','complete'):
        raise ValueError('overhead_completion_native_state_invalid')
    if native_state in ('replay','complete'):
        from packages.application.ff_pool_documents import WORKFLOW_EVENTS_TABLE
        if not conn.execute(f"SELECT 1 FROM {WORKFLOW_EVENTS_TABLE} WHERE action_type='facility_pool_document' AND identity=? AND stage='replay' AND status='running' LIMIT 1",(identity,)).fetchone():
            raise ValueError('overhead_completion_replay_event_unproven')
    if native_state=='complete':
        from packages.application.ff_pool_documents import WORKFLOW_EVENTS_TABLE
        events=conn.execute(f"SELECT details_json FROM {WORKFLOW_EVENTS_TABLE} WHERE action_type='facility_pool_document' AND identity=? AND stage='replay' AND status='complete'",(identity,)).fetchall()
        if recovery['lifecycle_state']!='retained' or not any(_fingerprint(json.loads(event[0]))==expected_after for event in events):
            raise ValueError('overhead_completion_native_event_unproven')
    from packages.application.fbs_snapshot_cost_sources import _documents
    native=next((d for d in _documents(conn, document_id=document['document_id'],native_only=True) if d['document_id']==document['document_id']),None)
    if native is None: raise ValueError('overhead_completion_native_document_missing')
    recovery_mutable={'lifecycle_state','state_version','next_action','after_digest','writer_state','timer_state','rollback_available','updated_at','last_heartbeat_at'}
    recovery_immutable={key:recovery[key] for key in recovery.keys() if key not in recovery_mutable}
    native_after_image=dict(document_id=document['document_id'],root_document_id=document['root_document_id'],operation_id=document['operation_id'],manifest_sha256=document['posted_manifest_sha256'])
    return dict(recovery_immutable=recovery_immutable,native_after_image=native_after_image,native_document_fingerprint=native['fingerprint'],request_id=identity,source_digest=row['source_digest'],source_json=row['source_json'],actor=row['actor'],
        posted_manifest=posted,materials=materials,recovery_operation_id=request['recovery_operation_id'],
        queue_id=queue_id,stable_source_id=stable,source_revision=revision,effective_date=queue['effective_date'],affected_nm_ids=nm_ids)


def requires_current_completion(db_path, identity):
    """A recorded cycle proof cannot be bypassed by a legacy resume call."""
    with closing(readonly(db_path)) as conn:
        row=conn.execute(f'SELECT receipt_json FROM {TABLE} WHERE request_id=?',(identity,)).fetchone() if _exists(conn) else None
        return bool(row and json.loads(row[0]).get('native_completion'))


def capture_pending_completion(runtime, *, finance_block=None):
    """Capture existing complete queue tails before this pass's native Finance."""
    from packages.application.storage_registry import StoreRegistry
    registry = StoreRegistry(runtime.runtime_dir); authority = registry.load()
    if registry.resolve('operational',manifest=authority) != Path(runtime.db_path).resolve():
        raise ValueError('overhead_completion_storage_changed')
    with closing(readonly(runtime.db_path)) as conn:
        rows = conn.execute(f"SELECT request_id FROM {TABLE} c WHERE state IN ('accepted','processing','delayed') AND {_uncancelled_sql(conn)} ORDER BY accepted_at,request_id LIMIT 100").fetchall() if _exists(conn) else []
        sources = []
        for row in rows:
            # Unposted or still queued sources belong to another bounded pass.
            from packages.application.ff_pool_documents import REQUESTS_TABLE, TARGETED_RECALC_QUEUE_TABLE
            posted = conn.execute(f'SELECT posted_document_id FROM {REQUESTS_TABLE} WHERE request_id=?', (row[0],)).fetchone()
            queue = conn.execute(f"SELECT status FROM {TARGETED_RECALC_QUEUE_TABLE} WHERE stable_source_id=?", ('pool_overhead:'+posted[0],)).fetchone() if posted and posted[0] else None
            if queue and queue[0] == 'complete': sources.append(_completion_source(conn,row[0]))
    planned_finance=None
    finance_context={}
    pending_skus=[]
    if sources:
        from datetime import date
        if finance_block is None: raise ValueError('overhead_completion_finance_owner_required')
        finance_block._pin_active_cost()
        finance_plan=finance_block.plan_stale_cost_weeks(date_from=date.fromisoformat(finance_block.shared_cost_snapshot.effective_date))
        planned_finance=finance_plan['fingerprint']
        if finance_plan['stale_week_count']==0:
            pending_skus=finance_plan.get('operator_nomenclature_sources',[])
        finance_context={key:finance_plan.get(key) for key in ('date_from','date_to','target_before_digest','target_before_image_digest','non_target_digest')}
        finance_context['source_dependency_digest']=(finance_plan.get('source_dependency') or {}).get('digest')
        finance_context['fingerprint']=planned_finance
        finance_context['cost_snapshot_version']=finance_block.shared_cost_snapshot.version_id
        finance_context['cost_snapshot_effective_date']=finance_block.shared_cost_snapshot.effective_date
    if registry.load() != authority: raise ValueError('overhead_completion_storage_changed')
    return dict(authority=authority,sources=sources,finance_plan_fingerprint=planned_finance,
                finance_plan_context=finance_context,finance_pending_skus=pending_skus)


def _completion_split_tokens(observer, identity):
    """Live attached raw fences while the guarded main writer excludes main commits."""
    return {name:int(observer.execute('PRAGMA "'+name.replace('"','""')+'".data_version').fetchone()[0])
            for name,_ in identity if name!='main'}


_WEEKLY_CANDIDATES_SQL = "SELECT week_start,week_end,raw_json FROM wb_finance_weekly_raw_rows WHERE seller_id=? AND week_end>=? AND (? IS NULL OR week_start<=?) ORDER BY week_start,report_id,rrd_id"


class _CompletionReadset:
    """Exact native SELECTs for this cohort; stream their bytes without rebuilding Finance."""
    def __init__(self, connection):
        self.connection=connection
        self.queries={}

    @property
    def in_transaction(self) -> bool:
        return self.connection.in_transaction

    def rollback(self) -> None:
        self.connection.rollback()

    def execute(self, sql, parameters=()):
        cursor=self.connection.execute(sql,parameters)
        if sql.lstrip().upper().startswith(('SELECT','PRAGMA')):
            self.queries[(sql,tuple(parameters))]=None
        return cursor

    def weekly_candidates(self, seller_id, start, end):
        from functools import partial
        from packages.application.wb_finance_weekly import _detached_weekly_raw_rows
        pages = partial(_detached_weekly_raw_rows, self.connection, seller_id=seller_id,
                        columns='week_start,week_end,raw_json', original_sql=_WEEKLY_CANDIDATES_SQL, week_bounds=(start,end))
        self.queries[(_WEEKLY_CANDIDATES_SQL,(seller_id,start,end,end))] = pages
        return pages()

    def seal(self):
        from packages.application.dependency_proof import check_deadline
        import hashlib
        digest=hashlib.sha256()
        rows=0;size=0
        for (sql,parameters),pages in self.queries.items():
            # Seal the original statement, description and row bytes in the
            # same order. The paged statement needs only its header here.
            cursor=self.connection.execute(sql if pages is None else sql+' LIMIT 0',parameters)
            encoded=json.dumps([sql,parameters,cursor.description],default=lambda value:{'sqlite_blob_hex':value.hex()},separators=(',',':')).encode()
            digest.update(encoded);size+=len(encoded)
            for row in (cursor if pages is None else pages()):
                check_deadline()
                encoded=json.dumps(list(row),ensure_ascii=False,default=lambda value:{'sqlite_blob_hex':value.hex()},separators=(',',':')).encode()+b'\n'
                digest.update(encoded);size+=len(encoded);rows+=1
        return dict(digest='sha256:'+digest.hexdigest(),rows=rows,bytes=size,queries=len(self.queries))


def complete_current_cycle(runtime, captured, *, finance_block, finance_receipt, economics_receipt, now=None, proof_budget_seconds=COMPLETION_PROOF_BUDGET_SECONDS, cohort_size=8):
    """Oldest first, bounded coherent groups, without interrupting a begun finalizer."""
    from time import monotonic
    import math
    if not isinstance(proof_budget_seconds,(int,float)) or not math.isfinite(proof_budget_seconds) or proof_budget_seconds<=0:
        raise ValueError('overhead_completion_invalid_proof_budget')
    if type(cohort_size) is not int or not 1<=cohort_size<=8:
        raise ValueError('overhead_completion_invalid_cohort_size')
    deadline=monotonic()+proof_budget_seconds
    completed=0
    sources=captured['sources']
    for offset in range(0,len(sources),cohort_size):
        if monotonic()>=deadline:break
        cohort=sources[offset:offset+cohort_size]
        from packages.application.dependency_proof import CompletionProofError
        try:
            result=_complete_cohort(runtime,{**captured,'sources':cohort},finance_block=finance_block,
                finance_receipt=finance_receipt,economics_receipt=economics_receipt,now=now,deadline=deadline)
        except CompletionProofError as exc:
            completed+=exc.processed_count or 0
            exc.processed_count=completed;exc.pending_count=len(sources)-completed
            exc.business_write_started=exc.business_write_started or completed>0
            raise
        completed+=result['processed_count']
        if result['processed_count']!=len(cohort):break
    if completed!=len(sources):
        from packages.application.dependency_proof import CompletionProofError
        error=CompletionProofError('overhead_completion_pending',classification='budget_exhausted',business_write_started=completed>0)
        error.processed_count=completed;error.pending_count=len(sources)-completed
        raise error
    return dict(processed_count=completed,pending_count=0)


def _complete_cohort(runtime, captured, *, finance_block, finance_receipt, economics_receipt, now=None, deadline=None):
    from packages.application.dependency_proof import CompletionProofError
    state={'business_write_started':False,'completed_count':0}
    try:
        return _complete_cohort_proof(runtime,captured,finance_block=finance_block,finance_receipt=finance_receipt,
            economics_receipt=economics_receipt,now=now,deadline=deadline,write_state=state)
    except CompletionProofError as exc:
        exc.business_write_started=state['business_write_started']
        exc.processed_count=state['completed_count']
        raise
    except ValueError as exc:
        error=CompletionProofError('overhead_completion_unproven',business_write_started=state['business_write_started'])
        error.processed_count=state['completed_count']
        raise error from exc


def _unchanged_finance_mismatch(conn, pending, receipt, observed):
    """Only the exact SKU acknowledgements made by this plan may disappear."""
    from packages.application.operator_nomenclature import unchanged_finance_acks_match
    from packages.application.wb_finance_weekly import stale_cost_plan_fingerprint

    if (receipt.get('weeks')!=[] or type(receipt.get('recalculated_week_count')) is not int
            or receipt['recalculated_week_count']!=0):
        return 'recalculated_weeks'
    if (receipt.get('operator_nomenclature_acks',[])!=[s['operation_id'] for s in pending]
            or 'operator_nomenclature_sources' in observed):
        return 'nomenclature_ack'
    if not pending:
        return None if receipt['fingerprint']==observed['fingerprint'] else 'zero_stale_plan'

    # Reconstruct the entire signed input from the live, zero-stale plan.
    # Never drop pending work from either side of the comparison.
    original=dict(observed)
    after=original.pop('fingerprint')
    if stale_cost_plan_fingerprint(original)!=after:
        return 'zero_stale_plan'
    original['operator_nomenclature_sources']=pending
    original['fingerprint']=stale_cost_plan_fingerprint(original)
    if (original['fingerprint']!=receipt['fingerprint']
            or type(receipt.get('checked_week_count')) is not int
            or receipt['checked_week_count']!=observed['checked_week_count']
            or receipt.get('non_target_digest_before')!=observed['non_target_digest']
            or receipt.get('non_target_digest_after')!=observed['non_target_digest']):
        return 'zero_stale_plan'
    if not unchanged_finance_acks_match(conn,original):
        return 'nomenclature_ack'
    return None


def _complete_cohort_proof(runtime, captured, *, finance_block, finance_receipt, economics_receipt, now=None, deadline=None, write_state):
    """One coherent bounded cohort proof, then short guarded native handoffs."""
    from contextlib import ExitStack
    from packages.application.dependency_proof import DependencyProof, CompletionProofError, readonly_deadline, check_deadline, DetachedReadConnection, verify_registry_rows
    from datetime import date
    from packages.application import fbs_accounting_runtime as accounting
    from packages.application.fbs_overhead_presentation import OverheadAccountingView
    from packages.application.ff_pool_documents import TARGETED_RECALC_QUEUE_TABLE
    from packages.application.wb_finance_weekly import _nomenclature_identity_index, _resolve_finance_nm_id, _operation_date
    from packages.application.warehouse_functional_lock import require_warehouse_job_owner
    require_warehouse_job_owner(runtime.runtime_dir)
    if not captured['sources']: return dict(processed_count=0)
    failed = next((reason for condition, reason in (
        (finance_receipt.get('fingerprint') != captured['finance_plan_fingerprint'], 'fingerprint'),
        (finance_receipt.get('status') not in ('applied','already_current'), 'status'),
        (finance_receipt.get('non_target_preserved') is not True, 'non_target'),
        (type(finance_receipt.get('post_verify_stale_week_count')) is not int
         or finance_receipt['post_verify_stale_week_count'] != 0, 'stale_weeks'),
        (finance_receipt.get('source_advanced_after_apply') is True, 'source_advanced'),
    ) if condition), None)
    if failed:
        error=CompletionProofError('overhead_completion_finance_unproven')
        error.before_vector_digest=captured.get('finance_plan_fingerprint')
        error.after_vector_digest=finance_receipt.get('fingerprint')
        error.finance_handoff=dict(
            failed_condition=failed, captured=captured.get('finance_plan_context') or {},
            # Native receipts do not currently expose their period bounds or
            # target-before image. Preserve missing fields as unknown, never
            # substitute the captured plan as evidence of the applied plan.
            applied={key:finance_receipt.get(key) for key in (
                'fingerprint','date_from','date_to','target_before_digest','target_before_image_digest',
                'accounting_version','accounting_version_before','accounting_version_unchanged',
                'planned_non_target_digest','non_target_digest_before','non_target_digest_after','target_image_digest',
                'status','post_verify_stale_week_count','source_advanced_after_apply','non_target_preserved')},
            observed_after=dict(
                cost_snapshot_version=getattr(finance_block.shared_cost_snapshot,'version_id',None),
                cost_snapshot_effective_date=getattr(finance_block.shared_cost_snapshot,'effective_date',None)),
            applied_source_dependency_digest=(finance_receipt.get('source_dependency') or {}).get('digest'),
            post_source_dependency_digest=(finance_receipt.get('post_source_dependency') or {}).get('digest'))
        raise error
    completed=0
    with ExitStack() as scope:
        proof_budget=ExitStack()
        scope.push(proof_budget)
        proof_budget.enter_context(readonly_deadline(None,deadline))
        authority=[]
        observer=scope.enter_context(closing(finance_block._connect_stale_cost_plan(storage_authority=authority,proof_read=True)))
        registry=finance_block.store_registry
        if authority != [captured['authority']] or registry.load()!=captured['authority']:
            raise ValueError('overhead_completion_storage_changed')
        identity=finance_block._sqlite_persistent_identity(observer)
        def files_identity(connection):
            return tuple((name,path,Path(path).stat().st_dev,Path(path).stat().st_ino) for name,path in finance_block._sqlite_persistent_identity(connection))
        files=files_identity(observer)
        # BEFORE every scope/source read, on this same live, non-transactional observer.
        dependencies=DependencyProof.capture(observer)
        before=finance_block._sqlite_data_version_token(observer)
        book_observer=scope.enter_context(closing(sqlite3.connect(accounting.path(runtime.runtime_dir).as_uri()+'?mode=ro',uri=True)))
        book_observer.execute('PRAGMA query_only=ON')
        book_before=finance_block._sqlite_data_version_token(book_observer)
        from packages.application.business_data_schedule_profile import load_selector
        policy_selector=load_selector(Path(runtime.runtime_dir))
        book_identity=finance_block._sqlite_persistent_identity(book_observer)
        book_files=files_identity(book_observer)
        scope.push(proof_budget) # Also covers partial deadline-context entry before either connection closes.
        proof_budget.enter_context(readonly_deadline(observer,deadline))
        proof_budget.enter_context(readonly_deadline(book_observer,deadline))
        detached=DetachedReadConnection(observer)
        book,version=accounting.load_detached(runtime.runtime_dir,book_observer)
        from packages.application.vitrina_last_known_cost import approved_reporting_snapshot
        observed=dependencies.observe()
        observed.__enter__()
        scope.callback(observed.__exit__, None, None, None)
        verify_registry_rows(detached,registry,captured['authority'])
        finance_block._shared_cost_snapshot=approved_reporting_snapshot(accounting.load_shared(runtime.runtime_dir,bound_book=(book,version)),detached,runtime_dir=runtime.runtime_dir)
        finance_block._canonical_cost_snapshot_connection=None
        finance_block._nomenclature_cache_connection=None
        plan=finance_block._plan_stale_cost_weeks_in_connection(detached,
            date_from=date.fromisoformat(finance_block.shared_cost_snapshot.effective_date),date_to=None)
        if plan['stale_week_count']!=0: raise ValueError('overhead_completion_finance_stale')
        reads=_CompletionReadset(detached)
        aliases,ambiguous,_,_=_nomenclature_identity_index(reads)
        nm_ids=sorted({str(nm) for frozen in captured['sources'] for nm in frozen['affected_nm_ids']})
        # The provider's operation date need not lie inside its report week.
        # Use the exact native planner's candidate bounds, then native dates below.
        date_from,date_to=plan['date_from'],plan['date_to']
        # All candidate rows use the native Python resolver. SQL casts/trim must
        # never suppress noncanonical IDs or rows whose aliases can change.
        keys=set()
        for row in reads.weekly_candidates(finance_block.seller_id,date_from,date_to):
            check_deadline()
            operation=json.loads(row['raw_json'])
            nm,_,problem=_resolve_finance_nm_id(operation,alias_to_nm=aliases,ambiguous_aliases=ambiguous)
            if problem:
                from decimal import Decimal
                if str(operation.get('docTypeName') or '').casefold() in {'продажа','возврат'} and Decimal(str(operation.get('quantity') or 0))!=0:
                    raise ValueError('overhead_completion_finance_scope_unknown')
                continue
            day,day_source=_operation_date(operation,date.fromisoformat(row['week_start']))
            for frozen in captured['sources']:
                if str(nm) not in {str(n) for n in frozen['affected_nm_ids']}: continue
                if day.isoformat()>=frozen['effective_date']:
                    keys.add((finance_block.seller_id,str(row['week_start']),str(row['week_end'])))
        image=dict(source=finance_block._finance_source_dependency_fingerprint(reads,target_keys=keys,force_reload=True),
            target_digest=finance_block._json_digest(finance_block._finance_target_images(reads,keys)))
        if finance_receipt['status']=='already_current':
            failed=_unchanged_finance_mismatch(detached,captured['finance_pending_skus'],finance_receipt,plan)
            if failed:
                error=CompletionProofError('overhead_completion_finance_unproven')
                error.before_vector_digest=captured['finance_plan_fingerprint']
                error.after_vector_digest=plan['fingerprint']
                error.finance_handoff=dict(failed_condition=failed,captured=captured['finance_plan_context'],
                    applied={'fingerprint':finance_receipt['fingerprint'],'status':finance_receipt['status']},
                    observed_after={'fingerprint':plan['fingerprint'],'non_target_digest':plan['non_target_digest'],
                                    'source_dependency_digest':plan['source_dependency']['digest']})
                raise error
        else:
            targets={(finance_block.seller_id,str(w['week_start']),str(w['week_end'])) for w in finance_receipt.get('weeks',[])}
            actual=finance_block._finance_source_dependency_fingerprint(detached,target_keys=targets,force_reload=True)
            if (not targets or finance_receipt.get('source_dependency')!=actual
                    or finance_receipt.get('post_source_dependency')!=actual
                    or finance_receipt.get('target_image_digest')!=finance_block._json_digest(finance_block._finance_target_images(detached,targets))):
                raise ValueError('overhead_completion_finance_foreign')
        publication=accounting.current_publication_receipt(runtime,now=now,connection=detached,bound_book=(book,version))
        if (not publication or economics_receipt.get('accounting_publication')!=publication
                or finance_receipt.get('accounting_version')!=publication['accounting_version']
                or finance_receipt.get('accounting_version_before')!=publication['accounting_version']
                or finance_receipt.get('accounting_version_unchanged') is not True):
            raise ValueError('overhead_completion_economics_foreign')
        # Seal Ready's actual bytes without re-parsing/re-rendering all cells at each handoff.
        reads.execute('SELECT p.operation_id,p.attempt_id,p.after_digest,p.book_version,p.state,p.ready_required,ready.plan_json,current.bundle_version FROM sheet_vitrina_v1_ready_publications p JOIN sheet_vitrina_v1_ready_snapshots ready ON ready.bundle_version=p.bundle_version AND ready.as_of_date=p.as_of_date JOIN registry_upload_current_state current ON current.bundle_version=ready.bundle_version AND current.slot=1 WHERE p.operation_id=? AND p.attempt_id=?',
            (publication['operation_id'],publication['attempt_id'])).fetchall()
        allocations={}
        with closing(readonly(runtime.db_path)) as conn:
            for frozen in captured['sources']:
                if _completion_source(conn,frozen['request_id'])!=frozen:raise ValueError('overhead_completion_source_changed')
                acceptance=_public(conn,conn.execute(f'SELECT * FROM {TABLE} WHERE request_id=?',(frozen['request_id'],)).fetchone())
                allocation=OverheadAccountingView(runtime.runtime_dir,runtime.db_path,now=now,bound_book=(book,version)).resolve(
                    acceptance['summary'],day=acceptance['business_date'],document_id=acceptance['document']['document_id'],posted=True)
                if (version!=publication['accounting_version'] or book['state']['periods'].get(frozen['effective_date'],{}).get('applied_documents',{}).get(frozen['posted_manifest']['document_id'])!=frozen['native_document_fingerprint']):
                    raise ValueError('overhead_completion_dated_document_changed')
                if not allocation or allocation['allocation_status']!='published' or allocation['accounting_version']!=version:
                    raise ValueError('overhead_completion_allocation_unproven')
                allocations[frozen['request_id']]=allocation
        seal=reads.seal()
        observed.__exit__(None,None,None)
        dependency_receipt=dependencies.seal()
        proof_budget.close()
        if book_before!=finance_block._sqlite_data_version_token(book_observer):
            raise CompletionProofError('overhead_completion_book_changed')
        def refresh_fence(connection=observer):
            if (registry.load()!=captured['authority'] or load_selector(Path(runtime.runtime_dir))!=policy_selector or files_identity(observer)!=files
                    or files_identity(book_observer)!=book_files
                    or finance_block._sqlite_data_version_token(book_observer)!=book_before):
                raise CompletionProofError('overhead_completion_authority_changed',classification='authority_changed')
            dependencies.assert_current(connection)
        for frozen in captured['sources']:
            from time import monotonic
            if deadline is not None and monotonic()>=deadline:break
            from packages.application.operator_ff_overhead_completion_state import NativeProgressFence
            progress=NativeProgressFence(frozen)
            transactions={}
            transaction_images={}
            transaction_stages={}
            def prepare_connection(conn, *, stage='readback'):
                if conn.in_transaction:
                    raise CompletionProofError('overhead_completion_prepare_before_begin_required')
                paths={str(Path(r[2]).resolve()) for r in conn.execute('PRAGMA database_list') if r[1]!='temp'}
                wanted=[store['path'] for store in dependencies.stores.values()]+[str(accounting.path(runtime.runtime_dir))]
                for index,path in enumerate(dict.fromkeys(wanted)):
                    if path not in paths:
                        conn.execute('ATTACH DATABASE ? AS completion_reservation_'+str(index),(Path(path).as_uri()+'?mode=rw',))
                        paths.add(path)
                conn.execute('CREATE TEMP TABLE IF NOT EXISTS completion_transaction_nonce(token TEXT)')
                transaction_stages[conn]=stage
            def guard(conn=None, *, begin=False, initial_changes=None, transaction=None):
                if conn is None:
                    refresh_fence()
                    with closing(readonly(runtime.db_path)) as opened:
                        if progress.expected is not None:progress.check(opened)
                        if _completion_source(opened,frozen['request_id'])!=frozen:
                            raise CompletionProofError('overhead_completion_source_changed',classification='immutable_source_changed')
                    return
                writer=bool(conn.in_transaction and conn.execute('PRAGMA query_only').fetchone()[0]!=1)
                if begin:
                    if not writer or initial_changes!=conn.total_changes:
                        raise CompletionProofError('overhead_completion_pre_dml_fence_required')
                    from uuid import uuid4
                    transaction=uuid4().hex
                    transactions[conn]=transaction
                    transaction_images[conn]=progress.begin(conn,transaction_stages.get(conn,'readback'))
                    conn.execute('DELETE FROM completion_transaction_nonce')
                    conn.execute('INSERT INTO completion_transaction_nonce VALUES(?)',(transaction,))
                elif writer:
                    nonce=conn.execute('SELECT token FROM completion_transaction_nonce').fetchone()
                    if (transaction is None or transactions.get(conn)!=transaction or nonce is None or nonce[0]!=transaction):
                        raise CompletionProofError('overhead_completion_transaction_unbound')
                refresh_fence(conn)
                if _completion_source(conn,frozen['request_id'])!=frozen:
                    raise CompletionProofError('overhead_completion_source_changed',classification='immutable_source_changed')
                if writer and not begin:
                    progress.finish(conn,transaction_stages.get(conn,'readback'),transaction_images.pop(conn))
                    conn.execute('DELETE FROM completion_transaction_nonce')
                    transactions.pop(conn,None)
                return transaction
            guard.prepare_connection=prepare_connection
            def prepare_guard():
                guard() # Expensive streaming outside any operational writer.
                from packages.application.storage_registry import manifest_payload
                from packages.application.wb_finance_weekly import CLASSIFIER_VERSION, COST_METHOD_VERSION, PROFIT_METHOD_VERSION
                proof=dict(classifier_version=CLASSIFIER_VERSION,cost_policy_version=COST_METHOD_VERSION,profit_method_version=PROFIT_METHOD_VERSION,contract='confirmed_overhead_native_completion_v3',dependency_proof=dependency_receipt,source=frozen,allocation=allocations[frozen['request_id']],
                    storage_authority={**manifest_payload(captured['authority']),'implicit':captured['authority'].implicit},
                    storage_manifest_sha256=captured['authority'].manifest_sha256,accounting_publication=publication,economics_publication=economics_receipt,
                    finance_publication=dict(receipt=finance_receipt,zero_stale_plan_fingerprint=plan['fingerprint'],applicable_weeks=sorted(keys),cohort_seal=seal,**image))
                progress.bind_proof(proof,finance_receipt['fingerprint'])
                with closing(registry.connect('operational',mode='rw',operation='operator_overhead_completion',manifest=captured['authority'])) as writer:
                    prepare_connection(writer,stage='S1')
                    initial_changes=writer.total_changes
                    writer.execute('BEGIN IMMEDIATE')
                    try:
                        transaction=guard(writer,begin=True,initial_changes=initial_changes)
                        write_state['business_write_started']=True
                        changed=writer.execute(f"UPDATE {TARGETED_RECALC_QUEUE_TABLE} SET economics_status='complete',economics_finished_at=?,economics_error='',finance_status='complete',finance_finished_at=?,finance_error='',finance_source_fingerprint=? WHERE queue_id=? AND stable_source_id=? AND source_revision=? AND effective_date=? AND affected_nm_ids_json=? AND status='complete'",
                            (datetime.now(timezone.utc).isoformat(),datetime.now(timezone.utc).isoformat(),finance_receipt['fingerprint'],frozen['queue_id'],frozen['stable_source_id'],frozen['source_revision'],frozen['effective_date'],json.dumps(frozen['affected_nm_ids'],separators=(',',':')))).rowcount
                        if changed!=1:raise ValueError('overhead_completion_queue_cas_failed')
                        writer.execute(f'UPDATE {TABLE} SET receipt_json=? WHERE request_id=? AND source_digest=?',
                            (json.dumps(dict(native_completion=proof),ensure_ascii=False),frozen['request_id'],frozen['source_digest']))
                        guard(writer,transaction=transaction);writer.commit()
                    except BaseException:writer.rollback();raise
                return guard
            with closing(readonly(runtime.db_path)) as conn:
                acceptance=_public(conn,conn.execute(f'SELECT * FROM {TABLE} WHERE request_id=?',(frozen['request_id'],)).fetchone())
            def finish(recovery,guard):
                with closing(readonly(runtime.db_path)) as conn:
                    receipt=json.loads(conn.execute(f'SELECT receipt_json FROM {TABLE} WHERE request_id=?',(frozen['request_id'],)).fetchone()[0])
                receipt.update(native_state='complete',native_recovery=recovery,native_posted=True,document_id=acceptance['document']['document_id'])
                _update(runtime.db_path,frozen['request_id'],'completed','',receipt,guard=guard)
            _finalize_confirmed(runtime,acceptance,prepare_guard=prepare_guard,finish=finish)
            completed+=1
            write_state['completed_count']=completed
    return dict(processed_count=completed)
