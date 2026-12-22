"""Offline contracts for source observations. Never load a production profile."""
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, fields, MISSING, replace
from unittest.mock import patch
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from packages.application import day_sources as sources, day_stock_sources as stocks
from packages.application import sheet_vitrina_v1_buyout_percent as deferred
from packages.application import promo_observations as promo
from packages.application.ads_bids_block import transform_legacy_payload
from packages.application.card_rating import seller_rating, rating_from_stars
from packages.application.sheet_vitrina_v1_live_plan import (
    _MetricEvaluator, SlotLookups, TemporalLiveSources, _is_valid_temporal_candidate,
    TEMPORAL_SLOT_TODAY_CURRENT,
)
from packages.application.web_vitrina_weighted_position import position_for_day
from packages.application.vitrina_economics import project_catalog_economics
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item, MetricV2Item

DAY = "2026-12-14"
CLOSED = "2026-12-15T05:00:00+04:00"
EVENING = DAY + "T20:00:00+04:00"
NM = 1235419785


def receipt(key, data, ids=(NM,)):
    return sources.source_receipt(key, DAY, ids, NS(kind=data.get("kind", "success")), data)


def api(*, ids=(NM,), at=CLOSED):
    items = [{"date": DAY, "nm_id": n, "metric": k, "value": v}
             for n in ids for k, v in (("orderCount", 2), ("orderSum", 800), ("openCount", 12))]
    return dict(kind="success", date_from=DAY, date_to=DAY, items=items, count=len(items),
                diagnostics=dict(source_observed_at=at, requested_nm_ids=list(ids), batch_count=1))


def ad_catalog():
    """Public day scope from the 0242 roster example, reduced to the input fields."""
    scope = dict(business_date=DAY, candidate_nm_ids=[101, 102, 104],
                 assortment_state={"101": "included", "102": "pending", "104": "excluded"},
                 working_nm_ids=[101], pending_nm_ids=[102], unknown_assortment_nm_ids=[],
                 unmapped_nm_ids=[], ordered_nm_ids=[102], applicable_nm_ids=[101, 102],
                 auto_required_nm_ids=[102], auto_reconciliation_nm_ids=[101], scope_version="scope-14")
    return dict(catalog_version="catalog-rev", mode="unified", fact_nm_ids=[101, 102, 103, 104],
                working_nm_ids_by_date={DAY: [101]}, day_scopes={DAY: scope},
                unknown_assortment_nm_ids_by_date={DAY: []}, unresolved_nm_ids_by_date={DAY: []})


def requested_sizes(*sizes):
    # The catalog request precedes every warehouse response.
    mapping = [dict(nm_id=NM, chrt_id=i) for i in sorted(sizes)]
    return dict(complete=True, requested_nm_ids=[NM], requested_chrt_count=len(sizes),
                mapping_digest=sources.digest(sources.canonical(mapping)))


def metrics_for(lookup, keys, config):
    catalog = {key: MetricV2Item(key, True, scope, key, "metric", ref, True, "number", i, "WB")
               for i, (key, scope, ref) in enumerate(keys)}
    return _MetricEvaluator(enabled_config=config, metrics_by_key=catalog, formulas_by_id={},
                            live_sources=TemporalLiveSources([], [], {DAY: lookup}, {}))


TOMORROW = "2026-12-15"
PIN = datetime.fromisoformat(TOMORROW + "T12:00:00+04:00")
FIN = "fin_report_daily"
ADS = "ads_compact"
SELLER = "prices_snapshot"
FBS = "official_fbs_stock_snapshot_v1"
WB_QTY = "inventory_wb_total_qty_v1"
FBS_QTY = "inventory_fbs_total_qty_v1"
FBS_PREFIX = "inventory_fbs_facility_available_qty_v1:"
WALLET, DISCOUNT = "buyer_wallet_price_rub", "effective_nonwallet_discount"


def financial_response(tmp, *, outside=False, only_outside=False):
    from apps.finance_daily_report_contract_smoke import Fixtures, row

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return PIN.astimezone(tz)

    rows = [] if only_outside else [row(1, NM, rrDate=DAY)]
    if outside or only_outside:
        rows.append(row(2, 99866376, rrDate=DAY, retailPriceWithDisc="255"))
    with TemporaryDirectory(dir=tmp) as root, patch("packages.adapters.wb_finance_api.datetime", Clock):
        return asdict(Fixtures(Path(root)).run(rows, snapshot_date=DAY, roster=[NM]))


def price_responses():
    item = dict(nm_id=NM, price_measured_at=EVENING, buyer_wallet_price_rub=360, buyer_nonwallet_price_rub=370,
        discount_measured_at=DAY+"T09:00:00+04:00", discount_nonwallet_price_rub=400,
        discount_seller_measured_at=DAY+"T09:05:00+04:00", discount_seller_discounted_price_rub=500,
        effective_nonwallet_discount=.2, price_observation_reference="one", discount_observation_reference="two",
        auth_run_reference="current", profile_reference="current")
    return {SELLER: dict(snapshot_date=DAY, items=[dict(nm_id=NM, price_seller_discounted=500)],
                diagnostics=dict(requested_nm_ids=[NM], source_observed_at=EVENING, batch_count=1)),
            sources.BUYER: dict(snapshot_date=DAY, items=[item],
                diagnostics=dict(source_observed_at=EVENING, projection_policy="authenticated_daily_independent_v2"))}


def campaign_response(ids=(101, 104)):
    from apps import ads_partial_publication_smoke as ads
    with patch.object(ads, "OBS", CLOSED):
        data = asdict(ads.partial(day=DAY, nms=ids))
    proof = sources.DatedEvidence(DAY, "v", campaign_roster=dict(date=DAY, version="r",
        complete=True, members={"5": [101], "6": [104]}),
        campaign_activity={"6": dict(date=DAY, version="v", active=False, charges=0)})
    return data, proof


def stock_inputs(*, mixed=False, both=False):
    warehouses = [dict(seller_warehouse_id=1, facility_id="bykovo", mapping_id="mx", source_digest="r")]
    if both:
        warehouses.append(dict(seller_warehouse_id=2, facility_id="orenburg", mapping_id="m2", source_digest="r2"))
    generation = dict(complete=True, warehouse_scope=dict(complete=True, warehouse_count=len(warehouses)),
        catalog_scope=requested_sizes(7, 8), generation_id="g", generation_digest="v", warehouses=warehouses)
    runs = []
    for w in warehouses:
        wh = w["seller_warehouse_id"]
        run = dict(registry_run_id="g", run_id="run" if wh == 1 else "run2", seller_warehouse_id=wh,
            snapshot_at=EVENING if wh == 1 else DAY+"T21:00:00+04:00", source_digest=w["source_digest"], complete=True)
        rows = [dict(seller_warehouse_id=wh, nm_id=NM, chrt_id=i, amount=0, provenance="explicit_wb_row") for i in (7, 8)]
        if mixed and wh == 1:
            rows[0]["amount"] = 5
            rows[1]["provenance"] = "omitted_requested_zero"
        runs.append((run, rows))
    ident = (1, NM, 8, "mx")
    proof = sources.DatedEvidence(DAY, "v", absences={ident: dict(identity=ident, version="v",
        basis="explicit_zero", observed_at=DAY+"T15:00:00+04:00", checked_through=EVENING,
        continuous_mapping=True, contradiction=False)})
    wb = dict(skus={str(NM): 12}, requested_nm_ids=[NM], explicit_nm_ids=[NM], observed_at=EVENING, snapshot_id="wb1")
    return (wb, generation, runs), proof


def physical_read(inputs):
    from contextlib import ExitStack
    wb, generation, runs = inputs

    def wb_read(*args, verified_runs, **kw):
        if wb is None:
            return {}
        verified_runs.append(wb)
        return {NM: [dict(observed_at=wb["observed_at"], value=wb["skus"][str(NM)])]}

    def fbs_read(*args, verified_runs, **kw):
        verified_runs.extend(runs)
        # Like dated_stock_observations, deliver separately retained daytime
        # observations even when the final generation has entirely reset.
        return {NM: [dict(observed_at=run["snapshot_at"], seller_warehouse_id=run["seller_warehouse_id"],
                          value=sum(row["amount"] for row in rows))
                     for run, rows in runs if run["snapshot_at"] < EVENING]}

    stack = ExitStack()
    stack.enter_context(patch.object(stocks, "read_official_wb_day_observations", side_effect=wb_read))
    stack.enter_context(patch.object(stocks, "dated_stock_observations", side_effect=fbs_read))
    stack.enter_context(patch.object(stocks, "_complete_source_generation", return_value=generation))
    return stack


def collect_plan(runtime, payloads, catalog, ids):
    """Only the remote loaders and independent scope are synthetic. Keep the
    real status capture, source-specific collection and plan metadata."""
    from apps.ready_publication_smoke import make_plan
    from apps.sheet_vitrina_v1_business_time_smoke import _build_live_plan
    from apps.finance_daily_report_contract_smoke import namespace
    from packages.application import sheet_vitrina_v1_live_plan as live
    from packages.contracts.sheet_vitrina_v1 import SheetVitrinaV1TemporalSlot

    def capture(source_key, execution_mode, current_web_source_sync_note, **kw):
        data = payloads[source_key]
        kw["loader"] = lambda: namespace({"kind": "success", **data})
        return live._capture_live_source(source_key=source_key, **kw)

    slot = SheetVitrinaV1TemporalSlot("yesterday_closed", "closed", DAY)
    block = _build_live_plan(runtime)
    block.now_factory = lambda: PIN
    config = [ConfigV2Item(nm, True, str(nm), "Clean", i) for i, nm in enumerate(ids)]
    with (patch.object(block, "_capture_slot_source", side_effect=capture),
          patch.object(live, "require_stock_catalog_scope", return_value=dict(policy="test", scope_digest="x", nm_ids=ids)),
          patch.object(live, "load_authenticated_buyer_source_scope", return_value=(ids, "test"))):
        loaded = block._load_live_sources(config, [slot], None, source_keys=set(payloads))
    return replace(make_plan(DAY, TOMORROW), metadata=dict(sku_catalog_scopes=catalog,
        day_sources_v1=sources.receipts([slot], loaded)))


def read_plan(plan, proof=None):
    with closing(sqlite3.connect(":memory:")) as conn:
        return sources.bind_material_inputs(plan, conn, now=PIN, book={}, business_day=TOMORROW,
                                           evidence_reader=lambda c, day: proof)


def output(plan):
    return plan.metadata["day_sources_v1"][DAY]


class TransferTests(TestCase):
    @staticmethod
    def plan(payloads, catalog=None, ids=(NM,)):
        from apps.ready_publication_smoke import make_plan
        initial = {k: receipt(k, data, ids) for k, data in payloads.items()}
        return replace(make_plan(DAY, TOMORROW), metadata=dict(sku_catalog_scopes=catalog or {},
            day_sources_v1={DAY: initial}))

    def test_financial_operations_and_six_totals(self):
        from packages.domain.finance_daily_report import _digest
        with TemporaryDirectory() as tmp:
            for outside in (False, True):
                data = financial_response(tmp, outside=outside)
                plan = self.plan({FIN: data})
                result = output(read_plan(plan))[FIN]
                self.assertTrue(result["reconciled"] and result["pagination"]["complete"])
                self.assertEqual(result["source_digest"], result["day_reconciliation"]["source_digest"])
                self.assertEqual(result["contract_digest"], result["day_reconciliation"]["contract_digest"])
                self.assertEqual(result["facts"][str(NM)]["fin_buyout_rub"]["source_value"], 100)
                totals = result["calculations"]
                self.assertEqual(len(totals), 6)
                self.assertEqual(totals["TOTAL|total_fin_buyout_rub"]["value"], 100)
                self.assertEqual(totals["TOTAL|fin_storage_fee_total"]["value"], 4 if outside else 2)
                if outside:
                    self.assertEqual(result["day_reconciliation"]["outside"]["99866376"]["amounts"]["fin_buyout_rub"], "255.0")
                for field in ("fin_buyout_rub", "fin_storage_fee_total"):
                    changed = deepcopy(data)
                    check = changed["diagnostics"]["day_reconciliation"]
                    check["all"][field] = str(Decimal(check["all"][field]) + Decimal("0.01"))
                    del check["digest"]
                    check["digest"] = _digest(check)
                    invalid = receipt(FIN, changed)
                    self.assertFalse(invalid["reconciled"] or invalid["response_complete"] or invalid["facts"])
                for field in ("day_reconciliation", "pagination", "finance_report"):
                    lost = deepcopy(data)
                    del lost["diagnostics"][field]
                    self.assertFalse(receipt(FIN, lost)["reconciled"])
                self.assertFalse(receipt(FIN, dict(data, items=[]))["reconciled"])
            quiet = receipt(FIN, financial_response(tmp, only_outside=True))
            fact = quiet["facts"][str(NM)]["fin_buyout_rub"]
            self.assertEqual((fact["value"], fact["origin"]), (0, "complete_report_no_matching_operation"))

    def test_cached_proof_loss_and_replacement(self):
        with TemporaryDirectory() as tmp:
            data = {FIN: financial_response(tmp), **price_responses()}
        saved = read_plan(self.plan(data))
        self.assertEqual(output(read_plan(saved)), output(saved))
        for key, field in ((FIN, "day_reconciliation"), (FIN, "pagination"), (FIN, "observation_version"),
                           (SELLER, "facts"), (sources.BUYER, "version")):
            damaged = deepcopy(saved)
            del output(damaged)[key][field]
            invalid = output(read_plan(damaged))[key]
            self.assertFalse(invalid["response_complete"] or invalid["fresh"] or invalid.get("reconciled"))
            self.assertEqual(invalid["facts"], {})
            self.assertEqual(invalid["calculations"], {})
        altered = deepcopy(saved)
        output(altered)[sources.BUYER]["facts"][str(NM)][WALLET]["value"] = 0
        self.assertFalse(output(read_plan(altered))[sources.BUYER]["response_complete"])
        self.assertTrue(output(read_plan(altered))[FIN]["reconciled"])
        legacy = deepcopy(saved)
        legacy.metadata["day_sources_v1"]["2025-01-01"] = {"stocks": {"version": "closed"}}
        self.assertEqual(read_plan(legacy).metadata["day_sources_v1"]["2025-01-01"], {"stocks": {"version": "closed"}})

    def test_three_price_clocks_and_independent_failures(self):
        def read(**changes):
            data = price_responses()
            data[sources.BUYER]["items"][0].update(changes)
            return output(read_plan(self.plan(data)))
        result = read()
        seller = result[SELLER]["facts"][str(NM)]["price_seller_discounted"]
        facts = result[sources.BUYER]["facts"][str(NM)]
        self.assertEqual((seller["value"], seller["latest_valid"], seller["observed_at"]), (500, True, EVENING))
        self.assertEqual((facts[WALLET]["value"], facts[WALLET]["observed_at"]), (360, EVENING))
        self.assertTrue(facts[WALLET]["authenticated"] and facts[WALLET]["same_pair"])
        self.assertEqual((facts[DISCOUNT]["value"], facts[DISCOUNT]["observed_at"], facts[DISCOUNT]["seller_at"]),
                         (.2, DAY+"T09:00:00+04:00", DAY+"T09:05:00+04:00"))
        self.assertEqual(result[sources.BUYER]["source_observed_at"], EVENING)
        self.assertEqual(result[sources.BUYER]["calculations"]["TOTAL|avg_effective_nonwallet_discount"]["value"], .2)
        for change in (dict(discount_seller_measured_at=DAY+"T09:05:00.001+04:00"),
                       dict(discount_observation_reference=""), dict(discount_nonwallet_price_rub=401)):
            bad = read(**change)[sources.BUYER]
            self.assertFalse(bad["facts"][str(NM)][DISCOUNT]["latest_valid"])
            self.assertEqual(bad["facts"][str(NM)][WALLET]["value"], 360)
            self.assertFalse(bad["calculations"])
        stale = read(price_measured_at=CLOSED)[sources.BUYER]["facts"][str(NM)]
        self.assertFalse(stale[WALLET]["latest_valid"])
        self.assertTrue(stale[DISCOUNT]["latest_valid"])
        missing = read(auth_run_reference="")[sources.BUYER]["facts"][str(NM)]
        self.assertFalse(any(f["authenticated"] or f["latest_valid"] for f in missing.values()))
        zero = read(discount_nonwallet_price_rub=500, effective_nonwallet_discount=0)[sources.BUYER]
        self.assertEqual(zero["facts"][str(NM)][DISCOUNT]["origin"], "zero")
        for val, origin in ((0, "inferred_zero"), (None, "missing")):
            r = read(effective_nonwallet_discount=val)[sources.BUYER]["facts"][str(NM)][DISCOUNT]
            self.assertEqual((r["origin"], r["value"]), (origin, None))

    def test_auth_projection_and_missing_rows(self):
        buyer = price_responses()[sources.BUYER]
        del buyer["diagnostics"]["source_observed_at"]
        item = buyer["items"][0]
        item["metric_observations"] = {
            WALLET: dict(measured_at=EVENING, observation_reference="one"),
            "buyer_nonwallet_price_rub": dict(measured_at=EVENING, observation_reference="one"),
            DISCOUNT: dict(measured_at=item["discount_measured_at"], observation_reference="two"),
        }
        def facts():
            return receipt(sources.BUYER, buyer)["facts"][str(NM)]
        self.assertTrue(facts()[WALLET]["same_pair"])
        item["metric_observations"]["buyer_nonwallet_price_rub"]["observation_reference"] = "other"
        self.assertFalse(facts()[WALLET]["same_pair"])
        self.assertTrue(facts()[DISCOUNT]["latest_valid"])
        buyer["diagnostics"]["current_profile_reference"] = "changed"
        self.assertFalse(facts()[DISCOUNT]["authenticated"])
        seller = price_responses()[SELLER]
        seller["items"][0]["price_seller_discounted"] = 0
        self.assertEqual(receipt(SELLER, seller)["facts"][str(NM)]["price_seller_discounted"]["origin"], "inferred_zero")
        seller["items"].clear()
        self.assertFalse(receipt(SELLER, seller)["response_complete"])
        self.assertFalse(receipt(sources.BUYER, dict(buyer, items=[]))["response_complete"])
        partial = dict(price_responses()[sources.BUYER], kind="incomplete", missing_nm_ids=[102],
                       requested_count=2, covered_count=1)
        result = receipt(sources.BUYER, partial, [102, NM])
        self.assertFalse(result["response_complete"])
        self.assertTrue(result["facts"][str(NM)][WALLET]["latest_valid"])

    def test_wb_activity_and_fbs_version_are_independent(self):
        plan = self.plan({"stocks": dict(snapshot_date=DAY, items=[])})
        inputs, proof = stock_inputs()
        wb, _, runs = inputs
        wb["skus"][str(NM)] = 0
        with physical_read(inputs):
            first = output(read_plan(plan, proof))
            runs[0][1][0]["amount"] = 5
            second = output(read_plan(plan, proof))
            self.assertEqual(second["stocks"]["positive_nm_ids"], [])
            self.assertEqual(second[FBS]["positive_nm_ids"], [NM])
            self.assertEqual(second["stocks"]["metrics"]["stock_total"][str(NM)], 5)
            self.assertEqual(first["stocks"]["observation_version"], second["stocks"]["observation_version"])
            self.assertNotEqual(first["stocks"]["version"], second["stocks"]["version"])
            self.assertEqual(second["stocks"]["fbs_version"], second[FBS]["version"])
            runs[0][1][0]["amount"] = 0
            runs.append((dict(runs[0][0], snapshot_at=DAY+"T12:00:00+04:00", run_id="early"),
                         [dict(r, amount=1) for r in runs[0][1]]))
            after = output(read_plan(plan, proof))[FBS]
            self.assertEqual(after["positive_nm_ids"], [NM])
            self.assertEqual(after["facts"][str(NM)][FBS_QTY]["day_max"], 2)
            self.assertEqual(after["facts"][str(NM)][FBS_QTY]["value"], 0)
            wb["explicit_nm_ids"] = []
            lost = output(read_plan(plan, proof))
            self.assertFalse(lost["stocks"]["response_complete"])
            self.assertTrue(lost[FBS]["response_complete"])

    def test_full_warehouse_plan_and_version_links(self):
        plan = self.plan({"stocks": dict(snapshot_date=DAY, items=[])})
        for mixed in (True, False):
            inputs, proof = stock_inputs(mixed=mixed, both=True)
            with physical_read(inputs):
                saved = read_plan(plan, proof)
                data = output(saved)
                self.assertEqual(output(read_plan(saved, proof)), data)
                fbs, wb = data[FBS], data["stocks"]
                self.assertEqual(wb["fbs_version"], fbs["version"])
                facts = fbs["facts"][str(NM)]
                self.assertEqual(wb["facts"][str(NM)][WB_QTY]["value"], 12)
                self.assertTrue(wb["facts"][str(NM)][WB_QTY]["latest_complete"])
                self.assertEqual(facts[FBS_PREFIX+"orenburg"]["observed_at"], DAY+"T21:00:00+04:00")
                self.assertEqual(facts[FBS_PREFIX+"orenburg"]["value"], 0)
                total = facts[FBS_QTY]
                self.assertTrue(total["latest_complete"])
                self.assertEqual(total["day_coverage"], "observations_only")
                self.assertEqual(len(total["pairs"]), 4)
                self.assertEqual(total["value"], None if mixed else 0)
                self.assertEqual(total["day_max"], 5 if mixed else 0)
                self.assertEqual(wb["metrics"]["stock_total"][str(NM)], None if mixed else 12)
                if mixed:
                    self.assertEqual(fbs["verification_version"], proof.version)
                    pair = facts[FBS_PREFIX+"bykovo"]["pairs"]["8"]
                    self.assertEqual((pair["origin"], pair["value"]), ("verified_absence", None))
                    self.assertTrue(pair["binding_unchanged"] and pair["no_contradiction"] and pair["complete"])
                    self.assertFalse(output(read_plan(saved))[FBS]["response_complete"])
                else:
                    versions = wb["calculations"]["TOTAL|total_stock_total"]["input_versions"]
                    self.assertEqual(versions[FBS], fbs["version"])
        for change in ("size", "warehouse", "version", "missing", "plan", "late"):
            inputs, proof = stock_inputs(both=True)
            wb, generation, runs = inputs
            if change == "size":
                runs[0][1][1]["chrt_id"] = 99
            elif change == "warehouse":
                runs.pop()
            elif change == "version":
                runs[0][0]["generation_digest"] = "different"
            elif change == "missing":
                runs[0][1].pop()
            elif change == "plan":
                del generation["catalog_scope"]["mapping_digest"]
            else:
                runs[0][0]["snapshot_at"] = DAY+"T23:00:00+04:00"
            with physical_read(inputs):
                data = output(read_plan(plan, proof))
                self.assertFalse(data[FBS]["response_complete"])
                self.assertIsNone(data["stocks"]["metrics"]["stock_total"][str(NM)])
                self.assertEqual(data["stocks"]["facts"][str(NM)][WB_QTY]["source_value"], 12)

    def test_qualified_partial_campaign_keeps_transport_and_clicks(self):
        data, proof = campaign_response()
        initial = self.plan({ADS: data}, ad_catalog(), [101, 104])
        result = read_plan(initial, proof)
        ad = output(result)[ADS]
        self.assertEqual(ad["kind"], "incomplete")
        self.assertFalse(ad["transport_complete"])
        self.assertTrue(ad["qualified_partial"] and ad["fresh"])
        self.assertEqual(ad["missing_nm_ids"], [104])
        self.assertEqual(ad["qualified_missing_nm_ids"], [104])
        self.assertEqual(ad["facts"]["101"]["ads_clicks"]["source_value"], 3)
        self.assertEqual(ad["calculations"]["TOTAL|total_ads_clicks"]["value"], 3)
        proof104 = ad["facts"]["104"]["campaign"]
        self.assertEqual(proof104["campaign_ids"], [6])
        self.assertTrue(proof104["reconciled"] and proof104["all_outside"] and not proof104["active"])
        self.assertEqual(proof104["spend"], 0)
        self.assertEqual(proof104["scope_version"], "scope-14")
        self.assertEqual(output(read_plan(result, proof)), output(result))
        old = deepcopy(result)
        output(old)[ADS]["attempt"]["batches"] = []
        for invalid in (read_plan(old, proof), read_plan(result), read_plan(result, replace(proof, campaign_activity={})),
                        read_plan(result, replace(proof, campaign_roster=dict(proof.campaign_roster,
                            members={"5": [101, 104], "6": [104]})))):
            packet = output(invalid)[ADS]
            self.assertFalse(packet["response_complete"] or packet["qualified_partial"])
            self.assertNotIn("campaign", packet["facts"].get("104", {}))
        for change in (dict(active=True), dict(charges=.01), dict(campaign_roster_version="stale")):
            negative = replace(proof, campaign_activity={"6": dict(proof.campaign_activity["6"], **change)})
            self.assertFalse(output(read_plan(result, negative))[ADS]["qualified_partial"])
        damaged = deepcopy(data)
        del damaged["items"][0]["ads_clicks"]
        self.assertFalse(output(read_plan(self.plan({ADS: damaged}, ad_catalog(), [101, 104]), proof))[ADS]["response_complete"])
        data["diagnostics"]["batches"][0]["source_observed_at"] = TOMORROW+"T04:59:59+04:00"
        stale = output(read_plan(self.plan({ADS: data}, ad_catalog(), [101, 104]), proof))[ADS]
        self.assertFalse(stale["fresh"] or stale["qualified_partial"] or stale["qualified_missing_nm_ids"])
        self.assertNotIn("campaign", stale["facts"].get("104", {}))

    def test_review_ad_transport_and_numeric_types(self):
        raw, proof = campaign_response()
        for failure in ("batch", "list", "transport", "error", "fraction", "missing_digest"):
            data = deepcopy(raw)
            diagnostics = data["diagnostics"]
            if failure == "batch":
                diagnostics["batches"][0]["digest"] = "sha256:" + "0" * 64
            elif failure == "list":
                diagnostics["campaign_list_digest"] = "sha256:" + "0" * 64
            elif failure == "transport":
                diagnostics["attempt_status"] = "rejected"
            elif failure == "error":
                diagnostics["error_code"] = "ads_transport_error"
            elif failure == "fraction":
                data["items"][0]["ads_clicks"] = .5
            else:
                del diagnostics["source_digest"]
            result = output(read_plan(self.plan({ADS: data}, ad_catalog(), [101, 104]), proof))[ADS]
            with self.subTest(failure=failure):
                self.assertFalse(result["response_complete"] or result.get("qualified_partial") or result["calculations"])
                self.assertNotIn("104", result["facts"])
        with TemporaryDirectory() as tmp:
            report = financial_response(tmp)
        report["items"][0]["fin_buyout_rub"] = "100.0"
        report["storage_total"]["fin_storage_fee_total"] = "2.0"
        receipt_fin = receipt(FIN, report)
        self.assertEqual(receipt_fin["calculations"]["TOTAL|total_fin_buyout_rub"]["source_value"], 100.0)
        self.assertEqual(receipt_fin["calculations"]["TOTAL|fin_storage_fee_total"]["source_value"], 2.0)
        report["diagnostics"]["attempt_status"] = "rejected"
        self.assertFalse(receipt(FIN, report)["reconciled"])

    def test_review_inconsistent_measurements(self):
        response = price_responses()
        seller, buyer = response[SELLER], response[sources.BUYER]
        seller["diagnostics"]["source_observed_at"] = "2026-12-13T20:00:00+04:00"
        seller["source_fetched_at"] = EVENING
        cached = receipt(SELLER, seller)
        self.assertFalse(cached["fresh"] or cached["facts"][str(NM)]["price_seller_discounted"]["latest_valid"])
        self.assertEqual(cached["source_observed_at"], seller["diagnostics"]["source_observed_at"])

        def valid(**changes):
            item = dict(buyer["items"][0], **changes)
            result = receipt(sources.BUYER, dict(buyer, items=[item]))
            return [result["facts"][str(NM)][k]["latest_valid"] for k in (WALLET, DISCOUNT)]

        self.assertEqual(valid(discount_observation_reference="one"), [False, False])
        self.assertEqual(valid(price_observation_reference="run:999"), [False, True])
        self.assertEqual(valid(discount_observation_reference="run:999"), [True, False])
        self.assertEqual(valid(measured_at="2026-12-13T20:00:00+04:00"), [False, True])
        self.assertEqual(valid(price_observation_reference=f"r1:{NM}", discount_observation_reference=f"r2:{NM}"),
                         [True, True])
        self.assertEqual(valid(discount_observation_reference="one", price_measured_at=DAY+"T09:00:00+04:00",
                               buyer_nonwallet_price_rub=400), [True, True])
        buyer["diagnostics"]["cutoff_at"] = DAY+"T07:00:00+04:00"
        self.assertEqual(valid(), [False, False])
        buyer["diagnostics"]["cutoff_at"] = DAY+"T10:00:00+04:00"
        self.assertEqual(valid(), [False, True])

    def test_real_ready_reload_after_pinned_read(self):
        from apps.ready_publication_smoke import save, seed
        from datetime import timezone
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = seed(root)
            stock, evidence = stock_inputs(mixed=True)
            ad, independent = campaign_response()
            calls = []
            def reader(conn, day):
                self.assertTrue(conn.in_transaction)
                calls.append(day)
                return independent if ADS in payloads else evidence

            runtime.day_source_reader = reader
            values = {FIN: financial_response(tmp, outside=True), **price_responses(), sources.FUNNEL: api(),
                      "stocks": dict(snapshot_date=DAY, items=[])}
            for payloads, ids in ((values, [NM]), ({ADS: ad}, [101, 104])):
                plan = collect_plan(runtime, payloads, ad_catalog(), ids)
                with physical_read(stock):
                    save(runtime, plan, now=PIN.astimezone(timezone.utc))
                reloaded = RegistryUploadDbBackedRuntime(runtime_dir=root).load_sheet_vitrina_ready_snapshot(DAY)
                data = output(reloaded)
                if ADS in payloads:
                    self.assertFalse(output(plan)[ADS]["response_complete"])
                    self.assertTrue(data[ADS]["facts"]["104"]["campaign"]["reconciled"])
                else:
                    self.assertEqual(data[FIN]["facts"][str(NM)]["fin_buyout_rub"]["value"], 100)
                    self.assertEqual(data[sources.BUYER]["facts"][str(NM)][WALLET]["value"], 360)
                    self.assertEqual(data["stocks"]["fbs_version"], data[FBS]["version"])
                    self.assertTrue(data[FBS]["facts"][str(NM)][FBS_QTY]["latest_complete"])
                self.assertTrue(all(sources._intact(v, k, DAY) for k, v in data.items() if k != sources.FUNNEL))
                # Bound once in the read snapshot, then checked again in
                # the commit transaction. Both reads must refer to D.
                self.assertEqual(calls, [DAY, DAY])
                calls.clear()


class DelayedBuyoutTests(TestCase):
    """Real temporal tables and dated source reader, no upstream or live data."""
    days = ("2026-12-13", "2026-12-14")

    def setUp(self):
        from packages.application.day_source_reader import read_day_evidence
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        self.rt = RegistryUploadDbBackedRuntime(Path(self.enterContext(TemporaryDirectory())))
        self.rt.day_source_reader = read_day_evidence
        self.calls = []
        self.now = datetime.fromisoformat("2026-12-20T06:00:00+04:00")
        self.returned = {day: {101:(2, 0)} for day in self.days}

    def seed(self, day, counts, *, legacy=False, expected=None):
        at = (date.fromisoformat(day) + timedelta(days=1)).isoformat() + "T01:01:00Z"
        items = [dict(date=day, nm_id=nm, metric="orderCount", value=n) for nm,n in counts.items()]
        payload = dict(kind="success",date_from=day,date_to=day,count=len(items),items=items)
        if not legacy:
            payload["diagnostics"] = dict(requested_nm_ids=expected or list(counts),
                                          batch_count=1,source_observed_at=at)
        self.rt.save_temporal_source_slot_snapshot(source_key=sources.FUNNEL,snapshot_date=day,
            snapshot_role="accepted_closed_day_snapshot",captured_at=at,payload=payload)
        self.rt.save_temporal_source_snapshot(source_key=sources.FUNNEL,snapshot_date=day,
                                               captured_at=at,payload=payload)

    def original(self):
        with closing(sqlite3.connect(self.rt.db_path)) as conn:
            return [conn.execute("SELECT * FROM "+table+" WHERE source_key=? ORDER BY snapshot_date",
                                 (sources.FUNNEL,)).fetchall()
                    for table in ("temporal_source_snapshots","temporal_source_slot_snapshots")]

    def execute(self, request):
        self.calls.append(request)
        items = [dict(date=d,nm_id=nm,metric=key,value=value)
                 for d,rows in self.returned.items() if request.date_from <= d <= request.date_to
                 for nm,(qty,rate) in rows.items()
                 for key,value in (("orderCount",qty),("buyoutPercent",rate))]
        return NS(result=NS(kind="success",items=items))

    def capture(self, ids=(101,), pinned=None, at=None):
        return deferred.capture_mature_buyout_percent_snapshots(runtime=self.rt,
            sales_funnel_history_block=self, enabled_nm_ids=ids, now=self.now,
            ordered_nm_ids_by_date=pinned, independent_orders=True, captured_at_factory=at)

    def read(self):
        return deferred.load_buyout_percent_snapshot_metrics(runtime=self.rt, snapshot_dates=self.days,
                                                            nm_ids=[101],require_mature_capture=True)

    def test_legacy_observation_survives_the_window_without_becoming_confirmation(self):
        for day in self.days:
            self.seed(day,{101:2},legacy=True)
        before = self.original()
        digest = deferred.buyout_source_payload_digest(self.rt,date_from=self.days[0],date_to=DAY)
        result = self.capture()
        self.assertEqual(result.requested_dates,self.days)
        self.assertEqual((self.calls[0].date_from,self.calls[0].date_to),self.days)
        self.assertEqual(self.calls[0].nm_ids,[101])
        self.assertEqual(result.observed_dates,self.days)
        repeated = self.capture()
        self.assertEqual(len(self.calls),1)
        for run in (result,repeated):
            self.assertIn(run.status, ("captured", "already_captured"))
            self.assertEqual(run.estimated_dates, self.days)
            self.assertFalse(run.failed_dates)
            self.assertFalse(run.saved_dates or run.proof_dates)
            for day in self.days:
                self.assertEqual(run.dated_orders[day]["state"],"legacy")
                self.assertFalse(run.dated_orders[day]["buyout_complete"])
                self.assertEqual(run.dated_orders[day]["received_nm_ids"],[101])
                proof = sources.metric_fact({"refresh_diagnostics":{"mature_buyout_capture":run.public()}},
                    day,"SKU:101|buyoutPercent",0,source_key=deferred.BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
                    expected_nm_ids=[101])
                self.assertFalse(proof["response_complete"])
        for day in self.days:
            payload, at = self.rt.load_temporal_source_snapshot(
                source_key=deferred.BUYOUT_OBSERVATION_SOURCE_KEY,snapshot_date=day)
            self.assertEqual({r.metric:r.value for r in payload.items},{"orderCount":2,"buyoutPercent":0})
            self.assertEqual(payload.requested_nm_ids,[101])
            self.assertEqual(at,"2026-12-20T02:00:00Z")
            self.assertEqual(self.rt.load_temporal_source_snapshot(
                source_key=deferred.BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,snapshot_date=day),(None,None))
        self.assertEqual(self.read(),{})
        self.assertEqual(self.original(),before)
        self.assertEqual(digest,deferred.buyout_source_payload_digest(self.rt,date_from=self.days[0],date_to=DAY))

    def test_original_candidates_are_collected_even_if_no_longer_enabled(self):
        self.seed(self.days[0],{101:0})
        self.seed(DAY,{101:2},expected=[101,202])
        self.returned[DAY][202] = (1,.5)
        self.returned[DAY][303] = (1,.5)
        result = self.capture(ids=(303,),pinned={DAY:[303]})
        self.assertEqual(self.calls[0].nm_ids,[101,202,303])
        self.assertEqual(result.requested_dates,(DAY,))
        self.assertEqual(result.observed_dates,(DAY,))
        self.assertFalse(result.dated_orders[DAY]["buyout_complete"])
        self.assertEqual(result.dated_orders[DAY]["state"],"dated_roster_conflict")
        self.assertEqual(self.read(),{})
        self.assertEqual(self.capture(ids=(303,),pinned={DAY:[303]}).status,"partial")
        self.assertEqual(len(self.calls),1)

    def test_expired_day_cannot_be_written_if_midnight_passes_in_flight(self):
        for day in self.days:
            self.seed(day,{101:2})
        result = self.capture(at=lambda:"2026-12-20T19:01:00Z")
        self.assertEqual(result.saved_dates,(DAY,))
        self.assertEqual(result.failed_dates,(self.days[0],))
        self.assertFalse(result.dated_orders[self.days[0]]["buyout_complete"])
        self.assertEqual(set(self.read()[101]),{DAY})

    def test_changed_weight_is_not_proof_and_corrected_zero_is_idempotent(self):
        for day in self.days:
            self.seed(day,{101:2})
        before = self.original()
        self.returned[DAY][101] = (1,0)
        bad = self.capture()
        self.assertEqual(bad.status,"partial")
        self.assertEqual(bad.failed_dates,(DAY,))
        self.assertEqual(bad.saved_dates,(self.days[0],))
        self.assertFalse(bad.dated_orders[DAY]["buyout_complete"])
        self.assertEqual(bad.dated_orders[DAY]["weight_mismatch_nm_ids"],[101])
        self.assertNotIn(DAY,self.read()[101])
        self.assertEqual(self.capture().requested_dates,(DAY,))
        self.returned[DAY][101] = (2,0)
        good = self.capture()
        self.assertEqual(good.saved_dates,(DAY,))
        self.assertTrue(good.dated_orders[DAY]["buyout_complete"])
        self.assertEqual(self.capture().status,"already_captured")
        self.assertEqual(len(self.calls),3)
        metric = self.read()[101][DAY]
        self.assertEqual((metric.buyout_percent,metric.order_count),(0,2))
        self.assertEqual(self.original(),before)

    def test_stored_mismatch_is_rejected_even_with_matching_version_and_total(self):
        for day in self.days:
            self.seed(day,{101:2,102:3})
            self.returned[day] = {101:(2,0),102:(3,1)}
        self.assertEqual(self.capture().status,"captured")
        before = self.original()
        source = deferred.BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY
        data,at = self.rt.load_temporal_source_snapshot(source_key=source,snapshot_date=DAY)
        for item in data.items:
            if item.metric == "orderCount":
                item.value = 5 - item.value
        self.rt.save_temporal_source_snapshot(source_key=source,snapshot_date=DAY,captured_at=at,payload=data)
        self.assertNotIn(DAY,self.read()[101])
        self.assertNotEqual(deferred.resolve_buyout_percent_snapshot(runtime=self.rt,snapshot_date=DAY)[2],source)
        self.returned[DAY] = {101:(3,0),102:(2,1)}
        retry = self.capture()
        self.assertEqual(retry.requested_dates,(DAY,))
        self.assertEqual(retry.dated_orders[DAY]["weight_mismatch_nm_ids"],[101,102])
        self.assertNotIn(DAY,self.read()[101])
        self.assertEqual(self.original(),before)

    def test_late_extra_order_or_new_sku_cannot_supply_its_own_weight(self):
        for day in self.days:
            self.seed(day,{101:2,102:0})
        for nm in (102,999):
            self.returned[DAY] = {101:(2,0),nm:(1,.5)}
            result = self.capture()
            self.assertEqual(result.failed_dates,(DAY,))
            self.assertEqual(result.dated_orders[DAY]["weight_mismatch_nm_ids"],[nm])
            self.assertFalse(result.dated_orders[DAY]["buyout_complete"])
            self.assertNotIn(DAY,self.read()[101])

    def test_agreement_cutoff_late_weights_binding_and_strict_isolation(self):
        for day in self.days:
            self.seed(day, {101: 50, 102: 50})
        self.returned = {self.days[0]: {101: (44, 0), 102: (56, 1)},
                         DAY: {101: (45, 0), 102: (55, 1)}}
        before = self.original()
        result = self.capture()
        self.assertEqual(result.estimated_dates, (DAY,))
        self.assertEqual(result.failed_dates, (self.days[0],))
        self.assertEqual(self.read(), {})
        def read():
            return deferred.load_buyout_percent_snapshot_metrics(
                runtime=self.rt, snapshot_dates=self.days, require_mature_capture=True, include_estimates=True)
        rows = read()
        self.assertEqual(set(rows[101]), {DAY})
        self.assertEqual(rows[101][DAY].agreement, Decimal("0.95"))
        self.assertEqual(rows[101][DAY].buyout_percent, 0)
        self.assertEqual(rows[102][DAY].order_count, 55)
        self.assertEqual(self.original(), before)
        self.seed(DAY, {101: 49, 102: 51})
        self.assertEqual(read(), {})  # A changed early report invalidates the late binding.

    def test_retry_on_seventh_day_prefers_confirmation_and_retains_usable_estimates(self):
        self.seed(self.days[0], {101: 0})
        self.seed(DAY, {101: 100})
        self.returned[DAY][101] = (95, 1)
        self.assertEqual(self.capture().estimated_dates, (DAY,))
        self.assertFalse(self.capture().requested_dates)
        self.now += timedelta(days=1)
        tomorrow = "2026-12-15"
        self.seed(tomorrow, {101: 0})
        self.returned[DAY][101] = (90, 1)
        retry = self.capture()
        self.assertEqual(retry.requested_dates, (DAY,))
        self.assertEqual(retry.estimated_dates, (DAY,))
        self.assertEqual(retry.dated_orders[DAY]["estimated_agreement"], "0.95")
        self.returned[DAY][101] = (100, 1)
        self.assertEqual(self.capture().saved_dates, (DAY,))
        final = self.capture()
        self.assertFalse(final.estimated_dates)
        self.assertIn(DAY, final.proof_dates)
        self.assertTrue(final.dated_orders[DAY]["buyout_complete"])

    def test_estimate_rejects_wrong_date_duplicate_fraction_and_roster_conflict(self):
        self.seed(DAY, {101: 100})
        orders = deferred.original_order_scope(self.rt, DAY)
        at = "2026-12-20T02:00:00Z"
        items = [dict(date=DAY, nm_id=101, metric=k, value=v) for k, v in
                 (("orderCount", 99), ("buyoutPercent", 0.92))]
        report = dict(kind="success", observation_only=True, requested_nm_ids=[101],
                      order_scope_version=orders["version"], items=items)
        def accepted(**overrides):
            return deferred.estimate_pairs(DAY, orders, dict(report, **overrides), at, observation=True)
        self.assertTrue(accepted())
        self.assertFalse(accepted(items=items + items[:1]))
        self.assertFalse(accepted(items=[dict(items[0], value=99.5), items[1]]))
        self.assertFalse(accepted(items=[items[0], dict(items[1], date=self.days[0])]))
        self.assertFalse(accepted(roster_conflict=True))
        self.assertFalse(accepted(requested_nm_ids=[102]))
        self.assertFalse(accepted(items=[items[0]]))
        self.assertFalse(deferred.estimate_pairs(DAY, orders, report, "2026-12-19T18:59:59Z", observation=True))

    def test_v4_rollover_partial_to_full_then_independent_expenses(self):
        from apps.sheet_vitrina_v1_proxy_v4_smoke import (
            _install_historical_versions, _unit_margin_parameters, _ensure_finance_tables, _save_finance_week)
        from packages.application.calculation_parameters_v4 import ProxyV4ParametersBlock
        self.rt.load_current_state = lambda: NS(config_v2=[NS(nm_id=101, enabled=True)])
        first = replace(_unit_margin_parameters(), version_id="previous", revision=1,
                        effective_date="2026-12-12", tax_rate=Decimal("0.06"),
                        source_window_from="2026-11-30", source_window_to="2026-12-06",
                        source_week_ranges=(("2026-11-30", "2026-12-06"),))
        _install_historical_versions(self.rt.db_path, [first])
        block = ProxyV4ParametersBlock(runtime=self.rt, now_factory=lambda: self.now)
        def append(n):
            day = f"2026-12-{n:02d}"
            self.seed(day, {101: n + 1})
            rows = [dict(nm_id=101, date=day, metric=k, value=v)
                    for k, v in (("orderCount", n + 1), ("buyoutPercent", 0 if n == 7 else 1))]
            self.rt.save_temporal_source_snapshot(source_key=sources.FUNNEL, snapshot_date=day,
                captured_at="2026-12-19T02:00:00Z", payload=dict(kind="success", items=rows))
        def refresh(day):
            self.now = datetime.fromisoformat(day + "T06:00:00+05:00")
            return block.materialize_latest_confirmed_window(business_date=day)
        for n in range(7, 10):
            append(n)
        self.assertFalse(refresh("2026-12-19")["created"])
        append(10)
        self.assertFalse(refresh("2026-12-18")["created"])
        with patch.object(block, "now_factory", side_effect=[
                datetime.fromisoformat("2026-12-19T18:59:59Z"), datetime.fromisoformat("2026-12-19T19:00:00Z")]):
            self.assertFalse(block.materialize_latest_confirmed_window(business_date="2026-12-19")["created"])
        self.assertTrue(refresh("2026-12-19")["created"])
        current = block.parameters_for_date("2026-12-19")
        self.assertEqual(current.buyout_rate, Decimal(30)/38)
        self.assertEqual(current.buyout_order_count_weight, 38)
        self.assertEqual(current.finance_week, first.source_week_ranges[0])
        self.assertEqual(current.included_expense_rate, first.included_expense_rate)
        self.assertEqual(len(current.buyout_dates), 4)
        self.assertFalse(refresh("2026-12-19")["created"])
        for n in range(11, 14):
            append(n)
        self.assertTrue(refresh("2026-12-20")["created"])
        full = block.parameters_for_date("2026-12-20")
        self.assertEqual(len(full.buyout_dates), 7)
        self.assertEqual(full.buyout_rate, Decimal(69)/77)
        self.assertEqual(block.parameters_for_date("2026-12-19"), current)
        self.assertFalse(refresh("2026-12-20")["created"])
        _ensure_finance_tables(self.rt.db_path)
        _save_finance_week(self.rt.db_path, "2026-12-14", "2026-12-21T07:00:00Z")
        self.assertTrue(refresh("2026-12-21")["created"])
        fresh = block.parameters_for_date("2026-12-21")
        self.assertEqual(fresh.finance_week, ("2026-12-14", "2026-12-20"))
        self.assertEqual(fresh.buyout_rate, full.buyout_rate)
        self.assertEqual(fresh.tax_rate, first.tax_rate)
        self.assertNotEqual(fresh.included_expense_rate, first.included_expense_rate)
        self.assertFalse(refresh("2026-12-21")["created"])

    def test_mature_original_fallback_with_wrong_weight_cannot_close_the_week(self):
        self._wrong_weight_week(legacy=False)

    def test_legacy_known_weight_still_binding_for_new_week(self):
        self._wrong_weight_week(legacy=True)

    def _wrong_weight_week(self, *, legacy):
        monday = date.fromisoformat(DAY)
        for offset in range(7):
            day = (monday + timedelta(days=offset)).isoformat()
            self.seed(day,{101:2},legacy=legacy)
            items = [dict(date=day,nm_id=101,metric="orderCount",value=1 if day == DAY else 2),
                     dict(date=day,nm_id=101,metric="buyoutPercent",value=100 if legacy and day == DAY else 0)]
            self.rt.save_temporal_source_snapshot(source_key=sources.FUNNEL,snapshot_date=day,
                captured_at="2026-12-26T02:00:00Z",payload=dict(kind="success",items=items))
        before = self.original()
        result = deferred.build_three_closed_week_buyout_reference(runtime=self.rt,today=date(2026,12,27))
        self.assertEqual(result["weeks"][-1]["invalid_dates"],[DAY])
        self.assertEqual(result["weeks"][-1]["covered_day_count"],6)
        self.assertEqual(result["ready_week_count"],0)
        self.assertIsNone(result["weighted_average_pct"])
        self.assertEqual(self.read(),{})
        self.assertEqual(self.original(),before)


class DayTests(TestCase):
    def test_material_inputs_in_publication(self):
        from apps.ads_partial_publication_smoke import partial
        from apps.sheet_vitrina_v1_order_price_cutover_smoke import plan
        catalog = ad_catalog()
        requested = [101, 104]
        payload = asdict(partial(day=DAY, nms=requested))
        payload["diagnostics"]["source_observed_at"] = CLOSED
        payload["diagnostics"]["batches"][0]["source_observed_at"] = CLOSED
        ads = receipt("ads_compact", payload, requested)
        self.assertFalse(ads["response_complete"])
        bids = dict(requested_nm_ids=[101], response_complete=True, fresh=True,
                    source_observed_at=DAY+"T17:00:00+04:00", version="sample")
        initial = replace(plan([0, 0, 0]), metadata=dict(sku_catalog_scopes=catalog, day_sources_v1={
            DAY: dict(ads_compact=ads, ads_bids=bids, stocks=dict(requested_nm_ids=[NM]))}))
        evidence = sources.DatedEvidence(DAY, "v", campaign_roster=dict(date=DAY, version="catalog", complete=True,
            members={"5": [101], "6": [104]}),
            campaign_activity={"6": dict(date=DAY, version="events", active=False, charges=0)},
            campaign_changes={101: EVENING})
        key = (1, NM, 3, "m")
        evidence.absences[key] = dict(identity=key, version="w", basis="withdrawn", continuous_mapping=True,
            contradiction=False, observed_at=DAY+"T15:00:00+04:00", checked_through=EVENING)
        wh = dict(seller_warehouse_id=1, mapping_id="m", facility_id="f", source_digest="d")
        generation = dict(complete=True, warehouse_scope=dict(complete=True, warehouse_count=1),
            catalog_scope=requested_sizes(3),
            generation_id="g", generation_digest="complete", warehouses=[wh])
        row = dict(seller_warehouse_id=1, nm_id=NM, chrt_id=3, amount=0, provenance="omitted_requested_zero")
        run = dict(registry_run_id="g", run_id="r", snapshot_at=EVENING, complete=True, **wh)
        runs = [(run, [row])]
        def harvest(*args, verified_runs, **kw):
            verified_runs.extend(runs)
            return {}
        def bind(old, proof):
            return sources.bind_material_inputs(old, conn, now=datetime.fromisoformat(CLOSED), book={},
                business_day=DAY, evidence_reader=lambda conn, day: proof)
        def facts(plan):
            return plan.metadata["day_sources_v1"][DAY]
        def pair(plan):
            return facts(plan)["official_fbs_stock_snapshot_v1"]["facilities"]["f"]["pairs"][str(NM)]["3"]
        with (closing(sqlite3.connect(":memory:")) as conn,
              patch.object(stocks, "read_official_wb_day_observations", return_value={}),
              patch.object(stocks, "dated_stock_observations", side_effect=harvest),
              patch.object(stocks, "_complete_source_generation", return_value=generation)):
            verified = bind(initial, evidence)
            self.assertTrue(facts(verified)["ads_compact"]["response_complete"])
            proof = facts(verified)["ads_compact"]
            self.assertEqual(proof["scope_version"], "scope-14")
            self.assertEqual(proof["campaign_activity_versions"], {"6": "events"})
            self.assertEqual(proof["observation_version"], ads["observation_version"])
            self.assertEqual(proof["transport_version"], ads["version"])
            self.assertEqual(proof["source_observed_at"], CLOSED)
            revised = deepcopy(verified)
            updated = revised.metadata["sku_catalog_scopes"]["day_scopes"][DAY]
            updated["assortment_state"]["104"] = "pending"
            updated["scope_version"] = "scope-changed"
            rejected = facts(bind(revised, evidence))["ads_compact"]
            self.assertFalse(rejected["response_complete"])
            self.assertNotEqual(proof["version"], rejected["version"])
            self.assertEqual(pair(verified)["origin"], "verified_absence")
            self.assertEqual(facts(verified)["ads_bids"]["stale_nm_ids"], [101])
            self.assertEqual(facts(verified), facts(bind(verified, evidence)))
            lost = bind(verified, None)
            self.assertFalse(facts(lost)["ads_compact"]["response_complete"])
            self.assertEqual(pair(lost)["origin"], "unknown")
            self.assertEqual(facts(lost)["ads_bids"]["stale_nm_ids"], [101])
            self.assertEqual(facts(verified)["ads_bids"]["version"], facts(lost)["ads_bids"]["version"])
            evidence.campaign_activity["6"]["charges"] = .01
            self.assertFalse(facts(bind(verified, evidence))["ads_compact"]["response_complete"])
            runs.append((dict(run, snapshot_at=DAY+"T18:00:00+04:00"),
                         [dict(row, amount=1, provenance="explicit_wb_row")]))
            self.assertEqual(pair(bind(verified, evidence))["origin"], "unknown")
            published = sources.metric_fact(verified.metadata, DAY, f"SKU:{NM}|stock_total", 0,
                                             source_key="stocks", expected_nm_ids=[NM])
            self.assertIsNone(published["value"])
            self.assertEqual(published["published_value"], 0)

    def test_partial_ready_uses_only_applied_versions(self):
        from apps.sheet_vitrina_v1_order_price_cutover_smoke import plan
        from packages.application.registry_upload_http_entrypoint import (
            _merge_source_group_ready_snapshot, WEB_VITRINA_SOURCE_METRIC_KEYS)
        def sample(api_opens, bot_opens, views, orders, key, kind="success"):
            p = plan([0, 0, 0], source=key, kind=kind)
            data = api()
            data["items"][0]["value"] = orders
            data["items"][2]["value"] = api_opens
            bot = dict(date=DAY, source_fetched_at=CLOSED,
                       items=[dict(nm_id=NM, open_card_count=bot_opens, view_count=views)])
            metadata = {"day_sources_v1": {DAY: {sources.FUNNEL: receipt(sources.FUNNEL, data),
                        sources.IMPRESSIONS: receipt(sources.IMPRESSIONS, bot)}}}
            rows = [[k, f"SKU:{NM}|"+k, v] for k, v in (("open_card_count", api_opens),
                    ("view_count", views), ("ctr", .12), ("orderCount", orders))]
            status = list(p.sheets[1].rows[0])
            status[0] = key + "[" + DAY + "]"
            status[3:7] = [DAY]*4
            return replace(p, date_columns=[DAY], metadata=metadata, temporal_slots=[
                type(p.temporal_slots[0])(DAY, DAY, DAY)], sheets=[
                replace(p.sheets[0], header=["label", "key", DAY], rows=rows, column_count=3, row_count=len(rows)),
                replace(p.sheets[1], rows=[status], row_count=1)])
        def merge(before, after, key):
            return _merge_source_group_ready_snapshot(previous_plan=before, partial_plan=after,
                source_group_id="wb_api" if key == sources.FUNNEL else "seller_portal_bot",
                source_keys=[key], metric_keys=WEB_VITRINA_SOURCE_METRIC_KEYS[key], refreshed_at=CLOSED,
                previous_refreshed_at=EVENING, selected_as_of_date=DAY, business_date="2026-12-15")[0]
        def pair(p):
            return p.metadata["server_cell_presentation"][f"SKU:{NM}|open_card_count"][DAY]["funnel_pair"]
        original = sample(12, 12, 100, 2, sources.FUNNEL)
        changed = merge(original, sample(16, 14, 200, 3, sources.IMPRESSIONS), sources.IMPRESSIONS)
        self.assertEqual([r[2] for r in changed.sheets[0].rows], [12, 200, "", 2])
        self.assertEqual(changed.metadata["day_sources_v1"][DAY][sources.FUNNEL]["sku_values"]["orderCount"][str(NM)], 2)
        self.assertFalse(pair(changed)["comparable"])
        recovered = merge(changed, sample(14, 99, 10, 3, sources.FUNNEL), sources.FUNNEL)
        self.assertTrue(pair(recovered)["comparable"])
        self.assertEqual([r[2] for r in recovered.sheets[0].rows], [14, 200, .07, 3])
        failed = merge(recovered, sample(18, 18, 1, 4, sources.IMPRESSIONS, "error"), sources.IMPRESSIONS)
        self.assertEqual(pair(failed), pair(recovered))
        self.assertEqual(failed.sheets[0].rows, recovered.sheets[0].rows)

    def test_preview_and_missing_new_card(self):
        bot = dict(date=DAY, source_fetched_at=EVENING, items=[dict(nm_id=NM, open_card_count=12, view_count=100)])
        lookup = NS(day_sources={key: sources.source_receipt(key, DAY, [NM], NS(kind="success"), payload, current=True)
                    for key, payload in [(sources.FUNNEL, api(at=EVENING)), (sources.IMPRESSIONS, bot)]},
                    history_lookup={NM: {"openCount": 12}}, seller_funnel_lookup={NM: NS(**bot["items"][0])})
        proof = sources.funnel_pair(lookup, NM)
        self.assertFalse(proof["comparable"])
        self.assertTrue(proof["display"])
        self.assertEqual(proof["api_opens"] / proof["views"], .12)
        ids = list(range(1, 12))
        data = api(ids=ids)
        for item in data["items"]:
            if item["metric"] == "orderCount":
                item["value"] = 52 if item["nm_id"] == 1 else 10
        self.assertEqual(sum(receipt(sources.FUNNEL, data, ids)["sku_values"]["orderCount"].values()), 152)
        data["items"] = data["items"][:-3]
        data["count"] -= 3
        missing = receipt(sources.FUNNEL, data, ids)
        self.assertEqual(sum(missing["sku_values"]["orderCount"].values()), 142)
        self.assertEqual(missing["missing_nm_ids"], [11])

    def test_separate_clocks_and_12_opens(self):
        bot = dict(date=DAY, source_fetched_at=CLOSED, items=[dict(nm_id=NM, open_card_count=12, view_count=0)])
        lookup = NS(day_sources={sources.FUNNEL: receipt(sources.FUNNEL, api()),
                                 sources.IMPRESSIONS: receipt(sources.IMPRESSIONS, bot)},
                    history_lookup={NM: {"openCount": 12}},
                    seller_funnel_lookup={NM: NS(**bot["items"][0])})
        pair = sources.funnel_pair(lookup, NM)
        self.assertTrue(pair["comparable"])
        self.assertEqual((pair["reason"], pair["api_opens"], pair["views"]), ("opens_without_impressions", 12, 0))
        lookup.day_sources[sources.IMPRESSIONS]["fresh"] = False
        self.assertEqual(sources.funnel_pair(lookup, NM)["reason"], "unverified_report")
        lookup.day_sources[sources.IMPRESSIONS]["fresh"] = True
        lookup.seller_funnel_lookup[NM].open_card_count = 10
        self.assertFalse(sources.funnel_pair(lookup, NM)["comparable"])
        lookup.seller_funnel_lookup[NM].view_count = None
        self.assertEqual(sources.funnel_pair(lookup, NM)["reason"], "missing_input")
        self.assertFalse(receipt(sources.FUNNEL, api(at="2026-12-15T04:59:59+04:00"))["fresh"])
        self.assertFalse(receipt(sources.FUNNEL, api(), (NM, NM+1))["response_complete"])
        bad = api()
        bad["items"][0]["date"] = "2026-12-13"
        self.assertFalse(receipt(sources.FUNNEL, bad)["response_complete"])
        self.assertFalse(receipt(sources.FUNNEL, dict(api(), items=[{}]))["response_complete"])

    def test_weighted_search_and_ratios(self):
        lookup = SlotLookups(**{f.name: {} for f in fields(SlotLookups)
                               if f.default is MISSING and f.default_factory is MISSING})
        lookup.column_date, lookup.day_sources = DAY, {}
        lookup.history_lookup = {1: dict(openCount=100, cartCount=1, orderCount=0),
                                 2: dict(openCount=20979, cartCount=3669, orderCount=2445)}
        lookup.web_lookup = {1: NS(position_avg=0), 2: NS(position_avg=11, views_current=0)}
        lookup.ads_compact_lookup = {1: NS(ads_sum=100, ads_clicks=0), 2: NS(ads_sum=114284.41, ads_clicks=5225)}
        lookup.sf_period_lookup = {1: NS(feedback_rating=4.7)}
        lookup.day_sources["card_rating"] = {"seller_rating": 4.8, "seller_rating_reason": ""}
        raw = ["open_card_count", "cartCount", "orderCount", "position_avg", "ads_sum", "ads_clicks", "card_rating"]
        keys = [(k, "SKU", k) for k in raw] + [(k, "TOTAL", k[4:]) for k in
                [*sources.RATIOS, "avg_position_avg", "avg_card_rating"]]
        evaluator = metrics_for(lookup, keys, [ConfigV2Item(n, True, str(n), "g", n) for n in (1, 2)])
        for key, expected in (("avg_addToCartConversion", 3670/21079), ("avg_cartToOrderConversion", 2445/3670),
                              ("avg_ads_cpc", 114384.41/5225), ("avg_position_avg", 11), ("avg_card_rating", 4.8)):
            self.assertAlmostEqual(evaluator.resolve_total(key, DAY), expected)
        self.assertEqual(evaluator.resolve_sku("card_rating", 1, DAY), 4.7)
        value, proof = position_for_day(DAY, [1, 2], lambda n, k: (evaluator.resolve_sku(k, n, DAY), {}))
        self.assertEqual((value, proof["missing_sku_count"]), (11, 0))
        self.assertIsNone(seller_rating([4.8, 4.9])[0])
        self.assertEqual(seller_rating([4.8, 4.8]), (4.8, ""))
        self.assertEqual(rating_from_stars([0, 0, 0, 1, 3]), 4.75)

    def test_campaign_roster_and_independent_charges(self):
        batch = dict(source_date=DAY, digest="batch", expected_campaign_ids=[5, 6],
                     returned_campaign_ids=[5], status="returned")
        stats = dict(batch, batch_count=1, batches=[batch], observed_campaign_ids=[5])
        def qualify(ids, *, attempt=stats, catalog=None, roster=None, fact=None, date=DAY, version="v"):
            r = dict(version="v", valid_response=True, attempt=attempt)
            evidence = sources.DatedEvidence(date, version, campaign_roster={
                "date": DAY, "version": "dated", "complete": True, "members": {"5": [101], "6": ids},
                **(roster or {})}, campaign_activity={"6": {
                    "date": DAY, "version": "list", "charges": 0, "active": False, **(fact or {})}})
            sources._qualify_ads(r, ad_catalog() if catalog is None else catalog, DAY, evidence)
            return r["response_complete"]

        for nm in (101, 102, 103, 104):
            with self.subTest(nm=nm):
                self.assertEqual(qualify([nm]), nm == 104)
        self.assertFalse(qualify([104, 102]))
        for ids in ([], [104, 104], [104, 103], [104, 101], [104.0]):
            self.assertFalse(qualify(ids))
        catalog = ad_catalog()
        scope = catalog["day_scopes"][DAY]
        self.assertFalse(qualify([104], catalog=dict(catalog, day_scopes={})))
        self.assertFalse(qualify([104], catalog=dict(catalog, error="unknown")))
        for change in (dict(business_date="2026-12-15"), dict(scope_version=None),
                       dict(assortment_state={"104": "unknown"}), dict(assortment_state={}),
                       dict(unmapped_nm_ids=[104]), dict(unknown_assortment_nm_ids=[104]),
                       dict(candidate_nm_ids=[101, 102]), dict(pending_nm_ids=[104])):
            self.assertFalse(qualify([104], catalog=dict(catalog, day_scopes={DAY: dict(scope, **change)})))
        scope["candidate_nm_ids"].append(105)
        scope["assortment_state"]["105"] = "excluded"
        catalog["fact_nm_ids"].append(105)
        self.assertTrue(qualify([104, 105], catalog=catalog))
        for change in (dict(charges=.01), dict(charges=False), dict(charges=None), dict(active=True),
                       dict(active=None), dict(date="2026-12-15"), dict(version=""),
                       dict(campaign_roster_version="older"), dict(scope_version="scope-15")):
            self.assertFalse(qualify([104], fact=change))
        for change in (dict(date="2026-12-15"), dict(version=None), dict(complete=False),
                       dict(members={"6": [104]}), dict(members={"5": [], "6": [104]}),
                       dict(catalog_version="different"), dict(scope_version="different")):
            self.assertFalse(qualify([104], roster=change))
        self.assertTrue(qualify([104], fact=dict(campaign_roster_version="dated"),
                                roster=dict(scope_version="scope-14", catalog_version="catalog-rev")))
        self.assertFalse(qualify([104], date="2026-12-15"))
        self.assertFalse(qualify([104], version=""))
        for change in (dict(batches=[]), dict(batch_count=2), dict(batches=[dict(batch, status="error")]),
                       dict(batches=[dict(batch, expected_campaign_ids=[5])]), dict(not_attempted_campaign_ids=[6]),
                       dict(duplicate_campaign_ids=[5]), dict(returned_campaign_ids=None),
                       dict(response_error_campaign_ids=[6]), dict(campaign_roster_version="different"),
                       dict(observed_campaign_ids=[5, 6]), dict(dated_roster={"campaign_ids": [5]})):
            self.assertFalse(qualify([104], attempt=dict(stats, **change)))

    def test_campaign_omission_needs_complete_batches(self):
        def batch(campaign, returned):
            return dict(source_date=DAY, digest="digest", expected_campaign_ids=[campaign],
                        returned_campaign_ids=returned, status="returned", response_kind="array")
        full, empty = batch(5, [5]), batch(6, [])
        stats = dict(source_date=DAY, expected_campaign_ids=[5, 6], returned_campaign_ids=[5],
            observed_campaign_ids=[5], batch_count=2, batches=[full, empty])
        roster = dict(date=DAY, version="dated", complete=True, members={"5": [101], "6": [104]})
        evidence = sources.DatedEvidence(DAY, "v", campaign_roster=roster,
            campaign_activity={"6": dict(date=DAY, version="events", active=False, charges=0)})
        def complete(attempt, proof=evidence):
            r = dict(version="original", valid_response=True, attempt=attempt)
            sources._qualify_ads(r, ad_catalog(), DAY, proof)
            return r["response_complete"]
        self.assertTrue(complete(stats))
        for second in (dict(empty, response_kind="null"), dict(empty, response_kind="object"),
                       dict(empty, status="error"), dict(empty, digest=None), dict(empty, missing_campaign_ids=[])):
            self.assertFalse(complete(dict(stats, batches=[full, second])))
        for change in (dict(batches=[full]), dict(attempted_campaign_ids=[5]),
                       dict(no_statistics_campaign_ids=[5]), dict(missing_from_received_batches_campaign_ids=[]),
                       dict(unresolved_campaign_ids=[]), dict(missing_campaign_ids=[5])):
            self.assertFalse(complete(dict(stats, **change)))
        returned = dict(stats, returned_campaign_ids=[5, 6], batches=[full, batch(6, [6])],
                        no_statistics_campaign_ids=[6], unresolved_campaign_ids=[6])
        self.assertTrue(complete(returned))
        self.assertFalse(complete(returned, sources.DatedEvidence(DAY, "")))
        self.assertFalse(complete(dict(returned, observed_campaign_ids=[5, 6])))
        binding = dict(state="caller_qualified_dated_roster", campaign_ids=[5, 6], snapshot_date=DAY,
                       account_ref="account", evidence_ref="roster", evidence_digest="sha256:" + "a" * 64)
        self.assertFalse(complete(dict(stats, dated_roster=binding), sources.DatedEvidence(DAY, "")))
        observed = dict(stats, batches=[full, batch(6, [6])], observed_campaign_ids=[5, 6],
                        returned_campaign_ids=[5, 6], dated_roster=binding)
        self.assertTrue(complete(observed, sources.DatedEvidence(DAY, "")))

    def test_campaign_transport_cannot_grant_exclusion(self):
        from apps.ads_partial_publication_smoke import partial
        data = asdict(partial(day=DAY))
        roster = dict(date=DAY, version="r", complete=True, members={"5": [101], "6": [102]})
        activity = {"6": dict(date=DAY, version="events", active=False, charges=0)}
        data["diagnostics"].update(campaign_activity=activity, campaign_roster=roster, outside_nm_ids=[102],
                                   source_observed_at=CLOSED, scope_version="scope-14")
        r = receipt("ads_compact", data, (101, 102))
        self.assertFalse(r["response_complete"])
        self.assertEqual(r["omitted_campaign_ids"], [6])
        self.assertNotIn("outside_nm_ids", r["attempt"])
        proof = sources.DatedEvidence(DAY, "v", campaign_roster=roster, campaign_activity=activity)
        sources._qualify_ads(r, ad_catalog(), DAY, proof)
        self.assertFalse(r["response_complete"])
        r.update(response_complete=True)
        sources._qualify_ads(r, ad_catalog(), DAY, sources.DatedEvidence(DAY, ""))
        self.assertFalse(r["response_complete"])
        data["diagnostics"]["batches"] = []
        roster["members"]["6"] = [104]
        damaged = receipt("ads_compact", data, (101, 102))
        sources._qualify_ads(damaged, ad_catalog(), DAY, proof)
        self.assertFalse(damaged["response_complete"])

    def test_partial_campaign_sku_coverage_and_empty_statistics(self):
        from apps.ads_partial_publication_smoke import partial, campaign
        catalog = ad_catalog()
        ids = [101, 104]
        roster = dict(date=DAY, version="r", complete=True, members={"5": [101], "6": [104]})
        evidence = sources.DatedEvidence(DAY, "v", campaign_roster=roster,
            campaign_activity={"6": dict(date=DAY, version="a", active=False, charges=0)})

        def verified(payload, requested=ids):
            proof = receipt("ads_compact", payload, requested)
            sources._qualify_ads(proof, catalog, DAY, evidence)
            return proof["response_complete"]

        data = asdict(partial(day=DAY, nms=ids))
        self.assertTrue(verified(data))
        extra = catalog["fact_nm_ids"]
        self.assertFalse(verified(asdict(partial(day=DAY, nms=extra)), extra))
        for change in (dict(items=[], count=0), dict(covered_count=2), dict(requested_count=3),
                       dict(missing_nm_ids=[]), dict(count=0), dict(covered_count=True)):
            self.assertFalse(verified(dict(data, **change)))
        self.assertFalse(verified(data, ids + [105]))
        self.assertFalse(verified(data, [101, 102, 104, 105]))
        for change in (dict(missing_nm_ids=[]), dict(zero_fill_applied=True), dict(observed_campaign_ids=[])):
            self.assertFalse(verified(dict(data, diagnostics=dict(data["diagnostics"], **change))))
        empty = dict(campaign(day=DAY, zero=True), advertId=6, days=[])
        data = asdict(partial([[campaign(day=DAY), empty]], day=DAY, nms=ids))
        self.assertTrue(verified(data))
        roster["members"]["6"] = [102]
        self.assertFalse(verified(data))
        data["diagnostics"].update(observed_campaign_ids=[5, 6], dated_roster=dict(
            state="caller_qualified_dated_roster", account_ref="test", snapshot_date=DAY, evidence_ref="x",
            evidence_digest="sha256:"+"a"*64, campaign_ids=[5, 6]))
        self.assertFalse(receipt("ads_compact", data, ids)["response_complete"])
        self.assertFalse(verified(data))

    def test_real_ads_adapter_distinguishes_lost_batch_and_mixed_clocks(self):
        from apps.ads_partial_publication_smoke import campaign
        from packages.adapters import ads_compact_block as adapter
        from packages.application.ads_compact_block import AdsCompactBlock
        from packages.contracts.ads_compact_block import AdsCompactRequest
        catalog = ad_catalog()
        ids = [101, 104]
        proof = sources.DatedEvidence(DAY, "v", campaign_roster=dict(date=DAY, version="roster",
            complete=True, members={"5": [101], "6": [104]}),
            campaign_activity={"6": dict(date=DAY, version="events", active=False, charges=0)})
        before = "2026-12-15T04:59:59+04:00"
        for last, first_at, complete, fresh in (([], CLOSED, True, True), (None, CLOSED, False, True),
                                                ([], before, True, False)):
            source = adapter.HttpBackedAdsCompactSource(complete_catalog=True, partial_from_date=DAY,
                                                       max_ids_per_request=1, batch_sleep_seconds=0)
            responses = [{"all": 2, "adverts": [{"status": 9, "count": 2,
                          "advert_list": [{"advertId": 5}, {"advertId": 6}]}]}, [campaign(day=DAY)], last]
            source._get_json = lambda **kwargs: responses.pop(0)
            with (patch.object(adapter, "load_runtime_config", return_value=NS(
                      base_url="fixture", token="fixture", timeout_seconds=1)),
                  patch.object(adapter, "observed_now", side_effect=lambda: first_at if responses else CLOSED)):
                result = AdsCompactBlock(source).execute(AdsCompactRequest("ads_compact", DAY, ids)).result
            r = receipt("ads_compact", asdict(result), ids)
            sources._qualify_ads(r, catalog, DAY, proof)
            self.assertEqual(r["response_complete"], complete)
            self.assertEqual(r["fresh"], fresh)
            self.assertEqual(r["source_observed_at"], CLOSED)
            self.assertEqual(r["attempt"]["batches"][0]["source_observed_at"], first_at)
            fact = sources.metric_fact({"day_sources_v1": {DAY: {"ads_compact": dict(r, fresh=True)}}},
                DAY, "SKU:101|ads_views", r["sku_values"]["ads_views"]["101"],
                source_key="ads_compact", expected_nm_ids=ids)
            self.assertEqual((fact["fresh"], fact["response_complete"]), (fresh, complete))

    def test_actual_source_and_fresh_producer(self):
        from apps.ads_partial_publication_smoke import partial
        expected = "sha256:b898675220abd06a57ef307189611ef49cdc30bba5cbed3a99ff59dbef61b917"
        def project(key, source, metric, nm, value):
            metadata = {"day_sources_v1": {DAY: {key: source}}}
            return sources.metric_fact(metadata, DAY, f"SKU:{nm}|{metric}", value,
                                       source_key=key, expected_nm_ids=[nm])
        r = receipt(sources.FUNNEL, api())
        actual = project(sources.FUNNEL, r, "orderCount", NM, 2)
        self.assertEqual(actual, dict(metric_key="orderCount", source_key=sources.FUNNEL, scope_key=f"SKU:{NM}",
            nm_id=NM, column_date=DAY, source_as_of_date=DAY, source_observed_at=CLOSED, expected_nm_ids=[NM],
            requested_nm_ids=[NM], received_nm_ids=[NM], response_complete=True, fresh=True, version=expected,
            value=2, origin="value", source_value=2, evidence={}, reason=None))
        ad = asdict(partial(day=DAY))
        for at, fresh in (("02:00:00", False), ("04:59:59", False), ("05:00:00", True)):
            observed = "2026-12-15T" + at + "+04:00"
            ad["diagnostics"]["source_observed_at"] = observed
            ad["diagnostics"]["batches"][0]["source_observed_at"] = observed
            for key, metric, nm, payload, ids in (
                (sources.FUNNEL, "orderCount", NM, api(at=observed), [NM]),
                (sources.SEARCH, "views_current", NM, dict(date=DAY, source_fetched_at=observed,
                    items=[dict(nm_id=NM, views_current=2)]), [NM]),
                (sources.IMPRESSIONS, "view_count", NM, dict(date=DAY, source_fetched_at=observed,
                    items=[dict(nm_id=NM, view_count=2)]), [NM]),
                ("ads_compact", "ads_views", 101, ad, [101, 102])):
                proof = receipt(key, payload, ids)
                with self.subTest(key=key, at=at):
                    self.assertEqual(proof["fresh"], fresh)
                    value = proof["sku_values"][metric][str(nm)]
                    fact = project(key, proof, metric, nm, value)
                    self.assertEqual((fact["fresh"], fact["source_observed_at"], fact["source_as_of_date"]),
                                     (fresh, observed, DAY))
                    self.assertEqual(fact["source_value"], value)
                    self.assertEqual(fact["version"], proof["version"])
                    self.assertEqual(fact["response_complete"], proof["response_complete"])
                    self.assertEqual(project(key, dict(proof, fresh=True), metric, nm, value)["fresh"], fresh)

    def test_bid_before_evening_and_change(self):
        early = DAY + "T16:30:00+04:00"
        data = transform_legacy_payload(dict(snapshot_date=DAY, data=dict(rows=[]), observation=dict(
            campaign_roster_complete=True, active_search_nm_ids=[], search_pairs=[],
            source_observed_at=early, requested_nm_ids=[NM]))).result
        self.assertTrue(_is_valid_temporal_candidate(source_key="ads_bids", status=NS(kind="success", requested_count=1),
                        payload=data, column_date=DAY, temporal_slot=TEMPORAL_SLOT_TODAY_CURRENT))
        proof = receipt("ads_bids", asdict(data))
        self.assertTrue(sources.bid_current(proof, None))
        self.assertFalse(sources.bid_current(proof, EVENING))
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("create table sheet_vitrina_v1_sku_action_events(nm_id,confirmed_at,commit_status,readback_status,parameter)")
            conn.execute("insert into sheet_vitrina_v1_sku_action_events values(?,?,'confirmed','matching','bid')", (NM, EVENING))
            sources._bid_changes(conn, DAY, proof)
        self.assertEqual(proof["stale_nm_ids"], [NM])

    def test_independent_prices(self):
        item = dict(nm_id=NM, price_measured_at=EVENING, buyer_wallet_price_rub=360, buyer_nonwallet_price_rub=370,
                    discount_measured_at=DAY+"T09:00:00+04:00", discount_nonwallet_price_rub=400,
                    discount_seller_measured_at=DAY+"T09:05:00+04:00", discount_seller_discounted_price_rub=500,
                    effective_nonwallet_discount=.2, price_observation_reference="one", discount_observation_reference="two",
                    auth_run_reference="current", profile_reference="current")
        self.assertEqual(len(sources.buyer_times(item, DAY)), 2)
        item["discount_seller_measured_at"] = DAY+"T09:05:00.270+04:00"
        self.assertEqual(list(sources.buyer_times(item, DAY)), ["buyer_wallet_price_rub"])
        item["price_measured_at"] = CLOSED
        self.assertEqual(sources.buyer_times(item, DAY), {})
        proof = receipt("prices_snapshot", dict(snapshot_date=DAY, items=[dict(nm_id=NM, price_seller_discounted=500)],
                        diagnostics=dict(requested_nm_ids=[NM], source_observed_at=EVENING, batch_count=1)))
        fact = sources.metric_fact({"day_sources_v1": {DAY: {"prices_snapshot": proof}}}, DAY,
                                   f"SKU:{NM}|price_seller_discounted", "", source_key="prices_snapshot", expected_nm_ids=[NM])
        self.assertEqual((fact["origin"], fact["source_value"], fact["value"]), ("missing", 500, None))

    def test_promo(self):
        rows = {n: {promo.PRICE: 487 if n < 65 else 489 if n == 65 else 0,
                    "promo_candidate_count": int(n <= 65)} for n in range(1, 98)}
        value, basis = promo.aggregate(promo.AVERAGE, [*rows, 1], rows)
        self.assertAlmostEqual(value, 31657/65)
        self.assertEqual(len(basis["eligible_nm_ids"]), 65)

    def test_buyout_97_requested_94_rows_66_positive(self):
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        ids, present, ordered = list(range(1, 98)), list(range(1, 95)), list(range(1, 67))
        data = api(ids=present)
        data["diagnostics"]["requested_nm_ids"] = ids
        for item in data["items"]:
            if item["nm_id"] > 66:
                item["value"] = 0
        def reader(conn, *, day):
            return sources.DatedEvidence(day, "v", order_scope=dict(date=day, complete=True, version="e",
                expected_nm_ids=ids, no_order_nm_ids=ids[94:] if day == DAY else ids))
        with TemporaryDirectory() as tmp:
            runtime = RegistryUploadDbBackedRuntime(Path(tmp))
            runtime.save_temporal_source_slot_snapshot(source_key=sources.FUNNEL, snapshot_date=DAY,
                snapshot_role="accepted_closed_day_snapshot", captured_at="2026-12-15T01:00:00Z", payload=data)
            self.assertFalse(deferred.original_order_scope(runtime, DAY)["complete"])
            runtime.day_source_reader = reader
            self.assertTrue(deferred.original_order_scope(runtime, DAY)["complete"])
            self.assertEqual(deferred.original_order_scope(runtime, DAY)["ordered_nm_ids"], ordered)
            returned = ordered[:-1]
            def execute(request):
                self.assertIn(66, request.nm_ids)
                items = [dict(date=DAY, nm_id=n, metric=k, value=v) for n in returned
                         for k, v in (("orderCount", 2), ("buyoutPercent", 0))]
                return NS(result=NS(kind="success", items=items))
            def run():
                return deferred.capture_mature_buyout_percent_snapshots(runtime=runtime,
                    enabled_nm_ids=[1], now=datetime.fromisoformat("2026-12-20T06:00:00+04:00"),
                    sales_funnel_history_block=NS(execute=execute), independent_orders=True)
            first = run()
            self.assertEqual(first.dated_orders[DAY]["missing_buyout_nm_ids"], [66])
            self.assertEqual(first.estimated_dates, (DAY,))
            self.assertNotIn(DAY, first.failed_dates)
            returned.append(66)
            second = run()
            self.assertEqual(second.saved_dates, (DAY,))
            third = run()
            self.assertEqual(third.requested_dates, ())
            self.assertEqual(second.dated_orders[DAY], third.dated_orders[DAY])
            proof = sources.metric_fact({"refresh_diagnostics": {"mature_buyout_capture": third.public()}},
                DAY, "SKU:66|buyoutPercent", 0, source_key=deferred.BUYOUT_CONFIRMATION_OVERLAY_SOURCE_KEY,
                expected_nm_ids=ordered)
            self.assertTrue(proof["response_complete"])
            self.assertEqual(proof["origin"], "zero")
            def read():
                return deferred.load_buyout_percent_snapshot_metrics(runtime=runtime, snapshot_dates=[DAY],
                                                                      nm_ids=[1], require_mature_capture=True)
            runtime.load_current_state = lambda: NS(config_v2=[NS(nm_id=1, enabled=True)])
            self.assertEqual(set(read()), set(ordered))
            digest = deferred.buyout_source_payload_digest(runtime, date_from=DAY, date_to=DAY)
            with closing(sqlite3.connect(runtime.db_path)) as conn, conn:
                conn.execute("DELETE FROM temporal_source_slot_snapshots WHERE snapshot_date=?", (DAY,))
            runtime.day_source_reader = None
            self.assertEqual(read(), {})
            self.assertNotEqual(digest, deferred.buyout_source_payload_digest(runtime, date_from=DAY, date_to=DAY))
            self.assertEqual(deferred.original_order_scope(runtime, DAY)["state"], "lost_original")

    def test_deferred_original_orders_survive_membership_change(self):
        ids = (1, 2, 3)
        with TemporaryDirectory() as tmp:
            runtime = NS(db_path=Path(tmp)/"isolated.db")
            with closing(sqlite3.connect(runtime.db_path)) as conn, conn:
                conn.execute("CREATE TABLE temporal_source_slot_snapshots(source_key,snapshot_date,snapshot_role,captured_at,payload_json)")
                original = api(ids=ids)
                for row in original["items"]:
                    if row["metric"] == "orderCount":
                        row["value"] = row["nm_id"]
                conn.execute("INSERT INTO temporal_source_slot_snapshots VALUES (?,?,?,?,?)",
                             (sources.FUNNEL, DAY, "accepted_closed_day_snapshot", CLOSED, json.dumps(original)))
            scope = deferred.original_order_scope(runtime, DAY)
            self.assertTrue(scope["complete"])
            self.assertEqual(scope["ordered_nm_ids"], list(ids))
            def overlay(included):
                return dict(kind="success", items=[dict(date=DAY, nm_id=n, metric=k, value=v)
                     for n in included for k, v in (("orderCount", n), ("buyoutPercent", 0 if n == 1 else .5))])
            for included in ((1, 2), (1, 3), ()):
                self.assertFalse(deferred.buyout_snapshot_has_enabled_sku_coverage(
                    overlay(included), snapshot_date=DAY, enabled_nm_ids=set(ids), require_positive_orders=True))
            runtime.load_temporal_source_snapshot = lambda **kw: (overlay(ids), "2026-12-20T08:00:00+04:00")
            selected = deferred.load_buyout_percent_snapshot_metrics(runtime=runtime, snapshot_dates=[DAY],
                                                                    nm_ids=[1], require_mature_capture=True)
            self.assertEqual(set(selected), set(ids))
            self.assertEqual(selected[1][DAY].buyout_percent, Decimal(0))
            weighted = deferred.aggregate_buyout_percent((v[DAY].buyout_percent, v[DAY].order_count) for v in selected.values())
            self.assertEqual(weighted.value, Decimal("2.5") / 6)
            self.assertFalse(deferred.buyout_snapshot_is_mature(snapshot_date=DAY, today=datetime.fromisoformat("2026-12-19").date()))

    def test_inventory_and_absence_are_different(self):
        row = dict(seller_warehouse_id=1, nm_id=2180551818, chrt_id=7, amount=0, provenance="omitted_requested_zero")
        proof = dict(identity=[1, 2180551818, 7, "a"], observed_at=DAY+"T15:00:00+04:00",
                     checked_through=EVENING, basis="explicit_zero", version="v", continuous_mapping=True, contradiction=False)
        def pair(*, record=row, empty=False, evidence=proof):
            return stocks.pair_fact(record, mapping_id="a", observed=EVENING, warehouse_empty=empty, absence=evidence)
        self.assertEqual(pair(record=dict(row, provenance="explicit_wb_row"))["value"], 0)
        self.assertTrue(pair()["activity_absent"])
        self.assertIsNone(pair()["value"])
        self.assertFalse(pair(record=dict(row, seller_warehouse_id=2))["activity_absent"])
        self.assertFalse(pair(record=dict(row, chrt_id=8))["activity_absent"])
        self.assertFalse(pair(evidence=dict(proof, contradiction=True))["activity_absent"])
        self.assertFalse(pair(evidence=None)["activity_absent"])
        self.assertFalse(pair(empty=True)["activity_absent"])
        self.assertTrue(pair(empty=True, evidence=dict(proof, basis="withdrawn"))["activity_absent"])
        self.assertTrue(stocks.evening(DAY, EVENING))
        for wrong in (CLOSED, DAY+"T19:59:59+04:00", DAY+"T23:00:00+04:00"):
            self.assertFalse(stocks.evening(DAY, wrong))

    def test_fbs_two_sizes_and_explicit_warehouse_resets(self):
        from packages.application.official_fbs_stock_read import OFFICIAL_STOCK_SOURCE as fbs
        from packages.application.sheet_vitrina_v1_inventory_planning import (
            INVENTORY_FBS_TOTAL_KEY as total, INVENTORY_FBS_FACILITY_PREFIX as facility)
        warehouses = [dict(seller_warehouse_id=w, facility_id=name, mapping_id=f"m{w}", source_digest=str(w))
                      for w, name in [(1, "bykovo"), (2, "orenburg")]]
        generation = dict(complete=True, warehouse_scope=dict(complete=True, warehouse_count=2),
            catalog_scope=requested_sizes(7, 8),
            generation_id="g", generation_digest="v", warehouses=warehouses)
        runs = [(dict(registry_run_id="g", run_id=str(w), seller_warehouse_id=w, snapshot_at=when,
                      source_digest=str(w), complete=True),
                 [dict(seller_warehouse_id=w, nm_id=NM, chrt_id=i, amount=0, provenance="explicit_wb_row")
                  for i in (7, 8)]) for w, when in [(1, EVENING), (2, DAY+"T21:00:00+04:00")]]
        identity = (1, NM, 8, "m1")
        absence = {identity: dict(identity=identity, version="v", basis="explicit_zero",
            observed_at=DAY+"T15:00:00+04:00", checked_through=EVENING, continuous_mapping=True, contradiction=False)}

        def read(absences=None):
            snapshot = stocks.fbs_snapshot(DAY, [NM], generation, runs, absences=absences)
            return stocks.stock_receipts(DAY, [NM], None, snapshot, {}, {}, datetime.fromisoformat(CLOSED))[fbs]

        def fact(source, key, value):
            return sources.metric_fact({"day_sources_v1": {DAY: {fbs: source}}}, DAY,
                f"SKU:{NM}|{key}", value, source_key=fbs, expected_nm_ids=[NM])

        zero = read()
        for i, name in enumerate(("bykovo", "orenburg")):
            value = fact(zero, facility + name, 0)
            self.assertTrue(value["response_complete"] and value["fresh"] and value["quantity_complete"])
            self.assertEqual((value["source_value"], value["origin"]), (0, "zero"))
            self.assertEqual(value["source_observed_at"], runs[i][0]["snapshot_at"])
        self.assertEqual(fact(zero, total, 0)["source_value"], 0)
        runs[0][1][0]["amount"] = 5
        runs[0][1][1]["provenance"] = "omitted_requested_zero"
        partial = read(absence)
        self.assertEqual(partial["positive_nm_ids"], [NM])
        self.assertEqual(partial["missing_nm_ids"], [NM])
        self.assertNotEqual(zero["version"], partial["version"])
        for published in (None, 0, 5):
            result = fact(partial, total, published)
            self.assertTrue(result["response_complete"])
            self.assertFalse(result["quantity_complete"])
            self.assertEqual((result["value"], result["source_value"], result["origin"]), (None, None, "missing"))
            self.assertEqual(result["published_value"], published)
            pair = result["pairs"]["bykovo"]
            self.assertEqual((pair["7"]["value"], pair["7"]["activity_absent"]), (5, False))
            self.assertEqual((pair["8"]["value"], pair["8"]["origin"], pair["8"]["activity_absent"]),
                             (None, "verified_absence", True))
        self.assertEqual(fact(read(), total, None)["pairs"]["bykovo"]["8"]["origin"], "unknown")
        runs[0][1][1]["provenance"] = "explicit_wb_row"
        self.assertEqual(fact(read(), total, 5)["source_value"], 5)

    def test_both_warehouses_and_sizes(self):
        warehouses = [dict(seller_warehouse_id=w, facility_id=str(w), mapping_id="m"+str(w), source_digest=str(w))
                      for w in [1, 2]]
        generation = dict(complete=True, warehouse_scope=dict(complete=True, warehouse_count=2),
                          catalog_scope=requested_sizes(7, 8),
                          generation_id="g", generation_digest="d", warehouses=warehouses)
        runs = [(dict(registry_run_id="g", run_id=str(w), seller_warehouse_id=w, snapshot_at=EVENING,
                     source_digest=str(w), complete=True),
                 [dict(seller_warehouse_id=w, nm_id=NM, chrt_id=i, amount=w*(i-7), provenance="explicit_wb_row")
                  for i in (7, 8)]) for w in (1, 2)]
        snapshot = stocks.fbs_snapshot(DAY, [NM], generation, runs)
        self.assertEqual(snapshot["skus"][str(NM)], 3)
        self.assertIsNone(stocks.fbs_snapshot(DAY, [NM], generation, runs[:1]))
        wb = dict(observed_at=EVENING, snapshot_id="one", explicit_nm_ids=[NM], skus={str(NM): 4})
        proofs = stocks.stock_receipts(DAY, [NM], wb, snapshot, {}, {}, datetime.fromisoformat(CLOSED))
        self.assertEqual(proofs["stocks"]["metrics"]["stock_total"][str(NM)], 7)
        runs[1][1][1].update(amount=0, provenance="omitted_requested_zero")
        self.assertIsNone(stocks.fbs_snapshot(DAY, [NM], generation, runs)["skus"][str(NM)])
        runs[1][1].pop()
        self.assertIsNone(stocks.fbs_snapshot(DAY, [NM], generation, runs))

    def test_finance_differences_and_identity(self):
        from apps.finance_daily_report_contract_smoke import Fixtures, row
        from packages.domain.finance_daily_report import reconciled_day_totals, _digest
        with TemporaryDirectory() as tmp:
            run = Fixtures(Path(tmp))
            for date, count in (("2026-11-21", 2), ("2026-11-22", 6), ("2026-11-27", 6)):
                data = [row(1, NM, rrDate=date)] + [
                    row(i+2, 99866376, rrDate=date, retailPriceWithDisc="255") for i in range(count)]
                result = run.run(data, snapshot_date=date, roster=[NM])
                proof = sources.source_receipt("fin_report_daily", date, [NM], result, result)
                self.assertTrue(proof["response_complete"])
                self.assertEqual(Decimal(proof["day_reconciliation"]["outside"]["99866376"]["amounts"]["fin_buyout_rub"]),
                                 255 * count)
                altered = asdict(result)
                explanation = altered["diagnostics"]["day_reconciliation"]
                explanation["all"]["fin_buyout_rub"] = str(100 + 255 * count + .01)
                explanation.pop("digest")
                explanation["digest"] = _digest(explanation)
                self.assertFalse(reconciled_day_totals(altered, altered["diagnostics"]["finance_report"]))
                mismatch = sources.source_receipt("fin_report_daily", date, [NM], result, altered)
                self.assertEqual(mismatch["reason"], "finance_amount_mismatch")
                invalid = deepcopy(altered)
                ledger = invalid["diagnostics"]["day_reconciliation"]
                del ledger["digest"]
                del ledger["all"]["fin_storage_fee_total"]
                ledger["digest"] = _digest(ledger)
                missing = sources.source_receipt("fin_report_daily", date, [NM], result, invalid)
                self.assertEqual(missing["reason"], "finance_reconciliation_unproven")
                altered["diagnostics"]["source_digest"] = "different"
                self.assertFalse(sources.source_receipt("fin_report_daily", date, [NM], result, altered)["response_complete"])
            self.assertEqual(len(run.requests), 6)

    def test_dated_capital_in_period_and_single_cell(self):
        from apps.sheet_vitrina_v1_order_price_cutover_smoke import plan, DATES
        from packages.application import sheet_vitrina_v1_web_vitrina as web
        from packages.application.day_capital_sources import with_wb_quantities
        qty = "TOTAL|total_own_capital_WB_qty"
        for row in ("TOTAL|total_own_capital_WB_capital_rub", "TOTAL|avg_own_capital_WB_unit_cost_rub",
                    "SKU:1|own_capital_WB_unit_cost_rub", "GROUP:g|total_own_capital_WB_capital_rub"):
            expected = ("SKU:1|own_capital_WB_qty" if row.startswith("SKU:") else
                        qty.replace("TOTAL|", "GROUP:g|") if row.startswith("GROUP:") else qty)
            expanded = with_wb_quantities({row})
            self.assertEqual(expanded, {row, expected})
            self.assertIn(expected, web._window_source_row_ids(expanded, []))
            self.assertIn(expected, web._window_normalized_row_ids(expanded))
        base = plan([0, 1, 2])
        def binding(day, column, tag):
            version = {d: {"own_product_capital": {"version": tag}} for d in DATES}
            snapshot = replace(base, snapshot_id=tag, metadata={"day_sources_v1": version})
            return web._PeriodDateBinding(day, DATES[1], column, covering_snapshot=snapshot)
        first = binding(DATES[0], DATES[0], "one")
        second = binding(DATES[1], DATES[1], "two")
        alias = binding(DATES[2], DATES[0], "wrong_column")
        for bindings in ([first], [first, second, alias]):
            with patch.object(web, "_resolve_period_date_bindings", return_value=bindings):
                period, _ = web._build_period_snapshot(runtime=NS(), date_from=DATES[0],
                    date_to=bindings[-1].requested_date, default_visible_snapshot=base)
            proof = period.metadata["day_sources_v1"]
            self.assertEqual(proof[DATES[0]]["own_product_capital"]["version"], "one")
            if len(bindings) > 1:
                self.assertEqual(proof[DATES[1]]["own_product_capital"]["version"], "two")
            self.assertNotIn(DATES[2], proof)

    def test_earned_cost_is_bound_before_economics(self):
        from apps.sheet_vitrina_v1_proxy_v4_smoke import _unit_margin_parameters
        from packages.application.day_capital_sources import SOURCE, PROOF, COST
        self.assertTrue(sources.covered_cost(0, 0, None))
        self.assertFalse(sources.covered_cost(None, 0, 0))
        self.assertFalse(sources.covered_cost(4, 0, 0))
        binding = dict(presentation_version="p", book_version="b")
        proof = dict(date=DAY, basis=PROOF, supply_revisions={"12": "v"}, quantity="4490",
                     capital_rub="449000", wb_quantity="4490", wb_unit_cost="100", management_value="100",
                     unconfirmed_intake={"unmatched_quantity": 4}, **binding)
        source = dict(preliminary={"1": proof}, fresh=True, binding=binding)
        cell = dict(source=SOURCE, state="unavailable", source_as_of_date=DAY, source_version_id="p")
        data = dict(orderSum=8262, orderCount=18, ads_sum=415, stock_total=0, our_wb_unit_cost_rub="")
        totals = ("total_proxy_profit_4_rub", "proxy_margin_per_unit_rub_total")
        plan = {"metadata": {"fbs_accounting_bindings": {DAY: binding}, "day_sources_v1": {DAY: {"own_product_capital": source}},
                "server_cell_presentation": {"SKU:1|" + COST: {DAY: cell}}},
                "sheets": [{"sheet_name": "DATA_VITRINA", "header": ["label", "key", DAY],
                            "rows": [["", "SKU:1|"+k, v] for k, v in data.items()] + [["", "TOTAL|"+k, ""] for k in totals]}]}
        def evaluate():
            result = project_catalog_economics(plan, day=DAY, parameters=(None, _unit_margin_parameters()))
            return ({k: value for _, k, value in result["sheets"][0]["rows"]},
                    result["metadata"]["server_cell_presentation"]["TOTAL|"+totals[0]][DAY])
        values, info = evaluate()
        profit = (8262 - 1800) * .91 - 415
        self.assertAlmostEqual(values["TOTAL|"+totals[0]], profit)
        self.assertAlmostEqual(values["TOTAL|"+totals[1]], profit/(18*.91))
        self.assertEqual((info["quality_label"], info["completeness_state"]), ("Предварительно", "partial"))
        self.assertNotIn("SKU:1|proxy_profit_3_rub", values)
        proof["unconfirmed_intake"] = None
        self.assertEqual(evaluate()[1]["completeness_state"], "complete")
        proof["presentation_version"] = "changed"
        self.assertEqual(evaluate()[0]["TOTAL|"+totals[0]], "")


if __name__ == "__main__":
    main(verbosity=2)
