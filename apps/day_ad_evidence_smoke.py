"""Ads transport, independent observations and late coverage. Offline SQLite only."""
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import change_registry_observer_smoke as observer, day_sources_smoke as prod
from apps.ads_daily_report_contract_smoke import campaign
from apps.ads_verify_daily_spend_smoke import workbook
from apps.day_sources_smoke import ADS, CLOSED, DAY, PIN, TOMORROW, output, read_plan
from apps.day_totals_link_smoke import published, roster_scopes, metrics, ev, fixture
from apps.metric_day_transfer_smoke import catalog
from packages.adapters import ads_compact_block as adapter
from packages.application import ads_spend_verification as spend
from packages.application.ads_compact_block import AdsCompactBlock
from packages.application.change_registry import ChangeRegistryRepository, target_identity
from packages.application.day_material_coverage import keep_source_outcomes
from packages.application.day_source_reader import read_day_evidence
from packages.application.day_sources import DatedEvidence, bind_material_inputs, source_receipt
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.sheet_vitrina_v1_live_plan import _capture_live_source, SOURCE_TEMPORAL_POLICIES
from packages.contracts.ads_compact_block import AdsCompactRequest
from packages.contracts.ads_daily_report import AdsDatedRoster


def ad_report(day, *, at, ids=(201,), members=(101,), zero=False, retained=None):
    source = adapter.HttpBackedAdsCompactSource(complete_catalog=True, dated_roster=retained,
        partial_from_date=None if retained else "2026-09-11", batch_sleep_seconds=0)
    replies = [{"all": len(ids), "adverts": [{"status": 9, "count": len(ids),
                "advert_list": [{"advertId": i} for i in ids]}]}, [campaign(advert_id=201, day=day, zero=zero)]]
    source._get_json = lambda **kw: replies.pop(0)
    with (patch.object(adapter, "load_runtime_config", return_value=SimpleNamespace(
            base_url="offline", token="fixture", timeout_seconds=1)),
          patch.object(adapter, "observed_now", return_value=at)):
        return _capture_live_source(source_key=ADS, temporal_slot="today_current" if day == TOMORROW else "yesterday_closed",
            temporal_policy=SOURCE_TEMPORAL_POLICIES[ADS], column_date=day, requested_nm_ids=list(members),
            loader=lambda: AdsCompactBlock(source).execute(AdsCompactRequest(ADS, day, list(members))).result)


def capture(*, at=CLOSED, ids=(201,), members=(101,), zero=False, retained=None):
    status, result = ad_report(DAY, at=at, ids=ids, members=members, zero=zero, retained=retained)
    plan = prod.TransferTests.plan({ADS: asdict(result)}, catalog(members), list(members))
    return keep_source_outcomes(plan, [status], DAY, TOMORROW), status, result


def context(plan, status=None, runtime=None):
    if status is None:
        status = SimpleNamespace(**plan.metadata["day_transport"][DAY][0])
    return ev.freeze_day(runtime=runtime, state=runtime.load_current_state() if runtime else None,
                         day=DAY, statuses=[status], metadata=plan.metadata,
                         scopes=roster_scopes(plan.metadata["sku_catalog_scopes"]))


def qualified(**changes):
    # Independent fixture, not inferred from promotion/count or the response.
    roster = dict(date=DAY, version="whole-account", complete=True, members={"201": [101]})
    return DatedEvidence(DAY, "verified", campaign_roster={**roster, **changes})


class AdsTests(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.enterContext(patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID=observer.SELLER,
                                     CHANGE_REGISTRY_ACCOUNT_SCOPE=observer.ACCOUNT))

    def test_actual_partial_status_full_coverage_and_totals(self):
        directory = fixture.directory_fixture.Directory()
        directory.setUp()
        self.addCleanup(directory.doCleanups)
        original, status, _ = capture()
        self.assertEqual((status.kind, status.missing_nm_ids), ("incomplete", []))
        self.assertEqual(status.diagnostics["unresolved_campaign_ids"], [])
        plan = read_plan(original, qualified())
        ad = output(plan)[ADS]
        self.assertTrue(ad["valid_response"] and ad["fresh"] and ad["response_complete"])
        self.assertFalse(ad["qualified_partial"] or ad["qualified_missing_nm_ids"] or ad["transport_complete"])
        for raw in (status, None):
            ctx = context(plan, raw, directory.rt)
            evidence = ev.Evidence(ctx)
            self.assertEqual(evidence.issue(ADS), "")
            self.assertFalse(evidence.ad_exclusions)
            result = metrics.evaluate_day(ctx, today=TOMORROW, values=published(plan.metadata))
            for cell in ("SKU:101|ads_clicks", "GROUP:Clean|total_ads_clicks", "TOTAL|total_ads_clicks"):
                self.assertEqual(result["cells"][cell]["completeness_state"], "complete")
        self.assertEqual(ev.Evidence(context(read_plan(plan))).issue(ADS), "coverage_unknown")

    def test_reject_unknown_roster_wrong_sku_and_different_attempt(self):
        initial, status, _ = capture()
        for proof in (None, qualified(date=TOMORROW), qualified(complete=False), qualified(version=""),
                      qualified(catalog_version="old"), qualified(members={"201": [102]}),
                      qualified(members={"201": [101, 102]}),
                      qualified(members={"201": [101], "202": [102]})):
            self.assertTrue(ev.Evidence(context(read_plan(initial, proof))).issue(ADS))
        verified = read_plan(initial, qualified())
        for change in (dict(diagnostics={}), dict(covered_count=0), dict(missing_nm_ids=[101]),
                       *(dict(diagnostics={**status.diagnostics, key: value}) for key, value in (
                           ("batches", []), ("source_digest", "other"), ("observed_campaign_ids", []),
                           ("unclassified_platform_campaign_ids", [201]), ("zero_fill_applied", True)))):
            self.assertTrue(ev.Evidence(context(verified, replace(status, **change))).issue(ADS))
        stale, _, _ = capture(at=TOMORROW+"T04:59:59+04:00")
        self.assertEqual(ev.Evidence(context(read_plan(stale, qualified()))).issue(ADS), "stale")

    def test_unproven_partial_roster_stays_unknown_without_false_version_conflict(self):
        directory = fixture.directory_fixture.Directory()
        directory.setUp()
        self.addCleanup(directory.doCleanups)
        observed = campaign(advert_id=201, day=DAY)
        observed["days"][0]["apps"][0]["appType"] = 0
        with patch(__name__ + ".campaign", return_value=observed):
            initial, _, _ = capture(ids=(201, 202), members=(101, 104))
        plan = read_plan(initial)
        ctx = context(plan, runtime=directory.rt)
        ad = ctx["sources"][ADS]
        self.assertEqual(ad["campaign_roster_reason"], "campaign_day_roster_unproven")
        self.assertEqual((ad["missing_nm_ids"], ad["omitted_campaign_ids"], ad["scope_version"]), ([104], [], None))
        evidence = ev.Evidence(ctx)
        self.assertEqual((evidence.issue(ADS), evidence.ad_exclusions), ("campaign_unknown", set()))
        cells = metrics.evaluate_day(ctx, today=TOMORROW, values=published(plan.metadata))["cells"]
        for cell in ("SKU:101|ads_clicks", "GROUP:Clean|total_ads_clicks", "TOTAL|total_ads_clicks"):
            self.assertEqual(cells[cell]["completeness_state"], "unknown_scope")
            self.assertEqual(cells[cell]["reasons"][0]["code"], "campaign_unknown")
        for change in (dict(catalog_version="other"), dict(scope_version="other"),
                       dict(reason="version_conflict"), dict(campaign_roster_reason=""),
                       dict(attempt={}), dict(omitted_campaign_ids=[202])):
            variant = {**ctx, "sources": {ADS: {**ad, **change}}}
            self.assertEqual(ev.Evidence(variant).issue(ADS), "version_conflict")
        without_scope = {k: v for k, v in ad.items() if k != "scope_version"}
        self.assertEqual(ev.Evidence({**ctx, "sources": {ADS: without_scope}}).issue(ADS), "coverage_unknown")

    def test_exception_needs_both_independent_negatives(self):
        initial, _, _ = capture(ids=(201, 202), members=(101, 104))
        proof = qualified(members={"201": [101], "202": [104]})
        self.assertTrue(ev.Evidence(context(read_plan(initial, proof))).issue(ADS))
        fact = dict(date=DAY, version="ledger", active=False, charges=0)
        for change in (dict(active=None), dict(charges=None), dict(has_charges=True), dict(charges=.01),
                       dict(campaign_roster_version="old"), {}):
            bound = read_plan(initial, replace(proof, campaign_activity={"202": {**fact, **change}}))
            evidence = ev.Evidence(context(bound))
            self.assertEqual(bool(evidence.issue(ADS)), bool(change))
            self.assertEqual(evidence.ad_exclusions, set() if change else {104})

    def scan(self, root, minute, *, day=DAY, complete=True, bid=0):
        data = json.loads(json.dumps(observer._snapshot(minute, complete=complete, bid=bid)).replace("2026-08-29", day))
        for item in (*data["sources"].values(), data):
            del item["manifest_digest"]
            item["manifest_digest"] = observer.canonical_digest(item)
        job, _ = observer._observer(root, data, data["interval"]["started_at"])
        job.run(trigger_kind="manual", requested_by="operator", job_id=f"scan-{day}-{minute}")

    def reader(self, runtime):
        db = self.enterContext(closing(sqlite3.connect(runtime.db_path.as_uri()+"?mode=ro", uri=True)))
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return db

    def test_ready_first_observer_after_moscow_midnight(self):
        from apps import ready_publication_smoke as ready
        from packages.application import day_publication, day_source_reader, ready_publication

        # At 01:14 Tbilisi the last scan (19:17 UTC) still belongs to yesterday in Moscow.
        now = datetime.fromisoformat(DAY+"T21:14:57+00:00")
        at = DAY+"T21:10:00Z"
        bids = source_receipt("ads_bids", TOMORROW, [101], SimpleNamespace(kind="success"),
            dict(snapshot_date=TOMORROW, kind="success", items=[dict(nm_id=101, ads_bid_search=2)], count=1,
                 diagnostics=dict(source_observed_at=at, requested_nm_ids=[101], active_search_nm_ids=[101],
                                  campaign_roster_complete=True, search_pairs=[[201, 101]])), current=True)
        self.assertTrue(bids["fresh"] and bids["response_complete"])

        def bid_fact(root, advert):
            when = DAY+"T21:09:00Z"
            ChangeRegistryRepository(root).append_fact(fact_id=f"bid-{advert}", seller_id=observer.SELLER,
                account_scope=observer.ACCOUNT, target=target_identity("bid", nm_id=101, advert_id=advert,
                    placement="search"), parameter_field="bid_minor", before_value=150, after_value=200,
                observed_from=when, observed_to=when, proven_at=when, proof_kind="wb_readback",
                evidence_digest=observer.canonical_digest([advert, when]))

        for case in ("repeat", "bid", "same_latest", "valid_ads", "yesterday"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                root = Path(tmp)
                runtime = ready.seed(root)
                self.scan(root, 19*60+17, bid=200)
                if case == "same_latest":
                    bid_fact(root, 202)
                with ready_publication.readonly(runtime.db_path) as db:
                    yesterday = read_day_evidence(db, day=DAY)
                    self.assertTrue(yesterday.campaign_roster)
                    before = read_day_evidence(db, day=TOMORROW)
                    self.assertFalse(before.campaign_roster)
                    self.assertEqual(bool(before.campaign_changes), case == "same_latest")
                ad = dict(source_key=ADS, column_date=TOMORROW, version=None, valid_response=False,
                          facts={}, fresh=False, response_complete=False, reason="source_evidence_missing_or_changed")
                if case == "valid_ads":
                    roster = AdsDatedRoster(TOMORROW, observer.SELLER, (201,), "independent",
                                            observer.canonical_digest([TOMORROW, 201]))
                    status, result = ad_report(TOMORROW, at=at, retained=roster)
                    ad = source_receipt(ADS, TOMORROW, [101], status, result, current=True)
                    self.assertTrue(ad["valid_response"] and ad["response_complete"])
                plan = capture(at=DAY+"T20:00:00Z")[0]
                plan.metadata["day_sources_v1"][TOMORROW] = {ADS: ad, "ads_bids": bids}
                finish = day_publication.finish_candidate

                def observe(*args, **kwargs):
                    # The material read is closed. Commit the new evidence before the Ready writer starts.
                    if case == "same_latest":
                        bid_fact(root, 203)  # Different witness at the same time for the same SKU.
                    else:
                        self.scan(root, (20 if case == "yesterday" else 21)*60+18, bid=250 if case == "bid" else 200)
                    return finish(*args, **kwargs)

                with (patch.object(day_publication, "finish_candidate", side_effect=observe) as prepared,
                      patch.object(day_source_reader, "read_campaign_evidence",
                                   wraps=day_source_reader.read_campaign_evidence) as campaigns,
                      patch.object(ready_publication, "replace_ready", wraps=ready_publication.replace_ready) as write):
                    if case == "repeat":
                        ready.save(runtime, plan, now=now)
                    else:
                        with self.assertRaisesRegex(ready_publication.ReadyPublicationConflict,
                                                    "^ready_material_input_changed:day_evidence$"):
                            ready.save(runtime, plan, now=now)
                    prepared.assert_called_once()
                    self.assertEqual(write.call_count, int(case == "repeat"))
                    if case == "repeat":
                        self.assertEqual({call.args[-1].isoformat() for call in campaigns.call_args_list}, {DAY})
                with ready_publication.readonly(runtime.db_path) as db:
                    current = read_day_evidence(db, day=TOMORROW)
                    self.assertEqual(bool(current.campaign_roster), case not in ("yesterday", "same_latest"))
                    if case == "same_latest":
                        self.assertNotEqual(current.version, before.version)
                    if case == "bid":
                        self.assertEqual(set(current.campaign_changes), {101})
                    else:
                        self.assertEqual(current.campaign_changes, before.campaign_changes)
                    self.assertEqual(read_day_evidence(db, day=DAY) == yesterday, case != "yesterday")
                    journal = db.execute("SELECT state FROM sheet_vitrina_v1_ready_publications").fetchall()
                    self.assertEqual([row[0] for row in journal], ["complete"] if case == "repeat" else [])
                    count = db.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_ready_snapshots").fetchone()[0]
                    self.assertEqual(count, int(case == "repeat"))
                if case != "repeat":
                    continue
                saved = runtime.load_sheet_vitrina_ready_snapshot(DAY)
                self.assertEqual(output(saved)[ADS]["campaign_roster_version"], yesterday.campaign_roster["version"])
                today = saved.metadata["day_sources_v1"][TOMORROW]
                self.assertFalse(today[ADS]["response_complete"])
                self.assertEqual(today["ads_bids"]["stale_nm_ids"], [])

    def test_change_between_intent_and_ready_rechecks_only_consumed_facts(self):
        from apps import ready_publication_smoke as ready
        from packages.application import ready_publication

        now = datetime.fromisoformat(DAY+"T21:14:57+00:00")
        for changed in (False, True):
            with self.subTest(changed=changed), TemporaryDirectory() as tmp:
                root = Path(tmp)
                runtime = ready.seed(root)
                self.scan(root, 19*60+17, bid=200)
                plan = capture(at=DAY+"T20:00:00Z")[0]
                plan.metadata["day_sources_v1"][TOMORROW] = {
                    "ads_bids": dict(version="original", changed_at={})}
                recorded = ready_publication.record_intent
                writes = []

                def after_intent(conn, **kwargs):
                    recorded(conn, **kwargs)
                    def between(sql):
                        if sql == "BEGIN IMMEDIATE" and not writes:
                            self.scan(root, 21*60+18, bid=250 if changed else 200)
                            writes.append(sql)
                    conn.set_trace_callback(between)

                with (patch.object(ready_publication, "record_intent", side_effect=after_intent) as intents,
                      patch.object(ready_publication, "replace_ready", wraps=ready_publication.replace_ready) as write):
                    if changed:
                        with self.assertRaisesRegex(ready_publication.ReadyPublicationConflict,
                                                    "^ready_material_input_changed:day_evidence$"):
                            ready.save(runtime, plan, now=now)
                    else:
                        ready.save(runtime, plan, now=now)
                    self.assertEqual(writes, ["BEGIN IMMEDIATE"])
                    intents.assert_called_once()
                    self.assertEqual(write.call_count, int(not changed))
                with ready_publication.readonly(runtime.db_path) as db:
                    self.assertEqual(bool(read_day_evidence(db, day=TOMORROW).campaign_changes), changed)
                    intents = db.execute("SELECT state,kind FROM sheet_vitrina_v1_ready_publications").fetchall()
                    self.assertEqual([tuple(row) for row in intents],
                                     [("prepared" if changed else "complete", "ready")])
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM sheet_vitrina_v1_ready_snapshots").fetchone()[0],
                                     int(not changed))

    def test_partial_registry_shape_keeps_positive_veto(self):
        from packages.application import day_ad_evidence
        root = Path(self.enterContext(TemporaryDirectory()))
        runtime = RegistryUploadDbBackedRuntime(root)
        self.scan(root, 10)
        observed = day_ad_evidence._observations

        def with_unbound_campaigns(*args):
            for row in observed(*args):
                yield (*row[:4], row[4] + 34, *row[5:])

        with patch.object(day_ad_evidence, "_observations", with_unbound_campaigns):
            partial = read_day_evidence(self.reader(runtime), day=DAY)
        self.assertFalse(partial.campaign_roster['complete'])
        self.assertTrue(partial.campaign_activity['201']['active'])
        self.assertTrue(partial.version)

    def test_real_reader_retained_dated_roster_and_current_unqualified_transport(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        runtime = RegistryUploadDbBackedRuntime(root)
        with closing(sqlite3.connect(runtime.db_path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
        plan, _, current = capture()
        document = AdsDatedRoster(DAY, observer.SELLER, (201,), "fixture-roster",
                                  observer.canonical_digest([observer.SELLER, DAY, 201]))
        _, _, strict = capture(retained=document)
        self.assertEqual(strict.kind, "success")

        def store(payload):
            runtime.save_temporal_source_slot_snapshot(source_key=ADS, snapshot_date=DAY,
                snapshot_role=spend.ROLE, captured_at=TOMORROW+"T01:00:00Z", payload=payload)

        def bind(db):
            return bind_material_inputs(plan, db, now=PIN, business_day=TOMORROW, book={},
                                        evidence_reader=read_day_evidence)

        store(asdict(strict))
        self.assertTrue(ev.Evidence(context(bind(self.reader(runtime)))).issue(ADS))
        self.scan(root, 10)
        pinned = self.reader(runtime)
        verified = bind(pinned)
        self.assertEqual(ev.Evidence(context(verified)).issue(ADS), "")
        self.assertTrue(output(verified)[ADS]["response_complete"])
        self.assertEqual(output(verified)[ADS]["transport_kind"], "incomplete")
        for change in ({"account_ref": "other"}, {"snapshot_date": TOMORROW}, {"campaign_ids": [202]},
                       {"evidence_digest": strict.diagnostics["source_digest"]}, {"evidence_digest": ""}):
            damaged = asdict(strict)
            damaged["diagnostics"]["dated_roster"].update(change)
            store(damaged)
            self.assertTrue(ev.Evidence(context(bind(self.reader(runtime)))).issue(ADS))
        store(asdict(current))
        self.assertTrue(ev.Evidence(context(bind(self.reader(runtime)))).issue(ADS))
        store(asdict(strict))
        at = DAY+"T20:30:00Z"  # Still the WB reporting date, already tomorrow in the bid registry.
        ChangeRegistryRepository(root).append_fact(fact_id="another-campaign", seller_id=observer.SELLER,
            account_scope=observer.ACCOUNT, target=target_identity("campaign", nm_id=101, advert_id=202),
            parameter_field="campaign_state", before_value="paused", after_value="active", observed_from=at,
            observed_to=at, proven_at=at, proof_kind="wb_readback", evidence_digest=observer.canonical_digest(at))
        fresh = self.reader(runtime)
        changed = read_day_evidence(fresh, day=DAY)
        self.assertTrue(changed.campaign_activity["202"]["active"])
        self.assertFalse(changed.campaign_roster["complete"])
        self.assertTrue(ev.Evidence(context(bind(fresh))).issue(ADS))
        self.assertEqual(output(bind(pinned)), output(verified))
        self.assertEqual(pinned.total_changes, 0)

    def test_sqlite_point_in_time_even_with_verified_sku_export(self):
        for zero in (False, True):
            root = Path(self.enterContext(TemporaryDirectory()))
            runtime = RegistryUploadDbBackedRuntime(root)
            plan, _, result = capture(zero=zero)
            with closing(sqlite3.connect(runtime.db_path)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
            self.scan(root, 10, complete=False)
            self.assertFalse(read_day_evidence(self.reader(runtime), day=DAY).campaign_roster)
            self.scan(root, 20)
            self.scan(root, 0, day=TOMORROW)
            pinned = self.reader(runtime)
            first = read_day_evidence(pinned, day=DAY)
            self.assertEqual(first.campaign_roster["members"], {"201": [101]})
            self.assertTrue(first.campaign_activity["201"]["active"])
            self.assertFalse(first.campaign_roster["complete"])
            with patch.dict(os.environ, SELLER_PORTAL_CANONICAL_SUPPLIER_ID="other"):
                self.assertFalse(read_day_evidence(pinned, day=DAY).campaign_roster)
            runtime.save_temporal_source_slot_snapshot(source_key=ADS, snapshot_date=DAY,
                snapshot_role=spend.ROLE, captured_at=TOMORROW+"T01:00:00Z", payload=asdict(result))
            with closing(sqlite3.connect(runtime.db_path)) as writer, writer:
                spend.ensure_schema(writer)
                raw = workbook([(101, 201, result.items[0].ads_sum)])
                info = dict(date_from=DAY, date_to=DAY, currency="RUB", seller_id=observer.SELLER,
                    scope="all_products_all_campaigns", source="wb_promotion_product_statistics",
                    export_id="fixture", received_at=CLOSED, sha256=spend.digest(raw))
                _, rows = spend.preview(writer, raw, info, observer.SELLER, datetime.fromisoformat(CLOSED),
                                        nm_id="101")
                writer.executemany(f"INSERT INTO {spend.TABLE} VALUES(?,?,?,?,?,?,?)", rows)
            self.assertEqual(read_day_evidence(pinned, day=DAY), first)
            self.assertEqual(pinned.total_changes, 0)
            fresh = self.reader(runtime)
            latest = read_day_evidence(fresh, day=DAY)
            self.assertIs(latest.campaign_activity["201"]["has_charges"], None if zero else True)
            self.assertIsNone(latest.campaign_activity["201"]["charges"])
            if not zero:
                self.assertNotEqual(first.version, latest.version)
            bound = bind_material_inputs(plan, fresh, now=PIN, business_day=TOMORROW, book={},
                                         evidence_reader=read_day_evidence)
            self.assertEqual(output(bound)[ADS]["campaign_roster_reason"], "campaign_day_roster_unproven")
            self.assertEqual(ev.Evidence(context(bound)).issue(ADS), "coverage_unknown")
            self.assertEqual(fresh.total_changes, 0)


if __name__ == "__main__":
    main()
