"""Exercise the production split payment, statement and cost readers on disposable sources."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.cny_ledger_smoke import PAYMENT_TEXT, BANK_STATEMENT_TEXT, _seed_mapped_supplier_order
from packages.application import operator_supplier_financial as journal
from packages.application import supplier_payment_parts as parts
from packages.application.operator_supplier_shipments import readonly
from packages.application.operator_supplier_cost_proof import numerical_supplier_state
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
from packages.application.supplier_payment_distribution import PaymentDistributions
from packages.application.supplier_preparation_intents import drain_supplier_preparation_intents

DAY = "2026-05-13"
ACTOR = "test-operator"
FILE = b"%PDF-1.4 synthetic payment"
STATEMENT = b"%PDF-1.4 synthetic statement"
PAYEE = """Получатель*
Номер счета (IBAN)
Account number (IBAN)
11100000000000000000
Наименование, адрес, город, страна
Beneficiary Customer (Name, address, city, country)
59 TEST SUPPLIER LTD
CN"""


def extract(data, filename):
    if b"statement" in data:
        text = BANK_STATEMENT_TEXT.replace("785 087,50", "100,00").replace("785087.50", "100.00")
        text = text.replace("172.72", "0.03").replace("785.09", "0.05").replace("15 623.24", "0.09")
    else:
        text = (
            PAYMENT_TEXT.replace("785087,50", "100,00")
            .replace("59 Получатель\n12345678901234567890 TEST SUPPLIER LTD", PAYEE)
            .replace("CN-1 от 01.05.2026", "CN-1 DD 01.05.2026")
        )
    return text, {"method": "fixture"}, []


def seed(directory):
    rt = RegistryUploadDbBackedRuntime(runtime_dir=Path(directory))
    for number, sid in enumerate(("INV-1", "INV-2", "INV-3", "FOREIGN"), 1):
        _seed_mapped_supplier_order(rt, sid, nm_id=1000 + number)
        order = rt.load_supplier_shipment(sid)
        header = {
            **order["header"],
            "invoice_amount_total": 120,
            "product_amount_total": 120,
            "declared_invoice_total": 120,
        }
        if sid == "FOREIGN":
            header["supplier_name"] = "TEST"
        lines = [{**row, "amount": 120, "unit_price": 120} for row in order["lines"]]
        rt.save_supplier_shipment(header=header, lines=lines)
    entry = RegistryUploadHttpEntrypoint(runtime_dir=rt.runtime_dir, runtime=rt)
    entry.cny_ledger_block.pdf_text_extractor = extract
    entry.supplier_financial_documents_block.pdf_text_extractor = extract
    return rt, entry


def fund(ledger):
    ledger.create_opening_balance({"operation_date": "2026-05-01", "cny_amount": "200", "rub_value": "2000"})


def instruction(card, request_id, amounts, *, action="confirm"):
    return {
        "request_id": request_id,
        "action": action,
        "revision": card["revision"],
        "evidence": card["evidence"],
        "execution_date": DAY,
        "comment": "Уточнены суммы по инвойсам",
        "lines": [
            {
                "shipment_id": sid,
                "amount_cny": amount,
                "purpose": "settlement" if sid == "INV-1" else "advance",
            }
            for sid, amount in amounts
        ],
    }


def main():
    with TemporaryDirectory(prefix="split-payment-") as directory:
        rt, entry = seed(directory)
        ledger = entry.cny_ledger_block
        service = PaymentDistributions(ledger)
        draft = service.stage(FILE, "payment.pdf", ACTOR, "INV-1")
        did = draft["document_id"]
        assert service.stage(FILE, "same.pdf", ACTOR, "INV-2")["document_id"] == did
        twin = service.stage(FILE + b" variant", "variant.pdf", ACTOR)
        assert set(row["shipment_id"] for row in draft["candidates"]) == {"INV-1", "INV-2", "INV-3"}
        assert service.read(did, file=True)[0] == FILE
        initial = [("INV-1", "73.00"), ("INV-2", "27.00")]
        draft = service.save(did, instruction(draft, "save-draft", initial, action="draft"), ACTOR)
        assert not draft["payment_applied"] and not rt.list_cny_ledger_operations()
        try:
            service.save(did, instruction(draft, "no-funding", initial), ACTOR)
        except ValueError as error:
            assert "CNY" in str(error), error
        else:
            raise AssertionError("Unfunded debit was accepted")

        fund(ledger)
        ready = service.read(did)
        first = instruction(ready, "first-funded", initial)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: service.save(did, first, ACTOR), range(2)))
        assert all(row["payment_applied"] for row in results), results[0]["processing"]
        assert results[0]["acceptance"]["operation_id"] == results[1]["acceptance"]["operation_id"]
        original_operation = next(
            row for row in rt.list_cny_ledger_operations() if row["source_document_id"] == did
        )
        assert Decimal(original_operation["rub_value_delta"]) == -1000
        try:
            service.save(
                twin["document_id"],
                instruction(service.read(twin["document_id"]), "other-original", initial),
                ACTOR,
            )
        except ValueError as error:
            assert "реквизит" in str(error), error
        else:
            raise AssertionError("Two distinct scans created two cash operations")

        bank = entry.supplier_financial_documents_block
        a = service.statement(did, bank, body=STATEMENT, filename="statement.pdf")
        b = service.statement(did, bank, body=STATEMENT, filename="other-filename.pdf")
        (group,) = a["groups"]
        assert group["atomic_count"] == 3 and group["currency"] == "CNY", group

        def confirm(preview):
            return entry.handle_supplier_financial_document_confirm_import_request(
                preview["bank_order_id"],
                preview["document_id"],
                selected_operation_ids=[group["logical_fee_id"]],
                expected_source_sha256=preview["source_sha256"],
                expected_target_revision=preview["target_revision"],
            )

        confirm(a)
        assert confirm(b)["idempotent"]
        ledger.replay_ledger(reason="test-fee")
        fees = service.read(did)["fees"]
        assert len(fees) == 3 and all(
            sum(map(Decimal, fee["parts"].values())) == Decimal(str(fee["amount"])) for fee in fees
        )
        before = rt.list_cny_ledger_operations()
        revised = service.save(
            did,
            instruction(service.read(did), "new-invoices", [("INV-2", "50.00"), ("INV-3", "50.00")]),
            ACTOR,
        )
        assert len(revised["confirmed_distribution"]["history"]) == 1 and revised["payment_applied"]
        ledger.replay_ledger(reason="test-correction")
        drain_supplier_preparation_intents(rt)
        after = rt.list_cny_ledger_operations()
        assert [(r["operation_id"], r["cny_delta"], r["rub_value_delta"]) for r in before] == [
            (r["operation_id"], r["cny_delta"], r["rub_value_delta"]) for r in after
        ]
        with closing(readonly(rt.db_path)) as conn:
            child = conn.execute(
                f"SELECT operation_id FROM {journal.CHILDREN} WHERE subject_id=? ORDER BY revision DESC LIMIT 1",
                (did,),
            ).fetchone()[0]
            assert {
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT shipment_id FROM {journal.SCOPES} WHERE parent_operation_id=?", (child,)
                )
            } >= {"INV-1", "INV-2", "INV-3"}
            for sid in ("INV-2", "INV-3"):
                state, allocation = numerical_supplier_state(conn, sid, business_day=DAY)
                assert (
                    state["calculation_available"]
                    and sum(
                        Decimal(r["source_amount_rub"])
                        for r in allocation["component_controls"]
                        if r["component_key"] == "supplier_payment"
                    )
                    == 500
                )
                assert service.read(did)["fees"][0]["parts"].keys() == {"INV-2", "INV-3"}
            assert not any(
                op.get("bank_payment_id") == did
                for op in parts.scoped_sources(conn, "INV-1")["cny_operations"]
            )
        for sid in ("INV-2", "INV-3"):
            documents = entry.handle_supplier_order_documents_list_request(sid, refresh_saved_parses=False)
            payment = next(row for row in documents["required_documents"] if row.get("document_id") == did)
            assert (
                payment["allocation_comment"]
                and "50.00" in payment["allocation_comment"]
                and payment["download_path"]
            )
    assert parts.portions("0.02", [{"shipment_id": s, "amount_cny": "1.00"} for s in "CAB"]) == {
        "A": "0.01",
        "B": "0.01",
        "C": "0.00",
    }
    print("Split supplier payment, drafts, simultaneous submit, CNY fees, revisions and dated costs: OK")


if __name__ == "__main__":
    main()
