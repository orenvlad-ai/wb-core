#!/usr/bin/env python3
"""Loopback WB, disposable DBs: authoritative history and zero operational writers."""
from contextlib import contextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.search_cluster_cleaner_write_fixture import fixture, hold_fixture_rollback_window
from apps.search_cluster_cleaner_separation_smoke import split, common_count, Crash
from packages.application.search_cluster_cleaner_migration import localize, rollback, shadow_import, cutover
from packages.application.search_cluster_cleaner_audit_transport import audit_status, deliver_audit, require_dispatch_capacity
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.search_cluster_cleaner_writer import CleanerReadback
from packages.application.change_registry import ChangeRegistryRepository
from packages.contracts.search_cluster_cleaner import CleanerError, Target


class LocalRepository(ChangeRegistryRepository):
    def __init__(self, store):
        super().__init__(store.registry.runtime_dir)
        self.store = store

    @contextmanager
    def _transaction(self, operation):
        with self.store.audit_source_transaction() as c:
            assert c is not None
            yield c


class AuthorityChecks(unittest.TestCase):
    def test_first_runtime_open_preserves_registered_legacy_schema_until_shadow(self):
        from packages.application import change_registry_search_cluster as domain, dependency_proof as proof
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        with fixture() as f:
            runtime = RegistryUploadDbBackedRuntime(f.store.registry.runtime_dir)
            runtime.list_cost_price_dataset_versions()
            optional = {domain.PAYLOAD_TABLE, domain.CHUNKS_TABLE}

            def optional_rows(c):
                return {r[0] for r in c.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name IN (?,?)", tuple(optional))}

            with closing(sqlite3.connect(f.store.path)) as c:
                for table in optional:
                    c.execute(f'DROP TABLE "{table}"')
                proof.install_dependency_revisions(c)
                c.commit()
                proof.DependencyProof(c)
            # Normal cold HTTP bootstrap, followed by a second supported public
            # registry initializer, before the administrative transfer.
            runtime.list_cost_price_dataset_versions()
            ChangeRegistryRepository(f.store.registry.runtime_dir).initialize_schema()
            with closing(sqlite3.connect(f.store.path)) as c:
                proof.DependencyProof(c)
                self.assertEqual(optional_rows(c), set())
                c.execute('CREATE TABLE unrelated_uncovered_fixture(k INTEGER)')
            with self.assertRaises(CleanerError) as rejected:
                shadow_import(f.store, f.guard, evidence='0252 upgrade')
            self.assertEqual(rejected.exception.code, 'migration_dependency_schema')
            with closing(sqlite3.connect(f.store.path)) as c:
                self.assertEqual(optional_rows(c), set())
                self.assertIsNone(c.execute(f'SELECT 1 FROM "{proof.REVISIONS}" WHERE table_name=?',
                                            ('unrelated_uncovered_fixture',)).fetchone())
                c.execute('DROP TABLE unrelated_uncovered_fixture')
            ready = shadow_import(f.store, f.guard, evidence='0252 upgrade')
            with closing(sqlite3.connect(f.store.path)) as c:
                self.assertEqual(optional_rows(c), optional)
                proof.DependencyProof(c)
            self.assertEqual(cutover(f.store, f.guard, evidence='0252 upgrade',
                                     expected_shadow_digest=ready['digest'])['audit_mode'], 'local')
            runtime.list_cost_price_dataset_versions()
            with closing(sqlite3.connect(f.store.registry.resolve('operational'))) as c:
                proof.DependencyProof(c)

    def test_partial_payload_pair_and_linked_incomplete_metadata_preserve_owner(self):
        from packages.application import change_registry_search_cluster as domain, dependency_proof as proof
        from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
        for shape in ('metadata only', 'chunks only', 'missing chunk', 'staged chunk', 'complete'):
            with self.subTest(shape=shape), fixture() as f:
                self.run_once(f)
                f.guard.hold(reason='offline')
                runtime = f.store.registry.runtime_dir
                shadow = shadow_import(f.store, f.guard, evidence='previous verified copy')
                with f.store.transaction() as c:
                    inline, key = c.execute(f'SELECT evidence_json,evidence_digest FROM {domain.EVIDENCE_TABLE} LIMIT 1').fetchone()
                    data = inline.encode()
                    checksum = hashlib.sha256(data).hexdigest()
                    if shape not in ('chunks only', 'staged chunk'):
                        c.execute(f'INSERT INTO {domain.PAYLOAD_TABLE} VALUES(?,?,1,?)', (key, len(data), checksum))
                    if shape in ('chunks only', 'staged chunk', 'complete'):
                        c.execute(f'INSERT INTO {domain.CHUNKS_TABLE} VALUES(?,0,?,?)', (key, data, checksum))
                    if shape in ('metadata only', 'chunks only'):
                        missing = domain.CHUNKS_TABLE if shape == 'metadata only' else domain.PAYLOAD_TABLE
                        c.execute(f'DROP TABLE {missing}')
                    if shape == 'complete':
                        # Unlinked receiver metadata is outside the cleaner transfer.
                        c.execute(f'INSERT INTO {domain.PAYLOAD_TABLE} VALUES(?,?,1,?)', ('unrelated', len(data), checksum))
                    proof.install_dependency_revisions(c)
                receipt = runtime / 'cleaner_shadow_receipt.json'
                saved = (receipt.read_bytes(), f.guard.path.read_bytes())
                public = ChangeRegistryRepository(runtime).initialize_schema
                if shape in ('metadata only', 'chunks only'):
                    for call in (public, RegistryUploadDbBackedRuntime(runtime).list_cost_price_dataset_versions):
                        with self.assertRaises(CleanerError) as failure:
                            call()
                        self.assertEqual(failure.exception.code, 'migration_dependency_schema')
                    with f.store.read() as c:
                        self.assertIsNone(c.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (missing,)).fetchone())
                else:
                    public()
                if shape == 'complete':
                    ready = shadow_import(f.store, f.guard, evidence='new verified copy')
                    cutover(f.store, f.guard, evidence='next', expected_shadow_digest=ready['digest'])
                    with f.store.transaction() as c:
                        token = domain.evidence_reference(c, json.loads(inline), key)
                        self.assertEqual(domain.resolve_evidence(c, token, key), json.loads(inline))
                        self.assertIsNone(c.execute(f'SELECT 1 FROM {domain.PAYLOAD_TABLE} WHERE evidence_digest=?',
                                                    ('unrelated',)).fetchone())
                    continue
                for call in (lambda: shadow_import(f.store, f.guard, evidence='next shadow'),
                             lambda: cutover(f.store, f.guard, evidence='next', expected_shadow_digest=shadow['digest'])):
                    with self.assertRaises(CleanerError) as failure:
                        call()
                    expected = {'missing chunk': 'migration_audit_gap', 'staged chunk': 'migration_audit_pending'}
                    self.assertEqual(failure.exception.code, expected.get(shape, 'migration_dependency_schema'))
                self.assertFalse(f.store.separated)
                self.assertEqual((receipt.read_bytes(), f.guard.path.read_bytes()), saved)
                with f.store.read() as c:
                    self.assertEqual(domain.resolve_evidence(c, inline, key), json.loads(inline))
                    if shape in ('metadata only', 'chunks only'):
                        self.assertIsNone(c.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (missing,)).fetchone())
                    if shape in ('chunks only', 'staged chunk'):
                        self.assertEqual(tuple(c.execute(f'SELECT * FROM {domain.CHUNKS_TABLE} WHERE evidence_digest=?',
                                                        (key,)).fetchone()), (key, 0, data, checksum))
                    else:
                        self.assertEqual(tuple(c.execute(f'SELECT * FROM {domain.PAYLOAD_TABLE} WHERE evidence_digest=?',
                                                        (key,)).fetchone()), (key, len(data), 1, checksum))
                self.assertEqual(len(f.fake.writes), 1)

    def test_localize_and_confirm_resume_real_staged_chunk_batch(self):
        from packages.application import change_registry_search_cluster as domain
        from packages.application.change_registry import canonical_digest, canonical_json
        from packages.application import search_cluster_cleaner_audit_stage as staging
        with fixture() as f:
            self.run_once(f)
            f.clock.advance(2)
            with f.store.transaction() as c:
                op, inline = c.execute(f'SELECT operation_id,evidence_json FROM {domain.EVIDENCE_TABLE} '
                                       'JOIN change_registry_items USING(change_item_id) LIMIT 1').fetchone()
                evidence = dict(json.loads(inline), sample='x' * (10 * domain.EVIDENCE_CHUNK_BYTES))
                key = canonical_digest(evidence)
                raw = canonical_json(evidence).encode()
                confirm = dict(operation_id=op, observed_at=f.clock(), before_at=f.clock(),
                               present_queries=set(evidence['minus']), evidence=evidence)
                domain.confirm_in_transaction(c, **confirm)
            f.guard.hold(reason='offline')
            shadow = shadow_import(f.store, f.guard, evidence='initial copy')
            cutover(f.store, f.guard, evidence='start transport', expected_shadow_digest=shadow['digest'],
                    audit_mode='legacy_transport')
            with f.store.read() as c:
                sequence = c.execute('SELECT max(sequence) FROM cleaner_audit_outbox').fetchone()[0]
            def crash_after_batch(where, event):
                if where == 'after_write_transaction' and event.get('audit_phase') == 'payload_chunk' and event['sequence'] == sequence:
                    raise Crash()
            with patch.object(staging, 'small_publication', return_value=False), self.assertRaises(Crash):
                for _ in range(sequence + 1):
                    deliver_audit(f.store, hook=crash_after_batch)
            parts = f'SELECT chunk_no,payload,content_sha256 FROM {domain.CHUNKS_TABLE} WHERE evidence_digest=? ORDER BY chunk_no'
            meta = f'SELECT 1 FROM {domain.PAYLOAD_TABLE} WHERE evidence_digest=?'
            with f.store.registry.session('operational', mode='ro', operation='inspect_committed_batch') as c:
                prefix = [tuple(r) for r in c.execute(parts, (key,))]
                self.assertEqual([r[0] for r in prefix], list(range(8)))
                self.assertIsNone(c.execute(meta, (key,)).fetchone())
            localize(f.store, f.guard, evidence='retain staged proof')
            with f.store.transaction() as c:
                self.assertEqual([tuple(r) for r in c.execute(parts, (key,))], prefix)
                tail = raw[8 * domain.EVIDENCE_CHUNK_BYTES:9 * domain.EVIDENCE_CHUNK_BYTES]
                for index, data, checksum in ((99, tail, hashlib.sha256(tail).hexdigest()),
                                              (8, b'foreign', hashlib.sha256(b'foreign').hexdigest()),
                                              (8, tail, '0' * 64)):
                    c.execute('SAVEPOINT invalid_part')
                    c.execute(f'INSERT INTO {domain.CHUNKS_TABLE} VALUES(?,?,?,?)', (key, index, data, checksum))
                    with self.assertRaisesRegex(ValueError, 'conflicting staged'):
                        domain.confirm_in_transaction(c, **confirm)
                    self.assertIsNone(c.execute(meta, (key,)).fetchone())
                    self.assertEqual(len(list(c.execute(parts, (key,)))), len(prefix) + 1)
                    c.execute('ROLLBACK TO invalid_part')
                    c.execute('RELEASE invalid_part')
                domain.confirm_in_transaction(c, **confirm)
            with f.store.read() as c:
                rows = [tuple(r) for r in c.execute(parts, (key,))]
                self.assertEqual(rows[:len(prefix)], prefix)
                self.assertGreater(len(rows), len(prefix))
                self.assertEqual(b''.join(r[1] for r in rows), raw)
                reference = canonical_json(dict(cleaner_evidence_ref=key, version=1))
                self.assertEqual(domain.resolve_evidence(c, reference, key), evidence)
            self.assertTrue(f.guard._load()['hold'])
            self.assertEqual(len(f.fake.writes), 1)

    def test_offline_images_restore_two_points_without_replacing_operational_or_admission(self):
        from apps.search_cluster_cleaner_recovery_image import restore, snapshot
        from packages.application.storage_registry import generation_pin
        with fixture() as f:
            runtime = f.store.registry.runtime_dir
            archives = f.root / "retained"
            self.run_once(f)
            f.guard.hold(reason="fixture offline")
            shadow = shadow_import(f.store, f.guard, evidence="first image")
            with generation_pin(runtime, exclusive=True), self.assertRaises(BlockingIOError):
                snapshot(runtime, f.guard.directory, "before", shadow["digest"], archives)
            intact = f.guard._load()
            self.assertEqual(len(intact["seals"]), 1)
            f.guard._save({**intact, "seals": {}})
            with self.assertRaisesRegex(ValueError, "fence is missing"):
                snapshot(runtime, f.guard.directory, "before", shadow["digest"], archives)
            self.assertFalse(archives.exists())
            f.guard._save(intact)
            before = snapshot(runtime, f.guard.directory, "before", shadow["digest"], archives)
            self.assertEqual(before, snapshot(runtime, f.guard.directory, "before", shadow["digest"], archives))
            switched = cutover(f.store, f.guard, evidence="switch", expected_shadow_digest=shadow["digest"])
            with f.store.transaction() as c:
                c.execute("UPDATE cleaner_settings SET cursor=cursor+1")
            after = snapshot(runtime, f.guard.directory, "after", switched["transition_id"], archives)
            self.assertEqual(before["external_seals_digest"], after["external_seals_digest"])
            self.assertNotEqual(before["domain_digest"], after["domain_digest"])
            admission_before = f.guard.path.read_bytes()
            common = f.store.registry.resolve("operational")
            for saved in (before, after):
                archive = archives / (saved["phase"] + "-" + saved["transition"])
                candidate = f.root / (saved["phase"] + ".sqlite3")
                self.assertEqual(restore(archive, candidate), saved)
                with self.assertRaisesRegex(ValueError, "unused destination"):
                    restore(archive, common)
                with self.assertRaisesRegex(ValueError, "unused destination"):
                    restore(archive, candidate)
            self.assertEqual(f.guard.path.read_bytes(), admission_before)
            corrupted = archives / ("after-" + after["transition"]) / "cleaner.sqlite3.gz"
            with corrupted.open("ab") as block:
                block.write(b"unexpected")
            with self.assertRaisesRegex(ValueError, "fingerprint differs"):
                restore(corrupted.parent, f.root / "invalid.sqlite3")
            self.assertFalse((f.root / "invalid.sqlite3").exists())
            self.assertEqual(len(f.fake.writes), 1)

    def test_restored_rollback_accepts_next_shadow_and_fences_retired_request(self):
        from apps.search_cluster_cleaner_recovery_image import restore, snapshot
        with fixture() as f:
            runtime = f.store.registry.runtime_dir
            records = f.root / 'archives'
            self.run_once(f)
            f.guard.hold(reason='offline')
            def shadow(evidence):
                return shadow_import(f.store, f.guard, evidence=evidence)
            first = shadow('request A')
            self.assertEqual(shadow('request A'), first)
            snapshot(runtime, f.guard.directory, 'before', first['digest'], records)
            switch = cutover(f.store, f.guard, evidence='switch A', expected_shadow_digest=first['digest'])
            with f.store.transaction() as c:
                c.execute('UPDATE cleaner_settings SET cursor=cursor+1')
            after = snapshot(runtime, f.guard.directory, 'after', switch['transition_id'], records)
            old_path = f.store.path
            original = old_path.stat().st_ino
            candidate = f.root / 'restored.sqlite3'
            restore(records / ('after-' + after['transition']), candidate)
            for suffix in ('', '-wal', '-shm', '-journal'):
                part = Path(str(old_path) + suffix)
                if part.exists():
                    part.rename(f.root / ('old-owner.sqlite3' + suffix))
            candidate.rename(old_path)
            self.assertNotEqual(old_path.stat().st_ino, original)
            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            rollback(f.store, f.guard, evidence='verified return')
            receipt_path = runtime / 'cleaner_shadow_receipt.json'
            old_receipt = receipt_path.read_bytes()
            with self.assertRaises(CleanerError):
                shadow('request A')
            # Only the inode actually accepted as the return source qualifies.
            parked = f.root / 'verified-return.sqlite3'
            old_path.rename(parked)
            old_path.write_bytes(b'unrelated')
            with self.assertRaises(CleanerError):
                shadow('request B')
            self.assertEqual(old_path.read_bytes(), b'unrelated')
            self.assertEqual(receipt_path.read_bytes(), old_receipt)
            self.assertEqual(list(runtime.glob('cleaner-shadow-*.sqlite3')), [old_path])
            old_path.unlink()
            parked.rename(old_path)
            second = shadow('request B')
            self.assertNotEqual(first['path'], second['path'])
            self.assertNotEqual(first['digest'], second['digest'])
            self.assertEqual(shadow('request B'), second)
            current_receipt = receipt_path.read_bytes()
            current_images = set(runtime.glob('cleaner-shadow-*.sqlite3'))
            with self.assertRaises(CleanerError):
                shadow('request A')
            self.assertEqual(receipt_path.read_bytes(), current_receipt)
            self.assertEqual(set(runtime.glob('cleaner-shadow-*.sqlite3')), current_images)
            cutover(f.store, f.guard, evidence='switch B', expected_shadow_digest=second['digest'])
            self.assertTrue(f.guard._load()['hold'])
            self.assertEqual(len(f.fake.writes), 1)

    def test_unpublished_ready_shadow_requires_its_own_request_and_inode(self):
        from packages.application import search_cluster_cleaner_migration as migration
        with fixture() as f:
            runtime = f.store.registry.runtime_dir
            receipt = runtime / 'cleaner_shadow_receipt.json'
            intent = f.guard.directory / 'cleaner-shadow-build.json'
            save = migration._save
            def lose_publication(path, value):
                if path == receipt:
                    raise RuntimeError('before receipt')
                save(path, value)
            with patch.object(migration, '_save', lose_publication), self.assertRaisesRegex(RuntimeError, 'before receipt'):
                shadow_import(f.store, f.guard, evidence='in progress')
            previous = intent.read_bytes()
            stage = runtime / json.loads(previous)['ready_receipt']['path']
            with self.assertRaises(CleanerError):
                shadow_import(f.store, f.guard, evidence='another request')
            saved = f.root / 'unfinished.sqlite3'
            stage.rename(saved)
            stage.write_bytes(b'unrelated')
            with self.assertRaises(CleanerError):
                shadow_import(f.store, f.guard, evidence='in progress')
            self.assertFalse(receipt.exists())
            self.assertEqual(intent.read_bytes(), previous)
            self.assertEqual(stage.read_bytes(), b'unrelated')
            stage.unlink()
            saved.rename(stage)
            self.assertEqual(shadow_import(f.store, f.guard, evidence='in progress')['path'], stage.name)

    def setUp(self):
        self.env = patch.dict(os.environ, {'CLEANER_SERVICE_PROCESS': '1'})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def activate(self, f):
        split(f)
        result = localize(f.store, f.guard, evidence='synthetic local authority')
        f.guard.activate(account=f.account, generation='g1', evidence='synthetic activate')
        return result

    def run_once(self, f):
        f.start()
        with f.worker() as (w, _, __):
            return w.tick()

    def test_daily_permission_preview_resumes_only_the_original_child(self):
        import time
        from types import SimpleNamespace
        from apps.search_cluster_cleaner_write_fixture import OWNER
        from packages.application.search_cluster_cleaner import batch_child_id
        from packages.application.search_cluster_cleaner_authority import CleanerAuthority
        from packages.application.search_cluster_cleaner_daily import history, occurrence_id
        from packages.application.search_cluster_cleaner_self_service import ManualCleanerCoordinator
        from packages.application.search_cluster_cleaner_batch import BatchCleanerCoordinator
        from packages.application.search_cluster_cleaner_web import CleanerWeb

        with fixture() as f:
            self.activate(f)
            auth = CleanerAuthority(f.guard.directory, f.store)
            auth.path.unlink()  # Fresh migration with no pair grants.
            day = "2026-09-11"
            batch = occurrence_id(f.app, "default", day)
            child = batch_child_id(batch, 0)
            target = dict(advert_id=11, nm_id=101)
            with f.store.transaction() as c:
                c.execute("UPDATE cleaner_settings SET enabled=0")
                c.execute("UPDATE cleaner_daily_schedules SET enabled=1")
                created = c.execute("SELECT created_at FROM cleaner_daily_schedules").fetchone()[0]
                c.execute("""INSERT INTO cleaner_daily_occurrences
                    (account,schedule_id,local_date,due_at,state,batch_id,details,reason,created_at,updated_at)
                    VALUES(?,'default',?,?,'pending',?,?,'',?,?)""",
                    (f.app.key, day, f.clock(), batch, json.dumps(dict(slot_created_at=created)), f.clock(), f.clock()))
            f.app.start_manual_batch(dict(request_id=batch, targets=[target], selected_categories=["active"]), OWNER,
                snapshot=[dict(target, eligible=True, status="active", status_code=9, campaign_name="Test", product_title="Test")],
                daily_occurrence=("default", day))
            with f.store.transaction() as c:
                c.execute("UPDATE cleaner_daily_occurrences SET state='batch_queued' WHERE batch_id=?", (batch,))
            f.app.record_manual_batch(batch, state="running", stage="fetching", current_index=0)
            job = f.app.start_manual_clean(dict(target, request_id=child), OWNER, batch_id=batch, batch_index=0)
            worker = ManualCleanerCoordinator(f.app, SimpleNamespace(admission_dir=f.guard.directory))
            parent = BatchCleanerCoordinator(f.app, generation="g1")
            before = (worker.pending_jobs(), parent.pending_batches())
            self.assertEqual(before, ([child], [batch]))
            self.install_read_indexes(f)
            self.assertEqual(before, (worker.pending_jobs(), parent.pending_batches()))
            for _ in range(2):
                saved = worker.tick()
                self.assertEqual(saved["authority_wait_reason"], "dispatch_permissions_missing")
                self.assertEqual(saved["scan_run_id"], job["run_id"])
            row = history(f.app, OWNER, saved_only=True)["items"][0]
            self.assertEqual(row["wait_reason"], "dispatch_permissions_missing")
            self.assertIsNone(row["checked_keys"])
            web = CleanerWeb(f.app, generation="g1")
            self.assertEqual(web.summary(OWNER)["last_manual_job"]["job_id"], child)
            args = dict(generation="g1", batch_id=batch, expires_at=time.time()+3600)
            with self.assertRaises(CleanerError):
                auth.preview_daily_grants(f.app, **dict(args, generation="old"))
            with self.assertRaises(ValueError):
                auth.preview_daily_grants(f.app, **dict(args, expires_at=time.time()+31*86400))
            grants = auth.preview_daily_grants(f.app, **args)
            self.assertEqual([g["target"] for g in grants], ["11:101"])
            self.assertFalse(auth.path.exists())
            auth.replace_permissions(account=f.account, generation="g1", actor="owner", expected_revision=0, grants=grants)
            with self.assertRaises(CleanerError):
                auth.preview_daily_grants(f.app, **args)
            # A second blocker can appear and disappear without freeing disk.
            denied = CleanerError("audit_storage_budget", "fixture low space", 423)
            with patch("packages.application.search_cluster_cleaner_audit_transport.require_dispatch_capacity",
                       side_effect=denied), patch.object(worker, "_launch") as blocked:
                since = worker.tick()["resource_wait_at"]
                saved_rights = auth.path.with_suffix(".held")
                auth.path.rename(saved_rights)
                self.assertEqual(worker.tick()["authority_wait_reason"], "dispatch_permissions_missing")
                saved_rights.rename(auth.path)
                for _ in range(2):
                    waiting = worker.tick()
                    self.assertEqual(waiting["state"], "waiting")
                    self.assertEqual(waiting["resource_wait_at"], since)
                    self.assertEqual(waiting["scan_run_id"], job["run_id"])
                    self.assertIsNone(waiting["authority_wait_reason"])
                    self.assertEqual(history(f.app, OWNER, saved_only=True)["items"][0]["wait_reason"], "resource_wait")
                blocked.assert_not_called()
            with patch.object(worker, "_launch", return_value=dict(prestate_sha256="before", candidate_sha256="candidate")) as launch:
                resumed = worker.tick()
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[0], "preview")
                self.assertEqual(launch.call_args.args[2]["run_id"], job["run_id"])
            self.assertEqual(resumed["stage"], "scan_ready")
            self.assertNotIn("wait_reason", history(f.app, OWNER, saved_only=True)["items"][0])
            self.assertEqual(worker.pending_jobs(), [child])
            self.assertEqual(f.fake.writes, [])

    def install_read_indexes(self, f):
        from packages.application import business_data_maintenance_pause as pause
        from packages.application.search_cluster_cleaner_indexes import prepare_indexes
        runtime = f.store.registry.runtime_dir
        window = dict(window_id="fixture-0265", plan_fingerprint=pause.fingerprint({}))
        actor = dict(actor="fixture", reason="test local index installation")
        state = dict(**window, schema_version=pause.SCHEMA, phase="held", hold_readback=dict(quiet=True),
                     baseline={}, baseline_fingerprint=window["plan_fingerprint"])
        pause.acquire_barrier(runtime, **window, **actor, window_kind="maintenance_pause",
                              approval_reference=window["window_id"])
        pause.save_state(runtime, state, "fixture")
        pause.confirm_barrier_hold(runtime, **window, maintenance_state=state)
        try:
            with self.assertRaises(CleanerError):
                prepare_indexes(f.store, apply_window="other-window")
            with pause._ExclusiveRestoreLock(runtime), self.assertRaises(RuntimeError):
                prepare_indexes(f.store, apply_window=window["window_id"])
            self.assertTrue(prepare_indexes(f.store, apply_window=window["window_id"])["ready"])
        finally:
            pause.release_barrier(runtime, **window, **actor,
                                  restore_readback=dict(status="restored", exact_prior_state_restored=True))
            pause.save_state(runtime, dict(state, phase="restored"), "fixture")

    def test_index_install_is_explicit_bound_atomic_and_preserves_history(self):
        from apps.search_cluster_cleaner_write_fixture import OWNER
        from packages.application.search_cluster_cleaner_indexes import prepare_indexes, INDEXES
        from packages.application.search_cluster_cleaner_web import CleanerWeb

        with fixture() as f:
            with self.assertRaises(CleanerError):
                prepare_indexes(f.store, apply_window="fixture")
            self.activate(f)
            web = CleanerWeb(f.app, generation="g1")
            original = web.summary(OWNER)
            proof = f.guard.path.read_bytes()
            self.assertEqual(prepare_indexes(f.store)["missing"], list(INDEXES))
            with self.assertRaises(CleanerError):
                prepare_indexes(f.store, apply_window="wrong")
            from packages.application import search_cluster_cleaner_storage_budget as budget
            denied = CleanerError("audit_storage_budget", "fixture out of space", 423)
            for point in ("before", "commit"):
                with self.subTest(point=point), patch.object(
                    budget, "require_headroom", side_effect=[denied] if point == "before" else [{}, denied]
                ), self.assertRaisesRegex(CleanerError, "fixture out of space"):
                    self.install_read_indexes(f)
                self.assertEqual(prepare_indexes(f.store)["missing"], list(INDEXES))
            with patch.dict(INDEXES, {"cleaner_fixture_broken": "absent_entity(value)"}):
                with self.assertRaises(sqlite3.OperationalError):
                    self.install_read_indexes(f)
            self.assertEqual(prepare_indexes(f.store)["missing"], list(INDEXES))
            self.install_read_indexes(f)
            self.assertEqual(prepare_indexes(f.store, apply_window="fixture")["requested"], [])
            self.assertEqual(original, web.summary(OWNER))
            self.assertEqual(proof, f.guard.path.read_bytes())
            with f.store.read() as c:
                plan = c.execute("""EXPLAIN QUERY PLAN SELECT actor,outcome FROM cleaner_requests
                    WHERE account=? AND request_id=? AND route='manual-clean'""", (f.app.key, "irrelevant"))
                self.assertTrue(any("cleaner_request_identity" in row[3] for row in plan))
                for key, index in (("batch_id","cleaner_event_batch"), ("job_id","cleaner_event_job")):
                    plan = c.execute(f"""EXPLAIN QUERY PLAN SELECT facts FROM cleaner_events
                        WHERE account=? AND kind LIKE 'self_service_%' AND json_extract(facts,'$.{key}')=?
                        ORDER BY sequence DESC LIMIT 1""", (f.app.key, "irrelevant")).fetchall()
                    self.assertTrue(any(index in str(r[3]) for r in plan), [r[3] for r in plan])

    def test_warehouse_writer_lost_response_restart_zero_common_writes(self):
        with fixture() as f:
            self.activate(f)
            f.fake.mode = 'timeout'
            calls = []
            original = f.store.registry.session
            @contextmanager
            def observed(role, **kwargs):
                calls.append((role, kwargs.get('mode'), kwargs.get('operation')))
                if role == 'operational' and kwargs.get('mode') == 'rw':
                    raise AssertionError('operational write attempted')
                with original(role, **kwargs) as c:
                    yield c
            # A real SQLite RESERVED write lock stays held through worker/readback.
            with original('operational', mode='rw', operation='fixture_warehouse') as warehouse:
                warehouse.execute('BEGIN IMMEDIATE')
                warehouse.execute('UPDATE cleaner_settings SET cursor=cursor+1')
                with patch.object(f.store.registry, 'session', observed):
                    self.run_once(f)
                    f.clock.advance(100)
                    CleanerReadback(f.app, f.source, generation='g1').tick()
                    restarted = CleanerStore(f.store.registry)
                    self.assertEqual(restarted.audit_source_descriptor()['mode'], 'local')
                    self.assertEqual(deliver_audit(restarted)['mode'], 'local')
                    self.assertEqual(audit_status(restarted)['pending'], 0)
                    with restarted.audit_source() as c:
                        self.assertEqual(c.execute('SELECT count(*) FROM change_registry_facts').fetchone()[0], 2)
                warehouse.commit()
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.rows('cleaner_write_operations')[0]['dispatch_count'], 1)
            self.assertEqual(f.rows('cleaner_write_operations')[0]['state'], 'confirmed')
            self.assertEqual(common_count(f, 'change_registry_facts'), 0)
            self.assertFalse(any(mode == 'rw' for _, mode, _ in calls))

    def test_no_receiver_dependency_or_accumulating_transport_backpressure(self):
        with fixture() as f:
            self.activate(f)
            with f.store.registry.session('operational', mode='rw', operation='fixture_receiver_restore') as c:
                c.execute("UPDATE cleaner_audit_receiver SET generation='restored-common'")
                c.commit()
            with patch('packages.application.search_cluster_cleaner_audit_transport.MAX_PENDING', 1):
                self.run_once(f)
                require_dispatch_capacity(f.store)
            self.assertEqual(audit_status(f.store)['pending'], 0)
            self.assertEqual(f.count('cleaner_audit_outbox'), 2)
            self.assertEqual(f.rows('cleaner_audit_reservations')[0]['released'], 1)
            self.assertEqual(len(f.fake.writes), 1)

    def test_generation_path_and_account_fail_closed(self):
        for field, value in [('generation','wrong'), ('storage_path','/wrong'), ('accounts','[]'), ('stream_id','wrong')]:
            with self.subTest(field=field), fixture() as f:
                self.activate(f)
                # Raw synthetic corruption, not a permitted application write.
                with closing(sqlite3.connect(f.store.path)) as c:
                    c.execute(f'UPDATE cleaner_audit_authority SET {field}=?', (value,))
                    c.commit()
                with self.assertRaises(CleanerError):
                    require_dispatch_capacity(f.store)
                with self.assertRaises(CleanerError):
                    f.store.audit_source_descriptor()
                self.assertEqual(len(f.fake.writes), 0)

    def test_nested_read_is_query_only_and_annotation_routes_locally(self):
        with fixture() as f:
            self.activate(f)
            self.run_once(f)
            operation = f.rows('cleaner_write_operations')[0]['operation_id']
            with f.store.audit_source() as outer:
                with f.store.audit_source() as inner:
                    self.assertIs(outer, inner)
                    with self.assertRaises(sqlite3.OperationalError):
                        inner.execute('UPDATE cleaner_settings SET cursor=99')
                with self.assertRaises(RuntimeError):
                    with f.store.audit_source_transaction():
                        pass
            LocalRepository(f.store).append_annotation_revision(
                annotation_revision_id='fixture-local-note', subject_kind='operation', subject_id=operation,
                actor_principal='owner', created_at='2026-09-11T01:00:00Z', comment='retained local note')
            self.assertEqual(f.count('change_registry_annotation_revisions'), 1)
            self.assertEqual(common_count(f, 'change_registry_annotation_revisions'), 0)

    def test_import_legacy_only_other_scope_history_and_lossless_rollback(self):
        from packages.application.change_registry_search_cluster import prepare_in_transaction
        from packages.contracts.search_cluster_cleaner import Account
        with fixture() as f:
            split(f)
            # An old surface operation which has no cleaner_write_operations row.
            with f.store.registry.session('operational', mode='rw', operation='fixture_legacy_history') as c:
                c.execute('BEGIN IMMEDIATE')
                prepare_in_transaction(c, operation_id='legacy-only-operation', account=Account('other-seller','other-scope'),
                    target=Target(22,202), queries=['historical query'], created_at='2026-09-11T00:00:00Z',
                    before_at='2026-09-11T00:00:00Z', provenance={'historical':True}, actor='owner', source='automatic')
                c.commit()
            ChangeRegistryRepository(f.store.registry.runtime_dir).append_annotation_revision(
                annotation_revision_id='fixture-old-note', subject_kind='operation', subject_id='legacy-only-operation',
                actor_principal='owner', created_at='2026-09-11T00:01:00Z', comment='old note')
            localize(f.store, f.guard, evidence='import all scopes')
            f.guard.activate(account=f.account, generation='g1', evidence='synthetic activate')
            self.run_once(f)
            LocalRepository(f.store).append_annotation_revision(
                annotation_revision_id='fixture-new-note', subject_kind='operation', subject_id='legacy-only-operation',
                parent_revision_id='fixture-old-note', actor_principal='owner', created_at='2026-09-11T00:02:00Z', comment='new note')
            self.assertEqual(f.count('change_registry_operations'), 2)
            hold_fixture_rollback_window(f.store.registry.runtime_dir)
            result = rollback(f.store, f.guard, evidence='synthetic rollback')
            self.assertEqual(result['state'], 'rollback')
            self.assertTrue(f.guard._load()['hold'])
            self.assertEqual(common_count(f, 'change_registry_operations'), 2)
            self.assertEqual(common_count(f, 'change_registry_annotation_revisions'), 2)
            self.assertEqual(common_count(f, 'change_registry_facts'), 2)
            self.assertEqual(len(f.fake.writes), 1)
            self.assertEqual(f.rows('cleaner_write_operations')[0]['dispatch_count'], 1)

    def test_interrupted_upgrade_retries_same_generation_and_is_held(self):
        class Crash(BaseException):
            pass
        for stage in ['after_freeze', 'after_intent', 'after_local_copy', 'after_guard', 'after_manifest', 'after_done']:
            with self.subTest(stage=stage), fixture() as f:
                split(f)
                def hook(actual, transition):
                    if actual == stage:
                        raise Crash()
                with self.assertRaises(Crash):
                    localize(f.store, f.guard, evidence='synthetic crash', hook=hook)
                with self.assertRaises(CleanerError):
                    with f.store.transaction():
                        pass
                result = localize(f.store, f.guard, evidence='synthetic resume')
                self.assertEqual(f.store.audit_source_descriptor()['generation'], result['audit_generation'])
                self.assertTrue(f.guard._load()['hold'])
                self.assertEqual(localize(f.store, f.guard, evidence='idempotent'), result)
                self.assertEqual(len(f.fake.writes), 0)

    def test_divergent_annotation_branch_blocks_upgrade_without_losing_local_history(self):
        from apps.search_cluster_cleaner_separation_smoke import drain_audit
        with fixture() as f:
            split(f)
            self.run_once(f)
            drain_audit(f.store)
            operation = f.rows('cleaner_write_operations')[0]['operation_id']
            ChangeRegistryRepository(f.store.registry.runtime_dir).append_annotation_revision(
                annotation_revision_id='fixture-common-root', subject_kind='operation', subject_id=operation,
                actor_principal='owner', created_at='2026-09-11T01:00:00Z', comment='common')
            with f.store.transaction() as c:
                c.execute("INSERT INTO change_registry_annotation_revisions VALUES(?, 'operation', ?, 1, NULL, 'owner', '', 'local', '2026-09-11T01:00:00Z')",
                          ('fixture-local-root', operation))
            with self.assertRaises(CleanerError) as raised:
                localize(f.store, f.guard, evidence='conflict rehearsal')
            self.assertEqual(raised.exception.code, 'migration_history_conflict')
            self.assertTrue(f.guard._load()['hold'])
            self.assertEqual(f.rows('change_registry_annotation_revisions')[0]['annotation_revision_id'], 'fixture-local-root')
            self.assertEqual(len(f.fake.writes), 1)

    def test_restored_file_cannot_authorize_work_or_show_stale_history(self):
        from packages.application import operator_operations as journal
        from packages.application.change_registry_observer import ChangeRegistryReadSurface

        def copy_db(src, dest):
            with closing(sqlite3.connect(src)) as original, closing(sqlite3.connect(dest)) as copy:
                original.backup(copy)

        for pre_local in (True, False):
            with self.subTest(pre_local=pre_local), fixture() as f:
                split(f)
                old = f.root / 'old.sqlite3'
                good = f.root / 'current.sqlite3'
                if pre_local:
                    copy_db(f.store.path, old)
                localize(f.store, f.guard, evidence='restored file regression')
                f.guard.activate(account=f.account, generation='g1', evidence='synthetic activate')
                if not pre_local:
                    copy_db(f.store.path, old)
                    self.run_once(f)
                sent = len(f.fake.writes)
                self.assertEqual(sent, int(not pre_local))
                copy_db(f.store.path, good)
                copy_db(old, f.store.path)

                for probe in (f.store.audit_source_descriptor, lambda: audit_status(f.store),
                              lambda: require_dispatch_capacity(f.store), lambda: deliver_audit(f.store),
                              f.store.initialize, f.start):
                    with self.assertRaises(CleanerError):
                        probe()
                with self.assertRaises(CleanerError):
                    with f.worker() as (worker, _, __):
                        worker.tick()
                scope = ChangeRegistryReadSurface(f.store.registry.runtime_dir, seller_id=f.account.seller_id)
                page = journal.journal(f.store.registry.resolve('operational'), allowed_domains={'keyword_cleaner'},
                                       external_scope=scope)
                self.assertEqual((page['status'], page['unavailable_domains']), ('partial', ['keyword_cleaner']))
                self.assertEqual(len(f.fake.writes), sent)
                copy_db(good, f.store.path)
                self.assertEqual(f.store.audit_source_descriptor()['mode'], 'local')
                self.assertEqual(audit_status(f.store)['acknowledged'], 2 * sent)
                self.assertEqual(len(f.fake.writes), sent)

    def test_default_cutover_resumes_published_legacy_owner_before_localization(self):
        for boundary in ('after_manifest', 'after_done', 'after_unfreeze'):
            with self.subTest(boundary=boundary), fixture() as f:
                self.run_once(f)
                operations = f.rows('cleaner_write_operations')
                runs = f.rows('cleaner_runs')
                seals = f.guard._load()['seals']
                self.assertEqual(len(operations), 1)
                self.assertEqual(operations[0]['dispatch_count'], 1)
                self.assertEqual(len(f.fake.writes), 1)
                shadow = shadow_import(f.store, f.guard, evidence='synthetic')

                def hook(stage, transition):
                    if stage == boundary and transition['kind'] == 'cutover':
                        raise Crash()

                with self.assertRaises(Crash):
                    cutover(f.store, f.guard, evidence='synthetic', expected_shadow_digest=shadow['digest'], hook=hook)
                predecessor = f.store._verified_owner_manifest()
                result = cutover(f.store, f.guard, evidence='resume', expected_shadow_digest=shadow['digest'])
                journal = json.loads((f.guard.directory / 'cleaner-storage-transition.json').read_text())
                self.assertEqual(journal['manifest'], predecessor)
                self.assertEqual((journal['kind'], journal['phase'], journal['result']), ('localize', 'done', result))
                self.assertEqual(result['audit_mode'], 'local')
                self.assertEqual(cutover(f.store, f.guard, evidence='retry', expected_shadow_digest=shadow['digest']), result)
                self.assertEqual(f.rows('cleaner_runs'), runs)
                self.assertEqual(f.rows('cleaner_write_operations'), operations)
                self.assertEqual(f.guard._load()['seals'], seals)
                self.assertTrue(f.guard._load()['hold'])
                self.assertEqual(len(f.fake.writes), 1)

    def test_cutover_retry_preserves_pending_rollback_before_its_intent(self):
        for audit_mode in ('legacy_transport', 'local'):
            with self.subTest(audit_mode=audit_mode), fixture() as f:
                shadow = shadow_import(f.store, f.guard, evidence='synthetic')
                options = dict(expected_shadow_digest=shadow['digest'], audit_mode=audit_mode)
                cutover(f.store, f.guard, evidence='synthetic', **options)

                def hook(stage, transition):
                    if stage == 'after_freeze':
                        raise Crash()

                hold_fixture_rollback_window(f.store.registry.runtime_dir)
                with self.assertRaises(Crash):
                    rollback(f.store, f.guard, evidence='synthetic rollback', hook=hook)
                marker = f.store.registry.runtime_dir / 'cleaner_storage_transition.json'
                pending = json.loads(marker.read_text())
                self.assertTrue(pending['pending'])
                self.assertEqual(pending['kind'], 'rollback')
                with self.assertRaises(CleanerError) as rejected:
                    cutover(f.store, f.guard, evidence='retry cutover', **options)
                self.assertEqual(rejected.exception.code, 'transition_identity_conflict')
                self.assertEqual(json.loads(marker.read_text()), pending)
                result = rollback(f.store, f.guard, evidence='resume rollback')
                self.assertEqual(result['transition_id'], pending['transition_id'])

    def test_cutover_rejects_stale_frozen_shadow_and_recovers_queued_run(self):
        from apps.search_cluster_cleaner_rollback_source_smoke import copy_db
        for kind, boundary, expected_error in (
            ('cutover', 'after_done', 'shadow_stale'),
            ('localize', 'after_freeze', 'transition_identity_conflict'),
        ):
            with self.subTest(kind=kind), fixture() as f:
                self.run_once(f)
                old = shadow_import(f.store, f.guard, evidence='before queued request')
                pending_run = f.start()
                runs = f.rows('cleaner_runs')
                operations = f.rows('cleaner_write_operations')
                self.assertEqual(len(runs), 2)
                self.assertEqual(len(operations), 1)
                self.assertIn(pending_run, [run['run_id'] for run in runs])
                current = shadow_import(f.store, f.guard, evidence='including queued request')
                self.assertNotEqual(old['digest'], current['digest'])

                def crash(stage, transition):
                    if stage == boundary and transition['kind'] == kind:
                        raise Crash()

                with self.assertRaises(Crash):
                    cutover(f.store, f.guard, evidence='switch', expected_shadow_digest=current['digest'], hook=crash)
                marker = f.store.registry.runtime_dir / 'cleaner_storage_transition.json'
                journal = f.guard.directory / 'cleaner-storage-transition.json'
                before = marker.read_bytes(), journal.read_bytes(), f.guard._load()
                good = f.root / 'accepted.sqlite3'
                copy_db(f.store.path, good)
                copy_db(f.store.registry.runtime_dir / old['path'], f.store.path)
                with self.assertRaises(CleanerError) as rejected:
                    cutover(f.store, f.guard, evidence='retry', expected_shadow_digest=current['digest'])
                self.assertEqual(rejected.exception.code, expected_error)
                self.assertEqual((marker.read_bytes(), journal.read_bytes(), f.guard._load()), before)
                self.assertEqual(len(f.fake.writes), 1)
                copy_db(good, f.store.path)
                result = cutover(f.store, f.guard, evidence='resume', expected_shadow_digest=current['digest'])
                self.assertEqual(result['audit_mode'], 'local')
                self.assertCountEqual(f.rows('cleaner_runs'), runs)
                self.assertEqual(f.rows('cleaner_write_operations'), operations)
                self.assertEqual(len(f.fake.writes), 1)

    def test_localize_keeps_runs_accepted_by_unfrozen_transport(self):
        with fixture() as f:
            receipt = shadow_import(f.store, f.guard, evidence='synthetic')
            cutover(f.store, f.guard, evidence='transport', expected_shadow_digest=receipt['digest'],
                    audit_mode='legacy_transport')
            f.guard.activate(account=f.account, generation='g1', evidence='synthetic activation')
            run_id = f.start()
            result = cutover(f.store, f.guard, evidence='upgrade', expected_shadow_digest=receipt['digest'])
            self.assertEqual(result['audit_mode'], 'local')
            self.assertEqual([row['run_id'] for row in f.rows('cleaner_runs')], [run_id])

    def test_manual_stage_entry_uses_local_business_generation(self):
        from apps.search_cluster_cleaner_stage_e import _config
        with fixture() as f:
            self.activate(f)
            package = f.root / 'synthetic-approved-package.json'
            package.write_text('{}')
            (f.guard.directory / 'stage-e-config.json').write_text(json.dumps(dict(
                seller_id=f.account.seller_id, account_scope=f.account.account_scope, generation='g1',
                owner_username='owner', approved_package_path=str(package))))
            # Fixture operational generation is 'monolith'; cleaner business
            # admission is 'g1'. The validated local owner is the correct source.
            with patch.dict(os.environ, {key:'' for key in ('SELLER_PORTAL_CANONICAL_SUPPLIER_ID',
                    'CLEANER_ACCOUNT_SCOPE', 'CLEANER_OPERATIONAL_GENERATION', 'CLEANER_OWNER_USERNAME',
                    'CLEANER_APPROVED_PACKAGE_PATH')}):
                config = _config(f.store.registry.runtime_dir, bootstrap=False, admission_dir=f.guard.directory)
                self.assertEqual(config[2], 'g1')
                self.assertEqual(config[1], f.account)

    def test_localize_rejects_changed_receiver_generation_and_received_prefix(self):
        from apps.search_cluster_cleaner_separation_smoke import drain_audit
        mutations = {
            'generation': "UPDATE cleaner_audit_receiver SET generation='foreign'",
            'fingerprint': "UPDATE cleaner_audit_inbox SET fingerprint='foreign' WHERE sequence=1",
            'operation_id': "UPDATE cleaner_audit_inbox SET operation_id='foreign' WHERE sequence=1",
            'item_ids': "UPDATE cleaner_audit_inbox SET item_ids='[]' WHERE sequence=1",
            'gap': "DELETE FROM cleaner_audit_inbox WHERE sequence=1",
            'cursor_ahead': "INSERT INTO cleaner_audit_inbox SELECT stream_id,3,operation_id,fingerprint,item_ids FROM cleaner_audit_inbox WHERE sequence=2",
        }
        for label, sql in mutations.items():
            with self.subTest(label=label), fixture() as f:
                split(f)
                self.run_once(f)
                drain_audit(f.store)
                with f.store.registry.session('operational', mode='rw', operation='fixture_corrupt_received_prefix') as c:
                    c.execute(sql)
                    c.commit()
                with self.assertRaises(CleanerError):
                    localize(f.store, f.guard, evidence='reject conflicting receiver')
                self.assertNotEqual(json.loads(f.store.manifest_path.read_text()).get('audit_mode'), 'local')
                self.assertTrue(f.guard._load()['hold'])
                self.assertEqual(len(f.fake.writes), 1)

    def test_localize_accepts_partial_prefix_and_restored_receiver_cursor(self):
        from apps.search_cluster_cleaner_separation_smoke import drain_audit
        for restored in [False, True]:
            with self.subTest(restored=restored), fixture() as f:
                split(f)
                backup_path = f.root / 'common-before.sqlite3'
                with f.store.registry.session('operational', mode='ro', operation='fixture_backup') as source, closing(sqlite3.connect(backup_path)) as backup:
                    source.backup(backup)
                self.run_once(f)
                if restored:
                    drain_audit(f.store)
                    with closing(sqlite3.connect(backup_path)) as source, closing(sqlite3.connect(f.store.registry.resolve('operational'))) as target:
                        source.backup(target)
                    expected, previous = 0, 2
                else:
                    deliver_audit(f.store, limit=1)
                    expected = previous = 1
                result = localize(f.store, f.guard, evidence='valid incomplete receiver')
                self.assertEqual(result['previous_receiver'], dict(received_sequence=expected, previous_acknowledged=previous, retained_sequence=2))
                self.assertEqual(audit_status(f.store)['pending'], 0)
                self.assertEqual(audit_status(f.store)['legacy_acknowledged'], expected)
                hold_fixture_rollback_window(f.store.registry.runtime_dir)
                rollback(f.store, f.guard, evidence='verify preserved incomplete tail')
                self.assertEqual(common_count(f, 'cleaner_audit_inbox'), 2)
                self.assertEqual(common_count(f, 'change_registry_facts'), 2)
                self.assertEqual(len(f.fake.writes), 1)

    def test_stale_or_missing_runtime_owner_never_exposes_legacy_copy(self):
        from apps.search_cluster_cleaner_separation_smoke import drain_audit
        for mutation in ['old_manifest', 'missing_manifest', 'old_manifest_and_marker', 'missing_manifest_and_old_marker']:
            with self.subTest(mutation=mutation), fixture() as f:
                split(f)
                self.run_once(f)
                drain_audit(f.store)
                old_manifest = f.store.manifest_path.read_text()
                marker = f.store.registry.runtime_dir / 'cleaner_storage_transition.json'
                old_marker = marker.read_text()
                localize(f.store, f.guard, evidence='own all cleaner history')
                if mutation.startswith('old_manifest'):
                    f.store.manifest_path.write_text(old_manifest)
                else:
                    f.store.manifest_path.unlink()
                if mutation.endswith('marker'):
                    marker.write_text(old_marker)
                attempts = []
                original = f.store.registry.session
                @contextmanager
                def observe(store_name, **options):
                    if store_name == 'operational' and options.get('mode') == 'rw':
                        attempts.append(options.get('operation'))
                    with original(store_name, **options) as c:
                        yield c
                with patch.object(f.store.registry, 'session', observe):
                    with self.assertRaises(CleanerError):
                        f.store.audit_source_descriptor()
                    with self.assertRaises(CleanerError):
                        with f.store.audit_source_transaction():
                            self.fail('stale owner yielded an annotation destination')
                    # Real startup schema path, next command and worker restart
                    # must fail before operational BEGIN/DDL or any WB dispatch.
                    with self.assertRaises(CleanerError):
                        f.store.initialize()
                    with self.assertRaises(CleanerError):
                        f.start()
                    with self.assertRaises(CleanerError):
                        with f.worker():
                            self.fail('stale owner regained a worker session')
                self.assertEqual(attempts, [])
                self.assertEqual(len(f.fake.writes), 1)

    def test_owner_reads_follow_external_seal_through_localize_phases(self):
        with fixture() as f:
            split(f)
            reads = {}
            def inspect(stage, transition):
                try:
                    reads[stage] = f.store.audit_source_descriptor()['mode']
                except CleanerError as exc:
                    reads[stage] = exc.code
            localize(f.store, f.guard, evidence='read owner boundaries', hook=inspect)
            for stage in ['after_freeze', 'after_intent', 'after_local_copy']:
                self.assertEqual(reads[stage], 'legacy')
            self.assertEqual(reads['after_guard'], 'storage_owner_unavailable')
            for stage in ['after_manifest', 'after_done', 'after_unfreeze']:
                self.assertEqual(reads[stage], 'local')

    def test_full_precutover_runtime_restore_uses_external_config_for_real_entries(self):
        import shutil
        from apps.search_cluster_cleaner_write_fixture import OWNER
        from apps import search_cluster_cleaner_self_service_worker as worker_entry
        from apps.search_cluster_cleaner_stage_e import _config
        from packages.application.search_cluster_cleaner_web import CleanerWeb
        from packages.application.storage_registry import StoreRegistry
        class StopWorker(BaseException):
            pass
        with fixture() as f:
            runtime = f.store.registry.runtime_dir
            backup = f.root / 'runtime-before-first-cutover'
            shutil.copytree(runtime, backup)
            self.activate(f)
            self.run_once(f)
            config = f.guard.directory / 'stage-e-config.json'
            package = f.guard.directory / 'synthetic-package.json'
            package.write_text('{}')
            config.write_text(json.dumps(dict(seller_id=f.account.seller_id, account_scope=f.account.account_scope,
                generation='g1', owner_username='owner', approved_package_path=str(package))))
            shutil.rmtree(runtime)
            shutil.copytree(backup, runtime)
            self.assertFalse(f.store.manifest_path.exists())
            self.assertFalse((runtime / 'cleaner_storage_transition.json').exists())
            envfile = f.root / 'empty.env'
            envfile.write_text('')
            (f.root / '.wb-core-runtime-sha').write_text('0' * 40)
            attempts = []
            original = StoreRegistry.session
            @contextmanager
            def observe(registry, store_name, **options):
                if store_name == 'operational' and options.get('mode') == 'rw':
                    attempts.append(options.get('operation'))
                with original(registry, store_name, **options) as c:
                    yield c
            env = dict(CLEANER_STAGE_E_CONFIG_PATH=str(config),
                       SELLER_PORTAL_CANONICAL_SUPPLIER_ID=f.account.seller_id,
                       CLEANER_ACCOUNT_SCOPE=f.account.account_scope, CLEANER_OPERATIONAL_GENERATION='g1',
                       CLEANER_OWNER_USERNAME='owner', CLEANER_APPROVED_PACKAGE_PATH=str(package))
            with patch.dict(os.environ, env), patch.object(StoreRegistry, 'session', observe):
                # Operations discovers the external binding even without either
                # runtime ownership file. Direct stage/worker use explicit args.
                with self.assertRaises(CleanerError):
                    CleanerStore(StoreRegistry(runtime)).audit_source_descriptor()
                with self.assertRaises(CleanerError):
                    _config(runtime, bootstrap=False, admission_dir=f.guard.directory)
                web = CleanerWeb.from_env(runtime)
                for read in [lambda: web.summary(OWNER), lambda: web.history(OWNER),
                             lambda: web.cleaner.run_detail('old-or-missing-request', OWNER)]:
                    with self.assertRaises(CleanerError):
                        read()
                with self.assertRaises(CleanerError):
                    web.cleaner.store.initialize()
                with self.assertRaises(CleanerError):
                    web.cleaner.start_run(dict(request_id='restored-runtime-new-request'), OWNER)
                with patch.object(worker_entry.time, 'sleep', side_effect=StopWorker), \
                     patch('apps.search_cluster_cleaner_stage_e.ROOT', f.root), \
                     patch('packages.adapters.search_cluster_cleaner_wb.CleanerWbSource.from_env', side_effect=AssertionError('unexpected WB client')):
                    with self.assertRaises(StopWorker):
                        worker_entry.run(runtime_dir=runtime, env_file=envfile, admission_dir=f.guard.directory)
                health = json.loads((f.guard.directory / 'self-service-worker-health.json').read_text())
                self.assertEqual(health['state'], 'storage_wait')
                self.assertEqual(health['reason'], 'CleanerError')
            self.assertEqual(attempts, [])
            self.assertEqual(len(f.fake.writes), 1)

    def test_default_cutover_is_authoritative(self):
        with fixture() as f:
            shadow = shadow_import(f.store, f.guard, evidence='synthetic')
            result = cutover(f.store, f.guard, evidence='synthetic', expected_shadow_digest=shadow['digest'])
            self.assertEqual(result['audit_mode'], 'local')
            self.assertEqual(f.store.audit_source_descriptor()['mode'], 'local')


if __name__ == '__main__':
    unittest.main(verbosity=2)
