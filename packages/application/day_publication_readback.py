"""Bounded, read-only comparison of an accepted part with both live projections."""
from contextlib import contextmanager
import json
from dataclasses import asdict
from datetime import date, timedelta
import fcntl
import time

from packages.application.day_publication import Cell, DayChanged
from packages.application.owned_history_native_ack import _object, source_stamp
from packages.application.owned_history_worker_capability import fingerprint, read_json
from packages.application.ready_publication import (canonical, capture_authority, capture_expected, capture_history,
    digest as ready_digest, readonly, TABLE)
from packages.application.web_vitrina_history_compiler import NativeDatedCompiler, digest, unpack_table
from packages.application.web_vitrina_history_store import HistoryStore
from packages.application.web_vitrina_window_read_context import window_read_context


def _auxiliary(stamp, db_path):
    # Changes to the operational DB are covered by transactional revisions.
    # Book and policy files retain the worker's strict physical stamps.
    db = str(db_path.resolve())
    return digest({key: value for key, value in stamp.items() if key not in {db, db + '-wal'}})


def native_binding(day, proof, ref, fence, stamp, db_path):
    """Compact connection to the owned worker's exact, terminal native proof."""
    return digest([day, proof, ref, fence, _auxiliary(stamp, db_path)])


class PointerMetadataChanged(DayChanged):
    """Same pointer and inode, changed ctime. Repeat the entire observation once."""


class VisibleCatalogChanged(DayChanged):
    """The live projection must be read again before the day can be confirmed."""


_CATALOG_TABLES = ('sheet_vitrina_v1_nomenclature_items', 'sheet_vitrina_v1_sku_groups')


def catalog_revisions(conn):
    # Revisions of *all* dates. Only these two counters can be superseded by
    # the complete dated 0307 proof. No other material dependency is relaxed.
    return dict(conn.execute("""SELECT source_table,revision FROM sheet_vitrina_v1_ready_input_revisions
        WHERE source_table IN (?,?)""", _CATALOG_TABLES))


def _native_fence(conn, runtime, catalog=None):
    # Exact format of LiveNativeAdapter.capture. No second compiler, cache,
    # policy read or vector generation under the writer.
    alarms = dict(conn.execute('SELECT source_table,revision FROM sheet_vitrina_v1_ready_input_revisions'))
    if catalog is not None:
        if (not isinstance(catalog, dict) or set(catalog) != set(_CATALOG_TABLES).intersection(alarms)
                or any(type(v) is not int or not 0 <= v <= alarms[k] for k, v in catalog.items())):
            raise DayChanged('day_catalog_counter_changed')
        alarms.update(catalog)
    ready = [list(row) for row in conn.execute(f'''SELECT s.bundle_version,s.as_of_date,
        s.snapshot_id,s.activated_at,s.refreshed_at,r.revision FROM {TABLE} s
        LEFT JOIN sheet_vitrina_v1_ready_revisions r USING(bundle_version,as_of_date)
        ORDER BY s.activated_at DESC,s.refreshed_at DESC,s.as_of_date DESC,s.bundle_version DESC''')]
    authority = capture_authority(runtime.runtime_dir, db_path=runtime.db_path)
    return digest(dict(alarms=alarms, ready=ready, authority=authority))


def bind_history_operation(runtime, store, edition, base, anchor):
    """Inside the native History writer. The edition hash commits to the exact intents.

    No second lock, SQLite writer, or post-CURRENT side file. The witnessed
    binding is still subject to both full reads and revalidation on recovery.
    """
    claim = anchor.get('day_operation')
    if not claim:
        return
    day = (date.fromisoformat(anchor['window_to']) - timedelta(days=1)).isoformat()
    vector = anchor['vector']
    proof = store.day_proofs(edition).get(day)
    if (base != anchor['base'] or claim['business_date'] != anchor['window_to']
            or edition['consumed']['coverage'] != 'complete_live_native_v1'
            or proof != dict(epoch=vector['epoch'], token=vector['dates'][day])):
        raise DayChanged('day_history_anchor_changed')
    with readonly(runtime.db_path) as conn:
        if _native_fence(conn, runtime) != anchor['fence']:
            raise DayChanged('day_history_fence_changed')
        catalog = catalog_revisions(conn)
        stamp = source_stamp(runtime.runtime_dir, runtime.db_path)
    edition['day_delivery'] = dict(claim=claim, base=base, day=day, catalog=catalog,
        binding=native_binding(day, proof, edition['days'][day], anchor['fence'], stamp, runtime.db_path))


def history_operation_versions(root, op, owner, current):
    """Recognize a switched CURRENT even if the worker never returned its proof."""
    if not current:
        return None
    pointer = current['pointer']
    before = op['before']['current']
    base = before['pointer']['current'] if before else None
    if pointer['current'] == base or pointer.get('previous') != base:
        return None
    edition = HistoryStore(root).edition(pointer['current'])  # checks the entire immutable digest
    marker = edition.get('day_delivery')
    if not isinstance(marker, dict) or not isinstance(marker.get('claim'), dict):
        return None
    claim = marker['claim']
    if (marker.get('day') != op['day'] or marker.get('base') != base
            or claim.get('cycle_id') != owner
            or claim.get('business_date') != (date.fromisoformat(op['day']) + timedelta(days=1)).isoformat()
            or not isinstance(claim.get('claims'), dict) or claim['claims'].get(op['part']) != fingerprint(op)
            or not marker.get('binding') or not isinstance(marker.get('catalog'), dict)):
        return None
    return dict(op['ready'], history_edition_id=pointer['current'],
                history_day_binding=marker['binding'], history_day_catalog_revisions=canonical(marker['catalog']))


def prepared_ready_absent(conn, runtime, op):
    """The Ready-only writer replaces the row and completes the intent in one transaction.

    Under the same writer lock, a terminal owner's still-prepared intent
    proves rollback only against its exact before-image. A separate book
    transaction, a different attempt or an advanced target cannot use this.
    """
    rows = conn.execute('''SELECT attempt_id,kind,bundle_version,as_of_date,expected_digest,inputs_json,
        book_operation_id,book_required,ready_required,state,book_version,after_digest,finished_at
        FROM sheet_vitrina_v1_ready_publications WHERE operation_id=? LIMIT 2''',
        (op['operation_id'],)).fetchall()
    if len(rows) != 1:
        return False
    row = rows[0]
    if (row['attempt_id'] != '1' or row['kind'] != 'ready' or row['as_of_date'] != op['day']
            or row['state'] != 'prepared' or row['ready_required'] != 1 or row['book_required'] != 0
            or any(row[k] is not None for k in ('book_operation_id','book_version','after_digest','finished_at'))):
        return False
    inputs = json.loads(row['inputs_json'])
    authority = capture_authority(runtime.runtime_dir, db_path=runtime.db_path)
    current = conn.execute("SELECT bundle_version FROM registry_upload_current_state WHERE slot=1").fetchone()
    if (not current or row['bundle_version'] != current[0]
            or not isinstance(inputs, dict) or inputs.get('authority') != authority
            or inputs.get('prepared_book') is not None or inputs.get('history') != capture_history(conn)):
        return False
    expected = capture_expected(conn, bundle_version=row['bundle_version'], as_of_date=op['day'], authority=authority)
    return expected.fingerprint == row['expected_digest']


def _ready(conn, day, operation_id, attempt_id, *, accepted=None):
    # Period reads select the latest exact dated header across bundles. Do
    # not attest a covering default or an inactive bundle with the same sum.
    payload = ',s.plan_json' if accepted else ''
    row = conn.execute(f'''SELECT s.bundle_version,s.snapshot_id,s.refreshed_at,r.revision,
            p.after_digest,p.state,p.ready_required,c.bundle_version {payload}
        FROM {TABLE} s JOIN registry_upload_current_state c ON c.slot=1
        LEFT JOIN sheet_vitrina_v1_ready_revisions r USING(bundle_version,as_of_date)
        LEFT JOIN sheet_vitrina_v1_ready_publications p ON p.operation_id=? AND p.attempt_id=?
            AND p.bundle_version=s.bundle_version AND p.as_of_date=s.as_of_date
        WHERE s.as_of_date=? ORDER BY s.activated_at DESC,s.refreshed_at DESC,s.bundle_version DESC LIMIT 1''',
        (operation_id, attempt_id, day)).fetchone()
    if (not row or row[0] != row[7] or row[3] is None or row[5:7] != ('complete', 1)
            or not row[4] or (accepted and ready_digest(row[8]) != row[4])):
        raise DayChanged('day_ready_operation_unproven')
    if accepted:
        from packages.application.day_publication_protection import raw_signature
        plan = json.loads(row[8])
        marker = plan.get('metadata', {}).get('day_publication', {})
        if marker.get('day') != day or marker.get('parts', {}).get(accepted['part']) != accepted['revision']:
            raise DayChanged('day_ready_inputs_changed')
        raw = raw_signature(plan, day, set(accepted['cells']))
    pin = dict(operation_id=operation_id, attempt_id=attempt_id, bundle_version=row[0],
                snapshot_id=row[1], refreshed_at=row[2], revision=row[3], after_digest=row[4])
    return (pin, raw) if accepted else pin


def projection(rows, cells, provenance, members, groups=None):
    result = {}
    for rid in members:
        row = rows.get(rid)
        if not row or rid not in cells or rid in result:
            raise DayChanged('day_visible_rows_unproven')
        fields = row['values']
        group = row.get('group_id', '')
        if groups is not None and row['row_kind'] == 'sku':
            group = groups.get(str(fields['nm_id'][0]), '')
        result[rid] = asdict(Cell(fields['metric_key'][0], row['row_kind'], group,
            fields['nm_id'][0], cells[rid], provenance.get(rid)))
    return result


def read_visible(runtime, day, now, *, hidden_only=False):
    from packages.application.sheet_vitrina_v1_web_vitrina import SheetVitrinaV1WebVitrinaBlock
    block = SheetVitrinaV1WebVitrinaBlock(runtime=runtime, now_factory=lambda: now, group_blocks=True)
    table = NativeDatedCompiler._table(block, day, day, verification=True)
    catalog, dated = unpack_table(table)
    return projection(catalog['rows'], {rid: values[day] for rid, values in dated.items()},
        {rid: values[day] for rid, values in table.get('source_metric_provenance', {}).items() if day in values},
        table.get('hidden_row_ids', []) if hidden_only else [row['row_id'] for row in table['rows']],
        table.get('dated_group_ids'))


def history_projection(catalog, unit):
    rows = projection(catalog['rows'], unit['cells'], unit.get('source_metric_provenance', {}),
                      unit['members'], unit.get('dated_group_ids'))
    hidden = unit.get('verification_rows', {})
    if (not isinstance(hidden, dict) or hidden.keys() & rows.keys()
            or any(v.get('row_kind') not in ('sku','group') for v in hidden.values())):
        raise DayChanged('day_hidden_identity_changed')
    return {**rows, **hidden}


def _result(accepted, actual):
    expected = accepted['cells']
    metrics = {cell['metric_key'] for cell in expected.values()}
    facts = set(accepted['catalog']['facts'])
    evidence = accepted.get('evidence', {})
    def later_zero(rid, cell):
        source = evidence.get('later_creation_zero_cells', {}).get(rid)
        return (source and type(cell['fields'][0]) in (int, float) and cell['fields'][0] == 0
                and cell['nm_id'] in evidence['later_creation_zero_rows'][source]
                and rid == f"SKU:{cell['nm_id']}|{cell['metric_key']}")
    unexpected = {rid for rid, cell in actual.items() if cell['row_kind'] == 'sku'
                  and cell['metric_key'] in metrics and cell['nm_id'] not in facts
                  and cell['fields'][0] not in (None, '') and not later_zero(rid, cell)}
    differences = sorted(unexpected | {rid for rid, cell in expected.items()
                         if rid not in actual or digest(cell) != digest(actual[rid])})
    return dict(matches=not differences, different_count=len(differences), rows=differences[:32],
                content=digest({rid: actual.get(rid) for rid in expected}))


def _pointer(root):
    path = root / 'CURRENT.json'
    stat = path.stat()
    # Prefer a true inode creation stamp where the filesystem exports one.
    # APFS may change ctime after an atomic move, even on an immutable CURRENT.
    # Linux retains the ctime fence. All systems also compare inode, mtime and
    # both edition hashes, and re-read under the original publication lock.
    created = getattr(stat, "st_birthtime_ns", None)
    if created is None:
        # CPython on macOS exposes only the seconds field on some builds.
        born = getattr(stat, "st_birthtime", None)
        created = stat.st_ctime_ns if born is None else round(born * 1_000_000_000)
    return dict(pointer=read_json(path), identity=[stat.st_dev, stat.st_ino, stat.st_mtime_ns, created])


def compare(runtime, root, accepted, versions, now):
    day = accepted['day']
    if versions.get('as_of_date') != day:
        raise DayChanged('day_ready_date_changed')
    start = _pointer(root)
    stamp = source_stamp(runtime.runtime_dir, runtime.db_path)
    with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir) as context:
        conn = context.borrow(runtime.db_path)
        ready, raw = _ready(conn, day, versions['publication_operation_id'], versions['publication_attempt_id'],
                       accepted=accepted)
        if any(ready[key] != versions.get(key) for key in ('snapshot_id', 'bundle_version', 'refreshed_at')):
            raise DayChanged('day_ready_changed')
        counters = catalog_revisions(conn)
        fence = _native_fence(conn, runtime)
        # Only the native History binding may use that worker's exact counters.
        # The visible read always keeps the full, current fence through commit.
        history_fence = fence
        if versions.get('history_day_catalog_revisions') and accepted['catalog'].get('day_scope'):
            previous = json.loads(versions['history_day_catalog_revisions'])
            if previous != counters:
                history_fence = _native_fence(conn, runtime, previous)
        visible = read_visible(runtime, day, now)
    store = HistoryStore(root)
    edition_id = start['pointer']['current']
    if edition_id != versions.get('history_edition_id'):
        raise DayChanged('day_history_changed')
    edition = store.edition(edition_id)
    proof = store.day_proofs(edition).get(day)
    ref = edition['days'].get(day)
    binding = native_binding(day, proof, ref, history_fence, stamp, runtime.db_path)
    if (not proof or not ref or binding != versions.get('history_day_binding')
            or edition['consumed']['coverage'] != 'complete_live_native_v1'):
        raise DayChanged('day_history_inputs_unproven')
    unit = _object(store, day, ref, store.day_catalogs(edition)[day], time.monotonic() + 20)
    catalog = store.read_catalog(edition['catalog'])
    # Actual membership and CURRENT's merged catalog, not just the physical
    # SQLite row set (which also contains synthetic structural rows).
    members = unit['members']
    if (not unit['accepted_ready_available'] or not set(members) <= set(catalog['order'])
            or len(set(catalog['order'])) != len(catalog['order'])):
        raise DayChanged('day_history_members_unproven')
    history = history_projection(catalog, unit)
    return dict(day=day, part=accepted['part'], revision=accepted['revision'], fence=fence, raw=raw,
                catalog_revisions=counters,
                auxiliary=_auxiliary(stamp, runtime.db_path), database=stamp[str(runtime.db_path.resolve())][:2],
                ready=dict(pin=ready, **_result(accepted, visible)),
                history=dict(pin=start, binding=binding, ref=ref, proof=proof,
                             **_result(accepted, history)))


@contextmanager
def hold(runtime, root, *, create=False):
    """No writes to History. Share its publication lock through SQLite COMMIT."""
    from packages.application.fbs_accounting_runtime import writer_lock
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / 'writer.lock').open('a+b' if create else 'rb') as lock, writer_lock(runtime.runtime_dir):
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield


def revalidate(conn, runtime, root, day, evidence):
    pin = evidence['ready']['pin']
    stamp = source_stamp(runtime.runtime_dir, runtime.db_path)
    after = _pointer(root)
    before = evidence['history']['pin']
    if (before != after and before['pointer'] == after['pointer']
            and before['identity'][:-1] == after['identity'][:-1]):
        # APFS can update inode metadata just after an atomic write. Never
        # confirm on this read, even when the JSON and mtime are unchanged.
        raise PointerMetadataChanged('day_history_pointer_metadata_changed')
    if (day != evidence['day'] or after != before
            or stamp[str(runtime.db_path.resolve())][:2] != evidence['database']
            or _auxiliary(stamp, runtime.db_path) != evidence['auxiliary']
            or _ready(conn, day, pin['operation_id'], pin['attempt_id']) != pin):
        raise DayChanged('day_publication_changed')
    if _native_fence(conn, runtime) != evidence['fence']:
        if (evidence.get('catalog_revisions') is not None and
                _native_fence(conn, runtime, evidence['catalog_revisions']) == evidence['fence']):
            raise VisibleCatalogChanged('day_visible_catalog_changed')
        raise DayChanged('day_publication_changed')


def destination(conn, runtime, root, day):
    """Before-image for an owned delivery, including a genuinely absent side.

    Absence by itself is never retry authority. Only the original owner's
    terminal readback can establish that there was no effect.
    """
    pointer = _pointer(root) if (root / 'CURRENT.json').exists() else None
    stamp = source_stamp(runtime.runtime_dir, runtime.db_path)
    return dict(day=day, current=pointer, database=stamp[str(runtime.db_path.resolve())][:2],
                auxiliary=_auxiliary(stamp, runtime.db_path), fence=_native_fence(conn, runtime))
