"""Offline process barriers around persisted cleaner, warehouse, Ready and History."""

import argparse
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
import multiprocessing
from pathlib import Path
import resource
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apps import sheet_vitrina_v1_cycle_wiring_smoke as wiring
from apps import search_cluster_cleaner_write_fixture as cleaner
from apps import warehouse_wb_initial_valuation_smoke as wh
from packages.application import warehouse_functional as warehouse
from packages.application.storage_registry import StoreRegistry


def send(pipe, label, **data):
    pipe.send((label, time.monotonic(), data))


def receive(pipe, label, timeout=100):
    if not pipe.poll(timeout):
        raise AssertionError("timeout awaiting " + label)
    received, stamp, data = pipe.recv()
    if received != label:
        raise AssertionError((label, received, data))
    return stamp, data


def run_cleaner(pipe, root, runtime, mode, split, network_timeout=20):
    try:
        fake = cleaner.FakeWB()
        # Second campaign has no candidates and is outside the operation.
        import copy

        fake.targets[12] = copy.deepcopy(fake.targets[11])
        fake.targets[12].update(stats=[], minus=["контроль"], active=[])
        if mode == "audit":
            for campaign in range(13, 23):
                fake.targets[campaign] = copy.deepcopy(fake.targets[11])
        with (
            fake.server() as url,
            patch.object(cleaner, "StoreRegistry", lambda _: StoreRegistry(runtime)),
            ExitStack() as trace_setup,
        ):
            f = cleaner.Fixture(root, url, fake)
            if split:
                import os

                os.environ["CLEANER_SERVICE_PROCESS"] = "1"
                from packages.application.search_cluster_cleaner_migration import (
                    shadow_import,
                    cutover,
                )
                from packages.application.search_cluster_cleaner_authority import (
                    CleanerAuthority,
                )

                with f.store.registry.session(
                    "operational", mode="rw", operation="fixture_actor"
                ) as db:
                    db.execute(
                        """INSERT INTO sheet_vitrina_v1_users(user_id,username,role,allowed_sections_json,
                                  password_hash,is_active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            "test-owner",
                            "owner",
                            "operator",
                            '["ads"]',
                            "fixture",
                            1,
                            wiring.STAMP,
                            wiring.STAMP,
                        ),
                    )
                    db.commit()
                shadow = shadow_import(f.store, f.guard, evidence="offline crossing")
                cutover(
                    f.store,
                    f.guard,
                    expected_shadow_digest=shadow["digest"],
                    evidence="offline crossing",
                )
                f.guard.activate(
                    account=f.account, generation="g1", evidence="offline crossing"
                )
                auth = CleanerAuthority(f.guard.directory, f.store)
                snapshot = auth.publish_catalog(f.account)
                assert any(
                    row["nm_id"] == 101 and not row["archived"]
                    for row in snapshot["items"]
                )
                auth.replace_permissions(
                    account=f.account,
                    generation="g1",
                    expected_revision=0,
                    actor="owner",
                    grants=[
                        dict(
                            target=f"{aid}:101",
                            rules_version=f.app.rules_version,
                            expires_at=time.time() + 3600,
                        )
                        for aid in fake.targets
                        if aid != 12
                    ],
                )
            operational_write_attempts = []
            real_session = StoreRegistry.session
            @contextmanager
            def trace_session(registry, store, **options):
                if store == 'operational' and options.get('mode') == 'rw':
                    operational_write_attempts.append(options.get('operation'))
                    if split:
                        raise AssertionError('cleaner attempted operational write: ' + str(options.get('operation')))
                with real_session(registry, store, **options) as connection:
                    yield connection
            # Administrative fixture setup is finished. Instrument the real
            # registry boundary for every subsequent cleaner runtime connection.
            trace_setup.enter_context(patch.object(StoreRegistry, 'session', trace_session))
            with f.store.read() as c:
                path = c.execute("pragma database_list").fetchone()[2]
            send(pipe, "ready", file=path)
            if mode == "idle":
                receive(pipe, "finish")
                return
            later_campaign = fake.targets.pop(22) if mode == "audit" else None
            first = f.start()
            accepted_at = time.monotonic()
            send(pipe, "queued", run_id=first)
            receive(pipe, "go")

            def hook(stage, operation):
                if stage == "before_commit" and mode == "cleaner_tx":
                    send(pipe, "held", operation=operation)
                    receive(pipe, "release")

            if mode in ("wb_delay", "combined"):
                # Keep the synthetic HTTP reply held through the full 27 s
                # publication budget and the post-publication checks.
                f.source.timeout = network_timeout
                original = fake.response

                def response(method, path, body):
                    result = original(method, path, body)
                    if path.endswith("/set-minus"):
                        send(pipe, "held", effects=len(fake.writes))
                        receive(pipe, "release")
                    return result

                fake.response = response
            with f.worker(hook=hook) as (worker, _, __):
                result = worker.tick()
            effects = list(fake.writes)
            expected_targets = set(fake.targets) - {12}
            assert {row["advert_id"] for row in effects} == expected_targets
            assert len(effects) == len(expected_targets)
            assert all(
                sorted(fake.targets[aid]["minus"])
                == sorted([" Старое исключение  ", "OLD", cleaner.Q1, cleaner.Q2])
                for aid in expected_targets
            )
            assert fake.targets[12]["minus"] == ["контроль"]
            delivery = {}
            runs = [first]
            if mode == "audit":
                from packages.application.search_cluster_cleaner_audit_transport import (
                    audit_status,
                    deliver_audit,
                )

                assert split, 'audit scenario requires the separate authoritative owner'
                status = audit_status(f.store)
                assert status['mode'] == 'local' and status['pending'] == 0
                with f.store.audit_source() as db:
                    assert db is not None
                    retained = db.execute('SELECT count(*) FROM cleaner_audit_outbox').fetchone()[0]
                assert retained == 2 * len(expected_targets)
                send(pipe, "backlog", pending=0, retained_events=retained)
                receive(pipe, "deliver")
                # Calling the obsolete deliverer while warehouse owns its real
                # writer is a read-only no-op; there is no runtime export debt.
                attempt = deliver_audit(f.store)
                assert attempt['mode'] == 'local' and attempt['delivered'] == 0
                assert audit_status(f.store)['pending'] == 0
                fake.targets[22] = later_campaign
                second = f.start()
                assert second != first
                runs.append(second)
                with f.worker() as (worker, _, __):
                    second_result = worker.tick()
                assert len(fake.writes) == len(effects) + 1, second_result
                assert fake.writes[-1]['advert_id'] == 22
                assert sorted(fake.targets[22]['minus']) == sorted(
                    [' Старое исключение  ', 'OLD', cleaner.Q1, cleaner.Q2]
                )
                effects = list(fake.writes)
                with f.store.audit_source() as db:
                    total_retained = db.execute('SELECT count(*) FROM cleaner_audit_outbox').fetchone()[0]
                assert total_retained == retained + 2
                send(pipe, 'busy', initial_retained_events=retained,
                     total_retained_events=total_retained, pending=0,
                     additional_effects=1, original_run=first, additional_run=second)
                receive(pipe, 'retry')
                # The product source API owns this read snapshot. Its receipt
                # cursor and all items/facts committed in the same physical DB.
                with f.store.audit_source() as db:
                    receipts = [v[0] for v in db.execute('SELECT sequence FROM cleaner_audit_outbox ORDER BY sequence')]
                    committed = db.execute('SELECT committed_sequence FROM cleaner_audit_authority').fetchone()[0]
                    facts = db.execute("SELECT count(*) FROM change_registry_facts WHERE target_kind='search_cluster'").fetchone()[0]
                assert receipts == list(range(1, total_retained + 1))
                assert committed == total_retained and facts == total_retained
                assert len(fake.writes) == len(effects)
                with f.store.registry.session('operational', mode='ro', operation='fixture_common_unchanged') as db:
                    common_receipts = db.execute('SELECT count(*) FROM cleaner_audit_inbox').fetchone()[0]
                    common_facts = db.execute("SELECT count(*) FROM change_registry_facts WHERE target_kind='search_cluster'").fetchone()[0]
                assert common_receipts == common_facts == 0
                delivery = dict(mode='local', pending=0, retained_events=total_retained,
                    initial_retained_events=retained, sent_while_warehouse_held=1,
                    facts=facts, receipts=receipts, committed_sequence=committed,
                    common_receipts=common_receipts, common_facts=common_facts)
            dispatch_counts = [row["dispatch_count"] for row in f.rows("cleaner_write_operations")]
            assert dispatch_counts == [1] * len(effects)
            send(
                pipe,
                "done",
                effects=effects,
                audit=delivery,
                operational_write_attempts=operational_write_attempts,
                audit_source=f.store.audit_source_descriptor() if split else {'mode': 'legacy'},
                control=fake.targets[12]["minus"],
                methods=[(m, p) for m, p, _ in fake.calls],
                catalog=(
                    {
                        "version": snapshot["catalog_version"],
                        "age_at_completion_s": round(
                            time.time() - snapshot["published_at"], 4
                        ),
                    }
                    if split
                    else None
                ),
                result=result["state"],
                count=dispatch_counts[0],
                dispatch_counts=dispatch_counts,
                run_ids=runs,
                oldest_run_elapsed_s=round(time.monotonic() - accepted_at, 4),
            )
    except BaseException:
        traceback.print_exc()
        send(pipe, "error", error=traceback.format_exc())
        raise


def run_complaints(pipe, runtime):
    from apps import feedbacks_complaints_isolation_smoke as complaint

    try:
        with complaint.simulator() as (base, effects):
            block = complaint.fixture(runtime, base)
            queue = complaint.dispatch.ComplaintDispatch(runtime)
            jobs = [
                block.submit_selected(
                    complaint.body(f"joint-{n}", f"joint-request-{n}")
                )["run_id"]
                for n in (1, 2)
            ]
            assert queue.status()["pending"] == 2
            retained_age = []

            def pause_after_effect(identity):
                if identity == "joint-1":
                    send(
                        pipe,
                        "effects_pending",
                        effects=list(effects),
                        queued=queue.status()["pending"],
                    )
                    receive(pipe, "continue")
                    retained_age.append(queue.status()["oldest_age_seconds"])

            with complaint.dom_transport(base, runtime, after_post=pause_after_effect):
                complaint.dispatch.drain(runtime)
            assert effects == ["joint-1", "joint-2"] and queue.status()["pending"] == 0
            send(
                pipe,
                "settled",
                jobs=jobs,
                effects=effects,
                queue_pending=0,
                oldest_seconds_at_resume=round(retained_age[0], 4),
            )
    except BaseException:
        send(pipe, "error", error=traceback.format_exc())
        raise


def keep_wal(pipe, path):
    # Native edition fixtures require the WAL family to persist while the
    # other processes open/close independent SQLite handles.
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        db.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        send(pipe, "pinned")
        receive(pipe, "finish", 150)


def publish_warehouse(pipe, folder):
    try:
        from packages.application.registry_upload_db_backed_runtime import (
            RegistryUploadDbBackedRuntime,
        )

        runtime = RegistryUploadDbBackedRuntime(runtime_dir=folder)
        block = warehouse.WarehouseFunctionalBlock(
            runtime=runtime, timestamp_factory=lambda: wh.NOW
        )
        verify_version = warehouse._verify_version

        def barrier(conn, **kw):
            verify_version(conn, **kw)
            assert conn.in_transaction and Path(
                conn.execute("pragma database_list").fetchone()[2]
            ).samefile(runtime.db_path)
            send(pipe, "written", version=kw["version_id"])
            receive(pipe, "commit")

        with patch(
            "packages.application.wb_initial_fbs_cost_sources.capture",
            return_value=wh.basis(block._active_version_id()),
        ):
            plan = block._build_plan(kind="hourly_wb_sync", wb_payload=wh.payload())
            with patch.object(warehouse, "_verify_version", barrier):
                result = block.apply_plan(
                    plan, confirm_fingerprint=plan["plan_fingerprint"]
                )
        cols = (
            "warehouse_key",
            "nm_id",
            "quantity",
            "capital_rub",
            "known_capital_rub",
            "wac_rub",
        )
        send(
            pipe,
            "published",
            balances=[[r.get(k) for k in cols] for r in result["balances"]],
            documents=plan["movement_documents"],
            events=plan["new_events"],
            status=result["wb_valuation"]["status"],
        )
    except BaseException:
        traceback.print_exc()
        send(pipe, "error", error=traceback.format_exc())
        raise


def checksum(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def published(entry):
    runtime = entry.runtime
    dates = [*wiring.OLD, "2026-04-19"]
    ready = {}
    for day in dates:
        data = runtime.load_sheet_vitrina_ready_snapshot(day)
        ready[day] = [
            [s.header, s.rows] for s in data.sheets if s.sheet_name == "DATA_VITRINA"
        ]
        assert ready[day]
    hist = entry.history_store
    edition = hist.edition()
    history = {}
    zeros = missing = 0
    for day, ident in sorted(edition["days"].items()):
        with closing(
            hist._open_day(hist.root / "objects" / (ident + ".sqlite3"))
        ) as conn:
            cells = [
                [key, json.loads(zlib.decompress(raw))]
                for key, raw in conn.execute(
                    "SELECT row_id,payload FROM cells ORDER BY row_id"
                )
            ]
        history[day] = checksum(cells)
    for sheets in ready.values():
        for header, rows in sheets:
            for row in rows:
                for v in row[2:]:
                    if v in (None, ""):
                        missing += 1
                    if type(v) in (int, float) and v == 0:
                        zeros += 1
    return dict(
        ready={d: checksum(v) for d, v in ready.items()},
        history=history,
        cells=sum(len(v[0][1]) for v in ready.values()),
        zeros=zeros,
        missing=missing,
    )


def run(mode, split):
    case = wiring.WiringTests()
    stamps = {}
    warehouse_proof = {}
    cleaner_result = {}
    complaint_result = {}
    with ExitStack() as cleanup:
        from datetime import datetime

        class FinanceClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (
                    wiring.NOW.astimezone(tz) if tz else wiring.NOW.replace(tzinfo=None)
                )

        cleanup.enter_context(
            patch("packages.adapters.wb_finance_api.datetime", FinanceClock)
        )
        cleanup.callback(case.doCleanups)
        import copy

        bundle = copy.deepcopy(wiring.closed_fixture.FIXTURE_BUNDLE)
        next(row for row in reversed(bundle["config_v2"]) if row["enabled"])[
            "nm_id"
        ] = 101
        cleanup.enter_context(
            patch.object(wiring.closed_fixture, "FIXTURE_BUNDLE", bundle)
        )
        case.setUp()
        fixture_directories = [case.case.root]
        free_before = shutil.disk_usage(case.case.root).free
        entry = wiring.FixedDomainEntry(case.case)
        runtime = entry.runtime
        ctx = multiprocessing.get_context("spawn")
        guardian, child_end = ctx.Pipe()
        keeper = ctx.Process(target=keep_wal, args=(child_end, runtime.db_path))
        keeper.start()
        child_end.close()
        receive(guardian, "pinned")

        def unpin():
            send(guardian, "finish")
            keeper.join(5)
            guardian.close()
            keeper.close()

        cleanup.callback(unpin)
        block = warehouse.WarehouseFunctionalBlock(
            runtime=runtime, timestamp_factory=lambda: wh.DAY + "T09:00:00Z"
        )
        wh.seed(block)
        proc = None
        if mode != "off":
            parent, child = ctx.Pipe()
            box = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
            fixture_directories.append(box)
            proc = ctx.Process(
                target=run_cleaner,
                args=(child, box, runtime.runtime_dir, mode, split),
                kwargs={"network_timeout": 90}
                if mode in {"wb_delay", "combined"}
                else {},
            )
            proc.start()
            child.close()

            def stop():
                if proc.is_alive():
                    proc.terminate()
                proc.join(5)
                parent.close()
                proc.close()

            cleanup.callback(stop)
            _, info = receive(parent, "ready")
            assert (Path(info["file"]).samefile(runtime.db_path)) == (not split)
            if mode != "idle":
                _, q = receive(parent, "queued")
        if mode == "combined":
            complaint_parent, complaint_child = ctx.Pipe()
            cp = ctx.Process(
                target=run_complaints, args=(complaint_child, runtime.runtime_dir)
            )
            cp.start()
            complaint_child.close()

            def stop_complaints():
                if cp.is_alive():
                    cp.terminate()
                cp.join(5)
                cp.close()
                complaint_parent.close()

            cleanup.callback(stop_complaints)
            stamps["complaint_held"], initial_queue = receive(
                complaint_parent, "effects_pending"
            )
            assert initial_queue["queued"] == 2

        def do_warehouse(store, receipt, fbs):
            wh_parent, wh_child = ctx.Pipe()
            wh_proc = ctx.Process(
                target=publish_warehouse, args=(wh_child, runtime.runtime_dir)
            )
            wh_proc.start()
            wh_child.close()
            try:
                stamps["warehouse_writes_uncommitted"], version = receive(
                    wh_parent, "written"
                )
                if mode == "audit":
                    send(parent, "deliver")
                    stamps["receiver_busy_and_new_effect"], during_write = receive(
                        parent, "busy", 5
                    )
                    assert during_write["additional_effects"] == 1
                    assert (
                        during_write["initial_retained_events"] == 20
                        and during_write["total_retained_events"] == 22
                        and during_write["pending"] == 0
                    )
                if mode == "warehouse_tx":
                    send(parent, "go")
                    if split:
                        stamps["cleaner_done"], details = receive(parent, "done", 20)
                        cleaner_result.update(details)
                    else:
                        if parent.poll(1):
                            raise AssertionError(
                                ("unexpected monolith response", parent.recv())
                            )
                        stamps["blocked_until"] = time.monotonic()
                send(wh_parent, "commit")
                stamps["warehouse_committed"], details = receive(wh_parent, "published")
                if mode == "audit":
                    send(parent, "retry")
                warehouse_proof.update(details)
                wh_proc.join(5)
                assert wh_proc.exitcode == 0
            finally:
                if wh_proc.is_alive():
                    wh_proc.terminate()
                    wh_proc.join(5)
                wh_proc.close()
                wh_parent.close()
            if mode in ("active", "warehouse_tx", "audit") and not cleaner_result:
                stamps["cleaner_done"], details = receive(parent, "done")
                cleaner_result.update(details)
            return wiring.FixedDomainEntry._cycle_warehouse(entry, store, receipt, fbs)

        entry._cycle_warehouse = do_warehouse
        if mode == "audit":
            send(parent, "go")
            _, backlog = receive(parent, "backlog")
        if mode in ("cleaner_tx", "wb_delay", "active", "combined"):
            send(parent, "go")
            if mode != "active":
                stamps["held"], _ = receive(parent, "held")
        initial = time.monotonic()
        orig = entry._cycle_publish_ready

        def publish(*args, **kw):
            result = orig(*args, **kw)
            stamps["ready_committed"] = time.monotonic()
            return result

        entry._cycle_publish_ready = publish
        result = case.execute(entry)
        stamps["history_committed"] = time.monotonic()
        evidence = published(entry)
        if mode == "combined":
            assert not complaint_parent.poll(0.01)
            send(complaint_parent, "continue")
            stamps["complaints_settled"], complaint_result = receive(
                complaint_parent, "settled"
            )
            cp.join(5)
            assert cp.exitcode == 0
        if mode in ("cleaner_tx", "wb_delay", "combined"):
            if parent.poll(0.01):
                raise AssertionError(
                    ("cleaner completed before barrier release", parent.recv())
                )
            send(parent, "release")
            stamps["cleaner_done"], details = receive(parent, "done")
            cleaner_result.update(details)
        if mode == "idle":
            send(parent, "finish")
        if proc:
            proc.join(10)
            assert proc.exitcode == 0
        rss = resource.getrusage(resource.RUSAGE_SELF)
        return dict(
            mode=mode,
            split=split,
            status=result["status"],
            published=evidence,
            warehouse=warehouse_proof,
            cleaner=cleaner_result,
            complaints=complaint_result,
            relative_s={k: round(v - initial, 4) for k, v in stamps.items()},
            cpu_s=round(rss.ru_utime + rss.ru_stime, 3),
            rss_bytes=rss.ru_maxrss * (1024 if sys.platform.startswith("linux") else 1),
            disk_bytes=sum(
                v.stat().st_size
                for directory in fixture_directories
                for v in directory.rglob("*")
                if v.is_file()
            ),
            free_before_bytes=free_before,
            free_after_bytes=shutil.disk_usage(case.case.root).free,
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "mode",
        choices=[
            "off",
            "idle",
            "active",
            "warehouse_tx",
            "cleaner_tx",
            "wb_delay",
            "audit",
            "combined",
        ],
    )
    p.add_argument("--split", action="store_true")
    args = p.parse_args()
    print(json.dumps(run(args.mode, args.split), ensure_ascii=False, sort_keys=True))
