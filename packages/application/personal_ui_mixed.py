"""Compose mixed screen contracts without giving personal views domain ownership.

A committed domain revision selects one prepared view. Preparing another anchor
is harmless until the domain transaction commits; table-only saves never open a
writable operational connection. Callers hold the shared lifecycle lock.
"""
from contextlib import closing
from dataclasses import asdict
import json

from packages.application import operator_business_settings as business
from packages.application import personal_ui_store as ui

FIELDS = business.FIELDS
PUBLIC = ('status', 'user_key', 'config_key', 'schema_version', 'revision', 'updated_at', 'config')


def _default(key):
    if key == 'sku_management':
        from packages.application.sku_management import validate_forecast_settings
        return asdict(validate_forecast_settings({}))
    if key == 'sku_inventory_balance':
        from packages.application.sku_inventory_balance import _sanitize_calculation_settings
        return _sanitize_calculation_settings({})
    raise ValueError('unsupported_personal_ui_mixed_key')


def _business_config(record, key):
    config = dict(record.get('config') or {}) if record.get('status') == 'ok' else {}
    config.pop('table', None)
    # Current callers materialize defaults on missing rows before table saves.
    # Keep that same value on reads, and in an exported UI-only initial record.
    if record.get('status') != 'ok':
        config[FIELDS[key]] = _default(key)
    return config


def _same_business(key, left, right):
    field = FIELDS[key]
    def normalized(value):
        if key == 'sku_management':
            from packages.application.sku_management import validate_forecast_settings
            return asdict(validate_forecast_settings(value if isinstance(value, dict) else {}))
        from packages.application.sku_inventory_balance import _sanitize_calculation_settings
        return _sanitize_calculation_settings(value)
    left_field, right_field = left.get(field), right.get(field)
    known = set(_default(key))
    unknown_changed = isinstance(left_field, dict) and any(
        name not in known and (not isinstance(right_field, dict) or right_field.get(name) != value)
        for name, value in left_field.items())
    return (not unknown_changed and normalized(left_field) == normalized(right_field)
            and {name: value for name, value in left.items() if name != field}
            == {name: value for name, value in right.items() if name != field})


def _replay(user, key, schema, payload, previous):
    return dict(_record(user, key, schema, payload, previous['accepted_at'], previous['revision']),
                acceptance=business.public(previous))


def _personal(config):
    return {'table': config['table']} if 'table' in config else {}


def _check_head(db, domain):
    head = db.execute('SELECT revision,source_digest FROM domain_heads WHERE user_key=? AND config_key=?',
                      (domain['user_key'], domain['config_key'])).fetchone()
    observed = int(domain.get('revision') or 0)
    if head is not None:
        if observed < head['revision']:
            raise ValueError('personal_ui_mixed_domain_rewound')
        if observed == head['revision'] and ui.domain_digest(domain) != head['source_digest']:
            raise ValueError('personal_ui_mixed_source_changed')
    return head


def _confirm_head(db, domain):
    # Caller holds the exclusive pair lock. Only a matching reachable prepare
    # may advance a confirmed domain head after an interrupted native commit.
    compose(db, domain)
    head = _check_head(db, domain)
    revision = int(domain.get('revision') or 0)
    if revision and (head is None or revision > head['revision']):
        db.execute('INSERT INTO domain_heads(user_key,config_key,revision,source_digest) VALUES(?,?,?,?) '
                   'ON CONFLICT(user_key,config_key) DO UPDATE SET revision=excluded.revision,'
                   'source_digest=excluded.source_digest',
                   (domain['user_key'], domain['config_key'], revision, ui.domain_digest(domain)))
        db.commit()


def _personal_for_save(payload, current, key):
    personal = _personal(payload)
    prior = (current.get('config') or {}).get('table')
    supplied = personal.get('table')
    if isinstance(prior, dict) and isinstance(supplied, dict):
        known = {'visible_columns', 'column_order', 'column_widths', 'filters', 'sort'}
        if key == 'sku_inventory_balance':
            known.add('preset')
        opaque = {name: value for name, value in prior.items() if name not in known}
        table = dict(opaque, **supplied)
        if key == 'sku_inventory_balance':
            from packages.application.sku_inventory_balance import BALANCE_COLUMNS
            nested_keys = {'filters': {'status', 'search'}, 'column_widths': set(BALANCE_COLUMNS)}
        else:
            from packages.application.sku_management import TABLE_COLUMN_KEYS, TABLE_FILTER_KEYS
            nested_keys = {'filters': TABLE_FILTER_KEYS, 'column_widths': TABLE_COLUMN_KEYS}
        for name, available in nested_keys.items():
            if isinstance(prior.get(name), dict) and isinstance(table.get(name), dict):
                unknown = {k: v for k, v in prior[name].items() if k not in available}
                table[name] = {**unknown, **table[name]}
        personal['table'] = table
    return personal


def compose(db, domain_record):
    """Pure read of the current reachable anchor, suitable for rollback export."""
    key = domain_record['config_key']
    if key not in FIELDS:
        raise ValueError('unsupported_personal_ui_mixed_key')
    user = domain_record['user_key']
    _check_head(db, domain_record)
    anchor = int(domain_record.get('revision') or 0)
    view = ui.view(db, user, key, anchor)
    if view is None:
        if domain_record.get('status') != 'ok':
            return ui.missing(user, key)
        raise ValueError('personal_ui_mixed_view_missing')
    if view.get('source_digest') != ui.domain_digest(domain_record):
        raise ValueError('personal_ui_mixed_source_changed')
    result = {field: view[field] for field in PUBLIC if field in view}
    result.update(status='ok', user_key=user, config_key=key)
    config = _business_config(domain_record, key)
    config.update(_personal(view.get('config') or {}))
    result['config'] = config
    return result


def load(runtime, db, user, key):
    with ui.key_lock(runtime, user, key, exclusive=True):
        domain = ui.domain_record(runtime, user, key)
        result = compose(db, domain)
        _confirm_head(db, domain)
        return result


def list_records(runtime, db, key):
    """No lifecycle/key lock upgrade: caller already excludes lifecycle changes."""
    domains = {item['user_key']: item for item in ui.domain_records(runtime, key)}
    users = set(domains)
    users.update(row[0] for row in db.execute('SELECT DISTINCT user_key FROM views WHERE config_key=?', (key,)))
    users.update(row[0] for row in db.execute('SELECT user_key FROM domain_heads WHERE config_key=?', (key,)))
    result = []
    for user in sorted(users):
        record = load(runtime, db, user, key)
        if record['status'] == 'ok':
            result.append(record)
    return result


def _record(user, key, schema, payload, timestamp, revision):
    return dict(status='ok', user_key=user, config_key=key, schema_version=schema,
                config=dict(payload), updated_at=timestamp, revision=revision)


def _conflict(current, expected):
    return dict(status='conflict', expected_revision=int(expected), current=current)


def save(runtime, db, user, key, schema_version, payload, updated_at,
         expected_revision=None, operator_command=None):
    from packages.application import registry_upload_db_backed_runtime as native
    if key not in FIELDS:
        raise ValueError('unsupported_personal_ui_mixed_key')
    user = native._normalize_required_storage_key(user, field_name='user_key')
    schema_version = int(schema_version)
    if schema_version < 1:
        raise ValueError('schema_version must be a positive integer')
    native._validate_timestamp(updated_at, field_name='updated_at')
    payload = dict(payload)
    with ui.key_lock(runtime, user, key, exclusive=True):
        domain = ui.domain_record(runtime, user, key)
        current = compose(db, domain)
        _confirm_head(db, domain)
        old_business = _business_config(domain, key)
        next_business = {name: value for name, value in payload.items() if name != 'table'}
        # Preserve unknown existing domain-owned fields rather than dropping them
        # through a current screen sanitizer that does not know those fields.
        merged_business = dict(old_business)
        merged_business.update(next_business)
        # A current form knows only current scalar settings. Preserve opaque
        # extensions already owned by the domain when it materializes defaults.
        field = FIELDS[key]
        prior_field, supplied_field = old_business.get(field), next_business.get(field)
        if isinstance(prior_field, dict) and isinstance(supplied_field, dict):
            opaque = {name: value for name, value in prior_field.items() if name not in _default(key)}
            merged_business[field] = dict(opaque, **supplied_field)
        explicit = operator_command is not None
        if not explicit and _same_business(key, merged_business, old_business):
            if expected_revision is not None and int(current.get('revision') or 0) != int(expected_revision):
                return _conflict(current, expected_revision)
            revision = int(current.get('revision') or 0) + 1
            record = _record(user, key, schema_version, _personal_for_save(payload, current, key), updated_at, revision)
            ui.put_view(db, record, int(domain.get('revision') or 0), ui.domain_digest(domain))
            db.commit()
            return compose(db, domain)
        command = None
        if explicit:
            command = business.command(user, key, payload, expected_revision,
                operator_command.get('operation_id'), operator_command.get('actor'),
                operator_command.get('seller_id'), schema_version)
        if command is not None:
            # Full old request digest includes its table. A matching old receipt
            # wins over a stale screen CAS without acquiring a write connection.
            with ui.source_reader(runtime) as source:
                if source is not None and source.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (business.TABLE,)
                ).fetchone():
                    previous = business.previous(source, command)
                    if previous is not None:
                        return _replay(user, key, schema_version, payload, previous)
        if expected_revision is not None and int(current.get('revision') or 0) != int(expected_revision):
            return _conflict(current, expected_revision)
        revision = int(current.get('revision') or 0) + 1
        next_domain = _record(user, key, schema_version, merged_business, updated_at, revision)
        prepared = _record(user, key, schema_version, _personal_for_save(payload, current, key), updated_at, revision)
        # Durable preparation precedes operational write admission and does not
        # hold up a warehouse writer while the module fsync completes.
        ui.put_view(db, prepared, revision, ui.domain_digest(next_domain))
        db.commit()
        # This is the only writable operational path in this adapter. Closing is
        # explicit: sqlite's transaction context manager alone does not close it.
        with closing(native._connect(runtime.db_path)) as conn, conn:
            native._ensure_schema(conn)
            if not conn.in_transaction:
                conn.execute('BEGIN IMMEDIATE')
            if command is not None:
                business.ensure(conn)
                previous = business.previous(conn, command)
                if previous is not None:
                    return _replay(user, key, schema_version, payload, previous)
            row = conn.execute('SELECT user_key,config_key,schema_version,payload_json,updated_at,revision '
                'FROM sheet_vitrina_v1_user_configs WHERE user_key=? AND config_key=?', (user, key)).fetchone()
            actual_domain = native._sheet_vitrina_user_config_row_to_dict(row) if row is not None else ui.missing(user, key)
            if ui.domain_digest(actual_domain) != ui.domain_digest(domain):
                raise ValueError('personal_ui_mixed_source_changed')
            conn.execute('INSERT INTO sheet_vitrina_v1_user_configs '
                '(user_key,config_key,schema_version,payload_json,updated_at,revision) VALUES(?,?,?,?,?,?) '
                'ON CONFLICT(user_key,config_key) DO UPDATE SET schema_version=excluded.schema_version,'
                'payload_json=excluded.payload_json,updated_at=excluded.updated_at,revision=excluded.revision',
                (user, key, schema_version, json.dumps(merged_business, ensure_ascii=False, sort_keys=True),
                 updated_at, revision))
            acceptance = None
            if command is not None:
                acceptance = business.save(conn, command, revision=revision,
                    before=dict(current.get('config') or {}), after=merged_business,
                    accepted_at=updated_at, schema_version=schema_version)
            conn.commit()
        result = compose(db, next_domain)
        _confirm_head(db, next_domain)
        if acceptance is not None:
            result['acceptance'] = acceptance
        return result
