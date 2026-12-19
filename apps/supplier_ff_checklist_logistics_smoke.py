"""China receipt logistics checklist with synthetic bills and a query-only SQL snapshot."""
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages.application import supplier_ff_checklist as checklist
from packages.application import supplier_ff_checklist_logistics as logistics
from packages.application import supplier_shared_document_allocation as shared
from packages.application.ff_pool_surfaces import FfPoolSurfaceError


CHINA = "Guangzhou (China) -> Suifenhe (China)"
BORDER = "г. Суйфэньхэ (КНР) — г. Пограничный (РФ)"
RUSSIA = "Пограничный → Москва"
DAY = "2026-07-06"


def bill(key, route, amount, *, owner="order"):
    doc = dict(document_id="doc-" + key, document_number=key, document_date=DAY,
               supplier_order_id=owner, document_type="logistics_invoice", vendor="Тестовый перевозчик",
               parse_status="parsed", route=route, currency="RUB", total_amount=amount,
               total_amount_rub=amount, normalized_parse_json="{}", stored_file_path="",
               file_sha256=sha256(key.encode()).hexdigest())
    # The parser can assign this category to domestic freight too.
    line = dict(line_id="line-" + key, financial_document_id=doc["document_id"], supplier_order_id=owner,
                status="confirmed", category="border_expedition", currency="RUB", amount=amount, amount_rub=amount)
    return doc, line


def changed(pair, *, line=None, **fields):
    return {**pair[0], **fields}, {**pair[1], **(line or {})}


class Logistics(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.extract = self.enterContext(patch.object(logistics, "extract_pdf_text_layer"))
        self.china = bill("101", CHINA, "100.15")
        self.border = bill("102", BORDER, "50.00")
        self.russia = bill("103", RUSSIA, "200.36")

    def check(self, *current, peers=(), extra_lines=()):
        # Other orders and excluded versions remain in SQL, outside the checked card.
        all_bills = current + tuple(peers)
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(f"CREATE TABLE {checklist.SHIPMENTS} (shipment_id TEXT PRIMARY KEY, archived_at TEXT)")
            owners = {doc["supplier_order_id"] for doc, _ in all_bills}
            conn.executemany(f"INSERT INTO {checklist.SHIPMENTS} VALUES (?, NULL)", [(sid,) for sid in owners])
            for index, table in enumerate((checklist.DOCS, checklist.LINES)):
                columns = self.china[index].keys()
                conn.execute(f"CREATE TABLE {table} ({','.join(columns)})")
                params = ",".join(":" + name for name in columns)
                rows = [b[index] for b in all_bills]
                if table == checklist.LINES:
                    rows.extend(extra_lines)
                conn.executemany(f"INSERT INTO {table} VALUES ({params})", rows)
            conn.commit()
            conn.execute("PRAGMA query_only=ON")
            return logistics.logistics_check([d for d, _ in current], [l for _, l in current] + list(extra_lines),
                                             runtime_dir=self.root, conn=conn)

    def blocked(self, *current, reason=None, **kwargs):
        result = self.check(*current, **kwargs)
        self.assertEqual(result["status"], "blocked", result)
        self.assertIsNone(result["total_rub"])
        self.assertEqual(result["exceptions"], [])
        if reason:
            self.assertIn(reason, " ".join(result["messages"]))

    def pdf(self, text, data=b"%PDF-1.7 synthetic invoice"):
        path = self.root / "supplier_financial_documents" / "files" / "invoice.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.extract.return_value = text, {}, []
        return changed(self.russia, route="", file_sha256=sha256(data).hexdigest(),
                       stored_file_path=str(path.relative_to(self.root)))

    def test_three_legs_with_no_payment_records(self):
        result = self.check(self.china, self.border, changed(self.russia, parse_status="confirmed"))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(Decimal(result["total_rub"]), Decimal("350.51"))
        self.assertEqual(result["exceptions"], [])
        for number, leg in (("101", "Перевозка по Китаю"), ("102", "Переход границы"), ("103", "Доставка по России")):
            self.assertTrue(any(number in m and leg in m for m in result["messages"]))
        self.extract.assert_not_called()

    def test_four_bills_for_two_legs_do_not_cover_the_third(self):
        self.blocked(self.china, self.border, bill("104", CHINA, 12), bill("105", BORDER, 50),
                     reason="Доставка по России")
        self.blocked(self.china, self.russia, reason="Переход границы")
        self.blocked(self.border, self.russia, reason="Перевозка по Китаю")
        self.blocked()

    def test_additional_distinct_bill_counts_once_even_if_amount_or_number_matches(self):
        for extra in (bill("104", BORDER, 50), changed(bill("105", BORDER, 50), document_number="102",
                                                       document_date="2026-07-07")):
            result = self.check(self.china, self.border, self.russia, extra)
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual(Decimal(result["total_rub"]), Decimal("400.51"))

    def test_wrapped_service_description_uses_bound_pdf_and_keeps_route_evidence(self):
        text = ("Банк получателя, г. Москва\nАдрес поставщика, г. Гуанчжоу\n"
                "1 Организация экспедирования груза по маршруту г.\n"
                "1 шт. 200,36 200,36\nПограничный —\nг. Москва, CMR № TEST\nИтого: 200,36")
        first = self.pdf(text)
        result = self.check(self.china, self.border, first)
        self.assertEqual(result["status"], "ok", result)
        self.extract.assert_called_once_with(b"%PDF-1.7 synthetic invoice", filename="invoice.pdf")
        self.assertTrue(result["fingerprint"])
        self.assertEqual(result, self.check(first, self.border, self.china))
        replacement = self.pdf(text, b"%PDF-1.7 replacement")
        updated = self.check(self.china, self.border, replacement)
        self.assertEqual(updated["status"], "ok", updated)
        self.assertNotEqual(updated["fingerprint"], result["fingerprint"])

    def test_wrapped_city_and_country_keep_the_border_leg(self):
        text = ("Экспедирование груза по маршруту г.Суйфэньхэ    шт     5 000,00    5 000,00\n"
                "(КНР) - г. Пограничный (РФ), CMR № TEST\nИтого: 5 000,00")
        self.assertEqual(logistics._legs(text, invoice=True), {1})
        self.assertEqual(logistics._legs(text.replace("(КНР)", "(РФ)"), invoice=True), set())

    def test_an_unidentified_file_cannot_bypass_the_shared_bill_check(self):
        self.blocked(changed(self.china, file_sha256="", vendor=""), self.border, self.russia)
        self.blocked(changed(self.china, file_sha256="invalid"), self.border, self.russia)

    def test_bank_address_unknown_city_or_reverse_direction_cannot_complete_a_route(self):
        for text in ("Банк получателя. Маршрут: Пограничный — Москва", "Адрес: г. Москва",
                     "Банковские услуги. Банк получателя. Маршрут: Пограничный — Москва",
                     "Перевозка по маршруту Москва → Пограничный",
                     "Перевозка по маршруту Пограничный → Москва → Минск",
                     "Перевозка по маршруту Пограничный (РФ) → Москва (Китай)",
                     "Доставка груза по маршруту г. Пограничный → г. Москва (Казахстан)",
                     "Перевозка по маршруту Пограничный → Владивосток"):
            with self.subTest(text=text):
                self.blocked(self.china, self.border, self.pdf(text), reason="Доставка по России")
        self.blocked(changed(self.china, route="Guangzhou (Russia) → Suifenhe"), self.border, self.russia)
        self.blocked(changed(self.china, route="Shanghai → Suifenhe"), self.border, self.russia)

    def test_missing_or_substituted_pdf_is_not_parsed(self):
        text = "Доставка груза по маршруту Пограничный — Москва"
        valid = self.pdf(text)
        self.blocked(self.china, self.border, changed(valid, stored_file_path="supplier_financial_documents/files/missing.pdf"))
        (self.root / "other.pdf").write_bytes(b"%PDF-1.7 synthetic invoice")
        self.blocked(self.china, self.border, changed(valid, stored_file_path="other.pdf"))
        self.blocked(self.china, self.border, changed(valid, file_sha256="a" * 64))
        self.blocked(self.china, self.border, self.pdf(text, b"not a PDF"))
        self.extract.assert_not_called()

    def test_excluded_version_or_quote_does_not_fill_a_gap_or_duplicate_a_correction(self):
        old = changed(bill("099", BORDER, 75), parse_status="excluded", document_number="102")
        self.blocked(self.china, self.russia, peers=[old], reason="Переход границы")
        self.blocked(self.china, self.russia, changed(self.border, document_type="logistics_quote"))
        result = self.check(self.china, self.border, self.russia, peers=[old])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(Decimal(result["total_rub"]), Decimal("350.51"))

    def test_duplicate_bill_identity_file_or_expense_is_not_new_evidence(self):
        extra = bill("104", BORDER, 50)
        for duplicate in (self.border, changed(extra, document_number="102"),
                          changed(extra, file_sha256=self.border[0]["file_sha256"])):
            self.blocked(self.china, self.border, self.russia, duplicate)
        self.blocked(self.china, self.border, self.russia, extra_lines=[self.border[1]])
        self.blocked(self.china, self.border, self.russia, extra_lines=[extra[1]])
        other = bill("104", CHINA, 50, owner="other")
        self.blocked(self.china, self.border, self.russia,
                     peers=[changed(other, file_sha256="sha256:" + self.border[0]["file_sha256"])])
        self.blocked(self.china, self.border, self.russia, peers=[changed(other, document_number="102")])

    def test_split_expense_needs_distinct_lines_even_when_the_sum_matches(self):
        half = changed(self.border, line=dict(amount=25, amount_rub=25))
        self.blocked(self.china, half, self.russia, extra_lines=[half[1]])
        other_half = dict(half[1], line_id="second-part")
        result = self.check(self.china, half, self.russia, extra_lines=[other_half])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(Decimal(result["total_rub"]), Decimal("350.51"))

    def test_missing_number_date_authority_or_valid_ruble_amount_blocks_receipt(self):
        for fields in ({"document_number": None}, {"document_number": " "}, {"document_number": "№"},
                       {"document_number": "б/н"}, {"document_date": None}, {"document_date": "2026-02-30"},
                       {"parse_status": "needs_review"}, {"line": {"status": "excluded"}},
                       {"line": {"supplier_order_id": "foreign"}}, {"total_amount": "50.01"},
                       {"line": {"amount_rub": "50.01", "amount": "50.01"}},
                       {"currency": "USD", "rate_source_status": "ok", "cbr_usd_rate_value": -42,
                        "total_amount": None, "line": {"currency": "USD", "amount": None}}):
            with self.subTest(fields=fields):
                self.blocked(self.china, changed(self.border, **fields), self.russia)
        for amount in (None, "", 0, -1, "NaN", "Infinity", "0.001"):
            with self.subTest(amount=amount):
                self.blocked(self.china, bill("102", BORDER, amount), self.russia)

    def test_combined_invoice_needs_its_own_comment_and_never_waives_a_missing_leg(self):
        combined = bill("111", "Guangzhou → Suifenhe → Pogranichny", "150.15")
        self.blocked(combined, reason="Доставка по России")
        result = self.check(combined, self.russia)
        self.assertEqual(result["status"], "review", result)
        self.assertEqual(Decimal(result["total_rub"]), Decimal("350.51"))
        case, = result["exceptions"]
        self.assertTrue(case["required"])
        self.assertEqual(case["entries"], [dict(id="doc-111", label="Счёт № 111", amount_rub="150.15")])
        decision = dict(id=case["id"], action="combined", comment="Перевозчик объединил два этапа")
        for actions in ([], [dict(decision, comment="  ")], [dict(decision, action="exclude")],
                        [dict(decision, id="logistics:another")]):
            with self.assertRaises(FfPoolSurfaceError):
                checklist._decisions([case], actions)
        self.assertEqual(checklist._decisions([case], [decision]), ([decision], set()))

    def shared_border(self):
        # Use the same approved test template and allocator as the native document writer.
        owners = {k: dict(quantity=int(qty), invoice_value_cny=float(value),
                          invoice_total_cny=float(shared.OWNER_INVOICE_TOTALS[k]))
                  for k, (qty, value) in shared.OWNER_BASIS.items()}
        number = "212"
        whole = float(shared.INVOICES[number])
        source = dict(normalized_parse=dict(document_type="logistics_invoice", document_number=number,
                                            total_amount=whole, total_amount_rub=whole),
                      expense_lines=[dict(category="logistics", currency="RUB", amount=whole, amount_rub=whole)])
        digest = sha256(b"%PDF-1.7 synthetic shared bill").hexdigest()
        split = shared.allocate_shared_document(source, source_sha256=digest, source_filename="shared.pdf", owners=owners)
        records = []
        for index, owner in enumerate(shared.OWNERS):
            meta = split[owner]["normalized_parse"]
            pair = bill(str(index), BORDER, meta["total_amount_rub"], owner=shared.OWNER_IDS[owner])
            records.append(changed(pair, document_number=number, file_sha256=digest, normalized_parse_json=json.dumps(meta)))
        quantities = [Decimal(owners[k]["quantity"]) for k in shared.OWNERS]
        first = (shared.INVOICES[number] * quantities[0] / sum(quantities)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        return records[0], records[1], first

    def test_shared_bill_requires_all_owners_exact_shares_and_peer_expenses(self):
        own, peer, first = self.shared_border()
        owner = own[0]["supplier_order_id"]
        china, russia = bill("101", CHINA, 10, owner=owner), bill("103", RUSSIA, 20, owner=owner)
        result = self.check(china, own, russia, peers=[peer])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(Decimal(result["total_rub"]), first + 30)
        self.blocked(china, own, russia)
        for invalid in (changed(peer, parse_status="excluded"), changed(peer, document_date="2026-07-07"),
                        changed(peer, normalized_parse_json="{}"), changed(peer, line={"amount_rub": 1})):
            self.blocked(china, own, russia, peers=[invalid])
        # Even a cent shifted between owners preserves the total but breaks the agreed split.
        def shift(pair, delta):
            value = str(Decimal(str(pair[0]["total_amount_rub"])) + delta)
            return changed(pair, total_amount=value, total_amount_rub=value, line=dict(amount=value, amount_rub=value))
        self.blocked(china, shift(own, Decimal(".01")), russia, peers=[shift(peer, Decimal("-.01"))])

    def test_shared_invoice_rejects_another_owners_conflicting_original(self):
        own, peer, _ = self.shared_border()
        owner = own[0]["supplier_order_id"]
        china, russia = bill("101", CHINA, 10, owner=owner), bill("103", RUSSIA, 20, owner=owner)
        for field in ("number", "source_total", "source_line"):
            with self.subTest(field=field):
                meta = json.loads(peer[0]["normalized_parse_json"])
                source = meta[shared.MARKER]
                if field == "number":
                    meta["document_number"] = source["source_normalized_parse"]["document_number"] = "211"
                elif field == "source_total":
                    source["source_normalized_parse"]["total_amount_rub"] = 0
                else:
                    source["source_expense_lines"][0]["amount_rub"] = 1
                self.blocked(china, own, russia, peers=[changed(peer, normalized_parse_json=json.dumps(meta))])


if __name__ == "__main__":
    unittest.main()
