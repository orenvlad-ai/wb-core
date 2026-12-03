"""Prepare an operator invoice revision from source evidence and the active catalog."""
from collections import Counter
from decimal import Decimal
from hashlib import sha256

from packages.application.supplier_invoice_parser import normalize_barcode_value
from packages.application.supplier_invoice_settlement import amount, commercial_totals
from packages.application.supplier_shipments import _apply_nomenclature_matches


def _reference(row):
    if row.get("line_type") == "product":
        barcode = normalize_barcode_value(row.get("barcode"))
        if not barcode:
            raise ValueError("Для каждой товарной строки нужен штрихкод")
        return "product:" + barcode
    if row.get("line_type") != "extra":
        raise ValueError("Неизвестный тип строки инвойса")
    name = " ".join(str(row.get("model_raw") or "").split())
    if not name or len(name) > 250:
        raise ValueError("Введите название дополнительной строки")
    return "extra:" + name.casefold()


def _index(lines):
    result = {}
    for row in lines:
        key = _reference(row)
        if key in result:
            raise ValueError(f"В инвойсе повторяется строка {key}")
        result[key] = row
    return result


def _product_weights(lines, compensation):
    # The factory gives the same discount per physical piece. Common packaging
    # is spread by count. Allocation uses exact rationals before RUB rounding.
    products = [line for line in lines if line["line_type"] == "product"]
    units = sum(line["qty"] for line in products)
    if not units:
        raise ValueError("В инвойсе нужна хотя бы одна товарная позиция")
    extras = sum((amount(row["amount"]) for row in lines if row["line_type"] == "extra"), Decimal(0))
    adjustment = extras - compensation
    for row in products:
        # All weights have the same denominator 'units'. Preserve it when
        # displaying or apportioning, even if a unit discount repeats.
        numerator = amount(row["amount"]) * units + adjustment * row["qty"]
        if numerator <= 0:
            raise ValueError(f"После компенсации стоимость позиции {row['barcode']} должна быть положительной")
        row["purchase_weight_numerator"] = str(numerator)
        row["purchase_weight_denominator"] = units


def build_candidate(*, shipment, proposed, catalog, sku_groups, credits, freight, paid, declared_gross=None, declared_net=None):
    if str(shipment["header"].get("currency") or "").upper() not in {"CNY", "RMB"}:
        raise ValueError("Корректировка в CNY доступна только для инвойса в юанях")
    if not isinstance(proposed, list) or not 1 <= len(proposed) <= 1000:
        raise ValueError("Инвойс должен содержать от 1 до 1000 строк")
    old = _index(shipment["lines"])
    result = []
    for index, raw in enumerate(proposed, start=1):
        if not isinstance(raw, dict):
            raise ValueError("Строка инвойса должна быть объектом")
        key = _reference(raw)
        prior = old.get(key, {})
        import json
        raw_fields = dict(prior.get("raw") or json.loads(prior.get("raw_json") or "{}"))
        raw_fields.update(raw.get("raw") or {})
        qty = int(amount(raw.get("qty"), precision=Decimal(1), positive=True))
        price = amount(raw.get("unit_price"), precision=Decimal("0.000001"), positive=True)
        total = (price * qty).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
        if raw.get("amount") is not None and amount(raw["amount"]) != total:
            raise ValueError(f"Количество × цена расходится с суммой строки {index}")
        row = {"line_type": raw["line_type"], "sort_order": index,
               "source_no": str(raw.get("source_no") or index), "qty": qty,
               "unit_price": float(price), "amount": float(total),
               "currency": shipment["header"]["currency"],
               "barcode": key.removeprefix("product:") if raw["line_type"] == "product" else "",
               "model_raw": str(raw.get("model_raw") or prior.get("model_raw") or "")[:250],
               "product_type": str(raw.get("product_type") or prior.get("product_type") or "")[:100],
               "raw": raw_fields,
               "source_product_type": raw.get("source_product_type") or raw_fields.get("source_product_type") or "",
               "model_normalized": raw.get("model_normalized") or prior.get("model_normalized") or "",
               "comment": str(raw.get("comment", prior.get("comment")) or "")[:4000],
               "line_id": prior.get("line_id") or "lin_" + sha256(
                   (shipment["header"]["shipment_id"] + "|" + key).encode()).hexdigest()[:32]}
        if row["line_type"] == "extra":
            row["match_status"] = "extra"
        result.append(row)
    _index(result)
    mapped = _apply_nomenclature_matches(result, catalog, sku_groups)
    for row in mapped:
        if row["line_type"] == "product":
            if row.get("match_status") != "matched_by_barcode" or not row.get("internal_nm_id"):
                raise ValueError(f"Штрихкод {row['barcode']} не соответствует единственному активному SKU")
            previous = old.get(_reference(row), {})
            if previous.get("internal_nm_id") and str(previous["internal_nm_id"]) != str(row["internal_nm_id"]):
                raise ValueError(f"У штрихкода {row['barcode']} изменился владелец SKU. Сверьте номенклатуру.")
            row["model_raw"] = row["model_raw"] or row.get("internal_name") or row["barcode"]
    quantities = Counter()
    amounts = {"product": Decimal(0), "extra": Decimal(0)}
    for row in mapped:
        quantities[row["line_type"]] += row["qty"]
        amounts[row["line_type"]] += amount(row["amount"])
    gross = sum(amounts.values())
    if declared_gross is not None and gross != amount(declared_gross):
        raise ValueError("Сумма строк расходится с товарным итогом фабрики")
    settlement = commercial_totals(goods=gross, quantity=quantities["product"], freight=freight,
                                   credits=credits, paid=paid)
    if declared_net is not None and amount(declared_net) != amount(settlement["net_before_payments_cny"]):
        raise ValueError("Сумма инвойса после зачётов не совпала с документом")
    _product_weights(mapped, amount(settlement["compensation_cny"]))
    new = _index(mapped)
    differences = []
    for key in dict.fromkeys([*old, *new]):
        left, right = old.get(key, {}), new.get(key, {})
        fields = ("qty", "unit_price", "amount")
        if any(left.get(field) != right.get(field) for field in fields):
            differences.append({"barcode": (right or left).get("barcode"), "name": (right or left).get("model_raw"),
                                "before": {k: left.get(k) for k in fields},
                                "after": {k: right.get(k) for k in fields}})
    return {"lines": mapped, "changes": differences, "settlement": settlement,
            "product_qty_total": quantities["product"], "product_amount_total": float(amounts["product"]),
            "extras_amount_total": float(amounts["extra"]), "invoice_amount_total": float(gross),
            "declared_invoice_total": float(gross)}


def staged_invoice(runtime, conn, upload_id, header):
    import json
    stored = conn.execute("SELECT * FROM sheet_vitrina_v1_supplier_shipment_uploads WHERE upload_id=?", (upload_id,)).fetchone()
    upload = dict(stored) if stored else None
    if not upload:
        raise ValueError("Заново выберите файл инвойса")
    parsed = json.loads(upload["parsed_payload_json"])
    if not parsed.get("correction_only"):
        raise ValueError("Загрузите документ в форме корректировки")
    metadata = parsed["metadata"]
    for key in ("invoice_no", "contract_no", "currency"):
        if not metadata.get(key) or metadata[key] != header.get(key):
            raise ValueError(f"Реквизиты файла расходятся с заказом: {key}")
    if metadata.get("contract_date") != header.get("contract_date"):
        raise ValueError("Дата договора в файле расходится с заказом")
    if parsed.get("errors") or parsed["summary"].get("checksum_error"):
        raise ValueError("Не прошла сверка товарного итога XLSX")
    footer = parsed.get("factory_settlement") or {}
    if footer.get("error"):
        raise ValueError(footer["error"])
    root = runtime.runtime_dir.resolve()
    path = (root / upload["source_file_path"]).resolve()
    if not path.is_relative_to(root) or sha256(path.read_bytes()).hexdigest() != upload["source_file_sha256"]:
        raise ValueError("Изменился файл предварительного разбора")
    return upload, parsed, footer
