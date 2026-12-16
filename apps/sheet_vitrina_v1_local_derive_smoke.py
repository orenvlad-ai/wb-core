"""Retained source collection and optimistic local derive regression tests."""
from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import asdict
import gc
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sqlite3
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.sheet_vitrina_v1_onec_zero_stock_empty_bucket_smoke import (
    _runtime, _build_bundle, _data_rows, TARGET_DATE,
)
from apps.ready_publication_fixture import save_ready_fixture
from apps.sheet_vitrina_v1_refresh_read_split_smoke import CountingBlock
from apps import ready_publication_smoke as active_fixture
from apps import sheet_vitrina_v1_refresh_read_split_smoke as source_fixture
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.application.sheet_vitrina_v1_live_plan import (
    SheetVitrinaV1LivePlanBlock, bind_local_derive_publication,
)
from packages.application import sheet_vitrina_v1_live_plan as live_plan
from packages.application.sheet_vitrina_v1_cycle_sources import SheetVitrinaCycleSources, CollectedLivePlanSources
from packages.application import ready_publication as publication

FBS_TABLE = "sheet_vitrina_v1_wb_fbs_stock_snapshot_rows"
NOW = datetime(2026, 5, 20, 8, tzinfo=timezone.utc)


TOTAL = "total_ads_sum"
SKU = "ads_sum"


class AdsFixture:
    mode = "success"

    def fetch(self, request):
        if self.mode == "error":
            raise ValueError("source_error_for_derive_smoke")
        return SimpleNamespace(kind="success", snapshot_date=request.snapshot_date,
            detail="synthetic ads", items=[SimpleNamespace(nm_id=n, ads_sum=6) for n in request.nm_ids])

    def execute(self, request):
        return SimpleNamespace(result=self.fetch(request))


class LocalDeriveTests(unittest.TestCase):
    def setUp(self):
        self.ctx = _runtime()
        self.runtime = self.ctx.__enter__()
        self.addCleanup(self.ctx.__exit__, None, None, None)
        bundle = _build_bundle()
        bundle["bundle_version"] = "derive-ads"
        bundle["metrics_v2"] = [dict(bundle["metrics_v2"][0], metric_key=key, scope=scope,
            calc_ref=SKU, display_order=i) for i, (key,scope) in enumerate(((TOTAL,"TOTAL"),(SKU,"SKU")), 1)]
        self.assertEqual(self.runtime.ingest_bundle(bundle, activated_at="2026-05-19T08:00:01Z").status, "accepted")
        self.source = AdsFixture()
        self.block = SheetVitrinaV1LivePlanBlock(self.runtime,
            ads_compact_block=self.source,
            now_factory=lambda: NOW)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            # The real immutable source table and its production revision triggers.
            publication.ensure_material_revisions(conn)
            conn.execute(f"INSERT INTO {FBS_TABLE}(run_id,seller_warehouse_id,chrt_id,nm_id,amount,evidence_digest) VALUES('generation-7',1,1,920001,7,'fixture')")
        self.sources = SheetVitrinaCycleSources(self.block)
        self.kwargs = dict(as_of_date=TARGET_DATE, source_keys=["ads_compact"],
            execution_mode="manual_operator",
            metric_keys=[TOTAL, SKU])

    def change_fbs(self):
        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
            amount = conn.execute(f"SELECT max(amount)+1 FROM {FBS_TABLE}").fetchone()[0]
            conn.execute(f"INSERT INTO {FBS_TABLE}(run_id,seller_warehouse_id,chrt_id,nm_id,amount,evidence_digest) VALUES(?,1,1,920001,?,'fixture')", (f"generation-{amount}", amount))

    def test_public_collect_derive_matches_composed_plan_and_source_calls(self):
        with patch.object(live_plan.time, 'perf_counter', return_value=1.0), \
             patch.object(self.source, "fetch", wraps=self.source.fetch) as fetch:
            composed = self.block.build_plan(**self.kwargs)
            self.assertEqual(fetch.call_count, 2)  # closed + current slots
            fetch.reset_mock()
            captured = self.sources.collect_sources(**self.kwargs)
            staged = self.sources.derive_collected(captured)
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(asdict(staged), asdict(composed))

    def test_public_collect_returns_without_materialization_or_publication(self):
        with patch.object(live_plan, "_MetricEvaluator", side_effect=AssertionError("collect derived rows")), \
             patch.object(self.runtime, "save_sheet_vitrina_ready_snapshot", side_effect=AssertionError("collect published")):
            captured = self.sources.collect_sources(**self.kwargs)
        self.assertIsInstance(captured, CollectedLivePlanSources)
        with self.assertRaises(AttributeError):
            captured.slots = {}
        with publication.readonly(self.runtime.db_path) as conn:
            self.assertEqual(conn.execute(f"SELECT count(*) FROM {publication.TABLE}").fetchone()[0], 0)
        ref = weakref.ref(captured)
        del captured
        gc.collect()
        self.assertIsNone(ref())
        self.assertEqual(len(self.sources._source_collections), 0)

    def test_public_selectors_are_normalized_once_and_cannot_be_overridden(self):
        visited = []
        def source_keys():
            visited.append('source')
            yield 'ads_compact'
        def metric_keys():
            for key in (TOTAL, SKU):
                visited.append(key)
                yield key
        captured = self.sources.collect_sources(TARGET_DATE, None, 'manual_operator',
            source_keys(), metric_keys())
        with patch.object(self.source, "fetch", side_effect=AssertionError("derive refetched")):
            plan = self.sources.derive_collected(captured)
            self.sources.derive_collected(captured)
        self.assertEqual(visited, ['source', TOTAL, SKU])
        self.assertIn('TOTAL|' + TOTAL, _data_rows(plan))
        with self.assertRaises(TypeError):
            self.sources.derive_collected(captured, as_of_date='2026-05-18')

    def test_public_handle_rejects_foreign_owner_runtime_and_forgery_before_derive(self):
        captured = self.sources.collect_sources(**self.kwargs)
        other = SheetVitrinaV1LivePlanBlock(self.runtime, now_factory=lambda: NOW)
        with patch.object(other, '_build_plan', side_effect=AssertionError('foreign derive ran')):
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, 'ready_collection_context_changed'):
                SheetVitrinaCycleSources(other).derive_collected(captured)
            with patch.object(self.sources, 'block', other):
                with self.assertRaisesRegex(publication.ReadyPublicationConflict, 'ready_collection_context_changed'):
                    self.sources.derive_collected(captured)
        with patch.object(self.block, '_build_plan', side_effect=AssertionError('invalid derive ran')):
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, 'ready_collection_context_changed'):
                self.sources.derive_collected(CollectedLivePlanSources())
            replacement = SimpleNamespace(runtime_dir=self.runtime.runtime_dir, db_path=self.runtime.db_path)
            with patch.object(self.block, 'runtime', replacement):
                with self.assertRaisesRegex(publication.ReadyPublicationConflict, 'ready_collection_context_changed'):
                    self.sources.derive_collected(captured)
            for key in ('runtime_dir', 'db_path'):
                with patch.object(self.runtime, key, Path(str(getattr(self.runtime, key)) + '-foreign')):
                    with self.assertRaisesRegex(publication.ReadyPublicationConflict, 'ready_collection_context_changed'):
                        self.sources.derive_collected(captured)

    def test_public_handle_keeps_selectors_when_caller_lists_change(self):
        captured = self.sources.collect_sources(**self.kwargs)
        self.kwargs['source_keys'].append('prices_snapshot')
        self.kwargs['metric_keys'].clear()
        with patch.object(self.source, 'fetch', side_effect=AssertionError('derive refetched')):
            plan = self.sources.derive_collected(captured)
        self.assertIn('TOTAL|' + TOTAL, _data_rows(plan))

    def test_public_material_is_fresh_between_phases_without_recollection(self):
        observed = []
        original = self.block._load_live_sources
        def local(*args, **kwargs):
            self.assertFalse(kwargs.get('_collect_only', False))
            with publication.readonly(self.runtime.db_path) as conn:
                observed.append(conn.execute(f'SELECT max(amount) FROM {FBS_TABLE}').fetchone()[0])
            return original(*args, **kwargs)
        with patch.object(self.source, 'fetch', wraps=self.source.fetch) as fetch:
            captured = self.sources.collect_sources(**self.kwargs)
            self.assertEqual(fetch.call_count, 2)
            self.change_fbs()
            with patch.object(self.block, '_load_live_sources', side_effect=local):
                plan = self.sources.derive_collected(captured)
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(observed, [8])
        with publication.readonly(self.runtime.db_path) as conn:
            publication.check_build_inputs(conn, plan.metadata['publication_inputs'])

    def test_public_consumed_source_and_date_drift_fail_without_refetch(self):
        captured = self.sources.collect_sources(**self.kwargs)
        with patch.object(self.source, 'fetch', side_effect=AssertionError('derive refetched')):
            with patch.object(self.block, 'now_factory', return_value=NOW + timedelta(days=1)):
                with self.assertRaisesRegex(publication.ReadyPublicationConflict, 'ready_collection_scope_or_date_changed'):
                    self.sources.derive_collected(captured)
            with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                conn.execute("UPDATE temporal_source_slot_snapshots SET captured_at='2026-05-20T09:00:00Z' WHERE source_key='ads_compact'")
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, 'ready_source_changed:ads_compact'):
                self.sources.derive_collected(captured)

    def test_adapter_fresh_pin_retry_budget_and_authority_fail_closed(self):
        for every_time in (False, True):
            attempts=[]
            original=self.block._load_live_sources
            def local(*args,**kwargs):
                result=original(*args,**kwargs)
                attempts.append(1)
                if every_time or len(attempts)==1:
                    self.change_fbs()
                return result
            with patch.object(self.source,'fetch',wraps=self.source.fetch) as fetch:
                captured=self.sources.collect_sources(**self.kwargs)
                with patch.object(self.block,'_load_live_sources',side_effect=local):
                    if every_time:
                        with self.assertRaisesRegex(publication.ReadyPublicationConflict,'ready_material_input_changed'):
                            self.sources.derive_collected(captured)
                    else:
                        plan=self.sources.derive_collected(captured)
                        self.assertEqual(plan.metadata['local_derive_attempt'],2)
                self.assertEqual(fetch.call_count,2)
                self.assertEqual(len(attempts),3 if every_time else 2)
        captured=self.sources.collect_sources(**self.kwargs)
        authority=dict(self.sources._owned_collection(captured).sources.inputs['authority'])
        with patch.object(publication,'capture_authority',return_value={**authority,'replaced_owner':'foreign'}), \
             patch.object(self.block,'_build_plan',side_effect=AssertionError('foreign authority derived')):
            with self.assertRaisesRegex(publication.ReadyPublicationConflict,'ready_collection_authority_changed'):
                self.sources.derive_collected(captured)

    def test_adapter_changed_registry_scope_is_not_relabelled(self):
        captured=self.sources.collect_sources(**self.kwargs)
        with closing(sqlite3.connect(self.runtime.db_path)) as conn,conn:
            conn.execute('UPDATE registry_upload_config_v2 SET enabled=0 WHERE nm_id=920001')
        with patch.object(self.source,'fetch',side_effect=AssertionError('scope change refetched')):
            with self.assertRaisesRegex(publication.ReadyPublicationConflict,'ready_collection_scope_or_date_changed'):
                self.sources.derive_collected(captured)

    def test_public_source_error_stays_failure_and_does_not_become_zero(self):
        self.source.mode = 'error'
        with patch.object(self.source, 'fetch', wraps=self.source.fetch) as fetch:
            captured = self.sources.collect_sources(**self.kwargs)
            plan = self.sources.derive_collected(captured)
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(_data_rows(plan)['TOTAL|' + TOTAL][-1], '')
        slots = plan.metadata['refresh_diagnostics']['source_slots']
        self.assertTrue(all(item['status'] == 'error' for item in slots))
        errors = [row for sheet in plan.sheets if sheet.sheet_name == 'STATUS'
            for row in sheet.rows if str(row[0]).startswith('ads_compact[')]
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(row[1] == 'error' and row[-1].startswith('ads_compact_source_failed;')
            for row in errors))

    def test_public_mutable_results_and_plan_metadata_do_not_mutate_retained_sources(self):
        returned = []
        original = self.block.ads_compact_block.execute
        def execute(request):
            envelope = original(request)
            returned.append(envelope)
            return envelope
        with patch.object(self.block.ads_compact_block, 'execute', side_effect=execute):
            captured = self.sources.collect_sources(**self.kwargs)
        for envelope in returned:
            envelope.result.items.clear()
        with patch.object(self.source, 'fetch', side_effect=AssertionError('derive refetched')):
            before = self.sources.derive_collected(captured)
            self.assertEqual(_data_rows(before)['TOTAL|' + TOTAL][-1], 12)
            before.metadata['refresh_diagnostics']['source_slots'].clear()
            before.metadata['publication_inputs']['consumed'].clear()
            after = self.sources.derive_collected(captured)
        self.assertEqual(_data_rows(after)['TOTAL|' + TOTAL][-1], 12)
        self.assertEqual(len(after.metadata['refresh_diagnostics']['source_slots']), 2)
        self.assertTrue(after.metadata['publication_inputs']['consumed'])

    def test_fbs_changes_during_collection_are_reloaded_without_another_source_call(self):
        original = self.block._load_live_sources
        observed = []
        def phases(*args, **kwargs):
            if not kwargs.get("_collect_only"):
                with publication.readonly(self.runtime.db_path) as conn:
                    observed.append(conn.execute(f"SELECT max(amount) FROM {FBS_TABLE}").fetchone()[0])
            result = original(*args, **kwargs)
            if kwargs.get("_collect_only"):
                self.change_fbs()
            return result
        with patch.object(self.block, "_load_live_sources", side_effect=phases), \
             patch.object(self.source, "fetch", wraps=self.source.fetch) as fetch, \
             patch.object(self.runtime, "save_temporal_source_slot_snapshot",
                          wraps=self.runtime.save_temporal_source_slot_snapshot) as accept:
            plan = self.block.build_plan(**self.kwargs)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(accept.call_count, 2)
        self.assertEqual(observed, [8])
        self.assertEqual(plan.metadata["local_derive_attempt"], 1)
        with publication.readonly(self.runtime.db_path) as conn:
            publication.check_build_inputs(conn, plan.metadata["publication_inputs"])
        diagnostics = plan.metadata["refresh_diagnostics"]
        self.assertEqual(len(diagnostics["source_slots"]), 2)
        self.assertIn("local_derive_phase_summary", diagnostics)

    def test_drift_retries_only_local_operands_and_has_finite_budget(self):
        for every_time in [False, True]:
            original = self.block._load_live_sources
            attempts = []
            def phases(*args, **kwargs):
                result = original(*args, **kwargs)
                if not kwargs.get("_collect_only"):
                    attempts.append(1)
                    if every_time or len(attempts) == 1:
                        self.change_fbs()
                return result
            with patch.object(self.block, "_load_live_sources", side_effect=phases), \
                 patch.object(self.source, "fetch", wraps=self.source.fetch) as fetch:
                if every_time:
                    with self.assertRaisesRegex(publication.ReadyPublicationConflict, "ready_material_input_changed"):
                        self.block.build_plan(**self.kwargs)
                else:
                    plan = self.block.build_plan(**self.kwargs)
                    self.assertEqual(plan.metadata["local_derive_attempt"], 2)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(len(attempts), 3 if every_time else 2)

    def test_consumed_source_drift_is_not_relabelled_as_fresh(self):
        original = self.block._load_live_sources
        def phases(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get("_collect_only"):
                with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                    conn.execute("UPDATE temporal_source_slot_snapshots SET captured_at='2026-05-20T09:00:00Z' WHERE source_key='ads_compact'")
            return result
        with patch.object(self.block, "_load_live_sources", side_effect=phases), \
             patch.object(self.source, "fetch", wraps=self.source.fetch) as fetch:
            with self.assertRaisesRegex(publication.ReadyPublicationConflict, "ready_source_changed:ads_compact"):
                self.block.build_plan(**self.kwargs)
        self.assertEqual(fetch.call_count, 2)

    def test_cost_operand_and_calculated_cell_are_read_again_after_collection(self):
        bundle = _build_bundle()
        bundle["bundle_version"] = "local-derive-cost"
        bundle["metrics_v2"] = [{"metric_key": "cost_price_rub", "enabled": True,
            "scope": "SKU", "label_ru": "Cost", "calc_type": "metric", "calc_ref": "cost_price_rub",
            "show_in_data": True, "format": "rub", "display_order": 1, "section": "Cost"}]
        self.assertEqual(self.runtime.ingest_bundle(bundle, activated_at="2026-05-19T08:00:00Z").status, "accepted")
        def cost(value):
            self.assertEqual(self.runtime.ingest_cost_price_payload({
                "dataset_version": "cost-" + str(value), "uploaded_at": "2026-05-19T08:00:00Z",
                "cost_price_rows": [{"group": "Zero", "cost_price_rub": value, "effective_from": "2026-05-01"}],
            }, activated_at="2026-05-19T08:00:00Z").status, "accepted")
        kwargs = {**self.kwargs, "_include_archived_metrics_for_audit": True, "source_keys": ["cost_price"], "metric_keys": ["cost_price_rub"]}
        cost(10)
        before = self.block.build_plan(**kwargs)
        self.assertEqual(_data_rows(before)["SKU:920001|cost_price_rub"][-1], 10)
        original = self.block._load_live_sources
        def phases(*args, **options):
            result = original(*args, **options)
            if options.get("_collect_only"):
                cost(20)
            return result
        with patch.object(self.block, "_load_live_sources", side_effect=phases):
            after = self.block.build_plan(**kwargs)
        self.assertEqual(_data_rows(after)["SKU:920001|cost_price_rub"][-1], 20)

    def test_http_path_preserves_exact_publication_created_during_collection(self):
        initial = self.block.build_plan(**self.kwargs)
        current = self.runtime.load_current_state()
        save_ready_fixture(self.runtime, current_state=current, plan=initial,
            refreshed_at="2026-05-20T08:00:00Z")
        original = self.block._load_live_sources
        predecessor = []
        def phases(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get("_collect_only"):
                from dataclasses import replace
                rival = replace(initial, metadata={"other_writer": "complete"})
                save_ready_fixture(self.runtime, current_state=current, plan=rival,
                    refreshed_at="2026-05-20T08:01:00Z")
                predecessor.append(self.runtime.prepare_sheet_vitrina_ready_publication(
                    bundle_version=current.bundle_version, as_of_date=TARGET_DATE).fingerprint)
            return result
        entrypoint = RegistryUploadHttpEntrypoint(runtime_dir=self.runtime.runtime_dir,
            runtime=self.runtime, now_factory=lambda: NOW,
            activated_at_factory=lambda: "2026-05-20T08:02:00Z",
            refreshed_at_factory=lambda: "2026-05-20T08:02:00Z")
        entrypoint.sheet_plan_block = self.block
        build = self.block.build_plan
        with patch.object(self.block, "_load_live_sources", side_effect=phases), \
             patch.object(self.block, "build_plan", side_effect=lambda **kwargs: build(**{**kwargs, **self.kwargs})):
            result = entrypoint._run_sheet_refresh(as_of_date=TARGET_DATE, log=None)
        self.assertEqual(result["status"], "success")
        with publication.readonly(self.runtime.db_path) as conn:
            receipt = conn.execute("SELECT expected_digest FROM sheet_vitrina_v1_ready_publications ORDER BY created_at DESC LIMIT 1").fetchone()
        self.assertEqual(receipt[0], predecessor[0])

    def test_midnight_and_changed_registry_scope_reject_retained_collection(self):
        for change in ["date", "registry"]:
            original = self.block._load_live_sources
            def phases(*args, **kwargs):
                result = original(*args, **kwargs)
                if kwargs.get("_collect_only"):
                    if change == "date":
                        self.block.now_factory = lambda: NOW + timedelta(days=1)
                    else:
                        with closing(sqlite3.connect(self.runtime.db_path)) as conn, conn:
                            conn.execute("UPDATE registry_upload_config_v2 SET enabled=0 WHERE nm_id=920001")
                return result
            self.block.now_factory = lambda: NOW
            with patch.object(self.block, "_load_live_sources", side_effect=phases):
                with self.assertRaisesRegex(publication.ReadyPublicationConflict, "ready_collection_scope_or_date_changed"):
                    self.block.build_plan(**self.kwargs)

    def test_local_projection_never_writes_its_optional_cache(self):
        for nm_id in [920001, 920002]:
            self.runtime.save_nomenclature_item({"item_id": f"fixture-{nm_id}", "nm_id": nm_id,
                "our_sku": f"fixture-{nm_id}", "is_active": True,
                "created_at": "2026-05-19T08:00:00Z", "updated_at": "2026-05-19T08:00:00Z"})
        self.block.stocks_block = CountingBlock("stocks")
        bundle = _build_bundle()
        bundle["bundle_version"] = "local-cache-projection"
        bundle["metrics_v2"].append({"metric_key": "orderSum", "enabled": True,
            "scope": "SKU", "label_ru": "Orders", "calc_type": "metric", "calc_ref": "orderSum",
            "show_in_data": True, "format": "rub", "display_order": 2, "section": "Orders"})
        self.assertEqual(self.runtime.ingest_bundle(bundle, activated_at="2026-05-19T08:00:00Z").status, "accepted")
        with patch.object(self.runtime, "save_wb_incident_projection_cache",
                          side_effect=AssertionError("derive wrote cache")) as cache, \
             patch.object(live_plan, "build_vitrina_incident_stock_projection",
                          wraps=live_plan.build_vitrina_incident_stock_projection) as project:
            self.block.build_plan(as_of_date=TARGET_DATE, source_keys=["stocks"],
                                  metric_keys=["total_orderSum"])
        self.assertGreater(project.call_count, 0)
        self.assertEqual(cache.call_count, 0)
        self.assertTrue(all(call.kwargs["cache_enabled"] is False for call in project.call_args_list))

    def test_newer_publication_after_derive_still_conflicts(self):
        plan = self.block.build_plan(**self.kwargs)
        current = self.runtime.load_current_state()
        expected = self.runtime.prepare_sheet_vitrina_ready_publication(
            bundle_version=current.bundle_version, as_of_date=TARGET_DATE)
        save_ready_fixture(self.runtime, current_state=current, plan=plan,
            refreshed_at="2026-05-20T08:00:00Z")
        with self.assertRaisesRegex(publication.ReadyPublicationConflict, "ready_target_changed_after_local_derive"):
            bind_local_derive_publication(self.runtime, plan, current, expected)

    def test_september_active_book_reporting_and_retry_keep_collection_single(self):
        day, outer = "2026-09-11", "2026-09-10"
        now = datetime(2026, 9, 11, 14, tzinfo=timezone.utc)
        stamp = "2026-09-11T14:00:00Z"
        with TemporaryDirectory() as directory, ExitStack() as stack:
            for key, value in [("DAY", day), ("OUTER", outer), ("NOW", now), ("STAMP", stamp)]:
                stack.enter_context(patch.object(active_fixture, key, value))
            stack.enter_context(patch.object(source_fixture, "PROBE_NM_ID", 1))
            # Enrich the existing accounting fixture with typed current-source
            # evidence needed by the September inventory-history consumer.
            capture, wb = active_fixture.capture, active_fixture.wb
            def typed_capture(*args, **kwargs):
                value = capture(*args, **kwargs)
                snapshot = value["quantity_snapshot"]
                snapshot["source"] = "official_fbs_stock_snapshot_v1"
                snapshot["facility_evidence"] = {"ff-1": {"facility_id": "ff-1",
                    "facility_name": "Fixture FF", "mapping_id": "fixture-map",
                    "stock_run_id": "fixture-current", "stock_digest": "fixture-stock",
                    "captured_at": stamp}}
                return value
            def typed_wb(*args, **kwargs):
                value = wb(*args, **kwargs)
                value.update(authority_complete=True, requested_nm_ids=[1],
                    source={"snapshot_date": day, "fetched_at": stamp, "snapshot_id": "fixture-wb"})
                value["rows"][0]["components"] = {"physical": 500, "to_customer": 0}
                return value
            stack.enter_context(patch.object(active_fixture, "capture", side_effect=typed_capture))
            stack.enter_context(patch.object(active_fixture, "wb", side_effect=typed_wb))
            root = Path(directory)
            runtime = active_fixture.seed(root)
            runtime.save_nomenclature_item({"item_id": "september-1", "nm_id": 1,
                "our_sku": "september-1", "is_active": True, "created_at": stamp, "updated_at": stamp})
            # These fixture helpers have definition-time date/clock defaults.
            # Bind all three explicitly to the September scenario.
            active_fixture.save(runtime, active_fixture.make_plan(as_of_date=outer, day=day), now=now,
                prepared=active_fixture.make_book(root, opening=True, now=now))
            counters = source_fixture._build_counting_blocks()
            sync = SimpleNamespace(ensure_snapshot=lambda *_: None,
                ensure_closed_day_snapshot=lambda **_: None)
            block = SheetVitrinaV1LivePlanBlock(runtime, now_factory=lambda: now,
                current_web_source_sync=sync, closed_day_web_source_sync=sync,
                **counters)
            phase = ["collect"]
            connect = sqlite3.connect
            local_writes = []
            def tracked_connection(*args, **kwargs):
                conn = connect(*args, **kwargs)
                def authorize(action, table, column, database, trigger):
                    if phase[0] == "local" and table != "sqlite_master" and action in {
                        sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                    }:
                        local_writes.append((action, table))
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                conn.set_authorizer(authorize)
                return conn
            stack.enter_context(patch.object(sqlite3, "connect", side_effect=tracked_connection))
            local_attempts = []
            acceptance = []
            for method in ["save_temporal_source_snapshot", "save_temporal_source_slot_snapshot",
                           "save_temporal_source_closure_state", "save_wb_incident_projection_cache"]:
                original_write = getattr(runtime, method)
                def guarded(*args, _name=method, _write=original_write, **kwargs):
                    self.assertNotEqual(phase[0], "local", "local derive wrote " + _name)
                    acceptance.append((_name, phase[0]))
                    return _write(*args, **kwargs)
                stack.enter_context(patch.object(runtime, method, side_effect=guarded))
            original_load = block._load_live_sources
            def database_image():
                with closing(connect(Path(runtime.db_path).as_uri() + "?mode=ro", uri=True)) as conn:
                    conn.execute("PRAGMA query_only=ON")
                    return list(conn.iterdump())
            def phases(*args, **kwargs):
                phase[0] = "collect" if kwargs.get("_collect_only") else "local"
                before = database_image() if phase[0] == "local" else None
                result = original_load(*args, **kwargs)
                if phase[0] == "local":
                    self.assertEqual(database_image(), before, "local derive changed rows or schema")
                    local_attempts.append(1)
                    if len(local_attempts) == 1:
                        with closing(connect(runtime.db_path)) as conn, conn:
                            conn.execute(f"INSERT INTO {FBS_TABLE}(run_id,seller_warehouse_id,chrt_id,nm_id,amount,evidence_digest) VALUES('september-next',1,1,1,1100,'changed-real-quantity')")
                return result
            stack.enter_context(patch.object(block, "_load_live_sources", side_effect=phases))
            rollover = stack.enter_context(patch.object(block.proxy_v4_parameters_block,
                "materialize_latest_confirmed_window", wraps=block.proxy_v4_parameters_block.materialize_latest_confirmed_window))
            sync_call = stack.enter_context(patch.object(sync, "ensure_snapshot", wraps=sync.ensure_snapshot))
            plan = block.build_plan(as_of_date=outer)
            self.assertEqual(plan.metadata["local_derive_attempt"], 2)
            self.assertIn(1, plan.metadata["refresh_diagnostics"]["reporting_catalog"]["nm_ids"])
            self.assertEqual(plan.metadata["refresh_diagnostics"]["reporting_catalog"]["policy"],
                             "automatic_nomenclature_reporting_v1")
            self.assertEqual(rollover.call_count, 1)
            self.assertEqual(sync_call.call_count, 1)
            self.assertTrue(acceptance)
            self.assertTrue(all(stage == "collect" for _, stage in acceptance))
            self.assertEqual(local_writes, [])
            for name, source in counters.items():
                if source.source_key != "sales_funnel_history":
                    self.assertLessEqual(len(source.request_dates), 2, name)
                else:
                    self.assertEqual(len(source.request_dates), len(set(source.request_dates)))
            phase[0] = "publish"
            current = runtime.load_current_state()
            expected = runtime.prepare_sheet_vitrina_ready_publication(bundle_version=current.bundle_version, as_of_date=outer)
            with active_fixture.clock(now):
                runtime.save_sheet_vitrina_ready_snapshot(current_state=current, plan=plan,
                    expected=expected, refreshed_at="2026-09-11T14:01:00Z")
            receipt = active_fixture.book.current_publication_receipt(runtime, now=now)
            self.assertEqual(receipt["business_date"], day)
            self.assertEqual(receipt["status"], "published")


if __name__ == "__main__":
    unittest.main()
