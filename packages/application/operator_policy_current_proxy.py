"""Receipt for a current-day Proxy command consumed by the ordinary catalog Ready writer."""
from __future__ import annotations

from contextlib import closing
import json

from packages.application import operator_policy as policy, ready_publication as ready
from packages.application import vitrina_economics as catalog
from packages.application.calculation_parameters_v4 import _parameter_fingerprint as proxy4_fingerprint
from packages.application.web_vitrina_management_history import data_sheet, dated_parameters

CONSUMER = "current_catalog_proxy_ready_v1"
VERSIONS = {"legacy_proxy": 3, "proxy_v4_tax": 4}


def owned_queue_rows(conn):
    """An operator-bound request is acknowledged alongside its exact publication."""
    if not policy.exists(conn, policy.BINDINGS):
        return set()
    return {tuple(row) for row in conn.execute(f"""
        SELECT json_extract(b.native_json,'$.queue_id'),json_extract(b.native_json,'$.identity')
        FROM {policy.BINDINGS} b JOIN {policy.TABLE} c USING(operation_id)
        JOIN sheet_vitrina_v1_proxy_targeted_recalc_queue q
          ON q.request_id=json_extract(b.native_json,'$.queue_id')
          AND q.settings_version_id=json_extract(b.native_json,'$.identity')
        WHERE q.status IN ('pending','failed') AND c.kind='legacy_proxy' AND c.effective_date>=? AND b.role='source'
    """, (catalog.EFFECTIVE_DATE,))}


def _checked_cells(saved, projected, day, version, identity):
    """The stored values, dated operands and version must match the native calculation."""
    actual_sheet, expected_sheet = data_sheet(saved), data_sheet(projected)
    index = expected_sheet["header"].index(day)
    if actual_sheet["header"] != expected_sheet["header"]:
        return None
    actual = {row[1]: row for row in actual_sheet["rows"]}
    expected = {row[1]: row for row in expected_sheet["rows"]}
    actual_cells = saved["metadata"].get("server_cell_presentation", {})
    expected_cells = projected["metadata"]["server_cell_presentation"]
    profits = f"proxy_profit_{version}_rub"
    scopes = sorted(key.split("|", 1)[0] for key in expected
                    if key.startswith("SKU:") and key.endswith("|" + profits))
    if not scopes:
        return None
    sku_metrics = [profits, f"proxy_margin_{version}_pct"]
    totals = ["total_" + profits, f"proxy_margin_{version}_pct_total"]
    if version == 4:
        sku_metrics.append("proxy_margin_per_unit_rub")
        totals.append("proxy_margin_per_unit_rub_total")
    keys = [scope + "|" + metric for scope in scopes for metric in sku_metrics]
    keys.extend("TOTAL|" + metric for metric in totals)
    evidence = []
    for key in keys:
        row = actual.get(key, ())
        target = expected.get(key, ())
        cell = actual_cells.get(key, {}).get(day, {})
        if (len(row) <= index or len(target) <= index or row[index] != target[index]
                or cell.get("calculation_contract") != "catalog_economics_v1"
                or cell.get("source_as_of_date") != day
                or cell != expected_cells.get(key, {}).get(day)
                or (key.startswith("SKU:") and cell.get("evidence", {}).get("parameter_version") != identity)):
            return None
        evidence.append((key, row[index], cell))
    return {"sku_count": len(scopes), "cell_count": len(keys), "cells_digest": policy.digest(evidence)}


def prepare(db_path, encoded, *, day, date_columns):
    if day < catalog.EFFECTIVE_DATE or day not in date_columns:
        return []
    with closing(policy.readonly(db_path)) as conn:
        if not policy.exists(conn):
            return []
        # The catalog now recomputes only V4. Copied V3 cells cannot prove a
        # new publication. Keep V3 in VERSIONS for already committed receipts.
        rows = list(conn.execute(f"""
            SELECT c.*,b.attempt,b.native_json FROM {policy.TABLE} c JOIN {policy.BINDINGS} b
              ON c.operation_id=b.operation_id AND b.role='source'
            WHERE c.effective_date=? AND c.kind='proxy_v4_tax' AND c.state IN ('pending','native_applied')
              AND b.attempt=(SELECT max(t.attempt) FROM {policy.BINDINGS} t
                             WHERE t.operation_id=c.operation_id AND t.role='source')
              AND NOT EXISTS (SELECT 1 FROM {policy.BINDINGS} x WHERE x.operation_id=b.operation_id
                              AND x.attempt=b.attempt AND x.role IN ('recovery','publication'))
            ORDER BY c.accepted_at,c.operation_id
        """, (day,)))
        if not rows:
            return []
        parameters = dated_parameters(conn, day)
    if parameters is None:
        return []
    saved = json.loads(encoded)
    projected = catalog.project_catalog_economics(saved, day=day, parameters=parameters)
    candidates = []
    for row in rows:
        version = VERSIONS[row["kind"]]
        native = json.loads(row["native_json"])
        parameter = parameters[version - 3]
        fingerprint = parameter.fingerprint if version == 3 else proxy4_fingerprint(parameter)
        if parameter.version_id != native["identity"] or fingerprint != native["row"]["fingerprint"]:
            continue
        cells = _checked_cells(saved, projected, day, version, parameter.version_id)
        if cells:
            candidates.append((policy.command_from_row(row, row["attempt"]), native,
                               {**cells, "consumer": CONSUMER, "dates": [day], "readback_verified": True,
                                "exact_version": parameter.version_id, "parameter_fingerprint": fingerprint}))
    return candidates


def valid(conn, operation_id, native, proof):
    if (not operation_id or proof.get("dates") != [native["effective_date"]]
            or proof.get("parameter_fingerprint") != native["row"]["fingerprint"]
            or proof.get("exact_version") != native["identity"] or proof.get("readback_verified") is not True):
        return False
    receipt = conn.execute("""
        SELECT after_digest,json_extract(diagnostics_json,?) FROM sheet_vitrina_v1_ready_publications
        WHERE operation_id=? AND attempt_id=? AND bundle_version=? AND as_of_date=?
          AND ready_required=1 AND state='complete' AND kind IN ('ready','book_ready')
    """, ("$.current_proxy_proofs." + operation_id, proof.get("publication_operation_id"),
          proof.get("publication_attempt_id"), proof.get("bundle_version"), proof.get("as_of_date"))).fetchone()
    return bool(receipt and receipt[0] == proof.get("ready_digest") and receipt[1] == policy.digest(proof))



def _visible_current_target(conn, bundle, as_of_date, day):
    # Window V3 prefers an exact row, then the current bundle's default row
    # covering this day. Both decisions use small indexed identities. A
    # recovery-only covering row cannot confirm today's operator command.
    from packages.application.web_vitrina_management_history import yesterday_date
    active = conn.execute("SELECT bundle_version FROM registry_upload_current_state WHERE slot=1").fetchone()
    if not active or active[0] != bundle:
        return False
    exact = conn.execute("""SELECT bundle_version,as_of_date FROM sheet_vitrina_v1_ready_snapshots
        WHERE as_of_date=? ORDER BY activated_at DESC,refreshed_at DESC,as_of_date DESC,bundle_version DESC
        LIMIT 1""", (day,)).fetchone()
    if exact:
        return tuple(exact) == (bundle, as_of_date)
    preferred = yesterday_date(day)
    default = conn.execute("""SELECT as_of_date FROM sheet_vitrina_v1_ready_snapshots WHERE bundle_version=?
        ORDER BY (as_of_date=?) DESC,as_of_date DESC LIMIT 1""", (bundle, preferred)).fetchone()
    return bool(default and default[0] == as_of_date)

def acknowledge(conn, candidates, *, bundle, as_of_date, operation_id, attempt_id, ready_digest, finished_at):
    if not candidates or not _visible_current_target(conn, bundle, as_of_date, candidates[0][2]["dates"][0]):
        return
    # Read the one actual row after its native publication in this same transaction.
    saved = conn.execute("SELECT plan_json FROM sheet_vitrina_v1_ready_snapshots WHERE bundle_version=? AND as_of_date=?",
                         (bundle, as_of_date)).fetchone()
    if not saved or ready.digest(saved[0]) != ready_digest:
        raise ready.ReadyPublicationConflict("current_proxy_ready_changed")
    for command, expected_native, checks in candidates:
        row = conn.execute(f"SELECT state FROM {policy.TABLE} WHERE operation_id=?", (command.operation_id,)).fetchone()
        if not row or row[0] not in {"pending", "native_applied"}:
            continue
        native = policy.actual_bound(conn, command)
        if native != expected_native or policy.binding(conn, command.operation_id, "recovery", command.attempt):
            continue
        proof = {**checks, "bundle_version": bundle, "as_of_date": as_of_date,
                 "publication_operation_id": operation_id, "publication_attempt_id": attempt_id,
                 "ready_digest": ready_digest}
        conn.execute("""
            UPDATE sheet_vitrina_v1_ready_publications SET diagnostics_json=json_set(diagnostics_json,?,?)
            WHERE operation_id=? AND attempt_id=? AND state='complete' AND after_digest=?
        """, ("$.current_proxy_proofs." + command.operation_id, policy.digest(proof), operation_id, attempt_id, ready_digest))
        policy._record_publication(conn, command, native, proof, finished_at)
