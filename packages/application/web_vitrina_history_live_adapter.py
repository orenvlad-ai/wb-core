"""Opt-in live RO bridge. No scheduler, HTTP, source writes or raw Finance scan.

Native transactional revisions are alarms, not all-history dependency epochs.
The private cache stores proofs/row headers only, never operational DB copies.
Resource rejection keeps the previous edition; partially warmed headers can be
reused by the next explicit candidate run.
"""
from __future__ import annotations

from contextlib import closing, nullcontext, ExitStack
from dataclasses import asdict
from datetime import datetime, date, timedelta
from itertools import groupby
from pathlib import Path
import json
import re
import sqlite3
import sys
import time
import zlib

from packages.application.sheet_vitrina_v1_archived_metrics import RETIRED_REGIONAL_METRIC_KEYS
from packages.application.ready_publication import (
    MATERIAL_TABLES, INVENTORY_PREPARATION_TABLES, ensure_publication_schema,
    capture_authority, check_pinned_authority,
)
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest, dates_between
from packages.application.web_vitrina_history_store import HistoryStore, HistoryUnavailable, _atomic, _read
from packages.application.web_vitrina_window_read_context import window_read_context, active_window_read_context
from packages.application.web_vitrina_window_v3 import (
    _ReadyHeader, _select_bindings, _row_header_keys, _current_supplier_certification_material,
)
from packages.application.sheet_vitrina_v1_web_vitrina import default_business_as_of_date
from packages.application.sheet_vitrina_v1_buyout_percent import (
    SALES_FUNNEL_HISTORY_SOURCE_KEY, BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
    BUYOUT_OBSERVATION_SOURCE_KEY, ESTIMATED_BUYOUT_FROM,
)
from packages.application.registry_upload_db_backed_runtime import _deserialize_sheet_vitrina_plan
from packages.application.calculation_parameters import PROXY_BLOCK_KEY
from packages.application.calculation_parameters_v4 import PROXY_V4_BLOCK_KEY
from packages.application import ff_pool_fbs_lifecycle as lifecycle
from packages.application.web_vitrina_fbs_lifecycle_last_good import load_owner_paused_fallback
from packages.application.owned_history_mismatch_diagnostics import capture_diagnostics
from packages.business_time import current_business_date_iso

PREFIX = "sheet_vitrina_v1_"
DATED_TABLES = {
    PREFIX + "warehouse_business_projection_current_rows": "as_of_date",
    PREFIX + "inventory_history_captures": "business_date",
    PREFIX + "inventory_history_finalizations": "business_date",
    PREFIX + "warehouse_wb_daily_cost": "as_of_date",
    PREFIX + "canonical_cost_daily_state": "as_of_date",
    PREFIX + "wb_cost_daily_state": "as_of_date",
}
STATIC_TABLES = {
    "registry_upload_config_v2", "registry_upload_metrics_v2", "registry_upload_formulas_v2",
    PREFIX + "nomenclature_items", PREFIX + "sku_groups", PREFIX + "ff_facilities",
    PREFIX + "ff_facility_profiles", PREFIX + "warehouse_functional_cutovers",
}
PARAMETERS = (PREFIX + "calculation_parameter_versions", PREFIX + "proxy_v4_parameter_versions")
POLICIES = (".auto-updates-policy.json", ".web-vitrina-fbs-lifecycle-last-good.json")
SOURCES = (SALES_FUNNEL_HISTORY_SOURCE_KEY, BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY, BUYOUT_OBSERVATION_SOURCE_KEY,
           'seller_funnel_snapshot', 'web_source_snapshot')


class LiveSourceUnavailable(HistoryUnavailable):
    pass


class _ProofReadFailure(RuntimeError):
    """An interrupted read must not be accepted as an unpriced SKU."""


class _ProofRows:
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return self.rows

    def fetchone(self):
        return next(self.rows, None)

    def fetchall(self):
        return list(self.rows)


class _IntakeProofReader:
    """Charge dated lot evidence to the same pinned capture as the book."""

    def __init__(self, adapter, connection):
        self.adapter = adapter
        self.connection = connection

    def execute(self, statement, parameters=()):
        return _ProofRows(self._read(statement, parameters))

    def _read(self, statement, parameters):
        adapter = self.adapter
        adapter.stats['queries'] += 1
        try:
            for row in self.connection.execute(statement, parameters):
                size = len(json.dumps(list(row), ensure_ascii=False, default=str).encode())
                if size > adapter.max_read_bytes - adapter.stats['bytes']:
                    raise _ProofReadFailure('bytes')
                if time.monotonic() >= adapter.deadline:
                    raise _ProofReadFailure('time')
                adapter.stats['bytes'] += size
                yield row
        except sqlite3.Error as exc:
            raise _ProofReadFailure('sqlite') from exc


def _require_live_sqlite_family(path: Path) -> None:
    """Reject sources whose RO open would need recovery or create WAL sidecars.

    Persistent WAL is allowed only with existing readable WAL/SHM. This is a
    preflight, not permission to switch source journal mode or repair its files.
    """
    try:
        with path.open("rb") as source:
            header = source.read(100)
        if header[:16] != b"SQLite format 3\x00" or len(header) != 100:
            raise LiveSourceUnavailable("live_sqlite_header_unknown:" + path.name)
        versions = tuple(header[18:20])
        journal = Path(str(path) + "-journal")
        try:
            journal_size = journal.stat().st_size
        except FileNotFoundError:
            journal_size = 0  # A concurrent commit may remove its journal.
        if journal_size:
            if versions != (1, 1):
                raise LiveSourceUnavailable("live_sqlite_journal_unknown:" + path.name)
            # A live rollback writer (RESERVED lock) or a zeroed PERSIST
            # journal is not a hot journal. Let SQLite prove readability using
            # its own locks/recovery check, never by guessing from file bytes.
            # mode=ro refuses hot-journal recovery (SQLITE_READONLY_ROLLBACK).
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                             uri=True, timeout=5)) as probe:
                    probe.execute("PRAGMA query_only=ON")
                    if probe.execute("PRAGMA query_only").fetchone()[0] != 1:
                        raise LiveSourceUnavailable("live_sqlite_journal_unknown:" + path.name)
                    probe.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except sqlite3.Error as exc:
                raise LiveSourceUnavailable("live_sqlite_journal_unknown:" + path.name) from exc
            # This probe grants no snapshot/authority: the actual window also
            # opens mode=ro/query_only and pins again, so later recovery fails.
        if versions == (1, 1):
            return
        if versions != (2, 2):
            raise LiveSourceUnavailable("live_sqlite_versions_unknown:" + path.name)
        with Path(str(path) + "-wal").open("rb") as wal:
            wal_header = wal.read(32)
        with Path(str(path) + "-shm").open("rb") as shm:
            shm_header = shm.read(32768)
        if (len(shm_header) != 32768 or
                (wal_header and (len(wal_header) != 32 or
                 wal_header[:4] not in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")))):
            raise LiveSourceUnavailable("live_sqlite_wal_family_unknown:" + path.name)
    except OSError as exc:
        raise LiveSourceUnavailable("live_sqlite_family_unavailable:" + path.name) from exc


def _quoted(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _sql_normal(sql: str) -> str:
    return "".join(sql.lower().split()).replace('"', '')


def _verify_revision_triggers(conn, tables: set[str]) -> None:
    """Compare actual alarm trigger bodies to today's native producer, not names."""
    with closing(sqlite3.connect(":memory:")) as expected:
        names = {*MATERIAL_TABLES, *INVENTORY_PREPARATION_TABLES,
                 "sheet_vitrina_v1_ready_snapshots", "temporal_source_snapshots",
                 "temporal_source_slot_snapshots"} & tables
        for name in sorted(names):
            columns = [r[1] for r in conn.execute("PRAGMA table_info(" + _quoted(name) + ")")]
            expected.execute("CREATE TABLE " + _quoted(name) + " (" +
                             ",".join(_quoted(c) + " TEXT" for c in columns) + ")")
        ensure_publication_schema(expected)  # Own in-memory schema ONLY.
        for name, sql in expected.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"):
            actual = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
            if not actual or _sql_normal(actual[0]) != _sql_normal(sql):
                raise LiveSourceUnavailable("native_revision_trigger_unknown:" + name)


def _active_labels(rows):
    return [row for row in rows if str(row[1]).rsplit("|", 1)[-1] not in RETIRED_REGIONAL_METRIC_KEYS]


def _registry_stock_anchor(blocks, key, suffix, slots):
    """Use only the registry roster when proving the old regional labels.

    Accounting appends stock_total for additional SKUs after materializing
    the registry. Those rows belong to both headers, but never had regions.
    """
    matches = [(i, group) for i, (metric, group) in enumerate(blocks) if metric == key]
    if not suffix or not matches:
        return None
    _, anchor = matches[0]
    pattern = r"SKU:[1-9][0-9]*[|]stock_total" if key == "stock_total" else r"TOTAL[|]total_stock_total"
    seen = set()
    for index, group in matches:
        for label, identity in group:
            if identity in seen or not re.fullmatch(pattern, identity):
                return None
            seen.add(identity)
            if group is anchor:
                if not label.endswith(": " + suffix):
                    return None
            elif (key != "stock_total" or label != "Товарный капитал"
                  or index + len(slots) <= slots[-1]):
                return None
    return anchor


def _previous_header_for_proof(rows, metrics, slots, hashes=None, donors=()):
    """Reconstruct only the dependency fingerprint, never the active catalog.

    Fresh full plans omit every displayed regional block. A partial refresh
    of an unmarked legacy plan records the actual removed block hashes: its
    donor may have come from a different registry during a capital refresh.
    """
    if not slots and hashes is None:
        return rows
    if (not slots or any(type(i) is not int for i in slots)
            or list(slots) != sorted(set(slots)) or len(_active_labels(rows)) != len(rows)):
        raise LiveSourceUnavailable("previous_ready_header_unproven")
    blocks = [(key, list(group)) for key, group in
              groupby(rows, key=lambda row: str(row[1]).rsplit("|", 1)[-1])]
    anchors = {key: _registry_stock_anchor(blocks, key, metrics[key][1], slots)
               for key in ('stock_total', 'total_stock_total') if key in metrics}
    candidates = []
    for metric, (scope, name, _) in sorted(metrics.items(), key=lambda item: item[1][2]):
        if metric not in RETIRED_REGIONAL_METRIC_KEYS:
            continue
        key = {"SKU": "stock_total", "TOTAL": "total_stock_total"}.get(scope)
        suffix = metrics[key][1] if key in metrics else None
        if not anchors.get(key):
            if hashes is not None:
                continue  # Only an exact hash match can admit a transferred block.
            raise LiveSourceUnavailable("previous_ready_header_unproven")
        block = [[label[:-len(suffix)] + name, identity.rsplit("|", 1)[0] + "|" + metric]
                 for label, identity in anchors[key]]
        candidates.append((metric, block))
    if hashes is not None:
        if len(hashes) != len(slots) or len(hashes) != len(set(hashes)):
            raise LiveSourceUnavailable("previous_ready_header_unproven")
        # Verify independently with the versioned compiler digest. A later
        # bundle may have hidden or renamed even the exact block we need.
        proven = {"sha256:" + digest(block): (metric, block) for metric, block in candidates}
        missing = set(hashes) - proven.keys()
        if missing:
            for donor in donors:
                for metric, group in groupby(donor, key=lambda row: str(row[1]).rsplit("|", 1)[-1]):
                    if metric in RETIRED_REGIONAL_METRIC_KEYS:
                        block = list(group)
                        signature = "sha256:" + digest(block)
                        if signature in missing:
                            proven[signature] = (metric, block)
                            missing.remove(signature)
                if not missing:
                    break
        if missing:
            raise LiveSourceUnavailable("previous_ready_header_unproven")
        candidates = [proven[h] for h in hashes]
    if len(candidates) != len(slots):
        raise LiveSourceUnavailable("previous_ready_header_unproven")
    for slot, candidate in zip(slots, candidates):
        if not 0 <= slot <= len(blocks):
            raise LiveSourceUnavailable("previous_ready_header_unproven")
        blocks.insert(slot, candidate)
    return [row for _, block in blocks for row in block]


def accepted_ready_dependency(epoch):
    """Preserve accepted READY objects across a reviewed, forward-only change.

    The current code epoch still protects activation, capture caches and leases. Only the
    dependency shared by immutable READY objects stays stable across the verified transitions.
    New READY snapshots invalidate their own dates through their normal source tokens.
    """
    contract = json.loads((Path(__file__).resolve().parents[2] /
        "artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json").read_text())
    return _ready_dependency(epoch, contract)


def _ready_dependency(epoch, contract):
    prefix = "wbc0069k16-reviewed-native-v1:"
    hashes = contract["formula_code_hashes"]
    if epoch != contract["formula_epoch"] or epoch != prefix + digest(hashes):
        return epoch
    # Unwind only the reviewed changes to immutable READY inputs. The daily
    # diagnostic uses separate receipts, never a new native history epoch.
    sales = contract.get("daily_sales_transition", {})
    regional = contract.get("regional_ready_transition", {})
    reader = contract.get("buyer_history_reader_transition", {})
    revision = epoch
    guard = contract.get("rolling_retention_transition", {})
    # Existing daily-sales cells are tied to the accepted Finance breakdown
    # by separate receipts. The fixed split must not reopen native READY days.
    settlements = contract.get("sales_settlements_transition", {})
    # This evidence affects a new Finance report only. A previously published
    # READY object still describes the exact report that was accepted then.
    transit = contract.get("fbo_sale_transit_transition", {})
    stock = contract.get("wb_stock_intake_transition", {})
    if not all(isinstance(t, dict) for t in (stock, transit, settlements)):
        return epoch
    # Guest observations and the derived SPP are new rows on newly accepted
    # snapshots only. No historical public price is reinterpreted as a guest.
    spp = contract.get("guest_spp_transition", {})
    if not isinstance(spp, dict):
        return epoch
    # Buyout uses an independently versioned, dated report. No READY object
    # changes globally. Explicit repairs and new reports invalidate only their dates.
    buyout = contract.get("buyout_estimate_transition", {})
    if not isinstance(buyout, dict):
        return epoch
    # PFC rows were rejected before this version. Only a new, dated stock
    # observation can supply them. Older READY input identities remain intact.
    pfc = contract.get("wb_pfc_transition", {})
    if not isinstance(pfc, dict):
        return epoch
    # A retained column whose accounting owner differed from its outer
    # snapshot previously failed group validation. The owner and the book
    # for already accepted dates do not change.
    binding = contract.get("retained_accounting_target_transition", {})
    if not isinstance(binding, dict):
        return epoch
    # A reviewed replacement changes its own READY digest. It is not a
    # request to recompile any unrelated date.
    manual = contract.get("retained_ads_correction_transition", {})
    if not isinstance(manual, dict):
        return epoch
    # Reviewed daily estimates only affect the receipts of the corresponding
    # Finance batches. No READY metric or historical inventory input is rewritten.
    finance = contract.get("reviewed_daily_estimates_transition", {})
    if not isinstance(finance, dict):
        return epoch
    # Revalidate the same approved quotes after book-only republication.
    quotes = contract.get("reviewed_quote_scope_transition", {})
    if not isinstance(quotes, dict):
        return epoch
    # Quotes are pinned during a new Ready build. The daily diagnostic has
    # its own Finance receipt. Neither changes an unrelated stored date.
    closed = contract.get("closed_cost_estimates_transition", {})
    if not isinstance(closed, dict):
        return epoch
    # Only resource handling changed. Existing READY objects still use identical
    # accounting digests and the same dated formulas.
    resources = contract.get("cycle_resources_transition", {})
    if not isinstance(resources, dict):
        return epoch
    # Only a newly priced Ready column can replace a retained projection.
    # Reading an unchanged date grants no permission to revise its reports.
    pricing = contract.get("retained_proxy_cost_transition", {})
    if not isinstance(pricing, dict):
        return epoch
    # Cycle proof scope and reuse only. No change to a stored READY formula.
    daily = contract.get("cycle_daily_proof_transition", {})
    if not isinstance(daily, dict):
        return epoch
    if revision == daily.get("to"):
        prior = daily.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "historical_receipt_completion", "vitrina_daily_sales", "wb_finance_daily",
            "web_vitrina_history_live_adapter")}
        if (set(daily) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != daily["from"] or revision != pricing.get("to"):
            return epoch
    if revision == pricing.get("to"):
        prior = pricing.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "day_capital_sources", "day_publication_retention", "vitrina_economics",
            "vitrina_last_known_cost", "web_vitrina_history_live_adapter")}
        if (set(pricing) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != pricing["from"] or revision != resources.get("to"):
            return epoch
    if revision == resources.get("to"):
        prior = resources.get("previous_hashes")
        expected = {"packages/application/fbs_accounting_runtime.py",
                    "packages/application/inventory_quantity.py",
                    "packages/application/web_vitrina_history_live_adapter.py"}
        if (set(resources) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != resources["from"] or revision != closed.get("to"):
            return epoch
    if revision == closed.get("to"):
        prior = closed.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "day_sources", "fbs_accounting_runtime", "sheet_vitrina_v1_web_vitrina",
            "vitrina_economics", "vitrina_last_known_cost", "wb_finance_daily",
            "wb_finance_weekly", "web_vitrina_history_live_adapter")}
        if (set(closed) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != closed["from"] or revision != quotes.get("to"):
            return epoch
    if revision == quotes.get("to"):
        prior = quotes.get("previous_hashes")
        expected = {"packages/application/wb_finance_daily.py",
                    "packages/application/web_vitrina_history_live_adapter.py"}
        if (set(quotes) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != quotes["from"] or revision != finance.get("to"):
            return epoch
    if revision == finance.get("to"):
        prior = finance.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "wb_finance_daily", "wb_finance_weekly", "fbo_intake_reporting", "web_vitrina_history_live_adapter")}
        if (set(finance) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != finance["from"] or revision != manual.get("to"):
            return epoch
    if revision == manual.get("to"):
        prior = manual.get("previous_hashes")
        expected = {"packages/application/day_publication_retention.py",
                    "packages/application/web_vitrina_history_live_adapter.py"}
        if (set(manual) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != manual["from"] or revision != binding.get("to"):
            return epoch
    if revision == binding.get("to"):
        prior = binding.get("previous_hashes")
        expected = {"packages/application/sheet_vitrina_v1_web_vitrina.py",
                    "packages/application/fbs_accounting_runtime.py",
                    "packages/application/web_vitrina_history_live_adapter.py"}
        if (set(binding) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != binding["from"] or revision != pfc.get("to"):
            return epoch
    if revision == pfc.get("to"):
        prior = pfc.get("previous_hashes")
        expected = {"packages/contracts/stocks_block.py", "packages/application/official_wb_physical_read.py",
                    "packages/application/web_vitrina_history_live_adapter.py"}
        if (set(pfc) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != pfc["from"] or revision != buyout.get("to"):
            return epoch
    if revision == buyout.get("to"):
        prior = buyout.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "sheet_vitrina_v1_web_vitrina", "sheet_vitrina_v1_buyout_percent",
            "calculation_parameters", "calculation_parameters_v4", "web_vitrina_group_blocks",
            "metric_completeness", "web_vitrina_history_live_adapter", "web_vitrina_source_history_repair",
            "web_vitrina_history_store")}
        if (set(buyout) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != buyout["from"] or revision != spp.get("to"):
            return epoch
    if revision == spp.get("to"):
        prior = spp.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "sheet_vitrina_v1_web_vitrina", "sheet_vitrina_v1_live_plan", "web_vitrina_group_blocks",
            "wb_buyer_authenticated_observations", "sheet_vitrina_v1_authenticated_buyer",
            "metric_completeness", "metric_directory_catalog", "web_vitrina_history_live_adapter")}
        added = {"packages/application/sheet_vitrina_v1_cycle_" + name + ".py" for name in ("guest", "spp")}
        if (set(spp) != {"from", "to", "previous_hashes", "added"} or not isinstance(prior, dict)
                or set(prior) != expected or spp.get("added") != sorted(added)
                or not hashes.keys() >= expected | added
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {key: prior.get(key, value) for key, value in hashes.items() if key not in added}
        revision = prefix + digest(hashes)
        if revision != spp.get("from") or revision != stock.get("to"):
            return epoch
    if revision == stock.get("to"):
        # Dated WB captures remain bound to their own snapshot. The additional
        # mixed-lot dependency is proved per day in _book, never for the archive
        # as a whole. Retain the original READY header proof across this change.
        prior = stock.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "inventory_planning_read_model", "official_wb_physical_read", "shared_sku_cost_sources",
            "sheet_vitrina_v1_web_vitrina", "vitrina_fbo_intake_cost", "web_vitrina_history_live_adapter")}
        added = ["packages/application/warehouse_wb_receipt_cost.py",
                 "packages/application/web_vitrina_wb_districts.py", "packages/contracts/stocks_block.py"]
        if (set(stock) != {"from", "to", "previous_hashes", "added"} or not isinstance(prior, dict)
                or set(prior) != expected or stock["added"] != added or not hashes.keys() >= expected.union(added)
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {k: v for k, v in {**hashes, **prior}.items() if k not in added}
        revision = prefix + digest(hashes)
        if revision != stock["from"] or revision != transit.get("to"):
            return epoch
    if revision == transit.get("to"):
        prior = transit.get("previous_hashes")
        expected = {"packages/application/fbo_intake_evidence.py",
                    "packages/application/fbo_intake_reporting.py",
                    "packages/application/web_vitrina_history_live_adapter.py"}
        if (set(transit) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected
                or any(not isinstance(value, str) or value == hashes[key] for key, value in prior.items())):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != transit.get("from") or revision != settlements.get("to"):
            return epoch
    if revision == settlements.get("to"):
        prior = settlements.get("previous_hashes")
        expected = {"packages/application/" + name + ".py" for name in (
            "vitrina_daily_sales", "wb_finance_daily", "web_vitrina_history_live_adapter")}
        if (set(settlements) != {"from", "to", "previous_hashes"} or not isinstance(prior, dict)
                or set(prior) != expected or not hashes.keys() >= expected):
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != settlements.get("from") or revision != guard.get("to"):
            return epoch
    if revision == guard.get("to"):
        prior = guard.get("previous_hashes", {})
        added = ["packages/application/day_publication_projection.py",
                 "packages/application/day_publication_retention.py",
                 "packages/application/sheet_vitrina_v1_weighted_seller_price.py"]
        expected = {"packages/application/" + name + ".py" for name in (
            "metric_directory_catalog", "day_publication", "day_publication_inputs", "day_publication_protection",
            "day_source_reader", "day_sources", "day_stock_sources", "metric_completeness", "metric_day_calculations",
            "metric_day_evidence", "web_vitrina_weighted_position",
            "sheet_vitrina_v1_authenticated_buyer", "sheet_vitrina_v1_live_plan",
            "sheet_vitrina_v1_web_vitrina", "web_vitrina_group_blocks",
            "web_vitrina_history_live_adapter", "web_vitrina_history_store")}
        if (not isinstance(prior, dict) or set(prior) != expected or guard.get("added") != added
                or not hashes.keys() >= expected.union(added)):
            return epoch
        hashes = {k: v for k, v in {**hashes, **prior}.items() if k not in added}
        revision = prefix + digest(hashes)
        if revision != guard.get("from") or revision != contract.get("day_closure_transition", {}).get("to"):
            return epoch
    # A fresh READY carries the new FF basis. Do not invalidate frozen READY
    # objects solely because the compiler now protects their old capital.
    ff = contract.get("fulfillment_transition", {})
    # One reviewed transition from the installed fulfillment epoch. Only
    # immutable Ready objects keep the earlier dependency. Reconstruct the
    # full predecessor hash map, including removed entries for new readers.
    bundle = contract.get("day_closure_transition", {})
    if revision == bundle.get("to"):
        prior = bundle.get("previous_hashes", {})
        expected = {
            "packages/application/card_rating.py",
            "packages/application/cycle_catalog_scopes.py",
            "packages/application/official_wb_physical_read.py",
            "packages/application/operator_policy_history.py",
            "packages/application/owned_history_native_ack.py",
            "packages/application/rating_star_history.py",
            "packages/application/sheet_vitrina_v1_buyout_percent.py",
            "packages/application/sheet_vitrina_v1_card_rating.py",
            "packages/application/sheet_vitrina_v1_live_plan.py",
            "packages/application/sheet_vitrina_v1_web_vitrina.py",
            "packages/application/sku_catalog.py",
            "packages/application/stock_catalog_scope.py",
            "packages/application/vitrina_catalog.py",
            "packages/application/vitrina_economics.py",
            "packages/application/vitrina_fbo_intake_cost.py",
            "packages/application/wb_buyer_authenticated_observations.py",
            "packages/application/wb_fbs_warehouse_registry.py",
            "packages/application/web_vitrina_group_blocks.py",
            "packages/application/web_vitrina_history_compiler.py",
            "packages/application/web_vitrina_history_live_adapter.py",
            "packages/application/web_vitrina_management_history.py",
            "packages/application/web_vitrina_weighted_position.py",
        }
        added = [
            "packages/application/day_ad_evidence.py",
            "packages/application/day_capital_sources.py",
            "packages/application/day_material_coverage.py",
            "packages/application/day_publication.py",
            "packages/application/day_publication_inputs.py",
            "packages/application/day_publication_protection.py",
            "packages/application/day_publication_readback.py",
            "packages/application/day_source_reader.py",
            "packages/application/day_sources.py",
            "packages/application/day_stock_sources.py",
            "packages/application/fbs_candidate_observations.py",
            "packages/application/metric_completeness.py",
            "packages/application/metric_day_calculations.py",
            "packages/application/metric_day_evidence.py",
            "packages/application/metric_day_proxy.py",
            "packages/application/metric_directory.py",
            "packages/application/metric_directory_catalog.py",
            "packages/domain/finance_daily_report.py",
        ]
        if (not isinstance(prior, dict) or set(prior) != expected
                or bundle.get("added") != added or not hashes.keys() >= expected.union(added)):
            return epoch
        hashes = {k: v for k, v in {**hashes, **prior}.items() if k not in added}
        revision = prefix + digest(hashes)
        if revision != bundle.get("from") or revision != ff.get("to"):
            return epoch
    if revision == ff.get("to"):
        prior = ff.get("previous_hashes", {})
        added = ["packages/application/" + name + ".py" for name in (
            "fulfillment_capital", "fulfillment_history", "owned_history_native_ack")]
        if (ff.get("added") != added or not hashes.keys() >= set(added)
                or set(prior) != {"packages/application/" + name + ".py" for name in (
                    "web_vitrina_history_compiler", "sheet_vitrina_v1_web_vitrina",
                    "fbs_accounting_historical_history", "fbs_accounting_runtime",
                    "fbs_inventory_presentation", "inventory_quantity", "fbs_accounting_degraded",
                    "historical_receipt_completion", "web_vitrina_history_live_adapter",
                    "web_vitrina_history_store")} or not hashes.keys() >= prior.keys()):
            return epoch
        hashes = {k: prior.get(k, v) for k, v in hashes.items() if k not in added}
        revision = prefix + digest(hashes)
        if revision != ff.get("from") or revision != sales.get("to"):
            return epoch
    if revision == sales.get("to"):
        prior = sales.get("previous_hashes", {})
        added = ["packages/application/" + name + ".py" for name in (
            "vitrina_daily_sales", "vitrina_daily_sales_history", "vitrina_daily_sales_receipt",
            "wb_finance_daily", "wb_finance_weekly", "web_vitrina_history_store")]
        if (sales.get("added") != added or not hashes.keys() >= set(added)
                or set(prior) != {"packages/application/" + name + ".py" for name in (
                    "sheet_vitrina_v1_live_plan", "web_vitrina_group_blocks", "web_vitrina_history_live_adapter")}):
            return epoch
        hashes = {**hashes, **prior}
        for key in added:
            del hashes[key]
        revision = prefix + digest(hashes)
        if revision != sales.get("from") or revision != regional.get("to"):
            return epoch
    if revision == regional.get("to"):
        prior = regional.get("previous_hashes", {})
        if set(prior) != {"packages/application/sheet_vitrina_v1_live_plan.py",
                          "packages/application/web_vitrina_history_live_adapter.py"}:
            return epoch
        hashes = {**hashes, **prior}
        revision = prefix + digest(hashes)
        if revision != regional.get("from") or revision != reader.get("to"):
            return epoch
    # The reader changes how it verifies the same signed payload. Only its
    # revision and this dependency check may differ from the previous epoch.
    if revision == reader.get("to"):
        prior = reader.get("previous_hashes", {})
        if set(prior) == {"packages/application/wb_buyer_projection_history.py",
                          "packages/application/web_vitrina_history_live_adapter.py"}:
            old = prefix + digest({**hashes, **prior})
            if old == reader.get("from"):
                return old
        return epoch
    transition = contract.get("promo_ready_transition", {})
    if epoch != transition.get("to"):
        return epoch
    prior = transition.get("previous_hashes", {})
    if set(prior) != {"packages/application/" + name + ".py" for name in (
            "sheet_vitrina_v1_live_plan", "web_vitrina_group_blocks", "web_vitrina_history_live_adapter")}:
        return epoch
    previous = {**hashes, **prior}
    previous.pop("packages/application/promo_observations.py", None)
    old = prefix + digest(previous)
    return old if old == transition.get("from") else epoch


class LiveNativeAdapter:
    def __init__(self, *, db_path: Path, runtime_dir: Path, cache_dir: Path,
                 now: datetime, date_from: str, date_to: str, formula_epoch: str,
                 max_read_bytes: int = 32 * 1024**2, max_capture_seconds: float = 20,
                 max_cache_bytes: int = 128 * 1024**2, historical_receipt=None):
        self.db_path = Path(db_path).resolve()
        self.runtime_dir, self.cache_dir = Path(runtime_dir).resolve(), Path(cache_dir).resolve()
        if self.cache_dir.is_relative_to(self.runtime_dir) or not formula_epoch or now.tzinfo is None:
            raise ValueError("separate private cache, formula epoch and explicit timezone required")
        self.now, self.days, self.formula_epoch = now, dates_between(date_from, date_to), formula_epoch
        self.ready_dependency = accepted_ready_dependency(formula_epoch)
        self.historical_receipt = historical_receipt
        self._historical_binding = None
        if historical_receipt is not None:
            from packages.application.fbs_accounting_historical_history import HistoricalReceipt
            if type(historical_receipt) is not HistoricalReceipt or (
                    Path(historical_receipt.runtime.runtime_dir).resolve() != self.runtime_dir):
                raise ValueError("history_receipt_runtime_mismatch")
            self._historical_binding = historical_receipt.binding()
        self.max_read_bytes, self.max_capture_seconds = max_read_bytes, max_capture_seconds
        self.max_cache_bytes = max_cache_bytes
        self.context = self.availability = None
        self.fence = None
        self.capture_diagnostics = None
        self.stats = {}
        self.capture_calls = 0
        self.lifecycle_quality_resolver = None
        self._quality_native = self._quality_cache = None

    def _rows(self, conn, sql, args=()):
        rows = []
        for row in conn.execute(sql, args):
            value = list(row)
            self.stats["bytes"] += len(json.dumps(value, ensure_ascii=False, default=str).encode())
            if self.stats["bytes"] > self.max_read_bytes or time.monotonic() >= self.deadline:
                raise LiveSourceUnavailable("live_source_resource_limit")
            rows.append(value)
        self.stats["queries"] += 1
        return rows

    def capture(self) -> dict:
        self.capture_diagnostics = None
        self.capture_calls += 1
        self.stats = {"bytes": 0, "queries": 0, "plans_loaded": 0,
                      "dated_days_loaded": 0, "component_captures_loaded": 0,
                      "temporal_proofs_loaded": 0, "book_blobs_loaded": 0, "reasons": []}
        self.deadline = time.monotonic() + self.max_capture_seconds
        self.require_source_families()
        self.cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._cache_reserve(0)
        cache_file = self.cache_dir / "source-proofs.json"
        if cache_file.exists() and cache_file.stat().st_size > self.max_cache_bytes:
            raise LiveSourceUnavailable("source_cache_resource_limit")
        cache = _read(cache_file) if cache_file.exists() else {}
        self.used_slices, self.used_book = set(), set()
        authority = capture_authority(self.runtime_dir, db_path=self.db_path)
        stat = self.db_path.stat()
        identity = [str(self.db_path), stat.st_dev, stat.st_ino, self.formula_epoch]
        if cache.get("source") != identity:
            cache = {"source": identity, "headers": {}, "slices": {}, "book": {}}
        conn = None
        active = active_window_read_context()
        self.lifecycle_quality_resolver = self._quality_native = None
        self._quality_cache = cache
        try:
            with (nullcontext(active) if active else window_read_context(self.db_path, runtime_dir=self.runtime_dir)) as context:
                conn = context.borrow(self.db_path)
                check_pinned_authority(conn, authority)
                if tuple(context.operational_generation[-2:]) != (stat.st_dev, stat.st_ino):
                    raise LiveSourceUnavailable("live_source_replaced_while_pinning")
                conn.set_progress_handler(lambda: int(time.monotonic() >= self.deadline), 1000)
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                _verify_revision_triggers(conn, tables)
                alarms = dict(self._rows(conn, "SELECT source_table,revision FROM sheet_vitrina_v1_ready_input_revisions"))
                for name in {*MATERIAL_TABLES, *INVENTORY_PREPARATION_TABLES} & tables:
                    if name not in alarms:
                        raise LiveSourceUnavailable("native_source_revision_missing:" + name)
                current = self._rows(conn, "SELECT bundle_version FROM registry_upload_current_state WHERE slot=1")
                if len(current) != 1:
                    raise LiveSourceUnavailable("current_bundle_missing")
                identities = self._rows(conn, """SELECT s.bundle_version,s.as_of_date,s.snapshot_id,
                    s.activated_at,s.refreshed_at,r.revision FROM sheet_vitrina_v1_ready_snapshots s
                    LEFT JOIN sheet_vitrina_v1_ready_revisions r USING(bundle_version,as_of_date)
                    ORDER BY s.activated_at DESC,s.refreshed_at DESC,s.as_of_date DESC,s.bundle_version DESC""")
                self.fence = digest({"alarms": alarms, "ready": identities, "authority": authority})
                headers = []
                for item in identities:
                    if item[-1] is None:
                        raise LiveSourceUnavailable("ready_revision_missing")
                    key = digest(item)
                    if key not in cache["headers"]:
                        size = conn.execute("SELECT length(CAST(plan_json AS BLOB)) FROM sheet_vitrina_v1_ready_snapshots WHERE bundle_version=? AND as_of_date=?", item[:2]).fetchone()[0]
                        if size > self.max_read_bytes - self.stats["bytes"]:
                            raise LiveSourceUnavailable("live_ready_bootstrap_pending")
                        encoded = self._rows(conn, "SELECT plan_json FROM sheet_vitrina_v1_ready_snapshots WHERE bundle_version=? AND as_of_date=?", item[:2])[0][0]
                        plan = json.loads(encoded)
                        native_plan = _deserialize_sheet_vitrina_plan(encoded)
                        raw = [r for sheet in native_plan.sheets if sheet.sheet_name == "DATA_VITRINA" for r in sheet.rows if len(r) >= 2]
                        labels = [r[:2] for r in raw]
                        label_id = digest(labels)
                        label_path = self.cache_dir / (label_id + ".rows.json")
                        if not label_path.exists():
                            self._cache_reserve(len(json.dumps(labels, ensure_ascii=False).encode()))
                            _atomic(label_path, labels)
                        cache["headers"][key] = {"dates": native_plan.date_columns, "book": plan.get("metadata", {}).get("fbs_accounting_bindings", {}),
                            "slots": native_plan.metadata.get("previous_header_slots_v1", []),
                            "hashes": native_plan.metadata.get("previous_header_hashes_v1"),
                            "labels": label_id, "legacy": any(str(r[1]).endswith(("|stock_total", "|total_stock_total")) and any(v not in (None, "") for v in r[2:]) for r in raw)}
                        self.stats["plans_loaded"] += 1
                    node = cache["headers"][key]
                    headers.append(_ReadyHeader(*item[:5], tuple(node["dates"]), json.dumps(node["book"], sort_keys=True), item[5]))
                business_day = current_business_date_iso(self.now)
                bindings, default = _select_bindings(conn, headers, self.days, current[0][0], default_business_as_of_date(self.now))
                by_key = {h.key: h for h in headers}
                nodes = {h.key: cache["headers"][digest([h.bundle_version, h.as_of_date, h.snapshot_id, h.activated_at, h.refreshed_at, h.revision])] for h in headers}
                static, metrics = {}, {}
                for name in sorted(STATIC_TABLES & tables):
                    registry = name.startswith("registry_upload_")
                    rows = self._rows(conn, "SELECT * FROM " + name +
                        (" WHERE bundle_version=? ORDER BY 1" if registry else " ORDER BY 1"),
                        (current[0][0],) if registry else ())
                    static[name] = digest(rows)
                    if name == "registry_upload_metrics_v2" and self.ready_dependency != self.formula_epoch:
                        metrics = {r[1]: (r[3], r[4], r[9]) for r in rows if r[2] and r[7]}
                labels, seen = [], set()
                keys = _row_header_keys(bindings, default)
                # Reuse pinned same-date historical headers only on a proof
                # miss. Never fetch operational values or trust the date alone.
                donors_by_day = {}
                for (bundle, day), node in nodes.items():
                    if bundle != current[0][0]:
                        donors_by_day.setdefault(day, set()).add(node["labels"])
                layouts = {}
                for key in keys:
                    node = nodes[key]
                    slots, hashes = (), None
                    if key[0] == current[0][0] and self.ready_dependency != self.formula_epoch:
                        slots = tuple(node["slots"])
                        if node["hashes"] is not None:
                            hashes = tuple(node["hashes"])
                    donors = layouts.setdefault((node["labels"], slots, hashes), set())
                    if hashes:
                        donors.update(donors_by_day.get(key[1], ()))
                for (layout, slots, hashes), donor_ids in layouts.items():
                    rows = _read(self.cache_dir / (layout + ".rows.json"))
                    headers_for_proof = (_read(self.cache_dir / (item + ".rows.json")) for item in sorted(donor_ids))
                    for row in _previous_header_for_proof(rows, metrics, slots, hashes, headers_for_proof):
                        if row[1] not in seen:
                            labels.append(row)
                            seen.add(row[1])
                per_day = {day: {} for day in self.days}
                from packages.application.ads_spend_verification import TABLE as spend_table, verified_days
                from packages.application.wb_incident_policy import canonical_seller_id
                if spend_table in tables:
                    spend_days = verified_days(conn, canonical_seller_id(), self.days)
                    for day, decisions in spend_days.items():
                        per_day[day]["sku_spend_verification"] = digest({
                            nm: [v.status, str(v.amount), v.receipts]
                            for nm, v in decisions.items()
                        })
                publications = self._publication_proofs(conn, tables, bindings)
                self.ready_keys = {b.date: b.source_key for b in bindings if b.source_key}
                for binding in bindings:
                    per_day[binding.date]["ready"] = asdict(by_key[binding.source_key]) if binding.source_key else None
                    if binding.source_key in publications:
                        per_day[binding.date]["publications"] = publications[binding.source_key]
                # All selected material slices retain semantic fields, not just numbers.
                source_dates = sorted(set(self.days) | {"2026-07-01"})
                for name, column in DATED_TABLES.items():
                    rows = self._slice(conn, tables, cache, alarms, name, column, source_dates)
                    for day in self.days:
                        mapped = "2026-07-01" if day < "2026-07-01" and "cost" in name else day
                        per_day[day][name] = rows.get(mapped, digest([]))
                components = PREFIX + "inventory_history_components"
                # Components are immutable under the supported native producer.
                # A changed component alarm forces exact affected capture content proof.
                captures = self._inventory_captures(conn) if components in tables else []
                facilities, scope_ids, history_identities = {}, set(), {}
                for capture_id, day, roster, manifest, source_digest in captures:
                    for facility in json.loads(roster):
                        facilities[facility["facility_id"]] = facility
                    proof_key = components + ":" + capture_id + ":" + source_digest
                    self.used_slices.add(proof_key)
                    if proof_key not in cache["slices"]:
                        try:
                            rows = self._rows(conn, "SELECT * FROM " + components + " WHERE capture_id=? ORDER BY scope_key,component_kind,component_id", (capture_id,))
                        except LiveSourceUnavailable as exc:
                            # Only complete newly cached proofs can reset the
                            # initial warming read budget. Time limits and an
                            # oversized capture without progress stay terminal.
                            if (str(exc) == "live_source_resource_limit" and
                                    self.stats["bytes"] > self.max_read_bytes and
                                    time.monotonic() < self.deadline):
                                if self.stats["component_captures_loaded"]:
                                    raise LiveSourceUnavailable("live_components_bootstrap_pending") from exc
                                if self.stats["dated_days_loaded"] or self.stats["plans_loaded"]:
                                    raise LiveSourceUnavailable("live_dated_bootstrap_pending") from exc
                            raise
                        columns = [r[1] for r in conn.execute("PRAGMA table_info(" + components + ")")]
                        scopes = []
                        for row in rows:
                            value = dict(zip(columns, row))
                            provenance = json.loads(value["provenance_json"])
                            scopes.append([value["scope_key"], provenance.get("identity", {}), value["component_kind"]])
                        cache["slices"][proof_key] = {"proof": digest(rows), "scopes": scopes}
                        self.stats["component_captures_loaded"] += 1
                    proof = cache["slices"][proof_key]
                    per_day[day].setdefault("components", []).append([capture_id, proof["proof"]])
                    if json.loads(manifest).get("contract") == "bound_inventory_quantity_v1":
                        for scope, identity_value, kind in proof["scopes"]:
                            scope_ids.add(scope)
                            if identity_value and kind == "WB":
                                history_identities[scope] = identity_value
                for name, block in zip(PARAMETERS, (PROXY_BLOCK_KEY, PROXY_V4_BLOCK_KEY)):
                    for day in self.days:
                        applicable = name in tables and (name != PARAMETERS[1] or day >= "2026-08-01")
                        rows = self._rows(conn, "SELECT * FROM " + name + " WHERE block_key=? AND effective_date<=? ORDER BY effective_date DESC,revision DESC,created_at DESC LIMIT 1", (block, day)) if applicable else []
                        per_day[day][name] = digest(rows)
                from packages.application.management_tax import TABLE as tax_table, calendar
                schedule = calendar(conn) if tax_table in tables else None
                if schedule:
                    for day in self.days:
                        rate = schedule.at(day)
                        if rate is not None:
                            per_day[day][tax_table] = digest(rate.public())
                self._temporal(conn, tables, cache, per_day, business_day)
                self._finance(conn, tables, per_day)
                self._archival(conn, tables, per_day)
                self._breakglass(conn, tables, per_day)
                self._book(context, nodes, bindings, cache, per_day, business_day, alarms)
                current_alarms = {k: v for k, v in alarms.items() if k not in STATIC_TABLES | set(DATED_TABLES) | set(PARAMETERS) | {components, tax_table} and not k.startswith("registry_upload_")}
                yesterday = (date.fromisoformat(business_day) - timedelta(days=1)).isoformat()
                current_headers, planning_day = self._current_evidence(conn, tables)
                supplier = _current_supplier_certification_material(conn, tables,
                    business_date=business_day, dates=self.days)
                from packages.application.rating_star_history import history_days
                for day, rating in history_days(self.runtime_dir, self.days).items():
                    per_day[day]["rating_star_history"] = digest(rating)
                for day in self.days:
                    age = (date.fromisoformat(business_day) - date.fromisoformat(day)).days
                    per_day[day]["clock"] = {"current": age == 0, "yesterday": age == 1, "mature": age >= 6}
                    # The first projection can use an already archived mature
                    # funnel. Its bytes did not change when estimates became valid.
                    if day >= ESTIMATED_BUYOUT_FROM and age >= 6:
                        per_day[day]["buyout_estimate"] = 1
                    if day in {business_day, yesterday, planning_day}:
                        per_day[day]["current_sources"] = current_alarms
                        per_day[day]["current_evidence"] = current_headers
                        per_day[day]["clock"]["bucket"] = self.now.strftime("%Y-%m-%dT%H")
                    if day == business_day:
                        per_day[day]["supplier_certification"] = supplier
                # The same fresh, pinned resolver serves source proofs and the
                # following compiler portion, including its natural guard.
                self._bind_quality_resolver(conn, context, cache)
                self._quality(conn, cache, captures, per_day, alarms)
                policies = {name: digest((context.read_file_once(self.runtime_dir / name) or b"").hex()) for name in POLICIES}
                active_labels = _active_labels(labels)
                epoch_parts = {"formula": self.ready_dependency, "static": static, "policies": policies,
                                "labels": labels, "facilities": facilities, "identities": history_identities,
                                "scopes": sorted(scope_ids), "legacy": any(nodes[k]["legacy"] for k in keys)}
                epoch = digest(epoch_parts)
                # The proof above retains original Ready identities. New day objects
                # get a distinct structural catalog even with an old Ready donor.
                # Old PENDING objects were compiled without dated retention.
                # Change the compiler context, not the accepted Ready dependency.
                self.context = {"publication_retention": 1,
                    "template_rows": active_labels, "facilities": list(facilities.values()),
                    "history_scope_keys": sorted(scope_ids), "history_scope_identities": history_identities,
                    "inventory_catalog_present": bool(captures), "legacy_wb_present": any(nodes[k]["legacy"] for k in keys),
                    "static_config": {"proof": static, "dependency_epoch": epoch}}
                self.availability = {b.date: b.coverage != "missing" for b in bindings}
                # Retention and a native historical operation have different
                # authority even on identical Ready inputs. Neither an already
                # published day nor a pending checkpoint is interchangeable.
                if self._historical_binding:
                    for day in self._historical_binding["dates"]:
                        if day in per_day:
                            per_day[day]["historical_receipt"] = digest(self._historical_binding)
                vector = {"coverage": "complete_live_native_v1", "epoch": epoch,
                          "dates": {day: digest(per_day[day]) for day in self.days}}
                self.stats["seconds"] = self.max_capture_seconds - (self.deadline - time.monotonic())
                if self.stats["bytes"] > self.max_read_bytes or time.monotonic() >= self.deadline:
                    raise LiveSourceUnavailable("live_source_resource_limit")
                cache["headers"] = {digest(item): cache["headers"][digest(item)] for item in identities}
                cache["slices"] = {k: v for k, v in cache["slices"].items() if k in self.used_slices}
                cache["book"] = {k: v for k, v in cache["book"].items() if k in self.used_book}
                active_labels = {node["labels"] for node in cache["headers"].values()}
                for path in self.cache_dir.glob("*.rows.json"):
                    key = path.name.removesuffix(".rows.json")
                    if len(key) == 64 and all(c in "0123456789abcdef" for c in key) and key not in active_labels:
                        path.unlink()
                conn.set_progress_handler(None, 0)
                check_pinned_authority(conn, authority)
                try:
                    self.capture_diagnostics = capture_diagnostics(per_day=per_day, epoch_parts=epoch_parts,
                        alarms=alarms, ready=identities, authority=authority)
                except Exception:
                    self.capture_diagnostics = None  # Diagnostic-only; vector/fence stay authoritative.
                return vector
        except sqlite3.OperationalError as exc:
            raise LiveSourceUnavailable("live_source_read_incomplete") from exc
        finally:
            if conn is not None:
                try:
                    conn.set_progress_handler(None, 0)
                except sqlite3.ProgrammingError:
                    pass  # A standalone context has already closed its connection.
            # Cache progress is NOT a consumed watermark or a published edition.
            self._cache_reserve(len(json.dumps(cache, ensure_ascii=False).encode()), replacing=cache_file)
            _atomic(cache_file, cache)
            if active is None:
                self.lifecycle_quality_resolver = self._quality_native = None

    def _publication_proofs(self, conn, tables, bindings):
        if PREFIX + "ready_publications" not in tables:
            return {}
        proofs = {}
        for binding in bindings:
            key = binding.source_key
            if key is None or key in proofs:
                continue
            # These are the fields consumed by the native accepted inventory
            # receipt. Ordinary intent inputs and mutable finalize diagnostics
            # are not renderer inputs. A temporary effect intent never owns
            # Ready, including after its metadata completion. Retention pointers
            # and the real child publications remain consumed in full.
            # Read each selected group afresh within this pinned capture; no
            # cross-capture identity cache can hide update/delete/re-date.
            proofs[key] = digest(self._rows(conn,
                "SELECT operation_id,attempt_id,kind,bundle_version,as_of_date,"
                "book_version,finished_at,after_digest,"
                "CASE WHEN kind='inventory_retention' THEN inputs_json ELSE NULL END "
                "FROM " + PREFIX + "ready_publications WHERE bundle_version=? AND as_of_date=? "
                "AND state='complete' AND ready_required=1 "
                "AND kind<>'fbs_temporary_allocation_effect_intent_v1' ORDER BY operation_id,attempt_id", key))
        return proofs

    def _cache_reserve(self, size, *, replacing=None):
        usage = sum(p.stat().st_size for p in self.cache_dir.iterdir() if p.is_file() and p != replacing)
        if usage + size > self.max_cache_bytes:
            raise LiveSourceUnavailable("source_cache_resource_limit")

    def require_source_families(self):
        _require_live_sqlite_family(self.db_path)
        book = self.runtime_dir / "fbs-snapshot-accounting.sqlite3"
        if book.exists():
            _require_live_sqlite_family(book)

    def _inventory_captures(self, conn):
        # _slice already proves EVERY field of every capture row under its
        # native alarm. These consumers only classify the manifest contract;
        # transferring its other content again can exceed the capture budget.
        # Keep all captures, full roster/digest and their original sequence.
        # json_each's last root entry matches json.loads for duplicate keys.
        rows = self._rows(conn, """SELECT capture_id,business_date,facility_roster_json,
            CASE WHEN json_valid(source_manifest_json) THEN
                CASE WHEN json_type(source_manifest_json)='object' THEN
                    json_object('contract', CASE WHEN COALESCE((
                        SELECT entry.type='text' AND entry.value='bound_inventory_quantity_v1'
                        FROM json_each(capture.source_manifest_json) entry
                        WHERE entry.key='contract' ORDER BY entry.rowid DESC LIMIT 1
                    ),0) THEN 'bound_inventory_quantity_v1' ELSE NULL END)
                END
            END,source_digest FROM """ + PREFIX + """inventory_history_captures capture
            WHERE business_date>=? AND business_date<=? ORDER BY capture_sequence""",
            (self.days[0], self.days[-1]))
        if any(row[3] is None for row in rows):
            raise LiveSourceUnavailable("live_inventory_capture_manifest_invalid")
        return rows

    def _slice(self, conn, tables, cache, alarms, name, column, days):
        if name not in tables:
            return {}
        columns = [r[1] for r in conn.execute("PRAGMA table_info(" + name + ")")]
        result = {}
        for day in days:
            key = digest([name, alarms.get(name), day])
            self.used_slices.add(key)
            if name in alarms and key in cache["slices"]:
                result[day] = cache["slices"][key]
                continue
            try:
                rows = self._rows(conn, "SELECT * FROM " + name + " WHERE " + column +
                                  "=? ORDER BY " + ",".join(_quoted(c) for c in columns), (day,))
            except LiveSourceUnavailable as exc:
                # Only complete day proofs are resumable. Without new durable
                # progress, the same over-budget day must remain terminal.
                if (str(exc) == "live_source_resource_limit" and
                        self.stats["bytes"] > self.max_read_bytes and
                        (self.stats.get("dated_days_loaded", 0) or self.stats.get("plans_loaded", 0))):
                    raise LiveSourceUnavailable("live_dated_bootstrap_pending") from exc
                raise
            result[day] = digest(rows)
            # Missing native alarms require fresh reads on every capture.
            if name in alarms:
                cache["slices"][key] = result[day]
                self.stats["dated_days_loaded"] = self.stats.get("dated_days_loaded", 0) + 1
        return result

    def _temporal(self, conn, tables, cache, per_day, business_day):
        if "sheet_vitrina_v1_ready_temporal_revisions" not in tables:
            raise LiveSourceUnavailable("temporal_revision_schema_missing")
        for table, role in (("temporal_source_snapshots", "''"), ("temporal_source_slot_snapshots", "t.snapshot_role")):
            if table not in tables:
                continue
            rows = self._rows(conn, "SELECT t.source_key,t.snapshot_date," + role + ",t.captured_at,COALESCE(r.revision,0) FROM " + table + " t LEFT JOIN sheet_vitrina_v1_ready_temporal_revisions r ON r.source_key=t.source_key AND r.snapshot_date=t.snapshot_date AND r.snapshot_role=" + role + " WHERE t.source_key IN (" + ','.join('?' for _ in SOURCES) + ") AND t.snapshot_date>=? AND t.snapshot_date<=? ORDER BY 1,2,3", (*SOURCES, self.days[0], self.days[-1]))
            for source, day, snapshot_role, captured, revision in rows:
                if source == BUYOUT_OBSERVATION_SOURCE_KEY and day < ESTIMATED_BUYOUT_FROM:
                    continue
                key = digest([table, source, day, snapshot_role, captured, revision])
                self.used_slices.add(key)
                if key not in cache["slices"]:
                    query = "SELECT payload_json FROM " + table + " WHERE source_key=? AND snapshot_date=?"
                    args = [source, day]
                    if snapshot_role:
                        query += " AND snapshot_role=?"
                        args.append(snapshot_role)
                    try:
                        proof = digest(self._rows(conn, query, args))
                    except LiveSourceUnavailable as exc:
                        # A full temporal key is durable progress, just like a
                        # dated day or immutable capture. Never cache partial
                        # payloads or turn time/no-progress failures into retries.
                        if (str(exc) == "live_source_resource_limit" and
                                self.stats["bytes"] > self.max_read_bytes and
                                time.monotonic() < self.deadline and any(
                                    self.stats.get(counter, 0) for counter in (
                                        "temporal_proofs_loaded", "plans_loaded",
                                        "dated_days_loaded", "component_captures_loaded"))):
                            raise LiveSourceUnavailable("live_temporal_bootstrap_pending") from exc
                        raise
                    cache["slices"][key] = proof
                    self.stats["temporal_proofs_loaded"] = self.stats.get("temporal_proofs_loaded", 0) + 1
                per_day[day].setdefault("temporal", []).append([source, snapshot_role, captured, revision, cache["slices"][key]])

    def _finance(self, conn, tables, per_day):
        name = "wb_finance_weekly_sku_aggregates"
        if name not in tables:
            return
        rows = self._rows(conn, "SELECT nm_id,week_start,week_end,calculated_at,coverage_json FROM " + name + " WHERE nm_id<>'__account__' AND week_start<=? AND week_end>=? ORDER BY calculated_at,nm_id", (min(self.days[-1], "2026-08-21"), self.days[0]))
        for nm_id, start, end, calculated, encoded in rows:
            try:
                payload = json.loads(encoded)
            except (ValueError, TypeError):
                continue  # Exact native resolver ignores malformed coverage.
            matched = set()
            for item in payload.get("daily_rows", []):
                day = item.get("operation_date")
                if day in per_day and day < "2026-08-22" and day not in matched and start <= day <= end:
                    per_day[day].setdefault("finance_daily_coverage", {})[str(nm_id)] = item
                    matched.add(day)  # Native selects FIRST matching daily_rows entry.

    def _archival(self, conn, tables, per_day):
        from packages.application.warehouse_archival_estimate import active_archival_estimates
        estimates = active_archival_estimates(conn)
        self.stats["bytes"] += len(json.dumps(estimates, ensure_ascii=False, default=str).encode())
        first = {}
        name = PREFIX + "warehouse_functional_events"
        if estimates and name in tables:
            ids = sorted(estimates)
            first = dict(self._rows(conn, "SELECT nm_id,MIN(business_date) FROM " + name + " WHERE event_type='wb_final_acceptance' AND nm_id IN (" + ",".join("?" for _ in ids) + ") AND business_date IS NOT NULL AND business_date!='' AND (CAST(quantity AS REAL)!=0 OR CAST(capital_rub AS REAL)!=0) GROUP BY nm_id", ids))
        for day in self.days:
            per_day[day]["archival_cost"] = {str(nm): row for nm, row in estimates.items()
                if row["effective_date"] <= max(day, "2026-07-01") < first.get(nm, "9999-12-31")}

    def _breakglass(self, conn, tables, per_day):
        from packages.application.sheet_vitrina_v1_breakglass_last_good import (
            CELLS_TABLE, OPERATIONS_TABLE, REVOCATIONS_TABLE,
        )
        if not {CELLS_TABLE, OPERATIONS_TABLE, REVOCATIONS_TABLE} <= tables:
            return
        operation = self._rows(conn, "SELECT o.* FROM " + OPERATIONS_TABLE + " o LEFT JOIN " + REVOCATIONS_TABLE + " r USING(operation_id) WHERE r.operation_id IS NULL ORDER BY o.applied_at DESC,o.operation_id DESC LIMIT 1")
        if not operation:
            return
        op_columns = [r[1] for r in conn.execute("PRAGMA table_info(" + OPERATIONS_TABLE + ")")]
        op_id = operation[0][op_columns.index("operation_id")]
        rows = self._rows(conn, "SELECT * FROM " + CELLS_TABLE + " WHERE operation_id=? ORDER BY row_id", (op_id,))
        columns = [r[1] for r in conn.execute("PRAGMA table_info(" + CELLS_TABLE + ")")]
        index = columns.index("target_date_from")
        for day in self.days:
            per_day[day]["breakglass"] = digest([operation, [r for r in rows if r[index] <= day]])

    def _book(self, context, nodes, bindings, cache, per_day, business_day, alarms=None):
        conn = context.borrow_book(self.runtime_dir / "fbs-snapshot-accounting.sqlite3")
        if conn is None:
            return
        from packages.application.fbs_snapshot_cost import fingerprint
        from packages.application.vitrina_fbo_intake_cost import FIRST_DAY, dated_wac_proof
        current = self._rows(conn, "SELECT version FROM accounting_current WHERE singleton=1")
        versions = {}
        accepted = {}
        for binding in bindings:
            value = nodes[binding.source_key]["book"].get(binding.date, {}) if binding.source_key else {}
            version = accepted[binding.date] = value.get("book_version")
            if binding.date == business_day and current:
                # Activation and READY publication can be separated. Preserve
                # the current activation token, but price only the WB observation
                # the renderer is bound to, even while a new book is staged.
                if version and version != current[0][0] and binding.date >= FIRST_DAY:
                    versions.setdefault(version, []).append((binding.date, True))
                version = current[0][0]
            if version:
                versions.setdefault(version, []).append((binding.date, False))
        # A frozen wb_days blob identifies the final observation. Mixed lots also
        # use earlier observations, up to that exact version. Recheck their
        # content after a material write, without dirtying dates on revision alone.
        sources = tuple(PREFIX + name for name in (
            "warehouse_functional_versions", "warehouse_wb_snapshots", "warehouse_functional_balances"))
        revisions = [alarms[key] for key in sources] if alarms and all(k in alarms for k in sources) else None
        intake_cache = {}
        for version, days in versions.items():
            self.used_book.add(version)
            if not conn.execute("SELECT 1 FROM accounting_revisions WHERE version=?", (version,)).fetchone():
                raise LiveSourceUnavailable("bound_book_version_missing")
            if version not in cache["book"]:
                index = json.loads(self._rows(conn, "SELECT payload FROM accounting_revisions WHERE version=?", (version,))[0][0])
                proofs = {}
                for field in ("shared_days", "wb_days", "retained_days", "presentations"):
                    proofs[field] = dict(index.get(field, {}))
                cache["book"][version] = {"index": proofs, "verified": []}
            record = cache["book"][version]
            for day, intake_only in days:
                wb_ref = record["index"]["wb_days"].get(day)
                if intake_only:
                    refs = [wb_ref] if wb_ref else []
                else:
                    refs = sorted({mapping[day] for mapping in record["index"].values() if day in mapping})
                intake_key = None
                if version == accepted[day] and day >= FIRST_DAY and wb_ref and revisions is not None:
                    intake_key = digest(["intake_wac_v1", day, wb_ref, revisions])
                    self.used_slices.add(intake_key)
                for ref in refs:
                    size = conn.execute("SELECT length(payload) FROM accounting_blobs WHERE digest=?", (ref,)).fetchone()
                    self.stats["queries"] += 1
                    if size is None:
                        raise LiveSourceUnavailable("bound_book_blob_missing")
                    read_intake = ref == wb_ref and intake_key and intake_key not in cache["slices"]
                    if ref not in record["verified"] or read_intake:
                        # Only a whole verified blob is reusable proof progress.
                        # Refuse an oversized individual blob before fetching it;
                        # a bounded initial capture may resume cumulative work.
                        if size[0] > self.max_read_bytes or time.monotonic() >= self.deadline:
                            raise LiveSourceUnavailable("book_source_resource_limit")
                        if size[0] > self.max_read_bytes - self.stats["bytes"]:
                            progress = any(self.stats.get(key, 0) for key in (
                                "plans_loaded", "dated_days_loaded", "component_captures_loaded",
                                "temporal_proofs_loaded", "book_blobs_loaded"))
                            raise LiveSourceUnavailable("live_book_bootstrap_pending" if progress
                                                        else "book_source_resource_limit")
                        row = conn.execute("SELECT payload FROM accounting_blobs WHERE digest=?", (ref,)).fetchone()
                        self.stats["queries"] += 1
                        self.stats["bytes"] += len(row[0])
                        if len(row[0]) != size[0] or self.stats["bytes"] > self.max_read_bytes:
                            raise LiveSourceUnavailable("book_source_resource_limit")
                        decoder = zlib.decompressobj()
                        payload = decoder.decompress(row[0], self.max_read_bytes + 1)
                        if len(payload) > self.max_read_bytes or not decoder.eof or decoder.unconsumed_tail:
                            raise LiveSourceUnavailable("book_blob_content_unknown")
                        value = json.loads(payload)
                        if fingerprint(value) != ref:
                            raise LiveSourceUnavailable("book_blob_content_unknown")
                        if read_intake:
                            reader = _IntakeProofReader(self, context.borrow(self.db_path))
                            try:
                                proof = dated_wac_proof(reader, value, cache=intake_cache)
                            except _ProofReadFailure as exc:
                                if str(exc) == "sqlite":
                                    raise LiveSourceUnavailable("live_source_read_incomplete") from exc
                                progress = any(self.stats.get(key, 0) for key in (
                                    "plans_loaded", "dated_days_loaded", "component_captures_loaded",
                                    "temporal_proofs_loaded", "book_blobs_loaded"))
                                raise LiveSourceUnavailable("live_book_bootstrap_pending" if progress and
                                    str(exc) == "bytes" else "book_source_resource_limit") from exc
                            cache["slices"][intake_key] = proof
                        if time.monotonic() >= self.deadline:
                            raise LiveSourceUnavailable("book_source_resource_limit")
                        if ref not in record["verified"]:
                            record["verified"].append(ref)
                        self.stats["book_blobs_loaded"] = self.stats.get("book_blobs_loaded", 0) + 1
                if not intake_only:
                    per_day[day]["book"] = [version, refs]
                if intake_key and (proof := cache["slices"][intake_key]):
                    per_day[day]["mixed_intake_wac"] = proof

    def _bind_quality_resolver(self, conn, context, cache):
        fallback = load_owner_paused_fallback(self.runtime_dir)
        scopes = cache.setdefault("quality_scopes", {})
        floor = None
        floor_loaded = False

        def resolve(as_of_date, requested_nm_ids=None):
            if active_window_read_context() is not context or not conn.in_transaction:
                raise LiveSourceUnavailable("lifecycle_quality_pin_closed")
            if fallback is not None:
                # Same pinned owner policy as the renderer. Its complete content
                # enters POLICIES, and coverage is projected afresh, not cached
                # under unrelated native lifecycle revision alarms.
                return fallback.resolve(as_of_date, requested_nm_ids)
            nonlocal floor, floor_loaded
            if not floor_loaded:
                floor = self._quality_floor(conn)
                floor_loaded = True
            if floor is not None and str(as_of_date)[:10] < floor:
                # Same proven native early-skip, computed once on this fresh pin.
                material = {"contract": "fbs_lifecycle_quality_coverage_v1",
                            "as_of_date": str(as_of_date)[:10], "status": "exact", "groups": []}
                return {**material, "digest": lifecycle._fingerprint(material)}
            if self._quality_native is None:
                cache_file = self.cache_dir / "source-proofs.json"
                outside = sum(p.stat().st_size for p in self.cache_dir.iterdir()
                              if p.is_file() and p != cache_file)
                other = {key: value for key, value in cache.items() if key != "quality_scopes"}
                remaining = max(0, self.max_cache_bytes - outside -
                                len(json.dumps(other, ensure_ascii=False).encode()) - 64)
                self._quality_native = lifecycle.reusable_fbs_lifecycle_quality_resolver(
                    conn, scope_cache=scopes, max_cache_bytes=remaining,
                    read_rows=lambda sql, args=(): self._rows(conn, sql, args))
            return self._quality_native(as_of_date, requested_nm_ids)

        self.lifecycle_quality_resolver = resolve

    def finish_quality_portion(self, *, prune=False):
        cache = self._quality_cache
        if cache is not None:
            if prune and self._quality_native is not None:
                used = self._quality_native.used_scope_keys
                cache["quality_scopes"] = {key: value for key, value in
                    cache.get("quality_scopes", {}).items() if key in used}
            path = self.cache_dir / "source-proofs.json"
            self._cache_reserve(len(json.dumps(cache, ensure_ascii=False).encode()), replacing=path)
            _atomic(path, cache)
        self.lifecycle_quality_resolver = self._quality_native = None

    def _quality(self, conn, cache, captures, per_day, alarms):
        days = sorted({day for _, day, _, manifest, _ in captures
                       if json.loads(manifest).get("contract") != "bound_inventory_quantity_v1"})
        for day in days:
            per_day[day]["lifecycle_quality"] = digest(self.lifecycle_quality_resolver(day))

    def _quality_floor(self, conn):
        """Bounded native joins, without resolving each order's identity scopes.

        A floor proves ONLY exact empty coverage for earlier dates. It does not
        replace native partial/group semantics for dates at/after the floor.
        The native pre-filter overflow means no floor can be asserted.
        """
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {lifecycle.IDENTITY_PENDING_TABLE, lifecycle.IDENTITY_PENDING_RESOLUTIONS_TABLE,
            lifecycle.STATUS_OBSERVATIONS_TABLE, lifecycle.OBSERVATIONS_TABLE, lifecycle.IDENTITY_EVIDENCE_TABLE,
            lifecycle.WAREHOUSE_MAPPINGS_TABLE, lifecycle.IDENTITY_MAPPINGS_TABLE, lifecycle.FACILITIES_TABLE,
            PREFIX + "ff_pool_cutover_manifests"}
        if not required <= tables:
            return None  # Native not_applicable is evaluated normally, never assumed exact.
        row = conn.execute("SELECT manifest_json FROM " + PREFIX + "ff_pool_cutover_manifests ORDER BY cutover_at DESC,cutover_id DESC LIMIT 1").fetchone()
        if not row:
            return None
        cutover = json.loads(row[0]).get("cutover_id")
        if not cutover:
            return None
        cursor = lifecycle._lifecycle_quality_cursor(conn, cutover_id=cutover, tables=tables)
        join = " JOIN " + lifecycle.STATUS_OBSERVATIONS_TABLE + " status ON status.observation_sequence=pending.source_status_observation_sequence LEFT JOIN " + lifecycle.OBSERVATIONS_TABLE + " source ON source.order_id=status.order_id AND source.source_revision=status.order_revision LEFT JOIN " + lifecycle.IDENTITY_PENDING_RESOLUTIONS_TABLE + " resolution ON resolution.pending_id=pending.pending_id"
        pending = self._rows(conn, "SELECT source.source_created_at,status.observed_at FROM " + lifecycle.IDENTITY_PENDING_TABLE + " pending" + join + " WHERE pending.cutover_id=? AND resolution.pending_id IS NULL ORDER BY status.observation_sequence LIMIT 100001", (cutover,))
        new = self._rows(conn, "SELECT source.source_created_at,status.observed_at FROM " + lifecycle.STATUS_OBSERVATIONS_TABLE + " status LEFT JOIN " + lifecycle.OBSERVATIONS_TABLE + " source ON source.order_id=status.order_id AND source.source_revision=status.order_revision LEFT JOIN " + lifecycle.IDENTITY_PENDING_TABLE + " pending ON pending.cutover_id=? AND pending.source_status_observation_sequence=status.observation_sequence WHERE status.observation_sequence>? AND pending.pending_id IS NULL ORDER BY status.observation_sequence LIMIT 100001", (cutover, cursor))
        if len(pending) > 100000 or len(new) > 100000:
            return None
        return min((lifecycle.current_business_date(str(created or observed)) for created, observed in [*pending, *new]), default="9999-12-31")

    def _current_evidence(self, conn, tables):
        # These evidence owners are outside MATERIAL_TABLES. Exact bounded
        # current records avoid a false no-change after a new official readback.
        from packages.application.inventory_planning_read_model import (
            INCIDENT_MANIFESTS_TABLE, INCIDENT_LINES_TABLE, SELLER_STOCK_READBACKS_TABLE,
            SELLER_STOCK_LINES_TABLE, INCIDENT_POLICY_TABLE, FUNCTIONAL_ACTIVE_TABLE,
            WB_SNAPSHOTS_TABLE,
        )
        result = {name: digest(self._rows(conn, "SELECT * FROM " + name + " ORDER BY 1,2"))
            for name in (INCIDENT_MANIFESTS_TABLE, INCIDENT_LINES_TABLE, SELLER_STOCK_READBACKS_TABLE,
                         SELLER_STOCK_LINES_TABLE, INCIDENT_POLICY_TABLE) if name in tables}
        if PREFIX + "user_configs" in tables:
            result["legacy_wb_warehouse_exclusions"] = digest(self._rows(conn,
                "SELECT user_key,revision,updated_at,payload_json FROM " + PREFIX + "user_configs WHERE config_key='wb_warehouse_exclusions' ORDER BY user_key"))
        planning_day = ""
        if {FUNCTIONAL_ACTIVE_TABLE, WB_SNAPSHOTS_TABLE} <= tables:
            row = self._rows(conn, "SELECT snapshot.snapshot_date FROM " + FUNCTIONAL_ACTIVE_TABLE + " active JOIN " + WB_SNAPSHOTS_TABLE + " snapshot ON snapshot.version_id=active.version_id WHERE active.slot=1 ORDER BY snapshot.created_at DESC,snapshot.snapshot_id DESC LIMIT 1")
            planning_day = row[0][0] if row else ""
        return result, planning_day


def capture_initial_proofs(adapter: LiveNativeAdapter, deadline_monotonic=None) -> tuple[dict, dict]:
    """Warm complete native proofs within a caller budget; never publishes.

    Fresh compiler/publication captures must call capture directly so a failed
    revalidation cannot become a retry or a new accepted source snapshot.
    """
    bootstrap_reads = {"captures": 0, "bytes": 0, "queries": 0, "temporal_proofs_loaded": 0, "book_blobs_loaded": 0}
    configured_capture_seconds = adapter.max_capture_seconds
    while True:
        if deadline_monotonic is not None:
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                raise LiveSourceUnavailable("live_bootstrap_deadline")
            adapter.max_capture_seconds = min(configured_capture_seconds, remaining)
        try:
            vector = adapter.capture()
        except LiveSourceUnavailable as exc:
            # Only initial proof warming continues, inside the existing hard
            # worker budget. Compiler/portion/fresh publication capture do not
            # retry. A no-progress or terminal source error stays a refusal.
            progress = any(adapter.stats.get(counter, 0) for counter in (
                "plans_loaded", "dated_days_loaded", "component_captures_loaded",
                "temporal_proofs_loaded", "book_blobs_loaded"))
            resumable = str(exc) in {
                "live_ready_bootstrap_pending", "live_dated_bootstrap_pending",
                "live_components_bootstrap_pending", "live_temporal_bootstrap_pending",
                "live_book_bootstrap_pending"}
            # Fresh metadata reads outside the individual proof loaders can
            # exhaust the same byte budget after completed proofs were cached.
            # Continue only initial warming, never timeouts or no-progress reads.
            if str(exc) == "live_source_resource_limit":
                now = time.monotonic()
                resumable = (adapter.stats.get("bytes", 0) > adapter.max_read_bytes and
                    now < adapter.deadline and deadline_monotonic is not None and
                    now < deadline_monotonic)
            if deadline_monotonic is None or not resumable or not progress:
                raise
        else:
            break
        finally:
            bootstrap_reads["captures"] += 1
            bootstrap_reads["bytes"] += adapter.stats.get("bytes", 0)
            bootstrap_reads["queries"] += adapter.stats.get("queries", 0)
            bootstrap_reads["temporal_proofs_loaded"] += adapter.stats.get("temporal_proofs_loaded", 0)
            bootstrap_reads["book_blobs_loaded"] += adapter.stats.get("book_blobs_loaded", 0)
            adapter.max_capture_seconds = configured_capture_seconds
    return vector, bootstrap_reads


def update_live_history(*, adapter: LiveNativeAdapter, runtime, store: HistoryStore,
                        max_recomputes: int = 31, deadline_monotonic=None,
                        rolling14: bool = False, backfill_dates: list[str] | None = None,
                        metric_start_dates: dict[str, str] | None = None, group_blocks: bool = False,
                        begin_phase=None) -> dict:
    if Path(runtime.db_path).resolve() != adapter.db_path or Path(runtime.runtime_dir).resolve() != adapter.runtime_dir:
        raise ValueError("runtime differs from live source bridge")
    if store.root.resolve().is_relative_to(adapter.runtime_dir):
        raise ValueError("derived store must be separate from native runtime")
    business_day = current_business_date_iso(adapter.now)
    if rolling14 and any(day > business_day for day in adapter.days):
        raise LiveSourceUnavailable("history_future_date_unsupported")
    calls_before = adapter.capture_calls
    vector, bootstrap_reads = capture_initial_proofs(adapter, deadline_monotonic)
    initial_fence = adapter.fence
    pointer = store._current()
    old = store.edition() if pointer else None
    rolling_status = store.rolling_status(vector, business_day, backfill_dates or []) if rolling14 else None
    writable_days = store.rolling_scope(vector, business_day, backfill_dates or []) if rolling14 else set(adapter.days)
    if rolling14:
        from packages.application.vitrina_daily_sales_history import prepare_writer
        from packages.procedure_journal import span
        with span("history_inputs", "daily_sales"):
            store.daily_sales_writer = prepare_writer(runtime, adapter.now, old,
                                                      writable_days, rolling_status["dirty_dates"], store=store)
        if begin_phase is not None:
            deadline_monotonic = begin_phase("catalog")
    if old:
        for day, available in adapter.availability.items():
            if not available and day in writable_days and day in old["days"]:
                with closing(store._open_day(store.root / "objects" / (old["days"][day] + ".sqlite3"))) as conn:
                    unit = json.loads(conn.execute("SELECT payload FROM metadata").fetchone()[0])
                if unit["accepted_ready_available"]:
                    # No producer intent distinguishes retention from deletion.
                    # Preserve accepted derived history until that intent exists.
                    raise LiveSourceUnavailable("accepted_ready_source_disappeared:" + day)
    if old and (not rolling_status["dirty_dates"] and not store.start_dates_changed(old,
            metric_start_dates or {}) if rolling14 else old["consumed"] == vector):
        result = {"status": "unchanged", "recomputes": 0, "edition_id": pointer["current"]}
        if rolling14:
            def revalidate_status():
                current = adapter.capture()
                return current if adapter.fence == initial_fence else {**current, "publication_fence": "changed"}
            if begin_phase is not None:
                deadline_monotonic = begin_phase("dated_write")
            result = store.update_rolling_status(vector=vector, business_date=business_day,
                backfill_dates=backfill_dates or [], revalidate=revalidate_status,
                expected_base=pointer["current"], deadline_monotonic=deadline_monotonic)
        return {**result, "compiler_constructed": False, "source_reads": adapter.stats,
                "bootstrap_source_reads": bootstrap_reads,
                "capture_calls": adapter.capture_calls - calls_before}
    # The merged reader catalog may include retired archive-only rows. A day
    # compiler may reuse only an actual day catalog, never that display union.
    catalog_id = (store.day_catalogs(old)[max(old["days"])] if rolling14 and old
                  else old["catalog"] if old else None)
    catalog = _read(store.root / "catalogs" / (catalog_id + ".json")) if catalog_id else None
    with ExitStack() as batch:
        adapter.require_source_families()
        batch.enter_context(window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir))
        if adapter.capture() != vector or adapter.fence != initial_fence:
            return {"status": "superseded", "recomputes": 0, "compiler_constructed": False}
        # Capture-only bulk reads retain their 20s bound. Extra compiler
        # consumers use the remaining portion budget, never a stale capture
        # deadline; the same accumulated byte cap remains in force.
        adapter.deadline = deadline_monotonic if deadline_monotonic is not None else float("inf")
        try:
            from packages.application.web_vitrina_dated_source_quality import retained_scope_reader
            compiler = NativeDatedCompiler(runtime, adapter.now, adapter.days[0], adapter.days[-1],
                existing_catalog=catalog, prepared_context=adapter.context,
                prepared_availability=adapter.availability,
                lifecycle_quality_resolver=adapter.lifecycle_quality_resolver, group_blocks=group_blocks,
                source_scope_reader=retained_scope_reader(store, old))
            def revalidate():
                # Close the entire bounded portion before obtaining a fresh fence.
                # Pending/error paths also close through ExitStack's finally.
                adapter.finish_quality_portion(prune=True)
                batch.close()
                current = adapter.capture()
                return current if adapter.fence == initial_fence else {**current, "publication_fence": "changed"}
            def compile_day(day):
                from packages.application.fulfillment_history import protect_past
                unit = protect_past(store, old, compiler.compile(day), business_day=business_day,
                                    deadline=deadline_monotonic, historical_receipt=adapter.historical_receipt)
                week = (old or {}).get("buyout_proxy_weeks", {}).get(day)
                if week and day < business_day:
                    from packages.application.web_vitrina_source_history_repair import reapply_buyout_week
                    reapply_buyout_week(runtime, unit, compiler.catalog, week)
                if not rolling14 or day >= business_day:
                    return unit
                from packages.application.day_publication_retention import protect_rolling, ready_evidence
                issues, reports = ready_evidence(runtime, day, adapter.ready_keys.get(day))
                return protect_rolling(store, old, unit, business_day=business_day, deadline=deadline_monotonic,
                                       issues=issues, reports=reports)

            if begin_phase is not None:
                # The compiler and the writer keep the same source snapshot.
                # Both dated closures must see the granted deadline as well.
                deadline_monotonic = adapter.deadline = begin_phase("dated_write")
            result = store.update(vector=vector, catalog=compiler.catalog, compile_day=compile_day,
                revalidate=revalidate, max_recomputes=max_recomputes,
                deadline_monotonic=deadline_monotonic, expected_base=pointer["current"] if pointer else None,
                business_date=business_day if rolling14 else None, backfill_dates=backfill_dates,
                metric_start_dates=metric_start_dates)
        finally:
            # Partial/error portions preserve complete scope proofs. They are
            # validated against fresh inputs before reuse by a later pin.
            original = sys.exception()
            if original is None:
                adapter.finish_quality_portion()
            else:
                try:
                    adapter.finish_quality_portion()
                except Exception as cache_error:
                    original.add_note("quality_cache_persistence_failed:" + type(cache_error).__name__)
    return {**result, "compiler_constructed": True, "source_reads": adapter.stats,
            "bootstrap_source_reads": bootstrap_reads,
            "capture_calls": adapter.capture_calls - calls_before}
