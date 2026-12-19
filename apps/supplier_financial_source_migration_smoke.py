#!/usr/bin/env python3
"""Prove active bank migration and non-destructive deployment on local stores."""

from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps import supplier_financial_source_migration as migration, wb_autoanswers_activation as activation  # noqa: E402
from apps.supplier_financial_source_migration import MANIFEST_FILENAME, _fingerprint, run  # noqa: E402
from packages.application.finance_raw_storage import (  # noqa: E402
    bind_generation_identity, ensure_operational_schema, ensure_raw_schema,
)
from packages.application.registry_upload_db_backed_runtime import (  # noqa: E402
    DB_FILENAME, RegistryUploadDbBackedRuntime,
)
from packages.application.storage_registry import (  # noqa: E402
    MANIFEST_FILENAME as STORAGE_MANIFEST, atomic_write_manifest, build_manifest,
)
from packages.application.supplier_financial_documents import (  # noqa: E402
    SupplierFinancialDocumentsBlock,
)


STAMP = "2026-07-26T09:00:00Z"
TABLE = "sheet_vitrina_v1_supplier_financial_documents"
INDEX = "sheet_vitrina_v1_supplier_financial_sources"
MARKER = "sheet_vitrina_v1_supplier_financial_source_migrations"


@contextmanager
def _refused(reason):
    try:
        yield
    except (ValueError, sqlite3.Error) as exc:
        assert reason in str(exc), exc
    else:
        raise AssertionError("unsafe bank source admitted: " + reason)


def _activate(root: Path) -> dict:
    # Exercise the exact installer branch, substituting service control and
    # external dependencies only. Everything on disk is a temporary fixture.
    with (patch.dict(os.environ, {"WB_AUTOANSWERS_FORCE_OFF": "true"}),
          patch.object(activation, "_deployment_quiesce", return_value=nullcontext({"applied": True})),
          patch.object(activation, "_dependency_status", return_value={"frozen_boundary_verified": True})):
        result = activation.run(action="prepare-deploy", runtime_dir=root)
    assert result["status"] == "ready"
    return result["supplier_financial_sources"]


def _files(paths):
    return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in paths}


def _first_install():
    for empty_db in (False, True):
        with TemporaryDirectory(prefix="supplier-deploy-first-") as directory:
            root = Path(directory).resolve()
            if empty_db:
                (root / DB_FILENAME).touch()
            with patch.object(migration, "_ensure_schema", side_effect=ValueError("bootstrap failure")):
                with _refused("bootstrap failure"):
                    _activate(root)
            assert not (root / activation.AUTOANSWERS_DB_FILENAME).exists()
            assert _activate(root)["status"] == _activate(root)["status"] == "not_required"
            assert (root / DB_FILENAME).stat().st_size > 0
    for prior in ("generations", "supplier_financial_orphan_quarantine", "supplier_financial_documents"):
        with TemporaryDirectory(prefix="supplier-deploy-lost-") as directory:
            root = Path(directory).resolve()
            (root / prior).mkdir()
            with _refused("generation file is missing"):
                _activate(root)
            assert not (root / DB_FILENAME).exists()
    with TemporaryDirectory(prefix="supplier-deploy-incomplete-") as directory:
        root = Path(directory).resolve()
        with closing(sqlite3.connect(root / DB_FILENAME)) as db, db:
            db.execute("CREATE TABLE previous_state(id)")
        with _refused("financial document store is not initialized"):
            _activate(root)


def _bank(runtime, name):
    bank = runtime.runtime_dir / "supplier_financial_documents/files/order" / name / "source.pdf"
    bank.parent.mkdir(parents=True)
    bank.write_bytes(name.encode())
    digest = hashlib.sha256(bank.read_bytes()).hexdigest()
    runtime.save_supplier_financial_document(document={
        "document_id": "bank", "supplier_order_id": "order", "document_type": "bank_fee_statement",
        "original_filename": bank.name, "stored_file_path": str(bank.relative_to(runtime.runtime_dir)),
        "file_content_type": "application/pdf", "file_sha256": digest, "uploaded_at": STAMP,
        "updated_at": STAMP, "parse_status": "confirmed", "normalized_parse": {}, "raw_parse": {},
    }, expense_lines=[])
    return bank, digest


def _legacy_receipt(root):
    prior = json.loads((root / MANIFEST_FILENAME).read_text())
    plan = prior["plan"] = {key: prior["plan"][key] for key in ("contract_name", "groups")}
    prior["plan_fingerprint"] = plan["plan_fingerprint"] = _fingerprint(plan)
    prior["orphan_lifecycle"] = {"expired_deleted": ["historical"]}
    return prior


def _cutover(root: Path) -> RegistryUploadDbBackedRuntime:
    generation = root / "generations" / "active"
    generation.mkdir(parents=True)
    fingerprint = "sha256:" + "a" * 64
    for store, schema in (("finance_raw", ensure_raw_schema), ("operational", ensure_operational_schema)):
        with closing(sqlite3.connect(generation / (store + ".sqlite3"))) as db, db:
            db.row_factory = sqlite3.Row
            schema(db)
            bind_generation_identity(db, logical_store=store, generation_id=store + "-active",
                                     generation_epoch="active", source_fingerprint=fingerprint)
    manifest = build_manifest(
        state="cutover", canonical_source="split", generation_epoch="active",
        raw_generation_id="finance_raw-active", raw_relative_path="generations/active/finance_raw.sqlite3",
        raw_watermark="0", operational_generation_id="operational-active",
        operational_relative_path="generations/active/operational.sqlite3", operational_watermark="fixture",
        rollback_generation_id="monolith", source_fingerprint=fingerprint,
    )
    atomic_write_manifest(root / STORAGE_MANIFEST, manifest)
    runtime = RegistryUploadDbBackedRuntime(runtime_dir=root)
    runtime.save_supplier_shipment(header={"shipment_id": "order", "invoice_no": "fixture",
        "created_at": STAMP, "updated_at": STAMP, "currency": "CNY", "shipment_date": STAMP[:10]}, lines=[])
    return runtime


def _split_activation():
    with TemporaryDirectory(prefix="supplier-deploy-cutover-") as directory:
        root = Path(directory).resolve()
        activation.AutoanswersRepository(runtime_dir=root, env={})
        runtime = _cutover(root)
        files = root / "supplier_financial_documents" / "files" / "order"
        quarantine = root / "supplier_financial_orphan_quarantine" / "order"
        retained = []
        for doc, kind, status in (
            ("current", "logistics_invoice", "confirmed"),
            ("archived", "customs_declaration", "excluded"),
            ("missing", "logistics_invoice", "confirmed"),
            ("bank", "bank_fee_statement", "confirmed"),
        ):
            path = files / doc / "source.pdf"
            body = b"%PDF-1.4\n" + doc.encode()
            actual = quarantine / doc / "source.pdf" if doc == "missing" else path
            actual.parent.mkdir(parents=True)
            actual.write_bytes(body)
            retained.append(actual)
            runtime.save_supplier_financial_document(document={
                "document_id": doc, "supplier_order_id": "order", "document_type": kind,
                "original_filename": path.name, "stored_file_path": str(path.relative_to(root)),
                "file_content_type": "application/pdf", "file_sha256": hashlib.sha256(body).hexdigest(),
                "uploaded_at": STAMP, "updated_at": STAMP, "parse_status": status,
                "normalized_parse": {"document_type": kind}, "raw_parse": {}, "parser_version": "fixture",
            }, expense_lines=[])
        # Different old generation, one legacy-only reference and an expired
        # quarantine collision. Neither tree is in scope for installation.
        old = files / "older" / "source.pdf"
        old.parent.mkdir()
        old.write_bytes(b"retained generation")
        collision = quarantine / "missing" / "source.pdf.older"
        collision.write_bytes(b"older quarantine entry")
        latest = root / "supplier_financial_orphan_lifecycle_latest.json"
        latest.write_text('{"quarantined":[{"fixture":true}]}')
        retained.extend((old, collision, latest))
        with closing(sqlite3.connect(root / DB_FILENAME)) as db, db:
            db.execute(f"CREATE TABLE {TABLE}(document_id, document_type, file_sha256, stored_file_path)")
            db.execute(f"INSERT INTO {TABLE} VALUES('legacy','bank_fee_statement',?,?)",
                       (hashlib.sha256(old.read_bytes()).hexdigest(), str(old.relative_to(root))))
        age = time.time() - 31 * 86400
        for path in retained:
            os.utime(path, (age, age))
        originals = _files([*retained, root / DB_FILENAME, root / STORAGE_MANIFEST])
        before = {row["document_id"]: row["stored_file_path"] for row in runtime.list_supplier_financial_documents_all()}
        (root / STORAGE_MANIFEST).rename(root / "missing-manifest")
        try:
            _activate(root)
        except ValueError as exc:
            assert "storage manifest missing" in str(exc)
        else:
            raise AssertionError("cutover silently fell back to the retained monolith")
        (root / "missing-manifest").rename(root / STORAGE_MANIFEST)
        assert _files(originals) == originals
        for expected in ("applied", "already_applied"):
            result = _activate(root)
            assert result["status"] == expected and result["document_count"] == 1
            assert result["orphan_lifecycle"]["status"] == "disabled"
            assert _files(originals) == originals
            assert not (root / before["missing"]).exists()
            after = {row["document_id"]: row["stored_file_path"] for row in runtime.list_supplier_financial_documents_all()}
            assert after["bank"] != before["bank"] and (root / after["bank"]).samefile(root / before["bank"])
            assert {**after, "bank": before["bank"]} == before
        # A receipt from an earlier deployment predates generation binding.
        # A clean current store needs no write and must not inherit that receipt.
        path = root / MANIFEST_FILENAME
        prior = _legacy_receipt(root)
        path.write_text(json.dumps(prior))
        originals.update(_files([path]))
        with patch.object(RegistryUploadDbBackedRuntime, "migrate_supplier_financial_source_paths",
                          side_effect=AssertionError("unexpected migration")):
            result = _activate(root)
        assert result["status"] == "not_required" and not result["orphan_lifecycle"]["expired_deleted"]
        assert _files(originals) == originals
        # A retained hard link must not mask a missing selected source or
        # be used for an automatic restore of that path.
        canonical = root / after["bank"]
        canonical.rename(root / "unavailable")
        try:
            _activate(root)
        except ValueError as exc:
            assert "source file is missing" in str(exc)
        else:
            raise AssertionError("missing bank source accepted")
        assert not canonical.exists() and _files(originals) == originals
        (root / "unavailable").rename(canonical)
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            db.execute("DELETE FROM sheet_vitrina_v1_supplier_financial_sources")
        try:
            run(action="apply", runtime_dir=root)
        except ValueError as exc:
            assert "source index is missing" in str(exc)
        else:
            raise AssertionError("canonical statement without a source index accepted")
        assert _files(originals) == originals


def _refusals():
    with TemporaryDirectory(prefix="supplier-deploy-refuse-") as directory:
        root = Path(directory).resolve()
        runtime = _cutover(root)
        bank, digest = _bank(runtime, "bank")
        original = _files([bank])

        def refuses(reason):
            with _refused(reason):
                run(action="apply", runtime_dir=root)
            assert _files(original) == original
            assert not (root / DB_FILENAME).exists()

        manifest = root / STORAGE_MANIFEST
        saved = manifest.read_bytes()
        manifest.write_bytes(saved.replace(b'"active"', b'"tampered"'))
        refuses("manifest")
        manifest.write_bytes(saved)
        runtime.db_path.rename(root / "unavailable")
        refuses("generation file is missing")
        (root / "unavailable").rename(runtime.db_path)
        for invalid, reason in (("bad", "identity is incomplete"), ("a" * 64, "hash mismatch")):
            with closing(sqlite3.connect(runtime.db_path)) as db, db:
                db.execute(f"UPDATE {TABLE} SET file_sha256=?", (invalid,))
            refuses(reason)
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            db.execute(f"UPDATE {TABLE} SET file_sha256=?", (digest,))
            db.execute("UPDATE sheet_vitrina_v1_supplier_financial_sources SET stored_file_path=?",
                       ("supplier_financial_documents/files/unrelated.pdf",))
        refuses("source path disagreement")
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            db.execute(f"UPDATE {INDEX} SET source_sha256='other'")
        refuses("source index is missing")
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            assert db.execute(f"SELECT COUNT(*) FROM {MARKER}").fetchone()[0] == 0
            db.execute(f"UPDATE {INDEX} SET source_sha256=?", (digest,))
            db.execute("UPDATE sheet_vitrina_v1_supplier_financial_sources SET stored_file_path=?",
                       (str(bank.relative_to(root)),))
        target = root / "supplier_financial_sources/sha256" / digest[:2] / digest / "source.pdf"
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            db.execute("""INSERT INTO sheet_vitrina_v1_cny_documents(document_id,document_type,source,
                       stored_file_path,natural_key,uploaded_at,created_at,updated_at,status)
                       VALUES ('fee','fee','test',?,'fixture',?,?,?,'excluded')""",
                       (str(target), STAMP, STAMP, STAMP))
        refuses("conflicting financial source reference")
        assert not target.exists()
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            db.execute("DELETE FROM sheet_vitrina_v1_cny_documents")
        target.parent.mkdir(parents=True)
        target.write_bytes(b"wrong existing target")
        refuses("hash mismatch")
        assert target.read_bytes() == b"wrong existing target"
        target.unlink()
        target.symlink_to(bank)
        refuses("invalid financial source path")
        target.unlink()
        assert not (root / MANIFEST_FILENAME).exists()
        migrate = RegistryUploadDbBackedRuntime.migrate_supplier_financial_source_paths

        def lose_manifest(self, **kwargs):
            manifest.rename(root / "unavailable")
            return migrate(self, **kwargs)

        with patch.object(RegistryUploadDbBackedRuntime, "migrate_supplier_financial_source_paths", lose_manifest):
            refuses("generation file is missing")
        (root / "unavailable").rename(manifest)

        def race(self, **kwargs):
            with closing(sqlite3.connect(self.db_path)) as db, db:
                db.execute(f"UPDATE {TABLE} SET document_id='different'")
            return migrate(self, **kwargs)

        with patch.object(RegistryUploadDbBackedRuntime, "migrate_supplier_financial_source_paths", race):
            refuses("references or migration marker changed")
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            assert db.execute(f"SELECT COUNT(*) FROM {MARKER}").fetchone()[0] == 0
            assert db.execute(f"SELECT stored_file_path FROM {TABLE}").fetchone()[0] == str(bank.relative_to(root))
        with _refused("confirmed applied plan"):
            run(action="rollback", runtime_dir=root)
        refuses("prepared financial source migration plan changed")
        with closing(sqlite3.connect(runtime.db_path)) as db, db:
            db.execute("UPDATE finance_operational_schema_meta SET generation_id='other'")
        refuses("identity")


def _legacy_rollback():
    with TemporaryDirectory(prefix="supplier-legacy-rollback-") as directory:
        root = Path(directory).resolve()
        old_store = RegistryUploadDbBackedRuntime(runtime_dir=root)
        old_store.save_supplier_shipment(header={"shipment_id": "order", "invoice_no": "fixture",
            "created_at": STAMP, "updated_at": STAMP, "currency": "CNY", "shipment_date": STAMP[:10]}, lines=[])
        old, digest = _bank(old_store, "old")
        with closing(sqlite3.connect(old_store.db_path)) as db, db:
            db.execute(f"DROP TABLE {INDEX}")
        with patch.object(RegistryUploadDbBackedRuntime, "_require_financial_source_state",
                          side_effect=ValueError("after schema upgrade")):
            with _refused("after schema upgrade"):
                run(action="apply", runtime_dir=root)
        assert run(action="apply", runtime_dir=root)["status"] == "applied"
        receipt = root / MANIFEST_FILENAME
        prior = _legacy_receipt(root)
        prior["removed_legacy_paths"] = [str(old.relative_to(root))]
        old.unlink()
        receipt.write_text(json.dumps(prior))
        with closing(sqlite3.connect(old_store.db_path)) as db, db:
            db.execute(f"UPDATE {MARKER} SET manifest_sha256=?,result_json=?", (
                prior["plan_fingerprint"], json.dumps({"plan_fingerprint": prior["plan_fingerprint"]})))
        old_store.save_supplier_financial_document(document={
            "document_id": "excluded", "supplier_order_id": "order", "document_type": "logistics_invoice",
            "stored_file_path": str(old), "original_filename": "old.pdf", "file_content_type": "application/pdf",
            "file_sha256": "b" * 64, "uploaded_at": STAMP, "updated_at": STAMP, "parse_status": "excluded",
            "normalized_parse": {}, "raw_parse": {},
        }, expense_lines=[])
        with _refused("conflicting financial source reference"):
            run(action="rollback", runtime_dir=root)
        assert not old.exists() and json.loads(receipt.read_text()) == prior
        with closing(sqlite3.connect(old_store.db_path)) as db, db:
            db.execute(f"UPDATE {TABLE} SET file_sha256=? WHERE document_id='excluded'", (digest,))
            db.execute("""INSERT INTO sheet_vitrina_v1_cny_documents(document_id,document_type,source,
                       stored_file_path,natural_key,uploaded_at,created_at,updated_at,status)
                       VALUES ('fee','fee','test',?,'fixture',?,?,?,'excluded')""",
                       (str(old.relative_to(root)), STAMP, STAMP, STAMP))
        with _refused("conflicting financial source reference"):
            run(action="rollback", runtime_dir=root)
        assert not old.exists() and json.loads(receipt.read_text()) == prior
        with closing(sqlite3.connect(old_store.db_path)) as db, db:
            db.execute("UPDATE sheet_vitrina_v1_cny_documents SET file_sha256=?", (digest,))
        assert run(action="rollback", runtime_dir=root)["readback_confirmed"]
        assert old.read_bytes() == b"old"
        # An old generation's genuine document ID is reused for a different
        # bank statement. Its receipt cannot restore a link or remove a marker.
        old.unlink()
        active = _cutover(root)
        new, _ = _bank(active, "new")
        applied = run(action="apply", runtime_dir=root)
        selected = root / applied["plan"]["groups"][0]["target_path"]
        receipt.write_text(json.dumps(prior))
        originals = _files([new, selected, receipt, old_store.db_path])
        before = migration.build_plan(root)
        with _refused("rollback documents or commit changed"):
            run(action="rollback", runtime_dir=root)
        assert migration.build_plan(root) == before and _files(originals) == originals and not old.exists()
        receipt.write_text(json.dumps(applied))
        restore = RegistryUploadDbBackedRuntime.restore_supplier_financial_source_paths

        def race(self, **kwargs):
            with closing(sqlite3.connect(self.db_path)) as db, db:
                db.execute(f"UPDATE {MARKER} SET manifest_sha256='foreign'")
            return restore(self, **kwargs)

        with patch.object(RegistryUploadDbBackedRuntime, "restore_supplier_financial_source_paths", race):
            with _refused("references or migration marker changed"):
                run(action="rollback", runtime_dir=root)
        after = migration.build_plan(root)
        assert after["previous_marker"][1] == "foreign" and after["groups"] == before["groups"]
        assert json.loads(receipt.read_text()) == applied


def main() -> None:
    with TemporaryDirectory(prefix="supplier-source-migration-") as directory:
        runtime_dir = Path(directory) / "runtime"
        runtime = RegistryUploadDbBackedRuntime(runtime_dir=runtime_dir)
        body = b"%PDF-1.4\nsame VTB statement source\n"
        source_sha256 = hashlib.sha256(body).hexdigest()
        old_paths: dict[str, str] = {}
        for index in (1, 2):
            shipment_id = f"source-migration-{index}"
            document_id = f"fdoc_source_migration_{index}"
            runtime.save_supplier_shipment(
                header={
                    "shipment_id": shipment_id,
                    "created_at": STAMP,
                    "updated_at": STAMP,
                    "shipment_date": "2026-07-26",
                    "invoice_no": f"MIGRATION-{index}",
                    "currency": "CNY",
                },
                lines=[],
            )
            source = (
                runtime_dir
                / "supplier_financial_documents"
                / "files"
                / shipment_id
                / document_id
                / "statement.pdf"
            )
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(body)
            old_paths[document_id] = str(source.relative_to(runtime_dir))
            runtime.save_supplier_financial_document(
                document={
                    "document_id": document_id,
                    "supplier_order_id": shipment_id,
                    "document_type": "bank_fee_statement",
                    "original_filename": "statement.pdf",
                    "stored_file_path": old_paths[document_id],
                    "file_content_type": "application/pdf",
                    "file_sha256": source_sha256,
                    "uploaded_at": STAMP,
                    "updated_at": STAMP,
                    "parse_status": "confirmed",
                    "normalized_parse": {
                        "document_type": "bank_fee_statement",
                        "account_currency": "RUB",
                        "operations": [],
                        "fee_rows": [],
                    },
                    "raw_parse": {},
                    "parser_version": "fixture-v1",
                },
                expense_lines=[],
            )
        orphan = (
            runtime_dir
            / "supplier_financial_documents"
            / "files"
            / "orphan-shipment"
            / "orphan-document"
            / "statement.pdf"
        )
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(body)
        old_epoch = time.time() - 2 * 24 * 60 * 60
        os.utime(orphan, (old_epoch, old_epoch))

        originals = _files([orphan, *(runtime_dir / p for p in old_paths.values())])
        planned = run(action="dry-run", runtime_dir=runtime_dir)
        if len(planned.get("groups") or []) != 1:
            raise AssertionError(f"migration plan did not dedupe the SHA: {planned}")
        with patch.object(
            RegistryUploadDbBackedRuntime,
            "migrate_supplier_financial_source_paths",
            side_effect=RuntimeError("injected pre-database interruption"),
        ):
            try:
                run(action="apply", runtime_dir=runtime_dir)
            except RuntimeError as exc:
                if "injected pre-database interruption" not in str(exc):
                    raise
            else:
                raise AssertionError("migration interruption was not raised")
        prepared_manifest = json.loads(
            (
                runtime_dir / "supplier_financial_source_migration_v1.json"
            ).read_text(encoding="utf-8")
        )
        if prepared_manifest.get("status") != "prepared":
            raise AssertionError("pre-change migration manifest was not durable")
        if not all((runtime_dir / path).is_file() for path in old_paths.values()):
            raise AssertionError("pre-database interruption removed legacy sources")
        applied = run(action="apply", runtime_dir=runtime_dir)
        if (
            applied.get("status") != "applied"
            or applied.get("group_count") != 1
            or applied.get("document_count") != 2
            or not (applied.get("readback") or {}).get("readback_confirmed")
        ):
            raise AssertionError(f"migration apply failed: {applied}")
        # Model loss of the final receipt after the same SQLite commit.
        (runtime_dir / MANIFEST_FILENAME).write_text(json.dumps(prepared_manifest))
        with patch.object(RegistryUploadDbBackedRuntime, "migrate_supplier_financial_source_paths",
                          side_effect=AssertionError("uncertain write replayed")):
            marker = "sheet_vitrina_v1_supplier_financial_source_migrations"
            with closing(sqlite3.connect(runtime.db_path)) as db, db:
                db.execute(f"UPDATE {marker} SET manifest_sha256='other'")
            try:
                run(action="apply", runtime_dir=runtime_dir)
            except ValueError as exc:
                assert "commit not confirmed" in str(exc)
            else:
                raise AssertionError("wrong commit accepted")
            assert json.loads((runtime_dir / MANIFEST_FILENAME).read_text()) == prepared_manifest
            with closing(sqlite3.connect(runtime.db_path)) as db, db:
                db.execute(f"UPDATE {marker} SET manifest_sha256=?", (prepared_manifest["plan_fingerprint"],))
            assert run(action="apply", runtime_dir=runtime_dir) == applied
            receipt = runtime_dir / MANIFEST_FILENAME
            receipt.write_text(json.dumps({**applied, "applied_at": "other"}))
            try:
                run(action="apply", runtime_dir=runtime_dir)
            except ValueError as exc:
                assert "timestamp disagreement" in str(exc)
            else:
                raise AssertionError("inconsistent applied receipt accepted")
            receipt.write_text(json.dumps(applied))
        lifecycle = dict(applied.get("orphan_lifecycle") or {})
        assert lifecycle["status"] == "disabled"
        assert not (lifecycle["quarantined"] or lifecycle["expired_deleted"] or applied["removed_legacy_paths"])
        assert _files(originals) == originals
        target = (
            runtime_dir
            / "supplier_financial_sources"
            / "sha256"
            / source_sha256[:2]
            / source_sha256
            / "source.pdf"
        )
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != source_sha256:
            raise AssertionError("content-addressed source readback failed")
        for document_id in old_paths:
            stored = next(
                item
                for item in runtime.list_supplier_financial_documents_all()
                if item["document_id"] == document_id
            )
            if stored["stored_file_path"] != str(target.relative_to(runtime_dir)):
                raise AssertionError("document was not relinked to exact source")
        runtime.save_supplier_shipment(
            header={
                "shipment_id": "source-migration-reuse",
                "created_at": STAMP,
                "updated_at": STAMP,
                "shipment_date": "2026-07-26",
                "invoice_no": "MIGRATION-REUSE",
                "currency": "CNY",
            },
            lines=[],
        )

        def unexpected_reparse(*_args: object, **_kwargs: object) -> str:
            raise AssertionError("same SHA was parsed again")

        block = SupplierFinancialDocumentsBlock(
            runtime=runtime,
            timestamp_factory=lambda: STAMP,
            pdf_text_extractor=unexpected_reparse,
        )
        # The sibling smoke runs without Excel dependencies. Isolate only
        # the warehouse summary rendered after the bank preview is built.
        with patch.object(block, "_with_canonical_exact_cost", side_effect=lambda _, summary: summary):
            reused = block.upload_bank_fee_statement_preview(
                "source-migration-reuse",
                file_bytes=body,
                uploaded_filename="statement-reused.pdf",
                uploaded_content_type="application/pdf",
            )
        if reused.get("source_sha256") != source_sha256:
            raise AssertionError("same-SHA source parse was not reused")
        repeated = run(action="apply", runtime_dir=runtime_dir)
        if repeated.get("status") != "already_applied" or not repeated.get(
            "idempotent"
        ):
            raise AssertionError("source migration repeat is not a no-op")

        write = migration._write_private_json

        def lose_receipt(path, payload):
            if payload["status"] == "rolled_back":
                raise ValueError("lost rollback receipt")
            write(path, payload)

        with patch.object(migration, "_write_private_json", lose_receipt):
            with _refused("lost rollback receipt"):
                run(action="rollback", runtime_dir=runtime_dir)
        with _refused("rollback requires explicit completion"):
            run(action="apply", runtime_dir=runtime_dir)
        with patch.object(RegistryUploadDbBackedRuntime, "restore_supplier_financial_source_paths",
                          side_effect=AssertionError("rollback replayed")):
            rolled_back = run(action="rollback", runtime_dir=runtime_dir)
        if not rolled_back.get("readback_confirmed"):
            raise AssertionError(f"source migration rollback failed: {rolled_back}")
        assert _files(originals) == originals
        assert target.samefile(runtime_dir / next(iter(old_paths.values())))
        assert {doc["document_id"]: doc["stored_file_path"]
                for doc in runtime.list_supplier_financial_documents_all()} == old_paths
    _split_activation()
    _refusals()
    _first_install()
    _legacy_rollback()
    print("supplier_financial_source_migration_smoke: OK")


if __name__ == "__main__":
    main()
