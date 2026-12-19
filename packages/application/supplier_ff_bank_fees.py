"""Bank evidence for the prospective China receipt, from the invoice card's sources."""

from decimal import Decimal, localcontext
from fractions import Fraction

from packages.application.canonical_rub_money import RUB_DECIMAL_PRECISION
from packages.application.supplier_payment_parts import FEE, PAYMENT, obj


def decimal_amount(value):
    return Decimal(value.numerator) / Decimal(value.denominator)


def receipt_decimals(shares):
    """Serialize exact rational shares, conserving the header before kopeck rounding."""
    if not shares:
        return {}
    with localcontext() as context:
        context.prec = RUB_DECIMAL_PRECISION
        total = sum(shares.values())
        amounts = {key: decimal_amount(value) for key, value in shares.items()}
        recurring = [key for key, value in shares.items() if value != amounts[key]]
        if recurring:
            # Use equal fractional precision for repeats regardless of integer
            # magnitude. Otherwise equal kopeck remainders lose the nm_id tie.
            scale = Decimal("1e-28")
            for key in recurring:
                amounts[key] = amounts[key].quantize(scale)
            header = decimal_amount(total)
            if header != total:
                header = header.quantize(scale)
            # Only the decimal representation has a residual. Conserve the
            # exact header and keep equal rows ordered by ascending nm_id.
            residual = header - sum(amounts.values())
            owner = min(recurring) if residual > 0 else max(recurring)
            amounts[owner] += residual
    return amounts


def _recurring_shares(lines, weight_key, total, shares):
    """Retain non-terminating fractions only when they prove the card's amounts."""
    from packages.application.warehouse_functional import _decimal_conserves

    weights = {line["line_id"]: Fraction(str(line[weight_key])) for line in lines}
    denominator = sum(weights.values())
    ratios = {}
    for key, weight in weights.items():
        amount = Fraction(total) * weight / denominator
        if amount != shares[key]:
            if not _decimal_conserves(decimal_amount(amount), shares[key]):
                raise ValueError("Invoice shares differ from the card allocation")
            ratios[key] = str(amount)
    return ratios


def bank_fee_inputs(conn, shipment_id):
    """Keep the projected owners, assignment/zero evidence and ledger revisions in the CAS."""
    from packages.application.operator_supplier_cost_proof import supplier_cost_operands

    operands = supplier_cost_operands(conn, shipment_id)
    return operands, _projected_inputs(operands)


def _projected_inputs(operands):
    if not operands["shipments"]:
        raise ValueError("Missing shipment for bank fee verification")
    shipment = operands["shipments"][0]
    documents = [row for row in operands["financial_documents"] if row["document_type"] == "bank_fee_statement"]
    ids = {row["document_id"] for row in documents}
    inputs = {
        "payments": [row for row in operands["cny_documents"] if row["document_type"] in (PAYMENT, FEE)],
        "operations": [row for row in operands["cny_operations"]
                       if row["operation_type"] in ("supplier_payment_out", "supplier_advance_out", "transfer_fee")],
        "statements": documents,
        "charges": [row for row in operands["financial_expense_lines"] if row["financial_document_id"] in ids],
        "assignments": operands["bank_operation_assignments"],
        "confirmations": operands["payment_fee_confirmations"],
        "credits": shipment.get("invoice_credits"),
    }
    paid = shipment.get("cny_paid_amount")
    if not any(inputs.values()) and paid in (None, "", "0", "0.00", 0):
        return None
    # Replay timestamps, account balances and parser output do not reprice the invoice.
    ignored = {"created_at", "updated_at", "uploaded_at", "stored_file_path", "raw_parse_json",
               "effective_rate_before", "balance_cny_after", "balance_rub_value_after", "average_rate_after"}
    for key in ("payments", "operations", "statements", "confirmations"):
        inputs[key] = [{k: v for k, v in row.items() if k not in ignored} for row in inputs[key]]
    inputs["settlement"] = shipment.get("invoice_settlement")
    inputs["paid"] = shipment.get("cny_paid_amount")
    inputs["invoice_revision"] = shipment.get("invoice_correction_id")
    if inputs["invoice_revision"]:
        # The correction stores the adjusted purchase weights in its version,
        # separately from the physical rows checked by the receipt writer.
        keys = ("line_id", "internal_nm_id", "qty", "amount", "unit_price",
                "purchase_weight_numerator", "purchase_weight_denominator")
        inputs["invoice_products"] = [{key: row.get(key) for key in keys}
                                      for row in operands["shipment_lines"] if row["line_type"] == "product"]
        inputs["invoice_totals"] = {key: shipment.get(key) for key in (
            "product_qty_total", "product_amount_total", "extras_amount_total", "invoice_amount_total")}
    return inputs


def _product_identity(lines):
    return sorted((row["line_id"], row.get("internal_nm_id"), row["qty"], row["amount"], row["unit_price"])
                  for row in lines)


def _semantic(line):
    raw = obj(line, "raw")
    return raw.get("semantic_operation_id") or (raw.get("row") or {}).get("semantic_operation_id")


def without_repeated_loads(operands, copies):
    """Discard proven copies on the invoice projection only, never their source documents."""
    if not copies:
        return operands
    charges = operands["financial_expense_lines"]
    repeats = [r for r in charges if r["line_id"] in copies]
    keep = [r for r in charges if r["line_id"] not in copies]
    emptied = {r["financial_document_id"] for r in repeats} - {r["financial_document_id"] for r in keep}
    repeated_ids = {_semantic(r) for r in repeats} - {_semantic(r) for r in keep}
    return {**operands, "financial_expense_lines": keep,
            "financial_documents": [d for d in operands["financial_documents"] if d["document_id"] not in emptied],
            "bank_operation_assignments": [a for a in operands["bank_operation_assignments"]
                                           if a["semantic_operation_id"] not in repeated_ids]}


def _decision_basis(inputs, line_id):
    """Bind each exception to its payment, fee, statement, assignment and any CNY valuation."""
    from packages.application.our_wb_costs import _stable_hash

    charge = next((r for r in inputs["charges"] if r["line_id"] == line_id), None)
    if not charge:
        return ""
    raw = obj(charge, "raw")
    row = raw.get("row") or raw
    anchored = [a for a in inputs["assignments"] if a["semantic_operation_id"] == _semantic(charge)]
    assigned = obj(anchored[0], "raw") if anchored else {}
    anchor = (raw.get("matched_anchor_document_id") or row.get("matched_anchor_document_id")
              or assigned.get("matched_anchor_document_id") or (assigned.get("row") or {}).get("matched_anchor_document_id"))
    payment_ids = {d["document_id"] for d in inputs["payments"] if (
        anchor and anchor in (d["document_id"], d.get("linked_financial_document_id"))
        or raw.get("cny_ledger_natural_key") and d["natural_key"] == raw["cny_ledger_natural_key"])}
    return _stable_hash({
        "charge": charge, "assignments": anchored,
        "statement": [{k: d.get(k) for k in ("document_id", "supplier_order_id", "file_sha256", "parse_status")}
                      for d in inputs["statements"] if d["document_id"] == charge["financial_document_id"]],
        "payments": [d for d in inputs["payments"] if d["document_id"] in payment_ids],
        "operations": [r for r in inputs["operations"] if r["source_document_id"] in payment_ids],
    })


def receipt_policy(operands, card, bank, excluded):
    """Called only from the evaluated checklist. The client never supplies either identities or amounts."""
    from packages.application.our_wb_costs import _stable_hash

    missing = {r["payment_document_id"] for r in card.get("payment_fee_blocks", [])
               if not r["future"] and r["evidence_source"] == "missing"}
    inputs = _projected_inputs(operands)
    if not inputs:
        return None
    return {
        "booked": sorted(op["line_id"] for op in bank["operations"]),
        "source": _stable_hash(inputs),
        "exclude": {op["line_id"]: [_decision_basis(inputs, op["line_id"]), str(op["rub"])]
                    for op in bank["operations"] if op["line_id"] in excluded},
        "copies": {copy: [_decision_basis(inputs, copy), original, _decision_basis(inputs, original)]
                   for copy, original in bank["duplicates"].items()},
        "no_charge": {d["document_id"]: _stable_hash(d) for d in inputs["payments"] if d["document_id"] in missing},
    }


def _reviewed_proof(conn, shipment_id, operands, inputs, source, policy):
    from packages.application.our_wb_costs import _stable_hash
    from packages.application.warehouse_functional import _supplier_cost_allocations

    # A later fee is compared to the exact same approved scope. Changes to the cited
    # voucher or its valuation cannot silently inherit the original exception.
    excluded = {key: Decimal(value) for key, (digest, value) in policy["exclude"].items()
                if digest and _decision_basis(inputs, key) == digest}
    copies = {key for key, (digest, parent, original) in policy["copies"].items()
              if digest and original and _decision_basis(inputs, key) == digest
              and _decision_basis(inputs, parent) == original}
    missing = {d["document_id"] for d in inputs["payments"]
               if policy["no_charge"].get(d["document_id"]) == _stable_hash(d)}
    projected = without_repeated_loads(operands, copies)
    uncertain = False
    if policy["source"] != _stable_hash(inputs):
        # New statements may cover a previously booked day. Prefer the immutable
        # original and compare only genuinely new debits, without posting anything.
        from packages.application.supplier_ff_checklist_bank import check_bank
        ordered = sorted(projected["financial_expense_lines"], key=lambda r: r["line_id"] not in policy["booked"])
        bank = check_bank({**projected, "financial_expense_lines": ordered},
                          _supplier_cost_allocations(projected).get(shipment_id, {}), runtime_dir=None, conn=conn)
        if bank["errors"] or set(bank["duplicates"]).intersection(policy["booked"]):
            uncertain = True
        else:
            projected = without_repeated_loads(projected, bank["duplicates"])
    proof = _bank_fee_proof(shipment_id, projected, _projected_inputs(projected), source, missing_confirmed=missing)
    if not proof:
        return proof
    total = Decimal(proof["total_rub"]) - sum(excluded.values())
    if (set(excluded) != set(policy["exclude"]) or copies != set(policy["copies"])
            or missing != set(policy["no_charge"]) or total < 0):
        proof["blockers"].append("receipt_fee_basis_changed")
    if uncertain:
        proof["blockers"].append("receipt_late_fee_unverified")
    proof["receipt_policy"] = policy
    if proof["blockers"]:
        proof["status"] = "needs_review"
        return proof
    if excluded:
        card = _supplier_cost_allocations(projected)[shipment_id]
        weights = {r["line_id"]: Fraction(r["invoice_value_cny"]) for r in card["lines"]}
        shares = {key: Fraction(total) * value / sum(weights.values()) for key, value in weights.items()}
        proof.update(total_rub=str(total), status="confirmed" if total else "confirmed_zero",
                     by_line_rub={k: str(v) for k, v in receipt_decimals(shares).items()},
                     fee_fractions={k: str(v) for k, v in shares.items()})
    return proof


def bank_fee_proof(conn, shipment_id, *, source_shipment):
    """Read supplier_payment and bank_fee separately from the same invoice card."""
    operands, inputs = bank_fee_inputs(conn, shipment_id)
    policy = source_shipment.get("_receipt_fee_policy")
    if not policy and source_shipment["header"].get("actual_ff_acceptance_date"):
        from packages.application.our_wb_costs import _posted_supplier_receipt
        receipt = _posted_supplier_receipt(conn, shipment_id) or {}
        saved = receipt.get("supplier_ff_cost_preview") or {}
        policy = (saved.get("source_status", {}).get("bank_fee") or {}).get("receipt_policy")
    if inputs and policy:
        return _reviewed_proof(conn, shipment_id, operands, inputs, source_shipment, policy)
    return _bank_fee_proof(shipment_id, operands, inputs, source_shipment)


def _bank_fee_proof(shipment_id, operands, inputs, source_shipment, *, missing_confirmed=()):
    from packages.application.our_wb_costs import _stable_hash
    from packages.application.supplier_financial_documents import BANK_FEE_CATEGORIES
    from packages.application.warehouse_functional import _decimal_conserves, _supplier_cost_allocations

    if inputs is None:
        # Old estimates/imports may predate the payment journal.
        return None
    card = _supplier_cost_allocations(operands).get(shipment_id) or {}
    blockers = set()
    payments = card.get("payment_readiness") or {}
    if not payments.get("complete"):
        blockers.add("payment_incomplete")
    blocks = [row for row in card.get("payment_fee_blocks", []) if not row["future"]]
    if any(not row["complete"] and not (row["payment_document_id"] in missing_confirmed and row["evidence_source"] == "missing")
           for row in blocks):
        blockers.add("fee_evidence_incomplete")
    # Header totals alone cannot prove that every payment has a ledger posting.
    payment_controls = [item for item in card.get("component_controls", []) if item["component_key"] == "supplier_payment"]
    payment_rub = sum((Decimal(item["source_amount_rub"]) for item in payment_controls), Decimal(0))
    advances = [row for row in inputs["credits"] or [] if row["kind"] == "supplier_advance"]
    applied = [row for row in payment_controls if not row["source_component_id"].startswith("cny_operation:")]
    expected_advance = Decimal(str((inputs["settlement"] or {}).get("supplier_advance_cny") or 0))
    if (payment_rub <= 0 or not all(row["conserved"] for row in payment_controls)
            or sum((Decimal(str(row["amount_cny"])) for row in advances), Decimal(0)) != expected_advance
            or sorted(row["source_key"] for row in advances) != sorted(row["source_component_id"] for row in applied)):
        blockers.add("payment_valuation_incomplete")
    journal = {row["operation_id"]: row for row in inputs["operations"]}
    posted = [journal[item["source_component_id"].split(":", 1)[1]]
              for item in payment_controls if item["source_component_id"].startswith("cny_operation:")]
    if (sorted(row["payment_document_id"] for row in blocks) != sorted(row["source_document_id"] or "" for row in posted)
            or sum((abs(Decimal(row["cny_delta"] or 0)) for row in posted), Decimal(0))
            != Decimal(str(payments.get("confirmed_paid") or 0))):
        blockers.add("payment_ledger_mismatch")
    for error in card.get("blockers", []):
        if error["code"] in {"confirmed_supplier_payment_unavailable", "supplier_payment_rub_valuation_unavailable",
                             "bank_fee_rub_valuation_unavailable"}:
            blockers.add(error["code"])

    controls = [item for item in card.get("component_controls", []) if item["component_key"] == "bank_fee"]
    total = sum((Decimal(item["source_amount_rub"]) for item in controls), Decimal(0))
    line_amounts = {}
    corrected_payments = {}
    evidence = {}
    for line in card.get("lines", []):
        components = [item for item in line["components"] if item["component_key"] == "bank_fee"]
        line_amounts[line["line_id"]] = sum((Decimal(item["amount_rub"]) for item in components), Decimal(0))
        if inputs["invoice_revision"]:
            corrected_payments[line["line_id"]] = sum((Decimal(item["amount_rub"]) for item in line["components"]
                                                       if item["component_key"] == "supplier_payment"), Decimal(0))
        for item in components:
            evidence[item["source_component_id"]] = item
    if inputs["invoice_revision"]:
        products = inputs["invoice_products"]
        stored = [row for row in source_shipment["lines"] if row["line_type"] == "product"]
        if (_product_identity(products) != _product_identity(stored)
                or any(source_shipment["header"].get(key) != value for key, value in inputs["invoice_totals"].items())
                or sum(row["qty"] for row in products) != inputs["invoice_totals"]["product_qty_total"]
                or len(corrected_payments) != len(products)
                or any(value <= 0 for value in corrected_payments.values())
                or not _decimal_conserves(sum(corrected_payments.values(), Decimal(0)), payment_rub)):
            blockers.add("payment_allocation_mismatch")
    if (not all(item["conserved"] for item in controls)
            or len(evidence) != len(controls)
            or not _decimal_conserves(sum(line_amounts.values(), Decimal(0)), total)
            or set(line_amounts) != {row["line_id"] for row in operands["shipment_lines"] if row["line_type"] == "product"}):
        blockers.add("fee_allocation_mismatch")

    # Compare original currencies separately. Only the ledger values a CNY charge in RUB.
    totals = {"RUB": Decimal(0), "CNY": Decimal(0)}
    for item in evidence.values():
        if item["source_amount_cny"] is None:
            totals["RUB"] += Decimal(item["source_amount_rub"])
        else:
            totals["CNY"] += Decimal(item["source_amount_cny"])
    if (sum(row["fee_line_count"] for row in blocks) != len(controls)
            or any(sum((Decimal(str(row["fee_totals"].get(currency, 0))) for row in blocks), Decimal(0)) != amount
                   for currency, amount in totals.items())):
        blockers.add("fee_evidence_mismatch")

    active = {row["document_id"] for row in inputs["statements"] if row["parse_status"] != "excluded"}
    operations = []
    charges = [row for row in inputs["charges"]
               if row["financial_document_id"] in active and row.get("status") != "excluded"
               and row["category"] in BANK_FEE_CATEGORIES]
    if len(charges) > len(controls):
        blockers.add("fee_evidence_incomplete")
    for row in charges:
        if row.get("status") not in (None, "", "parsed", "confirmed"):
            blockers.add("fee_evidence_incomplete")
        raw = obj(row, "raw")
        identity = raw.get("semantic_operation_id") or (raw.get("row") or {}).get("semantic_operation_id")
        if identity:
            operations.append(identity)
    if len(operations) != len(set(operations)):
        blockers.add("duplicate_fee_operation")
    if any(row["parse_status"] not in ("parsed", "confirmed", "excluded") for row in inputs["statements"]):
        blockers.add("fee_evidence_incomplete")
    if any(row["status"] not in ("posted", "excluded") for row in inputs["payments"]):
        blockers.add("payment_evidence_incomplete")
    fee_documents = {row["document_id"] for row in inputs["payments"]
                     if row["document_type"] == FEE and row["status"] == "posted"}
    if fee_documents != {item["document"]["document_id"] for item in evidence.values()
                         if item["source_amount_cny"] is not None}:
        blockers.add("fee_ledger_mismatch")
    fractions = {}
    if not blockers:
        for key, field, source, shares in (
            ("fee_fractions", "invoice_value_cny", total, line_amounts),
            ("payment_fractions", "purchase_weight_numerator", payment_rub, corrected_payments),
        ):
            if shares and source:
                ratios = _recurring_shares(card["lines"], field, source, shares)
                if ratios:
                    fractions[key] = ratios
    return {
        "method": "invoice_card_bank_fee",
        **fractions,
        "inputs_hash": _stable_hash(inputs),
        "payment_total_rub": str(payment_rub),
        **({"payment_by_line_rub": {key: str(value) for key, value in corrected_payments.items()}}
           if inputs["invoice_revision"] else {}),
        "applied_advance_rub": str(sum((Decimal(row["source_amount_rub"]) for row in applied), Decimal(0))),
        "total_rub": str(total),
        "by_line_rub": {key: str(value) for key, value in line_amounts.items()},
        "invoice_quantities": {row["line_id"]: row["quantity"] for row in card.get("lines", [])},
        "status": "needs_review" if blockers else "confirmed" if total else "confirmed_zero",
        "blockers": sorted(blockers),
    }
