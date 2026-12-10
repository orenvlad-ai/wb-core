"""Offline archive/export/registry migration safety smoke. No external network."""
from __future__ import annotations

import base64
from contextlib import redirect_stdout
import io
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.change_registry_source_acquisition_smoke import FakeAdsSource, FakePricesSource, _detail
from packages.adapters.wb_campaign_details import confirmed_rows
from packages.application.change_registry import ChangeRegistryRepository, canonical_digest
from packages.application.change_registry_baseline_engine import ChangeRegistryBaselineEngine
from packages.application.change_registry_observer import ChangeRegistryObserver
from packages.application.change_registry_source_acquisition import ChangeRegistrySourceAcquirer
from packages.application.wb_terminal_campaign_archive import (
    TerminalArchiveError, export_terminal_archive, load_terminal_archive,
)

SELLER = "seller-archive-test"
SCOPE = "seller-portal-primary"
NOW = "2026-12-10T10:00:00Z"


def count_payload():
    return {"all": 3, "adverts": [
        {"type": 8, "status": 9, "count": 1, "advert_list": [{"advertId": 1, "changeTime": NOW}]},
        {"type": 8, "status": 7, "count": 1, "advert_list": [{"advertId": 2, "changeTime": NOW}]},
        {"type": 6, "status": 7, "count": 1, "advert_list": [{"advertId": 3, "changeTime": NOW}]},
    ]}


class Source(FakeAdsSource):
    campaign_version = "v2"
    def __init__(self, count=None, details=None, *, version="v2"):
        terminal = _detail(2, [102])
        terminal["status"] = 7
        terminal["settings"]["placements"]["recommendations"] = False
        super().__init__(count or count_payload(), details if details is not None else {1: _detail(1, [101]), 2: terminal})
        self.campaign_version = version
        self.count_calls = 0
        self.count_after = None
        self.missing_metadata = True
        self.invalid_ids = []
        self.token_seller = SELLER
        self.read_overrides = []

    def _runtime(self):
        body = base64.urlsafe_b64encode(json.dumps({"sid": self.token_seller}).encode()).decode().rstrip("=")
        return SimpleNamespace(token="header." + body + ".signature", base_url="https://advert-api.wildberries.ru")

    def fetch_campaign_count(self):
        self.count_calls += 1
        if self.count_calls > 1 and self.count_after is not None:
            return deepcopy(self.count_after)
        return super().fetch_campaign_count()

    def fetch_adverts(self, advert_ids, **kwargs):
        result = super().fetch_adverts(advert_ids, **kwargs)
        if self.read_overrides:
            result = {"adverts": self.read_overrides.pop(0)}
        if self.campaign_version == "v3" and self.missing_metadata:
            result["missing_ids"] = sorted(set(advert_ids) - set(self.details) - set(self.invalid_ids))
            result["invalid_ids"] = self.invalid_ids
        return result


    def fetch_confirmed_adverts(self, advert_ids, *, statuses=None):
        first = self.fetch_adverts(advert_ids, statuses=statuses)
        second = self.fetch_adverts(advert_ids, statuses=statuses)
        if not self.missing_metadata:
            return {"adverts": second["adverts"]}
        return confirmed_rows(first, second)


def acquire(source, archive=None, now=NOW):
    return ChangeRegistrySourceAcquirer(seller_id=SELLER, account_scope=SCOPE,
        prices_source=FakePricesSource({}), ads_source=source, terminal_archive_path=archive,
        sleep_fn=lambda _: None, now_fn=lambda: now).acquire()


def expect_error(call):
    try:
        call()
    except TerminalArchiveError:
        return
    raise AssertionError("expected archive rejection")


def main():
    env = {"SELLER_PORTAL_CANONICAL_SUPPLIER_ID": SELLER, "CHANGE_REGISTRY_ACCOUNT_SCOPE": SCOPE}
    with TemporaryDirectory(prefix="wb-terminal-archive-") as temporary, patch.dict(os.environ, env):
        root = Path(temporary)
        source = Source()
        export = lambda src=source: export_terminal_archive(source=src, seller_id=SELLER, account_scope=SCOPE,
            directory=root / "archives", now_fn=lambda: NOW, sleep_fn=lambda _: None)
        archive = export()
        assert source.count_calls == 2 and source.detail_calls == [[2]] and source.write_calls == 0
        assert archive.stat().st_mode & 0o222 == 0
        assert export() == archive  # create-if-absent identity never replaces
        data = load_terminal_archive(archive, seller_id=SELLER, account_scope=SCOPE)
        assert [row["advert_id"] for row in data["records"]] == [2, 3]
        assert data["records"][1]["trust"] == "legacy_count_only"
        assert source._runtime().token not in archive.read_text()
        expect_error(lambda: load_terminal_archive(archive, seller_id="other-seller", account_scope=SCOPE))
        wrong_token = Source(); wrong_token.token_seller = "other-seller"
        expect_error(lambda: export(wrong_token))
        assert wrong_token.count_calls == 0  # reject binding before network boundary
        broken = Source(details={1: _detail(1, [101])})
        expect_error(lambda: export(broken))
        assert len(list((root / "archives").glob("*.json"))) == 1
        changed = Source(); changed.count_after = count_payload()
        changed.count_after["adverts"][1]["advert_list"][0]["changeTime"] = "2026-12-10T10:01:00Z"
        expect_error(lambda: export(changed))
        assert len(list((root / "archives").glob("*.json"))) == 1
        invalid_count = Source(); invalid_count.count_payload["all"] = 99
        expect_error(lambda: export(invalid_count))
        # Export AND readback reject malformed membership even with valid hashes.
        invalid_memberships = (
            [{"nm_id": 102}, {"nm_id": 102}],  # duplicate
            [{"nm_id": 102}, {}],  # never silently keep the valid row
            [{"nm_id": True}], [], None, [{"nm_id": 0}], [{"nm_id": "102"}],
            [{"nm_id": 102, "nmId": 103}], [{"nm_id": 102, "nmId": 102}],
            [{"nm_id": 102}, None],
        )
        invalid_directory = root / "invalid-readback"
        invalid_directory.mkdir()
        for membership in invalid_memberships:
            bad_membership = Source()
            bad_membership.details[2]["nm_settings"] = deepcopy(membership)
            expect_error(lambda: export(bad_membership))
            sealed = deepcopy(data)
            record = sealed["records"][0]
            record["v2_detail"]["nm_settings"] = deepcopy(membership)
            record["v2_detail_digest"] = canonical_digest(record["v2_detail"])
            sealed.pop("archive_digest")
            sealed["archive_digest"] = canonical_digest(sealed)
            invalid_path = invalid_directory / (sealed["archive_digest"].split(":", 1)[1] + ".json")
            invalid_path.write_text(json.dumps(sealed))
            expect_error(lambda: load_terminal_archive(invalid_path, seller_id=SELLER, account_scope=SCOPE))
        assert len(list((root / "archives").glob("*.json"))) == 1
        multi = Source()
        multi.details[2]["nm_settings"] = [{"nm_id": 102}, {"nmId": 103}]
        multi_path = export_terminal_archive(source=multi, seller_id=SELLER, account_scope=SCOPE,
            directory=root / "multi", now_fn=lambda: NOW, sleep_fn=lambda _: None)
        multi_archive = load_terminal_archive(multi_path, seller_id=SELLER, account_scope=SCOPE)
        assert len(multi_archive["records"][0]["v2_detail"]["nm_settings"]) == 2
        assert multi_archive["records"][1]["trust"] == "legacy_count_only"
        # No endpoint swap can silently turn non-returned/invalid current IDs into history.
        v3 = Source(details={1: _detail(1, [101])}, version="v3")
        snapshot = acquire(v3, archive)
        ads = snapshot["sources"]["ads"]
        assert snapshot["joint_complete"] is True and ads["counts"]["detail_campaigns"] == 1
        assert ads["counts"]["historical_campaigns"] == 1 and ads["counts"]["covered_campaigns"] == 3
        historical = next(row for row in ads["campaigns"] if row["advert_id"] == 2)
        assert historical["historical_only"] and historical["bids"] == []
        assert not any(key in historical for key in ("campaign_state", "payment_model", "mapping"))
        assert ads["sources"]["detail"]["endpoint"] == "/api/advert/v3/adverts"
        assert not acquire(v3)["joint_complete"]
        no_metadata = Source(details={1: _detail(1, [101])}, version="v3"); no_metadata.missing_metadata = False
        assert not acquire(no_metadata, archive)["joint_complete"]
        invalid = Source(details={1: _detail(1, [101])}, version="v3"); invalid.invalid_ids = [2]
        assert not acquire(invalid, archive)["joint_complete"]
        missing_active = Source(details={}, version="v3")
        assert not acquire(missing_active, archive)["joint_complete"]
        drifted = Source(details={1: _detail(1, [101])}, version="v3")
        drifted.count_payload["adverts"][1]["advert_list"][0]["changeTime"] = "2026-12-10T10:01:00Z"
        assert not acquire(drifted, archive)["joint_complete"]
        # Roster growth with a live new terminal does not stale the sealed archive.
        growing = Source(details={1: _detail(1, [101]), 4: _detail(4, [104])}, version="v3")
        growing.details[4]["status"] = 7
        growing.count_payload["all"] += 1
        growing.count_payload["adverts"][1]["count"] += 1
        growing.count_payload["adverts"][1]["advert_list"].append({"advertId": 4, "changeTime": NOW})
        assert acquire(growing, archive)["joint_complete"]
        # A formerly archived tuple may change if a fresh detail now proves it.
        refreshed = Source(version="v3")
        refreshed.count_payload["adverts"][1]["advert_list"][0]["changeTime"] = "2026-12-10T10:01:00Z"
        assert acquire(refreshed, archive)["joint_complete"]
        race = Source(details={1: _detail(1, [101])}, version="v3")
        race.count_after = count_payload()
        race.count_after["adverts"][1]["advert_list"][0]["changeTime"] = "2026-12-10T10:01:00Z"
        assert not acquire(race, archive)["joint_complete"]
        # Disabled v3 placement is inapplicable even if an old bid value survives.
        legacy = acquire(Source())
        fresh = acquire(Source(version="v3"), archive)
        def disabled_bid(snap):
            campaign = next(row for row in snap["sources"]["ads"]["campaigns"] if row["advert_id"] == 2)
            return next(row for row in campaign["bids"] if row["placement"] == "recommendations")["bid_minor"]
        assert disabled_bid(legacy)["status"] == "exact"
        assert disabled_bid(fresh)["status"] == "inapplicable"
        # Full v2 checkpoint -> archive -> current v3: no false external facts.
        for first_archived in (False, True):
            runtime = root / ("first-archive" if first_archived else "transition")
            ChangeRegistryRepository(runtime).initialize_schema()
            engine = ChangeRegistryBaselineEngine(runtime_dir=runtime, seller_id=SELLER, account_scope=SCOPE)
            engine.ingest(acquire(v3 if first_archived else Source(), archive,
                                  now="2026-12-10T11:00:00Z"))
            receipt = engine.ingest(acquire(v3, archive, now="2026-12-10T12:00:00Z"))
            assert receipt["completeness_status"] == "complete" and receipt["fact_ids"] == []
            with sqlite3.connect(runtime / "registry_upload_runtime.sqlite3") as connection:
                rows = connection.execute("SELECT observation_status, value_kind, health_code FROM change_registry_observation_values WHERE checkpoint_id=? AND advert_id=2", (receipt["checkpoint_id"],)).fetchall()
                assert rows and all(row == ("inapplicable", "missing", "historical_terminal_not_current") for row in rows)
            receipt = engine.ingest(acquire(Source(version="v3"), archive, now="2026-12-10T13:00:00Z"))
            assert receipt["fact_ids"] == []
            rollback = engine.ingest(acquire(Source(), archive, now="2026-12-10T14:00:00Z"))
            assert rollback["completeness_status"] == "complete" and rollback["fact_ids"] == []
        transient_runtime = root / "transient"
        ChangeRegistryRepository(transient_runtime).initialize_schema()
        engine = ChangeRegistryBaselineEngine(runtime_dir=transient_runtime, seller_id=SELLER, account_scope=SCOPE)
        engine.ingest(acquire(Source(), archive, now="2026-12-10T14:00:00Z"))
        unstable = Source(version="v3")
        changed_row = _detail(1, [101]); changed_row["nm_settings"][0]["bids_kopecks"]["search"] = 999
        unstable.read_overrides = [[changed_row, unstable.details[2]], [unstable.details[1], unstable.details[2]]]
        transient = acquire(unstable, archive, now="2026-12-10T15:00:00Z")
        assert not transient["joint_complete"]
        receipt = engine.ingest(transient)
        assert receipt["completeness_status"] == "partial" and receipt["fact_ids"] == []
        # The observer publishes coverage separately, with dated archive provenance.
        observer_runtime = root / "observer"
        observer = ChangeRegistryObserver(observer_runtime, seller_id=SELLER, account_scope=SCOPE,
            acquirer_factory=lambda: SimpleNamespace(acquire=lambda: acquire(v3, archive)), now_fn=lambda: NOW)
        observer.initialize_schema()
        job = observer.run(trigger_kind="manual", requested_by="archive-smoke")
        assert job["events"][-1]["state"] == "complete"
        with sqlite3.connect(observer_runtime / "registry_upload_runtime.sqlite3") as connection:
            expected, observed, summary = connection.execute("SELECT expected_count, observed_count, summary_json FROM change_registry_checkpoint_source_manifests WHERE source_name='ads'").fetchone()
        assert expected == observed == 3
        summary = json.loads(summary)
        assert summary["counts"]["detail_campaigns"] == 1 and summary["counts"]["historical_campaigns"] == 1
        assert summary["historical_archive"]["archive_digest"] == data["archive_digest"]
        # Exercise the actual CLI with mocked HTTP, including pinned v2 under a v3 environment.
        from apps.wb_terminal_campaign_archive import main as cli_main
        from packages.adapters.wb_promotion import HttpBackedWbPromotionSource
        http_calls = []
        cli_fixture = Source()
        def request_json(self, *, method, url, **kwargs):
            http_calls.append((method, url))
            if url.endswith("/adv/v1/promotion/count"):
                return cli_fixture.fetch_campaign_count()
            assert "/api/advert/v2/adverts?" in url
            return {"adverts": [cli_fixture.details[2]]}
        cli_env = {**env, "WB_API_TOKEN": source._runtime().token,
                   "WB_ADVERT_API_BASE_URL": "https://advert-api.wildberries.ru", "WB_CAMPAIGN_DETAILS_VERSION": "v3"}
        with patch.dict(os.environ, cli_env), patch.object(HttpBackedWbPromotionSource, "_request_json", request_json), patch("time.sleep"):
            output = io.StringIO()
            with patch.object(sys, "argv", ["archive", "export", "--directory", str(root / "cli")]), redirect_stdout(output):
                assert cli_main() == 0
            cli_result = json.loads(output.getvalue())
            assert cli_result["status"] == "verified" and cli_result["completed_campaigns"] == 2
            with patch.object(sys, "argv", ["archive", "readback", "--archive", cli_result["archive_path"]]), redirect_stdout(io.StringIO()):
                assert cli_main() == 0
        assert len(http_calls) == 3 and all(method == "GET" for method, _ in http_calls)
        # Corruption cannot be consumed even if the JSON remains valid.
        archive.chmod(0o600)
        payload = json.loads(archive.read_text()); payload["seller_id"] = "tampered"
        archive.write_text(json.dumps(payload))
        expect_error(lambda: load_terminal_archive(archive, seller_id=SELLER, account_scope=SCOPE))
        assert not acquire(v3, archive)["joint_complete"]
    print("wb_terminal_campaign_archive_smoke: OK")


if __name__ == "__main__":
    main()
