"""Confirm just one missing RUB fee group from a supplier's original statement.

The caller supplies private PDF bytes in memory, never workflow arguments.
Only the native operator command can create the financial evidence.
"""
import base64
from contextlib import closing
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import socket

from apps.production_apply_contract import AdapterError, AmbiguousSubmit
from packages.application.business_data_procedure_admission import admitted_write
from packages.application.business_data_write_barrier import barrier_status
from packages.application.operator_supplier_financial import (
    REQUESTS, CHILDREN, read_request, snapshot, statement_precondition,
)
from packages.application.operator_supplier_cost_proof import numerical_supplier_state
from packages.application.supplier_payment_parts import distribution, lines, minor, owners, valued
from packages.application.operator_supplier_shipments import digest, readonly
from packages.application.registry_upload_db_backed_runtime import RegistryUploadDbBackedRuntime
from packages.application.storage_registry import StoreRegistry, generation_pin
from packages.application.supplier_financial_documents import parse_financial_document_pdf

APP = Path(__file__).resolve().parents[2]
SCOPE = 'supplier_fee_apply'
FIELDS = {'runtime_dir', 'hostname', 'runtime_sha', 'storage_manifest_sha256', 'shipment_id',
          'invoice_no', 'payment_id', 'payment_cny', 'number', 'date', 'amount_rub', 'source_sha256'}


def check(ok, code):
    if not ok:
        raise AdapterError('supplier_fee_' + code)


def _target(req, op, *, reading=False):
    check(set(req) - {'pdf_base64'} == FIELDS and all(
        isinstance(req[k], str) and req[k].strip() for k in FIELDS), 'fields')
    check(re.fullmatch('[a-z0-9_-]{8,120}', op), 'operation')
    check(re.fullmatch(r'[0-9]{1,12}[.][0-9]{2}', req['amount_rub']) and Decimal(req['amount_rub']) > 0, 'amount')
    check(re.fullmatch(r'[0-9]{1,12}[.][0-9]{2}', req['payment_cny']) and Decimal(req['payment_cny']) > 0,
          'invalid_payment_amount')
    check(re.fullmatch('[a-f0-9]{64}', req['source_sha256']), 'hash')
    root = Path(req['runtime_dir'])
    check(root.is_absolute() and root == root.resolve() and root.is_dir()
          and (root.parent / 'app').resolve() == APP and req['hostname'] == socket.gethostname(), 'runtime')
    if not reading:
        check((APP / '.wb-core-runtime-sha').read_text().strip() == req['runtime_sha'], 'runtime_version')
    registry = StoreRegistry(root)
    manifest = registry.load()
    check(manifest.manifest_sha256 == req['storage_manifest_sha256'], 'storage_generation')
    db = registry.resolve('operational', manifest=manifest)
    with db.open('rb') as f:
        if f.read(20)[18] == 2:
            check(all(Path(str(db) + end).exists() for end in ('-wal', '-shm')), 'wal')
    return RegistryUploadDbBackedRuntime(root, operational_db_path=db, store_registry=registry)


def _pdf(req):
    encoded = req.get('pdf_base64')
    check(isinstance(encoded, str) and 0 < len(encoded) <= 12_000_000, 'statement_required')
    pdf = base64.b64decode(encoded, validate=True)
    check(pdf.startswith(b'%PDF-') and hashlib.sha256(pdf).hexdigest() == req['source_sha256'], 'statement_changed')
    return pdf


def _selected(rows, req, *, matched=False):
    selected = {}
    groups = set()
    for r in rows:
        if (r.get('operation_number'), r.get('operation_date')) != (req['number'], req['date']):
            continue
        purpose = r.get('amount_in_purpose_cny')
        invoice = str(r.get('invoice_number') or '').strip()
        check((purpose or invoice) and (not invoice or invoice.casefold() == req['invoice_no'].casefold())
              and (purpose in (None, '') or Decimal(str(purpose)) == Decimal(req['payment_cny'])),
              'contradictory_statement')
        key = r['semantic_operation_id']
        check(key and key not in selected and r['currency'] == 'RUB' and r['row_type'] == 'bank_fee'
              and Decimal(r['amount']) > 0 and not r.get('section_review_required'), 'ambiguous_row')
        if matched:
            check(r.get('import_allowed') and r.get('operation_status') == 'new'
                  and not r.get('ambiguous_anchors') and r.get('matched_anchor_document_id') == req['payment_id'],
                  'anchor_conflict')
            if r.get('logical_fee_id'):
                groups.add(r['logical_fee_id'])
        selected[key] = (r['fee_category'], r['amount'])
    check(selected and sum(Decimal(v[1]) for v in selected.values()) == Decimal(req['amount_rub']), 'total')
    check(all(r['semantic_operation_id'] in selected for r in rows if r.get('logical_fee_id') in groups),
          'mixed_group')
    return selected


def _payment(c, req):
    sid, key = req['shipment_id'], req['payment_id']
    doc = c.execute('SELECT * FROM sheet_vitrina_v1_cny_documents WHERE document_id=?', (key,)).fetchone()
    check(doc, 'payment_missing')
    doc = dict(doc)
    check(minor(doc['cny_amount']) == minor(req['payment_cny']), 'payment_amount_changed')
    if distribution(doc):
        check(owners(doc) == {sid} and len(lines(doc)) == 1
              and minor(lines(doc)[0]['amount_cny']) == minor(doc['cny_amount']), 'shared_payment')
    else:
        check(doc['source_order_id'] == sid, 'payment_owner')
    journal = c.execute('SELECT * FROM sheet_vitrina_v1_cny_ledger_operations WHERE source_document_id=?',
                        (key,)).fetchall()
    check(len(journal) == 1 and journal[0]['source_order_id'] == doc['source_order_id']
          and valued(doc, dict(journal[0])), 'ledger')
    _, facts = numerical_supplier_state(c, sid)
    check(facts and facts.get('invoice_no') == req['invoice_no']
          and key in facts['payment_readiness']['confirmed_document_ids'], 'payment_unconfirmed')
    controls = [r for r in facts['component_controls']
                if r['component_key'] == 'supplier_payment'
                and r['source_component_id'] == 'cny_operation:' + journal[0]['operation_id']]
    check(len(controls) == 1 and controls[0]['conserved']
          and Decimal(controls[0]['source_amount_rub']) == -Decimal(str(journal[0]['rub_value_delta'])),
          'payment_allocation')
    payments = [p for p in facts['payment_fee_blocks'] if p['payment_document_id'] == key]
    check(len(payments) == 1 and not payments[0].get('future')
          and payments[0]['payment_number'] == req['number'] and payments[0]['payment_date'] == req['date'],
          'payment_changed')
    return facts, payments[0], digest([doc, dict(journal[0])])


def _source_in_transaction(c, rt, req):
    facts, payment, proof = _payment(c, req)
    check(payment['status'] == 'missing', 'payment_changed')
    s = c.execute('SELECT archived_at,actual_ff_acceptance_date,updated_at FROM sheet_vitrina_v1_supplier_shipments '
                  'WHERE shipment_id=?', (req['shipment_id'],)).fetchone()
    check(s and not s[0] and not s[1], 'not_open')
    for row in c.execute('SELECT raw_json FROM sheet_vitrina_v1_supplier_bank_operation_assignments'):
        check(json.loads(row[0]).get('matched_anchor_document_id') != req['payment_id'], 'already_assigned')
    return digest([facts['calculation_fingerprint'], facts['source_fingerprint'], s[2], payment, proof,
                   barrier_status(rt.runtime_dir)['active']])


def _source(rt, req):
    with closing(readonly(rt.db_path)) as c:
        return _source_in_transaction(c, rt, req)


class SupplierPaymentFeesAdapter:
    def preview(self, request, operation_id):
        rt = _target(request, operation_id)
        parsed = parse_financial_document_pdf(_pdf(request), filename='statement.pdf')
        check(not parsed['errors'] and parsed['normalized_parse']['document_type'] == 'bank_fee_statement',
              'invalid_statement')
        selected = _selected(parsed['normalized_parse']['fee_rows'], request)
        scope = dict(action='confirm_import', lines=selected, **{k: request[k] for k in FIELDS})
        return dict(operation_id=operation_id, target=str(rt.runtime_dir), scope=scope,
                    prestate_sha256=_source(rt, request), candidate_sha256=digest([operation_id, scope]),
                    recovery=dict(kind='operator_document_exclusion', reference=operation_id))

    def apply(self, request, operation_id, preview):
        from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
        rt = _target(request, operation_id)
        check(not barrier_status(rt.runtime_dir)['active'], 'paused')
        sid = request['shipment_id']
        with admitted_write(rt.runtime_dir), generation_pin(rt.runtime_dir):
            check(self.preview(request, operation_id) == preview, 'preview_changed')
            ui = RegistryUploadHttpEntrypoint(rt.runtime_dir, runtime=rt)
            draft = ui.supplier_financial_documents_block.upload_bank_fee_statement_preview(
                sid, file_bytes=_pdf(request), uploaded_filename='statement.pdf', refresh=True)
            check(draft.get('source_sha256') == request['source_sha256'] and draft.get('durable_preview')
                  and not draft.get('active_saved'), 'existing_document')
            parsed = draft.get('import_preview') or draft['preview']
            selected = _selected(parsed['matched_fee_rows'], request, matched=True)
            check(selected == preview['scope']['lines'] and _source(rt, request) == preview['prestate_sha256'],
                  'native_preview_changed')
            payload = dict(request_id=operation_id, selected_operation_ids=sorted(selected),
                           source_sha256=draft['source_sha256'], target_revision=draft['target_revision'])

            def check_locked(conn, context, document_id):
                check(context['request_scope'] == SCOPE and context['request_id'] == operation_id
                      and context['shipment_id'] == sid and document_id == draft['document_id']
                      and _source_in_transaction(conn, rt, request) == preview['prestate_sha256'],
                      'statement_source_drift')

            try:
                with statement_precondition(check_locked):
                    result = ui.handle_supplier_financial_document_confirm_import_request(
                        sid, draft['document_id'], operator_payload=payload, actor='production_apply', request_scope=SCOPE)
            except Exception as exc:
                raise AmbiguousSubmit('supplier_fee_read_same_operation') from exc
            if not result.get('readback_confirmed'):
                raise AmbiguousSubmit('supplier_fee_read_same_operation')
        return dict(operation_id=operation_id, disposition='submitted')

    def readback(self, request, operation_id):
        rt = _target(request, operation_id, reading=True)
        result = dict(operation_id=operation_id, state='ambiguous')
        with closing(readonly(rt.db_path)) as c:
            key = (SCOPE, operation_id)
            parent = c.execute(f'SELECT * FROM {REQUESTS} WHERE request_scope=? AND request_id=?', key).fetchone()
            if not parent:
                return dict(result, state='not_submitted')
            check(parent['action'] == 'confirm_import' and parent['shipment_id'] == request['shipment_id'],
                  'operation_collision')
            invoice = c.execute('SELECT invoice_no FROM sheet_vitrina_v1_supplier_shipments WHERE shipment_id=?',
                                (request['shipment_id'],)).fetchone()
            check(invoice and invoice[0] == request['invoice_no'], 'readback_invoice')
            payload = json.loads(parent['payload_json'])
            check(payload['source_sha256'] == request['source_sha256'], 'request_changed')
            children = c.execute(f'SELECT subject_id,operation_id,source_digest FROM {CHILDREN} '
                                 'WHERE request_scope=? AND request_id=?', key).fetchall()
            if len(children) != 1:
                return result
            doc, child, proof = children[0]
            if digest(snapshot(c, 'financial', doc)) != proof:
                return dict(result, reason='source_changed')
            native = read_request(rt.runtime_dir, rt.db_path, operation_id, request_scope=SCOPE,
                                  shipment_id=request['shipment_id'], connection=c)
            acceptance = native.get('acceptance') or {}
            if (not native.get('readback_confirmed') or not native.get('settled') or acceptance.get('partial')
                    or len(native.get('results', [])) != 1 or native['results'][0].get('operation_id') != child):
                return result
            rows = c.execute("""SELECT a.raw_json FROM sheet_vitrina_v1_supplier_bank_operation_assignments a
                JOIN sheet_vitrina_v1_supplier_financial_documents d ON d.document_id=a.financial_document_id
                WHERE d.document_id=? AND d.supplier_order_id=? AND d.file_sha256=? AND d.parse_status='confirmed'
                      AND a.supplier_order_id=d.supplier_order_id AND a.source_sha256=d.file_sha256""",
                (doc, request['shipment_id'], request['source_sha256'])).fetchall()
            if not rows:
                return result
            fees = [json.loads(row[0]) for row in rows]
            check(all(r.get('matched_anchor_document_id') == request['payment_id'] for r in fees), 'readback_payment')
            selected = _selected(fees, request)
            check(len(selected) == len(fees) and sorted(selected) == sorted(payload['selected_operation_ids']),
                  'readback_selection')
            _, payment, _ = _payment(c, request)
            if (not payment['complete'] or payment['fee_line_count'] != len(selected)
                    or Decimal(str(payment['fee_totals'].get('RUB', 0))) != Decimal(request['amount_rub'])):
                return dict(result, reason='payment_allocation_changed')
            return dict(result, state='applied', document_id=doc, financial_operation=child,
                        processing=acceptance['state'], source_confirmed=True, amount_rub=request['amount_rub'], lines=len(selected))
