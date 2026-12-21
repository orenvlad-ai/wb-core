"""Dated drilldown on a physical WB cell. Never an input to stock or valuation."""
from dataclasses import dataclass, replace
import json

from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.inventory_planning_read_model import FORMULA_VERSION, WB_SNAPSHOTS_TABLE
from packages.application.inventory_quantity import CONTRACT as QUANTITY_CONTRACT, WB_KIND, quantity
from packages.application.official_wb_physical_read import read_official_wb_physical_snapshot
from packages.application.warehouse_functional import _stable_id
from packages.application.web_vitrina_official_fbs import WB_TOTAL, is_frozen_official_inventory_quantity


CONTRACT = "wb_physical_districts_v1"
VERSIONS = "sheet_vitrina_v1_warehouse_functional_versions"


@dataclass(frozen=True)
class _Binding:
    observed_at: str
    version_id: str = ""
    snapshot_id: str = ""
    raw_digest: str = ""
    roster_digest: str = ""


def _binding(row, day, planning):
    """Use only the final cell's identity, never the latest snapshot for its date."""
    cell = row.presentation_by_date.get(day, {})
    value = row.values_by_date.get(day)
    if type(value) not in (int, float) or cell.get("state") == "unavailable":
        return None
    if is_frozen_official_inventory_quantity(row.metric_key, day, cell):
        wb = cell["wb_source"]
        if quantity(cell["wb_component_value"]) != value:
            return None
        return _Binding(wb["observed_at"], wb["version_id"], wb["snapshot_id"], wb["source_digest"])
    if cell.get("source") == cell.get("quality_state") == FORMULA_VERSION and day == planning.get("snapshot_date"):
        if planning.get("snapshot_id") and planning.get("snapshot_digest") and planning.get("fetched_at"):
            return _Binding(planning["fetched_at"], snapshot_id=planning["snapshot_id"],
                            raw_digest=planning["snapshot_digest"])
    if cell.get("source") == QUANTITY_CONTRACT and len(cell.get("quantity_sources", [])) == 1:
        source = cell["quantity_sources"][0]
        proof = source.get("provenance", {})
        roster = proof.get("source_refs", {}).get("roster_digest")
        if (proof.get("semantic_kind") == WB_KIND and proof.get("business_date") == day
                and proof.get("physical") == value == source.get("value") and roster
                and source.get("source_revision") and source.get("source_watermark")):
            return _Binding(source["source_watermark"], source["source_revision"], roster_digest=roster)
    return None


def _snapshot(conn, day, pin, now):
    """The bound inventory contract stores a version, the official overlay a snapshot."""
    snapshot_id = pin.snapshot_id
    if not snapshot_id:
        version = conn.execute(f"SELECT source_watermarks_json FROM {VERSIONS} WHERE version_id=?",
                               (pin.version_id,)).fetchone()
        if not version:
            return None
        source_id = json.loads(version[0])["wb_snapshot"]["snapshot_id"]
        snapshot_id = _stable_id("wbsnapv", {"version_id": pin.version_id, "source_snapshot_id": source_id})
    row = conn.execute(f"SELECT requested_nm_ids_json FROM {WB_SNAPSHOTS_TABLE} WHERE snapshot_id=?",
                       (snapshot_id,)).fetchone()
    if not row:
        return None
    universe = json.loads(row[0])
    wb = read_official_wb_physical_snapshot(conn, universe=universe, day=day, now=now, snapshot_id=snapshot_id)
    if (not wb.get("districts") or wb["observed_at"] != pin.observed_at
            or pin.version_id and pin.version_id != wb["version_id"]
            or pin.raw_digest and pin.raw_digest != wb["source_digest"]
            or pin.roster_digest and pin.roster_digest != fingerprint(sorted(universe))):
        return None
    return wb


def _detail(wb, value, members):
    """Only explicitly observed buckets contribute. An omitted bucket stays absent."""
    if members is None:
        quantities = {key: part["total"] for key, part in wb["districts"].items()}
        expected = wb["total"]
    else:
        if not members or not members <= wb["skus"].keys():
            return None
        expected = sum(wb["skus"][nm] for nm in members)
        quantities = {key: sum(part["skus"][nm] for nm in seen)
                      for key, part in wb["districts"].items() if (seen := members & part["skus"].keys())}
    if not quantities or sum(quantities.values()) != value or value != expected:
        return None
    return dict(day=wb["date"], snapshot_id=wb["snapshot_id"], version_id=wb["version_id"],
                source_digest=wb["source_digest"], observed_at=wb["observed_at"],
                total=expected, districts=quantities)


def add_wb_districts(rows, *, conn, planning, now):
    """Attach per-date proofs outside the 16-field cells and the static metric catalog."""
    stock = [row for row in rows if row.metric_key.removeprefix("total_") == WB_TOTAL]
    if not stock or conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN (?,?)",
                                 (WB_SNAPSHOTS_TABLE, VERSIONS)).fetchone()[0] != 2:
        return rows
    updates = {}
    for day in {day for row in stock for day in row.values_by_date}:
        snapshots, sources = {}, {}
        for row in stock:
            if row.scope_kind == "GROUP":
                continue
            try:
                pin = _binding(row, day, planning)
                if pin is None:
                    continue
                if pin not in snapshots:
                    # A broken optional source should only be attempted once per date.
                    snapshots[pin] = None
                    snapshots[pin] = _snapshot(conn, day, pin, now)
            except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
                continue
            wb = snapshots[pin]
            if not wb:
                continue
            value = row.values_by_date[day]
            members = None if row.scope_kind == "TOTAL" else {str(row.nm_id)}
            if members and value == wb["skus"].get(str(row.nm_id)):
                sources[row.scope_key] = wb
            if proof := _detail(wb, value, members):
                updates.setdefault(row.row_id, {})[day] = proof
        for row in stock:
            if row.scope_kind != "GROUP":
                continue
            cell = row.presentation_by_date.get(day, {})
            # The aggregator owns dated membership, including historical moves.
            scopes = cell.get("calculation_scope", [])
            if (cell.get("source_as_of_date") != day or cell.get("state") == "unavailable"
                    or not scopes or len(set(scopes)) != len(scopes) or not set(scopes) <= sources.keys()
                    or cell.get("aggregation_evidence", {}).get("missing_nm_ids")):
                continue
            wb = sources[scopes[0]]
            if any(sources[scope]["snapshot_id"] != wb["snapshot_id"] for scope in scopes):
                continue
            members = {scope.removeprefix("SKU:") for scope in scopes}
            if proof := _detail(wb, row.values_by_date[day], members):
                updates.setdefault(row.row_id, {})[day] = proof
    result = []
    for row in rows:
        if row.row_id in updates:
            cells = dict(row.presentation_by_date)
            for day, proof in updates[row.row_id].items():
                provenance = dict(cells[day].get("source_provenance") or {})
                provenance[CONTRACT] = proof
                cells[day] = dict(cells[day], source_provenance=provenance)
            row = replace(row, presentation_by_date=cells)
        result.append(row)
    return result
