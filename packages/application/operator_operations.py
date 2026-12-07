"""Query-only common projection. Domain receipts remain authoritative."""
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from packages.application.operator_journal_sources import FileHistory, HistoryUnavailable, JournalSources, SqlHistory
from packages.application import operator_ff_overhead as overhead
from packages.application import operator_warehouse_documents as warehouse
from packages.application import operator_report_source_versions as report_sources
from packages.application import operator_fulfillment_services as fulfillment
from packages.application import operator_partner_report as partner_report
from packages.application import operator_supplier_journal as supplier_journal
from packages.application import operator_trade_documents as trade
from packages.application import operator_supplier_contracts as contracts
from packages.application import operator_facility_mappings as facilities
from packages.application import operator_compat_uploads as compat_uploads
from packages.application import operator_nomenclature as nomenclature
from packages.application import operator_policy as policy
from packages.application import operator_external_operations as external
from packages.application import operator_feedback_operations as feedback
from packages.application import operator_business_settings as business_settings
from packages.application import operator_autoanswers_settings as ai_settings
from packages.application import operator_feedback_analysis_settings as analysis_settings
from packages.application import operator_feedback_complaint_schedules as complaint_schedules
from packages.application import operator_complaint_runs as complaint_runs
from packages.application import operator_cleaner_operations as cleaner
from packages.application import operator_balance_jobs as balance_jobs
from packages.application import operator_spp_jobs as spp_jobs

DOMAIN_LABELS = {nomenclature.DOMAIN: 'Справочник SKU', 'registry_bundle_upload': 'Справочники через API', 'cost_price_upload': 'Себестоимость через API', 'ff_pool_document': 'Складские документы', fulfillment.DOMAIN: 'Услуги фулфилмента',
    'plan_report_baseline': 'Исходные данные отчётов',
    'factory_order_dataset': 'Исходные данные планирования',
    partner_report.DOMAIN: 'Настройки партнёрского отчёта'}
DOMAIN_LABELS.update(supplier_journal.LABELS)
DOMAIN_LABELS.update(external.DOMAIN_LABELS)
DOMAIN_LABELS.update(feedback.DOMAIN_LABELS)
DOMAIN_LABELS[ai_settings.DOMAIN]=ai_settings.LABEL
DOMAIN_LABELS[analysis_settings.DOMAIN]=analysis_settings.LABEL
DOMAIN_LABELS[complaint_schedules.DOMAIN]=complaint_schedules.LABEL
DOMAIN_LABELS[complaint_runs.DOMAIN]="Ручные запуски авто-жалоб"
DOMAIN_LABELS[trade.DOMAIN] = 'Библиотека инвойсов и договоров'
DOMAIN_LABELS[contracts.DOMAIN]='Договоры поставщика'
DOMAIN_LABELS[facilities.DOMAIN] = "Склады и связи FBS"
DOMAIN_LABELS.update(policy.KINDS)
DOMAIN_LABELS[business_settings.DOMAIN]='Бизнес-настройки'
DOMAIN_LABELS[cleaner.DOMAIN]=cleaner.LABEL
DOMAIN_LABELS[balance_jobs.DOMAIN]=balance_jobs.LABEL
DOMAIN_LABELS[spp_jobs.DOMAIN]=spp_jobs.LABEL
DEFAULT_DOMAINS = frozenset({'ff_pool_document', fulfillment.DOMAIN})
DOMAIN_SECTIONS = {nomenclature.DOMAIN: 'settings', 'ff_pool_document': 'supply', fulfillment.DOMAIN: 'supply',
    'plan_report_baseline': 'reports', 'factory_order_dataset': 'supply', partner_report.DOMAIN: 'reports'}
DOMAIN_SECTIONS.update({name: 'supply' for name in supplier_journal.LABELS})
DOMAIN_SECTIONS[trade.DOMAIN] = 'settings'
DOMAIN_SECTIONS[contracts.DOMAIN] = 'supply'
DOMAIN_SECTIONS[facilities.DOMAIN] = 'supply'
DOMAIN_SECTIONS.update({name: 'supply' if name == 'wb_incident_policy' else 'settings' for name in policy.KINDS})


def _allowed(allowed_domains, allowed_sections):
    if allowed_sections is None:
        return set(DEFAULT_DOMAINS if allowed_domains is None else allowed_domains).intersection(DOMAIN_LABELS)
    domains = {name for name, section in DOMAIN_SECTIONS.items() if section in set(allowed_sections)}
    return domains if allowed_domains is None else domains.intersection(allowed_domains)


def _common(value):
    value['journal_path'] = '/sheet-vitrina-v1/operations?operation_id=' + value['operation_id']
    value['detail_path'] = '/v1/sheet-vitrina-v1/operations/' + value['operation_id']
    return value


def _overhead_public(conn,row):
    value=overhead._public(conn,row)
    value.update(kind='pool_overhead',document_kind='pool_overhead',title_ru='Накладные расходы ФФ',
                 physical_applied=bool(value['document']),domain='ff_pool_document',
                 journal_path='/sheet-vitrina-v1/operations?operation_id='+value['operation_id'])
    return value


def _trade_sources(conn, *, selected, request_scope, supplier_safe):
    if supplier_safe or not request_scope or trade.DOMAIN not in selected or not trade.exists(conn, trade.TABLE):
        return []
    actions = tuple(sorted(trade.ACTIONS))
    return [(trade.TABLE, 'operation_id', '*',
        'request_scope=? AND action IN (' + ','.join('?' for _ in actions) + ')',
        (request_scope, *actions), lambda connection, row: trade._public(row)['acceptance'])]


CONTRACT_SOURCE = ('(SELECT r.*, s.saved_at AS accepted_at FROM ' + contracts.REQUESTS + ' r JOIN '
    + contracts.STAGES + " s ON s.operation_id=r.operation_id AND s.stage='link_intent')")


def _contract_sources(conn, *, selected, request_scope, supplier_safe):
    if supplier_safe or not request_scope or contracts.DOMAIN not in selected or not trade.exists(conn, contracts.REQUESTS):
        return []
    return [(CONTRACT_SOURCE, 'operation_id', '*',
        "request_scope=? AND action IN ('upload_link','link','unlink')", (request_scope,),
        lambda connection, row: contracts._public(connection, row)['acceptance'])]


def json_search(item):
    """Only public identifiers/fields participate in file-source search."""
    values = (item.get('operation_id'), item.get('actor'), item.get('native_state'),
              item.get('source_ref', {}).get('entity_id'), item.get('title_ru'))
    return ' '.join(str(value or '') for value in values)


def _shared_specs(conn, db_path, selected, *, request_scope, supplier_safe, runtime_dir, actor, external_scope, settings_scope, cleaner_scope, balance_scope):
    sources=supplier_journal.sources(conn, selected=selected, request_scope=request_scope, supplier_safe=supplier_safe, db_path=db_path, runtime_dir=runtime_dir)
    sources.extend(_trade_sources(conn, selected=selected, request_scope=request_scope, supplier_safe=supplier_safe))
    sources.extend(_contract_sources(conn, selected=selected, request_scope=request_scope, supplier_safe=supplier_safe))
    external_source=external.source(conn,selected=selected,scope=external_scope,db_path=db_path)
    if external_source:sources.append(external_source)
    settings_source=business_settings.source(conn,selected=selected,scope=settings_scope)
    if settings_source:sources.append(settings_source)
    cleaner_source=cleaner.source(conn,selected=selected,scope=cleaner_scope,db_path=db_path)
    if cleaner_source:sources.append(cleaner_source)
    balance_source=balance_jobs.source(conn,selected=selected,scope=balance_scope,db_path=db_path)
    if balance_source:sources.append(balance_source)
    if actor and nomenclature.DOMAIN in selected and nomenclature.exists(conn):
        sources.append((nomenclature.TABLE, 'operation_id', '*', 'actor=?', (actor,), nomenclature.public))
    policies = tuple(sorted(selected.intersection(policy.KINDS)))
    if actor and policies and policy.exists(conn):
        sources.append((policy.TABLE, 'operation_id', '*',
            'actor=? AND kind IN (' + ','.join('?' for _ in policies) + ')',
            (actor, *policies), policy.public))
    if 'ff_pool_document' in selected:
        if overhead._exists(conn):
            sources.append((overhead.TABLE, 'request_id', '*', '1', (), _overhead_public))
        if warehouse.exists(conn):
            sources.append((warehouse.TABLE, 'request_id', '*', '1', (), warehouse._public))
    if fulfillment.DOMAIN in selected and fulfillment._exists(conn, fulfillment.TABLE):
        sources.append((fulfillment.TABLE, 'operation_id', '*', '1', (), fulfillment._public))
    compatibility = tuple(sorted(selected.intersection(compat_uploads.DOMAINS)))
    if compatibility and compat_uploads.exists(conn):
        sources.append((compat_uploads.TABLE, 'operation_id', '*',
            'domain IN (' + ','.join('?' for _ in compatibility) + ')', compatibility, compat_uploads.public))
    reports = tuple(sorted(selected.intersection(report_sources.DOMAINS)))
    if partner_report.DOMAIN in selected and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (partner_report.TABLE,)).fetchone():
        sources.append((partner_report.TABLE, 'operation_id', '*', '1', (), partner_report.public))
    if reports and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (report_sources.TABLE,)).fetchone():
        sources.append((report_sources.TABLE, 'operation_id', report_sources.PUBLIC_COLUMNS,
            'domain IN (' + ','.join('?' for _ in reports) + ')', reports,
            lambda connection, row: report_sources.public(dict(row))))
    return sources


def _search_columns(supplier_safe):
    search_columns = {report_sources.TABLE: 'after_json', partner_report.TABLE: "product_name || ' ' || nm_id", external.TABLE: external.SEARCH_COLUMNS}
    search_columns.update({feedback.AUTO_TABLE: "processing_key || ' ' || feedback_id", feedback.BUYER_TABLE: "id || ' ' || kind || ' ' || item_id"})
    search_columns[ai_settings.TABLE] = "event_id || ' ' || json_extract(details_json,'$.saved_settings.mode')"
    search_columns[trade.TABLE] = "coalesce(json_extract(source_json,'$.document.number'),'') || ' ' || coalesce(json_extract(source_json,'$.document.file_original_name'),'') || ' ' || action"
    search_columns[business_settings.TABLE] = "operation_id || ' ' || config_key"
    search_columns[cleaner.TABLE] = "request_id || ' ' || route"
    search_columns[CONTRACT_SOURCE] = "shipment_id || ' ' || action || ' ' || coalesce(json_extract(order_json,'$.header.invoice_no'),'')"
    financial = supplier_journal.financial
    search_columns[financial.REQUESTS] = ("shipment_id || ' ' || action || ' ' || coalesce((SELECT group_concat(child.subject_id,' ') FROM "
        + financial.CHILDREN + ' child WHERE child.request_scope=' + financial.REQUESTS + '.request_scope AND child.request_id='
        + financial.REQUESTS + ".request_id),'')")
    if supplier_safe:
        # Safe supplier routes must not reveal internal operands through
        # search existence/counts even when rows themselves are redacted.
        search_columns[supplier_journal.shipments.TABLE] = (
            "coalesce(json_extract(source_json,'$.header.invoice_no'),'') || ' ' || "
            "coalesce(json_extract(source_json,'$.header.shipment_date'),'')")
    search_columns[balance_jobs.TABLE] = "client_request_id || ' ' || calculation_id || ' ' || job_id"
    return search_columns


def _shared_alias(conn, identity, allowed, db_path, request_scope, supplier_safe, runtime_dir):
    if request_scope and not supplier_safe and runtime_dir is not None:
        for family in sorted(allowed.intersection(supplier_journal.FINANCIAL_DOMAINS)):
            value = supplier_journal.financial_acceptance(conn, runtime_dir, db_path, identity,
                request_scope=request_scope, domain=family)
            if value:
                return _common(value)
    if 'ff_pool_document' in allowed:
        canonical=overhead._resolve(conn,identity) if (overhead._exists(conn) or warehouse.exists(conn)) else identity
        for table,reader in ((overhead.TABLE,_overhead_public),(warehouse.TABLE,warehouse._public)):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'",(table,)).fetchone():
                row=conn.execute(f'SELECT * FROM {table} WHERE request_id=?',(canonical,)).fetchone()
                if row:
                    return _common(reader(conn,row))
    return None


@contextmanager
def _histories(db_path, selected, *, identity=None, search='', request_scope='', supplier_safe=False,
               runtime_dir=None, actor='', external_scope=None, feedback_scope=None,
               settings_scope=None, ai_settings_scope=None, analysis_settings_scope=None,
               complaint_schedules_scope=None, complaint_runs_scope=None, cleaner_scope=None,
               balance_scope=None, spp_scope=None, unavailable_scopes=()):
    from packages.application.search_cluster_cleaner_store import CleanerStore
    from packages.application.storage_registry import StoreRegistry

    histories = JournalSources()
    histories.unavailable.update(selected.intersection(unavailable_scopes))
    selected = selected.difference(histories.unavailable)
    shared = set(selected)
    columns = _search_columns(supplier_safe)

    def add_sql(conn, domains, spec):
        if spec:
            table = spec[0]
            date = 'created_at' if table in (external.TABLE, balance_jobs.TABLE) else 'accepted_at'
            histories.add(domains, SqlHistory(conn, spec, date=date, search_column=columns.get(table, 'source_json'), search=search))

    def files(domain, source, scope, exact=None):
        shared.discard(domain)
        if domain in selected and scope is not None:
            with histories.opening({domain}):
                if identity is not None and exact is not None:
                    value = exact(identity)
                    items = [value] if value is not None else []
                else:
                    items = source(selected={domain}, scope=scope)
                if search:
                    items = [item for item in items if search.casefold() in json_search(item).casefold()]
                histories.add({domain}, FileHistory(items))

    files('feedback_complaint', feedback.complaint_items, feedback_scope)
    files(analysis_settings.DOMAIN, analysis_settings.items, analysis_settings_scope)
    files(complaint_schedules.DOMAIN, complaint_schedules.items, complaint_schedules_scope)
    files(complaint_runs.DOMAIN, complaint_runs.items, complaint_runs_scope)
    files(spp_jobs.DOMAIN, lambda **kw: spp_jobs.items(db_path=db_path, **kw), spp_scope,
          lambda key: spp_jobs.read(identity=key, selected=selected, scope=spp_scope, db_path=db_path))
    if facilities.DOMAIN in shared and request_scope and not supplier_safe:
        files(facilities.DOMAIN, lambda **kw: facilities.journal_entries(db_path, request_scope=request_scope), request_scope,
              lambda key: facilities.read(db_path, request_scope=request_scope, operation_id=key).get('acceptance'))

    with ExitStack() as stack:
        for domain in ('feedback_reply', 'buyer_support', ai_settings.DOMAIN):
            shared.discard(domain)
            scope = ai_settings_scope if domain == ai_settings.DOMAIN else feedback_scope
            if domain not in selected or scope is None or not scope.actor:
                continue
            with histories.opening({domain}):
                conn = stack.enter_context(feedback.history_reader())
                specs = ([ai_settings.source(conn, selected={domain}, scope=scope)] if domain == ai_settings.DOMAIN
                         else feedback.sources(conn, selected={domain}, scope=scope))
                if not specs or specs == [None]:
                    raise HistoryUnavailable({domain})
                for spec in specs:
                    add_sql(conn, {domain}, spec)

        if cleaner.DOMAIN in shared:
            shared.remove(cleaner.DOMAIN)
            with histories.opening({cleaner.DOMAIN}):
                if cleaner_scope is None:
                    raise HistoryUnavailable({cleaner.DOMAIN})
                store = CleanerStore(StoreRegistry(cleaner_scope.runtime_dir))
                if Path(db_path).resolve() != store.registry.resolve('operational').resolve():
                    raise ValueError('operator_cleaner_source_binding_invalid')
                conn = stack.enter_context(store.audit_source())
                if conn is None:
                    conn = stack.enter_context(store.read())
                if not conn.in_transaction:
                    conn.execute("BEGIN")
                add_sql(conn, {cleaner.DOMAIN}, cleaner.source(conn, selected=selected, scope=cleaner_scope, db_path=store.path))

        if 'keyword_cleaner' in shared and external_scope is not None:
            shared.remove('keyword_cleaner')
            with histories.opening({'keyword_cleaner'}):
                conn = stack.enter_context(external.cleaner_history(db_path, external_scope))
                if conn is None:
                    shared.add('keyword_cleaner')
                else:
                    add_sql(conn, {'keyword_cleaner'}, external.source(
                        conn, selected={'keyword_cleaner'}, scope=external_scope, db_path=db_path, local_cleaner=True))

        common = None
        if shared:
            with histories.opening(shared):
                common = stack.enter_context(closing(overhead.readonly(db_path)))
            if common is not None:
                for domain in sorted(shared):
                    with histories.opening({domain}):
                        specs = _shared_specs(common, db_path, {domain}, request_scope=request_scope, supplier_safe=supplier_safe,
                                              runtime_dir=runtime_dir, actor=actor, external_scope=external_scope,
                                              settings_scope=settings_scope, cleaner_scope=cleaner_scope, balance_scope=balance_scope)
                        for spec in specs:
                            add_sql(common, {domain}, spec)
        yield histories, common, shared


def journal(db_path, *, page=1, limit=25, allowed_domains=None, allowed_sections=None,
            domain='all', search='', **scopes):
    if type(page) is not int or type(limit) is not int or not 1 <= page <= 100000 or not 1 <= limit <= 100:
        raise ValueError('invalid_operation_journal_page')
    if domain not in ('', 'all', *DOMAIN_LABELS):
        raise ValueError('invalid_operation_domain')
    search = str(search or '').strip()
    if len(search) > 200:
        raise ValueError('invalid_operation_search')
    allowed = _allowed(allowed_domains, allowed_sections)
    selected = allowed if domain in ('', 'all') else allowed.intersection({domain})
    with _histories(db_path, selected, search=search, **scopes) as (sources, _, __):
        items, total = sources.page((page - 1) * limit, limit)
        unavailable = sorted(sources.unavailable)
    return dict(contract_name='operator_operations_v1', status='partial' if unavailable else 'ready',
                unavailable_domains=unavailable, items=[_common(item) for item in items], page=page, limit=limit,
                total=total, has_more=page * limit < total,
                available_domains=[dict(domain=key, label_ru=DOMAIN_LABELS[key]) for key in sorted(allowed)])


def read_acceptance(db_path, identity, *, allowed_domains=None, allowed_sections=None, domain='',
                    request_scope='', supplier_safe=False, runtime_dir=None, **scopes):
    allowed = _allowed(allowed_domains, allowed_sections)
    # Native namespaced identities carry their source on older, unqualified
    # bookmarks. Unrelated missing files cannot turn a denied lookup into 503.
    typed = {
        'ai-settings:': ai_settings.DOMAIN, 'analysis-settings:': analysis_settings.DOMAIN,
        'complaint-schedules:': complaint_schedules.DOMAIN, 'complaint-run:': complaint_runs.DOMAIN,
        'feedback-reply:': 'feedback_reply', 'feedback-complaint:': 'feedback_complaint',
        'buyer-support:': 'buyer_support', 'cleaner-request:': cleaner.DOMAIN,
        'spp-start:': spp_jobs.DOMAIN, 'balance-apply:': balance_jobs.DOMAIN,
    }
    if not domain:
        domain = next((owner for prefix, owner in typed.items() if identity.startswith(prefix)), '')
        if not domain:
            allowed.difference_update(typed.values())
    if domain:
        if domain not in DOMAIN_LABELS:
            raise ValueError('invalid_operation_domain')
        allowed.intersection_update({domain})
    with _histories(db_path, allowed, identity=identity, request_scope=request_scope, supplier_safe=supplier_safe,
                    runtime_dir=runtime_dir, **scopes) as (sources, common, shared):
        alias = None
        if common is not None:
            with sources.opening(shared):
                alias = _shared_alias(common, identity, shared, db_path, request_scope, supplier_safe, runtime_dir)
        item = sources.lookup(identity, alias)
        return _common(item) if item is not None else None
