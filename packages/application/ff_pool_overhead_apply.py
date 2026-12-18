"""Production Apply for one current-day manual FF overhead source.

The only submitted action is the same durable confirmation as the operator UI.
Posting, allocation, publication and T1 retention belong to the regular cycle.
"""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import pwd
import re
import socket

from apps.production_apply_contract import AdapterError, AmbiguousSubmit
from packages.application import ff_pool_documents as native
from packages.application import ff_pool_surfaces as surfaces
from packages.application import fulfillment_payment_proof as payments
from packages.application import operator_ff_overhead as operator
from packages.application.business_data_procedure_admission import admitted_write
from packages.application.business_data_write_barrier import barrier_status
from packages.application.fbs_accounting_runtime import readonly_book_connection
from packages.application.fbs_overhead_presentation import OverheadAccountingView
from packages.application.fbs_snapshot_cost import fingerprint
from packages.application.fbs_snapshot_cost_sources import _documents
from packages.application.storage_registry import StoreRegistry, generation_pin
from packages.application.warehouse_domain_write_guard import assert_warehouse_domain_write_allowed
from packages.application.warehouse_functional_lock import warehouse_functional_write_lock
from packages.business_time import current_business_date_iso


ACTION = 'confirm_manual_ff_overhead_source'
APP = Path(__file__).resolve().parents[2]
FIELDS = {'hostname', 'runtime_dir', 'runtime_sha', 'storage_manifest_sha256', 'source_key',
          'business_date', 'facility_id', 'facility_name', 'scope', 'category', 'amount_rub', 'comment'}
PAYMENT = {'invoice_number', 'payment_fingerprint'}
# In reviewed requests sha256:<hex> denotes a payment. File digests in
# the accompanying memo use e.g. "PDF <hex>" and do not claim a payment.
PAYMENT_MARK = re.compile(
    r'(?:sha256\s*:|\b(?:плат[её]ж[а]?|payment_fingerprint)\s*[:=]?)\s*([0-9a-f]{64})(?![0-9a-f])', re.I)


def require(ok, reason):
    if not ok:
        raise AdapterError('ff_overhead_' + reason)


def _now():
    return datetime.now(timezone.utc)


def _manifest(request):
    manifest = dict(facility_id=request['facility_id'], scope=request['scope'], category=request['category'],
                    amount_rub=request['amount_rub'], comment=request['comment'], source_mode='manual',
                    manual_source_key=request['source_key'], payment_evidence={})
    if 'payment_fingerprint' in request:
        manifest['manual_payment_reference'] = {k: request[k] for k in PAYMENT}
    return manifest


def _validate(request, operation_id):
    require(set(request) in (FIELDS, FIELDS | PAYMENT)
            and all(type(v) is str and v and v.strip() == v for v in request.values()), 'invalid_fields')
    require(re.fullmatch(r'[a-z0-9][a-z0-9._-]{7,119}', operation_id), 'invalid_operation_id')
    key = request['source_key']
    require(re.fullmatch(r'[a-z0-9][a-z0-9._-]{7,99}', key), 'invalid_source_key')
    note = request['comment']
    require(note.count('[' + key + ']') == 1 and len(note) <= 1000
            and note == ' '.join(note.split()) and not surfaces.SAFE_TEXT_RE.search(note), 'exact_source_note_required')
    require(request['category'] in native.OVERHEAD_EXPENSE_CATEGORIES
            and request['scope'] in ('FBS', 'FBO', 'both'), 'invalid_expense_scope')
    label = native.OVERHEAD_EXPENSE_CATEGORY_LABELS_RU[request['category']]
    require(len(label + ': ' + note) <= 1000, 'expense_basis_too_long')
    if request['category'] == 'fbs_order_processing':
        require(request['scope'] == 'FBS', 'invalid_expense_scope')
        require(PAYMENT.issubset(request), 'payment_reference_required')
    amount = request['amount_rub']
    require(re.fullmatch(r'(0|[1-9][0-9]{0,13})[.][0-9]{2}', amount) and Decimal(amount) > 0, 'invalid_amount')
    markers = {'sha256:' + digest.lower() for digest in PAYMENT_MARK.findall(note)}
    require(not markers or markers == {request.get('payment_fingerprint')}, 'payment_reference_required')
    if 'payment_fingerprint' in request:
        fp, invoice = request['payment_fingerprint'], request['invoice_number']
        require(re.fullmatch(r'sha256:[0-9a-f]{64}', fp) and fp in note and markers
                and re.fullmatch(r'[0-9]{1,32}', invoice)
                and operator.invoice_in_text(invoice, note.replace(fp, '')), 'payment_reference_required')


def _target(request, operation_id, *, readback=False):
    _validate(request, operation_id)
    root = Path(request['runtime_dir'])
    require(root.is_absolute() and root == root.resolve() and root.is_dir()
            and request['hostname'] == socket.gethostname() and (root.parent / 'app').resolve() == APP,
            'wrong_runtime')
    require(re.fullmatch('[0-9a-f]{40}', request['runtime_sha']), 'invalid_runtime_sha')
    if not readback:
        require((APP / '.wb-core-runtime-sha').read_text().strip() == request['runtime_sha'], 'runtime_changed')
    registry = StoreRegistry(root)
    authority = registry.load()
    require(authority.manifest_sha256 == request['storage_manifest_sha256'], 'storage_changed')
    db = registry.resolve('operational', manifest=authority)
    for path in (db, root / 'fbs-snapshot-accounting.sqlite3'):
        if readback and path != db:
            continue
        with path.open('rb') as file:
            if file.read(20)[18] == 2:
                require(all(Path(str(path) + ext).is_file() for ext in ('-shm', '-wal')), 'readonly_wal_unavailable')
    marker = root / 'evidence' / 'ff-pool-overhead' / (operation_id + '.json')
    require(marker.resolve() == marker, 'invalid_evidence_path')
    return root, registry, authority, db, marker


def _duplicate_check(conn, request, *, own=''):
    tag = '[' + request['source_key'] + ']'
    manifest = _manifest(request)
    fp = request.get('payment_fingerprint')
    if fp:
        require(not operator.confirmed_manual_payment(conn, fp, request['invoice_number']), 'invoice_already_seen')
        for table in (native.OVERHEAD_PAYMENT_EVIDENCE_TABLE, payments.PREVIEWS, payments.CONFIRMATIONS):
            require(not conn.execute(f'SELECT 1 FROM {table} WHERE payment_fingerprint=? LIMIT 1', (fp,)).fetchone(),
                    'payment_already_seen')
        invoice = request['invoice_number']
        for source, parsed in conn.execute(f'SELECT source_json,parser_json FROM {payments.PREVIEWS}'):
            payment = json.loads(parsed)
            require(json.loads(source).get('expected_invoice_number') != invoice
                    and (payment.get('invoice_reference') or {}).get('number') != invoice
                    and not operator.invoice_in_text(invoice, payment.get('payment_purpose') or ''), 'invoice_already_seen')
        for table, column in ((payments.UPLOADS, 'original_filename'), (payments.LINES, 'service_name')):
            require(not any(operator.invoice_in_text(invoice, str(row[0]))
                            for row in conn.execute(f'SELECT {column} FROM {table}')),
                    'invoice_already_seen')
    for row in conn.execute(f"""SELECT request_payload_json FROM {native.REQUESTS_TABLE}
        WHERE document_kind='pool_overhead' AND request_id<>?""", (own,)):
        prior = json.loads(row[0])
        note = prior.get('comment') or ''
        require(tag not in note and not operator.source_key_in_comment(prior, request['comment']), 'source_already_seen')
        require(not operator.payment_in_comment(prior, request['comment'])
                and not operator.payment_in_comment(manifest, note), 'invoice_already_seen')
        if fp:
            evidence = prior.get('payment_evidence') or {}
            require(fp != evidence.get('payment_fingerprint')
                    and not operator.invoice_in_text(invoice, evidence.get('payment_purpose') or '')
                    and (evidence.get('invoice_reference') or {}).get('number') != invoice,
                    'invoice_already_seen')


def _before(conn, root, request, operation_id, *, now, own=''):
    assert_warehouse_domain_write_allowed(conn, writer='ff_overhead_confirmation')
    row = conn.execute(f'SELECT name,active,display_timezone FROM {native.FACILITIES_TABLE} WHERE facility_id=?',
                       (request['facility_id'],)).fetchone()
    require(row and row['active'] and row['name'] == request['facility_name'], 'wrong_facility')
    day = surfaces._business_date_in_timezone(now.isoformat(), row['display_timezone'])
    require(day == current_business_date_iso(now) == request['business_date'], 'not_current_day')
    require(operator._resolve(conn, operation_id) == (own or operation_id), 'operation_alias_conflict')
    _duplicate_check(conn, request, own=own)
    epoch = native._writer_epoch(conn)
    # The native job also requires positive physical stock with known capital.
    # Its ledger shares are not the accounting allocation shown to the operator.
    plan = native._plan_pool_overhead(conn, epoch=epoch, manifest=_manifest(request),
        request=dict(request_identity=fingerprint(request), source_sha256='', source_filename=''))
    with readonly_book_connection(root) as book:
        version = book.execute('SELECT version FROM accounting_current').fetchone()[0]
    return dict(facility=dict(row), epoch=epoch, accounting_version=version,
                native_basis=plan['domain_manifest']['basis_digest'],
                storage=request['storage_manifest_sha256'], business_date=day, source_key=request['source_key'],
                write_barrier=bool(barrier_status(root)['active']))


def _allocation(root, db, request, *, now):
    view = OverheadAccountingView(root, db, now=now)
    day = request['business_date']
    require(view.book and view.book['active'] and not view.book.get('publication_error')
            and view.book['state']['periods'].get(day, {}).get('status') == 'open', 'open_book_required')
    result = view.resolve(_manifest(request), day=day, posted=False)
    require(result and result['allocation_status'] == 'preview' and result['denominator_quantity'] > 0
            and Decimal(result['allocation_total_rub']) == Decimal(request['amount_rub']), 'allocation_unavailable')
    # Synthetic preview timestamps vary. Bind the actual SKU weights and amounts.
    return dict(accounting_version=view.version, denominator_quantity=result['denominator_quantity'],
                pool_allocations_rub=result['pool_allocations_rub'], lines_sha256=fingerprint(result['lines']))


def _write_intent(marker, value):
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as file:
        json.dump(value, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    directory = os.open(marker.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _saved(marker, request, operation_id):
    if not marker.exists():
        return None
    value = json.loads(marker.read_text())
    preview = value['preview']
    require(value['request_digest'] == fingerprint(request) and preview['operation_id'] == operation_id
            and preview['candidate_sha256'] == fingerprint(dict(operation_id=operation_id, request=request,
                                                               scope=preview['scope'])),
            'operation_request_conflict')
    return value


def _check_request(row, request, operation_id, intent):
    manifest = _manifest(request)
    revision = fingerprint(dict(document_kind='pool_overhead', business_date=request['business_date'],
                                manifest=manifest))
    require(row and row['document_kind'] == 'pool_overhead' and row['source_type'] == 'ff_pool_overhead_manual'
            and row['client_request_id'] == operation_id and row['actor'] == intent['actor']
            and row['business_date'] == request['business_date'] and not row['source_sha256']
            and row['idempotency_epoch'] == intent['preview']['scope']['epoch']
            and row['source_revision'] == revision and json.loads(row['request_payload_json']) == manifest,
            'saved_source_changed')


def _completion(conn, row, receipt, request, expected):
    # The cycle's own checks bind the immutable document, unique queue and
    # retained recovery record. A green queue alone is insufficient.
    frozen = operator._completion_source(conn, row['request_id'])
    proof = receipt['processing_receipt']
    current = proof.get('native_completion') or {}
    allocation = current.get('allocation') or proof.get('canonical_allocation') or {}
    published = current.get('accounting_publication') or proof.get('accounting_publication') or {}
    pools = {'FBS', 'FBO'} if request['scope'] == 'both' else {request['scope']}
    amounts = allocation.get('pool_allocations_rub') or {}
    require(row['state'] == 'complete' and receipt['publication']['status'] == 'complete'
            and (not current or current['source'] == frozen)
            and proof['document_id'] == row['posted_document_id'] and proof['native_posted'] is True
            and proof['native_recovery']['operation_id'] == row['recovery_operation_id']
            and proof['native_recovery']['lifecycle'] == 'retained'
            and published.get('status') == 'published' and published.get('historical_replay') is False
            and allocation.get('allocation_status') == 'published'
            and amounts and set(amounts).issubset(pools)
            and sum(map(Decimal, amounts.values())) == Decimal(request['amount_rub'])
            and allocation['business_date'] == request['business_date']
            and allocation['accounting_version'] == published['accounting_version']
            and Decimal(allocation['allocation_total_rub']) == Decimal(request['amount_rub']),
            'completion_unproven')
    return dict(completed=True, publication_operation_id=published['operation_id'],
                allocation={k: v for k, v in allocation.items() if k != 'lines'},
                pool_totals_match_preview=all(expected[k] == allocation[k]
                    for k in ('denominator_quantity', 'pool_allocations_rub')))


class FfPoolOverheadAdapter:
    def preview(self, request, operation_id):
        root, registry, authority, db, marker = _target(request, operation_id)
        prior = _saved(marker, request, operation_id)
        if prior:
            return prior['preview']
        with closing(registry.connect('operational', mode='ro', operation=ACTION, manifest=authority)) as conn:
            conn.execute('BEGIN')
            now = _now()
            before = _before(conn, root, request, operation_id, now=now)
        allocation = _allocation(root, db, request, now=now)
        require(before['accounting_version'] == allocation['accounting_version'], 'book_changed')
        scope = dict(action=ACTION, epoch=before['epoch'], allocation_preview=allocation,
                     write_barrier=before['write_barrier'], **{k: request[k] for k in (
                         'facility_id', 'facility_name', 'scope', 'amount_rub', 'category', 'source_key',
                         'business_date', 'comment')})
        return dict(operation_id=operation_id, target=request['hostname'] + ':' + str(db), scope=scope,
                    prestate_sha256=fingerprint(before),
                    candidate_sha256=fingerprint(dict(operation_id=operation_id, request=request, scope=scope)),
                    recovery=dict(intent=str(marker), kind='operator_source_cancellation_before_posting_or_native_T1_review'))

    def apply(self, request, operation_id, preview):
        root, registry, authority, db, marker = _target(request, operation_id)
        require(not barrier_status(root)['active'], 'maintenance_active')
        with admitted_write(root), generation_pin(root), warehouse_functional_write_lock(root, timeout_seconds=5):
            require(_target(request, operation_id)[2] == authority, 'storage_changed')
            require(not marker.exists(), 'readback_required')
            with closing(registry.connect('operational', mode='ro', operation=ACTION, manifest=authority)) as conn:
                conn.execute('BEGIN')
                before = _before(conn, root, request, operation_id, now=_now())
            require(not before['write_barrier'] and fingerprint(before) == preview['prestate_sha256']
                    and fingerprint(dict(operation_id=operation_id, request=request, scope=preview['scope']))
                    == preview['candidate_sha256'], 'preview_changed')
            actor = f'{pwd.getpwuid(os.geteuid()).pw_name}@{socket.gethostname()}:{os.geteuid()}'
            intent = dict(request_digest=fingerprint(request), preview=preview, actor=actor)
            surface = surfaces.FfPoolSurface(runtime_dir=root, db_path=db,
                timestamp_factory=lambda: _now().isoformat().replace('+00:00', 'Z'))
            payload = dict(request_id=operation_id, business_date=request['business_date'],
                           **{k: request[k] for k in ('facility_id', 'scope', 'category', 'amount_rub', 'comment')})

            def confirm_guard(conn, row, now):
                _check_request(row, request, operation_id, intent)
                instant = datetime.fromisoformat(now.replace('Z', '+00:00'))
                require(row['state'] == 'ready' and not row['posted_document_id']
                        and _before(conn, root, request, operation_id, now=instant, own=row['request_id']) == before,
                        'confirmation_source_changed')

            _write_intent(marker, intent)
            try:
                draft = surface.accept_pool_overhead_preview(payload, actor=actor,
                    manual_source_key=request['source_key'],
                    manual_payment_reference=_manifest(request).get('manual_payment_reference'))
                require(draft['confirm_allowed'] and draft['client_request_id'] == operation_id, 'draft_not_confirmable')
                surface.confirm_document(operation_id, actor=actor, overhead_confirmation_guard=confirm_guard)
            except Exception as exc:
                raise AmbiguousSubmit('ff_overhead_inspect_same_confirmation') from exc
        return dict(operation_id=operation_id, disposition='submitted', action=ACTION)

    def readback(self, request, operation_id):
        _, registry, authority, _, marker = _target(request, operation_id, readback=True)
        result = dict(operation_id=operation_id, action=ACTION, source_confirmed=False, posted=False, completed=False)
        try:
            intent = _saved(marker, request, operation_id)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return dict(result, state='ambiguous', reason='intent_incomplete')
        with closing(registry.connect('operational', mode='ro', operation=ACTION, manifest=authority)) as conn:
            conn.execute('BEGIN')
            identity = operator._resolve(conn, operation_id)
            row = conn.execute(f"""SELECT {operator.COMPLETION_REQUEST_COLUMNS},client_request_id,source_type,state
                                   FROM {native.REQUESTS_TABLE} WHERE request_id=?""", (identity,)).fetchone()
            if not intent or not row:
                state = 'ambiguous' if intent or row else 'not_submitted'
                return dict(result, state=state)
            _check_request(row, request, operation_id, intent)
            result.update(request_id=identity, native_state=row['state'])
            confirmed = conn.execute(f'SELECT * FROM {operator.TABLE} WHERE request_id=?', (identity,)).fetchone()
            if not confirmed:
                return dict(result, state='ambiguous', operator_state='unconfirmed')
            source = json.loads(confirmed['source_json'])
            require(confirmed['source_digest'] == fingerprint(source) and confirmed['actor'] == intent['actor']
                    and source['manifest'] == _manifest(request) and source['facility_name'] == request['facility_name']
                    and source['business_date'] == request['business_date']
                    and source['request_identity'] == row['request_identity'], 'confirmation_mismatch')
            receipt = operator._public(conn, confirmed)
            status = receipt['state']
            result.update(operator_state=status, source_digest=confirmed['source_digest'], source_confirmed=True,
                          accepted_at=confirmed['accepted_at'], reason=receipt['reason_code'],
                          state='failed' if status in ('cancelled', 'needs_attention') else 'applied')
            document = row['posted_document_id']
            if not document:
                require(status != 'completed', 'posted_document_missing')
                return result
            docs = _documents(conn, document_id=document, native_only=True)
            owner = conn.execute(f'SELECT request_id FROM {native.DOCUMENTS_TABLE} WHERE document_id=?',
                                 (document,)).fetchone()
            require(len(docs) == 1 and owner and owner['request_id'] == identity and docs[0]['kind'] == 'pool_overhead'
                    and docs[0]['source_revision'] == row['source_revision']
                    and len(docs[0]['cost_document']['expense_lines']) == 1
                    and all(m['quantity_delta'] == 0 for m in docs[0]['cost_document']['movements'])
                    and sum(Decimal(m['capital_delta_rub']) for m in docs[0]['cost_document']['movements'])
                    == Decimal(request['amount_rub'])
                    and docs[0]['business_date'] == request['business_date']
                    and all(docs[0]['cost_document']['domain'][k] == v for k, v in _manifest(request).items()
                            if k not in ('manual_payment_reference', 'manual_source_key')),
                    'posted_document_changed')
            publication = receipt['publication'] or {}
            result.update(posted=True, document_id=document, recovery_operation_id=row['recovery_operation_id'],
                          publication_status=publication.get('status'), queue_id=publication.get('queue_id'),
                          economics_status=publication.get('economics_status'), finance_status=publication.get('finance_status'))
            if status == 'completed':
                expected = intent['preview']['scope']['allocation_preview']
                result.update(_completion(conn, row, receipt, request, expected))
            return result
