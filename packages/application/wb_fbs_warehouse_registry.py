"""Official WB seller-warehouse discovery, stock readback and exact binding.

This contour is deliberately independent from the five-minute order collector.
It writes only append-only observation/workflow evidence.  WB-declared stock is
reconciliation evidence and never creates a facility, inventory document,
movement, physical quantity, capital, WAC or zero assumption.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Mapping

from packages.adapters.wb_content import (
    HttpBackedWbContentSource,
    WbContentCatalogSnapshot,
)
from packages.adapters.wb_fbs_orders import HttpBackedWbFbsOrdersSource, stock_integer
from packages.application.ff_pool_foundation import BALANCES_TABLE, FACILITIES_TABLE
from packages.application.wb_fbs_mapping_evidence import (
    effective_mapping_official_evidence,
    ensure_wb_fbs_mapping_evidence_schema,
    latest_mapping_evidence_version,
)
from packages.application.wb_fbs_orders import (
    WAREHOUSE_MAPPINGS_TABLE,
    ensure_wb_fbs_orders_schema,
)


CONTRACT_NAME = "wb_fbs_warehouse_registry_readback_v1"
REGISTRY_RUNS_TABLE = "sheet_vitrina_v1_wb_fbs_warehouse_registry_runs"
REGISTRY_ROWS_TABLE = "sheet_vitrina_v1_wb_fbs_warehouse_registry_rows"
STOCK_RUNS_TABLE = "sheet_vitrina_v1_wb_fbs_stock_snapshot_runs"
STOCK_ROWS_TABLE = "sheet_vitrina_v1_wb_fbs_stock_snapshot_rows"
CANDIDATE_OBSERVATIONS = "sheet_vitrina_v1_wb_fbs_candidate_observations"
BINDING_REQUESTS_TABLE = "sheet_vitrina_v1_wb_fbs_binding_requests"
BINDING_CONFIRMATIONS_TABLE = "sheet_vitrina_v1_wb_fbs_binding_confirmations"
MAX_STOCK_CHUNK = 1000
COMPLETE_CATALOG_OMISSION_ZERO_POLICY = (
    "complete_catalog_stable_http200_omission_zero_v1"
)
STABILITY_KEYS = ('registry_stable', 'catalog_stable', 'warehouse_scope_stable', 'stock_sources_stable')
FBS_FAILURE_REASONS = frozenset({
    'initial_stock_request_failed', 'confirmation_stock_request_failed',
    'initial_stock_read_incomplete', 'confirmation_stock_read_incomplete',
    'stock_amount_changed', 'stock_provenance_changed', 'stock_identity_changed',
    'stock_digest_changed', 'stock_sources_unstable', 'registry_changed',
    'catalog_changed', 'warehouse_scope_changed', 'generation_incomplete',
    'generation_acquisition_failed',
    'new_generation_missing', 'generation_binding_mismatch',
    'duplicate_stock_identity', 'official_fbs_timeout',
})
MAX_CONFIRMATION_PROOFS = 8



CATALOG_IDENTITY_POLICY = 'nm_id_chrt_id_v1'
CATALOG_DESCRIPTION_FIELDS = ('title', 'vendor_code', 'subject_name', 'updated_at', 'barcodes')
MAX_CATALOG_CHANGES = 10
MAX_CATALOG_CHRT_IDS = 20


def _catalog_identity(snapshot):
    # Full catalog membership is still protected; presentation is evidence only.
    return sorted(({'nm_id': card.nm_id, 'chrt_ids': sorted(card.chrt_ids)}
                   for card in snapshot.cards), key=lambda row: (row['nm_id'] or 0, row['chrt_ids']))


def _catalog_comparison(first, second, first_scope, second_scope):
    before = {card.nm_id: card for card in first.cards}
    after = {card.nm_id: card for card in second.cards}
    changes = []
    identity_count = description_count = 0
    # Bounded persisted evidence, but comparison/counting covers every card.
    for nm_id in sorted(before.keys() | after.keys(), key=lambda value: value or 0):
        a, b = before.get(nm_id), after.get(nm_id)
        fields = ['membership'] if a is None or b is None else []
        old_ids, new_ids = sorted(a.chrt_ids) if a else [], sorted(b.chrt_ids) if b else []
        if old_ids != new_ids:
            fields.append('chrt_ids')
        if a is not None and b is not None:
            fields.extend(key for key in CATALOG_DESCRIPTION_FIELDS
                          if (sorted(getattr(a, key)) if key == 'barcodes' else getattr(a, key))
                          != (sorted(getattr(b, key)) if key == 'barcodes' else getattr(b, key)))
        if not fields:
            continue
        identity = 'membership' in fields or 'chrt_ids' in fields
        identity_count += int(identity)
        description_count += int(any(key in CATALOG_DESCRIPTION_FIELDS for key in fields))
        changes.append({'nm_id': nm_id, 'fields': fields, 'identity_changed': identity,
                        'before_present': a is not None, 'after_present': b is not None,
                        'before_chrt_ids': old_ids[:MAX_CATALOG_CHRT_IDS],
                        'after_chrt_ids': new_ids[:MAX_CATALOG_CHRT_IDS],
                        'before_chrt_count': len(old_ids), 'after_chrt_count': len(new_ids),
                        'chrt_ids_truncated': max(len(old_ids), len(new_ids)) > MAX_CATALOG_CHRT_IDS})
    # Identity changes cannot be crowded out by cosmetic changes in a large catalog.
    changes.sort(key=lambda row: (not row['identity_changed'], row['nm_id'] or 0))
    old_scope = set(first_scope.get('requested_nm_ids', []))
    new_scope = set(second_scope.get('requested_nm_ids', []))
    added, removed = sorted(new_scope - old_scope), sorted(old_scope - new_scope)
    old_items = {r['nm_id']: r for r in first_scope.get('requested_items', [])}
    new_items = {r['nm_id']: r for r in second_scope.get('requested_items', [])}
    scope_changes = [{'nm_id': nm, 'fields': [key for key in ('is_active', 'is_hidden')
                     if old_items[nm][key] != new_items[nm][key]]}
                     for nm in sorted(old_items.keys() & new_items.keys()) if old_items[nm] != new_items[nm]]
    return {'policy': CATALOG_IDENTITY_POLICY,
            'before_complete': bool(first_scope.get('complete')),
            'after_complete': bool(second_scope.get('complete')),
            'requested_state_change_count': len(scope_changes),
            'requested_state_changes': scope_changes[:MAX_CATALOG_CHANGES],
            'requested_state_changes_truncated': len(scope_changes) > MAX_CATALOG_CHANGES,
            'before_identity_digest': _fingerprint(_catalog_identity(first)),
            'after_identity_digest': _fingerprint(_catalog_identity(second)),
            'before_source_digest': first.source_digest, 'after_source_digest': second.source_digest,
            'before_scope_digest': first_scope.get('scope_digest'),
            'after_scope_digest': second_scope.get('scope_digest'),
            'identity_change_count': identity_count, 'description_change_count': description_count,
            'change_count': len(changes), 'changes_truncated': len(changes) > MAX_CATALOG_CHANGES,
            'changes': changes[:MAX_CATALOG_CHANGES],
            'requested_added_count': len(added), 'requested_removed_count': len(removed),
            'requested_added_nm_ids': added[:MAX_CATALOG_CHANGES],
            'requested_removed_nm_ids': removed[:MAX_CATALOG_CHANGES],
            'requested_changes_truncated': max(len(added), len(removed)) > MAX_CATALOG_CHANGES}


def _safe_catalog_comparison(value):
    """Cycle receipts expose bounded IDs/field names, never arbitrary provider text."""
    import re
    if not isinstance(value, dict) or value.get('policy') != CATALOG_IDENTITY_POLICY:
        return None
    result = {'policy': CATALOG_IDENTITY_POLICY}
    for key in ('before_identity_digest', 'after_identity_digest', 'before_source_digest',
                'after_source_digest', 'before_scope_digest', 'after_scope_digest'):
        v = value.get(key)
        if isinstance(v, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', v):
            result[key] = v
    for key in ('identity_change_count', 'description_change_count', 'change_count',
                'requested_added_count', 'requested_removed_count', 'requested_state_change_count'):
        v = value.get(key)
        if type(v) is int and 0 <= v <= 2**63 - 1:
            result[key] = v
    for key in ('changes_truncated', 'requested_changes_truncated', 'requested_state_changes_truncated',
                'before_complete', 'after_complete'):
        if type(value.get(key)) is bool:
            result[key] = value[key]
    def ids(raw, limit):
        return [v for v in raw[:limit] if type(v) is int and 0 < v <= 2**63 - 1] if isinstance(raw, list) else []
    for key in ('requested_added_nm_ids', 'requested_removed_nm_ids'):
        result[key] = ids(value.get(key), MAX_CATALOG_CHANGES)
    result['requested_state_changes'] = []
    raw_states = value.get('requested_state_changes')
    for row in raw_states[:MAX_CATALOG_CHANGES] if isinstance(raw_states, list) else []:
        if not isinstance(row, dict) or not ids([row.get('nm_id')], 1):
            continue
        fields = row.get('fields')
        result['requested_state_changes'].append({'nm_id': row['nm_id'], 'fields':
            [v for v in fields[:4] if isinstance(v, str) and v in ('is_active', 'is_hidden')]
            if isinstance(fields, list) else []})
    result['changes'] = []
    raw = value.get('changes')
    for row in raw[:MAX_CATALOG_CHANGES] if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        item = {}
        for key in ('nm_id', 'before_chrt_count', 'after_chrt_count'):
            v = row.get(key)
            if type(v) is int and 0 <= v <= 2**63 - 1:
                item[key] = v
        for key in ('identity_changed', 'before_present', 'after_present', 'chrt_ids_truncated'):
            if type(row.get(key)) is bool:
                item[key] = row[key]
        for key in ('before_chrt_ids', 'after_chrt_ids'):
            item[key] = ids(row.get(key), MAX_CATALOG_CHRT_IDS)
        fields = row.get('fields')
        item['fields'] = [v for v in fields[:16] if isinstance(v, str)
                          and v in (*CATALOG_DESCRIPTION_FIELDS, 'membership', 'chrt_ids')] if isinstance(fields, list) else []
        result['changes'].append(item)
    return result


def _stock_confirmation_proofs(first_runs, confirmation_runs):
    """Bounded metadata only; leave source acceptance and its digests untouched."""
    proofs = []
    for first, second in zip(first_runs[:MAX_CONFIRMATION_PROOFS], confirmation_runs[:MAX_CONFIRMATION_PROOFS]):
        reasons = []
        if not first.get('complete'):
            reasons.append('initial_stock_request_failed' if first.get('status') == 'failed' else 'initial_stock_read_incomplete')
        if not second.get('complete'):
            reasons.append('confirmation_stock_request_failed' if second.get('status') == 'failed' else 'confirmation_stock_read_incomplete')
        reasons.extend(r['failure_reason_code'] for r in (first, second)
            if r.get('failure_reason_code') in {'duplicate_stock_identity', 'official_fbs_timeout'})
        before = {r['chrt_id']: r for r in first.get('rows', [])}
        after = {r['chrt_id']: r for r in second.get('rows', [])}
        comparable = bool(first.get('complete') and second.get('complete'))
        common = before.keys() & after.keys() if comparable else set()
        amounts = sum(before[k]['amount'] != after[k]['amount'] for k in common)
        provenance = sum(before[k]['provenance'] != after[k]['provenance'] for k in common)
        identity_keys = (before.keys() ^ after.keys()) | {
            k for k in common if before[k]['nm_id'] != after[k]['nm_id']} if comparable else set()
        identities = len(identity_keys)
        changed = sorted(identity_keys | {k for k in common
            if before[k]['amount'] != after[k]['amount'] or before[k]['provenance'] != after[k]['provenance']})
        if comparable:
            reasons.extend(code for code, count in (
                ('stock_amount_changed', amounts), ('stock_provenance_changed', provenance),
                ('stock_identity_changed', identities)) if count)
            if first.get('source_digest') != second.get('source_digest') and not reasons:
                reasons.append('stock_digest_changed')
        proofs.append({'seller_warehouse_id': first['seller_warehouse_id'],
            'first_complete': bool(first.get('complete')), 'confirmation_complete': bool(second.get('complete')),
            'first_digest': first.get('source_digest'), 'confirmation_digest': second.get('source_digest'),
            'reason_codes': reasons, 'amount_change_count': amounts,
            'provenance_change_count': provenance, 'identity_change_count': identities,
            'changed_identity_count': len(changed), 'changed_identities_truncated': len(changed) > 10,
            'changed_identities': [{'chrt_id': k, 'nm_id': (before.get(k) or after[k])['nm_id']}
                for k in changed[:10]]})
    return proofs


def fbs_generation_failure(latest, reason_code='generation_incomplete'):
    """Whitelist a saved generation proof before exposing it in a cycle receipt."""
    import re
    latest = dict(latest) if latest is not None else {}
    def integer(value):
        return value if type(value) is int and 0 <= value <= 2**63 - 1 else None
    def hashed(value):
        return value if isinstance(value, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', value) else None
    def reasons(value):
        return sorted({v for v in value[:32] if isinstance(v, str) and v in FBS_FAILURE_REASONS}) if isinstance(value, list) else []
    try:
        scope = json.loads(latest.get('catalog_scope_json') or '{}')
    except (ValueError, TypeError):
        scope = {}
    scope = scope if isinstance(scope, dict) else {}
    raw_stability = scope.get('stability', {})
    stability = {k: raw_stability[k] for k in STABILITY_KEYS
        if isinstance(raw_stability, dict) and type(raw_stability.get(k)) is bool}
    details = scope.get('generation_diagnostics', {})
    details = details if isinstance(details, dict) else {}
    reason_code = reason_code if isinstance(reason_code, str) and reason_code in FBS_FAILURE_REASONS else 'generation_incomplete'
    codes = [reason_code]
    if reason_code == 'generation_incomplete':
        codes = reasons(details.get('reason_codes'))
        codes.extend(code for key, code in zip(STABILITY_KEYS, (
            'registry_changed', 'catalog_changed', 'warehouse_scope_changed', 'stock_sources_unstable'))
            if stability.get(key) is False and code not in codes)
    proofs = []
    raw = details.get('stock_confirmations', [])
    for proof in raw[:MAX_CONFIRMATION_PROOFS] if isinstance(raw, list) else []:
        if not isinstance(proof, dict):
            continue
        safe = {'reason_codes': reasons(proof.get('reason_codes'))}
        for key in ('seller_warehouse_id', 'amount_change_count', 'provenance_change_count', 'identity_change_count', 'changed_identity_count'):
            value = integer(proof.get(key))
            if value is not None:
                safe[key] = value
        for key in ('first_complete', 'confirmation_complete', 'changed_identities_truncated'):
            if type(proof.get(key)) is bool:
                safe[key] = proof[key]
        for key in ('first_digest', 'confirmation_digest'):
            value = hashed(proof.get(key))
            if value is not None:
                safe[key] = value
        changes = proof.get('changed_identities', [])
        safe['changed_identities'] = [{k: v for k in ('chrt_id', 'nm_id')
            if (v := integer(item.get(k))) is not None}
            for item in changes[:10] if isinstance(item, dict)] if isinstance(changes, list) else []
        proofs.append(safe)
    run_id = latest.get('run_id')
    amount_only = (reason_code == 'generation_incomplete' and latest.get('status') == 'partial'
        and latest.get('complete') == 0 and details.get('stock_amount_only') is True
        and codes == ['stock_amount_changed', 'stock_sources_unstable'])
    return {'error_code': 'fbs_new_complete_generation_missing',
        **({'stock_amount_only': True} if amount_only else {}),
        'reason_code': reason_code,
        'reason_codes': codes or ['generation_incomplete'],
        'registry_run_id': run_id if isinstance(run_id, str) and re.fullmatch(r'fbsreg_[0-9a-f]{28}', run_id) else None,
        'registry_run_sequence': integer(latest.get('run_sequence')),
        'stability': stability, 'stock_confirmations': proofs,
        'stock_confirmation_count': integer(details.get('stock_confirmation_count')),
        'catalog_comparison': _safe_catalog_comparison(details.get('catalog_comparison'))}


class WbFbsWarehouseRegistryError(ValueError):
    def __init__(
        self, code: str, message: str, *, details: Any = None, http_status: int = 422
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.details = details
        self.http_status = int(http_status)


class _DuplicateStockIdentity(ValueError):
    pass


def ensure_wb_fbs_warehouse_registry_schema(conn: sqlite3.Connection) -> None:
    ensure_wb_fbs_orders_schema(conn)
    conn.executescript(
        f"""
        CREATE TABLE IF NOT EXISTS {REGISTRY_RUNS_TABLE}(
            run_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL CHECK(status IN ('success','partial','failed')),
            complete INTEGER NOT NULL CHECK(complete IN (0,1)),
            started_at TEXT NOT NULL,
            completed_at TEXT NOT NULL,
            warehouse_count INTEGER NOT NULL CHECK(warehouse_count>=0),
            office_count INTEGER NOT NULL CHECK(office_count>=0),
            source_digest TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT '' CHECK(length(error)<=1000)
        );
        CREATE INDEX IF NOT EXISTS wb_fbs_registry_runs_recent
        ON {REGISTRY_RUNS_TABLE}(run_sequence DESC);
        CREATE TRIGGER IF NOT EXISTS wb_fbs_registry_runs_no_update
        BEFORE UPDATE ON {REGISTRY_RUNS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS registry runs are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_registry_runs_no_delete
        BEFORE DELETE ON {REGISTRY_RUNS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS registry runs are append-only'); END;

        CREATE TABLE IF NOT EXISTS {CANDIDATE_OBSERVATIONS}(
            registry_run_id TEXT PRIMARY KEY REFERENCES {REGISTRY_RUNS_TABLE}(run_id),
            snapshot_at TEXT NOT NULL,
            evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
            evidence_digest TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS wb_fbs_candidates_by_date
        ON {CANDIDATE_OBSERVATIONS}(julianday(snapshot_at));
        CREATE TRIGGER IF NOT EXISTS wb_fbs_candidates_no_update
        BEFORE UPDATE ON {CANDIDATE_OBSERVATIONS}
        BEGIN SELECT RAISE(ABORT,'WB FBS candidate observations are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_candidates_no_delete
        BEFORE DELETE ON {CANDIDATE_OBSERVATIONS}
        BEGIN SELECT RAISE(ABORT,'WB FBS candidate observations are append-only'); END;

        CREATE TABLE IF NOT EXISTS {REGISTRY_ROWS_TABLE}(
            run_id TEXT NOT NULL REFERENCES {REGISTRY_RUNS_TABLE}(run_id),
            seller_warehouse_id INTEGER NOT NULL CHECK(seller_warehouse_id>0),
            office_id INTEGER NOT NULL CHECK(office_id>0),
            warehouse_name TEXT NOT NULL,
            office_name TEXT NOT NULL DEFAULT '',
            office_city TEXT NOT NULL DEFAULT '',
            office_federal_district TEXT NOT NULL DEFAULT '',
            cargo_type INTEGER,
            delivery_type INTEGER,
            is_deleting INTEGER NOT NULL CHECK(is_deleting IN (0,1)),
            is_processing INTEGER NOT NULL CHECK(is_processing IN (0,1)),
            evidence_digest TEXT NOT NULL,
            PRIMARY KEY(run_id,seller_warehouse_id)
        );
        CREATE INDEX IF NOT EXISTS wb_fbs_registry_rows_by_warehouse
        ON {REGISTRY_ROWS_TABLE}(seller_warehouse_id,run_id);
        CREATE TRIGGER IF NOT EXISTS wb_fbs_registry_rows_no_update
        BEFORE UPDATE ON {REGISTRY_ROWS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS registry rows are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_registry_rows_no_delete
        BEFORE DELETE ON {REGISTRY_ROWS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS registry rows are append-only'); END;

        CREATE TABLE IF NOT EXISTS {STOCK_RUNS_TABLE}(
            run_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL UNIQUE,
            registry_run_id TEXT NOT NULL REFERENCES {REGISTRY_RUNS_TABLE}(run_id),
            seller_warehouse_id INTEGER NOT NULL CHECK(seller_warehouse_id>0),
            status TEXT NOT NULL CHECK(status IN ('success','partial','failed','no_scope')),
            complete INTEGER NOT NULL CHECK(complete IN (0,1)),
            snapshot_at TEXT NOT NULL,
            requested_chrt_count INTEGER NOT NULL CHECK(requested_chrt_count>=0),
            returned_chrt_count INTEGER NOT NULL CHECK(returned_chrt_count>=0),
            identity_scope_json TEXT NOT NULL CHECK(json_valid(identity_scope_json)),
            source_digest TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT '' CHECK(length(error)<=1000),
            UNIQUE(registry_run_id,seller_warehouse_id)
        );
        CREATE INDEX IF NOT EXISTS wb_fbs_stock_runs_recent
        ON {STOCK_RUNS_TABLE}(seller_warehouse_id,run_sequence DESC);
        CREATE TRIGGER IF NOT EXISTS wb_fbs_candidates_same_capture
        BEFORE INSERT ON {CANDIDATE_OBSERVATIONS}
        WHEN EXISTS(SELECT 1 FROM {STOCK_RUNS_TABLE} WHERE registry_run_id=NEW.registry_run_id)
        BEGIN SELECT RAISE(ABORT,'WB FBS candidate observations require a new capture'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_stock_runs_no_update
        BEFORE UPDATE ON {STOCK_RUNS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS stock runs are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_stock_runs_no_delete
        BEFORE DELETE ON {STOCK_RUNS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS stock runs are append-only'); END;

        CREATE TABLE IF NOT EXISTS {STOCK_ROWS_TABLE}(
            run_id TEXT NOT NULL REFERENCES {STOCK_RUNS_TABLE}(run_id),
            seller_warehouse_id INTEGER NOT NULL CHECK(seller_warehouse_id>0),
            chrt_id INTEGER NOT NULL CHECK(chrt_id>0),
            nm_id INTEGER NOT NULL CHECK(nm_id>0),
            amount INTEGER NOT NULL CHECK(amount>=0),
            evidence_digest TEXT NOT NULL,
            PRIMARY KEY(run_id,chrt_id)
        );
        CREATE INDEX IF NOT EXISTS wb_fbs_stock_rows_by_warehouse_nm
        ON {STOCK_ROWS_TABLE}(seller_warehouse_id,nm_id,run_id);
        CREATE TRIGGER IF NOT EXISTS wb_fbs_stock_rows_no_update
        BEFORE UPDATE ON {STOCK_ROWS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS stock rows are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_stock_rows_no_delete
        BEFORE DELETE ON {STOCK_ROWS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS stock rows are append-only'); END;

        CREATE TABLE IF NOT EXISTS {BINDING_REQUESTS_TABLE}(
            request_id TEXT PRIMARY KEY,
            request_digest TEXT NOT NULL UNIQUE,
            seller_warehouse_id INTEGER NOT NULL CHECK(seller_warehouse_id>0),
            facility_id TEXT NOT NULL REFERENCES {FACILITIES_TABLE}(facility_id),
            registry_run_id TEXT NOT NULL REFERENCES {REGISTRY_RUNS_TABLE}(run_id),
            official_evidence_digest TEXT NOT NULL,
            expected_facility_updated_at TEXT NOT NULL,
            preview_json TEXT NOT NULL CHECK(json_valid(preview_json)),
            preview_fingerprint TEXT NOT NULL,
            actor TEXT NOT NULL,
            previewed_at TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS wb_fbs_binding_requests_no_update
        BEFORE UPDATE ON {BINDING_REQUESTS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS binding requests are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_binding_requests_no_delete
        BEFORE DELETE ON {BINDING_REQUESTS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS binding requests are append-only'); END;

        CREATE TABLE IF NOT EXISTS {BINDING_CONFIRMATIONS_TABLE}(
            confirmation_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL UNIQUE REFERENCES {BINDING_REQUESTS_TABLE}(request_id),
            mapping_id TEXT NOT NULL UNIQUE REFERENCES {WAREHOUSE_MAPPINGS_TABLE}(mapping_id),
            actor TEXT NOT NULL,
            confirmed_at TEXT NOT NULL,
            result_digest TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS wb_fbs_binding_confirmations_no_update
        BEFORE UPDATE ON {BINDING_CONFIRMATIONS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS binding confirmations are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS wb_fbs_binding_confirmations_no_delete
        BEFORE DELETE ON {BINDING_CONFIRMATIONS_TABLE}
        BEGIN SELECT RAISE(ABORT,'WB FBS binding confirmations are append-only'); END;
        """
    )
    _ensure_columns(
        conn,
        REGISTRY_RUNS_TABLE,
        (
            ("policy_version", "TEXT NOT NULL DEFAULT ''"),
            ("catalog_scope_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("warehouse_scope_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("catalog_digest", "TEXT NOT NULL DEFAULT ''"),
            ("mapping_digest", "TEXT NOT NULL DEFAULT ''"),
            ("generation_digest", "TEXT NOT NULL DEFAULT ''"),
        ),
    )
    _ensure_columns(
        conn,
        STOCK_RUNS_TABLE,
        (
            ("policy_version", "TEXT NOT NULL DEFAULT ''"),
            ("explicit_chrt_count", "INTEGER NOT NULL DEFAULT 0"),
            ("omitted_zero_count", "INTEGER NOT NULL DEFAULT 0"),
            ("dense_row_count", "INTEGER NOT NULL DEFAULT 0"),
        ),
    )
    _ensure_columns(
        conn,
        STOCK_ROWS_TABLE,
        (("provenance", "TEXT NOT NULL DEFAULT 'legacy_explicit_wb_row'"),),
    )
    _ensure_columns(conn, BINDING_CONFIRMATIONS_TABLE,
        (("operator_receipt_json", "TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(operator_receipt_json))"),))
    ensure_wb_fbs_mapping_evidence_schema(conn)


class WbFbsWarehouseRegistry:
    def __init__(
        self,
        *,
        db_path: Path,
        runtime_dir: Path | None = None,
        timestamp_factory: Any | None = None,
        source: Any | None = None,
        catalog_source: Any | None = None,
        writer_enabled: bool | Callable[[], bool] = False,
    ) -> None:
        self.db_path = Path(db_path)
        self.runtime_dir = Path(runtime_dir).resolve() if runtime_dir is not None else None
        self._now = timestamp_factory or _utc_now
        self.source = source or HttpBackedWbFbsOrdersSource()
        self.catalog_source = catalog_source or HttpBackedWbContentSource()
        self._writer_enabled = (
            writer_enabled
            if callable(writer_enabled)
            else lambda: bool(writer_enabled)
        )

    def collect(self, *, recheck_of: int | None = None) -> dict[str, Any]:
        """Admit the full source/commit lifetime under its explicit runtime root."""
        from packages.application.business_data_heavy_admission import heavy_admitted
        if self.runtime_dir is None:
            raise RuntimeError('official FBS collection requires explicit runtime_dir')
        from packages.application.business_data_cycle_dispatch import require_source_dispatch
        require_source_dispatch(self.runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        with heavy_admitted(self.runtime_dir, operation='official_fbs'):
            return self._collect_admitted(recheck_of=recheck_of)

    def _collect_admitted(self, *, recheck_of: int | None = None) -> dict[str, Any]:
        """Capture one stable exact-catalog generation before one short local write."""
        from packages.application.business_data_heavy_admission import require_heavy_owner
        require_heavy_owner(self.runtime_dir)
        started_at = self._now()
        identity = f"{started_at}:{self._now()}"
        if recheck_of is not None:
            # The runtime clock has second precision. Separate an immediate
            # recheck from its rejected run without changing ordinary IDs.
            identity += f":recheck:{recheck_of}"
        run_id = "fbsreg_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:28]
        registry_rows: list[dict[str, Any]] = []
        office_count = 0
        catalog_scope: dict[str, Any] = {
            "status": "unavailable",
            "complete": False,
        }
        warehouse_scope: dict[str, Any] = {
            "status": "unavailable",
            "complete": False,
            "warehouses": [],
            "warehouse_count": 0,
        }
        stock_runs: list[dict[str, Any]] = []
        confirmation_proofs = []
        stock_confirmation_count = 0
        try:
            warehouses_before = self.source.list_seller_warehouses()
            offices_before = self.source.list_offices()
            registry_rows, registry_digest, registry_complete = (
                _normalize_official_registry(warehouses_before, offices_before)
            )
            office_count = len(offices_before)
            catalog_before = self.catalog_source.fetch_catalog_snapshot()
            candidates, candidates_after, observed, confirmed = {}, {}, {}, {}
            chrt_to_nm, catalog_scope = self._exact_catalog_scope(catalog_before, candidates=candidates)
            warehouse_scope = self._active_exact_warehouse_scope(registry_rows)
            snapshot_at = self._now()
            for warehouse in warehouse_scope.get("warehouses") or []:
                stock_runs.append(
                    self._read_warehouse_stocks(
                        registry_run_id=run_id,
                        seller_warehouse_id=int(warehouse["seller_warehouse_id"]),
                        snapshot_at=snapshot_at,
                        chrt_ids=sorted(chrt_to_nm),
                        chrt_to_nm=chrt_to_nm,
                        identity_scope=catalog_scope,
                    )
                )
            stock_confirmation_runs = []
            for warehouse in warehouse_scope.get("warehouses") or []:
                stock_confirmation_count += 1
                stock_confirmation_runs.append(self._read_warehouse_stocks(
                    registry_run_id=run_id,
                    seller_warehouse_id=int(warehouse["seller_warehouse_id"]),
                    snapshot_at=snapshot_at,
                    chrt_ids=sorted(chrt_to_nm),
                    chrt_to_nm=chrt_to_nm,
                    identity_scope=catalog_scope,
                ))
            confirmation_proofs = _stock_confirmation_proofs(stock_runs, stock_confirmation_runs)
            # Both accounting reads keep their original requests and priority.
            # Do not mix an unassigned size into a batch of owned stock. An
            # error invalidates only the optional, separately verified receipt.
            if candidates:
                extra = [chrt for chrt, _ in candidates["mapping"]]
                for measurements in (observed, confirmed):
                    try:
                        for warehouse in warehouse_scope.get("warehouses") or []:
                            key = int(warehouse["seller_warehouse_id"])
                            amounts = self._read_amounts(key, extra)
                            measurements[key] = [amounts.get(c) for c in extra]
                    except Exception:
                        measurements.clear()
                        break
            warehouses_after = self.source.list_seller_warehouses()
            offices_after = self.source.list_offices()
            _, registry_after_digest, registry_after_complete = (
                _normalize_official_registry(warehouses_after, offices_after)
            )
            catalog_after = self.catalog_source.fetch_catalog_snapshot()
            _, catalog_scope_after = self._exact_catalog_scope(catalog_after, candidates=candidates_after)
            warehouse_scope_after = self._active_exact_warehouse_scope(
                _normalize_official_registry(warehouses_after, offices_after)[0]
            )
            catalog_comparison = _catalog_comparison(catalog_before, catalog_after, catalog_scope, catalog_scope_after)
            stability = {
                "registry_stable": registry_digest == registry_after_digest,
                "catalog_stable": (
                    str(catalog_scope.get("scope_digest") or "")
                    == str(catalog_scope_after.get("scope_digest") or "")
                ),
                "warehouse_scope_stable": (
                    str(warehouse_scope.get("scope_digest") or "")
                    == str(warehouse_scope_after.get("scope_digest") or "")
                ),
                "stock_sources_stable": (
                    len(stock_runs) == len(stock_confirmation_runs)
                    and all(
                        first.get("complete")
                        and second.get("complete")
                        and first.get("source_digest") == second.get("source_digest")
                        for first, second in zip(
                            stock_runs, stock_confirmation_runs, strict=True
                        )
                    )
                ),
            }
            source_complete = bool(
                registry_complete
                and registry_after_complete
                and catalog_scope.get("complete")
                and catalog_scope_after.get("complete")
                and warehouse_scope.get("complete")
                and warehouse_scope_after.get("complete")
                and stock_runs
                and all(item.get("complete") for item in stock_runs)
                and all(stability.values())
            )
            failure_reasons: list[str] = []
            if not registry_complete or not registry_after_complete:
                failure_reasons.append("official registry/office evidence incomplete")
            if not catalog_scope.get("complete") or not catalog_scope_after.get("complete"):
                failure_reasons.append("active exact WB card catalog scope incomplete")
            if not warehouse_scope.get("complete") or not warehouse_scope_after.get("complete"):
                failure_reasons.append("active exact warehouse mapping scope incomplete")
            if not stock_runs or not all(item.get("complete") for item in stock_runs):
                failure_reasons.append("one or more official stock reads failed")
            for key, value in stability.items():
                if not value:
                    failure_reasons.append(key.replace("_", " "))
            # Decide on the full acquisition, before reducing it to bounded diagnostics.
            # Neither incomplete scopes nor unreported warehouses can qualify.
            confirmation_reasons = sorted({code for proof in confirmation_proofs for code in proof['reason_codes']})
            amount_only = (
                not stability["stock_sources_stable"] and len(failure_reasons) == 1
                and len(confirmation_proofs) == len(stock_runs) == len(stock_confirmation_runs)
                and confirmation_reasons == ['stock_amount_changed']
            )
            if not source_complete:
                for stock in stock_runs:
                    stock["complete"] = False
                    if stock["status"] == "success":
                        stock["status"] = "partial"
                    if not stock.get("error"):
                        stock["error"] = "generation stability/completeness proof failed"
            completed_at = self._now()
            generation_material = {
                "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
                "registry_digest": registry_digest,
                "catalog_digest": str(catalog_scope.get("scope_digest") or ""),
                "mapping_digest": str(warehouse_scope.get("scope_digest") or ""),
                "stock_digests": [
                    str(item.get("source_digest") or "") for item in stock_runs
                ],
                "stability": stability,
                "complete": source_complete,
            }
            # The official catalog can be empty. A complete observation of
            # candidates does not turn that into a successful accounting run.
            observation = None
            if (candidates and candidates == candidates_after and observed == confirmed
                    and set(observed) == {w["seller_warehouse_id"] for w in warehouse_scope["warehouses"]}
                    and registry_complete and registry_after_complete
                    and warehouse_scope["complete"] and warehouse_scope_after["complete"]
                    and all(stability[k] for k in ("registry_stable", "catalog_stable", "warehouse_scope_stable"))
                    and (source_complete or not catalog_scope["requested_nm_ids"])):
                observation = dict(request=candidates, snapshot_at=snapshot_at, registry_run_id=run_id,
                    generation_digest=_fingerprint(generation_material), amounts={str(k): v for k, v in observed.items()},
                    confirmation_digest=_fingerprint([candidates_after, {str(k): v for k, v in confirmed.items()}]))
            self._persist(
                registry={
                    "run_id": run_id,
                    "candidate_observation": observation,
                    "status": "success" if source_complete else "partial",
                    "complete": source_complete,
                    "started_at": started_at,
                    "completed_at": completed_at,
                    "warehouses": registry_rows,
                    "office_count": office_count,
                    "source_digest": _fingerprint(generation_material),
                    "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
                    "catalog_scope": {**catalog_scope, "stability": stability,
                        "generation_diagnostics": {
                            "reason_codes": confirmation_reasons,
                            **({"stock_amount_only": True} if amount_only else {}),
                            "stock_confirmations": confirmation_proofs,
                            "stock_confirmation_count": stock_confirmation_count,
                            "catalog_comparison": catalog_comparison}},
                    "warehouse_scope": warehouse_scope,
                    "catalog_digest": str(catalog_scope.get("scope_digest") or ""),
                    "mapping_digest": str(warehouse_scope.get("scope_digest") or ""),
                    "generation_digest": _fingerprint(generation_material),
                    "error": "; ".join(failure_reasons),
                },
                stock_runs=stock_runs,
            )
        except Exception as exc:
            completed_at = self._now()
            for stock in stock_runs:
                stock["complete"] = False
                if stock["status"] == "success":
                    stock["status"] = "partial"
                if not stock.get("error"):
                    stock["error"] = "generation acquisition aborted"
            self._persist(
                registry={
                    "run_id": run_id,
                    "status": "partial" if registry_rows else "failed",
                    "complete": False,
                    "started_at": started_at,
                    "completed_at": completed_at,
                    "warehouses": registry_rows,
                    "office_count": office_count,
                    "source_digest": _fingerprint({"run_id": run_id, "status": "failed"}),
                    "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
                    "catalog_scope": {**catalog_scope, "generation_diagnostics": {
                        "reason_codes": ['generation_acquisition_failed'],
                        "stock_confirmations": confirmation_proofs,
                        "stock_confirmation_count": stock_confirmation_count}},
                    "warehouse_scope": warehouse_scope,
                    "catalog_digest": str(catalog_scope.get("scope_digest") or ""),
                    "mapping_digest": str(warehouse_scope.get("scope_digest") or ""),
                    "generation_digest": "",
                    "error": _safe_error(exc),
                },
                stock_runs=stock_runs,
            )
        return self.read_model()

    def _exact_catalog_scope(
        self, snapshot: WbContentCatalogSnapshot, *, candidates=None,
    ) -> tuple[dict[int, int], dict[str, Any]]:
        if not self.db_path.exists():
            return {}, {
                "status": "unavailable",
                "active_nm_id_count": 0,
                "requested_chrt_count": 0,
                "complete": False,
            }
        with _connect_readonly(self.db_path) as conn:
            if "sheet_vitrina_v1_nomenclature_items" not in _table_names(conn):
                return {}, {
                    "status": "catalog_unavailable",
                    "active_nm_id_count": 0,
                    "requested_chrt_count": 0,
                    "complete": False,
                }
            from packages.application.sku_catalog import catalog_read_mode, ITEMS
            from packages.application.stock_catalog_scope import read_stock_catalog_scope, snapshot_stock_scope

            # Legacy shadow catalogs predate dated assortment decisions.
            mode = catalog_read_mode()
            expanded = candidates is not None and (mode == "unified" or
                mode == "shadow" and "catalog_settings_json" in _column_names(conn, ITEMS))
            query_scope = read_stock_catalog_scope(conn, include_candidates=expanded)
        if expanded:
            # Both projections must refer to the same SQLite catalog revision.
            physical = snapshot_stock_scope(query_scope["catalog_version"], query_scope["items"],
                                            include_candidates=False)
            if len(physical["items"]) < len(query_scope["items"]):
                mapping, scope = self._map_catalog(snapshot, query_scope)
                if scope["complete"]:
                    owned = set(physical["nm_ids"])
                    candidates.update(mapping=[[c, nm] for c, nm in sorted(mapping.items()) if nm not in owned],
                        scope={k: scope[k] for k in ("complete", "requested_nm_ids", "requested_chrt_count",
                            "mapping_digest", "scope_digest", "query_scope_policy")})
            query_scope = physical
        return self._map_catalog(snapshot, query_scope)

    @staticmethod
    def _map_catalog(snapshot, query_scope):
        active_rows = sorted(({key: row[key] for key in ("nm_id", "is_active", "is_hidden")}
                              for row in query_scope["identities"]), key=lambda row: row["nm_id"] or 0)
        positive_nm_ids = set(query_scope["nm_ids"])
        cards_by_nm: dict[int, list[Any]] = {}
        for card in snapshot.cards:
            if type(card.nm_id) is int and 0 < card.nm_id < 2**63:
                cards_by_nm.setdefault(card.nm_id, []).append(card)
        missing_nm_ids = sorted(positive_nm_ids - set(cards_by_nm))
        duplicate_nm_ids = sorted(
            nm_id for nm_id in positive_nm_ids if len(cards_by_nm.get(nm_id) or []) != 1
        )
        chrt_candidates: dict[int, set[int]] = {}
        empty_size_nm_ids: list[int] = []
        for nm_id in sorted(positive_nm_ids):
            cards = cards_by_nm.get(nm_id) or []
            if len(cards) != 1:
                continue
            sizes = cards[0].chrt_ids
            if (not sizes or any(type(c) is not int or not 0 < c < 2**63 for c in sizes)
                    or len(set(sizes)) != len(sizes)):
                empty_size_nm_ids.append(nm_id)
                continue
            for chrt_id in sizes:
                chrt_candidates.setdefault(chrt_id, set()).add(nm_id)
        ambiguous_chrt_ids = sorted(
            chrt_id for chrt_id, owners in chrt_candidates.items() if len(owners) != 1
        )
        exact = {
            chrt_id: next(iter(owners))
            for chrt_id, owners in chrt_candidates.items()
            if len(owners) == 1
        }
        internal_scope_valid = query_scope["complete"]
        complete = bool(
            snapshot.complete
            and snapshot.terminal_short_page
            and internal_scope_valid
            and not missing_nm_ids
            and not duplicate_nm_ids
            and not empty_size_nm_ids
            and not ambiguous_chrt_ids
            and exact
        )
        scope_material = {
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
            "query_scope_policy": query_scope["policy"],
            "identity_policy": CATALOG_IDENTITY_POLICY,
            "active_scope": active_rows,
            "catalog_identity_digest": _fingerprint(_catalog_identity(snapshot)),
            "mapping": [
                {"chrt_id": chrt_id, "nm_id": exact[chrt_id]}
                for chrt_id in sorted(exact)
            ],
        }
        return exact, {
            "status": "complete" if complete else "partial",
            "complete": complete,
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
            "source": "wb_content_cards",
            "endpoint": snapshot.endpoint,
            "scope_policy": snapshot.scope_policy,
            "pages_fetched": snapshot.pages_fetched,
            "terminal_short_page": snapshot.terminal_short_page,
            "cursor_chain_digest": snapshot.cursor_chain_digest,
            "catalog_snapshot_digest": snapshot.source_digest,
            "identity_policy": CATALOG_IDENTITY_POLICY,
            "requested_nm_ids": sorted(positive_nm_ids),
            "requested_items": active_rows,
            "active_scope_digest": _fingerprint(active_rows),
            "mapping_digest": _fingerprint(scope_material["mapping"]),
            "scope_digest": _fingerprint(scope_material),
            "active_nm_id_count": len(positive_nm_ids),
            "query_scope_policy": query_scope["policy"],
            "main_nm_id_count": query_scope["main_count"],
            "retained_hidden_nm_id_count": query_scope["retained_hidden_count"],
            "invalid_identity_item_ids": query_scope["invalid_identity_item_ids"],
            "duplicate_nomenclature_nm_ids": query_scope["duplicate_nm_ids"],
            "requested_chrt_count": len(exact),
            "missing_active_nm_ids": missing_nm_ids,
            "duplicate_active_nm_ids": duplicate_nm_ids,
            "empty_size_nm_ids": empty_size_nm_ids,
            "ambiguous_chrt_ids": ambiguous_chrt_ids,
            "full_official_chrt_catalog_available": bool(snapshot.complete),
            "order_observed_scope_used": False,
        }

    def _active_exact_warehouse_scope(
        self, registry_rows: list[Mapping[str, Any]]
    ) -> dict[str, Any]:
        if not self.db_path.exists():
            return {
                "status": "unavailable",
                "complete": False,
                "warehouse_count": 0,
                "warehouses": [],
            }
        official_by_id = {
            int(row["seller_warehouse_id"]): dict(row) for row in registry_rows
        }
        with _connect_readonly(self.db_path) as conn:
            if not {WAREHOUSE_MAPPINGS_TABLE, FACILITIES_TABLE} <= _table_names(conn):
                return {
                    "status": "unavailable",
                    "complete": False,
                    "warehouse_count": 0,
                    "warehouses": [],
                }
            mappings = []
            for row in conn.execute(
                f"""SELECT mapping.*,facility.name AS facility_name,
                            facility.updated_at AS facility_updated_at
                       FROM {WAREHOUSE_MAPPINGS_TABLE} mapping
                       JOIN {FACILITIES_TABLE} facility
                         ON facility.facility_id=mapping.facility_id
                      WHERE mapping.active=1 AND facility.active=1
                      ORDER BY mapping.seller_warehouse_id,mapping.facility_id,
                               mapping.created_at,mapping.mapping_id"""
            ):
                raw_mapping = dict(row)
                mappings.append(
                    effective_mapping_official_evidence(
                        raw_mapping,
                        latest_mapping_evidence_version(
                            conn, str(raw_mapping["mapping_id"])
                        ),
                    )
                )
        seller_targets: dict[int, set[str]] = {}
        facility_sources: dict[str, set[int]] = {}
        for mapping in mappings:
            seller_targets.setdefault(int(mapping["seller_warehouse_id"]), set()).add(
                str(mapping["facility_id"])
            )
            facility_sources.setdefault(str(mapping["facility_id"]), set()).add(
                int(mapping["seller_warehouse_id"])
            )
        ambiguous_sellers = sorted(
            seller_id for seller_id, facilities in seller_targets.items() if len(facilities) != 1
        )
        ambiguous_facilities = sorted(
            facility_id
            for facility_id, sellers in facility_sources.items()
            if len(sellers) != 1
        )
        rows: list[dict[str, Any]] = []
        invalid_mapping_ids: list[str] = []
        seen_pairs: set[tuple[int, str]] = set()
        for mapping in mappings:
            seller_id = int(mapping["seller_warehouse_id"])
            facility_id = str(mapping["facility_id"])
            pair = (seller_id, facility_id)
            if pair in seen_pairs:
                invalid_mapping_ids.append(str(mapping["mapping_id"]))
                continue
            seen_pairs.add(pair)
            official = official_by_id.get(seller_id)
            valid = bool(
                seller_id not in ambiguous_sellers
                and facility_id not in ambiguous_facilities
                and int(mapping.get("official_office_id") or 0) > 0
                and str(mapping.get("official_evidence_digest") or "")
                and official is not None
                and int(official["office_id"])
                == int(mapping.get("official_office_id") or 0)
                and not bool(official.get("is_deleting"))
                and not bool(official.get("is_processing"))
            )
            if not valid:
                invalid_mapping_ids.append(str(mapping["mapping_id"]))
                continue
            rows.append(
                {
                    "mapping_id": str(mapping["mapping_id"]),
                    "mapping_digest": str(mapping["mapping_digest"]),
                    "seller_warehouse_id": seller_id,
                    "facility_id": facility_id,
                    "facility_name": str(mapping["facility_name"]),
                    "facility_updated_at": str(mapping["facility_updated_at"]),
                    "official_office_id": int(official["office_id"]),
                    "official_warehouse_name": str(official["warehouse_name"]),
                    "official_office_name": str(official["office_name"]),
                    "official_office_city": str(official["office_city"]),
                    "mapping_official_evidence_digest": str(
                        mapping["official_evidence_digest"]
                    ),
                    "official_evidence_version_id": str(
                        mapping.get("official_evidence_version_id") or ""
                    ),
                    "official_evidence_version_kind": str(
                        mapping.get("official_evidence_version_kind") or ""
                    ),
                    "official_evidence_version_digest": str(
                        mapping.get("official_evidence_version_digest") or ""
                    ),
                    "current_official_evidence_digest": str(official["evidence_digest"]),
                }
            )
        complete = bool(mappings and len(rows) == len(mappings) and not invalid_mapping_ids)
        scope_material = {
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
            "warehouses": rows,
        }
        return {
            "status": "complete" if complete else "partial",
            "complete": complete,
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
            "warehouse_count": len(rows),
            "warehouses": rows,
            "ambiguous_seller_warehouse_ids": ambiguous_sellers,
            "ambiguous_facility_ids": ambiguous_facilities,
            "invalid_mapping_ids": sorted(set(invalid_mapping_ids)),
            "scope_digest": _fingerprint(scope_material),
        }

    def _read_warehouse_stocks(
        self,
        *,
        registry_run_id: str,
        seller_warehouse_id: int,
        snapshot_at: str,
        chrt_ids: list[int],
        chrt_to_nm: Mapping[int, int],
        identity_scope: Mapping[str, Any],
    ) -> dict[str, Any]:
        run_id = "fbsstock_" + hashlib.sha256(
            f"{registry_run_id}:{seller_warehouse_id}".encode("utf-8")
        ).hexdigest()[:26]
        if not chrt_ids:
            scope_complete = bool(identity_scope.get("complete"))
            return {
                "run_id": run_id,
                "registry_run_id": registry_run_id,
                "seller_warehouse_id": seller_warehouse_id,
                "status": "no_scope" if scope_complete else "partial",
                "complete": scope_complete,
                "snapshot_at": snapshot_at,
                "requested_chrt_count": 0,
                "returned_chrt_count": 0,
                "explicit_chrt_count": 0,
                "omitted_zero_count": 0,
                "dense_row_count": 0,
                "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
                "rows": [],
                "identity_scope": dict(identity_scope),
                "source_digest": _fingerprint(
                    {"requested": [], "identity_scope": dict(identity_scope)}
                ),
                "error": "" if scope_complete else "exact chrtId scope incomplete",
            }
        try:
            returned = self._read_amounts(seller_warehouse_id, chrt_ids)
        except Exception as exc:
            return {
                "run_id": run_id,
                "registry_run_id": registry_run_id,
                "seller_warehouse_id": seller_warehouse_id,
                "status": "failed",
                "complete": False,
                "snapshot_at": snapshot_at,
                "requested_chrt_count": len(chrt_ids),
                "returned_chrt_count": 0,
                "explicit_chrt_count": 0,
                "omitted_zero_count": 0,
                "dense_row_count": 0,
                "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
                "rows": [],
                "identity_scope": dict(identity_scope),
                "source_digest": _fingerprint(
                    {
                        "requested": chrt_ids,
                        "status": "failed",
                        "identity_scope": dict(identity_scope),
                    }
                ),
                "error": _safe_error(exc),
                "failure_reason_code": _safe_error(exc),
            }
        rows = [
            {
                "seller_warehouse_id": seller_warehouse_id,
                "chrt_id": chrt_id,
                "nm_id": int(chrt_to_nm[chrt_id]),
                "amount": returned.get(chrt_id, 0),
                "provenance": (
                    "explicit_wb_row"
                    if chrt_id in returned
                    else "omitted_requested_zero"
                ),
            }
            for chrt_id in chrt_ids
        ]
        for row in rows:
            row["evidence_digest"] = _fingerprint(row)
        complete = bool(identity_scope.get("complete")) and len(rows) == len(chrt_ids)
        omitted_zero_count = sum(
            row["provenance"] == "omitted_requested_zero" for row in rows
        )
        return {
            "run_id": run_id,
            "registry_run_id": registry_run_id,
            "seller_warehouse_id": seller_warehouse_id,
            "status": "success" if complete else "partial",
            "complete": complete,
            "snapshot_at": snapshot_at,
            "requested_chrt_count": len(chrt_ids),
            "returned_chrt_count": len(returned),
            "explicit_chrt_count": len(returned),
            "omitted_zero_count": omitted_zero_count,
            "dense_row_count": len(rows),
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
            "rows": rows,
            "identity_scope": dict(identity_scope),
            "source_digest": _fingerprint(
                {
                    "requested": chrt_ids,
                    "returned": rows,
                    "identity_scope": dict(identity_scope),
                }
            ),
            "error": (
                ""
                if complete
                else "exact chrtId scope incomplete"
            ),
        }

    def _read_amounts(self, warehouse, requested):
        returned = {}
        for offset in range(0, len(requested), MAX_STOCK_CHUNK):
            chunk = requested[offset : offset + MAX_STOCK_CHUNK]
            expected = set(chunk)
            for item in self.source.list_stocks(warehouse_id=warehouse, chrt_ids=chunk):
                chrt = stock_integer(item.chrt_id, "stock chrt_id", minimum=1)
                if chrt in returned or chrt not in expected:
                    raise _DuplicateStockIdentity("unexpected or duplicate chrtId across stock chunks")
                returned[chrt] = stock_integer(item.amount, "stock amount", minimum=0)
        return returned

    def _persist(
        self, *, registry: Mapping[str, Any], stock_runs: list[Mapping[str, Any]]
    ) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            ensure_wb_fbs_warehouse_registry_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            inserted = conn.execute(
                f"""INSERT OR IGNORE INTO {REGISTRY_RUNS_TABLE}(
                       run_id,status,complete,started_at,completed_at,warehouse_count,
                       office_count,source_digest,error,policy_version,
                       catalog_scope_json,warehouse_scope_json,catalog_digest,
                       mapping_digest,generation_digest
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    registry["run_id"], registry["status"], int(bool(registry["complete"])),
                    registry["started_at"], registry["completed_at"],
                    len(registry.get("warehouses") or []), registry["office_count"],
                    registry["source_digest"], registry.get("error") or "",
                    str(registry.get("policy_version") or ""),
                    _json(registry.get("catalog_scope") or {}),
                    _json(registry.get("warehouse_scope") or {}),
                    str(registry.get("catalog_digest") or ""),
                    str(registry.get("mapping_digest") or ""),
                    str(registry.get("generation_digest") or ""),
                ),
            )
            observation = registry.get("candidate_observation")
            if inserted.rowcount == 1 and observation:
                conn.execute(f"INSERT INTO {CANDIDATE_OBSERVATIONS} VALUES(?,?,?,?)",
                    (registry["run_id"], observation["snapshot_at"], _json(observation), _fingerprint(observation)))
            for row in registry.get("warehouses") or []:
                conn.execute(
                    f"""INSERT OR IGNORE INTO {REGISTRY_ROWS_TABLE}(
                           run_id,seller_warehouse_id,office_id,warehouse_name,
                           office_name,office_city,office_federal_district,cargo_type,
                           delivery_type,is_deleting,is_processing,evidence_digest
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        registry["run_id"], row["seller_warehouse_id"], row["office_id"],
                        row["warehouse_name"], row["office_name"], row["office_city"],
                        row["office_federal_district"], row["cargo_type"],
                        row["delivery_type"], int(row["is_deleting"]),
                        int(row["is_processing"]), row["evidence_digest"],
                    ),
                )
            for stock in stock_runs:
                conn.execute(
                    f"""INSERT OR IGNORE INTO {STOCK_RUNS_TABLE}(
                           run_id,registry_run_id,seller_warehouse_id,status,complete,
                           snapshot_at,requested_chrt_count,returned_chrt_count,
                           identity_scope_json,source_digest,error,policy_version,
                           explicit_chrt_count,omitted_zero_count,dense_row_count
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        stock["run_id"], stock["registry_run_id"],
                        stock["seller_warehouse_id"], stock["status"],
                        int(bool(stock["complete"])), stock["snapshot_at"],
                        stock["requested_chrt_count"],
                        int(stock.get("returned_chrt_count") or 0),
                        _json(stock.get("identity_scope") or {}),
                        stock["source_digest"], stock.get("error") or "",
                        str(stock.get("policy_version") or ""),
                        int(stock.get("explicit_chrt_count") or 0),
                        int(stock.get("omitted_zero_count") or 0),
                        int(stock.get("dense_row_count") or 0),
                    ),
                )
                for row in stock.get("rows") or []:
                    conn.execute(
                        f"""INSERT OR IGNORE INTO {STOCK_ROWS_TABLE}(
                               run_id,seller_warehouse_id,chrt_id,nm_id,amount,
                               evidence_digest,provenance
                           ) VALUES(?,?,?,?,?,?,?)""",
                        (
                            stock["run_id"], row["seller_warehouse_id"], row["chrt_id"],
                            row["nm_id"], row["amount"], row["evidence_digest"],
                            row.get("provenance") or "legacy_explicit_wb_row",
                        ),
                    )
            conn.commit()

    def read_model(self) -> dict[str, Any]:
        if not self.db_path.exists():
            return _empty_read_model("schema_absent")
        observed_at = self._now()
        with _connect_readonly(self.db_path) as conn:
            from packages.application.fbs_current_snapshot_policy import resolve_current_snapshot_policy, FbsSnapshotPolicyError
            try:
                freshness_policy = resolve_current_snapshot_policy(connection=conn)
            except FbsSnapshotPolicyError:
                freshness_policy = None
            required = {
                REGISTRY_RUNS_TABLE, REGISTRY_ROWS_TABLE, STOCK_RUNS_TABLE,
                STOCK_ROWS_TABLE, WAREHOUSE_MAPPINGS_TABLE, FACILITIES_TABLE,
                BALANCES_TABLE,
            }
            if not required <= _table_names(conn):
                return _empty_read_model("schema_absent")
            registry_run = conn.execute(
                f"SELECT * FROM {REGISTRY_RUNS_TABLE} "
                "WHERE status IN ('success','partial') ORDER BY run_sequence DESC LIMIT 1"
            ).fetchone()
            latest_attempt = conn.execute(
                f"SELECT * FROM {REGISTRY_RUNS_TABLE} ORDER BY run_sequence DESC LIMIT 1"
            ).fetchone()
            source_generation = _complete_source_generation(conn)
            if registry_run is None:
                return {
                    **_empty_read_model("unavailable"),
                    "latest_attempt": dict(latest_attempt) if latest_attempt else None,
                    "source_generation": source_generation,
                }
            warehouses: list[dict[str, Any]] = []
            for official in conn.execute(
                f"SELECT * FROM {REGISTRY_ROWS_TABLE} WHERE run_id=? "
                "ORDER BY warehouse_name,seller_warehouse_id",
                (registry_run["run_id"],),
            ):
                mapping = conn.execute(
                    f"""SELECT mapping.*,facility.name AS facility_name,
                                facility.active AS facility_active,
                                facility.updated_at AS facility_updated_at
                           FROM {WAREHOUSE_MAPPINGS_TABLE} AS mapping
                           JOIN {FACILITIES_TABLE} AS facility
                             ON facility.facility_id=mapping.facility_id
                          WHERE mapping.seller_warehouse_id=? AND mapping.active=1
                          ORDER BY mapping.created_at DESC,mapping.mapping_id DESC LIMIT 1""",
                    (official["seller_warehouse_id"],),
                ).fetchone()
                stock_run = conn.execute(
                    f"SELECT * FROM {STOCK_RUNS_TABLE} WHERE seller_warehouse_id=? "
                    "ORDER BY run_sequence DESC LIMIT 1",
                    (official["seller_warehouse_id"],),
                ).fetchone()
                stock_rows: list[dict[str, Any]] = []
                if stock_run is not None:
                    declared_by_nm: dict[int, int] = {}
                    for item in conn.execute(
                        f"SELECT nm_id,SUM(amount) AS amount FROM {STOCK_ROWS_TABLE} "
                        "WHERE run_id=? GROUP BY nm_id ORDER BY nm_id",
                        (stock_run["run_id"],),
                    ):
                        declared_by_nm[int(item[0])] = int(item[1])
                    nm_ids = set(declared_by_nm)
                    physical_by_nm: dict[int, tuple[int, str]] = {}
                    if mapping is not None:
                        for item in conn.execute(
                            f"""SELECT nm_id,quantity,capital_rub FROM {BALANCES_TABLE}
                                 WHERE facility_id=? AND pool='FBS' ORDER BY nm_id""",
                            (mapping["facility_id"],),
                        ):
                            physical_by_nm[int(item[0])] = (
                                int(item[1]), str(item[2])
                            )
                        nm_ids.update(physical_by_nm)
                    for nm_id in sorted(nm_ids):
                        declared = declared_by_nm.get(nm_id)
                        physical = physical_by_nm.get(nm_id)
                        stock_rows.append(
                            {
                                "nm_id": nm_id,
                                "internal_physical_quantity": (
                                    physical[0] if physical is not None else None
                                ),
                                "internal_capital_rub": (
                                    physical[1] if physical is not None else None
                                ),
                                "wb_declared_quantity": declared,
                                "delta_quantity": (
                                    declared - physical[0]
                                    if declared is not None and physical is not None
                                    else None
                                ),
                            }
                        )
                warehouses.append(
                    {
                        "seller_warehouse_id": int(official["seller_warehouse_id"]),
                        "name": str(official["warehouse_name"]),
                        "office": {
                            "id": int(official["office_id"]),
                            "name": str(official["office_name"]),
                            "city": str(official["office_city"]),
                            "federal_district": str(
                                official["office_federal_district"]
                            ),
                        },
                        "official_evidence_digest": str(official["evidence_digest"]),
                        "binding_status": "Привязан" if mapping else "Не привязан",
                        "facility": (
                            {
                                "facility_id": str(mapping["facility_id"]),
                                "name": str(mapping["facility_name"]),
                                "active": bool(mapping["facility_active"]),
                            }
                            if mapping
                            else None
                        ),
                        "stock_readback": (
                            {
                                "status": str(stock_run["status"]),
                                "complete": bool(stock_run["complete"]),
                                "snapshot_at": str(stock_run["snapshot_at"]),
                                "freshness": _freshness(
                                    str(stock_run["snapshot_at"]), observed_at,
                                    max_age_seconds=freshness_policy.official_max_age_seconds,
                                ) if freshness_policy is not None else "unavailable",
                                "source_digest": str(stock_run["source_digest"]),
                                "identity_scope": json.loads(
                                    str(stock_run["identity_scope_json"] or "{}")
                                ),
                                "requested_chrt_count": int(
                                    stock_run["requested_chrt_count"]
                                ),
                                "returned_chrt_count": int(
                                    stock_run["returned_chrt_count"]
                                ),
                                "rows": stock_rows,
                            }
                            if stock_run
                            else {
                                "status": "unavailable",
                                "complete": False,
                                "snapshot_at": "",
                                "freshness": "unavailable",
                                "source_digest": "",
                                "identity_scope": {
                                    "status": "unavailable",
                                    "complete": False,
                                },
                                "requested_chrt_count": 0,
                                "returned_chrt_count": 0,
                                "rows": [],
                            }
                        ),
                    }
                )
            bound_facilities = {
                str(row[0])
                for row in conn.execute(
                    f"SELECT facility_id FROM {WAREHOUSE_MAPPINGS_TABLE} WHERE active=1"
                )
            }
            waiting_facilities = [
                {
                    "facility_id": str(row["facility_id"]),
                    "name": str(row["name"]),
                    "active": bool(row["active"]),
                    "binding_status": "Ожидает привязки к WB",
                    "updated_at": str(row["updated_at"]),
                }
                for row in conn.execute(
                    f"SELECT * FROM {FACILITIES_TABLE} ORDER BY name,facility_id"
                )
                if str(row["facility_id"]) not in bound_facilities
            ]
            return {
                "contract": CONTRACT_NAME,
                "status": "ready",
                "registry": {
                    "run_id": str(registry_run["run_id"]),
                    "captured_at": str(registry_run["completed_at"]),
                    "complete": bool(registry_run["complete"]),
                    "source_digest": str(registry_run["source_digest"]),
                    "warehouse_count": int(registry_run["warehouse_count"]),
                },
                "latest_attempt": dict(latest_attempt) if latest_attempt else None,
                "source_generation": source_generation,
                "warehouses": warehouses,
                "waiting_facilities": waiting_facilities,
                "policy": {
                    "binding": "exact_official_id_only",
                    "cardinality": "one_active_wb_warehouse_to_one_fbs_facility",
                    "wb_stock_role": "reconciliation_only",
                    "missing_row_is_zero": False,
                    "complete_catalog_omission_zero_policy": (
                        COMPLETE_CATALOG_OMISSION_ZERO_POLICY
                    ),
                    "order_collector_dependency": False,
                },
            }

    def preview_binding(
        self, payload: Mapping[str, Any], *, actor: str
    ) -> dict[str, Any]:
        request_id = _request_id(payload.get("request_id"))
        seller_warehouse_id = _positive_int(
            payload.get("seller_warehouse_id"), "seller_warehouse_id"
        )
        facility_id = _identity(payload.get("facility_id"), "facility_id")
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            ensure_wb_fbs_warehouse_registry_schema(conn)
            conn.execute('BEGIN IMMEDIATE')
            official = conn.execute(
                f"""SELECT registry.*,run.run_sequence FROM {REGISTRY_ROWS_TABLE} registry
                     JOIN {REGISTRY_RUNS_TABLE} run ON run.run_id=registry.run_id
                     WHERE registry.seller_warehouse_id=?
                       AND run.status IN ('success','partial')
                     ORDER BY run.run_sequence DESC LIMIT 1""",
                (seller_warehouse_id,),
            ).fetchone()
            facility = conn.execute(
                f"SELECT * FROM {FACILITIES_TABLE} WHERE facility_id=?", (facility_id,)
            ).fetchone()
            if official is None:
                raise WbFbsWarehouseRegistryError(
                    "official_warehouse_not_discovered",
                    "The exact official WB seller warehouse was not discovered",
                    http_status=409,
                )
            if facility is None:
                raise WbFbsWarehouseRegistryError(
                    "facility_not_found", "Internal facility was not found", http_status=404
                )
            conflict = conn.execute(
                f"""SELECT seller_warehouse_id,facility_id FROM {WAREHOUSE_MAPPINGS_TABLE}
                     WHERE active=1 AND (seller_warehouse_id=? OR facility_id=?)
                     ORDER BY created_at,mapping_id LIMIT 1""",
                (seller_warehouse_id, facility_id),
            ).fetchone()
            if conflict is not None:
                raise WbFbsWarehouseRegistryError(
                    "active_binding_conflict",
                    "WB warehouse or internal facility already has an active binding",
                    details=dict(conflict),
                    http_status=409,
                )
            from packages.application.operator_facility_mappings import facility_source
            source_digest = _fingerprint(facility_source(conn, facility_id))
            preview = {
                "seller_warehouse": {
                    "id": seller_warehouse_id,
                    "name": str(official["warehouse_name"]),
                    "office_id": int(official["office_id"]),
                    "office_name": str(official["office_name"]),
                    "office_city": str(official["office_city"]),
                },
                "facility": {
                    "facility_id": facility_id,
                    "source_digest": source_digest,
                    "name": str(facility["name"]),
                    "active": bool(facility["active"]),
                },
                "effect": {
                    "create_exact_binding": True,
                    "create_facility": False,
                    "create_inventory_or_movement": False,
                    "wb_mutation": False,
                    "bounded_recovery_scope": {
                        "seller_warehouse_id": seller_warehouse_id,
                        "only_unresolved_identities": True,
                        "global_backlog_replay": False,
                    },
                },
            }
            request_digest = _fingerprint(
                {
                    "request_id": request_id,
                    "seller_warehouse_id": seller_warehouse_id,
                    "facility_id": facility_id,
                    "official_evidence_digest": str(official["evidence_digest"]),
                    "facility_updated_at": str(facility["updated_at"]),
                    "facility_source_digest": source_digest,
                }
            )
            preview_fingerprint = _fingerprint(preview)
            existing = conn.execute(
                f"SELECT * FROM {BINDING_REQUESTS_TABLE} WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["request_digest"]) != request_digest:
                    raise WbFbsWarehouseRegistryError(
                        "request_id_identity_conflict",
                        "request_id was already used for another binding preview",
                        http_status=409,
                    )
            else:
                conn.execute(
                    f"""INSERT INTO {BINDING_REQUESTS_TABLE}(
                           request_id,request_digest,seller_warehouse_id,facility_id,
                           registry_run_id,official_evidence_digest,
                           expected_facility_updated_at,preview_json,preview_fingerprint,
                           actor,previewed_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        request_id, request_digest, seller_warehouse_id, facility_id,
                        str(official["run_id"]), str(official["evidence_digest"]),
                        str(facility["updated_at"]), _json(preview), preview_fingerprint,
                        _actor(actor), self._now(),
                    ),
                )
                conn.commit()
            return {
                "contract": "wb_fbs_exact_binding_preview_v1",
                "request_id": request_id,
                "preview_fingerprint": preview_fingerprint,
                "confirm_required": True,
                "preview": preview,
            }

    def confirm_binding(
        self,
        request_id: str,
        *,
        preview_fingerprint: str,
        actor: str,
    ) -> dict[str, Any]:
        if not bool(self._writer_enabled()):
            raise WbFbsWarehouseRegistryError(
                "binding_writer_disabled", "Binding writer is disabled", http_status=409
            )
        selected = _request_id(request_id)
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            ensure_wb_fbs_warehouse_registry_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            request = conn.execute(
                f"SELECT * FROM {BINDING_REQUESTS_TABLE} WHERE request_id=?", (selected,)
            ).fetchone()
            if request is None:
                raise WbFbsWarehouseRegistryError(
                    "binding_preview_not_found", "Binding preview was not found", http_status=404
                )
            if str(request["preview_fingerprint"]) != str(preview_fingerprint or ""):
                raise WbFbsWarehouseRegistryError(
                    "binding_preview_fingerprint_mismatch",
                    "Binding preview fingerprint does not match",
                    http_status=409,
                )
            existing = conn.execute(
                f"SELECT * FROM {BINDING_CONFIRMATIONS_TABLE} WHERE request_id=?",
                (selected,),
            ).fetchone()
            if existing is not None:
                conn.rollback()
                return self._binding_result(existing, idempotent=True)
            official = conn.execute(
                f"""SELECT registry.* FROM {REGISTRY_ROWS_TABLE} registry
                     JOIN {REGISTRY_RUNS_TABLE} run ON run.run_id=registry.run_id
                     WHERE registry.seller_warehouse_id=?
                       AND run.status IN ('success','partial')
                     ORDER BY run.run_sequence DESC LIMIT 1""",
                (request["seller_warehouse_id"],),
            ).fetchone()
            facility = conn.execute(
                f"SELECT * FROM {FACILITIES_TABLE} WHERE facility_id=?",
                (request["facility_id"],),
            ).fetchone()
            if (
                official is None
                or facility is None
                or str(official["evidence_digest"])
                != str(request["official_evidence_digest"])
                or str(facility["updated_at"])
                != str(request["expected_facility_updated_at"])
            ):
                raise WbFbsWarehouseRegistryError(
                    "binding_source_changed",
                    "Official warehouse or facility changed after preview",
                    http_status=409,
                )
            from packages.application.operator_facility_mappings import facility_source
            preview_source_digest = json.loads(request["preview_json"]).get("facility", {}).get("source_digest")
            if preview_source_digest and preview_source_digest != _fingerprint(facility_source(conn,str(request["facility_id"]))):
                raise WbFbsWarehouseRegistryError("binding_source_changed", "Facility source changed after preview",http_status=409)
            conflict = conn.execute(
                f"""SELECT seller_warehouse_id,facility_id
                       FROM {WAREHOUSE_MAPPINGS_TABLE}
                      WHERE active=1
                        AND (seller_warehouse_id=? OR facility_id=?)
                      ORDER BY created_at,mapping_id LIMIT 1""",
                (request["seller_warehouse_id"], request["facility_id"]),
            ).fetchone()
            if conflict is not None:
                raise WbFbsWarehouseRegistryError(
                    "active_binding_conflict",
                    "WB warehouse or internal facility already has an active binding",
                    details=dict(conflict),
                    http_status=409,
                )
            mapping_material = {
                "seller_warehouse_id": int(request["seller_warehouse_id"]),
                "facility_id": str(request["facility_id"]),
                "official_evidence_digest": str(official["evidence_digest"]),
                "request_id": selected,
            }
            mapping_digest = _fingerprint(mapping_material)
            mapping_id = "fbs_wh_" + mapping_digest.removeprefix("sha256:")[:32]
            now = self._now()
            try:
                conn.execute(
                    f"""INSERT INTO {WAREHOUSE_MAPPINGS_TABLE}(
                           mapping_id,seller_warehouse_id,facility_id,mapping_digest,active,
                           created_at,created_by,official_office_id,
                           official_warehouse_name,official_office_name,
                           official_office_city,official_evidence_digest
                       ) VALUES(?,?,?,?,1,?,?,?,?,?,?,?)""",
                    (
                        mapping_id, request["seller_warehouse_id"], request["facility_id"],
                        mapping_digest, now, _actor(actor), official["office_id"],
                        official["warehouse_name"], official["office_name"],
                        official["office_city"], official["evidence_digest"],
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise WbFbsWarehouseRegistryError(
                    "active_binding_conflict",
                    "WB warehouse or internal facility already has an active binding",
                    http_status=409,
                ) from exc
            result = {
                "mapping_id": mapping_id,
                "seller_warehouse_id": int(request["seller_warehouse_id"]),
                "facility_id": str(request["facility_id"]),
                "mapping_digest": mapping_digest,
                "bounded_recovery_scope": {
                    "seller_warehouse_id": int(request["seller_warehouse_id"]),
                    "only_unresolved_identities": True,
                    "global_backlog_replay": False,
                    "automatic_replay_started": False,
                },
            }
            confirmation_id = "fbsbind_" + hashlib.sha256(
                selected.encode("utf-8")
            ).hexdigest()[:28]
            from packages.application.operator_facility_mappings import binding_receipt
            retained_receipt = binding_receipt(conn, request, mapping_id, now)
            conn.execute(
                f"""INSERT INTO {BINDING_CONFIRMATIONS_TABLE}(
                       confirmation_id,request_id,mapping_id,actor,confirmed_at,result_digest,operator_receipt_json
                   ) VALUES(?,?,?,?,?,?,?)""",
                (
                    confirmation_id, selected, mapping_id, _actor(actor), now,
                    _fingerprint(result), retained_receipt,
                ),
            )
            conn.commit()
            return {"contract": "wb_fbs_exact_binding_result_v1", **result, "idempotent": False}

    def _binding_result(
        self, confirmation: Mapping[str, Any], *, idempotent: bool
    ) -> dict[str, Any]:
        with _connect_readonly(self.db_path) as conn:
            mapping = conn.execute(
                f"SELECT * FROM {WAREHOUSE_MAPPINGS_TABLE} WHERE mapping_id=?",
                (confirmation["mapping_id"],),
            ).fetchone()
        return {
            "contract": "wb_fbs_exact_binding_result_v1",
            "mapping_id": str(mapping["mapping_id"]),
            "seller_warehouse_id": int(mapping["seller_warehouse_id"]),
            "facility_id": str(mapping["facility_id"]),
            "mapping_digest": str(mapping["mapping_digest"]),
            "bounded_recovery_scope": {
                "seller_warehouse_id": int(mapping["seller_warehouse_id"]),
                "only_unresolved_identities": True,
                "global_backlog_replay": False,
                "automatic_replay_started": False,
            },
            "idempotent": idempotent,
        }


def _complete_source_generation(conn: sqlite3.Connection, *, generation_id: str | None = None) -> dict[str, Any]:
    required_run_columns = {
        "policy_version",
        "catalog_scope_json",
        "warehouse_scope_json",
        "generation_digest",
    }
    if not required_run_columns <= _column_names(conn, REGISTRY_RUNS_TABLE):
        return {
            "status": "unavailable",
            "complete": False,
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
        }
    run = conn.execute(
        f"""SELECT * FROM {REGISTRY_RUNS_TABLE}
             WHERE status='success' AND complete=1 AND policy_version=?
               AND (? IS NULL OR run_id=?)
             ORDER BY run_sequence DESC LIMIT 1""",
        (COMPLETE_CATALOG_OMISSION_ZERO_POLICY, generation_id, generation_id),
    ).fetchone()
    if run is None:
        return {
            "status": "unavailable",
            "complete": False,
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
        }
    try:
        catalog_scope = json.loads(str(run["catalog_scope_json"] or "{}"))
        warehouse_scope = json.loads(str(run["warehouse_scope_json"] or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {
            "status": "inconsistent",
            "complete": False,
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
            "generation_id": str(run["run_id"]),
        }
    stock_runs = conn.execute(
        f"""SELECT * FROM {STOCK_RUNS_TABLE}
             WHERE registry_run_id=? ORDER BY seller_warehouse_id""",
        (run["run_id"],),
    ).fetchall()
    warehouse_rows: list[dict[str, Any]] = []
    actual_dense_row_count = 0
    explicit_wb_row_count = 0
    explicit_zero_count = 0
    omitted_requested_zero_count = 0
    for stock in stock_runs:
        counts = conn.execute(
            f"""SELECT COUNT(*) AS row_count,
                       SUM(CASE WHEN provenance='explicit_wb_row' THEN 1 ELSE 0 END)
                           AS explicit_count,
                       SUM(CASE WHEN provenance='explicit_wb_row' AND amount=0 THEN 1 ELSE 0 END)
                           AS explicit_zero_count,
                       SUM(CASE WHEN provenance='omitted_requested_zero' THEN 1 ELSE 0 END)
                           AS omitted_count
                  FROM {STOCK_ROWS_TABLE} WHERE run_id=?""",
            (stock["run_id"],),
        ).fetchone()
        row_count = int(counts["row_count"] or 0)
        explicit_count = int(counts["explicit_count"] or 0)
        explicit_zero = int(counts["explicit_zero_count"] or 0)
        omitted_count = int(counts["omitted_count"] or 0)
        actual_dense_row_count += row_count
        explicit_wb_row_count += explicit_count
        explicit_zero_count += explicit_zero
        omitted_requested_zero_count += omitted_count
        official = next(
            (
                item
                for item in warehouse_scope.get("warehouses") or []
                if int(item.get("seller_warehouse_id") or 0)
                == int(stock["seller_warehouse_id"])
            ),
            {},
        )
        warehouse_rows.append(
            {
                "seller_warehouse_id": int(stock["seller_warehouse_id"]),
                "official_office_id": int(official.get("official_office_id") or 0),
                "facility_id": str(official.get("facility_id") or ""),
                "mapping_id": str(official.get("mapping_id") or ""),
                "complete": bool(stock["complete"]),
                "requested_chrt_count": int(stock["requested_chrt_count"]),
                "dense_row_count": row_count,
                "explicit_wb_row_count": explicit_count,
                "explicit_zero_count": explicit_zero,
                "omitted_requested_zero_count": omitted_count,
                "source_digest": str(stock["source_digest"]),
            }
        )
    warehouse_count = int(warehouse_scope.get("warehouse_count") or 0)
    requested_chrt_count = int(catalog_scope.get("requested_chrt_count") or 0)
    expected_dense_row_count = warehouse_count * requested_chrt_count
    readback_complete = bool(
        warehouse_count > 0
        and requested_chrt_count > 0
        and len(stock_runs) == warehouse_count
        and all(bool(row["complete"]) for row in stock_runs)
        and all(
            int(row["requested_chrt_count"]) == requested_chrt_count
            and int(row["dense_row_count"]) == requested_chrt_count
            and int(row["explicit_chrt_count"]) + int(row["omitted_zero_count"])
            == requested_chrt_count
            for row in stock_runs
        )
        and actual_dense_row_count == expected_dense_row_count
        and explicit_wb_row_count + omitted_requested_zero_count
        == expected_dense_row_count
    )
    return {
        "status": "complete" if readback_complete else "inconsistent",
        "complete": readback_complete,
        "generation_id": str(run["run_id"]),
        "generation_digest": str(run["generation_digest"]),
        "policy_version": str(run["policy_version"]),
        "started_at": str(run["started_at"]),
        "completed_at": str(run["completed_at"]),
        "catalog_scope": catalog_scope,
        "warehouse_scope": {
            "status": str(warehouse_scope.get("status") or ""),
            "complete": bool(warehouse_scope.get("complete")),
            "warehouse_count": warehouse_count,
            "scope_digest": str(warehouse_scope.get("scope_digest") or ""),
        },
        "cardinality": {
            "warehouse_count": warehouse_count,
            "requested_chrt_count": requested_chrt_count,
            "expected_dense_row_count": expected_dense_row_count,
            "actual_dense_row_count": actual_dense_row_count,
            "explicit_wb_row_count": explicit_wb_row_count,
            "explicit_zero_count": explicit_zero_count,
            "omitted_requested_zero_count": omitted_requested_zero_count,
        },
        "warehouses": warehouse_rows,
    }


def _normalize_official_registry(
    warehouses: list[Any], offices: list[Any]
) -> tuple[list[dict[str, Any]], str, bool]:
    offices_by_id: dict[int, Any] = {}
    duplicate_office_ids: set[int] = set()
    for office in offices:
        office_id = int(office.office_id)
        if office_id in offices_by_id:
            duplicate_office_ids.add(office_id)
        offices_by_id[office_id] = office
    warehouse_ids: set[int] = set()
    rows: list[dict[str, Any]] = []
    complete = not duplicate_office_ids
    for warehouse in warehouses:
        warehouse_id = int(warehouse.warehouse_id)
        if warehouse_id in warehouse_ids:
            complete = False
        warehouse_ids.add(warehouse_id)
        office = offices_by_id.get(int(warehouse.office_id))
        if office is None:
            complete = False
        row = {
            "seller_warehouse_id": warehouse_id,
            "office_id": int(warehouse.office_id),
            "warehouse_name": str(warehouse.name),
            "office_name": str(office.name) if office else "",
            "office_city": str(office.city) if office else "",
            "office_federal_district": str(office.federal_district) if office else "",
            "cargo_type": warehouse.cargo_type,
            "delivery_type": warehouse.delivery_type,
            "is_deleting": bool(warehouse.is_deleting),
            "is_processing": bool(warehouse.is_processing),
        }
        row["evidence_digest"] = _fingerprint(row)
        rows.append(row)
    rows.sort(key=lambda row: int(row["seller_warehouse_id"]))
    material = {
        "warehouses": rows,
        "offices": [
            {
                "office_id": office_id,
                "name": str(offices_by_id[office_id].name),
                "city": str(offices_by_id[office_id].city),
                "federal_district": str(offices_by_id[office_id].federal_district),
            }
            for office_id in sorted(offices_by_id)
        ],
    }
    return rows, _fingerprint(material), complete


def _empty_read_model(status: str) -> dict[str, Any]:
    return {
        "contract": CONTRACT_NAME,
        "status": status,
        "registry": None,
        "latest_attempt": None,
        "source_generation": {
            "status": "unavailable",
            "complete": False,
            "policy_version": COMPLETE_CATALOG_OMISSION_ZERO_POLICY,
        },
        "warehouses": [],
        "waiting_facilities": [],
        "policy": {
            "binding": "exact_official_id_only",
            "cardinality": "one_active_wb_warehouse_to_one_fbs_facility",
            "wb_stock_role": "reconciliation_only",
            "missing_row_is_zero": False,
            "complete_catalog_omission_zero_policy": (
                COMPLETE_CATALOG_OMISSION_ZERO_POLICY
            ),
            "order_collector_dependency": False,
        },
    }


def _ensure_columns(
    conn: sqlite3.Connection,
    table: str,
    columns: tuple[tuple[str, str], ...],
) -> None:
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, declaration in columns:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


def _connect_readonly(path: Path) -> sqlite3.Connection:
    from packages.application.web_vitrina_window_read_context import borrowed_operational_connection
    borrowed = borrowed_operational_connection(path)
    if borrowed is not None:
        return borrowed
    from packages.application.fbs_current_snapshot_policy import open_current_snapshot_readonly
    return open_current_snapshot_readonly(path)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _fingerprint(value: Any) -> str:
    return "sha256:" + hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _request_id(value: Any) -> str:
    token = str(value or "").strip()
    if not (8 <= len(token) <= 120) or any(ord(char) < 32 for char in token):
        raise WbFbsWarehouseRegistryError(
            "invalid_request_id", "request_id must contain 8..120 safe characters"
        )
    return token


def _identity(value: Any, field: str) -> str:
    token = str(value or "").strip()
    if not token or len(token) > 160 or any(ord(char) < 32 for char in token):
        raise WbFbsWarehouseRegistryError(
            f"invalid_{field}", f"{field} is invalid"
        )
    return token


def _positive_int(value: Any, field: str) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise WbFbsWarehouseRegistryError(
            f"invalid_{field}", f"{field} must be a positive integer"
        ) from exc
    if result <= 0:
        raise WbFbsWarehouseRegistryError(
            f"invalid_{field}", f"{field} must be a positive integer"
        )
    return result


def _actor(value: Any) -> str:
    return _identity(value, "actor")


def _safe_error(exc: Exception) -> str:
    # Provider messages may include credentials or raw response bodies.
    if type(exc) is _DuplicateStockIdentity:
        return 'duplicate_stock_identity'
    return 'official_fbs_timeout' if type(exc) is TimeoutError else 'official_fbs_acquisition_failed'


def _freshness(snapshot_at: str, observed_at: str, *, max_age_seconds: int = 30 * 60) -> str:
    try:
        snapshot = datetime.fromisoformat(str(snapshot_at).replace("Z", "+00:00"))
        observed = datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
    except ValueError:
        return "unavailable"
    age = observed - snapshot
    if age < -timedelta(minutes=5):
        return "invalid_future_timestamp"
    return "fresh" if age <= timedelta(seconds=max_age_seconds) else "stale"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def dated_stock_observations(conn, *, business_date, nm_ids, verified_runs=None, include_candidates=False):
    """All confirmed per-warehouse FBS observations on a business date.

    A positive observation proves applicability even if another warehouse is
    unavailable. Zero observations do not prove all-day absence: scheduling
    coverage is deliberately unknown. No generation or business row is written.
    """
    from packages.business_time import CANONICAL_BUSINESS_TIMEZONE
    from datetime import date, time
    day = date.fromisoformat(business_date)
    start = datetime.combine(day, time(), tzinfo=CANONICAL_BUSINESS_TIMEZONE)
    end = start + timedelta(days=1)
    # None requests every observed identity, including cards missing from the current directory.
    observations = {int(nm): [] for nm in nm_ids} if nm_ids is not None else {}
    if include_candidates and verified_runs is None:
        verified_runs = []
    if not {REGISTRY_RUNS_TABLE, STOCK_RUNS_TABLE, STOCK_ROWS_TABLE} <= _table_names(conn):
        return observations
    if not {'generation_digest', 'catalog_digest', 'policy_version'} <= _column_names(conn, REGISTRY_RUNS_TABLE):
        return observations
    cursor = conn.execute(
        f'SELECT s.*, g.generation_digest, g.catalog_digest FROM {STOCK_RUNS_TABLE} s '
        f'JOIN {REGISTRY_RUNS_TABLE} g ON g.run_id=s.registry_run_id '
        "WHERE g.status='success' AND g.complete=1 AND g.policy_version=? "
        "AND g.generation_digest!='' AND g.generation_digest=g.source_digest "
        'AND julianday(s.snapshot_at)>=julianday(?) AND julianday(s.snapshot_at)<julianday(?) '
        'ORDER BY s.snapshot_at,s.run_id', (COMPLETE_CATALOG_OMISSION_ZERO_POLICY, start.isoformat(), end.isoformat()))
    columns = [column[0] for column in cursor.description]
    for record in cursor:
        run = dict(zip(columns, record))
        if run['status'] != 'success' or not run['complete'] or run.get('policy_version') != COMPLETE_CATALOG_OMISSION_ZERO_POLICY:
            continue
        try:
            scope = json.loads(run['identity_scope_json'])
            cursor_rows = conn.execute(f'SELECT * FROM {STOCK_ROWS_TABLE} WHERE run_id=? ORDER BY chrt_id', (run['run_id'],))
            names = [column[0] for column in cursor_rows.description]
            rows = [{key: value for key, value in zip(names, record) if key != 'run_id'} for record in cursor_rows]
            if (not scope.get('complete') or not run['catalog_digest'] or scope.get('scope_digest') != run['catalog_digest']
                    or len(rows) != run['requested_chrt_count']):
                continue
            if any(row.get('evidence_digest') != _fingerprint({k: v for k, v in row.items() if k != 'evidence_digest'}) for row in rows):
                continue
            if _fingerprint({'requested': [row['chrt_id'] for row in rows], 'returned': rows, 'identity_scope': scope}) != run['source_digest']:
                continue
            totals = {}
            for row in rows:
                amount = row['amount']
                if type(amount) is not int or amount < 0:
                    raise ValueError('invalid_fbs_observation_quantity')
                totals[row['nm_id']] = totals.get(row['nm_id'], 0) + amount
            if verified_runs is not None:
                mapping = [{"chrt_id": row["chrt_id"], "nm_id": row["nm_id"]} for row in rows]
                if (scope.get("mapping_digest") == _fingerprint(mapping) and
                        all(row["seller_warehouse_id"] == run["seller_warehouse_id"] for row in rows)):
                    verified_runs.append((run, rows))
            for nm, quantity in totals.items():
                if nm_ids is None or nm in observations:
                    observations.setdefault(nm, []).append({'value': quantity, 'observed_at': run['snapshot_at'],
                        'run_id': run['run_id'], 'generation_id': run['registry_run_id'], 'generation_digest': run['generation_digest'],
                        'seller_warehouse_id': run['seller_warehouse_id'], 'source_digest': run['source_digest'],
                        'scope': 'confirmed_warehouse_observation', 'day_coverage': 'observations_only'})
        except (KeyError, TypeError, ValueError):
            continue
    if include_candidates and CANDIDATE_OBSERVATIONS in _table_names(conn):
        from packages.application.fbs_candidate_observations import extend_observations
        extend_observations(conn, start=start.isoformat(), end=end.isoformat(), observations=observations,
                            runs=verified_runs, all_skus=nm_ids is None)
    return observations
